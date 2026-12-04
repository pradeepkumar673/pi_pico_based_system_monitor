@echo off
setlocal
cd /d "%~dp0"

if not exist "monitor.py" (
    echo Error: monitor.py not found in "%~dp0".
    pause
    exit /b 1
)

if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" "monitor.py"
) else (
    echo Error: Project virtual environment not found at "%~dp0.venv\Scripts\python.exe".
    echo Run: python -m venv .venv ^&^& .venv\Scripts\pip install -r requirements.txt
    pause
    exit /b 1
)

if errorlevel 1 pause
