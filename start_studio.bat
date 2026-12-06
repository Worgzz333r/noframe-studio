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

set "DEPS_OK="
if exist "%~dp0.venv\.setup_ok" set "DEPS_OK=1"
if not defined DEPS_OK (
  if exist "%~dp0.venv\Lib\site-packages\pystray\__init__.py" (
    if exist "%~dp0.venv\Lib\site-packages\fastapi\__init__.py" (
      if exist "%~dp0.venv\Lib\site-packages\uvicorn\__init__.py" (
        if exist "%~dp0.venv\Lib\site-packages\PIL\__init__.py" set "DEPS_OK=1"
      )
    )
  )
)
if not defined DEPS_OK (
  echo [NoFrame Studio] UI dependencies are incomplete or not installed in .venv.
  echo Please run setup.bat first to install UI dependencies.
  pause
  exit /b 1
)

start "" "%~dp0startup.html"
start "" /b "%~dp0.venv\Scripts\pythonw.exe" "%~dp0fs_tray.py"
