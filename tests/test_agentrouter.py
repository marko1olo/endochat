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
gc.KEY_COOLDOWN_FILE = os.path.join(_TMPDIR, "key_cooldowns.json")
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

cascade_validator = gc.cascade_for_context({"kind": "response_validator"})
check(f"В response_validator {ar_model} КАТЕГОРИЧЕСКИ отсутствует", (ar_model, "agentrouter") not in cascade_validator)
check("В response_validator только быстрые модели (без heavy flash и без sol)", all(p in ("gemini", "groq") and "gemini-3.8" not in m and "sol" not in m for m, p in cascade_validator))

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

def test_agentrouter_all_passed():
    assert len(FAIL) == 0, f"FAILED: {FAIL}"

if __name__ == "__main__":
    print("\n==============================================================")
    print(f"PASSED: {len(PASS)}   FAILED: {len(FAIL)}")
    if FAIL:
        print(f"Провалено: {', '.join(FAIL)}")
        sys.exit(1)
    sys.exit(0)
