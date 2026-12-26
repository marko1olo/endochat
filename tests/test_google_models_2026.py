# -*- coding: utf-8 -*-
"""Regression & unit tests for Dec 2026 Google model lineup (Helium, 4 Hydrogen, 3-flash-preview, Gemma 4, Decision 2/1)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import gemini_client as gc
import gemini_knowledge as gk
import vision


def test_no_deprecated_or_zero_quota_models_in_active_cascades():
    forbidden = {
        "gemini-3.7-flash",
        "gemini-3.5-flash",
        "gemini-2.0-flash",
        "gemini-2.0-flash-lite",
        "gemini-2.5-flash-lite",
        "gemini-4-neon",
        "gemini-4-carbon",
        "gemini-3.1-pro",
        "gemini-3.1-pro-preview",
        "models/gemma-3-27b-it",
    }
    kinds = [
        {"kind": "pm_chat", "thinking_level": "HIGH"},
        {"kind": "pm_chat", "thinking_level": "LOW"},
        {"kind": "assistant_media", "has_media": True},
        {"kind": "pm_web_lookup", "thinking_level": "MEDIUM"},
        {"kind": "response_validator"},
        {"kind": "llama_triage"},
        {"kind": "vision"},
        {"kind": "daemon_memory"},
        {"kind": "poll_content_gen"},
        {"kind": "poll_clinical_review"},
        {"kind": "daily"},
        {"kind": "analytics"},
    ]
    for ctx in kinds:
        c = gc.cascade_for_context(ctx)
        names = {m for m, _ in c}
        assert not (names & forbidden), f"Deprecated/zero-quota models in {ctx}: {names & forbidden}"

    gk_models = set(gk._models_to_try())
    assert not (gk_models & forbidden), f"Deprecated/zero-quota models in gemini_knowledge: {gk_models & forbidden}"
    assert "gemma-4-31b-it" in gk_models
    assert vision.VISION_MODEL_POOL_SIZE == 4
    assert ("gemini-3-flash-preview", "gemini") in gc.cascade_for_context({"kind": "vision"})


def test_gemma4_preemptive_tpm_skip_and_no_reasoning_effort():
    called = []

    class FakeComp:
        def create(self, **kwargs):
            called.append(kwargs)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="OK"), finish_reason="stop")]
            )

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=FakeComp()), close=lambda: None)

    with patch.object(gc.config, "GOOGLE_KEYS", ["AIzaFakeKey1234567890"]), \
         patch.object(gc.config, "GROQ_KEYS", []), \
         patch.object(gc.config, "AGENTROUTER_KEYS", []), \
         patch.object(gc, "get_provider_client", return_value=fake_client), \
         patch.object(gc, "cascade_for_context", return_value=[("gemma-4-26b-a4b-it", "gemini"), ("gemini-3.5-flash-lite", "gemini")]):
        # 1) Short prompt succeeds on Gemma 4 WITHOUT reasoning_effort
        res_short = gc.generate_text("Короткий вопрос о зубе 36", {"kind": "llama_triage"}, timeout=20)
        assert res_short is not None and res_short.text == "OK"
        assert called[0]["model"] == "gemma-4-26b-a4b-it"
        assert "reasoning_effort" not in called[0]

        # 2) Huge prompt (>12K est tokens) skips Gemma 4 preemptively and goes to gemini-3.5-flash-lite
        called.clear()
        huge_prompt = "Клинический случай " * 2500
        res_big = gc.generate_text(huge_prompt, {"kind": "llama_triage"}, timeout=20)
        assert res_big is not None and res_big.text == "OK"
        assert [c["model"] for c in called] == ["gemini-3.5-flash-lite"]


def test_create_decision_rotation_and_validation():
    # Invalid inputs fail fast without HTTP calls
    ans, err = gc.create_decision("", {"q": {"type": "noul", "instructions": "x"}})
    assert ans is None and err == "invalid_decision_input"

    posts = []

    class FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload
            self.text = str(payload)

        def json(self):
            return self._payload

    class FakeHttpClient:
        def __init__(self, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, json=None):
            posts.append((url, json))
            if json["model"] == "gemini-decision-2":
                return FakeResp(503, {"error": {"message": "UNAVAILABLE"}})
            return FakeResp(200, {"answers": {"is_clinical": {"type": "noul", "noul": 0.94, "confidence": 0.94}}})

    gc._DECISION_KEY_COOLDOWNS.clear()
    with patch.object(gc.config, "GOOGLE_KEYS", ["AIzaFakeDecisionKey0001"]), \
         patch.object(gc._httpx, "Client", FakeHttpClient), \
         patch.object(gc, "note_key_failure", side_effect=AssertionError("Decisions must NOT call global note_key_failure")):
        answers, derr = gc.create_decision(
            "Какой кламп на 36?",
            {"is_clinical": {"type": "noul", "instructions": "Is this dentistry?"}},
            timeout=10.0,
        )
    assert derr is None
    assert answers["is_clinical"]["noul"] == 0.94
    assert [p[1]["model"] for p in posts] == ["gemini-decision-2", "gemini-decision-1"]
    assert gc.get_banned_models() == {}
    assert gc.get_key_cooldowns() == {}

    # 400 invalid schema stops immediately without calling gemini-decision-1 and sanitizes key BEFORE truncation
    posts_400 = []
    secret_key = "AIzaSecretDecisionKeyXYZ99999"

    class Fake400HttpClient:
        def __init__(self, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, json=None):
            posts_400.append(json["model"])
            return FakeResp(400, {"error": {"message": ("x" * 190) + secret_key}})

    gc._DECISION_KEY_COOLDOWNS.clear()
    with patch.object(gc.config, "GOOGLE_KEYS", [secret_key]), \
         patch.object(gc._httpx, "Client", Fake400HttpClient), \
         patch.object(gc, "note_key_failure", side_effect=AssertionError("400 must NOT poison text keys")):
        ans400, err400 = gc.create_decision("test", {"q": {"type": "noul", "instructions": "x"}}, timeout=10.0)
    assert ans400 is None
    assert posts_400 == ["gemini-decision-2"]
    assert secret_key not in (err400 or "")
    assert "AIzaSecret" not in (err400 or "")


def test_13_keys_no_premature_model_ban_on_per_model_429():
    keys13 = [f"AIzaFakePoolKey_{i:02d}_abcdefgh" for i in range(13)]
    gc._BANNED_MODEL_REASONS.clear()
    with patch.object(gc.config, "GOOGLE_KEYS", keys13):
        err_per_model = "429 RESOURCE_EXHAUSTED: PerProjectPerModel quota exceeded for model: gemini-helium"
        # 2 keys out of 13 hit model-scoped 429 -> 11 alive -> MUST NOT ban model globally!
        gc.note_key_failure("gemini", keys13[0], err_per_model, model_name="gemini-helium")
        gc.note_key_failure("gemini", keys13[1], err_per_model, model_name="gemini-helium")
        assert "gemini-helium" not in gc.get_banned_models()
        alive, _, _ = gc.available_keys("gemini", keys13, model_name="gemini-helium")
        assert len(alive) == 11

        # Remaining 11 keys hit model-scoped 429 -> alive == 0 -> NOW bans model
        for k in keys13[2:]:
            gc.note_key_failure("gemini", k, err_per_model, model_name="gemini-helium")
        assert "gemini-helium" in gc.get_banned_models()


def test_gemini_omits_max_tokens_and_ar_daemon_memory_uses_100000():
    called = []

    class FakeComp:
        def create(self, **kwargs):
            called.append(dict(kwargs))
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="OK"), finish_reason="stop")]
            )

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=FakeComp()), close=lambda: None)

    # 1) Non-Gemma Gemini omits max_tokens when caller did not explicitly cap it
    with patch.object(gc.config, "GOOGLE_KEYS", ["AIzaFakeKey1234567890"]), \
         patch.object(gc.config, "GROQ_KEYS", []), \
         patch.object(gc.config, "AGENTROUTER_KEYS", []), \
         patch.object(gc, "get_provider_client", return_value=fake_client), \
         patch.object(gc, "cascade_for_context", return_value=[("gemini-helium", "gemini")]):
        res = gc.generate_text("Разбери клинический кейс зуба 36", {"kind": "pm_chat", "thinking_level": "HIGH"}, timeout=30)
        assert res is not None and res.text == "OK"
        assert "max_tokens" not in called[0]
        assert called[0].get("reasoning_effort") == "high"

    # 2) AgentRouter daemon_memory gets max_tokens >= 100000 (not downgraded to 8192)
    called.clear()
    with patch.object(gc.config, "GOOGLE_KEYS", []), \
         patch.object(gc.config, "GROQ_KEYS", []), \
         patch.object(gc.config, "AGENTROUTER_KEYS", ["sk-fake-ar-key-1234567890"]), \
         patch.object(gc, "get_provider_client", return_value=fake_client), \
         patch.object(gc, "cascade_for_context", return_value=[("deepseek-v4.1-flash", "agentrouter")]):
        res_ar = gc.generate_text("Обнови досье врача", {"kind": "daemon_memory", "thinking_level": "MEDIUM"}, timeout=30)
        assert res_ar is not None and res_ar.text == "OK"
        assert called[0]["max_tokens"] == 100000

    # 3) Gemma 4 gets dynamic TPM headroom (> 4096 on short prompt!)
    called.clear()
    with patch.object(gc.config, "GOOGLE_KEYS", ["AIzaFakeKey1234567890"]), \
         patch.object(gc.config, "GROQ_KEYS", []), \
         patch.object(gc.config, "AGENTROUTER_KEYS", []), \
         patch.object(gc, "get_provider_client", return_value=fake_client), \
         patch.object(gc, "cascade_for_context", return_value=[("gemma-4-31b-it", "gemini")]):
        res_gm = gc.generate_text("Короткий вопрос", {"kind": "daemon_memory"}, timeout=30)
        assert res_gm is not None and res_gm.text == "OK"
        assert called[0]["max_tokens"] > 10000
        assert "reasoning_effort" not in called[0]


def test_protocol_extraction_and_poll_review_cascades():
    with patch.object(gc, "provider_pool", side_effect=lambda p: ["sk-ar"] if p == "agentrouter" else ["k"]):
        pe_c = gc.cascade_for_context({"kind": "protocol_extraction", "thinking_level": "HIGH"})
        assert pe_c[0] == ("gemini-3.5-flash-lite", "gemini")
        assert ("deepseek-v4.1-flash", "agentrouter") == pe_c[-1]
        assert not any(m in {"gemini-helium", "gemini-4-hydrogen"} for m, _ in pe_c)

        pr_c = gc.cascade_for_context({"kind": "poll_clinical_review", "thinking_level": "HIGH"})
        models = [m for m, _ in pr_c]
        assert models.index("openai/gpt-oss-120b") < models.index(gc.config.GROQ_MODEL)


def test_sanitize_error_detail_strips_before_truncating():
    secret = "AIzaVeryLongSecretKeyForEdgeBoundaryTest12345"
    raw = ("A" * 490) + secret + " tail"
    sanitized = gc._sanitize_error_detail(raw, extra_key=secret)
    assert "AIzaVeryLo" not in sanitized
    assert secret not in sanitized
