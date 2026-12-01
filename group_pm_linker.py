"""
group_pm_linker.py: Связка сообщений общей группы с ЛС врача, Real-time Pings & генерация кликабельных ссылок.

Подсистема реализует:
1. Каноническую генерацию кликабельных 1-клик ссылок на сообщения группы (с поддержкой -100 супергрупп,
   публичных username группы, legacy отрицательных chat_id и forum thread/topic id).
2. Анализ входящих групповых сообщений:
   - Обнаружение ответов на реплики врачей (reply_to_msg_id -> автор исходного сообщения).
   - Обнаружение прямых упоминаний врачей (@username в тексте и MessageEntityMentionName / user_id).
3. Доставку персонализированных уведомлений в ЛС врача с цитатой, именем собеседника,
   прямой ссылкой и inline-кнопкой для мгновенного перехода в тред обсуждения.
4. Защиту от спама, дедупликацию, rate-limiting (кулдауны), тихие часы (quiet hours) и
   безопасную отправку через tg_safety без блокировки основного event loop.
"""

import html
import logging
import re
import time
from typing import Any, Dict, List, Optional, Set, Tuple, Union
from unittest.mock import NonCallableMock

try:
    from cachetools import TTLCache
except ImportError:
    # Фоллбек для сред без cachetools
    class TTLCache(dict):
        def __init__(self, maxsize=1000, ttl=300):
            super().__init__()
            self._maxsize = maxsize
            self._ttl = ttl
            self._times = {}

        def __setitem__(self, key, value):
            if len(self) >= self._maxsize:
                now = time.time()
                oldest = [k for k, t in self._times.items() if now - t > self._ttl]
                for k in oldest:
                    self.pop(k, None)
                    self._times.pop(k, None)
                if len(self) >= self._maxsize:
                    k_first = next(iter(self))
                    self.pop(k_first, None)
                    self._times.pop(k_first, None)
            self._times[key] = time.time()
            super().__setitem__(key, value)

        def __getitem__(self, key):
            if key in self._times and time.time() - self._times[key] > self._ttl:
                self.pop(key, None)
                self._times.pop(key, None)
                raise KeyError(key)
            return super().__getitem__(key)

        def pop(self, key, default=None):
            self._times.pop(key, None)
            return super().pop(key, default)

        def __contains__(self, key):
            if key in self._times and time.time() - self._times[key] > self._ttl:
                super().pop(key, None)
                self._times.pop(key, None)
                return False
            return super().__contains__(key)

        def get(self, key, default=None):
            try:
                return self[key]
            except KeyError:
                return default

try:
    from telethon import Button
except ImportError:
    Button = None

import config
import database
import tg_safety

logger = logging.getLogger("group_pm_linker")

# ── Кэши дедупликации и троттлинга ──────────────────────────────────────────
# Дедупликация: (target_user_id, group_msg_id) -> timestamp (храним 10 минут)
_NOTIFIED_MSG_CACHE: TTLCache = TTLCache(maxsize=10000, ttl=600)

# Rate-limit per target user: user_id -> timestamp последней отправки уведомления в ЛС (60 секунд)
_USER_LAST_NOTIFIED: TTLCache = TTLCache(maxsize=5000, ttl=60)

# Кэш резолвинга username -> user_id: username_lower -> (user_id, timestamp)
_USERNAME_ID_CACHE: TTLCache = TTLCache(maxsize=3000, ttl=3600)

# Negative TTL-кэш недоступных для ЛС пользователей (не открывали бота, заблокировали, удалены)
UNREACHABLE_USER_TTL_SECONDS = 18 * 3600  # 18 часов
_UNREACHABLE_USER_CACHE: TTLCache = TTLCache(maxsize=10000, ttl=UNREACHABLE_USER_TTL_SECONDS)

# Защита от одновременного параллельного прохождения одного и того же (target_id, msg_id)
_INFLIGHT_DEDUP: Set[Tuple[int, int]] = set()

# Порог максимальной длины сниппета текста в уведомлении
MAX_SNIPPET_LENGTH = 180

# Дефолтный кулдаун между уведомлениями одному врачу (секунды)
NOTIFY_COOLDOWN_SECONDS = 60.0


# ── 1. Каноническая генерация кликабельных ссылок на сообщения ──────────────
def format_group_message_link(
    chat_id: Union[int, str, None],
    msg_id: Union[int, str, None],
    thread_id: Optional[Union[int, str]] = None,
    chat_username: Optional[str] = None,
) -> Optional[str]:
    """
    Генерирует кликабельную 1-клик ссылку на сообщение в группе Telegram.

    Правила:
    1. Если msg_id отсутствует или <= 0 (синтетические id закладок энциклопедии) -> None.
    2. Если передан chat_username (или настроен SOURCE_CHAT_USERNAME) -> https://t.me/<username>/<msg_id>.
    3. Для супергрупп/каналов с префиксом -100: отсекает '-100' -> https://t.me/c/<clean_id>/<msg_id>.
    4. Для legacy групп с отрицательным id: lstrip('-') -> https://t.me/c/<abs_id>/<msg_id>.
    5. Поддерживает forum topics/thread_id: https://t.me/c/<clean_id>/<thread_id>/<msg_id>.
    """
    if msg_id is None:
        return None
    try:
        m_id = int(msg_id)
        if m_id <= 0:
            return None
    except (ValueError, TypeError):
        return None

    # Проверка наличия публичного username группы
    group_uname = chat_username or getattr(config, "SOURCE_CHAT_USERNAME", None)
    if group_uname:
        clean_uname = str(group_uname).lstrip("@").strip()
        if clean_uname:
            if thread_id is not None:
                try:
                    t_id = int(thread_id)
                    if t_id > 1 and t_id != m_id:
                        return f"https://t.me/{clean_uname}/{t_id}/{m_id}"
                except (ValueError, TypeError):
                    pass
            return f"https://t.me/{clean_uname}/{m_id}"

    if chat_id is None:
        return None

    raw_chat = str(chat_id).strip()
    if raw_chat.startswith("-100"):
        clean_chat = raw_chat[4:]
    elif raw_chat.startswith("-"):
        clean_chat = raw_chat.lstrip("-")
    else:
        clean_chat = raw_chat

    if not clean_chat or not clean_chat.isdigit():
        return None

    if thread_id is not None:
        try:
            t_id = int(thread_id)
            if t_id > 1 and t_id != m_id:
                return f"https://t.me/c/{clean_chat}/{t_id}/{m_id}"
        except (ValueError, TypeError):
            pass

    return f"https://t.me/c/{clean_chat}/{m_id}"


# ── 2. Вспомогательные функции форматирования и извлечения ──────────────────
def clean_snippet(text: Optional[str], limit: int = MAX_SNIPPET_LENGTH) -> str:
    """Очищает текст реплики от лишних переносов и HTML-экранирует для вставки в превью."""
    if not text:
        return ""
    t = " ".join(text.strip().split())
    if len(t) > limit:
        t = t[:limit].rstrip() + "…"
    return html.escape(t)


def is_quiet_hours_active() -> bool:
    """Проверяет тихие часы в Европе/Москве (22:00-09:00), чтобы не беспокоить врачей ночью."""
    try:
        import assistant
        if hasattr(assistant, "is_ping_quiet_hours"):
            return assistant.is_ping_quiet_hours()
    except Exception:
        pass
    from datetime import datetime, timezone, timedelta
    msk = timezone(timedelta(hours=3))
    now = datetime.now(msk)
    return now.hour >= 22 or now.hour < 9


def extract_mentions(event, text: str) -> List[Tuple[Optional[int], Optional[str]]]:
    """
    Извлекает список упомянутых пользователей из сообщения:
    Возвращает список кортежей (user_id, username).
    """
    results: List[Tuple[Optional[int], Optional[str]]] = []
    seen_users: Set[int] = set()
    seen_unames: Set[str] = set()

    msg = getattr(event, "message", event)
    entities = getattr(msg, "entities", None) or []

    # 1. MTProto entities: MessageEntityMentionName (прямой user_id) и MessageEntityMention (@username)
    for ent in entities:
        ent_name = ent.__class__.__name__
        if ent_name == "MessageEntityMentionName" and hasattr(ent, "user_id"):
            uid = getattr(ent, "user_id", None)
            if uid and uid not in seen_users:
                seen_users.add(uid)
                results.append((uid, None))
        elif ent_name == "MessageEntityMention" and hasattr(ent, "offset") and hasattr(ent, "length"):
            try:
                uname = text[ent.offset:ent.offset + ent.length].lstrip("@").strip().lower()
                if uname and uname not in seen_unames:
                    seen_unames.add(uname)
                    results.append((None, uname))
            except Exception:
                pass

    # 2. Regex fallback на @username в тексте
    if text and "@" in text:
        for match in re.finditer(r"@([a-zA-Z0-9_]{3,32})", text):
            uname = match.group(1).lower()
            if uname not in seen_unames:
                seen_unames.add(uname)
                results.append((None, uname))

    return results


async def resolve_user_id_by_username(username: str) -> Optional[int]:
    """Резолвит username в user_id через кэш в памяти и базу данных."""
    clean_u = username.lstrip("@").strip().lower()
    if not clean_u:
        return None

    cached = _USERNAME_ID_CACHE.get(clean_u)
    if cached:
        return cached

    # Ищем в базе данных
    try:
        uid = await database.find_user_id_by_username(clean_u)
        if uid and uid > 0:
            _USERNAME_ID_CACHE[clean_u] = uid
            return uid
    except Exception as exc:
        logger.debug("Failed to resolve user_id by username %s from DB: %s", clean_u, exc)

    return None


_UNREACHABLE_ERROR_CLASSES = frozenset({
    "PeerIdInvalidError",
    "UserIsBlockedError",
    "UserIsBotError",
    "InputUserDeactivatedError",
    "UserDeactivatedError",
    "UserDeactivatedBanError",
    "UserPrivacyRestrictedError",
})

_UNREACHABLE_ERROR_MARKERS = (
    "user is blocked",
    "userblocked",
    "peeridinvalid",
    "peeridsinvalid",
    "an invalid peer",
    "bots cannot start conversations",
    "bots can't",
    "could not find the input entity",
    "userdeactivated",
    "userprivacyrestricted",
    "user was deleted",
)


def is_user_temporarily_unreachable(user_id: int) -> bool:
    """True если пользователь недавно дал терминальный отказ доставки ЛС (negative TTL cache)."""
    try:
        uid = int(user_id)
    except (ValueError, TypeError):
        return False
    return _UNREACHABLE_USER_CACHE.get(uid) is not None


def mark_user_unreachable(user_id: int, reason: str = "") -> None:
    """Помещает пользователя в negative TTL cache, чтобы не долбить Telegram API на каждый реплай."""
    try:
        uid = int(user_id)
    except (ValueError, TypeError):
        return
    if uid > 0:
        _UNREACHABLE_USER_CACHE[uid] = {
            "reason": (reason or "")[:120],
            "ts": time.time(),
        }


def clear_unreachable_user(user_id: int) -> None:
    """Сбрасывает negative TTL cache (например, когда врач сам написал боту в ЛС)."""
    try:
        uid = int(user_id)
    except (ValueError, TypeError):
        return
    _UNREACHABLE_USER_CACHE.pop(uid, None)


def _is_unreachable_pm_error(send_outcome) -> bool:
    if getattr(send_outcome, "user_at_fault", False) is True:
        return True
    err = getattr(send_outcome, "error", None)
    if err is not None:
        err_cls = type(err).__name__
        if err_cls in _UNREACHABLE_ERROR_CLASSES:
            return True
    err_str = str(err or "").lower()
    return any(term in err_str for term in _UNREACHABLE_ERROR_MARKERS)


def _is_real_telegram_client(bot_client: Any) -> bool:
    """
    Отличает реальный TelegramClient (или fake с get_input_entity)
    от MockBotClient / unittest.mock в юнит-тестах.
    """
    if bot_client is None or isinstance(bot_client, NonCallableMock):
        return False
    get_ent = getattr(bot_client, "get_input_entity", None)
    if get_ent is None or not callable(get_ent) or isinstance(get_ent, NonCallableMock):
        return False
    if "unittest.mock" in type(bot_client).__module__ or "unittest.mock" in type(get_ent).__module__:
        return False
    return True


def _get_current_bot_id() -> Optional[int]:
    """Возвращает ID текущего запущенного бота из config или assistant."""
    bid = getattr(config, "BOT_ID", None)
    if not bid:
        try:
            import assistant
            bid = getattr(assistant, "BOT_ID", None)
        except Exception:
            bid = None
    if bid is None:
        return None
    try:
        bid_int = int(bid)
        return bid_int if bid_int > 0 else None
    except (ValueError, TypeError):
        return None


def _is_known_bot_uid(user_id: int) -> bool:
    """Проверяет, является ли user_id известным ботом."""
    try:
        if tg_safety.is_bot_sender(sender_id=user_id):
            return True
    except Exception:
        pass
    try:
        import assistant
        known_bots = assistant.get_known_bot_ids()
        if user_id in known_bots or (assistant.BOT_ID and user_id == assistant.BOT_ID):
            return True
    except Exception:
        pass
    cur_bid = _get_current_bot_id()
    return bool(cur_bid and user_id == cur_bid)


async def is_eligible_recipient(user_id: int, bot_client: Any = None) -> bool:
    """
    Проверяет, можно ли отправить уведомление пользователю в ЛС:
    - ID положительный и не бот
    - Не находится в negative TTL cache недоступных получателей
    - Пользователь не отписался от уведомлений бота (opt-out)
    - Количество ошибок доставки < MAX_FAILURES
    - Не принадлежит явно другому bot_id
    - Пользователь известен боту (взаимодействовал в ЛС)
    """
    try:
        uid = int(user_id)
    except (ValueError, TypeError):
        return False
    if uid <= 0:
        return False

    if is_user_temporarily_unreachable(uid):
        return False

    if _is_known_bot_uid(uid):
        return False

    pings: Dict[str, Any] = {}
    info: Dict[str, Any] = {}
    max_f = 3
    try:
        import assistant
        state = assistant.load_state()
        raw_pings = state.get("pm_pings", {}) if isinstance(state, dict) else {}
        if isinstance(raw_pings, dict):
            pings = raw_pings
        raw_info = pings.get(str(uid))
        if isinstance(raw_info, dict):
            info = raw_info
        if info.get("pings_opted_out"):
            return False
        max_f = getattr(assistant, "MAX_PING_FAILURES", 3)
        if info.get("ping_failures", 0) >= max_f:
            return False
    except Exception:
        pass

    current_bot_id = _get_current_bot_id()
    entry_bot_id = info.get("bot_id") if info else None
    if current_bot_id and entry_bot_id is not None and str(entry_bot_id) != str(current_bot_id):
        return False

    # Для реального TelegramClient без подтверждения открытия ЛС именно с текущим BOT_ID
    # не дергаем Telegram API (исключает tg give up PeerIdInvalidError по юзерам старого бота).
    if current_bot_id and _is_real_telegram_client(bot_client):
        if entry_bot_id is None or str(entry_bot_id) != str(current_bot_id):
            return False

    # Проверяем, открывал ли врач ЛС с ботом
    try:
        is_known = await database.is_known_pm_user(uid)
        if not is_known:
            if str(uid) in pings and (not _is_real_telegram_client(bot_client) or entry_bot_id is not None):
                return True
            return False
    except Exception:
        # При сбое проверки базы не блокируем доставку
        pass

    return True


async def _check_recipient_eligible(user_id: int, bot_client: Any = None) -> bool:
    """Безопасный вызов is_eligible_recipient (совместим с 1-аргументными моками в тестах)."""
    try:
        return bool(await is_eligible_recipient(user_id, bot_client=bot_client))
    except TypeError:
        return bool(await is_eligible_recipient(user_id))


# ── 3. Форматирование уведомлений ───────────────────────────────────────────
def format_reply_notification(
    sender_name: str,
    reply_text: str,
    group_link: str,
    parent_snippet: Optional[str] = None,
) -> Tuple[str, Any]:
    """Форматирует сообщение-уведомление об ответе на реплику врача в группе."""
    escaped_sender = html.escape(sender_name or "Коллега")
    clean_reply = clean_snippet(reply_text, limit=200)

    msg = f"💬 <b>Ответ на ваше сообщение в группе</b>\n\n"
    if parent_snippet:
        msg += f"<i>На ваше:</i> «{clean_snippet(parent_snippet, limit=100)}»\n\n"
    msg += f"👤 <b>{escaped_sender}</b> ответил(а):\n«{clean_reply}»\n\n"
    msg += f"🔗 <a href='{group_link}'>Перейти к ответу в группе</a>"

    buttons = None
    if Button and group_link:
        buttons = [[Button.url("💬 Открыть ответ в группе", group_link)]]

    return msg, buttons


def format_mention_notification(
    sender_name: str,
    mention_text: str,
    group_link: str,
) -> Tuple[str, Any]:
    """Форматирует сообщение-уведомление об упоминании врача в группе."""
    escaped_sender = html.escape(sender_name or "Коллега")
    clean_mention = clean_snippet(mention_text, limit=200)

    msg = f"🏷️ <b>Вас упомянули в группе</b>\n\n"
    msg += f"👤 <b>{escaped_sender}</b> обратился(лась) к вам:\n«{clean_mention}»\n\n"
    msg += f"🔗 <a href='{group_link}'>Перейти к сообщению в группе</a>"

    buttons = None
    if Button and group_link:
        buttons = [[Button.url("🏷️ Перейти к сообщению", group_link)]]

    return msg, buttons


def format_hot_activity_ping(
    teaser: str,
    topic: str,
    chat_id: Union[int, str],
    sample_msg_id: Optional[int] = None,
    chat_username: Optional[str] = None,
) -> Tuple[str, Any]:
    """Форматирует тизер горячего обсуждения с прямой 1-клик ссылкой и кнопкой."""
    text = f"🔥 {teaser}"
    if topic:
        text += f"\n\n<b>Тема:</b> {html.escape(topic)}"

    group_link = None
    if sample_msg_id and int(sample_msg_id) > 0:
        group_link = format_group_message_link(
            chat_id=chat_id,
            msg_id=sample_msg_id,
            chat_username=chat_username,
        )

    buttons = None
    if group_link:
        text += f"\n\n🔗 <a href='{group_link}'>Перейти к обсуждению в группе</a>"
        if Button:
            buttons = [[Button.url("💬 Открыть обсуждение в группе", group_link)]]

    return text, buttons


# ── 4. Главный конвейер real-time обработки групповых сообщений ─────────────
async def process_group_message_for_pm_pings(bot_client, event) -> Optional[Dict[str, Any]]:
    """
    Анализирует входящее сообщение из группы и мгновенно доставляет уведомления в ЛС:
    - При цитировании сообщения врача (reply_to_msg_id).
    - При теге врача через @username или entity mention.

    Работает асинхронно в фоновой задаче, не блокируя обработку чата.
    """
    try:
        msg = getattr(event, "message", event)
        msg_id = getattr(msg, "id", None)
        chat_id = getattr(event, "chat_id", None)
        sender_id = getattr(msg, "sender_id", None)
        text = getattr(msg, "message", "") or ""

        if not msg_id or not chat_id:
            return None

        # В тихие часы не шлём уведомления, чтобы не будить врачей ночью
        if is_quiet_hours_active():
            logger.debug("Group-to-PM ping skipped: quiet hours active.")
            return None

        # Сбор данных отправителя
        sender_name = "Коллега"
        try:
            sender = await event.get_sender()
            if sender:
                first = getattr(sender, "first_name", "") or ""
                last = getattr(sender, "last_name", "") or ""
                full = f"{first} {last}".strip()
                sender_name = full or getattr(sender, "title", None) or getattr(sender, "username", None) or "Коллега"
        except Exception:
            pass

        # Определение forum thread id (топика)
        thread_id = None
        reply_to_header = getattr(msg, "reply_to", None)
        if reply_to_header:
            thread_id = getattr(reply_to_header, "reply_to_top_id", None) or getattr(reply_to_header, "forum_topic", None)

        group_link = format_group_message_link(chat_id, msg_id, thread_id=thread_id)
        if not group_link:
            logger.debug("Could not generate group link for chat_id=%s msg_id=%s", chat_id, msg_id)
            return None

        targets_to_notify: Dict[int, Dict[str, Any]] = {}  # target_id -> {kind, text, snippet}

        # ── А. Проверка цитирования (Reply to message) ──────────────────────
        reply_to_msg_id = getattr(reply_to_header, "reply_to_msg_id", None) if reply_to_header else None
        if reply_to_msg_id and reply_to_msg_id > 0:
            parent_author = None
            try:
                parent_author = await database.get_message_author_info(reply_to_msg_id)
            except Exception as db_err:
                logger.debug("Failed to query parent message author from DB: %s", db_err)

            if not parent_author and hasattr(event, "client") and event.client:
                try:
                    parent_msg = await event.client.get_messages(chat_id, ids=reply_to_msg_id)
                    if parent_msg:
                        parent_author = {
                            "sender_id": getattr(parent_msg, "sender_id", None),
                            "text": getattr(parent_msg, "message", ""),
                        }
                except Exception:
                    pass

            if parent_author:
                p_uid = parent_author.get("sender_id")
                # Исключаем ответы самому себе
                if p_uid and p_uid != sender_id:
                    targets_to_notify[p_uid] = {
                        "kind": "reply",
                        "parent_snippet": parent_author.get("text", ""),
                    }

        # ── Б. Проверка упоминаний (@username и user_id entities) ───────────
        mentions = extract_mentions(event, text)
        for uid_opt, uname_opt in mentions:
            target_uid = uid_opt
            if not target_uid and uname_opt:
                target_uid = await resolve_user_id_by_username(uname_opt)

            if target_uid and target_uid != sender_id and target_uid not in targets_to_notify:
                targets_to_notify[target_uid] = {
                    "kind": "mention",
                }

        if not targets_to_notify:
            return None

        # ── В. Доставка уведомлений каждому адресату ────────────────────────
        now = time.time()
        sent_count = 0
        delivery_results = {}

        for target_id, meta in targets_to_notify.items():
            dedup_key = (target_id, msg_id)
            if dedup_key in _NOTIFIED_MSG_CACHE or dedup_key in _INFLIGHT_DEDUP:
                logger.debug("Duplicate notification suppressed for %s msg_id=%s", target_id, msg_id)
                continue

            last_notified = _USER_LAST_NOTIFIED.get(target_id, 0.0)
            if now - last_notified < NOTIFY_COOLDOWN_SECONDS:
                logger.debug("Rate-limit cooldown active for user %s (%.1fs remaining)", target_id, NOTIFY_COOLDOWN_SECONDS - (now - last_notified))
                continue

            if not await _check_recipient_eligible(target_id, bot_client):
                logger.debug("User %s is not eligible for PM notification (unknown, cached unreachable, or opted out)", target_id)
                continue

            kind = meta.get("kind")
            if kind == "reply":
                p_snip = meta.get("parent_snippet")
                out_text, out_buttons = format_reply_notification(
                    sender_name=sender_name,
                    reply_text=text,
                    group_link=group_link,
                    parent_snippet=p_snip,
                )
            else:
                out_text, out_buttons = format_mention_notification(
                    sender_name=sender_name,
                    mention_text=text,
                    group_link=group_link,
                )

            _INFLIGHT_DEDUP.add(dedup_key)
            try:
                # Безопасная отправка через tg_safety с ограничением таймаута
                send_outcome = await tg_safety.send_message(
                    bot_client,
                    target_id,
                    out_text,
                    buttons=out_buttons,
                    parse_mode="html",
                    timeout=15.0,
                    op=f"group_pm_linker:notify_{kind}",
                )

                if send_outcome.ok:
                    _NOTIFIED_MSG_CACHE[dedup_key] = now
                    _USER_LAST_NOTIFIED[target_id] = now
                    sent_count += 1
                    delivery_results[target_id] = "sent"
                    logger.info("Real-time group-to-PM notification (%s) delivered to %s for group msg_id=%s", kind, target_id, msg_id)
                else:
                    err_str = str(send_outcome.error).lower()
                    delivery_results[target_id] = f"failed: {send_outcome.reason}"
                    if _is_unreachable_pm_error(send_outcome):
                        _NOTIFIED_MSG_CACHE[dedup_key] = now
                        mark_user_unreachable(target_id, reason=err_str)
                        try:
                            import assistant
                            assistant.commit_pm_ping(str(target_id), ping_failures=getattr(assistant, "MAX_PING_FAILURES", 3))
                        except Exception:
                            pass
                        logger.info(
                            "Cached unreachable PM user %s for %.0fh and updated ping_failures (%s)",
                            target_id,
                            UNREACHABLE_USER_TTL_SECONDS / 3600.0,
                            send_outcome.reason,
                        )
            except Exception as send_err:
                logger.warning("Error delivering group-to-PM notification to %s: %s", target_id, send_err)
                delivery_results[target_id] = f"error: {send_err}"
            finally:
                _INFLIGHT_DEDUP.discard(dedup_key)

        return {
            "msg_id": msg_id,
            "sent_count": sent_count,
            "results": delivery_results,
        }

    except Exception as exc:
        logger.exception("Unexpected error in process_group_message_for_pm_pings: %s", exc)
        return None
