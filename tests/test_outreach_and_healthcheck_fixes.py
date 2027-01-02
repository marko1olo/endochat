"""Real-SUT regression tests for main, summarizer, digest_pdf, proactive_outreach, and group_pm_linker fixes."""

import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)


def _patch_isolated_db(tmp_path: Path, monkeypatch, filename: str = "test_worker3.db") -> Path:
    import assistant
    import config
    import database

    db_path = tmp_path / filename
    state_path = tmp_path / "assistant_state.json"
    monkeypatch.setattr(config, "DB_PATH", str(db_path), raising=False)
    monkeypatch.setattr(database, "DB_PATH", str(db_path), raising=False)
    monkeypatch.setattr(assistant, "STATE_PATH", str(state_path), raising=False)
    monkeypatch.setattr(assistant, "STATE_TMP_PATH", str(state_path) + ".tmp", raising=False)
    monkeypatch.setattr(assistant, "STATE_BAK_PATH", str(state_path) + ".bak", raising=False)
    return db_path


def test_detect_is_endo_bot_ignores_stray_file_and_handles_docendo(monkeypatch):
    import config
    import digest_pdf
    import main
    import summarizer

    monkeypatch.delenv("DB_PATH", raising=False)
    monkeypatch.delenv("BOT_DISPLAY_NAME", raising=False)
    monkeypatch.delenv("BOT_USERNAME", raising=False)
    monkeypatch.delenv("ENDOCHAT_BOT_ID", raising=False)
    monkeypatch.delenv("STOMCHAT_BOT_ID", raising=False)
    monkeypatch.delenv("STOMCHAT_BOT_USERNAME", raising=False)
    monkeypatch.delenv("ENDOCHAT_BOT_USERNAME", raising=False)

    monkeypatch.setattr(config, "DB_PATH", "stomat_bot.db", raising=False)
    monkeypatch.setattr(config, "BOT_DISPLAY_NAME", "", raising=False)
    monkeypatch.setattr(config, "BOT_USERNAME", "", raising=False)
    monkeypatch.setattr(config, "ENDOCHAT_BOT_ID", 0, raising=False)
    monkeypatch.setattr(config, "STOMCHAT_BOT_ID", 0, raising=False)
    monkeypatch.setattr(config, "STOMCHAT_BOT_USERNAME", "", raising=False)
    monkeypatch.setattr(config, "ENDOCHAT_BOT_USERNAME", "", raising=False)

    # Even if a stray endo_bot.db exists on disk, os.path.exists is never consulted
    orig_exists = main.os.path.exists

    def _fake_exists(p):
        if str(p).endswith("endo_bot.db"):
            return True
        return orig_exists(p)

    monkeypatch.setattr(main.os.path, "exists", _fake_exists)
    assert main._detect_is_endo_bot() is False

    # docendo_bot contains substring "endo" but must still resolve as StomChat
    monkeypatch.setattr(config, "DB_PATH", "", raising=False)
    monkeypatch.setattr(config, "BOT_USERNAME", "docendo_bot", raising=False)
    assert main._detect_is_endo_bot() is False
    assert summarizer._is_endo_repo() is False
    assert digest_pdf._is_endo_environment() is False

    # Explicit EndoChat DB or lone ENDOCHAT_BOT_ID resolves as EndoChat
    monkeypatch.setattr(config, "BOT_USERNAME", "", raising=False)
    monkeypatch.setattr(config, "DB_PATH", "endo_bot.db", raising=False)
    assert main._detect_is_endo_bot() is True

    monkeypatch.setattr(config, "DB_PATH", "", raising=False)
    monkeypatch.setenv("ENDOCHAT_BOT_ID", "8775535374")
    assert main._detect_is_endo_bot() is True

    monkeypatch.delenv("ENDOCHAT_BOT_ID", raising=False)
    monkeypatch.setenv("STOMCHAT_BOT_ID", "9143871669")
    assert main._detect_is_endo_bot() is False


def test_legacy_fallback_handles_are_docendo_bot(monkeypatch):
    import assistant
    import config
    import digest_pdf
    import main
    import summarizer

    monkeypatch.setattr(assistant, "BOT_USERNAME", None, raising=False)
    monkeypatch.delenv("BOT_USERNAME", raising=False)
    monkeypatch.delenv("DB_PATH", raising=False)
    monkeypatch.delenv("BOT_DISPLAY_NAME", raising=False)
    monkeypatch.delenv("STOMCHAT_BOT_USERNAME", raising=False)
    monkeypatch.delenv("ENDOCHAT_BOT_USERNAME", raising=False)
    monkeypatch.setattr(config, "DB_PATH", "stomat_bot.db", raising=False)
    monkeypatch.setattr(config, "BOT_USERNAME", "", raising=False)
    monkeypatch.setattr(config, "BOT_DISPLAY_NAME", "", raising=False)
    monkeypatch.setattr(config, "STOMCHAT_BOT_USERNAME", "", raising=False)
    monkeypatch.setattr(config, "ENDOCHAT_BOT_USERNAME", "endohelp_bot", raising=False)

    assert summarizer._get_bot_username() == "docendo_bot"
    assert digest_pdf._get_bot_username() == "docendo_bot"

    monkeypatch.setattr(config, "DB_PATH", "endo_bot.db", raising=False)
    monkeypatch.setattr(config, "ENDOCHAT_BOT_USERNAME", "", raising=False)
    monkeypatch.setattr(config, "STOMCHAT_BOT_USERNAME", "docendo_bot", raising=False)
    assert summarizer._get_bot_username() == "endohelp_bot"
    assert digest_pdf._get_bot_username() == "endohelp_bot"

    # main.FALLBACK_BOT_USERNAME matches the current repo identity
    assert main.FALLBACK_BOT_USERNAME == ("endohelp_bot" if main._IS_ENDO_BOT else "docendo_bot")


@pytest.mark.asyncio
async def test_group_activity_does_not_reset_unanswered_group_pings(tmp_path, monkeypatch):
    import config
    import database
    import main

    _patch_isolated_db(tmp_path, monkeypatch, "group_ping_keep.db")
    await database.init_db()
    monkeypatch.setattr(config, "SOURCE_CHAT_ID", -100999888777, raising=False)
    monkeypatch.setattr(main, "_STARTUP_READY_EVENT", None, raising=False)
    monkeypatch.setattr(main, "_BOT_RUNTIME_ACTIVE", False, raising=False)

    commit_calls = []
    spawned = []

    def _capture_task(coro, name=None):
        t = asyncio.create_task(coro)
        spawned.append(t)
        return t

    async def _fake_get_sender():
        return SimpleNamespace(id=50505, first_name="Олег", last_name="", username="dr_oleg", bot=False)

    msg = SimpleNamespace(
        id=9001,
        chat_id=-100999888777,
        sender_id=50505,
        message="Коллеги, обсуждали обтурацию сегодня",
        date=datetime.now(timezone.utc),
        reply_to=None,
        reply_to_msg_id=None,
        grouped_id=None,
        photo=None,
        video=None,
        document=None,
        voice=None,
        audio=None,
        video_note=None,
        fwd_from=None,
        get_sender=_fake_get_sender,
    )
    event = SimpleNamespace(
        chat_id=-100999888777,
        sender_id=50505,
        message=msg,
        photo=None,
        video=None,
        document=None,
        voice=None,
        audio=None,
        video_note=None,
        client=MagicMock(),
        get_sender=_fake_get_sender,
    )

    with patch.object(main.assistant, "load_state", return_value={"pm_pings": {"50505": {"unanswered_group_pings": 1}}}), \
         patch.object(main.assistant, "commit_pm_ping", side_effect=lambda cid, **kw: commit_calls.append((cid, kw))), \
         patch.object(main.assistant, "check_and_trigger_assistant", AsyncMock(return_value=False)), \
         patch.object(main.assistant, "check_bot_mention_trigger", AsyncMock(return_value=False)), \
         patch.object(main.assistant, "check_and_trigger_referee", AsyncMock(return_value=False)), \
         patch.object(main.runtime_guard, "create_task", side_effect=_capture_task), \
         patch.object(main.reaction_engine, "process_incoming_event", AsyncMock()):
        await main.handle_new_message(event)
        if spawned:
            await asyncio.gather(*spawned, return_exceptions=True)

    assert len(commit_calls) == 1
    cid, kwargs = commit_calls[0]
    assert cid == 50505
    assert "last_group_activity" in kwargs
    assert "unanswered_group_pings" not in kwargs


@pytest.mark.asyncio
async def test_pm_cmd_timeout_burst_timeout_cancel_and_forwarded_event(tmp_path, monkeypatch):
    import database
    import main
    import tg_safety

    _patch_isolated_db(tmp_path, monkeypatch, "pm_handlers.db")
    await database.init_db()
    monkeypatch.setattr(main, "_STARTUP_READY_EVENT", None, raising=False)
    monkeypatch.setattr(main, "_BOT_RUNTIME_ACTIVE", False, raising=False)
    main._PM_PENDING_QUEUES.clear()
    main._PM_BURST_WORKERS.clear()
    main._PM_LAST_ARRIVAL.clear()
    main._PM_ACTIVE_GENERATION.clear()

    sent_calls = []

    async def _fake_tg_send(client, chat_id, text, **kwargs):
        sent_calls.append((chat_id, text, kwargs.get("op")))
        return tg_safety.TgOutcome(ok=True, value=SimpleNamespace(id=7000 + len(sent_calls)), chat_id=chat_id)

    spawned = []

    def _capture_task(coro, name=None):
        t = asyncio.create_task(coro)
        spawned.append(t)
        return t

    # 1. Forwarded event annotation does not mutate original message text
    fwd_msg = SimpleNamespace(
        id=101,
        message="Посмотрите снимок 3.6",
        fwd_from=SimpleNamespace(from_name="Д-р Хаус", date=datetime(2026, 12, 20, 12, 0), from_id=None),
    )
    fwd_ev = SimpleNamespace(chat_id=42001, message=fwd_msg)
    assert main._annotate_forwarded_pm_event(fwd_ev, 42001) is True
    assert fwd_ev._is_forwarded is True
    assert "Д-р Хаус" in fwd_ev._fwd_hint
    assert fwd_msg._is_forwarded is True
    assert fwd_msg.message == "Посмотрите снимок 3.6"

    mock_fwd_ev = SimpleNamespace(chat_id=42001, message=SimpleNamespace(id=102, message="hi", fwd_from=MagicMock()))
    assert main._annotate_forwarded_pm_event(mock_fwd_ev, 42001) is False

    # 2. PM slash-command timeout sends fallback message and persists to pm_messages
    async def _slow_handler(_bot, _ev):
        await asyncio.sleep(5.0)

    cmd_ev = SimpleNamespace(
        chat_id=42002,
        message=SimpleNamespace(id=201, message="/web протокол МТА", date=datetime.now(timezone.utc), fwd_from=None),
    )
    with patch.object(main.assistant, "get_pm_command_timeout", return_value=0.05), \
         patch.object(main.assistant, "handle_private_message", side_effect=_slow_handler), \
         patch.object(main.chairside_tools, "handle_if_chairside_command", AsyncMock(return_value=False)), \
         patch.object(main.tg_safety, "send_message", side_effect=_fake_tg_send), \
         patch.object(main.runtime_guard, "create_task", side_effect=_capture_task):
        await main.handle_private_message(cmd_ev)
        await asyncio.gather(*spawned, return_exceptions=True)

    assert any(cid == 42002 and op == "send_message:pm_cmd_timeout_notice" for cid, _t, op in sent_calls)
    cmd_hist = await database.get_last_pm_messages(42002, limit=5)
    assert any(m["sender_name"] == "Assistant" and "не уложилась" in m["text"] for m in cmd_hist)

    # 3. Bare "стоп" / "отмена" cancels active generation and busy hint mentions /cancel
    for idx, word in enumerate(("стоп", "отмена")):
        cid = 42010 + idx
        blocker = asyncio.create_task(asyncio.sleep(30.0))
        main._PM_BURST_WORKERS[cid] = blocker
        main._PM_ACTIVE_GENERATION.add(cid)
        main._PM_PENDING_QUEUES[cid] = [SimpleNamespace(id=1)]
        cancel_ev = SimpleNamespace(
            chat_id=cid,
            message=SimpleNamespace(id=300 + idx, message=word, date=datetime.now(timezone.utc), fwd_from=None),
        )
        with patch.object(main.tg_safety, "send_message", side_effect=_fake_tg_send):
            await main.handle_private_message(cancel_ev)
        await asyncio.sleep(0)
        assert blocker.cancelled()
        assert cid not in main._PM_ACTIVE_GENERATION
        assert cid not in main._PM_PENDING_QUEUES
        assert any(c == cid and op == "send_message:pm_bare_cancel" for c, _t, op in sent_calls)

    busy_cid = 42020
    busy_worker = asyncio.create_task(asyncio.sleep(30.0))
    main._PM_BURST_WORKERS[busy_cid] = busy_worker
    main._PM_ACTIVE_GENERATION.add(busy_cid)
    spawned.clear()
    busy_ev = SimpleNamespace(
        chat_id=busy_cid,
        message=SimpleNamespace(id=401, message="Еще уточнение по 3.6", date=datetime.now(timezone.utc), fwd_from=None),
    )
    with patch.object(main.assistant, "check_user_cooldown", return_value=0), \
         patch.object(main.tg_safety, "send_message", side_effect=_fake_tg_send), \
         patch.object(main.runtime_guard, "create_task", side_effect=_capture_task):
        await main.handle_private_message(busy_ev)
        await asyncio.sleep(1.1)
        await asyncio.gather(*spawned, return_exceptions=True)
    busy_worker.cancel()
    main._PM_BURST_WORKERS.pop(busy_cid, None)
    main._PM_ACTIVE_GENERATION.discard(busy_cid)
    busy_notices = [t for c, t, op in sent_calls if c == busy_cid and op == "send_message:pm_busy_hint"]
    assert busy_notices and "/cancel" in busy_notices[0]

    # 4. Burst timeout persists timeout notice into pm_messages
    burst_cid = 42030
    spawned.clear()
    monkeypatch.setenv("PM_BURST_ITEM_TIMEOUT_SECONDS", "1")
    burst_ev = SimpleNamespace(
        chat_id=burst_cid,
        message=SimpleNamespace(id=501, message="Длинный клинический случай", date=datetime.now(timezone.utc), fwd_from=None),
    )
    with patch.object(main.assistant, "handle_private_message", side_effect=_slow_handler), \
         patch.object(main.assistant, "has_pm_media_no_text", return_value=False), \
         patch.object(main.assistant, "is_pm_media_anticipating_event", return_value=False), \
         patch.object(main.tg_safety, "send_message", side_effect=_fake_tg_send), \
         patch.object(main.runtime_guard, "create_task", side_effect=_capture_task):
        await main.handle_private_message(burst_ev)
        await asyncio.gather(*spawned, return_exceptions=True)

    assert any(c == burst_cid and op == "send_message:pm_timeout_notice" for c, _t, op in sent_calls)
    burst_hist = await database.get_last_pm_messages(burst_cid, limit=5)
    assert any(m["sender_name"] == "Assistant" and "Не удалось уложиться" in m["text"] for m in burst_hist)


@pytest.mark.asyncio
async def test_health_watchdog_ignores_bot_msgs_and_rechecks_after_3s(monkeypatch):
    import main

    bot_id = 9143871669
    monkeypatch.setattr(main.assistant, "BOT_ID", bot_id, raising=False)
    monkeypatch.setattr(main.config, "SOURCE_CHAT_ID", -1001617420995, raising=False)
    monkeypatch.setattr(main, "_CLIENT_IS_BOT_DUPLICATE", False, raising=False)
    monkeypatch.setattr(main, "HEALTH_FAILURE_LIMIT", 10, raising=False)
    monkeypatch.setattr(main, "TELEGRAM_REQUEST_TIMEOUT_SECONDS", 5, raising=False)

    async def _run_single_hc_iteration(remote_msgs, local_ids):
        fake_client = MagicMock()
        fake_client.is_connected.return_value = True
        fake_client.get_me = AsyncMock(return_value=SimpleNamespace(id=123, bot=False))
        fake_client.get_messages = AsyncMock(return_value=remote_msgs)

        fake_bot = MagicMock()
        fake_bot.is_connected.return_value = True
        fake_bot.get_me = AsyncMock(return_value=SimpleNamespace(id=bot_id, bot=True))

        id_iter = iter(local_ids)
        sleep_calls = []

        async def _fake_sleep(sec):
            sleep_calls.append(sec)
            if sec == main.HEALTH_CHECK_INTERVAL_SECONDS and len(sleep_calls) > 1:
                raise asyncio.CancelledError()

        catchup_mock = AsyncMock()
        sync_hist_mock = AsyncMock()
        sync_recent_mock = AsyncMock()

        with patch.object(main, "client", fake_client), \
             patch.object(main, "bot_client", fake_bot), \
             patch.object(main.asyncio, "sleep", side_effect=_fake_sleep), \
             patch.object(main.database, "get_last_msg_id", AsyncMock(side_effect=lambda: next(id_iter))), \
             patch.object(main, "_trigger_and_wait_telethon_catch_up", catchup_mock), \
             patch.object(main, "sync_history", sync_hist_mock), \
             patch.object(main, "sync_recent_messages", sync_recent_mock), \
             patch.object(main, "_flush_telethon_session_state", AsyncMock()):
            try:
                await main.health_watchdog_task()
            except asyncio.CancelledError:
                pass
        return sleep_calls, catchup_mock.await_count, sync_hist_mock.await_count, sync_recent_mock.await_count

    # Case A: newer message is authored by the bot itself -> ignored
    _sleeps_a, c_a, s_a, r_a = await _run_single_hc_iteration(
        [SimpleNamespace(id=105, sender_id=bot_id), SimpleNamespace(id=100, sender_id=777)],
        [100],
    )
    assert (c_a, s_a, r_a) == (0, 0, 0)

    # Case B: transient race resolved within 3s re-check -> no catch_up
    sleeps_b, c_b, s_b, r_b = await _run_single_hc_iteration(
        [SimpleNamespace(id=105, sender_id=777)],
        [100, 105],
    )
    assert 3 in sleeps_b
    assert (c_b, s_b, r_b) == (0, 0, 0)

    # Case C: real gap remains after 3s re-check -> triggers catch_up & sync
    sleeps_c, c_c, s_c, r_c = await _run_single_hc_iteration(
        [SimpleNamespace(id=105, sender_id=777)],
        [100, 100],
    )
    assert 3 in sleeps_c
    assert (c_c, s_c, r_c) == (1, 1, 1)


@pytest.mark.asyncio
async def test_summarizer_pdf_persists_msg_id_and_telegraph_splits_at_9500(tmp_path, monkeypatch):
    import config
    import database
    import summarizer
    import tg_safety

    _patch_isolated_db(tmp_path, monkeypatch, "pdf_digest.db")
    await database.init_db()
    monkeypatch.setattr(config, "SOURCE_CHAT_ID", -100555666, raising=False)
    monkeypatch.setattr(config, "BOT_ID", 9143871669, raising=False)

    fake_pdf = tmp_path / "digest.pdf"
    fake_pdf.write_bytes(b"%PDF-1.4 sample")

    sent_pdf_msg = SimpleNamespace(id=5555, date=datetime.now(timezone.utc))
    fake_client = MagicMock()
    fake_client.send_file = AsyncMock(return_value=sent_pdf_msg)

    with patch("digest_pdf.generate_digest_pdf", AsyncMock(return_value=str(fake_pdf))), \
         patch.object(tg_safety, "send_file", AsyncMock(return_value=tg_safety.TgOutcome(ok=True, value=sent_pdf_msg, chat_id=-100555666))):
        delivered = await summarizer._deliver_digest_pdf_or_fallback(
            fake_client,
            -100555666,
            None,
            "<p>Клинический дайджест</p>",
            10,
            "24.12.2026",
            "https://telegra.ph/test",
            None,
            SimpleNamespace(id=5554),
            {"parse_mode": "HTML"},
            kind="daily",
            pdf_title="Дайджест",
            pdf_subtitle="Тест",
            pdf_caption="PDF версия дайджеста",
            fallback_emoji="📖",
            fallback_label_prefix="daily_fallback",
        )

    assert delivered is True
    assert await database.get_last_msg_id() == 5555
    saved_bot = await database.get_last_bot_sent_messages(count=5, chat_id=-100555666)
    assert any(mid == 5555 for mid, _cid in saved_bot)

    # Telegraph multipart split lowers threshold from 18000 to 9500
    long_html = "".join(f"<p>Клинический абзац {i}: подробный разбор протокола обтурации и ирригации.</p>" for i in range(180))
    assert 9500 < len(long_html) < 18000

    published_lengths = []

    async def _fake_create_tg(title, html_content, timeout=60):
        published_lengths.append((title, len(html_content)))
        if len(published_lengths) == 1:
            return None, "CONTENT_TOO_BIG"
        return f"https://telegra.ph/part-{len(published_lengths)}", None

    with patch.object(summarizer, "create_telegraph_page_async", side_effect=_fake_create_tg):
        url, err = await summarizer._create_telegraph_page_resilient(
            "Клинический вестник",
            long_html,
            long_html,
            "<hr><p>Футер</p>",
            timeout=10,
        )

    assert err is None
    assert url is not None
    assert len(published_lengths) >= 3  # 1 failed attempt + >=2 multipart pages
    assert all(length < 10500 for _t, length in published_lengths[1:])


@pytest.mark.asyncio
async def test_cross_channel_72h_cooldown_topic_hash_dedup_and_mode_b_prompt(tmp_path, monkeypatch):
    import database
    import group_pm_linker
    import proactive_outreach
    import tg_safety

    now = datetime(2026, 12, 24, 14, 0, 0)

    # 1. Unified 72h cross-channel cooldown in proactive_outreach
    entry_3_5h = {
        "last_activity": (now - timedelta(days=5)).isoformat(),
        "last_group_ping": (now - timedelta(hours=3.5)).isoformat(),
    }
    ok, reason = proactive_outreach.can_send_proactive_outreach(101, entry_3_5h, now=now)
    assert ok is False
    assert "recent_last_group_ping" in reason

    entry_71h = {
        "last_activity": (now - timedelta(days=5)).isoformat(),
        "last_group_ping": (now - timedelta(hours=71)).isoformat(),
    }
    ok_71, _ = proactive_outreach.can_send_proactive_outreach(101, entry_71h, now=now)
    assert ok_71 is False

    entry_73h = {
        "last_activity": (now - timedelta(days=5)).isoformat(),
        "last_group_ping": (now - timedelta(hours=73)).isoformat(),
    }
    ok_73, reason_73 = proactive_outreach.can_send_proactive_outreach(101, entry_73h, now=now)
    assert ok_73 is True
    assert reason_73 == "eligible"

    # 2. Unified 72h cross-channel cooldown in group_pm_linker._select_highlight_peers
    _patch_isolated_db(tmp_path, monkeypatch, "linker_72h.db")
    await database.init_db()
    await database.save_user_memory(201, specialty="Эндодонтист", clinical_summary="Кейс 3.6 BioRoot RCS")
    await database.save_user_memory(202, specialty="Эндодонтист", clinical_summary="Кейс 4.6 BioRoot RCS")
    await database.save_user_memory(203, specialty="Эндодонтист", clinical_summary="Кейс 2.6 BioRoot RCS")

    pings = {
        "201": {"bot_id": 7971556097, "last_ping_time": (now - timedelta(hours=30)).isoformat()},
        "202": {"bot_id": 7971556097, "last_group_ping": (now - timedelta(hours=50)).isoformat()},
        "203": {
            "bot_id": 7971556097,
            "last_ping_time": (now - timedelta(hours=73)).isoformat(),
            "last_group_ping": (now - timedelta(hours=73)).isoformat(),
        },
    }

    with patch.object(group_pm_linker, "_check_recipient_eligible", AsyncMock(return_value=True)), \
         patch.object(group_pm_linker, "_precheck_tg_entity_reachable", AsyncMock(return_value=True)), \
         patch.object(group_pm_linker.database, "get_active_pm_users", AsyncMock(return_value=[])), \
         patch.object(group_pm_linker.database, "get_user_interactive_state", AsyncMock(return_value=None)):
        selected = await group_pm_linker._select_highlight_peers(
            bot_client=MagicMock(),
            pings=pings,
            exclude_ids=set(),
            discussion_tags=["эндодонтия"],
            now_msk=now,
            max_recipients=5,
        )
    assert selected == [203]

    # 3. Topic hash dedup catches paraphrases, respects 21d window, and caps at 10
    h_opti_1 = proactive_outreach._compute_outreach_topic_hashes("Коллеги разбирали OptiBond FL при глубоком кариесе.")
    h_opti_2 = proactive_outreach._compute_outreach_topic_hashes("Повторный разбор OptiBond FL при глубоком кариесе.")
    h_opti_other = proactive_outreach._compute_outreach_topic_hashes("Снова обсуждение фиксации коронок на OptiBond FL на приёме.")
    assert h_opti_1 == h_opti_2
    assert h_opti_1 != h_opti_other

    h_vp_1 = proactive_outreach._compute_outreach_topic_hashes("В чате разбирали vertiprep на премолярах.")
    h_vp_2 = proactive_outreach._compute_outreach_topic_hashes("Коллеги разбирали вертипреп на премолярах.")
    h_vp_other = proactive_outreach._compute_outreach_topic_hashes("По вертипрепу есть свежий нюанс фиксации.")
    assert h_vp_1 == h_vp_2
    assert h_vp_1 != h_vp_other

    h_bone_1 = proactive_outreach._compute_outreach_topic_hashes("Низкоминерализованная кость при имплантации.")
    h_bone_2 = proactive_outreach._compute_outreach_topic_hashes("Низкоминерализованной костью при имплантации.")
    h_bone_other = proactive_outreach._compute_outreach_topic_hashes("Работа с низкоминерализованной костью на верхней челюсти.")
    assert h_bone_1 == h_bone_2
    assert h_bone_1 != h_bone_other

    rec_entry = {"recent_outreach_hashes": proactive_outreach._record_outreach_hashes({}, h_opti_1, now - timedelta(days=10))}
    assert proactive_outreach._is_outreach_topic_duplicate(h_opti_2, rec_entry, now) is True
    assert proactive_outreach._is_outreach_topic_duplicate(h_opti_2, rec_entry, now + timedelta(days=15)) is False

    many_entry = {}
    for i in range(15):
        many_entry["recent_outreach_hashes"] = proactive_outreach._record_outreach_hashes(
            many_entry, [f"hash_{i:02d}"], now + timedelta(minutes=i)
        )
    assert len(many_entry["recent_outreach_hashes"]) == 10
    assert [x["hash"] for x in many_entry["recent_outreach_hashes"]] == [f"hash_{i:02d}" for i in range(5, 15)]

    # 4. Mode B prompt explicitly forbids misattributing foreign group cases and respects doctor corrections
    captured_prompts = []

    async def _capture_llm(prompt, _ctx, timeout=25.0):
        captured_prompts.append(prompt)
        return SimpleNamespace(text="В общем чате разбирали нюансы адгезии с OptiBond FL на премолярах."), None

    prof = proactive_outreach.ClinicianOutreachProfile(
        user_id=899482020,
        specialty_category="эндодонтия",
        specialty_display="эндодонтия",
        materials=["OptiBond FL"],
        has_rich_profile=True,
        has_open_case=False,
        has_concrete_clinical_anchor=True,
        meaningful_pm_messages=["Поправляю: у меня не зуб 3.6, а 4.6, и с OptiBond FL я сейчас не работаю."],
        recipient_name="Мария",
    )
    with patch.object(proactive_outreach, "generate_gemini_text_async", side_effect=_capture_llm):
        res, reason = await proactive_outreach._generate_outreach_with_reason(
            chat_id=899482020,
            profile=prof,
            group_discussions=[{"date": "2026-12-23", "sender": "Д-р Иван", "text": "Кейс с перфорацией 3.6"}],
        )
    assert reason == "ok" and res is not None
    assert len(captured_prompts) == 1
    p = captured_prompts[0]
    assert "Мария" in p
    assert "твой кейс" in p and "ты писал" in p
    assert "ваш кейс" in p and "вы писали" in p
    assert "без официоза" in p
    assert "безличный живой тон на «ты»" not in p
    assert "не зуб 3.6, а 4.6" in p

    # 5. End-to-end check_and_send_personalized_outreach skips repeated topic hash
    state = {
        "pm_pings": {
            "888001": {
                "last_activity": (now - timedelta(days=4)).isoformat(),
                "bot_id": 7971556097,
                "recent_outreach_hashes": proactive_outreach._record_outreach_hashes({}, h_opti_1, now - timedelta(days=5)),
            }
        }
    }
    commits = []
    send_mock = AsyncMock(return_value=tg_safety.TgOutcome(ok=True, value=SimpleNamespace(id=99), chat_id=888001))
    with patch("assistant.load_state", return_value=state), \
         patch("assistant.commit_pm_ping", side_effect=lambda cid, **kw: commits.append((cid, kw))), \
         patch("assistant.get_msk_now", return_value=now), \
         patch("assistant.is_ping_quiet_hours", return_value=False), \
         patch("assistant.is_pm_ping_work_hours", return_value=True), \
         patch("config.ENABLE_PM_PROACTIVE_PINGS", True), \
         patch("config.BOT_ID", 7971556097), \
         patch.object(proactive_outreach, "generate_gemini_text_async", side_effect=_capture_llm), \
         patch("user_memory.get_clinician_memory", AsyncMock(return_value={"specialty": "Терапевт", "clinical_summary": "Работает с OptiBond FL", "facts_json": json.dumps(["OptiBond FL"])})), \
         patch("database.get_user_profile", AsyncMock(return_value={"first_name": "Мария"})), \
         patch("database.get_last_pm_messages", AsyncMock(return_value=[{"sender_name": "User", "text": "Вопрос по OptiBond FL", "date": (now - timedelta(days=4)).strftime("%Y-%m-%d %H:%M:%S")}])), \
         patch("database.get_messages_for_period", AsyncMock(return_value=[])), \
         patch("database.get_user_interactive_state", AsyncMock(return_value=None)), \
         patch.object(tg_safety, "send_message", send_mock):
        fake_outreach_bot = SimpleNamespace(get_input_entity=AsyncMock(return_value=888001))
        sent = await proactive_outreach.check_and_send_personalized_outreach(fake_outreach_bot)

    assert sent == 0
    assert send_mock.await_count == 0
    assert any(cid == "888001" and "last_triage_evaluated" in kw for cid, kw in commits)


def test_summarizer_daily_teaser_rotated_prefixes_and_ctas():
    """Every rotated daily digest header (Endo and Stom) is recognized by _is_bot_digest_message."""
    import re
    import summarizer

    sample_html = "<h2>Кейс 1: Перфорация 4.6</h2><p>Снимок и КЛКТ канала с биокерамикой.</p>"
    for is_endo, headers, expected_brand, forbidden_brand in (
        (True, summarizer._DAILY_DIGEST_HEADERS_ENDO, "EndoHelper чат", "Чат УЧИМСЯ ВМЕСТЕ"),
        (False, summarizer._DAILY_DIGEST_HEADERS_STOM, "Чат УЧИМСЯ ВМЕСТЕ", "EndoHelper чат"),
    ):
        for header in headers:
            emoji_prefix, title = header.split(" ", 1)
            html_msg = f"{emoji_prefix} <b>{title} (02.01.2027)</b>\n\nКороткий анонс."
            plain_msg = re.sub(r"<[^>]+>", "", html_msg)
            assert summarizer._is_bot_digest_message(html_msg) is True, f"HTML missed: {html_msg}"
            assert summarizer._is_bot_digest_message(plain_msg) is True, f"Plain missed: {plain_msg}"
            assert expected_brand in header and forbidden_brand not in header

        seen_headers = set()
        for _ in range(40):
            teaser = summarizer._build_daily_teaser(sample_html, "02.01.2027", "https://telegra.ph/x", is_endo)
            assert summarizer._is_bot_digest_message(teaser) is True, f"Teaser missed: {teaser[:80]}"
            assert summarizer._is_bot_digest_message(re.sub(r"<[^>]+>", "", teaser)) is True
            assert expected_brand in teaser and forbidden_brand not in teaser
            seen_headers.add(teaser.splitlines()[0])
        assert len(seen_headers) >= 2, f"Expected rotated headers, got {seen_headers}"

    imaging_ctas = {summarizer.build_clinical_assistant_cta("telegram", "снимок КЛКТ") for _ in range(40)}
    pharma_ctas = {summarizer.build_clinical_assistant_cta("telegram", "анестезия дозировка") for _ in range(40)}
    general_ctas = {summarizer.build_clinical_assistant_cta("telegram", "общий вопрос") for _ in range(40)}
    assert len(imaging_ctas) >= 2
    assert len(pharma_ctas) >= 2
    assert len(general_ctas) >= 3
