@echo off
setlocal EnableExtensions
rem NoFrame Studio — shows startup splash immediately, then launches tray manager.
rem Tray owns the service process tree (Windows Job Object).
cd /d "%~dp0"
set "FS_STARTUP_BROWSER=1"
if not defined FS_PORT set "FS_PORT=7870"
set /a WAIT_COUNT=0

if not exist "%~dp0.venv\Scripts\pythonw.exe" (
  echo [NoFrame Studio] Virtual environment not found: "%~dp0.venv\Scripts\pythonw.exe"
  echo Please run setup.bat first to install UI dependencies.
  pause
  exit /b 1
)

start "" "%~dp0startup.html"
start "" /b "%~dp0.venv\Scripts\pythonw.exe" "%~dp0fs_tray.py"

set /a UI_WAIT=0
:wait_ui
curl -sf -o nul http://127.0.0.1:%FS_PORT%/api/health
if errorlevel 1 (
  timeout /t 2 /nobreak >nul
  set /a UI_WAIT+=1
  if %UI_WAIT% lss 60 goto wait_ui
  goto done
)

:wait_comfy
curl -sf -o nul http://127.0.0.1:8188/queue
if errorlevel 1 (
  timeout /t 2 /nobreak >nul
  set /a WAIT_COUNT+=1
  if %WAIT_COUNT% lss 180 goto wait_comfy
)
:done
