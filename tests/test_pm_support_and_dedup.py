# -*- coding: utf-8 -*-
"""Regression tests for PM support intent, dedup poisoning, callback UX, HTML cleaner, summary, web budget, and mention isolation."""

from datetime import datetime, timedelta, timezone
import contextlib
import logging
import os
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import assistant  # noqa: E402
import blocking_tools  # noqa: E402
import config  # noqa: E402
import database  # noqa: E402
import gemini_client  # noqa: E402
import runtime_guard  # noqa: E402
import tg_safety  # noqa: E402
import user_memory  # noqa: E402
import web_lookup  # noqa: E402


@contextlib.contextmanager
def _isolated_state_and_db(base_dir: str, db_name: str = "isolated.db"):
    state_path = os.path.join(base_dir, "assistant_state.json")
    saved = [
        (config, "DB_PATH", config.DB_PATH),
        (assistant, "STATE_PATH", assistant.STATE_PATH),
        (assistant, "STATE_TMP_PATH", assistant.STATE_TMP_PATH),
        (assistant, "STATE_BAK_PATH", assistant.STATE_BAK_PATH),
        (runtime_guard, "SUMMARY_STATUS_PATH", runtime_guard.SUMMARY_STATUS_PATH),
        (gemini_client, "BANNED_MODELS_FILE", gemini_client.BANNED_MODELS_FILE),
        (gemini_client, "KEY_COOLDOWN_FILE", gemini_client.KEY_COOLDOWN_FILE),
        (gemini_client, "MODEL_KEY_COOLDOWN_FILE", gemini_client.MODEL_KEY_COOLDOWN_FILE),
        (gemini_client, "MODEL_FAILURES_FILE", gemini_client.MODEL_FAILURES_FILE),
        (blocking_tools, "_KEENABLE_COOLDOWNS_FILE", blocking_tools._KEENABLE_COOLDOWNS_FILE),
    ]
    config.DB_PATH = os.path.join(base_dir, db_name)
    assistant.STATE_PATH = state_path
    assistant.STATE_TMP_PATH = state_path + ".tmp"
    assistant.STATE_BAK_PATH = state_path + ".bak"
    runtime_guard.SUMMARY_STATUS_PATH = os.path.join(base_dir, "bot_summary_status.json")
    gemini_client.BANNED_MODELS_FILE = os.path.join(base_dir, "banned_models.json")
    gemini_client.KEY_COOLDOWN_FILE = os.path.join(base_dir, "key_cooldowns.json")
    gemini_client.MODEL_KEY_COOLDOWN_FILE = os.path.join(base_dir, "model_key_cooldowns.json")
    gemini_client.MODEL_FAILURES_FILE = os.path.join(base_dir, "model_failures.json")
    blocking_tools._KEENABLE_COOLDOWNS_FILE = os.path.join(base_dir, "keenable_cooldowns.json")
    try:
        yield
    finally:
        for mod, attr, val in saved:
            setattr(mod, attr, val)


def _make_pm_event(chat_id: int, msg_id: int, text: str, dt: datetime | None = None):
    msg = SimpleNamespace(
        id=msg_id,
        message=text,
        date=dt or datetime.now(timezone.utc),
        photo=None,
        video=None,
        document=None,
        sticker=None,
        voice=None,
        audio=None,
        video_note=None,
        reply_to=None,
        reply_to_msg_id=None,
    )
    return SimpleNamespace(
        chat_id=chat_id,
        sender_id=chat_id,
        id=msg_id,
        message=msg,
        sender=SimpleNamespace(username="doc_test", first_name="Яна"),
    )


@pytest.fixture(autouse=True)
def _isolate_assistant_state(tmp_path):
    with _isolated_state_and_db(str(tmp_path)):
        yield


class _NoopTyping:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _RecordingBot:
    def __init__(self, latest_id: int | None = None):
        self.sent = []
        self.edited = []
        self.deleted = []
        self._latest_id = latest_id

    async def send_message(self, entity=None, message=None, buttons=None, **kw):
        mid = 2000 + len(self.sent)
        self.sent.append({"entity": entity, "message": message, "buttons": buttons, "kw": kw, "id": mid})
        return SimpleNamespace(id=mid, chat_id=entity)

    async def edit_message(self, chat_id, msg_id, message, buttons=None, **kw):
        self.edited.append({"chat_id": chat_id, "msg_id": msg_id, "message": message, "buttons": buttons, "kw": kw})
        return SimpleNamespace(id=msg_id, chat_id=chat_id)

    async def delete_messages(self, chat_id, msg_ids, **kw):
        self.deleted.append((chat_id, msg_ids))

    async def get_messages(self, chat_id, limit=1, **kw):
        if self._latest_id is None:
            return []
        return [SimpleNamespace(id=self._latest_id)]

    def action(self, chat_id, kind):
        return _NoopTyping()


@pytest.mark.parametrize(
    "text",
    [
        "как исправить неполучившийся контактный пункт",
        "между 6 и 7 зубами щель",
        "нависающие края в контакте",
        "контактная поверхность 2.6",
        "поддержка костной ткани",
        "мой куратор в ординатуре сказал удалить 3.6",
        "в контакте с соседним зубом не получается контактный пункт",
        "на контактных поверхностях кариес",
        "контакт",
        "поддержка коронки",
        "куратор кейса 3.6",
        "",
    ],
)
def test_classify_pm_support_or_booking_ignores_clinical_queries(text):
    assert assistant.classify_pm_support_or_booking(text) is None


@pytest.mark.parametrize(
    "text,expected",
    [
        ("/support", "support"),
        ("/contacts", "support"),
        ("/contact", "support"),
        ("/developer", "support"),
        ("/feedback", "support"),
        ("/поддержка", "support"),
        ("/связь", "support"),
        ("/booking", "booking"),
        ("поддержка", "support"),
        ("контакты", "support"),
        ("нужна поддержка", "support"),
        ("где контакты?", "support"),
        ("связаться с разработчиком", "support"),
        ("связаться с разработчиком, пожалуйста помогите", "support"),
        ("написать в техподдержку", "support"),
        ("позови админа", "support"),
        ("сообщить об ошибке", "support"),
        ("баг-репорт", "support"),
        ("бот завис", "support"),
        ("бот сломался", "support"),
        ("контакты администратора", "support"),
        ("записаться на консультацию", "booking"),
        ("запись на приём", "booking"),
        ("очная консультация", "booking"),
        ("хочу на консультацию", "booking"),
        ("как записаться", "booking"),
        ("администратор чата", "booking"),
        ("куратор", "booking"),
    ],
)
def test_classify_pm_support_or_booking_matches_explicit_intents(text, expected):
    assert assistant.classify_pm_support_or_booking(text) == expected


@pytest.mark.asyncio
async def test_pm_contact_point_calls_llm_and_does_not_send_support_card():
    with tempfile.TemporaryDirectory(prefix="pm_contact_point_") as tmpdir:
        with _isolated_state_and_db(tmpdir, "test.db"):
            state = {}
            bot = _RecordingBot()
            llm_mock = AsyncMock(
                return_value=(SimpleNamespace(text="Используйте секционную матрицу с анатомическим кольцом и деревянный клин."), None)
            )
            await database.init_db()
            with patch.object(assistant, "load_state", side_effect=lambda: state), \
                 patch.object(assistant, "save_state", side_effect=lambda s: state.update(s)), \
                 patch.object(assistant, "BOT_ID", 999111), \
                 patch.object(assistant, "BOT_USERNAME", "testbot"), \
                 patch.object(assistant, "generate_gemini_text_async", llm_mock), \
                 patch.object(assistant, "check_response_quality", AsyncMock(return_value=(True, "ok"))), \
                 patch.object(assistant, "_safe_search_knowledge_corpus", AsyncMock(return_value=("", ""))), \
                 patch.object(assistant, "check_user_cooldown", return_value=0), \
                 patch.object(user_memory, "get_clinician_memory", AsyncMock(return_value={"clinical_summary": "Терапевт"})), \
                 patch.object(user_memory, "update_clinician_memory_async", AsyncMock()), \
                 patch.object(assistant, "build_live_group_pulse_context", AsyncMock(return_value="")):
                ev = _make_pm_event(795970450, 101, "как исправить неполучившийся контактный пункт")
                await assistant.handle_private_message(bot, ev)
                msgs = await database.get_last_pm_messages(795970450, limit=10)

        llm_mock.assert_awaited_once()
        assert bot.sent, "expected LLM reply to be delivered"
        assert all("@matveyihinib" not in (s["message"] or "") for s in bot.sent)
        assert any("матрицу" in (s["message"] or "") for s in bot.sent)
        assert any(m.get("sender_name") == "Assistant" and "матрицу" in (m.get("text") or "") for m in msgs)
        assert state.get("replied_pm_hashes"), "delivered LLM reply should record text hash dedup"


@pytest.mark.asyncio
async def test_pm_support_card_saves_note_and_does_not_poison_hash_dedup(caplog):
    with tempfile.TemporaryDirectory(prefix="pm_support_dedup_") as tmpdir:
        with _isolated_state_and_db(tmpdir, "test.db"):
            state = {}
            bot = _RecordingBot()
            now_dt = datetime(2026, 12, 24, 12, 0, 0)
            await database.init_db()
            with patch.object(assistant, "load_state", side_effect=lambda: state), \
                 patch.object(assistant, "save_state", side_effect=lambda s: state.update(s)), \
                 patch.object(assistant, "BOT_ID", 999111), \
                 patch.object(assistant, "BOT_USERNAME", "testbot"), \
                 patch.object(assistant, "check_user_cooldown", return_value=0), \
                 caplog.at_level(logging.INFO, logger="assistant"):
                ev_slash = _make_pm_event(55501, 201, "/support", dt=now_dt)
                await assistant.handle_private_message(bot, ev_slash)

                long_support_q = "связаться с разработчиком, пожалуйста помогите"
                ev_phrase1 = _make_pm_event(55501, 202, long_support_q, dt=now_dt + timedelta(minutes=1))
                await assistant.handle_private_message(bot, ev_phrase1)

                # Same >=30-char phrase with a new msg_id 2 minutes later MUST NOT be silenced by hash dedup.
                ev_phrase2 = _make_pm_event(55501, 203, long_support_q, dt=now_dt + timedelta(minutes=3))
                await assistant.handle_private_message(bot, ev_phrase2)

                # Exact msg_id replay MUST still be detected and skipped.
                assert assistant._has_replied_pm_persistent(55501, 202, long_support_q, ev_phrase1) is True
                assert "PM dedup (msg_id)" in caplog.text

                # Hash dedup log distinguishes text_hash matches when record_hash=True.
                long_clinical = "Какой протокол изоляции и адгезивной фиксации для зуба 3.6?"
                ev_c1 = _make_pm_event(55501, 301, long_clinical, dt=now_dt + timedelta(minutes=5))
                ev_c2 = _make_pm_event(55501, 302, long_clinical, dt=now_dt + timedelta(minutes=5, seconds=5))
                assistant._mark_replied_pm_persistent(55501, 301, long_clinical, ev_c1, record_hash=True)
                assert assistant._has_replied_pm_persistent(55501, 302, long_clinical, ev_c2) is True
                assert "PM dedup (text_hash within 10s)" in caplog.text

                msgs = await database.get_last_pm_messages(55501, limit=10)

        assert len(bot.sent) == 3
        assert all("@matveyihinib" in (s["message"] or "") for s in bot.sent)
        assert not state.get("replied_pm_hashes") or (
            f"55501:{assistant._normalize_text_hash(long_support_q)}" not in state.get("replied_pm_hashes", {})
        )
        assistant_notes = [m.get("text") for m in msgs if m.get("sender_name") == "Assistant"]
        assert assistant_notes.count("[Отправлена карточка техподдержки]") == 3


@pytest.mark.asyncio
async def test_pm_callback_fresh_message_logic():
    ev_old = SimpleNamespace(chat_id=12345, sender_id=12345, message_id=100, message=SimpleNamespace(id=100))
    ev_latest = SimpleNamespace(chat_id=12345, sender_id=12345, message_id=150, message=SimpleNamespace(id=150))
    ev_group = SimpleNamespace(chat_id=-100123, sender_id=12345, message_id=100, message=SimpleNamespace(id=100))

    bot_with_newer = _RecordingBot(latest_id=150)
    assert await assistant._should_send_fresh_pm_callback(bot_with_newer, ev_old) is True
    assert await assistant._should_send_fresh_pm_callback(bot_with_newer, ev_latest) is False
    assert await assistant._should_send_fresh_pm_callback(bot_with_newer, ev_group) is False

    bot_no_get = SimpleNamespace()
    assert await assistant._should_send_fresh_pm_callback(bot_no_get, ev_old) is False

    class _BoomBot:
        async def get_messages(self, chat_id, limit=1):
            raise TimeoutError("simulated timeout")

    assert await assistant._should_send_fresh_pm_callback(_BoomBot(), ev_old) is False

    # nav:main on an old PM menu message sends a fresh message below instead of editing above.
    cb_nav = SimpleNamespace(
        data=b"nav:main",
        chat_id=12345,
        sender_id=12345,
        message_id=100,
        message=SimpleNamespace(id=100),
        answer=AsyncMock(),
        edit=AsyncMock(),
    )
    tg_safety.reset_cooldowns()
    await assistant.handle_quiz_callback(bot_with_newer, cb_nav)
    assert len(bot_with_newer.sent) == 1
    assert len(bot_with_newer.edited) == 0
    cb_nav.edit.assert_not_awaited()
    cb_nav.answer.assert_awaited_once()

    # PM consultation callback with nba:* button also forces fresh message.
    cb_nba = SimpleNamespace(
        chat_id=12345,
        sender_id=12345,
        message_id=150,
        get_message=AsyncMock(
            return_value=SimpleNamespace(
                reply_markup=SimpleNamespace(
                    rows=[SimpleNamespace(buttons=[SimpleNamespace(data=b"nba:bm")])]
                )
            )
        ),
    )
    assert await assistant._should_send_fresh_pm_callback(bot_with_newer, cb_nba) is True


def test_clean_html_formatting_links_code_and_angles():
    single_quoted = "Источник: <a href='https://pubmed.ncbi.nlm.nih.gov/1/'>link</a>"
    cleaned_link = assistant.clean_html_formatting(single_quoted)
    assert '<a href="https://pubmed.ncbi.nlm.nih.gov/1/">link</a>' in cleaned_link

    inline_code = "Пример: <code>**bold**</code>"
    cleaned_inline = assistant.clean_html_formatting(inline_code)
    assert "<code>**bold**</code>" in cleaned_inline
    assert "<b>bold</b>" not in cleaned_inline

    fenced = "```text\n# comment\n**bold**\n- item\n```"
    cleaned_fenced = assistant.clean_html_formatting(fenced)
    assert "<pre><code># comment\n**bold**\n- item</code></pre>" in cleaned_fenced

    angles = "Критический pH <5.5 и >2.0 при эрозии."
    cleaned_angles = assistant.clean_html_formatting(angles)
    assert "&lt;5.5" in cleaned_angles and "&gt;2.0" in cleaned_angles

    long_angles = "pH <5.5 и >2.0 " + ("Нормальный клинический текст. " * 140)
    cleaned_long = assistant.clean_html_formatting(long_angles, allow_long=False)
    assert "&lt;5.5" in cleaned_long and "&gt;2.0" in cleaned_long


@pytest.mark.asyncio
async def test_check_bot_mention_trigger_repo_handle_isolation():
    is_endo = assistant._is_endo_repo()
    own_handle = "endohelp_bot" if is_endo else "docendobot"
    other_handle = "docendobot" if is_endo else "endohelp_bot"

    def _make_group_ev(mid: int, text: str):
        return SimpleNamespace(
            chat_id=-100999888,
            sender_id=42001,
            _sender=None,
            message=SimpleNamespace(id=mid, message=text, reply_to_msg_id=None, reply_to=None),
        )

    bot = _RecordingBot()
    with patch.object(assistant, "BOT_ID", 999000), \
         patch.object(assistant, "BOT_USERNAME", own_handle), \
         patch.object(assistant, "is_bot_sender", return_value=False), \
         patch.object(assistant, "_has_replied_group_persistent", AsyncMock(return_value=False)), \
         patch.object(assistant, "check_and_apply_silence", AsyncMock(return_value=False)), \
         patch.object(assistant, "is_silenced", return_value=False), \
         patch.object(assistant, "check_user_cooldown", return_value=0), \
         patch.object(assistant, "fetch_dynamic_chat_context", AsyncMock(return_value=([], None, None))), \
         patch.object(assistant, "query_db_async", AsyncMock(return_value=[(42001, "Врач", "текст")])), \
         patch.object(assistant, "generate_gemini_text_async", AsyncMock(return_value=(SimpleNamespace(text="Протокол готов."), None))), \
         patch.object(assistant, "check_response_quality", AsyncMock(return_value=(True, "ok"))), \
         patch.object(assistant, "_safe_save_bot_sent_message", AsyncMock()), \
         patch.object(assistant, "_mark_replied_group_persistent"), \
         patch.object(assistant, "record_author_group_reply"):
        # Opposite repo handle must NOT match.
        assert await assistant.check_bot_mention_trigger(bot, _make_group_ev(1, f"@{other_handle} помоги по 3.6"), 1, f"@{other_handle} помоги по 3.6") is False
        # Bare handle without @ must NOT match.
        assert await assistant.check_bot_mention_trigger(bot, _make_group_ev(2, f"упомянули {own_handle} в чате"), 2, f"упомянули {own_handle} в чате") is False
        # Suffixed handle must NOT match.
        assert await assistant.check_bot_mention_trigger(bot, _make_group_ev(3, f"@{own_handle}_old помоги"), 3, f"@{own_handle}_old помоги") is False
        # Exact own @handle MUST match.
        assert await assistant.check_bot_mention_trigger(bot, _make_group_ev(4, f"@{own_handle} помоги по 3.6"), 4, f"@{own_handle} помоги по 3.6") is True
        assert len(bot.sent) == 1


@pytest.mark.asyncio
async def test_group_summary_regen_failure_and_long_chunked_delivery(caplog):
    rows = [(100 + i, f"Врач{i}", None, f"Реплика {i} про эндодонтию зуба 3.6") for i in range(6)]
    ev = SimpleNamespace(chat_id=-100777, sender_id=123, message=SimpleNamespace(id=501))

    # Case 1: validator rejects draft and regen fails -> safe fallback notice, NOT rejected draft.
    bot1 = _RecordingBot()
    tg_safety.reset_cooldowns()
    assistant.REPLIED_MSG_IDS.clear()
    with patch.object(assistant, "BOT_ID", 999000), \
         patch.object(assistant, "_has_replied_group_persistent", AsyncMock(return_value=False)), \
         patch.object(assistant, "_mark_replied_group_persistent"), \
         patch.object(assistant, "check_user_cooldown", return_value=0), \
         patch.object(database, "get_last_n_messages", AsyncMock(return_value=rows)), \
         patch.object(
             assistant,
             "generate_gemini_text_async",
             AsyncMock(side_effect=[(SimpleNamespace(text="ОПАСНЫЙ ОТКЛОНЁННЫЙ ЧЕРНОВИК"), None), (None, "timeout")]),
         ), \
         patch.object(assistant, "check_response_quality", AsyncMock(return_value=(False, "unsafe dose"))), \
         caplog.at_level(logging.WARNING, logger="assistant"):
        await assistant.handle_group_summary(bot1, ev, None)

    assert len(bot1.edited) == 1
    assert "ОПАСНЫЙ ОТКЛОНЁННЫЙ ЧЕРНОВИК" not in bot1.edited[0]["message"]
    assert "Не удалось безопасно проверить" in bot1.edited[0]["message"]
    assert "Summary regen failed" in caplog.text

    # Case 2: long summary (>3900) deletes status_msg and sends chunks instead of edit_message.
    bot2 = _RecordingBot()
    tg_safety.reset_cooldowns()
    assistant.REPLIED_MSG_IDS.clear()
    long_summary = "<b>Итог:</b> " + ("Детальный клинический тезис по ирригации каналов. " * 95)
    with patch.object(assistant, "BOT_ID", 999000), \
         patch.object(assistant, "_has_replied_group_persistent", AsyncMock(return_value=False)), \
         patch.object(assistant, "_mark_replied_group_persistent"), \
         patch.object(assistant, "check_user_cooldown", return_value=0), \
         patch.object(database, "get_last_n_messages", AsyncMock(return_value=rows)), \
         patch.object(assistant, "generate_gemini_text_async", AsyncMock(return_value=(SimpleNamespace(text=long_summary), None))), \
         patch.object(assistant, "check_response_quality", AsyncMock(return_value=(True, "ok"))):
        await assistant.handle_group_summary(bot2, ev, None)

    assert len(bot2.deleted) == 1
    assert len(bot2.edited) == 0
    assert len(bot2.sent) >= 3  # 1 status + >=2 summary chunks


@pytest.mark.asyncio
async def test_group_web_search_caps_budget_and_logs_outcome(caplog):
    bot = _RecordingBot()
    ev = SimpleNamespace(
        chat_id=-100555,
        sender_id=77001,
        id=401,
        message=SimpleNamespace(id=401, date=datetime.now(timezone.utc)),
    )
    captured = {}

    async def _fake_run_lookup(q, search_cb, answer_cb, budget=None, **kw):
        captured["budget"] = budget
        return {
            "outcome": web_lookup.OUTCOME_OK,
            "text": "Ответ по BOPT",
            "sources": [{"url": "https://pubmed.ncbi.nlm.nih.gov/1/"}],
            "attempts": 1,
            "elapsed": 1.2,
        }

    tg_safety.reset_cooldowns()
    assistant.REPLIED_MSG_IDS.clear()
    with tempfile.TemporaryDirectory(prefix="pm_grp_web_") as tmpdir, \
         _isolated_state_and_db(tmpdir), \
         patch.object(assistant, "_has_replied_group_persistent", AsyncMock(return_value=False)), \
         patch.object(assistant, "_mark_replied_group_persistent"), \
         patch.object(assistant, "check_user_cooldown", return_value=0), \
         patch.object(web_lookup, "run_lookup", side_effect=_fake_run_lookup), \
         caplog.at_level(logging.INFO, logger="assistant"):
        await assistant.handle_group_web_search(bot, ev, "протокол BOPT")

    assert 200.0 <= captured["budget"] <= 420.0
    assert f"outcome={web_lookup.OUTCOME_OK}" in caplog.text
