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

import asyncio
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import group_pm_linker
from group_pm_linker import (
    format_group_message_link,
    clean_snippet,
    extract_mentions,
    format_reply_notification,
    format_mention_notification,
    format_hot_activity_ping,
    process_group_message_for_pm_pings,
    is_user_temporarily_unreachable,
    clear_unreachable_user,
    _NOTIFIED_MSG_CACHE,
    _USER_LAST_NOTIFIED,
    _UNREACHABLE_USER_CACHE,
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
        self.assertIn("💬 <b>Ответ на ваше сообщение в группе</b>", text)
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
            ev.chat_id = -1001617420995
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

            res2 = await process_group_message_for_pm_pings(MagicMock(), make_ev(3102))
            self.assertEqual(res2["sent_count"], 0)
            self.assertEqual(mock_send.call_count, 1)

        clear_unreachable_user(5969900203)
        self.assertFalse(is_user_temporarily_unreachable(5969900203))

    async def test_is_eligible_recipient_blocks_phantom_without_bot_id_on_real_client(self):
        """Реальный TG-клиент не должен принимать фантомную или чужую запись pm_pings."""
        class RealLikeClient:
            async def get_input_entity(self, uid):
                return uid

        with patch("assistant.load_state", return_value={"pm_pings": {"998877": {"ping_failures": 0}}}), \
             patch("group_pm_linker.database.is_known_pm_user", AsyncMock(return_value=False)), \
             patch("group_pm_linker._get_current_bot_id", return_value=123456):
            ok_missing_bot_id = await group_pm_linker.is_eligible_recipient(998877, bot_client=RealLikeClient())
        self.assertFalse(ok_missing_bot_id)

        with patch("assistant.load_state", return_value={"pm_pings": {"998877": {"ping_failures": 0}}}), \
             patch("group_pm_linker.database.is_known_pm_user", AsyncMock(return_value=False)), \
             patch("group_pm_linker._get_current_bot_id", return_value=None):
            ok_no_config_bot_id = await group_pm_linker.is_eligible_recipient(998877, bot_client=RealLikeClient())
        self.assertFalse(ok_no_config_bot_id)

    def test_outreach_and_linker_sanitize_p_tags_and_isolate_episode(self):
        """Проверяет изоляцию эпизодов >6ч в proactive_outreach и санитизацию <p>/галлюцинаций в linker/outreach."""
        import proactive_outreach
        mixed_msgs = [
            {"sender_name": "User", "date": "2026-12-03 18:37:37", "text": "На боковой поверхности языка язва слизистой полости рта."},
            {"sender_name": "User", "date": "2026-12-09 12:37:33", "text": "Чем лучше закрыть перфорацию корня 3.6?"},
        ]
        prof = proactive_outreach.extract_clinician_outreach_profile(1585054298, recent_messages=mixed_msgs)
        self.assertTrue(prof.has_open_case)
        self.assertIn("перфорацию", prof.open_case_context)
        self.assertNotIn("язва", prof.open_case_context)

        clean_out = proactive_outreach._validate_outreach_text("<p>По 3.6: проверь герметичность MTA и контроль через неделю.</p>")
        self.assertIsNotNone(clean_out)
        self.assertNotIn("<p>", clean_out)
        self.assertIsNone(proactive_outreach._validate_outreach_text("Я бы сразу взял биокерамический сеял для этого канала."))
        self.assertIsNone(proactive_outreach._validate_outreach_text("Протаскивание канала в диапазоне 0,04–0,06 мм³ даёт результат."))

        clean_link = group_pm_linker._validate_linker_text("<p>Привет! В чате разбирают <b>обтурацию 3.6</b> и выбор силера.</p>")
        self.assertIsNotNone(clean_link)
        self.assertNotIn("<p>", clean_link)
        self.assertIsNone(group_pm_linker._validate_linker_text("<p>Коллега, файлы кросса и биокерамический сеял тут лучше всех.</p>"))


if __name__ == "__main__":
    unittest.main()
