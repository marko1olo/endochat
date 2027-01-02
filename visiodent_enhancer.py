# -*- coding: utf-8 -*-
"""
visiodent_enhancer.py - Интеллектуальный модуль обработки дентальных радиовизиограмм (Визиограф HD).

Пайплайн:
1. Фильтрация и валидация: обработка ТОЛЬКО прицельных визиографических снимков
   (строгое отсечение КТ, ОПТГ, цветных клинических фото зубов, скриншотов и мемов).
2. Обработка изображения (OpenCV + Pillow):
   - Bilateral Denoising: подавление дробового зерна сенсора без размытия краев дентина/эмали/кости/металла.
   - Dynamic Range Expansion: нормализация гистограммы (1%-99% процентили) + адаптивная гамма.
   - Квадрант 1: Оригинал (Grayscale 8-bit).
   - Квадрант 2: Адаптивный контраст (CLAHE, clipLimit=2.6).
   - Квадрант 3: Инверсия / Негатив (подсвечивание периапикальных деструкций, резорбций и трещин белым).
   - Квадрант 4: Контурный фильтр (Unsharp Masking: микроструктура периодонтальной щели, отломков NiTi, ступеней).
   - Сборка в 2х2 HD сетку с темными делителями и читаемыми TrueType HUD-плашками (Pillow).
3. LLM/Heuristic Анализ клинических сомнений:
   - Извлечение modality, объекта сомнения и зуба из VisionDescription.metadata.
   - Назначение приоритетного квадранта (2, 3 или 4) с прикладным chairside-обоснованием.
4. Telegram UX/UI:
   - ЛС: автоматическая отправка коллажа при наличии сомнений; при отсутствии сомнений — инлайн-кнопка.
   - Группа: вызов по команде /xray или /рентген, при прямом призыве (@bot со снимком).
   - Защита: отсечение цветных фото, КТ, ОПТГ и немедицинских изображений.
"""

import html
import io
import os
import re
import logging
import threading
import uuid
from typing import Optional, Dict, Any, Tuple, Union

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

logger = logging.getLogger("visiodent_enhancer")

# Пути к системным TrueType шрифтам Windows и Linux с полной поддержкой кириллицы
FONT_CANDIDATES = [
    r"C:\Windows\Fonts\segoeuib.ttf",
    r"C:\Windows\Fonts\arialbd.ttf",
    r"C:\Windows\Fonts\segoeui.ttf",
    r"C:\Windows\Fonts\arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
]
RESOLVED_FONT_PATH = next((f for f in FONT_CANDIDATES if os.path.exists(f)), None)

# Ключевые маркеры прицельного визиографа (Periapical / Bitewing X-Ray)
PERIAPICAL_KEYWORDS = [
    "прицельн", "визиограф", "радиовизиогр", "радиовизиограмм", "рентгенограмм", "периапикальн",
    "интраоральн", "снимок зуба", "рентген зуба", "интерпроксимальн", "байтвинг", "bitewing", "внутриротовой рентген"
]

# Маркеры исключения (НЕ визиограф)
NON_PERIAPICAL_STOPWORDS = [
    "кт", "клкт", "томограф", "оптг", "панорам", "ортопантомограмм",
    "клиническое фото", "внутриротовое фото", "фото полости рта",
    "скриншот", "мем", "интерфейс", "срез", "бутылк", "еда", "котик"
]

# Клинические триггеры сомнений и развилок
DOUBT_TRIGGERS = [
    "отломок", "обломок", "сломал", "сломан", "перелом", "сепарац", "трещин", "трещина",
    "очаг", "периодонтит", "разрежени", "деструкци", "кист", "гранулем", "латераль",
    "дельта", "перфораци", "стрип", "ступен", "не пройден", "пройден ли", "где верхушка",
    "апекс", "зажив", "кариес", "нависающ", "прилегани", "сомнева", "посмотри", "видите",
    "кто видит", "подскажите", "что думаете", "артефакт", "наложени", "пустот", "недопломбирован",
    "дентикл", "петрификат", "пульполит", "кальцификат", "кальцинат", "облитерац", "шарик",
    "шаровидн", "склероз пульп", "интрапульпарн", "камень в пульп"
]


def draw_hud_pill_badge(
    pil_img: Image.Image,
    text: str,
    xy: Tuple[int, int],
    tag_color: Tuple[int, int, int] = (0, 200, 255),
    font_size: int = 22,
    max_badge_w: Optional[int] = None
) -> None:
    """Отрисовывает медицинский полупрозрачный темный HUD-бейдж с цветным тегом и шрифтом UTF-8."""
    effective_font_size = font_size
    if max_badge_w and max_badge_w > 0:
        effective_font_size = max(12, min(font_size, int(font_size * (max_badge_w / 650))))

    draw = ImageDraw.Draw(pil_img, "RGBA")
    try:
        font = ImageFont.truetype(RESOLVED_FONT_PATH, effective_font_size) if RESOLVED_FONT_PATH else ImageFont.load_default()
    except Exception:
        font = ImageFont.load_default()

    bbox = font.getbbox(text)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]

    pad_x = max(8, int(16 * (effective_font_size / 22)))
    pad_y = max(5, int(10 * (effective_font_size / 22)))
    x, y = xy
    w = tw + pad_x * 2 + 18
    if max_badge_w and max_badge_w > 0 and w > max_badge_w and RESOLVED_FONT_PATH:
        while w > max_badge_w and effective_font_size > 9:
            effective_font_size -= 1
            try:
                font = ImageFont.truetype(RESOLVED_FONT_PATH, effective_font_size)
            except Exception:
                break
            bbox = font.getbbox(text)
            tw = bbox[2] - bbox[0]
            th = bbox[3] - bbox[1]
            pad_x = max(6, int(16 * (effective_font_size / 22)))
            pad_y = max(4, int(10 * (effective_font_size / 22)))
            w = tw + pad_x * 2 + 18
    h = th + pad_y * 2

    # Полупрозрачная подложка цвета темного сланца
    draw.rounded_rectangle(
        [x, y, x + w, y + h],
        radius=max(4, int(8 * (effective_font_size / 22))),
        fill=(15, 18, 22, 225),
        outline=(60, 68, 76, 255),
        width=1
    )

    # Круглый цветовой индикатор квадранта
    dot_r = max(3, int(5 * (effective_font_size / 22)))
    dot_x = x + pad_x
    dot_y = y + h // 2
    draw.ellipse(
        [dot_x - dot_r, dot_y - dot_r, dot_x + dot_r, dot_y + dot_r],
        fill=tag_color
    )

    # Четкий белый текст
    text_x = dot_x + dot_r + 8
    text_y = y + pad_y - 2
    draw.text((text_x, text_y), text, font=font, fill=(255, 255, 255, 255))


draw_pill_badge = draw_hud_pill_badge


MAX_XRAY_FILE_BYTES = 25 * 1024 * 1024
MAX_XRAY_PIXELS = 49_000_000
_PIL_MAX_PIXELS_LOCK = threading.Lock()

_STOPWORD_BOUNDARY_TOKENS = frozenset({"кт", "клкт", "оптг", "мем", "еда"})
_NON_FDI_NEXT_FALLBACK_RE = re.compile(
    r"^(?:(?:кг|kg|лет|год|года|рок\w*|міс\w*|мес\w*|тиж\w*|нед\w*|дн\w*|дней|час\w*|мин\w*|хв\w*|сек\w*|sec|"
    r"мм|mm|см|cm|мкм|µm|μm|um|н|нм|nm|мл|ml|мг|mg|мкг|mcg|нсм|ncm|гпа|мпа|mpa|gpa|"
    r"град\w*|мвт|mw|вт|бар|bar|psi|шт|раз|л|l|c|с|°c|°с|ч|м|"
    r"диаметр\w*|длин\w*|length|diam\w*|высот\w*|толщин\w*|ширин\w*)\b|[%°](?![\w%]))",
    re.IGNORECASE | re.UNICODE,
)
_NON_FDI_PREV_RE = re.compile(
    r"^(?:диаметр\w*|длин\w*|length|diam\w*|высот\w*|толщин\w*|ширин\w*|торк\w*|torque|температур\w*)$",
    re.IGNORECASE | re.UNICODE,
)


def _decode_xray_image_safe(input_source: Union[str, bytes]) -> Tuple[Optional[np.ndarray], Optional[str]]:
    """Безопасное чтение снимка с лимитом размера/пикселей до cv2.imdecode и IMREAD_UNCHANGED."""
    if isinstance(input_source, bytes):
        raw_bytes = input_source
        if not raw_bytes:
            return None, "Поврежденный графический файл"
        if len(raw_bytes) > MAX_XRAY_FILE_BYTES:
            return None, f"Файл слишком велик ({len(raw_bytes)} > {MAX_XRAY_FILE_BYTES} байт)"
    elif isinstance(input_source, str) and os.path.exists(input_source):
        try:
            fsize = os.path.getsize(input_source)
        except OSError as exc:
            return None, f"Не удалось открыть изображение: {exc}"
        if fsize <= 0:
            return None, "Поврежденный графический файл"
        if fsize > MAX_XRAY_FILE_BYTES:
            return None, f"Файл слишком велик ({fsize} > {MAX_XRAY_FILE_BYTES} байт)"
        with open(input_source, "rb") as f:
            raw_bytes = f.read(MAX_XRAY_FILE_BYTES + 1)
        if not raw_bytes:
            return None, "Поврежденный графический файл"
        if len(raw_bytes) > MAX_XRAY_FILE_BYTES:
            return None, f"Файл слишком велик (>{MAX_XRAY_FILE_BYTES} байт)"
    else:
        return None, "Не удалось открыть изображение"

    with _PIL_MAX_PIXELS_LOCK:
        prev_max = Image.MAX_IMAGE_PIXELS
        Image.MAX_IMAGE_PIXELS = MAX_XRAY_PIXELS
        try:
            with Image.open(io.BytesIO(raw_bytes)) as probe:
                pw, ph = probe.size
                if pw <= 0 or ph <= 0 or (pw * ph) > MAX_XRAY_PIXELS:
                    return None, f"Превышен безопасный лимит разрешения ({pw}x{ph})"
        except Image.DecompressionBombError as bomb_err:
            return None, f"Превышен безопасный лимит пикселей (decompression bomb): {bomb_err}"
        except Exception:
            return None, "Поврежденный графический файл"
        finally:
            Image.MAX_IMAGE_PIXELS = prev_max

    nparr = np.frombuffer(raw_bytes, np.uint8)
    img = cv2.imdecode(nparr, cv2.IMREAD_UNCHANGED)
    if img is None or img.size == 0:
        return None, "Поврежденный графический файл"
    return img, None


def _percentile_u8(arr: np.ndarray) -> np.ndarray:
    flt = arr.astype(np.float32)
    p1, p99 = np.percentile(flt, (1, 99))
    if p99 > p1:
        return np.clip((flt - p1) * (255.0 / (p99 - p1)), 0, 255).astype(np.uint8)
    mn, mx = float(np.min(flt)), float(np.max(flt))
    if mx > mn:
        return np.clip((flt - mn) * (255.0 / (mx - mn)), 0, 255).astype(np.uint8)
    return np.zeros(flt.shape, dtype=np.uint8)


def _normalize_xray_to_u8(img: np.ndarray) -> np.ndarray:
    """Нормализует 16-bit/float изображения (1%-99% процентили) и альфа-канал (белый фон) в uint8."""
    if img.ndim == 3 and img.shape[2] == 4:
        max_scale = 65535.0 if img.dtype == np.uint16 else (255.0 if img.dtype == np.uint8 else float(max(1.0, np.max(img[:, :, 3]))))
        alpha = img[:, :, 3:4].astype(np.float32) / max_scale
        color = img[:, :, :3].astype(np.float32)
        bg = np.full_like(color, max_scale)
        comp = color * alpha + bg * (1.0 - alpha)
        return _percentile_u8(comp) if img.dtype != np.uint8 else np.clip(comp, 0, 255).astype(np.uint8)
    if img.ndim == 3 and img.shape[2] == 2:
        max_scale = 65535.0 if img.dtype == np.uint16 else 255.0
        alpha = img[:, :, 1].astype(np.float32) / max_scale
        lum = img[:, :, 0].astype(np.float32)
        comp = lum * alpha + max_scale * (1.0 - alpha)
        return _percentile_u8(comp) if img.dtype != np.uint8 else np.clip(comp, 0, 255).astype(np.uint8)
    if img.dtype != np.uint8:
        return _percentile_u8(img)
    return img


def _extract_fdi_tooth_safe(text: str) -> Optional[str]:
    """Извлекает постоянный (11-48) или молочный (51-85) зуб FDI, исключая единицы измерения."""
    if not text:
        return None
    try:
        import web_lookup as _wl
        unit_next_re = _wl._NON_FDI_NEXT_UNIT_RE
    except Exception:
        unit_next_re = _NON_FDI_NEXT_FALLBACK_RE
    low = text.lower()
    explicit = re.search(r'(?:зуб\w*|tooth|fdi)\s+([1-4]\.?[1-8]|[5-8]\.?[1-5])(?!\d|\.\d|,\d)', low)
    if explicit:
        return explicit.group(1).replace(".", "")
    for m in re.finditer(r'(?<!\d)(?<!\d[.,])([1-4]\.?[1-8]|[5-8]\.?[1-5])(?!\d|\.\d|,\d)', low):
        after = low[m.end():].lstrip()
        if after:
            next_tok_m = re.match(r'^([^\s,;!?()]+)', after)
            if next_tok_m and unit_next_re.match(next_tok_m.group(1)):
                continue
        before = low[:m.start()].rstrip()
        if before:
            prev_tok_m = re.search(r'([^\s,;!?()]+)$', before)
            if prev_tok_m and _NON_FDI_PREV_RE.match(prev_tok_m.group(1)):
                continue
        return m.group(1).replace(".", "")
    return None


def generate_visiodent_collage(
    input_source: Union[str, bytes],
    output_path: Optional[str] = None,
    target_quadrant_width: int = 950
) -> Tuple[Optional[str], Optional[Tuple[int, int]]]:
    """
    Создает диагностический 2x2 HD коллаж из прицельного рентгеновского снимка (визиографа).

    Квадранты:
    1. Оригинал (Grayscale 8-bit)
    2. Адаптивный контраст (CLAHE: детали каналов и кости)
    3. Негатив (Инверсия: подсвечивание очагов разрежения, кист и трещин)
    4. Контурный фильтр (Unsharp Mask: грани отломков, периодонтальная щель, ступени)

    Возвращает (output_path, (width, height)).
    """
    pil_img = None
    try:
        img, dec_err = _decode_xray_image_safe(input_source)
        if dec_err or img is None or img.size == 0:
            logger.error("generate_visiodent_collage: %s", dec_err or "не удалось декодировать изображение")
            return None, None

        img_u8 = _normalize_xray_to_u8(img)

        # 1. Grayscale
        if img_u8.ndim == 3 and img_u8.shape[2] == 3:
            gray = cv2.cvtColor(img_u8, cv2.COLOR_BGR2GRAY)
        else:
            gray = img_u8.copy()

        orig_h, orig_w = gray.shape
        if orig_h < 40 or orig_w < 40:
            logger.warning("Слишком маленькое разрешение для визиографа: %dx%d", orig_w, orig_h)
            return None, None

        # 2. Bilateral Denoising: устранение зерна сенсора при сохранении резких контуров
        denoised = cv2.bilateralFilter(gray, d=7, sigmaColor=30, sigmaSpace=30)

        # 3. Dynamic Range Expansion (1%-99% процентили гистограммы)
        p1, p99 = np.percentile(denoised, (1, 99))
        if p99 > p1:
            norm = np.clip((denoised.astype(np.float32) - p1) * (255.0 / (p99 - p1)), 0, 255).astype(np.uint8)
        else:
            norm = denoised.copy()

        # Адаптивная гамма-коррекция для недоэкспонированных затемненных снимков
        mean_val = np.mean(norm)
        if mean_val < 90:
            gamma = 0.85
            inv_gamma = 1.0 / gamma
            lut = np.array([((i / 255.0) ** inv_gamma) * 255 for i in range(256)]).astype("uint8")
            norm = cv2.LUT(norm, lut)

        # Квадрант 1: Оригинал
        q1 = gray.copy()

        # Квадрант 2: CLAHE (Contrast-Limited Adaptive Histogram Equalization)
        clahe = cv2.createCLAHE(clipLimit=2.6, tileGridSize=(8, 8))
        q2 = clahe.apply(norm)

        # Квадрант 3: Инверсия / Негатив
        q3 = cv2.bitwise_not(q2)

        # Квадрант 4: Контурный фильтр (Unsharp Masking сбалансированный)
        blurred = cv2.GaussianBlur(q2, (0, 0), sigmaX=1.8)
        q4 = cv2.addWeighted(q2, 1.45, blurred, -0.45, 0)

        # Сборка 2x2 с темными разделителями
        divider_thickness = 6
        divider_color = (25, 28, 32)

        # Telegram photo bounds & Telethon threshold: 2560px.
        # Ограничиваем общие размеры 2x2 коллажа в пределах 2048px (HD стандарт Telegram),
        # гарантируя, что Telethon никогда не запустит внутренний resize c progressive=True JPEG.
        MAX_COLLAGE_EDGE = 2048
        max_q_w = (MAX_COLLAGE_EDGE - divider_thickness) // 2
        max_q_h = (MAX_COLLAGE_EDGE - divider_thickness) // 2

        desired_w = min(target_quadrant_width, max_q_w)
        scale = min(desired_w / orig_w, max_q_h / orig_h)
        target_w = max(40, int(orig_w * scale))
        target_h = max(40, int(orig_h * scale))

        interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LANCZOS4
        q1_res = cv2.resize(q1, (target_w, target_h), interpolation=interp)
        q2_res = cv2.resize(q2, (target_w, target_h), interpolation=interp)
        q3_res = cv2.resize(q3, (target_w, target_h), interpolation=interp)
        q4_res = cv2.resize(q4, (target_w, target_h), interpolation=interp)

        q1_bgr = cv2.cvtColor(q1_res, cv2.COLOR_GRAY2BGR)
        q2_bgr = cv2.cvtColor(q2_res, cv2.COLOR_GRAY2BGR)
        q3_bgr = cv2.cvtColor(q3_res, cv2.COLOR_GRAY2BGR)
        q4_bgr = cv2.cvtColor(q4_res, cv2.COLOR_GRAY2BGR)

        divider_v = np.full((target_h, divider_thickness, 3), divider_color, dtype=np.uint8)
        top_row = np.hstack([q1_bgr, divider_v, q2_bgr])
        bot_row = np.hstack([q3_bgr, divider_v, q4_bgr])

        total_w = top_row.shape[1]
        divider_h = np.full((divider_thickness, total_w, 3), divider_color, dtype=np.uint8)
        collage_bgr = np.vstack([top_row, divider_h, bot_row])

        # Переход в Pillow для качественного нанесения UTF-8 HUD-плашек
        collage_rgb = cv2.cvtColor(collage_bgr, cv2.COLOR_BGR2RGB)
        pil_img = Image.fromarray(collage_rgb)

        margin_x = max(10, min(24, int(target_w * 0.03)))
        margin_y = max(10, min(24, int(target_h * 0.03)))
        max_badge_w = target_w - margin_x * 2

        draw_pill_badge(pil_img, "1. ОРИГИНАЛ (GRAYSCALE)", (margin_x, margin_y), tag_color=(180, 190, 205), font_size=22, max_badge_w=max_badge_w)
        draw_pill_badge(pil_img, "2. АДАПТИВНЫЙ КОНТРАСТ (CLAHE)", (target_w + divider_thickness + margin_x, margin_y), tag_color=(0, 215, 255), font_size=22, max_badge_w=max_badge_w)
        draw_pill_badge(pil_img, "3. НЕГАТИВ (РЕЗОРБЦИЯ & ТРЕЩИНЫ)", (margin_x, target_h + divider_thickness + margin_y), tag_color=(255, 90, 90), font_size=22, max_badge_w=max_badge_w)
        draw_pill_badge(pil_img, "4. КОНТУРНЫЙ ФИЛЬТР (PDL & ОБЛОМКИ)", (target_w + divider_thickness + margin_x, target_h + divider_thickness + margin_y), tag_color=(75, 225, 120), font_size=22, max_badge_w=max_badge_w)

        # Определение пути сохранения
        if not output_path:
            from media_tools import MEDIA_TEMP_DIR
            os.makedirs(MEDIA_TEMP_DIR, exist_ok=True)
            output_path = os.path.join(MEDIA_TEMP_DIR, f"visio_collage_{os.getpid()}_{uuid.uuid4().hex}.jpg")

        out_dir = os.path.dirname(output_path)
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        # Гарантированное сохранение стандартного baseline JPEG с принудительным сбросом буферов на диск (fsync)
        with open(output_path, "wb") as f:
            pil_img.save(f, format="JPEG", quality=95, progressive=False, optimize=False)
            f.flush()
            os.fsync(f.fileno())

        if not os.path.exists(output_path) or os.path.getsize(output_path) < 1024:
            logger.error("generate_visiodent_collage: результирующий файл пуст или не сохранен: %s", output_path)
            return None, None

        return output_path, pil_img.size
    except Exception as exc:
        logger.exception("Ошибка при генерации визиографического коллажа: %s", exc)
        return None, None
    finally:
        if pil_img is not None:
            try:
                pil_img.close()
            except Exception:
                pass


def is_periapical_xray_confirmed(vision_description: Any, user_text: str = "") -> bool:
    """
    Проверяет, является ли снимок прицельным визиографом (НЕ КТ, НЕ ОПТГ, НЕ цветным фото, НЕ мемом).
    1. Проверяет modality из vision metadata (PERIAPICAL_XRAY).
    2. Если metadata отсутствует: применяет строгий текстовый фоллбек отсечения.
    """
    if vision_description and hasattr(vision_description, "metadata") and isinstance(vision_description.metadata, dict):
        modality = vision_description.metadata.get("modality")
        if modality:
            return modality == "PERIAPICAL_XRAY"

    v_str = str(vision_description or "")
    from vision import classify_modality_fallback
    modality = classify_modality_fallback(v_str)
    if modality != "UNKNOWN":
        return modality == "PERIAPICAL_XRAY"

    return is_periapical_xray_heuristic(user_text, v_str)


_BENIGN_NON_PERIAPICAL_RE = re.compile(
    r"(?:рекоменд\w*|показ\w*|нужн\w*|необходим\w*|желательн\w*|бажан\w*|дополнительно\s+сделать|"
    r"для\s+уточнения\s+выполнить|выполнить|направить\s+на|стоит\s+(?:ли\s+)?(?:с?делать|выполнить)|после\s+проведения)\s+"
    r"(?:\w+\s+){0,2}(?:клкт|кт|оптг|томограмм\w*|панорамн\w*)|"
    r"панорамн\w*\s+(?:тен\w*|наложен\w*|артефакт\w*)",
    re.IGNORECASE | re.UNICODE,
)
_UI_INTERFACE_CONTEXT_RE = re.compile(
    r"(?:скриншот|экран|программ|окно|меню|браузер|приложени|кнопк)",
    re.IGNORECASE | re.UNICODE,
)


def is_periapical_xray_heuristic(text: str = "", vision_description: str = "") -> bool:
    """Быстрый эвристический чекер: относится ли снимок к прицельному радиовизиографу."""
    combined = f"{text or ''} {vision_description or ''}".lower()

    has_periapical = any(kw in combined for kw in PERIAPICAL_KEYWORDS)
    if not has_periapical:
        return False

    # Исключаем доброкачественные упоминания («рекомендуется КЛКТ», «панорамная тень»,
    # дентальный «интерфейс имплантата» вне контекста интерфейса программы/скриншота).
    sanitized = _BENIGN_NON_PERIAPICAL_RE.sub(" ", combined)
    has_ui_context = bool(_UI_INTERFACE_CONTEXT_RE.search(sanitized))

    # Жесткий фильтр исключений (граница слова для коротких стоп-слов вроде "кт")
    def _matches_stopword(stop: str) -> bool:
        if stop == "интерфейс" and not has_ui_context:
            return False
        if stop in _STOPWORD_BOUNDARY_TOKENS:
            return bool(re.search(rf"(?<!\w){re.escape(stop)}(?!\w)", sanitized, re.UNICODE))
        return stop in sanitized

    if any(_matches_stopword(stop) for stop in NON_PERIAPICAL_STOPWORDS):
        return False

    return True


def has_clinical_doubt_heuristic(text: str = "") -> bool:
    """Проверяет, содержит ли вопрос врача клинические сомнения или просьбу проверить снимок."""
    if not text:
        return False
    t_lower = text.lower()
    return any(trig in t_lower for trig in DOUBT_TRIGGERS)


def validate_visiodent_candidate(img_source: Union[str, bytes], user_text: str = "") -> Tuple[bool, str]:
    """
    Валидирует файл изображения перед ручным запуском /xray или кликом инлайн-кнопки.
    Отсекает цветные клинические фотографии, ОПТГ и явные запросы КТ.
    """
    try:
        t_low = (user_text or "").lower()
        if any(w in t_low for w in ["срез кт", "срез клкт", "аксиальный срез", "сагиттальный срез", "корональный срез", "это клкт", "это кт"]):
            return False, "Обнаружен срез КТ/КЛКТ. Фильтры 2х2 разработаны строго для прицельных визиограмм."

        img, dec_err = _decode_xray_image_safe(img_source)
        if dec_err or img is None:
            return False, dec_err or "Поврежденный графический файл"

        img_u8 = _normalize_xray_to_u8(img)
        if img_u8.ndim == 2:
            img_bgr = cv2.cvtColor(img_u8, cv2.COLOR_GRAY2BGR)
        elif img_u8.ndim == 3 and img_u8.shape[2] == 3:
            img_bgr = img_u8
        else:
            img_bgr = cv2.cvtColor(img_u8, cv2.COLOR_GRAY2BGR)

        h, w = img_bgr.shape[:2]
        aspect = max(w, h) / max(1, min(w, h))
        if aspect > 1.82:
            return False, f"Панорамный снимок (ОПТГ) или широкий скриншот (соотношение сторон {aspect:.2f} > 1.82)."

        b, g, r = cv2.split(img_bgr)
        diff = float(np.mean(np.abs(r.astype(int) - g.astype(int)) + np.abs(g.astype(int) - b.astype(int)) + np.abs(r.astype(int) - b.astype(int))) / 3.0)
        hsv = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2HSV)
        sat = hsv[:, :, 1]
        mean_sat = float(np.mean(sat))
        p75_sat = float(np.percentile(sat, 75))

        if diff > 18.0 or mean_sat > 45.0 or p75_sat > 55.0:
            return False, f"Цветное клиническое фото полости рта/зубов (различие RGB каналов {diff:.1f})."

        return True, "OK"
    except Exception as exc:
        logger.warning("validate_visiodent_candidate error: %s", exc)
        return False, f"Ошибка валидации изображения: {exc}"


def get_recommendation_text_for_quadrant(quad: int, focus: str = "") -> str:
    """Возвращает прикладное клиническое пояснение для рекомендованного квадранта."""
    f_low = (focus or "").lower()
    if quad == 4:
        return "Используйте Квадрант 4 (Контурная резкость) для детальной оценки краев объекта, границ отломка и просвета канала."
    elif quad == 3:
        return "Используйте Квадрант 3 (Негатив), где плотная кость темнеет, а очаги разрежения и трещины светятся яркими белыми контурами."
    else:
        if any(k in f_low for k in ["дентикл", "петрификат", "кальцификат", "кальцинат", "шарик", "пульполит", "облитерац"]):
            return "Используйте Квадрант 2 (CLAHE) для выявления дентиклей, петрификатов и микроструктуры пульпарной камеры."
        return "Используйте Квадрант 2 (CLAHE) для выравнивания локального контраста и четкой визуализации анатомии каналов."


async def analyze_xray_context_and_doubt_async(
    user_text: str = "",
    vision_description: Any = ""
) -> Dict[str, Any]:
    """
    Анализирует контекст запроса врача и описание снимка.
    Возвращает структурированный вердикт с фокусом внимания и рекомендованным квадрантом.
    Автомаршрутизирует подозрения на кальцификаты/дентикли пульпы в Квадрант 2 (CLAHE HD).
    """
    user_t = (user_text or "").strip()
    vis_desc = str(vision_description or "").strip()

    # 1. Проверяем наличие метаданных из модели зрения
    meta = getattr(vision_description, "metadata", {}) or {}
    if not isinstance(meta, dict):
        meta = {}

    modality = meta.get("modality")
    if modality:
        is_xray = (modality == "PERIAPICAL_XRAY")
    else:
        is_xray = is_periapical_xray_confirmed(vision_description, user_t)

    t_lower = user_t.lower()
    desc_lower = vis_desc.lower()
    combined_lower = f"{t_lower} {desc_lower}"

    denticle_kws = ["дентикл", "петрификат", "пульполит", "кальцификат", "кальцинат", "шарик", "шаровидн", "камень в пульп", "интрапульпарн", "облитерац"]
    is_user_denticle = any(k in t_lower for k in denticle_kws)

    raw_doubt = meta.get("has_clinical_doubt")
    if isinstance(raw_doubt, bool):
        explicit_doubt = raw_doubt
    elif isinstance(raw_doubt, str) and raw_doubt.strip().lower() in ("true", "1", "yes"):
        explicit_doubt = True
    elif isinstance(raw_doubt, str) and raw_doubt.strip().lower() in ("false", "0", "no"):
        explicit_doubt = False
    else:
        explicit_doubt = None

    # Определение целевого зуба:
    # 1. Приоритетно берем из мультимодальных метаданных Vision (Gemini Vision нативно извлекает FDI зуб)
    target_tooth = meta.get("target_tooth")
    if target_tooth:
        target_tooth = str(target_tooth).replace(".", "")
    else:
        # 2. Если в метаданных не указан, извлекаем FDI-нотацию (11-48, 51-85), исключая единицы измерения
        target_tooth = _extract_fdi_tooth_safe(combined_lower)

    # Доверяем явному VLM JSON has_clinical_doubt: никогда не перезаписываем явный False сканированием прозы.
    if explicit_doubt is False:
        has_doubt = False
    elif explicit_doubt is True:
        has_doubt = True
    else:
        has_doubt = has_clinical_doubt_heuristic(user_t) or is_user_denticle

    raw_quad = meta.get("recommended_quadrant")
    explicit_quad = (
        int(raw_quad)
        if not isinstance(raw_quad, bool) and str(raw_quad or "").strip() in ("2", "3", "4")
        else None
    )
    if explicit_quad is not None:
        rec_quad = explicit_quad
    elif is_user_denticle and explicit_doubt is not False:
        rec_quad = 2
    else:
        if any(k in t_lower for k in ["отломок", "обломок", "сломал", "сепарац", "ступен", "нависающ", "край"]):
            rec_quad = 4
        elif any(k in t_lower for k in ["периодонтит", "очаг", "кист", "разрежени", "трещин", "перелом", "зажив"]):
            rec_quad = 3
        else:
            rec_quad = 2

    focus = meta.get("doubt_subject")
    if not focus:
        if is_user_denticle and explicit_doubt is not False:
            focus = f"Зуб {target_tooth or ''}: ревизия пульпарной камеры (дентикли/петрификаты пульпы)".strip()
        elif rec_quad == 4 or any(k in t_lower for k in ["отломок", "обломок", "сепарац", "ступен"]):
            focus = f"Зуб {target_tooth or ''}: поиск отломка инструмента / дефектов канала".strip()
        elif rec_quad == 3 or any(k in t_lower for k in ["периодонтит", "очаг", "кист", "разрежени", "трещин"]):
            focus = f"Зуб {target_tooth or ''}: ревизия периапикальной зоны и плотности костной ткани".strip()
        else:
            focus = f"Зуб {target_tooth or ''}: рентгено-анатомический анализ корневых каналов".strip()

    rec_text = get_recommendation_text_for_quadrant(rec_quad, focus)

    result = {
        "is_periapical_xray": is_xray,
        "has_clinical_doubt": has_doubt,
        "should_generate_collage": is_xray,
        "target_tooth": target_tooth,
        "focus_area": focus,
        "recommended_quadrant": rec_quad,
        "recommendation_text": rec_text
    }

    return result


def format_xray_collage_caption(analysis: Dict[str, Any]) -> str:
    """Формирует профессиональную медицинскую подпись под 2x2 HD коллажем."""
    focus = analysis.get("focus_area") or "Комплексный рентгенологический аудит"
    rec_quad = analysis.get("recommended_quadrant", 2)
    rec_text = analysis.get("recommendation_text") or "Сверьтесь с квадрантами 2 и 4 для уточнения диагноза."

    quad_names = {
        1: "Квадрант 1 (Оригинал)",
        2: "Квадрант 2 (Адаптивный контраст CLAHE)",
        3: "Квадрант 3 (Негатив / Инверсия)",
        4: "Квадрант 4 (Контурный фильтр / Шарп)"
    }
    target_q_name = quad_names.get(rec_quad, f"Квадрант {rec_quad}")

    # Устраняем тавтологичный зачин "обратите внимание на Квадрант X — Используйте Квадрант X"
    rec_body = rec_text
    match = re.match(r"^Используйте\s+Квадрант\s+\d+\s*(?:\([^)]*\))?\s*(?:—|-)?\s*(.*)$", rec_text, re.IGNORECASE)
    if match and match.group(1):
        rec_body = match.group(1).strip()
        rec_body = rec_body[0].upper() + rec_body[1:]

    caption = (
        "🔬 <b>Рентген-фильтры 2х2 HD (Визиограф)</b>\n\n"
        f"🎯 <b>Фокус внимания:</b> {html.escape(str(focus))}\n"
        f"💡 <b>Рекомендация:</b> обратите внимание на <b>{html.escape(str(target_q_name))}</b> — {html.escape(str(rec_body))}\n\n"
        "<i>Сетка: 1 — Исходный | 2 — CLAHE | 3 — Негатив | 4 — Контурный шарп</i>"
    )
    return caption


async def send_visiodent_collage_safe(
    bot_client: Any,
    chat_id: Any,
    collage_path: str,
    caption: str = "",
    reply_to: Optional[int] = None,
    parse_mode: str = "html",
    timeout: float = 35.0,
    logger: Optional[logging.Logger] = None,
) -> bool:
    """
    100% надежная отправка 2х2 HD рентген-коллажа в Telegram.

    Гарантии:
    1. Предварительная валидация: файл существует, ненулевой размер (>1024 байт), валидный заголовок JPEG.
    2. Первичная отправка как фото (force_document=False) через tg_safety с дедлайном.
    3. Автоматический fallback: при ошибке 'Failure while processing image' / IMAGE_PROCESS_FAILED
       или любой ошибке декодера Telegram — автоматическая повторная отправка с force_document=True.
    4. Защита дескрипторов и ресурсов.
    """
    log = logger or logging.getLogger("visiodent_enhancer")

    if not collage_path or not os.path.exists(collage_path):
        log.error("send_visiodent_collage_safe: файл коллажа не существует: %s", collage_path)
        return False

    try:
        f_size = os.path.getsize(collage_path)
        if f_size < 1024:
            log.error("send_visiodent_collage_safe: файл коллажа пуст или поврежден (%d байт): %s", f_size, collage_path)
            return False
    except OSError as err:
        log.error("send_visiodent_collage_safe: ошибка доступа к файлу %s: %s", collage_path, err)
        return False

    try:
        with Image.open(collage_path) as test_img:
            test_img.verify()
    except Exception as img_err:
        log.error("send_visiodent_collage_safe: Pillow verify failed для %s: %s", collage_path, img_err)
        return False

    import tg_safety

    # Попытка 1: Отправка как фото
    outcome = await tg_safety.send_file(
        bot_client,
        chat_id,
        collage_path,
        caption=caption,
        reply_to=reply_to,
        parse_mode=parse_mode,
        force_document=False,
        timeout=timeout,
        op="send_file:visiodent_collage_photo",
        logger=log,
    )
    if outcome.ok:
        return True

    err_str = str(outcome.error or "")
    err_name = type(outcome.error).__name__ if outcome.error else ""
    err_check = f"{err_name} {err_str}".lower()
    is_image_decode_err = any(
        tok in err_check
        for tok in (
            "image_process_failed",
            "imageprocessfailed",
            "failure while processing image",
            "photo_invalid",
            "photoinvaliddimensions",
            "photo_ext_invalid",
            "photo_save_file_invalid",
            "media_invalid",
            "mediainvalid",
        )
    )
    if not is_image_decode_err:
        log.error(
            "send_visiodent_collage_safe: отправка как фото не удалась (не ошибка декодирования, err=%s: %s); fallback force_document пропущен для chat_id=%s",
            err_name, err_str, chat_id,
        )
        return False
    log.warning(
        "send_visiodent_collage_safe: ошибка декодирования фото (err=%s: %s), запускаем fallback force_document=True для chat_id=%s",
        err_name, err_str, chat_id
    )

    # Попытка 2 (Fallback): Отправка как документ (гарантированный обход IMAGE_PROCESS_FAILED)
    fallback_outcome = await tg_safety.send_file(
        bot_client,
        chat_id,
        collage_path,
        caption=caption,
        reply_to=reply_to,
        parse_mode=parse_mode,
        force_document=True,
        timeout=timeout,
        op="send_file:visiodent_collage_document_fallback",
        logger=log,
    )
    if fallback_outcome.ok:
        log.info("send_visiodent_collage_safe: fallback force_document=True успешно доставлен в chat_id=%s", chat_id)
        return True

    log.error(
        "send_visiodent_collage_safe: критическая ошибка отправки даже через document для chat_id=%s: %s",
        chat_id, fallback_outcome.error
    )
    return False
