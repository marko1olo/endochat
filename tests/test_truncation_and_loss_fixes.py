# -*- coding: utf-8 -*-
"""Targeted real-SUT tests for P0/P1/P2 truncation and silent-loss fixes."""

from __future__ import annotations

import inspect
import json
import logging
import zipfile
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import config
import database
import digest_pdf
import doc_extractor
import html_safe
import main as bot_main
import summarizer
import user_memory


def test_user_memory_format_clinician_memory_prompt_defaults_and_facts_cap():
    sig = inspect.signature(user_memory.format_clinician_memory_prompt)
    assert sig.parameters["max_chars"].default == 12000

    # Large realistic clinical facts (<=400 chars each, total >2800 chars) must NOT starve clinical_summary
    detail_pad = " при работе под операционным микроскопом с изоляцией коффердамом и строгим соблюдением адгезивных и эндодонтических протоколов с последующим контролем прицельной рентгенографией"
    big_facts = [
        f"Использует клинический протокол номер {i} с системой BioRoot RCS{detail_pad} для зуба {i % 4 + 1}.{i % 8 + 1}."
        for i in range(10)
    ]
    assert all(len(f) <= 400 for f in big_facts)
    big_summary = " ".join(f"Кейс {i}: зуб 4.6, обтурация BioRoot RCS." for i in range(250))
    mem = {
        "user_id": 10001,
        "specialty": "Эндодонтист",
        "clinical_summary": big_summary,
        "group_summary": "",
        "facts_json": json.dumps(big_facts, ensure_ascii=False),
    }

    prompt = user_memory.format_clinician_memory_prompt(10001, mem)
    assert len(prompt) <= 12000
    assert "Эндодонтист" in prompt
    # Summary retains substantial room (far above the old 400-char starvation floor)
    summary_marker = "• Актуальное клиническое досье (оборудование, материалы, протоколы, кейсы):\n"
    facts_marker = "• Ключевые предпочтения и особенности практики:\n"
    assert summary_marker in prompt
    assert facts_marker in prompt
    summary_part = prompt.split(summary_marker, 1)[1].split(facts_marker, 1)[0]
    facts_part = prompt.split(facts_marker, 1)[1]
    assert len(summary_part) >= 5000, f"clinical_summary starved: {len(summary_part)}"
    assert len(facts_part) <= int(12000 * 0.35), f"facts_str exceeded 35% cap: {len(facts_part)}"
    # Newest fact is retained
    assert "протокол номер 9" in facts_part

    # Also verify smaller explicit max_chars (4000) actively trims facts to <=35% and keeps healthy room for summary
    prompt_4k = user_memory.format_clinician_memory_prompt(10001, mem, max_chars=4000)
    assert len(prompt_4k) <= 4000
    assert summary_marker in prompt_4k
    assert facts_marker in prompt_4k
    summary_part_4k = prompt_4k.split(summary_marker, 1)[1].split(facts_marker, 1)[0]
    facts_part_4k = prompt_4k.split(facts_marker, 1)[1]
    assert len(facts_part_4k) <= int(4000 * 0.35)
    assert len(summary_part_4k) >= 1200
    assert "протокол номер 9" in facts_part_4k


@pytest.mark.asyncio
async def test_user_memory_format_users_chunk_context_defaults_and_clip_threshold():
    sig = inspect.signature(user_memory.format_users_chunk_context)
    assert sig.parameters["max_users"].default == 12

    user_ids = list(range(501, 516))  # 15 distinct users
    long_profile = " ".join(
        f"Кейс {i}: применяет микроскоп Leica M320 и силер BioRoot RCS на зубе {i % 4 + 1}.{i % 8 + 1}."
        for i in range(1, 12)
    )
    assert len(long_profile) > 600
    fake_batch = {
        uid: {
            "user_id": uid,
            "first_name": f"Врач{uid}",
            "username": f"doc{uid}",
            "specialty": "Терапевт",
            "group_summary": long_profile,
        }
        for uid in user_ids
    }

    with patch.object(user_memory.database, "get_users_memory_batch", new=AsyncMock(return_value=fake_batch)):
        ctx_default = await user_memory.format_users_chunk_context(user_ids, max_chars=10000)
        assert ctx_default.count("• Врач") == 12

        # max_chars >= 2000 allows up to 400 chars per user group_summary
        ctx_wide = await user_memory.format_users_chunk_context([501], max_chars=2000)
        line_wide = [ln for ln in ctx_wide.splitlines() if ln.startswith("• ")][0]
        body_wide = line_wide.split("Терапевт; ", 1)[1]
        assert 250 < len(body_wide) <= 400, f"expected 250 < len <= 400, got {len(body_wide)}"

        # max_chars < 2000 keeps 250-char clip
        ctx_narrow = await user_memory.format_users_chunk_context([501], max_chars=1500)
        line_narrow = [ln for ln in ctx_narrow.splitlines() if ln.startswith("• ")][0]
        body_narrow = line_narrow.split("Терапевт; ", 1)[1]
        assert len(body_narrow) <= 250, f"expected <= 250, got {len(body_narrow)}"


@pytest.mark.asyncio
async def test_user_memory_pm_and_group_daemon_windows_and_max_tokens(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "mem_windows.db"))
    await database.init_db()
    uid = 910001
    user_memory.reset_pm_memory_cooldown(uid)

    unread_row_text = "ROWHEAD " + ("клинический текст 36 " * 85) + " ROWTAIL"
    assert len(unread_row_text) > 1500
    cur_msg = "CURHEAD " + ("зуб 46 протокол " * 200) + " CURTAIL"
    assert len(cur_msg) > 3000
    bot_resp = "BOTHEAD " + ("ответ ассистента " * 140) + " BOTTAIL"
    assert len(bot_resp) > 2000

    # Extra unread rows to make corpus exceed 3600 chars while fitting in 12000 chars
    unread_rows = [
        {"id": 1, "text": "EARLY_MARKER " + ("описание зуба 16 " * 100)},
        {"id": 2, "text": "MID_MARKER " + ("описание зуба 26 " * 100)},
        {"id": 3, "text": unread_row_text},
    ]

    captured_pm = []

    async def fake_pm_llm(prompt, ctx, timeout=30.0):
        captured_pm.append((prompt, ctx))
        return SimpleNamespace(text=json.dumps({
            "specialty": "Терапевт",
            "rewritten_summary": "Работает с зубом 46.",
            "new_facts": [],
            "fact_evidence": [],
        }, ensure_ascii=False)), None

    monkeypatch.setattr(user_memory.database, "get_pm_user_messages_since", AsyncMock(return_value=unread_rows))
    monkeypatch.setattr(user_memory.database, "increment_user_pm_count", AsyncMock(return_value=4))
    monkeypatch.setattr(user_memory.database, "get_last_msg_id", AsyncMock(return_value=10))
    monkeypatch.setattr(user_memory.database, "set_user_portrait", AsyncMock())
    monkeypatch.setattr(user_memory, "generate_gemini_text_async", fake_pm_llm)

    await user_memory.update_clinician_memory_async(uid, cur_msg, bot_resp, username="doc", first_name="Олег")
    assert len(captured_pm) == 1
    pm_prompt, pm_ctx = captured_pm[0]
    assert "max_tokens" not in pm_ctx
    assert "EARLY_MARKER" in pm_prompt
    assert "MID_MARKER" in pm_prompt
    assert "ROWTAIL" in pm_prompt
    assert "CURHEAD" in pm_prompt
    assert "BOTHEAD" in pm_prompt
    assert "ответ ассистента " in pm_prompt
    # bot_response ограничен кратким контекстом (<=500) в <assistant_reference_only_do_not_attribute_to_doctor>
    assistant_block = pm_prompt.split(
        '<assistant_reference_only_do_not_attribute_to_doctor role="bot_context_do_not_extract_as_doctor_arsenal">\n', 1
    )[1].split("\n</assistant_reference_only_do_not_attribute_to_doctor>", 1)[0]
    assert 0 < len(assistant_block) <= 500

    # Group memory daemon uses max_tokens=4096
    captured_grp = []

    async def fake_grp_llm(prompt, ctx, timeout=30.0):
        captured_grp.append((prompt, ctx))
        return SimpleNamespace(text=json.dumps({
            "specialty": "Ортопед",
            "group_summary": "Работает с протоколом BOPT.",
            "new_facts": [],
            "fact_evidence": [],
        }, ensure_ascii=False)), None

    monkeypatch.setattr(user_memory.database, "get_unprocessed_group_users", AsyncMock(return_value=[
        {"user_id": 910002, "sender_name": "Ирина", "username": "irina", "max_id": 50}
    ]))
    monkeypatch.setattr(user_memory.database, "get_user_messages_since", AsyncMock(return_value=[
        {"msg_id": 50, "text": "Вчера препарировала зуб 21 по протоколу BOPT."}
    ]))
    monkeypatch.setattr(user_memory, "has_clinical_profile_signal", lambda _t: True)
    monkeypatch.setattr(user_memory, "generate_gemini_text_async", fake_grp_llm)
    import gemini_client as _gc_mock
    monkeypatch.setattr(_gc_mock, "create_decision_async", AsyncMock(return_value=(None, "offline_mock")))

    await user_memory.process_group_memory_daemon_batch(min_new_messages=1, limit=5)
    assert len(captured_grp) == 1
    assert "max_tokens" not in captured_grp[0][1]


@pytest.mark.asyncio
async def test_database_get_user_messages_since_keeps_short_clinical_replies(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "db_short_replies.db"))
    await database.init_db()
    uid = 777555
    now = datetime.now(timezone.utc)
    samples = [
        (1, "BOPT"),
        (2, "4.6"),
        (3, "AH Plus"),
        (4, "ок"),
        (5, "  "),
        (6, "да"),
    ]
    for mid, txt in samples:
        await database.save_message(
            msg_id=mid,
            sender_id=uid,
            sender_name="Доктор",
            sender_username="doc_short",
            text=txt,
            date=now,
        )

    rows = await database.get_user_messages_since(uid, since_msg_id=0, limit=20)
    texts = [r["text"] for r in rows]
    assert texts == ["BOPT", "4.6", "AH Plus"]


@pytest.mark.asyncio
async def test_summarizer_limits_max_users_15_and_extreme_log_guard(caplog):
    assert summarizer.MAX_USERS_CONTEXT_CHARS == 4000

    # Normal log (<300k) untouched without warning
    normal_log = "ЛОГ " + ("клиническое обсуждение 36 " * 500)
    with caplog.at_level(logging.WARNING, logger="summarizer"):
        assert summarizer._guard_extreme_summary_log(normal_log, kind="daily", chat_id=-100) == normal_log
    assert not any("Extreme" in r.message for r in caplog.records)

    # Extreme log (>300k) preserves head + tail with marker and logs warning
    head_marker = "START_OF_DAY_MARKER\n"
    mid_marker = "MIDDLE_DROPPED_MARKER\n"
    tail_marker = "END_OF_DAY_MARKER\n"
    extreme_log = (
        head_marker
        + ("A" * 100 + "\n") * 500
        + mid_marker
        + ("B" * 100 + "\n") * 200
        + ("C" * 100 + "\n") * 2700
        + tail_marker
    )
    assert len(extreme_log) > 300_000
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="summarizer"):
        guarded = summarizer._guard_extreme_summary_log(extreme_log, kind="daily", chat_id=-100)
    assert head_marker.strip() in guarded
    assert tail_marker.strip() in guarded
    assert mid_marker.strip() not in guarded
    assert "пропущена середина" in guarded
    assert any("Extreme daily summary log truncated" in r.message for r in caplog.records)

    # Daily & weekly pass max_chars=4000 and max_users=15
    msgs = [
        (i, f"Врач {i}", f"doc{i}", "Коллеги, как вести перфорацию 36 зуба и чем закрывать MTA?", None, datetime(2026, 12, 20, 10, i % 60), None, None, 1000 + i)
        for i in range(1, 21)
    ]
    ctx_calls = []

    async def fake_ctx(uids, max_chars=None, max_users=None, **kw):
        ctx_calls.append((len(uids), max_chars, max_users))
        return "=== ПРОФИЛИ ==="

    async def fake_gen(prompt, *_a, **_kw):
        return SimpleNamespace(text="<b>🎯 КЛИНИЧЕСКИЙ ФОКУС ДНЯ: Тест</b>\nРазбор 36 зуба."), None

    stub_client = MagicMock()
    stub_client.get_messages = AsyncMock(return_value=[])
    stub_client.send_message = AsyncMock(return_value=SimpleNamespace(id=1))
    stub_client.pin_message = AsyncMock()

    with patch.object(summarizer.user_memory, "format_users_chunk_context", side_effect=fake_ctx), \
         patch.object(summarizer, "_generate_text_singleflight", side_effect=fake_gen), \
         patch.object(summarizer, "create_telegraph_page_async", AsyncMock(return_value=("https://telegra.ph/t", None))), \
         patch("digest_pdf.generate_digest_pdf", AsyncMock(return_value=None)), \
         patch("runtime_guard.write_summary_status"), \
         patch("runtime_guard.clear_summary_status"):
        await summarizer.process_summary_batch(msgs, stub_client, -100111)
        await summarizer.process_weekly_batch(msgs, stub_client, -100111)

    assert len(ctx_calls) == 2
    assert ctx_calls[0] == (20, 4000, 15)
    assert ctx_calls[1] == (20, 4000, 15)


def test_digest_pdf_cta_strip_only_in_tail():
    mid_article = (
        "<p>В начале выпуска коллеги обсудили сервис.</p>\n"
        "<p>🤖 <b>Клинический ассистент</b> помог разобрать сложный случай зуба 46 и уточнить ирригацию.</p>\n"
        + ("<p>Важная клиническая статья: протокол адгезивной фиксации e.max на Variolink Esthetic.</p>\n" * 30)
    )
    tail_cta = "<hr><p>🤖 <b>Клинический ассистент в ЛС</b> — напишите боту прямо сейчас.</p>"

    # Mid-body mention without tail CTA preserves the entire article
    doc_mid = digest_pdf._build_journal_html(mid_article, "Тест", date_str="26.12.2026")
    assert "Variolink Esthetic" in doc_mid
    assert "помог разобрать сложный случай зуба 46" in doc_mid

    # Mid-body mention + tail CTA strips ONLY the tail CTA
    doc_both = digest_pdf._build_journal_html(mid_article + "\n" + tail_cta, "Тест", date_str="26.12.2026")
    assert "Variolink Esthetic" in doc_both
    assert "помог разобрать сложный случай зуба 46" in doc_both
    assert "напишите боту прямо сейчас" not in doc_both

    # EndoChat tail CTA without mid-body mention is stripped cleanly
    endo_body = "<p>Эндодонтия MB2.</p>\n<hr><h3>🤖 Эндодонтический ассистент</h3><p>Пишите в ЛС.</p>"
    doc_endo = digest_pdf._build_journal_html(endo_body, "Эндо", date_str="26.12.2026")
    assert "Эндодонтия MB2." in doc_endo
    assert "Пишите в ЛС." not in doc_endo


def test_doc_extractor_limits_and_docx_xml_truncation_flag(tmp_path, monkeypatch):
    assert doc_extractor.MAX_PDF_PAGES == 40
    assert doc_extractor.MAX_EXTRACTED_CHARS == 36000

    # TXT > 12000 but <= 36000 extracted in full; > 36000 truncated
    txt_25k = tmp_path / "note_25k.txt"
    txt_25k.write_text(("Протокол 36 зуба.\n" * 1300), encoding="utf-8")
    res_25k = doc_extractor.extract_document_text(str(txt_25k), "note_25k.txt")
    assert res_25k["ok"] is True and res_25k["truncated"] is False
    assert len(res_25k["text"]) > 12000

    txt_40k = tmp_path / "note_40k.txt"
    txt_40k.write_text(("Протокол 46 зуба.\n" * 2400), encoding="utf-8")
    res_40k = doc_extractor.extract_document_text(str(txt_40k), "note_40k.txt")
    assert res_40k["ok"] is True and res_40k["truncated"] is True
    assert len(res_40k["text"]) <= 36000

    # DOCX extra part skipped due to MAX_DOCX_XML_BYTES MUST set truncated=True
    docx_file = tmp_path / "multi_part.docx"
    main_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:body><w:p><w:r><w:t>Основной документ 36</w:t></w:r></w:p></w:body></w:document>'
    ).encode("utf-8")
    comments_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:comments xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:comment><w:p><w:r><w:t>' + ("Комментарий врача. " * 20) + '</w:t></w:r></w:p></w:comment></w:comments>'
    ).encode("utf-8")
    with zipfile.ZipFile(docx_file, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("word/document.xml", main_xml)
        zf.writestr("word/comments.xml", comments_xml)

    monkeypatch.setattr(doc_extractor, "MAX_DOCX_XML_BYTES", len(main_xml) + 10)
    res_docx = doc_extractor._extract_docx_text(str(docx_file))
    assert res_docx["ok"] is True
    assert res_docx["truncated"] is True
    assert "Основной документ 36" in res_docx["text"]

    # Also test remaining <= 0 path when document.xml hits MAX_DOCX_XML_BYTES exactly
    monkeypatch.setattr(doc_extractor, "MAX_DOCX_XML_BYTES", len(main_xml))
    res_docx_exact = doc_extractor._extract_docx_text(str(docx_file))
    assert res_docx_exact["ok"] is True
    assert res_docx_exact["truncated"] is True

    # PDF page cap raised to 40
    fitz = pytest.importorskip("fitz")
    pdf_20 = tmp_path / "p20.pdf"
    d = fitz.open()
    for i in range(20):
        page = d.new_page()
        page.insert_text((72, 72), f"Clinical page {i + 1}")
    d.save(str(pdf_20))
    d.close()
    res_20 = doc_extractor.extract_document_text(str(pdf_20), "p20.pdf")
    assert res_20["ok"] is True and res_20["truncated"] is False
    assert "[Стр. 20]" in res_20["text"]

    pdf_42 = tmp_path / "p42.pdf"
    d2 = fitz.open()
    for i in range(42):
        page = d2.new_page()
        page.insert_text((72, 72), f"Clinical page {i + 1}")
    d2.save(str(pdf_42))
    d2.close()
    res_42 = doc_extractor.extract_document_text(str(pdf_42), "p42.pdf")
    assert res_42["ok"] is True and res_42["truncated"] is True
    assert "[Стр. 40]" in res_42["text"]
    assert "[Стр. 41]" not in res_42["text"]


@pytest.mark.asyncio
async def test_main_voice_utf16_chunking_lifeline_and_pm_queue_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "lifeline_utf16.db"))
    # 1. _publish_voice_transcription chunks emoji text where len < 4000 but tg_utf16_len > 4000
    long_emoji_text = "😀" * 2100
    assert len(long_emoji_text) < 4000
    assert html_safe.tg_utf16_len(long_emoji_text) > 4000

    sent_calls = []

    async def fake_send_msg(_cli, chat_id, text, reply_to=None, **kw):
        sent_calls.append((chat_id, text, reply_to))
        return SimpleNamespace(ok=True, value=SimpleNamespace(id=100 + len(sent_calls)))

    monkeypatch.setattr(bot_main.tg_safety, "send_message", fake_send_msg)
    ok = await bot_main._publish_voice_transcription(-100777, 55, long_emoji_text)
    assert ok is True
    assert len(sent_calls) >= 2
    assert sent_calls[0][2] == 55
    assert all(call[2] is None for call in sent_calls[1:])
    assert all(html_safe.tg_utf16_len(call[1]) <= 4000 for call in sent_calls)

    # 2. _send_lifeline_to_chat splits emoji text using UTF-16 length (routed via tg_safety.send_message)
    lifeline_sends = []

    async def fake_lifeline_send(_cli, entity, message, reply_to=None, **kw):
        lifeline_sends.append((entity, message, reply_to))
        return SimpleNamespace(ok=True, value=SimpleNamespace(id=101 + len(lifeline_sends)))

    monkeypatch.setattr(bot_main.tg_safety, "is_prod_chat", lambda _cid: False)
    monkeypatch.setattr(bot_main.tg_safety, "send_message", fake_lifeline_send)
    monkeypatch.setattr(bot_main.database, "save_bot_sent_message", AsyncMock())
    monkeypatch.setattr(bot_main.database, "query_db_async", AsyncMock(return_value=[]))
    monkeypatch.setattr(bot_main.assistant, "REPLIED_MSG_IDS", {})
    await bot_main._send_lifeline_to_chat(-100888, 77, long_emoji_text)
    assert len(lifeline_sends) >= 2
    assert lifeline_sends[0][2] == 77
    assert all(call[2] is None for call in lifeline_sends[1:])
    assert all(html_safe.tg_utf16_len(call[1]) <= 4000 for call in lifeline_sends)

    # 3. PM burst queue keeps 20 oldest-dropped tail when >25 queued (plus newly appended = 21)
    cid = 999888
    bot_main._PM_PENDING_QUEUES[cid] = [SimpleNamespace(id=i) for i in range(26)]
    bot_main._PM_BURST_WORKERS[cid] = MagicMock(done=lambda: False)
    monkeypatch.setattr(bot_main, "_wait_until_startup_ready", AsyncMock())
    monkeypatch.setattr(bot_main, "_BOT_RUNTIME_ACTIVE", False)
    monkeypatch.setattr(bot_main, "_PM_ACTIVE_GENERATION", set())
    monkeypatch.setattr(bot_main, "_annotate_forwarded_pm_event", lambda _e, _c: False)

    warn_msgs = []
    monkeypatch.setattr(bot_main.logger, "warning", lambda msg, *args, **_k: warn_msgs.append(msg % args if args else str(msg)))

    ev = SimpleNamespace(chat_id=cid, message=SimpleNamespace(id=999, message="Обычное сообщение врача", date=None))
    try:
        await bot_main.handle_private_message(ev)
        q = bot_main._PM_PENDING_QUEUES[cid]
        assert len(q) == 21
        assert q[0].id == 6
        assert q[-1].message.id == 999
        assert any("dropping 6 oldest messages" in w for w in warn_msgs)
    finally:
        bot_main._PM_PENDING_QUEUES.pop(cid, None)
        bot_main._PM_BURST_WORKERS.pop(cid, None)
