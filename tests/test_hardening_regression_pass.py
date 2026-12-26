# -*- coding: utf-8 -*-
"""Regression suite verifying runtime, LLM cascade, Vision, DB, UI, PM, Outreach, and Memory hardening."""

import asyncio
import json
import os
import re
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


@pytest.fixture(autouse=True)
def _isolate_summary_status_path(tmp_path, monkeypatch):
    import runtime_guard
    monkeypatch.setattr(runtime_guard, "SUMMARY_STATUS_PATH", str(tmp_path / "bot_summary_status.json"))


def test_gemini_client_chat_kinds_and_temp_and_steering():
    import gemini_client

    assert "pm_nba_rec" in gemini_client.CHAT_KINDS
    assert "pm_nba_memo" in gemini_client.CHAT_KINDS

    captured = []

    class FakeOpenAIClient:
        def __init__(self, *args, **kwargs):
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(create=self._create)
            )

        def _create(self, **kwargs):
            captured.append(kwargs)
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content='{"ok": true}'),
                        finish_reason="stop",
                    )
                ]
            )

    with patch.object(gemini_client, "provider_pool", side_effect=lambda p: ["sk-ar-test"] if p == "agentrouter" else []), \
         patch.object(gemini_client, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)), \
         patch.object(gemini_client, "get_provider_client", side_effect=lambda p, k, timeout=None: FakeOpenAIClient()), \
         patch.object(gemini_client, "note_success"), \
         patch.object(gemini_client, "cascade_for_context", return_value=[("deepseek-v4.1-flash", "agentrouter")]):
        resp = gemini_client.generate_text(
            "Check poll JSON",
            status_context={"kind": "poll_clinical_review"},
            timeout=30.0,
        )
        assert resp is not None
        assert len(captured) == 1
        assert len(captured[0]["messages"]) == 1
        assert captured[0]["messages"][0]["role"] == "user"
        assert captured[0]["temperature"] == 0.2

        captured.clear()
        resp2 = gemini_client.generate_text(
            "Клинический вопрос по 3.6",
            status_context={"kind": "pm_chat"},
            timeout=30.0,
        )
        assert resp2 is not None
        assert len(captured[0]["messages"]) == 2
        assert captured[0]["messages"][0]["role"] == "system"

        captured.clear()
        resp3 = gemini_client.generate_text(
            "Сделай дневник 043/у",
            status_context={"kind": "pm_nba_rec"},
            timeout=30.0,
        )
        assert resp3 is not None
        assert len(captured[0]["messages"]) == 1
        assert captured[0]["temperature"] == 0.25


def test_deepseek_length_empty_content_retries_without_reasoning():
    import gemini_client

    calls = []

    class FakeClient:
        def __init__(self):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        def _create(self, **kwargs):
            calls.append(dict(kwargs))
            if len(calls) == 1:
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(content="<think>very long chain</think>"),
                            finish_reason="length",
                        )
                    ]
                )
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content="Итоговый клинический ответ готов."),
                        finish_reason="stop",
                    )
                ]
            )

    with patch.object(gemini_client, "provider_pool", side_effect=lambda p: ["sk-ar-1"] if p == "agentrouter" else []), \
         patch.object(gemini_client, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)), \
         patch.object(gemini_client, "get_provider_client", side_effect=lambda p, k, timeout=None: FakeClient()), \
         patch.object(gemini_client, "note_success"), \
         patch.object(gemini_client, "cascade_for_context", return_value=[("deepseek-v4.1-flash", "agentrouter")]):
        resp = gemini_client.generate_text(
            "Разбери перфорацию",
            status_context={"kind": "pm_chat", "thinking_level": "MEDIUM"},
            timeout=60.0,
        )
    assert resp is not None
    assert "Итоговый клинический ответ" in resp.text
    assert len(calls) == 2
    assert calls[1]["reasoning_effort"] == "none"


def test_groq_qwen_otpm_and_cyrillic_preflight():
    import gemini_client

    calls = []

    class FakeGroqClient:
        def __init__(self):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        def _create(self, **kwargs):
            calls.append(dict(kwargs))
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content="Короткий ответ."),
                        finish_reason="stop",
                    )
                ]
            )

    with patch.object(gemini_client, "provider_pool", side_effect=lambda p: ["gsk-test"] if p == "groq" else []), \
         patch.object(gemini_client, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)), \
         patch.object(gemini_client, "get_provider_client", side_effect=lambda p, k, timeout=None: FakeGroqClient()), \
         patch.object(gemini_client, "note_success"), \
         patch.object(gemini_client, "cascade_for_context", return_value=[("qwen/qwen3.8-27b", "groq")]):
        resp_ok = gemini_client.generate_text("Короткий вопрос по 4.6", status_context={"kind": "pm_chat", "max_tokens": 4096})
        assert resp_ok is not None
        assert calls[0]["max_tokens"] <= 950

        calls.clear()
        resp_big = gemini_client.generate_text("стоматология " * 1000, status_context={"kind": "pm_chat"})
        assert resp_big is None
        assert calls == []


def test_grounding_429_isolated_and_cached():
    import gemini_client

    gemini_client._GROUNDING_CACHE.clear()
    gemini_client._GROUNDING_KEY_COOLDOWNS.clear()

    main_note_failures = []
    client_inits = []

    class FakeModels:
        def generate_content(self, model=None, contents=None, config=None):
            if "fail_first" in str(contents) and len(client_inits) == 1:
                raise RuntimeError("429 RESOURCE_EXHAUSTED: Search grounding quota exceeded")
            return SimpleNamespace(text="Протокол MTA подтверждён [1].", candidates=[])

    class FakeGenaiClient:
        def __init__(self, api_key=None, http_options=None):
            client_inits.append((api_key, http_options))
            self.models = FakeModels()

        def close(self):
            pass

    fake_genai_mod = SimpleNamespace(Client=FakeGenaiClient)
    fake_types_mod = SimpleNamespace(
        Tool=lambda **kw: kw,
        GoogleSearch=lambda: {},
        HttpOptions=lambda timeout=None: {"timeout": timeout},
        GenerateContentConfig=lambda **kw: kw,
    )
    fake_google_pkg = SimpleNamespace(genai=fake_genai_mod)
    fake_google_genai_pkg = SimpleNamespace(types=fake_types_mod)

    with patch.dict(sys.modules, {"google": fake_google_pkg, "google.genai": fake_google_genai_pkg, "google.genai.types": fake_types_mod}), \
         patch.object(gemini_client.config, "GOOGLE_KEYS", ["AIzaTest1", "AIzaTest2"]), \
         patch.object(gemini_client, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)), \
         patch.object(gemini_client, "active_models", return_value=[("gemini-3.8-flash", "gemini")]), \
         patch.object(gemini_client, "note_key_failure", side_effect=lambda *a, **k: main_note_failures.append(a)), \
         patch.object(gemini_client, "note_success"):
        res1, err1 = gemini_client.generate_google_grounding("fail_first BOPT protocol", timeout=20.0)
        assert err1 is None and res1 is not None
        assert main_note_failures == []
        assert any(opt is not None for _k, opt in client_inits)

        prev_cnt = len(client_inits)
        res2, err2 = gemini_client.generate_google_grounding("fail_first BOPT protocol", timeout=20.0)
        assert err2 is None and res2["text"] == res1["text"]
        assert len(client_inits) == prev_cnt


def test_vision_and_chad_sanitizer_strip_cjk():
    import vision
    import assistant

    dirty = "Отмечается резорбция 原始ного слайда и киста на снимке."
    cleaned_v = vision.clean_vision_artifacts(dirty)
    assert not re.search(r"[\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff]", cleaned_v)
    assert "резорбция" in cleaned_v

    ok, cleaned_a, reason = assistant.sanitize_and_validate_chad_output(dirty)
    assert ok and reason == "ok"
    assert not re.search(r"[\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff]", cleaned_a)

    ok_pure, _txt_pure, reason_pure = assistant.sanitize_and_validate_chad_output("原始的")
    assert not ok_pure and reason_pure in ("cjk_leak", "silence_token")


@pytest.mark.asyncio
async def test_chairside_long_edit_and_send_split_on_message_too_long():
    import chairside_tools
    import clinical_gnathology_phonetics as cgp

    long_card = cgp.get_phonetic_test_chairside_card()
    assert len(long_card) > 4096

    edit_calls = []
    respond_calls = []

    class FakeEvent:
        chat_id = 123456
        id = 10
        message = SimpleNamespace(id=10, reply_markup=None)

        async def edit(self, text, buttons=None, parse_mode=None):
            if len(text) > 4096:
                raise RuntimeError("Message was too long")
            edit_calls.append((text, buttons, parse_mode))

        async def respond(self, text, buttons=None, parse_mode=None):
            respond_calls.append((text, buttons, parse_mode))

    ok = await chairside_tools._safe_edit_chairside(FakeEvent(), long_card, buttons=[[MagicMock()]], parse_mode="html")
    assert ok is True
    assert len(edit_calls) == 1
    assert len(edit_calls[0][0]) <= 4000
    assert len(respond_calls) >= 1
    assert all(len(c[0]) <= 4000 for c in respond_calls)
    assert respond_calls[-1][1] is not None

    sent_chunks = []

    class FakeBot:
        async def send_message(self, entity, message, **kw):
            if len(message) > 4096:
                raise RuntimeError("Message was too long")
            sent_chunks.append(message)
            return SimpleNamespace(id=len(sent_chunks))

    await chairside_tools._safe_send_chairside(FakeBot(), FakeEvent(), long_card, buttons=[[MagicMock()]])
    assert len(sent_chunks) >= 2
    assert all(len(c) <= 4000 for c in sent_chunks)


def test_clinical_rescue_no_nested_lock_and_db_indexes():
    import clinical_rescue
    import database
    import config

    with tempfile.TemporaryDirectory() as tmpdir:
        db_file = os.path.join(tmpdir, "test_rescue.db")
        conn = sqlite3.connect(db_file)
        conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, msg_id INTEGER, date TEXT, sender_id INTEGER)")
        conn.commit()
        conn.close()

        assert clinical_rescue.is_case_already_rescued(db_file, 1001, chat_id=1) is False
        clinical_rescue.mark_case_rescued(db_file, 1001, chat_id=1)
        assert clinical_rescue.is_case_already_rescued(db_file, 1001, chat_id=1) is True

        bot_db = os.path.join(tmpdir, "test_bot.db")
        orig_db = config.DB_PATH
        config.DB_PATH = bot_db
        try:
            asyncio.run(database.init_db())
            c = sqlite3.connect(bot_db)
            idxs = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
            assert "idx_messages_lower_username" in idxs
            assert "idx_messages_sender_date" in idxs
            c.execute("INSERT INTO pm_messages (user_id, sender_name, text) VALUES (555, 'User', 'hello')")
            c.commit()
            c.close()
            latest_id = asyncio.run(database.get_latest_pm_message_id(555))
            assert latest_id >= 1
        finally:
            config.DB_PATH = orig_db


def test_main_deferred_prefixes_and_fail_closed_lock():
    import main

    for pfx in ("quiz_pm:", "nba:", "bm:view:", "bm:del:", "bm:cdel:", "case:stale"):
        assert pfx in main.DEFERRED_ALERT_PREFIXES

    if sys.platform == "win32":
        ident = "TestLockFailClosed"
        main._PID_LOCK_HANDLES.pop(ident, None)
        with patch("builtins.open", side_effect=PermissionError("sharing violation")):
            assert main._acquire_pid_lockfile(ident) is False


@pytest.mark.asyncio
async def test_pm_missing_photo_guard_and_dedup():
    import assistant

    in_mem_state = {}
    with patch.object(assistant, "load_state", side_effect=lambda: in_mem_state), \
         patch.object(assistant, "save_state", side_effect=lambda s: in_mem_state.update(s)):
        now_dt = datetime.utcnow()
        ev1 = SimpleNamespace(message=SimpleNamespace(id=5001, date=now_dt))
        ev2 = SimpleNamespace(message=SimpleNamespace(id=5005, date=now_dt + timedelta(seconds=5)))
        ev3 = SimpleNamespace(message=SimpleNamespace(id=5007, date=now_dt + timedelta(seconds=15)))
        long_q = "Подскажите пожалуйста протокол распломбировки зуба 3.6 после резорцин-формалина?"
        assert assistant._has_replied_pm_persistent(777, 5001, long_q, ev1) is False
        assistant._mark_replied_pm_persistent(777, 5001, long_q, ev1)
        assert assistant._has_replied_pm_persistent(777, 5005, long_q, ev2) is True
        assert assistant._has_replied_pm_persistent(777, 5007, long_q, ev3) is False
        assert assistant._has_replied_pm_persistent(777, 5006, "Другой клинический вопрос по зубу 4.6 с совершенно иным описанием.", ev2) is False

    captured_burst_text = []

    async def fake_handle_pm(bot_client, ev):
        captured_burst_text.append(getattr(ev, "_pm_bundle_text", None) or ev.message.message)

    ev_a = SimpleNamespace(chat_id=999, message=SimpleNamespace(id=1, message="Дублируемый вопрос врача", voice=None, audio=None, video_note=None, photo=None, video=None, document=None))
    ev_b = SimpleNamespace(chat_id=999, message=SimpleNamespace(id=2, message="Дублируемый вопрос врача", voice=None, audio=None, video_note=None, photo=None, video=None, document=None))
    with patch.object(assistant, "handle_private_message", side_effect=fake_handle_pm):
        await assistant._process_pm_sub_burst(MagicMock(), [ev_a, ev_b])
    assert captured_burst_text == ["Дублируемый вопрос врача"]

    sent_msgs = []

    class FakeBot:
        async def send_message(self, entity=None, message=None, **kw):
            sent_msgs.append(message)
            return SimpleNamespace(id=1)

    fake_ev = SimpleNamespace(
        chat_id=888111,
        sender_id=888111,
        sender=SimpleNamespace(id=888111, username="doc", first_name="Doc"),
        message=SimpleNamespace(
            id=90,
            message="Проанализируй данный снимок",
            photo=None,
            video=None,
            voice=None,
            audio=None,
            video_note=None,
            document=None,
            sticker=None,
            reply_to=None,
            date=datetime.utcnow(),
        ),
    )
    llm_mock = AsyncMock()
    with tempfile.TemporaryDirectory() as tmp_state_dir:
        tmp_state_path = os.path.join(tmp_state_dir, "assistant_state.json")
        with open(tmp_state_path, "w", encoding="utf-8") as sf:
            json.dump({"pm_pings": {}}, sf)
        with patch.object(assistant, "STATE_PATH", tmp_state_path), \
             patch.object(assistant, "STATE_TMP_PATH", tmp_state_path + ".tmp"), \
             patch.object(assistant, "STATE_BAK_PATH", tmp_state_path + ".bak"), \
             patch.object(assistant, "generate_gemini_text_async", llm_mock), \
             patch.object(assistant.database, "save_pm_message", AsyncMock()), \
             patch.object(assistant.database, "get_last_pm_messages", AsyncMock(return_value=[])), \
             patch.object(assistant.database, "get_user_profile", AsyncMock(return_value={"selected_style": "colleague_friendly"})), \
             patch.object(assistant.database, "get_user_interactive_state", AsyncMock(return_value=None)), \
             patch.object(assistant.user_memory, "get_clinician_memory", AsyncMock(return_value={})), \
             patch.object(assistant.user_memory, "format_clinician_memory_prompt", return_value=""):
            await assistant.handle_private_message(FakeBot(), fake_ev)
    llm_mock.assert_not_awaited()
    assert any("не прикрепился" in m for m in sent_msgs)


@pytest.mark.asyncio
async def test_group_pm_linker_translit_and_recent_pm_exclusion():
    import group_pm_linker

    assert group_pm_linker._topics_similar("Обсуждение Mident Gamma", "Опыт работы с Мидент Гамма") is True

    now_msk = datetime(2026, 12, 13, 15, 0, 0)
    pings = {
        "301": {"last_activity": (now_msk - timedelta(minutes=5)).isoformat()},
        "302": {"last_activity": (now_msk - timedelta(days=3)).isoformat()},
    }

    async def fake_last_pm(uid, limit=10):
        if uid == 302:
            return [{"sender_name": "User", "text": "Кейс по эндодонтии 3.6", "date": (now_msk - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")}]
        return []

    with patch.object(group_pm_linker.database, "get_active_pm_users", AsyncMock(return_value=[301, 302])), \
         patch.object(group_pm_linker, "_check_recipient_eligible", AsyncMock(return_value=True)), \
         patch.object(group_pm_linker.database, "get_user_interactive_state", AsyncMock(return_value=None)), \
         patch.object(group_pm_linker.database, "get_last_pm_messages", side_effect=fake_last_pm), \
         patch.object(group_pm_linker, "_precheck_tg_entity_reachable", AsyncMock(return_value=True)), \
         patch.object(group_pm_linker.database, "get_users_memory_batch", AsyncMock(return_value={302: {"clinical_summary": "Кейс по эндодонтии 3.6"}})):
        selected = await group_pm_linker._select_highlight_peers(
            MagicMock(), pings, exclude_ids=set(), discussion_tags=["эндодонтия"], now_msk=now_msk, max_recipients=5
        )
    assert 301 not in selected
    assert 302 in selected


@pytest.mark.asyncio
async def test_question_lifeline_registers_with_runtime_guard():
    import question_lifeline
    import runtime_guard

    mgr = question_lifeline.QuestionLifelineManager(delay_seconds=60)
    with patch.object(runtime_guard, "create_task", wraps=runtime_guard.create_task) as spy_create:
        pq = mgr.track_question(
            msg_id=44401,
            chat_id=-1001617420995,
            sender_id=12345,
            sender_name="Доктор",
            text="Коллеги, какой протокол при перфорации 4.6?",
        )
        assert pq is not None
        spy_create.assert_called_once()
        mgr.cancel_question(44401, reason="test_cleanup")
        await asyncio.sleep(0)


def test_proactive_outreach_stale_case_cutoff_and_last_assistant():
    import proactive_outreach

    now_ref = datetime(2026, 12, 13, 15, 0, 0)
    stale_msgs = [
        {
            "sender_name": "User",
            "text": "Пациент с болью в 3.6, расширение у верхушки.",
            "date": (now_ref - timedelta(days=5)).strftime("%Y-%m-%d %H:%M:%S"),
        }
    ]
    prof_stale = proactive_outreach.extract_clinician_outreach_profile(777, recent_messages=stale_msgs, reference_dt=now_ref)
    assert prof_stale.has_open_case is False

    fresh_msgs = [
        {
            "sender_name": "User",
            "text": "Пациент с болью в 3.6, не могу обойти ступеньку.",
            "date": (now_ref - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S"),
        },
        {
            "sender_name": "Assistant",
            "text": "Используй предварительно изогнутый C-Pilot #8 и 17% EDTA.",
            "date": (now_ref - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S"),
        },
    ]
    prof_fresh = proactive_outreach.extract_clinician_outreach_profile(777, recent_messages=fresh_msgs, reference_dt=now_ref)
    assert prof_fresh.has_open_case is True
    assert "C-Pilot" in prof_fresh.last_assistant_reply


@pytest.mark.asyncio
async def test_user_memory_persists_last_pm_analyzed_id():
    import user_memory

    saved_kwargs = []

    async def fake_save_user_memory(**kwargs):
        saved_kwargs.append(kwargs)

    fake_resp = SimpleNamespace(
        text=json.dumps({
            "specialty": "Терапевт-эндодонтист",
            "rewritten_summary": "Работает с микроскопом Leica.",
            "new_facts": ["Работает под микроскопом Leica"],
        }, ensure_ascii=False)
    )
    user_memory._LAST_PM_UPDATE_TS.pop(9001, None)
    with patch.object(user_memory, "get_clinician_memory", AsyncMock(return_value={"specialty": "", "clinical_summary": "", "facts_json": "[]", "last_pm_analyzed_id": 0})), \
         patch.object(user_memory.database, "increment_user_pm_count", AsyncMock(return_value=1)), \
         patch.object(user_memory.database, "get_latest_pm_message_id", AsyncMock(return_value=2750)), \
         patch.object(user_memory.database, "get_pm_user_messages_since", AsyncMock(return_value=[])), \
         patch.object(user_memory.database, "save_user_memory", side_effect=fake_save_user_memory), \
         patch.object(user_memory.database, "get_last_msg_id", AsyncMock(return_value=1)), \
         patch.object(user_memory.database, "set_user_portrait", AsyncMock()), \
         patch.object(user_memory, "generate_gemini_text_async", AsyncMock(return_value=(fake_resp, None))):
        await user_memory.update_clinician_memory_async(
            9001,
            "Я работаю под микроскопом Leica M320 в эндодонтии, вчера лечил зуб 3.6",
            "Отлично!",
            username="doc9001",
            first_name="Doc",
        )
    assert len(saved_kwargs) == 1
    assert saved_kwargs[0]["last_pm_analyzed_id"] == 2750


def test_is_media_task_excludes_summary_kinds():
    import gemini_client

    digest_prompt = "Сводка за день.\n(На фото в MSG_12345: прицельный снимок зуба 4.6)"
    for kind in ("daily", "weekly", "group_summary"):
        assert gemini_client.is_media_task({"kind": kind}, prompt=digest_prompt) is False
        assert gemini_client.is_media_task({"kind": kind, "has_media": True}, prompt=digest_prompt) is False
    assert gemini_client.is_media_task({"kind": "pm_chat"}, prompt=digest_prompt) is True


def test_truncated_max_tokens_fails_over_and_checks_retry_finish_reason():
    import gemini_client

    success_calls = []

    def _make_client(model_behavior):
        class FakeClient:
            def __init__(self):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

            def _create(self, **kwargs):
                return model_behavior(kwargs)

        return FakeClient()

    # 1. Non-empty truncated draft fails over to Gemini without calling note_success on truncated model
    def _behav_1(kwargs):
        if kwargs["model"] == "deepseek-v4.1-flash":
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="биомеханическая заса"), finish_reason="max_tokens")]
            )
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Полный завершённый дайджест."), finish_reason="stop")]
        )

    with patch.object(gemini_client, "provider_pool", side_effect=lambda p: ["k1"] if p in ("agentrouter", "gemini") else []), \
         patch.object(gemini_client, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)), \
         patch.object(gemini_client, "get_provider_client", side_effect=lambda p, k, timeout=None: _make_client(_behav_1)), \
         patch.object(gemini_client, "note_success", side_effect=lambda p, k, model_name=None: success_calls.append((p, model_name))), \
         patch.object(gemini_client, "_sleep_with_status"), \
         patch.object(gemini_client, "cascade_for_context", return_value=[("deepseek-v4.1-flash", "agentrouter"), ("gemini-3.8-flash", "gemini")]):
        resp = gemini_client.generate_text("Дайджест", status_context={"kind": "daily"}, timeout=120.0)
    assert resp is not None and resp.text == "Полный завершённый дайджест."
    assert success_calls == [("gemini", "gemini-3.8-flash")]

    # 2. Reasoning-only length retry whose retry_resp ALSO hits max_tokens is rejected and fails over
    ar_calls = []
    success_calls.clear()

    def _behav_2(kwargs):
        if kwargs["model"] == "deepseek-v4.1-flash":
            ar_calls.append(dict(kwargs))
            if len(ar_calls) == 1:
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="<think>long</think>"), finish_reason="length")]
                )
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="коронок на"), finish_reason="max_tokens")]
            )
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Завершённый ответ резерва."), finish_reason="stop")]
        )

    with patch.object(gemini_client, "provider_pool", side_effect=lambda p: ["k1"] if p in ("agentrouter", "gemini") else []), \
         patch.object(gemini_client, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)), \
         patch.object(gemini_client, "get_provider_client", side_effect=lambda p, k, timeout=None: _make_client(_behav_2)), \
         patch.object(gemini_client, "note_success", side_effect=lambda p, k, model_name=None: success_calls.append((p, model_name))), \
         patch.object(gemini_client, "_sleep_with_status"), \
         patch.object(gemini_client, "cascade_for_context", return_value=[("deepseek-v4.1-flash", "agentrouter"), ("gemini-3.8-flash", "gemini")]):
        resp2 = gemini_client.generate_text("Дайджест", status_context={"kind": "pm_chat"}, timeout=120.0)
    assert len(ar_calls) == 2 and ar_calls[1]["reasoning_effort"] == "none"
    assert resp2 is not None and resp2.text == "Завершённый ответ резерва."
    assert success_calls == [("gemini", "gemini-3.8-flash")]

    # 3. Single-model summary_kind returning truncated draft (even >=1200 chars) returns None
    def _behav_3(kwargs):
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Дайджест " * 200), finish_reason="length")]
        )

    with patch.object(gemini_client, "provider_pool", side_effect=lambda p: ["k1"] if p == "agentrouter" else []), \
         patch.object(gemini_client, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)), \
         patch.object(gemini_client, "get_provider_client", side_effect=lambda p, k, timeout=None: _make_client(_behav_3)), \
         patch.object(gemini_client, "note_success", side_effect=lambda p, k, model_name=None: success_calls.append((p, model_name))), \
         patch.object(gemini_client, "cascade_for_context", return_value=[("deepseek-v4.1-flash", "agentrouter")]):
        resp3 = gemini_client.generate_text("Дайджест", status_context={"kind": "daily"}, timeout=120.0)
    assert resp3 is None


def test_sensitive_words_500_with_413_in_request_id_not_payload_too_large(tmp_path, caplog):
    import gemini_client

    err_text = (
        "Error code: 500 - {'error': {'message': 'sensitive words detected "
        "(request id: 20261221224413926481893rlkxl8iYmSSBv)', "
        "'type': 'new_api_error', 'param': '', 'code': 'sensitive_words_detected'}}"
    )
    assert gemini_client._is_content_blocked_error(err_text) is True
    assert gemini_client._is_payload_too_large_error(err_text, status_code=500) is False

    class FakeErrClient:
        def __init__(self):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        def _create(self, **kwargs):
            if kwargs["model"] == "deepseek-v4.1-flash":
                raise RuntimeError(err_text)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="Ответ Gemini после content_blocked."), finish_reason="stop")]
            )

    with patch.object(gemini_client, "BANNED_MODELS_FILE", str(tmp_path / "banned.json")), \
         patch.object(gemini_client, "KEY_COOLDOWN_FILE", str(tmp_path / "cooldowns.json")), \
         patch.object(gemini_client, "MODEL_FAILURES_FILE", str(tmp_path / "failures.json")), \
         patch.object(gemini_client, "provider_pool", side_effect=lambda p: ["k1"] if p in ("agentrouter", "gemini") else []), \
         patch.object(gemini_client, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)), \
         patch.object(gemini_client, "get_provider_client", return_value=FakeErrClient()), \
         patch.object(gemini_client, "note_success"), \
         patch.object(gemini_client, "_sleep_with_status"), \
         patch.object(gemini_client, "cascade_for_context", return_value=[("deepseek-v4.1-flash", "agentrouter"), ("gemini-3.8-flash", "gemini")]):
        with caplog.at_level("WARNING"):
            resp = gemini_client.generate_text("Клинический вопрос", status_context={"kind": "pm_chat"}, timeout=60.0)

    assert resp is not None and "Gemini" in resp.text
    assert "413 Payload Too Large" not in caplog.text
    assert "payload too large for provider limit" not in caplog.text.lower()
    assert "content-blocked" in caplog.text.lower()


def test_sse_deadline_break_marks_finish_reason_length():
    import gemini_client

    clock_t = [0.0]
    success_calls = []

    class FakeClock:
        @staticmethod
        def monotonic():
            return clock_t[0]

        @staticmethod
        def time():
            return 1731100000.0 + clock_t[0]

        @staticmethod
        def sleep(s):
            clock_t[0] += float(s)

    class FakeStreamResp:
        status_code = 200
        text = ""

        def iter_lines(self):
            yield b'data: {"type": "response.output_text.delta", "delta": "\xd0\xa7\xd0\xb0\xd1\x81\xd1\x82\xd0\xb8\xd1\x87\xd0\xbd\xd1\x8b\xd0\xb9 "}'
            clock_t[0] += 999.0
            yield b'data: {"type": "response.output_text.delta", "delta": "\xd1\x85\xd0\xb2\xd0\xbe\xd1\x81\xd1\x82"}'

        def close(self):
            return None

    with patch.object(gemini_client, "time", FakeClock), \
         patch.object(gemini_client, "provider_pool", side_effect=lambda p: ["sk-ar-1"] if p == "agentrouter" else []), \
         patch.object(gemini_client, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)), \
         patch.object(gemini_client, "get_provider_client", return_value=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: None)))), \
         patch.object(gemini_client, "note_success", side_effect=lambda p, k, model_name=None: success_calls.append((p, model_name))), \
         patch.object(gemini_client, "cascade_for_context", return_value=[("gpt-6.2-sol", "agentrouter")]), \
         patch("requests.post", return_value=FakeStreamResp()):
        resp = gemini_client.generate_text("Разбор", status_context={"kind": "pm_chat"}, timeout=60.0)

    assert resp is None
    assert success_calls == []
    assert gemini_client.get_last_failure()["reason"] == "truncated_response"


def test_groq_compaction_allows_fallback_preserving_clinical_context():
    import clinical_cognitive_core
    import assistant
    import gemini_client

    bloated_prompt = (
        "<pm_dialogue_history>\nUser: Болит зуб 3.6 после пломбировки.\n</pm_dialogue_history>\n"
        "<active_case_anchors>зуб 3.6</active_case_anchors>\n"
        "<current_turn>\nКакой план при перфорации фуркации 3.6?\n</current_turn>\n"
        "<web_grounding>\nMTA показывает высокую герметичность.\n</web_grounding>\n"
        f"{clinical_cognitive_core.RUNTIME_COGNITIVE_CORE}\n"
        f"{assistant.PM_RUNTIME_FEW_SHOT_EXAMPLES}\n"
    )
    assert len(bloated_prompt) > 25000

    captured = []

    class FakeGroqClient:
        def __init__(self):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        def _create(self, **kwargs):
            captured.append(kwargs)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="Закрытие перфорации 3.6 биокерамикой MTA."), finish_reason="stop")]
            )

    with patch.object(gemini_client, "provider_pool", side_effect=lambda p: ["gsk-test"] if p == "groq" else []), \
         patch.object(gemini_client, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)), \
         patch.object(gemini_client, "get_provider_client", return_value=FakeGroqClient()), \
         patch.object(gemini_client, "note_success"), \
         patch.object(gemini_client, "cascade_for_context", return_value=[("openai/gpt-oss-120b", "groq")]):
        resp = gemini_client.generate_text(bloated_prompt, status_context={"kind": "pm_chat"}, timeout=60.0)

    assert resp is not None and "MTA" in resp.text
    assert len(captured) == 1
    sent = next(m["content"] for m in captured[0]["messages"] if m["role"] == "user")
    assert len(sent) < len(bloated_prompt)
    for required in (
        "<pm_dialogue_history>",
        "<active_case_anchors>зуб 3.6</active_case_anchors>",
        "<current_turn>",
        "Какой план при перфорации фуркации 3.6?",
        "<web_grounding>",
        "MTA показывает высокую герметичность.",
        "Солкосерил",
        "0.9% NaCl",
        "68 мг",
    ):
        assert required in sent
    assert "<few_shot_methodology_examples" not in sent
