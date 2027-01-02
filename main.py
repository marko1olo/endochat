import sys

# Кодировку stdio выставляем ДО первого импорта: config.py печатает статус с
# эмодзи прямо при импорте, и когда stdout не UTF-8 — запуск мимо start.bat,
# перенаправление в лог-файл, супервизор, планировщик задач — этот print
# падает с UnicodeEncodeError ещё до старта бота. В логе не остаётся ничего:
# логирование к тому моменту не настроено. Тот же класс отказа, что и с
# потерянным DENTAL_KEYWORDS — бот просто не поднимается.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import logging
import telethon
from telethon import Button, TelegramClient, events, types
from telethon import utils as telethon_utils
from telethon.sessions import MemorySession
import config
import tg_safety
import runtime_guard
import html
import html_safe

runtime_guard.configure_logging()
logger = logging.getLogger(__name__)

import vision
import os
import random
import re
import time
import asyncio
import inspect
import json
from collections import deque
import database
import assistant
import user_memory
import reaction_engine
import chairside_tools
import inflight_triage
import anti_spam
from datetime import datetime
from datetime import timedelta
from datetime import timezone
import summarizer
from media_tools import (MEDIA_TEMP_DIR as media_temp_dir, PDF_MEDIA_CACHE_DIR,
                         clinical_media_kind, extract_first_frame_async,
                         image_document, audio_document,
                         prune_pdf_media_cache, save_safe_pdf_image_copy,
                         upload_clinical_image_async)
try:
    import psutil
except Exception:
    psutil = None

PROCESSED_MSG_IDS = deque()
_PROCESSED_KEYS_SET = set()
_LAST_PDF_CACHE_PRUNE_TS = 0.0


def _mark_processed(chat_id, msg_id):
    if not PROCESSED_MSG_IDS and _PROCESSED_KEYS_SET:
        _PROCESSED_KEYS_SET.clear()
    key = (chat_id, msg_id)
    if key in _PROCESSED_KEYS_SET:
        return False
    _PROCESSED_KEYS_SET.add(key)
    PROCESSED_MSG_IDS.append(key)
    if len(PROCESSED_MSG_IDS) > 1000:
        old = PROCESSED_MSG_IDS.popleft()
        _PROCESSED_KEYS_SET.discard(old)
    return True


def _is_processed(chat_id, msg_id):
    if not PROCESSED_MSG_IDS and _PROCESSED_KEYS_SET:
        _PROCESSED_KEYS_SET.clear()
    return (chat_id, msg_id) in _PROCESSED_KEYS_SET


def _env_int(name, default):
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def get_admin_user_ids() -> set:
    """Возвращает актуальное множество ID администраторов из config/env."""
    admins = set()
    cfg_admins = getattr(config, "ADMIN_USER_IDS", None)
    if cfg_admins:
        admins.update(int(x) for x in cfg_admins if x)
    env_admins = os.getenv("ADMIN_USER_IDS")
    if env_admins:
        for part in env_admins.split(","):
            part = part.strip()
            if part.isdigit() or (part.startswith("-") and part[1:].isdigit()):
                admins.add(int(part))
    if not admins:
        admins.update({7716348189, 1890028643})
    return admins


def get_moderation_alert_ids() -> list:
    """Возвращает упорядоченный список ID получателей карточек антиспама в ЛС."""
    seen = set()
    out = []

    def _add(raw_val):
        try:
            uid = int(raw_val)
        except (TypeError, ValueError):
            return
        if uid > 0 and uid not in seen:
            seen.add(uid)
            out.append(uid)

    cfg_alerts = getattr(config, "MODERATION_ALERT_IDS", None) or []
    for item in cfg_alerts:
        _add(item)
    env_alerts = os.getenv("MODERATION_ALERT_IDS", "")
    if env_alerts:
        for part in re.split(r"[,;\s]+", env_alerts.split("#", 1)[0].strip()):
            _add(part)
    if not out:
        for uid in sorted(get_admin_user_ids()):
            _add(uid)
    return out

MY_ID = getattr(config, "ADMIN_ID", _env_int("TG_MY_ID", _env_int("ADMIN_USER_ID", 7716348189)))


def get_backup_recipient_ids() -> list:
    """Возвращает упорядоченный список уникальных ID получателей суточных бекапов БД."""
    seen = set()
    recipients = []

    def _add_val(raw_id):
        try:
            uid = int(raw_id)
        except (TypeError, ValueError):
            return
        if uid > 0 and uid not in seen:
            seen.add(uid)
            recipients.append(uid)

    cfg_rec = getattr(config, "BACKUP_RECIPIENT_IDS", None)
    if cfg_rec:
        for item in cfg_rec:
            _add_val(item)

    env_rec = os.getenv("BACKUP_RECIPIENT_IDS")
    if env_rec:
        for part in env_rec.split(","):
            _add_val(part.strip())

    if not recipients and isinstance(MY_ID, int) and MY_ID > 0:
        recipients.append(MY_ID)
    return recipients


def is_daily_backup_enabled() -> bool:
    """Проверяет, включена ли ежедневная отправка бекапа БД в ЛС."""
    env_flag = os.getenv("ENABLE_DAILY_DB_BACKUP")
    if env_flag is not None and env_flag.strip() != "":
        return env_flag.strip().lower() in ("true", "1", "yes")
    return bool(getattr(config, "ENABLE_DAILY_DB_BACKUP", False))


def get_daily_backup_hour() -> int:
    """Возвращает час суток (МСК) для запуска ежедневной отправки бекапа БД."""
    env_hr = os.getenv("DAILY_BACKUP_HOUR")
    if env_hr is not None and env_hr.strip() != "":
        try:
            return max(0, min(23, int(env_hr.strip())))
        except ValueError:
            pass
    try:
        return max(0, min(23, int(getattr(config, "DAILY_BACKUP_HOUR", 3))))
    except (TypeError, ValueError):
        return 3

# Числовой id бота как запасной вариант. Основной источник —
# assistant.BOT_ID, но он появляется только после init_assistant: до этого
# момента (и если get_me не прошёл) свои сообщения всё равно надо уметь
# опознавать, иначе бот отвечает на собственный дайджест.
def _detect_is_endo_bot() -> bool:
    """Определяет принадлежность к EndoChat строго по config/env/каталогу (без проверки endo_bot.db на диске)."""
    db_path = str(getattr(config, "DB_PATH", "") or os.getenv("DB_PATH", "") or "").lower()
    if "endo" in db_path:
        return True
    if "stomat" in db_path or "stomchat" in db_path:
        return False
    display_name = str(
        getattr(config, "BOT_DISPLAY_NAME", "")
        or os.getenv("BOT_DISPLAY_NAME", "")
        or getattr(config, "BOT_USERNAME", "")
        or os.getenv("BOT_USERNAME", "")
        or ""
    ).lower()
    if "stom" in display_name or "docendo" in display_name:
        return False
    if "endo" in display_name:
        return True
    endo_id = getattr(config, "ENDOCHAT_BOT_ID", None) or _env_int("ENDOCHAT_BOT_ID", 0)
    stom_id = getattr(config, "STOMCHAT_BOT_ID", None) or _env_int("STOMCHAT_BOT_ID", 0)
    if endo_id and not stom_id:
        return True
    if stom_id and not endo_id:
        return False
    return "endo" in os.path.basename(os.path.dirname(os.path.abspath(__file__))).lower()


_IS_ENDO_BOT = _detect_is_endo_bot()

FALLBACK_BOT_ID = int(
    getattr(config, "BOT_ID", None)
    or _env_int("BOT_ID", 0)
    or (_env_int("ENDOCHAT_BOT_ID", 0) if _IS_ENDO_BOT else _env_int("STOMCHAT_BOT_ID", 0))
    or (8775535374 if _IS_ENDO_BOT else 9143871669)
)

# Имя, по которому бота зовут в группе, пока assistant.BOT_USERNAME не
# отрезолвился. До этого литерал был единственным работающим способом:
# соседняя проверка f"@{assistant.BOT_ID}" сравнивала текст с числовым id и
# не срабатывала никогда.
FALLBACK_BOT_USERNAME = (
    getattr(config, "BOT_USERNAME", None)
    or os.getenv("BOT_USERNAME")
    or (os.getenv("ENDOCHAT_BOT_USERNAME") if _IS_ENDO_BOT else os.getenv("STOMCHAT_BOT_USERNAME"))
    or ("endohelp_bot" if _IS_ENDO_BOT else "docendo_bot")
).lstrip("@").lower()
MIRROR_CHAT_ID = _env_int("MIRROR_CHAT_ID", 0) or None

OFFLINE_LIVE_GRACE_SECONDS = max(30, _env_int("BOT_OFFLINE_LIVE_GRACE_SECONDS", 120))
PM_CATCHUP_MAX_AGE_SECONDS = max(3600, _env_int("BOT_PM_CATCHUP_MAX_AGE_HOURS", 24) * 3600)
TELETHON_CATCHUP_WAIT_SECONDS = max(5, _env_int("BOT_TELETHON_CATCHUP_WAIT_SECONDS", 25))
BOT_GAP_PROBE_MAX_BATCHES = max(1, _env_int("BOT_GAP_PROBE_MAX_BATCHES", 30))

_PROCESSED_PM_ORDER = deque(maxlen=2000)
_PROCESSED_PM_SET = set()


def _mark_pm_processed(chat_id, msg_id):
    if chat_id is None or msg_id is None:
        return True
    key = (int(chat_id), int(msg_id))
    if key in _PROCESSED_PM_SET:
        return False
    if len(_PROCESSED_PM_ORDER) == _PROCESSED_PM_ORDER.maxlen:
        old = _PROCESSED_PM_ORDER[0]
        _PROCESSED_PM_SET.discard(old)
    _PROCESSED_PM_ORDER.append(key)
    _PROCESSED_PM_SET.add(key)
    return True


def _is_pm_processed(chat_id, msg_id):
    if chat_id is None or msg_id is None:
        return False
    return (int(chat_id), int(msg_id)) in _PROCESSED_PM_SET


# Гейт готовности старта: вне start_bot() равен None (тесты вызывают хендлеры напрямую
# без блокировок). Внутри start_bot() создаётся unset Event до подключения клиентов,
# чтобы catch_up() внутри Telethon _update_loop не диспатчил апдейты раньше init_assistant().
_STARTUP_READY_EVENT = None
_BOT_RUNTIME_ACTIVE = False
_STARTUP_CATCHUP_ACTIVE = False
_STARTUP_CATCHUP_DONE = False
_CLIENT_IS_BOT_DUPLICATE = False
_CAUGHT_UP_OFFLINE_VOICES = []
_CAUGHT_UP_OFFLINE_VOICE_IDS = set()
_SYNC_RECENT_LOCK = None


def _get_sync_recent_lock():
    global _SYNC_RECENT_LOCK
    if _SYNC_RECENT_LOCK is None:
        _SYNC_RECENT_LOCK = asyncio.Lock()
    return _SYNC_RECENT_LOCK


async def _wait_until_startup_ready():
    ev = _STARTUP_READY_EVENT
    if ev is None or ev.is_set():
        return
    try:
        await asyncio.wait_for(ev.wait(), timeout=START_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        logger.warning("Timed out waiting for startup ready gate in handler; proceeding")


def _message_age_seconds(msg_date, now_utc=None):
    if not msg_date:
        return None
    try:
        ref_now = now_utc or datetime.now(timezone.utc)
        if getattr(msg_date, "tzinfo", None) is not None:
            dt_utc = msg_date.astimezone(timezone.utc)
        else:
            dt_utc = msg_date.replace(tzinfo=timezone.utc)
        return (ref_now - dt_utc).total_seconds()
    except Exception:
        return None

HEALTH_CHECK_INTERVAL_SECONDS = _env_int("HEALTH_CHECK_INTERVAL_SECONDS", 300)
HEALTH_FAILURE_LIMIT = _env_int("HEALTH_FAILURE_LIMIT", 3)
SCHEDULER_STATE_PATH = os.getenv("SCHEDULER_STATE_PATH", "bot_state.json")
SUMMARY_STATUS_CHECK_SECONDS = _env_int("SUMMARY_STATUS_CHECK_SECONDS", 60)
# Терпение сторожа сводки обязано БЫТЬ БОЛЬШЕ самого долгого законного шага
# конвейера, иначе сторож стреляет в живую работу.
#
# Здесь стояло 1800, а генерации сводки разрешено GEMINI_GENERATION_TIMEOUT_SECONDS
# = 2100. Разбор путей: на одну попытку к провайдеру уходит timeout/3 = 700 с, и
# статус пишется ПЕРЕД каждой попыткой, поэтому при живом дочернем процессе
# разрыв между записями не превышает 700 с и сторож молчит. Но если ребёнок жив
# и молчит до первой попытки — завис на импорте или на DNS при создании
# клиента, — записей нет вовсе. Тогда на 1800 с сторож убивал процесс, хотя
# родитель отпустил бы вызов по своему таймауту на 2100 с и обработал отказ
# штатно: записал бы ошибку, снял флаг и вернул None. Вместо этого терялся
# дайджест И происходил перезапуск.
#
# Значение выведено из бюджета генерации, а не выбрано отдельным числом:
# разъехавшись, они вернут то же противоречие. Запас в 600 с покрывает
# публикацию (60 с), отправку по целям (90 с на цель) и закрепление (30 с).
# Сторож остаётся страховкой от настоящего зависания — просто перестаёт быть
# быстрее собственных таймаутов конвейера.
SUMMARY_STALE_SECONDS = summarizer.GEMINI_GENERATION_TIMEOUT_SECONDS + 600
START_TIMEOUT_SECONDS = 120
# Догоняющая синхронизация упирается в размер долга, а не в скорость сети.
# Порядок величины: по локальному снимку базы в чате около 228 сообщений в
# сутки, то есть неделя простоя — это порядка 1600 реплик, месяц — порядка 8000.
# Снимок локальный и может отставать от боевого, поэтому это оценка масштаба, а
# не факт о бое; сам вывод от неё не зависит.
#
# В прежние 300 с восемь тысяч укладывались только при 28 сообщениях в секунду.
# Не уложившись, синхронизация валила ВЕСЬ подъём: start.bat поднимал процесс
# заново, и так по кругу. Сообщения сохраняются по ходу, поэтому каждый заход
# продвигался, но снаружи это выглядит как «бот не запускается».
#
# Держать долгую синхронизацию безопасно: внутри цикла каждые 25 сообщений
# пишется heartbeat, и сторож видит процесс живым.
SYNC_HISTORY_TIMEOUT_SECONDS = 900
TELEGRAM_REQUEST_TIMEOUT_SECONDS = 60
# Автор сообщения — необязательное обогащение: при отказе в базу пишется
# "Unknown", и таких строк уже 917. Держать здесь общий таймаут в 60 с нельзя:
# пяти зависших запросов хватало, чтобы съесть весь бюджет подъёма.
SYNC_SENDER_TIMEOUT_SECONDS = 10
MEDIA_DOWNLOAD_TIMEOUT_SECONDS = 120
# Внешний потолок разбора снимка ОБЯЗАН вмещать внутренний бюджет каскада зрения,
# иначе резервные модели не пробуются никогда.
#
# Замер по константам vision.py и живому набору ключей: пул из трёх моделей
# перебирал ВСЕ ключи своего провайдера — 2 x 10 + 1 x 7 = 27 попыток по 33 с
# (запрос 30 плюс пауза троттлинга 3), до 891 с на один снимок. Потолок стоял
# 180 с, то есть в пять раз меньше: резервные модели каскада не пробовались
# никогда, а снимок после срабатывания внешнего таймаута получал в базе
# описание "-" — отметку «разобрано», — и второго шанса у него не было:
# get_pending_media_message_ids его больше не возвращает. Рентген коллеги
# терялся молча и навсегда.
#
# Поднимать потолок до 951 с было бы ХУЖЕ: воркер один, очередь на 128 снимков,
# и одно зависшее фото остановило бы разбор на четверть часа. Поэтому ограничен
# сам каскад — не более VISION_KEYS_PER_MODEL ключей на модель, — а потолок
# ВЫВЕДЕН из его фактического бюджета, а не задан отдельным числом: два
# независимых числа уже трижды за сессию разъезжались (test_budget_nesting.py).
# Запас 60 с — на подготовку снимка (до 45 с) и накладные.
MEDIA_ANALYSIS_TIMEOUT_SECONDS = max(
    180,
    _env_int("STOMCHAT_MEDIA_ANALYSIS_TIMEOUT_SECONDS", 0)
    or (vision.vision_cascade_budget_seconds() + 60),
)
MEDIA_FRAME_TIMEOUT_SECONDS = 60
MEDIA_WORKER_COUNT = max(1, _env_int("STOMCHAT_MEDIA_WORKERS", 1))
MEDIA_QUEUE_MAX_SIZE = max(MEDIA_WORKER_COUNT, _env_int("STOMCHAT_MEDIA_QUEUE_MAX", 128))
# Каталог общий на проект, объявлен в media_tools: его же используют
# уборщик, голосовой путь и медиа в личных сообщениях.
MEDIA_TEMP_DIR = media_temp_dir
MEDIA_RECOVERY_LIMIT = max(0, _env_int("STOMCHAT_MEDIA_RECOVERY_LIMIT", 5))
# Как часто доливать неразобранные снимки в очередь. Догон был однократным — при
# 745 накопленных и пяти за запуск это порядка 372 суток (14 перезапусков за 35
# суток по журналу), то есть практически никогда. Пятнадцать минут выбраны по
# пропускной способности: воркер один, разбор снимка десятки секунд, за такт
# уходит не больше MEDIA_RECOVERY_LIMIT — накопленное сходится за сутки-двое, а
# не за год, и очередь при этом не забивается.
MEDIA_RECOVERY_INTERVAL_SECONDS = max(60, _env_int("STOMCHAT_MEDIA_RECOVERY_INTERVAL", 1800))
# Отметка «файл до Vision не дошёл». Пустое media_description означает «ещё не
# разбирали», и строка с ним возвращается из get_pending_media_message_ids на
# каждом запуске. Любое непустое значение снимает её с догона; отдельный текст
# (а не общее "-") нужен, чтобы отказ скачивания отличался в базе от отказа
# самого разбора.
MEDIA_UNAVAILABLE_MARK = "[медиа — файл не получен]"
MEDIA_BOT_SKIP_MARK = "[медиа — сообщение бота]"
_media_queue = None
_media_worker_tasks = []
_pending_albums = {}
_pending_album_reply_to_bot = set()
# [SYS-03 FIX] Tracks already-processed album IDs to prevent late-arriving frames
# from spawning a second analysis task or being silently erased by the first task's finally block.
try:
    from cachetools import TTLCache as _TTLCache
    _processed_album_ids = _TTLCache(maxsize=1000, ttl=300)
except ImportError:
    _processed_album_ids = {}

# Что уже поставлено в очередь разбора В ЭТОМ процессе.
#
# Догон при старте (recover_pending_media_analysis) ищет в базе медиа с пустым
# media_description, а описание пишется только ПОСЛЕ разбора. Поэтому пять
# свежих снимков, которые sync_history поставил в очередь секунду назад, для
# догона выглядят необработанными — и он ставил ТЕ ЖЕ САМЫЕ ещё раз. Разбор
# идёт через платный Vision: на каждом рестарте до MEDIA_RECOVERY_LIMIT (5)
# снимков оплачивались дважды.
#
# Ограничение по длине как у HANDLED_CALLBACK_IDS: без него набор растёт на
# каждое медиа за всё время жизни процесса.
_QUEUED_MEDIA_IDS = set()
_QUEUED_MEDIA_ORDER = deque(maxlen=512)


def _remember_queued_media(msg_ids):
    for queued_id in msg_ids:
        if queued_id is None or queued_id in _QUEUED_MEDIA_IDS:
            continue
        if len(_QUEUED_MEDIA_ORDER) == _QUEUED_MEDIA_ORDER.maxlen:
            _QUEUED_MEDIA_IDS.discard(_QUEUED_MEDIA_ORDER[0])
        _QUEUED_MEDIA_ORDER.append(queued_id)
        _QUEUED_MEDIA_IDS.add(queued_id)


# Голосовые, которые в ЭТОМ процессе уже расшифрованы или уже отданы в
# расшифровку. Отдельно от PROCESSED_MSG_IDS: тот считает обработанные АПДЕЙТЫ, а
# здесь важно другое — одно голосовое не должно уехать в Whisper дважды. Теперь
# на него смотрят два пути (живой обработчик и догон офлайн-окна), и без общей
# отметки повторная доставка апдейта или второй проход синхронизации означали бы
# второй платный вызов И вторую «🎤 Транскрипцию» в чате.
#
# Ограничение по длине как у _QUEUED_MEDIA_IDS: без него набор растёт на каждое
# голосовое за всё время жизни процесса.
_TRANSCRIBED_MSG_IDS = set()
_TRANSCRIBED_ORDER = deque(maxlen=512)


def _remember_transcribed(msg_id):
    if msg_id is None or msg_id in _TRANSCRIBED_MSG_IDS:
        return
    if len(_TRANSCRIBED_ORDER) == _TRANSCRIBED_ORDER.maxlen:
        _TRANSCRIBED_MSG_IDS.discard(_TRANSCRIBED_ORDER[0])
    _TRANSCRIBED_ORDER.append(msg_id)
    _TRANSCRIBED_MSG_IDS.add(msg_id)


async def get_my_id():
    global MY_ID
    me = None
    if not _CLIENT_IS_BOT_DUPLICATE:
        try:
            me = await asyncio.wait_for(client.get_me(), timeout=TELEGRAM_REQUEST_TIMEOUT_SECONDS)
        except Exception:
            me = None
    if me is None or getattr(me, "bot", False) is True:
        try:
            bot_me = await asyncio.wait_for(bot_client.get_me(), timeout=TELEGRAM_REQUEST_TIMEOUT_SECONDS)
            if bot_me is not None:
                me = bot_me
        except Exception:
            if me is None:
                raise
    MY_ID = me.id
    # Меняем на числовой ID только если в конфиге реально написано 'me'
    if str(config.REPORT_CHAT_ID).lower() == 'me':
        config.REPORT_CHAT_ID = MY_ID
        logger.info(f"✅ Отчеты будут слаться в личку (ID: {MY_ID})")
    else:
        # Если там число (ID группы), преобразуем в int для надежности
        config.REPORT_CHAT_ID = int(config.REPORT_CHAT_ID)
        logger.info(f"✅ Отчеты будут слаться в группу: {config.REPORT_CHAT_ID}")
last_summary_time = datetime.now()

def parse_state_date(value):
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return None

SCHEDULER_STATE_BAK_PATH = SCHEDULER_STATE_PATH + ".bak"

# Сколько дней хранить отметки о доставке отчётов. Корзины накапливались с
# первого запуска и не чистились никогда: на момент правки их 22 с 22 мая.
# Роста немного, но файл решает, отправлять ли дайджест, и разрастаться ему
# незачем.
SCHEDULER_DELIVERY_RETENTION_DAYS = 30


def _read_scheduler_file(path):
    try:
        with open(path, "r", encoding="utf-8") as state_file:
            data = json.load(state_file)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        # ValueError, а не только JSONDecodeError: повреждённый файл ловится и
        # раньше разбора JSON — UnicodeDecodeError летит из самого чтения, если
        # в файле оказались невалидные байты. Прежний перехват его пропускал,
        # и вместо отката на резервную копию падал весь цикл планировщика.
        return None


def load_scheduler_state_raw():
    # Этот файл — единственное, что помнит, ушёл ли сегодняшний дайджест.
    # Пустой или обрезанный файл читается как «ничего не отправляли», и отчёт
    # уходит в чат ВТОРОЙ раз, поэтому при неудаче пробуем резервную копию.
    state = _read_scheduler_file(SCHEDULER_STATE_PATH)
    if state is None:
        state = _read_scheduler_file(SCHEDULER_STATE_BAK_PATH)
        if state is not None:
            logger.warning("scheduler state unreadable, recovered from %s", SCHEDULER_STATE_BAK_PATH)
    return state or {}


def _prune_deliveries(deliveries):
    """Отметки доставки старше SCHEDULER_DELIVERY_RETENTION_DAYS не нужны."""
    if not isinstance(deliveries, dict):
        return {}
    cutoff = datetime.now().date() - timedelta(days=SCHEDULER_DELIVERY_RETENTION_DAYS)
    kept = {}
    for bucket_name, value in deliveries.items():
        bucket_date = parse_state_date(bucket_name.split(":", 1)[-1])
        if bucket_date is None or bucket_date >= cutoff:
            kept[bucket_name] = value
    return kept

def load_scheduler_state():
    state = load_scheduler_state_raw()
    if not state:
        return None, None

    return (
        parse_state_date(state.get("last_daily_date")),
        parse_state_date(state.get("last_weekly_date")),
    )

_SCHEDULER_UNSET = object()


def load_backup_scheduler_date():
    state = load_scheduler_state_raw()
    if not state:
        return None
    return parse_state_date(state.get("last_backup_date"))


def save_scheduler_state(last_daily_date, last_weekly_date, deliveries=None, last_backup_date=_SCHEDULER_UNSET):
    raw_state = load_scheduler_state_raw()
    if deliveries is None:
        deliveries = raw_state.get("deliveries", {})
    if last_backup_date is _SCHEDULER_UNSET:
        backup_iso = raw_state.get("last_backup_date")
    elif last_backup_date is None:
        backup_iso = None
    elif hasattr(last_backup_date, "isoformat"):
        backup_iso = last_backup_date.isoformat()
    else:
        backup_iso = str(last_backup_date)
    state = {
        "last_daily_date": last_daily_date.isoformat() if last_daily_date else None,
        "last_weekly_date": last_weekly_date.isoformat() if last_weekly_date else None,
        "last_backup_date": backup_iso,
        "deliveries": _prune_deliveries(deliveries),
    }
    temp_path = SCHEDULER_STATE_PATH + ".tmp"
    try:
        # os.replace атомарна, но без fsync содержимое временного файла может не
        # дойти до диска раньше переименования: после сбоя питания на месте
        # состояния оказывается пустой файл, «дайджест не отправлялся», и отчёт
        # уходит в чат второй раз. Та же связка, что уже стоит в
        # assistant.save_state: временный файл, fsync, замена, резервная копия.
        with open(temp_path, "w", encoding="utf-8") as state_file:
            json.dump(state, state_file, ensure_ascii=False, indent=2)
            state_file.flush()
            os.fsync(state_file.fileno())
        if os.path.exists(SCHEDULER_STATE_PATH):
            try:
                os.replace(SCHEDULER_STATE_PATH, SCHEDULER_STATE_BAK_PATH)
            except OSError as backup_err:
                logger.warning("scheduler state backup failed: %s", backup_err)
        os.replace(temp_path, SCHEDULER_STATE_PATH)
        return True
    except OSError as write_err:
        # Молча провалить запись нельзя: в памяти день уже помечен отправленным,
        # а после перезапуска отчёт уйдёт повторно.
        logger.error("SCHEDULER STATE NOT SAVED: %s — отчёт может уйти повторно", write_err)
        try:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        except OSError:
            pass
        return False

def target_delivery_key(chat_id, topic_id):
    topic = "main" if topic_id is None else str(topic_id)
    return f"{chat_id}:{topic}"

def delivery_bucket(report_kind, report_date):
    return f"{report_kind}:{report_date.isoformat()}"

def load_sent_targets(report_kind, report_date):
    deliveries = load_scheduler_state_raw().get("deliveries", {})
    bucket = deliveries.get(delivery_bucket(report_kind, report_date), {})
    if not isinstance(bucket, dict):
        return set()
    return {target_key for target_key, value in bucket.items() if value}

def mark_target_delivered(report_kind, report_date, target_key, last_daily_date, last_weekly_date, message_id=None):
    state = load_scheduler_state_raw()
    deliveries = state.get("deliveries", {})
    if not isinstance(deliveries, dict):
        deliveries = {}
    bucket_name = delivery_bucket(report_kind, report_date)
    bucket = deliveries.setdefault(bucket_name, {})
    bucket[target_key] = {
        "delivered_at": datetime.now().isoformat(timespec="seconds"),
        "message_id": message_id,
    }
    save_scheduler_state(last_daily_date, last_weekly_date, deliveries)


def save_backup_scheduler_date(last_backup_date):
    last_daily_date, last_weekly_date = load_scheduler_state()
    return save_scheduler_state(last_daily_date, last_weekly_date, last_backup_date=last_backup_date)

def parse_status_utc(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).astimezone(timezone.utc)
    except ValueError:
        return None

def _collect_runtime_telemetry_sync():
    """
    Собирает метрики памяти/потоков/хендлов процесса вне asyncio event loop.

    КРИТИЧНО ДЛЯ WINDOWS:
    psutil.Process.open_files() на Windows вызывает NtQueryObject /
    NtQueryInformationFile по всем хендлам процесса и намертво зависает в ядре
    (или вешает поток на 18+ с) на синхронных именованных пайпах.
    По умолчанию на win32 вместо open_files() берём безопасный O(1) num_handles().
    """
    if psutil is None:
        return None
    process = psutil.Process(os.getpid())
    info = process.memory_info()
    private_bytes = getattr(info, "private", None)
    if private_bytes is None:
        try:
            full_info = process.memory_full_info()
            private_bytes = (
                getattr(full_info, "private", None)
                or getattr(full_info, "uss", None)
                or getattr(info, "rss", 0)
            )
        except Exception:
            private_bytes = getattr(info, "rss", 0)
    if sys.platform == "win32" and os.getenv("STOMCHAT_TELEMETRY_OPEN_FILES") != "1":
        open_files = -1
    else:
        try:
            open_files = len(process.open_files())
        except Exception:
            open_files = -1
    try:
        num_handles = process.num_handles() if hasattr(process, "num_handles") else -1
    except Exception:
        num_handles = -1
    return {
        "pid": os.getpid(),
        "rss_mb": getattr(info, "rss", 0) / 1024 / 1024,
        "private_mb": (private_bytes or 0) / 1024 / 1024,
        "vms_mb": getattr(info, "vms", 0) / 1024 / 1024,
        "threads": process.num_threads(),
        "open_files": open_files,
        "handles": num_handles,
    }


async def runtime_telemetry_task():
    last_daily_cleanup_mono = None
    while True:
        try:
            runtime_guard.write_heartbeat("runtime_telemetry")
            if psutil is None:
                logger.info("runtime_memory psutil_unavailable")
            else:
                metrics = await asyncio.wait_for(
                    asyncio.to_thread(_collect_runtime_telemetry_sync),
                    timeout=5.0,
                )
                if metrics is None:
                    logger.info("runtime_memory psutil_unavailable")
                else:
                    logger.info(
                        "runtime_memory pid=%s rss_mb=%.2f private_mb=%.2f vms_mb=%.2f threads=%s open_files=%s handles=%s",
                        metrics["pid"],
                        metrics["rss_mb"],
                        metrics["private_mb"],
                        metrics["vms_mb"],
                        metrics["threads"],
                        metrics["open_files"],
                        metrics["handles"],
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("runtime_memory_error %s: %r", type(exc).__name__, exc)
        try:
            await asyncio.wait_for(database.cleanup_stale_interactive_states(), timeout=30.0)
        except asyncio.CancelledError:
            raise
        except Exception as st_err:
            logger.warning("cleanup_stale_interactive_states error: %s", st_err)
        now_mono = time.monotonic()
        if last_daily_cleanup_mono is None or (now_mono - last_daily_cleanup_mono) >= 86400.0:
            last_daily_cleanup_mono = now_mono
            if hasattr(database, "cleanup_old_outbox_messages"):
                try:
                    removed_outbox = await asyncio.wait_for(database.cleanup_old_outbox_messages(days=14), timeout=30.0)
                    if removed_outbox:
                        logger.info("cleanup_old_outbox_messages: removed %s old rows", removed_outbox)
                except asyncio.CancelledError:
                    raise
                except Exception as outbox_err:
                    logger.warning("cleanup_old_outbox_messages error: %s", outbox_err)
            if hasattr(database, "cleanup_orphaned_quiz_configs"):
                try:
                    await asyncio.wait_for(database.cleanup_orphaned_quiz_configs(), timeout=30.0)
                except asyncio.CancelledError:
                    raise
                except Exception as quiz_err:
                    logger.warning("cleanup_orphaned_quiz_configs error: %s", quiz_err)
        try:
            await asyncio.wait_for(asyncio.to_thread(cleanup_temp_media), timeout=30.0)
        except asyncio.CancelledError:
            raise
        except Exception as tmp_err:
            logger.warning("cleanup_temp_media error: %s", tmp_err)
        await asyncio.sleep(900)


TEMP_MEDIA_MAX_AGE_SECONDS = 6 * 3600


def cleanup_temp_media(max_age_seconds=TEMP_MEDIA_MAX_AGE_SECONDS):
    """
    Подметает temp_media от файлов, переживших свою обработку.

    Штатные пути уборки есть, но они не покрывают обрыв download_media по
    таймауту (файл уже создан, а путь наверх не вернулся), падение извлечения
    кадра и убийство процесса сторожем. Чистки по расписанию не было вообще:
    на момент добавления в каталоге лежало 69 файлов на 43.6 МБ, включая
    13 нулевых, самый старый — почти полугодовой давности.

    Уборка по возрасту, а не по имени: так покрываются все пути утечки сразу,
    и активная обработка не задевается — 6 часов сильно больше любого таймаута.
    """
    removed = 0
    freed = 0
    try:
        # Каталог берём из MEDIA_TEMP_DIR, а не из литерала. Переменная
        # STOMCHAT_MEDIA_TEMP_DIR соблюдалась ТОЛЬКО на скачивании: уборщик
        # подметал пустой "temp_media", а файлы копились в настроенном каталоге
        # вечно — вместе с обрывками скачиваний и голосовыми.
        if not os.path.isdir(MEDIA_TEMP_DIR):
            return 0
        cutoff = time.time() - max_age_seconds
        for name in os.listdir(MEDIA_TEMP_DIR):
            path = os.path.join(MEDIA_TEMP_DIR, name)
            try:
                if not os.path.isfile(path) or os.path.getmtime(path) > cutoff:
                    continue
                size = os.path.getsize(path)
                os.remove(path)
                removed += 1
                freed += size
            except OSError:
                # Файл может быть занят активной обработкой — заберём в следующий раз.
                continue
    except Exception as exc:
        logger.warning("temp_media_cleanup_error %s", exc)
    if removed:
        logger.info(f"temp_media cleanup: removed {removed} stale files, freed {freed/1e6:.1f} MB")
    return removed


async def _flush_telethon_session_state(cli):
    """Сбрасывает pts/channel_pts Telethon на диск, чтобы при крэше не терять прогресс catch-up."""
    if not isinstance(cli, TelegramClient):
        return
    try:
        save_fn = getattr(cli, "_save_states_and_entities", None)
        if callable(save_fn):
            res = save_fn()
            if inspect.isawaitable(res):
                await asyncio.wait_for(res, timeout=5.0)
        sess = getattr(cli, "session", None)
        if sess is not None and callable(getattr(sess, "save", None)):
            sess.save()
    except Exception as exc:
        logger.debug("Telethon session state flush skipped: %s", exc)


async def heartbeat_task():
    # Единственный фоновый цикл, у которого не было try/except (остальные
    # обёрнуты). write_heartbeat делает os.replace и на Windows ловит
    # PermissionError, если файл в этот момент держит антивирус/индексатор;
    # после 5 ретраев он поднимает OSError. Таск умирал навсегда, heartbeat
    # переставал обновляться, и через WATCHDOG_STALE_SECONDS сторож убивал
    # процесс — как правило, посреди генерации саммари или анализа снимка.
    last_sync_mark_mono = 0.0
    while True:
        try:
            runtime_guard.write_heartbeat("heartbeat")
            now_mono = time.monotonic()
            if _STARTUP_CATCHUP_DONE and (now_mono - last_sync_mark_mono) >= 60.0:
                last_sync_mark_mono = now_mono
                await database.set_sync_state("last_healthy_online_utc", runtime_guard.utc_now_text())
                await _flush_telethon_session_state(bot_client)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"Heartbeat write failed, continuing: {e}")
        await asyncio.sleep(runtime_guard.HEARTBEAT_INTERVAL_SECONDS)

async def summary_watchdog_task():
    while True:
        await asyncio.sleep(SUMMARY_STATUS_CHECK_SECONDS)
        try:
            status = runtime_guard.read_summary_status()
            if not status.get("active"):
                continue

            kind = status.get("kind")
            summary_kinds = getattr(runtime_guard, "SUMMARY_KINDS", frozenset({"daily", "weekly", "group_summary"}))

            # Сторож саммари обязан охранять ТОЛЬКО сводки (daily, weekly, group_summary).
            # Диалоговые и сервисные задачи (pm_chat, triage, poll_content_gen и т.д.)
            # не должны валить бота при зависании или ретраях.
            if kind not in summary_kinds:
                updated_at = parse_status_utc(status.get("utc"))
                if updated_at:
                    age = (datetime.now(timezone.utc) - updated_at).total_seconds()
                    if age > 600:
                        logger.warning(
                            "summary_watchdog: stale non-summary status cleared (kind=%s stage=%s age=%.1fs pid=%s)",
                            kind, status.get("stage"), age, status.get("pid"),
                        )
                        runtime_guard.clear_summary_status(f"stale_{kind}")
                continue

            updated_at = parse_status_utc(status.get("utc"))
            if not updated_at:
                continue

            age = (datetime.now(timezone.utc) - updated_at).total_seconds()
            if age <= SUMMARY_STALE_SECONDS:
                continue

            # Проверка живости процесса: если отметка оставлена мертвым PID от прошлого запуска
            status_pid = status.get("pid")
            current_pid = os.getpid()
            if status_pid and status_pid != current_pid:
                pid_alive = False
                try:
                    import psutil
                    pid_alive = psutil.pid_exists(status_pid)
                except Exception:
                    try:
                        os.kill(status_pid, 0)
                        pid_alive = True
                    except (OSError, ProcessLookupError):
                        pid_alive = False
                if not pid_alive:
                    logger.warning(
                        "summary_watchdog: stale summary status from dead process pid=%s cleared without restart (kind=%s age=%.1fs)",
                        status_pid, kind, age,
                    )
                    runtime_guard.clear_summary_status("dead_pid_summary")
                    continue

            logger.error(
                "summary watchdog forcing restart: stage=%s kind=%s chat=%s age=%.1fs status=%s",
                status.get("stage"),
                status.get("kind"),
                status.get("chat_id"),
                age,
                status,
            )
            runtime_guard.dump_runtime_state("summary_watchdog_stale")
            os._exit(79)
        except Exception:
            logger.exception("summary watchdog failed")


def _clear_active_summary_status(reason: str = "summary_batch_done") -> None:
    """Сбрасывает активный флаг summary_status после завершения/падения рассылки или теста."""
    try:
        status = runtime_guard.read_summary_status()
        if status.get("active"):
            runtime_guard.clear_summary_status(reason)
    except Exception:
        pass

# Час, с которого начинается дневное окно. Он НЕ независим от
# config.REPORT_HOUR: пока это были две несвязанные константы, стык окон
# держался на совпадении чисел. При REPORT_HOUR=22 (текущий бой) окна
# перекрываются на 2 часа — по локальному снимку это 15.8% трафика, то есть
# вечер уходит в дайджест ДВАЖДЫ, но не теряется. А при REPORT_HOUR меньше 20
# (в config.example.py стоит 0) между выпусками возникает дыра: окно кончается в
# REPORT_HOUR, а следующее начинается только в 20:00 того же дня — до 20 часов
# переписки в сутки не попадают ни в один выпуск. daily_window_start() связывает
# их через last_sent_date, поэтому дыра закрывается при любом REPORT_HOUR.
DIGEST_WINDOW_START_HOUR = 20

# Насколько глубоко догоняем пропущенные выпуски. Без ограничения месяц простоя
# уехал бы одним запросом в промпт: по локальному снимку это порядка 8000
# сообщений против 228 в обычные сутки (худшая измеренная тройка дней — 1458).
# Ограничение делает потерю видимой в журнале вместо того, чтобы отдать
# генерации заведомо неподъёмный лог; за пределами трёх суток период всё равно
# покрывает недельный отчёт.
DIGEST_CATCHUP_MAX_DAYS = 3

WEEKLY_REPORT_HOUR = 10
WEEKLY_WINDOW_DAYS = 7
# Догон недельного отчёта тоже ограничен: 10 суток вместо 7 — это запас на
# пропущенный понедельник, а не бесконечное окно.
WEEKLY_CATCHUP_MAX_DAYS = 10
# Двух выпусков за трое суток быть не должно. Без этой границы догон, отработав
# в воскресенье, выпускал бы вторую газету в понедельник — на почти том же
# материале и с отдельной страницей Telegraph.
WEEKLY_MIN_GAP_DAYS = 3


def daily_window_start(now, last_sent_date):
    """
    Нижняя граница окна дневного дайджеста.

    Раньше она считалась только от now: «(now - 1 день) в 20:00». Пока выпуски
    идут каждый день, этого хватает, но last_sent_date хранится ровно для
    другого случая — пропущенного дня. Если вчерашний дайджест не ушёл (бот
    лежал, цель отвалилась, сообщений было меньше порога), то сегодняшнее окно
    всё равно начиналось с 20:00 вчера, и промежуток от конца последнего выпуска
    (позавчера, REPORT_HOUR) до вчерашних 20:00 — порядка 22 часов — не попадал
    НИ В ОДИН выпуск. Добор по is_summarized этого не спасает: он включается
    только когда в окне меньше min_count сообщений, и берёт лишь недостачу.

    Границы остаются наивными локальными: в UTC их переводит database._date_text,
    и подменять эту трактовку здесь нельзя.
    """
    base_start = (now - timedelta(days=1)).replace(
        hour=DIGEST_WINDOW_START_HOUR, minute=0, second=0, microsecond=0
    )
    if not last_sent_date:
        return base_start
    # Прошлый выпуск закончился не раньше REPORT_HOUR своего дня — оттуда и
    # продолжаем. Небольшое перекрытие лучше пропуска: повтор врачи увидят,
    # потерянные сутки — нет.
    resume_from = datetime.combine(last_sent_date, datetime.min.time()).replace(
        hour=int(config.REPORT_HOUR) % 24
    )
    floor_start = now - timedelta(days=DIGEST_CATCHUP_MAX_DAYS)
    return max(floor_start, min(base_start, resume_from))


def weekly_report_due(now, last_weekly_date):
    """
    Пора ли выпускать недельный отчёт.

    Условие было только «понедельник, 10:00, сегодня ещё не отправляли».
    Пропущенный понедельник — упавший бот, недоставленная цель — терял выпуск
    НАВСЕГДА: следующий понедельник берёт окно в 7 дней и до пропущенной недели
    не достаёт. last_weekly_date хранится в том же файле состояния, что и
    дневная дата, и здесь он и нужен.
    """
    if now.hour < WEEKLY_REPORT_HOUR:
        return False
    if last_weekly_date == now.date():
        return False
    if last_weekly_date is not None and (now.date() - last_weekly_date).days < WEEKLY_MIN_GAP_DAYS:
        return False
    if now.weekday() == 0:
        return True
    # Догон: неделя с последнего выпуска прошла, а понедельника мы не увидели.
    if last_weekly_date is None:
        return False
    return (now.date() - last_weekly_date).days >= WEEKLY_WINDOW_DAYS


def weekly_window_start(now, last_weekly_date):
    """Нижняя граница недельного окна — с догоном по last_weekly_date."""
    base_start = now - timedelta(days=WEEKLY_WINDOW_DAYS)
    if not last_weekly_date:
        return base_start
    resume_from = datetime.combine(last_weekly_date, datetime.min.time()).replace(
        hour=WEEKLY_REPORT_HOUR
    )
    floor_start = now - timedelta(days=WEEKLY_CATCHUP_MAX_DAYS)
    return max(floor_start, min(base_start, resume_from))


def resolve_report_targets():
    """Цели рассылки из конфига — с громким отказом вместо молчаливого нуля.

    Прежде здесь стоял голый `except: targets = []`. Любая ошибка — и планировщик
    поднимался с нулём целей: в журнале бодрое «Планировщик активен. Целей: 0»,
    а ни один врач не получал ни дайджеста, ни недельной сводки, и узнать об этом
    было неоткуда. Ошибку формы конфиг вообще не ловит: `json.loads` на
    `REPORT_TARGETS={"chat_id": -100}` отдаёт валидный dict, а не список.
    """
    # Формат в .env: REPORT_TARGETS=[{"chat_id": -100123, "topic_id": null}, {"chat_id": -100456, "topic_id": 390}]
    try:
        raw = config.REPORT_TARGETS
    except Exception as exc:
        logger.error(
            "REPORT_TARGETS не прочитан (%s: %s) — ни дайджест, ни недельная "
            "сводка не уйдут НИКОМУ",
            type(exc).__name__, exc, exc_info=True,
        )
        return []

    if not isinstance(raw, list):
        logger.error(
            "REPORT_TARGETS не список, а %s — рассылка не уйдёт НИКОМУ. "
            'Ожидается [{"chat_id": -100123, "topic_id": null}]',
            type(raw).__name__,
        )
        return []

    targets = []
    for position, target in enumerate(raw):
        # Битая цель уносила ВСЮ рассылку: в `.test` обработчике элемент-строка
        # падал на `target.get` с AttributeError. Пропускаем ровно её, остальные
        # чаты сводку получают.
        if isinstance(target, int):
            target = {"chat_id": target, "topic_id": None}
        elif not isinstance(target, dict) or "chat_id" not in target:
            logger.error(
                "REPORT_TARGETS[%d] пропущен (%r): нет chat_id — этот чат "
                "сводок не получит",
                position, target,
            )
            continue
        targets.append(target)

    if raw and not targets:
        logger.error(
            "REPORT_TARGETS: все %d целей битые — рассылка не уйдёт НИКОМУ",
            len(raw),
        )
    return targets


# [SYS-RESILIENCE] Защита от шторма ретраев планировщика (макс 3 попытки на дату, затем откладывание на 2+ часа)
summary_fail_count = {}
summary_retry_after = {}


def _handle_summary_failure(kind: str, current_dt: datetime):
    cur_date = current_dt.date()
    k_key = (kind, cur_date)
    cnt = summary_fail_count.get(k_key, 0) + 1
    summary_fail_count[k_key] = cnt
    summary_fail_count[kind] = cnt
    summary_fail_count[cur_date] = summary_fail_count.get(cur_date, 0) + 1

    if cnt >= 3:
        retry_at = current_dt + timedelta(hours=2)
        summary_retry_after[k_key] = retry_at
        summary_retry_after[kind] = retry_at
        summary_retry_after[cur_date] = retry_at
        logger.critical(
            "🚨 CRITICAL: Рассылка %s завершилась сбоем %d раз на дату %s! "
            "Превышен лимит (3 попытки на дату). Следующая попытка отложена минимум на 2 часа до %s во избежание исчерпания суточных квот RPD.",
            kind.upper(), cnt, cur_date, retry_at
        )
    else:
        logger.warning(
            "⚠️ Рассылка %s завершилась сбоем (попытка %d/3) на дату %s.",
            kind.upper(), cnt, cur_date
        )


def _clear_summary_failure(kind: str, current_dt: datetime):
    cur_date = current_dt.date()
    summary_fail_count.pop((kind, cur_date), None)
    summary_fail_count.pop(kind, None)
    summary_retry_after.pop((kind, cur_date), None)
    summary_retry_after.pop(kind, None)


UNREACHABLE_REPORT_TARGET_TTL_SECONDS = 12 * 3600  # 12 часов: без спама каждые 10 мин, но восстановится при добавлении бота
_UNREACHABLE_REPORT_TARGETS = {}  # chat_id -> {"reason": str, "ts": float}
_DEAD_BACKUP_TARGETS = set()  # {(chat_id, reason)} — постоянно недоступные получатели бекапа до перезапуска

_PERMANENT_DEAD_BACKUP_ERROR_NAMES = frozenset({
    "InputUserDeactivatedError",
    "UserDeactivatedError",
    "PeerIdInvalidError",
})


def _is_dead_backup_error(exc: BaseException) -> bool:
    """True для навсегда недействительного получателя бекапа (аккаунт удалён / peer не существует)."""
    if exc is None:
        return False
    mro_names = {cls.__name__ for cls in type(exc).__mro__}
    if mro_names & _PERMANENT_DEAD_BACKUP_ERROR_NAMES:
        return True
    err_low = str(exc).lower()
    return any(marker in err_low for marker in (
        "could not find the input entity",
        "user is deactivated",
    ))


def _is_dead_backup_target(chat_id) -> bool:
    try:
        cid = int(chat_id)
    except (TypeError, ValueError):
        cid = chat_id
    return any(entry_cid == cid for entry_cid, _ in _DEAD_BACKUP_TARGETS)


def _record_dead_backup_target(chat_id, exc: BaseException, context_label: str = "daily_backup") -> None:
    try:
        cid = int(chat_id)
    except (TypeError, ValueError):
        cid = chat_id
    if _is_dead_backup_target(cid):
        return
    reason = f"{type(exc).__name__}: {exc}"[:160]
    _DEAD_BACKUP_TARGETS.add((cid, reason))
    logger.warning(
        "🗄️ Получатель бекапа БД chat_id=%s постоянно недоступен (%s) — "
        "исключён из повторных автопопыток до перезапуска (%s).",
        cid,
        reason,
        context_label,
    )


def _are_daily_polls_enabled() -> bool:
    """True только когда ежедневные опросы явно разрешены и summon-only режим выключен."""
    return (
        bool(getattr(config, "ENABLE_DAILY_POLLS", True))
        and bool(getattr(config, "POLL_PROD_ENABLED", False))
        and not bool(getattr(config, "SUMMON_ONLY_GROUP_MODE", False))
    )

_PERMANENT_TARGET_ERROR_NAMES = frozenset({
    "ChannelPrivateError",
    "ChatWriteForbiddenError",
    "ChatAdminRequiredError",
    "UserBannedInChannelError",
    "ChannelInvalidError",
    "PeerIdInvalidError",
    "ChatIdInvalidError",
    "UserIsBlockedError",
    "InputUserDeactivatedError",
})


def is_permanent_report_target_error(exc: BaseException) -> bool:
    """True для терминальной ошибки доступа/отсутствия бота в чате назначения."""
    if exc is None:
        return False
    mro_names = {cls.__name__ for cls in type(exc).__mro__}
    if mro_names & _PERMANENT_TARGET_ERROR_NAMES:
        return True
    err_low = str(exc).lower()
    return any(marker in err_low for marker in (
        "could not find the input entity",
        "cannot find any entity corresponding to",
        "channel is private",
        "chat_write_forbidden",
        "chat write forbidden",
        "user banned in channel",
        "bot was blocked by the user",
        "bot can't initiate conversation with a user",
        "user is deactivated",
    ))


def _is_report_target_temporarily_unreachable(chat_id, now_ts: float = None) -> bool:
    entry = _UNREACHABLE_REPORT_TARGETS.get(chat_id)
    if not entry:
        return False
    cur = time.time() if now_ts is None else now_ts
    if cur - entry.get("ts", 0.0) >= UNREACHABLE_REPORT_TARGET_TTL_SECONDS:
        _UNREACHABLE_REPORT_TARGETS.pop(chat_id, None)
        return False
    return True


def _mark_report_target_unreachable(chat_id, exc: BaseException, context_label: str = "scheduler") -> None:
    if "backup" in str(context_label).lower() and _is_dead_backup_error(exc):
        _record_dead_backup_target(chat_id, exc, context_label=context_label)
        _UNREACHABLE_REPORT_TARGETS[chat_id] = {
            "reason": f"{type(exc).__name__}: {exc}"[:200],
            "ts": time.time(),
        }
        return
    already = _is_report_target_temporarily_unreachable(chat_id)
    err_summary = f"{type(exc).__name__}: {exc}"
    _UNREACHABLE_REPORT_TARGETS[chat_id] = {
        "reason": err_summary[:200],
        "ts": time.time(),
    }
    if not already:
        logger.warning(
            "⚠️ Цель %s (chat_id=%s) постоянно недоступна (%s) — бот не добавлен в чат или нет прав на запись. "
            "Цель исключена из автопопыток на 12 ч, чтобы не блокировать отчёты в основной чат и не спамить логи.",
            context_label,
            chat_id,
            err_summary[:180],
        )


async def _probe_report_target_reachable(bot_client, chat_id, context_label: str = "scheduler") -> bool:
    """Проверяет доступность чата цели до генерации/отправки, чтобы не тратить квоты и не спамить логи."""
    if _is_report_target_temporarily_unreachable(chat_id):
        return False
    get_ent = getattr(bot_client, "get_input_entity", None)
    if callable(get_ent):
        try:
            res = get_ent(chat_id)
            if inspect.isawaitable(res):
                await asyncio.wait_for(res, timeout=10.0)
        except Exception as exc:
            if is_permanent_report_target_error(exc):
                _mark_report_target_unreachable(chat_id, exc, context_label=context_label)
                return False
    return True


async def scheduler_task(bot_client):
    """Рассылка по всем целям из конфига."""
    targets = resolve_report_targets()

    logger.info(f"📅 Планировщик активен. Целей: {len(targets)}")
    last_sent_date, last_weekly_date = load_scheduler_state()
    # Кэш сгенерированного дайджеста живёт МЕЖДУ кругами цикла, а не внутри
    # одного: см. комментарий на присваивании generated_cache ниже.
    daily_cache_date = None
    daily_cache_text = None
    weekly_cache_date = None
    weekly_cache_text = None
    daily_poll_cached_date = None
    daily_poll_cached_payload = None

    while True:
        try:
            now = assistant.get_msk_now()

            # 1. ЕЖЕДНЕВНЫЙ ДАЙДЖЕСТ (Daily)
            daily_key = ("daily", now.date())
            daily_retry_time = summary_retry_after.get(daily_key) or summary_retry_after.get("daily")
            daily_backoff_active = daily_retry_time and now < daily_retry_time

            # Проверка времени (REPORT_HOUR) и того, что сегодня еще не отправляли
            if now.hour >= config.REPORT_HOUR and last_sent_date != now.date() and not daily_backoff_active:
                try:
                    # Окно: от конца прошлого выпуска (либо 20:00 вчера) до сейчас.
                    end_time = now
                    start_time = daily_window_start(now, last_sent_date)
                    logger.info(
                        "Daily окно: %s -> %s (last_sent=%s)",
                        start_time, end_time, last_sent_date,
                    )

                    min_daily_msgs = getattr(config, "MIN_DAILY_SUMMARY_MESSAGES", 5)
                    allow_backfill = getattr(config, "ALLOW_DAILY_SUMMARY_BACKFILL", False)
                    try:
                        messages = await asyncio.wait_for(
                            database.get_messages_for_daily_summary(
                                start_time,
                                end_time,
                                min_count=100,
                                allow_backfill=allow_backfill,
                                exclude_bot_sent=True,
                                exclude_summarized=True,
                            ),
                            timeout=30,
                        )
                    except TypeError as te:
                        err_msg = str(te)
                        if "exclude_bot_sent" in err_msg or "exclude_summarized" in err_msg:
                            messages = await asyncio.wait_for(
                                database.get_messages_for_daily_summary(
                                    start_time, end_time, min_count=100, allow_backfill=allow_backfill
                                ),
                                timeout=30,
                            )
                        elif "allow_backfill" in err_msg:
                            messages = await asyncio.wait_for(
                                database.get_messages_for_daily_summary(
                                    start_time, end_time, min_count=100
                                ),
                                timeout=30,
                            )
                        else:
                            raise

                    if len(messages) < min_daily_msgs:
                        logger.info(
                            "💤 Daily дайджест пропущен: низкая активность чата (%d сообщ. в окне при пороге %d). "
                            "Сообщения сохранены для Еженедельной газеты (Weekly).",
                            len(messages), min_daily_msgs
                        )
                        last_sent_date = now.date()
                        save_scheduler_state(last_sent_date, last_weekly_date)
                        _clear_summary_failure("daily", now)
                    else:
                        logger.info(f"🔥 Daily контент готов ({len(messages)} шт). Рассылка...")

                        # Кэш для текста (чтобы генерировать 1 раз на все чаты).
                        #
                        # Он обязан переживать круг цикла. Пока generated_cache
                        # создавался здесь заново, сломанная цель означала ПОЛНУЮ
                        # повторную генерацию каждые 10 минут: last_sent_date не
                        # продвигается, пока не доставлено во все цели, поэтому
                        # следующий заход снова шёл в генерацию — платный вызов LLM
                        # и новая страница Telegraph на каждый круг, до полуночи.
                        if daily_cache_date != now.date():
                            daily_cache_date = now.date()
                            daily_cache_text = None
                        generated_cache = daily_cache_text
                        sent_targets = load_sent_targets("daily", now.date())
                        target_keys = [
                            target_delivery_key(target.get('chat_id'), target.get('topic_id'))
                            for target in targets
                            if target.get('chat_id')
                        ]

                        # Проходим по всем целям
                        permanent_failed_targets = set()
                        for target in targets:
                            tgt_chat = target.get('chat_id')
                            tgt_topic = target.get('topic_id')

                            if not tgt_chat: continue
                            tgt_key = target_delivery_key(tgt_chat, tgt_topic)
                            if tgt_key in sent_targets:
                                logger.info("Daily target already delivered; skip duplicate target=%s", tgt_key)
                                continue

                            if not await _probe_report_target_reachable(bot_client, tgt_chat, context_label="daily"):
                                permanent_failed_targets.add(tgt_key)
                                continue

                            try:
                                logger.info(f"📤 Отправка Daily в {tgt_chat} (Topic: {tgt_topic})...")

                                async def daily_delivery_hook(sent_message, target_key=tgt_key):
                                    sent_targets.add(target_key)
                                    mark_target_delivered(
                                        "daily",
                                        now.date(),
                                        target_key,
                                        last_sent_date,
                                        last_weekly_date,
                                        getattr(sent_message, "id", None),
                                    )

                                # Передаем кэш и сохраняем результат
                                result_text = await summarizer.process_summary_batch(
                                    messages,
                                    bot_client,
                                    chat_id=tgt_chat,
                                    topic_id=tgt_topic,
                                    msg_count=len(messages),
                                    cached_message=generated_cache,
                                    delivery_hook=daily_delivery_hook,
                                )

                                # Если генерация прошла успешно, запоминаем текст для следующих кругов
                                if result_text:
                                    if tgt_key not in sent_targets:
                                        sent_targets.add(tgt_key)
                                        mark_target_delivered("daily", now.date(), tgt_key, last_sent_date, last_weekly_date)
                                    if not generated_cache:
                                        generated_cache = result_text
                                        daily_cache_text = result_text

                            except Exception as daily_send_err:
                                if is_permanent_report_target_error(daily_send_err):
                                    _mark_report_target_unreachable(tgt_chat, daily_send_err, context_label="daily")
                                    permanent_failed_targets.add(tgt_key)
                                else:
                                    logger.exception(f"Daily send failed chat={tgt_chat}")

                        delivered_keys = [k for k in target_keys if k in sent_targets]
                        transient_missing = [
                            k for k in target_keys
                            if k not in sent_targets and k not in permanent_failed_targets
                        ]
                        if target_keys and delivered_keys and not transient_missing:
                            # Помечаем сообщения прочитанными 1 раз после доставки во все доступные цели
                            msg_ids = [m[0] for m in messages]
                            await asyncio.wait_for(database.mark_messages_as_summarized(msg_ids), timeout=30)

                            last_sent_date = now.date()
                            save_scheduler_state(last_sent_date, last_weekly_date)
                            _clear_summary_failure("daily", now)
                            if permanent_failed_targets:
                                logger.info(
                                    "✅ Ежедневная рассылка завершена (доставлено: %d, недоступные доп. цели пропущены: %s).",
                                    len(delivered_keys),
                                    sorted(permanent_failed_targets),
                                )
                            else:
                                logger.info("✅ Ежедневная рассылка завершена.")
                        else:
                            missing_targets = [target_key for target_key in target_keys if target_key not in sent_targets]
                            logger.error("Daily was not delivered to all targets; missing=%s messages remain unsummarized.", missing_targets)
                            _handle_summary_failure("daily", now)
                except Exception as daily_err:
                    logger.exception("Daily summary cycle failed with exception: %s", daily_err)
                    _handle_summary_failure("daily", now)
                finally:
                    _clear_active_summary_status("daily_cycle_done")

            # 2. ЕЖЕНЕДЕЛЬНАЯ ГАЗЕТА (Weekly)
            weekly_key = ("weekly", now.date())
            weekly_retry_time = summary_retry_after.get(weekly_key) or summary_retry_after.get("weekly")
            weekly_backoff_active = weekly_retry_time and now < weekly_retry_time

            # Запуск: Понедельник (weekday == 0), 10:00 утра — либо догон, если
            # понедельник был пропущен (см. weekly_report_due).
            if weekly_report_due(now, last_weekly_date) and not weekly_backoff_active:
                try:
                    logger.info(
                        "🗞 Наступило время Weekly отчета (weekday=%s, last_weekly=%s)...",
                        now.weekday(), last_weekly_date,
                    )

                    # Период: последние 7 полных дней, с догоном по last_weekly_date
                    end_weekly = now
                    start_weekly = weekly_window_start(now, last_weekly_date)

                    # Получаем сообщения за диапазон
                    weekly_messages = await asyncio.wait_for(
                        database.get_messages_for_range(start_weekly, end_weekly),
                        timeout=30,
                    )

                    if weekly_messages:
                        logger.info(f"💎 Weekly контент готов ({len(weekly_messages)} шт). Рассылка...")
                        weekly_sent_targets = load_sent_targets("weekly", now.date())
                        if weekly_cache_date != now.date():
                            weekly_cache_date = now.date()
                            weekly_cache_text = None
                        weekly_target_keys = [
                            target_delivery_key(target.get('chat_id'), target.get('topic_id'))
                            for target in targets
                            if target.get('chat_id')
                        ]
                        weekly_permanent_failed = set()

                        for target in targets:
                            tgt_chat = target.get('chat_id')
                            tgt_topic = target.get('topic_id')

                            if not tgt_chat: continue
                            tgt_key = target_delivery_key(tgt_chat, tgt_topic)
                            if tgt_key in weekly_sent_targets:
                                logger.info("Weekly target already delivered; skip duplicate target=%s", tgt_key)
                                continue

                            if not await _probe_report_target_reachable(bot_client, tgt_chat, context_label="weekly"):
                                weekly_permanent_failed.add(tgt_key)
                                continue

                            try:
                                logger.info(f"📤 Отправка Weekly в {tgt_chat} (Topic: {tgt_topic})...")

                                async def weekly_delivery_hook(sent_message, target_key=tgt_key):
                                    weekly_sent_targets.add(target_key)
                                    mark_target_delivered(
                                        "weekly",
                                        now.date(),
                                        target_key,
                                        last_sent_date,
                                        last_weekly_date,
                                        getattr(sent_message, "id", None),
                                    )

                                result_text = await summarizer.process_weekly_batch(
                                    weekly_messages,
                                    bot_client,
                                    chat_id=tgt_chat,
                                    topic_id=tgt_topic,
                                    delivery_hook=weekly_delivery_hook,
                                    cached_message=weekly_cache_text,
                                )
                                if result_text:
                                    if tgt_key not in weekly_sent_targets:
                                        weekly_sent_targets.add(tgt_key)
                                        mark_target_delivered("weekly", now.date(), tgt_key, last_sent_date, last_weekly_date)
                                    if not weekly_cache_text:
                                        weekly_cache_text = result_text
                            except Exception as weekly_send_err:
                                if is_permanent_report_target_error(weekly_send_err):
                                    _mark_report_target_unreachable(tgt_chat, weekly_send_err, context_label="weekly")
                                    weekly_permanent_failed.add(tgt_key)
                                else:
                                    logger.exception(f"Weekly send failed chat={tgt_chat}")

                        weekly_delivered_keys = [k for k in weekly_target_keys if k in weekly_sent_targets]
                        weekly_transient_missing = [
                            k for k in weekly_target_keys
                            if k not in weekly_sent_targets and k not in weekly_permanent_failed
                        ]
                        if weekly_target_keys and weekly_delivered_keys and not weekly_transient_missing:
                            last_weekly_date = now.date()
                            save_scheduler_state(last_sent_date, last_weekly_date)
                            _clear_summary_failure("weekly", now)
                            if weekly_permanent_failed:
                                logger.info(
                                    "✅ Еженедельная рассылка (Weekly) завершена (доставлено: %d, недоступные доп. цели пропущены: %s).",
                                    len(weekly_delivered_keys),
                                    sorted(weekly_permanent_failed),
                                )
                            else:
                                logger.info("✅ Еженедельная рассылка (Weekly) завершена.")
                        else:
                            missing_targets = [target_key for target_key in weekly_target_keys if target_key not in weekly_sent_targets]
                            logger.error("Weekly was not delivered to all targets; missing=%s scheduler state not advanced.", missing_targets)
                            _handle_summary_failure("weekly", now)
                except Exception as weekly_err:
                    logger.exception("Weekly summary cycle failed with exception: %s", weekly_err)
                    _handle_summary_failure("weekly", now)
                finally:
                    _clear_active_summary_status("weekly_cycle_done")

            # 3. ЕЖЕДНЕВНЫЙ КЛИНИЧЕСКИЙ ОПРОС / КВИЗ (Daily Poll: 13:30 MSK)
            msk_tz = timezone(timedelta(hours=3))
            now_msk = datetime.now(timezone.utc).astimezone(msk_tz)
            poll_hour = getattr(config, "DAILY_POLL_HOUR", 13)
            poll_minute = getattr(config, "DAILY_POLL_MINUTE", 30)
            cutoff_hour = getattr(config, "DAILY_POLL_CUTOFF_HOUR", 16)
            is_after_start = (now_msk.hour > poll_hour) or (now_msk.hour == poll_hour and now_msk.minute >= poll_minute)
            is_before_cutoff = now_msk.hour < cutoff_hour
            polls_enabled = _are_daily_polls_enabled()
            is_poll_time = is_after_start and is_before_cutoff and polls_enabled
            if is_after_start and is_before_cutoff and not polls_enabled:
                logger.debug(
                    "Ежедневный опрос пропущен (ENABLE_DAILY_POLLS=%s, POLL_PROD_ENABLED=%s, SUMMON_ONLY_GROUP_MODE=%s).",
                    getattr(config, "ENABLE_DAILY_POLLS", True),
                    getattr(config, "POLL_PROD_ENABLED", False),
                    getattr(config, "SUMMON_ONLY_GROUP_MODE", False),
                )

            if is_poll_time:
                # Сброс кэша опроса при наступлении новых суток по МСК
                if daily_poll_cached_date != now_msk.date():
                    daily_poll_cached_date = now_msk.date()
                    daily_poll_cached_payload = None

                for target in targets:
                    tgt_chat = target.get('chat_id')
                    tgt_topic = target.get('topic_id')
                    if not tgt_chat:
                        continue

                    # PROD LOCKDOWN: опросы в реальные прод-чаты СТРОГО заблокированы!
                    is_prod = tg_safety.is_prod_chat(tgt_chat)
                    if is_prod and not getattr(config, "POLL_PROD_ENABLED", False):
                        logger.debug("🛡️ PROD LOCKDOWN: опрос в прод-чат %s заблокирован (POLL_PROD_ENABLED=False). Тестирование только в тест-канале.", tgt_chat)
                        continue

                    if not await _probe_report_target_reachable(bot_client, tgt_chat, context_label="daily_poll"):
                        continue

                    try:
                        import poll_storage
                        if await asyncio.wait_for(poll_storage.has_poll_today(tgt_chat), timeout=30):
                            continue

                        # Activity Guard: проверяем активность чата за последние 5 минут
                        recent_activity = await asyncio.wait_for(database.check_recent_chat_activity(minutes=5), timeout=30)
                        if recent_activity > 5:
                            logger.info(
                                "⏳ Activity Guard: в чате %s идет активная дискуссия (%d сообщений за 5 мин). Опрос отложен на 10 минут.",
                                tgt_chat, recent_activity
                            )
                            continue

                        import poll_engine
                        # Кэширование сгенерированного опроса на день (один опрос на все чаты-цели)
                        if daily_poll_cached_payload is None:
                            today_tpl = await asyncio.wait_for(poll_storage.get_today_poll_template(), timeout=30)
                            if today_tpl:
                                logger.info(
                                    "📋 Использование уже созданного сегодняшнего опроса #%s (%s)",
                                    today_tpl.get('id'), today_tpl.get('topic')
                                )
                                case_intro = today_tpl.get('case_intro')
                                if not case_intro:
                                    for preset in poll_engine.POLL_FALLBACK_PRESETS:
                                        if preset.get('question') == today_tpl.get('question') or preset.get('topic') == today_tpl.get('topic'):
                                            case_intro = preset.get('case_intro')
                                            break
                                if not case_intro and today_tpl.get('case_msg_id') and today_tpl.get('chat_id'):
                                    try:
                                        orig_msg = await asyncio.wait_for(
                                            bot_client.get_messages(today_tpl['chat_id'], ids=today_tpl['case_msg_id']),
                                            timeout=TELEGRAM_REQUEST_TIMEOUT_SECONDS,
                                        )
                                        if orig_msg and orig_msg.text:
                                            case_intro = orig_msg.text
                                    except Exception as fetch_err:
                                        logger.warning("Не удалось получить case_msg из Telegram: %s", fetch_err)

                                raw_p_type = today_tpl.get('poll_type') or "quiz"
                                try:
                                    resolved_p_type = poll_engine.PollType(raw_p_type)
                                except Exception:
                                    resolved_p_type = poll_engine.PollType.QUIZ

                                payload = poll_engine.PollPayload(
                                    question=today_tpl['question'],
                                    options=today_tpl['options'],
                                    poll_type=resolved_p_type,
                                    correct_option_id=today_tpl.get('correct_option_id'),
                                    explanation_brief=today_tpl.get('explanation_brief') or "",
                                    explanation_deep=today_tpl.get('explanation_deep') or "",
                                    case_intro=case_intro,
                                    topic=today_tpl.get('topic') or "",
                                    category=today_tpl.get('topic') or "",
                                    discussion_seed_question=today_tpl.get('discussion_seed_question')
                                )
                                media = poll_engine.build_poll_media(
                                    question=payload.question,
                                    options=payload.options,
                                    poll_type=payload.poll_type.value,
                                    correct_idx=payload.correct_option_id if payload.correct_option_id is not None else 0,
                                    explanation=payload.explanation_brief,
                                    is_anonymous=True
                                )
                                daily_poll_cached_payload = (payload, media)
                            else:
                                logger.info("🎲 Формирование ежедневного клинического опроса...")
                                recent_rows = await asyncio.wait_for(database.get_last_n_messages(limit=25), timeout=30)
                                chat_context = []
                                if recent_rows:
                                    chat_context = [f"{r[1]}: {r[3]}" for r in recent_rows if r[3]]

                                recent_polls = await asyncio.wait_for(poll_storage.get_recent_poll_topics(limit=45), timeout=30)
                                payload, media = await poll_engine.generate_poll(
                                    chat_context=chat_context,
                                    force_type=None,
                                    is_anonymous=True,  # MTProto Anonymous Dilemma: анонимный опрос в группе
                                    recent_polls=recent_polls
                                )
                                daily_poll_cached_payload = (payload, media)
                        else:
                            payload, _ = daily_poll_cached_payload
                            media = poll_engine.build_poll_media(
                                question=payload.question,
                                options=payload.options,
                                poll_type=payload.poll_type.value,
                                correct_idx=payload.correct_option_id if payload.correct_option_id is not None else 0,
                                explanation=payload.explanation_brief,
                                is_anonymous=True
                            )

                        case_msg_id = None
                        if payload.case_intro:
                            intro_out = await tg_safety.send_message(
                                bot_client,
                                tgt_chat,
                                payload.case_intro,
                                reply_to=tgt_topic,
                                parse_mode='html',
                                timeout=TELEGRAM_REQUEST_TIMEOUT_SECONDS,
                                op="send_message:daily_poll_intro",
                            )
                            intro_msg = intro_out.value if intro_out.ok else None
                            if intro_msg and hasattr(intro_msg, 'id'):
                                case_msg_id = intro_msg.id
                            else:
                                logger.warning("Не удалось отправить case_intro для опроса в чат %s, отмена отправки опроса", tgt_chat)
                                continue

                        poll_reply_to = case_msg_id if case_msg_id else tgt_topic
                        try:
                            poll_msg = await asyncio.wait_for(
                                bot_client.send_message(
                                    entity=tgt_chat,
                                    file=media,
                                    reply_to=poll_reply_to
                                ),
                                timeout=TELEGRAM_REQUEST_TIMEOUT_SECONDS,
                            )
                        except Exception as poll_send_err:
                            if case_msg_id:
                                try:
                                    await asyncio.wait_for(
                                        bot_client.delete_messages(tgt_chat, [case_msg_id]),
                                        timeout=TELEGRAM_REQUEST_TIMEOUT_SECONDS,
                                    )
                                except Exception:
                                    pass
                            raise poll_send_err

                        if poll_msg and hasattr(poll_msg, 'media') and hasattr(poll_msg.media, 'poll'):
                            poll_id = poll_msg.media.poll.id
                            await asyncio.wait_for(
                                poll_storage.save_poll(
                                    id=poll_id,
                                    chat_id=tgt_chat,
                                    case_msg_id=case_msg_id,
                                    poll_msg_id=poll_msg.id,
                                    poll_type=payload.poll_type.value,
                                    topic=payload.topic,
                                    question=payload.question,
                                    options_json=json.dumps(payload.options, ensure_ascii=False),
                                    correct_option_id=payload.correct_option_id,
                                    explanation_brief=payload.explanation_brief,
                                    explanation_deep=payload.explanation_deep,
                                    case_intro=payload.case_intro,
                                    discussion_seed_question=payload.discussion_seed_question
                                ),
                                timeout=30,
                            )
                            logger.info("✅ Ежедневный клинический опрос #%s успешно отправлен в %s", poll_id, tgt_chat)

                    except Exception as poll_exc:
                        if is_permanent_report_target_error(poll_exc):
                            _mark_report_target_unreachable(tgt_chat, poll_exc, context_label="daily_poll")
                        else:
                            logger.exception("Ошибка при отправке ежедневного опроса в чат %s: %s", tgt_chat, poll_exc)

            # 4. ВЕЧЕРНИЙ КЛИНИЧЕСКИЙ РАЗБОР И ЗАКРЫТИЕ ОПРОСА (21:00 - 22:00 MSK)
            resolution_hour = getattr(config, "DAILY_POLL_RESOLUTION_HOUR", 21)
            resolution_cutoff_hour = getattr(config, "DAILY_POLL_RESOLUTION_CUTOFF_HOUR", 22)
            is_resolution_time = (resolution_hour <= now_msk.hour < resolution_cutoff_hour) and polls_enabled

            if is_resolution_time:
                for target in targets:
                    tgt_chat = target.get('chat_id')
                    tgt_topic = target.get('topic_id')
                    if not tgt_chat:
                        continue

                    # PROD LOCKDOWN
                    is_prod = tg_safety.is_prod_chat(tgt_chat)
                    if is_prod and not getattr(config, "POLL_PROD_ENABLED", False):
                        continue

                    if not await _probe_report_target_reachable(bot_client, tgt_chat, context_label="poll_resolution"):
                        continue

                    try:
                        import poll_storage
                        import poll_engine
                        # Закрываем молча любые устаревшие опросы из прошлых суток без спама в чат
                        await asyncio.wait_for(poll_storage.close_stale_polls_silently(tgt_chat), timeout=30)

                        # Получаем активный опрос СТРОГО за сегодняшние календарные сутки (максимум 1)
                        active_polls = await asyncio.wait_for(poll_storage.get_active_polls_today(tgt_chat), timeout=30)
                        for poll_data in active_polls[:1]:
                            poll_id = poll_data["id"]
                            poll_msg_id = poll_data.get("poll_msg_id")
                            deep_exp = poll_data.get("explanation_deep")
                            if not deep_exp or poll_data.get("resolution_msg_id"):
                                continue

                            seed_q = poll_data.get("discussion_seed_question")
                            if not seed_q:
                                for preset in poll_engine.POLL_FALLBACK_PRESETS:
                                    if preset.get('question') == poll_data.get('question') or preset.get('topic') == poll_data.get('topic'):
                                        seed_q = preset.get('discussion_seed_question')
                                        break

                            try:
                                vote_stats = await asyncio.wait_for(poll_storage.get_poll_summary_stats(poll_id), timeout=30)
                            except Exception as stats_err:
                                logger.warning("Не удалось собрать статистику опроса #%s: %s", poll_id, stats_err)
                                vote_stats = {}

                            opts = poll_data.get("options") or []
                            corr_idx = poll_data.get("correct_option_id")
                            corr_opt = opts[corr_idx] if corr_idx is not None and 0 <= corr_idx < len(opts) else None

                            res_text = poll_engine.generate_evening_poll_debrief(
                                explanation_deep=deep_exp,
                                discussion_seed_question=seed_q,
                                vote_stats=vote_stats,
                                question=poll_data.get("question"),
                                correct_option=corr_opt,
                                topic=poll_data.get("topic"),
                                poll_type=poll_data.get("poll_type")
                            )
                            res_reply_to = poll_msg_id if poll_msg_id else tgt_topic
                            import html_safe as _hs
                            res_chunks = _hs.split_html(res_text, limit=4000) if (isinstance(res_text, str) and _hs.tg_utf16_len(res_text) > 4000) else [res_text]
                            if not res_chunks:
                                res_chunks = [res_text]
                            res_msg = None
                            try:
                                for r_idx, r_chunk in enumerate(res_chunks):
                                    cur_out = await tg_safety.send_message(
                                        bot_client,
                                        tgt_chat,
                                        r_chunk,
                                        reply_to=(res_reply_to if r_idx == 0 else None),
                                        parse_mode='html',
                                        timeout=TELEGRAM_REQUEST_TIMEOUT_SECONDS,
                                        op="send_message:poll_debrief",
                                    )
                                    if not cur_out.ok:
                                        if cur_out.flooded:
                                            logger.warning("FloodWait aborted poll debrief for %s: %s", tgt_chat, cur_out.error)
                                            break
                                        raise cur_out.error or RuntimeError(f"tg_safety send failed: {cur_out.reason}")
                                    cur_msg = cur_out.value
                                    if r_idx == 0:
                                        res_msg = cur_msg
                            except Exception as send_err:
                                exc_name = type(send_err).__name__
                                if exc_name in ("ChannelPrivateError", "ChatAdminRequiredError", "ChatWriteForbiddenError", "UserBannedInChannelError"):
                                    logger.warning(
                                        "Terminal permission error %s sending debrief to %s, skipping retry.",
                                        exc_name, tgt_chat
                                    )
                                    raise
                                if res_reply_to != tgt_topic:
                                    logger.warning(
                                        "Reply к poll_msg_id=%s не удался (%s, возможно опрос удален). Отправка разбора в топик/чат %s...",
                                        res_reply_to, send_err, tgt_topic
                                    )
                                    for r_idx, r_chunk in enumerate(res_chunks):
                                        cur_out = await tg_safety.send_message(
                                            bot_client,
                                            tgt_chat,
                                            r_chunk,
                                            reply_to=(tgt_topic if r_idx == 0 else None),
                                            parse_mode='html',
                                            timeout=TELEGRAM_REQUEST_TIMEOUT_SECONDS,
                                            op="send_message:poll_debrief_fallback",
                                        )
                                        if not cur_out.ok:
                                            if cur_out.flooded:
                                                break
                                            raise cur_out.error or RuntimeError(f"tg_safety send failed: {cur_out.reason}")
                                        cur_msg = cur_out.value
                                        if r_idx == 0:
                                            res_msg = cur_msg
                                else:
                                    raise

                            if res_msg and hasattr(res_msg, 'id'):
                                await asyncio.wait_for(poll_storage.save_poll_resolution(poll_id, res_msg.id), timeout=30)
                                await asyncio.wait_for(poll_storage.close_poll(poll_id), timeout=30)
                                logger.info("✅ Вечерний разбор опроса #%s опубликован в %s (msg_id=%s)", poll_id, tgt_chat, res_msg.id)
                    except Exception as res_exc:
                        if is_permanent_report_target_error(res_exc):
                            _mark_report_target_unreachable(tgt_chat, res_exc, context_label="poll_resolution")
                        else:
                            logger.exception("Ошибка при вечернем закрытии опросов в чате %s: %s", tgt_chat, res_exc)

            elif now_msk.hour >= resolution_cutoff_hour or now_msk.hour < 8:
                # В нерабочие часы и ночью (22:00 - 08:00 МСК) чат спит: никаких разборов, закрываем любые висящие опросы строго молча
                for target in targets:
                    tgt_chat = target.get('chat_id')
                    if tgt_chat:
                        try:
                            import poll_storage
                            await asyncio.wait_for(poll_storage.close_all_active_polls_silently(tgt_chat), timeout=30)
                        except Exception:
                            pass

            # 5. ЕЖЕДНЕВНЫЙ ГОРЯЧИЙ БЕКАП БД В ЛС АДМИНИСТРАТОРАМ
            backup_date = now_msk.date()
            last_backup_date = load_backup_scheduler_date()
            backup_retry_time = summary_retry_after.get(("backup", backup_date)) or summary_retry_after.get("backup")
            backup_backoff_active = backup_retry_time and now < backup_retry_time
            if (
                is_daily_backup_enabled()
                and now_msk.hour >= get_daily_backup_hour()
                and last_backup_date != backup_date
                and not backup_backoff_active
            ):
                try:
                    backup_outcome = await send_db_backup_to_recipients(
                        bot_client,
                        report_date=backup_date,
                        source_label="daily_backup",
                        force=False,
                    )
                    if backup_outcome.get("all_done"):
                        _clear_summary_failure("backup", now)
                    elif backup_outcome.get("transient_failed"):
                        _handle_summary_failure("backup", now)
                    elif backup_outcome.get("permanent_failed"):
                        # Все получатели постоянно недоступны (PeerIdInvalidError / deactivated):
                        # ставим тихий 12ч backoff без ложного CRITICAL про RPD и без пометки last_backup_date.
                        summary_retry_after[("backup", backup_date)] = now + timedelta(hours=12)
                        logger.warning(
                            "Daily DB backup postponed 12h: all recipients permanently unreachable (permanent_failed=%s).",
                            backup_outcome.get("permanent_failed"),
                        )
                except Exception as backup_err:
                    logger.exception("Daily DB backup cycle failed: %s", backup_err)
                    _handle_summary_failure("backup", now)

            await asyncio.sleep(600) # Проверка каждые 10 минут

        except Exception as e:
            logger.error(f"Ошибка планировщика: {e}")
            await asyncio.sleep(60)

_DB_BACKUP_LOCK = asyncio.Lock()


async def send_db_backup_to_recipients(
    bot_client,
    recipient_ids=None,
    report_date=None,
    source_label: str = "daily_backup",
    force: bool = False,
) -> dict:
    """Создаёт горячий сжатый ZIP-бекап БД и отправляет его в ЛС получателям."""
    import shutil
    import tempfile
    from pathlib import Path
    import backup_db

    now_msk = assistant.get_msk_now()
    target_date = report_date or now_msk.date()
    targets = list(recipient_ids) if recipient_ids is not None else get_backup_recipient_ids()
    targets = [int(uid) for uid in targets if uid]
    if not targets:
        return {"sent": [], "permanent_failed": [], "transient_failed": [], "all_done": True}

    async with _DB_BACKUP_LOCK:
        sent_targets = set() if force else load_sent_targets("backup", target_date)
        pending = []
        permanent_failed = []
        for uid in targets:
            key = str(uid)
            if not force and key in sent_targets:
                continue
            if not force and (_is_dead_backup_target(uid) or _is_report_target_temporarily_unreachable(uid)):
                permanent_failed.append(uid)
                continue
            pending.append(uid)

        if not pending:
            delivered_any = bool(sent_targets)
            all_done = delivered_any or not permanent_failed
            if not force:
                if all_done:
                    save_backup_scheduler_date(target_date)
                else:
                    logger.error(
                        "DB backup for %s was NOT delivered to ANY recipient (permanent_failed=%s) — "
                        "refusing to mark last_backup_date.",
                        target_date,
                        permanent_failed,
                    )
            return {
                "sent": [],
                "permanent_failed": permanent_failed,
                "transient_failed": [],
                "all_done": all_done,
            }

        sent_ok = []
        transient_failed = []
        tmp_dir = tempfile.mkdtemp(prefix="bot_pm_backup_")
        try:
            meta = await asyncio.wait_for(
                asyncio.to_thread(backup_db.create_compressed_db_backup, None, Path(tmp_dir)),
                timeout=150.0,
            )
            zip_path = meta["zip_path"]
            db_mb = meta["db_size"] / (1024 * 1024)
            zip_mb = meta["zip_size"] / (1024 * 1024)
            bot_label = getattr(assistant, "_get_community_title", lambda: "")() or getattr(config, "BOT_DISPLAY_NAME", "") or "Bot"
            caption = (
                f"🗄 <b>Резервная копия БД ({bot_label})</b>\n"
                f"• Файл: <code>{meta['db_name']}</code> ({db_mb:.2f} MB → {zip_mb:.2f} MB ZIP)\n"
                f"• Integrity: <code>ok</code> (WAL truncated)\n"
                f"• SHA-256 БД: <code>{meta['db_sha256'][:16]}…</code>\n"
                f"• Время (МСК): {now_msk.strftime('%Y-%m-%d %H:%M')}"
            )

            last_daily_date, last_weekly_date = load_scheduler_state()
            for uid in pending:
                if not await _probe_report_target_reachable(bot_client, uid, context_label=source_label):
                    permanent_failed.append(uid)
                    continue
                try:
                    msg = await asyncio.wait_for(
                        bot_client.send_file(
                            entity=uid,
                            file=zip_path,
                            caption=caption,
                            parse_mode="html",
                            force_document=True,
                        ),
                        timeout=180.0,
                    )
                    sent_ok.append(uid)
                    if not force:
                        mark_target_delivered(
                            "backup",
                            target_date,
                            str(uid),
                            last_daily_date,
                            last_weekly_date,
                            getattr(msg, "id", None),
                        )
                    logger.info("🗄️ Бекап БД (%s) отправлен в ЛС user_id=%s", source_label, uid)
                except Exception as exc:
                    if _is_dead_backup_error(exc):
                        _record_dead_backup_target(uid, exc, context_label=source_label)
                        _UNREACHABLE_REPORT_TARGETS[uid] = {
                            "reason": f"{type(exc).__name__}: {exc}"[:200],
                            "ts": time.time(),
                        }
                        permanent_failed.append(uid)
                    elif is_permanent_report_target_error(exc):
                        _mark_report_target_unreachable(uid, exc, context_label=source_label)
                        permanent_failed.append(uid)
                        logger.warning(
                            "⚠️ Не удалось отправить бекап БД user_id=%s (требуется /start в ЛС бота): %s",
                            uid,
                            exc,
                        )
                    else:
                        transient_failed.append(uid)
                        logger.exception("Transient error sending DB backup to user_id=%s: %s", uid, exc)

            delivered_any = bool(sent_targets) or bool(sent_ok)
            all_done = (not transient_failed) and (delivered_any or not permanent_failed)
            if not force:
                if all_done:
                    save_backup_scheduler_date(target_date)
                elif not transient_failed and permanent_failed:
                    logger.error(
                        "DB backup for %s was NOT delivered to ANY recipient (permanent_failed=%s) — "
                        "refusing to mark last_backup_date.",
                        target_date,
                        permanent_failed,
                    )

            if permanent_failed and isinstance(MY_ID, int) and MY_ID > 0 and MY_ID in sent_ok:
                need_start = [str(u) for u in permanent_failed if u != MY_ID]
                if need_start:
                    try:
                        await tg_safety.send_message(
                            bot_client,
                            MY_ID,
                            (
                                f"⚠️ Бекап БД доставлен вам, но получатель(и) {', '.join(need_start)} "
                                "ещё не нажали /start в ЛС бота — Telegram заблокировал отправку файла."
                            ),
                            timeout=15.0,
                            op="send_message:backup_partial_hint",
                        )
                    except Exception as hint_err:
                        logger.debug("Failed to notify MY_ID about /start for backup: %s", hint_err)

            return {
                "sent": sent_ok,
                "permanent_failed": permanent_failed,
                "transient_failed": transient_failed,
                "all_done": all_done,
            }
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


async def _handle_admin_backup_command(bot_client, event, raw_text: str):
    """Обработчик админ-команды /backup и /backup all в ЛС бота."""
    chat_id = event.chat_id
    if chat_id not in get_admin_user_ids():
        await tg_safety.send_message(
            bot_client,
            chat_id,
            "⛔ Команда /backup доступна только администраторам бота.",
            op="send_message:backup_denied",
        )
        return

    parts = (raw_text or "").strip().split()
    broadcast = len(parts) > 1 and parts[1].lower() in ("all", "всем", "broadcast")
    recipients = get_backup_recipient_ids() if broadcast else [chat_id]
    await tg_safety.send_message(
        bot_client,
        chat_id,
        "📦 <i>Создаю горячий резервный архив базы данных (WAL checkpoint + integrity check)...</i>",
        parse_mode="html",
        op="send_message:backup_progress",
    )
    outcome = await send_db_backup_to_recipients(
        bot_client,
        recipient_ids=recipients,
        source_label="manual_backup_cmd",
        force=True,
    )
    if broadcast:
        await tg_safety.send_message(
            bot_client,
            chat_id,
            f"✅ Рассылка бекапа завершена. Доставлено: {outcome['sent'] or 'нет'}; недоступно (нужен /start): {outcome['permanent_failed'] or 'нет'}.",
            op="send_message:backup_summary",
        )
    elif not outcome["sent"]:
        await tg_safety.send_message(
            bot_client,
            chat_id,
            "⚠️ Не удалось отправить архив бекапа. Подробности записаны в журнал бота.",
            op="send_message:backup_failed",
        )


_PROCESS_START_MONOTONIC = time.monotonic()


def _format_uptime_compact(seconds: float) -> str:
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h {mins}m"
    if hours:
        return f"{hours}h {mins}m"
    if mins:
        return f"{mins}m {secs}s"
    return f"{secs}s"


async def _handle_admin_ops_command(bot_client, event, raw_text: str):
    """Обработчик админ-команды /ops в ЛС бота (in-memory телеметрия без LLM и секретов)."""
    chat_id = event.chat_id
    if chat_id not in get_admin_user_ids():
        await tg_safety.send_message(
            bot_client,
            chat_id,
            "⛔ Команда /ops доступна только администраторам бота.",
            op="send_message:ops_denied",
        )
        return

    snap = runtime_guard.get_metrics_snapshot()
    counts = snap.get("counts") or {}
    recent = snap.get("recent") or []
    validator_reject_total = sum(
        int(v) for k, v in counts.items() if str(k).startswith("validator_reject:")
    )
    uptime_str = _format_uptime_compact(time.monotonic() - _PROCESS_START_MONOTONIC)
    active_tasks = len(runtime_guard.get_active_tasks_report())

    bans_count = "n/a"
    cooldowns_count = "n/a"
    try:
        import gemini_client as _gc
        bans_count = str(len(_gc.get_banned_models() or {}))
        cooldowns_count = str(len(_gc.get_key_cooldowns() or {}))
    except Exception as _ops_err:
        logger.debug("ops cooldown summary failed: %s", _ops_err)

    lines = [
        f"<b>Ops ({html.escape(str(snap.get('day_msk', '')))} MSK)</b>",
        f"PID: <code>{os.getpid()}</code> | Uptime: <code>{uptime_str}</code> | Tasks: <code>{active_tasks}</code>",
        f"LLM: groq_tail=<code>{int(counts.get('groq_tail_hit', 0))}</code> | ar_timeout=<code>{int(counts.get('ar_timeout', 0))}</code>",
        f"Val: unavail=<code>{int(counts.get('validator_unavailable', 0))}</code> | reject=<code>{validator_reject_total}</code> | verify=<code>{int(counts.get('verify_query_hits', 0))}</code>",
        f"CDN: pii_skip=<code>{int(counts.get('cdn_skipped_pii', 0))}</code> | pdf_fb=<code>{int(counts.get('cdn_fail_to_pdf_cache', 0))}</code>",
        f"PM: merge=<code>{int(counts.get('inflight_merge', 0))}</code> | cancel=<code>{int(counts.get('inflight_cancel', 0))}</code>",
        f"State: bans=<code>{html.escape(bans_count)}</code> | cooldowns=<code>{html.escape(cooldowns_count)}</code>",
    ]
    if recent:
        last_ev = recent[-1]
        lines.append(
            f"Last: <code>{html.escape(str(last_ev.get('ts', '')))} {html.escape(str(last_ev.get('name', '')))}</code>"
        )

    await tg_safety.send_message(
        bot_client,
        chat_id,
        "\n".join(lines),
        parse_mode="html",
        op="send_message:ops_status",
    )


if hasattr(assistant, "register_admin_backup_handler"):
    assistant.register_admin_backup_handler(_handle_admin_backup_command)


# Потолок на один проход пингов. Своих таймаутов у этих двух вызовов не было ни
# одного: зависший send_message (Telethon держит request_retries=10 и спит на
# FloodWait) останавливал ВЕСЬ цикл пингов навсегда и совершенно молча — таск
# жив, sleep(3600) не наступает, в журнале ни строки.
#
# Значение выведено из бюджета законной работы, а не выбрано отдельно:
# MAX_PINGS_PER_CYCLE = 5 пингов, на каждый до 60 с генерации (timeout=60 в
# assistant) плюс отправка с ретраями и сном на FloodWait — порядка 600 с.
# Двойной запас даёт 1200 с. Даже если оба прохода выберут потолок целиком,
# 2400 с меньше часового сна, то есть почасовая частота пингов сохраняется.
PING_PHASE_TIMEOUT_SECONDS = 1200
GROUP_PING_CHECK_INTERVAL_SECONDS = 900  # 15 минут — быстрая проверка живых споров и «годноты» в чате


OUTBOX_MAX_RETRIES = 5


_OUTBOX_WAKEUP_EVENT = asyncio.Event()

def signal_outbox_message():
    _OUTBOX_WAKEUP_EVENT.set()

database._OUTBOX_NOTIFY_HOOK = signal_outbox_message


async def outbox_worker_task(bot_client):
    """Фоновый воркер отправки исходящих сообщений из bot_outbox через активный MTProto bot_client с защитой tg_safety."""
    logger.info("📤 Фоновый воркер bot_outbox активен.")
    while True:
        try:
            pending = await asyncio.wait_for(database.get_pending_outbox_messages(limit=3), timeout=30)
            for item in pending:
                oid = item["id"]
                chat_id = item["chat_id"]
                text = item["text"]
                pm = item.get("parse_mode") or "html"
                current_retries = item.get("retry_count", 0)
                try:
                    send_text = text
                    if pm == "html" and isinstance(send_text, str):
                        send_text = re.sub(r"(?is)</p>\s*<p[^>]*>", "\n\n", send_text)
                        send_text = re.sub(r"(?is)</?p[^>]*>", "", send_text).strip()
                        if hasattr(html_safe, "sanitize_telegram_html"):
                            send_text = html_safe.sanitize_telegram_html(send_text)
                    chunks = list(html_safe.split_html(send_text, limit=4000)) if pm == "html" else [send_text[i:i+4000] for i in range(0, len(send_text), 4000)]
                    delivery_ok = True
                    for c_idx, chunk in enumerate(chunks):
                        outcome = await tg_safety.send_message(
                            bot_client,
                            chat_id,
                            chunk,
                            parse_mode=pm,
                            timeout=min(25.0, TELEGRAM_REQUEST_TIMEOUT_SECONDS),
                            op="outbox_worker:send",
                        )
                        if not outcome.ok:
                            delivery_ok = False
                            err_prefix = f"{outcome.kind}" if outcome.kind == outcome.reason else f"{outcome.kind}:{outcome.reason}"
                            err_str = f"{err_prefix}: {outcome.error}"
                            if (
                            outcome.kind in (tg_safety.KIND_FLOOD, tg_safety.KIND_TRANSIENT)
                            or outcome.reason == tg_safety.REASON_TIMEOUT
                        ):
                                next_retry = current_retries + 1
                                if next_retry >= OUTBOX_MAX_RETRIES:
                                    logger.warning(
                                        "Outbox worker delivery failed permanently for msg %d to chat_id=%s after %d retries: %s",
                                        oid, chat_id, next_retry, err_str
                                    )
                                    await asyncio.wait_for(
                                        database.mark_outbox_failed(
                                            oid, f"max_retries_exceeded ({next_retry}/{OUTBOX_MAX_RETRIES}): {err_str}"
                                        ),
                                        timeout=30,
                                    )
                                else:
                                    if outcome.kind == tg_safety.KIND_FLOOD and outcome.flood_seconds:
                                        backoff = max(30, int(outcome.flood_seconds) + 5)
                                    else:
                                        backoff = min(300, 15 * (2 ** (next_retry - 1)))
                                    logger.warning(
                                        "Outbox worker transient backoff for msg %d to chat_id=%s (retry %d/%d, backoff %ds): %s",
                                        oid, chat_id, next_retry, OUTBOX_MAX_RETRIES, backoff, err_str
                                    )
                                    await asyncio.wait_for(
                                        database.mark_outbox_retry(oid, next_retry, backoff, err_str),
                                        timeout=30,
                                    )
                            else:
                                if any(term in err_str.lower() for term in ("userisblocked", "userdeactivated", "bot was blocked", "user is deactivated")):
                                    try:
                                        assistant.set_ping_opt_out(chat_id, f"auto_opt_out: {err_str[:100]}")
                                        logger.info("Auto opted out chat_id=%s from proactive pings due to: %s", chat_id, err_str)
                                    except Exception as opt_err:
                                        logger.warning("Failed to auto opt out chat_id=%s: %s", chat_id, opt_err)
                                logger.warning("Outbox worker delivery failed for msg %d to chat_id=%s: %s", oid, chat_id, err_str)
                                await asyncio.wait_for(database.mark_outbox_failed(oid, err_str), timeout=30)
                            break
                        if c_idx < len(chunks) - 1:
                            await asyncio.sleep(0.5)

                    if delivery_ok:
                        await asyncio.wait_for(database.mark_outbox_sent(oid), timeout=30)
                        try:
                            await asyncio.wait_for(database.save_pm_message(chat_id, "Assistant", text), timeout=30)
                        except Exception as pm_save_err:
                            logger.warning("Outbox msg %d sent OK, but save_pm_message failed for chat_id=%s: %s", oid, chat_id, pm_save_err)
                        logger.info("Outbox worker successfully delivered msg %d (%d chunks) to chat_id=%s", oid, len(chunks), chat_id)
                except Exception as send_err:
                    err_str = str(send_err)
                    logger.warning("Outbox worker delivery failed for msg %d to chat_id=%s: %s", oid, chat_id, err_str)
                    await asyncio.wait_for(database.mark_outbox_failed(oid, err_str), timeout=30)
                await asyncio.sleep(1.0)
        except asyncio.CancelledError:
            break
        except Exception as e:
            runtime_guard.throttled_log(logging.WARNING, "outbox_worker_loop_err", "Outbox worker loop error: %s: %r", type(e).__name__, e, logger=logger)
        try:
            await asyncio.wait_for(_OUTBOX_WAKEUP_EVENT.wait(), timeout=5.0)
            _OUTBOX_WAKEUP_EVENT.clear()
        except asyncio.TimeoutError:
            pass


DEFERRED_PM_POLL_SECONDS = 30.0
DEFERRED_PM_CLEANUP_INTERVAL_TICKS = 2880


async def deferred_pm_worker_task(bot_client):
    """Фоновый воркер постоянной очереди отложенных автоповторов ЛС (deferred_pm_jobs)."""
    logger.info("⏳ Фоновый воркер deferred_pm_jobs активен.")
    try:
        recovered = await asyncio.wait_for(database.recover_stuck_deferred_pm_jobs(stuck_seconds=1), timeout=30.0)
        if recovered:
            logger.info("Recovered %d stuck deferred_pm_jobs after restart.", recovered)
    except Exception as rec_err:
        logger.warning("Failed to recover stuck deferred_pm_jobs on startup: %s", rec_err)

    tick = 0
    while True:
        try:
            if tick % DEFERRED_PM_CLEANUP_INTERVAL_TICKS == 0:
                try:
                    cleaned = await asyncio.wait_for(database.cleanup_old_deferred_pm_jobs(days=14), timeout=30.0)
                    if cleaned:
                        logger.info("Cleaned up %d old deferred_pm_jobs.", cleaned)
                except Exception as clean_err:
                    logger.warning("deferred_pm_jobs cleanup failed: %s", clean_err)

            expired_jobs = await asyncio.wait_for(database.expire_overdue_deferred_pm_jobs(), timeout=30.0)
            for exp_job in expired_jobs:
                exp_chat_id = int(exp_job["chat_id"])
                if hasattr(assistant, "_cleanup_deferred_media") and exp_job.get("id") is not None:
                    assistant._cleanup_deferred_media(int(exp_job["id"]))
                exp_lang = str(exp_job.get("target_lang") or "ru").strip().lower()
                notice = (
                    "<i>На жаль, за відведений час мені не вдалося підготувати розбір цього питання через високе навантаження. Будь ласка, надішліть його ще раз, коли буде зручно.</i>"
                    if exp_lang == "uk" else
                    "<i>К сожалению, за отведённое время мне не удалось подготовить разбор этого вопроса из-за высокой нагрузки. Пожалуйста, отправьте его ещё раз, когда будет удобно.</i>"
                )
                send_res = await tg_safety.send_message(
                    bot_client,
                    exp_chat_id,
                    notice,
                    parse_mode="html",
                    timeout=min(25.0, TELEGRAM_REQUEST_TIMEOUT_SECONDS),
                    op="deferred_pm:expired_notice",
                    logger=logger,
                )
                if send_res is not None and not getattr(send_res, "ok", True):
                    logger.warning(
                        "Failed to deliver expired notice for deferred_pm_job #%s to chat_id=%s: %s",
                        exp_job.get("id"), exp_chat_id, getattr(send_res, "reason", None),
                    )
                try:
                    await asyncio.wait_for(
                        database.save_pm_message(exp_chat_id, "Assistant", notice, message_kind="pm_deferred_expired"),
                        timeout=30.0,
                    )
                except Exception as pm_err:
                    logger.warning("Failed to persist expired deferred_pm_job notice for chat_id=%s: %s", exp_chat_id, pm_err)

            job = await asyncio.wait_for(database.claim_due_deferred_pm_job(), timeout=30.0)
            if job:
                job_chat_id = int(job["chat_id"])
                lock = _pm_user_lock(job_chat_id)
                if lock.locked():
                    await asyncio.wait_for(
                        database.mark_deferred_pm_retry(
                            job["id"],
                            int(job.get("retry_count") or 0),
                            30,
                            job.get("last_error") or "user_lock_busy",
                        ),
                        timeout=30.0,
                    )
                else:
                    async with lock:
                        job_created_at = str(job.get("created_at") or "").strip()
                        already_answered = False
                        if job_created_at and hasattr(database, "has_pm_reply_since"):
                            try:
                                already_answered = await asyncio.wait_for(
                                    database.has_pm_reply_since(job_chat_id, job_created_at),
                                    timeout=15.0,
                                )
                            except Exception as stale_err:
                                logger.warning(
                                    "Failed to check staleness for deferred_pm_job #%s chat_id=%s: %s",
                                    job.get("id"), job_chat_id, stale_err,
                                )
                        if already_answered:
                            logger.info(
                                "Skipping deferred_pm_job #%s for chat_id=%s: newer pm_reply or unclosed pm_reply_deferred exists since %s.",
                                job.get("id"), job_chat_id, job_created_at,
                            )
                            await asyncio.wait_for(database.mark_deferred_pm_done(job["id"]), timeout=30.0)
                            if hasattr(assistant, "_cleanup_deferred_media") and job.get("id") is not None:
                                assistant._cleanup_deferred_media(int(job["id"]))
                        else:
                            deferred_job_timeout = float(os.getenv("DEFERRED_PM_JOB_TIMEOUT_SECONDS", "900"))
                            try:
                                await asyncio.wait_for(
                                    assistant.process_deferred_pm_job(bot_client, job),
                                    timeout=deferred_job_timeout,
                                )
                            except asyncio.TimeoutError:
                                logger.warning(
                                    "deferred_pm_job #%s timed out after %.0fs for chat_id=%s; scheduling retry.",
                                    job.get("id"), deferred_job_timeout, job_chat_id,
                                )
                                await asyncio.wait_for(
                                    database.mark_deferred_pm_retry(
                                        job["id"],
                                        int(job.get("retry_count") or 0),
                                        60,
                                        f"worker_timeout_{int(deferred_job_timeout)}s",
                                    ),
                                    timeout=30.0,
                                )
        except asyncio.CancelledError:
            break
        except Exception as e:
            runtime_guard.throttled_log(
                logging.WARNING,
                "deferred_pm_worker_loop_err",
                "Deferred PM worker loop error: %s: %r",
                type(e).__name__,
                e,
                logger=logger,
            )
        tick += 1
        await asyncio.sleep(DEFERRED_PM_POLL_SECONDS)


async def pm_ping_scheduler_task(bot_client):
    """Задача периодической проверки пингов в ЛС и живых групповых споров/годноты."""
    initial_delay = random.randint(120, 300)
    logger.info(
        "📅 Планировщик пингов в ЛС и групповых дискуссий активен (цикл %ss, стартовая задержка %ss).",
        GROUP_PING_CHECK_INTERVAL_SECONDS,
        initial_delay,
    )
    await asyncio.sleep(initial_delay)
    while True:
        try:
            if assistant.is_ping_quiet_hours():
                logger.debug("pm_ping_scheduler_task: quiet hours active in Europe/Moscow (22:00-09:00), skipping cycle.")
            else:
                try:
                    await asyncio.wait_for(
                        assistant.check_and_send_pm_pings(bot_client),
                        timeout=PING_PHASE_TIMEOUT_SECONDS,
                    )
                except asyncio.TimeoutError:
                    logger.error(
                        "PM pings timed out after %ss — проход прерван, цикл продолжается",
                        PING_PHASE_TIMEOUT_SECONDS,
                    )
                except Exception as e:
                    logger.error(f"Error in pm_ping_scheduler_task (PM pings): {e}")

                if not getattr(config, "SUMMON_ONLY_GROUP_MODE", False):
                    try:
                        await asyncio.wait_for(
                            assistant.check_and_send_group_activity_pings(bot_client),
                            timeout=PING_PHASE_TIMEOUT_SECONDS,
                        )
                    except asyncio.TimeoutError:
                        logger.error(
                            "Group activity pings timed out after %ss — проход прерван, цикл продолжается",
                            PING_PHASE_TIMEOUT_SECONDS,
                        )
                    except Exception as e:
                        logger.error(f"Error in pm_ping_scheduler_task (group pings): {e}")
                else:
                    logger.debug("pm_ping_scheduler_task: SUMMON_ONLY_GROUP_MODE active, skipping group activity ping scan.")
        except Exception as loop_err:
            logger.error(f"Global error in pm_ping_scheduler_task loop: {loop_err}")

        await asyncio.sleep(GROUP_PING_CHECK_INTERVAL_SECONDS)  # Проверка каждые 15 минут (PM-пинги держат свой 4ч pacing)

# Порог, после которого telethon перестаёт спать на FloodWait и поднимает
# исключение. По умолчанию он равен 60 с и НЕ задавался, а при request_retries=10
# это до 600 секунд сна ВНУТРИ одного await send_message — молча, потому что
# строка про сон идёт уровнем INFO у логгера telethon.client.users, а
# runtime_guard приглушает telethon до ERROR. Десять минут внутри одного вызова
# означают десять минут под удерживаемым замком диалога: следующее сообщение
# того же врача встаёт в очередь за ним.
#
# СВЕРЕНО С ИСХОДНИКАМИ БИБЛИОТЕКИ, не по памяти (telethon 1.42.0):
#   client/telegrambaseclient.py:254  flood_sleep_threshold: int = 60  — да, 60;
#   client/telegrambaseclient.py:249  request_retries: int = 5  — библиотечный
#     дефолт пять, десять ставим МЫ ниже при создании клиентов;
#   client/users.py:70   for attempt in retry_range(self._request_retries)
#   client/users.py:120  if e.seconds <= self.flood_sleep_threshold:
#   client/users.py:122      await asyncio.sleep(e.seconds)
# То есть сон действительно происходит ВНУТРИ одной попытки внутри одного await,
# логируется через self._log[__name__] на INFO, и повторяется до request_retries
# раз. Прежде это было записано как «верю агенту, помечаю непроверенным» —
# теперь проверено по коду. Оговорка сохраняется: «10 x (30 + 20) = 500 с» это
# ВЕРХНЯЯ ОЦЕНКА, потому что 30 с приходят из транспортного слоя, а не из этого
# цикла; сам цикл гарантирует только «до request_retries снов по порогу».
#
# Ноль здесь был бы хуже, а не лучше: FloodWait стал бы прилетать во все ~120
# вызовов assistant.py, где стоит голый except, и короткая задержка в пять секунд
# из «медленно, но доставлено» превратилась бы в «молча не доставлено». Поэтому
# порог небольшой, но не нулевой: короткое ожидание пересиживаем, длинное отдаём
# вызывающему. Полную границу по времени даёт только бюджет на вызове —
# tg_safety.guard; пока он подключён не везде, это ограничение сверху, а не
# гарантия.
#
# ДОЛГ P2 врач: в main.py tg_safety не подключён НИ В ОДНОЙ точке -> замер
#   29 июля 2026 разбором ast: 11 вызовов Telegram, из них 0 через tg_safety и 5
#   меняющих чат (:1352 публикация расшифровки голосового, :1437 отказ
#   распознавания, :2010 подтверждение закладки, :2082 и :2086 удаление
#   сообщений); у каждого голого await верхняя оценка сна внутри telethon
#   10 x (30 + 20) = 500 с при живом клиенте, и врач видит зависший бот без
#   единой строки в журнале. Для сравнения: assistant.py прошёл на tg_safety 11
#   вызовов из 93 (12%), summarizer.py — 0 из 4. Закрывать не здесь: перевод
#   отправок на tg_safety — работа лана доставки, а этот файл только объявляет
#   порог, поэтому долг помечен, а не починен.
TELETHON_FLOOD_SLEEP_THRESHOLD = max(0, _env_int("STOMCHAT_FLOOD_SLEEP_THRESHOLD", 20))

def _resolve_telethon_proxy():
    raw = (os.getenv("TG_PROXY") or "").strip()
    if not raw:
        return None
    from urllib.parse import urlparse
    import socks
    p = urlparse(raw)
    ptype = socks.HTTP if (p.scheme or "").lower().startswith("http") else socks.SOCKS5
    if p.hostname and p.port:
        return (ptype, p.hostname, int(p.port))
    return None

_TG_PROXY = _resolve_telethon_proxy()

def _enable_telethon_session_wal(session_name) -> None:
    """Переключает существующий SQLite файл .session Telethon в WAL + busy_timeout=30000."""
    if not session_name or not isinstance(session_name, str):
        return
    db_file = session_name if session_name.endswith(".session") else f"{session_name}.session"
    if not os.path.exists(db_file):
        return
    import sqlite3 as _sqlite3
    try:
        conn = _sqlite3.connect(db_file, timeout=30.0)
        try:
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
        finally:
            conn.close()
    except Exception as wal_err:
        logger.debug("Telethon session WAL switch skipped for %s: %s", db_file, wal_err)


_is_test_proc = runtime_guard._is_test_runner()
if not _is_test_proc:
    _enable_telethon_session_wal(config.SESSION_NAME)
    _enable_telethon_session_wal("bot_session")

# 1. Клиент Юзербота (Твой аккаунт) - только слушает
client = TelegramClient(
    MemorySession() if _is_test_proc else config.SESSION_NAME,
    config.API_ID,
    config.API_HASH,
    timeout=30,
    request_retries=10,
    connection_retries=1000,
    retry_delay=5,
    auto_reconnect=True,
    flood_sleep_threshold=TELETHON_FLOOD_SLEEP_THRESHOLD,
    proxy=_TG_PROXY,
)

# 2. Клиент Бота - слушает ЛС, группу, коллбеки, догоняет офлайн через catch_up=True
bot_client = TelegramClient(
    MemorySession() if _is_test_proc else 'bot_session',
    config.API_ID,
    config.API_HASH,
    timeout=30,
    request_retries=10,
    connection_retries=1000,
    retry_delay=5,
    auto_reconnect=True,
    catch_up=True,
    flood_sleep_threshold=TELETHON_FLOOD_SLEEP_THRESHOLD,
    proxy=_TG_PROXY,
)

# Wrapper to track bot's own outgoing message IDs for safety wipe commands
original_send_message = bot_client.send_message
async def patched_send_message(*args, **kwargs):
    text = None
    if len(args) > 1:
        text = args[1]
    elif "message" in kwargs:
        text = kwargs.get("message")

    has_file = bool(kwargs.get("file") or (len(args) > 2 and args[2]))
    entity = args[0] if len(args) > 0 else kwargs.get("entity")
    if not has_file:
        if not text or not (str(text) if text is not None else "").strip():
            logger.warning(f"bot_client.send_message: aborted sending empty message to entity={entity}")
            return None

    # Гарантированная зачистка Markdown-звездочек при отправке с parse_mode='html' (с защитой <pre>/<code>/<a>)
    parse_mode = kwargs.get("parse_mode")
    if str(parse_mode).lower() == "html" and text and isinstance(text, str):
        if "**" in text or re.search(r'(?m)^\s*\*\s+', text):
            protected_blocks = []

            def _stash_code(m):
                idx = len(protected_blocks)
                protected_blocks.append(m.group(0))
                return f"\x00TGMAIN{idx}\x00"

            text = re.sub(r'(?is)<(pre|code|a)\b[^>]*>[\s\S]*?</\1>', _stash_code, text)
            text = re.sub(r'(?m)^\s*\*\s+', '• ', text)
            text = re.sub(r'\*\*\*([^\n*]+?)\*\*\*', r'<b><i>\1</i></b>', text)
            text = re.sub(r'\*\*([^\n*]+?)\*\*', r'<b>\1</b>', text)
            text = re.sub(r'\*\*', '', text)
            for idx, orig in enumerate(protected_blocks):
                text = text.replace(f"\x00TGMAIN{idx}\x00", orig)
            if "message" in kwargs:
                kwargs["message"] = text
            elif len(args) > 1:
                args = list(args)
                args[1] = text
                args = tuple(args)

    # Защита от эскалации FloodWait: если чат на активном кулдауне, не стучимся в сеть Telegram
    try:
        import tg_safety
        cd = tg_safety.default_cooldown()
        rem = cd.remaining(entity)
        if rem > 0:
            logger.warning(
                "bot_client.send_message: chat %s is under flood cooldown (%.1fs remaining). "
                "Aborting send to avoid penalty escalation.", entity, rem
            )
            return None
    except Exception:
        pass

    try:
        sent_msg = await original_send_message(*args, **kwargs)
    except Exception as exc:
        try:
            from telethon.errors import FloodWaitError
            if isinstance(exc, FloodWaitError):
                wait_sec = getattr(exc, "seconds", 60) or 60
                import tg_safety
                tg_safety.default_cooldown().block(entity, wait_sec)
                logger.warning(
                    "bot_client.send_message: caught FloodWaitError %ds on entity=%s. Registered in tg_safety cooldown.",
                    wait_sec, entity
                )
        except Exception:
            pass
        raise
    if sent_msg and hasattr(sent_msg, 'id') and hasattr(sent_msg, 'peer_id'):
        try:
            # Пересчёт peer -> chat_id отдаём самой библиотеке. Ручная
            # арифметика здесь была верной (проверено на PeerChannel/PeerChat/
            # PeerUser), но она повторяет utils.get_peer_id и молча разойдётся
            # с ним, если Telethon добавит новый тип peer.
            chat_id = telethon_utils.get_peer_id(sent_msg.peer_id)
            if chat_id:
                await asyncio.wait_for(database.save_bot_sent_message(sent_msg.id, chat_id), timeout=30)
                # В общую таблицу messages сохраняем ТОЛЬКО сообщения из группы SOURCE_CHAT_ID,
                # чтобы исключить коллизии msg_id между личкой и группой в SQLite!
                if chat_id == config.SOURCE_CHAT_ID:
                    try:
                        reply_to_id = kwargs.get("reply_to")
                        if reply_to_id is None and len(args) > 3:
                            reply_to_id = args[3]
                        bot_text = getattr(sent_msg, 'message', '') or (text if isinstance(text, str) else '')
                        if bot_text:
                            await asyncio.wait_for(
                                database.save_message(
                                    msg_id=sent_msg.id,
                                    sender_id=(
                                        getattr(assistant, "BOT_ID", None)
                                        or getattr(config, "BOT_ID", None)
                                        or (getattr(config, "ENDOCHAT_BOT_ID", None) if _IS_ENDO_BOT else getattr(config, "STOMCHAT_BOT_ID", None))
                                        or FALLBACK_BOT_ID
                                        or getattr(sent_msg, 'sender_id', None)
                                    ),
                                    sender_name=(
                                        getattr(config, "BOT_DISPLAY_NAME", None)
                                        or (getattr(config, "ENDOCHAT_BOT_USERNAME", None) if _IS_ENDO_BOT else getattr(config, "STOMCHAT_BOT_USERNAME", None))
                                        or FALLBACK_BOT_USERNAME
                                        or ("EndoChat" if _IS_ENDO_BOT else "StomChat")
                                    ),
                                    sender_username=(
                                        getattr(assistant, "BOT_USERNAME", None)
                                        or getattr(config, "BOT_USERNAME", None)
                                        or (getattr(config, "ENDOCHAT_BOT_USERNAME", None) if _IS_ENDO_BOT else getattr(config, "STOMCHAT_BOT_USERNAME", None))
                                        or FALLBACK_BOT_USERNAME
                                    ).lstrip("@"),
                                    text=bot_text,
                                    date=getattr(sent_msg, 'date', None) or datetime.now(timezone.utc),
                                    reply_to_msg_id=reply_to_id,
                                ),
                                timeout=30,
                            )
                    except Exception as save_msg_err:
                        logger.debug(f"Could not save outgoing bot message to messages table: {save_msg_err}")
        except Exception as e:
            logger.error(f"Error saving bot outgoing message ID: {e}")
    return sent_msg

bot_client.send_message = patched_send_message


def start_media_analysis_workers():
    global _media_queue, _media_worker_tasks
    if _media_queue is None:
        _media_queue = asyncio.Queue(maxsize=MEDIA_QUEUE_MAX_SIZE)

    _media_worker_tasks = [task for task in _media_worker_tasks if not task.done()]
    while len(_media_worker_tasks) < MEDIA_WORKER_COUNT:
        worker_id = len(_media_worker_tasks) + 1
        _media_worker_tasks.append(
            runtime_guard.create_task(media_analysis_worker(worker_id), f"media_analysis_{worker_id}")
        )


async def stop_media_analysis_workers():
    global _media_worker_tasks
    if not _media_worker_tasks:
        return

    for task in _media_worker_tasks:
        task.cancel()
    await asyncio.gather(*_media_worker_tasks, return_exceptions=True)
    _media_worker_tasks = []


async def enqueue_media_analysis(messages, msg_id, text, media_type_hint=None, bulk=False, trigger_assistant=None):
    """
    Ставит медиа в очередь разбора. Возвращает True, если место нашлось.

    bulk=True — постановка пачкой из догоняющей синхронизации: там переполнение
    очереди штатно и не должно писать строку ERROR на каждый снимок.
    Непоставленные никуда не пропадают: в базе у них пустое media_description,
    и их подбирает recover_pending_media_analysis при следующих запусках.
    trigger_assistant=False — категорически запрещает вызывать ассистента в чат
    (для фонового догона истории и восстановления базы).
    """
    # Вызываем безусловно, а не только при _media_queue is None.
    # start_media_analysis_workers() идемпотентна: она отбрасывает завершившиеся
    # таски и добирает недостающие. Раньше её звали лишь на старте, поэтому
    # умерший воркер (по умолчанию он один) не поднимался никогда: очередь молча
    # заполнялась до предела, и дальше ВСЁ медиа уходило в logger.error без
    # анализа — до следующего перезапуска процесса.
    start_media_analysis_workers()

    if trigger_assistant is None:
        trigger_assistant = not bulk

    try:
        _media_queue.put_nowait((messages, msg_id, text, media_type_hint, trigger_assistant))
        # Запоминаем ВСЕ сообщения пачки, а не только msg_id: у альбома в базе
        # своя строка на каждый снимок, и догон нашёл бы остальные по пустому
        # описанию. Отмечаем только после успешной постановки — непоставленные
        # (QueueFull) догон обязан подобрать.
        _remember_queued_media([getattr(m, "id", None) for m in messages] + [msg_id])
        logger.info("media analysis queued msg_id=%s queue_size=%s", msg_id, _media_queue.qsize())
        return True
    except asyncio.QueueFull:
        # В живой работе переполнение — авария: снимок коллеги остался без
        # разбора. В догоняющей синхронизации оно ОЖИДАЕМО (см. bulk=True):
        # за месяц простоя набираются сотни медиа (по локальному снимку около
        # 985) при очереди на 128,
        # и 857 строк ERROR подряд только топят журнал.
        if bulk:
            return False
        logger.error(
            "media analysis queue full; skipped msg_id=%s queue_size=%s max_size=%s",
            msg_id,
            _media_queue.qsize(),
            MEDIA_QUEUE_MAX_SIZE,
        )
        return False


def _resolve_group_fetch_client():
    """Выбирает активный клиент для чтения сообщений группы по ID (channels.getMessages)."""
    if _CLIENT_IS_BOT_DUPLICATE:
        return bot_client
    return client


def _is_bot_authored_media_message(message, bot_id: int | None, *, fetch_client=None) -> bool:
    """True для исходящих/ботских сообщений (например, собственных PDF-дайджестов бота)."""
    if message is None:
        return False
    if fetch_client is not None and fetch_client is bot_client and getattr(message, "out", False) is True:
        return True
    if _is_bot_authored_hc_msg(message, bot_id):
        return True
    sender = getattr(message, "sender", None)
    sender_uname = getattr(sender, "username", None)
    if isinstance(sender_uname, str):
        norm_uname = sender_uname.lstrip("@").lower()
        if norm_uname and norm_uname in set(bot_mention_names()):
            return True
    return False


async def recover_pending_media_analysis():
    if MEDIA_RECOVERY_LIMIT <= 0:
        return

    try:
        pending = await asyncio.wait_for(
            database.get_pending_media_message_ids(MEDIA_RECOVERY_LIMIT),
            timeout=30,
        )
    except Exception as rec_err:
        logger.warning("pending media recovery lookup postponed: %s", rec_err)
        return

    if not pending:
        return

    # Отбрасываем то, что уже стоит в очереди этого запуска. sync_history шёл
    # прямо перед догоном и поставил свежие снимки сам, а описание в базе
    # появится только ПОСЛЕ разбора — по базе они всё ещё «ожидающие». Без этого
    # отсева пять самых свежих снимков уезжали в платный Vision дважды на каждом
    # рестарте. Фильтруем до запроса в Telegram: заодно не тянем те же файлы.
    pending = [row for row in pending if row[0] not in _QUEUED_MEDIA_IDS]
    if not pending:
        logger.info("pending media recovery: всё уже в очереди этого запуска, догон не нужен")
        return

    id_to_text = {msg_id: text for msg_id, text, _media_type in pending}
    id_to_media_type = {msg_id: media_type for msg_id, _text, media_type in pending}
    ids = list(id_to_text.keys())
    try:
        fetch_client = _resolve_group_fetch_client()
        if fetch_client is client:
            try:
                me_u = await asyncio.wait_for(client.get_me(), timeout=10)
            except Exception:
                me_u = None
            if getattr(me_u, "bot", False) is True and bot_client is not None:
                # channels.GetMessagesRequest(ids=...) разрешён ботам; используем авторизованного бота группы
                fetch_client = bot_client
        messages = await asyncio.wait_for(
            fetch_client.get_messages(config.SOURCE_CHAT_ID, ids=ids),
            timeout=TELEGRAM_REQUEST_TIMEOUT_SECONDS,
        )
    except Exception as rec_fetch_err:
        if type(rec_fetch_err).__name__ in ("ChannelInvalidError", "BotMethodInvalidError", "ChannelPrivateError"):
            logger.warning("pending media recovery skipped (%s): %s", type(rec_fetch_err).__name__, rec_fetch_err)
        else:
            logger.exception("pending media recovery telegram fetch failed")
        return

    if not isinstance(messages, list):
        messages = [messages]

    rec_bot_id = _resolve_health_check_bot_id()
    queued = 0
    for idx, message in enumerate(messages):
        target_id = ids[idx] if idx < len(ids) else None
        if not message:
            if target_id:
                logger.info("pending media recovery: msg_id=%s not found in Telegram (deleted), marking unavailable", target_id)
                await database.update_media_description(target_id, MEDIA_UNAVAILABLE_MARK)
            continue
        msg_id = message.id
        is_bot_msg = _is_bot_authored_media_message(message, rec_bot_id, fetch_client=fetch_client)
        if not is_bot_msg:
            try:
                is_bot_msg = bool(
                    await asyncio.wait_for(
                        database.is_bot_message_or_sender(msg_id, rec_bot_id, config.SOURCE_CHAT_ID),
                        timeout=10,
                    )
                )
            except Exception as bot_chk_err:
                logger.debug("pending media recovery bot check skipped msg_id=%s: %s", msg_id, bot_chk_err)
        if is_bot_msg:
            logger.info(
                "pending media recovery skipped msg_id=%s: bot-authored outgoing message, marking skipped",
                msg_id,
            )
            await database.update_media_description(msg_id, MEDIA_BOT_SKIP_MARK)
            continue
        media_type_hint = id_to_media_type.get(msg_id)
        # Подсказка из базы (media_type строкой) остаётся в силе: строка попала в
        # выборку именно потому, что медиа у неё было. Но если Telegram отдал
        # сообщение, судим по нему тем же единым правилом, что и живой путь.
        if not (clinical_media_kind(message) or media_type_hint):
            logger.info("pending media recovery skipped msg_id=%s: telegram media missing, marking unavailable", msg_id)
            await database.update_media_description(msg_id, MEDIA_UNAVAILABLE_MARK)
            continue
        # Проверяем свежесть сообщения: если оно пришло недавно (до 45 мин назад),
        # это живое клиническое обращение, отправленное прямо перед рестартом или во время него.
        # Для него ОБЯЗАТЕЛЬНО должен сработать ассистент (trigger_assistant=True, bulk=False).
        is_fresh = False
        msg_dt = getattr(message, 'date', None)
        if msg_dt:
            try:
                if hasattr(msg_dt, "astimezone"):
                    m_utc = msg_dt.astimezone(timezone.utc).replace(tzinfo=None)
                elif hasattr(msg_dt, "tzinfo") and msg_dt.tzinfo is not None:
                    m_utc = msg_dt.replace(tzinfo=None)
                else:
                    m_utc = msg_dt
                age_m = (datetime.now(timezone.utc).replace(tzinfo=None) - m_utc).total_seconds() / 60.0
                if age_m <= 45.0:
                    is_fresh = True
            except Exception:
                pass

        _summon_only_rec = (
            bool(getattr(config, "SUMMON_ONLY_GROUP_MODE", False))
            and not bool(getattr(config, "ENABLE_PASSIVE_MEDIA", False))
        )
        if await enqueue_media_analysis(
            [message],
            msg_id,
            id_to_text.get(msg_id) or message.message or "",
            media_type_hint=media_type_hint,
            bulk=True,
            trigger_assistant=(is_fresh and not _summon_only_rec),
        ):
            queued += 1

    logger.info("pending media recovery queued=%s scanned=%s", queued, len(pending))
    return queued


async def media_recovery_task():
    """
    Периодический догон неразобранных снимков.

    Догон вызывался РОВНО ОДИН раз за запуск и брал MEDIA_RECOVERY_LIMIT строк.
    Замер по копии боевой базы: 745 снимков без описания, самый старый от
    2026-01-29. При пяти за запуск это 149 перезапусков, а перезапусков по
    журналу выходит 14 за 35 суток — то есть порядка 372 суток, чтобы разобрать
    накопленное. Практически это «никогда»: врач присылает рентген, бот молчит,
    и никто не знает, что снимок стоит в очереди длиной в год.

    Очередь разбора живёт в памяти и умирает вместе с процессом, поэтому
    восстановление обязано быть повторяющимся, а не однократным.

    Темп ограничен не числом, а пропускной способностью воркера: за такт
    доливаем не больше MEDIA_RECOVERY_LIMIT и только если в очереди есть место.
    Воркер один, разбор снимка — десятки секунд, так что очередь сама держит
    темп. Каждый разбор идёт через платный Vision, и это осознанная цена: снимок
    без описания выпадает и из дайджеста, и из справки, то есть клинический
    материал теряется целиком.

    Когда неразобранного не остаётся, задача молчит: в журнал пишем только такты,
    на которых что-то реально поставлено.
    """
    if MEDIA_RECOVERY_LIMIT <= 0:
        logger.info("media recovery disabled (MEDIA_RECOVERY_LIMIT=0)")
        return

    while True:
        await asyncio.sleep(MEDIA_RECOVERY_INTERVAL_SECONDS)
        try:
            if _media_queue is not None and _media_queue.full():
                continue
            queued = await recover_pending_media_analysis()
            if queued:
                logger.info("media recovery tick queued=%s", queued)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("media recovery tick failed")


MEDIA_ANALYSIS_ITEM_TIMEOUT_SECONDS = float(os.getenv("MEDIA_ANALYSIS_ITEM_TIMEOUT_SECONDS", "300"))
MEDIA_ANALYSIS_MAX_RETRIES = 2
_media_retry_counts: dict[int, int] = {}


async def media_analysis_worker(worker_id):
    while True:
        queue_item = await _media_queue.get()
        if len(queue_item) >= 5:
            messages, msg_id, text, media_type_hint, trigger_assistant = queue_item[:5]
        else:
            messages, msg_id, text, media_type_hint = queue_item
            trigger_assistant = True
        try:
            await asyncio.wait_for(
                process_media_message(
                    messages, msg_id, text, media_type_hint=media_type_hint, trigger_assistant=trigger_assistant
                ),
                timeout=MEDIA_ANALYSIS_ITEM_TIMEOUT_SECONDS,
            )
            _media_retry_counts.pop(msg_id, None)
        except asyncio.CancelledError:
            raise
        except (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError) as transient_err:
            attempts = _media_retry_counts.get(msg_id, 0) + 1
            if attempts <= MEDIA_ANALYSIS_MAX_RETRIES:
                _media_retry_counts[msg_id] = attempts
                logger.warning(
                    "media analysis transient error worker=%s msg_id=%s (attempt %d/%d): %s — leaving unpoisoned for retry",
                    worker_id, msg_id, attempts, MEDIA_ANALYSIS_MAX_RETRIES + 1, transient_err,
                )
                try:
                    _media_queue.put_nowait((messages, msg_id, text, media_type_hint, trigger_assistant))
                except asyncio.QueueFull:
                    logger.warning("media queue full while requeuing msg_id=%s; recovery loop will retry later", msg_id)
            else:
                _media_retry_counts.pop(msg_id, None)
                logger.error(
                    "media analysis exhausted retries worker=%s msg_id=%s: %s",
                    worker_id, msg_id, transient_err,
                )
                try:
                    await database.update_media_description(msg_id, "[медиа — ошибка анализа]")
                except Exception as mark_err:
                    logger.warning("Could not mark failed media msg_id=%s: %s", msg_id, mark_err)
        except Exception:
            _media_retry_counts.pop(msg_id, None)
            logger.exception("media analysis worker failed worker=%s msg_id=%s", worker_id, msg_id)
            # Mark as permanently failed so recover_pending_media_analysis stops retrying on every restart
            try:
                await database.update_media_description(msg_id, "[медиа — ошибка анализа]")
            except Exception as mark_err:
                logger.warning("Could not mark failed media msg_id=%s: %s", msg_id, mark_err)
        finally:
            _media_queue.task_done()


def bot_mention_names():
    """
    Имена, по которым бота зовут в группе, — реальное и запасное.
    """
    names = []
    resolved = getattr(assistant, "BOT_USERNAME", None)
    if resolved:
        names.append(resolved.lower())
    cfg_uname = getattr(config, "BOT_USERNAME", None)
    if cfg_uname:
        clean_cfg = str(cfg_uname).lstrip("@").lower()
        if clean_cfg and clean_cfg not in names:
            names.append(clean_cfg)
    own_env_key = "ENDOCHAT_BOT_USERNAME" if _IS_ENDO_BOT else "STOMCHAT_BOT_USERNAME"
    for env_key in ("BOT_USERNAME", own_env_key):
        val = (os.getenv(env_key) or "").lstrip("@").lower()
        if val and val not in names:
            names.append(val)
    for fallback in ("docendo_bot", "docendobot", "stomchat_bot", "stomat_bot", "endohelp_bot", "endochatbot", "endo_bot"):
        if fallback not in names:
            names.append(fallback)
    return names


def strip_bot_mention(text):
    """
    Возвращает (было_ли_упоминание, текст_без_упоминания).

    Граница слова обязательна: «@stomchat_bot_old» — это другой аккаунт, и
    засчитывать его за обращение к нам нельзя.
    """
    if not text:
        return False, ""
    found = False
    cleaned = text
    for name in bot_mention_names():
        pattern = re.compile(rf"(?i)@{re.escape(name)}\b")
        if pattern.search(cleaned):
            found = True
            cleaned = pattern.sub(" ", cleaned)
    return found, " ".join(cleaned.split())


def _remove_temp_file(path):
    if not path:
        return
    try:
        path = os.fspath(path)
        if os.path.exists(path):
            os.remove(path)
    except OSError as exc:
        logger.warning("temporary media cleanup failed path=%s: %s", path, exc)


VOICE_DOWNLOAD_TIMEOUT_SECONDS = 120
VOICE_TRANSCRIBE_TIMEOUT_SECONDS = 60

# Накладные ОДНОГО голосового поверх скачивания и самой расшифровки: запас на
# подъём подпроцесса расшифровки (blocking_tools._SUBPROCESS_STARTUP_SLACK_SECONDS
# = 30 с, родитель ждёт на столько дольше, чем выдал ребёнку) плюс правка
# терминов (blocking_tools.correct_dental_transcription_async, timeout=80 по
# умолчанию) плюс запас на файловые операции (10 с). Числа взяты из бюджетов
# нижестоящих этапов; вложенность проверяет test_voice_offline.py.
VOICE_ITEM_OVERHEAD_SECONDS = 240
# Худший случай одного голосового целиком. Из слагаемых, а не отдельным числом.
VOICE_ITEM_BUDGET_SECONDS = (
    VOICE_DOWNLOAD_TIMEOUT_SECONDS + VOICE_TRANSCRIBE_TIMEOUT_SECONDS + VOICE_ITEM_OVERHEAD_SECONDS
)
# Сколько голосовых из офлайн-окна догоняем за один заход.
#
# Предел обязателен: окна догона по журналу доходят до 587 сообщений (bot.log,
# июль; максимум мая по bot.log.1 — 134), а расшифровка платная и медленная.
# Очередь без предела означала бы часы Whisper на каждом подъёме. Отброшенное НЕ
# исчезает молча: id уходят в журнал, а строка в базе получает
# VOICE_UNRECOGNIZED_MARK.
VOICE_BACKLOG_MAX_ITEMS = max(0, _env_int("STOMCHAT_VOICE_BACKLOG_MAX", 10))
# Общий бюджет захода догона. Выведен так, чтобы в него гарантированно влезало
# минимум два худших голосовых: догон, в который не влезает даже одна диктовка, —
# это не догон. Каждое отдельное голосовое ограничено МИНИМУМОМ из своего бюджета
# и ОСТАТКА общего (см. transcribe_voice_backlog), поэтому внутренний срок не
# может пережить внешний ни при каком значении переменной окружения.
VOICE_BACKLOG_TOTAL_SECONDS = max(
    VOICE_ITEM_BUDGET_SECONDS * 2,
    _env_int("STOMCHAT_VOICE_BACKLOG_SECONDS", 1800),
)
# Ниже этого остатка следующее голосовое не начинается. Попытка «на 0.2 с»
# провалится гарантированно, но заплатит скачиванием, запуском подпроцесса и
# строкой в журнале: без порога исчерпанный бюджет превращался бы не в один
# честный отказ «времени не осталось», а в десять бессмысленных попыток.
VOICE_BACKLOG_MIN_ITEM_SECONDS = 15

# «Аудио разобрано, речи в нём нет». Единственный класс отказа, о котором в
# группе говорить не надо: терять нечего, а реплика бота на каждый чужой шум —
# это шум в чате 749 врачей. Все остальные причины — НАШ отказ, и о нём врач
# обязан узнать сразу (в ЛС так и сделано, assistant.py).
VOICE_FAILURE_SILENCE = "silence"

# Отметка «голосовое было, расшифровки нет».
#
# Без неё строка голосового в базе неотличима от стикера или пустого сообщения:
# text='', has_media=0, media_type=NULL — никакого признака, что это была
# диктовка врача. Замер по stomat_archive.db: 395 строк без подписи, и
# восстановить пост-фактум нельзя ни одну. Отметка ставится ТОЛЬКО на нашем
# отказе и только в пустую строку — подпись к аудиофайлу не затирается.
VOICE_UNRECOGNIZED_MARK = "[голосовое — расшифровка не получена]"

# Whisper на тишине, шуме и обрывках стабильно выдаёт один и тот же набор
# фраз. Публиковать их как расшифровку нельзя: в чате это выглядит как реплика
# коллеги, а в базе становится текстом сообщения и уезжает в дайджест.
SILENCE_HALLUCINATIONS = {
    "you", "thank you", "bye", "подпишитесь",
    "продолжение следует", "редактор субтитров", "субтитры",
    "youtube", "собачья чушь", "спасибо",
    "дима торжок", "dimatorzhok", "dima torzhok",
    "субтитры сделал", "синецкая", "перевод субтитров",
    "переведено", "озвучено", "тишина", "[тишина]", "тишина.", "тишина...",
}


def is_voice_message(message):
    """
    Голосовое, присланный аудиофайл (включая документ audio/*), или видео-сообщение (кружочек).
    Правило ОДНО на все места пути.

    Догоняющая синхронизация про голосовые не знала вообще, а живой обработчик
    решал сам двумя строками у себя внутри. clinical_media_kind сюда не годится:
    для голосового он возвращает None — это не клинический снимок, — и именно
    из-за этого голосовое не попадало ни в очередь разбора медиа, ни в догон
    неразобранного (тот выбирает строки с has_media = 1).

    Проверка на MagicMock сохранена: у мока «есть» любой атрибут, и подставное
    текстовое сообщение в тестах иначе считалось бы голосовым.
    """
    for attribute in ("voice", "audio", "video_note"):
        value = getattr(message, attribute, None)
        if value is not None and type(value).__name__ != "MagicMock":
            return True
    doc = getattr(message, "document", None)
    if doc is not None and type(doc).__name__ != "MagicMock":
        return audio_document(message) is not None
    return False


async def transcribe_group_voice(message):
    """
    Расшифровывает голосовое из группы. Возвращает (текст, причина_отказа).

    Причина ВОЗВРАЩАЕТСЯ, а не только пишется в журнал. Раньше все шесть тупиков
    отдавали одно и то же None, и вызывающий не мог отличить «в аудио нет речи»
    от «мы не смогли его обработать». В группе это выливалось в полную тишину на
    любом отказе: врач видел своё голосовое и был уверен, что бот его услышал, —
    а в базе оставался text='' и случай выпадал из дайджеста, из контекста
    ответов и из поиска. В ЛС на том же отказе бот отвечает (assistant.py).

    VOICE_FAILURE_SILENCE означает «аудио дошло и разобрано, речи в нём нет».
    Всё остальное — наш отказ, о котором в чате надо сказать вслух.

    download_media собственного таймаута не имеет: на подвисшей загрузке
    обработчик стоял неограниченно долго, а вместе с ним стояло и всё, что
    шло после него в том же таске.
    """
    temp_path = None
    msg_id = getattr(message, "id", None)
    try:
        # Тот же каталог, что у остального медиа: иначе голосовые ложатся туда,
        # куда уборщик не заходит.
        os.makedirs(MEDIA_TEMP_DIR, exist_ok=True)
        temp_path = await asyncio.wait_for(
            message.download_media(file=os.path.join(MEDIA_TEMP_DIR, "")),
            timeout=VOICE_DOWNLOAD_TIMEOUT_SECONDS,
        )
        if not temp_path or not os.path.exists(temp_path):
            # Раньше этот тупик не оставлял вообще ничего: ни строки в журнале,
            # ни ответа врачу. Отличить его от «Whisper не смог» было нельзя.
            logger.warning("voice download produced no file msg_id=%s", msg_id)
            return None, "скачивание не дало файла"

        import blocking_tools
        import gemini_client as _gc

        # Attempt 1: Gemini multimodal (audio bytes -> transcript in one API call).
        # Определяем длительность для adaptive timeout.
        _duration = 0.0
        try:
            _media_attr = (
                getattr(message, "video_note", None)
                or getattr(message, "voice", None)
                or getattr(message, "audio", None)
            )
            _duration = float(getattr(_media_attr, "duration", 0) or 0)
        except Exception:
            pass
        _is_video_note = (
            getattr(message, "video_note", None) is not None
            and type(getattr(message, "video_note", None)).__name__ != "MagicMock"
        )

        try:
            gemini_text, gemini_err = await asyncio.wait_for(
                _gc.transcribe_audio_gemini_multimodal(
                    temp_path,
                    duration_secs=_duration,
                    is_video_note=_is_video_note,
                ),
                timeout=max(90.0, VOICE_TRANSCRIBE_TIMEOUT_SECONDS + 30.0),
            )
        except asyncio.TimeoutError:
            gemini_text, gemini_err = None, "gemini multimodal stt timeout"
        if gemini_err is None:
            # Gemini succeeded (gemini_text may be "" for silence)
            transcribed = gemini_text
            error = None
        else:
            logger.info(
                "Gemini multimodal STT failed (%s), falling back to Groq Whisper msg_id=%s",
                gemini_err, msg_id,
            )
            transcribed, error = await blocking_tools.transcribe_audio_async(
                temp_path, timeout=VOICE_TRANSCRIBE_TIMEOUT_SECONDS
            )

        if error:
            logger.warning("voice transcription failed msg_id=%s: %s", msg_id, error)
            return None, f"whisper: {error}"
        if not transcribed:
            return None, VOICE_FAILURE_SILENCE

        # Предотвращение лишних трат токенов и задержки: отсекаем галлюцинации Whisper ДО вызова LLM
        clean_raw = transcribed.lower().rstrip(".").rstrip(",").strip()
        if clean_raw in SILENCE_HALLUCINATIONS or (
            len(clean_raw) < 45 and any(h in clean_raw for h in ("дима торжок", "dimatorzhok", "субтитры сделал", "редактор субтитров", "синецкая"))
        ):
            logger.info("voice transcription discarded as silence hallucination pre-correction msg_id=%s", msg_id)
            return None, VOICE_FAILURE_SILENCE

        corrected = await blocking_tools.correct_dental_transcription_async(transcribed.strip())
        text = (corrected or transcribed).strip()
        if not text:
            return None, VOICE_FAILURE_SILENCE

        clean_transcribed = text.lower().rstrip(".").rstrip(",").strip()
        if clean_transcribed in SILENCE_HALLUCINATIONS or (
            len(clean_transcribed) < 45 and any(h in clean_transcribed for h in ("дима торжок", "dimatorzhok", "субтитры сделал", "редактор субтитров", "синецкая"))
        ):
            logger.info("voice transcription discarded as silence hallucination msg_id=%s", msg_id)
            return None, VOICE_FAILURE_SILENCE
        return text, None
    except asyncio.TimeoutError:
        logger.warning("voice download timed out msg_id=%s", msg_id)
        return None, f"таймаут скачивания {VOICE_DOWNLOAD_TIMEOUT_SECONDS} с"
    except asyncio.CancelledError:
        # Отмену пропускаем наружу: её выставляет внешний бюджет догона, и
        # превращать её в «отказ расшифровки» нельзя — задача обязана умереть.
        raise
    except Exception as audio_err:
        logger.error(f"Error handling group voice message: {audio_err}")
        return None, f"{type(audio_err).__name__}: {audio_err}"
    finally:
        _remove_temp_file(temp_path)


async def _publish_voice_transcription(chat_id, msg_id, text):
    """Публикует расшифровку реплаем на исходное голосовое."""
    try:
        # Регистрировать сообщение в bot_sent_messages здесь не нужно:
        # bot_client.send_message обёрнут patched_send_message, который делает
        # это для КАЖДОЙ отправки бота.
        escaped_text = html.escape(str(text or ""))
        payload = f"🎤 <b>[Транскрипция голосового]:</b> «{escaped_text}»"
        chunks = (
            html_safe.split_html(payload, limit=4000)
            if html_safe.tg_utf16_len(payload) > 4000
            else [payload]
        ) or [payload]
        all_ok = True
        for idx, chunk in enumerate(chunks):
            outcome = await tg_safety.send_message(
                bot_client,
                chat_id,
                chunk,
                reply_to=(msg_id if idx == 0 else None),
                parse_mode='html',
                timeout=min(25.0, TELEGRAM_REQUEST_TIMEOUT_SECONDS),
                op="send_message:voice_transcription",
            )
            if not bool(outcome.ok):
                all_ok = False
        return all_ok
    except Exception as send_err:
        logger.error("failed to post voice transcription msg_id=%s: %s", msg_id, send_err)
        return False


# Окно между жалобами на отказ расшифровки. Отказы приходят не по одному:
# причина у них общая (упал ключ Whisper, умер подпроцесс, не нашёлся ffmpeg), а
# диктовка идёт серями — по архиву 68 серий из двух и более голосовых подряд,
# самая длинная 19. Без окна сломанный Whisper выдал бы 19 строк «не удалось
# распознать» подряд в чат на 749 врачей, то есть превратил полезное признание
# в спам.
VOICE_FAILURE_NOTICE_COOLDOWN_SECONDS = max(
    60, _env_int("STOMCHAT_VOICE_FAILURE_NOTICE_COOLDOWN_SECONDS", 600))
# Сколько ключей помним. Ключ — пара (чат, автор), а личных диалогов столько же,
# сколько врачей, так что границу ставим и выбрасываем самую старую запись.
_VOICE_FAILURE_NOTICE_MAX_KEYS = 512
# (chat_id, sender_id) -> [момент последней жалобы (monotonic), подавлено с тех пор]
_VOICE_FAILURE_NOTICE = {}


def _voice_failure_notice_allowed(chat_id, sender_id=None):
    """
    Пора ли снова жаловаться. Возвращает (можно, сколько подавлено).

    Окно держится на пару (чат, АВТОР), а не на чат целиком. Узнать об отказе
    должен тот, чьё голосовое не распознали: при окне на весь чат сломанный
    Whisper сообщал бы первому врачу и молчал остальным, а они как раз и
    остались бы в уверенности, что бот их услышал. Серия от одного врача при
    этом всё равно схлопывается в одну строку.

    Часы берутся монотонные, а не стенные: скачок стенных часов назад запер бы
    жалобы на величину скачка — ровно тот дефект, который в этом проекте уже
    запирал пассивный триггер на восемь тысяч лет по метке «9999-12-31».
    """
    key = (chat_id, sender_id)
    now = time.monotonic()
    record = _VOICE_FAILURE_NOTICE.get(key)
    if record is None or now - record[0] >= VOICE_FAILURE_NOTICE_COOLDOWN_SECONDS:
        suppressed = record[1] if record else 0
        if len(_VOICE_FAILURE_NOTICE) >= _VOICE_FAILURE_NOTICE_MAX_KEYS and record is None:
            # Выбрасываем самую старую запись, а не молча растём.
            oldest = min(_VOICE_FAILURE_NOTICE, key=lambda item: _VOICE_FAILURE_NOTICE[item][0])
            _VOICE_FAILURE_NOTICE.pop(oldest, None)
        _VOICE_FAILURE_NOTICE[key] = [now, 0]
        return True, suppressed
    record[1] += 1
    return False, record[1]


async def _notify_voice_failure(chat_id, msg_id, reason, sender_id=None):
    """
    Одна строка в чат на НАШ отказ расшифровки, не чаще раза в окно.

    Все тупики голосового пути молчали: врач видел своё голосовое, был уверен,
    что бот его услышал, и диктовку не повторял — а в базе оставалась пустая
    строка, то есть случай выпадал из дайджеста, из контекста и из поиска. В ЛС
    ровно на этом месте бот отвечает («❌ Не удалось распознать аудио»,
    assistant.py), в группе не отвечал.

    Текст один на все причины: врачу важно только «услышали или нет», разбор
    причины — дело журнала, куда она и уходит рядом. Подавленные жалобы не
    исчезают: их число уходит в журнал и в следующую жалобу, потому что «не
    распознано одно» и «не распознано двадцать» — это разные новости.
    """
    allowed, suppressed = _voice_failure_notice_allowed(chat_id, sender_id)
    if not allowed:
        logger.warning("voice failure NOT notified (окно тишины) msg_id=%s reason=%s "
                       "подавлено подряд=%s chat=%s sender=%s",
                       msg_id, reason, suppressed, chat_id, sender_id)
        return False

    logger.warning("voice failure notified msg_id=%s reason=%s подавлено до этого=%s",
                   msg_id, reason, suppressed)
    tail = ""
    if suppressed:
        tail = (f" Пока молчал, не распознал ещё {suppressed} — "
                "видимо, распознавание лежит.")
    try:
        outcome = await tg_safety.send_message(
            bot_client,
            chat_id,
            "❌ <i>Не удалось распознать аудио. "
            "Повторите или напишите текстом." + tail + "</i>",
            reply_to=msg_id,
            parse_mode='html',
            timeout=min(25.0, TELEGRAM_REQUEST_TIMEOUT_SECONDS),
            op="send_message:voice_failure_notice",
        )
        return bool(outcome.ok)
    except Exception as send_err:
        logger.error("failed to notify voice failure msg_id=%s: %s", msg_id, send_err)
        return False


async def _store_voice_text(msg_id, text, repair=None):
    """
    Дописывает расшифровку в базу и ПРОВЕРЯЕТ, что строка нашлась.

    Результат update_message_text не проверялся, а функция возвращает rowcount и
    0 при отсутствии строки, гася исключения внутрь лога базы (database.py). То
    есть при провалившемся save_message — а рядом на этот случай стоит громкий
    MESSAGE NOT PERSISTED — транскрипция уходила в чат, но в базу не попадала
    ВООБЩЕ, и ни одной строки об этом в журнале не появлялось. Класс тот же, что
    уже закрыли для save_message; update_message_text остался без проверки.

    repair — поля save_message для восстановления пропавшей строки. Вставка
    безопасна: save_message это INSERT OR IGNORE, существующую строку она не
    перезапишет. Без repair (догон, где полей автора на руках нет) остаётся
    громкая запись в журнал.
    """
    updated = await asyncio.wait_for(database.update_message_text(msg_id, text), timeout=30)
    if updated:
        return True

    logger.error(
        "VOICE TEXT NOT PERSISTED msg_id=%s — строки в базе нет, расшифровка не "
        "попадёт ни в дайджест, ни в контекст, ни в поиск",
        msg_id,
    )
    if not repair:
        return False

    saved = await asyncio.wait_for(database.save_message(**repair), timeout=30)
    if saved:
        logger.info("voice row re-inserted with transcription msg_id=%s", msg_id)
        return True
    logger.error("voice row repair failed msg_id=%s — расшифровка потеряна", msg_id)
    return False


async def _mark_voice_unrecognized(messages, reason):
    """
    Ставит в базе отметку «голосовое было, расшифровки нет».

    Зачем вообще: строка голосового (text='', has_media=0, media_type=NULL)
    неотличима от стикера и от пустого сообщения, поэтому потеря диктовки была
    невидима и невосстановима — замер по stomat_archive.db: 395 таких строк, и ни
    одну нельзя опознать как голосовое пост-фактум. С отметкой пропажа видна и в
    дайджесте, и глазами в базе.

    Непустой текст НЕ затирается: у аудиофайла бывает подпись, а расшифровка
    могла уже дойти другим путём. Поэтому сначала читаем строку.
    """
    marked = 0
    for message in messages:
        msg_id = getattr(message, "id", None)
        if msg_id is None:
            continue
        try:
            row = await asyncio.wait_for(database.get_text_by_id(msg_id), timeout=30)
            if row is None:
                logger.error(
                    "voice mark skipped msg_id=%s: строки в базе нет — сообщение не сохранилось",
                    msg_id,
                )
                continue
            if (row[1] or "").strip():
                continue
            if await _store_voice_text(msg_id, VOICE_UNRECOGNIZED_MARK):
                marked += 1
        except Exception:
            logger.exception("voice mark failed msg_id=%s", msg_id)
    if marked:
        logger.info("voice marked as unrecognized count=%s reason=%s", marked, reason)
    return marked


async def transcribe_voice_backlog(messages, source="sync"):
    """
    Расшифровывает голосовые, накопившиеся за офлайн. Возвращает число успешных.

    Чего не было: догон сохранял голосовое как обычное сообщение и на этом
    заканчивал. clinical_media_kind для голосового отдаёт None, значит
    has_media=0 — и в очередь разбора медиа оно не попадало ни из sync_history,
    ни из recover_pending_media_analysis (тот выбирает строки с has_media = 1 и
    пустым описанием). transcribe_group_voice в догоне не вызывался ни разу.
    Расшифровку получало РОВНО ОДНО голосовое окна — последнее сообщение, и то
    лишь потому, что sync_history прогоняет last_synced_message через
    handle_new_message. Остальные терялись молча и невосстановимо.

    Замер (stomat_archive.db, 117 847 сообщений; размеры окон — из bot.log):
    395 строк голосовых/аудио. При окне 17 сообщений (среднее мая) расшифровку
    получали 20, терялось 375 — 94.9%; при окне 37 (среднее июля) терялось 389;
    при окне 587 (максимум июля) — все 395. Диктовка идёт сериями: 68 серий из
    двух и более голосовых подряд, самая длинная — 19.

    Пределы обязательны и оба настоящие: не больше VOICE_BACKLOG_MAX_ITEMS
    голосовых и не дольше VOICE_BACKLOG_TOTAL_SECONDS на весь заход. Берём
    ПОСЛЕДНИЕ: свежую диктовку в чате ещё обсуждают. Отброшенное не исчезает
    молча — id уходят в журнал, а строки получают VOICE_UNRECOGNIZED_MARK.

    Отказы догона в чат не отправляются: после подъёма их может быть десяток
    подряд, и чат коллег получил бы десять «не распознал» про сообщения часовой
    давности. Живой путь отвечает врачу сразу — там отказ один и врач ещё ждёт.
    """
    if not messages:
        return 0

    fresh = []
    for message in messages:
        msg_id = getattr(message, "id", None)
        if msg_id is None or msg_id in _TRANSCRIBED_MSG_IDS:
            continue
        fresh.append(message)
    if not fresh:
        logger.info("voice backlog source=%s: всё уже расшифровано в этом запуске", source)
        return 0

    fresh.sort(key=lambda item: getattr(item, "id", 0))
    if VOICE_BACKLOG_MAX_ITEMS <= 0:
        work, dropped = [], list(fresh)
    else:
        work, dropped = fresh[-VOICE_BACKLOG_MAX_ITEMS:], fresh[:-VOICE_BACKLOG_MAX_ITEMS]

    # Отмечаем ДО первого скачивания, как это делает постановка медиа в очередь:
    # повторная доставка апдейта или второй проход синхронизации не должны
    # расшифровать и опубликовать то же голосовое второй раз.
    for message in work + dropped:
        _remember_transcribed(message.id)

    if dropped:
        logger.warning(
            "voice backlog truncated source=%s dropped=%s max=%s ids=%s — эти "
            "голосовые расшифрованы НЕ БУДУТ, в базе у них отметка «%s»",
            source, len(dropped), VOICE_BACKLOG_MAX_ITEMS,
            [message.id for message in dropped][:20], VOICE_UNRECOGNIZED_MARK,
        )
        await _mark_voice_unrecognized(dropped, "предел догона")

    deadline = asyncio.get_running_loop().time() + VOICE_BACKLOG_TOTAL_SECONDS
    done = 0
    failed = 0
    for index, message in enumerate(work):
        left = deadline - asyncio.get_running_loop().time()
        # Внутренний срок = МИНИМУМ из бюджета одного голосового и остатка
        # общего. Внутренний бюджет, не влезающий во внешний, — тот самый класс
        # дефекта, который в этом проекте всплывал четыре раза.
        item_budget = min(VOICE_ITEM_BUDGET_SECONDS, left)
        if item_budget < VOICE_BACKLOG_MIN_ITEM_SECONDS:
            rest = work[index:]
            logger.warning(
                "voice backlog out of budget source=%s limit=%s с dropped=%s ids=%s — "
                "остаток окна расшифрован не будет",
                source, VOICE_BACKLOG_TOTAL_SECONDS, len(rest),
                [item.id for item in rest][:20],
            )
            await _mark_voice_unrecognized(rest, "бюджет догона исчерпан")
            break

        try:
            text, failure = await asyncio.wait_for(
                transcribe_group_voice(message), timeout=item_budget
            )
        except asyncio.TimeoutError:
            text, failure = None, f"таймаут догона {item_budget:.0f} с"
        except asyncio.CancelledError:
            raise
        except Exception as backlog_err:
            text, failure = None, f"{type(backlog_err).__name__}: {backlog_err}"

        if text:
            stored = await _store_voice_text(message.id, text)
            await _publish_voice_transcription(
                getattr(message, "chat_id", None) or config.SOURCE_CHAT_ID, message.id, text
            )
            done += 1
            logger.info(
                "voice backlog transcribed msg_id=%s stored=%s chars=%s", message.id, stored, len(text)
            )
        else:
            failed += 1
            logger.warning("voice backlog item failed msg_id=%s reason=%s", message.id, failure)
            if failure != VOICE_FAILURE_SILENCE:
                await _mark_voice_unrecognized([message], failure)

    logger.info(
        "voice backlog done source=%s расшифровано=%s отказов=%s отброшено=%s из %s",
        source, done, failed, len(dropped), len(fresh),
    )
    return done


async def _mark_media_processed(messages, msg_id, reason):
    """
    Последняя отметка «медиа разобрано» на аварийных путях. Возвращает число строк.

    Зачем громко: провал самой этой отметки прежде глотался `except Exception:
    pass` — двумя одинаковыми блоками, на таймауте и на исключении. А отметка тут
    ровно для того, чтобы строка не осталась в состоянии «ещё не разбирали»:
    recover_pending_media_analysis такую строку тянет из Telegram и качает файл
    ЗАНОВО на каждом рестарте, вечно, тратя бюджет зрения на сообщение, которое
    уже признано неразбираемым. То есть молчал именно тот отказ, который и
    заводит бесконечный круг.
    """
    marked = 0
    try:
        for message in messages:
            await asyncio.wait_for(
                database.update_media_description(message.id, "-"), timeout=10
            )
            marked += 1
    except Exception as exc:
        logger.error(
            "media msg_id=%s НЕ отмечен как разобранный (%s; отмечено %s из %s; "
            "%s: %s) — строка остаётся в догоне и будет качаться заново на каждом "
            "рестарте",
            msg_id, reason, marked, len(messages), type(exc).__name__, exc,
        )
    return marked


async def process_media_message(messages, msg_id, text, media_type_hint=None, trigger_assistant=True):
    if messages:
        messages = sorted(messages, key=lambda m: getattr(m, "id", 0))
    files_to_analyze = []
    # Чьи именно снимки дошли до Vision. Нужно потому, что описание одно на
    # вызов, а строк в базе столько же, сколько сообщений в альбоме.
    analyzed_msg_ids = set()
    msg_file_map = {}
    media_description = None
    temp_paths = []

    try:
        os.makedirs(MEDIA_TEMP_DIR, exist_ok=True)
        for message in messages:
            try:
                temp_path = await asyncio.wait_for(
                    message.download_media(file=os.path.join(MEDIA_TEMP_DIR, "")),
                    timeout=MEDIA_DOWNLOAD_TIMEOUT_SECONDS,
                )
                if temp_path:
                    temp_paths.append(temp_path)

                    is_video_file = (
                        bool(message.video)
                        or media_type_hint == "video"
                        or (temp_path and temp_path.lower().endswith(('.mp4', '.mov', '.avi', '.mkv', '.webm', '.flv', '.m4v', '.wmv', '.3gp')))
                    )
                    if is_video_file:
                        logger.info(f"🎞️ Извлечение первого кадра из видео {message.id} ({temp_path})...")
                        frame_path = await extract_first_frame_async(
                            temp_path,
                            timeout=MEDIA_FRAME_TIMEOUT_SECONDS,
                        )
                        if frame_path:
                            files_to_analyze.append(frame_path)
                            temp_paths.append(frame_path)
                            analyzed_msg_ids.add(message.id)
                            msg_file_map[message.id] = frame_path
                    elif message.photo or image_document(message) is not None or media_type_hint == "photo":
                        files_to_analyze.append(temp_path)
                        analyzed_msg_ids.add(message.id)
                        msg_file_map[message.id] = temp_path
            except Exception as e:
                logger.warning(f"Failed to process a media item in album {msg_id}: {type(e).__name__}: {e}")

        if files_to_analyze:
            logger.info(f"📸 Анализ медиа (файлов: {len(files_to_analyze)}) в сообщении {msg_id}...")
            # Determine if the media message is a passive background upload or an active bot call
            is_passive_image = True
            if text:
                t_low = text.lower()
                if "бот" in t_low or "@" in t_low:
                    is_passive_image = False

            media_description = await asyncio.wait_for(
                vision.describe_image(files_to_analyze, caption=text, is_passive=is_passive_image),
                timeout=MEDIA_ANALYSIS_TIMEOUT_SECONDS,
            )
            if media_description:
                if hasattr(media_description, "image_urls") and media_description.image_urls:
                    from media_tools import cache_image_data_url
                    for idx, a_id in enumerate(sorted(analyzed_msg_ids)):
                        if idx < len(media_description.image_urls):
                            cache_image_data_url(a_id, media_description.image_urls[idx])

                # Извлекаем short_caption из VisionDescription, если он там есть
                _vision_short_caption = getattr(media_description, "short_caption", None)
                if not _vision_short_caption and media_description:
                    # Фоллбэк: сгенерировать из detailed на месте
                    import vision as _vision_mod
                    _vision_short_caption = _vision_mod.extract_fallback_short_caption(str(media_description), max_len=160)
                for message in messages:
                    # Описание относится ровно к тем файлам, которые попали в
                    # Vision. При частичном провале альбома (скачался один
                    # снимок из пяти) оно записывалось во ВСЕ строки: в дайджест
                    # и в контекст ассистента уходило «на снимке перфорация» под
                    # четырьмя чужими снимками, которых никто не видел.
                    row_description = (
                        media_description if message.id in analyzed_msg_ids else MEDIA_UNAVAILABLE_MARK
                    )
                    row_short_caption = _vision_short_caption if message.id in analyzed_msg_ids else None
                    await asyncio.wait_for(
                        database.update_media_description(message.id, row_description, short_caption=row_short_caption),
                        timeout=30,
                    )
                if len(analyzed_msg_ids) < len(messages):
                    logger.warning(
                        "media album partially prepared msg_id=%s analyzed=%s of %s — "
                        "остальным строкам поставлена отметка недоступности",
                        msg_id, len(analyzed_msg_ids), len(messages),
                    )
                logger.info(f"📝 Описание готово: {media_description}")
                logger.info("message_media_preview msg_id=%s text=%s", msg_id, media_description)

                # Пост-OCR проверка изображений (ловит спам-баннеры вроде «250$ в день» от новых аккаунтов)
                _first_media_msg = messages[0] if messages else None
                _album_msg_ids = [m.id for m in (messages or []) if getattr(m, "id", None)]
                _album_text = " ".join(
                    str(getattr(m, "message", "") or "").strip() for m in (messages or []) if getattr(m, "message", None)
                ).strip() or (text or "")
                _first_media_age = _message_age_seconds(getattr(_first_media_msg, "date", None))
                _is_live_media_ocr = bool(
                    _first_media_msg is not None
                    and (trigger_assistant or (_first_media_age is not None and _first_media_age <= 3600))
                )
                _skip_cdn_upload = False
                if _is_live_media_ocr and str(media_description or "").strip():
                    try:
                        _ocr_mod = await anti_spam.check_media_ocr_spam(
                            bot_client,
                            _first_media_msg,
                            text=_album_text,
                            media_description=str(media_description),
                            album_msg_ids=_album_msg_ids,
                            admin_ids=get_admin_user_ids(),
                            alert_ids=get_moderation_alert_ids(),
                        )
                        if _ocr_mod.action != "allow":
                            _skip_cdn_upload = True
                        if _ocr_mod.blocked:
                            await asyncio.wait_for(
                                database.delete_messages_by_ids(_album_msg_ids, chat_id=config.SOURCE_CHAT_ID),
                                timeout=15.0,
                            )
                            logger.warning("media_worker: spam banner deleted msg_id=%s album=%s action=%s", msg_id, _album_msg_ids, _ocr_mod.action)
                            return
                    except Exception as _ocr_err:
                        logger.warning("media_worker: anti_spam OCR check failed msg_id=%s: %s", msg_id, _ocr_err)

                # Сохранение снимков на постоянный CDN для Telegraph-дайджестов (EXIF/GPS/XMP вырезаются в upload_clinical_image_sync).
                # При отключении CDN, pii_present=True или сбое загрузки — локальная копия без EXIF в pdf_media_cache для PDF.
                _cdn_enabled = bool(getattr(config, "CLINICAL_IMAGE_PUBLIC_CDN", True))
                _media_meta = getattr(media_description, "metadata", None)
                _pii_present = isinstance(_media_meta, dict) and (_media_meta.get("pii_present") is True)
                if not _cdn_enabled:
                    logger.info("media_cdn_skipped msg_id=%s: CLINICAL_IMAGE_PUBLIC_CDN disabled", msg_id)
                elif _pii_present:
                    logger.info("media_cdn_skipped msg_id=%s: pii_present=true", msg_id)
                    runtime_guard.record_metric("cdn_skipped_pii", "pii_present")
                elif _skip_cdn_upload:
                    logger.info("media_cdn_skipped msg_id=%s: flagged by anti_spam", msg_id)
                _allow_cdn_upload = _cdn_enabled and not _pii_present and not _skip_cdn_upload
                _need_local_pdf_cache = {}
                if _allow_cdn_upload:
                    for analyzed_id, fpath in msg_file_map.items():
                        try:
                            cdn_url = await upload_clinical_image_async(fpath)
                            if cdn_url:
                                await database.update_media_remote_url(analyzed_id, cdn_url)
                                logger.info("media_cdn_saved msg_id=%s url=%s", analyzed_id, cdn_url)
                            else:
                                logger.warning("media_cdn_failed msg_id=%s: upload returned None for %s; falling back to pdf_media_cache", analyzed_id, fpath)
                                runtime_guard.record_metric("cdn_fail_to_pdf_cache", "upload_none")
                                _need_local_pdf_cache[analyzed_id] = fpath
                        except Exception as cdn_err:
                            logger.warning("media_cdn_failed msg_id=%s: %s; falling back to pdf_media_cache", analyzed_id, cdn_err)
                            runtime_guard.record_metric("cdn_fail_to_pdf_cache", "upload_exc")
                            _need_local_pdf_cache[analyzed_id] = fpath
                elif not _skip_cdn_upload and msg_file_map:
                    _need_local_pdf_cache = dict(msg_file_map)
                if _need_local_pdf_cache:
                    global _LAST_PDF_CACHE_PRUNE_TS
                    now_mono = time.monotonic()
                    if _LAST_PDF_CACHE_PRUNE_TS == 0.0 or (now_mono - _LAST_PDF_CACHE_PRUNE_TS) >= 3600.0:
                        _LAST_PDF_CACHE_PRUNE_TS = now_mono
                        try:
                            await asyncio.to_thread(prune_pdf_media_cache, PDF_MEDIA_CACHE_DIR, 14)
                        except Exception as prune_err:
                            logger.warning("pdf_media_cache prune failed: %s", prune_err)
                    for analyzed_id, fpath in _need_local_pdf_cache.items():
                        try:
                            safe_id = str(int(analyzed_id))
                            out_path = os.path.join(PDF_MEDIA_CACHE_DIR, f"{safe_id}.jpg")
                            local_pdf_path = await asyncio.to_thread(
                                save_safe_pdf_image_copy, fpath, out_path, 720, 70
                            )
                            if local_pdf_path:
                                await database.update_media_remote_url(analyzed_id, local_pdf_path)
                                logger.info("media_pdf_cache_saved msg_id=%s path=%s", analyzed_id, local_pdf_path)
                            else:
                                logger.warning("media_pdf_cache_failed msg_id=%s: save returned None for %s", analyzed_id, fpath)
                        except Exception as cache_err:
                            logger.warning("media_pdf_cache_failed msg_id=%s: %s", analyzed_id, cache_err)

                # Запуск медиа-ассистента (только для свежих живых сообщений)
                # [RACE-01 FIX]: Если на сообщения альбома или на реплай уже ответил /ask или прямой ассистент, не отвечаем повторно!
                already_replied = any(getattr(m, "id", None) in assistant.REPLIED_MSG_IDS for m in messages)

                # Early silent drop for non-dental images in media queue worker
                modality = getattr(media_description, "modality", None) or (getattr(media_description, "metadata", None) or {}).get("modality")
                modality_norm = str(modality or "").strip().upper()
                has_explicit_dental_modality = bool(
                    modality_norm and modality_norm not in ("UNKNOWN", "NONE", "NON_DENTAL")
                )
                desc_str = str(media_description) if media_description else ""
                is_non_dental = (modality_norm == "NON_DENTAL") or (
                    not has_explicit_dental_modality
                    and bool(desc_str and assistant.is_explicitly_non_dental_media(desc_str))
                )

                texts_to_check = [text] if text else []
                for m in (messages or []):
                    m_txt = getattr(m, "message", None)
                    if m_txt and m_txt not in texts_to_check:
                        texts_to_check.append(m_txt)

                is_mentioned = any(getattr(m, "mentioned", False) for m in (messages or [])) or any(
                    strip_bot_mention(t)[0] for t in texts_to_check
                )

                is_direct_reply = False
                if is_non_dental and not is_mentioned:
                    known_media_bots = (
                        (assistant.get_known_bot_ids() if hasattr(assistant, "get_known_bot_ids") else set())
                        | ({assistant.BOT_ID} if getattr(assistant, "BOT_ID", None) else set())
                        | ({FALLBACK_BOT_ID} if FALLBACK_BOT_ID else set())
                    )
                    for m in (messages or []):
                        r_id = getattr(m, "reply_to_msg_id", None)
                        if not isinstance(r_id, int):
                            r_obj = getattr(m, "reply_to", None)
                            r_cand = getattr(r_obj, "reply_to_msg_id", None) if r_obj is not None else None
                            r_id = r_cand if isinstance(r_cand, int) else None
                        if not r_id:
                            continue
                        m_chat_id = getattr(m, "chat_id", None) or getattr(config, "SOURCE_CHAT_ID", None)
                        try:
                            if await asyncio.wait_for(
                                database.is_bot_message_or_sender(r_id, known_media_bots, m_chat_id),
                                timeout=10.0,
                            ):
                                is_direct_reply = True
                                break
                        except Exception as db_err:
                            logger.debug("Media worker: DB bot reply check failed for reply_to=%s: %s", r_id, db_err)
                        conn_fn = getattr(bot_client, "is_connected", None) if bot_client is not None else None
                        can_fetch = bot_client is not None and ((not callable(conn_fn)) or bool(conn_fn()))
                        if not is_direct_reply and can_fetch and m_chat_id is not None:
                            try:
                                parent = await asyncio.wait_for(
                                    bot_client.get_messages(m_chat_id, ids=r_id),
                                    timeout=10.0,
                                )
                                if parent and getattr(parent, "sender_id", None) in known_media_bots:
                                    is_direct_reply = True
                                    break
                            except Exception as parent_err:
                                logger.debug("Media worker: get_messages bot reply check failed for reply_to=%s: %s", r_id, parent_err)

                if is_non_dental and not is_mentioned and not is_direct_reply:
                    logger.info(
                        "Media worker: non-dental image detected (%s) without explicit @ mention or bot reply. Dropping silently to prevent chat spam.",
                        modality or "non_dental",
                    )
                    try:
                        import clinical_rescue
                        first_m = messages[0] if messages else None
                        c_id = getattr(first_m, "chat_id", None) if first_m else None
                        s_id = getattr(first_m, "sender_id", None) if first_m else None
                        dt = getattr(first_m, "date", None) if first_m else None
                        rescue_enabled = bool(getattr(config, "ENABLE_CLINICAL_RESCUE", False))
                        if c_id and rescue_enabled:
                            await asyncio.to_thread(
                                clinical_rescue.mark_case_and_album_rescued,
                                config.DB_PATH, msg_id, c_id, sender_id=s_id, timestamp=dt, status="suppressed"
                            )
                        for m in (messages or []):
                            m_id = getattr(m, "id", None)
                            if m_id:
                                lifeline_manager.cancel_question(m_id, reason="non_dental_media")
                                if c_id and rescue_enabled and m_id != msg_id:
                                    await asyncio.to_thread(
                                        clinical_rescue.mark_case_and_album_rescued,
                                        config.DB_PATH, m_id, c_id, sender_id=s_id, timestamp=dt, status="suppressed"
                                    )
                    except Exception as rescue_err:
                        logger.debug("Failed to mark non-dental media as suppressed: %s", rescue_err)
                elif trigger_assistant and not already_replied:
                    async def run_media_assistant_safe():
                        try:
                            media_replied = await assistant.check_and_trigger_assistant_media(
                                bot_client, messages[0], msg_id, text, media_description,
                                image_urls=getattr(media_description, "image_urls", None),
                                album_msg_ids=[m.id for m in messages] if messages else None,
                            )
                            if media_replied:
                                for m in (messages or []):
                                    m_id = getattr(m, "id", None)
                                    if m_id:
                                        lifeline_manager.cancel_question(m_id, reason="media_assistant_replied")
                        except Exception as e:
                            logger.exception(f"Unexpected error in run_media_assistant_safe: {e}")
                    runtime_guard.create_task(run_media_assistant_safe(), name=f"media_{msg_id}")
                else:
                    if already_replied:
                        for m in (messages or []):
                            m_id = getattr(m, "id", None)
                            if m_id:
                                assistant.REPLIED_MSG_IDS[m_id] = True
                        logger.info("Media assistant skipped for msg_id=%s: already replied by direct ask/dialogue", msg_id)
                    else:
                        logger.info("Media analysis completed for msg_id=%s (trigger_assistant=False, background sync/recovery)", msg_id)
            else:
                logger.info("media analysis returned empty description msg_id=%s, marking as processed", msg_id)
                for message in messages:
                    await asyncio.wait_for(
                        database.update_media_description(message.id, "-"),
                        timeout=30,
                    )
                # ФОЛЛБЭК НА ТЕКСТОВЫЙ АССИСТЕНТ: если зрение не смогло распознать снимки (503/таймаут),
                # но у сообщения есть подробный клинический текст от врача — разбираем клинический случай текстом!
                already_replied = any(getattr(m, "id", None) in assistant.REPLIED_MSG_IDS for m in (messages or []))
                if trigger_assistant and not already_replied and text and len(text.strip()) > 5:
                    logger.info("Falling back to text assistant for media message with clinical text msg_id=%s", msg_id)
                    async def run_text_fallback():
                        try:
                            first_msg = messages[0] if messages else None
                            if not first_msg:
                                return
                            parent_id = getattr(first_msg, "reply_to_msg_id", None)
                            sender = getattr(first_msg, "sender", None)
                            sender_fn = getattr(sender, "first_name", None) if sender else None
                            replied = await assistant.check_and_trigger_assistant(
                                bot_client, first_msg, msg_id, text, parent_id, sender_first_name=sender_fn
                            )
                            if replied:
                                for m in (messages or []):
                                    m_id = getattr(m, "id", None)
                                    if m_id:
                                        lifeline_manager.cancel_question(m_id, reason="media_fallback_text_replied")
                        except Exception as tf_err:
                            logger.exception("Text fallback failed for msg_id=%s: %s", msg_id, tf_err)
                    runtime_guard.create_task(run_text_fallback(), name=f"text_fallback_{msg_id}")
        else:
            # Ни один файл не скачался и не подготовился. В базу при этом не
            # писалось НИЧЕГО: строка оставалась с пустым media_description, то
            # есть «ещё не разбирали» — и recover_pending_media_analysis тянул её
            # из Telegram и качал заново на КАЖДОМ рестарте, вечно. Все прочие
            # тупики (пустое описание, таймаут, исключение) отметку ставят;
            # именно эта ветка её не ставила.
            logger.warning(
                "media unavailable msg_id=%s: ни один из %s файлов не подготовлен, "
                "ставлю отметку, иначе строка вечно в догоне",
                msg_id, len(messages),
            )
            for message in messages:
                await asyncio.wait_for(
                    database.update_media_description(message.id, MEDIA_UNAVAILABLE_MARK),
                    timeout=30,
                )

    except asyncio.TimeoutError:
        logger.warning("media processing timeout msg_id=%s, marking as processed to avoid loop", msg_id)
        await _mark_media_processed(messages, msg_id, "таймаут обработки")
    except Exception:
        logger.exception("Ошибка обработки медиа %s, marking as processed to avoid loop", msg_id)
        await _mark_media_processed(messages, msg_id, "исключение при обработке")
    finally:
        for p in temp_paths:
            _remove_temp_file(p)


# None в списке чатов недопустим: Telethon пытается резолвить его в
# EventBuilder.resolve, падает ВНЕ per-callback try, и цикл регистрации
# хендлеров обрывается — ни один обработчик не срабатывает вообще, полностью
# молча. config допускает SOURCE_CHAT_ID = None (только warning в stdout),
# поэтому отфильтровываем здесь.
WATCHED_CHATS = [c for c in (config.SOURCE_CHAT_ID, assistant.TEST_CHAT_ID) if c is not None]

# В таблицу messages пишется ТОЛЬКО основной чат, и колонки chat_id в ней нет.
# Поэтому правки и удаления применяются к базе исключительно из него: id
# сообщений уникальны лишь в пределах чата, и удаление #4821 в тестовом чате
# снесло бы строку с тем же номером из основного.
SAVED_CHATS = [config.SOURCE_CHAT_ID] if config.SOURCE_CHAT_ID else []

if not config.SOURCE_CHAT_ID:
    logger.error(
        "SOURCE_CHAT_ID не задан — основной чат не отслеживается. "
        "Проверьте .env, иначе бот будет работать только в тестовом чате."
    )

# --- Зеркалирование сообщений в реальном времени ---
_mirror_album_lock = asyncio.Lock()
_mirror_album_buffer = {}
_mirror_album_tasks = {}
_mirror_disabled = False

async def _flush_mirror_album(grouped_id, target_chat_id):
    global _mirror_disabled
    msgs = []
    try:
        if _mirror_disabled:
            return
        await asyncio.sleep(1.5)
    finally:
        async with _mirror_album_lock:
            msgs = _mirror_album_buffer.pop(grouped_id, [])
            _mirror_album_tasks.pop(grouped_id, None)
    if msgs and not _mirror_disabled:
        try:
            await asyncio.wait_for(bot_client.forward_messages(target_chat_id, msgs), timeout=TELEGRAM_REQUEST_TIMEOUT_SECONDS)
            logger.info("Mirror forwarded album grouped_id=%s (%d msgs) to %s", grouped_id, len(msgs), target_chat_id)
        except Exception as exc:
            err_msg = str(exc)
            if "Could not find the input entity" in err_msg or "PeerChannel" in err_msg:
                if not _mirror_disabled:
                    _mirror_disabled = True
                    logger.warning("Mirror chat %s inaccessible (%s). Disabling mirror forwarding.", target_chat_id, exc)
            else:
                logger.warning("Failed to forward mirror album %s: %s", grouped_id, exc)

async def forward_to_mirror(event_msg, target_chat_id):
    global _mirror_disabled
    if not target_chat_id or _mirror_disabled:
        return
    try:
        from telethon.tl.patched import MessageService
        if isinstance(event_msg, MessageService):
            return
    except Exception:
        pass
    grouped_id = getattr(event_msg, "grouped_id", None)
    if grouped_id:
        async with _mirror_album_lock:
            if grouped_id not in _mirror_album_buffer:
                _mirror_album_buffer[grouped_id] = []
                task = runtime_guard.create_task(
                    _flush_mirror_album(grouped_id, target_chat_id),
                    f"mirror_album_{grouped_id}",
                )
                _mirror_album_tasks[grouped_id] = task
            _mirror_album_buffer[grouped_id].append(event_msg)
    else:
        try:
            await asyncio.wait_for(bot_client.forward_messages(target_chat_id, event_msg), timeout=TELEGRAM_REQUEST_TIMEOUT_SECONDS)
            logger.info("Mirror forwarded msg_id=%s to %s", event_msg.id, target_chat_id)
        except Exception as exc:
            err_msg = str(exc)
            if "Could not find the input entity" in err_msg or "PeerChannel" in err_msg:
                if not _mirror_disabled:
                    _mirror_disabled = True
                    logger.warning("Mirror chat %s inaccessible (%s). Disabling mirror forwarding.", target_chat_id, exc)
            else:
                logger.warning("Failed to forward to mirror msg_id=%s: %s", event_msg.id, exc)

import question_lifeline

async def _send_lifeline_to_chat(chat_id: int, reply_to_msg_id: int, text: str) -> bool:
    # PROD LOCKDOWN: Do not post to production chat unless explicitly enabled
    is_prod = tg_safety.is_prod_chat(chat_id)
    if is_prod and not getattr(config, "LIFELINE_PROD_ENABLED", False):
        logger.info("🛡️ PROD LOCKDOWN: Lifeline в прод-чат %s заблокирован (LIFELINE_PROD_ENABLED=False)", chat_id)
        return False

    try:
        import html_safe as _hs
        lifeline_chunks = _hs.split_html(text, limit=4000) if (isinstance(text, str) and _hs.tg_utf16_len(text) > 4000) else [text]
        if not lifeline_chunks:
            lifeline_chunks = [text]
        sent_msg = None
        for l_idx, l_chunk in enumerate(lifeline_chunks):
            l_out = await tg_safety.send_message(
                bot_client,
                chat_id,
                l_chunk,
                reply_to=(reply_to_msg_id if l_idx == 0 else None),
                parse_mode='html',
                timeout=TELEGRAM_REQUEST_TIMEOUT_SECONDS,
                op="send_message:lifeline",
            )
            if not l_out.ok:
                logger.warning("Failed to send lifeline chunk %d to chat %s: %s", l_idx, chat_id, l_out.error)
                break
            if l_idx == 0:
                sent_msg = l_out.value
        if sent_msg and hasattr(sent_msg, 'id'):
            logger.info("Lifeline response sent to chat %s, msg_id=%s, bot_msg_id=%s", chat_id, reply_to_msg_id, sent_msg.id)
            assistant.REPLIED_MSG_IDS[reply_to_msg_id] = True
            try:
                await asyncio.wait_for(database.save_bot_sent_message(sent_msg.id, chat_id), timeout=30)
            except Exception as save_err:
                logger.debug("Failed to save bot sent message for lifeline: %s", save_err)
            try:
                import clinical_rescue
                await asyncio.to_thread(clinical_rescue.mark_case_rescued, config.DB_PATH, reply_to_msg_id, chat_id)
            except Exception as rescue_err:
                logger.debug("Failed to mark lifeline case rescued msg_id=%s: %s", reply_to_msg_id, rescue_err)
            try:
                rows = await asyncio.wait_for(database.query_db_async("SELECT sender_id FROM messages WHERE msg_id = ?", (reply_to_msg_id,)), timeout=30)
                if rows and rows[0] and rows[0][0]:
                    assistant.record_author_group_reply(rows[0][0])
            except Exception as rec_err:
                logger.debug("Failed to record author group reply for lifeline msg_id=%s: %s", reply_to_msg_id, rec_err)
            return True
        return False
    except Exception as exc:
        logger.error("Failed to send lifeline response to chat %s: %s", chat_id, exc)
        return False

lifeline_delay = getattr(config, "QUESTION_LIFELINE_DELAY_SECONDS", question_lifeline.DEFAULT_LIFELINE_DELAY_SECONDS)
lifeline_manager = question_lifeline.QuestionLifelineManager(
    delay_seconds=lifeline_delay,
    send_message_callback=_send_lifeline_to_chat,
    typing_context_factory=lambda chat_id: assistant._safe_typing_action(bot_client, chat_id)
)

@client.on(events.NewMessage(chats=WATCHED_CHATS))
@bot_client.on(events.NewMessage(chats=WATCHED_CHATS))
async def handle_new_message(event):
    """Обработчик новых сообщений в целевом чате."""
    try:
        await _wait_until_startup_ready()
        if _CLIENT_IS_BOT_DUPLICATE and getattr(event, "client", None) is client:
            return

        msg_id = event.message.id
        chat_id = event.chat_id

        if _is_processed(chat_id, msg_id):
            logger.debug(f"Deduplicator: Skipping already processed chat_id={chat_id} msg_id={msg_id}")
            return
        _mark_processed(chat_id, msg_id)

        if _BOT_RUNTIME_ACTIVE and isinstance(chat_id, int) and isinstance(msg_id, int) and msg_id > 0:
            try:
                if await asyncio.wait_for(database.is_tg_update_processed(chat_id, msg_id, kind="group_ingest"), timeout=15.0):
                    logger.info("Persistent dedup: skipping already ingested group msg chat_id=%s msg_id=%s", chat_id, msg_id)
                    return
            except Exception as dedup_err:
                logger.warning(
                    "Group persistent dedup check failed chat_id=%s msg_id=%s (fail-open): %s",
                    chat_id, msg_id, dedup_err,
                )

        msg_age_sec = _message_age_seconds(getattr(event.message, "date", None))
        is_offline_catchup = bool(
            _BOT_RUNTIME_ACTIVE
            and msg_age_sec is not None
            and msg_age_sec > OFFLINE_LIVE_GRACE_SECONDS
        )

        sender_id = event.sender_id

        # Флаг, является ли отправителем сам бот
        is_bot = False
        if sender_id == FALLBACK_BOT_ID or (assistant.BOT_ID and sender_id == assistant.BOT_ID):
            is_bot = True

        sender = None
        try:
            sender = await asyncio.wait_for(
                event.get_sender(),
                timeout=min(10.0, TELEGRAM_REQUEST_TIMEOUT_SECONDS),
            )
        except Exception as exc:
            logger.warning("sender lookup failed msg_id=%s sender_id=%s: %s", msg_id, sender_id, exc)

        # Бот — свой или чужой — не должен запускать триггеры НИ В ОДНОМ чате.
        # Раньше эта проверка стояла ВНУТРИ блока `if chat_id == SOURCE_CHAT_ID`,
        # а хендлер подписан на два чата. Во втором — том, куда бот сам постит
        # дайджесты, — фильтра не было: собственный дайджест прилетал как новое
        # сообщение, проходил пассивный триаж, и бот комментировал сам себя.
        # Его комментарий приходил снова; каждый круг — платный LLM-вызов.
        is_any_bot = is_bot or tg_safety.is_bot_sender(sender_id, sender=sender, event=event)

        # Сбор расширенных данных об авторе (с обработкой анонимных админов)
        if sender is None:
            sender_name = f"Доктор #{sender_id}" if sender_id else "Unknown"
            sender_username = None
            sender_first_name = None
        elif hasattr(sender, 'first_name'):
            # Это обычный пользователь
            first_name = sender.first_name or ''
            last_name = sender.last_name or ''
            sender_first_name = first_name or None
            sender_name = f"{first_name} {last_name}".strip() or "Участник"
            sender_username = getattr(sender, 'username', None)
        elif hasattr(sender, 'title'):
            # Это сообщение от имени группы/канала
            sender_name = sender.title or "Администрация"
            sender_username = getattr(sender, 'username', None)
            sender_first_name = sender_name
        else:
            sender_name = "Админ"
            sender_username = getattr(sender, 'username', None)
            sender_first_name = None

        text = event.message.message or ""
        date = event.message.date

        # Group Voice Note / Audio processing.
        # Правило вынесено в is_voice_message: то же самое нужно догоняющей
        # синхронизации, а два независимых определения одного признака в этом
        # файле уже расходились (media_type/clinical_media_kind).
        is_audio = is_voice_message(event.message)

        # Получаем ID сообщения, на которое ответили (если есть)
        reply_to_msg_id = None
        if event.message.reply_to:
            reply_to_msg_id = event.message.reply_to.reply_to_msg_id

        # Проверка медиа через единое правило clinical_media_kind: снимок-документ
        # (несжатый рентген/КТ) считается фото, а превью ссылок, гифки, кружки и
        # видеостикеры отсекаются. Раньше здесь стояло
        # `photo or video or image_document`, и все четыре вида постороннего
        # медиа уезжали в платный Vision как клинический снимок.
        snapshot_document = image_document(event.message)
        media_type = clinical_media_kind(event.message)
        has_media = media_type is not None
        media_description = None

        # Тихий пре-фильтр антиспама/антифишинга (ДО зеркала, save_message, Vision и LLM-триажа).
        # Проверяем свежие сообщения и недавний догон (<= 15 мин после короткого рестарта),
        # чтобы спам не пролетал при рестарте. На сбое API всегда fail-open.
        _antispam_age_ok = (not is_offline_catchup) or (msg_age_sec is not None and msg_age_sec <= 900)
        if event.chat_id == config.SOURCE_CHAT_ID and not is_any_bot and _antispam_age_ok:
            try:
                _mod_res = await anti_spam.check_and_handle_group_message(
                    bot_client,
                    event,
                    text=text,
                    sender_id=sender_id,
                    sender_name=sender_name,
                    sender_username=sender_username,
                    is_edit=False,
                    admin_ids=get_admin_user_ids(),
                    alert_ids=get_moderation_alert_ids(),
                    is_offline_catchup=False,
                )
                if _mod_res.blocked:
                    if _BOT_RUNTIME_ACTIVE:
                        await database.mark_tg_update_processed(chat_id, msg_id, kind="group_ingest")
                    return
            except Exception as _as_err:
                logger.warning("anti_spam hook failed msg_id=%s (fail-open): %s", msg_id, _as_err)

        # Пересылка в зеркало в реальном времени (после антиспама; офлайн-догон не спамит зеркало)
        if MIRROR_CHAT_ID and chat_id == config.SOURCE_CHAT_ID and not is_offline_catchup:
            runtime_guard.create_task(forward_to_mirror(event.message, MIRROR_CHAT_ID), name=f"mirror_{event.message.id}")  # [SYS-06 FIX]

        # Строка в базе появляется НЕМЕДЛЕННО, до любой тяжёлой обработки.
        if event.chat_id == config.SOURCE_CHAT_ID:
            saved = False
            for save_attempt in range(2):
                try:
                    saved = await asyncio.wait_for(
                        database.save_message(
                            msg_id=msg_id,
                            reply_to_msg_id=reply_to_msg_id,
                            sender_id=sender_id,
                            sender_name=sender_name,
                            sender_username=sender_username,
                            text=text,
                            date=date,
                            has_media=has_media,
                            media_type=media_type
                        ),
                        timeout=30,
                    )
                    if saved:
                        break
                except (asyncio.TimeoutError, TimeoutError):
                    if save_attempt == 0:
                        logger.warning("save_message timed out on attempt 0 for msg_id=%s, retrying once...", msg_id)
                        await asyncio.sleep(0.5)
                        continue
                    logger.error("save_message timed out twice for msg_id=%s", msg_id)
            # Раньше отказ записи был неотличим от успеха: save_message молча
            # возвращала None, и обработчик шёл дальше как ни в чём не бывало.
            # Сообщение при этом выпадало из дайджестов, из контекста ассистента
            # и из поиска по истории — навсегда и без единой заметной строки в
            # логе. Отвечать врачу продолжаем: молчать хуже, чем ответить.
            if not saved:
                logger.error(
                    "MESSAGE NOT PERSISTED msg_id=%s chat=%s sender=%s — "
                    "оно не попадёт ни в дайджест, ни в контекст",
                    msg_id, event.chat_id, sender_id,
                )

        # [IN-FLIGHT CATCHUP]: Проверяем, не является ли сообщение догоняющим дополнением
        # к активной генерации ответа этого автора или ветки
        active_inflight_session = None
        if not is_any_bot:
            inflight_mgr = inflight_triage.get_inflight_manager()
            active_inflight_session = inflight_mgr.record_incoming_message(
                chat_id=event.chat_id,
                sender_id=sender_id,
                msg_id=msg_id,
                text=text,
                has_media=has_media,
                reply_to_msg_id=reply_to_msg_id,
                date=date,
            )
            if active_inflight_session:
                logger.info(
                    "In-flight catchup: incoming msg_id=%s from %s registered into active session",
                    msg_id, sender_name
                )

        # Расшифровка голосового идёт ПОСЛЕ сохранения, а не до него.
        #
        # Раньше строка доезжала до базы только по завершении расшифровки:
        # сначала скачивание без таймаута, затем Whisper (до 60 с), затем
        # правка терминов. Всё это время сообщения в базе не существовало, а
        # health_watchdog раз в 5 минут сверяет максимальный id в чате с
        # максимальным в базе. Попав в это окно, он объявлял сообщение
        # пропущенным и запускал sync_history, который прогонял его через
        # обработчик второй раз — в чат уходила вторая «🎤 Транскрипция», а
        # Whisper отрабатывал дважды за то же голосовое.
        #
        # Расшифрованный текст догоняется в базу отдельным UPDATE, поэтому
        # обрыв на середине больше не теряет сообщение целиком — теряется
        # только расшифровка, ровно как при обычном сбое Whisper.
        #
        # Голосовые из офлайн-окна догоняет transcribe_voice_backlog, поэтому
        # здесь стоит общая отметка _TRANSCRIBED_MSG_IDS: одно голосовое не
        # должно уехать в платный Whisper дважды и не должно получить вторую
        # «🎤 Транскрипцию» в чате.
        if is_audio and not is_any_bot and msg_id not in _TRANSCRIBED_MSG_IDS:
            if is_offline_catchup and _STARTUP_CATCHUP_ACTIVE:
                if msg_id not in _CAUGHT_UP_OFFLINE_VOICE_IDS:
                    _CAUGHT_UP_OFFLINE_VOICE_IDS.add(msg_id)
                    _CAUGHT_UP_OFFLINE_VOICES.append(event.message)
            else:
                _remember_transcribed(msg_id)
                transcribed_text, voice_failure = await transcribe_group_voice(event.message)
                if transcribed_text:
                    text = transcribed_text
                    if event.chat_id == config.SOURCE_CHAT_ID:
                        # Результат записи ПРОВЕРЯЕТСЯ: без проверки транскрипция
                        # уходила в чат и не доезжала до базы совершенно молча.
                        # Поля для восстановления строки — те же, что у save_message
                        # выше, и на руках они уже есть.
                        await _store_voice_text(
                            msg_id,
                            text,
                            repair={
                                "msg_id": msg_id,
                                "reply_to_msg_id": reply_to_msg_id,
                                "sender_id": sender_id,
                                "sender_name": sender_name,
                                "sender_username": sender_username,
                                "text": text,
                                "date": date,
                                "has_media": has_media,
                                "media_type": media_type,
                            },
                        )
                    await _publish_voice_transcription(event.chat_id, msg_id, text)
                elif voice_failure and voice_failure != VOICE_FAILURE_SILENCE:
                    # Наш отказ: врачу отвечаем вслух, а в базе оставляем отметку —
                    # иначе строка неотличима от стикера и диктовка теряется без
                    # следа. На VOICE_FAILURE_SILENCE не делаем ни того, ни другого:
                    # аудио разобрано, речи в нём нет, терять нечего.
                    if event.chat_id == config.SOURCE_CHAT_ID:
                        await _mark_voice_unrecognized([event.message], voice_failure)
                    if not is_offline_catchup:
                        await _notify_voice_failure(event.chat_id, msg_id, voice_failure,
                                                    sender_id=sender_id)

        if event.chat_id == config.SOURCE_CHAT_ID:
            # Сообщение бота уже сохранено в базу выше — дальше ничего не делаем.
            if is_any_bot:
                if not is_bot:
                    logger.debug(f"Deduplicator: Message is from another bot (sender_id={sender_id}, username={sender_username}). Skipping triggers.")
                return

            # Check bookmark saving command
            cmd_clean = strip_bot_mention(text.strip())[1].strip().lower()
            if cmd_clean in ("/save", "/сохранить") and reply_to_msg_id:
                try:
                    parent_msg = await asyncio.wait_for(
                        event.client.get_messages(event.chat_id, ids=reply_to_msg_id),
                        timeout=TELEGRAM_REQUEST_TIMEOUT_SECONDS,
                    )
                    if parent_msg:
                        db_desc = await asyncio.wait_for(database.get_media_description(reply_to_msg_id), timeout=30)
                        p_text = parent_msg.message or ""
                        p_has_media = parent_msg.photo is not None or parent_msg.video is not None
                        p_sender = await asyncio.wait_for(parent_msg.get_sender(), timeout=15)

                        if p_sender is None:
                            p_sender_name = "Unknown"
                        elif hasattr(p_sender, 'first_name'):
                            p_sender_name = f"{getattr(p_sender, 'first_name', '') or ''} {getattr(p_sender, 'last_name', '') or ''}".strip() or "Участник"
                        elif hasattr(p_sender, 'title'):
                            p_sender_name = p_sender.title or "Администрация"
                        else:
                            p_sender_name = "Админ"

                        await asyncio.wait_for(
                            database.save_clinical_bookmark(
                                saved_by_user_id=sender_id,
                                msg_id=reply_to_msg_id,
                                chat_id=event.chat_id,
                                sender_name=p_sender_name,
                                text=p_text,
                                has_media=p_has_media,
                                media_description=db_desc or "",
                                date=parent_msg.date
                            ),
                            timeout=30,
                        )

                        import group_pm_linker
                        post_link = group_pm_linker.format_group_message_link(event.chat_id, parent_msg.id)
                        confirm_text = "📌 <b>Клинический пост сохранен в ваши закладки!</b>\n"
                        if post_link:
                            confirm_text += f"🔗 <a href='{post_link}'>Перейти к сохранённому посту в группе</a>\n\n"
                        confirm_text += "Вы можете просмотреть и найти его в ЛС бота по команде /bookmarks."
                        bm_btn = [[Button.url("🔗 Открыть пост в группе", post_link)]] if (Button and post_link) else None
                        # Отправляем подтверждение лично доктору в ЛС, чтобы не спамить в общий чат на 800+ врачей
                        pm_delivered = False
                        try:
                            pm_out = await tg_safety.send_message(
                                bot_client,
                                sender_id,
                                confirm_text,
                                buttons=bm_btn,
                                parse_mode='html',
                                timeout=TELEGRAM_REQUEST_TIMEOUT_SECONDS,
                                op="send_message:bookmark_pm_confirm",
                            )
                            pm_delivered = bool(pm_out.ok)
                        except Exception as pm_err:
                            logger.info("Could not deliver bookmark confirmation in PM: %s", pm_err)

                        # Если в ЛС доставить не удалось — отправляем короткий ответ в чат
                        if not pm_delivered:
                            await tg_safety.send_message(
                                bot_client,
                                event.chat_id,
                                confirm_text,
                                reply_to=msg_id,
                                buttons=bm_btn,
                                parse_mode='html',
                                timeout=TELEGRAM_REQUEST_TIMEOUT_SECONDS,
                                op="send_message:bookmark_group_confirm",
                            )
                except Exception as bookmark_exc:
                    logger.error(f"Failed to save clinical bookmark: {bookmark_exc}")
                return

            # Анализ медиа (фото, видео), игнорируя стикеры/гифки
            # Если подпись является интерактивной командой (/ask, /calc), медиа ВСЁ РАВНО
            # ставится в очередь анализа для базы и CDN, но trigger_assistant отключается,
            # чтобы избежать двойного ответа.
            is_media_command = False
            if text:
                cmd_test = text.strip().lower()
                cmd_mentioned, _ = strip_bot_mention(text)
                is_media_command = (
                    cmd_test.startswith(("/", "итог", "викторина", "опрос", "удалить", "wipe"))
                    or cmd_mentioned
                )

            _is_clinical_video = clinical_media_kind(event.message) == "video" if getattr(event, "video", None) else False
            if event.photo or _is_clinical_video or snapshot_document is not None:
                _summon_only_media = bool(getattr(config, "SUMMON_ONLY_GROUP_MODE", False)) and not bool(getattr(config, "ENABLE_PASSIVE_MEDIA", False))
                _reply_to_bot_media = False
                if getattr(event, "is_reply", False) and reply_to_msg_id:
                    try:
                        _p_info = await database.get_message_author_info(reply_to_msg_id)
                        _p_sid = _p_info.get("sender_id") if isinstance(_p_info, dict) else None
                        if _p_sid and tg_safety.is_bot_sender(sender_id=_p_sid):
                            _reply_to_bot_media = True
                    except Exception as _r_bot_err:
                        logger.warning("Failed to check reply_to_msg_id=%s author for group media: %s", reply_to_msg_id, _r_bot_err)
                        _reply_to_bot_media = False
                _caption_has_urgent = bool(
                    _reply_to_bot_media
                    or (
                        text and (
                            is_media_command
                            or (hasattr(assistant, "detect_pm_emergency") and assistant.detect_pm_emergency(text))
                        )
                    )
                )
                if getattr(event, "grouped_id", None):
                    # [SYS-03 FIX] Guard against late-arriving frames after album was already processed.
                    # Defer _summon_only_media decision until album buffer flushes so frames 2-4 share
                    # frame 1's (or any frame's) caption/command/reply-to-bot/emergency check!
                    g_id = event.grouped_id
                    if g_id in _processed_album_ids:
                        logger.info("Late media for already-processed album %s ignored", g_id)
                        return

                    if _reply_to_bot_media:
                        _pending_album_reply_to_bot.add(g_id)

                    if g_id not in _pending_albums:
                        _pending_albums[g_id] = []

                        async def _process_album_after_delay(target_gid, is_bulk=is_offline_catchup):
                            try:
                                last_len = 0
                                # Wait for album to stabilize (up to 10s, 5 intervals of 2s)
                                for _ in range(5):
                                    await asyncio.sleep(2.0)
                                    curr = len(_pending_albums.get(target_gid, []))
                                    if curr > 0 and curr == last_len:
                                        break
                                    last_len = curr

                                msgs = _pending_albums.pop(target_gid, [])
                                album_reply_to_bot = target_gid in _pending_album_reply_to_bot
                                _pending_album_reply_to_bot.discard(target_gid)
                                # Mark as processed BEFORE enqueue so late frames are rejected,
                                # not silently erased by our own finally block.
                                _processed_album_ids[target_gid] = True
                                if msgs:
                                    combined_text = "\n".join([m.message for m in msgs if m.message]).strip()
                                    album_has_command = False
                                    album_has_emergency = False
                                    for m in msgs:
                                        m_text = getattr(m, "message", "") or ""
                                        if m_text:
                                            m_low = m_text.strip().lower()
                                            m_m, _ = strip_bot_mention(m_text)
                                            if (
                                                m_low.startswith(("/", "итог", "викторина", "опрос", "удалить", "wipe"))
                                                or m_m
                                            ):
                                                album_has_command = True
                                            if hasattr(assistant, "detect_pm_emergency") and assistant.detect_pm_emergency(m_text):
                                                album_has_emergency = True
                                    summon_only_now = bool(getattr(config, "SUMMON_ONLY_GROUP_MODE", False)) and not bool(getattr(config, "ENABLE_PASSIVE_MEDIA", False))
                                    album_has_urgent = album_reply_to_bot or album_has_command or album_has_emergency
                                    # Фоновый Vision + загрузка на CDN для Daily/Weekly дайджестов идут всегда;
                                    # SUMMON_ONLY_GROUP_MODE глушит только автоответ в чат (trigger_assistant=False).
                                    effective_trig_asst = (
                                        (not album_has_command)
                                        and (not is_bulk)
                                        and ((not summon_only_now) or album_has_urgent)
                                    )
                                    await enqueue_media_analysis(
                                        msgs,
                                        msgs[0].id,
                                        combined_text,
                                        bulk=is_bulk,
                                        trigger_assistant=effective_trig_asst,
                                    )
                            except Exception as album_err:
                                logger.error(f"Error processing album {target_gid}: {album_err}")
                            finally:
                                # Only remove our own slot — not a newly arrived frame
                                _pending_albums.pop(target_gid, None)
                                _pending_album_reply_to_bot.discard(target_gid)

                        runtime_guard.create_task(_process_album_after_delay(g_id, is_offline_catchup), name=f"album_{g_id}")

                    _pending_albums[g_id].append(event.message)
                else:
                    # Фоновый Vision + загрузка на CDN для Daily/Weekly дайджестов идут всегда;
                    # SUMMON_ONLY_GROUP_MODE глушит только автоответ в чат (trigger_assistant=False).
                    should_trigger_media = (
                        (not is_media_command)
                        and (not is_offline_catchup)
                        and ((not _summon_only_media) or _caption_has_urgent)
                    )
                    await enqueue_media_analysis(
                        [event.message],
                        msg_id,
                        text,
                        bulk=is_offline_catchup,
                        trigger_assistant=should_trigger_media,
                    )
        # Групповые команды и модерация
        async def run_group_features():
            try:
                cmd = text.strip()
                cmd_no_mention = strip_bot_mention(cmd)[1].strip()
                cmd_lower = cmd_no_mention.lower()

                # Перехват команд лички с перенаправлением в ЛС
                if await assistant.handle_group_pm_redirect(bot_client, event, cmd):
                    return True

                # Chairside tools in group (/chairside, /torque, /anes, /fdi, /aae, /sos, /pharma, /preserve)
                if await chairside_tools.handle_if_chairside_command(bot_client, event, cmd_no_mention):
                    return True

                # 0. Экстренное удаление сообщений (админское)
                if cmd_lower in ("/wipe", "/delete", "/del") and reply_to_msg_id:
                    try:
                        is_super_admin = False
                        if event.sender_id in get_admin_user_ids():
                            is_super_admin = True
                        else:
                            permissions = await asyncio.wait_for(
                                event.client.get_permissions(event.chat_id, event.sender_id),
                                timeout=15,
                            )
                            if permissions.is_admin:
                                is_super_admin = True

                        if is_super_admin:
                            # Split deletion to avoid complete failure if bot cannot delete user's command message
                            try:
                                await asyncio.wait_for(
                                    bot_client.delete_messages(event.chat_id, [reply_to_msg_id]),
                                    timeout=TELEGRAM_REQUEST_TIMEOUT_SECONDS,
                                )
                            except Exception as e1:
                                logger.warning(f"Failed to delete replied message {reply_to_msg_id}: {e1}")
                            try:
                                await asyncio.wait_for(
                                    bot_client.delete_messages(event.chat_id, [msg_id]),
                                    timeout=TELEGRAM_REQUEST_TIMEOUT_SECONDS,
                                )
                            except Exception as e2:
                                logger.warning(f"Failed to delete command message {msg_id}: {e2}")

                            await asyncio.wait_for(database.remove_bot_sent_message(reply_to_msg_id), timeout=30)
                            return True
                    except Exception as delete_exc:
                        logger.error(f"Failed to execute inline admin delete: {delete_exc}")

                # 1. Сводка/Саммари обсуждения — ТОЛЬКО по команде со слешем.
                #
                # Здесь стояло startswith(..., "итог") без слеша, и «итог» — не
                # команда, а обычное слово профессиональной речи. Замер по живому
                # архиву (107 316 реплик с текстом): под этот триггер попадают
                # ДЕВЯТЬ реплик врачей и НИ ОДНОЙ настоящей команды. Среди них
                # «Итог каков. Про пищевой комок тут написана чушь?», «Итого
                # 5000₽ за ед обходится работа с керамикой», «Итог всех мытарств!
                # 500 евро эндо и билд ап». На каждой из них бот влезал в чужой
                # спор с непрошеной сводкой всего обсуждения — и это платная
                # генерация, а правило проекта прямо обратное: бот заговаривает
                # только строго по теме и по просьбе.
                if cmd_lower.startswith(("/summary", "/итог", "/sum")):
                    await assistant.handle_group_summary(bot_client, event, reply_to_msg_id)
                    return True

                # 2. Прямой запрос к боту
                # Поддерживаем любые варианты команды /ask:
                # /ask, /ask <вопрос>, /ask@botname, /ask@botname <вопрос>
                # а также прямое обращение к боту через @username.
                mentioned, without_mention = strip_bot_mention(cmd)
                is_ask = cmd_lower.startswith("/ask")
                ask_match = (
                    re.match(r"^/ask(?:\s+(.*))?$", without_mention, re.DOTALL | re.IGNORECASE)
                    if is_ask else None
                )
                if ask_match:
                    if is_any_bot:
                        logger.info(f"Ignoring direct ask from bot msg_id={msg_id} sender_id={sender_id}")
                        return True
                    if active_inflight_session:
                        logger.info(
                            "Direct ask msg_id=%s from %s captured in active in-flight session. Skipping duplicate handler.",
                            msg_id, sender_name
                        )
                        return True
                    raw_q = ask_match.group(1) or ""
                    _, question = strip_bot_mention(raw_q)
                    question = question.strip()
                    if await assistant.check_and_apply_silence(event, question or text, reply_to_msg_id):
                        return True
                    await assistant.handle_group_direct_ask(bot_client, event, question)
                    return True

                # 3. Викторина/Опрос в группе — тоже только со слешем.
                # Тот же класс: «Опрос» одним словом в архиве встречается как
                # обычная реплика (msg 128077), а викторина — это платная
                # генерация и заметный шум в чате 749 врачей. Совпадение было
                # точное, не по подстроке, поэтому цена ниже, чем у сводки, но
                # оснований отвечать на слово «опрос» викториной всё равно нет.
                # 3. Нативные опросы и викторины в группе (через poll_engine) — строго для админов!
                # Обычные врачи решают кейсы в ЛС бота: @stomchat_bot (/quiz), чтобы не спамить в чат 750 человек.
                if cmd_lower in ("/poll", "/кейс"):
                    is_admin_user = False
                    if event.sender_id in get_admin_user_ids():
                        is_admin_user = True
                    else:
                        try:
                            perms = await asyncio.wait_for(
                                event.client.get_permissions(event.chat_id, event.sender_id),
                                timeout=15,
                            )
                            if perms and perms.is_admin:
                                is_admin_user = True
                        except Exception:
                            is_admin_user = False

                    if not is_admin_user:
                        uname = (getattr(assistant, "BOT_USERNAME", None) or getattr(config, "BOT_USERNAME", None) or FALLBACK_BOT_USERNAME).lstrip("@")
                        await tg_safety.send_message(
                            bot_client,
                            event.chat_id,
                            f"💡 Интерактивные клинические задачи и симулятор доступны в ЛС бота: @{uname} (команда /quiz).",
                            reply_to=msg_id,
                            timeout=TELEGRAM_REQUEST_TIMEOUT_SECONDS,
                            op="send_message:poll_admin_only_hint",
                        )
                        return True

                    force_poll = "regular" if cmd_lower == "/poll" else "quiz"
                    await assistant.handle_native_group_poll(bot_client, event, force_type=force_poll)
                    return True

                # 4. Толковый словарь (объяснение терминов)
                if cmd_lower == "/what" or cmd_lower.startswith("/what ") or cmd_lower == "/что" or cmd_lower.startswith("/что "):
                    parts = without_mention.split(maxsplit=1)
                    term = parts[1].strip() if len(parts) > 1 else ""
                    await assistant.handle_term_explainer(bot_client, event, term)
                    return True

                # 5. Клинические калькуляторы и анестезия прямо в группе
                cmd_no_mention_lower = cmd_lower

                if assistant.is_calc_command(cmd_no_mention_lower):
                    calc_arg = cmd_no_mention[len("/calc"):].strip()
                    await assistant.handle_group_calc(bot_client, event, calc_arg)
                    return True

                # 6. Рентген-фильтры 2х2 HD (Визиограф) прямо в группе
                if assistant.is_xray_command(cmd_no_mention_lower):
                    await assistant.handle_group_xray(bot_client, event)
                    return True

                # 7. Веб-поиск в интернете (/web, /найди, /search) прямо в группе
                web_query = assistant.extract_group_web_query(cmd_no_mention)
                if web_query is not None:
                    await assistant.handle_group_web_search(bot_client, event, web_query)
                    return True

                # 8. Прямое обращение к боту через @username — строго после всех слэш-команд,
                # чтобы /poll@bot, /кейс@bot, /what@bot, /calc@bot, /xray@bot, /web@bot и /save@bot
                # (без reply_to_msg_id) не перехватывались в handle_group_direct_ask.
                if mentioned and not cmd_lower.startswith("/"):
                    if is_any_bot:
                        logger.info(f"Ignoring direct ask from bot msg_id={msg_id} sender_id={sender_id}")
                        return True
                    if active_inflight_session:
                        logger.info(
                            "Direct ask msg_id=%s from %s captured in active in-flight session. Skipping duplicate handler.",
                            msg_id, sender_name
                        )
                        return True
                    question = without_mention.strip()
                    if await assistant.check_and_apply_silence(event, question or text, reply_to_msg_id):
                        return True
                    has_event_media = bool(
                        getattr(event, "photo", None)
                        or getattr(event, "video", None)
                        or snapshot_document is not None
                        or getattr(event, "voice", None)
                        or getattr(event, "video_note", None)
                    )
                    if question or reply_to_msg_id or has_event_media:
                        await assistant.handle_group_direct_ask(bot_client, event, question)
                    return True

                pass
            except Exception as e:
                logger.exception(f"Error executing group feature: {e}")
            return False

        # Умный авто-ассистент (поддерживает как основной чат, так и диалог в тестовом топике)
        async def run_assistant_safe():
            try:
                # Если сообщение уже перехвачено активной генерацией автора —
                # не запускаем пассивный триггер или диалог повторно!
                if active_inflight_session:
                    logger.info("Message msg_id=%s belongs to active in-flight session; skipping passive assistant.", msg_id)
                    return
                if await run_group_features():
                    return
                # Если сообщение содержит медиа (фото/видео/снимок-документ),
                # пропускаем текстовый триггер — его обработает медиа-ассистент.
                if event.photo or event.video or snapshot_document is not None:
                    return

                # Фиксируем активность врача в группе, но НЕ сбрасываем unanswered_group_pings:
                # сброс допускается только при реальном вовлечении в ЛС (правило 1 попытки против спама).
                try:
                    _ping_state = assistant.load_state()
                    _pings_map = _ping_state.get("pm_pings", {}) if isinstance(_ping_state, dict) else {}
                    if isinstance(_pings_map, dict) and str(sender_id) in _pings_map:
                        assistant.commit_pm_ping(
                            sender_id,
                            last_group_activity=datetime.now().isoformat(),
                        )
                except Exception as _ping_upd_err:
                    logger.debug("Failed to record last_group_activity for sender_id=%s: %s", sender_id, _ping_upd_err)

                # Запускаем авто-ассистента (диалог, цитирование бота или пассивный триггер с защитой EBM)
                replied = await assistant.check_and_trigger_assistant(
                    bot_client, event, msg_id, text, reply_to_msg_id,
                    sender_first_name=sender_first_name
                )
                if replied:
                    lifeline_manager.cancel_question(msg_id, reason="assistant_replied")
                    if reply_to_msg_id:
                        lifeline_manager.cancel_question(reply_to_msg_id, reason="assistant_replied_to_parent")
                else:
                    replied_mention = await assistant.check_bot_mention_trigger(
                        bot_client, event, msg_id, text, sender_first_name=sender_first_name
                    )
                    if replied_mention:
                        lifeline_manager.cancel_question(msg_id, reason="assistant_mention_replied")
                        if reply_to_msg_id:
                            lifeline_manager.cancel_question(reply_to_msg_id, reason="assistant_mention_replied_to_parent")
                    else:
                        referee_replied = await assistant.check_and_trigger_referee(bot_client, event, text)
                        if referee_replied:
                            lifeline_manager.cancel_question(msg_id, reason="referee_replied")
                            if reply_to_msg_id:
                                lifeline_manager.cancel_question(reply_to_msg_id, reason="referee_replied_to_parent")
            except Exception as e:
                logger.exception(f"Unexpected error in run_assistant_safe: {e}")

        # Второй чат до блока SOURCE_CHAT_ID не доходит, поэтому страхуемся здесь:
        # без этой проверки бот отвечал на собственные дайджесты.
        if is_any_bot:
            logger.info(f"Skipping assistant triggers for bot-authored msg_id={msg_id} in chat {event.chat_id}.")
        elif is_offline_catchup:
            # Догоняемые офлайн-сообщения сохранены в БД; ответы на прямые упоминания/вопросы
            # выполняет sync_recent_messages (при старте) с лимитом и паузами против FloodWait.
            if not _STARTUP_CATCHUP_ACTIVE and event.chat_id == config.SOURCE_CHAT_ID and (msg_age_sec is None or msg_age_sec <= 24 * 3600):
                runtime_guard.create_task(sync_recent_messages(bot_client), name=f"catchup_recent_{msg_id}")
        else:
            # Оповещаем Lifeline менеджер о сообщении живого врача (отменяет зависший таймер, если ответил коллега)
            lifeline_manager.on_human_message(
                chat_id=event.chat_id,
                sender_id=sender_id,
                reply_to_msg_id=reply_to_msg_id,
                text=text,
                sender_name=sender_name
            )

            # Real-time Group-to-PM Linking & Pings (цитирование и упоминание врача в группе — единый вызов без дублей)
            try:
                import group_pm_linker
                runtime_guard.create_task(
                    group_pm_linker.process_group_message_for_pm_pings(bot_client, event),
                    name=f"group_pm_ping_{msg_id}"
                )
            except Exception as _gp_err:
                logger.debug("Failed to spawn process_group_message_for_pm_pings msg_id=%s: %s", msg_id, _gp_err)

            runtime_guard.create_task(run_assistant_safe(), name=f"assistant_{msg_id}")

            # Фоновое автоматическое распознавание клинических протоколов врачей
            if text and len(text) >= 120:
                try:
                    import protocol_extractor
                    if protocol_extractor.is_protocol_candidate(text):
                        logger.info("Protocol candidate detected in msg_id=%s from %s", msg_id, sender_name)
                        runtime_guard.create_task(
                            protocol_extractor.extract_and_save_protocol_async(
                                text=text,
                                author_doctor=sender_name or f"Доктор #{sender_id}",
                                source_msg_id=msg_id
                            ),
                            name=f"proto_extract_{msg_id}"
                        )
                except Exception as proto_e:
                    logger.warning("Protocol extractor check failed msg_id=%s: %s", msg_id, proto_e)

            # Reaction Engine: выделенный движок реакций (Tier 1 эвристика + Tier 2 in-process)
            # Снята блокировка 'and text' для поддержки фото и снимков без текста
            bot_uname = (getattr(assistant, "BOT_USERNAME", None) or getattr(config, "BOT_USERNAME", None) or FALLBACK_BOT_USERNAME).lower().lstrip("@")
            clean_text_for_bot_chk = (text or "").lower()
            is_direct_bot_call = bool(
                (bot_uname and re.search(rf"(?<![\w.])@?{re.escape(bot_uname)}\b", clean_text_for_bot_chk))
                or assistant._BOT_REFERENCE_RE.search(clean_text_for_bot_chk)
            )
            is_cmd = bool(text and text.strip().startswith("/"))
            if (
                event.chat_id == config.SOURCE_CHAT_ID
                and not is_direct_bot_call
                and not is_cmd
                and reaction_engine.is_passive_mode_enabled()
            ):
                runtime_guard.create_task(
                    reaction_engine.process_incoming_event(
                        event=event,
                        msg_id=msg_id,
                        chat_id=event.chat_id,
                        sender_id=sender_id,
                        sender_name=sender_name or "Доктор",
                        text=text or "",
                        has_media=has_media
                    ),
                    name=f"react_{msg_id}"
                )

            # Unanswered Question Lifeline (Протокол «Первый ответ») для неактивных чатов:
            # Если задан клинический вопрос не боту, запускаем 20-минутный спасательный круг
            if text and not is_direct_bot_call:
                if getattr(config, "ENABLE_QUESTION_LIFELINE", False) and not getattr(config, "SUMMON_ONLY_GROUP_MODE", False):
                    if question_lifeline.is_clinical_question_candidate(text=text, has_media=has_media, sender_is_bot=is_any_bot):
                        lifeline_manager.track_question(
                            msg_id=msg_id,
                            chat_id=event.chat_id,
                            sender_id=sender_id,
                            sender_name=sender_name,
                            text=text,
                            has_media=has_media,
                            media_description=media_description,
                            msg_date=getattr(event.message, 'date', None)
                        )
        if _BOT_RUNTIME_ACTIVE and isinstance(chat_id, int) and isinstance(msg_id, int) and msg_id > 0:
            try:
                await asyncio.wait_for(
                    database.mark_tg_update_processed(chat_id, msg_id, kind="group_ingest"),
                    timeout=15.0,
                )
            except Exception as mark_err:
                logger.debug("mark_tg_update_processed(group_ingest) failed: %s", mark_err)
        # --- НАЧАЛО НОВОГО БЛОКА ЛОГИРОВАНИЯ ---
        log_msg = f"📥 [Чат: {event.chat_id}] MSG_{msg_id} от {sender_name}"
        if sender_username:
            log_msg += f" (@{sender_username})"
        if has_media:
            log_msg += " [МЕДИА]"

        logger.info(log_msg)

        if text:
            clean_text = text.replace('\n', ' ')[:70]
            logger.info("message_text_preview msg_id=%s text=%s", msg_id, clean_text)
        if media_description:
            logger.info("message_media_preview msg_id=%s text=%s", msg_id, media_description)
        # --- КОНЕЦ НОВОГО БЛОКА ЛОГИРОВАНИЯ ---
    except Exception:
        logger.exception("message handler failed")


# Правки и удаления в Telegram до базы не доезжали вообще: обработчиков не
# существовало, а database.delete_messages_by_ids лежала мёртвым кодом без
# единого вызова. Практически это значит, что бот годами оперирует первой
# редакцией сообщения и хранит удалённые коллегами посты — цитирует их в
# ответах, тянет в контекст и включает в дайджест.
EDIT_RESAVE_RETRY_SECONDS = 2.0


@client.on(events.MessageEdited(chats=SAVED_CHATS))
@bot_client.on(events.MessageEdited(chats=SAVED_CHATS))
async def handle_edited_message(event):
    """Догоняет правку сообщения: в базе должна лежать текущая редакция."""
    try:
        await _wait_until_startup_ready()
        if _CLIENT_IS_BOT_DUPLICATE and getattr(event, "client", None) is client:
            return
        if event.chat_id != config.SOURCE_CHAT_ID:
            return

        msg_id = event.message.id
        new_text = event.message.message or ""

        # Дедуп двойного прилёта правки на @client и @bot_client.
        # Хешируем не только text, но и entities/inline-кнопки/превью (закрывает обход
        # «правка добавила только TextUrl/кнопку без изменения самого текста»).
        import hashlib as _hl_ed
        _ed_h = _hl_ed.sha256()
        _ed_h.update(new_text.encode("utf-8", errors="ignore"))
        _ed_h.update(b"\x00")
        for _ent in (getattr(event.message, "entities", None) or ()):
            _eu = getattr(_ent, "url", None)
            if _eu:
                _ed_h.update(str(_eu).encode("utf-8", errors="ignore"))
                _ed_h.update(b"|")
        _ed_rm = getattr(event.message, "reply_markup", None)
        for _row in (getattr(_ed_rm, "rows", None) or ()):
            for _btn in (getattr(_row, "buttons", None) or ()):
                _bu = getattr(_btn, "url", None)
                if _bu:
                    _ed_h.update(str(_bu).encode("utf-8", errors="ignore"))
                    _ed_h.update(b"|")
        _ed_wp = getattr(getattr(event.message, "media", None), "webpage", None)
        _ed_wpu = getattr(_ed_wp, "url", None) if _ed_wp is not None else None
        if _ed_wpu:
            _ed_h.update(str(_ed_wpu).encode("utf-8", errors="ignore"))
        _ed_sig = (int(event.chat_id), int(msg_id), _ed_h.hexdigest()[:12])
        _ed_now = time.monotonic()
        _ed_cache = globals().setdefault("_RECENT_EDITS_DEDUP", {})
        if len(_ed_cache) > 1000:
            for _k in [k for k, v in _ed_cache.items() if (_ed_now - v) > 120.0]:
                _ed_cache.pop(_k, None)
        _ed_prev = _ed_cache.get(_ed_sig)
        if _ed_prev is not None and (_ed_now - _ed_prev) < 30.0:
            return
        _ed_cache[_ed_sig] = _ed_now

        # Проверка редактирования на спам/фишинг (закрывает обход «сначала нейтральный текст, потом фишинг-ссылка»)
        _ed_sender_id = getattr(event, "sender_id", None)
        _ed_sender_name = ""
        _ed_sender_username = None
        if isinstance(_ed_sender_id, int) and _ed_sender_id > 0:
            _ed_is_bot = False
            try:
                _ed_sender = getattr(event, "sender", None)
                if _ed_sender is None and hasattr(event, "get_sender"):
                    _ed_sender = await asyncio.wait_for(event.get_sender(), timeout=5.0)
                if _ed_sender is not None:
                    if tg_safety.is_bot_sender(_ed_sender_id, sender=_ed_sender, event=event):
                        _ed_is_bot = True
                    _fn = getattr(_ed_sender, "first_name", "") or ""
                    _ln = getattr(_ed_sender, "last_name", "") or ""
                    _ed_sender_name = f"{_fn} {_ln}".strip()
                    _ed_sender_username = getattr(_ed_sender, "username", None)
            except Exception as _ed_s_err:
                logger.debug("edited sender lookup skipped msg_id=%s: %s", msg_id, _ed_s_err)

            if not _ed_is_bot:
                try:
                    _ed_mod = await anti_spam.check_and_handle_group_message(
                        bot_client,
                        event,
                        text=new_text,
                        sender_id=_ed_sender_id,
                        sender_name=_ed_sender_name,
                        sender_username=_ed_sender_username,
                        is_edit=True,
                        admin_ids=get_admin_user_ids(),
                        alert_ids=get_moderation_alert_ids(),
                    )
                    if _ed_mod.blocked:
                        await asyncio.wait_for(
                            database.delete_messages_by_ids([msg_id], chat_id=config.SOURCE_CHAT_ID),
                            timeout=15.0,
                        )
                        return
                except Exception as _ed_as_err:
                    logger.warning("anti_spam edit hook failed msg_id=%s (fail-open): %s", msg_id, _ed_as_err)

        updated = await asyncio.wait_for(
            database.update_message_text(msg_id, new_text), timeout=30
        )

        # Гонка с сохранением: Telegram присылает UpdateEditMessage и просто
        # так — например, когда через секунду подгружается превью ссылки. Если
        # исходный save_message в этот момент ещё в полёте, правка попадает в
        # ноль строк, а следом записывается СТАРЫЙ текст. Одна отложенная
        # попытка закрывает окно; дальше молчим — сообщения может не быть в
        # базе законно (правка поста старше бота, правка в другом чате).
        if not updated:
            await asyncio.sleep(EDIT_RESAVE_RETRY_SECONDS)
            updated = await asyncio.wait_for(
                database.update_message_text(msg_id, new_text), timeout=30
            )

        if updated:
            logger.info(
                "message edited msg_id=%s new_len=%s", msg_id, len(new_text)
            )
        else:
            # info, а не debug: корневой уровень INFO, и на 131 219 строк всех
            # журналов на диске записей DEBUG ровно НОЛЬ — то есть эта строка не
            # появлялась ни разу. А она отвечает на живой вопрос: «врач
            # поправил свой пост, почему бот цитирует старый текст».
            logger.info("edit for unknown msg_id=%s ignored (строки в базе нет: "
                        "пост старше бота, чужой чат или save_message не доехал)",
                        msg_id)
    except Exception:
        logger.exception("edited message handler failed")


@bot_client.on(events.MessageEdited(func=lambda e: e.is_private))
async def handle_edited_pm_message(event):
    """Обновляет отредактированную реплику врача в pm_messages без повторной генерации ответа."""
    try:
        await _wait_until_startup_ready()
        if getattr(event, "out", False):
            return
        chat_id = event.chat_id
        msg_obj = getattr(event, "message", None)
        msg_id = getattr(msg_obj, "id", None)
        new_text = (getattr(msg_obj, "message", None) or "").strip()
        if not chat_id or not isinstance(msg_id, int) or msg_id <= 0 or new_text.startswith("/"):
            return
        # Обновляем текст прямо в очереди debounce, если сообщение ещё не успело уйти в LLM/БД
        pending_q = _PM_PENDING_QUEUES.get(chat_id) or []
        for q_ev in pending_q:
            q_msg = getattr(q_ev, "message", None)
            if getattr(q_msg, "id", None) == msg_id:
                q_msg.message = new_text
                logger.info("PM pending queue message edited chat_id=%s tg_msg_id=%s new_len=%s", chat_id, msg_id, len(new_text))
                return
        if not hasattr(database, "update_pm_message_by_tg_id"):
            return
        # Если текст очищен (удалена подпись к фото/документу) — update_pm_message_by_tg_id сохранит префикс [Прикреплён ...]
        has_msg_media = bool(getattr(msg_obj, "photo", None) or getattr(msg_obj, "document", None) or getattr(msg_obj, "video", None))
        if not new_text and not has_msg_media:
            return
        updated = await asyncio.wait_for(
            database.update_pm_message_by_tg_id(chat_id, msg_id, new_text), timeout=30
        )
        if not updated:
            await asyncio.sleep(EDIT_RESAVE_RETRY_SECONDS)
            updated = await asyncio.wait_for(
                database.update_pm_message_by_tg_id(chat_id, msg_id, new_text), timeout=30
            )
        if updated:
            logger.info("PM message edited chat_id=%s tg_msg_id=%s new_len=%s", chat_id, msg_id, len(new_text))
        else:
            logger.debug("PM edit ignored for unknown tg_msg_id=%s chat_id=%s", msg_id, chat_id)
    except Exception:
        logger.exception("edited PM message handler failed")


@client.on(events.MessageDeleted(chats=SAVED_CHATS))
@bot_client.on(events.MessageDeleted(chats=SAVED_CHATS))
async def handle_deleted_messages(event):
    """Убирает удалённые сообщения из базы, чтобы бот перестал их цитировать."""
    try:
        await _wait_until_startup_ready()
        if _CLIENT_IS_BOT_DUPLICATE and getattr(event, "client", None) is client:
            return
        # Для супергрупп Telegram присылает UpdateDeleteChannelMessages с
        # известным каналом. Удаления без чата (личка, обычные группы) до
        # обработчика не доходят из-за chats-фильтра — и правильно: применить
        # их к таблице без chat_id значило бы снести чужие строки.
        if event.chat_id != config.SOURCE_CHAT_ID:
            return

        deleted_ids = [i for i in (event.deleted_ids or []) if i]
        if not deleted_ids:
            return

        removed, bot_removed = await asyncio.wait_for(
            database.delete_messages_by_ids(deleted_ids, chat_id=event.chat_id),
            timeout=30,
        )
        if removed or bot_removed:
            logger.info(
                "messages deleted in chat: reported=%s purged=%s bot_rows=%s",
                len(deleted_ids), removed, bot_removed,
            )
    except Exception:
        logger.exception("deleted message handler failed")


# Сообщения одного пользователя обрабатываются строго по очереди.
# Telethon диспатчит апдейты конкурентно (sequential_updates=False), и каждое
# ЛС уходило в отдельный detached-таск. Два ответа врача во время /case шли
# параллельно: оба читали current_step = N, оба писали N+1 через
# INSERT OR REPLACE — шаг проглатывался, история одного из обменов терялась,
# и приходили два ответа экзаменатора по разным веткам.
_PM_USER_LOCKS = {}


def _pm_user_lock(user_id):
    lock = _PM_USER_LOCKS.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _PM_USER_LOCKS[user_id] = lock
        # Словарь ограничен: иначе он растёт на каждого нового собеседника
        # и никогда не чистится. Незанятые замки можно выбрасывать свободно.
        if len(_PM_USER_LOCKS) > 500:
            for stale_id in [k for k, v in _PM_USER_LOCKS.items()
                             if k != user_id and not v.locked()][:250]:
                _PM_USER_LOCKS.pop(stale_id, None)
    return lock


_PM_PENDING_QUEUES = {}      # chat_id -> list of Telethon events
_PM_BURST_WORKERS = {}       # chat_id -> asyncio.Task
_PM_LAST_ARRIVAL = {}        # chat_id -> float timestamp of latest incoming message
_PM_ACTIVE_GENERATION = set()  # set of chat_ids currently generating LLM response
_PM_ACTIVE_BURSTS = {}       # chat_id -> list of Telethon events in the active generation
_PM_INFLIGHT_RESTARTS = {}   # chat_id -> int restart count during active crisis/follow-up chain
_PM_INFLIGHT_MERGED_CHATS = set()  # chat_ids whose next queued burst came from an in-flight merge

_PM_BARE_ABORT_TOKENS = frozenset({"стоп", "отмена", "stop", "cancel", "скасувати", "відміна"})
_PM_UK_ABORT_TOKENS = frozenset({"скасувати", "відміна"})
_PM_INFLIGHT_TRIAGE_TIMEOUT_SECONDS = 12.0


def _detect_pm_notice_lang(text: str, active_burst=None) -> str:
    """Определяет язык служебного уведомления в ЛС ('uk' или 'ru') через штатный помощник."""
    recent_turns = []
    for ev in (active_burst or ()):
        msg_txt = (getattr(getattr(ev, "message", None), "message", None) or "").strip()
        if msg_txt:
            recent_turns.append(msg_txt)
    detect_fn = getattr(assistant, "detect_turn_language", None)
    if callable(detect_fn):
        try:
            lang = detect_fn(text or "", recent_user_turns=recent_turns or None)
            if lang in ("uk", "ru"):
                return lang
        except Exception as exc:
            logger.debug("PM language detection failed: %s", exc)
    return "ru"


def _pm_event_has_media(ev) -> bool:
    """Проверяет, содержит ли событие ЛС фото, видео, голос или документ."""
    msg = getattr(ev, "message", None)
    if msg is None:
        return False
    return any(
        getattr(msg, attr, None) is not None and type(getattr(msg, attr)).__name__ != "MagicMock"
        for attr in ("photo", "video", "voice", "audio", "video_note", "document")
    )


def _extract_pm_burst_text(events_list) -> str:
    parts = []
    for ev in (events_list or ()):
        txt = (getattr(getattr(ev, "message", None), "message", None) or "").strip()
        if txt:
            parts.append(txt)
    return "\n".join(parts).strip()


def _build_inflight_merged_burst(active_burst, prev_pending, followup_event):
    merged = []
    seen_ids = set()
    seen_obj_ids = set()
    for ev in (*(active_burst or ()), *(prev_pending or ()), followup_event):
        if ev is None:
            continue
        obj_id = id(ev)
        msg = getattr(ev, "message", None)
        mid = getattr(msg, "id", None)
        if obj_id in seen_obj_ids or (isinstance(mid, int) and mid > 0 and mid in seen_ids):
            continue
        seen_obj_ids.add(obj_id)
        if isinstance(mid, int) and mid > 0:
            seen_ids.add(mid)
        merged.append(ev)
    return merged


def _burst_exceeds_offline_gap(events_list) -> bool:
    extract_dt = getattr(assistant, "_extract_msg_datetime_utc", None)
    if not callable(extract_dt) or len(events_list) < 2:
        return False
    max_gap = float(getattr(assistant, "OFFLINE_CATCHUP_AGE_SECONDS", 90) or 90)
    prev_dt = None
    for ev in events_list:
        curr_dt = extract_dt(ev)
        if prev_dt is not None and curr_dt is not None and abs((curr_dt - prev_dt).total_seconds()) > max_gap:
            return True
        if curr_dt is not None:
            prev_dt = curr_dt
    return False


def _cancel_active_pm_generation(chat_id, reason: str, preserve_queues: bool = False) -> bool:
    """Снимает активный воркер генерации ЛС и очищает очереди для указанного chat_id."""
    worker = _PM_BURST_WORKERS.pop(chat_id, None)
    had_active = bool((worker and not worker.done()) or chat_id in _PM_ACTIVE_GENERATION)
    if worker and not worker.done():
        logger.info("Cancelling active PM burst worker for chat_id=%s (%s)", chat_id, reason)
        worker.cancel()
    if not preserve_queues:
        _PM_PENDING_QUEUES.pop(chat_id, None)
        _PM_LAST_ARRIVAL.pop(chat_id, None)
        _PM_INFLIGHT_RESTARTS.pop(chat_id, None)
        _PM_INFLIGHT_MERGED_CHATS.discard(chat_id)
    _PM_ACTIVE_GENERATION.discard(chat_id)
    _PM_ACTIVE_BURSTS.pop(chat_id, None)
    return had_active


async def _run_pm_burst_worker(chat_id):
    """Фоновый дебаунс-воркер ЛС с последовательной обработкой и защитой от гонок."""
    try:
        async with _pm_user_lock(chat_id):
            start_wait = time.time()
            max_debounce = 7.0
            while True:
                current_queue = _PM_PENDING_QUEUES.get(chat_id, [])
                if not current_queue:
                    break

                has_media_without_text = any(getattr(assistant, "has_pm_media_no_text", lambda e: False)(ev) for ev in current_queue)
                has_media_anticipating = any(getattr(assistant, "is_pm_media_anticipating_event", lambda e: False)(ev) for ev in current_queue)
                eff_max_debounce = 15.0 if has_media_without_text else max_debounce
                if (time.time() - start_wait) >= eff_max_debounce:
                    break

                if has_media_without_text:
                    quiet_target = 8.0
                elif has_media_anticipating:
                    quiet_target = 3.5
                elif len(current_queue) > 1:
                    quiet_target = 2.5
                else:
                    # Одиночный текстовый вопрос без ожидания снимка — минимальная задержка (0.8с вместо 2.0с)
                    quiet_target = 0.8

                last_arr = _PM_LAST_ARRIVAL.get(chat_id, start_wait)
                elapsed_since_last = time.time() - last_arr
                if elapsed_since_last >= quiet_target:
                    break

                remaining_quiet = max(0.2, min(quiet_target - elapsed_since_last, 1.0))
                await asyncio.sleep(remaining_quiet)

            while True:
                burst = _PM_PENDING_QUEUES.pop(chat_id, [])
                if not burst:
                    break
                is_inflight_merged = chat_id in _PM_INFLIGHT_MERGED_CHATS
                _PM_INFLIGHT_MERGED_CHATS.discard(chat_id)

                _PM_ACTIVE_GENERATION.add(chat_id)
                _PM_ACTIVE_BURSTS[chat_id] = list(burst)
                try:
                    pm_timeout = int(os.getenv("PM_BURST_ITEM_TIMEOUT_SECONDS", "800"))
                    if len(burst) == 1:
                        await asyncio.wait_for(assistant.handle_private_message(bot_client, burst[0]), timeout=pm_timeout)
                    elif (
                        is_inflight_merged
                        and _burst_exceeds_offline_gap(burst)
                        and callable(getattr(assistant, "_process_pm_sub_burst", None))
                    ):
                        await asyncio.wait_for(assistant._process_pm_sub_burst(bot_client, burst), timeout=pm_timeout)
                    else:
                        await asyncio.wait_for(assistant.handle_private_message_bundle(bot_client, burst), timeout=pm_timeout)
                    if _BOT_RUNTIME_ACTIVE:
                        for b_ev in burst:
                            b_mid = getattr(getattr(b_ev, "message", None), "id", None)
                            if isinstance(b_mid, int) and b_mid > 0:
                                await database.mark_tg_update_processed(chat_id, b_mid, kind="pm")
                except asyncio.TimeoutError:
                    logger.error(f"PM burst item processing timed out (> {pm_timeout}s) for chat_id={chat_id}")
                    _timeout_lang = _detect_pm_notice_lang(_extract_pm_burst_text(burst))
                    timeout_notice = (
                        "⏱ <i>Не вдалося вкластися у відведений час через пікове навантаження — запит зупинено. Повторіть повідомлення, будь ласка, і я розберу його заново.</i>"
                        if _timeout_lang == "uk"
                        else "⏱ <i>Не удалось уложиться в отведённое время из-за пиковой нагрузки — запрос остановлен. Повторите сообщение, пожалуйста, и я разберу его заново.</i>"
                    )
                    try:
                        _to_out = await tg_safety.send_message(
                            bot_client,
                            chat_id,
                            timeout_notice,
                            parse_mode="html",
                            timeout=min(25.0, TELEGRAM_REQUEST_TIMEOUT_SECONDS),
                            op="send_message:pm_timeout_notice",
                        )
                        if getattr(_to_out, "ok", False):
                            try:
                                await database.save_pm_message(chat_id, "Assistant", timeout_notice)
                            except Exception as save_err:
                                logger.warning("Failed to persist PM timeout notice for chat_id=%s: %s", chat_id, save_err)
                    except Exception as notify_err:
                        logger.warning(f"Failed to notify user about timeout in chat_id={chat_id}: {notify_err}")
                except Exception as item_err:
                    logger.exception(f"Error processing PM burst item for chat_id={chat_id}: {item_err}")
                finally:
                    if _PM_BURST_WORKERS.get(chat_id) is asyncio.current_task():
                        _PM_ACTIVE_GENERATION.discard(chat_id)
                        _PM_ACTIVE_BURSTS.pop(chat_id, None)

                if not _PM_PENDING_QUEUES.get(chat_id):
                    break
                await asyncio.sleep(0.5)
    except Exception as e:
        logger.exception(f"Unexpected error in PM burst worker: {e}")
    finally:
        current_t = asyncio.current_task()
        if _PM_BURST_WORKERS.get(chat_id) is current_t:
            _PM_ACTIVE_GENERATION.discard(chat_id)
            _PM_ACTIVE_BURSTS.pop(chat_id, None)
            _PM_LAST_ARRIVAL.pop(chat_id, None)
            _PM_BURST_WORKERS.pop(chat_id, None)
            _PM_INFLIGHT_RESTARTS.pop(chat_id, None)
            _PM_INFLIGHT_MERGED_CHATS.discard(chat_id)
        is_cancelled = current_t and (current_t.cancelled() or (hasattr(current_t, "cancelling") and current_t.cancelling() > 0))
        if not is_cancelled and _PM_PENDING_QUEUES.get(chat_id):
            import runtime_guard as _rg
            task = _rg.create_task(_run_pm_burst_worker(chat_id), name=f"pm_burst_rearm_{chat_id}")
            _PM_BURST_WORKERS[chat_id] = task


def _annotate_forwarded_pm_event(event, chat_id) -> bool:
    """Логирует и отмечает пересланное сообщение в ЛС без разрушения исходного текста."""
    pm_msg = getattr(event, "message", None)
    fwd_from = getattr(pm_msg, "fwd_from", None) if pm_msg is not None else None
    if not fwd_from or "unittest.mock" in type(fwd_from).__module__:
        return False
    fwd_name = getattr(fwd_from, "from_name", None) or ""
    fwd_date = getattr(fwd_from, "date", None)
    fwd_from_id = getattr(fwd_from, "from_id", None)
    hint_parts = ["пересланное сообщение"]
    if fwd_name:
        hint_parts.append(f"от «{str(fwd_name)[:80]}»")
    elif fwd_from_id is not None:
        hint_parts.append(f"from_id={fwd_from_id}")
    if fwd_date is not None:
        try:
            hint_parts.append(f"дата={fwd_date.isoformat() if hasattr(fwd_date, 'isoformat') else str(fwd_date)}")
        except Exception as _fwd_date_err:
            logger.debug("Failed to format fwd_date for chat_id=%s: %s", chat_id, _fwd_date_err)
    fwd_hint = " (" + ", ".join(hint_parts) + ")"
    for target in (event, pm_msg):
        try:
            setattr(target, "_is_forwarded", True)
            setattr(target, "_fwd_hint", fwd_hint)
        except Exception as _attr_err:
            logger.debug("Could not attach forward metadata on %s: %s", type(target).__name__, _attr_err)
    logger.info(
        "PM forwarded message detected chat_id=%s msg_id=%s%s",
        chat_id,
        getattr(pm_msg, "id", None),
        fwd_hint,
    )
    return True


@bot_client.on(events.NewMessage(incoming=True, func=lambda e: e.is_private))
async def handle_private_message(event):
    """Обработчик входящих личных сообщений (ЛС) бота с debouncing-бандлингом быстрых реплик."""
    await _wait_until_startup_ready()
    chat_id = event.chat_id
    pm_msg = getattr(event, "message", None)
    pm_msg_id = getattr(pm_msg, "id", None)
    if _BOT_RUNTIME_ACTIVE:
        if isinstance(pm_msg_id, int) and pm_msg_id > 0:
            if _is_pm_processed(chat_id, pm_msg_id):
                logger.debug("PM dedup: skipping already processed chat_id=%s msg_id=%s", chat_id, pm_msg_id)
                return
            try:
                if await asyncio.wait_for(database.is_tg_update_processed(chat_id, pm_msg_id, kind="pm"), timeout=15.0):
                    logger.info("PM persistent dedup: skipping chat_id=%s msg_id=%s", chat_id, pm_msg_id)
                    _mark_pm_processed(chat_id, pm_msg_id)
                    return
            except Exception as dedup_err:
                logger.debug("PM persistent dedup check failed: %s", dedup_err)
            _mark_pm_processed(chat_id, pm_msg_id)
        pm_age = _message_age_seconds(getattr(pm_msg, "date", None))
        if pm_age is not None and pm_age > PM_CATCHUP_MAX_AGE_SECONDS:
            logger.info(
                "PM catchup: skipping stale PM chat_id=%s msg_id=%s (age=%.1fh > %.1fh)",
                chat_id, pm_msg_id, pm_age / 3600.0, PM_CATCHUP_MAX_AGE_SECONDS / 3600.0,
            )
            return

    _annotate_forwarded_pm_event(event, chat_id)

    raw_text = (pm_msg.message or "").strip() if pm_msg else ""
    _PM_LAST_ARRIVAL[chat_id] = time.time()

    # Команды (/start, /case, /quiz, /calc, /help, /wipe, /chairside, /torque, /anes, /fdi, /aae, /sos, /pharma, /preserve и текстовые кнопки нижнего меню) исполняются сразу, без задержки очереди
    text_lower = raw_text.lower()
    text_norm = text_lower.replace("\ufe0f", "").replace("\ufe0e", "").strip()

    # Во время активной генерации обычное «стоп» / «отмена» / «скасувати» / «відміна» (без слэша) немедленно останавливает ответ
    bare_abort_token = text_norm.strip("!.… ")
    if chat_id in _PM_ACTIVE_GENERATION and bare_abort_token in _PM_BARE_ABORT_TOKENS:
        _abort_lang = "uk" if bare_abort_token in _PM_UK_ABORT_TOKENS else _detect_pm_notice_lang(
            raw_text, _PM_ACTIVE_BURSTS.get(chat_id)
        )
        _cancel_active_pm_generation(chat_id, f"bare abort text: {raw_text}")
        cancel_notice = (
            "⏹ <i>Поточний запит зупинено. Можна надіслати нове питання.</i>"
            if _abort_lang == "uk"
            else "⏹ <i>Текущий запрос остановлен. Можно отправить новый вопрос.</i>"
        )
        try:
            _cancel_out = await tg_safety.send_message(
                bot_client,
                chat_id,
                cancel_notice,
                parse_mode="html",
                timeout=min(15.0, TELEGRAM_REQUEST_TIMEOUT_SECONDS),
                op="send_message:pm_bare_cancel",
            )
            if getattr(_cancel_out, "ok", False):
                try:
                    await database.save_pm_message(chat_id, "Assistant", cancel_notice)
                except Exception as _save_err:
                    logger.debug("Failed to persist bare cancel notice for chat_id=%s: %s", chat_id, _save_err)
        except Exception as _cancel_err:
            logger.warning("Failed to send bare cancel notice for chat_id=%s: %s", chat_id, _cancel_err)
        if _BOT_RUNTIME_ACTIVE and isinstance(pm_msg_id, int) and pm_msg_id > 0:
            await database.mark_tg_update_processed(chat_id, pm_msg_id, kind="pm")
        return

    is_menu_cmd = (
        text_lower in getattr(assistant, "TEXT_MENU_COMMAND_MAP", {})
        or text_norm in getattr(assistant, "TEXT_MENU_COMMAND_MAP", {})
        or getattr(assistant, "resolve_menu_text_command", lambda t: None)(raw_text) is not None
    )
    is_fast_cmd = raw_text.startswith("/") or is_menu_cmd
    if is_fast_cmd:
        if text_lower in ("/ops", "/ops@docendo_bot", "/ops@docendobot", "/ops@endohelp_bot"):
            await _handle_admin_ops_command(bot_client, event, raw_text)
            if _BOT_RUNTIME_ACTIVE and isinstance(pm_msg_id, int) and pm_msg_id > 0:
                await database.mark_tg_update_processed(chat_id, pm_msg_id, kind="pm")
            return

        # Если пришла команда отмены/сброса (/cancel, /wipe, /stop), немедленно снимаем зависший воркер
        if any(raw_text.startswith(pfx) for pfx in ("/cancel", "/wipe", "/stop")):
            _cancel_active_pm_generation(chat_id, f"abort command: {raw_text}")

        if await chairside_tools.handle_if_chairside_command(bot_client, event, raw_text):
            if _BOT_RUNTIME_ACTIVE and isinstance(pm_msg_id, int) and pm_msg_id > 0:
                await database.mark_tg_update_processed(chat_id, pm_msg_id, kind="pm")
            return

        _pm_instant_commands = frozenset({
            "/start", "/help", "/calc", "/fdi", "/aae", "/support", "/status", "/profile",
        })
        _pm_cmd_tok = raw_text.split(None, 1)[0].split("@", 1)[0].lower() if raw_text.startswith("/") else ""
        if not _pm_cmd_tok:
            _resolved_menu_cmd = getattr(assistant, "resolve_menu_text_command", lambda _t: None)(raw_text)
            if _resolved_menu_cmd:
                _pm_cmd_tok = str(_resolved_menu_cmd).split(None, 1)[0].split("@", 1)[0].lower()
        _bypass_pm_lock = _pm_cmd_tok in _pm_instant_commands

        async def run_pm_cmd():
            pm_cmd_timeout = 60.0
            try:
                pm_cmd_timeout = float(getattr(assistant, "get_pm_command_timeout", lambda _t: 60.0)(raw_text))
                async def _exec_pm_cmd():
                    if _bypass_pm_lock:
                        await assistant.handle_private_message(bot_client, event)
                    else:
                        async with _pm_user_lock(chat_id):
                            await assistant.handle_private_message(bot_client, event)
                await asyncio.wait_for(_exec_pm_cmd(), timeout=pm_cmd_timeout)
                if _BOT_RUNTIME_ACTIVE and isinstance(pm_msg_id, int) and pm_msg_id > 0:
                    await database.mark_tg_update_processed(chat_id, pm_msg_id, kind="pm")
            except asyncio.TimeoutError:
                logger.error(f"PM command handler timed out (> {pm_cmd_timeout:g}s) for chat_id={chat_id}, raw_text={raw_text[:40]}")
                cmd_timeout_notice = (
                    f"⏱ <i>Команда не уложилась в отведённое время ({pm_cmd_timeout:g} с) из-за нагрузки — "
                    "выполнение остановлено. Повторите запрос чуть позже, пожалуйста.</i>"
                )
                try:
                    _cmd_to_out = await tg_safety.send_message(
                        bot_client,
                        chat_id,
                        cmd_timeout_notice,
                        parse_mode="html",
                        timeout=min(25.0, TELEGRAM_REQUEST_TIMEOUT_SECONDS),
                        op="send_message:pm_cmd_timeout_notice",
                    )
                    if getattr(_cmd_to_out, "ok", False):
                        try:
                            await database.save_pm_message(chat_id, "Assistant", cmd_timeout_notice)
                        except Exception as save_err:
                            logger.warning("Failed to persist PM command timeout notice for chat_id=%s: %s", chat_id, save_err)
                except Exception as notify_err:
                    logger.warning("Failed to notify user about PM command timeout in chat_id=%s: %s", chat_id, notify_err)
            except Exception as e:
                logger.exception(f"Unexpected error in PM command handler: {e}")

        runtime_guard.create_task(run_pm_cmd(), name=f"pm_cmd_{chat_id}")
        return

    # Обычные реплики, снимки и голосовые проверяем через быстрый in-flight триаж, если уже идёт генерация
    existing_worker = _PM_BURST_WORKERS.get(chat_id)
    if existing_worker and not existing_worker.done() and chat_id in _PM_ACTIVE_GENERATION:
        active_burst = list(_PM_ACTIVE_BURSTS.get(chat_id) or ())
        restarts = _PM_INFLIGHT_RESTARTS.get(chat_id, 0)
        if active_burst and restarts < inflight_triage.MAX_INFLIGHT_RESTARTS:
            orig_query = _extract_pm_burst_text(active_burst)
            followup_item = {
                "msg_id": pm_msg_id,
                "text": raw_text,
                "has_media": _pm_event_has_media(event),
                "date": getattr(pm_msg, "date", None),
            }
            triage_res = None
            try:
                triage_res = await asyncio.wait_for(
                    inflight_triage.run_inflight_followup_triage(
                        orig_query,
                        [followup_item],
                        bot_name=getattr(config, "BOT_DISPLAY_NAME", "") or "StomChat",
                        has_media=any(_pm_event_has_media(ev) for ev in active_burst),
                    ),
                    timeout=_PM_INFLIGHT_TRIAGE_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "PM in-flight triage timed out (>%ss) for chat_id=%s; keeping queue behavior",
                    _PM_INFLIGHT_TRIAGE_TIMEOUT_SECONDS, chat_id,
                )
            except Exception as triage_err:
                logger.warning(
                    "PM in-flight triage failed for chat_id=%s: %s; keeping queue behavior",
                    chat_id, triage_err,
                )

            action = str((triage_res or {}).get("action") or "").strip().upper() if isinstance(triage_res, dict) else ""
            still_active = (
                _PM_BURST_WORKERS.get(chat_id) is existing_worker
                and not existing_worker.done()
                and chat_id in _PM_ACTIVE_GENERATION
            )
            if action == "CANCEL":
                if still_active:
                    _cancel_lang = _detect_pm_notice_lang(raw_text, active_burst)
                    _cancel_active_pm_generation(chat_id, f"inflight triage CANCEL: {raw_text[:80]}")
                    runtime_guard.record_metric("inflight_cancel", "CANCEL")
                    cancel_notice = (
                        "⏹ <i>Поточний запит зупинено. Можна надіслати нове питання.</i>"
                        if _cancel_lang == "uk"
                        else "⏹ <i>Текущий запрос остановлен. Можно отправить новый вопрос.</i>"
                    )
                    try:
                        _cancel_out = await tg_safety.send_message(
                            bot_client,
                            chat_id,
                            cancel_notice,
                            parse_mode="html",
                            timeout=min(15.0, TELEGRAM_REQUEST_TIMEOUT_SECONDS),
                            op="send_message:pm_inflight_cancel",
                        )
                        if getattr(_cancel_out, "ok", False):
                            try:
                                await database.save_pm_message(chat_id, "Assistant", cancel_notice)
                            except Exception as _save_err:
                                logger.debug("Failed to persist inflight cancel notice for chat_id=%s: %s", chat_id, _save_err)
                    except Exception as _cancel_err:
                        logger.warning("Failed to send inflight cancel notice for chat_id=%s: %s", chat_id, _cancel_err)
                if _BOT_RUNTIME_ACTIVE and isinstance(pm_msg_id, int) and pm_msg_id > 0:
                    await database.mark_tg_update_processed(chat_id, pm_msg_id, kind="pm")
                return

            if still_active and action in ("SUPPLEMENT", "REPLACE"):
                prev_pending = list(_PM_PENDING_QUEUES.get(chat_id, []))
                merged_burst = _build_inflight_merged_burst(active_burst, prev_pending, event)
                _PM_INFLIGHT_RESTARTS[chat_id] = restarts + 1
                logger.info(
                    "PM in-flight triage %s for chat_id=%s (restart %d/%d): cancelling stale generation and merging %d events",
                    action, chat_id, restarts + 1, inflight_triage.MAX_INFLIGHT_RESTARTS, len(merged_burst),
                )
                _cancel_active_pm_generation(chat_id, f"inflight triage {action}: {raw_text[:80]}", preserve_queues=True)
                runtime_guard.record_metric("inflight_merge", action)
                _PM_PENDING_QUEUES[chat_id] = merged_burst
                _PM_LAST_ARRIVAL[chat_id] = time.time()
                _PM_INFLIGHT_MERGED_CHATS.add(chat_id)
                new_task = runtime_guard.create_task(_run_pm_burst_worker(chat_id), name=f"pm_burst_inflight_{chat_id}")
                _PM_BURST_WORKERS[chat_id] = new_task
                return

    # Обычные реплики, снимки и голосовые собираем в очередь для склейки быстрых сообщений
    queue = _PM_PENDING_QUEUES.setdefault(chat_id, [])
    if len(queue) > 25:
        dropped = len(queue) - 20
        logger.warning("PM pending queue overflow for chat_id=%s: dropping %d oldest messages", chat_id, dropped)
        _PM_PENDING_QUEUES[chat_id] = queue[-20:]
        queue = _PM_PENDING_QUEUES[chat_id]
    queue.append(event)

    existing_worker = _PM_BURST_WORKERS.get(chat_id)
    if existing_worker and not existing_worker.done():
        # Воркер уже ожидает или обрабатывает этот чат — он заберет новое сообщение из очереди.
        # Статус «обрабатываю ваш предыдущий запрос» шлём ТОЛЬКО если бот уже генерирует ответ LLM,
        # но НЕ во время начального ожидания debouncing-бандлинга (пока врач прикрепляет фото/голосовое).
        if chat_id in _PM_ACTIVE_GENERATION and not assistant.check_user_cooldown(chat_id, chat_id, "pm_busy_status", seconds=15):
            async def send_busy_hint():
                try:
                    await asyncio.sleep(1.0)
                    if not _PM_BURST_WORKERS.get(chat_id) or chat_id not in _PM_ACTIVE_GENERATION:
                        return
                    await tg_safety.send_message(
                        bot_client, chat_id,
                        "⏳ <i>Принял, обрабатываю ваш предыдущий запрос. Отвечу по порядку. Чтобы остановить текущий ответ — отправьте /cancel или «стоп».</i>",
                        parse_mode='html',
                        op="send_message:pm_busy_hint",
                    )
                except Exception as exc:
                    logger.debug("Failed to send PM busy hint: %s", exc)
            runtime_guard.create_task(send_busy_hint(), name=f"pm_busy_hint_{chat_id}")
        return

    task = runtime_guard.create_task(_run_pm_burst_worker(chat_id), name=f"pm_burst_{chat_id}")
    _PM_BURST_WORKERS[chat_id] = task

# Обработанные нажатия кнопок. Дедупликации не было: двойной тап по варианту
# викторины обрабатывался дважды — двойная смена стиля, двойной edit_message,
# потенциально двойной зачёт ответа.
HANDLED_CALLBACK_IDS = deque(maxlen=500)
_HANDLED_CALLBACK_SET = set()


# Префиксы callback_data, которые сами показывают всплывающее модальное окно (alert=True)
# или специфический тост с текстом, поэтому для них ранний пустой event.answer() откладывается.
DEFERRED_ALERT_PREFIXES = (
    "qa:",               # Групповой квиз с развернутым клиническим объяснением в alert
    "wiki_save:",        # Сохранение статьи со всплывающим подтверждением
    "wiki_page:",        # Постраничная навигация по вики (может показать alert)
    "noop",              # Информационный раздел
    "ping:",             # Отписка/настройки проактивных уведомлений (alert=True)
    "sos:ai",            # Клиническая генерация ИИ (показывает '⚡ Запускаю клинический ИИ...')
    "sos:ai:",           # Совместимость с проверками префикса sos:ai:
    "record:ai",         # Разбор медицинской карты с ИИ
    "rx:ai",             # Назначение/рецептура с ИИ
    "concilium:ai",      # Консилиум с ИИ
    "trans:ai",          # Перевод/расшифровка с ИИ
    "vs:ai",             # Сравнение/выбор с ИИ
    "file_frag:ai:",     # Извлечение фрагментов с ИИ
    "file_sys:",         # Системы файлов (может показать alert если не найдена)
    "anes_sos:ai:",      # SOS анестезия ИИ
    "pres_eval:ai:",     # Оценка витальности ИИ
    "xray_filt:",        # Фильтры рентгена (/xray) с тостами
    "xray_pm:",          # Действия со снимком в ЛС с тостами
    "onboard:spec:",     # Выбор специализации при онбординге с тостом
    "style:",            # Переключение стиля общения с тостом
    "proto:view:",       # Просмотр протокола (может показать alert)
    "fdi:",              # Интерактивная карта FDI / анатомия (может показать alert)
    "quiz:ans:",         # Тост 'Ответ зафиксирован в профиле!' или 'Разбор открыт!'
    "quiz_pm:",          # Тост ответа на утренний квиз из ЛС
    "nba:",              # Next Best Action уведомления/сохранение в закладки
    "bm:view:",          # Пересмотр закладки (может показать alert если удалена)
    "bm:del:",           # Удаление закладки с тостом
    "bm:cdel:",          # Подтверждение удаления закладки с тостом
    "case:start",        # Старт клинического кейса с тостом/уведомлением
    "case:opt:",         # Тост о выборе варианта в симуляторе
    "case:stale",        # Alert о завершённом/устаревшем кейсе
    "mod:",              # Инлайн-кнопки антиспама/модерации с alert
)


@bot_client.on(events.CallbackQuery)
async def handle_callback_query(event):
    """Централизованный диспетчер нажатий на инлайн-кнопки (навигация nav:*, меню menu:*, викторины quiz:*, кейсы case:*, калькулятор calc:*, стиль style:*)."""
    await _wait_until_startup_ready()
    cb_id = getattr(event, "id", None)
    if cb_id is not None:
        if cb_id in _HANDLED_CALLBACK_SET:
            logger.debug(f"Deduplicator: skipping repeated callback id={cb_id}")
            try:
                await asyncio.wait_for(event.answer(), timeout=5.0)
            except Exception as exc:
                # Не сняли спиннер на повторном нажатии: у врача кнопка крутится
                # до таймаута клиента, и он жмёт ещё раз — новый повтор.
                logger.debug("callback dedup: answer не прошёл id=%s (%s: %s)",
                             cb_id, type(exc).__name__, exc)
            return
        if len(HANDLED_CALLBACK_IDS) == HANDLED_CALLBACK_IDS.maxlen:
            _HANDLED_CALLBACK_SET.discard(HANDLED_CALLBACK_IDS[0])
        HANDLED_CALLBACK_IDS.append(cb_id)
        _HANDLED_CALLBACK_SET.add(cb_id)

    _orig_answer = event.answer
    _already_answered = False

    async def _safe_answer(*args, **kwargs):
        nonlocal _already_answered
        # Если ответ уже был отправлен и это повторный вызов без текста (пустой ack), безопасно выходим
        has_text = bool(args) or bool(kwargs.get("message"))
        if _already_answered and not has_text:
            return None
        try:
            res = await asyncio.wait_for(_orig_answer(*args, **kwargs), timeout=5.0)
            _already_answered = True
            return res
        except Exception as ans_err:
            _already_answered = True
            logger.debug("safe_answer caught: %s", ans_err)
            return None

    event.answer = _safe_answer

    data_bytes = getattr(event, "data", b"")
    data_str = data_bytes.decode('utf-8', errors='ignore') if isinstance(data_bytes, bytes) else str(data_bytes or "")

    # Мгновенно снимаем спиннер Telegram для чисто навигационных кнопок (< 10 мс)
    if not data_str.startswith(DEFERRED_ALERT_PREFIXES):
        try:
            await asyncio.wait_for(_orig_answer(), timeout=1.5)
            _already_answered = True
        except Exception as early_err:
            logger.debug("Early event.answer timeout or error: %s", early_err)

    try:
        # Chairside Clinical Tools fast callback dispatcher
        if data_str == "noop":
            await event.answer("ℹ️ Информационный раздел", alert=False)
            return
        if data_str in ("ping:opt_out", "ping:disable"):
            chat_id = getattr(event, "sender_id", None) or getattr(event, "chat_id", None)
            if chat_id:
                try:
                    assistant.set_ping_opt_out(chat_id, "button_click:opt_out")
                except Exception as opt_e:
                    logger.error("Failed to set opt-out on callback: %s", opt_e)
                try:
                    await event.answer("🔕 Проактивные напоминания отключены", alert=True)
                except Exception:
                    pass
                try:
                    await event.edit(
                        "🔕 <b>Проактивные сообщения и напоминания отключены.</b>\n\n"
                        "Вы всегда можете обратиться ко мне с любым клиническим вопросом — я на связи.",
                        parse_mode="html",
                        buttons=None
                    )
                except Exception as edit_err:
                    logger.debug("Failed to edit ping message on opt_out: %s", edit_err)
            return
        if await anti_spam.handle_moderation_callback(
            bot_client,
            event,
            data_str,
            admin_ids=get_admin_user_ids(),
            alert_ids=get_moderation_alert_ids(),
        ):
            return
        if await chairside_tools.dispatch_chairside_callback(bot_client, event, data_str):
            pass
        else:
            await assistant.handle_quiz_callback(bot_client, event)
    except Exception as e:
        if "MessageNotModifiedError" in type(e).__name__ or "Content of the message was not modified" in str(e):
            pass
        else:
            logger.exception(f"Unexpected error in CallbackQuery handler: {e}")
            if not _already_answered:
                try:
                    await asyncio.wait_for(_orig_answer("⚠️ Раздел временно недоступен. Попробуйте еще раз.", alert=True), timeout=5.0)
                    _already_answered = True
                except Exception:
                    pass
    finally:
        if not _already_answered:
            try:
                await asyncio.wait_for(_orig_answer(), timeout=5.0)
            except Exception as exc:
                logger.debug("Final callback answer fallback failed: %s", exc)


@bot_client.on(events.Raw(types.UpdateMessagePollVote))
async def handle_poll_vote(event):
    """Слушатель голосов в нативных опросах и квизах Telegram."""
    try:
        poll_id = getattr(event, "poll_id", None)
        if not poll_id or not getattr(event, "options", None):
            return

        selected_option = int(event.options[0].decode("utf-8"))
        user_id = telethon_utils.get_peer_id(event.peer)

        user_name = "Врач"
        try:
            entity = await asyncio.wait_for(bot_client.get_entity(event.peer), timeout=10.0)
            first_name = getattr(entity, "first_name", "") or ""
            last_name = getattr(entity, "last_name", "") or ""
            full_name = f"{first_name} {last_name}".strip()
            if full_name:
                user_name = full_name
            elif getattr(entity, "username", None):
                user_name = f"@{entity.username}"
        except Exception:
            pass

        import poll_storage
        saved = await asyncio.wait_for(
            poll_storage.record_vote(
                poll_id=poll_id,
                user_id=user_id,
                user_name=user_name,
                selected_option=selected_option,
            ),
            timeout=30.0,
        )
        if saved:
            logger.info(
                "📊 Записан голос врача %s (id=%s) в опросе %s: опция %s",
                user_name, user_id, poll_id, selected_option
            )
    except Exception as e:
        logger.error("Ошибка при обработке голоса в опросе: %s", e, exc_info=True)


@bot_client.on(events.Raw(types.UpdateMessagePoll))
async def handle_poll_update(event):
    """Слушатель изменений статуса опроса (закрытие, обновление)."""
    try:
        poll_id = getattr(event, "poll_id", None)
        if not poll_id:
            return

        import poll_storage

        # 1. Сохраняем агрегированные результаты голосования (в т.ч. для анонимных опросов)
        if getattr(event, "results", None):
            res = event.results
            total_voters = getattr(res, "total_voters", 0) or 0
            results_by_option = {}
            if getattr(res, "results", None):
                for ans_voter in res.results:
                    try:
                        opt_id = int(ans_voter.option.decode("utf-8"))
                        results_by_option[opt_id] = ans_voter.voters
                    except Exception:
                        pass
            if total_voters > 0 or results_by_option:
                await asyncio.wait_for(
                    poll_storage.update_poll_aggregate_results(
                        poll_id=poll_id,
                        total_voters=total_voters,
                        results_by_option=results_by_option
                    ),
                    timeout=30.0,
                )
                logger.info(
                    "📊 Обновлены результаты опроса #%s: всего %d, распределение: %s",
                    poll_id, total_voters, results_by_option
                )

        # 2. Обрабатываем закрытие опроса
        if getattr(event.poll, "closed", False):
            await asyncio.wait_for(poll_storage.close_poll(poll_id), timeout=30.0)
            logger.info("🔒 Опрос %s закрыт в Telegram", poll_id)
            try:
                poll_data = await asyncio.wait_for(poll_storage.get_poll(poll_id), timeout=30.0)
                if poll_data and not poll_data.get("resolution_msg_id") and poll_data.get("explanation_deep"):
                    import poll_engine
                    deep_exp = poll_data.get("explanation_deep")
                    seed_q = poll_data.get("discussion_seed_question")
                    vote_stats = await asyncio.wait_for(poll_storage.get_poll_summary_stats(poll_id), timeout=30.0)
                    opts = poll_data.get("options") or []
                    corr_idx = poll_data.get("correct_option_id")
                    corr_opt = opts[corr_idx] if corr_idx is not None and 0 <= corr_idx < len(opts) else None
                    debrief_text = poll_engine.generate_evening_poll_debrief(
                        explanation_deep=deep_exp,
                        discussion_seed_question=seed_q,
                        vote_stats=vote_stats,
                        question=poll_data.get("question"),
                        correct_option=corr_opt,
                        topic=poll_data.get("topic"),
                        poll_type=poll_data.get("poll_type")
                    )
                    reply_to = poll_data.get("poll_msg_id") or poll_data.get("case_msg_id")
                    debrief_chunks = (
                        html_safe.split_html(debrief_text, limit=4000)
                        if (isinstance(debrief_text, str) and html_safe.tg_utf16_len(debrief_text) > 4000)
                        else [debrief_text]
                    )
                    if not debrief_chunks:
                        debrief_chunks = [debrief_text]
                    res_msg = None
                    for d_idx, d_chunk in enumerate(debrief_chunks):
                        res_out = await tg_safety.send_message(
                            bot_client,
                            poll_data["chat_id"],
                            d_chunk,
                            reply_to=(reply_to if d_idx == 0 else None),
                            parse_mode='html',
                            timeout=TELEGRAM_REQUEST_TIMEOUT_SECONDS,
                            op="send_message:poll_manual_close_debrief",
                        )
                        if not res_out.ok:
                            if res_out.flooded:
                                logger.warning("FloodWait aborted manual poll debrief for %s: %s", poll_data["chat_id"], res_out.error)
                                break
                            logger.warning(
                                "Manual poll debrief chunk %d/%d failed for poll #%s: %s",
                                d_idx + 1, len(debrief_chunks), poll_id, res_out.error or res_out.reason,
                            )
                            break
                        if d_idx == 0:
                            res_msg = res_out.value
                    if res_msg and hasattr(res_msg, 'id'):
                        await asyncio.wait_for(poll_storage.save_poll_resolution(poll_id, res_msg.id), timeout=30.0)
            except Exception as debrief_err:
                logger.warning("Не удалось отправить дебрифинг при ручном закрытии опроса #%s: %s", poll_id, debrief_err)
    except Exception as e:
        logger.error("Ошибка при обновлении статуса опроса: %s", e, exc_info=True)


@client.on(events.NewMessage(pattern=r'\.dump', outgoing=True))

async def dump_handler(event):
    await event.edit("📦 <b>Начинаю тестовую выкачку истории...</b>", parse_mode='HTML')
    count = 0
    async for message in client.iter_messages(config.SOURCE_CHAT_ID, limit=500):
        # Здесь мы просто проверяем доступ
        count += 1
    await event.edit(f"✅ Успешно прочитано {count} последних сообщений. Доступ к архиву есть.")
@client.on(events.NewMessage(pattern=r'\.id', outgoing=True))
async def get_chat_id(event):
    chat_id = event.chat_id
    # Пытаемся достать ID топика
    topic_id = None
    if event.reply_to and event.reply_to.reply_to_top_id:
        topic_id = event.reply_to.reply_to_top_id
    elif event.reply_to:
        topic_id = event.reply_to.reply_to_msg_id

    # В Telethon для топиков часто используется просто reply_to_msg_id самого первого сообщения ветки
    # Если мы пишем просто в топик, то reply_to_msg_id сообщения, отправленного в топик, часто указывает на thread_id

    text = f"🆔 <b>Chat ID:</b> <code>{chat_id}</code>"
    if topic_id:
        text += f"\n📂 <b>Topic ID:</b> <code>{topic_id}</code>"
    else:
        text += "\n(Это не топик или я не смог определить ID ветки. Попробуй ответить на любое сообщение внутри топика командой .id)"

    await event.edit(text, parse_mode='HTML')
@client.on(events.NewMessage(pattern=r'\.test', outgoing=True))
async def manual_test_handler(event):
    current_chat_id = event.chat_id

    # Ищем, какой топик назначен для этого чата в REPORT_TARGETS.
    # Через resolve_report_targets, иначе элемент-не-словарь ронял обработчик
    # на AttributeError вместо ответа врачу.
    target_topic = None
    for target in resolve_report_targets():
        if target.get('chat_id') == current_chat_id:
            target_topic = target.get('topic_id')
            break

    await event.edit(f"🧪 <b>Тест кэша (Topic: {target_topic})...</b>", parse_mode='HTML')

    msgs = await database.get_last_n_messages(300)

    # 1. Генерация (передаем найденный target_topic)
    try:
        start = datetime.now()
        msg1 = await summarizer.process_summary_batch(
            msgs, bot_client, current_chat_id,
            topic_id=target_topic, # <-- Теперь передаем топик!
            msg_count=len(msgs)
        )
        t1 = (datetime.now() - start).total_seconds()

        if not msg1: return

        # 2. Кэш
        start = datetime.now()
        # Меняем 'chat' на 'current_chat_id'
        msg2 = await summarizer.process_summary_batch(msgs, bot_client, current_chat_id, msg_count=len(msgs), cached_message=msg1)
        t2 = (datetime.now() - start).total_seconds()
    finally:
        _clear_active_summary_status("manual_summary_test_done")

    status = "✅ ОК" if msg1 == msg2 and t2 < 5.0 else "❌ Ошибка"
    await event.respond(f"{status}\nГенерация: {t1:.1f}с\nКэш: {t2:.3f}с\nСовпадение: {msg1 == msg2}")
@client.on(events.NewMessage(pattern=r'\.weekly', outgoing=True))
async def manual_weekly_test(event):
    """Ручной запуск Еженедельной Газеты (Тест)."""
    chat_id = event.chat_id

    # Пытаемся определить топик, если это супергруппа
    topic_id = None
    if event.reply_to and event.reply_to.reply_to_top_id:
        topic_id = event.reply_to.reply_to_top_id
    elif event.reply_to:
        topic_id = event.reply_to.reply_to_msg_id

    # 1. Визуальное уведомление
    await event.edit(f"🗞 <b>Готовлю тестовый WEEKLY за 7 дней...</b>\nTarget Chat: <code>{chat_id}</code>\nTopic ID: <code>{topic_id}</code>", parse_mode='HTML')

    try:
        # 2. Берем диапазон (7 дней)
        end_time = datetime.now()
        start_time = end_time - timedelta(days=7)

        # 3. Достаем сообщения
        messages = await database.get_messages_for_range(start_time, end_time)

        if not messages:
            await event.edit("❌ Сообщений за неделю не найдено (или база пуста).")
            return

        await event.edit(f"🗞 <b>Анализирую {len(messages)} сообщений...</b>\nПишу лонгрид...", parse_mode='HTML')

        # 4. Запускаем генерацию
        result = await summarizer.process_weekly_batch(messages, bot_client, chat_id, topic_id=topic_id)

        if result:
            try:
                await event.delete() # Удаляем служебное сообщение ".weekly"
            except Exception as exc:
                # Голый `except:` здесь ловил и CancelledError с KeyboardInterrupt,
                # то есть остановка бота выглядела как «нет прав на удаление».
                # Сама неудача безобидна — служебная строка просто остаётся.
                logger.debug("weekly: служебное сообщение не удалено (%s: %s)",
                             type(exc).__name__, exc)
        else:
            await event.edit("❌ Ошибка генерации (вернулся None). Проверь логи.")

    except Exception as e:
        logger.error(f"Manual Weekly Error: {e}")
        await event.edit(f"❌ Ошибка: {e}")
    finally:
        _clear_active_summary_status("manual_weekly_test_done")
def extract_first_frame(video_path):
    path, error = __import__("media_tools")._extract_frame_sync(video_path)
    if error:
        logger.error("frame extraction failed: %s", error)
    return path
class TelethonEventAdapter:
    def __init__(self, message):
        self.message = message
        self.client = message.client

    def __getattr__(self, name):
        return getattr(self.message, name)

    async def get_sender(self):
        return await self.message.get_sender()

async def _iter_bot_group_gap_messages(fetch_client, chat_id, min_id: int, max_batches: int = BOT_GAP_PROBE_MAX_BATCHES):
    """
    Резервный догон сообщений группы для бот-аккаунта через channels.GetMessagesRequest(ids=...).
    В отличие от messages.getHistory (iter_messages), вызов get_messages(..., ids=...) разрешён ботам
    и закрывает дыры при ChannelDifferenceTooLong или свежей бот-сессии без channel_pts.
    """
    if fetch_client is None or chat_id is None or min_id <= 0:
        return
    get_msgs_fn = getattr(fetch_client, "get_messages", None)
    if not callable(get_msgs_fn):
        return
    # В unit-тестах MagicMock.get_messages не является корутиной и не возвращает список Message.
    if not isinstance(fetch_client, TelegramClient) and not inspect.iscoroutinefunction(get_msgs_fn):
        if type(get_msgs_fn).__name__ == "MagicMock":
            return

    cursor = int(min_id) + 1
    batch_size = 100
    for batch_idx in range(max_batches):
        ids = list(range(cursor, cursor + batch_size))
        try:
            raw_res = get_msgs_fn(chat_id, ids=ids)
            if inspect.isawaitable(raw_res):
                batch = await asyncio.wait_for(raw_res, timeout=TELEGRAM_REQUEST_TIMEOUT_SECONDS)
            else:
                batch = raw_res
        except Exception as probe_err:
            if type(probe_err).__name__ in ("ChannelPrivateError", "ChannelInvalidError", "BotMethodInvalidError"):
                logger.warning("bot gap probe stopped (%s): %s", type(probe_err).__name__, probe_err)
            else:
                logger.warning("bot gap probe failed at cursor=%s: %s", cursor, probe_err)
            break

        if not isinstance(batch, (list, tuple)):
            break

        valid_msgs = []
        for m in batch:
            m_id = getattr(m, "id", None)
            if not isinstance(m_id, int) or m_id <= min_id:
                continue
            if isinstance(m, (types.MessageEmpty, types.MessageService)):
                continue
            valid_msgs.append(m)

        if not valid_msgs:
            break

        valid_msgs.sort(key=lambda m: m.id)
        for m in valid_msgs:
            yield m

        highest_id = valid_msgs[-1].id
        cursor = max(cursor + batch_size, highest_id + 1)
        if batch_idx + 1 < max_batches:
            await asyncio.sleep(0.15)


async def sync_history():
    """Докачивает сообщения, пропущенные во время офлайна."""
    is_user_client_bot = _CLIENT_IS_BOT_DUPLICATE
    if not is_user_client_bot:
        try:
            me = await asyncio.wait_for(client.get_me(), timeout=15.0)
            if getattr(me, "bot", False) is True:
                is_user_client_bot = True
        except Exception as me_err:
            logger.debug(f"sync_history: get_me check failed: {me_err}")

    last_id = await asyncio.wait_for(database.get_last_msg_id(), timeout=30)
    if last_id == 0:
        logger.info("🆕 База пуста, синхронизация пропущена.")
        return

    if is_user_client_bot:
        logger.info(
            "🔄 Резервный догон группы ботом с ID %s (Telethon catch_up + channels.GetMessages)...",
            last_id,
        )
        msg_iter = _iter_bot_group_gap_messages(bot_client, config.SOURCE_CHAT_ID, last_id)
    else:
        logger.info(f"🔄 Проверка пропущенных сообщений с ID {last_id}...")
        msg_iter = client.iter_messages(config.SOURCE_CHAT_ID, min_id=last_id, reverse=True)

    count = 0
    last_synced_message = None

    synced_albums = {}
    synced_singles = []
    # Голосовые окна собираем ОТДЕЛЬНО от медиа: clinical_media_kind для них
    # отдаёт None, поэтому ни в synced_singles, ни в догон неразобранного
    # (has_media = 1) они не попадают, и без этого списка расшифровку получало
    # ровно одно голосовое окна — последнее.
    synced_voices = []
    # Автора спрашиваем один раз на догоняющий проход, а не на каждое
    # сообщение. Уникальных отправителей в чате сотни (по локальному снимку —
    # 749), а догонять приходится тысячи реплик: без кэша одна и та же справка
    # запрашивалась бы сотни раз. Неудачи кэшируются тоже — у удалённого
    # аккаунта запрос падает всегда, и платить за него на каждой его реплике
    # незачем.
    sender_cache = {}

    # Запрашиваем сообщения, ID которых больше последнего в базе
    async for message in msg_iter:
        try:
            # Используем ту же логику парсинга, что в handle_new_message
            cache_key = message.sender_id
            if cache_key is not None and cache_key in sender_cache:
                sender_name, sender_username = sender_cache[cache_key]
            else:
                sender = None
                try:
                    sender = await asyncio.wait_for(
                        message.get_sender(),
                        timeout=SYNC_SENDER_TIMEOUT_SECONDS,
                    )
                except Exception as exc:
                    logger.warning("sync sender lookup failed msg_id=%s sender_id=%s: %s", message.id, message.sender_id, exc)

                if sender is None:
                    sender_name = "Unknown"
                    sender_username = None
                elif hasattr(sender, 'title'):
                    sender_name = sender.title or "Администрация"
                    sender_username = getattr(sender, 'username', None)
                else:
                    first_name = getattr(sender, 'first_name', '') or ''
                    last_name = getattr(sender, 'last_name', '') or ''
                    sender_name = f"{first_name} {last_name}".strip() or "Unknown"
                    sender_username = getattr(sender, 'username', None)

                if cache_key is not None:
                    sender_cache[cache_key] = (sender_name, sender_username)


            reply_to_id = message.reply_to.reply_to_msg_id if message.reply_to else None

            # То же единое правило, что и в живом обработчике: догон не должен
            # тащить в платный Vision превью ссылок, гифки, кружки и стикеры.
            # Отсев целиком внутри clinical_media_kind: она сама вызывает
            # image_document (media_tools.py:385) и до него отбрасывает стикер,
            # кружок, гифку и web_preview. Отдельный вызов image_document здесь
            # стоял, но результат никуда не шёл — читалось как «фильтр забыли
            # применить», хотя он применён.
            media_type = clinical_media_kind(message)
            has_media = media_type is not None

            synced_ok = await asyncio.wait_for(
                database.save_message(
                    msg_id=message.id,
                    reply_to_msg_id=reply_to_id,
                    sender_id=message.sender_id,
                    sender_name=sender_name,
                    sender_username=sender_username,
                    text=message.message or "",
                    date=message.date,
                    has_media=has_media,
                    media_type=media_type
                ),
                timeout=30,
            )
            # Здесь потеря особенно дорога: догоняем как раз то, чего в базе нет,
            # и следующий проход синхронизации стартует уже от MAX(msg_id) —
            # то есть выше этой дыры. Второго шанса не будет.
            if not synced_ok:
                logger.error(
                    "MESSAGE NOT PERSISTED during sync msg_id=%s — пропуск останется в базе",
                    message.id,
                )

            if has_media:
                if getattr(message, 'grouped_id', None):
                    g_id = message.grouped_id
                    if g_id not in synced_albums:
                        synced_albums[g_id] = []
                    synced_albums[g_id].append(message)
                else:
                    synced_singles.append(message)
            elif is_voice_message(message):
                synced_voices.append(message)

            last_synced_message = message
            count += 1
            if count % 25 == 0:
                runtime_guard.write_heartbeat("sync_history")
        except Exception as e:
            logger.error(f"Ошибка синхронизации сообщения {message.id}: {e}")

    # Медиа из догона ставим пачкой. Очередь вмещает MEDIA_QUEUE_MAX_SIZE, а за
    # месяц простоя набираются сотни снимков — влезет не всё, и это штатно:
    # непоставленные остаются в базе с пустым media_description и достаются
    # оттуда recover_pending_media_analysis на следующих запусках. Считаем
    # отложенные и пишем ОДНУ сводную строку вместо сотен ERROR подряд.
    media_queued = 0
    media_deferred = 0

    for g_id, msgs in synced_albums.items():
        try:
            combined_text = "\n".join([m.message for m in msgs if m.message]).strip()
            if await enqueue_media_analysis(msgs, msgs[0].id, combined_text, bulk=True):
                media_queued += 1
            else:
                media_deferred += 1
        except Exception as e:
            logger.error(f"Failed to enqueue synced album {g_id}: {e}")

    for msg in synced_singles:
        try:
            if await enqueue_media_analysis([msg], msg.id, msg.message or "", bulk=True):
                media_queued += 1
            else:
                media_deferred += 1
        except Exception as e:
            logger.error(f"Failed to enqueue synced single message {msg.id}: {e}")

    if media_queued or media_deferred:
        logger.info(
            "sync media analysis queued=%s deferred=%s queue_max=%s "
            "(отложенные ждут в базе с пустым описанием, их подберёт "
            "recover_pending_media_analysis)",
            media_queued, media_deferred, MEDIA_QUEUE_MAX_SIZE,
        )

    # Голосовые окна отдаём ОТДЕЛЬНОЙ задаче, а не расшифровываем здесь.
    #
    # Внутри sync_history этого делать нельзя: подъём ждёт синхронизацию ровно
    # SYNC_HISTORY_TIMEOUT_SECONDS (900 с) и по таймауту роняет весь start_bot, а
    # десять голосовых по VOICE_ITEM_BUDGET_SECONDS — это до 2250 с. Бот ушёл бы
    # в цикл перезапусков ровно так же, как уходил при потолке синхронизации
    # 300 с. Отдельная задача со своим бюджетом подъём не срывает: сообщения уже
    # в базе, расшифровка догоняется отдельным UPDATE.
    if synced_voices:
        logger.info(
            "sync voice backlog: голосовых в окне %s (предел за заход %s)",
            len(synced_voices), VOICE_BACKLOG_MAX_ITEMS,
        )
        runtime_guard.create_task(
            transcribe_voice_backlog(synced_voices, source="sync"),
            name=f"voice_backlog_{synced_voices[-1].id}",
        )

    if count > 0:
        logger.info(f"✅ Синхронизация завершена. Докачано {count} сообщений.")
        if last_synced_message:
            # Медиа выше уже поставлено в очередь анализа. Прогонять последнее
            # сообщение ещё и через handle_new_message нельзя: оно скачается и
            # проанализируется повторно, а голосовое будет заново расшифровано
            # И ПОВТОРНО ОПУБЛИКОВАНО в чат — пользователи видели дубль
            # транскрипции при каждом рестарте и каждом прогоне watchdog'а.
            already_enqueued = {m.id for m in synced_singles}
            for msgs in synced_albums.values():
                already_enqueued.update(m.id for m in msgs)
            # Голосовые уже отданы в догон расшифровки. Прогон последнего из них
            # через handle_new_message расшифровал бы его вторым платным вызовом
            # и опубликовал транскрипцию дважды.
            already_enqueued.update(m.id for m in synced_voices)

            if last_synced_message.id in already_enqueued:
                logger.info(
                    f"🚀 Последнее пропущенное msg_id={last_synced_message.id} уже "
                    f"в очереди анализа медиа — повторно не обрабатываем."
                )
            elif not is_user_client_bot:
                logger.info(f"🚀 Обрабатываем последнее пропущенное сообщение msg_id={last_synced_message.id}...")
                adapter_event = TelethonEventAdapter(last_synced_message)
                runtime_guard.create_task(handle_new_message(adapter_event), name=f"sync_process_{last_synced_message.id}")
    else:
        logger.info("✅ Пропущенных сообщений не обнаружено.")

def _resolve_health_check_bot_id() -> int | None:
    bid = (
        getattr(assistant, "BOT_ID", None)
        or getattr(config, "BOT_ID", None)
        or FALLBACK_BOT_ID
    )
    try:
        return int(bid) if bid else None
    except (TypeError, ValueError):
        return None


def _is_bot_authored_hc_msg(msg, bot_id: int | None) -> bool:
    """True для сообщений бота (sender_id == bot_id или известный bot_id/флаг бота)."""
    if msg is None:
        return False
    sid = getattr(msg, "sender_id", None)
    if sid is None:
        from_id = getattr(msg, "from_id", None)
        sid = getattr(from_id, "user_id", None)
    if bot_id is not None and sid is not None:
        try:
            if int(sid) == int(bot_id):
                return True
        except (TypeError, ValueError):
            pass
    try:
        return bool(tg_safety.is_bot_sender(sid, sender=getattr(msg, "sender", None)))
    except Exception:
        return False


def _resolve_remote_non_bot_msg_id(messages, bot_id: int | None) -> int:
    """Возвращает максимальный id живого (не ботского и не сервисного) сообщения из выборки."""
    best = 0
    for m in (messages or []):
        mid = getattr(m, "id", None)
        if not isinstance(mid, int) or mid <= 0:
            continue
        if isinstance(m, (types.MessageEmpty, types.MessageService)):
            continue
        if _is_bot_authored_hc_msg(m, bot_id):
            continue
        if mid > best:
            best = mid
    return best


async def health_watchdog_task():
    """Контролирует, что Telethon реально получает новые сообщения, а не просто живит процесс.

    Различает «мягкие» сбои (таймауты, кратковременные сетевые задержки)
    и «жёсткие» (client.is_connected() == False после ожидания авто-реконнекта).

    Мягкий сбой добавляет 0.5 к счётчику, жёсткий — 1.0.  При сумме >= HEALTH_FAILURE_LIMIT (3)
    принимается решение о рестарте.  Итого: нужно 6 подряд таймаутов (30 мин) или
    3 подряд реальных дисконнекта (15 мин) для перезапуска.
    """
    failure_score = 0.0

    while True:
        await asyncio.sleep(HEALTH_CHECK_INTERVAL_SECONDS)

        try:
            # Даём Telethon 20 с на авто-реконнект MTProto, прежде чем считать
            # клиент потерянным. Без этого health_check ловил is_connected()==False
            # посреди нормального переподключения и стрелял рестартом.
            if not _CLIENT_IS_BOT_DUPLICATE and not client.is_connected():
                logger.warning("health_check: user client disconnected, waiting 20s for auto-reconnect…")
                await asyncio.sleep(20)
                if not client.is_connected():
                    raise ConnectionError("Telethon user client disconnected after 20s wait")

            if not bot_client.is_connected():
                logger.warning("health_check: bot client disconnected, waiting 20s for auto-reconnect…")
                await asyncio.sleep(20)
                if not bot_client.is_connected():
                    raise ConnectionError("Telethon bot client disconnected after 20s wait")

            # Активный пинг bot_client: проверяем, что MTProto-сокет бота реально жив и отвечает
            try:
                await asyncio.wait_for(
                    bot_client.get_me(),
                    timeout=TELEGRAM_REQUEST_TIMEOUT_SECONDS,
                )
            except Exception as get_me_err:
                if type(get_me_err).__name__ == "TypeNotFoundError" and bot_client.is_connected():
                    logger.warning(
                        "health_check: Telethon TypeNotFoundError on get_me() while connected (%s); treating as non-fatal TL schema drift.",
                        get_me_err,
                    )
                    failure_score = 0.0
                    continue
                raise

            if config.SOURCE_CHAT_ID is None:
                logger.warning("health_check пропущен: SOURCE_CHAT_ID не задан")
                failure_score = 0.0
                continue

            local_id = await asyncio.wait_for(database.get_last_msg_id(), timeout=30)
            remote_id = 0
            hc_bot_id = _resolve_health_check_bot_id()
            try:
                user_is_bot = _CLIENT_IS_BOT_DUPLICATE
                if not user_is_bot:
                    me_u = await asyncio.wait_for(client.get_me(), timeout=TELEGRAM_REQUEST_TIMEOUT_SECONDS)
                    user_is_bot = getattr(me_u, "bot", False) is True
                if not user_is_bot:
                    latest_messages = await asyncio.wait_for(
                        client.get_messages(config.SOURCE_CHAT_ID, limit=5),
                        timeout=TELEGRAM_REQUEST_TIMEOUT_SECONDS,
                    )
                    if latest_messages:
                        remote_id = _resolve_remote_non_bot_msg_id(latest_messages, hc_bot_id)
                elif local_id > 0:
                    probe_ids = list(range(local_id + 1, local_id + 21))
                    probe_msgs = await asyncio.wait_for(
                        bot_client.get_messages(config.SOURCE_CHAT_ID, ids=probe_ids),
                        timeout=TELEGRAM_REQUEST_TIMEOUT_SECONDS,
                    )
                    if isinstance(probe_msgs, (list, tuple)):
                        remote_id = _resolve_remote_non_bot_msg_id(probe_msgs, hc_bot_id)
            except telethon.errors.rpcerrorlist.BotMethodInvalidError:
                pass
            except Exception as hc_fetch_err:
                logger.debug("health_check fetch failed: %s", hc_fetch_err)

            if remote_id > local_id:
                await asyncio.sleep(3)
                local_id = await asyncio.wait_for(database.get_last_msg_id(), timeout=30)

            if remote_id > local_id:
                logger.warning(
                    "health_check нашел пропущенные сообщения: remote=%s local=%s. Запускаю catch_up/sync_history.",
                    remote_id,
                    local_id,
                )
                await _trigger_and_wait_telethon_catch_up(bot_client, timeout_seconds=10.0)
                await asyncio.wait_for(sync_history(), timeout=SYNC_HISTORY_TIMEOUT_SECONDS)
                await sync_recent_messages(bot_client)

            await _flush_telethon_session_state(bot_client)
            failure_score = 0.0
        except (asyncio.TimeoutError, TimeoutError) as exc:
            # Мягкий сбой: таймаут на get_messages или sync_history.
            # Может быть вызван временной задержкой MTProto, перегрузкой DC,
            # или тяжёлой синхронизацией. Считаем как полу-сбой.
            failure_score += 0.5
            logger.warning(
                "health_check soft timeout %s (score %.1f/%s): %s: %s",
                "⚠️", failure_score, HEALTH_FAILURE_LIMIT,
                type(exc).__name__, exc,
            )
        except Exception as exc:
            # Жёсткий сбой: реальный дисконнект, ошибка протокола и т.д.
            failure_score += 1.0
            # Тип обязателен: у asyncio.TimeoutError пустой str(), и в журнале
            # оставалось «health_check failed 1/3: » — четыре записи из четырёх
            # без единого слова о причине, притом что это путь к принудительному
            # перезапуску процесса. exc_info даёт стек: этот блок накрывает и
            # обращения к Telegram, и синхронизацию истории, и разбор ответа, а
            # различить их по тексту исключения нельзя.
            logger.error(
                "health_check hard failure (score %.1f/%s): %s: %s",
                failure_score,
                HEALTH_FAILURE_LIMIT,
                type(exc).__name__,
                exc,
                exc_info=True,
            )

        if failure_score >= HEALTH_FAILURE_LIMIT:
            logger.error("health_check forcing restart: отключаю client и bot_client, start.bat перезапустит процесс")
            runtime_guard.record_connection_failure("health_check_failure_limit")
            runtime_guard.dump_runtime_state("health_check_failure_limit")
            try:
                await asyncio.wait_for(bot_client.disconnect(), timeout=10)
            except Exception:
                pass
            try:
                await asyncio.wait_for(client.disconnect(), timeout=10)
            except Exception:
                pass
            return

def _read_trusted_pre_startup_heartbeat_utc():
    """
    Возвращает pre-startup heartbeat только если он записан здоровым процессом,
    а не предыдущей неудавшейся попыткой старта ('start_bot' / 'connect_backoff_wait').
    Это устраняет ловушку двойного рестарта, когда start #1 перезаписывал bot_heartbeat.json
    и схлопывал окно офлайна на start #2 до 0.1 ч.
    """
    pre_hb = runtime_guard.get_pre_startup_heartbeat_utc() if hasattr(runtime_guard, "get_pre_startup_heartbeat_utc") else None
    if pre_hb and pre_hb.tzinfo is None:
        pre_hb = pre_hb.replace(tzinfo=timezone.utc)
    if not pre_hb:
        return None
    try:
        hb_path = getattr(runtime_guard, "HEARTBEAT_PATH", None)
        if hb_path and os.path.exists(hb_path):
            with open(hb_path, "r", encoding="utf-8") as fh:
                hb_data = json.load(fh)
            if isinstance(hb_data, dict):
                hb_utc = parse_status_utc(hb_data.get("utc"))
                hb_reason = str(hb_data.get("reason") or "").strip()
                # Если pre_hb совпадает с текущим start_bot-маркером в файле (или прошлый старт умер до catchup),
                # не доверяем ему как времени здоровой работы.
                if hb_utc and abs((hb_utc - pre_hb).total_seconds()) < 2.0 and hb_reason in ("start_bot", "connect_backoff_wait"):
                    return None
    except Exception:
        pass
    return pre_hb


async def _trigger_and_wait_telethon_catch_up(cli, timeout_seconds: float = TELETHON_CATCHUP_WAIT_SECONDS):
    """
    Гарантирует догон пропущенных ЛС (GetDifference) и супергрупп (GetChannelDifference) в Telethon 1.42:
    1) Резолвит input_entity для WATCHED_CHATS, чтобы access_hash гарантированно лежал в _mb_entity_cache.
    2) Явно будит try_begin_get_diff(channel_id) для каналов из MessageBox.map (т.к. Telethon catch_up()
       сам будит только ENTRY_ACCOUNT, а не супергруппы без UpdateChannelTooLong).
    3) Вызывает catch_up() и ждёт завершения getting_diff_for (ограниченно, чтобы не сорвать старт).
    """
    if cli is None:
        return
    is_real_tg = isinstance(cli, TelegramClient)
    catch_up_fn = getattr(cli, "catch_up", None)
    if not is_real_tg and not inspect.iscoroutinefunction(catch_up_fn):
        return

    try:
        mb = getattr(cli, "_message_box", None)
        entity_cache = getattr(cli, "_mb_entity_cache", None)
        mb_map = getattr(mb, "map", None)

        if is_real_tg and mb is not None and isinstance(mb_map, dict):
            for chat_id in WATCHED_CHATS:
                try:
                    input_ent = await asyncio.wait_for(cli.get_input_entity(chat_id), timeout=10.0)
                    channel_id = getattr(input_ent, "channel_id", None)
                    access_hash = getattr(input_ent, "access_hash", None)
                    if channel_id and entity_cache is not None and access_hash is not None:
                        from telethon._updates import Entity, EntityType
                        entity_cache.put(Entity(EntityType.CHANNEL, channel_id, access_hash))
                    if channel_id and channel_id in mb_map:
                        mb.try_begin_get_diff(channel_id, "startup_watched_channel_catchup")
                        logger.info("🔄 Telethon channel catch_up scheduled for chat_id=%s (channel_id=%s)", chat_id, channel_id)
                except Exception as ent_err:
                    logger.debug("catch_up entity resolve skipped chat_id=%s: %s", chat_id, ent_err)

        if callable(catch_up_fn):
            res = catch_up_fn()
            if inspect.isawaitable(res):
                await asyncio.wait_for(res, timeout=10.0)

        # Дожидаемся фактического вычитывания GetDifference / GetChannelDifference очередью _update_loop
        getting_diff = getattr(mb, "getting_diff_for", None)
        updates_q = getattr(cli, "_updates_queue", None)
        deadline = time.monotonic() + max(1.0, float(timeout_seconds))
        last_hb = time.monotonic()
        while time.monotonic() < deadline:
            pending_diff = isinstance(getting_diff, (set, list, tuple)) and bool(getting_diff)
            pending_q = hasattr(updates_q, "empty") and callable(updates_q.empty) and (not updates_q.empty())
            if not pending_diff and not pending_q:
                break
            await asyncio.sleep(0.15)
            if time.monotonic() - last_hb >= 10.0:
                runtime_guard.write_heartbeat("telethon_catch_up")
                last_hb = time.monotonic()

        # Даём диспетчеризованным таскам handle_new_message / handle_private_message время стартануть и сохранить в БД
        handler_tasks = getattr(cli, "_event_handler_tasks", None)
        if isinstance(handler_tasks, set) and handler_tasks:
            snap = [t for t in list(handler_tasks) if hasattr(t, "done") and not t.done()]
            if snap:
                await asyncio.wait(snap, timeout=5.0)
        await asyncio.sleep(0.2)
        await _flush_telethon_session_state(cli)
    except Exception as catchup_err:
        logger.warning("Telethon catch_up finished with warning: %s", catchup_err)


async def sync_recent_messages(bot_client=None, max_lookback_hours: int = 24, max_replies: int = 10):
    """
    Безопасный доответ на пропущенные прямые обращения к боту во время офлайна/перезагрузки.

    1. Определяет диапазон времени офлайна:
       - по подтверждённой метке здоровой работы (bot_sync_state.last_healthy_online_utc), не затираемой неудачными стартами
       - по доверенному pre-startup heartbeat
       - по последнему сообщению бота в базе
       - ограничен окном не более max_lookback_hours (по умолчанию 24 ч).
    2. Извлекает входящие сообщения за время офлайна (не от бота) в хронологическом порядке (ASC).
    3. Отфильтровывает ТОЛЬКО прямые обращения:
       - @username бота или тег "бот"
       - команда /ask
       - реплай на реплику бота в активном диалоге
       Строго игнорирует общий флуд и пассивные реплики чата.
    4. Проверяет, отвечал ли бот на них ранее (по базе messages и bot_sent_messages, а также REPLIED_MSG_IDS).
    5. Ставит в очередь и последовательно отвечает через handle_group_direct_ask или check_and_trigger_assistant,
       соблюдая паузу (cooldown) между ответами против спама и лимитов API.
    """
    if bot_client is None:
        bot_client = globals().get("bot_client")
    if not bot_client:
        logger.warning("sync_recent_messages: bot_client недоступен")
        return 0

    lock = _get_sync_recent_lock()
    async with lock:
        return await _sync_recent_messages_locked(
            bot_client=bot_client,
            max_lookback_hours=max_lookback_hours,
            max_replies=max_replies,
        )


async def _sync_recent_messages_locked(bot_client, max_lookback_hours: int = 24, max_replies: int = 10):
    try:
        bot_username = (getattr(assistant, "BOT_USERNAME", None) or FALLBACK_BOT_USERNAME or "").lstrip("@").lower()
        bot_id = getattr(assistant, "BOT_ID", None) or FALLBACK_BOT_ID
        known_bots = assistant.get_known_bot_ids() if hasattr(assistant, "get_known_bot_ids") else set()
        if bot_id:
            known_bots.add(bot_id)

        now_utc = datetime.now(timezone.utc)
        max_window = timedelta(hours=max_lookback_hours)
        earliest_allowed = now_utc - max_window

        # 1) Подтверждённая отметка здоровой работы (переживает двойные рестарты) + доверенный heartbeat
        verified_online_str = await asyncio.wait_for(database.get_sync_state("last_healthy_online_utc"), timeout=15.0)
        verified_online_utc = parse_status_utc(verified_online_str)
        pre_hb = _read_trusted_pre_startup_heartbeat_utc()

        # 2) Последнее сообщение бота в базе
        last_bot_date_str = await asyncio.wait_for(database.get_last_bot_activity_timestamp(known_bots), timeout=30.0)
        last_bot_dt = None
        if last_bot_date_str:
            try:
                last_bot_dt = datetime.fromisoformat(last_bot_date_str)
            except Exception:
                try:
                    last_bot_dt = datetime.strptime(last_bot_date_str, "%Y-%m-%d %H:%M:%S")
                except Exception:
                    pass
            if last_bot_dt and last_bot_dt.tzinfo is None:
                last_bot_dt = last_bot_dt.replace(tzinfo=timezone.utc)

        candidates = [t for t in [verified_online_utc, pre_hb, last_bot_dt] if t]
        if candidates:
            detected_active = max(candidates)
            offline_start = detected_active - timedelta(minutes=3)
        else:
            offline_start = now_utc - timedelta(hours=12)

        if offline_start < earliest_allowed:
            offline_start = earliest_allowed
        if offline_start > now_utc:
            offline_start = now_utc - timedelta(minutes=15)

        cutoff_str = offline_start.strftime("%Y-%m-%d %H:%M:%S")
        hours_offline = (now_utc - offline_start).total_seconds() / 3600.0
        logger.info("📬 sync_recent_messages: поиск пропущенных обращений с %s (окно офлайна %.1f ч)", cutoff_str, hours_offline)

        rows = await asyncio.wait_for(database.get_candidate_messages_for_catchup(cutoff_str, known_bots, limit=500), timeout=30.0)
        if not rows:
            logger.info("📬 sync_recent_messages: входящих сообщений за окно офлайна не обнаружено")
            return 0

        fetch_client = _resolve_group_fetch_client()
        if fetch_client is client:
            try:
                me_u = await asyncio.wait_for(client.get_me(), timeout=10.0)
                if getattr(me_u, "bot", False) is True:
                    fetch_client = bot_client
            except Exception:
                pass

        replies_count = 0
        for row in rows:
            if replies_count >= max_replies:
                logger.info("📬 sync_recent_messages: достигнут лимит ответов за проход (%s)", max_replies)
                break

            msg_id, reply_to_msg_id, sender_id, sender_name, sender_username, text, date_str, has_media, media_type, media_desc = row

            # Защита от эскалации FloodWait во время доответа: если чат на активном кулдауне, прерываем цикл
            try:
                import tg_safety
                cd = tg_safety.default_cooldown()
                rem = cd.remaining(config.SOURCE_CHAT_ID)
                if rem > 0:
                    logger.warning(
                        "📬 sync_recent_messages: chat %s is under flood cooldown (%.1fs remaining). Halting catchup loop.",
                        config.SOURCE_CHAT_ID, rem
                    )
                    break
            except Exception:
                pass

            if msg_id in assistant.REPLIED_MSG_IDS:
                continue

            if await asyncio.wait_for(database.has_bot_replied_to_message(msg_id, known_bots), timeout=30.0):
                continue

            # Предохранитель 24 часа
            msg_dt = None
            if date_str:
                try:
                    msg_dt = datetime.fromisoformat(str(date_str))
                except Exception:
                    try:
                        msg_dt = datetime.strptime(str(date_str), "%Y-%m-%d %H:%M:%S")
                    except Exception:
                        pass
            if msg_dt:
                if msg_dt.tzinfo is not None:
                    msg_dt_utc = msg_dt.astimezone(timezone.utc)
                else:
                    msg_dt_utc = msg_dt.replace(tzinfo=timezone.utc)
                if (now_utc - msg_dt_utc).total_seconds() > 24 * 3600:
                    logger.info("Catchup: msg_id=%s старше 24 часов (%s), пропуск", msg_id, date_str)
                    continue

            text_clean = (text or "").strip()
            text_lower = text_clean.lower()

            is_mention = False
            mentioned, without_mention = strip_bot_mention(text_clean)
            if mentioned:
                is_mention = True
            elif bot_username and re.search(rf"(?i)@{re.escape(bot_username)}\b", text_clean):
                is_mention = True
            elif any(re.search(rf"(?i)@{re.escape(h)}\b", text_clean) for h in bot_mention_names()):
                is_mention = True
            elif text_lower.startswith("бот,") or text_lower.startswith("бот ") or text_lower == "бот":
                is_mention = True

            is_ask_match = re.match(r"^/ask(?:\s+(.*))?$", without_mention, re.DOTALL | re.IGNORECASE)
            is_ask = bool(is_ask_match)

            is_reply_to_bot = False
            if reply_to_msg_id:
                is_reply_to_bot = await asyncio.wait_for(
                    database.is_bot_message_or_sender(reply_to_msg_id, known_bots, config.SOURCE_CHAT_ID),
                    timeout=30.0,
                )

            if not (is_mention or is_ask or is_reply_to_bot):
                continue

            logger.info("📬 Catchup: обрабатываем пропущенное обращение msg_id=%s от %s (mention=%s, ask=%s, reply_to_bot=%s)", msg_id, sender_name, is_mention, is_ask, is_reply_to_bot)

            tg_msg = None
            try:
                tg_msg = await asyncio.wait_for(fetch_client.get_messages(config.SOURCE_CHAT_ID, ids=msg_id), timeout=15)
            except Exception as fetch_err:
                if fetch_client is not bot_client:
                    try:
                        tg_msg = await asyncio.wait_for(bot_client.get_messages(config.SOURCE_CHAT_ID, ids=msg_id), timeout=15)
                    except Exception:
                        pass
                if tg_msg is None:
                    logger.warning("Catchup: не удалось получить msg_id=%s из Telegram: %s", msg_id, fetch_err)
                    continue

            if not tg_msg:
                logger.warning("Catchup: сообщение msg_id=%s удалено из Telegram", msg_id)
                continue

            adapter_event = TelethonEventAdapter(tg_msg)
            replied_ok = False
            was_replied_before = bool(assistant.REPLIED_MSG_IDS.get(msg_id))

            try:
                if is_ask:
                    raw_q = is_ask_match.group(1) if is_ask_match else ""
                    _, question = strip_bot_mention(raw_q or "")
                    question = question.strip()
                    res = await asyncio.wait_for(
                        assistant.handle_group_direct_ask(bot_client, adapter_event, question),
                        timeout=240
                    )
                    replied_ok = bool(res) or (not was_replied_before and bool(assistant.REPLIED_MSG_IDS.get(msg_id)))
                elif is_mention:
                    question = without_mention.strip()
                    if question or reply_to_msg_id:
                        res = await asyncio.wait_for(
                            assistant.handle_group_direct_ask(bot_client, adapter_event, question),
                            timeout=240
                        )
                    else:
                        res = await asyncio.wait_for(
                            assistant.check_bot_mention_trigger(bot_client, adapter_event, msg_id, text_clean, sender_name),
                            timeout=180
                        )
                    replied_ok = bool(res) or (not was_replied_before and bool(assistant.REPLIED_MSG_IDS.get(msg_id)))
                elif is_reply_to_bot:
                    res = await asyncio.wait_for(
                        assistant.check_and_trigger_assistant(
                            bot_client, adapter_event, msg_id, text_clean, reply_to_msg_id,
                            sender_first_name=sender_name
                        ),
                        timeout=240
                    )
                    if not res:
                        res = await asyncio.wait_for(
                            assistant.check_bot_mention_trigger(bot_client, adapter_event, msg_id, text_clean, sender_name),
                            timeout=180
                        )
                    replied_ok = bool(res) or (not was_replied_before and bool(assistant.REPLIED_MSG_IDS.get(msg_id)))
            except Exception as e:
                logger.warning("Catchup reply execution failed for msg_id=%s: %s", msg_id, e)

            if replied_ok:
                assistant.REPLIED_MSG_IDS[msg_id] = True
                _mark_processed(config.SOURCE_CHAT_ID, msg_id)
                replies_count += 1
                await asyncio.sleep(2.5)

        logger.info("📬 sync_recent_messages завершен: ответов отправлено=%s", replies_count)
        return replies_count
    except Exception as e:
        logger.warning("sync_recent_messages error: %s", e)
        return 0


async def _catchup_missed_mentions(bot_client, window_minutes: int = 30):
    """Совместимость со старым именем функции: делегирует в sync_recent_messages."""
    return await sync_recent_messages(bot_client)


def _wrap_pm_message_event(bot_client, chat_id: int, msg_obj, existing_pm_row_id=None):
    """Оборачивает Telethon Message в event-подобный объект для handle_private_message."""
    from types import SimpleNamespace

    async def _get_sender():
        if hasattr(msg_obj, "get_sender"):
            return await msg_obj.get_sender()
        return getattr(msg_obj, "sender", None)

    async def _reply(*args, **kwargs):
        return await tg_safety.send_message(bot_client, chat_id, args[0] if args else kwargs.get("message", ""), **kwargs)

    async def _respond(*args, **kwargs):
        return await tg_safety.send_message(bot_client, chat_id, args[0] if args else kwargs.get("message", ""), **kwargs)

    return SimpleNamespace(
        chat_id=int(chat_id),
        sender_id=getattr(msg_obj, "sender_id", None) or int(chat_id),
        id=getattr(msg_obj, "id", None),
        message=msg_obj,
        client=bot_client,
        get_sender=_get_sender,
        reply=_reply,
        respond=_respond,
        is_private=True,
        _existing_pm_row_id=existing_pm_row_id,
    )


async def recover_interrupted_pms(bot_client, max_age_minutes: int = 120, min_age_seconds: int = 15, limit: int = 10) -> int:
    """
    Догоняет личные сообщения врачей, сохранённые в pm_messages прямо перед
    рестартом/крашем/убийством сторожем, но не получившие pm_reply.
    """
    try:
        candidates = await asyncio.wait_for(
            database.get_interrupted_pm_messages(
                max_age_minutes=max_age_minutes,
                min_age_seconds=min_age_seconds,
                limit=limit,
            ),
            timeout=20.0,
        )
    except Exception as exc:
        logger.warning("recover_interrupted_pms: query failed: %s", exc)
        return 0

    if not candidates:
        return 0

    logger.info("📬 recover_interrupted_pms: найдено %d прерванных ЛС за последние %d мин", len(candidates), max_age_minutes)
    recovered = 0
    pm_timeout = int(os.getenv("PM_BURST_ITEM_TIMEOUT_SECONDS", "650"))

    for row in candidates:
        uid = int(row.get("user_id") or 0)
        tg_mid = int(row.get("tg_msg_id") or 0)
        row_id = int(row.get("id") or 0)
        if uid <= 0 or tg_mid <= 0:
            continue

        lock = _pm_user_lock(uid)
        async with lock:
            try:
                if await asyncio.wait_for(database.is_tg_update_processed(uid, tg_mid, kind="pm"), timeout=10.0):
                    continue
                if await asyncio.wait_for(database.has_pm_reply_after(uid, row_id), timeout=10.0):
                    await database.mark_tg_update_processed(uid, tg_mid, kind="pm")
                    continue

                msg_out = await tg_safety.get_messages(
                    bot_client, uid, ids=tg_mid, timeout=15.0, op="recover_pm:get_message"
                )
                msg_obj = getattr(msg_out, "value", None) if getattr(msg_out, "ok", False) else None
                if msg_obj is None or not getattr(msg_obj, "id", None):
                    logger.info("recover_interrupted_pms: msg deleted/unavailable uid=%s tg_msg_id=%s", uid, tg_mid)
                    await database.mark_tg_update_processed(uid, tg_mid, kind="pm")
                    continue

                wrapped_ev = _wrap_pm_message_event(bot_client, uid, msg_obj, existing_pm_row_id=row_id)
                logger.info("📬 recover_interrupted_pms: доотвечаю на прерванное ЛС row_id=%s tg_msg_id=%s uid=%s", row_id, tg_mid, uid)
                await asyncio.wait_for(assistant.handle_private_message(bot_client, wrapped_ev), timeout=pm_timeout)
                await database.mark_tg_update_processed(uid, tg_mid, kind="pm")
                recovered += 1
            except asyncio.CancelledError:
                raise
            except Exception as rec_err:
                logger.warning("recover_interrupted_pms: failed row_id=%s tg_msg_id=%s uid=%s: %s", row_id, tg_mid, uid, rec_err)

    if recovered:
        logger.info("📬 recover_interrupted_pms: успешно доотвечено=%d из %d", recovered, len(candidates))
    return recovered


# --- ОБНОВЛЕННЫЙ START_BOT ---
async def start_bot():
    """Запуск бота и инициализация всех систем."""
    global _STARTUP_READY_EVENT, _BOT_RUNTIME_ACTIVE, _STARTUP_CATCHUP_ACTIVE, _STARTUP_CATCHUP_DONE, _CLIENT_IS_BOT_DUPLICATE
    _BOT_RUNTIME_ACTIVE = True
    _STARTUP_CATCHUP_ACTIVE = True
    _STARTUP_CATCHUP_DONE = False
    _CLIENT_IS_BOT_DUPLICATE = False
    _CAUGHT_UP_OFFLINE_VOICES.clear()
    _CAUGHT_UP_OFFLINE_VOICE_IDS.clear()
    _STARTUP_READY_EVENT = asyncio.Event()

    loop = asyncio.get_running_loop()
    def _loop_exception_handler(current_loop, context):
        msg = context.get("message", "Unhandled exception in event loop")
        exc = context.get("exception")
        logger.error(
            "💥 GLOBAL ASYNCIO EXCEPTION: %s, exception=%s, future=%s",
            msg, exc, context.get("future"), exc_info=exc
        )
        if exc and isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            logger.warning("Network connection dropped in background task: %s", exc)
        else:
            runtime_guard.throttled_log(
                logging.ERROR,
                f"unhandled_loop_exc_{type(exc).__name__ if exc else 'no_exc'}",
                "Необработанное исключение в asyncio: %s (%s)",
                msg, exc,
                logger=logger,
            )
    loop.set_exception_handler(_loop_exception_handler)

    runtime_guard.start_watchdog()
    runtime_guard.write_heartbeat("start_bot")
    runtime_guard.clear_summary_status("startup")

    # Сердцебиение запускается ЗДЕСЬ, а не в конце вместе с остальными задачами.
    #
    # Сторож убивает процесс, если heartbeat не обновлялся WATCHDOG_STALE_SECONDS
    # (300 с). До этой правки между write_heartbeat("start_bot") и запуском
    # heartbeat_task шёл весь сетевой подъём, и его собственные таймауты
    # складывались в бюджет БОЛЬШЕ сторожевого: client.start() 120 +
    # bot_client.start() 120 + get_my_id() 60 плюс init_assistant — свыше 300 с.
    # На медленной сети, то есть ровно тогда, когда подъём и без того труден,
    # сторож стрелял в процесс посреди подключения, start.bat поднимал его
    # заново, и бот уходил в цикл перезапусков, ни разу не встав.
    #
    # Держать сердцебиение с самого начала безопасно: каждый шаг подъёма и так
    # ограничен своим asyncio.wait_for, зависнуть навсегда ни один не может, а
    # сторож проверяет живость цикла событий — во время подключения цикл жив.
    runtime_guard.create_task(heartbeat_task(), "heartbeat")

    try:
        logger.info("🚀 Инициализация базы данных...")
        await asyncio.wait_for(database.init_db(), timeout=30)
        try:
            import poll_storage
            await poll_storage.init_poll_tables()
            logger.info("✅ Poll tables initialized in SQLite")
        except Exception as poll_init_err:
            logger.warning("Could not initialize poll tables: %s", poll_init_err)

        # Нарастающий бэкофф подключения к Telegram (10s -> 30s -> 60s -> 120s -> 300s).
        # Предотвращает бан по IP при падении серверов Telegram или сбоях сети.
        connect_wait = runtime_guard.get_startup_connect_wait()
        if connect_wait > 0:
            failures = runtime_guard.get_consecutive_connect_failures()
            logger.warning(
                "⏳ Задержка бэкоффа подключения к Telegram: серия сбоев=%d, пауза %.1f с перед коннектом...",
                failures,
                connect_wait,
            )
            slept = 0.0
            while slept < connect_wait:
                chunk = min(15.0, connect_wait - slept)
                await asyncio.sleep(chunk)
                slept += chunk
                runtime_guard.write_heartbeat("connect_backoff_wait")

        logger.info("🔗 Подключение к Telegram...")
        try:
            if isinstance(client, TelegramClient) and not runtime_guard._is_test_runner():
                await asyncio.wait_for(client.connect(), timeout=START_TIMEOUT_SECONDS)
                if not await asyncio.wait_for(client.is_user_authorized(), timeout=START_TIMEOUT_SECONDS):
                    try:
                        await asyncio.wait_for(client.disconnect(), timeout=5.0)
                    except Exception:
                        pass
                    raise RuntimeError("User client session is not authorized (re-auth required; interactive stdin blocked)")
            await asyncio.wait_for(client.start(), timeout=START_TIMEOUT_SECONDS)
        except Exception as client_err:
            delay = runtime_guard.record_connection_failure(f"client.start: {type(client_err).__name__}: {client_err}")
            logger.error(
                "❌ User client не подключился (%s: %s). Пауза следующего запуска: %d с.",
                type(client_err).__name__, client_err, delay
            )
            try:
                await asyncio.wait_for(client.disconnect(), timeout=5.0)
            except Exception:
                pass
            raise

        start_media_analysis_workers()
        reaction_engine.start_engine_worker()
        logger.info("🤖 Подключение bot client...")
        try:
            await asyncio.wait_for(bot_client.start(bot_token=config.BOT_TOKEN), timeout=START_TIMEOUT_SECONDS)
        except Exception as bot_err:
            delay = runtime_guard.record_connection_failure(f"bot_client.start: {type(bot_err).__name__}: {bot_err}")
            logger.exception(
                "❌ Bot client не подключился (%s: %s). Пауза следующего запуска: %d с.",
                type(bot_err).__name__, bot_err, delay
            )
            await stop_media_analysis_workers()
            reaction_engine.stop_engine_worker()
            try:
                await asyncio.wait_for(client.disconnect(), timeout=5.0)
            except Exception:
                pass
            raise

        # Оба клиента подключены успешно — сбрасываем серию сбоев
        runtime_guard.record_connection_success()

        # Фикс бага Telethon 1.42 (self_bot=None при восстановлении из сессии)
        # и снятие конфликта двух бот-сессий (client == bot_client или client.bot == True)
        client_me = None
        bot_me = None
        try:
            client_me = await asyncio.wait_for(client.get_me(), timeout=15.0)
        except Exception as cm_err:
            logger.debug("client.get_me check failed: %s", cm_err)
        try:
            bot_me = await asyncio.wait_for(bot_client.get_me(), timeout=15.0)
        except Exception as bm_err:
            logger.debug("bot_client.get_me check failed: %s", bm_err)

        if bot_me is not None and isinstance(bot_client, TelegramClient):
            try:
                mb_cache = getattr(bot_client, "_mb_entity_cache", None)
                if mb_cache is not None:
                    mb_cache.set_self_user(
                        bot_me.id,
                        bool(getattr(bot_me, "bot", True)),
                        getattr(bot_me, "access_hash", None),
                    )
            except Exception as cache_err:
                logger.debug("Failed to update bot_client self_bot entity cache: %s", cache_err)

        if (getattr(client_me, "bot", False) is True) or (
            bot_me is not None
            and getattr(client_me, "id", None) is not None
            and getattr(client_me, "id", None) == getattr(bot_me, "id", None)
            and isinstance(client, TelegramClient)
        ):
            _CLIENT_IS_BOT_DUPLICATE = True
            logger.info(
                "🛡️ User client (id=%s) является ботом/дублем bot_client — отключаю дублирующий клиент во избежание конфликтов и 429.",
                getattr(client_me, "id", None),
            )
            try:
                if getattr(client, "is_connected", lambda: False)():
                    await asyncio.wait_for(client.disconnect(), timeout=5.0)
            except Exception as disc_err:
                logger.debug("Duplicate client disconnect skipped: %s", disc_err)

        await asyncio.wait_for(get_my_id(), timeout=TELEGRAM_REQUEST_TIMEOUT_SECONDS)
        logger.info("🤖 Инициализация авто-ассистента...")
        await assistant.init_assistant(bot_client)

        # Все ID, команды и обработчики инициализированы — открываем гейт для catch_up апдейтов!
        _STARTUP_READY_EVENT.set()

        # Догоняем пропущенные ЛС и супергруппы через Telethon catch_up
        await _trigger_and_wait_telethon_catch_up(bot_client, timeout_seconds=TELETHON_CATCHUP_WAIT_SECONDS)

        # СИНХРОНИЗАЦИЯ ИСТОРИИ (userbot iter_messages или бот-зонд GetMessages при пробелах)
        try:
            await asyncio.wait_for(sync_history(), timeout=SYNC_HISTORY_TIMEOUT_SECONDS)
        except Exception as sync_exc:
            logger.warning("sync_history пропущена или завершилась с ошибкой: %s", sync_exc)

        if _CAUGHT_UP_OFFLINE_VOICES:
            voices_batch = list(_CAUGHT_UP_OFFLINE_VOICES)
            _CAUGHT_UP_OFFLINE_VOICES.clear()
            _CAUGHT_UP_OFFLINE_VOICE_IDS.clear()
            logger.info("catch_up voice backlog: голосовых в окне %s", len(voices_batch))
            runtime_guard.create_task(
                transcribe_voice_backlog(voices_batch, source="catch_up"),
                name=f"voice_catchup_{getattr(voices_batch[-1], 'id', 0)}",
            )

        await recover_pending_media_analysis()
        await sync_recent_messages(bot_client)

        _STARTUP_CATCHUP_ACTIVE = False
        _STARTUP_CATCHUP_DONE = True
        await database.set_sync_state("last_healthy_online_utc", runtime_guard.utc_now_text())
        await _flush_telethon_session_state(bot_client)

        # heartbeat уже запущен в начале start_bot — до сетевого подъёма.
        runtime_guard.create_task(scheduler_task(bot_client), "scheduler")
        runtime_guard.create_task(pm_ping_scheduler_task(bot_client), "pm_ping_scheduler")
        runtime_guard.create_task(outbox_worker_task(bot_client), "outbox_worker")
        runtime_guard.create_task(deferred_pm_worker_task(bot_client), "deferred_pm_worker")
        runtime_guard.create_task(recover_interrupted_pms(bot_client), "recover_interrupted_pms")
        runtime_guard.create_task(runtime_telemetry_task(), "runtime_telemetry")
        runtime_guard.create_task(summary_watchdog_task(), "summary_watchdog")
        runtime_guard.create_task(health_watchdog_task(), "health_watchdog")
        runtime_guard.create_task(media_recovery_task(), "media_recovery")
        runtime_guard.create_task(user_memory.group_memory_daemon_loop(), "group_memory_daemon")
        if getattr(config, "ENABLE_CLINICAL_RESCUE", False) and not getattr(config, "SUMMON_ONLY_GROUP_MODE", False):
            import clinical_rescue
            runtime_guard.create_task(clinical_rescue.clinical_rescue_daemon(bot_client), "clinical_rescue_daemon")
        else:
            logger.info(
                "Clinical rescue daemon is disabled (ENABLE_CLINICAL_RESCUE=%s, SUMMON_ONLY_GROUP_MODE=%s)",
                getattr(config, "ENABLE_CLINICAL_RESCUE", False),
                getattr(config, "SUMMON_ONLY_GROUP_MODE", False)
            )

        async def periodic_wal_checkpoint_loop():
            """Периодический сброс SQLite WAL (раз в 30 минут) для предотвращения разрастания WAL-файла."""
            while True:
                try:
                    await asyncio.sleep(1800)
                    await asyncio.wait_for(database.checkpoint_wal_async(mode="PASSIVE"), timeout=60.0)
                    logger.info("Periodic SQLite WAL checkpoint completed")
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.warning("Periodic WAL checkpoint failed: %s", e)

        runtime_guard.create_task(periodic_wal_checkpoint_loop(), "wal_checkpoint_daemon")
        logger.info("bot started, history synchronized, chat listener active")

        runners = []
        if not _CLIENT_IS_BOT_DUPLICATE:
            runners.append(asyncio.create_task(client.run_until_disconnected(), name="user_client_runner"))
        runners.append(asyncio.create_task(bot_client.run_until_disconnected(), name="bot_client_runner"))
        done, pending = await asyncio.wait(
            runners,
            return_when=asyncio.FIRST_COMPLETED
        )
        for completed_task in done:
            runner_name = completed_task.get_name() if hasattr(completed_task, "get_name") else "runner"
            try:
                exc = completed_task.exception()
                if exc:
                    delay = runtime_guard.record_connection_failure(f"{runner_name}: {type(exc).__name__}: {exc}")
                    logger.error(
                        "Client runner %s exited with exception: %s (next backoff=%ds)",
                        runner_name, exc, delay,
                    )
                else:
                    logger.warning("Client runner %s exited unexpectedly without exception", runner_name)
            except (asyncio.CancelledError, Exception) as run_err:
                logger.debug("Runner task finished: %s", run_err)
        for t in pending:
            t.cancel()
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
    finally:
        if _STARTUP_READY_EVENT is not None and not _STARTUP_READY_EVENT.is_set():
            _STARTUP_READY_EVENT.set()
        _STARTUP_CATCHUP_ACTIVE = False
        _BOT_RUNTIME_ACTIVE = False
        await _flush_telethon_session_state(bot_client)
        if not _CLIENT_IS_BOT_DUPLICATE and getattr(client, "is_connected", lambda: False)():
            await _flush_telethon_session_state(client)
        await stop_media_analysis_workers()
        reaction_engine.stop_engine_worker()
        runtime_guard.stop_watchdog()
        await runtime_guard.cancel_all_tasks(timeout=3.0)
        for _cli_name, _cli in (("bot_client", bot_client), ("client", client)):
            try:
                if getattr(_cli, "is_connected", lambda: False)():
                    await asyncio.wait_for(_cli.disconnect(), timeout=5.0)
            except Exception as _disc_err:
                logger.debug("Graceful disconnect skipped for %s: %s", _cli_name, _disc_err)


EXIT_CODE_ALREADY_RUNNING = 75
INSTANCE_LOCK_DIR = os.path.dirname(os.path.abspath(__file__))
_PID_LOCK_HANDLES = {}


def _acquire_pid_lockfile(ident: str) -> bool:
    """Кросс-сессионная OS-блокировка PID-файла на Windows (защита от Session 0/UAC обхода Global Mutex)."""
    if sys.platform != "win32":
        return True
    existing = _PID_LOCK_HANDLES.get(ident)
    if existing is not None and existing[0] == os.getpid():
        return True
    try:
        import msvcrt
        lock_dir = INSTANCE_LOCK_DIR or os.path.dirname(os.path.abspath(__file__))
        os.makedirs(lock_dir, exist_ok=True)
        lock_path = os.path.join(lock_dir, f"bot_instance_{ident}.lock")
        try:
            fh = open(lock_path, "a+")
        except OSError as open_err:
            logger.warning("PID lockfile open failed for %s (%s): treating lock as busy", ident, open_err)
            return False
        try:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            fh.seek(0)
            fh.truncate()
            fh.write(str(os.getpid()))
            fh.flush()
            _PID_LOCK_HANDLES[ident] = (os.getpid(), fh)
            return True
        except OSError:
            fh.close()
            return False
    except Exception as lock_err:
        logger.warning("PID lockfile check unexpected failure for %s: %s", ident, lock_err)
        return False


def acquire_single_instance_lock(max_retries=5, retry_interval=2.0):
    """Гарантирует запуск только одного экземпляра бота (Single Instance Lock)."""
    bot_display_name = getattr(config, "BOT_DISPLAY_NAME", "StomChat")
    bot_id = getattr(config, "BOT_ID", "")
    ident = f"{bot_display_name}_{bot_id}".strip("_")
    if sys.platform == "win32":
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            mutex_name = f"Global\\{ident}_Instance_Mutex"
            ERROR_ALREADY_EXISTS = 183
            ERROR_ACCESS_DENIED = 5
            for attempt in range(max_retries):
                mutex = kernel32.CreateMutexW(None, False, mutex_name)
                last_err = kernel32.GetLastError()
                is_busy = (not mutex) or (last_err in (ERROR_ALREADY_EXISTS, ERROR_ACCESS_DENIED))
                if not is_busy:
                    if _acquire_pid_lockfile(ident):
                        return mutex
                    if mutex:
                        kernel32.CloseHandle(mutex)
                elif mutex:
                    kernel32.CloseHandle(mutex)
                if attempt < max_retries - 1:
                    logger.warning(
                        "Another instance lock exists for %s (attempt %d/%d, last_err=%s). Waiting %.1fs for previous instance to exit...",
                        ident, attempt + 1, max_retries, last_err, retry_interval,
                    )
                    time.sleep(retry_interval)
            logger.warning(f"Another instance of {bot_display_name} bot is already running (Windows Single-Instance Lock active). Exiting with code {EXIT_CODE_ALREADY_RUNNING}.")
            sys.exit(EXIT_CODE_ALREADY_RUNNING)
        except SystemExit:
            raise
        except Exception as e:
            logger.warning(f"Failed to create Windows named mutex: {e}. Falling back to lockfile.")
            if not _acquire_pid_lockfile(ident):
                sys.exit(EXIT_CODE_ALREADY_RUNNING)
            return (_PID_LOCK_HANDLES.get(ident) or (None, None))[1]

    try:
        import fcntl
        lock_dir = INSTANCE_LOCK_DIR or "."
        os.makedirs(lock_dir, exist_ok=True)
        lock_file = open(os.path.join(lock_dir, f"bot_instance_{ident}.lock"), "a+")
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lock_file.seek(0)
        lock_file.truncate()
        lock_file.write(str(os.getpid()))
        lock_file.flush()
        return lock_file
    except (BlockingIOError, IOError, OSError) as e:
        logger.warning(f"Another instance of {bot_display_name} bot is already running (Linux flock: {e}). Exiting with code {EXIT_CODE_ALREADY_RUNNING}.")
        sys.exit(EXIT_CODE_ALREADY_RUNNING)
    except SystemExit:
        raise
    except Exception:
        pass
    return None


if __name__ == '__main__':
    import signal
    _instance_lock = acquire_single_instance_lock()

    def _handle_stop_signal(signum, frame):
        logger.info("Received stop signal (%s). Initiating graceful shutdown and WAL checkpoint...", signum)
        raise KeyboardInterrupt

    for _sig_name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        _sig = getattr(signal, _sig_name, None)
        if _sig is not None:
            try:
                signal.signal(_sig, _handle_stop_signal)
            except Exception:
                pass

    try:
        client.loop.run_until_complete(start_bot())
    except KeyboardInterrupt:
        logger.info("bot stopped cleanly by signal/user")
    except Exception:
        logger.exception("fatal bot crash")
        runtime_guard.dump_runtime_state("fatal_bot_crash")
        raise
    finally:
        try:
            database.close_db(checkpoint=True)
            logger.info("Graceful shutdown WAL checkpoint completed")
        except Exception as _ckpt_err:
            logger.warning("Error during shutdown WAL checkpoint: %s", _ckpt_err)
