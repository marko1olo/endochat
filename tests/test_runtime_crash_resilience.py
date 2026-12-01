"""
tests/test_runtime_crash_resilience.py — регрессионные тесты надёжности runtime_guard,
db_worker, database, main (MemorySession, summary status cleanup, non-interactive start)
и gemini_client.
"""
import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import config
import database
import db_worker
import runtime_guard
import assistant

# Изолируем STATE_PATH, DB_PATH и SUMMARY_STATUS_PATH согласно test_isolation.py
_TMP_DIR = tempfile.mkdtemp(prefix="runtime_crash_test_")
_ORIG_DB_PATH = config.DB_PATH
_ORIG_STATE_PATH = assistant.STATE_PATH
_ORIG_SUMMARY_PATH = runtime_guard.SUMMARY_STATUS_PATH
config.DB_PATH = os.path.join(_TMP_DIR, "test_runtime.db")
assistant.STATE_PATH = os.path.join(_TMP_DIR, "assistant_state.json")
runtime_guard.SUMMARY_STATUS_PATH = os.path.join(_TMP_DIR, "bot_test_summary_status.json")


class TestRuntimeCrashResilience(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="rcr_case_")
        self.orig_db = config.DB_PATH
        self.orig_summary = runtime_guard.SUMMARY_STATUS_PATH
        self.orig_heartbeat = runtime_guard.HEARTBEAT_PATH
        config.DB_PATH = os.path.join(self.temp_dir, "case.db")
        runtime_guard.SUMMARY_STATUS_PATH = os.path.join(self.temp_dir, "summary_status.json")
        runtime_guard.HEARTBEAT_PATH = os.path.join(self.temp_dir, "heartbeat.json")

    def tearDown(self):
        config.DB_PATH = self.orig_db
        runtime_guard.SUMMARY_STATUS_PATH = self.orig_summary
        runtime_guard.HEARTBEAT_PATH = self.orig_heartbeat

    def test_is_test_runner_detects_unittest_cli_and_ignores_prod_mock_import(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PYTEST_CURRENT_TEST", None)
            with patch.object(sys, "argv", ["main.py"]), \
                 patch.dict(sys.modules, {k: v for k, v in sys.modules.items() if k != "pytest"}, clear=True):
                main_mod = MagicMock(__package__="")
                with patch.dict(sys.modules, {"__main__": main_mod}):
                    self.assertFalse(runtime_guard._is_test_runner())

            with patch.object(sys, "argv", ["python", "-m", "unittest", "tests.test_group_pm_linker"]), \
                 patch.dict(sys.modules, {k: v for k, v in sys.modules.items() if k != "pytest"}, clear=True):
                self.assertTrue(runtime_guard._is_test_runner())

    def test_atomic_write_json_cleans_tmp_on_replace_failure(self):
        target = os.path.join(self.temp_dir, "fail.json")
        with patch("os.replace", side_effect=OSError("locked")), \
             patch("time.sleep"):
            with self.assertRaises(OSError):
                runtime_guard._atomic_write_json(target, {"a": 1})
        leftover = [f for f in os.listdir(self.temp_dir) if ".tmp" in f]
        self.assertEqual(leftover, [])

    def test_db_worker_connect_closes_conn_when_pragma_fails(self):
        db_file = os.path.join(self.temp_dir, "pragma_fail.db")
        real_conn = sqlite3.connect(db_file)

        class FailingConn:
            def __init__(self, inner):
                self._inner = inner
                self.closed = False

            def execute(self, sql, *args, **kwargs):
                if "busy_timeout" in sql:
                    raise sqlite3.OperationalError("database is locked")
                return self._inner.execute(sql, *args, **kwargs)

            def close(self):
                self.closed = True
                self._inner.close()

        wrapper = FailingConn(real_conn)
        with patch("db_worker.sqlite3.connect", return_value=wrapper):
            with self.assertRaises(sqlite3.OperationalError):
                db_worker.connect_db(db_file)
        self.assertTrue(wrapper.closed)

    def test_atexit_wal_checkpoint_skips_untouched_db(self):
        untouched = os.path.join(self.temp_dir, "untouched.db")
        with patch.object(config, "DB_PATH", untouched), \
             patch("database.checkpoint_wal") as mock_ckpt:
            database._atexit_wal_checkpoint()
        mock_ckpt.assert_not_called()

    def test_main_uses_memory_session_in_tests_and_clears_summary_status(self):
        import main
        from telethon.sessions import MemorySession

        self.assertIsInstance(main.client.session, MemorySession)
        self.assertIsInstance(main.bot_client.session, MemorySession)

        runtime_guard.write_summary_status({"active": True, "kind": "daily", "stage": "telegram_cached_send"})
        self.assertTrue(runtime_guard.read_summary_status().get("active"))
        main._clear_active_summary_status("test_done")
        self.assertFalse(runtime_guard.read_summary_status().get("active"))

    async def test_start_bot_blocks_interactive_input_when_unauthorized(self):
        import main

        class FakeUnauthorizedTG(main.TelegramClient):
            def __init__(self):
                pass

            async def connect(self):
                return None

            async def is_user_authorized(self):
                return False

            async def disconnect(self):
                return None

            async def start(self, *args, **kwargs):
                raise AssertionError("client.start() must not be called when unauthorized")

        fake_cli = FakeUnauthorizedTG()
        with patch.object(main, "client", fake_cli), \
             patch.object(main.runtime_guard, "_is_test_runner", return_value=False), \
             patch.object(main.runtime_guard, "read_startup_state", return_value={}), \
             patch.object(main.runtime_guard, "record_connection_failure", return_value=10) as mock_fail, \
             patch.object(main.runtime_guard, "start_watchdog"), \
             patch.object(main.runtime_guard, "create_task"), \
             patch.object(main.runtime_guard, "clear_summary_status"), \
             patch.object(main.runtime_guard, "stop_watchdog"), \
             patch.object(main.runtime_guard, "cancel_all_tasks", AsyncMock()), \
             patch.object(main.database, "init_db", AsyncMock()), \
             patch.object(main, "acquire_single_instance_lock"):
            with patch.object(main, "acquire_single_instance_lock"):
                with self.assertRaises(RuntimeError):
                    await main.start_bot()
        mock_fail.assert_called_once()

    def test_non_blocking_console_handler_never_blocks_on_stalled_stderr(self):
        import logging
        import threading
        import time

        unblock = threading.Event()

        class StalledStream:
            def write(self, data):
                unblock.wait(timeout=5.0)
                return len(data)

            def flush(self):
                pass

        handler = runtime_guard._NonBlockingConsoleHandler(StalledStream(), maxsize=4)
        handler.setFormatter(logging.Formatter("%(message)s"))
        record = logging.LogRecord("test", logging.INFO, __file__, 1, "hello", (), None)
        t0 = time.monotonic()
        for _ in range(20):
            handler.emit(record)
        elapsed = time.monotonic() - t0
        unblock.set()
        handler.close()
        self.assertLess(elapsed, 0.25)

    def test_watchdog_loop_arms_hard_exit_before_memory_check_or_logging(self):
        with patch.object(runtime_guard._watchdog_stop, "wait", side_effect=[False, True]), \
             patch.object(runtime_guard, "_last_heartbeat_monotonic", -9999.0), \
             patch.object(runtime_guard, "_arm_hard_exit") as mock_arm, \
             patch.object(runtime_guard, "check_and_enforce_memory_limits", side_effect=AssertionError("must not run after stale heartbeat")), \
             patch.object(runtime_guard, "dump_active_tasks"), \
             patch.object(runtime_guard, "_log_watchdog_exit"), \
             patch("os._exit", side_effect=SystemExit(78)):
            with self.assertRaises(SystemExit) as ctx:
                runtime_guard._watchdog_loop()
            self.assertEqual(ctx.exception.code, 78)
        mock_arm.assert_called_once_with(78, runtime_guard.WATCHDOG_LOG_GRACE_SECONDS)


if __name__ == "__main__":
    unittest.main()
