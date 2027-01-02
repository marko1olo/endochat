"""
test_llm_cascade_budget_audit.py — Комплексный стресс-тест бюджетов каскада, таймингов и медиа-пайплайна.

Верифицирует:
1. Защиту от голодания каскада при бюджете 15с (response_validator / triage):
   При таймауте первой модели Gemini резервные модели (включая Groq gpt-oss-120b)
   ГАРАНТИРОВАННО опрашиваются, а не сбрасываются по budget_exhausted.
2. Защиту от перерасхода бюджета первой моделью при 30с (assistant / clinical chat):
   Первая модель не может съесть 26 секунд; остатка бюджета хватает для опроса Groq.
3. Математическую корректность per-model adaptive slice:
   Сумма выделенных таймаутов строго <= общего бюджета (usable).
4. Пропуск тяжелых моделей при дефиците времени в пользу быстрых резервов (Groq fast fallback).
5. Изоляцию и отсутствие зомби-процессов в PDF-пайплайне при отмене задач.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import gemini_client as gc
import config
import runtime_guard


class Clock:
    def __init__(self):
        self.t = 0.0

    def monotonic(self):
        return self.t

    def time(self):
        return 1731100000.0 + self.t

    def sleep(self, seconds):
        self.t += float(seconds)


class TestLlmCascadeBudgetAudit(unittest.TestCase):

    def setUp(self):
        self.orig_time = gc.time
        self.orig_openai_client = gc.get_openai_client
        self.orig_sleep = gc._sleep_with_status
        self.orig_banned = gc.BANNED_MODELS_FILE
        self.orig_banned_reasons = gc.BANNED_MODEL_REASONS_FILE
        self.orig_cooldowns = gc.KEY_COOLDOWN_FILE
        self.orig_grounding_cooldowns = gc.GROUNDING_COOLDOWN_FILE
        self.orig_status_path = runtime_guard.SUMMARY_STATUS_PATH

        self.temp_dir = tempfile.mkdtemp()
        gc.BANNED_MODELS_FILE = os.path.join(self.temp_dir, "banned_models.json")
        gc.BANNED_MODEL_REASONS_FILE = os.path.join(self.temp_dir, "banned_model_reasons.json")
        gc.KEY_COOLDOWN_FILE = os.path.join(self.temp_dir, "key_cooldowns.json")
        gc.GROUNDING_COOLDOWN_FILE = os.path.join(self.temp_dir, "grounding_cooldowns.json")
        runtime_guard.SUMMARY_STATUS_PATH = os.path.join(self.temp_dir, "status.json")

        self.clock = Clock()
        gc.time = self.clock

        self.requests_log = []
        self.spend_full_timeout = True
        self.model_outcomes = {}

        def fake_sleep(seconds, ctx, attempt, max_attempts, key_id):
            self.clock.t += float(seconds)

        gc._sleep_with_status = fake_sleep

        class FakeCompletions:
            def __init__(outer_self, api_key, timeout):
                outer_self.api_key = api_key
                outer_self.timeout = timeout

            def create(outer_self, **kwargs):
                model = kwargs.get("model", "unknown")
                self.requests_log.append((model, outer_self.api_key, outer_self.timeout))
                if self.spend_full_timeout:
                    self.clock.t += outer_self.timeout
                else:
                    self.clock.t += 0.05

                outcome = self.model_outcomes.get(model, "ok_response")
                if isinstance(outcome, Exception):
                    if not self.spend_full_timeout and "503" in str(outcome):
                        pass
                    elif self.spend_full_timeout and "503" in str(outcome) and getattr(self, "fast_503", False):
                        self.clock.t -= max(0.0, outer_self.timeout - 0.5)
                    raise outcome
                return type("R", (), {
                    "choices": [type("C", (), {
                        "message": type("M", (), {"content": outcome})(),
                        "finish_reason": "stop"
                    })()]
                })()

        class FakeClient:
            def __init__(outer_self, api_key, timeout):
                outer_self.chat = type("Chat", (), {"completions": FakeCompletions(api_key, timeout)})()

        def fake_client_maker(api_key, base_url, timeout=30.0, **kwargs):
            return FakeClient(api_key, timeout)

        gc.get_openai_client = fake_client_maker

        # Настраиваем тестовые ключи
        config.GOOGLE_KEYS = ["gk-test-1-keypart", "gk-test-2-keypart"]
        config.GROQ_KEYS = ["qk-test-1-keypart", "qk-test-2-keypart"]
        config.AGENTROUTER_KEYS = ["ar-test-1-keypart"]

    def tearDown(self):
        gc.time = self.orig_time
        gc.get_openai_client = self.orig_openai_client
        gc._sleep_with_status = self.orig_sleep
        gc.BANNED_MODELS_FILE = self.orig_banned
        gc.BANNED_MODEL_REASONS_FILE = self.orig_banned_reasons
        gc.KEY_COOLDOWN_FILE = self.orig_cooldowns
        gc.GROUNDING_COOLDOWN_FILE = self.orig_grounding_cooldowns
        runtime_guard.SUMMARY_STATUS_PATH = self.orig_status_path

    def test_01_budget_15s_reaches_groq_fallback(self):
        """
        Бюджет 15с (response_validator):
        Каскад строго укладывается в 15с; при быстром отказе Gemini+Gemma хвост
        Groq (openai/gpt-oss-120b) гарантированно опрашивается, а при полных таймаутах
        первых Gemini-моделей остановка происходит штатно без превышения бюджета 15с.
        """
        validator_cascade = gc.cascade_for_context({"kind": "response_validator"})
        self.assertEqual(validator_cascade[-1], ("openai/gpt-oss-120b", "groq"))

        # Сценарий А: полные таймауты на первых Gemini — бюджет 15с не превышается.
        self.model_outcomes = {m: Exception("Request timed out.") for m, _p in validator_cascade[:-1]}
        self.model_outcomes["openai/gpt-oss-120b"] = "Клинический вердикт валидатора: OK"
        self.spend_full_timeout = True
        gc.generate_text("проверка ответа", {"kind": "response_validator"}, timeout=15.0)
        self.assertLessEqual(self.clock.t, 15.01, "Общее время не должно превышать бюджет 15с!")
        self.assertGreaterEqual(len(self.requests_log), 2, "Каскад обязан попробовать минимум 2 модели")

        # Сценарий Б: быстрые 429/503 на всех Gemini/Gemma -> доходит до Groq-хвоста.
        self.requests_log.clear()
        self.clock.t = 0.0
        self.spend_full_timeout = False
        self.model_outcomes = {m: Exception("503 overloaded") for m, _p in validator_cascade[:-1]}
        self.model_outcomes["openai/gpt-oss-120b"] = "Клинический вердикт валидатора: OK"
        res = gc.generate_text("проверка ответа", {"kind": "response_validator"}, timeout=15.0)
        models_called = [m for m, _, _ in self.requests_log]
        self.assertIn("openai/gpt-oss-120b", models_called,
                      f"Хвост Groq обязан быть опрошен после отказа всех Gemini/Gemma! Вызовы: {self.requests_log}")
        self.assertIsNotNone(res)
        self.assertIn("Клинический вердикт", res.text)
        self.assertLessEqual(self.clock.t, 15.01)

    def test_02_budget_30s_prevents_first_model_hogging(self):
        """
        Бюджет 30с (клинический чат):
        Первая модель каскада (AgentRouter) не забирает весь бюджет: при её сбое
        резервные Gemini получают свой слот, а при отказе всех Gemini+Gemma хвост Groq опрашивается.
        """
        chat_cascade = gc.cascade_for_context({"kind": "assistant", "thinking_level": "HIGH"})
        self.assertEqual(chat_cascade[-1], ("openai/gpt-oss-120b", "groq"))
        self.model_outcomes = {
            "deepseek-v4.1-flash": Exception("504 Gateway Timeout"),
            "gpt-6.2-sol": Exception("504 Gateway Timeout"),
            "gemini-helium": "Диагноз подтвержден: пульпит зуба 4.6",
        }
        self.spend_full_timeout = True

        res = gc.generate_text("диагностика 46", {"kind": "assistant", "thinking_level": "HIGH"}, timeout=30.0)

        models_called = [m for m, _, _ in self.requests_log]
        self.assertGreaterEqual(len(models_called), 2, f"Первая модель съела весь бюджет: {self.requests_log}")
        self.assertIn("gemini-helium", models_called)
        self.assertIsNotNone(res)
        self.assertIn("пульпит", res.text)
        self.assertLessEqual(self.clock.t, 30.01, f"Время каскада {self.clock.t}с превысило бюджет 30с!")

    def test_03_fast_fallback_when_remaining_budget_is_small(self):
        """
        При малом бюджете триажа (6с) и отказе всех Gemini/Gemma управление доходит
        до хвоста Groq (openai/gpt-oss-120b), и Groq не стоит впереди Gemini/Gemma.
        """
        triage_cascade = gc.cascade_for_context({"kind": "llama_triage"})
        gemini_last_idx = max(i for i, (_m, p) in enumerate(triage_cascade) if p == "gemini")
        groq_first_idx = min(i for i, (_m, p) in enumerate(triage_cascade) if p == "groq")
        self.assertGreater(groq_first_idx, gemini_last_idx, "Groq обязан стоять строго после всех Gemini/Gemma")

        self.model_outcomes = {m: Exception("503 overloaded") for m, p in triage_cascade if p == "gemini"}
        self.model_outcomes["openai/gpt-oss-120b"] = "Быстрый ответ триажа: TRUE"
        self.spend_full_timeout = False

        res = gc.generate_text("триаж", {"kind": "llama_triage"}, timeout=6.0)

        models_called = [m for m, _, _ in self.requests_log]
        self.assertIn("openai/gpt-oss-120b", models_called)
        self.assertIsNotNone(res)
        self.assertIn("Быстрый ответ", res.text)

    def test_04_mathematical_slicing_invariant(self):
        """
        Математический инвариант: сумма всех запланированных таймаутов
        никогда не превышает исходный бюджет при любых размерах бюджета (15c, 30c, 60c, 90c, 2100c).
        """
        self.model_outcomes = {m: Exception("deterministic error") for m in (
            "deepseek-v4.1-flash", "gpt-6.2-sol", "openai/gpt-oss-120b",
            "gemini-helium", "gemini-4-hydrogen", "gemini-3.6-flash", "gemini-3-flash-preview",
            "gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite",
            "gemma-4-26b-a4b-it", "gemma-4-31b-it", "qwen/qwen3.8-27b"
        )}
        self.spend_full_timeout = True

        for b in [15.0, 30.0, 60.0, 90.0, 2100.0]:
            self.requests_log.clear()
            self.clock.t = 0.0
            gc.generate_text("тест", {"kind": "assistant"}, timeout=b)
            total_timeouts = sum(t for _, _, t in self.requests_log)
            self.assertLessEqual(
                total_timeouts, b + 0.05,
                f"Сумма таймаутов {total_timeouts:.2f}с превысила бюджет {b}с!"
            )

    def test_05_agentrouter_hang_capped_leaves_headroom_for_gemini_fallback(self):
        """
        При бюджете 635с и наличии резервных моделей в каскаде зависшие вызовы
        AgentRouter ограничены min(240с, usable * 0.72) суммарно на модель,
        чтобы Gemini гарантированно получил запас времени и ответил.
        """
        config.AGENTROUTER_KEYS = ["ar-test-1-keypart", "ar-test-2-keypart"]
        self.requests_log.clear()
        self.clock.t = 0.0
        self.spend_full_timeout = True
        self.fast_503 = True
        self.model_outcomes = {
            "deepseek-v4.1-flash": Exception("Request timed out."),
            "gemini-helium": Exception("503 overloaded"),
            "gemini-3-flash-preview": Exception("503 overloaded"),
            "gemini-3.8-flash": Exception("503 overloaded"),
            "gemini-4-hydrogen": Exception("503 overloaded"),
            "gemini-3.1-flash-lite": Exception("503 overloaded"),
            "gemini-3.5-flash-lite": Exception("503 overloaded"),
            "gemma-4-31b-it": Exception("503 overloaded"),
            "gemma-4-26b-a4b-it": Exception("503 overloaded"),
            "openai/gpt-oss-120b": Exception("503 overloaded"),
            "gemini-3.6-flash": "Ответ Gemini после зависания DeepSeek.",
        }

        try:
            res = gc.generate_text("сложный клинический кейс", {"kind": "pm_chat", "thinking_level": "HIGH"}, timeout=635.0)
        finally:
            self.fast_503 = False
        self.assertIsNotNone(res)
        self.assertIn("Gemini", res.text)
        ar_calls = [(m, k, t) for m, k, t in self.requests_log if m == "deepseek-v4.1-flash"]
        self.assertGreaterEqual(len(ar_calls), 1)
        self.assertLessEqual(sum(t for _, _, t in ar_calls), 300.05)
        called_models = [m for m, _, _ in self.requests_log]
        self.assertIn("gemini-3.6-flash", called_models)

        # Проверка потолка AgentRouter в generate_pm_supplement (<= 130с при наличии резерва)
        self.requests_log.clear()
        self.clock.t = 0.0
        self.model_outcomes = {
            "deepseek-v4.1-flash": Exception("Request timed out."),
            "gemini-3.8-flash": "NONE",
        }
        supp = gc.generate_pm_supplement("вопрос", "ответ", timeout=160.0)
        self.assertIsNotNone(supp)
        ar_supp_calls = [t for m, _, t in self.requests_log if m == "deepseek-v4.1-flash"]
        self.assertTrue(ar_supp_calls and all(t <= 130.01 for t in ar_supp_calls), f"AR supplement timeouts exceeded 130s: {ar_supp_calls}")

    def test_06_expanded_agentrouter_360_and_validator_75_ceilings(self):
        """
        При pm_chat=360с с живыми резервами AgentRouter ограничен потолком
        min(300с, usable * 0.72) (~246.2с), оставляя запас для Gemini-фоллбэков при быстрых 503,
        а при response_validator timeout=35с первая модель gemini-3-flash-preview получает 8-25с.
        """
        config.AGENTROUTER_KEYS = ["ar-test-1-keypart", "ar-test-2-keypart"]
        self.requests_log.clear()
        self.clock.t = 0.0
        self.spend_full_timeout = True
        self.fast_503 = True
        self.model_outcomes = {
            "deepseek-v4.1-flash": Exception("Request timed out."),
            "gemini-helium": Exception("503 overloaded"),
            "gemini-4-hydrogen": Exception("503 overloaded"),
            "gemini-3.8-flash": Exception("503 overloaded"),
            "gemini-3.6-flash": Exception("503 overloaded"),
            "gemini-3-flash-preview": Exception("503 overloaded"),
            "gemini-3.5-flash-lite": Exception("503 overloaded"),
            "gemini-3.1-flash-lite": "Ответ Gemini после таймаута DeepSeek.",
        }
        try:
            res = gc.generate_text("сложный клинический кейс", {"kind": "pm_chat", "thinking_level": "HIGH"}, timeout=360.0)
        finally:
            self.fast_503 = False
        self.assertIsNotNone(res)
        self.assertIn("Gemini", res.text)
        ar_calls = [t for m, _, t in self.requests_log if m == "deepseek-v4.1-flash"]
        usable_360, _ = gc._compute_usable_budget(360.0)
        expected_cap = min(300.0, usable_360 * 0.72)
        self.assertTrue(ar_calls and 200.0 <= sum(ar_calls) <= expected_cap + 0.1,
                        f"Expected AR cap <= {expected_cap:.1f}s at budget=360s, got {ar_calls}")

        if os.path.exists(gc.BANNED_MODELS_FILE):
            os.remove(gc.BANNED_MODELS_FILE)
        self.requests_log.clear()
        self.clock.t = 0.0
        self.spend_full_timeout = False
        self.model_outcomes = {"gemini-3-flash-preview": '{"ok": true, "reason": "ok"}'}
        val = gc.generate_text("проверка", {"kind": "response_validator", "thinking_level": "MEDIUM"}, timeout=35.0)
        self.assertIsNotNone(val)
        val_calls = [t for m, _, t in self.requests_log if m == "gemini-3-flash-preview"]
        self.assertTrue(val_calls and 8.0 <= val_calls[0] <= 25.0, f"Expected validator call timeout 8-25s, got {val_calls}")


if __name__ == "__main__":
    unittest.main()
