import types
from unittest.mock import patch

import httpx

import blocking_tools as bt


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
                assert json["content"]["max_chars"] == 2000
                assert "clinical findings" in json["content"].get("prompt", "")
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
    assert "hydrofluoric" not in by_url["https://ivoclar.com/en_nz/variolink-esthetic"]
    assert "does not contain" not in by_url["https://ivoclar.com/en_nz/variolink-esthetic"]
    assert "hydrofluoric" in by_url["https://ivoclar.com/en_us/eifu/download/67313"]
    # PubMed без релевантного содержимого остаётся со своим исходным текстом.
    assert by_url["https://pubmed.ncbi.nlm.nih.gov/111"].endswith("Short abstract.")
