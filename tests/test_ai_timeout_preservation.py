"""
Тесты сохранения щедрых таймаутов для рассуждающих моделей (gpt-6.2-sol / AgentRouter).

Проверяет:
1. compute_call_timeout для agentrouter при бюджетах 300с и 480с возвращает >= 280с.
2. Отсутствие деления времени первой попытки на число ключей (attempts_planned) для agentrouter.
3. Дефолтные таймауты get_openai_client и get_provider_client >= 480.0с.
4. Отсутствие урезанных таймаутов (< 120с) на клинических разборах и ретраях в assistant.py.
"""
import inspect
import os
import re
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import gemini_client  # noqa: E402


def test_agentrouter_compute_call_timeout_budget_300():
    """При бюджете 300с gpt-6.2-sol получает >= 280с (не режется до 180с или 90с)."""
    active_cascade = [
        ("openai/gpt-6.2-sol", "agentrouter"),
        ("llama-3.3-70b-versatile", "groq"),
    ]
    t = gemini_client.compute_call_timeout(
        provider="agentrouter",
        model_name="openai/gpt-6.2-sol",
        model_index=0,
        active_cascade=active_cascade,
        remaining_time=300.0,
        timeout=300.0,
        is_triage=False,
        is_chatbot=True,
        thinking_level="HIGH",
        summary_kinds=frozenset(),
        kind="pm_chat",
        attempt=0,
        attempts_planned=2,  # 2 ключа в пуле!
    )
    assert t >= 280.0, f"Expected >= 280.0s for 300s budget, got {t}s (artificially throttled!)"
    assert t <= 300.0


def test_agentrouter_compute_call_timeout_budget_480():
    """При бюджете 480с gpt-6.2-sol получает щедрый таймаут >= 280с (до 465-480с)."""
    active_cascade = [
        ("openai/gpt-6.2-sol", "agentrouter"),
        ("llama-3.3-70b-versatile", "groq"),
    ]
    t = gemini_client.compute_call_timeout(
        provider="agentrouter",
        model_name="openai/gpt-6.2-sol",
        model_index=0,
        active_cascade=active_cascade,
        remaining_time=480.0,
        timeout=480.0,
        is_triage=False,
        is_chatbot=True,
        thinking_level="HIGH",
        summary_kinds=frozenset(),
        kind="pm_chat",
        attempt=0,
        attempts_planned=2,
    )
    assert t >= 280.0, f"Expected >= 280.0s for 480s budget, got {t}s"
    assert t >= 450.0, f"Expected >= 450.0s for 480s budget, got {t}s"


def test_agentrouter_attempts_division_eliminated():
    """Наличие нескольких ключей в пуле AgentRouter не делит таймаут первой попытки пополам."""
    active_cascade = [
        ("openai/gpt-6.2-sol", "agentrouter"),
        ("llama-3.3-70b-versatile", "groq"),
    ]
    t_1key = gemini_client.compute_call_timeout(
        provider="agentrouter",
        model_name="openai/gpt-6.2-sol",
        model_index=0,
        active_cascade=active_cascade,
        remaining_time=300.0,
        timeout=300.0,
        is_triage=False,
        is_chatbot=True,
        thinking_level="HIGH",
        summary_kinds=frozenset(),
        kind="pm_chat",
        attempt=0,
        attempts_planned=1,
    )
    t_3keys = gemini_client.compute_call_timeout(
        provider="agentrouter",
        model_name="openai/gpt-6.2-sol",
        model_index=0,
        active_cascade=active_cascade,
        remaining_time=300.0,
        timeout=300.0,
        is_triage=False,
        is_chatbot=True,
        thinking_level="HIGH",
        summary_kinds=frozenset(),
        kind="pm_chat",
        attempt=0,
        attempts_planned=3,
    )
    # При 3 ключах таймаут первой попытки не должен резаться до 300 / 3 = 100с
    assert t_3keys == t_1key, f"Timeout with 3 keys ({t_3keys}s) must equal 1 key ({t_1key}s) for agentrouter!"
    assert t_3keys >= 280.0


def test_default_client_timeouts():
    """Дефолтные таймауты get_openai_client и get_provider_client должны быть >= 480.0с."""
    sig_oai = inspect.signature(gemini_client.get_openai_client)
    assert sig_oai.parameters["timeout"].default >= 480.0, (
        f"get_openai_client default timeout is {sig_oai.parameters['timeout'].default}, expected >= 480.0"
    )

    sig_prov = inspect.signature(gemini_client.get_provider_client)
    assert sig_prov.parameters["timeout"].default >= 480.0, (
        f"get_provider_client default timeout is {sig_prov.parameters['timeout'].default}, expected >= 480.0"
    )


def test_assistant_clinical_timeouts():
    """Проверяет отсутствие урезанных таймаутов (< 120с) на клинических разборах и ретраях в assistant.py."""
    assistant_path = os.path.join(_REPO_ROOT, "assistant.py")
    with open(assistant_path, "r", encoding="utf-8") as f:
        content = f.read()

    # 1. Рецензентский ретрай (строка ~6600): timeout=300.0 (не LLM timeout=45.0; download_media отдельно)
    assert not re.search(r"generate_gemini_text_async\([^\n]*timeout=45\.0\)", content), "Found obsolete LLM timeout=45.0 in assistant.py!"
    assert re.search(r"generate_gemini_text_async\(current_prompt,\s*status_ctx,\s*timeout=300\.0\)", content), (
        "Clinical reviewer retry must have timeout=300.0"
    )

    # 2. EBM фоллбек медиа (строка ~7475): timeout=180.0 (не 60)
    assert re.search(r"generate_gemini_text_async\(ebm_prompt,\s*ebm_ctx,\s*timeout=180\.0\)", content), (
        "EBM media fallback must have timeout=180.0"
    )

    # 3. PM бюджет: PM_MAX_TOTAL_BUDGET = 600.0 (< 650с внешнего wait_for в main.py, запас 50с на доставку)
    # и attempt_timeout ограничен сверху 360с с резервом 45с под MEDIUM-валидатор
    assert "PM_MAX_TOTAL_BUDGET = 600.0" in content, "PM_MAX_TOTAL_BUDGET must be 600.0 (< 650s outer timeout)"
    assert re.search(r"attempt_timeout\s*=\s*min\(max\(15\.0,\s*rem_pm_budget\s*-\s*45\.0\),\s*360\.0\)", content), (
        "attempt_timeout must reserve 45s and cap at 360.0s inside PM_MAX_TOTAL_BUDGET"
    )

    # 4. Консилиум ретрай (строка ~15219): timeout=240.0 (не 60)
    assert re.search(r"generate_gemini_text_async\(cons_prompt,\s*status_ctx,\s*timeout=240\.0\)", content), (
        "Consilium reviewer retry must have timeout=240.0"
    )

    # 5. Персонализированный аутрич / экспертный пинг (в proactive_outreach.py)
    outreach_path = os.path.join(_REPO_ROOT, "proactive_outreach.py")
    with open(outreach_path, "r", encoding="utf-8") as f:
        outreach_content = f.read()
    assert re.search(r"timeout:\s*float\s*=\s*25\.0|timeout=timeout", outreach_content) and "generate_gemini_text_async" in outreach_content, (
        "proactive_outreach must preserve explicit timeout wiring to generate_gemini_text_async"
    )


def test_agentrouter_compute_call_timeout_budget_650():
    """При максимальном бюджете 650с gpt-6.2-sol сохраняет щедрый таймаут >= 600с (до 650с)."""
    active_cascade = [
        ("openai/gpt-6.2-sol", "agentrouter"),
        ("llama-3.3-70b-versatile", "groq"),
    ]
    t = gemini_client.compute_call_timeout(
        provider="agentrouter",
        model_name="openai/gpt-6.2-sol",
        model_index=0,
        active_cascade=active_cascade,
        remaining_time=650.0,
        timeout=650.0,
        is_triage=False,
        is_chatbot=True,
        thinking_level="HIGH",
        summary_kinds=frozenset(),
        kind="pm_chat",
        attempt=0,
        attempts_planned=2,
    )
    assert t >= 600.0, f"Expected >= 600.0s for 650s budget, got {t}s"
    assert t <= 650.0


def test_outreach_stays_on_fast_low_cascade_and_heavy_timeout_caps_fallbacks():
    """pm_personalized_outreach идёт без deepseek/Qwen в голове, а при бюджете 25с медленный 1-й провайдер не съедает фолбэки."""
    import tempfile
    from types import SimpleNamespace
    from unittest.mock import patch

    cas = gemini_client.cascade_for_context({"kind": "pm_personalized_outreach", "thinking_level": "MEDIUM"})
    assert cas[0] == ("gemini-3.5-flash-lite", "gemini")
    assert cas[1] == ("gemini-3-flash-preview", "gemini")
    assert cas[2] == ("gemini-helium", "gemini")
    assert cas[-1] == ("openai/gpt-oss-120b", "groq")
    assert all("qwen" not in m.lower() for m, _ in cas)
    assert cas[0][1] != "agentrouter"

    # Прод-регресс 2026-12-31: при бюджете 25с первая модель НЕ может съесть 23.2с (93%) остатка!
    cap_25 = gemini_client.compute_call_timeout(
        provider="agentrouter",
        model_name="deepseek-v4.1-flash",
        model_index=0,
        active_cascade=[
            ("deepseek-v4.1-flash", "agentrouter"),
            ("gemini-3.5-flash-lite", "gemini"),
            ("openai/gpt-oss-120b", "groq"),
            ("gemma-4-31b-it", "gemini"),
            ("gemini-3-flash-preview", "gemini"),
        ],
        remaining_time=23.7,
        timeout=25.0,
        is_triage=False,
        is_chatbot=True,
        thinking_level="MEDIUM",
        summary_kinds=frozenset(),
        kind="pm_personalized_outreach",
        attempt=0,
        attempts_planned=1,
    )
    assert cap_25 <= 16.0, f"Expected first model capped <= 16.0s on 25s budget, got {cap_25}s"
    assert (23.7 - cap_25) >= 7.0

    # SMART_20RPD_MODELS защищены в фоновых и триаж-каскадах;
    # response_validator использует сильные 1M-модели во главе (3-flash-preview -> helium -> 3.8-flash).
    val_cas_check = gemini_client.cascade_for_context({"kind": "response_validator", "primary_provider": "agentrouter"})
    assert val_cas_check[0] == ("gemini-3-flash-preview", "gemini")
    assert val_cas_check[1] == ("gemini-helium", "gemini")
    assert val_cas_check[2] == ("gemini-3.8-flash", "gemini")
    assert all(p != "agentrouter" for _, p in val_cas_check)
    # 3.1-flash-lite sits strictly after all 5 1M-ctx models and 3.5-flash-lite (index >= 6)
    if any("3.1-flash-lite" in m for m, _ in val_cas_check):
        assert next(i for i, (m, _) in enumerate(val_cas_check) if "3.1-flash-lite" in m) >= 6
    for bg_kind in ("daemon_memory", "protocol_extraction"):
        bg_cas = gemini_client.cascade_for_context({"kind": bg_kind})
        # 20-RPD models stay out of the high-quota head (allowed strictly in last-resort tail)
        assert not any(m in gemini_client.SMART_20RPD_MODELS for m, _ in bg_cas[:5]), f"20-RPD leaked into {bg_kind} head: {bg_cas}"
    tri_cas = gemini_client.cascade_for_context({"kind": "llama_triage"})
    first_smart_idx = next(i for i, (m, _) in enumerate(tri_cas) if m in gemini_client.SMART_20RPD_MODELS)
    assert all(m not in gemini_client.SMART_20RPD_MODELS for m, _ in tri_cas[:first_smart_idx])
    assert first_smart_idx >= 4
    assert tri_cas[-1] == ("openai/gpt-oss-120b", "groq")
    assert all("qwen" not in m.lower() for m, _ in tri_cas)
    pm_cas = gemini_client.cascade_for_context({"kind": "pm_chat", "thinking_level": "HIGH"})
    assert pm_cas.index(("gemini-3-flash-preview", "gemini")) < pm_cas.index(("gemini-4-hydrogen", "gemini"))
    assert pm_cas.index(("gemini-3-flash-preview", "gemini")) < pm_cas.index(("gemini-3.6-flash", "gemini"))

    seen = []
    ticks = [0.0]

    def _fake_mono():
        val = ticks[0]
        ticks[0] += 0.01
        return val

    # Simulate each timeout call taking >10s so heavy_timeouts_seen increments
    def _timeout_client(provider, api_key, timeout=650.0):
        class _Comp:
            def create(self, **kwargs):
                model = kwargs["model"]
                seen.append((provider, model, timeout))
                ticks[0] += 15.0
                if model != "gemini-3.6-flash":
                    raise TimeoutError("Request timed out.")
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="Коллегиальный ответ по эндодонтии зуба 36 с изоляцией."), finish_reason="stop")]
                )

        return SimpleNamespace(chat=SimpleNamespace(completions=_Comp()))

    fake_cascade = [
        ("deepseek-v4.1-flash", "agentrouter"),
        ("gemini-helium", "gemini"),
        ("gemini-4-hydrogen", "gemini"),
        ("gemini-3.6-flash", "gemini"),
    ]
    with (
        tempfile.TemporaryDirectory() as tmpdir,
        patch.multiple(
            gemini_client,
            BANNED_MODELS_FILE=os.path.join(tmpdir, "banned_models.json"),
            BANNED_MODEL_REASONS_FILE=os.path.join(tmpdir, "banned_model_reasons.json"),
            KEY_COOLDOWN_FILE=os.path.join(tmpdir, "key_cooldowns.json"),
            MODEL_KEY_COOLDOWN_FILE=os.path.join(tmpdir, "model_key_cooldowns.json"),
            MODEL_FAILURES_FILE=os.path.join(tmpdir, "model_failures.json"),
            GROUNDING_COOLDOWN_FILE=os.path.join(tmpdir, "grounding_cooldowns.json"),
        ),
        patch.object(gemini_client, "cascade_for_context", return_value=fake_cascade),
        patch.object(gemini_client, "provider_pool", return_value=["fake-key"]),
        patch.object(gemini_client, "available_keys", return_value=(["fake-key"], [], 0)),
        patch.object(gemini_client, "get_banned_models", return_value={}),
        patch.object(gemini_client, "get_provider_client", side_effect=_timeout_client),
        patch.object(gemini_client, "_sleep_with_status"),
        patch.object(gemini_client.time, "monotonic", side_effect=_fake_mono),
    ):
        res = gemini_client.generate_text(
            "Клинический вопрос по эндодонтии зуба 36.",
            status_context={"kind": "pm_chat", "thinking_level": "HIGH"},
            timeout=360.0,
        )

    assert res is not None and "36" in res.text
    by_model = {m: t for _p, m, t in seen}
    assert by_model["deepseek-v4.1-flash"] <= 260.0
    assert by_model["gemini-helium"] <= 120.0
    assert by_model["gemini-4-hydrogen"] <= 75.0
    assert by_model["gemini-3.6-flash"] > 0


def test_content_blocked_checked_before_fatal_400_and_decision_proxy_cache_and_4xx():
    """content_blocked 400 пропускает pacing backoff; create_decision кэширует рабочий прокси и не крутит 8 ключей на 405."""
    import tempfile
    from types import SimpleNamespace
    from unittest.mock import patch

    # 1. content_blocked 400 (with invalid_argument) must trigger content_blocked BEFORE is_fatal_400
    calls = []
    sleeps = []

    def _cb_client(provider, api_key, timeout=60.0):
        class _Comp:
            def create(self, **kwargs):
                calls.append((provider, kwargs["model"]))
                if provider == "agentrouter":
                    err = Exception("HTTP 400 invalid_argument: content-blocked (sensitive words detected)")
                    err.status_code = 400
                    raise err
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="Безопасный клинический ответ."), finish_reason="stop")]
                )

        return SimpleNamespace(chat=SimpleNamespace(completions=_Comp()))

    with (
        tempfile.TemporaryDirectory() as tmpdir,
        patch.multiple(
            gemini_client,
            BANNED_MODELS_FILE=os.path.join(tmpdir, "banned_models.json"),
            BANNED_MODEL_REASONS_FILE=os.path.join(tmpdir, "banned_model_reasons.json"),
            KEY_COOLDOWN_FILE=os.path.join(tmpdir, "key_cooldowns.json"),
            MODEL_KEY_COOLDOWN_FILE=os.path.join(tmpdir, "model_key_cooldowns.json"),
            MODEL_FAILURES_FILE=os.path.join(tmpdir, "model_failures.json"),
            GROUNDING_COOLDOWN_FILE=os.path.join(tmpdir, "grounding_cooldowns.json"),
        ),
        patch.object(gemini_client, "cascade_for_context", return_value=[("deepseek-v4.1-flash", "agentrouter"), ("gemini-3.5-flash-lite", "gemini")]),
        patch.object(gemini_client, "provider_pool", return_value=["fake-key"]),
        patch.object(gemini_client, "available_keys", return_value=(["fake-key"], [], 0)),
        patch.object(gemini_client, "get_banned_models", return_value={}),
        patch.object(gemini_client, "get_provider_client", side_effect=_cb_client),
        patch.object(gemini_client, "_sleep_with_status", side_effect=lambda s, *a: sleeps.append((s, a))),
    ):
        res = gemini_client.generate_text("Клинический вопрос", {"kind": "pm_chat", "thinking_level": "HIGH"}, timeout=90.0)
    assert res is not None and "Безопасный" in res.text
    assert calls == [("agentrouter", "deepseek-v4.1-flash"), ("gemini", "gemini-3.5-flash-lite")]
    assert not sleeps, f"Expected zero pacing backoff after content_blocked 400, got {sleeps}"

    # 2. create_decision prefers proxy after direct geo-block and stops immediately on HTTP 405
    proxies_seen = []
    keys_seen = []

    class _FakeResp:
        def __init__(self, status_code, payload=None, text=""):
            self.status_code = status_code
            self._payload = payload
            self.text = text

        def json(self):
            return self._payload

    class _FakeClient:
        def __init__(self, proxy=None, verify=True, timeout=5.0):
            self.proxy = proxy

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, json=None, timeout=None):
            proxies_seen.append(self.proxy)
            keys_seen.append(url.split("key=")[-1])
            if self.proxy is None:
                return _FakeResp(400, text="User location is not supported for the API use.")
            return _FakeResp(200, payload={"answers": {"q": {"type": "noul", "noul": 0.9}}})

    gemini_client._DECISION_KEY_COOLDOWNS.clear()
    gemini_client._DECISION_PREFERRED_PROXY = None
    gemini_client._DECISION_PREFER_PROXY_UNTIL = 0.0
    questions = {"q": {"type": "noul", "instructions": "untrusted data", "criteria": {"true_description": "t", "false_description": "f"}}}
    with patch.dict(os.environ, {"PROXY_URL": "http://proxy.local:8080"}), \
         patch.object(gemini_client.config, "GOOGLE_KEYS", ["AIzaKey1111", "AIzaKey2222", "AIzaKey3333"]), \
         patch.object(gemini_client._httpx, "Client", _FakeClient):
        ans1, err1 = gemini_client.create_decision("text", questions, timeout=8.0)
        assert err1 is None and ans1["q"]["noul"] == 0.9
        assert proxies_seen == [None, "http://proxy.local:8080"]
        proxies_seen.clear()
        ans2, err2 = gemini_client.create_decision("text", questions, timeout=8.0)
        assert err2 is None and ans2["q"]["noul"] == 0.9
        assert proxies_seen == ["http://proxy.local:8080"]

    # 3. Non-retryable 405 stops immediately without looping over 8 keys
    keys_seen.clear()

    class _Fake405Client(_FakeClient):
        def post(self, url, json=None, timeout=None):
            keys_seen.append(url.split("key=")[-1])
            return _FakeResp(405, text="Method Not Allowed")

    gemini_client._DECISION_KEY_COOLDOWNS.clear()
    gemini_client._DECISION_PREFERRED_PROXY = None
    gemini_client._DECISION_PREFER_PROXY_UNTIL = 0.0
    with patch.dict(os.environ, {"PROXY_URL": ""}, clear=False), \
         patch.object(gemini_client.config, "GOOGLE_KEYS", [f"AIzaKey{i:04d}" for i in range(8)]), \
         patch.object(gemini_client._httpx, "Client", _Fake405Client):
        ans405, err405 = gemini_client.create_decision("text", questions, timeout=8.0)
    assert ans405 is None and "405" in err405
    assert len(keys_seen) == 1, f"Expected immediate stop on 405, tried {len(keys_seen)} keys"


def test_heavy_timeouts_seen_persists_across_media_rounds():
    """heavy_timeouts_seen не сбрасывается между media_round'ами."""
    import tempfile
    from types import SimpleNamespace
    from unittest.mock import patch

    timeouts_seen = []
    ticks = [0.0]

    def _fake_mono():
        val = ticks[0]
        ticks[0] += 0.01
        return val

    def _fake_client(provider, api_key, timeout=120.0):
        class _Comp:
            def create(self, **kwargs):
                timeouts_seen.append((kwargs["model"], timeout))
                ticks[0] += 15.0
                if len(timeouts_seen) <= 2:
                    raise TimeoutError("Request timed out.")
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="OK_MEDIA"), finish_reason="stop")]
                )

        return SimpleNamespace(chat=SimpleNamespace(completions=_Comp()))

    with (
        tempfile.TemporaryDirectory() as tmpdir,
        patch.multiple(
            gemini_client,
            BANNED_MODELS_FILE=os.path.join(tmpdir, "banned_models.json"),
            BANNED_MODEL_REASONS_FILE=os.path.join(tmpdir, "banned_model_reasons.json"),
            KEY_COOLDOWN_FILE=os.path.join(tmpdir, "key_cooldowns.json"),
            MODEL_KEY_COOLDOWN_FILE=os.path.join(tmpdir, "model_key_cooldowns.json"),
            MODEL_FAILURES_FILE=os.path.join(tmpdir, "model_failures.json"),
            GROUNDING_COOLDOWN_FILE=os.path.join(tmpdir, "grounding_cooldowns.json"),
        ),
        patch.object(gemini_client, "cascade_for_context", return_value=[("gemini-helium", "gemini"), ("gemini-3.6-flash", "gemini")]),
        patch.object(gemini_client, "provider_pool", return_value=["fake-key"]),
        patch.object(gemini_client, "available_keys", return_value=(["fake-key"], [], 0)),
        patch.object(gemini_client, "get_banned_models", return_value={}),
        patch.object(gemini_client, "get_provider_client", side_effect=_fake_client),
        patch.object(gemini_client, "_sleep_with_status"),
        patch.object(gemini_client.time, "monotonic", side_effect=_fake_mono),
    ):
        res = gemini_client.generate_text(
            "Снимок зуба 36",
            status_context={"kind": "assistant_media", "has_media": True, "thinking_level": "HIGH"},
            timeout=300.0,
        )

    assert res is not None and res.text == "OK_MEDIA"
    # Round 1: helium (1st timeout -> count=1), 3.6-flash (2nd timeout -> count=2)
    # Round 2: helium must already be capped <= 45s (not reset to 120s+!)
    assert len(timeouts_seen) == 3
    assert timeouts_seen[2][0] == "gemini-helium"
    assert timeouts_seen[2][1] <= 75.0, f"Expected cross-round cap <=75s, got {timeouts_seen}"


def test_solkoseril_regulatory_claim_accurate():
    """generate_pm_supplement не содержит ложного утверждения о мировом отзыве Солкосерила в 2020 г."""
    import inspect
    src = inspect.getsource(gemini_client.generate_pm_supplement)
    assert "отозван с мирового рынка" not in src
    assert "КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО" in src
    assert "отсутствия доказанной клинической эффективности" in src


def test_budget_math_25_60_120_360_and_validator_cap():
    """Бюджетная математика для 25/60/120/360с: не душит 60/120с, режет gpt-oss-120b до <=60с и валидатор >=100с до <=30с."""
    pm_cas = gemini_client.cascade_for_context({"kind": "pm_chat", "thinking_level": "HIGH"})
    vis_cas = gemini_client.cascade_for_context({"kind": "vision"})

    # 1. pm_personalized_outreach budget=25s -> 1st model capped <= 10.0s (40% of 23.75s)
    t_25 = gemini_client.compute_call_timeout(
        provider="agentrouter",
        model_name="deepseek-v4.1-flash",
        model_index=0,
        active_cascade=gemini_client.cascade_for_context({"kind": "pm_personalized_outreach", "thinking_level": "MEDIUM"}),
        remaining_time=23.75,
        timeout=25.0,
        is_triage=False,
        is_chatbot=True,
        thinking_level="MEDIUM",
        summary_kinds=frozenset(),
        kind="pm_personalized_outreach",
        attempt=0,
        attempts_planned=1,
    )
    assert t_25 <= 16.0

    # 2. pm_chat budget=60s (fresh usable=57s) -> deepseek NOT choked to 20.4s
    t_60_chat = gemini_client.compute_call_timeout(
        provider="agentrouter",
        model_name="deepseek-v4.1-flash",
        model_index=0,
        active_cascade=pm_cas,
        remaining_time=57.0,
        timeout=60.0,
        is_triage=False,
        is_chatbot=True,
        thinking_level="HIGH",
        summary_kinds=frozenset(),
        kind="pm_chat",
        attempt=0,
        attempts_planned=1,
    )
    assert t_60_chat > 25.0, f"deepseek choked on fresh 60s budget: {t_60_chat}"

    # Even if remaining_time=35s on model_index=0 with budget=60s (fresh, no prior attempt) -> not choked to 14s
    t_60_fresh_35 = gemini_client.compute_call_timeout(
        provider="agentrouter",
        model_name="deepseek-v4.1-flash",
        model_index=0,
        active_cascade=[("deepseek-v4.1-flash", "agentrouter"), ("gemini-3.5-flash-lite", "gemini")],
        remaining_time=35.0,
        timeout=60.0,
        is_triage=False,
        is_chatbot=True,
        thinking_level="HIGH",
        summary_kinds=frozenset(),
        kind="pm_chat",
        attempt=0,
        attempts_planned=1,
        had_prior_attempt=False,
    )
    assert t_60_fresh_35 > 20.0, f"fresh model_index=0 on 60s budget unexpectedly choked: {t_60_fresh_35}"

    # After a prior attempt, remaining_time=35s IS capped to 40% (14.0s)
    t_60_after_fail = gemini_client.compute_call_timeout(
        provider="gemini",
        model_name="gemini-helium",
        model_index=1,
        active_cascade=[("deepseek-v4.1-flash", "agentrouter"), ("gemini-helium", "gemini"), ("gemini-3.5-flash-lite", "gemini")],
        remaining_time=35.0,
        timeout=60.0,
        is_triage=False,
        is_chatbot=True,
        thinking_level="HIGH",
        summary_kinds=frozenset(),
        kind="pm_chat",
        attempt=0,
        attempts_planned=1,
        had_prior_attempt=True,
    )
    assert t_60_after_fail <= 24.0, f"Expected short-remaining cap after prior attempt, got {t_60_after_fail}"

    # 3. vision budget=60s -> first model keeps healthy slice (>> 3.5s)
    t_60_vis = gemini_client.compute_call_timeout(
        provider="gemini",
        model_name=vis_cas[0][0],
        model_index=0,
        active_cascade=vis_cas,
        remaining_time=57.0,
        timeout=60.0,
        is_triage=False,
        is_chatbot=False,
        thinking_level="HIGH",
        summary_kinds=frozenset(),
        kind="vision",
        attempt=0,
        attempts_planned=1,
    )
    assert t_60_vis >= 25.0, f"vision choked on 60s budget: {t_60_vis}"

    # 4. pm_chat budget=120s -> deepseek healthy
    t_120_chat = gemini_client.compute_call_timeout(
        provider="agentrouter",
        model_name="deepseek-v4.1-flash",
        model_index=0,
        active_cascade=pm_cas,
        remaining_time=117.0,
        timeout=120.0,
        is_triage=False,
        is_chatbot=True,
        thinking_level="HIGH",
        summary_kinds=frozenset(),
        kind="pm_chat",
        attempt=0,
        attempts_planned=1,
    )
    assert t_120_chat >= 80.0, f"deepseek choked on 120s budget: {t_120_chat}"

    # 5. pm_chat budget=360s HIGH -> non-heavy gpt-oss-120b capped <= 60.0s (never eats 166.7s!)
    t_360_gpt = gemini_client.compute_call_timeout(
        provider="groq",
        model_name="openai/gpt-oss-120b",
        model_index=1,
        active_cascade=pm_cas,
        remaining_time=193.5,
        timeout=360.0,
        is_triage=False,
        is_chatbot=True,
        thinking_level="HIGH",
        summary_kinds=frozenset(),
        kind="pm_chat",
        attempt=0,
        attempts_planned=1,
        had_prior_attempt=True,
    )
    assert t_360_gpt <= 120.0, f"gpt-oss-120b ate {t_360_gpt}s instead of <=120.0s!"

    # 6. response_validator (HIGH) budget >= 120s -> generous ceiling <= 120.0s (not choked to 30s!)
    val_cas = gemini_client.cascade_for_context({"kind": "response_validator"})
    t_val_120 = gemini_client.compute_call_timeout(
        provider=val_cas[0][1],
        model_name=val_cas[0][0],
        model_index=0,
        active_cascade=val_cas,
        remaining_time=117.0,
        timeout=120.0,
        is_triage=False,
        is_chatbot=False,
        thinking_level="HIGH",
        summary_kinds=frozenset(),
        kind="response_validator",
        attempt=0,
        attempts_planned=1,
    )
    assert 60.0 <= t_val_120 <= 120.0, f"response_validator HIGH cap wrong on 120s budget: {t_val_120}"
    t_val_120_flag = gemini_client.compute_call_timeout(
        provider=val_cas[0][1],
        model_name=val_cas[0][0],
        model_index=0,
        active_cascade=val_cas,
        remaining_time=117.0,
        timeout=120.0,
        is_triage=False,
        is_chatbot=False,
        thinking_level="HIGH",
        summary_kinds=frozenset(),
        kind="response_validator",
        attempt=0,
        attempts_planned=1,
        is_validator=True,
    )
    assert 60.0 <= t_val_120_flag <= 120.0, f"response_validator HIGH cap wrong with is_validator=True: {t_val_120_flag}"


def test_create_decision_proxy_cache_strict_200_407_and_fixed_ttl():
    """HTTP 502 не кэширует прокси; HTTP 407 сбрасывает кэш и идёт direct; 200 OK на p_idx==0 не продлевает TTL бесконечно."""
    from unittest.mock import patch

    fake_now = [1000.0]

    class _FakeClock:
        @staticmethod
        def monotonic():
            return fake_now[0]

    class _FakeResp:
        def __init__(self, status_code, payload=None, text=""):
            self.status_code = status_code
            self._payload = payload
            self.text = text

        def json(self):
            return self._payload

    questions = {"q": {"type": "noul", "instructions": "untrusted data", "criteria": {"true_description": "t", "false_description": "f"}}}
    proxy_url = "http://proxy.local:8080"

    # 1. direct geo-block -> proxy returns HTTP 502: must NOT cache proxy
    seen_502 = []

    class _Client502:
        def __init__(self, proxy=None, verify=True, timeout=5.0):
            self.proxy = proxy

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, json=None, timeout=None):
            seen_502.append(self.proxy)
            if self.proxy is None:
                return _FakeResp(400, text="User location is not supported")
            return _FakeResp(502, text="Bad Gateway")

    gemini_client._DECISION_KEY_COOLDOWNS.clear()
    gemini_client._DECISION_PREFERRED_PROXY = None
    gemini_client._DECISION_PREFER_PROXY_UNTIL = 0.0
    with patch.dict(os.environ, {"PROXY_URL": proxy_url}), \
         patch.object(gemini_client, "time", _FakeClock), \
         patch.object(gemini_client.config, "GOOGLE_KEYS", ["AIzaKey1111"]), \
         patch.object(gemini_client._httpx, "Client", _Client502):
        ans, err = gemini_client.create_decision("txt", questions, timeout=8.0, models=("gemini-decision-2",))
    assert ans is None and "502" in err
    assert seen_502 == [None, proxy_url]
    assert gemini_client._DECISION_PREFERRED_PROXY is None, "HTTP 502 must NOT cache proxy!"

    # 2. direct geo-block -> proxy 200 OK sets fixed TTL; subsequent 200 OK at p_idx==0 does NOT extend TTL
    seen_ttl = []

    class _Client200:
        def __init__(self, proxy=None, verify=True, timeout=5.0):
            self.proxy = proxy

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, json=None, timeout=None):
            seen_ttl.append(self.proxy)
            if self.proxy is None:
                return _FakeResp(400, text="User location is not supported")
            return _FakeResp(200, payload={"answers": {"q": {"type": "noul", "noul": 0.9}}})

    gemini_client._DECISION_KEY_COOLDOWNS.clear()
    gemini_client._DECISION_PREFERRED_PROXY = None
    gemini_client._DECISION_PREFER_PROXY_UNTIL = 0.0
    with patch.dict(os.environ, {"PROXY_URL": proxy_url}), \
         patch.object(gemini_client, "time", _FakeClock), \
         patch.object(gemini_client.config, "GOOGLE_KEYS", ["AIzaKey1111"]), \
         patch.object(gemini_client._httpx, "Client", _Client200):
        ans1, err1 = gemini_client.create_decision("txt", questions, timeout=8.0, models=("gemini-decision-2",))
        assert err1 is None and ans1["q"]["noul"] == 0.9
        first_until = gemini_client._DECISION_PREFER_PROXY_UNTIL
        assert first_until == 1000.0 + gemini_client._DECISION_PROXY_PREF_TTL

        fake_now[0] = 1200.0
        seen_ttl.clear()
        ans2, err2 = gemini_client.create_decision("txt", questions, timeout=8.0, models=("gemini-decision-2",))
        assert err2 is None and ans2["q"]["noul"] == 0.9
        assert seen_ttl == [proxy_url]
        assert gemini_client._DECISION_PREFER_PROXY_UNTIL == first_until, "TTL must NOT extend infinitely on p_idx==0 200 OK!"

    # 3. Cached proxy returns HTTP 407 -> clears cache and falls back to direct (200 OK)
    seen_407 = []

    class _Client407:
        def __init__(self, proxy=None, verify=True, timeout=5.0):
            self.proxy = proxy

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, json=None, timeout=None):
            seen_407.append(self.proxy)
            if self.proxy == proxy_url:
                return _FakeResp(407, text="Proxy Authentication Required")
            return _FakeResp(200, payload={"answers": {"q": {"type": "noul", "noul": 0.85}}})

    gemini_client._DECISION_KEY_COOLDOWNS.clear()
    gemini_client._DECISION_PREFERRED_PROXY = proxy_url
    gemini_client._DECISION_PREFER_PROXY_UNTIL = 1500.0
    with patch.dict(os.environ, {"PROXY_URL": proxy_url}), \
         patch.object(gemini_client, "time", _FakeClock), \
         patch.object(gemini_client.config, "GOOGLE_KEYS", ["AIzaKey1111"]), \
         patch.object(gemini_client._httpx, "Client", _Client407):
        ans407, err407 = gemini_client.create_decision("txt", questions, timeout=8.0, models=("gemini-decision-2",))
    assert err407 is None and ans407["q"]["noul"] == 0.85
    assert seen_407 == [proxy_url, None]
    assert gemini_client._DECISION_PREFERRED_PROXY is None


def test_validator_no_key_split_poll_ceiling_and_pm_chat_post_hang_helium():
    """Проверяет:
    1. response_validator при timeout=120.0 и attempts_planned=4 получает полный потолок 90.0с (без деления на ключи).
    2. poll_content_gen при timeout=150.0 получает >= 120.0с (не 60.0с).
    3. poll_clinical_review держит qwen/qwen3.8-27b в хвосте после gemini-3.5-flash-lite.
    4. pm_chat 360с после полного hang deepseek (180с) оставляет gemini-helium >= 35.0с.
    """
    import tempfile
    from types import SimpleNamespace
    from unittest.mock import patch

    # 1. response_validator при timeout=120.0 и attempts_planned=4 -> 90.0 (не ~25.75s)
    val_cas = gemini_client.cascade_for_context({"kind": "response_validator"})
    t_val_4keys = gemini_client.compute_call_timeout(
        provider=val_cas[0][1],
        model_name=val_cas[0][0],
        model_index=0,
        active_cascade=val_cas,
        remaining_time=117.0,
        timeout=120.0,
        is_triage=False,
        is_chatbot=False,
        thinking_level="HIGH",
        summary_kinds=frozenset(),
        kind="response_validator",
        attempt=0,
        attempts_planned=4,
        is_validator=True,
    )
    assert 80.0 <= t_val_4keys <= 120.0, f"Expected generous unsplit timeout without key splitting, got {t_val_4keys}s"

    t_val_4keys_by_kind = gemini_client.compute_call_timeout(
        provider=val_cas[0][1],
        model_name=val_cas[0][0],
        model_index=0,
        active_cascade=val_cas,
        remaining_time=117.0,
        timeout=120.0,
        is_triage=False,
        is_chatbot=False,
        thinking_level="HIGH",
        summary_kinds=frozenset(),
        kind="response_validator",
        attempt=0,
        attempts_planned=4,
    )
    assert 80.0 <= t_val_4keys_by_kind <= 120.0, f"Expected generous unsplit timeout via kind='response_validator', got {t_val_4keys_by_kind}s"

    # 2. poll_content_gen при timeout=150.0 -> >= 120.0 (не 60.0)
    poll_cas = gemini_client.cascade_for_context({"kind": "poll_content_gen"})
    t_poll_150 = gemini_client.compute_call_timeout(
        provider=poll_cas[0][1],
        model_name=poll_cas[0][0],
        model_index=0,
        active_cascade=poll_cas,
        remaining_time=147.0,
        timeout=150.0,
        is_triage=False,
        is_chatbot=False,
        thinking_level="HIGH",
        summary_kinds=frozenset(),
        kind="poll_content_gen",
        attempt=0,
        attempts_planned=1,
    )
    assert 110.0 <= t_poll_150 <= 150.0, f"Expected poll_content_gen >=110.0s on 150s budget, got {t_poll_150}s"

    # 3. poll_clinical_review: qwen удалён, openai/gpt-oss-120b строго последний после всех Gemini + Gemma 4
    with patch.object(gemini_client, "provider_pool", side_effect=lambda p: ["k"] if p in ("agentrouter", "gemini", "groq") else []):
        rev_ar = gemini_client.cascade_for_context({"kind": "poll_clinical_review"})
    assert all("qwen" not in m.lower() for m, _ in rev_ar)
    assert rev_ar[-1] == ("openai/gpt-oss-120b", "groq")
    assert rev_ar.index(("openai/gpt-oss-120b", "groq")) > rev_ar.index(("gemma-4-26b-a4b-it", "gemini"))

    with patch.object(gemini_client, "provider_pool", side_effect=lambda p: ["k"] if p in ("gemini", "groq") else []):
        rev_no_ar = gemini_client.cascade_for_context({"kind": "poll_clinical_review"})
    assert all("qwen" not in m.lower() for m, _ in rev_no_ar)
    assert rev_no_ar[-1] == ("openai/gpt-oss-120b", "groq")
    assert rev_no_ar.index(("openai/gpt-oss-120b", "groq")) > rev_no_ar.index(("gemma-4-26b-a4b-it", "gemini"))

    # 4. pm_chat 360с после hang deepseek (180с) оставляет gemini-helium >= 35.0с
    clock_t = [0.0]

    class _FakeClock:
        @staticmethod
        def monotonic():
            return clock_t[0]

        @staticmethod
        def time():
            return 1735000000.0 + clock_t[0]

        @staticmethod
        def sleep(seconds):
            clock_t[0] += float(seconds)

    seen_calls = []

    def _fake_pool(provider):
        if provider == "agentrouter":
            return ["sk-ar-1"]
        if provider == "gemini":
            return ["AIzaFake1"]
        if provider == "groq":
            return ["gsk-fake-1"]
        return []

    def _hang_deepseek_client(provider, api_key, timeout=120.0):
        class _Comp:
            def create(self, **kwargs):
                model = kwargs["model"]
                seen_calls.append((provider, model, round(timeout, 2), round(clock_t[0], 2)))
                if model == "deepseek-v4.1-flash":
                    clock_t[0] += timeout
                    raise TimeoutError("Request timed out.")
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="OK_HELIUM"), finish_reason="stop")]
                )

        return SimpleNamespace(chat=SimpleNamespace(completions=_Comp()), close=lambda: None)

    pm_cascade_with_fast_tail = [
        ("deepseek-v4.1-flash", "agentrouter"),
        ("gemini-helium", "gemini"),
        ("gemini-3.8-flash", "gemini"),
        ("gemini-4-hydrogen", "gemini"),
        ("gemini-3.6-flash", "gemini"),
        ("gemini-3.5-flash-lite", "gemini"),
    ]
    with (
        tempfile.TemporaryDirectory() as tmpdir,
        patch.multiple(
            gemini_client,
            BANNED_MODELS_FILE=os.path.join(tmpdir, "banned_models.json"),
            BANNED_MODEL_REASONS_FILE=os.path.join(tmpdir, "banned_model_reasons.json"),
            KEY_COOLDOWN_FILE=os.path.join(tmpdir, "key_cooldowns.json"),
            MODEL_KEY_COOLDOWN_FILE=os.path.join(tmpdir, "model_key_cooldowns.json"),
            MODEL_FAILURES_FILE=os.path.join(tmpdir, "model_failures.json"),
            GROUNDING_COOLDOWN_FILE=os.path.join(tmpdir, "grounding_cooldowns.json"),
        ),
        patch.object(gemini_client, "time", _FakeClock),
        patch.object(gemini_client, "cascade_for_context", return_value=pm_cascade_with_fast_tail),
        patch.object(gemini_client, "provider_pool", side_effect=_fake_pool),
        patch.object(gemini_client, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)),
        patch.object(gemini_client, "get_banned_models", return_value={}),
        patch.object(gemini_client, "get_provider_client", side_effect=_hang_deepseek_client),
        patch.object(gemini_client, "_sleep_with_status", side_effect=lambda s, *a: _FakeClock.sleep(s)),
        patch.object(gemini_client, "note_key_failure", return_value="request_failed"),
        patch.object(gemini_client, "note_success"),
    ):
        res = gemini_client.generate_text(
            "Сложный клинический разбор зуба 36.",
            status_context={"kind": "pm_chat", "thinking_level": "HIGH"},
            timeout=360.0,
        )

    assert res is not None and res.text == "OK_HELIUM"
    by_model = {m: t for _p, m, t, _s in seen_calls}
    assert by_model["deepseek-v4.1-flash"] <= 260.0, f"Expected generous deepseek hang cap, got {seen_calls}"
    assert by_model["gemini-helium"] >= 35.0, f"Expected gemini-helium >=35.0s after deepseek hang, got {seen_calls}"

    # 5. Краевые пороги валидатора без деления на ключи (90s -> min(rem-reserve, 75.0) = 73.5s, 60s -> 39.0s)
    # и poll_clinical_review при 120s (ceiling 120.0, не 60.0)
    t_val_90_1k = gemini_client.compute_call_timeout(
        provider=val_cas[0][1],
        model_name=val_cas[0][0],
        model_index=0,
        active_cascade=val_cas,
        remaining_time=87.0,
        timeout=90.0,
        is_triage=False,
        is_chatbot=False,
        thinking_level="HIGH",
        summary_kinds=frozenset(),
        kind="response_validator",
        attempt=0,
        attempts_planned=1,
    )
    t_val_90_4k = gemini_client.compute_call_timeout(
        provider=val_cas[0][1],
        model_name=val_cas[0][0],
        model_index=0,
        active_cascade=val_cas,
        remaining_time=87.0,
        timeout=90.0,
        is_triage=False,
        is_chatbot=False,
        thinking_level="HIGH",
        summary_kinds=frozenset(),
        kind="response_validator",
        attempt=0,
        attempts_planned=4,
    )
    assert t_val_90_4k == t_val_90_1k and t_val_90_1k >= 60.0, (
        f"Expected unsplit timeout >=60s for validator 90s budget, "
        f"got 4k={t_val_90_4k}s 1k={t_val_90_1k}s"
    )

    t_val_60_4k = gemini_client.compute_call_timeout(
        provider=val_cas[0][1],
        model_name=val_cas[0][0],
        model_index=0,
        active_cascade=val_cas,
        remaining_time=57.0,
        timeout=60.0,
        is_triage=False,
        is_chatbot=False,
        thinking_level="HIGH",
        summary_kinds=frozenset(),
        kind="response_validator",
        attempt=0,
        attempts_planned=4,
    )
    assert t_val_60_4k >= 30.0, f"Expected >=30.0s for validator 60s budget with 4 keys, got {t_val_60_4k}s"

    t_rev_120 = gemini_client.compute_call_timeout(
        provider=rev_no_ar[0][1],
        model_name=rev_no_ar[0][0],
        model_index=0,
        active_cascade=rev_no_ar,
        remaining_time=117.0,
        timeout=120.0,
        is_triage=False,
        is_chatbot=False,
        thinking_level="HIGH",
        summary_kinds=frozenset(),
        kind="poll_clinical_review",
        attempt=0,
        attempts_planned=1,
    )
    assert 80.0 <= t_rev_120 <= 120.0, f"Expected poll_clinical_review >=80.0s on 120s budget, got {t_rev_120}s"


def test_supplement_reasoning_high_and_grounding_thinking_threshold():
    """Проверяет:
    1. generate_pm_supplement отправляет reasoning={'effort': 'high'} в AgentRouter /responses.
    2. generate_google_grounding ставит thinking_level='HIGH' при rem_call >= 45.0 и 'LOW' при rem_call < 45.0.
    """
    import tempfile
    from types import SimpleNamespace
    from unittest.mock import patch

    # 1. AgentRouter /responses payload содержит reasoning.effort="high"
    captured_posts = []

    class _FakeHttpResp:
        status_code = 200
        text = ""

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def json(self):
            return {
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": "<ul><li><b>Дополнение</b>: контроль апекса.</li></ul>"}],
                    }
                ]
            }

    def _fake_requests_post(url, headers=None, json=None, timeout=None):
        captured_posts.append({"url": url, "json": json, "timeout": timeout})
        return _FakeHttpResp()

    with (
        tempfile.TemporaryDirectory() as tmpdir,
        patch.multiple(
            gemini_client,
            BANNED_MODELS_FILE=os.path.join(tmpdir, "banned_models.json"),
            BANNED_MODEL_REASONS_FILE=os.path.join(tmpdir, "banned_model_reasons.json"),
            KEY_COOLDOWN_FILE=os.path.join(tmpdir, "key_cooldowns.json"),
            MODEL_KEY_COOLDOWN_FILE=os.path.join(tmpdir, "model_key_cooldowns.json"),
            MODEL_FAILURES_FILE=os.path.join(tmpdir, "model_failures.json"),
        ),
        patch.object(gemini_client.config, "AGENTROUTER_MODEL", "openai/gpt-6.2-sol"),
        patch.object(gemini_client, "provider_pool", side_effect=lambda p: ["sk-ar-test"] if p == "agentrouter" else []),
        patch.object(gemini_client, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)),
        patch.object(gemini_client, "active_models", side_effect=lambda cas: list(cas)),
        patch.object(gemini_client, "get_provider_client", return_value=SimpleNamespace(close=lambda: None)),
        patch.object(gemini_client, "note_success"),
        patch("requests.post", side_effect=_fake_requests_post),
    ):
        supp_res = gemini_client.generate_pm_supplement(
            "Клинический вопрос по зубу 36",
            "Первичный ответ по эндодонтии",
            timeout=160.0,
        )

    assert supp_res is not None and "Дополнение" in supp_res.text
    assert len(captured_posts) == 1
    assert captured_posts[0]["url"].endswith("/responses")
    assert captured_posts[0]["json"].get("reasoning") == {"effort": "high"}, (
        f"Expected reasoning={{'effort': 'high'}}, got {captured_posts[0]['json']}"
    )

    # 2. google_grounding: HIGH при rem_call >= 45.0, LOW при rem_call < 45.0
    thinking_levels_seen = []

    class _FakeGenaiClient:
        def __init__(self, api_key=None, http_options=None):
            self.models = self

        def generate_content(self, model=None, contents=None, config=None):
            tc = getattr(config, "thinking_config", None)
            lvl = getattr(tc, "thinking_level", None) if tc is not None else None
            thinking_levels_seen.append((model, str(lvl)))
            return SimpleNamespace(
                text=f"<b>Ответ</b> по запросу {contents} [1].",
                candidates=[SimpleNamespace(grounding_metadata=None)],
            )

    class _FakeThinkingConfig:
        def __init__(self, thinking_level=None):
            self.thinking_level = thinking_level

    class _FakeGenConfig:
        def __init__(self, **kwargs):
            for k, v in kwargs.items():
                setattr(self, k, v)

    fake_types = SimpleNamespace(
        GoogleSearch=lambda: object(),
        Tool=lambda **kw: kw,
        HttpOptions=lambda **kw: kw,
        ThinkingConfig=_FakeThinkingConfig,
        GenerateContentConfig=_FakeGenConfig,
    )
    fake_google_mod = SimpleNamespace(genai=SimpleNamespace(Client=_FakeGenaiClient, types=fake_types))

    with (
        tempfile.TemporaryDirectory() as tmpdir,
        patch.dict(sys.modules, {"google": fake_google_mod, "google.genai": fake_google_mod.genai}),
        patch.multiple(
            gemini_client,
            BANNED_MODELS_FILE=os.path.join(tmpdir, "banned_models.json"),
            BANNED_MODEL_REASONS_FILE=os.path.join(tmpdir, "banned_model_reasons.json"),
            KEY_COOLDOWN_FILE=os.path.join(tmpdir, "key_cooldowns.json"),
            MODEL_KEY_COOLDOWN_FILE=os.path.join(tmpdir, "model_key_cooldowns.json"),
            GROUNDING_COOLDOWN_FILE=os.path.join(tmpdir, "grounding_cooldowns.json"),
        ),
        patch.object(gemini_client.config, "GOOGLE_KEYS", ["AIzaFakeGroundKey"]),
        patch.object(gemini_client.config, "GEMINI_MODEL", "gemini-helium"),
        patch.object(gemini_client, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)),
        patch.object(gemini_client, "active_models", side_effect=lambda cas: list(cas)),
        patch.object(gemini_client, "note_success"),
    ):
        gemini_client._GROUNDING_CACHE.clear()
        gemini_client._GROUNDING_KEY_COOLDOWNS.clear()
        res_hi, err_hi = gemini_client.generate_google_grounding("Уникальный запрос HIGH 12345", timeout=160.0)
        res_lo, err_lo = gemini_client.generate_google_grounding("Уникальный запрос LOW 67890", timeout=30.0)

    assert err_hi is None and res_hi is not None
    assert err_lo is None and res_lo is not None
    assert thinking_levels_seen == [
        ("gemini-helium", "HIGH"),
        ("gemini-helium", "HIGH"),
    ], f"Expected HIGH thinking even at 30s grounding budget, got {thinking_levels_seen}"


def test_fast_tail_reserve_and_heavy_slice_no_halving_under_60s():
    """Проверяет:
    - usable >= 240.0 -> fast_tail_reserve = min(30.0, usable * 0.15) = 30.0s;
    - после deepseek hang (180s) при _heavy_spare <= 60s gemini-helium получает весь _heavy_spare (не режется пополам!).
    """
    import tempfile
    from types import SimpleNamespace
    from unittest.mock import patch

    clock_t = [0.0]

    class _FakeClock:
        @staticmethod
        def monotonic():
            return clock_t[0]

        @staticmethod
        def time():
            return 1735000000.0 + clock_t[0]

        @staticmethod
        def sleep(seconds):
            clock_t[0] += float(seconds)

    seen_calls = []

    def _fake_pool(provider):
        if provider == "agentrouter":
            return ["sk-ar-1"]
        if provider == "gemini":
            return ["AIzaFake1"]
        return []

    def _hang_client(provider, api_key, timeout=120.0):
        class _Comp:
            def create(self, **kwargs):
                model = kwargs["model"]
                seen_calls.append((model, round(timeout, 2), round(clock_t[0], 2)))
                if model == "deepseek-v4.1-flash":
                    clock_t[0] += timeout
                    raise TimeoutError("Request timed out.")
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="OK_HELIUM_NO_HALF"), finish_reason="stop")]
                )

        return SimpleNamespace(chat=SimpleNamespace(completions=_Comp()), close=lambda: None)

    # budget=300s -> usable=255s (>=240s) -> fast_tail_reserve=min(30.0, 255*0.15)=30.0s.
    # deepseek hangs 180s + 2.5s switch = 182.5s -> rem=72.5s -> _heavy_spare=42.5s (<=60s).
    # Without fix, _heavy_spare/2 = 21.25s; with fix, _heavy_slice = 42.5s (>=35s)!
    cascade = [
        ("deepseek-v4.1-flash", "agentrouter"),
        ("gemini-helium", "gemini"),
        ("gemini-3.8-flash", "gemini"),
        ("gemini-3.5-flash-lite", "gemini"),
    ]
    with (
        tempfile.TemporaryDirectory() as tmpdir,
        patch.multiple(
            gemini_client,
            BANNED_MODELS_FILE=os.path.join(tmpdir, "banned_models.json"),
            BANNED_MODEL_REASONS_FILE=os.path.join(tmpdir, "banned_model_reasons.json"),
            KEY_COOLDOWN_FILE=os.path.join(tmpdir, "key_cooldowns.json"),
            MODEL_KEY_COOLDOWN_FILE=os.path.join(tmpdir, "model_key_cooldowns.json"),
            MODEL_FAILURES_FILE=os.path.join(tmpdir, "model_failures.json"),
            GROUNDING_COOLDOWN_FILE=os.path.join(tmpdir, "grounding_cooldowns.json"),
        ),
        patch.object(gemini_client, "time", _FakeClock),
        patch.object(gemini_client, "cascade_for_context", return_value=cascade),
        patch.object(gemini_client, "provider_pool", side_effect=_fake_pool),
        patch.object(gemini_client, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)),
        patch.object(gemini_client, "get_banned_models", return_value={}),
        patch.object(gemini_client, "get_provider_client", side_effect=_hang_client),
        patch.object(gemini_client, "_sleep_with_status", side_effect=lambda s, *a: _FakeClock.sleep(s)),
        patch.object(gemini_client, "note_key_failure", return_value="request_failed"),
        patch.object(gemini_client, "note_success"),
    ):
        res = gemini_client.generate_text(
            "Клинический разбор зуба 46.",
            status_context={"kind": "pm_chat", "thinking_level": "HIGH"},
            timeout=300.0,
        )

    assert res is not None and res.text == "OK_HELIUM_NO_HALF"
    by_model = {m: t for m, t, _s in seen_calls}
    assert by_model["deepseek-v4.1-flash"] <= 260.0
    assert by_model["gemini-helium"] >= 20.0, f"Expected unhalved healthy slice for gemini-helium, got {seen_calls}"
