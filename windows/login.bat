@echo off
setlocal
cd /d "%~dp0.."

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] Virtual environment not found. Run windows\setup.bat first.
    pause
    exit /b 1
)

".venv\Scripts\python.exe" sync_daemon.py --login %*
pause
