# -*- coding: utf-8 -*-
"""
Комплексные регрессионные тесты для:
1. vision.py: адаптивное сжатие альбомов 2-5 кадров, ступенчатое восстановление при 413,
   покадровый split fallback при 413, батчинг >3 кадров на Groq, независимость порядка ключей метаданных.
2. html_safe.py: LIFO-балансировка перекрёстных тегов, теги с дефисом (<tg-spoiler>),
   разбиение <pre><code> и <a href="..."> без потери текста и превышения лимита,
   sanitize_telegram_html, экранирование < и & в clean_markdown_to_html.
3. web_lookup.py, search_engine.py, search_engine_safe.py: защита от не-HTTP(S) схем,
   IPv4-mapped IPv6 SSRF, HTML-комментариев, None/невалидных полей, переполнения footer.
4. digest_pdf.py, protocol_extractor.py, distiller.py: UTF-8 суррогаты, <script>,
   списочные поля LLM в протоколах, сохранение true/false/null внутри строк JSON.
"""

import asyncio
import io
import os
import re
import sys

import numpy as np
from PIL import Image

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import digest_pdf  # noqa: E402
import distiller  # noqa: E402
import gemini_client  # noqa: E402
import html_safe  # noqa: E402
import protocol_extractor  # noqa: E402
import search_engine  # noqa: E402
import search_engine_safe  # noqa: E402
import vision  # noqa: E402
import web_lookup  # noqa: E402


def _make_noisy_jpeg_bytes(width: int = 850, height: int = 850, seed: int = 1, quality: int = 85) -> bytes:
    """Генерирует высокоэнтропийный JPEG, который плохо сжимается и занимает ~90-160 КБ."""
    rng = np.random.default_rng(seed)
    arr = rng.integers(0, 256, size=(height, width, 3), dtype=np.uint8)
    img = Image.fromarray(arr, mode="RGB")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def _setup_isolated_vision(tmp_path, monkeypatch):
    monkeypatch.setattr(gemini_client, "KEY_COOLDOWN_FILE", str(tmp_path / "key_cooldowns.json"))
    monkeypatch.setattr(gemini_client, "MODEL_KEY_COOLDOWN_FILE", str(tmp_path / "model_key_cooldowns.json"))
    monkeypatch.setattr(gemini_client, "BANNED_MODELS_FILE", str(tmp_path / "banned_models.json"))
    monkeypatch.setattr(gemini_client, "BANNED_MODEL_REASONS_FILE", str(tmp_path / "banned_model_reasons.json"))
    monkeypatch.setattr(gemini_client, "MODEL_FAILURES_FILE", str(tmp_path / "model_failures.json"))
    monkeypatch.setattr(gemini_client, "GROUNDING_COOLDOWN_FILE", str(tmp_path / "grounding_cooldowns.json"))
    monkeypatch.setattr(vision, "VISION_CACHE_FILE", str(tmp_path / "vision_cache.json"))
    monkeypatch.setattr(vision, "VISION_MIN_CALL_INTERVAL_SECONDS", 0.0)
    vision.clear_vision_cache()
    monkeypatch.delenv("GOOGLE_API_KEYS", raising=False)
    monkeypatch.delenv("GOOGLE_KEYS", raising=False)
    monkeypatch.delenv("GROQ_API_KEYS", raising=False)
    monkeypatch.delenv("GROQ_KEYS", raising=False)
    monkeypatch.delenv("AGENTROUTER_API_KEYS", raising=False)
    monkeypatch.delenv("AGENTROUTER_KEYS", raising=False)
    monkeypatch.setattr(vision.config, "GOOGLE_KEYS", ["gk-test-1", "gk-test-2"], raising=False)
    monkeypatch.setattr(vision.config, "GROQ_KEYS", ["gq-test-1"], raising=False)
    monkeypatch.setattr(vision.config, "AGENTROUTER_KEYS", [], raising=False)


# ---------------------------------------------------------------------------
# 1. VISION 413 ADAPTIVE COMPRESSION & ALBUM RECOVERY
# ---------------------------------------------------------------------------

def test_vision_album_preflight_budget_shrinks_large_album(tmp_path, monkeypatch):
    _setup_isolated_vision(tmp_path, monkeypatch)
    # 4 высокоэнтропийных снимка (~140 KB каждый -> ~560 KB суммарно > VISION_MAX_TOTAL_RAW_BYTES)
    frames = [_make_noisy_jpeg_bytes(700, 700, seed=i, quality=88) for i in range(4)]
    assert sum(len(b) for b in frames) > vision.VISION_MAX_TOTAL_RAW_BYTES

    fake_paths = []
    for idx, b in enumerate(frames):
        p = tmp_path / f"img_{idx}.jpg"
        p.write_bytes(b)
        fake_paths.append(str(p))

    async def fake_prep(fp, timeout=None):
        idx = int(os.path.basename(fp).split("_")[1].split(".")[0])
        return frames[idx], None

    monkeypatch.setattr(vision, "prepare_image_for_analysis", fake_prep)

    sent_payload_sizes = []

    class FakeCompletions:
        async def create(self, model=None, messages=None, max_tokens=None):
            content_arr = messages[0]["content"]
            img_urls = [c["image_url"]["url"] for c in content_arr if c.get("type") == "image_url"]
            sent_payload_sizes.append((len(img_urls), sum(len(u) for u in img_urls)))
            return type("R", (), {
                "choices": [type("C", (), {
                    "finish_reason": "stop",
                    "message": type("M", (), {
                        "content": "Прицельная рентгенография серии из 4 снимков: краевое прилегание коронок удовлетворительное."
                    })(),
                })()]
            })()

    class FakeAsyncOpenAI:
        def __init__(self, **kwargs):
            self.chat = type("Chat", (), {"completions": FakeCompletions()})()

    monkeypatch.setattr(vision, "AsyncOpenAI", FakeAsyncOpenAI)

    res = asyncio.run(vision.describe_image(fake_paths, is_passive=False))
    assert res is not None and "4 снимков" in res
    assert len(res.image_urls) == 4
    assert len(sent_payload_sizes) == 1
    n_imgs, b64_total = sent_payload_sizes[0]
    assert n_imgs == 4
    # Base64 ~ 4/3 от raw_bytes, поэтому потолок должен быть существенно ниже исходных ~750 КБ base64
    assert b64_total <= int(vision.VISION_MAX_TOTAL_RAW_BYTES * 1.45), f"b64_total={b64_total}"


def test_vision_413_retries_with_downscaling_before_giving_up(tmp_path, monkeypatch):
    _setup_isolated_vision(tmp_path, monkeypatch)
    frames = [_make_noisy_jpeg_bytes(600, 600, seed=10 + i, quality=82) for i in range(2)]
    fake_paths = []
    for idx, b in enumerate(frames):
        p = tmp_path / f"big_{idx}.jpg"
        p.write_bytes(b)
        fake_paths.append(str(p))

    async def fake_prep(fp, timeout=None):
        idx = int(os.path.basename(fp).split("_")[1].split(".")[0])
        return frames[idx], None

    monkeypatch.setattr(vision, "prepare_image_for_analysis", fake_prep)

    attempts = []

    class FakeCompletions:
        async def create(self, model=None, messages=None, max_tokens=None):
            content_arr = messages[0]["content"]
            b64_len = sum(len(c["image_url"]["url"]) for c in content_arr if c.get("type") == "image_url")
            attempts.append(b64_len)
            # Имитируем жёсткий лимит шлюза в 140 KB base64
            if b64_len > 140_000:
                raise Exception("Error code: 413 - Payload Too Large")
            return type("R", (), {
                "choices": [type("C", (), {
                    "finish_reason": "stop",
                    "message": type("M", (), {
                        "content": "На двух рентгенограммах зуба 4.6 очаг разрежения в области дистального корня."
                    })(),
                })()]
            })()

    class FakeAsyncOpenAI:
        def __init__(self, **kwargs):
            self.chat = type("Chat", (), {"completions": FakeCompletions()})()

    monkeypatch.setattr(vision, "AsyncOpenAI", FakeAsyncOpenAI)

    res = asyncio.run(vision.describe_image(fake_paths, is_passive=False))
    assert res is not None and "4.6" in res
    assert len(attempts) >= 2, f"Expected downscale retry after 413, got attempts={attempts}"
    assert attempts[-1] < attempts[0] and attempts[-1] <= 140_000


def test_vision_413_album_splits_to_per_image_when_multi_image_rejected(tmp_path, monkeypatch):
    _setup_isolated_vision(tmp_path, monkeypatch)
    # Компактные валидные JPEG-кадры, где сервер отклоняет любой запрос с >1 картинкой (413)
    frames = [_make_noisy_jpeg_bytes(240, 240, seed=20 + i, quality=60) for i in range(3)]
    fake_paths = []
    for idx, b in enumerate(frames):
        p = tmp_path / f"split_{idx}.jpg"
        p.write_bytes(b)
        fake_paths.append(str(p))

    async def fake_prep(fp, timeout=None):
        idx = int(os.path.basename(fp).split("_")[1].split(".")[0])
        return frames[idx], None

    monkeypatch.setattr(vision, "prepare_image_for_analysis", fake_prep)

    call_counts = []

    class FakeCompletions:
        async def create(self, model=None, messages=None, max_tokens=None):
            content_arr = messages[0]["content"]
            img_urls = [c["image_url"]["url"] for c in content_arr if c.get("type") == "image_url"]
            call_counts.append(len(img_urls))
            if len(img_urls) > 1:
                raise Exception("Request Entity Too Large (413)")
            idx_call = sum(1 for c in call_counts if c == 1)
            return type("R", (), {
                "choices": [type("C", (), {
                    "finish_reason": "stop",
                    "message": type("M", (), {
                        "content": f"Снимок {idx_call}: прицельная рентгенограмма зуба 3.{idx_call + 4}, канал обтурирован."
                    })(),
                })()]
            })()

    class FakeAsyncOpenAI:
        def __init__(self, **kwargs):
            self.chat = type("Chat", (), {"completions": FakeCompletions()})()

    monkeypatch.setattr(vision, "AsyncOpenAI", FakeAsyncOpenAI)

    res = asyncio.run(vision.describe_image(fake_paths, is_passive=False))
    assert res is not None
    assert len(res.image_urls) == 3
    assert "Снимок 1" in res and "Снимок 2" in res and "Снимок 3" in res
    assert call_counts.count(1) == 3


def test_vision_groq_batches_more_than_3_images(tmp_path, monkeypatch):
    _setup_isolated_vision(tmp_path, monkeypatch)
    monkeypatch.setattr(vision.config, "GOOGLE_KEYS", [], raising=False)
    frames = [_make_noisy_jpeg_bytes(200, 200, seed=30 + i, quality=55) for i in range(5)]
    fake_paths = []
    for idx, b in enumerate(frames):
        p = tmp_path / f"groq_{idx}.jpg"
        p.write_bytes(b)
        fake_paths.append(str(p))

    async def fake_prep(fp, timeout=None):
        idx = int(os.path.basename(fp).split("_")[1].split(".")[0])
        return frames[idx], None

    monkeypatch.setattr(vision, "prepare_image_for_analysis", fake_prep)

    batch_sizes = []

    class FakeCompletions:
        async def create(self, model=None, messages=None, max_tokens=None):
            img_urls = [c for c in messages[0]["content"] if c.get("type") == "image_url"]
            batch_sizes.append(len(img_urls))
            return type("R", (), {
                "choices": [type("C", (), {
                    "finish_reason": "stop",
                    "message": type("M", (), {
                        "content": f"Клинический фотопротокол: оценено {len(img_urls)} фото, краевая адаптация ровная."
                    })(),
                })()]
            })()

    class FakeAsyncOpenAI:
        def __init__(self, **kwargs):
            self.chat = type("Chat", (), {"completions": FakeCompletions()})()

    monkeypatch.setattr(vision, "AsyncOpenAI", FakeAsyncOpenAI)

    res = asyncio.run(vision.describe_image(fake_paths, is_passive=False))
    assert res is not None
    assert batch_sizes == [3, 2], f"Expected Groq to process [3, 2], got {batch_sizes}"
    assert len(res.image_urls) == 5


def test_vision_metadata_key_order_independent_and_empty_paths():
    raw = 'Ответ:\n{"has_clinical_doubt": false, "target_tooth": 36, "modality": "PERIAPICAL_XRAY"}'
    meta = vision.extract_vision_metadata(raw)
    assert meta.get("modality") == "PERIAPICAL_XRAY"
    assert meta.get("target_tooth") == 36
    assert asyncio.run(vision.describe_image([])) is None
    assert asyncio.run(vision.describe_image(None)) is None


# ---------------------------------------------------------------------------
# 2. HTML_SAFE SANITIZER, BALANCER, CHUNKER
# ---------------------------------------------------------------------------

def _assert_strict_lifo_telegram_html(fragment: str):
    for m in re.finditer("<", fragment):
        assert fragment.find(">", m.start()) != -1, f"Unclosed '<' in: {fragment!r}"
    assert not re.search(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)", fragment), f"Unescaped '&' in: {fragment!r}"
    stack = []
    for closing, name in re.findall(r"<(/?)([a-zA-Z][a-zA-Z0-9-]*)", fragment):
        name = name.lower()
        assert name in html_safe.TELEGRAM_ALLOWED_TAGS or name == "br", f"Disallowed tag <{name}>"
        if name == "br":
            continue
        if closing:
            assert stack and stack[-1] == name, f"LIFO mismatch </{name}> with stack {stack} in {fragment!r}"
            stack.pop()
        else:
            stack.append(name)
    assert not stack, f"Unclosed tags {stack} in {fragment!r}"


def test_balance_html_crossing_tags_and_tg_spoiler():
    fixed1, unclosed1 = html_safe.balance_html("<b><i>текст</b></i>")
    assert unclosed1 == []
    assert fixed1 == "<b><i>текст</i></b>", f"got {fixed1!r}"
    _assert_strict_lifo_telegram_html(fixed1)

    fixed2, unclosed2 = html_safe.balance_html("<b><i>текст</b>")
    assert unclosed2 == []
    assert fixed2 == "<b><i>текст</i></b>", f"got {fixed2!r}"
    _assert_strict_lifo_telegram_html(fixed2)

    spoiler = "<tg-spoiler>" + ("секретный протокол " * 40) + "</tg-spoiler>"
    parts = html_safe.split_html(spoiler, limit=180)
    assert len(parts) > 1
    for p in parts:
        assert len(p) <= 180
        assert "<tg>" not in p and "</tg>" not in p
        _assert_strict_lifo_telegram_html(p)


def test_split_html_pre_code_links_math_and_no_empty_chunks():
    code_html = "<pre><code>" + "\n".join(f"line_{i} = x + {i}" for i in range(180)) + "</code></pre>"
    parts = html_safe.split_html(code_html, limit=500)
    assert len(parts) > 2
    for p in parts:
        assert len(p) <= 500
        _assert_strict_lifo_telegram_html(p)
        assert p.startswith("<pre><code>") and p.endswith("</code></pre>")

    # Ссылка с href переоткрывается валидно
    long_link = '<a href="https://pubmed.ncbi.nlm.nih.gov/12345/">' + ("исследование " * 40) + "</a>"
    link_parts = html_safe.split_html(long_link, limit=200)
    assert len(link_parts) > 1
    for p in link_parts:
        assert len(p) <= 200
        _assert_strict_lifo_telegram_html(p)
        assert "<a>" not in p

    # Быстрый путь при len(text) == limit с незакрытым тегом не должен превышать limit
    exact_limit_unclosed = "<b><i>" + ("а" * 194)
    assert len(exact_limit_unclosed) == 200
    exact_parts = html_safe.split_html(exact_limit_unclosed, limit=200)
    assert all(len(p) <= 200 for p in exact_parts)
    for p in exact_parts:
        _assert_strict_lifo_telegram_html(p)

    # Пустые теги не порождают пустых чанков
    assert html_safe.split_html("<b>   </b>", limit=100) == []


def test_sanitize_telegram_html_and_clean_markdown():
    dirty = (
        '<p><b>Клиника:</b> pH < 5.5 & NaOCl > 3%.</p>'
        '<script>alert("xss")</script>'
        '<font color="red">важно</font>'
        '<a>битая ссылка</a> '
        '<a href="javascript:alert(1)">плохая</a> '
        '<a href="https://pubmed.ncbi.nlm.nih.gov/1/?a=1&b=2">PubMed</a> '
        '<code><b>жирный</b> std::vector<int></code> '
        '<b><i>перехлест</b></i>'
    )
    clean = html_safe.sanitize_telegram_html(dirty)
    _assert_strict_lifo_telegram_html(clean)
    assert "alert" not in clean
    assert "pH &lt; 5.5 &amp; NaOCl &gt; 3%." in clean
    assert "важно" in clean and "<font" not in clean
    assert "javascript:" not in clean
    assert 'href="https://pubmed.ncbi.nlm.nih.gov/1/?a=1&amp;b=2"' in clean
    assert "&lt;int&gt;" in clean

    md = (
        "### Разбор\n\n"
        "pH < 5.5 и NaOCl & EDTA.\n\n"
        "```python\nif a < b and c > d:\n    print('**not_bold**')\n```\n\n"
        "См. [PubMed](https://pubmed.ncbi.nlm.nih.gov/99/)."
    )
    rendered = html_safe.clean_markdown_to_html(md)
    assert "<b>Разбор</b>" in rendered
    assert "pH &lt; 5.5 и NaOCl &amp; EDTA." in rendered
    assert "<pre><code>if a &lt; b and c &gt; d:" in rendered
    assert "**not_bold**" in rendered
    assert '<a href="https://pubmed.ncbi.nlm.nih.gov/99/">PubMed</a>' in rendered


# ---------------------------------------------------------------------------
# 3. WEB LOOKUP & SEARCH ENGINES
# ---------------------------------------------------------------------------

def test_web_lookup_ssrf_schemes_and_malformed_inputs():
    assert web_lookup.parse_result({"text": "ok", "url": "javascript:alert(1)"}) is None
    assert web_lookup.parse_result({"text": "ok", "url": "file:///etc/passwd"}) is None
    assert web_lookup.parse_result({"text": "ok", "url": "http://[::ffff:127.0.0.1]/admin"}) is None
    assert web_lookup.parse_result({"text": "ok", "url": "http://[::ffff:169.254.169.254]/latest"}) is None
    assert web_lookup.parse_result({"text": None, "url": "https://ada.org/a"}) is None
    assert web_lookup.parse_result({"text": 12345, "url": "https://ada.org/a"}) is None

    cleaned = web_lookup.sanitize_excerpt("pH < 5.5 <!-- hidden --> <script>evil()</script> и доза > 2 мг")
    assert "hidden" not in cleaned and "evil" not in cleaned
    assert "pH < 5.5" in cleaned and "> 2 мг" in cleaned

    long_footer = "\n".join(f"{i}. https://pubmed.ncbi.nlm.nih.gov/{i}/" for i in range(1, 30))
    composed = web_lookup.compose_answer("Короткий ответ.", long_footer, max_chars=250)
    assert len(composed) <= 250


def test_search_engines_handle_none_and_bad_urls(monkeypatch):
    monkeypatch.setattr(search_engine, "tavily", None)
    monkeypatch.setattr(search_engine, "_run_ddg_sync", lambda q, max_results=3: [])
    assert asyncio.run(search_engine.perform_search(None)) == "Информации не найдено."
    assert asyncio.run(search_engine.perform_search("   ???  ")) == "Информации не найдено."

    async def fake_ws(query, max_results, timeout=45):
        return [
            {"text": "bad js", "url": "javascript:alert(1)"},
            {"text": "bad ssrf", "url": "http://[::ffff:127.0.0.1]/x"},
            {"text": None, "url": "https://ada.org/1"},
            {"text": "Валидный факт", "url": "https://pubmed.ncbi.nlm.nih.gov/123/"},
        ], None

    monkeypatch.setattr(search_engine_safe, "web_search_async", fake_ws)
    out = asyncio.run(search_engine_safe.perform_search("биодентин"))
    assert "Валидный факт" in out
    assert "javascript" not in out and "127.0.0.1" not in out


# ---------------------------------------------------------------------------
# 4. DIGEST_PDF, PROTOCOL_EXTRACTOR, DISTILLER
# ---------------------------------------------------------------------------

def test_digest_pdf_surrogates_xss_and_branding(monkeypatch):
    monkeypatch.setattr(digest_pdf, "_is_endo_environment", lambda: False)
    stom_html = digest_pdf._build_journal_html(
        html_body='<p>Текст\nсо\ud800суррогатом</p><script>alert(1)</script>',
        title="Тест \ud800",
    )
    assert "<script" not in stom_html
    assert "STOMCHAT" in stom_html
    stom_html.encode("utf-8")

    monkeypatch.setattr(digest_pdf, "_is_endo_environment", lambda: True)
    endo_html = digest_pdf._build_journal_html(html_body="<p>Эндодонтия</p>", title="")
    assert "ENDOCHAT" in endo_html


def test_protocol_extractor_list_fields_and_json_recovery(monkeypatch):
    noisy = '\ufeff```json\n{"is_protocol": true, "title": "BOPT", "steps": [{"step": 1, "name": "A", "description": "B"}, {"step": 2, "name": "C", "description": "D"}],}\n```'
    parsed = protocol_extractor._clean_json_str(noisy)
    assert parsed and parsed["title"] == "BOPT"

    saved_calls = []

    async def fake_extract(*args, **kwargs):
        return {
            "is_protocol": True,
            "title": "Протокол",
            "category": "Эндодонтия",
            "indication": ["Пульпит", "Периодонтит"],
            "contraindications": None,
            "steps": [{"step": 1, "name": "Изоляция", "description": "Коффердам"}, {"step": 2, "name": "Ирригация", "description": "NaOCl"}],
            "materials": ["NaOCl 3%", "EDTA 17%"],
            "key_nuances": ["Не выводить за апекс"],
        }

    async def fake_save(**kwargs):
        saved_calls.append(kwargs)
        return 77

    monkeypatch.setattr(protocol_extractor, "extract_protocol_from_text_async", fake_extract)
    monkeypatch.setattr(protocol_extractor.database, "save_clinical_protocol", fake_save)

    pid = asyncio.run(protocol_extractor.extract_and_save_protocol_async("dummy"))
    assert pid == 77
    assert saved_calls[0]["materials"] == "NaOCl 3%, EDTA 17%"
    assert "Пульпит" in saved_calls[0]["indication"]


def test_distiller_does_not_corrupt_true_false_null_inside_strings():
    py_like = "{'facts': [{'c': '1.1.1', 'f': 'The null hypothesis is false and true in vitro.', 's': [10], 'case': false}]}"
    facts, status = distiller.parse_facts(py_like)
    assert status == "ok"
    assert len(facts) == 1
    assert facts[0]["f"] == "The null hypothesis is false and true in vitro."
    assert facts[0]["case"] is False

    empty_facts, empty_status, empty_stats = asyncio.run(distiller.process_batch([]))
    assert empty_facts == [] and empty_status == "ok" and empty_stats["used"] == 0


def test_vision_413_split_frame2_failure_marks_fallback_and_skips_cache(tmp_path, monkeypatch):
    _setup_isolated_vision(tmp_path, monkeypatch)
    frames = [_make_noisy_jpeg_bytes(220, 220, seed=50 + i, quality=60) for i in range(3)]
    fake_paths = []
    for idx, b in enumerate(frames):
        p = tmp_path / f"f2fail_{idx}.jpg"
        p.write_bytes(b)
        fake_paths.append(str(p))

    async def fake_prep(fp, timeout=None):
        idx = int(os.path.basename(fp).split("_")[1].split(".")[0])
        return frames[idx], None

    monkeypatch.setattr(vision, "prepare_image_for_analysis", fake_prep)

    class FakeCompletions:
        async def create(self, model=None, messages=None, max_tokens=None):
            content_arr = messages[0]["content"]
            prompt_txt = next(c["text"] for c in content_arr if c.get("type") == "text")
            img_urls = [c["image_url"]["url"] for c in content_arr if c.get("type") == "image_url"]
            if len(img_urls) > 1:
                raise Exception("Request Entity Too Large (413)")
            if "Кадр 2 из 3" in prompt_txt:
                raise Exception("HTTP 500: sensitive words detected on frame 2")
            return type("R", (), {
                "choices": [type("C", (), {
                    "finish_reason": "stop",
                    "message": type("M", (), {
                        "content": "Прицельная рентгенограмма: очагов деструкции костной ткани у верхушки корня не выявлено, канал обтурирован герметично."
                    })(),
                })()]
            })()

    class FakeAsyncOpenAI:
        def __init__(self, **kwargs):
            self.chat = type("Chat", (), {"completions": FakeCompletions()})()

    monkeypatch.setattr(vision, "AsyncOpenAI", FakeAsyncOpenAI)
    monkeypatch.setattr(vision.config, "GOOGLE_KEYS", ["gk-test-1"], raising=False)
    monkeypatch.setattr(vision.config, "GROQ_KEYS", [], raising=False)

    res = asyncio.run(vision.describe_image(fake_paths, is_passive=False, use_cache=True))
    assert res is not None
    assert getattr(res, "_is_fallback", False) is True
    assert "Неполный разбор альбома: кадры 2 из 3" in str(res)
    assert len(vision.get_vision_cache()) == 0


def test_vision_clean_short_caption_finish_reason_stop_not_dropped(tmp_path, monkeypatch):
    _setup_isolated_vision(tmp_path, monkeypatch)
    monkeypatch.setattr(vision.config, "GROQ_KEYS", [], raising=False)

    class FakeCompletions:
        async def create(self, model=None, messages=None, max_tokens=None):
            return type("R", (), {
                "choices": [type("C", (), {
                    "finish_reason": "stop",
                    "message": type("M", (), {
                        "content": "Прицельная рентгенограмма зуба 36: норма"
                    })(),
                })()]
            })()

    monkeypatch.setattr(
        vision,
        "AsyncOpenAI",
        lambda **kw: type("C", (), {"chat": type("Chat", (), {"completions": FakeCompletions()})()})(),
    )
    res = asyncio.run(
        vision._describe_bytes_cascade([b"jpeg"], ["data:image/jpeg;base64,AA=="], "Опиши", allow_split=False)
    )
    assert res is not None and "зуба 36: норма" in str(res)


def test_vision_sidexis_and_document_and_negated_omitted_doubt():
    assert vision.classify_modality_fallback("Скриншот Sidexis: зуб 36") == "CLINICAL_PHOTO"
    assert vision.classify_modality_fallback("Скриншот Romexis Planmeca: имплант 46") == "CLINICAL_PHOTO"
    assert vision.classify_modality_fallback("NewTom NNT и Galileos 3D, срез челюсти") == "CLINICAL_PHOTO"
    assert vision.classify_modality_fallback("Пациент принес документ со старым снимком") != "NON_DENTAL"

    raw_omitted = (
        "[ПОДРОБНОЕ ОПИСАНИЕ]\n"
        "Признаков кисты, трещины и отломка нет.\n\n"
        "[МЕТАДАННЫЕ]\n"
        '{"modality": "PERIAPICAL_XRAY", "target_tooth": 36}'
    )
    meta = vision.extract_vision_metadata(raw_omitted)
    assert meta.get("has_clinical_doubt") is False
    assert meta.get("recommended_quadrant") is None


def test_visiodent_explicit_false_benign_cbct_document_and_force_document(tmp_path, monkeypatch):
    import visiodent_enhancer
    import tg_safety

    # 1. Explicit VLM False NOT overridden by negation-blind denticle_kws prose scan
    vd = vision.VisionDescription(
        "Дентиклей не выявлено, кисты и отломков нет.",
        metadata={"modality": "PERIAPICAL_XRAY", "has_clinical_doubt": False, "recommended_quadrant": 3, "target_tooth": 46},
    )
    analysis = asyncio.run(
        visiodent_enhancer.analyze_xray_context_and_doubt_async(user_text="", vision_description=vd)
    )
    assert analysis["has_clinical_doubt"] is False
    assert analysis["recommended_quadrant"] == 3

    # 2. Grayscale radiograph with question "стоит ли делать КЛКТ?" is accepted
    gray = np.full((300, 260, 3), 120, dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(gray, mode="RGB").save(buf, format="JPEG", quality=90)
    ok_q, reason_q = visiodent_enhancer.validate_visiodent_candidate(buf.getvalue(), user_text="стоит ли делать КЛКТ?")
    assert ok_q is True, f"False drop on benign question: {reason_q}"
    ok_slice, _ = visiodent_enhancer.validate_visiodent_candidate(buf.getvalue(), user_text="посмотри срез кт")
    assert ok_slice is False

    # 3. "пациент принес документ" is NOT falsely dropped by is_periapical_xray_heuristic
    assert visiodent_enhancer.is_periapical_xray_heuristic(
        "Прицельный снимок 36, пациент принес документ",
        "радиовизиограмма нижнего моляра",
    ) is True
    assert visiodent_enhancer.is_periapical_xray_heuristic(
        "Прицельный снимок 36, стоит ли делать КЛКТ?",
        "радиовизиограмма",
    ) is True

    # 4. force_document=True fallback triggers ONLY on Telegram image decode errors
    collage = tmp_path / "collage.jpg"
    collage.write_bytes(buf.getvalue())
    assert collage.stat().st_size >= 1024

    calls_net = []

    async def fake_send_net(*args, **kwargs):
        calls_net.append(kwargs.get("force_document"))
        return type("O", (), {"ok": False, "error": TimeoutError("network timeout")})()

    monkeypatch.setattr(tg_safety, "send_file", fake_send_net)
    assert asyncio.run(visiodent_enhancer.send_visiodent_collage_safe(object(), 1, str(collage))) is False
    assert calls_net == [False]

    calls_img = []

    async def fake_send_img(*args, **kwargs):
        calls_img.append(kwargs.get("force_document"))
        if not kwargs.get("force_document"):
            return type("O", (), {"ok": False, "error": RuntimeError("IMAGE_PROCESS_FAILED")})()
        return type("O", (), {"ok": True, "error": None})()

    monkeypatch.setattr(tg_safety, "send_file", fake_send_img)
    assert asyncio.run(visiodent_enhancer.send_visiodent_collage_safe(object(), 1, str(collage))) is True
    assert calls_img == [False, True]


def test_visionproc_transient_api_error_does_not_stamp_skip_unreadable(tmp_path, monkeypatch):
    import sqlite3
    import visionproc

    db_file = tmp_path / "archive.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute(
        "CREATE TABLE archive_messages (msg_id INTEGER PRIMARY KEY, text TEXT, media_type TEXT, "
        "vision_processed INTEGER DEFAULT 0, vision_description TEXT, media_remote_url TEXT)"
    )
    conn.execute("INSERT INTO archive_messages (msg_id, text, media_type, vision_processed) VALUES (1, 'кейс', 'photo', 0)")
    conn.commit()
    conn.close()

    img_file = tmp_path / "valid.jpg"
    Image.new("RGB", (64, 64), color=(100, 100, 100)).save(img_file, format="JPEG")

    class FakeMsg:
        media = object()

        async def download_media(self, file=None):
            return str(img_file)

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def start(self):
            return None

        async def get_messages(self, chat_id, ids=None):
            return FakeMsg()

        async def disconnect(self):
            return None

    async def fake_describe(*args, **kwargs):
        gemini_client._record_failure("key_rate_limited", "429 transient")
        return None

    async def fake_sleep(_s):
        return None

    monkeypatch.setattr(visionproc, "ARCHIVE_DB_PATH", str(db_file))
    monkeypatch.setattr(visionproc, "TEMP_DIR", str(tmp_path / "tmp"))
    monkeypatch.setattr(visionproc, "UPLOADED_DIR", str(tmp_path / "up"))
    os.makedirs(visionproc.TEMP_DIR, exist_ok=True)
    os.makedirs(visionproc.UPLOADED_DIR, exist_ok=True)
    monkeypatch.setattr(visionproc, "TelegramClient", FakeClient)
    monkeypatch.setattr(visionproc.vision, "describe_image", fake_describe)
    monkeypatch.setattr(visionproc.asyncio, "sleep", fake_sleep)

    asyncio.run(visionproc.main())

    conn = sqlite3.connect(str(db_file))
    row = conn.execute("SELECT vision_processed, vision_description FROM archive_messages WHERE msg_id = 1").fetchone()
    conn.close()
    assert row == (0, None), f"Transient 429 must not stamp SKIP_UNREADABLE: {row}"
