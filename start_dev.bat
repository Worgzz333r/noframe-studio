@echo off
setlocal EnableExtensions
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] .venv\Scripts\python.exe not found. Run setup.bat first.
  pause
  exit /b 1
)

set "FS_ALLOW_NO_TRAY=1"
set "FS_DEV_TOOLS=1"
set "PYTHONUTF8=1"

echo Starting NoFrame Studio in DEV mode (FS_DEV_TOOLS=1)...
".venv\Scripts\python.exe" app_comfy.py
