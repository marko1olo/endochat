# -*- coding: utf-8 -*-
"""
tests/test_onboarding_settings_contacts.py

Комплексный набор тестов для Red-Team верификации:
1. Контакты разработчиков (@sagishida, @matveyihinib):
   - Карточки поддержки и кураторов в ЛС и через callback nav:support
   - Наличие кликабельных URL-кнопок прямого перехода в Telegram
   - Доступность в /help и по всем алиасам (/contacts, /support, "связаться с разработчиком")
2. Настройки для врачей (nav:settings, /settings, сменяемость специализации):
   - Хаб настроек с отображением специализации и стиля
   - Меню смены специализации settings:spec_menu и сохранение через onboard:spec:*
   - Связь с профилем, стилями и техподдержкой
3. Приветственное сообщение и онбординг (/start):
   - Полноценная презентация мультимодальных возможностей (снимки, КТ, аудио, видео-кружки, дозировки, статьи)
   - Выбор специализации для новых врачей и быстрые действия для зарегистрированных
4. Осведомленность нейронки и Command Resolver (опечатки, слэши и естественный язык):
   - Роутинг опечаток и синонимов (/анестезия, /артикаин, /поиск, посчитай дозу, найди статью про bopt)
   - Осведомленность системного промпта LLM о сервисных инструментах и мягкий роутинг
"""

import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import assistant
import intent_router
from intent_router import (
    INTENT_WEB_SEARCH,
    INTENT_CALCULATOR,
    INTENT_SUPPORT,
    INTENT_SETTINGS,
    INTENT_MENU,
    detect_user_intent,
)

_TMP_STATE_DIR = None
_ORIG_STATE_PATHS = (assistant.STATE_PATH, assistant.STATE_TMP_PATH, assistant.STATE_BAK_PATH)


def setUpModule():
    global _TMP_STATE_DIR
    _TMP_STATE_DIR = tempfile.mkdtemp(prefix="endo_onboard_state_")
    assistant.STATE_PATH = os.path.join(_TMP_STATE_DIR, "assistant_state.json")
    assistant.STATE_TMP_PATH = assistant.STATE_PATH + ".tmp"
    assistant.STATE_BAK_PATH = assistant.STATE_PATH + ".bak"


def tearDownModule():
    global _TMP_STATE_DIR
    assistant.STATE_PATH, assistant.STATE_TMP_PATH, assistant.STATE_BAK_PATH = _ORIG_STATE_PATHS
    if _TMP_STATE_DIR:
        shutil.rmtree(_TMP_STATE_DIR, ignore_errors=True)
        _TMP_STATE_DIR = None


class TestDeveloperContacts(unittest.IsolatedAsyncioTestCase):
    """1. Верификация контактов разработчика (@matveyihinib, без @sagishida)."""

    async def test_support_command_contains_only_matveyihinib(self):
        mock_bot = AsyncMock()
        mock_event = MagicMock()
        mock_event.chat_id = 12345
        mock_event.message.message = "/support"
        mock_event.message.photo = None
        mock_event.message.video = None
        mock_event.message.voice = None
        mock_event.message.audio = None
        mock_event.message.document = None
        mock_event.message.sticker = None

        with patch("assistant.check_user_cooldown", return_value=0), \
             patch("assistant.database.save_pm_message", new_callable=AsyncMock), \
             patch("assistant.database.get_user_interactive_state", return_value=None):
            await assistant.handle_private_message(mock_bot, mock_event)

        mock_bot.send_message.assert_called()
        call_kwargs = mock_bot.send_message.call_args.kwargs
        sent_msg = call_kwargs["message"]
        buttons = call_kwargs.get("buttons", [])

        # Проверяем наличие только @matveyihinib и отсутствие @sagishida
        self.assertIn("@matveyihinib", sent_msg)
        self.assertNotIn("@sagishida", sent_msg)

        # Проверяем кликабельную URL-кнопку
        flat_buttons = [b for row in buttons for b in (row if isinstance(row, list) else [row])]
        urls = [getattr(b, "url", None) for b in flat_buttons if getattr(b, "url", None)]
        self.assertFalse(any("t.me/sagishida" in u for u in urls), f"Unexpected sagishida url in {urls}")
        self.assertTrue(any("t.me/matveyihinib" in u for u in urls), f"Missing matveyihinib url in {urls}")

    async def test_contacts_synonyms_trigger_support(self):
        synonyms = [
            "/contacts",
            "/developer",
            "контакты",
            "контакты разработчика",
            "связаться с разработчиком",
            "написать разработчику",
            "техподдержка",
        ]
        for query in synonyms:
            with self.subTest(query=query):
                intent = detect_user_intent(query)
                self.assertEqual(intent.name, INTENT_SUPPORT, f"Query '{query}' did not resolve to INTENT_SUPPORT")

    async def test_nav_support_callback(self):
        mock_bot = AsyncMock()
        mock_event = MagicMock()
        mock_event.chat_id = 12345
        mock_event.data = b"nav:support"
        mock_event.answer = AsyncMock()

        with patch("assistant.edit_callback_message", new_callable=AsyncMock) as mock_edit:
            await assistant.handle_callback_query(mock_bot, mock_event)

        mock_edit.assert_called_once()
        card_text = mock_edit.call_args[0][2]
        buttons = mock_edit.call_args[1].get("buttons", [])

        self.assertNotIn("@sagishida", card_text)
        self.assertIn("@matveyihinib", card_text)

        flat_buttons = [b for row in buttons for b in (row if isinstance(row, list) else [row])]
        urls = [getattr(b, "url", None) for b in flat_buttons if getattr(b, "url", None)]
        self.assertFalse(any("t.me/sagishida" in u for u in urls))
        self.assertTrue(any("t.me/matveyihinib" in u for u in urls))

    async def test_help_contains_support_and_button(self):
        mock_bot = AsyncMock()
        mock_event = MagicMock()
        mock_event.chat_id = 12345
        mock_event.message.message = "/help"
        mock_event.message.photo = None
        mock_event.message.video = None
        mock_event.message.voice = None
        mock_event.message.audio = None
        mock_event.message.document = None
        mock_event.message.sticker = None

        with patch("assistant.check_user_cooldown", return_value=0), \
             patch("assistant.database.save_pm_message", new_callable=AsyncMock), \
             patch("assistant.database.get_user_interactive_state", return_value=None):
            await assistant.handle_private_message(mock_bot, mock_event)

        mock_bot.send_message.assert_called()
        call_kwargs = mock_bot.send_message.call_args.kwargs
        msg = call_kwargs["message"]
        buttons = call_kwargs.get("buttons", [])

        self.assertNotIn("@sagishida", msg)
        self.assertIn("@matveyihinib", msg)
        flat_buttons = [b for row in buttons for b in (row if isinstance(row, list) else [row])]
        self.assertTrue(any(getattr(b, "data", None) == b"nav:support" for b in flat_buttons))


class TestDoctorSettings(unittest.IsolatedAsyncioTestCase):
    """2. Верификация настроек для врачей (стиль, специализация, профиль)."""

    async def test_settings_command_in_pm(self):
        mock_bot = AsyncMock()
        mock_event = MagicMock()
        mock_event.chat_id = 555666
        mock_event.message.message = "/settings"
        mock_event.message.photo = None
        mock_event.message.video = None
        mock_event.message.voice = None
        mock_event.message.audio = None
        mock_event.message.document = None
        mock_event.message.sticker = None

        fake_profile = {"selected_style": "colleague_friendly"}
        fake_mem = {"specialty": "Терапевт, эндодонтист"}

        with patch("assistant.check_user_cooldown", return_value=0), \
             patch("assistant.database.save_pm_message", new_callable=AsyncMock), \
             patch("assistant.database.get_user_profile", return_value=fake_profile), \
             patch("assistant.database.get_user_memory", return_value=fake_mem), \
             patch("assistant.database.get_user_interactive_state", return_value=None):
            await assistant.handle_private_message(mock_bot, mock_event)

        mock_bot.send_message.assert_called()
        call_kwargs = mock_bot.send_message.call_args.kwargs
        msg = call_kwargs["message"]
        buttons = call_kwargs.get("buttons", [])

        self.assertIn("Терапевт, эндодонтист", msg)
        self.assertIn("Коллега-эксперт", msg)

        flat_buttons = [b for row in buttons for b in (row if isinstance(row, list) else [row])]
        cb_datas = [getattr(b, "data", None) for b in flat_buttons]
        self.assertIn(b"style:menu", cb_datas)
        self.assertIn(b"settings:spec_menu", cb_datas)
        self.assertIn(b"nav:profile", cb_datas)
        self.assertIn(b"nav:support", cb_datas)

    async def test_nav_settings_callback(self):
        mock_bot = AsyncMock()
        mock_event = MagicMock()
        mock_event.chat_id = 555666
        mock_event.sender_id = 555666
        mock_event.data = b"nav:settings"
        mock_event.answer = AsyncMock()

        fake_profile = {"selected_style": "clinical_dry"}
        fake_mem = {"specialty": "Хирург, имплантолог"}

        with patch("assistant.database.get_user_profile", return_value=fake_profile), \
             patch("assistant.database.get_user_memory", return_value=fake_mem), \
             patch("assistant.edit_callback_message", new_callable=AsyncMock) as mock_edit:
            await assistant.handle_callback_query(mock_bot, mock_event)

        mock_edit.assert_called_once()
        card_text = mock_edit.call_args[0][2]
        buttons = mock_edit.call_args[1].get("buttons", [])

        self.assertIn("Хирург, имплантолог", card_text)
        self.assertIn("Сухие факты", card_text)

        flat_buttons = [b for row in buttons for b in (row if isinstance(row, list) else [row])]
        cb_datas = [getattr(b, "data", None) for b in flat_buttons]
        self.assertIn(b"settings:spec_menu", cb_datas)
        self.assertIn(b"style:menu", cb_datas)
        self.assertIn(b"nav:support", cb_datas)

    async def test_settings_spec_menu_and_change_specialty(self):
        mock_bot = AsyncMock()
        mock_event = MagicMock()
        mock_event.chat_id = 777888
        mock_event.sender_id = 777888
        mock_event.data = b"settings:spec_menu"
        mock_event.answer = AsyncMock()

        with patch("assistant.edit_callback_message", new_callable=AsyncMock) as mock_edit:
            await assistant.handle_callback_query(mock_bot, mock_event)

        mock_edit.assert_called_once()
        spec_text = mock_edit.call_args[0][2]
        self.assertIn("Выбор клинической специализации", spec_text)

        # Выбираем ортопеда onboard:spec:ortho_prostho
        mock_event.data = b"onboard:spec:ortho_prostho"
        with patch("assistant.database.save_user_memory", new_callable=AsyncMock) as mock_save_mem, \
             patch("assistant.database.set_user_portrait", new_callable=AsyncMock) as mock_save_port, \
             patch("assistant.edit_callback_message", new_callable=AsyncMock) as mock_edit_conf:
            await assistant.handle_callback_query(mock_bot, mock_event)

        mock_save_mem.assert_called_once()
        self.assertEqual(mock_save_mem.call_args.kwargs["specialty"], "Ортопед")
        mock_save_port.assert_called_once()
        self.assertEqual(mock_save_port.call_args[0][1], "Ортопед")

        conf_msg = mock_edit_conf.call_args[0][2]
        self.assertIn("Ортопед", conf_msg)
        self.assertIn("зафиксирована", conf_msg)


class TestOnboardingWelcome(unittest.IsolatedAsyncioTestCase):
    """3. Верификация приветственного сообщения и онбординга (/start)."""

    async def test_start_new_doctor_onboarding(self):
        mock_bot = AsyncMock()
        mock_event = MagicMock()
        mock_event.chat_id = 111222
        mock_event.message.message = "/start"
        mock_event.message.photo = None
        mock_event.message.video = None
        mock_event.message.voice = None
        mock_event.message.audio = None
        mock_event.message.document = None
        mock_event.message.sticker = None

        with patch("assistant.check_user_cooldown", return_value=0), \
             patch("assistant.database.save_pm_message", new_callable=AsyncMock), \
             patch("assistant.database.get_user_memory", return_value=None), \
             patch("assistant.database.get_user_interactive_state", return_value=None):
            await assistant.handle_private_message(mock_bot, mock_event)

        self.assertGreaterEqual(mock_bot.send_message.call_count, 2)
        onboard_call = mock_bot.send_message.call_args_list[-1]
        msg = onboard_call.kwargs["message"]
        buttons = onboard_call.kwargs.get("buttons", [])

        # Проверяем описание ключевых возможностей
        self.assertIn("Рентген, КТ и фото", msg)
        self.assertIn("Голосовые и видео-кружки", msg)
        self.assertIn("Калькулятор дозировок", msg)
        self.assertIn("Поиск статей и протоколов", msg)
        self.assertIn("Карта 043/у", msg)
        self.assertIn("выберите вашу специализацию", msg)

        # Проверяем кнопки выбора специальности
        flat_buttons = [b for row in buttons for b in (row if isinstance(row, list) else [row])]
        cb_datas = [getattr(b, "data", None) for b in flat_buttons]
        self.assertIn(b"onboard:spec:therapy", cb_datas)
        self.assertIn(b"onboard:spec:surgery", cb_datas)
        self.assertIn(b"onboard:spec:ortho_prostho", cb_datas)

    async def test_start_existing_doctor_quick_actions(self):
        mock_bot = AsyncMock()
        mock_event = MagicMock()
        mock_event.chat_id = 333444
        mock_event.message.message = "/start"
        mock_event.message.photo = None
        mock_event.message.video = None
        mock_event.message.voice = None
        mock_event.message.audio = None
        mock_event.message.document = None
        mock_event.message.sticker = None

        fake_mem = {"clinical_summary": "Специализация: Терапевт, эндодонтист."}

        with patch("assistant.check_user_cooldown", return_value=0), \
             patch("assistant.database.save_pm_message", new_callable=AsyncMock), \
             patch("assistant.database.get_user_memory", return_value=fake_mem), \
             patch("assistant.database.get_user_interactive_state", return_value=None):
            await assistant.handle_private_message(mock_bot, mock_event)

        onboard_call = mock_bot.send_message.call_args_list[-1]
        msg = onboard_call.kwargs["message"]
        buttons = onboard_call.kwargs.get("buttons", [])

        self.assertIn("Рентген, КТ и фото", msg)
        self.assertIn("Голосовые и видео-кружки", msg)

        flat_buttons = [b for row in buttons for b in (row if isinstance(row, list) else [row])]
        cb_datas = [getattr(b, "data", None) for b in flat_buttons]
        self.assertIn(b"nav:chat", cb_datas)
        self.assertIn(b"nav:xray", cb_datas)
        self.assertIn(b"nav:calc", cb_datas)
        self.assertIn(b"proto:list", cb_datas)
        self.assertIn(b"nav:settings", cb_datas)
        self.assertIn(b"nav:main", cb_datas)

    async def test_start_from_group_preserves_old_doctor_specialty_and_skips_llm(self):
        mock_bot = AsyncMock()
        mock_event = MagicMock()
        mock_event.chat_id = 445566
        mock_event.message.message = "/start from_group"
        mock_event.message.photo = None
        mock_event.message.video = None
        mock_event.message.voice = None
        mock_event.message.audio = None
        mock_event.message.document = None
        mock_event.message.sticker = None

        # Старый врач из stomat_bot.db: заполнено specialty, но без "Специализация:" в clinical_summary
        old_mem = {
            "specialty": "Ортопед",
            "clinical_summary": "Интересуется винирами и BOPT.",
            "pm_message_count": 14,
        }

        with patch("assistant.check_user_cooldown", return_value=0), \
             patch("assistant.database.save_pm_message", new_callable=AsyncMock), \
             patch("assistant.database.get_user_memory", return_value=old_mem), \
             patch("assistant.database.get_user_interactive_state", return_value=None), \
             patch("assistant.generate_gemini_text_async", new_callable=AsyncMock) as mock_llm:
            await assistant.handle_private_message(mock_bot, mock_event)

        mock_llm.assert_not_called()
        onboard_call = mock_bot.send_message.call_args_list[-1]
        msg = onboard_call.kwargs["message"]
        buttons = onboard_call.kwargs.get("buttons", [])
        flat_buttons = [b for row in buttons for b in (row if isinstance(row, list) else [row])]
        cb_datas = [getattr(b, "data", None) for b in flat_buttons]

        self.assertIn("Ортопед", msg)
        self.assertNotIn(b"onboard:spec:therapy", cb_datas)
        self.assertIn(b"nav:chat", cb_datas)

    async def test_start_from_group_new_doctor_shows_onboarding_without_llm(self):
        mock_bot = AsyncMock()
        mock_event = MagicMock()
        mock_event.chat_id = 445577
        mock_event.message.message = "/start@docendo_bot from_group"
        mock_event.message.photo = None
        mock_event.message.video = None
        mock_event.message.voice = None
        mock_event.message.audio = None
        mock_event.message.document = None
        mock_event.message.sticker = None

        with patch("assistant.check_user_cooldown", return_value=0), \
             patch("assistant.database.save_pm_message", new_callable=AsyncMock), \
             patch("assistant.database.get_user_memory", return_value=None), \
             patch("assistant.database.get_user_interactive_state", return_value=None), \
             patch("assistant.generate_gemini_text_async", new_callable=AsyncMock) as mock_llm:
            await assistant.handle_private_message(mock_bot, mock_event)

        mock_llm.assert_not_called()
        onboard_call = mock_bot.send_message.call_args_list[-1]
        buttons = onboard_call.kwargs.get("buttons", [])
        flat_buttons = [b for row in buttons for b in (row if isinstance(row, list) else [row])]
        cb_datas = [getattr(b, "data", None) for b in flat_buttons]
        self.assertIn(b"onboard:spec:therapy", cb_datas)


class TestCommandResolverAndTypos(unittest.IsolatedAsyncioTestCase):
    """4. Верификация распознавания команд, опечаток и осведомленности нейронки."""

    def test_command_typos_and_aliases_intent_routing(self):
        test_queries = [
            # Анестезия и калькулятор
            ("/анестезия", INTENT_CALCULATOR),
            ("/артикаин", INTENT_CALCULATOR),
            ("/anes", INTENT_CALCULATOR),
            ("посчитай дозу", INTENT_CALCULATOR),
            ("посчитай дозировку артикаина", INTENT_CALCULATOR),
            ("рассчитай дозу", INTENT_CALCULATOR),
            ("калькулятор доз", INTENT_CALCULATOR),
            ("посчитай артикаин на 70 кг", INTENT_CALCULATOR),

            # Поиск литературы и статей
            ("/поиск", INTENT_WEB_SEARCH),
            ("/поиск bopt", INTENT_WEB_SEARCH),
            ("найди статью про bopt", INTENT_WEB_SEARCH),
            ("найди статью о BOPT", INTENT_WEB_SEARCH),
            ("найди публикации про адгезивы", INTENT_WEB_SEARCH),
            ("поищи статьи по вертипрепу", INTENT_WEB_SEARCH),

            # Настройки и профиль
            ("настройки", INTENT_SETTINGS),
            ("/settings", INTENT_SETTINGS),
            ("/настройки", INTENT_SETTINGS),
            ("сменить специализацию", INTENT_SETTINGS),
            ("смени специализацию", INTENT_SETTINGS),

            # Поддержка и разработчики
            ("связаться с разработчиком", INTENT_SUPPORT),
            ("написать разработчику", INTENT_SUPPORT),
            ("контакты разработчика", INTENT_SUPPORT),
            ("/support", INTENT_SUPPORT),
        ]

        for text, expected_intent in test_queries:
            with self.subTest(text=text):
                res = detect_user_intent(text)
                self.assertEqual(res.name, expected_intent, f"Failed for '{text}': got {res.name}, expected {expected_intent}")

    async def test_slash_search_russian_alias_in_pm(self):
        mock_bot = AsyncMock()
        mock_event = MagicMock()
        mock_event.chat_id = 998877
        mock_event.message.message = "/поиск BOPT"
        mock_event.message.photo = None
        mock_event.message.video = None
        mock_event.message.voice = None
        mock_event.message.audio = None
        mock_event.message.document = None
        mock_event.message.sticker = None

        with patch("assistant.check_user_cooldown", return_value=0), \
             patch("assistant.database.save_pm_message", new_callable=AsyncMock), \
             patch("assistant.database.get_user_interactive_state", return_value=None), \
             patch("assistant.extract_keywords", return_value=["bopt"]):
            await assistant.handle_private_message(mock_bot, mock_event)

        mock_bot.send_message.assert_called()

    async def test_slash_articaine_alias_in_pm(self):
        mock_bot = AsyncMock()
        mock_event = MagicMock()
        mock_event.chat_id = 998877
        mock_event.message.message = "/артикаин 70 кг"
        mock_event.message.photo = None
        mock_event.message.video = None
        mock_event.message.voice = None
        mock_event.message.audio = None
        mock_event.message.document = None
        mock_event.message.sticker = None

        with patch("assistant.check_user_cooldown", return_value=0), \
             patch("assistant.database.save_pm_message", new_callable=AsyncMock), \
             patch("assistant.database.get_user_interactive_state", return_value=None), \
             patch("chairside_tools.handle_anes_command", new_callable=AsyncMock) as mock_anes_cmd:
            await assistant.handle_private_message(mock_bot, mock_event)

        mock_anes_cmd.assert_called_once()
        self.assertEqual(mock_anes_cmd.call_args[0][2], "70 кг")

    def test_llm_system_prompt_knows_all_tools_and_handles_typos(self):
        """Проверяем, что в системном промпте LLM прописаны все команды и мягкий роутинг."""
        with open(os.path.join(_ROOT, "assistant.py"), "r", encoding="utf-8") as f:
            code = f.read()

        # Проверяем наличие блока осведомленности
        self.assertIn("Осведомлённость о возможностях и мягкий роутинг при опечатках", code)
        self.assertIn("анестезия и дозы", code)
        self.assertIn("/calc", code)
        self.assertIn("/anes", code)
        self.assertIn("/web", code)
        self.assertIn("/fdi", code)
        self.assertIn("/aae", code)
        self.assertIn("/record", code)
        self.assertIn("/sos", code)
        self.assertIn("/settings", code)
        self.assertIn("/support", code)
        self.assertNotIn("@sagishida", code)
        self.assertIn("@matveyihinib", code)
        self.assertIn("При опечатках или запросах русскими словами", code)


class TestUXPolishAndBugFixes(unittest.IsolatedAsyncioTestCase):
    """5. Регрессионные тесты UX-полировки, багфиксов и 1-таповых сценариев у кресла."""

    def test_chairside_cards_have_no_literal_backslash_n(self):
        import chairside_tools as ct
        cards = [
            ct.format_cementation_card(ct.get_cementation_protocol("emax")),
            ct.format_prep_card(ct.get_prep_protocol("vertiprep")),
            ct.format_prep_card(ct.get_prep_protocol("comparison")),
            ct.format_implant_torque_card(ct.get_implant_torque("osstem")),
        ]
        for card in cards:
            self.assertNotIn("\\n", card)

    def test_chairside_hub_and_preserve_perio_controls(self):
        import chairside_tools as ct
        hub_datas = {b.data for row in ct.build_chairside_hub_markup() for b in row}
        self.assertIn(b"preserve:ferrule", hub_datas)
        pres_datas = {b.data for row in ct.build_preservation_calc_markup({"ferrule": 2.0, "fracture": False, "bone": 80, "perio": False}) for b in row}
        self.assertIn(b"pres_st:2.0:0:80:1", pres_datas)

    def test_natural_pediatric_calc_and_file_fracture_fastpath(self):
        q1 = "как рассчитать ребенку 22 кг"
        self.assertEqual(detect_user_intent(q1).name, INTENT_CALCULATOR)
        instant1 = assistant.calculate_anesthesia_instant(q1)
        self.assertIsNotNone(instant1)
        self.assertIn("ребёнок", instant1.lower())
        self.assertIn("22 кг", instant1)
        self.assertIn("1.7 мл", instant1)
        self.assertIn("1.8 мл", instant1)

        q2 = "сколько карпул ребенку 22 кг"
        self.assertEqual(detect_user_intent(q2).name, INTENT_CALCULATOR)
        instant2 = assistant.calculate_anesthesia_instant(q2)
        self.assertIsNotNone(instant2)
        self.assertIn("22 кг", instant2)
        self.assertIn("110 мг", instant2)
        self.assertIn("1 карпулы", instant2)

        self.assertEqual(assistant.detect_pm_emergency("сломал файл"), "file_fracture")

    async def test_fdi_dot_and_sos_resuscitation_and_start_deeplinks(self):
        import chairside_tools as ct
        mock_bot = AsyncMock()

        def _sent_text():
            ca = mock_bot.send_message.call_args
            return ca.kwargs.get("message") or (ca.args[1] if len(ca.args) > 1 else "")

        # /fdi 4.6 (с точкой) должен открыть карточку 46 зуба
        ev_fdi = MagicMock()
        ev_fdi.chat_id = 777111
        ev_fdi.message.message = "/fdi 4.6"
        ev_fdi.message.photo = ev_fdi.message.video = ev_fdi.message.voice = ev_fdi.message.audio = ev_fdi.message.document = ev_fdi.message.sticker = None
        with patch("assistant.check_user_cooldown", return_value=0), \
             patch("assistant.database.get_user_interactive_state", return_value=None):
            await assistant.handle_private_message(mock_bot, ev_fdi)
        self.assertTrue(mock_bot.send_message.called)
        self.assertIn("46", _sent_text())

        # /sos анафилаксия и /sos интралипид перехватываются мгновенно
        for sos_cmd, expected in (("/sos анафилаксия", "АНАФИЛАКТИЧЕСКИЙ ШОК"), ("/sos интралипид", "ИНТРАЛИПИД")):
            mock_bot.reset_mock()
            ev_sos = MagicMock()
            ev_sos.chat_id = 777111
            ev_sos.message.message = sos_cmd
            ev_sos.message.photo = ev_sos.message.video = ev_sos.message.voice = ev_sos.message.audio = ev_sos.message.document = ev_sos.message.sticker = None
            handled = await ct.dispatch_chairside_pm_command(mock_bot, ev_sos, sos_cmd)
            self.assertTrue(handled, f"{sos_cmd} must hit fast chairside SOS handler")
            self.assertIn(expected, _sent_text().upper())

        # /start calc открывает калькулятор
        mock_bot.reset_mock()
        ev_deep = MagicMock()
        ev_deep.chat_id = 777222
        ev_deep.message.message = "/start calc"
        ev_deep.message.photo = ev_deep.message.video = ev_deep.message.voice = ev_deep.message.audio = ev_deep.message.document = ev_deep.message.sticker = None
        with patch("assistant.check_user_cooldown", return_value=0), \
             patch("assistant.database.get_user_interactive_state", return_value=None):
            await assistant.handle_private_message(mock_bot, ev_deep)
        self.assertIn("Справочник-калькулятор анестезии", mock_bot.send_message.call_args.kwargs.get("message", ""))

    async def test_calc_lidocaine_pediatric_math_and_quiz_pm_guard(self):
        mock_bot = AsyncMock()
        ev = MagicMock()
        ev.chat_id = 777333
        ev.sender_id = 777333
        ev.message_id = 10
        ev.data = b"calc:lidocaine"
        ev.answer = AsyncMock()
        ev.edit = AsyncMock()
        ev.get_message = AsyncMock(return_value=None)

        with patch("assistant.edit_callback_message", new_callable=AsyncMock) as mock_edit:
            await assistant.handle_quiz_callback(mock_bot, ev)
        lido_text = mock_edit.call_args[0][2]
        self.assertIn("88 мг", lido_text)
        self.assertNotIn("140 мг", lido_text)

        # calc:ped20 и calc:cardio работают без сбоев
        for cb in (b"calc:ped20", b"calc:cardio"):
            ev.data = cb
            ev.answer.reset_mock()
            with patch("assistant.edit_callback_message", new_callable=AsyncMock) as mock_edit2:
                await assistant.handle_quiz_callback(mock_bot, ev)
            self.assertTrue(mock_edit2.called)
            ev.answer.assert_awaited()

        # Невалидный quiz_pm:bad:idx не падает с ValueError
        ev.data = b"quiz_pm:bad:idx"
        ev.answer.reset_mock()
        await assistant.handle_quiz_callback(mock_bot, ev)
        ev.answer.assert_awaited_once()

    async def test_fdi_from_pm_answer_does_not_overwrite_consultation(self):
        import chairside_tools as ct
        from telethon import Button
        mock_bot = AsyncMock()
        ev = MagicMock()
        ev.chat_id = 777444
        ev.sender_id = 777444
        ev.data = b"fdi:tooth:46"
        ev.answer = AsyncMock()
        ev.edit = AsyncMock()
        ev.respond = AsyncMock()

        pm_msg = MagicMock()
        pm_msg.reply_markup = MagicMock()
        row_btn1 = Button.inline("📌 В закладки", data="nba:bm")
        row_btn2 = Button.inline("🦷 Зуб 46", data="fdi:tooth:46")
        pm_msg.reply_markup.rows = [MagicMock(buttons=[row_btn1, row_btn2])]
        ev.get_message = AsyncMock(return_value=pm_msg)

        ok = await ct.dispatch_chairside_callback(mock_bot, ev, "fdi:tooth:46")
        self.assertTrue(ok)
        ev.respond.assert_awaited_once()
        ev.edit.assert_not_called()


if __name__ == "__main__":
    unittest.main()
