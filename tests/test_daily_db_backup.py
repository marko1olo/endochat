"""Behavioral tests for daily ZIP DB backup delivery, admin config, and /backup command."""
import json
import sqlite3
import zipfile
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


class UserIsBlockedError(Exception):
    pass


def _make_sample_wal_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, text TEXT)")
    conn.execute("INSERT INTO messages (text) VALUES ('endo clinical note')")
    conn.commit()
    conn.close()


def test_create_compressed_db_backup_creates_valid_zip_with_manifest(tmp_path):
    import backup_db

    src_db = tmp_path / "sample_bot.db"
    out_dir = tmp_path / "out"
    _make_sample_wal_db(src_db)

    meta = backup_db.create_compressed_db_backup(src_path=src_db, output_dir=out_dir)
    zip_path = Path(meta["zip_path"])

    assert meta["status"] == "ok"
    assert zip_path.exists()
    assert meta["zip_size"] > 0
    assert len(meta["db_sha256"]) == 64
    assert len(meta["zip_sha256"]) == 64

    with zipfile.ZipFile(zip_path, "r") as zf:
        names = set(zf.namelist())
        assert "sample_bot.db" in names
        assert "manifest.json" in names
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert manifest["db_name"] == "sample_bot.db"
        assert manifest["integrity"] == "ok"
        assert manifest["db_sha256"] == meta["db_sha256"]

        extracted = tmp_path / "restored.db"
        extracted.write_bytes(zf.read("sample_bot.db"))
        ok, msg = backup_db.verify_database_integrity(extracted)
        assert ok, msg
        conn = sqlite3.connect(str(extracted))
        rows = conn.execute("SELECT text FROM messages").fetchall()
        conn.close()
        assert rows == [("endo clinical note",)]


def test_admin_and_backup_recipient_parsing_env_override(monkeypatch):
    import main

    monkeypatch.setenv("ADMIN_USER_IDS", "111, 222, 333")
    admins = main.get_admin_user_ids()
    assert {111, 222, 333}.issubset(admins)

    monkeypatch.setenv("BACKUP_RECIPIENT_IDS", "111, 333, 111")
    recs = main.get_backup_recipient_ids()
    assert recs[:2] == [111, 333] or set(recs) >= {111, 333}
    assert len(recs) == len(set(recs))

    monkeypatch.setenv("ENABLE_DAILY_DB_BACKUP", "true")
    monkeypatch.setenv("DAILY_BACKUP_HOUR", "4")
    assert main.is_daily_backup_enabled() is True
    assert main.get_daily_backup_hour() == 4


@pytest.mark.asyncio
async def test_send_db_backup_to_recipients_persists_state_and_handles_blocked_user(tmp_path, monkeypatch):
    import backup_db
    import main

    src_db = tmp_path / "live_copy.db"
    _make_sample_wal_db(src_db)
    state_file = tmp_path / "bot_state.json"
    state_bak = tmp_path / "bot_state.json.bak"

    monkeypatch.setattr(main, "SCHEDULER_STATE_PATH", str(state_file))
    monkeypatch.setattr(main, "SCHEDULER_STATE_BAK_PATH", str(state_bak))
    monkeypatch.setattr(main, "MY_ID", 1001)
    main._UNREACHABLE_REPORT_TARGETS.clear()

    main.save_scheduler_state(date(2026, 12, 6), date(2026, 12, 1))

    real_create = backup_db.create_compressed_db_backup

    def _patched_create(_src=None, output_dir=None, **_kw):
        return real_create(src_path=src_db, output_dir=output_dir)

    sent_calls = []

    async def _fake_send_file(entity, file, caption="", parse_mode=None, force_document=False):
        if entity == 2002:
            raise UserIsBlockedError("Bot was blocked by the user")
        assert Path(file).exists()
        sent_calls.append((entity, Path(file).name, caption))
        return MagicMock(id=900 + entity)

    bot = MagicMock()
    bot.get_input_entity = AsyncMock(return_value=MagicMock())
    bot.send_file = AsyncMock(side_effect=_fake_send_file)
    bot.send_message = AsyncMock(return_value=MagicMock(id=999))

    report_day = date(2026, 12, 7)
    with patch.object(backup_db, "create_compressed_db_backup", side_effect=_patched_create):
        res1 = await main.send_db_backup_to_recipients(
            bot,
            recipient_ids=[1001, 2002],
            report_date=report_day,
            source_label="daily_backup",
            force=False,
        )

    assert res1["sent"] == [1001]
    assert res1["permanent_failed"] == [2002]
    assert res1["transient_failed"] == []
    assert res1["all_done"] is True
    assert len(sent_calls) == 1
    assert sent_calls[0][0] == 1001
    assert bot.send_message.await_count == 1
    assert "2002" in bot.send_message.call_args.kwargs["message"]

    d_date, w_date = main.load_scheduler_state()
    assert d_date == date(2026, 12, 6)
    assert w_date == date(2026, 12, 1)
    assert main.load_backup_scheduler_date() == report_day

    with patch.object(backup_db, "create_compressed_db_backup", side_effect=_patched_create):
        res2 = await main.send_db_backup_to_recipients(
            bot,
            recipient_ids=[1001, 2002],
            report_date=report_day,
            source_label="daily_backup",
            force=False,
        )
    assert res2["sent"] == []
    assert bot.send_file.await_count == 2


@pytest.mark.asyncio
async def test_manual_admin_backup_command_enforces_auth_and_sends_zip(tmp_path, monkeypatch):
    import backup_db
    import main

    src_db = tmp_path / "cmd_bot.db"
    _make_sample_wal_db(src_db)
    state_file = tmp_path / "bot_state.json"
    monkeypatch.setattr(main, "SCHEDULER_STATE_PATH", str(state_file))
    monkeypatch.setattr(main, "SCHEDULER_STATE_BAK_PATH", str(tmp_path / "bot_state.json.bak"))
    monkeypatch.setenv("ADMIN_USER_IDS", "5555")
    monkeypatch.setattr(main.config, "ADMIN_USER_IDS", [5555], raising=False)
    main._UNREACHABLE_REPORT_TARGETS.clear()

    bot = MagicMock()
    bot.get_input_entity = AsyncMock(return_value=MagicMock())
    bot.send_message = AsyncMock(return_value=MagicMock(id=1))
    bot.send_file = AsyncMock(return_value=MagicMock(id=2))

    ev_denied = MagicMock(chat_id=9999)
    await main._handle_admin_backup_command(bot, ev_denied, "/backup")
    assert bot.send_file.await_count == 0
    assert bot.send_message.await_count == 1
    assert "только администраторам" in bot.send_message.call_args.kwargs.get("message", "") or (
        len(bot.send_message.call_args.args) >= 3 and "только администраторам" in bot.send_message.call_args.args[2]
    )

    real_create = backup_db.create_compressed_db_backup
    ev_admin = MagicMock(chat_id=5555)
    with patch.object(backup_db, "create_compressed_db_backup", side_effect=lambda _s=None, output_dir=None, **_k: real_create(src_path=src_db, output_dir=output_dir)):
        await main._handle_admin_backup_command(bot, ev_admin, "/backup")
    assert bot.send_file.await_count == 1
    assert bot.send_file.call_args.kwargs["entity"] == 5555


@pytest.mark.asyncio
async def test_assistant_routes_pm_backup_command_to_registered_handler(monkeypatch):
    import assistant

    called = []

    async def _fake_handler(bot_client, event, text):
        called.append((bot_client, event.chat_id, text))

    monkeypatch.setattr(assistant, "_ADMIN_BACKUP_HANDLER", _fake_handler)
    monkeypatch.setattr(assistant, "check_adversarial_input", lambda _t: (False, ""))

    bot = MagicMock()
    msg = MagicMock(id=77, message="/backup all")
    ev = MagicMock(chat_id=5555, message=msg, id=77)
    ev.message.voice = None
    ev.message.audio = None
    ev.message.video_note = None
    ev.message.document = None
    ev.message.photo = None

    with patch.object(assistant, "BOT_ID", 123456), \
         patch.object(assistant, "load_state", return_value={}), \
         patch.object(assistant, "save_state"), \
         patch.object(assistant.database, "get_user_interactive_state", new=AsyncMock(return_value=None)), \
         patch.object(assistant, "_has_replied_pm_persistent", return_value=False):
        await assistant.handle_private_message(bot, ev)

    assert len(called) == 1
    assert called[0][1] == 5555
    assert called[0][2] == "/backup all"
    assert assistant.get_pm_command_timeout("/backup") == 240.0
    assert assistant.get_pm_command_timeout("/help") == 60.0


@pytest.mark.asyncio
async def test_send_db_backup_refuses_to_mark_date_when_all_recipients_permanently_fail(tmp_path, monkeypatch):
    import backup_db
    import main

    class PeerIdInvalidError(Exception):
        pass

    src_db = tmp_path / "perm_fail.db"
    _make_sample_wal_db(src_db)
    state_file = tmp_path / "bot_state.json"
    monkeypatch.setattr(main, "SCHEDULER_STATE_PATH", str(state_file))
    monkeypatch.setattr(main, "SCHEDULER_STATE_BAK_PATH", str(tmp_path / "bot_state.json.bak"))
    main._UNREACHABLE_REPORT_TARGETS.clear()
    main._DEAD_BACKUP_TARGETS.clear()
    main.save_scheduler_state(date(2026, 12, 29), date(2026, 12, 28), last_backup_date=date(2026, 12, 29))

    real_create = backup_db.create_compressed_db_backup
    bot = MagicMock()
    bot.get_input_entity = AsyncMock(return_value=MagicMock())
    bot.send_file = AsyncMock(side_effect=PeerIdInvalidError("bots cannot start conversations"))

    target_day = date(2026, 12, 30)
    with patch.object(backup_db, "create_compressed_db_backup", side_effect=lambda _s=None, output_dir=None, **_k: real_create(src_path=src_db, output_dir=output_dir)):
        # Day 1: pending=[3003], fails permanently -> must NOT mark last_backup_date
        r1 = await main.send_db_backup_to_recipients(
            bot, recipient_ids=[3003], report_date=target_day, source_label="daily_backup", force=False,
        )
        assert r1["sent"] == []
        assert r1["permanent_failed"] == [3003]
        assert r1["all_done"] is False
        assert main.load_backup_scheduler_date() == date(2026, 12, 29)

        # Day 2: 3003 already in _DEAD_BACKUP_TARGETS, pending=[] -> still must NOT mark last_backup_date
        next_day = date(2026, 12, 31)
        r2 = await main.send_db_backup_to_recipients(
            bot, recipient_ids=[3003], report_date=next_day, source_label="daily_backup", force=False,
        )
        assert r2["sent"] == []
        assert r2["permanent_failed"] == [3003]
        assert r2["all_done"] is False
        assert main.load_backup_scheduler_date() == date(2026, 12, 29)
    main._DEAD_BACKUP_TARGETS.clear()
    main._UNREACHABLE_REPORT_TARGETS.clear()
