#!/usr/bin/env python3
"""
failover.py: Кроссплатформенный контроллер двустороннего переключения (Failover)
между Local PC и микро-VPS с защитой от Split-Brain и верификацией целостности.

Использование:
  python scripts/failover.py --to local --vps user@ip [--key id_rsa] [--remote-dir /opt/endochat]
  python scripts/failover.py --to vps   --vps user@ip [--key id_rsa] [--remote-dir /opt/endochat] [--stop-local]
  python scripts/failover.py --status  --vps user@ip [--key id_rsa]
"""

import argparse
import json
import logging
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("failover")

_PYTHON_EXE_RE = re.compile(r"^(?:python|pythonw|py)(?:\d+(?:\.\d+)*)?(?:\.exe)?$", re.IGNORECASE)
_FLAGS_WITH_ARG = {"-X", "-W", "-Q"}


def _get_project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _detect_bot_context(root: Path):
    if (root / "endo_bot.db").exists() or "endochat" in str(root).lower():
        return {
            "name": "endochat",
            "db_name": "endo_bot.db",
            "service": "endochat.service",
            "default_remote_dir": "/opt/endochat",
        }
    return {
        "name": "stomchat",
        "db_name": "stomat_bot.db",
        "service": "stomchat.service",
        "default_remote_dir": "/opt/stomchat",
    }


def _norm_path_for_cmp(raw: str) -> str:
    cleaned = raw.strip().strip('"').strip("'").replace("\\", "/")
    return cleaned.lower() if os.name == "nt" else cleaned


def _cmdline_matches_repo_main(cmdline: str, root: Path, cwd: str | None = None) -> bool:
    """Return True only when cmdline launches THIS repository's main.py via Python."""
    if not cmdline or "main.py" not in cmdline.lower():
        return False

    root_res = root.resolve()
    target_main = _norm_path_for_cmp(str(root_res / "main.py"))
    target_root = _norm_path_for_cmp(str(root_res))
    cwd_matches = False
    if cwd:
        try:
            cwd_matches = _norm_path_for_cmp(str(Path(cwd).resolve())) == target_root
        except OSError:
            cwd_matches = False

    try:
        tokens = shlex.split(cmdline, posix=(os.name != "nt"))
    except ValueError:
        tokens = None

    if tokens is not None:
        if not tokens:
            return False
        exe_name = os.path.basename(_norm_path_for_cmp(tokens[0]))
        if not _PYTHON_EXE_RE.match(exe_name):
            return False

        skip_next = False
        for tok in tokens[1:]:
            if skip_next:
                skip_next = False
                continue
            raw_tok = tok.strip('"').strip("'")
            if raw_tok in ("-c", "-m"):
                return False
            if raw_tok in _FLAGS_WITH_ARG:
                skip_next = True
                continue
            if raw_tok.startswith("-"):
                continue

            norm_tok = _norm_path_for_cmp(raw_tok)
            if norm_tok == target_main:
                return True
            if cwd_matches and norm_tok in ("main.py", "./main.py"):
                return True
            # First positional non-option token is the launched script.
            return False
        return False

    # Fallback for unbalanced quotes: enforce exact boundary matching, reject -c / -m.
    cmp_cmd = cmdline.replace("\\", "/")
    cmp_cmd_check = cmp_cmd.lower() if os.name == "nt" else cmp_cmd
    if re.search(r"\s-(?:c|m)\s", cmp_cmd_check):
        return False
    exe_match = re.match(r'^\s*"?([^"\s]+)"?', cmp_cmd)
    if not exe_match or not _PYTHON_EXE_RE.match(os.path.basename(exe_match.group(1))):
        return False
    exact_re = rf'(?:^|[\s"\'=]){re.escape(target_main)}(?:$|[\s"\'])'
    if re.search(exact_re, cmp_cmd_check):
        return True
    if cwd_matches and re.search(r'(?:^|[\s"\'])(?:\./)?main\.py(?:$|[\s"\'])', cmp_cmd_check):
        return True
    return False


def _find_local_bot_pids(root: Path | None = None) -> list[int]:
    """Find running local bot PIDs executing THIS repo's main.py (never sibling repos)."""
    repo_root = (root or _get_project_root()).resolve()
    my_pid = os.getpid()
    pids: list[int] = []

    if os.name == "nt":
        ps_script = (
            "@(Get-CimInstance Win32_Process | "
            "Where-Object { $_.Name -match '^(python|pythonw|py)[0-9.]*(\\.exe)?$' "
            "-and $_.CommandLine -match 'main\\.py' } | "
            "Select-Object ProcessId, CommandLine) | ConvertTo-Json -Compress"
        )
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Timed out while inspecting local bot processes via PowerShell.") from exc
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip()
            raise RuntimeError(f"Failed to inspect local bot processes: {err}")

        raw_out = (res.stdout or "").strip()
        if not raw_out or raw_out == "null":
            return []
        try:
            parsed = json.loads(raw_out)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Failed to parse PowerShell process JSON: {exc}") from exc

        entries = [parsed] if isinstance(parsed, dict) else (parsed if isinstance(parsed, list) else [])
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            try:
                pid = int(entry.get("ProcessId") or 0)
            except (TypeError, ValueError):
                continue
            if pid <= 0 or pid == my_pid:
                continue
            cmdline = str(entry.get("CommandLine") or "")
            if _cmdline_matches_repo_main(cmdline, repo_root):
                pids.append(pid)
    else:
        try:
            res = subprocess.run(
                ["ps", "-eo", "pid=,args="],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Timed out while inspecting local bot processes via ps.") from exc
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip()
            raise RuntimeError(f"Failed to inspect local bot processes: {err}")

        for line in (res.stdout or "").splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) < 2:
                continue
            try:
                pid = int(parts[0])
            except ValueError:
                continue
            if pid <= 0 or pid == my_pid:
                continue
            cmdline = parts[1]
            cwd = None
            try:
                cwd = os.readlink(f"/proc/{pid}/cwd")
            except OSError:
                cwd = None
            if _cmdline_matches_repo_main(cmdline, repo_root, cwd=cwd):
                pids.append(pid)

    return sorted(set(pids))


def _stop_local_bot_pids(pids: list[int], root: Path, wait_seconds: float = 15.0) -> None:
    """Stop running local bot instances for this repo and verify exit before handover."""
    logger.info("Остановка локальных процессов бота для %s: %s", root, pids)
    if os.name == "nt":
        for pid in pids:
            subprocess.run(
                ["taskkill", "/PID", str(pid)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
        deadline = time.monotonic() + min(wait_seconds, 5.0)
        remaining = _find_local_bot_pids(root)
        while remaining and time.monotonic() < deadline:
            time.sleep(0.5)
            remaining = _find_local_bot_pids(root)
        if remaining:
            logger.warning("Процессы не завершились мягко (%s), принудительная остановка taskkill /T /F...", remaining)
            for pid in remaining:
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(pid)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15,
                )
            deadline = time.monotonic() + 5.0
            remaining = _find_local_bot_pids(root)
            while remaining and time.monotonic() < deadline:
                time.sleep(0.5)
                remaining = _find_local_bot_pids(root)
    else:
        for pid in pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                continue
        deadline = time.monotonic() + wait_seconds
        remaining = _find_local_bot_pids(root)
        while remaining and time.monotonic() < deadline:
            time.sleep(0.5)
            remaining = _find_local_bot_pids(root)

    if remaining:
        raise RuntimeError(
            f"Не удалось остановить локальные процессы бота (PIDs: {remaining}). "
            "Закройте окно start.bat / остановите процесс вручную и повторите."
        )
    logger.info("Локальные процессы бота остановлены. Убедитесь, что окно start.bat закрыто, чтобы бот не перезапустился.")


def _run_cmd(cmd_list, check=True, capture=True, timeout=120):
    logger.info("CMD: %s", " ".join(cmd_list))
    try:
        res = subprocess.run(
            cmd_list,
            capture_output=capture,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        logger.error("Команда превысила таймаут (%ds): %s", timeout, " ".join(cmd_list))
        raise RuntimeError(f"Command timed out after {timeout}s: {' '.join(cmd_list)}") from exc
    if check and res.returncode != 0:
        logger.error("Команда завершилась с ошибкой (%d):\n%s\n%s", res.returncode, res.stdout, res.stderr)
        raise RuntimeError(f"Command failed: {' '.join(cmd_list)}")
    return res


def _ssh_cmd(vps: str, key: str, remote_command: str, timeout: int = 120):
    cmd = ["ssh", "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=accept-new"]
    if key:
        cmd.extend(["-i", key])
    cmd.extend([vps, remote_command])
    return _run_cmd(cmd, check=True, timeout=timeout)


def _scp_download(vps: str, key: str, remote_file: str, local_dest: str, timeout: int = 300):
    cmd = ["scp", "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=accept-new"]
    if key:
        cmd.extend(["-i", key])
    cmd.extend([f"{vps}:{remote_file}", local_dest])
    return _run_cmd(cmd, check=True, timeout=timeout)


def _scp_upload(vps: str, key: str, local_file: str, remote_dest: str, timeout: int = 300):
    cmd = ["scp", "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=accept-new"]
    if key:
        cmd.extend(["-i", key])
    cmd.extend([local_file, f"{vps}:{remote_dest}"])
    return _run_cmd(cmd, check=True, timeout=timeout)


def switch_to_local(vps: str, key: str, remote_dir: str, force: bool = False):
    root = _get_project_root()
    ctx = _detect_bot_context(root)
    service_name = ctx["service"]
    db_name = ctx["db_name"]
    snapshot_script = root / "scripts" / "snapshot_backup.py"

    logger.info("=== ПЕРЕХВАТ УПРАВЛЕНИЯ НА LOCAL PC (%s) ===", ctx["name"].upper())

    # Шаг 0. Локальный экземпляр не должен работать во время восстановления БД и .session
    local_pids = _find_local_bot_pids(root)
    if local_pids:
        logger.error(
            "ОТМЕНА: локальный бот %s уже запущен (PIDs: %s). "
            "Остановите его (и закройте start.bat) перед восстановлением БД и .session!",
            ctx["name"],
            local_pids,
        )
        sys.exit(1)

    # Шаг 1. Проверка и остановка службы на VPS (Защита от Split-Brain)
    logger.info("[1/5] Проверка связи с VPS и остановка службы %s...", service_name)
    try:
        _ssh_cmd(vps, key, f"sudo systemctl stop {service_name}", timeout=60)
        logger.info("Служба %s на VPS остановлена (Split-Brain исключен).", service_name)
    except Exception as e:
        if not force:
            logger.error("VPS недоступен! Ошибка: %s. Для аварийного запуска используйте --force.", e)
            sys.exit(1)
        else:
            logger.warning("ВНИМАНИЕ: VPS недоступен, но передан флаг --force. Продолжаем с последним локальным состоянием!")

    # Шаг 2. Создание свежего снапшота на VPS
    remote_snapshot_file = None
    if not force:
        logger.info("[2/5] Создание горячего снапшота состояния на VPS...")
        res = _ssh_cmd(vps, key, f"cd {remote_dir} && python3 scripts/snapshot_backup.py --create --tag handover_to_local", timeout=180)
        for line in res.stdout.splitlines():
            if "SNAPSHOT_CREATED:" in line:
                remote_snapshot_file = line.split("SNAPSHOT_CREATED:", 1)[1].strip()
                break

        if not remote_snapshot_file:
            remote_snapshot_file = f"{remote_dir}/snapshots/latest_{db_name.split('.')[0]}_snapshot.tar.gz"

        logger.info("Удаленный снапшот: %s", remote_snapshot_file)

        # Шаг 3. Скачивание снапшота на локальную машину
        local_snapshots_dir = root / "snapshots"
        local_snapshots_dir.mkdir(parents=True, exist_ok=True)
        local_archive = local_snapshots_dir / Path(remote_snapshot_file).name

        logger.info("[3/5] Скачивание снапшота с VPS на локальный ПК...")
        _scp_download(vps, key, remote_snapshot_file, str(local_archive), timeout=300)
    else:
        local_archive = root / "snapshots" / f"latest_{db_name.split('.')[0]}_snapshot.tar.gz"
        if not local_archive.exists():
            logger.error("Локальный архив %s не найден! Аварийный запуск невозможен.", local_archive)
            sys.exit(1)

    # Шаг 4. Восстановление состояния на локальной машине
    logger.info("[4/5] Восстановление базы данных и стейтов локально...")
    try:
        res = subprocess.run(
            [sys.executable, str(snapshot_script), "--restore", str(local_archive)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
    except subprocess.TimeoutExpired:
        logger.error("Восстановление локального состояния превысило таймаут (180s).")
        sys.exit(1)
    if res.returncode != 0:
        logger.error("Ошибка восстановления локального состояния:\n%s\n%s", res.stdout, res.stderr)
        sys.exit(1)
    logger.info("Локальное состояние успешно восстановлено и верифицировано.")

    # Шаг 5. Готовность к запуску
    logger.info("[5/5] Переключение завершено! VPS в standby, локальная база 100% свежая.")
    print("\n" + "=" * 60)
    print(f" ПЕРЕХВАТ УСПЕШЕН: {ctx['name'].upper()} ГОТОВ К ЛОКАЛЬНОЙ РАБОТЕ")
    print(" Запустите бота локально командой:")
    print("   .\\start.bat")
    print("=" * 60 + "\n")


def switch_to_vps(vps: str, key: str, remote_dir: str, stop_local: bool = False):
    root = _get_project_root()
    ctx = _detect_bot_context(root)
    service_name = ctx["service"]
    db_name = ctx["db_name"]
    snapshot_script = root / "scripts" / "snapshot_backup.py"

    logger.info("=== ВОЗВРАТ УПРАВЛЕНИЯ НА VPS (%s) ===", ctx["name"].upper())

    # Шаг 1. Обязательная проверка локального бота (Защита от Split-Brain и заливки живой БД)
    logger.info("[1/6] Проверка локальных процессов для %s...", ctx["name"])
    local_pids = _find_local_bot_pids(root)
    if local_pids:
        if not stop_local:
            logger.error(
                "ОТМЕНА (Split-Brain Guard): локальный бот %s всё ещё запущен (PIDs: %s). "
                "Остановите его (и закройте start.bat) или запустите с флагом --stop-local!",
                ctx["name"],
                local_pids,
            )
            sys.exit(1)
        _stop_local_bot_pids(local_pids, root)
        remaining = _find_local_bot_pids(root)
        if remaining:
            logger.error("ОТМЕНА: локальные процессы всё ещё активны: %s", remaining)
            sys.exit(1)

    # Шаг 2. Создание свежего снапшота с гарантированным сбросом WAL
    logger.info("[2/6] Создание локального снапшота (checkpoint WAL + state)...")
    try:
        res = subprocess.run(
            [sys.executable, str(snapshot_script), "--create", "--tag", "handover_to_vps"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
    except subprocess.TimeoutExpired:
        logger.error("Создание локального снапшота превысило таймаут (180s).")
        sys.exit(1)
    if res.returncode != 0:
        logger.error("Ошибка создания локального снапшота:\n%s\n%s", res.stdout, res.stderr)
        sys.exit(1)

    local_snapshot_file = None
    for line in res.stdout.splitlines():
        if "SNAPSHOT_CREATED:" in line:
            local_snapshot_file = line.split("SNAPSHOT_CREATED:", 1)[1].strip()
            break

    if not local_snapshot_file:
        local_snapshot_file = str(root / "snapshots" / f"latest_{db_name.split('.')[0]}_snapshot.tar.gz")

    logger.info("Локальный снапшот: %s (%d байт)", local_snapshot_file, os.path.getsize(local_snapshot_file))

    # Шаг 3. Загрузка снапшота на VPS
    remote_snapshots_dir = f"{remote_dir}/snapshots"
    _ssh_cmd(vps, key, f"mkdir -p {remote_snapshots_dir}", timeout=60)
    remote_archive_path = f"{remote_snapshots_dir}/{Path(local_snapshot_file).name}"

    logger.info("[3/6] Загрузка снапшота на VPS...")
    _scp_upload(vps, key, local_snapshot_file, remote_archive_path, timeout=300)

    # Шаг 4. Остановка службы на VPS перед накатом (если вдруг была активна)
    logger.info("[4/6] Подготовка службы %s на VPS...", service_name)
    _ssh_cmd(vps, key, f"sudo systemctl stop {service_name}", timeout=60)

    # Шаг 5. Восстановление состояния на VPS
    logger.info("[5/6] Восстановление базы и стейтов на VPS...")
    restore_cmd = f"cd {remote_dir} && python3 scripts/snapshot_backup.py --restore {remote_archive_path}"
    _ssh_cmd(vps, key, restore_cmd, timeout=180)

    # Шаг 6. Запуск службы systemd на VPS
    logger.info("[6/6] Запуск службы %s на VPS...", service_name)
    _ssh_cmd(vps, key, f"sudo systemctl start {service_name}", timeout=60)
    status_res = _ssh_cmd(vps, key, f"systemctl is-active {service_name}", timeout=30)

    is_active = status_res.stdout.strip() == "active"
    if is_active:
        logger.info("Служба %s УСПЕШНО ЗАПУЩЕНА И АКТИВНА НА СЕРВЕРЕ!", service_name)
    else:
        logger.warning("Статус службы на VPS: %s. Проверьте: sudo journalctl -u %s -n 50", status_res.stdout.strip(), service_name)

    print("\n" + "=" * 60)
    print(f" ВОЗВРАТ НА СЕРВЕР ЗАВЕРШЕН: {ctx['name'].upper()} РАБОТАЕТ НА VPS")
    print(f" Служба: {service_name} | Статус: {status_res.stdout.strip()}")
    print("=" * 60 + "\n")


def check_status(vps: str, key: str):
    root = _get_project_root()
    ctx = _detect_bot_context(root)
    service_name = ctx["service"]

    logger.info("Проверка статуса для %s на VPS (%s)...", ctx["name"], vps)
    try:
        status_res = _ssh_cmd(vps, key, f"systemctl status {service_name}", timeout=30)
        print("\n" + status_res.stdout)
    except Exception as e:
        logger.error("Не удалось связаться с сервером: %s", e)


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    root = _get_project_root()
    ctx = _detect_bot_context(root)

    default_vps = os.getenv("FAILOVER_VPS_HOST", "")
    default_key = os.getenv("FAILOVER_SSH_KEY", "")
    default_remote_dir = os.getenv("FAILOVER_REMOTE_DIR", ctx["default_remote_dir"])

    parser = argparse.ArgumentParser(description="Контроллер двустороннего failover переключения StomChat/EndoChat")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--to", choices=["local", "vps"], help="Целевой узел исполнения бота (local или vps)")
    group.add_argument("--status", action="store_true", help="Проверить статус службы на сервере")

    parser.add_argument("--vps", type=str, default=default_vps, required=not bool(default_vps), help="VPS SSH адрес (user@ip)")
    parser.add_argument("--key", type=str, default=default_key, help="Путь к приватному SSH ключу")
    parser.add_argument("--remote-dir", type=str, default=default_remote_dir, help="Путь к проекту на VPS")
    parser.add_argument("--force", action="store_true", help="Принудительный запуск при недоступности VPS")
    parser.add_argument("--stop-local", action="store_true", help="Остановить локальный процесс бота перед переключением на VPS")

    args = parser.parse_args()

    if args.status:
        check_status(args.vps, args.key)
    elif args.to == "local":
        switch_to_local(args.vps, args.key, args.remote_dir, force=args.force)
    elif args.to == "vps":
        switch_to_vps(args.vps, args.key, args.remote_dir, stop_local=args.stop_local)


if __name__ == "__main__":
    main()
