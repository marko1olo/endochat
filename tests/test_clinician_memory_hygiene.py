"""
Strict Automated Test Suite: Clinician Memory Hygiene & DB Invariants.
Red Team verification across StomChat and EndoChat:
1. Portrait Sanitization: Clean profile portraits (zero hanging colons/suffixes, zero stuttering, zero placeholder artifacts).
2. Fact Hygiene & Medical Safety: Strict filtration of chat-bot meta facts, off-topic chatter, negative meta sentences;
   100% preservation of clinical endodontic/surgical/restorative facts (BioRoot, ProRoot, root canals, FDI notation).
3. Specialty Integrity & Hierarchy: Rejection of generic/invalid specialties, resolution hierarchy protection.
4. Summary Deduplication: Zero hanging empty headers, full exclusion of empty or negative-only sections.
5. Bot Account Detection: Exclusion of automated accounts from physician memories.
6. Live DB Invariant Auditing: Zero residual anomalies in live sqlite database (stomat_bot.db / endo_bot.db).

Execution: python tests/test_clinician_memory_hygiene.py
"""

import os
import sys
import re
import json
import sqlite3
import unittest
from pathlib import Path

for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import user_memory
import database


class TestClinicianPortraitHygiene(unittest.TestCase):
    """Тестирование очистки и дедупликации профильных портретов (profile_portrait)."""

    def test_hanging_colon_and_suffix_elimination(self):
        """Проверяет устранение висячих двоеточий и заголовков 'Специализация:' на концах и в начале."""
        cases = [
            ("Стоматолог-терапевт. Специализация:", "Стоматолог-терапевт"),
            ("Врач-эндодонтист. Специализация: ", "Врач-эндодонтист"),
            ("Стоматолог-ортопед. Клинический профиль:", "Стоматолог-ортопед"),
            ("Хирург-имплантолог.   Специализация:   ", "Хирург-имплантолог"),
            ("Специализация: Детский стоматолог", "Детский стоматолог"),
            ("**Специализация:** Стоматолог-терапевт", "Стоматолог-терапевт"),
            ("### Клинический профиль:\nОртодонт", "Ортодонт"),
            ("Терапевт. Специализация: *", "Терапевт"),
            ("Терапевт. Специализация: **", "Терапевт"),
            ("Терапевт. Специализация: ***", "Терапевт"),
            ("Терапевт. Специализация: -", "Терапевт"),
            ("Терапевт. Специализация: —", "Терапевт"),
            ("Терапевт. Специализация: .", "Терапевт"),
            ("Терапевт. Специализация: :", "Терапевт"),
            ("Специализация: Терапевт. Специализация:", "Терапевт"),
        ]
        for raw, expected in cases:
            cleaned = user_memory.clean_profile_portrait(raw)
            self.assertEqual(cleaned, expected, f"Failed on raw: {raw!r}")

    def test_stuttering_elimination(self):
        """Проверяет устранение заиканий вида {X}. Специализация: {X} и generic-overwrites."""
        cases = [
            # Точный дубль
            (
                "Стоматолог-ортопед. Специализация: Стоматолог-ортопед",
                "Стоматолог-ортопед"
            ),
            # Дубль с префиксом
            (
                "Стоматология: ортопедия и терапевтическая стоматология. Специализация: Стоматология: ортопедия и терапевтическая стоматология",
                "Стоматология: ортопедия и терапевтическая стоматология"
            ),
            # Заикание с ведущим заголовком
            (
                "Специализация: Терапевт. Специализация: Терапевт",
                "Терапевт"
            ),
            # Generic слева, конкретная специальность справа
            (
                "Стоматолог. Специализация: Стоматолог-хирург",
                "Стоматолог-хирург"
            ),
            # Конкретная специальность слева, generic справа
            (
                "Стоматолог-эндодонтист. Специализация: Стоматолог",
                "Стоматолог-эндодонтист"
            ),
            # Две разные узкие специализации объединяются через точку
            (
                "Стоматолог-терапевт. Специализация: Стоматолог-ортопед",
                "Стоматолог-терапевт. Стоматолог-ортопед"
            ),
        ]
        for raw, expected in cases:
            cleaned = user_memory.clean_profile_portrait(raw)
            self.assertEqual(cleaned, expected, f"Stutter elimination failed on: {raw!r}")

    def test_pure_header_and_placeholder_fallback(self):
        """Если портрет содержит только заголовок или плейсхолдер, он восстанавливается или обнуляется."""
        cleaned = user_memory.clean_profile_portrait(
            "Специализация:",
            specialty="Стоматолог-ортопед",
            summary="Клинический протокол: фиксация коронок на Variolink Esthetic."
        )
        self.assertEqual(cleaned, "Стоматолог-ортопед")

        # Если specialty generic, берет первую строку из summary
        cleaned_gen = user_memory.clean_profile_portrait(
            "Специализация:",
            specialty="Стоматолог",
            summary="Работает под микроскопом с увеличением 16x."
        )
        self.assertEqual(cleaned_gen, "Работает под микроскопом с увеличением 16x.")

        # Плейсхолдеры обнуляются
        for placeholder in (
            "Специализация: не определена",
            "Специализация: неизвестно",
            "Специализация: нет данных",
            "Специализация: не указана",
            "Недостаточно сообщений в общей группе для анализа клинического профиля.",
            "Клинический профиль доктора формируется."
        ):
            self.assertEqual(user_memory.clean_profile_portrait(placeholder), "")


class TestClinicianFactHygiene(unittest.TestCase):
    """Тестирование очистки фактов (clean_clinician_facts) и защиты клинических терминов."""

    def test_bot_and_chat_meta_facts_filtered(self):
        """Все факты об общении с ботом, чат-ботах и флуде в чате должны блокироваться."""
        meta_facts = [
            "Считает чат-бота полезным справочником и интересуется, обучен ли он на сообщениях чата.",
            "В чате обнаружил, что собеседник оказался ботом.",
            "Связал быстрые и многочисленные ответы собеседника с тем, что это бот.",
            "Считает, что бот «научен ответить всем и все», то есть воспринимает его как шаблонно отвечающего собеседника.",
            "В шутливой форме обсуждает чат-ботов и допускает, что собеседник может быть ботом; держит наготове фразу.",
            "Участвует в неформальной беседе стоматологического чата.",
            "Участвует в стоматологическом клиническом чате под ником @arsanbekov.",
            "Участвует в стоматологических диагностических обсуждениях.",
            "Данила Гончаренко активно участвует в жизни сообщества, проявляет дружелюбие и чувство юмора в общении с коллегами",
            "Общается в непринужденной манере, участвует в шутливых диалогах с коллегами по чату",
            "Удивился, что ранее благодарил бота: «Я его еще благодарил».",
            "Обсуждает вариабельность необходимости использования протокола или бота: 'иногда надо, иногда нет'.",
            "В чате обсуждается выбор бинокулярной лупы (бюджет до 1 100 000 тг).",
            "В группе звучит вопрос о диагностике ('Что это может быть?') и суждение о необходимости удаления зуба.",
            "Ищет чаты и коллег для обмена опытом по стоматологической ортопедии",
            "Обращается к сообществу за советом при возникновении осложнений (перфорации, уступы, боли после эндо).",
            "Указывает, что в клиническом опросе проголосовал за правильный ответ, но сам в практике так не делает.",
            "Обещал уточнить правильный ответ у преподавателя и отписаться в чат",
            "Интересуется ирригацией в стоматологии и ранее отправлял в чат материал/ссылку по ирригации.",
            "В общении с коллегами вежлива, благодарит за ответы.",
            "Благодарит коллег за предоставленную информацию.",
            "Женский род по формулировке «Премного благодарна».",
            "Имеет стоматологический диплом (в контексте стоматологического чата).",
        ]
        cleaned = user_memory.clean_clinician_facts(meta_facts)
        self.assertEqual(cleaned, [], f"Expected 0 meta facts, got: {cleaned}")

    def test_offtopic_and_negative_meta_filtered(self):
        """Бытовой оффтоп, спам, вакансии и отрицательные псевдо-факты должны блокироваться."""
        junk_facts = [
            "Упоминает тему утреннего плова: «Утренний плов тема».",
            "Считает, что «утренний плов везде хорош».",
            "Поздравляет коллег с днём рождения и желает отличных пациентов.",
            "Валерия Александровна в данной беседе не обсуждает конкретные клинические случаи, протоколы лечения или стоматологические материалы",
            "Запрашивает мнение коллег по клиническому случаю; данных о микроскопе, стаже, городе, конкретных брендах и протоколах в беседе нет.",
            "В беседе отсутствуют клинические взгляды, протоколы, бренды, материалы и оборудование.",
            "Клинический профиль по данной беседе не обновляется из-за отсутствия релевантных данных.",
            "Личных данных о городе, стаже, микроскопе или другом оборудовании в сообщениях не приводил.",
            "Не упоминает используемый силер.",
            "Информация о стаже отсутствует.",
            "В чате повторяется нетематическое сообщение о поиске помощи по дому за 5400 ₽.",
            "Из СПБ, рассматривает работу в вахтовом режиме в отдалённых регионах с окладом около 200 тыс.",
            "Публикует/предлагает вакансию врача-универсала в стоматологию URBANSTOM.",
            "Контакт для связи по вакансии: 89661776666.",
            "В чате также обсуждал немедицинскую тему мошенничества с кредитами через Госуслуги и СМС-паролями.",
            "Ок",
            "Спасибо",
        ]
        cleaned = user_memory.clean_clinician_facts(junk_facts)
        self.assertEqual(cleaned, [], f"Expected 0 junk facts, got: {cleaned}")

    def test_clinical_facts_preserved(self):
        """Клинические факты с терминологией (BioRoot, ProRoot, root canal, FDI) обязаны сохраняться."""
        clinical_facts = [
            "Использует биокерамический силер BioRoot RCS при обтурации методом одиночного конуса.",
            "Применяет ProRoot MTA для закрытия апикальной перфорации корня.",
            "Проводит распломбировку корневых каналов с ультразвуковой активацией гипохлорита 3%.",
            "Участвует в удалении зубов мудрости (8-х зубов).",
            "Участвует в выборе дентального микроскопа для клиники, рассматривает бренды CJ, Zumax, Алтион.",
            "Участвует в междисциплинарных обсуждениях с коллегами и главным врачом клиники по вопросам выбора между эндодонтическим лечением, резекцией (апико) и удалением зубов.",
            "Сталкивается с крайне плохой гигиеной у пациента (остатки еды, кириешки, семечки); проводила беседы и чистила зубы, затем отправила домой без лечения.",
            "Ориентируется на апекслокатор как на рутинный инструмент; критикует ситуацию, когда 10 лет назад на собеседовании не все врачи с ним работали.",
            "Ведёт детей: пациент 2012 года рождения, зуб 4.6, ранее зуб был открыт из-за отека; доктор полечила в одно посещение и поставила пломбу.",
            "Занимается прямыми композитными реставрациями (включая работу с тремами и фронтальной группой зубов).",
            "Использует роторную группу и интересуется правильным протоколом очистки наконечников после работы с ойл-системами.",
            "Сталкивается с трудностями в подборе цвета при реставрации сильно разрушенных депульпированных зубов фронтальной группы (2.1)",
            "Зуб оставлен живым; термореакции отсутствуют/не отмечены.",
            "Боль неизвестной этиологии в 36 зубе",
            "В клинике отсутствует эндоактиватор",
            "В клинике пока отсутствует эндоактиватор",
            "В работе отсутствуют специализированные инструменты: GentleBrush и XP Finisher.",
        ]
        cleaned = user_memory.clean_clinician_facts(clinical_facts)
        self.assertEqual(len(cleaned), len(clinical_facts), f"Some clinical facts were wrongly dropped: {len(cleaned)} vs {len(clinical_facts)}")
        for fact in clinical_facts:
            self.assertIn(fact, cleaned)


class TestSummaryDeduplication(unittest.TestCase):
    """Тестирование дедупликации и ликвидации висячих заголовков в досье."""

    def test_hanging_empty_sections_omitted(self):
        """Секции без контента или только с отрицательными фактами опускаются целиком."""
        raw_summary = """
Специализация:
Стоматолог-терапевт.

Арсенал и оснащение:
Информация отсутствует. Данных нет.

Клинические протоколы:
• Проводит механическую обработку каналов.
• Проводит механическую обработку каналов.
• Использует коффердам.

Кейсы:
Не упоминал кейсы.
"""
        cleaned = user_memory.deduplicate_clinical_summary(raw_summary)
        self.assertNotIn("Арсенал", cleaned)
        self.assertNotIn("Кейсы", cleaned)
        self.assertIn("Специализация:", cleaned)
        self.assertIn("Стоматолог-терапевт.", cleaned)
        self.assertIn("Клинические протоколы:", cleaned)
        self.assertEqual(cleaned.count("Проводит механическую обработку"), 1)


class TestSpecialtyValidationAndResolution(unittest.TestCase):
    """Тестирование валидации специализаций и защиты узкого профиля."""

    def test_invalid_specialty_candidates_rejected(self):
        """Generic и системные строки не признаются кандидатами на специализацию."""
        invalid_candidates = [
            "",
            "неизвестно",
            "нет данных",
            "не определена",
            "admin",
            "root access",
            "собеседник",
            "пациент",
            "информация отсутствует",
        ]
        for cand in invalid_candidates:
            self.assertFalse(
                user_memory.is_valid_specialty_candidate(cand),
                f"Candidate {cand!r} should be rejected"
            )

    def test_narrow_specialty_protection(self):
        """Подтвержденная узкая специализация не затирается generic-названием."""
        res1 = user_memory.resolve_clinician_specialty("Стоматолог-ортопед", "Стоматолог")
        self.assertEqual(res1, "Стоматолог-ортопед")

        res2 = user_memory.resolve_clinician_specialty("Стоматолог-эндодонтист", "Стоматолог-терапевт", is_group_daemon=True)
        self.assertEqual(res2, "Стоматолог-эндодонтист")

        res3 = user_memory.resolve_clinician_specialty("Терапевт", "Стоматолог-терапевт, эндодонтист")
        self.assertEqual(res3, "Стоматолог-терапевт, эндодонтист")

    def test_bot_account_detection(self):
        """Боты и служебные аккаунты должны безошибочно определяться."""
        self.assertTrue(user_memory.is_bot_account(7971556097))
        self.assertTrue(user_memory.is_bot_account(8775535374))
        self.assertTrue(user_memory.is_bot_account(12345, username="iris_cm_bot"))
        self.assertTrue(user_memory.is_bot_account(12345, username="endohelp_bot"))
        self.assertTrue(user_memory.is_bot_account(12345, first_name="helper_bot"))
        # Живой доктор Владислав Чеботаев НЕ бот
        self.assertFalse(user_memory.is_bot_account(1001513244, username="vladislav_chebotaev", first_name="Владислав Чеботаев"))


class TestLiveDatabaseHygiene(unittest.TestCase):
    """Инспекция активной SQLite БД проекта на отсутствие аномалий и соблюдение инвариантов."""

    @classmethod
    def setUpClass(cls):
        cls.db_path = None
        try:
            import config
            if hasattr(config, "DB_PATH") and config.DB_PATH:
                p = Path(config.DB_PATH)
                if not p.is_absolute():
                    p = _REPO_ROOT / p
                if p.exists():
                    cls.db_path = p
        except Exception:
            pass
        if not cls.db_path or not cls.db_path.exists():
            try:
                import backup_db
                p = backup_db.get_default_db_path()
                if p.exists():
                    cls.db_path = p
            except Exception:
                pass
        if not cls.db_path or not cls.db_path.exists():
            for candidate in ("stomat_bot.db", "endo_bot.db"):
                p = _REPO_ROOT / candidate
                if p.exists():
                    try:
                        c = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
                        tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
                        c.close()
                        if "user_memories" in tables:
                            cls.db_path = p
                            break
                    except Exception:
                        continue

    def test_live_db_profile_portraits_hygiene(self):
        """В таблице user_profiles не должно быть висячих префиксов/суффиксов, заиканий и плейсхолдеров."""
        if not self.db_path:
            self.skipTest("Live database not found in repo root")

        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        cur = conn.cursor()
        cur.execute("SELECT user_id, profile_portrait FROM user_profiles WHERE profile_portrait IS NOT NULL AND profile_portrait != ''")
        rows = cur.fetchall()
        conn.close()

        defects = []
        for uid, port in rows:
            port_lower = port.lower()
            if any(h in port_lower for h in (". специализация:", "специализация:", "клинический профиль:", "недостаточно сообщений")):
                defects.append((uid, port))

        self.assertEqual(
            defects, [],
            f"Found {len(defects)} defective profile_portraits in {self.db_path.name}: {defects}"
        )

    def test_live_db_memories_specialty_hygiene(self):
        """В таблице user_memories не должно быть невалидных специальностей ('неизвестно', 'нет данных')."""
        if not self.db_path:
            self.skipTest("Live database not found in repo root")

        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        cur = conn.cursor()
        cur.execute("SELECT user_id, specialty FROM user_memories WHERE specialty IS NOT NULL AND specialty != ''")
        rows = cur.fetchall()
        conn.close()

        invalid_spec = {"неизвестно", "нет данных", "не определена", "не указана"}
        defects = [(uid, spec) for uid, spec in rows if spec.lower().strip() in invalid_spec]

        self.assertEqual(
            defects, [],
            f"Found {len(defects)} invalid specialties in {self.db_path.name}: {defects}"
        )

    def test_live_db_facts_chat_bot_hygiene(self):
        """В таблице user_memories.facts_json не должно быть мета-фактов про чат-ботов."""
        if not self.db_path:
            self.skipTest("Live database not found in repo root")

        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        cur = conn.cursor()
        cur.execute("SELECT user_id, facts_json FROM user_memories WHERE facts_json IS NOT NULL AND facts_json != ''")
        rows = cur.fetchall()
        conn.close()

        bot_fact_defects = []
        for uid, raw_facts in rows:
            try:
                facts = json.loads(raw_facts)
            except Exception:
                continue
            for f in facts:
                f_lower = f.lower()
                if any(bad in f_lower for bad in ("чат-бот", "чатбот", "оказался ботом", "собеседник оказался ботом")):
                    bot_fact_defects.append((uid, f))

        self.assertEqual(
            bot_fact_defects, [],
            f"Found {len(bot_fact_defects)} bot meta facts in {self.db_path.name}: {bot_fact_defects}"
        )

    def test_live_db_no_bots_in_memories(self):
        """В таблице user_memories не должно быть ботов и служебных аккаунтов."""
        if not self.db_path:
            self.skipTest("Live database not found in repo root")

        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        cur = conn.cursor()
        cur.execute("SELECT user_id, username, first_name FROM user_memories")
        rows = cur.fetchall()
        conn.close()

        bot_users = [(uid, uname, fname) for uid, uname, fname in rows if user_memory.is_bot_account(uid, uname, fname)]
        self.assertEqual(
            bot_users, [],
            f"Found {len(bot_users)} bot accounts in user_memories in {self.db_path.name}: {bot_users}"
        )

    def test_live_db_sqlite_integrity(self):
        """Проверка PRAGMA integrity_check на живой БД."""
        if not self.db_path:
            self.skipTest("Live database not found in repo root")

        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        cur = conn.cursor()
        cur.execute("PRAGMA integrity_check")
        res = cur.fetchone()[0]
        conn.close()
        self.assertEqual(res, "ok", f"PRAGMA integrity_check failed on {self.db_path.name}: {res}")

    def test_has_clinical_profile_signal_filters_banter_and_social_channels(self):
        """Бытовой треп и упоминания телеграм-каналов не должны проходить гейт клинической памяти."""
        self.assertFalse(user_memory.has_clinical_profile_signal("в титан 30 минут за 150 для юбиляров)))"))
        self.assertFalse(user_memory.has_clinical_profile_signal("зайти ко мне на телеграм канал"))
        self.assertFalse(user_memory.has_clinical_profile_signal("посоветуйте vpn uboost для ютуба"))
        self.assertTrue(user_memory.has_clinical_profile_signal("Обходим отлом инструмента в зубе 36 с CeraSeal"))
        self.assertTrue(user_memory.has_clinical_profile_signal("Работаю под микроскопом Leica M320"))

    def test_deduplicate_clinical_summary_filters_offtopic_and_meta(self):
        """Оффтоп-предложения про VPN и чат-ботов вырезаются из group_summary детерминированно."""
        raw = (
            "Участник активно обсуждает обход блокировок и использование VPN uBoost в чате. "
            "Сомнения в природе чат-бота. "
            "Применяет биокерамический силер CeraSeal при обтурации 36 зуба."
        )
        cleaned = user_memory.deduplicate_clinical_summary(raw)
        self.assertNotIn("VPN", cleaned)
        self.assertNotIn("uBoost", cleaned)
        self.assertNotIn("чат-бота", cleaned)
        self.assertIn("CeraSeal", cleaned)

    def test_daemon_skips_llm_on_pure_banter_and_advances_cursor(self):
        """Демон групповой памяти не тратит LLM на флуд, двигает курсор и сохраняет старое резюме."""
        import asyncio
        import tempfile
        from unittest.mock import AsyncMock, patch
        import config
        import database

        async def _run():
            with tempfile.TemporaryDirectory() as tmpdir:
                old_db = config.DB_PATH
                try:
                    config.DB_PATH = str(Path(tmpdir) / "test_daemon_gate.db")
                    await database.init_db()
                    await database.save_user_memory(
                        user_id=99001,
                        username="banter_doc",
                        first_name="Dr Banter",
                        group_summary="Специалист по эндодонтии, работает с CeraSeal.",
                        group_message_count=5,
                        last_group_analyzed_id=100,
                    )
                    for mid, txt in [
                        (101, "в титан 30 минут за 150 для юбиляров)))"),
                        (102, "зайти ко мне на телеграм канал посмотрите видео"),
                        (103, "слушай там скоро бизнес молодость 3.0 расцветет"),
                    ]:
                        await database.save_message(
                            msg_id=mid,
                            sender_id=99001,
                            sender_name="Dr Banter",
                            sender_username="banter_doc",
                            text=txt,
                            date="2026-11-24 12:00:00",
                        )

                    llm_mock = AsyncMock(side_effect=AssertionError("LLM must not be called on non-clinical banter!"))
                    with patch.object(user_memory, "generate_gemini_text_async", llm_mock):
                        await user_memory.process_group_memory_daemon_batch(min_new_messages=3, limit=5)
                    self.assertEqual(llm_mock.await_count, 0)
                    mem = await database.get_user_memory(99001)
                    self.assertEqual(mem["last_group_analyzed_id"], 103)
                    self.assertIn("CeraSeal", mem["group_summary"])
                finally:
                    config.DB_PATH = old_db

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main(verbosity=2)
