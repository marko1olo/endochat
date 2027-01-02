"""Isolated unit tests for Lane 7 infra & test runner fixes."""
import ast
import json
import os
import sqlite3
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


def _make_wal_db(path: Path, value: str) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("CREATE TABLE t (v TEXT)")
    conn.execute("INSERT INTO t (v) VALUES (?)", (value,))
    conn.commit()
    conn.close()


def test_failover_cmdline_matcher_isolates_repo_from_siblings(tmp_path):
    import scripts.failover as failover

    repo_root = tmp_path / "stomchat"
    repo_root.mkdir()
    main_py = repo_root / "main.py"

    sibling_endo = tmp_path / "endochat" / "main.py"
    sibling_prefix = tmp_path / "stomchat_backup" / "main.py"
    sibling_dvach = tmp_path / "dvachbot" / "main.py"

    assert failover._cmdline_matches_repo_main(f'python.exe -X utf8 -u "{main_py}"', repo_root) is True
    assert failover._cmdline_matches_repo_main(f'python -u {str(main_py).replace(os.sep, "/")}', repo_root) is True
    assert failover._cmdline_matches_repo_main("python3 -u main.py", repo_root, cwd=str(repo_root)) is True

    # Must NEVER match sibling repos, inline -c, or pytest invocations.
    assert failover._cmdline_matches_repo_main(f'python.exe -u "{sibling_endo}"', repo_root) is False
    assert failover._cmdline_matches_repo_main(f'python.exe -u "{sibling_prefix}"', repo_root) is False
    assert failover._cmdline_matches_repo_main(f'python.exe -u "{sibling_dvach}"', repo_root) is False
    assert failover._cmdline_matches_repo_main(f'python.exe -c "print(\'{main_py}\')"', repo_root) is False
    assert failover._cmdline_matches_repo_main(f"python.exe -m pytest {main_py}", repo_root) is False
    assert failover._cmdline_matches_repo_main("python3 -u main.py", repo_root, cwd=str(tmp_path / "endochat")) is False


def test_failover_find_local_bot_pids_handles_dict_and_list_with_utf8(tmp_path, monkeypatch):
    import scripts.failover as failover

    repo_root = tmp_path / "stomchat"
    repo_root.mkdir()
    main_py = repo_root / "main.py"
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        assert kwargs.get("encoding") == "utf-8"
        assert kwargs.get("errors") == "replace"
        assert kwargs.get("timeout", 0) > 0
        payload = {"ProcessId": 4242, "CommandLine": f'python.exe -X utf8 -u "{main_py}"'}
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(failover.os, "name", "nt")
    monkeypatch.setattr(failover.subprocess, "run", fake_run)
    assert failover._find_local_bot_pids(repo_root) == [4242]
    assert len(calls) == 1

    def fake_run_list(cmd, **kwargs):
        payload = [
            {"ProcessId": os.getpid(), "CommandLine": f'python.exe "{main_py}"'},
            {"ProcessId": 5151, "CommandLine": f'python.exe "{tmp_path / "endochat" / "main.py"}"'},
            {"ProcessId": 6161, "CommandLine": f'python.exe -u "{main_py}"'},
        ]
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(failover.subprocess, "run", fake_run_list)
    assert failover._find_local_bot_pids(repo_root) == [6161]


def test_failover_blocks_switch_to_vps_when_local_running(tmp_path, monkeypatch):
    import scripts.failover as failover

    calls = []
    monkeypatch.setattr(failover, "_get_project_root", lambda: tmp_path)
    monkeypatch.setattr(failover, "_find_local_bot_pids", lambda root=None: [9999])
    monkeypatch.setattr(failover.subprocess, "run", lambda *a, **kw: calls.append((a, kw)))

    with pytest.raises(SystemExit) as exc_info:
        failover.switch_to_vps("user@1.2.3.4", "", "/opt/stomchat", stop_local=False)
    assert exc_info.value.code == 1
    assert calls == []


def test_failover_stop_local_then_switch_to_vps_uses_utf8(tmp_path, monkeypatch):
    import scripts.failover as failover

    snap_file = tmp_path / "snapshots" / "snapshot_stomat_bot_test.tar.gz"
    snap_file.parent.mkdir(parents=True)
    snap_file.write_bytes(b"tar-bytes")

    pid_checks = iter([[8888], []])
    stopped = []
    run_kwargs = []

    def fake_run(cmd, **kwargs):
        run_kwargs.append((cmd, kwargs))
        assert kwargs.get("encoding") == "utf-8"
        assert kwargs.get("errors") == "replace"
        assert kwargs.get("timeout", 0) > 0
        if "--create" in cmd:
            return SimpleNamespace(returncode=0, stdout=f"SNAPSHOT_CREATED: {snap_file}\n", stderr="")
        if "systemctl is-active" in cmd[-1]:
            return SimpleNamespace(returncode=0, stdout="active\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="ok\n", stderr="")

    monkeypatch.setattr(failover, "_get_project_root", lambda: tmp_path)
    monkeypatch.setattr(failover, "_find_local_bot_pids", lambda root=None: next(pid_checks))
    monkeypatch.setattr(failover, "_stop_local_bot_pids", lambda pids, root: stopped.append(pids))
    monkeypatch.setattr(failover.subprocess, "run", fake_run)

    failover.switch_to_vps("user@1.2.3.4", "", "/opt/stomchat", stop_local=True)
    assert stopped == [[8888]]
    assert len(run_kwargs) >= 5


def test_failover_blocks_switch_to_local_when_local_running_even_with_force(tmp_path, monkeypatch):
    import scripts.failover as failover

    calls = []
    monkeypatch.setattr(failover, "_get_project_root", lambda: tmp_path)
    monkeypatch.setattr(failover, "_find_local_bot_pids", lambda root=None: [7777])
    monkeypatch.setattr(failover.subprocess, "run", lambda *a, **kw: calls.append((a, kw)))

    with pytest.raises(SystemExit) as exc_info:
        failover.switch_to_local("user@1.2.3.4", "", "/opt/stomchat", force=True)
    assert exc_info.value.code == 1
    assert calls == []


def test_failover_run_cmd_timeout_raises_runtime_error(monkeypatch):
    import scripts.failover as failover

    def fake_timeout(cmd, **kwargs):
        assert kwargs.get("encoding") == "utf-8"
        assert kwargs.get("errors") == "replace"
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs["timeout"])

    monkeypatch.setattr(failover.subprocess, "run", fake_timeout)
    with pytest.raises(RuntimeError, match="timed out"):
        failover._run_cmd(["ssh", "user@host", "echo ok"], timeout=5)


def test_ps1_wrappers_ascii_no_bom_and_valid_syntax():
    for rel in ("scripts/switch_to_local.ps1", "scripts/switch_to_vps.ps1"):
        ps_path = _REPO_ROOT / rel
        raw = ps_path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{rel} must not have UTF-8 BOM"
        assert all(b < 128 for b in raw), f"{rel} must remain pure ASCII for PS 5.1"
        text = raw.decode("ascii")
        assert '$ErrorActionPreference = "Stop"' in text
        assert "exit $LASTEXITCODE" in text

        if os.name == "nt":
            parse_cmd = (
                "$errs = $null; "
                f"[void][System.Management.Automation.Language.Parser]::ParseFile('{ps_path}', [ref]$null, [ref]$errs); "
                "if ($errs.Count -gt 0) { $errs | ForEach-Object { Write-Output $_.Message }; exit 1 }"
            )
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", parse_cmd],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
            assert res.returncode == 0, f"PowerShell parse error in {rel}: {res.stdout} {res.stderr}"


def test_snapshot_backup_aborts_when_stale_wal_cannot_be_unlinked(tmp_path, monkeypatch):
    import scripts.snapshot_backup as sb

    fake_root = tmp_path / "proj"
    fake_root.mkdir()
    _make_wal_db(fake_root / "stomat_bot.db", "ok")
    out_dir = tmp_path / "snaps"

    monkeypatch.setattr(sb, "_get_project_root", lambda: fake_root)
    monkeypatch.setattr(sb, "_detect_db_name", lambda r: "stomat_bot.db")
    snap = sb.create_snapshot(output_dir=out_dir, tag="test")

    stale_wal = fake_root / "stomat_bot.db-wal"
    stale_wal.write_bytes(b"stale-wal-data")
    real_unlink = Path.unlink

    def fail_wal_unlink(self, *args, **kwargs):
        if self == stale_wal:
            raise PermissionError("file locked by another process")
        return real_unlink(self, *args, **kwargs)

    with patch.object(Path, "unlink", fail_wal_unlink):
        with pytest.raises(RuntimeError, match="Cannot remove stale SQLite journal"):
            sb.restore_snapshot(snap)


def test_snapshot_backup_uses_config_paths_and_prunes_restore_backups(tmp_path, monkeypatch):
    import scripts.snapshot_backup as sb

    fake_root = tmp_path / "proj"
    fake_root.mkdir()
    _make_wal_db(fake_root / "custom_bot.db", "main")
    _make_wal_db(fake_root / "custom_arch.db", "arch")
    _make_wal_db(fake_root / "custom_wiki.db", "wiki")
    out_dir = tmp_path / "snaps"

    fake_cfg = SimpleNamespace(
        DB_PATH="custom_bot.db",
        ARCHIVE_DB_PATH="custom_arch.db",
        WIKI_DB_PATH="custom_wiki.db",
    )
    monkeypatch.setattr(sb, "_get_project_root", lambda: fake_root)
    monkeypatch.setattr(sb, "_load_config_module", lambda r: fake_cfg)

    assert sb._detect_candidate_dbs(fake_root, "custom_bot.db") == [
        "custom_bot.db",
        "custom_arch.db",
        "custom_wiki.db",
    ]
    endo_cfg = SimpleNamespace(DB_PATH="endo_bot.db")
    monkeypatch.setattr(sb, "_load_config_module", lambda r: endo_cfg)
    assert sb._detect_candidate_dbs(fake_root, "endo_bot.db") == [
        "endo_bot.db",
        "endo_archive.db",
        "endo_wiki.db",
    ]

    monkeypatch.setattr(sb, "_load_config_module", lambda r: fake_cfg)
    snap = sb.create_snapshot(output_dir=out_dir, tag="cfg")
    with tarfile.open(snap, "r:gz") as tar:
        names = set(tar.getnames())
    assert {"custom_bot.db", "custom_arch.db", "custom_wiki.db", "manifest.json"} <= names

    # Verify restore backups live in snapshots/restore_backups/ and prune to keep=2.
    for _ in range(4):
        assert sb.restore_snapshot(snap, keep_restore_backups=2) is True
    assert not list(fake_root.glob("*.bak_*"))
    restore_dirs = [p for p in (fake_root / "snapshots" / "restore_backups").iterdir() if p.is_dir()]
    assert len(restore_dirs) == 2


def test_conftest_isolation_redirects_live_paths_and_skips_root_db_import():
    import assistant
    import config
    import digest_pdf
    import media_tools
    import runtime_guard
    import vision

    root_str = str(_REPO_ROOT.resolve()).lower()
    for label, path_val in (
        ("config.DB_PATH", config.DB_PATH),
        ("assistant.LOG_PATH", assistant.LOG_PATH),
        ("runtime_guard.LOG_PATH", runtime_guard.LOG_PATH),
        ("vision.VISION_CACHE_FILE", vision.VISION_CACHE_FILE),
        ("media_tools.MEDIA_TEMP_DIR", media_tools.MEDIA_TEMP_DIR),
        ("digest_pdf.PDF_OUTPUT_DIR", digest_pdf.PDF_OUTPUT_DIR),
    ):
        resolved = str(Path(path_val).resolve()).lower()
        assert not resolved.startswith(root_str), f"{label} points into live repo: {path_val}"

    for env_key in (
        "STOMCHAT_LOG_PATH",
        "STOMCHAT_HEARTBEAT_PATH",
        "STOMCHAT_SUMMARY_STATUS_PATH",
        "STOMCHAT_WATCHDOG_DUMP_PATH",
        "SCHEDULER_STATE_PATH",
        "STOMCHAT_MEDIA_TEMP_DIR",
        "STOMCHAT_VISION_CACHE_FILE",
        "STOMCHAT_PDF_OUTPUT_DIR",
    ):
        val = os.environ.get(env_key, "")
        assert val and not str(Path(val).resolve()).lower().startswith(root_str), f"{env_key} not isolated: {val!r}"

    # Root conftest.py must not import config or database at module load time.
    tree = ast.parse((_REPO_ROOT / "conftest.py").read_text(encoding="utf-8"))
    imported_names = {
        alias.name
        for node in tree.body
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert "config" not in imported_names
    assert "database" not in imported_names


def test_run_all_suites_classifies_without_double_spawn_and_batches_pytest(monkeypatch):
    import run_all_suites as ras

    ci = ras.load_collect_ignore()
    assert "tests/test_config_contract.py" in ci

    all_candidates = ras.SENTINEL + ras.INQUISITORS + ras.EXTENDED + ras.PYTEST_REGRESSION
    pytest_tests, script_tests = ras.classify_tests(all_candidates, collect_ignore=ci)

    assert "tests/test_config_contract.py" in script_tests
    assert "tests/test_bookmarks_ux.py" in script_tests
    for expected_pytest in (
        "tests/test_poll_engine.py",
        "tests/test_lane5_fixes.py",
        "tests/test_lane6_fixes.py",
        "tests/test_lane7_infra.py",
    ):
        assert expected_pytest in pytest_tests
    assert set(pytest_tests).isdisjoint(set(script_tests))

    # --list must exit 0 without invoking subprocess.run
    spawned = []
    monkeypatch.setattr(ras.subprocess, "run", lambda *a, **kw: spawned.append((a, kw)))
    assert ras.main(["--list"]) == 0
    assert spawned == []

    # Mixed run must invoke python <script> directly (no pytest pre-spawn) and batch pytest ONCE.
    commands = []

    def fake_run(cmd, **kwargs):
        commands.append(cmd)
        return SimpleNamespace(returncode=0, stdout="1 passed\n", stderr="")

    monkeypatch.setattr(ras.subprocess, "run", fake_run)
    rc = ras.main(["--only", "test_config_contract", "test_lane6_fixes", "test_lane7_infra"])
    assert rc == 0

    script_cmds = [c for c in commands if c[1:3] != ["-m", "pytest"]]
    pytest_cmds = [c for c in commands if c[1:3] == ["-m", "pytest"]]
    assert len(script_cmds) == 1
    assert script_cmds[0][1] == "tests/test_config_contract.py"
    assert len(pytest_cmds) == 1
    assert "tests/test_lane6_fixes.py" in pytest_cmds[0]
    assert "tests/test_lane7_infra.py" in pytest_cmds[0]


def test_start_bat_ascii_crlf_watchdog_guard_and_dry_run():
    bat_path = _REPO_ROOT / "start.bat"
    raw = bat_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert all(b < 128 for b in raw)
    assert b"\r\n" in raw
    lf_only = raw.replace(b"\r\n", b"").count(b"\n")
    assert lf_only == 0, "start.bat must use CRLF line endings only"

    text = raw.decode("ascii")
    assert 'if "%BOT_EXIT%"=="75" goto already_running' in text
    assert 'if "%BOT_EXIT%"=="78" goto watchdog_exit' in text
    assert "MAX_WATCHDOG_EXITS=3" in text
    assert "exit /b 78" in text

    if os.name == "nt":
        env = os.environ.copy()
        env["STOMCHAT_DRY_RUN"] = "1"
        res = subprocess.run(
            ["cmd", "/c", str(bat_path)],
            cwd=str(_REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        assert res.returncode == 0, f"start.bat dry-run failed: {res.stdout} {res.stderr}"
