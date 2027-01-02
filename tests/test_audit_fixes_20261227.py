# -*- coding: utf-8 -*-
"""Targeted regression tests for 2026-12-27 audit fixes (zero live network/DB)."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import assistant
import config
import database
import tg_safety
import user_memory
import web_lookup


def _make_pm_event(chat_id: int, msg_id: int, text: str, reply_to_msg_id=None, photo=None):
    msg = SimpleNamespace(
        id=msg_id,
        message=text,
        text=text,
        photo=photo,
        video=None,
        document=None,
        sticker=None,
        voice=None,
        audio=None,
        file=None,
        reply_to_msg_id=reply_to_msg_id,
        reply_to=SimpleNamespace(reply_to_msg_id=reply_to_msg_id) if reply_to_msg_id else None,
        forward=None,
        download_media=AsyncMock(return_value=None),
    )
    sender = SimpleNamespace(id=chat_id, username="doc_test", first_name="Доктор", bot=False)
    return SimpleNamespace(
        chat_id=chat_id,
        sender_id=chat_id,
        sender=sender,
        message=msg,
        is_private=True,
        _album_events=None,
        _extra_doc_events=None,
        _dropped_unsupported_docs=None,
        _fwd_hint="",
    )


def _make_bot_client(sent_id: int = 7001):
    sent_messages = []

    async def _send_message(*args, **kwargs):
        text = kwargs.get("message") if "message" in kwargs else (args[1] if len(args) > 1 else "")
        msg = SimpleNamespace(id=sent_id + len(sent_messages), text=text)
        sent_messages.append(msg)
        return msg

    client = MagicMock()
    client.send_message = AsyncMock(side_effect=_send_message)
    client.edit_message = AsyncMock(return_value=SimpleNamespace(id=9999))
    client.delete_messages = AsyncMock(return_value=None)
    client.action = MagicMock()
    client.sent_messages = sent_messages
    return client


def _get_pm_rows(user_id: int) -> list[tuple]:
    with database._connection() as db:
        return db.execute(
            "SELECT sender_name, text, tg_msg_id, reply_to_msg_id, COALESCE(message_kind, '') "
            "FROM pm_messages WHERE user_id = ? ORDER BY id ASC",
            (user_id,),
        ).fetchall()


@pytest.mark.asyncio
async def test_zero_slash_web_search_blocks_reply_and_active_followup_but_allows_standalone_and_slash(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "audit_web.db"))
    await database.init_db()
    monkeypatch.setattr(assistant, "_safe_search_knowledge_corpus", AsyncMock(return_value=("", "")))
    monkeypatch.setattr(assistant, "build_live_group_pulse_context", AsyncMock(return_value=""))
    monkeypatch.setattr(assistant, "check_response_quality", AsyncMock(return_value=(True, "ok")))
    monkeypatch.setattr(assistant, "_async_pm_supplement_job", AsyncMock())
    monkeypatch.setattr(user_memory, "update_clinician_memory_async", AsyncMock())
    monkeypatch.setattr(
        user_memory,
        "get_clinician_memory",
        AsyncMock(return_value={"specialty": "Эндодонтист", "clinical_summary": "Тестовый профиль."}),
    )

    gen_calls = []

    async def _fake_gen(prompt, ctx, timeout=60.0, **kwargs):
        gen_calls.append((prompt, ctx))
        return SimpleNamespace(text="Подробный клинический разбор статьи по классификации.", model="deepseek-v4.1-flash"), None

    lookup_mock = AsyncMock(
        return_value={
            "outcome": "ok",
            "text": "Найденные источники по запросу BOPT.",
            "sources": [{"url": "https://pubmed.ncbi.nlm.nih.gov/12345678/", "text": "BOPT"}],
            "attempts": 1,
            "elapsed": 1.2,
        }
    )
    sem_mock = AsyncMock(
        return_value={"intent": "WEB_SEARCH", "search_query": "классификация", "confidence": 0.96}
    )

    # 1. Reply message MUST NOT be hijacked to /web (even if semantic triage insists on WEB_SEARCH)
    uid_reply = 910001
    bot1 = _make_bot_client(sent_id=7100)
    ev_reply = _make_pm_event(
        uid_reply,
        msg_id=6616,
        text="Можешь мне статью по этой классификации рассказать",
        reply_to_msg_id=6615,
    )
    with (
        patch.object(assistant, "generate_gemini_text_async", side_effect=_fake_gen),
        patch.object(assistant, "classify_pm_intent_semantic_async", sem_mock),
        patch.object(web_lookup, "run_lookup", lookup_mock),
    ):
        await assistant.handle_private_message(bot1, ev_reply)

    lookup_mock.assert_not_awaited()
    assert len(gen_calls) == 1
    assert gen_calls[0][1].get("kind") == "pm_chat"

    # 2. Active recent PM session + "Можешь перевести и рассказать эту статью" MUST NOT hijack to /web
    uid_followup = 910002
    await database.save_pm_message(uid_followup, "User", "Скинул классификацию по трещинам корня", tg_msg_id=6622, message_kind="pm_user")
    await database.save_pm_message(uid_followup, "Assistant", "В статье описаны три типа трещин.", tg_msg_id=6623, message_kind="pm_reply")
    gen_calls.clear()
    sem_mock.reset_mock()
    lookup_mock.reset_mock()
    bot2 = _make_bot_client(sent_id=7200)
    ev_followup = _make_pm_event(
        uid_followup,
        msg_id=6624,
        text="Можешь перевести и рассказать эту статью",
        reply_to_msg_id=None,
    )
    with (
        patch.object(assistant, "generate_gemini_text_async", side_effect=_fake_gen),
        patch.object(assistant, "classify_pm_intent_semantic_async", sem_mock),
        patch.object(web_lookup, "run_lookup", lookup_mock),
    ):
        await assistant.handle_private_message(bot2, ev_followup)

    lookup_mock.assert_not_awaited()
    sem_mock.assert_not_awaited()
    assert len(gen_calls) == 1

    # 3. Genuine standalone "найди статью про BOPT" MUST route to web_lookup AND persist message_kind + tg_msg_id
    uid_standalone = 910003
    gen_calls.clear()
    lookup_mock.reset_mock()
    bot3 = _make_bot_client(sent_id=7771)
    ev_standalone = _make_pm_event(uid_standalone, msg_id=6701, text="найди статью про BOPT")
    with (
        patch.object(assistant, "generate_gemini_text_async", side_effect=_fake_gen),
        patch.object(web_lookup, "run_lookup", lookup_mock),
    ):
        await assistant.handle_private_message(bot3, ev_standalone)

    lookup_mock.assert_awaited_once()
    assert lookup_mock.call_args.args[0] == "BOPT"
    assert gen_calls == []
    rows_standalone = _get_pm_rows(uid_standalone)
    asst_standalone = [r for r in rows_standalone if r[0] == "Assistant"]
    assert len(asst_standalone) == 1
    # bot3 sends status message first (id=7771), then the web lookup answer (id=7772)
    assert asst_standalone[0][2] == 7772
    assert asst_standalone[0][4] == "pm_web_lookup"

    # 4. Explicit /web command MUST still work even on a reply with active history and persist metadata
    lookup_mock.reset_mock()
    bot4 = _make_bot_client(sent_id=7882)
    ev_slash = _make_pm_event(uid_followup, msg_id=6705, text="/web BOPT", reply_to_msg_id=6623)
    with patch.object(web_lookup, "run_lookup", lookup_mock):
        await assistant.handle_private_message(bot4, ev_slash)

    lookup_mock.assert_awaited_once()
    assert lookup_mock.call_args.args[0] == "BOPT"
    asst_slash = [r for r in _get_pm_rows(uid_followup) if r[0] == "Assistant" and r[4] == "pm_web_lookup"]
    assert len(asst_slash) == 1
    assert asst_slash[0][2] == 7883


@pytest.mark.asyncio
async def test_bare_question_mark_active_session_vs_empty_history(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "audit_qmark.db"))
    await database.init_db()
    monkeypatch.setattr(assistant, "_safe_search_knowledge_corpus", AsyncMock(return_value=("", "")))
    monkeypatch.setattr(assistant, "build_live_group_pulse_context", AsyncMock(return_value=""))
    monkeypatch.setattr(assistant, "check_response_quality", AsyncMock(return_value=(True, "ok")))
    monkeypatch.setattr(assistant, "_async_pm_supplement_job", AsyncMock())
    monkeypatch.setattr(user_memory, "update_clinician_memory_async", AsyncMock())
    monkeypatch.setattr(
        user_memory,
        "get_clinician_memory",
        AsyncMock(return_value={"specialty": "Терапевт", "clinical_summary": "Тестовый профиль."}),
    )

    gen_mock = AsyncMock(
        return_value=(SimpleNamespace(text="Краткий ответ по предыдущему вопросу про зуб 3.6.", model="deepseek-v4.1-flash"), None)
    )

    # Empty history -> bare "?" keeps lightweight "На связи."
    uid_empty = 920001
    bot_empty = _make_bot_client(sent_id=8100)
    with patch.object(assistant, "generate_gemini_text_async", gen_mock):
        await assistant.handle_private_message(bot_empty, _make_pm_event(uid_empty, msg_id=101, text="?"))
    gen_mock.assert_not_awaited()
    assert len(bot_empty.sent_messages) == 1
    assert bot_empty.sent_messages[0].text == "На связи."

    # Active recent PM session -> bare "?" MUST NOT return "На связи."
    uid_active = 920002
    await database.save_pm_message(uid_active, "User", "Зуб 3.6 после обтурации ноет при накусывании", tg_msg_id=201, message_kind="pm_user")
    await database.save_pm_message(uid_active, "Assistant", "Проверьте окклюзионный контакт фольгой 8 мкм.", tg_msg_id=202, message_kind="pm_reply")
    gen_mock.reset_mock()
    bot_active = _make_bot_client(sent_id=8200)
    with patch.object(assistant, "generate_gemini_text_async", gen_mock):
        await assistant.handle_private_message(bot_active, _make_pm_event(uid_active, msg_id=203, text="?"))
    gen_mock.assert_awaited()
    assert all("На связи." not in (m.text or "") for m in bot_active.sent_messages)


@pytest.mark.asyncio
async def test_async_pm_supplement_job_metadata_and_fail_closed(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "audit_supp.db"))
    await database.init_db()
    monkeypatch.setattr(assistant.asyncio, "sleep", AsyncMock())

    uid = 930001
    req_id = 555.0
    assistant._ACTIVE_PM_REQUESTS[uid] = req_id

    valid_supp = "<ul><li>Контролируйте апикальный упор на 3.6 при финишной ирригации 3% NaOCl без давления.</li></ul>"
    chunk_ok = assistant._ChunkSendOutcome(
        base=tg_safety.TgOutcome(ok=True, value=SimpleNamespace(id=8842)),
        sent_messages=[SimpleNamespace(id=8842)],
        sent_count=1,
        total_chunks=1,
        remaining_chunks=[],
    )
    send_mock = AsyncMock(return_value=chunk_ok)

    # 1. Valid supplement persists tg_msg_id + message_kind="pm_supplement" and logs model/latency
    async def _fake_fast_supp(*args, **kwargs):
        meta = assistant._SUPPLEMENT_GEN_META.get()
        if isinstance(meta, dict):
            meta.update({"model": "openai/gpt-oss-120b", "provider": "groq", "latency_ms": 420.5})
        return valid_supp, None

    with (
        caplog.at_level(logging.INFO, logger="assistant"),
        patch.object(assistant, "generate_fast_pm_supplement_async", side_effect=_fake_fast_supp),
        patch.object(assistant, "check_response_quality", AsyncMock(return_value=(True, "ok"))),
        patch.object(assistant, "send_message_chunks_async", send_mock),
    ):
        await assistant._async_pm_supplement_job(
            MagicMock(), uid, "Осложнение при обработке зуба 3.6", "Выполните мандибулярную анестезию.", req_id, target_lang="ru"
        )

    send_mock.assert_awaited_once()
    rows = _get_pm_rows(uid)
    assert len(rows) == 1
    assert rows[0][2] == 8842
    assert rows[0][4] == "pm_supplement"
    assert "model=openai/gpt-oss-120b" in caplog.text
    assert "latency_ms=420" in caplog.text

    # 2. validator_unavailable MUST fail-closed (no send, no DB write)
    send_mock.reset_mock()
    with (
        patch.object(assistant, "generate_fast_pm_supplement_async", side_effect=_fake_fast_supp),
        patch.object(assistant, "check_response_quality", AsyncMock(return_value=(True, "validator_unavailable:timeout"))),
        patch.object(assistant, "send_message_chunks_async", send_mock),
    ):
        await assistant._async_pm_supplement_job(
            MagicMock(), uid, "Вопрос про зуб 3.6", "Первичный ответ по 3.6.", req_id, target_lang="ru"
        )
    send_mock.assert_not_awaited()
    assert len(_get_pm_rows(uid)) == 1

    # 3. Short weak draft (<40 chars) MUST be dropped
    with (
        patch.object(assistant, "generate_fast_pm_supplement_async", AsyncMock(return_value=("Короткий риск.", None))),
        patch.object(assistant, "check_response_quality", AsyncMock(return_value=(True, "ok"))),
        patch.object(assistant, "send_message_chunks_async", send_mock),
    ):
        await assistant._async_pm_supplement_job(
            MagicMock(), uid, "Вопрос про зуб 3.6", "Первичный ответ по 3.6.", req_id, target_lang="ru"
        )
    send_mock.assert_not_awaited()

    # 4. Anatomy guard blocks palatal-root hallucination on mandibular molar 36
    bad_anat = "<ul><li>У зуба 36 обязательно ищите дополнительный нёбный корень и отдельный нёбный канал.</li></ul>"
    with (
        patch.object(assistant, "generate_fast_pm_supplement_async", AsyncMock(return_value=(bad_anat, None))),
        patch.object(assistant, "check_response_quality", AsyncMock(return_value=(True, "ok"))),
        patch.object(assistant, "send_message_chunks_async", send_mock),
    ):
        await assistant._async_pm_supplement_job(
            MagicMock(), uid, "Доступ в зубе 36", "Ищите медиальные и дистальный каналы в зубе 36.", req_id, target_lang="ru"
        )
    send_mock.assert_not_awaited()

    # 4b. Toxic-practice guard blocks arsenic/Depulpin recommendation
    bad_toxic = "<ul><li>Для девитализации пульпы зуба 36 наложите мышьяковистую пасту Депулпин на 48 часов.</li></ul>"
    with (
        patch.object(assistant, "generate_fast_pm_supplement_async", AsyncMock(return_value=(bad_toxic, None))),
        patch.object(assistant, "check_response_quality", AsyncMock(return_value=(True, "ok"))),
        patch.object(assistant, "send_message_chunks_async", send_mock),
    ):
        await assistant._async_pm_supplement_job(
            MagicMock(), uid, "Гипохлоритовая авария в зубе 36", "Промойте 0.9% NaCl.", req_id, target_lang="ru"
        )
    send_mock.assert_not_awaited()

    # 5. Weak fallback model (flash-lite) is rejected inside generate_fast_pm_supplement_async
    import blocking_tools as _bt_mod
    with (
        patch.object(_bt_mod, "generate_pm_supplement_async", AsyncMock(return_value=(None, "subprocess_unavailable"))),
        patch.object(
            assistant,
            "generate_gemini_text_async",
            AsyncMock(return_value=(SimpleNamespace(text=valid_supp, model="gemini-3.1-flash-lite", provider="google"), None)),
        ),
    ):
        txt, err = await assistant.generate_fast_pm_supplement_async("Вопрос про 3.6", "Короткий ответ.", target_lang="ru")
    assert txt is None
    assert err and "weak_model_rejected" in err


@pytest.mark.asyncio
async def test_pm_prompt_framing_vision_uncertainty_memory_and_short_query_anti_bloat(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "audit_prompt.db"))
    await database.init_db()
    monkeypatch.setattr(assistant, "_safe_search_knowledge_corpus", AsyncMock(return_value=("", "")))
    monkeypatch.setattr(assistant, "build_live_group_pulse_context", AsyncMock(return_value=""))
    monkeypatch.setattr(assistant, "check_response_quality", AsyncMock(return_value=(True, "ok")))
    monkeypatch.setattr(assistant, "_async_pm_supplement_job", AsyncMock())
    monkeypatch.setattr(user_memory, "update_clinician_memory_async", AsyncMock())
    monkeypatch.setattr(
        user_memory,
        "get_clinician_memory",
        AsyncMock(
            return_value={
                "specialty": "Имплантолог",
                "clinical_summary": "В прошлых кейсах устанавливал имплантаты Osstem TSIII SA 4.0x10.",
            }
        ),
    )

    captured_prompts = []

    async def _capture_gen(prompt, ctx, timeout=60.0, **kwargs):
        captured_prompts.append((prompt, ctx))
        return SimpleNamespace(text="Сфокусированный клинический ответ без лишних рецептов.", model="deepseek-v4.1-flash"), None

    # A. Short text query (<=5 words)
    uid_short = 940001
    bot_short = _make_bot_client(sent_id=9100)
    with patch.object(assistant, "generate_gemini_text_async", side_effect=_capture_gen):
        await assistant.handle_private_message(
            bot_short,
            _make_pm_event(uid_short, msg_id=301, text="Тогда лучше силер?"),
        )
    assert len(captured_prompts) == 1
    text_prompt = captured_prompts[0][0]
    assert "исторический фон из прошлых бесед" in text_prompt
    assert "НЕ подставляй в текущий кейс" in text_prompt
    assert "КОРОТКИЙ ЗАПРОС (≤5 слов" in text_prompt
    assert "Rp." in text_prompt and "m/z" in text_prompt
    assert "3800–4000" in text_prompt

    # B. Media query with preliminary note warning about moire/glare/cropped apex
    uid_media = 940002
    img_file = tmp_path / "screen_photo.jpg"
    img_file.write_bytes(b"\xff\xd8\xff\xe0FAKE")

    class _FakeDesc(str):
        image_urls = ["data:image/jpeg;base64,/9j/FAKE"]
        metadata = {}

    fake_desc = _FakeDesc("Пересъёмка с монитора: выраженный муар, блик, апекс зуба 3.6 обрезан.")

    async def _fake_download(file=None):
        return str(img_file)

    ev_media = _make_pm_event(uid_media, msg_id=302, text="", photo=object())
    ev_media.message.download_media = AsyncMock(side_effect=_fake_download)

    captured_prompts.clear()
    bot_media = _make_bot_client(sent_id=9200)
    with (
        patch.object(assistant, "generate_gemini_text_async", side_effect=_capture_gen),
        patch.object(assistant.vision, "describe_image", AsyncMock(return_value=fake_desc)),
    ):
        await assistant.handle_private_message(bot_media, ev_media)

    assert len(captured_prompts) == 1
    media_prompt = captured_prompts[0][0]
    assert "непроверенный черновик" in media_prompt
    assert "НЕ факт" in media_prompt
    assert "муар" in media_prompt and "lamina dura" in media_prompt
    assert "исторический фон из прошлых бесед" in media_prompt
    for zone_label in ("1 — коронка и пульпа", "2 — каналы", "3 — периапикаль", "4 — смежная анатомия"):
        assert zone_label in media_prompt


def test_pm_prompt_caps_and_history_budget():
    assert assistant._PM_HISTORY_MAX_CHARS == 25000
    assert assistant._PM_HISTORY_ENTRY_MAX_CHARS == 4000
    lines = [f"Врач: старая запись {i} " + ("x" * 600) for i in range(60)]
    newest = "Врач: " + ("Подробный свежий клинический случай. " * 100)
    fitted = assistant._fit_pm_history(lines + [newest])
    assert len("\n".join(fitted)) <= 25000
    assert fitted[-1] == newest


def test_restored_critical_rules_present_in_prompts():
    src_text = open(assistant.__file__, "r", encoding="utf-8").read()
    ccc_text = open("clinical_cognitive_core.py", "r", encoding="utf-8").read()
    assert "марганцовкой" in ccc_text and "перекисью" in ccc_text
    assert "«расшифровка», «транскрибация», STT, LLM" in src_text
    assert "не оборачивай целое предложение в <b>" in src_text
    assert "привяжи это к стоматологическим будням" in src_text
