# -*- coding: utf-8 -*-
"""
tests/test_anesthesia_calc.py — Беспощадный Red Team тест клинических калькуляторов
анестезии, токсических пределов и протоколов экстренной реанимации у кресла врача.

Векторы проверки:
1. Клиническая математика и двойные потолки доз:
   - Артикаин 4%: 7 мг/кг (макс 500 мг), педиатрия 5 мг/кг, стоп-фактор <15 кг.
   - Мепивакаин 3%: 4.4 мг/кг (абсолютный максимум 400 мг).
   - Лидокаин 2%: с адреналином 7 мг/кг (макс 500 мг), без адреналина 4.4 мг/кг (макс 300 мг).
   - Бупивакаин 0.5%: 2 мг/кг (макс 90 мг), запрет детям до 12 лет.
2. Кардио-лимиты адреналина:
   - Здоровый: 0.20 мг (~11 карпул 1:100 000).
   - Кардиопатология: СТРОГО 0.04 мг (ровно 2 карпулы 1:100 000 или 4 карпулы 1:200 000).
3. Парсинг и краевые случаи:
   - Запятые («18,5 кг»), слова («двадцать пять кг»), нули, отрицательные числа, вес > 250 кг.
4. Протоколы SOS-реанимации:
   - Анафилактический шок (адреналин 0.3-0.5 мг в бедро), LAST (Интралипид 20%), коллапс, гипогликемия.
5. Интеграция с Chairside Tools и Telethon callbacks.
"""

import asyncio
import os
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import anesthesia_calc as ac
import chairside_tools as ct


class TestClinicalAnesthesiaMath(unittest.TestCase):
    """1. Клиническая математика, токсические дозы и потолки действующих веществ."""

    def test_articaine_adult_normal(self):
        """Взрослый 70 кг: 70 * 7 = 490 мг (< 500 мг), 7 карпул по 68 мг."""
        res = ac.calculate_anesthesia_dose("артикаин 70 кг")
        self.assertTrue(res.is_valid)
        self.assertFalse(res.contraindicated)
        self.assertEqual(res.effective_max_mg, 490.0)
        self.assertFalse(res.hit_mg_ceiling)
        self.assertEqual(res.final_safe_carpules, 7)
        self.assertIn("до 7 карпул", res.html_report)
        self.assertIn("490 мг", res.html_report)

    def test_articaine_adult_ceiling_trigger(self):
        """Взрослый 85 кг: 85 * 7 = 595 мг -> срабатывает потолок 500 мг! Безопасно 7 карпул."""
        res = ac.calculate_anesthesia_dose("артикаин 85 кг")
        self.assertTrue(res.is_valid)
        self.assertEqual(res.effective_max_mg, 500.0)
        self.assertTrue(res.hit_mg_ceiling)
        self.assertEqual(res.final_safe_carpules, 7)
        self.assertIn("Сработал абсолютный потолок 500 мг", res.html_report)

    def test_articaine_extreme_weight(self):
        """Экстремальный вес 250 кг: потолок строго 500 мг, никаких 1750 мг!"""
        res = ac.calculate_anesthesia_dose("артикаин 250 кг")
        self.assertTrue(res.is_valid)
        self.assertEqual(res.effective_max_mg, 500.0)
        self.assertEqual(res.final_safe_carpules, 7)

    def test_articaine_pediatric_allowed(self):
        """Ребенок 20 кг: норма 5 мг/кг -> 100 мг, floor(100/68) = 1 карпула."""
        res = ac.calculate_anesthesia_dose("артикаин ребенку 20 кг")
        self.assertTrue(res.is_valid)
        self.assertTrue(res.is_pediatric)
        self.assertFalse(res.contraindicated)
        self.assertEqual(res.effective_max_mg, 100.0)
        self.assertEqual(res.final_safe_carpules, 1)
        self.assertIn("до 1 карпулы", res.html_report)

    def test_articaine_pediatric_contraindicated_under_15kg(self):
        """Стоп-фактор: артикаин детям до 4 лет (< 15 кг) КАТЕГОРИЧЕСКИ ПРОТИВОПОКАЗАН."""
        res = ac.calculate_anesthesia_dose("артикаин ребенку 12 кг")
        self.assertTrue(res.is_valid)
        self.assertTrue(res.contraindicated)
        self.assertIn("ПРОТИВОПОКАЗАН", res.html_report)
        self.assertIn("Мепивакаин 3%", res.html_report)

    def test_mepivacaine_adult_normal(self):
        """Мепивакаин взрослый 70 кг: 70 * 4.4 = 308 мг, 308/54 = 5.7 -> 5 карпул."""
        res = ac.calculate_anesthesia_dose("мепивакаин 70 кг")
        self.assertTrue(res.is_valid)
        self.assertEqual(res.effective_max_mg, 308.0)
        self.assertEqual(res.final_safe_carpules, 5)
        self.assertIn("до 5 карпул", res.html_report)

    def test_mepivacaine_absolute_ceiling_400mg(self):
        """Мепивакаин взрослый 100 кг: 100 * 4.4 = 440 мг -> потолок строго 400 мг (не 300!) -> 7 карпул."""
        res = ac.calculate_anesthesia_dose("мепивакаин 100 кг")
        self.assertTrue(res.is_valid)
        self.assertEqual(res.effective_max_mg, 400.0)
        self.assertTrue(res.hit_mg_ceiling)
        self.assertEqual(res.final_safe_carpules, 7)
        self.assertIn("Сработал абсолютный потолок 400 мг", res.html_report)

    def test_mepivacaine_pediatric_early_age(self):
        """Мепивакаин ребенок 12 кг: разрешен, доза 12 * 4.4 = 52.8 мг -> 0 целых карпул (менее 1 карпулы)."""
        res = ac.calculate_anesthesia_dose("скандонест ребенку 12 кг")
        self.assertTrue(res.is_valid)
        self.assertFalse(res.contraindicated)
        self.assertAlmostEqual(res.effective_max_mg, 52.8, places=1)
        self.assertEqual(res.final_safe_carpules, 0)

    def test_lidocaine_plain_vs_with_epi(self):
        """Лидокаин чистый: макс 300 мг (4.4 мг/кг). Лидокаин с адреналином: макс 500 мг (7 мг/кг)."""
        res_plain = ac.calculate_anesthesia_dose("чистый лидокаин без адреналина 80 кг")
        self.assertEqual(res_plain.drug.key, "lidocaine_2_plain")
        self.assertEqual(res_plain.effective_max_mg, 300.0)

        res_epi = ac.calculate_anesthesia_dose("лидокаин 2% с адреналином 80 кг")
        self.assertEqual(res_epi.drug.key, "lidocaine_2_epi")
        self.assertEqual(res_epi.effective_max_mg, 500.0)

    def test_bupivacaine_contraindicated_in_children(self):
        """Бупивакаин строго противопоказан детям до 12 лет из-за высокой кардиотоксичности."""
        res = ac.calculate_anesthesia_dose("бупивакаин ребенку 25 кг")
        self.assertTrue(res.is_valid)
        self.assertTrue(res.contraindicated)
        self.assertIn("БУПИВАКАИН (МАРКАИН) ДЕТЯМ ЗАПРЕЩЕН", res.html_report)


class TestEpinephrineCardiacLimits(unittest.TestCase):
    """2. Контроль дозы вазоконстриктора (эпинефрина/адреналина): 0.2 мг vs 0.04 мг."""

    def test_healthy_adult_epinephrine_limit(self):
        """Здоровый взрослый: лимит адреналина 0.2 мг (200 мкг). Артикаин 1:100 000 допускает 7 карпул."""
        res = ac.calculate_anesthesia_dose("артикаин 70 кг")
        self.assertFalse(res.is_cardiac)
        self.assertEqual(res.epinephrine_limit_mg, 0.20)
        self.assertFalse(res.hit_epinephrine_ceiling)
        self.assertEqual(res.final_safe_carpules, 7)

    def test_cardiac_patient_strict_two_carpules_limit_100(self):
        """Кардиопатология: лимит эпинефрина 0.04 мг -> 1:100 000 (0.017 мг/карп) -> СТРОГО 2 КАРПУЛЫ!"""
        res = ac.calculate_anesthesia_dose("артикаин кардиопациент с аритмией 70 кг")
        self.assertTrue(res.is_cardiac)
        self.assertEqual(res.epinephrine_limit_mg, 0.04)
        self.assertTrue(res.hit_epinephrine_ceiling)
        self.assertEqual(res.final_safe_carpules, 2)
        self.assertIn("СТРОГО НЕ БОЛЕЕ 2 КАРПУЛ", res.html_report)
        self.assertIn("КАРДИОПАТОЛОГИЯ", res.html_report)

    def test_cardiac_patient_four_carpules_limit_200(self):
        """Кардиопатология: при 1:200 000 (0.0085 мг/карп) -> СТРОГО 4 КАРПУЛЫ!"""
        res = ac.calculate_anesthesia_dose("артикаин 1:200000 гипертоник давление 70 кг")
        self.assertTrue(res.is_cardiac)
        self.assertEqual(res.epinephrine_limit_mg, 0.04)
        self.assertTrue(res.hit_epinephrine_ceiling)
        self.assertEqual(res.final_safe_carpules, 4)
        self.assertIn("СТРОГО НЕ БОЛЕЕ 4 КАРПУЛ", res.html_report)


class TestInputParsingRobustness(unittest.TestCase):
    """3. Парсинг входных данных, опечаток, запятых и числительных."""

    def test_comma_in_weight(self):
        """Запятая в весе: «18,5 кг», «72,4»."""
        w1 = ac.parse_weight_from_text("артикаин 18,5 кг")
        self.assertEqual(w1, 18.5)
        w2 = ac.parse_weight_from_text("пациент весом 72,4 килограмма")
        self.assertEqual(w2, 72.4)

    def test_words_as_numbers(self):
        """Числительные словами: «двадцать кг», «семьдесят пять килограмм»."""
        w1 = ac.parse_weight_from_text("скандонест двадцать кг")
        self.assertEqual(w1, 20.0)
        w2 = ac.parse_weight_from_text("ультракаин семьдесят пять килограмм")
        self.assertEqual(w2, 75.0)
        w3 = ac.parse_weight_from_text("дозировка на сто двадцать кг")
        self.assertEqual(w3, 120.0)

    def test_zero_and_negative_weight_rejected(self):
        """Нулевой и отрицательный вес бракуются без исключений и деления на 0."""
        for bad in ("артикаин 0 кг", "артикаин -15 кг", "-50", "-70", "-5", 0, -1):
            r = ac.calculate_anesthesia_dose(bad)
            self.assertFalse(r.is_valid)
            self.assertIn("строго положительным", r.error_message)

    def test_extreme_valid_weight_parsing(self):
        res280 = ac.calculate_anesthesia_dose("280")
        self.assertTrue(res280.is_valid)
        self.assertEqual(res280.weight_kg, 280.0)

    def test_cardiac_conduction_and_pacemaker_detection(self):
        self.assertTrue(ac.detect_cardiac_risk("максимальная доза мепивакаина если у пациента АВ-блокада 2 степени"))
        self.assertTrue(ac.detect_cardiac_risk("пациент с электрокардиостимулятором"))

    def test_below_minimum_weight_rejected(self):
        """Вес < 3 кг не разрешен в амбулаторной стоматологии."""
        r_tiny = ac.calculate_anesthesia_dose("артикаин 2 кг")
        self.assertFalse(r_tiny.is_valid)
        self.assertIn("недопустима для амбулаторной", r_tiny.error_message)

    def test_above_maximum_weight_rejected(self):
        """Вес > 300 кг бракуется как нереалистичный."""
        r_huge = ac.calculate_anesthesia_dose("артикаин 350 кг")
        self.assertFalse(r_huge.is_valid)
        self.assertIn("нереалистичный вес", r_huge.error_message)

    def test_blood_pressure_not_mistaken_for_weight(self):
        """АД (140/90) не должно извлекаться как вес 140 кг, но должно включать кардиостатус."""
        p = ac.parse_clinical_query_params("пациентка с давлением 140/90 ультракаин")
        self.assertIsNone(p["weight"])
        self.assertTrue(p["is_cardiac"])

    def test_tooth_number_not_mistaken_for_weight(self):
        """Номер зуба (36 зуба, 46 зуб) не должен извлекаться как масса тела."""
        p1 = ac.parse_clinical_query_params("эндодонтия 36 зуба 3 канала ультракаин")
        self.assertIsNone(p1["weight"])
        p2 = ac.parse_clinical_query_params("удаление 46 зуба артикаин")
        self.assertIsNone(p2["weight"])

    def test_pediatric_age_nelson_formula(self):
        """Без явного веса формула Нельсона НЕ подставляется в расчёт карпул/мг (только справочный ориентир)."""
        parsed = ac.parse_clinical_query_params("девочка 7 лет ультракаин")
        self.assertIsNone(parsed["weight"])
        self.assertFalse(parsed["is_weight_estimated"])
        self.assertEqual(parsed["estimated_weight_ref"], 22.0)

        res = ac.calculate_anesthesia_dose("девочка 7 лет ультракаин")
        self.assertFalse(res.is_valid)
        self.assertTrue(res.is_pediatric)
        self.assertEqual(res.weight_kg, 0.0)
        self.assertEqual(res.final_safe_carpules, 0)
        self.assertEqual(res.effective_max_mg, 0.0)
        self.assertFalse(res.is_weight_estimated)
        self.assertEqual(res.estimated_age_years, 7.0)
        self.assertIn("точный вес", res.error_message)
        self.assertIn("22 кг", res.error_message)
        self.assertIn("НЕ используется", res.error_message)

    def test_pediatric_4yo_no_weight_no_silent_16kg(self):
        """4 года без веса: НЕ подставлять 16 кг и НЕ выдавать 1 карп. артикаина."""
        parsed = ac.parse_clinical_query_params("артикаин ребенку 4 года")
        self.assertIsNone(parsed["weight"])
        self.assertEqual(parsed["age"], 4.0)
        self.assertEqual(parsed["estimated_weight_ref"], 16.0)

        res = ac.calculate_anesthesia_dose("артикаин ребенку 4 года")
        self.assertFalse(res.is_valid)
        self.assertTrue(res.is_pediatric)
        self.assertEqual(res.final_safe_carpules, 0)
        self.assertEqual(res.effective_max_mg, 0.0)
        self.assertIn("точный вес", res.error_message)
        self.assertIn("15 кг", res.error_message)

    def test_pediatric_4yo_12kg_contraindicated(self):
        """4 года, 12 кг: артикаин строго противопоказан (< 15 кг), 0 карпул."""
        res = ac.calculate_anesthesia_dose("артикаин ребенку 4 года 12 кг")
        self.assertTrue(res.is_valid)
        self.assertTrue(res.contraindicated)
        self.assertTrue(res.is_pediatric)
        self.assertEqual(res.weight_kg, 12.0)
        self.assertEqual(res.final_safe_carpules, 0)
        self.assertIn("ПРОТИВОПОКАЗАН", res.html_report)
        self.assertIn("Мепивакаин 3%", res.html_report)

    def test_pediatric_4yo_18kg_allowed_one_carpule(self):
        """4 года, 18 кг: артикаин 18 * 5 = 90 мг -> строго 1 карпула."""
        res = ac.calculate_anesthesia_dose("артикаин ребенку 4 года 18 кг")
        self.assertTrue(res.is_valid)
        self.assertFalse(res.contraindicated)
        self.assertTrue(res.is_pediatric)
        self.assertEqual(res.weight_kg, 18.0)
        self.assertEqual(res.effective_max_mg, 90.0)
        self.assertEqual(res.final_safe_carpules, 1)
        self.assertIn("до 1 карпулы", res.html_report)

    def test_pediatric_3yo_14kg_and_16kg_explicit_age_contraindicated(self):
        """< 4 лет противопоказание артикаина проверяется явно по age < 4.0, даже при весе >= 15 кг."""
        r12 = ac.calculate_anesthesia_dose("артикаин ребенку 3 года 12 кг")
        self.assertTrue(r12.is_valid)
        self.assertTrue(r12.contraindicated)
        self.assertEqual(r12.final_safe_carpules, 0)
        self.assertIn("превышает допустимый предел", r12.html_report)

        r14 = ac.calculate_anesthesia_dose("артикаин ребенку 3 года 14 кг")
        self.assertTrue(r14.is_valid)
        self.assertTrue(r14.contraindicated)
        self.assertEqual(r14.final_safe_carpules, 0)
        self.assertIn("независимо от расчётной дозы", r14.html_report)
        self.assertNotIn("превышает допустимый предел", r14.html_report)

        r16 = ac.calculate_anesthesia_dose("артикаин ребенку 3 года 16 кг")
        self.assertTrue(r16.is_valid)
        self.assertTrue(r16.contraindicated)
        self.assertEqual(r16.final_safe_carpules, 0)
        self.assertIn("независимо от расчётной дозы", r16.html_report)
        self.assertNotIn("превышает допустимый предел", r16.html_report)

    def test_pediatric_3_5yo_decimal_age_parsed_and_blocked(self):
        """Дробный возраст 3.5 года не превращается в 5 лет и 3 кг."""
        parsed = ac.parse_clinical_query_params("артикаин ребенку 3.5 года")
        self.assertEqual(parsed["age"], 3.5)
        self.assertIsNone(parsed["weight"])
        r = ac.calculate_anesthesia_dose("артикаин ребенку 3.5 года")
        self.assertTrue(r.contraindicated)
        self.assertEqual(r.final_safe_carpules, 0)

    def test_pediatric_3yo_no_weight_contraindicated_and_asks_weight(self):
        """3 года без веса: артикаин противопоказан И запрашивается точный вес (без расчёта по Нельсону)."""
        res = ac.calculate_anesthesia_dose("артикаин ребенку 3 года")
        self.assertTrue(res.is_valid)
        self.assertTrue(res.contraindicated)
        self.assertTrue(res.is_pediatric)
        self.assertEqual(res.weight_kg, 0.0)
        self.assertEqual(res.final_safe_carpules, 0)
        self.assertIn("ПРОТИВОПОКАЗАН", res.html_report)
        self.assertIn("без точного веса", res.html_report)

    def test_adult_35yo_70kg_unchanged(self):
        """Взрослый 35 лет 70 кг: 490 мг, 7 карпул."""
        res = ac.calculate_anesthesia_dose("артикаин 35 лет 70 кг")
        self.assertTrue(res.is_valid)
        self.assertFalse(res.is_pediatric)
        self.assertFalse(res.contraindicated)
        self.assertEqual(res.effective_max_mg, 490.0)
        self.assertEqual(res.final_safe_carpules, 7)

    def test_quick_card_is_weight_estimated_warning_preserved(self):
        """Предупреждение о расчётном весе не теряется в calculate_anesthesia_quick_card."""
        card_est = ac.calculate_anesthesia_quick_card(18.0, is_weight_estimated=True)
        self.assertIn("ориентировочно", card_est)
        self.assertIn("обязательно взвесьте", card_est)
        card_contra_est = ac.calculate_anesthesia_quick_card(12.0, is_weight_estimated=True)
        self.assertIn("ориентировочно", card_contra_est)
        self.assertIn("ПРОТИВОПОКАЗАН", card_contra_est)
        card_bad = ac.calculate_anesthesia_quick_card(-5.0)
        self.assertIn("строго положительным", card_bad)

    def test_pregnancy_guidance_alert(self):
        """Беременность детектируется и выводит протокол безопасности FDA B/C."""
        res = ac.calculate_anesthesia_dose("беременная 2 триместр вес 65 кг артикаин")
        self.assertTrue(res.is_valid)
        self.assertTrue(res.is_pregnant)
        self.assertIn("БЕРЕМЕННОСТЬ", res.html_report)
        self.assertIn("FDA B", res.html_report)


class TestChairsideEmergencyProtocols(unittest.TestCase):
    """4. Протоколы неотложной помощи и реанимации (SOS Resuscitation)."""

    def test_anaphylaxis_protocol_ebm(self):
        """Анафилаксия: адреналин 0.3-0.5 мг в бедро, положение Тренделенбурга, кислород."""
        proto = ac.get_emergency_protocol("anaphylaxis")
        self.assertIsNotNone(proto)
        self.assertIn("0.3 – 0.5 мл", proto.card_text)
        self.assertIn("среднюю треть переднебоковой поверхности бедра", proto.card_text)
        self.assertIn("КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО", proto.card_text)
        self.assertIn("Сажать пациента", proto.card_text)

    def test_last_protocol_intralipid_rescue(self):
        """LAST: Интралипид 20% болюс 1.5 мл/кг, инфузия 0.25 мл/кг/мин; запрет лидокаина/вазопрессина/БКК, НЕ амиодарона."""
        proto = ac.get_emergency_protocol("last")
        self.assertIsNotNone(proto)
        self.assertIn("1.5 мл/кг", proto.card_text)
        self.assertIn("0.25 мл/кг/мин", proto.card_text)
        self.assertIn("Лидокаин", proto.card_text)
        self.assertIn("вазопрессин", proto.card_text.lower())
        self.assertIn("блокаторы кальциевых каналов", proto.card_text.lower())
        banned_part = proto.card_text.split("СТРОГО ЗАПРЕЩЕНЫ:")[1].split("(")[0].lower()
        self.assertNotIn("амиодарон", banned_part)
        self.assertIn("предпочтителен амиодарон", proto.card_text.lower())

    def test_syncope_ammonia_laryngospasm_and_emphysema_anaerobes(self):
        """Обморок предупреждает о ларингоспазме от нашатыря; эмфизема перекрывает анаэробы клиндамицином."""
        sync = ac.get_emergency_protocol("syncope_collapse")
        self.assertIn("ларингоспазм", sync.card_text.lower())
        emph = ac.get_emergency_protocol("subcutaneous_emphysema")
        self.assertIn("клиндамицин 300 мг", emph.card_text.lower())
        self.assertIn("анаэробов", emph.card_text.lower())
        self.assertIn("300 мг", ac.DRUG_CATALOG["mepivacaine_3"].clinical_notes)
        self.assertIn("400 мг", ac.DRUG_CATALOG["mepivacaine_3"].clinical_notes)
        self.assertIn("консервативный", ac.DRUG_CATALOG["lidocaine_2_epi"].clinical_notes.lower())

    def test_cumulative_pediatric_refusals(self):
        """Кумулятивный расчет блокирует articaine_* <15 кг/<4 лет и bupivacaine_05 <40 кг/<12 лет."""
        r_art_w = ac.calculate_cumulative_remaining_dose(12.0, {"mepivacaine_3": 0.5}, "articaine_100")
        self.assertIn("ПРОТИВОПОКАЗАН", r_art_w)
        self.assertIn("0 карпул", r_art_w)

        r_art_age = ac.calculate_cumulative_remaining_dose(16.0, {}, "articaine_200", age_years=3.0)
        self.assertIn("ПРОТИВОПОКАЗАН", r_art_age)
        self.assertIn("0 карпул", r_art_age)

        r_bupi_w = ac.calculate_cumulative_remaining_dose(30.0, {}, "bupivacaine_05")
        self.assertIn("ПРОТИВОПОКАЗАН", r_bupi_w)
        self.assertIn("0 карпул", r_bupi_w)

        r_bupi_age = ac.calculate_cumulative_remaining_dose(45.0, {}, "bupivacaine_05", age_years=10.0)
        self.assertIn("ПРОТИВОПОКАЗАН", r_bupi_age)
        self.assertIn("0 карпул", r_bupi_age)

    def test_parser_regression_fixes(self):
        """Фиксы парсера: голый вес после препарата, диапазон веса 70-75 кг, отрицание криза, 100 лет, '3 года назад'."""
        self.assertEqual(ac.parse_weight_from_text("артикаин 12"), 12.0)
        self.assertEqual(ac.parse_weight_from_text("мепивакаин 65"), 65.0)
        self.assertEqual(ac.parse_weight_from_text("лидокаин 75"), 75.0)
        self.assertIsNone(ac.parse_weight_from_text("артикаин на 36"))

        p_range = ac.parse_clinical_query_params("вес 70-75 кг артикаин")
        self.assertEqual(p_range["weight"], 70.0)
        self.assertFalse(p_range["is_cardiac"])
        self.assertFalse(p_range["is_hypertensive_crisis"])

        p_neg = ac.parse_clinical_query_params("криза не было, вес 70 кг")
        self.assertFalse(p_neg["is_hypertensive_crisis"])
        self.assertEqual(p_neg["weight"], 70.0)

        p_100 = ac.parse_clinical_query_params("пациент 100 лет артикаин")
        self.assertEqual(p_100["age"], 100.0)
        self.assertIsNone(p_100["weight"])

        p_past = ac.parse_clinical_query_params("3 года назад лечил сердце, вес 70 кг")
        self.assertIsNone(p_past["age"])
        self.assertEqual(p_past["weight"], 70.0)
        self.assertTrue(p_past["is_cardiac"])
        self.assertFalse(ac.detect_pediatric_context("3 года назад лечил сердце, вес 70 кг", 70.0))
        r_past = ac.calculate_anesthesia_dose("3 года назад лечил сердце, вес 70 кг")
        self.assertFalse(r_past.is_pediatric)
        self.assertFalse(r_past.contraindicated)

    def test_syncope_collapse_protocol(self):
        """Обморок: Тренделенбург, нашатырь на 5 см, кислород."""
        proto = ac.get_emergency_protocol("syncope_collapse")
        self.assertIsNotNone(proto)
        self.assertIn("Тренделенбурга", proto.card_text)
        self.assertIn("нашатырного спирта", proto.card_text)

    def test_hypoglycemia_protocol(self):
        """Гипогликемия: в сознании 15-20 г углеводов, без сознания 40% глюкоза 40-60 мл в/в."""
        proto = ac.get_emergency_protocol("hypoglycemia")
        self.assertIsNotNone(proto)
        self.assertIn("15–20 г быстрых углеводов", proto.card_text)
        self.assertIn("40% глюкозу 40–60 мл", proto.card_text)
        self.assertIn("В РОТ НИЧЕГО НЕ ЛИТЬ", proto.card_text)

    def test_hypertensive_crisis_protocol(self):
        """Гипертонический криз: полусидя, моксонидин 0.2 мг / каптоприл 25 мг под язык."""
        proto = ac.get_emergency_protocol("hypertensive_crisis")
        self.assertIsNotNone(proto)
        self.assertIn("Полусидячее положение", proto.card_text)
        self.assertIn("Моксонидин 0.2 мг", proto.card_text)

    def test_needle_breakage_protocol(self):
        """Перелом иглы: фиксация открытого рта, запрет слепых разрезов, 3D КЛКТ и ЧЛХ."""
        proto = ac.get_emergency_protocol("needle")
        self.assertIsNotNone(proto)
        self.assertIn("НЕ ДАВАТЬ ЗАКРЫВАТЬ РОТ", proto.card_text)
        self.assertIn("3D КЛКТ", proto.card_text)
        self.assertIn("ЧЛХ", proto.card_text)

    def test_adrenaline_vs_allergy_differential(self):
        """Дифдиагностика адреналиновой реакции: АД повышено, дыхание свободное, адреналин НЕ колоть."""
        proto = ac.get_emergency_protocol("adrenaline")
        self.assertIsNotNone(proto)
        self.assertIn("Адреналиновая реакция vs Анафилаксия", proto.card_text)
        self.assertIn("Адреналин НЕ КОЛОТЬ", proto.card_text)

    def test_pregnancy_emergency_protocol(self):
        """Протокол при беременности: Лидокаин FDA B, поворот на левый бок, запрет НПВП в III триместре."""
        proto = ac.get_emergency_protocol("pregnancy")
        self.assertIsNotNone(proto)
        self.assertIn("FDA B", proto.card_text)
        self.assertIn("левый бок", proto.card_text)
        self.assertIn("Мепивакаин (Скандонест)", proto.card_text)
        self.assertIn("НЕ РЕКОМЕНДОВАН", proto.card_text)


class TestChairsideToolsIntegration(unittest.TestCase):
    """5. Интеграция с Chairside Tools, разметками и командами бота."""

    def test_resuscitation_markup_generation(self):
        """Разметка кнопок реанимации содержит все ключевые протоколы."""
        markup = ct.build_resuscitation_sos_markup()
        self.assertGreaterEqual(len(markup), 4)
        all_data = [btn.data.decode("utf-8") if isinstance(btn.data, bytes) else btn.data for row in markup for btn in row]
        self.assertIn("sos:anaphylaxis", all_data)
        self.assertIn("sos:last", all_data)
        self.assertIn("sos:collapse", all_data)
        self.assertIn("sos:hypoglycemia", all_data)
        self.assertIn("sos:hypertension", all_data)

    def test_quick_card_function(self):
        """Функция calculate_anesthesia_carpules использует новый сводный расчет."""
        card = ct.calculate_anesthesia_carpules(70.0)
        self.assertIn("4% Артикаин", card)
        self.assertIn("3% Мепивакаин", card)
        self.assertIn("2% Лидокаин", card)
        self.assertIn("0.04 мг", card)

    def test_dispatch_resuscitation_callbacks(self):
        """Диспетчер колбэков перехватывает и отображает протоколы реанимации."""
        async def _test():
            bot = MagicMock()
            event = MagicMock()
            event.chat_id = -10012345
            event.edit = AsyncMock()
            event.answer = AsyncMock()

            # sos:anaphylaxis
            ok_ana = await ct.dispatch_chairside_callback(bot, event, "sos:anaphylaxis")
            self.assertTrue(ok_ana)
            self.assertTrue(event.edit.called)

            # sos:last
            event.edit.reset_mock()
            ok_last = await ct.dispatch_chairside_callback(bot, event, "sos:last")
            self.assertTrue(ok_last)
            self.assertTrue(event.edit.called)

            # sos:resuscitation_menu
            event.edit.reset_mock()
            ok_menu = await ct.dispatch_chairside_callback(bot, event, "sos:resuscitation_menu")
            self.assertTrue(ok_menu)
            self.assertTrue(event.edit.called)

            # sos:needle
            event.edit.reset_mock()
            ok_needle = await ct.dispatch_chairside_callback(bot, event, "sos:needle")
            self.assertTrue(ok_needle)
            self.assertTrue(event.edit.called)

            # sos:adrenaline
            event.edit.reset_mock()
            ok_adr = await ct.dispatch_chairside_callback(bot, event, "sos:adrenaline")
            self.assertTrue(ok_adr)
            self.assertTrue(event.edit.called)

            # sos:pregnancy
            event.edit.reset_mock()
            ok_preg = await ct.dispatch_chairside_callback(bot, event, "sos:pregnancy")
            self.assertTrue(ok_preg)
            self.assertTrue(event.edit.called)

        asyncio.run(_test())

    def test_cumulative_remaining_dose_calculation(self):
        """Кумулятивный расчет при комбинировании: 2 карпулы артикаина оставляют ~222 мг мепивакаина (4 карп)."""
        res = ac.calculate_cumulative_remaining_dose(70.0, {"articaine_100": 2.0}, "mepivacaine_3")
        self.assertIn("Кумулятивный расчет", res)
        self.assertIn("до 4 карпул", res)

    def test_handle_anes_command_pediatric_and_uk_cases(self):
        """Проверка /anes через handle_anes_command: 4 года без веса, 4г 12кг, 4г 18кг, 3г 14кг, 3г без веса, 35л 70кг, UK."""
        import intent_router

        async def _call_anes(arg: str) -> str:
            bot = MagicMock()
            bot.send_message = AsyncMock()
            event = MagicMock()
            event.chat_id = 123456
            event.reply = AsyncMock()
            await ct.handle_anes_command(bot, event, arg)
            if bot.send_message.called:
                ca = bot.send_message.call_args
                return ca.kwargs.get("message") or (ca.args[1] if len(ca.args) > 1 else "")
            if event.reply.called:
                ca = event.reply.call_args
                return ca.kwargs.get("message") or (ca.args[0] if ca.args else "")
            return ""

        async def _run():
            # 4 года без веса -> отказ, просит точный вес, никаких 16 кг в карпулах
            t_4_now = await _call_anes("4 года")
            self.assertIn("точный вес", t_4_now.lower())
            self.assertNotIn("1 карп", t_4_now.lower())

            t_4_art_now = await _call_anes("артикаин 4 года")
            self.assertIn("точный вес", t_4_art_now.lower())
            self.assertNotIn("1 карпул", t_4_art_now.lower())

            # 4 года 12 кг -> противопоказано, 0 карп.
            t_4_12 = await _call_anes("артикаин 4 года 12 кг")
            self.assertIn("противопоказан", t_4_12.lower())
            self.assertIn("0", t_4_12)

            # 4 года 18 кг -> 90 мг, 1 карпула
            t_4_18 = await _call_anes("артикаин 4 года 18 кг")
            self.assertIn("90 мг", t_4_18)
            self.assertIn("1 карпул", t_4_18.lower())

            # 3 года 14 кг -> противопоказано, 0 карп.
            t_3_14 = await _call_anes("артикаин 3 года 14 кг")
            self.assertIn("противопоказан", t_3_14.lower())
            self.assertIn("0", t_3_14)

            # 3 года без веса -> противопоказано И просит вес
            t_3_now = await _call_anes("артикаин 3 года")
            self.assertIn("противопоказан", t_3_now.lower())
            self.assertIn("вес", t_3_now.lower())

            # Взрослый 35 лет 70 кг -> 490 мг, 7 карп.
            t_35_70 = await _call_anes("35 лет 70 кг")
            self.assertIn("490 мг", t_35_70)
            self.assertIn("7 карп", t_35_70.lower())

            # UK /anes артикаїн 18 кг -> 90 мг, 1 карпула
            t_uk_18 = await _call_anes("артикаїн 18 кг")
            self.assertIn("90 мг", t_uk_18)
            self.assertIn("1 карпул", t_uk_18.lower())

            # intent_router parity: 4 года без веса не подставляет 16 кг; 3 года без веса показывает противопоказание
            ir_4 = intent_router.calculate_anesthesia_instant("артикаин ребенку 4 года")
            self.assertIsNotNone(ir_4)
            self.assertIn("точный вес", ir_4.lower())
            self.assertNotIn("1 карпул", ir_4.lower())

            ir_3 = intent_router.calculate_anesthesia_instant("артикаин ребенку 3 года")
            self.assertIsNotNone(ir_3)
            self.assertIn("противопоказан", ir_3.lower())

            ir_uk = intent_router.calculate_anesthesia_instant("артикаїн 18 кг")
            self.assertIsNotNone(ir_uk)
            self.assertIn("90 мг", ir_uk)

        asyncio.run(_run())

    def test_neodent_gm_official_ifu_torques(self):
        """Официальный IFU Neodent GM: прямой MUA 32, угловой 17°/30° 20, винт MUA 10, Ti-Base 20 Н·см."""
        spec = ct.get_implant_torque("neodent")
        self.assertIsNotNone(spec)
        self.assertIn("32 Н·см", spec.permanent_abutment_torque)
        self.assertIn("Ti-Base", spec.permanent_abutment_torque)
        self.assertIn("20 Н·см", spec.permanent_abutment_torque)
        self.assertIn("17°/30°", spec.multiunit_torque)
        self.assertIn("20 Н·см", spec.multiunit_torque)
        self.assertIn("10 Н·см", spec.prosthetic_screw_torque)
        self.assertNotIn("15 Н·см", spec.prosthetic_screw_torque)
        self.assertIn("20 Н·см", spec.mis_snippet)
        self.assertIn("Ti-Base", spec.mis_snippet)
        self.assertIn("10 Н·см", spec.mis_snippet)
        self.assertIn("ЗАПРЕЩЕНО затягивать винты Neodent GM шестигранником", spec.warning_and_pearl)

        markup = ct.build_implant_torque_menu_markup()
        btn_texts = [
            btn.text for row in markup for btn in row
            if (btn.data.decode("utf-8") if isinstance(btn.data, bytes) else btn.data) == "torque_imp:neodent"
        ]
        self.assertEqual(len(btn_texts), 1)
        self.assertIn("MUA 32", btn_texts[0])
        self.assertIn("Ti-Base 20", btn_texts[0])


if __name__ == "__main__":
    unittest.main()
