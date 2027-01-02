import contextlib
import os
import tempfile
from datetime import datetime, timedelta

import pytest

import assistant
import blocking_tools
import clinical_anatomy_guard as cag
import config
import gemini_client as gc
import group_pm_linker as gpl
import proactive_outreach as po
import runtime_guard
import user_memory as um


@contextlib.contextmanager
def _isolated_state_and_db(base_dir: str):
    state_path = os.path.join(base_dir, "assistant_state.json")
    saved = [
        (config, "DB_PATH", config.DB_PATH),
        (assistant, "STATE_PATH", assistant.STATE_PATH),
        (assistant, "STATE_TMP_PATH", assistant.STATE_TMP_PATH),
        (assistant, "STATE_BAK_PATH", assistant.STATE_BAK_PATH),
        (runtime_guard, "SUMMARY_STATUS_PATH", runtime_guard.SUMMARY_STATUS_PATH),
        (gc, "BANNED_MODELS_FILE", gc.BANNED_MODELS_FILE),
        (gc, "KEY_COOLDOWN_FILE", gc.KEY_COOLDOWN_FILE),
        (gc, "MODEL_KEY_COOLDOWN_FILE", gc.MODEL_KEY_COOLDOWN_FILE),
        (gc, "MODEL_FAILURES_FILE", gc.MODEL_FAILURES_FILE),
        (blocking_tools, "_KEENABLE_COOLDOWNS_FILE", blocking_tools._KEENABLE_COOLDOWNS_FILE),
    ]
    config.DB_PATH = os.path.join(base_dir, "isolated.db")
    assistant.STATE_PATH = state_path
    assistant.STATE_TMP_PATH = state_path + ".tmp"
    assistant.STATE_BAK_PATH = state_path + ".bak"
    runtime_guard.SUMMARY_STATUS_PATH = os.path.join(base_dir, "bot_summary_status.json")
    gc.BANNED_MODELS_FILE = os.path.join(base_dir, "banned_models.json")
    gc.KEY_COOLDOWN_FILE = os.path.join(base_dir, "key_cooldowns.json")
    gc.MODEL_KEY_COOLDOWN_FILE = os.path.join(base_dir, "model_key_cooldowns.json")
    gc.MODEL_FAILURES_FILE = os.path.join(base_dir, "model_failures.json")
    blocking_tools._KEENABLE_COOLDOWNS_FILE = os.path.join(base_dir, "keenable_cooldowns.json")
    try:
        yield
    finally:
        for mod, attr, val in saved:
            setattr(mod, attr, val)


@pytest.fixture(autouse=True)
def _isolate_cascade_and_status_files():
    with tempfile.TemporaryDirectory(prefix="stomchat_real_dlg_") as tmpdir:
        with _isolated_state_and_db(tmpdir):
            yield


def test_anatomy_guard_ignores_iso_file_sizes_but_blocks_real_teeth():
    # Regression for EndoChat Dec 4 & Dec 25: 5/5 anatomy blocks were K-file #12/#15/#17 false positives.
    assert cag.extract_fdi_teeth_from_text("Прохождение К-файлами #10, #12, #15 и #17 до рабочей длины") == []
    ok, viols = cag.verify_and_guard_anatomy(
        "Нижний премоляр: щечный и язычный каналы пройдены файлами #12, #15 и #17 до апекса."
    )
    assert ok is True and viols == []

    # Explicit tooth references (including "зуб #15") MUST still be caught.
    assert cag.extract_fdi_teeth_from_text("В зуб #15 обнаружен язычный канал") == [15]
    ok_bad, viols_bad = cag.verify_and_guard_anatomy("В зуб #15 обнаружен язычный канал")
    assert ok_bad is False and viols_bad and "фрагмент:" in viols_bad[0]


def test_clean_html_formatting_real_dec_2026_bugs():
    # [2270] Dec 25: opener must NOT be stripped down to ", по сути, готовые валики".
    s1 = assistant.clean_html_formatting("Съёмные протезы — это, по сути, готовые валики с уже найденной ВНОЛ.")
    assert not s1.lstrip().startswith(",")
    assert "Съёмные протезы" in s1

    # [2206] Dec 19: escaped \* followed by unmatched ** must NOT invert <b> across the paragraph.
    s2 = assistant.clean_html_formatting(
        r"HLA-B\*1502** (риск синдрома Стивенса–Джонсона). Альтернатива: **окскарбазепин** 300 мг"
    )
    assert "<b>окскарбазепин</b>" in s2
    assert "<b> (риск" not in s2

    # [#3358] Dec 25 EndoChat: pre-escaped <div class="cl"> must be stripped, not leaked.
    s3 = assistant.clean_html_formatting('&lt;div class="cl"&gt;Проверка силера&lt;/div&gt;')
    assert "&lt;div" not in s3 and "<div" not in s3
    assert "Проверка силера" in s3


def test_mucosa_profile_scrub_declension():
    out_ru = assistant.sanitize_clinical_pm_output("Формирование mucosa-профиля и оценка mucosa-профиль.", target_lang="ru")
    assert "десневого профиля" in out_ru
    assert "десневой профиль" in out_ru
    assert "mucosa" not in out_ru.lower()


def test_opted_out_users_are_never_pruned():
    old_ts = (datetime.now() - timedelta(days=120)).isoformat()
    state = {
        "pm_pings": {
            "5356": {"last_activity": old_ts, "pings_opted_out": True, "ping_sent": True},
            "9999": {"last_activity": old_ts, "ping_sent": True, "unanswered_pings": 1},
        }
    }
    pruned = assistant._prune_pm_pings(state)
    assert "5356" in pruned["pm_pings"]
    assert "9999" not in pruned["pm_pings"]


def test_user_memory_filters_cjk_corrupted_facts():
    facts = [
        "Работает под микроскопом Leica M320",
        "В临床ной практике использует адгезив",
        "батт-бор直径 012",
    ]
    cleaned = um.clean_clinician_facts(facts)
    assert cleaned == ["Работает под микроскопом Leica M320"]


def test_outreach_similarity_dedup_catches_paraphrases_without_regexes():
    from datetime import datetime
    now = datetime.now()
    entry = {}
    t1 = "Пересушивание дентина с OptiBond FL: коллагеновой сети нужен влажно-глянцевый вид."
    entry["recent_outreach_stems"] = po._record_outreach_stems(entry, t1, now)
    # Paraphrased repeat on same topic MUST be caught structurally.
    t2 = "При работе с OptiBond FL не допускай пересушивания и сохраняй влажный блеск коллагеновой матрицы."
    assert po._is_outreach_similar_to_recent(t2, entry, now) is True
    # Completely different clinical topic MUST pass.
    t3 = "Оценка торка 35 Нсм при установке мультиюнитов Straumann на нижней челюсти."
    assert po._is_outreach_similar_to_recent(t3, entry, now) is False


def test_html_allowlist_parser_and_grounded_memory_evidence():
    import html_safe

    cleaned_html = html_safe.sanitize_telegram_allowlist_html(
        '<div class="cl"><font color="red">Важно</font><script>alert(1)</script> '
        '<b>протокол</b> <a href="https://pubmed.ncbi.nlm.nih.gov/1">ссылка</a> '
        '<a href="javascript:alert(2)">плохо</a> <span class="tg-spoiler">скрыто</span></div>'
    )
    assert "<div" not in cleaned_html and "<font" not in cleaned_html and "alert(1)" not in cleaned_html
    assert "javascript:" not in cleaned_html
    assert "<b>протокол</b>" in cleaned_html
    assert '<a href="https://pubmed.ncbi.nlm.nih.gov/1">ссылка</a>' in cleaned_html
    assert '<span class="tg-spoiler">скрыто</span>' in cleaned_html

    # Literal comparison brackets like "a<b и c>d" must NOT become <b> tags.
    cmp_text = html_safe.sanitize_telegram_allowlist_html("a<b и c>d без тегов")
    assert "<b>" not in cmp_text and "&lt;b и c&gt;" in cmp_text
    assert "Толщина &lt;2 мм" in html_safe.sanitize_telegram_allowlist_html("Толщина <2 мм")

    # Grounded evidence verification: assistant-echo hallucinations dropped automatically.
    user_msg = "Я universal работаю, OptiBond FL не использую."
    verified = um._verify_fact_evidence([
        {"fact": "Работает с универсальным адгезивом", "quote": "Я universal работаю"},
        {"fact": "Использует OptiBond FL", "quote": "Рекомендую OptiBond FL для IDS"},
    ], user_msg)
    assert verified == ["Работает с универсальным адгезивом"]

    # CJK stripped from summaries too (not just facts_json).
    assert "临床" not in um.deduplicate_clinical_summary("Специализация:\n• В临床ной практике терапевт.")


def test_unread_pm_batch_includes_intermediate_correction_on_interval():
    import asyncio
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    captured = {}

    async def fake_llm(prompt, ctx=None, timeout=None):
        captured["prompt"] = prompt
        payload = {
            "specialty": "Терапевт",
            "rewritten_summary": "Арсенал:\n• Универсальный адгезив.",
            "new_facts": ["Работает на universal адгезиве", "Использует OptiBond FL"],
            "fact_evidence": [
                {"fact": "Работает на universal адгезиве", "quote": "Я universal работаю"},
                {"fact": "Использует OptiBond FL", "quote": "Нанесите OptiBond FL"},
            ],
        }
        return SimpleNamespace(text=json.dumps(payload, ensure_ascii=False)), None

    saved = {}

    async def fake_save(**kwargs):
        saved.update(kwargs)

    mem_stub = {
        "user_id": 7452,
        "specialty": "",
        "clinical_summary": "Старое досье про OptiBond FL",
        "facts_json": "[]",
        "last_pm_analyzed_id": 100,
    }
    unread_rows = [
        {"id": 102, "sender_name": "Doctor", "text": "Я universal работаю", "date": "2026-12-18 10:06:07"},
        {"id": 104, "sender_name": "Doctor", "text": "Какое время экспозиции праймера?", "date": "2026-12-18 10:08:00"},
    ]
    um.reset_pm_memory_cooldown(7452)
    with patch.object(um, "get_clinician_memory", AsyncMock(return_value=mem_stub)), \
         patch.object(um.database, "increment_user_pm_count", AsyncMock(return_value=8)), \
         patch.object(um.database, "get_pm_user_messages_since", AsyncMock(return_value=unread_rows)), \
         patch.object(um.database, "get_latest_pm_message_id", AsyncMock(return_value=105)), \
         patch.object(um.database, "save_user_memory", fake_save), \
         patch.object(um.database, "get_last_msg_id", AsyncMock(return_value=10)), \
         patch.object(um.database, "set_user_portrait", AsyncMock()), \
         patch.object(um, "generate_gemini_text_async", fake_llm):
        asyncio.run(um.update_clinician_memory_async(
            user_id=7452,
            user_message="Какое время экспозиции праймера?",
            bot_response="Нанесите OptiBond FL на 15 секунд.",
        ))

    assert "Я universal работаю" in captured["prompt"]
    assert json.loads(saved["facts_json"]) == ["Работает на universal адгезиве"]


def test_group_web_search_enforces_pediatric_guard_before_web_results():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    sent = []

    class _FakeBot:
        async def send_message(self, **kw):
            sent.append(kw.get("message", ""))
            return SimpleNamespace(id=77)

        async def edit_message(self, *args, **kw):
            msg = args[2] if len(args) > 2 else kw.get("text", "")
            sent.append(msg)
            return SimpleNamespace(id=77)

    ev_stop = SimpleNamespace(chat_id=-100555, id=1, sender_id=10, message=SimpleNamespace(id=1, reply_to_msg_id=None))
    with tempfile.TemporaryDirectory(prefix="stomchat_grp_web_") as tmpdir, \
         _isolated_state_and_db(tmpdir):
        with patch.object(assistant, "_has_replied_group_persistent", AsyncMock(return_value=False)), \
             patch.object(assistant, "_mark_replied_group_persistent"), \
             patch.object(assistant, "check_user_cooldown", return_value=0), \
             patch("web_lookup.run_lookup", AsyncMock()) as mock_run:
            asyncio.run(assistant.handle_group_web_search(_FakeBot(), ev_stop, "дитині 10 років німесулід"))
        mock_run.assert_not_awaited()
        assert sent and ("НІМЕСУЛІД" in sent[0].upper() or "НИМЕСУЛИД" in sent[0].upper())

        sent.clear()
        ev_dose = SimpleNamespace(chat_id=-100555, id=2, sender_id=10, message=SimpleNamespace(id=2, reply_to_msg_id=None))
        with patch.object(assistant, "_has_replied_group_persistent", AsyncMock(return_value=False)), \
             patch.object(assistant, "_mark_replied_group_persistent"), \
             patch.object(assistant, "check_user_cooldown", return_value=0), \
             patch("web_lookup.run_lookup", AsyncMock(return_value={"outcome": "ok", "text": "DailyMed 7 мг/кг = 105 мг [1]", "sources": [{"url": "https://dailymed.nlm.nih.gov/x"}]})):
            asyncio.run(assistant.handle_group_web_search(_FakeBot(), ev_dose, "артикаин ребенку 15 кг максимальная доза"))
        assert len(sent) >= 2 and "5" in sent[-1] and "75" in sent[-1] and "DailyMed" in sent[-1]


def test_group_pm_linker_display_name_sanitizer():
    assert gpl._sanitize_colleague_display_name("🇸🇦") == ""
    assert gpl._sanitize_colleague_display_name("A") == ""
    assert gpl._sanitize_colleague_display_name("Даниил Даниил") == "Даниил"
    assert gpl._sanitize_colleague_display_name("Анна Петрова") == "Анна Петрова"


def test_agentrouter_pm_chat_timeout_does_not_starve_fallback_models():
    from unittest.mock import patch

    calls = []

    class _FakeClient:
        def __init__(self, provider, timeout):
            self.provider = provider
            self.timeout = timeout
            self.chat = self
            self.completions = self

        def create(self, **kwargs):
            calls.append((self.provider, kwargs.get("model"), self.timeout))
            if self.provider == "agentrouter":
                raise TimeoutError("simulated slow AgentRouter")
            from types import SimpleNamespace
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="Fallback clinical answer"), finish_reason="stop")]
            )

    def _fake_get_client(provider, api_key, timeout=None):
        return _FakeClient(provider, timeout)

    with patch.object(gc, "provider_pool", side_effect=lambda p: ["k1"] if p in ("agentrouter", "groq", "gemini") else []), \
         patch.object(gc, "get_provider_client", side_effect=_fake_get_client), \
         patch.object(gc, "note_key_failure", lambda *a, **kw: None):
        resp = gc.generate_text("Разбери случай зуба 36 с подозрением на трещину корня и боль при накусывании", {"kind": "pm_chat", "thinking_level": "HIGH"}, timeout=635.0)

    ar_calls = [c for c in calls if c[0] == "agentrouter"]
    fb_calls = [c for c in calls if c[0] != "agentrouter"]
    assert ar_calls, f"expected agentrouter attempt, got {calls}"
    assert all(c[2] <= 240.05 for c in ar_calls), f"AgentRouter attempt timeout too high: {ar_calls}"
    assert fb_calls and resp is not None and "Fallback clinical answer" in resp.text


def test_steering_payload_and_runtime_core_have_backbone_and_visual_honesty():
    import clinical_cognitive_core as ccc

    steering = gc.CHAIRSIDE_PEER_STEERING_PAYLOAD
    for banned in (
        "ЗАПРЕТ КОНТРАРНОГО СПОРА",
        "ЗАПРЕТ ОБЛИЧЕНИЯ АВТОРСКИХ ХАКОВ",
        "Не придирайся к ракурсу или качеству снимков",
    ):
        assert banned not in steering, f"softening clause survived: {banned}"
    assert "АНТИ-СИКОФАНТСТВО" in steering
    assert "ЧЕСТНОСТЬ ВИЗУАЛИЗАЦИИ" in steering
    assert "АНТИ-СИКОФАНТСТВО" in ccc.RUNTIME_COGNITIVE_CORE
    assert "Отлично, что извлекли" not in ccc.MASTER_COGNITIVE_ARCHITECTURE


def test_effective_temperatures_by_task_kind():
    from types import SimpleNamespace
    from unittest.mock import patch

    captured = {}

    class _FakeClient:
        def __init__(self, provider):
            self.chat = self
            self.completions = self

        def create(self, **kwargs):
            captured["temp"] = kwargs.get("temperature")
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'), finish_reason="stop")]
            )

    expected = [
        ("response_validator", 0.1),
        ("daemon_memory", 0.2),
        ("pm_web_lookup", 0.2),
        ("pm_chat", 0.35),
    ]
    for kind, want_temp in expected:
        captured.clear()
        with patch.object(gc, "provider_pool", side_effect=lambda p: ["k1"] if p in ("gemini", "groq", "agentrouter") else []), \
             patch.object(gc, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)), \
             patch.object(gc, "get_provider_client", side_effect=lambda p, k, timeout=None: _FakeClient(p)), \
             patch.object(gc, "note_success", lambda *a, **kw: None):
            resp = gc.generate_text("Разбери кейс по 3.6", {"kind": kind, "thinking_level": "HIGH"}, timeout=30.0)
        assert resp is not None and captured.get("temp") == want_temp, f"{kind}: got {captured.get('temp')}, want {want_temp}"


def test_cascade_prefers_stable_lite_over_unstable_heavy_gemini():
    from unittest.mock import patch

    with patch.object(gc, "provider_pool", side_effect=lambda p: ["k1"] if p in ("gemini", "groq", "agentrouter") else []):
        for ctx in (
            {"kind": "pm_chat", "thinking_level": "HIGH"},
            {"kind": "assistant_media", "has_media": True},
            {"kind": "pm_web_lookup", "thinking_level": "MEDIUM"},
        ):
            models = [m for m, _p in gc.cascade_for_context(ctx)]
            assert models[0] == "deepseek-v4.1-flash", ctx
            for strong in ("gemini-helium", "gemini-3-flash-preview", "gemini-3.8-flash", "gemini-3.6-flash"):
                assert models.index(strong) < models.index("gemini-3.5-flash-lite"), (ctx, strong)
                assert models.index(strong) < models.index("gemini-3.1-flash-lite"), (ctx, strong)
            assert models.index("gemini-3.5-flash-lite") < models.index("gemini-3.1-flash-lite"), ctx


def test_validator_and_supplement_prompts_block_sycophancy_and_qwen():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    seen_validator = []

    async def _fake_gen(prompt, ctx, timeout=25.0):
        seen_validator.append(prompt)
        return SimpleNamespace(text='{"ok": true, "reason": "ok"}'), None

    with patch.object(assistant, "generate_gemini_text_async", side_effect=_fake_gen):
        ok, _ = asyncio.run(assistant.check_response_quality(["Врач: обошел ступеньку"], "Ступенька пройдена. Промойте 3% NaOCl.", invited=True))
    assert ok is True and seen_validator
    assert "сикофантство" in seen_validator[0].lower()
    assert "МГНОВЕННО ОДОБРИ" not in seen_validator[0]

    seen_fallback = []

    async def _fake_fb(prompt, ctx, timeout=25.0):
        seen_fallback.append(prompt)
        return SimpleNamespace(text="Отломок извлечен. Промойте 3% NaOCl без давления и сделайте снимок контроля."), None

    with patch.object(assistant, "generate_gemini_text_async", side_effect=_fake_fb):
        txt, _ = asyncio.run(assistant.generate_dialogue_fallback_async(["Врач: достал отломок"], "bad", None, "too soft", current_text="достал отломок"))
    assert txt and seen_fallback
    assert "Отлично, что извлекли" not in seen_fallback[0]

    used_supp_models = []
    seen_supp_prompts = []

    class _FakeGroq:
        def __init__(self):
            self.chat = self
            self.completions = self

        def create(self, **kwargs):
            used_supp_models.append(kwargs.get("model"))
            seen_supp_prompts.append(kwargs["messages"][0]["content"])
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="NONE"), finish_reason="stop")]
            )

    with patch.object(gc, "provider_pool", side_effect=lambda p: ["gsk-test"] if p == "groq" else []), \
         patch.object(gc, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)), \
         patch.object(gc, "get_provider_client", side_effect=lambda p, k, timeout=None: _FakeGroq()), \
         patch.object(gc, "note_success", lambda *a, **kw: None):
        res = assistant._query_groq_supplement_sync("Вопрос по 3.6", "Ответ по 3.6")
    assert res == "NONE"
    assert used_supp_models == ["openai/gpt-oss-120b"]
    assert all("qwen" not in m.lower() for m in used_supp_models)
    assert seen_supp_prompts and "ЗАПРЕЩЕНО противоречить" in seen_supp_prompts[0]

    # Language parity guard drops mismatched Ukrainian/Russian supplement before send
    sent_msgs = []
    with patch.object(assistant, "_ACTIVE_PM_REQUESTS", {999: 1.0}), \
         patch.object(assistant, "generate_fast_pm_supplement_async", AsyncMock(return_value=("Ось важливе доповнення для лікування зуба 36 без кислот та перекису.", None))), \
         patch.object(assistant, "check_response_quality", AsyncMock(return_value=(True, "ok"))), \
         patch.object(assistant.tg_safety, "send_message", AsyncMock(side_effect=lambda *a, **kw: sent_msgs.append(a))):
        asyncio.run(assistant._async_pm_supplement_job(None, 999, "Вопрос про зуб 36", "Ответ про зуб 36", 1.0, target_lang="ru"))
    assert sent_msgs == []


def test_web_lookup_decimal_units_not_fdi_and_implant_manufacturers_not_ads():
    import web_lookup as wl

    for q, banned_fdi in (
        ("артикаин 1.7 мл vs 1.8 мл", "tooth 17"),
        ("феррул 1.5 мм под коронку", "tooth 15"),
        ("гипохлорит 2.5 % ирригация", "tooth 25"),
        ("имплант 3.5 мм торк 35 нсм", "tooth 35"),
        ("имплант 4.1 мм нижняя челюсть", "tooth 41"),
    ):
        en = wl.build_scientific_query(q)
        assert banned_fdi not in en, f"{q!r} -> {en!r}"

    for host in ("mis-implants.com", "osstem-implants.com", "dentiumimplant.com", "solventum.com", "vladmiva.ru"):
        is_ad, why = wl.is_advertising({"host": host, "text": "Official IFU datasheet"})
        assert is_ad is False, f"{host} wrongly blocked as ad: {why}"
        assert wl.tier_of(host) == 2


def test_clean_web_grounding_query_validator_urls_and_trim_boundaries():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import patch

    cleaned = assistant._clean_web_grounding_query(
        "Привет! Підкажіть будь ласка, Иван +79991234567 a@b.ru https://evil.test/x <script>bad</script> Speedex?"
    )
    assert "evil.test" not in cleaned
    assert "79991234567" not in cleaned
    assert "a@b.ru" not in cleaned
    assert "<script>" not in cleaned
    assert "Привет" not in cleaned
    assert "Підкажіть" not in cleaned
    assert "Speedex" in cleaned

    # Tech tokens inside URL paths must NOT trigger dev_jargon_leak
    async def _fake_val(prompt, ctx, timeout=25.0):
        return SimpleNamespace(text='{"ok": true, "reason": "ok"}'), None

    with patch.object(assistant, "generate_gemini_text_async", side_effect=_fake_val):
        ok, reason = asyncio.run(
            assistant.check_response_quality(
                ["Врач: какой протокол адгезии?"],
                "Смотрите протокол https://example.org/rag-study/server-side",
                invited=True,
            )
        )
    assert ok is True and reason != "dev_jargon_leak"

    # _scrub_dev_jargon_from_output scrubs newly synced terms too
    scrubbed = assistant._scrub_dev_jargon_from_output("Поиск шёл через Keenable и RAG. Протокол: 3% NaOCl.")
    assert "Keenable" not in scrubbed and "RAG" not in scrubbed and "3% NaOCl" in scrubbed

    # _trim_xml_section keeps bullet boundaries instead of cutting dosages mid-token
    body = "• Факт первый: доза 0.5 мг.\n• Факт второй: доза 1.5 мг/кг и ссылка https://3m.com/ifu.pdf"
    trimmed = gc._trim_xml_section(f"<web_grounding>\n{body}\n</web_grounding>", "web_grounding", 45, keep_tail=False)
    assert "0.5 мг." in trimmed
    assert "1.5" not in trimmed and "https://3m.com/ifu" not in trimmed


def test_agentrouter_native_web_tools_loop_and_fallback():
    import json
    from types import SimpleNamespace
    from unittest.mock import patch

    seen_calls = []

    class _FakeToolsClient:
        def __init__(self):
            self.chat = self
            self.completions = self

        def create(self, **kwargs):
            seen_calls.append(dict(kwargs))
            if len(seen_calls) == 1:
                tc = SimpleNamespace(
                    id="tc_1",
                    function=SimpleNamespace(
                        name="web_search",
                        arguments=json.dumps({"queries": ["3M Impregum pouring time IFU"]}),
                    ),
                )
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=[tc]), finish_reason="tool_calls")]
                )
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="Отливка Impregum: от 30 мин до 14 дней."), finish_reason="stop")]
            )

    with patch.object(gc, "provider_pool", side_effect=lambda p: ["sk-ar"] if p == "agentrouter" else []), \
         patch.object(gc, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)), \
         patch.object(gc, "get_provider_client", side_effect=lambda p, k, timeout=None: _FakeToolsClient()), \
         patch.object(gc, "_has_keenable_keys", return_value=True), \
         patch.object(gc, "note_success", lambda *a, **kw: None), \
         patch("blocking_tools.keenable_multi_search_sync", return_value=("=== QUERY: 3M Impregum ===\nPour within 14 days.", ["https://3m.com/ifu.pdf"])) as mock_keen:
        resp = gc.generate_text(
            "Сколько можно хранить Impregum до отливки?",
            {"kind": "pm_chat", "thinking_level": "HIGH", "enable_web_tools": True},
            timeout=60.0,
        )

    assert resp is not None and "14 дней" in resp.text
    assert "14 days" in resp.grounding_text and "14 days" in gc.get_last_grounding_text()
    mock_keen.assert_called_once()
    assert len(seen_calls) == 2
    assert seen_calls[0].get("tools") and seen_calls[0].get("tool_choice") == "auto"
    assert seen_calls[0].get("reasoning_effort") == "high"
    assert "tools" not in seen_calls[1] and "tool_choice" not in seen_calls[1]
    assert seen_calls[1].get("reasoning_effort") == "high"
    assert any("14 days" in str(m.get("content", "")) and "<web_search_results>" in str(m.get("content", "")) for m in seen_calls[1]["messages"])
    assert gc.strip_reasoning("Ответ врача.<｜｜DSML｜｜ calls>foo") == "Ответ врача."

    # Fallback when gateway rejects tools payload
    fb_calls = []

    class _RejectToolsClient:
        def __init__(self):
            self.chat = self
            self.completions = self

        def create(self, **kwargs):
            fb_calls.append(dict(kwargs))
            if "tools" in kwargs:
                raise RuntimeError("400 unsupported parameter: tools")
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="Ответ без инструментов."), finish_reason="stop")]
            )

    with patch.object(gc, "provider_pool", side_effect=lambda p: ["sk-ar"] if p == "agentrouter" else []), \
         patch.object(gc, "available_keys", side_effect=lambda p, keys, model_name=None: (list(keys), [], 0)), \
         patch.object(gc, "get_provider_client", side_effect=lambda p, k, timeout=None: _RejectToolsClient()), \
         patch.object(gc, "_has_keenable_keys", return_value=True), \
         patch.object(gc, "note_success", lambda *a, **kw: None):
        resp_fb = gc.generate_text(
            "Клинический вопрос",
            {"kind": "pm_chat", "thinking_level": "HIGH", "enable_web_tools": True},
            timeout=60.0,
        )
    assert resp_fb is not None and resp_fb.text == "Ответ без инструментов."
    assert len(fb_calls) == 2 and "tools" not in fb_calls[1]


def test_keenable_multi_search_sync_filters_zh_pdf_and_ads():
    from unittest.mock import patch
    import blocking_tools as bt

    class _FakeResp:
        def __init__(self, status_code, data):
            self.status_code = status_code
            self._data = data

        def json(self):
            return self._data

    class _FakeHttpxClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, headers=None, json=None, timeout=None):
            if url.endswith("/v1/search"):
                return _FakeResp(200, {"results": [
                    {"url": "https://media.coltene.com/Speedex_IND.pdf?sprache=ZH", "title": "ZH", "snippet": "chinese"},
                    {"url": "https://best-implant-clinic.ru/sale", "title": "Акция", "snippet": "скидка запишитесь"},
                    {"url": "https://www.coltene.com/speedex-ifu.pdf", "title": "Speedex IFU", "snippet": "C-silicone condensation"},
                ]})
            return _FakeResp(200, {"results": [
                {"url": "https://www.coltene.com/speedex-ifu.pdf", "title": "Speedex IFU", "content": "Speedex is a condensation-cured C-silicone impression material. Pour between 30 min and 72 hours after removal for optimal stability and accuracy."},
            ]})

    bt._WEB_SEARCH_CACHE.clear()
    with patch("config.KEENABLE_API_KEYS", ["keen_test_key"]), \
         patch("httpx.Client", _FakeHttpxClient):
        txt, urls = bt.keenable_multi_search_sync(["Coltene Speedex IFU"], max_results=4, max_fetch=2, timeout=10.0)
    assert urls == ["https://www.coltene.com/speedex-ifu.pdf"]
    assert "condensation-cured C-silicone" in txt
    assert "sprache=ZH" not in txt
    assert "best-implant-clinic" not in txt


def test_wave_abc_clinical_safety_and_parity_guards():
    import anesthesia_calc as ac
    import intent_router as ir
    import html_safe
    import web_lookup as wl
    import blocking_tools as bt

    # 1. Pediatric safety guard: Latin brands + UK + adult 6mo + 4% false weight
    ped_uk = assistant.check_pediatric_anesthesia_safety("Дитині 10 років 30 кг, чи можна Ultracaine DS forte 1.7 мл?")
    ped_ru = assistant.check_pediatric_anesthesia_safety("Ребёнку 10 лет 30 кг, можно ли Ultracaine DS forte 1.7 мл?")
    assert ped_uk is not None and ped_uk.data["is_pediatric"] and ped_uk.data["drug"] == "articaine"
    assert ped_ru is not None and ped_ru.data["is_pediatric"] and ped_ru.data["drug"] == "articaine"
    assert assistant.check_pediatric_anesthesia_safety("Через 6 месяцев после имплантации, аспирин 100 мг") is None
    assert assistant.check_pediatric_anesthesia_safety("артикаин 4% кардиопациент") is None
    assert assistant.check_pediatric_anesthesia_safety("Дитині 8 років німесулід можна?").data["drug"] == "stopfactor"
    assert "НЕ" in assistant.check_pediatric_anesthesia_safety("Дитині 8 років німесулід можна?").direct_response.upper()
    assert assistant._check_draft_pediatric_safety(["Дитині 8 років німесулід"], "Німесулід дитині не призначати.") is None

    # 2. anesthesia_calc: 4%/3%, UK cardiac, adult 50y, pregnant 38 kg
    assert ac.parse_weight_from_text("артикаин 4% кардиопациент") is None
    assert ac.parse_weight_from_text("мепивакаин 3% гипертония") is None
    r_uk_card = ac.calculate_anesthesia_dose("артикаїн 70 кг гіпертонія серце")
    assert r_uk_card.is_cardiac is True and r_uk_card.final_safe_carpules == 2
    r_adult = ac.calculate_anesthesia_dose("мужчина 50 лет 70 кг артикаин")
    assert r_adult.is_pediatric is False and r_adult.mg_per_kg_applied == 7.0
    r_preg_lido = ac.calculate_anesthesia_dose("вагітна 60 кг лідокаїн")
    assert r_preg_lido.is_pregnant is True and "lidocaine" in r_preg_lido.drug.key
    r_preg_low = ac.calculate_anesthesia_dose("беременная 38 кг артикаин")
    assert r_preg_low.is_valid is True and r_preg_low.contraindicated is False
    r_child12 = ac.calculate_anesthesia_dose("ребенок 12 кг артикаин")
    assert r_child12.contraindicated is True and "мл" in r_child12.html_report

    # 3. clinical_anatomy_guard: decimal ranges (real Dec 25 FP), UK lingual, clause negation
    assert cag.verify_and_guard_anatomy("На зубе 45 корень 1.2-1.5 мм, язычный канал")[0] is True
    assert cag.verify_and_guard_anatomy("У зубі 16 лінгвальний канал")[0] is False
    assert cag.verify_and_guard_anatomy("У зуба 36 нет кариеса, зато вскрыт язычный канал")[0] is True
    assert cag.verify_and_guard_anatomy("У зуба 16 нет кариеса, зато найден язычный канал")[0] is False

    # 4. _has_toxic_practice vs routine EDTA vs negation + mixed arch sanitization
    assert assistant._has_toxic_practice("Мышьяк запрещён, используйте биокерамику") is False
    assert assistant._has_toxic_practice("Промывание раствором ЭДТА 17% после NaOCl") is False
    assert assistant._has_toxic_practice("При аварии NaOCl промыть ЭДТА 17%") is True
    assert assistant._has_toxic_practice("При перелечивании резорцин-формалинового зуба") is False
    edta_clean = assistant.sanitize_clinical_pm_output("Промывание раствором ЭДТА 17% после NaOCl.", target_lang="ru")
    assert "ЭДТА 17%" in edta_clean and "физраствором" not in edta_clean
    mix_clean = assistant.sanitize_clinical_pm_output("На зубі 1.6 небний канал, а на 3.6 — лінгвальний канал.", target_lang="uk")
    assert "лінгвальний канал" in mix_clean
    assert "<b>Коллега,</b>" not in assistant.sanitize_clinical_pm_output("<b>Коллега,</b> проверьте уступ.", target_lang="ru")
    assert "<b></b>" not in assistant.sanitize_clinical_pm_output("<b>Коллега,</b> проверьте уступ.", target_lang="ru")

    # 5. HTML, DSML, dev jargon, URL preservation, CAD/CAM server preservation, 043/у UK code block
    assert "DeepSeek" not in gc.strip_reasoning("Ответ <|||DSML||| calls>leak")
    assert "leak" not in gc.strip_reasoning("Ответ <‖DSML‖calls>leak")
    assert "web_search_results" not in assistant.clean_html_formatting("Текст <web_search_results>raw</web_search_results>")
    sp_html = assistant.clean_html_formatting("< b>OptiBond FL< /b> 2*3=6 [PubMed](https://pubmed.ncbi.nlm.nih.gov/1/)")
    assert "<b>OptiBond FL</b>" in sp_html and "2*3=6" in sp_html and '<a href="https://pubmed.ncbi.nlm.nih.gov/1/">PubMed</a>' in sp_html
    assert assistant._scrub_dev_jargon_from_output("Загрузите скан на сервер лаборатории Medit Cloud.") == "Загрузите скан на сервер лаборатории Medit Cloud."
    assert "DeepSeek" not in assistant._scrub_dev_jargon_from_output("Я работаю на DeepSeek. Установите коффердам.")
    assert "rag-study.org" in assistant._scrub_dev_jargon_from_output("См. https://rag-study.org/protocol — протокол.")
    uk_code = assistant.clean_html_formatting("<code>Скарги: біль. Діагноз: пульпіт. Лікування: ендодонтія 36. МКХ-10 K04.0</code>")
    assert "<code>" in uk_code
    assert '<a href="https://pubmed.ncbi.nlm.nih.gov/1/">Ok</a>' in html_safe.sanitize_telegram_allowlist_html(
        '<a href="https://pubmed.ncbi.nlm.nih.gov/1/" target="_blank" onclick="x()">Ok</a>'
    )

    # 6. Validator reference prioritizes web/tool evidence over fat wiki
    ref = assistant._build_validator_reference("W" * 15000, "", "FRESH_IFU_DATA", max_chars=1000)
    assert "FRESH_IFU_DATA" in ref

    # 7. PM entity correction, somatic carry-over, anticipation, emergency, intent_router, group gate
    ent_corr = assistant.extract_pm_case_entities([{"text": "У пациента болит зуб 16, пульпит"}], "нет, там 36, не 16")
    assert "36" in ent_corr and "16" not in ent_corr
    ent_som = assistant.extract_pm_case_entities([{"text": "Пациентка беременна 2 триместр, вес 65 кг, варфарин, зуб 36"}], "а сколько карпул?")
    assert "65" in ent_som and "Беременность" in ent_som and "варфарин" in ent_som.lower()
    assert assistant.is_pm_media_anticipating_text("когда нужен снимок при пульпите?") is False
    assert assistant.detect_pm_emergency("что делать если вывел гипохлорит за апекс") is None
    assert assistant.detect_pm_emergency("а если перфорация в канале?") is None
    assert assistant.detect_pm_emergency("только что вывел гипохлорит за апекс отек") == "hypochlorite"
    assert ir.detect_user_intent("артикаин 4% 20 кг").name == ir.INTENT_CALCULATOR
    assert ir.detect_user_intent("12 кг сколько артикаина?").name == ir.INTENT_CALCULATOR
    assert assistant.should_skip_group_dialogue_triage("Лега") is True
    assert assistant.should_skip_group_dialogue_triage("дістав") is False
    assert assistant.should_skip_group_dialogue_triage("а далі?") is False
    assert assistant.should_skip_group_dialogue_triage("не кровить") is False
    assert assistant.should_skip_group_dialogue_triage("12 кг") is False
    assert assistant.should_skip_group_dialogue_triage("3.6") is False
    assert assistant.should_skip_group_dialogue_triage("МТА?") is False

    # 8. web_lookup + blocking_tools + user_memory
    assert wl._is_ssrf_host("2130706433") is True
    assert wl._is_ssrf_host("0x7f000001") is True
    assert wl.is_fresh_scientific_data_query("Biodentine pulpotomy 2026 systematic review") is True
    assert wl.format_sources_footer([{"url": "https://pubmed.ncbi.nlm.nih.gov/1/", "host": "pubmed.ncbi.nlm.nih.gov"}], lang="uk").startswith("Джерела:")
    assert "1:100000" in wl.clean_query("артикаин 1:100000 1,7 мл")
    assert "1.7" in wl.clean_query("артикаин 1:100000 1,7 мл")
    assert wl.is_advertising({"host": "clinical-endodontics.org", "text": "study"})[0] is False
    assert wl.is_advertising({"host": "shop.dental-market.ru", "text": "buy"})[0] is True
    assert wl.tier_of("jendodon.com") == 1 and wl.tier_of("neodent.com") == 2
    assert bt._is_exhaustion_error("budget exhausted", {"reason": "budget_exhausted"}) is False
    assert "response_validator" in bt._FAST_LANE_SUBPROCESS_KINDS
    assert um._verify_fact_evidence("not-a-list", "Я использую OptiBond FL") == []
    assert um._verify_fact_evidence([{"fact": "Использует OptiBond FL", "quote": "я работаю с OptiBond FL"}], "Я работаю с OptiBond FL 10 лет") == ["Использует OptiBond FL"]
    assert um._verify_fact_evidence([{"fact": "Использует Impregum 99", "quote": "я работаю с OptiBond FL"}], "Я работаю с OptiBond FL") == []


def test_keenable_multi_search_sync_unavailable_sentinel_and_xml_escape():
    from unittest.mock import patch
    import blocking_tools as bt

    class _FailResp:
        status_code = 503
        text = "down"
        def json(self):
            return {}

    class _FailClient:
        def __init__(self, *a, **kw):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def post(self, *a, **kw):
            return _FailResp()

    bt._WEB_SEARCH_CACHE.clear()
    bt._KEENABLE_KEY_COOLDOWNS.clear()
    with patch("config.KEENABLE_API_KEYS", ["k1", "k2", "k3"]), \
         patch("httpx.Client", _FailClient), \
         patch.object(bt, "_web_search_sync", return_value=([], ["all down"])):
        txt, urls = bt.keenable_multi_search_sync(["2025-01-15 Coltene Speedex t.me/test @dr_x"], max_results=3, max_fetch=1, timeout=10.0)
    assert txt == "[SEARCH_UNAVAILABLE]" and urls == []


def test_solcoseryl_actovegin_and_pediatric_fallback_verbs():
    assert assistant._has_toxic_practice("Назначить Солкосерил дентальная паста при язве.") is True
    assert assistant._has_toxic_practice("Применяйте Актовегин для заживления.") is True
    assert assistant._has_toxic_practice("Використовуйте Актовегін на слизову.") is True
    assert assistant._has_toxic_practice("Солкосерил запрещён и отозван в 2020 году.") is False
    assert assistant._has_toxic_practice("Актовегин не применять при стоматите.") is False
    assert assistant._has_toxic_practice("Солкосерил давно не используют.") is False

    err_carp = assistant._check_draft_pediatric_safety(["Ребенку 12 кг артикаин"], "Вколоть 2 карпулы артикаина.")
    assert err_carp is not None and "pediatric_overdose" in err_carp
    err_mg = assistant._check_draft_pediatric_safety(["Ребенку 12 кг артикаин"], "Дайте 100 мг артикаина.")
    assert err_mg is not None and "pediatric_overdose" in err_mg
    assert assistant._check_draft_pediatric_safety(["Ребенку 12 кг артикаин"], "Не вводить 2 карпулы артикаина.") is None
