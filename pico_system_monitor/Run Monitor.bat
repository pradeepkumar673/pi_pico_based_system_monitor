@echo off
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" monitor.py
) else (
    python monitor.py
)
if errorlevel 1 pause