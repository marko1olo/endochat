# -*- coding: utf-8 -*-
"""
Модуль асинхронного хранения данных опросов и статистики врачей (stomat_bot.db).

Архитектура таблиц:
1. daily_polls:
   - id INTEGER PRIMARY KEY (уникальный poll_id из Telegram)
   - chat_id INTEGER NOT NULL
   - case_msg_id INTEGER (ID сообщения с описанием кейса/снимком)
   - poll_msg_id INTEGER (ID сообщения с самим опросом)
   - resolution_msg_id INTEGER (ID сообщения с глубоким клиническим разбором)
   - poll_type TEXT NOT NULL ('quiz', 'regular', 'lifestyle')
   - topic TEXT NOT NULL ('endo', 'ortho', 'surgery', 'therapy', 'materials', 'lifestyle')
   - question TEXT NOT NULL
   - options_json TEXT NOT NULL
   - correct_option_id INTEGER
   - explanation_brief TEXT
   - explanation_deep TEXT
   - created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
   - closed_at TIMESTAMP
   - is_closed BOOLEAN DEFAULT 0

2. poll_votes:
   - id INTEGER PRIMARY KEY AUTOINCREMENT
   - poll_id INTEGER NOT NULL
   - user_id INTEGER NOT NULL
   - user_name TEXT
   - selected_option INTEGER NOT NULL
   - is_correct BOOLEAN
   - voted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
   - UNIQUE(poll_id, user_id) -- один врач = один голос в опросе
"""

import datetime
import json
import logging
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, List, Optional, Set, Tuple, Union

import aiosqlite

logger = logging.getLogger(__name__)

# Допустимые типы опросов и тематики
VALID_POLL_TYPES: Set[str] = {"quiz", "regular", "lifestyle"}
VALID_TOPICS: Set[str] = {"endo", "ortho", "surgery", "therapy", "materials", "lifestyle", "pharma"}


def calculate_quiz_streaks(
    vote_dates_desc: List[Union[str, datetime.date]],
    today_date: Optional[datetime.date] = None
) -> Tuple[int, int]:
    """
    Вычисляет (current_streak, max_streak) в днях подряд по списку уникальных дат
    успешных решений квизов (is_correct=1), отсортированных по убыванию.
    Учитывает календарные сутки по МСК (UTC+3):
      - если врач ответил сегодня (день 0) или вчера (день 1) — серия не сгорает;
      - если пропуск > 1 календарного дня — current_streak сбрасывается в 0;
      - max_streak сохраняет исторический рекорд побед доктора.
    """
    if not vote_dates_desc:
        return 0, 0

    if today_date is None:
        today_date = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=3)).date()

    parsed_dates: List[datetime.date] = []
    for d in vote_dates_desc:
        if isinstance(d, str):
            try:
                parsed_dates.append(datetime.date.fromisoformat(d.strip().replace("T", " ").split()[0]))
            except ValueError:
                pass
        elif isinstance(d, datetime.date):
            parsed_dates.append(d)

    if not parsed_dates:
        return 0, 0

    unique_dates = sorted(list(set(parsed_dates)), reverse=True)

    max_streak = 0
    temp_streak = 1
    for i in range(len(unique_dates) - 1):
        diff = (unique_dates[i] - unique_dates[i + 1]).days
        if diff == 1:
            temp_streak += 1
        elif diff > 1:
            if temp_streak > max_streak:
                max_streak = temp_streak
            temp_streak = 1
    if temp_streak > max_streak:
        max_streak = temp_streak

    current_streak = 0
    latest = unique_dates[0]
    days_since_latest = (today_date - latest).days

    # Учитываем календарные сутки: сегодня (0), вчера (1) или опережение часового пояса (-1, ночь МСК опережает UTC)
    if -1 <= days_since_latest <= 1:
        current_streak = 1
        for i in range(len(unique_dates) - 1):
            diff = (unique_dates[i] - unique_dates[i + 1]).days
            if diff == 1:
                current_streak += 1
            else:
                break
    else:
        current_streak = 0

    max_streak = max(max_streak, current_streak)
    return current_streak, max_streak



def _resolve_db_path(db_path: Optional[str] = None) -> str:
    """Возвращает абсолютный путь к БД SQLite относительно корня репозитория."""
    from pathlib import Path
    root = Path(__file__).resolve().parent
    raw = None
    if db_path is not None and db_path.strip():
        raw = db_path.strip()
    else:
        try:
            import config
            cfg_db = getattr(config, "DB_PATH", None)
            if cfg_db and str(cfg_db).strip():
                raw = str(cfg_db).strip()
        except Exception:
            pass
    if not raw:
        raw = "endo_bot.db" if (root / "endo_bot.db").exists() else "stomat_bot.db"
    p = Path(raw)
    if not p.is_absolute():
        p = root / p
    return str(p.resolve())


@asynccontextmanager
async def get_db_connection(db_path: Optional[str] = None) -> AsyncIterator[aiosqlite.Connection]:
    """Асинхронный контекстный менеджер подключения к базе SQLite с общим реестром WAL."""
    import db_worker
    target_path = _resolve_db_path(db_path)
    async with aiosqlite.connect(target_path, timeout=30.0) as db:
        await db.execute("PRAGMA busy_timeout = 30000")
        await db.execute("PRAGMA synchronous = NORMAL")
        await db.execute("PRAGMA cache_size = -4000")
        with db_worker._WAL_READY_LOCK:
            needs_wal = target_path not in db_worker._WAL_READY_PATHS
        if needs_wal:
            try:
                await db.execute("PRAGMA journal_mode = WAL")
                with db_worker._WAL_READY_LOCK:
                    db_worker._WAL_READY_PATHS.add(target_path)
            except Exception as e:
                logger.warning("Could not set WAL journal mode for %s: %s", target_path, e)
        db.row_factory = aiosqlite.Row
        yield db


async def init_poll_tables(db_path: Optional[str] = None) -> None:
    """
    Создаёт таблицы daily_polls и poll_votes, а также необходимые индексы.
    Идемпотентно (IF NOT EXISTS).
    """
    async with get_db_connection(db_path) as db:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS daily_polls (
                id INTEGER PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                case_msg_id INTEGER,
                poll_msg_id INTEGER,
                resolution_msg_id INTEGER,
                poll_type TEXT NOT NULL,
                topic TEXT NOT NULL,
                question TEXT NOT NULL,
                options_json TEXT NOT NULL,
                correct_option_id INTEGER,
                explanation_brief TEXT,
                explanation_deep TEXT,
                case_intro TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                closed_at TIMESTAMP,
                is_closed BOOLEAN DEFAULT 0
            )
            """
        )

        async with db.execute("PRAGMA table_info(daily_polls)") as cursor:
            existing_cols = {row[1] for row in await cursor.fetchall()}
        for col_name, col_def in (
            ("case_intro", "TEXT"),
            ("discussion_seed_question", "TEXT"),
            ("total_voters", "INTEGER DEFAULT 0"),
            ("results_json", "TEXT"),
        ):
            if col_name not in existing_cols:
                await db.execute(f"ALTER TABLE daily_polls ADD COLUMN {col_name} {col_def}")

        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS poll_votes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                poll_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                user_name TEXT,
                selected_option INTEGER NOT NULL,
                is_correct BOOLEAN,
                voted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(poll_id, user_id)
            )
            """
        )

        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_daily_polls_chat_active ON daily_polls(chat_id, is_closed)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_daily_polls_topic ON daily_polls(topic)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_daily_polls_created_at ON daily_polls(created_at)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_poll_votes_poll_id ON poll_votes(poll_id)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_poll_votes_user_id ON poll_votes(user_id)"
        )

        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS interactive_quizzes (
                id INTEGER PRIMARY KEY,
                chat_id INTEGER,
                user_id INTEGER,
                quiz_type TEXT NOT NULL DEFAULT 'pm',
                topic TEXT NOT NULL,
                question TEXT NOT NULL,
                options_json TEXT NOT NULL,
                correct_option_id INTEGER NOT NULL,
                explanation TEXT NOT NULL,
                history_json TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                is_completed BOOLEAN DEFAULT 0,
                completed_at TIMESTAMP
            )
            """
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_interactive_quizzes_created ON interactive_quizzes(created_at)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_interactive_quizzes_user ON interactive_quizzes(user_id, is_completed)"
        )

        await db.commit()
    logger.debug("Таблицы и индексы опросов успешно инициализированы в %s", _resolve_db_path(db_path))


async def save_poll(
    poll_id: Optional[Union[int, Dict[str, Any]]] = None,
    chat_id: Optional[int] = None,
    case_msg_id: Optional[int] = None,
    poll_msg_id: Optional[int] = None,
    resolution_msg_id: Optional[int] = None,
    poll_type: Optional[str] = None,
    topic: Optional[str] = None,
    question: Optional[str] = None,
    options: Optional[Union[List[str], str]] = None,
    options_json: Optional[str] = None,
    correct_option_id: Optional[int] = None,
    explanation_brief: Optional[str] = None,
    explanation_deep: Optional[str] = None,
    case_intro: Optional[str] = None,
    discussion_seed_question: Optional[str] = None,
    is_closed: Optional[bool] = None,
    closed_at: Optional[str] = None,
    created_at: Optional[str] = None,
    db_path: Optional[str] = None,
    **kwargs: Any,
) -> bool:
    """
    Сохраняет опрос в таблицу daily_polls.
    Поддерживает вызов как через именованные аргументы, так и через передачу словаря.
    В случае повторного сохранения обновляет только переданные поля, сохраняя неизменными ранее записанные.
    """
    # Поддержка передачи словаря первым позиционным аргументом
    if isinstance(poll_id, dict):
        data = poll_id
        poll_id = data.get("poll_id") if data.get("poll_id") is not None else data.get("id")
        chat_id = data.get("chat_id", chat_id)
        case_msg_id = data.get("case_msg_id", case_msg_id)
        poll_msg_id = data.get("poll_msg_id", poll_msg_id)
        resolution_msg_id = data.get("resolution_msg_id", resolution_msg_id)
        poll_type = data.get("poll_type", poll_type)
        topic = data.get("topic", topic)
        question = data.get("question", question)
        if "options" in data and options is None:
            options = data["options"]
        if "options_json" in data and options_json is None:
            options_json = data["options_json"]
        correct_option_id = data.get("correct_option_id", correct_option_id)
        explanation_brief = data.get("explanation_brief", explanation_brief)
        explanation_deep = data.get("explanation_deep", explanation_deep)
        case_intro = data.get("case_intro", case_intro)
        discussion_seed_question = data.get("discussion_seed_question", discussion_seed_question)
        is_closed = data.get("is_closed", is_closed)
        closed_at = data.get("closed_at", closed_at)
        created_at = data.get("created_at", created_at)
        if db_path is None and "db_path" in data:
            db_path = data["db_path"]

    if poll_id is None and "id" in kwargs:
        poll_id = kwargs["id"]
    if case_intro is None and "case_intro" in kwargs:
        case_intro = kwargs["case_intro"]
    if discussion_seed_question is None and "discussion_seed_question" in kwargs:
        discussion_seed_question = kwargs["discussion_seed_question"]

    if poll_id is None:
        raise ValueError("Обязательный идентификатор poll_id не указан")
    if chat_id is None:
        raise ValueError("Обязательный идентификатор chat_id не указан")

    # Сериализация вариантов ответа
    final_options_json: Optional[str] = None
    if options_json is not None:
        if isinstance(options_json, str):
            final_options_json = options_json
        else:
            final_options_json = json.dumps(options_json, ensure_ascii=False)
    elif options is not None:
        if isinstance(options, str):
            final_options_json = options
        else:
            final_options_json = json.dumps(options, ensure_ascii=False)

    target_poll_id = int(poll_id)
    target_chat_id = int(chat_id)

    async with get_db_connection(db_path) as db:
        async with db.execute(
            "SELECT id FROM daily_polls WHERE id = ?", (target_poll_id,)
        ) as cursor:
            existing = await cursor.fetchone()

        if existing:
            # Обновление существующего опроса: изменяем только явно переданные поля
            update_fields: List[str] = ["chat_id = ?"]
            params: List[Any] = [target_chat_id]

            if case_msg_id is not None:
                update_fields.append("case_msg_id = ?")
                params.append(case_msg_id)
            if poll_msg_id is not None:
                update_fields.append("poll_msg_id = ?")
                params.append(poll_msg_id)
            if resolution_msg_id is not None:
                update_fields.append("resolution_msg_id = ?")
                params.append(resolution_msg_id)
            if poll_type is not None:
                update_fields.append("poll_type = ?")
                params.append(str(poll_type))
            if topic is not None:
                update_fields.append("topic = ?")
                params.append(str(topic))
            if question is not None:
                update_fields.append("question = ?")
                params.append(str(question))
            if final_options_json is not None:
                update_fields.append("options_json = ?")
                params.append(final_options_json)
            if correct_option_id is not None:
                update_fields.append("correct_option_id = ?")
                params.append(correct_option_id)
            if explanation_brief is not None:
                update_fields.append("explanation_brief = ?")
                params.append(explanation_brief)
            if explanation_deep is not None:
                update_fields.append("explanation_deep = ?")
                params.append(explanation_deep)
            if case_intro is not None:
                update_fields.append("case_intro = ?")
                params.append(case_intro)
            if discussion_seed_question is not None:
                update_fields.append("discussion_seed_question = ?")
                params.append(discussion_seed_question)
            if is_closed is not None:
                update_fields.append("is_closed = ?")
                params.append(1 if is_closed else 0)
                if is_closed:
                    update_fields.append("closed_at = COALESCE(?, closed_at, CURRENT_TIMESTAMP)")
                    params.append(closed_at)
            elif closed_at is not None:
                update_fields.append("closed_at = ?")
                params.append(closed_at)
            if created_at is not None:
                update_fields.append("created_at = ?")
                params.append(created_at)

            params.append(target_poll_id)
            sql = f"UPDATE daily_polls SET {', '.join(update_fields)} WHERE id = ?"
            await db.execute(sql, params)
        else:
            # Создание новой записи опроса
            closed_val = 1 if is_closed else 0
            insert_sql = """
                INSERT INTO daily_polls (
                    id, chat_id, case_msg_id, poll_msg_id, resolution_msg_id,
                    poll_type, topic, question, options_json, correct_option_id,
                    explanation_brief, explanation_deep, case_intro, discussion_seed_question, is_closed, closed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """
            insert_params = (
                target_poll_id,
                target_chat_id,
                case_msg_id,
                poll_msg_id,
                resolution_msg_id,
                str(poll_type or "quiz"),
                str(topic or "therapy"),
                str(question or ""),
                final_options_json or "[]",
                correct_option_id,
                explanation_brief,
                explanation_deep,
                case_intro,
                discussion_seed_question,
                closed_val,
                closed_at,
            )
            await db.execute(insert_sql, insert_params)
            if created_at is not None:
                await db.execute(
                    "UPDATE daily_polls SET created_at = ? WHERE id = ?",
                    (created_at, target_poll_id),
                )

        await db.commit()

    return True


def _format_poll_dict(row: aiosqlite.Row) -> Dict[str, Any]:
    """Форматирует строку из daily_polls в словарь с распакованным options."""
    d = dict(row)
    options_raw = d.get("options_json")
    parsed_options: List[str] = []
    if options_raw:
        try:
            data = json.loads(options_raw)
            if isinstance(data, list):
                parsed_options = [str(x) for x in data]
        except Exception:
            parsed_options = []
    d["options"] = parsed_options
    d["is_closed"] = bool(d.get("is_closed", 0))
    raw_tv = d.get("total_voters")
    try:
        d["total_voters"] = int(raw_tv) if raw_tv is not None and str(raw_tv).strip().isdigit() else 0
    except (ValueError, TypeError):
        d["total_voters"] = 0
    return d


async def get_poll(poll_id: int, db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Получает опрос по ID из таблицы daily_polls."""
    async with get_db_connection(db_path) as db:
        async with db.execute(
            "SELECT * FROM daily_polls WHERE id = ?", (int(poll_id),)
        ) as cursor:
            row = await cursor.fetchone()
            if row is None:
                return None
            return _format_poll_dict(row)


async def record_vote(
    poll_id: int,
    user_id: int,
    user_name: str,
    selected_option: int,
    is_correct: Optional[bool] = None,
    db_path: Optional[str] = None,
    allow_update: bool = False,
) -> bool:
    """
    Сохраняет голос врача в poll_votes с защитой от повторного голосования (UNIQUE(poll_id, user_id)).
    Если is_correct не передан (None), проверяет по daily_polls правильность выбранного ответа для квиза.
    Возвращает True, если голос успешно записан; False, если врач уже голосовал ранее (дубликат).
    Если allow_update=True, при повторном голосовании обновляет выбранный ответ.
    """
    target_poll_id = int(poll_id)
    target_user_id = int(user_id)
    target_option = int(selected_option)

    async with get_db_connection(db_path) as db:
        # Автоматическое определение типа опроса и валидация правильности ответа
        async with db.execute(
            "SELECT poll_type, correct_option_id FROM daily_polls WHERE id = ?",
            (target_poll_id,),
        ) as cursor:
            poll_row = await cursor.fetchone()

        poll_type = poll_row["poll_type"] if poll_row else "quiz"
        correct_option_id = poll_row["correct_option_id"] if poll_row else None

        evaluated_is_correct = is_correct
        if str(poll_type).lower() != "quiz":
            # Для опросов мнений и батлов материалов флаг правильности СТРОГО отсутствует (None)
            evaluated_is_correct = None
        elif evaluated_is_correct is None and correct_option_id is not None:
            evaluated_is_correct = (target_option == correct_option_id)

        correct_val: Optional[int] = None
        if evaluated_is_correct is not None:
            correct_val = 1 if evaluated_is_correct else 0

        if allow_update:
            cursor = await db.execute(
                """
                INSERT INTO poll_votes (
                    poll_id, user_id, user_name, selected_option, is_correct, voted_at
                ) VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(poll_id, user_id) DO UPDATE SET
                    selected_option = excluded.selected_option,
                    is_correct = excluded.is_correct,
                    user_name = excluded.user_name,
                    voted_at = CURRENT_TIMESTAMP
                """,
                (target_poll_id, target_user_id, user_name, target_option, correct_val),
            )
        else:
            cursor = await db.execute(
                """
                INSERT OR IGNORE INTO poll_votes (
                    poll_id, user_id, user_name, selected_option, is_correct
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (target_poll_id, target_user_id, user_name, target_option, correct_val),
            )
        await db.commit()
        return cursor.rowcount > 0



async def get_user_vote(poll_id: int, user_id: int, db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Проверяет, отвечал ли конкретный врач на данный опрос, и возвращает запись голоса."""
    async with get_db_connection(db_path) as db:
        async with db.execute(
            "SELECT * FROM poll_votes WHERE poll_id = ? AND user_id = ?",
            (int(poll_id), int(user_id)),
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None


async def has_user_voted(poll_id: int, user_id: int, db_path: Optional[str] = None) -> bool:
    """Проверяет, голосовал ли уже врач в данном опросе/квизе."""
    vote = await get_user_vote(poll_id, user_id, db_path=db_path)
    return vote is not None


async def save_interactive_quiz(
    quiz_id: int,
    chat_id: Optional[int] = None,
    user_id: Optional[int] = None,
    quiz_type: str = "pm",
    topic: str = "Стоматология",
    question: str = "",
    options: Optional[Union[List[str], str]] = None,
    correct_option_id: int = 0,
    explanation: str = "",
    history: Optional[Dict[str, Any]] = None,
    is_completed: bool = False,
    db_path: Optional[str] = None,
) -> bool:
    """
    Сохраняет метаданные интерактивного квиза в таблицу interactive_quizzes.
    Позволяет восстанавливать формулировку вопроса, варианты и EBM-обоснование
    при обработке ответов и подсветке кнопок без засорения user_interactive_states.
    """
    target_id = int(quiz_id)
    opts_json = "[]"
    if isinstance(options, list):
        opts_json = json.dumps(options, ensure_ascii=False)
    elif isinstance(options, str):
        opts_json = options
    hist_json = json.dumps(history or {}, ensure_ascii=False) if isinstance(history, dict) else (history or "{}")

    async with get_db_connection(db_path) as db:
        await db.execute(
            """
            INSERT OR REPLACE INTO interactive_quizzes (
                id, chat_id, user_id, quiz_type, topic, question, options_json,
                correct_option_id, explanation, history_json, is_completed
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                target_id, chat_id, user_id, quiz_type, topic, question,
                opts_json, int(correct_option_id), explanation, hist_json,
                1 if is_completed else 0
            )
        )
        await db.commit()
    return True


async def get_interactive_quiz(quiz_id: int, db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Получает интерактивный квиз по ID из interactive_quizzes."""
    async with get_db_connection(db_path) as db:
        async with db.execute(
            "SELECT * FROM interactive_quizzes WHERE id = ?", (int(quiz_id),)
        ) as cursor:
            row = await cursor.fetchone()
            if not row:
                return None
            d = dict(row)
            try:
                d["options"] = json.loads(d.get("options_json") or "[]")
            except Exception:
                d["options"] = []
            try:
                d["history"] = json.loads(d.get("history_json") or "{}")
            except Exception:
                d["history"] = {}
            d["is_completed"] = bool(d.get("is_completed", 0))
            return d


async def mark_interactive_quiz_completed(quiz_id: int, db_path: Optional[str] = None) -> bool:
    """Помечает интерактивный квиз как завершенный."""
    async with get_db_connection(db_path) as db:
        cursor = await db.execute(
            """
            UPDATE interactive_quizzes
            SET is_completed = 1,
                completed_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (int(quiz_id),)
        )
        await db.commit()
        return cursor.rowcount > 0


async def cleanup_stale_interactive_quizzes(
    max_pm_age_seconds: int = 7200,
    max_group_age_seconds: int = 86400,
    db_path: Optional[str] = None
) -> int:
    """Удаляет устаревшие интерактивные квизы."""
    async with get_db_connection(db_path) as db:
        cursor = await db.execute(
            """
            DELETE FROM interactive_quizzes
            WHERE (quiz_type = 'pm' AND (
                (is_completed = 1 AND (strftime('%s', 'now') - strftime('%s', COALESCE(completed_at, created_at)) > 600))
                OR (strftime('%s', 'now') - strftime('%s', created_at) > ?)
            ))
            OR (quiz_type != 'pm' AND (strftime('%s', 'now') - strftime('%s', created_at) > ?))
            """,
            (int(max_pm_age_seconds), int(max_group_age_seconds))
        )
        await db.commit()
        return cursor.rowcount


async def update_poll_aggregate_results(
    poll_id: int,
    total_voters: int,
    results_by_option: Dict[int, int],
    db_path: Optional[str] = None
) -> bool:
    """Обновляет суммарные результаты анонимного опроса из UpdateMessagePoll."""
    target_poll_id = int(poll_id)
    async with get_db_connection(db_path) as db:
        res_json = json.dumps(results_by_option, ensure_ascii=False)
        cursor = await db.execute(
            """
            UPDATE daily_polls
            SET total_voters = ?, results_json = ?
            WHERE id = ?
            """,
            (int(total_voters), res_json, target_poll_id)
        )
        await db.commit()
        return cursor.rowcount > 0


async def close_poll(poll_id: int, db_path: Optional[str] = None) -> bool:
    """
    Закрывает опрос, выставляя is_closed = 1 и closed_at = CURRENT_TIMESTAMP.
    Возвращает True, если опрос существовал и статус обновлён, иначе False.
    """
    async with get_db_connection(db_path) as db:
        cursor = await db.execute(
            """
            UPDATE daily_polls
            SET is_closed = 1,
                closed_at = COALESCE(closed_at, CURRENT_TIMESTAMP)
            WHERE id = ?
            """,
            (int(poll_id),),
        )
        await db.commit()
        return cursor.rowcount > 0


async def save_poll_resolution(poll_id: int, resolution_msg_id: int, db_path: Optional[str] = None) -> bool:
    """Фиксирует ID сообщения с глубоким EBM-разбором и закрывает опрос."""
    async with get_db_connection(db_path) as db:
        cursor = await db.execute(
            """
            UPDATE daily_polls
            SET resolution_msg_id = ?,
                is_closed = 1,
                closed_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (int(resolution_msg_id), int(poll_id)),
        )
        await db.commit()
        return cursor.rowcount > 0


async def get_active_polls(chat_id: int, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Получает список всех незакрытых (активных) опросов для указанного чата."""
    async with get_db_connection(db_path) as db:
        async with db.execute(
            """
            SELECT * FROM daily_polls
            WHERE chat_id = ? AND is_closed = 0
            ORDER BY created_at DESC
            """,
            (int(chat_id),),
        ) as cursor:
            rows = await cursor.fetchall()
            return [_format_poll_dict(row) for row in rows]


async def get_active_polls_today(chat_id: int, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Получает незакрытые опросы СТРОГО за сегодняшние сутки по МСК (максимум 1 опрос)."""
    async with get_db_connection(db_path) as db:
        async with db.execute(
            """
            SELECT * FROM daily_polls
            WHERE chat_id = ? 
              AND is_closed = 0
              AND resolution_msg_id IS NULL
              AND date(created_at, '+3 hours') = date('now', '+3 hours')
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (int(chat_id),),
        ) as cursor:
            rows = await cursor.fetchall()
            return [_format_poll_dict(row) for row in rows]


async def close_stale_polls_silently(chat_id: int, db_path: Optional[str] = None) -> int:
    """Молча закрывает в БД любые старые незакрытые опросы (до сегодняшних суток), не отправляя спам в чат."""
    async with get_db_connection(db_path) as db:
        cursor = await db.execute(
            """
            UPDATE daily_polls
            SET is_closed = 1,
                closed_at = COALESCE(closed_at, CURRENT_TIMESTAMP)
            WHERE chat_id = ?
              AND is_closed = 0
              AND date(created_at, '+3 hours') < date('now', '+3 hours')
            """,
            (int(chat_id),),
        )
        await db.commit()
        return cursor.rowcount


async def close_all_active_polls_silently(chat_id: int, db_path: Optional[str] = None) -> int:
    """Молча закрывает в БД абсолютно все незакрытые опросы (и прошлые, и текущие), предотвращая ночные спонтанные разборы."""
    async with get_db_connection(db_path) as db:
        cursor = await db.execute(
            """
            UPDATE daily_polls
            SET is_closed = 1,
                closed_at = COALESCE(closed_at, CURRENT_TIMESTAMP)
            WHERE chat_id = ?
              AND is_closed = 0
            """,
            (int(chat_id),),
        )
        await db.commit()
        return cursor.rowcount


async def has_poll_today(
    chat_id: int,
    slot: Optional[str] = None,
    db_path: Optional[str] = None
) -> bool:
    """
    Проверяет наличие опроса за сегодняшние календарные сутки по московскому времени (UTC+3).
    Поддерживает проверку временных слотов (09:00 и 15:00):
      - slot='morning': опрос опубликован до 12:00 МСК
      - slot='afternoon': опрос опубликован с 12:00 МСК
      - slot=None: проверка наличия любого опроса за сегодня
    """
    async with get_db_connection(db_path) as db:
        if slot == "morning":
            sql = """
                SELECT 1 FROM daily_polls 
                WHERE chat_id = ? 
                  AND date(created_at, '+3 hours') = date('now', '+3 hours')
                  AND time(created_at, '+3 hours') < '12:00:00'
                LIMIT 1
            """
        elif slot == "afternoon":
            sql = """
                SELECT 1 FROM daily_polls 
                WHERE chat_id = ? 
                  AND date(created_at, '+3 hours') = date('now', '+3 hours')
                  AND time(created_at, '+3 hours') >= '12:00:00'
                LIMIT 1
            """
        else:
            sql = """
                SELECT 1 FROM daily_polls 
                WHERE chat_id = ? 
                  AND date(created_at, '+3 hours') = date('now', '+3 hours')
                LIMIT 1
            """
        async with db.execute(sql, (int(chat_id),)) as cursor:
            row = await cursor.fetchone()
            return row is not None


async def has_poll_in_slot(chat_id: int, slot: str, db_path: Optional[str] = None) -> bool:
    """Проверяет наличие опубликованного опроса в конкретном временном слоте ('morning' / 'afternoon')."""
    return await has_poll_today(chat_id, slot=slot, db_path=db_path)


def normalize_poll_text(text: str) -> str:
    """Нормализует текст вопроса или темы: нижний регистр, замена ё->е, удаление пунктуации."""
    if not text:
        return ""
    import re
    t = text.lower().replace("ё", "е")
    t = re.sub(r"[^\w\s]", " ", t)
    return " ".join(t.split())


POLL_STOP_WORDS: Set[str] = {
    "какой", "какова", "какая", "какие", "каком", "какую", "каких", "какими",
    "тактика", "клинический", "клиническая", "клиническое", "клинических",
    "случай", "пациент", "пациента", "пациентки", "врач", "врача", "доктор",
    "доказательная", "оптимальная", "протокол", "протоколы", "зуб", "зуба",
    "зубе", "зубов", "при", "или", "для", "под", "над", "без", "после",
    "перед", "между", "через", "это", "как", "что", "чем", "где", "куда",
    "выбор", "выборе", "является", "наиболее", "первичная", "шаг", "шага"
}

CLINICAL_ANCHOR_CLUSTERS: List[Set[str]] = [
    {"торк", "имплант"},
    {"шнайдер", "перфорац"},
    {"шнайдер", "разрыв"},
    {"шнайдер", "синус"},
    {"отлом", "файл"},
    {"поломк", "файл"},
    {"отлом", "niti"},
    {"перфорац", "фуркац"},
    {"перфорац", "дна"},
    {"c factor", "стресс"},
    {"усадка", "c factor"},
    {"dme", "поднятие"},
    {"dme", "края"},
    {"dme", "поддеснев"},
    {"speedex", "силикон"},
    {"спидекс", "силикон"},
    {"ti base", "балансир"},
    {"ти бейс", "балансир"},
    {"ti base", "непосадк"},
    {"ти бейс", "непосадк"},
    {"внчс", "диск"},
    {"внчс", "мрт"},
    {"депрограмматор", "койс"},
    {"депрограмматор", "лючиа"},
    {"смазан", "слой"},
    {"феррул", "экструзи"},
    {"феррул", "удлинен"},
    {"токсичност", "артикаин"},
    {"токсичност", "last"},
    {"липидн", "интралипид"},
    {"mb2", "поиск"},
    {"резорцин", "формалин"},
    {"экссудат", "канал"},
    {"vrf", "перелом"},
    {"vrf", "трещин"},
    {"flare up", "обострен"},
    {"билдап", "моляр"}
]


def is_duplicate_poll(
    question: str,
    topic: str = "",
    recent_polls: Optional[List[Dict[str, Any]]] = None,
    threshold: float = 0.55
) -> Tuple[bool, Optional[str]]:
    """
    Проверяет, является ли вопрос дубликатом любого из недавних опросов (за последние 30-45 дней).
    Использует 4-уровневую дедупликацию:
    1. Точное совпадение нормализованного вопроса.
    2. Вхождение подстрок (substring match для вопросов >= 25 символов).
    3. Жаккар-коэффициент схожести токенов (без стоп-слов).
    4. Совпадение клинических семантических якорей (CLINICAL_ANCHOR_CLUSTERS).
    Возвращает (is_duplicate: bool, reason: Optional[str]).
    """
    if not recent_polls or not question:
        return False, None

    norm_q = normalize_poll_text(question)
    norm_top = normalize_poll_text(topic)
    words_q = {w for w in norm_q.split() if len(w) >= 3 and w not in POLL_STOP_WORDS}

    for item in recent_polls:
        prev_q = str(item.get("question") or "")
        prev_top = str(item.get("topic") or "")
        norm_prev_q = normalize_poll_text(prev_q)
        norm_prev_top = normalize_poll_text(prev_top)

        # 1. Точное совпадение нормализованного вопроса
        if norm_q == norm_prev_q:
            return True, f"Точное совпадение вопроса с опросом: '{prev_q[:80]}...'"

        # 2. Вхождение подстрок (для вопросов длинее 25 символов)
        if len(norm_q) >= 25 and len(norm_prev_q) >= 25:
            if norm_q in norm_prev_q or norm_prev_q in norm_q:
                return True, f"Прямое вхождение подстроки вопроса: '{prev_q[:80]}...'"

        # 3. Жаккар-коэффициент схожести токенов (без стоп-слов)
        words_prev = {w for w in norm_prev_q.split() if len(w) >= 3 and w not in POLL_STOP_WORDS}
        if words_q and words_prev:
            intersection = words_q & words_prev
            union = words_q | words_prev
            jaccard = len(intersection) / len(union)
            if jaccard >= threshold:
                return True, f"Сходство формулировки {int(jaccard*100)}% >= {int(threshold*100)}% с: '{prev_q[:80]}...'"

        # 4. Совпадение клинических семантических якорей
        full_cand = f"{norm_top} {norm_q}"
        full_prev = f"{norm_prev_top} {norm_prev_q}"

        import re

        def _term_in_text(t: str, txt: str) -> bool:
            pat = rf"(?<!\w){re.escape(t)}(?!\w)" if len(t) <= 3 else rf"(?<!\w){re.escape(t)}"
            if re.search(pat, txt):
                return True
            if t.endswith("й") and any(re.search(rf"(?<!\w){re.escape(t[:-1] + end)}", txt) for end in ("я", "ев", "ем", "е")):
                return True
            return False

        for cluster in CLINICAL_ANCHOR_CLUSTERS:
            cand_hits = sum(1 for term in cluster if _term_in_text(term, full_cand))
            prev_hits = sum(1 for term in cluster if _term_in_text(term, full_prev))
            if cand_hits == len(cluster) and prev_hits == len(cluster):
                return True, f"Совпадение клинического кластера {cluster} с недавним опросом: '{prev_q[:80]}...'"

    return False, None


async def get_recent_poll_topics(limit: int = 45, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Возвращает список недавних тем и вопросов опросов для исключения дублирования за 30-45 дней."""
    async with get_db_connection(db_path) as db:
        async with db.execute(
            """
            SELECT id, topic, poll_type, question, case_intro, created_at
            FROM daily_polls
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (int(limit),)
        ) as cursor:
            rows = await cursor.fetchall()
            return [
                {
                    "id": r["id"],
                    "topic": r["topic"],
                    "poll_type": r["poll_type"],
                    "question": r["question"],
                    "case_intro": r["case_intro"] if "case_intro" in r.keys() else None,
                    "created_at": str(r["created_at"])
                }
                for r in rows
            ]



async def get_user_quiz_stats(user_id: int, db_path: Optional[str] = None) -> Dict[str, Any]:
    """
    Возвращает расширенную статистику ответов врача на клинические квизы для профиля /profile:
    - total_answers: всего ответов в квизах
    - correct_answers: количество правильных ответов
    - incorrect_answers: количество неверных ответов
    - accuracy_percent: процент точности (0.0 - 100.0)
    - by_topic: детальная разбивка по клиническим темам (endo, ortho, surgery, therapy, materials, lifestyle)
    - total_votes: общее количество участий во всех опросах (включая regular и lifestyle)
    """
    target_user_id = int(user_id)
    async with get_db_connection(db_path) as db:
        query = """
            SELECT
                v.poll_id,
                v.selected_option,
                v.is_correct,
                COALESCE(p.topic, iq.topic, 'general') as topic,
                COALESCE(p.poll_type, iq.quiz_type, 'quiz') as poll_type
            FROM poll_votes v
            LEFT JOIN daily_polls p ON v.poll_id = p.id
            LEFT JOIN interactive_quizzes iq ON v.poll_id = iq.id
            WHERE v.user_id = ?
        """
        async with db.execute(query, (target_user_id,)) as cursor:
            rows = await cursor.fetchall()

        # Запрос уникальных календарных дат успешных решений квизов (МСК UTC+3) для подсчета стриков
        streak_query = """
            SELECT DISTINCT date(v.voted_at, '+3 hours') as vote_date
            FROM poll_votes v
            LEFT JOIN daily_polls p ON v.poll_id = p.id
            LEFT JOIN interactive_quizzes iq ON v.poll_id = iq.id
            WHERE v.user_id = ?
              AND v.is_correct IN (1, 1.0)
              AND (
                  p.poll_type = 'quiz'
                  OR iq.quiz_type IN ('quiz', 'pm')
              )
            ORDER BY vote_date DESC
        """
        async with db.execute(streak_query, (target_user_id,)) as cursor:
            date_rows = await cursor.fetchall()
            vote_dates = [r["vote_date"] for r in date_rows if r["vote_date"]]

    total_quiz_answers = 0
    correct_quiz_answers = 0
    total_all_votes = len(rows)
    topic_data: Dict[str, Dict[str, Any]] = {}

    for row in rows:
        poll_type = str(row["poll_type"] or "quiz").lower()
        is_correct = row["is_correct"]

        # Квизом считается опрос типа 'quiz' или 'pm' (персональный клинический квиз)
        if poll_type not in ("quiz", "pm"):
            continue

        total_quiz_answers += 1
        topic = str(row["topic"]) if row["topic"] else "general"

        if topic not in topic_data:
            topic_data[topic] = {"total": 0, "correct": 0, "accuracy_percent": 0.0}

        topic_data[topic]["total"] += 1

        if is_correct in (1, True):
            correct_quiz_answers += 1
            topic_data[topic]["correct"] += 1

    # Подсчёт точности по темам
    for topic, stats in topic_data.items():
        if stats["total"] > 0:
            stats["accuracy_percent"] = round((stats["correct"] / stats["total"]) * 100.0, 1)
        else:
            stats["accuracy_percent"] = 0.0

    # Общая точность врача
    if total_quiz_answers > 0:
        accuracy_percent = round((correct_quiz_answers / total_quiz_answers) * 100.0, 1)
    else:
        accuracy_percent = 0.0

    current_streak, max_streak = calculate_quiz_streaks(vote_dates)

    return {
        "user_id": target_user_id,
        "total_answers": total_quiz_answers,
        "correct_answers": correct_quiz_answers,
        "incorrect_answers": total_quiz_answers - correct_quiz_answers,
        "accuracy_percent": accuracy_percent,
        "by_topic": topic_data,
        # Clinical Quiz Streaks (дней подряд решения квизов)
        "current_streak": current_streak,
        "max_streak": max_streak,
        "streak_days": current_streak,
        "last_quiz_date": vote_dates[0] if vote_dates else None,
        # Синонимы и алиасы для максимального удобства вызывающего кода
        "total": total_quiz_answers,
        "correct": correct_quiz_answers,
        "accuracy": accuracy_percent,
        "topics": topic_data,
        "total_votes": total_all_votes,
    }


async def get_poll_summary_stats(poll_id: int, db_path: Optional[str] = None) -> Dict[str, Any]:
    """
    Возвращает сводную статистику по опросу:
    - сколько врачей проголосовало (total_votes)
    - количество правильных ответов (correct_votes)
    - процент правильных ответов (accuracy_percent)
    - распределение голосов по вариантам (votes_by_option)
    """
    target_poll_id = int(poll_id)

    async with get_db_connection(db_path) as db:
        # Информация об опросе
        async with db.execute(
            "SELECT * FROM daily_polls WHERE id = ?", (target_poll_id,)
        ) as cursor:
            poll_row = await cursor.fetchone()

        # Все голоса по опросу
        async with db.execute(
            "SELECT selected_option, is_correct FROM poll_votes WHERE poll_id = ?",
            (target_poll_id,),
        ) as cursor:
            votes = await cursor.fetchall()

    poll_meta = _format_poll_dict(poll_row) if poll_row else None

    total_votes = len(votes)
    correct_votes = sum(1 for v in votes if v["is_correct"] in (1, True))
    incorrect_votes = max(0, total_votes - correct_votes)

    votes_by_option: Dict[int, int] = {}
    for v in votes:
        opt = int(v["selected_option"])
        votes_by_option[opt] = votes_by_option.get(opt, 0) + 1

    # Fallback на анонимную агрегированную статистику Telegram
    if total_votes == 0 and poll_meta:
        raw_total = poll_meta.get("total_voters")
        try:
            agg_total = int(raw_total) if raw_total is not None and str(raw_total).strip().isdigit() else 0
        except (ValueError, TypeError):
            agg_total = 0
        agg_results = poll_meta.get("results_json")
        if agg_total > 0 and agg_results:
            try:
                raw_dict = json.loads(agg_results)
                votes_by_option = {int(k): int(v) for k, v in raw_dict.items()}
                total_votes = agg_total
                correct_opt = poll_meta.get("correct_option_id")
                if correct_opt is not None:
                    correct_votes = votes_by_option.get(int(correct_opt), 0)
                    incorrect_votes = max(0, total_votes - correct_votes)
            except Exception as parse_err:
                logger.warning("Failed to parse results_json for poll #%s: %s", target_poll_id, parse_err)

    accuracy_percent = 0.0
    if total_votes > 0:
        accuracy_percent = round((correct_votes / total_votes) * 100.0, 1)

    return {
        "poll_id": target_poll_id,
        "total_votes": total_votes,
        "correct_votes": correct_votes,
        "incorrect_votes": incorrect_votes,
        "accuracy_percent": accuracy_percent,
        "votes_by_option": votes_by_option,
        # Алиасы
        "total_voters": total_votes,
        "correct_percent": accuracy_percent,
        "is_closed": poll_meta["is_closed"] if poll_meta else False,
        "poll_type": poll_meta["poll_type"] if poll_meta else None,
        "topic": poll_meta["topic"] if poll_meta else None,
        "question": poll_meta["question"] if poll_meta else None,
    }


async def get_poll_votes(poll_id: int, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Возвращает список всех отдельных голосов по опросу."""
    async with get_db_connection(db_path) as db:
        async with db.execute(
            "SELECT * FROM poll_votes WHERE poll_id = ? ORDER BY voted_at ASC",
            (int(poll_id),),
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]


async def get_today_poll_template(db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """
    Возвращает данные сегодняшнего созданного опроса (из любого чата/топика),
    чтобы синхронизировать одинаковый опрос между тест-каналом и прод-чатом.
    """
    async with get_db_connection(db_path) as db:
        async with db.execute(
            """
            SELECT * FROM daily_polls
            WHERE date(created_at, '+3 hours') = date('now', '+3 hours')
            ORDER BY created_at DESC
            LIMIT 1
            """
        ) as cursor:
            row = await cursor.fetchone()
            return _format_poll_dict(row) if row else None

