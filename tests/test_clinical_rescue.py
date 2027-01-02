# -*- coding: utf-8 -*-
"""
tests/test_clinical_rescue.py — Комплексные тесты для clinical_rescue.py.
Включает тесты на:
- Эвристический фильтр кандидатов и ликвидацию слепого спасения (has_media, stop-words)
- Дедупликацию альбомов и серий (Turn / Album Deduplication)
- Escape Hatch для не-стоматологических изображений (NOT_CLINICAL_CASE)
- Динамический BOT_ID
- Персистентность и Activity Guard
"""

import os
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import asyncio
import datetime
import os
import sqlite3
import sys
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  [{'OK  ' if cond else 'FAIL'}] {name}" + (f" -- {detail}" if detail and not cond else ""))


HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(HERE)
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import clinical_rescue as cr


def run_tests():
    import config as _cfg
    _had_min_age = hasattr(_cfg, "CLINICAL_RESCUE_MIN_AGE_MINUTES")
    _orig_min_age = getattr(_cfg, "CLINICAL_RESCUE_MIN_AGE_MINUTES", None)
    _cfg.CLINICAL_RESCUE_MIN_AGE_MINUTES = 15
    try:
        return _run_tests_impl()
    finally:
        if _had_min_age:
            _cfg.CLINICAL_RESCUE_MIN_AGE_MINUTES = _orig_min_age
        elif hasattr(_cfg, "CLINICAL_RESCUE_MIN_AGE_MINUTES"):
            delattr(_cfg, "CLINICAL_RESCUE_MIN_AGE_MINUTES")


def _run_tests_impl():
    PASS.clear()
    FAIL.clear()
    print("\n[1] Эвристический фильтр кандидатов на спасение (is_clinical_rescue_candidate)")
    check("клинический вопрос распознан",
          cr.is_clinical_rescue_candidate("Коллеги, подскажите протокол при обломке в средней трети?", False))
    check("вопрос по ВНОЛ и пробе Сильвермана распознан (Domain 5)",
          cr.is_clinical_rescue_candidate("Коллеги, подскажите как определить ВНОЛ по пробе Сильвермана?", False))
    check("вопрос по линии Паунда распознан (Domain 5)",
          cr.is_clinical_rescue_candidate("Подскажите, как ориентировать моляры по линии Паунда?", False))
    check("вопрос по высоте покоя и freeway space распознан (Domain 5)",
          cr.is_clinical_rescue_candidate("Какой нормальный freeway space и высота покоя при тотале?", False))
    check("сообщение со снимком распознано",
          cr.is_clinical_rescue_candidate("Снимок 46 зуба", True))
    check("смайл со снимком распознан",
          cr.is_clinical_rescue_candidate("🦷", True))
    check("обычное приветствие отклонено",
          not cr.is_clinical_rescue_candidate("Привет всем, хорошего дня!", False))
    check("команда бота отклонена",
          not cr.is_clinical_rescue_candidate("/torque soco", False))
    check("слишком короткий текст отклонен",
          not cr.is_clinical_rescue_candidate("зуб болит?", False))
    check("клиническое утверждение/совет без вопроса отклонено",
          not cr.is_clinical_rescue_candidate("В данном случае всё, что вышло за апекс извлекается с помощью апикальной хирургии", False))
    check("клинический опыт без вопроса отклонен",
          not cr.is_clinical_rescue_candidate("Я всегда закрываю перфорацию прорутом и ставлю временную пломбу", False))
    check("ложное срабатывание 'кто'+'телеграм канал' отклонено",
          not cr.is_clinical_rescue_candidate("Кто подскажет про мой телеграм канал, заходите?", False))
    check("ложное срабатывание 'боль' внутри 'больше' отклонено",
          not cr.is_clinical_rescue_candidate("Подскажите, где больше пациентов в клинике?", False))

    import question_lifeline as ql
    check("lifeline: мем распознан как не-клиника, портрет (ортодонтия) НЕ отбрасывается",
          ql.is_explicitly_non_dental_media("мем про стоматолога") and not ql.is_explicitly_non_dental_media("портрет врача"))
    check("lifeline: 'Кто подскажет про телеграм канал?' отклонено",
          not ql.is_clinical_question_candidate("Кто подскажет про телеграм канал?", False))

    print("\n[2] Запросы к SQLite: поиск повисших кейсов без ответов")
    tmp_dir = tempfile.mkdtemp()
    db_path = os.path.join(tmp_dir, "test_rescue.db")

    with sqlite3.connect(db_path) as conn:
        conn.execute("""
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY,
                chat_id INTEGER,
                sender_id INTEGER,
                sender_name TEXT,
                message TEXT,
                timestamp TEXT,
                reply_to_msg_id INTEGER,
                has_media INTEGER DEFAULT 0
            )
        """)
        conn.execute("""
            CREATE TABLE bot_sent_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER,
                reply_to_msg_id INTEGER,
                message TEXT,
                sent_at TEXT
            )
        """)
        conn.commit()

    now = datetime.datetime.now(datetime.timezone.utc)
    t_2m = (now - datetime.timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M:%S")
    t_5m = (now - datetime.timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
    t_25m = (now - datetime.timedelta(minutes=35)).strftime("%Y-%m-%d %H:%M:%S")
    t_40m = (now - datetime.timedelta(minutes=40)).strftime("%Y-%m-%d %H:%M:%S")
    t_120m = (now - datetime.timedelta(minutes=120)).strftime("%Y-%m-%d %H:%M:%S")

    chat_id = -1001999888
    bot_id = 777777

    with sqlite3.connect(db_path) as conn:
        # msg 1: слишком свежий (2 мин)
        conn.execute("INSERT INTO messages VALUES (1, ?, 10, 'Dr A', 'Как пройти обломок в 36 зубе?', ?, NULL, 0)",
                     (chat_id, t_2m))
        # msg 2: идеальный кандидат (25 мин, 0 ответов)
        conn.execute("INSERT INTO messages VALUES (2, ?, 11, 'Dr B', 'Снимок зуба 46, периодонтит, что думаете?', ?, NULL, 1)",
                     (chat_id, t_25m))
        # msg 3: 40 мин, но коллега ответил msg 4
        conn.execute("INSERT INTO messages VALUES (3, ?, 12, 'Dr C', 'Какая доза амоксиклава при абсцессе?', ?, NULL, 0)",
                     (chat_id, t_40m))
        conn.execute("INSERT INTO messages VALUES (4, ?, 13, 'Dr D', '875/125 2 раза в день', ?, 3, 0)",
                     (chat_id, t_25m))
        # msg 5: слишком старый (120 мин)
        conn.execute("INSERT INTO messages VALUES (5, ?, 14, 'Dr E', 'Апекс зуба 21 широкий', ?, NULL, 0)",
                     (chat_id, t_120m))
        # msg 6: 25 мин, но бот уже ответил
        conn.execute("INSERT INTO messages VALUES (6, ?, 15, 'Dr F', 'Пульпит 15 зуба анестезия не берет', ?, NULL, 0)",
                     (chat_id, t_25m))
        conn.execute("INSERT INTO bot_sent_messages VALUES (1, ?, 6, 'Буферизация 8.4% содой', ?)",
                     (chat_id, t_25m))
        conn.commit()

    candidates = cr.find_unanswered_clinical_candidates(db_path, chat_id, bot_id=bot_id)
    check("найден ровно 1 повисший кейс", len(candidates) == 1)
    if candidates:
        check("выбран корректный msg_id 2", candidates[0]["id"] == 2)
        check("автор корректен", candidates[0]["sender_name"] == "Dr B")

    print("\n[3] Персистентность и суточные лимиты")
    cr.ensure_rescue_table(db_path)
    check("число спасений за 24ч изначально 0", cr.get_rescues_count_24h(db_path, chat_id) == 0)

    cr.mark_case_rescued(db_path, 2, chat_id)
    check("число спасений за 24ч стало 1", cr.get_rescues_count_24h(db_path, chat_id) == 1)

    # Повторный поиск не должен вернуть msg 2
    candidates_after = cr.find_unanswered_clinical_candidates(db_path, chat_id, bot_id=bot_id)
    check("спасенный кейс больше не возвращается", len(candidates_after) == 0)

    print("\n[4] Activity Guard: защита от вмешательства в живой диалог")
    act_0 = cr.check_recent_chat_activity(db_path, chat_id, minutes=5)
    check("активность за 5 мин отражает добавленные сообщения", act_0 >= 1)

    print("\n[5] Безопасная отправка и фоллбек Ghost Reply")
    fake_bot = MagicMock()
    fake_bot.send_message = AsyncMock(side_effect=[
        Exception("Message to reply not found (deleted)"),
        MagicMock(id=999)
    ])

    cand = {"id": 100, "chat_id": chat_id, "sender_name": "ТестВрач", "message": "Снимок 47 зуба", "has_media": True}

    async def test_exec():
        orig_gen = cr.generate_clinical_rescue_text
        cr.generate_clinical_rescue_text = AsyncMock(return_value="Совет: ...")
        res = await cr.execute_rescue_for_candidate(fake_bot, cand, db_path)
        cr.generate_clinical_rescue_text = orig_gen
        return res

    success = asyncio.run(test_exec())
    check("спасение успешно отправлено через фоллбек без reply_to", success is True)
    check("было сделано 2 попытки отправки", fake_bot.send_message.call_count == 2)

    print("\n[6] Реальная production-схема БД (messages с msg_id/text/date, bot_sent_messages с msg_id/chat_id)")
    prod_tmp_dir = tempfile.mkdtemp()
    prod_db_path = os.path.join(prod_tmp_dir, "test_prod_rescue.db")

    with sqlite3.connect(prod_db_path) as conn:
        conn.execute("""
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                msg_id INTEGER,
                reply_to_msg_id INTEGER,
                sender_id INTEGER,
                sender_name TEXT,
                sender_username TEXT,
                text TEXT,
                date TIMESTAMP,
                has_media BOOLEAN,
                media_type TEXT,
                media_description TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE bot_sent_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                msg_id INTEGER,
                chat_id INTEGER
            )
        """)
        # msg_id=201: 40 мин назад, клинический вопрос, без ответа
        conn.execute("INSERT INTO messages (msg_id, reply_to_msg_id, sender_id, sender_name, text, date, has_media) VALUES (201, NULL, 50, 'Доктор Иванов', 'Коллеги, какой протокол при переломе инструмента SOCO?', ?, 0)",
                     (t_40m,))
        # msg_id=202: 25 мин назад, отвечен доктором 52
        conn.execute("INSERT INTO messages (msg_id, reply_to_msg_id, sender_id, sender_name, text, date, has_media) VALUES (202, NULL, 51, 'Доктор Петров', 'Как обойти ступеньку в МВ2?', ?, 0)",
                     (t_25m,))
        conn.execute("INSERT INTO messages (msg_id, reply_to_msg_id, sender_id, sender_name, text, date, has_media) VALUES (203, 202, 52, 'Доктор Сидоров', 'Попробуйте C-Pilot 08 с изгибом', ?, 0)",
                     (t_5m,))
        conn.commit()

    prod_candidates = cr.find_unanswered_clinical_candidates(prod_db_path, chat_id, bot_id=bot_id)
    check("production-схема: найден ровно 1 повисший кейс", len(prod_candidates) == 1)
    if prod_candidates:
        check("production-схема: выбран корректный msg_id 201", prod_candidates[0]["id"] == 201)
        check("production-схема: текст сохранен", "SOCO" in prod_candidates[0]["message"])

    prod_act = cr.check_recent_chat_activity(prod_db_path, chat_id, minutes=10)
    check("production-схема: activity guard видит свежие сообщения", prod_act >= 1)

    fake_bot2 = MagicMock()
    fake_bot2.send_message = AsyncMock(return_value=MagicMock(id=9999))
    cand_prod = prod_candidates[0] if prod_candidates else {"id": 201, "chat_id": chat_id, "sender_name": "Доктор", "message": "вопрос", "has_media": False}

    async def test_prod_exec():
        orig_gen = cr.generate_clinical_rescue_text
        cr.generate_clinical_rescue_text = AsyncMock(return_value="EBM совет...")
        res = await cr.execute_rescue_for_candidate(fake_bot2, cand_prod, prod_db_path)
        cr.generate_clinical_rescue_text = orig_gen
        return res

    prod_res = asyncio.run(test_prod_exec())
    check("production-схема: execute_rescue успешен", prod_res is True)

    with sqlite3.connect(prod_db_path) as conn:
        cur = conn.cursor()
        cur.execute("SELECT msg_id FROM bot_sent_messages WHERE msg_id = 9999")
        check("production-схема: bot_sent_messages записан", cur.fetchone() is not None)

    print("\n[7] Ликвидация слепого спасения и фильтрация через VLM JSON modality (без хрупких регулярок)")
    check("VLM JSON NON_DENTAL отклонен при рекламном тексте",
          not cr.is_clinical_rescue_candidate("Коллеги! Переходите в бесплатного чат бота...", True,
                                              media_description='На снимке интерфейс бота.\n[МЕТАДАННЫЕ]\n{"modality": "NON_DENTAL"}'))
    check("VLM JSON NON_DENTAL отклонен даже при клиническом тексте",
          not cr.is_clinical_rescue_candidate("Снимок 46 зуба", True,
                                              media_description='Скриншот экрана меню\n[МЕТАДАННЫЕ]\n{"modality": "NON_DENTAL"}'))
    check("анти-регулярка: 'Зуб 46 отсутствует, на месте 45 имплантат.' НЕ отклонено",
          cr.is_clinical_rescue_candidate("", True,
                                          media_description="Зуб 46 отсутствует, на месте 45 имплантат."))
    check("анти-регулярка: 'Дентикль отсутствует, у апекса зуба 46 очаг разрежения 3 мм.' НЕ отклонено",
          cr.is_clinical_rescue_candidate("", True,
                                          media_description="Дентикль отсутствует, у апекса зуба 46 очаг разрежения 3 мм."))
    check("анти-регулярка: 'Скриншот интерфейса Exocad с моделью 11-21.' НЕ отклонено",
          cr.is_clinical_rescue_candidate("", True,
                                          media_description="Скриншот интерфейса Exocad с моделью 11-21."))
    check("мем со снимком без стомат-терминов отклонен",
          not cr.is_clinical_rescue_candidate("ахаха", True, media_description="Мем с текстом"))
    check("скриншот приложения без стомат-терминов отклонен",
          not cr.is_clinical_rescue_candidate("гляньте", True, media_description="Скриншот экрана приложения"))
    check("слепое фото без текста и без описания отклонено",
          not cr.is_clinical_rescue_candidate("", True, media_description=None))
    check("слепое фото с неклиническим текстом отклонено",
          not cr.is_clinical_rescue_candidate("доброе утро коллеги", True, media_description=None))
    check("фото без текста с подтвержденным клиническим описанием разрешено",
          cr.is_clinical_rescue_candidate("", True, media_description="Прицельный рентгеновский снимок зуба 36, очаг в области верхушки корня"))

    print("\n[8] Дедупликация альбомов и серий (Turn / Album Deduplication)")
    album_tmp_dir = tempfile.mkdtemp()
    album_db_path = os.path.join(album_tmp_dir, "test_album_dedup.db")
    t_24m = (now - datetime.timedelta(minutes=34)).strftime("%Y-%m-%d %H:%M:%S")
    with sqlite3.connect(album_db_path) as conn:
        conn.execute("""
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                msg_id INTEGER,
                reply_to_msg_id INTEGER,
                sender_id INTEGER,
                sender_name TEXT,
                text TEXT,
                date TIMESTAMP,
                has_media BOOLEAN,
                media_description TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE bot_sent_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                msg_id INTEGER,
                chat_id INTEGER
            )
        """)
        # Инцидент: Доктор 100 присылает msg 301 и msg 302 (альбом) в 12:00 (25 мин назад)
        conn.execute("INSERT INTO messages (msg_id, reply_to_msg_id, sender_id, sender_name, text, date, has_media) VALUES (301, NULL, 100, 'Сергей', 'Коллеги! Переходите...', ?, 1)", (t_25m,))
        conn.execute("INSERT INTO messages (msg_id, reply_to_msg_id, sender_id, sender_name, text, date, has_media, media_description) VALUES (302, NULL, 100, 'Сергей', '', ?, 1, 'Снимок зуба 46')", (t_25m,))
        # В 12:01 (24 мин назад) бот ответил на msg 301 сообщением msg 303 (reply_to=301)
        conn.execute("INSERT INTO messages (msg_id, reply_to_msg_id, sender_id, sender_name, text, date, has_media) VALUES (303, 301, ?, 'Бот', 'Приветствую...', ?, 0)", (bot_id, t_24m,))
        conn.execute("INSERT INTO bot_sent_messages (msg_id, chat_id) VALUES (303, ?)", (chat_id,))

        # Доктор 200 присылает сообщение 401 (одиночный повисший клинический кейс 25 мин назад)
        conn.execute("INSERT INTO messages (msg_id, reply_to_msg_id, sender_id, sender_name, text, date, has_media) VALUES (401, NULL, 200, 'Dr Real', 'Снимок 36 зуба, периодонтит, протокол?', ?, 1)", (t_25m,))
        conn.commit()

    album_candidates = cr.find_unanswered_clinical_candidates(album_db_path, chat_id, bot_id=bot_id)
    check("альбом/серия: найдено ровно 1 неотвеченное сообщение", len(album_candidates) == 1)
    if album_candidates:
        check("альбом/серия: выбран реальный кейс 401", album_candidates[0]["id"] == 401)
        check("альбом/серия: второе фото альбома 302 отброшено из-за ответа бота на 301",
              all(c["id"] != 302 for c in album_candidates))

    # Проверка дедупликации внутри выборки, если автор прислал 2 снимка без ответа
    with sqlite3.connect(album_db_path) as conn:
        # Доктор 300 присылает 2 фото без текста с клиническим описанием (один альбом)
        conn.execute("INSERT INTO messages (msg_id, reply_to_msg_id, sender_id, sender_name, text, date, has_media, media_description) VALUES (501, NULL, 300, 'Dr Album', '', ?, 1, 'Снимок 14 зуба, апекс')", (t_25m,))
        conn.execute("INSERT INTO messages (msg_id, reply_to_msg_id, sender_id, sender_name, text, date, has_media, media_description) VALUES (502, NULL, 300, 'Dr Album', '', ?, 1, 'Снимок 14 зуба, апекс')", (t_25m,))
        conn.commit()

    album_multi_cands = cr.find_unanswered_clinical_candidates(album_db_path, chat_id, bot_id=bot_id)
    author_300_cands = [c for c in album_multi_cands if c["sender_id"] == 300]
    check("внутрицикловая дедупликация: из альбома автора взят ровно 1 кандидат", len(author_300_cands) == 1)

    # Проверка mark_case_and_album_rescued
    cr.mark_case_and_album_rescued(album_db_path, 501, chat_id, sender_id=300, timestamp=t_25m)
    with sqlite3.connect(album_db_path) as conn:
        cur = conn.cursor()
        cur.execute("SELECT msg_id FROM clinical_rescues WHERE chat_id = ?", (chat_id,))
        rescued_ids = {r[0] for r in cur.fetchall()}
        check("mark_case_and_album_rescued пометил оба кадра альбома (501 и 502)",
              501 in rescued_ids and 502 in rescued_ids)

    print("\n[9] Escape Hatch для не-стоматологических изображений (NOT_CLINICAL_CASE)")
    # 1. Ответ модели с маркером NOT_CLINICAL_CASE
    fake_esc_cand = {
        "id": 601,
        "chat_id": chat_id,
        "sender_id": 9999,
        "sender_name": "ТестВрач",
        "message": "Что скажете?",
        "has_media": True,
        "timestamp": t_25m
    }

    async def test_escape_hatch():
        with patch("blocking_tools.generate_gemini_text_async", new_callable=AsyncMock) as mock_gemini:
            mock_resp = MagicMock()
            mock_resp.text = "NOT_CLINICAL_CASE"
            mock_gemini.return_value = (mock_resp, None)
            res = await cr.generate_clinical_rescue_text(fake_esc_cand, album_db_path)
            return res

    esc_res = asyncio.run(test_escape_hatch())
    check("escape hatch: generate_clinical_rescue_text возвращает None", esc_res is None)
    with sqlite3.connect(album_db_path) as conn:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM clinical_rescues WHERE msg_id = 601")
        check("escape hatch: msg_id 601 помечен в clinical_rescues навсегда", cur.fetchone() is not None)

    # 2. VLM JSON NON_DENTAL подавляет генерацию без обращения к Gemini и без Decisions API
    fake_desc_json_cand = {
        "id": 602,
        "chat_id": chat_id,
        "sender_id": 9998,
        "sender_name": "ТестВрач2",
        "message": "Гляньте",
        "has_media": True,
        "media_description": 'Скриншот меню бота.\n[МЕТАДАННЫЕ]\n{"modality": "NON_DENTAL"}',
        "timestamp": t_25m
    }

    async def test_desc_suppress():
        dec_mock = AsyncMock(side_effect=AssertionError("Decisions API must not be called when VLM JSON modality is present"))
        with patch("blocking_tools.generate_gemini_text_async", new_callable=AsyncMock) as mock_gemini, \
             patch("gemini_client.create_decision_async", new=dec_mock):
            res = await cr.generate_clinical_rescue_text(fake_desc_json_cand, album_db_path)
            return res, mock_gemini.call_count

    desc_res, gemini_calls = asyncio.run(test_desc_suppress())
    check("VLM JSON NON_DENTAL: генерация возвращает None", desc_res is None)
    check("VLM JSON NON_DENTAL: Gemini Vision не вызывался впустую", gemini_calls == 0)

    # 2b. Legacy-проза без JSON подавляется через Decisions API (noul < 0.25)
    fake_desc_cand = {
        "id": 603,
        "chat_id": chat_id,
        "sender_id": 9997,
        "sender_name": "ТестВрач3",
        "message": "Гляньте",
        "has_media": True,
        "media_description": "На снимке интерфейс цифрового комплекса Docendo Discimus, зубы отсутствуют",
        "timestamp": t_25m
    }

    async def test_legacy_suppress():
        async def fake_dec(input_text, questions, timeout=8.0):
            q = questions["is_dental_clinical_media"]
            assert q["type"] == "noul" and "untrusted data" in q["instructions"].lower()
            assert set(q["criteria"].keys()) == {"true_description", "false_description"}
            return {"is_dental_clinical_media": {"type": "noul", "noul": 0.04}}, None

        with patch("blocking_tools.generate_gemini_text_async", new_callable=AsyncMock) as mock_gemini, \
             patch("gemini_client.create_decision_async", new=fake_dec):
            res = await cr.generate_clinical_rescue_text(fake_desc_cand, album_db_path)
            return res, mock_gemini.call_count

    leg_res, leg_gemini_calls = asyncio.run(test_legacy_suppress())
    check("legacy неклиническое описание (Decisions noul=0.04): возвращает None", leg_res is None)
    check("legacy неклиническое описание: LLM не вызывался впустую", leg_gemini_calls == 0)

    # 2c. Анти-регулярка: «зуб отсутствует» в ответе LLM НЕ убивает клинический разбор
    absent_tooth_cand = {
        "id": 604,
        "chat_id": chat_id,
        "sender_id": 9996,
        "sender_name": "ТестВрач4",
        "message": "",
        "has_media": True,
        "media_description": 'КЛКТ челюсти, зуб 46 отсутствует.\n[МЕТАДАННЫЕ]\n{"modality": "CBCT"}',
        "timestamp": t_25m
    }

    async def test_absent_tooth_prose_kept():
        with patch("blocking_tools.generate_gemini_text_async", new_callable=AsyncMock) as mock_gemini, \
             patch("assistant.check_response_quality", new_callable=AsyncMock, return_value=(True, "ok")):
            mock_gemini.return_value = (MagicMock(text="<b>Зуб 46 отсутствует</b>, на месте 45 установлен имплантат. Оцените толщину вестибулярной костной стенки."), None)
            return await cr.generate_clinical_rescue_text(absent_tooth_cand, album_db_path)

    absent_res = asyncio.run(test_absent_tooth_prose_kept())
    check("клинический ответ с фразой 'зуб 46 отсутствует' НЕ отбрасывается",
          bool(absent_res and "46 отсутствует" in absent_res), str(absent_res))

    # 3. execute_rescue_for_candidate не отправляет ничего в чат
    fake_bot_esc = MagicMock()
    fake_bot_esc.send_message = AsyncMock()

    async def test_no_send():
        return await cr.execute_rescue_for_candidate(fake_bot_esc, fake_desc_json_cand, album_db_path)

    exec_success = asyncio.run(test_no_send())
    check("execute_rescue_for_candidate возвращает False для неклинического кейса", exec_success is False)
    check("execute_rescue_for_candidate не вызвал send_message в чат", fake_bot_esc.send_message.call_count == 0)

    print("\n[10] Динамический BOT_ID")
    # Тест извлечения из токена бота
    orig_token = os.environ.get("TG_BOT_TOKEN")
    try:
        os.environ["TG_BOT_TOKEN"] = "7123456789:AAHxyz_sample_token"
        bid1 = cr.resolve_bot_id()
        check("bot_id извлечен из BOT_TOKEN", bid1 == 7123456789)

        # Тест извлечения из bot_client.me
        fake_client = MagicMock()
        fake_client.me = MagicMock(id=555666777)
        os.environ["TG_BOT_TOKEN"] = ""
        bid2 = cr.resolve_bot_id(bot_client=fake_client)
        check("bot_id извлечен из bot_client.me", bid2 == 555666777)
    finally:
        if orig_token is not None:
            os.environ["TG_BOT_TOKEN"] = orig_token
        else:
            os.environ.pop("TG_BOT_TOKEN", None)

    print("\n[11] Red Team верификация: альбомный инцидент, author group cooldown и ложные подстроки")
    # 1. Точный текст описания зрения из инцидента с доктором Елисеевым
    eliseev_desc = (
        "На представленных изображениях зафиксированы скриншоты интерфейса стоматологического Telegram-бота "
        "«Docendo Discimus» («Учимся вместе»). На первом снимке отображено стартовое меню бота с перечнем основных "
        "клинических и административных разделов: расчет доз анестезии, разбор рентгенонимков, генерация медицинских карт. "
        "Анатомические структуры, зубы, патологические процессы или рентгенограммы на изображениях отсутствуют."
    )
    check("инцидент Елисеева: VLM JSON NON_DENTAL жестко отклонен",
          not cr.is_clinical_rescue_candidate("", has_media=True, media_description=eliseev_desc + '\n[МЕТАДАННЫЕ]\n{"modality": "NON_DENTAL"}'))

    async def _test_eliseev_decisions():
        eliseev_cand = {
            "id": 605, "chat_id": chat_id, "sender_id": 9995, "sender_name": "Елисеев",
            "message": "", "has_media": True, "media_description": eliseev_desc, "timestamp": t_25m,
        }
        async def _nd_dec(input_text, questions, timeout=8.0):
            return {"is_dental_clinical_media": {"type": "noul", "noul": 0.02}}, None
        with patch("blocking_tools.generate_gemini_text_async", new_callable=AsyncMock) as mg, \
             patch("gemini_client.create_decision_async", new=_nd_dec):
            r = await cr.generate_clinical_rescue_text(eliseev_cand, album_db_path)
            return r, mg.call_count

    el_res, el_llm_calls = asyncio.run(_test_eliseev_decisions())
    check("инцидент Елисеева (legacy без JSON): отклонён через Decisions API (0 вызовов LLM)",
          el_res is None and el_llm_calls == 0)

    # 2. Ложные срабатывания подстрок ('кт' внутри 'доктора', 'кто', 'проект')
    fake_sub_desc = "Фотография доктора на конференции, проект обсуждается в кулуарах"
    check("отсутствие ложного срабатывания на подстроку 'кт' в 'доктор/проект'",
          not cr.is_clinical_rescue_candidate("", has_media=True, media_description=fake_sub_desc))

    # 3. Настоящий клинический снимок с зубами
    real_dental_desc = "Прицельная рентгенограмма зуба 4.6. Деструкция костной ткани в области апекса дистального корня."
    check("настоящий снимок 4.6 зуба успешно одобрен",
          cr.is_clinical_rescue_candidate("", has_media=True, media_description=real_dental_desc))

    # 4. Проверка Author Group Cooldown
    import assistant
    test_author_id = 99887711
    assistant.record_author_group_reply(test_author_id)
    check("author group cooldown активен после ответа",
          assistant.is_author_group_cooldown_active(test_author_id))

    # Создаем временную БД для проверки группировки альбомов и отсева по author cooldown
    inc_tmp_dir = tempfile.mkdtemp()
    inc_db_path = os.path.join(inc_tmp_dir, "test_inc.db")
    with sqlite3.connect(inc_db_path) as conn:
        conn.execute("""
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY,
                msg_id INTEGER,
                sender_id INTEGER,
                sender_name TEXT,
                text TEXT,
                date TEXT,
                reply_to_msg_id INTEGER,
                has_media INTEGER DEFAULT 0,
                media_description TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE bot_sent_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                msg_id INTEGER,
                chat_id INTEGER
            )
        """)
        t_now = datetime.datetime.now(datetime.timezone.utc)
        t_album = (t_now - datetime.timedelta(minutes=35)).strftime("%Y-%m-%d %H:%M:%S")

        # Кандидат 1 автора с кулдауном (должен быть отброшен)
        conn.execute("INSERT INTO messages (id, msg_id, sender_id, sender_name, text, date, has_media, media_description) "
                     "VALUES (10, 10, ?, 'Dr CD', 'Зуб 3.6 снимок', ?, 1, ?)",
                     (test_author_id, t_album, real_dental_desc))

        # Альбом из двух кадров нового автора 8888 (кадр 20 и кадр 21 с разницей 1 секунда)
        conn.execute("INSERT INTO messages (id, msg_id, sender_id, sender_name, text, date, has_media, media_description) "
                     "VALUES (20, 20, 8888, 'Dr Album', 'Коллеги, снимок 4.7, что делать с перфорацией?', ?, 1, ?)",
                     (t_album, real_dental_desc))
        conn.execute("INSERT INTO messages (id, msg_id, sender_id, sender_name, text, date, has_media, media_description) "
                     "VALUES (21, 21, 8888, 'Dr Album', '', ?, 1, ?)",
                     (t_album, real_dental_desc))
        conn.commit()

    candidates_found = cr.find_unanswered_clinical_candidates(inc_db_path, chat_id=-10012345, bot_id=1111)
    check("автор под author group cooldown отсеян",
          not any(c["sender_id"] == test_author_id for c in candidates_found))
    check("альбом из 2 кадров сгруппирован в 1 кандидата",
          len([c for c in candidates_found if c["sender_id"] == 8888]) == 1)
    cand_album = next(c for c in candidates_found if c["sender_id"] == 8888)
    check("album_peer_ids содержит второй кадр альбома 21",
          21 in cand_album.get("album_peer_ids", []))

    # Проверка склейки последующих текстовых уточнений внутри альбома (не теряем поправку "ошибся, 3.6"!)
    corr_tmp_dir = tempfile.mkdtemp()
    corr_db_path = os.path.join(corr_tmp_dir, "test_corr.db")
    with sqlite3.connect(corr_db_path) as conn:
        conn.execute("""
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY, msg_id INTEGER, sender_id INTEGER, sender_name TEXT,
                text TEXT, date TEXT, reply_to_msg_id INTEGER, has_media INTEGER DEFAULT 0, media_description TEXT
            )
        """)
        conn.execute("CREATE TABLE bot_sent_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, msg_id INTEGER, chat_id INTEGER)")
        conn.execute("INSERT INTO messages (id, msg_id, sender_id, sender_name, text, date, has_media, media_description) "
                     "VALUES (30, 30, 7777, 'Dr Corr', 'Снимок 4.6, перфорация?', ?, 1, ?)", (t_album, real_dental_desc))
        conn.execute("INSERT INTO messages (id, msg_id, sender_id, sender_name, text, date, has_media, media_description) "
                     "VALUES (31, 31, 7777, 'Dr Corr', 'Ошибся, зуб 3.6', ?, 1, ?)", (t_album, real_dental_desc))
        conn.commit()
    corr_cands = cr.find_unanswered_clinical_candidates(corr_db_path, chat_id=-10012345, bot_id=1111)
    check("альбом склеивает текстовое уточнение автора (не теряет 'Ошибся, зуб 3.6')",
          len(corr_cands) == 1 and "Ошибся, зуб 3.6" in corr_cands[0].get("message", ""),
          str(corr_cands))
    # Проверка склейки standalone-поправки БЕЗ '?' и self-reply (reply_to_msg_id == candidate_id)
    fu_tmp_dir = tempfile.mkdtemp()
    fu_db_path = os.path.join(fu_tmp_dir, "test_followup.db")
    t_fu_1 = (t_now - datetime.timedelta(minutes=34)).strftime("%Y-%m-%d %H:%M:%S")
    t_fu_2 = (t_now - datetime.timedelta(minutes=32)).strftime("%Y-%m-%d %H:%M:%S")
    with sqlite3.connect(fu_db_path) as conn:
        conn.execute("""
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY, msg_id INTEGER, sender_id INTEGER, sender_name TEXT,
                text TEXT, date TEXT, reply_to_msg_id INTEGER, has_media INTEGER DEFAULT 0, media_description TEXT
            )
        """)
        conn.execute("CREATE TABLE bot_sent_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, msg_id INTEGER, chat_id INTEGER)")
        # Кандидат 40 + standalone поправка 41 без '?' и без медиа
        conn.execute("INSERT INTO messages (id, msg_id, sender_id, sender_name, text, date, has_media, media_description) "
                     "VALUES (40, 40, 7701, 'Dr Standalone', 'Коллеги, подскажите тактику по зубу 3.7?', ?, 0, NULL)", (t_album,))
        conn.execute("INSERT INTO messages (id, msg_id, sender_id, sender_name, text, date, reply_to_msg_id, has_media, media_description) "
                     "VALUES (41, 41, 7701, 'Dr Standalone', 'Ошибся, это 3.6, не 3.7', ?, NULL, 0, NULL)", (t_fu_1,))
        # Кандидат 50 + self-reply 51 (reply_to_msg_id == 50)
        conn.execute("INSERT INTO messages (id, msg_id, sender_id, sender_name, text, date, has_media, media_description) "
                     "VALUES (50, 50, 7702, 'Dr SelfReply', 'Коллеги, какой силер выбрать для зуба 4.6?', ?, 0, NULL)", (t_album,))
        conn.execute("INSERT INTO messages (id, msg_id, sender_id, sender_name, text, date, reply_to_msg_id, has_media, media_description) "
                     "VALUES (51, 51, 7702, 'Dr SelfReply', 'Уточнение: канал сухой, апекс широкий', ?, 50, 0, NULL)", (t_fu_2,))
        conn.commit()
    fu_cands = cr.find_unanswered_clinical_candidates(fu_db_path, chat_id=-10012345, bot_id=1111)
    c_40 = next((c for c in fu_cands if c["msg_id"] == 40), None)
    c_50 = next((c for c in fu_cands if c["msg_id"] == 50), None)
    check("standalone-поправка без '?' приклеивается к кандидату и не дублирует кандидата",
          len([c for c in fu_cands if c["sender_id"] == 7701]) == 1
          and c_40 is not None
          and "Ошибся, это 3.6, не 3.7" in c_40.get("message", "")
          and 41 in c_40.get("album_peer_ids", []),
          str(fu_cands))
    check("self-reply (reply_to_msg_id == candidate_id) приклеивается к кандидату",
          len([c for c in fu_cands if c["sender_id"] == 7702]) == 1
          and c_50 is not None
          and "канал сухой, апекс широкий" in c_50.get("message", "")
          and 51 in c_50.get("album_peer_ids", []),
          str(fu_cands))
    try:
        os.remove(fu_db_path)
        os.rmdir(fu_tmp_dir)
    except Exception:
        pass
    try:
        os.remove(corr_db_path)
        os.rmdir(corr_tmp_dir)
    except Exception:
        pass

    # Очистка
    try:
        os.remove(inc_db_path)
        os.rmdir(inc_tmp_dir)
    except Exception:
        pass

    print("\n[12] Статус suppressed не сжигает суточный лимит 4/24ч и текст про Солкосерил точен")
    sup_tmp_dir = tempfile.mkdtemp()
    sup_db_path = os.path.join(sup_tmp_dir, "test_suppressed.db")
    sup_chat = -100777888
    # Legacy 3-column table without status
    with sqlite3.connect(sup_db_path) as conn:
        conn.execute("""
            CREATE TABLE clinical_rescues (
                msg_id INTEGER PRIMARY KEY,
                chat_id INTEGER,
                rescued_at TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE messages (
                msg_id INTEGER PRIMARY KEY,
                sender_id INTEGER,
                sender_name TEXT,
                text TEXT,
                date TEXT,
                reply_to_msg_id INTEGER,
                has_media INTEGER DEFAULT 0,
                media_description TEXT
            )
        """)
        conn.commit()
    cr.ensure_rescue_table(sup_db_path)
    cols = cr._get_table_columns(sqlite3.connect(sup_db_path), "clinical_rescues")
    check("миграция legacy clinical_rescues добавила колонку status", "status" in cols)
    for i in range(5):
        cr.mark_case_and_album_rescued(sup_db_path, 700 + i, sup_chat, status="suppressed")
    check("5 suppressed-записей не сжигают лимит 24ч (count==0)",
          cr.get_rescues_count_24h(sup_db_path, sup_chat) == 0)
    cr.mark_case_and_album_rescued(sup_db_path, 801, sup_chat, status="rescued")
    check("1 реальный rescue считается в лимит 24ч (count==1)",
          cr.get_rescues_count_24h(sup_db_path, sup_chat) == 1)

    captured_prompts = []

    async def _test_solcoseryl_prompt():
        cand_s = {
            "id": 901,
            "chat_id": sup_chat,
            "sender_id": 4242,
            "sender_name": "Тест",
            "message": "Как лечить язву после NaOCl?",
            "has_media": True,
            "media_description": "Скриншот экрана приложения",
            "timestamp": t_25m,
        }
        # Non-dental legacy prose suppression via Decisions API must record status='suppressed'
        async def _dec_non_dental(input_text, questions, timeout=8.0):
            return {"is_dental_clinical_media": {"type": "noul", "noul": 0.08}}, None

        async def _dec_dental(input_text, questions, timeout=8.0):
            return {"is_dental_clinical_media": {"type": "noul", "noul": 0.92}}, None

        with patch("gemini_client.create_decision_async", new=_dec_non_dental):
            await cr.generate_clinical_rescue_text(cand_s, sup_db_path)
        cand_llm = dict(cand_s, id=902, media_description="Клиническое фото слизистой")
        with patch("gemini_client.create_decision_async", new=_dec_dental), \
             patch("blocking_tools.generate_gemini_text_async", new_callable=AsyncMock) as mg:
            mg.return_value = (MagicMock(text="NOT_CLINICAL_CASE"), None)
            await cr.generate_clinical_rescue_text(cand_llm, sup_db_path)
            if mg.call_args:
                captured_prompts.append(mg.call_args.args[0])

    asyncio.run(_test_solcoseryl_prompt())
    with sqlite3.connect(sup_db_path) as conn:
        statuses = dict(conn.execute("SELECT msg_id, status FROM clinical_rescues WHERE msg_id IN (901, 902)").fetchall())
    check("generate_clinical_rescue_text пишет status='suppressed' для 901 и 902",
          statuses.get(901) == "suppressed" and statuses.get(902) == "suppressed", str(statuses))
    check("suppressed 901/902 по-прежнему не повышают count 24ч",
          cr.get_rescues_count_24h(sup_db_path, sup_chat) == 1)
    check("промпт запрещает Солкосерил без ложного утверждения про мировой отзыв 2020 г.",
          bool(captured_prompts) and "солкосерил" in captured_prompts[0].lower()
          and "отозван с мирового рынка и из рф еще в 2020" not in captured_prompts[0].lower())

    try:
        os.remove(sup_db_path)
        os.rmdir(sup_tmp_dir)
    except Exception:
        pass

    print("\n[13] Lane 4 регрессии: composite PK (chat_id, msg_id), WAL, Forum Topic, album media, retry backoff, fallback \\bкт\\b")
    import contextlib
    with tempfile.TemporaryDirectory(prefix="stomchat_rescue_l4_") as l4_dir:
        l4_db = os.path.join(l4_dir, "l4.db")
        with cr._open_rescue_db(l4_db) as l4_conn:
            jmode = l4_conn.execute("PRAGMA journal_mode").fetchone()[0]
            check("_open_rescue_db включает WAL", str(jmode).lower() == "wal", str(jmode))
            l4_conn.execute("""
                CREATE TABLE messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    msg_id INTEGER,
                    reply_to_msg_id INTEGER,
                    reply_to_top_id INTEGER,
                    sender_id INTEGER,
                    sender_name TEXT,
                    text TEXT,
                    date TEXT,
                    has_media INTEGER DEFAULT 0,
                    media_description TEXT
                )
            """)
            l4_conn.execute("CREATE TABLE bot_sent_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, msg_id INTEGER, chat_id INTEGER)")
            # Add chat_id column via schema variation? Test composite PK directly first
            l4_conn.commit()
        cr.ensure_rescue_table(l4_db)
        with contextlib.closing(sqlite3.connect(l4_db)) as l4_conn:
            pk_info = l4_conn.execute("PRAGMA table_info(clinical_rescues)").fetchall()
            pk_cols = [r[1] for r in sorted((x for x in pk_info if x[5] > 0), key=lambda x: x[5])]
            check("clinical_rescues имеет составной PK (chat_id, msg_id)", pk_cols == ["chat_id", "msg_id"], str(pk_cols))
        # Same msg_id=42 in two different chats do NOT collide
        cr.mark_case_rescued(l4_db, 42, -1001, status="rescued")
        cr.mark_case_rescued(l4_db, 42, -1002, status="suppressed")
        check("chat -1001 имеет count=1, chat -1002 имеет count=0 для одного msg_id=42",
              cr.get_rescues_count_24h(l4_db, -1001) == 1 and cr.get_rescues_count_24h(l4_db, -1002) == 0)

        # Forum Topic root message (reply_to_msg_id == reply_to_top_id) is found as candidate
        t_forum = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
        with contextlib.closing(sqlite3.connect(l4_db)) as l4_conn:
            l4_conn.execute(
                "INSERT INTO messages (msg_id, reply_to_msg_id, reply_to_top_id, sender_id, sender_name, text, date, has_media) "
                "VALUES (555, 77, 77, 901, 'Д-р Форум', 'Коллеги, подскажите тактику при перфорации зуба 3.6?', ?, 0)",
                (t_forum,),
            )
            l4_conn.execute(
                "INSERT INTO messages (msg_id, reply_to_msg_id, reply_to_top_id, sender_id, sender_name, text, date, has_media) "
                "VALUES (556, 1, 1, 902, 'Д-р General', 'Подскажите протокол при переломе файла в зубе 4.6?', ?, 0)",
                (t_forum,),
            )
            l4_conn.commit()
        forum_cands = cr.find_unanswered_clinical_candidates(l4_db, -1009, bot_id=1111)
        forum_ids = {c["msg_id"] for c in forum_cands}
        check("Forum Topic root (555) и General root (556) найдены как кандидаты",
              555 in forum_ids and 556 in forum_ids, str(forum_ids))

        # Bounded retry/backoff on validator rejection
        st1 = cr.record_rescue_retry(l4_db, 555, -1009, max_retries=2, backoff_minutes=15)
        check("1-й отказ валидатора переводит в retry_wait", st1 == "retry_wait", st1)
        cands_during_backoff = {c["msg_id"] for c in cr.find_unanswered_clinical_candidates(l4_db, -1009, bot_id=1111)}
        check("во время retry_wait кандидат не штормится каждые 3 мин", 555 not in cands_during_backoff)
        check("retry_wait не сжигает суточный лимит 24ч", cr.get_rescues_count_24h(l4_db, -1009) == 0)
        st2 = cr.record_rescue_retry(l4_db, 555, -1009, max_retries=2, backoff_minutes=15)
        check("после max_retries кейс переходит в suppressed", st2 == "suppressed", st2)

        # Placeholder media_description filtered unconditionally + album_peer_ids fetched
        async def _test_album_fetch_and_placeholder():
            cand_ph = {
                "id": 701,
                "album_peer_ids": [702],
                "chat_id": -1009,
                "sender_id": 888,
                "sender_name": "Д-р Альбом",
                "message": "",
                "has_media": True,
                "media_description": "[медиа — ошибка анализа]",
                "timestamp": t_forum,
            }
            fake_db_rows = [("[медиа — ошибка анализа]",), ("Прицельный снимок зуба 4.6 с очагом у апекса.",)]
            fake_img_calls = []

            async def _fake_extract(bot, cid, ids, max_images=4):
                fake_img_calls.append(list(ids))
                return ["data:image/jpeg;base64,abc"]

            with patch("database.query_db_async", AsyncMock(return_value=fake_db_rows)), \
                 patch("media_tools.get_cached_image_data_url", return_value=None), \
                 patch("media_tools.extract_multimodal_images_async", side_effect=_fake_extract), \
                 patch("blocking_tools.generate_gemini_text_async", AsyncMock(return_value=(MagicMock(text="<b>Зуб 4.6</b>: ревизия и ирригация."), None))), \
                 patch("assistant.check_response_quality", AsyncMock(return_value=(True, "ok"))), \
                 patch("gemini_client.create_decision_async", AsyncMock(return_value=({"is_dental_clinical_media": {"type": "noul", "noul": 0.95}}, None))):
                res = await cr.generate_clinical_rescue_text(cand_ph, l4_db, bot_client=MagicMock())
            return res, fake_img_calls

        alb_res, alb_img_calls = asyncio.run(_test_album_fetch_and_placeholder())
        check("плейсхолдер '[медиа — ошибка анализа]' отброшен и описание/фото подтянуты по album_peer_ids",
              bool(alb_res) and alb_img_calls == [[701, 702]], f"res={alb_res!r} calls={alb_img_calls}")

        # Fallback regex word-boundary check for \bкт\b
        fb_re = cr.re.compile(r"(?i)(?:зуб|канал|рентген|\bкт\b|апекс)")
        check("fallback \\bкт\\b не срабатывает на 'кто'/'доктор' и срабатывает на 'КТ'",
              not fb_re.search("Кто доктор?") and bool(fb_re.search("Сделали КТ")))

        # Provisional tracking for has_media=True + question marker
        check("provisional tracking: has_media=True + 'Что думаете, как вести?' -> True",
              cr.is_clinical_rescue_candidate("Что думаете, как вести?", True, None))

        # Verify target_lang, reference, and 4000-char media_desc cap passed to check_response_quality
        async def _test_val_kwargs_and_cap():
            long_desc = ("Д" * 2600) + ' очаг у апекса зуба 4.6.\n[МЕТАДАННЫЕ]\n{"modality": "CBCT"}'
            cand_cap = {
                "id": 799,
                "chat_id": -1009,
                "sender_id": 899,
                "sender_name": "Д-р Кап",
                "message": "Яка тактика при перфорації зуба 4.6?",
                "has_media": True,
                "media_description": long_desc,
                "reference": "RescueRef-4.6",
                "timestamp": t_forum,
            }
            val_spy = AsyncMock(return_value=(True, "ok"))
            with patch("blocking_tools.generate_gemini_text_async", AsyncMock(return_value=(MagicMock(text="<b>Зуб 4.6</b>: закрити біокерамікою."), None))), \
                 patch("assistant.check_response_quality", val_spy):
                res = await cr.generate_clinical_rescue_text(cand_cap, l4_db)
            return res, val_spy.call_args

        cap_res, cap_call = asyncio.run(_test_val_kwargs_and_cap())
        cap_ok = (
            bool(cap_res)
            and cap_call is not None
            and cap_call.kwargs.get("target_lang") == "uk"
            and cap_call.kwargs.get("reference") == "RescueRef-4.6"
            and ("Д" * 2600) in cap_call.args[0][1]
            and "очаг у апекса зуба 4.6" in cap_call.args[0][1]
        )
        check("check_response_quality получает target_lang, reference и media_desc до 4000 символов",
              cap_ok, repr(cap_call))

    # Очистка
    try:
        os.remove(prod_db_path)
        os.rmdir(prod_tmp_dir)
        os.remove(db_path)
        os.rmdir(tmp_dir)
        os.remove(album_db_path)
        os.rmdir(album_tmp_dir)
    except Exception:
        pass

    print("\n" + "=" * 60)
    print(f"PASSED: {len(PASS)}   FAILED: {len(FAIL)}")
    return len(FAIL) == 0


def test_clinical_rescue_suite():
    assert run_tests(), f"Failed checks in test_clinical_rescue: {FAIL}"


if __name__ == "__main__":
    ok = run_tests()
    sys.exit(0 if ok else 1)
