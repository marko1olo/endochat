import asyncio
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

REPO_ROOT = str(Path(__file__).resolve().parents[1])
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import gemini_client  # noqa: E402
import runtime_guard  # noqa: E402
import vision  # noqa: E402


def _patch_state_files(tmpdir: str):
    return patch.multiple(
        gemini_client,
        BANNED_MODELS_FILE=os.path.join(tmpdir, "banned_models.json"),
        BANNED_MODEL_REASONS_FILE=os.path.join(tmpdir, "banned_model_reasons.json"),
        KEY_COOLDOWN_FILE=os.path.join(tmpdir, "key_cooldowns.json"),
        MODEL_KEY_COOLDOWN_FILE=os.path.join(tmpdir, "model_key_cooldowns.json"),
        MODEL_FAILURES_FILE=os.path.join(tmpdir, "model_failures.json"),
        GROUNDING_COOLDOWN_FILE=os.path.join(tmpdir, "grounding_cooldowns.json"),
    )


@pytest.fixture(autouse=True)
def _isolate_vision_clean_status_path(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_guard, "SUMMARY_STATUS_PATH", str(tmp_path / "bot_summary_status.json"))


def test_vision_dual_parsing_clean():
    raw_sample = """
[ПОДРОБНОЕ ОПИСАНИЕ]
<разбор>
Клинический протокол 21: от деструкции до временной реабилитации.
На прицельной визиографии 21: коронковая часть разрушена на 2/3.
[КРАТКАЯ ПОДПИСЬ]
<108 симв>
21: деструкция коронковой части, апикальный периодонтит
[МЕТАДАННЫЕ]
{"modality":"CLINICAL_PHOTO","has_clinical_doubt":false,"target_tooth":21,"doubt_subject":null,"recommended_quadrant":2}
"""
    detailed, short = vision.parse_dual_vision_description(raw_sample)
    assert "<разбор>" not in detailed, "<разбор> leaked in detailed"
    assert "<108 симв>" not in short, "<108 симв> leaked in short"
    assert "modality" not in detailed, "JSON leaked in detailed"
    assert "modality" not in short, "JSON leaked in short"
    assert vision.AGENTROUTER_VISION_HTTP_TIMEOUT_SECONDS >= 65


def test_note_key_failure_request_id_402_404_sensitive_words_not_banned():
    with tempfile.TemporaryDirectory() as tmpdir, _patch_state_files(tmpdir):
        reason = gemini_client.note_key_failure(
            "agentrouter",
            "sk-ar-test-0001",
            'HTTP 500: {"error":"sensitive words detected","request_id":"req_402_404_500"}',
            model_name="deepseek-v4.1-flash",
        )
        assert reason == "content_blocked"
        assert "deepseek-v4.1-flash" not in gemini_client.get_banned_models()

        # Digits 402/404 inside request_id must not trigger 402/404 model bans
        reason_req_id = gemini_client.note_key_failure(
            "agentrouter",
            "sk-ar-test-0001",
            "Gateway error request_id=40200404-abc request_id: 402",
            model_name="deepseek-v4.1-flash",
        )
        assert reason_req_id == "request_failed"
        assert "deepseek-v4.1-flash" not in gemini_client.get_banned_models()

        # Real 402 budget pool error still bans the specific model
        reason_402 = gemini_client.note_key_failure(
            "agentrouter",
            "sk-ar-test-0001",
            "Error code: 402 - budget pool exhausted for model",
            model_name="deepseek-v4.1-flash",
        )
        assert reason_402 == "model_overloaded"
        assert "deepseek-v4.1-flash" in gemini_client.get_banned_models()


def test_routing_kinds_and_validator_timeout_contract():
    assert "group_web_lookup" in gemini_client.CHAT_KINDS
    assert "bot_mention_ebm_fallback" in gemini_client.CHAT_KINDS
    assert "inflight_triage" in gemini_client.TRIAGE_KINDS
    assert "response_validator" in gemini_client.CHAT_KINDS
    assert "response_validator" not in gemini_client.TRIAGE_KINDS

    cascade = [
        ("gemini-3.1-flash-lite", "gemini"),
        ("openai/gpt-oss-120b", "groq"),
    ]
    summary_kinds = frozenset({"daily", "weekly", "group_summary"})

    t_prod = gemini_client.compute_call_timeout(
        provider="gemini",
        model_name="gemini-3.1-flash-lite",
        model_index=0,
        active_cascade=cascade,
        remaining_time=24.0,
        timeout=25.0,
        is_triage=False,
        is_chatbot=False,
        thinking_level="HIGH",
        summary_kinds=summary_kinds,
        kind="response_validator",
        attempt=0,
        attempts_planned=1,
        is_validator=True,
    )
    assert 15.0 < t_prod <= 22.5

    t_val_35 = gemini_client.compute_call_timeout(
        provider="gemini",
        model_name="gemini-3.1-flash-lite",
        model_index=0,
        active_cascade=cascade,
        remaining_time=33.25,
        timeout=35.0,
        is_triage=False,
        is_chatbot=False,
        thinking_level="MEDIUM",
        summary_kinds=summary_kinds,
        kind="response_validator",
        attempt=0,
        attempts_planned=1,
        is_validator=True,
    )
    assert 20.0 < t_val_35 <= 30.0

    t_short = gemini_client.compute_call_timeout(
        provider="gemini",
        model_name="gemini-3.1-flash-lite",
        model_index=0,
        active_cascade=cascade,
        remaining_time=14.5,
        timeout=15.0,
        is_triage=False,
        is_chatbot=False,
        thinking_level="HIGH",
        summary_kinds=summary_kinds,
        kind="response_validator",
        attempt=0,
        attempts_planned=1,
        is_validator=True,
    )
    assert 10.0 <= t_short <= 14.0


def test_cyrillic_prompt_preemptively_skips_gpt_oss_120b():
    called_models = []

    class _FakeCompletions:
        def __init__(self, provider: str):
            self.provider = provider

        def create(self, **kwargs):
            model = kwargs["model"]
            called_models.append((self.provider, model))
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content="Клинический ответ по эндодонтическому лечению зуба 36 с изоляцией коффердамом."
                        ),
                        finish_reason="stop",
                    )
                ]
            )

    def _fake_client(provider, api_key, timeout=650.0):
        return SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions(provider)))

    cyr_prompt = "А" * 14000  # 14k chars < 24k old threshold, but > 7200 Cyrillic tokens
    with (
        tempfile.TemporaryDirectory() as tmpdir,
        _patch_state_files(tmpdir),
        patch.object(
            gemini_client,
            "cascade_for_context",
            return_value=[("openai/gpt-oss-120b", "groq"), ("gemini-3.5-flash-lite", "gemini")],
        ),
        patch.object(gemini_client, "provider_pool", return_value=["fake-key-1"]),
        patch.object(gemini_client, "get_banned_models", return_value={}),
        patch.object(gemini_client, "available_keys", return_value=(["fake-key-1"], [], 0)),
        patch.object(gemini_client, "get_provider_client", side_effect=_fake_client),
        patch.object(gemini_client, "_sleep_with_status"),
        patch.object(runtime_guard, "write_summary_status"),
    ):
        res = gemini_client.generate_text(
            cyr_prompt,
            status_context={"kind": "pm_chat", "thinking_level": "HIGH"},
            timeout=90.0,
        )

    res_text = getattr(res, "text", res)
    assert res_text and "эндодонтическому" in res_text
    assert ("groq", "openai/gpt-oss-120b") not in called_models
    assert ("gemini", "gemini-3.5-flash-lite") in called_models


def test_agentrouter_responses_400_fallback_does_not_loop_to_responses():
    responses_calls = []
    chat_calls = []

    class _FakeHttpResp:
        status_code = 400
        text = "bad request payload"

        def close(self):
            return None

    class _FakeCompletions:
        def create(self, **kwargs):
            chat_calls.append(dict(kwargs))
            if "reasoning_effort" in kwargs:
                raise TypeError("create() got an unexpected keyword argument 'reasoning_effort'")
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content="Успешный ответ после fallback на chat.completions."),
                        finish_reason="stop",
                    )
                ]
            )

    def _fake_post(url, **kwargs):
        responses_calls.append(url)
        return _FakeHttpResp()

    with (
        tempfile.TemporaryDirectory() as tmpdir,
        _patch_state_files(tmpdir),
        patch.object(gemini_client, "cascade_for_context", return_value=[("gpt-6.2-sol", "agentrouter")]),
        patch.object(gemini_client, "provider_pool", return_value=["sk-ar-1"]),
        patch.object(gemini_client, "get_banned_models", return_value={}),
        patch.object(gemini_client, "available_keys", return_value=(["sk-ar-1"], [], 0)),
        patch.object(
            gemini_client,
            "get_provider_client",
            return_value=SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions())),
        ),
        patch.object(gemini_client, "_sleep_with_status"),
        patch.object(runtime_guard, "write_summary_status"),
        patch("requests.post", side_effect=_fake_post),
    ):
        res = gemini_client.generate_text(
            "Короткий клинический вопрос по ревизии зуба 26",
            status_context={"kind": "pm_chat", "thinking_level": "HIGH"},
            timeout=60.0,
        )

    res_text = getattr(res, "text", res)
    assert res_text == "Успешный ответ после fallback на chat.completions."
    assert len(responses_calls) == 1
    assert len(chat_calls) == 2
    assert "reasoning_effort" in chat_calls[0]
    assert "reasoning_effort" not in chat_calls[1]


def test_vision_cjk_cache_hit_invalidation_and_skip_fallback():
    img_bytes = b"\xff\xd8\xff\xe0dummy-jpeg-bytes"
    cache_key = vision._compute_vision_cache_key([img_bytes], None)
    clean_text = (
        "На прицельном рентгеновском снимке зуба 36 определяется очаг периапикального "
        "разрежения костной ткани у дистального корня, корневые каналы обтурированы неравномерно."
    )

    async def _fake_prep(fp, timeout=45):
        return img_bytes, None

    cascade_calls = []

    async def _fake_cascade(*args, **kwargs):
        cascade_calls.append(True)
        return vision.VisionDescription(
            clean_text,
            image_urls=["data:image/jpeg;base64,test"],
            short_caption="36: периапикальное разрежение",
            metadata={"modality": "PERIAPICAL_XRAY"},
        )

    with (
        tempfile.TemporaryDirectory() as tmpdir,
        _patch_state_files(tmpdir),
        patch.object(vision, "VISION_CACHE_FILE", os.path.join(tmpdir, "vision_cache.json")),
        patch.dict(
            vision._VISION_CACHE,
            {cache_key: {"text": "Прицельный снимок 宽ом апексе зуба 36", "short_caption": "36: 宽ом", "ts": 1.0}},
            clear=True,
        ),
        patch("os.path.exists", return_value=True),
        patch.object(vision, "prepare_image_for_analysis", side_effect=_fake_prep),
        patch.object(vision, "_describe_bytes_cascade", side_effect=_fake_cascade),
    ):
        res = asyncio.run(vision.describe_image(["dummy.jpg"], use_cache=True))
        assert len(cascade_calls) == 1
        assert res is not None
        assert not vision._has_cjk(str(res))
        assert vision._VISION_CACHE[cache_key]["text"] == clean_text

        # Fallback result must not be written into cache
        vision._VISION_CACHE.clear()
        fb_desc = vision.VisionDescription("Fallback English short note with 宽", image_urls=["data:..."])
        fb_desc._is_fallback = True
        with patch.object(vision, "_describe_bytes_cascade", return_value=fb_desc):
            res_fb = asyncio.run(vision.describe_image(["dummy.jpg"], use_cache=True))
        assert res_fb is not None
        assert cache_key not in vision._VISION_CACHE


def test_vision_cjk_translation_uses_gemini_not_groq_qwen():
    groq_called = []
    gemini_calls = []

    class _BadGroqCompletions:
        async def create(self, **kwargs):
            groq_called.append(kwargs.get("model"))
            raise AssertionError("Must not reuse rate-limited Groq/qwen client")

    class _GoodGeminiCompletions:
        async def create(self, **kwargs):
            gemini_calls.append(kwargs.get("model"))
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content="На рентгенограмме зуба 36 определяется периапикальный очаг деструкции у медиального корня."
                        )
                    )
                ]
            )

    bad_groq_client = SimpleNamespace(chat=SimpleNamespace(completions=_BadGroqCompletions()))

    def _fake_async_openai(**kwargs):
        return SimpleNamespace(chat=SimpleNamespace(completions=_GoodGeminiCompletions()))

    with (
        tempfile.TemporaryDirectory() as tmpdir,
        _patch_state_files(tmpdir),
        patch.dict(os.environ, {"GOOGLE_API_KEYS": "gkey-alt-1", "GROQ_API_KEYS": "qkey-1", "AGENTROUTER_API_KEYS": ""}, clear=False),
        patch.object(gemini_client, "available_keys", side_effect=lambda prov, keys, model_name=None: (list(keys), [], 0)),
        patch.object(vision, "AsyncOpenAI", side_effect=_fake_async_openai),
    ):
        translated = asyncio.run(
            vision._translate_description_to_russian(
                "У зуба 36 宽ом канале определяется периапикальный очаг.",
                client=bad_groq_client,
                provider="groq",
                model_name="qwen/qwen3.8-27b",
                api_key="qkey-1",
            )
        )

    assert groq_called == []
    assert gemini_calls and gemini_calls[0].startswith("gemini-")
    assert translated and not vision._has_cjk(translated)
    assert "периапикальный" in translated


def test_vision_resolution_budget_groq_compression_max_tokens_and_short_endings():
    import io
    import numpy as np
    from PIL import Image
    import media_tools

    # 1. media_tools._prepare_image_sync keeps up to 1280px at quality=85
    rng = np.random.default_rng(7)
    arr = rng.integers(0, 256, size=(1200, 1600, 3), dtype=np.uint8)
    with tempfile.TemporaryDirectory() as tmpdir:
        src_path = os.path.join(tmpdir, "big_rad.png")
        Image.fromarray(arr, mode="RGB").save(src_path, format="PNG")
        out_bytes, err = media_tools._prepare_image_sync(src_path)
        assert err is None and out_bytes
        with Image.open(io.BytesIO(out_bytes)) as out_img:
            assert max(out_img.size) == 1280
            assert out_img.size == (1280, 960)

    # 2. Realistic vision_cascade_budget_seconds with 1 AgentRouter timeout + remaining models
    expected_budget = min(
        600,
        int(
            vision.AGENTROUTER_VISION_HTTP_TIMEOUT_SECONDS
            + (vision.VISION_MODEL_POOL_SIZE - 1)
            * vision.VISION_KEYS_PER_MODEL
            * (vision.GROQ_HTTP_TIMEOUT_SECONDS + vision.VISION_MIN_CALL_INTERVAL_SECONDS)
        ),
    )
    assert vision.vision_cascade_budget_seconds() == expected_budget
    assert vision.VISION_MAX_TOTAL_RAW_BYTES == 900_000
    assert vision.VISION_PREFLIGHT_TIERS[0] == (1280, 82)

    # 3. Groq compresses single >220KB frame while Gemini keeps full-res and omits max_tokens;
    #    multi-image albums (2+ frames) skip Qwen completely to avoid 950 OTPM truncation!
    big_frames = []
    for seed in range(2):
        f_arr = np.random.default_rng(100 + seed).integers(0, 256, size=(600, 600, 3), dtype=np.uint8)
        buf = io.BytesIO()
        Image.fromarray(f_arr, mode="RGB").save(buf, format="JPEG", quality=85)
        big_frames.append(buf.getvalue())
    assert 220_000 < sum(len(b) for b in big_frames) < vision.VISION_MAX_TOTAL_RAW_BYTES
    full_urls = vision._build_image_data_urls(big_frames)
    seen_calls = []

    class _SpyComp:
        async def create(self, **kwargs):
            urls = [c["image_url"]["url"] for c in kwargs["messages"][0]["content"] if c.get("type") == "image_url"]
            raw_sum = sum(len(u.split(",", 1)[1]) * 3 // 4 for u in urls)
            seen_calls.append((kwargs["model"], kwargs.get("max_tokens"), raw_sum, urls))
            if kwargs["model"].startswith("gemini-"):
                raise RuntimeError("429 quota exceeded")
            return SimpleNamespace(
                choices=[SimpleNamespace(
                    message=SimpleNamespace(content="На рентгенограммах зуба 36 канал MB."),
                    finish_reason="stop",
                )]
            )

    # 3a. 2-image album skips qwen/qwen3.8-27b and falls through to first-class Llama 4 Scout
    with (
        tempfile.TemporaryDirectory() as tmpdir,
        _patch_state_files(tmpdir),
        patch.dict(os.environ, {"GOOGLE_API_KEYS": "gk-1", "GROQ_API_KEYS": "qk-1", "AGENTROUTER_API_KEYS": ""}, clear=False),
        patch.object(vision.config, "AGENTROUTER_KEYS", []),
        patch.object(vision, "VISION_MIN_CALL_INTERVAL_SECONDS", 0.0),
        patch.object(vision, "AsyncOpenAI", lambda **kw: SimpleNamespace(chat=SimpleNamespace(completions=_SpyComp()))),
    ):
        res_multi = asyncio.run(
            vision._describe_bytes_cascade(
                list(big_frames), list(full_urls), "Разбор снимков", allow_split=False
            )
        )
    assert res_multi is not None
    assert all(c[0] != "qwen/qwen3.8-27b" for c in seen_calls)
    assert any(c[0] == "meta-llama/llama-4-scout-17b-16e-instruct" for c in seen_calls)
    gem_multi = next(c for c in seen_calls if c[0].startswith("gemini-"))
    assert gem_multi[1] is None and gem_multi[3] == full_urls

    # 3b. Single >220KB frame compresses for Groq while Gemini keeps full-res
    single_big = big_frames[0]
    assert len(single_big) > 220_000
    single_url = vision._build_image_data_urls([single_big])
    seen_calls.clear()
    with (
        tempfile.TemporaryDirectory() as tmpdir,
        _patch_state_files(tmpdir),
        patch.dict(os.environ, {"GOOGLE_API_KEYS": "gk-1", "GROQ_API_KEYS": "qk-1", "AGENTROUTER_API_KEYS": ""}, clear=False),
        patch.object(vision.config, "AGENTROUTER_KEYS", []),
        patch.object(vision, "VISION_MIN_CALL_INTERVAL_SECONDS", 0.0),
        patch.object(vision, "AsyncOpenAI", lambda **kw: SimpleNamespace(chat=SimpleNamespace(completions=_SpyComp()))),
    ):
        res = asyncio.run(
            vision._describe_bytes_cascade(
                [single_big], list(single_url), "Разбор снимка", allow_split=False
            )
        )

    assert res is not None and "MB." in str(res)
    assert res.image_urls == single_url
    gem_call = next(c for c in seen_calls if c[0].startswith("gemini-"))
    groq_call = next(c for c in seen_calls if c[0] == "meta-llama/llama-4-scout-17b-16e-instruct")
    assert gem_call[1] is None
    assert gem_call[3] == single_url
    assert groq_call[2] <= 220_500, f"Groq batch not compressed: {groq_call[2]}"

    # 4. Short clinical endings ("мм.", "I.", "MB.", etc.) are not discarded as truncated
    for ending in ("2 мм.", "5 см.", "4 мг.", "1 мл.", "3 г.", "2 ч.", "класс I.", "класс II.", "класс III.", "класс IV.", "тип A.", "тип B.", "тип C.", "тип D.", "канал MB.", "канал DB.", "канал ML.", "канал DL.", "п.", "№."):
        phrase = f"Зуб 36: {ending}"

        class _EndComp:
            async def create(self, **kwargs):
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content=phrase), finish_reason="stop")]
                )

        with (
            tempfile.TemporaryDirectory() as tmpdir,
            _patch_state_files(tmpdir),
            patch.dict(os.environ, {"GOOGLE_API_KEYS": "gk-1", "GROQ_API_KEYS": "", "AGENTROUTER_API_KEYS": ""}, clear=False),
            patch.object(vision, "VISION_MIN_CALL_INTERVAL_SECONDS", 0.0),
            patch.object(vision, "AsyncOpenAI", lambda **kw: SimpleNamespace(chat=SimpleNamespace(completions=_EndComp()))),
        ):
            r_ok = asyncio.run(
                vision._describe_bytes_cascade([b"jpeg"], ["data:image/jpeg;base64,AA=="], "Опиши", allow_split=False)
            )
        assert r_ok is not None, f"Clinical short ending falsely flagged truncated: {phrase}"

    # 5. _translate_description_to_russian omits max_tokens on Gemini (no artificial 4096 cap)
    seen_tr_tokens = []

    class _TrComp:
        async def create(self, **kwargs):
            seen_tr_tokens.append(kwargs.get("max_tokens"))
            return SimpleNamespace(
                choices=[SimpleNamespace(
                    message=SimpleNamespace(content="На снимке зуба 36 определяется периапикальный очаг деструкции у медиального корня.")
                )]
            )

    with (
        tempfile.TemporaryDirectory() as tmpdir,
        _patch_state_files(tmpdir),
        patch.dict(os.environ, {"GOOGLE_API_KEYS": "gk-1"}, clear=False),
        patch.object(gemini_client, "available_keys", side_effect=lambda prov, keys, model_name=None: (list(keys), [], 0)),
        patch.object(vision, "AsyncOpenAI", lambda **kw: SimpleNamespace(chat=SimpleNamespace(completions=_TrComp()))),
    ):
        tr = asyncio.run(vision._translate_description_to_russian("Tooth 36 periapical lesion.", provider="groq"))
    assert tr and seen_tr_tokens == [None]


def test_vision_artifact_cleanup_and_cad_prompt_contract():
    cleaned = vision.clean_vision_artifacts(
        "На скриншоте CAD/CAM Exocad: зазор 20 мкм.\n\nНастройка зазора\n\n(разбор)\n\n(без кавычек)\n\nНастройка зазора"
    )
    assert "(разбор)" not in cleaned.lower()
    assert "(без кавычек)" not in cleaned.lower()
    assert cleaned.count("Настройка зазора") == 1

    # Fallback keeps clean modality priority and word-bounded meme check (no currency/poster regex soup)
    assert vision.classify_modality_fallback("Скриншот панорамного снимка ОПТГ: имплант и коронка 3.6") == "PANORAMIC_OPG"
    assert vision.classify_modality_fallback("Скриншот прицельного снимка: коронка на зубе 2.6") == "PERIAPICAL_XRAY"
    assert vision.classify_modality_fallback("Скриншот Exocad: цементный зазор (cement gap) на коронке 2.6") == "CLINICAL_PHOTO"
    assert vision.classify_modality_fallback("Скриншот окна 3Shape / Bluecam, граница препарирования") == "CLINICAL_PHOTO"
    assert vision.classify_modality_fallback("Обычный скриншот Telegram с вопросом про Exocad и рекламой курса") == "NON_DENTAL"
    assert vision.classify_modality_fallback("Мем про 3D моделирование зубов и цену") == "NON_DENTAL"
    assert vision.classify_modality_fallback("Прайс-лист на моделирование в Medit и iTero") == "NON_DENTAL"
    assert vision.classify_modality_fallback("Скриншот поста про выступление министра культуры") == "NON_DENTAL"
    assert vision.classify_modality_fallback("Клиническая фотография резорбируемой мембраны при костной пластике") == "CLINICAL_PHOTO"
    assert vision.classify_modality_fallback("Смешной мем про понедельник") == "NON_DENTAL"

    # Non-JSON [МЕТАДАННЫЕ] fallback must also keep CAD/CAM screenshots as CLINICAL_PHOTO,
    # while rejecting explicit Telegram/ad/meme screenshots mentioning CAD brands
    cad_meta = vision.extract_vision_metadata(
        "[ПОДРОБНОЕ ОПИСАНИЕ]\nКарта зазоров в Exocad.\n[МЕТАДАННЫЕ]\nТип: скриншот Exocad, цементный зазор, зуб 16"
    )
    assert cad_meta.get("modality") == "CLINICAL_PHOTO", f"Unexpected modality: {cad_meta}"
    ad_meta = vision.extract_vision_metadata(
        "[МЕТАДАННЫЕ]\nОбычный скриншот Telegram с вопросом про Exocad и рекламой курса"
    )
    assert ad_meta.get("modality") == "NON_DENTAL", f"Unexpected modality: {ad_meta}"

    # CAD/CAM screenshot classification lives in the Vision LLM prompt, not substring blacklists
    captured_prompts = []

    async def _fake_cascade(img_bytes, img_urls, sys_prompt, **_kw):
        captured_prompts.append(sys_prompt)
        return vision.VisionDescription(
            "CAD/CAM моделирование в Exocad.", image_urls=img_urls, short_caption="Exocad", metadata={"modality": "CLINICAL_PHOTO"}
        )

    with (
        tempfile.TemporaryDirectory() as tmpdir,
        patch.object(vision, "VISION_CACHE_FILE", os.path.join(tmpdir, "vc.json")),
        patch.object(vision, "_describe_bytes_cascade", side_effect=_fake_cascade),
    ):
        from PIL import Image
        img_file = Path(tmpdir) / "cad.jpg"
        Image.new("RGB", (4, 4), color=(120, 180, 120)).save(img_file, format="JPEG")
        res = asyncio.run(vision.describe_image([str(img_file)], caption="Зеленая зона 0, желтая 0,045", use_cache=False))
    assert res is not None and captured_prompts
    for tok in ("Exocad", "3Shape", "Bluecam", "hyperDENT", "CEREC", "CRM", "НЕ NON_DENTAL"):
        assert tok in captured_prompts[0], f"Missing {tok!r} in vision prompt"
    assert "(разбор)" not in captured_prompts[0] and "(без кавычек)" not in captured_prompts[0]
    assert "не меняй цвета и значения местами" in captured_prompts[0]


def test_short_groq_429_does_not_poison_whisper_or_other_models():
    with tempfile.TemporaryDirectory() as tmpdir, _patch_state_files(tmpdir):
        reason = gemini_client.note_key_failure(
            "groq",
            "gq-shared-key-1",
            "Error code: 429 - Rate limit reached for model `qwen/qwen3.8-27b` on tokens per minute (TPM). Please try again in 6.5s.",
            model_name="qwen/qwen3.8-27b",
        )
        assert reason == "key_rate_limited"
        live_qwen, cooling_qwen, wait_qwen = gemini_client.available_keys(
            "groq", ["gq-shared-key-1"], model_name="qwen/qwen3.8-27b"
        )
        assert live_qwen == [] and cooling_qwen == ["gq-shared-key-1"]
        assert 1 <= wait_qwen <= 15, f"Expected short model-scoped cooldown, got {wait_qwen}s"
        # Whisper (no model_name) and gpt-oss-120b on the same key stay LIVE
        live_whisper, _, _ = gemini_client.available_keys("groq", ["gq-shared-key-1"])
        live_gpt, _, _ = gemini_client.available_keys("groq", ["gq-shared-key-1"], model_name="openai/gpt-oss-120b")
        assert live_whisper == ["gq-shared-key-1"]
        assert live_gpt == ["gq-shared-key-1"]


def test_budget_reserve_fixed_cap_and_cascade_fallbacks_and_truncated_warning():
    assert gemini_client.BUDGET_RESERVE_SHARE == 0.95
    assert gemini_client._compute_usable_budget(180.0) == (171.0, 9.0)
    assert gemini_client._compute_usable_budget(600.0) == (575.0, 25.0)
    assert gemini_client._compute_usable_budget(2100.0) == (2075.0, 25.0)

    # No mid-list cut silently accepted as complete
    assert gemini_client._is_safe_truncated_draft("Протокол:\n- Глубина 5 мм") is False

    # finish_reason="length" draft returned on exhaustion MUST carry visible incomplete warning
    long_draft = ("Клинический этап обработки корневого канала зуба 36 выполняется под коффердамом с ирригацией гипохлоритом натрия. " * 14).strip()
    assert len(long_draft) >= 1200

    class _LenComp:
        def create(self, **kwargs):
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=long_draft), finish_reason="length")]
            )

    with (
        tempfile.TemporaryDirectory() as tmpdir,
        _patch_state_files(tmpdir),
        patch.object(gemini_client, "cascade_for_context", return_value=[("gemini-3.5-flash-lite", "gemini")]),
        patch.object(gemini_client, "provider_pool", return_value=["gk-1"]),
        patch.object(gemini_client, "get_provider_client", return_value=SimpleNamespace(chat=SimpleNamespace(completions=_LenComp()))),
        patch.object(gemini_client, "_sleep_with_status"),
        patch.object(runtime_guard, "write_summary_status"),
    ):
        out = gemini_client.generate_text("Протокол 36", status_context={"kind": "pm_chat"}, timeout=60.0)
    assert out is not None and out.truncated is True
    assert "мог оборваться" in out.text

    # Logical fallback completeness in cascade_for_context
    with patch.object(gemini_client, "provider_pool", return_value=["k-1"]):
        val_no_ar = gemini_client.cascade_for_context({"kind": "response_validator", "primary_provider": "gemini"})
        val_names = [m for m, _ in val_no_ar]
        for expected in ("gemini-3.1-flash-lite", "gemma-4-31b-it", "gemma-4-26b-a4b-it", "qwen/qwen3.8-27b", "deepseek-v4.1-flash"):
            assert expected in val_names, f"Missing {expected} in response_validator: {val_names}"
        val_ar_primary = gemini_client.cascade_for_context({"kind": "response_validator", "primary_provider": "agentrouter"})
        assert all(p != "agentrouter" for _, p in val_ar_primary)

        daily_names = [m for m, _ in gemini_client.cascade_for_context({"kind": "daily"})]
        assert daily_names.index("openai/gpt-oss-120b") < daily_names.index("qwen/qwen3.8-27b")
        assert "gemma-4-31b-it" in daily_names and "gemma-4-26b-a4b-it" in daily_names

        vis_names = [m for m, _ in gemini_client.cascade_for_context({"kind": "vision"})]
        for expected in ("gemini-3-flash-preview", "gemini-helium", "gemini-3.8-flash", "gemini-4-hydrogen", "gemini-3.6-flash", "meta-llama/llama-4-scout-17b-16e-instruct", "qwen/qwen3.8-27b", "deepseek-v4.1-flash"):
            assert expected in vis_names, f"Missing {expected} in vision cascade: {vis_names}"

        for kind in ("daemon_memory_pm", "daemon_memory", "protocol_extraction"):
            names = [m for m, _ in gemini_client.cascade_for_context({"kind": kind})]
            assert "gemini-helium" in names and "gemini-3.6-flash" in names

        for kind in ("pm_web_lookup", "pm_chat"):
            names = [m for m, _ in gemini_client.cascade_for_context({"kind": kind, "thinking_level": "HIGH"})]
            assert "gemma-4-26b-a4b-it" in names


def test_grounding_429_boundary_high_thinking_and_ffmpeg_timeout():
    # 1. _ffmpeg_to honors optional timeout kwarg
    seen_to = []
    with (
        patch.object(gemini_client, "ffmpeg_binary", return_value="ffmpeg"),
        patch("subprocess.run", side_effect=lambda *a, **kw: seen_to.append(kw.get("timeout")) or (_ for _ in ()).throw(RuntimeError("stop"))),
    ):
        gemini_client._ffmpeg_to("in.ogg", "out.wav", ["-ar", "16000"], timeout=17.5)
    assert seen_to == [17.5]

    # 2. generate_google_grounding keeps HIGH thinking even when rem_call < 45s
    #    and ignores request_id=req_429001 when detecting 429
    seen_cfgs = []

    class _FakeModels:
        def __init__(self, key):
            self.key = key

        def generate_content(self, model=None, contents=None, config=None):
            seen_cfgs.append((model, getattr(getattr(config, "thinking_config", None), "thinking_level", None)))
            if len(seen_cfgs) == 1:
                raise RuntimeError("HTTP 500 error request_id=req_429001")
            return SimpleNamespace(text="Ответ EBM [1].", candidates=[])

    class _FakeGenaiClient:
        def __init__(self, api_key=None, http_options=None):
            self.models = _FakeModels(api_key)

        def close(self):
            return None

    class _FakeTypes:
        Tool = staticmethod(lambda **kw: kw)
        GoogleSearch = staticmethod(lambda: {})
        HttpOptions = staticmethod(lambda **kw: SimpleNamespace(**kw))
        ThinkingConfig = staticmethod(lambda **kw: SimpleNamespace(**kw))
        GenerateContentConfig = staticmethod(lambda **kw: SimpleNamespace(**kw))

    fake_google = SimpleNamespace(genai=SimpleNamespace(Client=_FakeGenaiClient, types=_FakeTypes))
    with (
        tempfile.TemporaryDirectory() as tmpdir,
        _patch_state_files(tmpdir),
        patch.dict(sys.modules, {"google": fake_google, "google.genai": fake_google.genai, "google.genai.types": _FakeTypes}),
        patch.object(gemini_client.config, "GOOGLE_KEYS", ["gk-g-1"]),
        patch.object(gemini_client, "_GROUNDING_CACHE", {}),
        patch.object(gemini_client, "_GROUNDING_KEY_COOLDOWNS", {}),
        patch.object(gemini_client, "note_key_failure", return_value="request_failed"),
    ):
        res, err = gemini_client.generate_google_grounding("EBM query unique test", timeout=25.0)
    assert err is None and res and "Ответ EBM" in res["text"]
    assert all(level == "HIGH" for _, level in seen_cfgs if level is not None)
    assert len(gemini_client._GROUNDING_KEY_COOLDOWNS) == 0


if __name__ == "__main__":
    test_vision_dual_parsing_clean()
    test_note_key_failure_request_id_402_404_sensitive_words_not_banned()
    test_routing_kinds_and_validator_timeout_contract()
    test_cyrillic_prompt_preemptively_skips_gpt_oss_120b()
    test_agentrouter_responses_400_fallback_does_not_loop_to_responses()
    test_vision_cjk_cache_hit_invalidation_and_skip_fallback()
    test_vision_cjk_translation_uses_gemini_not_groq_qwen()
    print("SUCCESS: vision and cascade regression checks passed!")
