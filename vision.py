import base64
import io
import logging
import random
import re
import asyncio
import time
import os
import json
import hashlib
import ssl
import threading
import httpx
from openai import AsyncOpenAI

import clinical_cognitive_core
import config
import gemini_client
from media_tools import prepare_image_for_analysis

# Подготовка картинки живёт в media_tools и запускается подпроцессом.
#
# Здесь лежала inline-копия с комментарием «media_tools не существует» — модуль
# существует, и его версия всё это время была мёртвым кодом, который никто не
# вызывал. Копия отличалась по существу: 1024px и quality=85 против 1000px,
# quality=70, optimize=True — на реальном снимке это 74 КБ против 45 КБ, а после
# base64 разница ещё вырастает на треть. При альбоме в десяток снимков запрос
# подходил к лимиту провайдера, и обработчик 413 ниже просто отказывался от
# анализа целиком.
#
# Кроме размера, версия в media_tools выставляет Image.MAX_IMAGE_PIXELS (защита
# от decompression bomb) и реально соблюдает timeout: у inline-копии параметр
# timeout принимался и игнорировался, так что распаковка «бомбы» вешала поток
# исполнителя без ограничения по времени. Падение подпроцесса при этом не
# задевает бота.

logger = logging.getLogger(__name__)
_VISION_SEMAPHORE = None


def _env_int(name, default):
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _env_flag(name, default):
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


VISION_CONCURRENCY = max(1, _env_int("STOMCHAT_VISION_CONCURRENCY", 1))
GROQ_HTTP_TIMEOUT_SECONDS = max(5, _env_int("STOMCHAT_GROQ_HTTP_TIMEOUT_SECONDS", 60))
GEMINI_VISION_HTTP_TIMEOUT_SECONDS = max(
    150,
    _env_int("STOMCHAT_GEMINI_VISION_TIMEOUT_SECONDS", 150),
)
AGENTROUTER_VISION_HTTP_TIMEOUT_SECONDS = max(
    GROQ_HTTP_TIMEOUT_SECONDS,
    _env_int("STOMCHAT_AGENTROUTER_VISION_TIMEOUT_SECONDS", 150),
)
VISION_IMAGE_PREP_TIMEOUT_SECONDS = max(5, _env_int("STOMCHAT_VISION_IMAGE_PREP_TIMEOUT_SECONDS", 45))
VISION_MIN_CALL_INTERVAL_SECONDS = 3.0
VISION_MAX_TOTAL_RAW_BYTES = max(40_000, _env_int("STOMCHAT_VISION_MAX_PAYLOAD_BYTES", 900_000))
VISION_PREFLIGHT_TIERS = ((1280, 82), (1024, 76), (850, 68), (640, 56), (480, 46))
GROQ_VISION_MAX_TOTAL_RAW_BYTES = 220_000
GROQ_VISION_PREFLIGHT_TIERS = ((720, 65), (600, 56), (480, 48), (384, 40), (320, 34))
VISION_413_RETRY_TIERS = ((560, 50), (420, 40), (300, 32))

# Размер единого пула моделей каскада зрения (синхронизирован с gemini_client.cascade_for_context).
VISION_MODEL_POOL_SIZE = max(2, len(gemini_client.cascade_for_context({"kind": "vision"})))

# Историческая константа для совместимости расчёта внешнего бюджета; перебор ключей
# внутри _describe_bytes_cascade ограничен дедлайном, а не жёстким срезом [:2].
VISION_KEYS_PER_MODEL = max(1, _env_int("STOMCHAT_VISION_KEYS_PER_MODEL", 2))


def vision_cascade_budget_seconds():
    """
    Худший случай каскада зрения в секундах.

    Нужна вызывающему (main.py), чтобы внешний потолок разбора снимка вмещал
    внутренний бюджет. Раньше это были два независимых числа: потолок 180 с при
    фактическом бюджете до 891 с — резервные модели каскада не пробовались
    никогда, а снимок после внешнего таймаута получал в базе отметку
    «разобрано» и терялся навсегда.

    Попыток = число моделей пула на число ключей, пробуемых на модель. На попытку
    уходит запрос плюс пауза троттлинга. Подготовка снимка (до 45 с) считается
    отдельно вызывающим, потому что делается один раз на файл, а не на попытку.
    """
    per_attempt = GROQ_HTTP_TIMEOUT_SECONDS + VISION_MIN_CALL_INTERVAL_SECONDS
    if VISION_MODEL_POOL_SIZE <= 1:
        return int(AGENTROUTER_VISION_HTTP_TIMEOUT_SECONDS)
    return min(
        600,
        int(
            AGENTROUTER_VISION_HTTP_TIMEOUT_SECONDS
            + (VISION_MODEL_POOL_SIZE - 1) * VISION_KEYS_PER_MODEL * per_attempt
        ),
    )

# Проверка TLS-сертификата. Здесь стояло жёсткое verify=False, то есть API-ключ
# уходил провайдеру по соединению, подлинность которого не проверялась: любой,
# кто способен вклиниться в трафик, получал ключ в заголовке Authorization.
# По умолчанию теперь проверяем. Если в вашей сети стоит перехватывающий прокси
# с собственным корневым сертификатом и зрение начнёт падать с SSL-ошибкой —
# STOMCHAT_VISION_TLS_VERIFY=0 возвращает прежнее поведение осознанно.
VISION_TLS_VERIFY = _env_flag("STOMCHAT_VISION_TLS_VERIFY", True)


# «Снимок больше лимита провайдера» — по границе слова, как _SERVER_ERROR_RE в
# gemini_client. Здесь стоял подстрочный поиск "413", а он находит эти цифры в
# любом посторонним числе: "max_tokens 4130", "413000 tokens", "req_8413ac".
# Цена ошибки тут выше, чем у остальных классификаторов: ветка 413 не переходит
# к следующему ключу и не к следующей модели, а делает return из describe_image
# — то есть один посторонний отказ рвал весь каскад из трёх моделей и выбрасывал
# описание, уже полученное от предыдущей. Текстовая формулировка нужна отдельно:
# Groq и прокси отвечают "Request Entity Too Large" вообще без кода.
_PAYLOAD_TOO_LARGE_RE = re.compile(r"\b413\b|payload too large|request entity too large")


# Какая доля букв должна быть кириллицей, чтобы считать описание русским.
# 0.15 + исключение латинских стоматологических брендов/маркировок: в описаниях
# имплантов и КЛКТ часто встречаются «Straumann BLX», «Ti-Base», «IPS e.max», «MB1/MB2».
VISION_MIN_CYRILLIC_RATIO = 0.15

_DENTAL_LATIN_TOKEN_RE = re.compile(
    r"(?<![A-Za-z])(?:"
    r"straumann|blx|blt|roxolid|slactive|torcfit|crossfit|variobase|nobel(?:biocare|active|replace)?|unigrip|"
    r"osstem|tsiii|dentium|superline|neodent|grand|morse|megagen|astra|ev|mis|bicon|camlog|ankylos|xive|"
    r"ti-?base|multi-?unit|scan\s*body|ips|e\.?max|zircad|cad/cam|cad|cam|pmma|peek|ptfe|mta|bopt|vrf|cej|pdl|"
    r"cbct|opg|fdi|ref|scs|ncm|iso|dicom|stl|obj|ply|fov|kv|ma|dpi|clahe|hud|"
    r"mb[123]?|db[12]?|ml|dl|mm|dd|nc|rc|wn|rn|nn|mod|do|mo|od|bl|ht|lt|mt|ho|bl[1-4]|"
    r"ivoclar|dentsply|sirona|kerr|voco|coltene|kuraray|noritake|ultradent|bisco|tokuyama|shofu|kulzer|septodont|"
    r"protaper|reciproc|waveone|biotrace|biodentine|bioroot|bio-?c|optibond|panavia|variolink|estecem|paracore|"
    r"endo-?ice|irrisafe|cavitron|occlubrush|soco|sani|relyx|z-?prime|ivoclean|zirclean|monobond|heliobond|"
    r"naocl|edta|chx|zro2|al2o3|h3po4|hf|nhap|hema|tegdma|bis-?gma|udma|mdp|tads?|prf|prp|gbr|arp|oac|vdo|vdr|tmj|"
    r"ppm|mpa|gpa|bar|rpm|mw|cm|um|nm|mg|mcg|kg|ml|hz|3d|2d"
    r")(?![A-Za-z])",
    re.IGNORECASE,
)


# Доля букв вне кириллицы и латиницы, после которой текст считается мусором.
# Модель зрения изредка выдаёт кашу из случайных токенов на разных письменностях
# — в базе есть «=`ື່ອ picojax expandingື່ອ associative romatРанее MAL». Такая
# строка проходила порог по кириллице за счёт нескольких русских слов внутри.
VISION_MAX_FOREIGN_SCRIPT_RATIO = 0.1


_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff]")


def _has_cjk(text: str) -> bool:
    return bool(text and _CJK_RE.search(text))


_UKRAINIAN_LETTERS_RE = re.compile(r"[іїєґІЇЄҐ]")


def _is_ukrainian_text(text: str) -> bool:
    return bool(text and _UKRAINIAN_LETTERS_RE.search(text))


def _is_mostly_cyrillic(text):
    if not text or _has_cjk(text):
        return False
    import unicodedata
    # Нелатинские/некириллические символы (в т.ч. диакритические знаки Lao/Thai/Arabic и пр.)
    non_eu_script = sum(
        1 for ch in text
        if (unicodedata.category(ch).startswith("M") or ch.isalpha())
        and not ("а" <= ch.lower() <= "я" or ch.lower() in ("ё", "і", "ї", "є", "ґ"))
        and not ("a" <= ch.lower() <= "z")
        and not ("\u0300" <= ch <= "\u036f")
    )
    letters = [ch for ch in text if ch.isalpha()]
    if not letters:
        return False

    cyrillic = sum(
        1 for ch in letters
        if "а" <= ch.lower() <= "я" or ch.lower() in ("ё", "і", "ї", "є", "ґ")
    )
    denom = max(len(letters), len(letters) + non_eu_script)
    if non_eu_script / denom > VISION_MAX_FOREIGN_SCRIPT_RATIO:
        return False
    if cyrillic == 0:
        return False
    if cyrillic >= 50 and cyrillic / len(letters) >= 0.05:
        return True

    stripped = _DENTAL_LATIN_TOKEN_RE.sub(" ", text)
    eff_letters = [ch for ch in stripped if ch.isalpha()]
    if not eff_letters:
        return cyrillic > 0
    # Короткая смесь с преобладанием не-стоматологической латиницы (>70%) — брак генерации
    if len(eff_letters) >= 12 and cyrillic / len(eff_letters) < 0.30:
        return False
    return cyrillic / len(eff_letters) >= VISION_MIN_CYRILLIC_RATIO


def _get_vision_semaphore():
    global _VISION_SEMAPHORE
    if _VISION_SEMAPHORE is None:
        _VISION_SEMAPHORE = asyncio.Semaphore(VISION_CONCURRENCY)
    return _VISION_SEMAPHORE


_LAST_VISION_CALL_TIME = 0.0
_VISION_PACE_LOCK = None


def _get_pace_lock():
    global _VISION_PACE_LOCK
    if _VISION_PACE_LOCK is None:
        _VISION_PACE_LOCK = asyncio.Lock()
    return _VISION_PACE_LOCK


async def _pace_vision_calls():
    """
    Трёхсекундный интервал между запросами.

    Раньше это был голый глобал: при STOMCHAT_VISION_CONCURRENCY > 1 все
    сопрограммы читали одно и то же устаревшее значение, решали, что ждать не
    нужно, и уходили в провайдера одновременно — ровно то, против чего интервал
    и ставили. Метку времени ставим на входе, под замком.
    """
    global _LAST_VISION_CALL_TIME
    async with _get_pace_lock():
        wait = VISION_MIN_CALL_INTERVAL_SECONDS - (time.time() - _LAST_VISION_CALL_TIME)
        if wait > 0:
            await asyncio.sleep(wait)
        _LAST_VISION_CALL_TIME = time.time()


class VisionDescription(str):
    """
    Строковое описание снимка с сохранением подготовленных image_urls (data:image/jpeg;base64,...).
    Полностью совместимо с обычным str для базы данных, логирования и строковых операций,
    но позволяет вызывающему коду извлечь оригинальные изображения для мультимодального вызова Gemini,
    а также краткую chairside подпись к иллюстрации (short_caption) и структурированные метаданные (metadata).
    """
    image_urls: list[str]
    short_caption: str | None
    metadata: dict
    modality: str

    def __new__(cls, content, image_urls=None, short_caption=None, metadata=None):
        instance = super().__new__(cls, content)
        instance.image_urls = list(image_urls) if image_urls else []
        instance.short_caption = short_caption
        instance.metadata = dict(metadata) if metadata else {}
        instance.modality = str(instance.metadata.get("modality") or "UNKNOWN")
        return instance

    @property
    def is_periapical_xray(self) -> bool:
        return self.modality == "PERIAPICAL_XRAY"


def _enrich_vision_metadata(parsed: dict, raw_text: str) -> dict:
    """Обогащает метаданные снимка и гарантирует корректную клиническую автомаршрутизацию."""
    if not isinstance(parsed, dict):
        parsed = {}
    raw_quality = parsed.get("quality")
    if isinstance(raw_quality, str):
        q_norm = raw_quality.strip().lower()
        if q_norm in {"good", "degraded", "screen_capture", "unreadable"}:
            parsed["quality"] = q_norm
        else:
            parsed.pop("quality", None)
    elif "quality" in parsed:
        parsed.pop("quality", None)
    if "pii_present" in parsed and not isinstance(parsed["pii_present"], bool):
        parsed["pii_present"] = str(parsed["pii_present"]).strip().lower() in ("true", "1", "yes")
    if str(parsed.get("modality") or "").upper() == "NON_DENTAL":
        parsed["has_clinical_doubt"] = False
        parsed["target_tooth"] = None
        parsed["doubt_subject"] = None
        parsed["recommended_quadrant"] = None
        return parsed
    if "has_clinical_doubt" in parsed and isinstance(parsed["has_clinical_doubt"], str):
        _d_low = parsed["has_clinical_doubt"].strip().lower()
        if _d_low in ("true", "1", "yes"):
            parsed["has_clinical_doubt"] = True
        elif _d_low in ("false", "0", "no"):
            parsed["has_clinical_doubt"] = False
    explicit_doubt = parsed.get("has_clinical_doubt")
    if explicit_doubt is None:
        # Не сканируем сырую прозу на отрицаемые слова («Признаков кисты, трещины и отломка нет.»):
        # при отсутствии явного JSON has_clinical_doubt оставляем False (требуется явный JSON или Decisions API).
        parsed["has_clinical_doubt"] = False
        return parsed
    if explicit_doubt is False:
        return parsed
    if explicit_doubt is True and parsed.get("doubt_subject") and parsed.get("recommended_quadrant") is not None:
        return parsed
    if explicit_doubt is True and not parsed.get("doubt_subject"):
        return parsed
    # explicit_doubt is True и doubt_subject задан: определяем recommended_quadrant строго по структурированному doubt_subject.
    combined_lower = str(parsed.get("doubt_subject") or "").lower()

    denticle_kws = [
        "дентикл", "петрификат", "пульполит", "кальцификат", "кальцинат",
        "шарик в центре коронки", "шарик в коронке", "шарик", "шаровидн",
        "камень в пульп", "интрапульпарн", "облитераци", "минерализаци"
    ]
    if any(w in combined_lower for w in denticle_kws):
        parsed["has_clinical_doubt"] = True
        if not parsed.get("doubt_subject"):
            parsed["doubt_subject"] = "Дентикль / петрификат пульпарной камеры"
        if parsed.get("recommended_quadrant") is None:
            parsed["recommended_quadrant"] = 2
    elif any(w in combined_lower for w in ["отломок", "обломок", "сепарац", "ступен", "нависающ"]):
        parsed["has_clinical_doubt"] = True
        if not parsed.get("doubt_subject"):
            parsed["doubt_subject"] = "Инородное тело / дефект канала"
        if parsed.get("recommended_quadrant") is None:
            parsed["recommended_quadrant"] = 4
    elif any(w in combined_lower for w in ["очаг", "периодонтит", "кист", "деструкци", "разрежени", "трещин", "перелом", "резорбци", "радикулярн"]):
        parsed["has_clinical_doubt"] = True
        if not parsed.get("doubt_subject"):
            parsed["doubt_subject"] = "Периапикальный очаг деструкции"
        if parsed.get("recommended_quadrant") is None:
            parsed["recommended_quadrant"] = 3

    return parsed


def extract_vision_metadata(raw_text: str) -> dict:
    """
    Извлекает структурированные метаданные о модальности и фокусе снимка из ответа модели зрения.
    Секция [МЕТАДАННЫЕ] содержит JSON:
    {
      "modality": "PERIAPICAL_XRAY|CBCT|PANORAMIC_OPG|CLINICAL_PHOTO|NON_DENTAL",
      "has_clinical_doubt": bool,
      "target_tooth": int|null,
      "doubt_subject": str|null,
      "recommended_quadrant": 2|3|4
    }
    """
    if not raw_text:
        return {}

    # 1. Секция [МЕТАДАННЫЕ] (balanced-brace, устойчиво к вложенным {} внутри строк)
    meta_m = re.search(r"\[(?:МЕТАДАННЫЕ|METADATA)\]\s*\{", raw_text, re.IGNORECASE)
    if meta_m:
        brace_start = meta_m.end() - 1
        brace_end = _find_json_object_end(raw_text, brace_start)
        if brace_end != -1:
            try:
                parsed = json.loads(raw_text[brace_start:brace_end].strip())
                if isinstance(parsed, dict):
                    return _enrich_vision_metadata(parsed, raw_text)
            except Exception as exc:
                logger.debug("Vision metadata JSON block parse failed: %s", exc)

    # 2. Поиск любого top-level JSON блока с modality (balanced-brace, без O(N^2) и без захода во вложенные {})
    _scan_pos = 0
    _brace_attempts = 0
    _text_len = len(raw_text)
    while _scan_pos < _text_len and _brace_attempts < 20:
        _b_start = raw_text.find("{", _scan_pos)
        if _b_start == -1:
            break
        _brace_attempts += 1
        brace_end = _find_json_object_end(raw_text, _b_start)
        if brace_end == -1:
            break
        snippet = raw_text[_b_start:brace_end].strip()
        _scan_pos = brace_end
        if "modality" not in snippet.lower():
            continue
        try:
            parsed = json.loads(snippet)
            if isinstance(parsed, dict) and parsed.get("modality"):
                return _enrich_vision_metadata(parsed, raw_text)
        except Exception as exc:
            logger.debug("Vision inline modality JSON parse failed: %s", exc)

    # 3. Разбор не-JSON формата [МЕТАДАННЫЕ] (списки, ключ-значение)
    meta_section_m = re.search(r"\[(?:МЕТАДАННЫЕ|METADATA)\][\s:\-]*([\s\S]*?)(?=\n\s*\[|\Z)", raw_text, re.IGNORECASE)
    if meta_section_m:
        sec_text = meta_section_m.group(1).strip()
        parsed = {}
        sec_lower = sec_text.lower()
        if any(w in sec_lower for w in ["прицельн", "визиограф", "periapical"]):
            parsed["modality"] = "PERIAPICAL_XRAY"
        elif any(w in sec_lower for w in ["cbct", "клкт", "компьютерная томография", "томограмм"]):
            parsed["modality"] = "CBCT"
        elif any(w in sec_lower for w in ["панорамн", "оптг", "panoramic"]):
            parsed["modality"] = "PANORAMIC_OPG"
        elif any(w in sec_lower for w in _NON_DENTAL_EXPLICIT_MARKERS) or _MEME_WORD_RE.search(sec_lower):
            parsed["modality"] = "NON_DENTAL"
        elif any(w in sec_lower for w in _CAD_VIEWER_MARKERS):
            parsed["modality"] = "CLINICAL_PHOTO"
        elif any(w in sec_lower for w in ["клиническ", "фото", "внутриротов", "clinical"]):
            parsed["modality"] = "CLINICAL_PHOTO"
        elif any(w in sec_lower for w in ["скриншот", "non_dental"]):
            parsed["modality"] = "NON_DENTAL"
        else:
            parsed["modality"] = classify_modality_fallback(sec_text)

        tooth_m = re.search(r"(?:зуб[а-яіїєґ]*|tooth|target_tooth)[\s:#*-]*([1-4]\.?[1-8]|[5-8]\.?[1-5])\b", sec_text, re.IGNORECASE)
        if not tooth_m:
            tooth_m = re.search(
                r"(?<![\d.,])([1-4]\.?[1-8]|[5-8]\.?[1-5])(?![\d.,])(?!\s*(?:мм|mm|см|cm|мл|ml|мг|mg|кг|kg|%|°|н[·\s]*см|ncm|лет|год|рок|міс|мес|дн|хв|мин|сек|ч\b))",
                sec_text,
                re.IGNORECASE,
            )
        if tooth_m:
            try:
                parsed["target_tooth"] = int(tooth_m.group(1).replace(".", ""))
            except Exception as exc:
                logger.debug("Vision target_tooth parse failed for %r: %s", tooth_m.group(1), exc)
                parsed["target_tooth"] = None

        doubt_m = re.search(r'(?i)"?has_clinical_doubt"?\s*[:=]\s*"?(true|false)\b', sec_text)
        if doubt_m:
            parsed["has_clinical_doubt"] = doubt_m.group(1).lower() == "true"
        else:
            parsed["has_clinical_doubt"] = False
        qual_m = re.search(r'(?i)"?quality"?\s*[:=]\s*"?(good|degraded|screen_capture|unreadable)\b', sec_text)
        if qual_m:
            parsed["quality"] = qual_m.group(1).lower()
        pii_m = re.search(r'(?i)"?pii_present"?\s*[:=]\s*"?(true|false)\b', sec_text)
        if pii_m:
            parsed["pii_present"] = pii_m.group(1).lower() == "true"
        return _enrich_vision_metadata(parsed, raw_text)

    return {}


_MEME_WORD_RE = re.compile(r'(?i)\bмем(?:а|ы|ов|у|ом|е|ами|ах)?\b')

_NON_DENTAL_EXPLICIT_MARKERS = (
    "немедицинск", "реклам", "баннер", "прайс", "мессенджер",
    "telegram", "телеграм", "переписк",
)

_CAD_VIEWER_MARKERS = (
    "exocad", "3shape", "bluecam", "itero", "medit", "hyperdent", "cerec",
    "sidexis", "romexis", "planmeca", "vatech", "ezdent", "ez3d", "carestream",
    "cs 3d", "newtom", "nnt", "galileos", "dentalwings", "blueskyplan",
    "codiagnostix", "realguide",
    "cad/cam", "cement gap", "цементный зазор", "цементного зазора",
    "margin line", "граница препарирования", "3d-модел", "3d модел",
    "интраоральн", "сканбоди", "scanbody", "титанового основани", "титановое основани",
)


def classify_modality_fallback(text: str) -> str:
    """Минимальный фоллбек определения модальности по тексту, если JSON отсутствовал."""
    if not text:
        return "UNKNOWN"
    t = text.lower()
    if any(s in t for s in ["срез кт", "компьютерная томография", "клкт", "томограмм", "cbct", "аксиальн", "корональн", "сагиттальн"]):
        return "CBCT"
    if any(s in t for s in ["оптг", "панорамный снимок", "ортопантомограмм"]):
        return "PANORAMIC_OPG"
    if any(x in t for x in ["прицельн", "визиограф", "радиовизиогр", "периапикальн"]):
        return "PERIAPICAL_XRAY"
    if _MEME_WORD_RE.search(t) or any(s in t for s in _NON_DENTAL_EXPLICIT_MARKERS):
        return "NON_DENTAL"
    if any(s in t for s in _CAD_VIEWER_MARKERS):
        return "CLINICAL_PHOTO"
    if any(s in t for s in ["скриншот", "бутылк"]):
        return "NON_DENTAL"
    if any(s in t for s in [
        "клиническая фотография", "клиническое фото", "фотопротокол", "внутриротовое фото",
        "фотография полости рта", "фото полости рта", "зубной протез", "слепочн", "оттиск", "препарирован"
    ]):
        return "CLINICAL_PHOTO"
    return "UNKNOWN"


def extract_fallback_short_caption(text: str, max_len: int = 160) -> str:
    """Извлекает лаконичную подпись chairside (1-2 предложения) из сплошного текста."""
    if not text:
        return ""
    cleaned = re.sub(
        r"^[\[\]#*\s\d.)-]*(?:ПОДРОБНОЕ\s+ОПИСАНИЕ|КРАТКАЯ\s+ПОДПИСЬ|ОПИСАНИЕ\s+СНИМКА|СНИМОК|НА\s+СНИМКЕ)[\[\]#*\s:\-]*",
        "",
        text,
        flags=re.IGNORECASE
    )
    cleaned = re.sub(r"^#+\s*", "", cleaned)
    cleaned = re.sub(r"[\r\n]+", " ", cleaned).strip()

    sentences = re.split(r"(?<=[.!?])\s+", cleaned)
    candidate = ""
    for s in sentences:
        s = s.strip()
        if not s:
            continue
        if not candidate:
            candidate = s
        elif len(candidate) + len(s) + 1 <= max_len:
            candidate = f"{candidate} {s}"
        else:
            break

    if not candidate:
        candidate = cleaned[:max_len]
    if len(candidate) > max_len:
        truncated = candidate[:max_len - 3]
        last_space = truncated.rfind(" ")
        if last_space > 40:
            candidate = truncated[:last_space] + "..."
        else:
            candidate = truncated + "..."
    return candidate.strip()



_MODALITY_JSON_START_RE = re.compile(r'\{\s*"modality"\s*:\s*["\'][^"\']+["\']', re.IGNORECASE)


def _find_json_object_end(text: str, start: int) -> int:
    """Возвращает индекс сразу после закрывающей '}' JSON-объекта (с учётом строк и экранирования), либо -1."""
    length = len(text)
    if start < 0 or start >= length or text[start] != "{":
        return -1
    depth = 0
    in_str = None
    escape = False
    for i in range(start, length):
        ch = text[i]
        if in_str is not None:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == in_str:
                in_str = None
            continue
        if ch in ('"', "'"):
            in_str = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i + 1
    return -1


def _strip_modality_json_blocks(text: str) -> str:
    """Удаляет JSON-блоки метаданных modality с учётом вложенных фигурных скобок и строк."""
    if not text:
        return text
    out = []
    pos = 0
    length = len(text)
    while pos < length:
        m = _MODALITY_JSON_START_RE.search(text, pos)
        if not m:
            out.append(text[pos:])
            break
        start = m.start()
        end_idx = _find_json_object_end(text, start)
        if end_idx == -1:
            out.append(text[pos:m.end()])
            pos = m.end()
        else:
            out.append(text[pos:start])
            pos = end_idx
    return "".join(out)


_META_HEADER_RE = re.compile(
    r"(?:^|\n)[ \t]*\[(?:МЕТАДАННЫЕ|METADATA)\][ \t]*(?::[ \t]*)?",
    re.IGNORECASE,
)


_META_KV_KEY_RE = re.compile(
    r"^[*_]{0,2}(?:modality|quality|pii_present|has_clinical_doubt|target_tooth|doubt_subject|recommended_quadrant|"
    r"тип(?:\s+изображения)?|модальность|качество|область(?:\s+исследования)?|зуб|клиническ\w*\s+сомнени\w*|"
    r"пдн|персональн\w*\s+данн\w*)[*_]{0,2}\s*:",
    re.IGNORECASE,
)


def _strip_metadata_section(raw_text: str) -> str:
    """Удаляет только реальные секции [МЕТАДАННЫЕ]/[METADATA] (JSON с опциональным ```json или allowlist key:val строки), не трогая основной текст."""
    if not raw_text:
        return ""
    out = []
    pos = 0
    length = len(raw_text)
    while pos < length:
        m = _META_HEADER_RE.search(raw_text, pos)
        if not m:
            out.append(raw_text[pos:])
            break
        out.append(raw_text[pos:m.start()])
        after = m.end()
        ws_end = after
        while ws_end < length and raw_text[ws_end] in " \t\r\n":
            ws_end += 1
        fence_m = re.match(r"```(?:json)?[ \t]*\r?\n?", raw_text[ws_end:], re.IGNORECASE)
        json_start = ws_end + (fence_m.end() if fence_m else 0)
        while json_start < length and raw_text[json_start] in " \t\r\n":
            json_start += 1
        if json_start < length and raw_text[json_start] == "{":
            obj_end = _find_json_object_end(raw_text, json_start)
            if obj_end != -1:
                pos = obj_end
                while pos < length and raw_text[pos] in " \t\r\n":
                    pos += 1
                if fence_m and raw_text[pos:].startswith("```"):
                    pos += 3
                    while pos < length and raw_text[pos] in " \t\r\n":
                        pos += 1
                if out and out[-1] and not out[-1].endswith("\n") and pos < length:
                    out.append("\n")
                continue
            pos = after
            continue
        # Не-JSON секция: удаляем только подряд идущие bullet / allowlist key: value строки до заголовка [...] или обычного абзаца
        cur = after
        if cur < length and raw_text[cur] == "\n":
            cur += 1
        elif cur + 1 < length and raw_text[cur:cur + 2] == "\r\n":
            cur += 2
        while cur < length:
            nl = raw_text.find("\n", cur)
            line_end = nl if nl != -1 else length
            line = raw_text[cur:line_end].rstrip("\r")
            stripped = line.strip()
            if not stripped:
                next_pos = line_end + 1 if nl != -1 else length
                peek_end = raw_text.find("\n", next_pos)
                peek_line = raw_text[next_pos:peek_end if peek_end != -1 else length].strip()
                if peek_line.startswith(("*", "-", "•")) and not peek_line.startswith("["):
                    cur = next_pos
                    continue
                cur = next_pos
                break
            if stripped.startswith("["):
                break
            is_bullet = stripped.startswith(("*", "-", "•"))
            if is_bullet or _META_KV_KEY_RE.match(stripped):
                cur = line_end + 1 if nl != -1 else length
            else:
                break
        pos = cur
        if out and out[-1] and not out[-1].endswith("\n") and pos < length:
            out.append("\n")
    return "".join(out).strip()


def clean_vision_artifacts(text: str) -> str:
    """Очищает текст от служебных меток модели зрения, XML-псевдотегов и сырых JSON-блоков."""
    if not text:
        return ""
    # 1. Удаляем XML-псевдотеги и плейсхолдеры промпта (<разбор>, <до 120 симв>, <108 симв>, <метаданные> и т.д.)
    text = re.sub(r'</?(?:разбор|до\s*\d+\s*симв|\d+\s*симв|мета[лд]анные|metadata|clinical_protocol)[^>]*>', '', text, flags=re.IGNORECASE)
    # 2. Удаляем любые сырые JSON блоки с метаданными modality (balanced-brace, без осиротевших })
    text = _strip_modality_json_blocks(text)
    text = re.sub(r'```(?:json)?\s*```', '', text, flags=re.IGNORECASE)
    # 3. Удаляем служебные заголовки секций и утёкшие плейсхолдеры промпта "(разбор)", "(без кавычек)"
    text = re.sub(r'\[(?:ПОДРОБНОЕ\s+ОПИСАНИЕ|КРАТКАЯ\s+ПОДПИСЬ|МЕТАДАННЫЕ|METADATA)\]', '', text, flags=re.IGNORECASE)
    text = re.sub(r'(?im)^[ \t]*\((?:подробный\s+разбор|клинический\s+разбор|разбор|без\s+кавычек|краткая\s+подпись|подпись)\)[ \t]*$', '', text)
    # 4. Удаляем каркасные рубрикаторы строго с начала строки (### Разбор снимков, ### Структурированный синтез)
    text = re.sub(r'(?m)^[ \t]*#{1,6}[ \t]*(?:Разбор\s+снимков|Структурированный\s+синтез|Клиническое\s+описание)[ \t]*:?', '', text, flags=re.IGNORECASE)
    # 5. Очищаем возможную примесь CJK-иероглифов (например от Qwen/DeepSeek thinking leaks)
    text = re.sub(r'[\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff]+', '', text)
    # 6. Убираем дублирующуюся финальную строку-подпись (когда модель повторяет заголовок до и после "(разбор)")
    lines = text.splitlines()
    non_empty = [i for i, ln in enumerate(lines) if ln.strip()]
    if len(non_empty) >= 2:
        i_last, i_prev = non_empty[-1], non_empty[-2]
        if lines[i_last].strip().lower() == lines[i_prev].strip().lower():
            del lines[i_last]
            text = "\n".join(lines)
    text = re.sub(r'\n{3,}', '\n\n', text)
    text = re.sub(r'[ \t]{2,}', ' ', text)
    return text.strip()

def parse_dual_vision_description(raw_text: str) -> tuple[str, str]:
    """
    Разбирает ответ модели зрения на два компонента:
    1. Подробное клиническое описание (для LLM контекста, логов и промпта)
    2. Краткая chairside подпись (для figcaption в Telegraph и PDF)
    """
    if not raw_text:
        return "", ""

    # Очищаем текст только от реальных секций [МЕТАДАННЫЕ]/[METADATA], не съедая основной текст
    text = _strip_metadata_section(raw_text.strip())

    detailed_re = re.compile(
        r"(?:^|\n)[\[\]#*\s\d.)-]*(?:ПОДРОБНОЕ\s+ОПИСАНИЕ|КЛИНИЧЕСКОЕ\s+ОПИСАНИЕ|ПОДРОБНЫЙ\s+РАЗБОР)[\[\]#*\s:\-]*",
        re.IGNORECASE
    )
    short_re = re.compile(
        r"(?:^|\n)[\[\]#*\s\d.)-]*(?:КРАТКАЯ\s+ПОДПИСЬ|ПОДПИСЬ\s+К\s+ИЛЛЮСТРАЦИИ|CHAIRSIDE\s+ПОДПИСЬ|КРАТКОЕ\s+ОПИСАНИЕ)[\[\]#*\s:\-]*",
        re.IGNORECASE
    )

    d_match = detailed_re.search(text)
    s_match = short_re.search(text)

    if d_match and s_match:
        if d_match.start() < s_match.start():
            detailed_part = text[d_match.end():s_match.start()].strip()
            short_part = text[s_match.end():].strip()
        else:
            short_part = text[s_match.end():d_match.start()].strip()
            detailed_part = text[d_match.end():].strip()

        detailed_part = clean_vision_artifacts(detailed_part)
        short_part = clean_vision_artifacts(short_part)

        short_part = re.sub(r"^[\"«']\s*|\s*[\"»']$", "", short_part).strip()
        if len(short_part) > 180:
            short_part = extract_fallback_short_caption(short_part, max_len=180)
        if not short_part:
            short_part = extract_fallback_short_caption(detailed_part, max_len=180)

        return detailed_part, short_part

    if d_match and not s_match:
        detailed_part = clean_vision_artifacts(text[d_match.end():].strip())
        short_part = extract_fallback_short_caption(detailed_part, max_len=180)
        return detailed_part, short_part

    if s_match and not d_match:
        short_part = clean_vision_artifacts(text[s_match.end():].strip())
        short_part = re.sub(r"^[\"«']\s*|\s*[\"»']$", "", short_part).strip()
        detailed_part = clean_vision_artifacts(text)
        return detailed_part, short_part

    detailed = clean_vision_artifacts(text)
    short = extract_fallback_short_caption(detailed)
    return detailed, short




_RECENT_IMAGE_URLS: dict[str, list[str]] = {}

VISION_CACHE_FILE = os.getenv("STOMCHAT_VISION_CACHE_FILE", "vision_cache.json")
VISION_CACHE_MAX_ENTRIES = 1000
CACHE_SCHEMA_VERSION = 2
VISION_CACHE_TTL_SECONDS = 30 * 86400
VISION_CACHE_MIN_LENGTH = 80
_VISION_CACHE_PLACEHOLDERS = (
    "(клинический разбор)",
    "cached detailed description",
)


def _is_valid_vision_cache_text(text: str, short_caption: str = "") -> bool:
    cleaned = str(text or "").strip()
    if len(cleaned) < VISION_CACHE_MIN_LENGTH:
        return False
    if _has_cjk(cleaned) or _has_cjk(short_caption or ""):
        return False
    low = cleaned.lower()
    if any(ph in low for ph in _VISION_CACHE_PLACEHOLDERS):
        return False
    return True


def _is_valid_vision_cache_entry(entry, now_ts: float = None) -> tuple[bool, str]:
    if not isinstance(entry, dict):
        return False, "legacy_non_dict"
    if entry.get("schema_version") != CACHE_SCHEMA_VERSION:
        return False, "schema_version_mismatch"
    ts = entry.get("ts")
    if not isinstance(ts, (int, float)):
        return False, "missing_timestamp"
    cur_ts = time.time() if now_ts is None else now_ts
    if (cur_ts - float(ts)) > VISION_CACHE_TTL_SECONDS:
        return False, "ttl_expired"
    text = str(entry.get("text") or "").strip()
    short = str(entry.get("short_caption") or "")
    if _has_cjk(text) or _has_cjk(short):
        return False, "cjk_leak"
    if len(text) < VISION_CACHE_MIN_LENGTH:
        return False, "too_short"
    low = text.lower()
    if any(ph in low for ph in _VISION_CACHE_PLACEHOLDERS):
        return False, "placeholder_text"
    return True, "ok"


def _load_vision_cache() -> dict:
    if not os.path.exists(VISION_CACHE_FILE):
        return {}
    try:
        with open(VISION_CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                return data
    except Exception as e:
        logger.warning("Failed to load vision cache from %s: %s", VISION_CACHE_FILE, e)
    return {}


def _trim_vision_cache(cache_data: dict) -> None:
    if len(cache_data) > VISION_CACHE_MAX_ENTRIES:
        sorted_items = sorted(
            cache_data.items(),
            key=lambda item: item[1].get("ts", 0) if isinstance(item[1], dict) else 0,
            reverse=True,
        )
        trimmed = dict(sorted_items[:VISION_CACHE_MAX_ENTRIES])
        cache_data.clear()
        cache_data.update(trimmed)


def _save_vision_cache(cache_data: dict) -> None:
    tmp_path = None
    try:
        snapshot = dict(cache_data)
        if len(snapshot) > VISION_CACHE_MAX_ENTRIES:
            sorted_items = sorted(
                snapshot.items(),
                key=lambda item: item[1].get("ts", 0) if isinstance(item[1], dict) else 0,
                reverse=True,
            )
            snapshot = dict(sorted_items[:VISION_CACHE_MAX_ENTRIES])

        # Unique tmp_path prevents collision between concurrent processes / threads
        tmp_path = f"{VISION_CACHE_FILE}.{os.getpid()}_{time.time_ns()}_{random.randint(1000, 9999)}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(snapshot, f, ensure_ascii=False, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())

        # Atomic replace with retry for Windows filesystem concurrency locks
        for attempt in range(4):
            try:
                os.replace(tmp_path, VISION_CACHE_FILE)
                break
            except (PermissionError, OSError) as os_err:
                if attempt == 3:
                    raise os_err
                time.sleep(0.02 * (attempt + 1))
    except Exception as e:
        logger.warning("Failed to persist vision cache to %s: %s", VISION_CACHE_FILE, e)
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


_VISION_CACHE_LOCK = threading.Lock()
_PIL_MAX_PIXELS_LOCK = threading.Lock()
_SSL_CTX_LOCK = threading.Lock()
_CACHED_SSL_CTX = None


def _get_vision_verify():
    """Кэширует SSLContext при verify=True, чтобы не перечитывать CA-бандл на каждом вызове."""
    global _CACHED_SSL_CTX
    if not VISION_TLS_VERIFY:
        return False
    with _SSL_CTX_LOCK:
        if _CACHED_SSL_CTX is None:
            try:
                import certifi
                _CACHED_SSL_CTX = ssl.create_default_context(
                    cafile=os.getenv("SSL_CERT_FILE") or certifi.where(),
                    capath=os.getenv("SSL_CERT_DIR") or None,
                )
            except Exception as ssl_err:
                logger.debug("Fallback to httpx default TLS verify: %s", ssl_err)
                return True
        return _CACHED_SSL_CTX


def clear_vision_cache():
    """Сбрасывает кэш разбора изображений в памяти и на диске."""
    with _VISION_CACHE_LOCK:
        _VISION_CACHE.clear()
    if os.path.exists(VISION_CACHE_FILE):
        try:
            os.remove(VISION_CACHE_FILE)
        except OSError:
            pass


def get_vision_cache() -> dict:
    """Возвращает текущий словарь кэша разбора изображений."""
    return _VISION_CACHE


_VISION_CACHE: dict = _load_vision_cache()


def _compute_vision_cache_key(image_bytes_list: list[bytes], caption: str = None) -> str:
    hasher = hashlib.sha256()
    hasher.update(len(image_bytes_list).to_bytes(4, "big"))
    for b in image_bytes_list:
        hasher.update(len(b).to_bytes(8, "big"))
        hasher.update(b)
    if caption:
        hasher.update(b"\x00caption:\x00")
        hasher.update(caption.strip().lower().encode("utf-8", errors="ignore"))
    return hasher.hexdigest()


def _remember_recent_image_urls(key_text: str, image_urls: list[str]) -> None:
    if not key_text or not image_urls:
        return
    _RECENT_IMAGE_URLS[key_text[:60]] = list(image_urls)
    if len(_RECENT_IMAGE_URLS) > 50:
        _RECENT_IMAGE_URLS.pop(next(iter(_RECENT_IMAGE_URLS)))


def _build_image_data_urls(image_bytes_list: list[bytes]) -> list[str]:
    return [f"data:image/jpeg;base64,{base64.b64encode(b).decode('utf-8')}" for b in image_bytes_list]


def _recompress_image_bytes_sync(raw_bytes: bytes, max_dim: int, quality: int) -> bytes:
    """Пережимает JPEG/изображение в памяти до max_dim/quality, возвращая меньший буфер или исходный."""
    if not raw_bytes:
        return raw_bytes
    try:
        from PIL import Image
        img = None
        try:
            with _PIL_MAX_PIXELS_LOCK:
                prev_max = Image.MAX_IMAGE_PIXELS
                Image.MAX_IMAGE_PIXELS = 49_000_000
                try:
                    with Image.open(io.BytesIO(raw_bytes)) as src:
                        src.load()
                        if src.mode != "RGB":
                            img = src.convert("RGB")
                        else:
                            img = src.copy()
                finally:
                    Image.MAX_IMAGE_PIXELS = prev_max
            if max(img.size) > max_dim:
                img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
            with io.BytesIO() as buf:
                img.save(buf, format="JPEG", quality=quality, optimize=True)
                out = buf.getvalue()
            return out if (out and len(out) < len(raw_bytes)) else raw_bytes
        finally:
            if img is not None:
                try:
                    img.close()
                except Exception as close_err:
                    logger.debug("Vision PIL image close failed: %s", close_err)
    except Exception as exc:
        logger.debug("Vision image recompress failed (keeping original): %s", exc)
        return raw_bytes


def _fit_images_to_budget_sync(
    image_bytes_list: list[bytes],
    max_total_bytes: int,
    tiers: tuple[tuple[int, int], ...] = VISION_PREFLIGHT_TIERS,
    force_next_tier: bool = False,
) -> tuple[list[bytes], bool]:
    """
    Адаптивно ужимает кадры альбома под суммарный бюджет байт (защита от 413 Payload Too Large).
    Возвращает (новый_список_байт, удалось_ли_уменьшить).
    """
    if not image_bytes_list:
        return [], False
    orig_total = sum(len(b) for b in image_bytes_list)
    if not force_next_tier and orig_total <= max_total_bytes:
        return list(image_bytes_list), False

    cur = list(image_bytes_list)
    n = len(cur)
    per_frame_budget = max(20_000, max_total_bytes // n)

    for max_dim, quality in tiers:
        cur_total = sum(len(b) for b in cur)
        if not force_next_tier and cur_total <= max_total_bytes:
            break
        candidate = []
        for b in cur:
            if force_next_tier or len(b) > per_frame_budget or cur_total > max_total_bytes:
                candidate.append(_recompress_image_bytes_sync(b, max_dim, quality))
            else:
                candidate.append(b)
        cand_total = sum(len(b) for b in candidate)
        if cand_total < cur_total:
            cur = candidate
            if force_next_tier and (cand_total <= int(orig_total * 0.92) or (orig_total - cand_total) >= 1024):
                return cur, True

    final_total = sum(len(b) for b in cur)
    changed = final_total < orig_total and (
        (orig_total - final_total) >= 1024 or final_total <= int(orig_total * 0.92)
    )
    return cur, changed


def _merge_album_descriptions(
    frame_results: list[tuple[int, "VisionDescription"]],
    all_image_urls: list[str],
) -> "VisionDescription":
    """Объединяет покадровые описания альбома в единый VisionDescription."""
    detailed_parts = []
    short_parts = []
    merged_meta: dict = {}
    modality_priority = {
        "PERIAPICAL_XRAY": 5,
        "CBCT": 4,
        "PANORAMIC_OPG": 3,
        "CLINICAL_PHOTO": 2,
        "UNKNOWN": 1,
        "NON_DENTAL": 0,
    }
    quality_severity = {
        "good": 0,
        "screen_capture": 1,
        "degraded": 2,
        "unreadable": 3,
    }
    best_mod_score = -1
    worst_quality_score = -1

    for frame_idx, desc in frame_results:
        d_text = str(desc).strip()
        if d_text:
            if len(frame_results) > 1 and not d_text.lower().startswith(f"снимок {frame_idx}"):
                detailed_parts.append(f"Снимок {frame_idx}:\n{d_text}")
            else:
                detailed_parts.append(d_text)
        sc = getattr(desc, "short_caption", None)
        if sc:
            short_parts.append(sc.strip())
        meta = getattr(desc, "metadata", None) or {}
        mod = str(meta.get("modality") or "UNKNOWN").upper()
        score = modality_priority.get(mod, 1)
        if score > best_mod_score:
            best_mod_score = score
            merged_meta["modality"] = mod
        q_raw = meta.get("quality")
        if isinstance(q_raw, str):
            q_norm = q_raw.strip().lower()
            q_score = quality_severity.get(q_norm)
            if q_score is not None and q_score > worst_quality_score:
                worst_quality_score = q_score
                merged_meta["quality"] = q_norm
        if "pii_present" in meta:
            frame_pii = (
                meta["pii_present"]
                if isinstance(meta["pii_present"], bool)
                else str(meta["pii_present"]).strip().lower() in ("true", "1", "yes")
            )
            if frame_pii:
                merged_meta["pii_present"] = True
            else:
                merged_meta.setdefault("pii_present", False)
        if meta.get("has_clinical_doubt"):
            merged_meta["has_clinical_doubt"] = True
            if not merged_meta.get("doubt_subject") and meta.get("doubt_subject"):
                merged_meta["doubt_subject"] = meta.get("doubt_subject")
            if not merged_meta.get("recommended_quadrant") and meta.get("recommended_quadrant"):
                merged_meta["recommended_quadrant"] = meta.get("recommended_quadrant")
        if not merged_meta.get("target_tooth") and meta.get("target_tooth"):
            merged_meta["target_tooth"] = meta.get("target_tooth")

    detailed_combined = "\n\n".join(detailed_parts).strip()
    short_combined = extract_fallback_short_caption("; ".join(short_parts) or detailed_combined, max_len=180)
    merged_meta = _enrich_vision_metadata(merged_meta, detailed_combined)
    return VisionDescription(
        detailed_combined,
        image_urls=all_image_urls,
        short_caption=short_combined,
        metadata=merged_meta,
    )


def get_recent_image_urls(key=None) -> list[str]:
    """Возвращает последние сохраненные image_urls."""
    if key and key in _RECENT_IMAGE_URLS:
        return _RECENT_IMAGE_URLS[key]
    if _RECENT_IMAGE_URLS:
        return next(reversed(_RECENT_IMAGE_URLS.values()))
    return []


def _provider_keys_and_url(provider: str) -> tuple[list[str], str]:
    if provider == "gemini":
        raw_keys = os.getenv("GOOGLE_API_KEYS", "") or os.getenv("GOOGLE_KEYS", "") or getattr(config, "GOOGLE_KEYS", [])
        base_url = "https://generativelanguage.googleapis.com/v1beta/openai/"
    elif provider == "agentrouter":
        raw_keys = os.getenv("AGENTROUTER_API_KEYS", "") or getattr(config, "AGENTROUTER_KEYS", [])
        base_url = getattr(gemini_client, "PROVIDER_BASE_URLS", {}).get("agentrouter", "https://agentrouter.org/v1")
    else:
        raw_keys = os.getenv("GROQ_API_KEYS", "") or os.getenv("GROQ_KEYS", "") or getattr(config, "GROQ_KEYS", [])
        base_url = "https://api.groq.com/openai/v1"
    if isinstance(raw_keys, list):
        keys = [k for k in raw_keys if k]
    else:
        keys = [k.strip() for k in str(raw_keys).split(",") if k.strip()]
    return keys, base_url


def _insert_scout_after_gemini(cascade: list[tuple[str, str]], cur_idx: int) -> None:
    """Вставляет Llama 4 Scout строго после всех моделей Gemini в каскаде."""
    scout_entry = ("meta-llama/llama-4-scout-17b-16e-instruct", "groq")
    if scout_entry in cascade:
        return
    last_gemini_idx = max(
        (i for i, (_, prov) in enumerate(cascade) if prov == "gemini"),
        default=-1,
    )
    cascade.insert(max(cur_idx, last_gemini_idx + 1), scout_entry)


async def _translate_description_to_russian(
    text: str,
    client: AsyncOpenAI = None,
    provider: str = None,
    model_name: str = None,
    api_key: str = None,
    http_client: httpx.AsyncClient = None,
    target_lang: str = "ru",
    deadline: float = None,
) -> str:
    """
    Переводит англоязычное или CJK-загрязнённое описание на русский или украинский язык.
    При ответе Groq (qwen) НЕ бьёт повторно в тот же rate-limited Groq/qwen клиент:
    переключается на альтернативный пул Gemini Flash-Lite с учётом note_key_failure.
    """
    if not text:
        return ""
    if target_lang == "uk":
        translate_prompt = (
            "Переклади клінічний стоматологічний опис професійною українською мовою, "
            "зберігаючи FDI та терміни. Видали будь-які китайські/азійські ієрогліфи і віднови зміст. "
            "Виведи ТІЛЬКИ український переклад без тегів <think>:\n\n"
            f"{text}"
        )
    else:
        translate_prompt = (
            "Переведи клиническое стоматологическое описание на профессиональный русский язык, "
            "сохраняя FDI и термины. Удали любые китайские/азиатские иероглифы и восстанови смысл. "
            "Выведи ТОЛЬКО русский перевод без тегов <think>:\n\n"
            f"{text}"
        )

    candidates = []
    seen_candidates = set()
    vision_cascade = list(gemini_client.cascade_for_context({"kind": "vision"}))
    banned_map = gemini_client.get_banned_models()
    cascade_gemini = [m for m, p in vision_cascade if p == "gemini"]
    if not cascade_gemini:
        cascade_gemini = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
    # Сначала лёгкие flash-lite, затем остальные Gemini из единого каскада vision;
    # забаненные модели исключаем (если не забанены все).
    unbanned_gemini = [m for m in cascade_gemini if m not in banned_map]
    active_gemini = unbanned_gemini if unbanned_gemini else cascade_gemini
    lite_models = [m for m in active_gemini if "lite" in m.lower()]
    other_gemini = [m for m in active_gemini if "lite" not in m.lower()]
    # Не сжигаем до 10 дорогих 20-RPD вызовов на перевод подписи:
    # сначала все lite-модели, затем не более 1 умной Gemini-модели (key_limit=1) перед openai/gpt-oss-120b.
    ordered_gemini = lite_models + other_gemini[:1]

    smart_added = 0
    primary_t_model = "gemini-3.5-flash-lite" if "gemini-3.5-flash-lite" in ordered_gemini else ordered_gemini[0]
    if provider == "gemini" and client is not None and primary_t_model not in banned_map:
        candidates.append(("gemini", primary_t_model, api_key, client))
        seen_candidates.add(("gemini", primary_t_model, api_key))
        if "lite" not in primary_t_model.lower():
            smart_added += 1

    # Альтернативный пул Gemini из cascade_for_context({"kind": "vision"}) — всегда приоритетнее Groq.
    g_keys, _ = _provider_keys_and_url("gemini")
    if g_keys:
        shuffled_g = list(g_keys)
        random.shuffle(shuffled_g)
        for gm in ordered_gemini:
            is_lite = "lite" in gm.lower()
            if not is_lite and smart_added >= 1:
                continue
            live_g, _, _ = gemini_client.available_keys("gemini", shuffled_g, model_name=gm)
            key_limit = 4 if is_lite else 1
            for gk in live_g[:key_limit]:
                cand_id = ("gemini", gm, gk)
                if cand_id in seen_candidates:
                    continue
                if gk == api_key and provider == "gemini" and gm == primary_t_model:
                    continue
                candidates.append(("gemini", gm, gk, None))
                seen_candidates.add(cand_id)
                if not is_lite:
                    smart_added += 1
                    break

    # Крайний резерв: нейтральный Groq (gpt-oss-120b), строго ПОСЛЕ всех моделей Gemini, никогда не Qwen.
    if provider != "groq" and "openai/gpt-oss-120b" not in banned_map:
        q_keys, _ = _provider_keys_and_url("groq")
        if q_keys:
            live_q, _, _ = gemini_client.available_keys("groq", q_keys, model_name="openai/gpt-oss-120b")
            for qk in live_q[:1]:
                candidates.append(("groq", "openai/gpt-oss-120b", qk, None))

    for t_provider, t_model, t_key, existing_client in candidates:
        if deadline is not None:
            rem_tr = deadline - time.monotonic()
            if rem_tr < 5.0:
                logger.warning("Vision translation skipped due to deadline (%.1fs left).", max(0.0, rem_tr))
                break
            tr_http_timeout = min(float(GROQ_HTTP_TIMEOUT_SECONDS), rem_tr)
            tr_wait_timeout = min(tr_http_timeout + 5.0, max(5.0, rem_tr))
        else:
            tr_http_timeout = float(GROQ_HTTP_TIMEOUT_SECONDS)
            tr_wait_timeout = float(GROQ_HTTP_TIMEOUT_SECONDS) + 10.0
        t_client = existing_client
        try:
            if t_client is None:
                if not t_key:
                    continue
                _, t_base_url = _provider_keys_and_url(t_provider)
                t_client = AsyncOpenAI(
                    api_key=t_key,
                    base_url=t_base_url,
                    http_client=http_client,
                    max_retries=0,
                    timeout=tr_http_timeout,
                )
            tr_kwargs = {
                "model": t_model,
                "messages": [{"role": "user", "content": translate_prompt}],
            }
            if t_provider == "groq" and "qwen" in t_model.lower():
                tr_kwargs["max_tokens"] = 950
            resp = await asyncio.wait_for(
                t_client.chat.completions.create(**tr_kwargs),
                timeout=tr_wait_timeout,
            )
            raw = resp.choices[0].message.content if (resp.choices and len(resp.choices) > 0) else None
            cleaned = gemini_client.strip_reasoning(raw)
            if cleaned and _is_mostly_cyrillic(cleaned) and not _has_cjk(cleaned):
                if t_key:
                    gemini_client.note_success(t_provider, t_key, model_name=t_model)
                return cleaned
        except Exception as exc:
            logger.warning("Direct client translation failed (%s/%s): %s", t_provider, t_model, exc)
            if t_key:
                gemini_client.note_key_failure(t_provider, t_key, str(exc), model_name=t_model)

    return ""


def _single_frame_prompt(base_prompt: str, frame_idx: int, total_frames: int) -> str:
    """Адаптирует системный промпт альбома для покадрового fallback-анализа."""
    cleaned = re.sub(
        r" Серия из \d+ кадров \(клинический фотопротокол/серия RG\):.*?предложений\.",
        f" Кадр {frame_idx} из {total_frames} (разбери именно этот снимок подробно).",
        base_prompt,
    )
    if cleaned == base_prompt:
        cleaned = f"Кадр {frame_idx} из {total_frames}. {base_prompt}"
    return cleaned


async def _describe_bytes_cascade(
    cur_bytes_list: list[bytes],
    cur_image_urls: list[str],
    system_prompt: str,
    is_passive: bool = False,
    caption: str = None,
    allow_split: bool = True,
    english_fallback_init: str = None,
    deadline: float = None,
    prefer_ukrainian: bool = False,
):
    """Выполняет каскад моделей зрения с адаптивным сжатием и покадровым fallback при 413."""
    english_fallback = english_fallback_init
    if deadline is None:
        deadline = time.monotonic() + float(vision_cascade_budget_seconds())

    # Единый каскад зрения из gemini_client (включает Flash-Lite, 3-flash-preview, Helium,
    # 3.8-flash, 4-hydrogen, 3.6-flash, Llama 4 Scout, Qwen и DeepSeek).
    models_pool = list(gemini_client.cascade_for_context({"kind": "vision"}))
    # Исключаем временно забаненные модели (по 503/404)
    banned_map = gemini_client.get_banned_models()
    unbanned_pool = [entry for entry in models_pool if entry[0] not in banned_map]
    active_pool = unbanned_pool if unbanned_pool else models_pool
    # Gemini-модели ВСЕГДА идут первыми (включая passive-режим) —
    # при is_passive балансируем только внутри высококвотных lite-моделей Gemini.
    gemini_active = [m for m in active_pool if m[1] == "gemini"]
    fallback_active = [m for m in active_pool if m[1] != "gemini"]
    if is_passive:
        lite_g = [m for m in gemini_active if "lite" in m[0].lower()]
        smart_g = [m for m in gemini_active if "lite" not in m[0].lower()]
        if len(lite_g) > 1:
            s_idx = random.randint(0, len(lite_g) - 1)
            lite_g = lite_g[s_idx:] + lite_g[:s_idx]
        gemini_active = lite_g + smart_g
    models_cascade = gemini_active + fallback_active
    if not models_cascade:
        models_cascade = active_pool

    max_http_timeout = max(
        GROQ_HTTP_TIMEOUT_SECONDS,
        GEMINI_VISION_HTTP_TIMEOUT_SECONDS,
        AGENTROUTER_VISION_HTTP_TIMEOUT_SECONDS,
    )
    timeout = httpx.Timeout(
        max_http_timeout,
        connect=min(10.0, GROQ_HTTP_TIMEOUT_SECONDS),
        read=max_http_timeout,
        write=min(15.0, GROQ_HTTP_TIMEOUT_SECONDS),
        pool=5.0,
    )

    partial_album_fallback = None
    partial_album_covered = 0
    proxy_url = os.getenv("PROXY_URL") or os.getenv("HTTPS_PROXY") or os.getenv("HTTP_PROXY") or None
    proxy_http_client = None

    vision_verify = _get_vision_verify()
    async with httpx.AsyncClient(verify=vision_verify, trust_env=True, timeout=timeout) as http_client:
      try:
        idx_model = 0
        while idx_model < len(models_cascade):
            if time.monotonic() >= deadline:
                logger.warning("Vision cascade budget exhausted before model loop; stopping.")
                break
            model_name, provider = models_cascade[idx_model]
            idx_model += 1

            keys, base_url = _provider_keys_and_url(provider)

            if not keys:
                continue

            random.shuffle(keys)

            # Свежий отбор живых ключей (учитывает и общий, и по-модельный кулдаун).
            available, _, wait_s = gemini_client.available_keys(provider, keys, model_name=model_name)
            if not available:
                logger.info(
                    "Vision: all %s keys are on cooldown (next in %ss); skipping %s.",
                    provider, wait_s, model_name,
                )
                continue

            for api_key in available:
                if time.monotonic() >= deadline:
                    logger.warning("Vision cascade budget exhausted before next key; stopping.")
                    break
                live_fresh, _, _ = gemini_client.available_keys(provider, [api_key], model_name=model_name)
                if not live_fresh:
                    any_left, _, _ = gemini_client.available_keys(provider, available, model_name=model_name)
                    if not any_left:
                        logger.info(
                            "Vision: all %s keys entered cooldown mid-cascade; switching from %s.",
                            provider, model_name,
                        )
                        break
                    continue

                switch_model = False
                used_proxy_retry = False
                attempt_bytes = list(cur_bytes_list)
                attempt_urls = list(cur_image_urls)
                groq_already_compressed = False
                groq_local_batch_urls = None
                for _compress_attempt in range(3):
                    if time.monotonic() >= deadline:
                        logger.warning("Vision cascade budget exhausted during attempts; stopping.")
                        switch_model = True
                        break
                    try:
                        await _pace_vision_calls()

                        rem_budget = max(10.0, deadline - time.monotonic())
                        if provider == "agentrouter":
                            call_http_timeout = min(float(AGENTROUTER_VISION_HTTP_TIMEOUT_SECONDS), rem_budget)
                        elif provider == "gemini":
                            call_http_timeout = min(float(GEMINI_VISION_HTTP_TIMEOUT_SECONDS), rem_budget)
                        else:
                            call_http_timeout = min(float(GROQ_HTTP_TIMEOUT_SECONDS), rem_budget)
                        active_hc = proxy_http_client if (used_proxy_retry and proxy_http_client is not None) else http_client
                        if provider == "agentrouter":
                            try:
                                client = AsyncOpenAI(
                                    api_key=api_key,
                                    base_url=base_url,
                                    http_client=active_hc,
                                    max_retries=0,
                                    timeout=call_http_timeout,
                                    default_headers={"User-Agent": "opencode/1.18.25"},
                                )
                            except TypeError:
                                client = AsyncOpenAI(
                                    api_key=api_key,
                                    base_url=base_url,
                                    http_client=active_hc,
                                    max_retries=0,
                                    timeout=call_http_timeout,
                                )
                        else:
                            client = AsyncOpenAI(
                                api_key=api_key,
                                base_url=base_url,
                                http_client=active_hc,
                                max_retries=0,
                                timeout=call_http_timeout,
                            )
                        max_images = 3 if provider == "groq" else min(len(attempt_urls), 6)
                        if (
                            provider == "groq"
                            and "qwen" in str(model_name).lower()
                            and len(attempt_urls[:max_images]) > 1
                        ):
                            logger.info(
                                "Vision: skipping %s on %d-image album (950 OTPM truncation risk); switching to next model.",
                                model_name, len(attempt_urls[:max_images]),
                            )
                            switch_model = True
                            break
                        if provider == "groq" and groq_local_batch_urls is not None:
                            batch_urls = groq_local_batch_urls
                        else:
                            batch_urls = attempt_urls[:max_images]
                            if (
                                provider == "groq"
                                and attempt_bytes
                                and sum(len(b) for b in attempt_bytes[:max_images]) > GROQ_VISION_MAX_TOTAL_RAW_BYTES
                            ):
                                groq_bytes, groq_shrank = await asyncio.to_thread(
                                    _fit_images_to_budget_sync,
                                    attempt_bytes[:max_images],
                                    GROQ_VISION_MAX_TOTAL_RAW_BYTES,
                                    GROQ_VISION_PREFLIGHT_TIERS,
                                )
                                if groq_shrank:
                                    logger.info(
                                        "Vision Groq budget: compressed %s images %sB -> %sB (keeping full-res for Gemini/AgentRouter)",
                                        len(groq_bytes),
                                        sum(len(b) for b in attempt_bytes[:max_images]),
                                        sum(len(b) for b in groq_bytes),
                                    )
                                    batch_urls = _build_image_data_urls(groq_bytes)
                                    groq_local_batch_urls = batch_urls
                                    groq_already_compressed = True
                        outbound_prompt = (
                            gemini_client._AR_CLINICAL_CONTEXT_PREFIX
                            + gemini_client._sanitize_agentrouter_text(system_prompt)
                            if provider == "agentrouter"
                            else system_prompt
                        )
                        content_arr = [{"type": "text", "text": outbound_prompt}]
                        for iu in batch_urls:
                            content_arr.append({"type": "image_url", "image_url": {"url": iu}})

                        chat_kwargs = {
                            "model": model_name,
                            "messages": [{"role": "user", "content": content_arr}],
                        }
                        if provider == "agentrouter":
                            chat_kwargs["reasoning_effort"] = "high"
                            chat_kwargs["max_tokens"] = 100000
                        elif provider == "gemini" and "gemma" not in str(model_name).lower():
                            chat_kwargs["reasoning_effort"] = "high"
                        elif provider == "groq" and "qwen" in str(model_name).lower():
                            chat_kwargs["max_tokens"] = 950
                        elif provider == "groq":
                            chat_kwargs["max_tokens"] = 4096
                        wait_timeout = min(call_http_timeout + 10.0, max(10.0, deadline - time.monotonic() + 2.0))
                        for _kw_retry in range(3):
                            try:
                                resp = await asyncio.wait_for(
                                    client.chat.completions.create(**chat_kwargs),
                                    timeout=wait_timeout,
                                )
                                break
                            except TypeError as kw_err:
                                kw_low = str(kw_err).lower()
                                if "unexpected keyword" in kw_low and "reasoning_effort" in chat_kwargs:
                                    chat_kwargs.pop("reasoning_effort", None)
                                    continue
                                if "unexpected keyword" in kw_low and "max_tokens" in chat_kwargs:
                                    chat_kwargs.pop("max_tokens", None)
                                    continue
                                raise
                            except Exception as api_err:
                                api_low = str(api_err).lower()
                                is_400_kw = (
                                    getattr(api_err, "status_code", None) == 400
                                    or bool(re.search(r"\b400\b", api_low))
                                    or "bad request" in api_low
                                )
                                if is_400_kw and "reasoning_effort" in api_low and "reasoning_effort" in chat_kwargs:
                                    chat_kwargs.pop("reasoning_effort", None)
                                    continue
                                if (
                                    provider == "agentrouter"
                                    and is_400_kw
                                    and "max_tokens" in api_low
                                    and "max_tokens" in chat_kwargs
                                    and any(k in api_low for k in ("context", "exceed", "maximum", "invalid", "too large", "limit", "range", "greater than"))
                                ):
                                    chat_kwargs.pop("max_tokens", None)
                                    continue
                                raise
                        choice = resp.choices[0] if resp.choices else None
                        finish_reason = getattr(choice, "finish_reason", None) if choice else None
                        content = choice.message.content if choice else None
                        if content:
                            text = gemini_client.strip_reasoning(content)
                            if text:
                                is_truncated = False
                                t_str = text.strip()
                                if finish_reason in ("length", "max_tokens"):
                                    is_truncated = True
                                elif finish_reason != "stop" and len(t_str) < 180:
                                    if not any(t_str.endswith(p) for p in [".", "!", "?", "…", "»", '"', "}", "]"]):
                                        is_truncated = True
                                elif finish_reason == "stop" and len(t_str) < 180:
                                    last_lt = t_str.rfind("<")
                                    if (last_lt != -1 and t_str.find(">", last_lt) == -1) or (t_str.count("{") > t_str.count("}")):
                                        is_truncated = True

                                if is_truncated:
                                    logger.warning(
                                        f"Vision {provider} ({model_name}) returned truncated/unfinished description (finish_reason={finish_reason}, len={len(text)}): {text[:60]}... Discarding and trying next model."
                                    )
                                    switch_model = True
                                    break
                                has_cjk = _has_cjk(text)
                                russian_text = clean_vision_artifacts(text)
                                cjk_untranslated = False
                                target_lang = "uk" if prefer_ukrainian else "ru"
                                if not _is_mostly_cyrillic(russian_text) or has_cjk:
                                    logger.info(
                                        "Vision answered with non-Cyrillic/CJK via %s (%s). Translating to %s via alternative pool...",
                                        provider, model_name, target_lang,
                                    )
                                    translated = await _translate_description_to_russian(
                                        text,
                                        client=client,
                                        provider=provider,
                                        model_name=model_name,
                                        api_key=api_key,
                                        http_client=http_client,
                                        target_lang=target_lang,
                                        deadline=deadline,
                                    )
                                    if translated:
                                        russian_text = clean_vision_artifacts(translated)
                                    elif has_cjk:
                                        # Вырезка CJK из середины русских слов оставляет обрубки («дляного налета»):
                                        # не принимаем их как чистый русский успех, пробуем следующую модель.
                                        cjk_untranslated = True

                                if not cjk_untranslated and not _has_cjk(russian_text) and _is_mostly_cyrillic(russian_text):
                                    logger.info(f"Vision success via {provider} ({model_name})")
                                    gemini_client.note_success(provider, api_key, model_name=model_name)
                                    metadata = extract_vision_metadata(russian_text)
                                    detailed_ctx, short_cap = parse_dual_vision_description(russian_text)
                                    if not detailed_ctx:
                                        detailed_ctx = russian_text
                                    if not short_cap:
                                        short_cap = extract_fallback_short_caption(detailed_ctx, max_len=160)
                                    if not metadata:
                                        metadata = {"modality": classify_modality_fallback(detailed_ctx)}
                                    metadata = _enrich_vision_metadata(metadata, detailed_ctx)
                                    primary_desc = VisionDescription(
                                        detailed_ctx,
                                        image_urls=cur_image_urls,
                                        short_caption=short_cap,
                                        metadata=metadata,
                                    )

                                    # Если альбом больше лимита изображений за один запрос (например >3 на Groq), добираем хвост
                                    if allow_split and len(cur_bytes_list) > max_images:
                                        extra_results = [(1, primary_desc)]
                                        failed_ranges = []
                                        covered_frames = max_images
                                        for offset in range(max_images, len(cur_bytes_list), max_images):
                                            end_frame = min(len(cur_bytes_list), offset + max_images)
                                            chunk_b = cur_bytes_list[offset:end_frame]
                                            chunk_u = cur_image_urls[offset:end_frame]
                                            chunk_prompt = _single_frame_prompt(
                                                system_prompt, offset + 1, len(cur_bytes_list)
                                            )
                                            chunk_res = await _describe_bytes_cascade(
                                                chunk_b,
                                                chunk_u,
                                                chunk_prompt,
                                                is_passive=is_passive,
                                                caption=caption,
                                                allow_split=False,
                                                deadline=deadline,
                                                prefer_ukrainian=prefer_ukrainian,
                                            )
                                            if chunk_res:
                                                extra_results.append((offset + 1, chunk_res))
                                                covered_frames += len(chunk_b)
                                            else:
                                                failed_ranges.append((offset + 1, end_frame))
                                                logger.warning(
                                                    "Vision album chunk %d-%d of %d failed on %s (%s).",
                                                    offset + 1, end_frame, len(cur_bytes_list), provider, model_name,
                                                )
                                        if not failed_ranges:
                                            return _merge_album_descriptions(extra_results, cur_image_urls)
                                        merged_partial = _merge_album_descriptions(extra_results, cur_image_urls)
                                        miss_labels = ", ".join(
                                            f"{a}-{b}" if a != b else str(a) for a, b in failed_ranges
                                        )
                                        marker = (
                                            f"\n\n[Неполный разбор альбома: кадры {miss_labels} из "
                                            f"{len(cur_bytes_list)} не удалось проанализировать из-за сбоя/таймаута.]"
                                        )
                                        marked_desc = VisionDescription(
                                            str(merged_partial).rstrip() + marker,
                                            image_urls=cur_image_urls,
                                            short_caption=getattr(merged_partial, "short_caption", None),
                                            metadata=getattr(merged_partial, "metadata", None),
                                        )
                                        marked_desc._is_fallback = True
                                        if covered_frames > partial_album_covered:
                                            partial_album_covered = covered_frames
                                            partial_album_fallback = marked_desc
                                        has_next_model = (idx_model < len(models_cascade)) and (time.monotonic() < deadline)
                                        if has_next_model:
                                            logger.warning(
                                                "Vision album incomplete on %s (%s) (missing frames %s of %d); falling through to next multimodal model.",
                                                provider, model_name, miss_labels, len(cur_bytes_list),
                                            )
                                            switch_model = True
                                            break
                                        return partial_album_fallback
                                    return primary_desc

                                if english_fallback is None:
                                    english_fallback = text
                                logger.warning(
                                    "Vision answered not in Russian and translation failed via %s (%s); trying next model",
                                    provider, model_name,
                                )
                                switch_model = True
                                break

                        break

                    except Exception as e:
                        err_raw = str(e)
                        err_clean_low = gemini_client._strip_request_ids(err_raw).lower()
                        err_status = getattr(e, "status_code", None)
                        if gemini_client._is_content_blocked_error(err_raw):
                            logger.warning(
                                "Vision %s (%s) content-blocked (prompt-level refusal); skipping without global model ban or key penalty.",
                                provider, model_name,
                            )
                            switch_model = True
                            break
                        is_geo_err = (
                            provider == "gemini"
                            and (
                                err_status in (400, 403)
                                or bool(re.search(r"\b(?:400|403)\b", err_clean_low))
                            )
                            and any(
                                m in err_clean_low
                                for m in ("location is not supported", "user location", "region is not supported")
                            )
                        )
                        if is_geo_err and proxy_url and not used_proxy_retry and _compress_attempt < 2:
                            used_proxy_retry = True
                            if proxy_http_client is None:
                                proxy_http_client = httpx.AsyncClient(
                                    proxy=proxy_url,
                                    verify=vision_verify,
                                    trust_env=False,
                                    timeout=timeout,
                                )
                            logger.warning(
                                "Vision %s (%s) hit direct geo-block; retrying via configured proxy.",
                                provider, model_name,
                            )
                            continue
                        if gemini_client._is_payload_too_large_error(err_raw, status_code=err_status):
                            is_groq_token_limit = (
                                provider == "groq"
                                and any(tok in err_clean_low for tok in ("tokens", "tpm", "request too large", "rate_limit_exceeded"))
                            )
                            if is_groq_token_limit:
                                logger.warning(
                                    "Vision %s (%s) hit Groq 413 token/TPM limit; skipping directly to next model without destructive radiograph shrinking.",
                                    provider, model_name,
                                )
                                switch_model = True
                                break
                            # Сначала разделяем альбом на отдельные кадры, НЕ ухудшая разрешение рентгенограмм
                            if allow_split and len(cur_bytes_list) > 1:
                                logger.warning(
                                    "Vision payload too large (413) for %s images; splitting album into per-image calls before downscaling.",
                                    len(cur_bytes_list),
                                )
                                frame_results = []
                                failed_frames = []
                                any_frame_fallback = False
                                for idx, single_bytes in enumerate(cur_bytes_list):
                                    if deadline is not None and (deadline - time.monotonic()) < 8.0:
                                        logger.warning(
                                            "Vision album split stopped early at frame %d/%d due to deadline.",
                                            idx + 1, len(cur_bytes_list),
                                        )
                                        failed_frames.extend(range(idx + 1, len(cur_bytes_list) + 1))
                                        break
                                    single_url = cur_image_urls[idx]
                                    single_prompt = _single_frame_prompt(
                                        system_prompt, idx + 1, len(cur_bytes_list)
                                    )
                                    single_res = await _describe_bytes_cascade(
                                        [single_bytes],
                                        [single_url],
                                        single_prompt,
                                        is_passive=is_passive,
                                        caption=caption,
                                        allow_split=False,
                                        deadline=deadline,
                                        prefer_ukrainian=prefer_ukrainian,
                                    )
                                    if single_res:
                                        frame_results.append((idx + 1, single_res))
                                        if getattr(single_res, "_is_fallback", False):
                                            any_frame_fallback = True
                                    else:
                                        failed_frames.append(idx + 1)
                                if frame_results:
                                    merged = _merge_album_descriptions(frame_results, cur_image_urls)
                                    if failed_frames:
                                        miss_labels = ", ".join(str(i) for i in failed_frames)
                                        marker = (
                                            f"\n\n[Неполный разбор альбома: кадры {miss_labels} из "
                                            f"{len(cur_bytes_list)} не удалось проанализировать из-за сбоя/таймаута.]"
                                        )
                                        merged = VisionDescription(
                                            str(merged).rstrip() + marker,
                                            image_urls=cur_image_urls,
                                            short_caption=getattr(merged, "short_caption", None),
                                            metadata=getattr(merged, "metadata", None),
                                        )
                                        merged._is_fallback = True
                                    elif any_frame_fallback:
                                        merged._is_fallback = True
                                    return merged
                                switch_model = True
                                break

                            if provider == "groq" and (len(attempt_bytes) <= 1 or groq_already_compressed):
                                logger.warning(
                                    "Vision %s (%s) hit 413 on %d-image/already-compressed request; skipping to next model without mutating originals.",
                                    provider, model_name, len(attempt_bytes),
                                )
                                switch_model = True
                                break

                            if provider == "groq":
                                groq_src = attempt_bytes[:max_images]
                                groq_total = sum(len(b) for b in groq_src)
                                compressed, shrank = await asyncio.to_thread(
                                    _fit_images_to_budget_sync,
                                    groq_src,
                                    max(20_000, int(groq_total * 0.6)),
                                    VISION_413_RETRY_TIERS,
                                    True,
                                )
                                if shrank and _compress_attempt < 2:
                                    new_total = sum(len(b) for b in compressed)
                                    logger.warning(
                                        "Vision Groq payload too large (413) for %s images; local batch downscale %sB -> %sB (originals preserved).",
                                        len(groq_src), groq_total, new_total,
                                    )
                                    groq_local_batch_urls = _build_image_data_urls(compressed)
                                    groq_already_compressed = True
                                    continue
                                switch_model = True
                                break

                            cur_total = sum(len(b) for b in attempt_bytes)
                            compressed, shrank = await asyncio.to_thread(
                                _fit_images_to_budget_sync,
                                attempt_bytes,
                                max(20_000, int(cur_total * 0.6)),
                                VISION_413_RETRY_TIERS,
                                True,
                            )
                            if shrank and _compress_attempt < 2:
                                new_total = sum(len(b) for b in compressed)
                                logger.warning(
                                    "Vision payload too large (413) for %s images; downscaled %sB -> %sB (model-local) and retrying %s (%s).",
                                    len(attempt_bytes), cur_total, new_total, provider, model_name,
                                )
                                attempt_bytes = compressed
                                attempt_urls = _build_image_data_urls(attempt_bytes)
                                continue

                            logger.warning(
                                "Vision payload too large (413) for %s images on %s (%s). Switching to next model in cascade.",
                                len(cur_image_urls), provider, model_name,
                            )
                            switch_model = True
                            break

                        if any(s in err_clean_low for s in ("not support image", "image input", "unsupported content")):
                            logger.warning(f"Vision provider {provider} model {model_name} does not support image input: {e}")
                            if provider == "groq" and model_name != "meta-llama/llama-4-scout-17b-16e-instruct":
                                _insert_scout_after_gemini(models_cascade, idx_model)
                            switch_model = True
                            break
                        # Check 429/rate-limit BEFORE 5xx so "429 ... 500 per day" never bans models globally.
                        if gemini_client._RATE_LIMIT_RE.search(err_clean_low):
                            gemini_client.note_key_failure(provider, api_key, err_raw, model_name=model_name)
                            logger.info(
                                "Vision %s key rate limited (429) on %s.", provider, model_name,
                            )
                            remaining_keys, _, _ = gemini_client.available_keys(provider, available, model_name=model_name)
                            if not remaining_keys:
                                logger.info(
                                    "Vision: no live %s keys left after 429; moving to next model.", provider,
                                )
                                switch_model = True
                            break
                        if gemini_client._HTTP_404_RE.search(err_clean_low) or any(s in err_clean_low for s in ("not_found", "does not exist", "not found")):
                            gemini_client.ban_model(model_name, 3600, reason="404/not_found")
                            logger.warning(f"Vision {provider} model {model_name} not found or unsupported for vision (404). Banning for 3600s and skipping.")
                            if provider == "groq" and model_name != "meta-llama/llama-4-scout-17b-16e-instruct":
                                _insert_scout_after_gemini(models_cascade, idx_model)
                            switch_model = True
                            break
                        if gemini_client._SERVER_ERROR_RE.search(err_clean_low) or any(s in err_clean_low for s in ("unavailable", "overload")):
                            if hasattr(gemini_client, "_record_model_server_failure"):
                                ban_duration = gemini_client._record_model_server_failure(model_name)
                            else:
                                ban_duration = getattr(gemini_client, "MODEL_BAN_SECONDS", 1200)
                            gemini_client.ban_model(model_name, ban_duration, reason="503/504")
                            logger.warning(
                                f"Vision {provider} server overloaded ({err_clean_low}). "
                                f"Banning model {model_name} for {ban_duration}s."
                            )
                            switch_model = True
                            break
                        if any(s in err_clean_low for s in ("timed out", "timeout")) or isinstance(e, asyncio.TimeoutError):
                            gemini_client.note_key_failure(provider, api_key, err_raw or "Request timed out", model_name=model_name)
                            logger.warning(f"Vision {provider} ({model_name}) request timed out; switching to next model.")
                            switch_model = True
                            break
                        gemini_client.note_key_failure(provider, api_key, err_raw, model_name=model_name)
                        logger.warning(f"Vision {provider} key failed ({model_name}): {e}")
                        break

                if switch_model:
                    break
      finally:
        if proxy_http_client is not None:
            try:
                await proxy_http_client.aclose()
            except Exception as close_err:
                logger.debug("Vision proxy client close failed: %s", close_err)

    if partial_album_fallback is not None:
        logger.warning("Vision: returning partial album fallback with explicit missing-frame marker.")
        return partial_album_fallback
    if english_fallback:
        logger.warning("Vision: no Russian answer from cascade, using sanitized non-Russian fallback")
        fb_desc = VisionDescription(clean_vision_artifacts(english_fallback), image_urls=cur_image_urls)
        fb_desc._is_fallback = True
        return fb_desc
    return None


async def describe_image(file_paths, caption: str = None, is_passive: bool = False, use_cache: bool = True) -> str:
    """Анализирует изображение(я) через каскад Vision (Gemini 3.5 -> Qwen 3.6 -> Llama 4 Scout)."""
    if not file_paths:
        return None
    if isinstance(file_paths, str):
        file_paths = [file_paths]

    skip_cache = (not use_cache) or any(not fp or not os.path.exists(fp) for fp in file_paths)

    async with _get_vision_semaphore():
        try:
            image_bytes_list = []
            for fp in file_paths:
                resized_bytes, error = await prepare_image_for_analysis(
                    fp,
                    timeout=VISION_IMAGE_PREP_TIMEOUT_SECONDS,
                )
                if error:
                    logger.warning("Vision image prep failed path=%s: %s", fp, error)
                if not error and resized_bytes:
                    image_bytes_list.append(resized_bytes)

            if not image_bytes_list:
                logger.error("Ошибка подготовки фото: ни одно фото не удалось обработать.")
                return None

            image_urls = _build_image_data_urls(image_bytes_list)

            cache_key = None
            if not skip_cache and image_bytes_list:
                cache_key = _compute_vision_cache_key(image_bytes_list, caption)
                with _VISION_CACHE_LOCK:
                    cached_entry = _VISION_CACHE.get(cache_key)
                if cached_entry is not None:
                    is_valid_entry, invalid_reason = _is_valid_vision_cache_entry(cached_entry)
                    if not is_valid_entry:
                        logger.warning(
                            "Vision cache entry invalidated (%s) for key=%s",
                            invalid_reason,
                            cache_key[:12],
                        )
                        with _VISION_CACHE_LOCK:
                            _VISION_CACHE.pop(cache_key, None)
                            cache_snap = dict(_VISION_CACHE)
                        await asyncio.to_thread(_save_vision_cache, cache_snap)
                    else:
                        cached_text = cached_entry.get("text")
                        cached_short = cached_entry.get("short_caption")
                        cached_meta = cached_entry.get("metadata")
                        if not cached_meta and cached_text:
                            cached_meta = {"modality": classify_modality_fallback(cached_text)}
                        if cached_text:
                            logger.info("Vision cache hit for key=%s (%s images)", cache_key[:12], len(image_urls))
                            _remember_recent_image_urls(cached_text, image_urls)
                            return VisionDescription(cached_text, image_urls=image_urls, short_caption=cached_short, metadata=cached_meta)

            if sum(len(b) for b in image_bytes_list) > VISION_MAX_TOTAL_RAW_BYTES:
                fitted_bytes, shrank = await asyncio.to_thread(
                    _fit_images_to_budget_sync,
                    image_bytes_list,
                    VISION_MAX_TOTAL_RAW_BYTES,
                )
                if shrank:
                    logger.info(
                        "Vision preflight budget: compressed %s images %sB -> %sB",
                        len(image_bytes_list),
                        sum(len(b) for b in image_bytes_list),
                        sum(len(b) for b in fitted_bytes),
                    )
                    image_bytes_list = fitted_bytes
                    image_urls = _build_image_data_urls(image_bytes_list)

            context = (
                f" Контекст от автора: '{caption}'. "
                "Если автор явно указал соответствие цветов, зон и чисел на кадре или цветовой карте (например, какой цвет соответствует какому значению зазора), сохраняй это соответствие точно — не меняй цвета и значения местами."
                if caption else ""
            )
            # Описание снимка уходит в отвечающий промпт и становится основанием
            # клинического комментария. Прежняя формулировка прямо приглашала
            # называть патологию, не ограничивая домысливание: модель зрения
            # уверенно «видит» на рентгене очаг, которого там нет, и дальше по
            # этой выдумке строится совет коллеге. Отсюда требования ниже —
            # отделять увиденное от истолкованного и признавать пределы снимка.
            album_notice = ""
            if len(image_urls) > 1:
                album_notice = f" Серия из {len(image_urls)} кадров (клинический фотопротокол/серия RG): разбери каждый последовательно (Снимок 1, Снимок 2...) и опиши общую динамику и синтез без лимита 3-6 предложений."
            video_collage_guidance = " Коллаж '#1 T=...': раскадровка видео/КЛКТ — опиши динамику этапов/срезов."

            prefer_ukrainian = _is_ukrainian_text(caption or "")
            language_directive = (
                "СТРОГО УКРАЇНСЬКОЮ МОВОЮ (зберігай українську мову автора, не перекладай російською, без суржику) БЕЗ XML-ТЕГІВ:"
                if prefer_ukrainian
                else "СТРОГО НА РУССКОМ БЕЗ XML-ТЕГОВ:"
            )

            system_prompt = (
                f"Стоматологическое фото.{context}{album_notice}{video_collage_guidance} "
                f"Оцени любой кадр (фото, RG, ОПТГ, КЛКТ, скан). "
                f"НЕМЕДИЦИНСКИЕ (мем, котик, еда, чат, прайс, реклама, бытовой скриншот): разбери их смысл, не выдумывай зубы. "
                f"Стоматологические CAD/CAM-скрины и 3D-просмотрщики (Exocad, 3Shape, Bluecam, iTero, Medit, hyperDENT, CEREC, просмотрщики КЛКТ/РВГ) — клинический кадр, ставь CLINICAL_PHOTO (или модальность снимка), НЕ NON_DENTAL. "
                f"Не выводи заголовки окон/CRM (Bitrix24, IDENT, Инфодент, Exocad, 3Shape и др.), ФИО, ID карт, телефоны, даты рождения и служебные ярлыки/заглушки в скобках; если на кадре видны такие персональные данные пациента, обязательно поставь pii_present: true. "
                f"КАТЕГОРИЧЕСКИЙ ЗАПРЕТ ЗЕРКАЛИРОВАНИЯ И ПЕРЕСКАЗА (ZERO MIRRORING & DEEP SYNTHESIS): не повторяй подпись. "
                f"клинико-рентгенологический статус (Macro+Micro): прикус, материалы, этап лечения, фасад/орально. "
                f"4 ЗОНЫ (RG/КТ/ОПТГ; оценивай все заметные зубы в кадре, не игнорируя соседние): "
                f"1) Коронка/пульпа: дентикли, скрытый кариес, нависающие края; после фиксации — излишки цемента, посадка, open margin. "
                f"2) Каналы: Вертуччи, Шнайдер, отломки, перфорации, обтурация. "
                f"3) Периапикально/кость: lamina dura, ПЩ, PAI 1-5, резорбция. "
                f"4) Ориентиры: пазуха, НЧК, ментальное отверстие. "
                f"Объективно отдельно от интерпретации и дифдиагноза. "
                f"Без штампов («На снимке визуализируется», «Следует отметить»): сразу модальность, FDI, суть. "
                f"ПРАВИЛА ДОСТОВЕРНОСТИ: Отделяй наблюдение от истолкования; НЕ ставь диагноз по одному снимку; "
                f"если кадр переснят с монитора/ноутбука, есть муар, пикселизация, завал экспозиции, смаз, блики или нет анатомических ориентиров — "
                f"ОБЯЗАТЕЛЬНО начни описание с прямого указания ограничения качества кадра (непригодности для достоверной оценки дефектов/очагов) и ЗАПРЕЩЕНО уверенно утверждать «выраженный дефект» или «очаги разрежения» без пометки о недостоверности, рекомендуй оригинальный DICOM/прицельный/КЛКТ/осмотр; "
                f"если подпись врача противоречит видимому на снимке (например, «файл в канале» vs пустые просветы), явно укажи расхождение и неопределённость, не перезаписывай молча; "
                f"«не видно» — полноценный ответ; без выдуманных чисел (миллиметры, длина, дефект), если не читаются на снимке. "
                f"Фото: 3-6 фраз. "
                f"{clinical_cognitive_core.VISION_COGNITIVE_ARCHITECTURE} "
                f"Сначала классифицируй кадр, качество и наличие ПДн в [МЕТАДАННЫЕ], и только затем пиши описание. "
                f"{language_directive}\n"f"[МЕТАДАННЫЕ]\n"
                f'{{"modality":"PERIAPICAL_XRAY|CBCT|PANORAMIC_OPG|CLINICAL_PHOTO|NON_DENTAL","quality":"good|degraded|screen_capture|unreadable","pii_present":bool,"has_clinical_doubt":bool,"target_tooth":11-48 or 51-85|null,"doubt_subject":str|null,"recommended_quadrant":2|3|4|null}}\n'
                f"[ПОДРОБНОЕ ОПИСАНИЕ]\n"f"[КРАТКАЯ ПОДПИСЬ]"
            )

            result = await _describe_bytes_cascade(
                image_bytes_list,
                image_urls,
                system_prompt,
                is_passive=is_passive,
                caption=caption,
                allow_split=True,
                prefer_ukrainian=prefer_ukrainian,
            )
            if result:
                res_urls = getattr(result, "image_urls", None) or image_urls
                _remember_recent_image_urls(str(result), res_urls)
                res_text = str(result)
                res_short = getattr(result, "short_caption", None) or ""
                res_meta = getattr(result, "metadata", None) or {}
                has_pii = res_meta.get("pii_present") is True
                is_clean_cacheable = (
                    not getattr(result, "_is_fallback", False)
                    and not has_pii
                    and _is_valid_vision_cache_text(res_text, res_short)
                )
                if has_pii and not skip_cache and cache_key:
                    logger.info("Vision cache skip: pii_present=True for key=%s", cache_key[:12])
                elif not skip_cache and cache_key and is_clean_cacheable:
                    cache_payload = {
                        "schema_version": CACHE_SCHEMA_VERSION,
                        "text": res_text,
                        "ts": time.time(),
                    }
                    if res_short:
                        cache_payload["short_caption"] = res_short
                    if getattr(result, "metadata", None):
                        cache_payload["metadata"] = result.metadata
                    with _VISION_CACHE_LOCK:
                        _VISION_CACHE[cache_key] = cache_payload
                        _trim_vision_cache(_VISION_CACHE)
                        cache_snap = dict(_VISION_CACHE)
                    await asyncio.to_thread(_save_vision_cache, cache_snap)
                elif not skip_cache and cache_key and not is_clean_cacheable:
                    logger.warning("Vision cache skip: non-cacheable/CJK/fallback output for key=%s", cache_key[:12])
                return result
            return None

        except Exception as e:
            logger.error(f"Ошибка в модуле Vision: {e}")
            return None
