# -*- coding: utf-8 -*-
"""
tests/conftest.py — per-test isolation for live state, cooldown, watchdog, and DB paths.

Guarantees pytest runs never mutate live `assistant_state.json` (`.tmp`/`.bak`),
`stomat_bot.db`, `bot_summary_status.json`, `bot_heartbeat.json`,
`bot_startup_state.json`, `bot_watchdog_dump.txt`, `bot.log`, `shadow_assistant.log`,
`vision_cache.json`, `temp_media/`, `pdf_digests/`, LLM cooldown/ban/failure JSON files,
or `keenable_cooldowns.json`.

Notes:
- Defines only pytest fixtures (no module-level side effects), so importing this module
  as a script is safe.
- Leaves `config.WIKI_DB_PATH` and `config.ARCHIVE_DB_PATH` untouched so read-only corpus
  tests keep working.
- Redirects `config.DB_PATH` to a non-existent per-test path; tests that explicitly fall
  back to read-only `stomat_bot.db` when `config.DB_PATH` does not exist (e.g.
  `test_clinician_memory_hygiene.py`) continue to work safely without creating or writing
  to the live database.
"""

from __future__ import annotations

import sys

import pytest


@pytest.fixture(autouse=True)
def _isolate_live_state_and_db(tmp_path_factory, monkeypatch):
    """Redirect mutable runtime state/cooldown/DB/media/PDF paths into a per-test temp dir."""
    iso_dir = tmp_path_factory.mktemp("stomchat_iso")

    log_path = str(iso_dir / "bot_test.log")
    assistant_log_path = str(iso_dir / "shadow_assistant.log")
    heartbeat_path = str(iso_dir / "bot_heartbeat.json")
    summary_status_path = str(iso_dir / "bot_summary_status.json")
    startup_state_path = str(iso_dir / "bot_startup_state.json")
    watchdog_dump_path = str(iso_dir / "bot_watchdog_dump.txt")
    sched_path = str(iso_dir / "bot_state.json")
    media_temp_dir = str(iso_dir / "temp_media")
    vision_cache_file = str(iso_dir / "vision_cache.json")
    pdf_output_dir = str(iso_dir / "pdf_digests")

    # Set env vars so any late imports inside a test also resolve into iso_dir.
    monkeypatch.setenv("STOMCHAT_LOG_PATH", log_path)
    monkeypatch.setenv("STOMCHAT_HEARTBEAT_PATH", heartbeat_path)
    monkeypatch.setenv("STOMCHAT_SUMMARY_STATUS_PATH", summary_status_path)
    monkeypatch.setenv("STOMCHAT_WATCHDOG_DUMP_PATH", watchdog_dump_path)
    monkeypatch.setenv("SCHEDULER_STATE_PATH", sched_path)
    monkeypatch.setenv("STOMCHAT_MEDIA_TEMP_DIR", media_temp_dir)
    monkeypatch.setenv("STOMCHAT_VISION_CACHE_FILE", vision_cache_file)
    monkeypatch.setenv("STOMCHAT_PDF_OUTPUT_DIR", pdf_output_dir)

    import assistant
    import blocking_tools
    import config
    import digest_pdf
    import gemini_client
    import media_tools
    import runtime_guard
    import vision

    # Do not overwrite WIKI_DB_PATH / ARCHIVE_DB_PATH (read-only tests rely on them).
    monkeypatch.setattr(config, "DB_PATH", str(iso_dir / "isolated_stomat_bot.db"), raising=False)

    state_path = iso_dir / "assistant_state.json"
    monkeypatch.setattr(assistant, "STATE_PATH", str(state_path), raising=False)
    monkeypatch.setattr(assistant, "STATE_TMP_PATH", str(state_path) + ".tmp", raising=False)
    monkeypatch.setattr(assistant, "STATE_BAK_PATH", str(state_path) + ".bak", raising=False)
    monkeypatch.setattr(assistant, "LOG_PATH", assistant_log_path, raising=False)

    monkeypatch.setattr(runtime_guard, "LOG_PATH", log_path, raising=False)
    monkeypatch.setattr(runtime_guard, "SUMMARY_STATUS_PATH", summary_status_path, raising=False)
    monkeypatch.setattr(runtime_guard, "HEARTBEAT_PATH", heartbeat_path, raising=False)
    monkeypatch.setattr(runtime_guard, "STARTUP_STATE_PATH", startup_state_path, raising=False)
    monkeypatch.setattr(runtime_guard, "WATCHDOG_DUMP_PATH", watchdog_dump_path, raising=False)

    monkeypatch.setattr(gemini_client, "BANNED_MODELS_FILE", str(iso_dir / "banned_models.json"), raising=False)
    monkeypatch.setattr(gemini_client, "BANNED_MODEL_REASONS_FILE", str(iso_dir / "banned_model_reasons.json"), raising=False)
    monkeypatch.setattr(gemini_client, "KEY_COOLDOWN_FILE", str(iso_dir / "key_cooldowns.json"), raising=False)
    monkeypatch.setattr(gemini_client, "MODEL_KEY_COOLDOWN_FILE", str(iso_dir / "model_key_cooldowns.json"), raising=False)
    monkeypatch.setattr(gemini_client, "MODEL_FAILURES_FILE", str(iso_dir / "model_failures.json"), raising=False)
    monkeypatch.setattr(gemini_client, "GROUNDING_COOLDOWN_FILE", str(iso_dir / "grounding_cooldowns.json"), raising=False)

    monkeypatch.setattr(blocking_tools, "_KEENABLE_COOLDOWNS_FILE", str(iso_dir / "keenable_cooldowns.json"), raising=False)
    monkeypatch.setattr(media_tools, "MEDIA_TEMP_DIR", media_temp_dir, raising=False)
    monkeypatch.setattr(vision, "VISION_CACHE_FILE", vision_cache_file, raising=False)
    monkeypatch.setattr(digest_pdf, "PDF_OUTPUT_DIR", pdf_output_dir, raising=False)

    main_mod = sys.modules.get("main")
    if main_mod is not None:
        monkeypatch.setattr(main_mod, "SCHEDULER_STATE_PATH", sched_path, raising=False)
        monkeypatch.setattr(main_mod, "SCHEDULER_STATE_BAK_PATH", sched_path + ".bak", raising=False)
        monkeypatch.setattr(main_mod, "MEDIA_TEMP_DIR", media_temp_dir, raising=False)
