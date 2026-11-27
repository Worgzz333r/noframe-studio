@echo off
setlocal EnableExtensions
cd /d "%~dp0"

echo ==================================================
echo   NoFrame Studio - Setup
echo ==================================================
echo.

set "SYS_PY="
where python >nul 2>&1
if not errorlevel 1 (
  python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
  if not errorlevel 1 set "SYS_PY=python"
)

if not defined SYS_PY (
  where py >nul 2>&1
  if not errorlevel 1 (
    py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
    if not errorlevel 1 set "SYS_PY=py -3"
  )
)

if not defined SYS_PY (
  echo [ERROR] Python 3.10 or newer was not found in PATH.
  echo Please install Python 3.10+ from https://www.python.org/downloads/
  echo Make sure to check "Add Python to PATH" during installation.
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo [1/3] Creating virtual environment in .venv ...
  %SYS_PY% -m venv .venv
  if errorlevel 1 (
    echo [ERROR] Failed to create .venv.
    pause
    exit /b 1
  )
) else (
  echo [1/3] Existing .venv found - keeping it intact.
)

echo [2/3] Installing NoFrame Studio dependencies ...
".venv\Scripts\python.exe" -m pip install --upgrade pip
if errorlevel 1 (
  echo [ERROR] Failed to upgrade pip.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
  echo [ERROR] Failed to install packages from requirements.txt.
  pause
  exit /b 1
)

echo [3/3] Checking configuration ...
if not exist "app_config.json" (
  copy /y "app_config.example.json" "app_config.json" >nul
  echo Created app_config.json from app_config.example.json.
) else (
  echo Existing app_config.json found - keeping your settings.
)

echo.
echo Setup complete!
echo   1. Launch NoFrame Studio with start_studio.bat or noframe_studio.vbs
echo   2. Open Settings in the UI to verify ComfyUI / LLM Sidecar paths
echo.
pause
