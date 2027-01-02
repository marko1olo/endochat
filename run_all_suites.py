"""
run_all_suites.py — запускает скрипт-тесты напрямую через python и батчит pytest-тесты
в один вызов pytest без двойных запусков.

Две категории тестов проекта:
  1. СКРИПТ-тесты (в collect_ignore либо с sys.exit на уровне модуля / без def test_*)
     → запускаются напрямую через python <test>.
  2. PYTEST-тесты (нативные def test_* / class Test* вне collect_ignore)
     → запускаются ОДНИМ батчем: python -m pytest <files...> -q --tb=short --no-header.
"""
import argparse
import ast
import concurrent.futures
import os
import subprocess
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

_REPO_ROOT = Path(__file__).resolve().parent
_cwd = os.path.basename(os.getcwd()).lower()
bot_label = "STOMCHAT" if "stom" in _cwd else ("ENDOCHAT" if "endo" in _cwd else "BOT")

# --- КРИТИЧЕСКИЕ СТРАЖИ (запускаются первыми) ---
SENTINEL = [
    "tests/test_config_contract.py",
    "tests/test_import_safety.py",
    "tests/test_isolation.py",
    "tests/test_json_scan.py",
    "tests/test_dead_tools.py",
    "tests/test_reachable.py",
]

# --- ОСНОВНЫЕ ИНКВИЗИТОРЫ И REDTEAM ---
INQUISITORS = [
    "tests/test_reaction_engine.py",
    "tests/test_chairside_tools.py",
    "tests/test_clinical_rescue.py",
    "tests/test_album_antidup.py",
    "tests/test_routing_behaviour.py",
    "tests/test_group_command_triggers.py",
    "tests/test_validator_policy.py",
    "tests/test_taxonomy_single.py",
    "tests/test_validator_coverage.py",
    "tests/test_fix_db.py",
    "tests/test_storage_subsystem.py",
    "tests/test_protocols_ui.py",
    "tests/test_intent_routing.py",
    "tests/test_memory_redteam_inquisitor.py",
    "tests/test_clinician_memory_hygiene.py",
    "tests/test_voice_media_inquisitor.py",
    "tests/test_pm_clinical_flow_inquisitor.py",
    "tests/test_llm_load_balance_inquisitor.py",
    "tests/test_redteam_group_safety.py",
    "tests/test_interactive_case_quiz_inquisitor.py",
    "tests/test_concurrency_ram_inquisitor.py",
    "tests/test_pm_flow_resiliency_redteam.py",
    "tests/test_ping_policy.py",
    "tests/test_group_ping_job.py",
    "tests/test_pm_persistence_inquisitor.py",
    "tests/test_memory_retrieval_redteam.py",
    "tests/test_memory_injection_redteam.py",
    "tests/test_memory_performance_redteam.py",
    "tests/test_passive_probability_and_rescue_redteam.py",
    "tests/test_inflight_followup_triage_redteam.py",
    "tests/test_poll_antidup_inquisitor.py",
    "tests/test_zero_mirroring_redteam.py",
    "tests/test_emergency_group_fastpath.py",
    "tests/test_audit_20h_deep_repair.py",
    "tests/test_llm_cascade_budget_audit.py",
    "tests/test_audit_fixes_20h.py",
    "tests/test_inquisitor_fixes_72h.py",
]

# --- РАСШИРЕННЫЕ СКРИПТ-ТЕСТЫ ---
EXTENDED = [
    "tests/test_bot_modernization_4features.py",
    "tests/test_budget_nesting.py",
    "tests/test_case_simulator.py",
    "tests/test_chat_statistics.py",
    "tests/test_clip_single.py",
    "tests/test_commands_surface.py",
    "tests/test_debt_registry.py",
    "tests/test_dialogue_reply_limit.py",
    "tests/test_digest_formatting.py",
    "tests/test_digest_window.py",
    "tests/test_distill_pipeline.py",
    "tests/test_distill_scripts_safety.py",
    "tests/test_edit_delete.py",
    "tests/test_exhaustion_retry_backoff.py",
    "tests/test_fix_pm.py",
    "tests/test_fix_pm2.py",
    "tests/test_fix_scheduler.py",
    "tests/test_fix_subprocess.py",
    "tests/test_fix_vision.py",
    "tests/test_fix_weekly.py",
    "tests/test_flood_discipline.py",
    "tests/test_gemini_knowledge_json.py",
    "tests/test_gemini_pacing.py",
    "tests/test_group_quiz.py",
    "tests/test_group_summary.py",
    "tests/test_key_health.py",
    "tests/test_llm_failover.py",
    "tests/test_media_diagnostics.py",
    "tests/test_media_loop_guard.py",
    "tests/test_media_recovery.py",
    "tests/test_media_selection.py",
    "tests/test_media_stderr.py",
    "tests/test_message_splitting.py",
    "tests/test_observability.py",
    "tests/test_offline_catchup.py",
    "tests/test_passive_gate.py",
    "tests/test_pm_experience.py",
    "tests/test_prompt_context.py",
    "tests/test_rag_quality.py",
    "tests/test_report_targets.py",
    "tests/test_round3.py",
    "tests/test_savdel_taxonomy.py",
    "tests/test_scheduler_state.py",
    "tests/test_schema_migration.py",
    "tests/test_search_case.py",
    "tests/test_search_command.py",
    "tests/test_silence_all_paths.py",
    "tests/test_silence_policy.py",
    "tests/test_silent_failures.py",
    "tests/test_snapshot_document.py",
    "tests/test_startup_boot.py",
    "tests/test_startup_watchdog.py",
    "tests/test_state_atomicity.py",
    "tests/test_style_setting.py",
    "tests/test_summary_delivery.py",
    "tests/test_table_rendering_pipeline.py",
    "tests/test_tg_delivery.py",
    "tests/test_thread_dedupe.py",
    "tests/test_trigger_discipline.py",
    "tests/test_verify_challenger_3.py",
    "tests/test_video_import.py",
    "tests/test_vision_budget.py",
    "tests/test_vision_pipeline.py",
    "tests/test_vision_safety.py",
    "tests/test_voice_offline.py",
    "tests/test_voice_pipeline.py",
    "tests/test_web_lookup.py",
    "tests/test_wiki_pagination.py",
    "tests/test_wipe_tracking.py",
    "tests/test_zero_slash_and_menu.py",
    "tests/test_archive_dump.py",
    "tests/test_bookmarks_ux.py",
    "tests/test_digest_branding_redteam.py",
    "tests/test_fix_group_quiz_buttons.py",
    "tests/test_summary_dynamic_redteam.py",
    "tests/test_user_memory.py",
    "tests/test_vision_cache.py",
    "tests/test_vision_clean.py",
]

# --- ДОПОЛНИТЕЛЬНЫЕ PYTEST-НАБОРЫ РЕГРЕССИЙ (выполняются общим батчем pytest) ---
PYTEST_REGRESSION = [
    "tests/test_poll_engine.py",
    "tests/test_lane5_fixes.py",
    "tests/test_lane6_fixes.py",
    "tests/test_lane7_infra.py",
]


def _norm_rel(path: str) -> str:
    return path.replace("\\", "/")


def load_collect_ignore(conftest_path: Path | None = None) -> set[str]:
    """Read collect_ignore from root conftest.py via AST without importing test modules."""
    target = conftest_path or (_REPO_ROOT / "conftest.py")
    if not target.exists():
        return set()
    tree = ast.parse(target.read_text(encoding="utf-8", errors="replace"), filename=str(target))
    ignored: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id == "collect_ignore" and isinstance(node.value, (ast.List, ast.Tuple, ast.Set)):
                    for elt in node.value.elts:
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                            ignored.add(_norm_rel(elt.value))
    return ignored


def _is_main_guard(node: ast.If) -> bool:
    test = node.test
    return (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and test.left.id == "__name__"
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Eq)
        and len(test.comparators) == 1
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value == "__main__"
    )


def _node_has_module_exit(node: ast.AST) -> bool:
    """Detect module-level sys.exit()/exit()/raise SystemExit outside def/class/main guard."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return False
    if isinstance(node, ast.If) and _is_main_guard(node):
        return False
    if isinstance(node, ast.Raise):
        exc = node.exc
        if isinstance(exc, ast.Name) and exc.id == "SystemExit":
            return True
        if isinstance(exc, ast.Call) and isinstance(exc.func, ast.Name) and exc.func.id == "SystemExit":
            return True
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "sys" and func.attr == "exit":
            return True
        if isinstance(func, ast.Name) and func.id == "exit":
            return True
    for child in ast.iter_child_nodes(node):
        if _node_has_module_exit(child):
            return True
    return False


def is_script_test(test_path: str, collect_ignore: set[str], repo_root: Path | None = None) -> bool:
    """Return True if test_path must run via direct `python <test>` instead of pytest."""
    norm = _norm_rel(test_path)
    if norm in collect_ignore:
        return True
    full_path = (repo_root or _REPO_ROOT) / norm
    if not full_path.exists():
        return True
    try:
        tree = ast.parse(full_path.read_text(encoding="utf-8", errors="replace"), filename=str(full_path))
    except SyntaxError:
        return True

    has_test_def = any(
        (isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test_"))
        or (isinstance(n, ast.ClassDef) and n.name.startswith("Test"))
        for n in tree.body
    )
    has_module_exit = any(_node_has_module_exit(n) for n in tree.body)
    return has_module_exit or (not has_test_def)


def classify_tests(
    tests: list[str],
    collect_ignore: set[str] | None = None,
    repo_root: Path | None = None,
) -> tuple[list[str], list[str]]:
    """Deduplicate tests and partition cleanly into (pytest_tests, script_tests)."""
    ignored = load_collect_ignore() if collect_ignore is None else {_norm_rel(p) for p in collect_ignore}
    unique_tests = list(dict.fromkeys(_norm_rel(t) for t in tests))
    pytest_tests: list[str] = []
    script_tests: list[str] = []
    for test in unique_tests:
        if is_script_test(test, ignored, repo_root=repo_root):
            script_tests.append(test)
        else:
            pytest_tests.append(test)
    return pytest_tests, script_tests


def _run_script_test(test: str, timeout: int) -> tuple[str, bool, str, str, str]:
    try:
        res = subprocess.run(
            [sys.executable, test],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return test, False, f"TIMED OUT (>{timeout}s)", "", ""
    if res.returncode == 0:
        lines = [line for line in (res.stdout or "").strip().split("\n") if line.strip()]
        return test, True, lines[-1] if lines else "OK", "", ""
    return test, False, f"rc={res.returncode}", res.stdout or "", res.stderr or ""


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run StomChat/EndoChat script suites directly and pytest suites in one batch.")
    parser.add_argument("--list", "--dry-run", dest="dry_run", action="store_true", help="Print classified tests without executing them.")
    parser.add_argument("--only", nargs="+", default=None, help="Run only tests whose path contains any given substring.")
    parser.add_argument("--workers", type=int, default=1, help="Parallel worker count for script tests (default: 1, max: 4).")
    parser.add_argument("--timeout", type=int, default=120, help="Per-script timeout in seconds (default: 120).")
    parser.add_argument("--pytest-timeout", type=int, default=300, help="Timeout in seconds for batched pytest run (default: 300).")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    all_candidates = SENTINEL + INQUISITORS + EXTENDED + PYTEST_REGRESSION
    if args.only:
        needles = [s.lower() for s in args.only]
        all_candidates = [t for t in all_candidates if any(n in t.lower() for n in needles)]

    collect_ignore = load_collect_ignore()
    pytest_tests, script_tests = classify_tests(all_candidates, collect_ignore=collect_ignore)
    total = len(pytest_tests) + len(script_tests)

    print(f"==================== RUNNING ALL SUITES ({total} UNIQUE SUITES) ====================", flush=True)
    print(f"  Script suites (direct python): {len(script_tests)}  |  Pytest suites (single batch): {len(pytest_tests)}", flush=True)
    print(flush=True)

    if args.dry_run:
        print("[SCRIPT TESTS]")
        for t in script_tests:
            print(f"  {t}")
        print("[PYTEST BATCH]")
        for t in pytest_tests:
            print(f"  {t}")
        return 0

    if total == 0:
        print("No matching tests selected.", flush=True)
        return 0

    passed_suites = 0
    failed_list: list[str] = []
    workers = max(1, min(args.workers, 4))

    if script_tests:
        if workers == 1:
            results = [_run_script_test(test, args.timeout) for test in script_tests]
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                results = list(pool.map(lambda t: _run_script_test(t, args.timeout), script_tests))

        for test, ok, summary, out, err in results:
            if ok:
                passed_suites += 1
                print(f"  [PASS] {test:60} -> {summary}", flush=True)
            else:
                failed_list.append(test)
                print(f"  [FAIL] {test:60} -> {summary}", flush=True)
                if out:
                    print("STDOUT:", out[-1200:], flush=True)
                if err:
                    print("STDERR:", err[-400:], flush=True)

    if pytest_tests:
        cmd = [sys.executable, "-m", "pytest", *pytest_tests, "-q", "--tb=short", "--no-header"]
        print(f"  [PYTEST BATCH] running {len(pytest_tests)} files in one process...", flush=True)
        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=args.pytest_timeout,
            )
            if res.returncode == 0:
                lines = [line for line in (res.stdout or "").strip().split("\n") if line.strip()]
                last_line = lines[-1] if lines else "OK"
                passed_suites += len(pytest_tests)
                print(f"  [PASS] pytest batch ({len(pytest_tests)} files) -> {last_line}", flush=True)
            else:
                failed_list.append(f"pytest_batch({len(pytest_tests)} files)")
                print(f"  [FAIL] pytest batch ({len(pytest_tests)} files) -> rc={res.returncode}", flush=True)
                if res.stdout:
                    print("STDOUT:", res.stdout[-2400:], flush=True)
                if res.stderr:
                    print("STDERR:", res.stderr[-800:], flush=True)
        except subprocess.TimeoutExpired:
            failed_list.append(f"pytest_batch({len(pytest_tests)} files)")
            print(f"  [FAIL] pytest batch ({len(pytest_tests)} files) -> TIMED OUT (>{args.pytest_timeout}s)", flush=True)

    print(flush=True)
    if failed_list:
        print(f"SOME {bot_label} TESTS FAILED! ({len(failed_list)} failed items)", flush=True)
        print("Failed:", ", ".join(failed_list), flush=True)
        return 1
    print(f"ALL {bot_label} TEST SUITES ({passed_suites}/{total}) ARE 100% GREEN!", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
