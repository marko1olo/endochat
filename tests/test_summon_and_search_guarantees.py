# -*- coding: utf-8 -*-
"""Behavioral regression suite for summon-only group guarantees, PM grounding, and web search."""

import contextlib
import inspect
import os
import sys
import tempfile
import types as pytypes
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


@contextlib.contextmanager
def _isolated_state_and_db(base_dir: str, db_name: str = "isolated.db"):
    import assistant
    import blocking_tools
    import config
    import gemini_client
    import runtime_guard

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


@pytest.fixture(autouse=True)
def _isolate_test_state_and_db():
    with tempfile.TemporaryDirectory(prefix="stomchat_summon_") as tmpdir:
        with _isolated_state_and_db(tmpdir):
            yield


def test_web_search_sync_filters_relative_paths_and_falls_back_to_tavily():
    import blocking_tools

    fake_config = pytypes.ModuleType("config")
    fake_config.SEARCH_PROVIDER = "duckduckgo"
    fake_config.TAVILY_API_KEY = "tvly-test-key"

    class _RelativeOnlyDDGS:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def text(self, query, region=None, max_results=3, backend=None):
            return [
                {"body": "BOPT preparation clinical steps", "href": "/go/v1/broken-redirect-1"},
                {"body": "Vertical prep margins", "href": "/go/v1/broken-redirect-2"},
            ]

    fake_ddgs = pytypes.ModuleType("ddgs")
    fake_ddgs.DDGS = _RelativeOnlyDDGS

    class _FakeTavilyClient:
        def __init__(self, api_key=None):
            self.api_key = api_key

        def search(self, **kwargs):
            return {
                "results": [
                    {"url": "https://pubmed.ncbi.nlm.nih.gov/38123456/", "content": "BOPT clinical outcome study"},
                    {"url": "/relative/bad-url", "content": "Should be ignored"},
                ]
            }

    fake_tavily = pytypes.ModuleType("tavily")
    fake_tavily.TavilyClient = _FakeTavilyClient

    saved = {k: sys.modules.get(k) for k in ("config", "ddgs", "tavily")}
    sys.modules.update({"config": fake_config, "ddgs": fake_ddgs, "tavily": fake_tavily})
    try:
        results, errors = blocking_tools._web_search_sync("техника BOPT протокол", 5)
    finally:
        for k, mod in saved.items():
            if mod is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = mod

    assert errors == []
    assert results == [
        {"text": "BOPT clinical outcome study", "url": "https://pubmed.ncbi.nlm.nih.gov/38123456/"}
    ]


def test_web_search_sync_ddgs_empty_no_tavily_error_when_primary_succeeded():
    import blocking_tools

    fake_config = pytypes.ModuleType("config")
    fake_config.SEARCH_PROVIDER = "duckduckgo"
    fake_config.TAVILY_API_KEY = "tvly-key-unavailable"

    class _EmptyDDGS:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def text(self, *args, **kwargs):
            return []

    fake_ddgs = pytypes.ModuleType("ddgs")
    fake_ddgs.DDGS = _EmptyDDGS

    saved = {k: sys.modules.get(k) for k in ("config", "ddgs", "tavily")}
    sys.modules.update({"config": fake_config, "ddgs": fake_ddgs, "tavily": None})
    try:
        results, errors = blocking_tools._web_search_sync("несуществующий термин", 3)
    finally:
        for k, mod in saved.items():
            if mod is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = mod

    assert results == []
    assert errors == []


def test_google_grounding_continues_to_next_model_after_429_on_first_model():
    import gemini_client

    called_models = []

    class _FakeModels:
        def generate_content(self, model, contents, config):
            called_models.append(model)
            if model == "gemini-3.8-flash":
                raise RuntimeError("429 RESOURCE_EXHAUSTED")
            return SimpleNamespace(
                text="BOPT evidence summary [1]",
                candidates=[
                    SimpleNamespace(
                        grounding_metadata=SimpleNamespace(
                            web_search_queries=["BOPT protocol"],
                            grounding_chunks=[
                                SimpleNamespace(
                                    web=SimpleNamespace(
                                        uri="https://pubmed.ncbi.nlm.nih.gov/12345678/",
                                        title="PubMed BOPT Review",
                                        domain="pubmed.ncbi.nlm.nih.gov",
                                    )
                                )
                            ],
                        )
                    )
                ],
            )

    class _FakeClient:
        def __init__(self, api_key=None, http_options=None):
            self.models = _FakeModels()

        def close(self):
            pass

    fake_types = SimpleNamespace(
        Tool=lambda **kw: kw,
        GoogleSearch=lambda: {},
        HttpOptions=lambda timeout=None: {"timeout": timeout},
        GenerateContentConfig=lambda **kw: kw,
    )
    fake_genai = SimpleNamespace(Client=_FakeClient, types=fake_types)

    gemini_client._GROUNDING_CACHE.clear()
    gemini_client._GROUNDING_KEY_COOLDOWNS.clear()

    with patch.dict(sys.modules, {"google": SimpleNamespace(genai=fake_genai), "google.genai": fake_genai, "google.genai.types": fake_types}), \
         patch.object(gemini_client.config, "GOOGLE_KEYS", ["k1", "k2", "k3"]), \
         patch.object(gemini_client, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)), \
         patch.object(gemini_client, "active_models", return_value=[("gemini-3.8-flash", "gemini"), ("gemini-3.7-flash", "gemini")]), \
         patch.object(gemini_client, "note_key_failure", return_value="rate_limited"), \
         patch.object(gemini_client, "note_success"):
        res, err = gemini_client.generate_google_grounding("BOPT grounding test", timeout=20.0)

    assert err is None
    assert res is not None and "BOPT" in res["text"]
    assert "gemini-3.8-flash" in called_models
    assert "gemini-3.7-flash" in called_models


@pytest.mark.asyncio
async def test_fetch_dynamic_web_snippets_has_realistic_timeout_and_filters_relative_urls():
    import assistant
    import blocking_tools

    sig = inspect.signature(assistant.fetch_dynamic_web_snippets_async)
    assert float(sig.parameters["timeout"].default) >= 10.0

    mock_search = AsyncMock(
        return_value=(
            [
                {"text": "Торк винта Nobel Active 35 Нсм по каталогу", "url": "/go/v1/broken"},
                {"text": "Nobel Biocare prosthetic torque 35 Ncm specification", "url": "https://www.nobelbiocare.com/torque"},
            ],
            None,
        )
    )
    with patch.object(blocking_tools, "web_search_async", mock_search):
        out = await assistant.fetch_dynamic_web_snippets_async("какой торк винта Nobel Active?")

    assert "35 Ncm" in out
    assert "https://www.nobelbiocare.com/torque" in out
    assert "/go/v1/broken" not in out


@pytest.mark.asyncio
async def test_summon_only_skips_uninvited_group_msg_but_never_silences_summon(tmp_path, monkeypatch):
    import assistant
    import config
    import database

    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "test_group_summon.db"))
    monkeypatch.setattr(config, "SUMMON_ONLY_GROUP_MODE", True, raising=False)
    monkeypatch.setattr(assistant, "STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setattr(assistant, "STATE_TMP_PATH", str(tmp_path / "state.json.tmp"))
    monkeypatch.setattr(assistant, "STATE_BAK_PATH", str(tmp_path / "state.json.bak"))
    await database.init_db()
    assistant.REPLIED_MSG_IDS.clear()
    assistant.USER_COOLDOWNS.clear()
    assistant._LLM_SILENCED_MSG_IDS.clear()

    bot_client = MagicMock()
    bot_client.get_me = AsyncMock(return_value=SimpleNamespace(id=999001, username="endohelp_bot"))
    bot_client.send_message = AsyncMock(return_value=SimpleNamespace(id=5001))
    bot_client.action = MagicMock(return_value=AsyncMock(__aenter__=AsyncMock(return_value=None), __aexit__=AsyncMock(return_value=False)))

    # 1. Passive uninvited clinical message in group -> must be skipped WITHOUT LLM calls
    ev_passive = SimpleNamespace(
        chat_id=-100999888777,
        sender_id=42001,
        message=SimpleNamespace(id=101, message="подскажите чем пломбировать 36 зуб при пульпите?", reply_to_msg_id=None, sender_id=42001, date=datetime.now(timezone.utc)),
    )
    gen_mock = AsyncMock(side_effect=AssertionError("LLM must not be called on uninvited msg in SUMMON_ONLY_GROUP_MODE"))
    with patch.object(assistant, "generate_gemini_text_async", gen_mock), \
         patch.object(assistant, "_safe_search_knowledge_corpus", AsyncMock(return_value=("wiki fact", ""))), \
         patch.object(assistant, "fetch_dynamic_chat_context", AsyncMock(return_value=(["Коллега: чем пломбировать?"], None, []))):
        res_passive = await assistant.check_and_trigger_assistant(bot_client, ev_passive, 101, ev_passive.message.message, None)
    assert res_passive is False
    assert gen_mock.await_count == 0

    # 2. Direct @mention / reply summon in group even when LLM fails -> NEVER silent!
    bot_client.send_message.reset_mock()
    ev_summon = SimpleNamespace(
        chat_id=-100999888777,
        sender_id=42002,
        message=SimpleNamespace(id=102, message="@endohelp_bot подскажи тактику по перфорации 46", reply_to_msg_id=None, sender_id=42002, date=datetime.now(timezone.utc)),
    )
    with patch.object(assistant, "generate_gemini_text_async", AsyncMock(return_value=(None, "429_exhausted"))), \
         patch.object(assistant, "generate_dialogue_fallback_async", AsyncMock(return_value=("", "exhausted"))), \
         patch.object(assistant, "_safe_search_knowledge_corpus", AsyncMock(return_value=("wiki fact", ""))), \
         patch.object(assistant, "fetch_dynamic_chat_context", AsyncMock(return_value=(["Коллега: @endohelp_bot подскажи тактику"], None, []))), \
         patch("chairside_clinical_routines.get_routine_clinical_protocol", return_value=""):
        res_summon = await assistant.check_and_trigger_assistant(bot_client, ev_summon, 102, ev_summon.message.message, None)

    assert res_summon is True
    assert bot_client.send_message.await_count >= 1


@pytest.mark.asyncio
async def test_mention_trigger_survives_topic_cooldown_and_triage_outage_without_silence(tmp_path, monkeypatch):
    import assistant
    import config
    import database

    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "test_mention.db"))
    monkeypatch.setattr(assistant, "STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setattr(assistant, "STATE_TMP_PATH", str(tmp_path / "state.json.tmp"))
    monkeypatch.setattr(assistant, "STATE_BAK_PATH", str(tmp_path / "state.json.bak"))
    await database.init_db()
    assistant.REPLIED_MSG_IDS.clear()
    assistant.USER_COOLDOWNS.clear()
    assistant._LLM_SILENCED_MSG_IDS.clear()

    assistant.check_user_cooldown(-100777, 0, "bot_mention_topic", seconds=10)

    bot_client = MagicMock()
    bot_client.get_me = AsyncMock(return_value=SimpleNamespace(id=999001, username="endohelp_bot"))
    bot_client.send_message = AsyncMock(return_value=SimpleNamespace(id=6001))

    ev = SimpleNamespace(
        chat_id=-100777,
        sender_id=55001,
        message=SimpleNamespace(id=201, reply_to_msg_id=None, reply_to=None, date=datetime.now(timezone.utc)),
    )

    with patch.object(assistant, "generate_gemini_text_async", AsyncMock(return_value=(None, "timeout"))), \
         patch.object(assistant, "generate_dialogue_fallback_async", AsyncMock(return_value=("", "timeout"))), \
         patch.object(assistant, "fetch_dynamic_chat_context", AsyncMock(return_value=(["Доктор: бот, чем мыть канал при некрозе?"], None, []))), \
         patch.object(assistant, "query_db_async", AsyncMock(return_value=[(55001, "Доктор", "бот, чем мыть канал при некрозе?")])), \
         patch.object(assistant, "_safe_search_knowledge_corpus", AsyncMock(return_value=("", ""))), \
         patch("chairside_clinical_routines.get_routine_clinical_protocol", return_value=""):
        res = await assistant.check_bot_mention_trigger(bot_client, ev, 201, "бот, чем мыть канал при некрозе?")

    assert res is True
    assert bot_client.send_message.await_count >= 1


@pytest.mark.asyncio
async def test_media_assistant_summon_only_and_direct_summon_fallback(tmp_path, monkeypatch):
    import assistant
    import config
    import database

    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "test_media.db"))
    monkeypatch.setattr(config, "SUMMON_ONLY_GROUP_MODE", True, raising=False)
    monkeypatch.setattr(assistant, "STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setattr(assistant, "STATE_TMP_PATH", str(tmp_path / "state.json.tmp"))
    monkeypatch.setattr(assistant, "STATE_BAK_PATH", str(tmp_path / "state.json.bak"))
    await database.init_db()
    assistant.REPLIED_MSG_IDS.clear()
    assistant.USER_COOLDOWNS.clear()

    bot_client = MagicMock()
    bot_client.get_me = AsyncMock(return_value=SimpleNamespace(id=999001, username="endohelp_bot"))
    bot_client.send_message = AsyncMock(return_value=SimpleNamespace(id=7001))
    bot_client.action = MagicMock(return_value=AsyncMock(__aenter__=AsyncMock(return_value=None), __aexit__=AsyncMock(return_value=False)))

    msg_passive = SimpleNamespace(
        chat_id=-100888, id=301, sender_id=61001, reply_to_msg_id=None,
        date=datetime.now(timezone.utc),
    )
    res_p = await assistant.check_and_trigger_assistant_media(
        bot_client, msg_passive, 301, "снимок зуба 36", "На прицельном снимке 36 затемнение в области фуркации"
    )
    assert res_p is False
    assert bot_client.send_message.await_count == 0

    msg_summon = SimpleNamespace(
        chat_id=-100888, id=302, sender_id=61002, reply_to_msg_id=None,
        date=datetime.now(timezone.utc),
    )
    with patch.object(assistant, "generate_gemini_text_async", AsyncMock(return_value=(None, "429"))), \
         patch.object(assistant, "_safe_search_knowledge_corpus", AsyncMock(return_value=("", ""))), \
         patch.object(assistant, "fetch_dynamic_chat_context", AsyncMock(return_value=([], None, []))):
        res_s = await assistant.check_and_trigger_assistant_media(
            bot_client, msg_summon, 302, "бот, посмотри снимок 36", "На прицельном снимке 36 затемнение"
        )
    assert res_s is True
    assert bot_client.send_message.await_count >= 1


@pytest.mark.asyncio
async def test_group_web_search_command_edits_status_and_extracts_query(tmp_path, monkeypatch):
    import assistant
    import config
    import database
    import web_lookup

    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "test_web_grp.db"))
    monkeypatch.setattr(assistant, "STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setattr(assistant, "STATE_TMP_PATH", str(tmp_path / "state.json.tmp"))
    monkeypatch.setattr(assistant, "STATE_BAK_PATH", str(tmp_path / "state.json.bak"))
    await database.init_db()
    assistant.REPLIED_MSG_IDS.clear()
    assistant.USER_COOLDOWNS.clear()

    assert assistant.extract_group_web_query("/web протокол BOPT") == "протокол BOPT"
    assert assistant.extract_group_web_query("/найди@endohelp_bot калибровка апекса") == "калибровка апекса"
    assert assistant.extract_group_web_query("/search BioRoot RCS") == "BioRoot RCS"
    assert assistant.extract_group_web_query("обычное сообщение") is None

    status_msg = SimpleNamespace(id=8801)
    bot_client = MagicMock()
    bot_client.send_message = AsyncMock(return_value=status_msg)
    bot_client.edit_message = AsyncMock(return_value=status_msg)

    event = SimpleNamespace(
        chat_id=-100555,
        sender_id=77001,
        id=401,
        message=SimpleNamespace(id=401, date=datetime.now(timezone.utc)),
    )

    with patch.object(
        web_lookup,
        "run_lookup",
        AsyncMock(return_value={"outcome": "ok", "text": "BOPT протокол [1]", "sources": [{"url": "https://pubmed.ncbi.nlm.nih.gov/1/"}]}),
    ):
        await assistant.handle_group_web_search(bot_client, event, "протокол BOPT")

    bot_client.send_message.assert_awaited()
    bot_client.edit_message.assert_awaited()
    edited_args = bot_client.edit_message.await_args
    assert "BOPT протокол" in str(edited_args)
