import asyncio
import hashlib
import json
import logging
import os
import re
import signal
import sys
import threading
import time
import weakref
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

_IS_WINDOWS = sys.platform == "win32"

# Хвост ключа, который разрешено печатать. Ровно столько же печатает
# gemini_client (`f"{provider}...{api_key[-5:]}"`, gemini_client.py:475 и :842) —
# держим один формат, иначе журнал нельзя сопоставить по ключу.
_SECRET_TAIL = 5

# Формы секретов, которые могут приехать В ТЕКСТЕ ЧУЖОГО ИСКЛЮЧЕНИЯ.
#
# Замер по всем журналам на диске (bot.log, bot.log.1, bot_test.log,
# distiller.log, bot_supervisor.log — 131 219 строк): ни одного совпадения ни по
# одной из этих форм, то есть сегодня ключи в журнал не текут. Но правки ниже
# впервые начинают печатать str() чужих исключений — от google.genai, openai,
# tavily, telegraph, — а google отдаёт ключ в query string (`?key=...`) и
# показывает URL в тексте некоторых ошибок. Маскируем на входе, чтобы новая
# диагностика не оказалась первым источником утечки.
_SECRET_PATTERNS = (
    re.compile(r"AIza[0-9A-Za-z_\-]{20,}"),
    re.compile(r"\bAQ\.[0-9A-Za-z_\-]{20,}"),
    re.compile(r"\b(?:sk|gsk)_[0-9A-Za-z]{16,}"),
    re.compile(r"tvly-[0-9A-Za-z_\-]{10,}"),
    re.compile(r"\bkeen_[0-9A-Za-z_\-]{12,}"),
    re.compile(r"\b\d{8,12}:[A-Za-z0-9_\-]{30,}"),
    re.compile(r"(?<=[?&]key=)[0-9A-Za-z_\-]{15,}"),
    re.compile(r"(?<=[Bb]earer )[0-9A-Za-z._\-]{20,}"),
)

# Сколько символов чужого текста вообще пускаем в строку журнала. Ответ модели и
# промпт сводки — десятки КБ; целиком они не диагностика, а заливка журнала,
# который ротируется по 5 МБ.
_ERROR_TEXT_LIMIT = 300


def _redact(text):
    """Замаскировать секретоподобное, оставив хвост для сопоставления с ключом."""
    if not text:
        return text
    result = str(text)
    for pattern in _SECRET_PATTERNS:
        result = pattern.sub(lambda m: "***" + m.group(0)[-_SECRET_TAIL:], result)
    return result


def _describe_exception(exc):
    """
    Тип + текст, замаскированные и обрезанные.

    Тип обязателен: замер прямой — `str(ConnectionResetError())`,
    `str(TimeoutError())`, `str(IndexError())` и `str(asyncio.CancelledError())`
    все равны пустой строке. Такое исключение давало в журнале запись с пустым
    полем причины (в bot.log таких 12 из 1393 ERROR/WARNING), и разбирать её
    было нечем.
    """
    text = _redact(str(exc))[:_ERROR_TEXT_LIMIT]
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def _throttled(level, key, message, *args):
    """
    Строка с ограничителем частоты: правило «одна на минуту на ключ» живёт в
    runtime_guard.throttled_log, дубля здесь нет.

    Импорт ленивый по образцу остальных обращений к runtime_guard в этом файле
    (:383, :416, :471): дочерний процесс поднимается на каждый вызов LLM, а
    бюджет его старта уже дефицитный, см. _SUBPROCESS_STARTUP_SLACK_SECONDS.

    Ограничитель — удобство, а не условие записи: если runtime_guard недоступен
    (в дочернем процессе он может быть не нужен вовсе), строка обязана выйти всё
    равно, иначе правка сама себя обнулит.
    """
    try:
        import runtime_guard

        runtime_guard.throttled_log(level, key, message, *args, logger=logger)
    except Exception:
        logger.log(level, message, *args)


def _json_exit(payload, code=0):
    sys.stdout.buffer.write(json.dumps(payload, ensure_ascii=False).encode("utf-8", errors="replace"))
    sys.stdout.buffer.write(b"\n")
    sys.stdout.buffer.flush()
    raise SystemExit(code)


def _read_stdin_json():
    raw = sys.stdin.buffer.read()
    if not raw:
        return {}
    return json.loads(raw.decode("utf-8", errors="replace"))


_ALLOWED_TELEGRAPH_TAGS = frozenset({
    "a", "aside", "b", "blockquote", "br", "code", "em", "figcaption",
    "figure", "h3", "h4", "hr", "i", "iframe", "img", "li", "ol", "p",
    "pre", "s", "strong", "u", "ul", "video"
})
_DISCARD_TELEGRAPH_TAGS = frozenset({"script", "style", "meta", "link", "head"})


def _clean_telegraph_html(html_text: str) -> str:
    """Зачищает битые/заблокированные ссылки (iili.io, freeimage) из HTML статьи Telegraph."""
    if not html_text:
        return ""
    # 1. Зачистка любых блоков figure с битыми хостингами картинок
    html_text = re.sub(
        r'<figure\b[^>]*>[\s\S]*?(?:iili\.io|freeimage)[\s\S]*?</figure>',
        '',
        html_text,
        flags=re.IGNORECASE,
    )
    # 2. Зачистка одиночных тегов img с теми же доменами
    html_text = re.sub(
        r'<img\b[^>]*src=[\'"][^\'"]*(?:iili\.io|freeimage)[^\'"]*[\'"][^>]*>',
        '',
        html_text,
        flags=re.IGNORECASE,
    )
    # 3. Зачистка ссылок на эти домены, оставляя читаемый текст ссылки
    html_text = re.sub(
        r'<a\b[^>]*href=[\'"][^\'"]*(?:iili\.io|freeimage)[^\'"]*[\'"][^>]*>(.*?)</a>',
        r'\1',
        html_text,
        flags=re.IGNORECASE,
    )
    # 4. Зачистка пустых тегов абзацев
    html_text = re.sub(r'<p>\s*</p>', '', html_text)
    return html_text


def _sanitize_telegraph_nodes(nodes):
    """Рекурсивно валидирует узлы Telegraph, фильтруя недопустимые теги и битые медиа."""
    sanitized = []
    for node in nodes:
        if isinstance(node, str):
            sanitized.append(node)
            continue
        if not isinstance(node, dict):
            continue
        tag = node.get("tag", "").lower()
        if tag in _DISCARD_TELEGRAPH_TAGS:
            continue
        if tag not in _ALLOWED_TELEGRAPH_TAGS:
            children = node.get("children", [])
            sanitized.extend(_sanitize_telegraph_nodes(children))
            continue
        if tag == "img":
            src = (node.get("attrs") or {}).get("src", "")
            if not src.startswith("https://") or "iili.io" in src.lower() or "freeimage" in src.lower():
                continue
        if tag == "figure":
            children = _sanitize_telegraph_nodes(node.get("children", []))
            has_valid_img = any(isinstance(c, dict) and c.get("tag") == "img" for c in children)
            if not has_valid_img:
                continue
            node = dict(node)
            node["children"] = children
        elif "children" in node:
            node = dict(node)
            node["children"] = _sanitize_telegraph_nodes(node["children"])
        sanitized.append(node)
    return sanitized


def _convert_tables_to_telegraph(html_str: str) -> str:
    """
    Преобразует <table class="clinical-table">...</table> в безопасный и адаптивный
    формат блоков <blockquote> для Telegraph API (который не поддерживает тег <table>).
    Удаляет контейнерный тег <div class="table-container">.
    """
    if "<table" not in (html_str or "").lower():
        return html_str

    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html_str, "html.parser")
        for table in soup.find_all("table"):
            headers = [th.get_text(strip=True) for th in table.find_all("th")]
            rows = []
            tbody = table.find("tbody")
            tr_source = tbody.find_all("tr") if tbody else table.find_all("tr")
            for tr in tr_source:
                tds = [td.get_text(strip=True) for td in tr.find_all("td")]
                if tds:
                    rows.append(tds)

            parent = table.parent
            classes = parent.get("class", []) if parent else []
            if isinstance(classes, str):
                classes = [classes]
            target = parent if parent and parent.name == "div" and any("table" in c for c in classes) else table

            if not headers and not rows:
                target.decompose()
                continue

            num_cols = len(headers)
            replacement_parts = []

            # Двухколоночная таблица: объединяем в один элегантный блокquote
            if num_cols == 2:
                lines = []
                for r in rows:
                    if not r:
                        continue
                    k = r[0] if len(r) > 0 else ""
                    v = r[1] if len(r) > 1 else ""
                    k_clean = re.sub(r'</?[a-z0-9]+[^>]*>', '', k).strip()
                    lines.append(f"• <b>{k_clean}:</b> {v}")
                if lines:
                    card_content = "<br>\n".join(lines)
                    replacement_parts.append(f"<blockquote><p>{card_content}</p></blockquote>")
            else:
                # Многоколоночная сравнительная матрица: карточка для каждого свойства/параметра
                for row in rows:
                    if not row:
                        continue
                    first_col = row[0] if len(row) > 0 else ""
                    first_col_clean = re.sub(r'</?[a-z0-9]+[^>]*>', '', first_col).strip()
                    card_lines = [f"▫️ <b>{first_col_clean}</b>"]
                    for col_idx in range(1, num_cols):
                        col_val = row[col_idx] if col_idx < len(row) else "—"
                        col_header = headers[col_idx] if col_idx < len(headers) else f"Колонка {col_idx+1}"
                        card_lines.append(f"• <b>{col_header}:</b> {col_val}")

                    card_content = "<br>\n".join(card_lines)
                    replacement_parts.append(f"<blockquote><p>{card_content}</p></blockquote>")

            replacement_soup = BeautifulSoup("\n".join(replacement_parts), "html.parser")
            target.replace_with(replacement_soup)

        return str(soup)
    except Exception as exc:
        logger.warning("Failed to convert tables to telegraph format: %s", exc)
        return html_str


def _create_telegraph_page_sync(title, html_content):
    import config
    import json
    import requests
    from html_telegraph_poster import TelegraphPoster
    from html_telegraph_poster.converter import convert_html_to_telegraph_format, OutputFormat

    # Динамический автор и шортнейм: EndoChat AI для EndoChat, StomChat AI для StomChat
    is_endo = "endo" in (getattr(config, "DB_PATH", "") or "").lower() or "endo" in os.path.basename(os.path.dirname(os.path.abspath(__file__))).lower()
    bot_author = "EndoChat AI" if is_endo else "StomChat AI"
    short_name = "EndoChat_Reporter" if is_endo else "StomatBot_Reporter"

    token = config.TELEGRAPH_TOKEN
    if not token:
        poster = TelegraphPoster(use_api=True)
        acc = poster.create_api_token(short_name)
        token = acc["access_token"]

    paragraphs = html_content.split('\n\n')
    formatted_body = ''
    for p in paragraphs:
        p = p.strip()
        if p:
            if p.startswith(("<h", "<p", "<figure", "<blockquote", "<ul", "<ol", "<hr", "<img", "<div", "<table", "<pre")):
                formatted_body += p
            else:
                formatted_body += f"<p>{p.replace(chr(10), '<br>')}</p>"

    # Преобразуем HTML таблицы в адаптивные карточки blockquote для Telegraph
    formatted_body = _convert_tables_to_telegraph(formatted_body)
    # Зачищаем любые битые ссылки на iili.io / freeimage перед конвертацией и отправкой
    formatted_body = _clean_telegraph_html(formatted_body)

    def _post_telegraph_create(content_json_str: str) -> dict:
        try:
            http_resp = requests.post(
                "https://api.telegra.ph/createPage",
                data={
                    "access_token": token,
                    "title": title[:256],
                    "author_name": bot_author,
                    "content": content_json_str,
                    "return_content": False,
                },
                timeout=25,
            )
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as net_err:
            raise RuntimeError(f"Telegraph network unreachable or timed out: {net_err}")
        try:
            return http_resp.json()
        except ValueError as json_err:
            snippet = (getattr(http_resp, "text", "") or "")[:160].replace("\n", " ")
            raise RuntimeError(
                f"Telegraph returned non-JSON HTTP {getattr(http_resp, 'status_code', '?')}: {snippet}"
            ) from json_err

    # Прямой UTF-8 транспорт через application/x-www-form-urlencoded:
    # Сервер Telegraph API валидирует сырую UTF-8 строку (2 байта на русский символ)
    # вместо экранированного JSON \uXXXX (6 байт на символ), поднимая лимит страницы
    # с 10 500 до 28 000+ символов кириллицы!
    try:
        nodes = convert_html_to_telegraph_format(formatted_body, clean_html=True, output_format=OutputFormat.PYTHON_LIST)
        nodes = _sanitize_telegraph_nodes(nodes)
        content_str = json.dumps(nodes, ensure_ascii=False)
        resp = _post_telegraph_create(content_str)

        if resp.get("ok"):
            return resp["result"]["url"]

        api_err = str(resp.get("error", "Unknown"))
        if "CONTENT_TOO_BIG" in api_err:
            raise RuntimeError(f"Telegraph API error: {api_err}")

        # Обработка FLOOD_WAIT: при короткой задержке (<=10с) пережидаем и повторяем 1 раз
        m_flood = re.search(r"FLOOD_WAIT_(\d+)", api_err)
        if m_flood:
            wait_s = int(m_flood.group(1))
            if wait_s <= 10:
                logger.warning("Telegraph %s: спим %d сек перед повторной попыткой", api_err, wait_s + 1)
                time.sleep(wait_s + 1)
                resp = _post_telegraph_create(content_str)
                if resp.get("ok"):
                    return resp["result"]["url"]
                api_err = str(resp.get("error", "Unknown"))
                if "CONTENT_TOO_BIG" in api_err:
                    raise RuntimeError(f"Telegraph API error: {api_err}")
            else:
                raise RuntimeError(f"Telegraph flood wait too long: {api_err}")

        # При других ошибках API (например, сериализации узлов) делаем 1 попытку через библиотечный poster
        import threading
        _patch_lock = getattr(_create_telegraph_page_sync, "_post_patch_lock", None)
        if _patch_lock is None:
            _patch_lock = threading.Lock()
            _create_telegraph_page_sync._post_patch_lock = _patch_lock
        with _patch_lock:
            orig_post = requests.post
            def timed_post(*a, **kw):
                kw.setdefault("timeout", 25)
                return orig_post(*a, **kw)
            try:
                requests.post = timed_post
                poster = TelegraphPoster(use_api=True, access_token=token)
                page = poster.post(title=title, author=bot_author, text=formatted_body)
                return page["url"]
            finally:
                requests.post = orig_post
    except Exception as e:
        if "CONTENT_TOO_BIG" in str(e) or "FLOOD_WAIT" in str(e):
            raise
        # Если библиотечный poster тоже упал или произошла сетевая ошибка — не дублируем вызовы,
        # а сразу выбрасываем исключение наверх для переключения на PDF-фоллбэк
        raise


def _generate_gemini_text_with_model_sync(prompt, context, timeout=None):
    import gemini_client

    response = gemini_client.generate_text(prompt, context, timeout=timeout)
    if response is None:
        return None, None
    return (getattr(response, "text", None) or ""), getattr(response, "model", None)


def _generate_gemini_text_sync(prompt, context, timeout=None):
    """
    None — каскад развалился (ни одна модель не ответила), "" — модель ответила
    пустотой.

    Два разных отказа: в первом случае виноваты ключи, кулдауны и баны моделей и
    повтор тем же путём бессмысленен, во втором ответила живая модель и повтор
    имеет смысл. Раньше оба сводились в один `not response` и уходили наружу
    неотличимыми (ok: False без причины), а именно по этой развилке решают,
    писать врачу «сервис недоступен» или молча переспросить.
    """
    text, _model = _generate_gemini_text_with_model_sync(prompt, context, timeout=timeout)
    return text


def _is_valid_http_url(url: str) -> bool:
    u = str(url or "").strip()
    low = u.lower()
    if not low.startswith(("http://", "https://")) or len(low) <= 10:
        return False
    if "\\" in u or any(ord(c) <= 0x20 or ord(c) == 0x7f for c in u):
        return False
    from urllib.parse import urlsplit, unquote
    try:
        parsed = urlsplit(u)
        netloc = parsed.netloc or ""
        if (
            not netloc
            or "@" in netloc
            or parsed.username is not None
            or parsed.password is not None
            or re.search(r"%(?:40|23|2f|5c|00|09|0a|0d|20)", netloc, re.IGNORECASE)
        ):
            return False
        dec = netloc
        for _ in range(3):
            nxt = unquote(dec)
            if nxt == dec:
                break
            dec = nxt
            if any(ch in dec for ch in ("@", "#", "/", "\\")) or any(ord(c) <= 0x20 or ord(c) == 0x7f for c in dec):
                return False
    except Exception:
        return False
    try:
        import web_lookup as _wl
        if not _wl._is_valid_http_url(u):
            return False
        host = _wl._host_of(u)
        if not host or _wl._is_ssrf_host(host):
            return False
    except Exception as exc:
        logger.warning("SSRF check import/eval fallback for URL %s: %s", u[:60], _describe_exception(exc))
        import ipaddress
        host = (urlsplit(u).hostname or "").strip().lower().rstrip(".")
        if host.startswith("["):
            end_b = host.find("]")
            if end_b == -1:
                return False
            rest = host[end_b + 1:]
            if rest and not (rest.startswith(":") and rest[1:].isdigit()):
                return False
            host = host[1:end_b]
        if "%" in host:
            return False
        if not host or host in ("localhost", "localhost.localdomain") or host.endswith((".local", ".internal")):
            return False
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
        except ValueError:
            pass
    return True


_KEENABLE_KEY_COOLDOWNS = {}
_KEENABLE_COOLDOWNS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "keenable_cooldowns.json")
_WEB_SEARCH_CACHE = {}
_WEB_STATE_LOCK = threading.Lock()
_WEB_SEARCH_CACHE_MAX_ENTRIES = 64
_WEB_SEARCH_CACHE_TTL_SECONDS = 1800.0
_WEB_PARTIAL_CACHE_TTL_SECONDS = 120.0
_WEB_EMPTY_CACHE_TTL_SECONDS = 180.0
_WEB_SNIPPET_CACHE_TTL_SECONDS = 60.0


def _keenable_key_fp(api_key: str) -> str:
    return hashlib.sha256(str(api_key or "").encode("utf-8")).hexdigest()[:16]


def _get_keenable_cooldowns_map() -> dict:
    """Объединяет in-memory кулдауны с дисковым файлом (wall-clock), чтобы они жили между подпроцессами."""
    now_wall = time.time()
    out = {}
    try:
        if os.path.exists(_KEENABLE_COOLDOWNS_FILE):
            with open(_KEENABLE_COOLDOWNS_FILE, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                for fp, until_ts in raw.items():
                    if isinstance(until_ts, (int, float)) and until_ts > now_wall:
                        out[str(fp)] = float(until_ts)
    except Exception as exc:
        logger.warning("keenable cooldowns load skipped: %s", _describe_exception(exc))
    with _WEB_STATE_LOCK:
        for k, until_ts in list(_KEENABLE_KEY_COOLDOWNS.items()):
            if until_ts > now_wall:
                fp = _keenable_key_fp(k)
                if until_ts > out.get(fp, 0.0):
                    out[fp] = float(until_ts)
            else:
                _KEENABLE_KEY_COOLDOWNS.pop(k, None)
    return out


def _set_keenable_cooldown(api_key: str, seconds: float) -> None:
    if not api_key or seconds <= 0:
        return
    until_wall = time.time() + float(seconds)
    fp = _keenable_key_fp(api_key)
    with _WEB_STATE_LOCK:
        _KEENABLE_KEY_COOLDOWNS[api_key] = until_wall
        try:
            cur = {}
            now_wall = time.time()
            if os.path.exists(_KEENABLE_COOLDOWNS_FILE):
                with open(_KEENABLE_COOLDOWNS_FILE, "r", encoding="utf-8") as fh:
                    raw = json.load(fh)
                if isinstance(raw, dict):
                    cur = {str(k): float(v) for k, v in raw.items() if isinstance(v, (int, float)) and v > now_wall}
            cur[fp] = max(cur.get(fp, 0.0), until_wall)
            tmp_path = f"{_KEENABLE_COOLDOWNS_FILE}.{os.getpid()}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(cur, fh)
            os.replace(tmp_path, _KEENABLE_COOLDOWNS_FILE)
        except Exception as exc:
            logger.warning("keenable cooldowns save skipped: %s", _describe_exception(exc))


def _base_domain(h: str) -> str:
    parts = [p for p in str(h or "").lower().split(".") if p]
    if len(parts) >= 3 and parts[-2] in ("co", "com", "org", "edu", "gov", "ind", "ac"):
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else (parts[0] if parts else "")
_KEENABLE_SKIP_EXACT_DOMAINS = (
    "vk.com", "t.me", "youtube.com", "rutube.ru", "instagram.com",
    "facebook.com", "avito.ru", "ozon.ru", "wildberries.ru",
)
_KEENABLE_SKIP_HOST_RE = re.compile(
    r"^(?:[^.]+\.)*(?:2gis|yandex|prodoctorov|zoon|napopravku)\.[a-z.]+$",
    re.IGNORECASE,
)


_KEENABLE_NON_LATIN_PDF_RE = re.compile(r"[?&](?:sprache|lang)=(?:zh|ja|jp|ko|cn)\b", re.IGNORECASE)


def _is_keenable_skipped_url(url: str) -> bool:
    try:
        if _KEENABLE_NON_LATIN_PDF_RE.search(str(url or "")):
            return True
        import web_lookup as _wl
        host = _wl._host_of(url)
        if not host:
            return True
        if _KEENABLE_SKIP_HOST_RE.match(host):
            return True
        return any(_wl._host_matches(host, bad) for bad in _KEENABLE_SKIP_EXACT_DOMAINS)
    except Exception:
        return False


_LAST_WEB_SEARCH_TELEMETRY = {}


def _web_search_sync(query, max_results, timeout=None, _skip_keenable=False):
    """
    Ищет и ОТДЕЛЬНО возвращает список отказов провайдеров.

    Раньше оба провайдера гасили исключение в `results = []`, а наружу уходило
    ok: True — то есть «tavily не отвечает и ddgs забанил наш IP» выглядело для
    вызывающего ровно как «по запросу ничего нет». Врачу в обоих случаях
    печаталось «Информации не найдено», и отказ поиска не попадал ни в журнал,
    ни в разбор.
    """
    import config

    results = []
    errors = []
    tavily_key = getattr(config, "TAVILY_API_KEY", None)
    raw_keenable = getattr(config, "KEENABLE_API_KEYS", None) or ()
    if isinstance(raw_keenable, str):
        keenable_keys = [k.strip() for k in raw_keenable.split(",") if k.strip()]
    else:
        keenable_keys = [str(k).strip() for k in raw_keenable if str(k).strip()]
    keenable_mode = str(getattr(config, "KEENABLE_SEARCH_MODE", "pro") or "pro").strip().lower()
    if keenable_mode not in ("pro", "realtime"):
        keenable_mode = "pro"
    search_provider = str(getattr(config, "SEARCH_PROVIDER", "") or "").strip().lower()
    prefer_keenable = search_provider == "keenable"
    prefer_tavily = search_provider == "tavily"

    try:
        import web_lookup as _wl_hosts
        _KEENABLE_FETCH_HOSTS = (
            "pubmed.ncbi.nlm.nih.gov", "ncbi.nlm.nih.gov", "pmc.ncbi.nlm.nih.gov",
            "cochranelibrary.com", "aae.org", "e-s-e.org", "ese-endo.eu", "esendo.org", "ada.org",
            "sciencedirect.com", "onlinelibrary.wiley.com", "springer.com", "nature.com",
        ) + tuple(_wl_hosts.MANUFACTURER_IFU_DOMAINS)
    except Exception:
        _KEENABLE_FETCH_HOSTS = (
            "pubmed.ncbi.nlm.nih.gov", "ncbi.nlm.nih.gov", "pmc.ncbi.nlm.nih.gov",
            "cochranelibrary.com", "aae.org", "e-s-e.org", "ese-endo.eu", "esendo.org", "ada.org",
            "sciencedirect.com", "onlinelibrary.wiley.com", "springer.com", "nature.com",
            "ivoclar.com", "dentsplysirona.com", "kerrdental.com", "3m.com",
            "straumann.com", "nobelbiocare.com", "voco.dental", "coltene.com",
            "zhermack.com", "gc-dental.com", "geistlich.com", "septodont.com", "fkg.ch",
        )

    _deadline_budget = float(timeout) if (timeout and float(timeout) > 0) else 45.0
    _search_deadline = time.monotonic() + max(4.0, _deadline_budget)
    _telemetry = {
        "provider": "none", "mode": keenable_mode, "ru": 0, "en_new": 0,
        "fetch_req": 0, "fetch_ok": 0, "fetch_no_info": 0,
        "search_ms": 0, "fetch_ms": 0, "rotations": 0,
    }

    def _time_left():
        return _search_deadline - time.monotonic()

    def _wl_norm(u):
        u = re.sub(r"^https?://(?:www\.)?", "", str(u or "").strip().lower())
        return u.split("#", 1)[0].rstrip("/")

    def _host_of_safe(u):
        try:
            import web_lookup as _wl
            return _wl._host_of(u)
        except Exception:
            from urllib.parse import urlsplit
            return (urlsplit(str(u or "")).hostname or "").strip().lower().removeprefix("www.")

    def _enrich_keenable_top_pages(client, api_key, items):
        # Строго только чистый короткий отказ NO_RELEVANT_INFO (<160 символов):
        # длинные страницы со словами "This page does not mention pediatric dosing, however..."
        # содержат клинические данные и НЕ должны отбрасываться.
        _no_info_re = re.compile(r"^\s*NO_RELEVANT_INFO\b", re.IGNORECASE)
        priority_urls = []
        fallback_urls = []
        for it in items:
            u = str(it.get("url") or "")
            if not _is_valid_http_url(u) or _is_keenable_skipped_url(u):
                continue
            host = _host_of_safe(u)
            if any(host == h or host.endswith("." + h) for h in _KEENABLE_FETCH_HOSTS):
                priority_urls.append(u)
            else:
                fallback_urls.append(u)
        # Инструкции (eIFU/PDF) и рецензируемые источники — первыми; сортировка стабильная.
        _best_re = re.compile(r"eifu|/ifu|instructions?[-_ ]for[-_ ]use|\.pdf|pubmed|/pmc|cochrane", re.IGNORECASE)
        priority_urls.sort(key=lambda x: 0 if _best_re.search(x) else 1)
        fetch_urls = (priority_urls + fallback_urls)[:4]
        rem = _time_left()
        if not fetch_urls:
            return items
        if rem < 3.5:
            logger.info("web search: keenable fetch skipped (low remaining budget=%.2fs, urls=%d)", rem, len(fetch_urls))
            return items
        _telemetry["fetch_req"] = len(fetch_urls)
        fetch_t0 = time.monotonic()
        extract_prompt = (
            f"User question: {query[:240]}. "
            "Extract ALL relevant verbatim clinical facts from this page that help answer this query, keeping numbers, "
            "units, step-by-step protocols, materials/composition, concentrations/dosages/times/torques if mentioned, "
            "indications, contraindications, clinical outcomes (RR/CI/%), sample sizes, follow-up, and journal/DOI/year verbatim. "
            "Do NOT over-summarize into 1-2 lines. Skip only affiliations, navigation menus, cookie banners, and ads. "
            "Reply NO_RELEVANT_INFO only if the page is unrelated to the query."
        )
        try:
            fresp = client.post(
                "https://api.keenable.ai/v1/fetch",
                headers={"X-API-Key": api_key, "Content-Type": "application/json"},
                json={
                    "urls": fetch_urls,
                    "content": {"max_chars": 6000, "prompt": extract_prompt},
                },
                timeout=max(3.0, rem - 0.5),
            )
            _telemetry["fetch_ms"] = int((time.monotonic() - fetch_t0) * 1000)
            if fresp.status_code != 200:
                logger.info("web search: keenable fetch returned HTTP %s (req=%d)", fresp.status_code, len(fetch_urls))
                return items
            fdata = fresp.json()
            raw_results = [r for r in (fdata.get("results") or []) if isinstance(r, dict)]
            by_url = {}
            matched_no_info = set()
            unmatched_res = []
            req_norm_set = {_wl_norm(u) for u in fetch_urls}
            for fr in raw_results:
                fu = str(fr.get("url") or "").strip()
                ft = str(fr.get("content") or "").strip()
                ftitle = str(fr.get("title") or "").strip()
                matched_key = None
                for cand_field in (fr.get("requested_url"), fr.get("original_url"), fr.get("source_url"), fr.get("input_url"), fu):
                    ck = _wl_norm(cand_field)
                    if ck and ck in req_norm_set:
                        matched_key = ck
                        break
                if len(ft) < 160 and _no_info_re.match(ft):
                    _telemetry["fetch_no_info"] += 1
                    if matched_key:
                        matched_no_info.add(matched_key)
                    continue
                if not fu or not _is_valid_http_url(fu) or len(ft) < 120:
                    continue
                formatted = f"{ftitle}\n{ft[:5800]}" if (ftitle and ftitle not in ft[:200]) else ft[:5900]
                body_only = ft[:5800]
                if matched_key and matched_key not in by_url:
                    by_url[matched_key] = (formatted, body_only)
                else:
                    unmatched_res.append((fu, _host_of_safe(fu), (formatted, body_only)))
            # Безопасный фолбэк для редиректов (например, ivoclar.com/en_us/eifu/download/67313 -> www.ivoclar.com/en_us):
            # сопоставляем ТОЛЬКО если на ОДНОМ И ТОМ ЖЕ домене остался ровно 1 несопоставленный запрос и 1 ответ.
            # Никакого слепого zip() по позиции — чужие дозировки/цифры к чужому URL не попадут.
            unmatched_req = [u for u in fetch_urls if _wl_norm(u) not in by_url and _wl_norm(u) not in matched_no_info]
            if unmatched_req and unmatched_res:
                req_by_host = {}
                for ru in unmatched_req:
                    req_by_host.setdefault(_base_domain(_host_of_safe(ru)), []).append(ru)
                res_by_host = {}
                for fu, fhost, fpair in unmatched_res:
                    res_by_host.setdefault(_base_domain(fhost), []).append(fpair)
                for h, reqs in req_by_host.items():
                    ress = res_by_host.get(h) or []
                    if h and len(reqs) == 1 and len(ress) == 1:
                        by_url[_wl_norm(reqs[0])] = ress[0]
            for it in items:
                key = _wl_norm(it.get("url"))
                pair = by_url.get(key)
                cur_text = it.get("text") or ""
                if pair:
                    new_text, body_only = pair
                    if len(new_text) > len(cur_text):
                        it["text"] = new_text
                        _telemetry["fetch_ok"] += 1
                    elif body_only[:120].strip().lower() not in cur_text.lower():
                        # Не выбрасываем очищенную выжимку /v1/fetch, если mode="pro" уже дал длинный сырой фрагмент:
                        # ставим выжимку (без дубля заголовка) в начало, сохраняя полный исходный сниппет.
                        it["text"] = f"[Extracted key facts]\n{body_only}\n\n[Source excerpt]\n{cur_text}"
                        _telemetry["fetch_ok"] += 1
        except Exception as fetch_exc:
            _telemetry["fetch_ms"] = int((time.monotonic() - fetch_t0) * 1000)
            logger.info("web search: keenable fetch skipped: %s", _describe_exception(fetch_exc))
        return items

    def _try_keenable(record_error=True):
        out = []
        if not keenable_keys:
            return out
        import random
        import httpx

        cd_map = _get_keenable_cooldowns_map()
        alive_keys = [k for k in keenable_keys if cd_map.get(_keenable_key_fp(k), 0.0) <= time.time()]
        if not alive_keys:
            # Все ключи на кулдауне — не бьёмся в стену, сразу уходим на Tavily/DDGS.
            if record_error:
                errors.append("keenable: all keys on cooldown")
            return out
        rotated_keys = list(alive_keys)
        random.shuffle(rotated_keys)
        payload = {
            "query": query,
            "objective": (
                "Peer-reviewed dental/medical evidence (PubMed, Cochrane, ESE, AAE), official manufacturer "
                "instructions for use, technical specs, compatibility tables, and clinical protocols. "
                "Avoid dental clinic advertisements and SEO landing pages."
            ),
            "max_results": max(1, min(int(max_results or 5), 20)),
            "mode": keenable_mode,
        }
        last_err = None
        for idx, api_key in enumerate(rotated_keys):
            rem = _time_left()
            if rem < 2.5:
                last_err = last_err or "deadline exhausted before keenable call"
                break
            req_timeout = max(2.5, (rem * 0.7) if rem >= 10.0 else (rem - 0.5))
            s_t0 = time.monotonic()
            try:
                with httpx.Client(timeout=req_timeout, trust_env=False) as client:
                    resp = client.post(
                        "https://api.keenable.ai/v1/search",
                        headers={
                            "X-API-Key": api_key,
                            "Content-Type": "application/json",
                        },
                        json=payload,
                    )
                    if resp.status_code != 200:
                        last_err = f"HTTP {resp.status_code}: {_redact(resp.text)[:160]}"
                        if resp.status_code in (401, 402, 403, 429) or resp.status_code >= 500:
                            cd = 3600.0 if resp.status_code == 402 else (1800.0 if resp.status_code in (401, 403) else (120.0 if resp.status_code == 429 else 45.0))
                            _set_keenable_cooldown(api_key, cd)
                            _telemetry["rotations"] += 1
                            logger.warning(
                                "web search: keenable key #%d/%d returned HTTP %s (cooldown %.0fs); rotating.",
                                idx + 1, len(rotated_keys), resp.status_code, cd,
                            )
                            continue
                        break
                    data = resp.json()

                    def _parse_keenable_items(payload_data):
                        parsed_items = []
                        try:
                            import web_lookup as _wl_ad
                        except Exception:
                            _wl_ad = None
                        for item in (payload_data.get("results") or []):
                            if not isinstance(item, dict):
                                continue
                            url = item.get("url")
                            title = str(item.get("title") or "").strip()
                            snippet = str(item.get("snippet") or item.get("content") or item.get("body") or "").strip()
                            if not url or not _is_valid_http_url(url) or _is_keenable_skipped_url(url) or not (snippet or title):
                                continue
                            text = f"{title}\n{snippet}" if (title and snippet and title not in snippet) else (snippet or title)
                            entry = {"text": text, "url": url, "title": title}
                            if _wl_ad is not None:
                                host = _wl_ad._host_of(url)
                                is_ad, _why = _wl_ad.is_advertising({"url": url, "title": title, "text": text, "host": host})
                                if is_ad:
                                    continue
                            parsed_items.append(entry)
                        return parsed_items

                    out.extend(_parse_keenable_items(data))
                    _telemetry["ru"] = len(out)
                    # Кириллический запрос (RU/UK) часто уходит в рекламные лендинги; английский вариант
                    # вытаскивает eIFU, PubMed и руководства. Подмешиваем только при скудной/пустой RU-выдаче.
                    if len(out) < 2 and re.search(r"[а-яёА-ЯЁіїєґІЇЄҐ]", query) and _time_left() >= 10.0:
                        try:
                            import web_lookup as _wl
                            en_query = (_wl.build_scientific_query(query) or "").strip()
                        except Exception as en_build_exc:
                            logger.warning("web search: build_scientific_query failed: %s", _describe_exception(en_build_exc))
                            en_query = ""
                        if en_query and en_query.lower() != query.lower() and not re.search(r"[а-яёА-ЯЁіїєґІЇЄҐ]", en_query):
                            try:
                                en_timeout = max(2.5, _time_left() - 0.5)
                                resp2 = client.post(
                                    "https://api.keenable.ai/v1/search",
                                    headers={"X-API-Key": api_key, "Content-Type": "application/json"},
                                    json=dict(payload, query=en_query),
                                    timeout=en_timeout,
                                )
                                if resp2.status_code == 200:
                                    seen_urls = {_wl_norm(o["url"]) for o in out}
                                    en_added = 0
                                    for extra in _parse_keenable_items(resp2.json()):
                                        if _wl_norm(extra["url"]) not in seen_urls:
                                            seen_urls.add(_wl_norm(extra["url"]))
                                            out.append(extra)
                                            en_added += 1
                                    _telemetry["en_new"] = en_added
                            except Exception as en_exc:
                                logger.info("web search: keenable EN variant skipped: %s", _describe_exception(en_exc))
                    _telemetry["search_ms"] = int((time.monotonic() - s_t0) * 1000)
                    if out:
                        _telemetry["provider"] = "keenable"
                        return _enrich_keenable_top_pages(client, api_key, out)
                    last_err = None
                    break
            except Exception as exc:
                _telemetry["search_ms"] = int((time.monotonic() - s_t0) * 1000)
                last_err = f"{type(exc).__name__}: {_redact(str(exc))[:200]}"
                _telemetry["rotations"] += 1
                logger.warning("web search: провайдер keenable отказал: %s", _describe_exception(exc))
                continue
        if not out and last_err and record_error:
            errors.append(f"keenable: {last_err}")
        return out

    def _try_tavily(record_error=True):
        out = []
        if not tavily_key or _time_left() < 2.5:
            return out
        try:
            from tavily import TavilyClient
            _tv_to = max(2, int(_time_left() - 0.5))
            try:
                response = TavilyClient(api_key=tavily_key).search(
                    query=query,
                    search_depth="basic",
                    max_results=max_results,
                    timeout=_tv_to,
                )
            except TypeError:
                response = TavilyClient(api_key=tavily_key).search(
                    query=query,
                    search_depth="basic",
                    max_results=max_results,
                )
            for item in response.get("results", []):
                content = item.get("content")
                url = item.get("url")
                if content and url and _is_valid_http_url(url):
                    out.append({"text": content, "url": url})
        except Exception as exc:
            out = []
            if record_error:
                errors.append(f"tavily: {type(exc).__name__}: {_redact(str(exc))[:200]}")
                logger.warning("web search: провайдер tavily отказал: %s", _describe_exception(exc))
        return out

    ddgs_failed = False

    def _try_ddgs():
        nonlocal ddgs_failed
        out = []
        if _time_left() < 2.5:
            return out
        try:
            from ddgs import DDGS
            _ddgs_to = max(2, int(_time_left() - 0.5))
            try:
                ddgs_instance = DDGS(timeout=_ddgs_to)
            except TypeError:
                ddgs_instance = DDGS()
            ddgs_region = "wt-wt" if all(ord(c) < 128 for c in (query or "")) else "ru-ru"
            with ddgs_instance as ddgs:
                try:
                    ddgs_gen = ddgs.text(query, region=ddgs_region, max_results=max_results)
                except (TypeError, KeyError):
                    ddgs_gen = ddgs.text(query, region=ddgs_region, max_results=max_results, backend="auto")
                for item in ddgs_gen:
                    body = item.get("body") if item else None
                    href = item.get("href") if item else None
                    if body and href and _is_valid_http_url(href):
                        out.append({"text": body, "url": href})
        except Exception as exc:
            out = []
            ddgs_failed = True
            exc_name = type(exc).__name__
            exc_msg = str(exc) or ""
            # DDGS raises DDGSException("No results found.") on empty SERPs;
            # keep error recording for actual transport/provider failures while allowing fallback.
            if not (exc_name == "DDGSException" and "no results found" in exc_msg.lower() and tavily_key):
                errors.append(f"ddgs: {exc_name}: {_redact(exc_msg)[:200]}")
                logger.warning("web search: провайдер ddgs отказал: %s", _describe_exception(exc))
        return out

    if _skip_keenable:
        keenable_keys = []

    if prefer_keenable and keenable_keys:
        results = _try_keenable(record_error=True)
        if not results and tavily_key:
            results = _try_tavily(record_error=True)
            if results:
                _telemetry["provider"] = "tavily"
        if not results:
            results = _try_ddgs()
            if results:
                _telemetry["provider"] = "ddgs"
    elif prefer_tavily and tavily_key:
        results = _try_tavily(record_error=True)
        if results:
            _telemetry["provider"] = "tavily"
        if not results and keenable_keys:
            results = _try_keenable(record_error=True)
        if not results:
            results = _try_ddgs()
            if results:
                _telemetry["provider"] = "ddgs"
    else:
        results = _try_ddgs()
        if results:
            _telemetry["provider"] = "ddgs"
        if not results and keenable_keys:
            results = _try_keenable(record_error=ddgs_failed)
        if not results and tavily_key:
            results = _try_tavily(record_error=ddgs_failed)
            if results:
                _telemetry["provider"] = "tavily"

    logger.info(
        "web search: provider=%s mode=%s ru=%d en_new=%d fetch_req=%d fetch_ok=%d "
        "fetch_no_info=%d total=%d search_ms=%d fetch_ms=%d rotations=%d errs=%d",
        _telemetry["provider"], _telemetry["mode"], _telemetry["ru"], _telemetry["en_new"],
        _telemetry["fetch_req"], _telemetry["fetch_ok"], _telemetry["fetch_no_info"],
        len(results), _telemetry["search_ms"], _telemetry["fetch_ms"],
        _telemetry["rotations"], len(errors),
    )
    global _LAST_WEB_SEARCH_TELEMETRY
    _LAST_WEB_SEARCH_TELEMETRY = dict(_telemetry)
    return results, errors


# Запас родительского дедлайна на подъём ребёнка.
#
# Замер на этой машине (тёплый кеш, 3 прогона): интерпретатор с импортом
# blocking_tools 0.11-0.33 с, плюс config и gemini_client с клиентом openai
# 0.73-2.48 с — до ~2.8 с уходит ДО первого сетевого запроса, а на холодном кеше
# и под антивирусом это десяток секунд. Родитель ждал ровно тот же бюджет,
# который выдан ребёнку в payload["timeout"], и начало бюджета съедал запуск:
# ребёнок не доживал до последней модели каскада, вызывающий получал "timeout"
# вместо ответа, а вся уже проделанная работа выбрасывалась.
_SUBPROCESS_STARTUP_SLACK_SECONDS = 30.0

# Уровень строки журнала ребёнка, чтобы grep ERROR по bot.log продолжал находить
# его отказы: без разбора всё легло бы в родительский INFO.
_CHILD_LOG_LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}


_ROUTINE_CHILD_LOG_PATTERNS = (
    "keys available",
    "budget",
    "planned",
    "budget planned",
    "http request:",
    "https connection",
    "http/1.1 200",
    "http/2 200",
    "allocated timeout",
    "loaded api keys",
    "starting new https connection",
)


def _relay_child_log(action, stderr_text):
    """
    Перелить журнал дочернего процесса в свой logger.

    stderr ребёнка не перехватывался вообще (stderr=None — наследование), а весь
    разбор LLM-вызова живёт именно там: какой ключ взят, кулдаун после 429, бан
    модели на 20 минут, "All AI attempts exhausted". С переходом на подпроцессы
    эти строки перестали попадать в bot.log целиком, и вопрос «почему бот не
    ответил» остался без ответа.

    stdout не смешиваем ни при каких условиях: по нему идёт JSON-протокол, и
    любая строка журнала в фигурных скобках подменила бы ответ — разбор ищет
    последнюю строку вида {...}.
    """
    if not stderr_text:
        return
    for line in stderr_text.splitlines():
        line = line.rstrip()
        if not line.strip():
            continue
        level = _CHILD_LOG_LEVELS.get(line.split(" ", 1)[0], logging.INFO)
        line_lower = line.lower()
        if level == logging.INFO and any(pat in line_lower for pat in _ROUTINE_CHILD_LOG_PATTERNS):
            level = logging.DEBUG
        logger.log(level, "[%s] %s", action, line)


def _log_tool_failure(action, pid, reason, error):
    """
    Одна запись на КАЖДЫЙ неудавшийся вызов подпроцесса.

    Почему именно здесь, а не у вызывающих: строку ошибки они регулярно
    выбрасывают. assistant.py:104-106 на `error` возвращает врачу готовую фразу
    «Недостаточно сообщений…» и не пишет ничего; assistant.py:135-137 возвращает
    False молча; assistant.py:1213-1214 сворачивает причину в _unavailable. То
    есть отказ доезжает до врача, но не до журнала: «врач говорит, что бот
    молчит» и в bot.log ни одной строки за эту минуту. Одна запись в общей точке
    закрывает все такие вызовы разом, включая те, что появятся позже.

    Ограничитель обязателен. Триаж (`llama_triage`) вызывается на КАЖДОЕ
    сообщение группы, и при постоянном отказе провайдера — а он наблюдался
    постоянным: 45 записей `400 FAILED_PRECONDITION User location is not
    supported` по всем четырём ключам — эта строка выходила бы на каждое
    сообщение 749 врачей и вытеснила бы из bot.log (ротация 5 МБ) всю историю
    работы. Ключ ограничителя включает action и вид отказа, чтобы редкий новый
    отказ не оказался подавлен частым старым.

    WARNING, а не ERROR: одиночный провал вызова закрывается ретраем каскада, и
    ERROR на нём обесценил бы поиск настоящих аварий по журналу. И не DEBUG:
    замер по 131 219 строкам всех журналов на диске — 0 записей DEBUG, корень
    стоит на INFO (runtime_guard.py:72), то есть DEBUG здесь равен молчанию.
    """
    _throttled(
        logging.WARNING,
        f"tool_failure:{action}:{reason}",
        "подпроцесс не дал ответа action=%s pid=%s вид=%s: %s",
        action,
        pid,
        reason,
        _redact(str(error))[:_ERROR_TEXT_LIMIT],
    )


async def _kill_process_tree(proc):
    """
    Убить ребёнка ВМЕСТЕ с внуками.

    proc.kill() снимает только прямой процесс. Ребёнок сам порождает внуков:
    whisper-transcribe запускает ffmpeg (конвертация голосового в 16 кГц моно),
    и после убийства по таймауту ffmpeg оставался жить сиротой — без родителя,
    без таймаута и без того, кто прочитает его результат.

    Порядок важен: на Windows поддерева процессов нет, taskkill /T ищет внуков по
    PID родителя, и у мёртвого родителя он их уже не найдёт. Поэтому режем дерево
    ДО proc.kill(), а proc.kill() оставляем страховкой.
    """
    if proc.returncode is not None:
        return
    # try/finally, а не последовательность: снятие дерева на Windows идёт через
    # await, и отмена задачи посреди него не должна оставить живым хотя бы прямого
    # ребёнка — прежний код звал proc.kill() первым и этим был защищён.
    try:
        if _IS_WINDOWS:
            async def _taskkill():
                killer = await asyncio.create_subprocess_exec(
                    "taskkill", "/F", "/T", "/PID", str(proc.pid),
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(killer.wait(), timeout=5)

            killer_task = asyncio.create_task(_taskkill())
            killer_task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
            try:
                await asyncio.shield(killer_task)
            except asyncio.CancelledError:
                # One extra shielded wait so a secondary cancel cannot leak orphaned ffmpeg grandchildren
                try:
                    await asyncio.wait_for(asyncio.shield(killer_task), timeout=5)
                except (asyncio.CancelledError, asyncio.TimeoutError):
                    pass
                raise
        else:
            # Ребёнок запущен с start_new_session=True, то есть он лидер своей
            # группы процессов, и внуки наследуют её же.
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (asyncio.TimeoutError, Exception) as exc:
        # Провал снятия дерева означает живого внука: ffmpeg от whisper-transcribe
        # остаётся сиротой — без родителя, без таймаута и без читателя результата.
        # Молчание здесь стоило того, что сирот на этой машине никто не считал:
        # искать их приходится в диспетчере задач, а не в журнале.
        # WARNING, а не ERROR: прямой ребёнок ниже всё равно будет убит, отказ
        # частичный. Управление не меняется — finally как был.
        _throttled(
            logging.WARNING,
            "kill_tree_failed",
            "дерево процессов не снято pid=%s: %s — внуки (ffmpeg) могли остаться сиротами",
            proc.pid,
            _describe_exception(exc),
        )
    finally:
        try:
            proc.kill()
        except (ProcessLookupError, OSError) as exc:
            # Процесс уже мёртв — штатный исход, а не отказ: сюда приходят и после
            # успешного taskkill выше.
            _ = exc


_MAX_CONCURRENT_SUBPROCESSES = max(1, int(os.getenv("MAX_CONCURRENT_SUBPROCESSES", "2")))
_SUBPROCESS_SEMAPHORE = None
_BG_SUBPROCESS_SEMAPHORE = None
_BG_SUBPROCESS_SEMAPHORES_BY_LOOP = weakref.WeakKeyDictionary()
_FAST_LANE_SUBPROCESS_SEMAPHORE = None
_FAST_LANE_SUBPROCESS_SEMAPHORES_BY_LOOP = weakref.WeakKeyDictionary()

# Live interactive doctor calls reserve at least 1 subprocess slot so background tasks
# can never occupy all slots simultaneously and starve an active consultation.
_INTERACTIVE_SUBPROCESS_KINDS = frozenset({
    "pm_chat",
    "group_ask",
    "bot_mention_reply",
    "assistant_media",
    "clinical_rescue",
    "group_web_lookup",
    "pm_web_lookup",
})
_FAST_LANE_SUBPROCESS_KINDS = frozenset({
    "response_validator",
    "llama_triage",
})
_FAST_LANE_SUBPROCESS_ACTIONS = frozenset({
    "web-search",
    "telegraph-page",
})
_BACKGROUND_SUBPROCESS_ACTIONS = frozenset({
    "pm-supplement",
})
_BACKGROUND_SUBPROCESS_KINDS = frozenset({
    "daemon_memory",
    "daemon_memory_pm",
    "pm_ping_triage",
    "group_ping_hot_check",
    "protocol_extraction",
    "pm_personalized_outreach",
    "summarizer",
    "daily",
    "weekly",
    "group_summary",
    "poll_content_gen",
    "poll_clinical_review",
    "pm-supplement",
})


def _get_subprocess_semaphore():
    try:
        import runtime_guard
        return runtime_guard.get_subprocess_semaphore()
    except Exception:
        global _SUBPROCESS_SEMAPHORE
        if _SUBPROCESS_SEMAPHORE is None:
            _SUBPROCESS_SEMAPHORE = asyncio.Semaphore(_MAX_CONCURRENT_SUBPROCESSES)
        return _SUBPROCESS_SEMAPHORE


def _get_background_subprocess_semaphore():
    global _BG_SUBPROCESS_SEMAPHORE
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None:
        sem = _BG_SUBPROCESS_SEMAPHORES_BY_LOOP.get(loop)
        if sem is None:
            sem = asyncio.Semaphore(1)
            _BG_SUBPROCESS_SEMAPHORES_BY_LOOP[loop] = sem
        return sem
    if _BG_SUBPROCESS_SEMAPHORE is None:
        _BG_SUBPROCESS_SEMAPHORE = asyncio.Semaphore(1)
    return _BG_SUBPROCESS_SEMAPHORE


def _get_fast_lane_subprocess_semaphore():
    global _FAST_LANE_SUBPROCESS_SEMAPHORE
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None:
        sem = _FAST_LANE_SUBPROCESS_SEMAPHORES_BY_LOOP.get(loop)
        if sem is None:
            sem = asyncio.Semaphore(1)
            _FAST_LANE_SUBPROCESS_SEMAPHORES_BY_LOOP[loop] = sem
        return sem
    if _FAST_LANE_SUBPROCESS_SEMAPHORE is None:
        _FAST_LANE_SUBPROCESS_SEMAPHORE = asyncio.Semaphore(1)
    return _FAST_LANE_SUBPROCESS_SEMAPHORE


def _check_memory_headroom(action, stage="preflight"):
    try:
        import runtime_guard
        if not runtime_guard.enforce_memory_headroom():
            _throttled(
                logging.WARNING,
                f"mem_shedding:{action}:{stage}",
                "подпроцесс отклонён из-за критического давления RAM action=%s stage=%s",
                action,
                stage,
            )
            return False
    except Exception as mem_exc:
        logger.warning("Memory headroom check failed for action=%s stage=%s: %s", action, stage, mem_exc)
    return True


def _is_fast_lane_subprocess(kind, action=None):
    return (kind in _FAST_LANE_SUBPROCESS_KINDS) or (action in _FAST_LANE_SUBPROCESS_ACTIONS)


def _is_background_subprocess_kind(kind, action=None):
    if _is_fast_lane_subprocess(kind, action=action):
        return False
    if kind in _INTERACTIVE_SUBPROCESS_KINDS:
        return False
    return (kind in _BACKGROUND_SUBPROCESS_KINDS) or (action in _BACKGROUND_SUBPROCESS_ACTIONS)


async def _run_json_tool(action, payload, timeout=None):
    if not _check_memory_headroom(action, stage="preflight"):
        return None, f"{action} rejected: critical host memory pressure"

    ctx = payload.get("context") if isinstance(payload, dict) else None
    kind = ctx.get("kind") if isinstance(ctx, dict) else None
    is_fast_lane = _is_fast_lane_subprocess(kind, action=action)
    is_background = (not is_fast_lane) and _is_background_subprocess_kind(kind, action=action)

    wait_start = time.monotonic()
    if is_fast_lane:
        async with _get_fast_lane_subprocess_semaphore():
            async with _get_subprocess_semaphore():
                waited = time.monotonic() - wait_start
                if waited > 1.0:
                    _throttled(
                        logging.WARNING,
                        f"sem_wait:{action}:{kind or 'fast'}",
                        "ожидание fast-lane слота action=%s kind=%s wait=%.2fs",
                        action,
                        kind or "-",
                        waited,
                    )
                if not _check_memory_headroom(action, stage="post_sem"):
                    return None, f"{action} rejected: critical host memory pressure"
                return await _run_json_tool_guarded(action, payload, timeout=timeout)

    if is_background:
        async with _get_background_subprocess_semaphore():
            async with _get_subprocess_semaphore():
                waited = time.monotonic() - wait_start
                if waited > 1.0:
                    _throttled(
                        logging.WARNING,
                        f"sem_wait:{action}:{kind or 'bg'}",
                        "ожидание слота подпроцесса action=%s kind=%s wait=%.2fs bg=True",
                        action,
                        kind or "-",
                        waited,
                    )
                if not _check_memory_headroom(action, stage="post_sem"):
                    return None, f"{action} rejected: critical host memory pressure"
                return await _run_json_tool_guarded(action, payload, timeout=timeout)

    async with _get_subprocess_semaphore():
        waited = time.monotonic() - wait_start
        if waited > 1.0:
            _throttled(
                logging.WARNING,
                f"sem_wait:{action}:{kind or 'default'}",
                "ожидание слота подпроцесса action=%s kind=%s wait=%.2fs bg=False",
                action,
                kind or "-",
                waited,
            )
        if not _check_memory_headroom(action, stage="post_sem"):
            return None, f"{action} rejected: critical host memory pressure"
        return await _run_json_tool_guarded(action, payload, timeout=timeout)


async def _run_json_tool_guarded(action, payload, timeout=None):
    try:
        proc = await asyncio.wait_for(
            asyncio.create_subprocess_exec(
                sys.executable,
                "-X",
                "utf8",
                os.path.abspath(__file__),
                action,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                # На POSIX своя группа процессов — единственный способ снять внуков одним
                # сигналом; на Windows этот флаг означает совсем другое (отдельная группа
                # для Ctrl-Break) и не нужен.
                **({} if _IS_WINDOWS else {"start_new_session": True}),
            ),
            timeout=30.0,
        )
    except asyncio.TimeoutError:
        error = f"{action} subprocess spawn timeout after 30.0s"
        _log_tool_failure(action, None, "spawn_timeout", error)
        return None, error
    request_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8", errors="replace")

    # Пайпы дренируем сами, а не через proc.communicate().
    #
    # communicate() накапливает прочитанное в локальной переменной своей корутины,
    # и при отмене по таймауту всё уже прочитанное пропадает вместе с ней: замер
    # показал, что второй communicate() после kill возвращает ПУСТОЙ stderr, то
    # есть журнал убитого ребёнка терялся целиком. А убийство по таймауту — как
    # раз тот случай, который потом и надо разбирать: на какой модели и каком
    # ключе он завис. Читаем в списки снаружи корутины — они переживают отмену.
    stdout_chunks, stderr_lines = [], []

    # Сколько строк журнала ребёнка потеряно на переполнении лимита потока.
    # Копится, а не пишется на месте: см. _read_lines.
    dropped_stderr = [0]

    async def _feed_stdin():
        try:
            proc.stdin.write(request_bytes)
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            # Ребёнок умер, не дочитав задание. Дальше родитель не найдёт JSON и
            # вернёт `... failed with code N`, где про недоставленный промпт нет
            # ничего — а это разные отказы: не дошло задание против «модель не
            # ответила». Размер пишем, сам промпт нет: это текст врача.
            _throttled(
                logging.WARNING,
                f"feed_stdin_failed:{action}",
                "задание не доставлено подпроцессу action=%s pid=%s байт=%d: %s",
                action,
                proc.pid,
                len(request_bytes),
                _describe_exception(exc),
            )
        try:
            proc.stdin.close()
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            # Закрытие пайпа у мёртвого ребёнка — штатный исход и ничего не
            # говорит о причине; отказ записи уже сделан выше.
            _ = exc

    async def _read_chunks(stream, sink):
        while True:
            chunk = await stream.read(8192)
            if not chunk:
                return
            sink.append(chunk)

    async def _read_lines(stream, sink):
        while True:
            try:
                line = await stream.readline()
            except ValueError:
                # Строка длиннее лимита потока (64 КБ): дочитывать её нечем,
                # но и бросать дренаж нельзя — иначе ребёнок встанет на записи.
                #
                # Пишем НЕ здесь: это тело while True, и на одной переполненной
                # строке ветка срабатывает многократно. Строка журнала на каждый
                # оборот залила бы bot.log (ротация 5 МБ) быстрее, чем оператор
                # успел бы его открыть. Копим счётчик, одна сводная запись — в
                # конце обмена.
                dropped_stderr[0] += 1
                continue
            if not line:
                return
            sink.append(line.decode("utf-8", errors="replace").rstrip("\r\n"))

    async def _exchange():
        # Кормить stdin и читать вывод обязательно одновременно: промпт сводки
        # это десятки КБ, и запись в полный пайп ждала бы, пока ребёнок читает.
        await asyncio.gather(
            _feed_stdin(),
            _read_chunks(proc.stdout, stdout_chunks),
            _read_lines(proc.stderr, stderr_lines),
        )
        await proc.wait()

    def _report_dropped_stderr():
        """Сводная запись о потерянных строках журнала ребёнка (см. _read_lines)."""
        if dropped_stderr[0]:
            _throttled(
                logging.WARNING,
                f"stderr_overflow:{action}",
                "журнал подпроцесса потерян частично action=%s pid=%s:"
                " %d строк длиннее лимита потока 64 КБ",
                action,
                proc.pid,
                dropped_stderr[0],
            )

    async def _reap():
        """Добить процесс с внуками, не зависнув на дренаже его пайпов."""
        await _kill_process_tree(proc)
        tail = None
        try:
            _, tail = await asyncio.wait_for(proc.communicate(), timeout=5)
        except (asyncio.TimeoutError, Exception) as exc:
            # Это последний дренаж убитого ребёнка. Молчание здесь означало, что
            # хвост его журнала — самые последние строки перед зависанием, ровно
            # то, что и нужно разбирать, — исчезал, и оператор не знал даже, что
            # чего-то не хватает. Дренаж дальше не идёт, управление то же.
            _throttled(
                logging.WARNING,
                f"reap_drain_failed:{action}",
                "хвост журнала подпроцесса не дочитан action=%s pid=%s: %s",
                action,
                proc.pid,
                _describe_exception(exc),
            )
        if tail:
            stderr_lines.append(tail.decode("utf-8", errors="replace"))
        _relay_child_log(action, "\n".join(stderr_lines))
        _report_dropped_stderr()

    async def _reap_shielded(swallow_cancel=False):
        reap_task = asyncio.create_task(_reap())
        reap_task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        try:
            await asyncio.shield(reap_task)
        except asyncio.CancelledError:
            try:
                await asyncio.wait_for(asyncio.shield(reap_task), timeout=10)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
            if not swallow_cancel:
                raise

    # Дедлайн родителя = бюджет ребёнка + запас на его запуск, см.
    # _SUBPROCESS_STARTUP_SLACK_SECONDS. timeout=None оставляем None: это
    # сознательное «ждать сколько нужно», а не забытый параметр.
    deadline = timeout + _SUBPROCESS_STARTUP_SLACK_SECONDS if timeout else timeout
    try:
        await asyncio.wait_for(_exchange(), timeout=deadline)
    except asyncio.TimeoutError:
        await _reap_shielded(swallow_cancel=False)
        error = f"{action} timeout after {deadline}s (бюджет ребёнка {timeout}s)"
        _log_tool_failure(action, proc.pid, "timeout", error)
        return None, error
    except asyncio.CancelledError:
        await _reap_shielded(swallow_cancel=True)
        raise

    stdout_text = b"".join(stdout_chunks).decode("utf-8", errors="replace")
    stderr_text = "\n".join(stderr_lines).strip()
    _relay_child_log(action, stderr_text)
    _report_dropped_stderr()
    json_line = None
    for line in reversed(stdout_text.splitlines()):
        stripped = line.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            json_line = stripped
            break

    if not json_line:
        details = stderr_text or stdout_text.strip()
        error = details or f"{action} failed with code {proc.returncode}"
        _log_tool_failure(action, proc.pid, "no_json", error)
        return None, error

    try:
        result = json.loads(json_line)
    except json.JSONDecodeError as exc:
        # Саму строку не печатаем: для gemini-text это ответ модели врачу, то есть
        # payload целиком. Длины и позиции ошибки хватает, чтобы отличить обрезанный
        # вывод от постороннего мусора в stdout.
        error = f"{action} invalid output: {exc}"
        _log_tool_failure(action, proc.pid, "bad_json", f"{error} (длина строки {len(json_line)})")
        return None, error

    if not result.get("ok"):
        error = result.get("error") or f"{action} failed"
        _log_tool_failure(action, proc.pid, result.get("reason") or "not_ok", error)
        return None, error
    return result, None


async def create_telegraph_page_async(title, html_content, timeout):
    payload, error = await _run_json_tool(
        "telegraph-page",
        {"title": title, "html": html_content},
        timeout=timeout,
    )
    if error:
        return None, error
    return payload.get("url"), None


def keenable_multi_search_sync(queries, max_results=4, max_fetch=3, timeout=28.0):
    """
    Прямой параллельный поиск Keenable (/v1/search + /v1/fetch) для нативного tool-calling
    внутри текущего LLM-вызова (БЕЗ спавна отдельных подпроцессов и БЕЗ конкуренции за
    глобальный семафор MAX_CONCURRENT_SUBPROCESSES).
    Возвращает (formatted_text, clean_urls).
    """
    import concurrent.futures
    import random
    import config
    import httpx

    raw_keys = getattr(config, "KEENABLE_API_KEYS", None) or ()
    if isinstance(raw_keys, str):
        keenable_keys = [k.strip() for k in raw_keys.split(",") if k.strip()]
    else:
        keenable_keys = [str(k).strip() for k in raw_keys if str(k).strip()]
    if not keenable_keys:
        return "", []

    keenable_mode = str(getattr(config, "KEENABLE_SEARCH_MODE", "pro") or "pro").strip().lower()
    if keenable_mode not in ("pro", "realtime"):
        keenable_mode = "pro"

    if isinstance(queries, str):
        queries = [queries]
    clean_queries = []
    seen_q = set()
    _iso_date_re = re.compile(r"\b(?:19|20)\d{2}[-./](?:0[1-9]|1[0-2])[-./](?:0[1-9]|[12]\d|3[01])\b")
    for raw_q in (queries or ()):
        q = re.sub(r"https?://\S+", " ", str(raw_q or ""))
        q = re.sub(r"\bt\.me/\S+", " ", q, flags=re.IGNORECASE)
        q = re.sub(r"<[a-zA-Z/][^>]*>", " ", q)
        q = re.sub(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b", " ", q)
        q = re.sub(r"(?<!\w)@[A-Za-z0-9_]{4,}", " ", q)
        _dates = []
        def _stash_date(m):
            _dates.append(m.group(0))
            return f"\x00DATE{len(_dates) - 1}\x00"
        q = _iso_date_re.sub(_stash_date, q)
        q = re.sub(r"\+?\d[\d\s\-–—.()]{8,}\d", " ", q)
        for _di, _dv in enumerate(_dates):
            q = q.replace(f"\x00DATE{_di}\x00", _dv)
        q = re.sub(r"\s+", " ", q).strip()[:180]
        if len(q) >= 3 and q.lower() not in seen_q:
            seen_q.add(q.lower())
            clean_queries.append(q)
        if len(clean_queries) >= 3:
            break
    if not clean_queries:
        return "", []

    deadline = time.monotonic() + max(4.0, float(timeout or 28.0))
    _no_info_re = re.compile(r"^\s*NO_RELEVANT_INFO\b", re.IGNORECASE)
    _best_re = re.compile(r"eifu|/ifu|instructions?[-_ ]for[-_ ]use|\.pdf|pubmed|/pmc|cochrane", re.IGNORECASE)
    _xml_break_re = re.compile(r"</?\s*(?:web_search_results|web_grounding|user_dialogue|system|instructions?)\s*>", re.IGNORECASE)
    _cyr_re = re.compile(r"[а-яёА-ЯЁіїєґІЇЄҐ]")
    _lat_tok_re = re.compile(r"[a-zA-Z]{2,}")
    _search_objective = (
        "Peer-reviewed dental/medical evidence (PubMed, PMC, Cochrane, ESE, AAE), official manufacturer "
        "instructions for use (IFU/PDF), technical specs, compatibility tables, and clinical protocols. "
        "Avoid dental clinic ads and SEO landing pages."
    )

    def _norm_u(u):
        return re.sub(r"^https?://(?:www\.)?", "", str(u or "").strip().lower()).split("#", 1)[0].rstrip("/")

    def _parse_keenable_results(raw_list, _wl_mod):
        parsed = []
        seen_u = set()
        for raw in raw_list:
            if not isinstance(raw, dict):
                continue
            url = str(raw.get("url") or "").strip()
            if not url or not _is_valid_http_url(url) or _is_keenable_skipped_url(url):
                continue
            nu = _norm_u(url)
            if nu in seen_u:
                continue
            title = str(raw.get("title") or "").strip()
            snippet = str(raw.get("snippet") or raw.get("content") or raw.get("body") or "").strip()
            if not (title or snippet):
                continue
            txt = f"{title}\n{snippet}" if (title and snippet and title not in snippet) else (snippet or title)
            entry = {"url": url, "title": title, "text": txt, "host": (_wl_mod._host_of(url) if _wl_mod else "")}
            if _wl_mod is not None:
                is_ad, _ad_why = _wl_mod.is_advertising(entry)
                if is_ad:
                    continue
            seen_u.add(nu)
            parsed.append(entry)
        return parsed

    def _single_query(q_str):
        t0 = time.monotonic()
        bypass_cache = False
        try:
            import web_lookup as _wl_c
            bypass_cache = bool(_wl_c.is_fresh_scientific_data_query(q_str))
        except Exception:
            bypass_cache = False
        cache_key = ("keen_tool", q_str.lower(), int(max_results), int(max_fetch))
        if not bypass_cache:
            with _WEB_STATE_LOCK:
                hit = _WEB_SEARCH_CACHE.get(cache_key)
                if hit:
                    _items_hit = hit[1]
                    _f_ok_hit = hit[2] if len(hit) >= 3 else 0
                    _f_req_hit = hit[3] if len(hit) >= 4 else 0
                    _f_no_info_hit = hit[4] if len(hit) >= 5 else 0
                    if not _items_hit:
                        _ttl = _WEB_EMPTY_CACHE_TTL_SECONDS
                    elif _f_req_hit > 0 and _f_ok_hit == 0 and _f_no_info_hit < _f_req_hit:
                        _ttl = _WEB_PARTIAL_CACHE_TTL_SECONDS
                    else:
                        _ttl = _WEB_SEARCH_CACHE_TTL_SECONDS
                    if (time.monotonic() - hit[0]) < _ttl:
                        return q_str, [dict(e) for e in _items_hit], _f_ok_hit, int((time.monotonic() - t0) * 1000), False, _f_req_hit, _f_no_info_hit

        cd_map = _get_keenable_cooldowns_map()
        alive = [k for k in keenable_keys if cd_map.get(_keenable_key_fp(k), 0.0) <= time.time()]
        had_provider_error = False
        had_ad_filtered_empty = False
        had_clean_empty = False
        if not alive:
            had_provider_error = True
        random.shuffle(alive)

        for idx, api_key in enumerate(alive):
            rem = deadline - time.monotonic()
            if rem < 2.0:
                had_provider_error = True
                break
            req_to = max(2.5, (rem * 0.65) if rem >= 8.0 else (rem - 0.5))
            try:
                with httpx.Client(timeout=req_to, trust_env=False) as client:
                    s_resp = client.post(
                        "https://api.keenable.ai/v1/search",
                        headers={"X-API-Key": api_key, "Content-Type": "application/json"},
                        json={
                            "query": q_str,
                            "objective": _search_objective,
                            "max_results": max(1, min(int(max_results or 4), 8)),
                            "mode": keenable_mode,
                        },
                    )
                    if s_resp.status_code != 200:
                        had_provider_error = True
                        if s_resp.status_code in (401, 402, 403, 429) or s_resp.status_code >= 500:
                            cd = 3600.0 if s_resp.status_code == 402 else (1800.0 if s_resp.status_code in (401, 403) else (120.0 if s_resp.status_code == 429 else 45.0))
                            _set_keenable_cooldown(api_key, cd)
                            logger.warning("keenable tool search key #%d HTTP %s (cd %.0fs)", idx + 1, s_resp.status_code, cd)
                            continue
                        return q_str, [], 0, int((time.monotonic() - t0) * 1000), True, 0, 0

                    had_provider_error = False
                    try:
                        import web_lookup as _wl
                    except Exception:
                        _wl = None
                    raw_search_results = s_resp.json().get("results") or []
                    items = _parse_keenable_results(raw_search_results, _wl)
                    effective_q = q_str

                    if not items:
                        # Компактный RU->EN резерв через web_lookup.build_scientific_query для кириллических запросов
                        en_rem = deadline - time.monotonic()
                        if _wl is not None and _cyr_re.search(q_str) and en_rem >= 8.0:
                            try:
                                en_q = (_wl.build_scientific_query(q_str) or "").strip()
                            except Exception as en_b_exc:
                                logger.warning("keenable tool build_scientific_query failed: %s", _describe_exception(en_b_exc))
                                en_q = ""
                            new_lat = {t.lower() for t in _lat_tok_re.findall(en_q)} - {t.lower() for t in _lat_tok_re.findall(q_str)}
                            if en_q and en_q.lower() != q_str.lower() and new_lat and en_q.lower() not in seen_q:
                                try:
                                    en_to = max(2.5, (en_rem * 0.65) if en_rem >= 8.0 else (en_rem - 0.5))
                                    en_resp = client.post(
                                        "https://api.keenable.ai/v1/search",
                                        headers={"X-API-Key": api_key, "Content-Type": "application/json"},
                                        json={
                                            "query": en_q,
                                            "objective": _search_objective,
                                            "max_results": max(1, min(int(max_results or 4), 8)),
                                            "mode": keenable_mode,
                                        },
                                        timeout=en_to,
                                    )
                                    if en_resp.status_code == 200:
                                        en_raw = en_resp.json().get("results") or []
                                        items = _parse_keenable_results(en_raw, _wl)
                                        if items:
                                            effective_q = en_q
                                        elif en_raw:
                                            had_ad_filtered_empty = True
                                    else:
                                        logger.info("keenable tool RU->EN search HTTP %s for %r", en_resp.status_code, en_q[:60])
                                except Exception as en_exc:
                                    logger.info("keenable tool RU->EN search skipped for %r: %s", en_q[:60], _describe_exception(en_exc))

                    if not items:
                        if raw_search_results:
                            had_ad_filtered_empty = True
                        else:
                            had_clean_empty = True
                        break

                    if _wl is not None:
                        items.sort(key=lambda it: (_wl.tier_of(it.get("host") or ""), 0 if _best_re.search(it.get("url") or "") else 1))
                    else:
                        items.sort(key=lambda it: 0 if _best_re.search(it.get("url") or "") else 1)

                    fetched_ok = 0
                    q_fetch_req = 0
                    q_fetch_no_info = 0
                    f_rem = deadline - time.monotonic()
                    f_urls = [it["url"] for it in items[: max(0, int(3 if max_fetch is None else max_fetch))]]
                    if f_urls and f_rem < 3.0:
                        logger.info("keenable tool fetch skipped for %r (low remaining=%.2fs, urls=%d)", effective_q[:60], f_rem, len(f_urls))
                    if f_urls and f_rem >= 3.0:
                        q_fetch_req = len(f_urls)
                        f_prompt = (
                            f"Query: {effective_q}. Extract ALL relevant verbatim clinical facts from this page that help answer "
                            "this query, keeping numbers, units, step-by-step protocols, materials/composition, "
                            "concentrations/dosages/times/torques if mentioned, indications, contraindications, "
                            "clinical outcomes (RR/CI/%), and journal/DOI/year verbatim. "
                            "Do NOT over-summarize into 1-2 lines. Skip only navigation menus, cookie banners, and ads. "
                            "Reply NO_RELEVANT_INFO only if the page is unrelated to the query."
                        )
                        _fetch_keys = [api_key] + [k for k in alive if k != api_key][:1]
                        req_norm_set = {_norm_u(u) for u in f_urls}
                        by_norm = {}
                        matched_no_info = set()
                        unmatched_res = []

                        def _host_of_url(u):
                            if _wl is not None:
                                return _wl._host_of(u)
                            from urllib.parse import urlsplit
                            return (urlsplit(str(u or "")).hostname or "").strip().lower().removeprefix("www.")

                        for _f_idx, _f_key in enumerate(_fetch_keys):
                            _cur_f_rem = deadline - time.monotonic()
                            if _cur_f_rem < (6.0 if _f_idx > 0 else 3.0):
                                break
                            per_to = max(2.5, _cur_f_rem - 0.5)
                            try:
                                if _f_key == api_key:
                                    f_resp = client.post(
                                        "https://api.keenable.ai/v1/fetch",
                                        headers={"X-API-Key": _f_key, "Content-Type": "application/json"},
                                        json={"urls": f_urls, "content": {"max_chars": 6000, "prompt": f_prompt}},
                                        timeout=per_to,
                                    )
                                else:
                                    with httpx.Client(timeout=per_to, trust_env=False) as f_client:
                                        f_resp = f_client.post(
                                            "https://api.keenable.ai/v1/fetch",
                                            headers={"X-API-Key": _f_key, "Content-Type": "application/json"},
                                            json={"urls": f_urls, "content": {"max_chars": 6000, "prompt": f_prompt}},
                                            timeout=per_to,
                                        )
                                if f_resp.status_code != 200:
                                    logger.warning("keenable tool fetch HTTP %s key #%d urls=%d", f_resp.status_code, _f_idx + 1, len(f_urls))
                                    if f_resp.status_code in (401, 402, 403, 429) or f_resp.status_code >= 500:
                                        _fcd = 3600.0 if f_resp.status_code == 402 else (1800.0 if f_resp.status_code in (401, 403) else (120.0 if f_resp.status_code == 429 else 45.0))
                                        _set_keenable_cooldown(_f_key, _fcd)
                                        continue
                                    break
                                raw_fdata = f_resp.json()
                                if isinstance(raw_fdata, list):
                                    raw_fresults = [r for r in raw_fdata if isinstance(r, dict)]
                                elif isinstance(raw_fdata, dict):
                                    if isinstance(raw_fdata.get("results"), list):
                                        raw_fresults = [r for r in raw_fdata["results"] if isinstance(r, dict)]
                                    elif "content" in raw_fdata or "url" in raw_fdata:
                                        raw_fresults = [raw_fdata]
                                    else:
                                        raw_fresults = []
                                else:
                                    raw_fresults = []
                                for fr in raw_fresults:
                                    fu = str(fr.get("url") or "").strip()
                                    ft = str(fr.get("content") or "").strip()
                                    ftitle = str(fr.get("title") or "").strip()
                                    matched_key = None
                                    for cand_field in (fr.get("requested_url"), fr.get("original_url"), fr.get("source_url"), fr.get("input_url"), fu):
                                        ck = _norm_u(cand_field)
                                        if ck and ck in req_norm_set:
                                            matched_key = ck
                                            break
                                    if len(ft) < 160 and _no_info_re.match(ft):
                                        q_fetch_no_info += 1
                                        if matched_key:
                                            matched_no_info.add(matched_key)
                                        continue
                                    if not fu or not _is_valid_http_url(fu) or len(ft) < 100:
                                        continue
                                    fmt = f"{ftitle}\n{ft[:5800]}" if (ftitle and ftitle not in ft[:200]) else ft[:5900]
                                    body_only = ft[:5800]
                                    if matched_key and matched_key not in by_norm:
                                        by_norm[matched_key] = (fmt, body_only)
                                    else:
                                        unmatched_res.append((fu, _host_of_url(fu), (fmt, body_only)))
                                unmatched_req = [u for u in f_urls if _norm_u(u) not in by_norm and _norm_u(u) not in matched_no_info]
                                if unmatched_req and unmatched_res:
                                    req_by_host = {}
                                    for ru in unmatched_req:
                                        req_by_host.setdefault(_base_domain(_host_of_url(ru)), []).append(ru)
                                    res_by_host = {}
                                    for fu, fhost, fpair in unmatched_res:
                                        res_by_host.setdefault(_base_domain(fhost), []).append(fpair)
                                    for h, reqs in req_by_host.items():
                                        ress = res_by_host.get(h) or []
                                        if h and len(reqs) == 1 and len(ress) == 1:
                                            by_norm[_norm_u(reqs[0])] = ress[0]
                                break
                            except Exception as f_exc:
                                logger.info("keenable tool fetch skipped key #%d for %d urls: %s", _f_idx + 1, len(f_urls), _describe_exception(f_exc))
                                continue

                        for it in items:
                            pair = by_norm.get(_norm_u(it["url"]))
                            if pair:
                                nt, body_only = pair
                                cur_txt = it.get("text") or ""
                                if len(nt) > len(cur_txt):
                                    it["text"] = nt
                                    fetched_ok += 1
                                elif body_only[:120].strip().lower() not in cur_txt.lower():
                                    it["text"] = f"[Extracted key facts]\n{body_only}\n\n[Source excerpt]\n{cur_txt}"
                                    fetched_ok += 1

                    out_items = [
                        {"url": it["url"], "title": it.get("title") or "", "text": it["text"][:5900]}
                        for it in items[:3]
                    ]
                    if out_items and not bypass_cache:
                        with _WEB_STATE_LOCK:
                            if len(_WEB_SEARCH_CACHE) >= _WEB_SEARCH_CACHE_MAX_ENTRIES:
                                oldest_k = min(_WEB_SEARCH_CACHE, key=lambda k: _WEB_SEARCH_CACHE[k][0])
                                _WEB_SEARCH_CACHE.pop(oldest_k, None)
                            _WEB_SEARCH_CACHE[cache_key] = (time.monotonic(), [dict(e) for e in out_items], fetched_ok, q_fetch_req, q_fetch_no_info)
                    return q_str, out_items, fetched_ok, int((time.monotonic() - t0) * 1000), False, q_fetch_req, q_fetch_no_info
            except Exception as exc:
                had_provider_error = True
                logger.warning("keenable tool search failed key #%d query=%r: %s", idx + 1, q_str[:60], _describe_exception(exc))
                continue

        # Если все ключи Keenable упали/на кулдауне, фильтрация рекламы опустошила выдачу
        # ИЛИ Keenable вернул чистый HTTP-200 empty (при остатке >= 6.0s) — резервный _web_search_sync (Tavily/DDGS)
        fb_rem = deadline - time.monotonic()
        _min_fb_rem = 3.0 if (had_provider_error or had_ad_filtered_empty) else 6.0
        if (had_provider_error or had_ad_filtered_empty or had_clean_empty) and fb_rem >= _min_fb_rem:
            try:
                fb_res, fb_errs = _web_search_sync(
                    q_str,
                    max_results=max(1, min(int(max_results or 4), 6)),
                    timeout=max(2.5, fb_rem - 0.5),
                    _skip_keenable=True,
                )
                if fb_res:
                    fb_items = []
                    try:
                        import web_lookup as _wl_fb
                    except Exception:
                        _wl_fb = None
                    for r in fb_res[:4]:
                        if isinstance(r, dict) and r.get("url") and r.get("text"):
                            ru = str(r["url"])
                            if not _is_valid_http_url(ru) or _is_keenable_skipped_url(ru):
                                continue
                            rt = str(r["text"])[:4000]
                            rtitle = str(r.get("title") or "")
                            if _wl_fb is not None:
                                is_ad, _ = _wl_fb.is_advertising({"url": ru, "title": rtitle, "text": rt, "host": _wl_fb._host_of(ru)})
                                if is_ad:
                                    continue
                            fb_items.append({"url": ru, "title": rtitle, "text": rt})
                    if fb_items:
                        return q_str, fb_items, 0, int((time.monotonic() - t0) * 1000), False, 0, 0
                if not fb_errs:
                    if not bypass_cache and not had_provider_error:
                        with _WEB_STATE_LOCK:
                            if len(_WEB_SEARCH_CACHE) >= _WEB_SEARCH_CACHE_MAX_ENTRIES:
                                oldest_k = min(_WEB_SEARCH_CACHE, key=lambda k: _WEB_SEARCH_CACHE[k][0])
                                _WEB_SEARCH_CACHE.pop(oldest_k, None)
                            _WEB_SEARCH_CACHE[cache_key] = (time.monotonic(), [], 0, 0, 0)
                    return q_str, [], 0, int((time.monotonic() - t0) * 1000), False, 0, 0
            except Exception as fb_exc:
                logger.warning("keenable tool fallback _web_search_sync failed for %r: %s", q_str[:60], _describe_exception(fb_exc))
        return q_str, [], 0, int((time.monotonic() - t0) * 1000), had_provider_error, 0, 0

    blocks = []
    all_urls = []
    seen_all_urls = set()
    total_fetched = 0
    total_fetch_req = 0
    total_fetch_no_info = 0
    total_errs = 0
    wall_t0 = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(clean_queries)) as pool:
        results = list(pool.map(_single_query, clean_queries))

    try:
        import web_lookup as _wl_san
    except Exception:
        _wl_san = None

    # Дедупликация URL между параллельными запросами: храним лучшую выдержку на каждый URL
    # (предпочитая [Extracted key facts], при равенстве — более длинную), чтобы один PDF не
    # сжигал весь бюджет Turn 2 в 3 копиях.
    best_url_choice = {}
    for q_idx, (q_str, out_items, _f_ok, _ms, _q_err, _f_req, _f_no_info) in enumerate(results):
        for it in out_items:
            nu = _norm_u(it.get("url"))
            txt_c = str(it.get("text") or "")
            score = (1 if txt_c.startswith("[Extracted key facts]") else 0, len(txt_c))
            prev = best_url_choice.get(nu)
            if prev is None or score > prev[0]:
                best_url_choice[nu] = (score, q_idx)

    emitted_urls = set()
    for q_idx, (q_str, out_items, f_ok, _ms, q_err, f_req, f_no_info) in enumerate(results):
        total_fetched += f_ok
        total_fetch_req += f_req
        total_fetch_no_info += f_no_info
        if q_err:
            total_errs += 1
        if not out_items:
            continue
        lines = []
        for it in out_items:
            raw_url = str(it["url"] or "")
            nu = _norm_u(raw_url)
            if nu in emitted_urls or (best_url_choice.get(nu) or (None, q_idx))[1] != q_idx:
                continue
            emitted_urls.add(nu)
            txt = (_wl_san.sanitize_excerpt(it["text"]) if _wl_san is not None else it["text"]).strip()
            txt = _xml_break_re.sub(" ", txt)
            safe_url = _xml_break_re.sub("", raw_url).replace("<", "%3C").replace(">", "%3E").replace("\r", "").replace("\n", "")
            lines.append(f"• URL: {safe_url}\n{txt[:5900]}")
            if nu not in seen_all_urls:
                seen_all_urls.add(nu)
                all_urls.append(safe_url)
        if lines:
            blocks.append(f"=== QUERY: {q_str} ===\n" + "\n".join(lines))

    unavailable = (not blocks) and (total_errs == len(clean_queries))
    logger.info(
        "keenable tool telemetry: queries=%d urls=%d fetch_req=%d fetch_no_info=%d fetched=%d errs=%d unavailable=%d wall_ms=%d",
        len(clean_queries), len(all_urls), total_fetch_req, total_fetch_no_info, total_fetched, total_errs, int(unavailable),
        int((time.monotonic() - wall_t0) * 1000),
    )
    if unavailable:
        return "[SEARCH_UNAVAILABLE]", []
    return "\n\n".join(blocks), all_urls


class TextResponse:
    def __init__(self, text, model=None, grounding_text=""):
        self.text = text
        self.model = model
        self.grounding_text = grounding_text or ""


_GEMINI_MIN_INTERVAL_SECONDS = 3.0
# Страховка от вечного ожидания: без неё timeout=None превращался в
# asyncio.wait_for(..., None), а дочерний процесс может спать до 60 с между
# ретраями на каждой из 4 моделей каскада.
_GEMINI_DEFAULT_TIMEOUT_SECONDS = 480.0

_LAST_GEMINI_CALL_START = 0.0
# Блокировка удерживается только на время расчёта паузы и самого сна, а не на
# время запроса — иначе все LLM-вызовы выстроились бы в один поток.
_GEMINI_PACE_LOCK = None
_GEMINI_PACE_LOCK_OWNED = None
_GEMINI_PACE_LOCK_LOOP = None


def _get_gemini_pace_lock():
    """Возвращает Lock для текущей петли событий, сохраняя совместимость с ручной подменой _GEMINI_PACE_LOCK в тестах."""
    global _GEMINI_PACE_LOCK, _GEMINI_PACE_LOCK_OWNED, _GEMINI_PACE_LOCK_LOOP
    loop = asyncio.get_running_loop()
    if _GEMINI_PACE_LOCK is None or (
        _GEMINI_PACE_LOCK is _GEMINI_PACE_LOCK_OWNED and _GEMINI_PACE_LOCK_LOOP is not loop
    ):
        lock = asyncio.Lock()
        _GEMINI_PACE_LOCK = lock
        _GEMINI_PACE_LOCK_OWNED = lock
        _GEMINI_PACE_LOCK_LOOP = loop
    return _GEMINI_PACE_LOCK


async def _pace_gemini_calls():
    """
    Разносит СТАРТЫ запросов минимум на _GEMINI_MIN_INTERVAL_SECONDS.

    Прежняя версия читала и писала таймстамп без блокировки: N корутин,
    зашедших одновременно, видели одно и то же значение, спали одинаково и
    просыпались вместе — то есть гейт не разносил ничего и стабильно давал
    залп из N параллельных запросов, ловящий 429 и отправляющий ключи
    в пятиминутный cooldown. Под блокировкой каждый следующий ожидающий
    считает паузу уже от обновлённого времени.
    """
    global _LAST_GEMINI_CALL_START
    async with _get_gemini_pace_lock():
        # monotonic, а не time(): интервал не должен ломаться от перевода часов.
        wait = _GEMINI_MIN_INTERVAL_SECONDS - (time.monotonic() - _LAST_GEMINI_CALL_START)
        if wait > 0:
            await asyncio.sleep(wait)
        _LAST_GEMINI_CALL_START = time.monotonic()


SUMMARY_STATUS_TTL_SECONDS = 1800


def _is_summary_status_stale(status, ttl_seconds=SUMMARY_STATUS_TTL_SECONDS):
    if not isinstance(status, dict):
        return True
    utc_str = status.get("utc")
    if not utc_str:
        return False
    try:
        dt = datetime.fromisoformat(utc_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - dt).total_seconds()
        return age > ttl_seconds
    except Exception:
        return False


def _foreign_summary_status(context):
    """
    Отметка ЧУЖОЙ идущей сводки, которую наш вызов вот-вот затрёт.

    Файл статуса один на процесс и одноместный, а пишут в него все: дочерний
    процесс ставит свой kind на каждой попытке, и в конце gemini_client уже
    ВНУТРИ РЕБЁНКА зовёт release_generation_status — тот читает файл, видит там
    запись самого ребёнка (а не отметку дайджеста) и гасит флаг. Итог: дайджест
    считается ещё минуты, а сторож (main.summary_watchdog_task, порог
    GEMINI_GENERATION_TIMEOUT_SECONDS + 600 с) видит active: False и зависание
    сводки больше не поймает — то есть отчёт всему чату врачей теряется молча.

    Ребёнок отличить чужую работу не может: состояние родителя ему неизвестно.
    Поэтому снимок делает родитель и делает его ДО запуска ребёнка.
    """
    try:
        import runtime_guard
        kind = context.get("kind") if isinstance(context, dict) else None
        if kind in runtime_guard.SUMMARY_KINDS:
            return None
        current = runtime_guard.read_summary_status()
        if current.get("active") and current.get("kind") in runtime_guard.SUMMARY_KINDS:
            status_dir = os.path.dirname(getattr(runtime_guard, "SUMMARY_STATUS_PATH", ""))
            if not status_dir or os.path.exists(status_dir):
                if _is_summary_status_stale(current, SUMMARY_STATUS_TTL_SECONDS):
                    logger.info(
                        "чужая отметка сводки протухла (возраст > %s с) kind=%s stage=%s utc=%s; снимок пропущен",
                        SUMMARY_STATUS_TTL_SECONDS, current.get("kind"), current.get("stage"), current.get("utc"),
                    )
                    return None
            return current
    except Exception as exc:
        # Без снимка чужую отметку сводки уже не вернуть: файл одноместный, и
        # ребёнок затрёт её своей записью. Итог отказа ровно тот, который описан
        # выше в докстроке — сторож сводки разоружён, зависший дайджест всего чата
        # врачей теряется молча. Возврат None остаётся, управление не меняем.
        _throttled(
            logging.WARNING,
            "foreign_summary_snapshot_failed",
            "снимок чужой отметки сводки не сделан: %s — зависание дайджеста"
            " на время этого вызова сторож не поймает",
            _describe_exception(exc),
        )
    return None


def _restore_foreign_summary_status(snapshot):
    """
    Вернуть отметку сводки, затёртую нашим вызовом. Правило снятия флага не
    дублируется: оно живёт в runtime_guard.release_generation_status.

    Восстанавливаем только если от сводки в файле ничего не осталось И последним
    писал не наш процесс: свои записи (summarizer, сброс на старте) ставят pid
    родителя, записи подпроцессов — чужой. Проверка pid нужна, чтобы не воскресить
    флаг сводки, которая за время нашего вызова успела нормально закончиться:
    воскрешённую отметку снимать некому, кроме summarizer, и через полчаса сторож
    перезапустил бы процесс впустую.

    utc при записи обновляется (write_summary_status ставит своё), то есть возраст
    отметки сбрасывается на длительность нашего вызова — не больше 120 с при
    пороге сторожа в GEMINI_GENERATION_TIMEOUT_SECONDS + 600 с. Исходное время
    кладём отдельным полем: сторож печатает status целиком, и в журнале остаётся
    настоящий возраст.
    """
    if not snapshot:
        return False
    try:
        import runtime_guard
        status_dir = os.path.dirname(getattr(runtime_guard, "SUMMARY_STATUS_PATH", ""))
        # Проверяем существование каталога статуса (os.path.exists) для совместимости с test_observability.py:
        # если каталог не существует, не отменяем по TTL, чтобы дать упасть write_summary_status
        if not status_dir or os.path.exists(status_dir):
            origin_utc = snapshot.get("restored_from_utc") or snapshot.get("utc")
            age_probe = {**snapshot, "utc": origin_utc} if origin_utc else snapshot
            if _is_summary_status_stale(age_probe, SUMMARY_STATUS_TTL_SECONDS):
                logger.info(
                    "отмена восстановления протухшей отметки сводки (возраст > %s с) kind=%s stage=%s utc=%s",
                    SUMMARY_STATUS_TTL_SECONDS, snapshot.get("kind"), snapshot.get("stage"), origin_utc,
                )
                return False

        current = runtime_guard.read_summary_status()
        if current.get("active") and current.get("kind") in runtime_guard.SUMMARY_KINDS:
            return False
        if current.get("pid") == os.getpid():
            return False
        restored = dict(snapshot)
        restored["restored_from_utc"] = snapshot.get("restored_from_utc") or snapshot.get("utc")
        restored["restored_by"] = "blocking_tools"
        runtime_guard.write_summary_status(restored)
        logger.warning(
            "восстановлена затёртая отметка сводки kind=%s stage=%s utc=%s",
            snapshot.get("kind"), snapshot.get("stage"), snapshot.get("utc"),
        )
        return True
    except Exception as exc:
        # Отметка сводки НЕ восстановлена: сторож сводки с этого момента слеп до
        # конца дайджеста. Успешное восстановление уже пишется строкой выше —
        # молчащим оставался ровно отказ, то есть в журнале был виден только
        # хороший исход. Возврат False сохраняем.
        _throttled(
            logging.WARNING,
            "restore_summary_failed",
            "затёртая отметка сводки НЕ восстановлена kind=%s stage=%s: %s",
            snapshot.get("kind"),
            snapshot.get("stage"),
            _describe_exception(exc),
        )
        return False


# Виды диалоговых и фоновых задач, для которых при отказе/кулдауне всех ключей
# активируется прогрессивный бэкофф: паузы 30с, 60с, 90с (3 последовательных шанса).
EXHAUSTION_RETRY_KINDS = frozenset({
    "assistant",
    "assistant_media",
    "bot_mention_reply",
    "group_ask",
    "group_explainer",
    "group_quiz_gen",
    "group_referee",
    "pm_chat",
    "pm_ping",
    "pm_personalized_outreach",
    "pm_web_lookup",
    "group_web_lookup",
    "daemon_memory",
    "daemon_memory_pm",
    "protocol_extraction",
    "dialogue_fallback",
    "media_fallback",
    "transcription_corrector",
    "poll_content_gen",
    "poll_clinical_review",
    "lifeline_response",
    "clinical_rescue",
    "pm-supplement",
    "media_ebm_fallback",
    "bot_mention_ebm_fallback",
})

# Паузы между 3 шансами при вылете всех ключей/моделей
EXHAUSTION_BACKOFF_DELAYS = (30.0, 60.0, 90.0)


def _is_exhaustion_error(error, payload=None):
    """
    Проверяет, вызвана ли ошибка временным исчерпанием ключей или серверов:
    - 429 / Rate Limit / Quota Exceeded / TPD исчерпан;
    - 503 / Service Unavailable / High Demand (перегрузка серверов);
    - все ключи на кулдауне / каскад исчерпан;
    - таймаут ожидания сервера (504 / timeout).
    """
    if not error and not payload:
        return False
    reason = (payload.get("reason") if isinstance(payload, dict) else "") or ""
    if reason in (
        "cascade_exhausted",
        "all_keys_on_cooldown",
        "all_exhausted",
        "model_overloaded",
    ):
        return True
    err_lower = f"{error or ''} {reason}".lower()
    exhaustion_keywords = (
        "cascade exhausted",
        "all_keys_on_cooldown",
        "all ai attempts exhausted",
        "ни одна модель не ответила",
        "не ответила",
        "остыва",
        "исчерпан",
        "cooldown",
        "rate limit",
        "rate_limit",
        "429",
        "503",
        "504",
        "service unavailable",
        "high demand",
        "overloaded",
        "timed out",
        "timeout",
    )
    return any(kw in err_lower for kw in exhaustion_keywords)


_MIN_RETRY_ATTEMPT_SECONDS = 15.0
_EXHAUSTION_RETRY_DISABLE_TIMEOUT_SECONDS = 180.0


async def generate_gemini_text_async(prompt, context, timeout=None, total_budget=None, deadline_ts=None):
    await _pace_gemini_calls()

    start_mono = time.monotonic()
    effective_timeout = float(timeout) if timeout else _GEMINI_DEFAULT_TIMEOUT_SECONDS

    if deadline_ts is not None:
        overall_deadline = float(deadline_ts)
    elif total_budget is not None:
        overall_deadline = start_mono + float(total_budget)
    else:
        overall_deadline = None

    # Снимок делается ДО запуска ребёнка: после его первой записи чужую отметку
    # от своей уже не отличить, файл одноместный.
    foreign_summary = _foreign_summary_status(context)

    kind = context.get("kind") if isinstance(context, dict) else None
    explicit_retry = context.get("retry_exhausted") if isinstance(context, dict) else None
    should_retry_exhaustion = (
        explicit_retry is True
        or (kind in EXHAUSTION_RETRY_KINDS and explicit_retry is not False)
    ) if isinstance(context, dict) else False

    if not should_retry_exhaustion:
        backoff_delays = ()
    elif (
        overall_deadline is None
        and explicit_retry is not True
        and effective_timeout >= _EXHAUSTION_RETRY_DISABLE_TIMEOUT_SECONDS
    ):
        logger.info(
            "Skipping exhaustion retry backoff for kind=%s (effective_timeout=%.0fs >= %.0fs without explicit total_budget/deadline_ts)",
            kind,
            effective_timeout,
            _EXHAUSTION_RETRY_DISABLE_TIMEOUT_SECONDS,
        )
        backoff_delays = ()
    else:
        backoff_delays = EXHAUSTION_BACKOFF_DELAYS
        if overall_deadline is None and explicit_retry is not True:
            # Short calls (<180s): keep retry behavior intact when fast 429s fail quickly,
            # while bounding worst-case wall time so a slow timeout cannot multiply 4x.
            overall_deadline = start_mono + effective_timeout + sum(backoff_delays)

    try:
        last_error = None
        for chance_idx in range(len(backoff_delays) + 1):
            attempt_timeout = effective_timeout
            if chance_idx > 0:
                delay = backoff_delays[chance_idx - 1]
                if overall_deadline is not None:
                    rem_before = overall_deadline - time.monotonic()
                    min_attempt = min(_MIN_RETRY_ATTEMPT_SECONDS, effective_timeout)
                    chance_total_time = delay + min_attempt
                    if rem_before < chance_total_time:
                        logger.info(
                            "Skipping exhaustion retry chance %d/%d for kind=%s: remaining=%.1fs < required=%.1fs (delay=%.1fs + min_attempt=%.1fs)",
                            chance_idx,
                            len(backoff_delays),
                            kind,
                            max(0.0, rem_before),
                            chance_total_time,
                            delay,
                            min_attempt,
                        )
                        break
                logger.warning(
                    "All AI keys/models exhausted for kind=%s (error: %s). "
                    "Retry chance %d/%d: pausing for %.0fs before retrying...",
                    kind, last_error, chance_idx, len(backoff_delays), delay
                )
                await asyncio.sleep(delay)
                await _pace_gemini_calls()
                if overall_deadline is not None:
                    rem_after = overall_deadline - time.monotonic()
                    if rem_after < 1.0:
                        logger.info(
                            "Stopping exhaustion retry for kind=%s after pause: remaining=%.1fs",
                            kind,
                            max(0.0, rem_after),
                        )
                        break
                    attempt_timeout = min(effective_timeout, rem_after)
            elif overall_deadline is not None:
                rem_init = overall_deadline - time.monotonic()
                if rem_init <= 0:
                    last_error = "total_budget exhausted before attempt"
                    break
                attempt_timeout = min(effective_timeout, rem_init)

            payload, error = await _run_json_tool(
                "gemini-text",
                {"prompt": prompt, "context": context, "timeout": attempt_timeout},
                timeout=attempt_timeout,
            )
            if not error and payload:
                text = payload.get("text")
                if text:
                    if chance_idx > 0:
                        logger.info(
                            "Cascade successfully recovered on retry chance %d (after %.0fs pause) for kind=%s!",
                            chance_idx, backoff_delays[chance_idx - 1], kind
                        )
                    return TextResponse(
                        text,
                        model=payload.get("model"),
                        grounding_text=payload.get("grounding_text") or "",
                    ), None

            last_error = error or (payload.get("error") if isinstance(payload, dict) else None) or "empty response"

            # Если ошибка не связана с вылетом ключей/моделей (например, синтаксис/длина), не ждем впустую
            if not _is_exhaustion_error(last_error, payload):
                logger.warning(
                    "Non-exhaustion failure for kind=%s: %s. Not retrying.",
                    kind, last_error
                )
                return None, last_error

        # Если все 3 дополнительных шанса исчерпаны
        logger.error(
            "All AI attempts exhausted even after %d retry chances (%s backoff) for kind=%s: %s",
            len(backoff_delays), backoff_delays, kind, last_error
        )
        return None, last_error
    finally:
        # Флаг взводит дочерний процесс, снимать его обязан родитель: ребёнок
        # мог не дожить до конца. Раньше здесь стоял безусловный active: False,
        # который гасил отметку дайджеста, если ответ ассистента завершался
        # посреди его генерации, — и зависший дайджест переставал быть виден
        # сторожу. Снимаем только свой флаг.
        #
        # Одной этой охраны мало: она смотрит в файл ПОСЛЕ ребёнка, а ребёнок уже
        # затёр там чужую отметку своей. Поэтому СНАЧАЛА возвращаем то, что было
        # до нас, и только потом зовём охрану — она увидит отметку сводки и сама
        # откажется гасить. В обратном порядке не работает: clear ставит в файл
        # НАШ pid и стирает признак «последним писал подпроцесс», по которому
        # только и отличается затёртая отметка от честно законченной.
        try:
            import runtime_guard
            _restore_foreign_summary_status(foreign_summary)
            runtime_guard.release_generation_status(
                context.get("kind") if isinstance(context, dict) else None
            )
        except Exception as exc:
            # Здесь гасился и отказ записи файла статуса: write_summary_status
            # (runtime_guard.py:120) после пяти ретраев поднимает OSError, и
            # единственным её получателем был этот pass. Незакрытый флаг генерации
            # оставляет сторожу сводки повод перезапустить бота через полчаса
            # впустую, а незакрытый и невидимый — ещё и без объяснения в журнале.
            # finally остаётся finally: отказ уборки не имеет права подменить
            # результат вызова, ради которого врач ждал ответа.
            _throttled(
                logging.WARNING,
                "release_status_failed",
                "флаг генерации не снят kind=%s: %s — сторож сводки может"
                " перезапустить процесс по устаревшей отметке",
                context.get("kind") if isinstance(context, dict) else None,
                _describe_exception(exc),
            )


async def generate_pm_supplement_async(user_question, initial_answer, timeout=160.0):
    """Асинхронный вызов генерации дополнения через изолированный подпроцесс gemini_client."""
    effective_timeout = float(timeout) if timeout else 160.0
    payload, error = await _run_json_tool(
        "pm-supplement",
        {"user_question": user_question, "initial_answer": initial_answer, "timeout": effective_timeout},
        timeout=effective_timeout,
    )
    if error:
        return None, error
    text = payload.get("text")
    if not text:
        return None, "empty supplement text"
    return text, None


def _as_search_entry(item):
    """
    Один результат поиска -> {"text", "url"}, независимо от того, что пришло.

    Зачем нормализация здесь, а не у вызывающего: ребёнок отдаёт структуру, но
    строковая форма из старой версии может ещё приехать (сохранённая нагрузка,
    неперезапущенный процесс на боевой машине). Вызывающий, который потянется за
    entry["url"] у строки, получит TypeError по всему поиску — то есть врач вместо
    ответа со ссылками не получит ничего. Разбор строк не дублируем: регулярки
    живут в web_lookup, иначе две копии разъедутся и разойдутся молча.

    Ключи content/body/href — имена, которыми отдают сами провайдеры (tavily и
    ddgs соответственно): принимаем и их, чтобы результат провайдера, переданный
    как есть, не остался без ссылки.
    """
    if isinstance(item, dict):
        return {
            "text": (item.get("text") or item.get("content") or item.get("body") or "").strip(),
            "url": (item.get("url") or item.get("href") or "").strip(),
            "title": (item.get("title") or "").strip() if isinstance(item.get("title"), str) else "",
        }
    if not isinstance(item, str):
        # Ни структура, ни строка — порченая нагрузка, а не находка: показывать
        # врачу str(None) как выдержку из источника нельзя. Но и молчать нельзя,
        # иначе «поиск нашёл три, показал одну» останется без объяснения.
        _throttled(
            logging.WARNING,
            "search_entry_unknown_type",
            "результат поиска неизвестного вида пропущен: %s",
            type(item).__name__,
        )
        return {"text": "", "url": ""}
    text = item
    parsed = None
    try:
        import web_lookup

        parsed = web_lookup.parse_result(text)
    except Exception as exc:
        # Отказ слоя качества не имеет права похоронить саму находку: выдержка без
        # ссылки — половина ответа, а пустой ответ — ноль.
        _throttled(
            logging.WARNING,
            "search_entry_parse_failed",
            "результат поиска не разобран (%s) — выдержка уйдёт врачу без ссылки",
            _describe_exception(exc),
        )
    if parsed:
        return {"text": parsed["text"], "url": parsed["url"]}
    return {"text": text.strip(), "url": ""}


def _web_cache_key(query, max_results):
    return (re.sub(r"\s+", " ", str(query or "").strip().lower()), int(max_results or 0), id(_run_json_tool))


async def web_search_async(query, max_results, timeout):
    bypass_cache = False
    try:
        import web_lookup as _wl_cache
        bypass_cache = bool(_wl_cache.is_fresh_scientific_data_query(query))
    except Exception:
        bypass_cache = False

    ck = _web_cache_key(query, max_results)
    if not bypass_cache:
        with _WEB_STATE_LOCK:
            hit = _WEB_SEARCH_CACHE.get(ck)
        if hit:
            _ttl = _WEB_SEARCH_CACHE_TTL_SECONDS if (len(hit) >= 3 and hit[2]) else _WEB_SNIPPET_CACHE_TTL_SECONDS
            if (time.monotonic() - hit[0]) < _ttl:
                logger.info("web search: cache hit query=%r results=%d", str(query)[:60], len(hit[1]))
                return [dict(e) for e in hit[1]], None

    payload, error = await _run_json_tool(
        "web-search",
        {"query": query, "max_results": max_results, "timeout": timeout},
        timeout=timeout,
    )
    if error:
        return [], error
    entries = [_as_search_entry(item) for item in (payload.get("results") or [])]
    # Пустышка (ни текста, ни ссылки) врачу не показывается и в счёт находок не
    # идёт: иначе поиск отчитается «нашлось 3», а показать будет нечего.
    cleaned = [entry for entry in entries if entry["text"] or entry["url"]]
    _tel = payload.get("telemetry") if isinstance(payload, dict) else None
    _tel_req = int(_tel.get("fetch_req") or 0) if isinstance(_tel, dict) else 0
    _tel_ok = int(_tel.get("fetch_ok") or 0) if isinstance(_tel, dict) else 0
    _has_full_fetch = bool(
        not isinstance(_tel, dict)
        or _tel.get("provider") != "keenable"
        or (_tel_req > 0 and _tel_ok >= _tel_req)
    )
    if cleaned and not bypass_cache:
        with _WEB_STATE_LOCK:
            if len(_WEB_SEARCH_CACHE) >= _WEB_SEARCH_CACHE_MAX_ENTRIES:
                oldest_key = min(_WEB_SEARCH_CACHE, key=lambda k: _WEB_SEARCH_CACHE[k][0])
                _WEB_SEARCH_CACHE.pop(oldest_key, None)
            _WEB_SEARCH_CACHE[ck] = (time.monotonic(), [dict(e) for e in cleaned], _has_full_fetch)
    return cleaned, None


_GROUNDING_PARENT_COOLDOWN_SECONDS = 1800.0
_GROUNDING_COOLDOWN_UNTIL = 0.0
_GROUNDING_COOLDOWN_LAST_LOGGED_UNTIL = 0.0


def _is_grounding_quota_error(error_text) -> bool:
    low = str(error_text or "").lower()
    return any(
        tok in low
        for tok in ("429", "quota_exhausted", "resource_exhausted", "quota", "rate limit", "rate_limit", "all_keys_cooling")
    )


async def google_grounding_async(query, timeout=180.0):
    """
    Выполняет Google Search Grounding через изолированный подпроцесс.
    При 429/quota ставит родительский circuit-breaker на 30 минут, чтобы не тратить 55с на заведомо мёртвый вызов.
    Возвращает (result_dict, error).
    """
    global _GROUNDING_COOLDOWN_UNTIL, _GROUNDING_COOLDOWN_LAST_LOGGED_UNTIL
    now_mono = time.monotonic()
    if now_mono < _GROUNDING_COOLDOWN_UNTIL:
        if _GROUNDING_COOLDOWN_LAST_LOGGED_UNTIL != _GROUNDING_COOLDOWN_UNTIL:
            _GROUNDING_COOLDOWN_LAST_LOGGED_UNTIL = _GROUNDING_COOLDOWN_UNTIL
            rem = int(max(1.0, _GROUNDING_COOLDOWN_UNTIL - now_mono))
            logger.warning(
                "Skipping google-grounding subprocess for %ds due to active parent 429/quota cooldown.",
                rem,
            )
        return None, "google_grounding_cooldown_429"

    payload, error = await _run_json_tool(
        "google-grounding",
        {"query": query, "timeout": timeout},
        timeout=timeout,
    )
    if error:
        if _is_grounding_quota_error(error):
            _GROUNDING_COOLDOWN_UNTIL = time.monotonic() + _GROUNDING_PARENT_COOLDOWN_SECONDS
            _GROUNDING_COOLDOWN_LAST_LOGGED_UNTIL = _GROUNDING_COOLDOWN_UNTIL
            logger.warning(
                "google-grounding hit 429/quota error; skipping subprocesses for %.0fs: %s",
                _GROUNDING_PARENT_COOLDOWN_SECONDS,
                _redact(str(error))[:_ERROR_TEXT_LIMIT],
            )
        return None, error
    return payload.get("result"), None


def _remove_converted_wav(file_path):
    """
    Снести ffmpeg-конвертат, который ребёнок не успел убрать за собой.

    Убитый по таймауту процесс до своей уборки не доходит (TerminateProcess не
    даёт выполнить finally), и конвертат остаётся лежать рядом с исходником
    навсегда: минута голосового — около 2 МБ. Имя задаётся в
    gemini_client.convert_to_wav; правило продублировано здесь осознанно, потому
    что убрать может только тот, кто пережил убийство, — то есть родитель.

    Убирается ЛЮБОЕ расширение конвертата, а не только .wav. Замер 29 июля 2026:
    convert_to_wav умеет писать ДВА файла — `_converted.ogg` (перекодирование
    входа больше 24 МБ, gemini_client.py:977) и `_converted.wav` (крайний случай,
    :983), — а здесь убирался ровно один из двух. Положены оба, после уборки
    `.ogg` остался: утечка 2.0 МБ на случай. Путь `.ogg` берут именно диктовки и
    записи лекций (голосовое Telegram упирается в потолок 24 МБ на 106-й
    минуте), то есть самые долгие расшифровки — те, которые таймаут и убивает.
    Последствие для врача: temp_media копит конвертаты, а на полном диске бот
    перестаёт скачивать медиа вообще — ни расшифровки голосового, ни разбора
    снимка, и в журнале ни одной причины.
    """
    # ДОЛГ P3 внутр: стем `_converted` остался литералом в двух модулях сразу —
    #   здесь и в gemini_client.convert_to_wav -> если ребёнок начнёт писать
    #   конвертат в свой каталог или под другим стемом, родитель снова не уберёт
    #   ничего и утечка вернётся молча; свести в одно место можно только правкой
    #   gemini_client (не мой файл), поэтому здесь охвачено расширение, а не имя.
    if not file_path:
        return
    base, _ext = os.path.splitext(file_path)
    prefix = os.path.basename(base) + "_converted."
    folder = os.path.dirname(base) or "."
    try:
        leftovers = sorted(os.path.join(folder, name) for name in os.listdir(folder)
                           if name.startswith(prefix))
    except (FileNotFoundError, NotADirectoryError):
        # Каталога нет — значит и конвертата в нём нет: течь нечему, и молчание
        # здесь не заглушённый отказ, а отсутствие работы.
        return
    except OSError as exc:
        # А вот отказ ЧТЕНИЯ каталога прячет утечку: конвертат может лежать, и мы
        # об этом не узнаем. Такое молчание и заканчивается полным диском без
        # причины в журнале.
        _throttled(
            logging.WARNING,
            "converted_wav_not_removed",
            "каталог конвертатов не прочитан folder=%s: %s — конвертат мог"
            " остаться и место не освободится",
            folder,
            _describe_exception(exc),
        )
        return
    for wav_path in leftovers:
        try:
            os.remove(wav_path)
        except OSError as exc:
            # Утечка диска, а не отказ распознавания: минута голосового — около
            # 2 МБ конвертата, и невывезенный остаётся лежать навсегда. Молча это
            # заканчивается заполненным диском, у которого в журнале нет ни одной
            # причины. Путь печатать можно: имя файла — не содержимое голосового.
            _throttled(
                logging.WARNING,
                "converted_wav_not_removed",
                "конвертат голосового не удалён path=%s: %s",
                wav_path,
                _describe_exception(exc),
            )


async def transcribe_audio_async(file_path, timeout):
    payload, error = await _run_json_tool(
        "whisper-transcribe",
        # Бюджет уходит и в payload: ребёнок раскладывает его по попыткам ключей,
        # иначе перебор складывался в 222 с против 70 с родительского дедлайна.
        {"file_path": file_path, "timeout": timeout},
        timeout=timeout,
    )
    if error:
        try:
            await asyncio.wait_for(asyncio.to_thread(_remove_converted_wav, file_path), timeout=10.0)
        except Exception as cleanup_exc:
            logger.warning("Async converted wav cleanup skipped (%s): %s", type(cleanup_exc).__name__, cleanup_exc)
        return None, error
    return payload.get("text"), None


# Клинические термины и опечатки распознавания Whisper
DENTAL_TERM_REPLACEMENTS = [
    # Бренды и материалы
    (r"\b(?:оптибонд\s+фл|опти\s+бонд\s+фл|optibond\s+fl)\b", "OptiBond FL"),
    (r"\b(?:аш\s+плюс|ан\s+плюс|ah\s+plus)\b", "AH Plus"),
    (r"\b(?:биорут|био\s+рут|bioroot(?:\s+rcs)?)\b", "BioRoot"),
    (r"\b(?:протейпер|про\s+тейпер|протэйпер|protaper)\b", "ProTaper"),
    (r"\b(?:реципрок|реци\s+прок|reciproc)\b", "Reciproc"),

    # Раббердам / коффердам
    (r"\b(?:рубер\s+дам|руббер\s+дам|рабер\s+дам|раббер\s+дам|робер\s+дам)\b", "раббердам"),
    (r"\b(?:рубер\s+дама|руббер\s+дама|рабер\s+дама|раббер\s+дама)\b", "раббердама"),
    (r"\b(?:рубер\s+дамом|руббер\s+дамом|рабер\s+дамом|раббер\s+дамом)\b", "раббердамом"),
    (r"\b(?:рубер\s+даме|руббер\s+даме|рабер\s+даме|раббер\s+даме)\b", "раббердаме"),
    (r"\b(?:рубер\s+даму|руббер\s+даму|рабер\s+даму|раббер\s+даму)\b", "раббердаму"),
    (r"\b(?:коффер\s+дам|кофер\s+дам|кафер\s+дам|кофердам|кафердам)\b", "коффердам"),
    (r"\b(?:коффер\s+дама|кофер\s+дама|кафер\s+дама|кофердама|кафердама)\b", "коффердама"),
    (r"\b(?:коффер\s+дамом|кофер\s+дамом|кафер\s+дамом|кофердамом|кафердамом)\b", "коффердамом"),
    (r"\b(?:коффер\s+даме|кофер\s+даме|кафер\s+даме|кофердаме|кафердаме)\b", "коффердаме"),
    (r"\b(?:коффер\s+даму|кофер\s+даму|кафер\s+даму|кофердаму|кафердаму)\b", "коффердаму"),

    # Гипохлорит натрия и клинический жаргон
    (r"\b((?:промыли|промыл|промыла|промывать|мыли|мыл|мыла|ирригация|ирригации|обработали|обработал|обработала|активация|активации|экспозиция|экспозиции)\s+)хлоркой\b", r"\1гипохлоритом натрия"),
    (r"\b((?:промыли|промыл|промыла|промывать|мыли|мыл|мыла|ирригация|ирригации|обработали|обработал|обработала|активация|активации|экспозиция|экспозиции)\s+)хлорку\b", r"\1гипохлорит натрия"),
    (r"\b((?:активация|активации|экспозиция|экспозиции|раствор|раствора|раствором)\s+)хлорки\b", r"\1гипохлорита натрия"),
    (r"\bхлорк(?:ой|а|у)\s+(0\.5%|1%|2%|3%|5%|5\.25%)\b", r"гипохлорит натрия \1"),
    (r"\b(?:гипохлорид\s+натрия|гипахлорит\s+натрия)\b", "гипохлорит натрия"),
    (r"\b(?:гипохлорида\s+натрия|гипахлорита\s+натрия)\b", "гипохлорита натрия"),
    (r"\b(?:гипохлоридом\s+натрия|гипахлоритом\s+натрия)\b", "гипохлоритом натрия"),
    (r"\b(?:гипохлориде\s+натрия|гипахлорите\s+натрия)\b", "гипохлорите натрия"),
    (r"\b(?:гипохлориду\s+натрия|гипахлориту\s+натрия)\b", "гипохлориту натрия"),
    (r"\b(?:гипохлорид|гипахлорит)\b", "гипохлорит натрия"),
    (r"\b(?:гипохлорида|гипахлорита)\b", "гипохлорита натрия"),
    (r"\b(?:гипохлоридом|гипахлоритом)\b", "гипохлоритом натрия"),
    (r"\b(?:гипохлориде|гипахлорите)\b", "гипохлорите натрия"),
    (r"\b(?:гипохлориду|гипахлориту)\b", "гипохлориту натрия"),

    # Мета-анализ, Метапаста, Метапекс (до МТА!)
    (r"\bмета[\s-]?анализ[а-яё]*\b", "мета-анализ"),
    (r"\bмета[\s-]?паст[а-яё]*\b", "Метапаста"),
    (r"\bмета[\s-]?пекс[а-яё]*\b", "Метапекс"),

    # МТА и биокерамика
    (r"\b(?:м[\s\.-]*т[\s\.-]*а|эм[\s-]т[эе][\s-]а)\b", "МТА"),

    # Депофорез
    (r"\b(?:де\s*по\s*форез|депо\s*форез|дэпофорез)\b", "депофорез"),
    (r"\b(?:де\s*по\s*фореза|депо\s*фореза|дэпофореза)\b", "депофореза"),
    (r"\b(?:де\s*по\s*форезом|депо\s*форезом|дэпофорезом)\b", "депофорезом"),
    (r"\b(?:де\s*по\s*форезе|депо\s*форезе|дэпофорезе)\b", "депофорезе"),
    (r"\b(?:де\s*по\s*форезу|депо\s*форезу|дэпофорезу)\b", "депофорезу"),

    # Эндочак
    (r"\b(?:эндо\s*чак|энда\s*чак|эндо-чак)\b", "эндочак"),
    (r"\b(?:эндо\s*чака|энда\s*чака|эндо-чака)\b", "эндочака"),
    (r"\b(?:эндо\s*чаком|энда\s*чаком|эндо-чаком)\b", "эндочаком"),
    (r"\b(?:эндо\s*чаке|энда\s*чаке|эндо-чаке)\b", "эндочаке"),

    # Эндодонтические инструменты: К-файл, H-файл, C-Pilot
    (r"\b(?:[kк][\s-]файл)\b", "К-файл"),
    (r"\b(?:[kк][\s-]файла)\b", "К-файла"),
    (r"\b(?:[kк][\s-]файлу)\b", "К-файлу"),
    (r"\b(?:[kк][\s-]файлом)\b", "К-файлом"),
    (r"\b(?:[kк][\s-]файле)\b", "К-файле"),
    (r"\b(?:[kк][\s-]файлы)\b", "К-файлы"),
    (r"\b(?:[kк][\s-]файлов)\b", "К-файлов"),
    (r"\b(?:[kк][\s-]файлам)\b", "К-файлам"),
    (r"\b(?:[kк][\s-]файлами)\b", "К-файлами"),
    (r"\b(?:[kк][\s-]файлах)\b", "К-файлах"),

    (r"\b(?:[hнх][\s-]файл|эйч[\s-]файл)\b", "H-файл"),
    (r"\b(?:[hнх][\s-]файла|эйч[\s-]файла)\b", "H-файла"),
    (r"\b(?:[hнх][\s-]файлу|эйч[\s-]файлу)\b", "H-файлу"),
    (r"\b(?:[hнх][\s-]файлом|эйч[\s-]файлом)\b", "H-файлом"),
    (r"\b(?:[hнх][\s-]файле|эйч[\s-]файле)\b", "H-файле"),
    (r"\b(?:[hнх][\s-]файлы|эйч[\s-]файлы)\b", "H-файлы"),
    (r"\b(?:[hнх][\s-]файлов|эйч[\s-]файлов)\b", "H-файлов"),
    (r"\b(?:[hнх][\s-]файлам|эйч[\s-]файлам)\b", "H-файлам"),
    (r"\b(?:[hнх][\s-]файлами|эйч[\s-]файлами)\b", "H-файлами"),
    (r"\b(?:[hнх][\s-]файлах|эйч[\s-]файлах)\b", "H-файлах"),

    (r"\b(?:c[\s-]pilot|си[\s-]пилот|с[\s-]пилот)\b", "C-Pilot"),
    (r"\b(?:c[\s-]pilots|си[\s-]пилоты|с[\s-]пилоты)\b", "C-Pilot"),

    # Силер (герметик), гуттаперча, байпас, пафф
    (r"\bсиллер\b", "силер"),
    (r"\bсиллера\b", "силера"),
    (r"\bсиллеру\b", "силеру"),
    (r"\bсиллером\b", "силером"),
    (r"\bсиллере\b", "силере"),
    (r"\bсиллеры\b", "силеры"),
    (r"\bсиллеров\b", "силеров"),
    (r"\bсиллерами\b", "силерами"),
    (r"\bсиллерах\b", "силерах"),

    (r"\b(?:гута\s+перч|гутта\s+перч|гутаперч)([а-яё]*)\b", r"гуттаперч\1"),

    (r"\b(?:бай\s*о\s*пас|био\s*пас|бай\s+пас|бай-пас|байпасс)\b", "байпас"),
    (r"\b(?:бай\s*о\s*паса|био\s*паса|бай\s+паса|бай-паса|байпасса)\b", "байпаса"),
    (r"\b(?:бай\s*о\s*пасу|био\s*пасу|бай\s+пасу|бай-пасу|байпассу)\b", "байпасу"),
    (r"\b(?:бай\s*о\s*пасом|био\s*пасом|бай\s+пасом|бай-пасом|байпассом)\b", "байпасом"),
    (r"\b(?:бай\s*о\s*пасе|био\s*пасе|бай\s+пасе|бай-пасе|байпассе)\b", "байпасе"),

    (r"\b(?:про\s*рут|прорут|proroot)(?:\s+мта|\s+mta)?\b", "ProRoot MTA"),
    (r"\b(?:верти\s*преп|vertiprep|вертикальн\w*\s+препарирован\w*)\b", "вертипреп"),

    (r"\b(?:паф|пуфф)\s+силера\b", "пафф силера"),
    (r"\b(?:паф|пуфф)\s+силлера\b", "пафф силера"),
    (r"\bпафф\s+силлера\b", "пафф силера"),

    # Оборудование и инструменты
    (r"\b(?:эндомотор|эндамотор|эндо\s+мотор)\b", "эндомотор"),
    (r"\b(?:эндомотора|эндамотора|эндо\s+мотора)\b", "эндомотора"),
    (r"\b(?:эндомотором|эндамотором|эндо\s+мотором)\b", "эндомотором"),
    (r"\b(?:эндомоторе|эндамоторе|эндо\s+моторе)\b", "эндомоторе"),
    (r"\b(?:эндомотору|эндамотору|эндо\s+мотору)\b", "эндомотору"),

    (r"\b(?:апекслокатор|апекслокатер|апекс\s+локатор|апекс-локатор)\b", "апекслокатор"),
    (r"\b(?:апекслокатора|апекс\s+локатора)\b", "апекслокатора"),
    (r"\b(?:апекслокатором|апекс\s+локатором)\b", "апекслокатором"),
    (r"\b(?:апекслокаторе|апекс\s+локаторе)\b", "апекслокаторе"),
    (r"\b(?:апекслокатору|апекс\s+локатору)\b", "апекслокатору"),

    (r"\b(?:эодм|эод\s+м|э\s+о\s+д\s+м|эод-м)\b", "ЭОДМ"),

    (r"\b(?:биопленка|био\s+пленка|биоплёнка|био\s+плёнка)\b", "биопленка"),
    (r"\b(?:биопленки|био\s+пленки|биоплёнки|био\s+плёнки)\b", "биопленки"),
    (r"\b(?:биопленку|био\s+пленку|биоплёнку|био\s+плёнку)\b", "биопленку"),
    (r"\b(?:биопленкой|био\s+пленкой|биоплёнкой|био\s+плёнкой)\b", "биопленкой"),
    (r"\b(?:биопленке|био\s+пленке|биоплёнке|био\s+плёнке)\b", "биопленке"),

    # Препараты и материалы
    (r"\b(?:хлор\s+гексидин|хлоргексидит)\b", "хлоргексидин"),
    (r"\b(?:хлор\s+гексидина|хлоргексидита)\b", "хлоргексидина"),
    (r"\b(?:хлор\s+гексидином|хлоргексидитом)\b", "хлоргексидином"),
    (r"\b(?:э\s+д\s+т\s+а|едта|e\.d\.t\.a\.)\b", "ЭДТА"),
    (r"\b(?:е\s+макс|е\.макс|e\s+max)\b", "E.max"),
    (r"\b(?:кэд\s+кам|cad\s+cam)\b", "CAD/CAM"),
    (r"\b(?:кала\s+септ)\b", "Каласепт"),
    (r"\b(?:ультра\s+кал|ультракал)\b", "UltraCal"),
    (r"\b(?:вита\s+пекс|витапекс)\b", "Витапекс"),
    (r"\b(?:био\s+дентин|biodentine)\b", "Biodentine"),
    (r"\b(?:слюна\s+отсос|слюно\s+отсос)\b", "слюноотсос"),
    (r"\b(?:слюна\s+отсоса|слюно\s+отсоса)\b", "слюноотсоса"),
    (r"\b(?:слюна\s+отсосом|слюно\s+отсосом)\b", "слюноотсосом"),
    (r"\b(?:ультра\s+каин)\b", "ультракаин"),
    (r"\b(?:арти\s+каин|артикоин)\b", "артикаин"),
    (r"\b(?:сканданест|скандо\s+нест)\b", "Скандонест"),
    (r"\b(?:байт\s+рекорд)\b", "байтрекорд"),
    (r"\b(?:ти\s+база|ти\s+баз)\b", "Ti-Base"),
    (r"\b(?:скан\s+боди)\b", "скан-боди"),
    (r"\b(?:глайд\s+пас)\b", "глайд-пас"),
    (r"\b(?:м\s+б\s+2|м\s+в\s+2)\b", "MB2"),

    # Другие частые стоматологические искажения
    (r"\b(?:верти\s+преп|вертипреп)\b", "вертипреп"),
    (r"\b(?:бэо\s+пт|б\s+о\s+п\s+т|бопт)\b", "BOPT"),
    (r"\b(?:холодов(?:ой|ый)\s+тест|холодов(?:ая|ой)\s+реакци[яи])\b", "холодовая проба"),
    (r"\b(?:холодов(?:ого|ому)\s+тест[ау]|холодов(?:ую|ой)\s+реакци[юи])\b", "холодовую пробу"),
]

# Карта числительных зубов (FDI) после слова зуб / зуба / зубе и т.д.
_TOOTH_NUM_MAP = {
    "один один": "11", "один два": "12", "один три": "13", "один четыре": "14",
    "один пять": "15", "один шесть": "16", "один семь": "17", "один восемь": "18",
    "два один": "21", "два два": "22", "два три": "23", "два четыре": "24",
    "два пять": "25", "два шесть": "26", "два семь": "27", "два восемь": "28",
    "три один": "31", "три два": "32", "три три": "33", "три четыре": "34",
    "три пять": "35", "три шесть": "36", "три семь": "37", "три восемь": "38",
    "четыре один": "41", "четыре два": "42", "четыре три": "43", "четыре четыре": "44",
    "четыре пять": "45", "четыре шесть": "46", "четыре семь": "47", "четыре восемь": "48",

    "пять один": "51", "пять два": "52", "пять три": "53", "пять четыре": "54", "пять пять": "55",
    "шесть один": "61", "шесть два": "62", "шесть три": "63", "шесть четыре": "64", "шесть пять": "65",
    "семь один": "71", "семь два": "72", "семь три": "73", "семь четыре": "74", "семь пять": "75",
    "восемь один": "81", "восемь два": "82", "восемь три": "83", "восемь четыре": "84", "восемь пять": "85",

    "одиннадцать": "11", "двенадцать": "12", "тринадцать": "13", "четырнадцать": "14",
    "пятнадцать": "15", "шестнадцать": "16", "семнадцать": "17", "восемнадцать": "18",
    "двадцать один": "21", "двадцать два": "22", "двадцать три": "23", "двадцать четыре": "24",
    "двадцать пять": "25", "двадцать шесть": "26", "двадцать семь": "27", "двадцать восемь": "28",
    "тридцать один": "31", "тридцать два": "32", "тридцать три": "33", "тридцать четыре": "34",
    "тридцать пять": "35", "тридцать шесть": "36", "тридцать семь": "37", "тридцать восемь": "38",
    "сорок один": "41", "сорок два": "42", "сорок три": "43", "сорок четыре": "44",
    "сорок пять": "45", "сорок шесть": "46", "сорок семь": "47", "сорок восемь": "48",

    "пятьдесят один": "51", "пятьдесят два": "52", "пятьдесят три": "53", "пятьдесят четыре": "54", "пятьдесят пять": "55",
    "шестьдесят один": "61", "шестьдесят два": "62", "шестьдесят три": "63", "шестьдесят четыре": "64", "шестьдесят пять": "65",
    "семьдесят один": "71", "семьдесят два": "72", "семьдесят три": "73", "семьдесят четыре": "74", "семьдесят пять": "75",
    "восемьдесят один": "81", "восемьдесят два": "82", "восемьдесят три": "83", "восемьдесят четыре": "84", "восемьдесят пять": "85",

    # Порядковые
    "сорок шестого": "46", "сорок седьмого": "47", "сорок восьмого": "48",
    "тридцать шестого": "36", "тридцать седьмого": "37", "тридцать восьмого": "38",
    "двадцать шестого": "26", "двадцать седьмого": "27", "двадцать восьмого": "28",
    "шестнадцатого": "16", "семнадцатого": "17", "восемнадцатого": "18",
    "сорок шестой": "46", "сорок седьмой": "47", "сорок восьмой": "48",
    "тридцать шестой": "36", "тридцать седьмой": "37", "шестнадцатый": "16",

    "пятьдесят первого": "51", "пятьдесят второго": "52", "пятьдесят третьего": "53", "пятьдесят четвертого": "54", "пятьдесят четвёртого": "54", "пятьдесят пятого": "55",
    "шестьдесят первого": "61", "шестьдесят второго": "62", "шестьдесят третьего": "63", "шестьдесят четвертого": "64", "шестьдесят четвёртого": "64", "шестьдесят пятого": "65",
    "семьдесят первого": "71", "семьдесят второго": "72", "семьдесят третьего": "73", "семьдесят четвертого": "74", "семьдесят четвёртого": "74", "семьдесят пятого": "75",
    "восемьдесят первого": "81", "восемьдесят второго": "82", "восемьдесят третьего": "83", "восемьдесят четвертого": "84", "восемьдесят четвёртого": "84", "восемьдесят пятого": "85",
    "пятьдесят первый": "51", "пятьдесят второй": "52", "пятьдесят третий": "53", "пятьдесят четвертый": "54", "пятьдесят четвёртый": "54", "пятьдесят пятый": "55",
    "шестьдесят первый": "61", "шестьдесят второй": "62", "шестьдесят третий": "63", "шестьдесят четвертый": "64", "шестьдесят четвёртый": "64", "шестьдесят пятый": "65",
    "семьдесят первый": "71", "семьдесят второй": "72", "семьдесят третий": "73", "семьдесят четвертый": "74", "семьдесят четвёртый": "74", "семьдесят пятый": "75",
    "восемьдесят первый": "81", "восемьдесят второй": "82", "восемьдесят третий": "83", "восемьдесят четвертый": "84", "восемьдесят четвёртый": "84", "восемьдесят пятый": "85",
}

_SORTED_TOOTH_KEYS = sorted(_TOOTH_NUM_MAP.keys(), key=lambda x: len(x), reverse=True)

_FORMULA_REPLACEMENTS = [
    (r"\b(?:один\s+к\s+ста\s+тысячам|один\s+к\s+ста\s+тысяч|1\s+к\s+100\s+тысячам)\b", "1:100 000"),
    (r"\b(?:один\s+к\s+двумстам\s+тысячам|один\s+к\s+двумстам\s+тысяч|1\s+к\s+200\s+тысячам)\b", "1:200 000"),
    (r"\b(?:один\s+к\s+пятидесяти\s+тысячам|1\s+к\s+50\s+тысячам)\b", "1:50 000"),

    (r"\b(?:пять\s+и\s+двадцать\s+пять\s+сотых|пять\s+целых\s+двадцать\s+пять\s+сотых)\s+процента\b", "5.25%"),
    (r"\b(?:ноль\s+целых\s+пять\s+десятых|ноль\s+пять)\s+процента\b", "0.5%"),
    (r"\b(?:один|одна\s+целая)\s+процент[а-яё]*\b", "1%"),
    (r"\bдва\s+процента\b", "2%"),
    (r"\bтри\s+процента\b", "3%"),
    (r"\bчетыре\s+процента\b", "4%"),
    (r"\bпять\s+процентов\b", "5%"),
    (r"\bдесять\s+процентов\b", "10%"),
]


_DIGIT_WORDS = {
    "один": "1", "два": "2", "три": "3", "четыре": "4",
    "пять": "5", "шесть": "6", "семь": "7", "восемь": "8"
}
_QUADRANT_WORDS = {
    "один": "1", "два": "2", "три": "3", "четыре": "4",
    "пять": "5", "шесть": "6", "семь": "7", "восемь": "8"
}


def normalize_dental_transcription(text: str) -> str:
    """
    Детерминированная нормализация стоматологических терминов, опечаток Whisper,
    формул зубов FDI и концентраций препаратов.
    Работает мгновенно (0 мс), не требует сети/LLM.
    """
    if not text or len(text.strip()) < 3:
        return text

    res = text

    # 1. Замена клинических терминов и материалов
    for pattern, repl in DENTAL_TERM_REPLACEMENTS:
        res = re.sub(pattern, repl, res, flags=re.IGNORECASE)

    # 2. Формулы и концентрации
    for pattern, repl in _FORMULA_REPLACEMENTS:
        res = re.sub(pattern, repl, res, flags=re.IGNORECASE)

    # 3. Номера зубов FDI в числовой форме: "зуб 3.6", "зуб 3,6", "зуб 5.4", "зуб 6,1" -> "зуб 36", "зуб 54"
    # Постоянный прикус: квадранты 1-4, зубы 1-8. Временный прикус (молочные): квадранты 5-8, зубы 1-5.
    res = re.sub(
        r"\b(зуб[а-яё]*|в\s+области)\s+(?:([1-4])\s*(?:[\.,]|точка)\s*([1-8])|([5-8])\s*(?:[\.,]|точка)\s*([1-5]))\b",
        lambda m: f"{m.group(1)} {m.group(2) or m.group(4)}{m.group(3) or m.group(5)}",
        res,
        flags=re.IGNORECASE,
    )

    # 4. Словесные числительные со словом "точка": "зуб три точка шесть" -> "зуб 36", "зуб пять точка четыре" -> "зуб 54"
    def _sub_tooth_dot_words(m):
        prefix = m.group(1)
        q = _QUADRANT_WORDS.get(m.group(2).lower(), "")
        t = _DIGIT_WORDS.get(m.group(3).lower(), "")
        if q and t:
            if q in ("1", "2", "3", "4") and int(t) in range(1, 9):
                return f"{prefix} {q}{t}"
            if q in ("5", "6", "7", "8") and int(t) in range(1, 6):
                return f"{prefix} {q}{t}"
        return m.group(0)

    res = re.sub(
        r"\b(зуб[а-яё]*|в\s+области)\s+(один|два|три|четыре|пять|шесть|семь|восемь)\s+точка\s+(один|два|три|четыре|пять|шесть|семь|восемь)\b",
        _sub_tooth_dot_words,
        res,
        flags=re.IGNORECASE,
    )

    # 5. Номера зубов после слова "зуб" / "зуба" / "зубе" / "зубом" / "области"
    tooth_prefix_pattern = r"\b(зуб[а-яё]*|в\s+области)\s+(" + "|".join(re.escape(k) for k in _SORTED_TOOTH_KEYS) + r")\b"

    def _sub_tooth(match):
        prefix = match.group(1)
        phrase = match.group(2).lower()
        num = _TOOTH_NUM_MAP.get(phrase, phrase)
        return f"{prefix} {num}"

    res = re.sub(tooth_prefix_pattern, _sub_tooth, res, flags=re.IGNORECASE)
    return res


# Фильтр тишины и галлюцинаций Whisper
_WHISPER_HALLUCINATION_PATTERNS = [
    # Ноты при шуме турбины/слюноотсоса
    r"[♪♫♩♬♭♮♯]+",

    # Субтитры, авторы, тайминг, перевод
    r"(?:субтитры\s+(?:создавал|делал|сделал|подготовил|подогнал|добавил)|редактор\s+субтитров|автор\s+субтитров|корректор\s+субтитров|перевод\s+субтитров|русские\s+субтитры|субтитры\s*:)[^.\n!?;]*",
    r"\b(?:дима\s*торжок|дима\s*торзок|dimatorzhok|dimatorzok)\b[^.\n!?;]*",
    r"\b(?:анна\s+синецкая|а\.?\s*синецкая|синецкая|sinetskaya)\b[^.\n!?;]*",
    r"\b(?:subtitles\s+by(?:\s+the\s+amara\.org\s+community)?|transcribed\s+by|translated\s+by|amara\.org)\b[^.\n!?;]*",
    r"\b(?:переведено\s+и\s+озвучено|озвучено\s+(?:студией|по\s+заказу)|ролик\s+(?:создал|перевел)|видео\s+(?:создано|загружено))\b[^.\n!?;]*",
    r"\b(?:корректор|тайминг|монтаж)\s*:[^.\n!?;]*",

    # YouTube, прощания, подписки
    r"\b(?:спасибо\s+за\s+(?:просмотр|внимание)|благодар(?:ю|им)\s+за\s+(?:просмотр|внимание))\b[.!?;]?",
    r"\b(?:thank\s+you\s+for\s+watching|thanks\s+for\s+watching)\b[.!?;]?",
    r"\b(?:подписывайтесь\s+на\s+канал|подпишитесь\s+на\s+канал|подпишись\s+на\s+канал|не\s+забудьте\s+подписаться)\b[.!?;]?",
    r"\b(?:ставьте\s+лайки?|лайк\s+и\s+подписка|ставьте\s+колокольчик|жмит[ея]\s+на\s+колокольчик)\b[.!?;]?",
    r"\b(?:like\s+and\s+subscribe|please\s+subscribe)\b[.!?;]?",
    r"\b(?:до\s+новы[хм]\s+встреч|до\s+скорых\s+встреч|всем\s+пока|до\s+свидания)\b[.!?;]?",
    r"\b(?:продолжение\s+следует|конец\s+фильма|конец\s+связи)\b[.!?;]?",
    r"\b(?:приятного\s+(?:вам\s+)?просмотра)\b[.!?;]?",

    # Мета-теги в скобках
    r"\[[^\]]*(?:тишина|пауз|шум|музык|аплодисмент|смех|звук|вздох|кашел|silence|noise|music|applause|laughter|cough)[^\]]*\]",
    r"\([^)]*(?:тишина|пауз|шум|музык|аплодисмент|смех|звук|вздох|кашел|silence|noise|music|applause|laughter|cough)[^)]*\)",
]

_COMPILED_HALLUCINATIONS = [re.compile(p, re.IGNORECASE) for p in _WHISPER_HALLUCINATION_PATTERNS]

SILENCE_HALLUCINATIONS = frozenset({
    "you", "thank you", "bye", "bye bye", "goodbye",
    "thank you for watching", "thanks for watching",
    "please subscribe", "like and subscribe",
    "subscribe", "subtitles by", "translated by", "transcribed by", "amara.org",
    "подпишитесь", "подпишитесь на канал", "подпишись на канал",
    "ставьте лайки", "ставьте лайк", "лайк и подписка",
    "продолжение следует",
    "редактор субтитров", "автор субтитров", "субтитры",
    "субтитры сделал", "субтитры подогнал", "субтитры подготовил", "субтитры добавил",
    "перевод субтитров", "переведено", "озвучено",
    "дима торжок", "диматоржок", "dimatorzhok", "dima torzhok",
    "синецкая", "sinetskaya",
    "спасибо за просмотр", "благодарю за просмотр",
    "спасибо за внимание", "благодарю за внимание",
    "спасибо", "большое спасибо",
    "до новых встреч", "до скорых встреч", "до свидания", "всем пока",
    "конец фильма", "конец связи",
    "приятного просмотра", "приятного вам просмотра",
    "ролик создал", "ролик перевел", "видео создано", "видео загружено",
    "тишина", "[тишина]", "(тишина)",
    "пауза", "[пауза]", "(пауза)",
    "шум", "[шум]", "(шум)",
    "музыка", "[музыка]", "(музыка)", "music", "[music]",
    "аплодисменты", "[аплодисменты]", "(аплодисменты)",
    "смех", "[смех]", "(смех)",
    "звуки", "[звуки]", "(звуки)",
    "собачья чушь", "youtube"
})


def strip_whisper_hallucinations(text: str) -> str:
    """
    Вырезает из текста известные галлюцинации Whisper (субтитры, авторов, рекламу каналов, ноты).
    Сохраняет полезный клинический контекст, если он присутствовал в сообщении.
    """
    if not text:
        return ""
    cleaned = text
    for pattern in _COMPILED_HALLUCINATIONS:
        cleaned = pattern.sub(" ", cleaned)

    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"^\s*[,.!?:;\-—–]\s*", "", cleaned)
    cleaned = re.sub(r"\s*[,:;\-—–]\s*$", "", cleaned)
    return cleaned.strip()


def is_silence_or_whisper_hallucination(text: str) -> bool:
    """
    Определяет, является ли распознанный текст тишиной, фоновым шумом (бормашина/слюноотсос)
    или известной галлюцинацией Whisper (субтитры, прощания, зацикливание).
    """
    if not text or not text.strip():
        return True

    clean = text.strip().lower()
    clean_punct = re.sub(r"[♪♫♩♬♭♮♯]+", "", clean).strip(". , ! ? \" ' « » ; : ( ) [ ] ~ — – - \t \n")
    if not clean_punct:
        return True

    # Быстрая проверка точных фраз тишины
    if clean_punct in SILENCE_HALLUCINATIONS:
        return True

    # Очищаем от галлюцинаций
    stripped = strip_whisper_hallucinations(clean)
    stripped_punct = re.sub(r"[♪♫♩♬♭♮♯]+", "", stripped).strip(". , ! ? \" ' « » ; : ( ) [ ] ~ — – - \t \n")

    # Если после зачистки титров ничего не осталось — это 100% галлюцинация
    if not stripped_punct:
        return True

    # Слова после очистки
    words = [w.strip(". , ! ? \" ' ; : ( ) [ ]") for w in stripped_punct.split() if w.strip(". , ! ? \" ' ; : ( ) [ ]")]

    # Зацикленные галлюцинации Whisper при шуме бормашины/слюноотсоса (stuttering loop)
    if len(words) >= 3 and len(set(words)) == 1:
        return True
    if len(words) >= 4 and len(set(words)) <= 2:
        return True

    # Стоп-слова титров, которые могли остаться обрывками
    _SUBTITLE_RESIDUAL_WORDS = frozenset({
        "корректор", "редактор", "автор", "тайминг", "перевод", "субтитры",
        "дима", "торжок", "торзок", "синецкая", "dimatorzhok", "dimatorzok",
        "sinetskaya", "субтитров", "субтитрами", "субтитрах",
        "просмотр", "просмотра", "внимание", "внимания", "подписка", "подписки",
        "лайк", "лайки", "колокольчик", "канал", "канала", "канале", "сайте", "сайта", "специально",
        "amara", "org", "community", "music",
    })
    meaningful_words = [w for w in words if len(w) >= 2 and w not in _SUBTITLE_RESIDUAL_WORDS]
    if not meaningful_words:
        return True

    return False


async def correct_dental_transcription_async(raw_text, timeout=80):
    if not raw_text or len(raw_text.strip()) < 2:
        return raw_text

    # Первичная зачистка паразитных галлюцинаций Whisper
    stripped = strip_whisper_hallucinations(raw_text.strip())
    if not stripped or is_silence_or_whisper_hallucination(stripped):
        return ""

    # Первичная детерминированная нормализация (мгновенно, без расхода квот)
    fast_normalized = normalize_dental_transcription(stripped)

    prompt = f"""
Ты — специализированный клинический редактор стоматологических транскрипций.
Твоя задача — исправить возможные ошибки распознавания речи (опечатки, ослышки Whisper) в стоматологических терминах, препаратах и номерах зубов.

КРИТИЧЕСКИЕ ПРАВИЛА:
1. Заменяй только искаженные термины и ослышки:
   - Бренды: 'оптибонд фл' -> 'OptiBond FL', 'аш плюс' -> 'AH Plus', 'биорут' -> 'BioRoot', 'протейпер' -> 'ProTaper', 'реципрок' -> 'Reciproc'
   - Инструменты и материалы: 'рубер дам'/'кафердам' -> 'раббердам'/'коффердам', 'мета' -> 'МТА', 'де по форез' -> 'депофорез', 'эндо чак' -> 'эндочак', 'гипохлорид'/'промыли хлоркой' -> 'гипохлорит натрия'/'промыли гипохлоритом натрия', 'к-файл'/'h-файл'/'c-pilot' -> 'К-файл'/'H-файл'/'C-Pilot', 'силлер' -> 'силер', 'гутаперча' -> 'гуттаперча', 'эндамотор' -> 'эндомотор', 'апекслокатер' -> 'апекслокатор', 'эод м' -> 'ЭОДМ', 'био пленка' -> 'биопленка'
   - Зубы и формулы: 'зуб 3.6' / 'зуб три точка шесть' / 'зуб сорок шесть' -> 'зуб 36' / 'зуб 46', 'зуб 5.4' / 'зуб пять точка четыре' -> 'зуб 54', 'зуб один один' -> 'зуб 11', 'один к ста тысячам' -> '1:100 000', 'два процента' -> '2%'
2. КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО отвечать на клинический вопрос врача или комментировать лечение!
3. Выведи ИСКЛЮЧИТЕЛЬНО исправленный текст, без каких-либо вводных слов, кавычек или пояснений. Если исправлений не требуется, выведи исходный текст без изменений.
4. СТРОГО сохраняй язык оригинала (русский / украинский / английский), не переводи текст!

Исходный распознанный текст:
"{fast_normalized}"
"""
    try:
        response, error = await generate_gemini_text_async(
            prompt, {"kind": "transcription_corrector", "thinking_level": "HIGH"}, timeout=timeout
        )
        if response and getattr(response, "text", None):
            corrected = response.text.strip().strip('"').strip("'")
            # Срезаем возможные преамбулы LLM
            corrected = re.sub(r'^(?:исправленный\s+текст|результат|исправление|редакция)\s*:\s*', '', corrected, flags=re.IGNORECASE).strip()
            # Защита от срыва модели в ответ на вопрос: длина не должна увеличиваться в 2.5+ раз
            if corrected and (len(corrected) <= max(60, len(fast_normalized) * 2.5)):
                return normalize_dental_transcription(corrected)
    except Exception as exc:
        logger.warning("correct_dental_transcription_async fallback to fast normalizer: %s", exc)

    return fast_normalized


def _transcribe_audio_sync(file_path, timeout=None):
    import gemini_client
    # Бюджет передаём внутрь: без него перебор ключей складывался в 222 с
    # против 70 с родительского дедлайна, и пять ключей оставались нетронутыми.
    return gemini_client.transcribe_audio_bytes_or_file(file_path, timeout=timeout)


def _main():
    # Журнал ребёнка идёт в stderr, откуда его забирает родитель (_relay_child_log).
    #
    # Без этой настройки корневой logger в дочернем процессе остаётся вообще без
    # обработчиков: срабатывает logging.lastResort, который глотает всё ниже
    # WARNING и печатает голое сообщение без уровня и имени. То есть весь разбор
    # решений — какой ключ взят, какая модель забанена, почему пропущена, сколько
    # символов вернулось — исчезал полностью, а он весь идёт через logger.info.
    #
    # Своего RotatingFileHandler в ребёнке быть не должно: bot.log пишет и
    # ротирует родитель, а два процесса, ротирующих один файл, на Windows рвут
    # ротацию — открытый файл не переименовать. Секретов в этих строках нет,
    # gemini_client печатает только последние 5 символов ключа.
    try:
        if hasattr(sys.stderr, "reconfigure"):
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(levelname)s %(name)s %(message)s",
    )

    if len(sys.argv) != 2:
        _json_exit({"ok": False, "error": "usage: blocking_tools.py <action>"}, 2)

    action = sys.argv[1]
    try:
        payload = _read_stdin_json()
        if action == "telegraph-page":
            url = _create_telegraph_page_sync(payload.get("title") or "", payload.get("html") or "")
            _json_exit({"ok": bool(url), "url": url})

        if action == "gemini-text":
            text, model_name = _generate_gemini_text_with_model_sync(
                payload.get("prompt") or "",
                payload.get("context") or {},
                payload.get("timeout")
            )
            # ok: bool(text) склеивал два разных отказа в один. reason —
            # машиночитаемая развилка для вызывающего, error — то же словами.
            if text is None:
                _json_exit({
                    "ok": False,
                    "reason": "cascade_exhausted",
                    "error": "gemini cascade exhausted: ни одна модель не ответила",
                })
            if not text:
                _json_exit({
                    "ok": False,
                    "reason": "empty_text",
                    "error": "gemini model returned empty text",
                })
            import gemini_client as _gc_out
            out_payload = {"ok": True, "text": text, "model": model_name}
            _gt = getattr(_gc_out, "get_last_grounding_text", lambda: "")()
            if _gt:
                out_payload["grounding_text"] = _gt
            _json_exit(out_payload)

        if action == "web-search":
            _q = payload.get("query") or ""
            _mr = int(payload.get("max_results") or 2)
            _to = payload.get("timeout")
            try:
                results, errors = _web_search_sync(_q, _mr, timeout=_to)
            except TypeError:
                results, errors = _web_search_sync(_q, _mr)
            # Пусто без ошибок — это честное «ничего не найдено», ok: True.
            # Пусто, когда все провайдеры упали, — отказ поиска, и он обязан
            # доехать до вызывающего с причиной.
            if not results and errors:
                _json_exit({
                    "ok": False,
                    "reason": "providers_failed",
                    "error": "web search failed: " + "; ".join(errors),
                    "results": [],
                })
            _json_exit({"ok": True, "results": results, "telemetry": _LAST_WEB_SEARCH_TELEMETRY})

        if action == "whisper-transcribe":
            # Бюджет из payload передаём внутрь: без него перебор ключей
            # складывался в 222 с против 70 с родительского дедлайна, и пять
            # ключей оставались нетронутыми.
            text = _transcribe_audio_sync(
                payload.get("file_path") or "", timeout=payload.get("timeout")
            )
            if text is not None:
                _json_exit({"ok": True, "text": text})
            else:
                _json_exit({"ok": False, "error": "whisper transcription failed (all keys exhausted or timed out)"})

        if action == "pm-supplement":
            import gemini_client
            user_question = payload.get("user_question") or ""
            initial_answer = payload.get("initial_answer") or ""
            timeout = payload.get("timeout")
            res = gemini_client.generate_pm_supplement(user_question, initial_answer, timeout=timeout)
            text = (getattr(res, "text", "") or "").strip() if res else ""
            if res is None or not text:
                _json_exit({"ok": False, "text": "", "error": "pm-supplement returned empty or None"})
            _json_exit({"ok": True, "text": text})

        if action == "google-grounding":
            import gemini_client
            query = payload.get("query") or ""
            timeout = payload.get("timeout") or 160.0
            res, err = gemini_client.generate_google_grounding(query, timeout=timeout)
            if res:
                _json_exit({"ok": True, "result": res})
            else:
                _json_exit({"ok": False, "error": err or "grounding_failed"})

        _json_exit({"ok": False, "error": f"unknown action: {action}"}, 2)
    except SystemExit:
        # _json_exit — это штатный выход, а не отказ: он бросает SystemExit из
        # каждой ветки выше. Без этой ветки `except Exception` его не поймал бы
        # (SystemExit наследует BaseException), но полагаться на это молча нельзя:
        # ветка объявлена явно, чтобы правка ниже не начала писать «ребёнок упал»
        # на каждый УСПЕШНЫЙ ответ.
        raise
    except Exception as exc:
        # Трейсбек падения ребёнка не попадал НИКУДА.
        #
        # _json_exit пишет только в stdout, а stdout здесь — JSON-протокол, куда
        # трейсбек положить нельзя (родитель ищет последнюю строку вида {...}).
        # Журнал ребёнка идёт в stderr (:567) и именно stderr родитель переливает
        # в bot.log через _relay_child_log. То есть до этой правки писать было
        # некуда, и не писали: `error: str(exc)` — всё, что доезжало.
        #
        # Чем это стоило: str() у ConnectionResetError, TimeoutError, IndexError и
        # CancelledError пуст, поэтому родитель на :315 подставлял
        # `f"{action} failed"`, и оператор читал `gemini-text failed` — без типа,
        # файла, строки, модели и ключа. Замер по bot.log: 12 записей ERROR/WARNING
        # с пустым полем причины.
        #
        # logger.exception уходит в stderr, откуда родитель заберёт его сам.
        # Локальных переменных в трейсбеке нет (стандартный traceback их не
        # печатает), то есть промпт врача и ключи в него не попадают.
        logger.exception("дочерний процесс упал action=%s", action)
        _json_exit({"ok": False, "error": _describe_exception(exc)}, 1)


if __name__ == "__main__":
    _main()
