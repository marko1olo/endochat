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
    assert vision.VISION_MODEL_POOL_SIZE >= 4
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
        pe_models = [m for m, _ in pe_c]
        assert pe_c[:5] == [
            ("gemini-3.5-flash-lite", "gemini"),
            ("gemini-3.1-flash-lite", "gemini"),
            ("gemma-4-31b-it", "gemini"),
            ("gemma-4-26b-a4b-it", "gemini"),
            ("deepseek-v4.1-flash", "agentrouter"),
        ]
        # 20-RPD models and Groq last resort stay strictly AFTER the high-quota head
        for heavy_20rpd in ("gemini-3-flash-preview", "gemini-3.6-flash", "gemini-4-hydrogen", "gemini-helium"):
            if heavy_20rpd in pe_models:
                assert pe_models.index(heavy_20rpd) >= 5
        assert pe_c[-1] == ("openai/gpt-oss-120b", "groq")
        assert all("qwen" not in m.lower() for m, _ in pe_c)

        pr_c = gc.cascade_for_context({"kind": "poll_clinical_review", "thinking_level": "HIGH"})
        assert pr_c[0] == ("deepseek-v4.1-flash", "agentrouter")
        assert pr_c[-1] == ("openai/gpt-oss-120b", "groq")
        assert all("qwen" not in m.lower() for m, _ in pr_c)


def test_sanitize_error_detail_strips_before_truncating():
    secret = "AIzaVeryLongSecretKeyForEdgeBoundaryTest12345"
    raw = ("A" * 490) + secret + " tail"
    sanitized = gc._sanitize_error_detail(raw, extra_key=secret)
    assert "AIzaVeryLo" not in sanitized
    assert secret not in sanitized


def test_groq_grounding_fallback_tpm_cap_without_floor():
    """When tool_grounding_ref is appended and max_tokens was popped on short prompt, Groq still enforces 7800 - est_tot."""
    import blocking_tools as bt

    captured = []

    class FakeComp:
        def create(self, **kwargs):
            captured.append(dict(kwargs))
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="OK_GROUNDED"), finish_reason="stop")]
            )

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=FakeComp()), close=lambda: None)
    # 2000-token search payload with short base prompt: gpt-oss-120b pops max_tokens initially,
    # then _fb_note must re-compute and cap max_tokens <= 7800 - est_tot!
    grounding_payload = "Clin data " * 600
    with patch.object(gc.config, "GOOGLE_KEYS", []), \
         patch.object(gc.config, "GROQ_KEYS", ["gsk-test-123"]), \
         patch.object(gc.config, "AGENTROUTER_KEYS", []), \
         patch.object(gc, "_has_keenable_keys", return_value=True), \
         patch.object(bt, "keenable_multi_search_sync", return_value=(grounding_payload, ["https://pubmed.ncbi.nlm.nih.gov/1/"])), \
         patch.object(gc, "get_provider_client", return_value=fake_client), \
         patch.object(gc, "cascade_for_context", return_value=[("openai/gpt-oss-120b", "groq")]):
        res = gc.generate_text(
            "Короткий вопрос по зубу 36",
            {"kind": "pm_chat", "enable_web_tools": True, "web_fallback_query": "tooth 36"},
            timeout=60.0,
        )
    assert res is not None and res.text == "OK_GROUNDED"
    assert len(captured) == 1
    assert "max_tokens" in captured[0]
    assert 256 <= captured[0]["max_tokens"] < 7800

    # If base prompt + web results leaves < 256 tokens headroom, Groq MUST be skipped (never floored to 512!)
    captured.clear()
    huge_base = "Клинический протокол " * 650  # ~6900+ est tokens
    with patch.object(gc.config, "GOOGLE_KEYS", []), \
         patch.object(gc.config, "GROQ_KEYS", ["gsk-test-123"]), \
         patch.object(gc.config, "AGENTROUTER_KEYS", []), \
         patch.object(gc, "_has_keenable_keys", return_value=True), \
         patch.object(bt, "keenable_multi_search_sync", return_value=("Web data " * 200, ["https://pubmed.ncbi.nlm.nih.gov/2/"])), \
         patch.object(gc, "get_provider_client", return_value=fake_client), \
         patch.object(gc, "cascade_for_context", return_value=[("openai/gpt-oss-120b", "groq")]):
        res_skip = gc.generate_text(
            huge_base,
            {"kind": "pm_chat", "enable_web_tools": True, "web_fallback_query": "tooth 36"},
            timeout=60.0,
        )
    assert res_skip is None
    assert captured == []


def test_create_decision_hardening_401_404_5xx_json_pooling_and_reserve():
    assert gc._DECISION_MAX_INPUT_CHARS == 75_000

    class FakeResp:
        def __init__(self, status_code, payload=None, text="", json_exc=None):
            self.status_code = status_code
            self._payload = payload
            self.text = text or str(payload)
            self._json_exc = json_exc

        def json(self):
            if self._json_exc is not None:
                raise self._json_exc
            return self._payload

    # 1) 401/403 cools ("*", key) for 3600s; single 503 does NOT skip model on 2 keys; client pooled per proxy
    init_count = [0]
    posts = []

    class PoolClient:
        def __init__(self, **kw):
            init_count[0] += 1
            self.closed = False

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.closed = True
            return False

        def post(self, url, json=None, timeout=None):
            key = url.split("key=")[-1]
            posts.append((json["model"], key, timeout))
            if key == "AIzaRevoked01":
                return FakeResp(403, {"error": "forbidden"})
            if json["model"] == "gemini-decision-2" and key == "AIzaServerErr02":
                return FakeResp(503, {"error": "unavailable"})
            return FakeResp(200, {"answers": {"q": {"type": "noul", "noul": 0.9}}})

    gc._DECISION_KEY_COOLDOWNS.clear()
    with patch.object(gc.config, "GOOGLE_KEYS", ["AIzaRevoked01", "AIzaServerErr02", "AIzaGood03"]), \
         patch.object(gc.random, "shuffle", lambda xs: None), \
         patch.object(gc._httpx, "Client", PoolClient):
        ans, err = gc.create_decision("test", {"q": {"type": "noul", "instructions": "x"}})
    assert err is None and ans["q"]["noul"] == 0.9
    assert init_count[0] == 1  # pooled 1 client for proxy=None
    assert gc._DECISION_KEY_COOLDOWNS.get(("*", "AIzaRevoked01"), 0.0) > 0
    assert ("gemini-decision-2", "AIzaGood03") in [(m, k) for m, k, _ in posts]  # single 503 did NOT skip model!
    assert all(to is not None and to <= 10.0 for _m, _k, to in posts)

    # 2) 404 cools (model, key) first, and sets (model, "*") only after >= 2 distinct keys
    class NotFoundClient:
        def __init__(self, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, json=None, timeout=None):
            if json["model"] == "gemini-decision-2":
                return FakeResp(404, {"error": "not found"})
            return FakeResp(200, {"answers": {"q": {"type": "noul", "noul": 0.8}}})

    gc._DECISION_KEY_COOLDOWNS.clear()
    with patch.object(gc.config, "GOOGLE_KEYS", ["AIzaNF1"]), \
         patch.object(gc._httpx, "Client", NotFoundClient):
        gc.create_decision("test", {"q": {"type": "noul", "instructions": "x"}})
    assert ("gemini-decision-2", "AIzaNF1") in gc._DECISION_KEY_COOLDOWNS
    assert ("gemini-decision-2", "*") not in gc._DECISION_KEY_COOLDOWNS

    with patch.object(gc.config, "GOOGLE_KEYS", ["AIzaNF2"]), \
         patch.object(gc._httpx, "Client", NotFoundClient):
        gc.create_decision("test", {"q": {"type": "noul", "instructions": "x"}})
    assert ("gemini-decision-2", "*") in gc._DECISION_KEY_COOLDOWNS

    # 3) HTML-200 invalid JSON does NOT retry second proxy
    json_err_calls = []

    class Html200Client:
        def __init__(self, proxy=None, **kw):
            self.proxy = proxy

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, json=None, timeout=None):
            json_err_calls.append((json["model"], self.proxy))
            return FakeResp(200, text="<html>captcha</html>", json_exc=ValueError("bad json"))

    gc._DECISION_KEY_COOLDOWNS.clear()
    with patch.dict("os.environ", {"PROXY_URL": "http://proxy.local:8080"}), \
         patch.object(gc.config, "GOOGLE_KEYS", ["AIzaHtmlKey1"]), \
         patch.object(gc._httpx, "Client", Html200Client):
        ans_html, err_html = gc.create_decision("test", {"q": {"type": "noul", "instructions": "x"}}, models=("gemini-decision-2",))
    assert ans_html is None and "invalid JSON" in (err_html or "")
    assert json_err_calls == [("gemini-decision-2", None)]

    # 4) 2.5s reserve for gemini-decision-1 when len(models) > 1 and timeout=10.0
    clock_t = [100.0]

    class FakeClock:
        @staticmethod
        def monotonic():
            return clock_t[0]

        @staticmethod
        def time():
            return 1731100000.0 + clock_t[0]

    res_posts = []

    class SlowModel0Client:
        def __init__(self, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, json=None, timeout=None):
            res_posts.append((json["model"], round(timeout, 2)))
            if json["model"] == "gemini-decision-2":
                clock_t[0] += timeout
                raise TimeoutError("hang")
            return FakeResp(200, {"answers": {"q": {"type": "noul", "noul": 0.77}}})

    gc._DECISION_KEY_COOLDOWNS.clear()
    with patch.object(gc, "time", FakeClock), \
         patch.object(gc.config, "GOOGLE_KEYS", ["AIzaRes1", "AIzaRes2"]), \
         patch.object(gc._httpx, "Client", SlowModel0Client):
        ans_res, err_res = gc.create_decision(
            "test", {"q": {"type": "noul", "instructions": "x"}}, timeout=10.0
        )
    assert err_res is None and ans_res["q"]["noul"] == 0.77
    assert res_posts[0] == ("gemini-decision-2", 7.5)
    assert res_posts[-1][0] == "gemini-decision-1" and res_posts[-1][1] >= 2.5


def test_grounding_and_banned_reasons_persist_and_gemma_excluded_from_vision(tmp_path):
    # 1) Grounding 429 persists across cleared in-memory dict
    gcd_file = str(tmp_path / "grounding_cooldowns.json")
    reasons_file = str(tmp_path / "banned_model_reasons.json")
    banned_file = str(tmp_path / "banned_models.json")
    calls = []

    class FakeModels:
        def generate_content(self, model=None, contents=None, config=None):
            calls.append(model)
            raise RuntimeError("429 RESOURCE_EXHAUSTED: grounding quota")

    class FakeGenaiClient:
        def __init__(self, api_key=None, http_options=None):
            self.models = FakeModels()

        def close(self):
            pass

    fake_types = SimpleNamespace(
        Tool=lambda **kw: kw,
        GoogleSearch=lambda: {},
        HttpOptions=lambda timeout=None: {"timeout": timeout},
        GenerateContentConfig=lambda **kw: kw,
        ThinkingConfig=lambda **kw: kw,
    )
    fake_genai = SimpleNamespace(Client=FakeGenaiClient, types=fake_types)

    import sys
    gc._GROUNDING_CACHE.clear()
    gc._GROUNDING_KEY_COOLDOWNS.clear()
    with patch.dict(sys.modules, {"google": SimpleNamespace(genai=fake_genai), "google.genai": fake_genai, "google.genai.types": fake_types}), \
         patch.object(gc, "GROUNDING_COOLDOWN_FILE", gcd_file), \
         patch.object(gc, "BANNED_MODELS_FILE", banned_file), \
         patch.object(gc, "BANNED_MODEL_REASONS_FILE", reasons_file), \
         patch.object(gc.config, "GOOGLE_KEYS", ["AIzaGcdPersist1"]), \
         patch.object(gc, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)), \
         patch.object(gc, "active_models", return_value=[("gemini-3.8-flash", "gemini")]):
        gc.generate_google_grounding("persist test query", timeout=15.0)
        assert len(calls) == 1
        # Simulate fresh subprocess: clear in-memory map
        gc._GROUNDING_KEY_COOLDOWNS.clear()
        gc.generate_google_grounding("persist test query", timeout=15.0)
        assert len(calls) == 1  # skipped via persisted JSON!

        # 2) Ban reasons persist separately without altering banned_models.json float timestamps
        gc.ban_model("gemini-3.8-flash", 600, reason="402/budget")
        assert isinstance(gc.get_banned_models()["gemini-3.8-flash"], (int, float))
        gc._BANNED_MODEL_REASONS.clear()
        assert gc._load_banned_model_reasons().get("gemini-3.8-flash") == "402/budget"
        gc.note_success("gemini", "AIzaGcdPersist1", model_name="gemini-3.8-flash")
        assert "gemini-3.8-flash" not in gc._load_banned_model_reasons()

    # 3) Gemma never receives image_url blocks
    seen_msgs = []

    class FakeTextComp:
        def create(self, **kwargs):
            seen_msgs.append(kwargs["messages"])
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="OK"), finish_reason="stop")]
            )

    fake_c = SimpleNamespace(chat=SimpleNamespace(completions=FakeTextComp()), close=lambda: None)
    with patch.object(gc.config, "GOOGLE_KEYS", ["AIzaGemmaVis1"]), \
         patch.object(gc.config, "GROQ_KEYS", []), \
         patch.object(gc.config, "AGENTROUTER_KEYS", []), \
         patch.object(gc, "get_provider_client", return_value=fake_c), \
         patch.object(gc, "cascade_for_context", return_value=[("gemma-4-31b-it", "gemini")]):
        gc.generate_text(
            "Разбери снимок",
            {"kind": "assistant_media", "image_urls": ["data:image/jpeg;base64,AAAA"]},
            timeout=30.0,
        )
    assert len(seen_msgs) == 1
    assert isinstance(seen_msgs[0][-1]["content"], str)


def test_fast_429_key_rotation_bonus_on_13_keys():
    keys13 = [f"AIzaFastRotKey_{i:02d}_xxxx" for i in range(13)]
    tried = []

    class FakeComp:
        def __init__(self, key):
            self.key = key

        def create(self, **kwargs):
            tried.append(self.key)
            if len(tried) <= 5:
                raise RuntimeError("429 RESOURCE_EXHAUSTED: rate limit")
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="OK_KEY6"), finish_reason="stop")]
            )

    with patch.object(gc.config, "GOOGLE_KEYS", keys13), \
         patch.object(gc.config, "GROQ_KEYS", []), \
         patch.object(gc.config, "AGENTROUTER_KEYS", []), \
         patch.dict("os.environ", {"STOMCHAT_GEMINI_MAX_ATTEMPTS": "4"}), \
         patch.object(gc, "_sleep_with_status"), \
         patch.object(gc, "get_provider_client", side_effect=lambda p, k, timeout=None: SimpleNamespace(chat=SimpleNamespace(completions=FakeComp(k)), close=lambda: None)), \
         patch.object(gc, "cascade_for_context", return_value=[("gemini-3.6-flash", "gemini")]):
        res = gc.generate_text("вопрос", {"kind": "pm_chat"}, timeout=120.0)
    assert res is not None and res.text == "OK_KEY6"
    assert len(tried) == 6 and len(set(tried)) == 6


def test_fast_tail_reserve_single_timeout_per_heavy_and_grounding_preserved():
    """
    Reproduces the 18:09 bot.log failure mode (97k pm_chat with photo, budget=360s):
    - deepseek-v4.1-flash hangs (~220s), gemini-helium times out, gemini-4-hydrogen times out
    - heavy models try ONLY 1 key on slow timeout (>=10s), never 2 keys in a row
    - fast_tail_reserve guarantees >= 30s left when reaching gemini-3.5-flash-lite
    - tool_grounding_ref gathered before heavy failure is injected into gemini-3.5-flash-lite
    - budget=31s oversized (97k) retry skips heavy models immediately straight to fast fallback
    """
    import blocking_tools as bt

    clock_t = [0.0]

    class FakeClock:
        @staticmethod
        def monotonic():
            return clock_t[0]

        @staticmethod
        def time():
            return 1731100000.0 + clock_t[0]

        @staticmethod
        def sleep(s):
            clock_t[0] += float(s)

    seen_calls = []

    class FakeComp:
        def __init__(self, key, timeout):
            self.key = key
            self.timeout = timeout

        def create(self, **kwargs):
            model = kwargs["model"]
            rem_at_start = current_usable[0] - clock_t[0]
            seen_calls.append((model, self.key, round(self.timeout, 2), round(rem_at_start, 2), kwargs["messages"]))
            if model == "gemini-helium" and helium_503[0]:
                raise RuntimeError("503 Service Unavailable")
            if model in ("deepseek-v4.1-flash", "gemini-helium", "gemini-3.8-flash", "gemini-4-hydrogen", "gemini-3.6-flash"):
                clock_t[0] += self.timeout
                raise TimeoutError("Request timed out.")
            if model == "gemini-3-flash-preview":
                raise RuntimeError("503 Service Unavailable")
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="OK_LITE_GROUNDED"), finish_reason="stop")]
            )

    current_usable = [gc._compute_usable_budget(360.0)[0]]
    helium_503 = [True]

    def fake_pool(provider):
        if provider == "agentrouter":
            return ["sk-ar-1", "sk-ar-2"]
        if provider == "gemini":
            return ["AIzaGk1", "AIzaGk2", "AIzaGk3"]
        if provider == "groq":
            return ["gsk-1"]
        return []

    def fake_keenable(queries, max_results=4, max_fetch=2, timeout=14.0):
        clock_t[0] += 5.0
        return ("KEENABLE_MARKER_36_PROTOCOL: NaOCl 3% + EDTA 17%", ["https://pubmed.ncbi.nlm.nih.gov/999/"])

    def fake_note_failure(provider, key, err, model_name=None):
        return "model_overloaded" if "503" in str(err) else "request_failed"

    prompt_97k = "Клинический случай зуба 36. " * 4000
    assert len(prompt_97k) > 90000
    with patch.object(gc, "time", FakeClock), \
         patch.object(gc, "provider_pool", side_effect=fake_pool), \
         patch.object(gc, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)), \
         patch.object(gc, "active_models", side_effect=lambda c: list(c)), \
         patch.object(gc, "note_key_failure", side_effect=fake_note_failure), \
         patch.object(gc, "note_success"), \
         patch.object(gc, "_sleep_with_status", side_effect=lambda s, *a: FakeClock.sleep(s)), \
         patch.object(gc, "_has_keenable_keys", return_value=True), \
         patch.object(bt, "keenable_multi_search_sync", side_effect=fake_keenable), \
         patch.object(gc, "get_provider_client", side_effect=lambda p, k, timeout=None: SimpleNamespace(chat=SimpleNamespace(completions=FakeComp(k, timeout)), close=lambda: None)):
        res = gc.generate_text(
            prompt_97k,
            {
                "kind": "pm_chat",
                "has_media": True,
                "thinking_level": "HIGH",
                "enable_web_tools": True,
                "web_fallback_query": "tooth 36 protocol",
            },
            timeout=360.0,
        )

    assert res is not None and res.text == "OK_LITE_GROUNDED"
    assert "KEENABLE_MARKER_36_PROTOCOL" in (res.grounding_text or "")
    models_called = [m for m, _, _, _, _ in seen_calls]
    assert models_called.count("deepseek-v4.1-flash") == 1
    assert models_called.count("gemini-helium") == 1
    assert models_called.count("gemini-3.8-flash") == 1
    # With generous AR budget (246.2s) + 3.8-flash (53.3s), 30s fast tail reserve jumps cleanly to fast lite
    assert models_called[-1] == "gemini-3.5-flash-lite"
    assert models_called.count("gemini-4-hydrogen") <= 1
    assert "gemini-3.5-flash-lite" in models_called
    lite_call = next(c for c in seen_calls if c[0] == "gemini-3.5-flash-lite")
    assert lite_call[3] >= 30.0, f"Expected >=30s remaining for 3.5-flash-lite, got {lite_call[3]}s; calls={[(m,t,r) for m,_,t,r,_ in seen_calls]}"
    lite_user_txt = next(m["content"] for m in lite_call[4] if m["role"] == "user")
    assert "KEENABLE_MARKER_36_PROTOCOL" in str(lite_user_txt)

    # 2) budget=120s (usable=117.0 >= 90.0) activates fast_tail_reserve (25.74s)
    clock_t[0] = 0.0
    current_usable[0] = 117.0
    helium_503[0] = False
    seen_calls.clear()
    with patch.object(gc, "time", FakeClock), \
         patch.object(gc, "provider_pool", side_effect=fake_pool), \
         patch.object(gc, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)), \
         patch.object(gc, "active_models", side_effect=lambda c: list(c)), \
         patch.object(gc, "note_key_failure", side_effect=fake_note_failure), \
         patch.object(gc, "note_success"), \
         patch.object(gc, "_sleep_with_status", side_effect=lambda s, *a: FakeClock.sleep(s)), \
         patch.object(gc, "get_provider_client", side_effect=lambda p, k, timeout=None: SimpleNamespace(chat=SimpleNamespace(completions=FakeComp(k, timeout)), close=lambda: None)):
        res_120 = gc.generate_text(
            "Клинический случай зуба 36.",
            {"kind": "pm_chat", "has_media": True, "thinking_level": "HIGH"},
            timeout=120.0,
        )
    assert res_120 is not None and res_120.text == "OK_LITE_GROUNDED"
    fast_120 = next(c for c in seen_calls if c[0] == "gemini-3-flash-preview")
    lite_120 = next(c for c in seen_calls if c[0] == "gemini-3.5-flash-lite")
    assert fast_120[3] >= 23.0, f"Expected >=23s remaining when entering fast tail at budget=120s, got {fast_120[3]}s; calls={[(m,t,r) for m,_,t,r,_ in seen_calls]}"
    assert lite_120[3] >= 20.0, f"Expected >=20s remaining for 3.5-flash-lite at budget=120s, got {lite_120[3]}s; calls={[(m,t,r) for m,_,t,r,_ in seen_calls]}"

    # 3) budget=31s oversized (97k) retry skips heavy models immediately straight to fast fallback
    clock_t[0] = 0.0
    current_usable[0] = 29.45
    seen_calls.clear()
    with patch.object(gc, "time", FakeClock), \
         patch.object(gc, "provider_pool", side_effect=fake_pool), \
         patch.object(gc, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)), \
         patch.object(gc, "active_models", side_effect=lambda c: list(c)), \
         patch.object(gc, "note_key_failure", side_effect=fake_note_failure), \
         patch.object(gc, "note_success"), \
         patch.object(gc, "_sleep_with_status", side_effect=lambda s, *a: FakeClock.sleep(s)), \
         patch.object(gc, "get_provider_client", side_effect=lambda p, k, timeout=None: SimpleNamespace(chat=SimpleNamespace(completions=FakeComp(k, timeout)), close=lambda: None)):
        res_31 = gc.generate_text(
            prompt_97k,
            {"kind": "pm_chat", "has_media": True, "thinking_level": "HIGH"},
            timeout=31.0,
        )
    assert res_31 is not None and res_31.text == "OK_LITE_GROUNDED"
    retry_models = [m for m, _, _, _, _ in seen_calls]
    assert retry_models[0] == "gemini-3-flash-preview"
    assert not (set(retry_models) & {"deepseek-v4.1-flash", "gemini-helium", "gemini-3.8-flash", "gemini-4-hydrogen", "gemini-3.6-flash"})


def test_groq_demoted_to_last_resort_and_qwen_purged():
    """Groq sits strictly behind ALL Gemini + Gemma 4 models; Qwen is allowed ONLY as the absolute last tail on vision, triage, and LOW chat."""
    with patch.object(gc, "provider_pool", side_effect=lambda p: ["k"] if p in ("agentrouter", "gemini", "groq") else []):
        checks = [
            ({"kind": "pm_chat", "thinking_level": "HIGH"}, "Какой торк мультиюнит Neodent?"),
            ({"kind": "pm_chat", "thinking_level": "HIGH", "is_quick_reference": True}, "Доза артикаина 12 кг"),
            ({"kind": "pm_chat", "thinking_level": "HIGH"}, "Сложный клинический разбор зуба 36 с кистой"),
            ({"kind": "pm_chat", "thinking_level": "LOW"}, "ок"),
            ({"kind": "pm_web_lookup", "thinking_level": "MEDIUM"}, "Variolink IFU"),
            ({"kind": "response_validator", "primary_provider": "agentrouter"}, None),
            ({"kind": "response_validator", "primary_provider": "gemini"}, None),
            ({"kind": "pm_personalized_outreach", "thinking_level": "MEDIUM"}, None),
            ({"kind": "poll_clinical_review", "thinking_level": "HIGH"}, None),
            ({"kind": "llama_triage"}, None),
            ({"kind": "daemon_memory"}, None),
            ({"kind": "daemon_memory_pm"}, None),
            ({"kind": "protocol_extraction"}, None),
            ({"kind": "assistant_media", "has_media": True}, None),
            ({"kind": "daily"}, None),
        ]
        qwen_tail_ok = {("pm_chat", "LOW"), ("llama_triage", None)}
        for ctx, prompt in checks:
            cas = gc.cascade_for_context(ctx, prompt=prompt)
            groq_idxs = [i for i, (_, p) in enumerate(cas) if p == "groq"]
            gem_idxs = [i for i, (_, p) in enumerate(cas) if p == "gemini"]
            if (ctx.get("kind"), ctx.get("thinking_level")) in qwen_tail_ok:
                assert cas[-2:] == [("openai/gpt-oss-120b", "groq"), ("qwen/qwen3.8-27b", "groq")], f"Unexpected tail in {ctx}: {cas}"
                assert groq_idxs == [len(cas) - 2, len(cas) - 1], f"Groq must be strictly last in {ctx}: {cas}"
            else:
                assert all("qwen" not in m.lower() for m, _ in cas), f"Qwen leaked into {ctx}: {cas}"
                assert groq_idxs == [len(cas) - 1], f"Groq must be strictly last in {ctx}: {cas}"
            assert gem_idxs and max(gem_idxs) < min(groq_idxs), f"Groq ahead of Gemini in {ctx}: {cas}"

        # Quick-ref queries must keep AgentRouter first for native web_search
        qr = gc.cascade_for_context({"kind": "pm_chat", "thinking_level": "HIGH"}, prompt="Какой торк мультиюнит Neodent?")
        assert qr[0][1] == "agentrouter"

        # Vision keeps ALL Gemini models strictly before meta-llama/llama-4-scout, and Qwen strictly last
        vis = gc.cascade_for_context({"kind": "vision"})
        assert vis[-1] == ("qwen/qwen3.8-27b", "groq")
        vis_gem = [i for i, (_, p) in enumerate(vis) if p == "gemini"]
        vis_scout = vis.index(("meta-llama/llama-4-scout-17b-16e-instruct", "groq"))
        assert max(vis_gem) < vis_scout < len(vis) - 1

        # generate_pm_supplement also puts Groq last with zero Qwen
        supp_models = []

        class _FailAllClient:
            def __init__(self, timeout):
                self.chat = SimpleNamespace(completions=self)

            def create(self, **kwargs):
                supp_models.append(kwargs["model"])
                raise RuntimeError("400 invalid argument")

            def close(self):
                pass

        with patch.object(gc, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)), \
             patch.object(gc, "active_models", side_effect=lambda cas: list(cas)), \
             patch.object(gc, "note_key_failure", return_value="request_failed"), \
             patch.object(gc, "get_provider_client", side_effect=lambda p, k, timeout=None: _FailAllClient(timeout)):
            gc.generate_pm_supplement("зуб 36", "ответ", timeout=60.0)
        assert supp_models, "Expected generate_pm_supplement to attempt cascade"
        assert all("qwen" not in m.lower() for m in supp_models)
        assert supp_models[-1] == "openai/gpt-oss-120b"


def test_keenable_multi_search_ru_en_and_clean_empty_fallbacks(tmp_path, monkeypatch):
    import blocking_tools as bt
    import web_lookup as wl

    monkeypatch.setattr(bt, "_KEENABLE_COOLDOWNS_FILE", str(tmp_path / "cd_ru_en.json"))
    bt._KEENABLE_KEY_COOLDOWNS.clear()
    bt._WEB_SEARCH_CACHE.clear()

    class _Resp:
        def __init__(self, payload, status_code=200):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    # 1) Empty Cyrillic query triggers RU->EN fallback via build_scientific_query
    seen_queries = []

    class _RuEnClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, headers=None, json=None, timeout=None):
            if url == "https://api.keenable.ai/v1/search":
                q = json["query"]
                seen_queries.append(q)
                if "sodium hypochlorite" in q.lower():
                    return _Resp({"results": [{"title": "PubMed", "url": "https://pubmed.ncbi.nlm.nih.gov/40000001", "snippet": "NaOCl irrigation protocol 2.5% to 5.25%."}]})
                return _Resp({"results": []})
            return _Resp({"results": []})

    fake_cfg = SimpleNamespace(KEENABLE_API_KEYS=["keen_ru_en_1"], KEENABLE_SEARCH_MODE="pro")
    with patch.dict("sys.modules", {"config": fake_cfg}), \
         patch("httpx.Client", _RuEnClient), \
         patch.object(wl, "build_scientific_query", return_value="sodium hypochlorite irrigation protocol"):
        txt, urls = bt.keenable_multi_search_sync(["гипохлорит натрия протокол ирригации"], max_fetch=0, timeout=20.0)
    assert len(seen_queries) == 2
    assert "sodium hypochlorite" in seen_queries[1].lower()
    assert urls == ["https://pubmed.ncbi.nlm.nih.gov/40000001"]
    assert "NaOCl irrigation protocol" in txt

    # 2) Clean HTTP-200 empty (both RU and EN empty) falls back once to _web_search_sync(..., _skip_keenable=True)
    bt._WEB_SEARCH_CACHE.clear()
    fb_calls = []

    class _EmptyClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, *a, **kw):
            return _Resp({"results": []})

    def _fake_ws(q, max_results=4, timeout=None, _skip_keenable=False):
        fb_calls.append((q, _skip_keenable))
        return ([{"url": "https://pubmed.ncbi.nlm.nih.gov/40000002", "title": "Fallback Study", "text": "Fallback PubMed excerpt."}], [])

    with patch.dict("sys.modules", {"config": fake_cfg}), \
         patch("httpx.Client", _EmptyClient), \
         patch.object(bt, "_web_search_sync", side_effect=_fake_ws):
        txt_fb, urls_fb = bt.keenable_multi_search_sync(["Апексдент состав"], max_fetch=0, timeout=20.0)
    assert len(fb_calls) == 1 and fb_calls[0][1] is True
    assert urls_fb == ["https://pubmed.ncbi.nlm.nih.gov/40000002"]
    assert "Fallback PubMed excerpt." in txt_fb


def test_gpt_sol_fallback_keenable_and_exhaustion_preserves_grounding(tmp_path):
    import blocking_tools as bt
    import requests

    # 1) gpt_sol (use_responses_api=True) runs Fallback Keenable and injects <web_search_results> into /responses input
    posted_payloads = []

    class _FakeResp:
        status_code = 200
        text = ""

        def iter_lines(self):
            yield b'data: {"type": "response.output_text.delta", "delta": "OK_GPT_SOL_GROUNDED"}'
            yield b"data: [DONE]"

        def close(self):
            pass

    def _fake_post(url, headers=None, json=None, stream=False, timeout=None):
        posted_payloads.append(json)
        return _FakeResp()

    with patch.multiple(
        gc,
        BANNED_MODELS_FILE=str(tmp_path / "b.json"),
        BANNED_MODEL_REASONS_FILE=str(tmp_path / "br.json"),
        KEY_COOLDOWN_FILE=str(tmp_path / "kc.json"),
        MODEL_KEY_COOLDOWN_FILE=str(tmp_path / "mkc.json"),
        MODEL_FAILURES_FILE=str(tmp_path / "mf.json"),
    ), \
         patch.object(gc.config, "AGENTROUTER_KEYS", ["sk-ar-sol-1"]), \
         patch.object(gc.config, "AGENTROUTER_MODEL", "openai/gpt-6.2-sol"), \
         patch.object(gc, "provider_pool", side_effect=lambda p: ["sk-ar-sol-1"] if p == "agentrouter" else []), \
         patch.object(gc, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)), \
         patch.object(gc, "active_models", side_effect=lambda cas: list(cas)), \
         patch.object(gc, "_has_keenable_keys", return_value=True), \
         patch.object(bt, "keenable_multi_search_sync", return_value=("SOL_KEENABLE_FACT_35_NCM", ["https://straumann.com/ifu"])), \
         patch.object(gc, "get_provider_client", return_value=SimpleNamespace(close=lambda: None)), \
         patch.object(requests, "post", side_effect=_fake_post), \
         patch.object(gc, "note_success"):
        res = gc.generate_text(
            "Какой торк Neodent?",
            {"kind": "pm_chat", "thinking_level": "HIGH", "enable_web_tools": True, "web_fallback_query": "Neodent multi-unit torque"},
            timeout=120.0,
        )
    assert res is not None and res.text == "OK_GPT_SOL_GROUNDED"
    assert len(posted_payloads) == 1
    assert "SOL_KEENABLE_FACT_35_NCM" in str(posted_payloads[0]["input"])
    assert "SOL_KEENABLE_FACT_35_NCM" in gc.get_last_grounding_text()

    # 2) Full cascade exhaustion after Turn 1 search preserves tool_grounding_ref in get_last_grounding_text()
    t1_calls = [0]

    class _ExhaustClient:
        def __init__(self):
            self.chat = SimpleNamespace(completions=self)

        def create(self, **kwargs):
            t1_calls[0] += 1
            if "tools" in kwargs:
                tc = SimpleNamespace(function=SimpleNamespace(name="web_search", arguments='{"queries": ["Variolink IFU"]}'))
                return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=[tc]), finish_reason="tool_calls")])
            raise RuntimeError("400 invalid argument: upstream failure")

        def close(self):
            pass

    with patch.multiple(
        gc,
        BANNED_MODELS_FILE=str(tmp_path / "b2.json"),
        BANNED_MODEL_REASONS_FILE=str(tmp_path / "br2.json"),
        KEY_COOLDOWN_FILE=str(tmp_path / "kc2.json"),
        MODEL_KEY_COOLDOWN_FILE=str(tmp_path / "mkc2.json"),
        MODEL_FAILURES_FILE=str(tmp_path / "mf2.json"),
    ), \
         patch.object(gc, "cascade_for_context", return_value=[("deepseek-v4.1-flash", "agentrouter")]), \
         patch.object(gc, "provider_pool", side_effect=lambda p: ["sk-ar-1"] if p == "agentrouter" else []), \
         patch.object(gc, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)), \
         patch.object(gc, "active_models", side_effect=lambda cas: list(cas)), \
         patch.object(gc, "_has_keenable_keys", return_value=True), \
         patch.object(bt, "keenable_multi_search_sync", return_value=("EXHAUST_KEENABLE_MARKER_HF_20S", ["https://ivoclar.com/ifu"])), \
         patch.object(gc, "get_provider_client", side_effect=lambda p, k, timeout=None: _ExhaustClient()), \
         patch.object(gc, "note_key_failure", return_value="request_failed"):
        res_fail = gc.generate_text(
            "Variolink Esthetic IFU?",
            {"kind": "pm_chat", "thinking_level": "HIGH", "enable_web_tools": True},
            timeout=120.0,
        )
    assert res_fail is None
    assert "EXHAUST_KEENABLE_MARKER_HF_20S" in gc.get_last_grounding_text()


def test_batch11_keenable_cache_batch_fetch_and_ru_en_threshold(tmp_path, monkeypatch):
    import blocking_tools as bt
    import web_lookup as wl

    monkeypatch.setattr(bt, "_KEENABLE_COOLDOWNS_FILE", str(tmp_path / "cd_b11.json"))
    bt._KEENABLE_KEY_COOLDOWNS.clear()
    bt._WEB_SEARCH_CACHE.clear()

    class _Resp:
        def __init__(self, payload, status_code=200):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    fake_cfg = SimpleNamespace(KEENABLE_API_KEYS=["keen_b11_1"], KEENABLE_SEARCH_MODE="pro", SEARCH_PROVIDER="keenable")

    # 1) Clean-empty cached for 180s (does not re-hit Keenable or _web_search_sync)
    search_hits = [0]
    fb_hits = [0]

    class _EmptyClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, headers=None, json=None, timeout=None):
            search_hits[0] += 1
            return _Resp({"results": []})

    def _empty_fb(q, max_results=4, timeout=None, _skip_keenable=False):
        fb_hits[0] += 1
        return ([], [])

    with patch.dict("sys.modules", {"config": fake_cfg}), \
         patch("httpx.Client", _EmptyClient), \
         patch.object(bt, "_web_search_sync", side_effect=_empty_fb):
        assert bt.keenable_multi_search_sync(["абракадабраксиз"], max_fetch=0, timeout=20.0) == ("", [])
        assert bt.keenable_multi_search_sync(["абракадабраксиз"], max_fetch=0, timeout=20.0) == ("", [])
    assert search_hits[0] == 1 and fb_hits[0] == 1

    # 2) Partial fetch with fetched_ok=1 keeps full 1800s TTL; batched /v1/fetch sends 1 POST for all URLs
    bt._WEB_SEARCH_CACHE.clear()
    fetch_calls = []

    class _BatchFetchClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, headers=None, json=None, timeout=None):
            if url.endswith("/v1/search"):
                return _Resp({"results": [
                    {"title": "Study 1", "url": "https://pubmed.ncbi.nlm.nih.gov/11111", "snippet": "Short 1."},
                    {"title": "Study 2", "url": "https://pubmed.ncbi.nlm.nih.gov/22222", "snippet": "Short 2."},
                ]})
            fetch_calls.append(list(json["urls"]))
            return _Resp({"results": [
                {"url": "https://pubmed.ncbi.nlm.nih.gov/11111", "title": "Study 1", "content": "Extracted detailed clinical evidence " * 8},
                {"url": "https://pubmed.ncbi.nlm.nih.gov/22222", "title": "Study 2", "content": "NO_RELEVANT_INFO"},
            ]})

    with patch.dict("sys.modules", {"config": fake_cfg}), \
         patch("httpx.Client", _BatchFetchClient):
        txt1, urls1 = bt.keenable_multi_search_sync(["MTA pulpotomy"], max_results=2, max_fetch=2, timeout=20.0)
        assert len(fetch_calls) == 1 and len(fetch_calls[0]) == 2
        assert "Extracted detailed clinical evidence" in txt1 and len(urls1) == 2
        # Simulate 300s elapsed: must STILL be a cache hit (>120s partial TTL, <1800s full TTL)
        ck = next(iter(bt._WEB_SEARCH_CACHE))
        entry = bt._WEB_SEARCH_CACHE[ck]
        bt._WEB_SEARCH_CACHE[ck] = (entry[0] - 300.0,) + entry[1:]
        txt2, _ = bt.keenable_multi_search_sync(["MTA pulpotomy"], max_results=2, max_fetch=2, timeout=20.0)
        assert txt2 == txt1 and len(fetch_calls) == 1

    # 3) _web_search_sync._try_keenable skips RU->EN when RU already returned >= 2 results
    bt._WEB_SEARCH_CACHE.clear()
    ws_queries = []

    class _RuGoodClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, headers=None, json=None, timeout=None):
            if url.endswith("/v1/search"):
                ws_queries.append(json["query"])
                return _Resp({"results": [
                    {"title": "R1", "url": "https://pubmed.ncbi.nlm.nih.gov/33333", "snippet": "Detailed RU clinical study 1."},
                    {"title": "R2", "url": "https://pubmed.ncbi.nlm.nih.gov/44444", "snippet": "Detailed RU clinical study 2."},
                ]})
            return _Resp({"results": []})

    with patch.dict("sys.modules", {"config": fake_cfg}), \
         patch("httpx.Client", _RuGoodClient), \
         patch.object(wl, "build_scientific_query", side_effect=AssertionError("RU->EN must be skipped when len(out)>=2")):
        res_ru, errs_ru = bt._web_search_sync("пульпотомия биодентин протокол", max_results=4, timeout=20.0)
    assert not errs_ru and len(res_ru) == 2
    assert len(ws_queries) == 1


def test_smart_20rpd_skips_429_retry_and_sleep_when_tight_budget():
    clock_t = [0.0]
    sleeps = []
    calls = []

    class FakeClock:
        @staticmethod
        def monotonic():
            return clock_t[0]

        @staticmethod
        def time():
            return 1731100000.0 + clock_t[0]

    class FakeComp:
        def __init__(self, key):
            self.key = key

        def create(self, **kwargs):
            m = kwargs["model"]
            calls.append((m, self.key))
            if m == "gemini-helium":
                raise RuntimeError("429 RESOURCE_EXHAUSTED: rate limit")
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="OK_LITE"), finish_reason="stop")]
            )

    with patch.object(gc, "time", FakeClock), \
         patch.object(gc.config, "GOOGLE_KEYS", ["AIzaK1", "AIzaK2", "AIzaK3"]), \
         patch.object(gc.config, "GROQ_KEYS", []), \
         patch.object(gc.config, "AGENTROUTER_KEYS", []), \
         patch.object(gc, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)), \
         patch.object(gc, "active_models", side_effect=lambda cas: list(cas)), \
         patch.object(gc, "note_key_failure", return_value="key_rate_limited"), \
         patch.object(gc, "note_success"), \
         patch.object(gc, "_sleep_with_status", side_effect=lambda s, *a: sleeps.append(s)), \
         patch.object(gc, "get_provider_client", side_effect=lambda p, k, timeout=None: SimpleNamespace(chat=SimpleNamespace(completions=FakeComp(k)), close=lambda: None)), \
         patch.object(gc, "cascade_for_context", return_value=[("gemini-helium", "gemini"), ("gemini-3.5-flash-lite", "gemini")]):
        res = gc.generate_text("вопрос", {"kind": "pm_chat"}, timeout=30.0)
    assert res is not None and res.text == "OK_LITE"
    assert [m for m, _ in calls] == ["gemini-helium", "gemini-3.5-flash-lite"]
    assert sleeps == []
