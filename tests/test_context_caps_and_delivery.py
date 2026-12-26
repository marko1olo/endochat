# -*- coding: utf-8 -*-
"""Focused real-SUT regression tests for context caps, allow_long chunked delivery,
/web PM persistence, taxonomy-bracket regex, single-line Sources footer protection,
and pm_chat retry de-duplication in assistant.py.
"""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import os
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import assistant
import blocking_tools
import config
import database
import gemini_client
import html_safe
import runtime_guard
import web_lookup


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


@pytest.fixture(autouse=True)
def _isolate_test_state_and_db():
    with tempfile.TemporaryDirectory(prefix="stomchat_ctx_caps_") as tmpdir:
        with _isolated_state_and_db(tmpdir):
            yield


class _ChunkCapturingBot:
    def __init__(self, fail_on_call: int | None = None):
        self.calls: list[dict] = []
        self.fail_on_call = fail_on_call
        self._next_id = 100

    async def send_message(self, *args, **kwargs):
        self._next_id += 1
        call = {
            "entity": args[0] if len(args) > 0 else kwargs.get("entity"),
            "message": args[1] if len(args) > 1 else kwargs.get("message", ""),
            "reply_to": kwargs.get("reply_to"),
            "buttons": kwargs.get("buttons"),
            "parse_mode": kwargs.get("parse_mode"),
            "link_preview": kwargs.get("link_preview"),
        }
        self.calls.append(call)
        if self.fail_on_call is not None and len(self.calls) == self.fail_on_call:
            raise RuntimeError("simulated telegram send failure")
        return SimpleNamespace(id=self._next_id, message=call["message"])

    async def delete_messages(self, *args, **kwargs):
        return True

    async def edit_message(self, *args, **kwargs):
        return SimpleNamespace(id=1)


def test_clean_html_formatting_allow_long_and_taxonomy_regex():
    long_body = ("Протокол ирригации 3% NaOCl с активацией. " * 140).strip()
    assert len(long_body) > 5000

    full_out = assistant.clean_html_formatting(long_body, allow_long=True)
    assert "не поместились" not in full_out
    assert len(full_out) >= len(long_body) - 5

    short_out = assistant.clean_html_formatting(long_body, allow_long=False)
    assert "не поместились" in short_out

    # 3-4 level taxonomy codes stripped; 2-level tooth/numeric brackets preserved
    sample = "Адгезивный протокол [2.1.1] и этап [1.2.3.4] для зуба [3.6] и параметра [1.2]."
    cleaned = assistant.clean_html_formatting(sample, allow_long=True)
    assert "[2.1.1]" not in cleaned
    assert "[1.2.3.4]" not in cleaned
    assert "[3.6]" in cleaned
    assert "[1.2]" in cleaned


def test_send_message_chunks_async_reply_to_first_and_buttons_last():
    bot = _ChunkCapturingBot()
    para = ("Клинический этап проверки краевого прилегания коронки и цементации. " * 30).strip()
    long_html = f"<b>Заголовок</b>\n\n{para}\n\n{para}\n\n{para}"
    assert html_safe.tg_utf16_len(long_html) > 4000
    assert assistant._needs_chunked_delivery(long_html) is True
    assert assistant._needs_chunked_delivery("Короткий ответ.") is False

    marker_btn = [[SimpleNamespace(text="OK", data=b"ok")]]
    res = asyncio.run(
        assistant.send_message_chunks_async(
            bot, -100123, long_html, buttons=marker_btn, reply_to=777, parse_mode="html"
        )
    )
    assert res.ok is True
    assert len(bot.calls) >= 2
    assert bot.calls[0]["reply_to"] == 777
    assert all(c["reply_to"] is None for c in bot.calls[1:])
    assert all(c["buttons"] is None for c in bot.calls[:-1])
    assert bot.calls[-1]["buttons"] == marker_btn
    assert all(html_safe.tg_utf16_len(c["message"]) <= 4000 for c in bot.calls)


def test_validator_reference_cap_decoupled_at_36000():
    assert assistant.VALIDATOR_REFERENCE_MAX_CHARS == 36000
    captured = {}

    async def _spy(prompt, ctx, timeout=None):
        captured["prompt"] = prompt
        return SimpleNamespace(text='{"ok": true, "reason": "ok"}'), None

    ref_25k = "НАЧАЛО_IFU " + ("A" * 24000) + " ХВОСТ_IFU_25K"
    ref_40k = "НАЧАЛО_40K " + ("B" * 38000) + " ХВОСТ_40K_CLIPPED"
    with patch.object(assistant, "generate_gemini_text_async", side_effect=_spy):
        ok, _ = asyncio.run(
            assistant.check_response_quality(["Врач: дозировка?"], "Доза 10 мг.", invited=True, reference=ref_25k)
        )
        assert ok is True
        assert "ХВОСТ_IFU_25K" in captured["prompt"]

        ok2, _ = asyncio.run(
            assistant.check_response_quality(["Врач: дозировка?"], "Доза 10 мг.", invited=True, reference=ref_40k)
        )
        assert ok2 is True
        assert "НАЧАЛО_40K" in captured["prompt"]
        assert "ХВОСТ_40K_CLIPPED" not in captured["prompt"]


def test_sanitize_clinical_pm_output_preserves_single_line_sources_footer():
    txt_ru = (
        "Протокол фиксации: пескоструй и праймер. Обратитесь к очному врачу.\n\n"
        "Источники: https://pubmed.ncbi.nlm.nih.gov/12345/"
    )
    out_ru = assistant.sanitize_clinical_pm_output(txt_ru, target_lang="ru")
    assert "Источники: https://pubmed.ncbi.nlm.nih.gov/12345/" in out_ru
    assert "Обратитесь к очному врачу" not in out_ru

    txt_uk = (
        "Протокол фіксації: піскоструй та праймер.\n\n"
        "Джерела: https://example.org/rag-ifu-protocol"
    )
    out_uk = assistant.sanitize_clinical_pm_output(txt_uk, target_lang="uk")
    assert "Джерела: https://example.org/rag-ifu-protocol" in out_uk


def test_fetch_dynamic_web_snippets_defaults():
    sig = inspect.signature(assistant.fetch_dynamic_web_snippets_async)
    assert sig.parameters["max_entries"].default == 4
    assert sig.parameters["entry_max_chars"].default == 3600

    fake_results = [
        {"url": f"https://pubmed.ncbi.nlm.nih.gov/{i}/", "text": f"Protocol fact {i}. " + ("x" * 3000)}
        for i in range(1, 6)
    ]
    with patch("blocking_tools.web_search_async", AsyncMock(return_value=(fake_results, None))):
        out = asyncio.run(assistant.fetch_dynamic_web_snippets_async("Impregum IFU", require_trigger=False))
    entries = [line for line in out.splitlines() if line.startswith("• ")]
    assert len(entries) == 4
    assert len(entries[0]) > 2500


def test_web_pm_chunked_delivery_persists_to_db_and_passes_max_answer_chars(tmp_path):
    with _isolated_state_and_db(str(tmp_path), "web_persist.db"):
        async def _scenario():
            await database.init_db()
            chat_id = 771122
            long_answer = ("Подробный научный разбор протокола. " * 140) + " https://pubmed.ncbi.nlm.nih.gov/99999/"
            seen_kwargs = {}

            async def _fake_run_lookup(q, sc, gc, budget=None, log=None, max_answer_chars=None, **kw):
                seen_kwargs["max_answer_chars"] = max_answer_chars
                return {
                    "outcome": web_lookup.OUTCOME_OK,
                    "text": long_answer,
                    "sources": [{"url": "https://pubmed.ncbi.nlm.nih.gov/99999/"}],
                    "attempts": 1,
                    "elapsed": 1.2,
                }

            bot_ok = _ChunkCapturingBot()
            ev = SimpleNamespace(
                chat_id=chat_id,
                sender_id=chat_id,
                message=SimpleNamespace(
                    id=50,
                    message="/web Impregum pouring time IFU",
                    text="/web Impregum pouring time IFU",
                    photo=None, video=None, voice=None, audio=None,
                    video_note=None, sticker=None, document=None,
                    reply_to_msg_id=None,
                ),
            )
            with patch.object(web_lookup, "run_lookup", side_effect=_fake_run_lookup), \
                 patch.object(assistant, "check_user_cooldown", return_value=0), \
                 patch.object(assistant, "_should_skip_pm_dedup", return_value=False) if hasattr(assistant, "_should_skip_pm_dedup") else patch.object(assistant, "_has_replied_pm_persistent", MagicMock(return_value=False)), \
                 patch.object(assistant, "_mark_replied_pm_persistent"):
                await assistant.handle_private_message(bot_ok, ev)

            assert seen_kwargs["max_answer_chars"] == 12000
            assert len(bot_ok.calls) >= 2  # status + >=2 chunks or >=2 chunks
            rows = await database.get_last_pm_messages(chat_id, limit=10)
            asst_rows = [r for r in rows if r["sender_name"] == "Assistant"]
            assert len(asst_rows) == 1
            assert "pubmed.ncbi.nlm.nih.gov/99999/" in asst_rows[0]["text"]
            assert len(asst_rows[0]["text"]) > 4000

            # Failure path: chunked delivery fails -> must NOT persist Assistant reply
            chat_fail = 771133
            bot_fail = _ChunkCapturingBot(fail_on_call=2)
            ev_fail = SimpleNamespace(
                chat_id=chat_fail,
                sender_id=chat_fail,
                message=SimpleNamespace(
                    id=51,
                    message="/web Impregum pouring time IFU",
                    text="/web Impregum pouring time IFU",
                    photo=None, video=None, voice=None, audio=None,
                    video_note=None, sticker=None, document=None,
                    reply_to_msg_id=None,
                ),
            )
            with patch.object(web_lookup, "run_lookup", side_effect=_fake_run_lookup), \
                 patch.object(assistant, "check_user_cooldown", return_value=0), \
                 patch.object(assistant, "_has_replied_pm_persistent", MagicMock(return_value=False)), \
                 patch.object(assistant, "_mark_replied_pm_persistent"):
                await assistant.handle_private_message(bot_fail, ev_fail)

            rows_fail = await database.get_last_pm_messages(chat_fail, limit=10)
            assert [r for r in rows_fail if r["sender_name"] == "Assistant"] == []

        asyncio.run(_scenario())


def test_insurance_report_and_profile_chunk_long_output(tmp_path):
    with _isolated_state_and_db(str(tmp_path), "ins_prof.db"):
        async def _scenario():
            await database.init_db()
            chat_id = 881122
            # 1. /consultation with long generated report -> chunked, never >4000 per call
            big_report = "<b>Экспертное обоснование ДМС</b>\n\n" + ("Обоснование КЛКТ и микроскопа для зуба 3.7 PAI 4. " * 180)
            assert len(big_report) > 8000
            bot_ins = _ChunkCapturingBot()
            ev_ins = SimpleNamespace(
                chat_id=chat_id,
                sender_id=chat_id,
                message=SimpleNamespace(
                    id=60,
                    message="/consultation 3.7 облитерация PAI 4 КЛКТ микроскоп",
                    text="/consultation 3.7 облитерация PAI 4 КЛКТ микроскоп",
                    photo=None, video=None, voice=None, audio=None,
                    video_note=None, sticker=None, document=None,
                    reply_to_msg_id=None,
                ),
            )
            with patch("clinical_insurance_protocol.format_insurance_justification_report", return_value=big_report), \
                 patch.object(assistant, "_has_replied_pm_persistent", MagicMock(return_value=False)), \
                 patch.object(assistant, "_mark_replied_pm_persistent"):
                await assistant.handle_private_message(bot_ins, ev_ins)
            assert len(bot_ins.calls) >= 3
            assert all(html_safe.tg_utf16_len(c["message"]) <= 4000 for c in bot_ins.calls)

            # 2. /profile with long profile card -> chunked, buttons on final chunk
            big_card = "<b>Профиль врача</b>\n\n" + ("Опыт работы с биокерамикой и микроскопом. " * 140)
            bot_prof = _ChunkCapturingBot()
            ev_prof = SimpleNamespace(
                chat_id=chat_id,
                sender_id=chat_id,
                get_sender=AsyncMock(return_value=SimpleNamespace(first_name="Анна", last_name="Тест", username="anna")),
                message=SimpleNamespace(
                    id=61,
                    message="/profile",
                    text="/profile",
                    photo=None, video=None, voice=None, audio=None,
                    video_note=None, sticker=None, document=None,
                    reply_to_msg_id=None,
                ),
            )
            with patch.object(assistant.user_memory, "format_user_profile_card", return_value=big_card), \
                 patch.object(assistant, "_has_replied_pm_persistent", MagicMock(return_value=False)), \
                 patch.object(assistant, "_mark_replied_pm_persistent"):
                await assistant.handle_private_message(bot_prof, ev_prof)
            assert len(bot_prof.calls) >= 2
            assert all(html_safe.tg_utf16_len(c["message"]) <= 4000 for c in bot_prof.calls)
            assert bot_prof.calls[-1]["buttons"] is not None

        asyncio.run(_scenario())


def test_search_knowledge_corpus_profile_caps_on_temp_db(tmp_path):
    wiki_db = str(tmp_path / "temp_wiki.db")
    bot_db = str(tmp_path / "temp_bot.db")
    arch_db = str(tmp_path / "temp_arch.db")

    distinct_topics = [
        ("эндодонтия", "микроскоп", "апекслокатор", "рабочей", "длины", "коффердам"),
        ("адгезия", "дентина", "праймер", "протравливание", "эмали", "гибридный"),
        ("имплантация", "остеоинтеграция", "мультиюнит", "формирователь", "торк", "конус"),
        ("ортопедия", "препарирование", "уступ", "цирконий", "керамика", "фиксация"),
        ("хирургия", "удаление", "ретинированный", "альвеолит", "гемостаз", "лоскут"),
        ("пародонтология", "кюретаж", "карман", "зондирование", "рецессия", "трансплантат"),
        ("ортодонтия", "брекеты", "элайнеры", "дуга", "ретейнер", "окклюзия"),
        ("педиатрия", "пульпотомия", "молочный", "моляр", "биокерамика", "колпачок"),
        ("рентгенология", "томография", "деструкция", "периапикальный", "кортикальная", "пазуха"),
        ("анестезия", "мандибулярная", "артикаин", "инфильтрация", "карпула", "эпинефрин"),
        ("обтурация", "гуттаперча", "силер", "термопластифицированная", "апикальная", "пробка"),
        ("перелечивание", "распломбировка", "ультразвук", "ступенька", "отломок", "байпас"),
        ("реставрация", "композит", "матрица", "клин", "контактный", "пункт"),
        ("гнатология", "артикулятор", "лицевая", "сплинт", "центральное", "соотношение"),
        ("профилактика", "реминерализация", "фторирование", "герметизация", "фиссуры", "гигиена"),
        ("отбеливание", "перекись", "карбамида", "десенситайзер", "изоляция", "оттенок"),
        ("цифровой", "сканер", "моделирование", "фрезеровка", "шаблон", "экзокад"),
        ("травма", "вывих", "шинирование", "реплантация", "апексификация", "фрагмент"),
        ("протезирование", "вкладка", "накладка", "феррул", "штифт", "билдап"),
        ("сепсис", "абсцесс", "периостит", "дренирование", "антибиотик", "инфильтрат"),
    ]
    conn = sqlite3.connect(wiki_db)
    conn.execute("CREATE TABLE distilled_facts (id INTEGER PRIMARY KEY, category_code TEXT, content TEXT, source_ids TEXT, confidence REAL)")
    for i, vocab in enumerate(distinct_topics):
        extra = " ".join(f"{w}_{i}_{k}" for k in range(18) for w in vocab)
        body = f"Гипохлорит и канал при теме {' '.join(vocab)}: {extra}."
        conn.execute("INSERT INTO distilled_facts VALUES (?, ?, ?, ?, ?)", (i + 1, "1.1.3", body[:1500], str(100 + i), 0.95))
    conn.commit()
    conn.close()

    conn_b = sqlite3.connect(bot_db)
    conn_b.execute("CREATE TABLE messages (msg_id INTEGER PRIMARY KEY, sender_name TEXT, sender_username TEXT, date TEXT, text TEXT)")
    conn_b.commit()
    conn_b.close()

    conn_a = sqlite3.connect(arch_db)
    conn_a.execute("CREATE TABLE archive_messages (msg_id INTEGER PRIMARY KEY, sender_name TEXT, sender_username TEXT, date TEXT, text TEXT)")
    conn_a.commit()
    conn_a.close()

    orig_db = config.DB_PATH
    config.DB_PATH = bot_db
    try:
        with patch.object(assistant, "_resolve_wiki_db_path", return_value=wiki_db), \
             patch.object(assistant, "_resolve_archive_db_path", return_value=arch_db):
            pm_wiki, _ = asyncio.run(assistant.search_knowledge_corpus(["гипохлорит", "канал"], context_type="pm"))
            vis_wiki, vis_arch = asyncio.run(assistant.search_knowledge_corpus(["гипохлорит", "канал"], context_type="vision"))
            pas_wiki, _ = asyncio.run(assistant.search_knowledge_corpus(["гипохлорит", "канал"], context_type="passive"))
            wo_wiki, wo_arch = asyncio.run(assistant.search_knowledge_corpus(["гипохлорит", "канал"], context_type="wiki_only"))
            ref_wiki, ref_arch = asyncio.run(assistant.search_knowledge_corpus(["гипохлорит", "канал"], context_type="referee"))
            grp_wiki, _ = asyncio.run(assistant.search_knowledge_corpus(["гипохлорит", "канал"], context_type="group_reply"))

        assert 4000 < len(pm_wiki) <= 12000
        assert 3500 < len(vis_wiki) <= 6000 and vis_arch == ""
        assert 3000 < len(pas_wiki) <= 5000
        assert 4000 < len(wo_wiki) <= 8000 and wo_arch == ""
        assert 2500 < len(ref_wiki) <= 4500 and ref_arch == ""
        assert 2500 < len(grp_wiki) <= 6000
    finally:
        config.DB_PATH = orig_db


def test_pm_chat_retry_no_duplicate_history_and_36k_grounding(tmp_path):
    with _isolated_state_and_db(str(tmp_path), "pm_retry.db"):
        async def _scenario():
            await database.init_db()
            chat_id = 665544
            await database.save_pm_message(chat_id, "User", "Старое сообщение с маркером HIST_UNIQUE_42")
            prompts_seen = []
            long_gt = "MARKER_GT_START " + ("G" * 20000) + " MARKER_GT_END_20K"

            async def _fake_llm(prompt, ctx, timeout=None, deadline_ts=None):
                prompts_seen.append(prompt)
                if len(prompts_seen) == 1:
                    return SimpleNamespace(text="Черновик 1", grounding_text=long_gt, model="deepseek-v4.1-flash"), None
                return SimpleNamespace(text="Финальный проверенный протокол.", grounding_text="", model="deepseek-v4.1-flash"), None

            val_calls = [0]

            async def _fake_val(*args, **kwargs):
                val_calls[0] += 1
                return (False, "уточнить детали") if val_calls[0] == 1 else (True, "ok")

            bot = _ChunkCapturingBot()
            ev = SimpleNamespace(
                chat_id=chat_id,
                sender_id=chat_id,
                message=SimpleNamespace(
                    id=80,
                    message="Какой протокол ирригации для зуба 36?",
                    text="Какой протокол ирригации для зуба 36?",
                    photo=None, video=None, voice=None, audio=None,
                    video_note=None, sticker=None, document=None,
                    reply_to_msg_id=None,
                ),
            )
            with patch.object(assistant, "generate_gemini_text_async", side_effect=_fake_llm), \
                 patch.object(assistant, "check_response_quality", side_effect=_fake_val), \
                 patch.object(assistant, "_safe_search_knowledge_corpus", AsyncMock(return_value=("", ""))), \
                 patch.object(assistant, "fetch_dynamic_web_snippets_async", AsyncMock(return_value="")), \
                 patch.object(assistant, "_has_replied_pm_persistent", MagicMock(return_value=False)), \
                 patch.object(assistant, "_mark_replied_pm_persistent"), \
                 patch.object(assistant.user_memory, "get_clinician_memory", AsyncMock(return_value={"specialty": "Терапевт"})), \
                 patch.object(assistant.user_memory, "update_clinician_memory_async", AsyncMock()):
                await assistant.handle_private_message(bot, ev)

            assert len(prompts_seen) >= 2
            retry_prompt = prompts_seen[1]
            # History marker must appear once (inside <pm_dialogue_history>), NOT duplicated at bottom
            assert retry_prompt.count("HIST_UNIQUE_42") == 1
            assert "Актуальный контекст текущего вопроса:" not in retry_prompt
            # Grounding beyond 5000 chars MUST survive on retry
            assert "MARKER_GT_END_20K" in retry_prompt

        asyncio.run(_scenario())


def test_nba_derived_doc_keeps_extended_context_limits(tmp_path):
    with _isolated_state_and_db(str(tmp_path), "nba_ctx.db"):
        async def _scenario():
            await database.init_db()
            chat_id = 554433
            user_txt = ("U" * 3000) + " USER_TAIL_3000"
            asst_txt = ("A" * 6000) + " ASST_TAIL_6000"
            await database.save_pm_message(chat_id, "User", user_txt)
            await database.save_pm_message(chat_id, "Assistant", asst_txt)
            captured = {}

            async def _fake_llm(prompt, ctx, timeout=None):
                captured["prompt"] = prompt
                return SimpleNamespace(text="📋 <b>Запись для карты 043/у</b>\n<code>Готово</code>"), None

            ev = SimpleNamespace(answer=AsyncMock())
            bot = _ChunkCapturingBot()
            with patch.object(assistant, "generate_gemini_text_async", side_effect=_fake_llm):
                await assistant._generate_pm_case_derived_doc(bot, ev, chat_id, mode="rec")

            assert "USER_TAIL_3000" in captured["prompt"]
            assert "ASST_TAIL_6000" in captured["prompt"]

        asyncio.run(_scenario())
