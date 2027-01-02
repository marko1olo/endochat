"""
Регрессионные тесты загрузки и догона офлайн-сообщений (Telethon catch_up=True,
startup gate, снятие конфликта bot/user сессий, бот-зонд пропусков группы,
ловушка двойного рестарта pre_hb, персистентная дедупликация ЛС и группы).

Запуск: python tests/test_offline_catchup.py
"""
import asyncio
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

_TMPDIR = tempfile.mkdtemp(prefix="stomchat_offline_catchup_")
os.environ["STOMCHAT_LOG_PATH"] = os.path.join(_TMPDIR, "test_offline_catchup.log")

import config  # noqa: E402

config.DB_PATH = os.path.join(_TMPDIR, "catchup_test.db")
TEST_CHAT_ID = -1001820467444
config.SOURCE_CHAT_ID = TEST_CHAT_ID

import runtime_guard  # noqa: E402

runtime_guard.HEARTBEAT_PATH = os.path.join(_TMPDIR, "hb.json")
runtime_guard.SUMMARY_STATUS_PATH = os.path.join(_TMPDIR, "status.json")
runtime_guard.WATCHDOG_DUMP_PATH = os.path.join(_TMPDIR, "dump.txt")
runtime_guard.STARTUP_STATE_PATH = os.path.join(_TMPDIR, "startup_state.json")
runtime_guard.get_startup_connect_wait = lambda: 0.0
runtime_guard.start_watchdog = lambda *a, **k: None
runtime_guard.stop_watchdog = lambda *a, **k: None

import assistant  # noqa: E402

assistant.STATE_PATH = os.path.join(_TMPDIR, "assistant_state.json")
assistant.STATE_TMP_PATH = assistant.STATE_PATH + ".tmp"
assistant.STATE_BAK_PATH = assistant.STATE_PATH + ".bak"

import database  # noqa: E402
import main  # noqa: E402
import user_memory  # noqa: E402
from telethon.tl import types  # noqa: E402

user_memory.process_group_memory_daemon_batch = AsyncMock(return_value=None)

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  [{'OK  ' if cond else 'FAIL'}] {name}" + (f" -- {detail}" if detail and not cond else ""))


def make_tg_message(msg_id, chat_id, text="", sender_id=555, msg_date=None, reply_to_msg_id=None, is_voice=False, is_photo=False):
    peer = types.PeerChannel(abs(chat_id) - 1000000000000) if str(chat_id).startswith("-100") else types.PeerUser(chat_id)
    media = None
    if is_voice:
        doc = types.Document(
            id=msg_id + 100, access_hash=1, file_reference=b"",
            date=msg_date or datetime.now(timezone.utc),
            mime_type="audio/ogg", size=1024, dc_id=2,
            attributes=[types.DocumentAttributeAudio(duration=5, voice=True)],
        )
        media = types.MessageMediaDocument(document=doc)
    elif is_photo:
        media = types.MessageMediaPhoto(photo=types.Photo(
            id=msg_id + 200, access_hash=2, file_reference=b"",
            date=msg_date or datetime.now(timezone.utc),
            sizes=[], dc_id=2, has_stickers=False,
        ))
    reply_to = types.MessageReplyHeader(reply_to_msg_id=reply_to_msg_id) if reply_to_msg_id else None
    msg = types.Message(
        id=msg_id,
        peer_id=peer,
        from_id=types.PeerUser(sender_id),
        message=text,
        date=msg_date or datetime.now(timezone.utc),
        media=media,
        reply_to=reply_to,
    )

    async def _get_sender():
        s = MagicMock()
        s.id = sender_id
        s.first_name = "Иван"
        s.last_name = "Петров"
        s.username = "ipetrov"
        s.bot = False
        del s.title
        return s

    msg.get_sender = _get_sender
    return msg


class FakeMessageBox:
    def __init__(self, channel_id):
        self.map = {channel_id: MagicMock(pts=100)}
        self.getting_diff_for = set()
        self.scheduled = []

    def try_begin_get_diff(self, entry, reason):
        self.scheduled.append((entry, reason))
        self.getting_diff_for.add(entry)


class FakeEntityCache:
    def __init__(self):
        self.self_id = 9143871669
        self.self_bot = None
        self.access_hash = None
        self.entries = []

    def set_self_user(self, uid, is_bot, access_hash):
        self.self_id = uid
        self.self_bot = is_bot
        self.access_hash = access_hash

    def put(self, entity):
        self.entries.append(entity)


async def run_all():
    await database.init_db()

    print("\n[1] Конфигурация Telethon catch_up=True на bot_client")
    check("bot_client создан с _catch_up=True", getattr(main.bot_client, "_catch_up", False) is True)
    check("client не тащит старую сессию через _catch_up=True", getattr(main.client, "_catch_up", False) is False)

    print("\n[2] Startup gate: хендлеры ждут инициализацию BOT_ID/BOT_USERNAME")
    saved_ready = main._STARTUP_READY_EVENT
    saved_runtime = main._BOT_RUNTIME_ACTIVE
    saved_bot_id = assistant.BOT_ID
    saved_bot_uname = assistant.BOT_USERNAME
    try:
        main._STARTUP_READY_EVENT = asyncio.Event()
        main._BOT_RUNTIME_ACTIVE = True
        assistant.BOT_ID = None
        assistant.BOT_USERNAME = None

        observed_bot_id = []
        orig_pm = assistant.handle_private_message

        async def spy_pm(cli, ev):
            observed_bot_id.append((assistant.BOT_ID, assistant.BOT_USERNAME))

        assistant.handle_private_message = spy_pm
        pm_ev = MagicMock()
        pm_ev.chat_id = 777001
        pm_ev.message = make_tg_message(101, 777001, "/start", sender_id=777001, msg_date=datetime.now(timezone.utc))

        task = asyncio.create_task(main.handle_private_message(pm_ev))
        await asyncio.sleep(0.05)
        check("до открытия гейта хендлер ждёт и не запускает assistant", observed_bot_id == [])

        assistant.BOT_ID = 8775535374
        assistant.BOT_USERNAME = "endohelp_bot"
        main._STARTUP_READY_EVENT.set()
        await asyncio.wait_for(task, timeout=2.0)
        await asyncio.sleep(0.05)
        check("после открытия гейта хендлер видит актуальный BOT_ID и BOT_USERNAME",
              observed_bot_id == [(8775535374, "endohelp_bot")], f"got {observed_bot_id}")
    finally:
        assistant.handle_private_message = orig_pm
        main._STARTUP_READY_EVENT = saved_ready
        main._BOT_RUNTIME_ACTIVE = saved_runtime
        assistant.BOT_ID = saved_bot_id
        assistant.BOT_USERNAME = saved_bot_uname

    print("\n[3] Telethon 1.42: self_bot и принудительный try_begin_get_diff(channel_id)")
    channel_id = abs(TEST_CHAT_ID) - 1000000000000
    fake_tg_bot = MagicMock(spec=main.TelegramClient)
    fake_tg_bot._message_box = FakeMessageBox(channel_id)
    fake_tg_bot._mb_entity_cache = FakeEntityCache()
    fake_tg_bot._updates_queue = asyncio.Queue()
    fake_tg_bot._event_handler_tasks = set()
    fake_tg_bot.session = MagicMock()
    fake_tg_bot._save_states_and_entities = AsyncMock(return_value=None)
    fake_tg_bot.get_input_entity = AsyncMock(return_value=types.InputPeerChannel(channel_id=channel_id, access_hash=123456))

    async def fake_catch_up():
        fake_tg_bot._message_box.getting_diff_for.clear()

    fake_tg_bot.catch_up = fake_catch_up
    await main._trigger_and_wait_telethon_catch_up(fake_tg_bot, timeout_seconds=2.0)
    check("try_begin_get_diff вызван именно для watched channel_id",
          any(entry == channel_id for entry, _ in fake_tg_bot._message_box.scheduled),
          f"scheduled={fake_tg_bot._message_box.scheduled}")
    check("access_hash канала сохранён в _mb_entity_cache",
          any(getattr(e, "id", None) == channel_id and getattr(e, "hash", None) == 123456 for e in fake_tg_bot._mb_entity_cache.entries))
    check("сессия Telethon сброшена на диск после catch_up",
          fake_tg_bot._save_states_and_entities.await_count >= 1)

    print("\n[4] Конфликт двух бот-сессий отключает дубль client и использует bot_client")
    real_client, real_bot = main.client, main.bot_client
    real_init_asst = assistant.init_assistant
    real_sync_hist = main.sync_history
    real_rec_media = main.recover_pending_media_analysis
    real_sync_rec = main.sync_recent_messages
    real_sched = main.scheduler_task
    real_ping = main.pm_ping_scheduler_task
    real_outbox = main.outbox_worker_task
    real_telem = main.runtime_telemetry_task
    real_swd = main.summary_watchdog_task
    real_hwd = main.health_watchdog_task
    real_mrec = main.media_recovery_task
    real_gmem = user_memory.group_memory_daemon_loop
    try:
        dup_user_cli = MagicMock(spec=main.TelegramClient)
        dup_user_cli.connect = AsyncMock(return_value=None)
        dup_user_cli.is_user_authorized = AsyncMock(return_value=True)
        dup_user_cli.start = AsyncMock(return_value=None)
        dup_user_cli.disconnect = AsyncMock(return_value=None)
        dup_user_cli.is_connected = MagicMock(return_value=True)
        dup_user_cli.get_me = AsyncMock(return_value=MagicMock(id=9143871669, bot=True, username="docendo_bot"))
        dup_user_cli.run_until_disconnected = AsyncMock(return_value=None)

        auth_bot_cli = MagicMock(spec=main.TelegramClient)
        auth_bot_cli.start = AsyncMock(return_value=None)
        auth_bot_cli.disconnect = AsyncMock(return_value=None)
        auth_bot_cli.is_connected = MagicMock(return_value=True)
        auth_bot_cli.get_me = AsyncMock(return_value=MagicMock(id=8775535374, bot=True, username="endohelp_bot", access_hash=999))
        auth_bot_cli._mb_entity_cache = FakeEntityCache()
        auth_bot_cli._message_box = FakeMessageBox(channel_id)
        auth_bot_cli._message_box.getting_diff_for.clear()
        auth_bot_cli._updates_queue = asyncio.Queue()
        auth_bot_cli._event_handler_tasks = set()
        auth_bot_cli.get_input_entity = AsyncMock(return_value=types.InputPeerChannel(channel_id=channel_id, access_hash=555))
        auth_bot_cli.catch_up = AsyncMock(return_value=None)
        auth_bot_cli._save_states_and_entities = AsyncMock(return_value=None)
        auth_bot_cli.session = MagicMock()
        auth_bot_cli.run_until_disconnected = AsyncMock(return_value=None)

        main.client = dup_user_cli
        main.bot_client = auth_bot_cli

        async def stub_init_asst(b):
            assistant.BOT_ID = 8775535374
            assistant.BOT_USERNAME = "endohelp_bot"

        assistant.init_assistant = stub_init_asst
        main.sync_history = AsyncMock(return_value=None)
        main.recover_pending_media_analysis = AsyncMock(return_value=0)
        main.sync_recent_messages = AsyncMock(return_value=0)
        main.scheduler_task = AsyncMock(return_value=None)
        main.pm_ping_scheduler_task = AsyncMock(return_value=None)
        main.outbox_worker_task = AsyncMock(return_value=None)
        main.runtime_telemetry_task = AsyncMock(return_value=None)
        main.summary_watchdog_task = AsyncMock(return_value=None)
        main.health_watchdog_task = AsyncMock(return_value=None)
        main.media_recovery_task = AsyncMock(return_value=None)
        user_memory.group_memory_daemon_loop = AsyncMock(return_value=None)

        await main.start_bot()

        check("бот-дубль client отключён в start_bot", dup_user_cli.disconnect.await_count >= 1)
        check("user_runner НЕ запускался для бот-дубля", dup_user_cli.run_until_disconnected.await_count == 0)
        check("bot_runner запущен", auth_bot_cli.run_until_disconnected.await_count == 1)
        check("self_bot принудительно выставлен True в _mb_entity_cache",
              auth_bot_cli._mb_entity_cache.self_bot is True and auth_bot_cli._mb_entity_cache.self_id == 8775535374)
        check("MY_ID резолвится из bot_client, а не чужого client", main.MY_ID == 8775535374, f"MY_ID={main.MY_ID}")
    finally:
        main.client, main.bot_client = real_client, real_bot
        assistant.init_assistant = real_init_asst
        main.sync_history = real_sync_hist
        main.recover_pending_media_analysis = real_rec_media
        main.sync_recent_messages = real_sync_rec
        main.scheduler_task = real_sched
        main.pm_ping_scheduler_task = real_ping
        main.outbox_worker_task = real_outbox
        main.runtime_telemetry_task = real_telem
        main.summary_watchdog_task = real_swd
        main.health_watchdog_task = real_hwd
        main.media_recovery_task = real_mrec
        user_memory.group_memory_daemon_loop = real_gmem
        main._CLIENT_IS_BOT_DUPLICATE = False

    print("\n[5] Бот-зонд sync_history и recover_pending_media_analysis работают в режиме бота")
    # База имеет last_id = 1000
    base_dt = datetime.now(timezone.utc) - timedelta(hours=3)
    await database.save_message(1000, 111, "Доктор А", "doca", "Базовое сообщение", base_dt)

    m1 = make_tg_message(1001, TEST_CHAT_ID, "Коллега без тега", sender_id=222, msg_date=base_dt + timedelta(minutes=10))
    m2 = make_tg_message(1002, TEST_CHAT_ID, "@endohelp_bot подскажи по гипохлориту", sender_id=222, msg_date=base_dt + timedelta(minutes=20))
    m3 = make_tg_message(1003, TEST_CHAT_ID, "снимок к кейсу", sender_id=222, msg_date=base_dt + timedelta(minutes=25), is_photo=True)

    probe_bot = MagicMock()

    async def fake_bot_get_messages(chat, ids=None, **kw):
        if not ids:
            return []
        by_id = {1001: m1, 1002: m2, 1003: m3}
        return [by_id.get(i) for i in ids]

    probe_bot.get_messages = fake_bot_get_messages
    probe_user = MagicMock()
    probe_user.get_me = AsyncMock(return_value=MagicMock(id=999, bot=True))

    real_cli, real_bc, real_smw, real_q = main.client, main.bot_client, main.start_media_analysis_workers, main._media_queue
    main.client = probe_user
    main.bot_client = probe_bot
    main.start_media_analysis_workers = lambda: None
    main._media_queue = asyncio.Queue(maxsize=32)
    main._QUEUED_MEDIA_IDS.clear()
    try:
        await main.sync_history()
        row_1001 = await database.get_text_by_id(1001)
        row_1002 = await database.get_text_by_id(1002)
        row_1003 = await database.get_text_by_id(1003)
        check("бот-зонд сохранил пропущенное сообщение 1001", row_1001 is not None)
        check("бот-зонд сохранил пропущенное обращение 1002", row_1002 is not None)
        check("бот-зонд сохранил и поставил фото 1003 в очередь", row_1003 is not None and 1003 in main._QUEUED_MEDIA_IDS)
        check("REPLIED_MSG_IDS не отравлен последним сообщением (1002/1003 свободны для ответа)",
              1002 not in assistant.REPLIED_MSG_IDS)

        # Проверяем recover_pending_media_analysis при client.bot=True
        await database.save_message(1004, 222, "Доктор Б", "docb", "ещё фото", base_dt + timedelta(minutes=30), has_media=True, media_type="photo")
        m4 = make_tg_message(1004, TEST_CHAT_ID, "ещё фото", sender_id=222, is_photo=True)
        async def fake_bot_get_messages2(chat, ids=None, **kw):
            return [m4 if i == 1004 else None for i in (ids or [])]
        probe_bot.get_messages = fake_bot_get_messages2
        queued_rec = await main.recover_pending_media_analysis()
        check("recover_pending_media_analysis работает через bot_client при client.bot=True",
              queued_rec == 1 and 1004 in main._QUEUED_MEDIA_IDS, f"queued={queued_rec}")
    finally:
        main.client, main.bot_client, main.start_media_analysis_workers, main._media_queue = real_cli, real_bc, real_smw, real_q

    print("\n[6] Ловушка двойного рестарта pre_hb + доотвечает на пропущенное обращение")
    # Сценарий:
    # - Подтверждённая здоровая метка в БД была 13 часов назад
    # - Запись bot_heartbeat.json перезаписана первым неудачным стартом ('start_bot' 20 сек назад)
    # - В группе 6 часов назад было обращение @endohelp_bot (msg_id=1002)
    now_utc = datetime.now(timezone.utc)
    thirteen_h_ago = (now_utc - timedelta(hours=13)).isoformat(timespec="seconds")
    await database.set_sync_state("last_healthy_online_utc", thirteen_h_ago)

    hb_payload = {"utc": (now_utc - timedelta(seconds=20)).isoformat(timespec="seconds"), "pid": 1, "reason": "start_bot"}
    with open(runtime_guard.HEARTBEAT_PATH, "w", encoding="utf-8") as f:
        json.dump(hb_payload, f)
    orig_pre_hb = runtime_guard.get_pre_startup_heartbeat_utc
    runtime_guard.get_pre_startup_heartbeat_utc = lambda: now_utc - timedelta(seconds=20)

    # Обновим дату msg_id=1002 чтобы она была 6 часов назад (внутри 13ч, но СТАРШЕ 20сек!)
    six_h_ago_str = (now_utc - timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S")
    with sqlite3.connect(config.DB_PATH) as conn:
        conn.execute("UPDATE messages SET date = ? WHERE msg_id = 1002", (six_h_ago_str,))
        conn.commit()

    caught_asks = []
    orig_ask = assistant.handle_group_direct_ask
    orig_asst_bot_id = assistant.BOT_ID
    orig_asst_bot_un = assistant.BOT_USERNAME
    assistant.BOT_ID = 8775535374
    assistant.BOT_USERNAME = "endohelp_bot"

    async def spy_direct_ask(cli, ev, q):
        caught_asks.append((ev.message.id, q))
        assistant.REPLIED_MSG_IDS[ev.message.id] = True

    assistant.handle_group_direct_ask = spy_direct_ask
    assistant.REPLIED_MSG_IDS.pop(1002, None)
    main._PROCESSED_KEYS_SET.clear()

    real_cli, real_bc = main.client, main.bot_client
    mock_bot = MagicMock()
    mock_bot.get_messages = AsyncMock(return_value=m2)
    mock_user = MagicMock()
    mock_user.get_me = AsyncMock(return_value=MagicMock(id=999, bot=True))
    mock_user.get_messages = AsyncMock(side_effect=AssertionError("must use bot_client when user client is bot"))
    main.client = mock_user
    main.bot_client = mock_bot
    try:
        replied_cnt = await main.sync_recent_messages(mock_bot)
        check("при двойном рестарте 'start_bot' heartbeat не схлопывает 13ч окно офлайна",
              replied_cnt == 1 and caught_asks and caught_asks[0][0] == 1002,
              f"replied_cnt={replied_cnt} caught_asks={caught_asks}")
    finally:
        runtime_guard.get_pre_startup_heartbeat_utc = orig_pre_hb
        assistant.handle_group_direct_ask = orig_ask
        assistant.BOT_ID = orig_asst_bot_id
        assistant.BOT_USERNAME = orig_asst_bot_un
        main.client, main.bot_client = real_cli, real_bc

    print("\n[7] Персистентная дедупликация ЛС и группы после перезапуска (<=60с окно update_state)")
    saved_rt = main._BOT_RUNTIME_ACTIVE
    saved_gate = main._STARTUP_READY_EVENT
    orig_pm_handler = assistant.handle_private_message
    pm_calls = []

    async def spy_pm_ok(cli, ev):
        pm_calls.append(ev.message.id)

    assistant.handle_private_message = spy_pm_ok
    main._BOT_RUNTIME_ACTIVE = True
    main._STARTUP_READY_EVENT = None
    try:
        pm_901 = make_tg_message(901, 888001, "/help", sender_id=888001, msg_date=datetime.now(timezone.utc))
        ev_901 = MagicMock()
        ev_901.chat_id = 888001
        ev_901.message = pm_901

        await main.handle_private_message(ev_901)
        await asyncio.sleep(0.1)
        check("первая доставка ЛС 901 выполнена", pm_calls == [901], f"got {pm_calls}")

        # Эмулируем рестарт: очищаем in-memory кэш, таблица processed_tg_updates в SQLite остаётся!
        main._PROCESSED_PM_SET.clear()
        main._PROCESSED_PM_ORDER.clear()
        await main.handle_private_message(ev_901)
        await asyncio.sleep(0.1)
        check("повторная доставка ЛС 901 после рестарта подавлена персистентной БД",
              pm_calls == [901], f"got {pm_calls}")

        # Проверка отсева протухшего ЛС (>24ч)
        stale_pm = make_tg_message(902, 888001, "/help", sender_id=888001,
                                   msg_date=datetime.now(timezone.utc) - timedelta(hours=30))
        ev_902 = MagicMock()
        ev_902.chat_id = 888001
        ev_902.message = stale_pm
        await main.handle_private_message(ev_902)
        await asyncio.sleep(0.05)
        check("просроченное ЛС (>24ч) при офлайн-догоне не спамит", pm_calls == [901], f"got {pm_calls}")

        # Персистентная дедупликация группы
        g_msg = make_tg_message(2005, TEST_CHAT_ID, "Обычное сообщение врача", sender_id=333, msg_date=datetime.now(timezone.utc))
        g_ev = main.TelethonEventAdapter(g_msg)
        g_ev._client = main.bot_client
        # Зададим sender вручную через chat/sender
        async def _gs():
            s = MagicMock(); s.first_name = "Доктор"; s.last_name = ""; s.username = "doc"; s.bot = False
            del s.title
            return s
        g_ev.get_sender = _gs
        await main.handle_new_message(g_ev)
        already = await database.is_tg_update_processed(TEST_CHAT_ID, 2005, kind="group_ingest")
        check("групповое сообщение 2005 отмечено в processed_tg_updates", already is True)
    finally:
        main._BOT_RUNTIME_ACTIVE = saved_rt
        main._STARTUP_READY_EVENT = saved_gate
        assistant.handle_private_message = orig_pm_handler

    print("\n[8] Офлайн-сообщения при catch_up не спамят зеркало/лайфлайн и буферят голосовые")
    saved_rt = main._BOT_RUNTIME_ACTIVE
    saved_cu = main._STARTUP_CATCHUP_ACTIVE
    main._BOT_RUNTIME_ACTIVE = True
    main._STARTUP_CATCHUP_ACTIVE = True
    main._CAUGHT_UP_OFFLINE_VOICES.clear()
    main._CAUGHT_UP_OFFLINE_VOICE_IDS.clear()
    main._PROCESSED_KEYS_SET.clear()
    try:
        old_voice = make_tg_message(
            3001, TEST_CHAT_ID, "", sender_id=444,
            msg_date=datetime.now(timezone.utc) - timedelta(minutes=30),
            is_voice=True,
        )
        v_ev = main.TelethonEventAdapter(old_voice)
        await main.handle_new_message(v_ev)
        saved_v = await database.get_text_by_id(3001)
        check("офлайн-голосовое 3001 сохранено в БД", saved_v is not None)
        check("офлайн-голосовое 3001 буферизовано для transcribe_voice_backlog",
              3001 in main._CAUGHT_UP_OFFLINE_VOICE_IDS)
    finally:
        main._BOT_RUNTIME_ACTIVE = saved_rt
        main._STARTUP_CATCHUP_ACTIVE = saved_cu
        main._CAUGHT_UP_OFFLINE_VOICES.clear()
        main._CAUGHT_UP_OFFLINE_VOICE_IDS.clear()

    print("\n[9] Защита от дубля client в handle_new_message и обычный ЛС-бандл при догоне")
    saved_rt = main._BOT_RUNTIME_ACTIVE
    saved_dup = main._CLIENT_IS_BOT_DUPLICATE
    saved_gate = main._STARTUP_READY_EVENT
    orig_pm_handler = assistant.handle_private_message
    orig_pm_bundle = assistant.handle_private_message_bundle
    pm_txt_calls = []

    async def spy_pm_txt(cli, ev):
        pm_txt_calls.append(("single", ev.message.id, ev.message.message))

    async def spy_pm_bundle(cli, evs):
        pm_txt_calls.append(("bundle", [e.message.id for e in evs]))

    assistant.handle_private_message = spy_pm_txt
    assistant.handle_private_message_bundle = spy_pm_bundle
    main._BOT_RUNTIME_ACTIVE = True
    main._CLIENT_IS_BOT_DUPLICATE = True
    main._STARTUP_READY_EVENT = None
    main._PROCESSED_KEYS_SET.clear()
    try:
        # Сообщение пришло через отключённый дубль client -> должно быть проигнорировано
        dup_msg = make_tg_message(4001, TEST_CHAT_ID, "Дубль от client", sender_id=444)
        dup_ev = main.TelethonEventAdapter(dup_msg)
        dup_ev.client = main.client
        await main.handle_new_message(dup_ev)
        check("событие от дубля client отброшено при _CLIENT_IS_BOT_DUPLICATE=True",
              (await database.get_text_by_id(4001)) is None)

        # Два обычных ЛС (фото + текст) от врача во время офлайна склеиваются через run_burst_worker
        pm_903 = make_tg_message(903, 888002, "Посмотри снимок", sender_id=888002, msg_date=datetime.now(timezone.utc) - timedelta(minutes=20))
        pm_904 = make_tg_message(904, 888002, "", sender_id=888002, msg_date=datetime.now(timezone.utc) - timedelta(minutes=20), is_photo=True)
        ev_903 = MagicMock(); ev_903.chat_id = 888002; ev_903.message = pm_903
        ev_904 = MagicMock(); ev_904.chat_id = 888002; ev_904.message = pm_904
        await main.handle_private_message(ev_903)
        await main.handle_private_message(ev_904)
        # Для фото без подписи quiet_target увеличен до 8.0с (до 15.0с max); ждём события, а не 4.2с.
        for _ in range(120):
            if any(c[0] == "bundle" and c[1] == [903, 904] for c in pm_txt_calls):
                break
            await asyncio.sleep(0.1)
        check("офлайн-пачка ЛС (текст+фото) склеена и обработана",
              any(c[0] == "bundle" and c[1] == [903, 904] for c in pm_txt_calls),
              f"got {pm_txt_calls}")
        check("оба сообщения пачки отмечены в processed_tg_updates",
              await database.is_tg_update_processed(888002, 903, kind="pm")
              and await database.is_tg_update_processed(888002, 904, kind="pm"))
    finally:
        main._BOT_RUNTIME_ACTIVE = saved_rt
        main._CLIENT_IS_BOT_DUPLICATE = saved_dup
        main._STARTUP_READY_EVENT = saved_gate
        assistant.handle_private_message = orig_pm_handler
        assistant.handle_private_message_bundle = orig_pm_bundle


try:
    asyncio.run(run_all())
finally:
    try:
        database._DB_EXECUTOR.shutdown(wait=True)
    except Exception:
        pass
    shutil.rmtree(_TMPDIR, ignore_errors=True)

print(f"\n{'='*62}\nPASSED: {len(PASS)}   FAILED: {len(FAIL)}")
if FAIL:
    print("Провалено: " + ", ".join(FAIL))
sys.exit(1 if FAIL else 0)
