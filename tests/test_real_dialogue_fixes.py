from datetime import datetime, timedelta

import assistant
import clinical_anatomy_guard as cag
import gemini_client as gc
import group_pm_linker as gpl
import proactive_outreach as po
import user_memory as um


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
    with patch.object(assistant, "_has_replied_group_persistent", AsyncMock(return_value=False)), \
         patch.object(assistant, "_mark_replied_group_persistent"), \
         patch.object(assistant, "check_user_cooldown", return_value=0), \
         patch("web_lookup.run_lookup", AsyncMock()) as mock_run:
        asyncio.run(assistant.handle_group_web_search(_FakeBot(), ev_stop, "дитині 10 років німесулід"))
    mock_run.assert_not_awaited()
    assert sent and "НИМЕСУЛИД" in sent[0].upper()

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
    assert all(c[2] <= 85.0 for c in ar_calls), f"AgentRouter attempt timeout too high: {ar_calls}"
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
            assert models.index("gemini-3.1-flash-lite") < models.index("gemini-3.8-flash"), ctx
            assert models.index("gemini-3.5-flash-lite") < models.index("gemini-3.7-flash"), ctx
            assert models.index("gemini-3.1-flash-lite") < models.index("gemini-3.6-flash"), ctx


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
    assert "СИКОФАНТСТВО" in seen_validator[0]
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
