# -*- coding: utf-8 -*-
"""
chairside_tools.py — Клинические chairside-инструменты прямого действия у кресла врача.

Функционал:
1. Интерактивная клавиатура FDI 11-48 зубов (анатомия, MB2, опасные зоны).
2. Торк и RPM для эндо-систем (ProTaper, WaveOne, SOCO, Rogin, Denco, VDW Rotate).
3. Экстренная анестезия (буферизация 8.4% содой, Гоу-Гейтс, Акинози, интраоссальная).
4. Протокол сепарации инструментов (Bypass vs извлечение, платформа, ультразвук).
5. 1-Tap расчет фармакотерапии (антибиотики, аллергии, НПВП, дексаметазон).
6. Экспресс-консилиум «Спасать или удалять?» (биомеханические критерии).
7. AAE Endodontic Case Difficulty Calculator (триаж сложности по стандартам AAE).
"""

from dataclasses import dataclass
import html
import logging
import math
import re
from typing import Any, Dict, List, Optional, Tuple

from telethon import Button

import anesthesia_calc as ac

try:
    from clinical_gnathology_phonetics import (
    get_phonetic_test_chairside_card,
    format_vdr_vdo_protocol_card,
    format_fv_test_card,
    format_s_test_card,
    format_lisping_etiology_card,
    format_i_test_card,
    format_pound_line_card,
)
except ImportError:
    def get_phonetic_test_chairside_card() -> str:
        return "🗣 Протокол фонетических проб временно недоступен."

logger = logging.getLogger("chairside_tools")


# ==============================================================================
# 1. БАЗА ДАННЫХ ЭНДОДОНТИЧЕСКИХ СИСТЕМ: ТОРК, СКОРОСТЬ, КИНЕМАТИКА
# ==============================================================================

@dataclass(frozen=True)
class FileSpec:
    name: str
    size_taper: str
    rpm: int
    torque: float  # N*cm
    motion: str    # Continuous / Reciprocating / Adaptive
    angles: str    # CCW / CW angles if reciprocating
    notes: str


ENDO_FILE_CATALOG: Dict[str, Dict[str, Any]] = {
    "protaper_ultimate": {
        "brand": "Dentsply Sirona",
        "system_name": "ProTaper Ultimate",
        "motion": "Continuous Rotation",
        "standard_rpm": 400,
        "standard_torque": "1.5 – 3.0",
        "files": [
            FileSpec("Slider", "16/.02", 400, 1.5, "Continuous", "", "Ковровый путь (Glide path), М-Wire"),
            FileSpec("Shaper", "20/.04v", 400, 2.5, "Continuous", "", "Коронковое расширение, Gold heat treatment"),
            FileSpec("F1 (Yellow)", "20/.07v", 400, 3.0, "Continuous", "", "Финишер апикальный малый"),
            FileSpec("F2 (Red)", "25/.08v", 400, 3.0, "Continuous", "", "Финишер универсальный основной"),
            FileSpec("F3 (Blue)", "30/.09v", 400, 3.0, "Continuous", "", "Финишер широкий/деструктивный апекс"),
            FileSpec("FX (Deep Red)", "35/.12v", 400, 3.0, "Continuous", "", "Для широких устьев и овальных каналов"),
            FileSpec("FXL", "50/.10v", 400, 3.0, "Continuous", "", "Для очень широких прямых каналов"),
        ],
        "tip": "При вращении не давить апикально! Легкие клюющие движения (pecking motion) амплитудой 1-2 мм. Чистить лезвия после 3 движений."
    },
    "waveone_gold": {
        "brand": "Dentsply Sirona",
        "system_name": "WaveOne Gold",
        "motion": "Reciprocating (Реципрок)",
        "standard_rpm": 350,
        "standard_torque": "Режим WAVEONE ALL",
        "files": [
            FileSpec("Small (Yellow)", "20/.07", 350, 4.0, "Reciprocating", "CCW 150° / CW 30°", "Для узких, сильно кальцинированных каналов"),
            FileSpec("Primary (Red)", "25/.07", 350, 4.0, "Reciprocating", "CCW 150° / CW 30°", "Базовый рабочий инструмент в 80% каналов"),
            FileSpec("Medium (Green)", "35/.06", 350, 4.0, "Reciprocating", "CCW 150° / CW 30°", "Для широких прямых каналов (передние зубы, клыки)"),
            FileSpec("Large (White)", "45/.05", 350, 4.0, "Reciprocating", "CCW 150° / CW 30°", "Для несформированных или очень широких каналов"),
        ],
        "tip": "Использовать ТОЛЬКО в реципрокном режиме мотора (WAVEONE ALL). 3 клюющих движения -> извлечение -> обильная ирригация NaOCl -> чистка файла."
    },
    "soco_sc_pro": {
        "brand": "SOCO (Китай)",
        "system_name": "SOCO SC / SC Pro",
        "motion": "Continuous Rotation",
        "standard_rpm": 350,
        "standard_torque": "1.5 – 1.8",
        "files": [
            FileSpec("Orifice Opener", "08/17", 350, 2.0, "Continuous", "", "Коронковое устьевое расширение (желтое кольцо)"),
            FileSpec("Path File", "02/19", 350, 1.5, "Continuous", "", "Ковровый путь (белое кольцо)"),
            FileSpec("SC1", "04/20", 350, 1.5, "Continuous", "", "Первичная обработка (желтое кольцо)"),
            FileSpec("SC2", "04/25", 350, 1.8, "Continuous", "", "Базовый мастер-файл (красное кольцо)"),
            FileSpec("SC3", "06/25", 350, 1.8, "Continuous", "", "Конусное формирование (красное кольцо)"),
            FileSpec("SC4", "04/30", 350, 1.8, "Continuous", "", "Апикальное расширение (синее кольцо)"),
            FileSpec("SC5", "04/35", 350, 1.8, "Continuous", "", "Широкий апекс (зеленое кольцо)"),
        ],
        "tip": "ВНИМАНИЕ: Сплав очень мягкий (термообработка памяти формы)! Торк НЕ БОЛЕЕ 1.8 N·cm! При малейшем раскручивании витков — немедленно в утиль."
    },
    "vdw_rotate": {
        "brand": "VDW (Германия)",
        "system_name": "VDW Rotate",
        "motion": "Continuous Rotation",
        "standard_rpm": 350,
        "standard_torque": "2.0 – 2.3",
        "files": [
            FileSpec("Orifice Opener", "25/.08", 300, 2.0, "Continuous", "", "Устьевое раскрытие (19 мм)"),
            FileSpec("Glide Path", "15/.04", 300, 2.0, "Continuous", "", "Ковровый путь после ручного #10 K-файла"),
            FileSpec("Master 25.04", "25/.04", 350, 2.3, "Continuous", "", "Для узких и сильно искривленных каналов"),
            FileSpec("Master 25.06", "25/.06", 350, 2.3, "Continuous", "", "Стандартный канал (оптимальная ирригация)"),
            FileSpec("Finisher 30.04", "30/.04", 350, 2.0, "Continuous", "", "Апикальный финиш для искривлений"),
            FileSpec("Finisher 35.04", "35/.04", 350, 2.3, "Continuous", "", "Широкий апекс"),
        ],
        "tip": "Термообработанный NiTi Blue. Высокая гибкость. Обороты 350 RPM. Не задерживать инструмент на рабочей длине более 1 секунды."
    },
    "reciproc_blue": {
        "brand": "VDW (Германия)",
        "system_name": "Reciproc Blue",
        "motion": "Reciprocating (Реципрок)",
        "standard_rpm": 300,
        "standard_torque": "Режим RECIPROC ALL",
        "files": [
            FileSpec("R25 (Red)", "25/.08", 300, 4.0, "Reciprocating", "CCW 150° / CW 30°", "Мастер-файл в большинстве каналов"),
            FileSpec("R40 (Black)", "40/.06", 300, 4.0, "Reciprocating", "CCW 150° / CW 30°", "Для средних и широких каналов"),
            FileSpec("R50 (Yellow)", "50/.05", 300, 4.0, "Reciprocating", "CCW 150° / CW 30°", "Для очень широких несформированных каналов"),
        ],
        "tip": "Режим RECIPROC ALL. Синий оксидный слой дает сверхгибкость — можно предварительно изгибать перед введением в канал!"
    },
    "rogin_super": {
        "brand": "Rogin Dental",
        "system_name": "Rogin Super Files / Niti Flex",
        "motion": "Continuous Rotation",
        "standard_rpm": 300,
        "standard_torque": "1.5 – 2.0",
        "files": [
            FileSpec("SX", "19/.04v", 300, 2.0, "Continuous", "", "Устьевик"),
            FileSpec("S1 (Purple)", "17/.02v", 300, 1.5, "Continuous", "", "Коронковые 2/3"),
            FileSpec("S2 (White)", "20/.04v", 300, 1.5, "Continuous", "", "Средняя треть"),
            FileSpec("F1 (Yellow)", "20/.07", 300, 1.8, "Continuous", "", "Апикальная треть"),
            FileSpec("F2 (Red)", "25/.08", 300, 2.0, "Continuous", "", "Апикальный мастер-файл"),
            FileSpec("F3 (Blue)", "30/.09", 300, 2.0, "Continuous", "", "Финишер широкий"),
        ],
        "tip": "Бюджетный клон ProTaper. Торк держать строго 1.5-2.0 N·cm. Избегать работы всухую!"
    },
    "denco_super": {
        "brand": "Denco Medical",
        "system_name": "Denco Super Files III / Blue",
        "motion": "Continuous Rotation",
        "standard_rpm": 350,
        "standard_torque": "1.5 – 2.0",
        "files": [
            FileSpec("SX", "19/.04", 350, 2.0, "Continuous", "", "Устьевик 19 мм"),
            FileSpec("S1", "18/.02", 350, 1.5, "Continuous", "", "Glide path"),
            FileSpec("S2", "20/.04", 350, 1.5, "Continuous", "", "Формирование"),
            FileSpec("F1", "20/.07", 350, 1.8, "Continuous", "", "Апекс малый"),
            FileSpec("F2", "25/.08", 350, 2.0, "Continuous", "", "Основной мастер"),
        ],
        "tip": "Blue heat-treatment. Скорость 350 RPM. Максимальный угол изгиба до 45°."
    },
    "edgetaper_platinum": {
        "brand": "EdgeEndo (США)",
        "system_name": "EdgeTaper Platinum",
        "motion": "Continuous Rotation",
        "standard_rpm": 300,
        "standard_torque": "2.0 – 3.0",
        "files": [
            FileSpec("EdgeTaper F1", "20/.07", 300, 2.5, "Continuous", "", "FireWire NiTi сплав"),
            FileSpec("EdgeTaper F2", "25/.08", 300, 3.0, "Continuous", "", "Базовый мастер"),
            FileSpec("EdgeTaper F3", "30/.09", 300, 3.0, "Continuous", "", "Апикальное расширение"),
        ],
        "tip": "Сплав FireWire практически не имеет пружинного эффекта (zero bounce-back). Не выпрямляет изогнутые каналы."
    },
    "xp_endo_shaper": {
        "brand": "FKG Dentaire (Швейцария)",
        "system_name": "XP-endo Shaper / Finisher",
        "motion": "Continuous Rotation (High Speed)",
        "standard_rpm": 1000,
        "standard_torque": "1.0",
        "files": [
            FileSpec("XP-endo Shaper", "30/.04 (expands)", 800, 1.0, "Continuous", "", "MaxWire сплав: в канале при 37°C расширяется в змеевидную форму"),
            FileSpec("XP-endo Finisher", "25/.00", 800, 1.0, "Continuous", "", "Удаление биопленки и дезинфекция с NaOCl, 1 мин"),
        ],
        "tip": "ВНИМАНИЕ! Высокая скорость: 800–1000 RPM, но МИНИМАЛЬНЫЙ торк: 1.0 N·cm! Охлаждать лезвием холодом перед введением (мартенсит)."
    }
}


def lookup_file_system(query: str) -> Optional[Dict[str, Any]]:
    """Поиск эндодонтической системы по ключевым словам или коду."""
    q = query.lower().strip()
    aliases = {
        "protaper": "protaper_ultimate",
        "протейпер": "protaper_ultimate",
        "ultimate": "protaper_ultimate",
        "waveone": "waveone_gold",
        "вейван": "waveone_gold",
        "вейвон": "waveone_gold",
        "soco": "soco_sc_pro",
        "соко": "soco_sc_pro",
        "sc pro": "soco_sc_pro",
        "rotate": "vdw_rotate",
        "ротейт": "vdw_rotate",
        "reciproc": "reciproc_blue",
        "реципрок": "reciproc_blue",
        "rogin": "rogin_super",
        "роджин": "rogin_super",
        "рогин": "rogin_super",
        "denco": "denco_super",
        "денко": "denco_super",
        "edgetaper": "edgetaper_platinum",
        "edge": "edgetaper_platinum",
        "xp-endo": "xp_endo_shaper",
        "хп эндо": "xp_endo_shaper",
        "shaper": "xp_endo_shaper",
    }
    for k, v in aliases.items():
        if k in q:
            return ENDO_FILE_CATALOG.get(v)
    for sys_key, data in ENDO_FILE_CATALOG.items():
        if sys_key in q or data["system_name"].lower() in q or data["brand"].lower() in q:
            return data
    return None


def format_file_system_card(data: Dict[str, Any]) -> str:
    """Форматирует компактную карточку для моментального вывода у кресла."""
    lines = [
        f"⚙️ <b>{html.escape(data['system_name'])}</b> ({html.escape(data['brand'])})",
        "━━━━━━━━━━━━━━━━━━━━━",
        f"🔄 <b>Кинематика:</b> {html.escape(data['motion'])}",
        f"⚡ <b>Базовые обороты (RPM):</b> <code>{data['standard_rpm']} об/мин</code>",
        f"🎛 <b>Рекомендуемый торк:</b> <code>{data['standard_torque']} N·cm</code>",
        "",
        "<b>📋 Спецификация инструментов пачки:</b>"
    ]
    for f in data["files"]:
        ang = f" | {f.angles}" if f.angles else ""
        lines.append(
            f"• <b>{html.escape(f.name)}</b> ({f.size_taper}): <code>{f.rpm} RPM / {f.torque} N·cm</code>{ang}\n"
            f"  └ <i>{html.escape(f.notes)}</i>"
        )
    lines.append("")
    lines.append(f"💡 <b>Chairside Совет:</b> {html.escape(data['tip'])}")
    return "\n".join(lines)


# ==============================================================================
# 1.1. ПРОТОКОЛЫ АДГЕЗИВНОЙ И ПОЛУАДГЕЗИВНОЙ ФИКСАЦИИ (CEMENTATION & BONDING)
# ==============================================================================

@dataclass(frozen=True)
class CementationProtocol:
    material_key: str
    material_name: str
    etching_agent: str
    etching_time: str
    cleaning_protocol: str
    priming_protocol: str
    tooth_prep: str
    recommended_cement: str
    strict_prohibitions: str
    mis_snippet: str
    chairside_tip: str


CEMENTATION_PROTOCOLS: Dict[str, CementationProtocol] = {
    "emax": CementationProtocol(
        material_key="emax",
        material_name="Дисиликат лития (IPS e.max CAD / Press, LiSi)",
        etching_agent="Плавиковая кислота 4.5%–5% (HF, Hydrofluoric acid; 9% — для полевошпатной керамики)",
        etching_time="Строго 20 секунд (не перетравливать!)",
        cleaning_protocol="Промыть водой 60 сек + ультразвуковая ванна в 96% спирте или дистиллированной воде 3–5 мин (удаление солей фторсиликата).",
        priming_protocol="Силан (Silane) 60 секунд -> высушивание теплым воздухом 50°C (активация мостиков Si-O-Si).",
        tooth_prep="Селективное или тотальное травление 37% H3PO4 (эмаль 30 сек, дентин 15 сек) -> смыть -> не пересушивать дентин -> адгезив (OptiBond FL / Clearfil SE Bond / Prime&Bond).",
        recommended_cement="Композитный цемент двойного отверждения (Variolink Esthetic DC, Panavia V5, RelyX Ultimate) или светового (для виниров <0.8 мм: Variolink LC).",
        strict_prohibitions="⛔ <b>КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО пескоструить E.max оксидом алюминия (корундом Al2O3)!</b> Создает микротрещины, концентраторы напряжений и фазовые дефекты, приводящие к расколу реставрации. Травление HF более 20 сек ослабляет стеклокерамику.",
        mis_snippet="Протокол фиксации E.max: HF 5% 20 сек -> промыть 60 сек -> спирт UZ 3 мин -> Силан 60 сек + теплый воздух 50°C. Зуб: селективное протравливание 37% H3PO4 (эмаль 30с, дентин 15с) -> бонд -> фиксация на Variolink Esthetic DC. Полимеризация 20с с каждой поверхности под глицерином DeOx.",
        chairside_tip="После примерки слюнные белки нейтрализуются 37% H3PO4 20 сек (очистка) или Ivoclean, затем ОБЯЗАТЕЛЬНО наносится свежий слой силана!"
    ),
    "zirconia": CementationProtocol(
        material_key="zirconia",
        material_name="Диоксид циркония (ZrO2 — 3Y-TZP, 4Y, 5Y / Prettau / Katana)",
        etching_agent="Механическая микроабразия оксидом алюминия Al2O3 50 мкм (HF НЕ действует!)",
        etching_time="10–15 секунд под давлением 1.5–2.0 бар (дистанция 10 мм)",
        cleaning_protocol="Очистка от слюны после примерки: Ivoclean / ZirClean на 20 секунд -> смыть водой. (H3PO4 ЗАПРЕЩЕНА!).",
        priming_protocol="Праймер с 10-MDP мономером (Z-Prime Plus, Clearfil Ceramic Primer Plus, Monobond Plus) 60 секунд -> высушить воздухом (связь P-O-Zr).",
        tooth_prep="Деликатная очистка дентина пемзой без масел или пескоструй глицином/Al2O3 27 мкм. При самоадгезивных цементах протравка дентина не требуется.",
        recommended_cement="Самоадгезивный композитный цемент (RelyX U200, RelyX Universal) или адгезивный цемент с MDP-праймером (Panavia V5, Multilink Automix).",
        strict_prohibitions="⛔ <b>КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО травление плавиковой кислотой (HF)</b> — цирконий химически не содержит стеклофазы и HF его НЕ протравливает!\n⛔ <b>ЗАПРЕЩЕНА очистка циркония ортофосфорной кислотой (H3PO4)</b> после примерки — фосфаты блокируют оксидные центры ZrO2 и обнуляют связь с 10-MDP праймером!",
        mis_snippet="Протокол фиксации ZrO2 (APC): Пескоструй Al2O3 50 мкм, 1.5-2.0 бар -> очистка Ivoclean 20с -> праймер с 10-MDP (Z-Prime Plus / Clearfil Ceramic Primer) 60с -> фиксация на Panavia V5 / RelyX U200. Контроль посадки, удаление излишков, полимеризация 20с под глицерином.",
        chairside_tip="APC-протокол проф. Маркуса Блатца (Air-abrasion + Primer MDP + Composite) обеспечивает прочность сцепления циркония свыше 30–40 МПа."
    ),
    "feldspathic": CementationProtocol(
        material_key="feldspathic",
        material_name="Полевошпатная керамика (Feldspathic / Виниры на огнеупоре / Empress)",
        etching_agent="Плавиковая кислота 9%–10% (HF)",
        etching_time="60–90 секунд (высокая доля стеклофазы требует глубокого микрорельефа)",
        cleaning_protocol="Смывание водой 60 секунд, ультразвуковая ванна с 96% спиртом 3 минуты, сушка.",
        priming_protocol="Силан (Silane) 60 секунд -> прогрев теплым воздухом 50°C (или в печи 100°C 1 мин) для формирования устойчивой силоксановой сетки.",
        tooth_prep="Тотальное протравливание эмали 37% H3PO4 30 секунд. Нанесение наполненного бонда (OptiBond FL) без полимеризации перед посадкой винира.",
        recommended_cement="Светоотверждаемый композитный цемент высокой стабильности цвета (Variolink Esthetic LC, Choice 2, RelyX Veneer).",
        strict_prohibitions="⛔ <b>КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО использовать цементы двойного отверждения с третичными аминами</b> под тонкие полевошпатные виниры (неминуемое потемнение краев через 12–24 мес!).",
        mis_snippet="Протокол фиксации полевошпатного винира: HF 9% 90 сек -> промыть 60 сек -> спирт UZ 3 мин -> Силан 60 сек + сушка 50°C. Эмаль: H3PO4 37% 30с -> бонд OptiBond FL. Фиксация на световой композитный цемент Variolink Esthetic LC. Полимеризация 40с на грань под DeOx.",
        chairside_tip="Полевошпатная керамика — эталон эстетики для виниров, но требует работы строго в пределах эмали (ретенция к эмали > 30 МПа)."
    ),
    "metal_ceramic": CementationProtocol(
        material_key="metal_ceramic",
        material_name="Металлокерамика и литые сплавы (КХС, золото, кобальт-хром)",
        etching_agent="Пескоструй оксидом алюминия Al2O3 50–110 мкм",
        etching_time="15 секунд под давлением 2.5–3.0 бар до матового блеска",
        cleaning_protocol="Пароструйная или ультразвуковая очистка в спирте 3 мин.",
        priming_protocol="Праймер для металла (Alloy Primer / Metal Primer / Monobond Plus) при использовании адгезивных цементов.",
        tooth_prep="Очистка культи пемзой, дезинфекция 2% хлоргексидином 30 сек, смыть, оставить дентин слегка влажным.",
        recommended_cement="Стеклоиономерный цемент модифицированный смолой (Fuji Plus, RelyX Luting) или самоадгезивный композитный цемент (RelyX U200).",
        strict_prohibitions="⛔ <b>ЗАПРЕЩЕНО пересушивать культю перед СИЦ</b> (вызывает постоперационную чувствительность и гибель одонтобластов).",
        mis_snippet="Протокол фиксации МК: Пескоструй внутренней поверхности каркаса Al2O3 50 мкм -> обезжиривание спиртом. Культя: 2% CHX 30с -> влажный дентин -> замешивание Fuji Plus / RelyX U200 -> посадка, прикусной валик на 3 мин -> удаление излишков цемента по экватору.",
        chairside_tip="При достаточной высоте культи (>=4 мм) и конусности стенок <=6° надежную ретенцию обеспечивает классический Fuji Plus."
    ),
    "composite_inlay": CementationProtocol(
        material_key="composite_inlay",
        material_name="Композитные вкладки / Onlay / Оверлей (лабораторный композит)",
        etching_agent="Пескоструйная обработка Al2O3 27–50 мкм",
        etching_time="5–10 секунд под давлением 1.5–2.0 бар",
        cleaning_protocol="Промыть водой, ультразвуковая ванна в спирте 3 мин.",
        priming_protocol="Силан 60 секунд (для сцепления с наполнителем) + ненаполненная смола / бонд без полимеризации.",
        tooth_prep="Селективное/тотальное травление H3PO4 (эмаль 30с, дентин 15с) -> бонд 4/5 поколения (OptiBond FL / Clearfil SE).",
        recommended_cement="Композитный цемент двойного отверждения (Variolink DC, Panavia V5) или разогретый композит.",
        strict_prohibitions="⛔ <b>Плавиковая кислота HF НЕ протравливает полимерную матрицу композита!</b> Только микропескоструй Al2O3.",
        mis_snippet="Протокол фиксации композитной вкладки: Пескоструй Al2O3 50 мкм 2.0 бар -> Силан 60 сек -> бонд OptiBond FL. Полость: 37% H3PO4 (эмаль 30с, дентин 15с) -> OptiBond FL -> фиксация на Variolink Esthetic DC. Полимеризация 20с с каждой стороны под слоем DeOx.",
        chairside_tip="Разогретый до 55°C реставрационный композит обеспечивает минимальную толщину шва и максимальную монолитность реставрации."
    )
}

def get_cementation_protocol(key: str) -> Optional[CementationProtocol]:
    clean_k = key.lower().strip()
    aliases = {
        "e.max": "emax", "емакс": "emax", "е.макс": "emax", "дисиликат": "emax", "лиси": "emax", "disilicate": "emax",
        "zirconia": "zirconia", "циркон": "zirconia", "цирконий": "zirconia", "диоксид циркония": "zirconia", "zro2": "zirconia", "prettau": "zirconia",
        "feldspathic": "feldspathic", "полевой": "feldspathic", "шпат": "feldspathic", "полевошпатная": "feldspathic", "винир": "feldspathic", "empress": "feldspathic",
        "мк": "metal_ceramic", "металлокерамика": "metal_ceramic", "кхс": "metal_ceramic", "металл": "metal_ceramic",
        "вкладка": "composite_inlay", "онлей": "composite_inlay", "оверлей": "composite_inlay", "inlay": "composite_inlay", "onlay": "composite_inlay"
    }
    resolved = aliases.get(clean_k, clean_k)
    return CEMENTATION_PROTOCOLS.get(resolved)

def format_cementation_card(p: CementationProtocol) -> str:
    return (
        f"💎 <b>Протокол фиксации: {html.escape(p.material_name)}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"🧪 <b>Подготовка реставрации:</b>\n"
        f"• <b>Травление / пескоструй:</b> {html.escape(p.etching_agent)}\n"
        f"• <b>Экспозиция:</b> <code>{html.escape(p.etching_time)}</code>\n"
        f"• <b>Очистка:</b> {html.escape(p.cleaning_protocol)}\n"
        f"• <b>Силанизация / Прайминг:</b> {html.escape(p.priming_protocol)}\n\n"
        f"🦷 <b>Подготовка зуба (эмаль / дентин):</b>\n"
        f"• {html.escape(p.tooth_prep)}\n\n"
        f"🧴 <b>Рекомендуемый цемент:</b>\n"
        f"• <b>{html.escape(p.recommended_cement)}</b>\n\n"
        f"{p.strict_prohibitions}\n\n"
        f"📋 <b>ДЛЯ КОПИРОВАНИЯ В МИС (в 1 тап):</b>\n"
        f"<code>{html.escape(p.mis_snippet)}</code>\n\n"
        f"💡 <b>Chairside Совет:</b> {html.escape(p.chairside_tip)}"
    )


# ==============================================================================
# 1.2. ПРЕПАРИРОВАНИЕ: CHAMFER VS VERTIPREP (УСТУП VS БЕЗ УСТУПА / B.O.P.T.)
# ==============================================================================

@dataclass(frozen=True)
class PrepProtocol:
    prep_key: str
    prep_name: str
    geometry_and_depth: str
    indications: str
    contraindications: str
    ferrule_requirement: str
    biologic_width_rules: str
    recommended_burs: str
    impression_and_temp: str
    mis_snippet: str
    clinical_pearl: str


PREP_PROTOCOLS: Dict[str, PrepProtocol] = {
    "chamfer": PrepProtocol(
        prep_key="chamfer",
        prep_name="Chamfer (Закругленный желобоватый уступ)",
        geometry_and_depth="Глубина уступа 0.8–1.2 мм, внутренний угол закруглен (90–120°), угол конвергенции осевых стенок 4°–6°.",
        indications="Одиночные коронки и мосты из дисиликата лития (E.max), диоксида циркония с вестибулярным нанесением, металлокерамики. Интактный пародонт, четкий экватор зуба, наддесневое или парагингивальное препарирование.",
        contraindications="Зубы с критическим дефицитом коронкового дентина, разрушением корня глубже 2 мм под десну, обнажением фуркации.",
        ferrule_requirement="ОБЯЗАТЕЛЕН круговой феррул (Ferrule Effect) >= 1.5–2.0 мм высоты здорового дентина над уступом (на 360° по окружности зуба). Толщина стенок дентина >= 1.0 мм.",
        biologic_width_rules="Строгое сохранение биологической ширины (2.04 мм = 0.97 мм эпителий + 1.07 мм соединительнотканное прикрепление). Граница препарирования не должна приближаться к гребню кости ближе 2.5–3.0 мм!",
        recommended_burs="Торпедовидные алмазные боры с закругленным торцом (ISO 856-016 / 856-018: синее кольцо для препарирования, красное для сглаживания, желтое/Arkansas для полировки).",
        impression_and_temp="Двухнитевая техника ретракции: первая нить #000 апикально в борозду, вторая нить #1 поверх уступа на 4 минуты перед оттиском. Временная коронка с точной посадкой по краю уступа.",
        mis_snippet="Препарирование Chamfer: Торпедовидный бор 856-016. Закругленный уступ 1.0 мм, ширина феррула 2.0 мм, конвергенция стенок 6°. Ретракционная нить #000 + #1. Финишная полировка Arkansas / OptiDisc. Снятие оттиска А-силиконом (Honigum / Express). Временная коронка Protemp 4 на Temp-Bond NE.",
        clinical_pearl="Никогда не оставляйте острый угол уступа: концентрация напряжений в керамике повышается в 3 раза, что вызывает продольные трещины коронки!"
    ),
    "vertiprep": PrepProtocol(
        prep_key="vertiprep",
        prep_name="Vertiprep / B.O.P.T. (Вертикальное препарирование без уступа / Feather Edge)",
        geometry_and_depth="Тангенциальное (перовидное) препарирование без уступа с контролируемым кюретажем зубодесневой борозды бором (по Ignazio Loi). Сглаживание цементно-эмалевой границы (CEJ) в единый конический профиль.",
        indications="1. Дефицит феррула после снятия старых коронок с глубокими поддесневыми дефектами.\n2. Тонкие стенки корней после эндодонтического лечения (максимальное сохранение дентина).\n3. Пародонтологические зубы с обнажением корней, десневыми рецессиями и бороздами фуркаций.\n4. Монолитный диоксид циркония (Monolithic ZrO2) или литой металл.",
        contraindications="⛔ КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО для бескаркасной полевошпатной керамики и тонкого E.max! Тонкий край стеклокерамики неизбежно скалывается под нагрузкой. Противопоказано при остром воспалении маргинальной десны.",
        ferrule_requirement="Формирует вертикальный феррул (1.5–2.0 мм) непосредственно на поверхности корня в пределах зубодесневой борозды за счет ликвидации анатомического уступа.",
        biologic_width_rules="Контролируемый микрокюретаж эпителия борозды бором запускает утолщение десневого края и адаптацию новой биологической ширины вокруг временной коронки PMMA с овоидным профилем прорезывания.",
        recommended_burs="Длинные тонкие пламевидные боры (ISO 862-012 / 863-012 / 862-010: зеленое/синее кольцо под углом 10°–15° к длинной оси зуба, красное для финиша).",
        impression_and_temp="Ключевой этап B.O.P.T. — ВРЕМЕННАЯ КОРОНКА PMMA: создание стабильного овоидного поддесневого контура прорезывания (emergence profile), выдерживание 4–8 недель до созревания плотной манжеты десны.",
        mis_snippet="Препарирование Vertiprep (B.O.P.T.): Пламевидный бор 862-012. Тангенциальное сглаживание перехода коронка-корень без уступа. Сохранение субингвивального феррула 1.8 мм. Временная коронка PMMA с овоидной шейкой для моделирования профиля прорезывания. Фиксация постоянной коронки из монолитного ZrO2.",
        clinical_pearl="Vertiprep без тщательно смоделированной временной коронки B.O.P.T. — это врачебная ошибка! Десневой край формируется не бором, а контуром временной реставрации."
    ),
    "comparison": PrepProtocol(
        prep_key="comparison",
        prep_name="Сравнительный консилиум: Chamfer vs Vertiprep",
        geometry_and_depth="Chamfer: четкий желобок 1.0 мм с границей.\nVertiprep: плавный тангенциальный сход на нет без ступени.",
        indications="Выбор методики определяется объемом сохранного дентина и материалом реставрации.",
        contraindications="Соблюдайте абсолютные материаловедческие показания (см. ниже).",
        ferrule_requirement="Обе методики требуют минимум 1.5-2.0 мм высоты дентина (феррул-эффект) для предотвращения раскола корня!",
        biologic_width_rules="Биоширина (2.04 мм) не должна нарушаться инвазией бора глубже дна борозды к кости.",
        recommended_burs="Chamfer: бор 856 (торпеда).\nVertiprep: бор 862/863 (пламя).",
        impression_and_temp="Chamfer: двухнитевая ретракция -> постоянный оттиск.\nVertiprep: обязательный этап ношения временной B.O.P.T.-коронки 4-8 недель.",
        mis_snippet="Клинический выбор препарирования: При интактном пародонте и фиксации E.max — Chamfer 1.0 мм (бор 856). При дефиците феррула, поддесневом дефекте и фиксации монолитного ZrO2 — Vertiprep B.O.P.T. (бор 862). В обоих протоколах феррул >= 1.5 мм обязателен.",
        clinical_pearl="Золотое правило: Стеклокерамика (E.max, виниры) = ВСЕГДА УСТУП (Chamfer / Shoulder). Оксид циркония на разрушенный корень = Vertiprep."
    )
}

def get_prep_protocol(key: str) -> Optional[PrepProtocol]:
    clean_k = key.lower().strip()
    aliases = {
        "chamfer": "chamfer", "уступ": "chamfer", "желоб": "chamfer", "чамфер": "chamfer",
        "vertiprep": "vertiprep", "вертипреп": "vertiprep", "bopt": "vertiprep", "бопт": "vertiprep", "перо": "vertiprep", "feather": "vertiprep", "без уступа": "vertiprep",
        "сравнение": "comparison", "консилиум": "comparison", "vs": "comparison", "compare": "comparison"
    }
    resolved = aliases.get(clean_k, clean_k)
    return PREP_PROTOCOLS.get(resolved)

def format_prep_card(p: PrepProtocol) -> str:
    return (
        f"📐 <b>Протокол препарирования: {html.escape(p.prep_name)}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"📏 <b>Геометрия и глубина:</b> {html.escape(p.geometry_and_depth)}\n\n"
        f"🎯 <b>Показания:</b>\n{html.escape(p.indications)}\n\n"
        f"⚠️ <b>Противопоказания:</b>\n{html.escape(p.contraindications)}\n\n"
        f"🛡 <b>Феррул (Ferrule Effect):</b>\n{html.escape(p.ferrule_requirement)}\n\n"
        f"🌿 <b>Биологическая ширина (Biologic Width):</b>\n{html.escape(p.biologic_width_rules)}\n\n"
        f"🛠 <b>Рекомендуемые боры:</b> {html.escape(p.recommended_burs)}\n"
        f"⏱ <b>Оттиск и временные коронки:</b> {html.escape(p.impression_and_temp)}\n\n"
        f"📋 <b>ДЛЯ КОПИРОВАНИЯ В МИС (в 1 тап):</b>\n"
        f"<code>{html.escape(p.mis_snippet)}</code>\n\n"
        f"💡 <b>Chairside Совет:</b> {html.escape(p.clinical_pearl)}"
    )


# ==============================================================================
# 1.3. ТОРКИ ИМПЛАНТАТОВ И АБАТМЕНТОВ (IMPLANT & ABUTMENT TORQUE PROTOCOLS)
# ==============================================================================

@dataclass(frozen=True)
class ImplantTorqueSpec:
    system_key: str
    system_title: str
    implant_insertion_torque: str
    healing_abutment_torque: str
    temporary_abutment_torque: str
    permanent_abutment_torque: str
    multiunit_torque: str
    prosthetic_screw_torque: str
    screwdriver_profile: str
    mis_snippet: str
    warning_and_pearl: str


IMPLANT_TORQUE_CATALOG: Dict[str, ImplantTorqueSpec] = {
    "general": ImplantTorqueSpec(
        system_key="general",
        system_title="Клинические стандарты торка: Имплантаты и Абатменты",
        implant_insertion_torque="30–45 Н·см (оптимальная первичная стабильность). >=35 Н·см для немедленной нагрузки. Предел <=50–55 Н·см во избежание компрессионного некроза кости!",
        healing_abutment_torque="10–15 Н·см (строго ручная затяжка пальцами или отверткой без динамометрического ключа!).",
        temporary_abutment_torque="15–20 Н·см (винтовая фиксация временных коронок).",
        permanent_abutment_torque="30–35 Н·см (повторная затяжка через 10 минут для компенсации эффекта осадки винта / settling effect).",
        multiunit_torque="30–32 Н·см (затяжка тела мультиюнита в имплантат).",
        prosthetic_screw_torque="СТРОГО 15 Н·см! Винт протетической балки/коронки к мультиюниту (M1.4). Превышение 15 Н·см срезает микрорезьбу!",
        screwdriver_profile="Соответствует бренду имплантата (шестигранник 1.2, 1.25, 1.27 мм, TorcFit, Neo, Unigrip).",
        mis_snippet="Фиксация абатмента: Очистка шахты имплантата 0.2% хлоргексидином. Посадка абатмента с контролем прицельным снимком. Затяжка ключом 30-35 Н·см. Повторный дотяг через 10 минут (settling effect). Защита шахты лентой PTFE, закрытие световым композитом.",
        warning_and_pearl="Никогда не затягивайте формирователи десны ключом на 30 Н·см: это приводит к заклиниванию, срыву граней или выкручиванию имплантата при снятии!"
    ),
    "straumann": ImplantTorqueSpec(
        system_key="straumann",
        system_title="Straumann (Bone Level, BLX, TL, TorcFit)",
        implant_insertion_torque="35–45 Н·см (BLX до 50–60 Н·см в мягкой кости D3/D4, в плотной кости D1 строго соблюдать протокол метчика).",
        healing_abutment_torque="Ручная затяжка отверткой SCS (пальцами, ~10 Н·см).",
        temporary_abutment_torque="15 Н·см (отвертка SCS).",
        permanent_abutment_torque="35 Н·см (оригинальный винт Basal Screw, динамометрический ключ Straumann).",
        multiunit_torque="35 Н·см (винтовой абатмент Screw-Retained Abutment SRA к имплантату).",
        prosthetic_screw_torque="15 Н·см (окклюзионный винт моста к SRA).",
        screwdriver_profile="Отвертка SCS (Symmetric Conical System) звездообразная форма / TorcFit для BLX.",
        mis_snippet="Straumann BL: Посадка постоянного абатмента. Торк 35 Н·см динамометрическим ключом Straumann, отвертка SCS. Контрольный рентген-снимок. Изоляция шахты тефлоном, композитная реставрация доступа.",
        warning_and_pearl="Оригинальные винты Straumann рассчитаны на 35 Н·см. Использование неоригинальных шестигранников 1.2 мм в шахте SCS разбивает грани!"
    ),
    "neodent": ImplantTorqueSpec(
        system_key="neodent",
        system_title="Neodent Grand Morse (GM / Helix / Drive)",
        implant_insertion_torque="35–45 Н·см (Drive GM для немедленной нагрузки требует >=35 Н·см, допустимый пик до 60 Н·см в плотной кости).",
        healing_abutment_torque="Ручная затяжка отверткой Neo (10–15 Н·см).",
        temporary_abutment_torque="15–20 Н·см (отвертка Neo).",
        permanent_abutment_torque="Прямой GM Mini Conical Abutment (MUA) — 32 Н·см; угловой 17°/30° — 20 Н·см; GM Titanium Base (Ti-Base) — 20 Н·см (не 32 Н·см!).",
        multiunit_torque="Прямой GM Mini Conical Abutment (MUA) — 32 Н·см (Hexagonal Prosthetic Driver); угловой GM MUA 17°/30° — 20 Н·см (Neo Screwdriver).",
        prosthetic_screw_torque="10 Н·см (протетический / фиксирующий винт конструкции к GM Mini Conical Abutment / MUA по официальному IFU Neodent, отвертка Neo Screwdriver).",
        screwdriver_profile="По компоненту (IFU Neodent GM): прямой GM Mini Conical Abutment / MUA (32 Н·см) — Hexagonal Prosthetic Driver (шестигранный ключ-адаптер); угловой 17°/30° GM MUA (20 Н·см), Ti-Base (20 Н·см), coping/prosthetic винты (10 Н·см) — Neo Screwdriver (шестилучевой профиль типа Torx).",
        mis_snippet="Neodent Grand Morse: Установка GM Titanium Base (Ti-Base) — затяжка ключом 20 Н·см отверткой Neo Screwdriver (прямой GM Mini Conical Abutment / MUA — 32 Н·см через Hexagonal Prosthetic Driver, угловой 17°/30° GM MUA — 20 Н·см Neo Screwdriver, протетический/coping винт MUA — 10 Н·см Neo Screwdriver). Рентген-контроль полного сопоставления конуса 16°. Закрытие шахты PTFE и композитом.",
        warning_and_pearl="КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО затягивать винты Neodent GM шестигранником 1.2 / 1.27 мм — шестилучевой профиль Neo слизывается мгновенно! Не путать инструмент и торки по IFU: прямой GM MUA = 32 Н·см (Hexagonal Prosthetic Driver); угловой 17°/30° и Ti-Base = 20 Н·см, протетический винт MUA = 10 Н·см (Neo Screwdriver)."
    ),
    "osstem": ImplantTorqueSpec(
        system_key="osstem",
        system_title="Osstem (TSIII SA/CA, ETIII, Regular / Mini)",
        implant_insertion_torque="30–40 Н·см. При плотной кости D1/D2 обязателен кортикальный фрезер во избежание клина (>50 Н·см).",
        healing_abutment_torque="Ручная затяжка 1.2 Hex (пальцами, 10–12 Н·см).",
        temporary_abutment_torque="20 Н·см.",
        permanent_abutment_torque="Mini — 20 Н·см; Regular — 30 Н·см (конус 11°, строго по IFU Osstem — не перетягивать Mini до 30 Н·см!).",
        multiunit_torque="30 Н·см (абатмент Multi-Unit Osstem в тело имплантата; для платформы Mini — проверять паспортный IFU).",
        prosthetic_screw_torque="15 Н·см (протетический винт к мультиюниту).",
        screwdriver_profile="Шестигранник 1.2 мм (1.2 Hex driver). Длина 20 / 25 мм.",
        mis_snippet="Osstem TSIII: Установка постоянного индивидуального циркониевого абатмента на Ti-Base. Торк 30 Н·см для Regular (Mini — 20 Н·см по IFU!) динамометрическим ключом, отвертка 1.2 Hex. Выдержка 10 мин, контрольный дотяг. Защита шахты PTFE.",
        warning_and_pearl="Внутренний конус 11° у Osstem создает колоссальный эффект заклинивания. Обязателен контрольный снимок до затяжки! Не перетягивайте платформу Mini до 30 Н·см — по IFU Osstem её торк 20 Н·см (Regular — 30 Н·см)."
    ),
    "dentium": ImplantTorqueSpec(
        system_key="dentium",
        system_title="Dentium (SuperLine, SimpleLine II, Implantium)",
        implant_insertion_torque="30–40 Н·см. Не превышать 45 Н·см (риск компрессии кортикального слоя).",
        healing_abutment_torque="Ручная затяжка отверткой 1.27 Hex (10–12 Н·см).",
        temporary_abutment_torque="15–20 Н·см.",
        permanent_abutment_torque="30 Н·см (Dual / Combi / Ti-Base абатмент).",
        multiunit_torque="30 Н·см (Multi-Unit Dentium в имплантат).",
        prosthetic_screw_torque="15 Н·см (винт мостовидного протеза к мультиюниту).",
        screwdriver_profile="Шестигранник 1.27 мм (1.27 Hex / .050 inch; в отдельных сторонних наборах встречается 1.25 мм — сверять посадку без люфта!). Отвертка 1.2 мм проскальзывает!",
        mis_snippet="Dentium SuperLine: Установка постоянного абатмента Combi. Затяжка ключом 30 Н·см отверткой 1.27 Hex. Повторный дотяг через 10 минут. Шахта изолирована тефлоном, световая пломба.",
        warning_and_pearl="Внимание: Отвертка 1.2 мм от Osstem меньше посадочного гнезда Dentium (1.27 мм) и при усилии 30 Н·см может провернуться в головке винта!"
    ),
    "nobel": ImplantTorqueSpec(
        system_key="nobel",
        system_title="Nobel Biocare (Active, Replace, Parallel CC, Tri-Lobe)",
        implant_insertion_torque="35–45 Н·см (Active за счет агрессивной резьбы достигает 45–50 Н·см даже в мягкой кости).",
        healing_abutment_torque="Ручная затяжка отверткой Unigrip (пальцами, 10–15 Н·см).",
        temporary_abutment_torque="CC прямой NP/RP/WP — 35 Н·см, 3.0 — 15 Н·см (IFU1093); временный/протетический винт на Multi-unit — 15 Н·см (не 10 Н·см!).",
        permanent_abutment_torque="35 Н·см (Conical Connection / Tri-Lobe).",
        multiunit_torque="Прямой Multi-unit — 35 Н·см; угловой 17°/30° Multi-unit — 15 Н·см (отвертка Unigrip, не 35 Н·см!).",
        prosthetic_screw_torque="15 Н·см (клинический протетический винт к Multi-unit, Unigrip).",
        screwdriver_profile="Отвертка Unigrip (звездообразная форма с фрикционным удержанием).",
        mis_snippet="Nobel Active CC: Установка прямого титанового абатмента Snappy / Universal — 35 Н·см (прямой MUA — 35 Н·см, угловой 17°/30° MUA — 15 Н·см, винт MUA — 15 Н·см), отвертка Unigrip. Контрольный снимок, тефлоновая заглушка шахты.",
        warning_and_pearl="У Nobel Biocare прямой MUA тянется на 35 Н·см, а угловой 17°/30° MUA — строго на 15 Н·см (Unigrip)! Отвертка Unigrip должна плотно входить в винт до упора — изношенный кончик при 35 Н·см срезает грани TorqTite."
    ),
    "astra": ImplantTorqueSpec(
        system_key="astra",
        system_title="Astra Tech Implant System (OsseoSpeed TX / EV)",
        implant_insertion_torque="30–40 Н·см (в плотной кости не форсировать выше 45 Н·см).",
        healing_abutment_torque="Ручная затяжка 10–15 Н·см.",
        temporary_abutment_torque="15 Н·см.",
        permanent_abutment_torque="25 Н·см (внимание: у Astra стандарт постоянного абатмента 25 Н·см, а не 35!).",
        multiunit_torque="25 Н·см (Uni Abutment к имплантату).",
        prosthetic_screw_torque="15 Н·см (протетический мостовой винт).",
        screwdriver_profile="Шестигранная отвертка Hex 1.27 мм (0.050\") / EV-отвертка (для TX / EV).",
        mis_snippet="Astra Tech EV: Фиксация абатмента TiDesign / CastDesign. Затяжка ключом 25 Н·см шестигранной отверткой EV. Контрольный рентген-снимок посадки конуса Conical Seal Design.",
        warning_and_pearl="У Astra Tech коническое соединение Conical Seal Design требует торк 25 Н·см! Затягивать на 35 Н·см категорически запрещено — деформация шейки!"
    ),
    "multiunit": ImplantTorqueSpec(
        system_key="multiunit",
        system_title="Мультиюнит-системы (Multi-Unit / All-on-4 / All-on-6)",
        implant_insertion_torque=">=35–45 Н·см для каждого опорного имплантата под немедленную нагрузку (All-on-4/6). Суммарный торк на 4 имплантата >= 140 Н·см.",
        healing_abutment_torque="Защитный колпачок (Healing cap) на мультиюнит: ручная затяжка 10–12 Н·см.",
        temporary_abutment_torque="15 Н·см (титановый цилиндр временного моста к мультиюниту).",
        permanent_abutment_torque="30–35 Н·см (прямой мультиюнит в имплантат; угловой 20–25 Н·см; кроме Neodent GM: угловой MUA 20 Н·см, винт MUA 10 Н·см, Ti-Base 20 Н·см — строго по IFU системы).",
        multiunit_torque="Прямой мультиюнит: 30–35 Н·см специальной четырехгранной или шестигранной головкой. Угловой мультиюнит (17°/30°): 20–25 Н·см (кроме Neodent GM: угловой MUA 20 Н·см, винт MUA 10 Н·см, Ti-Base 20 Н·см — строго по IFU системы).",
        prosthetic_screw_torque="Протетический винт моста к мультиюниту (M1.4): обычно 15 Н·см (кроме Neodent GM: угловой MUA 20 Н·см, винт MUA 10 Н·см, Ti-Base 20 Н·см — строго по IFU системы). Превышение паспортного торка срезает микрорезьбу!",
        screwdriver_profile="Окклюзионный винт моста: 1.2 Hex / Unigrip / 1.27 Hex / Neo (в зависимости от платформы).",
        mis_snippet="Протокол Multi-Unit (All-on-4): Затяжка прямых мультиюнитов в имплантаты 30-32 Н·см, угловых — 20-25 Н·см (кроме Neodent GM: угловой MUA 20 Н·см, винт MUA 10 Н·см, Ti-Base 20 Н·см — строго по IFU системы). Примерка каркаса. Окклюзионные винты затянуты динамометрическим ключом на 15 Н·см (кроме Neodent GM — 10 Н·см строго по IFU). Защита шахт PTFE, пломбирование временным композитом.",
        warning_and_pearl="Никогда не путайте торк мультиюнита (30–35 Н·см прямой, 20–25 Н·см угловой) и торк протетического винта моста (15 Н·см у большинства систем; кроме Neodent GM: угловой MUA 20 Н·см, винт MUA 10 Н·см, Ti-Base 20 Н·см — строго по IFU системы)."
    )
}

def get_implant_torque(key: str) -> Optional[ImplantTorqueSpec]:
    clean_k = key.lower().strip()
    aliases = {
        "straumann": "straumann", "штрауман": "straumann", "blx": "straumann", "bl": "straumann", "scs": "straumann",
        "neodent": "neodent", "неодент": "neodent", "gm": "neodent", "grand morse": "neodent", "helix": "neodent",
        "osstem": "osstem", "осстем": "osstem", "остем": "osstem", "tsiii": "osstem", "ts3": "osstem",
        "dentium": "dentium", "дентиум": "dentium", "superline": "dentium", "суперлайн": "dentium",
        "nobel": "nobel", "нобель": "nobel", "active": "nobel", "unigrip": "nobel",
        "astra": "astra", "астра": "astra", "osseospeed": "astra",
        "multiunit": "multiunit", "мультиюнит": "multiunit", "мульти-юнит": "multiunit", "all-on-4": "multiunit", "all-on-6": "multiunit", "мю": "multiunit",
        "general": "general", "стандарты": "general", "торк": "general", "абатмент": "general"
    }
    resolved = aliases.get(clean_k, clean_k)
    return IMPLANT_TORQUE_CATALOG.get(resolved)

def format_implant_torque_card(spec: ImplantTorqueSpec) -> str:
    return (
        f"🔩 <b>Торк и протокол: {html.escape(spec.system_title)}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"🏗 <b>Установка имплантата:</b>\n• {html.escape(spec.implant_insertion_torque)}\n\n"
        f"🌱 <b>Формирователь десны:</b>\n• <code>{html.escape(spec.healing_abutment_torque)}</code>\n\n"
        f"⏱ <b>Временный абатмент:</b>\n• <code>{html.escape(spec.temporary_abutment_torque)}</code>\n\n"
        f"👑 <b>Постоянный абатмент (в имплантат):</b>\n• <b><code>{html.escape(spec.permanent_abutment_torque)}</code></b>\n\n"
        f"🔗 <b>Мультиюнит к имплантату:</b>\n• <code>{html.escape(spec.multiunit_torque)}</code>\n\n"
        f"🎯 <b>Протетический винт к мультиюниту:</b>\n• <b><code>{html.escape(spec.prosthetic_screw_torque)}</code></b>\n\n"
        f"🔧 <b>Профиль отвертки:</b> {html.escape(spec.screwdriver_profile)}\n\n"
        f"⚠️ <b>ВНИМАНИЕ:</b> <i>{html.escape(spec.warning_and_pearl)}</i>\n\n"
        f"📋 <b>ДЛЯ КОПИРОВАНИЯ В МИС (в 1 тап):</b>\n"
        f"<code>{html.escape(spec.mis_snippet)}</code>"
    )



# ==============================================================================
# 1.4. ОЦЕНКА КОРОНОК ПОСЛЕ ФИКСАЦИИ (POST-CEMENTATION QC)
# ==============================================================================

@dataclass(frozen=True)
class PostCementationCheck:
    check_key: str
    title: str
    clinical_risk: str
    protocol_steps: List[str]
    tolerance_criteria: str
    mis_snippet: str
    clinical_pearl: str


POST_CEMENTATION_CHECKS: Dict[str, PostCementationCheck] = {
    "excess": PostCementationCheck(
        check_key="excess",
        title="Контроль излишков цемента (Профилактика периимплантита и пародонтита)",
        clinical_risk="Остатки поддесневого цемента (особенно композитного на имплантатах) — причина №1 ятрогенного цементного периимплантита. Вокруг имплантата нет круговой связки зуба (волокон Шарпея), инфекция мгновенно вызывает резорбцию кости до первого витка за 2–6 месяцев!",
        protocol_steps=[
            "1. Контролируемая гель-фаза (Tack-cure): предварительная фотополимеризация 1–2 секунды (не более!), переход цемента в резиноподобное состояние -> легкое скалывание серповидным скейлером.",
            "2. Межзубные промежутки: узелковая флосс-нить (нить с завязанным простым узлом) или SuperFloss с протяжкой в щечно-язычном направлении до полимеризации.",
            "3. Финальная полимеризация под глицериновым гелем (DeOx / Airblock) 20 секунд с каждой поверхности для устранения ингибированного кислородом липкого слоя.",
            "4. Контрольный зондаж зубодесневой борозды на 360° тонким пародонтологическим зондом (UNC-15).",
            "5. Контрольный прицельный рентген-снимок (Bitewing / периапикальный) строго под прямым углом к уступу/платформе для исключения рентгеноконтрастных наплывов цемента."
        ],
        tolerance_criteria="Полное отсутствие цементных затеков на снимке и при зондировании борозды на 360°.",
        mis_snippet="Контроль после фиксации: Удаление излишков цемента в гель-фазе скейлером и узелковым флоссом. Полимеризация 20с под DeOx. Зондирование борозды на 360° — чисто. Прицельный рентген-контроль: наплывы цемента отсутствуют, краевое прилегание плотное.",
        clinical_pearl="При цементировке коронок на имплантатах всегда используйте аналоговый метод выдавливания: перед посадкой коронки на абатмент во рту наденьте её на силиконовый дубликат абатмента, чтобы 90% излишков цемента вышли вне полости рта!"
    ),
    "margin": PostCementationCheck(
        check_key="margin",
        title="Краевое прилегание под уступом (Marginal Fit & Microgap)",
        clinical_risk="Зазор в зоне уступа > 80–120 мкм приводит к быстрой гидролитической деградации цемента, микроподтеканию ротовой жидкости, вторичному кариесу корня и расцементировке конструкции.",
        protocol_steps=[
            "1. Зондирование границы препарирования острым зондом Explorer #23: зонд должен скользить гладко от коронки к корню без «зацепа» (catch) и без нависающего края (overhang).",
            "2. Проверка припасовки индикаторным силиконом (Fit Checker / индикаторный корригирующий слой) до замешивания цемента: слой индикатора должен быть равномерным, без сквозного продавливания.",
            "3. Оценка уступа на прицельном рентген-снимке: посадка коронки строго на плечо уступа без ступени и щелей.",
            "4. Проверка устойчивости к ротации (anti-rotation stability) перед полимеризацией."
        ],
        tolerance_criteria="Клинический допуск краевого зазора: < 50–80 мкм (идеально 30–50 мкм). При зазоре >100 мкм коронка подлежит переделке!",
        mis_snippet="Оценка краевого прилегания: Зондирование зондом #23 — переход коронка-уступ гладкий, без зацепов и нависающих краев. Прицельный рентген-снимок: краевой зазор <50 мкм, полное смыкание на уступе.",
        clinical_pearl="Никогда не надейтесь «залить зазор цементом»: композитные цементы в толстом слое дают усадку до 3–4%, что гарантирует отрыв от стенки дентина в первый же месяц."
    ),
    "occlusion": PostCementationCheck(
        check_key="occlusion",
        title="Окклюзионный контроль (Центрика и динамическая окклюзия)",
        clinical_risk="Суперконтакт в центральной окклюзии вызывает острый периодонтит, боль при накусывании и перелом корня. Балансирующий суперконтакт в динамике — главная причина сколов облицовки и дисфункции ВНЧС.",
        protocol_steps=[
            "1. Центральная окклюзия (MIP / Центральное соотношение): артикуляционная фольга 8–12 мкм (Shimstock / Bausch 8 мкм). Плотные точечные контакты на опорных буграх.",
            "2. Окклюзия на имплантатах (Implant-protected occlusion): физиологический зазор (infra-occlusion) 10–15 мкм при легком смыкании! Фольга 12 мкм должна свободно протягиваться при легком сжатии и зажиматься только при сильном волевом стискивании (компенсация подвижности периодонта соседних зубов 25–30 мкм против анкилоза имплантата 2–3 мкм).",
            "3. Латеротрузия: проверка клыкового ведения (Canine guidance) или групповой направляющей. Полное разобщение моляров на рабочей и балансирующей сторонах!",
            "4. Протрузия: резцовое ведение, дизокклюзия боковых зубов (феномен Кристенсена).",
            "5. Финишная полировка окклюзионных пришлифованных участков керамики алмазными полирами (Dialite / CeraGloss) до зеркального блеска (неполированный цирконий стирает зубы-антагонисты как наждак!)."
        ],
        tolerance_criteria="Фольга 8-12 мкм удерживается на соседних естественных зубах; на коронке имплантата протягивается с легким сопротивлением.",
        mis_snippet="Окклюзионная юстировка: Проверка фольгой Bausch 8 мкм. В центральной окклюзии точечные контакты без суперконтактов. На имплантате обеспечена инфроокклюзия 10 мкм. В динамике: латеротрузия — клыковое ведение, балансирующие контакты устранены. Полировка керамики пастой Diamond Polish.",
        clinical_pearl="Шероховатый оксид циркония истирает эмаль зубов-антагонистов в 5 раз сильнее металлокерамики. Любая пришлифовка циркония во рту ОБЯЗАНА заканчиваться трехэтапной полировкой силиконовыми головками и алмазной пастой!"
    ),
    "all": PostCementationCheck(
        check_key="all",
        title="Полный протокол сдачи коронки (Excess + Margin + Occlusion)",
        clinical_risk="Комплексная триада рисков: периимплантит от излишков цемента, вторичный кариес от краевого зазора, скол керамики/травма ВНЧС от суперконтактов.",
        protocol_steps=[
            "1. Удаление излишков: гель-фаза 2с -> скейлер -> узелковый флосс -> глицерин DeOx 20с -> зондирование 360°.",
            "2. Краевое прилегание: зонд #23 без зацепа, прицельный рентген-контроль (зазор <50–80 мкм).",
            "3. Окклюзия: фольга 8–12 мкм (на имплантатах инфроокклюзия 10–15 мкм при легком сжатии), проверка латеротрузии и протрузии, полировка керамики.",
            "4. Выдача рекомендаций пациенту и назначение контрольного осмотра через 7–14 дней."
        ],
        tolerance_criteria="Полный комплекс: чистота борозды + краевой зазор <80 мкм + сбалансированная окклюзия.",
        mis_snippet="Сдача ортопедической конструкции: Излишки цемента удалены в гель-фазе под DeOx. Борозда зондирована на 360° — чисто. Краевое прилегание проверено зондом и рентгенологически (зазор <50 мкм). Окклюзия выверена фольгой 8 мкм (на имплантате инфроокклюзия 10 мкм, клыковое ведение). Полировка керамики. Контроль через 10 дней.",
        clinical_pearl="Золотое правило сдачи: «Рентген уступа -> Чистая борозда -> Фольга 8 мкм -> Полировка до блеска». Никогда не отпускайте пациента без контрольного снимка после постоянной цементировки!"
    )
}

def get_post_cement_check(key: str) -> Optional[PostCementationCheck]:
    clean_k = key.lower().strip()
    aliases = {
        "excess": "excess", "излишки": "excess", "цемент": "excess", "периимплантит": "excess",
        "margin": "margin", "прилегание": "margin", "уступ": "margin", "зазор": "margin", "край": "margin",
        "occlusion": "occlusion", "окклюзия": "occlusion", "суперконтакт": "occlusion", "прикус": "occlusion", "фольга": "occlusion",
        "all": "all", "полный": "all", "комплекс": "all", "сдача": "all", "контроль": "all"
    }
    resolved = aliases.get(clean_k, clean_k)
    return POST_CEMENTATION_CHECKS.get(resolved)

get_post_cementation_check = get_post_cement_check

def format_post_cement_card(check: PostCementationCheck) -> str:
    steps_block = "\n".join(check.protocol_steps)
    return (
        f"🔍 <b>Клинический протокол: {html.escape(check.title)}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"⚠️ <b>Клинический риск осложнения:</b>\n<i>{html.escape(check.clinical_risk)}</i>\n\n"
        f"<b>📋 Пошаговый протокол у кресла:</b>\n{steps_block}\n\n"
        f"🎯 <b>Критерий допуска:</b> <code>{html.escape(check.tolerance_criteria)}</code>\n\n"
        f"📋 <b>ДЛЯ КОПИРОВАНИЯ В МИС (в 1 тап):</b>\n"
        f"<code>{html.escape(check.mis_snippet)}</code>\n\n"
        f"💡 <b>Chairside Совет:</b> {html.escape(check.clinical_pearl)}"
    )


# ==============================================================================
# 1.5. ТРАБЛШУТИНГ ИМПЛАНТАТОВ (IMPLANT IMPRESSION & PROSTHETIC SOS)
# ==============================================================================

@dataclass(frozen=True)
class ImplantTroubleProtocol:
    problem_key: str
    problem_title: str
    etiology: str
    diagnostic_step: str
    chairside_solution: List[str]
    strict_prohibition: str
    mis_snippet: str
    clinical_pearl: str


IMPLANT_TROUBLE_PROTOCOLS: Dict[str, ImplantTroubleProtocol] = {
    "transfer_not_seating": ImplantTroubleProtocol(
        problem_key="transfer_not_seating",
        problem_title="Слепочный трансфер не садится на имплантат",
        etiology="1. Нависающий костный козырек над платформой (субкрестальная посадка).\n2. Защемление десневого сосочка или коллапс маргинальной десны.\n3. Несовпадение антиротационного шестигранника/индекса.",
        diagnostic_step="Обязательный прицельный рентген-снимок с позиционером строго параллельным лучом! Если между платформой и трансфером видна черная щель — трансфер НЕ сел, слепок снимать ЗАПРЕЩЕНО!",
        chairside_solution=[
            "1. Ослабить фиксирующий винт трансфера на 1–2 оборота.",
            "2. Пальцевыми поисковыми вращательными движениями найти точку защелкивания граней индекса (ощущение «провала»).",
            "3. Затянуть направляющий винт трансфера ручной отверткой пальцами (10–12 Н·см).",
            "4. Повторить прицельный рентген-контроль: граница трансфер-имплантат должна быть абсолютно монолитной (zero gap).",
            "5. Если щель сохраняется — диагностировать костную интерференцию или защемление мягких тканей (см. протокол Bone Profiler)."
        ],
        strict_prohibition="⛔ КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО затягивать винт трансфера с силой через сопротивление динамометрическим ключом! Это приводит к срыву резьбы шахты имплантата или деформации посадочного конуса.",
        mis_snippet="Припасовка трансфера: Контрольный прицельный снимок — полное сопоставление платформы трансфера и имплантата (зазор отсутствует). Антиротационный индекс зафиксирован. Снятие оттиска методом открытой/закрытой ложки.",
        clinical_pearl="Слепок, снятый с недосаженного трансфера — это 100% гарантия переделки всей работы в лаборатории с потерей нескольких недель и денег."
    ),
    "bone_interference": ImplantTroubleProtocol(
        problem_key="bone_interference",
        problem_title="Интерференция костного козырька (Bone Profiler / Костная фреза)",
        etiology="Субкрестальная установка имплантата (на 1–2 мм ниже гребня кости) или ремоделирование кости над скосом шейки имплантата (характерно для Neodent GM, Astra Tech EV, Ankylos, Straumann BL). Кость физически упирается в юбку трансфера или абатмента.",
        diagnostic_step="Рентген-снимок показывает контакт трансфера с гребнем альвеолярной кости ДО контакта с посадочной платформой имплантата.",
        chairside_solution=[
            "1. Выкрутить трансфер или формирователь десны. Промыть шахту 0.2% хлоргексидином.",
            "2. Установить в шахту имплантата направляющий пин (Guide Pin) соответствующей системы (Neodent GM, Straumann, Osstem). Направляющий пин защищает внутреннюю резьбу имплантата от касания фрезой!",
            "3. Надеть на пин костный профилер (Bone Profiler / костную фрезу) диаметра, соответствующего будущему трансферу/абатменту.",
            "4. Включить микромотор на скорости 50–100 об/мин (или хирургический наконечник 20:1 со скоростью 50 об/мин) с ОБИЛЬНЫМ охлаждением стерильным 0.9% физраствором.",
            "5. Деликатно без давления погрузить фрезу до упора в ограничитель пина. Удалить нависающий костный козырек вокруг платформы.",
            "6. Обильная элюция физраствором, выкручивание направляющего пина.",
            "7. Повторная посадка трансфера -> прицельный рентген: трансфер идеально сел на платформу без заклинивания костью."
        ],
        strict_prohibition="⛔ ЗАПРЕЩЕНО работать костной фрезой без оригинального направляющего пина (Guide Pin)! Фреза разобьет внутреннее коническое соединение и сорвет витки резьбы имплантата.",
        mis_snippet="Устранение костной интерференции: Установка направляющего пина Guide Pin. Использование костного профилера Bone Profiler (50 об/мин с физраствором). Костный козырек вокруг платформы сглажен. Повторная посадка трансфера с рентген-контролем: плотная посадка на платформу.",
        clinical_pearl="Костный профилер — обязательный инструмент ортопеда при работе с системами конического сочленения (Morse Taper). Без него правильная посадка субкрестальных абатментов невозможна."
    ),
    "soft_tissue_impingement": ImplantTroubleProtocol(
        problem_key="soft_tissue_impingement",
        problem_title="Защемление мягких тканей и гипертрофия десны вокруг платформы",
        etiology="Коллапс толстого десневого сосочка или врастание грануляций под формирователь при длительном заживлении. Десна подворачивается под край трансфера/абатмента при закручивании.",
        diagnostic_step="Ощущение «резинового» пружинящего сопротивления при попытке закрутить трансфер от руки; десна бледнеет от ишемического сдавливания.",
        chairside_solution=[
            "1. Местная инфильтрационная анестезия десневого сосочка (0.2–0.3 мл 4% артикаина).",
            "2. Установка более широкого формирователя десны на 5–10 минут для предварительного расширения шахты (blanching test).",
            "3. Альтернатива: укладка ретракционной нити #000 вокруг платформы имплантата тонким гладилком перед позиционированием трансфера.",
            "4. При выраженном гипертрофическом валике десны — микрогингивотомия лезвием #12 или #15c (удаление нависающего десневого воротничка) с гемостазом.",
            "5. Посадка трансфера под визуальным контролем полного отсутствия ущемления слизистой."
        ],
        strict_prohibition="⛔ ЗАПРЕЩЕНО зажимать десну между металлом трансфера и имплантата: это приведет к некрозу десны, инфицированию ложа и неточным оттискам.",
        mis_snippet="Коррекция десневого профиля: Устранение интерференции мягких тканей деликатным кюретажем борозды. Ретракция десны нитью #000. Посадка трансфера без защемления тканей, рентген-контроль герметичности соединения.",
        clinical_pearl="Перед снятием оттиска просушите переходную зону воздухом: если из-под трансфера сочится кровь от сдавленной десны — слепочная масса даст дефектные оттяжки."
    ),
    "stripped_hex_screw": ImplantTroubleProtocol(
        problem_key="stripped_hex_screw",
        problem_title="Слизанные грани винта абатмента / трансфера (Stripped Hex SOS)",
        etiology="Использование изношенной отвертки, несоответствие калибра (отвертка 1.2 мм в винте 1.27 мм) или приложение избыточного торка с перекосом оси ключа.",
        diagnostic_step="Отвертка свободно проворачивается в головке винта на 360°, винт невозможно выкрутить или докрутить.",
        chairside_solution=[
            "1. СТОП усилие! Прекратить попытки крутить обычной отверткой во избежание полного стачивания головки в круглый цилиндр.",
            "2. Алмазная паста (Grip / Valve grinding paste): нанести каплю алмазной пасты на кончик новой отвертки для создания микроабразивного фрикционного сцепления.",
            "3. Реверсивный спасательный конический экстрактор (Screw Rescue Extractor / левосторонняя коническая фреза): вращение строго ПРОТИВ часовой стрелки на 15–20 об/мин. Конус экстрактора врезается в шлиц винта и выкручивает его.",
            "4. Ультразвуковая методика: тонкая эндо-насадка (Start-X #4 / ET25) на минимальной мощности без воды прижимается к краю головки винта с вибрацией против часовой стрелки.",
            "5. После извлечения винта: тщательная ирригация шахты, замена поврежденного винта на НОВЫЙ оригинальный винт!"
        ],
        strict_prohibition="⛔ КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО рассверливать поврежденный винт турбинным бором на высоких оборотах! Вибрация разрушит резьбу шахты имплантата, что сделает имплантат полностью непригодным к протезированию.",
        mis_snippet="Извлечение поврежденного винта: Использование реверсивного конического экстрактора Screw Rescue. Винт с поврежденным шлицем успешно удален без повреждения резьбы шахты имплантата. Промывание 0.2% CHX. Установлен новый клинический винт.",
        clinical_pearl="Каждые 6 месяцев выбрасывайте старые шестигранные отвертки: износ граней на 0.05 мм — причина 90% слизанных винтов в клинике."
    )
}

def get_implant_trouble_protocol(key: str) -> Optional[ImplantTroubleProtocol]:
    clean_k = key.lower().strip()
    aliases = {
        "transfer_not_seating": "transfer_not_seating", "трансфер": "transfer_not_seating", "не садится": "transfer_not_seating", "щель": "transfer_not_seating",
        "bone_interference": "bone_interference", "профилер": "bone_interference", "bone profiler": "bone_interference", "кость": "bone_interference", "козырек": "bone_interference",
        "soft_tissue_impingement": "soft_tissue_impingement", "десна": "soft_tissue_impingement", "защемление": "soft_tissue_impingement", "ткани": "soft_tissue_impingement",
        "stripped_hex_screw": "stripped_hex_screw", "слизан": "stripped_hex_screw", "винт": "stripped_hex_screw", "грани": "stripped_hex_screw", "сорван": "stripped_hex_screw", "экстрактор": "stripped_hex_screw"
    }
    resolved = aliases.get(clean_k, clean_k)
    return IMPLANT_TROUBLE_PROTOCOLS.get(resolved)

def format_implant_trouble_card(p: ImplantTroubleProtocol) -> str:
    sol_block = "\n".join(p.chairside_solution)
    return (
        f"⚠️ <b>Протокол SOS: {html.escape(p.problem_title)}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"🔍 <b>Этиология проблемы:</b>\n{html.escape(p.etiology)}\n\n"
        f"📸 <b>Диагностика у кресла:</b>\n{html.escape(p.diagnostic_step)}\n\n"
        f"🛠 <b>Пошаговый алгоритм решения:</b>\n{sol_block}\n\n"
        f"{p.strict_prohibition}\n\n"
        f"📋 <b>ДЛЯ КОПИРОВАНИЯ В МИС (в 1 тап):</b>\n"
        f"<code>{html.escape(p.mis_snippet)}</code>\n\n"
        f"💡 <b>Chairside Совет:</b> {html.escape(p.clinical_pearl)}"
    )


# ==============================================================================
# 1.6. АТРАВМАТИЧНОЕ СНЯТИЕ КОРОНОК (CROWN REMOVAL WITHOUT HAMMER IMPACT)
# ==============================================================================

@dataclass(frozen=True)
class CrownRemovalSpec:
    removal_key: str
    title: str
    indication: str
    danger_of_impact_hammer: str
    burs_and_technique: List[str]
    splitting_instrument: str
    mis_snippet: str
    clinical_pearl: str


CROWN_REMOVAL_CATALOG: Dict[str, CrownRemovalSpec] = {
    "sectioning_standard": CrownRemovalSpec(
        removal_key="sectioning_standard",
        title="Атравматичное снятие коронок распиливанием (Gold Standard)",
        indication="Необходимость снятия старых коронок или мостов при несостоятельности краевого прилегания, вторичном кариесе, расцементировке, эндодонтическом перелечивании корней.",
        danger_of_impact_hammer="⛔ <b>ОПАСНОСТЬ УДАРНЫХ КОРОНКОСНИМАТЕЛЕЙ (Копп / грузик):</b>\nУдарная волна молотка передается на периодонт и корень зуба: вызывает вывих зуба, продольный перелом истонченного корня, отрыв биопленки имплантата или раскол культевой вкладки! При подвижности или депульпированных зубах молоток КАТЕГОРИЧЕСКИ ЗАПРЕЩЕН!",
        burs_and_technique=[
            "1. Вестибулярный пропил: турбинный твердосплавный бор высокой агрессивности (Tri Hawk Talon, Komet Great White Gold, цельнотвердосплавный бор). Пропил ведется от шеечной границы до окклюзионной поверхности.",
            "2. Окклюзионный пропил: рассечение окклюзионной поверхности через фиссуру до орального ската («раскрытие книги»).",
            "3. Контроль глубины: резать строго до появления белой полоски цемента! Как только показался цемент — СТОП углубление бора (не повреждать культю зуба!).",
            "4. Оральная стенка сохраняется интактной или слегка подпиливается для создания точки вращения."
        ],
        splitting_instrument="Раскрытие (разламывание) коронки ручным рычажным инструментом (ручной эксцентрик Coronaflex / прямой элеватор 2.5–3.0 мм / гладилка): лезвие вводится в вестибулярный паз и плавно поворачивается на 90°. Обе половины коронки расходятся без нагрузки на зуб!",
        mis_snippet="Атравматичное снятие коронки: Рассечение металлического/металлокерамического каркаса твердосплавным бором Tri Hawk Talon вестибулярно и окклюзионно до слоя цемента. Разламывание ручным коронкоснимателем рычажного типа без ударных нагрузок. Культя зуба сохранена без повреждений.",
        clinical_pearl="Никогда не сбивайте коронки молотком: 5 минут распиливания твердосплавным бором гарантируют 100% сохранение корня и отсутствие судебных претензий пациента."
    ),
    "zirconia_cutting": CrownRemovalSpec(
        removal_key="zirconia_cutting",
        title="Снятие коронок из монолитного оксида циркония (ZrO2 Cutting)",
        indication="Снятие или трепанация монолитных циркониевых коронок и мостов (Prettau, Katana, 3Y/4Y/5Y-TZP).",
        danger_of_impact_hammer="⛔ Монолитный цирконий не имеет хрупкого фарфорового скола, удары молотком приводят исключительно к перелому корня зуба под десной!",
        burs_and_technique=[
            "1. Специальные Z-боры для циркония: крупнозернистые алмазные боры со специальным гальваническим связующим (Komet 4ZR / Diatech Z-Rex / Meisinger Z-Cut) или цельнотвердосплавные фрезы.",
            "2. Водное охлаждение: МАКСИМАЛЬНОЕ! Не менее 50–60 мл/мин (четырехточечный спрей). Цирконий имеет низкую теплопроводность, в точке контакта мгновенно развивается температура до 800°C (риск коагуляционного некроза культи!).",
            "3. Режим работы: турбина на скорости 160 000 об/мин, легкие прерывистые клюющие движения (pecking motion) без сильного нажима (сильный нажим сжигает алмазные зерна бора за 10 секунд).",
            "4. Пропил вестибулярно и окклюзионно до дентина."
        ],
        splitting_instrument="Ручной рычажный коронкосниматель с плоским лезвием: поворот в пропиле на 90°. Половинки монолитного циркония щелкают и легко снимаются.",
        mis_snippet="Снятие циркониевой коронки: Рассечение монолитного оксида циркония бором Komet 4ZR с обильным водным охлаждением (50 мл/мин). Коронка раскрыта ручным рычажным инструментом без давления на культю. Зуб чист, цемент удален ультразвуком.",
        clinical_pearl="Обычные алмазные боры «лысеют» на цирконии за 30 секунд. Всегда держите в кабинете 2–3 новых специализированных бора для циркония (зеленое кольцо Z-Cut)."
    ),
    "implant_crown_removal": CrownRemovalSpec(
        removal_key="implant_crown_removal",
        title="Снятие коронки на имплантате (Винтовая и цементная фиксация)",
        indication="Раскручивание винта, перелом абатмента, периимплантит, замена реставрации на имплантате.",
        danger_of_impact_hammer="⛔ СТРОЖАЙШИЙ ЗАПРЕТ: Удары молотком по коронке на имплантате приводят к микроперелому кости в зоне остеоинтеграции и мгновенной потере имплантата!",
        burs_and_technique=[
            "1. При винтовой фиксации: прицельный рентген-снимок для точной проекции шахты винта. Перфорация композитной пломбы окклюзионно шаровидным твердосплавным бором до тефлоновой ленты (PTFE).",
            "2. Извлечение тефлона зондом -> очистка шлица винта спиртом -> введение оригинальной отвертки до упора -> выкручивание винта против часовой стрелки.",
            "3. При цементной фиксации (если нет доступа к винту): распиливание коронки твердосплавным бором с вестибулярной и окклюзионной стороны строго до уровня титанового абатмента.",
            "4. Раскрытие коронки ручным рычагом без касания шейки имплантата."
        ],
        splitting_instrument="Оригинальная отвертка имплантационной системы (при винтовой фиксации) или ручной рычаг Coronaflex (при цементной).",
        mis_snippet="Снятие коронки на имплантате: Окклюзионный доступ к шахте винта сформирован шаровидным бором под рентген-контролем. Тефлоновая заглушка удалена. Винт абатмента выкручен оригинальной отверткой без осевой нагрузки на имплантат. Шахта промыта 0.2% CHX.",
        clinical_pearl="Всегда делайте прицельный снимок перед поиском шахты винта: это сбережет титановый абатмент от повреждения бором."
    )
}

def get_crown_removal_spec(key: str) -> Optional[CrownRemovalSpec]:
    clean_k = key.lower().strip()
    aliases = {
        "sectioning_standard": "sectioning_standard", "распил": "sectioning_standard", "снятие": "sectioning_standard", "снять коронку": "sectioning_standard", "молоток": "sectioning_standard",
        "zirconia_cutting": "zirconia_cutting", "циркон": "zirconia_cutting", "распил циркона": "zirconia_cutting", "zirconia": "zirconia_cutting",
        "implant_crown_removal": "implant_crown_removal", "имплант": "implant_crown_removal", "коронка на импланте": "implant_crown_removal", "шахта": "implant_crown_removal"
    }
    resolved = aliases.get(clean_k, clean_k)
    return CROWN_REMOVAL_CATALOG.get(resolved)

get_crown_removal_protocol = get_crown_removal_spec

def format_crown_removal_card(spec: CrownRemovalSpec) -> str:
    tech_block = "\n".join(spec.burs_and_technique)
    return (
        f"✂️ <b>Клинический протокол: {html.escape(spec.title)}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"🎯 <b>Показания:</b> {html.escape(spec.indication)}\n\n"
        f"{spec.danger_of_impact_hammer}\n\n"
        f"🛠 <b>Боры и техника распиливания:</b>\n{tech_block}\n\n"
        f"🔓 <b>Инструмент раскрытия:</b>\n{html.escape(spec.splitting_instrument)}\n\n"
        f"📋 <b>ДЛЯ КОПИРОВАНИЯ В МИС (в 1 тап):</b>\n"
        f"<code>{html.escape(spec.mis_snippet)}</code>\n\n"
        f"💡 <b>Chairside Совет:</b> {html.escape(spec.clinical_pearl)}"
    )

# ==============================================================================
# 2. ИНТЕРАКТИВНАЯ ЗУБНАЯ ФОРМУЛА FDI 11-48: АНАТОМИЯ, ОПАСНЫЕ ЗОНЫ
# ==============================================================================

@dataclass(frozen=True)
class ToothAnatomy:
    fdi: int
    name_ru: str
    roots_count: str
    canals_prob: str
    avg_length_mm: float
    danger_zone: str
    access_cavity: str
    mb2_or_extra_prob: str


FDI_TEETH_DB: Dict[int, ToothAnatomy] = {
    # ── Квадрант 1: Верхний правый (18–11) ──
    18: ToothAnatomy(18, "Верхний правый 3-й моляр", "1–3 корня (часто слиты)", "1–4 канала (вариабельно)", 17.5,
                     "Близость верхнечелюстного синуса и подвисочной ямки. Тонкие стенки корня.",
                     "Овально-треугольный доступ.", "Высокая анатомическая аномальность."),
    17: ToothAnatomy(17, "Верхний правый 2-й моляр", "3 корня (часто сближены)", "3-4 канала (MB2 реже — 40-50%)", 20.0,
                     "Слияние корней, риск С-образного канала (C-shaped).",
                     "Уплощенный треугольник, смещен кпереди.", "MB2 в 45% случаев."),
    16: ToothAnatomy(16, "Верхний правый 1-й моляр", "3 корня (MB, DB, P)", "4 канала (75-90% MB2!)", 20.8,
                     "Медиальная вогнутость MB корня (strip perforation при избыточном flare). Не истончать фуркационную стенку!",
                     "Ромбовидный / трапециевидный, смещен мезиально, не заходить за косой валик (crista obliqua).",
                     "MB2 искать в 93% случаев! На 1-2 мм небно и 1 мм мезиально от устья MB1."),
    15: ToothAnatomy(15, "Верхний правый 2-й премоляр", "1 корень (90%)", "1-2 канала (1 канал 50%, 2 канала 48%)", 21.0,
                     "Тонкая перегородка при разделении на 2 канала в апикальной трети.",
                     "Щечно-небный овал в центре окклюзионной поверхности.", "2 канала в 50%."),
    14: ToothAnatomy(14, "Верхний правый 1-й премоляр", "2 корня (B, P) в 60% / 1 корень с 2 каналами в 35%", "2 канала (90%)", 21.5,
                     "Глубокая мезиальная борозда на шейке зуба! Перфорация бором при доступе — частая ятрогения.",
                     "Узкий щечно-небный овал в центре окклюзионной поверхности.", "3 канала в 1-2%."),
    13: ToothAnatomy(13, "Верхний правый клык", "1 массивный корень", "1 канал (100%)", 26.5,
                     "Самый длинный зуб (до 30 мм!). Стандартного файла 25 мм может не хватить (нужны 28-31 мм).",
                     "Овальный вытянутый доступ.", "1 очень длинный широкий канал."),
    12: ToothAnatomy(12, "Верхний правый латеральный резец", "1 корень", "1 канал (100%)", 22.5,
                     "Дистальный изгиб апикальной трети корня в 80%! Опасность поломки файла при прямом вращении.",
                     "Овальный с небной стороны.", "Канал узкий, часто Dens Invaginatus."),
    11: ToothAnatomy(11, "Верхний правый центральный резец", "1 корень", "1 канал (100%)", 23.0,
                     "Губчатая истонченная кость вестибулярно. Не сошлифовывать режущий край.",
                     "Треугольный доступ основанием к режущему краю с небной стороны.", "1 широкий канал."),

    # ── Квадрант 2: Верхний левый (21–28) ──
    21: ToothAnatomy(21, "Верхний левый центральный резец", "1 корень", "1 канал (100%)", 23.0,
                     "Вестибулярный скос апекса.", "Треугольный доступ с небной стороны.", "1 широкий канал."),
    22: ToothAnatomy(22, "Верхний левый латеральный резец", "1 корень", "1 канал (100%)", 22.5,
                     "Дистально-небный изгиб верхушки корня.", "Овальный доступ.", "Выраженный апикальный изгиб."),
    23: ToothAnatomy(23, "Верхний левый клык", "1 корень", "1 канал (100%)", 26.5,
                     "Длина до 30 мм, массивный щечный гребень.", "Овальный вытянутый доступ с небной стороны.", "Длина 26-31 мм."),
    24: ToothAnatomy(24, "Верхний левый 1-й премоляр", "2 корня (B, P)", "2 канала (90%)", 21.5,
                     "Выраженная мезиальная поддесневая вогнутость корня (mesial concavity).",
                     "Овал строго по щечно-небной линии.", "2 корня и 2 канала."),
    25: ToothAnatomy(25, "Верхний левый 2-й премоляр", "1 корень", "1-2 канала", 21.0,
                     "Апикальное искривление в дистальную сторону.", "Щечно-небный овал в центре окклюзионной поверхности.", "2 канала в 50%."),
    26: ToothAnatomy(26, "Верхний левый 1-й моляр", "3 корня (MB, DB, P)", "4 канала (75-90% MB2!)", 20.8,
                     "Медиальная вогнутость MB корня (Danger Zone на дистальной стороне MB).",
                     "Трапециевидный доступ в мезиальной половине коронки.",
                     "MB2 в 93%! Всегда ультразвуком счищать дентинный козырек от MB1 к P."),
    27: ToothAnatomy(27, "Верхний левый 2-й моляр", "3 корня (часто сближены)", "3-4 канала", 20.0,
                     "Тонкий дентин между устьями при сходящихся корнях.",
                     "Вытянутый треугольник.", "MB2 в 45%."),
    28: ToothAnatomy(28, "Верхний левый 3-й моляр", "1–3 корня", "1–4 канала", 17.5,
                     "Близость верхнечелюстного синуса.", "Овальный доступ.", "Аномальная анатомия каналов."),

    # ── Квадрант 3: Нижний левый (31–38) ──
    31: ToothAnatomy(31, "Нижний левый центральный резец", "1 плоский корень", "1-2 канала (2 канала в 40%!)", 20.5,
                     "Крайне узкий медио-дистально корень. Второй канал ЯЗЫЧНЫЙ (часто пропускается без микроскопа)!",
                     "Вытянутый овал от цингулума до режущего края.", "2 канала (губной и язычный) в 40%."),
    32: ToothAnatomy(32, "Нижний левый латеральный резец", "1 плоский корень", "1-2 канала (2 канала в 44%!)", 21.0,
                     "Тонкие боковые стенки. Язычный канал спрятан под уступом.", "Овальный доступ от цингулума к режущему краю.", "2 канала в 40-45%."),
    33: ToothAnatomy(33, "Нижний левый клык", "1 корень (редко 2 корня)", "1-2 канала (2 канала в 15%)", 25.5,
                     "Большая длина (25-28 мм), щечно-язычная ширина.", "Овальный вытянутый доступ с язычной стороны.", "2 канала в 15% (губной/язычный)."),
    34: ToothAnatomy(34, "Нижний левый 1-й премоляр", "1 корень", "1-2 канала (2 канала в 25-30%!)", 21.5,
                     "Наклон коронки язычно относительно корня! Риск перфорации щечной стенки при прямом сверлении.",
                     "Овальный, смещен щечно от центральной фиссуры.", "Деление канала на 2 в средней или апикальной трети."),
    35: ToothAnatomy(35, "Нижний левый 2-й премоляр", "1 корень", "1 канал (85%), 2 канала (14%)", 22.0,
                     "Близость ментального отверстия (foramen mentale) к апексу!",
                     "Овальный доступ.", "2 канала в 15%."),
    36: ToothAnatomy(36, "Нижний левый 1-й моляр", "2 корня (M, D) [редко Radix Entomolaris]", "3-4 канала (M: 2 канала в 95%; D: 2 канала в 35-40%)", 21.0,
                     "⚠️ DANGER ZONE: Дистальная стенка мезиального корня (обращенная к фуркации)! Толщина дентина всего 1.0-1.2 мм. Опасность ленточной перфорации (strip-perf).",
                     "Трапециевидный / прямоугольный, основанием к мезиальной стенке.",
                     "Radix Entomolaris (доп. дистально-язычный корень) в 5-15% случаев."),
    37: ToothAnatomy(37, "Нижний левый 2-й моляр", "2 корня (высокая частота слияния)", "3 канала / C-shape (до 15-20%)", 20.0,
                     "C-shaped каналы! Тонкое дно и стенка в язычном направлении. Не расширять агрессивными борами!",
                     "Трапеция или дугообразный паз при C-канале.",
                     "С-образный канал: объединение MB-ML-D перешейком."),
    38: ToothAnatomy(38, "Нижний левый 3-й моляр", "1–3 корня", "2–4 канала", 18.0,
                     "Близость нижнечелюстного канала (n. alveolaris inferior). Слияние корней.",
                     "Трапециевидный доступ со смещением мезиально.", "Высокая вариабельность."),

    # ── Квадрант 4: Нижний правый (48–41) ──
    41: ToothAnatomy(41, "Нижний правый центральный резец", "1 плоский корень", "1-2 канала (40%)", 20.5,
                     "Плоский корень, перфорация апроксимальных стенок.", "Вытянутый овал от цингулума до режущего края.", "2 канала (губной и язычный) в 40%."),
    42: ToothAnatomy(42, "Нижний правый латеральный резец", "1 плоский корень", "1-2 канала (44%)", 21.0,
                     "Тонкие стенки, язычный канал.", "Овальный доступ от цингулума к режущему краю.", "2 канала (губной и язычный) в 44%."),
    43: ToothAnatomy(43, "Нижний правый клык", "1 корень", "1-2 канала (15%)", 25.5,
                     "Большая длина.", "Овальный вытянутый доступ с язычной стороны.", "2 канала в 15%."),
    44: ToothAnatomy(44, "Нижний правый 1-й премоляр", "1 корень", "1-2 канала (второй язычный канал часто пропускают)", 21.5,
                     "Язычный наклон коронки, риск перфорации вестибулярно.", "Овальный доступ, смещен щечно от центральной фиссуры.", "2 канала в 25%."),
    45: ToothAnatomy(45, "Нижний правый 2-й премоляр", "1 корень", "1 канал (85%)", 22.0,
                     "Ментальный нерв выходит в проекции апекса.", "Овальный щечно-язычный доступ в центре фиссуры.", "1-2 канала."),
    46: ToothAnatomy(46, "Нижний правый 1-й моляр", "2 корня (M, D) + Radix в 10%", "3-4 канала (Middle Mesial канал в 15%!)", 21.0,
                     "⚠️ DANGER ZONE: Дистальная поверхность мезиального корня (внутренняя кривизна). Опасность ленточной strip-перфорации! Антикурватурное препарирование обязательно!",
                     "Трапециевидный доступ в мезиально-центральной трети.",
                     "Ищи Middle Mesial (средний мезиальный) в бороздке между MB и ML каналом!"),
    47: ToothAnatomy(47, "Нижний правый 2-й моляр", "2 корня", "3 канала / C-shape в 12%", 20.0,
                     "Опасность strip-перфорации при глубоком желобке фуркации.",
                     "Трапециевидный доступ.", "C-образная анатомия."),
    48: ToothAnatomy(48, "Нижний правый 3-й моляр", "1–3 корня", "2–4 канала", 18.0,
                     "Близость нижнечелюстного канала (n. alveolaris inferior). Слияние корней.",
                     "Трапециевидный доступ.", "C-образный канал в 10%.")
}


def get_tooth_anatomy(fdi: int) -> Optional[ToothAnatomy]:
    """Возвращает анатомический профиль зуба по номеру FDI (11-48)."""
    return FDI_TEETH_DB.get(fdi)


def format_tooth_card(t: ToothAnatomy) -> str:
    """Форматирует практичную выжимку по анатомии зуба для Telegram."""
    return (
        f"🦷 <b>Зуб {t.fdi} — {html.escape(t.name_ru)}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"📏 <b>Средняя длина:</b> <code>{t.avg_length_mm} мм</code>\n"
        f"🌿 <b>Корни и каналы:</b> {html.escape(t.roots_count)} | <b>{html.escape(t.canals_prob)}</b>\n"
        f"🔍 <b>Скрытая анатомия:</b> {html.escape(t.mb2_or_extra_prob)}\n\n"
        f"🚨 <b>DANGER ZONE (Зона риска перфорации):</b>\n"
        f"⚠️ <i>{html.escape(t.danger_zone)}</i>\n\n"
        f"🎯 <b>Окклюзионный эндо-доступ:</b>\n"
        f"• {html.escape(t.access_cavity)}"
    )


# ==============================================================================
# 3. ЭКСТРЕННАЯ АНЕСТЕЗИЯ У КРЕСЛА: БУФЕРИЗАЦИЯ 8.4% СОДОЙ И БЛОКАДЫ
# ==============================================================================

CHAIRSIDE_ANESTHESIA_RESCUE = {
    "buffering": {
        "title": "⚡ Экспресс-буферизация артикаина 8.4% NaHCO3 (устранение ацидоза)",
        "recipe": (
            "<b>🧪 РЕЦЕПТ СМЕШИВАНИЯ У КРЕСЛА ЗА 30 СЕКУНД:</b>\n"
            "1. Возьмите стандартную карпулу <b>4% Артикаина</b> (1.7 или 1.8 мл с адреналином 1:100 000 / 1:200 000).\n"
            "2. Инсулиновым шприцем наберите <b>0.18 мл</b> (ровно 18 единиц на U-100) раствора <b>Натрия гидрокарбоната 8.4%</b>.\n"
            "3. Отожмите поршень карпулы назад на 0.2 мл (или выпустите 0.18 мл анестетика через иглу).\n"
            "4. Введите <b>0.18 мл 8.4% соды</b> через резиновую мембрану внутрь карпулы.\n"
            "5. Медленно переверните карпулу 2-3 раза (не трясти, чтобы не дегазировать CO2!).\n\n"
            "<b>🔬 БИОЛОГИЧЕСКИЙ ЭФФЕКТ:</b>\n"
            "• pH карпулы мгновенно поднимается с кислого <b>3.5</b> до физиологического <b>7.35–7.45</b>.\n"
            "• Концентрация незаряженной (липофильной) формы анестетика возрастает в <b>20 раз</b>.\n"
            "• <b>Онсет (наступление блокады): 60-90 секунд</b> вместо 10-15 минут!\n"
            "• Полное отсутствие жжения и боли при введении."
        )
    },
    "gow_gates": {
        "title": "🎯 Блокада Гоу-Гейтса (Gow-Gates) — 100% ствол V3",
        "protocol": (
            "<b>🎯 ТЕХНИКА GOW-GATES (КОГДА СОРВАЛАСЬ МАНДИБУЛЯРКА):</b>\n"
            "1. <b>Положение:</b> Пациент максимально широко открывает рот. Голова запрокинута.\n"
            "2. <b>Ориентиры:</b> Межзрачковая линия и линия от угла рта к межкозелковой вырезке уха (Tragus).\n"
            "3. <b>Точка вкола:</b> Слизистая медиальнее сухожилия височной мышцы на уровне медио-палатинального бугра 2-го верхнего моляра.\n"
            "4. <b>Направление:</b> Длинная игла 27G направляется от противоположного угла рта через мезиальный бугор верхнего 2-го моляра к козелку уха.\n"
            "5. <b>Костный упор:</b> Глубина погружения <b>25 мм</b> строго до костного упора (латеральная сторона шейки мыщелкового отростка!). Без кости раствор не вводить!\n"
            "6. <b>Доза:</b> Аспирация (риск сосуда < 2%) -> ввести <b>1.7-1.8 мл</b> артикаина.\n"
            "7. <b>Важно:</b> Попросить пациента держать рот открытым еще <b>2 минуты</b> после инъекции (раствор диффундирует к стволу V3)."
        )
    },
    "vazirani_akinosi": {
        "title": "🔒 Блокада Вазирани-Акинози (Vazirani-Akinosi) при тризме / закрытом рте",
        "protocol": (
            "<b>🔒 ТЕХНИКА VAZIRANI-AKINOSI (ЗАКРЫТЫЙ РОТ / КОНТРАКТУРА):</b>\n"
            "1. <b>Положение:</b> Зубы сомкнуты в привычной окклюзии. Щека отведена зеркалом.\n"
            "2. <b>Точка вкола:</b> В десну на уровне слизисто-десневой границы верхних моляров, параллельно окклюзионной плоскости.\n"
            "3. <b>Направление:</b> Игла скользит кзади вдоль медиальной поверхности ветви нижней челюсти на глубину <b>25 мм</b> в крыловидно-нижнечелюстное пространство.\n"
            "4. <b>Костный упор:</b> НЕ ТРЕБУЕТСЯ! Игла находится свободно в тканях.\n"
            "5. <b>Доза:</b> Ввести <b>1.7 мл</b> артикаина.\n"
            "6. Обезболивает n. alveolaris inferior, n. lingualis и n. mylohyoideus одновременно."
        )
    },
    "intraosseous": {
        "title": "🦴 Интраоссальная анестезия (Quicksleeper / X-Tip) — спасение нижних 6 и 7",
        "protocol": (
            "<b>🦴 ИНТРАОССАЛЬНАЯ ИНЪЕКЦИЯ (ЭФФЕКТИВНОСТЬ 98%):</b>\n"
            "1. Инфильтрация 0.2 мл в десневой сосочек дистальнее проблемного зуба.\n"
            "2. Перфорация кортикальной пластинки иглой/дрилем в межзубной перегородке на 2 мм ниже сосочка под углом 90° к кости.\n"
            "3. Ощущение провала в губчатую кость.\n"
            "4. Медленное введение 0.9–1.7 мл 4% артикаина прямо в спонгиозу.\n"
            "5. Мгновенная пульпарная анестезия за 15 секунд без онемения мягких тканей лица!"
        )
    }
}


# ==============================================================================
# 4. ЭКСТРЕННАЯ ФАРМАКОТЕРАПИЯ: КАЛЬКУЛЯТОР И ТЕКСТ РЕЦЕПТА В TELEGRAM
# ==============================================================================

@dataclass
class PrescriptionResult:
    drug_name: str
    dosage: str
    regimen: str
    duration_days: str
    warning: str
    patient_message_text: str


def calculate_antibiotic(weight_kg: float, is_child: bool = False, allergy_penicillin: bool = False,
                         severe_infection: bool = False, is_prophylaxis: bool = False) -> PrescriptionResult:
    """Расчет антибиотика с генерацией текста для пациента (включая протокол профилактики эндокардита AHA/ESE)."""
    w = max(5.0, min(150.0, float(weight_kg)))

    # ── ПРОТОКОЛ АНТИБИОТИКОПРОФИЛАКТИКИ ИНФЕКЦИОННОГО ЭНДОКАРДИТА (AHA / ESE / ADA 2021) ──
    if is_prophylaxis:
        if allergy_penicillin:
            if is_child or w < 40:
                child_mg = min(500.0, round(w * 15))
                ml_dose = round(child_mg * 5 / 200, 1)
                p_msg = (
                    f"🛡 <b>Профилактика инфекционного эндокардита у ребенка ({w:g} кг):</b>\n"
                    f"⚠️ <b>Аллергия на пенициллины!</b>\n"
                    f"• Препарат выбора: <b>Азитромицин (Сумамед) суспензия 200 мг / 5 мл</b>\n"
                    f"• Дозировка: <b>{ml_dose} мл</b> ({int(child_mg)} мг = 15 мг/кг)\n"
                    f"• Как принимать: <b>ОДНОКРАТНО строго за 30–60 минут до начала процедуры</b>.\n\n"
                    f"⛔ <b>КАТЕГОРИЧЕСКИЙ КЛИНИЧЕСКИЙ ЗАПРЕТ (AHA 2021 Update):</b>\n"
                    f"<i>Клиндамицин (Далацин) строго исключен из рекомендаций из-за смертельного риска "
                    f"псевдомембранозного колита (Clostridioides difficile)!</i>"
                )
                return PrescriptionResult("Азитромицин (суспензия 200/5)", f"{ml_dose} мл ({int(child_mg)} мг)",
                                          "За 30-60 мин до процедуры", "1 день (разово)",
                                          "КЛИНДАМИЦИН КАТЕГОРИЧЕСКИ ЗАПРЕЩЕН!", p_msg)
            else:
                p_msg = (
                    "🛡 <b>Профилактика инфекционного эндокардита (AHA / ADA Update 2021):</b>\n"
                    "⚠️ <b>Пациент с АЛЛЕРГИЕЙ на пенициллин:</b>\n\n"
                    "1. <b>Препарат первого выбора (при тяжелой аллергии/анафилаксии):</b>\n"
                    "   • <b>Азитромицин 500 мг</b> ИЛИ <b>Кларитромицин 500 мг</b>\n"
                    "   • Доза: <b>1 таблетка (500 мг) ОДНОКРАТНО за 30–60 минут до процедуры</b>.\n"
                    "2. <b>Альтернатива (при отсутствии анафилаксии/ангиоотека):</b>\n"
                    "   • <b>Цефалексин 2.0 г</b> (4 капсулы по 500 мг) за 30–60 минут.\n\n"
                    "⛔ <b>КАТЕГОРИЧЕСКИЙ КЛИНИЧЕСКИЙ ЗАПРЕТ:</b>\n"
                    "<i>Клиндамицин (Далацин) ПОЛНОСТЬЮ ИСКЛЮЧЕН из всех международных протоколов профилактики "
                    "из-за доказанного риска летального колита Clostridioides difficile даже после однократной дозы!</i>"
                )
                return PrescriptionResult("Азитромицин 500 мг / Кларитромицин 500 мг (разово)", "500 мг однократно",
                                          "За 30–60 мин до процедуры", "1 день (однократно)",
                                          "КЛИНДАМИЦИН СТРОГО ИСКЛЮЧЕН (риск C. difficile)!", p_msg)
        else:
            if is_child or w < 40:
                child_mg = min(2000.0, round(w * 50))
                ml_dose = round(child_mg * 5 / 250, 1)
                p_msg = (
                    f"🛡 <b>Профилактика инфекционного эндокардита у ребенка ({w:g} кг):</b>\n"
                    f"• Препарат: <b>Амоксициллин (суспензия 250 мг / 5 мл)</b>\n"
                    f"• Дозировка: <b>{ml_dose} мл</b> ({int(child_mg)} мг = 50 мг/кг, макс 2 г)\n"
                    f"• Принять: <b>ОДНОКРАТНО строго за 30–60 минут до начала процедуры</b>.\n"
                    f"• Запить водой. Курсовой прием после процедуры НЕ требуется!"
                )
                return PrescriptionResult("Амоксициллин (суспензия 250/5)", f"{ml_dose} мл ({int(child_mg)} мг)",
                                          "Однократно за 30-60 мин до процедуры", "1 день (однократно)",
                                          "Повторный прием после процедуры не требуется", p_msg)
            else:
                p_msg = (
                    "🛡 <b>Профилактика инфекционного эндокардита (AHA / ESE / ADA):</b>\n"
                    "• Препарат: <b>Амоксициллин 2.0 г (2000 мг)</b>\n"
                    "• Форма: <b>2 таблетки по 1000 мг</b> (или 4 таблетки по 500 мг)\n"
                    "• Как принимать: <b>ОДНОКРАТНО строго за 30–60 минут до начала процедуры</b>.\n"
                    "• Запить полным стаканом воды.\n"
                    "💡 <i>Продолжать прием антибиотика после процедуры НЕ требуется! "
                    "При пропуске премедикации дозу можно принять не позднее чем через 2 часа после вмешательства.</i>"
                )
                return PrescriptionResult("Амоксициллин 2.0 г (разово)", "2000 мг однократно",
                                          "За 30–60 мин до процедуры", "1 день (однократно)",
                                          "Курсовой прием после процедуры не требуется", p_msg)

    # ── КУРСОВАЯ ЛЕЧЕБНАЯ АНТИБИОТИКОТЕРАПИЯ ПРИ ОСТРОМ ВОСПАЛЕНИИ ──
    """Расчет антибиотика с генерацией текста для пациента."""
    w = max(5.0, min(150.0, float(weight_kg)))

    if allergy_penicillin:
        if is_child or w < 40:
            daily_dose = w * 10
            regimen = "1 раз в сутки за 1 час до еды или через 2 часа после"
            dur = "3 дня (или 5 дней)"
            p_msg = (
                f"💊 <b>Назначение антибиотика (при аллергии на пенициллин):</b>\n"
                f"• Препарат: <b>Азитромицин (Сумамед) суспензия 200 мг / 5 мл</b>\n"
                f"• Дозировка: <b>{round(daily_dose * 5 / 200, 1)} мл</b> 1 раз в день\n"
                f"• Курс: строго <b>3 дня подряд</b> в одно и то же время.\n"
                f"• Принимать: строго за 1 час до еды или через 2 часа после еды.\n"
                f"⚠️ <i>При появлении сыпи или расстройства желудка немедленно связаться с доктором!</i>"
            )
            return PrescriptionResult("Азитромицин (суспензия)", f"{daily_dose} мг/сут", regimen, dur,
                                      "Не принимать одновременно с антацидами!", p_msg)
        else:
            p_msg = (
                "💊 <b>Памятка по приему антибиотика (при аллергии на пенициллины):</b>\n"
                "• Препарат: <b>Кларитромицин (Клацид) 500 мг</b>\n"
                "• Как принимать: по <b>1 таблетке 2 раза в день</b> (каждые 12 часов) во время или после еды.\n"
                "• Длительность: <b>5 дней подряд</b> (не бросать, даже если перестало болеть!).\n"
                "• Запивать: полным стаканом чистой воды.\n"
                "⚠️ <i>Исключить алкоголь на весь период приема. При диарее добавить пробиотик (Энтерол / Максилак).</i>"
            )
            return PrescriptionResult("Кларитромицин 500 мг", "500 мг 2 раза в день", "Каждые 12 часов после еды", "5-7 дней",
                                      "Мониторинг при аритмиях (удлинение QT)", p_msg)

    if is_child or w < 40:
        # Суспензия 4:1 (250 мг амоксициллина + 62.5 мг клавуланата / 5 мл):
        # ограничиваем амоксициллин (25–45 мг/кг/сут, макс 875 мг/доза и 1750 мг/сут) И клавуланат
        # (строго <= 10 мг/кг/сут И <= 250 мг/сут -> в пропорции 4:1 амоксициллин <= min(40*w, 1000) мг/сут).
        max_amox_by_weight = min(w * 45.0, 1750.0)
        max_amox_by_clav_4to1 = min(w * 10.0 * 4.0, 250.0 * 4.0)
        total_mg = min(max_amox_by_weight, max_amox_by_clav_4to1)
        single_mg = min(total_mg / 2.0, 875.0)
        total_mg = single_mg * 2.0
        # Консервативное округление объёма строго ВНИЗ до 0.1 мл (не превышаем лимит клавуланата).
        ml_single = math.floor((single_mg * 5.0 / 250.0) * 10.0 + 1e-9) / 10.0
        actual_single_mg = round(ml_single * 250.0 / 5.0, 1)
        actual_daily_amox = round(actual_single_mg * 2.0, 1)
        actual_daily_clav = round(actual_daily_amox / 4.0, 1)
        p_msg = (
            f"💊 <b>Назначение антибиотика ребенку (вес {w:g} кг):</b>\n"
            f"• Препарат: <b>Амоксиклав (Аугментин) суспензия 4:1 (250 мг + 62.5 мг / 5 мл)</b>\n"
            f"• Дозировка: по <b>{ml_single:.1f} мл</b> 2 раза в день (каждые 12 часов; "
            f"амоксициллин <b>{actual_single_mg:g} мг</b>/приём, <b>{actual_daily_amox:g} мг/сут</b>; "
            f"клавуланат <b>{actual_daily_clav:g} мг/сут</b> ≤ 10 мг/кг/сут и ≤ 250 мг/сут).\n"
            f"• <i>Округление дозы выполнено строго вниз; для режимов &gt; 40 мг/кг/сут или веса ближе к 40 кг применяйте суспензию 7:1 (400/57 мг/5 мл) либо взрослые таблетки.</i>\n"
            f"• Курс: <b>5-7 дней</b> строго по часам (например, в 9:00 и в 21:00).\n"
            f"• Давать: в начале приема пищи (для защиты животика).\n"
            f"• Готовую суспензию хранить строго <b>в холодильнике</b> (годен 7 дней)!"
        )
        return PrescriptionResult(
            "Амоксициллин+Клавуланат (суспензия 250/62.5 мг/5 мл, 4:1)",
            f"{ml_single:.1f} мл ({actual_single_mg:g} мг/приём; {actual_daily_amox:g}/{actual_daily_clav:g} мг/сут)",
            "2 раза в сутки каждые 12 ч",
            "5-7 дней",
            "Клавуланат ограничен ≤10 мг/кг/сут и ≤250 мг/сут! Хранить суспензию в холодильнике!",
            p_msg,
        )
    else:
        if severe_infection:
            p_msg = (
                "💊 <b>Усиленная схема антибиотикотерапии (периостит / абсцесс):</b>\n"
                "1. <b>Амоксиклав (Аугментин) 875/125 мг:</b>\n"
                "   — по 1 таблетке <b>2 раза в день</b> (каждые 12 часов) в начале еды. Курс 7 дней.\n"
                "2. <b>Метронидазол (Трихопол) 500 мг:</b>\n"
                "   — по 1 таблетке <b>3 раза в день</b> (каждые 8 часов) после еды. Курс 5-7 дней.\n"
                "⚠️ <b>КАТЕГОРИЧЕСКИ ЗАПРЕЩЕН ЛЮБОЙ АЛКОГОЛЬ!</b> Метронидазол вызывает тяжелейшую дисульфирамовую реакцию (рвота, коллапс, тахикардия)."
            )
            return PrescriptionResult("Амоксиклав 875/125 + Метронидазол 500", "Амоксиклав 2 р/сут + Метронидазол 3 р/сут",
                                      "Каждые 12 ч / каждые 8 ч", "7 дней", "Дисульфирамоподобный эффект с алкоголем!", p_msg)
        else:
            p_msg = (
                "💊 <b>Памятка по приему антибиотика:</b>\n"
                "• Препарат: <b>Амоксиклав (Аугментин) 875 мг + 125 мг</b>\n"
                "• Дозировка: по <b>1 таблетке 2 раза в день</b> (ровно через 12 часов: например, 8:00 и 20:00).\n"
                "• Принимать: в самом начале приема пищи, запивая стаканом воды.\n"
                "• Курс: <b>5 дней подряд</b> без пропусков.\n"
                "⚠️ <i>Если возникнет расстройство желудка — добавьте Энтерол по 1 капсуле 2 раза в день.</i>"
            )
            return PrescriptionResult("Амоксиклав 875/125 мг", "1 таб (875/125) 2 р/сут", "Каждые 12 часов с едой", "5 дней",
                                      "При диарее добавить пробиотик", p_msg)


def calculate_analgesia(has_gastritis: bool = False, severe_pain: bool = True) -> str:
    """Генерация готовой схемы обезболивания для пациента."""
    if has_gastritis:
        return (
            "🛡 <b>Обезболивание при чувствительном желудке / гастрите:</b>\n"
            "• <b>1-я линия — Парацетамол 500 мг:</b> по 1–2 таблетки при боли (не более 4 г/сут у взрослых; снижать при печёночной патологии).\n"
            "• <b>Резерв (по строгим показаниям) — Нимесулид (Нимесил 100 мг):</b> по 1 пакетику после еды (макс 2 раза в день, минимально короткий курс).\n"
            "  ⚠️ <i>Нимесулид НЕ является полностью безопасным для ЖКТ: сохраняются риски язв и кровотечений ЖКТ, гепатотоксичности; строго противопоказан в III триместре беременности и детям &lt;12 лет!</i>\n"
            "• <b>Защита желудка (при назначении НПВП):</b> капсула Омепразола (или Омез) 20 мг за 20 минут до завтрака."
        )
    return (
        "⚡ <b>«Золотой стандарт» обезболивания (синергия Ибупрофен + Парацетамол):</b>\n"
        "<i>Доказано: комбинация действует мощнее наркотических анальгетиков без привыкания!</i>\n\n"
        "• <b>Схема при сильной боли:</b>\n"
        "  1 таблетка <b>Ибупрофена 400 мг</b> + 1 таблетка <b>Парацетамола 500 мг</b> ОДНОВРЕМЕННО после еды.\n"
        "• Интервал между повторными приемами: <b>не менее 6-8 часов</b>.\n"
        "• Не принимать более 3-4 дней подряд.\n"
        "• Обязательно запивать полным стаканом воды, не пить на голодный желудок!"
    )


def dexamethasone_emergency_card() -> str:
    """Карточка экстренного дексаметазона для врача."""
    return (
        "💉 <b>Дексаметазон при тяжелом эндодонтическом flare-up / сложном удалении зуба мудрости:</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "• <b>Внутримышечно (в кресле):</b> 4 мг – 8 мг (1-2 ампулы) однократно сразу после манипуляции.\n"
        "• <b>Внутрь (таблетки):</b> 4 мг за 1 час до вмешательства или сразу после.\n"
        "• <b>Результат:</b> Снижает постоперационный отек на 70%, блокирует выброс простагландинов и тризм жевательных мышц.\n"
        "⚠️ <b>Противопоказания:</b> Острая язва ЖКТ, неконтролируемый сахарный диабет (вызывает скачок глюкозы!), системные микозы."
    )


# ==============================================================================
# 5. СКОРАЯ ПОМОЩЬ ПО ОБЛОМКАМ ИНСТРУМЕНТОВ (SEPARATED INSTRUMENTS PROTOCOL)
# ==============================================================================

@dataclass(frozen=True)
class FragmentProtocol:
    level: str
    action: str
    ultrasound_allowed: bool
    risk_of_perforation: str
    technique_steps: List[str]
    patient_disclosure_script: str


FRAGMENT_PROTOCOLS: Dict[str, FragmentProtocol] = {
    "coronal_orifice": FragmentProtocol(
        level="Устье / Верхняя треть",
        action="ИЗВЛЕЧЕНИЕ (Removal)",
        ultrasound_allowed=True,
        risk_of_perforation="Низкий (при прямой видимости под микроскопом)",
        technique_steps=[
            "1. Прямолинейный доступ под микроскопом (убрать нависающие края доступа бором Мюллера или Start-X #1).",
            "2. Освободить 1.5–2 мм головки обломка ультразвуковой насадкой с алмазным напылением (Start-X #4, ET25).",
            "3. Работать на МИНИМАЛЬНОЙ мощности сухим ультразвуком или воздухом, против часовой стрелки (CCW) вокруг отломка.",
            "4. Как только фрагмент начнет вибрировать — промыть NaOCl, обломок часто всплывает в потоке ирриганта."
        ],
        patient_disclosure_script="«В процессе обработки узкого устья инструмент отделился. Мы работаем под увеличением и безопасно извлекли его фрагмент, канал чист и герметичен»."
    ),
    "middle_straight": FragmentProtocol(
        level="Средняя треть ДО изгиба",
        action="ИЗВЛЕЧЕНИЕ или BYPASS (Платформа + Ультразвук)",
        ultrasound_allowed=True,
        risk_of_perforation="Средний (контролировать толщину стенок корня!)",
        technique_steps=[
            "1. Создание платформы (Staging Platform): модифицированным Gates Glidden #3 со срезанным кончиком уплощить дно до видимости верхушки обломка.",
            "2. Ультразвуковая насадка без напыления (EndoSuccess ET20, тонкая игла): деликатное расшатывание с внутренней стенки канала.",
            "3. Альтернатива: механическая петля (Terauchi Extraction Kit / Yoshi Loop / инъекционная игла 27G со струной 0.1 мм). Захват за свободный кончик и тракция кнаружи."
        ],
        patient_disclosure_script="«В изогнутом корне канальный инструмент дал усталостный скол. Мы вывели фрагмент под оптическим контролем без истончения корня»."
    ),
    "middle_curved": FragmentProtocol(
        level="Средняя или Апикальная треть ЗА ИЗГИБОМ",
        action="BYPASS (Обход) — УЛЬТРАЗВУК СТРОГО ЗАПРЕЩЕН!",
        ultrasound_allowed=False,
        risk_of_perforation="КРИТИЧЕСКИ ВЫСОКИЙ (>70% strip-perforation при попытке ультразвука!)",
        technique_steps=[
            "1. 🛑 СТОП ультразвук! Ультразвуковая насадка за изгибом пробьет корень насквозь в фуркацию за 5 секунд.",
            "2. Тактика — BYPASS (обход):",
            "   а) Заполнить канал 17% раствором ЭДТА или гелем RC-Prep.",
            "   б) Взять новый стальной ручной K-файл #08 или #10 (C-Pilot / D-Finder с жестким телом).",
            "   в) Предварительно согнуть кончик инструмента на 1.5 мм под углом 45°.",
            "   г) Аккуратными поисковыми движениями (watch-winding) искать микрощель между фрагментом и наружной (безопасной) стенкой изгиба.",
            "   д) Пройти за обломок на полную рабочую длину -> зафиксировать апекслокатором.",
            "   е) Не вынимая файл, разработать ход возвратно-поступательными движениями до свободного скольжения.",
            "   ж) Перейти на #15 K-файл -> затем машинный реципрокный файл (WaveOne Gold Small) в обход обломка.",
            "3. Обломок остается замурованным в дентинной стружке и силере (биологически инертен)."
        ],
        patient_disclosure_script="«Из-за анатомической кривизны корня микро-инструмент заклинило на повороте. Мы обошли его специальными микрофайлами, полностью очистили и запломбировали канал за ним на всю длину. Сам титановый фрагмент замурован в пломбировочном материале и не мешает заживлению»."
    ),
    "apical_beyond": FragmentProtocol(
        level="Выход за апекс в периодонт",
        action="КОНСЕРВАЦИЯ / РЕЗЕКЦИЯ (Хирургия)",
        ultrasound_allowed=False,
        risk_of_perforation="Не травмировать периапикальные ткани через канал!",
        technique_steps=[
            "1. Не пытаться тянуть файл назад цангами через апикальное отверстие — сломается еще дальше.",
            "2. Если периодонтита нет — плотная обтурация биокерамикой (MTA / Bio-C Sealer) и наблюдение раз в 6 месяцев.",
            "3. Если есть очаг деструкции или симптомы — эндодонтическая микрохирургия (резекция верхушки корня с извлечением фрагмента со стороны костного окна и ретроградным пломбированием Biodentine)."
        ],
        patient_disclosure_script="«Кончик инструмента находится за верхушкой корня в костной ткани. Мы загерметизировали канал биокерамикой. При необходимости вопрос решается микрохирургически за 20 минут»."
    )
}


def get_fragment_protocol(level_key: str) -> Optional[FragmentProtocol]:
    return FRAGMENT_PROTOCOLS.get(level_key)


def format_fragment_card(p: FragmentProtocol) -> str:
    steps = "\n".join(p.technique_steps)
    uz_badge = "✅ РАЗРЕШЕН (минимальная мощность)" if p.ultrasound_allowed else "🛑 КАТЕГОРИЧЕСКИ ЗАПРЕЩЕН!"
    return (
        f"💔 <b>Протокол спасения: Обломок инструмента ({html.escape(p.level)})</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"🎯 <b>Тактика:</b> <b>{html.escape(p.action)}</b>\n"
        f"🔊 <b>Ультразвук:</b> {uz_badge}\n"
        f"⚠️ <b>Риск перфорации:</b> {html.escape(p.risk_of_perforation)}\n\n"
        f"<b>🛠 Пошаговый алгоритм у кресла:</b>\n"
        f"{steps}\n\n"
        f"🗣 <b>Юридически безопасный разговор с пациентом:</b>\n"
        f"<i>{html.escape(p.patient_disclosure_script)}</i>"
    )


# ==============================================================================
# 6. ЭКСПРЕСС-КОНСИЛИУМ: «СПАСАТЬ ИЛИ УДАЛЯТЬ?»
# ==============================================================================

@dataclass
class ToothPrognosisScore:
    total_score: int  # 0 to 100
    verdict: str
    color: str
    reasons: List[str]
    patient_explanation: str


def evaluate_tooth_preservation(
    ferrule_mm: float,
    wall_thickness_mm: float,
    root_fracture_suspected: bool,
    bone_support_percent: int,
    endo_perio_combined: bool,
    furcation_involved: bool
) -> ToothPrognosisScore:
    """Оценка целесообразности сохранения зуба по биомеханическим критериям."""
    score = 100
    reasons = []

    # 1. Феррул (Ferrule)
    if ferrule_mm < 0.5:
        score -= 35
        reasons.append("❌ Отсутствует феррул (<1 мм): нет ободка для кругового обхвата коронкой, риск перелома корня под нагрузкой >80%.")
    elif ferrule_mm < 1.5:
        score -= 15
        reasons.append("⚠️ Дефицит феррула (1.0-1.5 мм): требуется хирургическое удлинение коронковой части или ортодонтическая экструзия.")
    else:
        reasons.append("✅ Достаточный феррул-эффект (>1.5-2 мм).")

    # 2. Толщина стенок
    if wall_thickness_mm < 1.0:
        score -= 15
        reasons.append("⚠️ Истонченные стенки (<1 мм): высокий риск раскола корня штифтовой конструкцией.")

    # 3. Вертикальная трещина корня (Vertical Root Fracture)
    if root_fracture_suspected:
        score = 0
        reasons.append("🛑 АБСОЛЮТНОЕ ПОКАЗАНИЕ К УДАЛЕНИЮ: Вертикальный перелом/трещина корня не подлежит восстановлению. Любые попытки лечения — ятрогения и потеря кости под будущий имплантат.")
        return ToothPrognosisScore(0, "БЕЗУСЛОВНОЕ УДАЛЕНИЕ", "🔴", reasons,
                                   "«В корне зуба образовалась глубокая продольная трещина. Спасти зуб невозможно, корень расколот. Чтобы не потерять окружающую челюстную кость, показано бережное удаление с последующей установкой имплантата».")

    # 4. Костная поддержка
    if bone_support_percent < 30:
        score -= 35
        reasons.append("❌ Критическая потеря кости (<30% длины корня): соотношение коронка/корень неблагоприятное (>1.5:1).")
    elif bone_support_percent < 50:
        score -= 15
        reasons.append("⚠️ Умеренная потеря кости (30-50% длины корня).")

    # 5. Фуркация и пародонт
    if furcation_involved:
        score -= 20
        reasons.append("⚠️ Вовлечение фуркации корней (бифуркационный дефект II-III класса): сложный пародонтологический прогноз.")
    if endo_perio_combined:
        score -= 15
        reasons.append("⚠️ Сочетанное эндо-пародонтальное поражение.")

    score = max(0, min(100, score))

    if score >= 75:
        verdict = "СПАСАТЬ (БЛАГОПРИЯТНЫЙ ПРОГНОЗ)"
        color = "🟢"
        pt_exp = "«Зуб имеет достаточный запас прочности, здоровые стенки выше десны и плотную костную поддержку. Качественное перелечивание каналов и покрытие коронкой позволят зубу служить долгие годы»."
    elif score >= 50:
        verdict = "СОМНИТЕЛЬНЫЙ ПРОГНОЗ (ТРЕБУЕТСЯ ПОДГОТОВКА)"
        color = "🟡"
        pt_exp = "«Зуб можно попытаться сохранить, но ситуация на грани: мало здоровых тканей над десной. Потребуется удлинение коронки зуба десневой пластикой и укрепление перед установкой коронки. Без гарантий при перегрузке»."
    else:
        verdict = "НЕБЛАГОПРИЯТНЫЙ ПРОГНОЗ (РЕКОМЕНДОВАНО УДАЛЕНИЕ)"
        color = "🔴"
        pt_exp = "«Собственных тканей зуба осталось критически мало, костная опора разрушена. Вкладывать деньги в сложное лечение экономически и биологически нецелесообразно: зуб быстро сломается. Разумнее инвестировать в надежный имплантат»."

    return ToothPrognosisScore(score, verdict, color, reasons, pt_exp)


# ==============================================================================
# 7. AAE ENDODONTIC CASE DIFFICULTY CALCULATOR
# ==============================================================================

@dataclass
class DifficultyResult:
    tier: str  # 'LOW', 'MODERATE', 'HIGH'
    title: str
    badge_emoji: str
    risk_summary: str
    clinical_nuances: List[str]
    equipment_mandatory: List[str]
    referral_recommendation: str
    shareable_card_text: str


class AAEDifficultyCalculator:
    """Evaluates case parameters and generates a clinical risk report."""

    STEP_1_ANATOMY = {
        "title": "📍 ШАГ 1/3: Анатомия каналов и верхушки",
        "question": "Оцените рентгенологическую анатомию каналов по прицельному снимку / КЛКТ:",
        "options": [
            ("A", "Прямой канал (< 10°), просвет виден четко, апекс закрыт", 1),
            ("B", "Умеренный изгиб (10°-30°), частичная кальцификация устьев", 2),
            ("C", "Экстрим: изгиб > 30°, S-образный изгиб, C-shape, облитерация или несформированный апекс", 3)
        ]
    }

    STEP_2_ACCESS = {
        "title": "🚪 ШАГ 2/3: Условия доступа и изоляции",
        "question": "Оцените открывание рта, наклон зуба и условия наложения раббердама:",
        "options": [
            ("A", "Открывание рта > 40 мм, наклон зуба < 10°, изоляция без сложностей", 1),
            ("B", "Открывание рта 25-35 мм, наклон 15°-25°, легкий рвотный рефлекс, поддесневой дефект", 2),
            ("C", "Открывание рта < 25 мм (тризм), наклон зуба > 30°, глубокий субгингивальный дефект", 3)
        ]
    }

    STEP_3_HISTORY = {
        "title": "🧪 ШАГ 3/3: Предшествующее лечение и ятрогении",
        "question": "Что происходило с этим зубом до сегодняшнего дня?",
        "options": [
            ("A", "Первичное эндо: интактные каналы (пульпит / периодонтит)", 1),
            ("B", "Повторное эндо: гуттаперча с простым силером (AH Plus), без ступенек", 2),
            ("C", "Осложнения: отломок инструмента, ступенька, резорцин-формалин, перфорация, цемент", 3)
        ]
    }

    @classmethod
    def evaluate_case(cls, scores: Tuple[int, int, int], tooth_num: str = "Зуб") -> DifficultyResult:
        s1, s2, s3 = scores

        if 3 in (s1, s2, s3):
            tier = "HIGH"
            title = "🔴 ВЫСОКАЯ СЛОЖНОСТЬ (AAE CLASS 3 - RED ZONE)"
            badge_emoji = "🚨"
            risk_summary = (
                "Экстремальный клинический риск. Вероятность ятрогенных осложнений "
                "(отлом NiTi, перфорация корня, выведение ирриганта, апикальная ступенька) "
                "без использования операционного микроскопа превышает 65%."
            )
            nuances = [
                "Высокая циклическая и торсионная усталость NiTi инструментов в зоне изгиба/препятствия.",
                "Риск потери рабочей длины и апикальной блокировки дентинными опилками.",
                "Необходимость селективной ультразвуковой дезинтеграции под визуальным контролем х16-х24."
            ]
            equipment = [
                "Операционный стоматологический микроскоп (х16-х24)",
                "Ультразвуковые эндо-насадки (Start-X / ProUltra / E32)",
                "Ручные скауты K-File #06, #08, #10 (углеродистая сталь)",
                "Биокерамический силер / биодентин для ликвидации перфораций"
            ]
            recommendation = (
                "🎯 <b>РЕКОМЕНДАЦИЯ КОНСИЛИУМА:</b>\n"
                "Если у вас нет операционного микроскопа и опыта сложного перелечивания — "
                "<b>направьте кейс эндодонтисту с оптикой</b>. "
                "Если беретесь сами — оформите расширенное информированное согласие с предупреждением "
                "о возможном отломе инструмента и необходимости апикальной хирургии."
            )

        elif (s1 == 2 and s2 == 2) or (s1 == 2 and s3 == 2) or (s2 == 2 and s3 == 2):
            tier = "MODERATE"
            title = "🟡 УМЕРЕННАЯ СЛОЖНОСТЬ (AAE CLASS 2 - CAUTION)"
            badge_emoji = "⚠️"
            risk_summary = (
                "Случай требует повышенного внимания и строгого соблюдения протокола. "
                "Риск создания ступеньки при агрессивной машинной обработке или перегрева периодонта."
            )
            nuances = [
                "Обязательно формирование гладкого коврового пути (Glide Path) ручными K-file #10 перед машинными файлами.",
                "Контроль торка и реверс-момента на эндомоторе.",
                "Обильная ирригация с подогревом гипохлорита натрия до 50°C для растворения органики в лакунах."
            ]
            equipment = [
                "Бинокулярные лупы с увеличением от х3.5 и подсветкой",
                "Эндомотор с точным контролем торка и автореверсом",
                "Гибкие мартенситные NiTi-файлы с термообработкой (CM-wire / Gold / Blue)",
                "Апекслокатор с непрерывным контролем глубины"
            ]
            recommendation = (
                "🎯 <b>РЕКОМЕНДАЦИЯ КОНСИЛИУМА:</b>\n"
                "Кейс подходит для уверенного терапевта-стоматолога. "
                "Заложите на лечение не менее 90 минут. Работайте строго под коффердамом без спешки."
            )

        else:
            tier = "LOW"
            title = "🟢 СТАНДАРТНАЯ СЛОЖНОСТЬ (AAE CLASS 1 - CLEAR ROAD)"
            badge_emoji = "✅"
            risk_summary = (
                "Благоприятный клинический прогноз. Анатомия предсказуема, доступ свободный, "
                "препятствий в каналах нет."
            )
            nuances = [
                "Стандартная механическая обработка конусностью 04/06 до физиологического апекса.",
                "Ультразвуковая активация ирригантов (NaOCl 3% + 17% EDTA).",
                "Обтурация методом одиночного конуса с биокерамическим силером или вертикальная конденсация."
            ]
            equipment = [
                "Стандартный эндомотор и апекслокатор",
                "Ротационные / реципрокные NiTi файлы",
                "Система коффердам (платок heavy, кламп W2/W3/W8A)",
                "Биокерамический или эпоксидный силер"
            ]
            recommendation = (
                "🎯 <b>РЕКОМЕНДАЦИЯ КОНСИЛИУМА:</b>\n"
                "Браться смело в условиях обычного терапевтического приёма. "
                "Стандартное время: 45–60 минут."
            )

        card_lines = [
            f"{badge_emoji} <b>КЛИНИЧЕСКИЙ РАСЧЕТ СЛОЖНОСТИ ЭНДО (AAE)</b>",
            f"📍 <b>Объект:</b> {tooth_num}",
            f"🏆 <b>Статус:</b> {title}\n",
            f"📊 <b>Оценка риска:</b>\n{risk_summary}\n",
            "🔍 <b>Критические нюансы:</b>"
        ]
        for n in nuances:
            card_lines.append(f"• {n}")

        card_lines.append("\n🛠 <b>Обязательное оснащение:</b>")
        for eq in equipment:
            card_lines.append(f"• {eq}")

        card_lines.append(f"\n{recommendation}")

        card_text = "\n".join(card_lines)

        return DifficultyResult(
            tier=tier,
            title=title,
            badge_emoji=badge_emoji,
            risk_summary=risk_summary,
            clinical_nuances=nuances,
            equipment_mandatory=equipment,
            referral_recommendation=recommendation,
            shareable_card_text=card_text
        )


# ==============================================================================
# 8. TELETHON ИНЛАЙН-ВИДЖЕТЫ И РАЗМЕТКИ
# ==============================================================================

def build_phonetics_menu_markup():
    """Инлайн-кнопки подменю фонетических проб и ВНОЛ у кресла."""
    return [
        [
            Button.inline("📏 Замер VDR/VDO (снаружи)", data="phonetics:vdr"),
            Button.inline("👄 Звуки «Ф»/«В» (Клейн)", data="phonetics:fv"),
        ],
        [
            Button.inline("⚡ Звук «С» (стук зубов)", data="phonetics:s"),
            Button.inline("👅 Шепелявость при ПСП", data="phonetics:lisping"),
        ],
        [
            Button.inline("📐 Линия Паунда", data="phonetics:pound"),
            Button.inline("👀 Звук «И» (экспозиция)", data="phonetics:i"),
        ],
        [
            Button.inline("⬅️ В Chairside меню", data="chairside:hub"),
            Button.inline("🏠 Главное меню", data="nav:main")
        ]
    ]


def build_chairside_hub_markup():
    """Главное меню клинических инструментов Chairside."""
    return [
        [
            Button.inline("🦷 Зубная формула FDI 11–48", data="fdi:menu"),
            Button.inline("⚙️ Файлы и торк эндомотора", data="files:menu")
        ],
        [
            Button.inline("💎 Фиксация (E.max / ZrO2)", data="cement:menu"),
            Button.inline("📐 Препарирование (Chamfer/BOPT)", data="prep:menu")
        ],
        [
            Button.inline("🔍 Контроль после фиксации", data="post_cement:menu"),
            Button.inline("🔩 Торки имплантатов", data="torque_imp:menu")
        ],
        [
            Button.inline("⚠️ Трансфер не садится (SOS)", data="imp_trouble:menu"),
            Button.inline("✂️ Снятие коронки (без удара)", data="crown_rem:menu")
        ],
        [
            Button.inline("⚡ Не берет анестезия (SOS)", data="anes_sos:menu"),
            Button.inline("💔 Сломался инструмент", data="sos:file_matrix")
        ],
        [
            Button.inline("🚨 Экстренная реанимация (SOS)", data="sos:resuscitation_menu"),
            Button.inline("💊 Фармакотерапия в 1 тап", data="pharma:menu")
        ],
        [
            Button.inline("🧪 Дезинфекция каналов (NaOCl)", data="chairside:irrigation"),
            Button.inline("🗣 Фонетические пробы (ВНОЛ)", data="chairside:phonetics")
        ],
        [
            Button.inline("🛠 Починка композита", data="chairside:composite_repair"),
            Button.inline("🛡 Спасать или удалять? (Феррул)", data="preserve:ferrule")
        ],
        [
            Button.inline("📊 Калькулятор сложности AAE", data="aae:start"),
            Button.inline("⬅️ В главное меню", data="nav:main")
        ]
    ]


def build_cementation_menu_markup():
    """Инлайн-кнопки выбора протокола фиксации реставраций."""
    return [
        [
            Button.inline("💎 E.max (дисиликат лития)", data="cement:emax"),
            Button.inline("🧱 Диоксид циркония (ZrO2)", data="cement:zirconia")
        ],
        [
            Button.inline("🏺 Полевошпатный винир", data="cement:feldspathic"),
            Button.inline("🧩 Вкладки / Onlay / Оверлей", data="cement:composite_inlay")
        ],
        [
            Button.inline("⚙️ Металлокерамика / КХС", data="cement:metal_ceramic"),
            Button.inline("⬅️ В Chairside меню", data="chairside:hub")
        ]
    ]


def build_prep_menu_markup():
    """Инлайн-кнопки протоколов препарирования (Chamfer vs Vertiprep)."""
    return [
        [
            Button.inline("📐 Chamfer (закругленный уступ)", data="prep:chamfer"),
            Button.inline("📏 Vertiprep (B.O.P.T. без уступа)", data="prep:vertiprep")
        ],
        [
            Button.inline("⚖️ Сравнение: Chamfer vs Vertiprep", data="prep:comparison"),
            Button.inline("🛡 Оценка феррула", data="preserve:tooth:46")
        ],
        [
            Button.inline("⬅️ В Chairside меню", data="chairside:hub"),
            Button.inline("🏠 Главное меню", data="nav:main")
        ]
    ]


def build_implant_torque_menu_markup():
    """Инлайн-кнопки выбора протокола торка имплантатов и абатментов."""
    return [
        [
            Button.inline("📊 Клинические стандарты торка", data="torque_imp:general"),
            Button.inline("🔗 Мультиюниты (All-on-4/6)", data="torque_imp:multiunit")
        ],
        [
            Button.inline("🇨🇭 Straumann (35 Н·см)", data="torque_imp:straumann"),
            Button.inline("🇧🇷 Neodent GM (MUA 32 / Ti-Base 20 Н·см)", data="torque_imp:neodent")
        ],
        [
            Button.inline("🇰🇷 Osstem TSIII (30 Н·см)", data="torque_imp:osstem"),
            Button.inline("🇰🇷 Dentium (30 Н·см)", data="torque_imp:dentium")
        ],
        [
            Button.inline("🇸🇪 Nobel Biocare (35 Н·см)", data="torque_imp:nobel"),
            Button.inline("🇸🇪 Astra Tech EV (25 Н·см)", data="torque_imp:astra")
        ],
        [
            Button.inline("⬅️ В Chairside меню", data="chairside:hub"),
            Button.inline("🏠 Главное меню", data="nav:main")
        ]
    ]


def build_post_cement_menu_markup():
    """Инлайн-кнопки протоколов оценки коронки после фиксации."""
    return [
        [
            Button.inline("🔍 Излишки цемента (периимплантит)", data="post_cement:excess"),
            Button.inline("📏 Краевой зазор (<50-80 мкм)", data="post_cement:margin")
        ],
        [
            Button.inline("⚖️ Окклюзия (фольга 8 мкм)", data="post_cement:occlusion"),
            Button.inline("📋 Полный протокол сдачи", data="post_cement:all")
        ],
        [
            Button.inline("⬅️ В Chairside меню", data="chairside:hub"),
            Button.inline("🏠 Главное меню", data="nav:main")
        ]
    ]


def build_implant_trouble_menu_markup():
    """Инлайн-кнопки SOS-траблшутинга имплантатов."""
    return [
        [
            Button.inline("⚠️ Трансфер не садится (щель)", data="imp_trouble:transfer_not_seating"),
            Button.inline("🦴 Bone Profiler (козырек)", data="imp_trouble:bone_interference")
        ],
        [
            Button.inline("🌱 Защемление десны", data="imp_trouble:soft_tissue_impingement"),
            Button.inline("🔩 Слизан шлиц винта (SOS)", data="imp_trouble:stripped_hex_screw")
        ],
        [
            Button.inline("⬅️ В Chairside меню", data="chairside:hub"),
            Button.inline("🏠 Главное меню", data="nav:main")
        ]
    ]


def build_crown_removal_menu_markup():
    """Инлайн-кнопки протокола атравматичного снятия коронок."""
    return [
        [
            Button.inline("✂️ Атравматичный распил (без молотка)", data="crown_rem:sectioning_standard"),
            Button.inline("💎 Распил циркония (Z-бор)", data="crown_rem:zirconia_cutting")
        ],
        [
            Button.inline("🔩 Снятие коронки на имплантате", data="crown_rem:implant_crown_removal"),
            Button.inline("⬅️ В Chairside меню", data="chairside:hub")
        ],
        [
            Button.inline("🏠 Главное меню", data="nav:main")
        ]
    ]


def build_fdi_quadrant_selector_markup():
    """Строит компактный выбор квадранта зубной формулы."""
    return [
        [
            Button.inline("1️⃣ Верхний Правый (18–11)", data="fdi:quad:1"),
            Button.inline("2️⃣ Верхний Левый (21–28)", data="fdi:quad:2")
        ],
        [
            Button.inline("4️⃣ Нижний Правый (48–41)", data="fdi:quad:4"),
            Button.inline("3️⃣ Нижний Левый (31–38)", data="fdi:quad:3")
        ],
        [
            Button.inline("⚡ Топ-моляры: 16 | 26 | 36 | 46", data="fdi:top_molars"),
        ],
        [
            Button.inline("⬅️ В Chairside меню", data="chairside:hub"),
            Button.inline("🏠 Главное меню", data="nav:main")
        ]
    ]


def build_fdi_quadrant_teeth_markup(quad: int):
    """Строит кнопки выбора зубов конкретного квадранта (8 зубов)."""
    buttons = []
    if quad == 1:
        row1 = [Button.inline(f"🦷 {t}", data=f"fdi:tooth:{t}") for t in (18, 17, 16, 15)]
        row2 = [Button.inline(f"🦷 {t}", data=f"fdi:tooth:{t}") for t in (14, 13, 12, 11)]
        buttons.extend([row1, row2])
    elif quad == 2:
        row1 = [Button.inline(f"🦷 {t}", data=f"fdi:tooth:{t}") for t in (21, 22, 23, 24)]
        row2 = [Button.inline(f"🦷 {t}", data=f"fdi:tooth:{t}") for t in (25, 26, 27, 28)]
        buttons.extend([row1, row2])
    elif quad == 3:
        row1 = [Button.inline(f"🦷 {t}", data=f"fdi:tooth:{t}") for t in (31, 32, 33, 34)]
        row2 = [Button.inline(f"🦷 {t}", data=f"fdi:tooth:{t}") for t in (35, 36, 37, 38)]
        buttons.extend([row1, row2])
    elif quad == 4:
        row1 = [Button.inline(f"🦷 {t}", data=f"fdi:tooth:{t}") for t in (48, 47, 46, 45)]
        row2 = [Button.inline(f"🦷 {t}", data=f"fdi:tooth:{t}") for t in (44, 43, 42, 41)]
        buttons.extend([row1, row2])
    else:
        row1 = [Button.inline(f"🦷 {t}", data=f"fdi:tooth:{t}") for t in (18, 17, 16, 15)]
        row2 = [Button.inline(f"🦷 {t}", data=f"fdi:tooth:{t}") for t in (14, 13, 12, 11)]
        buttons.extend([row1, row2])

    buttons.append([
        Button.inline("⬅️ К квадрантам", data="fdi:menu"),
        Button.inline("🏠 Chairside Hub", data="chairside:hub")
    ])
    return buttons


def build_fdi_tooth_actions_markup(tooth_fdi: int):
    """Кнопки быстрых действий под выбранным зубом."""
    quad = tooth_fdi // 10 if 1 <= (tooth_fdi // 10) <= 4 else 1
    return [
        [
            Button.inline("⚡ Файлы и торк", data="files:menu"),
            Button.inline("🚨 Не берет анестезия!", data="anes_sos:buffering")
        ],
        [
            Button.inline("💔 Сломался файл", data="sos:file_matrix"),
            Button.inline("⚖️ Спасать или удалять?", data=f"preserve:tooth:{tooth_fdi}")
        ],
        [
            Button.inline("📊 Сложность AAE", data=f"aae:start:{tooth_fdi}"),
            Button.inline(f"⬅️ Квадрант {quad}", data=f"fdi:quad:{quad}")
        ]
    ]


def build_files_catalog_markup():
    """Строит сетку выбора самых популярных систем файлов в СНГ."""
    return [
        [
            Button.inline("🟡 ProTaper Ultimate", data="file_sys:protaper_ultimate"),
            Button.inline("🔴 WaveOne Gold", data="file_sys:waveone_gold")
        ],
        [
            Button.inline("🔵 VDW Rotate", data="file_sys:vdw_rotate"),
            Button.inline("🔷 Reciproc Blue", data="file_sys:reciproc_blue")
        ],
        [
            Button.inline("🇨🇳 SOCO SC / SC Pro", data="file_sys:soco_sc_pro"),
            Button.inline("🇨🇳 Rogin Super", data="file_sys:rogin_super")
        ],
        [
            Button.inline("🇨🇳 Denco Super Files", data="file_sys:denco_super"),
            Button.inline("🇺🇸 EdgeTaper Platinum", data="file_sys:edgetaper_platinum")
        ],
        [
            Button.inline("🇨🇭 FKG XP-endo Shaper", data="file_sys:xp_endo_shaper"),
            Button.inline("📷 Фото пачки (Vision)", data="files:photo_prompt")
        ],
        [
            Button.inline("⬅️ В Chairside меню", data="chairside:hub"),
            Button.inline("🏠 Главное меню", data="nav:main")
        ]
    ]


def build_preservation_calc_markup(state: Dict[str, Any]):
    """Интерактивные кнопки-переключатели параметров жизнеспособности зуба."""
    ferrule = state.get("ferrule", 2.0)
    fracture = state.get("fracture", False)
    bone = state.get("bone", 80)
    perio = state.get("perio", False)

    f_0 = "🔘 <0.5 мм" if ferrule < 0.8 else "⚪️ <0.5 мм"
    f_1 = "🔘 1.0–1.5 мм" if 0.8 <= ferrule < 1.8 else "⚪️ 1.0–1.5 мм"
    f_2 = "🔘 >2.0 мм" if ferrule >= 1.8 else "⚪️ >2.0 мм"

    frac_no = "🔘 Нет трещины" if not fracture else "⚪️ Нет трещины"
    frac_yes = "🔴 ТРЕЩИНА/РАСКОЛ!" if fracture else "⚪️ Есть подозрение на трещину"

    bone_80 = "🔘 Кость >50%" if bone >= 60 else "⚪️ Кость >50%"
    bone_40 = "🔘 Кость 30-50%" if 30 <= bone < 60 else "⚪️ Кость 30-50%"
    bone_20 = "🔘 Кость <30%" if bone < 30 else "⚪️ Кость <30%"

    perio_no = "🔘 Эндо-перио: Нет" if not perio else "⚪️ Нет"
    perio_yes = "🟠 Эндо-перио: ДА" if perio else "⚪️ Есть очаг"

    def make_cb(f_val, fr_val, b_val, p_val):
        fr_int = 1 if fr_val else 0
        p_int = 1 if p_val else 0
        return f"pres_st:{f_val}:{fr_int}:{b_val}:{p_int}"

    return [
        [
            Button.inline("📏 Феррул:", data="noop"),
            Button.inline(f_0, data=make_cb(0.4, fracture, bone, perio)),
            Button.inline(f_1, data=make_cb(1.2, fracture, bone, perio)),
            Button.inline(f_2, data=make_cb(2.0, fracture, bone, perio)),
        ],
        [
            Button.inline("⚡️ Корень:", data="noop"),
            Button.inline(frac_no, data=make_cb(ferrule, False, bone, perio)),
            Button.inline(frac_yes, data=make_cb(ferrule, True, bone, perio)),
        ],
        [
            Button.inline("🦴 Кость:", data="noop"),
            Button.inline(bone_80, data=make_cb(ferrule, fracture, 80, perio)),
            Button.inline(bone_40, data=make_cb(ferrule, fracture, 40, perio)),
            Button.inline(bone_20, data=make_cb(ferrule, fracture, 20, perio)),
        ],
        [
            Button.inline("🩺 Пародонт:", data="noop"),
            Button.inline(perio_no, data=make_cb(ferrule, fracture, bone, False)),
            Button.inline(perio_yes, data=make_cb(ferrule, fracture, bone, True)),
        ],
        [
            Button.inline("🎯 РАССЧИТАТЬ ПРОГНОЗ", data=f"pres_eval:{ferrule}:{1 if fracture else 0}:{bone}:{1 if perio else 0}"),
            Button.inline("⬅️ В Chairside меню", data="chairside:hub")
        ]
    ]


def build_resuscitation_sos_markup():
    """Инлайн-кнопки экстренной реанимации и неотложной помощи у кресла."""
    return [
        [
            Button.inline("🚨 Анафилактический шок", data="sos:anaphylaxis"),
            Button.inline("🧪 LAST (Интралипид 20%)", data="sos:last"),
        ],
        [
            Button.inline("🫀 Обморок / коллапс", data="sos:collapse"),
            Button.inline("🍬 Гипогликемический криз", data="sos:hypoglycemia"),
        ],
        [
            Button.inline("📈 Гипертонический криз", data="sos:hypertension"),
            Button.inline("🚨 Гипохлоритовая авария", data="sos:naocl"),
        ],
        [
            Button.inline("💨 Подкожная эмфизема", data="sos:subcutaneous_emphysema"),
            Button.inline("🕳 Перфорация пазухи (ОАС)", data="sos:sinus"),
        ],
        [
            Button.inline("🪡 Перелом иглы", data="sos:needle"),
            Button.inline("⚖️ Адреналин vs Аллергия", data="sos:adrenaline"),
        ],
        [
            Button.inline("🤰 Беременность и анестезия", data="sos:pregnancy"),
        ],
        [
            Button.inline("⬅️ В Chairside меню", data="chairside:hub"),
            Button.inline("🏠 Главное меню", data="nav:main")
        ]
    ]


def build_anesthesia_sos_markup():
    """Кнопки экстренного выбора протокола анестезии у кресла."""
    return [
        [
            Button.inline("🧪 Буферизация 8.4% содой (NaHCO3)", data="anes_sos:buffering"),
        ],
        [
            Button.inline("🎯 Блокада Гоу-Гейтса (Gow-Gates)", data="anes_sos:gow_gates"),
            Button.inline("🔒 Вазирани-Акинози (тризм)", data="anes_sos:vazirani_akinosi"),
        ],
        [
            Button.inline("🦴 Внутрикостная (Quicksleeper)", data="anes_sos:intraosseous"),
            Button.inline("💉 Интралигаментарная (PDL)", data="anes_sos:pdl"),
        ],
        [
            Button.inline("⬅️ В Chairside меню", data="chairside:hub"),
            Button.inline("🏠 Главное меню", data="nav:main")
        ]
    ]


def build_broken_file_matrix_markup():
    """Выбор уровня и анатомии поломки инструмента."""
    return [
        [
            Button.inline("1️⃣ Устье / верхняя треть", data="file_frag:coronal_orifice"),
        ],
        [
            Button.inline("2️⃣ Средняя треть ДО изгиба", data="file_frag:middle_straight"),
        ],
        [
            Button.inline("3️⃣ ЗА ИЗГИБОМ (Bypass!)", data="file_frag:middle_curved"),
        ],
        [
            Button.inline("4️⃣ Выход за апекс в кость", data="file_frag:apical_beyond"),
        ],
        [
            Button.inline("⬅️ В Chairside меню", data="chairside:hub"),
            Button.inline("🏠 Главное меню", data="nav:main")
        ]
    ]


def build_pharma_quick_markup():
    """Сетка мгновенного назначения препаратов."""
    return [
        [
            Button.inline("🛡 Профилактика эндокардита (AHA)", data="pharma:prophylaxis:70"),
            Button.inline("⚠️ Профилактика при аллергии", data="pharma:prophylaxis_all:70"),
        ],
        [
            Button.inline("👶 Ребенок 15–25 кг (Суспензия)", data="pharma:kid:20"),
            Button.inline("🧑 Ребенок 30–45 кг", data="pharma:teen:35"),
        ],
        [
            Button.inline("👨 Взрослый 50–80 кг (Амоксиклав)", data="pharma:adult:70"),
            Button.inline("⚠️ Аллергия на пенициллин", data="pharma:allergy:70"),
        ],
        [
            Button.inline("🔥 Острый периостит / Флегмона", data="pharma:severe:75"),
            Button.inline("⚡️ Золотой стандарт анальгезии", data="pharma:analgesia"),
        ],
        [
            Button.inline("💉 Дексаметазон (flare-up)", data="pharma:dexa"),
            Button.inline("🧪 Дезинфекция каналов (PCA)", data="chairside:irrigation"),
        ],
        [
            Button.inline("⬅️ В Chairside меню", data="chairside:hub"),
            Button.inline("🏠 Главное меню", data="nav:main")
        ]
    ]


def _sanitize_aae_tooth_str(raw: str, max_bytes: int = 24) -> str:
    """Нормализует tooth_str для AAE callback_data, гарантируя <= 64 байт UTF-8."""
    cleaned = " ".join(str(raw or "").replace(":", " ").split())
    if not cleaned:
        return "Кейс"
    if len(cleaned.encode("utf-8")) <= max_bytes:
        return cleaned
    fdi_match = re.search(r"(?<!\d)([1-4][1-8])(?!\d)", cleaned)
    if fdi_match:
        return f"Зуб {fdi_match.group(1)}"
    encoded = cleaned.encode("utf-8")[:max_bytes]
    while encoded:
        try:
            short = encoded.decode("utf-8").strip()
            return short or "Кейс"
        except UnicodeDecodeError:
            encoded = encoded[:-1]
    return "Кейс"


def build_aae_step_markup(step: int, prev_scores: tuple = (), tooth_num: str = "Зуб"):
    """Кнопки интерактивного мастера AAE (паритет с EndoChat)."""
    s1 = prev_scores[0] if len(prev_scores) > 0 else 0
    s2 = prev_scores[1] if len(prev_scores) > 1 else 0
    return build_aae_markup(step=step, s1=s1, s2=s2, tooth_str=tooth_num)


def build_aae_markup(step: int, s1: int = 0, s2: int = 0, tooth_str: str = "Зуб"):
    """Строит инлайн-кнопки для 3-шагового калькулятора сложности AAE."""
    safe_tooth = _sanitize_aae_tooth_str(tooth_str, max_bytes=36)
    if step == 1:
        return [
            [Button.inline("🟢 A. Прямой канал (<10°), закрытый апекс", data=f"aae:s1:1:{safe_tooth}")],
            [Button.inline("🟡 B. Умеренный изгиб (10°-30°)", data=f"aae:s1:2:{safe_tooth}")],
            [Button.inline("🔴 C. Изгиб >30°, S-изгиб, C-shape, несформирован", data=f"aae:s1:3:{safe_tooth}")],
            [
                Button.inline("⬅️ В Chairside меню", data="chairside:hub"),
                Button.inline("🏠 Главное меню", data="nav:main")
            ]
        ]
    elif step == 2:
        return [
            [Button.inline("🟢 A. Открывание >40 мм, наклон <10°", data=f"aae:s2:{s1}:1:{safe_tooth}")],
            [Button.inline("🟡 B. Открывание 25-35 мм, наклон 15°-25°", data=f"aae:s2:{s1}:2:{safe_tooth}")],
            [Button.inline("🔴 C. Тризм (<25 мм), наклон >30°, глубокий поддесневой дефект", data=f"aae:s2:{s1}:3:{safe_tooth}")],
            [
                Button.inline("⬅️ Назад (Шаг 1)", data=f"aae:start:{safe_tooth}"),
                Button.inline("🏠 Chairside Hub", data="chairside:hub")
            ]
        ]
    elif step == 3:
        return [
            [Button.inline("🟢 A. Первичное эндо (интактные каналы)", data=f"aae:s3:{s1}:{s2}:1:{safe_tooth}")],
            [Button.inline("🟡 B. Повторное эндо: гуттаперча/AH Plus без ступенек", data=f"aae:s3:{s1}:{s2}:2:{safe_tooth}")],
            [Button.inline("🔴 C. Осложнения: отломок, ступенька, резорцин, перфорация", data=f"aae:s3:{s1}:{s2}:3:{safe_tooth}")],
            [
                Button.inline("⬅️ Назад (Шаг 2)", data=f"aae:s1:{s1}:{safe_tooth}"),
                Button.inline("🏠 Chairside Hub", data="chairside:hub")
            ]
        ]
    return []


# ==============================================================================
# 9. ЦЕНТРАЛЬНЫЙ ДИСПЕТЧЕР КОЛБЭКОВ И ВАЛИДАТОР ПРЕФИКСОВ
# ==============================================================================

def is_chairside_callback(data_str: str) -> bool:
    """
    Определяет, относится ли callback_data к Chairside инструментам прямого действия.
    Предотвращает перехват чужих колбэков и исключает ложные срабатывания.
    """
    if not data_str:
        return False
    if data_str in ("noop", "ping:opt_out", "ping:disable"):
        return True
    if data_str.startswith((
        "chairside:", "fdi:", "files:", "file_sys:", "pres_st:",
        "pres_eval:", "preserve:", "anes_sos:", "file_frag:", "pharma:", "aae:", "phonetics:",
        "cement:", "prep:", "torque_imp:",
        "post_cement:", "imp_trouble:", "crown_rem:"
    )):
        return True
    if data_str.startswith("sos:"):
        parts = data_str.split(":")
        sos_k = parts[1] if len(parts) > 1 else ""
        chairside_sos_keys = {
            "resuscitation_menu", "resuscitation", "menu", "file_matrix",
            "naocl", "irrigation", "anesthesia_buffering", "buffering",
            "gow_gates", "vazirani_akinosi", "intraosseous", "pdl",
            # Протоколы экстренной помощи
            "anaphylaxis", "last", "collapse", "syncope", "hypoglycemia",
            "hypertension", "crisis", "hypertensive", "needle", "needle_break",
            "needle_breakage", "adrenaline", "adrenaline_vs_allergy",
            "adrenaline_reaction", "pregnancy", "pregnancy_protocol",
            "subcutaneous_emphysema", "emphysema_chairside", "sinus", "oac", "perforation_sinus"
        }
        return sos_k in chairside_sos_keys
    return False


def _chairside_community_title() -> str:
    try:
        import assistant as _a
        fn = getattr(_a, "_get_community_title", None)
        if callable(fn):
            return fn()
    except Exception:
        pass
    import os
    return "EndoChat" if "endo" in os.getcwd().lower() else "StomChat"


async def _is_pm_consultation_message(event) -> bool:
    """True, если кнопка нажата под ответом консультации (чтобы не затирать клинический разбор)."""
    try:
        if not hasattr(event, "get_message") or not callable(event.get_message):
            return False
        msg = await event.get_message()
        markup = getattr(msg, "reply_markup", None) if msg else None
        rows = getattr(markup, "rows", None) or []
        has_pm_nba = False
        has_chairside = False
        for row in rows:
            for btn in getattr(row, "buttons", None) or []:
                raw = getattr(btn, "data", b"")
                d = raw.decode("utf-8", errors="ignore") if isinstance(raw, bytes) else str(raw or "")
                if d.startswith(("nba:", "xray_filt:")):
                    has_pm_nba = True
                elif d.startswith(("chairside:", "fdi:menu", "fdi:quad:", "aae:s1:", "aae:s2:", "aae:s3:")):
                    has_chairside = True
        return has_pm_nba and not has_chairside
    except Exception:
        return False


async def _safe_edit_chairside(event, text: str, buttons=None, parse_mode="html") -> bool:
    """Безопасное редактирование сообщения у кресла с защитой от MessageNotModifiedError и MessageTooLongError."""
    import html_safe
    import inspect

    raw_text = text or ""

    def _split_for_tg(txt: str) -> list[str]:
        if str(parse_mode).lower() == "html" and len(txt) > 4000:
            return html_safe.split_html(txt, limit=4000) or [html_safe.clip_at_sentence_text(txt, 4000)]
        if len(txt) > 4000:
            return [txt[i:i + 4000] for i in range(0, len(txt), 4000)]
        return [txt]

    async def _send_chunks_via_respond(chunks_list):
        if not (hasattr(event, "respond") and callable(event.respond)):
            return False
        for idx, ch in enumerate(chunks_list):
            ch_btns = buttons if idx == len(chunks_list) - 1 else None
            res = event.respond(ch, buttons=ch_btns, parse_mode=parse_mode)
            if inspect.isawaitable(res):
                await res
        return True

    try:
        if await _is_pm_consultation_message(event) and hasattr(event, "respond") and callable(event.respond):
            return await _send_chunks_via_respond(_split_for_tg(raw_text))

        await event.edit(raw_text, buttons=buttons, parse_mode=parse_mode)
        return True
    except Exception as e:
        err_str = str(e)
        if "MessageNotModifiedError" in type(e).__name__ or "Content of the message was not modified" in err_str:
            logger.debug("MessageNotModifiedError ignored in chairside callback")
            return True
        if "too long" in err_str.lower() or "messagetoolong" in type(e).__name__.lower() or "caption" in err_str.lower():
            chunks = _split_for_tg(raw_text)
            try:
                if len(chunks) > 1:
                    try:
                        await event.edit(chunks[0], buttons=None, parse_mode=parse_mode)
                        await _send_chunks_via_respond(chunks[1:])
                        return True
                    except Exception:
                        pass
                if await _send_chunks_via_respond(chunks):
                    return True
            except Exception as fb_err:
                logger.warning("Fallback respond failed after long chairside edit error: %s", fb_err)
        logger.warning(f"Error editing chairside callback message: {e}")
        return False


def _parse_preservation_callback_args(data_str: str) -> Optional[Tuple[float, bool, int, bool]]:
    """Строгий разбор pres_st:/pres_eval: без тихой подстановки клинических значений по умолчанию."""
    parts = data_str.split(":")
    if len(parts) < 5:
        logger.warning("Invalid preservation callback %r: expected >=5 fields, got %d", data_str, len(parts))
        return None
    try:
        ferrule = float(parts[1].strip().replace(",", "."))
        bone = int(parts[3].strip())
    except (ValueError, TypeError) as exc:
        logger.warning("Invalid preservation callback %r: %s", data_str, exc)
        return None
    if not math.isfinite(ferrule) or not (0.0 <= ferrule <= 10.0):
        logger.warning("Invalid preservation ferrule in callback %r: %r", data_str, parts[1])
        return None
    if parts[2].strip() not in ("0", "1") or parts[4].strip() not in ("0", "1"):
        logger.warning("Invalid preservation flags in callback %r", data_str)
        return None
    if not (0 <= bone <= 100):
        logger.warning("Invalid preservation bone support in callback %r: %r", data_str, parts[3])
        return None
    return ferrule, parts[2].strip() == "1", bone, parts[4].strip() == "1"


def _parse_pharma_weight(parts: List[str], data_str: str) -> Optional[float]:
    """Строгий разбор веса (кг) из pharma:* без тихой подстановки 20/35/70/75 кг."""
    if len(parts) < 3 or not parts[2].strip():
        logger.warning("Missing weight in pharma callback %r", data_str)
        return None
    raw = parts[2].strip()
    try:
        w = float(raw.replace(",", "."))
    except (ValueError, TypeError) as exc:
        logger.warning("Unparseable weight in pharma callback %r: %s", data_str, exc)
        return None
    if not math.isfinite(w) or not (3.0 <= w <= 300.0):
        logger.warning("Out-of-range weight in pharma callback %r: %r", data_str, raw)
        return None
    return w


_FAST_SOS_EXACT_TRIGGERS = frozenset({
    "file", "обломок", "обломок файла", "обломок инструмента",
    "сепарация", "сепарация файла", "поломка", "поломка файла", "поломка инструмента",
    "naocl", "hypo", "гипохлорит", "гипохлоритовая авария", "авария", "авария naocl",
    "anes", "анестезия", "не берет", "горячий пульпит", "пульпит", "боль",
    "anaphylaxis", "анафилаксия", "анафилактический шок", "шок",
    "last", "ласт", "интралипид", "токсичность",
    "syncope", "collapse", "коллапс", "обморок", "синкопе",
    "needle", "игла", "перелом иглы",
    "emphysema", "эмфизема", "подкожная эмфизема",
    "oac", "sinus", "пазуха", "соустье", "гайморова пазуха", "перфорация пазухи", "синус",
    "hypoglycemia", "гипогликемия", "гипогликемический криз", "сахар", "диабет",
    "hypertension", "hypertensive", "crisis", "криз", "гипертонический криз", "давление",
    "adrenaline", "адреналин", "адреналиновая реакция",
    "pregnancy", "беременность", "беременная", "лактация", "триместр", "гв",
})


async def dispatch_chairside_callback(bot_client, event, data_str: str) -> bool:
    """
    Центральный обработчик Chairside интерактивных действий.
    Возвращает True, если callback был обработан, иначе False.
    Гарантирует отсутствие зависающих спиннеров и тупиковых экранов.
    """
    if not is_chairside_callback(data_str):
        return False

    # Немедленное подтверждение получения Telegram-колбэка для мгновенного снятия спиннера
    try:
        if data_str == "noop":
            await event.answer("ℹ️ Выберите клинический параметр в строке", alert=False)
            return True
        if data_str in ("ping:opt_out", "ping:disable"):
            chat_id = getattr(event, "sender_id", None) or getattr(event, "chat_id", None)
            if chat_id:
                try:
                    import assistant
                    assistant.set_ping_opt_out(chat_id, "button_click:opt_out")
                except Exception as opt_err:
                    logger.debug("Failed to set opt out in chairside callback: %s", opt_err)
                try:
                    await event.answer("🔕 Проактивные напоминания отключены", alert=True)
                except Exception:
                    pass
                try:
                    await event.edit(
                        "🔕 <b>Проактивные сообщения и напоминания отключены.</b>\n\n"
                        "Вы всегда можете обратиться ко мне с любым клиническим вопросом — я на связи.",
                        parse_mode="html",
                        buttons=None
                    )
                except Exception:
                    pass
            return True
        await event.answer()
    except Exception as e:
        logger.debug("Failed to answer chairside callback query: %s", e)

    # 0.9 ОЦЕНКА КОРОНКИ ПОСЛЕ ФИКСАЦИИ (post_cement:*)
    if data_str.startswith("post_cement:"):
        sub = data_str.split(":", 1)[1] if ":" in data_str else "menu"
        if sub in ("menu", "main", ""):
            text = (
                "🔍 <b>Клинический контроль после фиксации коронок (QC Protocol)</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━\n"
                "Выберите этап контроля для получения пошагового алгоритма у кресла, "
                "критериев допуска и готового сниппета для амбулаторной карты:"
            )
            buttons = build_post_cement_menu_markup()
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True
        chk = get_post_cement_check(sub)
        if chk:
            card = format_post_cement_card(chk)
            buttons = [
                [
                    Button.inline("⬅️ К протоколам контроля", data="post_cement:menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_edit_chairside(event, card, buttons=buttons)
            return True
        else:
            text = "🔍 <b>Контроль коронки: Выберите этап:</b>"
            buttons = build_post_cement_menu_markup()
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True

    # 0.10 ТРАБЛШУТИНГ ИМПЛАНТАТОВ (imp_trouble:*)
    if data_str.startswith("imp_trouble:"):
        sub = data_str.split(":", 1)[1] if ":" in data_str else "menu"
        if sub in ("menu", "main", ""):
            text = (
                "⚠️ <b>Ортопедический SOS-траблшутинг имплантатов</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━\n"
                "Выберите клиническую проблему (не садится трансфер, нависает кость, "
                "защемлена десна, слизан шлиц винта):"
            )
            buttons = build_implant_trouble_menu_markup()
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True
        proto = get_implant_trouble_protocol(sub)
        if proto:
            card = format_implant_trouble_card(proto)
            buttons = [
                [
                    Button.inline("⬅️ К траблшутингу", data="imp_trouble:menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_edit_chairside(event, card, buttons=buttons)
            return True
        else:
            text = "⚠️ <b>Траблшутинг имплантатов: Выберите проблему:</b>"
            buttons = build_implant_trouble_menu_markup()
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True

    # 0.11 АТРАВМАТИЧНОЕ СНЯТИЕ КОРОНОК (crown_rem:*)
    if data_str.startswith("crown_rem:"):
        sub = data_str.split(":", 1)[1] if ":" in data_str else "menu"
        if sub in ("menu", "main", ""):
            text = (
                "✂️ <b>Атравматичное снятие коронок и мостов (БЕЗ УДАРА МОЛОТКОМ)</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━\n"
                "Выберите клиническую ситуацию (металлокерамика, монолитный цирконий, коронка на имплантате):"
            )
            buttons = build_crown_removal_menu_markup()
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True
        spec = get_crown_removal_spec(sub)
        if spec:
            card = format_crown_removal_card(spec)
            buttons = [
                [
                    Button.inline("⬅️ К методикам снятия", data="crown_rem:menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_edit_chairside(event, card, buttons=buttons)
            return True
        else:
            text = "✂️ <b>Снятие коронок: Выберите методику:</b>"
            buttons = build_crown_removal_menu_markup()
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True

    # 0.6 ПРОТОКОЛЫ ФИКСАЦИИ (cement:*)
    if data_str.startswith("cement:"):
        sub = data_str.split(":", 1)[1] if ":" in data_str else "menu"
        if sub in ("menu", "main", ""):
            text = (
                "💎 <b>Протоколы фиксации реставраций у кресла (Gold Standard)</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━\n"
                "Выберите материал реставрации для получения пошагового протокола подготовки, "
                "таймингов протравки, силанизации, выбора цемента и сниппета для МИС:"
            )
            buttons = build_cementation_menu_markup()
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True
        proto = get_cementation_protocol(sub)
        if proto:
            card = format_cementation_card(proto)
            buttons = [
                [
                    Button.inline("⬅️ К материалам фиксации", data="cement:menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_edit_chairside(event, card, buttons=buttons)
            return True
        else:
            text = "💎 <b>Протоколы фиксации: Выберите материал:</b>"
            buttons = build_cementation_menu_markup()
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True

    # 0.7 ПРЕПАРИРОВАНИЕ (prep:*)
    if data_str.startswith("prep:"):
        sub = data_str.split(":", 1)[1] if ":" in data_str else "menu"
        if sub in ("menu", "main", ""):
            text = (
                "📐 <b>Протоколы препарирования культи: Chamfer vs Vertiprep</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━\n"
                "Выберите методику для вывода геометрии, показаний, требований к феррулу "
                "и правил сохранения биологической ширины:"
            )
            buttons = build_prep_menu_markup()
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True
        proto = get_prep_protocol(sub)
        if proto:
            card = format_prep_card(proto)
            buttons = [
                [
                    Button.inline("⬅️ К выбору уступа", data="prep:menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_edit_chairside(event, card, buttons=buttons)
            return True
        else:
            text = "📐 <b>Протоколы препарирования: Выберите методику:</b>"
            buttons = build_prep_menu_markup()
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True

    # 0.8 ТОРКИ ИМПЛАНТАТОВ И АБАТМЕНТОВ (torque_imp:*)
    if data_str.startswith("torque_imp:"):
        sub = data_str.split(":", 1)[1] if ":" in data_str else "menu"
        if sub in ("menu", "main", ""):
            text = (
                "🔩 <b>Торки имплантатов, абатментов и мультиюнитов</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━\n"
                "Выберите систему или категорию для получения точных усилий затяжки (Н·см), "
                "профилей отверток и защиты от срыва резьбы микровинтов:"
            )
            buttons = build_implant_torque_menu_markup()
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True
        spec = get_implant_torque(sub)
        if spec:
            card = format_implant_torque_card(spec)
            buttons = [
                [
                    Button.inline("⬅️ Ко всем системам", data="torque_imp:menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_edit_chairside(event, card, buttons=buttons)
            return True
        else:
            text = "🔩 <b>Торки имплантатов: Выберите систему:</b>"
            buttons = build_implant_torque_menu_markup()
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True

    # 0.4 ПОДКОЖНАЯ ЭМФИЗЕМА (chairside:emphysema)
    if data_str in ("chairside:emphysema", "chairside:subcutaneous_emphysema"):
        card = format_subcutaneous_emphysema_card()
        buttons = [
            [
                Button.inline("⬅️ В меню реанимации", data="sos:resuscitation_menu"),
                Button.inline("🏠 Chairside Hub", data="chairside:hub")
            ]
        ]
        await _safe_edit_chairside(event, card, buttons=buttons)
        return True

    # 0.5 ПЕРФОРАЦИЯ ПАЗУХИ (chairside:sinus, chairside:oac)
    if data_str in ("chairside:sinus", "chairside:oac", "chairside:sinus_perforation"):
        card = format_sinus_perforation_card()
        buttons = [
            [
                Button.inline("⬅️ В меню реанимации", data="sos:resuscitation_menu"),
                Button.inline("🏠 Chairside Hub", data="chairside:hub")
            ]
        ]
        await _safe_edit_chairside(event, card, buttons=buttons)
        return True

    # 0.3 ПОЧИНКА КОМПОЗИТА (chairside:composite_repair)
    if data_str in ("chairside:composite_repair", "chairside:repair"):
        card = format_composite_repair_card()
        buttons = [
            [
                Button.inline("⬅️ В Chairside меню", data="chairside:hub"),
                Button.inline("🏠 Главное меню", data="nav:main")
            ]
        ]
        await _safe_edit_chairside(event, card, buttons=buttons)
        return True

    # 0. Меню Chairside Hub
    # 0.1 ФОНЕТИЧЕСКИЕ ПРОБЫ И ВНОЛ (chairside:phonetics, phonetics:*)
    if data_str in ("chairside:phonetics", "phonetics:menu", "phonetics:all"):
        card = get_phonetic_test_chairside_card()
        buttons = build_phonetics_menu_markup()
        await _safe_edit_chairside(event, card, buttons=buttons)
        return True

    if data_str.startswith("phonetics:"):
        sub_action = data_str.split(":", 1)[1]
        if sub_action == "vdr":
            card = format_vdr_vdo_protocol_card()
        elif sub_action == "fv":
            card = format_fv_test_card()
        elif sub_action == "s":
            card = format_s_test_card()
        elif sub_action == "lisping":
            card = format_lisping_etiology_card()
        elif sub_action == "pound":
            card = format_pound_line_card()
        elif sub_action == "i":
            card = format_i_test_card()
        else:
            card = get_phonetic_test_chairside_card()

        buttons = [
            [
                Button.inline("⬅️ Ко всем пробам", data="chairside:phonetics"),
                Button.inline("🏠 Chairside Hub", data="chairside:hub")
            ]
        ]
        await _safe_edit_chairside(event, card, buttons=buttons)
        return True

    # 0.2 ДЕЗИНФЕКЦИЯ КАНАЛОВ (chairside:irrigation)
    if data_str == "chairside:irrigation":
        card = format_irrigation_protocol_card()
        buttons = [
            [Button.inline("🚨 При аварии NaOCl", data="sos:naocl")],
            [
                Button.inline("⬅️ В Chairside меню", data="chairside:hub"),
                Button.inline("🏠 Главное меню", data="nav:main")
            ]
        ]
        await _safe_edit_chairside(event, card, buttons=buttons)
        return True

    if data_str in ("chairside:hub", "chairside:menu"):
        community_title = _chairside_community_title()
        text = (
            f"🛠 <b>Клинические Chairside-инструменты {community_title}</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "Быстрый справочник рабочих протоколов прямо у кресла:\n"
            "• Зубная формула FDI (11–48): каналы, MB2, Radix и зоны риска\n"
            "• Настройки эндомотора: торк, RPM и углы реципрока\n"
            "• Экстренная анестезия: сода 8.4%, Гоу-Гейтс, Акинози, расчёт карпул\n"
            "• Поломка файла, NaOCl-авария, анафилаксия, LAST (Интралипид)\n"
            "• Антибиотики, НПВП, дексаметазон и оценка феррула («спасать/удалять»)"
        )
        buttons = build_chairside_hub_markup()
        await _safe_edit_chairside(event, text, buttons=buttons)
        return True

    # 1. ЗУБНАЯ ФОРМУЛА FDI 11-48 (fdi:*)
    if data_str.startswith("fdi:"):
        parts = data_str.split(":")
        action = parts[1] if len(parts) > 1 else "menu"

        if action in ("menu", "main"):
            text = (
                "🦷 <b>Интерактивная зубная формула FDI (11–48)</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━\n"
                "Нажмите на нужный квадрант, чтобы выбрать зуб и получить мгновенный анатомический профиль:\n"
                "• Частота каналов и скрытых устьев (MB2, Radix, C-shape)\n"
                "• Зоны опасности перфорации (Danger Zones)\n"
                "• Средняя рабочая длина и форма окклюзионного доступа"
            )
            buttons = build_fdi_quadrant_selector_markup()
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True

        elif action == "top_molars":
            text = "⚡️ <b>Быстрый доступ: Первые постоянные моляры</b>\nВыберите зуб для chairside-разбора:"
            buttons = [
                [Button.inline("🦷 16 (Верхний правый)", data="fdi:tooth:16"),
                 Button.inline("🦷 26 (Верхний левый)", data="fdi:tooth:26")],
                [Button.inline("🦷 46 (Нижний правый)", data="fdi:tooth:46"),
                 Button.inline("🦷 36 (Нижний левый)", data="fdi:tooth:36")],
                [Button.inline("⬅️ К выбору квадрантов", data="fdi:menu"),
                 Button.inline("🏠 Chairside Hub", data="chairside:hub")]
            ]
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True

        elif action == "quad":
            try:
                quad_num = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 1
            except Exception:
                quad_num = 1
            if quad_num not in (1, 2, 3, 4):
                quad_num = 1
            quad_names = {
                1: "Верхний правый квадрант (18–11)",
                2: "Верхний левый квадрант (21–28)",
                3: "Нижний левый квадрант (31–38)",
                4: "Нижний правый квадрант (48–41)"
            }
            text = f"📍 <b>Выберите зуб: {quad_names.get(quad_num, '')}</b>\nНажмите номер зуба для мгновенного lookup:"
            buttons = build_fdi_quadrant_teeth_markup(quad_num)
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True

        elif action == "tooth":
            try:
                tooth_num = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 46
            except Exception:
                tooth_num = 46
            anat = get_tooth_anatomy(tooth_num)
            if not anat:
                try:
                    await event.answer(f"Анатомия зуба {tooth_num} не найдена в базе", alert=True)
                except Exception:
                    pass
                text = "📍 <b>Зуб не найден. Выберите квадрант:</b>"
                buttons = build_fdi_quadrant_selector_markup()
                await _safe_edit_chairside(event, text, buttons=buttons)
                return True
            card_text = format_tooth_card(anat)
            buttons = build_fdi_tooth_actions_markup(tooth_num)
            await _safe_edit_chairside(event, card_text, buttons=buttons)
            return True

        else:
            # Fallback for unknown fdi action
            text = "🦷 <b>Интерактивная зубная формула FDI (11–48)</b>\nВыберите квадрант:"
            buttons = build_fdi_quadrant_selector_markup()
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True

    # 2. КАТАЛОГ СИСТЕМ ФАЙЛОВ И ТОРКА (files:* / file_sys:*)
    if data_str.startswith("files:") or data_str.startswith("file_sys:"):
        if data_str == "files:menu":
            text = (
                "⚙️ <b>Эндо-шпаргалка по торку и оборотам (RPM / N·cm)</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━\n"
                "Выберите систему файлов:\n"
                "Мгновенные проверенные параметры эндомотора, последовательность и углы реципрока."
            )
            buttons = build_files_catalog_markup()
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True

        elif data_str.startswith("file_sys:"):
            sys_key = data_str.split(":", 1)[1] if ":" in data_str else ""
            data = ENDO_FILE_CATALOG.get(sys_key)
            if data:
                card = format_file_system_card(data)
                buttons = [
                    [
                        Button.inline("⬅️ К списку систем", data="files:menu"),
                        Button.inline("🏠 Chairside Hub", data="chairside:hub")
                    ]
                ]
                await _safe_edit_chairside(event, card, buttons=buttons)
                return True
            else:
                try:
                    await event.answer("⚠️ Система файлов не найдена, открываю каталог", alert=True)
                except Exception:
                    pass
                text = (
                    "⚙️ <b>Эндо-шпаргалка по торку и оборотам (RPM / N·cm)</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━━\n"
                    "Выберите систему файлов из доступных в базе:"
                )
                buttons = build_files_catalog_markup()
                await _safe_edit_chairside(event, text, buttons=buttons)
                return True

        elif data_str == "files:photo_prompt":
            text = (
                "📷 <b>Распознавание пачки файлов по фото</b>\n\n"
                "Сфотографируйте блистер или упаковку файлов прямо сейчас и отправьте фото в чат.\n"
                "Бот распознает бренд, линейку, размеры инструментов и выдаст точные RPM и торк для вашего эндомотора."
            )
            buttons = [
                [
                    Button.inline("⬅️ К списку систем", data="files:menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True

        else:
            # Fallback for unknown files action
            text = "⚙️ <b>Эндодонтические ротационные системы: Каталог</b>\nВыберите систему файлов:"
            buttons = build_files_catalog_markup()
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True

    # 3. ЭКСПРЕСС-КОНСИЛИУМ: «СПАСАТЬ ИЛИ УДАЛЯТЬ?» (pres_st:* / pres_eval:* / preserve:*)
    if data_str.startswith(("pres_st:", "pres_eval:", "preserve:")):
        if data_str.startswith("preserve:"):
            parts = data_str.split(":")
            t_num = parts[2] if len(parts) > 2 and parts[2] else ""
            title_suffix = f" зуба {t_num}" if t_num else ""
            text = (
                f"⚖️ <b>Экспресс-консилиум: Спасать или удалять{title_suffix}?</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━\n"
                "Нажимайте на кнопки ниже, чтобы задать клинические параметры у кресла:\n"
                "• <b>Феррул:</b> высота здорового дентина над десной\n"
                "• <b>Корень:</b> наличие подозрения на вертикальную трещину\n"
                "• <b>Кость:</b> уровень костной поддержки вокруг корня\n\n"
                "<i>Нажмите «Рассчитать прогноз» для вывода вердикта и скрипта разговора с пациентом:</i>"
            )
            state = {"ferrule": 2.0, "fracture": False, "bone": 80, "perio": False}
            buttons = build_preservation_calc_markup(state)
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True

        elif data_str.startswith("pres_st:"):
            parsed_pres = _parse_preservation_callback_args(data_str)
            if parsed_pres is None:
                err_text = (
                    "⚠️ <b>Не удалось разобрать параметры оценки зуба.</b>\n"
                    "Значения по умолчанию не подставлялись — откройте калькулятор заново и выберите феррул, трещину, кость и эндо-перио вручную."
                )
                buttons = [[
                    Button.inline("🔄 Открыть калькулятор заново", data="preserve:ferrule"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub"),
                ]]
                await _safe_edit_chairside(event, err_text, buttons=buttons)
                return True
            ferrule, fracture, bone, perio = parsed_pres
            state = {"ferrule": ferrule, "fracture": fracture, "bone": bone, "perio": perio}

            text = (
                "⚖️ <b>Параметры жизнеспособности зуба обновлены:</b>\n"
                f"• Феррул: <code>{ferrule} мм</code>\n"
                f"• Трещина корня: <code>{'ДА 🛑' if fracture else 'НЕТ ✅'}</code>\n"
                f"• Костная поддержка: <code>{bone}%</code>\n"
                f"• Эндо-перио поражение: <code>{'ДА ⚠️' if perio else 'НЕТ ✅'}</code>\n\n"
                "<i>Нажмите «🎯 РАССЧИТАТЬ ПРОГНОЗ» для итогового вердикта:</i>"
            )
            buttons = build_preservation_calc_markup(state)
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True

        elif data_str.startswith("pres_eval:"):
            parsed_eval = _parse_preservation_callback_args(data_str)
            if parsed_eval is None:
                err_text = (
                    "⚠️ <b>Не удалось разобрать параметры оценки зуба.</b>\n"
                    "Значения по умолчанию не подставлялись — откройте калькулятор заново и задайте параметры вручную."
                )
                buttons = [[
                    Button.inline("🔄 Открыть калькулятор заново", data="preserve:ferrule"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub"),
                ]]
                await _safe_edit_chairside(event, err_text, buttons=buttons)
                return True
            f_val, fr_val, b_val, p_val = parsed_eval

            res = evaluate_tooth_preservation(
                ferrule_mm=f_val,
                wall_thickness_mm=1.5,
                root_fracture_suspected=fr_val,
                bone_support_percent=b_val,
                endo_perio_combined=p_val,
                furcation_involved=False
            )
            reasons_block = "\n".join(res.reasons)
            report = (
                f"{res.color} <b>ВЕРДИКТ КОНСИЛИУМА: {res.verdict}</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━\n"
                f"📊 <b>Индекс жизнеспособности:</b> <code>{res.total_score} / 100 баллов</code>\n\n"
                f"<b>🔍 Клиническое обоснование:</b>\n{reasons_block}\n\n"
                f"🗣 <b>Готовый скрипт объяснения пациенту:</b>\n"
                f"<i>{res.patient_explanation}</i>"
            )
            buttons = [
                [
                    Button.inline("🔄 Изменить параметры", data=f"pres_st:{f_val}:{1 if fr_val else 0}:{b_val}:{1 if p_val else 0}"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_edit_chairside(event, report, buttons=buttons)
            return True

    # 4.0 ЭКСТРЕННАЯ РЕАНИМАЦИЯ И ШОК (sos:anaphylaxis, sos:last, etc.)
    if data_str.startswith("sos:"):
        parts = data_str.split(":")
        sos_key = parts[1] if len(parts) > 1 else ""

        if sos_key in ("resuscitation_menu", "resuscitation", "menu", ""):
            text = (
                "🚨 <b>Экстренная реанимация и неотложные состояния у кресла</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━\n"
                "Выберите клинический протокол неотложной помощи:"
            )
            buttons = build_resuscitation_sos_markup()
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True

        if sos_key == "naocl":
            card = format_naocl_accident_card()
            buttons = [
                [
                    Button.inline("⬅️ В меню реанимации", data="sos:resuscitation_menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_edit_chairside(event, card, buttons=buttons)
            return True

        if sos_key in ("emphysema", "subcutaneous_emphysema", "emphysema_chairside"):
            card = format_subcutaneous_emphysema_card()
            buttons = [
                [
                    Button.inline("⬅️ В меню реанимации", data="sos:resuscitation_menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_edit_chairside(event, card, buttons=buttons)
            return True

        if sos_key in ("sinus", "oac", "perforation_sinus"):
            card = format_sinus_perforation_card()
            buttons = [
                [
                    Button.inline("⬅️ В меню реанимации", data="sos:resuscitation_menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_edit_chairside(event, card, buttons=buttons)
            return True

        if sos_key in ("irrigation",):
            card = format_irrigation_protocol_card()
            buttons = [
                [Button.inline("🚨 При аварии NaOCl", data="sos:naocl")],
                [
                    Button.inline("⬅️ В Chairside меню", data="chairside:hub"),
                    Button.inline("🏠 Главное меню", data="nav:main")
                ]
            ]
            await _safe_edit_chairside(event, card, buttons=buttons)
            return True

        if sos_key != "file_matrix":
            proto = ac.get_emergency_protocol(sos_key)
            if proto:
                buttons = [
                    [
                        Button.inline("⬅️ В меню реанимации", data="sos:resuscitation_menu"),
                        Button.inline("🏠 Chairside Hub", data="chairside:hub")
                    ]
                ]
                await _safe_edit_chairside(event, proto.card_text, buttons=buttons)
                return True
            else:
                # Fallback to resuscitation menu with toast
                try:
                    await event.answer("⚠️ Протокол не найден, открываю меню реанимации", alert=True)
                except Exception:
                    pass
                text = "🚨 <b>Экстренная реанимация у кресла</b>\nВыберите протокол:"
                buttons = build_resuscitation_sos_markup()
                await _safe_edit_chairside(event, text, buttons=buttons)
                return True

    # 4. ЭКСТРЕННЫЕ ПРОТОКОЛЫ АНЕСТЕЗИИ (anes_sos:*)
    if data_str.startswith("anes_sos:") or data_str in ("sos:anesthesia_buffering", "sos:buffering", "sos:gow_gates", "sos:vazirani_akinosi", "sos:intraosseous", "sos:pdl"):
        if data_str in ("anes_sos:menu", "anes_sos:"):
            text = (
                "⚡️ <b>Скорая помощь: Не берет анестезия у кресла!</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━\n"
                "Выберите экстренный протокол преодоления резистентности:"
            )
            buttons = build_anesthesia_sos_markup()
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True

        if data_str in ("sos:anesthesia_buffering", "sos:buffering"):
            kind = "buffering"
        elif data_str.startswith("sos:"):
            kind = data_str.split(":")[1]
        else:
            kind = data_str.split(":")[1] if ":" in data_str else "buffering"

        card_info = CHAIRSIDE_ANESTHESIA_RESCUE.get(kind)
        if card_info:
            content = card_info.get("recipe") or card_info.get("protocol", "")
            title = card_info.get("title", "")
            msg = f"{title}\n━━━━━━━━━━━━━━━━━━━━━\n\n{content}"
            buttons = [
                [
                    Button.inline("⬅️ К протоколам анестезии", data="anes_sos:menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_edit_chairside(event, msg, buttons=buttons)
            return True

        elif kind == "pdl":
            msg = (
                "💉 <b>Интралигаментарная анестезия (PDL) высоким давлением:</b>\n\n"
                "1. Игла 30G ультракороткая (8–12 мм), специальный шприц Citoject / Ultraject.\n"
                "2. Вкол под углом 30° вдоль корня в зубодесневую борозду до жесткого заклинивания в периодонтальной щели.\n"
                "3. Вводить 0.2–0.3 мл 4% артикаина мезиально и дистально под максимальным сопротивлением поршня.\n"
                "4. ⚠️ <i>Если раствор легко вытекает в полость рта — анестезия НЕ наступит! Переставьте иглу глубже.</i>\n"
                "5. Действует через 30 секунд. Идеально для пульпитов моляров."
            )
            buttons = [
                [
                    Button.inline("⬅️ К протоколам анестезии", data="anes_sos:menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_edit_chairside(event, msg, buttons=buttons)
            return True

        else:
            # Fallback for unknown anesthesia action
            text = "⚡️ <b>Экстренная анестезия: Выберите технику:</b>"
            buttons = build_anesthesia_sos_markup()
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True

    # 5. СКОРАЯ ПОМОЩЬ ПО ОБЛОМКАМ ИНСТРУМЕНТОВ (file_frag:* / sos:file_matrix)
    if data_str.startswith("file_frag:") or data_str == "sos:file_matrix":
        if data_str == "sos:file_matrix":
            text = (
                "💔 <b>Скорая помощь: Сломался инструмент в канале!</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━\n"
                "Главное — не паниковать и не пилить ультразвуком вслепую.\n"
                "Выберите точный уровень сепарации по рентген-снимку:"
            )
            buttons = build_broken_file_matrix_markup()
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True

        frag_key = data_str.split(":")[1] if ":" in data_str else ""
        if frag_key == "naocl":
            card = format_naocl_accident_card()
            buttons = [
                [
                    Button.inline("⬅️ В меню реанимации", data="sos:resuscitation_menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_edit_chairside(event, card, buttons=buttons)
            return True

        proto = get_fragment_protocol(frag_key)
        if proto:
            card = format_fragment_card(proto)
            buttons = [
                [
                    Button.inline("⬅️ К выбору отломка", data="sos:file_matrix"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_edit_chairside(event, card, buttons=buttons)
            return True
        else:
            # Fallback to broken file matrix
            text = "💔 <b>Скорая помощь по обломкам: Выберите уровень сепарации:</b>"
            buttons = build_broken_file_matrix_markup()
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True

    if data_str in ("chairside:irrigation", "sos:irrigation"):
        card = format_irrigation_protocol_card()
        buttons = [
            [Button.inline("🚨 При аварии NaOCl", data="sos:naocl")],
            [
                Button.inline("⬅️ В Chairside меню", data="chairside:hub"),
                Button.inline("🏠 Главное меню", data="nav:main")
            ]
        ]
        await _safe_edit_chairside(event, card, buttons=buttons)
        return True

    # 6. ФАРМАКОТЕРАПИЯ В 1 ТАП (pharma:*)
    if data_str.startswith("pharma:"):
        parts = data_str.split(":")
        sub = parts[1] if len(parts) > 1 else "menu"

        if sub == "menu":
            text = (
                "💊 <b>Экстренная фармакотерапия в 1 тап</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━\n"
                "Выберите категорию пациента — бот рассчитает дозировку "
                "и сформирует готовый текст памятки для копирования в мессенджер пациенту:"
            )
            buttons = build_pharma_quick_markup()
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True

        elif sub in ("kid", "teen"):
            w = _parse_pharma_weight(parts, data_str)
            if w is None:
                err_text = (
                    "⚠️ <b>Не разобрал вес пациента</b> — значения по умолчанию не подставлялись.\n"
                    "Напишите вес числом в кг (от 3 до 300), например: <code>/pharma 12.5</code>."
                )
                buttons = [[
                    Button.inline("⬅️ К фармакотерапии", data="pharma:menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub"),
                ]]
                await _safe_edit_chairside(event, err_text, buttons=buttons)
                return True
            res = calculate_antibiotic(w, is_child=True)
            msg = (
                f"👶 <b>Калькулятор антибиотика: Ребенок {w:g} кг</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━\n"
                f"• Препарат: <b>{res.drug_name}</b>\n"
                f"• Разовая доза: <b>{res.dosage}</b>\n"
                f"• Режим: {res.regimen}\n\n"
                f"📋 <b>ГОТОВЫЙ ТЕКСТ ДЛЯ ОТПРАВКИ РОДИТЕЛЯМ:</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━\n"
                f"{res.patient_message_text}"
            )
            buttons = [
                [
                    Button.inline("⬅️ К фармакотерапии", data="pharma:menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_edit_chairside(event, msg, buttons=buttons)
            return True

        elif sub == "prophylaxis":
            w = _parse_pharma_weight(parts, data_str)
            if w is None:
                err_text = (
                    "⚠️ <b>Не разобрал вес пациента</b> — значения по умолчанию не подставлялись.\n"
                    "Напишите вес числом в кг (от 3 до 300), например: <code>/pharma 70</code>."
                )
                buttons = [[
                    Button.inline("⬅️ К фармакотерапии", data="pharma:menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub"),
                ]]
                await _safe_edit_chairside(event, err_text, buttons=buttons)
                return True
            res = calculate_antibiotic(w, is_child=False, is_prophylaxis=True)
            msg = (
                f"🛡 <b>Антибиотикопрофилактика инфекционного эндокардита (AHA / ESE / ADA)</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━\n"
                f"• Разовая доза: <b>{res.dosage}</b>\n"
                f"• Прием: {res.regimen}\n\n"
                f"📋 <b>ГОТОВЫЙ ТЕКСТ ДЛЯ ПАЦИЕНТА:</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━\n"
                f"{res.patient_message_text}"
            )
            buttons = [
                [Button.inline("⚠️ При аллергии на пенициллин", data=f"pharma:prophylaxis_all:{w:g}")],
                [
                    Button.inline("⬅️ К фармакотерапии", data="pharma:menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_edit_chairside(event, msg, buttons=buttons)
            return True

        elif sub == "prophylaxis_all":
            w = _parse_pharma_weight(parts, data_str)
            if w is None:
                err_text = (
                    "⚠️ <b>Не разобрал вес пациента</b> — значения по умолчанию не подставлялись.\n"
                    "Напишите вес числом в кг (от 3 до 300), например: <code>/pharma 70</code>."
                )
                buttons = [[
                    Button.inline("⬅️ К фармакотерапии", data="pharma:menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub"),
                ]]
                await _safe_edit_chairside(event, err_text, buttons=buttons)
                return True
            res = calculate_antibiotic(w, is_child=False, allergy_penicillin=True, is_prophylaxis=True)
            msg = (
                f"🛡 <b>Профилактика эндокардита при АЛЛЕРГИИ на пенициллин</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━\n"
                f"• Разовая доза: <b>{res.dosage}</b>\n\n"
                f"📋 <b>ГОТОВЫЙ ТЕКСТ ДЛЯ ПАЦИЕНТА:</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━\n"
                f"{res.patient_message_text}"
            )
            buttons = [
                [
                    Button.inline("⬅️ К фармакотерапии", data="pharma:menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_edit_chairside(event, msg, buttons=buttons)
            return True

        elif sub == "adult":
            w = _parse_pharma_weight(parts, data_str)
            if w is None:
                err_text = (
                    "⚠️ <b>Не разобрал вес пациента</b> — значения по умолчанию не подставлялись.\n"
                    "Напишите вес числом в кг (от 3 до 300), например: <code>/pharma 70</code>."
                )
                buttons = [[
                    Button.inline("⬅️ К фармакотерапии", data="pharma:menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub"),
                ]]
                await _safe_edit_chairside(event, err_text, buttons=buttons)
                return True
            res = calculate_antibiotic(w, is_child=False)
            msg = (
                f"👨 <b>Калькулятор антибиотика: Взрослый ({w:g} кг)</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━\n"
                f"• Препарат: <b>{res.drug_name}</b>\n"
                f"• Режим: {res.regimen}\n\n"
                f"📋 <b>ГОТОВЫЙ ТЕКСТ ДЛЯ ПАЦИЕНТА:</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━\n"
                f"{res.patient_message_text}"
            )
            buttons = [
                [
                    Button.inline("⬅️ К фармакотерапии", data="pharma:menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_edit_chairside(event, msg, buttons=buttons)
            return True

        elif sub == "allergy":
            w = _parse_pharma_weight(parts, data_str)
            if w is None:
                err_text = (
                    "⚠️ <b>Не разобрал вес пациента</b> — значения по умолчанию не подставлялись.\n"
                    "Напишите вес числом в кг (от 3 до 300), например: <code>/pharma 70</code>."
                )
                buttons = [[
                    Button.inline("⬅️ К фармакотерапии", data="pharma:menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub"),
                ]]
                await _safe_edit_chairside(event, err_text, buttons=buttons)
                return True
            res = calculate_antibiotic(w, is_child=False, allergy_penicillin=True)
            msg = (
                f"⚠️ <b>Антибиотик при АЛЛЕРГИИ на пенициллин ({w:g} кг)</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━\n"
                f"• Препарат выбора: <b>{res.drug_name}</b>\n"
                f"• Режим: {res.regimen}\n\n"
                f"📋 <b>ГОТОВЫЙ ТЕКСТ ДЛЯ ПАЦИЕНТА:</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━\n"
                f"{res.patient_message_text}"
            )
            buttons = [
                [
                    Button.inline("⬅️ К фармакотерапии", data="pharma:menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_edit_chairside(event, msg, buttons=buttons)
            return True

        elif sub == "severe":
            w = _parse_pharma_weight(parts, data_str)
            if w is None:
                err_text = (
                    "⚠️ <b>Не разобрал вес пациента</b> — значения по умолчанию не подставлялись.\n"
                    "Напишите вес числом в кг (от 3 до 300), например: <code>/pharma 75</code>."
                )
                buttons = [[
                    Button.inline("⬅️ К фармакотерапии", data="pharma:menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub"),
                ]]
                await _safe_edit_chairside(event, err_text, buttons=buttons)
                return True
            res = calculate_antibiotic(w, is_child=False, severe_infection=True)
            msg = (
                f"🔥 <b>Усиленная схема: Периостит / Флегмона ({w:g} кг)</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━\n"
                f"• Комбинация: <b>{res.drug_name}</b>\n\n"
                f"📋 <b>ГОТОВЫЙ ТЕКСТ ДЛЯ ПАЦИЕНТА:</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━\n"
                f"{res.patient_message_text}"
            )
            buttons = [
                [
                    Button.inline("⬅️ К фармакотерапии", data="pharma:menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_edit_chairside(event, msg, buttons=buttons)
            return True

        elif sub == "analgesia":
            scheme = calculate_analgesia()
            msg = f"⚡️ <b>Обезболивание прямо у кресла:</b>\n━━━━━━━━━━━━━━━━━━━━━\n\n{scheme}"
            buttons = [
                [
                    Button.inline("⬅️ К фармакотерапии", data="pharma:menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_edit_chairside(event, msg, buttons=buttons)
            return True

        elif sub == "dexa":
            dex_card = dexamethasone_emergency_card()
            buttons = [
                [
                    Button.inline("⬅️ К фармакотерапии", data="pharma:menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_edit_chairside(event, dex_card, buttons=buttons)
            return True

        else:
            # Fallback for unknown pharma action
            text = "💊 <b>Клиническая фармакотерапия у кресла</b>\nВыберите раздел:"
            buttons = build_pharma_quick_markup()
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True

    # 7. AAE ENDODONTIC CASE DIFFICULTY CALCULATOR (aae:*)
    if data_str.startswith("aae:"):
        parts = data_str.split(":")
        sub = parts[1] if len(parts) > 1 else "start"

        if sub in ("start", "menu"):
            tooth_str = _sanitize_aae_tooth_str(parts[2] if len(parts) > 2 else "Зуб", max_bytes=36)
            text = (
                f"📊 <b>Калькулятор эндодонтической сложности AAE ({html.escape(tooth_str)})</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━\n"
                "3-шаговый экспресс-триаж риска осложнений по стандартам American Association of Endodontists.\n\n"
                "<b>ШАГ 1/3: Анатомия каналов и верхушки</b>\n"
                "Оцените рентгенологическую анатомию каналов по прицельному снимку / КЛКТ:"
            )
            buttons = build_aae_markup(step=1, tooth_str=tooth_str)
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True

        elif sub == "s1":
            try:
                s1_val = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 1
            except Exception:
                s1_val = 1
            tooth_str = _sanitize_aae_tooth_str(parts[3] if len(parts) > 3 else "Зуб", max_bytes=36)
            text = (
                f"📊 <b>Калькулятор сложности AAE ({html.escape(tooth_str)})</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━\n"
                "<b>ШАГ 2/3: Условия доступа и изоляции</b>\n"
                "Оцените открывание рта, наклон зуба и условия наложения коффердама:"
            )
            buttons = build_aae_markup(step=2, s1=s1_val, tooth_str=tooth_str)
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True

        elif sub == "s2":
            try:
                s1_val = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 1
                s2_val = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 1
            except Exception:
                s1_val, s2_val = 1, 1
            tooth_str = _sanitize_aae_tooth_str(parts[4] if len(parts) > 4 else "Зуб", max_bytes=36)
            text = (
                f"📊 <b>Калькулятор сложности AAE ({html.escape(tooth_str)})</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━\n"
                "<b>ШАГ 3/3: Предшествующее лечение и ятрогении</b>\n"
                "Что происходило с этим зубом до сегодняшнего дня?"
            )
            buttons = build_aae_markup(step=3, s1=s1_val, s2=s2_val, tooth_str=tooth_str)
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True

        elif sub == "s3":
            try:
                s1_val = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 1
                s2_val = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 1
                s3_val = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 1
            except Exception:
                s1_val, s2_val, s3_val = 1, 1, 1
            tooth_str = _sanitize_aae_tooth_str(parts[5] if len(parts) > 5 else "Зуб", max_bytes=36)
            res = AAEDifficultyCalculator.evaluate_case((s1_val, s2_val, s3_val), tooth_num=tooth_str)
            buttons = [
                [
                    Button.inline("🔄 Начать заново", data=f"aae:start:{tooth_str}"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_edit_chairside(event, res.shareable_card_text, buttons=buttons)
            return True

        else:
            # Fallback for unknown AAE action
            text = "📊 <b>Калькулятор эндодонтической сложности AAE</b>\nНачните расчет:"
            buttons = build_aae_markup(step=1)
            await _safe_edit_chairside(event, text, buttons=buttons)
            return True

    return False



# ==============================================================================
# 10. ОБРАБОТЧИКИ КОМАНД (/chairside, /fdi, /aae)
# ==============================================================================

# ==============================================================================
# 9.1 ДОПОЛНИТЕЛЬНЫЕ РАСЧЕТЫ И ПРОТОКОЛЫ
# ==============================================================================

def calculate_anesthesia_carpules(weight_kg: float) -> str:
    """Расчет предельных доз местных анестетиков в карпулах по весу пациента."""
    return ac.calculate_anesthesia_quick_card(weight_kg)


def format_irrigation_protocol_card() -> str:
    """Клинический протокол хемомеханической дезинфекции корневых каналов и профилактика парахлоранилина (PCA)."""
    return (
        "🧪 <b>Протокол хемомеханической дезинфекции каналов (ESE / AAE Guidelines)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "<b>1. Основная ирригация (NaOCl 3% – 5.25%):</b>\n"
        "• Постоянная подача подогретого (50–60°C) NaOCl эндодонтической иглой с боковым срезом (30G Side-vented) "
        "на 2–3 мм короче рабочей длины (WL). Подача строго БЕЗ давления!\n"
        "• Ультразвуковая активация (PUI) неагрессивной гладкой насадкой (IrriSafe, Ultra X) 3 цикла по 20 секунд.\n\n"
        "<b>2. Удаление смазанного слоя (17% ЭДТА):</b>\n"
        "• Внесение 17% раствора ЭДТА на 1–2 минуты для растворения неорганической матрицы смазанного слоя и раскрытия дентинных канальцев.\n\n"
        "<b>3. ОБЯЗАТЕЛЬНЫЙ ПРОМЕЖУТОЧНЫЙ СМЫВ (Инактивация):</b>\n"
        "• ⚠️ Обильное промывание канала <b>10–15 мл стерильного 0.9% физраствора или дистиллированной воды</b>!\n"
        "• <b>Полное высушивание бумажными штифтами</b> перед сменой антисептика!\n\n"
        "<b>4. Финишная антисептика (2% Хлоргексидин — CHX) [при показаниях]:</b>\n"
        "• Применяется при ревизиях каналов и упорном периодонтите против Enterococcus faecalis и Candida albicans (1–2 минуты).\n\n"
        "⛔ <b>СТРОЖАЙШИЕ КЛИНИЧЕСКИЕ ЗАПРЕТЫ:</b>\n"
        "• 🛑 <b>Смешивание NaOCl и Хлоргексидина КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО!</b>\n"
        "  Прямой контакт приводит к выпадению оранжево-коричневого токсичного осадка <b>парахлоранилина (PCA)</b>: "
        "доказанный канцероген, вызывает метгемоглобинемию, необратимое окрашивание коронки и глухую закупорку дентинных канальцев!\n"
        "• 🛑 <b>Смешивание ЭДТА и Хлоргексидина ЗАПРЕЩЕНО!</b> Образуется белый хлопьевидный осадок (соль хлоргексидина)."
    )

def format_naocl_accident_card() -> str:
    """Экстренный протокол действий при выведении гипохлорита за апекс."""
    return (
        "🚨 <b>Экстренный клинический протокол: Гипохлоритовая авария (выведение NaOCl за апекс)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "<b>1. Немедленная остановка:</b>\n"
        "• Прекратить подачу гипохлорита! Обильно промыть канал <code>0.9% стерильный физраствор 10–20 мл</code> для разбавления и аспирации остатков NaOCl. Кислоты (лимонную, ЭДТА) НЕ лить!\n\n"
        "<b>2. Обезболивание:</b>\n"
        "• Анестезия (артикаин или лидокаин) для купирования ишемической боли: <code>Артикаин 4% 1:200 000</code> или без адреналина (не усугублять тканевую ишемию).\n\n"
        "<b>3. Противоотечная терапия (в кресле):</b>\n"
        "• <code>Дексаметазон 4–8 мг в/м</code> немедленно! Блокирует лавинообразный отек клетчатки лица.\n\n"
        "<b>4. Антибактериальное прикрытие и анальгезия (для копирования в МИС):</b>\n"
        "• <code>Амоксиклав 875/125 мг по 1 таб 2 раза в день (7 дней)</code> из-за риска вторичного некроза и флегмоны.\n"
        "• <i>При аллергии:</i> <code>Кларитромицин 500 мг по 1 таб 2 раза в день (7 дней)</code>\n"
        "• Обезболивание: <code>Ибупрофен 400 мг + Парацетамол 500 мг каждые 6–8 часов</code>\n\n"
        "<b>5. Режим и наблюдение:</b>\n"
        "• <b>Холод снаружи</b> на щеку (по 15 мин с перерывом 15 мин) первые 24 часа.\n"
        "⚠️ <b>ТЕПЛО КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО!</b> (вызывает мгновенный тромбоз и прогрессирование некроза).\n"
        "• Контроль проходимости дыхательных путей. При нарастании отека дна рта или шеи — срочная госпитализация в ЧЛХ-стационар."
    )


def format_subcutaneous_emphysema_card() -> str:
    """Экстренный клинический протокол при подкожной эмфиземе лица и шеи."""
    return (
        "💨 <b>Экстренный клинический протокол: Подкожная эмфизема лица и шеи</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "<i>Возникает при нагнетании сжатого воздуха пустером в канал/карман или работе турбиной в зоне разреза/десны.</i>\n\n"
        "<b>1. Немедленные действия у кресла:</b>\n"
        "• 🛑 <b>НЕМЕДЛЕННО ПРЕКРАТИТЬ</b> подачу воздуха из турбины и пустера!\n"
        "• ⚠️ <b>МАССАЖ И ДАВЛЕНИЕ КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНЫ!</b> (риск проталкивания воздуха в окологлоточное пространство и средостение — пневмомедиастинум).\n"
        "• Оценить пальпаторную крепитацию («хруст сухого снега») и симметрию шеи/дна рта.\n\n"
        "<b>2. Противоотечная терапия (в кресле):</b>\n"
        "• <code>Дексаметазон 4–8 мг в/м</code> (или в/в) немедленно для купирования реактивного воспаления и отека клетчатки.\n\n"
        "<b>3. Антибактериальное прикрытие (инфицирование клетчатки флорой рта):</b>\n"
        "• <code>Амоксиклав 875/125 мг по 1 таб 2 раза в день (7 дней)</code>\n"
        "• <i>При аллергии:</i> <code>Кларитромицин 500 мг по 1 таб 2 раза в день (7 дней)</code>\n\n"
        "<b>4. Купирование боли:</b>\n"
        "• <code>Ибупрофен 400 мг по 1 таб каждые 8 часов</code>\n\n"
        "<b>5. Мониторинг и маршрутизация:</b>\n"
        "• Оценить голос (осиплость) и глотание (дисфагия).\n"
        "• ⚠️ При нарастании отека шеи, одышке или загрудинной боли — <b>срочный вызов СМП (112) и госпитализация в ЧЛХ/торакальный стационар!</b>\n"
        "• Пациенту: строгий запрет натуживаться, сморкаться, надувать щеки и кашлять с закрытым ртом 7–10 дней."
    )


def format_sinus_perforation_card() -> str:
    """Клинический протокол при перфорации дна гайморовой пазухи (ОАС / ороантральное соустье)."""
    return (
        "🕳 <b>Клинический протокол: Перфорация дна гайморовой пазухи (ОАС / Ороантральное соустье)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "<i>Осложнение при удалении 1.8–1.4, 2.8–2.4 или синус-лифтинге.</i>\n\n"
        "<b>1. Диагностика у кресла:</b>\n"
        "• <b>Носоротовая проба (Вальсальва):</b> зажать нос пальцами и осторожно выдохнуть через нос — пузырьки крови/воздуха в лунке.\n"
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


def format_composite_repair_card() -> str:
    """Клинический протокол починки композитных реставраций у кресла (Gold Standard)."""
    return (
        "🛠 <b>Клинический протокол: Починка композитной реставрации у кресла (Gold Standard)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "<i>Поверхность старого композита деградирована и лишена свободных радикалов. Надежная адгезия требует микроретенции и химической силанизации.</i>\n\n"
        "<b>1. Механическая обработка:</b>\n"
        "• Сглаживание острых краев дефекта мелкозернистым бором (желтый/красный).\n"
        "• Формирование пологого кругового скоса (фальца) <code>45° шириной 1.5–2.0 мм</code> для плавного перехода и прочности сцепления.\n\n"
        "<b>2. Микроабразия (Золотой стандарт EBM):</b>\n"
        "• <b>Пескоструй:</b> <code>Оксид алюминия (Al2O3) 27–50 мкм</code> под давлением 2.0–2.5 бар (дистанция 5–10 мм, 5–10 сек под коффердамом).\n"
        "• <i>Если пескоструя нет:</i> придание шероховатости грубым алмазным бором (зеленый/синий) на малых оборотах.\n\n"
        "<b>3. Очистка и деконтаминация:</b>\n"
        "• Очистка поверхности: <code>37% ортофосфорная кислота 30–60 секунд</code> (для удаления продуктов сошлифовывания и очистки пор, не протравка!).\n"
        "• Смывание водой <code>30 секунд</code>, бережное высушивание воздухом.\n\n"
        "<b>4. Силанизация (Химическая связь):</b>\n"
        "• Нанесение <code>Силан (Silane Coupling Agent) на 60 секунд</code>.\n"
        "• Высушивание теплым воздухом <code>50°C в течение 30 секунд</code> до полного испарения растворителя (активация силоксановых мостиков Si-O-Si).\n\n"
        "<b>5. Адгезивный протокол:</b>\n"
        "• Нанесение ненаполненной смолы / бонда (<code>OptiBond FL / Heliobond / Clearfil SE Bond</code>).\n"
        "• Тщательное раздувание в тонкую пленку, фотополимеризация <code>20 секунд</code> (≥1000 мВт/см²).\n\n"
        "<b>6. Моделирование и финиш:</b>\n"
        "• Послойное внесение композита порциями до <code>1.5–2.0 мм</code> с полимеризацией каждого слоя.\n"
        "• Финальная фотополимеризация под слоем глицерина (<code>DeOx</code>) 20 сек (устранение липкого слоя).\n"
        "• Финишная полировка дисками и пастами."
    )


async def _safe_send_chairside(bot_client, event, text: str, buttons=None):
    """Безопасная отправка chairside-ответа с защитой от удаленного сообщения (Ghost Reply) и разбивкой >4096."""
    import html_safe
    chat_id = event.chat_id
    msg_id = getattr(getattr(event, "message", None), "id", getattr(event, "id", None))
    try:
        if msg_id:
            return await bot_client.send_message(chat_id, text, buttons=buttons, reply_to=msg_id, parse_mode="html")
        return await bot_client.send_message(chat_id, text, buttons=buttons, parse_mode="html")
    except Exception as e:
        err_l = str(e).lower()
        if "too long" in err_l or "messagetoolong" in type(e).__name__.lower():
            chunks = html_safe.split_html(text or "", limit=4000) or [html_safe.clip_at_sentence_text(text or "", 4000)]
            last_sent = None
            for idx, chunk in enumerate(chunks):
                ch_btns = buttons if idx == len(chunks) - 1 else None
                reply_target = msg_id if idx == 0 else None
                try:
                    if reply_target:
                        last_sent = await bot_client.send_message(chat_id, chunk, buttons=ch_btns, reply_to=reply_target, parse_mode="html")
                    else:
                        last_sent = await bot_client.send_message(chat_id, chunk, buttons=ch_btns, parse_mode="html")
                except Exception as retry_err:
                    logger.warning(
                        "Failed to send chairside chunk %d/%d with reply_to=%s: %s. Retrying without reply_to.",
                        idx + 1, len(chunks), reply_target, retry_err,
                    )
                    last_sent = await bot_client.send_message(chat_id, chunk, buttons=ch_btns, parse_mode="html")
            return last_sent
        logger.warning(f"Failed to send chairside with reply_to={msg_id}: {e}. Retrying directly without reply_to.")
        return await bot_client.send_message(chat_id, text, buttons=buttons, parse_mode="html")


# ==============================================================================
# 10. ОБРАБОТЧИКИ КОМАНД (/chairside, /torque, /anes, /fdi, /aae, /sos, /pharma, /preserve)
# ==============================================================================

async def handle_post_cement_command(bot_client, event, arg: str = ""):
    """Команда /crown_eval [или /оценка_коронки, /излишки_цемента]: протоколы контроля после фиксации."""
    clean_arg = (arg or "").lower().strip()
    if clean_arg:
        chk = get_post_cement_check(clean_arg)
        if chk:
            card = format_post_cement_card(chk)
            buttons = [
                [
                    Button.inline("⬅️ К протоколам контроля", data="post_cement:menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_send_chairside(bot_client, event, card, buttons=buttons)
            return

    text = (
        "🔍 <b>Клинический контроль после фиксации коронок (QC Protocol)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "Выберите этап контроля для получения пошагового алгоритма у кресла, "
        "критериев допуска и готового сниппета для амбулаторной карты:"
    )
    buttons = build_post_cement_menu_markup()
    await _safe_send_chairside(bot_client, event, text, buttons=buttons)


async def handle_implant_trouble_command(bot_client, event, arg: str = ""):
    """Команда /transfer_sos [или /трансфер, /профилер, /не_садится]: SOS-траблшутинг имплантатов."""
    clean_arg = (arg or "").lower().strip()
    if clean_arg:
        proto = get_implant_trouble_protocol(clean_arg)
        if proto:
            card = format_implant_trouble_card(proto)
            buttons = [
                [
                    Button.inline("⬅️ К траблшутингу", data="imp_trouble:menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_send_chairside(bot_client, event, card, buttons=buttons)
            return

    text = (
        "⚠️ <b>Ортопедический SOS-траблшутинг имплантатов</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "Выберите клиническую проблему (не садится трансфер, нависает кость, "
        "защемлена десна, слизан шлиц винта):"
    )
    buttons = build_implant_trouble_menu_markup()
    await _safe_send_chairside(bot_client, event, text, buttons=buttons)


async def handle_crown_removal_command(bot_client, event, arg: str = ""):
    """Команда /crown_removal [или /снятие_коронки, /распил_коронки]: атравматичное снятие коронок."""
    clean_arg = (arg or "").lower().strip()
    if clean_arg:
        spec = get_crown_removal_spec(clean_arg)
        if spec:
            card = format_crown_removal_card(spec)
            buttons = [
                [
                    Button.inline("⬅️ К методикам снятия", data="crown_rem:menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_send_chairside(bot_client, event, card, buttons=buttons)
            return

    text = (
        "✂️ <b>Атравматичное снятие коронок и мостов (БЕЗ УДАРА МОЛОТКОМ)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "Выберите клиническую ситуацию (металлокерамика, монолитный цирконий, коронка на имплантате):"
    )
    buttons = build_crown_removal_menu_markup()
    await _safe_send_chairside(bot_client, event, text, buttons=buttons)


async def handle_cementation_command(bot_client, event, arg: str = ""):
    """Команда /cement [или /фиксация, /emax, /zirconia]: протоколы адгезивной фиксации."""
    clean_arg = (arg or "").lower().strip()
    if clean_arg:
        proto = get_cementation_protocol(clean_arg)
        if proto:
            card = format_cementation_card(proto)
            buttons = [
                [
                    Button.inline("⬅️ Ко всем протоколам", data="cement:menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_send_chairside(bot_client, event, card, buttons=buttons)
            return

    text = (
        "💎 <b>Протоколы фиксации реставраций у кресла (Gold Standard)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "Выберите материал реставрации для получения пошагового протокола подготовки, "
        "таймингов протравки, силанизации, выбора цемента и готового сниппета для МИС:"
    )
    buttons = build_cementation_menu_markup()
    await _safe_send_chairside(bot_client, event, text, buttons=buttons)


async def handle_prep_command(bot_client, event, arg: str = ""):
    """Команда /prep [или /препарирование, /vertiprep, /bopt, /chamfer]: протоколы препарирования."""
    clean_arg = (arg or "").lower().strip()
    if clean_arg:
        proto = get_prep_protocol(clean_arg)
        if proto:
            card = format_prep_card(proto)
            buttons = [
                [
                    Button.inline("⬅️ К выбору уступа", data="prep:menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_send_chairside(bot_client, event, card, buttons=buttons)
            return

    text = (
        "📐 <b>Протоколы препарирования культи: Chamfer vs Vertiprep</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "Выберите концепцию препарирования для вывода геометрии, показаний, правил биоширины, "
        "требований к феррулу и сниппета для амбулаторной карты:"
    )
    buttons = build_prep_menu_markup()
    await _safe_send_chairside(bot_client, event, text, buttons=buttons)


async def handle_implant_torque_command(bot_client, event, arg: str = ""):
    """Команда /implant_torque [или /торк_импланта, /абатмент, /мультиюнит]: стандарты торка."""
    clean_arg = (arg or "").lower().strip()
    if clean_arg:
        spec = get_implant_torque(clean_arg)
        if spec:
            card = format_implant_torque_card(spec)
            buttons = [
                [
                    Button.inline("⬅️ Ко всем системам", data="torque_imp:menu"),
                    Button.inline("🏠 Chairside Hub", data="chairside:hub")
                ]
            ]
            await _safe_send_chairside(bot_client, event, card, buttons=buttons)
            return

    text = (
        "🔩 <b>Торки имплантатов, абатментов и мультиюнитов</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "Выберите систему или категорию для получения точных усилий затяжки (Н·см), "
        "профилей отверток и защиты от срыва резьбы микровинтов:"
    )
    buttons = build_implant_torque_menu_markup()
    await _safe_send_chairside(bot_client, event, text, buttons=buttons)


async def handle_emphysema_command(bot_client, event, arg: str = ""):
    """Команда /emphysema [или /эмфизема]: протокол при подкожной эмфиземе лица и шеи."""
    card = format_subcutaneous_emphysema_card()
    buttons = [
        [
            Button.inline("⬅️ В меню реанимации", data="sos:resuscitation_menu"),
            Button.inline("🏠 Chairside Hub", data="chairside:hub")
        ]
    ]
    await _safe_send_chairside(bot_client, event, card, buttons=buttons)


async def handle_sinus_command(bot_client, event, arg: str = ""):
    """Команда /oac [или /пазуха, /соустье, /sinus]: протокол при перфорации пазухи (ОАС)."""
    card = format_sinus_perforation_card()
    buttons = [
        [
            Button.inline("⬅️ В меню реанимации", data="sos:resuscitation_menu"),
            Button.inline("🏠 Chairside Hub", data="chairside:hub")
        ]
    ]
    await _safe_send_chairside(bot_client, event, card, buttons=buttons)


async def handle_composite_repair_command(bot_client, event, arg: str = ""):
    """Команда /composite_repair [или /починка, /скол]: протокол починки композита у кресла."""
    card = format_composite_repair_card()
    buttons = [
        [
            Button.inline("⬅️ В Chairside меню", data="chairside:hub"),
            Button.inline("🏠 Главное меню", data="nav:main")
        ]
    ]
    await _safe_send_chairside(bot_client, event, card, buttons=buttons)


async def handle_phonetics_command(bot_client, event, arg: str = ""):
    """Команда /phonetics [или /внол, /фонетика, /vdo]: протокол фонетических проб для определения ВНОЛ."""
    clean_arg = (arg or "").lower().strip()
    if clean_arg in ("vdr", "vdo", "м", "m", "покой", "замер"):
        card = format_vdr_vdo_protocol_card()
    elif clean_arg in ("ф", "в", "fv", "f_v", "сильверман", "клейн"):
        card = format_fv_test_card()
    elif clean_arg in ("с", "s", "стук", "соударение"):
        card = format_s_test_card()
    elif clean_arg in ("шепелявость", "lisping", "диск"):
        card = format_lisping_etiology_card()
    elif clean_arg in ("паунд", "pound", "бугорок"):
        card = format_pound_line_card()
    elif clean_arg in ("и", "i", "улыбка"):
        card = format_i_test_card()
    else:
        card = get_phonetic_test_chairside_card()

    buttons = build_phonetics_menu_markup()
    await _safe_send_chairside(bot_client, event, card, buttons=buttons)


async def handle_chairside_command(bot_client, event, arg: str = ""):
    """Команда /chairside: выводит меню клинических chairside-инструментов."""
    text = (
        "🛠 <b>Клинические Chairside-инструменты прямого действия</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "Выберите раздел для быстрого доступа к рабочим протоколам:\n\n"
        "• 🦷 <b>Зубная формула FDI:</b> анатомия, MB2, зоны риска перфорации (/fdi)\n"
        "• ⚙️ <b>Файлы и торк:</b> точные обороты, крутящий момент и реципрок (/torque)\n"
        "• ⚡ <b>Экстренная анестезия:</b> буферизация 8.4% содой, Gow-Gates, Akinosi (/anes)\n"
        "• 💔 <b>Обломок инструмента:</b> пошаговый протокол спасения (Bypass) (/sos)\n"
        "• 💊 <b>Фармакотерапия:</b> точный расчет доз и готовая памятка пациенту (/pharma)\n"
        "• 📐 <b>Сохранение зуба:</b> экспресс-консилиум и оценка феррула (/preserve)\n"
        "• 📊 <b>Сложность AAE:</b> триаж клинического риска в 3 клика (/aae)\n"
        "• 🗣 <b>Фонетические пробы:</b> ВНОЛ, пробы «М», «Ф/В», «С», «И», линия Паунда (/phonetics)\n"
        "• 💨 <b>Подкожная эмфизема:</b> протокол при нагнетании воздуха пустером (/emphysema)\n"
        "• 🕳 <b>Перфорация пазухи:</b> тактика при ОАС и соустье после удаления (/oac)\n"
        "• 🛠 <b>Починка композита:</b> адгезивный протокол, микроабразия, силан (/починка)"
    )
    buttons = build_chairside_hub_markup()
    await _safe_send_chairside(bot_client, event, text, buttons=buttons)


async def handle_torque_command(bot_client, event, query: str = ""):
    """Команда /torque [система]: обороты, торк и кинематика эндо-файлов."""
    clean_q = query.strip()
    if clean_q:
        data = lookup_file_system(clean_q)
        if data:
            card_text = format_file_system_card(data)
            buttons = [
                [Button.inline("📚 Все системы файлов", data="files:menu")],
                [Button.inline("⬅️ В Chairside меню", data="chairside:hub")]
            ]
            await _safe_send_chairside(bot_client, event, card_text, buttons=buttons)
            return

        text = (
            f"⚙️ <b>Система файлов «{html.escape(clean_q)}» не найдена в экспресс-базе</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "Доступные системы в базе:\n"
            "• ProTaper Ultimate\n"
            "• WaveOne Gold (Реципрок)\n"
            "• SOCO SC / SC Pro\n"
            "• VDW Rotate\n"
            "• Reciproc Blue\n"
            "• Rogin Super Files\n"
            "• Denco Super Files\n"
            "• EdgeTaper Platinum\n"
            "• XP-endo Shaper / Finisher\n\n"
            "Выберите систему из каталога:"
        )
        buttons = build_files_catalog_markup()
        await _safe_send_chairside(bot_client, event, text, buttons=buttons)
        return

    text = (
        "⚙️ <b>Эндодонтические ротационные системы: Торк и Обороты (RPM)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "Выберите систему файлов для моментальной шпаргалки по режимам эндомотора "
        "(или вызовите сразу: <code>/torque soco</code>, <code>/torque waveone</code>):"
    )
    buttons = build_files_catalog_markup()
    await _safe_send_chairside(bot_client, event, text, buttons=buttons)


async def handle_anes_command(bot_client, event, arg: str = ""):
    """Команда /anes [вес/сода/гоу-гейтс]: экстренная анестезия и расчет доз."""
    clean_arg = arg.strip().lower()
    if clean_arg:
        if any(k in clean_arg for k in ["сода", "буфер", "онсет", "пульпит"]):
            card_info = CHAIRSIDE_ANESTHESIA_RESCUE["buffering"]
            msg = f"{card_info['title']}\n━━━━━━━━━━━━━━━━━━━━━\n\n{card_info['recipe']}"
            buttons = [
                [Button.inline("🎯 Блокада Gow-Gates", data="anes_sos:gow_gates")],
                [Button.inline("⬅️ В Chairside меню", data="chairside:hub")]
            ]
            await _safe_send_chairside(bot_client, event, msg, buttons=buttons)
            return

        if any(k in clean_arg for k in ["гоу", "gow", "гейтс"]):
            card_info = CHAIRSIDE_ANESTHESIA_RESCUE["gow_gates"]
            msg = f"{card_info['title']}\n━━━━━━━━━━━━━━━━━━━━━\n\n{card_info['protocol']}"
            buttons = [
                [Button.inline("⚡ Буферизация содой", data="anes_sos:buffering")],
                [Button.inline("⬅️ В Chairside меню", data="chairside:hub")]
            ]
            await _safe_send_chairside(bot_client, event, msg, buttons=buttons)
            return

        if any(k in clean_arg for k in ["акинози", "вазирани", "akinosi", "тризм"]):
            card_info = CHAIRSIDE_ANESTHESIA_RESCUE["vazirani_akinosi"]
            msg = f"{card_info['title']}\n━━━━━━━━━━━━━━━━━━━━━\n\n{card_info['protocol']}"
            buttons = [
                [Button.inline("🎯 Блокада Gow-Gates", data="anes_sos:gow_gates")],
                [Button.inline("⬅️ В Chairside меню", data="chairside:hub")]
            ]
            await _safe_send_chairside(bot_client, event, msg, buttons=buttons)
            return

        if any(k in clean_arg for k in ["интраоссальн", "внутрикостн", "quicksleeper"]):
            card_info = CHAIRSIDE_ANESTHESIA_RESCUE["intraosseous"]
            msg = f"{card_info['title']}\n━━━━━━━━━━━━━━━━━━━━━\n\n{card_info['protocol']}"
            buttons = [
                [Button.inline("⚡ Буферизация содой", data="anes_sos:buffering")],
                [Button.inline("⬅️ В Chairside меню", data="chairside:hub")]
            ]
            await _safe_send_chairside(bot_client, event, msg, buttons=buttons)
            return

        if any(k in clean_arg for k in ["беременн", "лактац", "триместр", "гв"]):
            proto = ac.get_emergency_protocol("pregnancy_protocol")
            if proto:
                buttons = [
                    [Button.inline("⚡ Буферизация 8.4% содой", data="anes_sos:buffering")],
                    [Button.inline("⬅️ В Chairside меню", data="chairside:hub")]
                ]
                await _safe_send_chairside(bot_client, event, proto.card_text, buttons=buttons)
                return

        # Парсинг параметров через универсальный клинический парсер + педиатрический гард до расчёта карпул
        parsed = ac.parse_clinical_query_params(clean_arg)
        weight = parsed.get("weight")
        age = parsed.get("age")
        is_cardiac = bool(parsed.get("is_cardiac"))
        is_pregnant = bool(parsed.get("is_pregnant"))
        has_bupivacaine = any(d in clean_arg for d in (
            "бупивакаин", "бупівакаїн", "маркаин", "маркаїн", "bupivacaine",
        ))
        has_drug_name = any(d in clean_arg for d in [
            "артикаин", "артикаїн", "ультракаин", "ультракаїн", "ultracaine", "ultracain",
            "убистезин", "убістезин", "ubistesin", "септонест", "septonest", "septanest",
            "мепивакаин", "мепівакаїн", "скандонест", "scandonest",
            "лидокаин", "лідокаїн", "ксилокаин", "ксилокаїн", "xylocaine",
            "бупивакаин", "бупівакаїн", "маркаин", "маркаїн",
            "articaine", "mepivacaine", "lidocaine", "bupivacaine",
        ])

        buttons = [
            [Button.inline("⚡ Буферизация 8.4% содой", data="anes_sos:buffering")],
            [Button.inline("🎯 Блокада Gow-Gates", data="anes_sos:gow_gates")],
            [Button.inline("⬅️ В Chairside меню", data="chairside:hub")]
        ]

        if not has_bupivacaine and not is_pregnant:
            try:
                import assistant as _a
                _ped_fn = getattr(_a, "check_pediatric_anesthesia_safety", None)
                if callable(_ped_fn):
                    ped_guard = _ped_fn(clean_arg)
                    if ped_guard and ped_guard.get("is_pediatric") and (
                        ped_guard.get("contraindicated")
                        or (age is not None and age < 4.0 and ped_guard.get("weight") is None)
                        or not is_cardiac
                    ):
                        if (
                            weight is None
                            and age is not None
                            and age < 4.0
                            and not ped_guard.get("contraindicated")
                            and ped_guard.get("drug") != "stopfactor"
                        ):
                            calc_res = ac.calculate_anesthesia_dose(clean_arg)
                            text = calc_res.html_report or calc_res.error_message or ped_guard.direct_response
                        else:
                            text = ped_guard.direct_response
                        await _safe_send_chairside(bot_client, event, text, buttons=buttons)
                        return
            except Exception as _ped_err:
                logger.debug("handle_anes_command pediatric guard unavailable: %s", _ped_err)

        if weight is not None:
            if (
                has_drug_name
                or is_pregnant
                or parsed.get("is_hypertensive_crisis")
                or (age is not None and age < 4.0)
            ):
                calc_res = ac.calculate_anesthesia_dose(clean_arg)
                text = calc_res.html_report or calc_res.error_message or ""
            else:
                text = ac.calculate_anesthesia_quick_card(
                    weight,
                    is_cardiac=is_cardiac,
                    is_weight_estimated=bool(parsed.get("is_weight_estimated")),
                )

            await _safe_send_chairside(bot_client, event, text, buttons=buttons)
            return

        if age is not None and age < 12.0:
            calc_res = ac.calculate_anesthesia_dose(clean_arg)
            text = calc_res.html_report or calc_res.error_message or ""
            await _safe_send_chairside(bot_client, event, text, buttons=buttons)
            return

    text = (
        "⚡ <b>Экстренная анестезия у кресла: Не берет мандибулярка / горячий пульпит</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "Выберите протокол или укажите вес пациента (например, <code>/anes 70</code> или <code>/anes артикаин 20 кг</code>):\n\n"
        "• 🧪 <b>Буферизация 8.4% содой:</b> онсет 60 сек, устранение кислого воспаления\n"
        "• 🎯 <b>Блокада Гоу-Гейтса:</b> 100% ствол V3 при срыве обычной мандибулярки\n"
        "• 🔒 <b>Вазирани-Акинози:</b> анестезия при тризме и сомкнутых зубах\n"
        "• 🦴 <b>Интраоссальная анестезия:</b> мгновенная блокада нижних 6 и 7"
    )
    buttons = build_anesthesia_sos_markup()
    await _safe_send_chairside(bot_client, event, text, buttons=buttons)


async def handle_sos_command(bot_client, event, arg: str = ""):
    """Команда /sos [обломок/гипохлорит/анестезия/шок/last/коллапс]: экстренные EBM-протоколы ЧП."""
    clean_arg = arg.strip().lower()
    if clean_arg:
        if any(k in clean_arg for k in ["file", "обломок", "сепарац", "поломк"]):
            text = (
                "💔 <b>Скорая помощь: Сломался инструмент в канале!</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━\n"
                "Главное — не паниковать и не пилить ультразвуком вслепую.\n"
                "Выберите точный уровень сепарации по рентген-снимку:"
            )
            buttons = build_broken_file_matrix_markup()
            await _safe_send_chairside(bot_client, event, text, buttons=buttons)
            return

        if any(k in clean_arg for k in ["hypo", "гипохлорит", "авари", "naocl"]):
            text = format_naocl_accident_card()
            buttons = [
                [Button.inline("💔 Обломок инструмента", data="sos:file_matrix")],
                [Button.inline("⬅️ В Chairside меню", data="chairside:hub")]
            ]
            await _safe_send_chairside(bot_client, event, text, buttons=buttons)
            return

        if any(k in clean_arg for k in ["эмфизем", "emphysema", "воздух"]):
            text = format_subcutaneous_emphysema_card()
            buttons = [
                [Button.inline("🚨 Меню реанимации", data="sos:resuscitation_menu")],
                [Button.inline("⬅️ В Chairside меню", data="chairside:hub")]
            ]
            await _safe_send_chairside(bot_client, event, text, buttons=buttons)
            return

        if any(k in clean_arg for k in ["пазух", "соусть", "oac", "гаймор", "синус"]):
            text = format_sinus_perforation_card()
            buttons = [
                [Button.inline("🚨 Меню реанимации", data="sos:resuscitation_menu")],
                [Button.inline("⬅️ В Chairside меню", data="chairside:hub")]
            ]
            await _safe_send_chairside(bot_client, event, text, buttons=buttons)
            return

        if any(k in clean_arg for k in ["anes", "анестези", "пульпит", "боль", "не берет"]):
            card_info = CHAIRSIDE_ANESTHESIA_RESCUE["buffering"]
            text = f"{card_info['title']}\n━━━━━━━━━━━━━━━━━━━━━\n\n{card_info['recipe']}"
            buttons = build_anesthesia_sos_markup()
            await _safe_send_chairside(bot_client, event, text, buttons=buttons)
            return

        if any(k in clean_arg for k in ["анафилак", "шок", "anaphylaxis"]):
            proto = ac.get_emergency_protocol("anaphylaxis")
            if proto:
                buttons = [
                    [Button.inline("🧪 LAST / Интралипид", data="sos:last")],
                    [Button.inline("⬅️ В меню реанимации", data="sos:resuscitation_menu")]
                ]
                await _safe_send_chairside(bot_client, event, proto.card_text, buttons=buttons)
                return

        if any(k in clean_arg for k in ["last", "ласт", "интралипид", "токсич"]):
            proto = ac.get_emergency_protocol("last")
            if proto:
                buttons = [
                    [Button.inline("🚨 Анафилактический шок", data="sos:anaphylaxis")],
                    [Button.inline("⬅️ В меню реанимации", data="sos:resuscitation_menu")]
                ]
                await _safe_send_chairside(bot_client, event, proto.card_text, buttons=buttons)
                return

        if any(k in clean_arg for k in ["коллапс", "обморок", "синкопе", "syncope", "collapse"]):
            proto = ac.get_emergency_protocol("syncope_collapse")
            if proto:
                buttons = [[Button.inline("⬅️ В меню реанимации", data="sos:resuscitation_menu")]]
                await _safe_send_chairside(bot_client, event, proto.card_text, buttons=buttons)
                return

        if any(k in clean_arg for k in ["игл", "перелом", "needle"]):
            proto = ac.get_emergency_protocol("needle_breakage")
            if proto:
                buttons = [[Button.inline("⬅️ В меню реанимации", data="sos:resuscitation_menu")]]
                await _safe_send_chairside(bot_client, event, proto.card_text, buttons=buttons)
                return

        if any(k in clean_arg for k in ["адреналин", "adrenaline", "дифдиагност", "паник", "тахикарди"]):
            proto = ac.get_emergency_protocol("adrenaline_reaction")
            if proto:
                buttons = [[Button.inline("⬅️ В меню реанимации", data="sos:resuscitation_menu")]]
                await _safe_send_chairside(bot_client, event, proto.card_text, buttons=buttons)
                return

        if any(k in clean_arg for k in ["беременн", "pregnancy", "лактац", "триместр", "гв"]):
            proto = ac.get_emergency_protocol("pregnancy_protocol")
            if proto:
                buttons = [[Button.inline("⬅️ В меню реанимации", data="sos:resuscitation_menu")]]
                await _safe_send_chairside(bot_client, event, proto.card_text, buttons=buttons)
                return

        if any(k in clean_arg for k in ["гипогликеми", "hypoglycemia", "сахар", "диабет"]):
            proto = ac.get_emergency_protocol("hypoglycemia")
            if proto:
                buttons = [[Button.inline("⬅️ В меню реанимации", data="sos:resuscitation_menu")]]
                await _safe_send_chairside(bot_client, event, proto.card_text, buttons=buttons)
                return

        if any(k in clean_arg for k in ["криз", "гипертон", "давлен", "hypertension", "hypertensive", "crisis"]):
            proto = ac.get_emergency_protocol("hypertensive_crisis")
            if proto:
                buttons = [[Button.inline("⬅️ В меню реанимации", data="sos:resuscitation_menu")]]
                await _safe_send_chairside(bot_client, event, proto.card_text, buttons=buttons)
                return

    text = (
        "🚨 <b>SOS-Спасение при осложнениях у кресла врача</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "Выберите протокол экстренной помощи:"
    )
    buttons = [
        [
            Button.inline("🚨 Экстренная реанимация (SOS)", data="sos:resuscitation_menu"),
            Button.inline("💔 Обломок инструмента", data="sos:file_matrix")
        ],
        [
            Button.inline("🚨 Гипохлоритовая авария", data="sos:naocl"),
            Button.inline("⚡ Не берет анестезия", data="anes_sos:menu")
        ],
        [
            Button.inline("💊 Фармакотерапия в 1 тап", data="pharma:menu"),
            Button.inline("⬅️ В Chairside меню", data="chairside:hub")
        ]
    ]
    await _safe_send_chairside(bot_client, event, text, buttons=buttons)


async def handle_pharma_command(bot_client, event, arg: str = ""):
    """Команда /pharma [вес/профилактика/аллергия/боль/декса]: расчет дозировок и рецепты."""
    clean_arg = arg.strip().lower()
    import re
    if clean_arg:
        if any(k in clean_arg for k in ["профилактик", "эндокардит", "aha", "клапан"]):
            allergy = any(k in clean_arg for k in ["аллерги", "пенициллин"])
            parsed_w = ac.parse_weight_from_text(clean_arg)
            if parsed_w is not None and 3.0 <= parsed_w <= 300.0:
                w = parsed_w
            else:
                num_match = re.search(r"(?<!\d)\d{1,3}(?:[.,]\d{1,2})?(?!\d)", clean_arg)
                w = float(num_match.group(0).replace(',', '.')) if num_match else 70.0
            is_child = w < 40.0 or any(k in clean_arg for k in ["ребен", "дет"])
            res = calculate_antibiotic(w, is_child=is_child, allergy_penicillin=allergy, is_prophylaxis=True)
            buttons = [
                [Button.inline("💊 Все препараты", data="pharma:menu")],
                [Button.inline("⬅️ В Chairside меню", data="chairside:hub")]
            ]
            await _safe_send_chairside(bot_client, event, res.patient_message_text, buttons=buttons)
            return

        parsed_w = ac.parse_weight_from_text(clean_arg)
        if parsed_w is not None and 3.0 <= parsed_w <= 300.0 and not any(k in clean_arg for k in ["декса", "отек", "боль"]):
            weight = parsed_w
            allergy = any(k in clean_arg for k in ["аллерги", "пенициллин"])
            res = calculate_antibiotic(weight, allergy_penicillin=allergy)
            analg = calculate_analgesia()
            text = f"{res.patient_message_text}\n\n{analg}"
            buttons = [
                [Button.inline("💉 Дексаметазон при flare-up", data="pharma:dexa")],
                [Button.inline("⬅️ В Chairside меню", data="chairside:hub")]
            ]
            await _safe_send_chairside(bot_client, event, text, buttons=buttons)
            return

        if any(k in clean_arg for k in ["аллерги", "пенициллин"]):
            res = calculate_antibiotic(70.0, allergy_penicillin=True)
            text = res.patient_message_text
            buttons = [
                [Button.inline("💊 Все препараты", data="pharma:menu")],
                [Button.inline("⬅️ В Chairside меню", data="chairside:hub")]
            ]
            await _safe_send_chairside(bot_client, event, text, buttons=buttons)
            return

        if any(k in clean_arg for k in ["боль", "нпвп", "обезбол"]):
            text = calculate_analgesia()
            buttons = [
                [Button.inline("💊 Все препараты", data="pharma:menu")],
                [Button.inline("⬅️ В Chairside меню", data="chairside:hub")]
            ]
            await _safe_send_chairside(bot_client, event, text, buttons=buttons)
            return

        if any(k in clean_arg for k in ["декса", "отек", "флер"]):
            text = dexamethasone_emergency_card()
            buttons = [
                [Button.inline("💊 Все препараты", data="pharma:menu")],
                [Button.inline("⬅️ В Chairside меню", data="chairside:hub")]
            ]
            await _safe_send_chairside(bot_client, event, text, buttons=buttons)
            return

    text = (
        "💊 <b>Клиническая фармакотерапия у кресла стоматолога</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "Выберите категорию или укажите вес (например, <code>/pharma 70</code> или <code>/pharma 18</code>):\n\n"
        "• <b>Антибиотики:</b> Амоксиклав, Кларитромицин (при аллергии), суспензии детям\n"
        "• <b>Анальгезия:</b> Золотой стандарт (Ибупрофен + Парацетамол), защита желудка\n"
        "• <b>Дексаметазон:</b> протокол купирования тяжелого эндо-обострения (flare-up)"
    )
    buttons = build_pharma_quick_markup()
    await _safe_send_chairside(bot_client, event, text, buttons=buttons)


async def handle_preserve_command(bot_client, event, arg: str = ""):
    """Команда /preserve: экспресс-консилиум «Спасать или удалять?»."""
    text = (
        "📐 <b>Экспресс-консилиум: Спасать или удалять? (Оценка феррула)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "Интерактивный расчет прогноза сохранения зуба по биомеханическим критериям.\n"
        "Нажимайте на кнопки для изменения клинических параметров:"
    )
    buttons = build_preservation_calc_markup({"ferrule": 2.0, "fracture": False, "bone": 80, "perio": False})
    await _safe_send_chairside(bot_client, event, text, buttons=buttons)


async def handle_fdi_command(bot_client, event, arg: str = ""):
    """Команда /fdi [номер зуба]: интерактивная формула FDI 11–48."""
    clean_arg = arg.strip()
    import re
    if clean_arg:
        num_match = re.search(r"(?<!\d)(1[1-8]|2[1-8]|3[1-8]|4[1-8])(?!\d)", clean_arg)
        if num_match:
            tooth_num = int(num_match.group(0))
            anat = get_tooth_anatomy(tooth_num)
            if anat:
                card_text = format_tooth_card(anat)
                buttons = build_fdi_tooth_actions_markup(tooth_num)
                await _safe_send_chairside(bot_client, event, card_text, buttons=buttons)
                return

    text = (
        "🦷 <b>Интерактивная зубная формула FDI (11–48)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "Выберите квадрант для моментального клинического профиля зуба "
        "(или вызовите напрямую: <code>/fdi 36</code>):"
    )
    buttons = build_fdi_quadrant_selector_markup()
    await _safe_send_chairside(bot_client, event, text, buttons=buttons)


async def handle_aae_command(bot_client, event, arg: str = ""):
    """Команда /aae [номер зуба]: калькулятор сложности AAE."""
    clean_arg = arg.strip()
    raw_tooth = f"Зуб {clean_arg}" if clean_arg else "Кейс"
    tooth_str = _sanitize_aae_tooth_str(raw_tooth, max_bytes=24)
    text = (
        f"📊 <b>Калькулятор эндодонтической сложности AAE ({html.escape(tooth_str)})</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "3-шаговый экспресс-триаж риска осложнений по стандартам American Association of Endodontists.\n\n"
        "<b>ШАГ 1/3: Анатомия каналов и верхушки</b>\n"
        "Оцените рентгенологическую анатомию каналов по прицельному снимку / КЛКТ:"
    )
    buttons = build_aae_markup(step=1, tooth_str=tooth_str)
    await _safe_send_chairside(bot_client, event, text, buttons=buttons)


async def handle_if_chairside_command(bot_client, event, cmd: str) -> bool:
    """
    Проверяет и мгновенно исполняет chairside-команды прямого действия:
    /chairside, /torque, /anes, /fdi, /aae, /sos, /pharma, /preserve.
    """
    if not cmd:
        return False
    clean = cmd.strip()
    if not clean.startswith("/"):
        return False
    parts = clean.split(maxsplit=1)
    first_word = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""
    cmd_name = first_word.split("@")[0]

    if cmd_name == "/chairside":
        await handle_chairside_command(bot_client, event, arg)
        return True
    elif cmd_name in ("/torque", "/торк"):
        await handle_torque_command(bot_client, event, arg)
        return True
    elif cmd_name in ("/anes", "/анестезия"):
        await handle_anes_command(bot_client, event, arg)
        return True
    elif cmd_name in ("/fdi", "/зуб"):
        await handle_fdi_command(bot_client, event, arg)
        return True
    elif cmd_name == "/aae":
        await handle_aae_command(bot_client, event, arg)
        return True
    elif cmd_name == "/обломок":
        await handle_sos_command(bot_client, event, arg)
        return True
    elif cmd_name == "/sos":
        clean_lower = " ".join(arg.strip().lower().split()).strip("!?.,;:")
        if clean_lower and len(clean_lower.split()) <= 2 and clean_lower in _FAST_SOS_EXACT_TRIGGERS:
            await handle_sos_command(bot_client, event, arg)
            return True
        return False
    elif cmd_name in ("/pharma", "/антибиотики", "/нпвп"):
        await handle_pharma_command(bot_client, event, arg)
        return True
    elif cmd_name in ("/irrigation", "/ирригация", "/дезинфекция"):
        card = format_irrigation_protocol_card()
        buttons = [
            [Button.inline("🚨 Гипохлоритовая авария", data="sos:naocl")],
            [Button.inline("⬅️ В Chairside меню", data="chairside:hub")]
        ]
        await _safe_send_chairside(bot_client, event, card, buttons=buttons)
        return True
    elif cmd_name in ("/phonetics", "/фонетика", "/внол", "/vdo"):
        await handle_phonetics_command(bot_client, event, arg)
        return True
    elif cmd_name in ("/emphysema", "/эмфизема"):
        await handle_emphysema_command(bot_client, event, arg)
        return True
    elif cmd_name in ("/oac", "/пазуха", "/соустье", "/sinus"):
        await handle_sinus_command(bot_client, event, arg)
        return True
    elif cmd_name in ("/composite_repair", "/repair", "/починка", "/скол"):
        await handle_composite_repair_command(bot_client, event, arg)
        return True
    elif cmd_name in ("/preserve", "/феррул", "/сохранение"):
        await handle_preserve_command(bot_client, event, arg)
        return True
    elif cmd_name in ("/cement", "/фиксация", "/emax", "/е.макс", "/zirconia", "/цирконий"):
        await handle_cementation_command(bot_client, event, arg)
        return True
    elif cmd_name in ("/prep", "/препарирование", "/vertiprep", "/вертипреп", "/bopt", "/бопт", "/chamfer", "/уступ"):
        await handle_prep_command(bot_client, event, arg)
        return True
    elif cmd_name in ("/implant_torque", "/торк_импланта", "/абатмент", "/мультиюнит"):
        await handle_implant_torque_command(bot_client, event, arg)
        return True
    elif cmd_name in ("/crown_eval", "/оценка_коронки", "/излишки_цемента", "/краевое_прилегание"):
        await handle_post_cement_command(bot_client, event, arg)
        return True
    elif cmd_name in ("/transfer_sos", "/трансфер", "/профилер", "/не_садится", "/костный_профилер"):
        await handle_implant_trouble_command(bot_client, event, arg)
        return True
    elif cmd_name in ("/crown_removal", "/снятие_коронки", "/распил_коронки", "/снять_коронку"):
        await handle_crown_removal_command(bot_client, event, arg)
        return True
    return False


CHAIRSIDE_COMMANDS = frozenset({
    "/chairside",
    "/torque", "/торк",
    "/anes", "/анестезия",
    "/fdi", "/зуб",
    "/aae",
    "/обломок", "/sos",
    "/pharma", "/антибиотики", "/нпвп",
    "/irrigation", "/ирригация", "/дезинфекция",
    "/phonetics", "/фонетика", "/внол", "/vdo",
    "/emphysema", "/эмфизема",
    "/oac", "/пазуха", "/соустье", "/sinus",
    "/composite_repair", "/repair", "/починка", "/скол",
    "/preserve", "/феррул", "/сохранение",
    "/cement", "/фиксация", "/emax", "/е.макс", "/zirconia", "/цирконий",
    "/prep", "/препарирование", "/vertiprep", "/вертипреп", "/bopt", "/бопт", "/chamfer", "/уступ",
    "/implant_torque", "/торк_импланта", "/абатмент", "/мультиюнит",
    "/crown_eval", "/оценка_коронки", "/излишки_цемента", "/краевое_прилегание",
    "/transfer_sos", "/трансфер", "/профилер", "/не_садится", "/костный_профилер",
    "/crown_removal", "/снятие_коронки", "/распил_коронки", "/снять_коронку",
})


# Backwards-compatible aliases
dispatch_chairside_group_command = handle_if_chairside_command
dispatch_chairside_pm_command = handle_if_chairside_command


def is_chairside_command(text: str) -> bool:
    """Проверяет, является ли текст одной из команд chairside-инструментов."""
    if not text:
        return False
    clean = text.strip()
    if not clean.startswith("/"):
        return False
    cmd_name = clean.split(maxsplit=1)[0].lower().split("@")[0]
    return cmd_name in CHAIRSIDE_COMMANDS
