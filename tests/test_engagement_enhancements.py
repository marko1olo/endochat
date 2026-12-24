# -*- coding: utf-8 -*-
"""
Тесты вовлеченности и chairside-поверхностей (StomChat / EndoChat).
Проверяет:
1. Реальное распознавание прямых обращений и тегов бота (SUT: check_bot_mention_trigger & strip_bot_mention).
2. Адаптивный кулдаун и volume gate для тихих чатов (velocity <= 5).
3. Расширенный словарь клинических кандидатов для Lifeline.
4. Сохранение мета-правила персоны в assistant.py.
5. Ограничение <= 64 байт UTF-8 для AAE callback_data при длинном вводе.
6. Паритет is_chairside_command и handle_if_chairside_command.
7. Отсутствие дев-жаргона (<5 мс, 0% воды и т.п.) в меню chairside_tools.
8. Регистрацию задач через runtime_guard.create_task и безопасный fallback при ImportError.
"""

import asyncio
import inspect
import os
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import assistant  # noqa: E402
import chairside_tools  # noqa: E402
import config  # noqa: E402
import main  # noqa: E402
import reaction_engine  # noqa: E402
from question_lifeline import is_clinical_question_candidate  # noqa: E402


def _make_group_event(text: str, msg_id: int = 101, sender_id: int = 555001):
    ev = MagicMock()
    ev.chat_id = -1001234567890
    ev.sender_id = sender_id
    ev._sender = None
    ev.message = MagicMock()
    ev.message.id = msg_id
    ev.message.message = text
    ev.message.reply_to_msg_id = None
    ev.message.reply_to = None
    return ev


def _make_callback_event(data_str: str):
    ev = MagicMock()
    ev.data = data_str.encode("utf-8")
    ev.chat_id = -1001234567890
    ev.sender_id = 555001
    ev.edit = AsyncMock()
    ev.answer = AsyncMock()
    return ev


def _btn_data_bytes(btn) -> bytes:
    raw = getattr(btn, "data", b"")
    return raw.encode("utf-8") if isinstance(raw, str) else raw


def _extract_sent_text(call_args) -> str:
    if len(call_args.args) > 1:
        return call_args.args[1]
    return call_args.kwargs.get("message") or call_args.kwargs.get("text") or ""


class TestEngagementEnhancements(unittest.IsolatedAsyncioTestCase):

    async def test_direct_mention_recognition(self):
        """Проверяет реальные SUT распознавания прямых обращений и тегов бота."""
        # 1. strip_bot_mention (граница слова и @mention)
        found1, cleaned1 = main.strip_bot_mention("@endohelp_bot какой силер лучше взять для латералки?")
        self.assertTrue(found1)
        self.assertEqual(cleaned1, "какой силер лучше взять для латералки?")

        found_fake, cleaned_fake = main.strip_bot_mention("@endohelp_bot_old подскажи")
        self.assertFalse(found_fake)
        self.assertEqual(cleaned_fake, "@endohelp_bot_old подскажи")

        found_none, _ = main.strip_bot_mention("Коллеги, кто чем устья раскрывает?")
        self.assertFalse(found_none)

        # 2. check_bot_mention_trigger (полный асинхронный триггер без записи в боевые файлы)
        with tempfile.TemporaryDirectory(prefix="engagement_test_") as tmp_dir:
            tmp_state = os.path.join(tmp_dir, "assistant_state.json")
            tmp_db = os.path.join(tmp_dir, "test_engagement.db")
            bot = MagicMock()
            bot.send_message = AsyncMock(return_value=MagicMock(id=7001))

            fake_resp = MagicMock(text="Для дезобтурации гуттаперчи используйте профильные файлы и ультразвук.")
            with patch.object(assistant, "STATE_PATH", tmp_state), \
                 patch.object(config, "DB_PATH", tmp_db), \
                 patch.object(assistant, "BOT_ID", 999000), \
                 patch.object(assistant, "is_bot_sender", return_value=False), \
                 patch.object(assistant, "_has_replied_group_persistent", AsyncMock(return_value=False)), \
                 patch.object(assistant, "check_and_apply_silence", AsyncMock(return_value=False)), \
                 patch.object(assistant, "is_silenced", return_value=False), \
                 patch.object(assistant, "check_user_cooldown", return_value=0), \
                 patch.object(assistant, "fetch_dynamic_chat_context", AsyncMock(return_value=([], None, None))), \
                 patch.object(assistant, "query_db_async", AsyncMock(return_value=[(555001, "Врач", "текст")])), \
                 patch.object(assistant, "generate_gemini_text_async", AsyncMock(return_value=(fake_resp, None))), \
                 patch.object(assistant, "check_response_quality", AsyncMock(return_value=(True, "ok"))), \
                 patch.object(assistant, "_safe_save_bot_sent_message", AsyncMock()), \
                 patch.object(assistant, "_mark_replied_group_persistent"), \
                 patch.object(assistant, "record_author_group_reply"):

                # 2a. Прямое @упоминание -> отвечает
                t1 = f"@{assistant.get_bot_username()} какой силер лучше взять для латералки?"
                res1 = await assistant.check_bot_mention_trigger(bot, _make_group_event(t1, msg_id=201), 201, t1, "Анна")
                self.assertTrue(res1)

                # 2b. Обращение "Бот," -> триггерится через _BOT_WORD_RE + triage YES
                triage_yes = MagicMock(text="YES")
                with patch.object(
                    assistant,
                    "generate_gemini_text_async",
                    AsyncMock(side_effect=[(triage_yes, None), (fake_resp, None)]),
                ):
                    t2 = "Бот, подскажи протокол дезобтурации гуттаперчи"
                    res2 = await assistant.check_bot_mention_trigger(bot, _make_group_event(t2, msg_id=202), 202, t2, "Анна")
                    self.assertTrue(res2)

                # 2c. Обычная реплика без бота -> строго False
                t3 = "Коллеги, кто чем устья раскрывает?"
                res3 = await assistant.check_bot_mention_trigger(bot, _make_group_event(t3, msg_id=203), 203, t3, "Анна")
                self.assertFalse(res3)
                self.assertEqual(bot.send_message.await_count, 2)

    async def test_dynamic_cooldown_in_quiet_chat(self):
        """В тихом чате (velocity <= 5) кулдаун не должен раздуваться до 130+ минут."""
        with patch.object(assistant, "get_recent_message_velocity", return_value=2), \
             patch.object(assistant.config, "PASSIVE_COOLDOWN_BASE_MINUTES", 45, create=True):
            cd_minutes, diag = await assistant.calculate_dynamic_passive_cooldown({})
            self.assertLessEqual(cd_minutes, 45)
            self.assertGreaterEqual(cd_minutes, 15)
            self.assertIn("vel=2", diag)

    def test_lifeline_expanded_keywords(self):
        """Проверяет, что эндодонтические маркеры распознаются как клинические вопросы."""
        q1 = "Коллеги, кто пробовал CeraSeal при деструктивных формах периодонтита? Как результаты?"
        self.assertTrue(is_clinical_question_candidate(q1))

        q2 = "Подскажите, удался ли кому-нибудь байпас сломанного протейпера в средней трети?"
        self.assertTrue(is_clinical_question_candidate(q2))

        q3 = "Какой протокол ультразвуковой активации гипохлорита через эндочак вы используете?"
        self.assertTrue(is_clinical_question_candidate(q3))

    def test_prompt_persona_integrity(self):
        """Проверяет, что в промптах assistant.py сохранено мета-правило персоны."""
        source = inspect.getsource(assistant)
        self.assertNotIn("Запрещено притворяться человеком", source)
        self.assertIn("МЕТА-ПРАВИЛО", source)

    async def test_aae_callback_data_utf8_limit(self):
        """Все AAE callback_data обязаны укладываться в <= 64 байта UTF-8 даже при длинном кириллическом вводе."""
        bot = MagicMock()
        bot.send_message = AsyncMock()
        ev = _make_group_event("/aae")

        # 1. Длинный кириллический ввод без FDI-зуба + двоеточия
        long_no_tooth = "очень:длинное описание сложной клинической ситуации в боковом отделе верхней челюсти с облитерацией"
        await chairside_tools.handle_aae_command(bot, ev, long_no_tooth)
        self.assertTrue(bot.send_message.called)
        step1_buttons = bot.send_message.call_args.kwargs["buttons"]
        for row in step1_buttons:
            for btn in row:
                data_b = _btn_data_bytes(btn)
                self.assertLessEqual(len(data_b), 64, f"Step 1 callback >64B: {len(data_b)}B {data_b!r}")

        # Проход через шаги 1 -> 2 -> 3 через dispatch_chairside_callback
        s1_cb = _btn_data_bytes(step1_buttons[2][0]).decode("utf-8")
        ev_s1 = _make_callback_event(s1_cb)
        self.assertTrue(await chairside_tools.dispatch_chairside_callback(bot, ev_s1, s1_cb))
        step2_buttons = ev_s1.edit.call_args.kwargs["buttons"]
        for row in step2_buttons:
            for btn in row:
                data_b = _btn_data_bytes(btn)
                self.assertLessEqual(len(data_b), 64, f"Step 2 callback >64B: {len(data_b)}B {data_b!r}")

        s2_cb = _btn_data_bytes(step2_buttons[2][0]).decode("utf-8")
        ev_s2 = _make_callback_event(s2_cb)
        self.assertTrue(await chairside_tools.dispatch_chairside_callback(bot, ev_s2, s2_cb))
        step3_buttons = ev_s2.edit.call_args.kwargs["buttons"]
        for row in step3_buttons:
            for btn in row:
                data_b = _btn_data_bytes(btn)
                self.assertLessEqual(len(data_b), 64, f"Step 3 callback >64B: {len(data_b)}B {data_b!r}")

        s3_cb = _btn_data_bytes(step3_buttons[2][0]).decode("utf-8")
        ev_s3 = _make_callback_event(s3_cb)
        self.assertTrue(await chairside_tools.dispatch_chairside_callback(bot, ev_s3, s3_cb))
        for row in ev_s3.edit.call_args.kwargs["buttons"]:
            for btn in row:
                data_b = _btn_data_bytes(btn)
                self.assertLessEqual(len(data_b), 64, f"Result callback >64B: {len(data_b)}B {data_b!r}")

        # 2. Длинный ввод с номером зуба 46 -> нормализуется до 'Зуб 46' и <= 64B на всех шагах
        bot.send_message.reset_mock()
        long_with_tooth = "зуб 46 выраженная кривизна медиальных каналов и подозрение на отломок инструмента за изгибом"
        await chairside_tools.handle_aae_command(bot, ev, long_with_tooth)
        for step in (1, 2, 3):
            for row in chairside_tools.build_aae_markup(step=step, s1=3, s2=3, tooth_str=long_with_tooth):
                for btn in row:
                    data_b = _btn_data_bytes(btn)
                    self.assertLessEqual(len(data_b), 64, f"build_aae_markup step={step} >64B: {data_b!r}")

    async def test_is_chairside_command_parity(self):
        """Проверяет синхронность is_chairside_command и handle_if_chairside_command."""
        bot = MagicMock()
        bot.send_message = AsyncMock()

        dispatch_cmds = [
            "/е.макс", "/вертипреп", "/бопт", "/краевое_прилегание",
            "/костный_профилер", "/снять_коронку", "/repair", "/обломок",
            "/вертипреп@docendo_bot 11",
        ]
        for cmd in dispatch_cmds:
            self.assertTrue(
                chairside_tools.is_chairside_command(cmd),
                f"is_chairside_command должен принимать {cmd!r}",
            )
            ev = _make_group_event(cmd)
            handled = await chairside_tools.handle_if_chairside_command(bot, ev, cmd)
            self.assertTrue(handled, f"handle_if_chairside_command должен обрабатывать {cmd!r}")

        # Все ключи CHAIRSIDE_COMMANDS принимаются is_chairside_command
        for cmd in chairside_tools.CHAIRSIDE_COMMANDS:
            self.assertTrue(chairside_tools.is_chairside_command(cmd))

        # Посторонние или частичные совпадения отклоняются
        for bad_cmd in ("", "текст", "/help", "/sos_extra", "/repairkit"):
            self.assertFalse(
                chairside_tools.is_chairside_command(bad_cmd),
                f"is_chairside_command не должен принимать {bad_cmd!r}",
            )

    async def test_chairside_menus_free_of_dev_jargon(self):
        """Меню chairside_tools не должны содержать техно-жаргон (<5 мс, 0% воды и т.д.)."""
        bot = MagicMock()
        bot.send_message = AsyncMock()
        ev = _make_group_event("/chairside")
        await chairside_tools.handle_chairside_command(bot, ev)
        cmd_text = _extract_sent_text(bot.send_message.call_args)

        cb_ev = _make_callback_event("chairside:hub")
        await chairside_tools.dispatch_chairside_callback(bot, cb_ev, "chairside:hub")
        hub_text = cb_ev.edit.call_args.args[0]

        banned_markers = ("<5 мс", "0% воды", "sqlite", "agentrouter", "gemini", "groq")
        for surface_name, text in (("handle_chairside_command", cmd_text), ("chairside:hub", hub_text)):
            self.assertTrue(len(text) > 50, f"{surface_name} text unexpectedly short: {text!r}")
            low = text.lower()
            for marker in banned_markers:
                self.assertNotIn(marker, low, f"Дев-жаргон {marker!r} найден в {surface_name}")
            self.assertNotRegex(low, r"\bмс\b")

    async def test_reaction_engine_safe_create_task_uses_runtime_guard_and_fallback(self):
        """_safe_create_task использует runtime_guard.create_task и безопасно падает на loop.create_task при ImportError."""
        async def _noop():
            return "ok"

        # 1. С реальным runtime_guard
        t1 = reaction_engine._safe_create_task(_noop(), name="test_rg_task")
        self.assertEqual(await t1, "ok")

        # 2. Fallback при отсутствии runtime_guard (ImportError)
        with patch.dict(sys.modules, {"runtime_guard": None}):
            t2 = reaction_engine._safe_create_task(_noop(), name="test_fallback_task")
            self.assertIsInstance(t2, asyncio.Task)
            self.assertEqual(t2.get_name(), "test_fallback_task")
            self.assertEqual(await t2, "ok")


if __name__ == "__main__":
    unittest.main()
