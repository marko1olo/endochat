"""
scripts/seed_moderation_whitelist.py — безопасное первичное заполнение таблицы
moderation_whitelist для всех текущих участников сообщества (с исключением
подтверждённых спам-отправителей, известных ботов и нарушителей из moderation_log).

Использование:
  python scripts/seed_moderation_whitelist.py --dry-run
  python scripts/seed_moderation_whitelist.py --apply --exclude-msg-ids 149600,151566,...
"""

from __future__ import annotations

import argparse
import asyncio
import sqlite3
import sys
from pathlib import Path
from typing import Set, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import database  # noqa: E402
import tg_safety  # noqa: E402


def collect_candidate_user_ids(main_db: Path, archive_db: Path | None) -> tuple[Set[int], dict]:
    con = sqlite3.connect(f"file:{main_db.as_posix()}?mode=ro", uri=True)
    con.execute("PRAGMA query_only=ON")
    counts = {}

    def _fetch_set(sql: str, label: str) -> Set[int]:
        try:
            vals = {int(r[0]) for r in con.execute(sql).fetchall() if r and r[0] and int(r[0]) > 0}
        except sqlite3.OperationalError:
            vals = set()
        counts[label] = len(vals)
        return vals

    s_msg = _fetch_set("SELECT DISTINCT sender_id FROM messages WHERE sender_id > 0", "messages")
    s_pm = _fetch_set("SELECT DISTINCT user_id FROM pm_messages WHERE user_id > 0", "pm_messages")
    s_um = _fetch_set("SELECT DISTINCT user_id FROM user_memories WHERE user_id > 0", "user_memories")
    s_up = _fetch_set("SELECT DISTINCT user_id FROM user_profiles WHERE user_id > 0", "user_profiles")
    s_pv = _fetch_set("SELECT DISTINCT user_id FROM poll_votes WHERE user_id > 0", "poll_votes")
    con.close()

    s_arch: Set[int] = set()
    if archive_db and archive_db.exists():
        con_a = sqlite3.connect(f"file:{archive_db.as_posix()}?mode=ro", uri=True)
        con_a.execute("PRAGMA query_only=ON")
        try:
            s_arch = {
                int(r[0])
                for r in con_a.execute("SELECT DISTINCT sender_id FROM archive_messages WHERE sender_id > 0").fetchall()
                if r and r[0] and int(r[0]) > 0
            }
        except sqlite3.OperationalError:
            s_arch = set()
        con_a.close()
    counts["archive_messages"] = len(s_arch)

    union_ids = s_msg | s_pm | s_um | s_up | s_pv | s_arch
    counts["union_total"] = len(union_ids)
    return union_ids, counts


def resolve_excluded_sender_ids(
    main_db: Path,
    archive_db: Path | None,
    exclude_msg_ids: Set[int],
) -> Tuple[Set[int], Set[int]]:
    excluded: Set[int] = set()
    found_mids: Set[int] = set()

    con = sqlite3.connect(f"file:{main_db.as_posix()}?mode=ro", uri=True)
    con.execute("PRAGMA query_only=ON")
    try:
        if exclude_msg_ids:
            placeholders = ",".join("?" for _ in exclude_msg_ids)
            params = tuple(sorted(exclude_msg_ids))
            for mid, sid in con.execute(
                f"SELECT msg_id, sender_id FROM messages WHERE msg_id IN ({placeholders}) AND sender_id > 0",
                params,
            ).fetchall():
                found_mids.add(int(mid))
                excluded.add(int(sid))
        # Также исключаем уже пойманных спамеров из moderation_log
        try:
            for (sid,) in con.execute(
                "SELECT DISTINCT sender_id FROM moderation_log "
                "WHERE sender_id > 0 AND action IN ('mute_delete', 'quarantine_delete', 'delete_only', 'mute_only', 'manual_ban')"
            ).fetchall():
                excluded.add(int(sid))
        except sqlite3.OperationalError:
            pass
    finally:
        con.close()

    if exclude_msg_ids and archive_db and archive_db.exists():
        placeholders = ",".join("?" for _ in exclude_msg_ids)
        params = tuple(sorted(exclude_msg_ids))
        con_a = sqlite3.connect(f"file:{archive_db.as_posix()}?mode=ro", uri=True)
        con_a.execute("PRAGMA query_only=ON")
        try:
            for mid, sid in con_a.execute(
                f"SELECT msg_id, sender_id FROM archive_messages WHERE msg_id IN ({placeholders}) AND sender_id > 0",
                params,
            ).fetchall():
                found_mids.add(int(mid))
                excluded.add(int(sid))
        except sqlite3.OperationalError:
            pass
        finally:
            con_a.close()

    missing_mids = exclude_msg_ids - found_mids
    return excluded, missing_mids


def main() -> int:
    parser = argparse.ArgumentParser(description="Seed moderation_whitelist from existing non-spam DB members.")
    parser.add_argument("--apply", action="store_true", help="Write entries into DB (default is dry-run).")
    parser.add_argument("--dry-run", action="store_true", help="Only print summary counts.")
    parser.add_argument("--exclude-msg-ids", default="", help="Comma-separated spam msg_ids whose senders must be excluded.")
    parser.add_argument("--source", default="initial_seed_20261229", help="Tag stored in moderation_whitelist.source.")
    args = parser.parse_args()

    db_path = Path(str(getattr(config, "DB_PATH", "stomat_bot.db")))
    if not db_path.is_absolute():
        db_path = ROOT / db_path
    arch_candidates = [ROOT / "endo_archive.db"] if "endo" in db_path.name.lower() else [ROOT / "stomat_archive.db"]
    arch_db = next((p for p in arch_candidates if p.exists()), None)

    exclude_mids = {
        int(tok.strip())
        for tok in str(args.exclude_msg_ids or "").split(",")
        if tok.strip().isdigit()
    }
    union_ids, counts = collect_candidate_user_ids(db_path, arch_db)
    excluded_uids, missing_mids = resolve_excluded_sender_ids(db_path, arch_db, exclude_mids)
    if missing_mids:
        print(f"WARNING: unresolved --exclude-msg-ids (not found in DB/archive): {sorted(missing_mids)}")

    bot_id = int(getattr(config, "BOT_ID", 0) or 0)
    if bot_id > 0:
        excluded_uids.add(bot_id)
    known_bots_fn = getattr(tg_safety, "get_all_known_bot_ids", None)
    if callable(known_bots_fn):
        for bid in (known_bots_fn() or ()):
            if isinstance(bid, int) and bid > 0:
                excluded_uids.add(bid)

    final_ids = sorted(union_ids - excluded_uids)
    print(f"DB={db_path.name} archive={(arch_db.name if arch_db else 'none')}")
    print(f"Counts={counts}")
    print(f"Excluded senders={len(excluded_uids)} (from {len(exclude_mids) - len(missing_mids)}/{len(exclude_mids)} spam msg_ids + bots + mod_log)")
    print(f"Final whitelist size={len(final_ids)}")

    if not args.apply:
        print("DRY-RUN: no changes written.")
        return 0

    async def _run_apply() -> int:
        await database.init_db()
        entries = [
            {"user_id": uid, "added_by": 0, "reason": "existing_community_member", "source": args.source}
            for uid in final_ids
        ]
        return await database.bulk_add_whitelist(entries)

    inserted = asyncio.run(_run_apply())
    ckpt_ok = database.checkpoint_wal(mode="PASSIVE")
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    total_wl = int(con.execute("SELECT COUNT(*) FROM moderation_whitelist").fetchone()[0])
    con.close()
    print(f"APPLIED: inserted={inserted} total_in_moderation_whitelist={total_wl} wal_checkpoint_passive_ok={ckpt_ok}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
