# -*- coding: utf-8 -*-
"""
clinical_anatomy_guard.py — Защитный модуль анатомических инвариантов и ориентации корней зубов (FDI 11–48).

Назначение:
Детерминированное предотвращение клинических галлюцинаций в генерациях LLM и Vision-моделей:
1. Запрет «небного корня» (palatal root), «небного канала» и «небной поверхности/стенки»
   для зубов нижней челюсти (Mandible: 31–48, 71–85). На нижней челюсти нет нёба!
   Корни нижних моляров: медиальный (MB, ML, MM) и дистальный (D, DB, DL) + Radix Entomolaris/Paramolaris.
   Поверхность: строго ЯЗЫЧНАЯ (lingual).
2. Запрет «язычного корня» (lingual root), «язычного канала» и «язычной поверхности/стенки»
   для зубов верхней челюсти (Maxilla: 11–28, 51–65).
   Корни верхних моляров: мезиально-щечный (MB), дистально-щечный (DB) и НЕБНЫЙ (P).
   Поверхность: строго НЕБНАЯ (palatal).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional, List, Tuple, Dict, Set


@dataclass(frozen=True)
class ToothAnatomyInvariant:
    """Анатомический паспорт зуба по международной двухцифровой системе FDI (ISO 3950)."""
    fdi: int
    name_ru: str
    jaw: str  # "maxilla" (верхняя челюсть) | "mandible" (нижняя челюсть)
    quadrant: int  # 1..4 (постоянные), 5..8 (временные)
    side: str  # "right" | "left" (сторона пациента)
    group: str  # "molar" | "premolar" | "canine" | "incisor"
    permissible_roots: tuple[str, ...]
    permissible_canals: tuple[str, ...]
    permissible_surfaces: tuple[str, ...]


def _build_fdi_invariants() -> Dict[int, ToothAnatomyInvariant]:
    """Строит полную карту анатомических инвариантов постоянных (11–48) и временных (51–85) зубов."""
    invariants: Dict[int, ToothAnatomyInvariant] = {}
    
    # ── Квадрант 1: Верхний правый (18–11) ── Maxilla
    # ── Квадрант 2: Верхний левый (21–28) ── Maxilla
    for fdi in range(11, 29):
        if fdi in (19, 20):
            continue
        quadrant = 1 if fdi <= 18 else 2
        side = "right" if quadrant == 1 else "left"
        tooth_pos = fdi % 10
        
        if tooth_pos in (6, 7, 8):
            group = "molar"
            name_ru = f"Верхний {'правый' if quadrant == 1 else 'левый'} {tooth_pos-5}-й моляр ({fdi})"
            roots = ("мезиально-щечный (MB)", "дистально-щечный (DB)", "небный (P)")
            canals = ("MB1", "MB2", "DB", "P (небный)")
            surfaces = ("вестибулярная (щечная)", "небная (palatal)", "окклюзионная", "мезиальная", "дистальная")
        elif tooth_pos in (4, 5):
            group = "premolar"
            name_ru = f"Верхний {'правый' if quadrant == 1 else 'левый'} {tooth_pos-3}-й премоляр ({fdi})"
            roots = ("щечный (B)", "небный (P)") if tooth_pos == 4 else ("одиночный корень", "щечный", "небный")
            canals = ("щечный", "небный")
            surfaces = ("вестибулярная (щечная)", "небная (palatal)", "окклюзионная", "мезиальная", "дистальная")
        elif tooth_pos == 3:
            group = "canine"
            name_ru = f"Верхний {'правый' if quadrant == 1 else 'левый'} клык ({fdi})"
            roots = ("одиночный массивный корень",)
            canals = ("1 канал",)
            surfaces = ("вестибулярная (губная)", "небная (palatal)", "режущий край", "мезиальная", "дистальная")
        else:  # 1, 2
            group = "incisor"
            name_ru = f"Верхний {'правый' if quadrant == 1 else 'левый'} {'центральный' if tooth_pos == 1 else 'латеральный'} резец ({fdi})"
            roots = ("1 корень",)
            canals = ("1 канал",)
            surfaces = ("вестибулярная (губная)", "небная (palatal)", "режущий край", "мезиальная", "дистальная")
            
        invariants[fdi] = ToothAnatomyInvariant(
            fdi=fdi,
            name_ru=name_ru,
            jaw="maxilla",
            quadrant=quadrant,
            side=side,
            group=group,
            permissible_roots=roots,
            permissible_canals=canals,
            permissible_surfaces=surfaces,
        )

    # ── Квадрант 3: Нижний левый (31–38) ── Mandible
    # ── Квадрант 4: Нижний правый (41–48) ── Mandible
    for fdi in range(31, 49):
        if fdi in (39, 40):
            continue
        quadrant = 3 if fdi <= 38 else 4
        side = "left" if quadrant == 3 else "right"
        tooth_pos = fdi % 10
        
        if tooth_pos in (6, 7, 8):
            group = "molar"
            name_ru = f"Нижний {'левый' if quadrant == 3 else 'правый'} {tooth_pos-5}-й моляр ({fdi})"
            roots = (
                "медиальный (мезиальный / M)",
                "дистальный (D)",
                "Radix Entomolaris (доп. дистолингвальный)",
                "Radix Paramolaris (доп. мезиобуккальный)"
            )
            canals = (
                "MB (медиально-щечный)",
                "ML (медиально-язычный)",
                "MM (средний мезиальный)",
                "D (дистальный)",
                "DB (дистально-щечный)",
                "DL (дистально-язычный)"
            )
            surfaces = ("вестибулярная (щечная)", "язычная (lingual)", "окклюзионная", "мезиальная", "дистальная")
        elif tooth_pos in (4, 5):
            group = "premolar"
            name_ru = f"Нижний {'левый' if quadrant == 3 else 'правый'} {tooth_pos-3}-й премоляр ({fdi})"
            roots = ("1 корень", "щечная и язычная верхушки")
            canals = ("1-2 канала (щечный, язычный)",)
            surfaces = ("вестибулярная (щечная)", "язычная (lingual)", "окклюзионная", "мезиальная", "дистальная")
        elif tooth_pos == 3:
            group = "canine"
            name_ru = f"Нижний {'левый' if quadrant == 3 else 'правый'} клык ({fdi})"
            roots = ("1 корень",)
            canals = ("1-2 канала (губной, язычный)",)
            surfaces = ("вестибулярная (губная)", "язычная (lingual)", "режущий край", "мезиальная", "дистальная")
        else:  # 1, 2
            group = "incisor"
            name_ru = f"Нижний {'левый' if quadrant == 3 else 'правый'} {'центральный' if tooth_pos == 1 else 'латеральный'} резец ({fdi})"
            roots = ("1 корень (плоский)",)
            canals = ("1-2 канала (губной, язычный)",)
            surfaces = ("вестибулярная (губная)", "язычная (lingual)", "режущий край", "мезиальная", "дистальная")
            
        invariants[fdi] = ToothAnatomyInvariant(
            fdi=fdi,
            name_ru=name_ru,
            jaw="mandible",
            quadrant=quadrant,
            side=side,
            group=group,
            permissible_roots=roots,
            permissible_canals=canals,
            permissible_surfaces=surfaces,
        )

    # ── Временные (молочные) зубы 51–85 ──
    for fdi in range(51, 86):
        quad = fdi // 10
        pos = fdi % 10
        if quad in (5, 6, 7, 8) and 1 <= pos <= 5:
            jaw = "maxilla" if quad in (5, 6) else "mandible"
            side = "right" if quad in (5, 8) else "left"
            group = "incisor" if pos in (1, 2) else ("canine" if pos == 3 else "molar")
            surfaces = (
                ("вестибулярная", "небная", "окклюзионная/режущий", "контактные")
                if jaw == "maxilla"
                else ("вестибулярная", "язычная", "окклюзионная/режущий", "контактные")
            )
            invariants[fdi] = ToothAnatomyInvariant(
                fdi=fdi,
                name_ru=f"Временный зуб {fdi}",
                jaw=jaw,
                quadrant=quad,
                side=side,
                group=group,
                permissible_roots=(),
                permissible_canals=(),
                permissible_surfaces=surfaces,
            )
            
    return invariants


FDI_ANATOMY_INVARIANTS: Dict[int, ToothAnatomyInvariant] = _build_fdi_invariants()


# ── Регулярные выражения для топографической и корневой защиты ──

_NON_FDI_TAIL_RE = (
    r'(?!\s*(?:[-–—]\s*\d+(?:[.,]\d+)?\s*(?:мм|mm|см|cm|мкм|µm|um|мл|ml|мг|mg|мкг|mcg|кг|kg|%|°|н[·\s]*см|ncm|бар|bar|атм|atm|с\b|сек|мин|хв|ч\b|год|лет|рок))'
    r'|\s*(?:мм|mm|см|cm|мкм|µm|um|мл|ml|мг|mg|мкг|mcg|кг|kg|л\b|%|°|н[·\s]*см|ncm|бар|bar|атм|atm|мвт|mw|вт|гц|кгц|khz|hz|кв\b|kv\b|мка\b|ма\b|ma\b|нм\b|nm\b|ед\b|x\b|х\b|×|лет\w*|-летн\w*|год\w*|годика|рок\w*|рік|міс\w*|мес\w*|тиж\w*|нед\w*|мин|хв|сек|час|ч\b|руб|\$|€|:\d'
    r'|г\b|гр\b|грамм\w*|случа\w*|випадк\w*|пациент\w*|пацієнт\w*|раз\b|дн\w*|единиц\w*|одиниц\w*|балл\w*|бал\w*|точ\w*|канал\w*|процент\w*|відсотк\w*))'
)

_FDI_EXTRACT_RE = re.compile(
    r'(?:'
    r'(?:\b(?:зуб[а-яёіїєґ]*|fdi|tooth|област[ьи]|сегмент[а-яёіїєґ]*)\s*#?\s*)([1-4][.,\-]?[1-8]|[5-8][.,\-]?[1-5])\b'
    r'|'
    r'\b([1-4][.,\-][1-8]|[5-8][.,\-][1-5]|[1-4][1-8]|[5-8][1-5])\s*(?:зуб[а-яёіїєґ]*|fdi|tooth)\b'
    r'|'
    r'(?<![\d.])\b([1-4][.][1-8]|[5-8][.][1-5])\b(?![\d.])' + _NON_FDI_TAIL_RE +
    r'|'
    r'(?<![\d,])\b([1-4][,][1-8]|[5-8][,][1-5])\b(?![\d,])' + _NON_FDI_TAIL_RE +
    r'|'
    r'\b(?:в|на|к|для|у)\s+([1-4][\-][1-8]|[5-8][\-][1-5])\b' + _NON_FDI_TAIL_RE +
    r'|'
    r'\b(?:в|на|к|для|у)\s+([1-4][1-8]|[5-8][1-5])\b' + _NON_FDI_TAIL_RE +
    r')',
    re.IGNORECASE
)

# Запрещенные корни/каналы для НИЖНЕЙ челюсти (Mandible: 31-48, 71-85)
# На нижней челюсти НЕТ небного (palatal) корня, канала или стенки/поверхности
_MANDIBLE_FORBIDDEN_ROOT_RE = re.compile(
    r'\b(?:'
    r'(?:н[её]бн\w*|палатинальн\w*|піднебінн\w*|palat\w*)\s+'
    r'(?:кор[еинiі]\w*|канал\w*|root\w*|canal\w*)'
    r'|'
    r'(?:кор[еинiі]\w*|канал\w*|root\w*|canal\w*)\s+'
    r'(?:н[её]бн\w*|палатинальн\w*|піднебінн\w*|palat\w*)'
    r'|'
    r'radix\s+palatinal\w*'
    r')\b',
    re.IGNORECASE
)

_MANDIBLE_FORBIDDEN_SURFACE_RE = re.compile(
    r'\b(?:'
    r'(?:н[её]бн\w*|палатинальн\w*|піднебінн\w*|palat\w*)\s+'
    r'(?:поверхн\w*|ст[еі]нк\w*|сторон\w*|кра[ея]\w*|wall\w*|surface\w*|side\w*)'
    r'|'
    r'(?:поверхн\w*|ст[еі]нк\w*|сторон\w*|кра[ея]\w*|wall\w*|surface\w*|side\w*)\s+'
    r'(?:н[её]бн\w*|палатинальн\w*|піднебінн\w*|palat\w*)'
    r')\b',
    re.IGNORECASE
)

# Запрещенные корни/каналы для ВЕРХНЕЙ челюсти (Maxilla: 11-28, 51-65)
# На верхней челюсти НЕТ язычного (lingual) корня, канала или стенки/поверхности
_MAXILLA_FORBIDDEN_ROOT_RE = re.compile(
    r'\b(?:'
    r'(?:язычн\w*|л[иі]нгвальн\w*|язиков\w*|lingual)\s+'
    r'(?:кор[еинiі]\w*|канал\w*|root\w*|canal\w*)'
    r'|'
    r'(?:кор[еинiі]\w*|канал\w*|root\w*|canal\w*)\s+'
    r'(?:язычн\w*|л[иі]нгвальн\w*|язиков\w*|lingual)'
    r'|'
    r'radix\s+lingual\w*'
    r')\b',
    re.IGNORECASE
)

_MAXILLA_FORBIDDEN_SURFACE_RE = re.compile(
    r'\b(?:'
    r'(?:язычн\w*|л[иі]нгвальн\w*|язиков\w*|lingual)\s+'
    r'(?:поверхн\w*|ст[еі]нк\w*|сторон\w*|кра[ея]\w*|wall\w*|surface\w*|side\w*)'
    r'|'
    r'(?:поверхн\w*|ст[еі]нк\w*|сторон\w*|кра[ея]\w*|wall\w*|surface\w*|side\w*)\s+'
    r'(?:язычн\w*|л[иі]нгвальн\w*|язиков\w*|lingual)'
    r')\b',
    re.IGNORECASE
)

# Паттерн строгого онтологического отрицания / опровержения (например, "у 36 нет небного корня")
_NEGATION_RE = re.compile(
    r'\b(?:'
    r'не\s+имеет|не\s+має|нет|немає?|отсутствует|не\s+бывает|не\s+буває|'
    r'не\s+может\s+быть|не\s+може\s+бути|исключен[оа]?|виключен[оа]?|'
    r'в\s+отличие\s+от|на\s+відміну\s+від|не\s+путать\s+с|не\s+плутати\s+з|'
    r'не\s+является|не\s+є|ошибочно\s+называть|помилково\s+називати|'
    r'не\s+существует|не\s+існує|відсутн[іійяє]'
    r')\b',
    re.IGNORECASE
)

_CLAUSE_SPLIT_RE = re.compile(r'(?:[.!?;\n]|,\s*(?:зато|но|однако|а|але|проте|зате)\b|\s—\s)', re.IGNORECASE)

# Исключение для донорских трансплантатов/лоскутов/защитных пластинок с твёрдого нёба
# при лечении рецессий или аугментации на нижней челюсти (например, "ССТ для 3.6 с нёбной поверхности").
_PALATAL_DONOR_EXEMPTION_RE = re.compile(
    r'(?i)(?:\b(?:сст|стт|сдт|fgg|ctg|трансплантат\w*|лоскут\w*|донор\w*|пластинк\w*)\b'
    r'|тв[её]рд\w*\s+н[её]б\w*'
    r'|(?:соединительнотканн\w*|деснев\w*|слизист\w*|аутогенн\w*)\s+материал\w*'
    r'|забор\w*\s+(?:с|со)\s+н[её]б\w*'
    r'|н[её]бн\w*\s+(?:донорск\w*|зон\w*))'
)

_LOWER_JAW_MENTION_RE = re.compile(
    r'\b(?:нижн(?:ей|юю|яя|их|ие|ем|его|им|ими|ий)?\s+(?:челюст\w*|моляр\w*|премоляр\w*|зуб\w*|резц\w*|клык\w*|антагонист\w*|ряд\w*|дуг\w*)|снизу|mandib\w*)\b',
    re.IGNORECASE,
)
_UPPER_JAW_MENTION_RE = re.compile(
    r'\b(?:верхн(?:ей|юю|яя|их|ие|ем|его|им|ими|ий)?\s+(?:челюст\w*|моляр\w*|премоляр\w*|зуб\w*|резц\w*|клык\w*|антагонист\w*|ряд\w*|дуг\w*)|сверху|maxill\w*)\b',
    re.IGNORECASE,
)
_MB2_TOKEN_RE = re.compile(r'\b(?:mb|мв)-?2\b', re.IGNORECASE)

_GENERAL_ANATOMY_RULE_RE = re.compile(
    r'(?i)\b(?:только|лишь|лише|тільки|исключительно|виключно|бывает|бывают|буває|бувають|встречается|зустрічається|характерн\w*)\b[^.!?;]{0,40}\b(?:верхн|нижн|maxill|mandib)\w*'
)


def _is_palatal_donor_context(text: str, start_pos: int, end_pos: int) -> bool:
    """True, если в том же предложении речь о донорском трансплантате/лоскуте/пластинке с нёба."""
    sent_start = max(
        text.rfind(".", 0, start_pos),
        text.rfind("!", 0, start_pos),
        text.rfind("?", 0, start_pos),
        text.rfind(";", 0, start_pos),
        text.rfind("\n", 0, start_pos),
    ) + 1
    end_cands = [i for i in (text.find(".", end_pos), text.find("!", end_pos), text.find("?", end_pos), text.find(";", end_pos), text.find("\n", end_pos)) if i != -1]
    sent_end = min(end_cands) if end_cands else len(text)
    sentence = text[sent_start:sent_end]
    return bool(_PALATAL_DONOR_EXEMPTION_RE.search(sentence))


def _is_negated_match(text: str, start_pos: int, end_pos: int, window: int = 50) -> bool:
    """Проверяет, окружено ли вхождение отрицанием внутри той же клаузы (например, 'нет небного корня', 'а не небная сторона')."""
    raw_prefix = text[max(0, start_pos - window):start_pos]
    raw_suffix = text[end_pos:min(len(text), end_pos + window)]
    if re.search(r'(?i)(?:^|[\s,(—–-])не\s+$', raw_prefix):
        return True
    prefix_parts = _CLAUSE_SPLIT_RE.split(raw_prefix)
    prefix = prefix_parts[-1] if prefix_parts else raw_prefix
    suffix_parts = _CLAUSE_SPLIT_RE.split(raw_suffix)
    suffix = suffix_parts[0] if suffix_parts else raw_suffix
    return bool(_NEGATION_RE.search(prefix) or _NEGATION_RE.search(suffix))


def extract_fdi_teeth_from_text(text: str) -> List[int]:
    """Извлекает все упомянутые номера зубов по FDI (11-48, 51-85)."""
    if not text:
        return []
    clean_str = text.strip()
    digits_only = clean_str.replace(".", "").replace(",", "").replace("-", "").replace("#", "").strip()
    if digits_only.isdigit():
        val = int(digits_only)
        if val in FDI_ANATOMY_INVARIANTS:
            return [val]

    teeth: List[int] = []
    seen: Set[int] = set()
    for m in _FDI_EXTRACT_RE.finditer(text):
        # Пропускаем значения pH (напр. "pH 6.5", "pH ≈ 5.5") и коэффициенты увеличения ("1.6x", "1.6×")
        # на голых ветвях (группы 3 и 4 без явного маркера "зуб/fdi").
        if m.group(3) or m.group(4):
            prefix_ctx = text[max(0, m.start() - 10):m.start()]
            if re.search(r'(?i)\bph\s*[:=≈~<>≤≥]?\s*$', prefix_ctx):
                continue
            suffix_ctx = text[m.end():m.end() + 4]
            if re.match(r'(?i)^\s*[xх×]\b|^[xх×]', suffix_ctx):
                continue
        for group in m.groups():
            if not group:
                continue
            clean = group.replace(".", "").replace(",", "").replace("-", "").strip()
            if clean.isdigit():
                val = int(clean)
                if val in FDI_ANATOMY_INVARIANTS and val not in seen:
                    seen.add(val)
                    teeth.append(val)
    return teeth


def parse_tooth_identifier(tooth_input: Optional[object]) -> Optional[int]:
    """Безопасно преобразует аргумент (int, str) в номер зуба FDI."""
    if tooth_input is None:
        return None
    if isinstance(tooth_input, int) and tooth_input in FDI_ANATOMY_INVARIANTS:
        return tooth_input
    extracted = extract_fdi_teeth_from_text(str(tooth_input))
    return extracted[0] if extracted else None


def is_mandibular_tooth(fdi: int) -> bool:
    """Проверяет, относится ли зуб к нижней челюсти (Mandible: 31–48, 71–85)."""
    inv = FDI_ANATOMY_INVARIANTS.get(fdi)
    return inv.jaw == "mandible" if inv else False


def is_maxillary_tooth(fdi: int) -> bool:
    """Проверяет, относится ли зуб к верхней челюсти (Maxilla: 11–28, 51–65)."""
    inv = FDI_ANATOMY_INVARIANTS.get(fdi)
    return inv.jaw == "maxilla" if inv else False


def get_tooth_invariants(fdi: int) -> Optional[ToothAnatomyInvariant]:
    """Возвращает анатомический инвариант зуба по номеру FDI (11–48, 51–85)."""
    return FDI_ANATOMY_INVARIANTS.get(fdi)


def verify_and_guard_anatomy(
    text: str,
    tooth_fdi: Optional[int] = None,
    context: Optional[str] = None
) -> Tuple[bool, List[str]]:
    """
    Проверяет текст на анатомические галлюцинации корней и поверхностей по системе FDI.
    
    Аргументы:
      text: Текст для валидации (черновик ответа, описание снимка, реплика).
      tooth_fdi: Опциональный конкретный номер зуба FDI (11–48). Если None, парсится из text/context.
      context: Опциональный контекст беседы/снимка для резолва целевого зуба.
      
    Возвращает:
      (is_valid: bool, violations: list[str])
      is_valid == True, если анатомических нарушений нет.
      is_valid == False, если обнаружены грубые ошибки (например, небный корень у зуба 36).
    """
    if not text or not text.strip():
        return True, []
        
    violations: List[str] = []
    
    # 1. Определяем целевые зубы для анализа
    target_teeth: List[int] = []
    resolved_fdi = parse_tooth_identifier(tooth_fdi)
    if resolved_fdi:
        target_teeth.append(resolved_fdi)
    else:
        text_teeth = extract_fdi_teeth_from_text(text)
        if text_teeth:
            target_teeth.extend(text_teeth)
        elif context:
            ctx_teeth = extract_fdi_teeth_from_text(context)
            if ctx_teeth:
                target_teeth.extend(ctx_teeth)
                
    _opposing_arch_ctx_re = re.compile(
        r'(?i)(?:контакт\w*|смыкан\w*|окклюзи\w*|оклюзі\w*|антагонист\w*|антагоніст\w*|прикус\w*|'
        r'змикан\w*|в\s+отношении|с\s+зубами|противоположн\w*)\s+(?:с|со|к|з|із)?\s*$'
    )

    def _has_non_occlusal_jaw(seg_text: str, jaw_rx: re.Pattern) -> bool:
        for jm in jaw_rx.finditer(seg_text):
            prefix = seg_text[max(0, jm.start() - 35):jm.start()]
            if _opposing_arch_ctx_re.search(prefix):
                continue
            return True
        return False

    # 2. Проверяем общие упоминания челюстей в тексте, если точный номер не найден
    mentions_lower_jaw = _has_non_occlusal_jaw(text, _LOWER_JAW_MENTION_RE)
    mentions_upper_jaw = _has_non_occlusal_jaw(text, _UPPER_JAW_MENTION_RE)

    if not target_teeth:
        if mentions_lower_jaw and not mentions_upper_jaw:
            target_teeth.append(36)  # Репрезентативный моляр нижней челюсти
        elif mentions_upper_jaw and not mentions_lower_jaw:
            target_teeth.append(16)  # Репрезентативный моляр верхней челюсти

    # 3. Валидация по целевым зубам (с контекстной изоляцией предложений, если в тексте обе челюсти)
    _opposing_unit_tail_re = re.compile(
        r'^\s*(?:мм|mm|дней|дн\w*|мин|хв|лет\w*|-летн\w*|год\w*|мл|ml|мг|mg|см|cm|мкм|µm|um|атм|atm|гц|кгц|khz|hz|кв\b|kv\b|мка\b|ма\b|ma\b|нм\b|nm\b|л\b|ед\b|x\b|х\b|×|нед\w*|тиж\w*|мес\w*|міс\w*|час\w*|рок\w*|%)',
        re.IGNORECASE,
    )

    def _has_opposing_tooth_near(seg_text: str, pos: int, expected_jaw: str, end_pos: Optional[int] = None) -> bool:
        win_before = seg_text[max(0, pos - 22):pos]
        win_after = seg_text[end_pos:min(len(seg_text), end_pos + 24)] if end_pos is not None else ""
        # Поддержка точечной нотации FDI (2.6, 3.6) и слитной (26, 36) без ложных срабатываний на десятичные размеры (12.5, 2.6 мм)
        for _tm in re.finditer(r'(?<!\d)(?<!\d[.,])([1-4]\.?[1-8]|[5-8]\.?[1-5])\b(?!(?:[.,]\d|\d))', win_before):
            if _opposing_unit_tail_re.search(win_before[_tm.end():]):
                continue
            _inv = FDI_ANATOMY_INVARIANTS.get(int(_tm.group(1).replace(".", "")))
            if _inv and _inv.jaw != expected_jaw:
                return True
        if win_after:
            _am = re.match(
                r'(?i)^\s*(?:(?:в|у|на)\s+)?(?:зуб[а-яёіїєґ]*|резц[а-яё]*|клык[а-яё]*|премоляр[а-яё]*|моляр[а-яё]*|коронк[а-яё]*|имплант[а-яё]*|опор[а-яё]*)\s*([1-4]\.?[1-8]|[5-8]\.?[1-5])\b(?!(?:[.,]\d|\d))',
                win_after,
            )
            if _am and not _opposing_unit_tail_re.search(win_after[_am.end():]):
                _inv = FDI_ANATOMY_INVARIANTS.get(int(_am.group(1).replace(".", "")))
                if _inv and _inv.jaw != expected_jaw:
                    return True
        return False

    def _has_opposing_jaw_rule_near(seg_text: str, end_pos: int, expected_jaw: str) -> bool:
        tail = seg_text[end_pos:min(len(seg_text), end_pos + 60)]
        if re.search(r'(?i)^\s*(?:—|–|-|,|\s)*(?:бывает|бывают|встречается|буває|зустрічається|есть|находится|расположен\w*)?\s*(?:только|лишь|тільки|лише|исключительно|виключно)\s+(?:на|у|в)\s+', tail):
            if expected_jaw == "mandible" and _UPPER_JAW_MENTION_RE.search(tail):
                return True
            if expected_jaw == "maxilla" and _LOWER_JAW_MENTION_RE.search(tail):
                return True
        return False

    def _check_segment(seg_text: str, seg_teeth: List[int]) -> None:
        for fdi in seg_teeth:
            inv = FDI_ANATOMY_INVARIANTS.get(fdi)
            if not inv:
                continue

            mb2_forbidden = (
                (bool(inv.permissible_canals) and "MB2" not in inv.permissible_canals)
                or (not inv.permissible_canals and inv.jaw == "mandible")
            )
            if mb2_forbidden:
                for m in _MB2_TOKEN_RE.finditer(seg_text):
                    if re.search(r'(?i)\b(?:аналог\w*|эквивалент\w*|соответств\w*)\s+$', seg_text[max(0, m.start() - 20):m.start()]):
                        continue
                    if _has_opposing_tooth_near(seg_text, m.start(), inv.jaw, m.end()):
                        continue
                    if _has_opposing_jaw_rule_near(seg_text, m.end(), inv.jaw):
                        continue
                    if not _is_negated_match(seg_text, m.start(), m.end()):
                        matched_term = m.group(0).strip()
                        ctx_win = seg_text[max(0, m.start() - 30):min(len(seg_text), m.end() + 30)].replace("\n", " ")
                        if inv.jaw == "mandible":
                            hint = "У нижних моляров второй мезиальный канал — MM (средний мезиальный), а не MB2."
                        else:
                            allowed = ", ".join(inv.permissible_canals)
                            hint = f"Канал MB2 характерен для верхних моляров (16–18, 26–28). Допустимые каналы: {allowed}."
                        violations.append(
                            f"Зуб {fdi} ({inv.name_ru}): анатомическая ошибка '{matched_term}' [фрагмент: {ctx_win}]. {hint}"
                        )

            if inv.jaw == "mandible":
                for m in _MANDIBLE_FORBIDDEN_ROOT_RE.finditer(seg_text):
                    if _has_opposing_tooth_near(seg_text, m.start(), "mandible", m.end()):
                        continue
                    if _has_opposing_jaw_rule_near(seg_text, m.end(), "mandible"):
                        continue
                    if not _is_negated_match(seg_text, m.start(), m.end()):
                        matched_term = m.group(0).strip()
                        ctx_win = seg_text[max(0, m.start() - 30):min(len(seg_text), m.end() + 30)].replace("\n", " ")
                        violations.append(
                            f"Зуб {fdi} ({inv.name_ru}): анатомическая галлюцинация '{matched_term}' [фрагмент: {ctx_win}]. "
                            f"У зубов нижней челюсти (31-48, 71-85) НЕ БЫВАЕТ небных корней/каналов! "
                            f"Корни нижних моляров: медиальный (MB, ML), дистальный (D, DB, DL), либо Radix Entomolaris/Paramolaris."
                        )
                for m in _MANDIBLE_FORBIDDEN_SURFACE_RE.finditer(seg_text):
                    if _has_opposing_tooth_near(seg_text, m.start(), "mandible", m.end()):
                        continue
                    if _has_opposing_jaw_rule_near(seg_text, m.end(), "mandible"):
                        continue
                    if _is_palatal_donor_context(seg_text, m.start(), m.end()):
                        continue
                    if not _is_negated_match(seg_text, m.start(), m.end()):
                        matched_term = m.group(0).strip()
                        violations.append(
                            f"Зуб {fdi} ({inv.name_ru}): анатомическая галлюцинация '{matched_term}'. "
                            f"У зубов нижней челюсти поверхность ЯЗЫЧНАЯ (lingual), а не нёбная (palatal)."
                        )

            elif inv.jaw == "maxilla":
                for m in _MAXILLA_FORBIDDEN_ROOT_RE.finditer(seg_text):
                    if _has_opposing_tooth_near(seg_text, m.start(), "maxilla", m.end()):
                        continue
                    if _has_opposing_jaw_rule_near(seg_text, m.end(), "maxilla"):
                        continue
                    if not _is_negated_match(seg_text, m.start(), m.end()):
                        matched_term = m.group(0).strip()
                        ctx_win = seg_text[max(0, m.start() - 30):min(len(seg_text), m.end() + 30)].replace("\n", " ")
                        violations.append(
                            f"Зуб {fdi} ({inv.name_ru}): анатомическая галлюцинация '{matched_term}' [фрагмент: {ctx_win}]. "
                            f"У зубов верхней челюсти (11-28, 51-65) корень/канал НЕБНЫЙ (palatal), язычного корня/канала не существует."
                        )
                for m in _MAXILLA_FORBIDDEN_SURFACE_RE.finditer(seg_text):
                    if _has_opposing_tooth_near(seg_text, m.start(), "maxilla", m.end()):
                        continue
                    if _has_opposing_jaw_rule_near(seg_text, m.end(), "maxilla"):
                        continue
                    if not _is_negated_match(seg_text, m.start(), m.end()):
                        matched_term = m.group(0).strip()
                        violations.append(
                            f"Зуб {fdi} ({inv.name_ru}): анатомическая галлюцинация '{matched_term}'. "
                            f"У зубов верхней челюсти поверхность НЕБНАЯ (palatal), а не язычная (lingual)."
                        )

    text_teeth_all = extract_fdi_teeth_from_text(text)
    jaws_in_text = {
        FDI_ANATOMY_INVARIANTS[t].jaw
        for t in text_teeth_all
        if t in FDI_ANATOMY_INVARIANTS
    }
    target_jaws_all = {
        FDI_ANATOMY_INVARIANTS[t].jaw
        for t in target_teeth
        if t in FDI_ANATOMY_INVARIANTS
    }
    all_jaws = set(jaws_in_text) | set(target_jaws_all)
    if mentions_lower_jaw:
        all_jaws.add("mandible")
    if mentions_upper_jaw:
        all_jaws.add("maxilla")

    # Если целевой зуб взят только из внешнего context/tooth_fdi, а в самом тексте есть слово "антагонист" —
    # не приписываем поверхность/корень противоположной челюсти исходному зубу.
    if not extract_fdi_teeth_from_text(text) and re.search(r'(?i)\bантагонист\w*\b', text):
        return True, []

    def _mask_parenthetical_tooth_refs(seg_text: str) -> str:
        """Маскирует пробелами скобочные ссылки на другой зуб (включая вложенные скобки,
        напр. '(контакт с 1.6 (временная коронка))'), если внутри нет анатомического
        термина (MB2, нёбный/язычный корень/поверхность)."""
        if "(" not in seg_text or ")" not in seg_text:
            return seg_text
        chars = list(seg_text)
        stack: list[int] = []
        for idx, ch in enumerate(seg_text):
            if ch == "(":
                stack.append(idx)
            elif ch == ")" and stack:
                start = stack.pop()
                if not stack:
                    inner = seg_text[start:idx + 1]
                    if (
                        _MB2_TOKEN_RE.search(inner)
                        or _MANDIBLE_FORBIDDEN_ROOT_RE.search(inner)
                        or _MANDIBLE_FORBIDDEN_SURFACE_RE.search(inner)
                        or _MAXILLA_FORBIDDEN_ROOT_RE.search(inner)
                        or _MAXILLA_FORBIDDEN_SURFACE_RE.search(inner)
                    ):
                        continue
                    if extract_fdi_teeth_from_text(inner):
                        chars[start:idx + 1] = [" "] * (idx + 1 - start)
        return "".join(chars)

    if len(all_jaws) > 1 or len(target_teeth) > 1 or _GENERAL_ANATOMY_RULE_RE.search(text):
        clauses = [
            c.strip()
            for c in re.split(
                r"(?<=[.!?;])\s+|\n+|,\s*(?=(?:а|но|однако|зато|але|проте|зате)\b)"
                r"|,\s*(?=(?:(?:в|у|на|для)\s+(?:зуб\w*\s*)?|зуб\w*\s*)(?:[1-4][.,\-]?[1-8]|[5-8][.,\-]?[1-5])\b)"
                r"|\s+(?:и|та)\s+(?=(?:(?:в|у|на|для)\s+)?(?:зуб\w*\s*)?(?:[1-4][.,\-]?[1-8]|[5-8][.,\-]?[1-5])\b)",
                text,
                flags=re.IGNORECASE,
            )
            if c.strip()
        ]
        for clause in clauses:
            clause_for_check = _mask_parenthetical_tooth_refs(clause)
            c_teeth = extract_fdi_teeth_from_text(clause_for_check)
            c_low = _has_non_occlusal_jaw(clause_for_check, _LOWER_JAW_MENTION_RE)
            c_up = _has_non_occlusal_jaw(clause_for_check, _UPPER_JAW_MENTION_RE)
            if not c_teeth:
                if c_low and not c_up:
                    c_teeth = [36]
                elif c_up and not c_low:
                    c_teeth = [16]
                elif c_low and c_up:
                    continue
                elif _GENERAL_ANATOMY_RULE_RE.search(clause_for_check):
                    continue
                elif resolved_fdi:
                    c_teeth = [resolved_fdi]
                elif len(target_jaws_all) == 1:
                    c_teeth = target_teeth
            if c_teeth:
                c_jaws = {FDI_ANATOMY_INVARIANTS[t].jaw for t in c_teeth if t in FDI_ANATOMY_INVARIANTS}
                # Если в одной клаузе сравниваются зубы разных челюстей или указана противоположная челюсть,
                # не приписываем поверхность одного зуба другому и не пробрасываем context/tooth_fdi.
                if len(c_jaws) > 1:
                    continue
                c_jaw = next(iter(c_jaws), None)
                if (c_low and not c_up and c_jaw == "maxilla") or (c_up and not c_low and c_jaw == "mandible"):
                    continue
                _check_segment(clause_for_check, c_teeth)
    else:
        _check_segment(text, target_teeth)

    unique_violations = list(dict.fromkeys(violations))
    return (len(unique_violations) == 0, unique_violations)


def get_anatomy_guard_prompt(tooth_str: Optional[object] = None) -> str:
    """
    Генерирует жесткую защитную клиническую директиву по анатомии корней и поверхностей
    для включения в системные vision-промпты и клинические консультации.
    """
    fdi = parse_tooth_identifier(tooth_str)
            
    if fdi and fdi in FDI_ANATOMY_INVARIANTS:
        inv = FDI_ANATOMY_INVARIANTS[fdi]
        if inv.jaw == "mandible":
            return (
                f"\n=== АНАТОМИЧЕСКИЙ ЗАМОК: ЗУБ {fdi} (НИЖНЯЯ ЧЕЛЮСТЬ / MANDIBLE) ===\n"
                f"КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО упоминать «небный корень», «небный канал», «небную поверхность»!\n"
                f"На нижней челюсти нет нёба. Допустимая анатомия для {fdi}:\n"
                f"- Корни: медиальный (каналы MB, ML), дистальный (каналы D, DB, DL), либо Radix Entomolaris (дистолингвальный).\n"
                f"- Поверхности: вестибулярная (щечная), ЯЗЫЧНАЯ (lingual), окклюзионная, контактные (мезиальная/дистальная).\n"
            )
        else:
            return (
                f"\n=== АНАТОМИЧЕСКИЙ ЗАМОК: ЗУБ {fdi} (ВЕРХНЯЯ ЧЕЛЮСТЬ / MAXILLA) ===\n"
                f"КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО упоминать «язычный корень», «язычный канал», «язычную поверхность»!\n"
                f"На верхней челюсти ориентация строго НЕБНАЯ (palatal). Допустимая анатомия для {fdi}:\n"
                f"- Корни моляров: мезиально-щечный (MB1, MB2), дистально-щечный (DB), небный (P).\n"
                f"- Поверхности: вестибулярная (щечная/губная), НЕБНАЯ (palatal), окклюзионная, контактные.\n"
            )

    return (
        "\n=== ИНВАРИАНТ КОРНЕВОЙ И ТОПОГРАФИЧЕСКОЙ АНАТОМИИ (FDI 11–48) ===\n"
        "1. НИЖНЯЯ ЧЕЛЮСТЬ (Зубы 31–48, 71–85):\n"
        "   - ТОТАЛЬНЫЙ ЗАПРЕТ: категорически запрещено упоминать «небный корень», «небный канал», «небную поверхность/стенку»!\n"
        "   - Корни нижних моляров (36, 37, 38, 46, 47, 48): медиальный (MB, ML), дистальный (D, DB, DL). "
        "     Дополнительный корень — Radix Entomolaris (дистолингвальный) или Radix Paramolaris (мезиобуккальный).\n"
        "   - Поверхности: вестибулярная (щечная/губная), ЯЗЫЧНАЯ (lingual), окклюзионная, апроксимальные.\n"
        "2. ВЕРХНЯЯ ЧЕЛЮСТЬ (Зубы 11–28, 51–65):\n"
        "   - ТОТАЛЬНЫЙ ЗАПРЕТ: категорически запрещено упоминать «язычный корень», «язычный канал», «язычную поверхность/стенку»!\n"
        "   - Корни верхних моляров (16, 17, 18, 26, 27, 28): мезиально-щечный (MB), дистально-щечный (DB), НЕБНЫЙ (P).\n"
        "   - Поверхности: вестибулярная (щечная/губная), НЕБНАЯ (palatal), окклюзионная, апроксимальные.\n"
    )
