' Filthy Studios — прихований запуск трей-менеджера (без вікон консолі)
' Клік на робочому столі веде сюди: wscript.exe filthy_studios.vbs
' Запускає fs_tray.py через pythonw (без консолі) і відразу виходить.
Dim py : py = "D:\AI\imagegen\.venv\Scripts\pythonw.exe"
Dim script : script = "D:\AI\imagegen\fs_tray.py"
CreateObject("WScript.Shell").Run """" & py & """ """ & script & """", 0, False
