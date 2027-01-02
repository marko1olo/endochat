"""
conftest.py — корневой конфиг pytest для StomChat.

Две категории тестов:
  - PYTEST-тесты: нативные def test_* / class Test* → запускаются pytest'ом.
  - СКРИПТ-тесты (96 файлов в collect_ignore): старый формат PASS/FAIL + sys.exit(0/1)
    на уровне модуля → запускаются напрямую python <test> через run_all_suites.py.

При попытке pytest собрать скрипт-тест он делает sys.exit при импорте
и вызывает INTERNALERROR. Поэтому они исключены из сбора здесь.
"""
import os
import shutil
import tempfile

_SESSION_TEMP_DIR = None


def pytest_configure(config):
    """Redirect mutable runtime files into a session temp dir before test imports."""
    global _SESSION_TEMP_DIR
    if _SESSION_TEMP_DIR is None:
        _SESSION_TEMP_DIR = tempfile.mkdtemp(prefix="stomchat_pytest_")

    env_defaults = {
        "STOMCHAT_LOG_PATH": os.path.join(_SESSION_TEMP_DIR, "bot_test.log"),
        "STOMCHAT_HEARTBEAT_PATH": os.path.join(_SESSION_TEMP_DIR, "bot_test_heartbeat.json"),
        "STOMCHAT_SUMMARY_STATUS_PATH": os.path.join(_SESSION_TEMP_DIR, "bot_test_summary_status.json"),
        "STOMCHAT_WATCHDOG_DUMP_PATH": os.path.join(_SESSION_TEMP_DIR, "bot_test_watchdog_dump.txt"),
        "SCHEDULER_STATE_PATH": os.path.join(_SESSION_TEMP_DIR, "bot_test_state.json"),
        "STOMCHAT_MEDIA_TEMP_DIR": os.path.join(_SESSION_TEMP_DIR, "temp_media"),
        "STOMCHAT_VISION_CACHE_FILE": os.path.join(_SESSION_TEMP_DIR, "vision_cache.json"),
        "STOMCHAT_PDF_OUTPUT_DIR": os.path.join(_SESSION_TEMP_DIR, "pdf_digests"),
    }
    for key, value in env_defaults.items():
        os.environ.setdefault(key, value)


def pytest_unconfigure(config):
    global _SESSION_TEMP_DIR
    if _SESSION_TEMP_DIR:
        shutil.rmtree(_SESSION_TEMP_DIR, ignore_errors=True)
        _SESSION_TEMP_DIR = None

collect_ignore = [
    "tests/test_bot_modernization_4features.py",
    "tests/test_budget_nesting.py",
    "tests/test_case_simulator.py",
    "tests/test_chat_statistics.py",
    "tests/test_clip_single.py",
    "tests/test_commands_surface.py",
    "tests/test_config_contract.py",
    "tests/test_dead_tools.py",
    "tests/test_debt_registry.py",
    "tests/test_dialogue_reply_limit.py",
    "tests/test_digest_formatting.py",
    "tests/test_digest_window.py",
    "tests/test_distill_pipeline.py",
    "tests/test_distill_scripts_safety.py",
    "tests/test_edit_delete.py",
    "tests/test_fix_db.py",
    "tests/test_fix_pm.py",
    "tests/test_fix_pm2.py",
    "tests/test_fix_scheduler.py",
    "tests/test_fix_subprocess.py",
    "tests/test_fix_vision.py",
    "tests/test_fix_weekly.py",
    "tests/test_flood_discipline.py",
    "tests/test_gemini_knowledge_json.py",
    "tests/test_gemini_pacing.py",
    "tests/test_group_command_triggers.py",
    "tests/test_group_ping_job.py",
    "tests/test_group_quiz.py",
    "tests/test_group_summary.py",
    "tests/test_import_safety.py",
    "tests/test_isolation.py",
    "tests/test_json_scan.py",
    "tests/test_key_health.py",
    "tests/test_llm_failover.py",
    "tests/test_media_diagnostics.py",
    "tests/test_media_loop_guard.py",
    "tests/test_media_recovery.py",
    "tests/test_media_selection.py",
    "tests/test_media_stderr.py",
    "tests/test_message_splitting.py",
    "tests/test_observability.py",
    "tests/test_passive_gate.py",
    "tests/test_ping_policy.py",
    "tests/test_pm_experience.py",
    "tests/test_prompt_context.py",
    "tests/test_protocols_ui.py",
    "tests/test_rag_quality.py",
    "tests/test_reachable.py",
    "tests/test_redteam_group_safety.py",
    "tests/test_report_targets.py",
    "tests/test_round3.py",
    "tests/test_routing_behaviour.py",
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
    "tests/test_taxonomy_single.py",
    "tests/test_tg_delivery.py",
    "tests/test_thread_dedupe.py",
    "tests/test_trigger_discipline.py",
    "tests/test_video_import.py",
    "tests/test_vision_budget.py",
    "tests/test_vision_pipeline.py",
    "tests/test_vision_safety.py",
    "tests/test_voice_offline.py",
    "tests/test_voice_pipeline.py",
    "tests/test_web_lookup.py",
    "tests/test_wiki_pagination.py",
    "tests/test_wipe_tracking.py",
    "tests/test_zero_mirroring_redteam.py",
    # sys.exit внутри if/try на уровне модуля (deep scan):
    "tests/test_exhaustion_retry_backoff.py",
    "tests/test_offline_catchup.py",
    "tests/test_verify_challenger_3.py",
    "tests/test_zero_slash_and_menu.py",
    # Скрипт-тесты без def test_* (изоляция от глобальных мутаций):
    "tests/test_archive_dump.py",
    "tests/test_bookmarks_ux.py",
    "tests/test_digest_branding_redteam.py",
    "tests/test_fix_group_quiz_buttons.py",
    "tests/test_memory_performance_redteam.py",
    "tests/test_memory_redteam_inquisitor.py",
    "tests/test_passive_probability_and_rescue_redteam.py",
    "tests/test_summary_dynamic_redteam.py",
    "tests/test_user_memory.py",
    "tests/test_vision_cache.py",
    "tests/test_vision_clean.py",
]
