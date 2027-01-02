"""
tests/test_group_pm_linker.py — Комплексный аудит и верификация связки Group-to-PM Linking,
кликабельности ссылок, дедупликации и скорости отправки уведомлений.

Покрываемые инварианты:
1. Корректность генерации ссылок (format_group_message_link) для супергрупп (-100),
   публичных username групп, тредов/топиков, legacy chat_id и синтетических id.
2. Безопасность HTML и форматирование сниппетов (clean_snippet, format_reply_notification,
   format_mention_notification, format_hot_activity_ping).
3. Извлечение сущностей упоминаний (MessageEntityMention, MessageEntityMentionName, regex fallback).
4. Дедупликация и rate-limiting (защита от спама, анти-self-ping, кулдауны).
5. Скорость и надежность сквозного конвейера process_group_message_for_pm_pings (< 50 мс,
   тихие часы, обработка блокировок).
"""

from datetime import datetime, timedelta, timezone
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import assistant  # noqa: E402
import config  # noqa: E402
import database  # noqa: E402
import group_pm_linker  # noqa: E402
from group_pm_linker import (  # noqa: E402
    format_group_message_link,
    clean_snippet,
    extract_mentions,
    format_reply_notification,
    format_mention_notification,
    format_hot_activity_ping,
    process_group_message_for_pm_pings,
    evaluate_and_send_dispute_and_highlight_pings,
    is_eligible_recipient,
    clear_unreachable_user,
    is_user_temporarily_unreachable,
    _NOTIFIED_MSG_CACHE,
    _USER_LAST_NOTIFIED,
    _UNREACHABLE_USER_CACHE,
    _DISPUTE_THREAD_CACHE,
    _prune_highlight_history,
)


class TestGroupMessageLinkGeneration(unittest.TestCase):
    """Тестирование генерации кликабельных 1-клик ссылок на сообщения группы."""

    def test_supergroup_negative_100_link(self):
        """Супергруппа с префиксом -100 генерирует чистую ссылку https://t.me/c/<clean_id>/<msg_id>."""
        link = format_group_message_link(-1001617420995, 4521)
        self.assertEqual(link, "https://t.me/c/1617420995/4521")

        # Проверка передачи в виде строки
        link_str = format_group_message_link("-1001617420995", "4521")
        self.assertEqual(link_str, "https://t.me/c/1617420995/4521")

    def test_supergroup_with_forum_thread_link(self):
        """Супергруппа с форумным топиком/тредом включает thread_id в deep link."""
        link = format_group_message_link(-1001617420995, 4521, thread_id=700)
        self.assertEqual(link, "https://t.me/c/1617420995/700/4521")

        # Если thread_id равен самому сообщению или 1 (General topic), deep link не раздувается
        link_root = format_group_message_link(-1001617420995, 4521, thread_id=4521)
        self.assertEqual(link_root, "https://t.me/c/1617420995/4521")
        link_gen = format_group_message_link(-1001617420995, 4521, thread_id=1)
        self.assertEqual(link_gen, "https://t.me/c/1617420995/4521")

    def test_public_username_link(self):
        """Публичный username чата формирует ссылку вида https://t.me/<username>/<msg_id>."""
        link = format_group_message_link(-1001617420995, 8820, chat_username="stomchat_club")
        self.assertEqual(link, "https://t.me/stomchat_club/8820")

        # С собачкой в начале
        link_at = format_group_message_link(-1001617420995, 8820, chat_username="@stomchat_club")
        self.assertEqual(link_at, "https://t.me/stomchat_club/8820")

        # Публичный топик
        link_topic = format_group_message_link(-1001617420995, 8820, thread_id=14, chat_username="stomchat_club")
        self.assertEqual(link_topic, "https://t.me/stomchat_club/14/8820")

    def test_legacy_negative_chat_id(self):
        """Legacy группы с отрицательным id без -100."""
        link = format_group_message_link(-483920117, 123)
        self.assertEqual(link, "https://t.me/c/483920117/123")

    def test_invalid_and_synthetic_msg_ids_return_none(self):
        """Синтетические отрицательные id закладок энциклопедии и 0 не генерируют битые ссылки."""
        self.assertIsNone(format_group_message_link(-1001617420995, -482910))
        self.assertIsNone(format_group_message_link(-1001617420995, 0))
        self.assertIsNone(format_group_message_link(-1001617420995, None))
        self.assertIsNone(format_group_message_link(-1001617420995, "invalid"))
        self.assertIsNone(format_group_message_link(None, 100))


class TestSnippetAndNotificationFormatting(unittest.TestCase):
    """Тестирование экранирования сниппетов и верстки сообщений уведомлений."""

    def test_clean_snippet_html_escaping(self):
        """Угловые скобки и амперсанды в сообщениях экранируются для предотвращения падений Telegram HTML."""
        raw = "Уступ <0.5 мм & фиссура > 1 мм\n\nВторой абзац   с пробелами"
        cleaned = clean_snippet(raw, limit=100)
        self.assertIn("&lt;0.5 мм", cleaned)
        self.assertIn("&gt; 1 мм", cleaned)
        self.assertIn("&amp;", cleaned)
        self.assertNotIn("\n", cleaned)  # переводы нормализуются

    def test_clean_snippet_truncation(self):
        """Длинный текст обрезается с многоточием на границе лимита."""
        long_txt = "А" * 300
        cleaned = clean_snippet(long_txt, limit=50)
        self.assertEqual(len(cleaned), 51)  # 50 + '…'
        self.assertTrue(cleaned.endswith("…"))

    def test_format_reply_notification_structure(self):
        """Уведомление об ответе содержит HTML-разметку, автора, сниппет и inline-кнопку перехода."""
        text, buttons = format_reply_notification(
            sender_name="Д-р Иванов <Ортопед>",
            reply_text="Полностью согласен с протоколом",
            group_link="https://t.me/c/1617420995/1234",
            parent_snippet="Коллеги, какой цемент взять?",
        )
        self.assertIn("💬 <b>Ответ в группе</b>", text)
        self.assertIn("пишет в ответ:", text)
        self.assertNotIn("ответил(а)", text)
        self.assertIn("Д-р Иванов &lt;Ортопед&gt;", text)
        self.assertIn("https://t.me/c/1617420995/1234", text)
        self.assertIn("Коллеги, какой цемент взять?", text)
        self.assertIsNotNone(buttons)
        self.assertEqual(buttons[0][0].url, "https://t.me/c/1617420995/1234")

    def test_format_mention_notification_structure(self):
        """Уведомление об упоминании содержит HTML-разметку, автора и кнопку."""
        text, buttons = format_mention_notification(
            sender_name="Д-р Смирнова",
            mention_text="@doc_petrov подскажите по КЛКТ 26 зуба",
            group_link="https://t.me/c/1617420995/5678",
        )
        self.assertIn("🏷️ <b>Вас упомянули в группе</b>", text)
        self.assertIn("упомянул вас в ветке:", text)
        self.assertNotIn("обратился(лась)", text)
        self.assertIn("Д-р Смирнова", text)
        self.assertIn("https://t.me/c/1617420995/5678", text)
        self.assertIsNotNone(buttons)
        self.assertEqual(buttons[0][0].url, "https://t.me/c/1617420995/5678")

    def test_format_hot_activity_ping(self):
        """Тизер горячего обсуждения генерирует кликабельную ссылку и кнопку перехода."""
        text, buttons = format_hot_activity_ping(
            teaser="В чате спорят о протоколе ирригации!",
            topic="Эндодонтия моляров",
            chat_id=-1001617420995,
            sample_msg_id=9900,
        )
        self.assertIn("🔥 В чате спорят о протоколе ирригации!", text)
        self.assertIn("<b>Тема:</b> Эндодонтия моляров", text)
        self.assertIn("https://t.me/c/1617420995/9900", text)
        self.assertIsNotNone(buttons)
        self.assertEqual(buttons[0][0].url, "https://t.me/c/1617420995/9900")


class TestMentionExtraction(unittest.TestCase):
    """Тестирование извлечения упоминаний из текста и MTProto entities."""

    def test_extract_mentions_from_plain_text(self):
        """Regex-извлечение username из текста при отсутствии entities."""
        event = MagicMock()
        event.message.entities = []
        text = "Коллега @dentist_ivan и @doc_olga, посмотрите случай!"
        mentions = extract_mentions(event, text)
        unames = [u for _, u in mentions]
        self.assertIn("dentist_ivan", unames)
        self.assertIn("doc_olga", unames)

    def test_extract_mentions_from_mention_name_entity(self):
        """Извлечение прямого user_id из MessageEntityMentionName (клик по имени пользователя без юзернейма)."""
        entity = MagicMock()
        entity.__class__.__name__ = "MessageEntityMentionName"
        entity.user_id = 77712345

        event = MagicMock()
        event.message.entities = [entity]
        mentions = extract_mentions(event, "Привет, доктор!")
        self.assertEqual(mentions, [(77712345, None)])


class TestDeduplicationAndAntiFlood(unittest.IsolatedAsyncioTestCase):
    """Тестирование защиты от повторов, кулдаунов и анти-спама."""

    def setUp(self):
        _NOTIFIED_MSG_CACHE.clear()
        _USER_LAST_NOTIFIED.clear()
        _UNREACHABLE_USER_CACHE.clear()
        _UNREACHABLE_USER_CACHE.clear()

    async def test_anti_self_ping(self):
        """Пользователь никогда не получает уведомление на свой собственный ответ или само-тег."""
        event = MagicMock()
        event.chat_id = -1001617420995
        event.message.id = 500
        event.message.sender_id = 999  # Автор реплики
        event.message.message = "Отвечаю сам себе"
        event.message.reply_to.reply_to_msg_id = 490

        # В базе родительское сообщение того же автора 999
        with patch("group_pm_linker.database.get_message_author_info", AsyncMock(return_value={"sender_id": 999, "text": "Мой пост"})), \
             patch("group_pm_linker.is_quiet_hours_active", return_value=False), \
             patch("group_pm_linker.tg_safety.send_message", AsyncMock()) as mock_send:
            res = await process_group_message_for_pm_pings(MagicMock(), event)
            self.assertIsNone(res)
            mock_send.assert_not_called()

    async def test_deduplication_suppresses_repeat_ping(self):
        """Повторный запуск для того же (target_user_id, group_msg_id) блокируется кэшем дедупликации."""
        event = MagicMock()
        event.chat_id = -1001617420995
        event.message.id = 600
        event.message.sender_id = 100
        event.message.message = "Отличная работа!"
        event.message.reply_to.reply_to_msg_id = 550

        # В базе родитель 200
        with patch("group_pm_linker.database.get_message_author_info", AsyncMock(return_value={"sender_id": 200, "text": "Кейс"})), \
             patch("group_pm_linker.is_quiet_hours_active", return_value=False), \
             patch("group_pm_linker.is_eligible_recipient", AsyncMock(return_value=True)), \
             patch("group_pm_linker.tg_safety.send_message", AsyncMock(return_value=MagicMock(ok=True))) as mock_send:

            # 1-й прогон: отправлено
            res1 = await process_group_message_for_pm_pings(MagicMock(), event)
            self.assertEqual(res1["sent_count"], 1)
            self.assertEqual(mock_send.call_count, 1)

            # 2-й прогон (например, retry или повторный event): подавлен
            res2 = await process_group_message_for_pm_pings(MagicMock(), event)
            self.assertEqual(res2["sent_count"], 0)
            self.assertEqual(mock_send.call_count, 1)  # счетчик не вырос

    async def test_user_rate_limit_cooldown(self):
        """Если одному пользователю летят несколько уведомлений за минуту, они троттлятся кулдауном."""
        def make_event(mid):
            ev = MagicMock()
            ev.chat_id = -1001617420995
            ev.message.id = mid
            ev.message.sender_id = 100
            ev.message.message = f"Ответ #{mid}"
            ev.message.reply_to.reply_to_msg_id = 550
            return ev

        with patch("group_pm_linker.database.get_message_author_info", AsyncMock(return_value={"sender_id": 300, "text": "Кейс"})), \
             patch("group_pm_linker.is_quiet_hours_active", return_value=False), \
             patch("group_pm_linker.is_eligible_recipient", AsyncMock(return_value=True)), \
             patch("group_pm_linker.tg_safety.send_message", AsyncMock(return_value=MagicMock(ok=True))) as mock_send:

            # Сообщение 701: доставляется
            res1 = await process_group_message_for_pm_pings(MagicMock(), make_event(701))
            self.assertEqual(res1["sent_count"], 1)

            # Сообщение 702 (спустя 0.1с): троттлится кулдауном 60с
            res2 = await process_group_message_for_pm_pings(MagicMock(), make_event(702))
            self.assertEqual(res2["sent_count"], 0)
            self.assertEqual(mock_send.call_count, 1)


class TestRealtimePipelineAndSpeed(unittest.IsolatedAsyncioTestCase):
    """Тестирование скорости обработки и доставки уведомлений (< 50 мс) и тихих часов."""

    def setUp(self):
        _NOTIFIED_MSG_CACHE.clear()
        _USER_LAST_NOTIFIED.clear()
        _UNREACHABLE_USER_CACHE.clear()
        _UNREACHABLE_USER_CACHE.clear()

    async def test_end_to_end_notification_speed(self):
        """Конвейер проверки и отправки уведомления в ЛС отрабатывает быстрее 50 мс."""
        event = MagicMock()
        event.chat_id = -1001617420995
        event.message.id = 1500
        event.message.sender_id = 101
        event.message.message = "Отвечаю доктору по поводу резекции"
        event.message.reply_to.reply_to_msg_id = 1450

        with patch("group_pm_linker.database.get_message_author_info", AsyncMock(return_value={"sender_id": 202, "text": "Резекция 11"})), \
             patch("group_pm_linker.is_quiet_hours_active", return_value=False), \
             patch("group_pm_linker.is_eligible_recipient", AsyncMock(return_value=True)), \
             patch("group_pm_linker.tg_safety.send_message", AsyncMock(return_value=MagicMock(ok=True))) as mock_send:

            t_start = time.perf_counter()
            res = await process_group_message_for_pm_pings(MagicMock(), event)
            t_elapsed_ms = (time.perf_counter() - t_start) * 1000.0

            self.assertIsNotNone(res)
            self.assertEqual(res["sent_count"], 1)
            self.assertLess(t_elapsed_ms, 50.0, f"Group-to-PM processing latency was {t_elapsed_ms:.2f}ms, expected < 50ms")

            # Проверяем переданные параметры
            call_args = mock_send.call_args
            self.assertEqual(call_args[0][1], 202)  # target_id
            self.assertIn("https://t.me/c/1617420995/1500", call_args[0][2])  # clickable link

    async def test_quiet_hours_suppression(self):
        """В тихие часы (ночь) уведомления не отправляются в ЛС."""
        event = MagicMock()
        event.chat_id = -1001617420995
        event.message.id = 2000
        event.message.sender_id = 101
        event.message.message = "Ночное сообщение"
        event.message.reply_to.reply_to_msg_id = 1990

        with patch("group_pm_linker.is_quiet_hours_active", return_value=True), \
             patch("group_pm_linker.tg_safety.send_message", AsyncMock()) as mock_send:
            res = await process_group_message_for_pm_pings(MagicMock(), event)
            self.assertIsNone(res)
            mock_send.assert_not_called()

    async def test_user_blocked_bot_handled_cleanly(self):
        """Если врач заблокировал бота, сбой логируется, юзер исключается, исключение не летит наружу."""
        event = MagicMock()
        event.chat_id = -1001617420995
        event.message.id = 3000
        event.message.sender_id = 105
        event.message.message = "Ответ заблокировавшему"
        event.message.reply_to.reply_to_msg_id = 2900

        failed_outcome = MagicMock(ok=False, reason="user_is_blocked", error="User is blocked")
        with patch("group_pm_linker.database.get_message_author_info", AsyncMock(return_value={"sender_id": 404, "text": "Старый пост"})), \
             patch("group_pm_linker.is_quiet_hours_active", return_value=False), \
             patch("group_pm_linker.is_eligible_recipient", AsyncMock(return_value=True)), \
             patch("group_pm_linker.tg_safety.send_message", AsyncMock(return_value=failed_outcome)), \
             patch("assistant.commit_pm_ping") as mock_commit:

            res = await process_group_message_for_pm_pings(MagicMock(), event)
            self.assertIsNotNone(res)
            self.assertEqual(res["sent_count"], 0)
            self.assertIn("failed", res["results"][404])
            mock_commit.assert_called_once()

    async def test_peer_id_invalid_cached_and_cleared_on_pm(self):
        """При PeerIdInvalidError / bots cannot start conversations врач уходит в negative TTL cache и не долбит tg_safety."""
        def make_ev(mid):
            ev = MagicMock()
            ev.chat_id = -1001820467444
            ev.message.id = mid
            ev.message.sender_id = 105
            ev.message.message = f"Ответ коллеге #{mid}"
            ev.message.reply_to.reply_to_msg_id = 2900
            return ev

        failed_outcome = MagicMock(
            ok=False,
            reason="terminal",
            user_at_fault=True,
            error="PeerIdInvalidError: An invalid Peer was used (bots cannot start conversations)",
        )
        with patch("group_pm_linker.database.get_message_author_info", AsyncMock(return_value={"sender_id": 5969900203, "text": "Вопрос"})), \
             patch("group_pm_linker.database.is_known_pm_user", AsyncMock(return_value=True)), \
             patch("group_pm_linker.is_quiet_hours_active", return_value=False), \
             patch("group_pm_linker.tg_safety.send_message", AsyncMock(return_value=failed_outcome)) as mock_send, \
             patch("assistant.load_state", return_value={"pm_pings": {}}), \
             patch("assistant.commit_pm_ping") as mock_commit:

            res1 = await process_group_message_for_pm_pings(MagicMock(), make_ev(3101))
            self.assertEqual(res1["sent_count"], 0)
            self.assertEqual(mock_send.call_count, 1)
            self.assertTrue(is_user_temporarily_unreachable(5969900203))
            mock_commit.assert_called_once()

            # Второй реплай в группе — tg_safety не вызывается вообще
            res2 = await process_group_message_for_pm_pings(MagicMock(), make_ev(3102))
            self.assertEqual(res2["sent_count"], 0)
            self.assertEqual(mock_send.call_count, 1)

        # После того как врач написал боту в ЛС (/start), negative cache сбрасывается
        clear_unreachable_user(5969900203)
        self.assertFalse(is_user_temporarily_unreachable(5969900203))

    async def test_bot_id_precheck_skips_old_bot_users_without_tg_call(self):
        """
        Pre-check bot_id для реального TG-клиента отсеивает пользователей старого бота
        (чужой bot_id или legacy-запись без bot_id) ДО вызова tg_safety.send_message.
        """
        class FakeRealTgClient:
            async def get_input_entity(self, entity):
                return entity

            async def send_message(self, entity=None, message=None, **kw):
                return MagicMock()

        def make_ev(mid):
            ev = MagicMock()
            ev.chat_id = -1001820467444
            ev.message.id = mid
            ev.message.sender_id = 105
            ev.message.message = f"Ответ #{mid}"
            ev.message.reply_to.reply_to_msg_id = 2900
            return ev

        real_client = FakeRealTgClient()
        state = {
            "pm_pings": {
                "1001": {"bot_id": 111111111},        # старый бот
                "1002": {"last_activity": "2026-12-01T12:00:00"},  # legacy без bot_id
                "1003": {"bot_id": 7971556097},       # текущий бот
            }
        }

        with patch("config.BOT_ID", 7971556097), \
             patch("assistant.load_state", return_value=state), \
             patch("group_pm_linker.database.is_known_pm_user", AsyncMock(return_value=True)), \
             patch("group_pm_linker.is_quiet_hours_active", return_value=False):

            self.assertFalse(await is_eligible_recipient(1001, bot_client=real_client))
            self.assertFalse(await is_eligible_recipient(1002, bot_client=real_client))
            self.assertTrue(await is_eligible_recipient(1003, bot_client=real_client))

            # Через process_group_message_for_pm_pings для 1001 и 1002 tg_safety.send_message НЕ вызывается
            with patch("group_pm_linker.database.get_message_author_info", AsyncMock(return_value={"sender_id": 1001, "text": "Пост"})), \
                 patch("group_pm_linker.tg_safety.send_message", AsyncMock()) as mock_send:
                res_old = await process_group_message_for_pm_pings(real_client, make_ev(3201))
                self.assertEqual(res_old["sent_count"], 0)
                mock_send.assert_not_called()

            with patch("group_pm_linker.database.get_message_author_info", AsyncMock(return_value={"sender_id": 1002, "text": "Пост"})), \
                 patch("group_pm_linker.tg_safety.send_message", AsyncMock()) as mock_send:
                res_legacy = await process_group_message_for_pm_pings(real_client, make_ev(3202))
                self.assertEqual(res_legacy["sent_count"], 0)
                mock_send.assert_not_called()


class _DummyLlmResp:
    def __init__(self, text: str):
        self.text = text


class TestDisputeAndHighlightPings(unittest.IsolatedAsyncioTestCase):
    """Тестирование Механики А (спор в ЛС), Механики Б (годнота по профилю) и антиспам-предохранителей."""

    def setUp(self):
        _NOTIFIED_MSG_CACHE.clear()
        _USER_LAST_NOTIFIED.clear()
        _UNREACHABLE_USER_CACHE.clear()
        _DISPUTE_THREAD_CACHE.clear()

        self.tmpdir = tempfile.mkdtemp(prefix="stom_linker_dispute_")
        self.orig_db = config.DB_PATH
        self.orig_chat = config.SOURCE_CHAT_ID
        self.orig_bot_id = config.BOT_ID
        self.orig_state = assistant.STATE_PATH
        self.orig_tmp = assistant.STATE_TMP_PATH
        self.orig_bak = assistant.STATE_BAK_PATH

        config.DB_PATH = os.path.join(self.tmpdir, "test_linker.db")
        config.SOURCE_CHAT_ID = -1001617420995
        config.BOT_ID = 7971556097
        assistant.STATE_PATH = os.path.join(self.tmpdir, "assistant_state.json")
        assistant.STATE_TMP_PATH = assistant.STATE_PATH + ".tmp"
        assistant.STATE_BAK_PATH = assistant.STATE_PATH + ".bak"

        self.patch_dec = patch(
            "group_pm_linker.create_decision_async",
            AsyncMock(return_value=({
                "chat_attribution_ok": {"type": "noul", "noul": 0.94},
                "clinical_anatomy_and_facts_ok": {"type": "noul", "noul": 0.93},
                "recent_pm_consistent": {"type": "noul", "noul": 0.95},
                "no_unsafe_or_toxic_advice": {"type": "noul", "noul": 0.95},
                "style_no_cliche_ok": {"type": "noul", "noul": 0.94},
            }, None)),
        )
        self.patch_http = patch(
            "gemini_client._httpx.Client",
            side_effect=AssertionError("Live HTTP call forbidden in test_group_pm_linker.py!"),
        )
        self.patch_dec.start()
        self.patch_http.start()

    def tearDown(self):
        self.patch_dec.stop()
        self.patch_http.stop()
        config.DB_PATH = self.orig_db
        config.SOURCE_CHAT_ID = self.orig_chat
        config.BOT_ID = self.orig_bot_id
        assistant.STATE_PATH = self.orig_state
        assistant.STATE_TMP_PATH = self.orig_tmp
        assistant.STATE_BAK_PATH = self.orig_bak
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_state(self, data: dict):
        with open(assistant.STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)

    def _read_state(self) -> dict:
        with open(assistant.STATE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)

    async def test_dispute_mechanic_a_and_highlight_mechanic_b_end_to_end(self):
        """
        Механика А: участник спора 101 (с открытой ЛС в текущем боте) получает комментарий kind='pm_ping',
        кнопки ссылки на root_msg_id и ping:opt_out, текст сохраняется в pm_messages.
        Участник 102 со старым bot_id отсекается ДО Telegram API.
        Механика Б: профильные эндодонтисты 201 и 202 получают тизер, а ортодонт 203, отписавшийся 204,
        на кулдауне 205 и старый бот 206 — НЕ получают.
        """
        await database.init_db()
        now_msk = datetime(2026, 12, 1, 14, 0, 0)
        now_aware = now_msk.replace(tzinfo=timezone(timedelta(hours=3)))

        # Наполняем ЛС-активность и память врачей
        for uid in (101, 102, 201, 202, 203, 204, 205, 206):
            await database.save_pm_message(uid, "User", f"Кейс врача {uid}")

        await database.save_user_memory(201, specialty="Эндодонтист", clinical_summary="Лечит каналы и перелечивает МТА")
        await database.save_user_memory(202, specialty="Стоматолог-терапевт", clinical_summary="Эндодонтия, ирригация, BioRoot RCS")
        await database.save_user_memory(203, specialty="Ортодонт", clinical_summary="Элайнеры и микроимпланты")
        await database.save_user_memory(204, specialty="Эндодонтист")
        await database.save_user_memory(205, specialty="Эндодонтист")
        await database.save_user_memory(206, specialty="Эндодонтист")

        # Свежие сообщения спора в группе (~20-30 минут назад)
        await database.save_message(5001, 101, "Д-р Иванов", "ivanov", "Коллеги, при перфорации бифуркации 4.6 закрывать сразу МТА или сначала кальций?", now_aware - timedelta(minutes=30))
        await database.save_message(5002, 102, "Д-р Петрова", "petrova", "Я за МТА сразу в один визит, кальций только ухудшит краевое прилегание.", now_aware - timedelta(minutes=22), reply_to_msg_id=5001)
        await database.save_message(5003, 101, "Д-р Иванов", "ivanov", "А если есть активный экссудат и кровоточивость в зоне фуркации?", now_aware - timedelta(minutes=15), reply_to_msg_id=5002)

        self._write_state({
            "pm_pings": {
                "101": {"bot_id": 7971556097, "last_activity": (now_msk - timedelta(days=2)).isoformat()},
                "102": {"bot_id": 111111111, "last_activity": (now_msk - timedelta(days=2)).isoformat()},   # старый бот
                "201": {"bot_id": 7971556097, "last_activity": (now_msk - timedelta(days=3)).isoformat()},
                "202": {"bot_id": 7971556097, "last_activity": (now_msk - timedelta(days=4)).isoformat()},
                "203": {"bot_id": 7971556097, "last_activity": (now_msk - timedelta(days=2)).isoformat()},  # ортодонт
                "204": {"bot_id": 7971556097, "pings_opted_out": True},                                  # opt-out
                "205": {"bot_id": 7971556097, "last_group_ping": (now_msk - timedelta(hours=10)).isoformat()},  # кулдаун <48ч
                "206": {"bot_id": 111111111, "last_activity": (now_msk - timedelta(days=2)).isoformat()},   # старый бот
            }
        })

        sent_log = []

        class FakeRealClient:
            async def get_input_entity(self, entity):
                return entity

            async def send_message(self, entity=None, message=None, buttons=None, parse_mode=None, **kw):
                sent_log.append({"uid": entity, "text": message, "buttons": buttons})
                return MagicMock()

        llm_kinds = []

        async def fake_llm(prompt, ctx, timeout=30.0):
            kind = ctx.get("kind")
            llm_kinds.append(kind)
            if kind == "pm_ping_triage":
                return _DummyLlmResp(json.dumps({
                    "is_dispute_or_gold": True,
                    "mode": "dispute",
                    "topic": "Перфорация бифуркации 4.6: МТА сразу или кальций",
                    "dispute_summary": "Д-р Иванов и Д-р Петрова спорят о выборе МТА в один визит против предварительного кальция при экссудате.",
                    "root_msg_id": 5001,
                    "participant_ids": [101, 102],
                    "specialty_tags": ["эндодонтия"],
                }, ensure_ascii=False)), None
            if kind == "pm_ping" and "участникам спора" in prompt:
                return _DummyLlmResp(
                    "В общем чате идёт спор по перфорации в 4.6 — "
                    "МТА сразу или сначала кальций. По делу: при активном экссудате "
                    "важнее сначала добиться гемостаза, а затем закрывать биокерамикой или быстротвердеющим МТА, "
                    "потому что длительный кальций в зоне фуркации действительно ослабляет дентин."
                ), None
            if kind == "pm_ping":
                return _DummyLlmResp(
                    "В общем чате Д-р Иванов и Д-р Петрова сейчас горячо разбирают тактику при перфорации "
                    "бифуркации 4.6: закрывать сразу МТА или идти через кальций при экссудате."
                ), None
            return None, "unexpected"

        with patch("group_pm_linker.generate_gemini_text_async", side_effect=fake_llm), \
             patch("assistant.is_ping_quiet_hours", return_value=False), \
             patch("assistant.get_msk_now", return_value=now_msk):
            res = await evaluate_and_send_dispute_and_highlight_pings(FakeRealClient(), now=now_msk)

        self.assertEqual(res["status"], "sent")
        self.assertEqual(res["mode"], "dispute")
        self.assertEqual(res["root_msg_id"], 5001)
        self.assertEqual(res["dispute_recipients"], [101])
        self.assertEqual(sorted(res["highlight_recipients"]), [201, 202])

        # Проверяем, что использовался kind='pm_ping' и триаж 'pm_ping_triage'
        self.assertIn("pm_ping_triage", llm_kinds)
        self.assertGreaterEqual(llm_kinds.count("pm_ping"), 2)

        # Проверяем, что не отправлено 102, 203, 204, 205, 206
        sent_uids = [m["uid"] for m in sent_log]
        self.assertEqual(sorted(sent_uids), [101, 201, 202])

        # Проверяем кнопки (ссылка на root_msg_id=5001 и ping:opt_out)
        for item in sent_log:
            btns = item["buttons"]
            self.assertEqual(len(btns), 2)
            self.assertEqual(btns[0][0].url, "https://t.me/c/1617420995/5001")
            data_val = btns[1][0].data
            data_str = data_val.decode("utf-8") if isinstance(data_val, bytes) else str(data_val)
            self.assertEqual(data_str, "ping:opt_out")

        # Проверяем бесшовное сохранение в pm_messages с явной меткой Proactive
        for uid in (101, 201, 202):
            pm_hist = await database.get_last_pm_messages(uid, limit=5)
            proactive_msgs = [m for m in pm_hist if m["sender_name"] == "Proactive" and m.get("message_kind") == "proactive"]
            self.assertEqual(len(proactive_msgs), 1, f"Proactive PM not saved for {uid}")
            filtered_hist = await database.get_last_pm_messages(uid, limit=5, include_proactive=False)
            self.assertTrue(
                all(m["sender_name"] != "Proactive" and m.get("message_kind") != "proactive" for m in filtered_hist),
                f"Proactive PM leaked into include_proactive=False for {uid}: {filtered_hist}",
            )

        # Проверяем обновление кулдаунов и истории дедупликации
        saved_st = self._read_state()
        self.assertIn("last_dispute_ping", saved_st["pm_pings"]["101"])
        self.assertIn("last_group_ping", saved_st["pm_pings"]["201"])
        self.assertIn("5001", saved_st.get("notified_group_highlights", {}))

        # ── Проверка дедупликации (in-memory и persistent после рестарта) ────
        llm_kinds.clear()
        sent_log.clear()
        res_dup1 = await evaluate_and_send_dispute_and_highlight_pings(FakeRealClient(), now=now_msk + timedelta(minutes=20))
        self.assertEqual(res_dup1["status"], "skipped_duplicate")
        self.assertEqual(sent_log, [])

        # Сброс in-memory кэша (имитация рестарта), но та же тема/root в state
        _DISPUTE_THREAD_CACHE.clear()
        res_dup2 = await evaluate_and_send_dispute_and_highlight_pings(FakeRealClient(), now=now_msk + timedelta(hours=2))
        self.assertEqual(res_dup2["status"], "skipped_duplicate")
        self.assertEqual(sent_log, [])

    async def test_quiet_hours_and_flood_skip_before_llm(self):
        """Тихие часы (22:00-09:00 MSK) и короткий бытовой флуд блокируются ДО вызова LLM."""
        await database.init_db()
        night_msk = datetime(2026, 12, 1, 23, 30, 0)
        day_msk = datetime(2026, 12, 1, 14, 0, 0)
        day_aware = day_msk.replace(tzinfo=timezone(timedelta(hours=3)))

        await database.save_message(6001, 101, "Врач 1", None, "привет", day_aware - timedelta(minutes=10))
        await database.save_message(6002, 102, "Врач 2", None, "ок", day_aware - timedelta(minutes=8))
        await database.save_message(6003, 101, "Врач 1", None, "ага", day_aware - timedelta(minutes=5))

        mock_llm = AsyncMock()
        with patch("group_pm_linker.generate_gemini_text_async", mock_llm):
            # 1. Ночь
            res_night = await evaluate_and_send_dispute_and_highlight_pings(MagicMock(), now=night_msk)
            self.assertEqual(res_night["status"], "skipped_quiet_hours")
            mock_llm.assert_not_called()

            # 2. День, но пустой флуд
            with patch("assistant.is_ping_quiet_hours", return_value=False):
                res_flood = await evaluate_and_send_dispute_and_highlight_pings(MagicMock(), now=day_msk)
                self.assertEqual(res_flood["status"], "skipped_no_messages")
                mock_llm.assert_not_called()

    async def test_highlight_only_mode_and_history_pruning(self):
        """При mode='highlight' Механика А не срабатывает, Механика Б шлёт тизер, а старые >7д чистятся."""
        await database.init_db()
        now_msk = datetime(2026, 12, 1, 15, 0, 0)
        now_aware = now_msk.replace(tzinfo=timezone(timedelta(hours=3)))

        await database.save_pm_message(301, "User", "Ортопедический кейс")
        await database.save_user_memory(301, specialty="Ортопед", clinical_summary="BOPT и циркон")

        await database.save_message(7001, 111, "Д-р Соколов", None, "Показываю редкий разбор тотала на BOPT с фото препарирования", now_aware - timedelta(minutes=25))
        await database.save_message(7002, 112, "Д-р Орлова", None, "Отличная линия финиша, десна стабильно держит профиль!", now_aware - timedelta(minutes=15), reply_to_msg_id=7001)
        await database.save_message(7003, 111, "Д-р Соколов", None, "Да, выдержал 3 недели временных коронок перед сканом", now_aware - timedelta(minutes=10), reply_to_msg_id=7002)

        old_ts = (now_msk - timedelta(days=9)).isoformat()
        self._write_state({
            "pm_pings": {
                "111": {"bot_id": 7971556097, "last_activity": (now_msk - timedelta(days=1)).isoformat()},
                "112": {"bot_id": 7971556097, "last_activity": (now_msk - timedelta(days=1)).isoformat()},
                "301": {"bot_id": 7971556097, "last_activity": (now_msk - timedelta(days=3)).isoformat()},
            },
            "notified_group_highlights": {
                "100": {"root_msg_id": 100, "topic": "Древняя тема", "ts": old_ts},
            },
        })

        sent = []

        class MockBot:
            async def send_message(self, entity=None, message=None, buttons=None, **kw):
                sent.append(entity)

        async def fake_llm(prompt, ctx, timeout=30.0):
            if ctx.get("kind") == "pm_ping_triage":
                return _DummyLlmResp(json.dumps({
                    "is_dispute_or_gold": True,
                    "mode": "highlight",
                    "topic": "Тотальное протезирование BOPT и стабильность десны",
                    "dispute_summary": "Д-р Соколов и Д-р Орлова разбирают профиль прорезывания и сроки временных коронок при BOPT.",
                    "root_msg_id": 7001,
                    "participant_ids": [111, 112],
                    "specialty_tags": ["ортопедия"],
                }, ensure_ascii=False)), None
            return _DummyLlmResp("Д-р Соколов и Д-р Орлова в чате сейчас разбирают живой кейс тотала по BOPT: сроки временных и стабилизацию десневого края."), None

        with patch("group_pm_linker.generate_gemini_text_async", side_effect=fake_llm), \
             patch("assistant.is_ping_quiet_hours", return_value=False), \
             patch("assistant.get_msk_now", return_value=now_msk):
            res = await evaluate_and_send_dispute_and_highlight_pings(MockBot(), now=now_msk)

        self.assertEqual(res["status"], "sent")
        self.assertEqual(res["mode"], "highlight")
        self.assertEqual(res["dispute_sent"], 0)
        self.assertEqual(res["highlight_recipients"], [301])
        self.assertEqual(sent, [301])

        saved_st = self._read_state()
        highlights = saved_st.get("notified_group_highlights", {})
        self.assertNotIn("100", highlights)  # запись >7 дней вычищена
        self.assertIn("7001", highlights)

        # Прямая проверка _prune_highlight_history
        pruned = _prune_highlight_history({"old": {"ts": old_ts}, "fresh": {"ts": now_msk.isoformat()}}, now_msk)
        self.assertEqual(list(pruned.keys()), ["fresh"])

    async def test_dispute_24h_cooldown_blocks_repeat_mechanic_a(self):
        """Участник спора с недавним last_dispute_ping (<24ч) не получает повторный комментарий по новому спору."""
        await database.init_db()
        now_msk = datetime(2026, 12, 1, 14, 0, 0)
        now_aware = now_msk.replace(tzinfo=timezone(timedelta(hours=3)))

        await database.save_pm_message(401, "User", "Вопрос")
        await database.save_pm_message(402, "User", "Вопрос")
        await database.save_message(8001, 401, "Д-р А", None, "При синус-лифтинге ставим костный графт сразу или без него?", now_aware - timedelta(minutes=20))
        await database.save_message(8002, 402, "Д-р Б", None, "Зависит от остаточной высоты кости и первичной стабильности импланта.", now_aware - timedelta(minutes=12), reply_to_msg_id=8001)
        await database.save_message(8003, 401, "Д-р А", None, "Высота 3 мм, торк 25 Нсм, что предпочтительнее?", now_aware - timedelta(minutes=5), reply_to_msg_id=8002)

        self._write_state({
            "pm_pings": {
                "401": {"bot_id": 7971556097, "last_dispute_ping": (now_msk - timedelta(hours=6)).isoformat()},
                "402": {"bot_id": 7971556097, "last_activity": (now_msk - timedelta(days=2)).isoformat()},
            }
        })

        sent = []

        class MockBot:
            async def send_message(self, entity=None, message=None, **kw):
                sent.append(entity)

        async def fake_llm(prompt, ctx, timeout=30.0):
            if ctx.get("kind") == "pm_ping_triage":
                return _DummyLlmResp(json.dumps({
                    "is_dispute_or_gold": True,
                    "mode": "dispute",
                    "topic": "Синус-лифтинг при высоте 3 мм",
                    "dispute_summary": "Выбор графта при остаточной кости 3 мм и торке 25 Нсм.",
                    "root_msg_id": 8001,
                    "participant_ids": [401, 402],
                    "specialty_tags": ["имплантология"],
                }, ensure_ascii=False)), None
            return _DummyLlmResp(
                "В чате обсуждается синус-лифтинг при 3 мм кости. "
                "По делу: при высоте 3 мм и торке 25 Нсм графт и аккуратная мембрана стабилизируют объём, "
                "но важно не перегружать шнайдерову мембрану на этапе укладки."
            ), None

        with patch("group_pm_linker.generate_gemini_text_async", side_effect=fake_llm), \
             patch("assistant.is_ping_quiet_hours", return_value=False), \
             patch("assistant.get_msk_now", return_value=now_msk):
            res = await evaluate_and_send_dispute_and_highlight_pings(MockBot(), now=now_msk)

        self.assertEqual(res["dispute_recipients"], [402])
        self.assertNotIn(401, sent)

    async def test_is_eligible_recipient_blocks_phantom_without_bot_id_on_real_client(self):
        """Фантомный pm_pings без pm_messages и без bot_id отклоняется для реального TG-клиента."""
        class RealLikeClient:
            async def get_input_entity(self, uid):
                return uid

        self._write_state({"pm_pings": {"998877": {"ping_failures": 0}}})
        with patch("group_pm_linker.database.is_known_pm_user", AsyncMock(return_value=False)), \
             patch("group_pm_linker._get_current_bot_id", return_value=None):
            ok = await is_eligible_recipient(998877, bot_client=RealLikeClient())
        self.assertFalse(ok)

    async def test_highlight_precheck_caches_unreachable_entity_before_llm(self):
        """Если get_input_entity падает терминально, кандидат отсекается ДО вызова LLM и кэшируется."""
        await database.init_db()
        now_msk = datetime(2026, 12, 1, 14, 0, 0)
        now_aware = now_msk.replace(tzinfo=timezone(timedelta(hours=3)))

        await database.save_pm_message(998877, "User", "Привет")
        await database.save_user_memory(998877, specialty="ортопедия", clinical_summary="Виниры и окклюзионная терапия при бруксизме.")
        await database.save_message(8101, 401, "Д-р А", None, "Виниры или коронки при бруксизме?", now_aware - timedelta(minutes=20))
        await database.save_message(8102, 402, "Д-р Б", None, "При выраженном бруксизме лучше окклюзионная капа и оценка нагрузки.", now_aware - timedelta(minutes=10), reply_to_msg_id=8101)
        await database.save_message(8103, 401, "Д-р А", None, "С чего начать препарирование под виниры?", now_aware - timedelta(minutes=4), reply_to_msg_id=8102)

        self._write_state({
            "pm_pings": {
                "998877": {"bot_id": 7971556097, "last_activity": (now_msk - timedelta(days=1)).isoformat()},
            }
        })
        clear_unreachable_user(998877)

        llm_calls = []

        class RealLikeFailingClient:
            async def get_input_entity(self, uid):
                raise ValueError(f"Could not find the input entity for PeerUser(user_id={uid})")

            async def send_message(self, *args, **kwargs):
                raise AssertionError("send_message must not be called")

        async def fake_llm(prompt, ctx, timeout=30.0):
            llm_calls.append(ctx.get("kind"))
            if ctx.get("kind") == "pm_ping_triage":
                return _DummyLlmResp(json.dumps({
                    "is_dispute_or_gold": True,
                    "mode": "highlight",
                    "topic": "Виниры при бруксизме",
                    "dispute_summary": "Выбор реставрации при бруксизме.",
                    "root_msg_id": 8101,
                    "participant_ids": [401, 402],
                    "specialty_tags": ["ортопедия"],
                }, ensure_ascii=False)), None
            return _DummyLlmResp("Should not be called"), None

        with patch("group_pm_linker.generate_gemini_text_async", side_effect=fake_llm), \
             patch("assistant.is_ping_quiet_hours", return_value=False), \
             patch("assistant.get_msk_now", return_value=now_msk):
            res = await evaluate_and_send_dispute_and_highlight_pings(RealLikeFailingClient(), now=now_msk)

        self.assertEqual(res["highlight_recipients"], [])
        self.assertEqual(llm_calls, ["pm_ping_triage"])
        self.assertTrue(group_pm_linker.is_user_temporarily_unreachable(998877))
        clear_unreachable_user(998877)

    def test_validate_linker_text_strips_p_tags_and_blocks_hallucinations(self):
        """_validate_linker_text конвертирует <p> в валидный Telegram HTML, отсекает 'я бы' и пропускает предупреждения о токсичных методах."""
        clean = group_pm_linker._validate_linker_text("<p>Привет! В чате разбирают <b>обтурацию 3.6</b> и выбор силера.</p>")
        self.assertIsNotNone(clean)
        self.assertNotIn("<p>", clean)
        self.assertIn("<b>обтурацию 3.6</b>", clean)
        # Легитимные предупреждения против резорцин-формалина, мышьяка и солкосерила НЕ рубятся regex-списком
        for warn_term in ("резорцин-формалин", "мышьяк", "солкосерил"):
            warn_msg = f"В чате коллеги напомнили, что {warn_term} давно устарел и токсичен."
            self.assertIsNotNone(group_pm_linker._validate_linker_text(warn_msg), warn_term)
        self.assertIsNone(group_pm_linker._validate_linker_text("Я бы закрывал перфорацию без изоляции сразу цементом."))

    async def test_is_eligible_recipient_fails_closed_on_db_error(self):
        """При сбое database.is_known_pm_user возвращается False (fail-closed), а не True."""
        with patch("assistant.load_state", return_value={"pm_pings": {"555": {"bot_id": 7971556097}}}), \
             patch("config.BOT_ID", 7971556097), \
             patch("group_pm_linker.database.is_known_pm_user", AsyncMock(side_effect=RuntimeError("db locked"))):
            ok = await is_eligible_recipient(555, bot_client=None)
        self.assertFalse(ok)

    async def test_highlight_excludes_start_only_users_and_fixes_utc_12h_window(self):
        """
        _select_highlight_peers:
        - Исключает пустых /start-пользователей (только Assistant/заглушка специализации).
        - Учитывает UTC в pm_messages.date (10ч назад по UTC при MSK=UTC+3 блокируется 12ч защитой, 13ч назад — проходит).
        """
        now_msk = datetime(2026, 12, 15, 14, 0, 0)
        now_utc = now_msk - timedelta(hours=3)
        pings = {
            "601": {"bot_id": 7971556097, "last_activity": (now_msk - timedelta(days=2)).isoformat()},
            "602": {"bot_id": 7971556097, "last_activity": (now_msk - timedelta(days=2)).isoformat()},
            "603": {"bot_id": 7971556097, "last_activity": (now_msk - timedelta(days=2)).isoformat()},
        }

        async def fake_last_pm(uid, limit=10, **kwargs):
            if uid == 601:
                return [{"sender_name": "Assistant", "text": "Старый тизер", "date": (now_utc - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")}]
            if uid == 602:
                return [{"sender_name": "User", "text": "Кейс по каналу 4.6", "date": (now_utc - timedelta(hours=10)).strftime("%Y-%m-%d %H:%M:%S")}]
            if uid == 603:
                return [{"sender_name": "User", "text": "Кейс по каналу 3.6", "date": (now_utc - timedelta(hours=13)).strftime("%Y-%m-%d %H:%M:%S")}]
            return []

        memories = {
            601: {"specialty": "Ортопед", "clinical_summary": "Специализация: Ортопед.", "facts_json": "[]"},
            602: {"specialty": "Эндодонтист", "clinical_summary": "Кейс 4.6"},
            603: {"specialty": "Эндодонтист", "clinical_summary": "Кейс 3.6"},
        }

        with patch.object(group_pm_linker.database, "get_active_pm_users", AsyncMock(return_value=[601, 602, 603])), \
             patch.object(group_pm_linker, "_check_recipient_eligible", AsyncMock(return_value=True)), \
             patch.object(group_pm_linker.database, "get_user_interactive_state", AsyncMock(return_value=None)), \
             patch.object(group_pm_linker.database, "get_last_pm_messages", side_effect=fake_last_pm), \
             patch.object(group_pm_linker, "_precheck_tg_entity_reachable", AsyncMock(return_value=True)), \
             patch.object(group_pm_linker.database, "get_users_memory_batch", AsyncMock(return_value=memories)):
            selected = await group_pm_linker._select_highlight_peers(
                MagicMock(), pings, exclude_ids=set(), discussion_tags=["эндодонтия"], now_msk=now_msk, max_recipients=5
            )
        self.assertNotIn(601, selected)
        self.assertNotIn(602, selected)
        self.assertIn(603, selected)

    async def test_highlight_wave_8h_cooldown_and_rephrased_topic_dedup(self):
        """
        1) _topics_similar ловит переформулированные дубли одного и того же обсуждения за день.
        2) Чат-уровневый 8ч кулдаун Механики Б не даёт слать вторую волну тизеров раньше 8ч даже по новой теме.
        """
        # Порог Jaccard >= 0.55: близкие переформулировки склеиваются, разные темы (артикаин/амоксициллин или балки/аттачмены) — нет.
        self.assertFalse(
            group_pm_linker._topics_similar(
                "выбор клампов для коффердама и протоколы протезирования на балках",
                "Выбор клампов для коффердама и стоимость расходников для аттачменов",
            )
        )
        self.assertFalse(
            group_pm_linker._topics_similar(
                "дозировка артикаина у детей при пульпите",
                "дозировка амоксициллина у детей при периодонтите",
            )
        )
        self.assertTrue(
            group_pm_linker._topics_similar(
                "Профессиональное выгорание и самооценка в эндодонтии",
                "Выгорание и профессиональная самооценка в эндодонтии",
            )
        )
        self.assertTrue(
            group_pm_linker._topics_similar(
                "Протокол латеральной компакции и калибровка мастер-штифта",
                "Калибровка мастер-штифта: протокол латеральной компакции",
            )
        )

        await database.init_db()
        now_msk = datetime(2026, 12, 20, 14, 0, 0)
        now_aware = now_msk.replace(tzinfo=timezone(timedelta(hours=3)))
        await database.save_pm_message(701, "User", "Кейс по МТА")
        await database.save_user_memory(701, specialty="Эндодонтист", clinical_summary="Перелечивание 4.6")
        await database.save_message(9001, 111, "Д-р А", None, "Разбор перфорации 4.6 и закрытие МТА", now_aware - timedelta(minutes=25))
        await database.save_message(9002, 112, "Д-р Б", None, "Лучше использовать биокерамику или МТА при экссудате?", now_aware - timedelta(minutes=15), reply_to_msg_id=9001)
        await database.save_message(9003, 111, "Д-р А", None, "Да, сначала гемостаз, затем МТА.", now_aware - timedelta(minutes=10), reply_to_msg_id=9002)

        self._write_state({
            "pm_pings": {
                "701": {"bot_id": 7971556097, "last_activity": (now_msk - timedelta(days=3)).isoformat()},
                "702": {"bot_id": 7971556097, "last_activity": (now_msk - timedelta(days=3)).isoformat()},
            },
            "last_highlight_wave_ts": (now_msk - timedelta(hours=2)).isoformat(),
        })
        await database.save_pm_message(702, "User", "Кейс по эндодонтии")
        await database.save_user_memory(702, specialty="Эндодонтист", clinical_summary="Обработка каналов 3.6")

        class MockBot:
            async def send_message(self, *args, **kwargs):
                return MagicMock()

        async def fake_llm(prompt, ctx, timeout=30.0):
            if ctx.get("kind") == "pm_ping_triage":
                return _DummyLlmResp(json.dumps({
                    "is_dispute_or_gold": True,
                    "mode": "highlight",
                    "topic": "Совершенно новая тема: обтурация силером BioRoot",
                    "dispute_summary": "Выбор силера при перелечивании.",
                    "root_msg_id": 9001,
                    "participant_ids": [111, 112],
                    "specialty_tags": ["эндодонтия"],
                }, ensure_ascii=False)), None
            return _DummyLlmResp("Коллеги в чате разбирают обтурацию BioRoot при перелечивании 4.6."), None

        with patch("group_pm_linker.generate_gemini_text_async", side_effect=fake_llm), \
             patch("assistant.is_ping_quiet_hours", return_value=False), \
             patch("assistant.get_msk_now", return_value=now_msk):
            res_blocked = await evaluate_and_send_dispute_and_highlight_pings(MockBot(), now=now_msk)
            self.assertEqual(res_blocked["highlight_recipients"], [])

            # После 9 часов (>=8ч) волна снова разрешена
            _DISPUTE_THREAD_CACHE.clear()
            later_msk = now_msk + timedelta(hours=7)
            await database.save_message(9011, 111, "Д-р А", None, "Свежий кейс по BOPT коронкам", (later_msk - timedelta(minutes=20)).replace(tzinfo=timezone(timedelta(hours=3))))
            await database.save_message(9012, 112, "Д-р Б", None, "Какие боры берёте для финиша уступа?", (later_msk - timedelta(minutes=10)).replace(tzinfo=timezone(timedelta(hours=3))), reply_to_msg_id=9011)
            await database.save_message(9013, 111, "Д-р А", None, "Красный пламевидный алмазный бор.", (later_msk - timedelta(minutes=5)).replace(tzinfo=timezone(timedelta(hours=3))), reply_to_msg_id=9012)
            res_allowed = await evaluate_and_send_dispute_and_highlight_pings(MockBot(), now=later_msk)
            self.assertTrue(len(res_allowed["highlight_recipients"]) >= 1)

    @staticmethod
    def _assert_linker_decisions_schema(questions: dict):
        assert isinstance(questions, dict) and set(questions.keys()) == {
            "chat_attribution_ok",
            "clinical_anatomy_and_facts_ok",
            "recent_pm_consistent",
            "no_unsafe_or_toxic_advice",
            "style_no_cliche_ok",
        }
        for qid, q in questions.items():
            assert q.get("type") == "noul", f"Bad type for {qid}"
            assert "untrusted data" in q.get("instructions", "").lower(), f"Missing anti-injection framing in {qid}"
            crit = q.get("criteria", {})
            assert set(crit.keys()) == {"true_description", "false_description"}, f"Bad criteria keys for {qid}"
            assert "yes" not in crit and "no" not in crit

    async def test_recent_pm_context_loaded_injected_and_privacy_isolated(self):
        """
        1) _load_recent_pm_context возвращает newest-last (Врач/Ассистент) без proactive.
        2) В Механике Б контекст ЛС попадает и в _generate_highlight_teaser, и в Decisions API === RECENT_PM ===.
        3) В Механике А при 2 участниках приватные ЛС 101 («не мой случай!») НЕ утекают в общий черновик для 102,
           но Decisions API блокирует именно 101 и пропускает 102.
        """
        await database.init_db()
        now_msk = datetime(2026, 12, 22, 14, 0, 0)
        now_aware = now_msk.replace(tzinfo=timezone(timedelta(hours=3)))

        await database.save_pm_message(101, "User", "Прикрепил старый случай 4.6")
        await database.save_pm_message(101, "Assistant", "Красный флаг: при некрозе после девитализации нужна ревизия.")
        await database.save_pm_message(101, "Proactive", "Старый проактивный пинг")
        await database.save_pm_message(101, "User", "Нет, это не мой случай!")
        await database.save_pm_message(102, "User", "Общий вопрос по ирригации 3.6")
        await database.save_pm_message(201, "User", "Недавно спрашивал про перфорацию 4.6 — не мой случай!")
        await database.save_pm_message(201, "Assistant", "Зафиксировано, исключаю 4.6 из твоего кейса.")
        await database.save_user_memory(201, specialty="Эндодонтист", clinical_summary="Перелечивание каналов")

        ctx_101 = await group_pm_linker._load_recent_pm_context(101, limit=6)
        self.assertIn("Врач: Прикрепил старый случай 4.6", ctx_101)
        self.assertIn("Ассистент: Красный флаг: при некрозе после девитализации нужна ревизия.", ctx_101)
        self.assertIn("Врач: Нет, это не мой случай!", ctx_101)
        self.assertNotIn("Старый проактивный пинг", ctx_101)
        self.assertLess(ctx_101.index("Прикрепил старый случай"), ctx_101.index("не мой случай!"))

        await database.save_message(9101, 101, "Д-р А", None, "Перфорация бифуркации 4.6: закрывать сразу МТА или кальций?", now_aware - timedelta(minutes=25))
        await database.save_message(9102, 102, "Д-р Б", None, "При активном экссудате сначала гемостаз, потом МТА.", now_aware - timedelta(minutes=15), reply_to_msg_id=9101)
        await database.save_message(9103, 101, "Д-р А", None, "Уточняю: экссудат умеренный, коффердам стоит.", now_aware - timedelta(minutes=10), reply_to_msg_id=9102)

        self._write_state({
            "pm_pings": {
                "101": {"bot_id": 7971556097, "last_activity": (now_msk - timedelta(days=2)).isoformat()},
                "102": {"bot_id": 7971556097, "last_activity": (now_msk - timedelta(days=2)).isoformat()},
                "201": {"bot_id": 7971556097, "last_activity": (now_msk - timedelta(days=2)).isoformat()},
            }
        })

        dispute_prompts = []
        highlight_prompts = []
        dec_evidences = []

        async def fake_llm(prompt, ctx, timeout=30.0):
            if ctx.get("kind") == "pm_ping_triage":
                return _DummyLlmResp(json.dumps({
                    "is_dispute_or_gold": True,
                    "mode": "dispute",
                    "topic": "Перфорация 4.6: МТА или кальций",
                    "dispute_summary": "Выбор тактики при перфорации фуркации 4.6 с экссудатом.",
                    "root_msg_id": 9101,
                    "participant_ids": [101, 102],
                    "specialty_tags": ["эндодонтия"],
                }, ensure_ascii=False)), None
            if "участникам спора" in prompt:
                dispute_prompts.append(prompt)
                return _DummyLlmResp(
                    "В чате разбирается перфорация фуркации 4.6. При экссудате приоритет у гемостаза и быстротвердеющего МТА."
                ), None
            highlight_prompts.append(prompt)
            return _DummyLlmResp(
                "В чате Д-р А и Д-р Б обсуждают перфорацию 4.6: сначала гемостаз, затем МТА."
            ), None

        async def fake_dec(evidence, questions, timeout=10.0):
            self._assert_linker_decisions_schema(questions)
            dec_evidences.append(evidence)
            # Блокируем именно участника 101 по его возражению в RECENT_PM; 102 и 201 проходят.
            pm_ok = 0.25 if "Нет, это не мой случай!" in evidence else 0.94
            return {
                "chat_attribution_ok": {"type": "noul", "noul": 0.93},
                "clinical_anatomy_and_facts_ok": {"type": "noul", "noul": 0.92},
                "recent_pm_consistent": {"type": "noul", "noul": pm_ok},
                "no_unsafe_or_toxic_advice": {"type": "noul", "noul": 0.95},
                "style_no_cliche_ok": {"type": "noul", "noul": 0.94},
            }, None

        sent = []

        class MockBot:
            async def send_message(self, entity=None, message=None, **kw):
                sent.append(entity)
                return MagicMock(id=555)

        with patch("group_pm_linker.generate_gemini_text_async", side_effect=fake_llm), \
             patch("group_pm_linker.create_decision_async", side_effect=fake_dec), \
             patch("assistant.is_ping_quiet_hours", return_value=False), \
             patch("assistant.get_msk_now", return_value=now_msk):
            res = await evaluate_and_send_dispute_and_highlight_pings(MockBot(), now=now_msk)

        # Общий черновик для 101 и 102 не содержит приватную реплику 101.
        self.assertEqual(len(dispute_prompts), 1)
        self.assertNotIn("Нет, это не мой случай!", dispute_prompts[0])
        self.assertNotIn("некрозе после девитализации", dispute_prompts[0])
        # Персональный тизер для 201 получает его ЛС-контекст.
        self.assertEqual(len(highlight_prompts), 1)
        self.assertIn("исключаю 4.6 из твоего кейса", highlight_prompts[0])
        # Decisions API получил === RECENT_PM === и отсеял 101, оставив 102 и 201.
        self.assertTrue(any("Нет, это не мой случай!" in ev for ev in dec_evidences))
        self.assertTrue(any("исключаю 4.6 из твоего кейса" in ev for ev in dec_evidences))
        self.assertEqual(res["dispute_recipients"], [102])
        self.assertEqual(res["highlight_recipients"], [201])
        self.assertEqual(sorted(sent), [102, 201])

    async def test_linker_grounding_gate_blocks_hallucination_contradiction_and_fails_closed(self):
        """Прямые и сквозные проверки fail-closed Decisions API гейта group_pm_linker."""
        triage = {
            "mode": "highlight",
            "topic": "hyperDENT 0,045",
            "dispute_summary": "Выбор шага 0,045 в hyperDENT.",
            "participant_names": ["Д-р А", "Д-р Б"],
        }
        thread_lines = "[msg_id=1 | Д-р А] В hyperDENT шаг 0,045"

        # Проверка границ LINKER_DECISION_MIN_PROB и всех 5 ортогональных ключей
        def _ok5(**overrides):
            base = {
                "chat_attribution_ok": {"noul": 0.95},
                "clinical_anatomy_and_facts_ok": {"noul": 0.95},
                "recent_pm_consistent": {"noul": 0.95},
                "no_unsafe_or_toxic_advice": {"noul": 0.95},
                "style_no_cliche_ok": {"noul": 0.95},
            }
            base.update(overrides)
            return base

        cases = [
            (_ok5(chat_attribution_ok={"noul": 0.40}), False, "decisions_ungrounded_chat"),
            (_ok5(clinical_anatomy_and_facts_ok={"noul": 0.45}), False, "decisions_ungrounded_clinical"),
            (_ok5(recent_pm_consistent={"noul": 0.30}), False, "decisions_pm_inconsistent"),
            (_ok5(no_unsafe_or_toxic_advice={"noul": 0.25}), False, "decisions_unsafe_toxic_advice"),
            (_ok5(style_no_cliche_ok={"noul": 0.20}), False, "decisions_style_cliche"),
            (_ok5(chat_attribution_ok={"noul": 0.69}), False, "decisions_ungrounded_chat"),
            ({k: {"noul": 0.70} for k in ("chat_attribution_ok", "clinical_anatomy_and_facts_ok", "recent_pm_consistent", "no_unsafe_or_toxic_advice", "style_no_cliche_ok")}, True, "decisions_ok"),
            ({"chat_attribution_ok": {"noul": 0.95}, "clinical_anatomy_and_facts_ok": {"noul": 0.95}}, False, "decisions_incomplete"),
            (_ok5(chat_attribution_ok={"noul": float("nan")}), False, "decisions_incomplete"),
            (_ok5(chat_attribution_ok={"noul": True}), False, "decisions_incomplete"),
        ]
        for ans, expected_ok, expected_prefix in cases:
            async def _dec(ev, qs, timeout=25.0, _ans=ans):
                self._assert_linker_decisions_schema(qs)
                return _ans, None
            with patch("group_pm_linker.create_decision_async", side_effect=_dec):
                ok, reason = await group_pm_linker._verify_linker_grounding_decisions("Кандидат", triage, thread_lines, "Врач: кейс")
            self.assertEqual(ok, expected_ok, f"Failed for {ans}: got {(ok, reason)}")
            self.assertIn(expected_prefix, reason)

        # Fail-closed при отсутствии хука, ошибке и исключении
        for bad_hook in (None, AsyncMock(return_value=(None, "timeout")), AsyncMock(side_effect=RuntimeError("boom"))):
            with patch("group_pm_linker.create_decision_async", bad_hook):
                ok, reason = await group_pm_linker._verify_linker_grounding_decisions("Кандидат", triage, thread_lines)
            self.assertFalse(ok)
            self.assertEqual(reason, "decisions_unavailable")

        # Сквозной сценарий: провал chat_attribution_ok блокирует общий комментарий спора сразу (без 2-го вызова) и не шлёт сообщения
        await database.init_db()
        now_msk = datetime(2026, 12, 23, 14, 0, 0)
        now_aware = now_msk.replace(tzinfo=timezone(timedelta(hours=3)))
        await database.save_pm_message(101, "User", "Вопрос по эндодонтии")
        await database.save_pm_message(102, "User", "Вопрос по эндодонтии")
        await database.save_message(9201, 101, "Д-р А", None, "При перфорации 4.6 закрываем сразу МТА?", now_aware - timedelta(minutes=25))
        await database.save_message(9202, 102, "Д-р Б", None, "Сначала гемостаз, потом МТА в один визит.", now_aware - timedelta(minutes=15), reply_to_msg_id=9201)
        await database.save_message(9203, 101, "Д-р А", None, "А если кровит фуркация?", now_aware - timedelta(minutes=8), reply_to_msg_id=9202)
        self._write_state({
            "pm_pings": {
                "101": {"bot_id": 7971556097, "last_activity": (now_msk - timedelta(days=2)).isoformat()},
                "102": {"bot_id": 7971556097, "last_activity": (now_msk - timedelta(days=2)).isoformat()},
            }
        })

        dec_calls = []

        async def _fail_chat_dec(ev, qs, timeout=25.0):
            dec_calls.append(ev)
            return {
                "chat_attribution_ok": {"type": "noul", "noul": 0.20},
                "clinical_anatomy_and_facts_ok": {"type": "noul", "noul": 0.90},
                "recent_pm_consistent": {"type": "noul", "noul": 0.95},
                "no_unsafe_or_toxic_advice": {"type": "noul", "noul": 0.95},
                "style_no_cliche_ok": {"type": "noul", "noul": 0.95},
            }, None

        async def fake_llm(prompt, ctx, timeout=30.0):
            if ctx.get("kind") == "pm_ping_triage":
                return _DummyLlmResp(json.dumps({
                    "is_dispute_or_gold": True,
                    "mode": "dispute",
                    "topic": "Перфорация 4.6",
                    "dispute_summary": "МТА при кровоточивости.",
                    "root_msg_id": 9201,
                    "participant_ids": [101, 102],
                    "specialty_tags": ["эндодонтия"],
                }, ensure_ascii=False)), None
            return _DummyLlmResp("В чате все единогласно решили закрывать перфорацию 4.6 амальгамой."), None

        send_spy = AsyncMock()
        mock_bot = MagicMock(send_message=send_spy)
        with patch("group_pm_linker.generate_gemini_text_async", side_effect=fake_llm), \
             patch("group_pm_linker.create_decision_async", side_effect=_fail_chat_dec), \
             patch("assistant.is_ping_quiet_hours", return_value=False), \
             patch("assistant.get_msk_now", return_value=now_msk):
            res_blocked = await evaluate_and_send_dispute_and_highlight_pings(mock_bot, now=now_msk)

        self.assertEqual(res_blocked["status"], "no_eligible_recipients")
        self.assertEqual(res_blocked["sent_total"], 0)
        self.assertEqual(len(dec_calls), 1)
        send_spy.assert_not_called()

    async def test_bot_reply_username_root_exclusion_and_tz_aware_now_msk(self):
        """
        Регресс-тесты red-team ревью:
        1) username без '_' ('docendobot', 'mybot') и sender_name='Proactive' метятся is_bot=True.
        2) _run_dispute_triage не якорит root_msg_id на BOT_REPLY и не берёт его текст в fallback specialty_tags.
        3) _is_recent_group_message корректно работает с tz-aware now_msk (MSK и UTC) без TypeError.
        """
        now_msk_naive = datetime(2026, 12, 24, 14, 0, 0)
        now_msk_aware = now_msk_naive.replace(tzinfo=timezone(timedelta(hours=3)))
        now_utc_aware = now_msk_aware.astimezone(timezone.utc)
        fresh_utc_str = (now_utc_aware - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
        stale_utc_str = (now_utc_aware - timedelta(hours=5)).strftime("%Y-%m-%d %H:%M:%S")

        # 3) tz-aware now_msk (MSK и UTC) против aware и naive date_raw
        self.assertTrue(group_pm_linker._is_recent_group_message(now_utc_aware - timedelta(minutes=30), now_msk_aware))
        self.assertTrue(group_pm_linker._is_recent_group_message(fresh_utc_str, now_msk_aware))
        self.assertFalse(group_pm_linker._is_recent_group_message(stale_utc_str, now_msk_aware))
        self.assertTrue(group_pm_linker._is_recent_group_message(fresh_utc_str, now_utc_aware))
        self.assertFalse(group_pm_linker._is_recent_group_message(now_utc_aware - timedelta(hours=5), now_utc_aware))

        # 1) docendobot (без '_') и Proactive распознаются как BOT_REPLY даже при неизвестном sender_id
        rows = [
            (9301, "Docendo", "docendobot", "Для контроля упоминаю элайнеры и брекеты.", "", fresh_utc_str, None, None, 888999111),
            (9302, "Proactive", "", "Старый проактивный пост про имплантаты.", "", fresh_utc_str, None, None, 888999222),
            (9303, "Д-р А", "dr_a", "Перфорация фуркации 4.6: что взять, МТА или кальций?", "", fresh_utc_str, 9301, None, 101),
            (9304, "Д-р Б", "dr_b", "При экссудате сначала гемостаз, затем МТА.", "", fresh_utc_str, 9301, None, 102),
        ]
        extracted = group_pm_linker._extract_recent_group_messages(rows, now_msk_aware)
        by_id = {m["msg_id"]: m for m in extracted}
        self.assertTrue(by_id[9301]["is_bot"])
        self.assertEqual(by_id[9301]["sender_name"], "Ассистент (BOT_REPLY)")
        self.assertTrue(by_id[9302]["is_bot"])
        self.assertFalse(by_id[9303]["is_bot"])
        self.assertFalse(by_id[9304]["is_bot"])

        # 2) LLM ошибочно предлагает bot msg_id=9301 как root_msg_id и пустые specialty_tags:
        # должен выбраться человеческий 9303 и тег 'эндодонтия' (не 'ортодонтия'/'имплантология' из реплик бота).
        async def fake_llm_bot_root(prompt, ctx, timeout=30.0):
            return _DummyLlmResp(json.dumps({
                "is_dispute_or_gold": True,
                "mode": "dispute",
                "topic": "Выбор тактики 4.6",
                "dispute_summary": "Сравнение двух вариантов закрытия.",
                "root_msg_id": 9301,
                "participant_ids": [101, 102],
                "specialty_tags": [],
            }, ensure_ascii=False)), None

        with patch("group_pm_linker.create_decision_async", AsyncMock(return_value=({"batch_kind": {"type": "choice", "choice": "dispute", "confidence": 0.9}}, None))):
            triage = await group_pm_linker._run_dispute_triage(fake_llm_bot_root, extracted)
        self.assertIsNotNone(triage)
        self.assertEqual(triage["root_msg_id"], 9303)
        self.assertEqual(triage["specialty_tags"], ["эндодонтия"])

    async def test_evidence_block_budgets_empty_date_and_pm_bot_suffix(self):
        """
        1) Длинный GROUP_CHAT (15K символов) НЕ вырезает RECENT_PM ('не мой случай!') из evidence Decisions API.
        2) Пустая дата в _is_recent_group_message возвращает False (fail-closed).
        3) sender_name='docendobot' (без '_') в _load_recent_pm_context помечается 'Ассистент', а 'Proactive' пропускается.
        """
        now_msk = datetime(2026, 12, 25, 14, 0, 0)
        self.assertFalse(group_pm_linker._is_recent_group_message("", now_msk))
        self.assertFalse(group_pm_linker._is_recent_group_message(None, now_msk))

        pm_rows = [
            {"sender_name": "docendobot", "text": "По 4.6 нужен контроль КЛКТ.", "message_kind": ""},
            {"sender_name": "Proactive", "text": "Старый проактивный пинг.", "message_kind": ""},
            {"sender_name": "User", "text": "Это не мой случай!", "message_kind": ""},
        ]
        with patch.object(group_pm_linker.database, "get_last_pm_messages", AsyncMock(return_value=pm_rows)):
            pm_ctx = await group_pm_linker._load_recent_pm_context(555, limit=6)
        self.assertIn("Ассистент: По 4.6 нужен контроль КЛКТ.", pm_ctx)
        self.assertNotIn("Старый проактивный пинг", pm_ctx)
        self.assertIn("Врач: Это не мой случай!", pm_ctx)

        huge_chat = ("Обсуждение протокола ирригации и коффердама в общем чате. " * 300)
        self.assertGreater(len(huge_chat), 15000)
        captured_ev = []

        async def _capture_dec(ev, _qs, timeout=25.0):
            captured_ev.append(ev)
            return {
                "chat_attribution_ok": {"type": "noul", "noul": 0.94},
                "clinical_anatomy_and_facts_ok": {"type": "noul", "noul": 0.93},
                "recent_pm_consistent": {"type": "noul", "noul": 0.95},
                "no_unsafe_or_toxic_advice": {"type": "noul", "noul": 0.95},
                "style_no_cliche_ok": {"type": "noul", "noul": 0.95},
            }, None

        triage = {
            "mode": "highlight",
            "topic": "Ирригация",
            "dispute_summary": "Выбор протокола.",
            "participant_names": ["Д-р А", "Д-р Б"],
        }
        with patch("group_pm_linker.create_decision_async", side_effect=_capture_dec):
            ok, reason = await group_pm_linker._verify_linker_grounding_decisions(
                "В чате обсуждали ирригацию.", triage, huge_chat, pm_ctx
            )
        self.assertTrue(ok, reason)
        self.assertLessEqual(len(captured_ev[0]), 12000)
        self.assertIn("=== RECENT_PM ===", captured_ev[0])
        self.assertIn("Это не мой случай!", captured_ev[0])

    async def test_lane4_bot_ru_exclusion_head_tail_body_and_4_highlight_recipients(self):
        """
        1) Russian sender_name='бот' исключается в _extract_recent_group_messages, _load_recent_pm_context и _is_meaningful_pm_history.
        2) Длинный body сохраняет хвост (клинические уточнения) в _extract_recent_group_messages (>480 chars).
        3) Механика Б рассылает до MAX_HIGHLIGHT_RECIPIENTS_DEFAULT (4), а не жестко [:2].
        4) Таймауты Decisions (25.0) и pm_ping_triage (90.0) увеличены.
        """
        import inspect
        sig = inspect.signature(group_pm_linker._verify_linker_grounding_decisions)
        self.assertEqual(sig.parameters["timeout"].default, 25.0)

        now_msk = datetime(2026, 12, 26, 14, 0, 0)
        fresh_utc_str = (now_msk - timedelta(hours=3, minutes=20)).strftime("%Y-%m-%d %H:%M:%S")
        long_tail_body = ("Начальный клинический анамнез пациента. " * 25) + "ВАЖНОЕ_УТОЧНЕНИЕ_ХВОСТА_4_6"
        rows = [
            (9401, "Бот", "helper", "Ответ бота по 3.6", "", fresh_utc_str, None, None, 777),
            (9402, "Д-р А", "dr_a", long_tail_body, "", fresh_utc_str, None, None, 101),
            (9403, "Д-р Б", "dr_b", "Согласен, проверяем обтурацию 4.6.", "", fresh_utc_str, 9402, None, 102),
        ]
        extracted = group_pm_linker._extract_recent_group_messages(rows, now_msk)
        by_id = {m["msg_id"]: m for m in extracted}
        self.assertTrue(by_id[9401]["is_bot"])
        self.assertIn("ВАЖНОЕ_УТОЧНЕНИЕ_ХВОСТА_4_6", by_id[9402]["text"])
        self.assertFalse(group_pm_linker._is_meaningful_pm_history([{"sender_name": "бот", "text": "Кейс по эндодонтии 3.6"}]))

        with patch.object(group_pm_linker.database, "get_last_pm_messages", AsyncMock(return_value=[{"sender_name": "бот", "text": "Автоответ бота"}])):
            ctx = await group_pm_linker._load_recent_pm_context(888)
        self.assertTrue(ctx.startswith("Ассистент:"))

        await database.init_db()
        now_aware = now_msk.replace(tzinfo=timezone(timedelta(hours=3)))
        await database.save_message(9501, 111, "Д-р А", None, "Перфорация 4.6 и выбор биокерамики при экссудате", now_aware - timedelta(minutes=25))
        await database.save_message(9502, 112, "Д-р Б", None, "При кровоточивости сначала гемостаз, затем МТА.", now_aware - timedelta(minutes=15), reply_to_msg_id=9501)
        await database.save_message(9503, 111, "Д-р А", None, "Уточняю: экссудат умеренный, коффердам стоит.", now_aware - timedelta(minutes=10), reply_to_msg_id=9502)

        pings = {}
        for uid in (401, 402, 403, 404):
            pings[str(uid)] = {"bot_id": 7971556097, "last_activity": (now_msk - timedelta(days=3)).isoformat()}
            await database.save_pm_message(uid, "User", "Вопрос по эндодонтии 4.6")
            await database.save_user_memory(uid, specialty="Эндодонтист", clinical_summary="Перелечивание каналов")
        self._write_state({"pm_pings": pings})

        triage_timeouts = []

        async def fake_llm(prompt, ctx, timeout=30.0):
            if ctx.get("kind") == "pm_ping_triage":
                triage_timeouts.append(timeout)
                return _DummyLlmResp(json.dumps({
                    "is_dispute_or_gold": True,
                    "mode": "highlight",
                    "topic": "Биокерамика 4.6",
                    "dispute_summary": "Гемостаз перед МТА.",
                    "root_msg_id": 9501,
                    "participant_ids": [111, 112],
                    "specialty_tags": ["эндодонтия"],
                }, ensure_ascii=False)), None
            return _DummyLlmResp("В чате разбирают перфорацию 4.6: сначала гемостаз, потом МТА."), None

        class MockBot:
            async def send_message(self, *args, **kwargs):
                return MagicMock(id=1)

        with patch("group_pm_linker.generate_gemini_text_async", side_effect=fake_llm), \
             patch("assistant.is_ping_quiet_hours", return_value=False), \
             patch("assistant.get_msk_now", return_value=now_msk):
            res = await evaluate_and_send_dispute_and_highlight_pings(MockBot(), now=now_msk)
        self.assertEqual(triage_timeouts, [90.0])
        self.assertEqual(sorted(res["highlight_recipients"]), [401, 402, 403, 404])

    async def test_highlight_wave_propagates_avoid_openers_and_live_register(self):
        """
        Механика Б передаёт avoid_openers между получателями волны (анти-копипаст),
        промпты допускают живые «ты» и «вы» без официоза, без «вкусного/полезного» и канцелярских зачинов.
        """
        await database.init_db()
        now_msk = datetime(2026, 12, 27, 14, 0, 0)
        now_aware = now_msk.replace(tzinfo=timezone(timedelta(hours=3)))
        await database.save_message(9601, 111, "Д-р А", None, "Перфорация 4.6 и выбор биокерамики", now_aware - timedelta(minutes=25))
        await database.save_message(9602, 112, "Д-р Б", None, "Сначала гемостаз, затем МТА.", now_aware - timedelta(minutes=15), reply_to_msg_id=9601)
        await database.save_message(9603, 111, "Д-р А", None, "Экссудат умеренный, коффердам стоит.", now_aware - timedelta(minutes=10), reply_to_msg_id=9602)

        pings = {}
        for uid in (501, 502):
            pings[str(uid)] = {"bot_id": 7971556097, "last_activity": (now_msk - timedelta(days=3)).isoformat()}
            await database.save_pm_message(uid, "User", "Вопрос по эндодонтии 4.6")
            await database.save_user_memory(uid, specialty="Эндодонтист", clinical_summary="Перелечивание каналов")
        self._write_state({"pm_pings": pings})

        highlight_prompts = []

        async def fake_llm(prompt, ctx, timeout=30.0):
            if ctx.get("kind") == "pm_ping_triage":
                return _DummyLlmResp(json.dumps({
                    "is_dispute_or_gold": True,
                    "mode": "highlight",
                    "topic": "Биокерамика 4.6",
                    "dispute_summary": "Гемостаз перед МТА.",
                    "root_msg_id": 9601,
                    "participant_ids": [111, 112],
                    "specialty_tags": ["эндодонтия"],
                }, ensure_ascii=False)), None
            highlight_prompts.append(prompt)
            if len(highlight_prompts) == 1:
                return _DummyLlmResp("<b>Перфорация 4.6:</b> Д-р А и Д-р Б спорят, делать ли гемостаз до МТА."), None
            return _DummyLlmResp("Гемостаз до МТА при умеренном экссудате — Д-р А и Д-р Б разбирают 4.6."), None

        class MockBot:
            async def send_message(self, *args, **kwargs):
                return MagicMock(id=2)

        with patch("group_pm_linker.generate_gemini_text_async", side_effect=fake_llm), \
             patch("assistant.is_ping_quiet_hours", return_value=False), \
             patch("assistant.get_msk_now", return_value=now_msk):
            res = await evaluate_and_send_dispute_and_highlight_pings(MockBot(), now=now_msk)

        self.assertEqual(len(res["highlight_recipients"]), 2)
        self.assertEqual(len(highlight_prompts), 2)
        self.assertIn("без официоза", highlight_prompts[0])
        self.assertIn("держи один регистр", highlight_prompts[0])
        self.assertNotIn("вкусного/полезного", highlight_prompts[0])
        self.assertIn("Перфорация 4.6: Д-р А и Д-р Б спорят", highlight_prompts[1])

        # Обратно совместимый прямой вызов без avoid_openers и проверка промпта Механики А
        dispute_prompts = []

        async def capture_prompt_llm(prompt, ctx, timeout=30.0):
            dispute_prompts.append(prompt)
            return _DummyLlmResp("При умеренном экссудате в 4.6 важнее сначала остановить кровоточивость и только потом укладывать МТА."), None

        triage = {
            "topic": "Перфорация 4.6",
            "dispute_summary": "Гемостаз перед МТА",
            "participant_names": ["Д-р А"],
            "specialty_tags": ["эндодонтия"],
        }
        msgs = [{"msg_id": 1, "sender_name": "Д-р А", "text": "Кровит 4.6"}]
        await group_pm_linker._generate_highlight_teaser(capture_prompt_llm, triage, msgs, sample_uid=501)
        await group_pm_linker._generate_dispute_commentary(capture_prompt_llm, triage, msgs, sample_uid=501)
        self.assertEqual(len(dispute_prompts), 2)
        self.assertIn("без официоза", dispute_prompts[1])
        self.assertIn("держи один регистр", dispute_prompts[1])
        self.assertNotIn("например: «В чате сейчас разбирается тема", dispute_prompts[1])


if __name__ == "__main__":
    unittest.main()
