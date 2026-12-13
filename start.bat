@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0" || exit /b 1

set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "STOMCHAT_CONSOLE_LOG=1"
set "PYTHON_CMD=python"
set "SUPERVISOR_LOG=%~dp0bot_supervisor.log"
where python >nul 2>nul || set "PYTHON_CMD=py -3"

if defined STOMCHAT_DRY_RUN set "STOMCHAT_DRY_RUN=%STOMCHAT_DRY_RUN: =%"
if /I "%STOMCHAT_DRY_RUN%"=="1" (
    echo %DATE% %TIME% - start.bat syntax OK.
    exit /b 0
)

where "%PYTHON_CMD%" >nul 2>nul
if errorlevel 1 (
    echo [ОШИБКА] Python 3 не найден в PATH. Установите Python 3.13 с галочкой "Add python.exe to PATH".
    pause
    exit /b 1
)

if not exist "%~dp0config.py" (
    if exist "%~dp0config.example.py" (
        echo [SETUP] Создаю config.py из config.example.py...
        copy /y "%~dp0config.example.py" "%~dp0config.py" >nul
    )
)

%PYTHON_CMD% -X utf8 -c "import telethon, dotenv, aiosqlite, google.genai, groq, httpx, openai, PIL, cv2, ddgs, tavily, html_telegraph_poster" >nul 2>nul
if errorlevel 1 (
    echo [SETUP] Устанавливаю зависимости из requirements.txt...
    %PYTHON_CMD% -m pip install --upgrade pip
    %PYTHON_CMD% -m pip install -r "%~dp0requirements.txt"
    if errorlevel 1 (
        echo [ОШИБКА] Не удалось установить зависимости. Проверьте интернет и права доступа.
        pause
        exit /b 1
    )
)

:loop
%PYTHON_CMD% -X utf8 -c "import runtime_guard; runtime_guard.disable_console_quick_edit()" >nul 2>nul
echo %DATE% %TIME% - Starting stomat bot...
>> "%SUPERVISOR_LOG%" echo %DATE% %TIME% - Starting stomat bot...
%PYTHON_CMD% -X utf8 -u "%~dp0main.py"
set "BOT_EXIT=%ERRORLEVEL%"
if "%BOT_EXIT%"=="75" (
    echo %DATE% %TIME% - Another bot instance is already running (code 75). Supervisor exiting cleanly.
    >> "%SUPERVISOR_LOG%" echo %DATE% %TIME% - Another bot instance is already running (code 75). Supervisor exiting cleanly.
    exit /b 0
)
echo %DATE% %TIME% - Bot stopped with code %BOT_EXIT%. Restart in 5 seconds...
>> "%SUPERVISOR_LOG%" echo %DATE% %TIME% - Bot stopped with code %BOT_EXIT%. Restart in 5 seconds...
timeout /t 5 /nobreak >nul
goto loop
