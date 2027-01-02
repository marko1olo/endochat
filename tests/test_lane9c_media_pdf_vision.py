# -*- coding: utf-8 -*-
"""Unit & integration tests for Batch 9 Lane C fixes (media_tools, digest_pdf, vision)."""

import asyncio
import base64
import io
import os
import sys
from types import SimpleNamespace

from PIL import Image, ImageDraw, PngImagePlugin
from PIL.TiffImagePlugin import IFDRational

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import digest_pdf
import gemini_client
import media_tools
import vision


def _make_jpeg_with_exif_and_xmp(path: str, size=(1600, 800), orientation=6) -> bytes:
    """Creates a JPEG containing EXIF Orientation, GPS IFD, Artist/ImageDescription, and XMP."""
    img = Image.new("RGB", size, (180, 90, 60))
    draw = ImageDraw.Draw(img)
    draw.rectangle([50, 50, size[0] - 50, size[1] - 50], outline=(240, 240, 240), width=8)
    exif = img.getexif()
    exif[274] = orientation  # Orientation
    exif[270] = "SECRET_PATIENT_CASE_42"  # ImageDescription
    exif[315] = "Dr. Secret Clinic"  # Artist
    exif[34853] = {
        1: "N",
        2: (IFDRational(55, 1), IFDRational(45, 1), IFDRational(20, 1)),
        3: "E",
        4: (IFDRational(37, 1), IFDRational(37, 1), IFDRational(3, 1)),
    }
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92, exif=exif.tobytes())
    raw = buf.getvalue()
    # Inject an APP1 XMP segment right after SOI (FF D8)
    xmp_body = (
        b"http://ns.adobe.com/xap/1.0/\x00"
        b"<x:xmpmeta><secret>CLINIC_GPS_55_7558_37_6173</secret></x:xmpmeta>"
    )
    app1_xmp = b"\xff\xe1" + (len(xmp_body) + 2).to_bytes(2, "big") + xmp_body
    injected = raw[:2] + app1_xmp + raw[2:]
    with open(path, "wb") as f:
        f.write(injected)
    return injected


def _make_png_with_metadata(path: str, size=(320, 240)) -> bytes:
    img = Image.new("RGB", size, (40, 120, 200))
    pnginfo = PngImagePlugin.PngInfo()
    pnginfo.add_text("Author", "SECRET_DOCTOR_NAME")
    pnginfo.add_text("PatientID", "PATIENT_998877")
    img.save(path, format="PNG", pnginfo=pnginfo)
    with open(path, "rb") as f:
        return f.read()


def _decode_data_uri(uri: str) -> bytes:
    assert uri.startswith("data:image/jpeg;base64,")
    return base64.b64decode(uri.split(",", 1)[1])


# ---------------------------------------------------------------------------
# 1. media_tools.build_safe_pdf_image_data_uri & upload_clinical_image_sync
# ---------------------------------------------------------------------------


def test_build_safe_pdf_image_data_uri_strips_exif_xmp_and_resizes(tmp_path):
    src = tmp_path / "patient_exif.jpg"
    orig_bytes = _make_jpeg_with_exif_and_xmp(str(src), size=(1600, 800), orientation=6)
    assert b"SECRET_PATIENT_CASE_42" in orig_bytes
    assert b"CLINIC_GPS_55_7558_37_6173" in orig_bytes

    uri = media_tools.build_safe_pdf_image_data_uri(str(src), max_dim=720, quality=70)
    assert uri is not None
    decoded = _decode_data_uri(uri)

    assert b"SECRET_PATIENT_CASE_42" not in decoded
    assert b"Dr. Secret Clinic" not in decoded
    assert b"CLINIC_GPS_55_7558_37_6173" not in decoded
    assert b"http://ns.adobe.com/xap/1.0/" not in decoded

    with Image.open(io.BytesIO(decoded)) as out_img:
        assert out_img.format == "JPEG"
        # Orientation 6 rotates 1600x800 -> portrait 800x1600 -> resized to 360x720
        assert out_img.size == (360, 720), f"Unexpected size after exif_transpose+resize: {out_img.size}"
        assert len(out_img.getexif()) == 0
        assert not out_img.info.get("exif")
        assert not out_img.info.get("xmp")

    # Corrupt & missing files fail closed with None
    corrupt = tmp_path / "corrupt.jpg"
    corrupt.write_bytes(b"not-a-valid-jpeg")
    assert media_tools.build_safe_pdf_image_data_uri(str(corrupt)) is None
    assert media_tools.build_safe_pdf_image_data_uri(str(tmp_path / "missing.jpg")) is None


def test_upload_clinical_image_sync_strips_exif_before_post_and_blocks_corrupt(tmp_path, monkeypatch):
    import requests

    jpeg_path = tmp_path / "case_gps.jpg"
    _make_jpeg_with_exif_and_xmp(str(jpeg_path), size=(640, 480), orientation=6)
    png_path = tmp_path / "case_meta.png"
    _make_png_with_metadata(str(png_path))
    corrupt_path = tmp_path / "broken.jpg"
    corrupt_path.write_bytes(b"EXIF_RAW_SECRET_CORRUPT")

    posted = []

    class FakeResp:
        def __init__(self, status_code=200, json_data=None, text="", headers=None):
            self.status_code = status_code
            self._json = json_data or {}
            self.text = text
            self.headers = headers or {"Content-Type": "image/jpeg"}

        def json(self):
            return self._json

        def close(self):
            pass

    def fake_post(url, data=None, files=None, headers=None, timeout=None):
        posted.append((url, data, files))
        if "pixhost.to" in url:
            return FakeResp(
                200,
                json_data={
                    "show_url": "https://pixhost.to/show/123/case.jpg",
                    "th_url": "https://t7.pixhost.to/thumbs/123/case.jpg",
                },
            )
        return FakeResp(200, text="https://files.catbox.moe/abc123.png")

    monkeypatch.setenv("CLINICAL_IMAGE_PUBLIC_CDN", "True")
    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr(media_tools, "_validate_image_url", lambda url, timeout=5: True)

    # 1. JPEG upload to Pixhost: metadata stripped & rotated
    url_jpg = media_tools.upload_clinical_image_sync(str(jpeg_path))
    assert url_jpg == "https://img7.pixhost.to/images/123/case.jpg"
    assert len(posted) == 1
    fname_j, sent_jpeg, mime_j = posted[0][2]["img"]
    assert fname_j.endswith(".jpg") and mime_j == "image/jpeg"
    assert b"SECRET_PATIENT_CASE_42" not in sent_jpeg
    assert b"CLINIC_GPS_55_7558_37_6173" not in sent_jpeg
    with Image.open(io.BytesIO(sent_jpeg)) as parsed_j:
        assert parsed_j.size == (480, 640)
        assert len(parsed_j.getexif()) == 0

    # 2. PNG fallback to Catbox: tEXt chunks stripped
    posted.clear()
    monkeypatch.setenv("CATBOX_USER_HASH", "fakehash123")

    def fake_post_catbox_only(url, data=None, files=None, headers=None, timeout=None):
        posted.append((url, data, files))
        if "pixhost.to" in url:
            return FakeResp(500, text="err")
        return FakeResp(200, text="https://files.catbox.moe/abc123.png")

    monkeypatch.setattr(requests, "post", fake_post_catbox_only)
    url_png = media_tools.upload_clinical_image_sync(str(png_path))
    assert url_png == "https://files.catbox.moe/abc123.png"
    assert len(posted) == 2
    for _, _, fdict in posted:
        key = "img" if "img" in fdict else "fileToUpload"
        _fn, sent_png, sent_mime = fdict[key]
        assert sent_mime == "image/png"
        assert b"SECRET_DOCTOR_NAME" not in sent_png
        assert b"PATIENT_998877" not in sent_png
        with Image.open(io.BytesIO(sent_png)) as parsed_p:
            assert not parsed_p.info.get("Author")
            assert not parsed_p.info.get("PatientID")

    # 3. Corrupt image never POSTs raw bytes
    posted.clear()
    assert media_tools.upload_clinical_image_sync(str(corrupt_path)) is None
    assert posted == []


# ---------------------------------------------------------------------------
# 2. digest_pdf logo discovery, local image embedding, and same-page image wait
# ---------------------------------------------------------------------------


def test_digest_pdf_logo_discovery_docendo_endo_and_banner_svg(tmp_path, monkeypatch):
    # Real repo logo: PNG emblem in StomChat, banner.svg fallback in EndoChat
    monkeypatch.setattr(digest_pdf, "_is_endo_environment", lambda: False)
    stom_uri, stom_alt = digest_pdf._get_logo_data_uri()
    if os.path.exists(os.path.join(_REPO_ROOT, "assets", "docendo_logo.png")) or os.path.exists(os.path.join(_REPO_ROOT, "assets", "docendo_bot_avatar.png")):
        assert stom_uri.startswith("data:image/png;base64,")
        assert stom_alt == "Docendo Discimus"
    else:
        assert stom_uri.startswith("data:image/svg+xml;base64,")

    # EndoChat with dedicated endohelp_logo.png
    endo_assets = tmp_path / "endo_assets"
    endo_assets.mkdir()
    Image.new("RGB", (64, 64), (10, 140, 200)).save(endo_assets / "endohelp_logo.png", format="PNG")
    (endo_assets / "banner.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"></svg>', encoding="utf-8")
    monkeypatch.setattr(digest_pdf, "_is_endo_environment", lambda: True)
    endo_uri, endo_alt = digest_pdf._get_logo_data_uri(assets_dir=str(endo_assets))
    assert endo_uri.startswith("data:image/png;base64,")
    assert endo_alt == "EndoChat"

    # Fallback to banner.svg when no PNG logo exists
    svg_only_assets = tmp_path / "svg_assets"
    svg_only_assets.mkdir()
    banner_src = os.path.join(_REPO_ROOT, "assets", "banner.svg")
    with open(banner_src, "rb") as f:
        (svg_only_assets / "banner.svg").write_bytes(f.read())
    svg_uri, svg_alt = digest_pdf._get_logo_data_uri(assets_dir=str(svg_only_assets))
    assert svg_uri.startswith("data:image/svg+xml;base64,")
    assert svg_alt == "EndoChat"

    # _build_journal_html embeds SVG URI cleanly
    real_get_logo = digest_pdf._get_logo_data_uri
    monkeypatch.setattr(
        digest_pdf,
        "_get_logo_data_uri",
        lambda assets_dir=None: real_get_logo(assets_dir=str(svg_only_assets)),
    )
    html_doc = digest_pdf._build_journal_html("<p>Тест логотипа SVG</p>", title="Endo SVG")
    assert 'src="data:image/svg+xml;base64,' in html_doc
    assert 'alt="EndoChat"' in html_doc


def test_digest_pdf_embeds_allowed_local_images_and_blocks_traversal(tmp_path, monkeypatch):
    local_img = tmp_path / "xray_local.jpg"
    _make_jpeg_with_exif_and_xmp(str(local_img), size=(1200, 900), orientation=6)
    file_url = "file:///" + str(local_img).replace("\\", "/").lstrip("/")

    body = (
        f'<figure><img src="{file_url}" alt="case"><figcaption>Локальный снимок</figcaption></figure>'
        '<figure><img src="../../outside_secret.jpg" alt="bad"><figcaption>Traversal</figcaption></figure>'
        '<figure><img src="https://example.org/clinical.jpg" alt="cdn"><figcaption>CDN</figcaption></figure>'
    )
    monkeypatch.setattr(digest_pdf, "_is_endo_environment", lambda: False)
    doc = digest_pdf._build_journal_html(body, title="Offline Test")

    # Local allowed image converted to EXIF-stripped data URI
    assert file_url not in doc
    assert 'src="data:image/jpeg;base64,' in doc
    assert "SECRET_PATIENT_CASE_42" not in doc
    assert "CLINIC_GPS_55_7558_37_6173" not in doc

    # Path traversal neutralized, remote HTTPS untouched
    assert "../../outside_secret.jpg" not in doc
    assert 'src="" alt="bad"' in doc
    assert 'src="https://example.org/clinical.jpg"' in doc


def test_digest_pdf_single_page_image_wait_no_sleep_and_blocks_file_route(tmp_path, monkeypatch):
    events = {"new_page": 0, "close": 0, "set_content": [], "evaluate": [], "sleep": 0, "routes": {}}

    class FakeRoute:
        def __init__(self, url, resource_type="document"):
            self.request = SimpleNamespace(url=url, resource_type=resource_type)
            self.action = None

        async def continue_(self):
            self.action = "continue"

        async def abort(self):
            self.action = "abort"

    class FakePage:
        def __init__(self):
            self.route_cb = None

        async def route(self, pattern, cb):
            self.route_cb = cb

        async def set_content(self, html_str, wait_until=None, timeout=None):
            events["set_content"].append((wait_until, timeout))

        async def evaluate(self, script):
            events["evaluate"].append(script)

        async def pdf(self, path, **kwargs):
            with open(path, "wb") as f:
                f.write(b"%PDF-1.4\n" + b"0" * 2048)

        async def close(self):
            events["close"] += 1

    fake_page = FakePage()

    class FakeBrowser:
        async def new_page(self):
            events["new_page"] += 1
            return fake_page

        async def close(self):
            pass

    class FakeChromium:
        async def launch(self, **kwargs):
            return FakeBrowser()

    class FakePlaywrightCM:
        async def __aenter__(self):
            return SimpleNamespace(chromium=FakeChromium())

        async def __aexit__(self, exc_type, exc, tb):
            return False

    fake_pw_mod = SimpleNamespace(async_playwright=lambda: FakePlaywrightCM())
    orig_sleep = asyncio.sleep

    async def spy_sleep(delay, *args, **kwargs):
        events["sleep"] += 1
        return await orig_sleep(0)

    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_pw_mod)
    monkeypatch.setattr(digest_pdf.asyncio, "sleep", spy_sleep)

    pdf_path = asyncio.run(
        digest_pdf.generate_digest_pdf(
            "<p>Проверка рендера без открытия второй страницы</p>",
            title="Single Page Test",
            output_dir=str(tmp_path),
        )
    )
    assert pdf_path and os.path.isfile(pdf_path)
    assert events["new_page"] == 1
    assert events["close"] == 0
    assert events["sleep"] == 0
    assert events["set_content"] and events["set_content"][0][0] == "domcontentloaded"
    assert events["evaluate"] and "document.images" in events["evaluate"][0] and "3000" in events["evaluate"][0]

    # Route filter allows data:, blocks file://
    async def check_routes():
        r_data = FakeRoute("data:image/jpeg;base64,AA==", "image")
        await fake_page.route_cb(r_data)
        r_file = FakeRoute("file:///etc/passwd", "image")
        await fake_page.route_cb(r_file)
        events["routes"]["data"] = r_data.action
        events["routes"]["file"] = r_file.action

    asyncio.run(check_routes())
    assert events["routes"]["data"] == "continue"
    assert events["routes"]["file"] == "abort"


def test_digest_pdf_real_playwright_renders_banner_svg_and_local_image(tmp_path, monkeypatch):
    fitz = __import__("fitz")
    svg_assets = tmp_path / "svg_only"
    svg_assets.mkdir()
    with open(os.path.join(_REPO_ROOT, "assets", "banner.svg"), "rb") as f:
        (svg_assets / "banner.svg").write_bytes(f.read())

    real_get_logo = digest_pdf._get_logo_data_uri
    monkeypatch.setattr(digest_pdf, "_is_endo_environment", lambda: True)
    monkeypatch.setattr(
        digest_pdf,
        "_get_logo_data_uri",
        lambda assets_dir=None: real_get_logo(assets_dir=str(svg_assets)),
    )

    local_img = tmp_path / "case_offline.jpg"
    _make_jpeg_with_exif_and_xmp(str(local_img), size=(1000, 600), orientation=6)
    file_url = "file:///" + str(local_img).replace("\\", "/").lstrip("/")

    pdf_path = asyncio.run(
        digest_pdf.generate_digest_pdf(
            html_content=(
                "<p><b>1. 🦷 КЛИНИЧЕСКИЕ КЕЙСЫ</b></p>"
                f'<figure><img src="{file_url}" alt="xray"><figcaption>Оффлайн-рентген</figcaption></figure>'
            ),
            title="EndoChat SVG Offline Test",
            output_dir=str(tmp_path),
            date_str="02.01.2027",
        )
    )
    assert pdf_path and os.path.exists(pdf_path) and os.path.getsize(pdf_path) > 5000
    preview = str(tmp_path / "preview.png")
    assert digest_pdf.render_pdf_first_page_preview(pdf_path, preview)
    doc = fitz.open(pdf_path)
    try:
        assert len(doc) >= 1
        # At least the embedded local JPEG image is present on page 1
        assert len(doc[0].get_images()) >= 1
    finally:
        doc.close()


# ---------------------------------------------------------------------------
# 3. vision.py translation fallback & Llama 4 Scout ordering
# ---------------------------------------------------------------------------


def test_vision_translation_prefers_all_gemini_cascade_before_groq(tmp_path, monkeypatch):
    monkeypatch.setattr(gemini_client, "KEY_COOLDOWN_FILE", str(tmp_path / "kc.json"))
    monkeypatch.setattr(gemini_client, "MODEL_KEY_COOLDOWN_FILE", str(tmp_path / "mkc.json"))
    monkeypatch.setattr(gemini_client, "BANNED_MODELS_FILE", str(tmp_path / "bm.json"))
    monkeypatch.setenv("GOOGLE_API_KEYS", "gk-tr-1")
    monkeypatch.setenv("GROQ_API_KEYS", "qk-tr-1")
    monkeypatch.setattr(
        gemini_client,
        "available_keys",
        lambda prov, keys, model_name=None: (list(keys), [], 0),
    )
    monkeypatch.setattr(gemini_client, "get_banned_models", lambda: {})
    monkeypatch.setattr(
        gemini_client,
        "cascade_for_context",
        lambda ctx: [
            ("gemini-3.5-flash-lite", "gemini"),
            ("gemini-3.1-flash-lite", "gemini"),
            ("gemini-3-flash-preview", "gemini"),
            ("meta-llama/llama-4-scout-17b-16e-instruct", "groq"),
        ],
    )

    calls = []

    class FakeComp:
        async def create(self, **kwargs):
            m = kwargs["model"]
            calls.append(m)
            if m in ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite"):
                raise RuntimeError("503 overloaded")
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content="На прицельной рентгенограмме зуба 36 виден периапикальный очаг."
                        )
                    )
                ]
            )

    monkeypatch.setattr(
        vision,
        "AsyncOpenAI",
        lambda **kw: SimpleNamespace(chat=SimpleNamespace(completions=FakeComp())),
    )

    out = asyncio.run(
        vision._translate_description_to_russian(
            "Periapical lesion at tooth 36.",
            provider="agentrouter",
            model_name="deepseek-v4.1-flash",
        )
    )
    assert out and "36" in out
    assert calls == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3-flash-preview"]
    assert "openai/gpt-oss-120b" not in calls

    # When ALL Gemini models fail, neutral Groq gpt-oss-120b is tried strictly LAST
    calls.clear()

    class AllGeminiFailComp:
        async def create(self, **kwargs):
            m = kwargs["model"]
            calls.append(m)
            if m.startswith("gemini-"):
                raise RuntimeError("429 quota")
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content="На прицельной рентгенограмме зуба 46 определяется дефект."
                        )
                    )
                ]
            )

    monkeypatch.setattr(
        vision,
        "AsyncOpenAI",
        lambda **kw: SimpleNamespace(chat=SimpleNamespace(completions=AllGeminiFailComp())),
    )
    out2 = asyncio.run(
        vision._translate_description_to_russian(
            "Defect at tooth 46.",
            provider="agentrouter",
            model_name="deepseek-v4.1-flash",
        )
    )
    assert out2 and "46" in out2
    assert calls == [
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
        "gemini-3-flash-preview",
        "openai/gpt-oss-120b",
    ]


def test_vision_translation_caps_smart_20rpd_calls_to_one(tmp_path, monkeypatch):
    monkeypatch.setattr(gemini_client, "KEY_COOLDOWN_FILE", str(tmp_path / "kc_cap.json"))
    monkeypatch.setattr(gemini_client, "MODEL_KEY_COOLDOWN_FILE", str(tmp_path / "mkc_cap.json"))
    monkeypatch.setattr(gemini_client, "BANNED_MODELS_FILE", str(tmp_path / "bm_cap.json"))
    monkeypatch.setenv("GOOGLE_API_KEYS", "gk-1,gk-2,gk-3")
    monkeypatch.setenv("GROQ_API_KEYS", "qk-1")
    monkeypatch.setattr(
        gemini_client,
        "available_keys",
        lambda prov, keys, model_name=None: (list(keys), [], 0),
    )
    monkeypatch.setattr(gemini_client, "get_banned_models", lambda: {})
    monkeypatch.setattr(
        gemini_client,
        "cascade_for_context",
        lambda ctx: [
            ("gemini-3.5-flash-lite", "gemini"),
            ("gemini-3.1-flash-lite", "gemini"),
            ("gemini-3-flash-preview", "gemini"),
            ("gemini-helium", "gemini"),
            ("gemini-3.8-flash", "gemini"),
            ("gemini-4-hydrogen", "gemini"),
            ("gemini-3.6-flash", "gemini"),
            ("meta-llama/llama-4-scout-17b-16e-instruct", "groq"),
        ],
    )

    calls = []

    class AllGeminiFailComp:
        async def create(self, **kwargs):
            m = kwargs["model"]
            calls.append(m)
            if m.startswith("gemini-"):
                raise RuntimeError("429 quota")
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content="На рентгенограмме зуба 36 определяется периапикальное просветление."
                        )
                    )
                ]
            )

    monkeypatch.setattr(
        vision,
        "AsyncOpenAI",
        lambda **kw: SimpleNamespace(chat=SimpleNamespace(completions=AllGeminiFailComp())),
    )
    out = asyncio.run(
        vision._translate_description_to_russian(
            "Periapical radiolucency at tooth 36.",
            provider="agentrouter",
            model_name="deepseek-v4.1-flash",
        )
    )
    assert out and "36" in out
    smart_calls = [m for m in calls if m.startswith("gemini-") and "lite" not in m]
    assert len(smart_calls) == 1
    assert calls[-1] == "openai/gpt-oss-120b"


def test_insert_scout_after_gemini_never_jumps_ahead_of_gemini():
    cascade = [
        ("gemini-3.5-flash-lite", "gemini"),
        ("qwen/qwen3.8-27b", "groq"),
        ("gemini-3.1-flash-lite", "gemini"),
        ("deepseek-v4.1-flash", "agentrouter"),
    ]
    vision._insert_scout_after_gemini(cascade, cur_idx=2)
    scout_pos = cascade.index(("meta-llama/llama-4-scout-17b-16e-instruct", "groq"))
    last_gemini_pos = max(i for i, (_, p) in enumerate(cascade) if p == "gemini")
    assert scout_pos > last_gemini_pos


# ---------------------------------------------------------------------------
# 4. Batch 10B: Offline PDF privacy loop, Ukrainian date, normotensive BP
# ---------------------------------------------------------------------------


def test_save_safe_pdf_image_copy_exif_strip_atomic_and_prune(tmp_path):
    import time

    src = tmp_path / "patient_src.jpg"
    _make_jpeg_with_exif_and_xmp(str(src), size=(1600, 800), orientation=6)
    cache_dir = tmp_path / "pdf_media_cache"
    out_file = cache_dir / "4242.jpg"

    saved = media_tools.save_safe_pdf_image_copy(str(src), str(out_file), max_dim=720, quality=70)
    assert saved == str(out_file)
    assert out_file.is_file()
    # Atomic write left no stray .tmp files
    assert list(cache_dir.glob("*.tmp")) == []

    raw_saved = out_file.read_bytes()
    assert b"SECRET_PATIENT_CASE_42" not in raw_saved
    assert b"Dr. Secret Clinic" not in raw_saved
    assert b"CLINIC_GPS_55_7558_37_6173" not in raw_saved
    with Image.open(io.BytesIO(raw_saved)) as im:
        assert im.format == "JPEG"
        assert im.size == (360, 720)
        assert len(im.getexif()) == 0

    # Corrupt & missing sources fail closed
    bad = tmp_path / "bad.jpg"
    bad.write_bytes(b"not-an-image")
    assert media_tools.save_safe_pdf_image_copy(str(bad), str(cache_dir / "bad_out.jpg")) is None
    assert media_tools.save_safe_pdf_image_copy(str(tmp_path / "missing.jpg"), str(cache_dir / "m_out.jpg")) is None

    # Prune removes only files older than max_age_days
    stale = cache_dir / "old_1.jpg"
    stale.write_bytes(b"old")
    old_ts = time.time() - (20 * 86400)
    os.utime(str(stale), (old_ts, old_ts))
    removed = media_tools.prune_pdf_media_cache(str(cache_dir), max_age_days=14)
    assert removed == 1
    assert not stale.exists()
    assert out_file.exists()
    assert media_tools.prune_pdf_media_cache(str(tmp_path / "no_such_dir"), max_age_days=14) == 0


def test_digest_pdf_allows_pdf_media_cache_and_summarizer_privacy_split(tmp_path, monkeypatch):
    import summarizer

    cache_dir = tmp_path / "pdf_media_cache"
    cache_dir.mkdir()
    cached_img = cache_dir / "7701.jpg"
    _make_jpeg_with_exif_and_xmp(str(cached_img), size=(800, 600), orientation=1)
    outside_txt = cache_dir / "note.txt"
    outside_txt.write_text("not image", encoding="utf-8")
    outside_img = tmp_path / "outside.jpg"
    _make_jpeg_with_exif_and_xmp(str(outside_img), size=(400, 400), orientation=1)

    monkeypatch.setattr(media_tools, "PDF_MEDIA_CACHE_DIR", str(cache_dir))

    # 1. digest_pdf allows configured pdf_media_cache root and embeds image as data URI
    roots = digest_pdf._get_allowed_local_image_roots()
    norm_cache = os.path.normcase(os.path.realpath(str(cache_dir)))
    assert norm_cache in roots
    assert os.path.normcase(os.path.realpath(os.path.join(_REPO_ROOT, "pdf_media_cache"))) in roots

    # 2. _is_valid_summary_image_url: strictly https for Telegraph; pdf_media_cache only when allow_local=True
    assert not summarizer._is_valid_summary_image_url(str(cached_img))
    assert not summarizer._is_valid_summary_image_url(str(cached_img), allow_local=False)
    assert summarizer._is_valid_summary_image_url(str(cached_img), allow_local=True)
    assert not summarizer._is_valid_summary_image_url(str(outside_img), allow_local=True)
    assert not summarizer._is_valid_summary_image_url(str(outside_txt), allow_local=True)
    assert not summarizer._is_valid_summary_image_url(str(cache_dir / ".." / "outside.jpg"), allow_local=True)
    assert not summarizer._is_valid_summary_image_url("file:///" + str(cached_img).replace("\\", "/"), allow_local=True)
    assert summarizer._is_valid_summary_image_url("https://img3.pixhost.to/images/1/a.jpg")

    # 3. embed_media_into_summary_html keeps local image for PDF, _strip_non_http_figures drops it for Telegraph
    html_in = (
        "<h3>🦷 КЛИНИЧЕСКИЕ КЕЙСЫ</h3>\n"
        "<p>Кейс 1: 36 зуб [IMG_7701]</p>\n"
        "<p>Кейс 2: 46 зуб [IMG_7702]</p>"
    )
    media_map = {
        7701: str(cached_img),
        7702: "https://img3.pixhost.to/images/1/public.jpg",
    }
    media_caps = {
        7701: "Оффлайн снимок 36",
        7702: "Публичный снимок 46",
    }
    pdf_html = summarizer.embed_media_into_summary_html(
        html_in, media_map, media_caps, max_images=4, allow_local=True
    )
    assert str(cached_img) in pdf_html
    assert "https://img3.pixhost.to/images/1/public.jpg" in pdf_html

    # Embedded into digest_pdf journal HTML as EXIF-stripped base64 data URI
    journal_html = digest_pdf._build_journal_html(pdf_html, title="Offline Loop")
    assert str(cached_img) not in journal_html
    assert 'src="data:image/jpeg;base64,' in journal_html
    assert "SECRET_PATIENT_CASE_42" not in journal_html

    # Telegraph stripping drops local figure and keeps https figure
    tg_html = summarizer._strip_non_http_figures(pdf_html)
    assert str(cached_img) not in tg_html
    assert "https://img3.pixhost.to/images/1/public.jpg" in tg_html

    # Empty trailing gallery header also removed when all gallery figures are local-only
    local_only = summarizer.embed_media_into_summary_html(
        "<p>Кейс без маркера</p>", {7701: str(cached_img)}, {7701: "Оффлайн"}, allow_local=True
    )
    assert "КЛИНИЧЕСКАЯ ГАЛЕРЕЯ" in local_only
    stripped_local_only = summarizer._strip_non_http_figures(local_only)
    assert str(cached_img) not in stripped_local_only
    assert "КЛИНИЧЕСКАЯ ГАЛЕРЕЯ" not in stripped_local_only

    # _create_telegraph_page_resilient defense-in-depth never sends local path to Telegraph
    sent_to_telegraph = []

    async def fake_tgraph(title, content, timeout=60):
        sent_to_telegraph.append(content)
        return "https://telegra.ph/test-page", None

    monkeypatch.setattr(summarizer, "create_telegraph_page_async", fake_tgraph)
    url, err = asyncio.run(
        summarizer._create_telegraph_page_resilient("Title", pdf_html, pdf_html, "<p>Footer</p>")
    )
    assert url == "https://telegra.ph/test-page" and err is None
    assert sent_to_telegraph and str(cached_img) not in sent_to_telegraph[0]
    assert "https://img3.pixhost.to/images/1/public.jpg" in sent_to_telegraph[0]

    # _prepare_telegram_direct_html never leaks local paths as hrefs or raw text
    direct_tg = summarizer._prepare_telegram_direct_html(pdf_html)
    assert str(cached_img) not in direct_tg
    assert "pdf_media_cache" not in direct_tg
    assert "📷 Оффлайн снимок 36" in direct_tg
    assert '<a href="https://img3.pixhost.to/images/1/public.jpg">Публичный снимок 46</a>' in direct_tg


def test_summarizer_get_russian_date_ukrainian_months():
    import summarizer

    assert summarizer.get_russian_date("2027-01-02") == "2 января 2027"
    assert summarizer.get_russian_date("2027-01-02", lang="uk") == "2 січня 2027"
    assert summarizer.get_russian_date("2027-02-14", lang="uk") == "14 лютого 2027"
    assert summarizer.get_russian_date("2027-06-30", lang="uk") == "30 червня 2027"
    assert summarizer.get_russian_date("2027-10-05", lang="uk") == "5 жовтня 2027"
    assert summarizer.get_russian_date("2027-12-31", lang="uk") == "31 грудня 2027"


def test_anesthesia_calc_normotensive_vs_hypertensive_bp():
    import anesthesia_calc

    for norm_text in (
        "артикаин 70 кг давление 120",
        "артикаин 70 кг АД 120/80",
        "артикаїн 70 кг тиск 120/80",
        "ирригация без давления 70 кг",
    ):
        params = anesthesia_calc.parse_clinical_query_params(norm_text)
        assert params["is_cardiac"] is False, f"False positive is_cardiac for: {norm_text}"
        assert params["is_hypertensive_crisis"] is False

    norm_res = anesthesia_calc.calculate_anesthesia_dose("артикаин 70 кг давление 120")
    assert norm_res.is_cardiac is False
    assert norm_res.final_safe_carpules == 7

    for cardiac_text in (
        "артикаин 70 кг давление 150",
        "артикаин 70 кг АД 160/100",
        "артикаин 70 кг гипертония",
        "артикаин 70 кг высокое давление",
    ):
        params = anesthesia_calc.parse_clinical_query_params(cardiac_text)
        assert params["is_cardiac"] is True, f"Missed is_cardiac for: {cardiac_text}"

    crisis = anesthesia_calc.parse_clinical_query_params("артикаин 70 кг давление 180")
    assert crisis["is_cardiac"] is True
    assert crisis["is_hypertensive_crisis"] is True
