@echo off
setlocal EnableExtensions
cd /d "%~dp0"

set "NO_PAUSE="
if /i "%~1"=="--no-pause" set "NO_PAUSE=1"
if "%FS_NO_PAUSE%"=="1" set "NO_PAUSE=1"

echo ==================================================
echo   NoFrame Studio - Update
echo ==================================================
echo.

set "FS_RUNNING="
powershell -NoProfile -Command "if (Get-CimInstance Win32_Process -Filter \"Name LIKE 'python%%'\" | Where-Object { $_.CommandLine -match 'fs_tray\.py|app_comfy\.py' }) { exit 10 }"
if "%ERRORLEVEL%"=="10" set "FS_RUNNING=1"
if defined FS_RUNNING (
  echo [WARN] NoFrame Studio appears to be running ^(fs_tray.py / app_comfy.py^).
  echo        Please quit NoFrame Studio from the tray icon first so locked binaries can upgrade cleanly.
  if not defined NO_PAUSE pause
  exit /b 1
)

if exist ".git" (
  where git >nul 2>&1
  if not errorlevel 1 (
    echo [1/2] Checking git repository status ...
    set "FS_DIRTY="
    for /f "delims=" %%i in ('git status --porcelain --untracked-files=no 2^>nul') do set "FS_DIRTY=1"
    if defined FS_DIRTY (
      echo [INFO] Local modifications detected - skipping git pull to keep your changes intact.
    ) else (
      git pull --ff-only
      if errorlevel 1 (
        echo [WARN] git pull --ff-only did not complete. Continuing with dependency check ...
      )
    )
  ) else (
    echo [1/2] Git not found in PATH - skipping git pull.
  )
) else (
  echo [1/2] Non-git installation detected - to upgrade app code, run the newer NoFrameStudio-Setup.exe or extract the newer ZIP over this folder.
)

if not exist ".venv\Scripts\python.exe" (
  echo.
  echo [ERROR] Virtual environment not found: ".venv\Scripts\python.exe"
  echo Please run setup.bat first.
  if not defined NO_PAUSE pause
  exit /b 1
)

echo.
echo [2/2] Updating NoFrame Studio dependencies from requirements.txt ...
if exist "%~dp0tools\uv.exe" (
  "%~dp0tools\uv.exe" pip install --upgrade --python "%~dp0.venv\Scripts\python.exe" -r requirements.txt
) else (
  ".venv\Scripts\python.exe" -m pip install --upgrade -r requirements.txt
)
if errorlevel 1 (
  echo [ERROR] Failed to update packages from requirements.txt.
  if not defined NO_PAUSE pause
  exit /b 1
)

"%~dp0.venv\Scripts\python.exe" -c "import hashlib, pathlib; pathlib.Path('.venv/.req_hash').write_text(hashlib.sha256(pathlib.Path('requirements.txt').read_bytes()).hexdigest(), encoding='utf-8')" 2>nul
echo ok > ".venv\.setup_ok"

echo.
echo Update complete!
echo   - Your app_config.json, ui_settings_v2.json, pills.json, sliders.json, history/, and models/ were preserved.
echo   - Launch NoFrame Studio and press Ctrl+Shift+R in your browser to refresh cached UI files.
echo.
if not defined NO_PAUSE pause
