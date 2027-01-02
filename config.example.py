# Шаблон конфигурации. Скопируйте его в config.py (config.py в .gitignore и на
# боевую машину через git не уезжает), а сами значения впишите в .env рядом.
#
# Имена ниже — КОНТРАКТ с кодом: он читает их как config.ИМЯ, и отсутствие
# любого из них даёт AttributeError. Цена промаха разная и она измерена:
#   * без API_ID или SOURCE_CHAT_ID падает импорт main.py (TelegramClient и
#     WATCHED_CHATS собираются на уровне модуля) — бот не поднимается совсем,
#     зато громко;
#   * без REPORT_TARGETS бот поднимается и выглядит живым, но рассылка молча
#     пуста: 749 врачей не получают ни дайджеста, ни недельной сводки, а в
#     журнале об этом одна строка.
# Полноту этого файла сторожит test_config_contract.py.
#
# Значений с рабочей машины здесь нет ни одного и быть не должно: ни токена, ни
# ключа, ни id чата, ни имени сессии. Всё это живёт только в .env.
import os
import sys
from dotenv import load_dotenv
import json

# Загружаем переменные из .env файла
load_dotenv()

# --- ФУНКЦИЯ ДЛЯ БЕЗОПАСНОГО ПОЛУЧЕНИЯ ПЕРЕМЕННЫХ ---
def get_env(key, default=None, required=False):
    value = os.getenv(key, default)
    if required and not value:
        print(f"ОШИБКА: Не найдена обязательная переменная окружения: {key}")
        print("Проверьте ваш файл .env")
        sys.exit(1)
    return value


def get_env_bool(key, default=False):
    value = os.getenv(key)
    if value is None or not str(value).strip():
        return bool(default)
    return str(value).strip().lower() in ("1", "true", "yes", "on")

# --- ЗАГРУЗКА И ВАЛИДАЦИЯ ---
BOT_TOKEN = get_env("TG_BOT_TOKEN", required=True)
# 1. Telegram Credentials
# int() обязателен: Telethon с API_ID-строкой не авторизуется, а ошибка вылезет
# уже в сети, где её примут за проблему связи. Лучше отказ на старте.
try:
    API_ID = int(get_env("TG_API_ID", required=True))
except ValueError:
    print("ОШИБКА: TG_API_ID должен быть числом.")
    sys.exit(1)

API_HASH = get_env("TG_API_HASH", required=True)
# Имя файла сессии Telethon. Пусто намеренно: имя с рабочей машины в версионном
# файле — утечка, которую .gitignore не прикрывает (там только сам *.session).
SESSION_NAME = get_env("TG_SESSION_NAME", "")

# 2. Настройки чатов
# Основной чат врачей. Если ID нет в конфиге, скрипт не упадет, но предупредит:
# при SOURCE_CHAT_ID=None бот не увидит ни одной реплики врачей и будет работать
# только в тестовом чате.
try:
    source_chat_raw = get_env("SOURCE_CHAT_ID")
    # Удаляем пробелы, приводим к int
    SOURCE_CHAT_ID = int(source_chat_raw) if source_chat_raw else None
except ValueError:
    # Само значение в текст не подставляем: id чата не должен попадать в stdout,
    # откуда его подберёт журнал запуска.
    print("ПРЕДУПРЕЖДЕНИЕ: SOURCE_CHAT_ID не число. Основной чат не отслеживается.")
    SOURCE_CHAT_ID = None

# Куда бот отвечает на служебные команды и куда шлёт технические сводки.
# Пусто — ответы уходить некуда, и врач видит тишину вместо ответа.
REPORT_CHAT_ID = get_env("REPORT_CHAT_ID", "")

# Кому уходят дайджест и недельная сводка. Формат в .env — одна строка JSON:
# REPORT_TARGETS=[{"chat_id": <id чата>, "topic_id": <id темы или null>}]
# Пустой список законен (рассылка выключена), но это и есть режим «никто ничего
# не получает» — проверьте, что тут именно то, что вы хотели.
try:
    targets_raw = get_env("REPORT_TARGETS", "[]")
    REPORT_TARGETS = json.loads(targets_raw)
except Exception as e:
    # Без эмодзи: config импортируется ДО настройки логирования, а cp1251-консоль
    # Windows на символе вне cp1251 роняет сам print — тогда в трейсбеке стоит
    # строка печати, а не настоящая ошибка .env, и причину не видно вообще.
    # Кириллица в cp1251 проходит.
    print(f"ОШИБКА разбора REPORT_TARGETS: {e}. Рассылка сводок не уйдёт никому.")
    REPORT_TARGETS = []

# 3. API Keys (Списки)
# В .env перечисляются через запятую: ключей несколько, чтобы упор в квоту одного
# не останавливал разбор чата целиком.
def parse_keys(key_string):
    if not key_string:
        return []
    # Разбиваем по запятой, удаляем пробелы
    return [k.strip() for k in key_string.split(',') if k.strip()]
# Модель для разбора снимков. Пусто — подпись к снимку не появится.
GROQ_VISION_MODEL = get_env("GROQ_VISION_MODEL", "")
GOOGLE_KEYS = parse_keys(get_env("GOOGLE_API_KEYS"))
GROQ_KEYS = parse_keys(get_env("GROQ_API_KEYS"))
AGENTROUTER_KEYS = parse_keys(get_env("AGENTROUTER_API_KEYS"))
AGENTROUTER_BASE_URL = get_env("AGENTROUTER_BASE_URL", "")

if not GOOGLE_KEYS and not GROQ_KEYS and not AGENTROUTER_KEYS:
    print("ВНИМАНИЕ: Не найдены ключи для нейросетей (GOOGLE, GROQ или AGENTROUTER). Саммери работать не будет.")
# Токен Telegraph. Без него длинный дайджест не выносится на страницу и режется
# жёстким пределом Telegram в 4096 символов.
TELEGRAPH_TOKEN = get_env("TELEGRAPH_TOKEN")
# 4. Модели
# Имена моделей не зашиты в шаблон намеренно: провайдеры снимают модели с
# обслуживания, и зашитое имя тихо превращается в отказ генерации.
GEMINI_MODEL = get_env("GEMINI_MODEL", "")
GROQ_MODEL = get_env("GROQ_MODEL", "")
AGENTROUTER_MODEL = get_env("AGENTROUTER_MODEL", "")
# --- НАСТРОЙКИ ПОИСКА ---
# Провайдер веб-поиска. Пусто — поиск по внешним источникам не работает, и на
# вопрос врача уйдёт ответ без ссылок.
SEARCH_PROVIDER = get_env("SEARCH_PROVIDER", "")
TAVILY_API_KEY = get_env("TAVILY_API_KEY")
KEENABLE_API_KEYS = parse_keys(get_env("KEENABLE_API_KEYS", ""))
KEENABLE_SEARCH_MODE = get_env("KEENABLE_SEARCH_MODE", "pro")

if SEARCH_PROVIDER == "tavily" and not TAVILY_API_KEY:
    print("ВНИМАНИЕ: Выбран провайдер Tavily, но TAVILY_API_KEY не установлен. Поиск работать не будет.")
if SEARCH_PROVIDER == "keenable" and not KEENABLE_API_KEYS:
    print("ВНИМАНИЕ: Выбран провайдер Keenable, но KEENABLE_API_KEYS не установлен. Будет использован резервный поиск.")

# Файл базы. Путь относительный: абсолютный путь с именем пользователя в
# версионном файле — та же утечка, что и имя сессии.
DB_PATH = get_env("DB_PATH", "stomat_bot.db")

# Настройки администрирования и идентичности бота
ADMIN_USER_IDS = []
ADMIN_ID = 0
BACKUP_RECIPIENT_IDS = []
ENABLE_DAILY_DB_BACKUP = False
DAILY_BACKUP_HOUR = 0
PROD_CHAT_IDS = []
TEST_CHAT_IDS = []
BOT_USERNAME = ""
BOT_ID = 0
ENDOCHAT_BOT_USERNAME = ""
ENDOCHAT_BOT_ID = 0
BOT_DISPLAY_NAME = ""
TG_SAFETY_TIMEOUT = 0.0
TG_SAFETY_MAX_RETRIES = 0
TG_SAFETY_BACKOFF = 0.0
TG_SAFETY_MIN_SLICE = 0.0
TG_SAFETY_MAX_COOLDOWNS = 0
SUMMARY_INTERVAL = 0
MAX_MSGS = 0
# Час отправки дайджеста. НЕ независим от main.DIGEST_WINDOW_START_HOUR: при
# REPORT_HOUR меньше 20 стык окон закрывает daily_window_start() через
REPORT_HOUR = 0
DAILY_POLL_HOUR = 0
DAILY_POLL_MINUTE = 0
DAILY_POLL_CUTOFF_HOUR = 0
DAILY_POLL_RESOLUTION_HOUR = 0
DAILY_POLL_RESOLUTION_CUTOFF_HOUR = 0
# --- МАСТЕР-ПЕРЕКЛЮЧАТЕЛЬ РЕЖИМА ГРУППЫ: «ТОЛЬКО ПО ВЫЗОВУ» (SUMMON-ONLY) ---
# True (по умолчанию): бот в группе молчит, если к нему не обратились явно (@bot, реплай, "бот помоги", /команда).
# Непрошеные пассивные ответы, спасение кейсов и утренние авто-опросы отключены.
# False: старый полный режим со случайными пассивными репликами и авто-опросами.
SUMMON_ONLY_GROUP_MODE = True

# Модульные переключатели:
ENABLE_PASSIVE_TEXT = False
ENABLE_PASSIVE_MEDIA = False
ENABLE_PASSIVE_REACTIONS = get_env_bool("ENABLE_PASSIVE_REACTIONS", False)
ENABLE_CLINICAL_RESCUE = False
ENABLE_QUESTION_LIFELINE = False
POLL_PROD_ENABLED = False
ENABLE_DAILY_POLLS = True

# Публичная загрузка клинических изображений на внешний CDN (Pixhost / Catbox) с вырезанием EXIF/GPS/XMP.
# По умолчанию включено для Telegraph-дайджестов; при pii_present=True или сбое CDN сохраняется локально в pdf_media_cache для PDF.
CLINICAL_IMAGE_PUBLIC_CDN = get_env_bool("CLINICAL_IMAGE_PUBLIC_CDN", True)
CATBOX_USER_HASH = get_env("CATBOX_USER_HASH", "")

PASSIVE_TEXT_PROBABILITY = 0.0
PASSIVE_MEDIA_PROBABILITY = 0.0

# Ограничение размера ответа при вызове в публичной группе (Group Brevity Guard)
GROUP_MAX_RESPONSE_CHARS = 800
GROUP_BREVITY_STRICT = True
MIN_DAILY_SUMMARY_MESSAGES = 5

MAX_DIALOGUE_BOT_REPLIES = 6
# Проактивные пинги в ЛС (по умолчанию включены с умным префильтром активных пользователей)
ENABLE_PM_PROACTIVE_PINGS = True
PASSIVE_COOLDOWN_BASE_MINUTES = 75
PASSIVE_COOLDOWN_MIN_MINUTES = 45
PASSIVE_COOLDOWN_MAX_MINUTES = 180
PASSIVE_COOLDOWN_ACTIVE_MINUTES = 20
PASSIVE_COOLDOWN_ACTIVE_FLOOR_MINUTES = 20
PASSIVE_VOLUME_GATE_MSGS = 20
CLINICAL_RESCUE_MIN_AGE_MINUTES = 60
CLINICAL_RESCUE_MAX_AGE_MINUTES = 180
DIALOGUE_THREAD_DEBOUNCE_SECONDS = 35
GROQ_WHISPER_MODEL = get_env("GROQ_WHISPER_MODEL", "whisper-large-v3-turbo")
WHISPER_PROMPT = get_env("WHISPER_PROMPT", "стоматология, зуб, препарирование, пульпит, кариес")
ENABLE_AUDIO_VOLUMEDETECT = True

# --- АНТИСПАМ / АНТИФИШИНГ (GOOGLE DECISIONS API) ---
# Режим: "enforce" (мут+удаление при высокой уверенности, отчёт при средней),
# "shadow" (только отчёт в ЛС админам), "off" (выключено).
ANTISPAM_ENABLED = True
ANTISPAM_MODE = get_env("ANTISPAM_MODE", "enforce")
ANTISPAM_MUTE_DAYS = 30
ANTISPAM_QUARANTINE_HOURS = 24
ANTISPAM_TRUSTED_MSG_COUNT = 10
ANTISPAM_ENFORCE_THRESHOLD = 0.90
ANTISPAM_REPORT_THRESHOLD = 0.60
ANTISPAM_HIJACK_THRESHOLD = 0.95
# Кому слать карточки антиспама в ЛС (если пусто — используется ADMIN_USER_IDS)
MODERATION_ALERT_IDS = []
