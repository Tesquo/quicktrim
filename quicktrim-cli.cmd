@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo QuickTrim is not set up yet. Run setup.cmd first.
    exit /b 1
)
".venv\Scripts\python.exe" "quicktrim.py" %*
