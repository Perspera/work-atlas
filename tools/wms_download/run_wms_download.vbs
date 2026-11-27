' WMS download hidden launcher (no console window)
Option Explicit
Dim shell, fso, base, bat, args, i, code, cmd, logFile, errNum, errDesc, lockDir, waited, stale
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
base = fso.GetParentFolderName(WScript.ScriptFullName)
bat = base & "\run_wms_download.bat"
args = ""
For i = 0 To WScript.Arguments.Count - 1
    args = args & " " & """" & WScript.Arguments(i) & """"
Next
If Not fso.FolderExists(base & "\logs") Then fso.CreateFolder base & "\logs"

' Serialize scheduled runs: a later task waits instead of colliding on task.log.
lockDir = base & "\logs\.launcher.lock"
waited = 0
Do
    If Not fso.FolderExists(lockDir) Then
        On Error Resume Next
        fso.CreateFolder lockDir
        If Err.Number = 0 Then
            On Error GoTo 0
            Exit Do
        End If
        Err.Clear
        On Error GoTo 0
    End If
    stale = False
    On Error Resume Next
    If fso.FolderExists(lockDir) Then
        stale = (DateDiff("s", fso.GetFolder(lockDir).DateLastModified, Now) > 900)
    End If
    On Error GoTo 0
    If stale Then
        On Error Resume Next
        fso.DeleteFolder lockDir, True
        On Error GoTo 0
    End If
    If waited >= 300 Then WScript.Quit 2
    WScript.Sleep 3000
    waited = waited + 3
Loop

cmd = "cmd.exe /c call """ & bat & """" & args

' Logging must never block the download: close the log file before running the batch.
On Error Resume Next
Set logFile = fso.OpenTextFile(base & "\logs\launcher.log", 8, True)
If Err.Number = 0 Then
    logFile.WriteLine Now & " args=" & args
    logFile.WriteLine Now & " cmd=" & cmd
    logFile.Close
End If
Err.Clear

shell.CurrentDirectory = base
code = shell.Run(cmd, 0, True)
errNum = Err.Number
errDesc = Err.Description
Err.Clear

Set logFile = fso.OpenTextFile(base & "\logs\launcher.log", 8, True)
If Err.Number = 0 Then
    logFile.WriteLine Now & " code=" & code & " err=" & errNum & " " & errDesc
    logFile.Close
End If
On Error Resume Next
fso.DeleteFolder lockDir, True
On Error GoTo 0
If errNum <> 0 Then WScript.Quit 1
WScript.Quit code
