' NoFrame Studio - hidden tray launcher (no console window)
Dim fso, sh, appDir, py, script, splash, showSplash, i, setupOk, sitePkg, depsOk
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
appDir = fso.GetParentFolderName(WScript.ScriptFullName)
py = fso.BuildPath(appDir, ".venv\Scripts\pythonw.exe")
script = fso.BuildPath(appDir, "fs_tray.py")
splash = fso.BuildPath(appDir, "startup.html")
setupOk = fso.BuildPath(appDir, ".venv\.setup_ok")
sitePkg = fso.BuildPath(appDir, ".venv\Lib\site-packages")

If Not fso.FileExists(py) Then
    MsgBox "Virtual environment not found:" & vbCrLf & py & vbCrLf & vbCrLf & _
           "Please run setup.bat first to install NoFrame Studio.", _
           vbExclamation, "NoFrame Studio"
    WScript.Quit 1
End If

If fso.FileExists(setupOk) Then
    depsOk = True
Else
    depsOk = fso.FileExists(fso.BuildPath(sitePkg, "pystray\__init__.py")) And _
             fso.FileExists(fso.BuildPath(sitePkg, "fastapi\__init__.py")) And _
             fso.FileExists(fso.BuildPath(sitePkg, "uvicorn\__init__.py")) And _
             fso.FileExists(fso.BuildPath(sitePkg, "PIL\__init__.py"))
End If
If Not depsOk Then
    MsgBox "NoFrame Studio UI dependencies are incomplete or not installed in .venv." & vbCrLf & vbCrLf & _
           "Please run setup.bat first to install NoFrame Studio.", _
           vbExclamation, "NoFrame Studio"
    WScript.Quit 1
End If

showSplash = False
For i = 0 To WScript.Arguments.Count - 1
    If LCase(WScript.Arguments(i)) = "--splash" Then
        showSplash = True
    End If
Next

If showSplash Then
    sh.Environment("PROCESS")("FS_STARTUP_BROWSER") = "1"
    If fso.FileExists(splash) Then
        sh.Run """" & splash & """", 1, False
    End If
End If

sh.Run """" & py & """ """ & script & """", 0, False
