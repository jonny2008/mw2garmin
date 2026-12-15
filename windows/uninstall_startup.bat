@echo off
setlocal
set "SHORTCUT_PATH=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\mw2garmin.lnk"

if exist "%SHORTCUT_PATH%" (
    del /f /q "%SHORTCUT_PATH%"
    echo Removed Startup shortcut: %SHORTCUT_PATH%
) else (
    echo No Startup shortcut found at: %SHORTCUT_PATH%
)

echo Note: if mw2garmin is currently running in the background, end pythonw.exe in Task Manager.
pause
