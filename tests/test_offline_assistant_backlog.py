import asyncio
from datetime import datetime, timedelta, timezone
import os
import sys
import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import assistant
import config
import group_pm_linker
import reaction_engine


def _utc_ago(**kwargs) -> datetime:
    return datetime.now(timezone.utc) - timedelta(**kwargs)


def _make_event(chat_id: int, msg_id: int, text: str, sender_id: int = 1001, dt: datetime = None,
                reply_to_msg_id: int = None, photo=None):
    ev = MagicMock()
    ev.chat_id = chat_id
    ev.sender_id = sender_id
    ev.id = msg_id
    ev.text = text
    ev.is_group = chat_id < 0
    ev.is_private = chat_id > 0
    ev.reply_to_msg_id = reply_to_msg_id
    ev.date = dt
    ev._sender = MagicMock(id=sender_id, bot=False, first_name="Доктор", username="doc_test")
    ev.get_sender = AsyncMock(return_value=ev._sender)
    ev.reply = AsyncMock(return_value=MagicMock(id=msg_id + 10000))

    msg = MagicMock()
    msg.id = msg_id
    msg.chat_id = chat_id
    msg.sender_id = sender_id
    msg.message = text
    msg.text = text
    msg.date = dt
    msg.reply_to_msg_id = reply_to_msg_id
    msg.reply_to = MagicMock(reply_to_msg_id=reply_to_msg_id) if reply_to_msg_id else None
    msg.photo = photo
    msg.video = None
    msg.voice = None
    msg.audio = None
    msg.video_note = None
    msg.document = None
    msg.media = photo
    ev.message = msg
    return ev


@pytest.fixture
def isolated_state(tmp_path, monkeypatch):
    state_file = tmp_path / "assistant_state.json"
    db_file = tmp_path / "offline_backlog_test.db"
    monkeypatch.setattr(config, "DB_PATH", str(db_file))
    asyncio.run(assistant.database.init_db())
    monkeypatch.setattr(assistant, "STATE_PATH", str(state_file))
    monkeypatch.setattr(assistant, "STATE_TMP_PATH", str(state_file) + ".tmp")
    monkeypatch.setattr(assistant, "STATE_BAK_PATH", str(state_file) + ".bak")
    monkeypatch.setattr(assistant, "REPLIED_MSG_IDS", assistant.TTLCache(maxsize=50000, ttl=604800))
    monkeypatch.setattr(assistant, "USER_COOLDOWNS", assistant.TTLCache(maxsize=10000, ttl=86400))
    monkeypatch.setattr(assistant, "AUTHOR_GROUP_REPLY_COOLDOWNS", assistant.TTLCache(maxsize=5000, ttl=600))
    monkeypatch.setattr(assistant, "_IN_FLIGHT_GROUP_REPLIES", set())
    monkeypatch.setattr(assistant, "_ACTIVE_DIALOGUE_THREADS", set())
    return state_file


def test_offline_pm_ages_5m_30m_2h_12h_and_persistent_dedup(isolated_state, monkeypatch):
    async def _run():
        sent_messages = []

        async def fake_send_chunks(bot_client, chat_id, text, buttons=None, parse_mode="html"):
            sent_messages.append((chat_id, text))
            return types.SimpleNamespace(ok=True, id=len(sent_messages) + 5000)

        bot_client = MagicMock()
        bot_client.get_me = AsyncMock(return_value=types.SimpleNamespace(id=999001, username="endohelp_bot"))
        bot_client.send_message = AsyncMock(return_value=types.SimpleNamespace(id=5555))
        bot_client.delete_messages = AsyncMock()
        bot_client.action = MagicMock(return_value=MagicMock(__aenter__=AsyncMock(), __aexit__=AsyncMock()))

        monkeypatch.setattr(assistant, "BOT_ID", None)
        monkeypatch.setattr(assistant, "BOT_USERNAME", None)
        monkeypatch.setattr(assistant, "send_message_chunks_async", fake_send_chunks)
        monkeypatch.setattr(assistant, "generate_gemini_text_async", AsyncMock(return_value=(types.SimpleNamespace(text="Протокол: NaOCl 3%."), None)))
        monkeypatch.setattr(assistant, "check_response_quality", AsyncMock(return_value=(True, "ok")))
        monkeypatch.setattr(assistant, "search_knowledge_corpus", AsyncMock(return_value=("", "")))
        monkeypatch.setattr(assistant, "_safe_search_knowledge_corpus", AsyncMock(return_value=("", "")))
        monkeypatch.setattr(assistant, "query_db_async", AsyncMock(return_value=[]))
        monkeypatch.setattr(assistant.database, "save_pm_message", AsyncMock(return_value=1))
        if hasattr(assistant.database, "get_pm_messages"):
            monkeypatch.setattr(assistant.database, "get_pm_messages", AsyncMock(return_value=[]))
        monkeypatch.setattr(assistant.database, "get_user_profile", AsyncMock(return_value={"selected_style": "colleague_friendly"}))
        monkeypatch.setattr(assistant.database, "get_user_interactive_state", AsyncMock(return_value=None))
        monkeypatch.setattr(assistant.user_memory, "get_clinician_memory", AsyncMock(return_value={}))
        monkeypatch.setattr(assistant.user_memory, "format_clinician_memory_prompt", MagicMock(return_value=""))

        chat_id = 424242
        ages = [("msg_5m", 5), ("msg_30m", 30), ("msg_2h", 120), ("msg_12h", 720)]
        events = []
        for idx, (label, mins) in enumerate(ages, start=101):
            ev = _make_event(chat_id, idx, f"Какой протокол ирригации при периодонтите {label}?", sender_id=chat_id, dt=_utc_ago(minutes=mins))
            events.append(ev)
            await assistant.handle_private_message(bot_client, ev)

        assert len(sent_messages) == 4, f"Expected all 4 offline PMs answered, got {len(sent_messages)}"
        assert assistant.BOT_ID == 999001

        # Simulate process restart: clear RAM caches, rotate boot id, replay msg 103 (2h old) via catch_up
        assistant.REPLIED_MSG_IDS.clear()
        assistant.USER_COOLDOWNS.clear()
        monkeypatch.setattr(assistant, "_PROCESS_BOOT_ID", "restarted_boot_id")

        replay_ev = _make_event(chat_id, 103, events[2].message.message, sender_id=chat_id, dt=events[2].message.date)
        await assistant.handle_private_message(bot_client, replay_ev)
        assert len(sent_messages) == 4, "Duplicate catch_up PM after restart must be suppressed"

        # New offline PM after restart is still processed
        new_ev = _make_event(chat_id, 105, "Какая концентрация ЭДТА?", sender_id=chat_id, dt=_utc_ago(hours=3))
        await assistant.handle_private_message(bot_client, new_ev)
        assert len(sent_messages) == 5

    asyncio.run(_run())


def test_offline_pm_bundle_splits_separate_turns_and_dedups(isolated_state, monkeypatch):
    async def _run():
        processed_calls = []

        async def fake_handle_pm(bot_client, ev):
            processed_calls.append((ev.message.id, ev.message.message, bool(getattr(ev, "_album_events", None))))
            assistant._mark_replied_pm_persistent(ev.chat_id, ev.message.id, ev.message.message, ev)
            for b_mid, b_txt, b_ev in getattr(ev, "_pm_bundle_items", []):
                assistant._mark_replied_pm_persistent(ev.chat_id, b_mid, b_txt, b_ev)

        monkeypatch.setattr(assistant, "handle_private_message", fake_handle_pm)

        chat_id = 777111
        ev_cmd = _make_event(chat_id, 201, "/calc артикаин 4% 70 кг", sender_id=chat_id, dt=_utc_ago(hours=4))
        ev_q1 = _make_event(chat_id, 202, "Посмотрите снимок 36 зуба", sender_id=chat_id, dt=_utc_ago(hours=2), photo=MagicMock())
        ev_q2 = _make_event(chat_id, 203, "Боль при накусывании", sender_id=chat_id, dt=_utc_ago(hours=2) + timedelta(seconds=3))

        await assistant.handle_private_message_bundle(MagicMock(), [ev_cmd, ev_q1, ev_q2])

        assert len(processed_calls) == 2, f"Expected /calc and 2h-later clinical burst split into 2 turns: {processed_calls}"
        assert processed_calls[0][1].startswith("/calc")
        assert "Посмотрите снимок 36 зуба" in processed_calls[1][1]
        assert "Боль при накусывании" in processed_calls[1][1]

        # Re-delivering the exact same burst via catch_up must yield 0 new calls
        processed_calls.clear()
        ev_cmd_dup = _make_event(chat_id, 201, "/calc артикаин 4% 70 кг", sender_id=chat_id, dt=ev_cmd.message.date)
        ev_q1_dup = _make_event(chat_id, 202, "Посмотрите снимок 36 зуба", sender_id=chat_id, dt=ev_q1.message.date, photo=MagicMock())
        ev_q2_dup = _make_event(chat_id, 203, "Боль при накусывании", sender_id=chat_id, dt=ev_q2.message.date)
        await assistant.handle_private_message_bundle(MagicMock(), [ev_cmd_dup, ev_q1_dup, ev_q2_dup])
        assert processed_calls == [], f"Already-replied PM bundle must not re-run: {processed_calls}"

    asyncio.run(_run())


def test_offline_group_direct_ask_and_mention_bypass_cooldowns_and_dedup(isolated_state, monkeypatch):
    async def _run():
        sent_group = []

        async def fake_send_message(entity=None, message=None, reply_to=None, **kwargs):
            sent_group.append((entity, reply_to, message))
            return types.SimpleNamespace(id=9000 + len(sent_group))

        bot_client = MagicMock()
        bot_client.get_me = AsyncMock(return_value=types.SimpleNamespace(id=888001, username="endohelp_bot"))
        bot_client.send_message = AsyncMock(side_effect=fake_send_message)
        bot_client.action = MagicMock(return_value=MagicMock(__aenter__=AsyncMock(), __aexit__=AsyncMock()))

        monkeypatch.setattr(assistant, "BOT_ID", None)
        monkeypatch.setattr(assistant, "BOT_USERNAME", None)
        monkeypatch.setattr(assistant, "query_db_async", AsyncMock(return_value=[]))
        monkeypatch.setattr(assistant, "search_knowledge_corpus", AsyncMock(return_value=("", "")))
        monkeypatch.setattr(assistant, "_safe_search_knowledge_corpus", AsyncMock(return_value=("", "")))

        async def fake_gemini(prompt, ctx=None, timeout=60.0):
            if isinstance(ctx, dict) and ctx.get("kind") == "bot_mention_triage":
                return (types.SimpleNamespace(text="YES"), None)
            return (types.SimpleNamespace(text="Кальций + NaOCl 3% по протоколу."), None)

        monkeypatch.setattr(assistant, "generate_gemini_text_async", fake_gemini)
        import gemini_client as _gc
        monkeypatch.setattr(_gc, "create_decision_async", AsyncMock(return_value=(None, "mock_disabled")))
        monkeypatch.setattr(assistant, "check_response_quality", AsyncMock(return_value=(True, "ok")))
        monkeypatch.setattr(assistant.database, "get_user_profile", AsyncMock(return_value={"selected_style": "colleague_friendly"}))
        monkeypatch.setattr(assistant.database, "save_bot_sent_message", AsyncMock())
        monkeypatch.setattr(assistant.database, "has_bot_replied_to_message", AsyncMock(return_value=False))
        monkeypatch.setattr(assistant.database, "get_last_n_messages", AsyncMock(return_value=[]))

        group_id = -1001234567890
        ask1 = _make_event(group_id, 301, "/ask тактика при перфорации 36", sender_id=501, dt=_utc_ago(hours=2))
        ask2 = _make_event(group_id, 302, "/ask чем закрыть перфорацию дна?", sender_id=501, dt=_utc_ago(hours=1))
        await assistant.handle_group_direct_ask(bot_client, ask1, "тактика при перфорации 36")
        await assistant.handle_group_direct_ask(bot_client, ask2, "чем закрыть перфорацию дна?")
        assert [r for _, r, _ in sent_group] == [301, 302]

        m1 = _make_event(group_id, 303, "бот, какой силер выбрать при биокерамике?", sender_id=502, dt=_utc_ago(hours=3))
        m2 = _make_event(group_id, 304, "бот, а время отверждения какое?", sender_id=502, dt=_utc_ago(hours=2))
        ok1 = await assistant.check_bot_mention_trigger(bot_client, m1, 303, m1.message.message, "Иван")
        ok2 = await assistant.check_bot_mention_trigger(bot_client, m2, 304, m2.message.message, "Иван")
        assert ok1 is True and ok2 is True
        assert [r for _, r, _ in sent_group] == [301, 302, 303, 304]

        assistant.REPLIED_MSG_IDS.clear()
        assistant.USER_COOLDOWNS.clear()
        monkeypatch.setattr(assistant, "_PROCESS_BOOT_ID", "boot_after_crash")

        await assistant.handle_group_direct_ask(bot_client, _make_event(group_id, 301, ask1.message.message, 501, dt=ask1.message.date), "тактика при перфорации 36")
        ok_dup = await assistant.check_bot_mention_trigger(bot_client, _make_event(group_id, 303, m1.message.message, 502, dt=m1.message.date), 303, m1.message.message, "Иван")
        assert ok_dup is False
        assert len(sent_group) == 4

        monkeypatch.setattr(assistant.database, "has_bot_replied_to_message", AsyncMock(return_value=True))
        ok_db_dup = await assistant.check_bot_mention_trigger(bot_client, _make_event(group_id, 399, "бот, тест?", 502, dt=_utc_ago(minutes=20)), 399, "бот, тест?", "Иван")
        assert ok_db_dup is False
        assert len(sent_group) == 4

    asyncio.run(_run())


def test_offline_group_direct_media_and_reply_survive_12h_while_passive_is_suppressed(isolated_state, monkeypatch):
    async def _run():
        sent = []

        async def fake_send(entity=None, message=None, reply_to=None, **kwargs):
            sent.append((reply_to, message))
            return types.SimpleNamespace(id=7700 + len(sent))

        bot_client = MagicMock()
        bot_client.get_me = AsyncMock(return_value=types.SimpleNamespace(id=888001, username="endohelp_bot"))
        bot_client.get_messages = AsyncMock(return_value=types.SimpleNamespace(id=100, sender_id=888001, date=_utc_ago(hours=13)))
        bot_client.send_message = AsyncMock(side_effect=fake_send)
        bot_client.action = MagicMock(return_value=MagicMock(__aenter__=AsyncMock(), __aexit__=AsyncMock()))

        monkeypatch.setattr(assistant, "BOT_ID", 888001)
        monkeypatch.setattr(assistant, "BOT_USERNAME", "endohelp_bot")
        monkeypatch.setattr(assistant, "SHADOW_TESTING", False)
        monkeypatch.setattr(assistant, "query_db_async", AsyncMock(return_value=[]))
        monkeypatch.setattr(assistant, "fetch_dynamic_chat_context", AsyncMock(return_value=(["Доктор: 36 зуб КТ"], 1, 100)))
        monkeypatch.setattr(assistant, "search_knowledge_corpus", AsyncMock(return_value=("", "")))
        monkeypatch.setattr(assistant, "_safe_search_knowledge_corpus", AsyncMock(return_value=("", "")))
        monkeypatch.setattr(assistant, "generate_gemini_text_async", AsyncMock(return_value=(types.SimpleNamespace(text="Перфорация в медиально-щёчном корне."), None)))
        monkeypatch.setattr(assistant, "check_response_quality", AsyncMock(return_value=(True, "ok")))
        monkeypatch.setattr(assistant, "check_dialogue_continuation_triage", AsyncMock(return_value=True))
        monkeypatch.setattr(assistant, "check_llm_triage", AsyncMock(return_value=True))
        monkeypatch.setattr(assistant.database, "get_last_n_messages", AsyncMock(return_value=[]))
        monkeypatch.setattr(assistant.database, "is_bot_message_or_sender", AsyncMock(return_value=True))
        monkeypatch.setattr(assistant.database, "has_bot_replied_to_message", AsyncMock(return_value=False))
        monkeypatch.setattr(assistant.database, "save_bot_sent_message", AsyncMock())

        group_id = -1001234567890

        media_ev = _make_event(group_id, 401, "@endohelp_bot посмотрите рентген 36 зуба?", sender_id=601, dt=_utc_ago(hours=12), photo=MagicMock())
        media_res = await assistant.check_and_trigger_assistant_media(
            bot_client, media_ev.message, 401, media_ev.message.message, "Рентгенограмма 36 зуба, очаг деструкции у апекса."
        )
        assert media_res is True
        assert any(r == 401 for r, _ in sent)

        reply_ev = _make_event(group_id, 402, "А какая длина рабочей зоны на этом снимке?", sender_id=601, dt=_utc_ago(hours=12), reply_to_msg_id=100)
        reply_ev.client = bot_client
        reply_res = await assistant.check_and_trigger_assistant(bot_client, reply_ev, 402, reply_ev.message.message, 100, "Коллега")
        assert reply_res is True
        assert any(r == 402 for r, _ in sent)

        passive_ev = _make_event(group_id, 403, "Коллеги, какой цемент лучше на цирконий?", sender_id=602, dt=_utc_ago(hours=3))
        passive_res = await assistant.check_and_trigger_assistant(bot_client, passive_ev, 403, passive_ev.message.message, None, "Коллега")
        assert passive_res is False
        assert not any(r == 403 for r, _ in sent)

        passive_media_ev = _make_event(group_id, 404, "Вот такой случай был по эндодонтии", sender_id=603, dt=_utc_ago(hours=3), photo=MagicMock())
        passive_media_res = await assistant.check_and_trigger_assistant_media(
            bot_client, passive_media_ev.message, 404, passive_media_ev.message.message, "Эндодонтия зуба 46"
        )
        assert passive_media_res is False
        assert not any(r == 404 for r, _ in sent)

    asyncio.run(_run())


def test_reaction_engine_and_group_pm_linker_reject_stale_offline_backlog(monkeypatch):
    async def _run():
        reaction_engine._CHAT_BUFFERS.clear()
        stale_ev = _make_event(-100111, 501, "Отличная обтурация 36 зуба!", sender_id=701, dt=_utc_ago(hours=2))
        ok = await reaction_engine.process_incoming_event(event=stale_ev)
        assert ok is False
        assert not reaction_engine._CHAT_BUFFERS.get(-100111)

        fresh_ev = _make_event(-100111, 502, "Отличная обтурация 36 зуба!", sender_id=701, dt=_utc_ago(minutes=2))
        ok_fresh = await reaction_engine.process_incoming_event(event=fresh_ev)
        assert ok_fresh is True
        ok_dup = await reaction_engine.process_incoming_event(event=fresh_ev)
        assert ok_dup is False
        reaction_engine._CHAT_BUFFERS.clear()

        monkeypatch.setattr(group_pm_linker, "is_quiet_hours_active", MagicMock(return_value=False))
        old_ping_ev = _make_event(-100111, 601, "@doc_target посмотри снимок", sender_id=702, dt=_utc_ago(hours=30))
        res_old = await group_pm_linker.process_group_message_for_pm_pings(MagicMock(), old_ping_ev)
        assert res_old is None

    asyncio.run(_run())


def test_validator_fail_open_calls_verify_and_guard_anatomy_without_attribute_error(monkeypatch, caplog):
    """При недоступном LLM-валидаторе _unavailable вызывает verify_and_guard_anatomy (не несуществующий check_anatomical_integrity) и блокирует бред."""
    import clinical_anatomy_guard

    async def _run():
        monkeypatch.setattr(assistant, "generate_gemini_text_async", AsyncMock(return_value=(None, "503 timeout")))

        good_ok, good_reason = await assistant.check_response_quality(
            ["Пациент с болью в зубе 36"],
            "При обработке зуба 36 проверьте дистальный и оба медиальных канала.",
            invited=True,
        )
        assert good_ok is True
        assert "validator_unavailable" in good_reason
        assert "check_anatomical_integrity" not in caplog.text

        with patch.object(clinical_anatomy_guard, "verify_and_guard_anatomy", side_effect=[(True, []), (False, ["root_hallucination"])]):
            bad_ok, bad_reason = await assistant.check_response_quality(
                ["Пациент с болью в зубе 36"],
                "Нёбный корень 36 зуба.",
                invited=True,
            )
        assert bad_ok is False
        assert "anatomical_integrity_blocked" in bad_reason

    asyncio.run(_run())


def test_group_direct_reply_to_bot_not_dropped_after_two_replies(isolated_state, monkeypatch):
    """Прямой Reply врачу на сообщение бота в группе при bot_msg_count >= 2 НЕ сбрасывается лимитом=2 под авторский кулдаун."""
    async def _run():
        sent = []

        async def fake_send(entity=None, message=None, reply_to=None, **kwargs):
            sent.append(message)
            return types.SimpleNamespace(id=9901)

        bot_client = MagicMock()
        bot_client.get_messages = AsyncMock(return_value=types.SimpleNamespace(id=187710, sender_id=8775535374, date=_utc_ago(minutes=2)))
        bot_client.send_message = AsyncMock(side_effect=fake_send)
        bot_client.action = MagicMock(return_value=MagicMock(__aenter__=AsyncMock(), __aexit__=AsyncMock()))

        ev = _make_event(-1001617420995, 187711, "Расскажи подробнее про тактику обтурации", sender_id=-1001641799065, dt=_utc_ago(seconds=5), reply_to_msg_id=187710)
        ev.client = bot_client

        assistant.AUTHOR_GROUP_REPLY_COOLDOWNS[-1001641799065] = 9999999999.0
        monkeypatch.setattr(assistant, "BOT_ID", 8775535374)
        monkeypatch.setattr(assistant, "BOT_USERNAME", "endohelp_bot")
        monkeypatch.setattr(assistant, "SHADOW_TESTING", False)
        monkeypatch.setattr(assistant, "fetch_dynamic_chat_context", AsyncMock(return_value=(["Доктор: вопрос", "Бот: ответ 2"], 2, 187710)))
        monkeypatch.setattr(assistant, "check_dialogue_continuation_triage", AsyncMock(return_value=True))
        monkeypatch.setattr(assistant, "search_knowledge_corpus", AsyncMock(return_value=("", "")))
        monkeypatch.setattr(assistant, "_safe_search_knowledge_corpus", AsyncMock(return_value=("", "")))
        monkeypatch.setattr(assistant, "generate_gemini_text_async", AsyncMock(return_value=(types.SimpleNamespace(text="Проверить апикальный упор и герметичность силера по рабочей длине."), None)))
        monkeypatch.setattr(assistant, "check_response_quality", AsyncMock(return_value=(True, "ok")))
        monkeypatch.setattr(assistant, "query_db_async", AsyncMock(return_value=[[1]]))
        monkeypatch.setattr(assistant.database, "is_bot_message_or_sender", AsyncMock(return_value=True))
        monkeypatch.setattr(assistant.database, "has_bot_replied_to_message", AsyncMock(return_value=False))
        monkeypatch.setattr(assistant.database, "save_bot_sent_message", AsyncMock())

        ok = await assistant.check_and_trigger_assistant(bot_client, ev, 187711, ev.message.message, 187710, "СЕРГЕЙ")
        assert ok is True
        assert len(sent) == 1

    asyncio.run(_run())


def test_blocking_tools_does_not_loop_zombie_summary_status(tmp_path, monkeypatch):
    """_restore_foreign_summary_status не зацикливает протухший restored_from_utc статус навечно."""
    import blocking_tools
    import runtime_guard
    from datetime import datetime, timezone, timedelta

    status_file = tmp_path / "summary_status.json"
    monkeypatch.setattr(runtime_guard, "SUMMARY_STATUS_PATH", str(status_file))
    old_origin = (datetime.now(timezone.utc) - timedelta(seconds=blocking_tools.SUMMARY_STATUS_TTL_SECONDS + 120)).isoformat()
    fresh_utc = datetime.now(timezone.utc).isoformat()
    res = blocking_tools._restore_foreign_summary_status({
        "kind": "daily",
        "stage": "gemini_request",
        "utc": fresh_utc,
        "restored_from_utc": old_origin,
        "active": True,
        "pid": 12345,
    })
    assert res is False
