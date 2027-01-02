# -*- coding: utf-8 -*-
"""Unit tests for response_validator order, AgentRouter hang cap, Decisions observability,
stale banned_model_reasons pruning, and user_memory PII masking / anti-over-anchoring framing.

Zero live HTTP/LLM/DB calls; all state files redirected to tmp_path.
"""

from __future__ import annotations

import json
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import gemini_client as gc
import user_memory as um


def test_response_validator_promotes_3_flash_preview_before_3_6():
    # All working Gemini + Gemma 4 models lead response_validator; AgentRouter is cross-model fallback
    # (omitted when primary_provider=agentrouter), and Groq is strictly last-resort tail.
    with patch.object(gc, "provider_pool", side_effect=lambda p: ["k"] if p in ("agentrouter", "gemini", "groq") else []):
        val_ar_primary = gc.cascade_for_context({"kind": "response_validator", "primary_provider": "agentrouter"})
        val_gem_primary = gc.cascade_for_context({"kind": "response_validator", "primary_provider": "gemini"})
    expected_gem_head = [
        ("gemini-3-flash-preview", "gemini"),
        ("gemini-helium", "gemini"),
        ("gemini-3.8-flash", "gemini"),
        ("gemini-4-hydrogen", "gemini"),
        ("gemini-3.6-flash", "gemini"),
        ("gemini-3.5-flash-lite", "gemini"),
        ("gemini-3.1-flash-lite", "gemini"),
        ("gemma-4-31b-it", "gemini"),
        ("gemma-4-26b-a4b-it", "gemini"),
    ]
    assert val_ar_primary == expected_gem_head + [("openai/gpt-oss-120b", "groq")]
    assert val_gem_primary == expected_gem_head + [
        (gc.config.AGENTROUTER_MODEL or "deepseek-v4.1-flash", "agentrouter"),
        ("openai/gpt-oss-120b", "groq"),
    ]
    assert all(p != "agentrouter" for _, p in val_ar_primary)
    assert all("qwen" not in m.lower() for m, _ in val_ar_primary + val_gem_primary)

    # Vision keeps 3.5-flash-lite first and proven 3-flash-preview ahead of 3.6-flash, with zero Qwen
    vis = gc.cascade_for_context({"kind": "vision"})
    assert vis[0] == ("gemini-3.5-flash-lite", "gemini")
    assert ("gemini-3-flash-preview", "gemini") in vis
    assert ("gemini-3.6-flash", "gemini") in vis
    assert vis.index(("gemini-3-flash-preview", "gemini")) < vis.index(("gemini-3.6-flash", "gemini"))
    assert all("qwen" not in m.lower() for m, _ in vis)


def test_agentrouter_hang_cap_125s_with_live_fallback():
    clock_t = [0.0]

    class FakeClock:
        @staticmethod
        def monotonic():
            return clock_t[0]

        @staticmethod
        def time():
            return 1735000000.0 + clock_t[0]

        @staticmethod
        def sleep(s):
            clock_t[0] += float(s)

    seen = []

    class FakeComp:
        def __init__(self, key, timeout):
            self.key = key
            self.timeout = timeout

        def create(self, **kwargs):
            model = kwargs["model"]
            seen.append((model, round(self.timeout, 2), round(clock_t[0], 2)))
            if model == "deepseek-v4.1-flash":
                clock_t[0] += self.timeout
                raise TimeoutError("Request timed out.")
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="OK_FALLBACK"), finish_reason="stop")]
            )

    def fake_pool(provider):
        if provider == "agentrouter":
            return ["sk-ar-key-1", "sk-ar-key-2"]
        if provider == "gemini":
            return ["AIzaFakeKey1"]
        if provider == "groq":
            return ["gsk-fake-1"]
        return []

    with patch.object(gc, "time", FakeClock), \
         patch.object(gc, "provider_pool", side_effect=fake_pool), \
         patch.object(gc, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)), \
         patch.object(gc, "active_models", side_effect=lambda c: list(c)), \
         patch.object(gc, "note_key_failure", return_value="request_failed"), \
         patch.object(gc, "note_success"), \
         patch.object(gc, "_sleep_with_status", side_effect=lambda s, *a: FakeClock.sleep(s)), \
         patch.object(gc, "get_provider_client", side_effect=lambda p, k, timeout=None: SimpleNamespace(
             chat=SimpleNamespace(completions=FakeComp(k, timeout)), close=lambda: None
         )):
        res = gc.generate_text(
            "Сложный клинический вопрос",
            {"kind": "pm_chat", "thinking_level": "HIGH"},
            timeout=360.0,
        )

    assert res is not None and res.text == "OK_FALLBACK"
    usable_360, _ = gc._compute_usable_budget(360.0)
    expected_ar_cap = round(min(300.0, usable_360 * 0.72), 2)
    ar_calls = [t for m, t, _ in seen if m == "deepseek-v4.1-flash"]
    assert ar_calls == [expected_ar_cap], f"Expected single AgentRouter call capped at {expected_ar_cap}s, got {ar_calls}"
    # Fallback model starts with healthy remaining budget (>= 80s after AR cap + 2.5s pacing backoff)
    fb_start = next(start for m, _, start in seen if m != "deepseek-v4.1-flash")
    assert fb_start >= expected_ar_cap, f"Expected fallback start >= {expected_ar_cap}s, got {fb_start}"
    assert (usable_360 - fb_start) >= 80.0, f"Expected >= 80s left for fallback, got {usable_360 - fb_start:.1f}s"

    # Without live fallback keys, AgentRouter keeps full budget (not artificially capped at 125s)
    clock_t[0] = 0.0
    seen.clear()

    def ar_only_pool(provider):
        return ["sk-ar-key-1"] if provider == "agentrouter" else []

    class FakeOkComp:
        def __init__(self, key, timeout):
            self.timeout = timeout

        def create(self, **kwargs):
            seen.append((kwargs["model"], round(self.timeout, 2)))
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="OK_AR_ONLY"), finish_reason="stop")]
            )

    with patch.object(gc, "time", FakeClock), \
         patch.object(gc, "provider_pool", side_effect=ar_only_pool), \
         patch.object(gc, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)), \
         patch.object(gc, "active_models", side_effect=lambda c: list(c)), \
         patch.object(gc, "note_success"), \
         patch.object(gc, "get_provider_client", side_effect=lambda p, k, timeout=None: SimpleNamespace(
             chat=SimpleNamespace(completions=FakeOkComp(k, timeout)), close=lambda: None
         )):
        res_solo = gc.generate_text(
            "Сложный клинический вопрос",
            {"kind": "pm_chat", "thinking_level": "HIGH"},
            timeout=360.0,
        )

    assert res_solo is not None and res_solo.text == "OK_AR_ONLY"
    assert seen[0][0] == "deepseek-v4.1-flash" and seen[0][1] > 180.0

    # timeout=None preserves legacy contract (>=180s)
    seen.clear()
    with patch.object(gc, "provider_pool", side_effect=fake_pool), \
         patch.object(gc, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)), \
         patch.object(gc, "active_models", side_effect=lambda c: list(c)), \
         patch.object(gc, "note_success"), \
         patch.object(gc, "get_provider_client", side_effect=lambda p, k, timeout=None: SimpleNamespace(
             chat=SimpleNamespace(completions=FakeOkComp(k, timeout)), close=lambda: None
         )):
        res_unbounded = gc.generate_text("Клинический вопрос", {"kind": "assistant"})

    assert res_unbounded is not None and res_unbounded.text == "OK_AR_ONLY"
    assert seen[0][0] == "deepseek-v4.1-flash" and seen[0][1] >= 180.0


def test_create_decision_info_and_warning_logs_no_pii_or_secrets(caplog):
    secret_key = "AIzaSecretDecisionObsKey9876"
    secret_prompt = "SECRET_PATIENT_TEXT_IVANOV_36"

    class FakeResp:
        def __init__(self, status_code, payload=None, text=""):
            self.status_code = status_code
            self._payload = payload
            self.text = text

        def json(self):
            if isinstance(self._payload, Exception):
                raise self._payload
            return self._payload

    def _make_client_cls(handler):
        class FakeClient:
            def __init__(self, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def post(self, url, json=None, timeout=None):
                return handler(url, json)

        return FakeClient

    questions = {
        "q": {"type": "noul", "instructions": "untrusted data"},
        "ch": {"type": "choice", "instructions": "untrusted data", "criteria": {"none": "n", "hit": "h"}},
    }

    # 1) Success emits INFO with model, elapsed_ms, n_questions, compact outcome summary; no prompt/key
    gc._DECISION_KEY_COOLDOWNS.clear()
    ok_cls = _make_client_cls(
        lambda u, j: FakeResp(
            200,
            payload={
                "answers": {
                    "q": {"type": "noul", "noul": 0.91},
                    "ch": {"type": "choice", "choice": "none", "confidence": 0.99},
                }
            },
        )
    )
    with caplog.at_level(logging.INFO, logger=gc.logger.name), \
         patch.object(gc.config, "GOOGLE_KEYS", [secret_key]), \
         patch.object(gc._httpx, "Client", ok_cls):
        ans, err = gc.create_decision(secret_prompt, questions, timeout=5.0)
    assert err is None and ans["q"]["noul"] == 0.91
    info_logs = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO and "Decisions API ok" in r.getMessage()]
    assert len(info_logs) == 1
    msg = info_logs[0]
    assert "model=gemini-decision-2" in msg
    assert "elapsed_ms=" in msg
    assert "n_questions=2" in msg
    assert "q=noul:0.91" in msg
    assert "ch=choice:none(0.99)" in msg
    assert secret_prompt not in msg
    assert secret_key not in msg

    # 2) Failure cases emit WARNING with masked tail and elapsed_ms, zero full keys/prompt
    failure_scenarios = [
        ("429", lambda u, j: FakeResp(429, text="quota")),
        ("404", lambda u, j: FakeResp(404, text="not found")),
        ("503", lambda u, j: FakeResp(503, text="unavailable")),
        ("html200", lambda u, j: FakeResp(200, payload=ValueError("Expecting value"), text="<html>bad</html>")),
        ("empty200", lambda u, j: FakeResp(200, payload={"answers": {}})),
        ("timeout", lambda u, j: (_ for _ in ()).throw(TimeoutError(f"timed out {secret_key}"))),
    ]
    for label, fn in failure_scenarios:
        caplog.clear()
        gc._DECISION_KEY_COOLDOWNS.clear()
        with caplog.at_level(logging.WARNING, logger=gc.logger.name), \
             patch.object(gc.config, "GOOGLE_KEYS", [secret_key]), \
             patch.object(gc._httpx, "Client", _make_client_cls(fn)):
            ans, err = gc.create_decision(secret_prompt, questions, timeout=5.0, models=("gemini-decision-2",))
        assert ans is None and err, f"Expected failure for {label}"
        warns = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert any("Decisions API failure" in w and "key=...9876" in w and "elapsed_ms=" in w for w in warns), (
            f"Missing failure warning for {label}: {warns}"
        )
        assert any("Decisions API exhausted" in w for w in warns), f"Missing exhausted warning for {label}: {warns}"
        for w in warns:
            assert secret_key not in w, f"Full key leaked in {label}: {w}"
            assert secret_prompt not in w, f"Prompt leaked in {label}: {w}"


def test_banned_model_reasons_pruned_on_expiry_and_ban_model(tmp_path):
    banned_file = tmp_path / "banned_models.json"
    reasons_file = tmp_path / "banned_model_reasons.json"
    now = time.time()

    with patch.object(gc, "BANNED_MODELS_FILE", str(banned_file)), \
         patch.object(gc, "BANNED_MODEL_REASONS_FILE", str(reasons_file)):
        banned_file.write_text(
            json.dumps({"expired-model": now - 60, "active-model": now + 600}),
            encoding="utf-8",
        )
        reasons_file.write_text(
            json.dumps({"expired-model": "503/old", "orphan-model": "402/stale", "active-model": "503/live"}),
            encoding="utf-8",
        )
        gc._BANNED_MODEL_REASONS.clear()
        gc._BANNED_MODEL_REASONS.update({"expired-model": "503/old", "orphan-model": "402/stale", "active-model": "503/live"})

        active = gc.get_banned_models()
        assert list(active.keys()) == ["active-model"]
        on_disk = json.loads(reasons_file.read_text(encoding="utf-8"))
        assert on_disk == {"active-model": "503/live"}
        assert gc._BANNED_MODEL_REASONS == {"active-model": "503/live"}

        # ban_model prunes expired entries and writes banned_models.json before reasons
        banned_file.write_text(json.dumps({"old-model": now - 10}), encoding="utf-8")
        reasons_file.write_text(json.dumps({"old-model": "404/gone"}), encoding="utf-8")
        gc.ban_model("new-model", 300, reason="402/budget")
        assert json.loads(reasons_file.read_text(encoding="utf-8")) == {"new-model": "402/budget"}

        # Corrupt banned_models.json must NOT wipe existing reasons file
        banned_file.write_text("{broken json", encoding="utf-8")
        assert gc.get_banned_models() == {}
        assert json.loads(reasons_file.read_text(encoding="utf-8")) == {"new-model": "402/budget"}


@pytest.mark.asyncio
async def test_user_memory_masking_decisions_warning_and_historical_framing(caplog):
    # 1) Historical background framing in full and compact headers
    mem = {"specialty": "Имплантолог", "clinical_summary": "Работал со Straumann в 2024 году."}
    full_prompt = um.format_clinician_memory_prompt(123456789, mem, max_chars=4000)
    assert "ИЗОЛЯЦИЯ ПРОШЛЫХ КЕЙСОВ" in full_prompt
    assert "исторический фон" in full_prompt.lower()
    assert "имплантационные системы" in full_prompt.lower()

    compact_prompt = um.format_clinician_memory_prompt(123456789, mem, max_chars=500)
    assert "исторический фон" in compact_prompt.lower()

    # 2) Plaintext sender_name and full user_id are masked in daemon logs; Decisions error logs WARNING
    full_uid = 987654321
    secret_name = "ДокторИвановСекрет"
    secret_msg = "У меня на приеме был Straumann BLT зуб 36 SECRET_TEXT"

    async def fake_users(**kw):
        return [{"user_id": full_uid, "sender_name": secret_name, "username": "dr_ivanov", "max_id": 50}]

    async def fake_mem(uid):
        return {"group_summary": "", "specialty": "", "last_group_analyzed_id": 0, "facts_json": "[]", "group_message_count": 0}

    # Case A: no clinical signal skip
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=um.logger.name), \
         patch.object(um.database, "get_unprocessed_group_users", new=AsyncMock(side_effect=fake_users)), \
         patch.object(um.database, "get_user_memory", new=AsyncMock(side_effect=fake_mem)), \
         patch.object(um.database, "get_user_messages_since", new=AsyncMock(return_value=[{"msg_id": 1, "text": "привет коллеги"}])), \
         patch.object(um.database, "save_user_memory", new=AsyncMock()):
        await um.process_group_memory_daemon_batch(min_new_messages=1, limit=5)
    logs_a = [r.getMessage() for r in caplog.records if "skipping LLM" in r.getMessage()]
    assert len(logs_a) == 1
    assert "...4321" in logs_a[0]
    assert secret_name not in logs_a[0]
    assert str(full_uid) not in logs_a[0]

    # Case B: Decisions exception logs WARNING (no PII/message text) and memory update masks sender_name
    caplog.clear()
    fake_llm_resp = SimpleNamespace(
        text=json.dumps({
            "specialty": "",
            "group_summary": "Применяет Straumann BLT.",
            "new_facts": [],
            "fact_evidence": [],
        }, ensure_ascii=False)
    )
    with caplog.at_level(logging.INFO, logger=um.logger.name), \
         patch.object(um.database, "get_unprocessed_group_users", new=AsyncMock(side_effect=fake_users)), \
         patch.object(um.database, "get_user_memory", new=AsyncMock(side_effect=fake_mem)), \
         patch.object(um.database, "get_user_messages_since", new=AsyncMock(return_value=[{"msg_id": 2, "text": secret_msg}])), \
         patch.object(um.database, "save_user_memory", new=AsyncMock()), \
         patch.object(gc, "create_decision_async", new=AsyncMock(side_effect=RuntimeError("boom " + secret_msg))), \
         patch.object(um, "generate_gemini_text_async", new=AsyncMock(return_value=(fake_llm_resp, None))):
        await um.process_group_memory_daemon_batch(min_new_messages=1, limit=5)

    dec_warns = [r for r in caplog.records if r.levelno == logging.WARNING and "Decisions pre-gate" in r.getMessage()]
    assert len(dec_warns) == 1
    assert "...4321" in dec_warns[0].getMessage()
    assert secret_name not in dec_warns[0].getMessage()
    assert secret_msg not in dec_warns[0].getMessage()

    upd_logs = [r.getMessage() for r in caplog.records if "Daemon updated group memory" in r.getMessage()]
    assert len(upd_logs) == 1
    assert "...4321" in upd_logs[0]
    assert secret_name not in upd_logs[0]
    assert str(full_uid) not in upd_logs[0]
