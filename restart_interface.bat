@echo off
cd /d D:\AI\imagegen
set "FS_STARTUP_BROWSER=1"
set /a WAIT_COUNT=0

:wait_ui_stop
curl --max-time 2 -s -o nul http://127.0.0.1:7860
if errorlevel 1 goto launch_ui
timeout /t 1 /nobreak >nul
set /a WAIT_COUNT+=1
if %WAIT_COUNT% lss 40 goto wait_ui_stop
exit /b 1

:launch_ui
start "" "%~dp0startup.html"
start "" /b "%~dp0.venv\Scripts\python.exe" "%~dp0app_comfy.py" > "%~dp0ui_log.txt" 2>&1
