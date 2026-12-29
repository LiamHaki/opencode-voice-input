@echo off
chcp 65001 >nul
setlocal EnableExtensions

set "NO_PAUSE=0"
if /I "%~1"=="--no-pause" set "NO_PAUSE=1"

set "REPO_DIR=%~dp0"
if "%REPO_DIR:~-1%"=="\" set "REPO_DIR=%REPO_DIR:~0,-1%"
set "SRC=%REPO_DIR%\opencode-plugin"
set "DST=%USERPROFILE%\.config\opencode\plugins\voice-input"

if not exist "%SRC%\init.js" (
    echo [ERROR] Could not find "%SRC%\init.js".
    if "%NO_PAUSE%"=="0" pause
    exit /b 1
)

if not exist "%DST%" mkdir "%DST%"
copy /Y "%SRC%\plugin.toml" "%DST%\plugin.toml" >nul
copy /Y "%SRC%\package.json" "%DST%\package.json" >nul
if errorlevel 1 (
    echo [ERROR] Failed to copy plugin manifest files to "%DST%".
    if "%NO_PAUSE%"=="0" pause
    exit /b 1
)

powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$src = Join-Path $env:SRC 'init.js'; $dst = Join-Path $env:DST 'init.js'; $escaped = $env:REPO_DIR.Replace('\', '\\').Replace('\"', '\"'); $content = [System.IO.File]::ReadAllText($src, [System.Text.UTF8Encoding]::new($false)); $content = $content.Replace('__REPO_DIR__', $escaped); [System.IO.File]::WriteAllText($dst, $content, [System.Text.UTF8Encoding]::new($false));"
if errorlevel 1 (
    echo [ERROR] Failed to render "%DST%\init.js".
    if "%NO_PAUSE%"=="0" pause
    exit /b 1
)

echo Installed OpenCode Desktop voice-input plugin to:
echo   %DST%
echo Worker directory configured as:
echo   %REPO_DIR%
echo.
echo Next: Reload or restart OpenCode Desktop and approve plugin permissions (process, network, secrets).

if "%NO_PAUSE%"=="0" pause
exit /b 0
