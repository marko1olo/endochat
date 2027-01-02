import atexit
import faulthandler
import asyncio
import io
import json
import logging
import os
import queue
import re
import threading
import time
import weakref
from collections import deque
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler

logger = logging.getLogger("runtime_guard")


def _default_log_path():
    """
    Куда писать журнал. Боевой bot.log тесты трогать не должны.

    configure_logging() вызывается на уровне модуля в main.py, поэтому ЛЮБОЙ
    тест, импортирующий main, начинал писать в журнал бота. Замер на 28 июля
    2026 на этой машине: в bot.log лежало 1629 строк работы бота и 1005 строк
    тестовой выдумки — несуществующие чаты, выдуманные врачи и строки ERROR,
    которых в работе не было. Именно этот файл читают, когда разбираются, почему
    бот вёл себя не так.

    Хуже того, журнал ротируется по 5 МБ. Один прогон набора добавляет около
    0.2 МБ, то есть полтора десятка прогонов вытесняют историю работы целиком.

    Имя точки входа — надёжный признак: тесты запускаются как test_*.py.
    Переменная окружения оставлена для случаев, когда нужно указать путь явно.
    """
    override = os.getenv("STOMCHAT_LOG_PATH")
    if override:
        return override
    if _is_test_runner():
        return "bot_test.log"
    return "bot.log"


def _is_test_runner() -> bool:
    try:
        import sys
        if "pytest" in sys.modules or os.getenv("PYTEST_CURRENT_TEST"):
            return True
        main_mod = sys.modules.get("__main__")
        if getattr(main_mod, "__package__", None) == "unittest":
            return True
        for arg in sys.argv:
            norm = (arg or "").lower().replace("\\", "/")
            base = os.path.basename(norm)
            if (
                (base.startswith("test_") and base.endswith(".py"))
                or base.startswith("tests.test_")
                or "tests/test_" in norm
                or "run_all_tests" in base
                or "run_all_suites" in base
                or "pytest" in base
                or base == "unittest"
            ):
                return True
    except Exception:
        pass
    return False


def _default_heartbeat_path():
    override = os.getenv("STOMCHAT_HEARTBEAT_PATH")
    if override:
        return override
    if _is_test_runner():
        return "bot_test_heartbeat.json"
    return "bot_heartbeat.json"


def _default_summary_status_path():
    override = os.getenv("STOMCHAT_SUMMARY_STATUS_PATH")
    if override:
        return override
    if _is_test_runner():
        return "bot_test_summary_status.json"
    return "bot_summary_status.json"


LOG_PATH = _default_log_path()
HEARTBEAT_PATH = _default_heartbeat_path()
SUMMARY_STATUS_PATH = _default_summary_status_path()

def _default_startup_state_path():
    if _is_test_runner():
        return "bot_test_startup_state.json"
    return "bot_startup_state.json"

def _default_watchdog_dump_path():
    override = os.getenv("STOMCHAT_WATCHDOG_DUMP_PATH")
    if override:
        return override
    if _is_test_runner():
        return "bot_test_watchdog_dump.txt"
    return "bot_watchdog_dump.txt"


STARTUP_STATE_PATH = _default_startup_state_path()
TELEGRAM_CONNECT_BACKOFF_STEPS = (10, 30, 60, 120, 300)
WATCHDOG_DUMP_PATH = _default_watchdog_dump_path()
HEARTBEAT_INTERVAL_SECONDS = 30
WATCHDOG_STALE_SECONDS = 300


def get_previous_heartbeat_utc():
    """Возвращает метку времени UTC (datetime) предыдущего сердцебиения из файла HEARTBEAT_PATH."""
    try:
        if os.path.exists(HEARTBEAT_PATH):
            with open(HEARTBEAT_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                utc_str = data.get("utc")
                if utc_str:
                    dt = datetime.fromisoformat(utc_str)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    return dt
    except Exception:
        pass
    return None


_PRE_STARTUP_HEARTBEAT_UTC = get_previous_heartbeat_utc()


def get_pre_startup_heartbeat_utc():
    """Возвращает зафиксированную при импорте метку времени последнего сердцебиения до текущего запуска."""
    return _PRE_STARTUP_HEARTBEAT_UTC

# Сколько сторож даёт себе на запись дампа и строки в журнал перед os._exit(78).
# См. _arm_hard_exit: выход не имеет права зависеть от того, удалась ли запись.
WATCHDOG_LOG_GRACE_SECONDS = 5.0
C_WATCHDOG_EXTRA_SECONDS = 30.0

_last_heartbeat_monotonic = time.monotonic()
_watchdog_stop = threading.Event()
_watchdog_thread = None
_maintenance_thread = None
_watchdog_active = False
_c_watchdog_lock = threading.Lock()
_c_watchdog_file = None
_c_watchdog_path = None

# --- ограничитель частоты записей -------------------------------------------
#
# Одна строка на инцидент, а не на сообщение врача.
#
# Отказы, которые лечатся этими правками, повторяются на КАЖДОМ обращении:
# файл статуса держит антивирус, ключи Gemini гео-заблокированы (замер по
# bot.log: 45 записей FAILED_PRECONDITION подряд по всем четырём ключам).
# Честная строка без ограничителя превращается в тысячи, а bot.log ротируется
# по 5 МБ (configure_logging) — то есть шум не просто мешает, он ВЫТЕСНЯЕТ из
# журнала историю работы бота, ровно ту, которую потом читают.
#
# Ограничитель считает, а не выбрасывает: число подавленных уезжает в следующую
# строку, и масштаб отказа оператору виден.
THROTTLE_WINDOW_SECONDS = 60.0
_throttle_lock = threading.Lock()
_throttle_state = {}


def throttled_log(level, key, message, *args, logger=None):
    """
    Записать не чаще одного раза в THROTTLE_WINDOW_SECONDS на ключ.

    Замок нужен по-настоящему: сюда заходят и петля событий, и поток сторожа.
    Сама запись делается ВНЕ замка — logging берёт свой замок на обработчике, и
    держать два замка вложенно на горячем пути незачем.

    logger передаётся вызывающим, чтобы имя в журнале осталось его собственным:
    оператор ищет отказы подпроцессов по `blocking_tools`, и подмена имени на
    `runtime_guard` сломала бы и поиск, и разбор по логгерам.
    """
    now = time.monotonic()
    with _throttle_lock:
        last, suppressed = _throttle_state.get(key, (None, 0))
        if last is not None and now - last < THROTTLE_WINDOW_SECONDS:
            _throttle_state[key] = (last, suppressed + 1)
            return False
        if len(_throttle_state) > 512:
            expired_keys = [k for k, v in _throttle_state.items() if now - v[0] >= THROTTLE_WINDOW_SECONDS]
            for k in expired_keys:
                _throttle_state.pop(k, None)
            if len(_throttle_state) > 512:
                _throttle_state.clear()
        _throttle_state[key] = (now, 0)
    if suppressed:
        message += " [подавлено похожих: %d за %.0f c]"
        args = args + (suppressed, now - last)
    (logger or logging.getLogger(__name__)).log(level, message, *args)
    return True


def reset_throttle():
    """Сбросить окна ограничителя. Нужно проверкам, чтобы не влиять друг на друга."""
    with _throttle_lock:
        _throttle_state.clear()


# Потолки расхода памяти для Micro-VPS (1 vCPU, 1 GB RAM):
# Systemd лимиты: MemoryHigh=750M, MemoryMax=850M
MEMORY_WARN_MB = 600.0
MEMORY_HIGH_MB = 750.0
MEMORY_MAX_MB = 850.0

# Семафор на параллельные дочерние подпроцессы (инвариант 12.4: MAX_CONCURRENT_SUBPROCESSES <= 2)
_MAX_CONCURRENT_SUBPROCESSES = max(1, int(os.getenv("MAX_CONCURRENT_SUBPROCESSES", "2")))
_SUBPROCESS_SEMAPHORE = None
_SUBPROCESS_SEMAPHORES_BY_LOOP = weakref.WeakKeyDictionary()


def get_subprocess_semaphore():
    """
    Глобальный семафор на параллельные дочерние подпроцессы (инвариант 12.4: MAX_CONCURRENT_SUBPROCESSES <= 2).
    Привязывается к текущему running loop (чтобы смена цикла событий или тесты
    не зависали на старом семафоре от закрытого цикла).
    """
    global _SUBPROCESS_SEMAPHORE
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None:
        sem = _SUBPROCESS_SEMAPHORES_BY_LOOP.get(loop)
        if sem is None:
            sem = asyncio.Semaphore(_MAX_CONCURRENT_SUBPROCESSES)
            _SUBPROCESS_SEMAPHORES_BY_LOOP[loop] = sem
        return sem
    if _SUBPROCESS_SEMAPHORE is None:
        _SUBPROCESS_SEMAPHORE = asyncio.Semaphore(_MAX_CONCURRENT_SUBPROCESSES)
    return _SUBPROCESS_SEMAPHORE


def clear_runtime_memory_caches():
    """
    Принудительно очищает локальные кэши в памяти при высоком расходе RAM.
    Сбрасывает кэш пережатых JPEG, кэши Vision, веб-поиска, grounding и сжимает память SQLite.
    """
    try:
        import media_tools
        if hasattr(media_tools, "_IMAGE_BASE64_CACHE") and isinstance(media_tools._IMAGE_BASE64_CACHE, dict):
            lock = getattr(media_tools, "_IMAGE_CACHE_LOCK", None)
            if lock is not None:
                with lock:
                    media_tools._IMAGE_BASE64_CACHE.clear()
                    if hasattr(media_tools, "_IMAGE_BASE64_CACHE_BYTES"):
                        media_tools._IMAGE_BASE64_CACHE_BYTES = 0
            else:
                media_tools._IMAGE_BASE64_CACHE.clear()
    except Exception as exc:
        throttled_log(logging.WARNING, "cache_clear_media_tools", "clear_runtime_memory_caches media_tools failed: %s", exc, logger=logger)

    try:
        import vision
        if hasattr(vision, "_RECENT_IMAGE_URLS") and isinstance(vision._RECENT_IMAGE_URLS, dict):
            vision._RECENT_IMAGE_URLS.clear()
        if hasattr(vision, "_VISION_CACHE") and isinstance(vision._VISION_CACHE, dict):
            vision._VISION_CACHE.clear()
    except Exception as exc:
        throttled_log(logging.WARNING, "cache_clear_vision", "clear_runtime_memory_caches vision failed: %s", exc, logger=logger)

    try:
        import blocking_tools
        if hasattr(blocking_tools, "_WEB_SEARCH_CACHE") and isinstance(blocking_tools._WEB_SEARCH_CACHE, dict):
            bt_lock = getattr(blocking_tools, "_WEB_STATE_LOCK", None)
            if bt_lock is not None:
                with bt_lock:
                    blocking_tools._WEB_SEARCH_CACHE.clear()
            else:
                blocking_tools._WEB_SEARCH_CACHE.clear()
    except Exception as exc:
        throttled_log(logging.WARNING, "cache_clear_blocking_tools", "clear_runtime_memory_caches blocking_tools failed: %s", exc, logger=logger)

    try:
        import gemini_client
        if hasattr(gemini_client, "_GROUNDING_CACHE") and isinstance(gemini_client._GROUNDING_CACHE, dict):
            gemini_client._GROUNDING_CACHE.clear()
    except Exception as exc:
        throttled_log(logging.WARNING, "cache_clear_gemini_client", "clear_runtime_memory_caches gemini_client failed: %s", exc, logger=logger)

    try:
        import database
        if hasattr(database, "shrink_memory_sync"):
            # Do not execute blocking SQLite PRAGMA shrink_memory directly on the asyncio event loop.
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                database.shrink_memory_sync()
    except Exception as exc:
        throttled_log(logging.WARNING, "cache_clear_db_shrink", "clear_runtime_memory_caches database shrink failed: %s", exc, logger=logger)


def enforce_memory_headroom(limit_mb: float = MEMORY_MAX_MB - 50.0) -> bool:
    """
    Проверяет, достаточно ли свободной памяти для запуска нового тяжелого подпроцесса.
    Если память приближается к потолку, форсирует gc.collect() и очистку кэшей.
    Возвращает True, если запуск безопасен, и False при критическом дефиците памяти.
    """
    rss = get_memory_usage_mb()
    if rss is None:
        return True
    if rss >= MEMORY_HIGH_MB:
        check_and_enforce_memory_limits()
        rss = get_memory_usage_mb() or rss
    return rss < limit_mb


def get_memory_usage_mb():
    """Возвращает текущий RSS процесса в мегабайтах или None, если недоступно."""
    try:
        import psutil
        return psutil.Process(os.getpid()).memory_info().rss / (1024.0 * 1024.0)
    except Exception:
        pass
    # Запасной вариант для Linux без psutil
    try:
        with open("/proc/self/statm", "r") as f:
            pages = int(f.read().split()[1])
            import resource
            page_size = resource.getpagesize()
            return (pages * page_size) / (1024.0 * 1024.0)
    except Exception:
        pass
    return None


def check_and_enforce_memory_limits():
    """
    Проверяет расход памяти текущего процесса на соответствие потолкам 1GB Micro-VPS.
    При превышении MEMORY_HIGH_MB (750 MB) запускает graceful gc.collect() и сброс кэшей.
    Если память превышает критический порог (>= 820 MB), пишет дамп состояния.
    Возвращает dict с метриками и предпринятыми действиями.
    """
    rss_mb = get_memory_usage_mb()
    if rss_mb is None:
        return {"status": "unavailable", "rss": None, "action": "none"}

    if rss_mb >= MEMORY_HIGH_MB:
        import gc
        collected = gc.collect()
        clear_runtime_memory_caches()
        collected += gc.collect()
        after_rss_mb = get_memory_usage_mb() or rss_mb
        throttled_log(
            logging.WARNING,
            "memory_high_threshold",
            "Превышен порог MemoryHigh (750MB): rss=%.1f MB -> gc.collect() и очистка кэшей освободили %d объектов, rss после=%.1f MB",
            rss_mb, collected, after_rss_mb,
        )
        if after_rss_mb >= (MEMORY_MAX_MB - 30.0):
            dump_runtime_state(f"critical_memory_pressure_rss_{after_rss_mb:.1f}mb")
            throttled_log(
                logging.CRITICAL,
                "memory_max_near_oom",
                "КРИТИЧЕСКИЙ РАСХОД ПАМЯТИ: rss=%.1f MB приближается к MemoryMax (850MB). Риск OOM!",
                after_rss_mb,
            )
        return {"status": "high", "rss_before": rss_mb, "rss_after": after_rss_mb, "action": "gc_collected"}
    elif rss_mb >= MEMORY_WARN_MB:
        throttled_log(
            logging.WARNING,
            "memory_warn_threshold",
            "Повышенный расход памяти: rss=%.1f MB (порог предупреждения %.0f MB)",
            rss_mb, MEMORY_WARN_MB,
        )
        return {"status": "warn", "rss": rss_mb, "action": "warn"}

    return {"status": "ok", "rss": rss_mb, "action": "none"}


def disable_console_quick_edit() -> bool:
    """
    Отключает QuickEdit Mode и Mouse Input на стандартном вводе консоли Windows.

    В режиме QuickEdit случайный клик мышью по окну cmd/conhost переводит окно
    в состояние "Select ...", после чего conhost.exe намертво блокирует любые
    синхронные WriteFile/WriteConsoleW из процесса и его супервизора.
    Для сброса ENABLE_QUICK_EDIT_MODE (0x0040) в Win32 SetConsoleMode обязательно
    одновременное выставление ENABLE_EXTENDED_FLAGS (0x0080).
    """
    if os.name != "nt":
        return False
    try:
        import ctypes
        import ctypes.wintypes as wt

        STD_INPUT_HANDLE = -10
        FILE_TYPE_CHAR = 0x0002
        ENABLE_MOUSE_INPUT = 0x0010
        ENABLE_QUICK_EDIT_MODE = 0x0040
        ENABLE_EXTENDED_FLAGS = 0x0080

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetStdHandle.argtypes = [wt.DWORD]
        kernel32.GetStdHandle.restype = wt.HANDLE
        kernel32.GetFileType.argtypes = [wt.HANDLE]
        kernel32.GetFileType.restype = wt.DWORD
        kernel32.GetConsoleMode.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
        kernel32.GetConsoleMode.restype = wt.BOOL
        kernel32.SetConsoleMode.argtypes = [wt.HANDLE, wt.DWORD]
        kernel32.SetConsoleMode.restype = wt.BOOL

        handle = kernel32.GetStdHandle(wt.DWORD(STD_INPUT_HANDLE & 0xFFFFFFFF))
        invalid_handle = ctypes.c_void_p(-1).value
        if not handle or handle == invalid_handle:
            return False
        if kernel32.GetFileType(handle) != FILE_TYPE_CHAR:
            return False

        mode = wt.DWORD(0)
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False

        new_mode = (mode.value & ~(ENABLE_QUICK_EDIT_MODE | ENABLE_MOUSE_INPUT)) | ENABLE_EXTENDED_FLAGS
        return bool(kernel32.SetConsoleMode(handle, new_mode))
    except Exception:
        return False


def _force_utf8_stdio():
    """Гарантирует UTF-8 для stdout/stderr (убирает mojibake 'D? DD' на Windows-консоли)."""
    import sys
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is None:
            continue
        try:
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
                continue
        except Exception:
            pass
        try:
            enc = (getattr(stream, "encoding", "") or "").lower()
            if "utf" not in enc and hasattr(stream, "buffer"):
                setattr(
                    sys,
                    stream_name,
                    io.TextIOWrapper(stream.buffer, encoding="utf-8", errors="replace", line_buffering=True),
                )
        except Exception:
            pass


try:
    _force_utf8_stdio()
except Exception:
    pass


class RedactingFormatter(logging.Formatter):
    _PATTERNS = (
        (re.compile(r"AIza[0-9A-Za-z-_]{35}"), lambda m: m.group(0)[:4] + "…" + m.group(0)[-4:]),
        (re.compile(r"gsk_[0-9A-Za-z]{48,}"), lambda m: m.group(0)[:4] + "…" + m.group(0)[-4:]),
        (re.compile(r"tvly-[0-9A-Za-z]{32,}"), lambda m: m.group(0)[:5] + "…" + m.group(0)[-4:]),
        (re.compile(r"sk-[0-9A-Za-z]{20,}"), lambda m: m.group(0)[:4] + "…" + m.group(0)[-4:]),
        (re.compile(r"\b\d{8,11}:[A-Za-z0-9_-]{35}\b"), lambda m: m.group(0).split(":")[0] + ":[REDACTED]"),
        (re.compile(r"Bearer\s+[A-Za-z0-9\-._~+/]+=*"), lambda m: "Bearer " + m.group(0)[7:11] + "…"),
        (re.compile(r"([?&]key=)[^&\s]+"), lambda m: m.group(1) + "…"),
    )

    def format(self, record):
        msg = super().format(record)
        for pat, repl in self._PATTERNS:
            msg = pat.sub(repl, msg)
        return msg


class _NonBlockingConsoleHandler(logging.Handler):
    """Пишет в stderr через bounded Queue (drop-on-full), исключая deadlock QuickEdit/pipe на Windows."""

    def __init__(self, stream, maxsize: int = 256):
        super().__init__()
        self._stream = stream
        self._queue: queue.Queue[str] = queue.Queue(maxsize=maxsize)
        self._stop = threading.Event()
        self._worker = threading.Thread(target=self._drain, name="stomchat-console-log", daemon=True)
        self._worker.start()

    def emit(self, record):
        try:
            msg = self.format(record)
            self._queue.put_nowait(msg + "\n")
        except queue.Full:
            pass
        except Exception:
            self.handleError(record)

    def _drain(self):
        while not self._stop.is_set() or not self._queue.empty():
            try:
                line = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self._stream.write(line)
                self._stream.flush()
            except ValueError:
                # Поток уже закрыт — завершаем фоновый drain, чтобы не крутиться вхолостую.
                break
            except Exception:
                pass

    def close(self):
        self._stop.set()
        super().close()


def configure_logging():
    _force_utf8_stdio()
    if not _is_test_runner():
        disable_console_quick_edit()
    import sys
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    formatter = RedactingFormatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    file_handler = RotatingFileHandler(
        LOG_PATH,
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)
    root.setLevel(logging.INFO)

    if os.getenv("ENDOCHAT_CONSOLE_LOG") == "1" or os.getenv("STOMCHAT_CONSOLE_LOG") == "1":
        console_handler = _NonBlockingConsoleHandler(sys.stderr)
        console_handler.setFormatter(formatter)
        root.addHandler(console_handler)

    logging.getLogger("telethon").setLevel(logging.ERROR)
    # Исключение из глушения: именно этот логгер печатает «Sleeping for Ns
    # (until ...) on <request>» при FloodWait. Telethon по умолчанию ПЕРЕЖИДАЕТ
    # флуд внутри вызова, и на уровне ERROR этой строки не видно — из-за чего
    # флуд в этом проекте оказался неизмерим в принципе: на 109 798 строк
    # bot.log.1 нашлось три flood-записи, и все три транспортные (HTTP 429), то
    # есть RPC-уровень не был виден ни разу. Без этой строки нельзя ни
    # подтвердить, ни опровергнуть, что бот попадает под ограничение частоты.
    logging.getLogger("telethon.client.users").setLevel(logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def utc_now_text():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _atomic_write_json(path: str, payload: dict, *, suppress_errors: bool = False) -> None:
    """Атомарно записывает JSON на диск с гарантированной очисткой .tmp файла при сбое."""
    tmp_path = f"{path}.{os.getpid()}_{threading.get_ident()}.tmp"
    for attempt in range(5):
        try:
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
            os.replace(tmp_path, path)
            return
        except OSError:
            try:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
            except OSError:
                pass
            if attempt == 4:
                if suppress_errors:
                    return
                raise
            time.sleep(0.02)


_MAX_WATCHDOG_DUMP_BYTES = 2 * 1024 * 1024


def _rotate_watchdog_dump_if_needed(path: str) -> None:
    if not path or path == os.devnull:
        return
    try:
        if os.path.exists(path) and os.path.getsize(path) >= _MAX_WATCHDOG_DUMP_BYTES:
            os.replace(path, f"{path}.1")
    except OSError as exc:
        throttled_log(logging.WARNING, "watchdog_dump_rotate", "watchdog dump rotation skipped for %s: %s", path, exc, logger=logger)


def _arm_c_watchdog() -> None:
    """
    Взводит/перезаряжает независимый C-уровневый сторож faulthandler.dump_traceback_later.

    Работает в нативном C-потоке CPython без захвата GIL и без записи в stderr
    (пишет напрямую в открытый fd WATCHDOG_DUMP_PATH / os.devnull), поэтому убивает
    процесс даже при полном зависании GIL или блокировке консоли conhost.exe.
    """
    if not _watchdog_active:
        return
    timeout_s = max(0.2, float(WATCHDOG_STALE_SECONDS) + float(C_WATCHDOG_EXTRA_SECONDS))
    with _c_watchdog_lock:
        if not _watchdog_active:
            return
        global _c_watchdog_file, _c_watchdog_path
        target_path = WATCHDOG_DUMP_PATH or os.devnull
        if _c_watchdog_file is None or _c_watchdog_file.closed or _c_watchdog_path != target_path:
            if _c_watchdog_file is not None and not _c_watchdog_file.closed:
                try:
                    faulthandler.cancel_dump_traceback_later()
                except Exception:
                    pass
                try:
                    _c_watchdog_file.close()
                except Exception:
                    pass
                _c_watchdog_file = None
            for candidate in (target_path, os.devnull):
                try:
                    _rotate_watchdog_dump_if_needed(candidate)
                    _c_watchdog_file = open(candidate, "a", encoding="utf-8")
                    _c_watchdog_path = candidate
                    break
                except OSError:
                    _c_watchdog_file = None
        if _c_watchdog_file is not None:
            try:
                faulthandler.dump_traceback_later(
                    timeout_s,
                    repeat=False,
                    file=_c_watchdog_file,
                    exit=True,
                )
            except Exception:
                pass


def _disarm_c_watchdog() -> None:
    """Отключает C-уровневый сторож и закрывает дескриптор дампа."""
    with _c_watchdog_lock:
        global _c_watchdog_file, _c_watchdog_path
        try:
            faulthandler.cancel_dump_traceback_later()
        except Exception:
            pass
        if _c_watchdog_file is not None:
            try:
                _c_watchdog_file.close()
            except Exception:
                pass
            _c_watchdog_file = None
        _c_watchdog_path = None


_MSK_TZ = timezone(timedelta(hours=3))
_METRICS_LOCK = threading.Lock()
_METRICS_RECENT_MAX = 8
_METRICS_DAY_MSK = datetime.now(_MSK_TZ).strftime("%Y-%m-%d")
_METRICS_COUNTS: dict[str, int] = {}
_METRICS_RECENT: deque[dict[str, str]] = deque(maxlen=_METRICS_RECENT_MAX)


def _current_msk_day() -> str:
    return datetime.now(_MSK_TZ).strftime("%Y-%m-%d")


def _rollover_metrics_locked(now_day: str) -> None:
    global _METRICS_DAY_MSK
    if _METRICS_DAY_MSK != now_day:
        _METRICS_DAY_MSK = now_day
        _METRICS_COUNTS.clear()
        _METRICS_RECENT.clear()


def record_metric(name: str, detail: str = "") -> None:
    """Thread-safe in-memory counter and bounded recent event ring (MSK day rollover)."""
    metric_name = str(name or "").strip()[:80]
    if not metric_name:
        return
    now_msk = datetime.now(_MSK_TZ)
    day_msk = now_msk.strftime("%Y-%m-%d")
    entry = {
        "ts": now_msk.strftime("%H:%M:%S"),
        "name": metric_name,
    }
    if detail:
        entry["detail"] = str(detail).strip()[:120]
    with _METRICS_LOCK:
        _rollover_metrics_locked(day_msk)
        _METRICS_COUNTS[metric_name] = _METRICS_COUNTS.get(metric_name, 0) + 1
        _METRICS_RECENT.append(entry)


def get_metrics_snapshot() -> dict:
    """Returns a defensive snapshot of today's MSK metrics counters and recent events."""
    now_day = _current_msk_day()
    with _METRICS_LOCK:
        _rollover_metrics_locked(now_day)
        return {
            "day_msk": _METRICS_DAY_MSK,
            "counts": dict(_METRICS_COUNTS),
            "recent": [dict(item) for item in _METRICS_RECENT],
        }


def reset_metrics_for_tests() -> None:
    """Clears in-memory metrics and resets the MSK day bucket (unit tests)."""
    global _METRICS_DAY_MSK
    with _METRICS_LOCK:
        _METRICS_DAY_MSK = _current_msk_day()
        _METRICS_COUNTS.clear()
        _METRICS_RECENT.clear()


def write_heartbeat(reason):
    global _last_heartbeat_monotonic
    _last_heartbeat_monotonic = time.monotonic()
    _arm_c_watchdog()

    payload = {
        "utc": utc_now_text(),
        "pid": os.getpid(),
        "reason": reason,
        "stale_after_seconds": WATCHDOG_STALE_SECONDS,
        "metrics": get_metrics_snapshot(),
    }
    _atomic_write_json(HEARTBEAT_PATH, payload)


def write_summary_status(status):
    payload = dict(status)
    payload["utc"] = utc_now_text()
    payload["pid"] = os.getpid()
    _atomic_write_json(SUMMARY_STATUS_PATH, payload)


def read_startup_state() -> dict:
    """Читает персистентное состояние запусков и бэкоффа подключения."""
    try:
        with open(STARTUP_STATE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return {}


def write_startup_state(state: dict):
    """Атомарно сохраняет состояние бэкоффа на диск."""
    payload = dict(state)
    payload["utc"] = utc_now_text()
    payload["pid"] = os.getpid()
    _atomic_write_json(STARTUP_STATE_PATH, payload, suppress_errors=True)


def get_connect_backoff_delay(consecutive_failures: int) -> int:
    """Возвращает задержку в секундах: 10s -> 30s -> 60s -> 120s -> 300s."""
    idx = max(0, min(consecutive_failures - 1, len(TELEGRAM_CONNECT_BACKOFF_STEPS) - 1))
    return TELEGRAM_CONNECT_BACKOFF_STEPS[idx]


def record_connection_failure(error_msg: str) -> int:
    """Фиксирует сбой подключения к Telegram, увеличивает счетчик серии и возвращает задержку."""
    state = read_startup_state()
    now_ts = time.time()
    last_ts = state.get("last_failure_timestamp", 0)
    # Если с момента прошлого сбоя прошло более 30 минут, начинаем серию заново
    if now_ts - last_ts > 1800:
        failures = 1
    else:
        failures = state.get("consecutive_failures", 0) + 1

    delay = get_connect_backoff_delay(failures)
    state["consecutive_failures"] = failures
    state["last_failure_timestamp"] = now_ts
    state["last_failure_error"] = str(error_msg)[:300]
    state["next_allowed_connect_timestamp"] = now_ts + delay
    write_startup_state(state)
    return delay


def record_connection_success():
    """Сбрасывает счетчик сбоев подключения при успешном коннекте обоих клиентов."""
    state = read_startup_state()
    if state.get("consecutive_failures", 0) > 0:
        state["consecutive_failures"] = 0
        state["last_success_timestamp"] = time.time()
        state.pop("next_allowed_connect_timestamp", None)
        write_startup_state(state)


def get_consecutive_connect_failures() -> int:
    return read_startup_state().get("consecutive_failures", 0)


def get_startup_connect_wait() -> float:
    """Возвращает оставшееся время ожидания бэкоффа в секундах (0.0 если ждать не нужно)."""
    state = read_startup_state()
    next_ts = state.get("next_allowed_connect_timestamp", 0)
    return max(0.0, next_ts - time.time())


def clear_summary_status(reason="idle"):
    write_summary_status({"active": False, "stage": reason})


def read_summary_status():
    """
    Разбор статуса или {}. Пустой словарь НЕ означает «сводки нет» — он же
    возвращается, когда файл не прочитан, и это два разных мира.

    Кто на этом стоит: release_generation_status (:172) решает по нему, гасить
    ли флаг генерации, а main.summary_watchdog_task (main.py:435) — ловить ли
    зависание дайджеста. Нечитаемый файл выглядит для обоих как «никакой сводки
    не идёт»: флаг гасится, сторож сводки разоружается, и зависший дайджест всего
    чата врачей теряется молча. Именно эту потерю разбирает докстрока
    release_generation_status. Возврат {} остаётся — управление не меняем,
    добавляем только запись.
    """
    try:
        with open(SUMMARY_STATUS_PATH, "r", encoding="utf-8") as status_file:
            return json.load(status_file)
    except FileNotFoundError:
        # До первого clear_summary_status("startup") (main.py:2142) файла нет.
        # Это штатное состояние, а не отказ: запись здесь была бы шумом на
        # каждый вызов и обесценила бы настоящие строки ниже.
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        # WARNING, а не DEBUG: замер по 131 219 строкам всех журналов на диске —
        # 0 записей DEBUG, корень стоит на INFO (:72 ниже). DEBUG здесь означал
        # бы отсутствие строки.
        throttled_log(
            logging.WARNING,
            "read_summary_status_failed",
            "статус сводки не прочитан path=%s: %s — сторож сводки на это время"
            " ослеп, зависание дайджеста не будет поймано",
            SUMMARY_STATUS_PATH,
            f"{type(exc).__name__}: {exc}",
        )
        return {}


# Виды работ, которые сторож саммари обязан охранять: только у них зависание
# означает потерянный отчёт всему чату врачей.
SUMMARY_KINDS = frozenset({"daily", "weekly", "group_summary"})
_SUMMARY_STATUS_LOCK = threading.Lock()


def release_generation_status(kind=None, reason=None, extra=None):
    """
    Снять флаг «идёт генерация», не погасив чужую работу.

    Файл статуса один на процесс, а пишут в него все: и дайджест, и любой ответ
    ассистента (триаж, рецензент, ответ в ЛС). Безусловный сброс в конце
    короткого ответа стирал отметку дайджеста, который в этот момент ещё
    считался, — и сторож терял способность увидеть его зависание. Поэтому
    обычная генерация не трогает флаг, пока активна сводка.

    Две разные охраны, и путать их нельзя:
      * своя работа — сводка. Конец её вызова к LLM ещё не конец конвейера:
        дальше публикация и отправка в чат, зависание там ловит тот же сторож.
        Флаг снимает владелец конвейера в самом конце (summarizer), не мы;
      * чужая работа — сводка идёт, а закончился посторонний ответ. Тем более
        не трогаем.

    Снятие флага и СОХРАНЕНИЕ разбора — разные вещи, и раньше первое стирало
    второе. Каскад моделей записывал в статус stage=all_exhausted вместе с
    причиной и текстом ошибки провайдера, после чего сразу снимал флаг — и
    файл превращался в «active: false, stage: pm_chat_done». Оператор, открывший
    статус после того, как бот не ответил, не находил там ни причины, ни
    ошибки. Поэтому extra позволяет погасить флаг И оставить разбор в том же
    файле: сторож обезоружен, диагностика на месте.

    Возвращает True, если флаг снят.
    """
    if kind in SUMMARY_KINDS:
        return False
    with _SUMMARY_STATUS_LOCK:
        current = read_summary_status()
        if current.get("active") and current.get("kind") in SUMMARY_KINDS:
            return False
        payload = {"active": False, "stage": reason or f"{kind or 'generation'}_done"}
        if extra:
            payload.update(extra)
        write_summary_status(payload)
        return True


def dump_active_tasks(dump_file):
    """Записывает в файл дампа состояние всех активных asyncio-задач с глубиной стека корутин."""
    try:
        now_mono = time.monotonic()
        tasks_snapshot = list(_ACTIVE_TASKS)
        dump_file.write(f"\n--- ACTIVE ASYNCIO TASKS ({len(tasks_snapshot)} active) ---\n")
        for t in tasks_snapshot:
            meta = _ACTIVE_TASK_METADATA.get(t, {})
            name = meta.get("name", t.get_name() if hasattr(t, "get_name") else "unknown")
            age = now_mono - meta.get("created_at", now_mono)
            is_done = t.done() if hasattr(t, "done") else False
            is_canc = t.cancelled() if hasattr(t, "cancelled") else False
            dump_file.write(f"Task name={name!r} age={age:.1f}s done={is_done} cancelled={is_canc}\n")
            if hasattr(t, "get_stack") and threading.current_thread() is threading.main_thread():
                stack = t.get_stack()
                if stack:
                    import traceback
                    for frame in stack:
                        for tbl in traceback.format_stack(frame)[-2:]:
                            dump_file.write(f"    {tbl.strip()}\n")
        dump_file.write("--- END ACTIVE ASYNCIO TASKS ---\n")
    except Exception as exc:
        dump_file.write(f"--- DUMP ACTIVE TASKS ERROR: {exc} ---\n")


def _runtime_brand_tag() -> str:
    try:
        import config
        if "endo" in str(getattr(config, "DB_PATH", "") or "").lower():
            return "ENDOCHAT"
    except Exception:
        pass
    dirname = os.path.basename(os.path.dirname(os.path.abspath(__file__))).lower()
    return "ENDOCHAT" if "endo" in dirname else "STOMCHAT"


def dump_runtime_state(reason):
    try:
        _rotate_watchdog_dump_if_needed(WATCHDOG_DUMP_PATH)
        with open(WATCHDOG_DUMP_PATH, "a", encoding="utf-8") as dump_file:
            dump_file.write(f"\n=== {_runtime_brand_tag()} RUNTIME DUMP ===\n")
            dump_file.write(f"utc={utc_now_text()} pid={os.getpid()} reason={reason}\n")
            faulthandler.dump_traceback(file=dump_file, all_threads=True)
            dump_active_tasks(dump_file)
            dump_file.write("=== END DUMP ===\n")
            dump_file.flush()
    except Exception as exc:
        # Писатель дампа гасил свой отказ молча, и это была вторая половина той же
        # слепоты: занятость файла — ровно та причина, по которой на этой машине
        # ломается запись heartbeat (main.py:417-421 про антивирус/индексатор).
        # Совпадение занятого файла с падением фоновой задачи оставляло разбор
        # НИГДЕ: ни в дампе, ни в журнале. Возврат остаётся тихим (управление не
        # меняем), но факт потери дампа теперь записан.
        throttled_log(
            logging.WARNING,
            "dump_runtime_state_failed",
            "дамп состояния НЕ записан reason=%s path=%s: %s",
            reason,
            WATCHDOG_DUMP_PATH,
            f"{type(exc).__name__}: {exc}",
        )


def _terminate_current_process_now(code: int) -> None:
    """
    Жёстко завершает текущий процесс на уровне ОС.

    На Windows os._exit(code) вызывает ExitProcess(code), который может зависнуть на
    LdrpLoaderLock / DllMain при заблокированном другом потоке. TerminateProcess
    сразу вызывает NtTerminateProcess без ожидания DllMain.
    """
    if os.name == "nt":
        try:
            import ctypes
            import ctypes.wintypes as wt

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetCurrentProcess.restype = wt.HANDLE
            kernel32.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
            kernel32.TerminateProcess.restype = wt.BOOL
            kernel32.TerminateProcess(kernel32.GetCurrentProcess(), wt.UINT(code & 0xFFFFFFFF))
        except Exception:
            pass
    os._exit(code)


def _arm_hard_exit(code, grace_seconds):
    """
    Назначить выход, который случится независимо от того, удалась ли запись.

    Зачем: logging берёт замок на обработчике, а сторож срабатывает как раз
    тогда, когда главный поток застрял — в том числе он мог застрять ВНУТРИ
    записи в журнал, держа этот замок. Тогда logger.critical из потока сторожа
    встал бы на замке навсегда, и зависание на 5 минут превратилось бы в вечное:
    процесс не убит, не перезапущен, врач ждёт бесконечно. Это было бы хуже
    исходной ошибки — молчаливого, но БЫСТРОГО выхода.

    Поэтому жёсткий выход назначается ДО попытки записи. На Windows после
    grace_seconds вызывается TerminateProcess, чтобы не зависнуть даже на
    LdrpLoaderLock внутри ExitProcess.
    """
    def _hard_exit():
        time.sleep(grace_seconds)
        _terminate_current_process_now(code)

    threading.Thread(target=_hard_exit, name="stomchat-hard-exit", daemon=True).start()


def _log_watchdog_exit(age, dump_error=None):
    """
    Единственная строка, по которой убийство сторожем вообще отличимо от
    отключения света, ручной остановки и падения интерпретатора.

    Замер по всем журналам на диске: 15 записей WATCHDOG EXIT в
    bot_watchdog_dump.txt (2026-05-18 .. 06-21) против 0 строк в bot.log,
    bot.log.1, bot_test.log и bot_supervisor.log. Кода выхода 78 нет даже в
    надзорном журнале start.bat. Пример из данных: 2026-05-19 13:45:46 журнал
    обрывается на извлечении кадра, сторож убивает pid 49776 в 13:51:03, а
    следующая строка — 2026-05-20 19:03:30. Бот лежал 29 часов, и установить
    по журналу, почему, было нельзя.

    CRITICAL, а не ERROR: это последнее, что процесс успевает сказать.
    """
    try:
        logging.getLogger(__name__).critical(
            "watchdog exit: цикл событий не отвечает %.1f c (порог %s c),"
            " pid=%s код выхода=78, дамп=%s%s",
            age,
            WATCHDOG_STALE_SECONDS,
            os.getpid(),
            WATCHDOG_DUMP_PATH,
            f", ДАМП НЕ ЗАПИСАН: {dump_error}" if dump_error else "",
        )
        # os._exit не выполняет ни atexit, ни флаш обработчиков. Оговорка честная:
        # у боевого RotatingFileHandler флаш уже делает сам StreamHandler.emit,
        # то есть на сегодняшней конфигурации строка доезжает и без этого цикла —
        # проверкой он не подтверждён как необходимый. Оставлен как страховка на
        # буферизующий обработчик (MemoryHandler, QueueHandler): с ним запись без
        # флаша умерла бы вместе с процессом, а это ровно тот случай, ради
        # которого правка и делается.
        for handler in list(logging.getLogger().handlers):
            try:
                handler.flush()
            except Exception:
                pass
    except Exception:
        # Отказ журнала не имеет права помешать выходу.
        pass


def _run_watchdog_maintenance_step():
    """Проверяет лимиты памяти и зависшие разовые задачи изолированно от liveness-потока."""
    try:
        check_and_enforce_memory_limits()
    except Exception as mem_exc:
        try:
            throttled_log(
                logging.WARNING,
                "watchdog_memory_check_failed",
                "ошибка проверки лимитов памяти: %s",
                f"{type(mem_exc).__name__}: {mem_exc}",
            )
        except Exception:
            pass

    # Мониторинг аномально зависших разовых задач (утечка корутин без таймаута)
    try:
        now_mono = time.monotonic()
        for meta in list(_ACTIVE_TASK_METADATA.values()):
            name = meta.get("name", "")
            if any(d in name for d in _DAEMON_TASK_NAMES):
                continue
            task_age = now_mono - meta.get("created_at", now_mono)
            if task_age > TASK_STALE_WARN_SECONDS:
                throttled_log(
                    logging.WARNING,
                    f"stale_task_{name}",
                    "Обнаружена зависшая фоновая задача: name=%s возраст=%.0f с (порог %.0f с)",
                    name, task_age, TASK_STALE_WARN_SECONDS,
                )
    except Exception as task_scan_exc:
        try:
            throttled_log(
                logging.WARNING,
                "watchdog_task_scan_failed",
                "watchdog task scan error: %s",
                task_scan_exc,
            )
        except Exception:
            pass


def _maintenance_loop():
    while not _watchdog_stop.wait(HEARTBEAT_INTERVAL_SECONDS):
        _run_watchdog_maintenance_step()


def _watchdog_loop():
    while not _watchdog_stop.wait(HEARTBEAT_INTERVAL_SECONDS):
        try:
            # Проверка heartbeat ВСЕГДА идёт ДО любых проверок памяти и логирования:
            # если главный поток застрял на локе logging/console, сторож обязан успеть
            # взвести _arm_hard_exit(78) и не повиснуть на throttled_log().
            age = time.monotonic() - _last_heartbeat_monotonic
            if age > WATCHDOG_STALE_SECONDS:
                try:
                    _arm_hard_exit(78, WATCHDOG_LOG_GRACE_SECONDS)
                except Exception:
                    _terminate_current_process_now(78)
                dump_error = None
                try:
                    _rotate_watchdog_dump_if_needed(WATCHDOG_DUMP_PATH)
                    with open(WATCHDOG_DUMP_PATH, "a", encoding="utf-8") as dump_file:
                        dump_file.write(f"\n=== {_runtime_brand_tag()} WATCHDOG EXIT ===\n")
                        dump_file.write(
                            f"utc={utc_now_text()} pid={os.getpid()} reason=event_loop_heartbeat_stale_{age:.1f}s\n"
                        )
                        faulthandler.dump_traceback(file=dump_file, all_threads=True)
                        dump_active_tasks(dump_file)
                        dump_file.write("=== END WATCHDOG EXIT ===\n")
                        dump_file.flush()
                except Exception as exc:
                    dump_error = f"{type(exc).__name__}: {exc}"
                _log_watchdog_exit(age, dump_error)
                os._exit(78)

            # Поддерживаем обратную совместимость: если _maintenance_thread не запущен
            # (например, при прямом вызове _watchdog_loop() в тестах), запускаем шаг здесь.
            if not (_maintenance_thread and _maintenance_thread.is_alive()):
                _run_watchdog_maintenance_step()
        except SystemExit:
            raise
        except Exception:
            # Исключение на итерации не имеет права убить поток сторожа.
            pass


def start_watchdog():
    global _watchdog_thread, _maintenance_thread, _watchdog_active
    if not _is_test_runner():
        disable_console_quick_edit()
    _watchdog_stop.clear()
    _watchdog_active = True
    write_heartbeat("watchdog_start")
    if not (_maintenance_thread and _maintenance_thread.is_alive()):
        _maintenance_thread = threading.Thread(
            target=_maintenance_loop,
            name=f"{_runtime_brand_tag().lower()}-maintenance",
            daemon=True,
        )
        _maintenance_thread.start()
    if not (_watchdog_thread and _watchdog_thread.is_alive()):
        _watchdog_thread = threading.Thread(
            target=_watchdog_loop,
            name=f"{_runtime_brand_tag().lower()}-watchdog",
            daemon=True,
        )
        _watchdog_thread.start()


def stop_watchdog():
    global _watchdog_active
    _watchdog_active = False
    _watchdog_stop.set()
    _disarm_c_watchdog()


atexit.register(stop_watchdog)


_ACTIVE_TASKS = set()
_ACTIVE_TASK_METADATA = {}  # task -> {"name": str, "created_at": float, "utc": str}
TASK_STALE_WARN_SECONDS = 900.0  # 15 минут для разовых фоновых задач

# Имена долгоживущих системных демонов, для которых долгое время жизни штатно
_DAEMON_TASK_NAMES = frozenset({
    "scheduler",
    "pm_ping_scheduler",
    "runtime_telemetry",
    "summary_watchdog",
    "health_watchdog",
    "media_recovery",
    "group_memory_daemon",
    "clinical_rescue_daemon",
    "wal_checkpoint_daemon",
    "heartbeat",
    "reaction_engine_worker",
    "media_analysis",
    "outbox_worker",
    "deferred_pm_worker",
})


def create_task(coro, name):
    task = asyncio.create_task(coro, name=name)
    now_mono = time.monotonic()
    _ACTIVE_TASKS.add(task)
    _ACTIVE_TASK_METADATA[task] = {
        "name": name,
        "created_at": now_mono,
        "utc": utc_now_text(),
    }

    def _cleanup_task(t):
        _ACTIVE_TASKS.discard(t)
        _ACTIVE_TASK_METADATA.pop(t, None)

    task.add_done_callback(_cleanup_task)
    task.add_done_callback(_log_task_result)
    return task


def get_active_tasks_report() -> list[dict]:
    """Возвращает структурированный отчет обо всех активных задачах для телеметрии и диагностики."""
    now_mono = time.monotonic()
    report = []
    for t, meta in list(_ACTIVE_TASK_METADATA.items()):
        age = now_mono - meta.get("created_at", now_mono)
        name = meta.get("name", t.get_name() if hasattr(t, "get_name") else "unknown")
        report.append({
            "name": name,
            "age_seconds": round(age, 1),
            "done": t.done() if hasattr(t, "done") else False,
            "cancelled": t.cancelled() if hasattr(t, "cancelled") else False,
            "is_daemon": any(d in name for d in _DAEMON_TASK_NAMES),
        })
    return sorted(report, key=lambda x: x["age_seconds"], reverse=True)


async def cancel_all_tasks(timeout: float = 3.0):
    """
    Отменяет и ожидает завершения всех активных фоновых задач при graceful shutdown.
    Гарантирует, что при остановке бота фоновые демоны корректно завершаются без race conditions.
    """
    tasks = [t for t in list(_ACTIVE_TASKS) if not t.done()]
    if not tasks:
        return
    for t in tasks:
        t.cancel()
    try:
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        pass


def _log_task_result(task):
    if task.cancelled():
        logging.getLogger(__name__).info("background task cancelled name=%s", task.get_name())
        return
    exc = task.exception()
    if exc is not None:
        logging.getLogger(__name__).exception(
            "background task crashed name=%s",
            task.get_name(),
            exc_info=(type(exc), exc, exc.__traceback__),
        )
        dump_runtime_state(f"background_task_crashed_{task.get_name()}")
