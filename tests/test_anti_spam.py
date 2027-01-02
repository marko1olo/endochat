import asyncio
import inspect
import os
import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import anti_spam
import clinical_cognitive_core
import config
import database
import proactive_outreach
import tg_safety


@pytest.fixture
def isolated_mod_db(tmp_path, monkeypatch):
    db_file = tmp_path / "test_mod.db"
    monkeypatch.setattr(config, "DB_PATH", str(db_file))
    monkeypatch.setattr(config, "SOURCE_CHAT_ID", -1001234567890)
    monkeypatch.setattr(config, "ADMIN_USER_IDS", [900001], raising=False)
    monkeypatch.setattr(config, "MODERATION_ALERT_IDS", [900001, 900002], raising=False)
    monkeypatch.setattr(config, "ANTISPAM_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "ANTISPAM_MODE", "enforce", raising=False)
    monkeypatch.setattr(config, "ANTISPAM_MUTE_DAYS", 30, raising=False)
    monkeypatch.setattr(config, "ANTISPAM_QUARANTINE_HOURS", 24, raising=False)
    monkeypatch.setattr(config, "ANTISPAM_TRUSTED_MSG_COUNT", 10, raising=False)
    anti_spam._BOT_RIGHTS_CACHE.clear()
    anti_spam._RECENT_HANDLED_EVENTS.clear()
    anti_spam._RECENT_ALERT_DEDUP.clear()
    anti_spam._RECENT_SENDER_WINDOW.clear()
    asyncio.run(database.init_db())
    return db_file


def _make_event(text, *, msg_id=101, sender_id=500001, chat_id=-1001234567890, entities=None, reply_markup=None, reply_to=None, media=None):
    msg = SimpleNamespace(
        id=msg_id,
        message=text,
        sender_id=sender_id,
        chat_id=chat_id,
        entities=entities or [],
        reply_markup=reply_markup,
        reply_to_msg_id=reply_to,
        reply_to=None,
        fwd_from=None,
        media=media,
    )
    return SimpleNamespace(chat_id=chat_id, sender_id=sender_id, message=msg)


def test_mute_and_unmute_kwargs_match_real_telethon_edit_permissions_signature():
    from telethon import TelegramClient

    sig = inspect.signature(TelegramClient.edit_permissions)
    valid_params = set(sig.parameters.keys())
    mute_kw = anti_spam._build_mute_kwargs(datetime.now(timezone.utc))
    unmute_kw = anti_spam._build_unmute_kwargs()
    assert "embed_link_previews" in mute_kw and "embed_links" not in mute_kw
    assert "embed_link_previews" in unmute_kw and "embed_links" not in unmute_kw
    assert set(mute_kw.keys()) <= valid_params, f"Invalid mute kwargs: {set(mute_kw) - valid_params}"
    assert set(unmute_kw.keys()) <= valid_params, f"Invalid unmute kwargs: {set(unmute_kw) - valid_params}"


def test_signal_extraction_catches_homoglyphs_greek_bom_urls_webpreview_and_ignores_zwj():
    # Latin homoglyph phishing (Dec 2026 StomChat pattern)
    sig_h = anti_spam.extract_message_signals("Наш чат «Yчимся вмeсте» переноситcя ‼️ Для продолжения oбщения")
    assert sig_h.has_mixed_script_word is True
    assert sig_h.is_migration_lure is True
    assert any("омоглифы" in t for t in sig_h.clue_tags)

    # Greek homoglyph evasion (red-team #6)
    sig_g = anti_spam.extract_message_signals("Чат «Υчимся вμесте» пεреносится")
    assert sig_g.has_mixed_script_word is True
    assert sig_g.is_migration_lure is True

    # 'pro' substring must NOT hide homoglyphs in 'Рrодолжения'
    sig_p = anti_spam.extract_message_signals("Наш чат «Рrодолжения» переезжает")
    assert sig_p.has_mixed_script_word is True

    # Bare domain without trailing slash & tg://join?invite=...
    sig_dom = anti_spam.extract_message_signals("Переходи на scam.ru или bit.ly")
    assert "scam.ru" in sig_dom.all_urls and "bit.ly" in sig_dom.all_urls
    assert sig_dom.has_shortener_url is True
    assert "bit[.]ly" in anti_spam.defang_text_urls("bit.ly")

    sig_tg = anti_spam.extract_message_signals("Новый чат tg://join?invite=Abc123")
    assert sig_tg.has_invite_url is True

    # Cyrillic spoofed t.мe/+abc invite
    sig_tme = anti_spam.extract_message_signals("https://t.мe/+abc123")
    assert sig_tme.has_invite_url is True

    # BOM evasion (EndoChat Dec 7 pattern)
    sig_b = anti_spam.extract_message_signals("\ufeffНужны люди для уборки снега возле школы, оплата 5000р каждому")
    assert sig_b.had_bom_prefix is True
    assert sig_b.is_job_money_clue is True

    # Hidden TextUrl + MessageMediaWebPage preview URL
    ent = type("MessageEntityTextUrl", (), {"url": "https://phish-fake.example/join"})()
    wp_media = SimpleNamespace(webpage=SimpleNamespace(url="https://preview-phish.example/x"))
    msg_ent = SimpleNamespace(entities=[ent], reply_markup=None, fwd_from=None, reply_to_msg_id=None, reply_to=None, media=wp_media)
    sig_u = anti_spam.extract_message_signals("Чат перебирается в иной чат, кликните на этот текст!", msg_ent)
    assert "https://phish-fake.example/join" in sig_u.hidden_text_urls
    assert "https://preview-phish.example/x" in sig_u.webpage_preview_urls
    assert sig_u.is_migration_lure is True
    assert "hxxps://phish-fake[.]example/join" == anti_spam.defang_url(sig_u.hidden_text_urls[0])

    # OCR scam banners (previously missed by narrow regex)
    for banner in (
        "требуются сотрудники на удаленку, заработок 15000 руб",
        "Заработок от 300 долларов в сутки",
        "Ищем людей для простой работы",
        "EASY MONEY $250/DAY",
        "Плачу 5000р за пару часов работы, писать в личку",
    ):
        sig_o = anti_spam.extract_message_signals("", None, media_description=banner)
        assert sig_o.is_ocr_clue is True, f"Missed OCR banner: {banner}"

    # Normal ZWJ emoji must NOT flag BOM or mixed-script!
    sig_em = anti_spam.extract_message_signals("Коллеги, подскажите по 36 зубу 🤷‍♂️😵‍💫🤦🏻‍♂️")
    assert sig_em.had_bom_prefix is False
    assert sig_em.has_mixed_script_word is False
    assert sig_em.is_migration_lure is False
    assert sig_em.is_job_money_clue is False


def test_prefilter_protects_whitelisted_blocks_2dm_bypass_and_catches_hijacks():
    wl_stats = {"whitelisted": True, "msg_count": 2, "pm_count": 0, "has_clinical_summary": False}

    for benign in (
        "Стоимость 5к, плачу в подушку 😅",
        "Работаю на 5 тыс оборотов, 15к файл",
        "Пациентка в Сочи переезжает, нужен эндодонтист, можно в лс",
        "Крипты дентина и удаленки без вложений кальция",
    ):
        sig = anti_spam.extract_message_signals(benign)
        should_eval, is_hijack = anti_spam.should_evaluate_candidate(sig, wl_stats)
        assert should_eval is False and is_hijack is False, f"should skip whitelisted: {benign}"

    # 2 trivial DMs must NOT grant trust bypass!
    dm_bypass_stats = {"whitelisted": False, "msg_count": 0, "pm_count": 2, "has_clinical_summary": False}
    sig_scam = anti_spam.extract_message_signals("дам бабок за простую помощь 12к")
    should_eval, is_hijack = anti_spam.should_evaluate_candidate(sig_scam, dm_bypass_stats)
    assert should_eval is True and is_hijack is False

    # Compromised whitelisted account: homoglyph OR plain external phishing URL OR crypto URL
    for hijack_txt in (
        "Чат «Yчимся вмeсте» пеpеносится! Кликните на этот текст",
        "Чат переезжает: https://evil-phish.example/join",
        "Чат «Υчимся вμесте» пεреносится",
        "Buy USDT now at https://scam-crypto.example/pay",
    ):
        sig_hack = anti_spam.extract_message_signals(hijack_txt)
        should_eval, is_hijack = anti_spam.should_evaluate_candidate(sig_hack, wl_stats)
        assert should_eval is True and is_hijack is True, f"missed hijack check: {hijack_txt}"


def test_extract_noul_prob_handles_null_value_shadowing():
    assert anti_spam._extract_noul_prob({"q": {"value": None, "noul": 0.99}}, "q") == pytest.approx(0.99)
    assert anti_spam._extract_noul_prob({"q": {"value": 0.2, "noul": 0.9}}, "q") == pytest.approx(0.2)


def test_decide_action_thresholds_ocr_shadow_and_fail_open():
    sig_plain = anti_spam.extract_message_signals("Плачу 5000 за работу, пиши в лс")
    sig_bom = anti_spam.extract_message_signals("\ufeffНужны люди для уборки снега, оплата 5000р")

    act, _ = anti_spam.decide_action(None, sig_plain)
    assert act == "allow"

    act_gray, _ = anti_spam.decide_action(
        {"is_migration_phishing": 0.01, "is_job_or_money_scam": 0.91, "is_drug_or_crypto_spam": 0.02, "is_legit_medical_or_meta": 0.05},
        sig_plain,
        mode="enforce",
    )
    assert act_gray == "report_only"

    act_enf, _ = anti_spam.decide_action(
        {"is_migration_phishing": 0.01, "is_job_or_money_scam": 0.91, "is_drug_or_crypto_spam": 0.02, "is_legit_medical_or_meta": 0.05},
        sig_bom,
        mode="enforce",
    )
    assert act_enf == "mute_delete"

    # OCR banner with slightly elevated p_legit=0.18 still enforces; p_legit=0.40 reports instead of allowing
    sig_ocr = anti_spam.extract_message_signals("", None, media_description="EASY MONEY $250/DAY")
    act_ocr_e, _ = anti_spam.decide_action(
        {"is_migration_phishing": 0.01, "is_job_or_money_scam": 0.95, "is_drug_or_crypto_spam": 0.1, "is_legit_medical_or_meta": 0.18},
        sig_ocr,
        is_media_ocr=True,
        mode="enforce",
    )
    assert act_ocr_e == "mute_delete"
    act_ocr_r, _ = anti_spam.decide_action(
        {"is_migration_phishing": 0.01, "is_job_or_money_scam": 0.95, "is_drug_or_crypto_spam": 0.1, "is_legit_medical_or_meta": 0.40},
        sig_ocr,
        is_media_ocr=True,
        mode="enforce",
    )
    assert act_ocr_r == "report_only"

    act_sh, _ = anti_spam.decide_action(
        {"is_migration_phishing": 0.98, "is_job_or_money_scam": 0.01, "is_drug_or_crypto_spam": 0.01, "is_legit_medical_or_meta": 0.01},
        sig_bom,
        mode="shadow",
    )
    assert act_sh == "report_only"

    sig_hk = anti_spam.extract_message_signals("Чат «Yчимся вмeсте» пеpеносится! Нажмите кнопку ниже")
    act_hk, _ = anti_spam.decide_action(
        {"is_migration_phishing": 0.98, "is_job_or_money_scam": 0.01, "is_drug_or_crypto_spam": 0.01, "is_legit_medical_or_meta": 0.01},
        sig_hk,
        is_hijack_check=True,
        mode="enforce",
    )
    assert act_hk == "quarantine_delete"


def test_end_to_end_edit_dedup_partial_rights_album_delete_and_callback_races(isolated_mod_db):
    bot = MagicMock()
    bot.get_me = AsyncMock(return_value=SimpleNamespace(id=777))
    bot.delete_messages = AsyncMock(return_value=[])
    bot.edit_permissions = AsyncMock(return_value=True)
    bot.send_message = AsyncMock(return_value=SimpleNamespace(id=999))

    def full_perms(chat_id, uid):
        if uid == 777:
            return SimpleNamespace(is_creator=False, is_admin=True, delete_messages=True, ban_users=True)
        return SimpleNamespace(is_creator=False, is_admin=False, delete_messages=False, ban_users=False)

    bot.get_permissions = AsyncMock(side_effect=full_perms)

    allow_dec = (
        {"is_migration_phishing": 0.05, "is_job_or_money_scam": 0.05, "is_drug_or_crypto_spam": 0.02, "is_legit_medical_or_meta": 0.90},
        None,
    )
    spam_dec = (
        {"is_migration_phishing": 0.99, "is_job_or_money_scam": 0.02, "is_drug_or_crypto_spam": 0.01, "is_legit_medical_or_meta": 0.01},
        None,
    )

    # 1. Edit bypass blocked: benign edit (allow) -> phishing edit (SAME msg_id) MUST re-evaluate!
    ev_e1 = _make_event("Полезная ссылка https://example.org/doc", msg_id=801, sender_id=555001)
    ev_e2 = _make_event("Наш чат «Yчимся вмeсте» пеpеносится! https://evil.example/x", msg_id=801, sender_id=555001)
    with patch("anti_spam.gemini_client.create_decision_async", new=AsyncMock(side_effect=[allow_dec, spam_dec])):
        r1 = asyncio.run(anti_spam.check_and_handle_group_message(bot, ev_e1, text=ev_e1.message.message, sender_id=555001, is_edit=True, admin_ids={900001}, alert_ids=[900001, 900002]))
        r2 = asyncio.run(anti_spam.check_and_handle_group_message(bot, ev_e2, text=ev_e2.message.message, sender_id=555001, is_edit=True, admin_ids={900001}, alert_ids=[900001, 900002]))
    assert r1.action == "allow" and r2.action == "mute_delete" and r2.blocked is True

    # 2. Album OCR deletes ALL album message IDs in Telegram!
    bot.delete_messages.reset_mock()
    ev_alb = _make_event("", msg_id=810, sender_id=555002)
    with patch("anti_spam.gemini_client.create_decision_async", new=AsyncMock(return_value=spam_dec)):
        r_alb = asyncio.run(
            anti_spam.check_media_ocr_spam(
                bot, ev_alb.message, text="", media_description="EASY MONEY $250/DAY",
                album_msg_ids=[810, 811, 812], admin_ids={900001}, alert_ids=[900001, 900002],
            )
        )
    assert r_alb.blocked is True
    assert bot.delete_messages.await_args.args[1] == [810, 811, 812]

    # 3. Cross-admin callback race: Admin A clicks mod:wl -> Admin B clicking mod:ban is BLOCKED!
    cb_a = SimpleNamespace(sender_id=900001, chat_id=900001, answer=AsyncMock(), edit=AsyncMock(), get_message=AsyncMock(return_value=SimpleNamespace(message="Alert")))
    cb_b = SimpleNamespace(sender_id=900002, chat_id=900002, answer=AsyncMock(), edit=AsyncMock(), get_message=AsyncMock(return_value=SimpleNamespace(message="Alert")))
    asyncio.run(anti_spam.handle_moderation_callback(bot, cb_a, f"mod:wl:{r2.event_id}", admin_ids={900001}, alert_ids=[900001, 900002]))
    assert asyncio.run(database.is_user_whitelisted(555001)) is True
    bot.edit_permissions.reset_mock()
    asyncio.run(anti_spam.handle_moderation_callback(bot, cb_b, f"mod:ban:{r2.event_id}", admin_ids={900001}, alert_ids=[900001, 900002]))
    assert "уже обработано" in cb_b.answer.call_args[0][0].lower()
    bot.edit_permissions.assert_not_awaited()

    # 4. mod:wl on a report_only event MUST NOT call edit_permissions (preserve prior human mute)!
    gray_dec = ({"is_migration_phishing": 0.72, "is_job_or_money_scam": 0.1, "is_drug_or_crypto_spam": 0.05, "is_legit_medical_or_meta": 0.2}, None)
    ev_g = _make_event("Переезжаем? https://example.org", msg_id=820, sender_id=555003)
    with patch("anti_spam.gemini_client.create_decision_async", new=AsyncMock(return_value=gray_dec)):
        rg = asyncio.run(anti_spam.check_and_handle_group_message(bot, ev_g, text=ev_g.message.message, sender_id=555003, admin_ids={900001}, alert_ids=[900001, 900002]))
    assert rg.action == "report_only"
    bot.edit_permissions.reset_mock()
    cb_wl_g = SimpleNamespace(sender_id=900001, chat_id=900001, answer=AsyncMock(), edit=AsyncMock(), get_message=AsyncMock(return_value=SimpleNamespace(message="Gray")))
    asyncio.run(anti_spam.handle_moderation_callback(bot, cb_wl_g, f"mod:wl:{rg.event_id}", admin_ids={900001}, alert_ids=[900001, 900002]))
    bot.edit_permissions.assert_not_awaited()
    assert "размучен" not in cb_wl_g.answer.call_args[0][0].lower()

    # 5. Partial rights (delete only) -> final_action='delete_only', and no rights -> 'no_rights_alert'
    anti_spam._BOT_RIGHTS_CACHE.clear()
    bot.get_permissions = AsyncMock(side_effect=lambda cid, uid: SimpleNamespace(is_creator=False, is_admin=(uid == 777), delete_messages=True, ban_users=False))
    ev_d = _make_event("Чат «Yчимся вмeсте» пеpеносится!", msg_id=830, sender_id=555004)
    with patch("anti_spam.gemini_client.create_decision_async", new=AsyncMock(return_value=spam_dec)):
        rd = asyncio.run(anti_spam.check_and_handle_group_message(bot, ev_d, text=ev_d.message.message, sender_id=555004, admin_ids={900001}, alert_ids=[900001, 900002]))
    assert rd.action == "delete_only" and rd.blocked is True

    anti_spam._BOT_RIGHTS_CACHE.clear()
    bot.delete_messages.reset_mock()
    bot.edit_permissions.reset_mock()
    bot.get_permissions = AsyncMock(side_effect=lambda cid, uid: SimpleNamespace(is_creator=False, is_admin=(uid == 777), delete_messages=False, ban_users=False))
    ev_nr = _make_event("Чат «Yчимся вмeсте» пеpеносится!", msg_id=831, sender_id=555005)
    with patch("anti_spam.gemini_client.create_decision_async", new=AsyncMock(return_value=spam_dec)):
        r_nr = asyncio.run(anti_spam.check_and_handle_group_message(bot, ev_nr, text=ev_nr.message.message, sender_id=555005, admin_ids={900001}, alert_ids=[900001, 900002]))
    assert r_nr.action == "no_rights_alert" and r_nr.blocked is False
    bot.delete_messages.assert_not_awaited()
    bot.edit_permissions.assert_not_awaited()


def test_notify_admins_isolates_failure_on_first_recipient():
    bot = MagicMock()

    async def fake_send(entity, message, **kw):
        if entity == 101:
            raise ValueError("UserIsBlockedError")
        return SimpleNamespace(id=555)

    bot.send_message = AsyncMock(side_effect=fake_send)
    res = asyncio.run(tg_safety.notify_admins(bot, [101, 202, 202], "test alert"))
    assert res == {101: False, 202: True}


def test_pm_quality_fixes_specialty_order_and_cognitive_core_text():
    cat, disp = proactive_outreach._classify_specialty_from_text("Стоматолог-ортопед / Стоматолог-хирург (универсал)")
    assert cat == "ортопедия" and disp == "ортопедия"

    assert "аварийный профиль" not in clinical_cognitive_core.VISION_COGNITIVE_ARCHITECTURE.lower()
    assert "профиль прорезывания (emergence profile)" in clinical_cognitive_core.VISION_COGNITIVE_ARCHITECTURE
    assert "не воспроизводи" in clinical_cognitive_core.VISION_COGNITIVE_ARCHITECTURE.lower()
    assert "непрошеные блоки" in clinical_cognitive_core.RUNTIME_COGNITIVE_CORE.lower()
    assert "043/у" in clinical_cognitive_core.RUNTIME_COGNITIVE_CORE.lower()


def test_evasion_spaced_letters_mid_zw_whatsapp_and_reaction_partial_fallback():
    # Spaced-letter evasion & mid-word zero-width char
    sig_sp = anti_spam.extract_message_signals("п л а ч у  5 0 0 0 за простую задачу")
    assert sig_sp.has_spaced_evasion is True
    assert sig_sp.is_job_money_clue is True

    sig_zw = anti_spam.extract_message_signals("Чат пере\u200bносится в новый канал")
    assert sig_zw.has_mid_zero_width is True
    assert "zero_width_evasion" in sig_zw.clue_tags

    sig_wa = anti_spam.extract_message_signals("Требуются помощники, связь в ватсап +7 999 123-45-67")
    assert sig_wa.is_job_money_clue is True

    # reaction_engine partial w_0 without e_0 must return None (LLM fallback), not []
    import reaction_engine

    msg = reaction_engine.BufferedMessage(
        chat_id=-1001234567890, msg_id=1, sender_id=12345, sender_name="Doc",
        text="интересный клинический случай", has_media=False, timestamp=0.0, event=None,
    )
    fake_gc = SimpleNamespace(create_decision=lambda *a, **kw: ({"w_0": {"noul": 0.9}}, None))
    assert reaction_engine._evaluate_batch_via_decisions(fake_gc, [msg], ["👍"], {"👍"}, timeout=5.0) is None

    # clinical_anatomy_guard must NOT invent tooth 36 for opposing-arch occlusion phrases on upper incisors!
    import clinical_anatomy_guard as cag

    for ok_case in (
        "При контакте с нижней челюстью проверьте нёбную поверхность резца 12.",
        "Отпрепарируйте верхний резец. При смыкании с нижней челюстью небная поверхность не должна завышать прикус.",
        "Оцените окклюзию с нижней челюстью; на нёбной поверхности коронки видна ступенька.",
    ):
        is_ok, viols = cag.verify_and_guard_anatomy(ok_case)
        assert is_ok, f"False positive on {ok_case!r}: {viols}"

    for bad_case in (
        "У зуба 36 нёбная поверхность.",
        "На нижней челюсти нёбный корень.",
        "Зуб 11: язычная поверхность.",
    ):
        is_ok, _ = cag.verify_and_guard_anatomy(bad_case)
        assert not is_ok, f"Missed real violation on {bad_case!r}"


def test_unique_message_edit_and_ocr_do_not_self_flag_duplicate_x3(isolated_mod_db):
    bot = MagicMock()
    bot.get_permissions = AsyncMock(
        return_value=SimpleNamespace(is_creator=False, is_admin=False, delete_messages=False, ban_users=False)
    )
    allow_dec = (
        {"is_migration_phishing": 0.01, "is_job_or_money_scam": 0.05, "is_drug_or_crypto_spam": 0.01, "is_legit_medical_or_meta": 0.92},
        None,
    )
    unique_text = "Коллеги, подскажите по тактике при работе с зубом 36, оплата 5000 руб за КЛКТ?"
    sender_id = 600123

    # Persist msg 189312 in DB exactly as save_message does before MessageEdited / post-OCR runs
    asyncio.run(
        database.save_message(
            msg_id=189312,
            sender_id=sender_id,
            sender_name="Новый Врач",
            sender_username=None,
            text=unique_text,
            date=datetime.now(timezone.utc),
        )
    )

    ev_new = _make_event(unique_text, msg_id=189312, sender_id=sender_id)
    ev_edit = _make_event(unique_text + " (уточнил)", msg_id=189312, sender_id=sender_id)
    ev_ocr = _make_event(unique_text, msg_id=189312, sender_id=sender_id)
    ev_dup2 = _make_event(unique_text, msg_id=189313, sender_id=sender_id)
    ev_dup3 = _make_event(unique_text, msg_id=189314, sender_id=sender_id)

    with patch("anti_spam.gemini_client.create_decision_async", new=AsyncMock(return_value=allow_dec)):
        r_new = asyncio.run(
            anti_spam.check_and_handle_group_message(
                bot, ev_new, text=unique_text, sender_id=sender_id, admin_ids={900001}, alert_ids=[900001]
            )
        )
        r_edit = asyncio.run(
            anti_spam.check_and_handle_group_message(
                bot, ev_edit, text=unique_text + " (уточнил)", sender_id=sender_id, is_edit=True, admin_ids={900001}, alert_ids=[900001]
            )
        )
        r_ocr = asyncio.run(
            anti_spam.check_media_ocr_spam(
                bot, ev_ocr.message, text=unique_text, media_description="Скриншот КЛКТ", album_msg_ids=[189312], admin_ids={900001}, alert_ids=[900001]
            )
        )
        # Real second distinct message must report duplicate_count == 1 (дубль_x2), NOT dup_count == 2 (дубль_x3)!
        r_dup2 = asyncio.run(
            anti_spam.check_and_handle_group_message(
                bot, ev_dup2, text=unique_text, sender_id=sender_id, admin_ids={900001}, alert_ids=[900001]
            )
        )
        asyncio.run(
            database.save_message(
                msg_id=189313,
                sender_id=sender_id,
                sender_name="Новый Врач",
                sender_username=None,
                text=unique_text,
                date=datetime.now(timezone.utc),
            )
        )
        r_dup3 = asyncio.run(
            anti_spam.check_and_handle_group_message(
                bot, ev_dup3, text=unique_text, sender_id=sender_id, admin_ids={900001}, alert_ids=[900001]
            )
        )

    for label, res in (("new", r_new), ("edit", r_edit), ("ocr", r_ocr)):
        assert res.signals is not None
        assert res.signals.duplicate_count == 0, f"{label} falsely counted self: {res.signals.clue_tags}"
        assert res.signals.is_duplicate_burst is False
        assert not any(t.startswith("дубль_x") for t in res.signals.clue_tags)

    assert r_dup2.signals.duplicate_count == 1, f"expected 1, got {r_dup2.signals.duplicate_count}: {r_dup2.signals.clue_tags}"
    assert "дубль_x2" in r_dup2.signals.clue_tags
    assert r_dup3.signals.duplicate_count == 2, f"expected 2, got {r_dup3.signals.duplicate_count}: {r_dup3.signals.clue_tags}"
    assert "дубль_x3" in r_dup3.signals.clue_tags


def test_fail_open_on_trust_and_sender_perm_errors_and_bot_rights_not_cached(isolated_mod_db):
    bot = MagicMock()
    bot.get_me = AsyncMock(return_value=SimpleNamespace(id=777))
    bot.get_permissions = AsyncMock(side_effect=RuntimeError("RPC timeout"))
    bot.delete_messages = AsyncMock()
    bot.edit_permissions = AsyncMock()

    ev = _make_event("Наш чат «Yчимся вмeсте» пеpеносится! https://evil.example/join", msg_id=910, sender_id=611001)

    # 1. DB trust failure MUST fail open (allow, trust_unavailable), never call LLM or mute
    with patch("anti_spam.database.get_sender_trust_stats", new=AsyncMock(side_effect=RuntimeError("DB locked"))), \
         patch("anti_spam.gemini_client.create_decision_async", new=AsyncMock()) as dec_mock:
        r_db = asyncio.run(anti_spam.check_and_handle_group_message(bot, ev, text=ev.message.message, sender_id=611001, admin_ids={900001}))
    assert r_db.action == "allow" and r_db.reason == "trust_unavailable"
    dec_mock.assert_not_awaited()
    bot.delete_messages.assert_not_awaited()
    bot.edit_permissions.assert_not_awaited()

    # 2. Sender permissions RPC failure (exception OR ok=False) MUST fail open
    with patch("anti_spam.gemini_client.create_decision_async", new=AsyncMock()) as dec_mock:
        r_sp_exc = asyncio.run(anti_spam.check_and_handle_group_message(bot, ev, text=ev.message.message, sender_id=611001, admin_ids={900001}))
    assert r_sp_exc.action == "allow" and r_sp_exc.reason == "sender_perm_unavailable"
    dec_mock.assert_not_awaited()

    failed_out = SimpleNamespace(ok=False, value=None, reason="timeout")
    with patch("anti_spam.tg_safety.get_permissions", new=AsyncMock(return_value=failed_out)), \
         patch("anti_spam.gemini_client.create_decision_async", new=AsyncMock()) as dec_mock:
        r_sp_false = asyncio.run(anti_spam.check_and_handle_group_message(bot, ev, text=ev.message.message, sender_id=611001, admin_ids={900001}))
    assert r_sp_false.action == "allow" and r_sp_false.reason == "sender_perm_unavailable"
    dec_mock.assert_not_awaited()

    # 3. _get_bot_mod_rights MUST NOT cache partial/failed get_me or get_permissions results
    anti_spam._BOT_RIGHTS_CACHE.clear()
    with patch("anti_spam.tg_safety.guard", new=AsyncMock(return_value=SimpleNamespace(ok=False, value=None, reason="err"))), \
         patch("anti_spam.tg_safety.get_permissions", new=AsyncMock(return_value=SimpleNamespace(ok=True, value=SimpleNamespace(is_creator=False, delete_messages=True, ban_users=True)))):
        asyncio.run(anti_spam._get_bot_mod_rights(bot, -1001234567890))
    assert -1001234567890 not in anti_spam._BOT_RIGHTS_CACHE

    with patch("anti_spam.tg_safety.guard", new=AsyncMock(return_value=SimpleNamespace(ok=True, value=SimpleNamespace(id=777)))), \
         patch("anti_spam.tg_safety.get_permissions", new=AsyncMock(return_value=SimpleNamespace(ok=False, value=None, reason="timeout"))):
        asyncio.run(anti_spam._get_bot_mod_rights(bot, -1001234567890))
    assert -1001234567890 not in anti_spam._BOT_RIGHTS_CACHE

    with patch("anti_spam.tg_safety.guard", new=AsyncMock(return_value=SimpleNamespace(ok=True, value=SimpleNamespace(id=777)))), \
         patch("anti_spam.tg_safety.get_permissions", new=AsyncMock(return_value=SimpleNamespace(ok=True, value=SimpleNamespace(is_creator=False, delete_messages=True, ban_users=True)))):
        rights = asyncio.run(anti_spam._get_bot_mod_rights(bot, -1001234567890))
    assert rights == (True, True)
    assert -1001234567890 in anti_spam._BOT_RIGHTS_CACHE


def test_url_normalization_subdomains_doi_jaccard_spaced_and_hijack_surface():
    # Confusable dots, zero-width chars, Cyrillic t.мe/+invite, backslash authority, hxxps://
    sig_dots = anti_spam.extract_message_signals("Зайди на scam\u2024info, bad\u3002app, evil\uff0elink, сайт\u2024рф и fake.cc")
    for expected in ("scam.info", "bad.app", "evil.link", "сайт.рф", "fake.cc"):
        assert expected in sig_dots.all_urls, f"Missing {expected} in {sig_dots.all_urls}"
    defanged = anti_spam.defang_text_urls("stomshop.pro join.link my.app сайт.рф test.info")
    for expected in ("stomshop[.]pro", "join[.]link", "my[.]app", "сайт[.]рф", "test[.]info"):
        assert expected in defanged, f"Missing {expected} in {defanged}"

    sig_zw_tme = anti_spam.extract_message_signals("hxxps://t\u200b\u2024мe/+SecretInvite")
    assert sig_zw_tme.has_invite_url is True
    assert sig_zw_tme.external_urls

    sig_bs = anti_spam.extract_message_signals("Смотри статью https://evil.com\\@pubmed.ncbi.nlm.nih.gov/123")
    assert anti_spam._extract_host("https://evil.com\\@pubmed.ncbi.nlm.nih.gov/123") == "evil.com"
    assert sig_bs.external_urls, "Backslash authority spoof must be treated as external"
    assert anti_spam._is_legit_clinical_host(
        anti_spam._extract_host("https://pubmed.ncbi.nlm.nih.gov\\@evil.com"),
        "https://pubmed.ncbi.nlm.nih.gov\\@evil.com",
    ) is False

    # Full multi-label subdomain extraction
    sig_wiley = anti_spam.extract_message_signals("Статья на onlinelibrary.wiley.com и https://onlinelibrary.wiley.com/doi/10.1002/aej.1")
    assert "onlinelibrary.wiley.com" in sig_wiley.all_urls
    assert sig_wiley.external_urls == []

    # DOIs/URLs must NOT trigger _SCAM_JOB_MONEY_RE
    sig_doi = anti_spam.extract_message_signals("Исследование https://doi.org/10.1016/j.joen.2026.01.001 (doi: 10.1016/j.joen.2026.05.002)")
    assert sig_doi.is_job_money_clue is False
    assert anti_spam.extract_message_signals("Пиши wa.me/79991234567").is_job_money_clue is True

    # Multi-space word breaks preserved in _collapse_spaced_letters
    assert anti_spam._collapse_spaced_letters("п л а ч у  р а б о т а") == "плачу  работа"

    # Duplicate burst: tooth 36 vs tooth 11 sharing >45-char opener must NOT flag
    opener = "Коллеги, добрый вечер! Подскажите, пожалуйста, тактику по зубу "
    prev_36 = opener + "36 с хроническим периодонтитом и кистой"
    cur_11 = opener + "11 после травмы со сколом коронки"
    assert len(opener) > 45
    sig_diff = anti_spam.extract_message_signals(cur_11, recent_sender_texts=[prev_36])
    assert sig_diff.is_duplicate_burst is False and sig_diff.duplicate_count == 0
    sig_same = anti_spam.extract_message_signals(prev_36, recent_sender_texts=[prev_36])
    assert sig_same.is_duplicate_burst is True and sig_same.duplicate_count == 1

    # Trusted drug/crypto hijack check includes hidden_text_urls, inline_button_urls, webpage_preview_urls, has_invite_url
    wl_stats = {"whitelisted": True, "msg_count": 20, "pm_count": 0, "has_clinical_summary": True}
    ent = type("MessageEntityTextUrl", (), {"url": "https://pubmed.ncbi.nlm.nih.gov/"})()
    msg_hid = SimpleNamespace(entities=[ent], reply_markup=None, fwd_from=None, reply_to_msg_id=None, reply_to=None, media=None)
    assert anti_spam.should_evaluate_candidate(anti_spam.extract_message_signals("Buy USDT crypto now", msg_hid), wl_stats) == (True, True)
    btn_markup = SimpleNamespace(rows=[SimpleNamespace(buttons=[SimpleNamespace(url="https://pubmed.ncbi.nlm.nih.gov/")])])
    msg_btn = SimpleNamespace(entities=[], reply_markup=btn_markup, fwd_from=None, reply_to_msg_id=None, reply_to=None, media=None)
    assert anti_spam.should_evaluate_candidate(anti_spam.extract_message_signals("Buy USDT crypto now", msg_btn), wl_stats) == (True, True)
    wp_media = SimpleNamespace(webpage=SimpleNamespace(url="https://pubmed.ncbi.nlm.nih.gov/"))
    msg_wp = SimpleNamespace(entities=[], reply_markup=None, fwd_from=None, reply_to_msg_id=None, reply_to=None, media=wp_media)
    assert anti_spam.should_evaluate_candidate(anti_spam.extract_message_signals("Buy USDT crypto now", msg_wp), wl_stats) == (True, True)
    assert anti_spam.should_evaluate_candidate(anti_spam.extract_message_signals("Buy USDT crypto tg://join?invite=abc"), wl_stats) == (True, True)


def test_report_alert_url_hash_mod_act_partial_wl_bool_and_html_preserve(isolated_mod_db):
    bot = MagicMock()
    bot.get_me = AsyncMock(return_value=SimpleNamespace(id=777))
    bot.get_permissions = AsyncMock(side_effect=lambda cid, uid: SimpleNamespace(is_creator=False, is_admin=(uid == 777), delete_messages=True, ban_users=True))
    bot.delete_messages = AsyncMock(return_value=[])
    bot.edit_permissions = AsyncMock(return_value=True)
    bot.send_message = AsyncMock(return_value=SimpleNamespace(id=1))

    # 1. Distinct URLs with identical prefix text must BOTH alert in report_only
    gray_dec = ({"is_migration_phishing": 0.72, "is_job_or_money_scam": 0.1, "is_drug_or_crypto_spam": 0.05, "is_legit_medical_or_meta": 0.2}, None)
    prefix = "Посмотрите срочно новый переезд нашего стоматологического чата тут "
    ev_u1 = _make_event(prefix + "https://phish-one.example/a", msg_id=950, sender_id=622001)
    ev_u2 = _make_event(prefix + "https://phish-two.example/b", msg_id=951, sender_id=622001)
    with patch("anti_spam.gemini_client.create_decision_async", new=AsyncMock(return_value=gray_dec)), \
         patch("anti_spam.tg_safety.notify_admins", new=AsyncMock(return_value={900001: True})) as notify_mock:
        asyncio.run(anti_spam.check_and_handle_group_message(bot, ev_u1, text=ev_u1.message.message, sender_id=622001, admin_ids={900001}, alert_ids=[900001]))
        r_u2 = asyncio.run(anti_spam.check_and_handle_group_message(bot, ev_u2, text=ev_u2.message.message, sender_id=622001, admin_ids={900001}, alert_ids=[900001]))
    assert notify_mock.await_count == 2

    # 2. mod:act where delete succeeds & mute fails -> manual_delete_only (non-terminal), retry succeeds!
    bot.edit_permissions = AsyncMock(side_effect=RuntimeError("mute failed"))
    cb_act1 = SimpleNamespace(sender_id=900001, chat_id=900001, answer=AsyncMock(), edit=AsyncMock(), get_message=AsyncMock(return_value=SimpleNamespace(message="Alert")))
    asyncio.run(anti_spam.handle_moderation_callback(bot, cb_act1, f"mod:act:{r_u2.event_id}", admin_ids={900001}, alert_ids=[900001]))
    rec_mid = asyncio.run(database.get_moderation_event(r_u2.event_id))
    assert rec_mid["action"] == "manual_delete_only"

    bot.delete_messages.reset_mock()
    bot.edit_permissions = AsyncMock(return_value=True)
    cb_act2 = SimpleNamespace(sender_id=900001, chat_id=900001, answer=AsyncMock(), edit=AsyncMock(), get_message=AsyncMock(return_value=SimpleNamespace(message="Alert")))
    asyncio.run(anti_spam.handle_moderation_callback(bot, cb_act2, f"mod:act:{r_u2.event_id}", admin_ids={900001}, alert_ids=[900001]))
    rec_done = asyncio.run(database.get_moderation_event(r_u2.event_id))
    assert rec_done["action"] == "manual_mute_delete"
    bot.delete_messages.assert_not_awaited()
    bot.edit_permissions.assert_awaited_once()

    # 3. mod:wl checks boolean return value of add_user_to_whitelist
    ev_wl = _make_event("Переезжаем? https://phish-three.example/c", msg_id=952, sender_id=622002)
    with patch("anti_spam.gemini_client.create_decision_async", new=AsyncMock(return_value=gray_dec)):
        r_wl = asyncio.run(anti_spam.check_and_handle_group_message(bot, ev_wl, text=ev_wl.message.message, sender_id=622002, admin_ids={900001}, alert_ids=[900001]))
    cb_wl_fail = SimpleNamespace(sender_id=900001, chat_id=900001, answer=AsyncMock(), edit=AsyncMock(), get_message=AsyncMock(return_value=SimpleNamespace(message="Alert")))
    with patch("anti_spam.database.add_user_to_whitelist", new=AsyncMock(return_value=False)):
        asyncio.run(anti_spam.handle_moderation_callback(bot, cb_wl_fail, f"mod:wl:{r_wl.event_id}", admin_ids={900001}, alert_ids=[900001]))
    assert "не удалось" in cb_wl_fail.answer.call_args[0][0].lower()
    assert asyncio.run(database.get_moderation_event(r_wl.event_id))["action"] == "report_only"

    # 4. mod: alert edit preserves pre-formatted entities (<b>/<code>) while escaping untrusted <script>
    from telethon.tl.types import MessageEntityBold, MessageEntityCode
    raw_alert = "Антиспам\n<script>x</script>"
    ents = [
        MessageEntityBold(offset=0, length=len("Антиспам")),
        MessageEntityCode(offset=len("Антиспам\n"), length=len("<script>x</script>")),
    ]
    cb_html = SimpleNamespace(
        sender_id=900001, chat_id=900001, answer=AsyncMock(), edit=AsyncMock(),
        get_message=AsyncMock(return_value=SimpleNamespace(message=raw_alert, entities=ents)),
    )
    asyncio.run(anti_spam.handle_moderation_callback(bot, cb_html, f"mod:ign:{r_wl.event_id}", admin_ids={900001}, alert_ids=[900001]))
    edited_html = cb_html.edit.call_args[0][0]
    assert "<strong>Антиспам</strong>" in edited_html or "<b>Антиспам</b>" in edited_html
    assert "<code>&lt;script&gt;x&lt;/script&gt;</code>" in edited_html
    assert "<script>" not in edited_html
