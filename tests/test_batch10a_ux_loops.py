# -*- coding: utf-8 -*-
"""
Batch 10A UX Loops tests (real SUT calls, isolated temp state/files, zero source-grep).

Covers:
1. nba:bm reads clicked message, keeps real tg_msg_id, preserves safe HTML up to 3800 chars,
   and falls back to DB only if get_message() fails/returns empty.
2. nba:pdf writes private PDF to a temp directory and cleans it up in finally:,
   avoids double clean_markdown_to_html on HTML input, localizes uk consultation.
3. nba:rec & nba:memo pair clicked message with preceding user turn, enforce Ukrainian language lock,
   pass target_lang="uk" into check_response_quality, and return localized uk fallback on reject.
4. nba:web & group /web inject language lock directive for Ukrainian queries.
5. /bookmarks without query renders interactive render_bookmarks_page(send_fresh=True);
   with query preserves search filtering.
6. build_pm_contextual_markup attaches compact inline actions (PubMed, PDF, 📌, 043/у, Памятка),
   keeps is_xray usable, and process_deferred_pm_job attaches inline buttons on delivery.
7. detect_pm_emergency catches Ukrainian emergencies without false-positiving preventive/normal phrases.
8. _FAST_GROUP_SOS_KEYWORDS / handle_group_pm_redirect uses exact <=2-word lookup so narratives skip fast card.
9. Accidental opt-out protection: bare "стоп"/"stop"/"перестань" do NOT opt out; explicit phrases DO;
   settings:toggle_pings flips pings_opted_out and updates settings card.
10. /new (/reset) saves pm_session_reset_at without deleting DB history and excludes older messages from LLM window.
11. check_and_send_group_activity_pings enforces 11:00–17:00 MSK, 72h cross-channel cooldown across
    last_group_ping/last_ping_time/last_outreach_time/last_dispute_ping, and re-reads fresh state before commit.
12. Deferred PM _mem_media_tag preservation via _save_deferred_meta / _load_deferred_meta and cleanup.
13. /calc weight presets (12, 15, 20, 30, 50, 70, 90 кг) and calc:w:12 / calc:w:70 callbacks.
14. PM voice Ukrainian UI localization notice ("Розпізнано:").
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import assistant
import config
import database


class _FakeClickedMsg:
    def __init__(self, msg_id, text):
        self.id = msg_id
        self.message = text
        self.text = text
        self.reply_markup = None


class _FakeCallbackEvent:
    def __init__(self, data_str, chat_id=100500, sender_id=100500, clicked_msg=None, get_msg_error=None):
        self.data = data_str.encode("utf-8") if isinstance(data_str, str) else data_str
        self.chat_id = chat_id
        self.sender_id = sender_id
        self.message_id = getattr(clicked_msg, "id", 77)
        self._clicked_msg = clicked_msg
        self._get_msg_error = get_msg_error
        self.answers = []
        self.edits = []

    async def get_message(self):
        if self._get_msg_error is not None:
            raise self._get_msg_error
        return self._clicked_msg

    async def answer(self, text=None, alert=False):
        self.answers.append((text, alert))

    async def edit(self, text=None, buttons=None, parse_mode=None, link_preview=False):
        self.edits.append({"text": text, "buttons": buttons, "parse_mode": parse_mode})
        return self


class _FakePmMsgEvent:
    def __init__(self, text, chat_id=200600, msg_id=991):
        self.chat_id = chat_id
        self.sender_id = chat_id
        self.message = MagicMock(
            id=msg_id,
            message=text,
            text=text,
            photo=None,
            video=None,
            voice=None,
            audio=None,
            video_note=None,
            document=None,
            sticker=None,
            reply_to=None,
            reply_to_msg_id=None,
        )
        self.sender = MagicMock(id=chat_id, username="dr_test", first_name="Test")


class TestBatch10AUxLoops(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmpdir = tempfile.mkdtemp(prefix="stomchat_b10a_")
        self._orig_state = assistant.STATE_PATH
        self._orig_tmp = assistant.STATE_TMP_PATH
        self._orig_bak = assistant.STATE_BAK_PATH
        self._orig_db = config.DB_PATH
        assistant.STATE_PATH = os.path.join(self._tmpdir, "assistant_state.json")
        assistant.STATE_TMP_PATH = assistant.STATE_PATH + ".tmp"
        assistant.STATE_BAK_PATH = assistant.STATE_PATH + ".bak"
        config.DB_PATH = os.path.join(self._tmpdir, "test_b10a.db")
        assistant.USER_COOLDOWNS.clear()
        assistant.REPLIED_MSG_IDS.clear()

    def tearDown(self):
        assistant.STATE_PATH = self._orig_state
        assistant.STATE_TMP_PATH = self._orig_tmp
        assistant.STATE_BAK_PATH = self._orig_bak
        config.DB_PATH = self._orig_db
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    async def test_nba_bm_uses_clicked_message_and_preserves_3800_html(self):
        long_html = "<b>Розбір зуба 36:</b> " + ("іригація 3% NaOCl, контроль апексу. " * 140) + "<b>Важливо"
        clicked = _FakeClickedMsg(msg_id=4242, text=long_html)
        ev = _FakeCallbackEvent("nba:bm", chat_id=555, sender_id=555, clicked_msg=clicked)
        newer_unrelated = [
            {"sender_name": "User", "text": "Совсем другой вопрос", "tg_msg_id": 9001},
            {"sender_name": "Assistant", "text": "Несвязанный новый ответ", "tg_msg_id": 9002},
        ]
        save_bm = AsyncMock()
        with patch("assistant.database.get_last_pm_messages", AsyncMock(return_value=newer_unrelated)), \
             patch("assistant.database.save_clinical_bookmark", save_bm):
            await assistant.handle_nba_callback(AsyncMock(), ev, "nba:bm")

        save_bm.assert_awaited_once()
        kw = save_bm.await_args.kwargs
        self.assertEqual(kw["msg_id"], 4242)
        self.assertIn("<b>Розбір зуба 36:</b>", kw["text"])
        self.assertNotIn("Несвязанный новый ответ", kw["text"])
        self.assertGreater(len(kw["text"]), 400)
        self.assertLessEqual(len(kw["text"]), 3810)  # <=3800 + auto-closed closing tag
        _, unclosed = assistant.html_safe.balance_html(kw["text"])
        self.assertEqual(unclosed, [])
        self.assertIn("збережено", ev.answers[0][0])

        # Fallback to DB only when get_message fails
        ev_fb = _FakeCallbackEvent("nba:bm", chat_id=555, sender_id=555, get_msg_error=RuntimeError("boom"))
        save_bm.reset_mock()
        with patch("assistant.database.get_last_pm_messages", AsyncMock(return_value=newer_unrelated)), \
             patch("assistant.database.save_clinical_bookmark", save_bm):
            await assistant.handle_nba_callback(AsyncMock(), ev_fb, "nba:bm")
        self.assertIn("Несвязанный новый ответ", save_bm.await_args.kwargs["text"])

    async def test_nba_pdf_uses_temp_dir_cleans_up_and_preserves_html(self):
        captured = {}
        created_dirs = []

        async def fake_gen_pdf(**kwargs):
            captured.update(kwargs)
            out_dir = kwargs["output_dir"]
            created_dirs.append(out_dir)
            pdf_file = os.path.join(out_dir, "private.pdf")
            with open(pdf_file, "wb") as fh:
                fh.write(b"%PDF-1.4 test")
            return pdf_file

        clicked = _FakeClickedMsg(msg_id=3002, text="<b>Висновок:</b> періодонтит 36.\nТактика: 3% NaOCl.")
        ev = _FakeCallbackEvent("nba:pdf", chat_id=777, sender_id=777, clicked_msg=clicked)
        db_hist = [
            {"sender_name": "User", "text": "Що робити з зубом 36?", "tg_msg_id": 3001},
            {"sender_name": "Assistant", "text": clicked.text, "tg_msg_id": 3002},
        ]
        bot = AsyncMock()
        bot.send_file = AsyncMock()
        md_calls = []
        orig_md = assistant.html_safe.clean_markdown_to_html

        def spy_md(val):
            md_calls.append(val)
            return orig_md(val)

        with patch("assistant.database.get_last_pm_messages", AsyncMock(return_value=db_hist)), \
             patch("digest_pdf.generate_digest_pdf", side_effect=fake_gen_pdf), \
             patch("html_safe.clean_markdown_to_html", side_effect=spy_md):
            await assistant.handle_nba_callback(bot, ev, "nba:pdf")

        self.assertEqual(len(created_dirs), 1)
        self.assertNotIn("pdf_digests", created_dirs[0])
        self.assertFalse(os.path.exists(created_dirs[0]), "Temp PDF directory must be removed in finally:")
        self.assertIn("<b>Висновок:</b>", captured["html_content"])
        self.assertNotIn(clicked.text, md_calls, "Must not run clean_markdown_to_html on already-HTML assistant message!")
        self.assertIn("Клінічний протокол", captured["title"])
        bot.send_file.assert_awaited_once()

    async def test_nba_rec_and_memo_ukrainian_lock_and_clicked_pair(self):
        clicked = _FakeClickedMsg(msg_id=5002, text="При пульпіті 26 зуба виконано екстирпацію та іригацію 3% NaOCl.")
        ev_rec = _FakeCallbackEvent("nba:rec", chat_id=888, sender_id=888, clicked_msg=clicked)
        ev_memo = _FakeCallbackEvent("nba:memo", chat_id=888, sender_id=888, clicked_msg=clicked)
        db_hist = [
            {"sender_name": "User", "text": "Яка тактика при пульпіті зуба 26?", "tg_msg_id": 5001},
            {"sender_name": "Assistant", "text": clicked.text, "tg_msg_id": 5002},
            {"sender_name": "User", "text": "Совсем новый русский вопрос", "tg_msg_id": 5010},
            {"sender_name": "Assistant", "text": "Новый русский ответ", "tg_msg_id": 5011},
        ]
        captured_prompts = []
        captured_val_langs = []

        async def fake_gen(prompt, ctx, timeout=150.0):
            captured_prompts.append(prompt)
            return MagicMock(text="<b>Документ</b>\n<code>Текст документа українською мовою.</code>"), None

        async def fake_val(ctx_msgs, draft, invited=True, reference="", target_lang=None, **kw):
            captured_val_langs.append(target_lang)
            return False, "clinical_err", "clinical"

        send_chunks = AsyncMock()
        with patch("assistant.database.get_last_pm_messages", AsyncMock(return_value=db_hist)), \
             patch("assistant.generate_gemini_text_async", side_effect=fake_gen), \
             patch("assistant._call_validator_compat", side_effect=fake_val), \
             patch("assistant.send_message_chunks_async", send_chunks):
            await assistant.handle_nba_callback(AsyncMock(), ev_rec, "nba:rec")
            await assistant.handle_nba_callback(AsyncMock(), ev_memo, "nba:memo")

        self.assertEqual(len(captured_prompts), 2)
        for p in captured_prompts:
            self.assertIn("пульпіті зуба 26", p)
            self.assertNotIn("Новый русский ответ", p)
            self.assertIn(assistant.build_language_lock_directive("uk"), p)
        self.assertNotIn("русским языком", captured_prompts[1])
        self.assertEqual(captured_val_langs, ["uk", "uk"])
        self.assertIn("Не вдалося", send_chunks.await_args_list[0].args[2])
        self.assertIn("Не вдалося", send_chunks.await_args_list[1].args[2])

    async def test_nba_web_and_group_web_inject_ukrainian_language_lock(self):
        clicked = _FakeClickedMsg(msg_id=6002, text="Іригація кореневого каналу 3% NaOCl.")
        ev_web = _FakeCallbackEvent("nba:web:naocl", chat_id=999, sender_id=999, clicked_msg=clicked)
        db_hist = [
            {"sender_name": "User", "text": "Яка концентрація гіпохлориту для іригації?", "tg_msg_id": 6001},
            {"sender_name": "Assistant", "text": clicked.text, "tg_msg_id": 6002},
        ]
        captured = []

        async def fake_run_lookup(q, search_fn, answer_fn, **kw):
            txt, _err = await answer_fn("Base web synthesis prompt", 10.0)
            return {"outcome": "ok", "text": txt, "sources": []}

        async def fake_gen(prompt, ctx, timeout=60.0):
            captured.append(prompt)
            return MagicMock(text="Рекомендована концентрація NaOCl становить 2.5–3%."), None

        with patch("assistant.database.get_last_pm_messages", AsyncMock(return_value=db_hist)), \
             patch("web_lookup.run_lookup", side_effect=fake_run_lookup), \
             patch("assistant.generate_gemini_text_async", side_effect=fake_gen), \
             patch("assistant._call_validator_compat", AsyncMock(return_value=(True, "ok", "ok"))), \
             patch("assistant.send_message_chunks_async", AsyncMock()), \
             patch("assistant.database.save_pm_message", AsyncMock()):
            await assistant.handle_nba_callback(AsyncMock(), ev_web, "nba:web:naocl")

        grp_ev = MagicMock(chat_id=-100123, sender_id=999, id=45, message=MagicMock(id=45, reply_to_msg_id=None, reply_to=None))
        grp_bot = AsyncMock()
        grp_bot.send_message = AsyncMock(return_value=MagicMock(id=46))
        with patch("web_lookup.run_lookup", side_effect=fake_run_lookup), \
             patch("assistant.generate_gemini_text_async", side_effect=fake_gen), \
             patch("assistant.tg_safety.edit_message", AsyncMock(return_value=MagicMock(ok=True))), \
             patch("assistant._has_replied_group_persistent", AsyncMock(return_value=False)), \
             patch("assistant._mark_replied_group_persistent"):
            await assistant.handle_group_web_search(grp_bot, grp_ev, "протокол іригації NaOCl")

        self.assertEqual(len(captured), 2)
        uk_lock = assistant.build_language_lock_directive("uk")
        self.assertIn(uk_lock, captured[0])
        self.assertIn(uk_lock, captured[1])

    async def test_bookmarks_command_renders_interactive_page_without_query(self):
        bot = AsyncMock()
        bot.send_message = AsyncMock()
        ev = _FakePmMsgEvent("/bookmarks", chat_id=111222)
        fake_rows = [(7, 123, -100123456, "Др. Іван", "Текст закладки", "", "2027-01-01")]
        with patch("assistant.database.count_clinical_bookmarks", AsyncMock(return_value=1)), \
             patch("assistant.database.get_clinical_bookmarks", AsyncMock(return_value=fake_rows)), \
             patch("assistant.database.save_pm_message", AsyncMock(return_value=1)):
            await assistant.handle_private_message(bot, ev)

        bot.send_message.assert_awaited_once()
        kw = bot.send_message.await_args.kwargs
        btns = [b.data.decode("utf-8") for row in kw["buttons"] for b in row]
        self.assertTrue(any(d.startswith("bm:view:7:") for d in btns))
        self.assertIn("bm:noop", btns)

    def test_build_pm_contextual_markup_and_fast_group_sos(self):
        # Deep case gets compact PubMed, PDF, 📌 + 043/у, Памятка
        m_deep = assistant.build_pm_contextual_markup("пульпит", include_case_actions=True, reply_text="А" * 950)
        deep_datas = [b.data.decode("utf-8") for row in m_deep for b in row]
        self.assertIn("nba:pdf", deep_datas)
        self.assertIn("nba:bm", deep_datas)
        self.assertIn("nba:rec", deep_datas)
        self.assertIn("nba:memo", deep_datas)
        self.assertTrue(any(d.startswith("nba:web:") for d in deep_datas))

        # X-ray keeps xray_filt button usable
        m_xray = assistant.build_pm_contextual_markup("рентген", msg_id=42, is_xray=True, include_case_actions=False, reply_text="")
        self.assertEqual(m_xray[0][0].data, b"xray_filt:42")

        # Short plain reply without case actions stays None
        self.assertIsNone(assistant.build_pm_contextual_markup("тест", include_case_actions=False, reply_text="Ок."))

    async def test_fast_group_sos_exact_lookup_ignores_narratives(self):
        bot = AsyncMock()
        ev_exact = MagicMock(chat_id=-1009, id=10, sender_id=10, message=MagicMock(id=10))
        # Exact <=2-word trigger skips PM redirect so chairside fast card handles it
        self.assertFalse(await assistant.handle_group_pm_redirect(bot, ev_exact, "/sos гипохлорит"))
        # Multi-word narrative does NOT match exact fast trigger
        self.assertTrue(await assistant.handle_group_pm_redirect(bot, ev_exact, "/sos у пациента во время удаления 48 возникло сильное кровотечение"))

    def test_detect_pm_emergency_ukrainian_and_negatives(self):
        self.assertEqual(assistant.detect_pm_emergency("терміново, пацієнт втратив свідомість"), "anaphylaxis")
        self.assertEqual(assistant.detect_pm_emergency("анафілаксія в кріслі"), "anaphylaxis")
        self.assertEqual(assistant.detect_pm_emergency("судоми в кріслі після ін'єкції"), "anaphylaxis")
        self.assertEqual(assistant.detect_pm_emergency("гіпохлорит, набряк обличчя"), "hypochlorite")
        self.assertEqual(assistant.detect_pm_emergency("зламав файл в каналі 36"), "file_fracture")
        self.assertEqual(assistant.detect_pm_emergency("набряк обличчя, пацієнт задихається"), "phlegmon_airway")
        self.assertIsNone(assistant.detect_pm_emergency("профілактика кровотечі після видалення"))
        self.assertIsNone(assistant.detect_pm_emergency("пацієнт у свідомості, скарг немає"))

    async def test_opt_out_protection_and_settings_toggle(self):
        for safe_word in ("стоп", "stop", "перестань"):
            self.assertFalse(assistant.is_ping_opt_out_request(safe_word), f"Must not opt out on {safe_word!r}")
        for explicit in ("отключи напоминания", "не пиши мне", "без напоминаний", "хватит спамить"):
            self.assertTrue(assistant.is_ping_opt_out_request(explicit), f"Must opt out on {explicit!r}")

        bot = AsyncMock()
        edited_texts = []

        async def _rec_edit(*args, **kwargs):
            txt = kwargs.get("text") if "text" in kwargs else (kwargs.get("message") if "message" in kwargs else (args[2] if len(args) > 2 else ""))
            edited_texts.append(txt)
            return MagicMock()

        bot.edit_message = AsyncMock(side_effect=_rec_edit)
        ev = _FakeCallbackEvent("settings:toggle_pings", chat_id=333, sender_id=333)
        with patch("assistant.database.get_user_profile", AsyncMock(return_value={})), \
             patch("assistant.database.get_user_memory", AsyncMock(return_value={})):
            await assistant.handle_quiz_callback(bot, ev)
        self.assertTrue(assistant.load_state()["pm_pings"]["333"]["pings_opted_out"])
        last_txt = ev.edits[-1]["text"] if ev.edits else edited_texts[-1]
        self.assertIn("Отключены", last_txt)

        ev2 = _FakeCallbackEvent("settings:toggle_pings", chat_id=333, sender_id=333)
        with patch("assistant.database.get_user_profile", AsyncMock(return_value={})), \
             patch("assistant.database.get_user_memory", AsyncMock(return_value={})):
            await assistant.handle_quiz_callback(bot, ev2)
        self.assertFalse(assistant.load_state()["pm_pings"]["333"]["pings_opted_out"])
        last_txt2 = ev2.edits[-1]["text"] if ev2.edits else edited_texts[-1]
        self.assertIn("Включены", last_txt2)

    async def test_new_command_sets_reset_boundary_without_deleting_history(self):
        bot = AsyncMock()
        bot.send_message = AsyncMock()
        ev_new = _FakePmMsgEvent("/new", chat_id=444555)
        with patch("assistant.database.get_last_pm_messages", AsyncMock(return_value=[{"sender_name": "User", "text": "Яка тактика при пульпіті?"}])):
            await assistant.handle_private_message(bot, ev_new)

        reset_dt = assistant.get_pm_session_reset(444555)
        self.assertIsNotNone(reset_dt)
        self.assertIn("новий клінічний кейс", bot.send_message.await_args.kwargs["message"])

        old_dt = (reset_dt - timedelta(minutes=10)).isoformat()
        fresh_dt = (reset_dt + timedelta(minutes=1)).isoformat()
        now_dt = (reset_dt + timedelta(minutes=2)).isoformat()
        fake_hist = [
            {"sender_name": "User", "text": "СТАРЫЙ_КЕЙС_ЗУБ_11", "date": old_dt},
            {"sender_name": "User", "text": "НОВЫЙ_КЕЙС_ЗУБ_46", "date": fresh_dt},
            {"sender_name": "User", "text": "Какая тактика по 46?", "date": now_dt},
        ]
        captured_prompts = []

        async def fake_gen(prompt, ctx, timeout=120.0, **kw):
            captured_prompts.append(prompt)
            return MagicMock(text="По зубу 46 проверьте проходимость каналов."), None

        ev_q = _FakePmMsgEvent("Какая тактика по 46?", chat_id=444555, msg_id=992)
        with patch("assistant.database.save_pm_message", AsyncMock(return_value=1)), \
             patch("assistant.database.get_last_pm_messages", AsyncMock(return_value=fake_hist)), \
             patch("assistant.database.get_user_interactive_state", AsyncMock(return_value=None)), \
             patch("assistant.database.get_user_profile", AsyncMock(return_value={})), \
             patch("assistant.database.get_user_recent_group_messages", AsyncMock(return_value=[])), \
             patch("assistant.search_knowledge_corpus", AsyncMock(return_value=("", ""))), \
             patch("assistant.user_memory.get_clinician_memory", AsyncMock(return_value={})), \
             patch("assistant.user_memory.update_clinician_memory_async", AsyncMock()), \
             patch("assistant.generate_gemini_text_async", side_effect=fake_gen), \
             patch("assistant.check_response_quality", AsyncMock(return_value=(True, "ok"))), \
             patch("assistant.send_message_chunks_async", AsyncMock(return_value=MagicMock(ok=True, value=MagicMock(id=993), sent_count=1))), \
             patch("assistant._async_pm_supplement_job", AsyncMock()):
            await assistant.handle_private_message(bot, ev_q)

        self.assertTrue(captured_prompts)
        self.assertNotIn("СТАРЫЙ_КЕЙС_ЗУБ_11", captured_prompts[0])
        self.assertIn("НОВЫЙ_КЕЙС_ЗУБ_46", captured_prompts[0])

    async def test_group_activity_pings_work_hours_72h_cross_channel_and_fresh_state(self):
        msk_tz = timezone(timedelta(hours=3))
        # Outside 11:00–17:00 MSK -> must exit before DB/LLM
        outside_now = datetime(2027, 1, 2, 18, 30, tzinfo=msk_tz).replace(tzinfo=None)
        with patch("assistant.get_msk_now", return_value=outside_now), \
             patch("assistant.database.get_active_pm_users", AsyncMock()) as mock_active:
            await assistant.check_and_send_group_activity_pings(AsyncMock())
        mock_active.assert_not_awaited()

        # Inside 11:00–17:00 MSK: verify 72h cross-channel cooldown for all 4 keys + fresh commit
        inside_now = datetime(2027, 1, 2, 13, 0)
        recent_48h = (inside_now - timedelta(hours=48)).isoformat()
        old_act = (inside_now - timedelta(days=5)).isoformat()
        st = assistant.load_state()
        st["pm_pings"] = {
            "101": {"last_activity": old_act, "last_ping_time": recent_48h},
            "102": {"last_activity": old_act, "last_outreach_time": recent_48h},
            "103": {"last_activity": old_act, "last_dispute_ping": recent_48h},
            "104": {"last_activity": old_act, "last_group_ping": recent_48h},
            "105": {"last_activity": old_act, "unanswered_group_pings": 0},
        }
        assistant.save_state(st)

        recent_msgs = [(i, f"Dr{i}", 10 + i, f"Коллеги, обсуждаем протокол ирригации 3% NaOCl кейс {i}", None, inside_now) for i in range(1, 8)]
        sent_to = []

        async def fake_send(chat_id, text, **kw):
            sent_to.append(chat_id)
            # Simulate concurrent state update before commit_pm_ping
            assistant.commit_pm_ping(str(chat_id), unanswered_group_pings=2)

        bot = AsyncMock()
        bot.send_message = AsyncMock(side_effect=fake_send)
        with patch("assistant.get_msk_now", return_value=inside_now), \
             patch("assistant.database.get_active_pm_users", AsyncMock(return_value=[101, 102, 103, 104, 105])), \
             patch("assistant.database.get_last_n_messages", AsyncMock(return_value=recent_msgs)), \
             patch("assistant.generate_gemini_text_async", AsyncMock(return_value=(MagicMock(text='{"is_hot": true, "topic": "NaOCl", "teaser": "Горячий спор"}'), None))), \
             patch("assistant.select_ping_targets", side_effect=lambda c: list(c)), \
             patch("assistant.group_pm_linker.evaluate_and_send_dispute_and_highlight_pings", AsyncMock()), \
             patch("assistant.group_pm_linker.is_user_temporarily_unreachable", return_value=False), \
             patch("assistant.group_pm_linker.format_hot_activity_ping", return_value=("Тест тизер", None)):
            await assistant.check_and_send_group_activity_pings(bot)

        self.assertEqual(sent_to, [105], "Users 101-104 must be blocked by 72h cross-channel cooldown")
        self.assertEqual(
            assistant.load_state()["pm_pings"]["105"]["unanswered_group_pings"],
            3,
            "commit_pm_ping must increment from fresh disk state (2+1=3), not stale snapshot (0+1=1)",
        )

    async def test_deferred_pm_preserves_mem_media_tag_and_attaches_buttons(self):
        job_id = 9191
        self.assertTrue(assistant._save_deferred_meta(job_id, "[Клинический снимок: ОПТГ, зуб 36]"))
        self.assertEqual(assistant._load_deferred_meta(job_id), "[Клинический снимок: ОПТГ, зуб 36]")

        job = {
            "id": job_id,
            "chat_id": 666777,
            "target_lang": "ru",
            "user_text": "Что видно на снимке?",
            "prompt_text": "Разбери ОПТГ зуба 36.",
            "has_media": 1,
            "media_description": "Сырая проза с Ketac Molar",
            "reply_to_msg_id": 321,
            "context_msgs": ["Врач: Что видно на снимке?"],
        }
        send_chunks = AsyncMock(return_value=MagicMock(ok=True, value=MagicMock(id=322), sent_count=1))
        mem_update = AsyncMock()
        long_reply = "На ОПТГ зуба 36 определяется очаг периапикального разрежения. " * 18
        with patch("assistant.generate_gemini_text_async", AsyncMock(return_value=(MagicMock(text=long_reply), None))), \
             patch("assistant._call_validator_compat", AsyncMock(return_value=(True, "ok", "ok"))), \
             patch("assistant.verify_draft_pediatric_safety_decisions", AsyncMock(return_value=None)), \
             patch("assistant.send_message_chunks_async", send_chunks), \
             patch("assistant.database.save_pm_message", AsyncMock()), \
             patch("assistant.database.mark_deferred_pm_done", AsyncMock()), \
             patch("assistant.user_memory.update_clinician_memory_async", mem_update), \
             patch("assistant.runtime_guard.create_task", side_effect=lambda coro, name="": asyncio.create_task(coro)):
            res = await assistant.process_deferred_pm_job(AsyncMock(), job)
            await asyncio.sleep(0.05)

        self.assertEqual(res, "done")
        # Inline buttons attached on deferred delivery
        btns = send_chunks.await_args.kwargs.get("buttons")
        self.assertIsNotNone(btns)
        btn_datas = [b.data.decode("utf-8") for row in btns for b in row]
        self.assertIn("nba:pdf", btn_datas)
        self.assertIn("nba:bm", btn_datas)
        # Memory received structured tag (NOT raw Vision prose) and meta file cleaned up
        mem_user = mem_update.await_args.kwargs["user_message"]
        self.assertIn("[Клинический снимок: ОПТГ, зуб 36]", mem_user)
        self.assertNotIn("Ketac Molar", mem_user)
        self.assertEqual(assistant._load_deferred_meta(job_id), "")

    async def test_calc_weight_presets_and_callbacks(self):
        menu_btns = assistant._build_calc_menu_buttons()
        datas = [b.data.decode("utf-8") for row in menu_btns for b in row]
        for w in (12, 15, 20, 30, 50, 70, 90):
            self.assertIn(f"calc:w:{w}", datas)

        bot = AsyncMock()
        edited_texts = []

        async def _rec_edit(*args, **kwargs):
            txt = kwargs.get("text") if "text" in kwargs else (kwargs.get("message") if "message" in kwargs else (args[2] if len(args) > 2 else ""))
            edited_texts.append(txt)
            return MagicMock()

        bot.edit_message = AsyncMock(side_effect=_rec_edit)
        ev12 = _FakeCallbackEvent("calc:w:12", chat_id=700, sender_id=700)
        await assistant.handle_quiz_callback(bot, ev12)
        t12 = ev12.edits[-1]["text"] if ev12.edits else edited_texts[-1]
        self.assertIn("15", t12)  # contraindicated <15 kg warning

        ev70 = _FakeCallbackEvent("calc:w:70", chat_id=700, sender_id=700)
        await assistant.handle_quiz_callback(bot, ev70)
        t70 = ev70.edits[-1]["text"] if ev70.edits else edited_texts[-1]
        self.assertIn("70 кг", t70)

    async def test_pm_voice_ukrainian_notice_localized(self):
        ev = _FakePmMsgEvent("", chat_id=888999)
        ev.message.voice = type("RealVoice", (), {"mime_type": "audio/ogg", "duration": 2, "size": 1024})()
        ev.message.file = MagicMock(size=1024, mime_type="audio/ogg", name="v.ogg")
        v_path = os.path.join(self._tmpdir, "v.ogg")
        ev.message.download_media = AsyncMock(return_value=v_path)
        with open(v_path, "wb") as fh:
            fh.write(b"fake")
        send_chunks = AsyncMock(return_value=MagicMock(ok=True, value=MagicMock(id=5), sent_count=1))
        with patch("gemini_client.is_audio_silent_or_empty", return_value=False), \
             patch("gemini_client.transcribe_audio_gemini_multimodal", AsyncMock(return_value=("Яка доза артикаїну для пацієнта?", None))), \
             patch("blocking_tools.correct_dental_transcription_async", AsyncMock(side_effect=lambda t: t)), \
             patch("blocking_tools.is_silence_or_whisper_hallucination", return_value=False), \
             patch("assistant.database.save_pm_message", AsyncMock(return_value=1)), \
             patch("assistant.database.get_last_pm_messages", AsyncMock(return_value=[])), \
             patch("assistant.database.get_user_interactive_state", AsyncMock(return_value=None)), \
             patch("assistant.database.get_user_profile", AsyncMock(return_value={})), \
             patch("assistant.database.get_user_recent_group_messages", AsyncMock(return_value=[])), \
             patch("assistant.search_knowledge_corpus", AsyncMock(return_value=("", ""))), \
             patch("assistant.user_memory.get_clinician_memory", AsyncMock(return_value={})), \
             patch("assistant.user_memory.update_clinician_memory_async", AsyncMock()), \
             patch("assistant.generate_gemini_text_async", AsyncMock(return_value=(MagicMock(text="Максимальна доза 7 мг/кг, до 500 мг."), None))), \
             patch("assistant.check_response_quality", AsyncMock(return_value=(True, "ok"))), \
             patch("assistant.send_message_chunks_async", send_chunks), \
             patch("assistant._async_pm_supplement_job", AsyncMock()):
            await assistant.handle_private_message(AsyncMock(), ev)

        first_sent = send_chunks.await_args_list[0].args[2]
        self.assertIn("Розпізнано:", first_sent)


if __name__ == "__main__":
    unittest.main()
