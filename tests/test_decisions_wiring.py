# -*- coding: utf-8 -*-
"""Mocked unit tests for Google Decisions API wiring across the 5 triage/classifier call-sites.

Zero live Gemini API / network calls; validates OpenAPI schema (true_description/false_description,
NO yes/no keys in criteria), thresholds, gray-zone fallbacks, error fallbacks, and deterministic guards.
"""

from __future__ import annotations

import math
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import assistant
import gemini_client
import group_pm_linker
import inflight_triage
import poll_engine
import reaction_engine


def _assert_valid_decisions_schema(questions: dict) -> None:
    """Enforce verified Google Decisions API OpenAPI schema invariants."""
    assert isinstance(questions, dict) and questions, "questions must be a non-empty dict"
    for qid, q in questions.items():
        assert isinstance(qid, str) and qid.isascii(), f"Non-ASCII question key: {qid!r}"
        qtype = q.get("type")
        assert qtype in ("noul", "choice", "score"), f"Unsupported question type: {qtype!r}"
        assert isinstance(q.get("instructions"), str) and q["instructions"].strip()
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
            assert len(captured[0]) == 20  # w_0..w_9 + e_0..e_9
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
    @pytest.mark.parametrize("score,expected,expect_llm", [(0.60, True, False), (0.20, False, False), (0.40, True, True)])
    async def test_check_dialogue_continuation_thresholds(self, score, expected, expect_llm):
        async def fake_dec(input_text, questions, timeout=8.0):
            _assert_valid_decisions_schema(questions)
            return {"should_continue": {"type": "noul", "noul": score}}, None

        llm_mock = AsyncMock(return_value=(SimpleNamespace(text="YES"), None))
        with patch("gemini_client.create_decision_async", new=fake_dec), \
             patch.object(assistant, "generate_gemini_text_async", llm_mock):
            res = await assistant.check_dialogue_continuation_triage(["Бот: готово", "Врач: спасибо"], is_direct_reply=True)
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

    @pytest.mark.parametrize("score,expected_bool,expect_triage_llm", [(0.65, True, False), (0.15, False, False), (0.40, True, True)])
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
