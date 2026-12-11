@echo off
setlocal
cd /d "%~dp0"

set "PYTHON=python"
where python >nul 2>nul
if errorlevel 1 (
    where py >nul 2>nul
    if errorlevel 1 (
        echo Python 3.10 or newer is required.
        echo Install it from https://www.python.org/downloads/ and enable "Add Python to PATH".
        pause
        exit /b 1
    )
    set "PYTHON=py"
)

if not exist ".venv\Scripts\python.exe" (
    echo Creating virtual environment...
    "%PYTHON%" -m venv .venv
    if errorlevel 1 goto :error
)

echo Installing Python dependencies...
".venv\Scripts\python.exe" -m pip install --upgrade pip
if errorlevel 1 goto :error
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto :error

echo.
where ffmpeg >nul 2>nul
if errorlevel 1 (
    echo ffmpeg was not found on PATH.
    echo QuickTrim can still start, but ffmpeg is required for video info and encoding.
    echo Install it, or use File ^> Locate ffmpeg inside the app.
) else (
    echo ffmpeg found on PATH.
)

echo.
echo Setup complete. Double-click QuickTrim.cmd to start.
pause
exit /b 0

:error
echo.
echo Setup failed. Check the messages above.
pause
exit /b 1
