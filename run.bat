@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
    echo Khong tim thay .venv\Scripts\pythonw.exe! Vui long kiem tra lai cai dat.
    pause
    exit /b 1
)
start "" ".venv\Scripts\pythonw.exe" "main.py"
