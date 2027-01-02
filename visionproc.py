import asyncio
import aiosqlite
import logging
import os
import cv2
import random
import shutil
import threading
from PIL import Image
from telethon import TelegramClient
import config
import gemini_client
import vision
from telethon.tl.types import MessageMediaWebPage
import sys

# Потоки в utf-8: в print ниже есть эмодзи, а cp1251-консоль Windows роняет на
# них сам print — инструмент умирал на первой строке, не сделав ничего. Та же
# идиома стоит в main.py; errors=replace гарантирует, что печать не бросит.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


# === НАСТРОЙКИ ===
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ARCHIVE_DB_PATH = (
    "endo_archive.db"
    if os.path.exists(os.path.join(_BASE_DIR, "endo_archive.db"))
    else "stomat_archive.db"
)
SESSION_NAME = "vision_session"
TEMP_DIR = "temp_media"
UPLOADED_DIR = "uploaded_media"

# === ИНИЦИАЛИЗАЦИЯ ===
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

if not os.path.exists(TEMP_DIR):
    os.makedirs(TEMP_DIR)
if not os.path.exists(UPLOADED_DIR):
    os.makedirs(UPLOADED_DIR)

# === ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ===

def extract_frame(video_path):
    """Вырезает первый кадр из видео с помощью OpenCV (безопасно к Unicode-путям)."""
    vid_cap = None
    try:
        vid_cap = cv2.VideoCapture(os.fspath(video_path))
        success, image = vid_cap.read()
        if success and image is not None:
            frame_path = video_path + ".jpg"
            ok_enc, enc_buf = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 85])
            if ok_enc:
                with open(frame_path, "wb") as out_f:
                    out_f.write(enc_buf.tobytes())
                return frame_path
    except Exception as e:
        logger.error(f"❌ Ошибка извлечения кадра (OpenCV): {e}")
    finally:
        if vid_cap is not None:
            vid_cap.release()
    return None

_PIL_MAX_PIXELS_LOCK = threading.Lock()


def resize_and_save_final(source_path, dest_dir, max_size=768):
    """Ресайзит изображение до max_size (с учетом EXIF, альфа-канала и 16-bit) и сохраняет как JPEG."""
    from media_tools import _pil_to_rgb_normalized
    img = None
    try:
        with _PIL_MAX_PIXELS_LOCK:
            prev_max = Image.MAX_IMAGE_PIXELS
            Image.MAX_IMAGE_PIXELS = 49_000_000
            try:
                with Image.open(source_path) as src:
                    src.load()
                    img = _pil_to_rgb_normalized(src)
            finally:
                Image.MAX_IMAGE_PIXELS = prev_max

        if max(img.size) > max_size:
            img.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)

        base_stem = os.path.splitext(os.path.basename(source_path))[0]
        final_path = os.path.join(dest_dir, f"{base_stem}.jpg")
        img.save(final_path, 'JPEG', quality=85, optimize=True)
        return final_path
    except Exception as e:
        logger.error(f"Ошибка ресайза для сохранения: {e}")
        # Если ресайз упал, просто копируем оригинал
        try:
            final_path = os.path.join(dest_dir, os.path.basename(source_path))
            shutil.copy(source_path, final_path)
            return final_path
        except Exception as copy_err:
            logger.error(f"Ошибка копирования файла: {copy_err}")
    finally:
        if img is not None:
            try:
                img.close()
            except Exception:
                pass
    return None


async def download_video_media(client, media, destination):
    with open(destination, 'wb') as f:
        async for chunk in client.iter_download(media, request_size=1024*1024, limit=50):
            f.write(chunk)
    return destination


# Функция process_with_groq удалена в пользу vision.describe_image. Вместе с ней
# ушли httpx и base64: свой HTTP-запрос и своя кодировка картинки были нужны
# только ей, теперь и то и другое живёт внутри vision.py. Заводить их здесь
# снова — значит завести второй путь в Vision, минующий ротацию ключей и
# кулдауны, то есть снимок врача молча останется без описания при первом лимите.

# === ОСНОВНАЯ ЛОГИКА ===

_TRANSIENT_VISION_REASONS = frozenset({
    "key_rate_limited",
    "all_keys_on_cooldown",
    "model_overloaded",
    "budget_exhausted",
    "request_failed",
    "empty_response",
    "truncated_response",
    "no_attempts_made",
})


def _is_image_readable(path: str) -> bool:
    """Проверяет, что локальный файл — валидное читаемое изображение (не повреждён)."""
    try:
        with _PIL_MAX_PIXELS_LOCK:
            prev_max = Image.MAX_IMAGE_PIXELS
            Image.MAX_IMAGE_PIXELS = 49_000_000
            try:
                with Image.open(path) as img:
                    img.verify()
                return True
            finally:
                Image.MAX_IMAGE_PIXELS = prev_max
    except Exception:
        return False


def _safe_remove(path: str | None) -> None:
    if not path or not os.path.exists(path):
        return
    try:
        os.remove(path)
    except OSError as rm_err:
        logger.warning("Не удалось удалить временный файл %s: %s", path, rm_err)


async def main():
    """Главный цикл обработки медиа из архива."""
    # СБРОС ФЛАГОВ: Даем второй шанс тем, кто был помечен как обработанный, но не имеет описания
    print("🔄 Проверка и сброс зависших задач...")
    async with aiosqlite.connect(ARCHIVE_DB_PATH) as db:
        await db.execute("PRAGMA busy_timeout = 30000")
        await db.execute('''
            UPDATE archive_messages 
            SET vision_processed = 0 
            WHERE media_type IN ('photo', 'video') 
            AND vision_processed = 1 
            AND (vision_description IS NULL OR vision_description = '')
        ''')
        await db.commit()

    client = TelegramClient(SESSION_NAME, config.API_ID, config.API_HASH)
    await client.start()

    print("👀 Vision-Комбайн (ЛОКАЛЬНЫЙ РЕЖИМ) запущен. Начинаю обработку медиа...")
    deferred_ids: set[int] = set()
    vision_timeout = max(60.0, float(vision.vision_cascade_budget_seconds()) + 15.0)

    try:
      while True:
        file_path = None
        final_img_path = None

        async with aiosqlite.connect(ARCHIVE_DB_PATH) as db:
            await db.execute("PRAGMA busy_timeout = 30000")
            # Берем строго те, что еще не обрабатывались (vision_processed = 0)
            if deferred_ids:
                placeholders = ",".join("?" for _ in deferred_ids)
                cursor = await db.execute(
                    f'''
                    SELECT msg_id, text, media_type FROM archive_messages 
                    WHERE media_type IN ('photo', 'video') AND vision_processed = 0
                    AND msg_id NOT IN ({placeholders})
                    ORDER BY msg_id ASC LIMIT 1
                    ''',
                    tuple(deferred_ids),
                )
            else:
                cursor = await db.execute('''
                    SELECT msg_id, text, media_type FROM archive_messages 
                    WHERE media_type IN ('photo', 'video') AND vision_processed = 0 
                    ORDER BY msg_id ASC LIMIT 1
                ''')
            row = await cursor.fetchone()

            if not row:
                print("✅ Все фото и видео из архива успешно обработаны!")
                break

            msg_id, text, m_type = row
            print(f"📸 Обработка MSG_{msg_id} ({m_type})...")

            # Ставим флаг processed = 1 заранее, но description останется NULL при ошибке
            await db.execute('UPDATE archive_messages SET vision_processed = 1 WHERE msg_id = ?', (msg_id,))
            await db.commit()

            try:
                # 1. Получаем объект сообщения с таймаутом
                msg = await asyncio.wait_for(client.get_messages(config.SOURCE_CHAT_ID, ids=msg_id), timeout=30)
                if not msg or not msg.media:
                    logger.warning(f"Медиа в MSG_{msg_id} не найдено.")
                    await db.execute('UPDATE archive_messages SET vision_description = "SKIP_EMPTY", vision_processed = 1 WHERE msg_id = ?', (msg_id,))
                    await db.commit()
                    continue

                if isinstance(msg.media, MessageMediaWebPage):
                    logger.info(f"MSG_{msg_id} это ссылка, а не файл. Пропускаю.")
                    await db.execute('UPDATE archive_messages SET vision_description = "SKIP_LINK", vision_processed = 1 WHERE msg_id = ?', (msg_id,))
                    await db.commit()
                    continue

                # 2. Скачиваем один раз (лимит 50 МБ для уверенного захвата метаданных видео)
                if m_type == 'video':
                    temp_video_path = os.path.join(TEMP_DIR, f"{msg_id}.mp4")
                    file_path = temp_video_path
                    await asyncio.wait_for(download_video_media(client, msg.media, temp_video_path), timeout=120)
                    if os.path.exists(file_path):
                        final_img_path = await asyncio.wait_for(
                            asyncio.to_thread(extract_frame, file_path),
                            timeout=60,
                        )

                elif m_type == 'photo':
                    file_path = await asyncio.wait_for(msg.download_media(file=os.path.join(TEMP_DIR, "")), timeout=60)
                    final_img_path = file_path

                # 3. Обрабатываем, если кадр получен
                if final_img_path and os.path.exists(final_img_path):

                    # ИСПОЛЬЗУЕМ vision.describe_image (с ротацией ключей, кулдаунами и wait_for)
                    description = await asyncio.wait_for(
                        vision.describe_image(final_img_path, caption=text),
                        timeout=vision_timeout,
                    )

                    if description:
                        # Сохранение в постоянную папку без блокировки event loop
                        saved_path = await asyncio.to_thread(resize_and_save_final, final_img_path, UPLOADED_DIR, 768)

                        if saved_path:
                            # Запись в БД (описание и путь)
                            await db.execute('''
                                UPDATE archive_messages 
                                SET vision_description = ?, media_remote_url = ?, vision_processed = 1 
                                WHERE msg_id = ?
                            ''', (str(description), saved_path, msg_id))
                            await db.commit()
                            print(f"   ∟ Готово: {description[:50]}... | Сохранено: {saved_path}")
                        else:
                            logger.error(f"Ошибка сохранения финального файла для MSG_{msg_id}.")
                    else:
                        last_fail = gemini_client.get_last_failure() or {}
                        fail_reason = str(last_fail.get("reason") or "")
                        is_transient = (
                            fail_reason in _TRANSIENT_VISION_REASONS
                            or _is_image_readable(final_img_path)
                        )
                        if is_transient:
                            # Транзиентный 429/503/таймаут: не ставим вечный SKIP_UNREADABLE — оставляем для повтора
                            deferred_ids.add(msg_id)
                            logger.warning(
                                "MSG_%s отложено для повтора (транзиентный сбой Vision: reason=%s)",
                                msg_id, fail_reason or "api_unavailable",
                            )
                            await db.execute(
                                'UPDATE archive_messages SET vision_processed = 0 WHERE msg_id = ?',
                                (msg_id,),
                            )
                            await db.commit()
                        else:
                            print(f"   ⚠️ Файл MSG_{msg_id} повреждён или не читается. Помечаю SKIP_UNREADABLE.")
                            await db.execute('''
                                UPDATE archive_messages 
                                SET vision_description = "SKIP_UNREADABLE", vision_processed = 1 
                                WHERE msg_id = ?
                            ''', (msg_id,))
                            await db.commit()
                else:
                    logger.warning(f"Не удалось извлечь изображение из MSG_{msg_id}")
                    # Помечаем как пропущенное с ошибкой, чтобы пойти дальше
                    await db.execute('''
                        UPDATE archive_messages 
                        SET vision_description = "SKIP_ERROR", vision_processed = 1 
                        WHERE msg_id = ?
                    ''', (msg_id,))
                    await db.commit()

            except asyncio.TimeoutError as te:
                deferred_ids.add(msg_id)
                logger.warning("⏳ Таймаут обработки MSG_%s (%s); отложено для повтора.", msg_id, te)
                await db.execute('UPDATE archive_messages SET vision_processed = 0 WHERE msg_id = ?', (msg_id,))
                await db.commit()
            except Exception as e:
                logger.error(f"❌ Ошибка MSG_{msg_id}: {e}")
                deferred_ids.add(msg_id)
                # Оставляем vision_processed = 0 для повтора, исключив бесконечный цикл через deferred_ids
                await db.execute('UPDATE archive_messages SET vision_processed = 0 WHERE msg_id = ?', (msg_id,))
                await db.commit()

            finally:
                # Очистка временных файлов с защитой от OSError
                _safe_remove(file_path)
                if final_img_path and final_img_path != file_path:
                    _safe_remove(final_img_path)

        # Пауза
        await asyncio.sleep(random.uniform(12, 15))
    finally:
        await client.disconnect()
    print("🏁 Работа Vision-Комбайна завершена.")

if __name__ == '__main__':
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n🛑 Процесс остановлен пользователем.")
