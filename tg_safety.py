"""
Граница вокруг вызовов Telegram: полный бюджет, разбор ошибки, громкий отказ.

Зачем модуль существует. Замер по журналам этого бота (2026-01-31 .. 2026-07-28):

  * `Server closed the connection` — 51542 строки в bot.log.1 и 181 в bot.log;
  * `Attempt N at connecting failed` — 2447 и 26 (из них 1187 ConnectionAbortedError,
    1171 TimeoutError);
  * `Telegram is having internal issues` — 51 строка, из них 49 это ServerError и его
    наследники (RpcCallFailError, PersistentTimestampOutdatedError), включая девять
    `ServerError: RPCError -500: No workers running (caused by GetUsersRequest)`;
  * flood — 3 события, и только на транспортном уровне (HTTP 429). RPC-уровень с
    секундами по этим журналам замерить НЕЛЬЗЯ: runtime_guard.py:79 глушит логгер
    `telethon` до ERROR, а telethon сообщает о сне на FloodWait через INFO
    (`client/users.py`). Ноль строк в журнале не значит ноль FloodWait;
  * ChatWriteForbidden, MsgIdInvalid, SlowMode, UserIsBlocked, auth — ноль за оба
    журнала. Различать их всё равно обязательно: повтор терминальной ошибки только
    сжигает дедлайн, за который врач ждёт ответа.

То есть основной отказ здесь — обрыв связи, а не flood. И именно он подвешивает вызов
надолго: у обоих клиентов `timeout=30, request_retries=10, connection_retries=1000,
retry_delay=5` (main.py), а `flood_sleep_threshold` не задан, значит равен 60. Проверено
по исходникам telethon 1.42.0: FloodWait <= 60 с telethon отсыпает САМ внутри цикла
`request_retries`, то есть до 600 с внутри ОДНОГО `await send_message(...)`, молча.
В assistant.py при 122 вызовах Telegram под `asyncio.wait_for` находятся ровно два, и
оба — скачивание медиа; ни одной отправки. Врач видит зависший бот, в журнале пусто.

Что даёт модуль:

  1. `timeout` — ПОЛНЫЙ бюджет операции, а не бюджет попытки. Дедлайн считается один
     раз, и сон на FloodWait, откат на обрыве и все повторы вычитаются из него же.
     Вложенные бюджеты, где внутренний срок больше внешнего, — дефект, всплывавший
     в этой кодовой базе четыре раза; здесь он невозможен по конструкции.
  2. FloodWait дольше остатка бюджета НЕ усыпляет. Сон за пределами дедлайна
     вызывающего запрещён: наверху всё равно сработает свой таймаут, и время сна
     будет потрачено в пустоту, а работа (уже оплаченная генерация) — потеряна.
  3. Повторяемое отделено от терминального. Повторяются FloodWait, обрыв/таймаут
     транспорта и ServerError. Всё остальное, включая неизвестный класс, — отказ
     с первого раза.
  4. Ни одного молчаливого отказа: каждый отказ — WARNING с операцией, chat id,
     затраченным временем, числом попыток и причиной.
  5. Вина врача отделена от вины Telegram (`TgOutcome.user_at_fault`). FloodWait и
     обрыв — НЕ повод увеличивать счётчик отказов пользователю.

Ограничение, о котором надо знать: снятие вызова по дедлайну — это `task.cancel()`.
Для отправки это значит «неизвестно, ушло ли сообщение». Где дубль недопустим, отмену
обязан дополнять поиск своего сообщения — как уже сделано в summarizer.py через
`_find_recent_matching_message`.

Импорт этого модуля безвреден: ни сети, ни чтения конфигурации, ни настройки
логирования. `telethon` на импорте не подтягивается — классы исключений разрешаются
лениво и кэшируются, а без telethon классификация работает по именам классов.
"""
import asyncio
import logging
import math
import os
import re
import sys
import time

_LOG = logging.getLogger(__name__)

def _load_chat_ids(env_key: str, default_set: set) -> set:
    ids = set()
    cfg = sys.modules.get("config")
    if cfg is not None:
        val = getattr(cfg, env_key, None)
        if val:
            ids.update(int(x) for x in val if x)
    raw = os.getenv(env_key)
    if raw:
        for x in raw.split(","):
            x = x.strip()
            if x.isdigit() or (x.startswith("-") and x[1:].isdigit()):
                ids.add(int(x))
    return ids or set(default_set)

PROD_CHAT_IDS = _load_chat_ids("PROD_CHAT_IDS", {-1001617420995, -1001820467444})
TEST_CHAT_IDS = _load_chat_ids("TEST_CHAT_IDS", {-1004363715130, -1002302318047, -1003735006121})

def is_prod_chat(chat_id) -> bool:
    """Определяет, является ли chat_id реальным продакшн-чатом."""
    if not chat_id:
        return False
    try:
        cid = int(chat_id)
    except (ValueError, TypeError):
        return False
    test_ids = _load_chat_ids("TEST_CHAT_IDS", TEST_CHAT_IDS)
    if cid in test_ids:
        return False
    prod_ids = _load_chat_ids("PROD_CHAT_IDS", PROD_CHAT_IDS)
    if cid in prod_ids:
        return True
    cfg = sys.modules.get("config")
    if cfg is not None:
        try:
            src = getattr(cfg, "SOURCE_CHAT_ID", None)
            if src and cid == int(src):
                return True
        except Exception as exc:
            _LOG.debug("tg_safety.is_prod_chat SOURCE_CHAT_ID check failed: %s", exc)
    return False


DEFAULT_KNOWN_BOT_IDS = frozenset({
    7886475630,  # StomChat bot (legacy)
    8140417978,  # DocEndo bot / EndoChat (legacy)
    7971556097,  # StomChat Test bot (legacy)
    7475073041,  # Additional utility bot
    8775535374,  # EndoChat live bot
    9143871669,  # StomChat live bot
})


def get_all_known_bot_ids() -> set:
    """Возвращает актуальный набор известных ID ботов (конфиг, окружение, fallback)."""
    ids = set(DEFAULT_KNOWN_BOT_IDS)
    cfg = sys.modules.get("config")
    if cfg is not None:
        for attr in ("BOT_ID", "STOMCHAT_BOT_ID", "ENDOCHAT_BOT_ID", "FALLBACK_BOT_ID"):
            val = getattr(cfg, attr, None)
            if val:
                try:
                    ids.add(int(val))
                except (ValueError, TypeError):
                    pass
        cfg_known = getattr(cfg, "KNOWN_BOT_IDS", None)
        if cfg_known:
            for x in cfg_known:
                try:
                    ids.add(int(x))
                except (ValueError, TypeError):
                    pass
    for env_key in ("BOT_ID", "TELEGRAM_BOT_ID", "STOMCHAT_BOT_ID", "ENDOCHAT_BOT_ID", "FALLBACK_BOT_ID"):
        val = os.getenv(env_key)
        if val and val.isdigit():
            ids.add(int(val))
    env_known = os.getenv("KNOWN_BOT_IDS")
    if env_known:
        for part in env_known.split(","):
            part = part.strip()
            if part.isdigit():
                ids.add(int(part))
    return ids


def is_bot_sender(sender_id=None, sender=None, event=None) -> bool:
    """
    100% надёжная проверка: является ли отправитель ботом (своим или чужим).
    Исключает спам-петли между ботами даже при сбоях event.get_sender().
    """
    if sender_id is not None:
        try:
            sid = int(sender_id)
            if sid in get_all_known_bot_ids():
                return True
        except (ValueError, TypeError):
            pass

    if sender is not None:
        if getattr(sender, "bot", None) is True or getattr(sender, "is_self", None) is True:
            return True

    if event is not None:
        # Проверка via_bot_id (отправка через инлайн-бота)
        msg = getattr(event, "message", event)
        via = getattr(msg, "via_bot_id", None)
        if via and isinstance(via, int) and via > 0:
            return True
        ev_sender_id = getattr(event, "sender_id", None)
        if ev_sender_id is not None and sender_id is None:
            try:
                if int(ev_sender_id) in get_all_known_bot_ids():
                    return True
            except (ValueError, TypeError):
                pass
        ev_sender = getattr(event, "_sender", None)
        if ev_sender and getattr(ev_sender, "bot", None) is True:
            return True

    return False


def extract_topic_id(event) -> int | None:
    """Извлекает ID топика супергруппы (форума) Telegram, если сообщение в топике."""
    if event is None:
        return None
    msg = getattr(event, "message", event)
    reply_to = getattr(msg, "reply_to", None) or getattr(event, "reply_to", None)
    if reply_to:
        top_id = getattr(reply_to, "reply_to_top_id", None)
        if top_id is not None and isinstance(top_id, int):
            return int(top_id)
    thread_id = getattr(msg, "message_thread_id", None) or getattr(event, "message_thread_id", None)
    if thread_id is not None and isinstance(thread_id, int):
        return int(thread_id)
    return None

def _env_float(name: str, default: float) -> float:
    cfg = sys.modules.get("config")
    if cfg is not None:
        val = getattr(cfg, name, None)
        if val is not None:
            try:
                v = float(val)
                if v > 0:
                    return v
            except (ValueError, TypeError):
                pass
    raw = os.getenv(name)
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return default

def _env_int(name: str, default: int) -> int:
    cfg = sys.modules.get("config")
    if cfg is not None:
        val = getattr(cfg, name, None)
        if val is not None:
            try:
                v = int(val)
                if v > 0:
                    return v
            except (ValueError, TypeError):
                pass
    raw = os.getenv(name)
    if raw:
        try:
            val = int(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return default

# Бюджет по умолчанию согласован с summarizer.TELEGRAM_SEND_TIMEOUT_SECONDS = 90:
# в проекте уже есть отработавший срок на отправку, второе число рядом разъедется.
DEFAULT_TIMEOUT_SECONDS = _env_float("TG_SAFETY_TIMEOUT", 90.0)

# Сколько времени должно остаться ПОСЛЕ сна, чтобы сон вообще имел смысл. Уснуть
# и проснуться ровно на дедлайне — то же, что не спать, только бюджет потрачен.
MIN_RETRY_SLICE_SECONDS = _env_float("TG_SAFETY_MIN_SLICE", 1.0)

# Откат на транспортном сбое. Совпадает с тем, что делает сам telethon на
# ServerError (`await asyncio.sleep(2)` в client/users.py).
TRANSIENT_BACKOFF_SECONDS = _env_float("TG_SAFETY_BACKOFF", 2.0)

# Сколько раз повторять транспортный сбой. Обрывы здесь идут пачками (51542 за
# один журнал), и бесконечный повтор внутри бюджета врача пользы не добавляет.
MAX_TRANSIENT_ATTEMPTS = _env_int("TG_SAFETY_MAX_RETRIES", 3)

# Потолок памяти кулдауна. 749 практикующих врачей — верхняя оценка числа ключей.
FLOOD_COOLDOWN_MAX_ENTRIES = _env_int("TG_SAFETY_MAX_COOLDOWNS", 1024)

KIND_FLOOD = "flood"
KIND_TRANSIENT = "transient"
KIND_TERMINAL = "terminal"

REASON_OK = "ok"
REASON_TIMEOUT = "timeout"
REASON_TERMINAL = "terminal"
REASON_FLOOD_OVER_BUDGET = "flood_over_budget"
REASON_FLOOD_UNKNOWN_WAIT = "flood_unknown_wait"
REASON_FLOOD_COOLDOWN = "flood_cooldown"
REASON_TRANSIENT_ATTEMPTS = "transient_attempts"
REASON_TRANSIENT_NO_BUDGET = "transient_no_budget"

# Классификация по ИМЕНИ класса. Нужна там, где telethon не импортируется (тесты,
# любая машина без пакета) и там, где isinstance не сработает: telethon собирает
# часть классов ошибок динамически.
_FLOOD_NAMES = frozenset({
    "FloodWaitError", "FloodPremiumWaitError", "SlowModeWaitError",
    "FloodTestPhoneWaitError", "FloodError",
})

# Терминальное: повтор не поможет никогда, а дедлайн сожжёт.
_TERMINAL_NAMES = frozenset({
    "ChatWriteForbiddenError", "ChatAdminRequiredError", "ChannelPrivateError",
    "ChatGuestSendForbiddenError", "ChatSendMediaForbiddenError",
    "ChatSendGifsForbiddenError", "ChatSendStickersForbiddenError",
    "MsgIdInvalidError", "MessageIdInvalidError", "MessageNotModifiedError",
    "MessageDeleteForbiddenError", "MessageEmptyError", "MessageTooLongError",
    "AuthKeyError", "AuthKeyUnregisteredError", "AuthKeyDuplicatedError",
    "SessionRevokedError", "SessionExpiredError", "UnauthorizedError",
    "BotMethodInvalidError", "PeerIdInvalidError", "UserIsBlockedError",
    "UserIsBotError", "InputUserDeactivatedError", "UserPrivacyRestrictedError",
    "UserDeactivatedError", "UserDeactivatedBanError", "UserBannedInChannelError",
    "UserKickedError", "EntityTypeError",
    "UserAdminInvalidError", "RightForbiddenError", "UserNotParticipantError",
    "ParticipantIdInvalidError", "ChatNotModifiedError",
})

# Подмножество терминального, где отказ на стороне ВРАЧА: заблокировал бота,
# удалил аккаунт, закрылся приватностью, неизвестный peer. Только эти отказы
# имеют право увеличивать ping_failures. FloodWait и обрыв — не имеют.
_USER_FAULT_NAMES = frozenset({
    "UserIsBlockedError", "UserIsBotError", "InputUserDeactivatedError",
    "UserPrivacyRestrictedError", "UserDeactivatedError",
    "UserDeactivatedBanError", "UserBannedInChannelError", "UserKickedError",
    "PeerIdInvalidError",
})

# Постоянно деактивированные / удалённые аккаунты: повторная доставка бессмысленна.
_PERMANENT_DEAD_RECIPIENT_NAMES = frozenset({
    "InputUserDeactivatedError",
    "UserDeactivatedError",
    "UserDeactivatedBanError",
})

# Кулдаун подавления уведомлений на удалённого админа (1 сутки на процесс).
_DEAD_ADMIN_COOLDOWN_SECONDS = _env_float("TG_SAFETY_DEAD_ADMIN_COOLDOWN", 86400.0)

# Повторяемое: сеть моргнула или у Telegram внутренние проблемы.
_TRANSIENT_NAMES = frozenset({
    "ServerError", "RpcCallFailError", "RpcMcgetFailError",
    "PersistentTimestampOutdatedError", "TimedOutError", "HistoryGetFailedError",
    "TimeoutError", "ConnectionError", "ConnectionResetError",
    "ConnectionAbortedError", "ConnectionRefusedError", "BrokenPipeError",
    "InvalidBufferError", "InvalidChecksumError", "SecurityError",
    "IncompleteReadError", "OSError", "ServerDisconnectedError",
    "DisconnectedError", "MultiError",
})

# Кэш лениво разрешённых классов telethon. None = ещё не пробовали разрешить.
_TELETHON_CLASSES = None


def _telethon_classes():
    """
    Разрешить классы исключений telethon один раз, по требованию и без падений.

    Ленивость не косметика: она делает импорт tg_safety независимым от наличия
    telethon и от его побочных эффектов. Отсутствие пакета, урезанная сборка,
    переименованный класс в новой версии — всё это даёт пустой набор, и
    классификация честно продолжает работать по именам классов.
    """
    global _TELETHON_CLASSES
    if _TELETHON_CLASSES is not None:
        return _TELETHON_CLASSES

    resolved = {"flood": (), "terminal": (), "transient": ()}
    try:
        from telethon import errors as tl_errors
    except Exception as exc:
        _LOG.debug("tg_safety._telethon_classes unavailable: %s", exc)
        _TELETHON_CLASSES = resolved
        return resolved

    def grab(*names):
        found = []
        for name in names:
            cls = getattr(tl_errors, name, None)
            if isinstance(cls, type) and issubclass(cls, BaseException):
                found.append(cls)
        return tuple(found)

    # Порядок проверки в classify(): flood -> terminal -> transient. Базовые
    # классы взяты намеренно: FloodError покрывает все виды ожидания, а
    # BadRequestError/ForbiddenError/UnauthorizedError — весь класс «повтор
    # бессмыслен», включая те коды, которых нет в списке имён выше.
    resolved["flood"] = grab("FloodError")
    resolved["terminal"] = grab(
        "BadRequestError", "ForbiddenError", "UnauthorizedError", "AuthKeyError",
    )
    resolved["transient"] = grab("ServerError", "TimedOutError")
    _TELETHON_CLASSES = resolved
    return resolved


def _names_of(exc):
    """Имя класса и имена всех его баз: наследник ServerError тоже повторяемый."""
    return {klass.__name__ for klass in type(exc).__mro__}


def flood_wait_seconds(exc):
    """
    Сколько секунд Telegram велел ждать, или None если это не FloodWait.

    Читаем ровно то, что прислал сервер (`e.seconds` у telethon), и ничего не
    придумываем: выдуманная задержка либо разбудит нас до конца окна — и мы
    получим второй FloodWait, — либо проспит лишнее.
    """
    if not (_names_of(exc) & _FLOOD_NAMES):
        flood_classes = _telethon_classes()["flood"]
        if not (flood_classes and isinstance(exc, flood_classes)):
            return None
    raw = getattr(exc, "seconds", None)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    value = float(raw)
    if not math.isfinite(value) or value < 0:
        return None
    return value


def classify(exc):
    """
    KIND_FLOOD / KIND_TRANSIENT / KIND_TERMINAL.

    Неизвестный класс считается ТЕРМИНАЛЬНЫМ. Это осознанный выбор в пользу
    врача: повторять то, чего мы не понимаем, значит с высокой вероятностью
    молча просидеть весь бюджет на ошибке, которая не пройдёт. Имя класса
    попадает в журнал, и после первого же случая его можно классифицировать.
    """
    if flood_wait_seconds(exc) is not None:
        return KIND_FLOOD
    names = _names_of(exc)
    if names & _FLOOD_NAMES:
        # FloodWait без пригодного `seconds`: ждать столько же нельзя, но это
        # и не терминальный отказ — пусть вызывающий увидит именно flood.
        return KIND_FLOOD

    classes = _telethon_classes()
    if names & _TERMINAL_NAMES:
        return KIND_TERMINAL
    if classes["terminal"] and isinstance(exc, classes["terminal"]):
        return KIND_TERMINAL

    if names & _TRANSIENT_NAMES:
        return KIND_TRANSIENT
    if classes["transient"] and isinstance(exc, classes["transient"]):
        return KIND_TRANSIENT

    return KIND_TERMINAL


def is_retryable(exc):
    """Стоит ли вообще пробовать снова (в рамках оставшегося бюджета)."""
    return classify(exc) in (KIND_FLOOD, KIND_TRANSIENT)


class FloodCooldown:
    """
    «В этот чат до такого-то момента не стучимся» — по ключу чата.

    Ключ именно чат, а не тип запроса. У telethon кэш flood-ожиданий заведён по
    `CONSTRUCTOR_ID` запроса (проверено в client/users.py), поэтому один FloodWait
    на SendMessageRequest роняет отправку В ЛЮБОЙ чат. Здесь наоборот: остановка
    одного чата не имеет права глушить остальных.

    Объём ограничен: словарь без потолка — это утечка на каждого нового
    собеседника. Вытесняем сначала истёкшие, затем самые ранние по сроку.
    """

    __slots__ = ("_until", "_max_entries")

    def __init__(self, max_entries=FLOOD_COOLDOWN_MAX_ENTRIES):
        self._until = {}
        self._max_entries = max(1, int(max_entries))

    def __len__(self):
        return len(self._until)

    @staticmethod
    def _normalize_key(chat_id):
        if chat_id is None:
            return None
        try:
            from telethon import utils as tl_utils
            return tl_utils.get_peer_id(chat_id)
        except ImportError:
            pass
        except Exception as exc:
            _LOG.debug("tg_safety.FloodCooldown._normalize_key get_peer_id failed: %s", exc)
        if hasattr(chat_id, "id"):
            try:
                return int(chat_id.id)
            except (ValueError, TypeError):
                pass
        for attr in ("channel_id", "user_id", "chat_id"):
            val = getattr(chat_id, attr, None)
            if val is not None:
                try:
                    return int(val)
                except (ValueError, TypeError):
                    pass
        try:
            return int(chat_id)
        except (ValueError, TypeError):
            return str(chat_id)

    def remaining(self, chat_id, now=None):
        """Сколько секунд ещё нельзя обращаться к этому чату. 0.0 — можно."""
        key = self._normalize_key(chat_id)
        if key is None:
            return 0.0
        until = self._until.get(key)
        if until is None:
            return 0.0
        left = until - (time.monotonic() if now is None else now)
        if left <= 0:
            self._until.pop(key, None)
            return 0.0
        return left

    def block(self, chat_id, seconds):
        """Закрыть чат на `seconds` секунд."""
        key = self._normalize_key(chat_id)
        if key is None or not isinstance(seconds, (int, float)):
            return
        if not math.isfinite(float(seconds)) or seconds <= 0:
            return
        self._until[key] = time.monotonic() + float(seconds)
        self._evict()

    def clear(self, chat_id=None):
        if chat_id is None:
            self._until.clear()
        else:
            self._until.pop(self._normalize_key(chat_id), None)

    def _evict(self):
        if len(self._until) <= self._max_entries:
            return
        now = time.monotonic()
        for key in [k for k, until in self._until.items() if until <= now]:
            self._until.pop(key, None)
        if len(self._until) <= self._max_entries:
            return
        # Всё ещё тесно: выбрасываем те, что истекут раньше всех.
        for key, _ in sorted(self._until.items(), key=lambda item: item[1])[
            : len(self._until) - self._max_entries
        ]:
            self._until.pop(key, None)


# Кулдаун по умолчанию. Разделяемое состояние здесь есть, но оно разложено по
# ключам чатов, поэтому два чата в работе друг друга не задевают. Вызывающий
# может передать свой экземпляр (или None, чтобы отключить кулдаун вовсе).
_DEFAULT_COOLDOWN = FloodCooldown()
_DEAD_ADMIN_COOLDOWN = FloodCooldown(max_entries=256)


def default_cooldown():
    return _DEFAULT_COOLDOWN


def _is_permanent_dead_recipient_error(error) -> bool:
    """True для навсегда удалённых/деактивированных аккаунтов Telegram (не для блоков/сети)."""
    if error is None:
        return False
    return bool(_names_of(error) & _PERMANENT_DEAD_RECIPIENT_NAMES)


def reset_cooldowns():
    """Только для проверок и перезапуска: забыть все кулдауны."""
    _DEFAULT_COOLDOWN.clear()
    _DEAD_ADMIN_COOLDOWN.clear()


class TgOutcome:
    """
    Итог вызова. Исключение наружу НЕ летит — иначе каждое место adoption'а
    пришлось бы обкладывать своим try/except, и мы вернулись бы к
    `except Exception: pass`, из-за которого прямое обращение врача со снимком
    отбрасывается молча (assistant.py:1866-1869).
    """

    __slots__ = ("ok", "value", "op", "chat_id", "kind", "reason", "error",
                 "elapsed", "attempts", "flood_seconds")

    def __init__(self, ok, value=None, op="", chat_id=None, kind=None,
                 reason=REASON_OK, error=None, elapsed=0.0, attempts=0,
                 flood_seconds=None):
        self.ok = ok
        self.value = value
        self.op = op
        self.chat_id = chat_id
        self.kind = kind
        self.reason = reason
        self.error = error
        self.elapsed = elapsed
        self.attempts = attempts
        self.flood_seconds = flood_seconds

    def __bool__(self):
        return bool(self.ok)

    @property
    def user_at_fault(self):
        """
        Отказ на стороне врача, а не Telegram и не наша.

        Ровно это различение отсутствует в assistant.py:5348 и 5168, где
        `except Exception` увеличивает `ping_failures` на любом отказе. Три
        FloodWait подряд — и живой врач, который бота не блокировал, навсегда
        выпадает из приглашений: сброс счётчика бывает только на успешной
        отправке, а её больше не будет.
        """
        if self.ok or self.error is None:
            return False
        if _names_of(self.error) & _USER_FAULT_NAMES:
            return True
        # Так этот отказ выглядит на практике у telethon, когда peer неизвестен;
        # существующий код ловит его именно по тексту (assistant.py:5349).
        if isinstance(self.error, ValueError):
            return "Could not find the input entity" in str(self.error)
        return False

    @property
    def flooded(self):
        return self.kind == KIND_FLOOD

    def __repr__(self):
        return (
            "TgOutcome(ok=%r op=%r chat_id=%r reason=%r kind=%r attempts=%d "
            "elapsed=%.2f error=%s)" % (
                self.ok, self.op, self.chat_id, self.reason, self.kind,
                self.attempts, self.elapsed,
                type(self.error).__name__ if self.error else None,
            )
        )


def _log_give_up(logger, outcome):
    """
    Отказ обязан быть слышен. Без этой строки зависание Telegram выглядит как
    «бот не ответил» и не диагностируется вообще: telethon свои INFO не пишет
    (runtime_guard.py:79 глушит его до ERROR).
    """
    err_name = type(outcome.error).__name__ if outcome.error is not None else ""
    if "MessageNotModified" in err_name:
        (logger or _LOG).debug(
            "tg no-op op=%s chat_id=%s (message already has exact target content)",
            outcome.op, outcome.chat_id,
        )
        return

    (logger or _LOG).warning(
        "tg give up op=%s chat_id=%s reason=%s kind=%s attempts=%d "
        "elapsed=%.2fs flood_wait=%s error=%s: %s",
        outcome.op, outcome.chat_id, outcome.reason, outcome.kind,
        outcome.attempts, outcome.elapsed,
        "-" if outcome.flood_seconds is None else "%.0fs" % outcome.flood_seconds,
        err_name or "-",
        outcome.error if outcome.error is not None else "-",
    )


async def _run_bounded(make_awaitable, budget):
    """
    Одна попытка под потолком времени.

    Не `asyncio.wait_for`: он поднимает TimeoutError, и его невозможно отличить
    от TimeoutError, поднятого самой операцией (у telethon есть свой
    TimedOutError, а `Timeout while fetching data` в журнале замерен). Разница
    принципиальная: своё исчерпание бюджета — конец, чужой таймаут — повторяемый
    сбой. Поэтому задача и ожидание разведены явно.

    Возвращает саму задачу, если она завершилась, иначе None.
    """
    task = asyncio.ensure_future(make_awaitable())
    try:
        done, _pending = await asyncio.wait({task}, timeout=budget)
    except BaseException:
        # Отмену/ошибку снаружи не оставляем позади себя висящую задачу.
        task.cancel()
        raise
    if task in done:
        return task
    task.cancel()
    try:
        await asyncio.wait_for(task, timeout=2.0)
    except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
        pass
    return None


async def guard(make_awaitable, op, chat_id=None, timeout=DEFAULT_TIMEOUT_SECONDS,
                logger=None, cooldown=_DEFAULT_COOLDOWN,
                max_transient_attempts=MAX_TRANSIENT_ATTEMPTS,
                transient_backoff=None, min_retry_slice=None):
    """
    Выполнить вызов Telegram в границах ПОЛНОГО бюджета `timeout`.

    `make_awaitable` — функция без аргументов, возвращающая корутину:

        res = await tg_safety.guard(
            lambda: bot_client.send_message(entity=chat_id, message=text,
                                            parse_mode='html'),
            op="send_message:quiz_status", chat_id=chat_id, timeout=90)
        if not res.ok:
            return          # причина уже в журнале, WARNING

    Именно функция, а не готовая корутина: корутину нельзя дождаться дважды, а
    повтор обязан создавать новый вызов. Передача корутины — ошибка вызывающего,
    и она поднимается сразу, а не превращается в тихую потерю повторов.

    Дедлайн один на всю операцию. Из него вычитается всё: сон на FloodWait,
    откат на обрыве, каждая попытка. Внутренний срок не может оказаться больше
    внешнего, потому что внутреннего срока просто нет.

    `transient_backoff` и `min_retry_slice` вынесены в параметры, а не только в
    константы модуля, чтобы проверки могли гонять реальные корутины за десятые
    доли секунды вместо секунд. Значения по умолчанию берутся из модуля.
    """
    if not callable(make_awaitable):
        if asyncio.iscoroutine(make_awaitable):
            # Закрываем, иначе получим RuntimeWarning про «never awaited».
            make_awaitable.close()
        raise TypeError(
            "tg_safety.guard ожидает функцию без аргументов, возвращающую "
            "корутину (например lambda: client.send_message(...)); передана "
            "готовая корутина — повтор был бы невозможен"
        )

    log = logger or _LOG
    budget = float(timeout)
    slice_floor = float(
        MIN_RETRY_SLICE_SECONDS if min_retry_slice is None else min_retry_slice
    )
    backoff_base = float(
        TRANSIENT_BACKOFF_SECONDS if transient_backoff is None else transient_backoff
    )
    started = time.monotonic()
    deadline = started + budget
    attempts = 0
    transient_seen = 0

    def outcome(ok, value=None, kind=None, reason=REASON_OK, error=None,
                flood_seconds=None):
        return TgOutcome(
            ok=ok, value=value, op=op, chat_id=chat_id, kind=kind, reason=reason,
            error=error, elapsed=time.monotonic() - started, attempts=attempts,
            flood_seconds=flood_seconds,
        )

    def give_up(kind, reason, error=None, flood_seconds=None):
        result = outcome(False, kind=kind, reason=reason, error=error,
                         flood_seconds=flood_seconds)
        _log_give_up(log, result)
        return result

    if budget <= 0:
        return give_up(None, REASON_TIMEOUT)

    # Кулдаун проверяем ДО сети: если чат заведомо закрыт, обращение только
    # продлит окно flood и потратит бюджет.
    if cooldown is not None and chat_id is not None:
        left = cooldown.remaining(chat_id)
        if left > 0:
            return give_up(KIND_FLOOD, REASON_FLOOD_COOLDOWN,
                           flood_seconds=left)

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return give_up(None, REASON_TIMEOUT)

        attempts += 1
        task = await _run_bounded(make_awaitable, remaining)
        if task is None:
            # Бюджет исчерпан на этой попытке — это наш дедлайн, а не чужая ошибка.
            return give_up(None, REASON_TIMEOUT)
        if task.cancelled():
            # Операцию сняли (runtime_guard.create_task, чужой wait_for, сам
            # цикл пингов). Отмену НЕ переводим в отказ: снятая работа обязана
            # остаться снятой, иначе она допишет врачу от имени уже отменённой.
            #
            # Проверка написана явно, хотя `task.exception()` у снятой задачи и
            # сам поднял бы CancelledError: полагаться на побочный эффект чужого
            # метода в этом месте — заявка на то, что первый же рефакторинг с
            # try/except вокруг exception() тихо проглотит отмену.
            raise asyncio.CancelledError()

        error = task.exception()
        if error is None:
            if attempts > 1:
                log.info(
                    "tg recovered op=%s chat_id=%s attempts=%d elapsed=%.2fs",
                    op, chat_id, attempts, time.monotonic() - started,
                )
            return outcome(True, value=task.result())

        kind = classify(error)
        err_name = type(error).__name__
        if "MessageNotModified" in err_name:
            # Target message already contains this exact text/content on Telegram servers.
            # Treat as successful no-op rather than terminal failure.
            return outcome(True, value=None)

        if kind == KIND_FLOOD:
            wait = flood_wait_seconds(error)
            if wait is None:
                return give_up(kind, REASON_FLOOD_UNKNOWN_WAIT, error=error)
            # Немедленно регистрируем блокировку чата в кулдауне, чтобы параллельные
            # задачи не спамили зафлуженный чат во время ожидания/сна.
            if cooldown is not None and chat_id is not None:
                cooldown.block(chat_id, wait)
            remaining = deadline - time.monotonic()
            if wait + slice_floor > remaining:
                # НЕ спим. Сон дольше остатка бюджета — это выход за дедлайн
                # вызывающего: наверху сработает свой таймаут, готовый ответ
                # будет потерян, а секунды сна потрачены впустую.
                return give_up(kind, REASON_FLOOD_OVER_BUDGET, error=error,
                               flood_seconds=wait)
            await asyncio.sleep(wait)
            continue

        if kind == KIND_TRANSIENT:
            transient_seen += 1
            if transient_seen >= max_transient_attempts:
                return give_up(kind, REASON_TRANSIENT_ATTEMPTS, error=error)
            remaining = deadline - time.monotonic()
            backoff = min(backoff_base, max(0.0, remaining))
            if backoff + slice_floor > remaining:
                return give_up(kind, REASON_TRANSIENT_NO_BUDGET, error=error)
            await asyncio.sleep(backoff)
            continue

        return give_up(kind, REASON_TERMINAL, error=error)


# --- Тонкие обёртки под самые частые места правки -------------------------------
# Ровно чтобы adoption был заменой одной строки. Логики здесь нет, вся она в guard.

def _sanitize_telegram_html(text: str) -> str:
    """Санитизирует Markdown-утечки и невалидные для Telegram HTML теги (<p>, <br>, <hr>), балансируя разметку."""
    s_text = str(text)
    had_block_tags = bool(re.search(r'<(?:p|br|hr)\b', s_text, re.IGNORECASE))
    if had_block_tags:
        s_text = re.sub(r'<p[^>]*>\s*</p>', '\n', s_text, flags=re.IGNORECASE)
        s_text = re.sub(r'</p>\s*<p[^>]*>', '\n\n', s_text, flags=re.IGNORECASE)
        s_text = re.sub(r'<p[^>]*>', '', s_text, flags=re.IGNORECASE)
        s_text = re.sub(r'</p>', '\n\n', s_text, flags=re.IGNORECASE)
        s_text = re.sub(r'<br\s*/?>', '\n', s_text, flags=re.IGNORECASE)
        s_text = re.sub(r'<hr\s*/?>', '\n━━━━━━━━━━\n', s_text, flags=re.IGNORECASE)

    if "**" in s_text or re.search(r'(?m)^\s*\*\s+', s_text):
        protected = []

        def _stash(m):
            idx = len(protected)
            protected.append(m.group(0))
            return f"\x00TGPROT{idx}\x00"

        s_text = re.sub(
            r'<(pre|code|a)\b[^>]*>[\s\S]*?</\1>',
            _stash,
            s_text,
            flags=re.IGNORECASE,
        )
        s_text = re.sub(r'(?m)^\s*\*\s+', '• ', s_text)
        s_text = re.sub(r'\*\*\*([^\n*]+?)\*\*\*', r'<b><i>\1</i></b>', s_text)
        s_text = re.sub(r'\*\*([^\n*]+?)\*\*', r'<b>\1</b>', s_text)
        s_text = re.sub(r'\*\*', '', s_text)
        for idx, orig in enumerate(protected):
            s_text = s_text.replace(f"\x00TGPROT{idx}\x00", orig)

    if had_block_tags:
        s_text = re.sub(r'\n{3,}', '\n\n', s_text).strip('\n')

    if "<" in s_text and ">" in s_text:
        try:
            from html_safe import balance_html
            body, unclosed = balance_html(s_text)
            s_text = body + "".join(f"</{tag}>" for tag in reversed(unclosed))
        except Exception as exc:
            _LOG.debug("tg_safety._sanitize_telegram_html balance_html failed: %s", exc)

    return s_text


async def send_message(client, chat_id, text, timeout=DEFAULT_TIMEOUT_SECONDS,
                       op="send_message", logger=None, **kwargs):
    if not text or not (str(text) if text is not None else "").strip():
        log = logger or _LOG
        log.warning("tg_safety.send_message: aborted sending empty message to chat_id=%s op=%s", chat_id, op)
        return TgOutcome(ok=False, chat_id=chat_id, op=op, reason=REASON_TERMINAL, error=ValueError("Empty message text"))
    if text and str(kwargs.get("parse_mode", "")).lower() == "html":
        text = _sanitize_telegram_html(text)
    return await guard(
        lambda: client.send_message(entity=chat_id, message=text, **kwargs),
        op=op, chat_id=chat_id, timeout=timeout, logger=logger,
    )


async def edit_message(client, chat_id, message_id, text=None,
                       timeout=DEFAULT_TIMEOUT_SECONDS, op="edit_message",
                       logger=None, **kwargs):
    if text is None and ("buttons" in kwargs):
        return await guard(
            lambda: client.edit_message(chat_id, message_id, buttons=kwargs.get("buttons")),
            op=op, chat_id=chat_id, timeout=timeout, logger=logger,
        )
    if not text or not (str(text) if text is not None else "").strip():
        log = logger or _LOG
        log.warning("tg_safety.edit_message: aborted editing empty message for chat_id=%s msg_id=%s op=%s", chat_id, message_id, op)
        return TgOutcome(ok=False, chat_id=chat_id, op=op, reason=REASON_TERMINAL, error=ValueError("Empty message text"))
    if text and str(kwargs.get("parse_mode", "")).lower() == "html":
        text = _sanitize_telegram_html(text)
    return await guard(
        lambda: client.edit_message(chat_id, message_id, text, **kwargs),
        op=op, chat_id=chat_id, timeout=timeout, logger=logger,
    )


async def delete_messages(client, chat_id, message_ids,
                          timeout=DEFAULT_TIMEOUT_SECONDS, op="delete_messages",
                          logger=None, **kwargs):
    if not message_ids:
        return TgOutcome(ok=True, chat_id=chat_id, op=op, value=[])
    return await guard(
        lambda: client.delete_messages(chat_id, message_ids, **kwargs),
        op=op, chat_id=chat_id, timeout=timeout, logger=logger,
    )


async def send_file(client, chat_id, file, timeout=DEFAULT_TIMEOUT_SECONDS,
                    op="send_file", logger=None, **kwargs):
    if not file:
        log = logger or _LOG
        log.warning("tg_safety.send_file: aborted sending empty/None file to chat_id=%s op=%s", chat_id, op)
        return TgOutcome(ok=False, chat_id=chat_id, op=op, reason=REASON_TERMINAL, error=ValueError("Empty or None file"))
    return await guard(
        lambda: client.send_file(chat_id, file, **kwargs),
        op=op, chat_id=chat_id, timeout=timeout, logger=logger,
    )


async def get_messages(client, chat_id, timeout=DEFAULT_TIMEOUT_SECONDS,
                       op="get_messages", logger=None, **kwargs):
    return await guard(
        lambda: client.get_messages(chat_id, **kwargs),
        op=op, chat_id=chat_id, timeout=timeout, logger=logger,
    )


async def get_permissions(client, chat_id, user_id, timeout=15.0,
                          op="get_permissions", logger=None):
    return await guard(
        lambda: client.get_permissions(chat_id, user_id),
        op=op, chat_id=chat_id, timeout=timeout, logger=logger,
    )


async def edit_permissions(client, chat_id, user_id, timeout=20.0,
                           op="edit_permissions", logger=None, **kwargs):
    return await guard(
        lambda: client.edit_permissions(chat_id, user_id, **kwargs),
        op=op, chat_id=chat_id, timeout=timeout, logger=logger,
    )


async def notify_admins(client, recipient_ids, text, *, buttons=None,
                        parse_mode="html", timeout=20.0,
                        op="notify_admins", logger=None):
    """
    Отправляет служебное уведомление каждому получателю независимо:
    FloodWait или закрытая личка у одного админа не мешают доставке остальным.
    Навсегда удалённые/деактивированные аккаунты подавляются на сутки после
    одного громкого лога, чтобы не спамить ошибками на каждое событие.
    """
    log = logger or _LOG
    results = {}
    seen = set()
    for raw_id in (recipient_ids or ()):
        try:
            uid = int(raw_id)
        except (TypeError, ValueError):
            continue
        if uid <= 0 or uid in seen:
            continue
        seen.add(uid)
        remaining = _DEAD_ADMIN_COOLDOWN.remaining(uid)
        if remaining > 0:
            results[uid] = False
            log.debug(
                "tg_safety.notify_admins: skipping permanently deactivated recipient=%s "
                "(suppressed for %.0fs more) op=%s",
                uid, remaining, op,
            )
            continue
        kwargs = {"parse_mode": parse_mode}
        if buttons is not None:
            kwargs["buttons"] = buttons
        out = await send_message(client, uid, text, timeout=timeout, op=op, logger=log, **kwargs)
        results[uid] = bool(getattr(out, "ok", False))
        if results[uid]:
            _DEAD_ADMIN_COOLDOWN.clear(uid)
            log.info(
                "tg_safety.notify_admins: delivered ok for recipient=%s op=%s",
                uid, op,
            )
        elif _is_permanent_dead_recipient_error(getattr(out, "error", None)):
            err_name = type(out.error).__name__
            _DEAD_ADMIN_COOLDOWN.block(uid, _DEAD_ADMIN_COOLDOWN_SECONDS)
            log.error(
                "tg_safety.notify_admins: recipient=%s permanently deactivated (%s); "
                "suppressing alerts for %.0fs op=%s",
                uid, err_name, _DEAD_ADMIN_COOLDOWN_SECONDS, op,
            )
        else:
            log.warning(
                "tg_safety.notify_admins: failed for recipient=%s op=%s reason=%s",
                uid, op, getattr(out, "reason", "unknown"),
            )
    return results
