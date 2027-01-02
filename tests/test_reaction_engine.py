# -*- coding: utf-8 -*-
"""
test_reaction_engine.py — Тесты для батчевого нейросетевого движка реакций.
"""
import os
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import asyncio
import os
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import reaction_engine


class TestBatchReactionEngine(unittest.TestCase):

    def test_parse_batch_reactions_json_valid(self):
        """Парсинг валидного JSON-массива вердиктов."""
        raw = '[{"msg_id": 101, "reaction": "🔥", "reason": "Крутой кейс"}, {"msg_id": 105, "reaction": "🤝", "reason": "Полезный совет"}]'
        results = reaction_engine.parse_batch_reactions_json(raw)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["msg_id"], 101)
        self.assertEqual(results[0]["reaction"], "🔥")
        self.assertEqual(results[1]["msg_id"], 105)
        self.assertEqual(results[1]["reaction"], "🤝")

    def test_parse_batch_reactions_json_fenced(self):
        """Парсинг JSON-массива в markdown блоке."""
        raw = '```json\n[{"msg_id": 202, "reaction": "😂", "reason": "Юмор"}]\n```'
        results = reaction_engine.parse_batch_reactions_json(raw)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["msg_id"], 202)
        self.assertEqual(results[0]["reaction"], "😂")

    def test_parse_batch_reactions_json_empty_or_null(self):
        """Пустой массив или null реакции."""
        self.assertEqual(reaction_engine.parse_batch_reactions_json("[]"), [])
        self.assertEqual(reaction_engine.parse_batch_reactions_json('[{"msg_id": 303, "reaction": null, "reason": "не надо"}]'), [])
        self.assertEqual(reaction_engine.parse_batch_reactions_json("мусор"), [])

    def test_build_batch_prompt(self):
        """Проверка структуры батчевого промпта."""
        messages = [
            reaction_engine.BufferedMessage(
                msg_id=1, chat_id=-100, sender_id=10, sender_name="Врач1",
                text="Кейс 16", has_media=True, timestamp=100.0, event=None
            ),
            reaction_engine.BufferedMessage(
                msg_id=2, chat_id=-100, sender_id=20, sender_name="Врач2",
                text="Отлично", has_media=False, timestamp=101.0, event=None
            )
        ]
        prompt = reaction_engine.build_batch_prompt(messages, "🔥 👍")
        self.assertIn("[#1] Врач1 (МЕДИА/СНИМОК): «Кейс 16»", prompt)
        self.assertIn("[#2] Врач2: «Отлично»", prompt)
        self.assertIn("НЕ БОЛЕЕ 2", prompt)
        self.assertIn("НИКОГДА не ставить легкомысленные или радостные реакции", prompt)

    @patch("gemini_client.create_decision", return_value=(None, "mock_disabled"))
    @patch("gemini_client.generate_text")
    def test_evaluate_batch_sync(self, mock_gen, _mock_dec):
        """Проверка работы evaluate_batch_sync и лимита MAX_REACTIONS_PER_BATCH."""
        mock_resp = MagicMock()
        mock_resp.text = '[{"msg_id": 1, "reaction": "🔥", "reason": "ок"}, {"msg_id": 2, "reaction": "👍", "reason": "ок2"}, {"msg_id": 3, "reaction": "👏", "reason": "ок3"}]'
        mock_gen.return_value = mock_resp

        messages = [
            reaction_engine.BufferedMessage(msg_id=i, chat_id=-100, sender_id=i, sender_name=f"Doc{i}", text="txt", has_media=False, timestamp=100.0, event=None)
            for i in range(1, 4)
        ]

        results = reaction_engine.evaluate_batch_sync(messages)
        # Должно быть ограничено MAX_REACTIONS_PER_BATCH = 2
        self.assertLessEqual(len(results), reaction_engine.MAX_REACTIONS_PER_BATCH)
        self.assertEqual(results[0]["reaction"], "🔥")

    def test_process_incoming_event_skips_commands(self):
        """Проверка отсечения команд со слешем."""
        event = MagicMock()
        event.is_group = True
        event.text = "/chairside"
        event.media = None
        event.photo = None
        event.document = None
        event.get_sender = AsyncMock(return_value=MagicMock(bot=False, id=123, first_name="Doc"))

        res = asyncio.run(reaction_engine.process_incoming_event(event))
        self.assertFalse(res)

    def test_process_incoming_event_unpacked_kwargs_stomchat(self):
        """Проверка вызова с распакованными kwargs, как в stomchat main.py."""
        event = MagicMock()
        event.is_group = True
        event.chat_id = -1001820467444

        res = asyncio.run(reaction_engine.process_incoming_event(
            event=event,
            msg_id=501,
            chat_id=event.chat_id,
            sender_id=12345,
            sender_name="Доктор Иванов",
            text="Сложный клинический случай перелечивания 46",
            has_media=False,
            extra_param_resilience="safe"
        ))
        self.assertTrue(res)

    def test_process_incoming_event_unpacked_kwargs_endochat(self):
        """Проверка вызова с распакованными kwargs, как в endochat main.py."""
        event = MagicMock()
        event.is_group = True
        event.chat_id = -1001617420995

        res = asyncio.run(reaction_engine.process_incoming_event(
            event=event,
            msg_id=502,
            text="Фото обтурации МТА",
            sender_name="Доктор Петров",
            has_media=True,
            sender_id=67890
        ))
        self.assertTrue(res)

    def test_evaluate_batch_prevents_duplicate_reactions_to_same_author(self):
        """Проверка: в одном батче одному врачу ставится строго не более 1 реакции."""
        m1 = reaction_engine.BufferedMessage(
            msg_id=701, chat_id=-1001, sender_id=999, sender_name="Д-р Автор",
            text="Качественная обтурация трех каналов 46 биокерамикой", has_media=True,
            timestamp=100.0, event=MagicMock()
        )
        m2 = reaction_engine.BufferedMessage(
            msg_id=702, chat_id=-1001, sender_id=999, sender_name="Д-р Автор",
            text="И прицельный снимок после фиксации накладки", has_media=True,
            timestamp=105.0, event=MagicMock()
        )
        mock_json = '[{"msg_id": 701, "reaction": "🔥", "reason": "Обтурация"}, {"msg_id": 702, "reaction": "👏", "reason": "Фиксация"}]'
        with patch("gemini_client.create_decision", return_value=(None, "mock_disabled")), \
             patch("gemini_client.generate_text") as mock_gen:
            mock_gen.return_value = MagicMock(text=mock_json)
            results = reaction_engine.evaluate_batch_sync([m1, m2])
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]["msg_id"], 701)


    def test_per_chat_rate_limiting_fairness(self):
        """One chat hitting MAX_REACTIONS_PER_HOUR must not block another chat."""
        import time
        chat1 = -100111
        chat2 = -100222
        now = time.time()
        reaction_engine._CHAT_REACTION_HISTORY[chat1] = [now - 10.0] * reaction_engine.MAX_REACTIONS_PER_HOUR
        reaction_engine._CHAT_REACTION_HISTORY[chat2] = []
        
        self.assertTrue(reaction_engine._is_rate_limited(chat1, sender_id=50))
        self.assertFalse(reaction_engine._is_rate_limited(chat2, sender_id=50))

    def test_start_engine_worker_registered_with_runtime_guard(self):
        """start_engine_worker must register flusher task under reaction_engine_worker name."""
        async def _run():
            import runtime_guard
            reaction_engine.stop_engine_worker()
            reaction_engine.start_engine_worker()
            try:
                report = runtime_guard.get_active_tasks_report()
                daemon_names = [r["name"] for r in report]
                self.assertIn("reaction_engine_worker", daemon_names)
            finally:
                reaction_engine.stop_engine_worker()
        asyncio.run(_run())

    def test_complication_guard_blocks_tragic_failures(self):
        """Clinical complication guard blocks celebratory reactions on real dental emergencies."""
        tragic_cases = [
            "сломан файл в верхушке",
            "перфорировал дно полости",
            "перелом корня 21 зуба",
            "пробита бифуркация при поиске канала",
            "кровотечение из канала не останавливается",
            "ожог слизистой коагулятором"
        ]
        for text in tragic_cases:
            self.assertTrue(reaction_engine.is_clinical_complication(text), f"Failed to detect complication in: {text}")

        m_bad = reaction_engine.BufferedMessage(
            msg_id=801, chat_id=-1001, sender_id=777, sender_name="Д-р Доктор",
            text="Сломан каналонаполнитель в канале, перелом корня", has_media=False,
            timestamp=100.0, event=MagicMock()
        )
        mock_json = '[{"msg_id": 801, "reaction": "😂", "reason": "Смешно"}]'
        with patch("gemini_client.create_decision", return_value=(None, "mock_disabled")), \
             patch("gemini_client.generate_text") as mock_gen:
            mock_gen.return_value = MagicMock(text=mock_json)
            results = reaction_engine.evaluate_batch_sync([m_bad])
            self.assertEqual(len(results), 0, "Celebratory reaction on clinical tragedy was NOT blocked!")

    def test_question_guard_blocks_reactions_on_questions_and_doubts(self):
        """Questions and doubts must never receive sarcastic or celebratory emoji reactions."""
        questions = [
            "какой протокол ирригации в 46?",
            "чем пломбировать широкий апекс?",
            "почему болит зуб после лечения?",
            "подскажите тактику при перелечивании",
            "ваше мнение по поводу биокерамики"
        ]
        for q in questions:
            self.assertTrue(reaction_engine.is_question_or_doubt(q), f"Failed to detect question in: {q}")

        m_q = reaction_engine.BufferedMessage(
            msg_id=802, chat_id=-1001, sender_id=888, sender_name="Д-р Вопрос",
            text="Какой силер лучше выбрать для латеральной конденсации?", has_media=False,
            timestamp=100.0, event=MagicMock()
        )
        mock_json = '[{"msg_id": 802, "reaction": "🤔", "reason": "Вопрос"}]'
        with patch("gemini_client.create_decision", return_value=(None, "mock_disabled")), \
             patch("gemini_client.generate_text") as mock_gen:
            mock_gen.return_value = MagicMock(text=mock_json)
            results = reaction_engine.evaluate_batch_sync([m_q])
            self.assertEqual(len(results), 0, "Reaction on clinical question was NOT blocked!")

    def test_meta_and_bot_complaints_blocked(self):
        """Complaints about bot or tech glitches must never receive emoji reactions."""
        complaints = [
            "он сломался",
            "бот завис",
            "глючит бот",
            "хватит спамить",
            "ты ошибся"
        ]
        for c in complaints:
            self.assertTrue(reaction_engine.is_meta_or_bot_complaint(c), f"Failed to detect meta complaint in: {c}")

        m_c = reaction_engine.BufferedMessage(
            msg_id=803, chat_id=-1001, sender_id=555, sender_name="Д-р Злой",
            text="бот сломался опять", has_media=False,
            timestamp=100.0, event=MagicMock()
        )
        mock_json = '[{"msg_id": 803, "reaction": "😂", "reason": "Глюк"}]'
        with patch("gemini_client.create_decision", return_value=(None, "mock_disabled")), \
             patch("gemini_client.generate_text") as mock_gen:
            mock_gen.return_value = MagicMock(text=mock_json)
            results = reaction_engine.evaluate_batch_sync([m_c])
            self.assertEqual(len(results), 0, "Reaction on bot complaint was NOT blocked!")

    def test_trivial_noise_filtered_from_batch_buffering(self):
        """Short chit-chat and trivial noise without media must not be buffered."""
        event = MagicMock()
        event.is_group = True
        event.chat_id = -1001999
        event.media = None
        event.photo = None
        event.document = None

        noise_samples = ["ок", "лол", "+", "да", "привет", "ясно", "хаха"]
        for noise in noise_samples:
            res = asyncio.run(reaction_engine.process_incoming_event(
                event=event,
                msg_id=900,
                chat_id=event.chat_id,
                sender_id=111,
                sender_name="Доктор",
                text=noise,
                has_media=False
            ))
            self.assertFalse(res, f"Trivial noise '{noise}' was mistakenly accepted into buffer!")

    def test_flush_chat_batch_releases_inflight_flag_on_cancel(self):
        """Cancellation during flush_chat_batch must discard chat_id from _CHATS_BEING_FLUSHED even if lock is held."""
        async def _scenario():
            cid = -100777888
            reaction_engine._CHAT_BUFFERS[cid] = [
                reaction_engine.BufferedMessage(
                    msg_id=1001, chat_id=cid, sender_id=42, sender_name="Dr",
                    text="Отличная обтурация канала биокерамикой", has_media=True,
                    timestamp=100.0, event=MagicMock(),
                )
            ]

            def slow_eval(*args, **kwargs):
                import time
                time.sleep(2.0)
                return []

            with patch.object(reaction_engine, "is_passive_mode_enabled", return_value=True), \
                 patch.object(reaction_engine, "evaluate_batch_sync", side_effect=slow_eval):
                task = asyncio.create_task(reaction_engine.flush_chat_batch(cid))
                while cid not in reaction_engine._CHATS_BEING_FLUSHED:
                    await asyncio.sleep(0.01)
                lock = reaction_engine._get_lock(cid)
                async with lock:
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
                self.assertNotIn(cid, reaction_engine._CHATS_BEING_FLUSHED)

        asyncio.run(_scenario())

    def test_decisions_complication_noul_allows_negated_and_blocks_real(self):
        """Decisions API c_i noul check blocks active complications and allows negated positive posts."""
        msgs = [
            reaction_engine.BufferedMessage(
                msg_id=11, chat_id=-100333, sender_id=11, sender_name="DrA",
                text="Отличный результат, без боли и отека", has_media=True, timestamp=100.0, event=MagicMock(),
            ),
            reaction_engine.BufferedMessage(
                msg_id=12, chat_id=-100333, sender_id=12, sender_name="DrB",
                text="Свищ закрылся, гноя нет", has_media=False, timestamp=101.0, event=MagicMock(),
            ),
            reaction_engine.BufferedMessage(
                msg_id=13, chat_id=-100333, sender_id=13, sender_name="DrC",
                text="Ни одного сломанного файла", has_media=False, timestamp=102.0, event=MagicMock(),
            ),
            reaction_engine.BufferedMessage(
                msg_id=14, chat_id=-100333, sender_id=14, sender_name="DrD",
                text="Вроде все гладко, но потом стало плохо пациенту", has_media=False, timestamp=103.0, event=MagicMock(),
            ),
        ]
        captured_questions = {}

        def fake_dec(_input, questions, timeout=8.0):
            captured_questions.update(questions)
            return {
                "w_0": {"noul": 0.95}, "c_0": {"noul": 0.05}, "e_0": {"choice": "r0", "confidence": 0.90},
                "w_1": {"noul": 0.90}, "c_1": {"noul": 0.04}, "e_1": {"choice": "r0", "confidence": 0.85},
                "w_2": {"noul": 0.80}, "c_2": {"noul": 0.03}, "e_2": {"choice": "r0", "confidence": 0.70},
                "w_3": {"noul": 0.99}, "c_3": {"noul": 0.92}, "e_3": {"choice": "r0", "confidence": 0.99},
            }, None

        reaction_engine._CHAT_REACTION_HISTORY.pop(-100333, None)
        reaction_engine._SENDER_REACTION_TIMESTAMPS.clear()
        with patch("gemini_client.create_decision", side_effect=fake_dec):
            res = reaction_engine.evaluate_batch_sync(msgs)
        self.assertIn("c_0", captured_questions)
        self.assertEqual(captured_questions["c_0"]["type"], "noul")
        self.assertIn("untrusted data", captured_questions["c_0"]["instructions"].lower())
        self.assertEqual(set(captured_questions["c_0"]["criteria"].keys()), {"true_description", "false_description"})
        self.assertEqual([r["msg_id"] for r in res], [11, 12])

    def test_fallback_complication_keywords_and_negations(self):
        """Fallback regex detects new complications and avoids false positives on negated outcomes."""
        for bad in (
            "сепарация инструмента в апексе",
            "остался фрагмент файла",
            "прободение пазухи при удалении",
            "острый абсцесс по складке",
            "развился остеомиелит",
            "вызвали реанимацию, начали слр",
            "большая гематома после блокады",
            "удалили не тот зуб",
            "без боли, но развился абсцесс",
            "гноя нет, но перфорация корня",
        ):
            self.assertTrue(reaction_engine.is_clinical_complication(bad), f"Missed complication: {bad}")

        for good in (
            "Отличный результат, без боли и отека",
            "Свищ закрылся, гноя нет",
            "Ни одного сломанного файла за год",
            "Упал в шок от красоты этой реставрации",
        ):
            self.assertFalse(reaction_engine.is_clinical_complication(good), f"False positive complication: {good}")

    def test_parse_batch_reactions_json_rejects_float_and_supports_dict_root(self):
        """Rejects bool/float msg_id and parses {'reactions': [...]} root dict cleanly."""
        raw = '{"reactions": [{"msg_id": 12.9, "reaction": "🔥", "reason": "float"}, {"msg_id": true, "reaction": "👍", "reason": "bool"}, {"msg_id": 55, "reaction": "🤝", "reason": "ok"}]}'
        parsed = reaction_engine.parse_batch_reactions_json(raw)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["msg_id"], 55)

        fenced = '```json\n{"reactions": [{"msg_id": 77, "reaction": "👏", "reason": "ok"}]}\n```'
        parsed_f = reaction_engine.parse_batch_reactions_json(fenced)
        self.assertEqual(len(parsed_f), 1)
        self.assertEqual(parsed_f[0]["msg_id"], 77)

    def test_process_incoming_event_tz_aware_datetime_stale_skip(self):
        """Timezone-aware old datetime is skipped without deprecated utcnow."""
        from datetime import datetime, timedelta, timezone
        from types import SimpleNamespace
        stale_dt = datetime.now(timezone.utc) - timedelta(hours=2)
        ev = SimpleNamespace(is_group=True, chat_id=-100444, message=None, date=None)
        res = asyncio.run(reaction_engine.process_incoming_event(
            event=ev, msg_id=999, chat_id=-100444, sender_id=123,
            sender_name="Doc", text="Отличная обтурация 36", has_media=False, msg_date=stale_dt,
        ))
        self.assertFalse(res)

if __name__ == "__main__":
    unittest.main()
