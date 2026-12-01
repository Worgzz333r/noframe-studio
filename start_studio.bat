@echo off
setlocal EnableExtensions
rem NoFrame Studio — shows startup splash immediately, then launches tray manager.
rem Tray owns the service process tree (Windows Job Object).
cd /d "%~dp0"
set "FS_STARTUP_BROWSER=1"

if not exist "%~dp0.venv\Scripts\pythonw.exe" (
  echo [NoFrame Studio] Virtual environment not found: "%~dp0.venv\Scripts\pythonw.exe"
  echo Please run setup.bat first to install UI dependencies.
  pause
  exit /b 1
)

start "" "%~dp0startup.html"
start "" /b "%~dp0.venv\Scripts\pythonw.exe" "%~dp0fs_tray.py"
