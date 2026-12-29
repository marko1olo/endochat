import asyncio
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import config
import database
import main


@pytest.fixture
def isolated_pm_db(tmp_path, monkeypatch):
    db_file = tmp_path / "test_interrupted_pm.db"
    monkeypatch.setattr(config, "DB_PATH", str(db_file))
    asyncio.run(database.init_db())
    return db_file


def _insert_pm(db_file, user_id, sender_name, text, tg_msg_id, kind, ts_offset_sec):
    import sqlite3
    ts = database._utc_ts(ts_offset_sec)
    con = sqlite3.connect(str(db_file))
    cur = con.execute(
        "INSERT INTO pm_messages (user_id, sender_name, text, tg_msg_id, message_kind, date) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (user_id, sender_name, text, tg_msg_id, kind, ts),
    )
    con.commit()
    rid = cur.lastrowid
    con.close()
    return rid


def test_get_interrupted_pm_messages_filters_correctly(isolated_pm_db):
    # 1. Eligible unanswered PM (40 min old)
    _insert_pm(isolated_pm_db, 1001, "User", "Старый вопрос", 10, "pm_user", -3000)
    id_latest = _insert_pm(isolated_pm_db, 1001, "User", "Это лечить? Или сразу выкинуть?", 11, "pm_user", -2400)

    # 2. Already answered PM
    _insert_pm(isolated_pm_db, 1002, "User", "Вопрос 2", 20, "pm_user", -2000)
    _insert_pm(isolated_pm_db, 1002, "Assistant", "Ответ 2", 21, "pm_reply", -1900)

    # 3. Marked in processed_tg_updates
    _insert_pm(isolated_pm_db, 1003, "User", "Вопрос 3", 30, "pm_user", -1800)
    asyncio.run(database.mark_tg_update_processed(1003, 30, kind="pm"))

    # 4. Covered by pending deferred_pm_jobs
    _insert_pm(isolated_pm_db, 1004, "User", "Вопрос 4", 40, "pm_user", -1700)
    asyncio.run(database.enqueue_deferred_pm_job(
        chat_id=1004, reply_to_msg_id=40, user_text="Вопрос 4", prompt_text="prompt",
    ))

    # 5. Too old (> 120 min)
    _insert_pm(isolated_pm_db, 1005, "User", "Старый", 50, "pm_user", -10000)

    # 6. Slash command
    _insert_pm(isolated_pm_db, 1006, "User", "/backup", 60, "pm_user", -1200)

    # 7. Too fresh (< 15s)
    _insert_pm(isolated_pm_db, 1007, "User", "Прямо сейчас", 70, "pm_user", -2)

    rows = asyncio.run(database.get_interrupted_pm_messages(max_age_minutes=120, min_age_seconds=15, limit=10))
    assert len(rows) == 1
    assert rows[0]["id"] == id_latest
    assert rows[0]["user_id"] == 1001
    assert rows[0]["tg_msg_id"] == 11


def test_recover_interrupted_pms_wraps_raw_message_and_marks_processed(isolated_pm_db):
    _insert_pm(isolated_pm_db, 2001, "User", "Это лечить?", 6855, "pm_user", -1800)

    raw_tg_msg = SimpleNamespace(
        id=6855,
        message="Это лечить?",
        sender_id=2001,
        chat_id=2001,
    )
    bot = MagicMock()
    bot.get_messages = AsyncMock(return_value=raw_tg_msg)

    received = []

    async def fake_handle_pm(_bc, ev):
        # Verify Telethon Message.message (str) is safely wrapped as ev.message (Message object!)
        assert ev.chat_id == 2001
        assert not isinstance(ev.message, str)
        assert ev.message.id == 6855
        assert ev.message.message == "Это лечить?"
        assert isinstance(ev._existing_pm_row_id, int) and ev._existing_pm_row_id > 0
        received.append(ev.message.id)

    with patch.object(main.assistant, "handle_private_message", side_effect=fake_handle_pm):
        count = asyncio.run(main.recover_interrupted_pms(bot, max_age_minutes=120, min_age_seconds=15))

    assert count == 1
    assert received == [6855]
    assert asyncio.run(database.is_tg_update_processed(2001, 6855, kind="pm")) is True

    # Running a second time must be strictly idempotent (0 replays)
    count2 = asyncio.run(main.recover_interrupted_pms(bot, max_age_minutes=120, min_age_seconds=15))
    assert count2 == 0
