"""Real-SUT tests for UTF-16 Telegram limits, branding isolation, dynamic bot IDs, JSON extraction, and dead-target guards."""
import json
import sqlite3
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


class PeerIdInvalidError(Exception):
    pass


class InputUserDeactivatedError(Exception):
    pass


def _make_sample_wal_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, text TEXT)")
    conn.execute("INSERT INTO messages (text) VALUES ('clinical sample')")
    conn.commit()
    conn.close()


def test_tg_utf16_len_and_split_html_emoji_limit():
    import html_safe

    assert html_safe.tg_utf16_len("") == 0
    assert html_safe.tg_utf16_len("a") == 1
    assert html_safe.tg_utf16_len("привет") == 6
    assert html_safe.tg_utf16_len("😀") == 2

    raw = "<b>" + ("😀" * 2100) + "</b>"
    assert len(raw) < 4000
    assert html_safe.tg_utf16_len(raw) == 4207

    chunks = html_safe.split_html(raw, limit=4000)
    assert len(chunks) >= 2
    total_emojis = 0
    for chunk in chunks:
        assert html_safe.tg_utf16_len(chunk) <= 4000
        plain = html_safe.html_to_plain(chunk)
        assert html_safe.tg_utf16_len(plain) <= 4000
        body, unclosed = html_safe.balance_html(chunk)
        assert unclosed == []
        assert body == chunk
        total_emojis += plain.count("😀")
    assert total_emojis == 2100

    nested = "<b><i>" + ("Клиника 😀 " * 40) + "</i></b>"
    small_chunks = html_safe.split_html(nested, limit=120)
    assert len(small_chunks) >= 3
    for chunk in small_chunks:
        assert html_safe.tg_utf16_len(chunk) <= 120
        body, unclosed = html_safe.balance_html(chunk)
        assert unclosed == []
        assert body == chunk


def test_safe_truncate_html_respects_utf16_limit_with_emojis():
    import html_safe

    raw = "<b>" + ("😀" * 2050) + "</b>"
    assert len(raw) == 2057
    assert html_safe.tg_utf16_len(raw) == 4107

    truncated = html_safe.safe_truncate_html(raw, max_len=4000)
    assert html_safe.tg_utf16_len(truncated) <= 4000
    assert "[Ответ сокращен" in truncated
    body, unclosed = html_safe.balance_html(truncated)
    assert unclosed == []
    assert body == truncated

    short = "<b>Привет 😀</b>"
    assert html_safe.safe_truncate_html(short, max_len=4000) == short


@pytest.mark.asyncio
async def test_summarizer_and_digest_pdf_do_not_cross_leak_bot_username(monkeypatch):
    import assistant
    import config
    import digest_pdf
    import summarizer

    monkeypatch.setattr(assistant, "BOT_USERNAME", None, raising=False)
    monkeypatch.delenv("BOT_USERNAME", raising=False)
    monkeypatch.delenv("DB_PATH", raising=False)
    monkeypatch.delenv("BOT_DISPLAY_NAME", raising=False)
    monkeypatch.delenv("STOMCHAT_BOT_ID", raising=False)
    monkeypatch.delenv("ENDOCHAT_BOT_ID", raising=False)

    # StomChat environment must NOT pick up ENDOCHAT_BOT_USERNAME
    monkeypatch.setattr(config, "DB_PATH", "stomat_bot.db", raising=False)
    monkeypatch.setattr(config, "BOT_USERNAME", "", raising=False)
    monkeypatch.setattr(config, "BOT_DISPLAY_NAME", "", raising=False)
    monkeypatch.setattr(config, "STOMCHAT_BOT_USERNAME", "", raising=False)
    monkeypatch.setattr(config, "ENDOCHAT_BOT_USERNAME", "endohelp_bot", raising=False)
    monkeypatch.setenv("STOMCHAT_BOT_USERNAME", "")
    monkeypatch.setenv("ENDOCHAT_BOT_USERNAME", "endohelp_bot")

    assert summarizer._is_endo_repo() is False
    assert summarizer._get_bot_username() == "stomchat_bot"
    assert digest_pdf._is_endo_environment() is False
    assert digest_pdf._get_bot_username() == "stomchat_bot"

    # EndoChat environment must NOT pick up STOMCHAT_BOT_USERNAME
    monkeypatch.setattr(config, "DB_PATH", "endo_bot.db", raising=False)
    monkeypatch.setattr(config, "STOMCHAT_BOT_USERNAME", "stomchat_bot", raising=False)
    monkeypatch.setattr(config, "ENDOCHAT_BOT_USERNAME", "", raising=False)
    monkeypatch.setenv("STOMCHAT_BOT_USERNAME", "stomchat_bot")
    monkeypatch.setenv("ENDOCHAT_BOT_USERNAME", "")

    assert summarizer._is_endo_repo() is True
    assert summarizer._get_bot_username() == "endohelp_bot"
    assert digest_pdf._is_endo_environment() is True
    assert digest_pdf._get_bot_username() == "endohelp_bot"

    # Safeguard in summarizer._send_message_once uses UTF-16 length
    emoji_msg = "😀" * 1000  # len=1000, utf16=2000 > 1800
    fake_client = MagicMock()
    fake_client.sends = []

    async def _fake_send(chat_id, text, **_kw):
        fake_client.sends.append(text)
        return MagicMock(id=42)

    fake_client.get_messages = AsyncMock(return_value=[])
    fake_client.send_message = AsyncMock(side_effect=_fake_send)
    await summarizer._send_message_once(fake_client, 123, None, emoji_msg, {}, "daily_teaser")
    assert len(fake_client.sends) == 1
    assert "сокращено системой безопасности" in fake_client.sends[0]


@pytest.mark.asyncio
async def test_known_bot_ids_include_live_ids_and_dynamic_config(tmp_path, monkeypatch):
    import config
    import database
    import tg_safety
    import user_memory

    dynamic_bot_id = 9876543210
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "bot_ids_test.db"), raising=False)
    monkeypatch.setattr(config, "BOT_ID", dynamic_bot_id, raising=False)

    db_ids = set(database._resolve_known_bot_ids())
    tg_ids = tg_safety.get_all_known_bot_ids()
    for expected in (9143871669, 8775535374, dynamic_bot_id):
        assert expected in db_ids
        assert expected in tg_ids
        assert user_memory.is_bot_account(expected) is True

    assert user_memory.is_bot_account(123456, username="doc_ivan", first_name="Иван") is False

    await database.init_db()
    try:
        for bot_uid in (9143871669, 8775535374, dynamic_bot_id):
            await database.set_user_portrait(bot_uid, "Should be ignored", 1)
            await database.save_user_memory(bot_uid, specialty="Терапевт", clinical_summary="Should be ignored")
            mem = await database.get_user_memory(bot_uid)
            assert mem["clinical_summary"] == ""

        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        for idx in range(3):
            for sender_id in (9143871669, 8775535374, dynamic_bot_id, 123456):
                await database.save_message(
                    msg_id=sender_id % 100000 * 10 + idx + 1,
                    sender_id=sender_id,
                    sender_name="Sender",
                    sender_username="sender",
                    text="Достаточно длинное клиническое сообщение для теста фильтра ботов.",
                    date=now,
                )

        unprocessed = await database.get_unprocessed_group_users(min_new_messages=3, limit=20)
        unprocessed_ids = {u["user_id"] for u in unprocessed}
        assert 123456 in unprocessed_ids
        assert 9143871669 not in unprocessed_ids
        assert 8775535374 not in unprocessed_ids
        assert dynamic_bot_id not in unprocessed_ids
    finally:
        pass


@pytest.mark.asyncio
async def test_user_memory_extract_json_object_and_truncated_logging(tmp_path, monkeypatch):
    import config
    import database
    import user_memory

    with_think = (
        '<think>Draft {"wrong": 1}</think>\n'
        'Вот актуализированный профиль:\n'
        '```json\n'
        '{"specialty": "Терапевт", "rewritten_summary": "Работает с OptiBond FL", "new_facts": ["Оптика 3.5x"],}\n'
        '```\n'
        'Готово.'
    )
    parsed = user_memory._extract_json_object(with_think)
    assert parsed == {
        "specialty": "Терапевт",
        "rewritten_summary": "Работает с OptiBond FL",
        "new_facts": ["Оптика 3.5x"],
    }

    prose_wrapped = 'Комментарий до {"specialty": "Эндодонтист", "meta": {"ok": true}} и после'
    assert user_memory._extract_json_object(prose_wrapped) == {
        "specialty": "Эндодонтист",
        "meta": {"ok": True},
    }

    assert user_memory._extract_json_object('<think>{"specialty": "X"') is None
    assert user_memory._extract_json_object("Вот ответ: {") is None
    assert user_memory._extract_json_object("совсем не json") is None

    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "mem_json_test.db"), raising=False)
    await database.init_db()
    user_memory.reset_pm_memory_cooldown(555001)

    logged_errors = []

    def _capture_err(msg, *args, **_kw):
        logged_errors.append(msg % args if args else str(msg))

    fake_resp = MagicMock(text="Предварительный текст ... {")
    with patch.object(user_memory, "generate_gemini_text_async", new=AsyncMock(return_value=(fake_resp, None))), \
         patch.object(user_memory.logger, "error", side_effect=_capture_err):
        await user_memory.update_clinician_memory_async(
            user_id=555001,
            user_message="Вчера пломбировал зуб 3.6 силером BioRoot RCS под микроскопом.",
            bot_response="Отличный протокол.",
            username="doc_test",
            first_name="Олег",
        )

    assert any(
        "Could not parse JSON from memory rewriting" in m and "len=" in m
        for m in logged_errors
    ), f"Expected JSON parse error log, got: {logged_errors}"
    mem = await database.get_user_memory(555001)
    assert mem["clinical_summary"] == ""
    assert json.loads(mem["facts_json"]) == []


@pytest.mark.asyncio
async def test_main_dead_backup_targets_and_daily_poll_gate(tmp_path, monkeypatch):
    import backup_db
    import config
    import main

    # Daily poll gate
    monkeypatch.setattr(config, "ENABLE_DAILY_POLLS", True, raising=False)
    monkeypatch.setattr(config, "POLL_PROD_ENABLED", False, raising=False)
    monkeypatch.setattr(config, "SUMMON_ONLY_GROUP_MODE", False, raising=False)
    assert main._are_daily_polls_enabled() is False

    monkeypatch.setattr(config, "POLL_PROD_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "SUMMON_ONLY_GROUP_MODE", True, raising=False)
    assert main._are_daily_polls_enabled() is False

    monkeypatch.setattr(config, "SUMMON_ONLY_GROUP_MODE", False, raising=False)
    monkeypatch.setattr(config, "ENABLE_DAILY_POLLS", False, raising=False)
    assert main._are_daily_polls_enabled() is False

    monkeypatch.setattr(config, "ENABLE_DAILY_POLLS", True, raising=False)
    assert main._are_daily_polls_enabled() is True

    # Mention names must not cross-read opposite repo env var
    monkeypatch.setattr(main, "_IS_ENDO_BOT", False, raising=False)
    monkeypatch.setattr(main.assistant, "BOT_USERNAME", None, raising=False)
    monkeypatch.setattr(config, "BOT_USERNAME", "", raising=False)
    monkeypatch.delenv("BOT_USERNAME", raising=False)
    monkeypatch.setenv("ENDOCHAT_BOT_USERNAME", "foreign_endo_alias_bot")
    monkeypatch.delenv("STOMCHAT_BOT_USERNAME", raising=False)
    assert "foreign_endo_alias_bot" not in main.bot_mention_names()

    # Dead backup target deduplication persists across 12h TTL expiration
    src_db = tmp_path / "backup_src.db"
    _make_sample_wal_db(src_db)
    monkeypatch.setattr(main, "SCHEDULER_STATE_PATH", str(tmp_path / "bot_state.json"))
    monkeypatch.setattr(main, "SCHEDULER_STATE_BAK_PATH", str(tmp_path / "bot_state.json.bak"))
    monkeypatch.setattr(main, "MY_ID", 1001)
    main._UNREACHABLE_REPORT_TARGETS.clear()
    main._DEAD_BACKUP_TARGETS.clear()

    real_create = backup_db.create_compressed_db_backup

    async def _fake_get_entity(uid):
        if uid == 3003:
            raise PeerIdInvalidError("Peer is invalid")
        return MagicMock()

    async def _fake_send_file(entity, file, caption="", parse_mode=None, force_document=False):
        if entity == 4004:
            raise InputUserDeactivatedError("User is deactivated")
        return MagicMock(id=777)

    bot = MagicMock()
    bot.get_input_entity = AsyncMock(side_effect=_fake_get_entity)
    bot.send_file = AsyncMock(side_effect=_fake_send_file)
    bot.send_message = AsyncMock(return_value=MagicMock(id=888))

    warn_logs = []

    def _capture_warn(msg, *args, **_kw):
        warn_logs.append(msg % args if args else str(msg))

    with patch.object(
        backup_db,
        "create_compressed_db_backup",
        side_effect=lambda _s=None, output_dir=None, **_k: real_create(src_path=src_db, output_dir=output_dir),
    ), patch.object(main.logger, "warning", side_effect=_capture_warn):
        res_day1 = await main.send_db_backup_to_recipients(
            bot,
            recipient_ids=[1001, 3003, 4004],
            report_date=date(2026, 12, 24),
            source_label="daily_backup",
            force=False,
        )

    assert res_day1["sent"] == [1001]
    assert set(res_day1["permanent_failed"]) == {3003, 4004}
    dead_ids = {cid for cid, _reason in main._DEAD_BACKUP_TARGETS}
    assert dead_ids == {3003, 4004}
    warn_count_day1 = sum(1 for m in warn_logs if "постоянно недоступен" in m)
    assert warn_count_day1 == 2

    # Simulate next day after 12h TTL eviction of _UNREACHABLE_REPORT_TARGETS
    main._UNREACHABLE_REPORT_TARGETS.clear()
    calls_before_day2 = bot.get_input_entity.await_count
    sends_before_day2 = bot.send_file.await_count
    warn_logs.clear()

    with patch.object(
        backup_db,
        "create_compressed_db_backup",
        side_effect=lambda _s=None, output_dir=None, **_k: real_create(src_path=src_db, output_dir=output_dir),
    ), patch.object(main.logger, "warning", side_effect=_capture_warn):
        res_day2 = await main.send_db_backup_to_recipients(
            bot,
            recipient_ids=[1001, 3003, 4004],
            report_date=date(2026, 12, 25),
            source_label="daily_backup",
            force=False,
        )

    assert res_day2["sent"] == [1001]
    assert set(res_day2["permanent_failed"]) == {3003, 4004}
    # Only 1001 was probed and sent on day 2; 3003 and 4004 were skipped silently
    assert bot.get_input_entity.await_count == calls_before_day2 + 1
    assert bot.send_file.await_count == sends_before_day2 + 1
    assert not any("постоянно недоступен" in m for m in warn_logs)
