@echo off
title NoFrame Studio (Direct Launch)
set FS_ALLOW_NO_TRAY=1
start "ComfyUI (не закривати)" /min cmd /c "cd /d D:\AI\ComfyUI && D:\AI\imagegen\.venv\Scripts\python.exe main.py --port 8188"
echo Waiting for ComfyUI on :8188...
:wait
timeout /t 2 /nobreak >nul
curl -s -o nul http://127.0.0.1:8188 || goto wait
cd /d D:\AI\imagegen
.venv\Scripts\python.exe app_comfy.py
pause
