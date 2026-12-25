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


def test_outreach_topic_hash_catches_optibond_and_dentin_synonyms():
    h1 = po._compute_outreach_topic_hashes("Пересушивание дентина с OptiBond FL: коллагеновой сети нужен влажно-глянцевый вид")
    h2 = po._compute_outreach_topic_hashes("При работе с OptiBond FL избегай пересушивания и держи влажный блеск коллагеновой матрицы")
    assert h1 and h2 and set(h1) & set(h2)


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
