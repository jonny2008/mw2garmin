@echo off
setlocal
set "SCRIPT_DIR=%~dp0"
set "VBS_PATH=%SCRIPT_DIR%start_hidden.vbs"
set "STARTUP_DIR=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
set "SHORTCUT_PATH=%STARTUP_DIR%\mw2garmin.lnk"
set "EXTRA_ARGS=%*"

if not exist "%SCRIPT_DIR%..\.venv\Scripts\pythonw.exe" (
    echo [ERROR] Virtual environment not found. Run windows\setup.bat first.
    pause
    exit /b 1
)

for %%I in ("%SCRIPT_DIR%..") do set "REPO_DIR=%%~fI"

powershell -NoProfile -ExecutionPolicy Bypass -Command "$ws = New-Object -ComObject WScript.Shell; $sc = $ws.CreateShortcut($env:SHORTCUT_PATH); $sc.TargetPath = 'wscript.exe'; $arg = '//B \"' + $env:VBS_PATH + '\"'; if ($env:EXTRA_ARGS) { $arg = $arg + ' ' + $env:EXTRA_ARGS }; $sc.Arguments = $arg; $sc.WorkingDirectory = $env:REPO_DIR; $sc.Description = 'Auto-patch and sync MyWhoosh FIT rides to Garmin Connect'; $sc.Save()"

if errorlevel 1 (
    echo [ERROR] Failed to create Startup shortcut.
    pause
    exit /b 1
)

echo Installed Windows auto-start shortcut:
echo   %SHORTCUT_PATH%
if not "%EXTRA_ARGS%"=="" (
    echo Extra daemon flags: %EXTRA_ARGS%
) else (
    echo Using defaults: --device zwift --upload-mode import --delay 3
)
echo.
echo Starting mw2garmin in the background now ...
wscript.exe //B "%VBS_PATH%" %EXTRA_ARGS%
echo Done! Logs are written to %USERPROFILE%\.mw2garmin\mw2garmin.log
pause
