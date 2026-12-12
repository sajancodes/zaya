
@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
    echo Zaya's virtual environment is missing.
    echo Please run setup.bat first - it creates .venv and installs all dependencies.
    pause
    exit /b 1
)
start "" ".venv\Scripts\pythonw.exe" "%~dp0main.py"
