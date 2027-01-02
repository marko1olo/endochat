import os
import sys
import tempfile

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
import runtime_guard

_TMPDIR = tempfile.mkdtemp(prefix="stomchat_agentrouter_test_")
runtime_guard.SUMMARY_STATUS_PATH = os.path.join(_TMPDIR, "bot_summary_status.json")

import gemini_client as gc

gc.BANNED_MODELS_FILE = os.path.join(_TMPDIR, "banned_models.json")
gc.BANNED_MODEL_REASONS_FILE = os.path.join(_TMPDIR, "banned_model_reasons.json")
gc.KEY_COOLDOWN_FILE = os.path.join(_TMPDIR, "key_cooldowns.json")
gc.GROUNDING_COOLDOWN_FILE = os.path.join(_TMPDIR, "grounding_cooldowns.json")
gc.MODEL_FAILURES_FILE = os.path.join(_TMPDIR, "model_failures.json")

PASS, FAIL = [], []

def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  [{'OK  ' if cond else 'FAIL'}] {name}" + (f" -- {detail}" if detail and not cond else ""))

print("\n[1] AgentRouter: Конфигурация провайдера и заголовки")
check("agentrouter зарегистрирован в PROVIDER_BASE_URLS", "agentrouter" in gc.PROVIDER_BASE_URLS)
check("PROVIDER_KEY_ATTRS связывает agentrouter с AGENTROUTER_KEYS", gc.PROVIDER_KEY_ATTRS.get("agentrouter") == "AGENTROUTER_KEYS")

config.AGENTROUTER_KEYS = ["sk-test-agentrouter-key-12345"]
pool = gc.provider_pool("agentrouter")
check("provider_pool возвращает настроенные ключи", pool == ["sk-test-agentrouter-key-12345"])

# Проверка scrubbing ключа
scrubbed_keys = gc._all_known_keys()
check("AGENTROUTER_KEYS включен в _all_known_keys для очистки логов", "sk-test-agentrouter-key-12345" in scrubbed_keys)

print("\n[2] AgentRouter: Маршрутизация каскада при наличии ключа")
ar_model = getattr(config, "AGENTROUTER_MODEL", "deepseek-v4.1-flash") or "deepseek-v4.1-flash"
cascade_chat = gc.cascade_for_context({"kind": "pm_chat", "thinking_level": "MEDIUM"})
check(f"В CHAT_KINDS (pm_chat) {ar_model} идет первым", cascade_chat[0] == (ar_model, "agentrouter"))

cascade_assistant = gc.cascade_for_context({"kind": "assistant", "thinking_level": "HIGH"})
check(f"В assistant {ar_model} идет первым", cascade_assistant[0] == (ar_model, "agentrouter"))

cascade_summary = gc.cascade_for_context({"kind": "daily"})
check("В daily сводке Gemini идет первым для длинного контекста", cascade_summary[0][1] == "gemini")
check(f"В daily сводке {ar_model} присутствует как резерв", (ar_model, "agentrouter") in cascade_summary)

cascade_review = gc.cascade_for_context({"kind": "poll_clinical_review"})
check(f"В poll_clinical_review {ar_model} идет первым", cascade_review[0] == (ar_model, "agentrouter"))

cascade_media = gc.cascade_for_context({"kind": "assistant_media", "has_media": True})
check(f"При наличии медиа (assistant_media) {ar_model} идет первым", cascade_media[0] == (ar_model, "agentrouter"))
check("При наличии медиа Gemini доступен как надежный резерв", ("gemini-3.8-flash", "gemini") in cascade_media)

cascade_prompt_media = gc.cascade_for_context({"kind": "pm_chat"}, prompt="[МУЛЬТИМОДАЛЬНОЕ ЗРЕНИЕ: фото зуба 4.6]")
check(f"Авто-детект медиа ставит {ar_model} первым", cascade_prompt_media[0] == (ar_model, "agentrouter"))
check("Авто-детект медиа сохраняет Gemini как надежный резерв", ("gemini-3.8-flash", "gemini") in cascade_prompt_media)

cascade_triage = gc.cascade_for_context({"kind": "llama_triage"})
check(f"В triage {ar_model} КАТЕГОРИЧЕСКИ отсутствует (только быстрые модели)", (ar_model, "agentrouter") not in cascade_triage)

cascade_validator = gc.cascade_for_context({"kind": "response_validator", "primary_provider": "agentrouter"})
check(f"В response_validator при primary=agentrouter {ar_model} КАТЕГОРИЧЕСКИ отсутствует", (ar_model, "agentrouter") not in cascade_validator)
check("В response_validator сильная 1M-модель впереди (без sol и того же провайдера)", cascade_validator[0] == ("gemini-3-flash-preview", "gemini") and all("sol" not in m for m, _ in cascade_validator))
cascade_validator_gemini = gc.cascade_for_context({"kind": "response_validator", "primary_provider": "gemini"})
check(f"В response_validator при primary=gemini {ar_model} стоит после Gemini/Gemma 4 и перед крайним Groq", cascade_validator_gemini[-2:] == [(ar_model, "agentrouter"), ("openai/gpt-oss-120b", "groq")], f"got {cascade_validator_gemini}")

# При отсутствии ключей каскад откатывается на Gemini
config.AGENTROUTER_KEYS = []
cascade_no_key = gc.cascade_for_context({"kind": "pm_chat"})
check("При пустых AGENTROUTER_KEYS agentrouter не вставляется в начало", cascade_no_key[0][1] != "agentrouter")

print("\n[3] AgentRouter: Ошибка 402 Budget pool не банит ключ")
config.AGENTROUTER_KEYS = ["sk-test-agentrouter-key-12345"]
for f in (gc.BANNED_MODELS_FILE, gc.KEY_COOLDOWN_FILE):
    if os.path.exists(f): os.remove(f)

err_402 = "Error code: 402 - {'error': {'message': 'Budget pool quota has been exhausted. Please ask an administrator to increase the limit'}}"
res_failure = gc.note_key_failure("agentrouter", config.AGENTROUTER_KEYS[0], err_402, model_name="gpt-6-astra")

check("402 классифицируется как model_overloaded", res_failure == "model_overloaded")
check("Модель gpt-6-astra забанена", "gpt-6-astra" in gc.get_banned_models())

# Ключ НЕ должен быть на кулдауне
fresh, cooling, _ = gc.available_keys("agentrouter", config.AGENTROUTER_KEYS)
check("Ключ остался активным (не попал под key_rate_limited)", len(fresh) == 1 and not cooling)

print("\n[4] AgentRouter (deepseek-v4.1-flash): /chat/completions, reasoning_effort и max_tokens")
CAPTURED_CHAT_CALLS = []
_orig_get_openai_client = gc.get_openai_client


def _fake_ar_openai_client(api_key, base_url, timeout=650.0, **kwargs):
    def _create(**create_kwargs):
        CAPTURED_CHAT_CALLS.append({"api_key": api_key, "base_url": base_url, "timeout": timeout, "init_kwargs": kwargs, "payload": create_kwargs})
        return type("Resp", (), {
            "choices": [type("Choice", (), {
                "message": type("Msg", (), {"content": "Отличный ответ"})(),
                "finish_reason": "stop",
            })()]
        })()
    return type("Client", (), {"chat": type("Chat", (), {"completions": type("Comp", (), {"create": staticmethod(_create)})()})()})()


# Сброс банов и кулдаунов перед тестом генерации
for f in (gc.BANNED_MODELS_FILE, gc.KEY_COOLDOWN_FILE):
    if os.path.exists(f):
        os.remove(f)

gc.get_openai_client = _fake_ar_openai_client
try:
    res = gc.generate_text("Клинический вопрос", status_context={"kind": "assistant"})
finally:
    gc.get_openai_client = _orig_get_openai_client

check("Генерация завершилась успешно", res is not None and res.text == "Отличный ответ")
check(f"Запрос был отправлен к {ar_model}", len(CAPTURED_CHAT_CALLS) > 0 and CAPTURED_CHAT_CALLS[0]["payload"].get("model") == ar_model)
check("Заголовок User-Agent opencode/1.18.25 передан в клиент", len(CAPTURED_CHAT_CALLS) > 0 and CAPTURED_CHAT_CALLS[0]["init_kwargs"].get("default_headers", {}).get("User-Agent") == "opencode/1.18.25")
check("Таймаут запроса соответствует архитектурному запасу (>= 180с)", len(CAPTURED_CHAT_CALLS) > 0 and (CAPTURED_CHAT_CALLS[0].get("timeout") or 0) >= 180.0)
check("AgentRouter DeepSeek передает reasoning_effort=high и явный max_tokens>=100000", len(CAPTURED_CHAT_CALLS) > 0 and CAPTURED_CHAT_CALLS[0]["payload"].get("reasoning_effort") == "high" and (CAPTURED_CHAT_CALLS[0]["payload"].get("max_tokens") or 0) >= 100000)

CAPTURED_CHAT_CALLS.clear()
gc.get_openai_client = _fake_ar_openai_client
try:
    gc.generate_text("Быстрый разбор у кресла", status_context={"kind": "pm_chat", "thinking_level": "MEDIUM", "max_tokens": 4096}, timeout=25.0)
finally:
    gc.get_openai_client = _orig_get_openai_client
check("AgentRouter DeepSeek уважает MEDIUM и держит max_tokens>=100000", len(CAPTURED_CHAT_CALLS) > 0 and CAPTURED_CHAT_CALLS[0]["payload"].get("reasoning_effort") == "medium" and (CAPTURED_CHAT_CALLS[0]["payload"].get("max_tokens") or 0) >= 100000)

CAPTURED_CHAT_CALLS.clear()


def _fake_ar_max_tokens_retry_client(api_key, base_url, timeout=650.0, **kwargs):
    def _create(**create_kwargs):
        CAPTURED_CHAT_CALLS.append(dict(create_kwargs))
        if "max_tokens" in create_kwargs:
            raise RuntimeError("Error code: 400 - max_tokens 100000 exceeds maximum context length")
        return type("Resp", (), {
            "choices": [type("Choice", (), {
                "message": type("Msg", (), {"content": "Ответ после снятия max_tokens"})(),
                "finish_reason": "stop",
            })()]
        })()
    return type("Client", (), {"chat": type("Chat", (), {"completions": type("Comp", (), {"create": staticmethod(_create)})()})()})()


gc.get_openai_client = _fake_ar_max_tokens_retry_client
try:
    res_retry_mt = gc.generate_text("Проверка context-length retry", status_context={"kind": "assistant"})
finally:
    gc.get_openai_client = _orig_get_openai_client
check(
    "При ошибке context length с max_tokens AgentRouter повторяет без max_tokens",
    res_retry_mt is not None
    and res_retry_mt.text == "Ответ после снятия max_tokens"
    and len(CAPTURED_CHAT_CALLS) == 2
    and CAPTURED_CHAT_CALLS[0].get("max_tokens") == 100000
    and "max_tokens" not in CAPTURED_CHAT_CALLS[1],
)

print("\n[5] AgentRouter (deepseek-v4.1-flash): Мультимодальность с image_urls (/chat/completions)")
CAPTURED_CHAT_CALLS.clear()
gc.get_openai_client = _fake_ar_openai_client
try:
    res_media = gc.generate_text(
        "Опиши снимок",
        status_context={"kind": "assistant_media", "image_urls": ["https://example.com/xray.jpg"]}
    )
finally:
    gc.get_openai_client = _orig_get_openai_client

check("Мультимодальный запрос завершился успешно", res_media is not None and res_media.text == "Отличный ответ")
media_payload = CAPTURED_CHAT_CALLS[0]["payload"] if CAPTURED_CHAT_CALLS else {}
check(f"Мультимодальный запрос ушел к {ar_model}", media_payload.get("model") == ar_model)
ar_msgs = media_payload.get("messages", [])
check("Первое сообщение — system steering, второе — user с image_url", len(ar_msgs) >= 2 and ar_msgs[0].get("role") == "system" and ar_msgs[1].get("role") == "user")
ar_content = ar_msgs[1].get("content", []) if len(ar_msgs) >= 2 and isinstance(ar_msgs[1].get("content"), list) else []
check("Контент содержит text", any(c.get("type") == "text" for c in ar_content))
check("Контент содержит image_url с переданным URL", any(c.get("type") == "image_url" and c.get("image_url", {}).get("url") == "https://example.com/xray.jpg" for c in ar_content))

print("\n[6] AgentRouter /responses SSE: защита от утечки reasoning_summary_text.delta")
CAPTURED_REQUESTS = []
_orig_ar_model = getattr(config, "AGENTROUTER_MODEL", "deepseek-v4.1-flash")
config.AGENTROUTER_MODEL = "gpt-6.2-sol"


class MockStreamHttpResponse:
    status_code = 200
    text = ""
    def iter_lines(self):
        yield 'data: {"type": "response.reasoning_summary_text.delta", "delta": "INTERNAL ENGLISH THOUGHT "}'.encode("utf-8")
        yield 'data: {"type": "response.output_text.delta", "delta": "Стриминговый "}'.encode("utf-8")
        yield 'data: {"type": "response.output_text.delta", "delta": "клинический ответ"}'.encode("utf-8")
        yield b'data: [DONE]'


def mock_stream_post(url, headers=None, json=None, timeout=None, **kwargs):
    CAPTURED_REQUESTS.append({"url": url, "headers": headers, "json": json, "timeout": timeout, "kwargs": kwargs})
    return MockStreamHttpResponse()


import requests
_orig_post = requests.post
CAPTURED_REQUESTS.clear()
requests.post = mock_stream_post
try:
    res_stream = gc.generate_text("Разбор случая", status_context={"kind": "pm_chat"})
finally:
    requests.post = _orig_post
    config.AGENTROUTER_MODEL = _orig_ar_model

check("Стриминговый запрос завершился без утечки reasoning_summary_text", res_stream is not None and res_stream.text == "Стриминговый клинический ответ")
stream_payload = CAPTURED_REQUESTS[0].get("json", {}) if CAPTURED_REQUESTS else {}
check("AgentRouter payload передает stream=True", stream_payload.get("stream") is True)
check("requests.post вызывается с stream=True", CAPTURED_REQUESTS[0].get("kwargs", {}).get("stream") is True)

print("\n[7] AgentRouter: точечная замена ложного триггера 'ключевое' без искажения медтерминов")
san_sample = "Ключевое: при NaOCl 5.25% ключевое — не усадка. КЛЮЧЕВОЕ. ключевой/ключевая/неключевое"
san_out = gc._sanitize_agentrouter_text(san_sample)
check(
    "Сохраняется регистр и заменяется только точное слово 'ключевое'",
    san_out == "Главное: при NaOCl 5.25% главное — не усадка. ГЛАВНОЕ. ключевой/ключевая/неключевое",
    san_out,
)
CAPTURED_CHAT_CALLS.clear()
gc.get_openai_client = _fake_ar_openai_client
try:
    res_san = gc.generate_text("Ключевое — NaOCl 3% и ключевое условие", status_context={"kind": "pm_chat"})
finally:
    gc.get_openai_client = _orig_get_openai_client
sent_ar_msgs = CAPTURED_CHAT_CALLS[0]["payload"]["messages"] if CAPTURED_CHAT_CALLS else []
sent_user_text = next((m.get("content", "") for m in sent_ar_msgs if m.get("role") == "user"), "")
check(
    "Outbound AgentRouter payload не содержит 'ключевое', но сохраняет NaOCl 3%",
    res_san is not None and "ключевое" not in sent_user_text.lower() and "Главное — NaOCl 3%" in sent_user_text,
    repr(sent_user_text),
)
check(
    "Outbound AgentRouter user message содержит прозрачный clinical dentistry context prefix",
    sent_user_text.startswith("Clinical dentistry reference request from a licensed dentist"),
    repr(sent_user_text[:120]),
)

print("\n[8] AgentRouter: Turn 2 content-blocked очищает мультиязычный EU-IFU мусор и повторяет DeepSeek")
multilang_eu_noise = (
    "Variolink® Esthetic Try-In Paste_eIFU_WW\n"
    "[de] Gebrauchsinformation Wasserlösliche Try-In Paste\n"
    "[fr] Mode d'emploi Pâte d'essayage à la glycérine hydrosoluble\n"
    "[es] Instrucciones de uso Pastas de prueba con base de glicerina\n"
    "[sv] Bruksanvisning Vattenlöslig glycerinbaserad Try-In-pasta för\n"
    "[da] Brugsanvisning Vandopløselig glycerinpasta og gennemsigtighed\n"
    "[pl] Pasty try-in wykazują ten sam kolor i translucencję gdy są nakładane\n"
    "[sl] Paste za pomerjanje imajo enak odtenek in translucenco kot strjeni\n"
) * 3
fake_t2_payload = (
    "=== QUERY: Variolink Esthetic DC eIFU ===\n"
    "• URL: https://ivoclar.com/en_us/eifu/download/67313\n"
    "Variolink Esthetic DC radiopacity 300% Al. Etch IPS e.max with 5% HF for 20 s, Monobond Plus 60 s.\n"
    "• URL: https://ivoclar.com/en_us/eifu/download/66135\n"
    + (multilang_eu_noise * 12)
    + "\n• URL: https://pubmed.ncbi.nlm.nih.gov/38198813\n"
    + ("Abstract confirms HF 20 s and silane primer yield optimal bond strength for IPS e.max CAD. " * 150)
    + "\n• URL: https://pmc.ncbi.nlm.nih.gov/articles/PMC9999999\n"
    "Tail PMC clinical follow-up confirms 94.5% survival at 7 years.\n"
)
cleaned_tp = gc._strip_multilingual_pdf_noise(fake_t2_payload)
check("Очистка вырезает мультиязычный 66135", "66135" not in cleaned_tp and "67313" in cleaned_tp and "38198813" in cleaned_tp and "PMC9999999" in cleaned_tp, repr(cleaned_tp[:200]))

t2_calls = []
class _FakeT2RetryClient:
    def __init__(self):
        self.chat = self
        self.completions = self
    def create(self, **kwargs):
        t2_calls.append(dict(kwargs))
        if "tools" in kwargs:
            tc = type("TC", (), {"function": type("Fn", (), {"name": "web_search", "arguments": '{"queries": ["Variolink Esthetic DC eIFU"]}'})()})()
            return type("Resp", (), {"choices": [type("C", (), {"message": type("M", (), {"content": "", "tool_calls": [tc]})(), "finish_reason": "tool_calls"})()]})()
        user_txt = next((m.get("content", "") for m in kwargs["messages"] if m.get("role") == "user"), "")
        if "66135" in user_txt:
            raise RuntimeError("Error code: 400 - {'error': {'code': 'content-blocked', 'message': 'content-blocked'}}")
        return type("Resp", (), {"choices": [type("C", (), {"message": type("M", (), {"content": "HF 5% 20s, Monobond Plus 60s, radiopacity 300% Al."})(), "finish_reason": "stop"})()]})()

import blocking_tools as _bt_t2
_orig_keen_t2 = _bt_t2.keenable_multi_search_sync
_orig_has_k = gc._has_keenable_keys
_orig_get_pc = gc.get_provider_client
_bt_t2.keenable_multi_search_sync = lambda *a, **kw: (fake_t2_payload, ["https://ivoclar.com/en_us/eifu/download/67313"])
gc._has_keenable_keys = lambda: True
gc.get_provider_client = lambda p, k, timeout=None: _FakeT2RetryClient()
try:
    res_t2 = gc.generate_text(
        "Variolink Esthetic DC protocol for IPS e.max?",
        status_context={"kind": "pm_chat", "thinking_level": "HIGH", "enable_web_tools": True},
        timeout=120.0,
    )
finally:
    _bt_t2.keenable_multi_search_sync = _orig_keen_t2
    gc._has_keenable_keys = _orig_has_k
    gc.get_provider_client = _orig_get_pc

check(
    "После Turn 2 content-blocked DeepSeek повторяется без 66135 и отвечает успешно",
    res_t2 is not None and "300% Al" in res_t2.text and len(t2_calls) == 3,
    f"res={res_t2} calls={len(t2_calls)}",
)
check(
    "После очистки EU-мусора tool_grounding_ref обновляется без 66135 и сохраняет хвост PMC",
    res_t2 is not None
    and "66135" not in (res_t2.grounding_text or "")
    and "67313" in (res_t2.grounding_text or "")
    and "PMC9999999" in (res_t2.grounding_text or "")
    and "66135" not in gc.get_last_grounding_text(),
    repr((res_t2.grounding_text or "")[-200:] if res_t2 else None),
)

print("\n[9] P0/P1: diacritic math guard, safe hosts, prompt adaptation, payload caps, cascade & budgets")
# 9.1 _strip_multilingual_pdf_noise: math ×/÷ kept, sciencedirect kept, ivodent.hu >1.3% stripped
math_and_hosts_payload = (
    "=== QUERY: implant dimensions ===\n"
    "• URL: https://straumann.com/en/bone-level.pdf\n"
    + ("3.5×8 mm 4.1×10 mm 4.8÷2 mm. " * 20)
    + "\n• URL: https://www.sciencedirect.com/science/article/pii/S0022391324001234\n"
    + ("éàüößčšžłøã " * 40)
    + "Clinical ceramic survival 97%.\n"
    "• URL: https://ivodent.hu/ifu/multilingual_eu_paste.pdf\n"
    + (multilang_eu_noise * 8)
)
cleaned_mh = gc._strip_multilingual_pdf_noise(math_and_hosts_payload)
check(
    "_strip_multilingual_pdf_noise сохраняет таблицы 3.5×8 mm и sciencedirect.com, но режет ivodent.hu",
    "3.5×8 mm" in cleaned_mh
    and "sciencedirect.com" in cleaned_mh
    and "ivodent.hu" not in cleaned_mh,
    repr(cleaned_mh[:260]),
)
only_math_payload = (
    "=== QUERY: dimensions ===\n"
    "• URL: https://vendor.example/table.pdf\n"
    "Sizes: 3.5×8 4.0×10 4.5×12 5.0×14 6.0÷2\n"
)
check(
    "Блок с одними математическими символами × и ÷ не считается диаритиками (ratio == 0)",
    gc._latin_diacritic_ratio("3.5×8 4.0×10 4.5÷2") == 0.0
    and gc._strip_multilingual_pdf_noise(only_math_payload) == "",
)

# 9.2 _adapt_prompt_for_text_model: single-newline clinical line & backslash safety
adapted_single_nl = gc._adapt_prompt_for_text_model(
    "[МУЛЬТИМОДАЛЬНОЕ ЗРЕНИЕ: фото зуба 4.6]\nКлиническая строка после одиночного переноса.\n\nВторой абзац.",
    status_context={"media_description": "R-снимок C:\\temp\\xray_1 \\1 периапикальный очаг"},
)
check(
    "_adapt_prompt_for_text_model сохраняет строку после одиночного \\n",
    "Клиническая строка после одиночного переноса." in adapted_single_nl
    and "[МУЛЬТИМОДАЛЬНОЕ ЗРЕНИЕ:" not in adapted_single_nl,
    repr(adapted_single_nl),
)
adapted_backslash = gc._adapt_prompt_for_text_model(
    "[Оригинальное изображение прикреплено к запросу №1]\nВопрос: тактика?",
    status_context={"media_description": r"Путь C:\foo\bar и группа \1 без ошибки"},
)
check(
    "_adapt_prompt_for_text_model безопасен к \\1 и C:\\foo в media_description",
    r"C:\foo\bar" in adapted_backslash and r"\1" in adapted_backslash,
    repr(adapted_backslash),
)

# 9.3 42k Turn 2 / 36k tool_grounding_ref / context_length_exceeded half-trim capped at 12k
big_search_payload = (
    "=== QUERY: long protocol ===\n"
    "• URL: https://pubmed.ncbi.nlm.nih.gov/12345678\n"
    + ("A" * 20000)
    + " MARKER_PAST_18K "
    + ("B" * 14000)
    + " MARKER_34K "
    + ("C" * 5000)
    + " MARKER_39K "
    + ("D" * 6000)
    + " MARKER_45K "
)
big_t2_calls = []
class _FakeBigT2Client:
    def __init__(self, fail_ctx=False):
        self.fail_ctx = fail_ctx
        self.chat = self
        self.completions = self
    def create(self, **kwargs):
        big_t2_calls.append(dict(kwargs))
        if "tools" in kwargs:
            tc = type("TC", (), {"function": type("Fn", (), {"name": "web_search", "arguments": '{"queries": ["long protocol"]}'})()})()
            return type("Resp", (), {"choices": [type("C", (), {"message": type("M", (), {"content": "", "tool_calls": [tc]})(), "finish_reason": "tool_calls"})()]})()
        if self.fail_ctx and len(big_t2_calls) == 2:
            raise RuntimeError("Error code: 400 - context_length_exceeded")
        return type("Resp", (), {"choices": [type("C", (), {"message": type("M", (), {"content": "OK_BIG_T2"})(), "finish_reason": "stop"})()]})()

_bt_t2.keenable_multi_search_sync = lambda *a, **kw: (big_search_payload, ["https://pubmed.ncbi.nlm.nih.gov/12345678"])
gc._has_keenable_keys = lambda: True
gc.get_provider_client = lambda p, k, timeout=None: _FakeBigT2Client(fail_ctx=False)
try:
    res_big = gc.generate_text(
        "Long protocol?",
        status_context={"kind": "pm_chat", "thinking_level": "HIGH", "enable_web_tools": True},
        timeout=120.0,
    )
finally:
    _bt_t2.keenable_multi_search_sync = _orig_keen_t2
    gc._has_keenable_keys = _orig_has_k
    gc.get_provider_client = _orig_get_pc

big_t2_user = next((m.get("content", "") for m in big_t2_calls[1]["messages"] if m.get("role") == "user"), "") if len(big_t2_calls) >= 2 else ""
check(
    "Turn 2 сохраняет payload до 42k (MARKER_PAST_18K и MARKER_39K есть, MARKER_45K отрезан)",
    res_big is not None
    and "MARKER_PAST_18K" in big_t2_user
    and "MARKER_39K" in big_t2_user
    and "MARKER_45K" not in big_t2_user,
    f"len_user={len(big_t2_user)}",
)
check(
    "tool_grounding_ref сохраняет до 36k (MARKER_34K есть, MARKER_39K отрезан)",
    res_big is not None
    and "MARKER_34K" in (res_big.grounding_text or "")
    and "MARKER_39K" not in (res_big.grounding_text or ""),
    f"len_ref={len(res_big.grounding_text or '') if res_big else -1}",
)

big_t2_calls.clear()
_bt_t2.keenable_multi_search_sync = lambda *a, **kw: (big_search_payload, ["https://pubmed.ncbi.nlm.nih.gov/12345678"])
gc._has_keenable_keys = lambda: True
gc.get_provider_client = lambda p, k, timeout=None: _FakeBigT2Client(fail_ctx=True)
try:
    res_ctx_trim = gc.generate_text(
        "Long protocol?",
        status_context={"kind": "pm_chat", "thinking_level": "HIGH", "enable_web_tools": True},
        timeout=120.0,
    )
finally:
    _bt_t2.keenable_multi_search_sync = _orig_keen_t2
    gc._has_keenable_keys = _orig_has_k
    gc.get_provider_client = _orig_get_pc

trim_user = next((m.get("content", "") for m in big_t2_calls[2]["messages"] if m.get("role") == "user"), "") if len(big_t2_calls) >= 3 else ""
trim_inner = trim_user.split("<web_search_results>\n", 1)[1].split("\n</web_search_results>", 1)[0] if "<web_search_results>\n" in trim_user else ""
check(
    "context_length_exceeded режет 42k payload до 12000 (а не до 3000)",
    res_ctx_trim is not None and len(trim_inner) == 12000,
    f"len_trim={len(trim_inner)}",
)

# 9.4 protocol_extraction moved out of TRIAGE_KINDS into CHAT_KINDS; pm_web_lookup puts AR first
check(
    "protocol_extraction в CHAT_KINDS и отсутствует в TRIAGE_KINDS",
    "protocol_extraction" in gc.CHAT_KINDS and "protocol_extraction" not in gc.TRIAGE_KINDS,
)
config.AGENTROUTER_KEYS = ["sk-test-agentrouter-key-12345"]
pm_web_c = gc.cascade_for_context({"kind": "pm_web_lookup", "thinking_level": "MEDIUM"})
check(
    "pm_web_lookup ставит AgentRouter первым, затем все Gemini + Gemma 4 и Groq 120B последним",
    pm_web_c[0] == (ar_model, "agentrouter")
    and pm_web_c[1:] == [
        ("gemini-helium", "gemini"),
        ("gemini-3-flash-preview", "gemini"),
        ("gemini-3.8-flash", "gemini"),
        ("gemini-4-hydrogen", "gemini"),
        ("gemini-3.6-flash", "gemini"),
        ("gemini-3.5-flash-lite", "gemini"),
        ("gemini-3.1-flash-lite", "gemini"),
        ("gemma-4-31b-it", "gemini"),
        ("gemma-4-26b-a4b-it", "gemini"),
        ("openai/gpt-oss-120b", "groq"),
    ],
    repr(pm_web_c),
)

# 9.5 daemon_memory max_tokens == 4096 on Groq (Gemini uses 8192) & generate_pm_supplement order/timeout/groq max_tokens
CAPTURED_CHAT_CALLS.clear()
gc.get_openai_client = _fake_ar_openai_client
_orig_cf_dm = gc.cascade_for_context
gc.cascade_for_context = lambda ctx, prompt=None: [("openai/gpt-oss-120b", "groq")]
try:
    gc.generate_text("Обнови досье", status_context={"kind": "daemon_memory", "max_tokens": 2048})
finally:
    gc.cascade_for_context = _orig_cf_dm
    gc.get_openai_client = _orig_get_openai_client
check(
    "daemon_memory на Groq (gpt-oss-120b) не зажат искусственным потолком 4096",
    len(CAPTURED_CHAT_CALLS) > 0 and CAPTURED_CHAT_CALLS[0]["payload"].get("max_tokens") == 2048,
    repr(CAPTURED_CHAT_CALLS[0]["payload"].get("max_tokens") if CAPTURED_CHAT_CALLS else None),
)

supp_seen = []
class _FakeSuppClient:
    def __init__(self, timeout):
        self._to = timeout
        self.chat = self
        self.completions = self
    def create(self, **kwargs):
        supp_seen.append((kwargs.get("model"), self._to, kwargs.get("max_tokens")))
        if kwargs.get("model") == ar_model:
            raise RuntimeError("504 timeout")
        return type("Resp", (), {"choices": [type("C", (), {"message": type("M", (), {"content": "NONE"})(), "finish_reason": "stop"})()]})()
    def close(self):
        pass

_orig_pp = gc.provider_pool
_orig_ak = gc.available_keys
_orig_am = gc.active_models
gc.provider_pool = lambda p: ["k1"]
gc.available_keys = lambda p, keys, model_name=None: (list(keys), [], 0)
gc.active_models = lambda c: list(c)
gc.get_provider_client = lambda p, k, timeout=None: _FakeSuppClient(timeout)
try:
    gc.generate_pm_supplement("зуб 36", "ответ", timeout=160.0)
finally:
    gc.provider_pool = _orig_pp
    gc.available_keys = _orig_ak
    gc.active_models = _orig_am
    gc.get_provider_client = _orig_get_pc
check(
    "generate_pm_supplement: AR timeout=130s, затем Gemini (helium timeout=90s) до Groq",
    len(supp_seen) >= 2
    and supp_seen[0][0] == ar_model
    and abs(supp_seen[0][1] - 130.0) < 0.05
    and supp_seen[1][0] == "gemini-helium"
    and abs(supp_seen[1][1] - 90.0) < 0.05,
    repr(supp_seen),
)

# 9.6 transcribe_audio_gemini_multimodal maxOutputTokens == 8192
import asyncio as _asyncio_t
_stt_captured = {}
class _FakeSttAsyncClient:
    def __init__(self, *a, **kw):
        pass
    async def __aenter__(self):
        return self
    async def __aexit__(self, *a):
        return False
    async def post(self, url, json=None):
        _stt_captured["json"] = json
        return type("Resp", (), {"status_code": 200, "json": lambda self: {"candidates": [{"content": {"parts": [{"text": "зуб 46"}]}}]}})()

_stt_tmp = os.path.join(_TMPDIR, "stt_test.ogg")
with open(_stt_tmp, "wb") as _f:
    _f.write(b"OggS" + b"\x00" * 64)
_orig_httpx_ac = gc._httpx.AsyncClient
_orig_gk = config.GOOGLE_KEYS
gc._httpx.AsyncClient = _FakeSttAsyncClient
config.GOOGLE_KEYS = ["gk-stt-test-key"]
gc.available_keys = lambda p, keys, model_name=None: (list(keys), [], 0)
try:
    _stt_txt, _stt_err = _asyncio_t.run(gc.transcribe_audio_gemini_multimodal(_stt_tmp, duration_secs=5))
finally:
    gc._httpx.AsyncClient = _orig_httpx_ac
    config.GOOGLE_KEYS = _orig_gk
    gc.available_keys = _orig_ak
check(
    "transcribe_audio_gemini_multimodal НЕ зажимает maxOutputTokens",
    _stt_err is None
    and _stt_txt == "зуб 46"
    and "maxOutputTokens" not in _stt_captured.get("json", {}).get("generationConfig", {}),
    repr(_stt_captured),
)

def test_agentrouter_all_passed():
    assert len(FAIL) == 0, f"FAILED: {FAIL}"

if __name__ == "__main__":
    print("\n==============================================================")
    print(f"PASSED: {len(PASS)}   FAILED: {len(FAIL)}")
    if FAIL:
        print(f"Провалено: {', '.join(FAIL)}")
        sys.exit(1)
    sys.exit(0)
