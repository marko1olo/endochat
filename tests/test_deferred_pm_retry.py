# -*- coding: utf-8 -*-
"""Unit & integration tests for persistent deferred_pm_jobs retry queue (WAL-safe, zero network)."""

from __future__ import annotations

import asyncio
import os
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import assistant
import config
import database
import main as bot_main
import tg_safety


_DEV_JARGON_FORBIDDEN_RE = re.compile(
    r"(?i)\b(?:llm|api|gemini|deepseek|groq|agentrouter|timeout|sqlite|wal|telethon|rag|fts5)\b"
)


def _utc_offset(seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).strftime("%Y-%m-%d %H:%M:%S")


def _parse_ts(ts: str) -> datetime:
    return datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


def _set_job_fields(job_id: int, **fields) -> None:
    cols = ", ".join(f"{k} = ?" for k in fields)
    vals = list(fields.values()) + [job_id]
    with database._connection() as db:
        db.execute(f"UPDATE deferred_pm_jobs SET {cols} WHERE id = ?", vals)


def _get_job_row(job_id: int) -> dict:
    with database._connection() as db:
        row = db.execute(
            f"SELECT {database._DEFERRED_PM_SELECT_COLS} FROM deferred_pm_jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
    assert row is not None
    return database._row_to_deferred_pm_job(row)


def _get_pm_messages(user_id: int) -> list[tuple]:
    with database._connection() as db:
        return db.execute(
            "SELECT user_id, sender_name, text, message_kind, tg_msg_id FROM pm_messages WHERE user_id = ? ORDER BY id ASC",
            (user_id,),
        ).fetchall()


@pytest.mark.asyncio
async def test_enqueue_dedup_and_caps(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "deferred_dedup.db"))
    await database.init_db()

    huge_prompt = "P" * 260_000
    job1 = await database.enqueue_deferred_pm_job(
        chat_id=101,
        user_text="Боль в зубе 3.6 при накусывании",
        prompt_text=huge_prompt,
        reply_to_msg_id=501,
        context_msgs=[f"msg {i}" for i in range(25)],
        reference_text="ref body",
        target_lang="ru",
        has_media=True,
        media_description="Прицельный снимок 3.6",
        tool_grounding_ref="tool ref",
        delay_seconds=180,
        max_retries=3,
        ttl_seconds=7200,
    )
    row = _get_job_row(job1)
    assert row["status"] == "pending"
    assert row["retry_count"] == 0
    assert row["max_retries"] == 3
    assert row["has_media"] is True
    assert len(row["prompt_text"]) == database._DEFERRED_PM_MAX_PROMPT_CHARS
    assert len(row["context_msgs"]) == 20
    assert row["context_msgs"][-1] == "msg 24"
    delta_retry = (_parse_ts(row["next_retry_at"]) - _parse_ts(row["created_at"])).total_seconds()
    delta_ttl = (_parse_ts(row["expires_at"]) - _parse_ts(row["created_at"])).total_seconds()
    assert 178 <= delta_retry <= 182
    assert 7198 <= delta_ttl <= 7202

    # Dedup by (chat_id, reply_to_msg_id)
    job_dup_reply = await database.enqueue_deferred_pm_job(
        chat_id=101,
        user_text="Другой текст с тем же reply_to",
        prompt_text="prompt2",
        reply_to_msg_id=501,
    )
    assert job_dup_reply == job1

    # Dedup by (chat_id, user_text) within 600s even with different reply_to_msg_id
    job_dup_text = await database.enqueue_deferred_pm_job(
        chat_id=101,
        user_text="Боль в зубе 3.6 при накусывании",
        prompt_text="prompt3",
        reply_to_msg_id=502,
    )
    assert job_dup_text == job1

    # Different chat_id creates a separate job
    job_other_chat = await database.enqueue_deferred_pm_job(
        chat_id=202,
        user_text="Боль в зубе 3.6 при накусывании",
        prompt_text="prompt4",
        reply_to_msg_id=501,
    )
    assert job_other_chat != job1

    # Same (chat_id, user_text) older than 600s creates a new job
    _set_job_fields(job1, created_at=_utc_offset(-601))
    job_after_window = await database.enqueue_deferred_pm_job(
        chat_id=101,
        user_text="Боль в зубе 3.6 при накусывании",
        prompt_text="prompt5",
        reply_to_msg_id=503,
    )
    assert job_after_window not in (job1, job_other_chat)


@pytest.mark.asyncio
async def test_claim_recover_expire_and_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "deferred_lifecycle.db"))
    await database.init_db()

    # Future job must not be claimed yet
    future_id = await database.enqueue_deferred_pm_job(
        chat_id=11, user_text="future", prompt_text="p_future", delay_seconds=180, ttl_seconds=7200
    )
    assert await database.claim_due_deferred_pm_job() is None

    # Make due and verify atomic single claim
    _set_job_fields(future_id, next_retry_at=_utc_offset(-5))
    claimed = await database.claim_due_deferred_pm_job()
    assert claimed is not None and claimed["id"] == future_id
    assert claimed["status"] == "processing"
    assert await database.claim_due_deferred_pm_job() is None

    # Fresh processing row is NOT recovered; stale processing row IS recovered
    assert await database.recover_stuck_deferred_pm_jobs(stuck_seconds=600) == 0
    _set_job_fields(future_id, updated_at=_utc_offset(-601))
    assert await database.recover_stuck_deferred_pm_jobs(stuck_seconds=600) == 1
    assert _get_job_row(future_id)["status"] == "pending"
    reclaimed = await database.claim_due_deferred_pm_job()
    assert reclaimed is not None and reclaimed["id"] == future_id

    # Expired pending row is skipped by claim and returned once by expire_overdue_deferred_pm_jobs
    exp_id = await database.enqueue_deferred_pm_job(
        chat_id=22, user_text="expired", prompt_text="p_exp", delay_seconds=1, ttl_seconds=10
    )
    _set_job_fields(exp_id, next_retry_at=_utc_offset(-120), expires_at=_utc_offset(-10))
    assert await database.claim_due_deferred_pm_job() is None
    expired = await database.expire_overdue_deferred_pm_jobs()
    assert [j["id"] for j in expired] == [exp_id]
    assert expired[0]["status"] == "expired"
    assert await database.expire_overdue_deferred_pm_jobs() == []

    # Cleanup deletes only old done/failed/expired rows, keeps recent and pending
    done_id = await database.enqueue_deferred_pm_job(chat_id=33, user_text="old_done", prompt_text="p_d")
    fail_id = await database.enqueue_deferred_pm_job(chat_id=44, user_text="old_fail", prompt_text="p_f")
    keep_pending_id = await database.enqueue_deferred_pm_job(chat_id=55, user_text="old_pend", prompt_text="p_p")
    await database.mark_deferred_pm_done(done_id)
    await database.mark_deferred_pm_failed(fail_id, "boom")
    old_ts = _utc_offset(-15 * 86400)
    _set_job_fields(done_id, updated_at=old_ts)
    _set_job_fields(fail_id, updated_at=old_ts)
    _set_job_fields(keep_pending_id, updated_at=old_ts)

    deleted = await database.cleanup_old_deferred_pm_jobs(days=14)
    assert deleted == 2
    with database._connection() as db:
        remaining_ids = {r[0] for r in db.execute("SELECT id FROM deferred_pm_jobs").fetchall()}
    assert {future_id, exp_id, keep_pending_id}.issubset(remaining_ids)
    assert done_id not in remaining_ids
    assert fail_id not in remaining_ids


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("lang", "expected_lead"),
    [
        ("ru", "<b>Возвращаюсь с разбором вашего вопроса:</b>\n\n"),
        ("uk", "<b>Повертаюсь із розбором вашого питання:</b>\n\n"),
    ],
)
async def test_process_deferred_pm_job_happy_path(tmp_path, monkeypatch, lang, expected_lead):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / f"deferred_happy_{lang}.db"))
    await database.init_db()

    job_id = await database.enqueue_deferred_pm_job(
        chat_id=777,
        user_text="Тактика при перфорации фуркации 4.6",
        prompt_text="Системный промпт кейса 4.6",
        reply_to_msg_id=9001,
        context_msgs=["Врач (сейчас): Тактика при перфорации фуркации 4.6"],
        reference_text="MTA / Biodentine reference",
        target_lang=lang,
        tool_grounding_ref="grounding snippet",
    )
    job = _get_job_row(job_id)

    mock_resp = SimpleNamespace(
        text="Изоляция коффердамом, остановка кровотечения 0.9% NaCl, закрытие дефекта Biodentine."
    )
    captured_send = {}

    async def fake_send(_client, cid, text, **kwargs):
        captured_send.update({"chat_id": cid, "text": text, "kwargs": kwargs})
        return SimpleNamespace(ok=True, value=SimpleNamespace(id=12345))

    with (
        patch.object(assistant, "generate_gemini_text_async", new=AsyncMock(return_value=(mock_resp, None))) as mock_gen,
        patch.object(assistant, "check_response_quality", new=AsyncMock(return_value=(True, "ok"))) as mock_val,
        patch.object(assistant, "send_message_chunks_async", new=fake_send),
    ):
        result = await assistant.process_deferred_pm_job(object(), job)

    assert result == "done"
    assert mock_gen.await_count == 1
    gen_args, gen_kwargs = mock_gen.await_args
    assert gen_args[0] == "Системный промпт кейса 4.6"
    assert gen_args[1]["enable_web_tools"] is False
    assert gen_kwargs["timeout"] == 240.0
    assert mock_val.await_count == 1
    assert mock_val.await_args.kwargs["invited"] is True
    assert mock_val.await_args.kwargs["target_lang"] == lang

    assert captured_send["chat_id"] == 777
    assert captured_send["text"].startswith(expected_lead)
    assert "Biodentine" in captured_send["text"]
    assert captured_send["kwargs"]["parse_mode"] == "html"
    assert captured_send["kwargs"]["reply_to"] == 9001
    assert not _DEV_JARGON_FORBIDDEN_RE.search(captured_send["text"])

    assert _get_job_row(job_id)["status"] == "done"
    pm_rows = _get_pm_messages(777)
    assert len(pm_rows) == 1
    assert pm_rows[0][1] == "Assistant"
    assert pm_rows[0][3] == "pm_reply_deferred"
    assert pm_rows[0][4] == 12345


@pytest.mark.asyncio
async def test_process_deferred_pm_job_backoff_and_exhaustion(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "deferred_retry.db"))
    await database.init_db()

    assert assistant.DEFERRED_PM_BACKOFFS == (180, 600, 1800)

    # Verify post-enqueue backoff progression 600 -> 1800 -> 1800 -> failed when max_retries=4
    # (initial 180s delay was already spent on enqueue)
    job_id = await database.enqueue_deferred_pm_job(
        chat_id=888,
        user_text="Сложный кейс перелечивания",
        prompt_text="prompt",
        max_retries=4,
    )
    sent_notices: list[str] = []

    async def fake_tg_send(_client, cid, text, **_kwargs):
        sent_notices.append(text)
        return tg_safety.TgOutcome(ok=True, chat_id=cid, op="test", value=SimpleNamespace(id=55))

    with (
        patch.object(assistant, "generate_gemini_text_async", new=AsyncMock(return_value=(None, "provider_503"))),
        patch.object(tg_safety, "send_message", new=fake_tg_send),
    ):
        for expected_retry, expected_backoff in ((1, 600), (2, 1800), (3, 1800)):
            before = datetime.now(timezone.utc)
            res = await assistant.process_deferred_pm_job(object(), _get_job_row(job_id))
            assert res == "retry"
            row = _get_job_row(job_id)
            assert row["status"] == "pending"
            assert row["retry_count"] == expected_retry
            diff = (_parse_ts(row["next_retry_at"]) - before).total_seconds()
            assert expected_backoff - 3 <= diff <= expected_backoff + 5
            assert sent_notices == []

        # Final attempt exhausts max_retries=4
        res_final = await assistant.process_deferred_pm_job(object(), _get_job_row(job_id))
        assert res_final == "failed"

    row_final = _get_job_row(job_id)
    assert row_final["status"] == "failed"
    assert "provider_503" in row_final["last_error"]
    assert len(sent_notices) == 1
    assert not _DEV_JARGON_FORBIDDEN_RE.search(sent_notices[0])
    pm_rows = _get_pm_messages(888)
    assert len(pm_rows) == 1
    assert pm_rows[0][3] == "pm_deferred_failed"

    # Default max_retries=3: enqueue(180s) -> retry1(+600s) -> retry2(+1800s) -> failed
    job3 = await database.enqueue_deferred_pm_job(
        chat_id=889, user_text="Кейс с 3 попытками", prompt_text="prompt3", max_retries=3
    )
    sent3: list[str] = []

    async def fake_tg_send3(_client, cid, text, **_kwargs):
        sent3.append(text)
        return tg_safety.TgOutcome(ok=True, chat_id=cid, op="test", value=SimpleNamespace(id=56))

    with (
        patch.object(assistant, "generate_gemini_text_async", new=AsyncMock(return_value=(None, "timeout_err"))),
        patch.object(tg_safety, "send_message", new=fake_tg_send3),
    ):
        t0 = datetime.now(timezone.utc)
        assert await assistant.process_deferred_pm_job(object(), _get_job_row(job3)) == "retry"
        d1 = (_parse_ts(_get_job_row(job3)["next_retry_at"]) - t0).total_seconds()
        assert 597 <= d1 <= 605
        t1 = datetime.now(timezone.utc)
        assert await assistant.process_deferred_pm_job(object(), _get_job_row(job3)) == "retry"
        d2 = (_parse_ts(_get_job_row(job3)["next_retry_at"]) - t1).total_seconds()
        assert 1797 <= d2 <= 1805
        assert await assistant.process_deferred_pm_job(object(), _get_job_row(job3)) == "failed"
    assert len(sent3) == 1
    assert _get_job_row(job3)["status"] == "failed"


@pytest.mark.asyncio
async def test_deferred_media_roundtrip_and_cleanup(tmp_path, monkeypatch):
    import base64

    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "deferred_media.db"))
    await database.init_db()

    raw_bytes = b"\xff\xd8\xff\xe0MOCKJPEGDATA123456"
    img_url = "data:image/jpeg;base64," + base64.b64encode(raw_bytes).decode("ascii")
    job_id = await database.enqueue_deferred_pm_job(
        chat_id=901,
        user_text="Оцени валики",
        prompt_text="prompt_with_photos",
        has_media=True,
        media_description="Описание фото",
        max_retries=2,
    )
    assert assistant._save_deferred_media(job_id, [img_url]) == 1
    media_dir = assistant._deferred_media_dir()
    assert len(list(os.listdir(media_dir))) == 1

    seen_ctx = {}

    async def fake_gen(_prompt, ctx, **_kwargs):
        seen_ctx.update(ctx)
        return SimpleNamespace(text="Края валиков ровные, ориентируйтесь на центральное соотношение."), None

    async def fake_send_chunks(_client, cid, text, **_kwargs):
        return tg_safety.TgOutcome(ok=True, chat_id=cid, op="test", value=SimpleNamespace(id=777))

    with (
        patch.object(assistant, "generate_gemini_text_async", new=fake_gen),
        patch.object(assistant, "check_response_quality", new=AsyncMock(return_value=(True, "ok"))),
        patch.object(assistant, "send_message_chunks_async", new=fake_send_chunks),
    ):
        res = await assistant.process_deferred_pm_job(object(), _get_job_row(job_id))
    assert res == "done"
    assert seen_ctx.get("has_media") is True
    assert seen_ctx.get("image_urls") == [img_url]
    # Files cleaned up after completion
    assert [n for n in os.listdir(media_dir) if n.startswith(f"{job_id}_")] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_name", "user_text", "draft_text", "val_result", "expected_err_part"),
    [
        (
            "toxic",
            "Пульпит 3.6",
            "Поставьте мышьяк в полость зуба на 3 дня для девитализации.",
            (True, "ok"),
            "toxic_practice_detected",
        ),
        (
            "pediatric",
            "Ребёнку 5 лет, вес 12 кг, сколько карпул артикаина 4% можно ввести?",
            "Можно ввести 2 карпулы артикаина 4% для полного обезболивания.",
            (True, "ok"),
            "pediatric_",
        ),
        (
            "anatomy",
            "Эндодонтия зуба 1.6",
            "В зубе 1.6 тщательно расширьте язычный канал и проверьте язычную стенку.",
            (True, "ok"),
            "anatomy_violation",
        ),
        (
            "validator_reject",
            "Удаление 2.8",
            "Выполните элевацию и осмотр лунки, затем приложите холод.",
            (False, "clinical_hallucination"),
            "validator_rejected",
        ),
    ],
)
async def test_process_deferred_pm_job_rejects_unsafe_drafts(
    tmp_path, monkeypatch, case_name, user_text, draft_text, val_result, expected_err_part
):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / f"deferred_unsafe_{case_name}.db"))
    await database.init_db()

    job_id = await database.enqueue_deferred_pm_job(
        chat_id=950,
        user_text=user_text,
        prompt_text="prompt",
        context_msgs=[f"Врач (сейчас): {user_text}"],
        max_retries=3,
    )
    mock_send = AsyncMock()
    with (
        patch.object(
            assistant,
            "generate_gemini_text_async",
            new=AsyncMock(return_value=(SimpleNamespace(text=draft_text), None)),
        ),
        patch.object(assistant, "check_response_quality", new=AsyncMock(return_value=val_result)),
        patch.object(assistant, "send_message_chunks_async", new=mock_send),
    ):
        res = await assistant.process_deferred_pm_job(object(), _get_job_row(job_id))

    assert res == "retry"
    assert mock_send.await_count == 0
    row = _get_job_row(job_id)
    assert row["status"] == "pending"
    assert row["retry_count"] == 1
    assert expected_err_part in row["last_error"]


@pytest.mark.asyncio
async def test_deferred_pm_worker_respects_user_lock_and_notifies_expired(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "deferred_worker.db"))
    await database.init_db()

    # 1 due job whose chat_id lock is busy
    locked_chat_id = 3001
    busy_id = await database.enqueue_deferred_pm_job(
        chat_id=locked_chat_id,
        user_text="Вопрос пока врач в активном диалоге",
        prompt_text="prompt_busy",
        delay_seconds=1,
    )
    _set_job_fields(busy_id, next_retry_at=_utc_offset(-5))

    # 1 expired job waiting for notification
    exp_chat_id = 3002
    exp_id = await database.enqueue_deferred_pm_job(
        chat_id=exp_chat_id,
        user_text="Истёкший вопрос",
        prompt_text="prompt_exp",
        target_lang="uk",
        delay_seconds=1,
        ttl_seconds=10,
    )
    _set_job_fields(exp_id, next_retry_at=_utc_offset(-120), expires_at=_utc_offset(-5))

    # Ensure clean lock state and acquire lock for locked_chat_id
    lock = bot_main._pm_user_lock(locked_chat_id)
    assert not lock.locked()
    await lock.acquire()
    sent_expired: list[tuple[int, str]] = []

    async def fake_tg_send(_client, cid, text, **_kwargs):
        sent_expired.append((cid, text))
        return tg_safety.TgOutcome(ok=True, chat_id=cid, op="test", value=SimpleNamespace(id=99))

    mock_process = AsyncMock()
    try:
        with (
            patch.object(assistant, "process_deferred_pm_job", new=mock_process),
            patch.object(tg_safety, "send_message", new=fake_tg_send),
            patch.object(bot_main.asyncio, "sleep", new=AsyncMock(side_effect=asyncio.CancelledError)),
            pytest.raises(asyncio.CancelledError),
        ):
            await bot_main.deferred_pm_worker_task(object())
    finally:
        lock.release()

    # Busy job must NOT run and retry_count must stay 0 (requeued +30s)
    assert mock_process.await_count == 0
    busy_row = _get_job_row(busy_id)
    assert busy_row["status"] == "pending"
    assert busy_row["retry_count"] == 0
    diff = (_parse_ts(busy_row["next_retry_at"]) - datetime.now(timezone.utc)).total_seconds()
    assert 20 <= diff <= 35

    # Expired job must be marked expired with 1 jargon-free UK notice saved in pm_messages
    assert _get_job_row(exp_id)["status"] == "expired"
    assert len(sent_expired) == 1
    assert sent_expired[0][0] == exp_chat_id
    assert "не вдалося" in sent_expired[0][1]
    assert not _DEV_JARGON_FORBIDDEN_RE.search(sent_expired[0][1])
    exp_pm_rows = _get_pm_messages(exp_chat_id)
    assert len(exp_pm_rows) == 1
    assert exp_pm_rows[0][3] == "pm_deferred_expired"


@pytest.mark.asyncio
async def test_enqueue_captionless_photos_no_dedup_collision_and_migration(tmp_path, monkeypatch):
    import sqlite3

    db_path = tmp_path / "deferred_legacy.db"
    monkeypatch.setattr(config, "DB_PATH", str(db_path))

    # Simulate legacy table without media_fingerprint column
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE deferred_pm_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                reply_to_msg_id INTEGER,
                user_text TEXT NOT NULL,
                prompt_text TEXT NOT NULL,
                context_msgs_json TEXT,
                reference_text TEXT,
                target_lang TEXT NOT NULL DEFAULT 'ru',
                has_media INTEGER NOT NULL DEFAULT 0,
                media_description TEXT,
                tool_grounding_ref TEXT,
                retry_count INTEGER NOT NULL DEFAULT 0,
                max_retries INTEGER NOT NULL DEFAULT 3,
                next_retry_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                last_error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.commit()
    await database.init_db()

    # Two distinct captionless photos without fingerprint MUST NOT collide onto the same job_id
    photo_job_1 = await database.enqueue_deferred_pm_job(
        chat_id=404,
        user_text="[прикреплены медиа/снимки]",
        prompt_text="prompt_photo_1",
        reply_to_msg_id=1001,
        has_media=True,
    )
    photo_job_2 = await database.enqueue_deferred_pm_job(
        chat_id=404,
        user_text="[прикреплены медиа/снимки]",
        prompt_text="prompt_photo_2",
        reply_to_msg_id=1002,
        has_media=True,
    )
    assert photo_job_2 != photo_job_1

    # Different media_fingerprint creates separate jobs; identical media_fingerprint deduplicates
    fp_job_1 = await database.enqueue_deferred_pm_job(
        chat_id=405,
        user_text="[прикреплены медиа/снимки]",
        prompt_text="p_fp_1",
        has_media=True,
        media_fingerprint="sha256:aaa111",
    )
    fp_job_dup = await database.enqueue_deferred_pm_job(
        chat_id=405,
        user_text="[прикреплены медиа/снимки]",
        prompt_text="p_fp_1_dup",
        has_media=True,
        media_fingerprint="sha256:aaa111",
    )
    fp_job_other = await database.enqueue_deferred_pm_job(
        chat_id=405,
        user_text="[прикреплены медиа/снимки]",
        prompt_text="p_fp_2",
        has_media=True,
        media_fingerprint="sha256:bbb222",
    )
    assert fp_job_dup == fp_job_1
    assert fp_job_other != fp_job_1
    assert _get_job_row(fp_job_1)["media_fingerprint"] == "sha256:aaa111"


@pytest.mark.asyncio
async def test_deferred_pm_worker_staleness_guard_ignores_unrelated_deferred_reply(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "deferred_stale.db"))
    await database.init_db()

    # Scenario 1: Another job (job2) wrote pm_reply_deferred and crashed before mark_deferred_pm_done.
    # Without per-job_id link, has_pm_reply_since MUST NOT falsely drop unrelated job1!
    job1_id = await database.enqueue_deferred_pm_job(
        chat_id=5001, user_text="Первый вопрос (job1)", prompt_text="p_job1", delay_seconds=1, has_media=True
    )
    _set_job_fields(job1_id, created_at="2027-01-01 10:00:00", next_retry_at=_utc_offset(-5))
    with database._connection() as db:
        db.execute(
            "INSERT INTO pm_messages (user_id, sender_name, text, date, message_kind) VALUES (?, 'Assistant', 'Ответ на job2', ?, 'pm_reply_deferred')",
            (5001, "2027-01-01 10:03:05"),
        )
    assert await database.has_pm_reply_since(5001, "2027-01-01 10:00:00") is False

    mock_process = AsyncMock()
    with (
        patch.object(assistant, "process_deferred_pm_job", new=mock_process),
        patch.object(bot_main.asyncio, "sleep", new=AsyncMock(side_effect=asyncio.CancelledError)),
        pytest.raises(asyncio.CancelledError),
    ):
        await bot_main.deferred_pm_worker_task(object())
    assert mock_process.await_count == 1
    assert mock_process.await_args.args[1]["id"] == job1_id

    # Scenario 2: Newer direct pm_reply strictly after created_at skips stale job; earlier pm_reply does not.
    stale_job_id = await database.enqueue_deferred_pm_job(
        chat_id=5002, user_text="Устаревший вопрос", prompt_text="p_stale", delay_seconds=1
    )
    _set_job_fields(stale_job_id, created_at="2027-01-01 11:00:00", next_retry_at=_utc_offset(-5))
    with database._connection() as db:
        db.execute(
            "INSERT INTO pm_messages (user_id, sender_name, text, date, message_kind) VALUES (?, 'Assistant', 'Свежий ответ', ?, 'pm_reply')",
            (5002, "2027-01-01 11:01:00"),
        )
    assert await database.has_pm_reply_since(5002, "2027-01-01 11:00:00") is True
    assert await database.has_pm_reply_since(5002, "2027-01-01 11:02:00") is False

    mock_process_stale = AsyncMock()
    with (
        patch.object(assistant, "process_deferred_pm_job", new=mock_process_stale),
        patch.object(bot_main.asyncio, "sleep", new=AsyncMock(side_effect=asyncio.CancelledError)),
        pytest.raises(asyncio.CancelledError),
    ):
        await bot_main.deferred_pm_worker_task(object())
    assert mock_process_stale.await_count == 0
    assert _get_job_row(stale_job_id)["status"] == "done"
