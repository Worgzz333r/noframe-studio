' Прихований запуск ComfyUI без вікна консолі.
' Викликається зі start_studio.bat: wscript.exe //nologo launch_comfy_hidden.vbs
' Ярлик -> filthy_studios.vbs ховає вікно самого .bat, але "start /min cmd" усередині
' створював НОВУ мінімізовану консоль у таскбарі. Run з intWindowStyle=0 не створює
' видимого вікна взагалі, а редірект > comfy_log.txt 2>&1 лишається на cmd
' (парсер прогресу fs_common читає саме цей файл).
CreateObject("WScript.Shell").Run "cmd /c ""cd /d D:\AI\ComfyUI && D:\AI\imagegen\.venv\Scripts\python.exe main.py --port 8188 --cache-none > D:\AI\imagegen\logs\comfy_log.txt 2>&1""", 0, False
