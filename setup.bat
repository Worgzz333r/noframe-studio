@echo off
setlocal EnableExtensions
cd /d "%~dp0"

set "NO_PAUSE="
set "AUTO_VRAM="
for %%A in (%*) do (
  if /i "%%~A"=="--no-pause" set "NO_PAUSE=1"
  if /i "%%~A"=="--auto-vram" set "AUTO_VRAM=1"
)
if "%FS_NO_PAUSE%"=="1" set "NO_PAUSE=1"

echo ==================================================
echo   [%DATE% %TIME%] NoFrame Studio - Setup
echo ==================================================
echo.

if not exist ".venv\Scripts\python.exe" goto need_setup
if not exist ".venv\.setup_ok" goto need_setup
if not exist ".venv\.req_hash" goto need_setup
".venv\Scripts\python.exe" -c "import sys" >nul 2>&1
if errorlevel 1 goto need_setup
set "CUR_REQ_HASH="
for /f "delims=" %%H in ('.venv\Scripts\python.exe -c "import hashlib, pathlib; print(hashlib.sha256(pathlib.Path('requirements.txt').read_bytes()).hexdigest())" 2^>nul') do set "CUR_REQ_HASH=%%H"
set "OLD_REQ_HASH="
set /p OLD_REQ_HASH=<".venv\.req_hash"
if not defined CUR_REQ_HASH goto need_setup
if /i not "%CUR_REQ_HASH%"=="%OLD_REQ_HASH%" goto need_setup
echo [1-2/3] Dependencies unchanged - keeping existing .venv.
goto check_config

:need_setup

if exist ".venv\.setup_ok" del /f /q ".venv\.setup_ok" >nul 2>&1

if exist "%~dp0tools\uv.exe" (
  set "UV_PYTHON_INSTALL_DIR=%~dp0tools\python"
  if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -c "import sys" >nul 2>&1
    if errorlevel 1 (
      echo [1/3] Existing .venv is broken - recreating via uv ...
      rmdir /s /q ".venv"
    )
  ) else if exist ".venv" (
    echo [1/3] Existing .venv is incomplete - recreating via uv ...
    rmdir /s /q ".venv"
  )
  if not exist ".venv\Scripts\python.exe" (
    echo [1/3] Creating isolated Python 3.12 runtime via uv ...
    "%~dp0tools\uv.exe" venv "%~dp0.venv" --clear --python 3.12 --seed --python-preference only-managed
    if errorlevel 1 (
      echo [ERROR] Failed to create .venv via uv.
      goto fail
    )
  ) else (
    echo [1/3] Existing .venv found - keeping it intact.
  )

  echo [2/3] Installing NoFrame Studio dependencies via uv ...
  "%~dp0tools\uv.exe" pip install --python "%~dp0.venv\Scripts\python.exe" -r "%~dp0requirements.txt"
  if errorlevel 1 (
    echo [ERROR] Failed to install packages from requirements.txt via uv.
    goto fail
  )
  goto check_config
)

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
  goto fail
)

if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -c "import sys" >nul 2>&1
  if errorlevel 1 (
    echo [1/3] Existing .venv is broken - recreating ...
    rmdir /s /q ".venv"
  )
) else if exist ".venv" (
  echo [1/3] Existing .venv is incomplete - recreating ...
  rmdir /s /q ".venv"
)
if not exist ".venv\Scripts\python.exe" (
  echo [1/3] Creating virtual environment in .venv ...
  %SYS_PY% -m venv .venv
  if errorlevel 1 (
    echo [ERROR] Failed to create .venv.
    goto fail
  )
) else (
  echo [1/3] Existing .venv found - keeping it intact.
)

echo [2/3] Installing NoFrame Studio dependencies ...
".venv\Scripts\python.exe" -m pip install --upgrade pip
if errorlevel 1 (
  echo [ERROR] Failed to upgrade pip.
  goto fail
)
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
  echo [ERROR] Failed to install packages from requirements.txt.
  goto fail
)

:check_config
echo [3/3] Checking configuration ...
if not exist "app_config.json" (
  copy /y "app_config.example.json" "app_config.json" >nul
  echo Created app_config.json from app_config.example.json.
  set "AUTO_VRAM=1"
) else (
  echo Existing app_config.json found - keeping your settings.
)
if defined AUTO_VRAM (
  "%~dp0.venv\Scripts\python.exe" -c "from fs.core.env_installer import apply_recommended_vram_profile; print('[NoFrame Studio] Auto-selected VRAM profile:', apply_recommended_vram_profile())" 2>nul
)

"%~dp0.venv\Scripts\python.exe" -c "import hashlib, pathlib; pathlib.Path('.venv/.req_hash').write_text(hashlib.sha256(pathlib.Path('requirements.txt').read_bytes()).hexdigest(), encoding='utf-8')" 2>nul
echo ok > ".venv\.setup_ok"
echo.
echo Setup complete!
echo   1. Launch NoFrame Studio with start_studio.bat or noframe_studio.vbs
echo   2. Open Settings in the UI to verify ComfyUI / LLM Sidecar paths
echo.
if not defined NO_PAUSE pause
exit /b 0

:fail
if not defined NO_PAUSE pause
exit /b 1
