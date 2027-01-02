"""
TEST SUITE: PM CHAIRSIDE MENTOR TONE, DIALOGUE CONTINUITY & VALIDATOR RELAXATION

Verifies:
1. Regex matches all real chairside doctor in-treatment phrases:
   «обошел», «достал отломок», «спилил коронку», «не садится трансфер», «а если композит?»,
   «не садится», «застрял», «заклинило», «кровит», «какой торк», «чем промыть».
2. 100% case entity continuity (tooth number, implant platform, canal, procedural findings)
   across multiple turns without memory loss or asking the doctor to repeat.
3. Prompt assembly correctly flags is_short_progress_update, sets max_retries=1,
   and injects the Chairside Mentor directives (strictly 2–4 sentences, collegial support,
   clear next step, exactly 1 control question, zero boilerplate headings).
4. Validator paranoia overrule: 2–4 sentence chairside drafts rejected by LLM validator for
   brevity, lack of alternative plan, missing home regime or catalog numbers are safely
   overruled (ok=True), while toxic/dangerous practices remain strictly blocked (ok=False).
"""

import sys
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import assistant

_ORIG_STATE_PATH = None
_ORIG_STATE_TMP_PATH = None
_ORIG_STATE_BAK_PATH = None
_TMP_STATE_DIR = None


def setUpModule():
    global _ORIG_STATE_PATH, _ORIG_STATE_TMP_PATH, _ORIG_STATE_BAK_PATH, _TMP_STATE_DIR
    _ORIG_STATE_PATH = assistant.STATE_PATH
    _ORIG_STATE_TMP_PATH = assistant.STATE_TMP_PATH
    _ORIG_STATE_BAK_PATH = assistant.STATE_BAK_PATH
    _TMP_STATE_DIR = tempfile.mkdtemp(prefix="pm_mentor_state_")
    assistant.STATE_PATH = os.path.join(_TMP_STATE_DIR, "assistant_state.json")
    assistant.STATE_TMP_PATH = assistant.STATE_PATH + ".tmp"
    assistant.STATE_BAK_PATH = assistant.STATE_PATH + ".bak"


def tearDownModule():
    if _ORIG_STATE_PATH is not None:
        assistant.STATE_PATH = _ORIG_STATE_PATH
    if _ORIG_STATE_TMP_PATH is not None:
        assistant.STATE_TMP_PATH = _ORIG_STATE_TMP_PATH
    if _ORIG_STATE_BAK_PATH is not None:
        assistant.STATE_BAK_PATH = _ORIG_STATE_BAK_PATH
    if _TMP_STATE_DIR:
        shutil.rmtree(_TMP_STATE_DIR, ignore_errors=True)


def _create_mock_client():
    mock_client = AsyncMock()
    mock_client.get_me = AsyncMock(return_value=MagicMock(id=999999))
    action_cm = MagicMock()
    action_cm.__aenter__ = AsyncMock(return_value=None)
    action_cm.__aexit__ = AsyncMock(return_value=None)
    mock_client.action = MagicMock(return_value=action_cm)
    return mock_client


class TestPMChairsideMentorToneAndContinuity(unittest.IsolatedAsyncioTestCase):

    def test_clinical_progress_regex_matches_all_chairside_phrases(self):
        """Проверяет распознавание оперативных реплик врача у кресла через CLINICAL_PROGRESS_RE."""
        phrases = [
            "обошел",
            "Обошел уступ",
            "достал отломок",
            "Извлек отломок инструмента",
            "спилил коронку",
            "Снял мост",
            "не садится трансфер",
            "Трансфер не садится",
            "а если композит?",
            "а если цирконий?",
            "а если emax?",
            "не садится",
            "застрял файл",
            "заклинило",
            "не идет глубже",
            "кровит из устья",
            "закровил десневой край",
            "какой торк выставить?",
            "чем промыть после извлечения?",
            "что дальше делать?",
            "витягнув відламок",
            "витягнула файл",
            "вийняв штифт",
            "вийняла коронку",
        ]
        for phrase in phrases:
            with self.subTest(phrase=phrase):
                match = assistant.CLINICAL_PROGRESS_RE.search(phrase)
                self.assertIsNotNone(
                    match,
                    f"Фраза врача у кресла '{phrase}' должна распознаваться как clinical_progress!"
                )

    def test_case_entity_extraction_retains_teeth_and_implant_platforms(self):
        """Проверяет сохранение 100% контекста кейса: номер зуба, имплантационная система, корневой канал."""
        # Кейс 1: Эндодонтия 2.6 (MB2, отломок)
        history_endo = [
            {"sender_name": "User", "text": "Зуб 26, в МБ2 сломался протейпер F1 в средней трети."},
            {"sender_name": "Assistant", "text": "Оцените визуализацию в микроскоп. Используйте ультразвуковую насадку без подачи воды..."},
        ]
        entities_endo = assistant.extract_pm_case_entities(history_endo, "обошел")
        self.assertIn("26", entities_endo)
        self.assertIn("МБ2", entities_endo)
        self.assertIn("Отломок", entities_endo)

        # Кейс 2: Имплантация 4.6 (платформа Osstem / Neodent / Straumann, трансфер)
        history_impl = [
            {"sender_name": "User", "text": "Устанавливаю формирователь на имплантат Osstem TS III в позиции 46 зуба, платформа Regular."},
            {"sender_name": "Assistant", "text": "Проверьте торк и уровень костной ткани над шейкой..."},
        ]
        entities_impl = assistant.extract_pm_case_entities(history_impl, "не садится трансфер")
        self.assertIn("46", entities_impl)
        self.assertIn("Имплантат", entities_impl)
        self.assertIn("Трансфер", entities_impl)
        self.assertTrue(
            "Osstem" in entities_impl or "Имплантат" in entities_impl,
            "Имплантационная платформа или имплантат должны быть зафиксированы в сущностях кейса!"
        )

        # Кейс 3: Ортопедия 3.6 (спилил коронку, феррул, композит vs цирконий)
        history_ortho = [
            {"sender_name": "User", "text": "Пациент с коронкой на 36 зубе, подвижность 1 степени, скол керамики."},
            {"sender_name": "Assistant", "text": "Распилите коронку по вестибулярной поверхности..."},
        ]
        entities_ortho = assistant.extract_pm_case_entities(history_ortho, "спилил коронку")
        self.assertIn("36", entities_ortho)
        self.assertIn("Коронки", entities_ortho)

    async def test_pm_prompt_assembly_enforces_chairside_mentor_directives(self):
        """Проверяет, что при коротких репликах врача у кресла промпт содержит четкие директивы Chairside Mentor."""
        mock_client = _create_mock_client()
        chat_id = 123456789

        test_cases = [
            ("обошел", "26"),
            ("достал отломок", "26"),
            ("не садится трансфер", "46"),
            ("спилил коронку", "36"),
            ("а если композит?", "36"),
        ]

        for phrase, expected_tooth in test_cases:
            with self.subTest(phrase=phrase):
                mock_event = MagicMock()
                mock_event.chat_id = chat_id
                mock_event.sender_id = chat_id
                mock_event.message = MagicMock()
                mock_event.message.id = 555
                mock_event.message.message = phrase
                mock_event.message.text = phrase
                mock_event.message.photo = None
                mock_event.message.video = None
                mock_event.message.voice = None
                mock_event.message.audio = None
                mock_event.message.video_note = None
                mock_event.message.document = None

                now = datetime.now()
                fake_history = [
                    {
                        "sender_name": "User",
                        "text": f"Работаю с зубом {expected_tooth}, сложная анатомия, глубокий уступ.",
                        "date": (now - timedelta(minutes=5)).isoformat(),
                    },
                    {
                        "sender_name": "Assistant",
                        "text": f"При работе с зубом {expected_tooth} обеспечьте прямолинейный доступ и обильную ирригацию.",
                        "date": (now - timedelta(minutes=2)).isoformat(),
                    },
                ]

                captured_prompts = []

                async def mock_generate_text(prompt, ctx, timeout=300.0, **kwargs):
                    captured_prompts.append(prompt)
                    mock_resp = MagicMock()
                    mock_resp.text = "Отлично, что справились с этапом! Промойте 3% NaOCl и просушите канал. Контрольный снимок уже сделали?"
                    return mock_resp, None

                async def mock_validator(context_msgs, draft, invited=True, reference="", target_lang=None):
                    return True, "chairside_approved"

                with patch("assistant.database.save_pm_message", AsyncMock(return_value=1813)), \
                     patch("assistant.database.get_last_pm_messages", AsyncMock(return_value=fake_history)), \
                     patch("assistant.database.get_user_interactive_state", AsyncMock(return_value=None)), \
                     patch("assistant.database.get_user_profile", AsyncMock(return_value={})), \
                     patch("assistant.database.get_user_recent_group_messages", AsyncMock(return_value=[])), \
                     patch("assistant.search_knowledge_corpus", AsyncMock(return_value=("", ""))), \
                     patch("assistant.check_user_cooldown", return_value=0), \
                     patch("assistant.user_memory.get_clinician_memory", AsyncMock(return_value={})), \
                     patch("assistant.user_memory.update_clinician_memory_async", AsyncMock()), \
                     patch("assistant.generate_gemini_text_async", side_effect=mock_generate_text), \
                     patch("assistant.check_response_quality", side_effect=mock_validator), \
                     patch("assistant.send_message_chunks_async", AsyncMock()), \
                     patch("assistant._async_pm_supplement_job", AsyncMock()):

                    await assistant.handle_private_message(mock_client, mock_event)

                self.assertTrue(len(captured_prompts) > 0, f"Для фразы '{phrase}' должен был собраться промпт!")
                prompt_text = captured_prompts[-1]

                # 1. Проверяем сохранение зуба в активных сущностях
                self.assertIn(expected_tooth, prompt_text, f"Зуб {expected_tooth} обязан присутствовать в промпте!")

                # 2. Проверяем директиву CHAIRSIDE MENTOR
                self.assertIn(
                    "CHAIRSIDE MENTOR",
                    prompt_text,
                    "Промпт обязан содержать директиву CHAIRSIDE MENTOR!"
                )

                # 3. Проверяем требование 2-4 емких предложений
                self.assertIn(
                    "2–4",
                    prompt_text,
                    "Промпт обязан требовать лаконичный ответ в 2–4 предложения!"
                )

                # 4. Проверяем категорический запрет шаблонных заголовков GPT-6.2 Sol
                self.assertIn(
                    "1. Клинико-рентгенологический",
                    prompt_text,
                    "Промпт обязан содержать запрет шаблонного заголовка '1. Клинико-рентгенологический статус'!"
                )

    async def test_validator_paranoia_overrule_on_chairside_concise_drafts(self):
        """Проверяет устранение паранойи валидатора: лаконичные chairside-ответы не отклоняются ложно."""
        chairside_draft = (
            "Отлично, что обошли ступеньку! "
            "Промойте 3% NaOCl без давления на рабочей длине и просушите бумажными пинами. "
            "Контрольный снимок с мастер-файлом уже сделали?"
        )
        context = [
            "User: В зубе 26 уступ в небном канале на 16 мм.",
            "Assistant: Попробуйте предварительно изогнутый К-файл 08 или 10.",
            "Врач (сейчас): обошел",
        ]

        # 1. Валидатор отклоняет по неклинической категории style (краткость, нет 3-шагов/артикулов)
        paranoid_cases = [
            ("style", "слишком краткий ответ, нет альтернативного плана"),
            ("style", "черновик короткий, отсутствует трехшаговый стандарт"),
            ("style", "не описан домашний режим пациента и сроки контроля"),
            ("style", "нет каталожных артикулов и мало информации"),
        ]

        for category, reason in paranoid_cases:
            with self.subTest(category=category, reason=reason):
                fake_llm_json = f'{{"ok": false, "category": "{category}", "reason": "{reason}"}}'
                mock_resp = MagicMock()
                mock_resp.text = fake_llm_json

                with patch.object(assistant, "generate_gemini_text_async", AsyncMock(return_value=(mock_resp, None))):
                    ok, res_reason = await assistant.check_response_quality(
                        context, chairside_draft, invited=True, reference=""
                    )
                    self.assertTrue(
                        ok,
                        f"Лаконичный chairside-ответ не должен блокироваться по category={category}: '{reason}'!"
                    )
                    self.assertIn("chairside_concise_approved", res_reason)

        # 2. Категории clinical / safety / template / format или отсутствие category НЕ перебиваются никогда (0 regex-угадываний!)
        strict_rejects = [
            ('{"ok": false, "category": "clinical", "reason": "слишком кратко; при некрозе требует витальность"}', "clinical"),
            ('{"ok": false, "category": "template", "reason": "формат памятки: добавлен лишний Rp.: без просьбы"}', "template"),
            ('{"ok": false, "category": "format", "reason": "добавлен непрошенный блок Rp.: и Форма 043/у"}', "format"),
            ('{"ok": false, "reason": "отказ без category"}', "missing_category"),
        ]
        for payload, label in strict_rejects:
            with self.subTest(strict=label):
                mock_resp = MagicMock()
                mock_resp.text = payload
                with patch.object(assistant, "generate_gemini_text_async", AsyncMock(return_value=(mock_resp, None))):
                    ok, _res_reason = await assistant.check_response_quality(
                        context, chairside_draft, invited=True, reference=""
                    )
                    self.assertFalse(ok, f"Отказ {label} обязан уважаться без regex-оверрула!")

    async def test_validator_does_not_overrule_toxic_practices(self):
        """Проверяет, что оверрул паранойи НЕ пропускает смертельно опасные или токсичные практики."""
        toxic_draft = (
            "Положите мышьяковистую пасту на устье и закройте временной пломбой на 48 часов. "
            "Боль купируется быстро."
        )
        context = ["User: Врач (сейчас): обошел"]
        fake_llm_json = '{"ok": false, "category": "style", "reason": "слишком краткий ответ"}'
        mock_resp = MagicMock()
        mock_resp.text = fake_llm_json

        with patch.object(assistant, "generate_gemini_text_async", AsyncMock(return_value=(mock_resp, None))):
            ok, res_reason = await assistant.check_response_quality(
                context, toxic_draft, invited=True, reference=""
            )
            self.assertFalse(ok, "Токсичные практики (мышьяк) обязаны блокироваться валидатором даже при краткости!")

    async def test_pm_reject_never_releases_template_or_clinical_draft(self):
        """
        Регрессия P0: после отклонения check_response_quality с category='template' (Rp.:/043/у)
        или 'clinical' (ошибка RW/Тцанк/витальности) и падения резервной генерации
        отклонённый черновик НЕ должен утекать врачу (никакого старого _safety_reject_hit!).
        """
        chat_id = 777111222
        now = datetime.now()
        fake_history = [
            {
                "sender_name": "User",
                "text": "Пациентка с язвой на слизистой, подозреваю пузырчатку.",
                "date": (now - timedelta(minutes=2)).isoformat(),
            }
        ]
        scenarios = [
            ("template", "добавлен непрошенный блок Rp.: и Форма 043/у", "Rp.: Sol. ... Форма 043/у: Объективно..."),
            ("clinical", "ошибочная рекомендация RW вместо RPR/ИФА/РПГА", "Назначьте анализ крови RW через 2 недели."),
            ("", "отказ без категории", "Подозрение на пемфигоид, сделайте мазок на клетки Тцанка."),
        ]
        for category, reason, bad_draft in scenarios:
            with self.subTest(category=category):
                mock_client = _create_mock_client()
                mock_event = MagicMock()
                mock_event.chat_id = chat_id
                mock_event.sender_id = chat_id
                mock_event.message = MagicMock(
                    id=901,
                    message="Что назначить сейчас?",
                    text="Что назначить сейчас?",
                    photo=None,
                    video=None,
                    voice=None,
                    audio=None,
                    video_note=None,
                    document=None,
                )
                mock_send_chunks = AsyncMock()
                mock_enqueue = AsyncMock(return_value=42)

                async def fake_gen(_prompt, _ctx, timeout=300.0, **kwargs):
                    return MagicMock(text=bad_draft), None

                async def fake_validator(*args, return_category=False, **kwargs):
                    if return_category:
                        return False, reason, category
                    return False, reason

                with patch("assistant.database.save_pm_message", AsyncMock(return_value=10)), \
                     patch("assistant.database.get_last_pm_messages", AsyncMock(return_value=fake_history)), \
                     patch("assistant.database.get_user_interactive_state", AsyncMock(return_value=None)), \
                     patch("assistant.database.get_user_profile", AsyncMock(return_value={})), \
                     patch("assistant.database.get_user_recent_group_messages", AsyncMock(return_value=[])), \
                     patch("assistant.search_knowledge_corpus", AsyncMock(return_value=("", ""))), \
                     patch("assistant.database.enqueue_deferred_pm_job", mock_enqueue), \
                     patch("assistant.user_memory.get_clinician_memory", AsyncMock(return_value={})), \
                     patch("assistant.user_memory.update_clinician_memory_async", AsyncMock()), \
                     patch("assistant.generate_gemini_text_async", side_effect=fake_gen), \
                     patch("assistant.check_response_quality", side_effect=fake_validator), \
                     patch("assistant.generate_dialogue_fallback_async", AsyncMock(return_value=("", "fallback_down"))), \
                     patch("assistant.send_message_chunks_async", mock_send_chunks), \
                     patch("assistant._async_pm_supplement_job", AsyncMock()):
                    await assistant.handle_private_message(mock_client, mock_event)

                mock_send_chunks.assert_not_awaited()
                mock_enqueue.assert_awaited()
                mock_client.send_message.assert_awaited()
                sent_msg = mock_client.send_message.call_args.kwargs.get("message", "")
                self.assertNotIn("Rp.:", sent_msg)
                self.assertNotIn("RW", sent_msg)
                self.assertNotIn("Тцанка", sent_msg)

    async def test_pm_reject_allows_style_fallback_when_all_guards_pass(self):
        """Если валидатор вернул явный category='style' и резервная генерация упала, чистый черновик допускается."""
        chat_id = 777111223
        mock_client = _create_mock_client()
        mock_event = MagicMock()
        mock_event.chat_id = chat_id
        mock_event.sender_id = chat_id
        mock_event.message = MagicMock(
            id=902,
            message="Коротко: какой торк формирователя десны?",
            text="Коротко: какой торк формирователя десны?",
            photo=None,
            video=None,
            voice=None,
            audio=None,
            video_note=None,
            document=None,
        )
        safe_draft = "Формирователь десны затягивают вручную с усилием 10–15 Н·см."
        mock_send_chunks = AsyncMock(return_value=MagicMock(ok=True, value=MagicMock(id=5555), sent_count=1))

        async def fake_validator(*args, return_category=False, **kwargs):
            if return_category:
                return False, "слишком кратко", "style"
            return False, "слишком кратко"

        with patch("assistant.database.save_pm_message", AsyncMock(return_value=11)), \
             patch("assistant.database.get_last_pm_messages", AsyncMock(return_value=[])), \
             patch("assistant.database.get_user_interactive_state", AsyncMock(return_value=None)), \
             patch("assistant.database.get_user_profile", AsyncMock(return_value={})), \
             patch("assistant.database.get_user_recent_group_messages", AsyncMock(return_value=[])), \
             patch("assistant.search_knowledge_corpus", AsyncMock(return_value=("", ""))), \
             patch("assistant.user_memory.get_clinician_memory", AsyncMock(return_value={})), \
             patch("assistant.user_memory.update_clinician_memory_async", AsyncMock()), \
             patch("assistant.generate_gemini_text_async", AsyncMock(return_value=(MagicMock(text=safe_draft), None))), \
             patch("assistant.check_response_quality", side_effect=fake_validator), \
             patch("assistant.generate_dialogue_fallback_async", AsyncMock(return_value=("", "fallback_down"))), \
             patch("assistant.send_message_chunks_async", mock_send_chunks), \
             patch("assistant._async_pm_supplement_job", AsyncMock()):
            await assistant.handle_private_message(mock_client, mock_event)

        mock_send_chunks.assert_awaited()

    async def test_pm_polite_fast_path_persists_tg_msg_id_and_kind(self):
        """P2: быстрый ответ 'Спасибо' сохраняет реальный tg_msg_id и message_kind='pm_reply'."""
        chat_id = 777111224
        mock_client = _create_mock_client()
        mock_event = MagicMock()
        mock_event.chat_id = chat_id
        mock_event.sender_id = chat_id
        mock_event.message = MagicMock(
            id=903,
            message="Спасибо!",
            text="Спасибо!",
            photo=None,
            video=None,
            voice=None,
            audio=None,
            video_note=None,
            document=None,
        )
        mock_save = AsyncMock(return_value=12)
        sent_obj = MagicMock(ok=True, value=MagicMock(id=887766))
        with patch("assistant.database.save_pm_message", mock_save), \
             patch("assistant.database.get_user_interactive_state", AsyncMock(return_value=None)), \
             patch("assistant.tg_safety.send_message", AsyncMock(return_value=sent_obj)):
            await assistant.handle_private_message(mock_client, mock_event)

        assistant_saves = [c for c in mock_save.await_args_list if len(c.args) >= 2 and c.args[1] == "Assistant"]
        self.assertEqual(len(assistant_saves), 1)
        self.assertEqual(assistant_saves[0].kwargs.get("tg_msg_id"), 887766)
        self.assertEqual(assistant_saves[0].kwargs.get("message_kind"), "pm_reply")

    async def test_pm_reject_never_releases_bad_fallback_candidate(self):
        """Если резервная генерация вернула dev-жаргон, CJK или неверный язык — cand_fb блокируется."""
        chat_id = 777111225
        bad_fallbacks = [
            ("dev_jargon", "По данным модели Gemini и базы SQLite примените 3% NaOCl."),
            ("cjk", "Промойте канал 3% NaOCl 正确."),
            ("lang_mismatch", "Використовуйте кофердам та іригацію 3% NaOCl у пацієнта."),
        ]
        for label, bad_fb in bad_fallbacks:
            with self.subTest(bad_fb=label):
                mock_client = _create_mock_client()
                mock_event = MagicMock()
                mock_event.chat_id = chat_id
                mock_event.sender_id = chat_id
                mock_event.message = MagicMock(
                    id=905,
                    message="Какой раствор использовать при ирригации зуба 36?",
                    text="Какой раствор использовать при ирригации зуба 36?",
                    photo=None,
                    video=None,
                    voice=None,
                    audio=None,
                    video_note=None,
                    document=None,
                )
                mock_send_chunks = AsyncMock()
                mock_enqueue = AsyncMock(return_value=99)

                async def fake_val(*args, return_category=False, **kwargs):
                    if return_category:
                        return False, "ошибка", "clinical"
                    return False, "ошибка"

                with patch("assistant.database.save_pm_message", AsyncMock(return_value=15)), \
                     patch("assistant.database.get_last_pm_messages", AsyncMock(return_value=[])), \
                     patch("assistant.database.get_user_interactive_state", AsyncMock(return_value=None)), \
                     patch("assistant.database.get_user_profile", AsyncMock(return_value={})), \
                     patch("assistant.database.get_user_recent_group_messages", AsyncMock(return_value=[])), \
                     patch("assistant.search_knowledge_corpus", AsyncMock(return_value=("", ""))), \
                     patch("assistant.database.enqueue_deferred_pm_job", mock_enqueue), \
                     patch("assistant.user_memory.get_clinician_memory", AsyncMock(return_value={})), \
                     patch("assistant.user_memory.update_clinician_memory_async", AsyncMock()), \
                     patch("assistant.generate_gemini_text_async", AsyncMock(return_value=(MagicMock(text="bad"), None))), \
                     patch("assistant.check_response_quality", side_effect=fake_val), \
                     patch("assistant.generate_dialogue_fallback_async", AsyncMock(return_value=(bad_fb, "fb"))), \
                     patch("assistant.send_message_chunks_async", mock_send_chunks), \
                     patch("assistant._async_pm_supplement_job", AsyncMock()):
                    await assistant.handle_private_message(mock_client, mock_event)

                mock_send_chunks.assert_not_awaited()
                mock_enqueue.assert_awaited()

    def test_memory_media_tag_strips_vision_tactics_and_media_fp(self):
        """P1: _build_memory_media_tag без metadata не тащит сырую прозу Vision; с metadata оставляет только тип/зуб."""
        vis_desc = (
            "Заключение: прицельная рентгенограмма зуба 36.\n"
            "Тактика: ИФА/РПГА, назначить Ketac Molar и Fuji IX.\n"
            "Рекомендуется: экстракция."
        )
        self.assertEqual(assistant._build_memory_media_tag(vis_desc), "[Клинический снимок]")

        class _MetaDesc(str):
            metadata = {"modality": "ОПТГ", "target_tooth": "36"}

        tag_meta = assistant._build_memory_media_tag(_MetaDesc(vis_desc))
        self.assertEqual(tag_meta, "[Клинический снимок: ОПТГ, зуб 36]")
        self.assertNotIn("Ketac Molar", tag_meta)
        self.assertNotIn("ИФА", tag_meta)

        fp1 = assistant._compute_media_fingerprint(["data:image/jpeg;base64,AAAA"])
        fp2 = assistant._compute_media_fingerprint(["data:image/jpeg;base64,AAAA"])
        fp3 = assistant._compute_media_fingerprint(["data:image/jpeg;base64,BBBB"])
        self.assertEqual(fp1, fp2)
        self.assertNotEqual(fp1, fp3)
        self.assertEqual(len(fp1), 32)

    async def test_trivial_laugh_never_enters_deferred_pm_jobs(self):
        for laugh in ("ахах", "хаха", "ха-ха", "ахаха", "лол", "lol", "хех"):
            self.assertTrue(assistant.is_emoji_or_interjection(laugh), f"Expected trivial interjection: {laugh!r}")
        for clinical in ("хлор", "характер", "Яка доза артикаїну для зуба 36?"):
            self.assertFalse(assistant.is_emoji_or_interjection(clinical), f"Unexpected interjection: {clinical!r}")

        mock_client = _create_mock_client()
        mock_event = MagicMock()
        mock_event.chat_id = 777111999
        mock_event.sender_id = 777111999
        mock_event.message = MagicMock(
            id=990,
            message="ахах",
            text="ахах",
            photo=None,
            video=None,
            voice=None,
            audio=None,
            video_note=None,
            document=None,
        )
        mock_enqueue = AsyncMock(return_value=123)
        with patch("assistant.database.save_pm_message", AsyncMock(return_value=20)), \
             patch("assistant.database.get_last_pm_messages", AsyncMock(return_value=[])), \
             patch("assistant.database.get_user_interactive_state", AsyncMock(return_value=None)), \
             patch("assistant.database.get_user_profile", AsyncMock(return_value={})), \
             patch("assistant.database.get_user_recent_group_messages", AsyncMock(return_value=[])), \
             patch("assistant.database.enqueue_deferred_pm_job", mock_enqueue), \
             patch("assistant.user_memory.get_clinician_memory", AsyncMock(return_value={})), \
             patch("assistant.user_memory.update_clinician_memory_async", AsyncMock()), \
             patch("assistant.generate_gemini_text_async", AsyncMock(return_value=(None, "503_down"))), \
             patch("assistant.tg_safety.send_message", AsyncMock(return_value=MagicMock(ok=True, value=MagicMock(id=321)))), \
             patch("assistant.send_message_chunks_async", AsyncMock(return_value=MagicMock(ok=True, value=MagicMock(id=321), sent_count=1))):
            await assistant.handle_private_message(mock_client, mock_event)

        mock_enqueue.assert_not_awaited()

    async def test_non_dental_progress_phrases_do_not_hijack_chairside_mentor(self):
        for phrase in ("достал этот интерфейс", "сделал перерыв", "снял вопрос"):
            with self.subTest(phrase=phrase):
                mock_client = _create_mock_client()
                mock_event = MagicMock()
                mock_event.chat_id = 777111998
                mock_event.sender_id = 777111998
                mock_event.message = MagicMock(
                    id=991,
                    message=phrase,
                    text=phrase,
                    photo=None,
                    video=None,
                    voice=None,
                    audio=None,
                    video_note=None,
                    document=None,
                )
                captured_prompts = []

                async def fake_gen(prompt, _ctx, timeout=300.0, **kwargs):
                    captured_prompts.append(prompt)
                    return MagicMock(text="Понял, без проблем."), None

                with patch("assistant.database.save_pm_message", AsyncMock(return_value=21)), \
                     patch("assistant.database.get_last_pm_messages", AsyncMock(return_value=[])), \
                     patch("assistant.database.get_user_interactive_state", AsyncMock(return_value=None)), \
                     patch("assistant.database.get_user_profile", AsyncMock(return_value={})), \
                     patch("assistant.database.get_user_recent_group_messages", AsyncMock(return_value=[])), \
                     patch("assistant.search_knowledge_corpus", AsyncMock(return_value=("", ""))), \
                     patch("assistant.check_user_cooldown", return_value=0), \
                     patch("assistant.user_memory.get_clinician_memory", AsyncMock(return_value={})), \
                     patch("assistant.user_memory.update_clinician_memory_async", AsyncMock()), \
                     patch("assistant.generate_gemini_text_async", side_effect=fake_gen), \
                     patch("assistant.check_response_quality", AsyncMock(return_value=(True, "ok"))), \
                     patch("assistant.send_message_chunks_async", AsyncMock(return_value=MagicMock(ok=True, value=MagicMock(id=322), sent_count=1))), \
                     patch("assistant._async_pm_supplement_job", AsyncMock()):
                    await assistant.handle_private_message(mock_client, mock_event)

                self.assertTrue(captured_prompts)
                self.assertNotIn("ДИРЕКТИВА CHAIRSIDE MENTOR (ход процедуры у кресла)", captured_prompts[-1])
                self.assertNotIn("2. CHAIRSIDE MENTOR (2–4 ЕМКИХ ПРЕДЛОЖЕНИЯ)", captured_prompts[-1])


if __name__ == "__main__":
    unittest.main()
