# -*- coding: utf-8 -*-
"""Batch 12B tests: metric hooks, IE prophylaxis scoping, contextual nba:chk button, and 1-tap fact-check loop."""

from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import assistant  # noqa: E402
import config  # noqa: E402
import runtime_guard  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_batch12b_state(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "b12b_isolated.db"))
    state_path = tmp_path / "assistant_state.json"
    monkeypatch.setattr(assistant, "STATE_PATH", str(state_path))
    monkeypatch.setattr(assistant, "STATE_TMP_PATH", str(state_path) + ".tmp")
    monkeypatch.setattr(assistant, "STATE_BAK_PATH", str(state_path) + ".bak")
    assistant._SENT_VERIFY_QUERIES.clear()
    assistant._CHK_COOLDOWNS.clear()


class _FakeClickedMsg:
    def __init__(self, msg_id: int, text: str):
        self.id = msg_id
        self.message = text
        self.text = text


class _FakeCallbackEvent:
    def __init__(self, data_str: str, chat_id: int = 9001, clicked_msg=None):
        self.data = data_str.encode("utf-8")
        self.chat_id = chat_id
        self.sender_id = chat_id
        self.message_id = getattr(clicked_msg, "id", 1)
        self._clicked_msg = clicked_msg
        self.answers = []

    async def get_message(self):
        return self._clicked_msg

    async def answer(self, text=None, alert=False):
        self.answers.append((text, alert))


class _RecordingBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, entity=None, message=None, buttons=None, **kw):
        self.sent.append({"entity": entity, "message": message, "buttons": buttons, "kw": kw})
        return SimpleNamespace(id=7000 + len(self.sent), chat_id=entity)


@pytest.mark.asyncio
async def test_nba_chk_saved_verify_query_confirmed_noncircular_and_cooldown():
    chat_id = 4101
    msg_id = 555
    clicked_text = "У зуба 36 рекомендуемый торк имплантата Nobel Active — 35-45 Нсм."
    raw_snippets = "=== QUERY: NobelActive torque IFU ===\n• URL: https://www.nobelbiocare.com/ifu\nMax torque 35-70 Ncm."
    found_urls = [
        "https://www.nobelbiocare.com/ifu",
        "https://pubmed.ncbi.nlm.nih.gov/12345678/",
        "https://extra.example.com/ignored",
    ]
    assistant._save_sent_verify_query(chat_id, msg_id, "NobelActive torque IFU dr@clinic.ru +7 999 123-45-67")
    saved_q = assistant._SENT_VERIFY_QUERIES[(chat_id, msg_id)]
    assert "dr@clinic.ru" not in saved_q and "123-45-67" not in saved_q

    bot = _RecordingBot()
    ev = _FakeCallbackEvent("nba:chk", chat_id=chat_id, clicked_msg=_FakeClickedMsg(msg_id, clicked_text))
    db_hist = [
        {"sender_name": "User", "text": "Какой торк для Nobel Active?", "tg_msg_id": 554},
        {"sender_name": "Assistant", "text": clicked_text, "tg_msg_id": msg_id},
    ]
    val_mock = AsyncMock(return_value=(True, "ok", "ok"))
    gen_mock = AsyncMock()
    search_mock = MagicMock(return_value=(raw_snippets, found_urls))

    with patch("assistant.database.get_last_pm_messages", AsyncMock(return_value=db_hist)), \
         patch("blocking_tools.keenable_multi_search_sync", search_mock), \
         patch("assistant._call_validator_compat", val_mock), \
         patch("assistant.generate_gemini_text_async", gen_mock):
        await assistant.handle_nba_callback(bot, ev, "nba:chk")
        # Immediate double-tap hits 10s cooldown and must NOT call Keenable again
        ev2 = _FakeCallbackEvent("nba:chk", chat_id=chat_id, clicked_msg=_FakeClickedMsg(msg_id, clicked_text))
        await assistant.handle_nba_callback(bot, ev2, "nba:chk")

    gen_mock.assert_not_awaited()
    search_mock.assert_called_once()
    assert search_mock.call_args.args[0] == [saved_q]
    assert val_mock.await_args.kwargs["reference"] == raw_snippets
    assert clicked_text not in val_mock.await_args.kwargs["reference"]
    assert len(bot.sent) == 1
    out = bot.sent[0]["message"]
    assert "✅" in out
    assert "nobelbiocare.com/ifu" in out
    assert "pubmed.ncbi.nlm.nih.gov/12345678/" in out
    assert "extra.example.com" not in out
    assert bot.sent[0]["kw"]["reply_to"] == msg_id
    assert "подождите" in ev2.answers[-1][0].lower()


@pytest.mark.asyncio
async def test_nba_chk_discrepancy_and_html_escape():
    chat_id = 4102
    msg_id = 601
    clicked_text = "Цемент схватывается за 10 минут при 23°C."
    assistant._save_sent_verify_query(chat_id, msg_id, "Ketac Cem setting time IFU")
    bot = _RecordingBot()
    ev = _FakeCallbackEvent("nba:chk", chat_id=chat_id, clicked_msg=_FakeClickedMsg(msg_id, clicked_text))
    db_hist = [
        {"sender_name": "User", "text": "Сколько схватывается Ketac Cem?", "tg_msg_id": 600},
        {"sender_name": "Assistant", "text": clicked_text, "tg_msg_id": msg_id},
    ]

    with patch("assistant.database.get_last_pm_messages", AsyncMock(return_value=db_hist)), \
         patch("blocking_tools.keenable_multi_search_sync", return_value=("Setting time 7 min <IFU>", ["https://3m.com/ifu"])), \
         patch("assistant._call_validator_compat", AsyncMock(return_value=(False, "По IFU время схватывания 7 мин, а не <10> мин", "clinical"))):
        await assistant.handle_nba_callback(bot, ev, "nba:chk")

    out = bot.sent[0]["message"]
    assert "⚠️ Перепроверил — нашёл расхождение:" in out
    assert "&lt;10&gt;" in out
    assert "3m.com/ifu" in out


@pytest.mark.asyncio
async def test_nba_chk_search_unavailable_validator_unavailable_and_uk_parity():
    chat_id = 4103
    msg_id = 701
    uk_text = "Час твердіння склоіономера становить 7 хвилин."
    db_hist = [
        {"sender_name": "User", "text": "Який час твердіння цементу?", "tg_msg_id": 700},
        {"sender_name": "Assistant", "text": uk_text, "tg_msg_id": msg_id},
    ]

    # 1. Search unavailable -> honest UK IFU notice
    assistant._save_sent_verify_query(chat_id, msg_id, "glass ionomer setting time IFU")
    bot1 = _RecordingBot()
    ev1 = _FakeCallbackEvent("nba:chk", chat_id=chat_id, clicked_msg=_FakeClickedMsg(msg_id, uk_text))
    with patch("assistant.database.get_last_pm_messages", AsyncMock(return_value=db_hist)), \
         patch("blocking_tools.keenable_multi_search_sync", return_value=("[SEARCH_UNAVAILABLE]", [])):
        await assistant.handle_nba_callback(bot1, ev1, "nba:chk")
    assert "пошук зараз недоступний" in bot1.sent[0]["message"].lower()
    assert "IFU" in bot1.sent[0]["message"]

    # 2. Validator unavailable -> must NOT falsely claim confirmed!
    assistant._CHK_COOLDOWNS.clear()
    bot2 = _RecordingBot()
    ev2 = _FakeCallbackEvent("nba:chk", chat_id=chat_id, clicked_msg=_FakeClickedMsg(msg_id, uk_text))
    with patch("assistant.database.get_last_pm_messages", AsyncMock(return_value=db_hist)), \
         patch("blocking_tools.keenable_multi_search_sync", return_value=("Raw snippet 7 min", ["https://pubmed.ncbi.nlm.nih.gov/999/"])), \
         patch("assistant._call_validator_compat", AsyncMock(return_value=(True, "validator_unavailable: timeout", "unavailable"))):
        await assistant.handle_nba_callback(bot2, ev2, "nba:chk")
    out2 = bot2.sent[0]["message"]
    assert "✅" not in out2
    assert "тимчасово недоступна" in out2.lower()
    assert "pubmed.ncbi.nlm.nih.gov/999/" in out2

    # 3. UK confirmed parity
    assistant._CHK_COOLDOWNS.clear()
    bot3 = _RecordingBot()
    ev3 = _FakeCallbackEvent("nba:chk", chat_id=chat_id, clicked_msg=_FakeClickedMsg(msg_id, uk_text))
    with patch("assistant.database.get_last_pm_messages", AsyncMock(return_value=db_hist)), \
         patch("blocking_tools.keenable_multi_search_sync", return_value=("Raw snippet 7 min", ["https://pubmed.ncbi.nlm.nih.gov/999/"])), \
         patch("assistant._call_validator_compat", AsyncMock(return_value=(True, "ok", "ok"))):
        await assistant.handle_nba_callback(bot3, ev3, "nba:chk")
    assert "✅ За відкритими джерелами" in bot3.sent[0]["message"]


@pytest.mark.asyncio
async def test_nba_chk_llm_query_extraction_and_fallback():
    chat_id = 4104
    msg_id = 801
    clicked_text = "Протокол фиксации Variolink Esthetic: полимеризация 20 секунд."
    db_hist = [
        {"sender_name": "User", "text": "Сколько светить Variolink Esthetic?", "tg_msg_id": 800},
        {"sender_name": "Assistant", "text": clicked_text, "tg_msg_id": msg_id},
    ]
    bot = _RecordingBot()
    ev = _FakeCallbackEvent("nba:chk", chat_id=chat_id, clicked_msg=_FakeClickedMsg(msg_id, clicked_text))
    seen_ctx = []

    async def _fake_gen(prompt, ctx, timeout=20.0):
        seen_ctx.append(ctx)
        return SimpleNamespace(text='"Variolink Esthetic IFU light curing time"'), None

    search_mock = MagicMock(return_value=("Variolink Esthetic IFU curing 10-20s", ["https://ivoclar.com/ifu"]))
    with patch("assistant.database.get_last_pm_messages", AsyncMock(return_value=db_hist)), \
         patch("assistant.generate_gemini_text_async", side_effect=_fake_gen), \
         patch("blocking_tools.keenable_multi_search_sync", search_mock), \
         patch("assistant._call_validator_compat", AsyncMock(return_value=(True, "ok", "ok"))):
        await assistant.handle_nba_callback(bot, ev, "nba:chk")

    assert seen_ctx and seen_ctx[0]["thinking_level"] == "LOW"
    assert search_mock.call_args.args[0] == ["Variolink Esthetic IFU light curing time"]

    # Fallback when LLM fails
    assistant._CHK_COOLDOWNS.clear()
    bot_fb = _RecordingBot()
    ev_fb = _FakeCallbackEvent("nba:chk", chat_id=chat_id, clicked_msg=_FakeClickedMsg(msg_id, clicked_text))
    search_fb = MagicMock(return_value=("IFU excerpt", ["https://ivoclar.com/ifu"]))
    with patch("assistant.database.get_last_pm_messages", AsyncMock(return_value=db_hist)), \
         patch("assistant.generate_gemini_text_async", AsyncMock(return_value=(None, "timeout"))), \
         patch("blocking_tools.keenable_multi_search_sync", search_fb), \
         patch("assistant._call_validator_compat", AsyncMock(return_value=(True, "ok", "ok"))):
        await assistant.handle_nba_callback(bot_fb, ev_fb, "nba:chk")
    assert "Variolink Esthetic" in search_fb.call_args.args[0][0]


@pytest.mark.asyncio
async def test_record_metric_hooks_and_ie_scope_in_validator_prompt(monkeypatch):
    recorded = []
    monkeypatch.setattr(runtime_guard, "record_metric", lambda name, detail="": recorded.append((name, detail)), raising=False)

    # 1. verify_query_hits inside _run_validator_verify_search
    with patch("blocking_tools.keenable_multi_search_sync", return_value=("Some snippet", ["https://example.org/"])):
        out_s = await assistant._run_validator_verify_search("Biodentine setting time IFU")
    assert out_s == "Some snippet"
    assert ("verify_query_hits", "Biodentine setting time IFU") in recorded

    # 2. validator_unavailable hook
    with patch.object(assistant, "generate_gemini_text_async", AsyncMock(return_value=(None, "503_down"))):
        ok_u, reason_u = await assistant.check_response_quality(
            ["Врач: Какая тактика при пульпите зуба 36?"],
            "Показана эндодонтическая обработка канала с изоляцией коффердамом.",
            invited=True,
            target_lang="ru",
        )
    assert ok_u is True and "validator_unavailable" in reason_u
    assert any(k == "validator_unavailable" and "503_down" in v for k, v in recorded)

    # 3. validator_reject:<category> hook + scoped IE prophylaxis rule in prompt
    captured_prompts = []

    async def _fake_reject(prompt, ctx, timeout=120.0):
        captured_prompts.append(prompt)
        return SimpleNamespace(text='{"risk_note":"risk","ok":false,"category":"clinical","reason":"неверный торк"}'), None

    with patch.object(assistant, "generate_gemini_text_async", side_effect=_fake_reject):
        ok_r, reason_r = await assistant.check_response_quality(
            ["Врач: Какой торк у имплантата?"],
            "Используйте торк 90 Нсм.",
            invited=True,
            target_lang="ru",
        )
    assert ok_r is False and "неверный торк" in reason_r
    assert ("validator_reject:clinical", "неверный торк") in recorded
    assert captured_prompts and "клиндамицин запрещён именно для профилактики ИЭ" in captured_prompts[0]
    assert "при эмфиземе/OAC он допустим" in captured_prompts[0]


@pytest.mark.asyncio
async def test_record_metric_missing_does_not_crash(monkeypatch):
    if hasattr(runtime_guard, "record_metric"):
        monkeypatch.delattr(runtime_guard, "record_metric", raising=False)
    with patch("blocking_tools.keenable_multi_search_sync", return_value=("Snippet ok", [])):
        assert await assistant._run_validator_verify_search("MTA apical plug") == "Snippet ok"


def test_build_pm_contextual_markup_chk_button_rules():
    # Deep reply >= 900 -> row 2 has [043/у, Памятка, Сверить]
    m_900 = assistant.build_pm_contextual_markup("пульпит", include_case_actions=True, reply_text="А" * 920)
    assert len(m_900) == 2
    assert [b.data for b in m_900[1]] == [b"nba:rec", b"nba:memo", b"nba:chk"]

    # 600..899 without verify_query stays compact (1 row); with verify_query adds row 2 [Сверить]
    m_700 = assistant.build_pm_contextual_markup("пульпит", include_case_actions=True, reply_text="А" * 700)
    assert len(m_700) == 1
    m_700_vq = assistant.build_pm_contextual_markup("пульпит", include_case_actions=True, reply_text="А" * 700, has_verify_query=True)
    assert len(m_700_vq) == 2 and [b.data for b in m_700_vq[1]] == [b"nba:chk"]

    # 200..599 with verify_query appends inline
    m_300_vq = assistant.build_pm_contextual_markup("пульпит", include_case_actions=True, reply_text="А" * 300, has_verify_query=True)
    assert len(m_300_vq) == 1 and m_300_vq[0][-1].data == b"nba:chk"

    # X-ray >= 900 gets Сверить on row 3; X-ray < 300 keeps single filter button
    m_xr_900 = assistant.build_pm_contextual_markup("рентген", msg_id=12, is_xray=True, include_case_actions=True, reply_text="А" * 950)
    assert len(m_xr_900) == 3 and m_xr_900[2][-1].data == b"nba:chk"
    m_xr_short = assistant.build_pm_contextual_markup("рентген", msg_id=12, is_xray=True, include_case_actions=True, reply_text="коротко")
    assert len(m_xr_short) == 1 and m_xr_short[0][0].data == b"xray_filt:12"

    # _save_sent_verify_query guards invalid IDs
    assistant._save_sent_verify_query(1, True, "valid query")
    assistant._save_sent_verify_query(1, 0, "valid query")
    assistant._save_sent_verify_query(1, None, "valid query")
    assert len(assistant._SENT_VERIFY_QUERIES) == 0


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
