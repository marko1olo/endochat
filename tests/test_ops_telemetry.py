"""Isolated unit tests for Batch 12A runtime metrics, /ops command, and utcnow cleanup."""
import ast
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import runtime_guard  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_metrics():
    runtime_guard.reset_metrics_for_tests()
    yield
    runtime_guard.reset_metrics_for_tests()


def _make_pm_event(chat_id: int, msg_id: int, text: str, *, photo=None):
    msg = SimpleNamespace(
        id=msg_id,
        message=text,
        date=datetime.now(timezone.utc),
        fwd_from=None,
        photo=photo,
        video=None,
        voice=None,
        audio=None,
        video_note=None,
        document=None,
    )
    return SimpleNamespace(chat_id=chat_id, is_private=True, message=msg)


def test_record_metric_counts_ring_cap_and_defensive_copy():
    runtime_guard.record_metric("   ", "ignored")
    runtime_guard.record_metric("validator_reject:dose", "d" * 200)
    for i in range(11):
        runtime_guard.record_metric(f"ev_{i}", f"det_{i}")

    snap = runtime_guard.get_metrics_snapshot()
    assert len(snap["day_msk"]) == 10
    assert snap["counts"]["validator_reject:dose"] == 1
    assert "" not in snap["counts"]
    assert len(snap["recent"]) == 8
    assert [item["name"] for item in snap["recent"]] == [f"ev_{i}" for i in range(3, 11)]

    # Mutating returned snapshot must not leak back into store.
    snap["counts"]["injected"] = 99
    snap["recent"][0]["name"] = "tampered"
    snap2 = runtime_guard.get_metrics_snapshot()
    assert "injected" not in snap2["counts"]
    assert snap2["recent"][0]["name"] == "ev_3"


def test_metrics_msk_day_rollover(monkeypatch):
    current_utc = [datetime(2027, 1, 2, 20, 59, 59, tzinfo=timezone.utc)]

    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            dt = current_utc[0]
            return dt.astimezone(tz) if tz is not None else dt

    monkeypatch.setattr(runtime_guard, "datetime", _FakeDatetime)
    runtime_guard.reset_metrics_for_tests()
    runtime_guard.record_metric("ar_timeout", "deepseek-v4.1-flash")

    before = runtime_guard.get_metrics_snapshot()
    assert before["day_msk"] == "2027-01-02"
    assert before["counts"] == {"ar_timeout": 1}

    # 21:00:01 UTC == 00:00:01 MSK next day -> bucket rolls over cleanly.
    current_utc[0] = datetime(2027, 1, 2, 21, 0, 1, tzinfo=timezone.utc)
    after = runtime_guard.get_metrics_snapshot()
    assert after["day_msk"] == "2027-01-03"
    assert after["counts"] == {}
    assert after["recent"] == []

    runtime_guard.record_metric("groq_tail_hit", "openai/gpt-oss-120b")
    assert runtime_guard.get_metrics_snapshot()["counts"] == {"groq_tail_hit": 1}


def test_write_heartbeat_embeds_metrics_and_endochat_console_log(tmp_path, monkeypatch):
    hb_path = tmp_path / "heartbeat.json"
    log_path = tmp_path / "test_console.log"
    monkeypatch.setattr(runtime_guard, "HEARTBEAT_PATH", str(hb_path))
    monkeypatch.setattr(runtime_guard, "LOG_PATH", str(log_path))
    monkeypatch.setattr(runtime_guard, "_arm_c_watchdog", lambda: None)

    runtime_guard.record_metric("cdn_skipped_pii", "pii_present")
    runtime_guard.write_heartbeat("unit_test")

    payload = json.loads(hb_path.read_text(encoding="utf-8"))
    assert payload["reason"] == "unit_test"
    assert payload["metrics"]["counts"] == {"cdn_skipped_pii": 1}
    assert payload["metrics"]["recent"][-1]["name"] == "cdn_skipped_pii"

    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    monkeypatch.delenv("STOMCHAT_CONSOLE_LOG", raising=False)
    monkeypatch.setenv("ENDOCHAT_CONSOLE_LOG", "1")
    try:
        runtime_guard.configure_logging()
        has_console = any(isinstance(h, runtime_guard._NonBlockingConsoleHandler) for h in root.handlers)
        assert has_console is True
    finally:
        for h in list(root.handlers):
            root.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass
        for h in saved_handlers:
            root.addHandler(h)
        root.setLevel(saved_level)


def test_gemini_client_metric_hooks(monkeypatch):
    import gemini_client

    monkeypatch.setattr(gemini_client, "_clear_expiry_entry", lambda *_a, **_k: False)
    monkeypatch.setattr(gemini_client, "_clear_failure_history", lambda *_a, **_k: None)
    monkeypatch.setattr(gemini_client, "_update_expiry_map", lambda *_a, **_k: {})
    monkeypatch.setattr(gemini_client, "_record_failure", lambda *_a, **_k: None)
    monkeypatch.setattr(gemini_client, "ban_model", lambda *_a, **_k: None)
    monkeypatch.setattr(gemini_client, "set_key_cooldown", lambda *_a, **_k: None)
    monkeypatch.setattr(gemini_client, "set_model_key_cooldown", lambda *_a, **_k: None)

    gemini_client.note_success("groq", "gsk_fake_secret_123", model_name="openai/gpt-oss-120b")
    gemini_client.note_success("groq", "gsk_fake_secret_123", model_name="meta-llama/llama-4-scout-17b-16e-instruct")
    gemini_client.note_success("groq", "gsk_fake_secret_123", model_name="whisper-large-v3-turbo")
    gemini_client.note_success("groq", "gsk_fake_secret_123", model_name=None)
    gemini_client.note_success("gemini", "AIza_fake_secret_123", model_name="gemini-3.5-flash-lite")

    gemini_client.note_key_failure("agentrouter", "sk-fake-secret-999", "ReadTimeout: timed out", model_name="deepseek-v4.1-flash")
    gemini_client.note_key_failure("gemini", "AIza_fake_secret_123", "ReadTimeout: timed out", model_name="gemini-3.5-flash-lite")

    counts = runtime_guard.get_metrics_snapshot()["counts"]
    assert counts.get("groq_tail_hit") == 1
    assert counts.get("ar_timeout") == 1


@pytest.mark.asyncio
async def test_admin_ops_command_auth_and_no_secret_leak(monkeypatch):
    import gemini_client
    import main
    import tg_safety

    monkeypatch.setattr(main, "_STARTUP_READY_EVENT", None, raising=False)
    monkeypatch.setattr(main, "_BOT_RUNTIME_ACTIVE", False, raising=False)
    monkeypatch.setattr(main, "bot_client", MagicMock())
    monkeypatch.setattr(main, "get_admin_user_ids", lambda: {900001})

    runtime_guard.record_metric("groq_tail_hit", "openai/gpt-oss-120b")
    runtime_guard.record_metric("ar_timeout", "deepseek-v4.1-flash")
    runtime_guard.record_metric("validator_unavailable", "")
    runtime_guard.record_metric("validator_reject:style", "")
    runtime_guard.record_metric("validator_reject:dose", "")
    runtime_guard.record_metric("verify_query_hits", "")
    runtime_guard.record_metric("cdn_skipped_pii", "pii_present")
    runtime_guard.record_metric("cdn_fail_to_pdf_cache", "upload_none")
    runtime_guard.record_metric("inflight_merge", "SUPPLEMENT")
    runtime_guard.record_metric("inflight_cancel", "CANCEL")

    secret_fp = "DEADBEEF_SECRET_FP_001"
    secret_key = "sk-SUPER_SECRET_KEY_VALUE"
    sent = []

    async def fake_send(_cli, chat_id, text, **kwargs):
        sent.append((chat_id, text, kwargs))
        return SimpleNamespace(ok=True)

    with patch.object(tg_safety, "send_message", side_effect=fake_send), \
         patch.object(gemini_client, "get_banned_models", return_value={"secret-model-x": 9999999999.0}), \
         patch.object(gemini_client, "get_key_cooldowns", return_value={secret_fp: 9999999999.0, secret_key: 9999999999.0}):
        await main.handle_private_message(_make_pm_event(123456, 1, "/ops"))
        await main.handle_private_message(_make_pm_event(900001, 2, "/ops@docendo_bot"))

    assert len(sent) == 2
    assert sent[0][0] == 123456
    assert "только администраторам" in sent[0][1]

    admin_cid, body, kwargs = sent[1]
    assert admin_cid == 900001
    assert kwargs.get("parse_mode") == "html"
    assert len(body.splitlines()) < 12
    assert "PID:" in body and "Uptime:" in body and "Tasks:" in body
    assert "groq_tail=<code>1</code>" in body
    assert "ar_timeout=<code>1</code>" in body
    assert "unavail=<code>1</code>" in body
    assert "reject=<code>2</code>" in body
    assert "verify=<code>1</code>" in body
    assert "pii_skip=<code>1</code>" in body
    assert "pdf_fb=<code>1</code>" in body
    assert "merge=<code>1</code>" in body
    assert "cancel=<code>1</code>" in body
    assert "bans=<code>1</code>" in body
    assert "cooldowns=<code>2</code>" in body
    assert secret_fp not in body
    assert secret_key not in body
    assert "secret-model-x" not in body


@pytest.mark.asyncio
async def test_main_cdn_metric_hooks(tmp_path, monkeypatch):
    from PIL import Image
    import database
    import main
    import media_tools
    import vision

    cache_dir = tmp_path / "pdf_cache"
    img_path = tmp_path / "case.jpg"
    Image.new("RGB", (400, 300), (100, 100, 100)).save(str(img_path), format="JPEG")

    monkeypatch.setattr(main, "PDF_MEDIA_CACHE_DIR", str(cache_dir), raising=False)
    monkeypatch.setattr(media_tools, "PDF_MEDIA_CACHE_DIR", str(cache_dir), raising=False)
    monkeypatch.setattr(main, "_LAST_PDF_CACHE_PRUNE_TS", 0.0, raising=False)
    monkeypatch.setattr(main.config, "SOURCE_CHAT_ID", -100777, raising=False)
    monkeypatch.setattr(main.config, "CLINICAL_IMAGE_PUBLIC_CDN", True, raising=False)
    monkeypatch.setattr(main.config, "ENABLE_PASSIVE_MEDIA", False, raising=False)
    monkeypatch.setattr(main, "MIRROR_CHAT_ID", None, raising=False)
    monkeypatch.setattr(main, "_BOT_RUNTIME_ACTIVE", False, raising=False)

    class _Msg:
        def __init__(self, msg_id):
            self.id = msg_id
            self.chat_id = -100777
            self.message = "снимок"
            self.photo = object()
            self.video = None
            self.document = None
            self.voice = None
            self.video_note = None
            self.mentioned = False
            self.reply_to_msg_id = None
            self.reply_to = None
            self.date = datetime.now(timezone.utc)

        async def download_media(self, file=None):
            return str(img_path)

    with patch.object(database, "update_media_description", AsyncMock()), \
         patch.object(database, "update_media_remote_url", AsyncMock()), \
         patch.object(main.anti_spam, "check_media_ocr_spam", AsyncMock(return_value=SimpleNamespace(action="allow", blocked=False))):
        # PII skips CDN upload
        desc_pii = vision.VisionDescription("doc", metadata={"pii_present": True})
        with patch.object(main.vision, "describe_image", AsyncMock(return_value=desc_pii)), \
             patch.object(main, "upload_clinical_image_async", AsyncMock(return_value="https://cdn.invalid/x.jpg")):
            await main.process_media_message([_Msg(1)], 1, "снимок", media_type_hint="photo", trigger_assistant=False)

        # CDN failure falls back to pdf_media_cache
        desc_ok = vision.VisionDescription("xray", metadata={"pii_present": False})
        with patch.object(main.vision, "describe_image", AsyncMock(return_value=desc_ok)), \
             patch.object(main, "upload_clinical_image_async", AsyncMock(return_value=None)):
            await main.process_media_message([_Msg(2)], 2, "снимок", media_type_hint="photo", trigger_assistant=False)

    counts = runtime_guard.get_metrics_snapshot()["counts"]
    assert counts.get("cdn_skipped_pii") == 1
    assert counts.get("cdn_fail_to_pdf_cache") == 1


def test_no_datetime_utcnow_in_main_and_group_pm_linker():
    for rel in ("main.py", "group_pm_linker.py"):
        tree = ast.parse((_REPO_ROOT / rel).read_text(encoding="utf-8"), filename=rel)
        utcnow_hits = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute) and node.attr == "utcnow"
        ]
        assert utcnow_hits == [], f"{rel} still uses utcnow at lines {utcnow_hits}"
