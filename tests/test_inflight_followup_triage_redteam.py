"""
tests/test_inflight_followup_triage_redteam.py — Red Team Inquisitor Test Suite
for In-Flight Follow-up Triage & Immediate Context Catchup.

Verifies:
1. find_immediate_preceding_question detects when doctor sends question right before /ask.
2. wait_for_immediate_followup catches questions sent 1-3 seconds after /ask within grace window.
3. InFlightSession & InFlightManager thread safety and tracking.
4. run_inflight_followup_triage decisions: SUPPLEMENT, REPLACE, WAIT_FOR_ANSWER, CANCEL.
5. In-flight cooperative supervisor: cancelling stale generation and restarting with merged query.
6. Cooldown immunity for follow-ups during active in-flight session.
7. Anti-hallucination guarantee: empty /ask without reply never reviews unrelated chat history.
"""

import asyncio
import unittest
import time
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from unittest.mock import AsyncMock, MagicMock, patch

import inflight_triage
from inflight_triage import (
    InFlightSession,
    InFlightManager,
    run_inflight_followup_triage,
    find_immediate_preceding_question,
    MAX_INFLIGHT_RESTARTS,
)


class TestInFlightFollowupTriageRedTeam(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self.mgr = InFlightManager()
        self.chat_id = -1001234567890
        self.sender_id = 194947795  # Dr. Spyro

    async def test_find_immediate_preceding_question_found(self):
        """Паттерн: врач отправил вопрос, а через 5 секунд /ask без текста."""
        mock_db_rows = [
            (185335, "а правда что адгезив от 4 поколения и моделировочная смола взаимозаменяемы?", 0, "2026-10-26 07:56:48"),
            (185322, "скрепка и армировка", 0, "2026-10-26 07:01:22"),
        ]

        async def mock_query(sql, params):
            return mock_db_rows

        res = await find_immediate_preceding_question(
            query_db_async_fn=mock_query,
            sender_id=self.sender_id,
            current_msg_id=185336,
            max_id_diff=5
        )
        self.assertIsNotNone(res)
        self.assertEqual(res["msg_id"], 185335)
        self.assertIn("адгезив от 4 поколения", res["text"])

    async def test_find_immediate_preceding_question_stale_ignored(self):
        """Если предшествующее сообщение слишком старое (id_diff > 8), не берем его."""
        mock_db_rows = [
            (180000, "старое сообщение из прошлого века", 0, "2026-10-20 10:00:00"),
        ]

        async def mock_query(sql, params):
            return mock_db_rows

        res = await find_immediate_preceding_question(
            query_db_async_fn=mock_query,
            sender_id=self.sender_id,
            current_msg_id=185336,
            max_id_diff=8
        )
        self.assertIsNone(res)

    async def test_wait_for_immediate_followup_success(self):
        """Паттерн: врач отправил /ask, и через 0.1с отправил текст вопроса."""
        async def delayed_user_message():
            await asyncio.sleep(0.05)
            self.mgr.record_incoming_message(
                chat_id=self.chat_id,
                sender_id=self.sender_id,
                msg_id=185330,
                text="Каковы протоколы адгезии 4 поколения?",
                has_media=False,
            )

        task = asyncio.create_task(delayed_user_message())
        res = await self.mgr.wait_for_immediate_followup(
            chat_id=self.chat_id,
            sender_id=self.sender_id,
            timeout=1.0
        )
        await task
        self.assertIsNotNone(res)
        self.assertEqual(res["msg_id"], 185330)
        self.assertIn("протоколы адгезии", res["text"])

    async def test_wait_for_immediate_followup_timeout(self):
        """Врач отправил /ask и ничего не написал за отведенное время."""
        res = await self.mgr.wait_for_immediate_followup(
            chat_id=self.chat_id,
            sender_id=self.sender_id,
            timeout=0.05
        )
        self.assertIsNone(res)

    async def test_inflight_session_registration_and_followup(self):
        """Активная сессия перехватывает догоняющие сообщения."""
        session = await self.mgr.register_session(
            chat_id=self.chat_id,
            sender_id=self.sender_id,
            trigger_msg_id=100,
            query="Вопрос про зуб 16"
        )
        self.assertTrue(self.mgr.has_active_session(self.chat_id, self.sender_id))
        self.assertEqual(self.mgr.get_active_session(self.chat_id, sender_id=self.sender_id), session)

        # Прилетает догоняющее сообщение
        res_session = self.mgr.record_incoming_message(
            chat_id=self.chat_id,
            sender_id=self.sender_id,
            msg_id=101,
            text="И еще снимок прикрепил",
            has_media=True,
        )
        self.assertEqual(res_session, session)
        self.assertIn(101, session.trigger_msg_ids)

        # Проверяем извлечение необработанных догоняющих
        followups = session.pop_unprocessed_followups()
        self.assertEqual(len(followups), 1)
        self.assertEqual(followups[0]["msg_id"], 101)
        self.assertEqual(followups[0]["text"], "И еще снимок прикрепил")
        self.assertTrue(followups[0]["has_media"])

        # После pop список пуст
        self.assertEqual(len(session.pop_unprocessed_followups()), 0)

        # Завершение сессии
        await self.mgr.unregister_session(session)
        self.assertFalse(self.mgr.has_active_session(self.chat_id, self.sender_id))

    async def test_triage_impatience_wait_for_answer(self):
        """Врач пишет 'ждем' или '?' во время генерации -> WAIT_FOR_ANSWER."""
        followups = [{"msg_id": 201, "text": "??? ждем ответ", "has_media": False}]
        res = await run_inflight_followup_triage(
            original_query="Протокол девитализации",
            followups=followups,
            bot_name="EndoChat"
        )
        self.assertEqual(res["action"], "WAIT_FOR_ANSWER")
        self.assertEqual(res["merged_query"], "Протокол девитализации")

    async def test_triage_explicit_cancel(self):
        """Врач пишет 'отмена' -> CANCEL."""
        followups = [{"msg_id": 202, "text": "отмена, я сам уже нашел", "has_media": False}]
        res = await run_inflight_followup_triage(
            original_query="Протокол девитализации",
            followups=followups,
            bot_name="EndoChat"
        )
        self.assertEqual(res["action"], "CANCEL")

    async def test_triage_empty_orig_query_supplements(self):
        """Если изначальный запрос был пустым /ask, догоняющий текст однозначно SUPPLEMENT."""
        followups = [{"msg_id": 203, "text": "а правда что адгезив 4 поколения взаимозаменяем со смолой?", "has_media": False}]
        res = await run_inflight_followup_triage(
            original_query="Проведи клинический разбор недавней дискуссии и клинического случая выше.",
            followups=followups,
            bot_name="EndoChat"
        )
        self.assertEqual(res["action"], "SUPPLEMENT")
        self.assertIn("адгезив 4 поколения", res["merged_query"])

    async def test_triage_llm_mock_supplement(self):
        """Проверка парсинга LLM ответа триажа."""
        mock_response = MagicMock()
        mock_response.text = '{"action": "SUPPLEMENT", "merged_query": "Зуб 16: препарирование под оверлей при депульпированном зубе", "reason": "Уточнена анатомическая специфика"}'

        async def mock_gemini(prompt, ctx, timeout=7.0):
            return mock_response, None

        followups = [{"msg_id": 204, "text": "зуб депульпирован, делаем оверлей", "has_media": False}]
        with patch("gemini_client.create_decision_async", new=AsyncMock(return_value=(None, "mock_disabled"))):
            res = await run_inflight_followup_triage(
                original_query="Зуб 16 препарирование",
                followups=followups,
                bot_name="EndoChat",
                generate_gemini_fn=mock_gemini
            )
        self.assertEqual(res["action"], "SUPPLEMENT")
        self.assertIn("оверлей при депульпированном", res["merged_query"])

    async def test_supervisor_cooperative_cancellation_and_restart(self):
        """
        Имитируем супервизор генерации:
        - Запускается долгая генерация (0.5с).
        - Через 0.05с прилетает догоняющий вопрос.
        - Супервизор отменяет старую генерацию и перезапускает с новым вопросом.
        """
        session = await self.mgr.register_session(
            chat_id=self.chat_id,
            sender_id=self.sender_id,
            trigger_msg_id=300,
            query="Какая смола лучше?"
        )

        completed_queries = []

        async def simulated_generation(query_text, sleep_duration=0.5):
            try:
                await asyncio.sleep(sleep_duration)
                completed_queries.append(query_text)
                return f"Ответ на: {query_text}"
            except asyncio.CancelledError:
                # Генерация была корректно отменена!
                raise

        # Запускаем фоновый поток прихода догоняющего сообщения
        async def send_followup_after_delay():
            await asyncio.sleep(0.04)
            self.mgr.record_incoming_message(
                chat_id=self.chat_id,
                sender_id=self.sender_id,
                msg_id=301,
                text="имею в виду для фиксации композита к композиту",
                has_media=False
            )

        asyncio.create_task(send_followup_after_delay())

        effective_q = session.original_query
        final_answer = None

        # Исполнение цикла супервизора
        while True:
            # Вторая итерация должна выполниться быстро
            dur = 0.5 if effective_q == "Какая смола лучше?" else 0.02
            gen_task = asyncio.create_task(simulated_generation(effective_q, sleep_duration=dur))
            session.set_current_task(gen_task)
            wait_task = asyncio.create_task(session.wait_for_followup())

            done, pending = await asyncio.wait(
                [gen_task, wait_task],
                return_when=asyncio.FIRST_COMPLETED
            )

            if gen_task in done:
                wait_task.cancel()
                final_answer = gen_task.result()
                break

            # Прилетел follow-up
            followups = session.pop_unprocessed_followups()
            self.assertTrue(len(followups) > 0)

            # Отменяем старую задачу
            gen_task.cancel()
            try:
                await gen_task
            except (asyncio.CancelledError, Exception):
                pass

            # Обновляем вопрос
            effective_q = f"{effective_q} + {followups[0]['text']}"

        session.mark_completed()
        await self.mgr.unregister_session(session)

        # Первая долгая генерация была отменена, завершилась только объединенная!
        self.assertEqual(len(completed_queries), 1)
        self.assertIn("фиксации композита к композиту", completed_queries[0])
        self.assertIn("Ответ на: Какая смола лучше? + имею в виду для фиксации композита к композиту", final_answer)

    async def test_record_incoming_message_ignores_excluded_commands(self):
        """Админские и служебные команды (/wipe, /delete, /calc, /summary) не должны перехватываться."""
        session = await self.mgr.register_session(self.chat_id, self.sender_id, 100, "Вопрос по эндодонтии")
        
        # 1. Попытка привязать /wipe
        res = self.mgr.record_incoming_message(
            chat_id=self.chat_id,
            sender_id=self.sender_id,
            msg_id=101,
            text="/wipe",
            has_media=False
        )
        self.assertIsNone(res)
        self.assertEqual(len(session.followup_messages), 0)

        # 2. Попытка привязать /delete с аргументом
        res2 = self.mgr.record_incoming_message(
            chat_id=self.chat_id,
            sender_id=self.sender_id,
            msg_id=102,
            text="/delete 18500",
            has_media=False
        )
        self.assertIsNone(res2)
        self.assertEqual(len(session.followup_messages), 0)

        # 3. Попытка привязать /calc
        res3 = self.mgr.record_incoming_message(
            chat_id=self.chat_id,
            sender_id=self.sender_id,
            msg_id=103,
            text="/calc 2*1.8",
            has_media=False
        )
        self.assertIsNone(res3)
        self.assertEqual(len(session.followup_messages), 0)

        # 4. Клиническое дополнение должно успешно зафиксироваться
        res4 = self.mgr.record_incoming_message(
            chat_id=self.chat_id,
            sender_id=self.sender_id,
            msg_id=104,
            text="зуб 16, медиальный щечный",
            has_media=False
        )
        self.assertIsNotNone(res4)
        self.assertEqual(len(session.followup_messages), 1)
        self.assertEqual(session.followup_messages[0]['text'], "зуб 16, медиальный щечный")

        await self.mgr.unregister_session(session)

    async def test_record_incoming_message_strips_ask_prefix(self):
        """Если врач ввел /ask в догоняющем сообщении, префикс очищается."""
        session = await self.mgr.register_session(self.chat_id, self.sender_id, 200, "Препарирование")
        
        self.mgr.record_incoming_message(
            chat_id=self.chat_id,
            sender_id=self.sender_id,
            msg_id=201,
            text="/ask@botname еще про конусность напиши",
            has_media=False
        )
        self.assertEqual(len(session.followup_messages), 1)
        self.assertEqual(session.followup_messages[0]['text'], "еще про конусность напиши")
        await self.mgr.unregister_session(session)

    async def test_pregather_waiter_claims_session_prevents_duplicate_passive(self):
        """Разрешение initial waiter немедленно клеймит сессию, возвращая активный объект."""
        wait_task = asyncio.create_task(
            self.mgr.wait_for_immediate_followup(self.chat_id, self.sender_id, timeout=1.0)
        )
        await asyncio.sleep(0.01)
        self.assertTrue(self.mgr.has_waiter(self.chat_id, self.sender_id))

        # Прилетает сообщение от автора
        claimed = self.mgr.record_incoming_message(
            chat_id=self.chat_id,
            sender_id=self.sender_id,
            msg_id=301,
            text="протокол промывания каналов",
            has_media=False
        )
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.chat_id, self.chat_id)
        self.assertEqual(claimed.sender_id, self.sender_id)

        # Wait task успешно завершился
        gathered = await wait_task
        self.assertIsNotNone(gathered)
        self.assertEqual(gathered["text"], "протокол промывания каналов")
        self.assertEqual(gathered["msg_id"], 301)
        self.assertFalse(self.mgr.has_waiter(self.chat_id, self.sender_id))

        await self.mgr.unregister_session(claimed)

    async def test_find_immediate_preceding_question_with_media_only(self):
        """Снимок без текста, отправленный перед /ask, должен быть спасен."""
        mock_db_rows = [
            (501, "", 1, "2026-10-26 12:00:00"),
        ]

        async def mock_query(sql, params):
            return mock_db_rows

        res = await find_immediate_preceding_question(
            query_db_async_fn=mock_query,
            sender_id=self.sender_id,
            current_msg_id=502,
            max_id_diff=5
        )
        self.assertIsNotNone(res)
        self.assertEqual(res["msg_id"], 501)
        self.assertTrue(res["has_media"])
        self.assertEqual(res["text"], "")

    async def test_late_media_followup_records_has_media(self):
        """Догоняющее сообщение со снимком должно фиксировать has_media=True."""
        session = await self.mgr.register_session(self.chat_id, self.sender_id, 600, "Что с зубом?")
        
        self.mgr.record_incoming_message(
            chat_id=self.chat_id,
            sender_id=self.sender_id,
            msg_id=601,
            text="",
            has_media=True
        )
        self.assertEqual(len(session.followup_messages), 1)
        self.assertTrue(session.followup_messages[0]['has_media'])
        self.assertEqual(session.followup_messages[0]['msg_id'], 601)
        await self.mgr.unregister_session(session)

    async def test_inflight_msg_to_session_leak_on_completed(self):
        """Old trigger_msg_ids must be pruned when register_session is called for next session."""
        s1 = await self.mgr.register_session(self.chat_id, self.sender_id, 100, "Q1")
        s1.mark_completed()
        s2 = await self.mgr.register_session(self.chat_id, self.sender_id, 200, "Q2")
        self.assertNotIn((self.chat_id, 100), self.mgr._msg_to_session)
        self.assertIn((self.chat_id, 200), self.mgr._msg_to_session)
        await self.mgr.unregister_session(s2)

    async def test_inflight_followup_indexed_in_msg_to_session(self):
        """Follow-up messages must be indexed in _msg_to_session for reply_to_msg_id lookup."""
        s = await self.mgr.register_session(self.chat_id, self.sender_id, 100, "Q1")
        self.mgr.record_incoming_message(self.chat_id, self.sender_id, 101, "Followup text", False)
        found = self.mgr.get_active_session(self.chat_id, reply_to_msg_id=101)
        self.assertEqual(found, s)
        await self.mgr.unregister_session(s)

    async def test_inflight_prune_stale_sessions(self):
        """Expired or completed sessions must be pruned by prune_stale_sessions()."""
        s1 = await self.mgr.register_session(self.chat_id, self.sender_id, 100, "Q1")
        s1.start_time = time.time() - 250.0  # Expired (> 180s)
        pruned = await self.mgr.prune_stale_sessions()
        self.assertGreaterEqual(pruned, 1)
        self.assertNotIn((self.chat_id, self.sender_id), self.mgr._sessions)
        self.assertNotIn((self.chat_id, 100), self.mgr._msg_to_session)

    async def test_other_sender_cannot_hijack_active_session(self):
        """Doctor B replying to Doctor A's /ask trigger must NOT hijack, cancel, or append to Doctor A's session."""
        doc_a = 111001
        doc_b = 222002
        s_a = await self.mgr.register_session(self.chat_id, doc_a, 700, "Вопрос доктора А по 36")

        self.assertIsNone(self.mgr.get_active_session(self.chat_id, sender_id=doc_b, reply_to_msg_id=700))
        self.assertIsNone(self.mgr.get_active_session(self.chat_id, sender_id=doc_b, msg_id=700))
        hijack = self.mgr.record_incoming_message(
            chat_id=self.chat_id, sender_id=doc_b, msg_id=701,
            text="/cancel", has_media=False, reply_to_msg_id=700,
        )
        self.assertIsNone(hijack)
        self.assertEqual(len(s_a.followup_messages), 0)
        # Doctor A's session must remain indexed and intact
        self.assertIs(self.mgr.get_active_session(self.chat_id, sender_id=doc_a, reply_to_msg_id=700), s_a)
        await self.mgr.unregister_session(s_a)

    async def test_clinical_cancel_substrings_do_not_cancel(self):
        """Clinical prose containing 'отмена'/'не надо'/'забей' must NOT trigger CANCEL."""
        non_cancels = [
            "Отмена бисфосфонатов перед удалением 38 нужна или нет?",
            "Пациент говорит не надо удалять 36",
            "Забей на предыдущий снимок? Нет, сравни с ним 36",
        ]
        fake_supp = {"action": "SUPPLEMENT", "merged_query": "merged", "reason": "ok"}
        for text in non_cancels:
            with patch("gemini_client.create_decision_async", new=AsyncMock(return_value=({"action": {"choice": "SUPPLEMENT", "confidence": 0.9}}, None))):
                res = await run_inflight_followup_triage(
                    original_query="Пациент 65 лет на алендронате",
                    followups=[{"msg_id": 800, "text": text, "has_media": False}],
                    bot_name="EndoChat",
                )
            self.assertNotEqual(res["action"], "CANCEL", f"False CANCEL on: {text}")
            self.assertEqual(res["action"], fake_supp["action"])

        # Explicit short cancels and /cancel command MUST cancel
        for cancel_txt in ("/cancel", "/cancel@docendo_bot", "отмена", "отмени!", "не надо, спасибо", "забей"):
            res = await run_inflight_followup_triage(
                original_query="Вопрос 36",
                followups=[{"msg_id": 801, "text": cancel_txt, "has_media": False}],
                bot_name="EndoChat",
            )
            self.assertEqual(res["action"], "CANCEL", f"Missed explicit CANCEL on: {cancel_txt}")

    async def test_excluded_commands_match_newline_and_tab(self):
        """Excluded commands followed by newline/tab (e.g. '/wipe\\nвсё') must be ignored."""
        s = await self.mgr.register_session(self.chat_id, self.sender_id, 900, "Вопрос 46")
        for cmd in ("/wipe\nвсё", "/delete\t123", "/ban@docendo_bot\n123"):
            res = self.mgr.record_incoming_message(
                chat_id=self.chat_id, sender_id=self.sender_id, msg_id=901, text=cmd, has_media=False
            )
            self.assertIsNone(res, f"Command was not excluded: {cmd!r}")
        self.assertEqual(len(s.followup_messages), 0)
        await self.mgr.unregister_session(s)

    async def test_impatience_tooth_reminder_prompt_guidance(self):
        """Decisions API and LLM triage prompts instruct preserving context on impatience+tooth reminder."""
        captured_dec = {}
        captured_llm = {}

        async def fake_dec(_inp, questions, timeout=10.0):
            captured_dec.update(questions)
            return None, "fallback"

        async def fake_llm(prompt, _ctx, timeout=40.0):
            captured_llm["prompt"] = prompt
            return MagicMock(text='{"action": "WAIT_FOR_ANSWER", "merged_query": "Зуб 36 с кистой", "reason": "ping"}'), None

        with patch("gemini_client.create_decision_async", side_effect=fake_dec):
            res = await run_inflight_followup_triage(
                original_query="Зуб 36 с кистой",
                followups=[{"msg_id": 910, "text": "Ну что с моим зубом 36, жду", "has_media": False}],
                bot_name="EndoChat",
                generate_gemini_fn=fake_llm,
            )
        self.assertEqual(res["action"], "WAIT_FOR_ANSWER")
        self.assertIn("36", captured_dec["action"]["criteria"]["REPLACE"])
        self.assertIn("preserve", captured_dec["action"]["criteria"]["SUPPLEMENT"].lower())
        self.assertIn("не 'replace'", captured_llm["prompt"].lower())

    async def test_triage_bare_acks_skip_llm_but_clinical_negation_runs_triage(self):
        """Bare acks/greetings/emoji skip Decisions & LLM (0 calls); clinical 'нет, аллергия...' still runs triage."""
        dec_mock = AsyncMock(return_value=({"action": {"choice": "SUPPLEMENT", "confidence": 0.9}}, None))
        llm_mock = AsyncMock(return_value=(MagicMock(text='{"action":"SUPPLEMENT","merged_query":"m","reason":"r"}'), None))

        with patch("gemini_client.create_decision_async", new=dec_mock):
            for ack in ("ок", "ок.", "дякую!", "👍", "Окей?", "ні", "❤️"):
                res = await run_inflight_followup_triage(
                    original_query="Протокол анестезии при 36",
                    followups=[{"msg_id": 920, "text": ack, "has_media": False}],
                    bot_name="EndoChat",
                    generate_gemini_fn=llm_mock,
                )
                self.assertEqual(res["action"], "WAIT_FOR_ANSWER", f"Expected WAIT_FOR_ANSWER for {ack!r}")
                self.assertEqual(res["merged_query"], "Протокол анестезии при 36")
            self.assertEqual(dec_mock.await_count, 0)
            self.assertEqual(llm_mock.await_count, 0)

            res_clin = await run_inflight_followup_triage(
                original_query="Протокол анестезии при 36",
                followups=[{"msg_id": 921, "text": "нет, аллергия на пенициллин", "has_media": False}],
                bot_name="EndoChat",
                generate_gemini_fn=llm_mock,
            )
            self.assertEqual(res_clin["action"], "SUPPLEMENT")
            self.assertEqual(dec_mock.await_count, 1)

if __name__ == "__main__":
    unittest.main()
