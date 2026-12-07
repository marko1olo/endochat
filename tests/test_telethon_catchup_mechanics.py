"""
Diagnostic & regression unit tests verifying Telethon 1.42.0 offline catch_up,
MessageBox, SQLiteSession update_state, and bot-account MTProto mechanics.

All network calls are mocked; no real Telegram API requests are made.
"""
import asyncio
import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from telethon import TelegramClient, events
from telethon._updates import Entity, EntityType, MessageBox, SessionState, ChannelState
from telethon._updates.messagebox import (
    BOT_CHANNEL_DIFF_LIMIT,
    ENTRY_ACCOUNT,
    NO_UPDATES_TIMEOUT,
    USER_CHANNEL_DIFF_LIMIT,
)
from telethon.sessions import SQLiteSession
from telethon.tl import functions, types


BOT_ID = 9143871669
BOT_HASH = 111222333
CHANNEL_ID = 1820467444
CHANNEL_MARKED_ID = -1001820467444
CHANNEL_HASH = 999888777


def _make_populated_session(tmp_path, *, account_pts=100, account_qts=500, account_seq=10, channel_pts=257736):
    session_path = tmp_path / "test_bot.session"
    sess = SQLiteSession(str(session_path))
    sess.set_dc(2, "149.154.167.51", 443)
    sess.auth_key = MagicMock(key=b"\x01" * 256)

    now = datetime.datetime(2026, 12, 6, 22, 0, 0, tzinfo=datetime.timezone.utc)
    bot_user = types.User(
        id=BOT_ID,
        bot=True,
        access_hash=BOT_HASH,
        first_name="DocEndo",
        username="docendo_bot",
    )
    channel = types.Channel(
        id=CHANNEL_ID,
        title="Учимся вместе",
        photo=types.ChatPhotoEmpty(),
        date=now,
        megagroup=True,
        access_hash=CHANNEL_HASH,
    )
    sess.process_entities(types.contacts.ResolvedPeer(None, [bot_user, channel], []))
    # Telethon stores self_id as access_hash of id=0
    sess.process_entities(types.contacts.ResolvedPeer(None, [types.InputPeerUser(0, BOT_ID)], []))

    sess.set_update_state(0, types.updates.State(pts=account_pts, qts=account_qts, date=now, seq=account_seq, unread_count=0))
    sess.set_update_state(CHANNEL_ID, types.updates.State(pts=channel_pts, qts=0, date=now, seq=0, unread_count=0))
    sess.save()
    sess.close()
    return str(session_path)


def _wire_mock_transport(client: TelegramClient, call_handler):
    """Mocks MTProtoSender transport so connect() / _update_loop() run in-process without network."""
    sender = client._sender
    sender._user_connected = True
    sender.auth_key = MagicMock(key=b"\x01" * 256)
    sender.connect = AsyncMock(return_value=True)

    def fake_send(req, ordered=False):
        if isinstance(req, functions.InvokeWithLayerRequest):
            return _resolved_future(types.Config(
                date=datetime.datetime(2026, 12, 6, 22, 0, 0, tzinfo=datetime.timezone.utc),
                expires=datetime.datetime(2026, 12, 7, 22, 0, 0, tzinfo=datetime.timezone.utc),
                test_mode=False,
                this_dc=2,
                dc_options=[],
                dc_txt_domain_name="apv2.stel.com",
                chat_size_max=200,
                megagroup_size_max=200000,
                forwarded_count_max=100,
                online_update_period_ms=210000,
                offline_blur_timeout_ms=5000,
                offline_idle_timeout_ms=30000,
                online_cloud_timeout_ms=300000,
                notify_cloud_delay_ms=30000,
                notify_default_delay_ms=1500,
                push_chat_period_ms=60000,
                push_chat_limit=2,
                edit_time_limit=172800,
                revoke_time_limit=172800,
                revoke_pm_time_limit=172800,
                rating_e_decay=2419200,
                stickers_recent_limit=30,
                channels_read_media_period=604800,
                call_receive_timeout_ms=20000,
                call_ring_timeout_ms=90000,
                call_connect_timeout_ms=30000,
                call_packet_timeout_ms=10000,
                me_url_prefix="https://t.me/",
                caption_length_max=1024,
                message_length_max=4096,
                webfile_dc_id=4,
            ))
        return _resolved_future(call_handler(req))

    sender.send = MagicMock(side_effect=fake_send)
    sender.disconnect = AsyncMock(return_value=None)
    sender.is_connected = MagicMock(return_value=True)
    sender._transport_connected = MagicMock(return_value=False)
    sender._MTProtoSender__disconnected = asyncio.get_running_loop().create_future()


def _resolved_future(val):
    fut = asyncio.get_running_loop().create_future()
    fut.set_result(val)
    return fut


@pytest.mark.asyncio
async def test_catch_up_false_overwrites_saved_pts_and_drops_channel_state(tmp_path):
    """
    With default catch_up=False (as currently in stomchat/main.py:1717,1731):
    - connect() skips loading update_state into MessageBox
    - _on_login() fetches fresh GetStateRequest(pts=120, qts=550) and loads cs=[]
    - _save_states_and_entities() overwrites update_state id=0 with 120, losing 100..120 forever
    - channel state (1820467444) is absent from MessageBox, so first post-restart message never detects gap
    """
    session_path = _make_populated_session(tmp_path, account_pts=100, account_qts=500, account_seq=10, channel_pts=257736)
    now = datetime.datetime(2026, 12, 6, 22, 30, 0, tzinfo=datetime.timezone.utc)
    seen_requests = []

    def fake_call(req):
        seen_requests.append(req)
        if isinstance(req, functions.users.GetUsersRequest):
            return [types.User(id=BOT_ID, bot=True, access_hash=BOT_HASH, first_name="DocEndo", username="docendo_bot")]
        if isinstance(req, functions.updates.GetStateRequest):
            return types.updates.State(pts=120, qts=550, date=now, seq=20, unread_count=0)
        if isinstance(req, functions.updates.GetDifferenceRequest):
            return types.updates.DifferenceEmpty(date=now, seq=20)
        raise AssertionError(f"Unexpected request: {req!r}")

    client = TelegramClient(session_path, 12345, "hash", catch_up=False)
    _wire_mock_transport(client, fake_call)
    await client.connect()
    try:
        assert client._message_box.map[ENTRY_ACCOUNT].pts == 120
        assert CHANNEL_ID not in client._message_box.map
        assert any(isinstance(r, functions.updates.GetDifferenceRequest) and r.pts == 120 for r in seen_requests)

        await client._save_states_and_entities()
        saved_acc = client.session.get_update_state(0)
        assert saved_acc.pts == 120
        assert saved_acc.qts == 550
    finally:
        client._updates_handle.cancel()
        client._keepalive_handle.cancel()
        await asyncio.gather(client._updates_handle, client._keepalive_handle, return_exceptions=True)
        client.session.close()


@pytest.mark.asyncio
async def test_catch_up_true_fetches_pm_callback_and_channel_when_update_channel_too_long(tmp_path):
    """
    With catch_up=True:
    1) MessageBox loads saved pts=100, qts=500 and channel 1820467444 pts=257736 from SQLiteSession.
    2) _update_loop() calls catch_up() immediately inside connect() (before post-connect init!).
    3) If GetDifference returns PM messages, UpdateBotCallbackQuery, and UpdateChannelTooLong,
       Telethon fetches GetChannelDifferenceRequest and dispatches all three to registered handlers.
    4) Exposes Telethon 1.42 bug: _mb_entity_cache.self_bot remains None even after get_me(),
       so GetChannelDifferenceRequest uses USER_CHANNEL_DIFF_LIMIT (100) instead of 100000.
    """
    session_path = _make_populated_session(tmp_path, account_pts=100, account_qts=500, account_seq=10, channel_pts=257736)
    now = datetime.datetime(2026, 12, 6, 22, 30, 0, tzinfo=datetime.timezone.utc)
    seen_requests = []
    received_messages = []
    received_callbacks = []

    pm_user = types.User(id=42, bot=False, access_hash=555, first_name="Doctor")
    channel_obj = types.Channel(
        id=CHANNEL_ID,
        title="Учимся вместе",
        photo=types.ChatPhotoEmpty(),
        date=now,
        megagroup=True,
        access_hash=CHANNEL_HASH,
    )

    def fake_call(req):
        seen_requests.append(req)
        if isinstance(req, functions.users.GetUsersRequest):
            return [types.User(id=BOT_ID, bot=True, access_hash=BOT_HASH, first_name="DocEndo", username="docendo_bot")]
        if isinstance(req, functions.updates.GetDifferenceRequest):
            if req.pts == 100:
                return types.updates.Difference(
                    new_messages=[
                        types.Message(id=777, peer_id=types.PeerUser(42), from_id=types.PeerUser(42), date=now, message="missed PM"),
                    ],
                    new_encrypted_messages=[],
                    other_updates=[
                        types.UpdateBotCallbackQuery(query_id=888, user_id=42, peer=types.PeerUser(42), msg_id=776, chat_instance=1, data=b"nav:home"),
                        types.UpdateChannelTooLong(channel_id=CHANNEL_ID, pts=257738),
                    ],
                    chats=[channel_obj],
                    users=[pm_user],
                    state=types.updates.State(pts=101, qts=501, date=now, seq=11, unread_count=0),
                )
            return types.updates.DifferenceEmpty(date=now, seq=11)
        if isinstance(req, functions.updates.GetChannelDifferenceRequest):
            return types.updates.ChannelDifference(
                pts=257738,
                new_messages=[
                    types.Message(id=9001, peer_id=types.PeerChannel(CHANNEL_ID), from_id=types.PeerUser(42), date=now, message="missed group msg"),
                ],
                other_updates=[],
                chats=[channel_obj],
                users=[pm_user],
                final=True,
            )
        if isinstance(req, functions.updates.GetStateRequest):
            return types.updates.State(pts=101, qts=501, date=now, seq=11, unread_count=0)
        raise AssertionError(f"Unexpected request: {req!r}")

    client = TelegramClient(session_path, 12345, "hash", catch_up=True)

    @client.on(events.NewMessage)
    async def on_msg(ev):
        received_messages.append((ev.chat_id, ev.id, ev.raw_text))

    @client.on(events.CallbackQuery)
    async def on_cb(ev):
        received_callbacks.append((ev.id, ev.data))

    _wire_mock_transport(client, fake_call)
    await client.connect()
    try:
        # Yield briefly so _update_loop processes catch_up()
        for _ in range(20):
            if len(received_messages) >= 2 and len(received_callbacks) >= 1:
                break
            await asyncio.sleep(0.02)

        assert (42, 777, "missed PM") in received_messages
        assert (CHANNEL_MARKED_ID, 9001, "missed group msg") in received_messages
        assert (888, b"nav:home") in received_callbacks

        # Verify Telethon 1.42 self_bot=None bug on loaded session
        await client.get_me()
        assert client._mb_entity_cache.self_id == BOT_ID
        assert client._mb_entity_cache.self_bot is None
        ch_reqs = [r for r in seen_requests if isinstance(r, functions.updates.GetChannelDifferenceRequest)]
        assert len(ch_reqs) == 1
        assert ch_reqs[0].pts == 257736
        assert ch_reqs[0].limit == USER_CHANNEL_DIFF_LIMIT
        assert ch_reqs[0].limit != BOT_CHANNEL_DIFF_LIMIT
    finally:
        client._updates_handle.cancel()
        client._keepalive_handle.cancel()
        await asyncio.gather(client._updates_handle, client._keepalive_handle, return_exceptions=True)
        client.session.close()


@pytest.mark.asyncio
async def test_catch_up_alone_does_not_poll_channel_if_get_difference_returns_empty(tmp_path):
    """
    Proves Telethon 1.42 MessageBox behavior:
    UpdatesTooLong (queued by catch_up()) ONLY adds ENTRY_ACCOUNT to getting_diff_for.
    If Telegram's GetDifference returns DifferenceEmpty (without UpdateChannelTooLong),
    Telethon does NOT call GetChannelDifference at startup; the channel sits on a
    15-minute (900s) deadline unless try_begin_get_diff(channel_id, ...) is triggered
    explicitly or a subsequent update produces a pts gap.
    """
    session_path = _make_populated_session(tmp_path, account_pts=100, account_qts=500, account_seq=10, channel_pts=257736)
    now = datetime.datetime(2026, 12, 6, 22, 30, 0, tzinfo=datetime.timezone.utc)
    seen_requests = []

    def fake_call(req):
        seen_requests.append(req)
        if isinstance(req, functions.users.GetUsersRequest):
            return [types.User(id=BOT_ID, bot=True, access_hash=BOT_HASH, first_name="DocEndo", username="docendo_bot")]
        if isinstance(req, functions.updates.GetDifferenceRequest):
            return types.updates.DifferenceEmpty(date=now, seq=10)
        if isinstance(req, functions.updates.GetChannelDifferenceRequest):
            return types.updates.ChannelDifferenceEmpty(pts=257736, final=True)
        raise AssertionError(f"Unexpected request: {req!r}")

    client = TelegramClient(session_path, 12345, "hash", catch_up=True)
    _wire_mock_transport(client, fake_call)
    await client.connect()
    try:
        for _ in range(10):
            if any(isinstance(r, functions.updates.GetDifferenceRequest) for r in seen_requests):
                break
            await asyncio.sleep(0.02)

        assert any(isinstance(r, functions.updates.GetDifferenceRequest) for r in seen_requests)
        assert not any(isinstance(r, functions.updates.GetChannelDifferenceRequest) for r in seen_requests)
        assert NO_UPDATES_TIMEOUT == 900

        # Triggering channel diff explicitly (or via UpdateChannelTooLong) immediately fetches GetChannelDifference
        client._message_box.try_begin_get_diff(CHANNEL_ID, "explicit startup channel catchup")
        await client._updates_queue.put(types.UpdatesTooLong())
        for _ in range(15):
            if any(isinstance(r, functions.updates.GetChannelDifferenceRequest) for r in seen_requests):
                break
            await asyncio.sleep(0.02)

        assert any(isinstance(r, functions.updates.GetChannelDifferenceRequest) and r.pts == 257736 for r in seen_requests)
    finally:
        client._updates_handle.cancel()
        client._keepalive_handle.cancel()
        await asyncio.gather(client._updates_handle, client._keepalive_handle, return_exceptions=True)
        client.session.close()


@pytest.mark.asyncio
async def test_messagebox_drops_messages_on_too_long_responses():
    """
    Telethon 1.42 MessageBox intentionally returns ([], [], []) on DifferenceTooLong
    and ChannelDifferenceTooLong (even though ChannelDifferenceTooLong carries latest messages).
    """
    log = MagicMock()
    mb = MessageBox(log)
    now_ts = int(datetime.datetime(2026, 12, 6, 22, 0, 0, tzinfo=datetime.timezone.utc).timestamp())
    mb.load(SessionState(0, 0, False, 100, 500, now_ts, 10, None), [ChannelState(CHANNEL_ID, 257736)])
    cache = MagicMock(self_bot=True)
    cache.get.return_value = Entity(EntityType.CHANNEL, CHANNEL_ID, CHANNEL_HASH)

    # 1) DifferenceTooLong
    mb.try_begin_get_diff(ENTRY_ACCOUNT, "test")
    updates, users, chats = mb.apply_difference(types.updates.DifferenceTooLong(pts=999), cache)
    assert updates == [] and users == [] and chats == []
    assert mb.map[ENTRY_ACCOUNT].pts == 999

    # 2) ChannelDifferenceTooLong
    mb.try_begin_get_diff(CHANNEL_ID, "test")
    req = mb.get_channel_difference(cache)
    now = datetime.datetime(2026, 12, 6, 22, 30, 0, tzinfo=datetime.timezone.utc)
    dialog = types.Dialog(
        peer=types.PeerChannel(CHANNEL_ID),
        top_message=9999,
        read_inbox_max_id=0,
        read_outbox_max_id=0,
        unread_count=5,
        unread_mentions_count=0,
        unread_reactions_count=0,
        notify_settings=types.PeerNotifySettings(),
        pts=258000,
    )
    msg = types.Message(id=9999, peer_id=types.PeerChannel(CHANNEL_ID), date=now, message="recent msg inside TooLong")
    updates, users, chats = mb.apply_channel_difference(
        req,
        types.updates.ChannelDifferenceTooLong(dialog=dialog, messages=[msg], chats=[], users=[], final=True),
        cache,
    )
    assert updates == []
    assert mb.map[CHANNEL_ID].pts == 258000
