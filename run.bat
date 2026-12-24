@echo off
rem Local launch (Windows): run.bat
rem Creates .venv, installs dependencies and starts the bot.
setlocal
cd /d "%~dp0"

where python >nul 2>&1
if errorlevel 1 (
    echo Python 3.12+ not found in PATH. Install Python and try again.
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo Creating virtual environment .venv ...
    python -m venv .venv
)

".venv\Scripts\python.exe" -c "import aiogram" >nul 2>&1
if errorlevel 1 (
    echo Installing dependencies ...
    ".venv\Scripts\python.exe" -m pip install --upgrade pip
    ".venv\Scripts\python.exe" -m pip install -r materials\requirements.txt
)

if not exist ".env" (
    copy ".env.example" ".env" >nul
    echo Created .env - put TG_BOT_TOKEN into it and run run.bat again.
    exit /b 1
)

".venv\Scripts\python.exe" -m code
endlocal
