@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"

echo === OpenCode Voice Input Plugin Setup ===
echo.

where uv >nul 2>nul
if %errorlevel%==0 (
    echo [1/4] Creating virtual environment with uv...
    uv venv ".venv" --python 3.12
    if errorlevel 1 (
        echo [ERROR] Failed to create .venv with uv.
        pause
        exit /b 1
    )
    echo [2/4] Installing Python dependencies with uv...
    uv pip install --python ".venv\Scripts\python.exe" -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] Failed to install dependencies with uv.
        pause
        exit /b 1
    )
) else (
    where python >nul 2>nul
    if errorlevel 1 (
        echo [ERROR] Python 3.11+ was not found on PATH. Install Python or uv and try again.
        pause
        exit /b 1
    )
    echo [1/4] Creating virtual environment with python...
    python -m venv ".venv"
    if errorlevel 1 (
        echo [ERROR] Failed to create .venv.
        pause
        exit /b 1
    )
    echo [2/4] Installing Python dependencies with pip...
    ".venv\Scripts\python.exe" -m pip install --upgrade pip
    ".venv\Scripts\pip.exe" install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] Failed to install dependencies with pip.
        pause
        exit /b 1
    )
)

echo [3/4] Checking .env file...
if not exist ".env" (
    copy /Y ".env.example" ".env" >nul
    echo   Created .env from .env.example
) else (
    echo   Existing .env preserved
)

echo [4/4] Installing plugin into OpenCode Desktop...
call "%~dp0install_opencode_plugin.bat" --no-pause
if errorlevel 1 (
    pause
    exit /b 1
)

echo.
echo === Setup Complete! ===
echo 1. Edit .env and set DEEPGRAM_API_KEY (free credit at https://console.deepgram.com)
echo    Optionally set GROQ_API_KEY (free at https://console.groq.com/keys) for AI text polishing and Whisper fallback.
echo 2. Restart OpenCode Desktop (or run "Reload configuration").
echo 3. Open Settings ^> Extensions ^> Plugins and approve "Voice Input (Groq Whisper)".
echo 4. Click the Mic button next to the Send arrow (or press Ctrl+Alt+Space) to dictate!
echo.
pause
