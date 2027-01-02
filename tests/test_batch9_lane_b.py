"""Isolated unit tests for Batch 9 Lane B fixes in main.py and config.example.py."""
import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


def _reset_pm_state(main_mod, chat_id: int) -> None:
    main_mod._PM_PENDING_QUEUES.pop(chat_id, None)
    main_mod._PM_BURST_WORKERS.pop(chat_id, None)
    main_mod._PM_LAST_ARRIVAL.pop(chat_id, None)
    main_mod._PM_ACTIVE_GENERATION.discard(chat_id)
    main_mod._PM_ACTIVE_BURSTS.pop(chat_id, None)
    main_mod._PM_INFLIGHT_RESTARTS.pop(chat_id, None)
    main_mod._PM_INFLIGHT_MERGED_CHATS.discard(chat_id)


def _make_pm_event(chat_id: int, msg_id: int, text: str, *, photo=None, dt=None):
    msg = SimpleNamespace(
        id=msg_id,
        message=text,
        date=dt or datetime.now(timezone.utc),
        fwd_from=None,
        photo=photo,
        video=None,
        voice=None,
        audio=None,
        video_note=None,
        document=None,
    )
    return SimpleNamespace(chat_id=chat_id, is_private=True, message=msg)


@pytest.mark.asyncio
async def test_pm_inflight_crisis_followup_cancels_stale_and_merges_with_photo(monkeypatch):
    import main

    cid = 9300101
    _reset_pm_state(main, cid)
    monkeypatch.setattr(main, "_STARTUP_READY_EVENT", None, raising=False)
    monkeypatch.setattr(main, "_BOT_RUNTIME_ACTIVE", False, raising=False)
    monkeypatch.setattr(main, "bot_client", MagicMock())
    monkeypatch.setattr(main.assistant, "has_pm_media_no_text", lambda _e: False)
    monkeypatch.setattr(main.assistant, "is_pm_media_anticipating_event", lambda _e: False)

    first_started = asyncio.Event()
    first_cancelled = asyncio.Event()
    second_done = asyncio.Event()
    bundle_calls = []

    async def fake_single(_cli, ev):
        first_started.set()
        try:
            await asyncio.sleep(30.0)
        except asyncio.CancelledError:
            first_cancelled.set()
            raise

    async def fake_bundle(_cli, burst):
        bundle_calls.append(list(burst))
        second_done.set()

    triage_calls = []

    async def fake_triage(orig_q, followups, bot_name="StomChat", has_media=False):
        triage_calls.append((orig_q, followups, has_media))
        return {
            "action": "SUPPLEMENT",
            "merged_query": f"{orig_q}\n{followups[0]['text']}",
            "reason": "Critical BP update",
        }

    spawned = []

    def capture_task(coro, name=None):
        t = asyncio.create_task(coro, name=name)
        spawned.append(t)
        return t

    ev1 = _make_pm_event(cid, 101, "Подскажите дозу анестетика для удаления 36", photo=object())
    ev2 = _make_pm_event(cid, 102, "померил АД 155/95, аллергия на пенициллин")

    with patch.object(main.assistant, "handle_private_message", side_effect=fake_single), \
         patch.object(main.assistant, "handle_private_message_bundle", side_effect=fake_bundle), \
         patch.object(main.inflight_triage, "run_inflight_followup_triage", side_effect=fake_triage), \
         patch.object(main.runtime_guard, "create_task", side_effect=capture_task):
        try:
            await main.handle_private_message(ev1)
            await asyncio.wait_for(first_started.wait(), timeout=3.0)
            assert cid in main._PM_ACTIVE_GENERATION

            await main.handle_private_message(ev2)
            await asyncio.wait_for(first_cancelled.wait(), timeout=3.0)
            await asyncio.wait_for(second_done.wait(), timeout=3.0)
            await asyncio.gather(*spawned, return_exceptions=True)

            assert len(triage_calls) == 1
            assert triage_calls[0][2] is True
            assert len(bundle_calls) == 1
            merged = bundle_calls[0]
            assert [e.message.id for e in merged] == [101, 102]
            assert merged[0].message.photo is not None
            assert cid not in main._PM_ACTIVE_GENERATION
            assert cid not in main._PM_BURST_WORKERS
            assert cid not in main._PM_ACTIVE_BURSTS
            assert cid not in main._PM_INFLIGHT_RESTARTS
            assert cid not in main._PM_INFLIGHT_MERGED_CHATS
        finally:
            _reset_pm_state(main, cid)


@pytest.mark.asyncio
async def test_pm_inflight_cancel_and_timeout_fallback_and_new_topic_queue(monkeypatch):
    import main
    import tg_safety

    monkeypatch.setattr(main, "_STARTUP_READY_EVENT", None, raising=False)
    monkeypatch.setattr(main, "_BOT_RUNTIME_ACTIVE", False, raising=False)
    monkeypatch.setattr(main, "bot_client", MagicMock())
    monkeypatch.setattr(main.assistant, "has_pm_media_no_text", lambda _e: False)
    monkeypatch.setattr(main.assistant, "is_pm_media_anticipating_event", lambda _e: False)

    sent = []

    async def fake_send(_cli, chat_id, text, **kwargs):
        sent.append((chat_id, text, kwargs.get("op")))
        return tg_safety.TgOutcome(ok=True, value=SimpleNamespace(id=10 + len(sent)), chat_id=chat_id)

    # 1. Ukrainian bare abort words ("скасувати", "відміна")
    for idx, word in enumerate(("скасувати", "відміна")):
        cid = 9300200 + idx
        _reset_pm_state(main, cid)
        blocker = asyncio.create_task(asyncio.sleep(30.0))
        main._PM_BURST_WORKERS[cid] = blocker
        main._PM_ACTIVE_GENERATION.add(cid)
        main._PM_ACTIVE_BURSTS[cid] = [_make_pm_event(cid, 1, "Питання про пульпіт")]
        ev = _make_pm_event(cid, 2, word)
        with patch.object(main.tg_safety, "send_message", side_effect=fake_send):
            await main.handle_private_message(ev)
        await asyncio.sleep(0)
        assert blocker.cancelled()
        assert cid not in main._PM_ACTIVE_GENERATION
        uk_notices = [t for c, t, op in sent if c == cid and op == "send_message:pm_bare_cancel"]
        assert uk_notices and "Поточний запит зупинено" in uk_notices[0]

    # 2. In-flight triage returning CANCEL stops active generation cleanly in Ukrainian
    cid_cancel = 9300210
    _reset_pm_state(main, cid_cancel)
    blocker = asyncio.create_task(asyncio.sleep(30.0))
    main._PM_BURST_WORKERS[cid_cancel] = blocker
    main._PM_ACTIVE_GENERATION.add(cid_cancel)
    main._PM_ACTIVE_BURSTS[cid_cancel] = [_make_pm_event(cid_cancel, 1, "Яка тактика при періодонтиті?")]
    with patch.object(
        main.inflight_triage,
        "run_inflight_followup_triage",
        AsyncMock(return_value={"action": "CANCEL", "merged_query": "", "reason": "cancel"}),
    ), patch.object(main.tg_safety, "send_message", side_effect=fake_send):
        await main.handle_private_message(_make_pm_event(cid_cancel, 2, "вже не потрібно, дякую"))
    await asyncio.sleep(0)
    assert blocker.cancelled()
    assert cid_cancel not in main._PM_ACTIVE_GENERATION
    cancel_notices = [t for c, t, op in sent if c == cid_cancel and op == "send_message:pm_inflight_cancel"]
    assert cancel_notices and "Поточний запит зупинено" in cancel_notices[0]

    # 3. Triage timeout falls back safely to pending queue without cancelling active worker
    cid_fb = 9300220
    _reset_pm_state(main, cid_fb)
    blocker = asyncio.create_task(asyncio.sleep(30.0))
    main._PM_BURST_WORKERS[cid_fb] = blocker
    main._PM_ACTIVE_GENERATION.add(cid_fb)
    main._PM_ACTIVE_BURSTS[cid_fb] = [_make_pm_event(cid_fb, 1, "Вопрос по 36")]
    try:
        with patch.object(
            main.inflight_triage,
            "run_inflight_followup_triage",
            AsyncMock(side_effect=asyncio.TimeoutError("slow triage")),
        ), patch.object(main.assistant, "check_user_cooldown", return_value=10):
            await main.handle_private_message(_make_pm_event(cid_fb, 2, "Дополнение"))
        assert not blocker.cancelled()
        assert len(main._PM_PENDING_QUEUES[cid_fb]) == 1
    finally:
        blocker.cancel()
        try:
            await blocker
        except asyncio.CancelledError:
            pass
        _reset_pm_state(main, cid_fb)

    # 4. Merged follow-up across >90s gap bypasses offline gap split by calling _process_pm_sub_burst
    cid_gap = 9300230
    _reset_pm_state(main, cid_gap)
    t0 = datetime.now(timezone.utc) - timedelta(seconds=180)
    t1 = datetime.now(timezone.utc)
    sub_burst_calls = []
    bundle_calls = []
    with patch.object(main.assistant, "_process_pm_sub_burst", AsyncMock(side_effect=lambda _c, b: sub_burst_calls.append(b))), \
         patch.object(main.assistant, "handle_private_message_bundle", AsyncMock(side_effect=lambda _c, b: bundle_calls.append(b))):
        main._PM_PENDING_QUEUES[cid_gap] = [
            _make_pm_event(cid_gap, 11, "Первый вопрос", dt=t0),
            _make_pm_event(cid_gap, 12, "померил АД 155/95", dt=t1),
        ]
        main._PM_LAST_ARRIVAL[cid_gap] = 0.0
        main._PM_INFLIGHT_MERGED_CHATS.add(cid_gap)
        worker = asyncio.create_task(main._run_pm_burst_worker(cid_gap))
        main._PM_BURST_WORKERS[cid_gap] = worker
        await asyncio.wait_for(worker, timeout=3.0)
    assert len(sub_burst_calls) == 1
    assert bundle_calls == []


@pytest.mark.asyncio
async def test_pm_timeout_notice_localized_for_ukrainian(monkeypatch):
    import main
    import tg_safety

    cid = 9300301
    _reset_pm_state(main, cid)
    monkeypatch.setattr(main, "_STARTUP_READY_EVENT", None, raising=False)
    monkeypatch.setattr(main, "_BOT_RUNTIME_ACTIVE", False, raising=False)
    monkeypatch.setattr(main, "bot_client", MagicMock())
    monkeypatch.setenv("PM_BURST_ITEM_TIMEOUT_SECONDS", "1")
    monkeypatch.setattr(main.assistant, "has_pm_media_no_text", lambda _e: False)
    monkeypatch.setattr(main.assistant, "is_pm_media_anticipating_event", lambda _e: False)

    sent = []

    async def fake_send(_cli, chat_id, text, **kwargs):
        sent.append((chat_id, text, kwargs.get("op")))
        return tg_safety.TgOutcome(ok=True, value=SimpleNamespace(id=55), chat_id=chat_id)

    async def slow_pm(_cli, _ev):
        await asyncio.sleep(5.0)

    ev = _make_pm_event(cid, 301, "Яка тактика при гострому пульпіті 36 зуба?")
    with patch.object(main.assistant, "handle_private_message", side_effect=slow_pm), \
         patch.object(main.tg_safety, "send_message", side_effect=fake_send), \
         patch.object(main.database, "save_pm_message", AsyncMock()):
        main._PM_PENDING_QUEUES[cid] = [ev]
        main._PM_LAST_ARRIVAL[cid] = 0.0
        worker = asyncio.create_task(main._run_pm_burst_worker(cid))
        main._PM_BURST_WORKERS[cid] = worker
        await asyncio.wait_for(worker, timeout=4.0)

    notices = [t for c, t, op in sent if c == cid and op == "send_message:pm_timeout_notice"]
    assert notices and "Не вдалося вкластися у відведений час" in notices[0]


@pytest.mark.asyncio
async def test_manual_poll_close_splits_long_debrief(monkeypatch):
    import html_safe
    import main
    import poll_engine
    import poll_storage
    import tg_safety

    long_exp = "<p>" + ("Клинический разбор. " * 260) + "</p>"
    poll_data = {
        "poll_id": 777,
        "chat_id": -100123456,
        "poll_msg_id": 500,
        "case_msg_id": 499,
        "resolution_msg_id": None,
        "explanation_deep": long_exp,
        "discussion_seed_question": "Что скажете?",
        "options": ["Вариант A", "Вариант B"],
        "correct_option_id": 0,
        "question": "Клиническая задача",
        "topic": "Эндодонтия",
        "poll_type": "quiz",
    }
    sent_chunks = []

    async def fake_send(_cli, chat_id, text, **kwargs):
        sent_chunks.append((chat_id, text, kwargs.get("reply_to"), kwargs.get("op")))
        return tg_safety.TgOutcome(ok=True, value=SimpleNamespace(id=900 + len(sent_chunks)), chat_id=chat_id)

    saved_res = []
    ev = SimpleNamespace(
        poll_id=777,
        poll=SimpleNamespace(id=777, closed=True),
        results=SimpleNamespace(total_voters=0, results=[]),
    )

    with patch.object(poll_storage, "get_poll", AsyncMock(return_value=poll_data)), \
         patch.object(poll_storage, "close_poll", AsyncMock(return_value=True)), \
         patch.object(poll_storage, "get_poll_summary_stats", AsyncMock(return_value={})), \
         patch.object(poll_storage, "save_poll_resolution", AsyncMock(side_effect=lambda pid, mid: saved_res.append((pid, mid)))), \
         patch.object(poll_engine, "generate_evening_poll_debrief", return_value=long_exp), \
         patch.object(main.tg_safety, "send_message", side_effect=fake_send):
        await main.handle_poll_update(ev)

    assert len(sent_chunks) >= 2
    assert sent_chunks[0][2] == 500
    assert all(ch[2] is None for ch in sent_chunks[1:])
    assert all(html_safe.tg_utf16_len(ch[1]) <= 4000 for ch in sent_chunks)
    assert saved_res == [(777, 901)]


@pytest.mark.asyncio
async def test_media_cdn_privacy_gate(tmp_path, monkeypatch):
    from PIL import Image
    import database
    import main
    import media_tools
    import vision

    im = Image.new("RGB", (600, 400), (120, 120, 120))
    exif = im.getexif()
    exif[270] = "SECRET_PATIENT_EXIF_8801"

    cache_dir = tmp_path / "pdf_media_cache"
    monkeypatch.setattr(main, "PDF_MEDIA_CACHE_DIR", str(cache_dir), raising=False)
    monkeypatch.setattr(media_tools, "PDF_MEDIA_CACHE_DIR", str(cache_dir), raising=False)
    monkeypatch.setattr(main, "_LAST_PDF_CACHE_PRUNE_TS", 0.0, raising=False)
    monkeypatch.setattr(main.config, "SOURCE_CHAT_ID", -100555, raising=False)
    monkeypatch.setattr(main, "MIRROR_CHAT_ID", None, raising=False)
    monkeypatch.setattr(main.config, "ENABLE_PASSIVE_MEDIA", False, raising=False)
    monkeypatch.setattr(main, "_BOT_RUNTIME_ACTIVE", False, raising=False)

    class FakeMsg:
        def __init__(self, msg_id):
            self.id = msg_id
            self.chat_id = -100555
            self.message = "снимок 36"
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
            return None

    async def run_case(*, msg_id: int, cdn_enabled: bool, pii_present: bool, spam_action: str = "allow"):
        case_img = tmp_path / f"xray_{msg_id}.jpg"
        im.save(str(case_img), format="JPEG", quality=90, exif=exif.tobytes())

        class _CaseMsg(FakeMsg):
            async def download_media(self, file=None):
                return str(case_img)

        upload_mock = AsyncMock(return_value="https://example.invalid/xray.jpg")
        save_url_mock = AsyncMock()
        desc = vision.VisionDescription(
            "Прицельный снимок зуба 36",
            metadata={"modality": "PERIAPICAL_XRAY", "pii_present": pii_present},
        )
        monkeypatch.setattr(main.config, "CLINICAL_IMAGE_PUBLIC_CDN", cdn_enabled, raising=False)
        with patch.object(main.vision, "describe_image", AsyncMock(return_value=desc)), \
             patch.object(main, "upload_clinical_image_async", upload_mock), \
             patch.object(database, "update_media_description", AsyncMock()), \
             patch.object(database, "update_media_remote_url", save_url_mock), \
             patch.object(main.anti_spam, "check_media_ocr_spam", AsyncMock(return_value=SimpleNamespace(action=spam_action, blocked=False))), \
             patch.object(main.assistant, "REPLIED_MSG_IDS", {}), \
             patch.object(main.runtime_guard, "create_task", side_effect=lambda c, name=None: asyncio.create_task(c)):
            await main.process_media_message([_CaseMsg(msg_id)], msg_id, "снимок 36", media_type_hint="photo", trigger_assistant=False)
        saved_url = save_url_mock.await_args.args[1] if save_url_mock.await_count else None
        return upload_mock.await_count, save_url_mock.await_count, saved_url

    # Default off -> never uploaded to CDN, EXIF-stripped offline copy persisted in pdf_media_cache
    up0, sv0, path0 = await run_case(msg_id=8801, cdn_enabled=False, pii_present=False)
    assert (up0, sv0) == (0, 1)
    assert path0 == str(cache_dir / "8801.jpg")
    assert Path(path0).is_file()
    assert b"SECRET_PATIENT_EXIF_8801" not in Path(path0).read_bytes()

    # Enabled, but PII detected -> blocked from CDN, kept strictly offline in pdf_media_cache
    up1, sv1, path1 = await run_case(msg_id=8802, cdn_enabled=True, pii_present=True)
    assert (up1, sv1) == (0, 1)
    assert path1 == str(cache_dir / "8802.jpg")
    assert Path(path1).is_file()
    assert b"SECRET_PATIENT_EXIF_8801" not in Path(path1).read_bytes()

    # Enabled and clean -> uploaded and CDN URL persisted
    up2, sv2, url2 = await run_case(msg_id=8803, cdn_enabled=True, pii_present=False)
    assert (up2, sv2, url2) == (1, 1, "https://example.invalid/xray.jpg")

    # Anti-spam flagged -> neither CDN upload nor local PDF cache copy
    up3, sv3, url3 = await run_case(msg_id=8804, cdn_enabled=False, pii_present=False, spam_action="flag")
    assert (up3, sv3, url3) == (0, 0, None)


@pytest.mark.asyncio
async def test_group_reaction_engine_skips_task_spawn_when_passive_disabled(monkeypatch):
    import main

    monkeypatch.setattr(main, "_BOT_RUNTIME_ACTIVE", False, raising=False)
    monkeypatch.setattr(main, "_STARTUP_READY_EVENT", None, raising=False)
    monkeypatch.setattr(main, "_CLIENT_IS_BOT_DUPLICATE", False, raising=False)
    monkeypatch.setattr(main.config, "SOURCE_CHAT_ID", -100777, raising=False)
    monkeypatch.setattr(main, "MIRROR_CHAT_ID", None, raising=False)
    main._PROCESSED_KEYS_SET.clear()

    spawned_names = []

    def spy_task(coro, name=None):
        spawned_names.append(name)
        return asyncio.create_task(coro, name=name)

    msg = SimpleNamespace(
        id=9501,
        message="Коллеги, как работаете с эндоактиватором?",
        date=datetime.now(timezone.utc),
        reply_to=None,
        voice=None, audio=None, video_note=None, sticker=None, gif=None, web_preview=None,
        photo=None, video=None, document=None,
    )
    ev = SimpleNamespace(
        chat_id=-100777,
        sender_id=321,
        message=msg,
        client=MagicMock(),
        photo=None, video=None, is_reply=False,
        get_sender=AsyncMock(return_value=SimpleNamespace(id=321, first_name="Ольга", last_name="", username="olga", bot=False)),
    )
    with patch.object(main.database, "save_message", AsyncMock(return_value=True)), \
         patch.object(main.assistant, "check_and_trigger_assistant", AsyncMock(return_value=False)), \
         patch.object(main.assistant, "check_bot_mention_trigger", AsyncMock(return_value=False)), \
         patch.object(main.assistant, "check_and_trigger_referee", AsyncMock(return_value=False)), \
         patch.object(main.reaction_engine, "is_passive_mode_enabled", return_value=False), \
         patch.object(main.reaction_engine, "process_incoming_event", AsyncMock()), \
         patch.object(main.runtime_guard, "create_task", side_effect=spy_task):
        await main.handle_new_message(ev)
        await asyncio.sleep(0)

    assert not any((n or "").startswith("react_") for n in spawned_names)


def test_deferred_alert_prefixes_cleaned():
    import main

    assert "bm:export_pdf" not in main.DEFERRED_ALERT_PREFIXES
    assert "bm:save:" not in main.DEFERRED_ALERT_PREFIXES
    assert "bm:view:" in main.DEFERRED_ALERT_PREFIXES
    assert "bm:del:" in main.DEFERRED_ALERT_PREFIXES
    assert "bm:cdel:" in main.DEFERRED_ALERT_PREFIXES
