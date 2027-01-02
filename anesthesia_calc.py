# -*- coding: utf-8 -*-
"""
anesthesia_calc.py — Клинический калькулятор местных анестетиков и неотложной реанимации у кресла врача.

Функционал:
1. Расчет максимальных безопасных доз (мг/кг и абсолютные потолки) для Артикаина, Мепивакаина, Лидокаина, Бупивакаина.
2. Строгий контроль дозы вазоконстриктора (эпинефрина/адреналина): 0.2 мг (здоровые) vs 0.04 мг (кардиопатология).
3. Педиатрическая безопасность (Rule 12.1): артикаин противопоказан детям <4 лет (<15 кг); округление карпул строго ВНИЗ.
4. Устойчивый парсинг входных данных: поддержка чисел с запятой («18,5»), текстовых числительных («двадцать кг»), защита от 0/отрицательных значений.
5. Библиотека эталонных протоколов реанимации у кресла: анафилактический шок, LAST (интралипид 20%), коллапс, гипогликемия.
"""

from dataclasses import dataclass
import logging
import math
import re
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("anesthesia_calc")


# ==============================================================================
# 1. МОДЕЛИ ДАННЫХ
# ==============================================================================

@dataclass(frozen=True)
class LocalAnesthetic:
    key: str
    generic_name: str
    trade_names: List[str]
    concentration_percent: float
    vasoconstrictor: Optional[str]
    epinephrine_ratio: Optional[int]
    carpule_volume_ml: float
    mg_per_carpule: float
    mg_epinephrine_per_carpule: float
    max_mg_per_kg_adult: float
    max_mg_per_kg_child: float
    absolute_max_mg_adult: float
    min_age_years: float
    min_weight_kg: float
    contraindications: List[str]
    clinical_notes: str


@dataclass
class AnesthesiaCalculationResult:
    is_valid: bool
    error_message: Optional[str] = None
    is_pediatric: bool = False
    is_cardiac: bool = False
    is_hypertensive_crisis: bool = False
    is_pregnant: bool = False
    is_weight_estimated: bool = False
    estimated_age_years: Optional[float] = None
    contraindicated: bool = False
    contraindication_reason: Optional[str] = None
    weight_kg: float = 0.0
    drug: Optional[LocalAnesthetic] = None
    mg_per_kg_applied: float = 0.0
    raw_calc_mg: float = 0.0
    effective_max_mg: float = 0.0
    hit_mg_ceiling: bool = False
    ceiling_weight_threshold: float = 0.0
    max_carpules_exact: float = 0.0
    safe_carpules_by_drug: int = 0
    safe_carpules_by_epi: Optional[int] = None
    final_safe_carpules: int = 0
    epinephrine_total_mg: float = 0.0
    epinephrine_limit_mg: float = 0.20
    hit_epinephrine_ceiling: bool = False
    html_report: str = ""


@dataclass(frozen=True)
class EmergencyProtocol:
    key: str
    title: str
    short_indication: str
    primary_drugs: List[Tuple[str, str, str]]  # (Препарат, Дозировка, Путь введения)
    immediate_steps: List[str]
    contraindicated_actions: List[str]
    card_text: str


# ==============================================================================
# 2. КАТАЛОГ МЕСТНЫХ АНЕСТЕТИКОВ
# ==============================================================================

EPINEPHRINE_MAX_HEALTHY_MG: float = 0.20  # 200 мкг для соматически здоровых взрослых
EPINEPHRINE_MAX_CARDIAC_MG: float = 0.04  # 40 мкг строгий предел при кардиопатологии (ИБС, гипертензия, аритмия)

DRUG_CATALOG: Dict[str, LocalAnesthetic] = {
    "articaine_100": LocalAnesthetic(
        key="articaine_100",
        generic_name="Артикаин 4% с эпинефрином 1:100 000",
        trade_names=["Ультракаин Д-С форте", "Септонест 1:100 000", "Убистезин форте", "Брилокаин"],
        concentration_percent=4.0,
        vasoconstrictor="Эпинефрин 1:100 000",
        epinephrine_ratio=100000,
        carpule_volume_ml=1.7,
        mg_per_carpule=68.0,
        mg_epinephrine_per_carpule=0.017,
        max_mg_per_kg_adult=7.0,
        max_mg_per_kg_child=5.0,
        absolute_max_mg_adult=500.0,
        min_age_years=4.0,
        min_weight_kg=15.0,
        contraindications=[
            "Детский возраст до 4 лет (масса тела менее 15 кг)",
            "Тяжелые нарушения ритма сердца (пароксизмальная тахикардия, мерцательная аритмия)",
            "Неконтролируемая артериальная гипертензия",
            "Закрытоугольная глаукома",
            "Бронхиальная астма при гиперчувствительности к сульфитам"
        ],
        clinical_notes="Золотой стандарт обезболивания в стоматологии. Высокая диффузионная способность в кости. При кардиопатологии лимит эпинефрина (0.04 мг) ограничивает объем строго 2 карпулами!"
    ),
    "articaine_200": LocalAnesthetic(
        key="articaine_200",
        generic_name="Артикаин 4% с эпинефрином 1:200 000",
        trade_names=["Ультракаин Д-С", "Септонест 1:200 000", "Убистезин 1:200 000"],
        concentration_percent=4.0,
        vasoconstrictor="Эпинефрин 1:200 000",
        epinephrine_ratio=200000,
        carpule_volume_ml=1.7,
        mg_per_carpule=68.0,
        mg_epinephrine_per_carpule=0.0085,
        max_mg_per_kg_adult=7.0,
        max_mg_per_kg_child=5.0,
        absolute_max_mg_adult=500.0,
        min_age_years=4.0,
        min_weight_kg=15.0,
        contraindications=[
            "Детский возраст до 4 лет (масса тела менее 15 кг)",
            "Аллергия на сульфиты (антиоксидант вазоконстриктора)",
            "Тяжелая декомпенсированная сердечная недостаточность"
        ],
        clinical_notes="Препарат выбора артикаинового ряда для пациентов группы риска. Меньшая кардионагрузка: кардио-лимит эпинефрина (0.04 мг) допускает до 4 карпул."
    ),
    "mepivacaine_3": LocalAnesthetic(
        key="mepivacaine_3",
        generic_name="Мепивакаин 3% без вазоконстриктора",
        trade_names=["Скандонест 3%", "Мепивастезин", "Мепидонт", "Изокаин"],
        concentration_percent=3.0,
        vasoconstrictor=None,
        epinephrine_ratio=0,
        carpule_volume_ml=1.8,
        mg_per_carpule=54.0,
        mg_epinephrine_per_carpule=0.0,
        max_mg_per_kg_adult=4.4,
        max_mg_per_kg_child=4.4,
        absolute_max_mg_adult=400.0,
        min_age_years=0.0,
        min_weight_kg=3.0,
        contraindications=[
            "Тяжелая печеночная недостаточность (печеночный метаболизм)",
            "Миастения гравис",
            "Атриовентрикулярная блокада II-III степени без кардиостимулятора"
        ],
        clinical_notes="Абсолютный препарат выбора для кардиологических больных, пациентов с тиреотоксикозом, а также при аллергии на сульфиты. Не содержит эпинефрина и парабенов. В инструкции РФ потолок 400 мг (~7 карп. по 54 мг); в ряде зарубежных справочников (при 4.4 мг/кг) указывается более строгий предел 300 мг (5 карп.) — у пациентов группы риска придерживайтесь 300 мг."
    ),
    "lidocaine_2_epi": LocalAnesthetic(
        key="lidocaine_2_epi",
        generic_name="Лидокаин 2% с эпинефрином 1:100 000",
        trade_names=["Ксилокаин с адреналином", "Ксилонор", "Лидокаин-адреналин"],
        concentration_percent=2.0,
        vasoconstrictor="Эпинефрин 1:100 000",
        epinephrine_ratio=100000,
        carpule_volume_ml=1.8,
        mg_per_carpule=36.0,
        mg_epinephrine_per_carpule=0.018,
        max_mg_per_kg_adult=7.0,
        max_mg_per_kg_child=4.4,
        absolute_max_mg_adult=500.0,
        min_age_years=1.0,
        min_weight_kg=10.0,
        contraindications=[
            "Синдром слабости синусового узла, выраженная брадикардия",
            "АВ-блокада II-III степени",
            "Кардиогенный шок"
        ],
        clinical_notes="Классический амидный анестетик. За счет вазоконстриктора максимальная доза возрастает с 4.4 до 7.0 мг/кг (абсолютный максимум 500 мг). У кардиопациентов лимит эпинефрина — максимум 2 карпулы. При беременности соблюдать консервативный потолок (4.4 мг/кг, обычно 2–3 карпулы, обязательная аспирация)."
    ),
    "lidocaine_2_plain": LocalAnesthetic(
        key="lidocaine_2_plain",
        generic_name="Лидокаин 2% без вазоконстриктора (чистый)",
        trade_names=["Лидокаин 2%", "Ксилокаин"],
        concentration_percent=2.0,
        vasoconstrictor=None,
        epinephrine_ratio=0,
        carpule_volume_ml=1.8,
        mg_per_carpule=36.0,
        mg_epinephrine_per_carpule=0.0,
        max_mg_per_kg_adult=4.4,
        max_mg_per_kg_child=4.4,
        absolute_max_mg_adult=300.0,
        min_age_years=1.0,
        min_weight_kg=10.0,
        contraindications=[
            "АВ-блокада II-III степени",
            "Тяжелая брадикардия",
            "Острая сердечная недостаточность"
        ],
        clinical_notes="Без вазоконстриктора вызывает быструю вазодилатацию и всасывание в кровоток. Максимальная доза строго 4.4 мг/кг, абсолютный потолок 300 мг (≈ 8 карпул по 1.8 мл)."
    ),
    "bupivacaine_05": LocalAnesthetic(
        key="bupivacaine_05",
        generic_name="Бупивакаин 0.5% с эпинефрином 1:200 000",
        trade_names=["Маркаин", "Анекаин"],
        concentration_percent=0.5,
        vasoconstrictor="Эпинефрин 1:200 000",
        epinephrine_ratio=200000,
        carpule_volume_ml=1.8,
        mg_per_carpule=9.0,
        mg_epinephrine_per_carpule=0.009,
        max_mg_per_kg_adult=2.0,
        max_mg_per_kg_child=2.0,
        absolute_max_mg_adult=90.0,
        min_age_years=12.0,
        min_weight_kg=40.0,
        contraindications=[
            "Детский возраст до 12 лет (строго запрещен!)",
            "Высокая кардиотоксичность — риск фибрилляции желудочков и рефрактерной асистолии",
            "Внутривенное попадание категорически недопустимо"
        ],
        clinical_notes="Анестетик сверхдлительного действия (до 6-8 часов) для длительных хирургических вмешательств и постоперационной анальгезии. Выраженная кардиотоксичность: при случайном в/в введении антидот — Интралипид 20%."
    )
}


# ==============================================================================
# 3. ПАРСИНГ ТЕКСТА И ВХОДНЫХ ДАННЫХ
# ==============================================================================

_RUSSIAN_NUM_WORDS: Dict[str, int] = {
    "один": 1, "одна": 1, "два": 2, "две": 2, "три": 3, "четыре": 4, "пять": 5,
    "шесть": 6, "семь": 7, "восемь": 8, "девять": 9, "десять": 10,
    "одиннадцать": 11, "двенадцать": 12, "тринадцать": 13, "четырнадцать": 14,
    "пятнадцать": 15, "шестнадцать": 16, "семнадцать": 17, "восемнадцать": 18,
    "девятнадцать": 19, "двадцать": 20, "тридцать": 30, "сорок": 40,
    "пятьдесят": 50, "шестьдесят": 60, "семьдесят": 70, "восемьдесят": 80,
    "девяносто": 90, "сто": 100, "двести": 200
}


def parse_clinical_query_params(text: str) -> Dict[str, Any]:
    """
    Комплексный парсер клинического запроса:
    1. Санитизирует артериальное давление (140/90, 120/80) -> предотвращает галлюцинацию веса 140 кг.
    2. Санитизирует номера зубов FDI (46 зуб, зуб 36, #46, 15 зуба) -> предотвращает галлюцинацию веса 46 кг.
    3. Санитизирует единицы объема и концентрации (2 карпулы, 1.8 мл, 4%, 3 канала).
    4. Распознает возраст детей (7 лет) без тихой подстановки веса по Нельсону в расчёт доз (возвращает ориентир отдельно в estimated_weight_ref).
    5. Детектирует беременность и лактацию.
    6. Детектирует сердечно-сосудистую патологию и гипертензию (включая цифры АД).
    """
    if not text:
        return {
            "weight": None,
            "age": None,
            "is_weight_estimated": False,
            "estimated_weight_ref": None,
            "is_cardiac": False,
            "is_hypertensive_crisis": False,
            "is_pregnant": False
        }

    cleaned = text.lower().replace(',', '.')

    # 1. Беременность и лактация (RU + UK)
    is_pregnant = bool(re.search(
        r'\b(?:беременн\w*|вагітн\w*|лактаци\w*|лактаці\w*|гв\b|кормящ\w*|годуюч\w*|триместр\w*|плод\w*|плід|роды|полог\w*)\b',
        cleaned,
    ))

    # 2. Сердечно-сосудистый статус и гипертонический криз (RU + UK)
    # Голое «давление»/«тиск» НЕ включаем, чтобы «давление 120», «АД 120/80» и «без давления»
    # не давали ложный кардио-лимит — опираемся на явные диагнозы и числовой парсинг АД (>= 140/90).
    is_cardiac = bool(re.search(
        r'\b(?:кардио\w*|кардіо\w*|сердечн\w*|гипертон\w*|гіпертон\w*|гипертенз\w*|гіпертенз\w*|'
        r'ибс\b|іхс\b|аритми\w*|аритмі\w*|стенокарди\w*|стенокарді\w*|'
        r'инфаркт\w*|інфаркт\w*|стент\w*|тахикарди\w*|тахікарді\w*|брадикарди\w*|брадикарді\w*|'
        r'бета-?блокатор\w*|кардиопатолог\w*|кардіопатолог\w*|сердц\w*|серц\w*|блокад\w*|'
        r'(?:электро|електро)?кардиостимулятор\w*|(?:електро)?кардіостимулятор\w*|'
        r'экс\b|екс\b|пейсмейкер\w*|порок\w*|вад\w*\s+серц\w*|'
        r'(?:повышенн\w*|высок\w*|підвищен\w*|висок\w*)\s+(?:артериальн\w*\s+|артеріальн\w*\s+)?(?:давлен\w*|тиск\w*))\b',
        cleaned
    ))
    is_hypertensive_crisis = False
    for _cm in re.finditer(
        r'\b(?:гипертоническ\w*\s+криз\w*|гіпертонічн\w*\s+криз\w*|криз\w*|'
        r'гипертензивн\w*\s+криз\w*|гіпертензивн\w*\s+криз\w*)\b',
        cleaned,
    ):
        _c_pre = cleaned[max(0, _cm.start() - 24):_cm.start()]
        _c_post = cleaned[_cm.end():min(len(cleaned), _cm.end() + 24)]
        if re.search(r'(?:^|[\s,;—–-])(?:без|нет|не\s+было|не\s+отмеча\w*|отсутств\w*|отрица\w*|исключ\w*)\s*$', _c_pre):
            continue
        if re.search(r'^\s*(?:не\s+было|не\s+отмеча\w*|не\s+наблюда\w*|отсутств\w*|отрица\w*|исключ\w*)', _c_post):
            continue
        is_hypertensive_crisis = True
        break
    if is_hypertensive_crisis:
        is_cardiac = True

    # Маскирование АД (140/90, 120/80, 180/110, 190/110) — не трогаем диапазоны веса ("вес 70-75 кг")
    def _mask_bp(m):
        nonlocal is_cardiac, is_hypertensive_crisis
        try:
            s, d = int(m.group(1)), int(m.group(2))
            sep = m.group(0)[len(m.group(1)):len(m.group(0)) - len(m.group(2))].strip()
            _pre = cleaned[max(0, m.start() - 16):m.start()]
            _post = cleaned[m.end():min(len(cleaned), m.end() + 12)]
            if re.search(r'\b(?:вес[а-яё]*|ваг[аиу]|масс[а-яё]*|мас[аиу])\s*$', _pre) or re.match(r'\s*(?:кг|kg|кило)', _post):
                return m.group(0)
            if sep == '-' and (s <= d or (s - d) < 15):
                return m.group(0)
            if 70 <= s <= 260 and 40 <= d <= 150 and s > d:
                if s >= 140 or d >= 90:
                    is_cardiac = True
                if s >= 180 or d >= 110:
                    is_hypertensive_crisis = True
                    is_cardiac = True
                return " [BP] "
        except ValueError:
            pass
        return m.group(0)

    sanitized = re.sub(r'\b(\d{2,3})\s*[/\\|\-]\s*(\d{2,3})\b', _mask_bp, cleaned)

    # Детекция изолированного систолического АД >= 180 (давление 190, ад 180, тиск 180)
    m_bp_single = re.search(r'\b(?:ад|ат|давлен\w*|тиск\w*)\s*(?:=|:|\s)\s*(\d{2,3})(?!\s*(?:кг|kg|кило))\b', sanitized)
    if m_bp_single:
        try:
            val_bp = int(m_bp_single.group(1))
            if val_bp >= 180:
                is_hypertensive_crisis = True
                is_cardiac = True
            elif val_bp >= 140:
                is_cardiac = True
        except Exception as bp_err:
            logger.debug("parse_clinical_query_params single BP parse error: %s", bp_err)

    # 3.0. Маскирование диапазонов зубов (16-17, 46-47, 16-18)
    sanitized = re.sub(r'\b(?:зуб[а-яё]*|fdi|#|област[ьи]|сегмент[а-яё]*)?\s*([1-8][1-8]\s*[-–—]\s*[1-8][1-8])\s*(?:зуб[а-яё]*|fdi|tooth)?\b', ' [TOOTH_RANGE] ', sanitized, flags=re.IGNORECASE)

    # 3. Маскирование номеров зубов (FDI 11-48, 51-85) с защитой от точек, запятых и дефисов
    sanitized = re.sub(r'\b(?:зуб[а-яё]*|fdi|#|област[ьи]|сегмент[а-яё]*)\s*([1-8][\.,\-]?[1-8])\b', ' [TOOTH] ', sanitized, flags=re.IGNORECASE)
    sanitized = re.sub(r'\b([1-8][\.,\-]?[1-8])\s*(?:зуб[а-яё]*|fdi|tooth)\b', ' [TOOTH] ', sanitized, flags=re.IGNORECASE)
    sanitized = re.sub(r'\b(?:зуб[а-яё]*|#)\s*([1-8][\.,\-]?[1-8]|\d{1,2})\b', ' [TOOTH] ', sanitized, flags=re.IGNORECASE)
    sanitized = re.sub(r'(?<!\w)(?:#|fdi)\s*([1-8][\.,\-]?[1-8])\b', ' [TOOTH] ', sanitized, flags=re.IGNORECASE)
    sanitized = re.sub(
        r'(?<![\d\.])\b([1-8][\.,][1-8])\b(?![\d\.])'
        r'(?!\s*(?:лет|год|года|годика|рок(?:ів|и|у)?|рік|кг|kg|кило|мл|ml|мг|mg|мм|mm|см|cm|нсм|%|мес|міс|нед|тиж)\b)',
        ' [TOOTH] ',
        sanitized,
    )

    # 3.1. Маскирование срока беременности и недель/месяцев (8 недель, 12 нед, 2 триместр, 5 месяцев, 8 тижнів)
    sanitized = re.sub(r'\b\d+\s*(?:недел[а-яё]*|нед\b|тижн\w*|тиж\b|месяц[а-яё]*|місяц\w*|мес\b|міс\b|триместр[а-яё]*)\b', ' [GESTATION] ', sanitized)

    # 3.2. Маскирование линейных/угловых измерений, торка и оборотов (3 мм, 21 мм, 35 нсм, 30000 об/мин)
    sanitized = re.sub(r'\b\d+(?:\.\d+)?\s*(?:мм|mm|см|cm|нсм|н\s*[\*·]?\s*см|нм|nm|об/?мин|об/?хв|rpm|кпа|квт|ватт|хв\b|мин\b|сек\b|час\w*|°)(?!\w)', ' [MEASURE] ', sanitized)

    # 3.3. Маскирование клинических разведений и соотношений (1:100 000, 1:200 000, 1:100, 1:200, 1/100000)
    sanitized = re.sub(r'\b1\s*[:/]\s*(?:100\s*000|200\s*000|100000|200000|100|200)\b', ' [DILUTION] ', sanitized)

    # 3.4. Маскирование витальных показателей (давление 180, ад 160, тиск 180, пульс 90, чсс 100, spo2 98)
    sanitized = re.sub(r'\b(?:ад|ат|давлен[а-яё]*|тиск[а-яіїєґ]*|чсс|пульс[а-яё]*|сатураци[а-яё]*|сатураці[а-яіїєґ]*|spo2)\s*(?:=|:|\s)\s*\d{2,3}(?!\s*(?:кг|kg|кило))\b', ' [VITALS] ', sanitized)

    # 4. Маскирование карпул, ампул, миллилитров, процентов, каналов (% не является \w, поэтому (?!\w)!)
    sanitized = re.sub(r'\b\d+(?:\.\d+)?\s*(?:карпул[а-яё]*|карп[а-яё]*|ампул[а-яё]*|мл|ml|процент[а-яё]*|відсотк\w*)(?!\w)', ' [UNIT] ', sanitized)
    sanitized = re.sub(r'\b\d+(?:\.\d+)?\s*%', ' [UNIT] ', sanitized)
    sanitized = re.sub(r'\b\d+\s*(?:канал[а-яё]*|корн[яей]*|корен[іїв]*)\b', ' [CANAL] ', sanitized)

    # 5. Возраст в годах (RU + UK, включая дробный возраст 3.5 года и 100 лет; игнорируем "3 года назад")
    age_years = None
    _age_pat = r'\b(\d{1,3}(?:\.\d{1,2})?)\s*(?:лет|год|года|годика|рок(?:ів|и|у)?|рік)\b(?!\s*(?:назад|тому)\b)'
    age_m = re.search(_age_pat, sanitized)
    if age_m:
        try:
            age_years = float(age_m.group(1))
            sanitized = re.sub(_age_pat, ' [AGE] ', sanitized)
        except Exception as _age_err:
            logger.debug("parse_clinical_query_params age parse error: %s", _age_err)
    # Маскируем длительности в прошлом ("3 года назад"), чтобы не попали в изолированный вес
    sanitized = re.sub(r'\b\d{1,3}(?:\.\d{1,2})?\s*(?:лет|год|года|годика|рок(?:ів|и|у)?|рік)\s+(?:назад|тому)\b', ' [TIME_AGO] ', sanitized)

    # 6. Извлечение массы тела
    weight = None
    is_estimated = False

    # 6.1. Явный диапазон или точный вес с единицами ("70-75 кг" -> консервативная нижняя граница 70 кг, "18.5 кг")
    m_kg_range = re.search(r'(?<!\w)(\d{1,3}(?:\.\d{1,2})?)\s*[-–—]\s*(\d{1,3}(?:\.\d{1,2})?)\s*(?:кг|kg|килограмм[а-яё]*|кило\b)\b', sanitized)
    if m_kg_range:
        try:
            weight = min(float(m_kg_range.group(1)), float(m_kg_range.group(2)))
        except ValueError:
            pass
    if weight is None:
        m_kg = re.search(r'(?<!\w)(-\d{1,3}(?:\.\d{1,2})?|\d{1,3}(?:\.\d{1,2})?)\s*(?:кг|kg|килограмм[а-яё]*|кило\b)\b', sanitized)
        if m_kg:
            try:
                weight = float(m_kg.group(1))
            except ValueError:
                pass

    # 6.2. Контекстный вес («вес 70», «масса 65» — НЕ голое «на 36» / «для 16», чтобы зубы FDI не читались как кг)
    if weight is None:
        m_ctx = re.search(r'\b(?:вес[а-яё]*|ваг[аиу]|масс[а-яё]*|мас[аиу])\s+(-\d{1,3}(?:\.\d{1,2})?|\d{1,3}(?:\.\d{1,2})?)\b', sanitized)
        if m_ctx:
            try:
                weight = float(m_ctx.group(1))
            except ValueError:
                pass

    # 6.3. Числительные словами перед единицами измерения
    if weight is None:
        tokens = re.findall(r'[а-яёa-z]+', sanitized)
        for i, tok in enumerate(tokens):
            if tok in ("кг", "kg", "килограмм", "килограмма", "килограммов", "кило"):
                acc = 0
                for j in range(max(0, i - 3), i):
                    w = tokens[j]
                    if w in _RUSSIAN_NUM_WORDS:
                        acc += _RUSSIAN_NUM_WORDS[w]
                if 3 <= acc <= 300:
                    weight = float(acc)
                    break

    # 6.4. Изолированное число (включая отрицательные и до клинического потолка 300 кг).
    # Пропускаем голые номера зубов FDI ТОЛЬКО после локализующего предлога ("артикаин на 36", "на 16, 26 и 36"),
    # чтобы не терять запросы вида "артикаин 12", "мепивакаин 65", "лидокаин 75".
    if weight is None:
        for m_num in re.finditer(r'(?<![\w\.\-])(-?\d+(?:\.\d+)?)\b', sanitized):
            num_str = m_num.group(1)
            prefix_num = sanitized[:m_num.start()]
            if (
                re.fullmatch(r'(?:[1-4][1-8]|[5-8][1-5])', num_str)
                and re.search(
                    r'(?:^|\s)(?:на|в|у|к|для|по|област[ьи]|сегмент[а-яё]*)\s+(?:(?:[1-4][1-8]|[5-8][1-5])[\s,]+(?:(?:и|та)\s+)?)*$',
                    prefix_num,
                )
            ):
                continue
            try:
                val = float(num_str)
                if val < 0:
                    weight = val
                    break
                if 3.0 <= val <= 300.0:
                    weight = val
                    break
            except ValueError:
                pass

    # 6.5. Не подставляем ориентировочный вес по формуле Нельсона в weight (P0: риск передозировки у детей).
    # Сохраняем ориентир только справочно в estimated_weight_ref.
    estimated_weight_ref = None
    if weight is None and age_years is not None and 1.0 <= age_years <= 14.0:
        estimated_weight_ref = round((age_years * 2.0) + 8.0, 1)

    return {
        "weight": weight,
        "age": age_years,
        "is_weight_estimated": is_estimated,
        "estimated_weight_ref": estimated_weight_ref,
        "is_cardiac": is_cardiac,
        "is_hypertensive_crisis": is_hypertensive_crisis,
        "is_pregnant": is_pregnant
    }


def parse_weight_from_text(text: str) -> Optional[float]:
    """Извлекает массу тела пациента с предварительной клинической санитизацией."""
    return parse_clinical_query_params(text)["weight"]


def detect_anesthetic_drug(text: str) -> str:
    """Определяет запрошенный препарат анестетика (по умолчанию 'articaine_100')."""
    if not text:
        return "articaine_100"
    low = text.lower()

    if re.search(r'\b(?:мепивакаин|мепівакаїн|скандонест|мепивастезин|мепівастезін|мепидонт|мепідонт|изокаин|ізокаїн|mepivacaine|scandonest)\w*', low):
        return "mepivacaine_3"
    elif re.search(r'\b(?:лидокаин|лідокаїн|ксилокаин|ксилокаїн|ксилонор|lidocaine|xylocaine)\w*', low):
        if re.search(r'\b(?:чист\w*|без\s+адреналин\w*|без\s+адреналін\w*|без\s+эпинефрин\w*|без\s+епінефрин\w*|без\s+вазо\w*)\b', low):
            return "lidocaine_2_plain"
        return "lidocaine_2_epi"
    elif re.search(r'\b(?:бупивакаин|бупівакаїн|маркаин|маркаїн|анекаин|анекаїн|bupivacaine)\w*', low):
        return "bupivacaine_05"
    elif re.search(r'\b(?:200|1:200|1:200000|1/200)\b', low):
        return "articaine_200"

    return "articaine_100"


def detect_cardiac_risk(text: str) -> bool:
    """Детектирует указания на сердечно-сосудистую патологию и необходимость кардио-лимита адреналина."""
    return parse_clinical_query_params(text)["is_cardiac"]


def detect_pregnancy_context(text: str) -> bool:
    """Детектирует контекст беременности и лактации."""
    return parse_clinical_query_params(text)["is_pregnant"]


def detect_pediatric_context(text: str, weight: Optional[float] = None) -> bool:
    """Определяет, относится ли запрос к ребенку (по детским маркерам или весу < 40 кг; без голых 'года/лет')."""
    if not text:
        if weight is not None and weight < 40.0:
            return True
        return False
    low = text.lower()
    _child_marker_re = re.compile(
        r'\b(?:ребен\w*|ребёнк\w*|дитин\w*|діт\w*|дітям|дітей|детям\w*|детск\w*|дитяч\w*|'
        r'малыш\w*|малюк\w*|мальчик\w*|хлопчик\w*|девочк\w*|дівчинк\w*|педиатр\w*|педіатр\w*)\b'
    )
    # Если контекст беременности/лактации без детских маркеров, не триггерим педиатрию
    if re.search(r'\b(?:беременн\w*|вагітн\w*|лактаци\w*|лактаці\w*|триместр\w*|гв\b)\b', low) and not _child_marker_re.search(low):
        return False
    if weight is not None and weight < 40.0:
        return True
    for age_m in re.finditer(r'\b(\d{1,3}(?:[.,]\d{1,2})?)\s*(?:лет|год|года|годика|рок(?:ів|и|у)?|рік)\b(?!\s*(?:назад|тому)\b)', low):
        try:
            if float(age_m.group(1).replace(",", ".")) < 14.0:
                return True
        except ValueError:
            pass
    return bool(_child_marker_re.search(low))


# ==============================================================================
# 4. ЯДРО КЛИНИЧЕСКОГО РАСЧЕТА
# ==============================================================================

def calculate_anesthesia_dose(
    text_or_weight: Any,
    drug_key: Optional[str] = None,
    is_cardiac: Optional[bool] = None,
    is_child: Optional[bool] = None,
    is_pregnant: Optional[bool] = None
) -> AnesthesiaCalculationResult:
    """
    Основная расчетная функция: выполняет клинический расчет безопасных доз местных анестетиков.
    Обеспечивает соблюдение строгих двойных потолков (мг/кг и абсолютный максимум в мг),
    кардиологических ограничений адреналина и педиатрической безопасности (округление строго ВНИЗ).
    """
    raw_text = str(text_or_weight) if isinstance(text_or_weight, str) else ""
    parsed_params = parse_clinical_query_params(raw_text)

    # Извлечение веса
    if isinstance(text_or_weight, (int, float)):
        weight = float(text_or_weight)
        is_estimated_weight = False
        parsed_age = None
    else:
        weight = parsed_params["weight"]
        is_estimated_weight = parsed_params["is_weight_estimated"]
        parsed_age = parsed_params["age"]

    # Определение соматического статуса и препарата (нужны и при отсутствии веса для педиатрических стоп-факторов)
    cardiac = is_cardiac if is_cardiac is not None else parsed_params["is_cardiac"]
    pediatric = is_child if is_child is not None else detect_pediatric_context(raw_text, weight)
    pregnant = is_pregnant if is_pregnant is not None else parsed_params["is_pregnant"]
    is_crisis = parsed_params.get("is_hypertensive_crisis", False)
    selected_key = drug_key or detect_anesthetic_drug(raw_text)
    drug = DRUG_CATALOG.get(selected_key, DRUG_CATALOG["articaine_100"])
    is_under_4_age = (parsed_age is not None and parsed_age < 4.0)
    nelson_ref = parsed_params.get("estimated_weight_ref")

    if weight is None or not isinstance(weight, (int, float)) or not math.isfinite(weight):
        # Явное противопоказание артикаина детям < 4 лет даже без указанного веса
        if "articaine" in drug.key and is_under_4_age and not (pregnant and not pediatric):
            ref_line = (
                f"• <i>Справочный ориентир по Нельсону для {parsed_age:g} лет: ~{nelson_ref:g} кг (не используется для расчёта доз и карпул!).</i>\n"
                if nelson_ref is not None else ""
            )
            contra_no_weight_msg = (
                "⛔ <b>ПЕДИАТРИЧЕСКАЯ БЕЗОПАСНОСТЬ: АРТИКАИН КАТЕГОРИЧЕСКИ ПРОТИВОПОКАЗАН!</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━\n"
                f"• <b>Пациент:</b> Возраст {parsed_age:g} лет (&lt; 4 лет), точный вес не указан.\n"
                "• Согласно официальной инструкции МЗ РФ, 4% артикаин (Ультракаин, Септонест, Убистезин) "
                "<b>противопоказан детям до 4 лет (масса тела менее 15 кг)</b> независимо от расчётной дозы!\n"
                "• <b>Расчёт безопасной дозы альтернативы (Мепивакаин 3%) не выполняется без точного веса.</b> "
                "Взвесьте ребёнка и укажите массу тела в кг (например: «мепивакаин 14 кг»).\n"
                f"{ref_line}"
                "⚠️ <i>Округление доз у детей — строго ВНИЗ к меньшему целому!</i>"
            )
            return AnesthesiaCalculationResult(
                is_valid=True,
                contraindicated=True,
                contraindication_reason="Артикаин противопоказан детям до 4 лет (< 15 кг)",
                is_pediatric=True,
                estimated_age_years=parsed_age,
                weight_kg=0.0,
                drug=drug,
                final_safe_carpules=0,
                effective_max_mg=0.0,
                html_report=contra_no_weight_msg,
            )

        if pediatric or (parsed_age is not None and parsed_age < 14.0):
            ref_note = (
                f" (справочный ориентир по Нельсону: ~{nelson_ref:g} кг — <b>НЕ используется</b> для расчёта доз и карпул)"
                if nelson_ref is not None else ""
            )
            art_note = (
                "\n• ⚠️ <i>Для детей с массой тела &lt; 15 кг (или младше 4 лет) 4% артикаин строго противопоказан!</i>"
                if "articaine" in drug.key and (parsed_age is None or parsed_age <= 4.0) else ""
            )
            ped_no_weight_msg = (
                "⚠️ <b>Укажите точный вес ребёнка в кг для расчёта дозы и числа карпул.</b>\n"
                "• Расчёт безопасной дозы по ориентировочному весу "
                f"{'для возраста ' + f'{parsed_age:g} лет' if parsed_age is not None else 'без измерения массы'}"
                f"{ref_note} <b>не выполняется</b> из-за риска токсической передозировки у детей с малой массой тела."
                f"{art_note}\n"
                "• <i>Взвесьте ребёнка и повторите запрос, например: «/anes артикаин 18 кг» или «мепивакаин 12 кг».</i>"
            )
            return AnesthesiaCalculationResult(
                is_valid=False,
                error_message=ped_no_weight_msg,
                html_report=ped_no_weight_msg,
                is_pediatric=True,
                estimated_age_years=parsed_age,
                weight_kg=0.0,
                drug=drug,
                final_safe_carpules=0,
                effective_max_mg=0.0,
            )

        err_msg = "⚠️ <i>Не удалось определить вес пациента. Укажите вес в кг (например: «артикаин на 70 кг» или «/anes 20»).</i>"
        return AnesthesiaCalculationResult(
            is_valid=False,
            error_message=err_msg,
            html_report=err_msg,
        )

    # Валидация веса (краевые случаи, 0, отрицательный, экстремальный)
    if weight <= 0:
        err_msg = "⚠️ <i>Клиническая ошибка: вес пациента должен быть строго положительным числом (> 0 кг).</i>"
        return AnesthesiaCalculationResult(
            is_valid=False,
            error_message=err_msg,
            html_report=err_msg,
        )
    if weight < 3.0:
        err_msg = f"⛔ <i>Масса тела {weight:g} кг недопустима для амбулаторной стоматологической анестезии (минимальный вес 3 кг).</i>"
        return AnesthesiaCalculationResult(
            is_valid=False,
            error_message=err_msg,
            html_report=err_msg,
        )
    if weight > 300.0:
        err_msg = f"⚠️ <i>Указан нереалистичный вес ({weight:g} кг). Допустимый диапазон: 3–300 кг.</i>"
        return AnesthesiaCalculationResult(
            is_valid=False,
            error_message=err_msg,
            html_report=err_msg,
        )

    # ── КАРДИОЛОГИЧЕСКИЙ СТОП-ФАКТОР: ГИПЕРТОНИЧЕСКИЙ КРИЗ (АД >= 180/110) ──
    if is_crisis and drug.mg_epinephrine_per_carpule > 0:
        contra_msg = (
            "⛔ <b>ПРОТИВОПОКАЗАНИЕ: ГИПЕРТОНИЧЕСКИЙ КРИЗ / АД ≥ 180/110 ММ РТ. СТ.!</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "• <b>Вазоконстрикторы (адреналин/эпинефрин) КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНЫ!</b> Риск ОНМК (инсульта) и инфаркта миокарда.\n"
            "• Плановое стоматологическое вмешательство немедленно отменяется.\n"
            "• <b>Неотложная помощь:</b> гипотензивная терапия (Каптоприл 25 мг сублингвально или Моксонидин 0.2–0.4 мг), контроль АД каждые 10–15 минут. При кризе — вызов СМП (103/112).\n"
            "• При экстренной боли после стабилизации АД: <b>Мепивакаин 3% без вазоконстриктора</b> (максимум до 2–3 карпул) или инфильтрация без адреналина."
        )
        return AnesthesiaCalculationResult(
            is_valid=True,
            contraindicated=True,
            contraindication_reason="Гипертонический криз (АД ≥ 180/110): адреналин строго противопоказан",
            is_cardiac=True,
            is_hypertensive_crisis=True,
            weight_kg=weight,
            drug=drug,
            html_report=contra_msg
        )

    # ── ПЕДИАТРИЧЕСКИЙ СТОП-ФАКТОР (МЗ РФ) ──
    # Артикаин строго противопоказан детям < 4 лет ИЛИ < 15 кг
    if "articaine" in drug.key and (weight < 15.0 or is_under_4_age) and not (pregnant and not pediatric):
        mepi_max_mg = weight * 4.4
        mepi_safe_carp = math.floor(mepi_max_mg / 54.0)
        mepi_safe_ml = math.floor((mepi_max_mg / 30.0) * 10.0) / 10.0
        art_limit_mg = weight * 5.0
        patient_age_label = f"{parsed_age:g} лет" if parsed_age is not None else "возраст < 4 лет"
        if art_limit_mg < drug.mg_per_carpule:
            art_reason_line = (
                f"• Даже 1 стандартная карпула {drug.carpule_volume_ml:g} мл ({drug.mg_per_carpule:g} мг) "
                f"превышает допустимый предел ({art_limit_mg:.1f} мг)!"
            )
        else:
            art_reason_line = (
                f"• Применение 4% артикаина у детей младше 4 лет противопоказано "
                f"независимо от расчётной дозы ({art_limit_mg:.1f} мг)!"
            )
        contra_msg = (
            f"⛔ <b>ПЕДИАТРИЧЕСКАЯ БЕЗОПАСНОСТЬ: АРТИКАИН КАТЕГОРИЧЕСКИ ПРОТИВОПОКАЗАН!</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"• <b>Пациент:</b> Вес {weight:g} кг ({patient_age_label}).\n"
            f"• Согласно официальной инструкции МЗ РФ, 4% артикаин (Ультракаин, Септонест, Убистезин) "
            f"<b>противопоказан детям до 4 лет (масса тела менее 15 кг)</b>!\n"
            f"{art_reason_line}\n\n"
            f"💊 <b>Препараты выбора у детей раннего возраста:</b>\n"
            f"• <b>Мепивакаин 3% без вазоконстриктора:</b> норма 4.4 мг/кг → предел <b>{mepi_max_mg:.1f} мг</b> "
            f"(максимум <b>{mepi_safe_carp} полных карпул</b>, дробный предел <b>до {mepi_safe_ml:.1f} мл</b>).\n"
            f"⚠️ <i>Округление доз у детей — строго ВНИЗ к меньшему целому!</i>"
        )
        return AnesthesiaCalculationResult(
            is_valid=True,
            contraindicated=True,
            contraindication_reason="Артикаин противопоказан детям до 4 лет (< 15 кг)",
            is_pediatric=True,
            estimated_age_years=parsed_age,
            weight_kg=weight,
            drug=drug,
            final_safe_carpules=0,
            effective_max_mg=0.0,
            html_report=contra_msg
        )

    # Бупивакаин противопоказан детям < 12 лет / < 40 кг
    if drug.key == "bupivacaine_05" and (weight < 40.0 or pediatric):
        contra_msg = (
            "⛔ <b>ПРОТИВОПОКАЗАНИЕ: БУПИВАКАИН (МАРКАИН) ДЕТЯМ ЗАПРЕЩЕН!</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "• Бупивакаин строго противопоказан детям до 12 лет из-за высокой кардиотоксичности.\n"
            "• Препарат выбора: Мепивакаин 3% или Лидокаин 2%."
        )
        return AnesthesiaCalculationResult(
            is_valid=True,
            contraindicated=True,
            contraindication_reason="Бупивакаин противопоказан детям до 12 лет",
            is_pediatric=True,
            weight_kg=weight,
            drug=drug,
            html_report=contra_msg
        )

    # ── МАТЕМАТИЧЕСКИЙ РАСЧЕТ ДОЗЫ АНЕСТЕТИКА ──
    mg_per_kg = drug.max_mg_per_kg_child if pediatric else drug.max_mg_per_kg_adult
    raw_calc_mg = weight * mg_per_kg
    effective_max_mg = min(raw_calc_mg, drug.absolute_max_mg_adult)
    hit_ceiling = (raw_calc_mg >= drug.absolute_max_mg_adult)
    ceiling_weight_threshold = drug.absolute_max_mg_adult / mg_per_kg

    max_carpules_exact = effective_max_mg / drug.mg_per_carpule
    safe_carpules_by_drug = math.floor(max_carpules_exact)

    # ── РАСЧЕТ ВАЗОКОНСТРИКТОРА (ЭПИНЕФРИНА) ──
    epi_limit_mg = EPINEPHRINE_MAX_CARDIAC_MG if cardiac else EPINEPHRINE_MAX_HEALTHY_MG
    safe_carpules_by_epi = None
    hit_epi_ceiling = False

    if drug.mg_epinephrine_per_carpule > 0:
        safe_carpules_by_epi = math.floor(epi_limit_mg / drug.mg_epinephrine_per_carpule)
        final_safe_carpules = min(safe_carpules_by_drug, safe_carpules_by_epi)
        if safe_carpules_by_epi < safe_carpules_by_drug:
            hit_epi_ceiling = True
    else:
        final_safe_carpules = safe_carpules_by_drug

    epinephrine_total_mg = final_safe_carpules * drug.mg_epinephrine_per_carpule

    # Формирование отчета HTML
    report_lines = []
    category_title = "Ребёнок" if pediatric else "Взрослый"
    cardio_badge = " ❤️ <b>[КАРДИОПАТОЛОГИЯ: лимит адреналина 0.04 мг]</b>" if cardiac else ""

    report_lines.append(f"🧮 <b>Клинический расчет анестезии: {drug.generic_name}</b>{cardio_badge}")
    report_lines.append("━━━━━━━━━━━━━━━━━━━━━")
    if is_estimated_weight and parsed_age:
        report_lines.append(f"⚠️ <b>ВНИМАНИЕ:</b> Масса тела <b>{weight:g} кг</b> рассчитана ориентировочно по возрасту ({parsed_age:g} лет по формуле Нельсона). При возможности взвесьте ребенка!")
    report_lines.append(f"👤 <b>Пациент:</b> {category_title}, масса тела <b>{weight:g} кг</b>")
    report_lines.append(f"📏 <b>Норма расчета:</b> {mg_per_kg:g} мг/кг (абсолютный потолок: {drug.absolute_max_mg_adult:g} мг)\n")

    report_lines.append("📊 <b>Расчет действующего вещества:</b>")
    report_lines.append(f"• По массе тела ({weight:g} кг × {mg_per_kg:g} мг/кг) = <b>{raw_calc_mg:g} мг</b>")

    if hit_ceiling:
        report_lines.append(
            f"• ⚠️ <b>Сработал абсолютный потолок {drug.absolute_max_mg_adult:g} мг</b> "
            f"(для веса ≥ {ceiling_weight_threshold:.1f} кг)."
        )
    report_lines.append(f"• <b>Предельно допустимая доза:</b> <b>{effective_max_mg:g} мг</b>\n")

    # Склонение слова карпула после предлога "до"
    rem100 = final_safe_carpules % 100
    rem10 = final_safe_carpules % 10
    if rem100 in (11, 12, 13, 14):
        carp_declension = f"{final_safe_carpules} карпул"
    elif rem10 == 1:
        carp_declension = f"{final_safe_carpules} карпулы"
    else:
        carp_declension = f"{final_safe_carpules} карпул"

    report_lines.append(f"💉 <b>Допустимое количество карпул (по {drug.carpule_volume_ml:g} мл = {drug.mg_per_carpule:g} мг):</b>")
    report_lines.append(f"• Математический максимум: <code>{effective_max_mg:g} / {drug.mg_per_carpule:g}</code> = <b>{max_carpules_exact:.2f} карпул</b>")
    report_lines.append(f"• 🛡 <b>Безопасный клинический максимум:</b> <b>до {carp_declension}</b> ({final_safe_carpules * drug.mg_per_carpule:g} мг)")

    if drug.mg_epinephrine_per_carpule > 0:
        report_lines.append("")
        report_lines.append("⚡ <b>Контроль вазоконстриктора (Адреналин / Эпинефрин):</b>")
        report_lines.append(f"• В 1 карпуле: <b>{drug.mg_epinephrine_per_carpule * 1000:g} мкг</b> ({drug.vasoconstrictor})")
        report_lines.append(f"• Потолок адреналина: <b>{epi_limit_mg * 1000:g} мкг</b> ({'Кардио-пациент' if cardiac else 'Здоровый взрослый'})")
        if hit_epi_ceiling:
            report_lines.append(
                f"• ⚠️ <b>ВНИМАНИЕ!</b> Доза ограничена вазоконстриктором: по веществу разрешено "
                f"{safe_carpules_by_drug} карп., но по адреналину — <b>СТРОГО НЕ БОЛЕЕ {final_safe_carpules} КАРПУЛ!</b>"
            )
        else:
            report_lines.append(f"• Суммарно в {final_safe_carpules} карп.: <b>{epinephrine_total_mg * 1000:g} мкг</b> (в пределах нормы)")

    report_lines.append("")
    if pregnant:
        report_lines.append("")
        report_lines.append("🤰 <b>ОСОБЫЙ СТАТУС: БЕРЕМЕННОСТЬ / ЛАКТАЦИЯ (FDA / ADA EBM):</b>")
        report_lines.append("• <b>Препарат 1-го выбора:</b> Лидокаин 2% с адреналином 1:100 000 (Категория FDA B — наивысшая доказанная безопасность).")
        report_lines.append("• <b>Артикаин 4% 1:200 000:</b> Категория FDA C — разрешен со II триместра (T1/2 = 25 мин, 95% связывание с белками). Использовать строго 1:200 000!")
        report_lines.append("• ⛔ <b>Мепивакаин 3% (Скандонест):</b> НЕ РЕКОМЕНДОВАН (печень плода медленно выводит препарат -> риск кумуляции и брадикардии).")
        report_lines.append("• ⛔ <b>Прилокаин / Фелипрессин:</b> КАТЕГОРИЧЕСКИ ЗАПРЕЩЕН (тонус миометрия, метгемоглобинемия).")
        report_lines.append("• <b>Положение в кресле:</b> С легким наклоном на <b>левый бок</b> (профилактика сдавления v. cava inferior).")

    if pregnant and weight < 40.0 and not pediatric:
        report_lines.append("⚠️ <b>Проверьте массу тела:</b> указан низкий вес (&lt; 40 кг) для беременной пациентки — расчёт выполнен строго по массе тела, не превышайте указанный потолок!")
    if pediatric:
        report_lines.append("⚠️ <i>В педиатрии округление карпул строго ВНИЗ к меньшему целому!</i>")
    elif cardiac:
        report_lines.append("⚠️ <i>У кардиологических пациентов препарат первого выбора — Мепивакаин 3% без вазоконстриктора!</i>")
    else:
        report_lines.append("💡 <i>При сопутствующей патологии (коморбидность, сердечно-сосудистые заболевания) лимит вазоконстриктора снижается до 2 карпул (0.04 мг адреналина). При длительных вмешательствах не превышайте рассчитанный потолок.</i>")

    html_report = "\n".join(report_lines)

    return AnesthesiaCalculationResult(
        is_valid=True,
        is_pediatric=pediatric,
        is_cardiac=cardiac,
        is_pregnant=pregnant,
        is_weight_estimated=is_estimated_weight,
        estimated_age_years=parsed_age,
        weight_kg=weight,
        drug=drug,
        mg_per_kg_applied=mg_per_kg,
        raw_calc_mg=raw_calc_mg,
        effective_max_mg=effective_max_mg,
        hit_mg_ceiling=hit_ceiling,
        ceiling_weight_threshold=ceiling_weight_threshold,
        max_carpules_exact=max_carpules_exact,
        safe_carpules_by_drug=safe_carpules_by_drug,
        safe_carpules_by_epi=safe_carpules_by_epi,
        final_safe_carpules=final_safe_carpules,
        epinephrine_total_mg=epinephrine_total_mg,
        epinephrine_limit_mg=epi_limit_mg,
        hit_epinephrine_ceiling=hit_epi_ceiling,
        html_report=html_report
    )


def calculate_anesthesia_quick_card(
    weight_kg: float,
    is_cardiac: bool = False,
    is_weight_estimated: bool = False,
) -> str:
    """
    Формирует сводную сравнительную карточку по всем трем основным анестетикам
    (Артикаин 4%, Мепивакаин 3%, Лидокаин 2%) для команды /anes [вес].
    """
    res_art = calculate_anesthesia_dose(weight_kg, "articaine_100", is_cardiac=is_cardiac)
    if not res_art.is_valid:
        return res_art.error_message or res_art.html_report
    est_warning = (
        f"⚠️ <b>ВНИМАНИЕ:</b> Масса тела <b>{weight_kg:g} кг</b> указана ориентировочно (не измерена). "
        "Перед введением анестетика обязательно взвесьте пациента!"
    )
    if res_art.contraindicated:
        return f"{est_warning}\n\n{res_art.html_report}" if is_weight_estimated else res_art.html_report

    res_mepi = calculate_anesthesia_dose(weight_kg, "mepivacaine_3", is_cardiac=is_cardiac)
    res_lido = calculate_anesthesia_dose(weight_kg, "lidocaine_2_epi", is_cardiac=is_cardiac)

    cat_label = "Ребёнок" if (res_art.is_pediatric or weight_kg < 40.0) else "Взрослый"
    cardio_label = ", ❤️ кардио-лимит" if is_cardiac else ""
    art_18_carp = math.floor(res_art.effective_max_mg / 72.0)

    lines = [
        f"💉 <b>Сводный расчет предельных доз анестезии ({cat_label}, вес: {weight_kg:g} кг{cardio_label})</b>",
        "━━━━━━━━━━━━━━━━━━━━━",
    ]
    if is_weight_estimated:
        lines.append(est_warning)
    lines.extend([
        "• <b>4% Артикаин (Ультракаин / Септонест / Убистезин 1:100 000):</b>",
        f"  — Потолок дозы: <b>{res_art.effective_max_mg:g} мг</b> ({res_art.mg_per_kg_applied:g} мг/кг, макс 500 мг)",
        f"  — Карпула <b>1.7 мл</b> (68 мг): <b>{res_art.final_safe_carpules} карп.</b>" + (" (лимит адреналина!)" if res_art.hit_epinephrine_ceiling else f" | если <b>1.8 мл</b> (72 мг): <b>{min(art_18_carp, res_art.safe_carpules_by_epi) if res_art.safe_carpules_by_epi is not None else art_18_carp} карп.</b>"),
        "",
        "• <b>3% Мепивакаин БЕЗ адреналина (Скандонест 3%):</b>",
        f"  — Потолок дозы: <b>{res_mepi.effective_max_mg:g} мг</b> (4.4 мг/кг, макс 400 мг)",
        f"  — Максимум карпул <b>1.8 мл</b> (54 мг/карп): <b>{res_mepi.final_safe_carpules} карп.</b>",
        "  — <i>Выбор №1 при кардиопатологии, пожилом возрасте и аллергии на сульфиты</i>",
        "",
        "• <b>2% Лидокаин с адреналином 1:100 000:</b>",
        f"  — Потолок дозы: <b>{res_lido.effective_max_mg:g} мг</b> ({res_lido.mg_per_kg_applied:g} мг/кг, макс 500 мг)",
        f"  — Максимум карпул <b>1.8 мл</b> (36 мг/карп): <b>{res_lido.final_safe_carpules} карп.</b>" + (" (лимит адреналина!)" if res_lido.hit_epinephrine_ceiling else ""),
        "",
        "⚠️ <b>Лимит адреналина при кардиопатологии (ИБС, аритмия, гипертензия II-III ст):</b>",
        "• Кардио-лимит эпинефрина: строго <b>0.04 мг</b> (40 мкг)!",
        "  — Адреналин 1:100 000 (0.017-0.018 мг/карп) → <b>СТРОГО ДО 2 КАРПУЛ</b>",
        "  — Адреналин 1:200 000 (0.0085-0.009 мг/карп) → <b>СТРОГО ДО 4 КАРПУЛ</b>",
        "",
        "💡 <i>Если не берёт при «горячем» пульпите — буферизация 8.4% NaHCO3 (/anes сода) или блокада Гоу-Гейтса (/anes гоу-гейтс).</i>"
    ])
    return "\n".join(lines)


# ==============================================================================
# 5. ЭКСТРЕННАЯ РЕАНИМАЦИЯ У КРЕСЛА (SOS RESUSCITATION)
# ==============================================================================

EMERGENCY_PROTOCOLS: Dict[str, EmergencyProtocol] = {
    "anaphylaxis": EmergencyProtocol(
        key="anaphylaxis",
        title="🚨 SOS-Протокол: Анафилактический шок в стоматологическом кресле",
        short_indication="Острая генерализованная реакция: падение АД, стридор, ларингоспазм, крапивница, отек Квинке после инъекции.",
        primary_drugs=[
            ("Адреналин (Эпинефрин 0.1% 1:1000, 1 мг/мл)", "0.3–0.5 мг (0.3–0.5 мл)", "В/м строго в среднюю треть переднебоковой поверхности бедра"),
            ("Кислород 100%", "10–15 л/мин", "Лицевая маска с резервуаром"),
            ("Дексаметазон (препарат 2-й линии)", "8–16 мг", "В/в струйно или в/м (не заменяет адреналин!)"),
        ],
        immediate_steps=[
            "1. СТОП: Немедленно прекратить введение любого препарата!",
            "2. Вызвать СМП / реанимационную бригаду (112 / 103).",
            "3. АДРЕНАЛИН 0.3–0.5 мл 0.1% раствора внутримышечно в среднюю треть переднебоковой поверхности бедра (детям 0.01 мг/кг, макс 0.3 мг).",
            "4. Уложить пациента на спину с приподнятыми ногами (положение Тренделенбурга на 20-30°). При одышке/стридоре — полусидячее.",
            "5. Ингаляция 100% кислорода через маску с резервуаром (10–15 л/мин).",
            "6. При отсутствии эффекта через 5–10 минут: ПОВТОРИТЬ адреналин 0.3–0.5 мл в/м в другое бедро!",
            "7. Мониторинг: АД, ЧСС, SpO2 каждые 2–3 минуты до приезда СМП."
        ],
        contraindicated_actions=[
            "⛔ ЗАПРЕЩЕНО сажать или ставить пациента на ноги (риск синдрома пустой полой вены и мгновенной асистолии)!",
            "⛔ ЗАПРЕЩЕНО вводить адреналин подкожно или в десну (медленное и непредсказуемое всасывание)!",
            "⛔ ЗАПРЕЩЕНО начинать помощь с антигистаминных или гормонов (они действуют медленно и не спасают от асфиксии и коллапса)!"
        ],
        card_text=(
            "🚨 <b>SOS-Протокол: Анафилактический шок у кресла врача</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "<b>⚡ Протокол 1-й минуты (Алгоритм спасения жизни):</b>\n"
            "1. <b>СТОП:</b> Немедленно прекратить введение анестетика/препарата! Позвать ассистента, вызвать СМП (112).\n"
            "2. 💉 <b>ПРЕПАРАТ №1 — АДРЕНАЛИН (Эпинефрин 0.1% 1:1000):</b>\n"
            "   • Взрослым: <b>0.3 – 0.5 мл (0.3–0.5 мг) внутримышечно</b> в среднюю треть переднебоковой поверхности бедра.\n"
            "   • Детям: <b>0.01 мг/кг</b> (максимум 0.3 мг) в/м в бедро.\n"
            "   • <i>При сохранении шока через 5–10 мин — повторить инъекцию в другое бедро!</i>\n"
            "3. <b>Положение пациента:</b> Горизонтально на спину, ноги приподнять на 20–30° (аутотрансфузия 500 мл крови). При стридоре/удушье — полусидя.\n"
            "4. <b>Оксигенотерапия:</b> 100% кислород через маску с мешком 10–15 л/мин.\n"
            "5. <b>Вторая линия (после адреналина):</b> Дексаметазон 8–16 мг в/м или Преднизолон 90–120 мг в/в.\n\n"
            "⛔ <b>КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО:</b> Сажать пациента, колоть адреналин подкожно в руку/десну, терять время на Супрастин!"
        )
    ),
    "last": EmergencyProtocol(
        key="last",
        title="🚨 SOS-Протокол: LAST — Системная токсичность местных анестетиков (ERC / ASRA)",
        short_indication="Внутрисосудистое попадание или передозировка анестетика: онемение губ, металл во рту, судороги, блокада, асистолия.",
        primary_drugs=[
            ("Липидная эмульсия 20% (Intralipid / Lipofundin 20%)", "Болюс 1.5 мл/кг за 2-3 мин, затем инфузия 0.25 мл/кг/мин", "В/в капельно/струйно"),
            ("Диазепам (при судорогах)", "5–10 мг", "В/в медленно"),
            ("Адреналин (только при СЛР)", "Малые титрованные дозы < 1 мкг/кг", "В/в строго титрованно"),
        ],
        immediate_steps=[
            "1. Прекратить инъекцию анестетика при первых же симптомах (звон в ушах, металл во рту, диплопия).",
            "2. Вызвать реанимационную бригаду СМП (112 / 103).",
            "3. Вентиляция 100% кислородом (маска/мешок Амбу). Предотвратить гиперкапнию и ацидоз!",
            "4. Купирование судорог: Диазепам 5–10 мг в/в или Мидазолам 2.5–5 мг в/м.",
            "5. АНТИДОТ: Немедленное введение Липидной эмульсии 20% (Intralipid):",
            "   • Начальный болюс: 1.5 мл/кг за 2–3 минуты (~100 мл на пациента 70 кг).",
            "   • Постоянная инфузия: 0.25 мл/кг/мин (~1000 мл/час) до стабилизации.",
            "   • При сохранении нестабильности гемодинамики: повторить болюс через 3–5 минут."
        ],
        contraindicated_actions=[
            "⛔ ЛИДОКАИН И ДРУГИЕ АНТИАРИТМИКИ IB КЛАССА КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНЫ (усугубляют блокаду)!",
            "⛔ ВАЗОПРЕССИН, БЛОКАТОРЫ КАЛЬЦИЕВЫХ КАНАЛОВ И БЕТА-БЛОКАТОРЫ ЗАПРЕЩЕНЫ (вызывают фатальный коллапс)!",
            "⛔ СТАНДАРТНЫЕ БОЛЬШИЕ ДОЗЫ АДРЕНАЛИНА (1 мг) ЗАПРЕЩЕНЫ — только малые титрованные дозы < 1 мкг/кг!"
        ],
        card_text=(
            "🚨 <b>SOS: LAST — Системная токсичность местных анестетиков (ERC / ASRA)</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "<b>⚡ 1. Продромальные симптомы (первые 30–60 сек):</b>\n"
            "• Металлический привкус, онемение языка/губ, шум в ушах, тревога, нистагм.\n"
            "• ЦНС-фаза: мышечные подергивания → генерализованные судороги → кома.\n"
            "• Сердечно-сосудистая фаза: брадикардия → расширение QRS → фибрилляция / асистолия.\n\n"
            "<b>💉 2. Неотложный протокол у кресла:</b>\n"
            "1. <b>СТОП инъекция!</b> Вызвать реанимацию СМП (112).\n"
            "2. <b>100% O2</b> через маску, мешок Амбу, гипервентиляция (ацидоз усиливает токсичность!).\n"
            "3. <b>Судороги:</b> Диазепам 5–10 мг в/в или Мидазолам 2.5–5 мг в/м.\n"
            "4. 🧪 <b>ЛИПИДНАЯ РЕАНИМАЦИЯ (Lipid Rescue — Интралипид 20%):</b>\n"
            "   • Болюс: <b>1.5 мл/кг</b> в/в струйно за 2–3 мин (~100 мл на 70 кг).\n"
            "   • Инфузия: <b>0.25 мл/кг/мин</b> (до восстановления стабильного ритма, макс 10–12 мл/кг).\n"
            "   • Повторный болюс через 3–5 мин при рецидиве аритмии/коллапса.\n"
            "5. <b>СЛР при остановке сердца:</b> Адреналин только малыми дозами (< 1 мкг/кг).\n"
            "⛔ <b>СТРОГО ЗАПРЕЩЕНЫ:</b> Лидокаин, вазопрессин, блокаторы кальциевых каналов, пропофол при шоке, бета-блокаторы! (При желудочковых аритмиях по ASRA 2020 предпочтителен амиодарон, а не лидокаин.)"
        )
    ),
    "syncope_collapse": EmergencyProtocol(
        key="syncope_collapse",
        title="🚨 SOS-Протокол: Вазовагальный обморок и сосудистый коллапс",
        short_indication="Внезапная бледность, липкий холодный пот, головокружение, брадикардия, кратковременная потеря сознания.",
        primary_drugs=[
            ("Раствор аммиака 10% (Нашатырный спирт)", "Пары на марле (с осторожностью)", "Ингаляционно ≥5–7 см; риск ларингоспазма!"),
            ("Кислород", "4–6 л/мин", "Лицевая маска"),
            ("Атропин 0.1% (при стойкой брадикардии < 40 уд/мин)", "0.5–1.0 мл", "В/в или п/к"),
        ],
        immediate_steps=[
            "1. Немедленно опустить кресло в горизонтальное положение с приподнятыми ногами (Тренделенбург).",
            "2. Расстегнуть сдавливающую одежду (галстук, воротник, ремень), обеспечить приток свежего воздуха.",
            "3. Поднести к носу ватку с парами нашатырного спирта на расстояние 5–7 см (рефлекторная стимуляция сосудодвигательного центра).",
            "4. Оценить пульс на сонной артерии и артериальное давление.",
            "5. Сбрызнуть лицо холодной водой, положить холодное влажное полотенце на лоб.",
            "6. При отсутствии восстановления сознания более 2–3 минут — дифференцировать с инсультом, гипогликемией, вызвать СМП (112)."
        ],
        contraindicated_actions=[
            "⛔ ЗАПРЕЩЕНО удерживать пациента в вертикальном или сидячем положении (усугубляет ишемию мозга)!",
            "⛔ ЗАПРЕЩЕНО подносить концентрированный нашатырный спирт вплотную к ноздрям (риск химического ожога, рефлекторного апноэ и ларингоспазма)!"
        ],
        card_text=(
            "🚨 <b>SOS: Вазовагальный обморок и сосудистый коллапс у кресла</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "<b>⚡ Алгоритм неотложных действий:</b>\n"
            "1. <b>Кресло горизонтально:</b> Положение Тренделенбурга (голова ниже уровня ног, ноги приподнять на 20–30°).\n"
            "2. <b>Дыхание:</b> Расстегнуть воротник, освободить дыхательные пути, подача 100% O2.\n"
            "3. <b>Стимуляция:</b> При отсутствии самостоятельного пробуждения — осторожно пары нашатырного спирта (раствор аммиака 10%) на расстоянии ≥5–7 см (риск рефлекторного апноэ и ларингоспазма; не обязательно при сохранном дыхании и пульсе).\n"
            "4. <b>Контроль витальных функций:</b> Пульс на сонной артерии, АД. При брадикардии < 40 уд/мин — вызвать СМП.\n"
            "5. При выходе из обморока не поднимать пациента резко минимум 15–20 минут."
        )
    ),
    "hypoglycemia": EmergencyProtocol(
        key="hypoglycemia",
        title="🚨 SOS-Протокол: Гипогликемический криз / кома у кресла",
        short_indication="Холодный липкий пот, мелкий тремор рук, чувство волчьего голода, спутанность сознания, судороги у пациента с диабетом.",
        primary_drugs=[
            ("Быстрые углеводы (при сохраненном сознании)", "15–20 г глюкозы / сахара", "Per os (теплый сладкий чай, сок)"),
            ("Глюкоза 40% (при угнетении сознания)", "40–60 мл", "В/в струйно"),
            ("Глюкагон 1 мг", "1 мг", "В/м или п/к"),
        ],
        immediate_steps=[
            "1. Прекратить лечение, извлечь все инструменты и изоляцию изо рта.",
            "2. Оценить уровень сознания и гликемию (глюкометром, если имеется).",
            "3. Пациент В СОЗНАНИИ: дать выпить 15–20 г легкоусвояемых углеводов (теплый чай с 4 ложками сахара, 200 мл фруктового сока).",
            "4. Пациент БЕЗ СОЗНАНИЯ: КАТЕГОРИЧЕСКИ НЕ ПОИТЬ! Повернуть на бок (профилактика аспирации рвотных масс).",
            "5. Ввести 40% раствор глюкозы 40–60 мл внутривенно струйно (или Глюкагон 1 мг внутримышечно).",
            "6. Вызвать скорую медицинскую помощь (112)."
        ],
        contraindicated_actions=[
            "⛔ КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО вливать жидкости и сладкий чай в рот пациенту без сознания (смертельный риск аспирации и асфиксии)!",
            "⛔ ЗАПРЕЩЕНО вводить инсулин без точного подтверждения гипергликемии глюкометром!"
        ],
        card_text=(
            "🚨 <b>SOS: Гипогликемический криз / кома у пациента в кресле</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "<b>⚡ Алгоритм действий:</b>\n"
            "1. <b>Если пациент В СОЗНАНИИ:</b>\n"
            "   • Дать 15–20 г быстрых углеводов: 200 мл фруктового сока или теплый чай с 4 ложками сахара.\n"
            "   • Ожидать улучшения 10–15 минут, повторить при необходимости.\n\n"
            "2. <b>Если пациент БЕЗ СОЗНАНИЯ:</b>\n"
            "   • ⛔ <b>В РОТ НИЧЕГО НЕ ЛИТЬ!</b> Риск фатальной аспирации.\n"
            "   • Повернуть голову/пациента на бок, очистить ротоглотку.\n"
            "   • Внутривенно струйно ввести <b>40% глюкозу 40–60 мл</b> (или Глюкагон 1 мг в/м).\n"
            "   • Немедленный вызов СМП (112)."
        )
    ),
    "hypertensive_crisis": EmergencyProtocol(
        key="hypertensive_crisis",
        title="🚨 SOS-Протокол: Гипертонический криз у кресла (АД ≥ 180/110 мм рт. ст.)",
        short_indication="Резкий подъем АД, распирающая головная боль в затылке, мелькание «мушек» перед глазами, шум в ушах, боль за грудиной.",
        primary_drugs=[
            ("Моксонидин (Физиотенз 0.2–0.4 мг)", "0.2 мг", "Сублингвально (под язык)"),
            ("Каптоприл (Капотен 25 мг)", "25 мг", "Сублингвально (под язык)"),
            ("Нитроглицерин 0.5 мг (при болях за грудиной)", "1 таб или 1 доза спрея", "Сублингвально при САД > 100 мм рт. ст."),
        ],
        immediate_steps=[
            "1. Немедленно прекратить вмешательство, аспирировать слюну, извлечь коффердам/инструменты.",
            "2. Придать пациенту полусидячее положение (уменьшает венозный приток к сердцу и снижает давление в малом круге).",
            "3. Измерить артериальное давление и пульс на обеих руках.",
            "4. Дать под язык таблетку Моксонидина 0.2 мг (или Каптоприл 25 мг) для рассасывания.",
            "5. При давящих болях за грудиной или одышке — дать Нитроглицерин 0.5 мг под язык (только при САД > 100 мм рт. ст.) и вызвать СМП.",
            "6. Контроль АД через 15–20 минут (снижение должно быть плавным, не более чем на 20-25% от исходного за первый час!)."
        ],
        contraindicated_actions=[
            "⛔ ЗАПРЕЩЕНО резко снижать АД внутривенными гипотензивными препаратами (риск ишемического инсульта головного мозга)!",
            "⛔ ЗАПРЕЩЕНО укладывать пациента горизонтально (усиливает отек мозга и левожелудочковую недостаточность)!"
        ],
        card_text=(
            "🚨 <b>SOS: Гипертонический криз в кресле (АД > 180/110)</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "<b>⚡ Алгоритм купирования:</b>\n"
            "1. <b>СТОП лечение:</b> Полусидячее положение в кресле (ноги опущены).\n"
            "2. <b>Фармакотерапия у кресла:</b>\n"
            "   • <b>Моксонидин 0.2 мг</b> или <b>Каптоприл 25 мг</b> — под язык до полного рассасывания.\n"
            "   • При давящей боли за грудиной: <b>Нитроглицерин 0.5 мг</b> сублингвально (при САД > 100).\n"
            "3. <b>Контроль:</b> Измерение АД каждые 10 мин. Плавное снижение (не более чем на 20% за первый час).\n"
            "4. При отсутствии эффекта, загрудинной боли или очаговой неврологии — экстренный вызов СМП (112)."
        )
    ),
    "needle_breakage": EmergencyProtocol(
        key="needle_breakage",
        title="🚨 SOS-Протокол: Перелом инъекционной иглы в мягких тканях",
        short_indication="Внезапный щелчок и исчезновение иглы в мягких тканях при торусальной / мандибулярной анестезии.",
        primary_drugs=[
            ("Прикусной блок / роторасширитель", "Установка немедленно", "Фиксация открытого рта"),
            ("Зажим типа «москит» / гемостатический пинцет", "Стерильно", "Для захвата видимого кончика"),
            ("3D КЛКТ / Скорая помощь", "Экстренно", "Госпитализация в стационар ЧЛХ"),
        ],
        immediate_steps=[
            "1. НЕ ДАВАТЬ ПАЦИЕНТУ ЗАКРЫВАТЬ РОТ! Установить прикусной блок или пальцевой упор. Любое движение челюсти или глотание затягивает иглу глубже в межкрыловидное пространство!",
            "2. Если кончик иглы виден: немедленно зафиксировать его зажимом «москит» и плавно извлечь по оси введения.",
            "3. Если кончик иглы полностью скрылся в тканях: КАТЕГОРИЧЕСКИ НЕ ПАЛЬПИРОВАТЬ и не делать разрезов вслепую (это проталкивает иглу к внутренней сонной артерии и глотке!).",
            "4. Сохранить спокойствие, успокоить пациента, четко зафиксировать факт осложнения в первичной медицинской документации.",
            "5. Выполнить экстренное 3D КЛКТ челюстно-лицевой области для точной пространственной локализации отломка.",
            "6. Вызвать скорую помощь / санитарный транспорт для экстренного перевода пациента в отделение челюстно-лицевой хирургии (ЧЛХ)."
        ],
        contraindicated_actions=[
            "⛔ ЗАПРЕЩЕНО разрешать пациенту смыкать челюсти или совершать глотательные движения!",
            "⛔ ЗАПРЕЩЕНО пальпировать ткани пальцем или пытаться разрезать слизистую вслепую!",
            "⛔ ЗАПРЕЩЕНО отпускать пациента домой без КЛКТ и направления в стационар ЧЛХ!"
        ],
        card_text=(
            "🚨 <b>SOS: Перелом инъекционной иглы в тканях (ЧЛХ / ESE)</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "<b>⚡ Алгоритм 1-й минуты:</b>\n"
            "1. <b>НЕ ДАВАТЬ ЗАКРЫВАТЬ РОТ!</b> Немедленно поставить прикусной блок/роторасширитель. "
            "Любое движение челюсти или глотание смещает иглу глубже к крыловидному сплетению и сонной артерии!\n"
            "2. <b>Если кончик виден:</b> Зафиксировать зажимом «москит» и осторожно извлечь по оси инъекции.\n"
            "3. <b>Если кончик скрылся в тканях:</b>\n"
            "   • ⛔ <b>КАТЕГОРИЧЕСКИ НЕ ПАЛЬПИРОВАТЬ!</b> Пальпация заталкивает фрагмент вглубь.\n"
            "   • ⛔ <b>Не делать слепых разрезов!</b>\n"
            "4. <b>3D КЛКТ:</b> Экстренная томография для трехмерной локализации.\n"
            "5. <b>ЧЛХ-стационар:</b> Немедленная госпитализация скорой помощью в челюстно-лицевое отделение."
        )
    ),
    "adrenaline_reaction": EmergencyProtocol(
        key="adrenaline_reaction",
        title="⚡ Дифдиагностика: Адреналиновая реакция vs Анафилактический шок",
        short_indication="Пациент побледнел, тремор рук, тахикардия, чувство тревоги после инъекции анестетика с адреналином.",
        primary_drugs=[
            ("Успокоение, свежий воздух", "Психологический контакт", "Глубокое дыхание через нос"),
            ("Кислород", "4–6 л/мин", "Лицевая маска"),
            ("Тонометр / Пульсоксиметр", "Мониторинг каждые 3 мин", "Контроль АД и ЧСС"),
        ],
        immediate_steps=[
            "1. Немедленно прекратить введение анестетика и стоматологические манипуляции.",
            "2. Оценить артериальное давление и характер дыхания (ключевые дифференциальные признаки!).",
            "3. При адреналиновой реакции: АД ПОВЫШЕНО, тахикардия, дыхание СВОБОДНОЕ (нет хрипов и стридора), сыпи и отека Квинке НЕТ.",
            "4. Придать пациенту полусидячее положение, обеспечить приток свежего воздуха, глубокое дыхание через нос.",
            "5. Категорически НЕ вводить дополнительный адреналин! Реакция купируется самостоятельно в течение 10–15 минут по мере расщепления адреналина КОМТ/МАО.",
            "6. При анафилаксии (АД падает, удушье, стридор, крапивница) — немедленно адреналин 0.3-0.5 мг в бедро!"
        ],
        contraindicated_actions=[
            "⛔ КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО вводить адреналин при адреналиновой реакции (риск гипертонического криза, отека легких и фибрилляции желудочков)!",
            "⛔ ЗАПРЕЩЕНО укладывать пациента горизонтально при высоком АД (увеличивает нагрузку на левый желудочек)!"
        ],
        card_text=(
            "⚡ <b>Дифдиагностика: Адреналиновая реакция vs Анафилаксия</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "⚠️ <i>Ошибочное введение адреналина при вегетативной адреналиновой реакции смертельно опасно!</i>\n\n"
            "<b>1. Адреналиновая реакция (Гиперсимпатикотония):</b>\n"
            "• <b>АД:</b> ПОВЫШЕНО (140–180 мм рт. ст.).\n"
            "• <b>Пульс:</b> Тахикардия (100–140 уд/мин), тремор рук, тревога.\n"
            "• <b>Дыхание:</b> СВОБОДНОЕ! Бронхоспазма, стридора и хрипов НЕТ.\n"
            "• <b>Кожа:</b> Бледность, холодный пот. Сыпи и зуда НЕТ.\n"
            "• <b>Отек Квинке:</b> ОТСУТСТВУЕТ.\n"
            "• <b>Тактика:</b> СТОП инъекция, полусидя, глубокое дыхание. Проходит само за 10–15 мин. <b>Адреналин НЕ КОЛОТЬ!</b>\n\n"
            "<b>2. Истинный анафилактический шок:</b>\n"
            "• <b>АД:</b> РЕЗКО ПАДАЕТ (гипотония < 90/60 или коллапс).\n"
            "• <b>Дыхание:</b> Стридор, одышка, свист, отек гортани, ларингоспазм!\n"
            "• <b>Кожа:</b> Крапивница, яркая эритема, генерализованный зуд.\n"
            "• <b>Отек:</b> Отек губ, языка, век, лица (отек Квинке).\n"
            "• <b>Тактика:</b> СРОЧНО Адреналин 0.3–0.5 мг в/м в бедро!"
        )
    ),
    "pregnancy_protocol": EmergencyProtocol(
        key="pregnancy_protocol",
        title="🤰 Клинический протокол: Местная анестезия и лечение при беременности",
        short_indication="Выбор безопасного местного анестетика, дозировок и тактики у беременных и кормящих пациенток.",
        primary_drugs=[
            ("Лидокаин 2% с адреналином 1:100 000 (FDA B)", "До 4.4 мг/кг (консервативно макс 2–3 карпулы)", "Инфильтрационно / проводниково, аспирация"),
            ("Артикаин 4% с адреналином 1:200 000 (FDA C)", "До 5 мг/кг (макс 2-3 карпулы)", "Только со II триместра"),
            ("Парацетамол (FDA B)", "500 мг (макс 2-3 г/сут)", "Анальгетик выбора при беременности"),
        ],
        immediate_steps=[
            "1. Оптимальный период для стоматологического лечения: II триместр (14–28 недель). В I триместре — только неотложная помощь.",
            "2. Препарат 1-го выбора: Лидокаин 2% с эпинефрином 1:100 000 (Категория FDA B — наивысшая доказанная безопасность для плода).",
            "3. Артикаин 4% с эпинефрином 1:200 000 (FDA C) разрешен со II триместра (T1/2 = 25 мин, 95% связывание с белками крови минимизирует проникновение к плоду).",
            "4. Позиционирование в кресле во II и III триместрах: с легким наклоном/валиком под правый бок (поворот на ЛЕВЫЙ бок на 15°). Это предотвращает сдавление нижней полой вены (v. cava inferior) и внезапный аорто-кавальный коллапс!",
            "5. Аспирационная проба СТРОГО ОБЯЗАТЕЛЬНА перед каждым введением (исключить попадание в сосуд).",
            "6. Обезболивание после лечения: Парацетамол 500 мг (НПВП / Ибупрофен в III триместре СТРОГО ЗАПРЕЩЕН из-за риска преждевременного закрытия Баталлова протока у плода!)."
        ],
        contraindicated_actions=[
            "⛔ МЕПИВАКАИН 3% (СКАНДОНЕСТ) НЕ РЕКОМЕНДОВАН (медленный печеночный клиренс плода -> кумуляция и брадикардия плода)!",
            "⛔ ПРИЛОКАИН С ФЕЛИПРЕССИНОМ СТРОГО ЗАПРЕЩЕН (фелипрессин вызывает спазм сосудов плаценты и сокращения матки, прилокаин вызывает метгемоглобинемию)!",
            "⛔ НПВП (ИБУПРОФЕН, КЕТОРОЛАК, НИМЕСИЛ) В III ТРИМЕСТРЕ СТРОГО ЗАПРЕЩЕНЫ (вызывают легочную гипертензию плода и закрытие артериального протока)!"
        ],
        card_text=(
            "🤰 <b>Клинический протокол: Анестезия при беременности и лактации</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "<b>💊 1. Выбор местного анестетика:</b>\n"
            "• 🥇 <b>Препарат первого выбора:</b> Лидокаин 2% с адреналином 1:100 000 (Категория <b>FDA B</b> — золотой стандарт безопасности).\n"
            "• 🥈 <b>Артикаин 1:200 000 (Ультракаин Д-С):</b> Категория <b>FDA C</b> — разрешен во II и III триместрах. Минимальный переход через плаценту (связывание с белками 95%, распад в плазме за 25 мин).\n"
            "• ⛔ <b>Мепивакаин (Скандонест):</b> НЕ РЕКОМЕНДОВАН! Замедленный клиренс в печени плода вызывает кумуляцию и фетальную брадикардию.\n"
            "• ⛔ <b>Прилокаин / Фелипрессин:</b> ЗАПРЕЩЕН (тонус матки, метгемоглобинемия).\n\n"
            "<b>🛡 2. Тактика у кресла:</b>\n"
            "• <b>Оптимальное окно:</b> II триместр (14–28 недель).\n"
            "• <b>Положение:</b> Наклон на <b>левый бок на 15°</b> (профилактика сдавления нижней полой вены растущей маткой).\n"
            "• <b>Анальгезия дома:</b> Только <b>Парацетамол 500 мг</b>. Ибупрофен в III триместре строго противопоказан!"
        )
    ),
    "subcutaneous_emphysema": EmergencyProtocol(
        key="subcutaneous_emphysema",
        title="💨 SOS-Протокол: Подкожная эмфизема лица и шеи у кресла",
        short_indication="Нагнетание сжатого воздуха из турбины или пустера в канал, карман или рану. Отек и крепитация тканей лица.",
        primary_drugs=[
            ("Дексаметазон 4–8 мг", "4–8 мг (1–2 ампулы)", "В/м немедленно"),
            ("Амоксиклав 875/125 мг", "По 1 таб 2 раза в день (7 дней)", "Per os"),
            ("Клиндамицин 300 мг (при аллергии, анаэробный охват)", "По 1 капс 3 раза в день (7 дней)", "Per os (или Кларитромицин 500 мг + Метронидазол 500 мг)"),
            ("Ибупрофен 400 мг", "По 1 таб каждые 8 часов при боли", "Per os"),
        ],
        immediate_steps=[
            "1. СТОП ВОЗДУХ: Немедленно прекратить подачу сжатого воздуха из турбины и пустера!",
            "2. КАТЕГОРИЧЕСКИЙ ЗАПРЕТ МАССАЖА: Ни в коем случае не массировать и не давить на ткани (риск проталкивания воздуха в окологлоточное пространство и средостение — пневмомедиастинум)!",
            "3. Оценить пальпаторную крепитацию («хруст снега») и симметрию шеи/дна рта.",
            "4. Ввести Дексаметазон 4–8 мг в/м для купирования лавинообразного отека клетчатки лица.",
            "5. Назначить антибактериальное прикрытие (Амоксиклав 875/125 мг 2 р/д 7 дней) из-за заноса анаэробной флоры рта в фасциальные пространства.",
            "6. Оценить голос (осиплость) и глотание (дисфагия). При одышке, болях за грудиной — немедленный вызов СМП (112) и госпитализация в ЧЛХ/торакальный стационар!"
        ],
        contraindicated_actions=[
            "⛔ КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО массировать ткани лица и шеи (проталкивает воздух в средостение)!",
            "⛔ ЗАПРЕЩЕНО прогревать область отека или накладывать согревающие компрессы!",
            "⛔ ЗАПРЕЩЕНО разрешать пациенту натуживаться, сморкаться и кашлять с закрытым ртом!"
        ],
        card_text=(
            "💨 <b>SOS: Подкожная эмфизема лица и шеи у кресла врача</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "<i>Возникает при нагнетании сжатого воздуха пустером в канал/карман или работе турбиной в зоне разреза.</i>\n\n"
            "<b>1. Немедленные действия у кресла:</b>\n"
            "• 🛑 <b>НЕМЕДЛЕННО ПРЕКРАТИТЬ</b> подачу воздуха из турбины и пустера!\n"
            "• ⚠️ <b>МАССАЖ И ДАВЛЕНИЕ КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНЫ!</b> (риск проталкивания воздуха в средостение — пневмомедиастинум).\n"
            "• Оценить пальпаторную крепитацию («хруст сухого снега») и симметрию шеи/дна рта.\n\n"
            "<b>2. Противоотечная терапия (в кресле):</b>\n"
            "• <code>Дексаметазон 4–8 мг в/м</code> (или в/в) немедленно для снятия отека тканей.\n\n"
            "<b>3. Антибактериальное прикрытие (инфицирование клетчатки флорой рта):</b>\n"
            "• <code>Амоксиклав 875/125 мг по 1 таб 2 раза в день (7 дней)</code>\n"
            "• <i>При аллергии на пенициллины (нужно перекрытие анаэробов):</i> <code>Клиндамицин 300 мг по 1 капс 3 раза в день (7 дней)</code> (монотерапия кларитромицином не полностью перекрывает оральные анаэробы; альтернатива — Кларитромицин 500 мг 2 р/д + Метронидазол 500 мг 3 р/д).\n\n"
            "<b>4. Купирование боли:</b>\n"
            "• <code>Ибупрофен 400 мг по 1 таб каждые 8 часов</code>\n\n"
            "<b>5. Мониторинг и маршрутизация:</b>\n"
            "• Оценить голос (осиплость) и глотание (дисфагия).\n"
            "• ⚠️ При нарастании отека шеи, одышке или загрудинной боли — <b>срочный вызов СМП (112) и госпитализация в ЧЛХ/торакальный стационар!</b>\n"
            "• Пациенту: строгий запрет натуживаться, сморкаться, надувать щеки и кашлять с закрытым ртом 7–10 дней."
        )
    ),
    "sinus_perforation": EmergencyProtocol(
        key="sinus_perforation",
        title="🕳 SOS-Протокол: Перфорация дна гайморовой пазухи (ОАС / Соустье)",
        short_indication="Вскрытие верхнечелюстного синуса при удалении моляров/премоляров верхней челюсти или синус-лифтинге.",
        primary_drugs=[
            ("Амоксиклав 875/125 мг", "По 1 таб 2 раза в день (7 дней)", "Per os"),
            ("Ксилометазолин 0.1% (капли в нос)", "По 2-3 капли в носовой ход 3 р/д (5 дней)", "Интраназально на стороне перфорации"),
            ("Ибупрофен 400 мг", "По 1 таб каждые 8 часов", "Per os"),
            ("Лоратадин 10 мг", "По 1 таб 1 раз в день (5 дней)", "Per os"),
        ],
        immediate_steps=[
            "1. Диагностика: Носоротовая проба Вальсальвы (зажать нос пальцами и осторожно выдохнуть через нос — пузырьки крови/воздуха в лунке).",
            "2. КАТЕГОРИЧЕСКИ НЕ ЗОНДИРОВАТЬ лунку пуговчатым зондом (риск разрыва слизистой Шнайдера и проталкивания отломка в синус!).",
            "3. Осмотреть удаленный корень. Если апекс в пазухе — не кюретажить! Направить на КЛКТ и к ЧЛХ/ЛОР.",
            "4. Малый дефект (<2 мм): Ведение под кровяным сгустком. Гемостатическая губка (Альвостаз / Спонгостан) в устье, 8-образный шов Викрил 4-0 на десну.",
            "5. Дефект ≥2–5 мм: Пластика лунки щечным трапециевидным лоскутом по Рехрману (рассечение надкостницы у основания для безнатяжного сопоставления) с глухим ушиванием швами ПГА/Викрил 4-0.",
            "6. Назначить деконгестанты в нос (Ксилометазолин 0.1%) для дренажа соустья и антибиотик (Амоксиклав 875/125 мг 7 дней).",
            "7. Охранительный режим: Строгий запрет сморкаться 14 дней (чихать только с открытым ртом!), не пить через соломинку, не летать на самолете 14 дней."
        ],
        contraindicated_actions=[
            "⛔ КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО зондировать дно лунки зондом (прорывает слизистую Шнайдера)!",
            "⛔ КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО слепо выскабливать кюретажной ложкой корень, протолкнутый в пазуху!",
            "⛔ ЗАПРЕЩЕНО оставлять дефект ≥2 мм без глухого ушивания лоскутом (формируется стойкий свищ)!"
        ],
        card_text=(
            "🕳 <b>SOS: Перфорация дна гайморовой пазухи (ОАС / Ороантральное соустье)</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "<i>Осложнение при удалении 1.8–1.4, 2.8–2.4 или синус-лифтинге.</i>\n\n"
            "<b>1. Диагностика у кресла:</b>\n"
            "• <b>Носоротовая проба (Вальсальва):</b> зажать нос и осторожно выдохнуть через нос — пузырьки крови/воздуха в лунке.\n"
            "• 🛑 <b>ГЛУБОКОЕ ЗОНДИРОВАНИЕ ЛУНКИ ЗАПРЕЩЕНО!</b> (риск разрыва слизистой Шнайдера и проталкивания отломка в синус).\n"
            "• Осмотреть удаленный корень. Если апекс в пазухе — не кюретажить! Направить на КЛКТ и к ЧЛХ/ЛОР.\n\n"
            "<b>2. Хирургическая тактика по размеру дефекта:</b>\n"
            "• <b>Малый (<2 мм):</b> Ведение под кровяным сгустком. Гемостатическая губка (Альвостаз / Спонгостан) в устье, 8-образный шов <code>Викрил 4-0</code> на десну.\n"
            "• <b>Средний и крупный (≥2–5 мм):</b> Пластика лунки щечным трапециевидным лоскутом по Рехрману (рассечение надкостницы у основания лоскута для безнатяжного сопоставления) с глухим ушиванием швами <code>ПГА / Викрил 4-0</code>.\n\n"
            "<b>3. Назначения для копирования в МИС (в 1 тап):</b>\n"
            "• <b>Антибиотик:</b> <code>Амоксиклав 875/125 мг по 1 таб 2 раза в день (7 дней)</code>\n"
            "• <b>Капли в нос:</b> <code>Ксилометазолин 0.1% по 2–3 капли в ноздрю 3 раза в день (5 дней)</code> (дренирование естественного соустья пазухи, профилактика синусита).\n"
            "• <b>Обезболивание:</b> <code>Ибупрофен 400 мг по 1 таб каждые 8 часов</code>\n"
            "• <b>Антигистаминное:</b> <code>Лоратадин 10 мг по 1 таб 1 раз в день (5 дней)</code>\n\n"
            "<b>4. Охранительный режим пациента (Памятка):</b>\n"
            "• ⚠️ Строгий запрет сморкаться 14 дней (чихать строго с открытым ртом!).\n"
            "• Не пить через соломинку, не надувать щеки, исключить баню, авиаперелеты и бассейн на 14 дней."
        )
    )
}

def get_emergency_protocol(key: str) -> Optional[EmergencyProtocol]:
    """Возвращает протокол неотложной помощи по ключу (с поддержкой коротких клинических алиасов)."""
    k = key.lower().strip()
    if k in ("collapse", "syncope"):
        k = "syncope_collapse"
    elif k in ("hypertension", "crisis", "hypertensive"):
        k = "hypertensive_crisis"
    elif k in ("needle", "needle_break", "needle_breakage", "перелом", "игла"):
        k = "needle_breakage"
    elif k in ("adrenaline", "adrenaline_vs_allergy", "adrenaline_reaction", "дифдиагностика"):
        k = "adrenaline_reaction"
    elif k in ("pregnancy", "pregnant", "pregnancy_protocol", "беременность"):
        k = "pregnancy_protocol"
    elif k in ("emphysema", "subcutaneous_emphysema", "эмфизема", "воздух"):
        k = "subcutaneous_emphysema"
    elif k in ("sinus", "oac", "пазуха", "соустье", "sinus_perforation", "перфорация"):
        k = "sinus_perforation"
    return EMERGENCY_PROTOCOLS.get(k)



def calculate_cumulative_remaining_dose(
    weight_kg: float,
    injected_summary: Dict[str, float],
    target_drug_key: str = "articaine_100",
    is_cardiac: bool = False,
    age_years: Optional[float] = None,
) -> str:
    """
    Расчет остаточной безопасной дозы при комбинации анестетиков (кумулятивная токсичность).
    Основан на правиле аддитивной токсичности (суммирование долей максимальной дозы каждого анестетика).
    """
    if weight_kg is None or not isinstance(weight_kg, (int, float)) or not math.isfinite(weight_kg) or weight_kg <= 0:
        return "⛔ <i>Не указана или некорректна масса тела пациента для расчета кумулятивной дозы.</i>"
    target_drug = DRUG_CATALOG.get(target_drug_key, DRUG_CATALOG["articaine_100"])
    pediatric = weight_kg < 40.0 or (age_years is not None and age_years < 14.0)

    # Жёсткие педиатрические стоп-факторы (Rule 12.1): не рассчитываем запрещённый добор артикаина/бупивакаина.
    if target_drug.key.startswith("articaine") and (weight_kg < 15.0 or (age_years is not None and age_years < 4.0)):
        mepi_max_mg = weight_kg * 4.4
        mepi_safe_carp = math.floor(mepi_max_mg / 54.0)
        return (
            "⛔ <b>СТОП: ДОБОР 4% АРТИКАИНА ПРОТИВОПОКАЗАН (0 карпул)!</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            f"• Пациент: масса тела <b>{weight_kg:g} кг</b>"
            f"{f', возраст {age_years:g} лет' if age_years is not None else ''}.\n"
            "• По инструкции МЗ РФ 4% артикаин противопоказан детям <b>до 4 лет (&lt; 15 кг)</b>.\n"
            f"• Альтернатива (при отсутствии уже введённой токсической дозы): <b>Мепивакаин 3%</b> — "
            f"предел 4.4 мг/кг = {mepi_max_mg:.1f} мг (<b>{mepi_safe_carp} полных карпул</b>, округление ВНИЗ)."
        )
    if target_drug.key == "bupivacaine_05" and (weight_kg < 40.0 or (age_years is not None and age_years < 12.0)):
        return (
            "⛔ <b>СТОП: ДОБОР 0.5% БУПИВАКАИНА ПРОТИВОПОКАЗАН (0 карпул)!</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            f"• Пациент: масса тела <b>{weight_kg:g} кг</b>"
            f"{f', возраст {age_years:g} лет' if age_years is not None else ''}.\n"
            "• Бупивакаин строго противопоказан детям <b>до 12 лет (&lt; 40 кг)</b> из-за высокой кардиотоксичности."
        )

    # 1. Считаем суммарно израсходованную долю токсического лимита
    fraction_used = 0.0
    epinephrine_used_mg = 0.0
    details = []

    for drug_k, carp_count in injected_summary.items():
        if carp_count <= 0:
            continue
        d = DRUG_CATALOG.get(drug_k)
        if not d:
            continue
        mg_kg_norm = d.max_mg_per_kg_child if pediatric else d.max_mg_per_kg_adult
        drug_effective_ceiling = min(weight_kg * mg_kg_norm, d.absolute_max_mg_adult)
        mg_injected = carp_count * d.mg_per_carpule
        epi_injected = carp_count * d.mg_epinephrine_per_carpule

        part_fraction = mg_injected / drug_effective_ceiling if drug_effective_ceiling > 0 else 1.0
        fraction_used += part_fraction
        epinephrine_used_mg += epi_injected

        details.append(f"• Введено <b>{d.generic_name}</b>: {carp_count:g} карп. ({mg_injected:g} мг) = <b>{part_fraction * 100:.1f}%</b> предела")

    # 2. Расчет остатка для целевого препарата
    target_mg_kg = target_drug.max_mg_per_kg_child if pediatric else target_drug.max_mg_per_kg_adult
    target_max_mg = min(weight_kg * target_mg_kg, target_drug.absolute_max_mg_adult)

    remaining_fraction = max(0.0, 1.0 - fraction_used)
    remaining_safe_mg = remaining_fraction * target_max_mg
    safe_carpules_by_drug = math.floor(remaining_safe_mg / target_drug.mg_per_carpule) if target_drug.mg_per_carpule > 0 else 0

    # 3. Контроль остатка адреналина
    epi_limit = EPINEPHRINE_MAX_CARDIAC_MG if is_cardiac else EPINEPHRINE_MAX_HEALTHY_MG
    remaining_epi_mg = max(0.0, epi_limit - epinephrine_used_mg)
    hit_epi = False

    if target_drug.mg_epinephrine_per_carpule > 0:
        safe_carpules_by_epi = math.floor(remaining_epi_mg / target_drug.mg_epinephrine_per_carpule)
        final_safe_carpules = min(safe_carpules_by_drug, safe_carpules_by_epi)
        if safe_carpules_by_epi < safe_carpules_by_drug:
            hit_epi = True
    else:
        final_safe_carpules = safe_carpules_by_drug

    res_lines = [
        f"🧮 <b>Кумулятивный расчет безопасной дозы (Вес: {weight_kg:g} кг)</b>",
        "━━━━━━━━━━━━━━━━━━━━━",
        "<b>Введенные препараты:</b>",
        *details,
        f"\n📊 <b>Суммарная токсическая нагрузка:</b> <b>{fraction_used * 100:.1f}%</b> от допустимого лимита."
    ]

    if fraction_used >= 1.0:
        res_lines.append(
            "\n⛔ <b>СТОП! ТОКСИЧЕСКИЙ ПРЕДЕЛ ИСЧЕРПАН НА 100%!</b>\n"
            "Введение дополнительных доз местных анестетиков КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО из-за риска системной токсичности (LAST)!"
        )
    else:
        res_lines.append(f"• Остаточный запас токсической безопасности: <b>{remaining_fraction * 100:.1f}%</b>")
        res_lines.append(f"\n💉 <b>Разрешено дополнительно ввести ({target_drug.generic_name}):</b>")
        res_lines.append(f"• По веществу: до <b>{remaining_safe_mg:.1f} мг</b> (до {safe_carpules_by_drug} карпул)")
        if target_drug.mg_epinephrine_per_carpule > 0:
            res_lines.append(f"• По адреналину: остаток <b>{remaining_epi_mg * 1000:.0f} мкг</b> (лимит {epi_limit * 1000:.0f} мкг)")
            if hit_epi:
                res_lines.append(f"• ⚠️ Лимит ограничен адреналином: <b>СТРОГО НЕ БОЛЕЕ {final_safe_carpules} КАРПУЛ!</b>")
        res_lines.append(f"• 🛡 <b>Итоговый безопасный объем:</b> <b>до {final_safe_carpules} карпул</b>")

    return "\n".join(res_lines)


def extract_canonical_tooth(text: str) -> Optional[int]:
    """
    Извлекает канонический номер зуба по системе FDI (постоянные 11-48, молочные 51-85).
    Защищен от ложного совпадения с весом (70 кг), давлением (120/80), дозировками и процентами.
    """
    if not text:
        return None
    # 1. Поиск с префиксными маркерами: зуб 46, зуба 16, #36, FDI 26
    m = re.search(r'(?i)(?:зуб[а-яё]*|fdi|#|сегмент)\s*([1-8][1-8])\b', text)
    if m:
        val = int(m.group(1))
        if 11 <= val <= 48 or 51 <= val <= 85:
            return val
    # 2. Поиск с постфиксными маркерами: 46 зуб, 36 tooth, 26 fdi
    m2 = re.search(r'(?i)\b([1-8][1-8])\s*(?:зуб[а-яё]*|tooth|fdi)\b', text)
    if m2:
        val = int(m2.group(1))
        if 11 <= val <= 48 or 51 <= val <= 85:
            return val
    # 3. Изолированный номер зуба FDI, если рядом нет единиц измерения веса, давления, процентов
    clean = re.sub(r'\b\d+(?:[.,]\d+)?\s*(?:кг|kg|кило|г|g|мл|ml|%|мг|mg|мм|mm|карпул[а-яё]*)\b', ' ', text, flags=re.IGNORECASE)
    clean = re.sub(r'\b\d{2,3}\s*[/\\|\-]\s*\d{2,3}\b', ' ', clean)
    m3 = re.search(r'\b([1-4][1-8]|[5-8][1-5])\b', clean)
    if m3:
        return int(m3.group(1))
    return None
