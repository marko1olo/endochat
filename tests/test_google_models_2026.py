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

    with patch.object(gc.config, "GOOGLE_KEYS", ["AIzaFakeDecisionKey0001"]), \
         patch.object(gc._httpx, "Client", FakeHttpClient), \
         patch.object(gc, "note_key_failure", return_value="model_overloaded"), \
         patch.object(gc, "note_success"):
        answers, derr = gc.create_decision(
            "Какой кламп на 36?",
            {"is_clinical": {"type": "noul", "instructions": "Is this dentistry?"}},
            timeout=10.0,
        )
    assert derr is None
    assert answers["is_clinical"]["noul"] == 0.94
    assert [p[1]["model"] for p in posts] == ["gemini-decision-2", "gemini-decision-1"]
