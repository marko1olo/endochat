# EndoChat — Архитектура системы (@endohelp_bot)

## 1. Обзор и транспорт
**EndoChat** (`@endohelp_bot`, `https://t.me/endohelp_bot`) — специализированный Telegram AI-ассистент и клинический консилиум формата «врач — врачу» для эндодонтического сообщества (эндодонтия под микроскопом, перелечивание, сложная анатомия каналов).

```mermaid
flowchart LR
    TG["Telegram (ЛС + Эндо-группа)"] --> Listener["Telethon MTProto Event Loop (main.py)"]
    Listener --> Guard["Runtime Guard & TG Safety (tg_safety.py)"]
    Listener --> Media["Media Prep & 2x2 X-Ray (media_tools.py, visionproc.py)"]
    Listener --> STT["Voice & Video-Note STT: Gemini Multimodal -> Groq Whisper"]
    Listener --> Store[("SQLite WAL: stomat_bot.db / stomat_wiki.db / stomat_archive.db")]
    Media --> Vision["4-зонный Vision-аудит КЛКТ/РГ (vision.py)"]
    STT --> Assistant["Эндо-ассистент и консилиум (assistant.py)"]
    Vision --> Assistant
    Store --> Assistant
    Assistant --> Cascade["LLM Cascade: Gemini / Groq / AgentRouter (gemini_client.py)"]
    Assistant --> Web["Web/PubMed Grounding (web_lookup.py, ddgs/tavily)"]
    Store --> Digest["Дневные и недельные эндо-вестники (summarizer.py -> Telegraph + digest_pdf.py A4 PDF)"]
```

## 2. Ключевые эндодонтические и системные модули
- **Консилиум «врач — врачу» в ЛС и группе**: персональный диалог до 30 сообщений, память оптики/файловых систем/силеров (`user_memory.py`), живой срез групповых споров (`<recent_group_discussions>`) со ссылками при релевантности.
- **4-зонный радиологический аудит (`vision.py`, `visionproc.py`)**: оценка прицельных радиовизиограмм, ОПТГ, срезов КЛКТ и фото эндодоступа — коронка и дентикли, корневая система (MB2, C-shape, Вертуччи, Шнайдер, отломки, перфорации), периапикальный периодонт (индекс PAI 1–5, резорбция), смежные ориентиры (пазуха, нижнечелюстной канал) + `/xray` 2x2 HD-коллаж (Оригинал, CLAHE, Негатив, Шарп).
- **Голосовые и видео-кружки (`assistant.py`, `blocking_tools.py`)**: `ffmpeg volumedetect` -> Gemini Multimodal (ГС и кружки до 25 МБ) -> резерв Groq `whisper-large-v3-turbo` с фильтром галлюцинаций и коррекцией стоматологических терминов.
- **Эндо-инструменты у кресла (`chairside_tools.py`, `anesthesia_calc.py`)**: оценка сложности кейса AAE (`/aae`), карта каналов FDI 11–48 (`/fdi`: MB2, Middle Mesial, Radix Entomolaris, Danger Zone), торки и RPM систем файлов (`/torque`: ProTaper Ultimate, WaveOne Gold, SOCO, VDW Rotate, Reciproc Blue), протоколы ирригации NaOCl/EDTA/PCA (`/irrigation`), расчёт анестезии и буферизация содой (`/calc`, `/anes`), байпас отломков и закрытие перфораций МТА/биокерамикой (`/sos`), оценка феррула (`/preserve`).
- **Документация, поиск и дайджесты**: генератор записей МИС Формы 043/у (`/record`), экспертиза ДМС (`/consultation`), чекер соматики (`/rx`), поиск по базе и PubMed (`/search`, `/web`), кейсы и квизы (`/case`, `/quiz`), ежедневные и еженедельные обзоры в Telegraph и PDF A4 (`digest_pdf.py`).

## 3. Поддержка и контакты
- Telegram-бот: [@endohelp_bot](https://t.me/endohelp_bot)
- Разработчик и техподдержка: [@matveyihinib](https://t.me/matveyihinib)
- Репозиторий: https://github.com/marko1olo/endochat
