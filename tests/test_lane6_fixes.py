"""Targeted unit & regression tests for FIXER LANE 6 (StomChat)."""
import asyncio
import importlib
import inspect
import io
import json
import os
import sqlite3
import sys
import tarfile
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)


def test_blocking_tools_uk_meta_not_corrupted_to_mta():
    import re
    import blocking_tools

    text = "головна мета лікування — збереження вітальності пульпи та МТА при широкому апексі"
    out = text
    for pat, repl in blocking_tools.DENTAL_TERM_REPLACEMENTS:
        out = re.sub(pat, repl, out, flags=re.IGNORECASE)
    assert "головна мета лікування" in out
    assert "головна МТА лікування" not in out
    assert "эм-тэ-а" not in out

    # Explicit MTA variants still normalize properly
    mta_probe = "закрыли перфорацию м.т.а. и эм-тэ-а"
    for pat, repl in blocking_tools.DENTAL_TERM_REPLACEMENTS:
        mta_probe = re.sub(pat, repl, mta_probe, flags=re.IGNORECASE)
    assert mta_probe.count("МТА") == 2


def test_blocking_tools_kinds_include_daemon_memory_pm():
    import blocking_tools

    assert "daemon_memory_pm" in blocking_tools._BACKGROUND_SUBPROCESS_KINDS
    assert "daemon_memory_pm" in blocking_tools.EXHAUSTION_RETRY_KINDS


@pytest.mark.asyncio
async def test_blocking_tools_unified_subprocess_limit_across_lanes(monkeypatch):
    import blocking_tools

    active = 0
    peak = 0

    async def fake_guarded(action, payload, timeout=None):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.05)
        active -= 1
        return {"ok": True}, None

    monkeypatch.setattr(blocking_tools, "_run_json_tool_guarded", fake_guarded)
    monkeypatch.setattr(blocking_tools, "_check_memory_headroom", lambda *a, **kw: True)

    await asyncio.gather(
        blocking_tools._run_json_tool("web-search", {"context": {"kind": "web"}}, timeout=5),
        blocking_tools._run_json_tool("gemini-text", {"context": {"kind": "daemon_memory_pm"}}, timeout=5),
        blocking_tools._run_json_tool("gemini-text", {"context": {"kind": "pm_chat"}}, timeout=5),
        blocking_tools._run_json_tool("gemini-text", {"context": {"kind": "group_ask"}}, timeout=5),
    )
    assert peak <= 2, f"Expected unified concurrency <= 2, got {peak}"


@pytest.mark.asyncio
async def test_blocking_tools_spawn_timeout_logs_failure(monkeypatch):
    import blocking_tools

    logged = []

    def spy_log(action, pid, reason, error):
        logged.append((action, pid, reason, error))

    async def fake_exec(*args, **kwargs):
        raise asyncio.TimeoutError()

    monkeypatch.setattr(blocking_tools, "_log_tool_failure", spy_log)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    res, err = await blocking_tools._run_json_tool_guarded("gemini-text", {"prompt": "x"}, timeout=10)
    assert res is None
    assert "spawn timeout" in (err or "")
    assert len(logged) == 1
    assert logged[0][0] == "gemini-text"
    assert logged[0][2] == "spawn_timeout"


def test_blocking_tools_pm_supplement_none_returns_ok_false(monkeypatch):
    import blocking_tools
    import gemini_client

    monkeypatch.setattr(gemini_client, "generate_pm_supplement", lambda *a, **kw: None)
    monkeypatch.setattr(sys, "argv", ["blocking_tools.py", "pm-supplement"])
    monkeypatch.setattr(
        blocking_tools,
        "_read_stdin_json",
        lambda: {"user_question": "q", "initial_answer": "a", "timeout": 15},
    )

    exited = {}

    def fake_exit(payload, code=0):
        exited["payload"] = payload
        exited["code"] = code
        raise SystemExit(code)

    monkeypatch.setattr(blocking_tools, "_json_exit", fake_exit)
    with pytest.raises(SystemExit):
        blocking_tools._main()

    assert exited["payload"]["ok"] is False
    assert exited["payload"]["text"] == ""


def test_html_safe_clip_guards_clinical_abbreviations():
    import html_safe

    cases = [
        ("ибупрофен макс. 800 мг каждые 8 часов при боли", 22, "ибупрофен макс."),
        ("раствор мин. 3 процента при ирригации", 18, "раствор мин."),
        ("пациент д-р. Иванов направлен на КЛКТ", 18, "пациент д-р."),
        ("дозировка 800 мг. не превышается в сутки", 20, "дозировка 800 мг."),
        ("назначен р-р. NaOCl 3% на 20 минут", 18, "назначен р-р."),
        ("см. рис. 2 на странице 4 протокола", 15, "см. рис."),
        ("и т.д. в протоколе адгезивной фиксации", 12, "и т.д."),
        ("и т.п. меры предосторожности важны", 12, "и т.п."),
        ("форма №. 043 для амбулаторной карты", 15, "форма №."),
    ]
    for text, limit, forbidden_end in cases:
        clipped, dropped = html_safe.clip_at_sentence(text, limit)
        assert not clipped.endswith(forbidden_end), f"{text!r} @ {limit} -> {clipped!r}"
        assert len(clipped) <= limit
        assert len(clipped) + dropped == len(text)


def test_html_safe_allowlist_long_url_and_code_depth():
    import html_safe

    long_query = "a" * 620
    raw_url = f"https://pubmed.ncbi.nlm.nih.gov/12345/?q={long_query}"
    out_url = html_safe.sanitize_telegram_allowlist_html(f'<a href="{raw_url}">PubMed</a>')
    assert f'href="{raw_url}"' in out_url

    code_out = html_safe.sanitize_telegram_allowlist_html("<code><b>x</b></code>")
    assert "<code>" in code_out and "</code>" in code_out
    assert "<b>" not in code_out
    assert "</b>" not in code_out


def test_html_safe_tables_empty_header_and_fenced_code():
    import html_safe

    md_table = "| | Col A | Col B |\n|---|---|---|\n| Row 1 | v1 | v2 |"
    rendered_tbl = html_safe.parse_markdown_tables(md_table)
    assert rendered_tbl.count("<th>") == 3
    assert "<th></th><th>Col A</th><th>Col B</th>" in rendered_tbl

    md_with_code = "```markdown\n| A | B |\n|---|---|\n| 1 | 2 |\n```\n"
    rendered_code = html_safe.clean_markdown_to_html(md_with_code)
    assert "<pre><code>" in rendered_code
    assert "<table" not in rendered_code


def test_tg_safety_delegates_to_html_safe():
    import html_safe
    import tg_safety

    sample = '<script>alert(1)</script><p>pH < 5.5</p><code><b>x</b></code><a href="javascript:x">bad</a><b>open'
    assert tg_safety._sanitize_telegram_html(sample) == html_safe.sanitize_telegram_html(sample)


def test_media_tools_lru_svg_cleanup_and_size_guard(tmp_path, monkeypatch):
    import media_tools

    # 1. Byte-bounded LRU cache (<=32 items, <=24 MB)
    with media_tools._IMAGE_CACHE_LOCK:
        media_tools._IMAGE_BASE64_CACHE.clear()
        media_tools._IMAGE_BASE64_CACHE_BYTES = 0

    for i in range(40):
        media_tools.cache_image_data_url(i + 1, "x" * 100)
    assert len(media_tools._IMAGE_BASE64_CACHE) == 32
    assert media_tools.get_cached_image_data_url(1) is None
    assert media_tools.get_cached_image_data_url(9) is not None  # touches LRU

    # Byte cap evicts older entries
    big_chunk = "y" * (10 * 1024 * 1024)
    media_tools.cache_image_data_url(1001, big_chunk)
    media_tools.cache_image_data_url(1002, big_chunk)
    media_tools.cache_image_data_url(1003, big_chunk)
    assert len(media_tools._IMAGE_BASE64_CACHE) == 2
    assert media_tools.get_cached_image_data_url(1001) is None

    # 2. SVG excluded from image_document
    svg_doc = SimpleNamespace(mime_type="image/svg+xml")
    png_doc = SimpleNamespace(mime_type="image/png")
    assert media_tools.image_document(SimpleNamespace(sticker=None, document=svg_doc)) is None
    assert media_tools.image_document(SimpleNamespace(sticker=None, document=png_doc)) is png_doc

    # 3. Delimiter-safe cleanup_temp_files
    temp_dir = tmp_path / "media"
    temp_dir.mkdir()
    (temp_dir / "photo_1.jpg").write_bytes(b"1")
    (temp_dir / "photo_10.jpg").write_bytes(b"10")
    monkeypatch.setattr(media_tools, "MEDIA_TEMP_DIR", str(temp_dir))
    removed = media_tools.cleanup_temp_files("photo_1")
    assert removed == 1
    assert not (temp_dir / "photo_1.jpg").exists()
    assert (temp_dir / "photo_10.jpg").exists()

    # 4. upload_clinical_image_sync rejects oversized file before read
    huge = tmp_path / "huge.jpg"
    huge.write_bytes(b"a")
    monkeypatch.setattr(os.path, "getsize", lambda p: 30 * 1024 * 1024 if str(p) == str(huge) else 1)
    assert media_tools.upload_clinical_image_sync(str(huge)) is None


def test_runtime_guard_clears_all_caches_and_rotates_dump(tmp_path, monkeypatch):
    import blocking_tools
    import gemini_client
    import media_tools
    import runtime_guard
    import vision

    media_tools.cache_image_data_url(777, "data:image/jpeg;base64,abc")
    vision._RECENT_IMAGE_URLS["k"] = "v"
    vision._VISION_CACHE["vk"] = {"text": "cached"}
    with blocking_tools._WEB_STATE_LOCK:
        blocking_tools._WEB_SEARCH_CACHE[("q", 1, 0)] = (time.monotonic(), [], True)
    gemini_client._GROUNDING_CACHE["gk"] = (time.monotonic(), {"ok": True})

    runtime_guard.clear_runtime_memory_caches()

    assert len(media_tools._IMAGE_BASE64_CACHE) == 0
    assert len(vision._RECENT_IMAGE_URLS) == 0
    assert len(vision._VISION_CACHE) == 0
    assert len(blocking_tools._WEB_SEARCH_CACHE) == 0
    assert len(gemini_client._GROUNDING_CACHE) == 0

    dump_path = tmp_path / "watchdog_dump.txt"
    dump_path.write_bytes(b"x" * (runtime_guard._MAX_WATCHDOG_DUMP_BYTES + 10))
    monkeypatch.setattr(runtime_guard, "WATCHDOG_DUMP_PATH", str(dump_path))
    runtime_guard.dump_runtime_state("unit_test_rotation")
    assert Path(f"{dump_path}.1").exists()
    assert dump_path.stat().st_size < runtime_guard._MAX_WATCHDOG_DUMP_BYTES


def test_dental_vocab_guards_units_cult_chlorine_and_adds_uk_en_oral_med():
    import dental_vocab as dv

    for non_dental in (
        "2.5%",
        "1.5 мг",
        "15 тыс руб",
        "в 11 классе",
        "на 18 этаж",
        "на 32 дюйма",
        "Культура",
        "культурный человек",
        "помыла пол хлоркой",
    ):
        assert dv.has_dental_term(non_dental) is False, f"Unexpected dental hit for {non_dental!r}"

    for dental in (
        "культя разрушена",
        "культевая вкладка",
        "головна мета лікування пульпіту",
        "карієс у 46 зубі",
        "періодонтит",
        "root canal pulpitis",
        "endodontic retreatment",
        "leukoplakia",
        "лейкоплакия слизистой",
        "кандидоз полости рта",
        "глоссит",
        "ксеростомия",
    ):
        assert dv.has_dental_term(dental) is True, f"Missed dental term in {dental!r}"


@pytest.mark.asyncio
async def test_database_fixes_pm_users_bookmarks_prefix_memory_fts_cycle_and_bot_match(tmp_path, monkeypatch):
    import config
    import database

    db_file = tmp_path / "lane6_test.db"
    monkeypatch.setattr(config, "DB_PATH", str(db_file))

    # Pre-create stale 2-column idx_bookmark_unique BEFORE init_db
    with sqlite3.connect(str(db_file)) as conn:
        conn.execute(
            """
            CREATE TABLE clinical_bookmarks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                saved_by_user_id INTEGER,
                msg_id INTEGER,
                chat_id INTEGER,
                sender_name TEXT,
                text TEXT,
                has_media BOOLEAN,
                media_description TEXT,
                date TEXT,
                tags TEXT DEFAULT ''
            )
            """
        )
        conn.execute("CREATE UNIQUE INDEX idx_bookmark_unique ON clinical_bookmarks(saved_by_user_id, msg_id)")
        conn.commit()

    await database.init_db()

    # Verify idx_bookmark_unique was rebuilt to 3 columns including chat_id
    with sqlite3.connect(str(db_file)) as conn:
        info = conn.execute("PRAGMA index_info('idx_bookmark_unique')").fetchall()
        idx_sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='idx_bookmark_unique'").fetchone()[0]
    assert len(info) == 3
    assert "chat_id" in idx_sql.lower()

    # P0 get_active_pm_users includes user_id >= 900_000_000 and 'врач'
    await database.save_pm_message(1_234_567_890, "User", "Вопрос по эндодонтии")
    await database.save_pm_message(5_000_000_001, "врач", "Кейс по хирургии")
    await database.save_pm_message(1_234_567_899, "Assistant", "Ответ бота")
    active = await database.get_active_pm_users(days_limit=30)
    assert 1_234_567_890 in active
    assert 5_000_000_001 in active
    assert 1_234_567_899 not in active

    # update_pm_message_by_tg_id preserves vision prefix from _EMBEDDED_ATTACHMENT_ALL_PREFIXES
    await database.save_pm_message(
        2_000_000_001,
        "User",
        "[Прикреплен клинический снимок: периапикальный очаг]\nВопрос врача: старый вопрос",
        tg_msg_id=55,
    )
    updated = await database.update_pm_message_by_tg_id(2_000_000_001, 55, "новый вопрос")
    assert updated is True
    msgs = await database.get_last_pm_messages(2_000_000_001, limit=5)
    assert "[Прикреплен клинический снимок: периапикальный очаг]" in msgs[-1]["text"]
    assert "новый вопрос" in msgs[-1]["text"]

    # save_user_memory: dict facts normalized, UTF-8 byte cap enforced, fail-safe PII scrub on ImportError
    big_cyr = ("Клинический случай эндодонтического лечения. " * 2000).strip()
    assert len(big_cyr.encode("utf-8")) > 64000
    real_import = __import__

    def fake_import(name, *args, **kwargs):
        if name == "user_memory":
            raise ImportError("simulated missing user_memory")
        return real_import(name, *args, **kwargs)

    with patch("builtins.__import__", side_effect=fake_import):
        await database.save_user_memory(
            3_000_000_001,
            clinical_summary=big_cyr + " test@example.com +79991234567",
            facts_json=[{"text": "Работает с микроскопом"}, {"fact": "Контакт user@clinic.ru"}],
        )
    mem = await database.get_user_memory(3_000_000_001)
    assert len(mem["clinical_summary"]) <= 64000
    assert len(mem["clinical_summary"].encode("utf-8")) <= 128000
    assert "test@example.com" not in mem["clinical_summary"]
    assert "+79991234567" not in mem["clinical_summary"]
    facts = json.loads(mem["facts_json"])
    assert "Работает с микроскопом" in facts
    assert all("user@clinic.ru" not in f and "{" not in f for f in facts)

    # get_reply_chain_texts handles cycle cleanly
    with sqlite3.connect(str(db_file)) as conn:
        conn.execute(
            "INSERT INTO messages (msg_id, reply_to_msg_id, sender_id, sender_name, text, date) VALUES (10, 11, 1, 'A', 'm10', '2026-10-01 10:00:00')"
        )
        conn.execute(
            "INSERT INTO messages (msg_id, reply_to_msg_id, sender_id, sender_name, text, date) VALUES (11, 10, 2, 'B', 'm11', '2026-10-01 10:01:00')"
        )
        # Human name containing 'bot' substring must NOT be classified as bot
        conn.execute(
            "INSERT INTO messages (msg_id, reply_to_msg_id, sender_id, sender_name, sender_username, text, date) "
            "VALUES (20, NULL, 999888, 'Dr. Abbott', 'dr_abbott', 'clinical note', '2026-10-01 10:02:00')"
        )
        conn.commit()
    chain = await database.get_reply_chain_texts(10, max_depth=5)
    assert len(chain) == 2
    assert await database.is_bot_message_or_sender(20) is False

    # FTS5 quote and LIKE wildcard escaping
    await database.save_clinical_protocol(
        title='Протокол "qqq_100%" изоляции',
        category="endo",
        indication="i",
        contraindications="c",
        steps=["step1"],
        materials="коффердам",
        key_nuances="n",
    )
    await database.save_clinical_protocol(
        title="Обычный протокол qqqX1000 шагов",
        category="endo",
        indication="i",
        contraindications="c",
        steps=["step1"],
        materials="другое",
        key_nuances="n",
    )
    res_pct = await database.get_clinical_protocols(search='"qqq_100%"')
    assert len(res_pct) == 1
    assert "qqq_100%" in res_pct[0]["title"]


def test_database_close_drains_worker_before_checkpoint(monkeypatch):
    import database
    import db_worker

    order = []
    monkeypatch.setattr(db_worker, "shutdown_db_worker", lambda wait=True: order.append(("shutdown", wait)))
    monkeypatch.setattr(
        database,
        "checkpoint_wal",
        lambda mode="TRUNCATE", max_retries=5, retry_delay=0.25, timeout_budget=None: (
            order.append(("checkpoint", mode, timeout_budget)) or True
        ),
    )
    monkeypatch.setattr(database, "shrink_memory_sync", lambda: order.append(("shrink",)) or True)

    assert database.close_db(checkpoint=True) is True
    assert order[0] == ("shutdown", True)
    assert order[1][0] == "checkpoint" and order[1][1] == "TRUNCATE" and order[1][2] <= 15.0
    assert database.shrink_memory_sync() is True


@pytest.mark.asyncio
async def test_poll_storage_fixes_iso_t_boundary_clamp_and_orphans(tmp_path):
    import poll_storage
    from datetime import date

    # ISO 'T'
    cur, mx = poll_storage.calculate_quiz_streaks(
        ["2026-10-22T14:00:00", "2026-10-21T09:15:00"],
        today_date=date(2026, 10, 22),
    )
    assert (cur, mx) == (2, 2)

    # Word boundary: "одна" must NOT collide with "дна" in {"перфорац", "дна"}
    recent = [{"topic": "Эндо", "question": "Перфорация дна полости зуба", "created_at": "2026-10-20"}]
    is_dup, _ = poll_storage.is_duplicate_poll("Перфорация и одна стадия лечения", "Эндо", recent)
    assert is_dup is False

    db_path = str(tmp_path / "poll_lane6.db")
    await poll_storage.init_poll_tables(db_path)

    # Clamp incorrect_votes >= 0 on corrupt aggregate results_json
    await poll_storage.save_poll(
        poll_id=7001,
        chat_id=-1001,
        poll_type="quiz",
        topic="endo",
        question="Q",
        options=["A", "B"],
        correct_option_id=0,
        db_path=db_path,
    )
    async with poll_storage.get_db_connection(db_path) as db:
        await db.execute(
            "UPDATE daily_polls SET total_voters = 2, results_json = ? WHERE id = 7001",
            (json.dumps({"0": 5, "1": 1}),),
        )
        # Orphan vote row (no matching poll in daily_polls or interactive_quizzes)
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        await db.execute(
            "INSERT INTO poll_votes (poll_id, user_id, user_name, selected_option, is_correct, voted_at) "
            "VALUES (999999, 888, 'Doc', 0, 1, ?)",
            (now_str,),
        )
        await db.commit()

    summary = await poll_storage.get_poll_summary_stats(7001, db_path=db_path)
    assert summary["incorrect_votes"] == 0

    stats = await poll_storage.get_user_quiz_stats(888, db_path=db_path)
    assert stats["current_streak"] == 0
    assert stats["max_streak"] == 0


@pytest.mark.asyncio
async def test_main_fixes_voice_lifeline_dedup_patched_send_and_sync(monkeypatch):
    import main
    import assistant
    import database
    import tg_safety

    # is_voice_message includes audio_document
    audio_doc = SimpleNamespace(mime_type="audio/mpeg", file_name="note.mp3", attributes=[])
    msg_audio_doc = SimpleNamespace(voice=None, audio=None, video_note=None, sticker=None, document=audio_doc)
    assert main.is_voice_message(msg_audio_doc) is True
    png_doc = SimpleNamespace(mime_type="image/png", file_name="x.png", attributes=[])
    msg_png_doc = SimpleNamespace(voice=None, audio=None, video_note=None, sticker=None, document=png_doc)
    assert main.is_voice_message(msg_png_doc) is False

    # patched_send_message protects <pre>/<code> from ** conversion
    sent_payload = {}

    async def fake_orig_send(*args, **kwargs):
        sent_payload["text"] = kwargs.get("message", args[1] if len(args) > 1 else "")
        return SimpleNamespace(id=123)

    monkeypatch.setattr(main, "original_send_message", fake_orig_send)
    await main.patched_send_message(111, "<b>Заголовок</b> **жирный** <code>foo(**kw)</code> <pre>a**b</pre>", parse_mode="html")
    assert "<b>жирный</b>" in sent_payload["text"]
    assert "<code>foo(**kw)</code>" in sent_payload["text"]
    assert "<pre>a**b</pre>" in sent_payload["text"]

    # _send_lifeline_to_chat returns bool
    monkeypatch.setattr(tg_safety, "is_prod_chat", lambda cid: True)
    monkeypatch.setattr(main.config, "LIFELINE_PROD_ENABLED", False, raising=False)
    assert await main._send_lifeline_to_chat(-1001, 1, "hi") is False

    # sync_recent_messages: word boundary @bot and honest replied_ok
    monkeypatch.setattr(main.assistant, "BOT_USERNAME", "docendobot")
    monkeypatch.setattr(main.database, "has_bot_replied_to_message", AsyncMock(return_value=False))
    monkeypatch.setattr(main.database, "is_bot_message_or_sender", AsyncMock(return_value=False))
    monkeypatch.setattr(main.database, "get_recent_group_messages_raw", None, raising=False)

    now_iso = datetime.now(timezone.utc).isoformat()
    rows = [
        (501, "doc", "@docendobot_other привет", now_iso, None),  # must NOT match
        (502, "doc", "@docendobot вопрос", now_iso, None),  # matches, but handler doesn't send
    ]
    monkeypatch.setattr(main.database, "query_db_async", AsyncMock(return_value=rows))
    fake_cli = MagicMock()
    fake_cli.get_messages = AsyncMock(return_value=SimpleNamespace(id=502, chat_id=-1001, message="@docendobot вопрос", date=datetime.now(timezone.utc), sender_id=10))
    monkeypatch.setattr(main, "client", fake_cli)
    monkeypatch.setattr(main, "bot_client", fake_cli)
    monkeypatch.setattr(assistant, "handle_group_direct_ask", AsyncMock(return_value=None))
    assistant.REPLIED_MSG_IDS.pop(502, None)
    main._PROCESSED_KEYS_SET.clear()
    cnt = await main.sync_recent_messages(fake_cli)
    assert cnt == 0
    assert 502 not in assistant.REPLIED_MSG_IDS


@pytest.mark.asyncio
async def test_run_burst_worker_finally_does_not_clobber_newer_worker(monkeypatch):
    import main

    cid = 919191919
    started = asyncio.Event()
    release_first = asyncio.Event()
    newer_task_holder = {}

    orig_handle = main.assistant.handle_private_message

    async def slow_pm(cli, ev):
        started.set()
        await release_first.wait()

    monkeypatch.setattr(main.assistant, "handle_private_message", slow_pm)
    monkeypatch.setattr(main.assistant, "has_pm_media_no_text", lambda e: False)
    monkeypatch.setattr(main.assistant, "is_pm_media_anticipating_event", lambda e: False)
    monkeypatch.setattr(main, "bot_client", MagicMock())
    monkeypatch.setattr(main, "_BOT_RUNTIME_ACTIVE", False)
    monkeypatch.setattr(main, "_STARTUP_READY_EVENT", None)
    main._PM_PENDING_QUEUES.pop(cid, None)
    main._PM_BURST_WORKERS.pop(cid, None)
    main._PM_ACTIVE_GENERATION.discard(cid)
    main._PM_LAST_ARRIVAL.pop(cid, None)

    ev = SimpleNamespace(chat_id=cid, message=SimpleNamespace(id=1, message="hello", date=datetime.now(timezone.utc), fwd_from=None))
    await main.handle_private_message(ev)
    first_worker = main._PM_BURST_WORKERS[cid]
    await asyncio.wait_for(started.wait(), timeout=5.0)

    # Simulate replacement by a newer worker owning active generation and last arrival
    async def dummy_newer():
        await asyncio.sleep(5)

    newer_worker = asyncio.create_task(dummy_newer())
    newer_task_holder["t"] = newer_worker
    main._PM_BURST_WORKERS[cid] = newer_worker
    main._PM_ACTIVE_GENERATION.add(cid)
    main._PM_LAST_ARRIVAL[cid] = 123456.0

    # Let old worker finish its finally block
    release_first.set()
    await asyncio.wait_for(first_worker, timeout=5.0)

    assert main._PM_BURST_WORKERS.get(cid) is newer_worker
    assert cid in main._PM_ACTIVE_GENERATION
    assert main._PM_LAST_ARRIVAL.get(cid) == 123456.0

    newer_worker.cancel()
    try:
        await newer_worker
    except asyncio.CancelledError:
        pass
    main._PM_BURST_WORKERS.pop(cid, None)
    main._PM_ACTIVE_GENERATION.discard(cid)
    main._PM_LAST_ARRIVAL.pop(cid, None)
    monkeypatch.setattr(main.assistant, "handle_private_message", orig_handle)


@pytest.mark.asyncio
async def test_media_analysis_worker_retries_transient_errors_before_poisoning(monkeypatch):
    import main

    main._media_queue = asyncio.Queue(maxsize=8)
    main._media_retry_counts.clear()
    calls = []
    marked = []

    async def flaky_process(messages, msg_id, text, media_type_hint=None, trigger_assistant=True):
        calls.append(msg_id)
        if len(calls) < 3:
            raise asyncio.TimeoutError("transient timeout")
        return None

    async def spy_update(mid, desc):
        marked.append((mid, desc))

    monkeypatch.setattr(main, "process_media_message", flaky_process)
    monkeypatch.setattr(main.database, "update_media_description", spy_update)

    main._media_queue.put_nowait(([SimpleNamespace(id=701)], 701, "xray", "photo", False))
    worker = asyncio.create_task(main.media_analysis_worker(0))
    await asyncio.wait_for(main._media_queue.join(), timeout=5.0)
    worker.cancel()
    try:
        await worker
    except asyncio.CancelledError:
        pass

    assert calls == [701, 701, 701]
    assert marked == []
    assert 701 not in main._media_retry_counts


@pytest.mark.asyncio
async def test_handle_new_message_persistent_dedup_fails_open(monkeypatch):
    import main

    monkeypatch.setattr(main, "_BOT_RUNTIME_ACTIVE", True)
    monkeypatch.setattr(main, "_STARTUP_READY_EVENT", None)
    monkeypatch.setattr(main, "_CLIENT_IS_BOT_DUPLICATE", False)
    monkeypatch.setattr(main.database, "is_tg_update_processed", AsyncMock(side_effect=RuntimeError("db down")))
    monkeypatch.setattr(main.database, "save_message", AsyncMock(return_value=True))
    monkeypatch.setattr(main.database, "mark_tg_update_processed", AsyncMock(return_value=True))
    monkeypatch.setattr(main.config, "SOURCE_CHAT_ID", -100999)
    monkeypatch.setattr(main, "MIRROR_CHAT_ID", None)
    main._PROCESSED_KEYS_SET.clear()

    sender = SimpleNamespace(id=444, first_name="Иван", last_name="Иванов", username="ivan", bot=False)
    msg = SimpleNamespace(
        id=808,
        message="обычная реплика без команд",
        date=datetime.now(timezone.utc),
        reply_to=None,
        voice=None, audio=None, video_note=None, sticker=None, gif=None, web_preview=None,
        photo=None, video=None, document=None,
    )
    ev = SimpleNamespace(
        chat_id=-100999,
        sender_id=444,
        message=msg,
        client=MagicMock(),
        photo=None, video=None, is_reply=False,
        get_sender=AsyncMock(return_value=sender),
    )
    await main.handle_new_message(ev)
    assert main.database.save_message.await_count >= 1


def test_backup_and_snapshot_wal_archive_wiki_session_and_retention(tmp_path, monkeypatch):
    import backup_db
    import scripts.snapshot_backup as sb

    def make_db(path: Path, val: str):
        conn = sqlite3.connect(str(path))
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.execute("INSERT INTO t (v) VALUES (?)", (val,))
        conn.commit()
        conn.close()

    # backup_database exposes wal_checkpoint_ok and cleans tmp on error
    src = tmp_path / "src.db"
    dst = tmp_path / "dst.db"
    make_db(src, "ok")
    meta = backup_db.backup_database(src_path=src, dest_path=dst)
    assert meta["wal_checkpoint_ok"] is True

    # Force integrity failure to verify temp file cleanup
    monkeypatch.setattr(backup_db, "verify_database_integrity", lambda p: (False, "corrupt"))
    with pytest.raises(RuntimeError):
        backup_db.backup_database(src_path=src, dest_path=tmp_path / "bad.db")
    assert not list(tmp_path.glob("bad.db*.tmp"))
    monkeypatch.undo()

    # Full snapshot_backup test in isolated fake root
    fake_root = tmp_path / "proj"
    fake_root.mkdir()
    make_db(fake_root / "stomat_bot.db", "main")
    make_db(fake_root / "stomat_archive.db", "arch")
    make_db(fake_root / "stomat_wiki.db", "wiki")
    make_db(fake_root / "bot_session.session", "sess")
    out_dir = tmp_path / "snaps"

    monkeypatch.setattr(sb, "_get_project_root", lambda: fake_root)
    monkeypatch.setattr(sb, "_detect_db_name", lambda r: "stomat_bot.db")
    snap = sb.create_snapshot(output_dir=out_dir, tag="hourly")
    assert snap.exists()
    assert sb.verify_snapshot(snap) is True

    with tarfile.open(snap, "r:gz") as tar:
        names = set(tar.getnames())
    assert {"stomat_bot.db", "stomat_archive.db", "stomat_wiki.db", "bot_session.session", "manifest.json"} <= names

    # Restore unlinks stale -wal/-shm for both .db and .session
    (fake_root / "stomat_bot.db-wal").write_bytes(b"stale")
    (fake_root / "bot_session.session-wal").write_bytes(b"stale")
    assert sb.restore_snapshot(snap) is True
    assert not (fake_root / "stomat_bot.db-wal").exists()
    assert not (fake_root / "bot_session.session-wal").exists()

    # Retention cap: 24 hourly + 7 daily
    for i in range(30):
        f = out_dir / f"snapshot_stomat_bot_20261201_{i:06d}_hourly.tar.gz"
        f.write_bytes(b"h")
    for i in range(10):
        f = out_dir / f"snapshot_stomat_bot_20261101_{i:06d}_daily.tar.gz"
        f.write_bytes(b"d")
    sb.prune_old_snapshots(out_dir, keep_hourly=24, keep_daily=7)
    assert len(list(out_dir.glob("snapshot_*_hourly.tar.gz"))) == 24
    assert len(list(out_dir.glob("snapshot_*_daily.tar.gz"))) == 7


def test_branding_defaults_stomchat():
    import inflight_triage
    import reaction_engine

    import pathlib
    is_endo = "endochat" in str(pathlib.Path(__file__).resolve()).lower()
    expected_brand = "EndoChat" if is_endo else "StomChat"
    other_brand = "StomChat" if is_endo else "EndoChat"
    assert expected_brand in (reaction_engine.__doc__ or "")
    assert other_brand not in (reaction_engine.__doc__ or "")
    sig = inspect.signature(inflight_triage.run_inflight_followup_triage)
    assert sig.parameters["bot_name"].default == expected_brand
