"""
Regression tests for Worker 1 surgical fixes across:
- blocking_tools.py (budget guard, TextResponse.model, bg/interactive slots, shielded reap, grounding 429 cooldown, STT language)
- gemini_client.py (DummyResponse.model, daemon_memory qwen skip, Groq compaction safety core & section trim,
  AgentRouter effort & developer sanitization, truncated draft HTML/punctuation guard, STT prompt, grounding 429)
- vision.py (error classification ordering, Groq 413 token skip, AgentRouter sanitization/effort/max_tokens,
  Gemini-first passive mode, cache schema v2/TTL/min-len/placeholders, truncated english_fallback guard, Ukrainian preservation)
- user_memory.py (strict=False JSON parse, truncation/shrink preservation & cursor lock, direct correction & Ukrainian prompt,
  word/sentence boundary clip in format_users_chunk_context, historical case isolation guard)

All tests invoke real SUT functions with isolated temp dirs and never touch live DB/session/cache files.
"""

import asyncio
import json
import logging
import os
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import blocking_tools as bt  # noqa: E402
import config  # noqa: E402
import gemini_client as gc  # noqa: E402
import runtime_guard  # noqa: E402
import user_memory as um  # noqa: E402
import vision  # noqa: E402


@pytest.fixture()
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_guard, "SUMMARY_STATUS_PATH", str(tmp_path / "status.json"))
    monkeypatch.setattr(gc, "BANNED_MODELS_FILE", str(tmp_path / "banned_models.json"))
    monkeypatch.setattr(gc, "KEY_COOLDOWN_FILE", str(tmp_path / "key_cooldowns.json"))
    monkeypatch.setattr(gc, "MODEL_FAILURES_FILE", str(tmp_path / "model_failures.json"))
    monkeypatch.setattr(vision, "VISION_CACHE_FILE", str(tmp_path / "vision_cache.json"))
    monkeypatch.setattr(vision, "VISION_MIN_CALL_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(bt, "_GEMINI_MIN_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(bt, "_GROUNDING_COOLDOWN_UNTIL", 0.0)
    monkeypatch.setattr(bt, "_GROUNDING_COOLDOWN_LAST_LOGGED_UNTIL", 0.0)
    monkeypatch.setattr(config, "GOOGLE_KEYS", ["gk-test-00001", "gk-test-00002"])
    monkeypatch.setattr(config, "GROQ_KEYS", ["qk-test-00001", "qk-test-00002"])
    monkeypatch.setattr(config, "AGENTROUTER_KEYS", ["sk-ar-test-00001"])
    monkeypatch.setattr(config, "AGENTROUTER_MODEL", "deepseek-v4.1-flash")
    for var in ("GOOGLE_API_KEYS", "GOOGLE_KEYS", "GROQ_API_KEYS", "GROQ_KEYS", "AGENTROUTER_API_KEYS", "AGENTROUTER_KEYS"):
        monkeypatch.delenv(var, raising=False)
    gc._GROUNDING_KEY_COOLDOWNS.clear()
    gc._GROUNDING_CACHE.clear()
    vision._VISION_CACHE.clear()
    return tmp_path


@pytest.mark.asyncio
async def test_bt_exhaustion_retry_budget_guards(isolated_env, monkeypatch):
    calls = []

    async def fake_tool(action, payload, timeout=None):
        calls.append((action, timeout))
        return {"ok": False, "reason": "cascade_exhausted"}, "gemini cascade exhausted: 429 rate limit"

    monkeypatch.setattr(bt, "_run_json_tool", fake_tool)
    monkeypatch.setattr(bt, "EXHAUSTION_BACKOFF_DELAYS", (0.01, 0.02, 0.03))

    # 635s PM call must NOT multiply 4x
    resp, err = await bt.generate_gemini_text_async("вопрос", {"kind": "pm_chat"}, timeout=635.0)
    assert resp is None and "429" in err
    assert len(calls) == 1

    # 420s group_web_lookup call must NOT multiply 4x
    calls.clear()
    resp, err = await bt.generate_gemini_text_async("поиск", {"kind": "group_web_lookup"}, timeout=420.0)
    assert resp is None and "429" in err
    assert len(calls) == 1

    # retry_exhausted=False disables retries even on short calls
    calls.clear()
    resp, err = await bt.generate_gemini_text_async(
        "вопрос", {"kind": "pm_chat", "retry_exhausted": False}, timeout=60.0
    )
    assert resp is None and len(calls) == 1

    # deadline_ts too tight skips retry without sleeping
    calls.clear()
    monkeypatch.setattr(bt, "EXHAUSTION_BACKOFF_DELAYS", (30.0, 60.0, 90.0))
    resp, err = await bt.generate_gemini_text_async(
        "вопрос", {"kind": "pm_chat"}, timeout=60.0, deadline_ts=time.monotonic() + 10.0
    )
    assert resp is None and len(calls) == 1

    # Short call with fast backoff recovers on retry and propagates model
    calls.clear()
    monkeypatch.setattr(bt, "EXHAUSTION_BACKOFF_DELAYS", (0.01, 0.02, 0.03))
    seq = [0]

    async def fake_recover(action, payload, timeout=None):
        seq[0] += 1
        if seq[0] < 2:
            return {"ok": False, "reason": "cascade_exhausted"}, "429 rate limit"
        return {"ok": True, "text": "Ответ коллеге.", "model": "gemini-3.5-flash-lite"}, None

    monkeypatch.setattr(bt, "_run_json_tool", fake_recover)
    resp, err = await bt.generate_gemini_text_async("вопрос", {"kind": "pm_chat"}, timeout=60.0)
    assert err is None and resp is not None
    assert resp.text == "Ответ коллеге."
    assert resp.model == "gemini-3.5-flash-lite"
    assert seq[0] == 2


def test_bt_generate_gemini_text_with_model_sync(isolated_env, monkeypatch):
    monkeypatch.setattr(gc, "generate_text", lambda prompt, ctx, timeout=None: gc.DummyResponse("Клинический ответ.", model="gemini-3.1-flash-lite"))
    text, model = bt._generate_gemini_text_with_model_sync("q", {"kind": "pm_chat"}, timeout=30.0)
    assert text == "Клинический ответ."
    assert model == "gemini-3.1-flash-lite"
    assert bt._generate_gemini_text_sync("q", {"kind": "pm_chat"}, timeout=30.0) == "Клинический ответ."


@pytest.mark.asyncio
async def test_bt_background_cannot_starve_interactive_and_memory_rechecked(isolated_env, monkeypatch):
    bg1_entered = asyncio.Event()
    release_bg1 = asyncio.Event()
    interactive_entered = asyncio.Event()
    bg2_entered = asyncio.Event()
    active_bg = 0
    max_active_bg = 0
    headroom_calls = []

    def fake_headroom():
        headroom_calls.append(1)
        return True

    async def fake_guarded(action, payload, timeout=None):
        nonlocal active_bg, max_active_bg
        kind = (payload.get("context") or {}).get("kind")
        if kind == "daemon_memory":
            active_bg += 1
            max_active_bg = max(max_active_bg, active_bg)
            if not bg1_entered.is_set():
                bg1_entered.set()
                await release_bg1.wait()
            else:
                bg2_entered.set()
            active_bg -= 1
            return {"ok": True, "text": "bg"}, None
        interactive_entered.set()
        return {"ok": True, "text": "live"}, None

    monkeypatch.setattr(runtime_guard, "enforce_memory_headroom", fake_headroom)
    monkeypatch.setattr(bt, "_run_json_tool_guarded", fake_guarded)

    t_bg1 = asyncio.create_task(bt._run_json_tool("gemini-text", {"context": {"kind": "daemon_memory"}}))
    await asyncio.wait_for(bg1_entered.wait(), timeout=2.0)

    t_bg2 = asyncio.create_task(bt._run_json_tool("gemini-text", {"context": {"kind": "daemon_memory"}}))
    await asyncio.sleep(0.05)
    assert not bg2_entered.is_set(), "Second background job must NOT occupy the second slot"

    t_live = asyncio.create_task(bt._run_json_tool("gemini-text", {"context": {"kind": "pm_chat"}}))
    await asyncio.wait_for(interactive_entered.wait(), timeout=2.0)
    res_live, err_live = await t_live
    assert err_live is None and res_live["text"] == "live"

    release_bg1.set()
    await asyncio.gather(t_bg1, t_bg2)
    assert max_active_bg == 1
    assert len(headroom_calls) >= 6  # preflight + post-semaphore for each of the 3 calls


@pytest.mark.asyncio
async def test_bt_kill_process_tree_and_reap_shield_cancellation(isolated_env, monkeypatch):
    killed = []

    class FakeProc:
        pid = 99999
        returncode = None

        def kill(self):
            killed.append("kill")
            self.returncode = -9

    async def slow_taskkill(*args, **kwargs):
        class FakeKiller:
            async def wait(self):
                await asyncio.sleep(0.08)
                return 0
        return FakeKiller()

    monkeypatch.setattr(bt, "_IS_WINDOWS", True)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", slow_taskkill)

    task = asyncio.create_task(bt._kill_process_tree(FakeProc()))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert "kill" in killed


@pytest.mark.asyncio
async def test_bt_google_grounding_parent_429_cooldown_logs_once(isolated_env, monkeypatch, caplog):
    spawn_count = 0

    async def fake_tool(action, payload, timeout=None):
        nonlocal spawn_count
        spawn_count += 1
        return None, "429 quota_exhausted: ResourceExhausted"

    monkeypatch.setattr(bt, "_run_json_tool", fake_tool)

    with caplog.at_level(logging.WARNING, logger="blocking_tools"):
        res1, err1 = await bt.google_grounding_async("test query 1")
        res2, err2 = await bt.google_grounding_async("test query 2")
        res3, err3 = await bt.google_grounding_async("test query 3")

    assert res1 is None and "429" in err1
    assert res2 is None and err2 == "google_grounding_cooldown_429"
    assert res3 is None and err3 == "google_grounding_cooldown_429"
    assert spawn_count == 1
    skip_logs = [r for r in caplog.records if "skipping subprocesses" in r.message.lower() or "skipping google-grounding" in r.message.lower()]
    assert len(skip_logs) == 1


@pytest.mark.asyncio
async def test_bt_stt_corrector_preserves_original_language(isolated_env, monkeypatch):
    captured = {}

    async def fake_gen(prompt, context, timeout=None):
        captured["prompt"] = prompt
        return bt.TextResponse("Зуб 36, промили гіпохлоритом натрію.", model="gemini-3.5-flash-lite"), None

    monkeypatch.setattr(bt, "generate_gemini_text_async", fake_gen)
    out = await bt.correct_dental_transcription_async("Зуб три точка шість промили хлоркою")
    assert "строго сохраняй язык оригинала" in captured["prompt"].lower()
    assert "украинский" in captured["prompt"].lower()
    assert "Зуб 36" in out


def test_gc_dummy_response_model_and_daemon_memory_skips_qwen(isolated_env, monkeypatch):
    r_default = gc.DummyResponse("hi")
    assert r_default.model is None
    r_mod = gc.DummyResponse("hi", model="deepseek-v4.1-flash")
    assert r_mod.model == "deepseek-v4.1-flash"

    cascade = gc.cascade_for_context({"kind": "daemon_memory"})
    assert all("qwen" not in m.lower() for m, _p in cascade)

    captured_kwargs = []

    def fake_client(api_key, base_url, timeout=30.0, **kwargs):
        def _create(**ck):
            captured_kwargs.append(ck)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content='{"specialty":"Терапевт"}'), finish_reason="stop")]
            )
        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_create)))

    monkeypatch.setattr(gc, "get_openai_client", fake_client)
    monkeypatch.setattr(gc, "cascade_for_context", lambda ctx, prompt=None: [("qwen/qwen3.8-27b", "groq"), ("openai/gpt-oss-120b", "groq")])
    monkeypatch.setattr(gc, "_sleep_with_status", lambda *a, **kw: None)

    resp = gc.generate_text("Обнови досье", status_context={"kind": "daemon_memory", "max_tokens": 2048})
    assert resp is not None and resp.model == "openai/gpt-oss-120b"
    assert len(captured_kwargs) == 1
    assert captured_kwargs[0]["model"] == "openai/gpt-oss-120b"
    assert captured_kwargs[0]["max_tokens"] == 2048


def test_gc_compact_prompt_for_groq_rules_and_trim(isolated_env):
    big_hist = "\n".join(f"Ход {i}: обсуждали протокол зуба 36 и коффердам Sanctuary." for i in range(250))
    big_rag = "\n".join(f"Факт {i}: рентгенологические особенности периапикального очага." for i in range(200))
    big_group = "\n".join(f"Чат {i}: обсуждение BOPT на 21 зубе." for i in range(150))
    prompt = (
        "=== БОЕВОЕ КЛИНИЧЕСКОЕ ЯДРО И СТАНДАРТЫ ПРИНЯТИЯ РЕШЕНИЙ ===\n"
        + ("Очень длинное правило.\n" * 120)
        + "при запросе ссылки — прямая ссылка из chat_link_format).)\n\n"
        f"<recent_group_discussions>\n{big_group}\n</recent_group_discussions>\n"
        f"<knowledge_base_rag>\n{big_rag}\n</knowledge_base_rag>\n"
        f"<pm_dialogue_history>\n{big_hist}\n</pm_dialogue_history>\n"
        "<active_case_anchors>Зуб 46, BioRoot RCS</active_case_anchors>\n"
        "<current_turn>Яка доза артикаїну для дитини 12 кг?</current_turn>"
    )
    compacted = gc._compact_prompt_for_groq(prompt, target_tokens=7200, model_name="openai/gpt-oss-120b")
    est = gc._estimate_groq_tokens(compacted, "openai/gpt-oss-120b")
    assert est <= 7200, f"Expected <=7200 tokens, got {est}"
    assert "украинский" in compacted.lower()
    assert "аспирин <15" in compacted.lower()
    assert "нимесулид <12" in compacted.lower()
    assert "лидокаин-гели" in compacted.lower()
    assert "тетрациклины <8" in compacted.lower()
    assert "0.04 мг" in compacted and "0.20 мг" in compacted
    for rule_tok in ("(40)", "(41)", "(42)", "(43)", "(44)"):
        assert rule_tok in compacted
    assert "<active_case_anchors>Зуб 46, BioRoot RCS</active_case_anchors>" in compacted
    assert "<current_turn>Яка доза артикаїну для дитини 12 кг?</current_turn>" in compacted


def test_gc_agentrouter_effort_and_responses_sanitization(isolated_env, monkeypatch):
    assert gc._resolve_agentrouter_reasoning_effort({"kind": "pm_chat", "thinking_level": "LOW"}, "Разбор кейса") == "low"
    assert gc._resolve_agentrouter_reasoning_effort({"kind": "pm_chat", "thinking_level": "MEDIUM"}, "Разбор кейса") == "medium"
    assert gc._resolve_agentrouter_reasoning_effort({"kind": "pm_chat", "thinking_level": "HIGH"}, "<current_turn>ок</current_turn>") == "low"
    assert gc._resolve_agentrouter_reasoning_effort({"kind": "pm_chat", "thinking_level": "HIGH"}, "<current_turn>Да!</current_turn>") == "low"
    assert gc._resolve_agentrouter_reasoning_effort({"kind": "pm_chat", "thinking_level": "HIGH"}, "Клинический вопрос") == "high"
    assert gc._resolve_agentrouter_reasoning_effort({"kind": "pm_chat", "thinking_level": "HIGH"}, "<current_turn>Зуб 46 болит</current_turn>") == "high"

    captured_posts = []
    monkeypatch.setattr(config, "AGENTROUTER_MODEL", "gpt-6.2-sol")
    monkeypatch.setattr(gc, "CHAIRSIDE_PEER_STEERING_PAYLOAD", "Ключевое правило: без воды.")

    class FakeResp:
        status_code = 200
        text = ""

        def iter_lines(self):
            yield b'data: {"type":"response.output_text.delta","delta":"OK."}'
            yield b"data: [DONE]"

        def close(self):
            pass

    import requests
    monkeypatch.setattr(requests, "post", lambda url, headers=None, json=None, **kw: (captured_posts.append(json), FakeResp())[1])
    res = gc.generate_text("Разбор случая", status_context={"kind": "pm_chat", "thinking_level": "LOW"})
    assert res is not None and res.model == "gpt-6.2-sol"
    assert captured_posts
    dev_text = captured_posts[0]["input"][0]["content"][0]["text"]
    assert "ключевое" not in dev_text.lower()
    assert "Главное правило" in dev_text
    assert captured_posts[0]["reasoning"]["effort"] == "low"


def test_gc_truncated_draft_guard(isolated_env, monkeypatch):
    assert gc._is_safe_truncated_draft("Клинический вывод полный и <b>корректный</b>.") is True
    assert gc._is_safe_truncated_draft("Обрыв посередине предлож") is False
    assert gc._is_safe_truncated_draft("Незакрытый тег <b>жирный текст.") is False
    assert gc._is_safe_truncated_draft("Висячий <b") is False

    bad_draft = ("Клинический разбор <b>незакрытый " + "слово " * 250).rstrip()
    monkeypatch.setattr(gc, "cascade_for_context", lambda ctx, prompt=None: [("gemini-3.6-flash", "gemini")])
    monkeypatch.setattr(gc, "_sleep_with_status", lambda *a, **kw: None)
    monkeypatch.setattr(
        gc,
        "get_openai_client",
        lambda *a, **kw: SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=lambda **ck: SimpleNamespace(
                        choices=[SimpleNamespace(message=SimpleNamespace(content=bad_draft), finish_reason="length")]
                    )
                )
            )
        ),
    )
    assert gc.generate_text("Длинный кейс", status_context={"kind": "pm_chat"}) is None


@pytest.mark.asyncio
async def test_gc_stt_prompt_includes_ukrainian(isolated_env, monkeypatch):
    audio_file = isolated_env / "voice.ogg"
    audio_file.write_bytes(b"OggS" + b"\x00" * 64)
    captured = {}

    class FakeAsyncClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def post(self, url, json=None):
            captured["json"] = json
            return SimpleNamespace(
                status_code=200,
                json=lambda: {"candidates": [{"content": {"parts": [{"text": "Зуб 36"}]}}]},
            )

    monkeypatch.setattr(gc._httpx, "AsyncClient", FakeAsyncClient)
    text, err = await gc.transcribe_audio_gemini_multimodal(str(audio_file))
    assert err is None and text == "Зуб 36"
    prompt_txt = captured["json"]["contents"][0]["parts"][1]["text"]
    assert "украинский" in prompt_txt.lower()


def test_gc_google_grounding_429_calls_note_key_failure_and_labels_error(isolated_env, monkeypatch):
    noted = []
    orig_note = gc.note_key_failure

    def spy_note(provider, key, err, model_name=None):
        noted.append((provider, key, err, model_name))
        return orig_note(provider, key, err, model_name=model_name)

    monkeypatch.setattr(gc, "note_key_failure", spy_note)

    fake_types = SimpleNamespace(
        Tool=lambda **kw: kw,
        GoogleSearch=lambda: {},
        HttpOptions=lambda **kw: kw,
        GenerateContentConfig=lambda **kw: kw,
    )
    fake_genai = SimpleNamespace(
        types=fake_types,
        Client=lambda **kw: SimpleNamespace(
            models=SimpleNamespace(
                generate_content=lambda **gkw: (_ for _ in ()).throw(RuntimeError("ResourceExhausted 429 quota exceeded"))
            )
        ),
    )
    fake_google = SimpleNamespace(genai=fake_genai)
    with patch.dict(sys.modules, {"google": fake_google, "google.genai": fake_genai, "google.genai.types": fake_types}):
        res, err = gc.generate_google_grounding("EBM query", timeout=30.0)

    assert res is None
    assert "429" in err and "quota_exhausted" in err
    # Grounding 429 must stay isolated inside _GROUNDING_KEY_COOLDOWNS without poisoning text/vision keys!
    assert noted == []


@pytest.mark.asyncio
async def test_vision_error_classification_groq_413_ar_tuning_and_passive_order(isolated_env, monkeypatch):
    img_path = isolated_env / "rad.jpg"
    img_path.write_bytes(b"\xff\xd8\xff\xe0" + b"x" * 200)

    async def fake_prep(path, timeout=None):
        return b"\xff\xd8\xff\xe0" + b"x" * 200, None

    monkeypatch.setattr(vision, "prepare_image_for_analysis", fake_prep)
    fit_mock = MagicMock(return_value=([b"shrunk"], True))
    monkeypatch.setattr(vision, "_fit_images_to_budget_sync", fit_mock)

    calls = []
    outcomes = {}

    class FakeComp:
        def __init__(self, key):
            self.key = key

        async def create(self, **kwargs):
            calls.append((kwargs["model"], kwargs))
            out = outcomes.get(kwargs["model"])
            if isinstance(out, Exception):
                raise out
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=out), finish_reason="stop")]
            )

    class FakeClient:
        def __init__(self, api_key=None, **kw):
            self.chat = SimpleNamespace(completions=FakeComp(api_key))

    monkeypatch.setattr(vision, "AsyncOpenAI", FakeClient)

    # 1. 429 "500 per day", Groq 413 TPM, AR 500 sensitive words, request_id=req_404_abc
    outcomes.update({
        "gemini-3.5-flash-lite": RuntimeError("429 quota_limit_value: 500 per day request_id=req_404_abc"),
        "gemini-3.1-flash-lite": RuntimeError("request_id=req_404_abc temporary error"),
        "qwen/qwen3.8-27b": RuntimeError("413 Request too large for model qwen/qwen3.8-27b on tokens per minute (TPM)"),
        "deepseek-v4.1-flash": RuntimeError("Error code: 500 - sensitive words detected"),
    })
    res = await vision.describe_image([str(img_path)], caption="Ключевое фото зуба 46", use_cache=False)
    assert res is None
    assert "gemini-3.5-flash-lite" not in gc.get_banned_models()
    assert "deepseek-v4.1-flash" not in gc.get_banned_models()
    fit_mock.assert_not_called()

    # Check AR outbound prompt sanitized, effort=high, max_tokens=32768
    ar_calls = [kw for m, kw in calls if m == "deepseek-v4.1-flash"]
    assert ar_calls
    assert ar_calls[0]["reasoning_effort"] == "high"
    assert ar_calls[0]["max_tokens"] == 100000
    ar_text = ar_calls[0]["messages"][0]["content"][0]["text"]
    assert "ключевое" not in ar_text.lower()
    assert "главное" in ar_text.lower()

    # 2. Passive mode ALWAYS starts with a Gemini model
    first_models = set()
    outcomes.clear()
    for _ in range(15):
        gc._KEY_COOLDOWNS.clear() if hasattr(gc, "_KEY_COOLDOWNS") else None
        if os.path.exists(gc.KEY_COOLDOWN_FILE):
            os.remove(gc.KEY_COOLDOWN_FILE)
        if os.path.exists(gc.BANNED_MODELS_FILE):
            os.remove(gc.BANNED_MODELS_FILE)
        calls.clear()
        outcomes.update({m: RuntimeError("503 Service Unavailable") for m in ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "qwen/qwen3.8-27b", "deepseek-v4.1-flash")})
        await vision.describe_image([str(img_path)], is_passive=True, use_cache=False)
        first_models.add(calls[0][0])
    assert first_models.issubset({"gemini-3.5-flash-lite", "gemini-3.1-flash-lite"})


@pytest.mark.asyncio
async def test_vision_cache_v2_ttl_placeholders_truncation_and_ukrainian(isolated_env, monkeypatch):
    img_path = isolated_env / "tooth_uk.jpg"
    raw = b"\xff\xd8\xff\xe0" + b"z" * 200
    img_path.write_bytes(raw)

    async def fake_prep(path, timeout=None):
        return raw, None

    monkeypatch.setattr(vision, "prepare_image_for_analysis", fake_prep)
    caption = "Прицільний знімок зуба 36, біль при накушуванні"
    cache_key = vision._compute_vision_cache_key([raw], caption)

    # Pre-seed invalid entries: placeholder, short, expired TTL, old schema
    long_valid_uk = (
        "Прицільний знімок зуба 36: у ділянці медіального кореня візуалізується рівномірна обтурація "
        "до верхівки, ознак розширення періодонтальної щілини немає, краї реставрації щільні."
    )
    assert vision._is_mostly_cyrillic(long_valid_uk)
    assert vision._is_ukrainian_text(caption)

    bad_entries = [
        {"schema_version": vision.CACHE_SCHEMA_VERSION, "text": "(клинический разбор) " + "а" * 90, "ts": time.time()},
        {"schema_version": vision.CACHE_SCHEMA_VERSION, "text": "Cached detailed description " + "a" * 90, "ts": time.time()},
        {"schema_version": vision.CACHE_SCHEMA_VERSION, "text": long_valid_uk, "ts": time.time() - (31 * 86400)},
        {"schema_version": 1, "text": long_valid_uk, "ts": time.time()},
        {"schema_version": vision.CACHE_SCHEMA_VERSION, "text": "Короткий опис 36 зуба.", "ts": time.time()},
    ]

    api_calls = []

    class FakeComp:
        async def create(self, **kwargs):
            api_calls.append(kwargs)
            content = kwargs["model"] == "gemini-3.5-flash-lite" and "Truncated English description of tooth 36" or long_valid_uk
            fr = "length" if kwargs["model"] == "gemini-3.5-flash-lite" else "stop"
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=content), finish_reason=fr)]
            )

    monkeypatch.setattr(vision, "AsyncOpenAI", lambda **kw: SimpleNamespace(chat=SimpleNamespace(completions=FakeComp())))

    for bad in bad_entries:
        vision._VISION_CACHE[cache_key] = bad
        api_calls.clear()
        res = await vision.describe_image([str(img_path)], caption=caption, use_cache=True)
        assert len(api_calls) >= 2, f"Invalid cache entry should miss API: {bad}"
        assert res is not None and "Прицільний знімок зуба 36" in str(res)
        saved = vision._VISION_CACHE[cache_key]
        assert saved["schema_version"] == vision.CACHE_SCHEMA_VERSION

    # Truncated finish_reason="length" must NOT become english_fallback
    class TruncOnlyComp:
        async def create(self, **kwargs):
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="Half cut English"), finish_reason="length")]
            )

    monkeypatch.setattr(vision, "AsyncOpenAI", lambda **kw: SimpleNamespace(chat=SimpleNamespace(completions=TruncOnlyComp())))
    res_trunc = await vision.describe_image([str(img_path)], caption="new cap", use_cache=False)
    assert res_trunc is None


@pytest.mark.asyncio
async def test_user_memory_json_strict_false_truncation_shrink_clip_and_bleed_guard(isolated_env, monkeypatch):
    # 1. strict=False parses raw unescaped newlines
    raw_nl = '{"specialty": "Терапевт", "rewritten_summary": "Строка 1\nСтрока 2", "new_facts": ["Факт"]}'
    parsed, was_trunc = um._extract_json_object_with_meta(raw_nl)
    assert parsed is not None and was_trunc is False
    assert "Строка 1\nСтрока 2" == parsed["rewritten_summary"]

    # 2. truncated JSON flags was_truncated=True
    trunc_json = '{"specialty": "Эндодонтист", "rewritten_summary": "Частичный текст'
    parsed_t, was_trunc_t = um._extract_json_object_with_meta(trunc_json)
    assert parsed_t is not None and was_trunc_t is True

    # 3. format_clinician_memory_prompt includes historical case isolation guard
    mem_prompt = um.format_clinician_memory_prompt(10, {"specialty": "Терапевт", "clinical_summary": "Кейс 36."})
    assert "ИЗОЛЯЦИЯ ПРОШЛЫХ КЕЙСОВ" in mem_prompt

    # 4. format_users_chunk_context clips cleanly without cutting mid-word
    long_grp = "Работает в бинокулярах ExamVision 3.5x. " * 10
    with patch.object(um.database, "get_users_memory_batch", new=AsyncMock(return_value={
        42: {"first_name": "Іван", "username": "ivan", "specialty": "Терапевт", "group_summary": long_grp}
    })):
        chunk = await um.format_users_chunk_context([42], max_chars=600)
    assert "ExamVision 3.5x." in chunk
    assert not chunk.endswith("ExamVis...")

    # 5. PM update preserves >800 char summary and does NOT advance cursor on truncation or shrink
    saved_calls = []
    captured_prompts = []
    orig_summary = " ".join(
        f"Кейс {i}: доктор работает universal адгезивом и силером BioRoot RCS на зубе 3.6 (протокол этапа {i})."
        for i in range(1, 16)
    )  # >1100 chars unique sentences

    async def fake_save(**kwargs):
        saved_calls.append(kwargs)

    monkeypatch.setattr(um.database, "get_user_memory", AsyncMock(return_value={
        "specialty": "Терапевт",
        "clinical_summary": orig_summary,
        "group_summary": orig_summary,
        "facts_json": "[]",
        "pm_message_count": 3,
        "group_message_count": 5,
        "last_pm_analyzed_id": 100,
        "last_group_analyzed_id": 200,
    }))
    monkeypatch.setattr(um.database, "increment_user_pm_count", AsyncMock(return_value=4))
    monkeypatch.setattr(um.database, "get_latest_pm_message_id", AsyncMock(return_value=150))
    monkeypatch.setattr(um.database, "get_last_msg_id", AsyncMock(return_value=150))
    monkeypatch.setattr(um.database, "set_user_portrait", AsyncMock())
    monkeypatch.setattr(um.database, "save_user_memory", fake_save)

    # 5a. Truncated PM response -> nothing saved, cursor NOT advanced
    um.reset_pm_memory_cooldown(777)

    async def fake_trunc_llm(prompt, ctx, timeout=None):
        captured_prompts.append(prompt)
        return SimpleNamespace(text='{"specialty": "Терапевт", "rewritten_summary": "Корот'), None

    monkeypatch.setattr(um, "generate_gemini_text_async", fake_trunc_llm)
    await um.update_clinician_memory_async(777, "Я universal работаю, не OptiBond FL", "Ок", "doc", "Олег")
    assert saved_calls == []
    assert "optibond fl" in captured_prompts[0].lower() and "universal" in captured_prompts[0].lower()
    assert "украинский" in captured_prompts[0].lower()

    # 5b. Shrunk PM response (<45%) -> old summary preserved, cursor NOT advanced
    um.reset_pm_memory_cooldown(777)
    monkeypatch.setattr(
        um,
        "generate_gemini_text_async",
        AsyncMock(return_value=(SimpleNamespace(text=json.dumps({
            "specialty": "Терапевт",
            "rewritten_summary": "Кратко.",
            "new_facts": [],
        }, ensure_ascii=False)), None)),
    )
    await um.update_clinician_memory_async(777, "Уточнение по зубу 36", "Ок", "doc", "Олег")
    assert len(saved_calls) == 1
    assert saved_calls[0]["clinical_summary"].startswith("Кейс 1: доктор работает universal адгезивом")
    assert saved_calls[0]["last_pm_analyzed_id"] is None

    # 6. Group memory daemon preserves >800 char group_summary and does NOT advance cursor on shrink/truncation
    saved_calls.clear()
    monkeypatch.setattr(um.database, "get_unprocessed_group_users", AsyncMock(return_value=[
        {"user_id": 888, "sender_name": "Марія", "username": "maria", "max_id": 350}
    ]))
    monkeypatch.setattr(um.database, "get_user_messages_since", AsyncMock(return_value=[
        {"msg_id": 350, "text": "Працюю з імплантатами Straumann BLX на зубі 46."}
    ]))
    monkeypatch.setattr(um, "has_clinical_profile_signal", lambda txt: True)
    monkeypatch.setattr(
        um,
        "generate_gemini_text_async",
        AsyncMock(return_value=(SimpleNamespace(text=json.dumps({
            "specialty": "Хірург",
            "group_summary": "Усе коротко.",
            "new_facts": [],
        }, ensure_ascii=False)), None)),
    )
    await um.process_group_memory_daemon_batch(min_new_messages=1, limit=5)
    assert len(saved_calls) == 1
    assert saved_calls[0]["group_summary"].startswith("Кейс 1: доктор работает universal адгезивом")
    assert saved_calls[0]["last_group_analyzed_id"] is None


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
