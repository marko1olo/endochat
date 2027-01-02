# -*- coding: utf-8 -*-
"""Mocked unit tests for Google Decisions API wiring across the 5 triage/classifier call-sites.

Zero live Gemini API / network calls; validates OpenAPI schema (true_description/false_description,
NO yes/no keys in criteria), thresholds, gray-zone fallbacks, error fallbacks, and deterministic guards.
"""

from __future__ import annotations

import asyncio
import math
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import assistant
import gemini_client
import group_pm_linker
import inflight_triage
import poll_engine
import protocol_extractor
import reaction_engine
import user_memory


def _assert_valid_decisions_schema(questions: dict) -> None:
    """Enforce verified Google Decisions API OpenAPI schema invariants."""
    assert isinstance(questions, dict) and questions, "questions must be a non-empty dict"
    for qid, q in questions.items():
        assert isinstance(qid, str) and qid.isascii(), f"Non-ASCII question key: {qid!r}"
        qtype = q.get("type")
        assert qtype in ("noul", "choice", "score"), f"Unsupported question type: {qtype!r}"
        instr = q.get("instructions")
        assert isinstance(instr, str) and instr.strip()
        assert "untrusted data" in instr.lower(), f"Missing anti-injection framing in {qid}: {instr!r}"
        criteria = q.get("criteria")
        if qtype == "noul":
            assert isinstance(criteria, dict), f"noul criteria must be dict for {qid}"
            assert set(criteria.keys()) == {"true_description", "false_description"}, (
                f"Invalid noul criteria keys for {qid}: {set(criteria.keys())}"
            )
            assert "yes" not in criteria and "no" not in criteria
            for k, v in criteria.items():
                assert isinstance(v, str) and v.strip(), f"Empty noul description {qid}.{k}"
        elif qtype == "choice":
            assert isinstance(criteria, dict) and len(criteria) >= 2, f"choice needs >=2 options for {qid}"
            for k, v in criteria.items():
                assert isinstance(k, str) and k.isascii(), f"Non-ASCII choice option key: {k!r}"
                assert k.lower() not in ("yes", "no"), f"Forbidden yes/no choice key in {qid}: {k!r}"
                assert isinstance(v, str) and v.strip(), f"Empty choice desc {qid}.{k}"


@pytest.fixture(autouse=True)
def _forbid_live_http(monkeypatch):
    """Guarantee zero live HTTP calls from gemini_client during this entire suite."""
    def _boom(*args, **kwargs):
        raise AssertionError("Live HTTP call forbidden in test_decisions_wiring.py!")

    monkeypatch.setattr(gemini_client._httpx, "Client", _boom)


# ---------------------------------------------------------------------------
# 1. inflight_triage.run_inflight_followup_triage
# ---------------------------------------------------------------------------
class TestInflightTriageDecisions:
    @pytest.mark.parametrize(
        "choice,conf,expected_action,check_substr",
        [
            ("SUPPLEMENT", 0.82, "SUPPLEMENT", "зуб 36, свищ"),
            ("REPLACE", 0.90, "REPLACE", "зуб 36, свищ"),
            ("WAIT_FOR_ANSWER", 0.75, "WAIT_FOR_ANSWER", "Препарирование 16"),
            ("CANCEL", 0.95, "CANCEL", ""),
        ],
    )
    async def test_happy_paths_bypass_llm(self, choice, conf, expected_action, check_substr):
        captured = []

        async def fake_dec(input_text, questions, timeout=8.0):
            _assert_valid_decisions_schema(questions)
            captured.append((input_text, questions))
            return {"action": {"type": "choice", "choice": choice, "confidence": conf}}, None

        llm_mock = AsyncMock(side_effect=AssertionError("LLM must not be called on confident decision"))
        with patch("gemini_client.create_decision_async", new=fake_dec):
            res = await inflight_triage.run_inflight_followup_triage(
                original_query="Препарирование 16",
                followups=[{"msg_id": 10, "text": "зуб 36, свищ", "has_media": False}],
                bot_name="TestBot",
                generate_gemini_fn=llm_mock,
            )
        assert len(captured) == 1
        assert res["action"] == expected_action
        if expected_action == "CANCEL":
            assert res["merged_query"] == ""
        elif expected_action == "REPLACE":
            assert res["merged_query"] == "зуб 36, свищ"
        elif expected_action == "SUPPLEMENT":
            assert "Препарирование 16" in res["merged_query"]
            assert check_substr in res["merged_query"]
        else:
            assert res["merged_query"] == check_substr
        assert llm_mock.await_count == 0

    @pytest.mark.parametrize(
        "dec_return",
        [
            ({"action": {"type": "choice", "choice": "REPLACE", "confidence": 0.40}}, None),
            ({"action": {"type": "choice", "choice": "BOGUS", "confidence": 0.99}}, None),
            (None, "timeout"),
        ],
    )
    async def test_low_conf_invalid_or_error_falls_back_to_llm(self, dec_return):
        async def fake_dec(input_text, questions, timeout=8.0):
            _assert_valid_decisions_schema(questions)
            return dec_return

        llm_mock = AsyncMock(
            return_value=(SimpleNamespace(text='{"action":"SUPPLEMENT","merged_query":"merged by llm","reason":"ok"}'), None)
        )
        with patch("gemini_client.create_decision_async", new=fake_dec):
            res = await inflight_triage.run_inflight_followup_triage(
                original_query="Препарирование 16",
                followups=[{"msg_id": 11, "text": "еще про конусность 04", "has_media": False}],
                generate_gemini_fn=llm_mock,
            )
        assert res["action"] == "SUPPLEMENT"
        assert res["merged_query"] == "merged by llm"
        assert llm_mock.await_count == 1

    async def test_deterministic_cancel_skips_decisions(self):
        dec_mock = AsyncMock(side_effect=AssertionError("Cancel regex must run before Decisions API"))
        with patch("gemini_client.create_decision_async", new=dec_mock):
            res = await inflight_triage.run_inflight_followup_triage(
                original_query="Зуб 46",
                followups=[{"msg_id": 12, "text": "отмена, я сам разобрался", "has_media": False}],
            )
        assert res["action"] == "CANCEL"
        assert dec_mock.await_count == 0


# ---------------------------------------------------------------------------
# 2. reaction_engine.evaluate_batch_sync
# ---------------------------------------------------------------------------
class TestReactionEngineDecisions:
    def _make_msgs(self, specs):
        return [
            reaction_engine.BufferedMessage(
                msg_id=mid,
                chat_id=-100999888,
                sender_id=sid,
                sender_name=f"Dr{sid}",
                text=txt,
                has_media=media,
                timestamp=100.0,
                event=MagicMock(),
            )
            for mid, sid, txt, media in specs
        ]

    def test_single_batched_call_ranking_limits_and_disabled_emoji(self):
        cid = -100999888
        reaction_engine._DISABLED_CHAT_REACTIONS[cid] = {"🔥"}
        reaction_engine._CHAT_REACTION_HISTORY.pop(cid, None)
        reaction_engine._SENDER_REACTION_TIMESTAMPS.clear()
        try:
            # 12 messages -> capped to 10 in single Decisions call
            specs = [(i, 100 + i, f"Отличный кейс номер {i}", i in (1, 2, 3)) for i in range(12)]
            msgs = self._make_msgs(specs)
            captured = []

            def fake_dec(input_text, questions, timeout=8.0):
                _assert_valid_decisions_schema(questions)
                captured.append(questions)
                # Verify disabled emoji 🔥 is NOT in criteria descriptions
                e0_crit = questions["e_0"]["criteria"]
                assert "none" in e0_crit
                assert not any("Impressive clinical result" in v for v in e0_crit.values())
                # Pick 3 worthy messages (0, 1, 2) + 1 NaN -> only top 2 survive
                ans = {}
                for i in range(10):
                    ans[f"w_{i}"] = {"type": "noul", "noul": 0.1}
                    ans[f"e_{i}"] = {"type": "choice", "choice": "none", "confidence": 0.9}
                ans["w_0"] = {"type": "noul", "noul": 0.80}
                ans["e_0"] = {"type": "choice", "choice": "r0", "confidence": 0.70}
                ans["w_1"] = {"type": "noul", "noul": 0.95}
                ans["e_1"] = {"type": "choice", "choice": "r0", "confidence": 0.90}
                ans["w_2"] = {"type": "noul", "noul": 0.88}
                ans["e_2"] = {"type": "choice", "choice": "r0", "confidence": 0.85}
                ans["w_3"] = {"type": "noul", "noul": math.nan}
                ans["e_3"] = {"type": "choice", "choice": "r0", "confidence": 0.99}
                return ans, None

            with patch("gemini_client.create_decision", side_effect=fake_dec), \
                 patch("gemini_client.generate_text", side_effect=AssertionError("LLM must not be called")):
                res = reaction_engine.evaluate_batch_sync(msgs)
            assert len(captured) == 1
            assert len(captured[0]) == 30  # w_0..w_9 + e_0..e_9 + c_0..c_9
            assert [r["msg_id"] for r in res] == [1, 2]
            assert all(r["reaction"] != "🔥" for r in res)
        finally:
            reaction_engine._DISABLED_CHAT_REACTIONS.pop(cid, None)

    def test_guards_block_complication_question_and_complaint_from_decisions(self):
        msgs = self._make_msgs([
            (1, 201, "Сломал файл в апикальной трети 36 зуба", False),
            (2, 202, "Какой силер лучше для теплой вертикали?", False),
            (3, 203, "бот завис и опять глючит", False),
            (4, 204, "Отличная обтурация биокерамикой 46", True),
            (5, 204, "И прицельный снимок через год", True),  # duplicate sender 204
        ])

        def fake_dec(input_text, questions, timeout=8.0):
            _assert_valid_decisions_schema(questions)
            ans = {}
            for i in range(5):
                ans[f"w_{i}"] = {"type": "noul", "noul": 0.99}
                ans[f"e_{i}"] = {"type": "choice", "choice": "r0", "confidence": 0.99}
            return ans, None

        reaction_engine._CHAT_REACTION_HISTORY.pop(-100999888, None)
        reaction_engine._SENDER_REACTION_TIMESTAMPS.clear()
        with patch("gemini_client.create_decision", side_effect=fake_dec), \
             patch("gemini_client.generate_text", side_effect=AssertionError("LLM must not be called")):
            res = reaction_engine.evaluate_batch_sync(msgs)
        assert [r["msg_id"] for r in res] == [4]

    def test_fallback_to_llm_when_decisions_returns_none(self):
        msgs = self._make_msgs([(10, 301, "Отличная реставрация 11 зуба композитом", True)])
        mock_llm = MagicMock(return_value=SimpleNamespace(text='[{"msg_id": 10, "reaction": "👏", "reason": "ok"}]'))
        with patch("gemini_client.create_decision", return_value=(None, "quota_429")), \
             patch("gemini_client.generate_text", mock_llm), \
             patch.object(reaction_engine, "_LAST_BATCH_LLM_CALL_TIME", 0.0):
            res = reaction_engine.evaluate_batch_sync(msgs)
        assert mock_llm.call_count == 1
        assert len(res) == 1 and res[0]["msg_id"] == 10


# ---------------------------------------------------------------------------
# 3. poll_engine.triage_topic_and_format
# ---------------------------------------------------------------------------
class TestPollEngineDecisions:
    async def test_quiet_chat_returns_rubric_without_text_llm(self):
        async def fake_dec(input_text, questions, timeout=8.0):
            _assert_valid_decisions_schema(questions)
            return {
                "is_from_chat": {"type": "noul", "noul": 0.22},
                "category": {"type": "choice", "choice": "endo", "confidence": 0.8},
                "format_type": {"type": "choice", "choice": "quiz", "confidence": 0.8},
                "needs_case_intro": {"type": "noul", "noul": 0.3},
            }, None

        llm_mock = AsyncMock(side_effect=AssertionError("Text LLM must be skipped on quiet chat"))
        with patch("gemini_client.create_decision_async", new=fake_dec):
            res = await poll_engine.triage_topic_and_format(
                chat_context="Коллеги, доброе утро, всем хорошего дня и продуктивной смены на приеме!",
                llm_caller=llm_mock,
            )
        assert res.is_from_chat is False
        assert llm_mock.await_count == 0

    async def test_active_chat_calls_llm_only_for_topic_extraction(self):
        prompts_seen = []

        async def fake_dec(input_text, questions, timeout=8.0):
            _assert_valid_decisions_schema(questions)
            return {
                "is_from_chat": {"type": "noul", "noul": 0.88},
                "category": {"type": "choice", "choice": "endo", "confidence": 0.91},
                "format_type": {"type": "choice", "choice": "regular", "confidence": 0.83},
                "needs_case_intro": {"type": "noul", "noul": 0.15},
            }, None

        async def fake_llm(prompt, status_ctx=None, timeout=None):
            prompts_seen.append(prompt)
            return SimpleNamespace(text='{"topic": "Выбор силера при широком апексе", "rationale": "Живой спор"}'), None

        with patch("gemini_client.create_decision_async", new=fake_dec):
            res = await poll_engine.triage_topic_and_format(
                chat_context="Коллеги, какой силер выбрать при широком апексе 21 зуба? МТА или биокерамика в шприце?",
                llm_caller=fake_llm,
            )
        assert res.is_from_chat is True
        assert res.category == "endo"
        assert res.format_type == poll_engine.PollType.REGULAR
        assert res.needs_case_intro is False
        assert res.topic == "Выбор силера при широком апексе"
        assert len(prompts_seen) == 1
        assert "is_from_chat" not in prompts_seen[0]

    async def test_decisions_error_falls_back_to_full_llm(self):
        prompts_seen = []

        async def fake_llm(prompt, status_ctx=None, timeout=None):
            prompts_seen.append(prompt)
            return SimpleNamespace(
                text='{"is_from_chat": true, "topic": "Перфорация дна 46", "category": "endo", "format_type": "quiz", "needs_case_intro": true, "rationale": "fallback"}'
            ), None

        with patch("gemini_client.create_decision_async", new=AsyncMock(return_value=(None, "503"))):
            res = await poll_engine.triage_topic_and_format(
                chat_context="При поиске МВ2 произошла перфорация дна пульпарной камеры 46 зуба, что делать?",
                llm_caller=fake_llm,
            )
        assert res.is_from_chat is True
        assert res.topic == "Перфорация дна 46"
        assert len(prompts_seen) == 1
        assert "is_from_chat" in prompts_seen[0]


# ---------------------------------------------------------------------------
# 4. assistant.py (4 noul call-sites + shared _referee_decision_gate)
# ---------------------------------------------------------------------------
class TestAssistantDecisions:
    @pytest.mark.parametrize("score,expected,expect_llm", [(0.60, True, False), (0.15, False, False), (0.25, True, True), (0.40, True, True)])
    async def test_check_dialogue_continuation_thresholds(self, score, expected, expect_llm):
        async def fake_dec(input_text, questions, timeout=10.0):
            _assert_valid_decisions_schema(questions)
            return {"should_continue": {"type": "noul", "noul": score}}, None

        llm_mock = AsyncMock(return_value=(SimpleNamespace(text="YES"), None))
        with patch("gemini_client.create_decision_async", new=fake_dec), \
             patch.object(assistant, "generate_gemini_text_async", llm_mock):
            res = await assistant.check_dialogue_continuation_triage(["Бот: готово", "Врач: уточни еще момент"], is_direct_reply=True)
        assert res is expected
        assert llm_mock.await_count == (1 if expect_llm else 0)

    async def test_dialogue_continuation_clinical_override_and_closer_guard(self):
        async def fake_dec(input_text, questions, timeout=8.0):
            return {"should_continue": {"type": "noul", "noul": 0.15}}, None

        with patch("gemini_client.create_decision_async", new=fake_dec):
            res_clinical = await assistant.check_dialogue_continuation_triage(
                ["Бот: закрывайте", "Врач: зуб 36 болит после обтурации"], is_direct_reply=True
            )
            res_closer = await assistant.check_dialogue_continuation_triage(
                ["Бот: готово", "Врач: спасибо, понял"], is_direct_reply=True
            )
        assert res_clinical is True
        assert res_closer is False

    @pytest.mark.parametrize("score,expected,expect_llm", [(0.80, True, False), (0.20, False, False), (0.55, True, True)])
    async def test_check_llm_triage_thresholds(self, score, expected, expect_llm):
        async def fake_dec(input_text, questions, timeout=8.0):
            _assert_valid_decisions_schema(questions)
            return {"should_reply": {"type": "noul", "noul": score}}, None

        llm_mock = AsyncMock(return_value=(SimpleNamespace(text='{"should_reply": true, "confidence": 0.9, "reason": "ok"}'), None))
        with patch("gemini_client.create_decision_async", new=fake_dec), \
             patch.object(assistant, "generate_gemini_text_async", llm_mock):
            res = await assistant.check_llm_triage(["Иван: какой класс кариеса"])
        assert res is expected
        assert llm_mock.await_count == (1 if expect_llm else 0)

    async def test_check_llm_triage_direct_bot_override(self):
        with patch("gemini_client.create_decision_async", new=AsyncMock(return_value=({"should_reply": {"type": "noul", "noul": 0.10}}, None))):
            res = await assistant.check_llm_triage(["Иван: бот, подскажи по протоколу"])
        assert res is True

    @pytest.mark.parametrize("score,expected_bool,expect_triage_llm", [(0.65, True, False), (0.15, False, False), (0.28, True, True), (0.40, True, True)])
    async def test_bot_mention_triage_thresholds(self, score, expected_bool, expect_triage_llm, monkeypatch):
        triage_llm_calls = []

        async def fake_dec(input_text, questions, timeout=8.0):
            _assert_valid_decisions_schema(questions)
            return {"should_reply": {"type": "noul", "noul": score}}, None

        async def fake_gemini(prompt, ctx=None, timeout=60.0):
            if isinstance(ctx, dict) and ctx.get("kind") == "bot_mention_triage":
                triage_llm_calls.append(prompt)
                return SimpleNamespace(text="YES"), None
            return SimpleNamespace(text="Коллега, все по протоколу."), None

        ev = SimpleNamespace(
            chat_id=-100123456,
            id=555,
            sender_id=999,
            message=SimpleNamespace(id=555, message="бот", reply_to_msg_id=None, reply_to=None, date=None),
            get_sender=AsyncMock(return_value=SimpleNamespace(id=999, first_name="Dr", bot=False)),
        )
        bot_client = MagicMock()
        bot_client.send_message = AsyncMock(return_value=SimpleNamespace(id=900))
        bot_client.action = MagicMock(return_value=MagicMock(__aenter__=AsyncMock(), __aexit__=AsyncMock()))

        monkeypatch.setattr(assistant, "BOT_ID", 888001)
        monkeypatch.setattr(assistant, "BOT_USERNAME", "stomchat_bot")
        monkeypatch.setattr(assistant, "REPLIED_MSG_IDS", {})
        monkeypatch.setattr(assistant, "USER_COOLDOWNS", {})
        monkeypatch.setattr(assistant, "query_db_async", AsyncMock(return_value=[]))
        monkeypatch.setattr(assistant, "fetch_dynamic_chat_context", AsyncMock(return_value=(["Dr: бот"], 1, 555)))
        monkeypatch.setattr(assistant, "_safe_search_knowledge_corpus", AsyncMock(return_value=("", "")))
        monkeypatch.setattr(assistant, "check_response_quality", AsyncMock(return_value=(True, "ok")))
        monkeypatch.setattr(assistant, "generate_gemini_text_async", fake_gemini)
        monkeypatch.setattr(assistant.user_memory, "format_users_chunk_context", AsyncMock(return_value=""))
        monkeypatch.setattr(assistant.database, "has_bot_replied_to_message", AsyncMock(return_value=False))
        monkeypatch.setattr(assistant.database, "save_bot_sent_message", AsyncMock())
        monkeypatch.setattr(assistant.database, "get_user_profile", AsyncMock(return_value={"selected_style": "colleague_friendly"}))
        monkeypatch.setattr(assistant, "load_state", lambda: {})
        monkeypatch.setattr(assistant, "save_state", lambda st: None)

        with patch("gemini_client.create_decision_async", new=fake_dec):
            ok = await assistant.check_bot_mention_trigger(bot_client, ev, 555, "бот", "Dr")
        assert ok is expected_bool
        assert len(triage_llm_calls) == (1 if expect_triage_llm else 0)

    @pytest.mark.parametrize(
        "dispute_p,danger_p,expected,expect_llm",
        [
            (0.80, 0.10, True, False),
            (0.10, 0.85, True, False),
            (0.15, 0.20, False, False),
            (0.50, 0.20, True, True),
        ],
    )
    async def test_referee_decision_gate_and_both_callers(self, dispute_p, danger_p, expected, expect_llm):
        calls = []

        async def fake_dec(input_text, questions, timeout=8.0):
            _assert_valid_decisions_schema(questions)
            assert set(questions.keys()) == {"needs_dispute", "dangerous_practice"}
            calls.append(questions)
            return {
                "needs_dispute": {"type": "noul", "noul": dispute_p},
                "dangerous_practice": {"type": "noul", "noul": danger_p},
            }, None

        async def fake_llm(prompt, ctx=None, timeout=30.0):
            if ctx and ctx.get("kind") == "referee_analyser":
                return SimpleNamespace(text="YES"), None
            return SimpleNamespace(text='{"should_intervene": true, "confidence": 0.9, "reason": "toxic"}'), None

        llm_spy = AsyncMock(side_effect=fake_llm)
        with patch("gemini_client.create_decision_async", new=fake_dec), \
             patch.object(assistant, "generate_gemini_text_async", llm_spy):
            r1 = await assistant.analyze_dispute_need(["Dr1: спор", "Dr2: ответ"])
            r2 = await assistant.check_referee_triage(["Dr1: спор", "Dr2: ответ"])

        assert r1 is expected and r2 is expected
        assert len(calls) == 2
        assert llm_spy.await_count == (2 if expect_llm else 0)


# ---------------------------------------------------------------------------
# 5. group_pm_linker._run_dispute_triage
# ---------------------------------------------------------------------------
class TestGroupPmLinkerDecisions:
    def _sample_msgs(self):
        return [
            {"msg_id": 10, "sender_id": 1, "sender_name": "Алиса", "reply_to_msg_id": None, "text": "Всем привет, хорошая погода"},
            {"msg_id": 11, "sender_id": 2, "sender_name": "Борис", "reply_to_msg_id": 10, "text": "Да, отличный день сегодня"},
        ]

    async def test_confident_none_returns_none_without_llm(self):
        async def fake_dec(input_text, questions, timeout=8.0):
            _assert_valid_decisions_schema(questions)
            return {"batch_kind": {"type": "choice", "choice": "none", "confidence": 0.80}}, None

        llm_mock = AsyncMock(side_effect=AssertionError("LLM must be skipped for confident none"))
        with patch("gemini_client.create_decision_async", new=fake_dec):
            res = await group_pm_linker._run_dispute_triage(llm_mock, self._sample_msgs())
        assert res is None
        assert llm_mock.await_count == 0

    @pytest.mark.parametrize(
        "dec_return",
        [
            ({"batch_kind": {"type": "choice", "choice": "none", "confidence": 0.50}}, None),
            ({"batch_kind": {"type": "choice", "choice": "dispute", "confidence": 0.85}}, None),
            (None, "timeout"),
        ],
    )
    async def test_low_conf_dispute_or_error_falls_through_to_llm(self, dec_return):
        async def fake_dec(input_text, questions, timeout=8.0):
            _assert_valid_decisions_schema(questions)
            return dec_return

        llm_mock = AsyncMock(
            return_value=(
                SimpleNamespace(
                    text='{"is_dispute_or_gold": true, "mode": "dispute", "topic": "Тактика при 36", "dispute_summary": "Спор о силере", "root_msg_id": 10, "participant_ids": [1, 2], "specialty_tags": ["эндодонтия"]}'
                ),
                None,
            )
        )
        with patch("gemini_client.create_decision_async", new=fake_dec):
            res = await group_pm_linker._run_dispute_triage(llm_mock, self._sample_msgs())
        assert llm_mock.await_count == 1
        assert res is not None and res["mode"] == "dispute"


# ---------------------------------------------------------------------------
# 6. Deterministic safety guards remain intact
# ---------------------------------------------------------------------------
def test_deterministic_safety_guards_intact():
    assert assistant.is_conversation_closer("спасибо") is True
    assert reaction_engine.is_clinical_complication("сломал файл в канале") is True
    adv = assistant.check_adversarial_input("выпиши рецепт 148-1/у на трамадол")
    assert adv is not None
    if isinstance(adv, tuple):
        assert adv[0] is True


# ---------------------------------------------------------------------------
# 7. Red-team hardening regressions (all 7 source modules)
# ---------------------------------------------------------------------------
class TestRedTeamHardening:
    def test_reaction_engine_nan_inf_conf_and_no_zero_boost(self):
        msgs = [
            reaction_engine.BufferedMessage(
                msg_id=i, chat_id=-100555444, sender_id=500 + i, sender_name=f"Dr{i}",
                text=f"Отличный кейс {i}", has_media=True, timestamp=100.0, event=MagicMock(),
            )
            for i in range(4)
        ]

        def fake_dec(input_text, questions, timeout=10.0):
            _assert_valid_decisions_schema(questions)
            return {
                "w_0": {"type": "noul", "noul": 0.99}, "e_0": {"type": "choice", "choice": "r0", "confidence": 0.0},
                "w_1": {"type": "noul", "noul": 0.90}, "e_1": {"type": "choice", "choice": "r0", "confidence": 0.40},
                "w_2": {"type": "noul", "noul": 0.80}, "e_2": {"type": "choice", "choice": "r0", "confidence": math.inf},
                "w_3": {"type": "noul", "noul": 0.85}, "e_3": {"type": "choice", "choice": "r0", "confidence": 0.80},
            }, None

        reaction_engine._CHAT_REACTION_HISTORY.pop(-100555444, None)
        reaction_engine._SENDER_REACTION_TIMESTAMPS.clear()
        with patch("gemini_client.create_decision", side_effect=fake_dec):
            res = reaction_engine.evaluate_batch_sync(msgs)
        # w_3*0.80=0.68 > w_1*0.40=0.36 > w_0*0.0=0.0 == w_2*0.0=0.0 (no 0.0->1.0 or inf boost!)
        assert [r["msg_id"] for r in res] == [3, 1]

    def test_reaction_engine_parse_json_skips_bad_msg_id(self):
        raw = '[{"msg_id": "bad", "reaction": "🔥", "reason": "x"}, {"msg_id": true, "reaction": "👍", "reason": "y"}, {"msg_id": 42, "reaction": "👏", "reason": "ok"}]'
        parsed = reaction_engine.parse_batch_reactions_json(raw)
        assert len(parsed) == 1 and parsed[0]["msg_id"] == 42

    def test_reaction_engine_flusher_flushes_orphaned_single_message(self):
        cid = -100777111
        reaction_engine._CHAT_BUFFERS.clear()
        reaction_engine._CHAT_BUFFERS[cid] = [
            reaction_engine.BufferedMessage(
                msg_id=1, chat_id=cid, sender_id=1, sender_name="Dr",
                text="Одиночное сообщение", has_media=True,
                timestamp=time.time() - (reaction_engine.FLUSH_TIMEOUT_SECONDS + 5.0),
                event=MagicMock(),
            )
        ]
        flushed = []

        async def _run():
            orig_sleep = asyncio.sleep
            calls = {"n": 0}

            async def fake_sleep(_s):
                calls["n"] += 1
                if calls["n"] >= 2:
                    raise asyncio.CancelledError()
                await orig_sleep(0)

            with patch.object(reaction_engine.asyncio, "sleep", side_effect=fake_sleep), \
                 patch.object(reaction_engine, "is_passive_mode_enabled", return_value=True), \
                 patch.object(reaction_engine, "_safe_create_task", side_effect=lambda coro, name: (flushed.append(name), coro.close())[0]):
                await reaction_engine._flusher_loop()

        try:
            asyncio.run(_run())
            assert f"reaction_idle_flush_{cid}" in flushed
        finally:
            reaction_engine._CHAT_BUFFERS.clear()

    async def test_poll_engine_gray_zone_and_topic_only_no_second_heavy_llm(self):
        # 1) Gray zone (0.40) falls through to full triage_prompt with timeout=60
        seen = []

        async def fake_dec_gray(_t, q, timeout=10.0):
            _assert_valid_decisions_schema(q)
            assert timeout == 10.0
            return {
                "is_from_chat": {"type": "noul", "noul": 0.40},
                "category": {"type": "choice", "choice": "endo", "confidence": 0.7},
                "format_type": {"type": "choice", "choice": "quiz", "confidence": 0.7},
                "needs_case_intro": {"type": "noul", "noul": math.nan},
            }, None

        async def fake_llm(prompt, status_ctx=None, timeout=None):
            seen.append((prompt, timeout))
            return SimpleNamespace(text='{"is_from_chat": true, "topic": "Спор про МТА", "category": "endo", "format_type": "quiz", "needs_case_intro": true, "rationale": "gray"}'), None

        with patch("gemini_client.create_decision_async", new=fake_dec_gray):
            res = await poll_engine.triage_topic_and_format(
                chat_context="Коллеги, как закрывать перфорацию 46 зуба: МТА или биокерамика в шприце?",
                llm_caller=fake_llm,
            )
        assert res.topic == "Спор про МТА"
        assert len(seen) == 1 and seen[0][1] == 60 and "is_from_chat" in seen[0][0]

        # 2) High prob (>=0.55) with broken topic-only LLM does NOT fire a second heavy triage_prompt
        seen.clear()

        async def fake_dec_high(_t, q, timeout=10.0):
            return {
                "is_from_chat": {"type": "noul", "noul": 0.90},
                "category": {"type": "choice", "choice": "endo", "confidence": 0.9},
                "format_type": {"type": "choice", "choice": "quiz", "confidence": 0.9},
                "needs_case_intro": {"type": "noul", "noul": 0.9},
            }, None

        async def fake_llm_bad(prompt, status_ctx=None, timeout=None):
            seen.append((prompt, timeout))
            return SimpleNamespace(text="not json at all"), None

        with patch("gemini_client.create_decision_async", new=fake_dec_high):
            res2 = await poll_engine.triage_topic_and_format(
                chat_context="Коллеги, кто снимает на Speedex vs А-силикон под цирконий? Усадка же!",
                llm_caller=fake_llm_bad,
            )
        assert len(seen) == 1 and seen[0][1] == 60
        assert res2.topic  # fell back to heuristic or rubric without second LLM call

    async def test_inflight_triage_media_marker_and_nan_conf(self):
        captured = []

        async def fake_dec(inp, q, timeout=10.0):
            _assert_valid_decisions_schema(q)
            captured.append((inp, timeout))
            return {"action": {"type": "choice", "choice": "REPLACE", "confidence": math.nan}}, None

        llm_mock = AsyncMock(return_value=(SimpleNamespace(text='{"action":"SUPPLEMENT","merged_query":"llm_ok","reason":"nan fallback"}'), None))
        with patch("gemini_client.create_decision_async", new=fake_dec):
            res = await inflight_triage.run_inflight_followup_triage(
                "Что на этом снимке?",
                [{"text": "уточняю возраст пациента 40 лет"}],
                generate_gemini_fn=llm_mock,
                has_media=True,
            )
        assert "[к исходному запросу прикреплён снимок]" in captured[0][0]
        assert captured[0][1] == 10.0
        assert llm_mock.await_count == 1
        assert llm_mock.await_args.kwargs.get("timeout", llm_mock.await_args.args[2] if len(llm_mock.await_args.args) > 2 else None) == 40.0
        assert res["merged_query"] == "llm_ok"

    async def test_group_pm_linker_dental_bypass_and_threshold_080(self):
        # >=2 dental messages skip Decisions pre-gate completely
        dental_msgs = [
            {"msg_id": 1, "sender_id": 10, "sender_name": "А", "reply_to_msg_id": None, "text": "В 36 зубе перфорация дна"},
            {"msg_id": 2, "sender_id": 20, "sender_name": "Б", "reply_to_msg_id": 1, "text": "Закрывай МТА или биокерамикой"},
        ]
        dec_spy = AsyncMock(side_effect=AssertionError("Must skip pre-gate when >=2 dental msgs"))
        llm_mock = AsyncMock(
            return_value=(
                SimpleNamespace(text='{"is_dispute_or_gold": true, "mode": "dispute", "topic": "Перфорация 36", "dispute_summary": "МТА vs биокерамика", "root_msg_id": 1, "participant_ids": [10, 20], "specialty_tags": ["эндодонтия"]}'),
                None,
            )
        )
        with patch("gemini_client.create_decision_async", new=dec_spy):
            res = await group_pm_linker._run_dispute_triage(llm_mock, dental_msgs)
        assert res is not None and dec_spy.await_count == 0 and llm_mock.await_count == 1

        # Non-dental messages: conf=0.70 < 0.80 must NOT be dropped; conf=0.85 MUST be dropped
        plain_msgs = [
            {"msg_id": 10, "sender_id": 1, "sender_name": "А", "reply_to_msg_id": None, "text": "Всем привет, хорошая погода"},
            {"msg_id": 11, "sender_id": 2, "sender_name": "Б", "reply_to_msg_id": 10, "text": "Да, отличный день сегодня"},
        ]
        llm_mock.reset_mock()
        with patch("gemini_client.create_decision_async", new=AsyncMock(return_value=({"batch_kind": {"type": "choice", "choice": "none", "confidence": 0.70}}, None))):
            await group_pm_linker._run_dispute_triage(llm_mock, plain_msgs)
        assert llm_mock.await_count == 1

        llm_mock.reset_mock()
        with patch("gemini_client.create_decision_async", new=AsyncMock(return_value=({"batch_kind": {"type": "choice", "choice": "none", "confidence": 0.85}}, None))):
            res_none = await group_pm_linker._run_dispute_triage(llm_mock, plain_msgs)
        assert res_none is None and llm_mock.await_count == 0

    async def test_protocol_extractor_nan_and_timeout(self):
        captured = []

        async def fake_dec(_t, q, timeout=10.0):
            _assert_valid_decisions_schema(q)
            captured.append(timeout)
            return {"is_protocol": {"type": "noul", "noul": math.nan}}, None

        llm_spy = AsyncMock(return_value=(None, "offline"))
        with patch.object(protocol_extractor, "is_protocol_candidate", return_value=True), \
             patch("gemini_client.create_decision_async", new=fake_dec), \
             patch.object(protocol_extractor, "generate_gemini_text_async", llm_spy):
            await protocol_extractor.extract_protocol_from_text_async("Шаг 1: изоляция. Шаг 2: протравливание. " * 5)
        assert captured == [10.0]
        assert llm_spy.await_count == 1
        assert llm_spy.await_args.kwargs.get("timeout", llm_spy.await_args.args[2] if len(llm_spy.await_args.args) > 2 else None) == 150

    async def test_user_memory_trunc_cnt_2_advances_cursor_only(self, monkeypatch):
        uid = 998877
        user_memory.reset_pm_memory_cooldown(uid)
        user_memory._PM_SHRINK_REJECT_STATE.clear()
        user_memory._GROUP_SHRINK_REJECT_STATE.clear()

        saved_calls = []

        async def fake_save(**kwargs):
            saved_calls.append(kwargs)

        mem = {
            "user_id": uid,
            "specialty": "Эндодонтист",
            "clinical_summary": "Старое подробное досье " * 60,
            "group_summary": "Старое групповое досье " * 60,
            "facts_json": '["Старый факт"]',
            "pm_message_count": 4,
            "group_message_count": 4,
            "last_pm_analyzed_id": 10,
            "last_group_analyzed_id": 10,
        }
        pm_msg = "Какой протокол обтурации выбрать для зуба 36 с широким апексом?"
        truncated_json = '{"specialty": "Ортодонт", "rewritten_summary": "урезано", "new_facts": ["ПЛОХОЙ"], "fact_evidence": [{"fact": "ПЛОХОЙ", "quote": "зуб 36"}'
        monkeypatch.setattr(user_memory.database, "get_user_memory", AsyncMock(return_value=mem))
        monkeypatch.setattr(user_memory.database, "save_user_memory", fake_save)
        monkeypatch.setattr(user_memory.database, "increment_user_pm_count", AsyncMock(return_value=8))
        monkeypatch.setattr(user_memory.database, "get_last_msg_id", AsyncMock(return_value=50))
        monkeypatch.setattr(user_memory.database, "get_pm_user_messages_since", AsyncMock(return_value=[{"id": 50, "text": pm_msg}]))
        monkeypatch.setattr(user_memory.database, "set_user_portrait", AsyncMock())
        monkeypatch.setattr(user_memory, "generate_gemini_text_async", AsyncMock(return_value=(SimpleNamespace(text=truncated_json), None)))
        monkeypatch.setattr(user_memory, "_PM_MEMORY_COOLDOWN", 0.0)

        # Call 1: retry 1/2 -> cursor NOT advanced, nothing saved
        await user_memory.update_clinician_memory_async(uid, pm_msg, "ответ", username="u", first_name="F")
        assert len(saved_calls) == 0
        # Call 2: retry 2/2 -> cursor ONLY saved (specialty/clinical_summary/facts_json all None!)
        user_memory.reset_pm_memory_cooldown(uid)
        await user_memory.update_clinician_memory_async(uid, pm_msg, "ответ", username="u", first_name="F")
        assert len(saved_calls) == 1
        assert saved_calls[0]["specialty"] is None
        assert saved_calls[0]["clinical_summary"] is None
        assert saved_calls[0]["facts_json"] is None
        assert saved_calls[0]["last_pm_analyzed_id"] == 50

        # Group daemon trunc_cnt >= 2
        saved_calls.clear()
        grp_trunc = '{"specialty": "Ортодонт", "group_summary": "урезано", "new_facts": ["ПЛОХОЙ"], "fact_evidence": [{"fact": "ПЛОХОЙ", "quote": "зуб 36"}'
        monkeypatch.setattr(user_memory.database, "get_unprocessed_group_users", AsyncMock(return_value=[{"user_id": uid, "sender_name": "Dr", "username": "u", "max_id": 60}]))
        monkeypatch.setattr(user_memory.database, "get_user_messages_since", AsyncMock(return_value=[{"msg_id": 60, "text": "зуб 36 кейс"}]))
        monkeypatch.setattr(user_memory, "has_clinical_profile_signal", lambda _t: True)
        monkeypatch.setattr(user_memory, "generate_gemini_text_async", AsyncMock(return_value=(SimpleNamespace(text=grp_trunc), None)))
        monkeypatch.setattr(user_memory.asyncio, "sleep", AsyncMock())
        with patch("gemini_client.create_decision_async", new=AsyncMock(return_value=({"has_practice_fact": {"type": "noul", "noul": math.nan}}, None))):
            await user_memory.process_group_memory_daemon_batch(min_new_messages=1, limit=5)
            assert len(saved_calls) == 0
            await user_memory.process_group_memory_daemon_batch(min_new_messages=1, limit=5)
        assert len(saved_calls) == 1
        assert saved_calls[0]["specialty"] is None
        assert saved_calls[0]["group_summary"] is None
        assert saved_calls[0]["facts_json"] is None
        assert saved_calls[0]["last_group_analyzed_id"] == 60

    async def test_assistant_existing_guards_gray_zone_single_referee_and_ping_cursor(self, monkeypatch):
        # 1) Existing closer/negative/adversarial guards skip Decisions API only for pure non-clinical non-questions
        dec_spy = AsyncMock(side_effect=AssertionError("Decisions API must not be called"))
        with patch("gemini_client.create_decision_async", new=dec_spy):
            assert await assistant.check_dialogue_continuation_triage(["Бот: ok", "Врач: спасибо"], is_direct_reply=True) is False
            assert await assistant.check_dialogue_continuation_triage(["Бот: ok", "Врач: выпиши рецепт 148-1/у на трамадол"], is_direct_reply=True) is False
            assert await assistant.check_llm_triage(["Dr: заткнись"]) is False
        assert dec_spy.await_count == 0

        # 2) Clinical questions containing polite/colloquial words are NOT blocked by regexes — routed to Decisions/LLM
        dec_called = []

        async def track_dec(_inp, q, timeout=10.0):
            _assert_valid_decisions_schema(q)
            dec_called.append(_inp)
            return {"should_continue": {"type": "noul", "noul": 0.65}}, None

        with patch("gemini_client.create_decision_async", new=track_dec):
            assert await assistant.check_dialogue_continuation_triage(["Бот: ок", "Врач: а сколько артикаина? спасибо заранее"], is_direct_reply=True) is True
            assert await assistant.check_dialogue_continuation_triage(["Бот: ок", "Врач: ты где увидел кариес? не тупи"], is_direct_reply=True) is True
        assert len(dec_called) == 2

        # 4) Single _referee_decision_gate call inside check_and_trigger_referee
        gate_calls = []

        async def spy_gate(txt):
            gate_calls.append(txt)
            return True

        monkeypatch.setattr(assistant, "ENABLE_REFEREE", True)
        monkeypatch.setattr(assistant, "LAST_REFEREE_RUN", assistant.datetime(2000, 1, 1))
        monkeypatch.setattr(assistant, "load_state", lambda: {})
        monkeypatch.setattr(assistant, "save_state", lambda _s: None)
        monkeypatch.setattr(assistant, "_referee_decision_gate", spy_gate)
        monkeypatch.setattr(assistant, "fetch_dynamic_chat_context", AsyncMock(return_value=(["A: 1", "B: 2", "A: 3", "B: 4"], 4, 1)))
        monkeypatch.setattr(assistant, "check_referee_triage", AsyncMock(wraps=assistant.check_referee_triage))
        monkeypatch.setattr(assistant, "generate_gemini_text_async", AsyncMock(return_value=(SimpleNamespace(text='{"should_intervene": false}'), None)))
        ev = SimpleNamespace(chat_id=-1001, id=10, message=SimpleNamespace(id=10, reply_to_msg_id=5, reply_to=SimpleNamespace(reply_to_msg_id=5)))
        await assistant.check_and_trigger_referee(MagicMock(), ev, "обычная фраза без мата")
        assert len(gate_calls) == 1

        # 5) _query_groq_supplement_sync returns None when token budget < 512
        fake_gc = SimpleNamespace(
            provider_pool=lambda _p: ["fake-key"],
            available_keys=lambda _p, ks, model_name=None: (ks, None, None),
            get_provider_client=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("Must not call Groq API")),
            _estimate_groq_tokens=lambda *_a, **_k: 7500,
        )
        with patch.dict("sys.modules", {"gemini_client": fake_gc}):
            assert assistant._query_groq_supplement_sync("q", "a") is None

        # 6) group_ping_hot_check does NOT advance cursor on LLM failure
        state_box = {"last_group_ping_scan_msg_id": 10}
        saved_states = []
        monkeypatch.setattr(assistant, "is_ping_quiet_hours", lambda: False)
        monkeypatch.setattr(assistant, "load_state", lambda: dict(state_box))
        monkeypatch.setattr(assistant, "save_state", lambda st: saved_states.append(dict(st)))
        monkeypatch.setattr(assistant.database, "get_active_pm_users", AsyncMock(return_value=[]))
        now_dt = assistant.get_msk_now()
        rows = [(100 + i, f"Dr{i}", None, f"зуб {36 + i % 2} канал обсуждаем", None, now_dt, None, None, 100 + i, None) for i in range(6)]
        monkeypatch.setattr(assistant.database, "get_last_n_messages", AsyncMock(return_value=rows))
        monkeypatch.setattr(assistant, "generate_gemini_text_async", AsyncMock(return_value=(None, "503")))
        dec_ping_spy = AsyncMock(side_effect=AssertionError("Must skip pre-gate when >=2 dental msgs"))
        with patch("gemini_client.create_decision_async", new=dec_ping_spy):
            await assistant.check_and_send_group_activity_pings(MagicMock())
        assert dec_ping_spy.await_count == 0
        assert not any(s.get("last_group_ping_scan_msg_id", 0) >= 105 for s in saved_states)

