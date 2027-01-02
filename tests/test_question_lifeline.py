# -*- coding: utf-8 -*-
"""
Юнит-тесты для модуля question_lifeline.py («Unanswered Question Lifeline»).
Проверяет эвристику кандидатов, таймеры, отмену при ответах врачей и лимиты.
"""

import os
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import asyncio
import datetime
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(HERE)
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import config
from question_lifeline import (
    is_clinical_question_candidate,
    QuestionLifelineManager
)


class TestQuestionLifeline(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        from unittest.mock import AsyncMock, patch
        self._tmpdir = tempfile.TemporaryDirectory(prefix="endochat_lifeline_")
        self._orig_db_path = config.DB_PATH
        config.DB_PATH = os.path.join(self._tmpdir.name, "test_lifeline.db")
        self._val_patch = patch("assistant.check_response_quality", AsyncMock(return_value=(True, "ok")))
        self._http_patch = patch("gemini_client._httpx.Client", side_effect=AssertionError("Live HTTP forbidden"))
        self._val_patch.start()
        self._http_patch.start()

    def tearDown(self):
        self._val_patch.stop()
        self._http_patch.stop()
        config.DB_PATH = self._orig_db_path
        self._tmpdir.cleanup()

    def test_candidate_detection(self):
        # 1. Четкий клинический вопрос с вопросительным знаком
        q1 = "Коллеги, подскажите: при распломбировке МВ2 канала уперся в ступеньку на 14 мм. Чем лучше обойти?"
        self.assertTrue(is_clinical_question_candidate(q1))

        # 2. Клинический вопрос с фото/снимком без вопросительного знака
        q2 = "Поделитесь опытом по снимку зуба 4.6"
        self.assertTrue(is_clinical_question_candidate(q2, has_media=True))

        # 3. Бытовой флуд / приветствие
        self.assertFalse(is_clinical_question_candidate("Всем доброе утро и хорошей смены!"))

        # 4. Команда боту
        self.assertFalse(is_clinical_question_candidate("/calc 3.6 4.6"))

        # 5. Прямое обращение к боту (это задача ассистента, а не лайфлайна)
        self.assertFalse(is_clinical_question_candidate("@endohelp_bot подскажи дозировку артикаина"))
        self.assertFalse(is_clinical_question_candidate("Бот, рассчитай анестезию для ребенка 20 кг"))

        # 6. Сообщение от другого бота
        self.assertFalse(is_clinical_question_candidate(q1, sender_is_bot=True))

        # 7. Не-клиническое медиа по структурированному VLM JSON modality / отсутствию терминов
        self.assertFalse(is_clinical_question_candidate(
            "Коллеги, подскажите что делать?",
            has_media=True,
            media_description='[МЕТАДАННЫЕ]\n{"modality": "NON_DENTAL"}'
        ))
        self.assertFalse(is_clinical_question_candidate(
            "Что думаете по этому поводу?",
            has_media=True,
            media_description="Скриншот экрана смартфона с перепиской"
        ))

        # 7b. Анти-регулярки: клинические описания с отрицаниями и CAD/CAM скриншоты НЕ отклоняются
        self.assertTrue(is_clinical_question_candidate(
            "Коллеги, подскажите тактику?",
            has_media=True,
            media_description="Зуб 46 отсутствует, на месте 45 имплантат."
        ))
        self.assertTrue(is_clinical_question_candidate(
            "Коллеги, что делать с каналом?",
            has_media=True,
            media_description="Дентикль отсутствует, у апекса зуба 46 очаг разрежения 3 мм."
        ))
        self.assertTrue(is_clinical_question_candidate(
            "Коллеги, оцените дизайн коронки?",
            has_media=True,
            media_description="Скриншот интерфейса Exocad с моделью 11-21."
        ))

        # 8. Слепое медиа без клинических терминов и без описания
        self.assertFalse(is_clinical_question_candidate(
            "Что скажете?",
            has_media=True,
            media_description=None
        ))

    async def test_lifeline_cancellation_on_reply(self):
        """Проверяет, что таймер отменяется, если коллега ответил на вопрос."""
        triggered = []

        async def fake_send(chat_id, reply_to_msg_id, text):
            triggered.append((chat_id, reply_to_msg_id, text))
            return True

        mgr = QuestionLifelineManager(
            delay_seconds=2,  # 2 секунды для быстрого теста
            send_message_callback=fake_send
        )

        # Доктор 101 задает вопрос в чате 777
        pq = mgr.track_question(
            msg_id=5001,
            chat_id=777,
            sender_id=101,
            sender_name="Дмитрий",
            text="Коллеги, чем закрываете перфорации в области фуркации моляров?"
        )
        self.assertIsNotNone(pq)
        self.assertIn(5001, mgr.pending_questions)

        # Через 0.5 сек Доктор 102 отвечает в чат на этот вопрос
        await asyncio.sleep(0.5)
        mgr.on_human_message(chat_id=777, sender_id=102, reply_to_msg_id=5001)

        # Ждем завершения времени таймера (2 сек)
        await asyncio.sleep(2.0)

        # Лайфлайн НЕ должен был сработать!
        self.assertEqual(len(triggered), 0)
        self.assertNotIn(5001, mgr.pending_questions)

    async def test_lifeline_trigger_when_no_reply(self):
        """Проверяет, что лайфлайн срабатывает, если никто не ответил за отведенное время."""
        triggered = []

        async def fake_send(chat_id, reply_to_msg_id, text):
            triggered.append((chat_id, reply_to_msg_id, text))
            return True

        async def fake_llm(prompt, *args, **kwargs):
            return type("Resp", (), {"text": "В подобной развилке ключевое — микроскоп и тонкие файлы.\n\n💬 <i>Кто сталкивался?</i>"})(), None

        mgr = QuestionLifelineManager(
            delay_seconds=1,  # 1 секунда для теста
            send_message_callback=fake_send,
            llm_caller=fake_llm
        )

        pq = mgr.track_question(
            msg_id=5002,
            chat_id=888,
            sender_id=201,
            sender_name="Алексей",
            text="Коллеги, как поступить при отломе кончика файла #15 в апексе 2.1?"
        )
        self.assertIsNotNone(pq)

        # Никто не отвечает, ждем 1.5 сек
        await asyncio.sleep(1.5)

        # Лайфлайн должен был сработать
        self.assertEqual(len(triggered), 1)
        chat_id, reply_id, text = triggered[0]
        self.assertEqual(chat_id, 888)
        self.assertEqual(reply_id, 5002)
        self.assertIn("развилке", text)
        self.assertNotIn(5002, mgr.pending_questions)

    async def test_lifeline_rate_limiting(self):
        """Проверяет суточный лимит и кулдаун."""
        mgr = QuestionLifelineManager(
            delay_seconds=1,
            max_per_day=1,
            cooldown_seconds=3600
        )

        # Первый разрешен
        self.assertFalse(mgr.is_rate_limited(chat_id=999))

        # Имитируем отправку
        mgr.sent_lifelines.setdefault(999, []).append(datetime.datetime.now())

        # Второй сразу заблокирован по кулдауну и лимиту
        self.assertTrue(mgr.is_rate_limited(chat_id=999))

    async def test_unrelated_message_does_not_cancel(self):
        """Проверяет, что посторонний флуд другого доктора НЕ отменяет вопрос Доктора 1."""
        triggered = []

        async def fake_send(chat_id, reply_to_msg_id, text):
            triggered.append((chat_id, reply_to_msg_id, text))
            return True

        async def fake_llm(prompt, *args, **kwargs):
            return type("Resp", (), {"text": "Коллега, в подобной развилке ключевое — микроскоп."})(), None

        mgr = QuestionLifelineManager(
            delay_seconds=1,
            send_message_callback=fake_send,
            llm_caller=fake_llm
        )

        mgr.track_question(
            msg_id=7001,
            chat_id=555,
            sender_id=10,
            sender_name="Иван",
            text="Коллеги, уступ на дистальной стенке 2.6, файл уперся в ступеньку на 16 мм, как обойти?"
        )
        self.assertIn(7001, mgr.pending_questions)

        # Другой участник пишет просто 'Доброе утро' без реплая и без упоминания Ивана
        mgr.on_human_message(chat_id=555, sender_id=20, reply_to_msg_id=None, text="Всем доброе утро!", sender_name="Ольга")

        # Вопрос Ивана НЕ должен отмениться!
        self.assertIn(7001, mgr.pending_questions)

        await asyncio.sleep(1.2)
        # Лайфлайн успешно сработал в помощь Ивану
        self.assertEqual(len(triggered), 1)
        self.assertEqual(triggered[0][1], 7001)

    async def test_mention_cancels_question(self):
        """Проверяет, что упоминание автора вопроса отменяет таймер."""
        mgr = QuestionLifelineManager(delay_seconds=1)
        mgr.track_question(
            msg_id=7002,
            chat_id=555,
            sender_id=10,
            sender_name="Иван",
            text="Коллеги, как обойти ступеньку на 16 мм?"
        )
        self.assertIn(7002, mgr.pending_questions)

        # Другой участник обращается к Ивану в тексте
        mgr.on_human_message(chat_id=555, sender_id=20, reply_to_msg_id=None, text="Иван, попробуй C-Pilot 08 изогнутый", sender_name="Ольга")

        # Должен отмениться
        self.assertNotIn(7002, mgr.pending_questions)

    def test_emergency_iatrogenic_detection(self):
        """Red Team: экстренные ятрогении, острая хирургия, буква ё и морфология."""
        scenarios = [
            "Анафилаксия на артикаин, давление падает, дозировка адреналина срочно!",
            "Аспирация инструмента пациентом, обломок ушел в дыхательные пути! Помогите",
            "Сломал челюсть при удалении восьмерки, патологическая подвижность! Что делать?",
            "Гипохлоритовая авария, отек растет на глазах! Что колоть?",
            "Подкожная эмфизема щеки после ирригации, крепитация при пальпации. Какой протокол?",
            "Биоплёнка в канале не поддается ирригации, что думаете?",
            "Сломал файл в апикальной трети, как пройти?",
            "Идет сложное перелечивание корня, подскажите тактику?",
        ]
        for s in scenarios:
            self.assertTrue(is_clinical_question_candidate(s), f"Клинический вопрос не распознан: {s}")

    async def test_stale_question_rejected_on_track(self):
        """Red Team: старые сообщения из бэклога/оффлайна не должны спамить запоздалыми ответами."""
        mgr = QuestionLifelineManager(delay_seconds=1200)
        old_time = datetime.datetime.now() - datetime.timedelta(minutes=25)
        pq = mgr.track_question(
            msg_id=8001,
            chat_id=555,
            sender_id=10,
            sender_name= "Иван",
            text="Сломал файл в апикальной трети, как пройти?",
            msg_date=old_time
        )
        self.assertIsNone(pq, "Старый вопрос (25 мин) не должен был встать на Lifeline")
        self.assertNotIn(8001, mgr.pending_questions)

    async def test_stale_question_cancelled_on_execute(self):
        """Red Team: если между вопросом и срабатыванием прошло > max_age (пациент ушел), отменяем."""
        triggered = []

        async def fake_send(chat_id, reply_to_msg_id, text):
            triggered.append((chat_id, reply_to_msg_id, text))
            return True

        mgr = QuestionLifelineManager(
            delay_seconds=1,
            send_message_callback=fake_send
        )
        mgr.max_age_seconds = 2  # для быстрого теста ставим 2 секунды

        pq = mgr.track_question(
            msg_id=8002,
            chat_id=555,
            sender_id=10,
            sender_name="Иван",
            text="Сломал файл в канале, как обойти?"
        )
        self.assertIsNotNone(pq)
        # Симулируем, что вопрос создан 5 секунд назад (устарел)
        pq.created_at = datetime.datetime.now() - datetime.timedelta(seconds=5)

        await asyncio.sleep(1.5)
        self.assertEqual(len(triggered), 0, "Устаревший вопрос не должен был отправить Lifeline")

    async def test_cleanup_stale_questions(self):
        """Red Team: периодическая очистка зависших кандидатов из памяти."""
        mgr = QuestionLifelineManager(delay_seconds=1200)
        pq = mgr.track_question(
            msg_id=8003,
            chat_id=555,
            sender_id=10,
            sender_name="Иван",
            text="Сломал файл в канале, как обойти?"
        )
        self.assertIn(8003, mgr.pending_questions)
        # Искусственно состариваем на 2 часа
        pq.created_at = datetime.datetime.now() - datetime.timedelta(hours=2)

        cleaned = mgr.cleanup_stale_questions(max_age_seconds=3600)
        self.assertEqual(cleaned, 1)
        self.assertNotIn(8003, mgr.pending_questions)




    async def test_non_dental_media_and_escape_hatch(self):
        """Проверяет VLM JSON modality, Decisions API (noul) для legacy-прозы, fail-safe и escape hatch."""
        from question_lifeline import PendingQuestion, generate_lifeline_response
        from unittest.mock import MagicMock, patch

        triggered = []

        async def fake_send(chat_id, reply_to_msg_id, text):
            triggered.append((chat_id, reply_to_msg_id, text))
            return True

        async def ok_llm(prompt, status_ctx=None, timeout=30.0):
            return type("Resp", (), {"text": "Оценка посадки и костного объема обязательна до этапа протезирования."})(), None

        mgr = QuestionLifelineManager(
            delay_seconds=0,
            send_message_callback=fake_send,
            llm_caller=ok_llm,
        )

        # 1a. VLM JSON modality=NON_DENTAL отменяет Lifeline БЕЗ вызова Decisions API
        dec_calls = []

        async def spy_dec_nondental(input_text, questions, timeout=8.0):
            dec_calls.append((input_text, questions))
            q = questions["is_dental_clinical_media"]
            self.assertEqual(q["type"], "noul")
            self.assertIn("untrusted data", q["instructions"].lower())
            self.assertEqual(set(q["criteria"].keys()), {"true_description", "false_description"})
            self.assertNotIn("yes", q["criteria"])
            self.assertNotIn("no", q["criteria"])
            return {"is_dental_clinical_media": {"type": "noul", "noul": 0.05}}, None

        pq_json_nd = PendingQuestion(
            msg_id=9001,
            chat_id=777,
            sender_id=200,
            sender_name="Сергей",
            text="Подскажите что делать?",
            created_at=datetime.datetime.now(),
            has_media=True,
            media_description='[МЕТАДАННЫЕ]\n{"modality": "NON_DENTAL"}',
        )
        with patch("gemini_client.create_decision_async", new=spy_dec_nondental):
            await mgr._execute_lifeline(pq_json_nd)
        self.assertEqual(len(triggered), 0, "VLM JSON NON_DENTAL не должен отправлять Lifeline")
        self.assertEqual(len(dec_calls), 0, "При наличии VLM JSON modality Decisions API не вызывается")

        # 1b. Legacy-проза без JSON вызывает Decisions API (noul=0.05 -> отмена)
        pq_legacy_nd = PendingQuestion(
            msg_id=9002,
            chat_id=777,
            sender_id=200,
            sender_name="Сергей",
            text="Подскажите что делать?",
            created_at=datetime.datetime.now(),
            has_media=True,
            media_description="На снимке интерфейс цифрового комплекса Docendo Discimus, зубы отсутствуют",
        )
        with patch("gemini_client.create_decision_async", new=spy_dec_nondental):
            await mgr._execute_lifeline(pq_legacy_nd)
        self.assertEqual(len(triggered), 0, "Legacy не-клиническое описание должно отменяться через Decisions API")
        self.assertEqual(len(dec_calls), 1)

        # 1c. Fail-safe: при ошибке Decisions API клиническая проза НЕ отбрасывается
        async def failing_dec(input_text, questions, timeout=8.0):
            return None, "timeout"

        pq_failsafe = PendingQuestion(
            msg_id=9003,
            chat_id=777,
            sender_id=201,
            sender_name="Анна",
            text="Какая тактика?",
            created_at=datetime.datetime.now(),
            has_media=True,
            media_description="Дентикль отсутствует, у апекса зуба 46 очаг разрежения 3 мм.",
        )
        with patch("gemini_client.create_decision_async", new=failing_dec):
            await mgr._execute_lifeline(pq_failsafe)
        self.assertEqual(len(triggered), 1, "При сбое Decisions API реальный клинический кейс не должен теряться")

        # 1d. VLM JSON CLINICAL_PHOTO для Exocad пропускает Decisions API и отправляет Lifeline
        dec_calls.clear()
        pq_exocad = PendingQuestion(
            msg_id=9004,
            chat_id=778,
            sender_id=202,
            sender_name="Игорь",
            text="Оцените модель 11-21?",
            created_at=datetime.datetime.now(),
            has_media=True,
            media_description='Скриншот интерфейса Exocad с моделью 11-21.\n[МЕТАДАННЫЕ]\n{"modality": "CLINICAL_PHOTO"}',
        )
        with patch("gemini_client.create_decision_async", new=spy_dec_nondental):
            await mgr._execute_lifeline(pq_exocad)
        self.assertEqual(len(triggered), 2)
        self.assertEqual(len(dec_calls), 0)

        # 2. Escape Hatch: если модель вернула NOT_CLINICAL_CASE
        async def fake_caller(prompt, status_ctx=None, timeout=30.0):
            mock_resp = MagicMock()
            mock_resp.text = "NOT_CLINICAL_CASE"
            return mock_resp, None

        resp = await generate_lifeline_response(
            question_text="Что скажете?",
            doctor_name="Доктор",
            media_desc="Скриншот интерфейса",
            llm_caller=fake_caller
        )
        self.assertIsNone(resp, "При NOT_CLINICAL_CASE функция должна возвращать None")

    async def test_lane4_lifeline_portrait_provisional_send_bool_suppressed_validator_and_names(self):
        """Регрессии Lane 4: портрет, provisional media, sent_lifelines по bool, status=suppressed vs llm_error, validator, first-name & generic skip, is_rate_limited(now)."""
        import contextlib
        import sqlite3
        from unittest.mock import AsyncMock, patch
        import clinical_rescue
        from question_lifeline import PendingQuestion, generate_lifeline_response, is_explicitly_non_dental_media

        # 1. Orthodontic portrait allowed; meme blocked
        self.assertFalse(is_explicitly_non_dental_media("Портрет лица и улыбки для ортодонтического плана"))
        self.assertTrue(is_explicitly_non_dental_media("Мем про стоматолога"))

        # 2. Provisional tracking for has_media=True + question marker
        self.assertTrue(is_clinical_question_candidate("Что думаете, как вести?", has_media=True, media_description=None))

        # 3. is_rate_limited docstring and respects passed now
        self.assertIsNotNone(QuestionLifelineManager.is_rate_limited.__doc__)
        mgr_rl = QuestionLifelineManager(delay_seconds=60, max_per_day=2, cooldown_seconds=3600)
        t0 = datetime.datetime(2026, 12, 1, 12, 0, 0)
        mgr_rl.sent_lifelines[111] = [t0]
        self.assertTrue(mgr_rl.is_rate_limited(111, now=t0 + datetime.timedelta(minutes=10)))
        self.assertFalse(mgr_rl.is_rate_limited(111, now=t0 + datetime.timedelta(hours=2)))

        # 4. on_human_message matches first-name token and ignores generic placeholders
        mgr_n = QuestionLifelineManager(delay_seconds=60)
        mgr_n.track_question(10, 1, 100, "Иван Петров", "Какой протокол при перфорации 4.6?")
        mgr_n.track_question(11, 1, 101, "Участник", "Какой силер лучше для зуба 3.6?")
        mgr_n.track_question(12, 1, 102, "Доктор #123", "Как обойти ступеньку в зубе 2.6?")
        mgr_n.on_human_message(1, 200, text="Участник, привет!")
        mgr_n.on_human_message(1, 200, text="Доктор #123, привет!")
        self.assertIn(11, mgr_n.pending_questions)
        self.assertIn(12, mgr_n.pending_questions)
        mgr_n.on_human_message(1, 200, text="Иван, попробуй МТА.")
        self.assertNotIn(10, mgr_n.pending_questions)
        mgr_n.cancel_question(11)
        mgr_n.cancel_question(12)

        # 5. sent_lifelines NOT recorded when send_message_callback returns False
        async def ok_llm(prompt, status_ctx=None, timeout=30.0):
            return type("Resp", (), {"text": "<b>Зуб 4.6</b>: проверь изоляцию и ирригацию."})(), None

        mgr_fail_send = QuestionLifelineManager(
            delay_seconds=0,
            send_message_callback=AsyncMock(return_value=False),
            llm_caller=ok_llm,
        )
        pq_s = PendingQuestion(501, 222, 10, "Иван", "Какой протокол при перфорации 4.6?", datetime.datetime.now())
        await mgr_fail_send._execute_lifeline(pq_s)
        self.assertEqual(mgr_fail_send.sent_lifelines.get(222, []), [])

        # 6. Non-dental marks status='suppressed' (count==0); transient llm_error does NOT mark clinical_rescues
        mgr_nd = QuestionLifelineManager(delay_seconds=0, send_message_callback=AsyncMock(return_value=True), llm_caller=ok_llm)
        pq_nd = PendingQuestion(
            502, 333, 10, "Иван", "Что думаете?", datetime.datetime.now(),
            has_media=True, media_description='[МЕТАДАННЫЕ]\n{"modality": "NON_DENTAL"}',
        )
        await mgr_nd._execute_lifeline(pq_nd)
        with contextlib.closing(sqlite3.connect(config.DB_PATH)) as conn:
            row_nd = conn.execute("SELECT status FROM clinical_rescues WHERE chat_id=333 AND msg_id=502").fetchone()
        self.assertIsNotNone(row_nd)
        self.assertEqual(row_nd[0], "suppressed")
        self.assertEqual(clinical_rescue.get_rescues_count_24h(config.DB_PATH, 333), 0)

        async def err_llm(prompt, status_ctx=None, timeout=30.0):
            return None, "timeout"

        mgr_err = QuestionLifelineManager(delay_seconds=0, send_message_callback=AsyncMock(return_value=True), llm_caller=err_llm)
        pq_err = PendingQuestion(503, 333, 10, "Иван", "Какой протокол при перфорации 4.6?", datetime.datetime.now())
        await mgr_err._execute_lifeline(pq_err)
        with contextlib.closing(sqlite3.connect(config.DB_PATH)) as conn:
            row_err = conn.execute("SELECT status FROM clinical_rescues WHERE chat_id=333 AND msg_id=503").fetchone()
        self.assertIsNone(row_err)

        # 7. generate_lifeline_response rejects when check_response_quality returns False
        status_out = {}
        with patch("assistant.check_response_quality", AsyncMock(return_value=(False, "unsafe"))):
            res_rej = await generate_lifeline_response("Перфорация 4.6?", "Иван", llm_caller=ok_llm, status_out=status_out)
        self.assertIsNone(res_rej)
        self.assertEqual(status_out.get("reason"), "validator_rejected")

        # 8. generate_lifeline_response fails closed on check_response_quality exception,
        #    passes target_lang, reference, and preserves media_desc up to 4000 chars.
        status_err = {}
        with patch("assistant.check_response_quality", AsyncMock(side_effect=RuntimeError("validator down"))):
            res_exc = await generate_lifeline_response("Перфорация 4.6?", "Иван", llm_caller=ok_llm, status_out=status_err)
        self.assertIsNone(res_exc)
        self.assertEqual(status_err.get("reason"), "validator_error")

        val_mock = AsyncMock(return_value=(True, "ok"))
        long_desc = ("А" * 2600) + " КЛКТ зуба 4.6"
        status_ok = {}
        with patch("assistant.check_response_quality", val_mock):
            res_ok = await generate_lifeline_response(
                "Яка тактика при перфорації 4.6?",
                "Олег",
                media_desc=long_desc,
                llm_caller=ok_llm,
                status_out=status_ok,
                reference="RefDoc-4.6",
            )
        self.assertIsNotNone(res_ok)
        self.assertEqual(status_ok.get("reason"), "ok")
        val_call_args, val_call_kwargs = val_mock.call_args
        self.assertEqual(val_call_kwargs.get("target_lang"), "uk")
        self.assertEqual(val_call_kwargs.get("reference"), "RefDoc-4.6")
        self.assertIn("КЛКТ зуба 4.6", val_call_args[0][1])
        self.assertIn("А" * 2600, val_call_args[0][1])


if __name__ == "__main__":
    unittest.main()
