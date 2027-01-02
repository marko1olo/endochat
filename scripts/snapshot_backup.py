#!/usr/bin/env python3
"""
snapshot_backup.py: Утилита горячего снапшотирования, валидации и восстановления
состояния ботов (stomat_bot / endo_bot) для двустороннего failover между Local PC и VPS.

Функции:
1. --create:  Создает атомарный консистентный снапшот БД (через sqlite3.backup API + WAL checkpoint),
              состояний (assistant_state.json, bot_state.json) и сессий (*.session) с манифестом SHA-256.
2. --verify:  Проверяет целостность архива, хеш-суммы файлов и запускает PRAGMA integrity_check на БД.
3. --restore: Атомарно восстанавливает файлы в рабочий каталог с созданием резервной копии .bak.
"""

import argparse
import hashlib
import json
import logging
import os
import shutil
import sys
import tarfile
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("snapshot_backup")


def _calc_sha256(file_path: Path) -> str:
    hasher = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _get_project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _load_config_module(root: Path):
    try:
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        import config
        return config
    except Exception as exc:
        logger.debug("Не удалось загрузить config из %s: %s", root, exc)
        return None


def _detect_db_name(root: Path) -> str:
    # Определение по config.py или наличию файла
    cfg = _load_config_module(root)
    cfg_db = getattr(cfg, "DB_PATH", None) if cfg is not None else None
    if cfg_db:
        return Path(str(cfg_db)).name
    if (root / "endo_bot.db").exists():
        return "endo_bot.db"
    return "stomat_bot.db"


def _detect_candidate_dbs(root: Path, db_name: str) -> list[str]:
    """Определяет список SQLite БД для снапшота с приоритетом config.ARCHIVE_DB_PATH / WIKI_DB_PATH."""
    candidates: list[str] = [db_name]
    cfg = _load_config_module(root)
    is_endo = "endo" in db_name.lower() or "endochat" in str(root).lower()
    defaults = (
        ("ARCHIVE_DB_PATH", "endo_archive.db" if is_endo else "stomat_archive.db"),
        ("WIKI_DB_PATH", "endo_wiki.db" if is_endo else "stomat_wiki.db"),
    )
    for attr, fallback_name in defaults:
        raw_val = getattr(cfg, attr, None) if cfg is not None else None
        if raw_val:
            p = Path(str(raw_val))
            resolved = p.resolve() if p.is_absolute() else (root / p).resolve()
            if resolved.parent == root.resolve():
                cand = resolved.name
            else:
                logger.warning("Пропущен %s=%s вне корня проекта %s", attr, raw_val, root)
                continue
        else:
            cand = fallback_name
        if cand and cand not in candidates:
            candidates.append(cand)
    return candidates


def _prune_restore_backups(backups_root: Path, keep: int = 5) -> int:
    """Хранит не более keep последних подкаталогов резервных копий восстановления."""
    if not backups_root.exists():
        return 0
    dirs = [p for p in backups_root.iterdir() if p.is_dir() and p.name.startswith("restore_")]
    dirs.sort(key=lambda d: (d.stat().st_mtime, d.name), reverse=True)
    removed = 0
    for stale in dirs[max(0, keep):]:
        try:
            shutil.rmtree(stale)
            removed += 1
            logger.info("Удалена устаревшая резервная копия восстановления: %s", stale.name)
        except OSError as exc:
            logger.warning("Не удалось удалить устаревший каталог %s: %s", stale, exc)
    return removed


def _is_sqlite_file(name: str) -> bool:
    return name.endswith(".db") or name.endswith(".session")


def _backup_sqlite_file(src_path: Path, dst_path: Path, root: Path) -> None:
    """Горячее копирование SQLite файла (.db или .session) с WAL checkpoint и integrity_check."""
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    import backup_db
    meta = backup_db.backup_database(src_path=src_path, dest_path=dst_path, timeout=60.0)
    if not meta.get("wal_checkpoint_ok", True):
        logger.warning("WAL checkpoint был busy для %s, резервная копия создана через sqlite3.backup", src_path.name)


def prune_old_snapshots(output_dir: Path, keep_hourly: int = 24, keep_daily: int = 7) -> int:
    """Удаляет устаревшие снапшоты сверх лимитов хранения (24 hourly + 7 daily)."""
    if not output_dir.exists():
        return 0
    removed = 0
    hourly_snaps = []
    daily_snaps = []
    for p in output_dir.glob("snapshot_*.tar.gz"):
        if not p.is_file():
            continue
        name = p.name
        if "_daily" in name:
            daily_snaps.append(p)
        else:
            hourly_snaps.append(p)

    for bucket, keep in ((hourly_snaps, keep_hourly), (daily_snaps, keep_daily)):
        bucket.sort(key=lambda f: f.stat().st_mtime, reverse=True)
        for stale in bucket[max(0, keep):]:
            try:
                stale.unlink()
                removed += 1
                logger.info("Удалён устаревший снапшот (retention): %s", stale.name)
            except OSError as exc:
                logger.warning("Не удалось удалить устаревший снапшот %s: %s", stale.name, exc)
    return removed


def create_snapshot(output_dir: Path = None, tag: str = "") -> Path:
    root = _get_project_root()
    db_name = _detect_db_name(root)

    if output_dir is None:
        output_dir = root / "snapshots"
    output_dir.mkdir(parents=True, exist_ok=True)

    timestamp_str = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    tag_suffix = f"_{tag}" if tag else ""
    archive_name = f"snapshot_{db_name.split('.')[0]}_{timestamp_str}{tag_suffix}.tar.gz"
    archive_path = output_dir / archive_name

    logger.info("Начало создания снапшота для %s...", db_name)

    with tempfile.TemporaryDirectory(prefix="bot_snapshot_") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        payload_dir = tmp_dir / "data"
        payload_dir.mkdir()

        # 1. Горячий бекап ВСЕХ настроенных SQLite WAL БД (основная, archive, wiki) через backup_db
        candidate_dbs = _detect_candidate_dbs(root, db_name)
        backed_up_dbs = []
        for cand_name in candidate_dbs:
            cand_path = root / cand_name
            if not cand_path.exists():
                if cand_name == db_name:
                    logger.warning("Файл БД %s не найден в %s", db_name, root)
                continue
            temp_db_path = payload_dir / cand_name
            logger.info("Сброс WAL и горячее резервное копирование SQLite %s...", cand_name)
            _backup_sqlite_file(cand_path, temp_db_path, root)
            backed_up_dbs.append(cand_name)
            logger.info("БД %s успешно скопирована и верифицирована (%d байт)", cand_name, temp_db_path.stat().st_size)

        # 2. Копирование JSON-файлов состояния
        state_files = [
            "assistant_state.json",
            "bot_state.json",
            "bot_startup_state.json",
            "mirror_backfill_state.json"
        ]
        copied_states = []
        for sf in state_files:
            sf_path = root / sf
            if sf_path.exists():
                shutil.copy2(sf_path, payload_dir / sf)
                copied_states.append(sf)
        logger.info("Скопированы файлы состояния: %s", copied_states)

        # 3. Горячее резервное копирование сессий Telethon (*.session — это SQLite WAL!)
        session_files = sorted(root.glob("*.session"))
        copied_sessions = []
        for sess in session_files:
            # Игнорируем временные/тестовые сессии нулевого размера
            if sess.stat().st_size > 0:
                temp_sess_path = payload_dir / sess.name
                try:
                    _backup_sqlite_file(sess, temp_sess_path, root)
                    copied_sessions.append(sess.name)
                except Exception as sess_err:
                    logger.error("Не удалось выполнить SQLite backup сессии %s: %s", sess.name, sess_err)
                    raise
        logger.info("Скопированы и верифицированы сессии Telethon: %s", copied_sessions)

        # 4. Формирование манифеста с SHA-256
        manifest = {
            "version": 2,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "db_name": db_name,
            "databases": backed_up_dbs,
            "sessions": copied_sessions,
            "files": {}
        }
        for f in payload_dir.iterdir():
            manifest["files"][f.name] = {
                "size": f.stat().st_size,
                "sha256": _calc_sha256(f)
            }

        with open(payload_dir / "manifest.json", "w", encoding="utf-8") as mf:
            json.dump(manifest, mf, indent=2, ensure_ascii=False)

        # 5. Упаковка в tar.gz атомарно через временный файл
        tmp_archive = output_dir / f".{archive_name}.{os.getpid()}_{time.time_ns()}.tmp"
        try:
            with tarfile.open(tmp_archive, "w:gz") as tar:
                for item in payload_dir.iterdir():
                    tar.add(item, arcname=item.name)
            os.replace(tmp_archive, archive_path)
        finally:
            if tmp_archive.exists():
                try:
                    tmp_archive.unlink()
                except OSError as rm_exc:
                    logger.debug("Не удалось удалить временный архив %s: %s", tmp_archive, rm_exc)

    # Симлинк / копия latest_snapshot.tar.gz
    latest_path = output_dir / f"latest_{db_name.split('.')[0]}_snapshot.tar.gz"
    try:
        tmp_latest = output_dir / f".{latest_path.name}.{os.getpid()}_{time.time_ns()}.tmp"
        shutil.copy2(archive_path, tmp_latest)
        os.replace(tmp_latest, latest_path)
    except Exception as e:
        logger.warning("Не удалось обновить latest_snapshot: %s", e)

    prune_old_snapshots(output_dir, keep_hourly=24, keep_daily=7)
    logger.info("Снапшот успешно создан: %s (размер: %d байт)", archive_path, archive_path.stat().st_size)
    return archive_path


def verify_snapshot(archive_path: Path) -> bool:
    logger.info("Верификация снапшота %s...", archive_path)
    if not archive_path.exists():
        logger.error("Файл архива не найден: %s", archive_path)
        return False

    with tempfile.TemporaryDirectory(prefix="bot_verify_") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        try:
            with tarfile.open(archive_path, "r:gz") as tar:
                if hasattr(tarfile, "data_filter"):
                    tar.extractall(tmp_dir, filter="data")
                else:
                    tar.extractall(tmp_dir)
        except Exception as e:
            logger.error("Ошибка распаковки архива: %s", e)
            return False

        manifest_file = tmp_dir / "manifest.json"
        if not manifest_file.exists():
            logger.error("В архиве отсутствует manifest.json!")
            return False

        with open(manifest_file, "r", encoding="utf-8") as mf:
            manifest = json.load(mf)

        root = _get_project_root()
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        import backup_db

        # Проверка контрольных сумм каждого файла и basename безопасности
        for filename, meta in manifest.get("files", {}).items():
            if not filename or filename in (".", "..") or Path(filename).name != filename or "/" in filename or "\\" in filename:
                logger.error("Небезопасное имя файла в манифесте: %r", filename)
                return False
            target_f = tmp_dir / filename
            if not target_f.exists():
                logger.error("Файл %s указан в манифесте, но отсутствует в архиве!", filename)
                return False
            actual_hash = _calc_sha256(target_f)
            if actual_hash != meta["sha256"]:
                logger.error("Несовпадение SHA-256 для %s! Ожидалось %s, получено %s", filename, meta["sha256"], actual_hash)
                return False

            if _is_sqlite_file(filename):
                logger.info("Проверка PRAGMA integrity_check для %s...", filename)
                is_ok, msg = backup_db.verify_database_integrity(target_f)
                if not is_ok:
                    logger.error("PRAGMA integrity_check вернул ошибки для %s: %s", filename, msg)
                    return False
                logger.info("SQLite файл %s прошёл проверку целостности: %s", filename, msg)

    logger.info("Снапшот %s ПОЛНОСТЬЮ ВАЛИДЕН.", archive_path.name)
    return True


def restore_snapshot(archive_path: Path, force: bool = False, keep_restore_backups: int = 5) -> bool:
    if not verify_snapshot(archive_path):
        logger.error("Восстановление отменено: архив поврежден или не прошел верификацию.")
        return False

    root = _get_project_root()
    logger.info("Восстановление состояния в каталог %s...", root)

    with tempfile.TemporaryDirectory(prefix="bot_restore_") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        with tarfile.open(archive_path, "r:gz") as tar:
            if hasattr(tarfile, "data_filter"):
                tar.extractall(tmp_dir, filter="data")
            else:
                tar.extractall(tmp_dir)

        manifest_file = tmp_dir / "manifest.json"
        with open(manifest_file, "r", encoding="utf-8") as mf:
            manifest = json.load(mf)

        # Создаем бекап существующих файлов в ротируемый подкаталог snapshots/restore_backups/
        backup_stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        restore_backups_root = root / "snapshots" / "restore_backups"
        restore_backup_dir = restore_backups_root / f"restore_{backup_stamp}_{os.getpid()}_{time.time_ns()}"

        def _ensure_backup_dir() -> Path:
            restore_backup_dir.mkdir(parents=True, exist_ok=True)
            return restore_backup_dir

        for filename in manifest.get("files", {}):
            if not filename or filename in (".", "..") or Path(filename).name != filename or "/" in filename or "\\" in filename:
                logger.error("Восстановление прервано: небезопасное имя файла %r", filename)
                return False
            target = (root / filename).resolve()
            if target.parent != root.resolve():
                logger.error("Восстановление прервано: путь вне корня проекта %s", target)
                return False

            if target.exists():
                bak_path = _ensure_backup_dir() / filename
                try:
                    shutil.copy2(target, bak_path)
                except Exception as e:
                    logger.warning("Не удалось создать резервную копию для %s: %s", filename, e)

            # Если это SQLite (.db или .session), старые WAL/SHM ОБЯЗАНЫ быть удалены до подмены БД
            if _is_sqlite_file(filename):
                for suffix in ("-wal", "-shm"):
                    stale_wal = root / f"{filename}{suffix}"
                    if stale_wal.exists():
                        try:
                            shutil.copy2(stale_wal, _ensure_backup_dir() / stale_wal.name)
                        except Exception as copy_exc:
                            logger.warning("Не удалось сохранить копию устаревшего WAL %s: %s", stale_wal.name, copy_exc)
                        try:
                            stale_wal.unlink()
                            logger.info("Удален устаревший журнал WAL: %s", stale_wal.name)
                        except Exception as unlink_exc:
                            logger.error("КРИТИЧЕСКАЯ ОШИБКА: не удалось удалить устаревший WAL %s: %s", stale_wal, unlink_exc)
                            raise RuntimeError(
                                f"Cannot remove stale SQLite journal file {stale_wal}: {unlink_exc}"
                            ) from unlink_exc
                        if stale_wal.exists():
                            raise RuntimeError(f"Stale SQLite journal file still exists after unlink: {stale_wal}")

            # Атомарное восстановление через временный файл + os.replace
            src_file = tmp_dir / filename
            tmp_target = root / f".{filename}.restore_{os.getpid()}_{time.time_ns()}.tmp"
            try:
                shutil.copy2(src_file, tmp_target)
                os.replace(tmp_target, target)
            finally:
                if tmp_target.exists():
                    try:
                        tmp_target.unlink()
                    except OSError as rm_exc:
                        logger.debug("Не удалось удалить временный файл %s: %s", tmp_target, rm_exc)
            logger.info("Восстановлен файл: %s (%d байт)", filename, target.stat().st_size)

            # Для баз данных SQLite и сессий проводим финальную валидацию целостности
            if _is_sqlite_file(filename):
                try:
                    if str(root) not in sys.path:
                        sys.path.insert(0, str(root))
                    import backup_db
                    is_ok, msg = backup_db.verify_database_integrity(target)
                    if not is_ok:
                        logger.error("Восстановленный SQLite файл %s не прошел проверку целостности: %s", filename, msg)
                        return False
                    logger.info("Восстановленный SQLite файл %s успешно прошел PRAGMA integrity_check", filename)
                except Exception as e:
                    logger.warning("Не удалось запустить verify_database_integrity для %s: %s", filename, e)

        _prune_restore_backups(restore_backups_root, keep=keep_restore_backups)

    logger.info("Восстановление успешно завершено.")
    return True


def main():
    parser = argparse.ArgumentParser(description="Утилита снапшотирования и failover для StomChat/EndoChat")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--create", action="store_true", help="Создать новый снапшот")
    group.add_argument("--verify", type=str, help="Проверить целостность архива снапшота")
    group.add_argument("--restore", type=str, help="Восстановить состояние из архива снапшота")
    parser.add_argument("--output-dir", type=str, default=None, help="Каталог сохранения снапшотов")
    parser.add_argument("--tag", type=str, default="", help="Дополнительный тег в имени архива")

    args = parser.parse_args()

    if args.create:
        out_dir = Path(args.output_dir) if args.output_dir else None
        res_path = create_snapshot(output_dir=out_dir, tag=args.tag)
        print(f"SNAPSHOT_CREATED: {res_path}")
        sys.exit(0)
    elif args.verify:
        is_ok = verify_snapshot(Path(args.verify))
        sys.exit(0 if is_ok else 1)
    elif args.restore:
        try:
            is_ok = restore_snapshot(Path(args.restore))
        except RuntimeError as exc:
            logger.error("Восстановление аварийно остановлено: %s", exc)
            sys.exit(1)
        sys.exit(0 if is_ok else 1)


if __name__ == "__main__":
    main()
