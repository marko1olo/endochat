# EndoHelper чат (`@endohelp_bot`): Полный гайд по установке, запуску, резервным копиям и управлению

> Подробное руководство для администраторов (**Николай**, **Матвей**, **Дмитрий Каляев**) и совладельцев бота **«EndoHelper чат»**. В комплекте также есть видеогайд `INSTALL_AND_CONTROL_GUIDE.mp4`.

---

## 1. Главный закон эксплуатации: ZERO SPLIT-BRAIN

Telethon MTProto не допускает одновременной работы двух запущенных копий с одним `TG_BOT_TOKEN` / одной `.session`. Если одновременно запущены серверный `endochat.service` и локальный `start.bat` (или бот запущен сразу на двух ПК), начинаются гонки обновлений, дубли ответов, пропуск сообщений и временные ограничения Telegram (`FloodWait` / `429`).

- **На одном ПК** встроена блокировка одиночного экземпляра (`acquire_single_instance_lock`): второе окно завершится само с **кодом выхода `75`**.
- **Между разными машинами / VPS** действует жёсткое правило: **в каждый момент времени работает только один узел** — либо VPS 24/7, либо ПК одного из администраторов.
- Перед переключением между VPS и ПК используйте скрипты `scripts/switch_to_local.ps1` и `scripts/switch_to_vps.ps1` (см. раздел 5).

---

## 2. Права администратора и суточные бэкапы базы данных в ЛС

### 2.1 Настройка `.env`
Список администраторов (для чата **«EndoHelper чат»** — Николай, Матвей, Дмитрий Каляев) и получателей ежедневного бэкапа задаётся в локальном `.env` (этот файл не хранится в Git):

```env
# Telegram ID администраторов через запятую (владелец, тех-админ, Дмитрий Каляев)
ADMIN_USER_IDS=<id_владельца>,<id_админа_2>,<id_каляева>
TG_MY_ID=<id_главного_админа>

# Идентичность и основная БД для EndoHelper чат
ENDOCHAT_BOT_USERNAME=endohelp_bot
DB_PATH=endo_bot.db

# Ежедневный горячий ZIP-бэкап базы данных в ЛС (по умолчанию в 03:00 МСК)
ENABLE_DAILY_DB_BACKUP=true
DAILY_BACKUP_HOUR=3
BACKUP_RECIPIENT_IDS=<id_владельца>,<id_каляева>
```

> [!IMPORTANT]
> **Обязательный первый шаг для администратора:**
> Откройте личные сообщения с `@endohelp_bot` в Telegram и нажмите **`/start`** (хотя бы один раз).
> Пока у бота нет открытого диалога в ЛС, Telegram запрещает боту отправлять `.zip`-файлы резервных копий (`UserIsBlocked` / `PeerIdInvalid`).

### 2.2 Команды администратора в Telegram
- **В ЛС бота (`@endohelp_bot`):**
  - `/backup` — мгновенно снимает горячий снимок `endo_bot.db` (с `PRAGMA wal_checkpoint(TRUNCATE)` и проверкой целостности `PRAGMA integrity_check`) и присылает ZIP-архив для «EndoHelper чат» вам в ЛС.
  - `/backup all` — то же самое, но отправляет свежий архив сразу всем получателям из `BACKUP_RECIPIENT_IDS`.
  - `/wipe [N]` — удаляет последние `N` (от 1 до 100, по умолчанию 10) сообщений бота в целевом групповом чате **«EndoHelper чат»**.
- **В групповом чате «EndoHelper чат»:**
  - `/wipe` или `/del` ответом (реплаем) на сообщение бота — удаляет выбранное сообщение бота и саму команду.
  - `/poll` или `/кейс` — вручную публикует клинический опрос/викторину в группе (обычным участникам доступна викторина только в ЛС).
  - `/summary` или `/итог` — сводка текущей ветки обсуждения.

---

## 3. Установка с нуля на компьютер Windows

### Шаг 1. Подготовка системы
1. Установите **Python 3.13** с [python.org](https://www.python.org/downloads/) (на первом экране установщика **обязательно отметьте галочку `Add python.exe to PATH`**).
2. Установите **Git для Windows** с [git-scm.com](https://git-scm.com/download/win).
3. Проверьте в PowerShell / CMD:
   ```powershell
   python --version
   git --version
   ```

### Шаг 2. Загрузка репозитория и зависимостей
```powershell
git clone https://github.com/marko1olo/endochat.git
cd endochat
pip install -r requirements.txt
```
> Для работы с голосовыми сообщениями и видео-кружками положите **`ffmpeg.exe`** в корень папки проекта (или добавьте `ffmpeg` в системный `PATH`).

### Шаг 3. Конфигурация и файлы окружения
1. Скопируйте шаблон конфигурации в рабочий файл `config.py` (`config.py` и `.env` защищены `.gitignore` и не уезжают в Git):
   ```powershell
   copy config.example.py config.py
   ```
2. Создайте файл `.env` в корне с ключами и параметрами чата **«EndoHelper чат»** (передайте через защищённый канал — **не пересылайте `.env` в публичные чаты**):
   - `TG_BOT_TOKEN`, `TG_API_ID`, `TG_API_HASH`, `TG_SESSION_NAME`
   - `SOURCE_CHAT_ID`, `REPORT_CHAT_ID`, `REPORT_TARGETS`
   - `PROD_CHAT_IDS`, `TEST_CHAT_IDS`
   - `ENDOCHAT_BOT_USERNAME=endohelp_bot`, `BOT_ID`, `BOT_DISPLAY_NAME`
   - `GOOGLE_API_KEYS`, `GROQ_API_KEYS`, `AGENTROUTER_API_KEYS`, `TAVILY_API_KEY`
   - `DB_PATH=endo_bot.db`
   - `ADMIN_USER_IDS`, `BACKUP_RECIPIENT_IDS`, `ENABLE_DAILY_DB_BACKUP=true`, `DAILY_BACKUP_HOUR=3`
3. При переносе живого бота перенесите рабочие БД (`endo_bot.db`, `endo_archive.db`, `stomat_archive.db`, `stomat_wiki.db`), `*.session` и JSON-состояния через failover-скрипт (раздел 5) или из свежего снапшота.

---

## 4. Запуск и повседневный контроль на Windows

### Запуск только через `start.bat`
Не запускайте `python main.py` вручную в обычном окне CMD:
- `start.bat` принудительно включает кодировку **UTF-8** (`chcp 65001`, `PYTHONUTF8=1`), отключает опасный режим **QuickEdit** в консоли Windows (клик мышкой по окну не заморозит процесс бота) и автоматически перезапускает бота через 5 секунд при сбое.
- Если в системе уже запущен другой экземпляр в этой же папке, новый процесс выйдет с **кодом `75`**, и `start.bat` остановится без бесконечного цикла.

```powershell
# Безопасная сухая проверка батника:
set ENDOCHAT_DRY_RUN=1 && start.bat

# Рабочий запуск:
start.bat
```

### Корректная остановка
Нажмите **`Ctrl + C`** в окне `start.bat` и дождитесь завершения процесса (не закрывайте консоль принудительно без необходимости — при штатной остановке SQLite выполняет `wal_checkpoint(TRUNCATE)` и корректно сохраняет `update_state` Telethon для догона оффлайн-сообщений при следующем старте).

### Мониторинг локальной работы
- `bot.log` — основной журнал работы бота, запросов, ответов и рассылок.
- `bot_supervisor.log` — журнал запусков и кодов выхода `start.bat`.
- `bot_heartbeat.json` — свежий пульс процесса (время последнего отклика, память).
- `bot_watchdog_dump.txt` — дамп потоков, если сработал watchdog (код `78`/`79`).

---

## 5. Установка на Linux Micro-VPS (1 vCPU, 1 GB RAM) и Failover

### 5.1 Первоначальная установка на чистый VPS (Debian 12 / Ubuntu 24.04)
1. Скопируйте каталог проекта на сервер и запустите автонастройку под `root`:
   ```bash
   cd /opt/endochat
   chmod +x deploy/setup_micro_vps.sh
   ./deploy/setup_micro_vps.sh
   ```
   Скрипт автоматически создаёт **Swap 2 GB**, настраивает часовой пояс **Europe/Moscow**, пользователя `botrunner`, виртуальное окружение `venv`, службу `endochat.service` и ежечасный cron-снапшот.
2. Положите `.env`, БД и `*.session` в `/opt/endochat` и выставьте права:
   ```bash
   chmod 600 /opt/endochat/.env
   chown -R botrunner:botrunner /opt/endochat
   ```
3. Запуск и управление:
   ```bash
   sudo systemctl start endochat.service
   sudo systemctl status endochat.service
   sudo systemctl restart endochat.service
   sudo systemctl stop endochat.service
   sudo journalctl -u endochat.service -f   # логи в реальном времени
   tail -f /opt/endochat/bot.log
   ```

### 5.2 Двусторонний Failover: забрать управление себе на ПК и вернуть на VPS
- **Забрать с VPS на локальный ПК** (скрипт сам остановит сервис на VPS, сбросит WAL, снимет снапшот, проверит SHA-256 и `PRAGMA integrity_check` и скачает на ваш ПК):
  ```powershell
  .\scripts\switch_to_local.ps1 -Vps botrunner@<VPS_IP> -Key C:\path\to\id_rsa -RemoteDir /opt/endochat
  .\start.bat
  ```
- **Вернуть обратно с ПК на VPS** (сначала остановите `start.bat` через `Ctrl + C`!):
  ```powershell
  .\scripts\switch_to_vps.ps1 -Vps botrunner@<VPS_IP> -Key C:\path\to\id_rsa -RemoteDir /opt/endochat
  ```

---

## 6. Резервное копирование и восстановление базы данных (SQLite WAL)

> [!WARNING]
> **WAL-Checkpoint Law:** В режиме WAL свежие данные находятся в `endo_bot.db-wal`. Обычное копирование файла `.db` «проводником» во время работы или без сброса WAL ломает целостность копии.

### Ручной бэкап и проверка целостности
```powershell
python backup_db.py --backup                 # Горячий бэкап в папку backups/
python backup_db.py --verify                 # Проверка PRAGMA integrity_check
python scripts/snapshot_backup.py --create   # Архивный снапшот БД + state + .session
```

### Восстановление из ZIP-архива, полученного в ЛС от бота
1. Полностью **остановите бота** (`Ctrl + C` в `start.bat` или `sudo systemctl stop endochat.service`).
2. Сохраните копию текущих файлов на всякий случай, затем **удалите** старые `endo_bot.db-wal` и `endo_bot.db-shm`.
3. Распакуйте `endo_bot.db` из присланного ботом `.zip` в корень папки.
4. Проверьте целостность восстановленной базы:
   ```powershell
   python backup_db.py --verify --src endo_bot.db
   ```
   Ожидается вывод `OK - PRAGMA integrity_check: ok`.
5. Запустите бота через `start.bat` или `sudo systemctl start endochat.service`.

---

## 7. Обновление кода и быстрые проверки после правок

```powershell
git pull origin main
python -m ruff check --select E9,F63,F7,F82 .
python tests/test_config_contract.py
python -m pytest tests/test_daily_db_backup.py -v
```
> При коммитах добавляйте файлы **строго поимённо** (`git add <file>`). Никогда не выполняйте `git add .` — так в репозиторий не попадут `.env`, `.db` и `.session`.
