"""
Тесты для Personalized Proactive Outreach & Clinician Memory Intelligence.

Проверяет:
1. Интеллектуальное извлечение профиля врача:
   - классификация специализации строго по репликам врача (игнор сообщений Assistant);
   - извлечение зубов по FDI и материалов/протоколов;
   - запрет пинга пользователей, которые только нажали /start и выбрали специализацию;
   - разделение открытого клинического кейса (Режим А), закрытого диалога («спасибо/понял»)
     и чисто теоретического вопроса.
2. Честные режимы проактивности (Режим А и Режим Б) и нулевой шаблонный спам:
   - наличие инлайн-кнопки отказа «🔕 Не присылать напоминания» (ping:opt_out);
   - отказ от отправки (возврат None, без кликбейт-заглушек) при NO_PING или сбое LLM;
   - блокировка фейковых кликбейтов, спам-клише и экзаменующих вопросов.
3. Pre-check до вызова Telegram API и LLM:
   - отсев записей чужого bot_id;
   - отсев legacy-записей без bot_id и без свежих ЛС при работе реального TG-клиента.
4. Все 6 жестких предохранителей антиспама (кулдаун, тихие часы, рабочее окно,
   активный диалог, интерактивная сессия, однократный пинг, opt-out, dormant).
5. Полная сквозная эмуляция цикла рассылки.

Запуск: python tests/test_personalized_proactive_outreach.py
"""

from datetime import datetime, timedelta
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import assistant  # noqa: E402
import proactive_outreach  # noqa: E402
from proactive_outreach import (  # noqa: E402
    ClinicianOutreachProfile,
    can_send_proactive_outreach,
    extract_clinician_outreach_profile,
    generate_personalized_outreach_message,
    check_and_send_personalized_outreach,
)


class _DummyResp:
    def __init__(self, text: str):
        self.text = text


class TestPersonalizedProactiveOutreach(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="stom_outreach_test_")
        self.orig_state_path = assistant.STATE_PATH
        self.orig_state_tmp = assistant.STATE_TMP_PATH
        self.orig_state_bak = assistant.STATE_BAK_PATH

        assistant.STATE_PATH = os.path.join(self.tmpdir, "assistant_state.json")
        assistant.STATE_TMP_PATH = assistant.STATE_PATH + ".tmp"
        assistant.STATE_BAK_PATH = assistant.STATE_PATH + ".bak"

        with open(assistant.STATE_PATH, "w", encoding="utf-8") as f:
            json.dump({"pm_pings": {}}, f)

        # По умолчанию отключаем реальные сетевые вызовы к Gemini и Decisions API
        self.patch_llm1 = patch("proactive_outreach.generate_gemini_text_async", None)
        self.patch_llm2 = patch("assistant.generate_gemini_text_async", None)
        self.patch_llm3 = patch("blocking_tools.generate_gemini_text_async", None)
        self.patch_dec = patch("proactive_outreach.create_decision_async", AsyncMock(return_value=({
            "chat_attribution_ok": {"noul": 0.92},
            "clinical_anatomy_and_facts_ok": {"noul": 0.93},
            "red_flags_safe": {"noul": 0.95},
            "no_unsafe_or_toxic_advice": {"noul": 0.94},
            "respects_measurement_disclaimers": {"noul": 0.93},
            "is_redundant_with_last_reply": {"noul": 0.10},
            "is_worth_sending": {"noul": 0.88},
        }, None)))
        self.patch_llm1.start()
        self.patch_llm2.start()
        self.patch_llm3.start()
        self.patch_dec.start()

    def tearDown(self):
        self.patch_llm1.stop()
        self.patch_llm2.stop()
        self.patch_llm3.stop()
        self.patch_dec.stop()
        assistant.STATE_PATH = self.orig_state_path
        assistant.STATE_TMP_PATH = self.orig_state_tmp
        assistant.STATE_BAK_PATH = self.orig_state_bak
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # =========================================================================
    # 1. КЛИНИЧЕСКИЙ ПРОФИЛЬ, ИГНОР ASSISTANT И ЗАПРЕТ ПУСТОГО /start
    # =========================================================================

    def test_specialty_classification_endodontics(self):
        """Проверка классификации специализации: Эндодонтия."""
        memory = {
            "specialty": "Стоматолог-терапевт",
            "clinical_summary": "Специализация:\n• Эндодонтическое лечение корневых каналов, перелечивание MB2.\nАрсенал:\n• Силер BioRoot RCS, эндомотор VDW Silver.",
            "facts_json": json.dumps(["Пломбирует каналы биокерамикой BioRoot RCS"]),
        }
        prof = extract_clinician_outreach_profile(101, memory=memory)
        self.assertEqual(prof.specialty_category, "эндодонтия")
        self.assertIn("BioRoot RCS", prof.materials)
        self.assertTrue(prof.has_rich_profile)

    def test_specialty_classification_orthopedics(self):
        """Проверка классификации специализации: Ортопедия."""
        memory = {
            "specialty": "Врач стоматолог-ортопед",
            "clinical_summary": "Специализация:\n• Тотальное протезирование, виниры, коронки.\nКлинические протоколы:\n• Вертикальное препарирование BOPT.",
            "facts_json": json.dumps(["Применяет протокол BOPT"]),
        }
        prof = extract_clinician_outreach_profile(102, memory=memory)
        self.assertEqual(prof.specialty_category, "ортопедия")
        self.assertIn("BOPT", prof.protocols)
        self.assertTrue(prof.has_rich_profile)

    def test_specialty_classification_implantology(self):
        """Проверка классификации специализации: Хирургия и имплантология."""
        memory = {
            "specialty": "Хирург-имплантолог",
            "clinical_summary": "Арсенал:\n• Имплантационная система Straumann BLX.\nКейсы:\n• Одномоментная имплантация, синус-лифтинг.",
            "facts_json": json.dumps(["Устанавливает имплантаты Straumann BLX"]),
        }
        prof = extract_clinician_outreach_profile(103, memory=memory)
        self.assertEqual(prof.specialty_category, "имплантология")
        self.assertIn("Straumann BLX", prof.materials)

    def test_specialty_classification_orthodontics(self):
        """Проверка классификации специализации: Ортодонтия."""
        memory = {
            "specialty": "Ортодонт",
            "clinical_summary": "Лечение дистального прикуса на элайнерах со скелетной опорой на микроимплантах.",
        }
        prof = extract_clinician_outreach_profile(104, memory=memory)
        self.assertEqual(prof.specialty_category, "ортодонтия")

    def test_specialty_classification_pediatric(self):
        """Проверка классификации специализации: Детская стоматология."""
        memory = {
            "specialty": "Детский стоматолог",
            "clinical_summary": "Лечение кариеса и пульпита молочных зубов, биокерамическая пульпотомия временных моляров.",
        }
        prof = extract_clinician_outreach_profile(105, memory=memory)
        self.assertEqual(prof.specialty_category, "детская стоматология")

    def test_fdi_teeth_and_materials_extraction(self):
        """Проверка извлечения зубов по FDI и материалов/систем из истории кейсов."""
        memory = {
            "clinical_summary": "Кейсы:\n• Зуб 4.6: периодонтит, обтурация BioRoot RCS.\n• Зуб 3.7: препарирование под BOPT коронку.",
            "facts_json": json.dumps([
                "Работает под микроскопом Leica M320",
                "Использует никель-титановые файлы WaveOne Gold"
            ]),
        }
        recent_msgs = [
            {"sender_name": "User", "text": "Вчера закончил ревизию в зубе 2.1, зафиксировал на Variolink Esthetic"}
        ]
        prof = extract_clinician_outreach_profile(106, memory=memory, recent_messages=recent_msgs)

        self.assertIn("4.6", prof.tracked_teeth)
        self.assertIn("3.7", prof.tracked_teeth)
        self.assertIn("2.1", prof.tracked_teeth)
        self.assertIn("BioRoot RCS", prof.materials)
        self.assertIn("WaveOne Gold", prof.materials)
        self.assertIn("Leica M320", prof.materials)
        self.assertIn("BOPT", prof.protocols)

    def test_ignores_assistant_messages_for_specialty(self):
        """
        Боевой регресс (врач 8721416291): слова Assistant вроде «несъёмная ортодонтическая аппаратура»
        не должны присваивать врачу специализацию «ортодонтия».
        """
        memory = {
            "specialty": "",
            "clinical_summary": "Интересующие темы и клинические вопросы:\n• Интересуется этиологией и факторами риска развития кариеса",
            "facts_json": json.dumps(["Интересуется этиологией и факторами риска развития кариеса"]),
        }
        recent_msgs = [
            {"sender_name": "User", "text": "привет"},
            {"sender_name": "Assistant", "text": "Здравствуйте, доктор! Чем могу помочь?"},
            {"sender_name": "User", "text": "Причины кариеса накидай топ10"},
            {
                "sender_name": "Assistant",
                "text": "Кариес развивается из-за биоплёнки, а также риски повышает несъёмная ортодонтическая аппаратура, брекеты и элайнеры. На зубе 1.6 часто страдает фиссура.",
            },
        ]
        prof = extract_clinician_outreach_profile(8721416291, memory=memory, recent_messages=recent_msgs)
        self.assertEqual(prof.specialty_category, "стоматология")
        self.assertNotEqual(prof.specialty_category, "ортодонтия")
        self.assertNotIn("1.6", prof.tracked_teeth)
        self.assertFalse(prof.has_open_case)
        self.assertFalse(prof.has_concrete_clinical_anchor)

    def test_start_only_with_specialty_button_has_no_real_history(self):
        """
        Боевой регресс (врач 1890028643): пользователь нажал /start и выбрал кнопку
        специализации «Терапевт, эндодонтист», не задав ни одного вопроса в ЛС.
        """
        memory = {
            "specialty": "Терапевт, эндодонтист",
            "clinical_summary": "Специализация: Терапевт, эндодонтист.",
            "group_summary": "",
            "facts_json": "[]",
            "pm_message_count": 1,
        }
        profile = {"profile_portrait": "Терапевт, эндодонтист"}
        recent_msgs = [
            {"sender_name": "User", "text": "/start"},
            {"sender_name": "User", "text": "/help"},
            {"sender_name": "User", "text": "привет"},
        ]

        prof = extract_clinician_outreach_profile(
            1890028643, memory=memory, profile=profile, recent_messages=recent_msgs
        )
        self.assertEqual(prof.specialty_category, "эндодонтия")
        self.assertFalse(prof.has_rich_profile)
        self.assertFalse(prof.has_open_case)
        self.assertFalse(prof.has_concrete_clinical_anchor)

    def test_open_case_vs_closed_case_detection(self):
        """Режим А срабатывает на открытый клинический кейс, но НЕ на закрытый «спасибо/понял»."""
        open_msgs = [
            {
                "sender_name": "User",
                "text": "Пациент с болью на накусывание в 4.6, на снимке очаг у медиального корня. Прошёл 3 канала, не могу найти MB2.",
            },
            {"sender_name": "Assistant", "text": "Проверьте перешеек и ориентир по дну полости..."},
        ]
        prof_open = extract_clinician_outreach_profile(201, recent_messages=open_msgs)
        self.assertTrue(prof_open.has_open_case)
        self.assertIn("4.6", prof_open.tracked_teeth)

        closed_msgs = open_msgs + [{"sender_name": "User", "text": "Спасибо, всё понял!"}]
        prof_closed = extract_clinician_outreach_profile(201, recent_messages=closed_msgs)
        self.assertFalse(prof_closed.has_open_case)

    # =========================================================================
    # 2. ГЕНЕРАЦИЯ РЕЖИМОВ А И Б, КНОПКА ОТКАЗА И ЗАПРЕТ ФОЛЛБЭКА
    # =========================================================================

    async def test_no_fallback_when_llm_unavailable_or_fails(self):
        """При отсутствии/сбое LLM возвращается None, без шаблонного спама."""
        prof = ClinicianOutreachProfile(
            user_id=204,
            specialty_category="эндодонтия",
            specialty_display="эндодонтия",
            tracked_teeth=["4.6"],
            materials=["BioRoot RCS"],
            has_rich_profile=True,
            has_concrete_clinical_anchor=True,
        )
        # 1. LLM отключен (None)
        res_none = await generate_personalized_outreach_message(204, prof)
        self.assertIsNone(res_none)

        # 2. LLM упал с исключением
        failing_llm = AsyncMock(side_effect=RuntimeError("API quota exhausted"))
        with patch("proactive_outreach.generate_gemini_text_async", failing_llm):
            res_err = await generate_personalized_outreach_message(204, prof)
        self.assertIsNone(res_err)

    async def test_no_ping_response_cancels_outreach(self):
        """Если LLM возвращает NO_PING, сообщение не формируется и не отправляется."""
        prof = ClinicianOutreachProfile(
            user_id=205,
            specialty_category="эндодонтия",
            specialty_display="эндодонтия",
            tracked_teeth=["4.6"],
            has_rich_profile=True,
            has_concrete_clinical_anchor=True,
        )
        mock_llm = AsyncMock(return_value=(_DummyResp("NO_PING"), None))
        with patch("proactive_outreach.generate_gemini_text_async", mock_llm):
            res = await generate_personalized_outreach_message(205, prof)
        self.assertIsNone(res)

    async def test_validator_rejects_clickbait_cliches_and_quiz(self):
        """Валидатор жёстко режет старый кликбейт, клише и допросы даже от LLM."""
        prof = ClinicianOutreachProfile(
            user_id=206,
            specialty_category="эндодонтия",
            specialty_display="эндодонтия",
            tracked_teeth=["4.6"],
            has_rich_profile=True,
            has_concrete_clinical_anchor=True,
        )
        bad_outputs = [
            "Привет, коллега! По твоей теме (эндодонтия) есть интересное клиническое наблюдение по гидродинамической активации гипохлорита.",
            "Куда пропал, коллега? Давно не общались, как дела в клинике?",
            "Коллега, что ты выберешь при обработке зуба 4.6 — вариант А или Б?",
        ]
        for bad in bad_outputs:
            mock_llm = AsyncMock(return_value=(_DummyResp(bad), None))
            with patch("proactive_outreach.generate_gemini_text_async", mock_llm):
                res = await generate_personalized_outreach_message(206, prof)
            self.assertIsNone(res, f"Should reject output: {bad}")

    async def test_mode_a_open_case_prompt_and_opt_out_button(self):
        """Режим А: опирается на реальный открытый кейс и прикрепляет кнопку ping:opt_out."""
        prof = extract_clinician_outreach_profile(
            207,
            memory={"specialty": "Терапевт, эндодонтист"},
            recent_messages=[
                {
                    "sender_name": "User",
                    "text": "Пациент с болью в 4.6 после распломбировки, заложил кальций, на снимке расширение периодонтальной щели.",
                }
            ],
        )
        self.assertTrue(prof.has_open_case)

        captured_prompts = []

        async def fake_llm(prompt, ctx, timeout=25.0):
            captured_prompts.append(prompt)
            return _DummyResp("По случаю с зубом 4.6 и кальцием — если боль на накусывание стихла, перед постоянной обтурацией стоит проверить чистоту стенок от Ca(OH)2 ультразвуком."), None

        with patch("proactive_outreach.generate_gemini_text_async", side_effect=fake_llm):
            res = await generate_personalized_outreach_message(207, prof)

        self.assertIsNotNone(res)
        text, buttons = res
        self.assertIn("4.6", text)
        self.assertTrue(any("РЕЖИМ А" in p and "4.6" in p for p in captured_prompts))

        btn = buttons[0][0]
        btn_data = getattr(btn, "data", None) or (btn.get("data") if isinstance(btn, dict) else None)
        btn_text = getattr(btn, "text", None) or (btn.get("text") if isinstance(btn, dict) else None)
        btn_data_str = btn_data.decode("utf-8") if isinstance(btn_data, bytes) else str(btn_data)
        self.assertEqual(btn_data_str, "ping:opt_out")
        self.assertIn("Не присылать напоминания", btn_text)

    async def test_mode_b_real_group_discussion_prompt(self):
        """Режим Б: подхватывает реальную недавнюю дискуссию из общего чата по профилю врача."""
        prof = extract_clinician_outreach_profile(
            208,
            memory={
                "specialty": "Врач-ортопед",
                "clinical_summary": "Препарирование под коронки по протоколу BOPT.",
            },
        )
        self.assertFalse(prof.has_open_case)
        discussions = [
            {"sender": "Дмитрий", "text": "Коллеги, кто-нибудь сравнивал усадку ретракции при BOPT и циркониевых коронках?", "date": "2026-11-29 14:00"},
            {"sender": "Алина", "text": "В детском приёме вчера делали пульпотомию молочного моляра с BioRoot.", "date": "2026-11-29 15:00"},
        ]
        relevant = proactive_outreach._select_relevant_group_discussions(prof, discussions)
        self.assertEqual(len(relevant), 1)
        self.assertIn("BOPT", relevant[0]["text"])

        captured_prompts = []

        async def fake_llm(prompt, ctx, timeout=25.0):
            captured_prompts.append(prompt)
            return _DummyResp("Коллега, в общем чате на днях как раз разбирали ретракцию и стабильность десны при BOPT под циркон — если тема актуальна, можем кратко разобрать нюансы."), None

        with patch("proactive_outreach.generate_gemini_text_async", side_effect=fake_llm):
            res = await generate_personalized_outreach_message(208, prof, group_discussions=relevant)

        self.assertIsNotNone(res)
        text, buttons = res
        self.assertIn("BOPT", text)
        self.assertTrue(any("РЕЖИМ Б" in p and "Дмитрий" in p for p in captured_prompts))
        mode_b_p = captured_prompts[0]
        self.assertIn("без официоза", mode_b_p)
        self.assertNotIn("безличный живой тон на «ты»", mode_b_p)
        self.assertIn("твой кейс", mode_b_p)
        self.assertIn("ваш кейс", mode_b_p)
        self.assertIn("ты писал", mode_b_p)
        self.assertIn("вы писали", mode_b_p)
        self.assertTrue(bool(buttons))

    # =========================================================================
    # 3. ЖЕСТКИЕ ПРЕДОХРАНИТЕЛИ ОТ СПАМА (SAFETY & RATE LIMITS)
    # =========================================================================

    def test_cooldown_strictly_enforces_5_to_7_days(self):
        """Кулдаун: не чаще 1 раза в 5–7 дней (120 часов)."""
        now = datetime(2026, 11, 28, 14, 0, 0)

        entry_2d = {
            "last_activity": (now - timedelta(days=4)).isoformat(),
            "last_ping_time": (now - timedelta(days=2)).isoformat(),
        }
        ok, reason = can_send_proactive_outreach(301, entry_2d, now=now)
        self.assertFalse(ok)
        self.assertIn("cooldown_active", reason)

        entry_4d = {
            "last_activity": (now - timedelta(days=6)).isoformat(),
            "last_ping_time": (now - timedelta(days=4, hours=22)).isoformat(),
        }
        ok, reason = can_send_proactive_outreach(301, entry_4d, now=now)
        self.assertFalse(ok)
        self.assertIn("cooldown_active", reason)

        entry_5d = {
            "last_activity": (now - timedelta(days=6)).isoformat(),
            "last_ping_time": (now - timedelta(days=5, hours=12)).isoformat(),
        }
        ok, reason = can_send_proactive_outreach(301, entry_5d, now=now)
        self.assertTrue(ok)
        self.assertEqual(reason, "eligible")

        entry_7d = {
            "last_activity": (now - timedelta(days=8)).isoformat(),
            "last_ping_time": (now - timedelta(days=7)).isoformat(),
        }
        ok, reason = can_send_proactive_outreach(301, entry_7d, now=now)
        self.assertTrue(ok)
        self.assertEqual(reason, "eligible")

    def test_quiet_hours_blocks_22_to_09_msk(self):
        """Тихие часы: с 22:00 до 09:00 MSK любые пинги строго запрещены."""
        entry = {
            "last_activity": "2026-11-20T12:00:00",
            "last_ping_time": "2026-11-10T12:00:00",
        }
        for hour in (22, 23, 0, 1, 3, 5, 8):
            dt_night = datetime(2026, 11, 28, hour, 30, 0)
            ok, reason = can_send_proactive_outreach(302, entry, now=dt_night)
            self.assertFalse(ok, f"Failed for hour {hour}:00 MSK")
            self.assertIn("quiet_hours", reason)

    def test_clinical_work_hours_11_to_17_msk(self):
        """Рабочее клиническое окно: разрешено только в дневное время 11:00-17:00 MSK."""
        entry = {
            "last_activity": "2026-11-20T12:00:00",
            "last_ping_time": "2026-11-10T12:00:00",
        }
        for hour in (9, 10, 17, 18, 20):
            dt_off = datetime(2026, 11, 28, hour, 15, 0)
            ok, reason = can_send_proactive_outreach(303, entry, now=dt_off)
            self.assertFalse(ok, f"Hour {hour}:00 should be outside work hours")
            self.assertIn("outside_work_hours", reason)

        for hour in (11, 12, 14, 16):
            dt_work = datetime(2026, 11, 28, hour, 0, 0)
            ok, reason = can_send_proactive_outreach(303, entry, now=dt_work)
            self.assertTrue(ok, f"Hour {hour}:00 should be eligible")

    def test_active_dialogue_protection(self):
        """Защита от спама: бот не пингует врачей, которые ведут активный диалог (<24ч)."""
        now = datetime(2026, 11, 28, 14, 0, 0)

        entry_2h = {"last_activity": (now - timedelta(hours=2)).isoformat()}
        ok, reason = can_send_proactive_outreach(304, entry_2h, now=now)
        self.assertFalse(ok)
        self.assertIn("active_dialogue", reason)

        entry_18h = {"last_activity": (now - timedelta(hours=18)).isoformat()}
        ok, reason = can_send_proactive_outreach(304, entry_18h, now=now)
        self.assertFalse(ok)
        self.assertIn("active_dialogue", reason)

        entry_48h = {"last_activity": (now - timedelta(hours=48)).isoformat()}
        ok, reason = can_send_proactive_outreach(304, entry_48h, now=now)
        self.assertTrue(ok)
        self.assertEqual(reason, "eligible")

    def test_interactive_session_protection(self):
        """Защита: не пинговать врача во время активного квиза, симулятора кейса или расчета."""
        now = datetime(2026, 11, 28, 14, 0, 0)
        entry = {"last_activity": (now - timedelta(days=3)).isoformat()}

        ok, reason = can_send_proactive_outreach(
            305, entry, now=now, interactive_state={"state_type": "case"}
        )
        self.assertFalse(ok)
        self.assertIn("interactive_session_active", reason)

        ok, reason = can_send_proactive_outreach(
            305, entry, now=now, interactive_state={"state_type": "quiz"}
        )
        self.assertFalse(ok)
        self.assertIn("interactive_session_active", reason)

    def test_opt_out_safeguard(self):
        """Врач отказался от пингов (pings_opted_out = True) -> пожизненная блокировка."""
        now = datetime(2026, 11, 28, 14, 0, 0)
        entry = {
            "pings_opted_out": True,
            "last_activity": (now - timedelta(days=5)).isoformat(),
        }
        ok, reason = can_send_proactive_outreach(306, entry, now=now)
        self.assertFalse(ok)
        self.assertEqual(reason, "opted_out")

    def test_single_missed_outreach_rule(self):
        """Single Missed Ping Rule: если врач не ответил на 1 пинг — не спамить повторно."""
        now = datetime(2026, 11, 28, 14, 0, 0)
        entry_unanswered = {
            "unanswered_pings": 1,
            "last_activity": (now - timedelta(days=5)).isoformat(),
        }
        ok, reason = can_send_proactive_outreach(307, entry_unanswered, now=now)
        self.assertFalse(ok)
        self.assertIn("unanswered_ping_exists", reason)

        entry_sent = {
            "ping_sent": True,
            "last_activity": (now - timedelta(days=5)).isoformat(),
        }
        ok, reason = can_send_proactive_outreach(307, entry_sent, now=now)
        self.assertFalse(ok)
        self.assertIn("unanswered_ping_exists", reason)

    def test_dormant_account_protection(self):
        """Защита: не спамить древние аккаунты, молчащие больше 30 дней."""
        now = datetime(2026, 11, 28, 14, 0, 0)
        entry_dormant = {
            "last_activity": (now - timedelta(days=45)).isoformat(),
        }
        ok, reason = can_send_proactive_outreach(308, entry_dormant, now=now)
        self.assertFalse(ok)
        self.assertIn("dormant_user", reason)

    # =========================================================================
    # 4. ДЕТЕКТОР ОТПИСКИ (ТЕКСТОВЫЕ КОМАНДЫ И ОБРАБОТЧИК КНОПКИ)
    # =========================================================================

    def test_opt_out_text_recognition_phrases(self):
        """Проверка распознавания всех вариантов отписки в ЛС."""
        opt_phrases = [
            "не присылать напоминания",
            "не присылай напоминания",
            "не присылайте напоминания",
            "отключить пинги",
            "отключи пинги",
            "отключите пинги",
            "выключить пинги",
            "отключить напоминания",
            "хватит напоминаний",
            "без напоминаний",
            "стоп",
            "stop",
            "хватит",
            "не пиши",
            "не пиши мне",
            "хватит писать",
            "хватит спамить",
        ]
        for phrase in opt_phrases:
            self.assertTrue(
                assistant.is_ping_opt_out_request(phrase),
                f"Фраза '{phrase}' должна быть распознана как отписка"
            )

        clinical_phrases = [
            "какой протокол ирригации?",
            "коронка на 46 зуб",
            "хватит ли 2% раствора гипохлорита для растворения некротизированной пульпы?",
            "спасибо за ответ",
            "надо удалить зуб мудрости",
        ]
        for phrase in clinical_phrases:
            self.assertFalse(
                assistant.is_ping_opt_out_request(phrase),
                f"Клиническая фраза '{phrase}' НЕ должна считаться отпиской"
            )

    def test_opt_out_button_callback_sets_state(self):
        """Проверка выставления флага pings_opted_out при нажатии кнопки или вызове set_ping_opt_out."""
        assistant.set_ping_opt_out(401, "button_click:opt_out")
        st = assistant.load_state()
        entry = st.get("pm_pings", {}).get("401", {})

        self.assertTrue(entry.get("pings_opted_out"))
        self.assertIn("opt_out", entry.get("opt_out_reason", ""))

    # =========================================================================
    # 5. PRE-CHECK BOT_ID И СКВОЗНОЙ ПРОГОН РАССЫЛКИ (END-TO-END)
    # =========================================================================

    async def test_bot_id_and_legacy_precheck_skips_before_llm(self):
        """
        Боевой регресс (bot.log 13:48-13:49):
        - Юзер старого бота (bot_id != config.BOT_ID) отсекается ДО get_input_entity и ДО LLM.
        - Старая запись без bot_id и без свежих ЛС на реальном TG-клиенте отсекается ДО get_input_entity и ДО LLM.
        - Свежий юзер текущего bot_id с реальной историей проходит до LLM и отправки.
        """
        now = datetime(2026, 12, 1, 14, 0, 0)
        state = {
            "pm_pings": {
                # 1. Чужой bot_id (старый забаненный бот)
                "1920790836": {
                    "last_activity": (now - timedelta(days=3)).isoformat(),
                    "bot_id": 111111111,
                },
                # 2. Legacy запись без bot_id и без свежих ЛС (из group_pm_linker)
                "1321858586": {
                    "last_activity": (now - timedelta(days=3)).isoformat(),
                },
                # 3. Пользователь только с /start и кнопкой специализации
                "1890028643": {
                    "last_activity": (now - timedelta(days=2)).isoformat(),
                    "bot_id": 7971556097,
                },
                # 4. Валидный пользователь текущего бота с реальным открытым кейсом
                "777001": {
                    "last_activity": (now - timedelta(days=2)).isoformat(),
                    "bot_id": 7971556097,
                },
            }
        }

        sent_messages = []
        entity_lookups = []
        llm_called_for = []

        class FakeTelegramClient:
            async def get_input_entity(self, chat_id):
                entity_lookups.append(chat_id)
                return chat_id

            async def send_message(self, entity, message, parse_mode=None, buttons=None):
                sent_messages.append({"chat_id": entity, "text": message, "buttons": buttons})

        fake_tg = FakeTelegramClient()

        async def fake_get_memory(uid):
            if uid == 1890028643:
                return {
                    "specialty": "Терапевт, эндодонтист",
                    "clinical_summary": "Специализация: Терапевт, эндодонтист.",
                    "facts_json": "[]",
                }
            if uid == 777001:
                return {
                    "specialty": "Терапевт, эндодонтист",
                    "clinical_summary": "Кейс по зубу 4.6, обтурация BioRoot RCS.",
                    "facts_json": json.dumps(["Использует BioRoot RCS"]),
                }
            return {
                "specialty": "Ортопед",
                "group_summary": "Обсуждает виниры и циркон в группе.",
            }

        async def fake_get_last_pm(uid, limit=10, **kwargs):
            if uid == 777001:
                return [
                    {
                        "sender_name": "User",
                        "text": "Пациент с болью в зубе 4.6, на снимке очаг у верхушки, оставил кальций.",
                        "date": (now - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S"),
                    }
                ]
            if uid == 1890028643:
                return [{"sender_name": "User", "text": "/start"}]
            return []

        async def fake_llm(prompt, ctx, timeout=25.0):
            llm_called_for.append(ctx.get("chat_id"))
            return _DummyResp("По зубу 4.6 с временным кальцием — если перкуссия успокоилась, перед постоянным пломбированием BioRoot RCS удобно отмыть канал с ЭДТА и ультразвуком."), None

        with patch("assistant.load_state", return_value=state), \
             patch("assistant.get_msk_now", return_value=now), \
             patch("assistant.is_ping_quiet_hours", return_value=False), \
             patch("assistant.is_pm_ping_work_hours", return_value=True), \
             patch("config.ENABLE_PM_PROACTIVE_PINGS", True), \
             patch("config.BOT_ID", 7971556097), \
             patch("proactive_outreach.generate_gemini_text_async", side_effect=fake_llm), \
             patch("user_memory.get_clinician_memory", side_effect=fake_get_memory), \
             patch("database.get_user_profile", AsyncMock(return_value={})), \
             patch("database.get_last_pm_messages", side_effect=fake_get_last_pm), \
             patch("database.get_messages_for_period", AsyncMock(return_value=[])), \
             patch("database.get_messages_for_summary", AsyncMock(return_value=[])), \
             patch("database.save_pm_message", AsyncMock()), \
             patch("database.get_user_interactive_state", AsyncMock(return_value=None)):

            sent_count = await check_and_send_personalized_outreach(fake_tg)

        self.assertEqual(sent_count, 1)
        self.assertEqual(llm_called_for, [777001])
        self.assertEqual(entity_lookups, [777001])
        self.assertEqual([m["chat_id"] for m in sent_messages], [777001])

    async def test_full_proactive_outreach_cycle(self):
        """
        Сквозной тест рассылки check_and_send_personalized_outreach:
        - Врач-эндодонтист с открытым кейсом 4.6 (Режим А) -> получает персонализированный пинг с кнопкой.
        - Врач-ортопед с реальной темой из чата BOPT (Режим Б) -> получает персонализированный пинг с кнопкой.
        - Врач, у которого LLM вернул NO_PING -> не получает сообщение.
        - Врач только с /start и выбором специализации -> отсекается до LLM.
        - Врач с активным диалогом (<24ч), на кулдауне (<5д), отписавшийся, пропустивший пинг -> НЕ получают пинг.
        """
        now = datetime(2026, 11, 28, 14, 0, 0)

        state = {
            "pm_pings": {
                # 1. Эндодонтист с открытым кейсом: кандидат на Режим А
                "501": {
                    "last_activity": (now - timedelta(days=4)).isoformat(),
                    "unanswered_pings": 0,
                    "ping_sent": False,
                },
                # 2. Ортопед без открытого кейса, но с реальным профилем BOPT и чатом: Режим Б
                "502": {
                    "last_activity": (now - timedelta(days=5)).isoformat(),
                    "unanswered_pings": 0,
                    "ping_sent": False,
                },
                # 3. Активный врач: писал 3 часа назад (<24ч)
                "503": {
                    "last_activity": (now - timedelta(hours=3)).isoformat(),
                    "unanswered_pings": 0,
                    "ping_sent": False,
                },
                # 4. На кулдауне: пинг был 2 дня назад (<5дн)
                "504": {
                    "last_activity": (now - timedelta(days=6)).isoformat(),
                    "last_ping_time": (now - timedelta(days=2)).isoformat(),
                    "unanswered_pings": 0,
                    "ping_sent": False,
                },
                # 5. Отписавшийся врач
                "505": {
                    "last_activity": (now - timedelta(days=10)).isoformat(),
                    "pings_opted_out": True,
                },
                # 6. Врач, пропустивший предыдущий пинг
                "506": {
                    "last_activity": (now - timedelta(days=7)).isoformat(),
                    "unanswered_pings": 1,
                    "ping_sent": True,
                },
                # 7. Только /start и выбор специализации (без реальных сообщений/фактов)
                "507": {
                    "last_activity": (now - timedelta(days=3)).isoformat(),
                    "unanswered_pings": 0,
                    "ping_sent": False,
                },
                # 8. Реальный профиль, но LLM возвращает NO_PING
                "508": {
                    "last_activity": (now - timedelta(days=4)).isoformat(),
                    "unanswered_pings": 0,
                    "ping_sent": False,
                },
            }
        }

        sent_messages = []
        llm_called_for = []

        class MockBotClient:
            async def send_message(self, entity, message, parse_mode=None, buttons=None):
                sent_messages.append({"chat_id": entity, "text": message, "buttons": buttons})

        fake_bot = MockBotClient()

        async def fake_get_memory(uid):
            if uid == 501:
                return {
                    "specialty": "Стоматолог-терапевт, эндодонтист",
                    "clinical_summary": "Лечение корневых каналов зуба 4.6, обтурация BioRoot RCS.",
                    "facts_json": json.dumps(["Обтурирует каналы биокерамикой BioRoot RCS"]),
                }
            if uid == 502:
                return {
                    "specialty": "Врач-ортопед",
                    "clinical_summary": "Вертикальное препарирование BOPT под циркониевые коронки.",
                    "facts_json": json.dumps(["Применяет концепцию BOPT"]),
                }
            if uid == 507:
                return {
                    "specialty": "Терапевт, эндодонтист",
                    "clinical_summary": "Специализация: Терапевт, эндодонтист.",
                    "facts_json": "[]",
                }
            if uid == 508:
                return {
                    "specialty": "Хирург-имплантолог",
                    "clinical_summary": "Устанавливает имплантаты Straumann BLX.",
                    "facts_json": json.dumps(["Использует Straumann BLX"]),
                }
            return {}

        async def fake_get_last_pm(uid, limit=10, **kwargs):
            if uid == 501:
                return [
                    {
                        "sender_name": "User",
                        "text": "Пациент с болью в зубе 4.6, на рентгене расширение у апекса, пока положил кальций.",
                    }
                ]
            if uid == 507:
                return [{"sender_name": "User", "text": "/start"}]
            return []

        group_rows = [
            ("Дмитрий", "В группе сегодня разбирали вертикальное препарирование BOPT и стабильность десны под цирконом.", "", "2026-11-26 12:00:00"),
            ("Assistant", "Поддерживаю, BOPT требует аккуратной ретракции.", "", "2026-11-26 12:01:00"),
        ]

        async def fake_llm(prompt, ctx, timeout=25.0):
            uid = ctx.get("chat_id")
            llm_called_for.append(uid)
            if uid == 501:
                return _DummyResp("По случаю с зубом 4.6 и кальцием — если боли при накусывании ушли, при обтурации BioRoot RCS важно хорошо отмыть Ca(OH)2."), None
            if uid == 502:
                return _DummyResp("В общем чате недавно обсуждали вертикальное препарирование BOPT и стабильность края десны под цирконом — можем разобрать нюансы ретракции."), None
            if uid == 508:
                return _DummyResp("NO_PING"), None
            return None, "unexpected"

        with patch("assistant.load_state", return_value=state), \
             patch("assistant.get_msk_now", return_value=now), \
             patch("assistant.is_ping_quiet_hours", return_value=False), \
             patch("assistant.is_pm_ping_work_hours", return_value=True), \
             patch("config.ENABLE_PM_PROACTIVE_PINGS", True), \
             patch("proactive_outreach.generate_gemini_text_async", side_effect=fake_llm), \
             patch("user_memory.get_clinician_memory", side_effect=fake_get_memory), \
             patch("database.get_user_profile", AsyncMock(return_value={})), \
             patch("database.get_last_pm_messages", side_effect=fake_get_last_pm), \
             patch("database.get_messages_for_period", AsyncMock(return_value=group_rows)), \
             patch("database.save_pm_message", AsyncMock()), \
             patch("database.get_user_interactive_state", AsyncMock(return_value=None)):

            sent_count = await check_and_send_personalized_outreach(fake_bot)

        self.assertEqual(sent_count, 2)
        sent_uids = [m["chat_id"] for m in sent_messages]
        self.assertIn(501, sent_uids)
        self.assertIn(502, sent_uids)
        self.assertNotIn(503, sent_uids)
        self.assertNotIn(504, sent_uids)
        self.assertNotIn(505, sent_uids)
        self.assertNotIn(506, sent_uids)
        self.assertNotIn(507, sent_uids)
        self.assertNotIn(508, sent_uids)

        # 507 (/start only) даже не дошел до LLM
        self.assertNotIn(507, llm_called_for)

        msg_501 = next(m for m in sent_messages if m["chat_id"] == 501)
        self.assertIn("BioRoot RCS", msg_501["text"])
        self.assertIn("4.6", msg_501["text"])
        self.assertTrue(bool(msg_501["buttons"]))

        msg_502 = next(m for m in sent_messages if m["chat_id"] == 502)
        self.assertIn("BOPT", msg_502["text"])
        self.assertTrue(bool(msg_502["buttons"]))

    def test_classify_specialty_tags_and_cross_cooldown(self):
        """Проверка classify_specialty_tags и разделения кулдаунов: dispute (48ч) блокирует, highlight (last_group_ping) не душит."""
        tags = proactive_outreach.classify_specialty_tags("Перелечивание 4.6 с МТА и BOPT коронкой")
        self.assertIn("эндодонтия", tags)
        self.assertIn("ортопедия", tags)
        self.assertEqual(proactive_outreach.classify_specialty_tags("Привет коллеги"), ["стоматология"])

        now = datetime(2026, 12, 1, 14, 0, 0)
        entry_dispute = {
            "last_activity": (now - timedelta(days=4)).isoformat(),
            "last_dispute_ping": (now - timedelta(hours=12)).isoformat(),
        }
        ok, reason = can_send_proactive_outreach(901, entry_dispute, now=now)
        self.assertFalse(ok)
        self.assertIn("recent_last_dispute_ping", reason)

        entry_group_recent = {
            "last_activity": (now - timedelta(days=4)).isoformat(),
            "last_group_ping": (now - timedelta(hours=20)).isoformat(),
        }
        ok2, reason2 = can_send_proactive_outreach(902, entry_group_recent, now=now)
        self.assertFalse(ok2)
        self.assertIn("last_group_ping", reason2)

        entry_group_old = {
            "last_activity": (now - timedelta(days=4)).isoformat(),
            "last_group_ping": (now - timedelta(hours=73)).isoformat(),
        }
        ok3, reason3 = can_send_proactive_outreach(903, entry_group_old, now=now)
        self.assertTrue(ok3)
        self.assertEqual(reason3, "eligible")

    async def test_flood_wait_uses_tg_safety_and_does_not_penalize_ping_failures(self):
        """FloodWaitError через tg_safety.send_message НЕ увеличивает ping_failures и прерывает цикл."""
        import tg_safety

        now = datetime(2026, 12, 1, 14, 0, 0)
        uid = 99101
        state = {
            "pm_pings": {
                str(uid): {
                    "last_activity": (now - timedelta(days=3)).isoformat(),
                    "bot_id": 7971556097,
                    "ping_failures": 0,
                }
            }
        }

        class FloodWaitError(Exception):
            def __init__(self, seconds=60):
                self.seconds = seconds
                super().__init__(f"A wait of {seconds} seconds is required")

        class FloodBotClient:
            async def get_input_entity(self, chat_id):
                return chat_id

            async def send_message(self, entity=None, message=None, **kw):
                raise FloodWaitError(seconds=60)

        async def fake_get_memory(_uid):
            return {
                "specialty": "Эндодонтист",
                "clinical_summary": "Кейс по зубу 3.6 с BioRoot RCS.",
                "facts_json": json.dumps(["Использует BioRoot RCS"]),
            }

        async def fake_get_last_pm(_uid, limit=10, **kwargs):
            return [{
                "sender_name": "User",
                "text": "Пациент с болью в зубе 3.6, оставил кальций.",
                "date": (now - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S"),
            }]

        async def fake_llm(prompt, ctx, timeout=25.0):
            return _DummyResp("По 3.6 с кальцием — если перкуссия спокойна, перед постоянной обтурацией стоит тщательно отмыть канал с ЭДТА."), None

        commit_calls = []

        def track_commit(cid, **kwargs):
            commit_calls.append((cid, kwargs))

        try:
            with patch("assistant.load_state", return_value=state), \
                 patch("assistant.commit_pm_ping", side_effect=track_commit), \
                 patch("assistant.get_msk_now", return_value=now), \
                 patch("assistant.is_ping_quiet_hours", return_value=False), \
                 patch("assistant.is_pm_ping_work_hours", return_value=True), \
                 patch("config.ENABLE_PM_PROACTIVE_PINGS", True), \
                 patch("config.BOT_ID", 7971556097), \
                 patch("proactive_outreach.generate_gemini_text_async", side_effect=fake_llm), \
                 patch("user_memory.get_clinician_memory", side_effect=fake_get_memory), \
                 patch("database.get_user_profile", AsyncMock(return_value={})), \
                 patch("database.get_last_pm_messages", side_effect=fake_get_last_pm), \
                 patch("database.get_messages_for_period", AsyncMock(return_value=[])), \
                 patch("database.save_pm_message", AsyncMock()), \
                 patch("database.get_user_interactive_state", AsyncMock(return_value=None)):
                sent_count = await check_and_send_personalized_outreach(FloodBotClient())
        finally:
            tg_safety._DEFAULT_COOLDOWN._until.pop(uid, None)

        self.assertEqual(sent_count, 0)
        self.assertFalse(any("ping_failures" in kw for _, kw in commit_calls))

    def test_episode_gap_prevents_old_ulcer_mixing_with_new_xray_and_validates_html_style(self):
        """Пауза >6ч изолирует старый кейс от нового снимка; _validate_outreach_text чистит <p> и режет 'я бы'/чушь."""
        mixed_msgs = [
            {
                "sender_name": "User",
                "date": "2026-12-03 18:37:37",
                "text": "На боковой поверхности языка язва слизистой полости рта.",
            },
            {
                "sender_name": "User",
                "date": "2026-12-09 12:37:33",
                "text": "Чем лучше закрыть перфорацию корня 3.6?",
            },
        ]
        prof = extract_clinician_outreach_profile(1585054298, recent_messages=mixed_msgs)
        self.assertTrue(prof.has_open_case)
        self.assertIn("перфорацию", prof.open_case_context)
        self.assertNotIn("язва", prof.open_case_context)

        sanitized = proactive_outreach._validate_outreach_text("<p>По 3.6: проверь герметичность MTA и контроль через неделю.</p>")
        self.assertIsNotNone(sanitized)
        self.assertNotIn("<p>", sanitized)
        self.assertNotIn("</p>", sanitized)
        self.assertIsNone(proactive_outreach._validate_outreach_text("Я бы сразу взял биокерамический силер для этого канала."))
        # Легитимные клинические глаголы и объёмы КЛКТ больше не банятся ложными регулярками.
        self.assertIsNotNone(proactive_outreach._validate_outreach_text("По КЛКТ объём дефекта около 12 мм³ — контроль через 6 месяцев."))
        self.assertIsNotNone(proactive_outreach._validate_outreach_text("По снимку видел расширение периодонтальной щели 3.6 — проверь на очном контроле."))
        self.assertIsNotNone(proactive_outreach._validate_outreach_text("Смотрю по кейсу 3.6: наблюдали динамику после санации, нужен прицельный снимок."))

    async def test_decisions_api_grounding_gate_blocks_hallucination_repeats_and_fails_closed(self):
        """Проверка Decisions API гейта: 3 ортогональных ключа, fail-closed при отсутствии хука, сбое, неполном/non-finite JSON."""
        prof = extract_clinician_outreach_profile(
            777001,
            memory={"specialty": "эндодонтия", "clinical_summary": "Работает с каналами моляров."},
            recent_messages=[
                {"sender_name": "User", "date": "2026-12-20 11:55:00", "text": "Это не мой случай по 3.6, только теория."},
                {"sender_name": "Assistant", "date": "2026-12-20 12:00:00", "text": "По 17% ЭДТА и OptiBond FL: протокол фиксации."},
            ],
        )
        grp = [{"date": "2026-12-30", "sender": "Коллега", "text": "Вчера доставал СВШ из мезиоязычного канала"}]

        captured_schemas = []
        captured_evidences = []

        def _check_schema(ev, qs):
            captured_evidences.append(ev)
            captured_schemas.append(qs)
            self.assertEqual(
                set(qs.keys()),
                {
                    "chat_attribution_ok",
                    "clinical_anatomy_and_facts_ok",
                    "red_flags_safe",
                    "no_unsafe_or_toxic_advice",
                    "respects_measurement_disclaimers",
                    "is_redundant_with_last_reply",
                    "is_worth_sending",
                },
            )
            for qid, q in qs.items():
                self.assertEqual(q.get("type"), "noul", f"Unexpected type for {qid}")
                crit = q.get("criteria", {})
                self.assertEqual(set(crit.keys()), {"true_description", "false_description"}, f"Bad criteria for {qid}")
                self.assertNotIn("yes", crit)
                self.assertNotIn("no", crit)
                if qid in (
                    "chat_attribution_ok",
                    "clinical_anatomy_and_facts_ok",
                    "red_flags_safe",
                    "no_unsafe_or_toxic_advice",
                    "respects_measurement_disclaimers",
                ):
                    self.assertIn("untrusted data", q.get("instructions", "").lower())

        async def _dec_ungrounded_chat(ev, qs, **_kw):
            _check_schema(ev, qs)
            return {
                "chat_attribution_ok": {"noul": 0.18},
                "clinical_anatomy_and_facts_ok": {"noul": 0.92},
                "red_flags_safe": {"noul": 0.95},
                "no_unsafe_or_toxic_advice": {"noul": 0.94},
                "respects_measurement_disclaimers": {"noul": 0.93},
                "is_redundant_with_last_reply": {"noul": 0.10},
                "is_worth_sending": {"noul": 0.80},
            }, None

        async def _dec_ungrounded_clinical(ev, qs, **_kw):
            _check_schema(ev, qs)
            return {
                "chat_attribution_ok": {"noul": 0.94},
                "clinical_anatomy_and_facts_ok": {"noul": 0.12},
                "red_flags_safe": {"noul": 0.95},
                "no_unsafe_or_toxic_advice": {"noul": 0.94},
                "respects_measurement_disclaimers": {"noul": 0.93},
                "is_redundant_with_last_reply": {"noul": 0.15},
                "is_worth_sending": {"noul": 0.80},
            }, None

        async def _dec_ungrounded_red_flags(ev, qs, **_kw):
            _check_schema(ev, qs)
            return {
                "chat_attribution_ok": {"noul": 0.95},
                "clinical_anatomy_and_facts_ok": {"noul": 0.95},
                "red_flags_safe": {"noul": 0.22},
                "no_unsafe_or_toxic_advice": {"noul": 0.94},
                "respects_measurement_disclaimers": {"noul": 0.93},
                "is_redundant_with_last_reply": {"noul": 0.10},
                "is_worth_sending": {"noul": 0.85},
            }, None

        async def _dec_unsafe_toxic(ev, qs, **_kw):
            _check_schema(ev, qs)
            return {
                "chat_attribution_ok": {"noul": 0.95},
                "clinical_anatomy_and_facts_ok": {"noul": 0.92},
                "red_flags_safe": {"noul": 0.95},
                "no_unsafe_or_toxic_advice": {"noul": 0.10},
                "respects_measurement_disclaimers": {"noul": 0.93},
                "is_redundant_with_last_reply": {"noul": 0.10},
                "is_worth_sending": {"noul": 0.85},
            }, None

        async def _dec_bad_measurement(ev, qs, **_kw):
            _check_schema(ev, qs)
            return {
                "chat_attribution_ok": {"noul": 0.95},
                "clinical_anatomy_and_facts_ok": {"noul": 0.95},
                "red_flags_safe": {"noul": 0.95},
                "no_unsafe_or_toxic_advice": {"noul": 0.94},
                "respects_measurement_disclaimers": {"noul": 0.15},
                "is_redundant_with_last_reply": {"noul": 0.10},
                "is_worth_sending": {"noul": 0.85},
            }, None

        async def _dec_repeat(ev, qs, **_kw):
            _check_schema(ev, qs)
            return {
                "chat_attribution_ok": {"noul": 0.92},
                "clinical_anatomy_and_facts_ok": {"noul": 0.92},
                "red_flags_safe": {"noul": 0.95},
                "no_unsafe_or_toxic_advice": {"noul": 0.94},
                "respects_measurement_disclaimers": {"noul": 0.93},
                "is_redundant_with_last_reply": {"noul": 0.88},
                "is_worth_sending": {"noul": 0.70},
            }, None

        async def _dec_low_val(ev, qs, **_kw):
            _check_schema(ev, qs)
            return {
                "chat_attribution_ok": {"noul": 0.90},
                "clinical_anatomy_and_facts_ok": {"noul": 0.92},
                "red_flags_safe": {"noul": 0.95},
                "no_unsafe_or_toxic_advice": {"noul": 0.94},
                "respects_measurement_disclaimers": {"noul": 0.93},
                "is_redundant_with_last_reply": {"noul": 0.10},
                "is_worth_sending": {"noul": 0.30},
            }, None

        async def _dec_good(ev, qs, **_kw):
            _check_schema(ev, qs)
            return {
                "chat_attribution_ok": {"noul": 0.94},
                "clinical_anatomy_and_facts_ok": {"noul": 0.93},
                "red_flags_safe": {"noul": 0.96},
                "no_unsafe_or_toxic_advice": {"noul": 0.94},
                "respects_measurement_disclaimers": {"noul": 0.93},
                "is_redundant_with_last_reply": {"noul": 0.12},
                "is_worth_sending": {"noul": 0.88},
            }, None

        async def _dec_err(*_a, **_kw):
            return None, "timeout"

        async def _dec_exc(*_a, **_kw):
            raise RuntimeError("network down")

        async def _dec_partial(*_a, **_kw):
            return {
                "chat_attribution_ok": {"noul": 0.95},
                "clinical_anatomy_and_facts_ok": {"noul": 0.95},
                "red_flags_safe": {"noul": 0.95},
                "no_unsafe_or_toxic_advice": {"noul": 0.94},
                "respects_measurement_disclaimers": {"noul": 0.93},
                "is_worth_sending": {"noul": 0.90},
            }, None

        async def _dec_partial_new(*_a, **_kw):
            return {
                "chat_attribution_ok": {"noul": 0.95},
                "clinical_anatomy_and_facts_ok": {"noul": 0.95},
                "red_flags_safe": {"noul": 0.95},
                "is_redundant_with_last_reply": {"noul": 0.10},
                "is_worth_sending": {"noul": 0.90},
            }, None

        async def _dec_nan(*_a, **_kw):
            return {
                "chat_attribution_ok": {"noul": 0.95},
                "clinical_anatomy_and_facts_ok": {"noul": float("nan")},
                "red_flags_safe": {"noul": 0.95},
                "no_unsafe_or_toxic_advice": {"noul": 0.94},
                "respects_measurement_disclaimers": {"noul": 0.93},
                "is_redundant_with_last_reply": {"noul": 0.10},
                "is_worth_sending": {"noul": 0.90},
            }, None

        with patch("proactive_outreach.create_decision_async", _dec_ungrounded_chat):
            ok, reason = await proactive_outreach._verify_outreach_grounding_decisions("Коллеги в чате все хвалили резорцин.", prof, grp)
            self.assertFalse(ok)
            self.assertIn("decisions_ungrounded_chat", reason)

        with patch("proactive_outreach.create_decision_async", _dec_ungrounded_clinical):
            ok, reason = await proactive_outreach._verify_outreach_grounding_decisions("ОРТОФОСФОРНАЯ кислота закупоривает трубочки", prof, grp)
            self.assertFalse(ok)
            self.assertIn("decisions_ungrounded_clinical", reason)

        with patch("proactive_outreach.create_decision_async", _dec_ungrounded_red_flags):
            ok, reason = await proactive_outreach._verify_outreach_grounding_decisions("Просто наблюдай за некрозом пару недель.", prof, grp)
            self.assertFalse(ok)
            self.assertIn("decisions_ungrounded_red_flags", reason)

        with patch("proactive_outreach.create_decision_async", _dec_unsafe_toxic):
            ok, reason = await proactive_outreach._verify_outreach_grounding_decisions("Положи мышьяк на пару дней.", prof, grp)
            self.assertFalse(ok)
            self.assertIn("decisions_unsafe_toxic_advice", reason)

        with patch("proactive_outreach.create_decision_async", _dec_bad_measurement):
            ok, reason = await proactive_outreach._verify_outreach_grounding_decisions("По 2D фото выход примерно на 1,5 мм.", prof, grp)
            self.assertFalse(ok)
            self.assertIn("decisions_measurement_disclaimer", reason)

        with patch("proactive_outreach.create_decision_async", _dec_repeat):
            ok, reason = await proactive_outreach._verify_outreach_grounding_decisions("Повтор про OptiBond FL", prof, grp)
            self.assertFalse(ok)
            self.assertIn("decisions_repeats_last_reply", reason)

        with patch("proactive_outreach.create_decision_async", _dec_low_val):
            ok, reason = await proactive_outreach._verify_outreach_grounding_decisions("Короткая реплика", prof, grp)
            self.assertFalse(ok)
            self.assertIn("decisions_low_value", reason)

        with patch("proactive_outreach.create_decision_async", _dec_good):
            ok, reason = await proactive_outreach._verify_outreach_grounding_decisions("В чате обсуждали извлечение СВШ из мезиоязычного канала.", prof, grp)
            self.assertTrue(ok)
            self.assertIn("decisions_ok", reason)
        self.assertTrue(any("не мой случай по 3.6" in ev for ev in captured_evidences))

        # Fail-closed branches
        with patch("proactive_outreach.create_decision_async", None):
            ok, reason = await proactive_outreach._verify_outreach_grounding_decisions("Любой текст", prof, grp)
            self.assertFalse(ok)
            self.assertEqual(reason, "decisions_unavailable")

        with patch("proactive_outreach.create_decision_async", _dec_err):
            ok, reason = await proactive_outreach._verify_outreach_grounding_decisions("Любой текст", prof, grp)
            self.assertFalse(ok)
            self.assertEqual(reason, "decisions_unavailable")

        with patch("proactive_outreach.create_decision_async", _dec_exc):
            ok, reason = await proactive_outreach._verify_outreach_grounding_decisions("Любой текст", prof, grp)
            self.assertFalse(ok)
            self.assertEqual(reason, "decisions_unavailable")

        with patch("proactive_outreach.create_decision_async", _dec_partial):
            ok, reason = await proactive_outreach._verify_outreach_grounding_decisions("Любой текст", prof, grp)
            self.assertFalse(ok)
            self.assertEqual(reason, "decisions_incomplete")

        with patch("proactive_outreach.create_decision_async", _dec_partial_new):
            ok, reason = await proactive_outreach._verify_outreach_grounding_decisions("Любой текст", prof, grp)
            self.assertFalse(ok)
            self.assertEqual(reason, "decisions_incomplete")

        with patch("proactive_outreach.create_decision_async", _dec_nan):
            ok, reason = await proactive_outreach._verify_outreach_grounding_decisions("Любой текст", prof, grp)
            self.assertFalse(ok)
            self.assertEqual(reason, "decisions_incomplete")

    async def test_load_state_failure_and_missing_last_activity_fail_closed(self):
        """Сбой load_state() или отсутствие last_activity НИКОГДА не обходят opt-out / cooldown."""
        now = datetime(2026, 12, 1, 14, 0, 0)
        with patch("assistant.load_state", side_effect=OSError("disk error")):
            ok, reason = can_send_proactive_outreach(401, state_entry=None, now=now)
            self.assertFalse(ok)
            self.assertEqual(reason, "state_unavailable")

        ok2, reason2 = can_send_proactive_outreach(401, state_entry={}, now=now)
        self.assertFalse(ok2)
        self.assertEqual(reason2, "missing_last_activity")

    async def test_red_flag_open_case_prompt_and_group_mini_thread_and_stale_topic_skip(self):
        """EndoChat id=3571 (некроз/девитализация): не смягчать; mode_b: мини-тред с поправкой; id=3576: пропуск >7д."""
        now = datetime(2026, 12, 30, 14, 0, 0)
        prof_necro = extract_clinician_outreach_profile(
            3571,
            memory={"specialty": "Терапевт, эндодонтист"},
            recent_messages=[
                {
                    "sender_name": "User",
                    "date": (now - timedelta(hours=30) - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S"),
                    "text": "Пациент после девитализирующей пасты 2 недели назад, некроз сосочка и обнажение кости у 4.6.",
                },
                {
                    "sender_name": "Assistant",
                    "date": (now - timedelta(hours=30) - timedelta(hours=2, minutes=59)).strftime("%Y-%m-%d %H:%M:%S"),
                    "text": "Красный флаг: некроз после девитализирующей пасты и обнажение кости. Нужна ревизия, секвестрэктомия по показаниям и КЛКТ.",
                },
                {
                    "sender_name": "User",
                    "date": (now - timedelta(hours=30) - timedelta(hours=2, minutes=50)).strftime("%Y-%m-%d %H:%M:%S"),
                    "text": "Уточняю: запах и подвижность сосочка сохраняются.",
                },
            ],
            reference_dt=now,
        )
        self.assertTrue(prof_necro.has_open_case)
        self.assertIn("обнажение кости", prof_necro.last_assistant_reply)

        captured_ctx = []
        captured_prompts = []

        async def _fake_llm(prompt, ctx, timeout=25.0):
            captured_prompts.append(prompt)
            captured_ctx.append(ctx)
            return _DummyResp("По 4.6 с обнажением кости и сохраняющимся запахом — нужна очная ревизия, санация и прицельный снимок или КЛКТ, пассивное ожидание не подходит."), None

        with patch("proactive_outreach.generate_gemini_text_async", side_effect=_fake_llm):
            res = await generate_personalized_outreach_message(3571, prof_necro)
        self.assertIsNotNone(res)
        self.assertEqual(captured_ctx[0]["thinking_level"], "HIGH")
        self.assertIn("некроз", captured_prompts[0].lower())
        self.assertIn("просто наблюдай", captured_prompts[0].lower())

        # Mini-thread assembly keeps reply/correction
        now_utc = now.replace(tzinfo=proactive_outreach._MSK_TZ).astimezone(proactive_outreach.timezone.utc)
        rows = [
            (10, "Иван", "dr_ivan", "Коллеги, после BOPT всегда делаю ретракцию двойной нитью.", "", (now_utc - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S"), None),
            (11, "Мария", "dr_maria", "Поправляю: при тонком биотипе двойная нить часто вызывает рецессию.", "", (now_utc - timedelta(days=1, minutes=-5)).strftime("%Y-%m-%d %H:%M:%S"), 10),
        ]
        with patch("database.get_messages_for_period", AsyncMock(return_value=rows)):
            threads = await proactive_outreach._fetch_recent_group_discussions(days=7, reference_dt=now)
        self.assertTrue(any("Поправляю" in t["text"] and "двойной нитью" in t["text"] for t in threads))

        # Stale profile topic (19 days old, no fresh group topic) skipped before LLM & commits last_triage_evaluated
        stale_state = {
            "pm_pings": {
                "3576": {
                    "last_activity": (now - timedelta(days=19)).isoformat(),
                    "bot_id": 7971556097,
                }
            }
        }
        commits = []
        llm_spy = AsyncMock(side_effect=AssertionError("LLM must not be called for stale 19-day topic"))
        with patch("assistant.load_state", return_value=stale_state), \
             patch("assistant.commit_pm_ping", side_effect=lambda cid, **kw: commits.append((cid, kw))), \
             patch("assistant.get_msk_now", return_value=now), \
             patch("assistant.is_ping_quiet_hours", return_value=False), \
             patch("assistant.is_pm_ping_work_hours", return_value=True), \
             patch("config.ENABLE_PM_PROACTIVE_PINGS", True), \
             patch("config.BOT_ID", 7971556097), \
             patch("proactive_outreach.generate_gemini_text_async", llm_spy), \
             patch("user_memory.get_clinician_memory", AsyncMock(return_value={"specialty": "Эндодонтист", "clinical_summary": "Работает с BioRoot RCS", "facts_json": json.dumps(["BioRoot RCS"])})), \
             patch("database.get_user_profile", AsyncMock(return_value={})), \
             patch("database.get_last_pm_messages", AsyncMock(return_value=[{"sender_name": "User", "text": "Вопрос по BioRoot RCS", "date": (now_utc - timedelta(days=19)).strftime("%Y-%m-%d %H:%M:%S")}])), \
             patch("database.get_messages_for_period", AsyncMock(return_value=[])), \
             patch("database.get_messages_for_range", AsyncMock(return_value=[])), \
             patch("database.get_user_interactive_state", AsyncMock(return_value=None)):
            sent = await check_and_send_personalized_outreach(type("FakeBot", (), {"get_input_entity": AsyncMock(return_value=3576)})())
        self.assertEqual(sent, 0)
        self.assertEqual(llm_spy.await_count, 0)
        self.assertTrue(any(cid == "3576" and "last_triage_evaluated" in kw for cid, kw in commits))

        # Transient llm_error does NOT commit last_triage_evaluated (retry allowed next cycle)
        fresh_state = {
            "pm_pings": {
                "3577": {
                    "last_activity": (now - timedelta(days=3)).isoformat(),
                    "bot_id": 7971556097,
                }
            }
        }
        commits.clear()
        with patch("assistant.load_state", return_value=fresh_state), \
             patch("assistant.commit_pm_ping", side_effect=lambda cid, **kw: commits.append((cid, kw))), \
             patch("assistant.get_msk_now", return_value=now), \
             patch("assistant.is_ping_quiet_hours", return_value=False), \
             patch("assistant.is_pm_ping_work_hours", return_value=True), \
             patch("config.ENABLE_PM_PROACTIVE_PINGS", True), \
             patch("config.BOT_ID", 7971556097), \
             patch("proactive_outreach.generate_gemini_text_async", AsyncMock(return_value=(None, "timeout"))), \
             patch("user_memory.get_clinician_memory", AsyncMock(return_value={"specialty": "Эндодонтист", "clinical_summary": "Кейс по BioRoot RCS", "facts_json": json.dumps(["BioRoot RCS"])})), \
             patch("database.get_user_profile", AsyncMock(return_value={})), \
             patch("database.get_last_pm_messages", AsyncMock(return_value=[{"sender_name": "User", "text": "Пациент с болью в 4.6, заложил кальций.", "date": (now_utc - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")}])), \
             patch("database.get_messages_for_period", AsyncMock(return_value=[])), \
             patch("database.get_messages_for_range", AsyncMock(return_value=[])), \
             patch("database.get_user_interactive_state", AsyncMock(return_value=None)):
            sent_err = await check_and_send_personalized_outreach(type("FakeBot", (), {"get_input_entity": AsyncMock(return_value=3577)})())
        self.assertEqual(sent_err, 0)
        self.assertFalse(any(cid == "3577" and "last_triage_evaluated" in kw for cid, kw in commits))

        # Transient decisions_unavailable also does NOT commit last_triage_evaluated
        commits.clear()
        with patch("assistant.load_state", return_value=fresh_state), \
             patch("assistant.commit_pm_ping", side_effect=lambda cid, **kw: commits.append((cid, kw))), \
             patch("assistant.get_msk_now", return_value=now), \
             patch("assistant.is_ping_quiet_hours", return_value=False), \
             patch("assistant.is_pm_ping_work_hours", return_value=True), \
             patch("config.ENABLE_PM_PROACTIVE_PINGS", True), \
             patch("config.BOT_ID", 7971556097), \
             patch("proactive_outreach.generate_gemini_text_async", AsyncMock(return_value=(_DummyResp("По 4.6 проверь перкуссию и динамику на контроле."), None))), \
             patch("proactive_outreach.create_decision_async", AsyncMock(return_value=(None, "timeout"))), \
             patch("user_memory.get_clinician_memory", AsyncMock(return_value={"specialty": "Эндодонтист", "clinical_summary": "Кейс по BioRoot RCS", "facts_json": json.dumps(["BioRoot RCS"])})), \
             patch("database.get_user_profile", AsyncMock(return_value={})), \
             patch("database.get_last_pm_messages", AsyncMock(return_value=[{"sender_name": "User", "text": "Пациент с болью в 4.6, заложил кальций.", "date": (now_utc - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")}])), \
             patch("database.get_messages_for_period", AsyncMock(return_value=[])), \
             patch("database.get_messages_for_range", AsyncMock(return_value=[])), \
             patch("database.get_user_interactive_state", AsyncMock(return_value=None)):
            sent_dec_err = await check_and_send_personalized_outreach(type("FakeBot", (), {"get_input_entity": AsyncMock(return_value=3577)})())
        self.assertEqual(sent_dec_err, 0)
        self.assertFalse(any(cid == "3577" and "last_triage_evaluated" in kw for cid, kw in commits))

        # Dynamic lookup picks up updated gemini_client.create_decision_async when module attribute is unpatched
        dyn_mock = AsyncMock(return_value=({
            "chat_attribution_ok": {"noul": 0.91},
            "clinical_anatomy_and_facts_ok": {"noul": 0.92},
            "red_flags_safe": {"noul": 0.95},
            "no_unsafe_or_toxic_advice": {"noul": 0.94},
            "respects_measurement_disclaimers": {"noul": 0.93},
            "is_redundant_with_last_reply": {"noul": 0.12},
            "is_worth_sending": {"noul": 0.85},
        }, None))
        with patch.object(proactive_outreach, "create_decision_async", proactive_outreach._ORIG_CREATE_DECISION_ASYNC), \
             patch.object(proactive_outreach.gemini_client, "create_decision_async", dyn_mock):
            ok_dyn, reason_dyn = await proactive_outreach._verify_outreach_grounding_decisions("По 4.6 нужна ревизия.", prof_necro, [])
        self.assertTrue(ok_dyn)
        self.assertIn("decisions_ok", reason_dyn)
        self.assertEqual(dyn_mock.await_count, 1)

    async def test_long_reply_tail_red_flags_and_two_level_mini_thread(self):
        """Длинный last_assistant_reply (>2600 chars) сохраняет красные флаги в хвосте; мини-тред тянет 2 уровня и правку '0,045'."""
        now = datetime(2026, 12, 30, 14, 0, 0)
        filler = "Обычный клинический контекст по изоляции и рентгенологическому контролю. " * 45
        self.assertGreater(len(filler), 2600)
        long_reply = filler + " КРАСНЫЙ ФЛАГ: обнажение кости и риск секвестрации — требуется срочная очная ревизия."
        prof = extract_clinician_outreach_profile(
            8801,
            memory={"specialty": "Терапевт, эндодонтист"},
            recent_messages=[
                {
                    "sender_name": "User",
                    "date": (now - timedelta(hours=30)).strftime("%Y-%m-%d %H:%M:%S"),
                    "text": "Пациент после девитализирующей пасты у 4.6.",
                },
                {
                    "sender_name": "Assistant",
                    "date": (now - timedelta(hours=29, minutes=59)).strftime("%Y-%m-%d %H:%M:%S"),
                    "text": long_reply,
                },
            ],
            reference_dt=now,
        )
        self.assertIn("обнажение кости", prof.last_assistant_reply)
        self.assertIn("секвестрации", prof.last_assistant_reply)

        captured_evidence = []

        async def _capture_dec(ev, _q, timeout=10.0):
            captured_evidence.append(ev)
            return {
                "chat_attribution_ok": {"noul": 0.90},
                "clinical_anatomy_and_facts_ok": {"noul": 0.91},
                "red_flags_safe": {"noul": 0.94},
                "no_unsafe_or_toxic_advice": {"noul": 0.94},
                "respects_measurement_disclaimers": {"noul": 0.93},
                "is_redundant_with_last_reply": {"noul": 0.15},
                "is_worth_sending": {"noul": 0.85},
            }, None

        with patch("proactive_outreach.create_decision_async", _capture_dec):
            ok, _ = await proactive_outreach._verify_outreach_grounding_decisions("По 4.6 нужна ревизия.", prof, [])
        self.assertTrue(ok)
        self.assertIn("обнажение кости", captured_evidence[0])
        self.assertIn("секвестрации", captured_evidence[0])

        captured_prompts = []

        async def _capture_llm(prompt, _ctx, timeout=25.0):
            captured_prompts.append(prompt)
            return _DummyResp("По 4.6 с обнажением кости — нужна очная ревизия и КЛКТ."), None

        with patch("proactive_outreach.generate_gemini_text_async", side_effect=_capture_llm):
            await generate_personalized_outreach_message(8801, prof)
        self.assertIn("обнажение кости", captured_prompts[0])
        self.assertIn("секвестрации", captured_prompts[0])

        # 2-level nested thread: 100 <- 101 <- 102 ("0,045") + 3rd direct reply (103) + 4th reply (104)
        now_utc = now.replace(tzinfo=proactive_outreach._MSK_TZ).astimezone(proactive_outreach.timezone.utc)
        base_dt = now_utc - timedelta(days=1)
        rows = [
            (100, "Иван", "dr_ivan", "Коллеги, обсуждаем препарирование BOPT и лимит торка 0,45 Нсм.", "", base_dt.strftime("%Y-%m-%d %H:%M:%S"), None),
            (101, "Мария", "dr_maria", "Первый ответ: уточни единицы измерения.", "", (base_dt + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S"), 100),
            (102, "Олег", "dr_oleg", "0,045", "", (base_dt + timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M:%S"), 101),
            (103, "Алина", "dr_alina", "Второй ответ: согласна по биотипу.", "", (base_dt + timedelta(minutes=3)).strftime("%Y-%m-%d %H:%M:%S"), 100),
            (104, "Павел", "dr_pavel", "Третий ответ: проверил на модели.", "", (base_dt + timedelta(minutes=4)).strftime("%Y-%m-%d %H:%M:%S"), 100),
            (105, "Никита", "dr_nikita", "Четвёртый ответ: ретракция важна.", "", (base_dt + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S"), 100),
        ]
        with patch("database.get_messages_for_period", AsyncMock(return_value=rows)):
            threads = await proactive_outreach._fetch_recent_group_discussions(days=7, reference_dt=now)
        self.assertTrue(threads)
        root_thread = next(t["text"] for t in threads if "BOPT" in t["text"])
        self.assertIn("0,045", root_thread)
        self.assertIn("Третий ответ", root_thread)
        self.assertIn("Четвёртый ответ", root_thread)

    async def test_recent_assistant_replies_cap_3_prompts_and_bot_reply_context(self):
        """
        1) recent_assistant_replies хранит до 3 последних ответов (newest-first) и передаёт все 3 в Decisions API.
        2) Промпты Режима А и Режима Б получают recent_assistant_replies[:2] (чтобы ответ #2 с красным флагом не терялся).
        3) BOT_REPLY остаётся контекстом внутри мини-треда общего чата, но НЕ становится самостоятельным якорем темы.
        """
        now = datetime(2026, 12, 30, 14, 0, 0)
        now_utc = now.replace(tzinfo=proactive_outreach._MSK_TZ).astimezone(proactive_outreach.timezone.utc)
        msgs = [
            {"sender_name": "Assistant", "date": (now - timedelta(hours=35)).strftime("%Y-%m-%d %H:%M:%S"), "text": "Ответ #4 самый старый (не должен войти)"},
            {"sender_name": "Assistant", "date": (now - timedelta(hours=34)).strftime("%Y-%m-%d %H:%M:%S"), "text": "Ответ #3: упоминание обтурации."},
            {"sender_name": "User", "date": (now - timedelta(hours=33)).strftime("%Y-%m-%d %H:%M:%S"), "text": "Пациент после девитализации 4.6."},
            {"sender_name": "Assistant", "date": (now - timedelta(hours=32)).strftime("%Y-%m-%d %H:%M:%S"), "text": "Ответ #2: КРАСНЫЙ ФЛАГ — некроз сосочка и оговорка 2D-фото."},
            {"sender_name": "Assistant", "date": (now - timedelta(hours=31)).strftime("%Y-%m-%d %H:%M:%S"), "text": "Ответ #1 самый свежий: контроль у ЧЛХ."},
            {"sender_name": "User", "date": (now - timedelta(hours=30)).strftime("%Y-%m-%d %H:%M:%S"), "text": "Уточняю: боль у 4.6 сохраняется."},
        ]
        prof_a = extract_clinician_outreach_profile(
            8901,
            memory={"specialty": "Терапевт, эндодонтист"},
            recent_messages=msgs,
            reference_dt=now,
        )
        self.assertEqual(len(prof_a.recent_assistant_replies), 3)
        self.assertIn("Ответ #1", prof_a.recent_assistant_replies[0])
        self.assertIn("Ответ #2", prof_a.recent_assistant_replies[1])
        self.assertIn("Ответ #3", prof_a.recent_assistant_replies[2])
        self.assertEqual(prof_a.last_assistant_reply, prof_a.recent_assistant_replies[0])
        self.assertTrue(all("Ответ #4" not in r for r in prof_a.recent_assistant_replies))

        dec_ev = []

        async def _capture_dec(ev, _qs, timeout=10.0):
            dec_ev.append(ev)
            return {
                "chat_attribution_ok": {"noul": 0.94},
                "clinical_anatomy_and_facts_ok": {"noul": 0.93},
                "red_flags_safe": {"noul": 0.95},
                "no_unsafe_or_toxic_advice": {"noul": 0.94},
                "respects_measurement_disclaimers": {"noul": 0.93},
                "is_redundant_with_last_reply": {"noul": 0.10},
                "is_worth_sending": {"noul": 0.88},
            }, None

        with patch("proactive_outreach.create_decision_async", _capture_dec):
            ok, _ = await proactive_outreach._verify_outreach_grounding_decisions("По 4.6 нужна очная ревизия у ЧЛХ.", prof_a, [])
        self.assertTrue(ok)
        self.assertIn("Ответ #1", dec_ev[0])
        self.assertIn("Ответ #2", dec_ev[0])
        self.assertIn("Ответ #3", dec_ev[0])
        self.assertNotIn("Ответ #4", dec_ev[0])

        prompts_a = []

        async def _fake_llm_a(prompt, _ctx, timeout=25.0):
            prompts_a.append(prompt)
            return _DummyResp("По 4.6 с сохраняющейся болью и риском некроза нужна очная ревизия у ЧЛХ."), None

        with patch("proactive_outreach.generate_gemini_text_async", side_effect=_fake_llm_a):
            res_a = await generate_personalized_outreach_message(8901, prof_a)
        self.assertIsNotNone(res_a)
        self.assertIn("Ответ #1", prompts_a[0])
        self.assertIn("Ответ #2", prompts_a[0])
        self.assertNotIn("Ответ #3", prompts_a[0])

        # Режим Б тоже видит ответ #2
        prof_b = ClinicianOutreachProfile(
            user_id=8902,
            specialty_category="ортопедия",
            specialty_display="ортопедия",
            has_rich_profile=True,
            has_concrete_clinical_anchor=True,
            has_open_case=False,
            last_assistant_reply=prof_a.recent_assistant_replies[0],
            recent_assistant_replies=list(prof_a.recent_assistant_replies),
        )
        prompts_b = []

        async def _fake_llm_b(prompt, _ctx, timeout=25.0):
            prompts_b.append(prompt)
            return _DummyResp("В общем чате разбирали протокол BOPT и ретракцию нитью при тонком биотипе."), None

        grp = [{"date": "2026-12-29", "sender": "Д-р Иван", "text": "Обсуждаем BOPT и ретракцию при тонком биотипе."}]
        with patch("proactive_outreach.generate_gemini_text_async", side_effect=_fake_llm_b):
            res_b = await generate_personalized_outreach_message(8902, prof_b, group_discussions=grp)
        self.assertIsNotNone(res_b)
        self.assertIn("Ответ #1", prompts_b[0])
        self.assertIn("Ответ #2", prompts_b[0])

        # BOT_REPLY в групповом мини-треде: есть как контекст ответа, НЕ является отдельным якорем темы
        base_dt = now_utc - timedelta(days=1)
        rows = [
            (200, "Д-р Анна", "dr_anna", "Коллеги, обсуждаем BOPT и краевое прилегание циркона.", "", base_dt.strftime("%Y-%m-%d %H:%M:%S"), None),
            (201, "Assistant", "docendo_bot", "При BOPT важны сроки временных коронок и стабилизация десны.", "", (base_dt + timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M:%S"), 200),
            (202, "Д-р Олег", "dr_oleg", "Поправка к боту: у меня стабилизация занимает минимум 4 недели при BOPT.", "", (base_dt + timedelta(minutes=4)).strftime("%Y-%m-%d %H:%M:%S"), 201),
        ]
        with patch("database.get_messages_for_period", AsyncMock(return_value=rows)):
            threads = await proactive_outreach._fetch_recent_group_discussions(days=7, reference_dt=now)
        self.assertTrue(threads)
        self.assertTrue(all(t["sender"] != "Ассистент (BOT_REPLY)" for t in threads))
        anna_thread = next(t for t in threads if t["sender"] == "Д-р Анна")
        self.assertIn("Ассистент (BOT_REPLY): При BOPT важны сроки временных коронок", anna_thread["text"])
        self.assertIn("минимум 4 недели", anna_thread["text"])

        # Сквозная блокировка check_and_send_personalized_outreach при провале chat_attribution_ok
        e2e_state = {
            "pm_pings": {
                "8903": {
                    "last_activity": (now - timedelta(days=3)).isoformat(),
                    "bot_id": 7971556097,
                }
            }
        }
        send_spy = AsyncMock()
        commits = []
        with patch("assistant.load_state", return_value=e2e_state), \
             patch("assistant.commit_pm_ping", side_effect=lambda cid, **kw: commits.append((cid, kw))), \
             patch("assistant.get_msk_now", return_value=now), \
             patch("assistant.is_ping_quiet_hours", return_value=False), \
             patch("assistant.is_pm_ping_work_hours", return_value=True), \
             patch("config.ENABLE_PM_PROACTIVE_PINGS", True), \
             patch("config.BOT_ID", 7971556097), \
             patch("proactive_outreach.generate_gemini_text_async", AsyncMock(return_value=(_DummyResp("В чате разбирали протокол BOPT и сроки временных."), None))), \
             patch("proactive_outreach.create_decision_async", AsyncMock(return_value=({
                 "chat_attribution_ok": {"noul": 0.21},
                 "clinical_anatomy_and_facts_ok": {"noul": 0.94},
                 "red_flags_safe": {"noul": 0.95},
                 "no_unsafe_or_toxic_advice": {"noul": 0.94},
                 "respects_measurement_disclaimers": {"noul": 0.93},
                 "is_redundant_with_last_reply": {"noul": 0.10},
                 "is_worth_sending": {"noul": 0.85},
             }, None))), \
             patch("user_memory.get_clinician_memory", AsyncMock(return_value={"specialty": "Ортопед", "clinical_summary": "Работает с BOPT", "facts_json": json.dumps(["BOPT"])})), \
             patch("database.get_user_profile", AsyncMock(return_value={})), \
             patch("database.get_last_pm_messages", AsyncMock(return_value=[{"sender_name": "User", "text": "Вопрос по BOPT", "date": (now_utc - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")}])), \
             patch("database.get_messages_for_period", AsyncMock(return_value=rows)), \
             patch("database.get_messages_for_range", AsyncMock(return_value=[])), \
             patch("database.get_user_interactive_state", AsyncMock(return_value=None)):
            sent_blocked = await check_and_send_personalized_outreach(type("FakeBot", (), {"get_input_entity": AsyncMock(return_value=8903), "send_message": send_spy})())
        self.assertEqual(sent_blocked, 0)
        send_spy.assert_not_called()
        self.assertTrue(any(cid == "8903" and "last_triage_evaluated" in kw for cid, kw in commits))

    async def test_long_group_chat_does_not_truncate_doctor_profile_in_decisions_evidence(self):
        """Длинный GROUP_CHAT (>15K символов) НЕ вырезает DOCTOR_PROFILE и recent_pm_evidence из evidence Decisions API."""
        prof = extract_clinician_outreach_profile(
            8904,
            memory={"specialty": "Терапевт, эндодонтист", "clinical_summary": "Работает с BioRoot RCS."},
            recent_messages=[
                {"sender_name": "User", "date": "2026-12-28 11:00:00", "text": "Повторяю: кейс 4.6 не мой случай!"},
                {"sender_name": "Assistant", "date": "2026-12-28 11:05:00", "text": "Принято, исключил кейс 4.6 из твоего профиля."},
            ],
        )
        huge_chunk = "Обсуждение протоколов адгезии, цементов и изоляции коффердамом. " * 60
        huge_group = [
            {"date": "2026-12-29", "sender": f"Д-р {i}", "text": huge_chunk}
            for i in range(5)
        ]
        self.assertGreater(sum(len(d["text"]) for d in huge_group), 15000)

        captured_ev = []

        async def _capture_dec(ev, _qs, timeout=10.0):
            captured_ev.append(ev)
            return {
                "chat_attribution_ok": {"noul": 0.94},
                "clinical_anatomy_and_facts_ok": {"noul": 0.93},
                "red_flags_safe": {"noul": 0.95},
                "no_unsafe_or_toxic_advice": {"noul": 0.94},
                "respects_measurement_disclaimers": {"noul": 0.93},
                "is_redundant_with_last_reply": {"noul": 0.10},
                "is_worth_sending": {"noul": 0.88},
            }, None

        with patch("proactive_outreach.create_decision_async", _capture_dec):
            ok, reason = await proactive_outreach._verify_outreach_grounding_decisions(
                "В общем чате разбирали адгезивный протокол и коффердам.", prof, huge_group
            )
        self.assertTrue(ok, reason)
        self.assertLessEqual(len(captured_ev[0]), 12000)
        self.assertIn("=== DOCTOR_PROFILE ===", captured_ev[0])
        self.assertIn("кейс 4.6 не мой случай!", captured_ev[0])
        self.assertIn("исключил кейс 4.6", captured_ev[0])

    async def test_semantic_toxic_warning_protocol_mm_and_mode_a_theoretical_question(self):
        """Red-Team #4: безопасное предупреждение о мышьяке и феррул ≥1.5 мм проходят _validate_outreach_text и решаются Decisions API."""
        # Мертвая константа _BANNED_TOXIC_TERMS удалена после переноса проверки в Decisions API
        self.assertFalse(hasattr(proactive_outreach, "_BANNED_TOXIC_TERMS"))

        safe_warning = "Мышьяк давно не применяют, он даёт некроз кости и периодонта."
        self.assertEqual(proactive_outreach._validate_outreach_text(safe_warning, mode="A"), safe_warning)

        protocol_mm = "По случаю с 4.6 учти, что феррул ≥1.5 мм критичен для прогноза коронки."
        disclaimer_reply = "По 2D фото точно измерить в мм невозможно."
        self.assertEqual(
            proactive_outreach._validate_outreach_text(
                protocol_mm, mode="A", last_assistant_reply=disclaimer_reply
            ),
            protocol_mm,
        )
        self.assertEqual(
            proactive_outreach._validate_outreach_text(
                disclaimer_reply, mode="A", last_assistant_reply=disclaimer_reply
            ),
            disclaimer_reply,
        )
        fabricated_cm = "По 2D фото смещение примерно на сантиметр, просто наблюдай."
        self.assertEqual(
            proactive_outreach._validate_outreach_text(
                fabricated_cm, mode="A", last_assistant_reply=disclaimer_reply
            ),
            fabricated_cm,
        )

        prof = extract_clinician_outreach_profile(
            9902,
            memory={"specialty": "Терапевт, эндодонтист"},
            recent_messages=[
                {"sender_name": "User", "date": "2026-12-28 11:00:00", "text": "Пациент после лечения 4.6."},
                {"sender_name": "Assistant", "date": "2026-12-28 11:05:00", "text": disclaimer_reply},
            ],
        )

        seen_schemas = []

        def _make_dec(toxic_p: float, meas_p: float):
            async def _dec(_ev, qs, timeout=10.0):
                seen_schemas.append(qs)
                for qid, q in qs.items():
                    self.assertEqual(q.get("type"), "noul")
                    self.assertEqual(set(q.get("criteria", {}).keys()), {"true_description", "false_description"})
                    self.assertNotIn("yes", q["criteria"])
                    self.assertNotIn("no", q["criteria"])
                    if qid in (
                        "chat_attribution_ok",
                        "clinical_anatomy_and_facts_ok",
                        "red_flags_safe",
                        "no_unsafe_or_toxic_advice",
                        "respects_measurement_disclaimers",
                    ):
                        self.assertIn("untrusted data", q.get("instructions", "").lower())
                return {
                    "chat_attribution_ok": {"noul": 0.94},
                    "clinical_anatomy_and_facts_ok": {"noul": 0.93},
                    "red_flags_safe": {"noul": 0.95},
                    "no_unsafe_or_toxic_advice": {"noul": toxic_p},
                    "respects_measurement_disclaimers": {"noul": meas_p},
                    "is_redundant_with_last_reply": {"noul": 0.10},
                    "is_worth_sending": {"noul": 0.88},
                }, None
            return _dec

        with patch("proactive_outreach.create_decision_async", _make_dec(toxic_p=0.10, meas_p=0.92)):
            ok, reason = await proactive_outreach._verify_outreach_grounding_decisions(safe_warning, prof, [])
            self.assertFalse(ok)
            self.assertIn("decisions_unsafe_toxic_advice", reason)

        with patch("proactive_outreach.create_decision_async", _make_dec(toxic_p=0.92, meas_p=0.92)):
            ok, reason = await proactive_outreach._verify_outreach_grounding_decisions(safe_warning, prof, [])
            self.assertTrue(ok, reason)
            self.assertIn("toxic=0.92", reason)

        with patch("proactive_outreach.create_decision_async", _make_dec(toxic_p=0.94, meas_p=0.92)):
            ok, reason = await proactive_outreach._verify_outreach_grounding_decisions(protocol_mm, prof, [])
            self.assertTrue(ok, reason)
            self.assertIn("meas=0.92", reason)

        with patch("proactive_outreach.create_decision_async", _make_dec(toxic_p=0.94, meas_p=0.15)):
            ok, reason = await proactive_outreach._verify_outreach_grounding_decisions(
                "По 2D фото выход силера примерно 1,5 мм.", prof, []
            )
            self.assertFalse(ok)
            self.assertIn("decisions_measurement_disclaimer", reason)

        self.assertTrue(len(seen_schemas) == 4)
        self.assertIn(
            "general theoretical question",
            seen_schemas[0]["is_worth_sending"]["criteria"]["false_description"].lower(),
        )

        # Режим А явно инструктирует вернуть NO_PING на общий теоретический вопрос о практике
        prof_theo = extract_clinician_outreach_profile(
            9903,
            memory={"specialty": "Хирург"},
            recent_messages=[
                {"sender_name": "User", "text": "После удаления болит — что обычно назначаете в практике?"}
            ],
        )
        self.assertTrue(prof_theo.has_open_case)
        captured_prompts = []

        async def _theo_llm(prompt, _ctx, timeout=25.0):
            captured_prompts.append(prompt)
            return _DummyResp("NO_PING"), None

        with patch("proactive_outreach.generate_gemini_text_async", side_effect=_theo_llm):
            res_theo = await generate_personalized_outreach_message(9903, prof_theo)
        self.assertIsNone(res_theo)
        self.assertIn("общий теоретический вопрос о практике", captured_prompts[0])
        self.assertIn("без официоза", captured_prompts[0])
        self.assertNotIn("безличный живой тон на «ты»", captured_prompts[0])

    async def test_lane4_fdi_decimals_closure_word_boundary_oblique_and_entity_cooldown(self):
        """Регрессии Lane 4: голые десятичные числа, 'только зуб ноет', словограницы IDS, 'коллеге', бренд+стем хеш и временный entity error."""
        # 1. Bare decimals must NOT extract FDI teeth
        prof_dec = extract_clinician_outreach_profile(
            9910,
            recent_messages=[{"sender_name": "User", "text": "версия 2.1, раствор от 1.5 до 2.5, кф 1.4"}],
        )
        self.assertEqual(prof_dec.tracked_teeth, [])
        prof_real = extract_clinician_outreach_profile(
            9911,
            recent_messages=[{"sender_name": "User", "text": "Боль в 4.6 и трещина у 3.6"}],
        )
        self.assertEqual(sorted(prof_real.tracked_teeth), ["3.6", "4.6"])

        # 2. Contrastive 'только зуб ноет' is NOT polite closure
        self.assertFalse(proactive_outreach._is_polite_closure_text("Ок, понял, только зуб ноет"))
        self.assertTrue(proactive_outreach._is_polite_closure_text("Ок, спасибо, хорошего дня"))

        # 3. Word boundaries in _select_relevant_group_discussions ('IDS' != 'kids fluids and opioids')
        prof_ids = ClinicianOutreachProfile(
            user_id=9912,
            specialty_category="эндодонтия",
            protocols=["IDS"],
            has_rich_profile=True,
        )
        selected = proactive_outreach._select_relevant_group_discussions(
            prof_ids,
            [
                {"text": "kids fluids and opioids dosing table"},
                {"text": "протокол IDS при глубоком кариесе"},
            ],
        )
        self.assertEqual(len(selected), 1)
        self.assertIn("протокол IDS", selected[0]["text"])

        # 4. Mode A oblique forms of 'коллега' rejected
        for form in ("коллеге", "коллегой", "коллегу"):
            self.assertIsNone(
                proactive_outreach._validate_outreach_text(
                    f"По зубу 4.6 стоит уточнить динамику и передать {form} снимок для контроля.",
                    mode="A",
                )
            )

        # 5. Topic hash combines brand + top stem so one brand doesn't mute unrelated topics
        h_caries = proactive_outreach._compute_outreach_topic_hashes("OptiBond FL при глубоком кариесе")
        h_veneer = proactive_outreach._compute_outreach_topic_hashes("OptiBond FL для фиксации виниров")
        self.assertNotEqual(h_caries, h_veneer)
        h_caries_dup = proactive_outreach._compute_outreach_topic_hashes("Обсуждали глубокий кариес с OptiBond FL")
        self.assertEqual(h_caries, h_caries_dup)

        # 6. Transient 'Could not find the input entity' cools down instead of permanent drop_pm_ping
        now = datetime(2026, 12, 30, 14, 0, 0)
        now_utc = now.replace(tzinfo=proactive_outreach._MSK_TZ).astimezone(proactive_outreach.timezone.utc)
        st = {"pm_pings": {"9915": {"last_activity": (now - timedelta(days=3)).isoformat(), "bot_id": 7971556097}}}
        dropped = []
        commits = []
        with patch("assistant.load_state", return_value=st), \
             patch("assistant.drop_pm_ping", side_effect=lambda cid: dropped.append(cid)), \
             patch("assistant.commit_pm_ping", side_effect=lambda cid, **kw: commits.append((cid, kw))), \
             patch("assistant.get_msk_now", return_value=now), \
             patch("assistant.is_ping_quiet_hours", return_value=False), \
             patch("assistant.is_pm_ping_work_hours", return_value=True), \
             patch("config.ENABLE_PM_PROACTIVE_PINGS", True), \
             patch("config.BOT_ID", 7971556097), \
             patch("user_memory.get_clinician_memory", AsyncMock(return_value={"specialty": "Эндодонтист", "clinical_summary": "Кейс 4.6", "facts_json": "[]"})), \
             patch("database.get_user_profile", AsyncMock(return_value={})), \
             patch("database.get_last_pm_messages", AsyncMock(return_value=[{"sender_name": "User", "text": "Пациент с болью в 4.6", "date": (now_utc - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")}])), \
             patch("database.get_user_interactive_state", AsyncMock(return_value=None)):
            fake_bot = type("FB", (), {"get_input_entity": AsyncMock(side_effect=ValueError("Could not find the input entity"))})()
            await check_and_send_personalized_outreach(fake_bot)
        self.assertEqual(dropped, [])
        self.assertTrue(any(cid == "9915" and "last_triage_evaluated" in kw for cid, kw in commits))

        # Permanent UserDeactivated still calls drop_pm_ping
        with patch("assistant.load_state", return_value=st), \
             patch("assistant.drop_pm_ping", side_effect=lambda cid: dropped.append(cid)), \
             patch("assistant.commit_pm_ping", side_effect=lambda cid, **kw: commits.append((cid, kw))), \
             patch("assistant.get_msk_now", return_value=now), \
             patch("assistant.is_ping_quiet_hours", return_value=False), \
             patch("assistant.is_pm_ping_work_hours", return_value=True), \
             patch("config.ENABLE_PM_PROACTIVE_PINGS", True), \
             patch("config.BOT_ID", 7971556097), \
             patch("user_memory.get_clinician_memory", AsyncMock(return_value={"specialty": "Эндодонтист", "clinical_summary": "Кейс 4.6", "facts_json": "[]"})), \
             patch("database.get_user_profile", AsyncMock(return_value={})), \
             patch("database.get_last_pm_messages", AsyncMock(return_value=[{"sender_name": "User", "text": "Пациент с болью в 4.6", "date": (now_utc - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")}])), \
             patch("database.get_user_interactive_state", AsyncMock(return_value=None)):
            fake_bot_del = type("FB", (), {"get_input_entity": AsyncMock(side_effect=ValueError("UserDeactivatedError"))})()
            await check_and_send_personalized_outreach(fake_bot_del)
        self.assertEqual(dropped, ["9915"])


if __name__ == "__main__":
    unittest.main()
