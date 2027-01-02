# -*- coding: utf-8 -*-
"""
clinical_rescue.py — Демон спасения «повисших» клинических кейсов (Unanswered Clinical Rescue).

Решает проблему вакуума у стоматологического кресла:
Когда врач выкладывает клинический снимок или задает острый клинический вопрос в группу,
а коллеги заняты на приеме (0 ответов за 15–90 минут), бот деликатно подключается
с доказательным EBM-разбором и открытым вопросом для вовлечения коллег:
«👨‍⚕️ Коллеги сейчас на приёме у кресла, поэтому подключусь по вашему случаю: ...»

Инварианты безопасности:
1. База данных SQLite: фильтрация по таймстампу (15–90 мин назад), строго 0 ответов ботов и врачей.
2. Не вмешиваться в живую беседу (Activity Guard: если за последние 5 мин >2 сообщений — отложить).
3. Строгий кулдаун: не более 1 спасения в 30 минут, не более 4 в сутки на чат.
4. Защита от удаленных сообщений: автоматический фоллбек на отправку без reply_to.
5. Персистентность: таблица clinical_rescues сохраняет обработанные msg_id навсегда.
6. Album / Turn Deduplication: если бот или врачи ответили на любое сообщение автора в пределах 10 минут — серия считается отвеченной.
7. Ликвидация слепого спасения: неклинические изображения (скриншоты, мемы, интерфейсы) жестко фильтруются.
8. Escape Hatch: модель обязана вернуть NOT_CLINICAL_CASE при отсутствии стоматологического объекта.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import logging
import os
import re
import sqlite3
from typing import Any, Dict, List, Optional

_DENTAL_MODALITIES = frozenset({
    "PERIAPICAL_XRAY",
    "CBCT",
    "PANORAMIC_OPG",
    "CLINICAL_PHOTO",
})


def _extract_media_modality(description: Optional[str]) -> str:
    """Извлекает структурированную модальность из VisionDescription.metadata или VLM JSON."""
    if not description:
        return ""
    meta = getattr(description, "metadata", None)
    if isinstance(meta, dict) and meta.get("modality"):
        mod = str(meta["modality"]).strip().upper()
        if mod and mod != "UNKNOWN":
            return mod
    try:
        import vision
        parsed_meta = vision.extract_vision_metadata(str(description))
        if isinstance(parsed_meta, dict) and parsed_meta.get("modality"):
            mod = str(parsed_meta["modality"]).strip().upper()
            if mod and mod != "UNKNOWN":
                return mod
    except Exception as exc:
        logger.debug("Failed to extract structured vision modality in clinical_rescue: %s", exc)
    return ""


def _is_non_dental_modality(description: Optional[str]) -> bool:
    """Возвращает True строго при явном VLM JSON modality == NON_DENTAL."""
    return _extract_media_modality(description) == "NON_DENTAL"

try:
    from dental_vocab import has_dental_term
except Exception:
    _FALLBACK_DENTAL_RE = re.compile(r"(?i)(?:зуб|канал|рентген|\bкт\b|апекс)")

    def has_dental_term(t: str) -> bool:
        return bool(_FALLBACK_DENTAL_RE.search(t or ""))

logger = logging.getLogger("clinical_rescue")

# Маркеры клинического вопроса
QUESTION_MARKERS = [
    "подскажите", "как поступить", "какой протокол", "что делать",
    "кто сталкивался", "посоветуйте", "какой силер", "как пройти",
    "чем обработать", "как лучше", "поделитесь опытом", "что думаете",
    "мнения?", "ваше мнение", "как лечить", "что выбрать", "посоветуете",
    "какая тактика", "кто как делает", "в чем причина",
    "помогите", "прошу помощи", "нужен совет", "нужна помощь", "нужна подсказка",
    "как быть", "что предпринять", "взгляните", "посмотрите", "оцените",
    "клинический случай", "кейс",
    "не могу пройти", "не проходит", "не получается", "сомневаюсь", "сомнения"
]

CLINICAL_KEYWORDS = [
    "зуб", "канал", "снимок", "кт", "клкт", "апекс", "мв2", "mb2",
    "мта", "mta", "перфорац", "отлом", "облом", "поломк", "перелом", "сепарац", "штифт",
    "файл", "инструмент", "ирригац", "пульпит", "периодонтит", "билдап", "оверлей", "боль", "корень",
    "фуркац", "трещин", "резорбц", "гипохлорит", "naocl", "эдта", "edta", "коффердам",
    "биокерамик", "силер", "ступеньк", "некроз", "пародонт", "резорцин",
    "гутаперч", "гуттаперч", "феррул", "дентин", "эмаль", "анестези",
    "сломал", "сломан", "сломалась", "осложнен", "тактик",
    # Гнатология, ортопедия, фонетические пробы и съемное протезирование (Domain 5)
    "внол", "вфп", "vdo", "vdr", "сильверман", "паунд", "гизи", "прикус", "окклюзи",
    "протез", "съемн", "бюгель", "фонетич"
]

# Кулдауны и лимиты
RESCUE_COOLDOWN_SECONDS = 1800  # 30 минут между спасениями
MAX_RESCUES_PER_DAY = 4
CHECK_INTERVAL_SECONDS = 180    # проверка раз в 3 минуты
DEFAULT_RESCUE_MIN_AGE_MINUTES = 15
DEFAULT_RESCUE_MAX_AGE_MINUTES = 180
MAX_RESCUE_RETRIES = 2
RESCUE_RETRY_BACKOFF_MINUTES = 15

_PLACEHOLDER_MEDIA_DESCS = frozenset({
    "-", "None", "MEDIA_UNAVAILABLE", "[медиа — ошибка анализа]",
    "[Клинический снимок/рентген]", "[Клинический снимок/медиафайл]",
    "[Ожидается разбор изображения]",
})


def resolve_bot_id(bot_client=None) -> int:
    """Динамически извлекает numeric bot_id из bot_client, окружения или config."""
    # 1. Из bot_client (свойства me или id) — самый точный источник живого сеанса
    if bot_client:
        try:
            me = getattr(bot_client, "me", None)
            if me and getattr(me, "id", None):
                return int(me.id)
            cid = getattr(bot_client, "id", None)
            if cid and isinstance(cid, int) and cid > 0:
                return cid
        except Exception as exc:
            logger.debug("Failed to resolve bot_id from bot_client: %s", exc)

    # 2. Из переменных окружения (приоритет над кэшированным config)
    for env_var in ("TG_BOT_TOKEN", "BOT_TOKEN", "TELEGRAM_BOT_TOKEN"):
        token = os.getenv(env_var, "")
        if token and ":" in str(token):
            prefix = str(token).split(":")[0].strip()
            if prefix.isdigit() and int(prefix) > 0:
                return int(prefix)

    # 3. Из config.BOT_ID или config токенов
    try:
        import config
        cfg_bot_id = getattr(config, "BOT_ID", 0)
        if cfg_bot_id and int(cfg_bot_id) > 0:
            return int(cfg_bot_id)
        for attr in ("BOT_TOKEN", "TG_BOT_TOKEN", "TELEGRAM_BOT_TOKEN"):
            token = getattr(config, attr, None)
            if token and ":" in str(token):
                prefix = str(token).split(":")[0].strip()
                if prefix.isdigit() and int(prefix) > 0:
                    return int(prefix)
    except Exception as exc:
        logger.debug("Failed to resolve bot_id from config: %s", exc)

    return 0


def is_case_already_rescued(db_path: str, msg_id: int, chat_id: Optional[int] = None) -> bool:
    """Проверяет, помечен ли кейс уже в таблице clinical_rescues."""
    try:
        with _open_rescue_db(db_path, timeout=10.0) as conn:
            ensure_rescue_table(db_path, conn=conn)
            cursor = conn.cursor()
            cols = _get_table_columns(conn, "clinical_rescues")
            if "chat_id" in cols and chat_id is not None:
                cursor.execute("SELECT 1 FROM clinical_rescues WHERE msg_id = ? AND chat_id = ? LIMIT 1", (msg_id, chat_id))
            else:
                cursor.execute("SELECT 1 FROM clinical_rescues WHERE msg_id = ? LIMIT 1", (msg_id,))
            return cursor.fetchone() is not None
    except Exception as e:
        logger.debug("Error checking is_case_already_rescued: %s", e)
        return False


def ensure_rescue_table(db_path: str, conn=None):
    """Гарантирует схему clinical_rescues с составным PK (chat_id, msg_id), status, retry_count и next_retry_at."""
    def _create_on(c):
        cur = c.execute("PRAGMA table_info(clinical_rescues)")
        info_rows = cur.fetchall()
        if not info_rows:
            c.execute("""
                CREATE TABLE clinical_rescues (
                    msg_id INTEGER NOT NULL,
                    chat_id INTEGER NOT NULL DEFAULT 0,
                    rescued_at TEXT,
                    status TEXT NOT NULL DEFAULT 'rescued',
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    next_retry_at TEXT,
                    PRIMARY KEY (chat_id, msg_id)
                )
            """)
        else:
            cols = {row[1] for row in info_rows}
            pk_cols = [row[1] for row in sorted((r for r in info_rows if r[5] > 0), key=lambda r: r[5])]
            if pk_cols != ["chat_id", "msg_id"]:
                status_expr = "COALESCE(status, 'rescued')" if "status" in cols else "'rescued'"
                retry_expr = "COALESCE(retry_count, 0)" if "retry_count" in cols else "0"
                next_retry_expr = "next_retry_at" if "next_retry_at" in cols else "NULL"
                chat_expr = "COALESCE(chat_id, 0)" if "chat_id" in cols else "0"
                c.execute("DROP TABLE IF EXISTS clinical_rescues_new")
                c.execute("""
                    CREATE TABLE clinical_rescues_new (
                        msg_id INTEGER NOT NULL,
                        chat_id INTEGER NOT NULL DEFAULT 0,
                        rescued_at TEXT,
                        status TEXT NOT NULL DEFAULT 'rescued',
                        retry_count INTEGER NOT NULL DEFAULT 0,
                        next_retry_at TEXT,
                        PRIMARY KEY (chat_id, msg_id)
                    )
                """)
                c.execute(f"""
                    INSERT OR IGNORE INTO clinical_rescues_new (msg_id, chat_id, rescued_at, status, retry_count, next_retry_at)
                    SELECT msg_id, {chat_expr}, rescued_at, {status_expr}, {retry_expr}, {next_retry_expr}
                    FROM clinical_rescues
                """)
                c.execute("DROP TABLE clinical_rescues")
                c.execute("ALTER TABLE clinical_rescues_new RENAME TO clinical_rescues")
            else:
                if "status" not in cols:
                    c.execute("ALTER TABLE clinical_rescues ADD COLUMN status TEXT NOT NULL DEFAULT 'rescued'")
                if "retry_count" not in cols:
                    c.execute("ALTER TABLE clinical_rescues ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0")
                if "next_retry_at" not in cols:
                    c.execute("ALTER TABLE clinical_rescues ADD COLUMN next_retry_at TEXT")
        c.execute("CREATE INDEX IF NOT EXISTS idx_clinical_rescues_chat_date ON clinical_rescues(chat_id, rescued_at)")

    try:
        if conn is not None:
            _create_on(conn)
            return
        with _open_rescue_db(db_path, timeout=30.0) as own_conn:
            _create_on(own_conn)
            own_conn.commit()
    except Exception as e:
        logger.warning("Failed to ensure clinical_rescues table: %s", e)


def is_clinical_rescue_candidate(
    text: str,
    has_media: bool = False,
    media_description: Optional[str] = None
) -> bool:
    """Определяет, является ли сообщение клиническим кейсом / вопросом."""
    clean = (text or "").strip().lower()
    if clean.startswith("/") or clean.startswith("!"):
        return False

    desc_raw = (media_description or "").strip()
    media_modality = _extract_media_modality(media_description) if desc_raw else ""
    if media_modality == "NON_DENTAL":
        return False

    has_clin_text = has_dental_term(clean) or ("🦷" in (text or ""))
    has_clin_desc = (media_modality in _DENTAL_MODALITIES) or (has_dental_term(desc_raw.lower()) if desc_raw else False)

    if has_media:
        # Ликвидация слепого спасения:
        # 1. Если есть клинический текст (или эмодзи зуба 🦷) — допускается
        if has_clin_text:
            return True
        # 2. Если текста нет, но vision подтвердил снимок зубов/каналов — допускается
        if has_clin_desc:
            return True
        # 3. Если Vision ещё не готов, но есть явный маркер вопроса — допускаем предварительное отслеживание
        if not desc_raw and any(m in clean for m in QUESTION_MARKERS):
            return True
        # 4. Фото без клинического текста/вопроса и без клинического описания НЕЛЬЗЯ спасать вслепую!
        return False

    # Текстовое сообщение без медиа
    if len(clean) < 15:
        return False
    # Чистый текст без медиа ОБЯЗАН содержать вопросительный знак или явный маркер вопроса/просьбы о помощи.
    # Используем word-aware has_dental_term (через dental_vocab) вместо голого substring-поиска по CLINICAL_KEYWORDS,
    # чтобы 'кто', 'доктор', 'больше', 'выбор' не давали ложных срабатываний.
    has_q = ("?" in clean) or any(m in clean for m in QUESTION_MARKERS)
    return has_q and has_clin_text


@contextlib.contextmanager
def _open_rescue_db(db_path: str, timeout: float = 30.0):
    conn = sqlite3.connect(db_path, timeout=timeout)
    try:
        try:
            conn.execute("PRAGMA journal_mode = WAL")
        except sqlite3.OperationalError as wal_err:
            logger.debug("PRAGMA journal_mode=WAL skipped for %s: %s", db_path, wal_err)
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA cache_size = -4000")
        with conn:
            yield conn
    finally:
        conn.close()


def _get_table_columns(conn, table_name: str) -> set:
    """Возвращает множество имен колонок для указанной таблицы."""
    try:
        cursor = conn.cursor()
        cursor.execute(f"PRAGMA table_info({table_name})")
        return {row[1] for row in cursor.fetchall()}
    except Exception:
        return set()


def check_recent_chat_activity(db_path: str, chat_id: int, minutes: int = 5) -> int:
    """Считает число сообщений в чате за последние N минут (Activity Guard)."""
    try:
        with _open_rescue_db(db_path, timeout=30.0) as conn:
            cols = _get_table_columns(conn, "messages")
            date_col = "date" if "date" in cols else "timestamp"
            where_clauses = [f"{date_col} >= datetime('now', ?)"]
            params = [f"-{minutes} minutes"]
            if "chat_id" in cols:
                where_clauses.append("chat_id = ?")
                params.append(chat_id)
            cursor = conn.cursor()
            cursor.execute(f"SELECT COUNT(*) FROM messages WHERE {' AND '.join(where_clauses)}", tuple(params))
            row = cursor.fetchone()
            return row[0] if row else 0
    except Exception as e:
        logger.debug("Error checking recent chat activity: %s", e)
        return 0


def find_unanswered_clinical_candidates(
    db_path: str,
    chat_id: int,
    bot_id: int = 0,
    min_age_minutes: Optional[int] = None,
    max_age_minutes: Optional[int] = None
) -> List[Dict[str, Any]]:
    """
    Находит в SQLite сообщения с клиническими вопросами/снимками,
    оставшиеся без единого ответа коллег и бота.
    """
    if min_age_minutes is None:
        try:
            import config
            min_age_minutes = int(getattr(config, "CLINICAL_RESCUE_MIN_AGE_MINUTES", DEFAULT_RESCUE_MIN_AGE_MINUTES))
        except Exception:
            min_age_minutes = DEFAULT_RESCUE_MIN_AGE_MINUTES
    if max_age_minutes is None:
        try:
            import config
            max_age_minutes = int(getattr(config, "CLINICAL_RESCUE_MAX_AGE_MINUTES", DEFAULT_RESCUE_MAX_AGE_MINUTES))
        except Exception:
            max_age_minutes = DEFAULT_RESCUE_MAX_AGE_MINUTES
    ensure_rescue_table(db_path)
    candidates = []
    try:
        with _open_rescue_db(db_path, timeout=30.0) as conn:
            conn.execute("PRAGMA cache_size = -4000")
            conn.row_factory = sqlite3.Row
            cols = _get_table_columns(conn, "messages")
            bot_cols = _get_table_columns(conn, "bot_sent_messages")

            id_col = "msg_id" if "msg_id" in cols else "id"
            date_col = "date" if "date" in cols else "timestamp"
            text_col = "text" if "text" in cols else "message"
            media_desc_col = "m.media_description" if "media_description" in cols else "NULL as media_description"

            root_cond = (
                f"(m.reply_to_msg_id IS NULL OR m.reply_to_msg_id = m.reply_to_top_id OR m.reply_to_msg_id = 1 OR m.reply_to_msg_id = m.{id_col})"
                if "reply_to_top_id" in cols
                else f"(m.reply_to_msg_id IS NULL OR m.reply_to_msg_id = 1 OR m.reply_to_msg_id = m.{id_col})"
            )
            active_cr_cond = (
                "(COALESCE(cr.status, 'rescued') IN ('rescued', 'suppressed') "
                "OR (cr.status = 'retry_wait' AND datetime(cr.next_retry_at) > datetime('now')))"
            )
            active_cr_peer_cond = (
                "(COALESCE(cr_peer.status, 'rescued') IN ('rescued', 'suppressed') "
                "OR (cr_peer.status = 'retry_wait' AND datetime(cr_peer.next_retry_at) > datetime('now')))"
            )
            safe_chat_id = int(chat_id or 0)
            where_clauses = [
                f"m.{date_col} >= datetime('now', ?)",
                f"m.{date_col} <= datetime('now', ?)",
                "m.sender_id != ?",
                root_cond,
                f"NOT EXISTS (SELECT 1 FROM messages r WHERE r.reply_to_msg_id = m.{id_col} AND r.sender_id != m.sender_id)",
                f"NOT EXISTS (SELECT 1 FROM clinical_rescues cr WHERE cr.chat_id = ? AND cr.msg_id = m.{id_col} AND {active_cr_cond})"
            ]
            params: List[Any] = [
                f"-{max_age_minutes} minutes",
                f"-{min_age_minutes} minutes",
                bot_id,
                safe_chat_id,
            ]

            if "chat_id" in cols:
                where_clauses.insert(0, "m.chat_id = ?")
                params.insert(0, chat_id)

            chat_match = "AND m_other.chat_id = m.chat_id" if "chat_id" in cols else ""
            peer_chat_match = "AND m_peer.chat_id = m.chat_id" if "chat_id" in cols else ""
            bot_has_chat = "chat_id" in bot_cols
            bot_chat_sub = " WHERE chat_id = ?" if bot_has_chat else ""
            bot_sent_match = f"OR r_other.{id_col} IN (SELECT msg_id FROM bot_sent_messages{bot_chat_sub})" if "msg_id" in bot_cols else ""

            # Дедупликация альбомов и серий (Turn/Album Deduplication):
            # Если бот или врачи ответили на ДРУГОЕ сообщение того же автора в пределах 10 минут — кейс отвечен!
            where_clauses.append(f"""NOT EXISTS (
                SELECT 1 FROM messages m_other
                JOIN messages r_other ON r_other.reply_to_msg_id = m_other.{id_col}
                WHERE m_other.sender_id = m.sender_id
                  {chat_match}
                  AND (r_other.sender_id != m.sender_id OR (r_other.sender_id = ? AND r_other.sender_id > 0) {bot_sent_match})
                  AND m_other.{date_col} >= datetime(m.{date_col}, '-10 minutes')
                  AND m_other.{date_col} <= datetime(m.{date_col}, '+10 minutes')
            )""")
            params.append(bot_id)
            if "msg_id" in bot_cols and bot_has_chat:
                params.append(chat_id)

            # Если любой пир того же автора в пределах 45 сек уже помечен в clinical_rescues (в этом же чате):
            where_clauses.append(f"""NOT EXISTS (
                SELECT 1 FROM messages m_peer
                JOIN clinical_rescues cr_peer ON cr_peer.chat_id = ? AND cr_peer.msg_id = m_peer.{id_col}
                WHERE m_peer.sender_id = m.sender_id
                  {peer_chat_match}
                  AND {active_cr_peer_cond}
                  AND m_peer.{date_col} >= datetime(m.{date_col}, '-45 seconds')
                  AND m_peer.{date_col} <= datetime(m.{date_col}, '+45 seconds')
            )""")
            params.append(safe_chat_id)

            # Если в bot_sent_messages есть reply_to_msg_id (старая схема / тесты)
            if "reply_to_msg_id" in bot_cols:
                reply_chat_cond = " AND chat_id = ?" if bot_has_chat else ""
                b_other_chat_cond = " AND b_other.chat_id = ?" if bot_has_chat else ""
                where_clauses.append(f"m.{id_col} NOT IN (SELECT reply_to_msg_id FROM bot_sent_messages WHERE reply_to_msg_id IS NOT NULL{reply_chat_cond})")
                if bot_has_chat:
                    params.append(chat_id)
                where_clauses.append(f"""NOT EXISTS (
                    SELECT 1 FROM messages m_other
                    JOIN bot_sent_messages b_other ON b_other.reply_to_msg_id = m_other.{id_col}{b_other_chat_cond}
                    WHERE m_other.sender_id = m.sender_id
                      {chat_match}
                      AND m_other.{date_col} >= datetime(m.{date_col}, '-10 minutes')
                      AND m_other.{date_col} <= datetime(m.{date_col}, '+10 minutes')
                )""")
                if bot_has_chat:
                    params.append(chat_id)

            query = f"""
                SELECT m.{id_col} as target_msg_id, m.sender_id, m.sender_name, m.{text_col} as msg_text, m.{date_col} as msg_date, m.has_media, {media_desc_col}
                FROM messages m
                WHERE {' AND '.join(where_clauses)}
                ORDER BY m.{id_col} ASC
            """
            cursor = conn.cursor()
            cursor.execute(query, tuple(params))
            rows = cursor.fetchall()
            raw_candidates = []
            for r in rows:
                raw_text = r["msg_text"] or ""
                has_media = bool(r["has_media"])
                cand_desc = r["media_description"] if "media_description" in r.keys() else None
                if is_clinical_rescue_candidate(raw_text, has_media, media_description=cand_desc):
                    target_id = r["target_msg_id"]
                    raw_candidates.append({
                        "id": target_id,
                        "msg_id": target_id,
                        "chat_id": chat_id,
                        "sender_id": r["sender_id"],
                        "sender_name": r["sender_name"] or "Коллега",
                        "message": raw_text,
                        "text": raw_text,
                        "timestamp": r["msg_date"],
                        "date": r["msg_date"],
                        "has_media": has_media,
                        "media_description": cand_desc
                    })

            # Проверка author group cooldown: не спасать автора, если бот недавно отвечал ему
            try:
                import assistant
                author_cd_fn = getattr(assistant, "is_author_group_cooldown_active", None)
            except Exception:
                author_cd_fn = None

            filtered_by_cd = []
            for c in raw_candidates:
                s_id = c.get("sender_id")
                if author_cd_fn and s_id and author_cd_fn(s_id):
                    logger.debug("Skipping candidate msg_id=%s: author %s group cooldown active", c["msg_id"], s_id)
                    continue
                filtered_by_cd.append(c)

            # Внутрицикловая группировка серии/альбома от одного автора в интервале 10 минут
            grouped_candidates = []
            for c in filtered_by_cd:
                s_id = c["sender_id"]
                raw_dt = c["timestamp"]
                c_dt = None
                try:
                    c_dt = datetime.datetime.fromisoformat(str(raw_dt).replace("Z", "+00:00"))
                except Exception as exc:
                    logger.debug("Failed to parse raw_dt %r in rescue album grouping: %s", raw_dt, exc)
                matched_group = None
                if c_dt:
                    for gc in grouped_candidates:
                        if gc["sender_id"] == s_id:
                            g_dt = None
                            try:
                                g_dt = datetime.datetime.fromisoformat(str(gc["timestamp"]).replace("Z", "+00:00"))
                            except Exception as exc:
                                logger.debug("Failed to parse gc timestamp %r in rescue album grouping: %s", gc.get("timestamp"), exc)
                            if g_dt and abs((c_dt - g_dt).total_seconds()) <= 600:
                                matched_group = gc
                                break
                if matched_group is not None:
                    matched_group.setdefault("album_peer_ids", []).append(c["msg_id"])
                    if c.get("text"):
                        if not matched_group.get("text"):
                            matched_group["text"] = c["text"]
                            matched_group["message"] = c["message"]
                        elif c["text"].strip() not in matched_group["text"]:
                            merged_txt = f"{matched_group['text']}\n[Уточнение/дополнение автора]: {c['text'].strip()}"
                            matched_group["text"] = merged_txt
                            matched_group["message"] = merged_txt
                else:
                    c.setdefault("album_peer_ids", [])
                    grouped_candidates.append(c)
            candidates = grouped_candidates

            # Подтягиваем текстовые уточнения/поправки того же автора (без '?' и self-reply),
            # которые не попали в raw_candidates, но уточняют кейс (напр. «Ошибся, это 3.6, не 3.7»).
            if candidates:
                f_chat_filter = "AND chat_id = ?" if "chat_id" in cols else ""
                for gc in candidates:
                    s_id = gc.get("sender_id")
                    gc_ts = gc.get("timestamp")
                    if s_id is None or not gc_ts:
                        continue
                    known_ids = {gc["msg_id"]} | set(gc.get("album_peer_ids") or [])
                    reply_placeholders = ",".join("?" for _ in known_ids)
                    f_params: List[Any] = [s_id]
                    if "chat_id" in cols:
                        f_params.append(chat_id)
                    f_params.extend(sorted(known_ids))
                    f_params.extend([str(gc_ts), str(gc_ts)])
                    f_query = f"""
                        SELECT {id_col} as f_msg_id, {text_col} as f_text
                        FROM messages
                        WHERE sender_id = ?
                          {f_chat_filter}
                          AND (
                              reply_to_msg_id IN ({reply_placeholders})
                              OR (
                                  reply_to_msg_id IS NULL
                                  AND {date_col} >= datetime(?)
                                  AND {date_col} <= datetime(?, '+10 minutes')
                              )
                          )
                          AND {text_col} IS NOT NULL
                          AND TRIM({text_col}) != ''
                        ORDER BY {date_col} ASC, {id_col} ASC
                    """
                    try:
                        cursor.execute(f_query, tuple(f_params))
                        for fr in cursor.fetchall():
                            f_id = fr["f_msg_id"]
                            f_txt = (fr["f_text"] or "").strip()
                            if f_id in known_ids or not f_txt or f_txt.startswith(("/", "!")):
                                continue
                            known_ids.add(f_id)
                            gc.setdefault("album_peer_ids", []).append(f_id)
                            if not gc.get("text"):
                                gc["text"] = f_txt
                                gc["message"] = f_txt
                            elif f_txt not in gc["text"]:
                                merged_txt = f"{gc['text']}\n[Уточнение/дополнение автора]: {f_txt}"
                                gc["text"] = merged_txt
                                gc["message"] = merged_txt
                    except Exception as fu_err:
                        logger.debug("Failed to fetch same-author followups for msg_id=%s: %s", gc.get("msg_id"), fu_err)
    except Exception as e:
        logger.error("Error querying unanswered clinical candidates: %s", e)
    return candidates


def mark_case_and_album_rescued(
    db_path: str,
    msg_id: int,
    chat_id: int,
    sender_id: Optional[int] = None,
    timestamp: Optional[str] = None,
    status: str = "rescued",
):
    """
    Помечает кейс и все сообщения того же автора в пределах 10 минут (альбом/серию)
    в таблице clinical_rescues со статусом 'rescued' или 'suppressed'.
    """
    safe_status = status if status in ("rescued", "suppressed") else "rescued"
    safe_chat_id = int(chat_id or 0)
    try:
        with _open_rescue_db(db_path, timeout=30.0) as conn:
            ensure_rescue_table(db_path, conn=conn)
            now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            conn.execute("""
                INSERT OR REPLACE INTO clinical_rescues (msg_id, chat_id, rescued_at, status, retry_count, next_retry_at)
                VALUES (?, ?, ?, ?, 0, NULL)
            """, (msg_id, safe_chat_id, now_iso, safe_status))

            if sender_id and timestamp:
                cols = _get_table_columns(conn, "messages")
                id_col = "msg_id" if "msg_id" in cols else "id"
                date_col = "date" if "date" in cols else "timestamp"
                chat_filter = "AND chat_id = ?" if "chat_id" in cols else ""
                params: List[Any] = [sender_id, str(timestamp), str(timestamp)]
                if "chat_id" in cols:
                    params.append(chat_id)

                query = f"""
                    SELECT {id_col} FROM messages
                    WHERE sender_id = ?
                      AND {date_col} >= datetime(?, '-10 minutes')
                      AND {date_col} <= datetime(?, '+10 minutes')
                      {chat_filter}
                """
                cur = conn.cursor()
                cur.execute(query, tuple(params))
                for (a_id,) in cur.fetchall():
                    if a_id and a_id != msg_id:
                        conn.execute("""
                            INSERT OR REPLACE INTO clinical_rescues (msg_id, chat_id, rescued_at, status, retry_count, next_retry_at)
                            VALUES (?, ?, ?, ?, 0, NULL)
                        """, (a_id, safe_chat_id, now_iso, safe_status))
            conn.commit()
    except Exception as e:
        logger.warning("Failed to mark case %s (and album) as %s: %s", msg_id, safe_status, e)


def record_rescue_retry(
    db_path: str,
    msg_id: int,
    chat_id: int,
    sender_id: Optional[int] = None,
    timestamp: Optional[str] = None,
    max_retries: int = MAX_RESCUE_RETRIES,
    backoff_minutes: int = RESCUE_RETRY_BACKOFF_MINUTES,
) -> str:
    """
    Ограниченный retry/backoff после отклонения валидатором (без бесконечного 3-мин шторма).
    После max_retries переводит кейс в status='suppressed' (не сжигая дневной лимит).
    """
    safe_chat_id = int(chat_id or 0)
    try:
        with _open_rescue_db(db_path, timeout=30.0) as conn:
            ensure_rescue_table(db_path, conn=conn)
            cur = conn.cursor()
            cur.execute(
                "SELECT COALESCE(retry_count, 0) FROM clinical_rescues WHERE chat_id = ? AND msg_id = ?",
                (safe_chat_id, msg_id),
            )
            row = cur.fetchone()
            new_count = (int(row[0]) if row else 0) + 1
            now_utc = datetime.datetime.now(datetime.timezone.utc)
            now_iso = now_utc.strftime("%Y-%m-%d %H:%M:%S")
            if new_count >= max_retries:
                new_status = "suppressed"
                next_retry_iso = None
            else:
                new_status = "retry_wait"
                next_retry_iso = (now_utc + datetime.timedelta(minutes=backoff_minutes)).strftime("%Y-%m-%d %H:%M:%S")
            conn.execute("""
                INSERT OR REPLACE INTO clinical_rescues (msg_id, chat_id, rescued_at, status, retry_count, next_retry_at)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (msg_id, safe_chat_id, now_iso, new_status, new_count, next_retry_iso))
            conn.commit()
            return new_status
    except Exception as e:
        logger.warning("Failed to record rescue retry for msg_id=%s: %s", msg_id, e)
        return "error"


def mark_case_rescued(
    db_path: str,
    msg_id: int,
    chat_id: int,
    sender_id: Optional[int] = None,
    timestamp: Optional[str] = None,
    status: str = "rescued",
):
    """Помечает сообщение как спасенное или подавленное в БД."""
    mark_case_and_album_rescued(
        db_path, msg_id, chat_id, sender_id=sender_id, timestamp=timestamp, status=status
    )


def get_rescues_count_24h(db_path: str, chat_id: int) -> int:
    """Возвращает число реальных спасений (status='rescued') за последние 24 часа."""
    try:
        with _open_rescue_db(db_path, timeout=30.0) as conn:
            ensure_rescue_table(db_path, conn=conn)
            cursor = conn.cursor()
            cursor.execute("""
                SELECT COUNT(*) FROM clinical_rescues
                WHERE chat_id = ?
                  AND datetime(rescued_at) >= datetime('now', '-24 hours')
                  AND COALESCE(status, 'rescued') = 'rescued'
            """, (chat_id,))
            row = cursor.fetchone()
            return row[0] if row else 0
    except Exception as e:
        logger.debug("Error getting 24h rescue count: %s", e)
        return 0


# Локальный трекер последнего времени спасения: chat_id -> datetime
_LAST_RESCUE_TIME: Dict[int, datetime.datetime] = {}


async def generate_clinical_rescue_text(candidate: Dict[str, Any], db_path: str, bot_client=None) -> Optional[str]:
    """Генерирует высококачественный доказательный ответ через LLM."""
    doctor_name = candidate.get("sender_name") or "Коллега"
    question_text = (candidate.get("message") or "").strip()
    has_media = candidate.get("has_media", False)
    msg_id = candidate.get("id")

    # Подтягиваем описание снимка и изображения по всем кадрам альбома (msg_id + album_peer_ids)
    # Безусловно отфильтровываем плейсхолдеры вроде «[медиа — ошибка анализа]».
    raw_cand_d = str(candidate.get("media_description") or "").strip()
    clean_d = "" if raw_cand_d in _PLACEHOLDER_MEDIA_DESCS else raw_cand_d
    all_media_ids: List[int] = []
    for mid in [msg_id] + list(candidate.get("album_peer_ids") or []):
        if mid and mid not in all_media_ids:
            all_media_ids.append(mid)
    multimodal_image_urls = []
    if has_media:
        if not clean_d and all_media_ids:
            try:
                import database
                placeholders = ",".join("?" for _ in all_media_ids)
                rows = await database.query_db_async(
                    f"SELECT media_description FROM messages WHERE msg_id IN ({placeholders})",
                    tuple(all_media_ids),
                )
                descs: List[str] = []
                for row in (rows or []):
                    cand_desc = str(row[0] or "").strip() if row else ""
                    if cand_desc and cand_desc not in _PLACEHOLDER_MEDIA_DESCS and cand_desc not in descs:
                        descs.append(cand_desc)
                if descs:
                    clean_d = "\n".join(descs)
            except Exception as e:
                logger.debug("Failed to fetch media_description in clinical_rescue: %s", e)

        try:
            import media_tools
            missing_ids: List[int] = []
            for mid in all_media_ids:
                cached_url = media_tools.get_cached_image_data_url(mid)
                if cached_url:
                    multimodal_image_urls.append(cached_url)
                else:
                    missing_ids.append(mid)
            if bot_client and missing_ids and len(multimodal_image_urls) < 4:
                chat_id = candidate.get("chat_id")
                fetched_urls = await asyncio.wait_for(
                    media_tools.extract_multimodal_images_async(
                        bot_client, chat_id, missing_ids, max_images=max(1, 4 - len(multimodal_image_urls))
                    ),
                    timeout=60.0,
                )
                if fetched_urls:
                    multimodal_image_urls.extend(fetched_urls)
        except Exception as img_err:
            logger.debug("Failed to extract multimodal images in clinical_rescue: %s", img_err)

    has_text = bool(question_text)
    has_desc = bool(clean_d)
    has_imgs = bool(multimodal_image_urls)

    # Защита от спама на пустые сообщения без медиа и без описания
    if not has_text and not has_desc and not has_imgs:
        logger.warning("Clinical rescue aborted for msg_id=%s: no text, no vision description, and no images.", msg_id)
        return None

    # Проверка модальности: приоритет VLM JSON modality, для legacy-прозы — Decisions API (noul)
    clean_d_mod = _extract_media_modality(clean_d) if clean_d else ""
    if clean_d:
        try:
            from question_lifeline import _is_non_dental_media_async
            is_non_dental = await _is_non_dental_media_async(clean_d)
        except Exception as dec_err:
            logger.debug("Non-dental async check unavailable in clinical_rescue: %s", dec_err)
            is_non_dental = clean_d_mod == "NON_DENTAL"
        if is_non_dental:
            logger.info("🛑 Media description classified non-dental for msg_id=%s ('%s'). Suppressing rescue forever.",
                        msg_id, str(clean_d)[:100])
            await asyncio.to_thread(
                mark_case_and_album_rescued,
                db_path,
                msg_id,
                candidate.get("chat_id"),
                candidate.get("sender_id"),
                candidate.get("timestamp") or candidate.get("date"),
                "suppressed",
            )
            return None

    if not has_text and not has_imgs and clean_d and clean_d_mod not in _DENTAL_MODALITIES and not has_dental_term(str(clean_d)):
        logger.info("🛑 Media description has no dental modality/terms for msg_id=%s. Suppressing rescue forever.",
                    msg_id)
        await asyncio.to_thread(
            mark_case_and_album_rescued,
            db_path,
            msg_id,
            candidate.get("chat_id"),
            candidate.get("sender_id"),
            candidate.get("timestamp") or candidate.get("date"),
            "suppressed",
        )
        return None

    is_endo = "endo" in db_path.lower()
    specialty = "врач стоматолог-эндодонтист у кресла" if is_endo else "врач-стоматолог у кресла"
    chat_title = "EndoChat" if is_endo else "StomChat"
    standards = "биологической и клинической логике" if is_endo else "клиническим протоколам Стоматологической Ассоциации (СтАР), биологической и клинической логике"

    anatomy_guard = ""
    try:
        import clinical_anatomy_guard
        anatomy_guard = (clinical_anatomy_guard.get_anatomy_guard_prompt() or "").strip()
    except Exception as exc:
        logger.debug("anatomy_guard unavailable in clinical_rescue: %s", exc)
    anatomy_block = f"\n{anatomy_guard}\n" if anatomy_guard else ""

    if has_text:
        desc_part = f"\n[Описание рентгеновского снимка/фото: {clean_d}]" if has_desc else ""
        case_block = f"Доктор {doctor_name} прислал клинический случай:\n\"{question_text}\"{desc_part}"
    else:
        desc_part = f"\n[Клинико-рентгенологическое описание снимка: {clean_d}]" if has_desc else ""
        case_block = (
            f"Доктор {doctor_name} прислал клинический снимок/рентгенограмму без сопроводительного текста.{desc_part}\n"
            "Твоя задача — провести самостоятельный экспертный клинический разбор видимой картины на изображении. "
            "Определи зуб (FDI), анатомию, состояние каналов/периодонта/коронки, качество обтурации/прилегания или патологические очаги. "
            "Дай конкретное экспертное заключение и доказательный протокол действий. "
            "КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО писать «текст кейса не дошёл, сообщение пустое», выкатывать анкеты с требованием анамнеза или выдавать шаблонные лекции!"
        )

    prompt = (
        f"Ты — практикующий {specialty} в закрытом профессиональном чате врачей {chat_title}.\n"
        f"{case_block}\n\n"
        "ОБЯЗАТЕЛЬНЫЙ ФИЛЬТР БЕЗОПАСНОСТИ (ESCAPE HATCH):\n"
        "Если на переданном снимке или в тексте НЕТ клинической стоматологической картины "
        "(отсутствуют зубы, зубные ряды, корневые каналы, челюсти, костная ткань, стоматологические рентгенограммы КЛКТ/ОПТГ/прицельные снимки), "
        "а изображен скриншот интерфейса, экрана смартфона, приложения, сайта, бота, программы, меню, текст переписки, мем, документ, лицо человека или бытовая фотография — "
        "ты ОБЯЗАН ответить РОВНО ОДНИМ МАРКЕРОМ:\n"
        "NOT_CLINICAL_CASE\n"
        "КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО выдумывать клинические диагнозы, зубы по FDI, писать «Зуб по FDI: отсутствует» или предлагать протоколы лечения для не-стоматологических изображений!\n\n"
        f"Дай конкретный, краткий, высокоточный доказательный разбор по {standards}.\n"
        f"{anatomy_block}\n"
        "СКРЫТАЯ САМОПРОВЕРКА ДО ОТВЕТА (не выводить вслух):\n"
        "1) Сверь челюсть/FDI/сторону пациента и допустимые каналы (на нижней челюсти нет MB2/нёбного; на верхней нет язычного).\n"
        "2) Сверь качество кадра (муар/блики/пересъёмка — не выдумывай мм и очаги) и отсутствие противоречий тексту/уточнениям автора.\n\n"
        "СТРОГИЕ ПРАВИЛА ОФОРМЛЕНИЯ:\n"
        "1. Начни ответ сразу по существу с клинического вердикта: анатомия, зуб FDI, патология (никаких шаблонных преамбул «Доктор, по вашему снимку», никаких эмодзи вроде 👨‍⚕️).\n"
        "   КАТЕГОРИЧЕСКИЙ ЗАПРЕТ ЗЕРКАЛИРОВАНИЯ И ПЕРЕСКАЗА (ZERO MIRRORING & DEEP SYNTHESIS): запрещено пересказывать текст кейса/вопроса автора с другого ракурса («Вы описываете...», «Итак, в случае...»). Давай НОВЫЙ ВДУМЧИВЫЙ СИНТЕЗ от первопричин: скрытые риски, не упомянутые автором развилки и точный пошаговый алгоритм действий.\n"
        "2. Дай конкретную тактику (диагностика, протоколы, размеры файлов/инструментов, ирриганты, материалы, риски) живым языком практикующего коллеги без официоза (можно на «ты» или на «вы», держи один регистр) — короткие фразы (до 20–22 слов), активные глаголы, естественные переходы, без сухого протокольного отчёта.\n"
        "3. Форматирование СТРОГО в чистом HTML (<b>, <i>, <code>), не больше 3–5 акцентов <b> на весь ответ. НИКАКОГО сырого Markdown (никаких ** или ##)!\n"
        "4. КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО использовать эмодзи и задавать дежурные псевдо-вовлекающие вопросы в конце ответа.\n"
        "5. Если к посту прикреплен снимок или дано его описание, детально проанализируй анатомию, периапикальное состояние и обтурацию. Никогда не говори, что снимки не видны, если они переданы.\n"
        "6. ЗАПРЕТ ПРЕПАРАТОВ БЕЗ ДОКАЗАТЕЛЬНОЙ БАЗЫ (СОЛКОСЕРИЛ, АКТОВЕГИН): КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО рекомендовать Солкосерил (дентальную пасту/мазь/желе) и Актовегин! У препаратов нет доказанной клинической эффективности (EBM); производство и поставки Солкосерила прекращены с перебоями, а часть лекарственных форм и регистраций отменена (не заявляй о тотальном мировом отзыве всех форм в 2020 г.). При декубитальных язвах, афтах, травмах и ожогах слизистой (в т.ч. гипохлоритом NaOCl) назначай ТОЛЬКО современные доступные доказательные средства: Асепта бальзам адгезивный, Холисал гель, Винилин (бальзам Шостаковского), Афтофикс. Запрещено химическое прижигание спиртом/перекисью/марганцовкой.\n"
        "7. Практическая логика (без сухих шаблонных подзаголовков): сначала прямой вывод и конкретные материалы/инструменты, затем главный нюанс выполнения у кресла и короткая рабочая альтернатива.\n"
    )

    try:
        import blocking_tools
        status_ctx = {
            "kind": "clinical_rescue",
            "thinking_level": "HIGH",
            "chat_id": candidate.get("chat_id"),
            "trigger": "clinical_rescue",
            "image_urls": multimodal_image_urls if multimodal_image_urls else None,
            "media_description": clean_d if clean_d else None,
            "has_media": bool(has_media or multimodal_image_urls or clean_d),
        }
        resp, err = await blocking_tools.generate_gemini_text_async(prompt, status_ctx, timeout=140.0)
        raw_text = getattr(resp, "text", "") or ""
        if raw_text and raw_text.strip():
            clean_resp = raw_text.strip()
            # Проверка escape hatch маркера от модели
            if "NOT_CLINICAL_CASE" in clean_resp.upper():
                logger.info("🛑 Model identified non-clinical case (NOT_CLINICAL_CASE) for msg_id=%s. Suppressing rescue forever.", msg_id)
                await asyncio.to_thread(
                    mark_case_and_album_rescued,
                    db_path,
                    msg_id,
                    candidate.get("chat_id"),
                    candidate.get("sender_id"),
                    candidate.get("timestamp") or candidate.get("date"),
                    "suppressed",
                )
                return None

            # Дополнительный валидатор от шаблонных галлюцинаций только если VLM не подтвердил стомат. модальность.
            # НЕ ловим подстроку «зуб отсутствует» (нормальная клиническая проза об адентии/удалённом зубе).
            lower_resp = clean_resp.lower()
            if (
                not has_text
                and clean_d_mod not in _DENTAL_MODALITIES
                and ("зуб по fdi: отсутствует" in lower_resp or "зуб по fdi: не визуализируется" in lower_resp)
            ):
                logger.warning("🛑 Model generated absent-tooth template hallucination on unverified non-text media for msg_id=%s. Suppressing rescue forever.", msg_id)
                await asyncio.to_thread(
                    mark_case_and_album_rescued,
                    db_path,
                    msg_id,
                    candidate.get("chat_id"),
                    candidate.get("sender_id"),
                    candidate.get("timestamp") or candidate.get("date"),
                    "suppressed",
                )
                return None

            # Токсические практики и ятрогения (детерминированная блокировка + рецензент)
            from assistant import (
                _has_toxic_practice,
                sanitize_clinical_pm_output,
                clean_html_formatting,
                check_response_quality,
                detect_turn_language,
            )
            if _has_toxic_practice(clean_resp):
                logger.error("🛑 Clinical rescue generated toxic practice taboo for msg_id=%s. Suppressing rescue forever.", msg_id)
                await asyncio.to_thread(
                    mark_case_and_album_rescued,
                    db_path,
                    msg_id,
                    candidate.get("chat_id"),
                    candidate.get("sender_id"),
                    candidate.get("timestamp") or candidate.get("date"),
                    "suppressed",
                )
                return None
            # Очистка от случайных Markdown-тегов
            if clean_resp.startswith("```html"):
                clean_resp = clean_resp[7:]
            if clean_resp.startswith("```"):
                clean_resp = clean_resp[3:]
            if clean_resp.endswith("```"):
                clean_resp = clean_resp[:-3]
            clean_resp = clean_html_formatting(clean_resp)
            clean_resp = sanitize_clinical_pm_output(clean_resp)
            if not clean_resp:
                await asyncio.to_thread(
                    record_rescue_retry,
                    db_path,
                    msg_id,
                    candidate.get("chat_id"),
                    candidate.get("sender_id"),
                    candidate.get("timestamp") or candidate.get("date"),
                )
                return None
            target_lang = detect_turn_language(
                question_text,
                recent_user_turns=[clean_d] if has_desc else None,
            )
            val_ctx = [f"Врач: {question_text}" if has_text else "[Клинический снимок без подписи]"]
            if has_desc:
                val_ctx.append(f"[Прикреплен снимок / данные визуализации: {clean_d[:4000]}]")
            rescue_reference = str(candidate.get("reference") or "").strip()
            r_ok, r_reason = await check_response_quality(
                val_ctx,
                clean_resp,
                invited=False,
                reference=rescue_reference,
                target_lang=target_lang,
            )
            if not r_ok:
                retry_state = await asyncio.to_thread(
                    record_rescue_retry,
                    db_path,
                    msg_id,
                    candidate.get("chat_id"),
                    candidate.get("sender_id"),
                    candidate.get("timestamp") or candidate.get("date"),
                )
                logger.warning(
                    "🛑 Clinical rescue rejected by validator msg_id=%s (state=%s): %s",
                    msg_id, retry_state, r_reason,
                )
                return None
            return clean_resp.strip()
    except Exception as exc:
        logger.error("Error generating clinical rescue response: %s", exc)

    return None


def _record_bot_sent_rescue_sync(
    db_path: str,
    chat_id: int,
    msg_id: int,
    sent_id: Optional[int],
    rescue_text: str,
) -> None:
    """Синхронно записывает отправленный rescue в таблицу bot_sent_messages (для исполнения в thread pool)."""
    with _open_rescue_db(db_path, timeout=30.0) as conn:
        bot_cols = _get_table_columns(conn, "bot_sent_messages")
        if "reply_to_msg_id" in bot_cols and "sent_at" in bot_cols:
            now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            conn.execute("""
                INSERT INTO bot_sent_messages (chat_id, reply_to_msg_id, message, sent_at)
                VALUES (?, ?, ?, ?)
            """, (chat_id, msg_id, rescue_text[:500], now_iso))
        elif sent_id:
            conn.execute("""
                INSERT OR REPLACE INTO bot_sent_messages (msg_id, chat_id)
                VALUES (?, ?)
            """, (sent_id, chat_id))
        conn.commit()


async def execute_rescue_for_candidate(
    bot_client,
    candidate: Dict[str, Any],
    db_path: str
) -> bool:
    """Выполняет генерацию, безопасную доставку и регистрацию спасения."""
    chat_id = candidate["chat_id"]
    msg_id = candidate["id"]

    logger.info("🚑 Начат процесс Clinical Rescue для msg_id=%s (автор: %s) в chat_id=%s",
                msg_id, candidate.get("sender_name"), chat_id)

    rescue_text = await generate_clinical_rescue_text(candidate, db_path, bot_client=bot_client)
    if not rescue_text:
        logger.warning("Empty rescue text generated for msg_id=%s (rejected or suppressed)", msg_id)
        return False

    # Безопасная отправка через tg_safety с защитой от удаленного сообщения (Ghost Reply) и таймаутом
    import tg_safety
    sent_msg = None
    out = await tg_safety.send_message(
        bot_client,
        chat_id,
        rescue_text,
        reply_to=msg_id,
        parse_mode="html",
        timeout=30.0,
        op="send_message:clinical_rescue",
    )
    if out.ok:
        sent_msg = out.value
    elif out.flooded:
        logger.warning("FloodWait aborted rescue send for msg_id=%s: %s", msg_id, out.error)
        return False
    else:
        logger.warning("Reply_to failed for rescue msg_id=%s: %s. Retrying directly without reply_to.",
                       msg_id, out.error)
        out_direct = await tg_safety.send_message(
            bot_client,
            chat_id,
            rescue_text,
            parse_mode="html",
            timeout=30.0,
            op="send_message:clinical_rescue_direct",
        )
        if out_direct.ok:
            sent_msg = out_direct.value
        else:
            logger.error("Failed direct rescue send for msg_id=%s: %s", msg_id, out_direct.error)
            return False

    # Записываем в базу спасение сообщения и всей связанной серии автора
    sent_id = getattr(sent_msg, "id", None)
    await asyncio.to_thread(
        mark_case_and_album_rescued,
        db_path,
        msg_id,
        chat_id,
        candidate.get("sender_id"),
        candidate.get("timestamp") or candidate.get("date")
    )
    _LAST_RESCUE_TIME[chat_id] = datetime.datetime.now(datetime.timezone.utc)

    # Регистрируем все ID альбома в REPLIED_MSG_IDS и обновляем author cooldown
    try:
        import assistant
        all_rescued_ids = [msg_id] + candidate.get("album_peer_ids", [])
        for r_id in all_rescued_ids:
            assistant.REPLIED_MSG_IDS[r_id] = True
        cand_sender = candidate.get("sender_id")
        if cand_sender:
            assistant.record_author_group_reply(cand_sender)
    except Exception as assist_err:
        logger.debug("Failed to update assistant state from rescue: %s", assist_err)

    # Сохраняем в bot_sent_messages (строго в thread pool, без блокировки event loop)
    try:
        await asyncio.to_thread(
            _record_bot_sent_rescue_sync,
            db_path,
            chat_id,
            msg_id,
            sent_id,
            rescue_text,
        )
    except Exception as log_err:
        logger.warning("Failed to log bot_sent_messages for rescue %s: %s", msg_id, log_err)

    logger.info("✅ Успешно доставлен Clinical Rescue для msg_id=%s (sent_id=%s)", msg_id, sent_id)
    return True


async def run_clinical_rescue_cycle(bot_client, db_path: str, chat_id: int, bot_id: int = 0) -> int:
    """
    Один цикл проверки и спасения.
    Возвращает число спасенных кейсов (0 или 1).
    """
    import config
    if getattr(config, "SUMMON_ONLY_GROUP_MODE", False) or not getattr(config, "ENABLE_CLINICAL_RESCUE", False):
        logger.debug("Clinical rescue is disabled by SUMMON_ONLY_GROUP_MODE/ENABLE_CLINICAL_RESCUE.")
        return 0

    now = datetime.datetime.now(datetime.timezone.utc)
    last_rescue = _LAST_RESCUE_TIME.get(chat_id)
    if last_rescue and (now - last_rescue).total_seconds() < RESCUE_COOLDOWN_SECONDS:
        logger.debug("Clinical Rescue: Cooldown active (%d sec left)",
                     int(RESCUE_COOLDOWN_SECONDS - (now - last_rescue).total_seconds()))
        return 0

    daily_count = await asyncio.to_thread(get_rescues_count_24h, db_path, chat_id)
    if daily_count >= MAX_RESCUES_PER_DAY:
        logger.debug("Clinical Rescue: Daily ceiling reached (%d/%d)", daily_count, MAX_RESCUES_PER_DAY)
        return 0

    # Activity Guard: проверяем живую активность в чате за 5 минут
    recent_activity = await asyncio.to_thread(check_recent_chat_activity, db_path, chat_id, 5)
    if recent_activity >= 3:
        logger.info("⏳ Clinical Rescue Activity Guard: в чате идет беседа (%d сообщ за 5 мин). Откладываем rescue.",
                    recent_activity)
        return 0

    effective_bot_id = bot_id or resolve_bot_id(bot_client)
    min_age = DEFAULT_RESCUE_MIN_AGE_MINUTES
    max_age = DEFAULT_RESCUE_MAX_AGE_MINUTES
    try:
        import config
        min_age = int(getattr(config, "CLINICAL_RESCUE_MIN_AGE_MINUTES", DEFAULT_RESCUE_MIN_AGE_MINUTES))
        max_age = int(getattr(config, "CLINICAL_RESCUE_MAX_AGE_MINUTES", DEFAULT_RESCUE_MAX_AGE_MINUTES))
    except Exception:
        pass
    candidates = await asyncio.to_thread(
        find_unanswered_clinical_candidates,
        db_path,
        chat_id,
        bot_id=effective_bot_id,
        min_age_minutes=min_age,
        max_age_minutes=max_age
    )
    if not candidates:
        return 0

    # Берем старейший кандидат
    target = candidates[0]
    success = await execute_rescue_for_candidate(bot_client, target, db_path)
    return 1 if success else 0


async def clinical_rescue_daemon(
    bot_client,
    db_path: Optional[str] = None,
    chat_id: Optional[int] = None,
    check_interval_sec: int = CHECK_INTERVAL_SECONDS
):
    """
    Фоновый демон спасения неотвеченных кейсов.
    Работает в цикле на протяжении всей жизни бота.
    """
    import config
    active_db = db_path or getattr(config, "DB_PATH", "stomat_bot.db")
    active_chat = chat_id or getattr(config, "SOURCE_CHAT_ID", None)
    bot_id = resolve_bot_id(bot_client)

    if not active_chat:
        logger.warning("Clinical Rescue Daemon: SOURCE_CHAT_ID is not configured. Exiting daemon.")
        return

    logger.info("🚑 Clinical Rescue Daemon запущен (chat=%s, bot_id=%s, interval=%ds)", active_chat, bot_id, check_interval_sec)

    while True:
        try:
            if getattr(config, "SUMMON_ONLY_GROUP_MODE", False) or not getattr(config, "ENABLE_CLINICAL_RESCUE", False):
                logger.debug("Clinical rescue is disabled by SUMMON_ONLY_GROUP_MODE/ENABLE_CLINICAL_RESCUE.")
                await asyncio.sleep(check_interval_sec)
                continue

            if bot_id == 0:
                bot_id = resolve_bot_id(bot_client)
                if bot_id == 0 and bot_client:
                    try:
                        me = await asyncio.wait_for(bot_client.get_me(), timeout=10.0)
                        if me and getattr(me, "id", None):
                            bot_id = int(me.id)
                    except Exception as exc:
                        logger.debug("Failed to get_me() for bot_id in daemon: %s", exc)
            await run_clinical_rescue_cycle(bot_client, active_db, active_chat, bot_id=bot_id)
        except asyncio.CancelledError:
            logger.info("Clinical Rescue Daemon stopped.")
            break
        except Exception as e:
            logger.exception("Unexpected error in Clinical Rescue Daemon: %s", e)

        await asyncio.sleep(check_interval_sec)
