"""Tests for honest digest teasers, editorial humor prompt hygiene, and PDF text/promo safety.

All tests run strictly offline (zero live LLM calls, zero live DB, zero HTTP).
"""

import asyncio
import re
from datetime import datetime
from unittest.mock import patch

import pytest

import digest_pdf
import summarizer

HYPERDENT_DIGEST_HTML = """
<b>🎯 КЛИНИЧЕСКИЙ ФОКУС ДНЯ: Почему фрезерованный абатмент болтается на титановом основании и как это решается настройкой hyperDENT</b>
<p>Разбор стратегий фрезерования и калибровки по физическому титановому основанию и штампику.</p>

<b>🛑 АНАТОМИЯ ОШИБКИ: Фрезеровка «вслепую» без калибровки под физическое основание</b>
<p>Усреднённый шаблон приводит к заклиниванию или люфту абатмента.</p>

<b>💰 ФИНАНСЫ И РЫНОК</b>
<p>Обсуждение рисков публикации промежуточных этапов тотальной работы на 2–3 млн руб.</p>

<b>🛠 ИНСТРУМЕНТАЛЬНАЯ КЛАДОВАЯ</b>
<p>hyperDENT — CAM-система для настройки стратегий фрезерования.</p>

<b>😂 ЮМОР / ЦИТАТЫ</b>
<p>Шутки про новый сериал по «Гарри Поттеру».</p>

<b>🌟 ЭКСПЕРТ ДНЯ</b>
<p>Alec Povarov — врач-ортопед, CAD/CAM.</p>
"""

FAKE_CLINICAL_MARKERS = (
    "ids",
    "селективн",
    "кариозн",
    "пародонт",
    "окклюз",
    "mb2",
    "niti",
    "pui",
    "eddy",
    "биокерамич",
    "феррул",
    "бондингов",
    "композит",
    "цемент",
)

DEV_JARGON_PATTERNS = (
    r"\(Vision\)",
    r"\bLLM\b",
    r"\bRAG\b",
    r"\bFTS5\b",
    r"\bGemini\b",
    r"\bGroq\b",
    r"\bSQLite\b",
    r"\bTelethon\b",
    r"\bAgentRouter\b",
)


def _assert_no_dev_jargon(text: str) -> None:
    for pattern in DEV_JARGON_PATTERNS:
        assert re.search(pattern, text, flags=re.IGNORECASE) is None, (
            f"Found dev-jargon matching {pattern!r} in: {text!r}"
        )


def test_extract_digest_topics_hyperdent_returns_real_topics():
    topics = summarizer._extract_digest_topics(HYPERDENT_DIGEST_HTML, max_t=3, include_dynamic_sections=False)
    assert len(topics) == 3
    joined = " | ".join(topics).lower()
    assert "фрезерован" in joined or "абатмент" in joined
    assert "анатомия ошибки" in joined
    assert "финансы и рынок" in joined
    for forbidden in ("ids", "селективн", "кариозн", "юмор", "эксперт дня"):
        assert forbidden not in joined


def test_extract_digest_topics_preserves_single_topic_and_empty_prose():
    single_html = (
        "<b>🎯 КЛИНИЧЕСКИЙ ФОКУС ДНЯ: Калибровка стратегии фрезерования hyperDENT под штампик</b>\n"
        "<p>Обычный абзац без других разделов.</p>"
    )
    single_topics = summarizer._extract_digest_topics(single_html, max_t=3)
    assert len(single_topics) == 1
    assert "hyperDENT" in single_topics[0]

    assert summarizer._extract_digest_topics("<p>Короткая заметка без заголовков.</p>", max_t=3) == []
    assert summarizer._extract_digest_topics("", max_t=3) == []


def test_extract_digest_topics_generic_headings_fallback():
    freeform_html = (
        "<h2>Разбор посадки титановых оснований в лаборатории</h2>"
        "<p>Текст обсуждения.</p>"
        "<h3>Настройка стратегий фрезерования hyperDENT</h3>"
        "<p>Подробности.</p>"
    )
    topics = summarizer._extract_digest_topics(freeform_html, max_t=3)
    assert len(topics) == 2
    assert any("титановых оснований" in t.lower() for t in topics)
    assert any("hyperdent" in t.lower() for t in topics)


def test_extract_digest_topics_html_entities_not_double_escaped():
    entity_html = (
        "<b>🎯 КЛИНИЧЕСКИЙ ФОКУС ДНЯ: Фрезеровка &laquo;вслепую&raquo; &amp; посадка на основание</b>"
    )
    topics = summarizer._extract_digest_topics(entity_html, max_t=3)
    assert topics == ["Фрезеровка «вслепую» & посадка на основание"]


def test_extract_digest_topics_preserves_acronyms_and_ignores_inline_bold():
    acronym_html = "<b>🎯 КЛИНИЧЕСКИЙ ФОКУС ДНЯ: КЛКТ: диагностика трещины корня</b>"
    assert summarizer._extract_digest_topics(acronym_html, max_t=3) == ["КЛКТ: диагностика трещины корня"]

    inline_bold_prose = "<p>Вчера обсуждали <b>титановое основание и штампик</b>, но без отдельного заголовка.</p>"
    assert summarizer._extract_digest_topics(inline_bold_prose, max_t=3) == []


@pytest.mark.parametrize("is_endo", [False, True])
def test_daily_teaser_hyperdent_never_fabricates_clinical_topics(is_endo):
    teaser = summarizer._build_daily_teaser(
        HYPERDENT_DIGEST_HTML,
        date_str="26 декабря 2026",
        page_url="https://telegra.ph/test-digest",
        is_endo=is_endo,
    )
    low = teaser.lower()
    assert "🔹 " in teaser
    assert "фрезерован" in low or "абатмент" in low
    for fake in FAKE_CLINICAL_MARKERS:
        assert fake not in low, f"Unexpected fabricated marker {fake!r} in daily teaser: {teaser!r}"
    _assert_no_dev_jargon(teaser)


@pytest.mark.parametrize("is_endo", [False, True])
def test_daily_teaser_fallback_without_headings_is_neutral(is_endo):
    plain_html = "<p>Обсуждение рабочих вопросов без стандартных заголовков.</p>"
    for _ in range(25):
        teaser = summarizer._build_daily_teaser(
            plain_html,
            date_str="26 декабря 2026",
            page_url=None,
            is_endo=is_endo,
        )
        low = teaser.lower()
        assert "внутри выпуска" in low
        assert "pdf-файле" in low
        for fake in FAKE_CLINICAL_MARKERS:
            assert fake not in low, f"Fabricated marker {fake!r} leaked into fallback teaser: {teaser!r}"
        _assert_no_dev_jargon(teaser)


@pytest.mark.parametrize("is_endo", [False, True])
def test_weekly_teaser_real_topics_and_neutral_fallback(is_endo):
    with_topics = summarizer._build_weekly_teaser(
        HYPERDENT_DIGEST_HTML,
        date_str="26 декабря 2026",
        page_url="https://telegra.ph/weekly-digest",
        is_endo=is_endo,
    )
    assert "🔹 " in with_topics
    assert "абатмент" in with_topics.lower() or "фрезерован" in with_topics.lower()
    for fake in FAKE_CLINICAL_MARKERS:
        assert fake not in with_topics.lower()
    _assert_no_dev_jargon(with_topics)

    fallback = summarizer._build_weekly_teaser(
        "<p>Обычная неделя без заголовков.</p>",
        date_str="26 декабря 2026",
        page_url=None,
        is_endo=is_endo,
    )
    assert "внутри выпуска" in fallback.lower()
    for fake in FAKE_CLINICAL_MARKERS:
        assert fake not in fallback.lower(), f"Fabricated marker {fake!r} leaked into weekly fallback: {fallback!r}"
    _assert_no_dev_jargon(fallback)


def test_digest_prompts_include_humor_editorial_hygiene():
    captured = {}

    async def capture_gen(prompt, kind, *args, **kwargs):
        captured[kind] = prompt
        return None

    async def fake_reply_lookup(ids):
        return {}

    async def fake_profiles(*args, **kwargs):
        return ""

    sample_msgs = [
        (1, "Доктор А", "doc_a", "Обсудили посадку абатмента на титановом основании и hyperDENT.", None, datetime(2026, 12, 26, 10, 0), None, None),
        (2, "Доктор Б", "doc_b", "Полезный разбор калибровки стратегии фрезерования!", None, datetime(2026, 12, 26, 10, 5), None, None),
    ]

    async def _run():
        with patch.object(summarizer, "_generate_text_singleflight", side_effect=capture_gen), \
             patch.object(summarizer.database, "get_texts_by_ids", side_effect=fake_reply_lookup, create=True), \
             patch.object(summarizer.user_memory, "format_users_chunk_context", side_effect=fake_profiles, create=True), \
             patch.object(summarizer.runtime_guard, "clear_summary_status", create=True), \
             patch.object(summarizer.runtime_guard, "write_summary_status", create=True):
            assert await summarizer.process_summary_batch(sample_msgs, client=object(), chat_id=-1001) is None
            assert await summarizer.process_weekly_batch(sample_msgs, client=object(), chat_id=-1001) is None

    asyncio.run(_run())
    for kind, section_header in (("daily", "ЮМОР / ЦИТАТЫ"), ("weekly", "МЕДИЦИНСКИЙ ЮМОР")):
        prompt = captured[kind]
        assert section_header in prompt
        humor_slice = prompt.split(section_header, 1)[1][:500].lower()
        assert "этническ" in humor_slice or "расов" in humor_slice
        assert "оскорблен" in humor_slice


def test_digest_pdf_sanitize_utf8_text_normalizes_hyphens_spaces_and_fffd():
    raw = (
        "CAM\u2011софтом врачами\u2010ортопедами, "
        "врачей\ufffdстоматологов, "
        "10\u201220, мягкий\u00adперенос, "
        "2\u202f000\u00a0руб, "
        "не\u2060рвать\u200bслово, "
        "суррогат\ud800хвост"
    )
    cleaned = digest_pdf._sanitize_utf8_text(raw)
    assert "CAM-софтом" in cleaned
    assert "врачами-ортопедами" in cleaned
    assert "врачей-стоматологов" in cleaned
    assert "10-20" in cleaned
    assert "мягкий-перенос" in cleaned
    assert "2 000 руб" in cleaned
    assert "нерватьслово" in cleaned
    assert "суррогатхвост" in cleaned
    assert "?" not in cleaned
    for bad in ("\u2011", "\u2010", "\u2012", "\u00ad", "\ufffd", "\u202f", "\u00a0", "\u2060", "\u200b"):
        assert bad not in cleaned


@pytest.mark.parametrize("is_endo", [False, True])
def test_digest_pdf_html_and_cta_contain_no_dev_jargon_or_bad_glyphs(is_endo):
    body = "<p>Работа с CAM\u2011софтом и поддержка врачей\ufffdстоматологов.</p><p>Цена: 10\u202f000\u00a0руб.</p>"
    with patch.object(digest_pdf, "_is_endo_environment", return_value=is_endo):
        doc_html = digest_pdf._build_journal_html(
            body,
            title="Дайджест\u2011тест",
            subtitle="Подзаголовок\u2060тест\u200b",
            msg_count=12,
            date_str="26\u00a0декабря\u20112026",
        )
    assert "CAM-софтом" in doc_html
    assert "врачей-стоматологов" in doc_html
    assert "Дайджест-тест" in doc_html
    assert "Подзаголовоктест" in doc_html
    assert "26 декабря-2026" in doc_html
    for bad in ("\u2011", "\u2010", "\u2012", "\u00ad", "\ufffd", "\u202f", "\u00a0", "\u2060", "\u200b"):
        assert bad not in doc_html
    _assert_no_dev_jargon(doc_html)

    for fmt in ("telegraph", "telegram"):
        _assert_no_dev_jargon(summarizer.build_clinical_assistant_cta(fmt, summary_text=body))


def test_digest_pdf_roundtrip_extracts_clean_hyphens_and_no_vision(tmp_path):
    pypdf = pytest.importorskip("pypdf")
    html_body = (
        "<p><b>🎯 КЛИНИЧЕСКИЙ ФОКУС ДНЯ: Настройка hyperDENT</b></p>"
        "<p>Понимание логики работы с CAM\u2011софтом помогает врачей\ufffdстоматологов "
        "избежать ошибок при калибровке на 2\u202f000\u00a0руб и мягкий\u00adперенос "
        "не\u2060рвать\u200bслово тест\u2010один 10\u201220.</p>"
    )
    pdf_path = asyncio.run(
        digest_pdf.generate_digest_pdf(
            html_content=html_body,
            title="Тест\u2011вестник",
            subtitle="Проверка\u2011типографики",
            msg_count=5,
            date_str="26.12.2026",
            output_dir=str(tmp_path),
        )
    )
    assert pdf_path is not None
    reader = pypdf.PdfReader(pdf_path)
    extracted = "\n".join(page.extract_text() or "" for page in reader.pages)
    assert "CAM-софтом" in extracted
    assert "врачей-стоматологов" in extracted
    assert "нерватьслово" in extracted
    assert "тест-один" in extracted
    assert "10-20" in extracted
    for bad in ("\ufffd", "\u2011", "\u2010", "\u2012", "\u2060", "\u200b"):
        assert bad not in extracted, f"Bad glyph {hex(ord(bad))} found in extracted PDF text"
    _assert_no_dev_jargon(extracted)


def test_extract_digest_topics_renumbers_gaps_and_prompts_omit_author_in_heading():
    html_gap = """
    <b>Кейс 1: Мезиальная щель на зубе 2.6 — густой Fuji Plus или ошибка</b>
    <b>Кейс 3: Оголение костного блока после пластики — виноват ли протез?</b>
    """
    topics = summarizer._extract_digest_topics(html_gap, max_t=3)
    assert len(topics) == 2
    assert topics[0].startswith("Кейс: ")
    assert "Fuji Plus" in topics[0]
    assert topics[1].startswith("Кейс: ")

    html_seq = """
    <b>Кейс 1: Оставлять или удалять? — BOPT</b>
    <b>Кейс 2: Резорбция или трещина? — КЛКТ</b>
    """
    assert summarizer._extract_digest_topics(html_seq, max_t=3) == [
        "Кейс 1: Оставлять или удалять? — BOPT",
        "Кейс 2: Резорбция или трещина? — КЛКТ",
    ]

    captured = {}

    async def capture_gen(prompt, kind, *args, **kwargs):
        captured[kind] = prompt
        return None

    sample_msgs = [
        (1, "Доктор А", "doc_a", "Обсудили посадку коронки на имплантате 3.6.", None, datetime(2026, 12, 26, 10, 0), None, None),
    ]

    async def _run():
        with patch.object(summarizer, "_generate_text_singleflight", side_effect=capture_gen), \
             patch.object(summarizer.database, "get_texts_by_ids", return_value={}, create=True), \
             patch.object(summarizer.user_memory, "format_users_chunk_context", return_value="", create=True), \
             patch.object(summarizer.runtime_guard, "clear_summary_status", create=True), \
             patch.object(summarizer.runtime_guard, "write_summary_status", create=True):
            assert await summarizer.process_summary_batch(sample_msgs, client=object(), chat_id=-1001) is None
            assert await summarizer.process_weekly_batch(sample_msgs, client=object(), chat_id=-1001) is None

    asyncio.run(_run())
    for kind in ("daily", "weekly"):
        assert "без имени врача" in captured[kind]
        assert "разбор кейса Доктора Сергеева" not in captured[kind]
