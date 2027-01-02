"""Unit tests for Fixer Lane 5 fixes (100% offline, mocked HTTP/LLM, tempdir outputs)."""
import asyncio
import datetime
import json
import os
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import digest_pdf
import distiller
import gemini_knowledge as gk
import poll_engine
import protocol_extractor
import search_engine_safe
import summarizer
import web_lookup as W


def test_summarizer_nonclinical_markers_and_vlm_flag():
    # Clinical captions mentioning "мембрана", "без стоматологических признаков патологии", "ироничный клинический случай"
    assert summarizer._is_nonclinical_caption("Мембранная техника НКР с титановой сеткой") is False
    assert summarizer._is_nonclinical_caption("Мембрана Шнайдера без перфорации") is False
    assert summarizer._is_nonclinical_caption("PRF-мембраны в лунке удаленного моляра") is False
    assert summarizer._is_nonclinical_caption("Рентгенограмма без стоматологических признаков патологии") is False
    assert summarizer._is_nonclinical_caption("Ироничный клинический случай с ретинированным 38 зубом") is False

    # Genuine memes / non-clinical captions remain blocked
    assert summarizer._is_nonclinical_caption("Забавный мем про понедельник") is True
    assert summarizer._is_nonclinical_caption("Смешные мемы из чата") is True
    assert summarizer._is_nonclinical_caption("Изображение без стоматологических признаков.") is True
    assert summarizer._is_nonclinical_caption("Ироничная бытовая иллюстрация из врачебного сообщества.") is True

    # VLM is_clinical flag overrides caption text
    url = "https://img3.pixhost.to/images/100/ok.jpg"
    assert summarizer._is_clinical_summary_media("Смешной мем", "мем", url, is_clinical=True) is True
    assert summarizer._is_clinical_summary_media("Рентген зуба 4.6", "КЛКТ 4.6", url, is_clinical=False) is False


def test_summarizer_prune_empty_summary_sections_currencies():
    for snippet in (
        "Обсуждали закупку: цена 350 евро.",
        "Стоимость коронки около 120 EUR.",
        "Курс стоил 500 долларов.",
        "Прайс лаборатории: 80 USD.",
        "Цена расходников 2500 грн.",
        "Оттискной материал: 1200 ₴.",
        "Фиксация в клинике 150000 тенге.",
        "Имплант: 180000 ₸.",
        "Работа техника: 300 у.е.",
    ):
        text = (
            "## 1. 🔥 ТЕМА ДНЯ\nЭндодонтия.\n\n"
            f"## 3. 💰 РЫНОК И ДЕНЬГИ\nВ логе данные частично не приведены. {snippet}\n\n"
            "## 4. 🎓 КЛИНИЧЕСКИЕ ТОНКОСТИ\nКоффердам."
        )
        out = summarizer.prune_empty_summary_sections(text)
        assert "РЫНОК И ДЕНЬГИ" in out, f"Pruned real currency snippet: {snippet!r}"

    empty_text = (
        "## 1. 🔥 ТЕМА ДНЯ\nЭндодонтия.\n\n"
        "## 3. 💰 РЫНОК И ДЕНЬГИ\nВ логе не приведены финансовые данные.\n\n"
        "## 4. 🎓 КЛИНИЧЕСКИЕ ТОНКОСТИ\nКоффердам."
    )
    assert "РЫНОК И ДЕНЬГИ" not in summarizer.prune_empty_summary_sections(empty_text)


def test_summarizer_extract_teeth_from_text_no_false_positives():
    assert summarizer._extract_teeth_from_text("Пациент 35 лет, процедура 15 мин, температура 36.6, вес 45 кг") == set()
    assert summarizer._extract_teeth_from_text("Ирригация 2.5% NaOCl, файл 1.2 мм, объем 3.5 мл") == set()
    assert summarizer._extract_teeth_from_text("Рентгенограмма 4.6 до лечения и КТ 1.6") == {"46", "16"}
    assert summarizer._extract_teeth_from_text("Перелечивание зуба 36 и 46 зуба") == {"36", "46"}
    assert summarizer._extract_teeth_from_text("Показаны зубы 11, 21") == {"11", "21"}
    assert summarizer._extract_teeth_from_text("35 лет, 15 мин", teeth_fdi=["1.6", "26", "99", "abc"]) == {"16", "26"}


def test_digest_pdf_negative_numbers_inline_html_and_alert_tightening():
    html_in = (
        "<p>-2 мм рецессии в области 1.3 зуба.</p>\n\n"
        "<p><b>Важно:</b> прикус дистальный.</p>\n\n"
        "<p><b>⚠️ Важно:</b> риск перфорации фуркации!</p>\n\n"
        "<p><b>Клинический алерт:</b> стоп при боли на NaOCl.</p>\n\n"
        "<p><b>Кейс 1: Поиск <i>MB2</i> канала</b></p>\n"
        "<p>Описание доступа под микроскопом.</p>\n"
        "<p><b>Вывод:</b> ультразвук помогает найти устье.</p>"
    )
    doc = digest_pdf._build_journal_html(html_in, "Дайджест", "Подзаголовок", date_str="02.01.2027")
    assert "-2 мм рецессии" in doc
    assert "<i>MB2</i>" in doc
    assert 'class="case-card"' in doc
    # Ordinary "Важно: прикус дистальный." must NOT be promoted into clinical-alert-box
    assert '<div class="clinical-alert-box"><strong>Важно:</strong>' not in doc
    assert "прикус дистальный." in doc
    # Explicit warning/alert headers MUST be promoted
    assert doc.count('class="clinical-alert-box"') == 2
    assert 'class="case-conclusion"' in doc


def test_gemini_knowledge_and_distiller_independent_safety():
    item = gk._FACTS_SCHEMA["properties"]["facts"]["items"]
    assert {"ev", "safe", "c", "f", "s"}.issubset(set(item["required"]))

    # Do NOT blindly trust safe="ok" on arsenical paste
    arsenic_ok = json.dumps({
        "facts": [{
            "ev": "MSG_1: совет",
            "safe": "ok",
            "c": "1.1.2",
            "f": "Мышьяковистая паста на 7 дней для девитализации пульпы.",
            "s": [1],
        }]
    }, ensure_ascii=False)
    verdict, why = gk.validate_fact_payload(arsenic_ok)
    assert verdict == "contract", (verdict, why)

    # Independent Decisions API safety_checker rejects even without keyword match
    neutral_ok = json.dumps({
        "facts": [{
            "ev": "MSG_2: совет",
            "safe": "ok",
            "c": "1.1.2",
            "f": "Закрыть полость при активном гное без создания дренажа.",
            "s": [2],
        }]
    }, ensure_ascii=False)
    v_dec, _ = gk.validate_fact_payload(neutral_ok, safety_checker=lambda _txt: False)
    assert v_dec == "contract"

    # check_fact_safety_decisions with mocked create_decision
    with patch("gemini_client.create_decision", return_value=({"no_unsafe_clinical_advice": {"noul": 0.1}}, None)):
        assert gk.check_fact_safety_decisions("Опасная практика") is False
    with patch("gemini_client.create_decision", return_value=({"no_unsafe_clinical_advice": {"noul": 0.9}}, None)):
        assert gk.check_fact_safety_decisions("Безопасный протокол") is True
    with patch("gemini_client.create_decision", return_value=(None, "offline")):
        assert gk.check_fact_safety_decisions("Любой текст") is None

    # distiller.prepare_fact rejects safe="ok" on arsenical paste and via safety_checker
    row_ars, notes_ars = distiller.prepare_fact(
        {"ev": "MSG_1", "safe": "ok", "c": "1.1.2", "f": "Мышьяковистая паста на 7 дней для девитализации пульпы.", "s": [1]},
        {1},
        set(),
    )
    assert row_ars is None and notes_ars
    row_cb, notes_cb = distiller.prepare_fact(
        {"ev": "MSG_2", "safe": "ok", "c": "1.1.2", "f": "Ирригация 3% NaOCl.", "s": [2]},
        {2},
        set(),
        safety_checker=lambda _txt: False,
    )
    assert row_cb is None and any("no_unsafe_clinical_advice" in n for n in notes_cb)


def test_protocol_extractor_minimal_length_gate():
    assert protocol_extractor.is_protocol_candidate("Короткий текст") is False
    # Unnumbered clinical protocol (>= 80 chars, >= 8 words)
    unnumbered = (
        "Сначала изолируем зуб коффердамом, затем проводим селективное травление эмали ортофосфорной кислотой, "
        "смываем, наносим универсальный адгезив и полимеризуем."
    )
    assert protocol_extractor.is_protocol_candidate(unnumbered) is True
    # Ukrainian unnumbered protocol
    uk_proto = (
        "Спочатку ізолюємо зуб кофердамом, виконуємо селективне протруювання емалі ортофосфорною кислотою, "
        "змиваємо, наносимо адгезив та засвічуємо лампою."
    )
    assert protocol_extractor.is_protocol_candidate(uk_proto) is True
    # Long text with protocol past char 8000
    long_msg = ("Вступление без цифр. " * 450) + uk_proto
    assert len(long_msg) > 9000
    assert protocol_extractor.is_protocol_candidate(long_msg) is True


def test_poll_engine_clinical_rules_heuristics_and_json():
    # AHA/ADA 2021 prophylaxis rubric
    sub = poll_engine.WEEKLY_RUBRICATOR[6]["subtopics"][3]
    assert "AHA/ADA 2021" in sub
    assert "азитромицин" in sub and "цефалексин" in sub and "доксициклин" in sub
    assert "Амоксиклав vs Клиндамицин" not in sub

    # Speedex hydrophobicity fix + preset rule hygiene
    presets_dump = json.dumps(poll_engine.POLL_FALLBACK_PRESETS, ensure_ascii=False)
    assert "высокая гидросовместимость" not in presets_dump
    assert "гидрофобен" in presets_dump
    assert "3Y-TZP" not in presets_dump
    assert "мышьяковист" not in presets_dump
    assert "депофорезом" not in presets_dump
    assert "карболовой кислотой" not in presets_dump
    assert "резорцин-формалиновой пастой" not in presets_dump

    # Safety net preset contains no AAE/ESE acronym
    with patch.object(poll_engine, "sanitize_poll_payload", return_value=None):
        safe_net = poll_engine.get_fallback_preset()
    assert "AAE/ESE" not in safe_net.explanation_deep

    # Tech words must NOT trigger endodontics quiz
    assert poll_engine.detect_chat_discussion_heuristic("Посмотрите канал на YouTube и скачайте файл PDF с презентацией") is None
    endo_hit = poll_engine.detect_chat_discussion_heuristic("При лечении корневых каналов зуба 4.6 была ирригация NaOCl и периодонтит")
    assert endo_hit is not None and endo_hit[1] == "endo"

    # Antidup must NOT collide "сложная патология" with "сложная анатомия"
    rubric = poll_engine.get_weekly_rubric(
        dt=datetime.datetime(2027, 1, 4, 10, 0),  # Monday (endo)
        recent_polls=[{"topic": "сложная патология костной ткани", "question": "Как вести?"}],
    )
    assert "сложная анатомия" in rubric["subtopic"]

    # Balanced JSON extractor & defect array parser with escaped quotes and commas
    messy_review = (
        'Комментарий {пример}.\n'
        '{"verdict": "REJECT", "defects": ["Неверная \\"формула\\", проверь шаг 1", "Слишком длинный кейс"]'
    )
    async def _run_review():
        async def fake_llm(_prompt, status_ctx=None, timeout=None):
            return SimpleNamespace(text=messy_review), None
        return await poll_engine.review_poll_quality(
            poll_engine.PollPayload(question="Q?", options=["A", "B"], poll_type=poll_engine.PollType.QUIZ, correct_option_id=0),
            fake_llm,
        )
    ok, defects = asyncio.run(_run_review())
    assert ok is False
    assert len(defects) == 2
    assert '"формула", проверь шаг 1' in defects[0]


def test_web_lookup_variants_domains_budgets_and_decisions():
    assert W.SEARCH_ATTEMPTS == 3
    for domain in (
        "iti.org", "eao.org", "aapd.org", "perio.org", "sdcep.org.uk", "nice.org.uk",
        "awmf.org", "osstem.com", "dentium.com", "camlog.com", "biohorizons.com",
        "zimmerbiomet.com", "zimvie.com", "geistlich-pharma.com", "bego.com",
        "planmeca.com", "morita.com", "kavo.com", "hu-friedy.com", "ems-dental.com",
        "botiss.com", "bredent.com", "quintessence-publishing.com",
    ):
        assert W.tier_of(domain) < W.UNKNOWN_TIER, f"Missing tier for {domain}"

    # "цены на" medical review must NOT be blocked by is_advertising
    med_review = {
        "host": "unknown-pharma-review.example",
        "text": "Фармакоэкономический обзор: цены на препараты и стоимость лечения сравнивались в 12 странах.",
    }
    assert W.is_advertising(med_review)[0] is False

    # Ad-only RU query 1 falls through to EN scientific query 2 inside run_lookup
    seen_queries = []
    ground_timeouts = []

    async def fake_ground(query, timeout):
        ground_timeouts.append(timeout)
        return None, "disabled"

    async def fake_search(query, timeout):
        seen_queries.append(query)
        if len(seen_queries) == 1:
            return [{"text": "Запишитесь! Акция на имплантацию.", "url": "https://implant-msk.ru/p"}], None
        return [{"text": "Biodentine showed high success in perforation repair.", "url": "https://pubmed.ncbi.nlm.nih.gov/99999/"}], None

    async def fake_gen(prompt, timeout):
        return "Биодентин эффективен при перфорации [1].", None

    res = asyncio.run(W.run_lookup(
        "биодентин перфорация дна полости зуба верхней челюсти",
        fake_search,
        fake_gen,
        grounding_call=fake_ground,
    ))
    assert res["outcome"] == W.OUTCOME_OK
    assert len(seen_queries) == 2
    assert "pubmed.ncbi.nlm.nih.gov/99999/" in res["text"]
    assert ground_timeouts and ground_timeouts[0] >= 50.0  # raised from 15s cap

    # Fallback grounding budget cap raised from 45s to 90s
    fb_timeouts = []

    async def fail_search(query, timeout):
        return [], "provider_down"

    async def fake_fb(query, timeout):
        fb_timeouts.append(timeout)
        return {"text": "Ответ резерва.", "sources": [{"text": "Source", "url": "https://pubmed.ncbi.nlm.nih.gov/1/"}]}, None

    res_fb = asyncio.run(W.run_lookup("биодентин перфорация", fail_search, fake_gen, fallback_grounding_call=fake_fb))
    assert res_fb["outcome"] == W.OUTCOME_OK
    assert fb_timeouts and fb_timeouts[0] >= 60.0

    # Batched Decisions API filters SEO clinic landing on UNKNOWN_TIER while keeping clinical review
    seo_entries = [
        {"text": "Современная имплантация под ключ без боли.", "url": "https://smile-studio-seo.example/i"},
        {"text": "Обзор клинической эффективности MTA.", "url": "https://endo-notes.example/mta"},
    ]

    async def mock_dec(_text, questions, timeout=10.0):
        assert len(questions) == 2
        return {
            "is_clinic_ad_or_nonclinical_0": {"type": "noul", "noul": 0.92},
            "is_clinic_ad_or_nonclinical_1": {"type": "noul", "noul": 0.08},
        }, None

    ready = asyncio.run(W.prepare_async("МТА обзор", seo_entries, decision_call=mock_dec))
    assert [s["host"] for s in ready["sources"]] == ["endo-notes.example"]
    assert len(ready["report"]["ads"]) == 1

    # Offline fallback on Decisions API failure keeps entries instead of crashing
    async def mock_dec_err(_text, _q, timeout=10.0):
        raise RuntimeError("offline")

    ready_offline = asyncio.run(W.prepare_async("МТА обзор", seo_entries, decision_call=mock_dec_err))
    assert len(ready_offline["sources"]) == 2


def test_search_engine_safe_ratio_outage_and_ranking():
    queries_seen = []

    async def mock_ws(q, max_res, timeout=45):
        queries_seen.append(q)
        return [
            {"text": "Акция! Запишитесь на приём.", "url": "https://implant-msk.ru/ad"},
            {"text": "Артикаин 1:100000 безопаснее у пациентов с ССЗ.", "url": "https://pubmed.ncbi.nlm.nih.gov/12345/"},
        ], None

    with patch.object(search_engine_safe, "web_search_async", new=mock_ws):
        out = asyncio.run(search_engine_safe.perform_search("артикаин 1:100000"))
    assert queries_seen[0] == "артикаин 1:100000"
    assert "pubmed.ncbi.nlm.nih.gov/12345/" in out
    assert "implant-msk.ru" not in out

    # Provider outage distinct from empty SERP
    with patch.object(search_engine_safe, "web_search_async", new=AsyncMock(return_value=([], "timeout"))):
        out_err = asyncio.run(search_engine_safe.perform_search("артикаин 1:100000"))
    with patch.object(search_engine_safe, "web_search_async", new=AsyncMock(return_value=([], None))):
        out_empty = asyncio.run(search_engine_safe.perform_search("артикаин 1:100000"))
    assert out_err != out_empty
    assert "недоступен" in out_err
    assert out_empty == "Информации не найдено."

    # Verify tempdir PDF helper doesn't touch live pdf_digests
    with tempfile.TemporaryDirectory() as tmpdir:
        out_dir = os.path.join(tmpdir, "digests")
        os.makedirs(out_dir, exist_ok=True)
        assert digest_pdf.cleanup_old_digests(output_dir=out_dir) == 0
