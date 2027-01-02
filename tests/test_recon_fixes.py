import os
import sys
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import unittest
from datetime import datetime, timezone
import assistant

class TestReconFixes(unittest.TestCase):
    def test_parse_db_date_strips_tzinfo(self):
        # 1. Plain naive string
        d1 = assistant._parse_db_date("2026-09-10 19:20:35")
        self.assertIsNone(d1.tzinfo)

        # 2. Offset-aware datetime (e.g. from Telethon API)
        aware_dt = datetime(2026, 9, 10, 19, 20, 35, tzinfo=timezone.utc)
        d2 = assistant._parse_db_date(aware_dt)
        self.assertIsNone(d2.tzinfo)

        # 3. ISO string with timezone
        iso_str = "2026-09-10T19:20:35+00:00"
        d3 = assistant._parse_db_date(iso_str)
        self.assertIsNone(d3.tzinfo)

        # 4. Sorting mixed naive and aware dates must never crash
        rows = [
            (100, None, 1, "DocA", "Msg1", aware_dt),
            (101, None, 2, "DocB", "Msg2", "2026-09-10 19:21:00"),
            (102, None, 3, "DocC", "Msg3", datetime(2026, 9, 10, 19, 19, 0))
        ]
        # This was crashing with TypeError: can't compare offset-naive and offset-aware datetimes
        sorted_rows = sorted(rows, key=lambda r: (assistant._parse_db_date(r[5]), r[0]))
        self.assertEqual([r[0] for r in sorted_rows], [102, 100, 101])

    def test_explicit_non_dental_postcard_detection(self):
        # Without _EXPLICIT_NON_DENTAL_MEDIA_RE prose regex, non-dental classification relies on
        # structured Vision JSON modality (or Decisions API in async media handler).
        self.assertFalse(hasattr(assistant, "_EXPLICIT_NON_DENTAL_MEDIA_RE"))
        postcard_with_meta = (
            '[МЕТАДАННЫЕ] {"modality": "NON_DENTAL"}\n'
            "Поздравительная открытка от клиники «Forest Hills Dental»."
        )
        self.assertTrue(assistant.is_explicitly_non_dental_media(postcard_with_meta))

        # Clinical prosthetic / orthodontic face portraits must NOT trigger false non-dental rejection
        self.assertFalse(assistant.is_explicitly_non_dental_media("Накладной протез верхней челюсти на модели."))
        self.assertFalse(assistant.is_explicitly_non_dental_media("Портрет улыбки пациента для ортодонтического планирования."))
        self.assertFalse(assistant.is_explicitly_non_dental_media("Фотография лица в анфас и профиль."))

        # Real clinical photo
        clinical_desc = (
            "На прицельной рентгенограмме зуба 3.6 визуализируется очаг деструкции костной ткани "
            "в области бифуркации и верхушки медиального корня с нечеткими контурами."
        )
        self.assertFalse(assistant.is_explicitly_non_dental_media(clinical_desc))

    def test_strip_vision_negations_removes_non_diff_sentence(self):
        desc = (
            "Праздничный стол и яблоки. "
            "Медицинские или анатомические структуры зубочелюстной системы визуально не дифференцируются. "
            "Вверху виден логотип."
        )
        cleaned = assistant.strip_vision_negations(desc)
        self.assertNotIn("не дифференцируются", cleaned)
        self.assertIn("Праздничный стол", cleaned)

    def test_non_dental_media_respects_metadata_cad_and_clinical_absence(self):
        self.assertFalse(assistant.is_explicitly_non_dental_media("Зуб 46 отсутствует, планируем имплантацию"))
        self.assertFalse(assistant.is_explicitly_non_dental_media("Костная ткань отсутствует в зоне 46"))
        self.assertFalse(assistant.is_explicitly_non_dental_media("Скриншот интерфейса Exocad с моделью 11-21"))
        self.assertFalse(
            assistant.is_explicitly_non_dental_media('[МЕТАДАННЫЕ] {"modality": "PERIAPICAL_XRAY"}\nОткрытка')
        )
        self.assertTrue(
            assistant.is_explicitly_non_dental_media('[МЕТАДАННЫЕ] {"modality": "NON_DENTAL"}\nЗуб 46 на снимке')
        )
        self.assertFalse(assistant.is_explicitly_non_dental_media("Зубы на изображении отсутствуют."))
        self.assertTrue(assistant.is_explicitly_non_dental_media("Скриншот интерфейса переписки Telegram."))
        self.assertTrue(assistant.is_explicitly_non_dental_media("Мем про Exocad."))

    def test_strip_vision_negations_preserves_positive_clause_and_drops_exclusion(self):
        mixed = "Дентикль отсутствует, у апекса зуба 46 очаг разрежения 3 мм."
        cleaned_mixed = assistant.strip_vision_negations(mixed)
        self.assertNotIn("Дентикль", cleaned_mixed)
        self.assertIn("очаг разрежения 3 мм", cleaned_mixed)

        exclusion = "Медицинские структуры не дифференцируются, за исключением стилизованного зуба в логотипе."
        self.assertEqual(assistant.strip_vision_negations(exclusion), "")

if __name__ == "__main__":
    unittest.main(verbosity=2)
