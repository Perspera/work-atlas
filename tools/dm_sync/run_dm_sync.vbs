' DM sync hidden launcher (no console window)
' Windows Task Scheduler calls this wrapper; the scheduler itself owns the run lock.
Option Explicit
Dim shell, fso, base, repo, python, config, cmd, code, errNum, errDesc, logFile
Dim envProc, envUser, syncToken
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
base = fso.GetParentFolderName(WScript.ScriptFullName)
repo = fso.GetParentFolderName(fso.GetParentFolderName(base))
python = "F:\APP\dev_env\anaconda3\python.exe"
If Not fso.FileExists(python) Then python = shell.ExpandEnvironmentStrings("%LOCALAPPDATA%\Programs\Python\Python313\python.exe")
If Not fso.FileExists(python) Then python = "python.exe"
config = base & "\scheduler.json"
If Not fso.FolderExists(base & "\logs") Then fso.CreateFolder base & "\logs"

' Task Scheduler may have started before DM_SYNC_TOKEN was written to the user
' environment. Read the user value explicitly; never write it to the log/cmd.
On Error Resume Next
Set envProc = shell.Environment("PROCESS")
If Len(envProc("DM_SYNC_TOKEN")) = 0 Then
    Set envUser = shell.Environment("USER")
    syncToken = envUser("DM_SYNC_TOKEN")
    If Err.Number = 0 And Len(syncToken) > 0 Then envProc("DM_SYNC_TOKEN") = syncToken
End If
Err.Clear
On Error GoTo 0

cmd = """" & python & """ -m tools.dm_sync.scheduler run --config """ & config & """ --legacy"

On Error Resume Next
Set logFile = fso.OpenTextFile(base & "\logs\launcher.log", 8, True)
If Err.Number = 0 Then
    logFile.WriteLine Now & " start cmd=" & cmd
    logFile.Close
End If
Err.Clear
On Error GoTo 0

shell.CurrentDirectory = repo
errNum = 0
On Error Resume Next
code = shell.Run(cmd, 0, True)
errNum = Err.Number
errDesc = Err.Description
On Error GoTo 0

On Error Resume Next
Set logFile = fso.OpenTextFile(base & "\logs\launcher.log", 8, True)
If Err.Number = 0 Then
    logFile.WriteLine Now & " exit code=" & code & " err=" & errNum & " " & errDesc
    logFile.Close
End If
On Error GoTo 0
If errNum <> 0 Then WScript.Quit 1
If IsEmpty(code) Then WScript.Quit 1
WScript.Quit CLng(code)
