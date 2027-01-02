import asyncio
import logging
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import backup_db
import config
import database
import db_worker
import gemini_client
import main
import runtime_guard


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    """Isolate all state/cooldown/DB/log files into tmp_path so prod files are untouched."""
    db_file = tmp_path / "test_stom.db"
    monkeypatch.setattr(config, "DB_PATH", str(db_file))
    monkeypatch.setattr(runtime_guard, "SUMMARY_STATUS_PATH", str(tmp_path / "status.json"))
    monkeypatch.setattr(runtime_guard, "HEARTBEAT_PATH", str(tmp_path / "hb.json"))
    monkeypatch.setattr(runtime_guard, "STARTUP_STATE_PATH", str(tmp_path / "startup.json"))
    monkeypatch.setattr(runtime_guard, "WATCHDOG_DUMP_PATH", str(tmp_path / "dump.txt"))
    monkeypatch.setattr(gemini_client, "BANNED_MODELS_FILE", str(tmp_path / "banned_models.json"))
    monkeypatch.setattr(gemini_client, "KEY_COOLDOWN_FILE", str(tmp_path / "key_cooldowns.json"))
    monkeypatch.setattr(gemini_client, "MODEL_KEY_COOLDOWN_FILE", str(tmp_path / "model_key_cooldowns.json"))
    monkeypatch.setattr(gemini_client, "MODEL_FAILURES_FILE", str(tmp_path / "model_failures.json"))
    monkeypatch.setattr(config, "GOOGLE_KEYS", [f"AIzaTestKey000000000000000000000000{i}" for i in range(8)])
    monkeypatch.setattr(config, "GROQ_KEYS", [f"gsk_testkey000000000000000000000000000000000000000{i}" for i in range(4)])
    monkeypatch.setattr(config, "AGENTROUTER_KEYS", [])
    return tmp_path


def test_gcp_per_model_429_does_not_knock_out_all_google_keys(isolated_env):
    """
    Reproduces exact prod bug from bot.log (2026-11-24 22:57 / 23:04):
    GenerateRequestsPerDayPerProjectPerModel-FreeTier on gemini-3.6-flash must NOT
    place all 8 Google keys on cooldown for healthy models like gemini-3.5-flash-lite.
    """
    err_429 = (
        "Error code: 429 - [{'error': {'code': 429, 'message': 'You exceeded your current quota... "
        "* Quota exceeded for metric: generativelanguage.googleapis.com/generate_content_free_tier_requests, "
        "limit: 20, model: gemini-3.6-flash, description: Generate content requests per day limit exceeded', "
        "'status': 'RESOURCE_EXHAUSTED', 'details': [{'quotaId': 'GenerateRequestsPerDayPerProjectPerModel-FreeTier', "
        "'quotaDimensions': {'location': 'global', 'model': 'gemini-3.6-flash'}}]}}] project_number:886969145965"
    )
    assert gemini_client.is_gcp_project_quota_error(err_429) is False

    keys = list(config.GOOGLE_KEYS)
    reason = gemini_client.note_key_failure("gemini", keys[0], err_429, model_name="gemini-3.6-flash")
    assert reason == "key_rate_limited"

    # Key 0 is cooled ONLY for gemini-3.6-flash, NOT for gemini-3.5-flash-lite or other keys!
    fresh_36, _, _ = gemini_client.available_keys("gemini", keys, model_name="gemini-3.6-flash")
    fresh_35, _, _ = gemini_client.available_keys("gemini", keys, model_name="gemini-3.5-flash-lite")
    assert keys[0] not in fresh_36
    assert len(fresh_36) == 7
    assert len(fresh_35) == 8


def test_genuine_gcp_project_rpm_exhaustion_cools_pool_and_logs_accurate_seconds(isolated_env, caplog):
    err_proj = (
        "429 RESOURCE_EXHAUSTED: GenerateContentRequestsPerMinutePerProjectPerRegion exceeded"
    )
    assert gemini_client.is_gcp_project_quota_error(err_proj) is True
    with caplog.at_level(logging.INFO, logger="gemini_client"):
        reason = gemini_client.note_key_failure("gemini", config.GOOGLE_KEYS[0], err_proj, model_name="gemini-3.5-flash-lite")
    assert reason == "key_rate_limited"
    fresh, _, _ = gemini_client.available_keys("gemini", config.GOOGLE_KEYS)
    assert fresh == []
    assert any("60s cooldown" in rec.message for rec in caplog.records)
    assert not any("300s cooldown" in rec.message for rec in caplog.records)


def test_groq_tpd_model_scoped_429_keeps_other_groq_models_alive(isolated_env):
    err_tpd = (
        "Error code: 429 - {'error': {'message': 'Rate limit reached for model `qwen/qwen3.8-27b` "
        "in organization `org_123` service tier `on_demand` on tokens per day (TPD): "
        "Limit 200000, Used 199896, Requested 6415. Please try again in 45m26.352s.'}}"
    )
    keys = list(config.GROQ_KEYS)
    reason = gemini_client.note_key_failure("groq", keys[0], err_tpd, model_name="qwen/qwen3.8-27b")
    assert reason == "key_rate_limited"

    fresh_qwen, _, _ = gemini_client.available_keys("groq", keys, model_name="qwen/qwen3.8-27b")
    fresh_oss, _, _ = gemini_client.available_keys("groq", keys, model_name="openai/gpt-oss-120b")
    assert keys[0] not in fresh_qwen
    assert keys[0] in fresh_oss


def test_multimodal_stt_skips_when_all_keys_cooling(isolated_env, tmp_path):
    audio = tmp_path / "voice.ogg"
    audio.write_bytes(b"OggS" + b"\x00" * 64)
    for k in config.GOOGLE_KEYS:
        gemini_client.set_key_cooldown("gemini", k, seconds=120)

    called = []

    class BoomAsyncClient:
        def __init__(self, *args, **kwargs):
            called.append(True)

    with patch("gemini_client._httpx.AsyncClient", BoomAsyncClient):
        text, err = asyncio.run(gemini_client.transcribe_audio_gemini_multimodal(str(audio), duration_secs=3.0))

    assert text is None
    assert "cooldown" in (err or "")
    assert called == []


def test_pm_supplement_skips_cooling_keys_without_hammering(isolated_env):
    for k in config.GOOGLE_KEYS:
        gemini_client.set_key_cooldown("gemini", k, seconds=120)
    for k in config.GROQ_KEYS:
        gemini_client.set_key_cooldown("groq", k, seconds=120)

    called = []
    with patch("gemini_client.get_openai_client", side_effect=lambda *a, **kw: called.append(a)):
        res = gemini_client.generate_pm_supplement("зуб 36 болит", "проверьте каналы", timeout=30.0)

    assert res is None
    assert called == []


def test_lite_model_preserves_high_reasoning_effort_on_tight_timeout(isolated_env):
    captured_kwargs = []

    class FakeCompletions:
        def create(self, **kwargs):
            captured_kwargs.append(kwargs)
            return type("R", (), {"choices": [type("C", (), {"message": type("M", (), {"content": "OK"})()})()]})()

    class FakeClient:
        def __init__(self):
            self.chat = type("Chat", (), {"completions": FakeCompletions()})()
        def close(self):
            pass

    with patch("gemini_client.get_openai_client", return_value=FakeClient()), \
         patch("gemini_client.cascade_for_context", return_value=[("gemini-3.5-flash-lite", "gemini")]):
        res = gemini_client.generate_text("тест", {"kind": "poll_content_gen", "thinking_level": "HIGH"}, timeout=20.0)

    assert res is not None and res.text == "OK"
    assert len(captured_kwargs) == 1
    assert captured_kwargs[0].get("reasoning_effort") == "high"


def test_outbox_html_p_tag_sanitized_and_single_terminal_prefix(isolated_env):
    sent_payloads = []
    failed_marks = []

    async def fake_send(client, chat_id, text, parse_mode="html", timeout=25.0, op="outbox_worker:send"):
        sent_payloads.append((chat_id, text, parse_mode))
        return type("Out", (), {"ok": False, "kind": "terminal", "reason": "terminal", "error": "User is blocked", "flood_seconds": None})()

    item = {
        "id": 54,
        "chat_id": 6162895349,
        "text": "<b>Протокол</b>\n\n<p><b>Основа</b></p><p>Детали</p>",
        "parse_mode": "html",
        "retry_count": 0,
    }

    async def run_once():
        with patch("main.database.get_pending_outbox_messages", AsyncMock(side_effect=[[item], asyncio.CancelledError()])), \
             patch("main.database.mark_outbox_failed", AsyncMock(side_effect=lambda oid, msg: failed_marks.append((oid, msg)))), \
             patch("main.tg_safety.send_message", side_effect=fake_send), \
             patch("main.assistant.set_ping_opt_out", MagicMock()):
            await main.outbox_worker_task(MagicMock())

    asyncio.run(run_once())
    assert len(sent_payloads) == 1
    assert "<p>" not in sent_payloads[0][1] and "</p>" not in sent_payloads[0][1]
    assert len(failed_marks) == 1
    assert failed_marks[0][1].startswith("terminal: ")
    assert not failed_marks[0][1].startswith("terminal:terminal:")


def test_checkpoint_wal_does_not_create_missing_db_file(isolated_env):
    missing_db = Path(config.DB_PATH)
    assert not missing_db.exists()
    ok = database.checkpoint_wal(mode="TRUNCATE", max_retries=1)
    assert ok is False
    assert not missing_db.exists()


def test_backup_database_atomic_and_verified(isolated_env):
    src = Path(config.DB_PATH)
    conn = sqlite3.connect(str(src))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, val TEXT)")
    conn.execute("INSERT INTO t (val) VALUES ('клиника')")
    conn.commit()
    conn.close()

    dest = isolated_env / "backups" / "out.db"
    res1 = backup_db.backup_database(src_path=src, dest_path=dest)
    res2 = backup_db.backup_database(src_path=src, dest_path=dest)
    assert res1["status"] == "ok" and res2["status"] == "ok"
    assert dest.exists()
    assert not dest.with_suffix(".tmp").exists()
    ok, msg = backup_db.verify_database_integrity(dest)
    assert ok, msg


def test_acquire_single_instance_lock_exits_75_and_start_bat_handles_75(tmp_path, monkeypatch):
    bat_path = Path(os.path.join(_REPO_ROOT, "start.bat"))
    bat_raw = bat_path.read_bytes()
    assert not bat_raw.startswith(b"\xef\xbb\xbf")
    assert bat_raw.count(b"\r\n") == bat_raw.count(b"\n")
    assert all(b < 128 for b in bat_raw)
    bat_text = bat_raw.decode("ascii")
    assert 'if "%BOT_EXIT%"=="75"' in bat_text

    if sys.platform == "win32":
        monkeypatch.setattr(main, "INSTANCE_LOCK_DIR", str(tmp_path))
        monkeypatch.setattr(main, "_PID_LOCK_HANDLES", {})
        with patch("ctypes.windll.kernel32.CreateMutexW", return_value=999), \
             patch("ctypes.windll.kernel32.GetLastError", return_value=183), \
             patch("ctypes.windll.kernel32.CloseHandle"), \
             patch("time.sleep"):
            with pytest.raises(SystemExit) as exc_info:
                main.acquire_single_instance_lock(max_retries=2, retry_interval=0.01)
            assert exc_info.value.code == 75

        # Даже при свободном/подменённом Mutex конкурентный _acquire_pid_lockfile с другим PID блокируется!
        monkeypatch.setattr(main, "_PID_LOCK_HANDLES", {})
        with patch("ctypes.windll.kernel32.CreateMutexW", return_value=999), \
             patch("ctypes.windll.kernel32.GetLastError", return_value=0), \
             patch("ctypes.windll.kernel32.CloseHandle"), \
             patch("main._acquire_pid_lockfile", return_value=False), \
             patch("time.sleep"):
            with pytest.raises(SystemExit) as exc_pid:
                main.acquire_single_instance_lock(max_retries=2, retry_interval=0.01)
            assert exc_pid.value.code == 75

        proc = subprocess.run(
            ["cmd", "/c", str(bat_path)],
            env={**os.environ, "STOMCHAT_DRY_RUN": "1"},
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert proc.returncode == 0

        # Real end-to-end cmd.exe supervisor loop test (path with spaces and parens).
        # Covers exit 0 (health_check restart), 78 (watchdog), and 75 (single-instance stop),
        # plus non-interactive stdin fallback sleep (prevents 0s hot-loop on redirected stdin).
        import shutil
        import time

        sim_dir = tmp_path / "bot (x) supervisor"
        sim_dir.mkdir()
        shutil.copy2(bat_path, sim_dir / "start.bat")
        (sim_dir / "config.py").write_text("", encoding="utf-8")
        (sim_dir / "runtime_guard.py").write_text(
            "def disable_console_quick_edit(): return False\n", encoding="utf-8"
        )
        (sim_dir / "main.py").write_text(
            "import pathlib, sys\n"
            "codes = [0, 78, 75]\n"
            "log = pathlib.Path('runs.txt')\n"
            "idx = len(log.read_text(encoding='utf-8').splitlines()) if log.exists() else 0\n"
            "code = codes[idx] if idx < len(codes) else 75\n"
            "with log.open('a', encoding='utf-8') as fh:\n"
            "    fh.write(f'{code}\\n')\n"
            "sys.exit(code)\n",
            encoding="utf-8",
        )
        t0 = time.monotonic()
        loop_env = {k: v for k, v in os.environ.items() if k.upper() != "STOMCHAT_DRY_RUN"}
        loop_proc = subprocess.run(
            ["cmd", "/c", str(sim_dir / "start.bat")],
            cwd=str(sim_dir),
            env=loop_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=45,
        )
        elapsed = time.monotonic() - t0
        assert loop_proc.returncode == 0, f"stderr={loop_proc.stderr!r} stdout={loop_proc.stdout!r}"
        assert "was unexpected" not in (loop_proc.stderr or "").lower()
        assert elapsed >= 9.0, f"expected >=9s sleep across 2 restarts, got {elapsed:.2f}s"
        runs = (sim_dir / "runs.txt").read_text(encoding="utf-8").splitlines()
        assert runs == ["0", "78", "75"]
        sup_log = (sim_dir / "bot_supervisor.log").read_text(encoding="utf-8", errors="replace")
        assert "Bot stopped with code 0. Restart in 5 seconds..." in sup_log
        assert "[WATCHDOG] Bot exited with code 78 (1/3). Restart in 30 seconds..." in sup_log
        assert "Another bot instance is already running (code 75). Supervisor exiting cleanly." in sup_log


def test_runtime_guard_utf8_and_loop_scoped_semaphore(isolated_env, tmp_path):
    log_path = tmp_path / "utf8_test.log"
    orig_log = runtime_guard.LOG_PATH
    try:
        runtime_guard.LOG_PATH = str(log_path)
        runtime_guard.configure_logging()
        logging.getLogger("stability_test").info("Кириллица без кракозябр: пульпит 3.6")
        for h in logging.getLogger().handlers:
            h.flush()
        content = log_path.read_text(encoding="utf-8")
        assert "Кириллица без кракозябр: пульпит 3.6" in content
    finally:
        runtime_guard.LOG_PATH = orig_log
        runtime_guard.configure_logging()

    async def get_sem():
        return runtime_guard.get_subprocess_semaphore()

    sem1 = asyncio.run(get_sem())
    sem2 = asyncio.run(get_sem())
    assert sem1 is not sem2


def test_runtime_telemetry_skips_win32_open_files_and_never_stalls_event_loop(isolated_env, monkeypatch):
    import psutil as _psutil

    open_files_called = []
    full_info_called = []

    class FakeProc:
        def memory_info(self):
            return type("M", (), {"rss": 20 * 1024 * 1024, "vms": 40 * 1024 * 1024, "private": 16 * 1024 * 1024})()

        def memory_full_info(self):
            full_info_called.append(True)
            return self.memory_info()

        def open_files(self):
            open_files_called.append(True)
            raise AssertionError("open_files() must not be called on win32 by default")

        def num_threads(self):
            return 8

        def num_handles(self):
            return 142

    monkeypatch.setattr(_psutil, "Process", lambda pid: FakeProc())
    monkeypatch.setattr(main.sys, "platform", "win32")
    monkeypatch.delenv("STOMCHAT_TELEMETRY_OPEN_FILES", raising=False)

    metrics = main._collect_runtime_telemetry_sync()
    assert metrics is not None
    assert metrics["open_files"] == -1
    assert metrics["handles"] == 142
    assert metrics["threads"] == 8
    assert open_files_called == []
    assert full_info_called == []


def test_runtime_telemetry_task_recovers_if_psutil_hangs(isolated_env, monkeypatch, caplog):
    import threading
    release_ev = threading.Event()

    def hanging_collect():
        release_ev.wait(timeout=3.0)
        return None

    monkeypatch.setattr(main, "_collect_runtime_telemetry_sync", hanging_collect)
    monkeypatch.setattr(main.runtime_guard, "write_heartbeat", lambda reason: None)
    monkeypatch.setattr(main.database, "cleanup_stale_interactive_states", AsyncMock(return_value=0))
    monkeypatch.setattr(main, "cleanup_temp_media", lambda: 0)

    async def run_once():
        orig_wait_for = asyncio.wait_for

        async def short_wait_for(coro, timeout=None):
            eff = 0.05 if timeout == 5.0 else timeout
            return await orig_wait_for(coro, timeout=eff)

        with patch("main.asyncio.wait_for", side_effect=short_wait_for), \
             patch("main.asyncio.sleep", side_effect=asyncio.CancelledError()):
            try:
                await main.runtime_telemetry_task()
            except asyncio.CancelledError:
                pass

    try:
        with caplog.at_level(logging.WARNING, logger="main"):
            asyncio.run(run_once())
    finally:
        release_ev.set()

    assert any("runtime_memory_error" in rec.message for rec in caplog.records)


def test_health_watchdog_client_get_me_timeout_does_not_hang(isolated_env, monkeypatch):
    async def hang_forever():
        await asyncio.sleep(60.0)

    fake_client = MagicMock()
    fake_client.is_connected.return_value = True
    fake_client.get_me = hang_forever

    fake_bot = MagicMock()
    fake_bot.is_connected.return_value = True
    fake_bot.get_me = AsyncMock(return_value=MagicMock(id=1, bot=True))

    monkeypatch.setattr(main, "client", fake_client)
    monkeypatch.setattr(main, "bot_client", fake_bot)
    monkeypatch.setattr(main.config, "SOURCE_CHAT_ID", -1001617420995)
    monkeypatch.setattr(main, "TELEGRAM_REQUEST_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(main, "HEALTH_FAILURE_LIMIT", 10)

    sleep_calls = []

    async def fake_sleep(sec):
        sleep_calls.append(sec)
        if len(sleep_calls) >= 2:
            raise asyncio.CancelledError()

    async def run_once():
        with patch("main.asyncio.sleep", side_effect=fake_sleep):
            try:
                await main.health_watchdog_task()
            except asyncio.CancelledError:
                pass

    asyncio.run(run_once())
    assert len(sleep_calls) == 2


def test_transcribe_group_voice_falls_back_to_whisper_on_gemini_stt_timeout(isolated_env, tmp_path, monkeypatch):
    voice_file = tmp_path / "voice.ogg"
    voice_file.write_bytes(b"OggS" + b"\x00" * 64)

    async def fake_download(file=None):
        return str(voice_file)

    fake_msg = MagicMock()
    fake_msg.id = 98765
    fake_msg.voice = MagicMock()
    fake_msg.audio = None
    fake_msg.video_note = None
    fake_msg.download_media = fake_download

    async def slow_gemini(*args, **kwargs):
        await asyncio.sleep(5.0)
        return "unreachable", None

    whisper_mock = AsyncMock(return_value=("канал 36 зуба", None))
    correct_mock = AsyncMock(return_value="канал 36 зуба")

    async def run_case():
        orig_wait_for = asyncio.wait_for

        async def fast_stt_wait_for(coro, timeout=None):
            eff = 0.05 if timeout and timeout >= 90.0 else timeout
            return await orig_wait_for(coro, timeout=eff)

        with patch("gemini_client.transcribe_audio_gemini_multimodal", side_effect=slow_gemini), \
             patch("blocking_tools.transcribe_audio_async", whisper_mock), \
             patch("blocking_tools.correct_dental_transcription_async", correct_mock), \
             patch("main.asyncio.wait_for", side_effect=fast_stt_wait_for):
            return await main.transcribe_group_voice(fake_msg)

    text, err = asyncio.run(run_case())
    assert err is None
    assert text == "канал 36 зуба"
    assert whisper_mock.await_count == 1


def test_tg_safety_run_bounded_survives_stubborn_cancel(isolated_env):
    import tg_safety

    async def stubborn_coro():
        try:
            await asyncio.sleep(60.0)
        finally:
            await asyncio.sleep(60.0)

    async def run_case():
        res = await tg_safety._run_bounded(stubborn_coro, budget=0.05)
        assert res is None

    asyncio.run(run_case())


def test_db_worker_timeout_and_passive_wal_checkpoint(isolated_env):
    def slow_op():
        import time
        time.sleep(0.3)
        return "done"

    async def run_timeout_case():
        with pytest.raises(asyncio.TimeoutError):
            await db_worker.run_in_db_worker(slow_op, timeout=0.05)

    asyncio.run(run_timeout_case())

    # Passive checkpoint when busy=1 must not stall for 5 retries
    src = Path(config.DB_PATH)
    conn = sqlite3.connect(str(src))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()

    attempts = []

    class FakeBusyConn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql):
            attempts.append(sql)
            return type("Cur", (), {"fetchone": lambda self: (1, 10, 0)})()

        def close(self):
            pass

    with patch("database.db_worker.connect_db", return_value=FakeBusyConn()), \
         patch("database.time.sleep") as mock_sleep:
        ok = database.checkpoint_wal(mode="PASSIVE", max_retries=5)
    assert ok is False
    assert len(attempts) == 2
    assert mock_sleep.call_count == 1
