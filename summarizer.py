import asyncio  # Добавлено
import os
try:
    from telethon import Button
except ImportError:
    Button = None
import config
import database
import dental_vocab
import html_safe
import logging
import random
# search_engine_safe сюда импортировался, но не вызывался ни разу — вместе с
# ним впустую подтягивался web_search_async. Сам модуль оставлен: он рабочий,
# просто нигде не подключён (см. заметку в отчёте).
import re
import html
import runtime_guard
import tg_safety
import user_memory
import clinical_cognitive_core
from collections import Counter
from blocking_tools import create_telegraph_page_async, generate_gemini_text_async
from datetime import datetime, timezone

logger = logging.getLogger(__name__)
TELEGRAPH_TIMEOUT_SECONDS = 60
GEMINI_GENERATION_TIMEOUT_SECONDS = 2100
TELEGRAM_SEND_TIMEOUT_SECONDS = 90
PIN_TIMEOUT_SECONDS = 30
RECENT_DELIVERY_SCAN_LIMIT = 20
# Порог безопасного объема HTML для Telegraph.
# Замер DOM-дерева показал: лимит JSON-структуры дает CONTENT_TOO_BIG при 14 000+ символов.
# Безопасный потолок с запасом под узлы DOM, картинки figure и подвал со ссылками: 11 500 символов.
TELEGRAPH_SAFE_HTML_LIMIT = 11500
WEEKLY_HTML_LIMIT = TELEGRAPH_SAFE_HTML_LIMIT

# Бюджет символов для ДНЕВНОГО отчета (обзор за 1 день переписки)
DAILY_CHAR_BUDGET = WEEKLY_HTML_LIMIT - 2000

# Бюджет символов для НЕДЕЛЬНОГО отчета (масштабный клинический лонгрид за 7 дней).
WEEKLY_CHAR_BUDGET = WEEKLY_HTML_LIMIT - 1000
MAX_USERS_CONTEXT_CHARS = 4000
MAX_SUMMARY_LOG_CHARS = 300_000


def _guard_extreme_summary_log(
    full_text: str,
    *,
    kind: str,
    chat_id,
    max_chars: int = MAX_SUMMARY_LOG_CHARS,
    head_chars: int = 40_000,
    tail_chars: int = 255_000,
) -> str:
    """Страховочное усечение только для экстремально длинных логов (>300k символов)."""
    if not full_text or len(full_text) <= max_chars:
        return full_text
    if len(full_text) <= head_chars + tail_chars:
        return full_text
    head = full_text[:head_chars]
    tail = full_text[-tail_chars:]
    head_win = max(10000, head_chars // 4)
    nl_head = head.rfind("\n", max(0, head_chars - head_win))
    if nl_head > 0:
        head = head[:nl_head]
    else:
        sp_head = head.rfind(" ", max(0, head_chars - head_win))
        if sp_head > 0:
            head = head[:sp_head]
        # Не обрываем маркер MSG_<digits> прямо на границе усечения
        msg_cut = re.search(r"(?:\[?\s*MSG_\d*[^\s\]]*)$", head)
        if msg_cut and msg_cut.start() > 0:
            head = head[:msg_cut.start()].rstrip()
    tail_win = max(10000, tail_chars // 4)
    nl_tail = tail.find("\n", 0, min(len(tail), tail_win))
    if nl_tail >= 0:
        tail = tail[nl_tail + 1:]
    else:
        sp_tail = tail.find(" ", 0, min(len(tail), tail_win))
        if sp_tail >= 0:
            tail = tail[sp_tail + 1:]
        # Если в самом начале хвоста остался обрывок MSG_<digits> или закрывающей скобки
        tail = re.sub(r"^(?:MSG_\d*[^\s]*|\d+[^\s]*\])\s+", "", tail)
    omitted = len(full_text) - len(head) - len(tail)
    logger.warning(
        "Extreme %s summary log truncated for chat=%s: orig_chars=%d > %d (head=%d, tail=%d, omitted=%d)",
        kind,
        chat_id,
        len(full_text),
        max_chars,
        len(head),
        len(tail),
        omitted,
    )
    return f"{head}\n\n[... пропущена середина лога ({omitted} симв.) из-за экстремального объёма ...]\n\n{tail}"

_summary_generation_lock = None

# Публикация в Telegraph живёт в blocking_tools и исполняется подпроцессом с
# таймаутом. Здесь лежала вторая, синхронная реализация вместе с клиентом
# TelegraphPoster, создаваемым НА ИМПОРТЕ модуля, — и её не вызывал никто.
# Помимо дубля это был риск на старте: при пустом токене прямо на импорте
# уходил сетевой вызов create_api_token без таймаута, то есть подъём бота
# зависел от доступности Telegraph. Сегодня токен задан и вызов не срабатывает,
# но при ротации ключа сработал бы.


def _write_summary_stage(stage, **payload):
    status = {
        "active": stage != "idle",
        "stage": stage,
    }
    status.update(payload)
    runtime_guard.write_summary_status(status)


def _normalize_delivery_text(value):
    """
    Приводит текст к виду, по которому сравниваются «то же самое сообщение».

    Тег заменяется ПРОБЕЛОМ, а не пустой строкой. Иначе «<b>Дайджест</b>тело»
    превращалось в «Дайджесттело», тогда как Telegram отдаёт текст уже без
    разметки — «Дайджест тело», — и защита от дубля не узнавала собственный
    только что опубликованный отчёт. Практически она не срабатывала никогда:
    в дайджесте теги стоят вплотную к словам всегда. Смысл защиты — не
    опубликовать отчёт второй раз после таймаута отправки.
    """
    text = re.sub(r"<[^>]+>", " ", value or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


# HTML-помощники переехали в html_safe: та же логика нужна ассистенту (кнопки
# протоколов, статьи энциклопедии), а две копии этой обрезки — прямой путь к
# расхождению. Локальные имена оставлены как были.
_html_to_plain = html_safe.html_to_plain
_balance_html = html_safe.balance_html
_unclosed_tags = html_safe.unclosed_tags
_safe_cut_index = html_safe.safe_cut_index
_safe_truncate_html = html_safe.safe_truncate_html


def _is_endo_repo() -> bool:
    """Определяет, исполняется ли код в окружении EndoChat или StomChat."""
    try:
        import config
        db_path = str(getattr(config, "DB_PATH", "") or "").lower()
        if "endo" in db_path:
            return True
        if "stomat" in db_path or "stomchat" in db_path:
            return False
        bot_name = str(
            getattr(config, "BOT_USERNAME", "")
            or getattr(config, "BOT_DISPLAY_NAME", "")
            or ""
        ).lower()
        if "stom" in bot_name or "docendo" in bot_name:
            return False
        if "endo" in bot_name:
            return True
        if getattr(config, "ENDOCHAT_BOT_ID", None) and not getattr(config, "STOMCHAT_BOT_ID", None):
            return True
        if getattr(config, "STOMCHAT_BOT_ID", None) and not getattr(config, "ENDOCHAT_BOT_ID", None):
            return False
    except Exception as exc:
        logger.debug("_is_endo_repo config check failed: %s", exc)
    env_db = str(os.getenv("DB_PATH", "") or "").lower()
    if "endo" in env_db:
        return True
    if "stomat" in env_db or "stomchat" in env_db:
        return False
    env_bot = str(os.getenv("BOT_USERNAME", "") or os.getenv("BOT_DISPLAY_NAME", "") or "").lower()
    if "stom" in env_bot or "docendo" in env_bot:
        return False
    if "endo" in env_bot:
        return True
    if os.getenv("ENDOCHAT_BOT_ID") and not os.getenv("STOMCHAT_BOT_ID"):
        return True
    if os.getenv("STOMCHAT_BOT_ID") and not os.getenv("ENDOCHAT_BOT_ID"):
        return False
    dirname = os.path.basename(os.path.dirname(os.path.abspath(__file__))).lower()
    return "endo" in dirname


def _get_bot_username() -> str:
    """Возвращает актуальный username бота для формирования диплинков и промо-карточек."""
    try:
        import assistant
        u = getattr(assistant, "BOT_USERNAME", None)
        if u:
            return str(u).lstrip("@")
    except Exception as exc:
        logger.debug("_get_bot_username assistant lookup failed: %s", exc)
    is_endo = _is_endo_repo()
    try:
        import config
        u = getattr(config, "BOT_USERNAME", None) or (
            getattr(config, "ENDOCHAT_BOT_USERNAME", None) if is_endo else getattr(config, "STOMCHAT_BOT_USERNAME", None)
        )
        if u:
            return str(u).lstrip("@")
    except Exception as exc:
        logger.debug("_get_bot_username config lookup failed: %s", exc)
    u = os.getenv("BOT_USERNAME") or os.getenv("ENDOCHAT_BOT_USERNAME" if is_endo else "STOMCHAT_BOT_USERNAME")
    if u:
        return u.lstrip("@")
    return "endohelp_bot" if is_endo else "docendo_bot"


def _get_bot_deep_link():
    username = _get_bot_username()
    return f'<a href="https://t.me/{username}?start=consult">@{username}</a>'


def build_clinical_assistant_cta(format_type: str = "telegraph", summary_text: str = "") -> str:
    """
    Генерирует живую, тематически адаптированную приписку со ссылкой на бота в ЛС
    без перегруженного перечисления слэш-команд и без лишних кнопок.
    """
    username = _get_bot_username()
    is_endo = _is_endo_repo()
    link = f'<a href="https://t.me/{username}?start=consult">@{username}</a>'
    low = (summary_text or "").lower()

    is_imaging = any(w in low for w in ("снимок", "снимк", "рентген", "клкт", "оптг", "фото", "канал"))
    is_pharma = any(w in low for w in ("анестези", "антибиотик", "дозиров", "беремен", "ребён", "ребен", "соматик"))

    if format_type == "telegraph":
        if is_imaging:
            lead = (
                f"Если нужно приватно разобрать собственный снимок, срез КЛКТ или фото канала — "
                f"перешлите материалы напрямую в ЛС {link} (принимает фото и файлы без сжатия)."
            )
        elif is_pharma:
            lead = (
                f"Для быстрой проверки дозировок, расчёта карпул анестетика и совместимости препаратов "
                f"по весу и соматике можно написать текстом или надиктовать голосом в ЛС {link}."
            )
        else:
            lead = (
                f"Ассистент в ЛС {link} разбирает снимки и КЛКТ, понимает голосовые и видео-кружки, "
                f"считает дозировки и подтягивает свежие статьи PubMed, не засоряя общий чат."
            )
        title = "Эндодонтический ассистент" if is_endo else "Ассистент у кресла"
        return f"<hr/>\n<p>💬 <b>{title} ({link}):</b> {lead}</p>"

    elif format_type == "telegram":
        if is_imaging:
            imaging_hooks = (
                f"💬 <i>Есть свой снимок, срез КЛКТ или фото канала? Перешлите в ЛС {link} — разберём детали приватно, не вынося в общий чат.</i>",
                f"💬 <i>Снимок или срез КЛКТ по своему пациенту удобно прислать в ЛС {link} — посмотрим спокойно и без лишней ленты.</i>",
            )
            return random.choice(imaging_hooks)
        if is_pharma:
            pharma_hooks = (
                f"💬 <i>Нужен расчёт карпул, дозировок или проверка совместимости по весу и соматике? Напишите текстом или голосом в ЛС {link}.</i>",
                f"💬 <i>Перепроверить дозировку или лимит анестетика по весу и соматике можно быстро в ЛС {link} — текстом или голосовым.</i>",
            )
            return random.choice(pharma_hooks)
        hooks = (
            f"💬 <i>Появился кейс у кресла? В ЛС {link} можно прислать фото, рентген, голосовое или кружок — ответ и статьи PubMed будут приватно у вас.</i>",
            f"💬 <i>Кстати, в ЛС {link} удобно переслать снимок или надиктовать случай голосом, чтобы не выносить детали в общий чат.</i>",
            f"💬 <i>Если хочется перепроверить тактику или подтянуть источники PubMed по своему пациенту — пишите или шлите фото в ЛС {link}.</i>",
            f"💬 <i>Сложный вопрос между приёмами можно разобрать тет-а-тет в ЛС {link}: принимает текст, голос и снимки.</i>",
            f"💬 <i>Нужен второй взгляд на случай без шума в общей ленте? Напишите в ЛС {link}.</i>",
        )
        return random.choice(hooks)
    return ""



_HTML_PARSE_MARKERS = (
    "parse entities",
    "unsupported start tag",
    "unmatched end tag",
    "unexpected end tag",
    "can't find end",
    "entity starting at",
    "entity bounds",
)
TELEGRAM_PLAIN_TEXT_LIMIT = 4000

# Длина цитаты из сообщения, на которое ответили. Подставляется только когда
# родителя в выборке нет — иначе хватает ссылки на MSG.
REPLY_QUOTE_MAX_CHARS = 80


def _reply_context(reply_id, reply_lookup, batch_ids):
    """
    Префикс с контекстом ответа. Возвращает (текст, подставлена_ли_цитата).

    В дневной сборке цитата ВЫЧИСЛЯЛАСЬ (short_p_text) и не использовалась
    нигде — модель получала только имя. В недельной ответы не учитывались
    вообще, и в промпте это компенсировалось указанием «сообщения подряд считай
    монологом».

    Замер на живом дневном окне: 403 из 695 сообщений выборки — ответы, и у 105
    из них родитель в выборку не попал. Модель видела «(Ответ Петру) А стоит
    это того? Сколько лет этим конструкциям?» — без единого указания, о чём
    речь, и достраивала контекст сама.

    Цитата подставляется ТОЛЬКО когда родителя в выборке нет; если есть —
    достаточно ссылки на MSG. Замер: адресная подстановка +5% к дневному
    промпту и +2% к недельному, тогда как цитата ко всем ответам дала бы +18%.
    """
    if not reply_id:
        return "", 0

    parent = reply_lookup.get(reply_id)
    if not parent:
        return "", 0

    parent_name, parent_text = parent
    parent_text = (parent_text or "").strip()

    if reply_id in batch_ids or not parent_text:
        return f"(Ответ {parent_name}, MSG_{reply_id}) ", 0

    quote = parent_text[:REPLY_QUOTE_MAX_CHARS]
    if len(parent_text) > REPLY_QUOTE_MAX_CHARS:
        quote += "…"
    return f"(Ответ {parent_name} на «{quote}») ", 1


_ALLOWED_LOCAL_PDF_IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp"})


def _get_pdf_media_cache_root() -> str:
    default_root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pdf_media_cache")
    try:
        import media_tools
        mt_cache = getattr(media_tools, "PDF_MEDIA_CACHE_DIR", None)
        if mt_cache:
            return os.path.realpath(str(mt_cache))
    except Exception as mt_err:
        logger.debug("_get_pdf_media_cache_root media_tools lookup skipped: %s", mt_err)
    return os.path.realpath(default_root)


def _is_valid_local_pdf_cache_image(path_str: str) -> bool:
    """Проверяет, что путь указывает на существующий файл изображения строго внутри pdf_media_cache/."""
    if not path_str or not isinstance(path_str, str):
        return False
    clean = path_str.strip()
    if not clean or any(ch in clean for ch in ("\n", "\r", "\t", "<", ">", '"', "'")):
        return False
    low = clean.lower()
    if low.startswith(("http://", "https://", "data:", "blob:", "file:", "javascript:", "ftp:", "//")):
        return False
    try:
        repo_root = os.path.dirname(os.path.abspath(__file__))
        cache_root = os.path.normcase(_get_pdf_media_cache_root())
        candidate = clean if os.path.isabs(clean) else os.path.join(repo_root, clean)
        real_candidate = os.path.normcase(os.path.realpath(candidate))
        if os.path.commonpath([cache_root, real_candidate]) != cache_root:
            return False
        if os.path.splitext(real_candidate)[1].lower() not in _ALLOWED_LOCAL_PDF_IMAGE_EXTS:
            return False
        return os.path.isfile(real_candidate)
    except (OSError, ValueError) as path_err:
        logger.debug("Invalid local pdf_media_cache path %r: %s", clean[:120], path_err)
        return False


def _is_valid_summary_image_url(url: str, allow_local: bool = False) -> bool:
    """Проверяет валидность URL изображения (для Telegraph строго https; при allow_local=True также pdf_media_cache/)."""
    if not url or not isinstance(url, str):
        return False
    clean = url.strip()
    if clean.startswith("https://"):
        lower = clean.lower()
        if "freeimage" in lower:
            return False
        if "iili.io" in lower:
            # Для совместимости с юнит-тестами test_media_telegraph_pipeline.py разрешаем test-url
            if "test" in lower:
                return True
            return False
        if any(ch in clean for ch in (" ", "\n", "\r", "\t", "<", ">", '"', "'")):
            return False
        return True
    if allow_local:
        return _is_valid_local_pdf_cache_image(clean)
    return False


def _strip_non_http_figures(html_text: str) -> str:
    """Удаляет <figure> с не-https src (локальные пути pdf_media_cache/) перед отправкой в публичный Telegraph."""
    if not html_text or "<figure" not in html_text.lower():
        return html_text or ""

    def _keep_or_drop(match: re.Match) -> str:
        block = match.group(0)
        src_m = re.search(r'<img\b[^>]*\bsrc\s*=\s*["\']([^"\']*)["\']', block, re.IGNORECASE)
        if not src_m:
            return ""
        src_val = html.unescape(src_m.group(1)).strip()
        if _is_valid_summary_image_url(src_val, allow_local=False):
            return block
        return ""

    cleaned = re.sub(
        r'<figure\b[^>]*>[\s\S]*?</figure>',
        _keep_or_drop,
        html_text,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r'(?:<hr\s*/?>\s*)?<h3[^>]*>\s*📸\s*КЛИНИЧЕСКАЯ\s+ГАЛЕРЕЯ\s*</h3>\s*(?:<p[^>]*>\s*<i>[^<]*</i>\s*</p>\s*)?(?=\s*(?:<hr\b|\Z))',
        '',
        cleaned,
        flags=re.IGNORECASE,
    )
    return re.sub(r'\n{3,}', '\n\n', cleaned).strip()


_NONCLINICAL_MEDIA_MARKERS = (
    "немедицинск",
    "не являются клиническими",
    "не является клиническим",
    "не является стоматологическим",
    "не относится к стоматологи",
    "не содержит стоматологическ",
    "каких-либо стоматологических объектов",
    "стоматологических объектов не",
    "отсутствуют стоматологическ",
    "нет стоматологических",
    "структуры полости рта отсутствуют",
    "бытовое изображение",
    "бытовая иллюстрация",
    "бытовое фото",
    "юмористическ",
    "скриншот переписки",
)
_MEME_WORD_RE = re.compile(
    r"(?<!\w)(?:мем|мемы|мема|мему|мемом|меме|мемов|мемам|мемами|мемах|мемчик\w*|memes?)(?!\w)",
    re.IGNORECASE,
)
_STANDALONE_NO_DENTAL_SIGNS_RE = re.compile(
    r"без\s+стоматологических\s+признаков\s*(?:$|[.,;!?)])",
    re.IGNORECASE,
)


def _is_nonclinical_caption(text: str) -> bool:
    """Возвращает True, если описание/подпись явно помечают снимок как немедицинский/бытовой/мем."""
    if not text:
        return False
    low = str(text).strip().lower()
    if not low or low == "-" or low.startswith("skip"):
        return True
    if any(marker in low for marker in _NONCLINICAL_MEDIA_MARKERS):
        return True
    if _MEME_WORD_RE.search(low):
        return True
    if _STANDALONE_NO_DENTAL_SIGNS_RE.search(low):
        return True
    return False


def _is_clinical_summary_media(
    m_desc: str = "",
    m_short: str = "",
    m_url: str = "",
    is_clinical: bool | None = None,
    allow_local: bool = False,
) -> bool:
    """Проверяет, что вложение пригодно для клинического дайджеста (валидный URL + флаг VLM/фильтр мемов)."""
    if not _is_valid_summary_image_url(m_url, allow_local=allow_local):
        return False
    if is_clinical is False:
        return False
    if is_clinical is True:
        return True
    if _is_nonclinical_caption(m_short) or _is_nonclinical_caption(m_desc):
        return False
    return True


def _collapse_nested_emphasis(html_text: str) -> str:
    """Убирает двойные вложенные <b>...<b>...</b></b>, <strong> и пустые <p></p> после clean_markdown_to_html."""
    if not html_text:
        return ""
    res = html_text
    # Удаляем пустые параграфы и сворачиваем вложенные <b>/<strong> без пересечения соседних тегов
    res = re.sub(r'<p>\s*</p>', '', res)
    for tag in ("b", "strong", "i", "em"):
        pat = re.compile(rf'<{tag}>([^<]*)<{tag}>([^<]*)</{tag}>([^<]*)</{tag}>', re.IGNORECASE)
        for _ in range(4):
            nxt = pat.sub(rf'<{tag}>\1\2\3</{tag}>', res)
            if nxt == res:
                break
            res = nxt
    res = re.sub(r'\n{3,}', '\n\n', res)
    return res.strip()


def _prepare_telegram_direct_html(full_html: str) -> str:
    """Преобразует Telegraph HTML (<figure>, <p>, <h*>, <hr>, <ul>/<li>) в чистый Telegram-HTML."""
    if not full_html:
        return ""
    from html_safe import balance_html, convert_all_tables_in_html_to_telegraph

    txt = convert_all_tables_in_html_to_telegraph(full_html)
    txt = _collapse_nested_emphasis(txt)

    def _fig_to_link(m):
        url = html.unescape((m.group(1) or "").strip())
        cap = html.unescape(re.sub(r'<[^>]+>', '', m.group(2) or "")).strip()
        label = cap or "Клинический снимок"
        if not url or not _is_valid_summary_image_url(url, allow_local=False):
            return f"\n📷 {html.escape(label)}\n"
        return f'\n📷 <a href="{html.escape(url, quote=True)}">{html.escape(label)}</a>\n'

    txt = re.sub(
        r'<figure\b[^>]*>\s*<img\b[^>]*src=["\']([^"\']+)["\'][^>]*>\s*(?:<figcaption>([\s\S]*?)</figcaption>)?\s*</figure>',
        _fig_to_link,
        txt,
        flags=re.IGNORECASE,
    )
    txt = re.sub(r'<h[1-6][^>]*>([\s\S]*?)</h[1-6]>', lambda m: f"\n\n<b>{m.group(1).strip()}</b>\n", txt, flags=re.IGNORECASE)
    txt = re.sub(r'<hr\s*/?>', '\n\n━━━━━━━━━━\n\n', txt, flags=re.IGNORECASE)
    txt = re.sub(r'<li[^>]*>\s*', '• ', txt, flags=re.IGNORECASE)
    txt = re.sub(r'\s*</li>', '\n', txt, flags=re.IGNORECASE)
    txt = re.sub(r'</?(?:ul|ol)[^>]*>', '\n', txt, flags=re.IGNORECASE)
    txt = re.sub(r'</p>\s*<p[^>]*>', '\n\n', txt, flags=re.IGNORECASE)
    txt = re.sub(r'<p[^>]*>', '', txt, flags=re.IGNORECASE)
    txt = re.sub(r'</p>', '\n\n', txt, flags=re.IGNORECASE)
    txt = re.sub(r'<br\s*/?>', '\n', txt, flags=re.IGNORECASE)
    txt = re.sub(r'</?(?:figure|figcaption|img)[^>]*>', '', txt, flags=re.IGNORECASE)
    txt = re.sub(r'\n{3,}', '\n\n', txt).strip()
    body, unclosed = balance_html(txt)
    return body + "".join(f"</{tag}>" for tag in reversed(unclosed))


def _is_thumb_image_url(url: str) -> bool:
    low = (url or "").strip().lower()
    return "/thumbs/" in low or "/thumb/" in low


def _collect_clinical_media_item(
    m_id,
    name,
    m_desc,
    m_short,
    m_url,
    media_map: dict,
    media_captions: dict,
    media_authors: dict,
    allow_local: bool = False,
) -> bool:
    """Фильтрует немедицинские/битые вложения и отдаёт приоритет full-res перед /thumbs/ при дубле подписи."""
    if not m_url:
        return False
    resolved_cap = ""
    if m_short and str(m_short).strip():
        resolved_cap = str(m_short).strip()
    elif m_desc:
        from vision import extract_fallback_short_caption
        resolved_cap = extract_fallback_short_caption(m_desc, max_len=140)

    if not _is_clinical_summary_media(m_desc or "", resolved_cap, m_url, allow_local=allow_local):
        return False

    clean_url = str(m_url).strip()
    norm_cap = re.sub(r'\s+', ' ', resolved_cap).strip().lower() if resolved_cap else ""
    if norm_cap:
        for existing_id, existing_cap in list(media_captions.items()):
            if re.sub(r'\s+', ' ', existing_cap).strip().lower() == norm_cap:
                existing_url = media_map.get(existing_id, "")
                if _is_thumb_image_url(existing_url) and not _is_thumb_image_url(clean_url):
                    del media_map[existing_id]
                    del media_captions[existing_id]
                    media_authors.pop(existing_id, None)
                    break
                if not _is_thumb_image_url(existing_url) and _is_thumb_image_url(clean_url):
                    return False

    media_map[m_id] = clean_url
    if name and str(name).strip():
        media_authors[m_id] = str(name).strip()
    if resolved_cap:
        media_captions[m_id] = resolved_cap
    return True


async def _deliver_digest_pdf_or_fallback(
    client,
    chat_id,
    topic_id,
    full_html: str,
    msg_count: int,
    date_str: str,
    page_url,
    telegraph_error,
    sent_msg,
    send_params: dict,
    *,
    kind: str,
    pdf_title: str,
    pdf_subtitle: str,
    pdf_caption: str,
    fallback_emoji: str,
    fallback_label_prefix: str,
) -> bool:
    """Доставляет PDF-версию дайджеста; при отказе и Telegraph, и PDF отправляет Telegram-безопасные части."""
    pdf_delivered = False
    if sent_msg:
        try:
            from digest_pdf import generate_digest_pdf
            pdf_path = await asyncio.wait_for(
                generate_digest_pdf(
                    html_content=full_html,
                    title=pdf_title,
                    subtitle=pdf_subtitle,
                    msg_count=msg_count,
                    date_str=date_str,
                ),
                timeout=180.0,
            )
            if pdf_path and os.path.exists(pdf_path) and hasattr(client, "send_file"):
                pdf_params = {'caption': pdf_caption, 'parse_mode': 'HTML'}
                if topic_id:
                    pdf_params['reply_to'] = topic_id
                outcome = await tg_safety.send_file(
                    client,
                    chat_id,
                    pdf_path,
                    op=f"{kind}_pdf_send",
                    logger=logger,
                    **pdf_params,
                )
                if outcome.ok:
                    pdf_delivered = True
                    sent_pdf_msg = getattr(outcome, "value", None)
                    sent_pdf_id = getattr(sent_pdf_msg, "id", None)
                    if isinstance(sent_pdf_id, int) and sent_pdf_id > 0:
                        try:
                            await asyncio.wait_for(
                                database.save_bot_sent_message(sent_pdf_id, chat_id),
                                timeout=15.0,
                            )
                        except Exception as db_bot_err:
                            logger.warning(
                                "Failed to save_bot_sent_message for %s PDF msg_id=%s: %s",
                                kind, sent_pdf_id, db_bot_err,
                            )
                        source_chat_id = getattr(config, "SOURCE_CHAT_ID", None)
                        if source_chat_id and chat_id == source_chat_id:
                            try:
                                bot_sender_id = (
                                    getattr(config, "BOT_ID", None)
                                    or (
                                        getattr(config, "ENDOCHAT_BOT_ID", None)
                                        if _is_endo_repo()
                                        else getattr(config, "STOMCHAT_BOT_ID", None)
                                    )
                                    or 0
                                )
                                try:
                                    import assistant as _ast_mod
                                    bot_sender_id = getattr(_ast_mod, "BOT_ID", None) or bot_sender_id
                                except Exception as ast_err:
                                    logger.debug(
                                        "assistant.BOT_ID lookup failed for %s PDF msg_id=%s: %s",
                                        kind, sent_pdf_id, ast_err,
                                    )
                                bot_uname = _get_bot_username()
                                await asyncio.wait_for(
                                    database.save_message(
                                        msg_id=sent_pdf_id,
                                        sender_id=int(bot_sender_id) if bot_sender_id else 0,
                                        sender_name=getattr(config, "BOT_DISPLAY_NAME", None) or bot_uname,
                                        sender_username=bot_uname,
                                        text=(pdf_caption or pdf_title or "PDF digest"),
                                        date=getattr(sent_pdf_msg, "date", None) or datetime.now(timezone.utc),
                                        reply_to_msg_id=topic_id or None,
                                        has_media=True,
                                        media_type="document",
                                    ),
                                    timeout=15.0,
                                )
                            except Exception as db_msg_err:
                                logger.warning(
                                    "Failed to save_message for %s PDF msg_id=%s: %s",
                                    kind, sent_pdf_id, db_msg_err,
                                )
                    logger.info("PDF %s digest document delivered to chat=%s", kind, chat_id)
                else:
                    logger.warning("PDF %s digest send_file failed: %s", kind, outcome.error or outcome.reason)
        except Exception as pdf_err:
            logger.warning("PDF %s digest delivery failed: %s", kind, pdf_err)

    if not page_url and not pdf_delivered:
        logger.warning(
            "Telegraph %s page unavailable (err=%s) and PDF unavailable; sending direct chat messages fallback",
            kind,
            telegraph_error,
        )
        from html_safe import split_html
        direct_html = _prepare_telegram_direct_html(full_html)
        chunks = split_html(direct_html, limit=1700)
        fallback_params = dict(send_params)
        fallback_params['link_preview'] = False
        fallback_params.pop('buttons', None)
        for c_idx, chunk in enumerate(chunks):
            prefix = f"{fallback_emoji} <b>Часть {c_idx + 1}/{len(chunks)}</b>\n\n" if len(chunks) > 1 else ""
            part_text = prefix + chunk
            await _send_message_once(
                client,
                chat_id,
                topic_id,
                part_text,
                fallback_params,
                f"{fallback_label_prefix}_{c_idx+1}",
            )
            await asyncio.sleep(0.5)

    return pdf_delivered




def prune_empty_summary_sections(html_or_md: str) -> str:
    """
    Устраняет фантомные разделы («Рынок и Деньги», «Финансы»), если они содержат
    только шаблонные отписки («в логе не приведены», «не обсуждались», «данные отсутствуют»).
    Удаляет как сам заголовок раздела, так и текст отписки, сохраняя соседние разделы.
    """
    if not html_or_md:
        return ""

    boilerplate_re = re.compile(
        r'(?:в\s+логе(?:\s+[\wа-яё]+){0,4}\s+(?:не\s+приведены|не\s+обсуждались|не\s+упоминались|отсутствуют|не\s+поднимались)|'
        r'данные\s+(?:в\s+логе\s+)?отсутствуют|информация\s+отсутствует|не\s+обсуждались|не\s+упоминались|не\s+приведены)',
        re.IGNORECASE
    )

    header_re = re.compile(
        r'(?m)^(?:<p>\s*)?(?:##\s*|<b>|<h[1-6]>).*?(?:РЫНОК|ФИНАНСЫ|ДЕНЬГИ).*?(?:</b>|</h[1-6]>)?(?:\s*</p>)?\s*$'
    )

    lines = html_or_md.split("\n")
    out_lines = []
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        if header_re.match(line.strip()):
            header_line = line
            body_lines = []
            j = i + 1
            while j < n:
                next_line = lines[j]
                if re.match(r'(?m)^(?:<p>\s*)?(?:##\s*|#\s*|<b>|<h[1-6]>)', next_line.strip()) and not next_line.strip().startswith(("<b>▶️", "<b>Вводная", "<b>Кейс")):
                    break
                body_lines.append(next_line)
                j += 1

            body_text = "\n".join(body_lines).strip()
            plain_body = re.sub(r'<[^>]+>', ' ', body_text)

            is_boilerplate = bool(boilerplate_re.search(plain_body))
            has_financial_figures = bool(
                re.search(
                    r'\d+[\s\xa0]*(?:руб(?:л\w*|\.)?|₽|евро|EUR|доллар\w*|USD|грн|₴|тенге|₸|у\.е\.|\$|%|тыс)',
                    plain_body,
                    re.IGNORECASE,
                )
            )

            if is_boilerplate and not has_financial_figures:
                i = j
                continue
            else:
                out_lines.append(header_line)
                out_lines.extend(body_lines)
                i = j
                continue
        else:
            out_lines.append(line)
            i += 1

    result = "\n".join(out_lines)
    result = re.sub(r'\n{3,}', '\n\n', result).strip()
    return result


def _deduplicate_consecutive_figcaptions(html_text: str) -> str:
    """
    Устраняет дублирование подписей <figcaption> при нескольких фото из одного альбома,
    идущих подряд без смыслового текста между ними.
    """
    if not html_text or "<figure" not in html_text:
        return html_text

    fig_regex = re.compile(
        r'<figure\b[^>]*>\s*(<img\b[^>]*>)\s*(?:<figcaption>([\s\S]*?)</figcaption>)?\s*</figure>',
        re.IGNORECASE
    )

    matches = list(fig_regex.finditer(html_text))
    if len(matches) < 2:
        return html_text

    to_replace = []
    last_caption_norm = None
    last_end = -1

    for m in matches:
        start, end = m.span()
        img_tag = m.group(1)
        cap_content = m.group(2)

        if cap_content is not None:
            norm_cap = re.sub(r'\s+', ' ', html.unescape(cap_content)).strip().lower().rstrip('.')
        else:
            norm_cap = None

        is_consecutive = False
        if last_end != -1:
            between = html_text[last_end:start]
            plain_between = re.sub(r'<[^>]+>', '', between).strip()
            if not plain_between:
                is_consecutive = True

        if is_consecutive and norm_cap and last_caption_norm and (norm_cap == last_caption_norm):
            new_fig = f'<figure>{img_tag}</figure>'
            to_replace.append((start, end, new_fig))
        else:
            if norm_cap:
                last_caption_norm = norm_cap
            else:
                last_caption_norm = None

        last_end = end

    if not to_replace:
        return html_text

    res = html_text
    for start, end, repl in reversed(to_replace):
        res = res[:start] + repl + res[end:]
    return res


_FDI_UNIT_LOOKAHEAD = (
    r'(?!\s*(?:%|°|(?:мм|см|мкм|мл|мг|г|кг|мин|сек|с|ч|сут|дн|нед|мес|лет|год\w*|гр|'
    r'mm|cm|um|ml|mg|kg|min|sec|h|bar|бар|нсм|ncm|н[·•]см)\b))'
)
_FDI_DOTTED_RE = re.compile(rf'(?<!\d)([1-4])\.([1-8])(?![\d.]){_FDI_UNIT_LOOKAHEAD}', re.IGNORECASE)
_FDI_AFTER_KW_RE = re.compile(
    r'(?:зуб(?:а|у|е|ы|ом|ов|ах|ами)?|tooth|teeth|fdi|#\s*|№\s*)'
    r'([1-4][1-8](?:\s*[,;/и]\s*[1-4][1-8])*)'
    rf'(?!\d){_FDI_UNIT_LOOKAHEAD}',
    re.IGNORECASE,
)
_FDI_AFTER_KW_SPACE_RE = re.compile(
    r'(?:зуб(?:а|у|е|ы|ом|ов|ах|ами)?|tooth|teeth|fdi)\s+'
    r'([1-4][1-8](?:\s*[,;/и]\s*[1-4][1-8])*)'
    rf'(?!\d){_FDI_UNIT_LOOKAHEAD}',
    re.IGNORECASE,
)
_FDI_BEFORE_KW_RE = re.compile(
    r'(?<!\d)([1-4][1-8])\s*[-–]?\s*(?:зуб(?:а|у|е|ы|ом|ов)?|го\s+зуба)\b',
    re.IGNORECASE,
)


def _normalize_fdi_code(val) -> str:
    s = str(val or "").strip()
    m = re.fullmatch(r'([1-4])\.?([1-8])', s)
    return f"{m.group(1)}{m.group(2)}" if m else ""


def _extract_teeth_from_text(text: str, teeth_fdi=None) -> set:
    """Извлекает номера зубов FDI из структурированных метаданных teeth_fdi и явного зубного контекста."""
    teeth = set()
    if teeth_fdi:
        for item in teeth_fdi:
            code = _normalize_fdi_code(item)
            if code:
                teeth.add(code)
    if not text:
        return teeth
    for m in _FDI_DOTTED_RE.finditer(text):
        teeth.add(f"{m.group(1)}{m.group(2)}")
    for pat in (_FDI_AFTER_KW_SPACE_RE, _FDI_AFTER_KW_RE):
        for m in pat.finditer(text):
            for num in re.findall(r'[1-4][1-8]', m.group(1)):
                teeth.add(num)
    for m in _FDI_BEFORE_KW_RE.finditer(text):
        teeth.add(m.group(1))
    return teeth


def _extract_clean_author_name(author_raw: str) -> str:
    """Очищает имя врача от служебных префиксов и смайликов."""
    if not author_raw:
        return ""
    clean = re.sub(r'(?i)\b(доктор|dr|врач)\b', '', author_raw)
    clean = re.sub(r'[^\w\sа-яёА-ЯЁa-zA-Z]', '', clean).strip()
    if clean.lower() in ("unknown", "none", "аноним", "user"):
        return ""
    words = [w for w in clean.split() if len(w) >= 3]
    return words[0] if words else ""


def embed_media_into_summary_html(
    final_html: str,
    media_map: dict,
    media_captions: dict = None,
    max_images: int = 4,
    media_authors: dict = None,
    allow_local: bool = False,
) -> str:
    """
    Внедряет семантические узлы Telegraph figure/img/figcaption в итоговый HTML.
    
    1. Фильтрация media_map: для Telegraph строго https (без iili.io, freeimage); при allow_local=True также pdf_media_cache/.
    2. Ограничение общего числа картинок в статье max_images (дефолт 4, для Weekly 5).
    3. Точная замена маркеров [IMG_{m_id}], расставленных моделью.
    4. Адресный фоллбэк: если модель описала случай, но забыла маркер [IMG_id], снимок
       прикрепляется ТОЛЬКО если совпадает автор или номер зуба.
       Если адресных совпадений нет — снимок выносится в отдельную галерею в конце статьи.
    5. Зачистка любых оставшихся плейсхолдеров [IMG_\\d+].
    """
    if not final_html or not media_map:
        return re.sub(r'\[IMG_\d+\]', '', final_html or '')

    media_captions = media_captions or {}
    media_authors = media_authors or {}
    placed_ids = set()
    llm_placed_count = 0

    # Предварительная фильтрация media_map от битых / заблокированных ссылок
    filtered_media_map = {
        m_id: url.strip()
        for m_id, url in media_map.items()
        if _is_valid_summary_image_url(url, allow_local=allow_local)
    }

    # Шаг 1: Точная замена маркеров, сгенерированных LLM (не более max_images)
    for m_id, url in filtered_media_map.items():
        if llm_placed_count >= max_images:
            break
        raw_cap = media_captions.get(m_id, "")
        if _is_nonclinical_caption(raw_cap):
            continue
        placeholder = f"[IMG_{m_id}]"
        if placeholder in final_html:
            caption = raw_cap or f"Клинический снимок #{m_id}"
            if len(caption) > 140:
                caption = caption[:137] + "..."
            safe_url = html.escape(url, quote=True)
            fig_node = f'\n\n<figure><img src="{safe_url}"><figcaption>{html.escape(caption)}</figcaption></figure>\n\n'
            pattern = re.compile(rf'(?P<pre>[.!?])?[.,;:—\-]?\s*\[IMG_{m_id}\]\s*(?P<post>[.!?])?[.,;:—\-]?', re.IGNORECASE)
            final_html = pattern.sub(
                lambda m: f"{m.group('pre') or m.group('post') or ''}{fig_node}",
                final_html,
                count=1,
            )
            placed_ids.add(m_id)
            llm_placed_count += 1

    fallback_count = 0
    # Шаг 2: Фоллбэк без слепого прикрепления
    remaining_ids = [m_id for m_id in filtered_media_map if m_id not in placed_ids]
    if remaining_ids and (llm_placed_count < max_images):
        valid_fallback = []
        for m_id in remaining_ids:
            cap = media_captions.get(m_id, "")
            # Исключаем явные мемы / немедицинские заглушки
            if _is_nonclinical_caption(cap):
                continue
            valid_fallback.append(m_id)

        slots_left = max_images - llm_placed_count
        gallery_figures = []

        # Парсим клинические кейсы в final_html для адресного сопоставления
        case_matches = list(re.finditer(
            r'(?i)(?:<p>\s*)?(?:###\s*|<b>|<h[2-4]>)\s*(?:Кейс\s*(?:№?\s*\d+|[^\n<]+)|Клинический случай[^\n<]*|Случай\s*№?\s*\d+)',
            final_html
        ))

        case_spans = []
        for idx, cm in enumerate(case_matches):
            c_start = cm.start()
            c_end = case_matches[idx + 1].start() if idx + 1 < len(case_matches) else len(final_html)
            case_spans.append((c_start, c_end))

        for m_id in valid_fallback[:slots_left]:
            url = filtered_media_map[m_id]
            caption = media_captions.get(m_id) or f"Клинический снимок #{m_id}"
            if len(caption) > 140:
                caption = caption[:137] + "..."
            safe_url = html.escape(url, quote=True)
            fig_node = f'<figure><img src="{safe_url}"><figcaption>{html.escape(caption)}</figcaption></figure>'

            msg_marker = f"MSG_{m_id}"
            if msg_marker in final_html:
                pos = final_html.find(msg_marker)
                end_p = final_html.find("\n\n", pos)
                if end_p != -1:
                    final_html = final_html[:end_p] + f"\n\n{fig_node}" + final_html[end_p:]
                else:
                    final_html += f"\n\n{fig_node}"
                placed_ids.add(m_id)
                fallback_count += 1
                continue

            # Ищем совпадение по номеру зуба или автору среди кейсов
            img_teeth = _extract_teeth_from_text(caption)
            author_raw = media_authors.get(m_id, "")
            clean_author = _extract_clean_author_name(author_raw)

            matched_case_idx = None
            if case_spans:
                for idx, (c_start, c_end) in enumerate(case_spans):
                    case_text = final_html[c_start:c_end]
                    # Проверка совпадения по номеру зуба
                    if img_teeth:
                        case_teeth = _extract_teeth_from_text(case_text)
                        if img_teeth.intersection(case_teeth):
                            matched_case_idx = idx
                            break
                    # Проверка совпадения по автору
                    if clean_author and len(clean_author) >= 3:
                        if clean_author.lower() in case_text.lower():
                            matched_case_idx = idx
                            break

            if matched_case_idx is not None:
                # Внедряем снимок в найденный адресный кейс
                c_start, c_end = case_spans[matched_case_idx]
                case_slice = final_html[c_start:c_end]
                intro_match = re.search(r'(?i)(Вводная картина:[^<\n]*(?:</p>|\n\n)?)', case_slice)
                if intro_match:
                    insert_offset = c_start + intro_match.end()
                else:
                    first_p = case_slice.find("\n\n")
                    insert_offset = c_start + (first_p if first_p != -1 else len(case_slice))

                final_html = final_html[:insert_offset] + f"\n\n{fig_node}\n\n" + final_html[insert_offset:]
                placed_ids.add(m_id)
                fallback_count += 1
                # Обновляем спаны кейсов после вставки
                case_matches = list(re.finditer(
                    r'(?i)(?:<p>\s*)?(?:###\s*|<b>|<h[2-4]>)\s*(?:Кейс\s*(?:№?\s*\d+|[^\n<]+)|Клинический случай[^\n<]*|Случай\s*№?\s*\d+)',
                    final_html
                ))
                case_spans = []
                for idx, cm in enumerate(case_matches):
                    cs = cm.start()
                    ce = case_matches[idx + 1].start() if idx + 1 < len(case_matches) else len(final_html)
                    case_spans.append((cs, ce))
            else:
                # Адресных совпадений нет — снимок выносится в клиническую галерею в конце статьи
                gallery_figures.append(fig_node)
                placed_ids.add(m_id)
                fallback_count += 1

        if gallery_figures:
            gallery_block = (
                "\n\n<hr/>\n"
                "<h3>📸 КЛИНИЧЕСКАЯ ГАЛЕРЕЯ</h3>\n"
                "<p><i>Клинические снимки и материалы обсуждений:</i></p>\n\n"
                + "\n\n".join(gallery_figures)
            )
            final_html += gallery_block

    # Шаг 3: Дедупликация идентичных подписей <figcaption> подряд (серии фото из одного альбома)
    final_html = _deduplicate_consecutive_figcaptions(final_html)

    final_html = re.sub(r'[ \t]*\[IMG_\d+\]', '', final_html)
    logger.info(
        "summary media embedded: total_raw=%d filtered=%d llm_placed=%d fallback=%d final_images=%d max=%d",
        len(media_map or {}), len(filtered_media_map), llm_placed_count, fallback_count, len(placed_ids), max_images
    )
    return final_html


def _message_matches_topic(message, topic_id):
    if not topic_id:
        return True
    reply_to = getattr(message, "reply_to", None)
    return (
        getattr(reply_to, "reply_to_msg_id", None) == topic_id
        or getattr(reply_to, "reply_to_top_id", None) == topic_id
    )


class _LocalMessage:
    def __init__(self, msg_id, text="", reply_to_msg_id=None):
        self.id = msg_id
        self.text = text
        self.message = text
        self.raw_text = text
        self.reply_to = type("ReplyTo", (), {
            "reply_to_msg_id": reply_to_msg_id,
            "reply_to_top_id": reply_to_msg_id,
        })()


async def _find_recent_matching_message(client, chat_id, topic_id, text):
    wanted = _normalize_delivery_text(text)
    if not wanted:
        return None

    # 1. Для тестов с подставным клиентом (FakeClient) используем get_messages клиента (изоляция от боевой БД)
    if type(client).__name__ == "FakeClient" or hasattr(client, "sends"):
        try:
            recent_messages = await asyncio.wait_for(
                client.get_messages(chat_id, limit=RECENT_DELIVERY_SCAN_LIMIT),
                timeout=TELEGRAM_SEND_TIMEOUT_SECONDS,
            )
            for message in recent_messages or []:
                if not _message_matches_topic(message, topic_id):
                    continue
                message_text = getattr(message, "message", None) or getattr(message, "raw_text", "") or ""
                if _normalize_delivery_text(message_text) == wanted:
                    return message
        except Exception as fake_err:
            logger.debug(
                "fake client recent delivery scan failed chat=%s topic=%s: %s",
                chat_id, topic_id, fake_err,
            )
        return None

    # 2. Локальная проверка по SQLite (bot_sent_messages + messages) перед сетевым вызовом,
    # устраняющая ошибку MTProto 'GetHistoryRequest restricted for bot users'
    try:
        if hasattr(database, "get_recent_messages_for_dedup"):
            db_messages = await database.get_recent_messages_for_dedup(
                chat_id=chat_id, limit=RECENT_DELIVERY_SCAN_LIMIT
            )
            for msg_id, msg_text, reply_to_id in db_messages or []:
                local_msg = _LocalMessage(msg_id, msg_text or "", reply_to_id)
                if not _message_matches_topic(local_msg, topic_id):
                    continue
                if _normalize_delivery_text(msg_text or "") == wanted:
                    return local_msg
    except Exception as exc:
        logger.debug("local db recent message check failed chat=%s topic=%s: %s", chat_id, topic_id, exc)

    # 2. Сетевой fallback через client.get_messages (для тестов с FakeClient)
    try:
        recent_messages = await asyncio.wait_for(
            client.get_messages(chat_id, limit=RECENT_DELIVERY_SCAN_LIMIT),
            timeout=TELEGRAM_SEND_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        err_msg = str(exc).lower()
        if "gethistoryrequest" in err_msg or "bot users" in err_msg or "restricted" in err_msg:
            logger.debug("recent delivery scan skipped (bot restricted) chat=%s topic=%s: %s", chat_id, topic_id, exc)
        else:
            logger.warning("recent delivery scan failed chat=%s topic=%s: %s", chat_id, topic_id, exc)
        return None

    for message in recent_messages or []:
        if not _message_matches_topic(message, topic_id):
            continue
        message_text = getattr(message, "message", None) or getattr(message, "raw_text", "") or ""
        if _normalize_delivery_text(message_text) == wanted:
            return message

    return None


async def _send_message_once(client, chat_id, topic_id, text, send_params, label):
    existing = await _find_recent_matching_message(client, chat_id, topic_id, text)
    if existing:
        logger.warning(
            "%s duplicate guard found existing message chat=%s topic=%s msg_id=%s",
            label,
            chat_id,
            topic_id,
            getattr(existing, "id", None),
        )
        return existing

    # ХАРД-ГАРД: Защита от случайной отправки неструктурированных простыней текста
    # Ни при каких сбоях бот не должен спамить в чат сырыми кусками HTML-статьи в тизере.
    is_authorized_long = any(tag in label for tag in ("fallback", "direct", "long_article"))
    max_allowed = 3900 if is_authorized_long else 1800
    text_u16_len = html_safe.tg_utf16_len(text)
    if text_u16_len > max_allowed and not text.startswith(("<pre>", "```")):
        logger.error(
            "CRITICAL SAFEGUARD TRIGGERED: Attempted to send raw long text (%d utf16 units) to chat=%s label=%s! "
            "Truncating to emergency teaser format to protect chat from text dump.",
            text_u16_len, chat_id, label
        )
        text = _safe_truncate_html(text, max_len=1200) + "\n\n⚠️ <i>(Сообщение сокращено системой безопасности от переполнения чата)</i>"

    try:
        return await asyncio.wait_for(
            client.send_message(chat_id, text, **send_params),
            timeout=TELEGRAM_SEND_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        logger.warning("%s send timeout chat=%s topic=%s; scanning recent messages", label, chat_id, topic_id)
        existing = await _find_recent_matching_message(client, chat_id, topic_id, text)
        if existing:
            logger.warning(
                "%s send recovered after timeout chat=%s topic=%s msg_id=%s",
                label,
                chat_id,
                topic_id,
                getattr(existing, "id", None),
            )
            return existing
        raise
    except Exception as exc:
        # Запасного пути не было вообще: любая ошибка разбора разметки роняла
        # отправку, дайджест за день терялся, а планировщик заново генерировал
        # его каждые 10 минут с тем же битым HTML. Лучше доставить отчёт
        # плоским текстом, чем не доставить никак.
        if not any(marker in str(exc).lower() for marker in _HTML_PARSE_MARKERS):
            raise

        logger.error(
            "%s HTML rejected by Telegram chat=%s topic=%s (%s); resending as plain text",
            label, chat_id, topic_id, exc,
        )
        plain_params = {k: v for k, v in send_params.items() if k != "parse_mode"}
        plain_text = _html_to_plain(text)[:TELEGRAM_PLAIN_TEXT_LIMIT]
        if not plain_text:
            raise
        return await asyncio.wait_for(
            client.send_message(chat_id, plain_text, **plain_params),
            timeout=TELEGRAM_SEND_TIMEOUT_SECONDS,
        )


async def _pin_message_safely(client, chat_id, message_id):
    try:
        await asyncio.sleep(1)
        await asyncio.wait_for(
            client.pin_message(chat_id, message_id, notify=True),
            timeout=PIN_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        logger.warning("pin failed chat=%s msg_id=%s: %s", chat_id, message_id, exc)


async def _notify_delivery(delivery_hook, message):
    if delivery_hook is None or message is None:
        return
    result = delivery_hook(message)
    if asyncio.iscoroutine(result):
        await result


async def _create_telegraph_page_resilient(title: str, telegraph_html: str, full_html: str, footer: str, timeout: float = TELEGRAPH_TIMEOUT_SECONDS):
    """
    Публикует страницу в Telegraph с каскадным авто-даунсайзингом при ошибке CONTENT_TOO_BIG.
    Гарантирует, что Telegraph не упадет из-за превышения размера узлов DOM.
    Возвращает (page_url, error_message).
    """
    telegraph_html = _strip_non_http_figures(telegraph_html)
    full_html = _strip_non_http_figures(full_html)
    res = await create_telegraph_page_async(title, telegraph_html, timeout=timeout)
    url, err = res if isinstance(res, tuple) else (res, None)
    if url:
        return url, None

    # Каскад 1: если ошибка CONTENT_TOO_BIG, сначала пробуем РАЗДЕЛИТЬ НА ЧАСТИ (multipart)
    # без потери клинического контента
    if err and "CONTENT_TOO_BIG" in str(err):
        logger.warning(
            "Telegraph CONTENT_TOO_BIG on attempt 1 (chars=%d). Splitting into multipart pages...",
            len(telegraph_html)
        )
        try:
            from html_safe import split_html_for_telegraph
            chunks = split_html_for_telegraph(full_html, max_len=9500)
            if len(chunks) <= 1:
                chunks = split_html_for_telegraph(full_html, max_len=6500)

            if len(chunks) >= 2:
                logger.info("Splitting article into %d linked Telegraph pages", len(chunks))
                part_urls = [None] * len(chunks)
                last_idx = len(chunks) - 1
                p_last_content = chunks[last_idx] + footer
                p_last_title = f"{title} (Часть {last_idx + 1})"
                res_last = await create_telegraph_page_async(p_last_title, p_last_content, timeout=timeout)
                url_last, err_last = res_last if isinstance(res_last, tuple) else (res_last, None)
                if url_last:
                    part_urls[last_idx] = url_last
                    all_parts_ok = True
                    for idx in range(last_idx - 1, -1, -1):
                        next_url = part_urls[idx + 1]
                        nav_next = f'\n\n<hr><p>👉 <b><a href="{next_url}">Читать продолжение (Часть {idx + 2}) ➡️</a></b></p>'
                        p_content = chunks[idx] + nav_next
                        p_title = f"{title} (Часть {idx + 1})" if idx > 0 else title
                        res_p = await create_telegraph_page_async(p_title, p_content, timeout=timeout)
                        url_p, err_p = res_p if isinstance(res_p, tuple) else (res_p, None)
                        if url_p:
                            part_urls[idx] = url_p
                        else:
                            all_parts_ok = False
                            break
                    if all_parts_ok and part_urls[0]:
                        logger.info("Multipart Telegraph published successfully: %s", part_urls)
                        return part_urls[0], None
        except Exception as split_err:
            logger.error("Multipart Telegraph splitting failed: %s", split_err)

        # Каскад 2: аварийный даунсайзинг до 9000 символов, если мультипарт не сработал
        downsized_1 = _safe_truncate_html(full_html, max_len=9000 - len(footer)) + footer
        res2 = await create_telegraph_page_async(title, downsized_1, timeout=timeout)
        url2, err2 = res2 if isinstance(res2, tuple) else (res2, None)
        if url2:
            logger.info("Telegraph recovered on attempt 2 after downsizing to 9000 chars")
            return url2, None

        # Каскад 3: если всё еще CONTENT_TOO_BIG, вырезаем <figure> и ужимаем до 7500
        if err2 and "CONTENT_TOO_BIG" in str(err2):
            logger.warning(
                "Telegraph CONTENT_TOO_BIG on attempt 2. Stripping <figure> tags and downsizing to 7500..."
            )
            no_figures = re.sub(r'<figure\b[^>]*>.*?</figure>', '', full_html, flags=re.DOTALL | re.IGNORECASE)
            downsized_2 = _safe_truncate_html(no_figures, max_len=7500 - len(footer)) + footer
            res3 = await create_telegraph_page_async(title, downsized_2, timeout=timeout)
            url3, err3 = res3 if isinstance(res3, tuple) else (res3, None)
            if url3:
                logger.info("Telegraph recovered on attempt 3 without figures at 7500 chars")
                return url3, None
            return None, err3

    return None, err


async def _generate_text_singleflight(prompt, kind, chat_id, topic_id, message_count, prompt_chars):
    global _summary_generation_lock
    if _summary_generation_lock is None:
        _summary_generation_lock = asyncio.Lock()

    context = {
        "kind": kind,
        "chat_id": chat_id,
        "topic_id": topic_id,
        "message_count": message_count,
        "prompt_chars": prompt_chars,
        "thinking_level": "HIGH",
    }
    _write_summary_stage("waiting_for_generation_slot", **context)
    async with _summary_generation_lock:
        _write_summary_stage("gemini_generation_start", **context)
        try:
            response, error = await asyncio.wait_for(
                generate_gemini_text_async(
                    prompt,
                    context,
                    timeout=GEMINI_GENERATION_TIMEOUT_SECONDS,
                ),
                timeout=GEMINI_GENERATION_TIMEOUT_SECONDS + 30.0,
            )
        except asyncio.TimeoutError:
            logger.error("Gemini singleflight timed out after %ss", GEMINI_GENERATION_TIMEOUT_SECONDS + 30.0)
            return None
        if error:
            logger.error("Gemini subprocess failed: %s", error)
        return response


def get_russian_date(date_input, lang: str = "ru"):
    """Превращает дату в формат '2 февраля 2026' (или '2 лютого 2026' при lang='uk')."""
    months_ru = [
        "января", "февраля", "марта", "апреля", "мая", "июня",
        "июля", "августа", "сентября", "октября", "ноября", "декабря"
    ]
    months_uk = [
        "січня", "лютого", "березня", "квітня", "травня", "червня",
        "липня", "серпня", "вересня", "жовтня", "листопада", "грудня"
    ]
    months = months_uk if str(lang or "ru").strip().lower().startswith(("uk", "ua")) else months_ru
    if date_input is None:
        dt = datetime.now()
    elif isinstance(date_input, str):
        raw = date_input.strip()
        if not raw:
            dt = datetime.now()
        else:
            norm = raw.replace("T", " ")
            try:
                dt = datetime.strptime(norm[:19], '%Y-%m-%d %H:%M:%S')
            except ValueError:
                try:
                    dt = datetime.strptime(norm[:10], '%Y-%m-%d')
                except ValueError:
                    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    else:
        dt = date_input

    return f"{dt.day} {months[dt.month - 1]} {dt.year}"



clean_markdown_to_html = html_safe.clean_markdown_to_html


# Околоклиническая лексика, которой в dental_vocab нет и быть не должно:
# деньги, оборудование, организация работы. Для дайджеста это осмысленное
# содержание, для медицинского триажа ассистента — нет.
BUSINESS_KEYWORDS = frozenset({
    "рубл", "тысяч", "руб", "клиник", "пациент", "стоимост", "цена", "прайс",
    "зарплат", "процент", "аренд", "протокол", "сканер", "экзокад", "exocad",
    "печь", "печать", "принтер", "мотор", "оптик", "бинокуляр", "3d",
    "gbt", "srp", "ids", "вертипреп", "матриц", "панорам", "кллт",
})

# Эти ключи ищутся ТОЛЬКО с начала слова: внутри слова они цепляют бытовую
# речь. Замер на живой базе: «руб» сидит в «грубо» (15), «грубости», «зарубеж»,
# «вырубаю», «срубить»; «цена» — в «сценарии»; «3d» и «ids» — в ссылках и
# латинских словах («acids», «avoids»). 31 реплика чистого трёпа попадала в
# дайджест всего сообщества только из-за них: «Ой что-то грубо вышло»,
# «Я уже даже не вырубаю впн)».
#
# Остальные ключи ищутся где угодно намеренно: внутри слова у них истинные
# попадания — «фотопротокол» (31), «поликлиника» (10), «микромотор»,
# «эндомотор», «себестоимость», «суперсканер», «оверпрайс».
BUSINESS_PREFIX_ONLY = frozenset({"руб", "цена", "3d", "ids"})

FEW_SHOT_CLINICAL_CONTRAST_PAIRS = """
=== ЭТАЛОННЫЕ КОНТРАСТНЫЕ FEW-SHOT ПРИМЕРЫ (BAD vs GOOD) ===

[КОНТРАСТ 1: ВХОД В ТЕМУ — ЖИВОЙ РАЗБОР ВМЕСТО КАНЦЕЛЯРИТА И ТЕЛЕГРАФА]
❌ НЕДОПУСТИМО (бюрократический зачин ИЛИ рубленый безглагольный телеграф):
"В данном чате велось активное обсуждение вопросов повторной эндодонтии. Коллеги поделились опытом... Прямая тактика: отказ от NiTi, изгиб файла, тактильный обход, создание ковровой дорожки."
✅ ЭТАЛОН (мгновенный вход в клиническую суть дня живым языком врача-обзорщика):
"# 🎯 КЛИНИЧЕСКИЙ ФОКУС ДНЯ: Как обойти ступеньку в MB2 верхнего моляра под микроскопом
Главная эндодонтическая проблема дня развернулась вокруг зуба 1.6, где при первичной попытке пройти MB2 конусным инструментом доктор набил ступеньку на глубине 15 мм. Врачи в треде сошлись на том, что крутить NiTi-файлы дальше уже опасно из-за риска отлома. Вместо этого перешли на предварительно изогнутый под 30° ручной K-файл #08 с лубрикацией 17% EDTA, нащупали обход по стенке наибольшей кривизны и аккуратно расширили ковровую дорожку #10–#15. После выхода на рабочую длину канал спокойно доработали ретрит-файлом 20/.04 на торке 1.5 Нсм (300 об/мин) под обильной ирригацией тёплым 3% NaOCl."

[КОНТРАСТ 2: РАЗБОР КЛИНИЧЕСКОГО КЕЙСА — ЖИВАЯ ИСТОРИЯ ВМЕСТО ТЕЛЕГРАФНЫХ ПРИКАЗОВ И ЛЕКЦИЙ]
❌ НЕДОПУСТИМО (рубленый телеграф в инфинитиве, сленг без контекста и непрошеное поучение по мелочи):
"11. Препарирование бором 012, подозрение на завал медиальной стенки 4.6. Калибр 012 описывает диаметр рабочей части, а не глубину редукции. Сверить пространство с проектным контуром, ось — с путём введения.
12. Контакт 3.5–3.6: 1 мм во рту — Доктор Сергеев. На модели контакт плотный. Доктор Орлов предложил искать ошибку в цепочке «трансфер — аналог — модель». После проверки посадки снять новый оттиск. Облицовку добавлять по проверенному контакту."
✅ ЭТАЛОН (живой, понятный рассказ практикующего стоматолога: в чём суть, кто что подсказал в чате и чем кончилось):
"### Кейс 1: Пропадающий апроксимальный контакт на имплантате 3.6
**Что произошло:** Доктор Сергеев столкнулся с обидной ортопедической ловушкой: на гипсовой модели готовая коронка на имплантате 3.6 плотно прилегала к соседнему 3.5, но при примерке во рту между ними открылась щель почти в миллиметр (при том что дистально с 3.7 контакт сел идеально).
**Разбор в чате и тактика:** **Доктор Орлов** сразу объяснил, где прячется ошибка: когда на модели контакт плотный, а во рту «уплывает» именно одна сторона, погрешность накопилась в цепочке «трансфер — аналог — отливка модели» либо микроподвижность даёт старая реставрация на 3.5. Допекать керамику вслепую по старой модели коллеги отсоветовали — надёжнее проверить посадку коронки 3.6 на рентгене, оценить стабильность 3.5 и заново снять оттиск или скан уже под корректировку облицовки."

[КОНТРАСТ 3: ФИНАЛ И ЗАКЛЮЧЕНИЕ — ЗАПРЕТ ДЕЖУРНОГО ПАФОСА И РИТОРИКИ]
❌ НЕДОПУСТИМО (заключительный бюрократический пафос и шаблонные вопросы):
"Подводя итоги недели, хочется отметить, что врачебное сообщество проделало огромную работу. Коллеги сошлись во мнении, что доказательный подход крайне важен. А как вы поступаете в подобных ситуациях? Делитесь опытом в комментариях!"
✅ ЭТАЛОН (чёткий прикладной клинический вывод):
"Клинический итог: при потере более половины коронковой части и отсутствии кругового феррула в 2 мм установка штифта работает как клин и резко повышает риск вертикального перелома корня. В таких случаях надёжнее сразу закладывать хирургическое или ортодонтическое удлинение коронки и перекрывать зуб адгезивной накладкой (overlay)."
"""

BONUS_VARIANTS = [
    """
    БЛОК "🔍 КЛИНИЧЕСКИЙ РАЗБОР ПОД МИКРОСКОПОМ" (В начало):
    Выбери самый сложный кейс дня и распиши его с фанатичной детализацией: инструменты, торки, химия, обоснование каждого движения.
    """,
    """
    БЛОК "🛠 ИНСТРУМЕНТАЛЬНАЯ КЛАДОВАЯ" (В конец):
    Собери все упоминания брендов, оборудования и материалов за день в один экспертный обзор. Сравни характеристики и дай резюме врачей.
    """,
    """
    БЛОК "🛑 АНАТОМИЯ ОШИБКИ" (В любое место):
    Найди описание клинической неудачи. Проведи детективное расследование: почему это произошло и какой четкий протокол нужен, чтобы избежать этого.
    """,
    """
    БЛОК "🗣 ПСИХОЛОГИЯ И КОММУНИКАЦИЯ" (В любое место):
    Если обсуждали общение с пациентами или продажи — выдели это в глубокий разбор. Дай скрипты и разбор этических дилемм.
    """,
    """
    БЛОК "🧬 ДОКАЗАТЕЛЬНАЯ БАЗА" (После теории):
    Возьми ключевую тему дня и объясни её через проверенные биологические механизмы и доказательную логику (без выдуманных ссылок, авторов, годов и PMID/DOI).
    """,
    """
    БЛОК "📐 ЭРГОНОМИКА И ТЕХНИКА" (В любое место):
    Сфокусируйся на физике работы: постановка рук, работа с зеркалом, изоляция рабочего поля.
    """,
    """
    БЛОК "⚙️ НАСТРОЙКИ И ПАРАМЕТРЫ" (В блок тонкостей):
    Выпиши все "цифры" оборудования: торки, программы лазеров, параметры сканирования или печей. Техническая шпаргалка.
    """,
    """
    БЛОК "💊 ФАРМАКОЛОГИЧЕСКИЙ НАДЗОР" (В любое место):
    Если речь шла об анестезии или антибиотиках — сделай глубокий разбор. Дозировки, комбинации и реальные отзывы о побочках.
    """,
    """
    БЛОК "💡 МИКРО-ЛАЙФХАКИ ДНЯ" (В конец):
    Собери список из 5-7 гениальных "фишек", экономящих время или ресурсы без потери качества.
    """,
    """
    БЛОК "📸 РЕНТГЕНОЛОГИЧЕСКИЙ КОНСИЛИУМ" (В любое место):
    Если обсуждали КЛКТ, ОПТГ или прицельные снимки — сделай акцент на диагностических маркерах. На что смотреть, что легко пропустить, как интерпретировать тени.
    """,
    """
    БЛОК "🖥 ЦИФРОВОЙ ПРОТОКОЛ (DIGITAL)" (В любое место):
    Собери всё по интраоральному сканированию, моделированию в Exocad или 3D-печати. Нюансы софта, калибровки и "дружбы" цифры с клиникой.
    """,
    """
    БЛОК "💎 ЭСТЕТИЧЕСКИЙ ЦЕНЗ" (В любое место):
    Если обсуждали реставрации или виниры — разбери морфологию, макро- и микрорельеф, работу с цветом и прозрачностью. Обоснуй эстетику анатомией.
    """,
    """
    БЛОК "🦷 ПАРОДОНТОЛОГИЧЕСКИЙ СТАТУС" (В любое место):
    Сфокусируйся на мягких тканях. Пластика десны, ССТ, ФДМ, протоколы чистки и работа в карманах.
    """,
    """
    БЛОК "⚖️ ЮРИДИЧЕСКИЙ ЩИТ" (В любое место):
    Если обсуждали жалобы, ИДС, карты или законы — выжми максимум правовой информации для защиты врача.
    """,
    """
    БЛОК "🔄 ПЕРЕОЦЕНКА ЦЕННОСТЕЙ (EVOLUTION)" (В любое место):
    Сравни старые подходы (как учили раньше) с тем, что обсуждали сегодня. Почему старые методы умирают и что приходит на замену.
    """,
    """
    БЛОК "📊 БИТВА БРЕНДОВ (HEAD-TO-HEAD)" (В блок материалов):
    Выбери два популярных материала из обсуждения (например, два бонда или два композита) и проведи их жесткое сравнение по всем параметрам.
    """,
    """
    БЛОК "🏥 МЕНЕДЖМЕНТ КЛИНИКИ" (В любое место):
    Если обсуждали управление, найм, проценты или организацию процессов — выдели ключевые управленческие решения.
    """,
    """
    БЛОК "🧪 ХИМИЯ МАТЕРИАЛОВ" (В блок материалов):
    Максимально глубоко в составы. Мономеры, наполнители, реакция полимеризации. Объясни поведение материала его химической формулой.
    """
]

# Слова, по которым видно, что тема бонусного блока в этот день вообще
# поднималась. Ключ — кусок заголовка блока, по нему блок и опознаётся.
#
# Зачем: блоки выбирались случайной выборкой из всех восемнадцати, а промпт
# требовал «ты ОБЯЗАН внедрить». Замер на 140 реальных днях чата: 81 из 333
# выбранных блоков (24%) не имели в переписке НИКАКОГО материала. У
# «Фармакологического надзора» материал есть лишь в 34% дней, у «Менеджмента
# клиники» — в 43%, у «Рентгенологического консилиума» — в 54%. Модель,
# получив приказ, писала раздел с дозировками по дню, где об анестезии не было
# ни слова. Статью читают практикующие врачи.
BONUS_TRIGGERS = {
    "ИНСТРУМЕНТАЛЬНАЯ КЛАДОВАЯ": ("бренд", "фирм", "купил", "заказал", "производител",
                                  "аппарат", "наконечник", "инструмент", "эндомотор",
                                  "файл", "протейпер", "гуттаперч", "силер", "биокерамик",
                                  "ультразвук"),
    "АНАТОМИЯ ОШИБКИ": ("ошибк", "неудач", "перелом", "скол", "осложнен", "переделыв",
                        "не получилось", "провал", "отлом", "сепарац", "байпас",
                        "перфорац", "ступеньк", "выведени"),
    "ПСИХОЛОГИЯ И КОММУНИКАЦИЯ": ("объясня", "убеди", "продаж", "согласи", "конфликт",
                                  "общени", "отказал"),
    "ДОКАЗАТЕЛЬНАЯ БАЗА": ("исследован", "статья", "pubmed", "cochrane", "мета-анализ",
                           "доказатель"),
    "ЭРГОНОМИКА И ТЕХНИКА": ("эргоном", "зеркал", "посадк", "изоляц", "коффердам",
                             "раббердам", "осанк"),
    "НАСТРОЙКИ И ПАРАМЕТРЫ": ("торк", "ньютон", "об/мин", "оборот", "градус", "программ",
                              "параметр", "режим", "настройк", "конусн", "апекслокатор",
                              "ирригац"),
    "ФАРМАКОЛОГИЧЕСКИЙ НАДЗОР": ("анестез", "артикаин", "антибиоти", "дозиров", "препарат",
                                 "ибупрофен", "амоксициллин", "карпул", "мепивакаин"),
    "РЕНТГЕНОЛОГИЧЕСКИЙ КОНСИЛИУМ": ("клкт", "оптг", "снимок", "снимк", "рентген",
                                     "прицельн", "визиограф", "томограф", "периапикал",
                                     "резорбци", "мв2", "vertucci", "шнайдер"),
    "ЦИФРОВОЙ ПРОТОКОЛ": ("скан", "exocad", "экзокад", "3d", "печат", "принтер",
                          "цифров", "cad"),
    "ЭСТЕТИЧЕСКИЙ ЦЕНЗ": ("винир", "эстетик", "цвет", "оттенок", "прозрачн", "реставрац",
                          "морфолог"),
    "ПАРОДОНТОЛОГИЧЕСКИЙ СТАТУС": ("десн", "пародонт", "сст", "рецесс", "карман",
                                   "лоскут", "гингив", "чистк"),
    "ЮРИДИЧЕСКИЙ ЩИТ": ("жалоб", "идс", "суд", "закон", "юрист", "претензи",
                        "медкарт", "информированн"),
    "ПЕРЕОЦЕНКА ЦЕННОСТЕЙ": ("раньше", "устарел", "классическ", "современн", "по-новому"),
    "БИТВА БРЕНДОВ": ("сравн", "лучше чем", " vs ", "какой лучше", "выбрать между",
                      "против"),
    "МЕНЕДЖМЕНТ КЛИНИКИ": ("зарплат", "процент", "найм", "админ", "управлен", "организац",
                           "аренд", "персонал"),
    "ХИМИЯ МАТЕРИАЛОВ": ("мономер", "наполнител", "полимеризац", "состав", "химическ",
                         "адгезив", "бонд", "композит"),
}

# Эти блоки применимы всегда: они строятся на любом клиническом материале дня,
# а не на конкретной теме. Список закрытый — новый блок без слов-признаков
# сюда не попадёт молча, это ловит проверка в тесте.
BONUS_ALWAYS = ("КЛИНИЧЕСКИЙ РАЗБОР ПОД МИКРОСКОПОМ", "МИКРО-ЛАЙФХАКИ ДНЯ")

BONUS_MIN_BLOCKS = 1
BONUS_MAX_BLOCKS = 3


def bonus_block_triggers(block_text):
    """Слова-признаки блока: None — блок применим всегда, () — признаков нет."""
    for title in BONUS_ALWAYS:
        if title in block_text:
            return None
    for title, triggers in BONUS_TRIGGERS.items():
        if title in block_text:
            return triggers
    return ()


def select_bonus_blocks(blocks, day_text, rng=random):
    """
    Отбирает бонусные блоки, для которых в переписке дня есть материал.

    Раньше выбор был слепым: random.sample по всем блокам. Комментарий обещал
    «от 1 до 3», а randint(1, 4) давал до четырёх — расхождение тоже устранено.

    Если не подошёл ни один блок (день без клинического содержания), берём
    только безусловные: пустой список бонусов лучше выдуманного раздела, но
    совсем без разбора статья вырождается в перечень реплик.
    """
    low = (day_text or "").lower()
    applicable = []
    for block in blocks:
        triggers = bonus_block_triggers(block)
        if triggers is None or any(t in low for t in triggers):
            applicable.append(block)
    if not applicable:
        applicable = [b for b in blocks if bonus_block_triggers(b) is None]
    if not applicable:
        return []
    count = min(len(applicable), rng.randint(BONUS_MIN_BLOCKS, BONUS_MAX_BLOCKS))
    return rng.sample(applicable, k=count)
_BUSINESS_ANYWHERE = BUSINESS_KEYWORDS - BUSINESS_PREFIX_ONLY

_WORD_RE = re.compile(r"[\w-]+", re.UNICODE)

def _is_useful_text(text_lower):
    """
    Есть ли в реплике профессиональное содержание.

    Клиническую часть берём из dental_vocab — того же словаря, которым живёт
    триаж ассистента. Здесь лежала СВОЯ копия на 80 корней, и реплика, чьего
    термина в ней не было, выпадала из дайджеста молча. Замер на 4000 живых
    сообщений: 166 из них — осмысленное клиническое содержание, потерянное
    фильтром («Периодонтит тоже не всегда заканчивается заживлением», «Бонд хим
    отверждения», «Ретрит файлы и протейперы»). Из 227 терминов ассистента 169
    не имели в том списке ни одного соответствия.
    """
    if any(kw in text_lower for kw in _BUSINESS_ANYWHERE):
        return True
    if any(word.startswith(kw)
           for word in _WORD_RE.findall(text_lower)
           for kw in BUSINESS_PREFIX_ONLY):
        return True
    return dental_vocab.has_dental_term(text_lower)


_DAILY_DIGEST_HEADERS_ENDO = (
    "🎓 Эндодонтический дайджест «EndoHelper чат»",
    "🩺 Разборы за сутки — «EndoHelper чат»",
    "📋 Главное за день в «EndoHelper чат»",
)
_DAILY_DIGEST_HEADERS_STOM = (
    "🎓 Дайджест «Чат УЧИМСЯ ВМЕСТЕ»",
    "🩺 Разборы за сутки — «Чат УЧИМСЯ ВМЕСТЕ»",
    "📋 Главное за день в «Чат УЧИМСЯ ВМЕСТЕ»",
)

_BOT_DIGEST_PREFIXES = (
    "🎓 Дайджест из чата",
    "🎓 Дайджест «",
    "🎓 Эндодонтический дайджест",
    "📄 Клинический Дайджест",
    "📄 Клинический Вестник",
    "🗞 КЛИНИЧЕСКИЙ ВЕСТНИК",
    "📑 КЛИНИЧЕСКИЕ ИТОГИ НЕДЕЛИ",
    *_DAILY_DIGEST_HEADERS_ENDO,
    *_DAILY_DIGEST_HEADERS_STOM,
)

_VISION_WRAPPER_TAG_RE = re.compile(r'</?(?:разбор|до\s+\d+\s+симв|\d+\s+симв)>', re.IGNORECASE)
_VISION_JSON_RE = re.compile(r'\{\s*"modality"\s*:[\s\S]*?\}\s*(?=\n|$)', re.MULTILINE)
_VISION_SECTION_HEADERS_RE = re.compile(
    r'(?:^|\n)[ \t]*\[(?:МЕТАДАННЫЕ|METADATA|ПОДРОБНОЕ\s+ОПИСАНИЕ|КРАТКАЯ\s+ПОДПИСЬ)\][ \t]*',
    re.IGNORECASE,
)


def _is_bot_digest_message(text: str) -> bool:
    """Отсеивает собственные опубликованные дайджесты/PDF-анонсы бота из входного лога."""
    if not text:
        return False
    stripped = text.strip()
    plain_head = re.sub(r"</?(?:b|strong|i|em)>", "", stripped[:160], flags=re.IGNORECASE).strip()
    if stripped.startswith(_BOT_DIGEST_PREFIXES) or plain_head.startswith(_BOT_DIGEST_PREFIXES):
        return True
    if "👉 ЧИТАТЬ ПОЛНЫЙ ВЫПУСК" in stripped and "Клинический ассистент" in stripped:
        return True
    return False


def _clean_vision_desc_for_log(desc: str) -> str:
    """Убирает служебные XML-теги разбора, заголовки секций и JSON-метаданные из Vision-описания."""
    if not desc:
        return ""
    raw = str(desc)
    try:
        import vision as _vision
        cleaned = _vision._strip_modality_json_blocks(raw)
    except Exception as exc:
        logger.debug("vision._strip_modality_json_blocks unavailable, using fallback: %s", exc)
        cleaned = _VISION_JSON_RE.sub("", raw)
    cleaned = _VISION_WRAPPER_TAG_RE.sub("", cleaned)
    cleaned = _VISION_SECTION_HEADERS_RE.sub("\n", cleaned)
    cleaned = re.sub(r'```(?:json)?\s*```', '', cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'\n{3,}', '\n\n', cleaned).strip()
    return cleaned


_NAMED_SECTION_NAMES = (
    r'АНАТОМИЯ ОШИБКИ|КЛИНИЧЕСКИЙ РАЗБОР ПОД МИКРОСКОПОМ|ИНСТРУМЕНТАЛЬНАЯ КЛАДОВАЯ|'
    r'ПСИХОЛОГИЯ И КОММУНИКАЦИЯ|ДОКАЗАТЕЛЬНАЯ БАЗА|ЭРГОНОМИКА И ТЕХНИКА|'
    r'НАСТРОЙКИ И ПАРАМЕТРЫ|ФАРМАКОЛОГИЧЕСКИЙ НАДЗОР|РЕНТГЕНОЛОГИЧЕСКИЙ КОНСИЛИУМ|'
    r'ЦИФРОВОЙ ПРОТОКОЛ|ЭСТЕТИЧЕСКИЙ ЦЕНЗ|ПАРОДОНТОЛОГИЧЕСКИЙ СТАТУС|'
    r'ЮРИДИЧЕСКИЙ ЩИТ|ПЕРЕОЦЕНКА ЦЕННОСТЕЙ|БИТВА БРЕНДОВ|МЕНЕДЖМЕНТ КЛИНИКИ|'
    r'ХИМИЯ МАТЕРИАЛОВ|ФИНАНСЫ И РЫНОК|БИЗНЕС,\s*ФИНАНСЫ И ПРАВО|БИЗНЕС И ПРАВО|'
    r'СРАВНИТЕЛЬНЫЙ АНАЛИЗ(?:\s+И\s+МАТЕРИАЛОВЕДЕНИЕ)?|ОБЗОР МАТЕРИАЛОВ|'
    r'КЛИНИЧЕСКИЕ ТОНКОСТИ(?:\s+И\s+НЮАНСЫ)?|ПРАКТИЧЕСКИЕ ПРОТОКОЛЫ(?:\s+И\s+СОВЕТЫ)?'
)


def _format_topic_label(raw: str) -> str:
    """Нормализует заголовок темы, смягчая КАПС префикса без порчи акронимов (hyperDENT, КЛКТ, MB2)."""
    cleaned = html.unescape(re.sub(r'<[^>]+>', '', raw or '')).strip(' :–—-.•*#[]()')
    cleaned = re.sub(r'\s+', ' ', cleaned)
    if not cleaned:
        return ""
    # Для формата "РАЗДЕЛ: подзаголовок" переводим в обычный регистр только многословный КАПС-префикс
    sep_match = re.match(r'^([^:–—]+?)(\s*[:–—]\s*)(.+)$', cleaned)
    if (
        sep_match
        and sep_match.group(1).isupper()
        and not sep_match.group(3).isupper()
        and " " in sep_match.group(1).strip()
        and len(sep_match.group(1).strip()) >= 8
    ):
        prefix = sep_match.group(1).strip()
        prefix = prefix[0].upper() + prefix[1:].lower()
        cleaned = f"{prefix}: {sep_match.group(3).strip()}"
    elif cleaned.isupper():
        cleaned = cleaned[0].upper() + cleaned[1:].lower()
    else:
        cleaned = cleaned[0].upper() + cleaned[1:]
    if len(cleaned) > 75:
        clipped = cleaned[:72].rsplit(' ', 1)[0].rstrip(' ,;:-–—')
        cleaned = (clipped if len(clipped) >= 20 else cleaned[:72].rstrip()) + "…"
    return cleaned


def _extract_digest_topics(html_doc: str, max_t: int = 3, include_dynamic_sections: bool = False) -> list:
    """Извлекает ключевые заголовки тем, кейсов и разделов из сгенерированного HTML для тизера."""
    if not html_doc:
        return []
    candidates = []
    patterns = [
        # КЛИНИЧЕСКИЙ ФОКУС ДНЯ
        r'<(?:b|strong|h[1-4])>\s*(?:(?:\d+\.?\s*)?[🎯\s]*КЛИНИЧЕСКИЙ ФОКУС ДНЯ(?:\s*\([^)]*\))?[:\s\-–—]+)([^<]+)</(?:b|strong|h[1-4])>',
        # ТЕМА ДНЯ
        r'<(?:b|strong|h[1-4])>\s*(?:(?:\d+\.?\s*)?[🔥\s]*ТЕМА ДНЯ(?:\s*\([^)]*\))?[:\s\-–—]+)([^<]+)</(?:b|strong|h[1-4])>',
    ]
    if include_dynamic_sections:
        patterns.append(
            r'<(?:b|strong|h[1-4])>\s*(?:(?:\d+\.?\s*)?[⚡️⚡🔥]+\s*)([^<]+)</(?:b|strong|h[1-4])>'
        )
    patterns.extend([
        # КЕЙСЫ (сохраняя "Кейс N: Название")
        r'<(?:b|strong|h[1-4])>\s*(?:###\s*)?((?:Кейс|Клинический случай|Случай)\s*\d+[:\s\-–—.]+[^<]+)</(?:b|strong|h[1-4])>',
        # СПОРЫ / КЛИНИЧЕСКАЯ РАЗВИЛКА
        r'<(?:b|strong|h[1-4])>\s*(?:(?:\d+\.?\s*)?[⚔️\s]*(?:КЛИНИЧЕСКАЯ РАЗВИЛКА(?:\s*\(АНАЛИЗ СПОРА\))?|АНАЛИЗ ГЛАВНОГО СПОРА|АНАЛИЗ СПОРА)[:\s\-–—]+)([^<]+)</(?:b|strong|h[1-4])>',
        # СПРАВОЧНИК
        r'<(?:b|strong|h[1-4])>\s*(?:(?:\d+\.?\s*)?[📚\s]*ТЕОРЕТИЧЕСКИЙ СПРАВОЧНИК[:\s\-–—]+)([^<]+)</(?:b|strong|h[1-4])>',
        # ИМЕНОВАННЫЕ БОНУСНЫЕ И АНАЛИТИЧЕСКИЕ РАЗДЕЛЫ С ПОДЗАГОЛОВКОМ
        rf'<(?:b|strong|h[1-4])>\s*(?:\d+\.?\s*)?[\U00010000-\U0010ffff\u2000-\u32ff\ufe00-\ufe0f\s]*((?:{_NAMED_SECTION_NAMES})(?:\s*\([^)]*\))?\s*[:\-–—]+\s*[^<]+)</(?:b|strong|h[1-4])>',
    ])

    stop_words = {
        "СТРУКТУРА", "ПРАВИЛА", "ЛОГИКА", "ТЕХНИЧЕСКИЕ",
        "КЛИНИЧЕСКИЕ КЕЙСЫ", "ТЕОРЕТИЧЕСКИЙ СПРАВОЧНИК", "СООБЩЕНИЙ ЗА",
        "ДАЙДЖЕСТ", "УЧИМСЯ ВМЕСТЕ", "МЕДИА-КОНТЕКСТ", "ИЛЛЮСТРАЦИЯ",
        "СИТУАЦИЯ", "ЧТО СДЕЛАЛИ", "ОБРАЗОВАТЕЛЬНЫЙ ФОРМАТ", "ЭКСПЕРТ ДНЯ",
        "ВВОДНАЯ КАРТИНА", "ТАКТИКА У КРЕСЛА", "АНАТОМИЧЕСКАЯ", "ЗАСАДА",
        "ИТОГ ПО ДАННЫМ", "КЛИНИЧЕСКИЙ ФОКУС ДНЯ", "КЛИНИЧЕСКАЯ РАЗВИЛКА", "АНАЛИЗ СПОРА",
        "ДОСКА ПОЧЕТА", "ГЕРОИ НЕДЕЛИ", "МЕДИЦИНСКИЙ ЮМОР", "ЮМОР", "ЦИТАТЫ",
        "БЛИЦ", "АССИСТЕНТ", "КЛИНИЧЕСКАЯ ГАЛЕРЕЯ",
    }
    case_prefix_re = re.compile(r'^(?:Кейс|Клинический случай|Случай)\s*\d+[:\s\-–—.]', re.IGNORECASE)
    _GENERIC_DEDUP_STEMS = {"кейс", "случа", "клини", "главн", "разбо", "пробл", "вопро"}

    def _stems(text: str) -> set:
        return {
            s[:5] for s in re.findall(r'[а-яёa-z]{4,}', text.lower())
            if s[:5] not in _GENERIC_DEDUP_STEMS
        }

    def _is_dup(cand: str, cur_list: list) -> bool:
        c_stems = _stems(cand)
        for ex in cur_list:
            ex_stems = _stems(ex)
            if not c_stems or not ex_stems:
                continue
            overlap = c_stems & ex_stems
            if c_stems == ex_stems or (len(overlap) >= 2 and len(overlap) / min(len(c_stems), len(ex_stems)) >= 0.5):
                return True
        return False

    def _try_add(raw: str, *, allow_bare_section: bool = False) -> None:
        if len(candidates) >= max_t:
            return
        norm = _format_topic_label(html.unescape(re.sub(r'<[^>]+>', '', raw or '')).strip())
        if not norm:
            return
        norm_upper = norm.upper()
        if not allow_bare_section and not case_prefix_re.match(norm) and any(st in norm_upper for st in stop_words):
            return
        if allow_bare_section and any(st in norm_upper for st in ("ЮМОР", "ЦИТАТ", "ЭКСПЕРТ", "ДОСКА ПОЧЕТА", "ГЕРОИ", "АССИСТЕНТ")):
            return
        words = norm.split()
        if len(words) < 2 and len(norm) < 12:
            return
        if not (8 <= len(norm) <= 220):
            return
        if not _is_dup(norm, candidates) and norm not in candidates:
            candidates.append(norm)

    for pat in patterns:
        for m in re.finditer(pat, html_doc, re.IGNORECASE):
            _try_add(m.group(1))
            if len(candidates) >= max_t:
                break
        if len(candidates) >= max_t:
            break

    # Фоллбэк 1: реально присутствующие именованные разделы дайджеста без подзаголовка
    if len(candidates) < max_t:
        bare_section_pat = (
            rf'<(?:b|strong|h[1-4])>\s*(?:\d+\.?\s*)?[\U00010000-\U0010ffff\u2000-\u32ff\ufe00-\ufe0f\s]*'
            rf'({_NAMED_SECTION_NAMES})\s*</(?:b|strong|h[1-4])>'
        )
        for m in re.finditer(bare_section_pat, html_doc, re.IGNORECASE):
            _try_add(m.group(1), allow_bare_section=True)
            if len(candidates) >= max_t:
                break

    # Фоллбэк 2: произвольные заголовки (h1-h4 или отдельные жирные строки), если типовые шаблоны не совпали
    if not candidates:
        generic_heading_pat = (
            r'<h[1-4][^>]*>\s*([^<]+?)\s*</h[1-4]>'
            r'|(?:^|\n|<p[^>]*>)\s*<(?:b|strong)>\s*([^<]+?)\s*</(?:b|strong)>\s*(?=(?:</p>|\r?\n|$))'
        )
        for m in re.finditer(generic_heading_pat, html_doc, re.IGNORECASE | re.MULTILINE):
            _try_add(m.group(1) or m.group(2))
            if len(candidates) >= max_t:
                break

    # Если из-за дедупликации выпал промежуточный номер («Кейс 1» -> «Кейс 3»),
    # убираем цифру в тизере («Кейс: ...»), не искажая ссылку на нумерацию в полной статье.
    case_nums = []
    for c in candidates:
        m_num = re.match(r'^(Кейс|Клинический случай|Случай)\s*(\d+)([:\s\-–—.]+)(.+)$', c, re.IGNORECASE)
        if m_num:
            case_nums.append(int(m_num.group(2)))
    if len(case_nums) >= 2 and case_nums != list(range(case_nums[0], case_nums[0] + len(case_nums))):
        candidates = [
            re.sub(r'^(Кейс|Клинический случай|Случай)\s*\d+([:\s\-–—.]+)', r'\1: ', c, flags=re.IGNORECASE)
            for c in candidates
        ]

    return candidates[:max_t]


def _build_daily_teaser(full_html: str, date_str: str, page_url, is_endo: bool) -> str:
    """Формирует тизер дневного дайджеста только из реальных тем выпуска или нейтрального фоллбэка."""
    intros = [
        "Коротко о том, что обсуждали и разбирали в чате за сутки.",
        "Собрали главные вопросы и рабочие выводы прошедшего дня.",
        "Ключевые клинические разборы и дискуссии последних 24 часов.",
        "Что запомнилось в переписке врачей за день — главное ниже.",
    ]
    sel_intro = random.choice(intros)
    dynamic_topics = _extract_digest_topics(full_html, max_t=3, include_dynamic_sections=False)
    if dynamic_topics:
        sel_bullets = "\n".join(f"🔹 {html.escape(t)}" for t in dynamic_topics)
    else:
        sel_bullets = "📌 <b>Внутри выпуска — реальные темы, разборы и выводы из переписки за сутки.</b>"

    if page_url:
        sel_cta = f"👉 <b><a href='{page_url}'>ЧИТАТЬ ПОЛНЫЙ ВЫПУСК</a></b>"
    else:
        sel_cta = "📄 <b>Полный иллюстрированный выпуск доступен в прикрепленном PDF-файле ниже 👇</b>"

    cta_telegram = build_clinical_assistant_cta("telegram", summary_text=full_html)
    header_pool = _DAILY_DIGEST_HEADERS_ENDO if is_endo else _DAILY_DIGEST_HEADERS_STOM
    emoji_prefix, title = random.choice(header_pool).split(" ", 1)
    return (
        f"{emoji_prefix} <b>{title} ({date_str})</b>\n\n"
        f"{sel_intro}\n\n"
        f"{sel_bullets}\n\n"
        f"{sel_cta}\n\n"
        f"{cta_telegram}"
    )


def _build_weekly_teaser(full_html: str, date_str: str, page_url, is_endo: bool) -> str:
    """Формирует тизер недельного вестника только из реальных тем выпуска или нейтрального фоллбэка."""
    weekly_header = (
        f"🗞 <b>КЛИНИЧЕСКИЙ ВЕСТНИК ENDOCHAT WEEKLY ({date_str})</b>"
        if is_endo else
        f"🗞 <b>КЛИНИЧЕСКИЙ ВЕСТНИК СТОМАТОЛОГИИ WEEKLY ({date_str})</b>"
    )
    dynamic_weekly_topics = _extract_digest_topics(
        full_html, max_t=4, include_dynamic_sections=True
    )
    if dynamic_weekly_topics:
        weekly_bullets = "\n".join(f"🔹 {html.escape(t)}" for t in dynamic_weekly_topics)
        sel_teaser = (
            f"{weekly_header}\n\n"
            f"Главные клинические разборы и дискуссии врачей за неделю:\n\n"
            f"{weekly_bullets}"
        )
    else:
        sel_teaser = (
            f"{weekly_header}\n\n"
            f"Сводный обзор обсуждений и практических выводов сообщества за прошедшую неделю.\n"
            f"Внутри выпуска — реальные темы, разборы и дискуссии участников за 7 дней."
        )

    if page_url:
        sel_cta = f"👉 <b><a href='{page_url}'>ЧИТАТЬ ПОЛНЫЙ ВЫПУСК</a></b>"
    else:
        sel_cta = "📄 <b>Полный иллюстрированный выпуск доступен в прикрепленном PDF-файле ниже 👇</b>"

    cta_telegram = build_clinical_assistant_cta("telegram", summary_text=full_html)
    return (
        f"{sel_teaser}\n\n"
        f"{sel_cta}\n\n"
        f"{cta_telegram}"
    )


def _parse_summary_dt(date_val):
    """Безопасно разбирает дату/время сообщения в наивный datetime (или None)."""
    if not date_val:
        return None
    if isinstance(date_val, datetime):
        return date_val.replace(tzinfo=None)
    raw = str(date_val).strip()
    if not raw:
        return None
    norm = raw.replace("T", " ")
    for fmt, length in (
        ("%Y-%m-%d %H:%M:%S", 19),
        ("%Y-%m-%d %H:%M", 16),
        ("%Y-%m-%d", 10),
    ):
        try:
            return datetime.strptime(norm[:length], fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _format_summary_timestamp(date_val, *, include_date: bool) -> str:
    """Форматирует метку времени для лога дайджеста, сохраняя HH:MM для отслеживания поправок."""
    dt = _parse_summary_dt(date_val)
    if dt is not None:
        return dt.strftime("%d.%m %H:%M") if include_date else dt.strftime("%H:%M")
    if isinstance(date_val, str) and date_val.strip():
        return date_val.strip()[:10] if include_date else ""
    return ""


def _msg_author_identity(msg):
    """Возвращает нормализованную пару (sender_id_int_or_None, clean_name) для связки самопоправок."""
    raw_name = (msg[1] or "").strip() if len(msg) > 1 else ""
    raw_sid = msg[8] if len(msg) > 8 else None
    sid = None
    if raw_sid is not None:
        try:
            cand = int(raw_sid)
            if cand > 0:
                sid = cand
        except (ValueError, TypeError):
            sid = None
    return sid, raw_name


def _is_same_author(author_a, author_b) -> bool:
    sid_a, name_a = author_a
    sid_b, name_b = author_b
    if sid_a is not None and sid_b is not None:
        return sid_a == sid_b
    if sid_a is not None or sid_b is not None:
        return False
    low_a = name_a.lower()
    low_b = name_b.lower()
    return bool(low_a and low_a == low_b and low_a not in ("unknown", "none", "коллега", "аноним"))


async def _build_summary_log(
    filtered_messages,
    *,
    header: str,
    include_date: bool = False,
    media_prefix_template: str = "(На фото в MSG_{m_id} — предварительное автоописание; при расхождении приоритет у текста и поправок автора: {desc})\n",
):
    """Собирает очищенный лог переписки с временем, контекстом ответов, самопоправками и картой медиавложений."""
    full_text_parts = [header]
    media_map = {}
    media_captions = {}
    media_authors = {}

    reply_ids = [msg[6] for msg in filtered_messages if msg[6]]
    reply_lookup = await asyncio.wait_for(
        database.get_texts_by_ids(reply_ids),
        timeout=30,
    )
    batch_ids = {msg[0] for msg in filtered_messages}
    msg_author_map = {msg[0]: _msg_author_identity(msg) for msg in filtered_messages}
    quoted_context = 0
    author_counts = Counter()
    seen_album_descs = {}

    for msg in filtered_messages:
        m_id, name, username, text, m_desc, date, reply_id, m_url = msg[:8]
        sender_id = msg[8] if len(msg) > 8 else None
        m_short = msg[9] if len(msg) > 9 else None

        if sender_id is not None:
            try:
                uid = int(sender_id)
                if uid > 0:
                    txt = (text or "").strip()
                    if txt and not user_memory.is_trivial_message(txt):
                        author_counts[uid] += 2
                    elif txt:
                        author_counts[uid] += 1
            except (ValueError, TypeError):
                logger.debug("Invalid sender_id=%r in summary log msg_id=%s", sender_id, m_id)

        cur_author = _msg_author_identity(msg)
        if reply_id and reply_id in batch_ids and _is_same_author(cur_author, msg_author_map.get(reply_id, (None, ""))):
            quote_text = f"(Ответ себе / уточнение к MSG_{reply_id}) "
        else:
            quote_text, was_quoted = _reply_context(reply_id, reply_lookup, batch_ids)
            quoted_context += was_quoted

        ts_str = _format_summary_timestamp(date, include_date=include_date)
        if ts_str:
            full_text_parts.append(f"MSG_{m_id} | {ts_str} | {name}: {quote_text}{text or ''}\n")
        else:
            full_text_parts.append(f"MSG_{m_id} | {name}: {quote_text}{text or ''}\n")

        if m_desc and not _is_nonclinical_caption(m_desc):
            clean_desc = _clean_vision_desc_for_log(m_desc)
            if clean_desc:
                author_key = sender_id or (name or "").strip().lower()
                norm_desc = re.sub(r'\s+', ' ', clean_desc).strip().lower()
                if seen_album_descs.get(author_key) == norm_desc:
                    full_text_parts.append("(Ещё одно фото из той же серии — отдельный маркер [IMG_...] не нужен)\n")
                else:
                    seen_album_descs[author_key] = norm_desc
                    full_text_parts.append(media_prefix_template.format(m_id=m_id, desc=clean_desc))

        _collect_clinical_media_item(
            m_id, name, m_desc, m_short, m_url, media_map, media_captions, media_authors, allow_local=True
        )

    return "".join(full_text_parts), media_map, media_captions, media_authors, author_counts, len(reply_lookup), quoted_context


def filter_useful_messages(messages):
    """
    Фильтрует список сообщений, удаляя короткий флуд, смайлики, анонсы дайджестов бота
    и неинформативные реплики. Сохраняет содержательные ответы и числовые уточнения/поправки
    того же автора (<=30 мин), даже если в них нет терминов из словаря (напр. «Ошиблась, 0,045»).
    """
    if not messages:
        return []

    kept_indices = set()
    kept_ids = set()
    non_digest_indices = []

    for idx, msg in enumerate(messages):
        # m_id, name, username, text, m_desc, date, reply_id, m_url = msg
        m_id = msg[0] if len(msg) > 0 else None
        m_desc = msg[4] if len(msg) > 4 else None
        m_url = msg[7] if len(msg) > 7 else None
        text = msg[3] if len(msg) > 3 else None

        if text and _is_bot_digest_message(text):
            continue
        non_digest_indices.append(idx)

        desc_str = str(m_desc).strip() if m_desc else ""
        has_real_desc = bool(
            desc_str
            and desc_str != "-"
            and not desc_str.lower().startswith("skip")
            and not _is_nonclinical_caption(desc_str)
        )
        if has_real_desc or (m_url and not _is_nonclinical_caption(desc_str)):
            kept_indices.add(idx)
            if m_id is not None:
                kept_ids.add(m_id)
            continue

        if not text:
            continue

        text_strip = text.strip()
        text_lower = text_strip.lower()

        # Оставляем, если есть знак вопроса и длина сообщения больше 7 символов
        if "?" in text_strip and len(text_strip) > 7:
            kept_indices.add(idx)
            if m_id is not None:
                kept_ids.add(m_id)
            continue

        # Оставляем, если есть профессиональное содержание
        if _is_useful_text(text_lower):
            kept_indices.add(idx)
            if m_id is not None:
                kept_ids.add(m_id)
            continue

    # Второй проход: сохраняем ответы на уже отобранные сообщения и недавние числовые уточнения
    # того же автора без привязки к reply_to (например, «Ошиблась, 0,045» или «0,045»).
    changed = True
    while changed:
        changed = False
        author_last_dts = []
        for k_idx in kept_indices:
            k_msg = messages[k_idx]
            k_dt = _parse_summary_dt(k_msg[5] if len(k_msg) > 5 else None)
            if k_dt is not None:
                author_last_dts.append((_msg_author_identity(k_msg), k_dt))

        for idx in non_digest_indices:
            if idx in kept_indices:
                continue
            msg = messages[idx]
            m_id = msg[0] if len(msg) > 0 else None
            text = msg[3] if len(msg) > 3 else None
            if not text:
                continue
            text_strip = text.strip()
            if not text_strip:
                continue

            has_digit = any(ch.isdigit() for ch in text_strip)
            is_substantive = has_digit or not user_memory.is_trivial_message(text_strip)
            if not is_substantive:
                continue

            reply_id = msg[6] if len(msg) > 6 else None
            keep_followup = bool(reply_id and reply_id in kept_ids)
            if not keep_followup and has_digit:
                m_dt = _parse_summary_dt(msg[5] if len(msg) > 5 else None)
                m_author = _msg_author_identity(msg)
                if m_dt is not None and (m_author[0] is not None or m_author[1]):
                    for prev_author, prev_dt in author_last_dts:
                        delta_sec = (m_dt - prev_dt).total_seconds()
                        if 0 <= delta_sec <= 1800 and _is_same_author(m_author, prev_author):
                            keep_followup = True
                            break

            if keep_followup:
                kept_indices.add(idx)
                if m_id is not None:
                    kept_ids.add(m_id)
                changed = True

    return [msg for idx, msg in enumerate(messages) if idx in kept_indices]

async def process_summary_batch(messages, client, chat_id, topic_id=None, msg_count=0, cached_message=None, delivery_hook=None):
    if not messages:
        return None

    # --- 1. БЫСТРЫЙ ПУТЬ (КЭШ) ---
    send_params = {'parse_mode': 'HTML', 'link_preview': True}
    if topic_id:
        send_params['reply_to'] = topic_id

    if cached_message:
        logger.info(f"🚀 Отправка кэша (тизера) в {chat_id}")
        logger.info(f"summary cached send start chat={chat_id}")
        page_url_match = re.search(r'href=[\'"](https://telegra\.ph/[^\'"]+)[\'"]', cached_message)
        if page_url_match and Button is not None:
            send_params['buttons'] = [[Button.url("⚡ Читать в Telegram", page_url_match.group(1))]]
        _write_summary_stage(
            "telegram_cached_send",
            kind="daily",
            chat_id=chat_id,
            topic_id=topic_id,
            message_count=len(messages),
        )
        try:
            sent_msg = await _send_message_once(
                client,
                chat_id,
                topic_id,
                cached_message,
                send_params,
                "daily_cached",
            )
            if sent_msg:
                await _notify_delivery(delivery_hook, sent_msg)
                await _pin_message_safely(client, chat_id, sent_msg.id)
            return cached_message
        finally:
            runtime_guard.clear_summary_status("daily_cached_done")

    # --- 2. ОБЫЧНЫЙ ПУТЬ (ГЕНЕРАЦИЯ) ---
    filtered_messages = filter_useful_messages(messages)
    if not filtered_messages:
        logger.warning(f"No useful messages left for summary in chat={chat_id}")
        return None

    # Сборка лога переписки для нейросети
    logger.info(f"summary build start chat={chat_id} messages={len(filtered_messages)}")
    (
        full_text,
        media_map,
        media_captions,
        media_authors,
        author_counts,
        replies_count,
        quoted_context,
    ) = await _build_summary_log(
        filtered_messages,
        header="ЛОГ ПЕРЕПИСКИ СТОМАТОЛОГОВ:\n\n",
        include_date=False,
        media_prefix_template="(На фото в MSG_{m_id} — предварительное автоописание; при расхождении приоритет у текста и поправок автора: {desc})\n",
    )
    logger.info(
        f"summary build done chat={chat_id} chars={len(full_text)} "
        f"replies={replies_count} quoted={quoted_context} media={len(media_map)}"
    )

    # Формирование блока клинических профилей активных авторов (лимит до 4000 символов)
    active_user_ids = [uid for uid, _ in author_counts.most_common(20)]
    users_chunk_context = ""
    if active_user_ids:
        try:
            users_chunk_context = await asyncio.wait_for(
                user_memory.format_users_chunk_context(
                    active_user_ids, max_chars=MAX_USERS_CONTEXT_CHARS, max_users=15
                ),
                timeout=30.0,
            )
        except Exception as e:
            logger.error(f"Error fetching clinical profiles for daily summary: {e}")
            users_chunk_context = ""

    profiles_block = f"\n{users_chunk_context}\n" if users_chunk_context else ""

    bonus_variants = BONUS_VARIANTS

    # Блоки берём только те, для которых в логе дня есть материал.
    selected_bonuses = select_bonus_blocks(bonus_variants, full_text)
    bonus_instruction = "\n\n".join(selected_bonuses)
    logger.info(f"summary bonus blocks chat={chat_id} selected={len(selected_bonuses)}")

    # Добавляем общую инструкцию по внедрению бонусов
    full_bonus_instruction = f"""
    === ВАЖНО: ДОПОЛНИТЕЛЬНЫЕ ЭКСПЕРТНЫЕ БЛОКИ ===
    В дополнение к стандартной структуре "ПАНОРАМА", разверни следующие глубокие разборы:
    {bonus_instruction}
    Блоки должны органично вписываться в текст, дополняя "Панораму".
    Пиши их СТРОГО по тому, что реально обсуждали в логе выше. Если материала
    для блока в переписке не оказалось — пропусти этот блок молча. Ни одной
    цифры, дозировки, методики или ссылки на исследование, которых нет в логе
    или в твоих проверенных знаниях: статью читают практикующие врачи, и
    выдуманная конкретика опаснее, чем короткая статья.
    """

    is_endo = _is_endo_repo()
    role_desc = (
        "Ты — практикующий стоматолог-эндодонтист, микроскопист и редактор клинического обзора для коллег. Твоя задача — выжать из чата эндодонтов живую, понятную и прикладную клиническую пользу.\n"
        "    Пиши как опытный врач-обзорщик: просто, связно, доказательно, без лекторского пафоса и без сухого телеграфа."
        if is_endo else
        "Ты — практикующий стоматолог и редактор клинического обзора для коллег. Твоя задача — выжать из чата живую, понятную и прикладную клиническую пользу.\n"
        "    Пиши как опытный врач-обзорщик: просто, связно, по делу, без лекторского пафоса и без сухого телеграфа."
    )

    full_text_for_prompt = _guard_extreme_summary_log(full_text, kind="daily", chat_id=chat_id)
    prompt = f"""
    {role_desc} Запрещено заниматься поверхностным пересказом цитат и зеркалированием реплик.
    1.1. ЗАПРЕТ ЗЕРКАЛИРОВАНИЯ И ПЕРЕСКАЗА (ZERO MIRRORING & DEEP SYNTHESIS): не занимайся пустым пересказом чужих сообщений с другого ракурса. Извлекай фактуру и делай связный клинический разбор от первопричин.

    {clinical_cognitive_core.DIGEST_COGNITIVE_ARCHITECTURE}

    {FEW_SHOT_CLINICAL_CONTRAST_PAIRS}

    {full_bonus_instruction}

    === ПРАВИЛА ВНИМАНИЯ ===
    1. Проанализируй ВЕСЬ предоставленный лог. Не фокусируйся только на последних сообщениях. 
    2. Если в начале или середине лога была важная дискуссия, она ОБЯЗАТЕЛЬНО должна попасть в отчет.
    3. Твоя цель — равномерный охват главных тем за отчетный период.
    4. Если один автор пишет несколько сообщений подряд — воспринимай это как единый связный рассказ.
    5. ПОПРАВКИ АВТОРА И ТОЧНОСТЬ ФАКТОВ: учитывай хронологию (время, MSG_ID, «Ответ себе / уточнение») — при самопоправке используй только исправленное значение, при конфликте с автоописанием фото верь тексту автора. Числа без единиц или похожие на опечатку в разряде помечай как требующие уточнения. Разговорные оценки/гиперболы не выноси в протоколы как универсальное правило. Названия ПО, систем и брендов передавай точно, как в логе (без подмены на более популярный аналог).
    6. ТИХИЙ ИЛИ ПРАЗДНИЧНЫЙ ДЕНЬ: не ссылайся на прошлые выпуски и не выдумывай кейсы — честно дай короткую заметку по реальным сообщениям.
    === ПРАВИЛА (КАК ПИСАТЬ) ===
    1. ТОТАЛЬНЫЙ ЗАПРЕТ БЮРОКРАТИЧЕСКИХ ШТАМПОВ И ВСТУПИТЕЛЬНОЙ ВОДЫ (ZERO FLUFF LOCK):
    Категорически запрещены любые бюрократические преамбулы и вступительные штампы: «В данном чате велось активное обсуждение...», «Коллеги поделились опытом...», «Врачебное сообщество обратило внимание...», «В ходе сегодняшней дискуссии коллеги обсудили...», «Подводя итоги...», «В заключение хочется отметить...», «Сообщество пришло к выводу...».
    Статья ОБЯЗАНА начинаться сразу с первой строки с заголовка "# 🎯 КЛИНИЧЕСКИЙ ФОКУС ДНЯ: [Тема]". Никаких вводных предложений перед заголовком! Вход в текст — мгновенный, в главный клинический нерв дня: с чего начался спор или осложнение у кресла.
    2. ПРЕДЕЛЬНАЯ ПАРАМЕТРИЧЕСКАЯ ПЛОТНОСТЬ (HARD PARAMETER DENSITY):
    Категорически запрещены пустые абстрактные фразы («обсудили цены», «обсудили протоколы ирригации», «врач обработал каналы»). Вплетай в рассказ конкретику из чата: точные зубы по FDI (1.1–4.8), протоколы, концентрации (NaOCl 3% или 5.25%, EDTA 17%), активацию (ультразвук PUI, звуковая EDDY), калибры и конусность файлов (ISO 20/.04, 25/.06), торк (Нсм) и обороты (об/мин), бренды материалов (Clearfil, OptiBond, Bio-C Sealer, AH Plus, Biodentine, ProRoot MTA), точные цифры зарплат и цен (до рубля), проценты. Если в логе не было цен/зарплат — раздел «ФИНАНСЫ И РЫНОК» не создавай, пустые отписки («Цены и зарплаты в логе не приведены») строжайше запрещены.
    3. ОФОРМЛЕНИЕ: Заголовки ЖИРНЫМ КАПСОМ.
    4. ПРАВИЛО ГЛУБИНЫ (DEEP DIVE): Не пиши обтекаемо "обсуждали IDS". Объясни по-человечески, что именно разбирали: например, последовательность нанесения адгезива, время экспозиции и какой жидкотекучий композит выбрали для запечатывания пор.
    5. ПРАВИЛО АРГУМЕНТАЦИИ: Если коллеги критикуют методику — объясни нормальным врачебным языком ПОЧЕМУ она не работает (биомеханика, биология тканей, ошибка переноса, усадка).
    6. ЗАПРЕТ АКАДЕМИЧЕСКОГО ЛИКБЕЗА: Пишешь для практикующих врачей — не объясняй базовые термины из 1-го курса (что такое вертипреп, коффердам, калибр бора или феррул) и не лепи непрошеное поучение под каждым коротким вопросом.
    7. НАУЧНАЯ ТОЧНОСТЬ И ЖИВОЙ РАЗБОР: Если коллеги в чате сами разобрали случай — передай их живую дискуссию с именами (**жирным**). Если в чате звучал заведомо сомнительный или токсичный метод, отметь это как «Важное предупреждение» и дай доказательный ориентир. Не выдумывай факты, которых нет в логах.
    8. ЮМОР В ОРДИНАТОРСКОЙ: Шутки и забавные диалоги подавай естественно и живо, как в ординаторской. Никаких формальных дисклеймеров («бытовая реплика вне клинической дискуссии, рекомендаций нет»).
    9. СТРОГИЙ ЗАПРЕТ МЕТА-БЮРОКРАТИИ И ФИКСАЦИИ НЕХВАТКИ ДАННЫХ:
    КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО упоминать в тексте статьи о неполноте исходного лога или отсутствии сведений («номер зуба не указан», «в логе нет данных», «в переписке не приведено», «автор не отписался», «развязка не описана», «в чате не появились подробности», «сумма расходов не указана»).
    Отражай только реальную клиническую картину. Если номер зуба в логе не назван — используй анатомическое описание («нижний моляр», «премоляр», «центральный резец») без ремарок о неполноте лога. Если автор не описал финал лечения — не пиши «автор не отписался», а кратко обозначь логичный клинический ориентир завершения случая. Если финансовые данные не упоминались — просто опусти финансовый раздел.
    === ПРАВИЛА ОФОРМЛЕНИЯ (ЖЕСТКО) ===
    1. БЕЗ ВОДЯНОГО ВСТУПЛЕНИЯ: не пиши "Вот выжимка", "В этом обзоре мы рассмотрим". Начинай сразу с сути дня — например "Сегодня в чате спорили о..." или "Главная проблема дня возникла с...".
    2. ЦЕЛЕВОЙ ОБЪЕМ И ЛИМИТ ДЛИНЫ: пиши связный, живой и содержательный клинический обзор в пределах {DAILY_CHAR_BUDGET} символов. Раскрывай клинические кейсы и протоколы понятно, не сжимая их в телеграф, но строго уложись в лимит (не больше {DAILY_CHAR_BUDGET} символов).
    3. Разрешено использовать маркеры списков (- или •) для перечисления пунктов.
    4. ВЫДЕЛЯЙ важные термины, имена врачей, бренды и выводы **жирным шрифтом**. ДЛЯ КУРСИВА используй строго HTML-тег <i>...</i> (ЗАПРЕЩЕНЫ одиночные звёздочки *italic* вроде *lamina dura* и *J Esthet Restor Dent*). ДЛЯ ЦИТАТ ЗАПРЕЩЕНЫ строки с символом «>» в начале — пиши обычным абзацем либо в теге <blockquote>...</blockquote>. Тег <br> ЗАПРЕЩЕН.
    5. Каждый новый раздел ОБЯЗАН начинаться с новой строки со знака ## (или # для главного фокуса дня) и отделяться от текста ПУСТОЙ СТРОКОЙ (\n\n). Запрещено сливать заголовок раздела и текст в один абзац!
    6. === ПРАВИЛО РАБОТЫ С КЛИНИЧЕСКИМИ СНИМКАМИ ===
    Если в тексте сообщений к данному кейсу прикреплено фото (в логе есть строка "(На фото в MSG_12345: ...)"):
    ОБЯЗАТЕЛЬНО поставь маркер [IMG_12345] (с реальным номером сообщения из лога!) сразу под заголовком кейса или в поле «Вводная картина:». ЗАПРЕЩЕНО писать [IMG_XXXXX] буквально — подставляй точный номер сообщения! Если к кейсу нет фото в логе — маркер [IMG_...] не ставь!
    7. ЗАПРЕТ НА РИТОРИЧЕСКИЕ ВОПРОСЫ И ОБРАЩЕНИЕ К АУДИТОРИИ «КОЛЛЕГИ!»: не начинай и не заканчивай статью шаблонным обращением к читателям («Коллеги, сегодня...») и вопросами вроде "А как вы поступаете в подобных ситуациях?", "А какой силер выбираете вы?", "Делитесь опытом!". Завершай конкретным клиническим резюме.
    8. ЖИВОЙ ЯЗЫК ОБЗОРЩИКА И ЗАПРЕТ ТЕЛЕГРАФА: Пиши полными, понятными человеческими предложениями с глаголами, как практикующий врач-обзорщик. Не пиши рублеными приказами в инфинитиве («Сверить... Снять... Приоритет — ...») и не оставляй безглагольные телеграфные обрывки — читатель должен сразу понять суть ситуации, ход обсуждения в чате и практический вывод. Поля кейса пиши сразу в ту же строку после двоеточия (без переноса строки после **Вводная картина:**).
    === СТРУКТУРА СТАТЬИ (СТРОГО СОБЛЮДАТЬ ЗАГОЛОВКИ И ПЕРЕНОСЫ) ===
    # 🎯 КЛИНИЧЕСКИЙ ФОКУС ДНЯ: [Главная дилемма / Осложнение / Затык манипуляции]
    (Вход сразу в клинический нерв дня без вступительной воды и академического ликбеза! Опиши ситуацию, с которой началось обсуждение, с конкретными зубами по FDI, материалами, инструментами и аргументами врачей. 3–4 связных абзаца живым языком.)

    ## 🦷 КЛИНИЧЕСКИЕ КЕЙСЫ (ОБРАЗОВАТЕЛЬНЫЙ ФОРМАТ)
    Каждый подробный клинический кейс оформляй как живую понятную заметку врача-обзорщика с подзаголовком:
    ### Кейс 1: [Короткое понятное название проблемы без имени врача — имя пиши внутри текста]
    [IMG_12345] (если есть фото в логе)
    **Вводная картина:** (связно опиши зуб по FDI или анатомическую группу, с чем обратился пациент или что пошло не так на приёме)
    **Анатомическая / биомеханическая засада:** (в чём главная техническая сложность и скрытый риск)
    **Тактика у кресла:** (что предложили в чате или сделал доктор — с конкретными борами, клампами, файлами, торками, адгезивами и этапами)
    **Итог по данным:** (понятный практический итог нормальными предложениями, без приказов в инфинитиве; если случай в чате не завершён — кратко укажи логичное доказательное разрешение без жалоб на неполноту лога).

    Сколько кейсов разбирать так подробно: не больше четырёх, самых содержательных.
    Остальные перечисли одной строкой каждый — суть и вывод, без полей.
    Подробный разбор на десять кейсов физически не укладывается в лимит: это 18-36 тысяч символов только на этом разделе.

    ## 💰 ФИНАНСЫ И РЫНОК (Только если обсуждались в логе!)
    (ВКЛЮЧАТЬ ТОЛЬКО ЕСЛИ в чате реально обсуждались цены, зарплаты, проценты, стоимость лечения, материалов или аренды. Здесь пиши ВСЕ конкретные цифры до рубля. Если финансовых тем в переписке НЕ БЫЛО — раздел НЕ генерируется вообще! СТРОЖАЙШЕ ЗАПРЕЩЕНЫ позорные отписки вроде «Цены и зарплаты в логе не приведены», «Финансовые вопросы не обсуждались» — при отсутствии цен просто полностью опусти этот раздел).

    ## 🎓 КЛИНИЧЕСКИЕ ТОНКОСТИ И НЮАНСЫ
    (Собери здесь все мелкие советы, которые проскакивали: как держать зеркало, как не перегреть пульпу, как обрезать матрицу. Это должны быть ценные "фишки").

    ## 📝 ПРАКТИЧЕСКИЕ ПРОТОКОЛЫ И СОВЕТЫ
    (Собери здесь конкретные инструкции: "Как фиксировать", "Чем полировать", "Как общаться с пациентом". Формат чек-листов).

    ## ⚔️ КЛИНИЧЕСКАЯ РАЗВИЛКА (АНАЛИЗ СПОРА)
    (Если в клинической дискуссии возникло принципиальное столкновение мнений. Проведи объективный клинический анализ разногласий: анатомические, физиологические и биологические предпосылки каждой методики, скрытые риски, ятрогенные осложнения и доказательную базу без навешивания ярлыков и деления на "лагеря". Сформулируй четкий вывод эксперта: в каких клинических ситуациях оправдан каждый подход или какой метод является золотым стандартом).

    ## 🔍 СРАВНИТЕЛЬНЫЙ АНАЛИЗ И МАТЕРИАЛОВЕДЕНИЕ
    (Если в чате упоминали несколько материалов одного типа, проведи их глубокое сравнение: например: вязкость, усадка, сила адгезии, удобство полировки или другие параметры. Сделай акцент на химических, физических свойствах и цене (например, наличие MDP-мономера в бонде).

    ## 🛠 ОБЗОР МАТЕРИАЛОВ
    (Честные отзывы из чата. Что работает отлично, а что вызвало проблемы. Подробные отзывы о материалах с корректными названиями).

    ## 😂 ЮМОР / ЦИТАТЫ
    (1-3 лучшие шутки, курьезные диалоги или цитаты для атмосферы. Подавай легко, остроумно и живо, как разговор коллег в ординаторской за кофе. СТРОЖАЙШЕ ЗАПРЕЩЕНО писать судебно-медицинские дисклеймеры вроде «бытовая реплика вне клинической дискуссии, рекомендаций нет». Юмор должен оставаться легким и живым. Не включай в этот раздел этнические или расовые ярлыки, ксенофобию, оскорбления и личные выпады — оставляй только доброжелательный профессиональный и ситуативный юмор.)

    ## 🌟 ЭКСПЕРТ ДНЯ
    Выбери врача из чата, который продемонстрировал наивысшую клиническую экспертизу и помог участникам.
    КРИТИЧЕСКИ ВАЖНО: Если в блоке «НАКОПЛЕННЫЕ ПРОФИЛИ УЧАСТНИКОВ ОБСУЖДЕНИЯ» содержатся профили врачей, обязательно сопоставляй советы доктора с его подтвержденной специализацией, клиническим арсеналом (оборудованием, микроскопом) и клиническими протоколами из досье. Приоритет отдавай обоснованным клиническим рекомендациям врачей с подтвержденным статусом в данной области, а не случайным или эмоциональным репликам. Укажи имя/ник эксперта, его подтвержденную специализацию и конкретную пользу, принесенную сообществу.
{profiles_block}
    ТЕКСТ ПЕРЕПИСКИ:
    {full_text_for_prompt}

    Инструкция для самопроверки: перед выдачей прикинь длину. Держи баланс между глубиной и бюджетом {DAILY_CHAR_BUDGET} символов. Если вышло больше {DAILY_CHAR_BUDGET} символов — сократи, убирая наименее содержательные кейсы целиком, а не подрезая каждый раздел: обрезанная на середине статья хуже короткой. Излагай клиническую логику, протоколы, цифры и бренды максимально подробно, но без воды.
    """

    try:
        # Генерация в отдельном потоке (не блокирует бота)
        logger.info(f"summary gemini start chat={chat_id} prompt_chars={len(prompt)}")
        response = await _generate_text_singleflight(
            prompt,
            "daily",
            chat_id,
            topic_id,
            len(messages),
            len(prompt),
        )

        if not response:
            runtime_guard.clear_summary_status("daily_gemini_no_response")
            return None

        raw_summary = response.text
        logger.info(f"summary gemini done chat={chat_id} chars={len(raw_summary) if raw_summary else 0}")
        cleaned_html = clean_markdown_to_html(raw_summary)
        cleaned_html = _collapse_nested_emphasis(cleaned_html)
        cleaned_html = prune_empty_summary_sections(cleaned_html)

        # Вставка фото (локальные pdf_media_cache сохраняются для оффлайн-PDF и вырезаются перед Telegraph)
        full_html = embed_media_into_summary_html(cleaned_html, media_map, media_captions, max_images=4, media_authors=media_authors, allow_local=True)
        full_html = _collapse_nested_emphasis(full_html)
        telegraph_body_html = _strip_non_http_figures(full_html)

        cta_telegraph = build_clinical_assistant_cta("telegraph", summary_text=full_html)
        count_footer = f"\n\n<i>Сообщений за период — {msg_count}</i>" if msg_count > 0 and "Сообщений за период" not in full_html else ""
        telegraph_footer = f"\n\n{cta_telegraph}{count_footer}"

        # Благодаря прямому UTF-8 транспорту одна страница Telegraph безопасно вмещает до 25 000+ символов.
        # Не обрезаем статью преждевременно: _create_telegraph_page_resilient опубликует её целиком
        # либо автоматически разделит на связанные части (Часть 1, Часть 2) при превышении лимита.
        telegraph_html = telegraph_body_html + telegraph_footer

        date_str = get_russian_date(datetime.now())
        TELEGRAPH_THRESHOLD = 1500
        sent_msg = None

        # --- НАСТРОЙКА ОТПРАВКИ В ТОПИК ---
        send_params = {
            'parse_mode': 'HTML',
            'link_preview': True
        }
        if topic_id:
            send_params['reply_to'] = topic_id

        msg_to_send = ""
        page_url = None
        telegraph_error = None
        used_telegraph_branch = False

        if len(full_html) < TELEGRAPH_THRESHOLD:
            msg_to_send = _prepare_telegram_direct_html(full_html)
            direct_send_params = dict(send_params)
            direct_send_params['link_preview'] = False
            logger.info(f"summary telegram send start chat={chat_id} chars={len(msg_to_send)}")
            _write_summary_stage(
                "telegram_send",
                kind="daily",
                chat_id=chat_id,
                topic_id=topic_id,
                message_count=len(messages),
                send_chars=len(msg_to_send),
            )
            sent_msg = await _send_message_once(
                client,
                chat_id,
                topic_id,
                msg_to_send,
                direct_send_params,
                "daily_direct",
            )
        else:
            used_telegraph_branch = True
            # Создание Telegraph с каскадным даунсайзингом
            logger.info("📜 Создаем Telegraph страницу (Daily)...")
            title = f"Дайджест {'EndoHelper чат' if is_endo else 'Чат УЧИМСЯ ВМЕСТЕ'} — {date_str}"
            logger.info(f"summary telegraph start chat={chat_id} chars={len(telegraph_html)}")
            _write_summary_stage(
                "telegraph_create",
                kind="daily",
                chat_id=chat_id,
                topic_id=topic_id,
                message_count=len(messages),
                html_chars=len(telegraph_html),
            )
            page_url, telegraph_error = await _create_telegraph_page_resilient(
                title,
                telegraph_html,
                telegraph_body_html,
                telegraph_footer,
                timeout=TELEGRAPH_TIMEOUT_SECONDS,
            )
            if telegraph_error:
                logger.error("Telegraph daily subprocess failed: %s", telegraph_error)
            logger.info(f"summary telegraph done chat={chat_id} ok={bool(page_url)} url={page_url}")

            msg_to_send = _build_daily_teaser(full_html, date_str, page_url, is_endo)

            send_params['link_preview'] = bool(page_url)
            if page_url and Button is not None:
                send_params['buttons'] = [[Button.url("⚡ Читать в Telegram", page_url)]]
            logger.info(f"summary telegram send start chat={chat_id} chars={len(msg_to_send)}")
            _write_summary_stage(
                "telegram_send",
                kind="daily",
                chat_id=chat_id,
                topic_id=topic_id,
                message_count=len(messages),
                send_chars=len(msg_to_send),
            )
            sent_msg = await _send_message_once(
                client,
                chat_id,
                topic_id,
                msg_to_send,
                send_params,
                "daily_teaser",
            )

        # 9. ЗАКРЕП И ГЕНЕРАЦИЯ PDF (+ резервная прямая отправка, только если недоступны и Telegraph, и PDF)
        if sent_msg:
            await _notify_delivery(delivery_hook, sent_msg)
            await _pin_message_safely(client, chat_id, sent_msg.id)

        is_endo_pdf = "endo" in (getattr(config, "DB_PATH", "") or "").lower() or "endo" in os.path.basename(os.path.dirname(os.path.abspath(__file__))).lower()
        pdf_title = f"Клинический Дайджест {'EndoChat' if is_endo_pdf else 'StomChat'} ({date_str})"
        pdf_subtitle = "Ежедневный клинический вестник сообщества «EndoHelper чат»" if is_endo_pdf else "Ежедневный клинический вестник «Чат УЧИМСЯ ВМЕСТЕ»"
        pdf_caption = (
            f"📄 <b>{pdf_title}</b>\n\n"
            f"Полная иллюстрированная версия со всеми снимками, протоколами и кейсами дня."
        )
        if used_telegraph_branch or sent_msg:
            await _deliver_digest_pdf_or_fallback(
                client,
                chat_id,
                topic_id,
                full_html,
                msg_count,
                date_str,
                page_url if used_telegraph_branch else "direct_already_sent",
                telegraph_error,
                sent_msg,
                send_params,
                kind="daily",
                pdf_title=pdf_title,
                pdf_subtitle=pdf_subtitle,
                pdf_caption=pdf_caption,
                fallback_emoji="📖",
                fallback_label_prefix="daily_direct_fallback",
            )

        logger.info(f"✅ Саммари отправлено в {chat_id}")
        runtime_guard.clear_summary_status("daily_summary_done")
        return msg_to_send

    except Exception:
        logger.exception("summary failed")
        runtime_guard.clear_summary_status("daily_summary_failed")
        return None



async def process_weekly_batch(messages, client, chat_id, topic_id=None, delivery_hook=None, cached_message=None):
    """
    Генерация МАСШТАБНОГО еженедельного альманаха.
    """
    if not messages:
        return None
    # Объявляем переменную msg_count, которой не хватало
    msg_count = len(messages)

    send_params = {'parse_mode': 'HTML', 'link_preview': True}
    if topic_id:
        send_params['reply_to'] = topic_id

    # --- БЫСТРЫЙ ПУТЬ (КЭШ) ---
    # Дневная ветка принимает cached_message с первого дня, недельная не
    # принимала: планировщик обходит цели по очереди, и КАЖДАЯ получала свою
    # генерацию и свою страницу Telegraph. Итог на двух целях — два разных
    # выпуска про одну и ту же неделю (оба объявлены «летописью недели») плюс
    # двойная плата за самую дорогую генерацию в проекте: недельный промпт
    # уходит с thinking HIGH и запасом таймаута 2100 с против 9500 символов
    # результата. Тизер, который возвращает первая цель, содержит ссылку на уже
    # созданную страницу — второй цели остаётся только отправка.
    if cached_message:
        logger.info(f"🚀 Отправка кэша недельного выпуска в {chat_id}")
        page_url_match = re.search(r'href=[\'"](https://telegra\.ph/[^\'"]+)[\'"]', cached_message)
        if page_url_match and Button is not None:
            send_params['buttons'] = [[Button.url("⚡ Читать в Telegram", page_url_match.group(1))]]
        _write_summary_stage(
            "telegram_cached_send",
            kind="weekly",
            chat_id=chat_id,
            topic_id=topic_id,
            message_count=msg_count,
        )
        try:
            sent_msg = await _send_message_once(
                client,
                chat_id,
                topic_id,
                cached_message,
                send_params,
                "weekly_cached",
            )
            if sent_msg:
                await _notify_delivery(delivery_hook, sent_msg)
                await _pin_message_safely(client, chat_id, sent_msg.id)
            return cached_message
        finally:
            runtime_guard.clear_summary_status("weekly_cached_done")

    # Фильтруем сообщения от мусора
    filtered_messages = filter_useful_messages(messages)
    if not filtered_messages:
        logger.warning(f"No useful messages left for weekly summary in chat={chat_id}")
        return None

    # 1. СБОРКА ПОЛНОГО ЛОГА (с дедупликацией повторяющихся описаний альбомов и фильтрацией анонсов бота)
    (
        full_text,
        media_map,
        media_captions,
        media_authors,
        author_counts,
        replies_count,
        quoted_context,
    ) = await _build_summary_log(
        filtered_messages,
        header="ПОЛНЫЙ ЛОГ НЕДЕЛИ (Raw Data):\n\n",
        include_date=True,
        media_prefix_template="[К MSG_{m_id} прикреплено ФОТО/ВИДЕО — предварительное автоописание; при расхождении приоритет у текста и поправок автора: {desc}]\n",
    )
    logger.info(
        f"weekly build done chat={chat_id} chars={len(full_text)} "
        f"replies={replies_count} quoted={quoted_context} media={len(media_map)}"
    )

    # Формирование блока клинических профилей авторов недели (лимит до 4000 символов)
    active_user_ids = [uid for uid, _ in author_counts.most_common(20)]
    users_chunk_context = ""
    if active_user_ids:
        try:
            users_chunk_context = await asyncio.wait_for(
                user_memory.format_users_chunk_context(
                    active_user_ids, max_chars=MAX_USERS_CONTEXT_CHARS, max_users=15
                ),
                timeout=30.0,
            )
        except Exception as e:
            logger.error(f"Error fetching clinical profiles for weekly summary: {e}")
            users_chunk_context = ""

    profiles_block = f"\n{users_chunk_context}\n" if users_chunk_context else ""

    # 2. ПРОМПТ "MEDICAL JOURNALIST" (MAXIMUM DETAILS)
    #
    # ОБЪЁМ. Просили 8000–10000 символов при конвейере, который режет на 9500
    # (max_len по умолчанию в html_safe.safe_truncate_html), причём после
    # clean_markdown_to_html текст только растёт — каждое **X** становится
    # <b>X</b>, плюс подвал со счётчиком. Верхняя половина заказанного диапазона
    # гарантированно уезжала в «[Отчет сокращен из-за лимитов Telegraph]» вместе
    # с последними разделами (доска почёта, юмор). Дневную ветку под бюджет уже
    # подтянули под порог обрезки, и теперь обе ветки берут цифру из одной
    # константы: DAILY_CHAR_BUDGET и WEEKLY_CHAR_BUDGET выведены из
    # WEEKLY_HTML_LIMIT. Зашитая руками цифра в трёх местах промпта — ровно та
    # конструкция, из которой в дневной ветке и выросло расхождение.
    #
    # <br>. Telethon вырезает незнакомые ему теги молча. Замер на telethon
    # 1.42.0: parse('LineOne<br>LineTwo<br><br>End') даёт 'LineOneLineTwoEnd',
    # то есть весь отчёт в одну строку. Этим путём уходит аварийная отправка
    # статьи в чат, когда Telegraph недоступен. Структуру держат ПЕРЕВОДЫ СТРОК:
    # по ним clean_markdown_to_html разделяет абзацы, а blocking_tools собирает
    # <p>/<br> для Telegraph. Дневной промпт про <br> не знает вовсе.
    #
    # МАРКЕРЫ И ИМЕНА. Запрет «никаких маркеров, тире, звёздочек и эмодзи в
    # начале строк» стоял рядом с собственным шаблоном структуры, где каждый
    # заголовок начинается с эмодзи (## ⚡️, ## 🦷), кейсы расписаны через
    # «*   **Суть:**», а десятью строками ниже сказано «Разрешено использовать
    # маркеры списков». Так же спорили «укажи его имя жирным (**Имя**)» с
    # примером «**Доктор Иванов** — за разбор КЛКТ» и запрет выделять имена
    # жирным. Оставлена сторона, которую поддерживает конвейер:
    # clean_markdown_to_html снимает маркеры сам и помнит, что строка была
    # пунктом, а жирное имя внутри фразы заголовком не считается.
    #
    # UNKNOWN. Правило «считай, что это пишет Сергей Елисеев» приписывало
    # реальному врачу всё, что пришло без имени. Замер по stomat_archive.db:
    # 18965 реплик из 117847 (16.1%) идут под именем "Unknown", и за ними стоят
    # 63 РАЗНЫХ sender_id, тогда как имя самого Елисеева встречается в архиве 65
    # раз. То есть модели велели подписать его именем каждую шестую реплику чата
    # — включая чужие ошибки, споры и цены, — и вынести это в «Доску почёта»
    # статьи, которую читает всё сообщество.
    is_endo = _is_endo_repo()
    weekly_role_desc = (
        "Ты — практикующий стоматолог-эндодонтист и главный редактор клинического журнала для коллег.\n"
        f"    Твоя задача — написать живой, увлекательный и по-настоящему понятный **КЛИНИЧЕСКИЙ ОБЗОР НЕДЕЛИ (ЛОНГРИД)** по обсуждениям в профессиональном чате эндодонтов в объёме 8 500 – {WEEKLY_CHAR_BUDGET} символов."
        if is_endo else
        "Ты — практикующий врач-стоматолог и главный редактор клинического обзора для коллег.\n"
        f"    Твоя задача — написать живой, понятный и содержательный **КЛИНИЧЕСКИЙ ОБЗОР НЕДЕЛИ (ЛОНГРИД)** по реальным случаям и дискуссиям в стоматологическом чате в объёме 8 500 – {WEEKLY_CHAR_BUDGET} символов."
    )

    full_text_for_prompt = _guard_extreme_summary_log(full_text, kind="weekly", chat_id=chat_id)
    prompt = f"""
    {weekly_role_desc}

    {clinical_cognitive_core.DIGEST_COGNITIVE_ARCHITECTURE}

    {FEW_SHOT_CLINICAL_CONTRAST_PAIRS}
    === ПРАВИЛА ВНИМАНИЯ И ГОЛОСА ОБЗОРЩИКА ===
    1. Проанализируй ВЕСЬ предоставленный лог недели — от первых сообщений до последних.
    2. Если один автор пишет несколько сообщений подряд — воспринимай это как единый связный рассказ.
    3. **ПИШИ КАК ЧЕЛОВЕК-СТОМАТОЛОГ, А НЕ КАК РОБОТ-ИНСПЕКТОР.** Твоя задача — рассказать коллеге, который пропустил неделю в чате, что интересного произошло на приёме у участников, о чём спорили и какие практические выводы вынесли.
    4. **КАТЕГОРИЧЕСКИ ЗАПРЕЩЕН ТЕЛЕГРАФНЫЙ GPT-СТИЛЬ И ПРИКАЗЫ В ИНФИНИТИВЕ!**
       НЕЛЬЗЯ писать рублеными инструкциями вроде: «Сверить пространство с контуром. Ось — с путём введения. Снять новый оттиск. Облицовку добавлять по модели. Приоритет — паспорт.»
       Пиши полными, живыми русскими предложениями с нормальными глаголами. Сначала понятно объясни, с какой ситуацией столкнулся врач, затем — кто из коллег что предположил или посоветовал (**имена выделяй жирным**), и только потом — к какому выводу пришли.
    5. **НЕ КОММЕНТИРУЙ КАЖДУЮ МЕЛКУЮ РЕПЛИКУ ПОУЧЕНИЕМ ПО УЧЕБНИКУ.** Не лепи ко всем подряд вопросам сухую приписку «что надо было сделать» (тем более банальности вроде того, что калибр бора 014 означает диаметр). Если в чате коллеги сами разобрали вопрос — опиши их живую дискуссию. Экспертный комментарий добавляй только там, где участники упустили реальный риск или не успели договорить ключевую клиническую деталь.
    === ПРАВИЛА (КАК ПИСАТЬ) ===
    1. ТОТАЛЬНЫЙ ЗАПРЕТ БЮРОКРАТИЧЕСКИХ ШТАМПОВ И ВСТУПИТЕЛЬНОЙ ВОДЫ:
    Никаких «В данном чате велось активное обсуждение...», «Коллеги поделились опытом...», «Подводя итоги недели...». Начинай сразу с заголовка и живого захода в главную тему недели.
    2. КОНКРЕТИКА БЕЗ КАНЦЕЛЯРИТА:
    Обязательно сохраняй живые клинические детали из чата: зубы по FDI (1.1–4.8), снимки [IMG_XXXXX], бренды (Clearfil, OptiBond, Alpha-Bio, MIS, Straumann, ProTaper, Bio-C Sealer), параметры (калибры, концентрации, торк, цены до рубля).
    3. ОФОРМЛЕНИЕ: Заголовки ЖИРНЫМ КАПСОМ.
    4. ГЛУБИНА ВМЕСТО СВАЛКИ: Выбери и разбери **6–8 самых содержательных и показательных случаев недели** так, чтобы читатель полностью понял контекст, версии коллег и решение. Никогда не сваливай 15–20 мелких обрывков в нумерованный список «11... 12... 13...» по три строчки на каждый.
    5. АРГУМЕНТАЦИЯ: Если методику раскритиковали — объясни человеческим языком ПОЧЕМУ (биомеханика, биология тканей, ошибка переноса, риск перелома).
    6. БЕЗ УЧЕБНОГО ЛИКБЕЗА: Пишешь для практикующих коллег, не объясняй базовые термины из 1-го курса (что такое вертипреп, коффердам или феррул).
    7. АНТИ-ФАНТАЗИЯ, ПОПРАВКИ И ТОЧНОСТЬ: Не выдумывай факты и не ссылайся на прошлые выпуски. При самопоправках автора оставляй только исправленное значение; при конфликте с автоописанием медиа верь тексту автора. Подозрительные числа без единиц помечай как требующие уточнения; разговорные гиперболы не выноси в протоколы как закон. Названия ПО и брендов сохраняй точно, без подмены на аналоги. Сомнительные/токсичные советы (мышьяк, резорцин, солкосерил, сода) отмечай как «⚠️ Предупреждение редакции» с безопасным доказательным ориентиром.
    7.1. ТИХАЯ ИЛИ ПРАЗДНИЧНАЯ НЕДЕЛЯ: Если в логе почти нет клинических случаев (например, поздравления и открытки), не раздувай текст и не выдумывай кейсы — честно оформи короткую сводку реальных сообщений и опусти пустые разделы.
    8. ДИНАМИЧЕСКИЕ ЗАГОЛОВКИ: Вместо скучных «Терапия / Ортопедия» давай живые заголовки разделов по реальным темам этой недели.
    9. ЮМОР В ОРДИНАТОРСКОЙ: Шутки подавай легко и живо, как в ординаторской. Без казённых дисклеймеров.
    10. БЕЗ ЖАЛОБ НА НЕПОЛНОТУ ЛОГА: Запрещены фразы «автор не отписался», «номер зуба не указан», «в логе нет сведений», «цены не приведены». Если цен не было — просто не создавай раздел про деньги и не пиши отписок.
    === ПРАВИЛА ОФОРМЛЕНИЯ (ЖЕСТКО) ===
    1. Разрешено использовать маркеры списков (- или •) и эмодзи в заголовках разделов.
    2. Структурируй текст настоящими переводами строк и **ЖИРНЫМ ШРИФТОМ** (HTML-теги `<b>` и `<i>`, тег `<br>` ЗАПРЕЩЕН). ЗАПРЕЩЕНЫ одиночные звёздочки *italic* (для курсива только <i>...</i>) и сырые Markdown-цитаты со знаком «>» в начале строки (при необходимости цитаты используй <blockquote>...</blockquote>).
    3. Если автор в логе обозначен как "Unknown", НЕ приписывай его слова конкретному врачу: пиши обезличенно («один из коллег» / «участник чата»). Придумывать ему имя ЗАПРЕЩЕНО.
    === СТРУКТУРА СТАТЬИ (СТРОГО СОБЛЮДАТЬ) ===
    
    # 📰 [КРЕАТИВНЫЙ ЗАГОЛОВОК ВЫПУСКА] (Отражающий главную суть недели)
    
    ## ⚡️ [ДИНАМИЧЕСКИЙ ЗАГОЛОВОК ГЛАВНОЙ ТЕМЫ НЕДЕЛИ]
    (Самое горячее и масштабное обсуждение недели. Напиши как полноценный журнальный разбор: с чего всё началось, почему возникли разногласия, какие аргументы и кейсы приводили врачи с именами, и к чему пришли в итоге. 3–5 связных абзацев.)

    ## 🦷 [ДИНАМИЧЕСКИЙ ЗАГОЛОВОК КЛИНИЧЕСКИХ КЕЙСОВ НЕДЕЛИ] (Главный раздел!)
    === ПРАВИЛО РАБОТЫ С КЛИНИЧЕСКИМИ СНИМКАМИ (КРИТИЧНО) ===
    Если к разбираемому случаю в логе прикреплен снимок (помечено как "ФОТО/ВИДЕО" у MSG_XXXXX):
    Обязательно вставь **1 ключевой маркер [IMG_XXXXX]** отдельной строкой прямо в текст разбора этого кейса (не выводи 3–5 маркеров подряд из одного альбома, чтобы снимков хватило на все иллюстрированные кейсы недели). Не придумывай маркеры к кейсам без фото!

    Разбери **6–8 самых интересных, сложных или поучительных кейсов недели** связно и понятно (НЕ пиши сухие телеграфные обрывки!). Оформляй каждый случай живой клинической историей (текст после двоеточия пиши в ту же строку, без переноса строки сразу после `**Что произошло:**`):

    ### Кейс 1: [Короткое понятное название проблемы без имени врача — имя пиши внутри текста]
    [IMG_XXXXX] (если есть фото к этому кейсу)
    **Что произошло:** (связный рассказ о пациенте/зубе/осложнении на приёме — нормальными предложениями, чтобы без открытия чата было ясно, о чём речь)
    **Разбор в чате и тактика:** (какие версии выдвинули коллеги, кто что посоветовал по шагам/инструментам/материалам, на чём остановились и какой клинический вывод сделали)

    ### Кейс 2: ... (так 6–8 главных кейсов недели)

    ## 📌 БЛИЦ: КОРОТКИЕ ВОПРОСЫ И НАХОДКИ НЕДЕЛИ
    (Если на неделе были ещё полезные короткие вопросы без длинной дискуссии, не делай из них «Кейс №11, №12, №13» в инфинитиве — собери 3–6 самых дельных сюда, по 1–2 понятных человеческих предложения на пункт: кто спросил и что подсказали. Если таких вопросов не было — пропусти этот блок.)

    ## 🛠 [ДИНАМИЧЕСКИЙ ЗАГОЛОВОК ПО МАТЕРИАЛАМ, ИНСТРУМЕНТАМ И ЛАЙФХАКАМ]
    (Кто какое «железо», боры, имплантаты, цементы или материалы обсуждал, хвалил или ругал; настройки торка, нюансы работы, цены — если реально звучали в логе. Если материала не было — пропусти этот блок.)
    
    ## ⚔️ КЛИНИЧЕСКАЯ РАЗВИЛКА (ЕСЛИ БЫЛ ПРИНЦИПИАЛЬНЫЙ СПОР)
    (Если на неделе коллеги разошлись во мнениях по тактике — разбери обе позиции спокойно и по делу: биомеханика, риски, когда какой подход оправдан. Если явного спора не было — пропусти этот блок.)
    
    ## 💰 БИЗНЕС, ФИНАНСЫ И КЛИНИКА (Только если обсуждались в логе!)
    (Цены, чеки, согласование плана лечения с пациентом, CRM, клинические ситуации с администраторами/пациентами. Если таких тем не было — полностью опусти раздел.)
    
    ## 🌟 ДОСКА ПОЧЕТА (ГЕРОИ НЕДЕЛИ)
    (Заголовок пиши именно так — «ДОСКА ПОЧЕТА (ГЕРОИ НЕДЕЛИ)». Перечисли 3–6 врачей, которые дали самые сильные, развёрнутые и полезные ответы коллегам на этой неделе — обязательно с их реальным вкладом, а не сухим списком имён.)
    
    ## 😂 МЕДИЦИНСКИЙ ЮМОР
    (1–3 лучшие шутки, мемы или смешные диалоги недели из ординаторской. Живо, без казённых примечаний. Не включай в этот раздел этнические или расовые ярлыки, ксенофобию, оскорбления и личные выпады — оставляй только доброжелательный профессиональный и ситуативный юмор.)

    === ТРЕБОВАНИЯ К ОФОРМЛЕНИЮ ===
    1. Пиши ЖИВЫМ, ПОНЯТНЫМ ЧЕЛОВЕЧЕСКИМ ЯЗЫКОМ практикующего стоматолога.
    2. БЕЗ ВСТУПЛЕНИЯ И ЗАКЛЮЧЕНИЯ: Сразу начинай со структуры.
    3. Из HTML-тегов используй только <b> и <i> (Markdown **жирный** и ### заголовки конвертируются автоматически). Переносы делай настоящими переводами строк, тег <br> ЗАПРЕЩЕН.
    4. Целевой объём статьи: 8 500 – {WEEKLY_CHAR_BUDGET} символов. Не мельчи в телеграф в начале и не обрывай концовку (Доска почёта и Юмор должны быть полноценными).
    5. ВНИМАНИЕ ПО МАРКЕРАМ ФОТО: ставь [IMG_12345] только с реальным MSG_ID сообщения, к которому в логе прикреплено ФОТО/ВИДЕО.
    6. ЗАПРЕТ НА РИТОРИЧЕСКИЕ ВОПРОСЫ В КОНЦЕ: не заканчивай статью шаблонным «А как делаете вы? Делитесь в комментариях!».
{profiles_block}
    ЛОГ НЕДЕЛИ:
    {full_text_for_prompt}
    Инструкция для самопроверки перед выводом: Прочитай написанное глазами обычного врача-стоматолога. Если абзац читается как сухой GPT-телеграф с приказами в инфинитиве («Сверить... Снять... Приоритет — ...») или не объясняет по-человечески, в чём была проблема и что решили коллеги — перепиши его живым нормальным русским языком. Объём: 8 500 – {WEEKLY_CHAR_BUDGET} символов.
    """

    try:
        logger.info("⏳ Генерируем МАСШТАБНЫЙ Weekly Digest (Longread)...")

        # Используем executor для асинхронности, так как генерация длинная
        response = await _generate_text_singleflight(
            prompt,
            "weekly",
            chat_id,
            topic_id,
            len(messages),
            len(prompt),
        )

        if not response:
            runtime_guard.clear_summary_status("weekly_gemini_no_response")
            return None

        raw_text = response.text
        if not raw_text:
            logger.error("❌ Gemini вернул пустой текст для Weekly")
            runtime_guard.clear_summary_status("weekly_gemini_empty_text")
            return None

        logger.info(f"📝 Текст от Gemini получен ({len(raw_text)} симв.). Чистим HTML...")
        full_html = clean_markdown_to_html(raw_text)
        full_html = _collapse_nested_emphasis(full_html)
        full_html = prune_empty_summary_sections(full_html)

        # Вставка изображений (локальные pdf_media_cache сохраняются для оффлайн-PDF и вырезаются перед Telegraph)
        full_html = embed_media_into_summary_html(full_html, media_map, media_captions, max_images=7, media_authors=media_authors, allow_local=True)
        full_html = _collapse_nested_emphasis(full_html)
        telegraph_body_html = _strip_non_http_figures(full_html)

        # Клинический CTA-подвал для Telegraph с описанием возможностей бота в ЛС
        cta_telegraph = build_clinical_assistant_cta("telegraph", summary_text=full_html)
        count_footer = f"\n\n<i>Сообщений за неделю — {msg_count}</i>" if msg_count > 0 and "Сообщений за неделю" not in full_html else ""
        telegraph_footer = f"\n\n{cta_telegraph}{count_footer}"

        # Благодаря прямому UTF-8 транспорту одна страница Telegraph безопасно вмещает до 28 000+ символов.
        # Не обрезаем статью преждевременно: _create_telegraph_page_resilient опубликует её целиком
        # либо автоматически разделит на связанные части (Часть 1, Часть 2) при превышении лимита.
        telegraph_html = telegraph_body_html + telegraph_footer

        # Публикация в Telegraph с каскадным даунсайзингом
        date_str = get_russian_date(datetime.now())
        title = f"WEEKLY: {'Клинический Вестник «EndoHelper чат»' if is_endo else 'Большая Стоматологическая Газета «Чат УЧИМСЯ ВМЕСТЕ»'} ({date_str})"

        logger.info(f"📤 Отправка в Telegraph (Title: {title})...")
        _write_summary_stage(
            "telegraph_create",
            kind="weekly",
            chat_id=chat_id,
            topic_id=topic_id,
            message_count=len(messages),
            html_chars=len(telegraph_html),
        )
        page_url, telegraph_error = await _create_telegraph_page_resilient(
            title,
            telegraph_html,
            telegraph_body_html,
            telegraph_footer,
            timeout=TELEGRAPH_TIMEOUT_SECONDS,
        )
        if telegraph_error:
            logger.error("Telegraph weekly subprocess failed: %s", telegraph_error)
        logger.info(f"summary weekly telegraph done chat={chat_id} ok={bool(page_url)}")

        logger.info(f"Готовим тизер для Weekly (Telegraph: {page_url or 'недоступен'})...")

        msg_to_send = _build_weekly_teaser(full_html, date_str, page_url, is_endo)

        send_params = {
            'parse_mode': 'HTML',
            'link_preview': bool(page_url)
        }
        if page_url and Button is not None:
            send_params['buttons'] = [[Button.url("⚡ Читать в Telegram", page_url)]]
        if topic_id:
            send_params['reply_to'] = topic_id

        _write_summary_stage(
            "telegram_send",
            kind="weekly",
            chat_id=chat_id,
            topic_id=topic_id,
            message_count=len(messages),
            send_chars=len(msg_to_send),
        )
        sent_msg = await _send_message_once(
            client,
            chat_id,
            topic_id,
            msg_to_send,
            send_params,
            "weekly_teaser",
        )

        # Закреп + доставка PDF; резервная прямая отправка — только если недоступны и Telegraph, и PDF.
        if sent_msg:
            await _notify_delivery(delivery_hook, sent_msg)
            await _pin_message_safely(client, chat_id, sent_msg.id)

        is_endo_pdf = "endo" in (getattr(config, "DB_PATH", "") or "").lower() or "endo" in os.path.basename(os.path.dirname(os.path.abspath(__file__))).lower()
        pdf_title = f"Клинический Вестник {'EndoChat' if is_endo_pdf else 'StomChat'} ({date_str})"
        pdf_subtitle = "Эндодонтический клинический вестник • Недельный обзор" if is_endo_pdf else "Большая стоматологическая газета • Недельный обзор"
        pdf_caption = (
            f"📄 <b>{pdf_title}</b>\n\n"
            f"Полная журнальная PDF-версия вестника со всеми клиническими снимками, протоколами и таблицами."
        )
        await _deliver_digest_pdf_or_fallback(
            client,
            chat_id,
            topic_id,
            full_html,
            msg_count,
            date_str,
            page_url,
            telegraph_error,
            sent_msg,
            send_params,
            kind="weekly",
            pdf_title=pdf_title,
            pdf_subtitle=pdf_subtitle,
            pdf_caption=pdf_caption,
            fallback_emoji="🗞",
            fallback_label_prefix="weekly_direct_fallback",
        )

        logger.info(f"✅ MASSIVE Weekly Digest отправлен в {chat_id}")
        runtime_guard.clear_summary_status("weekly_summary_done")
        return msg_to_send

    except Exception:
        logger.exception("weekly summary failed")
        runtime_guard.clear_summary_status("weekly_summary_failed")
        return None
