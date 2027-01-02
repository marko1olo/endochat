# -*- coding: utf-8 -*-
"""
Unit tests verifying real production quality & reliability fixes across:
- summarizer.py: self-correction preservation (0,45 -> 0,045), timestamps,
  preliminary media caption framing, prompt grounding (10x typos, 99% overclaims,
  quiet/holiday window no-recycle, hyperDENT fidelity, strict HTML vs *italic* / >),
  and silent except hygiene.
- group_pm_linker.py: threaded context preservation (msg_id, timestamps, self-reply),
  longer text retention (<=480 chars), preliminary media caption framing,
  exact software/brand grounding (hyperDENT != Exocad) across triage, dispute, and teaser.
- tg_safety.py: permanent dead-recipient suppression in notify_admins
  (InputUserDeactivatedError / UserDeactivatedError) without affecting live admins
  or non-permanent errors.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import assistant  # noqa: E402
import config  # noqa: E402
import database  # noqa: E402
import group_pm_linker  # noqa: E402
import summarizer  # noqa: E402
import tg_safety  # noqa: E402


class _CaptureHandler(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def _make_logger(name: str) -> tuple[logging.Logger, _CaptureHandler]:
    log = logging.getLogger(name)
    log.handlers = []
    log.setLevel(logging.DEBUG)
    log.propagate = False
    handler = _CaptureHandler()
    log.addHandler(handler)
    return log, handler


# ---------------------------------------------------------------------------
# 1. summarizer.py: filter_useful_messages & _build_summary_log
# ---------------------------------------------------------------------------

def test_filter_useful_messages_keeps_self_corrections_and_drops_flood():
    base = datetime(2026, 12, 31, 14, 12, 0)
    msgs = [
        # Original clinical message with 10x typo
        (189352, "Анна", "anna", "Зеленая зона 0, желтая 0,45 на контроле прилегания", None, base, None, None, 1001, None),
        # Same-author self-correction via reply_to (no dental vocab, no ?)
        (189366, "Анна", "anna", "Ошиблась, 0,045", None, base + timedelta(minutes=6), 189352, None, 1001, None),
        # Same-author unthreaded numeric correction within 30 min
        (189370, "Анна", "anna", "Точнее 0,045 мм", None, base + timedelta(minutes=12), None, None, 1001, None),
        # Digits-only reply to useful message (is_trivial_message returns True, must still be kept!)
        (189371, "Анна", "anna", "0,045", None, base + timedelta(minutes=13), 189352, None, 1001, None),
        # Trivial flood reply must still be dropped
        (189372, "Борис", "boris", "ага", None, base + timedelta(minutes=14), 189352, None, 1002, None),
        # Unthreaded numeric message from a DIFFERENT author must NOT be auto-kept
        (189373, "Виктор", "viktor", "Встреча в 19:00", None, base + timedelta(minutes=15), None, None, 1003, None),
        # Unthreaded numeric message from same author >30 min later must NOT be auto-kept
        (189374, "Анна", "anna", "Приехала в 16:00", None, base + timedelta(minutes=90), None, None, 1001, None),
        # Reply chain: non-trivial correction replying to a kept follow-up
        (189375, "Борис", "boris", "Подтверждаю, желтая зона в допуске", None, base + timedelta(minutes=16), 189366, None, 1002, None),
    ]
    kept = summarizer.filter_useful_messages(msgs)
    kept_ids = [m[0] for m in kept]
    assert kept_ids == [189352, 189366, 189370, 189371, 189375]


def test_build_summary_log_preserves_timestamps_self_reply_and_prelim_media_flag():
    t0 = datetime(2026, 12, 31, 14, 12, 0)
    msgs = [
        (
            189352, "Анна", "anna",
            "Зеленая зона 0, желтая 0,45 на контроле прилегания коронки 2.6",
            "Цветовая карта прилегания коронки, зона 0,45",
            t0, None, "https://img3.pixhost.to/images/1/a.jpg", 1001, "Карта прилегания 2.6",
        ),
        (
            189366, "Анна", "anna",
            "Ошиблась, 0,045",
            None,
            t0 + timedelta(minutes=6), 189352, None, 1001, None,
        ),
        (
            189380, "Дмитрий", "dmitry",
            "На каком пороге калибровали?",
            None,
            t0 + timedelta(minutes=10), 189352, None, 1002, None,
        ),
    ]

    async def _run():
        with patch.object(database, "get_texts_by_ids", AsyncMock(return_value={189352: ("Анна", "Зеленая зона 0, желтая 0,45")})):
            daily_log, *_ = await summarizer._build_summary_log(
                msgs,
                header="ЛОГ:\n\n",
                include_date=False,
            )
            weekly_log, *_ = await summarizer._build_summary_log(
                msgs,
                header="НЕДЕЛЯ:\n\n",
                include_date=True,
                media_prefix_template="[К MSG_{m_id} прикреплено ФОТО/ВИДЕО — предварительное автоописание; при расхождении приоритет у текста и поправок автора: {desc}]\n",
            )
        return daily_log, weekly_log

    daily_log, weekly_log = asyncio.run(_run())

    # Daily keeps HH:MM timestamps, self-reply tag, cross-author reply tag, preliminary media caveat
    assert "MSG_189352 | 14:12 | Анна:" in daily_log
    assert "MSG_189366 | 14:18 | Анна: (Ответ себе / уточнение к MSG_189352) Ошиблась, 0,045" in daily_log
    assert "MSG_189380 | 14:22 | Дмитрий: (Ответ Анна, MSG_189352) На каком пороге калибровали?" in daily_log
    assert "предварительное автоописание" in daily_log
    assert "приоритет у текста и поправок автора" in daily_log

    # Weekly keeps DD.MM HH:MM timestamps and drops misleading [ВАЖНО: ...] prefix
    assert "MSG_189352 | 31.12 14:12 | Анна:" in weekly_log
    assert "MSG_189366 | 31.12 14:18 | Анна: (Ответ себе / уточнение к MSG_189352) Ошиблась, 0,045" in weekly_log
    assert "[ВАЖНО:" not in weekly_log
    assert "ФОТО/ВИДЕО — предварительное автоописание" in weekly_log


def test_build_summary_log_logs_invalid_sender_id(caplog):
    msgs = [
        (501, "Анна", "anna", "Кейс по каналу 3.6", None, datetime(2026, 12, 31, 9, 5), None, None, "not_an_int", None),
    ]
    with caplog.at_level(logging.DEBUG, logger="summarizer"):
        with patch.object(database, "get_texts_by_ids", AsyncMock(return_value={})):
            log_text, *_ = asyncio.run(summarizer._build_summary_log(msgs, header="H:\n", include_date=False))
    assert "MSG_501 | 09:05 | Анна: Кейс по каналу 3.6" in log_text
    assert any("Invalid sender_id" in r.message for r in caplog.records)


def test_daily_and_weekly_prompts_include_correction_transcript_and_grounding_rules(tmp_path):
    t0 = datetime(2026, 12, 31, 14, 12, 0)
    msgs = [
        (189352, "Анна", "anna", "Коллеги, проверка посадки коронки 2.6 в hyperDENT: зеленая зона 0, желтая 0,45.", "Предварительный подпись 0,45", t0, None, None, 1001, None),
        (189366, "Анна", "anna", "Ошиблась, 0,045", None, t0 + timedelta(minutes=6), 189352, None, 1001, None),
        (189370, "Игорь", "igor", "Какой зазор задаете в hyperDENT — 0.25-0.80?", None, t0 + timedelta(minutes=10), 189352, None, 1002, None),
    ]
    captured: dict[str, str] = {}

    async def fake_gen(prompt, kind, chat_id, topic_id, msg_count, prompt_chars):
        captured[kind] = prompt
        return SimpleNamespace(text="# 🎯 КЛИНИЧЕСКИЙ ФОКУС ДНЯ: Проверка коронки 2.6\nКороткая сводка.")

    class StubClient:
        async def get_messages(self, chat_id, limit=None):
            return []

        async def send_message(self, chat_id, text, **params):
            return SimpleNamespace(id=101, date=t0)

        async def send_file(self, chat_id, file_path, **params):
            return SimpleNamespace(id=102, date=t0)

        async def pin_message(self, chat_id, message_id, notify=False):
            return None

    pdf_file = tmp_path / "d.pdf"
    pdf_file.write_bytes(b"%PDF-1.4\n" + b"0" * 500)

    async def _run():
        with patch.object(summarizer, "_generate_text_singleflight", fake_gen), \
             patch.object(summarizer, "create_telegraph_page_async", AsyncMock(return_value=("https://telegra.ph/t", None))), \
             patch("digest_pdf.generate_digest_pdf", AsyncMock(return_value=str(pdf_file))), \
             patch("runtime_guard.write_summary_status"), \
             patch("runtime_guard.clear_summary_status"), \
             patch("user_memory.format_users_chunk_context", AsyncMock(return_value="")), \
             patch.object(database, "get_texts_by_ids", AsyncMock(return_value={189352: ("Анна", "...")})), \
             patch.object(database, "save_bot_sent_message", AsyncMock()), \
             patch.object(database, "save_message", AsyncMock()):
            await summarizer.process_summary_batch(msgs, StubClient(), -100111, msg_count=len(msgs))
            await summarizer.process_weekly_batch(msgs, StubClient(), -100111)

    asyncio.run(_run())

    for kind in ("daily", "weekly"):
        prompt = captured[kind]
        assert "MSG_189352" in prompt and "MSG_189366" in prompt
        assert "Ошиблась, 0,045" in prompt
        assert "Ответ себе / уточнение к MSG_189352" in prompt
        assert "предварительное автоописание" in prompt
        assert "самопоправ" in prompt.lower()
        assert "опечатку в разряде" in prompt.lower() or "без единиц" in prompt.lower()
        assert "гипербол" in prompt.lower()
        assert "без подмены на" in prompt.lower()
        assert "прошлые выпуски" in prompt or "прошлых выпусков" in prompt
        assert "*italic*" in prompt and "<i>" in prompt
        assert "<blockquote>" in prompt
        assert "[ВАЖНО:" not in prompt


# ---------------------------------------------------------------------------
# 2. group_pm_linker.py: hyperDENT grounding, mini-threads, self-corrections
# ---------------------------------------------------------------------------

def test_group_pm_linker_extract_preserves_ts_longer_text_and_prelim_media():
    now_msk = datetime(2026, 12, 31, 15, 0, 0)
    now_utc = now_msk - timedelta(hours=3)
    long_prefix = "Коллеги, подскажите по стратегии черновой и чистовой фрезеровки циркония и титана на пятиосевом станке. " * 3
    full_text = long_prefix + "Работаем именно в hyperDENT («Хайпердент»), а не в другом CAM."
    assert len(full_text) > 320 and len(full_text) < 480

    rows = [
        {
            "msg_id": 2304,
            "sender_id": 501,
            "sender_name": "Д-р Кравцов",
            "sender_username": "kravtsov",
            "text": full_text,
            "media_description": "Скриншот траектории инструмента",
            "date": (now_utc - timedelta(minutes=20)).strftime("%Y-%m-%d %H:%M:%S"),
            "reply_to_msg_id": None,
        },
        {
            "msg_id": 2305,
            "sender_id": 501,
            "sender_name": "Д-р Кравцов",
            "sender_username": "kravtsov",
            "text": "Поправка: шаг 0,045, а не 0,45.",
            "media_description": "",
            "date": (now_utc - timedelta(minutes=16)).strftime("%Y-%m-%d %H:%M:%S"),
            "reply_to_msg_id": 2304,
        },
    ]
    extracted = group_pm_linker._extract_recent_group_messages(rows, now_msk)
    assert len(extracted) == 2
    assert "hyperDENT" in extracted[0]["text"]
    assert extracted[0]["ts_label"] != ""
    assert extracted[1]["ts_label"] != ""

    thread = group_pm_linker._format_thread_lines(extracted, limit=10, include_uid=True)
    assert "msg_id=2304" in thread and "uid=501" in thread and "t=" in thread
    assert "ответ/уточнение себе" in thread
    assert "0,045" in thread


def test_group_pm_linker_prompts_ground_hyperdent_and_thread_corrections(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "linker_gt.db"))
    monkeypatch.setattr(config, "SOURCE_CHAT_ID", -1001617420995)
    monkeypatch.setattr(config, "BOT_ID", 7971556097)
    state_path = tmp_path / "assistant_state.json"
    monkeypatch.setattr(assistant, "STATE_PATH", str(state_path))
    monkeypatch.setattr(assistant, "STATE_TMP_PATH", str(state_path) + ".tmp")
    monkeypatch.setattr(assistant, "STATE_BAK_PATH", str(state_path) + ".bak")
    group_pm_linker._DISPUTE_THREAD_CACHE.clear()
    group_pm_linker._NOTIFIED_MSG_CACHE.clear()
    group_pm_linker._USER_LAST_NOTIFIED.clear()
    group_pm_linker._UNREACHABLE_USER_CACHE.clear()

    now_msk = datetime(2026, 12, 31, 14, 0, 0)
    now_aware = now_msk.replace(tzinfo=timezone(timedelta(hours=3)))
    state_path.write_text(
        json.dumps({
            "pm_pings": {
                "101": {"bot_id": 7971556097, "last_activity": (now_msk - timedelta(days=2)).isoformat()},
                "102": {"bot_id": 7971556097, "last_activity": (now_msk - timedelta(days=2)).isoformat()},
                "201": {"bot_id": 7971556097, "last_activity": (now_msk - timedelta(days=3)).isoformat()},
            }
        }, ensure_ascii=False),
        encoding="utf-8",
    )

    prompts_seen: list[tuple[str, str]] = []

    async def fake_llm(prompt, ctx, timeout=30.0):
        kind = ctx.get("kind", "")
        prompts_seen.append((kind, prompt))
        if kind == "pm_ping_triage":
            return SimpleNamespace(text=json.dumps({
                "is_dispute_or_gold": True,
                "mode": "dispute",
                "topic": "Стратегии фрезеровки в hyperDENT (Хайпердент)",
                "dispute_summary": "Сравнение шага 0,045 и подачи в hyperDENT при фрезеровке балки.",
                "root_msg_id": 2304,
                "participant_ids": [101, 102],
                "specialty_tags": ["ортопедия"],
            }, ensure_ascii=False)), None
        if "участникам спора" in prompt:
            return SimpleNamespace(
                text="В чате разбирается стратегия обработки балки в <b>hyperDENT</b>. При уточнённом шаге 0,045 чистовой проход снижает вибрацию и сколы по краю."
            ), None
        return SimpleNamespace(
            text="В чате сейчас разбирают режимы фрезеровки в <b>hyperDENT</b> с поправкой шага до 0,045."
        ), None

    class FakeBot:
        async def send_message(self, entity=None, message=None, buttons=None, **kw):
            return SimpleNamespace(id=555)

    async def _run():
        await database.init_db()
        for uid in (101, 102, 201):
            await database.save_pm_message(uid, "User", "Вопрос по CAD/CAM балке")
        await database.save_user_memory(201, specialty="Ортопед", clinical_summary="Протезирование и CAM")

        import sqlite3

        await database.save_message(2304, 101, "Д-р Кравцов", "kr", "Кто настраивал стратегии в Хайпердент (hyperDENT) с шагом 0,45?", now_aware - timedelta(minutes=25), has_media=True, media_type="photo")
        with sqlite3.connect(config.DB_PATH) as conn:
            conn.execute("UPDATE messages SET media_description = ? WHERE msg_id = ?", ("Скрин траектории 0,45", 2304))
            conn.commit()
        await database.save_message(2305, 101, "Д-р Кравцов", "kr", "Ошибся, 0,045 в hyperDENT!", now_aware - timedelta(minutes=22), reply_to_msg_id=2304)
        await database.save_message(2306, 102, "Д-р Смирнова", "sm", "В hyperDENT лучше ставить 0,045 на чистовом, иначе край скалывает.", now_aware - timedelta(minutes=15), reply_to_msg_id=2305)

        async def fake_decision(_evidence, questions, timeout=10.0):
            if "batch_kind" in questions:
                return {"batch_kind": {"choice": "dispute"}}, None
            return {k: {"noul": 0.95} for k in questions}, None

        with patch("group_pm_linker.generate_gemini_text_async", side_effect=fake_llm), \
             patch("group_pm_linker.create_decision_async", new=AsyncMock(side_effect=fake_decision)), \
             patch("assistant.is_ping_quiet_hours", return_value=False), \
             patch("assistant.get_msk_now", return_value=now_msk):
            return await group_pm_linker.evaluate_and_send_dispute_and_highlight_pings(FakeBot(), now=now_msk)

    res = asyncio.run(_run())
    assert res["status"] == "sent"
    assert len(prompts_seen) == 3

    for kind, prompt in prompts_seen:
        assert "hyperDENT" in prompt
        assert "без подмены на аналоги" in prompt.lower()
        assert "ответ/уточнение себе" in prompt
        assert "t=" in prompt
        assert "предв. описание" in prompt
        assert "Ошибся, 0,045" in prompt
        if kind == "pm_ping":
            assert "*italic*" in prompt


# ---------------------------------------------------------------------------
# 3. tg_safety.py: permanent dead-recipient suppression in notify_admins
# ---------------------------------------------------------------------------

class InputUserDeactivatedError(Exception):
    pass


class UserDeactivatedError(Exception):
    pass


class UserIsBlockedError(Exception):
    pass


def test_notify_admins_suppresses_deactivated_account_after_single_loud_log():
    tg_safety.reset_cooldowns()
    log, handler = _make_logger("test_tg_safety.dead_admin")
    calls: list[int] = []

    class FakeClient:
        async def send_message(self, entity=None, message=None, **kwargs):
            calls.append(entity)
            if entity == 9001:
                raise InputUserDeactivatedError("The specified user was deleted")
            if entity == 9003:
                raise UserDeactivatedError("User account deactivated")
            return SimpleNamespace(id=777)

    client = FakeClient()

    # 1st alert: dead admins 9001/9003 attempted once, loudly logged, healthy 9002 delivered
    res1 = asyncio.run(tg_safety.notify_admins(client, [9001, 9002, 9003], "alert 1", op="anti_spam:alert", logger=log))
    assert res1 == {9001: False, 9002: True, 9003: False}
    assert calls == [9001, 9002, 9003]
    deact_errors = [r for r in handler.records if r.levelno == logging.ERROR and "permanently deactivated" in r.getMessage()]
    assert len(deact_errors) == 2

    # 2nd and 3rd alerts: dead admins skipped completely, healthy admin 9002 STILL delivered every time
    calls.clear()
    handler.records.clear()
    res2 = asyncio.run(tg_safety.notify_admins(client, [9001, 9002, 9003], "alert 2", op="anti_spam:alert", logger=log))
    res3 = asyncio.run(tg_safety.notify_admins(client, [9001, 9002, 9003], "alert 3", op="anti_spam:alert", logger=log))
    assert res2 == {9001: False, 9002: True, 9003: False}
    assert res3 == {9001: False, 9002: True, 9003: False}
    assert calls == [9002, 9002]
    assert [r for r in handler.records if r.levelno >= logging.WARNING] == []

    # After reset_cooldowns() (simulating cooldown expiry / restart), dead admin is probed again
    tg_safety.reset_cooldowns()
    calls.clear()
    res4 = asyncio.run(tg_safety.notify_admins(client, [9001, 9002], "alert 4", op="anti_spam:alert", logger=log))
    assert res4 == {9001: False, 9002: True}
    assert calls == [9001, 9002]
    tg_safety.reset_cooldowns()


def test_notify_admins_does_not_suppress_blocked_or_live_admins():
    tg_safety.reset_cooldowns()
    log, _ = _make_logger("test_tg_safety.blocked_admin")
    calls: list[int] = []
    state = {"unblocked": False}

    class FakeClient:
        async def send_message(self, entity=None, message=None, **kwargs):
            calls.append(entity)
            if entity == 8001 and not state["unblocked"]:
                raise UserIsBlockedError("User blocked bot")
            return SimpleNamespace(id=888)

    client = FakeClient()
    res1 = asyncio.run(tg_safety.notify_admins(client, [8001, 8002], "alert 1", logger=log))
    assert res1 == {8001: False, 8002: True}

    # Not suppressed because UserIsBlockedError is NOT permanent account deletion
    state["unblocked"] = True
    calls.clear()
    res2 = asyncio.run(tg_safety.notify_admins(client, [8001, 8002], "alert 2", logger=log))
    assert res2 == {8001: True, 8002: True}
    assert calls == [8001, 8002]
    tg_safety.reset_cooldowns()
