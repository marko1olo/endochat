"""
digest_pdf.py — Генератор полиграфического PDF-вестника (EndoChat / StomChat).

Преобразует аналитический лонгрид (HTML/Markdown) в сверстанный медицинский журнал
формата A4 на базе Playwright Chromium Headless:
- Поддержка впекания клинических рентгенограмм и фотопротоколов (CDN / локальные файлы).
- Медицинская верстка с разделителями разделов, бейджами и карточками кейсов.
- Колонтитулы со сквозной нумерацией страниц (@page CSS Paged Media).
- Изоляция ошибок: сбой рендера PDF не ломает публикацию в Telegraph.
- Динамический брендинг: 100% байтовый паритет между репозиториями EndoChat и StomChat.
"""

import asyncio
import base64
import html
import logging
import os
import re
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Optional, Dict

logger = logging.getLogger(__name__)

PDF_OUTPUT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "pdf_digests"))
LOGO_PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), "assets", "docendo_logo.png"))

# Семафор строгого взаимного исключения: не более 1 процесса Chromium одновременно,
# чтобы гарантированно укладываться в потолок 750M cgroup на 1GB micro-VPS.
_PDF_SEMAPHORE = None
_PDF_SEMAPHORE_LOOP = None


def _get_pdf_semaphore():
    global _PDF_SEMAPHORE, _PDF_SEMAPHORE_LOOP
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None

    if _PDF_SEMAPHORE is None or (current_loop is not None and _PDF_SEMAPHORE_LOOP is not current_loop):
        _PDF_SEMAPHORE = asyncio.Semaphore(1)
        _PDF_SEMAPHORE_LOOP = current_loop
    return _PDF_SEMAPHORE


def _is_endo_environment() -> bool:
    """
    Динамически определяет принадлежность к проекту EndoChat или StomChat
    на основе параметров config (DB_PATH, BOT_USERNAME, SOURCE_CHAT_ID),
    переменных окружения и структуры директорий.
    """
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
    except Exception as cfg_err:
        logger.debug("_is_endo_environment config lookup skipped: %s", cfg_err)

    # Переменные окружения
    env_db = str(os.getenv("DB_PATH", "")).lower()
    if "endo" in env_db:
        return True
    if "stomat" in env_db or "stomchat" in env_db:
        return False

    env_bot = str(
        os.getenv("BOT_USERNAME", "")
        or os.getenv("BOT_DISPLAY_NAME", "")
        or ""
    ).lower()
    if "stom" in env_bot or "docendo" in env_bot:
        return False
    if "endo" in env_bot:
        return True
    if os.getenv("ENDOCHAT_BOT_ID") and not os.getenv("STOMCHAT_BOT_ID"):
        return True
    if os.getenv("STOMCHAT_BOT_ID") and not os.getenv("ENDOCHAT_BOT_ID"):
        return False

    # Имя директории проекта
    cur_dir = os.path.basename(os.path.dirname(os.path.abspath(__file__))).lower()
    if "endo" in cur_dir:
        return True

    return False


def _get_branding_info() -> Dict[str, str]:
    """Возвращает контекстно-зависимый комплект брендинга и типографики для PDF."""
    if _is_endo_environment():
        return {
            "journal_title": "EndoChat • Клинический вестник эндодонтии",
            "journal_title_upper": "ENDOCHAT • КЛИНИЧЕСКИЙ ВЕСТНИК ЭНДОДОНТИИ",
            "community_name": "EndoHelper чат (Эндодонтия под микроскопом)",
            "subtitle_default": "Клинический дайджест сообщества «EndoHelper чат»",
            "standard_name": "Практическая клиническая эндодонтия",
            "source_name": "Практикующие врачи-эндодонтисты",
            "file_prefix": "EndoChat_Digest_",
            "promo_title": "ПОМОЩНИК У МИКРОСКОПА",
            "promo_desc": (
                "Коллеги, бот сообщества — это ваш персональный клинический эндодонтический ассистент прямо в Telegram. "
                "Напишите ему в личные сообщения для мгновенного разбора кейса:"
            ),
            "promo_vision_title": "🔬 Мульти-анализ снимков и КЛКТ",
            "promo_vision_desc": (
                "Присылайте в ЛС прицельные радиовизиограммы, срезы КЛКТ и фото эндодоступа. "
                "Бот оценивает анатомию каналов (MB2, C-shape), кривизну корней, апикальный периодонтит (PAI), "
                "качество обтурации и признаки трещин (VRF)."
            ),
            "promo_pharma_title": "💊 Эндодонтическая фармакология и анестезия",
            "promo_pharma_desc": (
                "Точный расчет анестезии при горячем пульпите по весу и соматике (ASA), "
                "подбор схем купирования симптоматического апикального периодонтита (flare-up) и строгие показания к антибиотикам."
            ),
            "promo_protocols_title": "📚 Клинические протоколы (/protocols)",
            "promo_protocols_desc": (
                "Пошаговые алгоритмы доказательной эндодонтии: протокол ультразвуковой активации PUI/EDDY, "
                "байпас отломка файла, закрытие перфораций МТА/Biodentine, гидравлическая биокерамика, билдап с сохранением феррула."
            ),
            "promo_profile_title": "👤 Клиническая память врача (/profile)",
            "promo_profile_desc": (
                "Бот помнит вашу файловую систему, оптику (микроскоп/бинокуляры), "
                "используемые силеры и стаж, адаптируя рекомендации под ваш инструментарий."
            ),
            "promo_cta": "разберите клинический эндодонтический кейс или снимок прямо сейчас.",
            "footer_text": (
                "Материалы подготовлены на основе клинических обсуждений врачебного сообщества EndoChat. "
                "Предназначено для врачей-стоматологов и эндодонтов в образовательных и клинических целях."
            ),
        }
    else:
        return {
            "journal_title": "StomChat • Клинический вестник стоматологии",
            "journal_title_upper": "STOMCHAT • КЛИНИЧЕСКИЙ ВЕСТНИК СТОМАТОЛОГИИ",
            "community_name": "«Чат УЧИМСЯ ВМЕСТЕ» (Учимся Вместе • Стоматология)",
            "subtitle_default": "Клинический дайджест «Чат УЧИМСЯ ВМЕСТЕ»",
            "standard_name": "Доказательная клиническая стоматология",
            "source_name": "Практикующие врачи-стоматологи",
            "file_prefix": "StomChat_Digest_",
            "promo_title": "КЛИНИЧЕСКИЙ АССИСТЕНТ НА ПРИЕМЕ",
            "promo_desc": (
                "Коллеги, бот сообщества — это ваш персональный клинический ассистент врача-стоматолога прямо в Telegram. "
                "Напишите ему в личные сообщения для мгновенного разбора кейса:"
            ),
            "promo_vision_title": "🔬 Мульти-анализ снимков и КЛКТ",
            "promo_vision_desc": (
                "Присылайте в ЛС прицельные рентгенограммы, ОПТГ, срезы КЛКТ и клинические фото. "
                "Бот анализирует краевое прилегание, периапикальные изменения, дефекты реставраций и костные карманы."
            ),
            "promo_pharma_title": "💊 Стоматологическая фармакология и анестезия",
            "promo_pharma_desc": (
                "Точный расчет карпул анестетиков по весу и соматике (ASA), "
                "дифференцированный выбор вазоконстриктора, схемы премедикации и рациональная антибиотикотерапия."
            ),
            "promo_protocols_title": "📚 Клинические протоколы (/protocols)",
            "promo_protocols_desc": (
                "Пошаговые алгоритмы доказательной стоматологии: адгезивные протоколы (Total-Etch vs Self-Etch), "
                "изоляция коффердамом, препарирование под микроскопом, прямая и непрямая реставрация."
            ),
            "promo_profile_title": "👤 Клиническая память врача (/profile)",
            "promo_profile_desc": (
                "Бот помнит ваши предпочтения по композитам, бондинговым системам, "
                "анестетикам и оптике, персонализируя клинические ответы под вашу практику."
            ),
            "promo_cta": "разберите клинический случай, снимок или фармакологию прямо сейчас.",
            "footer_text": (
                "Материалы подготовлены на основе клинических обсуждений профессионального стоматологического сообщества. "
                "Предназначено для врачей-стоматологов в образовательных и клинических целях."
            ),
        }


def _get_bot_username() -> str:
    """Возвращает актуальный username бота для колонтитулов и промо-блоков PDF."""
    try:
        import assistant
        u = getattr(assistant, "BOT_USERNAME", None)
        if u:
            return str(u).lstrip("@")
    except Exception as ast_err:
        logger.debug("_get_bot_username assistant lookup skipped: %s", ast_err)
    is_endo = _is_endo_environment()
    try:
        import config
        u = getattr(config, "BOT_USERNAME", None) or (
            getattr(config, "ENDOCHAT_BOT_USERNAME", None) if is_endo else getattr(config, "STOMCHAT_BOT_USERNAME", None)
        )
        if u:
            return str(u).lstrip("@")
    except Exception as cfg_err:
        logger.debug("_get_bot_username config lookup skipped: %s", cfg_err)
    u = os.getenv("BOT_USERNAME") or os.getenv("ENDOCHAT_BOT_USERNAME" if is_endo else "STOMCHAT_BOT_USERNAME")
    if u:
        return u.lstrip("@")
    return "endohelp_bot" if is_endo else "docendo_bot"


def cleanup_old_digests(output_dir: str = PDF_OUTPUT_DIR, max_age_days: int = 3, max_files: int = 15) -> int:
    """
    Удаляет устаревшие PDF-документы и превью для предотвращения переполнения диска
    на серверах с ограниченными ресурсами (1GB micro-VPS).
    Сохраняет не более max_files самых свежих файлов.
    """
    if not os.path.exists(output_dir):
        return 0
    now = time.time()
    cutoff_time = now - (max_age_days * 86400)
    removed_count = 0
    try:
        entries = []
        for fname in os.listdir(output_dir):
            if fname.endswith((".pdf", ".png")):
                fpath = os.path.join(output_dir, fname)
                if os.path.isfile(fpath):
                    entries.append((fpath, os.path.getmtime(fpath)))

        # Сортируем по времени изменения (от старых к новым)
        entries.sort(key=lambda x: x[1])

        # 1. Удаляем файлы старше max_age_days или сверх квоты max_files
        for fpath, mtime in entries:
            if (len(entries) - removed_count > max_files) or (mtime < cutoff_time):
                try:
                    os.remove(fpath)
                    removed_count += 1
                except Exception as del_err:
                    logger.debug("Could not remove old digest file %s: %s", fpath, del_err)
    except Exception as e:
        logger.warning("Error during digest cleanup: %s", e)
    return removed_count


_ALLOWED_LOCAL_IMAGE_EXTS = frozenset({
    ".jpg", ".jpeg", ".png", ".webp", ".bmp", ".heic", ".heif", ".tif", ".tiff",
})

_LOGO_MIME_BY_EXT = {
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}

_IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_IMG_SRC_ATTR_RE = re.compile(r"""(\bsrc\s*=\s*)(["'])([^"']*)\2""", re.IGNORECASE)


def _get_logo_data_uri(assets_dir: Optional[str] = None) -> tuple[str, str]:
    """Возвращает (data_uri, alt_text) логотипа с поддержкой EndoChat/StomChat и banner.svg."""
    is_endo = _is_endo_environment()
    base_assets = assets_dir or os.path.join(os.path.dirname(__file__), "assets")
    candidates = (
        ("endohelp_logo.png", "docendo_logo.png", "docendo_bot_avatar.png", "banner.svg")
        if is_endo
        else ("docendo_logo.png", "docendo_bot_avatar.png", "banner.svg")
    )
    alt_text = "EndoChat" if is_endo else "Docendo Discimus"
    for cand in candidates:
        p = os.path.abspath(os.path.join(base_assets, cand))
        if os.path.isfile(p):
            try:
                ext = os.path.splitext(cand)[1].lower()
                mime = _LOGO_MIME_BY_EXT.get(ext, "image/png")
                with open(p, "rb") as f:
                    b64 = base64.b64encode(f.read()).decode("ascii")
                return f"data:{mime};base64,{b64}", alt_text
            except Exception as e:
                logger.warning("Could not read logo image %s: %s", p, e)
    return "", alt_text


def _get_logo_base64() -> str:
    """Возвращает base64-строку официального логотипа (без префикса data:), если файл существует."""
    data_uri, _ = _get_logo_data_uri()
    if "," in data_uri:
        return data_uri.split(",", 1)[1]
    return ""


def _get_allowed_local_image_roots() -> list[str]:
    """Возвращает список разрешённых корневых каталогов для оффлайн-встраивания локальных снимков."""
    repo_root = os.path.dirname(os.path.abspath(__file__))
    raw_roots = [
        os.path.join(repo_root, "assets"),
        os.path.join(repo_root, "temp_media"),
        os.path.join(repo_root, "pdf_media_cache"),
        os.path.join(repo_root, "pdf_digests"),
        os.path.join(repo_root, "media"),
        os.path.join(repo_root, "_archive", "media"),
        os.path.join(repo_root, "archive", "media"),
        PDF_OUTPUT_DIR,
        tempfile.gettempdir(),
    ]
    try:
        import media_tools
        for attr in ("MEDIA_TEMP_DIR", "PDF_MEDIA_CACHE_DIR"):
            mt_dir = getattr(media_tools, attr, None)
            if mt_dir:
                raw_roots.append(str(mt_dir))
    except Exception as mt_err:
        logger.debug("_get_allowed_local_image_roots media_tools lookup skipped: %s", mt_err)

    roots: list[str] = []
    seen = set()
    for r in raw_roots:
        try:
            norm = os.path.normcase(os.path.realpath(r))
            if norm not in seen:
                seen.add(norm)
                roots.append(norm)
        except OSError as norm_err:
            logger.debug("Skipping invalid image root %s: %s", r, norm_err)
    return roots


def _is_path_within_roots(real_path: str, allowed_roots: list[str]) -> bool:
    norm_target = os.path.normcase(os.path.realpath(real_path))
    for root in allowed_roots:
        try:
            if os.path.commonpath([root, norm_target]) == root:
                return True
        except ValueError:
            continue
    return False


def _embed_local_images_as_data_uris(html_body: str) -> str:
    """Конвертирует локальные <img src=...> из разрешённых папок в EXIF-очищенные data URI."""
    if not html_body or "<img" not in html_body.lower():
        return html_body

    import media_tools

    repo_root = os.path.dirname(os.path.abspath(__file__))
    allowed_roots = _get_allowed_local_image_roots()

    def _replace_img_tag(tag_match: re.Match) -> str:
        tag = tag_match.group(0)
        src_match = _IMG_SRC_ATTR_RE.search(tag)
        if not src_match:
            return tag
        prefix, quote, raw_val = src_match.groups()
        val = html.unescape(raw_val).strip()
        if not val:
            return tag
        val_low = val.lower()
        if val_low.startswith(("data:", "http://", "https://", "blob:", "about:", "//")):
            return tag

        candidate_path = None
        if val_low.startswith("file:"):
            parsed = urllib.parse.urlparse(val)
            netloc = (parsed.netloc or "").strip()
            if netloc and netloc.lower() != "localhost":
                if len(netloc) == 2 and netloc[1] == ":":
                    candidate_path = urllib.request.url2pathname(f"/{netloc}{parsed.path}")
                else:
                    logger.warning("digest_pdf blocked non-local file:// image host: %s", val[:120])
                    return tag[:src_match.start()] + f'{prefix}{quote}{quote}' + tag[src_match.end():]
            else:
                candidate_path = urllib.request.url2pathname(parsed.path)
        else:
            candidate_path = val if os.path.isabs(val) else os.path.join(repo_root, val)

        try:
            real_path = os.path.realpath(candidate_path)
        except OSError as path_err:
            logger.warning("digest_pdf invalid local image path %s: %s", val[:120], path_err)
            return tag[:src_match.start()] + f'{prefix}{quote}{quote}' + tag[src_match.end():]

        if not _is_path_within_roots(real_path, allowed_roots):
            logger.warning("digest_pdf blocked local image outside allowed directories: %s", val[:120])
            return tag[:src_match.start()] + f'{prefix}{quote}{quote}' + tag[src_match.end():]

        ext = os.path.splitext(real_path)[1].lower()
        if ext not in _ALLOWED_LOCAL_IMAGE_EXTS:
            logger.warning("digest_pdf blocked disallowed local image extension: %s", val[:120])
            return tag[:src_match.start()] + f'{prefix}{quote}{quote}' + tag[src_match.end():]

        if not os.path.isfile(real_path):
            logger.warning("digest_pdf local image file not found: %s", real_path)
            return tag[:src_match.start()] + f'{prefix}{quote}{quote}' + tag[src_match.end():]

        data_uri = media_tools.build_safe_pdf_image_data_uri(real_path, max_dim=720, quality=70)
        if not data_uri:
            logger.warning("digest_pdf could not convert local image to safe data URI: %s", real_path)
            return tag[:src_match.start()] + f'{prefix}{quote}{quote}' + tag[src_match.end():]

        return tag[:src_match.start()] + f"{prefix}{quote}{data_uri}{quote}" + tag[src_match.end():]

    return _IMG_TAG_RE.sub(_replace_img_tag, html_body)


_PDF_CHAR_TRANSLATION = str.maketrans({
    "\u2011": "-",   # non-breaking hyphen (unsupported by Arial / fallback fonts)
    "\u2010": "-",   # Unicode hyphen (unsupported by Arial / fallback fonts)
    "\u2012": "-",   # figure dash
    "\u00ad": "-",   # soft hyphen
    "\ufffd": "-",   # replacement character
    "\u202f": " ",   # narrow no-break space
    "\u00a0": " ",   # no-break space
    "\u2060": "",    # word joiner (unsupported by Segoe UI / Arial)
    "\u200b": "",    # zero-width space
})


_LONE_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")


def _sanitize_utf8_text(val: str) -> str:
    """Убирает битые UTF-16 суррогаты и нормализует неподдерживаемые PDF-шрифтами символы."""
    if not val:
        return ""
    cleaned = _LONE_SURROGATE_RE.sub("", str(val))
    cleaned = cleaned.encode("utf-8", errors="replace").decode("utf-8")
    return cleaned.translate(_PDF_CHAR_TRANSLATION)


def _build_journal_html(
    html_body: str,
    title: str,
    subtitle: str = "",
    msg_count: int = 0,
    date_str: str = "",
) -> str:
    """Оборачивает фрагменты разбора в полноценный HTML-документ журнальной верстки."""
    branding = _get_branding_info()
    now_date = date_str or datetime.now().strftime("%d.%m.%Y")
    clean_title = html.escape(_sanitize_utf8_text(title or branding["journal_title"]))
    bot_username = _get_bot_username()
    clean_subtitle = html.escape(_sanitize_utf8_text(subtitle or f"{branding['subtitle_default']} (@{bot_username})"))
    logo_uri, logo_alt = _get_logo_data_uri()

    html_body = _sanitize_utf8_text(html_body)
    # Защита от инъекций/зависания скриптов и фреймов при рендере в headless Chromium
    html_body = re.sub(r'(?is)<(script|iframe|object|embed)\b[^>]*>[\s\S]*?</\1>', '', html_body)
    html_body = re.sub(r'(?is)<(script|iframe|object|embed)\b[^>]*>', '', html_body)
    # Оффлайн-встраивание разрешённых локальных изображений с удалением EXIF/GPS/XMP
    html_body = _embed_local_images_as_data_uris(html_body)

    # 1. Если во входящем HTML уже присутствует текстовый CTA ассистента (из Telegraph),
    # срезаем его только в хвосте документа (последние 1200 символов), чтобы упоминание
    # в середине статьи никогда не удалило остальной текст выпуска.
    _cta_tail_window = 1200
    for _cta_pat in (
        r'(?:<hr[^>]*>\s*)?<(?:h[2-4]|p|div)[^>]*>\s*(?:<b>|<strong>)?\s*🤖\s*(?:Клинический|Эндодонтический)\s+ассистент',
        r'(?:<hr[^>]*>\s*)?<h3[^>]*>\s*🤖\s*(?:Клинический|Эндодонтический)\s+ассистент',
        r'(?:<hr[^>]*>\s*)?<p[^>]*>\s*(?:🤖|💬)\s*(?:<b>|<strong>)?\s*(?:Клинический|Эндодонтический)\s+ассистент',
        r'(?:<hr[^>]*>\s*)?<(?:h[2-4]|p|div)[^>]*>\s*(?:<b>|<strong>)?\s*(?:🤖|💬|🩺)?\s*Ассистент\s+у\s+кресла',
    ):
        _cta_min_start = max(0, len(html_body) - _cta_tail_window)
        _cta_tail_match = next(
            (m for m in re.finditer(_cta_pat, html_body, flags=re.IGNORECASE) if m.start() >= _cta_min_start),
            None,
        )
        if _cta_tail_match is not None:
            html_body = html_body[:_cta_tail_match.start()].strip()
    # Удаляем служебную пометку об обрезке Telegraph, если она попала в PDF
    html_body = re.sub(r'<p>\s*\[Отчет сокращен[^\]]*\]\s*</p>', '', html_body, flags=re.IGNORECASE)
    html_body = re.sub(r'\[Отчет сокращен[^\]]*\]', '', html_body, flags=re.IGNORECASE)
    html_body = re.sub(r'<p>\s*(?:<i>)?\s*Сообщений за период[\s\S]*?</p>', '', html_body, flags=re.IGNORECASE)

    # 1.1 Защита от повисшей пунктуации, вложенных <b><b> и пустых переносов после вставки медиа
    for _tag in ("b", "strong"):
        _nested_pat = re.compile(rf'<{_tag}>([^<]*)<{_tag}>([^<]*)</{_tag}>([^<]*)</{_tag}>', re.IGNORECASE)
        for _ in range(4):
            _nxt = _nested_pat.sub(rf'<{_tag}>\1\2\3</{_tag}>', html_body)
            if _nxt == html_body:
                break
            html_body = _nxt
    html_body = re.sub(r'<p>\s*(?:<br[^>]*>)?\s*</p>', '', html_body, flags=re.IGNORECASE)
    html_body = re.sub(r'<p>\s*[.,;:!?—\-]\s*(?:<br[^>]*>)?\s*</p>', '', html_body, flags=re.IGNORECASE)
    html_body = re.sub(r'(<p[^>]*>)\s*(?:[.,;:!?—]|-(?!\d))\s*(?:<br[^>]*>)?\s*', r'\1', html_body, flags=re.IGNORECASE)
    html_body = re.sub(r'(<p[^>]*>)(?:\s*<br[^>]*>)+\s*', r'\1', html_body, flags=re.IGNORECASE)

    # 1.2 Нормализуем абзацы и сырые markdown-цитаты (> / &gt;) в <blockquote>
    _quote_line_re = re.compile(
        r'^(?:(?P<open><(?:b|strong|i|em)\b[^>]*>)[ \t]*)?(?:&gt;|>)(?:[ \t]+(?=\S)|(?![ \t\d&>]|$))(?P<body>[\s\S]*)$',
        re.IGNORECASE,
    )

    def _split_blockquotes_in_block(block: str) -> list[str]:
        stripped = block.strip()
        if not stripped:
            return []
        if stripped.startswith(("<figure", "<table", "<thead", "<tbody", "<tr", "<th", "<td", "<div", "<hr", "<img", "<blockquote", "<h", "<ul", "<ol", "<section", "<article")):
            return [stripped]
        inner = stripped
        wrapped_in_p = False
        p_match = re.match(r'^<p[^>]*>([\s\S]*)</p>$', stripped, re.IGNORECASE)
        if p_match:
            inner = p_match.group(1)
            wrapped_in_p = True
        raw_lines = re.split(r'(?:\r?\n|<br\s*/?>)', inner)
        if not any(_quote_line_re.match(ln.strip()) for ln in raw_lines):
            return [stripped]
        blocks: list[str] = []
        cur_type = None
        cur_lines: list[str] = []

        def _flush():
            if not cur_lines:
                return
            joined = "<br>".join(cur_lines).strip()
            if not joined:
                return
            if cur_type == "quote":
                blocks.append(f"<blockquote>{joined}</blockquote>")
            else:
                blocks.append(f"<p>{joined}</p>")

        for ln in raw_lines:
            ln_s = ln.strip()
            if not ln_s:
                continue
            qm = _quote_line_re.match(ln_s)
            if qm:
                if cur_type != "quote":
                    _flush()
                    cur_type = "quote"
                    cur_lines = []
                quote_open = qm.group("open") or ""
                cur_lines.append(f"{quote_open}{qm.group('body').strip()}")
            else:
                if cur_type != "text":
                    _flush()
                    cur_type = "text"
                    cur_lines = []
                cur_lines.append(ln_s)
        _flush()
        return blocks if blocks else ([stripped] if wrapped_in_p else [])

    paragraphs = html_body.split('\n\n')
    formatted_body = []
    for p in paragraphs:
        p = p.strip()
        if not p:
            continue
        # Очищаем внутренний текст от тегов для проверки на повисшую пунктуацию
        is_block_media = (
            p.startswith(("<figure", "<table", "<thead", "<tbody", "<tr", "<th", "<td", "<div", "<hr", "<img"))
            or "<table" in p.lower()
            or "<img" in p.lower()
        )
        if not is_block_media:
            inner_plain = re.sub(r'<[^>]+>', '', p).strip()
            if not inner_plain or re.match(r'^[.,;:!?—\-\s]+$', inner_plain):
                continue
            # Срезаем повисшие знаки препинания в самом начале абзаца (сохраняя отрицательные числа вида -2 мм)
            p = re.sub(r'^(<p[^>]*>)?\s*(?:[.,;:!?—]|-(?!\d))\s*', r'\1', p)

        for chunk in _split_blockquotes_in_block(p):
            if chunk.startswith(("<h", "<p", "<figure", "<blockquote", "<ul", "<ol", "<hr", "<img", "<div", "<table", "<thead", "<tbody", "<tr", "<th", "<td", "<section", "<article")):
                formatted_body.append(chunk)
            else:
                p_br = chunk.replace("\n", "<br>")
                formatted_body.append(f"<p>{p_br}</p>")
    processed_body = "\n".join(formatted_body)

    # 2. Стилизуем блоки разделов (с эмодзи или номерами) в акцентные полосы
    SECTION_KEYWORDS = (
        r'ТЕОРЕТИЧЕСКИЙ СПРАВОЧНИК|ТЕМА ДНЯ|КЛИНИЧЕСКИЙ ФОКУС(?: ДНЯ)?|КЛИНИЧЕСКИЕ КЕЙСЫ|КЛИНИЧЕСКАЯ ПАНОРАМА|'
        r'РЫНОК И ДЕНЬГИ|ФИНАНСЫ И РЫНОК|БИЗНЕС, ФИНАНСЫ И ПРАВО|БИЗНЕС И ПРАВО|'
        r'КЛИНИЧЕСКИЕ ТОНКОСТИ(?: И НЮАНСЫ)?|ПРАКТИЧЕСКИЕ ПРОТОКОЛЫ(?: И СОВЕТЫ)?|'
        r'КЛИНИЧЕСКАЯ РАЗВИЛКА|АНАЛИЗ ГЛАВНОГО СПОРА|АНАЛИЗ СПОРА|'
        r'СРАВНИТЕЛЬНЫЙ АНАЛИЗ(?: И МАТЕРИАЛОВЕДЕНИЕ)?|ОБЗОР МАТЕРИАЛОВ|'
        r'ЮМОР(?: / ЦИТАТЫ)?|МЕДИЦИНСКИЙ ЮМОР|ЭКСПЕРТ ДНЯ|ЭКСПЕРТЫ ВЫПУСКА|'
        r'ИНСТРУМЕНТАЛЬНАЯ КЛАДОВАЯ|АНАТОМИЯ ОШИБКИ|ПСИХОЛОГИЯ И КОММУНИКАЦИЯ|'
        r'ДОКАЗАТЕЛЬНАЯ БАЗА|ЭРГОНОМИКА И ТЕХНИКА|НАСТРОЙКИ И ПАРАМЕТРЫ|'
        r'ФАРМАКОЛОГИЧЕСКИЙ НАДЗОР|МИКРО-ЛАЙФХАКИ(?: ДНЯ)?|РЕНТГЕНОЛОГИЧЕСКИЙ КОНСИЛИУМ|'
        r'ЦИФРОВОЙ ПРОТОКОЛ|ЭСТЕТИЧЕСКИЙ ЦЕНЗ|ПАРОДОНТОЛОГИЧЕСКИЙ СТАТУС|'
        r'ЮРИДИЧЕСКИЙ ЩИТ|ПЕРЕОЦЕНКА ЦЕННОСТЕЙ|БИТВА БРЕНДОВ|МЕНЕДЖМЕНТ КЛИНИКИ|'
        r'ХИМИЯ МАТЕРИАЛОВ|КЛИНИЧЕСКИЙ РАЗБОР ПОД МИКРОСКОПОМ|КЛИНИЧЕСКАЯ ГАЛЕРЕЯ|'
        r'ГЕРОИ(?: НЕДЕЛИ)?|ДОСКА ПОЧЕТА|ГЛАВНАЯ ТЕМА|ОККЛЮЗИЯ|ХИРУРГИЯ|ЭНДОДОНТИЯ|ТЕРАПИЯ|ОРТОПЕДИЯ'
    )

    def _header_replacer(match):
        header_text = match.group(1).strip()
        header_text = re.sub(r'^##\s*', '', header_text).strip()
        header_text = re.sub(r'</?(?:b|strong)\b[^>]*>', '', header_text, flags=re.IGNORECASE).strip()
        rest = (match.group(2) if len(match.groups()) > 1 and match.group(2) else "").strip()
        rest = re.sub(r'^(?:[.,;:!?—\s]|-(?!\d)|<br[^>]*>|</?(?:b|strong)\b[^>]*>)+', '', rest, flags=re.IGNORECASE).strip()
        rest_html = f"\n<p>{rest}</p>" if rest else ""
        return (
            f'<div class="section-banner">'
            f'  <div class="section-title">{header_text}</div>'
            f'</div>{rest_html}'
        )

    # 2.1 Известные именованные разделы (Daily и Weekly), даже если они слиты с текстом абзаца
    processed_body = re.sub(
        r'<(?:p|h[2-4])>\s*(?:<b>|<strong>)?\s*(?:##\s*)?('
        r'(?:[0-9\.]+\s*)?[\U00010000-\U0010ffff\u2000-\u32ff\ufe00-\ufe0f#]+\s*(?:' + SECTION_KEYWORDS + r')'
        r'[^<\n:]*'
        r'(?:\s*\([^)]*\))?'
        r'(?:\s*:[^<\n]*?[A-ZА-ЯЁ0-9\s/«»—\(\)\-\.\?]*)?'
        r')'
        r'(?:</b>|</strong>)?(?:\s*<br[^>]*>|\s+)?([\s\S]*?)</(?:p|h[2-4])>',
        _header_replacer,
        processed_body,
        flags=re.IGNORECASE,
    )

    def _isolated_section_banner(m):
        sec_title = re.sub(r"^##\s*", "", m.group(1)).strip()
        return f'<div class="section-banner"><div class="section-title">{sec_title}</div></div>'

    # 2.2 Изолированные жирные заголовки разделов вида <b>1. 🔥 ...</b> или <b>## ⚡️ ...</b>
    processed_body = re.sub(
        r'<p>\s*(?:<b>|<strong>)\s*(?:##\s*)?((?:[0-9\.]+\s*)?[\U00010000-\U0010ffff\u2000-\u32ff\ufe00-\ufe0f#]+[^<]+)(?:</b>|</strong>)\s*</p>',
        _isolated_section_banner,
        processed_body,
    )

    # 2.3 Оборачиваем раздел Доски Почета / Героев недели в неразрывный блок, чтобы не резать список на две страницы
    def _heroes_replacer(match):
        header = match.group(1)
        content = match.group(2)
        return (
            f'<div class="heroes-card">'
            f'  <div class="section-banner"><div class="section-title">{header}</div></div>\n'
            f'  {content}'
            f'</div>'
        )

    processed_body = re.sub(
        r'<div class="section-banner">\s*<div class="section-title">([^<]*(?:ДОСКА ПОЧЕТА|ГЕРОИ|ЭКСПЕРТЫ)[^<]*)</div>\s*</div>\s*([\s\S]*?)(?=(?:<div class="section-banner"|<div class="case-card"|<div class="journal-footer"|\Z))',
        _heroes_replacer,
        processed_body,
    )

    # 3. Стилизуем подзаголовки клинических кейсов в карточки с бейджем и нумерацией
    has_numbered_cases = bool(re.search(
        r'<(?:p|h[2-4])>\s*(?:<b>|<strong>)\s*(?:###\s*)?(?:Кейс|Случай|Клинический кейс)\s*№?[0-9\.]*',
        processed_body,
        re.IGNORECASE
    ))

    if has_numbered_cases:
        case_start_pat = r'(?:(?:Кейс|Случай|Клинический кейс)\s*№?[0-9\.]*(?:(?!</b>|</strong>|</p>|</h[2-4]>)[\s\S])*?)'
        case_bound_pat = r'(?:<figure>[\s\S]*?</figure>\s*)?<p>\s*(?:<b>|<strong>)\s*(?:###\s*)?(?:Кейс|Случай|Клинический кейс)\s*№?[0-9\.]*'
    else:
        case_start_pat = r'(?:▶️\s*СИТУАЦИЯ(?:(?!</b>|</strong>|</p>|</h[2-4]>)[\s\S])*?)'
        case_bound_pat = r'(?:<figure>[\s\S]*?</figure>\s*)?<p>\s*(?:<b>|<strong>)\s*(?:###\s*)?▶️\s*СИТУАЦИЯ'

    case_counter = 0
    def _case_replacer(match):
        nonlocal case_counter
        case_counter += 1
        preceding_fig = (match.group(1) or "").strip()
        case_title = match.group(2).strip()
        case_title = re.sub(r'^###\s*', '', case_title).strip()
        case_title = re.sub(r'</?(?:b|strong)\b[^>]*>', '', case_title, flags=re.IGNORECASE).strip()
        clean_case_title = re.sub(r'^(?:Кейс|Случай|Клинический кейс)\s*№?\s*\d+[:\s\-–—.]*', '', case_title, flags=re.IGNORECASE).strip() or case_title
        rest = (match.group(3) or "").strip()
        rest = re.sub(r'^(?:<br\s*/?>|\s+|</?(?:b|strong)\b[^>]*>)+', '', rest, flags=re.IGNORECASE).strip()
        rest_html = f"\n<p>{rest}</p>" if rest else ""
        case_body = (match.group(4) or "").strip()
        fig_html = f"  {preceding_fig}\n" if preceding_fig else ""
        return (
            f'<div class="case-card">'
            f'  <div class="case-header">'
            f'    <span class="case-badge">🦷 КЛИНИЧЕСКИЙ СЛУЧАЙ #{case_counter}</span>'
            f'    <span class="case-title">{clean_case_title}</span>'
            f'  </div>{rest_html}\n'
            f'{fig_html}'
            f'  {case_body}\n'
            f'</div>'
        )

    processed_body = re.sub(
        rf'(?:(<figure>[\s\S]*?</figure>)\s*)?'
        rf'<p>\s*(?:<b>|<strong>)\s*(?:###\s*)?({case_start_pat})'
        rf'(?:</b>|</strong>)(?:\s*<br\s*/?>|\s+)?([\s\S]*?)</p>'
        rf'\s*([\s\S]*?)'
        rf'(?=(?:<div class="section-banner"|{case_bound_pat}|<div class="heroes-card"|<div class="journal-footer"|<h[2-4]\b|<hr\b|<p>\s*(?:<b>|<strong>)\s*Другие\s+клинические\s+ситуации|\Z))',
        _case_replacer,
        processed_body,
        flags=re.IGNORECASE,
    )

    # 3.1 Стилизуем клинический вывод кейса (EBM-вердикт эксперта и вариации) в акцентный контейнер .case-conclusion
    VERDICT_KEYWORDS = (
        r'EBM[-\s]*вердикт(?:\s+эксперта)?|'
        r'Вердикт(?:\s+эксперта)?(?:\s*\(EBM\))?|'
        r'EBM[-\s]*вывод(?:\s+эксперта)?|'
        r'Клинический\s+(?:вердикт|вывод)(?:\s+эксперта)?|'
        r'ВЫВОД(?:Ы)?\s+ЭКСПЕРТА|'
        r'ИТОГОВЫЙ\s+ВЕРДИКТ'
    )
    emoji_pat = r'(?:🎯|⚖️?|💡|📌|✅|🔬|🦷)'

    verdict_header_pat = (
        rf'(?:{emoji_pat}+\s*)?'
        rf'(?:<b>|<strong>|\*\*)\s*(?:{emoji_pat}+\s*)?(?:{VERDICT_KEYWORDS}|ВЫВОД(?:Ы)?|ИТОГ)[^<*]*?(?:</b>|</strong>|\*\*)\s*:?|'
        rf'(?:{emoji_pat}+\s*)?(?:{VERDICT_KEYWORDS})[^<:\n]*:'
    )

    # 3.1.1 Если вердикт идет внутри <p> после переноса строки <br>
    def _verdict_inline_replacer(m):
        before = m.group(1).rstrip()
        raw_header = m.group(2).strip()
        body = m.group(3).strip()
        header_text = re.sub(r'</?(?:b|strong)>|\*\*', '', raw_header).strip()
        header_text = re.sub(r':\s*$', '', header_text).strip() + ':'
        body = re.sub(r'^(?:</?(?:b|strong|span)>|\s+|:\s*)+', '', body).strip()
        return f'{before}</p>\n<div class="case-conclusion"><strong>{header_text}</strong> {body}</div>'

    pat_verdict_inline = re.compile(
        rf'(<p[^>]*>[\s\S]*?)(?:<br\s*/?>\s*)+'
        rf'({verdict_header_pat})\s*'
        rf'([\s\S]*?)</p>',
        re.IGNORECASE,
    )
    processed_body = pat_verdict_inline.sub(_verdict_inline_replacer, processed_body)

    # 3.1.2 Если вердикт занимает отдельный тег <p> или <li>
    def _verdict_block_replacer(m):
        raw_header = m.group(1).strip()
        body = m.group(2).strip()
        header_text = re.sub(r'</?(?:b|strong)>|\*\*', '', raw_header).strip()
        header_text = re.sub(r':\s*$', '', header_text).strip() + ':'
        body = re.sub(r'^(?:</?(?:b|strong|span)>|\s+|:\s*)+', '', body).strip()
        return f'<div class="case-conclusion"><strong>{header_text}</strong> {body}</div>'

    pat_verdict_block = re.compile(
        rf'<(?:p|li)[^>]*>\s*'
        rf'({verdict_header_pat})\s*'
        rf'([\s\S]*?)</(?:p|li)>',
        re.IGNORECASE,
    )
    processed_body = pat_verdict_block.sub(_verdict_block_replacer, processed_body)

    # 3.2 Стилизуем клинические алерты и предостережения в блок .clinical-alert-box
    ALERT_KEYWORDS = (
        r'КЛИНИЧЕСКИЙ\s+АЛЕРТ|КЛИНИЧЕСКОЕ\s+ПРЕДОСТЕРЕЖЕНИЕ|ПРЕДОСТЕРЕЖЕНИЕ|'
        r'КРАСНЫЕ\s+ФЛАГИ|RED\s*FLAGS?|ПРОТИВОПОКАЗАНИ[ЕЯ]|'
        r'КРИТИЧЕСК(?:ОЕ|ИЙ)\s+(?:ПРЕДУПРЕЖДЕНИЕ|РИСК|ОСЛОЖНЕНИЕ)|'
        r'ЭКСТРЕНН(?:АЯ|ЫЙ)\s+(?:ТАКТИКА|ПОМОЩЬ|АЛЕРТ)|SOS'
    )
    GENERIC_ALERT_KEYWORDS = r'ОСТОРОЖНО|ВНИМАНИЕ|ВАЖНО'
    alert_emoji = r'(?:⚠️?|🚨|🛑|⚡|❗)'
    alert_header_pat = (
        rf'(?:{alert_emoji}+\s*)?'
        rf'(?:<b>|<strong>|\*\*)\s*(?:{alert_emoji}+\s*)?(?:{ALERT_KEYWORDS})[^<*]*?(?:</b>|</strong>|\*\*)\s*:?|'
        rf'(?:{alert_emoji}+\s*)(?:<b>|<strong>|\*\*)\s*(?:{GENERIC_ALERT_KEYWORDS})[^<*]*?(?:</b>|</strong>|\*\*)\s*:?|'
        rf'(?:<b>|<strong>|\*\*)\s*(?:{alert_emoji}+\s+)(?:{GENERIC_ALERT_KEYWORDS})[^<*]*?(?:</b>|</strong>|\*\*)\s*:?|'
        rf'(?:{alert_emoji}+\s*)?(?:{ALERT_KEYWORDS})[^<:\n]*:|'
        rf'(?:{alert_emoji}+\s+)(?:{GENERIC_ALERT_KEYWORDS})[^<:\n]*:'
    )

    def _alert_replacer(m):
        raw_header = m.group(1).strip()
        body = m.group(2).strip()
        header_text = re.sub(r'</?(?:b|strong)>|\*\*', '', raw_header).strip()
        header_text = re.sub(r':\s*$', '', header_text).strip() + ':'
        body = re.sub(r'^(?:</?(?:b|strong|span)>|\s+|:\s*)+', '', body).strip()
        return f'<div class="clinical-alert-box"><strong>{header_text}</strong> {body}</div>'

    pat_alert_block = re.compile(
        rf'<(?:p|li)[^>]*>\s*'
        rf'({alert_header_pat})\s*'
        rf'([\s\S]*?)</(?:p|li)>',
        re.IGNORECASE,
    )
    processed_body = pat_alert_block.sub(_alert_replacer, processed_body)

    # 4. Сквозная академическая нумерация иллюстраций (Рис. 1, Рис. 2...)
    fig_idx = 0
    def _figure_numberer(match):
        nonlocal fig_idx
        fig_idx += 1
        img_tag = match.group(1)
        cap_text = match.group(2).strip()
        if not re.match(r'^(?:Рис(?:унок|\.)?|Фото)\s*\d+', cap_text, re.IGNORECASE):
            numbered_cap = f'<b>Рис. {fig_idx}.</b> {cap_text}'
        else:
            numbered_cap = cap_text
        return f'<figure>{img_tag}<figcaption>{numbered_cap}</figcaption></figure>'

    processed_body = re.sub(
        r'<figure>\s*(<img[^>]+>)\s*<figcaption>([\s\S]*?)</figcaption>\s*</figure>',
        _figure_numberer,
        processed_body,
    )

    # 5. Если две фигуры идут подряд, объединяем их в аккуратную двухколоночную галерею (парное сравнение)
    fig_pattern = r'(<figure>(?:(?!</?figure>)[\s\S])*?</figure>)'
    gallery_pattern = re.compile(rf'{fig_pattern}\s*{fig_pattern}')
    processed_body = gallery_pattern.sub(r'<div class="figures-gallery-2col">\1\2</div>', processed_body)

    # 5.5 Безопасный рендер остаточного одиночного *курсива* (без URL, HTML-тегов, <code>, <pre>, <a>, <i>, <em> и формул вида 2 * 3)
    _protected_html_re = re.compile(
        r'(<code\b[^>]*>[\s\S]*?</code>|<pre\b[^>]*>[\s\S]*?</pre>|<a\b[^>]*>[\s\S]*?</a>|<i\b[^>]*>[\s\S]*?</i>|<em\b[^>]*>[\s\S]*?</em>|<[^>]+>)',
        re.IGNORECASE,
    )
    _inline_url_re = re.compile(r'(https?://[^\s<>"]+|www\.[^\s<>"]+)', re.IGNORECASE)
    _single_italic_re = re.compile(r'(?<![*\w])\*([^\s*](?:[^*\n]*?[^\s*])?)\*(?![*\w])')

    def _render_safe_italic_markdown(raw_html: str) -> str:
        tokens = _protected_html_re.split(raw_html)
        for i in range(0, len(tokens), 2):
            seg = tokens[i]
            if not seg or "*" not in seg:
                continue
            url_parts = _inline_url_re.split(seg)
            for j in range(0, len(url_parts), 2):
                chunk = url_parts[j]
                if chunk and "*" in chunk:
                    url_parts[j] = _single_italic_re.sub(r'<i>\1</i>', chunk)
            tokens[i] = "".join(url_parts)
        return "".join(tokens)

    processed_body = _render_safe_italic_markdown(processed_body)

    # 6. Микротипографика: неразрывные пробелы после коротких предлогов и правильные тире
    # Обрабатываем только текстовые сегменты (не трогаем HTML-теги, href и атрибуты)
    _prep_re = re.compile(r'(?i)(?<![\wа-яё])(в|во|у|и|с|к|ко|о|на|по|под|из|до|за|от)\s+')
    _dash_re = re.compile(r'(\s+)[-—–](\s+)')

    def _apply_microtypography(t: str) -> str:
        parts = re.split(r'(<[^>]+>)', t)
        for i in range(0, len(parts), 2):
            seg = parts[i]
            if not seg:
                continue
            seg = _prep_re.sub(r'\1&nbsp;', seg)
            seg = _dash_re.sub(r'&nbsp;&mdash;\2', seg)
            parts[i] = seg
        return "".join(parts)

    processed_body = re.sub(
        r'(<(?:p|figcaption|li|blockquote)[^>]*>)([\s\S]*?)(</(?:p|figcaption|li|blockquote)>)',
        lambda m: f"{m.group(1)}{_apply_microtypography(m.group(2))}{m.group(3)}",
        processed_body,
    )

    doc_html = f"""<!DOCTYPE html>
<html lang="ru">
<head>
    <meta charset="utf-8">
    <title>{clean_title}</title>
    <style>
        @page {{
            size: A4 portrait;
            margin: 16mm 14mm 18mm 14mm;
            @bottom-left {{
                content: "{branding['journal_title']}";
                font-family: "Segoe UI", -apple-system, BlinkMacSystemFont, Roboto, "DejaVu Sans", "Liberation Sans", "Noto Sans", Arial, sans-serif;
                font-size: 8pt;
                color: #64748b;
            }}
            @bottom-right {{
                content: "Стр. " counter(page);
                font-family: "Segoe UI", -apple-system, BlinkMacSystemFont, Roboto, "DejaVu Sans", "Liberation Sans", "Noto Sans", Arial, sans-serif;
                font-size: 8pt;
                font-weight: 600;
                color: #334155;
            }}
        }}

        * {{
            box-sizing: border-box;
            -webkit-print-color-adjust: exact;
            print-color-adjust: exact;
        }}

        body {{
            font-family: "Segoe UI", -apple-system, BlinkMacSystemFont, Roboto, "DejaVu Sans", "Liberation Sans", "Noto Sans", "Helvetica Neue", Arial, sans-serif;
            font-size: 9.5pt;
            line-height: 1.52;
            color: #1e293b;
            background-color: #ffffff;
            margin: 0;
            padding: 0;
            orphans: 3;
            widows: 3;
        }}

        /* Шапка журнала */
        .journal-header {{
            border-bottom: 3px solid #0284c7;
            padding-bottom: 12px;
            margin-bottom: 16px;
            display: flex;
            justify-content: space-between;
            align-items: center;
        }}

        .journal-header-left {{
            display: flex;
            align-items: center;
            gap: 14px;
        }}

        .journal-emblem {{
            width: 50px;
            height: 50px;
            border-radius: 50%;
            border: 1.5px solid #cbd5e1;
            box-shadow: 0 2px 5px rgba(0, 0, 0, 0.08);
            object-fit: cover;
            flex-shrink: 0;
        }}

        .journal-brand {{
            flex: 1;
        }}

        .journal-logo {{
            font-size: 16pt;
            font-weight: 800;
            letter-spacing: -0.3px;
            color: #0f172a;
            text-transform: uppercase;
            margin: 0 0 3px 0;
        }}

        .journal-logo span {{
            color: #0284c7;
        }}

        .journal-subtitle {{
            font-size: 8.5pt;
            color: #475569;
            margin: 0;
            font-weight: 500;
        }}

        .journal-meta {{
            text-align: right;
            font-size: 8.5pt;
            color: #64748b;
        }}

        .meta-pill {{
            display: inline-block;
            background: #f1f5f9;
            border: 1px solid #cbd5e1;
            border-radius: 12px;
            padding: 3px 9px;
            font-weight: 600;
            color: #0f172a;
            margin-left: 4px;
        }}

        /* Инфо-панель выпуска */
        .issue-summary-bar {{
            background: linear-gradient(135deg, #f8fafc 0%, #edf2f7 100%);
            border: 1px solid #e2e8f0;
            border-radius: 6px;
            padding: 8px 14px;
            margin-bottom: 18px;
            display: flex;
            justify-content: space-around;
            font-size: 8.5pt;
            color: #334155;
        }}

        .issue-summary-item strong {{
            color: #0284c7;
        }}

        /* Разделы статьи */
        .section-banner {{
            background: #f8fafc;
            border-left: 4px solid #0284c7;
            border-top: 1px solid #e2e8f0;
            border-right: 1px solid #e2e8f0;
            border-bottom: 1px solid #e2e8f0;
            border-radius: 4px;
            padding: 5px 10px;
            margin-top: 13px;
            margin-bottom: 7px;
            page-break-inside: avoid;
            break-inside: avoid;
            page-break-after: avoid;
            break-after: avoid;
        }}

        .section-title {{
            font-size: 10.5pt;
            font-weight: 700;
            color: #0f172a;
        }}

        /* Защита критических клинических блоков от разрыва страниц */
        .clinical-alert-box,
        .case-card,
        .case-conclusion,
        .summary-section {{
            break-inside: avoid;
            page-break-inside: avoid;
        }}

        /* Карточки клинических кейсов */
        .case-card {{
            background: #ffffff;
            border: 1px solid #e2e8f0;
            border-left: 4px solid #0284c7;
            border-radius: 6px;
            padding: 8px 12px 6px 12px;
            margin: 10px 0;
            page-break-inside: avoid;
            break-inside: avoid;
            box-shadow: 0 1px 4px rgba(0, 0, 0, 0.04);
            clear: both;
        }}

        /* Акцентный контейнер клинического вывода / EBM-вердикта */
        .case-conclusion {{
            background: #f0fdf4;
            border: 1px solid #bbf7d0;
            border-left: 4px solid #16a34a;
            border-radius: 4px;
            padding: 7px 11px;
            margin: 8px 0;
            font-size: 9pt;
            color: #14532d;
            page-break-inside: avoid;
            break-inside: avoid;
            page-break-before: avoid;
            break-before: avoid;
            box-shadow: 0 1px 3px rgba(22, 163, 74, 0.08);
        }}

        .case-conclusion strong, .case-conclusion b {{
            color: #15803d;
            font-weight: 700;
        }}

        /* Клинические алерты и предостережения */
        .clinical-alert-box {{
            background: #fffbeb;
            border: 1px solid #fde68a;
            border-left: 4px solid #f59e0b;
            border-radius: 4px;
            padding: 7px 11px;
            margin: 8px 0;
            font-size: 9pt;
            color: #92400e;
            page-break-inside: avoid;
            break-inside: avoid;
            box-shadow: 0 1px 3px rgba(245, 158, 11, 0.06);
        }}

        .clinical-alert-box strong, .clinical-alert-box b {{
            color: #b45309;
            font-weight: 700;
        }}

        /* Контейнер раздела сводки / дайджеста */
        .summary-section {{
            margin: 12px 0;
            page-break-inside: avoid;
            break-inside: avoid;
            clear: both;
        }}

        /* Карточка доски почета / героев недели */
        .heroes-card {{
            background: linear-gradient(135deg, #fffdf7 0%, #fefcf3 100%);
            border: 1px solid #fde68a;
            border-left: 4px solid #f59e0b;
            border-radius: 6px;
            padding: 12px 16px 10px 16px;
            margin: 16px 0;
            page-break-inside: avoid;
            break-inside: avoid;
            box-shadow: 0 1px 4px rgba(245, 158, 11, 0.08);
            clear: both;
        }}

        .heroes-card .section-banner {{
            background: transparent;
            border: none;
            padding: 0 0 8px 0;
            margin: 0 0 10px 0;
            border-bottom: 1px solid #fef3c7;
        }}

        .heroes-card .section-title {{
            color: #92400e;
            font-size: 11pt;
            font-weight: 800;
        }}

        .case-header {{
            margin: 0 0 8px 0;
            padding: 0 0 6px 0;
            border-bottom: 1px solid #f1f5f9;
            page-break-inside: avoid;
            break-inside: avoid;
            page-break-after: avoid;
            break-after: avoid;
            display: flex;
            align-items: center;
            gap: 10px;
            clear: both;
            width: 100%;
        }}

        .case-badge {{
            display: inline-flex;
            align-items: center;
            background: #0284c7;
            color: #ffffff;
            font-size: 7.5pt;
            font-weight: 700;
            padding: 2.5px 8px;
            border-radius: 4px;
            letter-spacing: 0.4px;
            text-transform: uppercase;
            white-space: nowrap;
        }}

        .case-title {{
            font-size: 10pt;
            font-weight: 700;
            color: #0f172a;
            line-height: 1.3;
        }}

        /* Основной текст и полиграфическая гигиена */
        p {{
            margin: 0 0 8px 0;
            text-align: justify;
            text-justify: inter-word;
            text-align-last: left;
            orphans: 3;
            widows: 3;
            hyphens: auto;
            -webkit-hyphens: auto;
            hyphenate-limit-chars: 6 3 3;
            hyphenate-limit-lines: 2;
            hyphenate-limit-last: page;
            -webkit-hyphenate-limit-last: page;
            word-break: normal;
            overflow-wrap: break-word;
        }}

        b, strong {{
            font-weight: 600;
            color: #0f172a;
        }}

        i, em {{
            color: #475569;
        }}

        /* Списки и буллеты */
        ul, ol {{
            margin: 4px 0 10px 18px;
            padding: 0;
        }}

        li {{
            margin-bottom: 4px;
            orphans: 3;
            widows: 3;
        }}

        /* Клинические таблицы и сравнительные матрицы */
        table.clinical-table, table {{
            width: 100%;
            border-collapse: collapse;
            margin: 12px 0 14px 0;
            font-size: 8.5pt;
            line-height: 1.4;
            page-break-inside: avoid;
            break-inside: avoid;
            box-shadow: 0 1px 3px rgba(0, 0, 0, 0.05);
            border-radius: 4px;
            overflow: hidden;
            clear: both;
        }}

        table.clinical-table thead tr, table thead tr {{
            background: linear-gradient(135deg, #0284c7 0%, #0369a1 100%);
            color: #ffffff;
            text-align: left;
            font-weight: 700;
        }}

        table.clinical-table th, table th {{
            padding: 7px 10px;
            border: 1px solid #cbd5e1;
            font-size: 8.5pt;
            letter-spacing: 0.02em;
        }}

        table.clinical-table td, table td {{
            padding: 6px 10px;
            border: 1px solid #e2e8f0;
            vertical-align: top;
            color: #1e293b;
        }}

        table.clinical-table tbody tr:nth-child(even), table tbody tr:nth-child(even) {{
            background-color: #f8fafc;
        }}

        /* Двухколоночная галерея для парных клинических снимков */
        .figures-gallery-2col {{
            display: flex;
            gap: 14px;
            justify-content: center;
            align-items: flex-start;
            margin: 12px 0;
            page-break-inside: avoid;
            break-inside: avoid;
            clear: both;
            width: 100%;
        }}

        .figures-gallery-2col figure {{
            flex: 1;
            max-width: 48%;
            margin: 0;
            display: block;
        }}

        .figures-gallery-2col figure img {{
            max-height: 240px;
        }}

        /* Фигуры и клинические снимки */
        figure {{
            margin: 8px auto;
            text-align: center;
            page-break-inside: avoid;
            break-inside: avoid;
            max-width: 92%;
            display: block;
            clear: both;
        }}

        figure img {{
            max-width: 100%;
            max-height: 220px;
            border-radius: 6px;
            border: 1px solid #cbd5e1;
            box-shadow: 0 3px 6px -1px rgba(0, 0, 0, 0.08);
            object-fit: contain;
            background: #f8fafc;
        }}

        figcaption {{
            margin-top: 4px;
            font-size: 8pt;
            color: #475569;
            line-height: 1.35;
        }}

        figcaption b {{
            color: #0284c7;
            font-weight: 700;
        }}

        /* Цитаты и редакционные врезки */
        blockquote {{
            margin: 12px 0;
            padding: 8px 14px;
            border-left: 3.5px solid #0284c7;
            background: linear-gradient(135deg, #f0f9ff 0%, #f8fafc 100%);
            color: #1e293b;
            font-style: italic;
            border-radius: 0 6px 6px 0;
            page-break-inside: avoid;
            break-inside: avoid;
            font-size: 9pt;
            line-height: 1.5;
            orphans: 3;
            widows: 3;
        }}

        blockquote b, blockquote strong {{
            color: #0369a1;
            font-style: normal;
        }}

        .journal-closing-block {{
            margin-top: 14px;
            page-break-inside: avoid;
            break-inside: avoid;
        }}

        /* Промо-блок клинического ассистента в ЛС */
        .assistant-promo-card {{
            margin: 0 0 8px 0;
            padding: 11px 15px;
            background: linear-gradient(135deg, #0f172a 0%, #1e293b 100%);
            color: #f8fafc;
            border-radius: 8px;
            border-left: 4px solid #38bdf8;
            page-break-inside: avoid;
            break-inside: avoid;
        }}

        .assistant-promo-title {{
            font-size: 10pt;
            font-weight: 800;
            letter-spacing: 0.5px;
            color: #38bdf8;
            margin-bottom: 5px;
        }}

        .assistant-promo-desc {{
            font-size: 8pt;
            color: #cbd5e1;
            margin-bottom: 8px;
            line-height: 1.35;
        }}

        .assistant-promo-grid {{
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 7px;
            margin-bottom: 8px;
        }}

        .assistant-promo-item {{
            background: rgba(255, 255, 255, 0.05);
            border: 1px solid rgba(255, 255, 255, 0.1);
            border-radius: 6px;
            padding: 6px 9px;
            font-size: 7.5pt;
            line-height: 1.3;
            color: #e2e8f0;
        }}

        .assistant-promo-item b {{
            color: #7dd3fc;
            display: block;
            margin-bottom: 2px;
            font-size: 7.8pt;
        }}

        .assistant-promo-cta {{
            padding-top: 6px;
            border-top: 1px solid rgba(255, 255, 255, 0.12);
            text-align: center;
            font-size: 8pt;
            color: #cbd5e1;
        }}

        .assistant-promo-cta strong {{
            color: #38bdf8;
        }}

        /* Подвал документа */
        .journal-footer {{
            margin-top: 6px;
            padding-top: 6px;
            border-top: 1px solid #e2e8f0;
            font-size: 7.5pt;
            color: #94a3b8;
            text-align: center;
            page-break-inside: avoid;
            break-inside: avoid;
        }}
    </style>
</head>
<body>
    <div class="journal-header">
        <div class="journal-header-left">
            {f'<img class="journal-emblem" src="{logo_uri}" alt="{html.escape(logo_alt)}">' if logo_uri else ''}
            <div class="journal-brand">
                <div class="journal-logo">{branding["journal_title_upper"]}</div>
                <div class="journal-subtitle">{clean_subtitle}</div>
            </div>
        </div>
        <div class="journal-meta">
            <div>Выпуск от <strong>{html.escape(_sanitize_utf8_text(str(now_date)))}</strong></div>
            {f'<div style="margin-top: 4px;"><span class="meta-pill">Сообщений: {msg_count}</span></div>' if msg_count else ''}
        </div>
    </div>

    <div class="issue-summary-bar">
        <div class="issue-summary-item">🔬 Стандарт: <strong>{branding["standard_name"]}</strong></div>
        <div class="issue-summary-item">🦷 Сообщество: <strong>{branding["community_name"]}</strong></div>
        <div class="issue-summary-item">📍 Источник: <strong>{branding["source_name"]}</strong></div>
    </div>

    <div class="journal-content">
        {processed_body}
    </div>

    <div class="journal-closing-block">
        <div class="assistant-promo-card">
            <div class="assistant-promo-title">🤖 КЛИНИЧЕСКИЙ АССИСТЕНТ @{bot_username.upper()} • {branding["promo_title"]}</div>
            <div class="assistant-promo-desc">
                {branding["promo_desc"]}
            </div>
            <div class="assistant-promo-grid">
                <div class="assistant-promo-item">
                    <b>{branding["promo_vision_title"]}</b>
                    {branding["promo_vision_desc"]}
                </div>
                <div class="assistant-promo-item">
                    <b>{branding["promo_pharma_title"]}</b>
                    {branding["promo_pharma_desc"]}
                </div>
                <div class="assistant-promo-item">
                    <b>{branding["promo_protocols_title"]}</b>
                    {branding["promo_protocols_desc"]}
                </div>
                <div class="assistant-promo-item">
                    <b>{branding["promo_profile_title"]}</b>
                    {branding["promo_profile_desc"]}
                </div>
            </div>
            <div class="assistant-promo-cta">
                👉 <strong>Напишите боту в личные сообщения: @{bot_username}</strong> — {branding["promo_cta"]}
            </div>
        </div>

        <div class="journal-footer">
            {branding["footer_text"]} Бот: @{bot_username}
        </div>
    </div>
</body>
</html>
"""
    return doc_html


async def generate_digest_pdf(
    html_content: str,
    title: str = "",
    subtitle: str = "",
    msg_count: int = 0,
    date_str: str = "",
    output_dir: str = PDF_OUTPUT_DIR,
) -> Optional[str]:
    """
    Генерирует PDF-документ журнального качества из HTML-саммари.

    Возвращает абсолютный путь к файлу PDF или None в случае ошибки.
    Безопасен к исключениям — не нарушает работу вызывающего конвейера.
    """
    if not html_content:
        logger.warning("generate_digest_pdf called with empty html_content")
        return None

    branding = _get_branding_info()
    resolved_title = title or branding["journal_title"]
    # Фоллбэк нормализации, если из старого кода или вызова без контекста пришел эндодонтический заголовок
    if not _is_endo_environment() and resolved_title == "ENDOCHAT • Клинический Вестник":
        resolved_title = branding["journal_title"]

    os.makedirs(output_dir, exist_ok=True)
    cleanup_old_digests(output_dir, max_age_days=3, max_files=15)

    timestamp = int(time.time())
    safe_date = re.sub(r'[^0-9a-zA-Z_\-]+', '_', date_str) if date_str else str(timestamp)
    filename = f"{branding['file_prefix']}{safe_date}_{timestamp}.pdf"
    output_path = os.path.join(output_dir, filename)

    full_html = _build_journal_html(
        html_body=html_content,
        title=resolved_title,
        subtitle=subtitle,
        msg_count=msg_count,
        date_str=date_str,
    )

    async with _get_pdf_semaphore():
        start_time = time.time()
        browser = None
        try:
            from playwright.async_api import async_playwright

            async with async_playwright() as p:
                launch_args = [
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    "--disable-gpu-compositing",
                    "--disable-software-rasterizer",
                    "--disable-extensions",
                    "--disable-background-networking",
                    "--js-flags=--max-old-space-size=256",
                ]
                launch_candidates = (
                    [{"channel": "chrome"}, {"channel": "msedge"}, {}]
                    if sys.platform == "win32"
                    else [{}, {"channel": "chrome"}, {"channel": "msedge"}]
                )
                browser = None
                last_launch_err = None
                for cand in launch_candidates:
                    try:
                        browser = await p.chromium.launch(
                            headless=True,
                            args=launch_args,
                            **cand
                        )
                        break
                    except Exception as launch_err:
                        last_launch_err = launch_err
                        logger.info("Chromium launch attempt with %s skipped: %s", cand, launch_err)

                if browser is None:
                    raise RuntimeError(f"Could not launch any chromium browser: {last_launch_err}")
                try:
                    async def _pdf_route_filter(route):
                        req = route.request
                        url = (req.url or "").lower()
                        if url.startswith(("data:", "blob:", "about:")):
                            await route.continue_()
                            return
                        if url.startswith("file:"):
                            await route.abort()
                            return
                        if req.resource_type == "image":
                            await route.continue_()
                            return
                        await route.abort()

                    page = await browser.new_page()
                    await page.route("**/*", _pdf_route_filter)

                    # Ставим DOM сразу по domcontentloaded и явно ждём document.images в той же странице
                    # с потолком ~3с на каждое изображение (без открытия новой страницы и asyncio.sleep(0.5)).
                    await page.set_content(full_html, wait_until="domcontentloaded", timeout=15000)
                    try:
                        await page.evaluate(
                            """async () => {
                                const imgs = Array.from(document.images || []);
                                await Promise.all(imgs.map((img) => {
                                    if (img.complete) {
                                        if (img.naturalWidth > 0 && typeof img.decode === 'function') {
                                            return new Promise((resolve) => {
                                                let done = false;
                                                const finish = () => {
                                                    if (done) return;
                                                    done = true;
                                                    clearTimeout(timer);
                                                    resolve();
                                                };
                                                const timer = setTimeout(finish, 3000);
                                                img.decode().then(finish, finish);
                                            });
                                        }
                                        return Promise.resolve();
                                    }
                                    return new Promise((resolve) => {
                                        let done = false;
                                        const finish = () => {
                                            if (done) return;
                                            done = true;
                                            clearTimeout(timer);
                                            img.removeEventListener('load', finish);
                                            img.removeEventListener('error', finish);
                                            resolve();
                                        };
                                        const timer = setTimeout(finish, 3000);
                                        img.addEventListener('load', finish, { once: true });
                                        img.addEventListener('error', finish, { once: true });
                                    });
                                }));
                            }"""
                        )
                    except Exception as img_wait_err:
                        logger.warning("Explicit document.images wait failed: %s", img_wait_err)

                    # Рендерим в PDF с точными настройками печати и жёстким таймаутом
                    await asyncio.wait_for(
                        page.pdf(
                            path=output_path,
                            format="A4",
                            print_background=True,
                            prefer_css_page_size=True,
                        ),
                        timeout=45.0,
                    )
                finally:
                    if browser:
                        try:
                            # Экранируем закрытие браузера от asyncio.CancelledError,
                            # чтобы исключить утечки зомби-процессов Chromium при отмене задачи
                            await asyncio.shield(browser.close())
                        except Exception as close_err:
                            logger.warning("Error closing playwright browser: %s", close_err)

            if os.path.exists(output_path) and os.path.getsize(output_path) > 1000:
                size_kb = os.path.getsize(output_path) / 1024
                elapsed = time.time() - start_time
                logger.info("✅ PDF digest generated successfully: %s (%.1f KB, %.2f s)", output_path, size_kb, elapsed)
                return output_path
            else:
                logger.error("PDF generation produced empty or missing file: %s", output_path)
                if os.path.exists(output_path):
                    try:
                        os.remove(output_path)
                    except OSError as rm_err:
                        logger.debug("Failed to remove empty PDF %s: %s", output_path, rm_err)
                return None

        except Exception as e:
            logger.exception("Failed to generate PDF digest: %s", e)
            if os.path.exists(output_path) and os.path.getsize(output_path) <= 1000:
                try:
                    os.remove(output_path)
                except OSError as rm_err:
                    logger.debug("Failed to remove partial PDF %s: %s", output_path, rm_err)
            return None


def render_pdf_first_page_preview(pdf_path: str, preview_png_path: str) -> bool:
    """
    Рендерит первую страницу PDF в изображение PNG через PyMuPDF (fitz)
    для визуального контроля и аналитики качества верстки.
    """
    doc = None
    try:
        import fitz  # PyMuPDF
        out_dir = os.path.dirname(os.path.abspath(preview_png_path))
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        doc = fitz.open(pdf_path)
        if len(doc) == 0:
            return False
        page = doc[0]
        # Рендер с разрешением 150 DPI для четкости текста
        pix = page.get_pixmap(dpi=150)
        pix.save(preview_png_path)
        return os.path.exists(preview_png_path)
    except Exception as e:
        logger.warning("Failed to render PDF preview: %s", e)
        return False
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception as dclose_err:
                logger.debug("fitz doc.close() failed: %s", dclose_err)
