' NoFrame Studio - hidden tray launcher (legacy alias for desktop shortcuts)
Dim fso, appDir, py, script
Set fso = CreateObject("Scripting.FileSystemObject")
appDir = fso.GetParentFolderName(WScript.ScriptFullName)
py = fso.BuildPath(appDir, ".venv\Scripts\pythonw.exe")
script = fso.BuildPath(appDir, "fs_tray.py")

If Not fso.FileExists(py) Then
    MsgBox "Virtual environment not found:" & vbCrLf & py & vbCrLf & vbCrLf & _
           "Please run setup.bat first to install NoFrame Studio.", _
           vbExclamation, "NoFrame Studio"
    WScript.Quit 1
End If

CreateObject("WScript.Shell").Run """" & py & """ """ & script & """", 0, False
