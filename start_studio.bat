@echo off
rem Filthy Studios — показує стартову сторінку відразу, потім відкриває UI.
rem ТРЕЙ = ЄДИНИЙ ВЛАСНИК СТЕКУ (Windows Job, «нема трея — нема проги»):
rem батік стартує ЛИШЕ трей, а трей сам піднімає UI і ComfyUI.
cd /d D:\AI\imagegen
set "FS_STARTUP_BROWSER=1"
set /a WAIT_COUNT=0

rem Стартова сторінка відкриється миттєво й сама перейде в NoFrame Studio.
start "" "%~dp0startup.html"

rem Трей приховано (mutex не дасть дубля; job привʼяже сервіси до трею).
start "" /b "D:\AI\imagegen\.venv\Scripts\pythonw.exe" "D:\AI\imagegen\fs_tray.py"

rem Очікування UI (трей спавнить його сам, таймаут ~2 хв)
set /a UI_WAIT=0
:wait_ui
curl -sf -o nul http://127.0.0.1:7860/api/health
if errorlevel 1 (
  timeout /t 2 /nobreak >nul
  set /a UI_WAIT+=1
  if %UI_WAIT% lss 60 goto wait_ui
  goto done
)

rem Очікування ComfyUI (трей спавнить приховано)
:wait_comfy
curl -sf -o nul http://127.0.0.1:8188/queue
if errorlevel 1 (
  timeout /t 2 /nobreak >nul
  set /a WAIT_COUNT+=1
  if %WAIT_COUNT% lss 180 goto wait_comfy
)
rem Після таймауту UI покаже «ComfyUI недоступний».
:done
