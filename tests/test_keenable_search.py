import types
from unittest.mock import patch

import httpx

import pytest
import blocking_tools as bt


@pytest.fixture(autouse=True)
def _isolate_keenable_cooldowns(tmp_path, monkeypatch):
    monkeypatch.setattr(bt, "_KEENABLE_COOLDOWNS_FILE", str(tmp_path / "keenable_cooldowns.json"))
    bt._KEENABLE_KEY_COOLDOWNS.clear()
    bt._WEB_SEARCH_CACHE.clear()
    yield
    bt._KEENABLE_KEY_COOLDOWNS.clear()
    bt._WEB_SEARCH_CACHE.clear()


def _fake_config(**overrides):
    defaults = {
        "SEARCH_PROVIDER": "keenable",
        "KEENABLE_API_KEYS": ["keen_fake_key_alpha_11111", "keen_fake_key_beta_22222"],
        "KEENABLE_SEARCH_MODE": "pro",
        "TAVILY_API_KEY": "tvly-fake-tavily-99999",
    }
    defaults.update(overrides)
    return types.SimpleNamespace(**defaults)


def test_redact_masks_keenable_and_aq_gemini_keys():
    raw = "err keen_fake_key_alpha_1234567890 and AQ.Ab8_FAKE_TEST_KEY_01234567890_XYZZY"
    red = bt._redact(raw)
    assert "keen_fake_key_alpha" not in red
    assert "AQ.Ab8_FAKE" not in red
    assert "***67890" in red
    assert "***XYZZY" in red


def test_keenable_primary_parses_results_and_rotates_on_429():
    bt._KEENABLE_KEY_COOLDOWNS.clear()
    seen_keys = []

    class FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload
            self.text = str(payload)

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, headers=None, json=None, timeout=None):
            if url == "https://api.keenable.ai/v1/fetch":
                assert json["urls"] == ["https://pubmed.ncbi.nlm.nih.gov/41290279"]
                assert json["content"]["max_chars"] == 6000
                assert "clinical facts" in json["content"].get("prompt", "")
                return FakeResp(
                    200,
                    {
                        "results": [
                            {
                                "url": "https://pubmed.ncbi.nlm.nih.gov/41290279",
                                "title": "Biodentine vs MTA pulpotomy",
                                "content": "Systematic Review. J Evid Based Dent Pract. 2025; doi:10.1016/j.jebdp.2025.102191. Full abstract confirms comparable 12-month clinical and radiographic success rates across included RCTs.",
                            }
                        ]
                    },
                )
            assert url == "https://api.keenable.ai/v1/search"
            assert json["mode"] == "pro"
            assert "PubMed" in json.get("objective", "")
            seen_keys.append(headers["X-API-Key"])
            if len(seen_keys) == 1:
                return FakeResp(429, {"error": "rate_limit"})
            return FakeResp(
                200,
                {
                    "results": [
                        {
                            "title": "Biodentine vs MTA pulpotomy",
                            "url": "https://pubmed.ncbi.nlm.nih.gov/41290279",
                            "snippet": "Meta-analysis shows comparable success rates.",
                        }
                    ]
                },
            )

    with patch.dict("sys.modules", {"config": _fake_config()}), patch.object(httpx, "Client", FakeClient):
        results, errors = bt._web_search_sync("Biodentine vs MTA pulpotomy", 5)

    assert len(seen_keys) == 2
    assert len(set(seen_keys)) == 2
    assert errors == []
    assert len(results) == 1
    assert results[0]["url"] == "https://pubmed.ncbi.nlm.nih.gov/41290279"
    assert "Biodentine vs MTA pulpotomy" in results[0]["text"]
    assert "10.1016/j.jebdp.2025.102191" in results[0]["text"]


def test_keenable_falls_back_to_tavily_then_ddgs():
    bt._KEENABLE_KEY_COOLDOWNS.clear()
    class FakeResp500:
        status_code = 500
        text = "boom keen_fake_key_alpha_11111"

        def json(self):
            return {}

    class FakeClient500:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, *a, **kw):
            return FakeResp500()

    fake_tavily_mod = types.ModuleType("tavily")

    class FakeTavilyClient:
        def __init__(self, api_key=None):
            self.api_key = api_key

        def search(self, query=None, search_depth=None, max_results=None, timeout=None):
            return {
                "results": [
                    {"content": "Tavily PubMed excerpt", "url": "https://pubmed.ncbi.nlm.nih.gov/12345678"}
                ]
            }

    fake_tavily_mod.TavilyClient = FakeTavilyClient

    with patch.dict("sys.modules", {"config": _fake_config(), "tavily": fake_tavily_mod}), patch.object(
        httpx, "Client", FakeClient500
    ):
        results, errors = bt._web_search_sync("ESE pulpotomy guideline", 5)

    assert len(results) == 1
    assert results[0]["url"] == "https://pubmed.ncbi.nlm.nih.gov/12345678"
    assert any("keenable: HTTP 500" in e for e in errors)
    assert all("keen_fake_key_alpha" not in e for e in errors)


def test_keenable_empty_results_falls_through_to_ddgs():
    bt._KEENABLE_KEY_COOLDOWNS.clear()
    class FakeRespEmpty:
        status_code = 200
        text = '{"results":[]}'

        def json(self):
            return {"results": []}

    class FakeClientEmpty:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, *a, **kw):
            return FakeRespEmpty()

    fake_ddgs_mod = types.ModuleType("ddgs")

    class FakeDDGS:
        def __init__(self, timeout=20):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def text(self, query, region=None, max_results=5, backend="auto"):
            yield {"body": "DDGS clinical snippet", "href": "https://pubmed.ncbi.nlm.nih.gov/99999999"}

    fake_ddgs_mod.DDGS = FakeDDGS

    cfg = _fake_config(TAVILY_API_KEY="")
    with patch.dict("sys.modules", {"config": cfg, "ddgs": fake_ddgs_mod}), patch.object(
        httpx, "Client", FakeClientEmpty
    ):
        results, errors = bt._web_search_sync("rare dental query", 3)

    assert errors == []
    assert len(results) == 1
    assert results[0]["url"] == "https://pubmed.ncbi.nlm.nih.gov/99999999"


def test_keenable_ru_query_merges_en_variant_and_reads_pages_with_www_and_noinfo_filter():
    bt._KEENABLE_KEY_COOLDOWNS.clear()
    search_queries = []
    fetch_calls = []

    class FakeResp:
        status_code = 200

        def __init__(self, payload):
            self._payload = payload
            self.text = str(payload)

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, headers=None, json=None, timeout=None):
            if url == "https://api.keenable.ai/v1/search":
                search_queries.append(json["query"])
                if len(search_queries) == 1:
                    # RU-запрос: только маркетинговая страница производителя.
                    return FakeResp({"results": [{
                        "title": "Variolink Esthetic",
                        "url": "https://ivoclar.com/en_nz/variolink-esthetic",
                        "snippet": "Impressive versatility. Inspiring aesthetics.",
                    }]})
                # EN-вариант: eIFU (канонический адрес у fetch отличается: www.) и ещё одна страница.
                return FakeResp({"results": [
                    {"title": "eIFU", "url": "https://ivoclar.com/en_us/eifu/download/67313", "snippet": "Instructions for Use."},
                    {"title": "Overview", "url": "https://pubmed.ncbi.nlm.nih.gov/111", "snippet": "Short abstract."},
                ]})
            assert url == "https://api.keenable.ai/v1/fetch"
            fetch_calls.append(list(json["urls"]))
            assert "NO_RELEVANT_INFO" in json["content"]["prompt"]
            return FakeResp({"results": [
                {"url": "https://www.ivoclar.com/en_us",
                 "content": "Lithium disilicate: etch with 5% hydrofluoric acid for 20 s; Monobond Plus reaction time 60 s; "
                            "Variolink Esthetic DC intraoral working time about 2 min, curing about 4 min."},
                {"url": "https://pubmed.ncbi.nlm.nih.gov/111", "content": "NO_RELEVANT_INFO"},
                {"url": "https://www.ivoclar.com/en_nz/variolink-esthetic",
                 "content": "The provided page content does not contain the specific cementation protocol steps. " * 3},
            ]})

    fake_cfg = _fake_config()
    with patch.dict("sys.modules", {"config": fake_cfg}), patch.object(httpx, "Client", FakeClient):
        results, errors = bt._web_search_sync("Variolink Esthetic протокол цементирования e.max", 5)

    assert errors == []
    assert len(search_queries) == 2
    assert not any(ord(ch) > 0x400 for ch in search_queries[1]), search_queries[1]
    assert len(fetch_calls) == 1 and len(fetch_calls[0]) == 3
    by_url = {r["url"]: r["text"] for r in results}
    # eIFU: адреса не совпали (www + редирект), но число страниц равно числу запросов -> берём по порядку.
    # Длинный текст страницы (>= 160 симв.) без чистого маркера NO_RELEVANT_INFO больше не отбрасывается.
    assert "hydrofluoric" not in by_url["https://ivoclar.com/en_nz/variolink-esthetic"]
    assert "does not contain" in by_url["https://ivoclar.com/en_nz/variolink-esthetic"]
    assert "hydrofluoric" in by_url["https://ivoclar.com/en_us/eifu/download/67313"]
    # PubMed без релевантного содержимого остаётся со своим исходным текстом.
    assert by_url["https://pubmed.ncbi.nlm.nih.gov/111"].endswith("Short abstract.")


def test_keenable_no_cross_host_misattribution_and_keeps_longer_snippet_and_clinical_negations():
    bt._KEENABLE_KEY_COOLDOWNS.clear()
    long_snippet = "Rich existing clinical abstract with exact dosing 4.4 mg/kg and 12-month survival 96%. " * 19

    class FakeResp:
        status_code = 200

        def __init__(self, payload):
            self._payload = payload
            self.text = str(payload)

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, headers=None, json=None, timeout=None):
            if url == "https://api.keenable.ai/v1/search":
                return FakeResp({"results": [
                    {"title": "Alpha", "url": "https://a.example/page", "snippet": "Alpha short."},
                    {"title": "Beta", "url": "https://b.example/page", "snippet": "Beta short."},
                    {"title": "Long", "url": "https://pubmed.ncbi.nlm.nih.gov/9001", "snippet": long_snippet},
                    {"title": "Local", "url": "http://127.0.0.1:8080/secret", "snippet": "SSRF"},
                    {"title": "Meta", "url": "http://169.254.169.254/latest/meta-data/", "snippet": "SSRF2"},
                ]})
            assert url == "https://api.keenable.ai/v1/fetch"
            assert all("127.0.0.1" not in u and "169.254.169.254" not in u for u in json["urls"])
            # Cross-host swapped redirect responses must NEVER misattribute Beta facts onto Alpha.
            return FakeResp({"results": [
                {"url": "https://other-b.example/redirect", "content": "BETA_WRONG_HOST_CONTENT " * 10},
                {"url": "https://other-a.example/redirect", "content": "ALPHA_WRONG_HOST_CONTENT " * 10},
                {"url": "https://pubmed.ncbi.nlm.nih.gov/9001",
                 "content": "This composite does not contain Bis-GMA and does not mention pediatric dosing. " * 2},
            ]})

    with patch.dict("sys.modules", {"config": _fake_config()}), patch.object(httpx, "Client", FakeClient):
        results, errors = bt._web_search_sync("composite resin properties", 5, timeout=20.0)

    assert errors == []
    by_url = {r["url"]: r["text"] for r in results}
    assert "http://127.0.0.1:8080/secret" not in by_url
    assert "http://169.254.169.254/latest/meta-data/" not in by_url
    assert "BETA_WRONG_HOST_CONTENT" not in by_url["https://a.example/page"]
    assert "ALPHA_WRONG_HOST_CONTENT" not in by_url["https://b.example/page"]
    assert len(by_url["https://pubmed.ncbi.nlm.nih.gov/9001"]) >= len(long_snippet)


def test_keenable_preserves_clinical_does_not_contain_and_402_cooldown():
    bt._KEENABLE_KEY_COOLDOWNS.clear()
    called_keys = []

    class FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload
            self.text = str(payload)

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, headers=None, json=None, timeout=None):
            if url == "https://api.keenable.ai/v1/search":
                key = headers["X-API-Key"]
                called_keys.append(key)
                if key == "keen_fake_key_alpha_11111":
                    return FakeResp(402, {"error": "quota"})
                return FakeResp(200, {"results": [
                    {"title": "IFU", "url": "https://ivoclar.com/ifu/resin", "snippet": "Short."}
                ]})
            return FakeResp(200, {"results": [{
                "url": "https://ivoclar.com/ifu/resin",
                "title": "IFU",
                "content": (
                    "This guideline specifies torque 35 Ncm and 20s HF etch, though it does not mention "
                    "pediatric dosing under 6 years. Follow-up at 12 months showed 94% survival across 120 crowns."
                ),
            }]})

    with patch.dict("sys.modules", {"config": _fake_config()}), \
         patch("random.shuffle", lambda xs: None), \
         patch.object(httpx, "Client", FakeClient):
        res1, err1 = bt._web_search_sync("resin IFU", 5, timeout=20.0)
        called_keys.clear()
        res2, err2 = bt._web_search_sync("resin IFU", 5, timeout=20.0)

    assert err1 == [] and err2 == []
    assert "35 Ncm" in res1[0]["text"]
    assert res1[0]["title"] == "IFU"
    # Cooled-down 402 key must be skipped on the next call.
    assert called_keys == ["keen_fake_key_beta_22222"]
    assert "35 Ncm" in res2[0]["text"]


def test_web_search_async_ttl_cache_and_fresh_bypass():
    import asyncio
    bt._WEB_SEARCH_CACHE.clear()
    calls = []

    async def fake_run(action, payload, timeout=None):
        calls.append((action, payload, timeout))
        return {"results": [{"text": "Cached PubMed excerpt", "url": "https://pubmed.ncbi.nlm.nih.gov/42", "title": "PM"}]}, None

    with patch.object(bt, "_run_json_tool", fake_run):
        r1, e1 = asyncio.run(bt.web_search_async("Biodentine pulpotomy", 5, timeout=18.0))
        r2, e2 = asyncio.run(bt.web_search_async("  biodentine   pulpotomy ", 5, timeout=18.0))
        r3, e3 = asyncio.run(bt.web_search_async("новий препарат 2026 дослідження", 5, timeout=18.0))

    assert e1 is None and e2 is None and e3 is None
    assert len(r1) == 1 and r1[0]["title"] == "PM"
    assert r2[0]["url"] == "https://pubmed.ncbi.nlm.nih.gov/42"
    # Repeat hits cache (only 1 call for first two), fresh 2026 query bypasses cache.
    assert len(calls) == 2
    assert calls[0][1]["timeout"] == 18.0


def test_web_lookup_prefix_fdi_uk_tiers_and_fast_cascade_and_pm_guards():
    import web_lookup as wl
    import gemini_client as gc
    import assistant

    # H3: prefixes must not chew words like "протокол" or "обезболивание".
    assert wl.detect_web_search_intent("погугли протокол BOPT")[1] == "протокол BOPT"
    assert wl.detect_web_search_intent("найди протокол BOPT")[1] == "протокол BOPT"
    assert wl.detect_web_search_intent("погугли обезболивание при пульпите")[1] == "обезболивание при пульпите"

    # H4: weights/torques/weeks must not become FDI tooth numbers.
    assert "tooth 15" not in wl.build_scientific_query("артикаин ребенку 15 кг")
    assert "tooth 35" not in wl.build_scientific_query("торк мультиюнита 35 нсм")
    assert "tooth 12" not in wl.build_scientific_query("имплант 16 через 12 недель")
    assert "tooth 16" in wl.build_scientific_query("имплант 16 через 12 недель")

    # H8: Ukrainian triggers, translations, and pediatric stopwords.
    ok_uk, q_uk, _ = wl.detect_web_search_intent("знайди статті про біодентин")
    assert ok_uk is True and "біодентин" in q_uk
    assert "Biodentine" in wl.build_scientific_query("дослідження біодентин")
    assert "cementation" in wl.build_scientific_query("протокол цементування вінірів")
    ped_uk = assistant.check_pediatric_anesthesia_safety("дитині 10 років німесулід")
    assert ped_uk is not None and ped_uk.get("contraindicated") is True

    # Tiers & query_variants order.
    assert wl.tier_of("ivoclar.com") == 2
    assert wl.tier_of("esendo.org") == 2
    assert "who.int.wikipedia.org" not in wl.SOURCE_TIERS[3][1]
    assert wl.tier_of("pwho.int") == wl.UNKNOWN_TIER
    vars_long = wl.query_variants("артикаин дозировка ребенку при пульпите зуба 36")
    assert len(vars_long) == 2 and "articaine" in vars_long[1]

    # Fast grounded cascade: DeepSeek/AgentRouter must NOT sit first for web lookup.
    web_cascade = gc.cascade_for_context({"kind": "pm_web_lookup", "thinking_level": "MEDIUM"}, prompt="x" * 2000)
    assert web_cascade[0][1] in ("agentrouter", "groq", "gemini")
    assert "pm_web_lookup" in bt._INTERACTIVE_SUBPROCESS_KINDS
    assert "pm_web_lookup" not in bt.EXHAUSTION_RETRY_KINDS
    assert "group_web_lookup" not in bt.EXHAUSTION_RETRY_KINDS

    # PM command timeout & dev-jargon & _is_keenable_primary guards.
    assert assistant.get_pm_command_timeout("/web biodentine") >= assistant.WEB_COMMAND_TIMEOUT_SECONDS
    assert assistant.get_pm_command_timeout("/quiz") >= 300.0
    assert assistant.get_pm_command_timeout("/ping") == 60.0
    for term in ("Keenable", "Tavily", "DDGS", "WAL", "UUID", "RAG"):
        assert assistant._DEV_JARGON_RE.search(term), f"missed dev jargon: {term}"
    with patch.object(assistant, "config", _fake_config(KEENABLE_API_KEYS="  ,  ")):
        assert assistant._is_keenable_primary() is False


def test_keenable_fetch_smart_merge_preserves_long_snippet_and_extracted_facts(tmp_path, monkeypatch):
    monkeypatch.setattr(bt, "_KEENABLE_COOLDOWNS_FILE", str(tmp_path / "cd.json"))
    bt._KEENABLE_KEY_COOLDOWNS.clear()
    bt._WEB_SEARCH_CACHE.clear()

    same_long_title = (
        "A comprehensive clinical protocol for adhesive cementation of lithium disilicate and zirconia restorations using dual-cure resin composite eIFU"
    )
    long_raw = "Table of contents and multilingual legal intro. " * 70  # ~3290 chars
    distilled = (
        "Cementation Protocol: apply HF etch 20s, Monobond Plus 60s, air dry, "
        "light-cure Variolink Esthetic 10s per surface at >= 1000 mW/cm2. " * 3
    )

    class _FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None, timeout=None):
            if url == "https://api.keenable.ai/v1/search":
                return _FakeResp(
                    200,
                    {
                        "results": [
                            {
                                "title": same_long_title,
                                "url": "https://ivoclar.com/en_us/eifu/download/67313",
                                "snippet": long_raw,
                            }
                        ]
                    },
                )
            assert url == "https://api.keenable.ai/v1/fetch"
            assert json["content"]["max_chars"] >= 6000
            return _FakeResp(
                200,
                {
                    "results": [
                        {
                            "url": "https://www.ivoclar.com/en_us",
                            "title": same_long_title,
                            "content": distilled,
                        }
                    ]
                },
            )

    with patch.object(bt, "config", _fake_config(KEENABLE_API_KEYS=["keen_merge_1"], SEARCH_PROVIDER="keenable"), create=True), \
         patch("config.KEENABLE_API_KEYS", ["keen_merge_1"], create=True), \
         patch("config.SEARCH_PROVIDER", "keenable", create=True), \
         patch("config.KEENABLE_SEARCH_MODE", "pro", create=True), \
         patch("httpx.Client", _FakeClient):
        txt, urls = bt.keenable_multi_search_sync(["Variolink Esthetic cementation protocol"], max_results=2, max_fetch=1, timeout=20.0)
        assert urls == ["https://ivoclar.com/en_us/eifu/download/67313"]
        assert "[Extracted key facts]" in txt
        assert "Monobond Plus 60s" in txt
        assert "Table of contents" in txt
        # Verify cache recorded fetched_ok > 0 (30-min TTL instead of 60s snippet-only TTL)
        cache_hits = [v for k, v in bt._WEB_SEARCH_CACHE.items() if k[0] == "keen_tool"]
        assert cache_hits and cache_hits[0][2] == 1

        bt._WEB_SEARCH_CACHE.clear()
        res_ws, errs_ws = bt._web_search_sync("Variolink Esthetic eIFU", max_results=2, timeout=20.0)
        assert not errs_ws and len(res_ws) == 1
        assert "[Extracted key facts]" in res_ws[0]["text"]
        assert "Monobond Plus 60s" in res_ws[0]["text"]
        assert len(res_ws[0]["text"]) > len(long_raw)


def test_keenable_multi_search_deduplicates_urls_across_queries(tmp_path, monkeypatch):
    monkeypatch.setattr(bt, "_KEENABLE_COOLDOWNS_FILE", str(tmp_path / "cd2.json"))
    bt._KEENABLE_KEY_COOLDOWNS.clear()
    bt._WEB_SEARCH_CACHE.clear()

    short_dup = "Short duplicate excerpt for eIFU 67313. " * 4
    long_best = "[Extracted key facts] Complete eIFU 67313 cementation protocol 5% HF 20 s, Monobond Plus 60 s. " * 6

    class _FakeResp:
        def __init__(self, payload):
            self.status_code = 200
            self._payload = payload
        def json(self):
            return self._payload

    class _FakeClient:
        def __init__(self, *a, **kw):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def post(self, url, headers=None, json=None, timeout=None):
            if url == "https://api.keenable.ai/v1/fetch":
                return _FakeResp({"results": []})
            q = json["query"]
            if "q1" in q:
                return _FakeResp({"results": [{"title": "eIFU", "url": "https://ivoclar.com/en_us/eifu/download/67313", "snippet": short_dup}]})
            return _FakeResp({"results": [
                {"title": "eIFU", "url": "https://ivoclar.com/en_us/eifu/download/67313", "snippet": long_best},
                {"title": "PubMed", "url": "https://pubmed.ncbi.nlm.nih.gov/38198813", "snippet": "Distinct PubMed study excerpt with bond strength data."},
            ]})

    with patch.dict("sys.modules", {"config": _fake_config(KEENABLE_API_KEYS=["keen_dedup_1"])}), \
         patch("httpx.Client", _FakeClient):
        txt, urls = bt.keenable_multi_search_sync(["q1 Variolink", "q2 Variolink"], max_results=3, max_fetch=0, timeout=15.0)

    assert txt.count("• URL: https://ivoclar.com/en_us/eifu/download/67313") == 1
    assert "Complete eIFU 67313" in txt
    assert "Short duplicate excerpt" not in txt
    assert "https://pubmed.ncbi.nlm.nih.gov/38198813" in urls
    assert txt.count("• URL: https://pubmed.ncbi.nlm.nih.gov/38198813") == 1


def test_keenable_multi_search_defaults_fetch3_5900_and_fallback_4_4000(tmp_path, monkeypatch):
    monkeypatch.setattr(bt, "_KEENABLE_COOLDOWNS_FILE", str(tmp_path / "cd3.json"))
    bt._KEENABLE_KEY_COOLDOWNS.clear()
    bt._WEB_SEARCH_CACHE.clear()

    fetched_urls = []
    long_body = ("Clinical step detail 4.4 mg/kg, 20 s etch, 95% survival. " * 115)[:5800].rstrip() + "."

    class _FakeResp:
        def __init__(self, payload):
            self.status_code = 200
            self._payload = payload

        def json(self):
            return self._payload

    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, headers=None, json=None, timeout=None):
            if url == "https://api.keenable.ai/v1/search":
                return _FakeResp({"results": [
                    {"title": f"Study {i}", "url": f"https://pubmed.ncbi.nlm.nih.gov/{1000 + i}", "snippet": "Short."}
                    for i in range(4)
                ]})
            fetched_urls.append(list(json["urls"]))
            return _FakeResp({"results": [
                {"url": u, "title": "Study", "content": long_body}
                for u in json["urls"]
            ]})

    with patch.dict("sys.modules", {"config": _fake_config(KEENABLE_API_KEYS=["keen_lim_1"])}), \
         patch("httpx.Client", _FakeClient):
        txt, urls = bt.keenable_multi_search_sync(["articaine pediatric dose"], timeout=20.0)
        assert len(fetched_urls) == 3 and all(len(u) == 1 for u in fetched_urls)
        assert len(urls) == 3
        assert len(long_body) > 5000 and long_body in txt

        # Explicit max_fetch=0 must skip /v1/fetch entirely.
        fetched_urls.clear()
        bt._WEB_SEARCH_CACHE.clear()
        bt.keenable_multi_search_sync(["articaine pediatric dose zero"], max_fetch=0, timeout=20.0)
        assert fetched_urls == []

    # Fallback _web_search_sync keeps up to 4 entries and 4000 chars each.
    long_fb = "B" * 4500
    fb_rows = [{"url": f"https://pubmed.ncbi.nlm.nih.gov/{2000 + i}", "title": f"FB {i}", "text": long_fb} for i in range(5)]

    class _FailClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, *a, **kw):
            raise RuntimeError("keenable down")

    with patch.dict("sys.modules", {"config": _fake_config(KEENABLE_API_KEYS=["keen_fb_1"])}), \
         patch("httpx.Client", _FailClient), \
         patch.object(bt, "_web_search_sync", return_value=(fb_rows, [])):
        txt_fb, urls_fb = bt.keenable_multi_search_sync(["fallback test"], timeout=20.0)

    assert len(urls_fb) == 4
    assert txt_fb.count("B" * 4000) == 4
    assert "B" * 4001 not in txt_fb
