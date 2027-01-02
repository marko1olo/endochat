import asyncio
import base64
from collections import OrderedDict
import io
import json
import logging
import os
import re
import sys
import threading

logger = logging.getLogger(__name__)

# Каталог для временных файлов медиа — ОДИН на весь проект.
#
# Он жил в трёх местах разными способами: main.py читал переменную окружения,
# уборщик временных файлов и голосовой путь ходили по литералу "temp_media", и
# путь медиа в личных сообщениях (assistant.py) тоже по литералу. При заданной
# STOMCHAT_MEDIA_TEMP_DIR уборщик подметал пустой каталог, а файлы копились в
# настроенном — вечно, вместе с обрывками скачиваний.
#
# Место выбрано здесь, а не в main.py: media_tools импортируют и main, и
# assistant, а обратный импорт был бы круговым.
MEDIA_TEMP_DIR = os.getenv("STOMCHAT_MEDIA_TEMP_DIR", "temp_media")
PDF_MEDIA_CACHE_DIR = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "pdf_media_cache"))
MEDIA_DOWNLOAD_TIMEOUT_SECONDS = float(os.getenv("MEDIA_DOWNLOAD_TIMEOUT_SECONDS", "35.0"))


def cleanup_temp_files(*paths_or_prefixes) -> int:
    """
    Гарантированно удаляет временные файлы по абсолютным путям или префиксам в MEDIA_TEMP_DIR.
    Защищает от утечек диска при обрывах Telethon download_media по таймауту,
    когда файл на диске уже создан/частично записан, но путь вызывающему коду не вернулся.
    Безопасен к None, пустым строкам, отсутствующим файлам и исключениям файловой системы.
    """
    removed = 0
    if not paths_or_prefixes:
        return 0

    cleaned_paths = set()
    prefixes = set()

    def _add_target(item):
        if not item:
            return
        if isinstance(item, (list, tuple, set)):
            for sub in item:
                _add_target(sub)
            return
        s = str(item).strip()
        if not s:
            return
        if os.path.isabs(s) or ("\\" in s) or ("/" in s):
            cleaned_paths.add(s)
            base = os.path.basename(s)
            if base:
                prefixes.add(base)
        else:
            prefixes.add(s)

    for arg in paths_or_prefixes:
        _add_target(arg)

    # 1. Прямое удаление известных путей файлов
    for p in cleaned_paths:
        try:
            if os.path.isfile(p):
                os.remove(p)
                removed += 1
        except OSError as exc:
            logger.debug("cleanup_temp_files direct remove error %s: %s", p, exc)

    # 2. Сканирование префиксов в MEDIA_TEMP_DIR с границей разделителя (чтобы "photo_1" не удалял "photo_10.jpg")
    def _matches_temp_prefix(fname: str, prefix: str) -> bool:
        if fname == prefix:
            return True
        if not fname.startswith(prefix):
            return False
        if prefix.endswith((".", "_", "-")):
            return True
        return fname[len(prefix)] in (".", "_", "-", " ", "(")

    if prefixes and os.path.isdir(MEDIA_TEMP_DIR):
        try:
            for fname in os.listdir(MEDIA_TEMP_DIR):
                for prefix in prefixes:
                    if _matches_temp_prefix(fname, prefix):
                        full_p = os.path.join(MEDIA_TEMP_DIR, fname)
                        try:
                            if os.path.isfile(full_p):
                                os.remove(full_p)
                                removed += 1
                        except OSError as exc:
                            logger.debug("cleanup_temp_files prefix remove error %s: %s", full_p, exc)
                        break
        except Exception as dir_exc:
            logger.warning("cleanup_temp_files listdir error: %s", dir_exc)

    return removed


def _json_exit(payload, code=0):
    sys.stdout.buffer.write(json.dumps(payload, ensure_ascii=False).encode("utf-8", errors="replace"))
    sys.stdout.buffer.flush()
    raise SystemExit(code)


def _register_heif_if_available():
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except Exception:
        pass


def _pil_to_rgb_normalized(source):
    """Нормализует EXIF-ориентацию, 16-bit рентген (I;16/I/F) и альфа-канал (белый фон) в RGB."""
    from PIL import Image, ImageOps
    import numpy as np

    transposed = None
    try:
        transposed = ImageOps.exif_transpose(source)
    except Exception:
        transposed = source

    cur = transposed if transposed is not None else source
    downscaled = None
    try:
        if cur.mode.startswith("I") or cur.mode == "F":
            if max(cur.size) > 1280:
                sc = 1280.0 / max(cur.size)
                new_size = (max(1, int(round(cur.size[0] * sc))), max(1, int(round(cur.size[1] * sc))))
                downscaled = cur.resize(new_size, Image.Resampling.BILINEAR)
                work = downscaled
            else:
                work = cur
            arr = np.asarray(work, dtype=np.float32)
            min_v, max_v = float(np.min(arr)), float(np.max(arr))
            if max_v > min_v:
                norm = ((arr - min_v) * (255.0 / (max_v - min_v))).clip(0, 255).astype(np.uint8)
            else:
                norm = np.zeros(arr.shape, dtype=np.uint8)
            gray = Image.fromarray(norm, mode="L")
            try:
                return gray.convert("RGB")
            finally:
                gray.close()

        if cur.mode in ("RGBA", "LA", "PA") or (cur.mode == "P" and "transparency" in cur.info):
            rgba = cur.convert("RGBA")
            try:
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[3])
                return bg
            finally:
                rgba.close()

        if cur.mode != "RGB":
            return cur.convert("RGB")
        return cur.copy()
    finally:
        if downscaled is not None:
            try:
                downscaled.close()
            except Exception:
                pass
        if transposed is not None and transposed is not source:
            try:
                transposed.close()
            except Exception:
                pass


def _prepare_image_sync(file_path):
    from PIL import Image

    img = None
    try:
        _register_heif_if_available()
        Image.MAX_IMAGE_PIXELS = 24_000_000
        if not file_path or not os.path.exists(file_path) or os.path.getsize(file_path) <= 0:
            return None, "Пустой файл"

        try:
            with Image.open(file_path) as source:
                source.load()
                img = _pil_to_rgb_normalized(source)
        except Exception as exc:
            return None, f"Невалидный файл изображения: {exc}"

        max_size = 1280
        if max(img.size) > max_size:
            img.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)

        with io.BytesIO() as buffer:
            img.save(buffer, format="JPEG", quality=85, optimize=True)
            return buffer.getvalue(), None
    except Exception as exc:
        return None, f"Ошибка CPU обработки: {exc}"
    finally:
        if img is not None:
            try:
                img.close()
            except Exception as exc:
                logger.debug("img.close() exception: %s", exc)


def _extract_frame_sync(video_path: str):
    """
    Адаптивно извлекает 4 ключевых кадра (15%, 40%, 65%, 85%) из видео и собирает
    информативный коллаж 2x2 с временными метками для мультимодального анализа Gemini Vision.
    Игнорирует темные/пустые начальные кадры (заставки, отсутствие подсветки микроскопа).
    Потоково декодирует кадры через OpenCV без загрузки видеофайла в RAM.
    """
    import cv2
    import numpy as np

    if not video_path:
        return None, "Файл видео отсутствует или пуст"

    vid_cap = None
    frame_path = video_path + ".jpg"
    try:
        vid_cap = cv2.VideoCapture(os.fspath(video_path))
        if not vid_cap.isOpened():
            return None, "Не удалось открыть видеофайл через OpenCV"

        total_frames = int(vid_cap.get(cv2.CAP_PROP_FRAME_COUNT))
        fps = float(vid_cap.get(cv2.CAP_PROP_FPS) or 0.0)
        if fps <= 0.0 or np.isnan(fps):
            fps = 25.0

        pct_list = [0.15, 0.40, 0.65, 0.85]
        extracted_frames = []
        frame_labels = []

        if total_frames >= 4:
            target_indices = [int(total_frames * p) for p in pct_list]
        elif total_frames > 1:
            target_indices = list(range(total_frames))
        else:
            target_indices = [0]

        for target_idx in target_indices:
            f_idx = max(0, min(target_idx, total_frames - 1 if total_frames > 0 else 0))
            vid_cap.set(cv2.CAP_PROP_POS_FRAMES, f_idx)
            success, frame = vid_cap.read()

            if success and frame is not None:
                # Проверка на темные/неинформативные кадры (заставки, темное поле микроскопа)
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                lum = float(cv2.mean(gray)[0])
                std = float(cv2.meanStdDev(gray)[1][0][0])
                if (lum < 12.0 or std < 5.0) and total_frames > 4:
                    step = max(1, int(fps * 0.5))
                    probe_deltas = [step, step * 2, step * 3]
                    if target_idx > total_frames * 0.7:
                        probe_deltas = [-step, -step * 2, -step * 3]
                    for d in probe_deltas:
                        cand_idx = f_idx + d
                        if 0 <= cand_idx < total_frames:
                            vid_cap.set(cv2.CAP_PROP_POS_FRAMES, cand_idx)
                            s, p_frame = vid_cap.read()
                            if s and p_frame is not None:
                                p_gray = cv2.cvtColor(p_frame, cv2.COLOR_BGR2GRAY)
                                if float(cv2.mean(p_gray)[0]) >= 12.0 and float(cv2.meanStdDev(p_gray)[1][0][0]) >= 5.0:
                                    frame = p_frame
                                    f_idx = cand_idx
                                    break

            if success and frame is not None:
                sec = f_idx / fps if fps > 0 else 0.0
                pct = (f_idx / total_frames * 100) if total_frames > 0 else 0.0
                extracted_frames.append(frame)
                frame_labels.append(f"#{len(extracted_frames)} T={sec:.1f}s ({pct:.0f}%)")

        # Если ни один кадр не извлечен по таймлайну, аварийная попытка первого кадра
        if not extracted_frames:
            vid_cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
            success, frame = vid_cap.read()
            if success and frame is not None:
                extracted_frames.append(frame)
                frame_labels.append("#1 0.0s")
            else:
                return None, "Не удалось прочитать ни одного кадра из видео"

        # Одиночный кадр
        if len(extracted_frames) == 1:
            frame = extracted_frames[0]
            h, w = frame.shape[:2]
            if max(h, w) > 1200:
                scale = 1200.0 / max(h, w)
                frame = cv2.resize(frame, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
            ok_enc, enc_buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
            if not ok_enc:
                return None, "Не удалось сохранить кадр"
            with open(frame_path, "wb") as out_f:
                out_f.write(enc_buf.tobytes())
            return frame_path, None

        # Нормализация ячеек коллажа (целевая ширина ячейки 540px) с сохранением пропорций (letterbox/pillarbox)
        f0_h, f0_w = extracted_frames[0].shape[:2]
        cell_w = 540
        cell_h = int(cell_w * (f0_h / f0_w)) if f0_w > 0 else 360
        cell_h = max(270, min(cell_h, 540))

        def _fit_cell_preserve_aspect(frame_in, tw_box, th_box):
            fh, fw = frame_in.shape[:2]
            if fw <= 0 or fh <= 0:
                return np.zeros((th_box, tw_box, 3), dtype=np.uint8)
            sc = min(tw_box / fw, th_box / fh)
            nw = max(1, min(tw_box, int(round(fw * sc))))
            nh = max(1, min(th_box, int(round(fh * sc))))
            interp = cv2.INTER_AREA if sc < 1.0 else cv2.INTER_LINEAR
            resized = cv2.resize(frame_in, (nw, nh), interpolation=interp)
            if nw == tw_box and nh == th_box:
                return resized
            canvas = np.zeros((th_box, tw_box, 3), dtype=np.uint8)
            y0 = (th_box - nh) // 2
            x0 = (tw_box - nw) // 2
            canvas[y0:y0 + nh, x0:x0 + nw] = resized
            return canvas

        processed_cells = []
        for f, label in zip(extracted_frames, frame_labels):
            cell = _fit_cell_preserve_aspect(f, cell_w, cell_h)
            overlay = cell.copy()
            (tw, _th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.50, 1)
            badge_w = min(cell_w - 8, max(175, tw + 20))
            cv2.rectangle(overlay, (4, 4), (badge_w, 30), (20, 20, 20), -1)
            cv2.addWeighted(overlay, 0.7, cell, 0.3, 0, cell)
            cv2.putText(cell, label, (10, 23), cv2.FONT_HERSHEY_SIMPLEX, 0.50, (255, 255, 255), 1, cv2.LINE_AA)
            processed_cells.append(cell)

        # Сборка сетки
        if len(processed_cells) == 4:
            row1 = np.hstack([processed_cells[0], processed_cells[1]])
            row2 = np.hstack([processed_cells[2], processed_cells[3]])
            collage = np.vstack([row1, row2])
        elif len(processed_cells) == 2:
            collage = np.hstack([processed_cells[0], processed_cells[1]])
        elif len(processed_cells) == 3:
            blank_cell = np.zeros_like(processed_cells[0])
            row1 = np.hstack([processed_cells[0], processed_cells[1]])
            row2 = np.hstack([processed_cells[2], blank_cell])
            collage = np.vstack([row1, row2])
        else:
            collage = np.hstack(processed_cells)

        ok_enc, enc_buf = cv2.imencode(".jpg", collage, [cv2.IMWRITE_JPEG_QUALITY, 80])
        if not ok_enc:
            return None, "Не удалось сохранить коллаж кадров"
        with open(frame_path, "wb") as out_f:
            out_f.write(enc_buf.tobytes())
        return frame_path, None

    except Exception as exc:
        if os.path.exists(frame_path):
            try:
                os.remove(frame_path)
            except OSError:
                pass
        return None, f"Ошибка извлечения кадров: {exc}"
    finally:
        if vid_cap is not None:
            vid_cap.release()


# Сколько stderr ребёнка держать под рукой. Столько же, сколько буферизует сам
# StreamReader по умолчанию: меньше — и мы потеряли бы то, что здоровый ребёнок
# успел сказать до backpressure, больше — незачем. Главное, что теперь это
# ПОТОЛОК: раньше communicate() копил весь stderr без границы.
_STDERR_KEEP_BYTES = 65536
# Сколько последних строк stderr уходит в журнал. Трассировка Python на три кадра
# — восемь строк (заголовок, 3x2, строка исключения); двенадцать берут её целиком
# плюс предупреждение cv2/PIL над ней. Весь stderr в журнал не влезет: ffmpeg
# сыплет прогрессом, и он вытеснит из кольца сам себя, а не причину отказа.
_STDERR_TAIL_LINES = 12
# Отсрочка на «дожать хвост и похоронить ребёнка» ПОСЛЕ kill(). Ограничена
# бюджетом самого вызова (см. _settle_after_kill), чтобы не вылезти за дедлайн
# вызывающего: у извлечения кадра внешнего потолка нет вообще.
_KILL_REAP_GRACE_SECONDS = 2.0


async def _drain_stderr(stream, sink):
    """Тянет stderr ребёнка ПО ХОДУ дела, оставляя в sink последние байты.

    Смысл в том, что sink живёт СНАРУЖИ этой корутины: отмена по таймауту
    уносит корутину, а собранный хвост остаётся. Иначе объяснение зависшего
    разбора снимка теряется целиком — замерено, было 0 байт из 6 строк.

    Читаем кусками, а не readline(): ffmpeg отбивает прогресс через \\r без
    перевода строки, и readline() на такой строке падает ValueError по лимиту.
    """
    while True:
        try:
            chunk = await stream.read(4096)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Труба порвалась. То, что уже в sink, ценнее исключения.
            return
        if not chunk:
            return
        sink += chunk
        if len(sink) > _STDERR_KEEP_BYTES:
            del sink[:-_STDERR_KEEP_BYTES]


def _kill_quietly(proc):
    """Убить ребёнка, не дав самому kill() отобрать у нас запись в журнале.

    kill() уже мёртвого ребёнка поднимает ProcessLookupError. Гонка узкая (мы
    попали в таймаут ровно в момент выхода), но исключение отсюда улетело бы
    вызывающему вместо строки «timeout ... stderr=...» — то есть съело бы ровно
    ту диагностику, ради которой всё это и делается.
    """
    try:
        proc.kill()
    except ProcessLookupError:
        pass
    except Exception as exc:
        logger.warning("не удалось убить ребёнка pid=%s: %s", proc.pid, exc)


async def _settle_after_kill(proc, drain, timeout):
    """Дожать хвост stderr и дождаться убитого ребёнка — но не бесконечно.

    Прежде здесь стоял второй `await proc.communicate()` без потолка. Он висел
    НАВСЕГДА, если убитый ребёнок оставил внука с той же трубой: EOF приходит,
    когда трубу отпустит последний держатель, а kill() бьёт только ребёнка.
    Замерено: вызов не вернулся за 12 с при таймауте инструмента 1 с, и в
    журнале не было ни строки. Воркер медиа один — вставал весь разбор снимков
    до перезапуска бота, молча.

    Отсрочка вложена в бюджет вызова: min(2 с, timeout). Ждать больше нечего —
    хвост stderr уже собран дренажом, здесь мы лишь добираем последний вздох.
    """
    grace = min(_KILL_REAP_GRACE_SECONDS, max(0.1, timeout))
    # Ожидания создаём ПООЧЕРЁДНО, а не готовым кортежем. Кортеж вычисляется
    # целиком заранее, и внешняя отмена на первом ожидании уносила нас из цикла
    # с так и не запущенным proc.wait(): интерпретатор ругался «coroutine
    # Process.wait was never awaited», а убитый ребёнок оставался непожатым — на
    # этой машине непожатые процессы измеримо живут часами и едят ядра.
    for make_waitable in (lambda: asyncio.shield(drain), proc.wait):
        try:
            await asyncio.wait_for(make_waitable(), timeout=grace)
        except Exception as exc:
            logger.debug("reap_wait grace exception on proc %s: %s", getattr(proc, 'pid', None), exc)
    if proc.returncode is None:
        # Ребёнок пережил kill() — это утёкший процесс, а на этой машине
        # утёкшие процессы измеримо съедают ядра часами. Пусть будет в журнале.
        logger.warning("ребёнок пережил kill() pid=%s, отпущен как утёкший", proc.pid)


def _tail_lines(raw, lines=_STDERR_TAIL_LINES):
    """Последние `lines` непустых строк stderr, склеенных в ОДНУ запись журнала.

    Многострочная запись в журнале не ищется потом ни одним rg по времени, а
    искать её будут именно так — «что бот сказал про этот снимок».
    """
    text = bytes(raw or b"").decode("utf-8", errors="replace")
    parts = [p.strip() for p in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    return " | ".join([p for p in parts if p][-lines:])[-1200:]


async def _run_tool(action, file_path, timeout):
    try:
        import runtime_guard
        sem = runtime_guard.get_subprocess_semaphore()
        if not runtime_guard.enforce_memory_headroom():
            logger.warning("media_tools: подпроцесс action=%s отклонён из-за критического давления RAM", action)
            return None, f"{action} rejected: critical host memory pressure"
    except Exception:
        sem = None

    if sem:
        async with sem:
            return await _run_tool_guarded(action, file_path, timeout)
    return await _run_tool_guarded(action, file_path, timeout)


async def _run_tool_guarded(action, file_path, timeout):
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        os.path.abspath(__file__),
        action,
        os.fspath(file_path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    # stderr тянем ОТДЕЛЬНОЙ задачей в кольцо снаружи, а не через communicate().
    # communicate() отдаёт собранное только по EOF: у зависшего ребёнка EOF не
    # наступает, wait_for отменяет чтение, и всё вычитанное выбрасывается
    # (StreamReader.read(-1) копит куски в локальном списке). Замерено: ребёнок
    # написал и сбросил 6 строк, в журнал попало stderr=''. То есть ровно в том
    # случае, который и надо диагностировать, причина отказа терялась целиком.
    err_tail = bytearray()
    drain = asyncio.ensure_future(_drain_stderr(proc.stderr, err_tail))
    # Всё, что ребёнок сказал в stderr, до этой правки выбрасывалось на трёх из
    # четырёх путей отказа, и ни один путь не писал в журнал сам — строка отказа
    # только возвращалась вызывающему, а тот её местами теряет. Итог: на весь
    # bot.log ни одной записи про prepare-image или extract-frame, то есть провал
    # разбора снимка врача был полностью невидим. Логируем ЗДЕСЬ, чтобы потеря
    # не зависела от дисциплины вызывающего. Поток управления при этом не
    # меняется: наблюдаемость не имеет права менять поведение.
    def _tail(raw):
        return (raw or b"").decode("utf-8", errors="replace").strip()[-400:]

    async def _read_child():
        # То же, что делал communicate(): stdout и stderr читаются
        # ОДНОВРЕМЕННО, иначе ребёнок упёрся бы в полную трубу и встал.
        out = await proc.stdout.read()
        await asyncio.shield(drain)
        await proc.wait()
        return out

    try:
        try:
            stdout = await asyncio.wait_for(_read_child(), timeout=timeout)
        except asyncio.TimeoutError:
            _kill_quietly(proc)
            try:
                await _settle_after_kill(proc, drain, timeout)
            finally:
                # Запись уходит ДАЖЕ если отсрочку унесла внешняя отмена: её
                # `except Exception` внутри не ловит, CancelledError — не
                # Exception. Без этого finally замерено 0 строк в журнале, то
                # есть снимок врача пропадал совсем без следа — а отмена сюда
                # долетает на каждой остановке бота и на альбоме, где внешний
                # потолок разбора кончается раньше подготовки пятого снимка.
                logger.warning("%s timeout после %s с pid=%s path=%s stderr=%r",
                               action, timeout, proc.pid, file_path, _tail_lines(err_tail))
            return None, f"{action} timeout"
        except asyncio.CancelledError:
            _kill_quietly(proc)
            # Пишем ДО уборки: хвост stderr уже собран дренажом, а любое ожидание
            # на пути отмены может не вернуться — тогда отменённый разбор снимка
            # снова стал бы неотличим от несуществующего.
            logger.warning("%s cancelled pid=%s path=%s stderr=%r",
                           action, proc.pid, file_path, _tail_lines(err_tail))
            raise
        # Дальше по коду stderr читается как байты — отдаём ему хвост из кольца.
        stderr = bytes(err_tail)
        return _parse_child_output(action, file_path, proc, stdout, stderr, _tail)
    finally:
        # Дренаж — задача, а не корутина: без отмены он остался бы висеть на
        # мёртвой трубе и всплыл бы «Task was destroyed but it is pending».
        if not drain.done():
            drain.cancel()


def _parse_child_output(action, file_path, proc, stdout, stderr, _tail):
    if proc.returncode != 0 and not stdout:
        err_text = stderr.decode("utf-8", errors="replace").strip()
        logger.warning("%s код=%s path=%s stderr=%r",
                       action, proc.returncode, file_path, _tail(stderr))
        return None, err_text or f"{action} failed with code {proc.returncode}"

    if proc.returncode != 0:
        # Вышел с ошибкой, но что-то написал в stdout: разбираем дальше, как
        # раньше, однако жалобу ребёнка больше не теряем.
        logger.warning("%s код=%s, но вывод есть path=%s stderr=%r",
                       action, proc.returncode, file_path, _tail(stderr))

    try:
        payload = json.loads(stdout.decode("utf-8"))
    except json.JSONDecodeError as exc:
        logger.warning("%s нечитаемый вывод path=%s: %s stdout=%r stderr=%r",
                       action, file_path, exc, _tail(stdout), _tail(stderr))
        return None, f"{action} invalid output: {exc}"

    if not payload.get("ok"):
        logger.warning("%s отказался path=%s reason=%s stderr=%r", action, file_path,
                       payload.get("error") or payload.get("reason"), _tail(stderr))
        return None, payload.get("error") or f"{action} failed"
    if stderr:
        # Успех с жалобами: предупреждения cv2/PIL про битый файл видеть полезно.
        logger.info("%s ok, но ребёнок жаловался path=%s stderr=%r",
                    action, file_path, _tail(stderr))
    return payload, None


async def prepare_image_for_analysis(file_path, timeout):
    payload, error = await _run_tool("prepare-image", file_path, timeout)
    if error:
        return None, error
    try:
        return base64.b64decode(payload["data_b64"]), None
    except Exception as exc:
        return None, f"prepare-image decode failed: {exc}"


async def extract_first_frame_async(video_path, timeout):
    """
    Первый кадр видео или None.

    Причина отказа ПИШЕТСЯ В ЖУРНАЛ, а не возвращается: вызывающий
    (main.py, ветка подготовки медиа) ожидает один путь и молча пропускает
    видео, если пришло None. До этого не логировалось ничего, и отличить
    битый файл от таймаута, от отсутствующего cv2 было нельзя вообще — при
    этом соседняя prepare_image_for_analysis причину как раз возвращает.
    Контракт не меняем: подпись используется в чужом файле.
    """
    payload, error = await _run_tool("extract-frame", video_path, timeout)
    if error:
        logger.warning("extract-frame failed path=%s: %s", video_path, error)
        return None
    frame_path = payload.get("path")
    if not frame_path:
        # Ребёнок отчитался успехом, но пути не дал: молча вернуть None здесь
        # означало бы потерять видео без единого следа.
        logger.warning("extract-frame returned ok without path path=%s payload=%s",
                       video_path, payload)
        return None
    return frame_path


def image_document(message):
    """
    Снимок, присланный ДОКУМЕНТОМ, а не фотографией. Возвращает документ или None.

    Рентген, КТ и внутриротовые снимки шлют именно так — чтобы Telegram не
    пережал изображение. Для клинического чата это не редкий случай, а норма.
    Учитывались только photo/video, поэтому такой снимок не доходил ни до
    анализа, ни до базы: has_media=False, описания нет, и от разбора случая в
    дайджесте оставалась пустая строка.

    Стикеры отсекаются отдельно: статический стикер Telegram — это документ с
    mime image/webp, и без этой проверки каждый стикер уезжал бы в vision.
    """
    if getattr(message, "sticker", None) is not None:
        return None
    document = getattr(message, "document", None)
    if document is None:
        return None
    mime = (getattr(document, "mime_type", "") or "").lower()
    if not mime.startswith("image/") or mime == "image/svg+xml" or "svg" in mime:
        return None
    return document


def audio_document(message):
    """
    Аудиозапись или голосовое, присланное как ДОКУМЕНТ (Document), а не аудиозаметка.
    Возвращает документ или None.
    Охватывает .ogg, .mp3, .m4a, .wav, .aac, .flac, .webm, .opus, .oga.
    """
    if getattr(message, "sticker", None) is not None:
        return None
    document = getattr(message, "document", None)
    if document is None:
        return None
    mime = (getattr(document, "mime_type", "") or "").lower()
    if mime.startswith("audio/"):
        return document
    file_name = getattr(document, "file_name", "") or ""
    if not file_name:
        for attr in getattr(document, "attributes", []):
            attr_name = getattr(attr, "file_name", None)
            if attr_name:
                file_name = attr_name
                break
    ext = os.path.splitext(file_name)[1].lower()
    if ext in {".ogg", ".mp3", ".m4a", ".wav", ".aac", ".flac", ".webm", ".opus", ".oga"}:
        return document
    return None


_IMAGE_BASE64_CACHE_MAX_ITEMS = 32
_IMAGE_BASE64_CACHE_MAX_BYTES = 24 * 1024 * 1024
_IMAGE_CACHE_LOCK = threading.Lock()
_IMAGE_BASE64_CACHE: OrderedDict[int, str] = OrderedDict()
_IMAGE_BASE64_CACHE_BYTES = 0


def _recompute_image_cache_bytes_unlocked() -> int:
    global _IMAGE_BASE64_CACHE_BYTES
    _IMAGE_BASE64_CACHE_BYTES = sum(len(v) for v in _IMAGE_BASE64_CACHE.values())
    return _IMAGE_BASE64_CACHE_BYTES


def cache_image_data_url(msg_id: int, data_url: str):
    """Кэширует data:image/jpeg;base64,... URL по msg_id в byte-bounded LRU (<=24 МБ, <=32 элементов)."""
    global _IMAGE_BASE64_CACHE_BYTES
    if not msg_id or not data_url:
        return
    entry_bytes = len(data_url)
    if entry_bytes > _IMAGE_BASE64_CACHE_MAX_BYTES:
        return
    with _IMAGE_CACHE_LOCK:
        old = _IMAGE_BASE64_CACHE.pop(msg_id, None)
        if old is not None:
            _IMAGE_BASE64_CACHE_BYTES = max(0, _IMAGE_BASE64_CACHE_BYTES - len(old))
        _IMAGE_BASE64_CACHE[msg_id] = data_url
        _IMAGE_BASE64_CACHE_BYTES += entry_bytes
        if len(_IMAGE_BASE64_CACHE) == 1:
            _IMAGE_BASE64_CACHE_BYTES = entry_bytes
        elif _IMAGE_BASE64_CACHE_BYTES > _IMAGE_BASE64_CACHE_MAX_BYTES:
            _recompute_image_cache_bytes_unlocked()
        while _IMAGE_BASE64_CACHE and (
            len(_IMAGE_BASE64_CACHE) > _IMAGE_BASE64_CACHE_MAX_ITEMS
            or _IMAGE_BASE64_CACHE_BYTES > _IMAGE_BASE64_CACHE_MAX_BYTES
        ):
            _, evicted = _IMAGE_BASE64_CACHE.popitem(last=False)
            _IMAGE_BASE64_CACHE_BYTES = max(0, _IMAGE_BASE64_CACHE_BYTES - len(evicted))


def get_cached_image_data_url(msg_id: int) -> str | None:
    """Возвращает кэшированный data URL с LRU-обновлением или None."""
    with _IMAGE_CACHE_LOCK:
        val = _IMAGE_BASE64_CACHE.get(msg_id)
        if val is not None:
            _IMAGE_BASE64_CACHE.move_to_end(msg_id)
        return val


def prepare_image_bytes_sync(raw_bytes: bytes, max_dim: int = 1200, quality: int = 80) -> str | None:
    """Пережимает байты изображения в памяти в четкий JPEG до 1200px с сохранением апикальных деталей."""
    if not raw_bytes:
        return None
    from PIL import Image
    img = None
    try:
        _register_heif_if_available()
        Image.MAX_IMAGE_PIXELS = 24_000_000
        with Image.open(io.BytesIO(raw_bytes)) as source:
            source.load()
            img = _pil_to_rgb_normalized(source)
        if max(img.size) > max_dim:
            img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
        with io.BytesIO() as buffer:
            img.save(buffer, format="JPEG", quality=quality, optimize=True)
            jpeg_bytes = buffer.getvalue()
        return f"data:image/jpeg;base64,{base64.b64encode(jpeg_bytes).decode('ascii')}"
    except Exception as exc:
        logger.warning("prepare_image_bytes_sync error: %s", exc)
        return None
    finally:
        if img is not None:
            try:
                img.close()
            except Exception:
                pass


async def extract_multimodal_images_async(client, chat_id, message_ids: list[int], max_images: int = 16) -> list[str]:
    """
    Параллельно извлекает data:image/jpeg;base64,... URL для списка ID сообщений.
    Сначала проверяет память-кэш _IMAGE_BASE64_CACHE.
    Если нет в кэше — подтягивает через Telethon get_messages + download_media(file=bytes)
    и пережимает в память (до 1200px, quality=80) для нативной передачи в Gemini.
    """
    if not message_ids:
        return []

    unique_ids = []
    seen = set()
    for mid in message_ids:
        if mid and mid not in seen:
            seen.add(mid)
            unique_ids.append(mid)

    results = {}
    missing_ids = []
    for mid in unique_ids[:max_images]:
        cached = get_cached_image_data_url(mid)
        if cached:
            results[mid] = cached
        else:
            missing_ids.append(mid)

    if not missing_ids or not client or not chat_id:
        return [results[mid] for mid in unique_ids if mid in results]

    try:
        msgs = await client.get_messages(chat_id, ids=missing_ids)
        if not isinstance(msgs, list):
            msgs = [msgs] if msgs else []
    except Exception as fetch_err:
        logger.warning("extract_multimodal_images_async get_messages error: %s", fetch_err)
        return [results[mid] for mid in unique_ids if mid in results]

    sem = asyncio.Semaphore(1)

    img_max_dim = 960 if len(unique_ids) > 4 else 1200
    img_quality = 75 if len(unique_ids) > 4 else 80

    async def _fetch_one(m):
        if not m:
            return
        if not (getattr(m, "photo", None) or image_document(m) is not None):
            return
        async with sem:
            try:
                raw_bytes = await asyncio.wait_for(
                    client.download_media(m, file=bytes),
                    timeout=MEDIA_DOWNLOAD_TIMEOUT_SECONDS
                )
                if raw_bytes and isinstance(raw_bytes, (bytes, bytearray)):
                    data_url = await asyncio.to_thread(prepare_image_bytes_sync, raw_bytes, img_max_dim, img_quality)
                    if data_url:
                        cache_image_data_url(m.id, data_url)
                        results[m.id] = data_url
            except Exception as dl_err:
                logger.warning("extract_multimodal_images_async download error for msg %s: %s", getattr(m, "id", None), dl_err)

    tasks = [_fetch_one(m) for m in msgs if m]
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)

    ordered = [results[mid] for mid in unique_ids if mid in results][:max_images]
    capped = []
    total_chars = 0
    for u in ordered:
        if total_chars + len(u) > 4_800_000 and capped:
            break
        capped.append(u)
        total_chars += len(u)
    return capped


def clinical_media_kind(message):
    """
    Что из сообщения имеет смысл вести в разбор: "photo", "video" или None.

    Правило одно на все три места пути (живой обработчик, догоняющая
    синхронизация, постановка в очередь): раньше каждое решало само через
    `message.photo or message.video`, и это пускало в ПЛАТНЫЙ Vision то, что
    клиническим снимком не является.

    Почему так выходило — свойства telethon шире, чем кажутся:
      * Message.photo при отсутствии MessageMediaPhoto лезет в
        web_preview.photo, то есть КАРТИНКА ПРЕВЬЮ любой ссылки становилась
        «снимком коллеги»;
      * Message.video — это «документ с DocumentAttributeVideo», под которое
        подходят и гифка (DocumentAttributeAnimated), и кружок-видеозаметка
        (round_message), и видеостикер (DocumentAttributeSticker).

    Замер разведки на подставных сообщениях: превью ссылки, гифка,
    видеозаметка и видеостикер — все четыре принимались как медиа для разбора,
    скачивались, для видео извлекался кадр, и всё уезжало в Vision.

    Рентген и КТ присылают ДОКУМЕНТОМ с mime image/*, и этот путь обязан
    остаться рабочим: он и есть норма для клинического чата (см.
    image_document). Поэтому отсев построен на типе медиа и атрибутах
    документа, а не на mime.
    """
    if message is None:
        return None
    # Стикеры, кружки и гифки — не клинический материал ни в каком случае.
    # Видеостикер попадает и под sticker, и под video, поэтому проверяем раньше.
    for junk in ("sticker", "video_note", "gif"):
        if getattr(message, junk, None) is not None:
            return None

    # Превью ссылки: photo есть, но принадлежит веб-странице, а не сообщению.
    if getattr(message, "web_preview", None) is not None:
        return None

    if getattr(message, "photo", None) is not None:
        return "photo"
    if image_document(message) is not None:
        return "photo"
    if getattr(message, "video", None) is not None:
        return "video"
    return None


def _is_safe_public_http_url(url: str) -> bool:
    if not url or not isinstance(url, str):
        return False
    try:
        import web_lookup as _wl
        if not _wl._is_valid_http_url(url):
            return False
        host = _wl._host_of(url)
        return bool(host) and not _wl._is_ssrf_host(host)
    except Exception as exc:
        logger.warning("SSRF check failed for media URL %s: %s", str(url)[:60], exc)
        return False


def _safe_http_request_no_ssrf(method: str, url: str, headers=None, timeout=5, stream: bool = False, max_redirects: int = 5):
    """Выполняет HTTP-запрос с ручной проверкой каждого redirect Location против SSRF."""
    import requests
    from urllib.parse import urljoin

    cur_url = str(url or "").strip()
    if not _is_safe_public_http_url(cur_url):
        return None, cur_url
    for _ in range(max_redirects + 1):
        resp = requests.request(
            method,
            cur_url,
            headers=headers,
            timeout=timeout,
            stream=stream,
            allow_redirects=False,
        )
        if resp.status_code in (301, 302, 303, 307, 308):
            loc = resp.headers.get("Location")
            try:
                resp.close()
            except Exception:
                pass
            if not loc:
                return None, cur_url
            next_url = urljoin(cur_url, loc.strip())
            if not _is_safe_public_http_url(next_url):
                logger.warning("media_tools blocked unsafe redirect target: %s -> %s", cur_url[:80], next_url[:80])
                return None, next_url
            cur_url = next_url
            continue
        return resp, cur_url
    return None, cur_url


def _validate_image_url(url, timeout=5):
    """Быстрая проверка доступности прямого публичного URL изображения (200 OK, Content-Type image/*, без слепых редиректов)."""
    if not _is_safe_public_http_url(url):
        return False
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    try:
        resp, final_url = _safe_http_request_no_ssrf("HEAD", url, headers=headers, timeout=timeout)
        if resp is None:
            return False
        if resp.status_code in (405, 501):
            try:
                resp.close()
            except Exception:
                pass
            get_resp, final_get_url = _safe_http_request_no_ssrf("GET", final_url, headers=headers, timeout=timeout, stream=True)
            if get_resp is None:
                return False
            try:
                if get_resp.status_code == 200:
                    if "removed.png" in (final_get_url or "").lower():
                        return False
                    content_type = (get_resp.headers.get("Content-Type") or "").lower()
                    return content_type.startswith("image/")
                return False
            finally:
                try:
                    get_resp.close()
                except Exception:
                    pass
        try:
            if resp.status_code == 200:
                if "removed.png" in (final_url or "").lower():
                    return False
                content_type = (resp.headers.get("Content-Type") or "").lower()
                return content_type.startswith("image/")
        finally:
            try:
                resp.close()
            except Exception:
                pass
    except Exception:
        return False
    return False


def _strip_image_metadata_bytes_sync(raw_bytes: bytes, ext: str = ".jpg") -> tuple[bytes | None, str | None, str | None]:
    """Re-encodes image bytes via PIL into a metadata-free JPEG/PNG (strips EXIF, GPS, XMP, ICC, text chunks)."""
    if not raw_bytes:
        return None, None, None
    from PIL import Image

    rgb_img = None
    clean_img = None
    try:
        _register_heif_if_available()
        Image.MAX_IMAGE_PIXELS = 24_000_000
        with Image.open(io.BytesIO(raw_bytes)) as source:
            source.load()
            rgb_img = _pil_to_rgb_normalized(source)
        clean_img = Image.new("RGB", rgb_img.size)
        clean_img.paste(rgb_img)

        norm_ext = (ext or ".jpg").lower()
        with io.BytesIO() as buffer:
            if norm_ext == ".png":
                clean_img.save(buffer, format="PNG", optimize=True)
                return buffer.getvalue(), "image/png", ".png"
            clean_img.save(buffer, format="JPEG", quality=92, optimize=True)
            return buffer.getvalue(), "image/jpeg", ".jpg"
    except Exception as exc:
        logger.warning("Failed to strip image metadata: %s", exc)
        return None, None, None
    finally:
        for obj in (clean_img, rgb_img):
            if obj is not None:
                try:
                    obj.close()
                except Exception as close_exc:
                    logger.debug("image close error in _strip_image_metadata_bytes_sync: %s", close_exc)


def _render_safe_pdf_jpeg_bytes(
    local_path: str,
    max_dim: int = 720,
    quality: int = 70,
    caller_name: str = "build_safe_pdf_image_data_uri",
) -> bytes | None:
    """Opens a local image, normalizes EXIF orientation, strips all metadata via pixel copy, resizes <= max_dim, returns JPEG bytes."""
    if not local_path or not isinstance(local_path, (str, os.PathLike)):
        return None
    path_str = os.fspath(local_path)
    _MAX_PDF_IMAGE_BYTES = 25 * 1024 * 1024
    try:
        if not os.path.isfile(path_str):
            logger.warning("%s: file not found: %s", caller_name, path_str)
            return None
        file_size = os.path.getsize(path_str)
        if file_size <= 0 or file_size > _MAX_PDF_IMAGE_BYTES:
            logger.warning(
                "%s: invalid file size %d for %s (limit %d)",
                caller_name, file_size, path_str, _MAX_PDF_IMAGE_BYTES,
            )
            return None
    except OSError as os_err:
        logger.warning("%s: stat failed for %s: %s", caller_name, path_str, os_err)
        return None

    from PIL import Image

    rgb_img = None
    clean_img = None
    try:
        safe_max_dim = max(1, int(max_dim))
        safe_quality = max(1, min(95, int(quality)))
        _register_heif_if_available()
        Image.MAX_IMAGE_PIXELS = 24_000_000
        with Image.open(path_str) as source:
            source.load()
            rgb_img = _pil_to_rgb_normalized(source)
        clean_img = Image.new("RGB", rgb_img.size)
        clean_img.paste(rgb_img)
        if max(clean_img.size) > safe_max_dim:
            clean_img.thumbnail((safe_max_dim, safe_max_dim), Image.Resampling.LANCZOS)
        with io.BytesIO() as buffer:
            clean_img.save(buffer, format="JPEG", quality=safe_quality, optimize=True)
            return buffer.getvalue()
    except Exception as exc:
        logger.warning("%s failed for %s: %s", caller_name, path_str, exc)
        return None
    finally:
        for obj in (clean_img, rgb_img):
            if obj is not None:
                try:
                    obj.close()
                except Exception as close_exc:
                    logger.debug("image close error in %s: %s", caller_name, close_exc)


def build_safe_pdf_image_data_uri(local_path: str, max_dim: int = 720, quality: int = 70) -> str | None:
    """Opens a local image, applies EXIF orientation, strips all EXIF/GPS/XMP metadata, resizes <= max_dim, returns JPEG data URI."""
    jpeg_bytes = _render_safe_pdf_jpeg_bytes(
        local_path, max_dim=max_dim, quality=quality, caller_name="build_safe_pdf_image_data_uri"
    )
    if not jpeg_bytes:
        return None
    return f"data:image/jpeg;base64,{base64.b64encode(jpeg_bytes).decode('ascii')}"


def save_safe_pdf_image_copy(local_path: str, out_path: str, max_dim: int = 720, quality: int = 70) -> str | None:
    """Saves an EXIF/GPS/XMP-stripped JPEG copy atomically via .tmp + os.replace; returns out_path or None."""
    if not out_path or not isinstance(out_path, (str, os.PathLike)):
        logger.warning("save_safe_pdf_image_copy: invalid out_path: %r", out_path)
        return None
    out_str = os.fspath(out_path)
    jpeg_bytes = _render_safe_pdf_jpeg_bytes(
        local_path, max_dim=max_dim, quality=quality, caller_name="save_safe_pdf_image_copy"
    )
    if not jpeg_bytes:
        return None

    import time

    tmp_path = f"{out_str}.{os.getpid()}.{time.time_ns()}.tmp"
    try:
        parent_dir = os.path.dirname(os.path.abspath(out_str))
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)
        with open(tmp_path, "wb") as out_f:
            out_f.write(jpeg_bytes)
            out_f.flush()
            os.fsync(out_f.fileno())
        os.replace(tmp_path, out_str)
        return out_str
    except Exception as exc:
        logger.warning("save_safe_pdf_image_copy atomic write failed for %s -> %s: %s", local_path, out_str, exc)
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError as rm_err:
                logger.debug("save_safe_pdf_image_copy tmp cleanup failed %s: %s", tmp_path, rm_err)
        return None


def prune_pdf_media_cache(cache_dir: str, max_age_days: int = 14) -> int:
    """Deletes regular cache files older than max_age_days from cache_dir; returns count removed."""
    if not cache_dir or not os.path.isdir(cache_dir):
        return 0
    import time

    cutoff = time.time() - (max(0, int(max_age_days)) * 86400)
    removed = 0
    try:
        for fname in os.listdir(cache_dir):
            full_path = os.path.join(cache_dir, fname)
            try:
                if not os.path.isfile(full_path):
                    continue
                if os.path.getmtime(full_path) < cutoff:
                    os.remove(full_path)
                    removed += 1
            except OSError as file_err:
                logger.debug("prune_pdf_media_cache remove error %s: %s", full_path, file_err)
    except OSError as dir_err:
        logger.warning("prune_pdf_media_cache listdir error %s: %s", cache_dir, dir_err)
    return removed


def upload_clinical_image_sync(file_path):
    """
    Загружает клиническое изображение на постоянный надежный CDN (Pixhost.to с fallback),
    не блокирующий медицинские снимки, не требующий регистрации и отдающий
    прямой URL image/jpeg без цензуры, хотлинк-блокировки и срока сгорания.
    Перед отправкой строго перекодирует изображение через PIL, удаляя EXIF/GPS/XMP.
    """
    if not file_path or not os.path.exists(file_path):
        return None
    _MAX_UPLOAD_IMAGE_BYTES = 25 * 1024 * 1024
    try:
        file_size = os.path.getsize(file_path)
        if file_size <= 0 or file_size > _MAX_UPLOAD_IMAGE_BYTES:
            logger.warning(
                "Skipping clinical image upload for %s: invalid size %d bytes (limit %d)",
                file_path, file_size, _MAX_UPLOAD_IMAGE_BYTES,
            )
            return None
        with open(file_path, "rb") as f:
            raw_img_bytes = f.read()
        if not raw_img_bytes:
            return None

        fname = os.path.basename(file_path) or "clinical_case.jpg"
        if not (fname.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))):
            fname = f"{fname}.jpg"
        ext = os.path.splitext(fname)[1].lower()

        img_bytes, mime_type, clean_ext = _strip_image_metadata_bytes_sync(raw_img_bytes, ext)
        if not img_bytes or not mime_type or not clean_ext:
            logger.warning(
                "Skipping clinical image upload for %s: metadata stripping failed (corrupt or unreadable image)",
                file_path,
            )
            return None
        if clean_ext != ext:
            stem = os.path.splitext(fname)[0] or "clinical_case"
            fname = f"{stem}{clean_ext}"

        import requests

        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "application/json",
        }

        # 1. Основной провайдер: Pixhost.to
        pixhost_url = "https://api.pixhost.to/images"
        pixhost_data = {"content_type": 0, "max_th_size": 420}
        pixhost_files = {"img": (fname, img_bytes, mime_type)}

        try:
            r = requests.post(
                pixhost_url,
                data=pixhost_data,
                files=pixhost_files,
                headers=headers,
                timeout=20,
            )
            if r.status_code == 200:
                data = r.json()
                show_url = data.get("show_url", "")
                th_url = data.get("th_url", "")

                candidates = []

                # Кандидат 1: Прямой URL через реальный сервер хранения (imgN из th_url tN)
                if th_url:
                    tm = re.match(r"https?://t(\d+)\.pixhost\.to/thumbs/([^/]+)/(.+)", th_url)
                    if tm:
                        server_id, dir_id, filename = tm.groups()
                        candidates.append(f"https://img{server_id}.pixhost.to/images/{dir_id}/{filename}")

                # Кандидат 2: Прямой URL по регулярке из show_url (https://img{dir_id}.pixhost.to/images/{dir_id}/{filename})
                if show_url:
                    m = re.match(r"https?://(?:www\.)?pixhost\.to/show/([^/]+)/(.+)", show_url)
                    if m:
                        dir_id, filename = m.groups()
                        candidates.append(f"https://img{dir_id}.pixhost.to/images/{dir_id}/{filename}")

                # Валидация кандидатов: HEAD/GET (timeout=5), статус 200, Content-Type image/
                for cand in candidates:
                    if _validate_image_url(cand, timeout=5):
                        logger.info("Pixhost direct image uploaded successfully: %s", cand)
                        return cand

                # Кандидат 3: Извлечение contentUrl напрямую из страницы show_url (с проверкой SSRF и редиректов)
                if show_url and _is_safe_public_http_url(show_url):
                    try:
                        page_resp, _page_final = _safe_http_request_no_ssrf("GET", show_url, headers=headers, timeout=5)
                        if page_resp is not None:
                            try:
                                if page_resp.status_code == 200:
                                    html_m = re.search(r'"contentUrl"\s*:\s*"([^"]+)"', page_resp.text)
                                    if html_m:
                                        page_cand = html_m.group(1).replace(r"\/", "/")
                                        if _is_safe_public_http_url(page_cand) and _validate_image_url(page_cand, timeout=5):
                                            logger.info("Pixhost direct image resolved via page: %s", page_cand)
                                            return page_cand
                            finally:
                                try:
                                    page_resp.close()
                                except Exception as pclose_err:
                                    logger.debug("Pixhost page_resp.close() failed: %s", pclose_err)
                    except Exception as page_err:
                        logger.debug("Pixhost page parsing failed: %s", page_err)

                # Кандидат 4: Превью (th_url), если полноразмерный CDN-сервер недоступен
                if th_url and _validate_image_url(th_url, timeout=5):
                    logger.info("Pixhost fallback to thumbnail URL: %s", th_url)
                    return th_url

                logger.warning("Pixhost returned 200 but candidate URLs failed validation: %s", data)
            else:
                logger.warning("Pixhost upload failed HTTP %s: %s", r.status_code, r.text[:200])
        except Exception as pix_err:
            logger.warning("Pixhost upload error for %s: %s", file_path, pix_err)

        # 2. Fallback: Catbox.moe
        catbox_hash = os.getenv("CATBOX_USER_HASH")
        if not catbox_hash:
            try:
                import config as _cfg
                catbox_hash = getattr(_cfg, "CATBOX_USER_HASH", None)
            except Exception as exc:
                logger.debug("Failed to read CATBOX_USER_HASH from config: %s", exc)

        if catbox_hash:
            try:
                cb_resp = requests.post(
                    "https://catbox.moe/user/api.php",
                    data={"reqtype": "fileupload", "userhash": catbox_hash},
                    files={"fileToUpload": (fname, img_bytes, mime_type)},
                    headers=headers,
                    timeout=20,
                )
                if cb_resp.status_code == 200:
                    link = cb_resp.text.strip()
                    if link.startswith("http") and _validate_image_url(link, timeout=5):
                        logger.info("Catbox fallback image uploaded successfully: %s", link)
                        return link
                    logger.warning("Catbox returned invalid link: %s", link[:150])
                else:
                    logger.warning("Catbox upload failed HTTP %s: %s", cb_resp.status_code, cb_resp.text[:200])
            except Exception as cb_err:
                logger.warning("Catbox upload fallback error for %s: %s", file_path, cb_err)

    except Exception as e:
        logger.warning("Failed to upload clinical image %s: %s", file_path, e)
    return None


async def upload_clinical_image_async(file_path):
    return await asyncio.to_thread(upload_clinical_image_sync, file_path)


def _main():
    if len(sys.argv) != 3:
        _json_exit({"ok": False, "error": "usage: media_tools.py <action> <path>"}, 2)

    action, file_path = sys.argv[1], sys.argv[2]
    if action == "prepare-image":
        data, error = _prepare_image_sync(file_path)
        if error:
            _json_exit({"ok": False, "error": error}, 1)
        _json_exit({"ok": True, "data_b64": base64.b64encode(data).decode("ascii")})

    if action == "extract-frame":
        path, error = _extract_frame_sync(file_path)
        if error:
            _json_exit({"ok": False, "error": error}, 1)
        _json_exit({"ok": True, "path": path})

    _json_exit({"ok": False, "error": f"unknown action: {action}"}, 2)


if __name__ == "__main__":
    _main()
