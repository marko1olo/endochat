@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0" || exit /b 1

set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "ENDOCHAT_CONSOLE_LOG=1"
rem Keep STOMCHAT_CONSOLE_LOG for runtime_guard.py compatibility
set "STOMCHAT_CONSOLE_LOG=1"
set "PYTHON_CMD=python"
set "PYTHON_EXE=python"
set "SUPERVISOR_LOG=%~dp0bot_supervisor.log"
where python >nul 2>nul
if errorlevel 1 (
    set "PYTHON_CMD=py -3"
    set "PYTHON_EXE=py"
)

if defined ENDOCHAT_DRY_RUN set "ENDOCHAT_DRY_RUN=%ENDOCHAT_DRY_RUN: =%"
if /I "%ENDOCHAT_DRY_RUN%"=="1" goto dry_run_ok
if defined STOMCHAT_DRY_RUN set "STOMCHAT_DRY_RUN=%STOMCHAT_DRY_RUN: =%"
if /I "%STOMCHAT_DRY_RUN%"=="1" goto dry_run_ok

where %PYTHON_EXE% >nul 2>nul
if errorlevel 1 goto python_missing

if not exist "%~dp0config.py" if exist "%~dp0config.example.py" goto copy_config
:after_config

%PYTHON_CMD% -X utf8 -c "import telethon, dotenv, aiosqlite, google.genai, groq, httpx, openai, PIL, cv2, ddgs, tavily, html_telegraph_poster" >nul 2>nul
if errorlevel 1 goto install_deps

set "WATCHDOG_EXIT_COUNT=0"
set "MAX_WATCHDOG_EXITS=3"

:loop
%PYTHON_CMD% -X utf8 -c "import runtime_guard; runtime_guard.disable_console_quick_edit()" >nul 2>nul
echo %DATE% %TIME% - Starting endochat bot...
>> "%SUPERVISOR_LOG%" echo %DATE% %TIME% - Starting endochat bot...
%PYTHON_CMD% -X utf8 -u "%~dp0main.py"
set "BOT_EXIT=%ERRORLEVEL%"
if "%BOT_EXIT%"=="75" goto already_running
if "%BOT_EXIT%"=="78" goto watchdog_exit
set "WATCHDOG_EXIT_COUNT=0"
echo %DATE% %TIME% - Bot stopped with code %BOT_EXIT%. Restart in 5 seconds...
>> "%SUPERVISOR_LOG%" echo %DATE% %TIME% - Bot stopped with code %BOT_EXIT%. Restart in 5 seconds...
timeout /t 5 /nobreak >nul 2>nul
if errorlevel 1 ping -n 6 127.0.0.1 >nul
goto loop

:watchdog_exit
set /a WATCHDOG_EXIT_COUNT+=1
if %WATCHDOG_EXIT_COUNT% GEQ %MAX_WATCHDOG_EXITS% goto watchdog_limit_reached
echo %DATE% %TIME% - [WATCHDOG] Bot exited with code 78 (%WATCHDOG_EXIT_COUNT%/%MAX_WATCHDOG_EXITS%). Restart in 30 seconds...
>> "%SUPERVISOR_LOG%" echo %DATE% %TIME% - [WATCHDOG] Bot exited with code 78 (%WATCHDOG_EXIT_COUNT%/%MAX_WATCHDOG_EXITS%). Restart in 30 seconds...
timeout /t 30 /nobreak >nul 2>nul
if errorlevel 1 ping -n 31 127.0.0.1 >nul
goto loop

:watchdog_limit_reached
echo %DATE% %TIME% - [ERROR] Watchdog exit code 78 repeated %WATCHDOG_EXIT_COUNT% times consecutively. Stopping supervisor to prevent restart loop and API hammering. Check bot_watchdog_dump.txt.
>> "%SUPERVISOR_LOG%" echo %DATE% %TIME% - [ERROR] Watchdog exit code 78 repeated %WATCHDOG_EXIT_COUNT% times consecutively. Stopping supervisor to prevent restart loop and API hammering. Check bot_watchdog_dump.txt.
exit /b 78

:already_running
echo %DATE% %TIME% - Another bot instance is already running (code 75). Supervisor exiting cleanly.
>> "%SUPERVISOR_LOG%" echo %DATE% %TIME% - Another bot instance is already running (code 75). Supervisor exiting cleanly.
exit /b 0

:dry_run_ok
echo %DATE% %TIME% - start.bat syntax OK.
exit /b 0

:copy_config
echo [SETUP] Creating config.py from config.example.py...
copy /y "%~dp0config.example.py" "%~dp0config.py" >nul
goto after_config

:install_deps
echo [SETUP] Installing dependencies from requirements.txt...
%PYTHON_CMD% -m pip install --upgrade pip
%PYTHON_CMD% -m pip install -r "%~dp0requirements.txt"
if errorlevel 1 goto deps_failed
goto loop

:python_missing
echo [ERROR] Python 3 not found in PATH. Install Python 3.13 with "Add python.exe to PATH".
pause
exit /b 1

:deps_failed
echo [ERROR] Failed to install dependencies. Check internet connection and permissions.
pause
exit /b 1
