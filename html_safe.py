"""
Безопасная работа с HTML для Telegram — общий модуль.

Telegram отклоняет сообщение с неразбираемой разметкой ЦЕЛИКОМ, а не портит
фрагмент. Практически это значит: обрезали текст посреди тега — и дайджест не
доставлен, кнопка протокола ничего не делает, статья энциклопедии не открылась.
Логика нужна минимум в двух местах (summarizer и assistant), поэтому живёт
здесь, а не копиями.
"""
import html
import logging
import re

logger = logging.getLogger(__name__)

def html_to_plain(value):
    """HTML -> плоский текст с сохранением абзацев (для запасной отправки)."""
    plain = re.sub(r"(?i)<br\s*/?>", "\n", value or "")
    plain = re.sub(r"(?i)</p\s*>", "\n\n", plain)
    plain = re.sub(r"<[^>]+>", "", plain)
    plain = html.unescape(plain)
    plain = re.sub(r"[ \t]+", " ", plain)
    plain = re.sub(r"\n{3,}", "\n\n", plain)
    return plain.strip()


# Признаки того, что Telegram не смог разобрать разметку. Обрабатывать их
# отдельно необходимо: на такую ошибку отчёт не уходит целиком, планировщик не
# помечает день отправленным и каждые 10 минут ЗАНОВО генерирует дайджест
# LLM-вызовом — до конца суток это десятки платных генераций, и ни одной

_VOID_TAGS = frozenset({"br", "img", "hr"})
_TAG_RE = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9-]*)")


_FULL_TAG_RE = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9-]*)(?:\s[^<>]*|/+)?>")

TELEGRAM_ALLOWED_TAGS = frozenset({
    "b", "strong", "i", "em", "u", "ins", "s", "strike", "del",
    "a", "code", "pre", "blockquote", "tg-spoiler", "span",
})

_VALID_ENTITY_RE = re.compile(r"&(?!(?:amp|lt|gt|quot|apos|nbsp|#\d+|#x[0-9a-fA-F]+);)")
_HREF_ATTR_RE = re.compile(r"""href\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE)
_CLASS_ATTR_RE = re.compile(r"""class\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE)


def _extract_tag_attr(raw_tag: str, attr_name: str) -> str:
    """Извлекает значение HTML-атрибута (в двойных/одинарных кавычках или без кавычек) через stdlib HTMLParser."""
    from html.parser import HTMLParser

    found = ""
    target = attr_name.lower()

    class _AttrParser(HTMLParser):
        def handle_starttag(self, _tag, attrs):
            nonlocal found
            for k, v in attrs:
                if (k or "").lower() == target and v is not None:
                    found = v
                    break

        def handle_startendtag(self, tag, attrs):
            self.handle_starttag(tag, attrs)

    try:
        parser = _AttrParser(convert_charrefs=False)
        parser.feed(raw_tag)
        parser.close()
    except Exception:
        return ""
    return found.strip()


def _sanitized_open_tag(name: str, raw_tag: str) -> str | None:
    """Нормализует открывающий тег из TELEGRAM_ALLOWED_TAGS; возвращает None, если тег невалиден."""
    if name == "a":
        href = _extract_tag_attr(raw_tag, "href")
        if not re.match(r"^(?:https?://|tg://|mailto:)", href, re.IGNORECASE):
            return None
        # Декодируем только сущности с точкой с запятой, чтобы не корёжить &region= / &section= / &copy= в URL
        _unesc_href = re.sub(
            r"&(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);",
            lambda _m: html.unescape(_m.group(0)),
            href,
        )
        safe_href = html.escape(_unesc_href, quote=True)
        return f'<a href="{safe_href}">'
    if name == "code":
        cls = _extract_tag_attr(raw_tag, "class")
        if cls and re.match(r"^[a-zA-Z0-9_.:-]+$", cls):
            return f'<code class="{cls}">'
        return "<code>"
    if name == "span":
        cls = _extract_tag_attr(raw_tag, "class")
        if "tg-spoiler" in cls.split():
            return '<span class="tg-spoiler">'
        return None
    if name == "blockquote" and re.search(r"\bexpandable\b", raw_tag, re.IGNORECASE):
        return "<blockquote expandable>"
    return f"<{name}>"


def balance_html(fragment):
    """
    Возвращает (текст_без_непарных_закрывающих, список_незакрытых_тегов).

    Незакрытые теги идут в порядке от внешнего к внутреннему — дописывать их
    нужно в обратном.

    Прежний обход закрывающий тег учитывал только при совпадении с вершиной
    стека, иначе молча его игнорировал; открывающий оставался на стеке, и в
    конец дописывался лишний закрывающий. Непарные закрывающие теги вообще не
    убирались, а Telegram отклоняет сообщение и из-за них тоже — «Unmatched
    end tag». При перекрёстных тегах (<b><i>x</b></i>) закрываем внутренние
    незакрытые теги до парного элемента в строгом порядке LIFO, а закрывающий
    без пары выбрасываем.
    """
    if not fragment:
        return "", []
    stack = []
    pieces = []
    position = 0
    for match in _FULL_TAG_RE.finditer(fragment):
        closing, name = match.group(1), match.group(2).lower()
        if name in _VOID_TAGS:
            continue
        if not closing and match.group(0).rstrip().endswith("/>"):
            continue
        if closing:
            if name in stack:
                idx = stack.index(name)
                if idx < len(stack) - 1:
                    # Строгий LIFO: закрываем внутренние теги до закрытия внешнего
                    pieces.append(fragment[position:match.start()])
                    pieces.append("".join(f"</{tag}>" for tag in reversed(stack[idx + 1:])))
                    pieces.append(match.group(0))
                    position = match.end()
                del stack[idx:]
            else:
                # Непарный закрывающий: копируем текст до него и пропускаем сам тег.
                pieces.append(fragment[position:match.start()])
                position = match.end()
        else:
            stack.append(name)
    pieces.append(fragment[position:])
    return "".join(pieces), stack


def unclosed_tags(fragment):
    return balance_html(fragment)[1]


def _open_tag_stack_with_raw(fragment: str) -> list[tuple[str, str]]:
    """Возвращает стек незакрытых тегов в виде [(tag_name, open_tag_str), ...]."""
    stack: list[tuple[str, str]] = []
    for match in _FULL_TAG_RE.finditer(fragment or ""):
        closing, name = match.group(1), match.group(2).lower()
        if name in _VOID_TAGS:
            continue
        if not closing and match.group(0).rstrip().endswith("/>"):
            continue
        if closing:
            for idx in range(len(stack) - 1, -1, -1):
                if stack[idx][0] == name:
                    del stack[idx:]
                    break
        else:
            stack.append((name, match.group(0)))
    return stack


def sanitize_telegram_html(text: str) -> str:
    """
    Приводит произвольный HTML/Markdown-фрагмент к строго валидному Telegram HTML:
    - Удаляет <script>/<style> и неподдерживаемые теги (сохраняя текст);
    - Преобразует <p>/<br>/<hr>/<ul>/<ol>/<li>/<h1-6> и остатки **bold**;
    - Экранирует голые '&', '<', '>' вне тегов, заменяет '&nbsp;' на пробел;
    - Удаляет <a> без валидного href и <b>/<i> внутри <code>;
    - Гарантирует строгую LIFO-балансировку всех тегов.
    """
    if not text:
        return ""
    s = str(text).replace("\r\n", "\n").replace("\r", "\n")
    s = s.encode("utf-8", errors="replace").decode("utf-8")
    s = re.sub(r"(?is)<(script|style)\b[^>]*>[\s\S]*?</\1>", "", s)

    # Защищаем <pre>, <code> и <a> от преобразования Markdown и блочных тегов
    protected: list[str] = []

    def _stash_block(m):
        idx = len(protected)
        protected.append(m.group(0))
        return f"\x00TGSTASH{idx}\x00"

    s = re.sub(r"(?is)<(pre|code|a)\b[^>]*>[\s\S]*?</\1>", _stash_block, s)

    # Убираем литерально экранированные неподдерживаемые теги-обёртки (&lt;div class="cl"&gt;...&lt;/div&gt;) вне code/pre
    s = re.sub(
        r"(?i)&lt;/?(?:div|section|article|header|footer|h[1-6])\b[^&\n]{0,200}&gt;",
        "\n",
        s,
    )
    s = re.sub(
        r"(?i)&lt;/?(?:span|p|font)\b[^&\n]{0,200}&gt;",
        "",
        s,
    )

    # Блочные HTML-теги -> Telegram-совместимые переводы строк / жирный / буллеты
    s = re.sub(r"(?is)<p\b[^>]*>\s*</p>", "\n", s)
    s = re.sub(r"(?is)</p>\s*<p\b[^>]*>", "\n\n", s)
    s = re.sub(r"(?is)<p\b[^>]*>", "", s)
    s = re.sub(r"(?is)</p>", "\n\n", s)
    s = re.sub(r"(?is)<br\s*/?>", "\n", s)
    s = re.sub(r"(?is)<hr\s*/?>", "\n━━━━━━━━━━\n", s)
    s = re.sub(r"(?is)</?(?:ul|ol)\b[^>]*>", "\n", s)
    s = re.sub(r"(?is)[ \t]*<li\b[^>]*>\s*(?:[•\-*]\s*)?", "\n• ", s)
    s = re.sub(r"(?is)\s*</li>", "", s)
    s = re.sub(
        r"(?is)<h[1-6]\b[^>]*>([\s\S]*?)</h[1-6]>",
        lambda m: f"\n<b>{m.group(1).strip()}</b>\n",
        s,
    )

    if "**" in s or re.search(r"(?m)^\s*\*\s+", s):
        s = re.sub(r"(?m)^\s*\*\s+", "• ", s)
        s = re.sub(r"\*\*\*([^\n*]+?)\*\*\*", r"<b><i>\1</i></b>", s)
        s = re.sub(r"\*\*([^\n*]+?)\*\*", r"<b>\1</b>", s)
        s = re.sub(r"\*\*", "", s)

    for idx, orig in enumerate(protected):
        s = s.replace(f"\x00TGSTASH{idx}\x00", orig)

    # Фильтруем теги и экранируем сырые &, <, > в текстовых сегментах
    out_parts: list[str] = []
    pos = 0
    code_depth = 0
    for match in _FULL_TAG_RE.finditer(s):
        text_seg = s[pos:match.start()]
        if text_seg:
            text_seg = text_seg.replace("&nbsp;", " ")
            text_seg = _VALID_ENTITY_RE.sub("&amp;", text_seg)
            text_seg = text_seg.replace("<", "&lt;").replace(">", "&gt;")
            out_parts.append(text_seg)

        closing = bool(match.group(1))
        name = match.group(2).lower()
        raw_tag = match.group(0)

        # Внутри <pre>/<code> любые угловые конструкции, кроме самих тегов pre/code, — это код, а не HTML-теги
        if code_depth > 0 and name not in ("pre", "code"):
            out_parts.append(html.escape(raw_tag))
            pos = match.end()
            continue

        if name in TELEGRAM_ALLOWED_TAGS:
            if closing:
                if name in ("pre", "code") and code_depth > 0:
                    code_depth -= 1
                out_parts.append(f"</{name}>")
            else:
                norm_tag = _sanitized_open_tag(name, raw_tag)
                if norm_tag is not None:
                    if name in ("pre", "code"):
                        code_depth += 1
                    out_parts.append(norm_tag)
        # Неподдерживаемый тег (<div>, <font>, <span> без tg-spoiler и др.) отбрасывается с сохранением текста
        elif name in _BLOCK_BREAK_TAGS:
            if out_parts and not out_parts[-1].endswith("\n"):
                out_parts.append("\n")
        pos = match.end()

    tail_seg = s[pos:]
    if tail_seg:
        tail_seg = tail_seg.replace("&nbsp;", " ")
        tail_seg = _VALID_ENTITY_RE.sub("&amp;", tail_seg)
        tail_seg = tail_seg.replace("<", "&lt;").replace(">", "&gt;")
        out_parts.append(tail_seg)

    cleaned = "".join(out_parts)

    # Внутри <code> не допускаем вложенных <b>/<i>/<u>/<s> (Telegram запрещает форматирование внутри <code>)
    cleaned = re.sub(
        r"(?is)(<code(?:\s[^>]*)?>)([\s\S]*?)(</code>)",
        lambda m: m.group(1) + re.sub(r"(?i)</?(?:b|strong|i|em|u|ins|s|strike|del)\b[^>]*>", "", m.group(2)) + m.group(3),
        cleaned,
    )
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()

    body, unclosed = balance_html(cleaned)
    if unclosed:
        body += "".join(f"</{tag}>" for tag in reversed(unclosed))
    return body


# Граница предложения: знак конца плюс ЛЮБОЙ пробельный символ. Искать только
# ". " (точку с пробелом) нельзя: живые статьи разделены переводами строк, и
# после точки стоит "\n\n". Замер по 30 длинным статьям вики: разрез уезжал
# назад до 759 символов, врач терял 28 686 символов там, где не влезало 19 607.
_SENTENCE_END_RE = re.compile(r"[.!?;]\s")
_TRAILING_ABBR_TOKEN_RE = re.compile(r"([a-zA-Zа-яёА-ЯЁіїєґІЇЄҐ]+(?:[-.][a-zA-Zа-яёА-ЯЁіїєґІЇЄҐ]+)*|№)$")
_CLINICAL_ABBREVIATIONS = frozenset({
    "макс", "мин", "арт", "д-р", "см", "т", "д", "п", "рис", "табл",
    "мг", "ед", "р-р", "№", "т.д", "т.п", "т.е", "т.к", "шт", "мкг",
    "мл", "мм", "кг", "проф", "доц", "прим", "гл", "стр", "вып",
    "max", "min", "dr", "prof", "fig", "tab", "mg", "ml", "vs",
    "approx", "ref", "no", "tel", "e.g", "i.e",
    "мін", "літ", "мал", "р-н", "од", "ст",
})


def _is_abbreviation_dot(head: str, pos: int) -> bool:
    if pos < 0 or pos >= len(head) or head[pos] != ".":
        return False
    m = _TRAILING_ABBR_TOKEN_RE.search(head[:pos])
    if not m:
        return False
    token = m.group(1).lower()
    if token in _CLINICAL_ABBREVIATIONS:
        return True
    if token.endswith((".д", ".п", ".е", ".к")):
        return True
    return False


# Номер следующего пункта списка не должен остаться сиротой: разрез после
# "...в пустоту.\n\n5." оставлял висящее "5." без текста, и врач видел пункт,
# которого в статье нет.
_HANGING_NUMBER_RE = re.compile(r"(?:\n|^)\s*\d+[\.\)]\s*$")
_TRAILING_TOKEN_RE = re.compile(r"\S+$")


def clip_at_sentence(text, limit):
    """
    Обрезает текст по границе предложения. Возвращает (текст, сколько НЕ показано).

    Единственная реализация на бот. Копий было три (assistant, web_lookup,
    distiller), и на 8 замеренных входах они расходились на 6; та из них, что
    резала статью врачу, приклеивала многоточие к тексту, который никто не
    обрезал, и приписывала «ещё 74 символа не поместились» к тексту, который
    помещается.

    Зачем вообще граница предложения: обрезка на полуслове — отдельный класс
    порчи. Замер по вике: 1 факт из 12 784 кончается буквой без знака конца
    предложения ('...использование клиньев и матриц в стоматологии'), и
    восстановить его уже нечем; в клиническом тексте «не более 3 мг/кг в су»
    читается как другая доза.

    Инварианты, каждый оплачен живым замером:
      * len(text) <= limit -> текст возвращается КАК ЕСТЬ, dropped = 0. Иначе
        модель видит «факт оборван» там, где он полный, и дописывает за него, а
        врач читает приписку-неправду.
      * len(результат) <= limit ВСЕГДА. Прежние копии отдавали limit+1 на 94 и
        93 входах из 264: обрезка «в бюджет» бюджет превышала.
      * len(результат) + dropped == len(text) — число в приписке врачу сходится.
      * обрыв не на границе предложения помечен многоточием, а оборванный токен
        убирается целиком: «не более 3 мг/кг в су…» читается как другая доза.
    """
    source = text or ""
    if limit <= 0:
        return "", len(source)
    if len(source) <= limit:
        return source, 0

    head = source[:limit]
    best = -1
    for match in _SENTENCE_END_RE.finditer(head):
        if _is_abbreviation_dot(head, match.start()):
            continue
        best = match.start()

    if best >= limit // 2:
        clipped = _HANGING_NUMBER_RE.sub("", head[:best + 1]).rstrip()
    else:
        cut = head.rfind(" ")
        if cut >= limit // 2:
            clipped = head[:cut] + "…"
        else:
            # Ни границы предложения, ни пробела во второй половине бюджета.
            # Возвращать head как есть нельзя: разрез приходится на середину
            # слова. Убираем оборванный токен целиком, а если весь head — один
            # токен, освобождаем место под метку обрыва, чтобы не выйти за предел.
            trimmed = _TRAILING_TOKEN_RE.sub("", head).rstrip()
            clipped = (trimmed or head[:limit - 1]) + "…"

    return clipped, len(source) - len(clipped)


def clip_at_sentence_text(text, limit):
    """
    Тот же разрез, только текст — для мест, где счётчик отброшенного не нужен.

    Это не вторая реализация и разойтись с первой не может: тело — ровно
    `clip_at_sentence(...)[0]`. Ровно тем и отличается от трёх копий, которые
    здесь свели в одну.
    """
    return clip_at_sentence(text, limit)[0]


def safe_cut_index(text, limit):
    """
    Наибольшая позиция не дальше limit, на которой резать безопасно.

    Резать нельзя ни внутри тега, ни внутри HTML-сущности. Telegram на
    нераспознанную разметку отклоняет ВЕСЬ отчёт, а не испорченный фрагмент,
    поэтому дайджест не доходит вообще — а планировщик, не пометив день
    отправленным, каждые 10 минут заново генерирует его LLM-вызовом.
    Проверено: срез ровно на "<a href=" давал в результате «<a href="h</a>».
    """
    cut = min(limit, len(text))
    if cut <= 0:
        return 0

    bracket = text.rfind("<", 0, cut)
    if bracket != -1 and text.find(">", bracket, cut) == -1:
        tail_after_bracket = text[bracket:cut]
        if re.match(r"^<(?:[/?a-zA-Z]|$)", tail_after_bracket):
            cut = bracket

    ampersand = text.rfind("&", 0, cut)
    if ampersand != -1 and cut - ampersand <= 10 and text.find(";", ampersand, cut) == -1:
        cut = ampersand

    return max(cut, 0)


def tg_utf16_len(text: str) -> int:
    """Длина строки в UTF-16 code units (как считает лимиты Telegram)."""
    return len((text or "").encode("utf-16-le")) // 2


def _utf16_prefix_index(text: str, max_units: int, start: int = 0) -> int:
    """Наибольший индекс end >= start, где tg_utf16_len(text[start:end]) <= max_units."""
    if max_units <= 0 or start >= len(text):
        return start
    units = 0
    idx = start
    n = len(text)
    while idx < n:
        step = 2 if ord(text[idx]) > 0xFFFF else 1
        if units + step > max_units:
            break
        units += step
        idx += 1
    return idx


def safe_truncate_html(html_str, max_len=9500):
    html_str = html_str or ""
    suffix = (
        "\n\n<b>[Ответ сокращен из-за лимитов Telegram]</b>"
        if max_len <= 4000
        else "<br><br><b>[Отчет сокращен из-за лимитов Telegraph]</b>"
    )

    if tg_utf16_len(html_str) <= max_len:
        # Разметку правим и без обрезки: незакрытые и непарные теги оставляет
        # сама модель, а Telegram отклоняет такое сообщение точно так же.
        body, unclosed = balance_html(html_str)
        tail = "".join(f"</{tag}>" for tag in reversed(unclosed))
        if tail or body != html_str:
            logger.warning(
                "summary html was unbalanced: closed=%s stripped=%s chars",
                tail or "-", len(html_str) - len(body),
            )
        return body + tail

    # Место под закрывающие теги и суффикс резервируем ЗАРАНЕЕ в UTF-16 units,
    # иначе результат выходит за max_len — замер до правки: запрошено 3900, получено 3958.
    budget = max_len - tg_utf16_len(suffix)
    init_cut = _utf16_prefix_index(html_str, max(0, budget))
    reserve = sum(tg_utf16_len(f"</{tag}>") for tag in unclosed_tags(html_str[:init_cut]))
    budget -= reserve
    if budget <= 0:
        plain = html_to_plain(html_str)
        return plain[: _utf16_prefix_index(plain, max(0, max_len))]

    truncated = html_str[: safe_cut_index(html_str, _utf16_prefix_index(html_str, budget))]

    # Ищем осмысленную границу обрезки (абзац, перевод строки, предложение, слово),
    # чтобы никогда не разрезать слово пополам (например, «...за детал[Отчет сокращен...]»).
    cut_pos = -1

    # 1. Граница абзаца / блока
    for marker in ("\n\n", "</p>", "<p>", "</figure>", "</div>", "</table>", "</blockquote>", "<br><br>", "<br/>\n", "<br>"):
        pos = truncated.rfind(marker)
        min_threshold = max(200, int(len(truncated) * 0.6))
        if pos >= min_threshold:
            cut_pos = pos + (len(marker) if marker in ("</p>", "</figure>", "</div>", "</table>", "</blockquote>") else 0)
            break

    # 2. Граница строки (отдельный пункт списка, автор и т.д.)
    if cut_pos == -1:
        pos = truncated.rfind("\n")
        min_threshold = max(200, int(len(truncated) * 0.7))
        if pos >= min_threshold:
            cut_pos = pos

    # 3. Граница предложения (.!?; с последующим пробелом/переносом)
    if cut_pos == -1:
        for m in _SENTENCE_END_RE.finditer(truncated):
            pos = m.end()
            min_threshold = max(200, int(len(truncated) * 0.75))
            if pos >= min_threshold:
                cut_pos = pos

    # 4. Граница слова (пробел)
    if cut_pos == -1:
        pos = truncated.rfind(" ")
        min_threshold = max(200, int(len(truncated) * 0.8))
        if pos >= min_threshold:
            cut_pos = pos

    if cut_pos > 0:
        truncated = truncated[: safe_cut_index(truncated, cut_pos)].rstrip()

    body, unclosed = balance_html(truncated)
    closers = "".join(f"</{tag}>" for tag in reversed(unclosed))
    while tg_utf16_len(body + closers + suffix) > max_len and truncated:
        shrink_units = max(1, tg_utf16_len(body + closers + suffix) - max_len)
        target_units = max(0, tg_utf16_len(truncated) - shrink_units)
        next_cut = safe_cut_index(truncated, _utf16_prefix_index(truncated, target_units))
        if next_cut >= len(truncated):
            next_cut = safe_cut_index(truncated, max(0, len(truncated) - 1))
        truncated = truncated[:next_cut].rstrip()
        body, unclosed = balance_html(truncated)
        closers = "".join(f"</{tag}>" for tag in reversed(unclosed))
    return body + closers + suffix


# Запас под закрывающие теги в конце каждой части. Telegram понимает считаные
# теги, вложенность неглубокая, поэтому 96 символов покрывают её с избытком.
_CLOSER_RESERVE = 96


def _preferred_cut(text, start, hard_end):
    """
    Где резать: по границе абзаца, иначе строки, иначе слова.

    Результат всё равно прогоняется через safe_cut_index — граница абзаца
    может оказаться внутри тега, если разметка кривая.
    """
    if hard_end >= len(text):
        return len(text)

    window = text[start:hard_end]
    for separator in ("\n\n", "\n", " "):
        position = window.rfind(separator)
        # Слишком ранний разрыв делает куски рваными: требуем хотя бы половину.
        if position > len(window) // 2:
            return safe_cut_index(text, start + position + len(separator))
    return safe_cut_index(text, hard_end)


def _build_carry_prefix(tag_stack: list[tuple[str, str]], max_prefix_len: int) -> str:
    parts = []
    total_len = 0
    for name, raw_open in tag_stack:
        if name == "a":
            if "href" not in raw_open.lower() or tg_utf16_len(raw_open) > 1024:
                continue
            tag_str = raw_open
        elif name in ("code", "span", "blockquote") and tg_utf16_len(raw_open) <= 128:
            tag_str = raw_open
        else:
            tag_str = f"<{name}>"
        tag_u16 = tg_utf16_len(tag_str)
        if total_len + tag_u16 > max_prefix_len:
            break
        parts.append(tag_str)
        total_len += tag_u16
    return "".join(parts)


def split_html(text, limit=4000):
    """
    Режет размеченный текст на части, каждая из которых валидна САМА ПО СЕБЕ.

    Прежний разделитель резал по абзацам и не следил за тегами. Ответ вида
    "<b>Заголовок\n\nтекст</b>" давал первую часть с незакрытым <b> и вторую
    с непарным </b> — Telegram отклонял ОБЕ, и врач терял весь ответ на свой
    клинический вопрос. Одиночный длинный абзац и вовсе рубился срезом
    p[i:i+4000], то есть мог разорвать тег или HTML-сущность.

    Незакрытые теги закрываются в конце части и переоткрываются в начале
    следующей, поэтому форматирование не рвётся на стыке.
    """
    text = (text or "").strip()
    if not text:
        return []

    if tg_utf16_len(text) <= limit:
        body, unclosed = balance_html(text)
        balanced = body + "".join(f"</{tag}>" for tag in reversed(unclosed))
        if tg_utf16_len(balanced) <= limit:
            if html_to_plain(balanced) or "<img" in balanced.lower():
                return [balanced]
            return []

    chunks = []
    carry_tags: list[tuple[str, str]] = []
    position = 0
    while position < len(text):
        prefix = _build_carry_prefix(carry_tags, max(0, limit // 2))
        prefix_u16 = tg_utf16_len(prefix)
        closer_est = sum(tg_utf16_len(name) + 3 for name, _ in carry_tags) + _CLOSER_RESERVE
        budget = limit - prefix_u16 - min(closer_est, max(32, limit // 4))
        if budget <= 0:
            budget = max(1, limit - prefix_u16)

        hard_end = _utf16_prefix_index(text, budget, start=position)
        end = _preferred_cut(text, position, hard_end)
        if end <= position:
            # Резать безопасно негде (гигантский тег/токен) — отдаём фрагмент плоским текстом, не теряя остаток.
            step_end = _utf16_prefix_index(text, max(1, limit), start=position)
            if step_end <= position:
                step_end = min(len(text), position + 1)
            raw_step = text[position:step_end]
            plain_step = html_to_plain(raw_step)
            p_idx = 0
            while p_idx < len(plain_step):
                p_end = _utf16_prefix_index(plain_step, max(1, limit), start=p_idx)
                if p_end <= p_idx:
                    p_end = p_idx + 1
                sub = plain_step[p_idx:p_end].strip()
                if sub:
                    chunks.append(sub)
                p_idx = p_end
            position = step_end
            carry_tags = []
            continue

        body, unclosed = balance_html(prefix + text[position:end])
        closers = "".join(f"</{tag}>" for tag in reversed(unclosed))
        piece = body + closers
        piece_u16 = tg_utf16_len(piece)
        while piece_u16 > limit and end > position + 1:
            shrink_units = max(1, (piece_u16 - limit) + 16)
            cur_span_units = tg_utf16_len(text[position:end])
            target_units = max(1, cur_span_units - shrink_units)
            next_end = safe_cut_index(text, _utf16_prefix_index(text, target_units, start=position))
            if next_end <= position or next_end >= end:
                break
            end = next_end
            body, unclosed = balance_html(prefix + text[position:end])
            closers = "".join(f"</{tag}>" for tag in reversed(unclosed))
            piece = body + closers
            piece_u16 = tg_utf16_len(piece)

        if piece_u16 > limit:
            plain_piece = html_to_plain(piece)
            p_idx = 0
            while p_idx < len(plain_piece):
                p_end = _utf16_prefix_index(plain_piece, max(1, limit), start=p_idx)
                if p_end <= p_idx:
                    p_end = p_idx + 1
                sub = plain_piece[p_idx:p_end].strip()
                if sub:
                    chunks.append(sub)
                p_idx = p_end
            carry_tags = []
            position = end
            continue

        stripped_piece = piece.strip()
        if stripped_piece and (html_to_plain(stripped_piece) or "<img" in stripped_piece.lower()):
            chunks.append(stripped_piece)
        carry_tags = _open_tag_stack_with_raw(body)
        position = end

    return [chunk for chunk in chunks if chunk]


def split_html_for_telegraph(html_str, max_len=11000):
    """
    Разделяет лонгрид на части для Telegraph, чтобы избежать ошибки CONTENT_TOO_BIG (64 KB)
    и не обрезать контент. Каждая часть валидна, со сбалансированными тегами.
    """
    html_str = (html_str or "").strip()
    if not html_str:
        return []
    if len(html_str) <= max_len:
        body, unclosed = balance_html(html_str)
        return [body + "".join(f"</{tag}>" for tag in reversed(unclosed))]
    return split_html(html_str, limit=max_len)


def parse_markdown_tables(text: str) -> str:
    """
    Находит все GFM Markdown таблицы в тексте и преобразует их в валидный HTML:
    <div class="table-container"><table class="clinical-table">...</table></div>.
    Поддерживает выравнивание (:---, :---:, ---:), стилизацию шапки и ячеек.
    """
    if not text or "|" not in text:
        return text

    lines = text.split("\n")
    out_lines = []
    i = 0
    sep_pattern = re.compile(r"^[ \t]*\|?(?:\s*:?-+:?\s*\|)+\s*:?-+:?\s*\|?[ \t]*$")

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if "|" in stripped and (i + 1 < len(lines)) and sep_pattern.match(lines[i + 1]):
            raw_headers = [c.strip() for c in stripped.split("|")]
            if stripped.startswith("|"):
                raw_headers = raw_headers[1:]
            if stripped.endswith("|") and len(raw_headers) > 0:
                raw_headers = raw_headers[:-1]
            headers = raw_headers
            if not any(h != "" for h in headers):
                out_lines.append(line)
                i += 1
                continue

            # Определяем выравнивание колонок из строки разделителя
            sep_line = lines[i + 1].strip()
            raw_sep_cols = [c.strip() for c in sep_line.split("|")]
            if sep_line.startswith("|"):
                raw_sep_cols = raw_sep_cols[1:]
            if sep_line.endswith("|") and len(raw_sep_cols) > 0:
                raw_sep_cols = raw_sep_cols[:-1]
            aligns = []
            for sc in raw_sep_cols[:len(headers)]:
                if sc.startswith(":") and sc.endswith(":"):
                    aligns.append("center")
                elif sc.endswith(":"):
                    aligns.append("right")
                else:
                    aligns.append("left")
            while len(aligns) < len(headers):
                aligns.append("left")

            i += 2  # Пропускаем header и separator
            table_rows = []
            while i < len(lines):
                row_raw = lines[i].strip()
                if not row_raw or "|" not in row_raw:
                    break
                raw_cols = [c.strip() for c in row_raw.split("|")]
                if row_raw.startswith("|"):
                    raw_cols = raw_cols[1:]
                if row_raw.endswith("|") and len(raw_cols) > 0:
                    raw_cols = raw_cols[:-1]
                cols = [c.strip() for c in raw_cols]
                while len(cols) < len(headers):
                    cols.append("")
                table_rows.append(cols[:len(headers)])
                i += 1

            th_cells = []
            for h, al in zip(headers, aligns):
                h_esc = html.escape(h)
                h_fmt = re.sub(r'\*\*(.*?)\*\*', r'<b>\1</b>', h_esc)
                al_style = f' style="text-align: {al};"' if al != "left" else ""
                th_cells.append(f"<th{al_style}>{h_fmt}</th>")
            th_html = "".join(th_cells)

            tr_html = []
            for r in table_rows:
                tds = []
                for col_idx, (c, al) in enumerate(zip(r, aligns)):
                    c_esc = html.escape(c)
                    c_fmt = re.sub(r'\*\*(.*?)\*\*', r'<b>\1</b>', c_esc)
                    if col_idx == 0 and not (c_fmt.startswith("<b>") and c_fmt.endswith("</b>")):
                        c_fmt = f"<b>{c_fmt}</b>"
                    al_style = f' style="text-align: {al};"' if al != "left" else ""
                    tds.append(f"<td{al_style}>{c_fmt}</td>")
                tr_html.append(f"<tr>{''.join(tds)}</tr>")
            tbody_html = "".join(tr_html)

            table_html = (
                f'<div class="table-container">\n'
                f'<table class="clinical-table">\n'
                f'  <thead><tr>{th_html}</tr></thead>\n'
                f'  <tbody>{tbody_html}</tbody>\n'
                f'</table>\n'
                f'</div>'
            )
            out_lines.append(table_html)
            continue

        out_lines.append(line)
        i += 1

    return "\n".join(out_lines)


def convert_all_tables_in_html_to_telegraph(html_str: str) -> str:
    """
    Преобразует все HTML-таблицы (тег <table>) в Telegram / Telegraph-совместимый
    структурированный формат на базе <blockquote> и списков параметров.
    В Telegraph тег <table> запрещен официальным API (CONTENT_FORMAT_INVALID).
    """
    if not html_str or "<table" not in html_str.lower():
        return html_str

    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html_str, 'html.parser')
        tables = soup.find_all('table')
        if not tables:
            return html_str

        for tbl in tables:
            headers = []
            thead = tbl.find('thead')
            if thead:
                for th in thead.find_all(['th', 'td']):
                    headers.append(th.get_text(strip=True))
            else:
                first_tr = tbl.find('tr')
                if first_tr:
                    for cell in first_tr.find_all(['th', 'td']):
                        headers.append(cell.get_text(strip=True))

            rows = []
            tbody = tbl.find('tbody')
            tr_list = tbody.find_all('tr') if tbody else tbl.find_all('tr')
            if not thead and tr_list:
                tr_list = tr_list[1:]

            for tr in tr_list:
                row_cells = []
                for td in tr.find_all(['td', 'th']):
                    inner = ''.join(str(c) for c in td.contents).strip()
                    row_cells.append(inner)
                if any(row_cells):
                    rows.append(row_cells)

            if not headers and not rows:
                continue

            num_cols = len(headers)
            output_parts = []

            if num_cols <= 2:
                output_parts.append("<blockquote>")
                lines = []
                for r in rows:
                    k = r[0] if len(r) > 0 else ""
                    v = r[1] if len(r) > 1 else ""
                    k_clean = re.sub(r'</?[a-z0-9]+[^>]*>', '', k).strip()
                    lines.append(f"• <b>{k_clean}:</b> {v}")
                output_parts.append("<p>" + "<br>\n".join(lines) + "</p>")
                output_parts.append("</blockquote>")
            else:
                for r in rows:
                    if not r:
                        continue
                    param_name = r[0] if len(r) > 0 else ""
                    param_clean = re.sub(r'</?[a-z0-9]+[^>]*>', '', param_name).strip()
                    output_parts.append("<blockquote>")
                    row_lines = [f"▫️ <b>{param_clean}</b>"]
                    for col_idx in range(1, num_cols):
                        col_name = headers[col_idx] if col_idx < len(headers) else f"Колонка {col_idx+1}"
                        val = r[col_idx] if col_idx < len(r) else "—"
                        row_lines.append(f"• <b>{col_name}:</b> {val}")
                    output_parts.append("<p>" + "<br>\n".join(row_lines) + "</p>")
                    output_parts.append("</blockquote>")

            replacement_html = "\n".join(output_parts)
            parent = tbl.parent
            classes = parent.get('class', []) if parent else []
            if isinstance(classes, str):
                classes = [classes]
            target = parent if parent and parent.name == 'div' and any('table' in c for c in classes) else tbl
            frag = BeautifulSoup(replacement_html, 'html.parser')
            target.replace_with(frag)

        return str(soup)
    except Exception as e:
        logger.warning("Failed to convert tables for Telegraph: %s", e)
        return html_str


def clean_markdown_to_html(text):
    """Преобразует Markdown разметку в безопасный валидный HTML с семантической склейкой строк."""
    if not text:
        return ""

    # 0. Сначала прячем блоки кода (fenced ``` / <pre> / inline `...`), чтобы таблицы внутри кода не парсились
    code_blocks = {}

    def _store_fenced_code(m):
        c_id = len(code_blocks)
        c_tok = f"[CLINICAL_CODE_{c_id}]"
        inner = html.escape((m.group(1) or "").strip("\r\n"))
        code_blocks[c_tok] = f"<pre><code>{inner}</code></pre>"
        return f"\n\n{c_tok}\n\n"

    text = re.sub(r'```(?:[a-zA-Z0-9_+-]+)?\s*\n([\s\S]*?)```', _store_fenced_code, text)

    def _store_pre_html(m):
        c_id = len(code_blocks)
        c_tok = f"[CLINICAL_CODE_{c_id}]"
        code_blocks[c_tok] = m.group(0)
        return f"\n\n{c_tok}\n\n"

    text = re.sub(r'(?is)<pre\b[^>]*>[\s\S]*?</pre>', _store_pre_html, text)

    inline_codes = {}

    def _store_inline_code(m):
        ic_id = len(inline_codes)
        ic_tok = f"__CLINICAL_ICODE_{ic_id}__"
        inline_codes[ic_tok] = f"<code>{html.escape(m.group(1))}</code>"
        return ic_tok

    text = re.sub(r'`([^`\n]+)`', _store_inline_code, text)

    # Затем извлекаем и парсим Markdown таблицы в атомарные токены
    tables = {}
    if "|" in text:
        text_with_tables = parse_markdown_tables(text)
        def _store_table(m):
            t_id = len(tables)
            t_tok = f"[CLINICAL_TABLE_{t_id}]"
            tables[t_tok] = m.group(0)
            return f"\n\n{t_tok}\n\n"
        text = re.sub(r'(?:<div class="table-container">\s*)?<table[\s\S]*?</table>(?:\s*</div>)?', _store_table, text_with_tables, flags=re.IGNORECASE)

    # Markdown ссылки [текст](https://...) -> <a href="...">текст</a>
    def _convert_md_link(m):
        label = html.escape(m.group(1).strip())
        url = html.escape(m.group(2).strip(), quote=True)
        return f'<a href="{url}">{label}</a>'

    text = re.sub(r'\[([^\]\n]+)\]\((https?://(?:[^\s()]|\([^\s()]*\))+)\)', _convert_md_link, text)

    # Экранируем голые '&' и угловые скобки вне HTML-тегов (например, pH < 5.5, A & B)
    def _escape_non_tag_chars(fragment: str) -> str:
        parts = []
        pos = 0
        for m in _FULL_TAG_RE.finditer(fragment):
            seg = fragment[pos:m.start()]
            if seg:
                seg = _VALID_ENTITY_RE.sub("&amp;", seg)
                seg = seg.replace("<", "&lt;").replace(">", "&gt;")
                parts.append(seg)
            parts.append(m.group(0))
            pos = m.end()
        tail = fragment[pos:]
        if tail:
            tail = _VALID_ENTITY_RE.sub("&amp;", tail)
            tail = tail.replace("<", "&lt;").replace(">", "&gt;")
            parts.append(tail)
        return "".join(parts)

    text = _escape_non_tag_chars(text)

    # 1. Сначала превращаем Markdown-жирный в HTML-жирный и зачищаем маркеры списков
    text = re.sub(r'(?m)^\s*\*\s+', '• ', text)
    text = re.sub(r'\*\*\*([^\n*]+?)\*\*\*', r'<b><i>\1</i></b>', text)
    text = re.sub(r'\*\*(.*?)\*\*', r'<b>\1</b>', text)
    text = re.sub(r'\*\*', '', text)

    # 2. Обработка заголовков ###, списков и маркеров изображений / таблиц
    marker_re = re.compile(r'^[ \t]*(?:[-*+—][ \t]+|[•▶️🛑✅🌟]+\s*)')
    heading_re = re.compile(r'^[ \t]*#{1,6}\s+(.*)')
    image_re = re.compile(r'^[ \t]*\[(?:IMG|CLINICAL_TABLE|CLINICAL_CODE)_\d+\][ \t]*$')

    lines = []
    list_flags = []
    heading_flags = []
    image_flags = []

    for raw_line in text.split('\n'):
        line_clean = raw_line.strip()
        is_img = bool(image_re.match(line_clean))

        m_head = heading_re.match(raw_line)
        if m_head:
            content = m_head.group(1).strip()
            if "<b>" in content or "</b>" in content:
                content = re.sub(r'</?b>', '', content).strip()
            content = f"<b>{content}</b>"
            lines.append(content)
            list_flags.append(False)
            heading_flags.append(True)
            image_flags.append(False)
            continue

        without_marker = marker_re.sub('', raw_line)
        list_flags.append(without_marker != raw_line)
        lines.append(without_marker)
        heading_flags.append(False)
        image_flags.append(is_img)

    # 3. АЛГОРИТМ СЕМАНТИЧЕСКОЙ СКЛЕЙКИ
    final_lines = []
    final_is_list = []
    final_is_heading = []
    final_is_image = []

    # Жесткие терминаторы (конец мысли)
    hard_stops = ".!?:;"
    # Союзы и знаки продолжения
    conjunctions = r'\b(и|а|но|или|к|в|с|от|до|за|для|на|по)\s*$'

    def looks_like_heading(rendered, plain):
        stripped = rendered.strip()
        is_emoji_case_or_num = bool(re.match(r'^(?:[📚🔥🦷💰🎓📝⚔️🔍🛠😂🌟⚡🔬☕💎🚀🛡🧱⚖️#\d]|Кейс\s*№?|Случай\s*№?|Клинический)', plain, re.IGNORECASE))
        max_len = 140 if is_emoji_case_or_num else 60
        return (
            stripped.startswith("<b>")
            and stripped.endswith("</b>")
            and "</b>" not in stripped[:-4]
            and len(plain) < max_len
            and plain[-1:] not in (",", ":", ";")
        )

    def append(rendered, is_list_item, is_heading_item, is_img_item):
        final_lines.append(rendered)
        final_is_list.append(is_list_item)
        final_is_heading.append(is_heading_item)
        final_is_image.append(is_img_item)

    for line, is_list_item, is_orig_heading, is_img in zip(lines, list_flags, heading_flags, image_flags):
        clean_line = line.strip()

        if not clean_line:
            if final_lines and final_lines[-1] != "":
                last_txt = re.sub(r'<[^>]+>', '', final_lines[-1]).strip()
                # Разрыв только если точка/двоеточие в конце
                if last_txt and last_txt[-1] in hard_stops:
                    append("", False, False, False)
            continue

        stripped_curr = re.sub(r'<[^>]+>', '', clean_line).strip()
        current_is_heading = is_orig_heading or looks_like_heading(clean_line, stripped_curr)

        # Перед заголовком или картинкой — всегда пустая строка
        if (current_is_heading or is_img) and final_lines and final_lines[-1] != "":
            append("", False, False, False)

        if not final_lines or final_lines[-1] == "":
            append(clean_line, is_list_item, current_is_heading, is_img)
            continue

        prev_line = final_lines[-1]
        prev_is_heading = final_is_heading[-1]
        prev_is_img = final_is_image[-1]
        stripped_prev = re.sub(r'<[^>]+>', '', prev_line).strip()

        # Картинки и заголовки НИКОГДА не склеиваются с соседними строками
        if is_img or prev_is_img or current_is_heading or prev_is_heading:
            append("", False, False, False)
            append(clean_line, is_list_item, current_is_heading, is_img)
            continue

        if not stripped_prev or not stripped_curr:
            append(clean_line, is_list_item, current_is_heading, is_img)
            continue

        # ПРОВЕРКА НА СКЛЕЙКУ
        should_join = False

        # Условие 1: Предыдущая строка не закончена жестким знаком
        if stripped_prev[-1] not in hard_stops:
            should_join = True

        # Условие 2: Предыдущая строка заканчивается на запятую или союз
        if stripped_prev[-1] == "," or re.search(conjunctions, stripped_prev, re.I):
            should_join = True

        # Условие 3: Текущая строка начинается с маленькой буквы или союза "и"
        if stripped_curr[0].islower() or stripped_curr.lower().startswith("и "):
            should_join = True

        # КОРРЕКЦИЯ: Защита заголовков не должна срабатывать, если есть запятая или союз
        is_header_like = looks_like_heading(prev_line, stripped_prev)
        if is_header_like:
            if stripped_prev[-1] == "," or re.search(conjunctions, stripped_prev, re.I):
                should_join = True
            else:
                if not stripped_curr[0].islower():
                    should_join = False

        # Заголовок раздела не приклеивается к предыдущему тексту никогда.
        if current_is_heading:
            should_join = False

        # Два пункта списка — две строки; маркер списка не клеится к предыдущему не-точечному тексту.
        if is_list_item:
            should_join = False

        if should_join:
            final_lines[-1] = f"{prev_line} {clean_line}"
            final_is_list[-1] = final_is_list[-1] or is_list_item
        else:
            append(clean_line, is_list_item, current_is_heading, is_img)

    # 4. Финальная чистка и балансировка тегов
    text = "\n".join(final_lines)
    text = re.sub(r'[ \t]{2,}', ' ', text)
    text = re.sub(r'\n{3,}', '\n\n', text)

    body, unclosed = balance_html(text)
    text = body + "".join(f"</{tag}>" for tag in reversed(unclosed))

    # 5. Восстановление сохраненных таблиц, блоков кода и инлайн-кодов
    if tables:
        for t_tok, t_html in tables.items():
            text = text.replace(t_tok, t_html)
    if code_blocks:
        for c_tok, c_html in code_blocks.items():
            text = text.replace(c_tok, c_html)
    if inline_codes:
        for ic_tok, ic_html in inline_codes.items():
            text = text.replace(ic_tok, ic_html)

    return text.strip()




# ---------------------------------------------------------------------------
# Структурная санитария HTML под белый список Telegram (stdlib HTMLParser)
# ---------------------------------------------------------------------------

_DROP_CONTENT_TAGS = frozenset({"script", "style", "noscript", "template", "head"})
_BLOCK_BREAK_TAGS = frozenset({"p", "div", "section", "article", "header", "footer", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "ul", "ol"})
_CELL_SPACE_TAGS = frozenset({"td", "th"})
_VALID_START_TAG_RE = re.compile(
    r"""^<[a-zA-Z][a-zA-Z0-9-]*(?:\s+[a-zA-Z_:][a-zA-Z0-9_.:-]*(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'=<>`]+))?)*\s*/?>$""",
    re.IGNORECASE,
)


def sanitize_telegram_allowlist_html(fragment: str) -> str:
    """
    Парсит произвольный HTML через stdlib HTMLParser и оставляет только теги из
    TELEGRAM_ALLOWED_TAGS (через _sanitized_open_tag). Блочные неподдерживаемые теги
    (div, p, h1-h6, section, tr) превращаются в перенос строки, li — в маркер '• ',
    td/th — в пробел, script/style вырезаются вместе с содержимым. Текст экранируется.
    """
    from html.parser import HTMLParser

    if not fragment:
        return ""

    # Экранируем любые '<', которые НЕ открывают валидный HTML-тег или закрывающий тег
    # (например, "1<x<3 мм" или "<x мм, 500 мг!"), иначе stdlib HTMLParser обрывает текст.
    fragment = re.sub(
        r"<(?!(?:/?[a-zA-Z][a-zA-Z0-9-]*(?:\s[^<>]*)?/?>))",
        "&lt;",
        fragment,
    )

    _src_lines = fragment.split("\n")

    class _Allowlist(HTMLParser):
        def __init__(self):
            # convert_charrefs=False: иначе HTMLParser декодирует legacy-сущности без ';' внутри URL (&region= -> ®ion=)
            super().__init__(convert_charrefs=False)
            self.out: list[str] = []
            self.drop_depth: int = 0
            self.code_depth: int = 0
            self.kept_stack: list[tuple[str, str]] = []  # (orig_tag, emit_tag)

        def _sync_code_depth(self):
            self.code_depth = sum(1 for _, en in self.kept_stack if en in ("pre", "code"))

        def handle_starttag(self, tag: str, attrs):
            raw_tag = self.get_starttag_text() or ""
            name = (tag or "").lower()
            if self.drop_depth == 0 and self.code_depth > 0 and name not in ("pre", "code"):
                self.out.append(html.escape(raw_tag or f"<{tag}>", quote=False))
                return
            if name in TELEGRAM_ALLOWED_TAGS:
                if raw_tag and not _VALID_START_TAG_RE.match(raw_tag):
                    if self.drop_depth == 0:
                        self.out.append(html.escape(raw_tag, quote=False))
                    return
                if self.drop_depth == 0:
                    sanitized = _sanitized_open_tag(name, raw_tag or f"<{name}>")
                    if sanitized is not None:
                        emit_name_m = re.match(r"<([a-zA-Z0-9-]+)", sanitized)
                        emit_name = emit_name_m.group(1).lower() if emit_name_m else name
                        self.kept_stack.append((name, emit_name))
                        self._sync_code_depth()
                        self.out.append(sanitized)
                return
            if raw_tag and not _VALID_START_TAG_RE.match(raw_tag):
                if self.drop_depth == 0:
                    self.out.append(html.escape(raw_tag, quote=False))
                return
            if name in _DROP_CONTENT_TAGS:
                self.drop_depth += 1
                return
            if self.drop_depth > 0:
                return
            if name == "br":
                self.out.append("\n")
                return
            if name == "li":
                self.out.append("\n• ")
                return
            if name in _BLOCK_BREAK_TAGS:
                if self.out and not self.out[-1].endswith("\n"):
                    self.out.append("\n")
                return
            if name in _CELL_SPACE_TAGS:
                if self.out and not self.out[-1].endswith((" ", "\n")):
                    self.out.append(" ")
                return

        def handle_startendtag(self, tag: str, attrs):
            name = (tag or "").lower()
            if self.drop_depth > 0:
                return
            if self.code_depth > 0 and name not in ("pre", "code"):
                raw_tag = self.get_starttag_text() or f"<{tag}/>"
                self.out.append(html.escape(raw_tag, quote=False))
                return
            if name == "br":
                self.out.append("\n")
            elif name in _BLOCK_BREAK_TAGS and self.out and not self.out[-1].endswith("\n"):
                self.out.append("\n")

        def handle_endtag(self, tag: str):
            name = (tag or "").lower()
            if self.drop_depth == 0 and self.code_depth > 0 and name not in ("pre", "code"):
                self.out.append(f"&lt;/{tag}&gt;")
                return
            if name in _DROP_CONTENT_TAGS:
                if self.drop_depth > 0:
                    self.drop_depth -= 1
                return
            if self.drop_depth > 0:
                return
            if name in _BLOCK_BREAK_TAGS:
                if self.out and not self.out[-1].endswith("\n"):
                    self.out.append("\n")
                return
            if name == "li":
                return
            if name in _CELL_SPACE_TAGS:
                if self.out and not self.out[-1].endswith((" ", "\n")):
                    self.out.append(" ")
                return
            if name in TELEGRAM_ALLOWED_TAGS:
                for idx in range(len(self.kept_stack) - 1, -1, -1):
                    if self.kept_stack[idx][0] == name:
                        while len(self.kept_stack) > idx:
                            _, emit_name = self.kept_stack.pop()
                            self.out.append(f"</{emit_name}>")
                        self._sync_code_depth()
                        break

        def handle_data(self, data: str):
            if self.drop_depth > 0 or not data:
                return
            self.out.append(html.escape(data, quote=False))

        def handle_entityref(self, name: str):
            if self.drop_depth > 0 or not name:
                return
            lineno, col = self.getpos()
            src_line = _src_lines[lineno - 1] if 0 < lineno <= len(_src_lines) else ""
            raw_ent = f"&{name};"
            if src_line.startswith(raw_ent, col):
                self.out.append(html.escape(html.unescape(raw_ent), quote=False))
            else:
                self.out.append(f"&amp;{name}")

        def handle_charref(self, name: str):
            if self.drop_depth > 0 or not name:
                return
            lineno, col = self.getpos()
            src_line = _src_lines[lineno - 1] if 0 < lineno <= len(_src_lines) else ""
            raw_ent = f"&#{name};"
            if src_line.startswith(raw_ent, col):
                self.out.append(html.escape(html.unescape(raw_ent), quote=False))
            else:
                self.out.append(f"&amp;#{name}")

    parser = _Allowlist()
    parser.feed(fragment)
    parser.close()
    while parser.kept_stack:
        _, emit_name = parser.kept_stack.pop()
        parser.out.append(f"</{emit_name}>")
    result = "".join(parser.out)
    result = re.sub(r"[ \t]+\n", "\n", result)
    result = re.sub(r"\n{3,}", "\n\n", result)
    return result
