@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Khong tim thay .venv\Scripts\python.exe! Vui long kiem tra lai cai dat.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" "main.py"
pause
