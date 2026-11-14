@echo off
rem Filthy Studios — показує стартову сторінку відразу, потім відкриває UI.
cd /d D:\AI\imagegen
set "START_MARKER=%~dp0comfy_starting.flag"
set "FS_STARTUP_BROWSER=1"
set /a WAIT_COUNT=0

rem --- 1. Позначаємо запуск ComfyUI, якщо він ще не відповідає ---
curl -s -o nul http://127.0.0.1:8188/queue
if not errorlevel 1 goto start_ui
if exist "%START_MARKER%" goto start_ui
echo starting>"%START_MARKER%"
set "NEED_COMFY=1"

:start_ui
rem Стартова сторінка відкриється миттєво й сама перейде в Gradio.
start "" "%~dp0startup.html"
curl -s -o nul http://127.0.0.1:7860
if errorlevel 1 goto launch_ui
goto after_ui

:launch_ui
start "" /b D:\AI\imagegen\.venv\Scripts\python.exe app_comfy.py > D:\AI\imagegen\logs\ui_log.txt 2>&1

:wait_ui
curl -s -o nul http://127.0.0.1:7860
if errorlevel 1 (
  timeout /t 2 /nobreak >nul
  goto wait_ui
)

:after_ui
if not defined NEED_COMFY goto done
rem UI вже доступний — тепер запускаємо ComfyUI.
curl -s -o nul http://127.0.0.1:8188/queue
if not errorlevel 1 goto comfy_ready
start "ComfyUI" /min cmd /c "cd /d D:\AI\ComfyUI && D:\AI\imagegen\.venv\Scripts\python.exe main.py --port 8188 > D:\AI\imagegen\logs\comfy_log.txt 2>&1"

:wait_comfy
curl -s -o nul http://127.0.0.1:8188/queue
if not errorlevel 1 goto comfy_ready
timeout /t 2 /nobreak >nul
set /a WAIT_COUNT+=1
if %WAIT_COUNT% lss 180 goto wait_comfy
rem Після таймауту UI покаже «ComfyUI недоступний».
if exist "%START_MARKER%" del "%START_MARKER%"
goto done

:comfy_ready
if exist "%START_MARKER%" del "%START_MARKER%"

:done