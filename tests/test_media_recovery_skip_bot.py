# -*- coding: utf-8 -*-
"""Regression tests ensuring recover_pending_media_analysis skips bot-authored outgoing media."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import config
import database
import main as bot_main


def _make_media_msg(msg_id: int, sender_id=None, *, out: bool = False, sender=None, text: str = ""):
    return SimpleNamespace(
        id=msg_id,
        sender_id=sender_id,
        out=out,
        sender=sender,
        photo=object(),
        video=None,
        gif=None,
        video_note=None,
        sticker=None,
        web_preview=None,
        document=None,
        message=text,
        date=datetime.now(timezone.utc),
    )


@pytest.mark.asyncio
async def test_recover_pending_media_skips_bot_outgoing_and_queues_human(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "media_rec_skip_bot.db"))
    monkeypatch.setattr(config, "SOURCE_CHAT_ID", -1001234567890)
    monkeypatch.setattr(config, "BOT_ID", 9143871669, raising=False)
    monkeypatch.setattr(bot_main.assistant, "BOT_ID", 9143871669, raising=False)
    monkeypatch.setattr(bot_main, "MEDIA_RECOVERY_LIMIT", 10)
    monkeypatch.setattr(bot_main, "_CLIENT_IS_BOT_DUPLICATE", True)
    monkeypatch.setattr(bot_main, "_media_queue", asyncio.Queue(maxsize=32))
    monkeypatch.setattr(bot_main, "start_media_analysis_workers", lambda: None)
    bot_main._QUEUED_MEDIA_IDS.clear()
    bot_main._QUEUED_MEDIA_ORDER.clear()

    await database.init_db()
    now = datetime.now(timezone.utc)

    # 1. Own bot outgoing digest PDF (sender_id == BOT_ID, out=True)
    await database.save_message(189076, 9143871669, "EndoChat", "endohelp_bot", "Клинический Дайджест", now, has_media=True, media_type="document")
    # 2. Other bot message (sender.bot is True)
    await database.save_message(189077, 555444333, "Helper", "helper_bot", "PDF", now, has_media=True, media_type="document")
    # 3. Bot message identified via bot_sent_messages (Telegram msg lacks sender entity)
    await database.save_message(189078, None, "Unknown", None, "Дайджест", now, has_media=True, media_type="document")
    await database.save_bot_sent_message(189078, -1001234567890)
    # 4. Outgoing flag on bot_client even if sender_id is missing
    await database.save_message(189079, None, "Unknown", None, "Outgoing bot doc", now, has_media=True, media_type="document")
    # 5. Legitimate doctor clinical photo
    await database.save_message(189080, 444555666, "Д-р Иванов", "dr_ivanov", "Снимок 36", now, has_media=True, media_type="photo")

    fake_msgs = {
        189076: _make_media_msg(189076, 9143871669, out=True, sender=SimpleNamespace(bot=True, username="endohelp_bot"), text="Дайджест"),
        189077: _make_media_msg(189077, 555444333, out=False, sender=SimpleNamespace(bot=True, username="helper_bot"), text="PDF"),
        189078: _make_media_msg(189078, None, out=False, sender=None, text="Дайджест"),
        189079: _make_media_msg(189079, None, out=True, sender=None, text="Outgoing bot doc"),
        189080: _make_media_msg(189080, 444555666, out=False, sender=SimpleNamespace(bot=False, username="dr_ivanov"), text="Снимок 36"),
    }

    fake_bot = SimpleNamespace(get_messages=AsyncMock(side_effect=lambda _chat, ids=None: [fake_msgs.get(i) for i in (ids or [])]))
    monkeypatch.setattr(bot_main, "bot_client", fake_bot)

    queued = await bot_main.recover_pending_media_analysis()
    assert queued == 1
    assert list(bot_main._QUEUED_MEDIA_IDS) == [189080]

    for skipped_id in (189076, 189077, 189078, 189079):
        assert await database.get_media_description(skipped_id) == bot_main.MEDIA_BOT_SKIP_MARK

    # Human clinical photo stays pending until worker processes it
    assert not await database.get_media_description(189080)
    # Re-running recovery does not pick up skipped bot rows
    pending_after = [row[0] for row in await database.get_pending_media_message_ids(20)]
    assert pending_after == [189080]


@pytest.mark.asyncio
async def test_recover_pending_media_keeps_owner_out_message_on_user_client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "media_rec_owner_out.db"))
    monkeypatch.setattr(config, "SOURCE_CHAT_ID", -1001234567890)
    monkeypatch.setattr(config, "BOT_ID", 9143871669, raising=False)
    monkeypatch.setattr(bot_main.assistant, "BOT_ID", 9143871669, raising=False)
    monkeypatch.setattr(bot_main, "MEDIA_RECOVERY_LIMIT", 5)
    monkeypatch.setattr(bot_main, "_CLIENT_IS_BOT_DUPLICATE", False)
    monkeypatch.setattr(bot_main, "_media_queue", asyncio.Queue(maxsize=16))
    monkeypatch.setattr(bot_main, "start_media_analysis_workers", lambda: None)
    bot_main._QUEUED_MEDIA_IDS.clear()
    bot_main._QUEUED_MEDIA_ORDER.clear()

    await database.init_db()
    now = datetime.now(timezone.utc)
    await database.save_message(200001, 444555666, "Владелец", "owner_doc", "Мой снимок 46", now, has_media=True, media_type="photo")

    owner_msg = _make_media_msg(200001, 444555666, out=True, sender=SimpleNamespace(bot=False, is_self=False, username="owner_doc"), text="Мой снимок 46")
    fake_user = SimpleNamespace(
        get_me=AsyncMock(return_value=SimpleNamespace(id=444555666, bot=False)),
        get_messages=AsyncMock(side_effect=lambda _chat, ids=None: [owner_msg]),
    )
    monkeypatch.setattr(bot_main, "client", fake_user)

    queued = await bot_main.recover_pending_media_analysis()
    assert queued == 1
    assert list(bot_main._QUEUED_MEDIA_IDS) == [200001]
    assert not await database.get_media_description(200001)
