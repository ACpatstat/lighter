@echo off
setlocal
set "APP_DIR=%~dp0"
set "VENV_PY=%APP_DIR%.venv\Scripts\pythonw.exe"
if not exist "%VENV_PY%" set "VENV_PY=%APP_DIR%.venv\Scripts\python.exe"

:: 1. Start OpenRGB minimized in SDK server mode if installed & not already running
tasklist /FI "IMAGENAME eq OpenRGB.exe" 2>NUL | find /I "OpenRGB.exe" >NUL
if errorlevel 1 (
    if exist "%APP_DIR%vendor\OpenRGB\OpenRGB.exe" (
        start "" "%APP_DIR%vendor\OpenRGB\OpenRGB.exe" --server --startminimized --noautoconnect --loglevel 1
    ) else if exist "C:\Program Files\OpenRGB\OpenRGB.exe" (
        start "" "C:\Program Files\OpenRGB\OpenRGB.exe" --server --startminimized --noautoconnect --loglevel 1
    )
)

:: 2. Start Lighter FastAPI backend if port 8742 is not responding yet
powershell -NoProfile -Command "try { Invoke-WebRequest -Uri 'http://127.0.0.1:8742/api/health' -TimeoutSec 1 -UseBasicParsing | Out-Null; exit 0 } catch { exit 1 }"
if errorlevel 1 (
    start "" /D "%APP_DIR%" "%VENV_PY%" -m app.main
)

:: 3. Wait up to 15 seconds for Lighter backend to become ready
powershell -NoProfile -Command "$deadline=(Get-Date).AddSeconds(15); while((Get-Date) -lt $deadline){ try { $r=Invoke-WebRequest -Uri 'http://127.0.0.1:8742/api/health' -TimeoutSec 1 -UseBasicParsing; if($r.StatusCode -eq 200){ exit 0 } } catch {}; Start-Sleep -Milliseconds 350 }"

:: 4. Open Microsoft Edge in clean app-window mode
if exist "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" (
    start "" "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" --app=http://127.0.0.1:8742
) else if exist "C:\Program Files\Microsoft\Edge\Application\msedge.exe" (
    start "" "C:\Program Files\Microsoft\Edge\Application\msedge.exe" --app=http://127.0.0.1:8742
) else (
    start "" "http://127.0.0.1:8742"
)
endlocal
