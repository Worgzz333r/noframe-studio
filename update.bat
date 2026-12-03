@echo off
setlocal EnableExtensions
cd /d "%~dp0"

echo ==================================================
echo   NoFrame Studio - Update
echo ==================================================
echo.

if exist ".git" (
  where git >nul 2>&1
  if not errorlevel 1 (
    echo [1/2] Checking git repository status ...
    set "FS_DIRTY="
    for /f "delims=" %%i in ('git status --porcelain 2^>nul') do set "FS_DIRTY=1"
    if defined FS_DIRTY (
      echo [INFO] Local modifications detected — skipping git pull to keep your changes intact.
    ) else (
      git pull --ff-only
      if errorlevel 1 (
        echo [WARN] git pull --ff-only did not complete. Continuing with dependency check ...
      )
    )
  ) else (
    echo [1/2] Git not found in PATH — skipping git pull.
  )
) else (
  echo [1/2] Non-git installation detected - to upgrade app code, run the newer NoFrameStudio-Setup.exe or extract the newer ZIP over this folder.
)

if not exist ".venv\Scripts\python.exe" (
  echo.
  echo [ERROR] Virtual environment not found: ".venv\Scripts\python.exe"
  echo Please run setup.bat first.
  pause
  exit /b 1
)

echo.
echo [2/2] Updating NoFrame Studio dependencies from requirements.txt ...
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
  echo [ERROR] Failed to update packages from requirements.txt.
  pause
  exit /b 1
)

echo.
echo Update complete!
echo   - Your app_config.json, ui_settings_v2.json, pills.json, sliders.json, history/, and models/ were preserved.
echo   - Launch NoFrame Studio and press Ctrl+Shift+R in your browser to refresh cached UI files.
echo.
pause
