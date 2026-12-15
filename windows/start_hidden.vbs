' Launches mw2garmin headlessly using .venv\Scripts\pythonw.exe (no console window).
' Any command-line arguments passed to this script are forwarded to sync_daemon.py.
Option Explicit

Dim fso, shell, scriptDir, repoDir, pythonw, daemonScript, args, i, cmd
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
repoDir = fso.GetParentFolderName(scriptDir)
pythonw = fso.BuildPath(repoDir, ".venv\Scripts\pythonw.exe")
daemonScript = fso.BuildPath(repoDir, "sync_daemon.py")

If Not fso.FileExists(pythonw) Then
    MsgBox "Virtual environment not found at: " & pythonw & vbCrLf & "Run windows\setup.bat first.", vbCritical, "mw2garmin"
    WScript.Quit 1
End If

args = ""
For i = 0 To WScript.Arguments.Count - 1
    args = args & " """ & Replace(WScript.Arguments(i), """", """""") & """"
Next

shell.CurrentDirectory = repoDir
cmd = """" & pythonw & """ """ & daemonScript & """" & args
shell.Run cmd, 0, False
