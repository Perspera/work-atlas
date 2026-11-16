' WMS download hidden launcher (no console window)
Option Explicit
Dim shell, fso, base, bat, args, i, code, cmd, logFile, errNum, errDesc
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
base = fso.GetParentFolderName(WScript.ScriptFullName)
bat = base & "\run_wms_download.bat"
args = ""
For i = 0 To WScript.Arguments.Count - 1
    args = args & " " & """" & WScript.Arguments(i) & """"
Next
If Not fso.FolderExists(base & "\logs") Then fso.CreateFolder base & "\logs"
cmd = "cmd.exe /c call """ & bat & """" & args
Set logFile = fso.OpenTextFile(base & "\logs\launcher.log", 8, True)
logFile.WriteLine Now & " args=" & args
logFile.WriteLine Now & " cmd=" & cmd
On Error Resume Next
shell.CurrentDirectory = base
code = shell.Run(cmd, 0, True)
errNum = Err.Number
errDesc = Err.Description
logFile.WriteLine Now & " code=" & code & " err=" & errNum & " " & errDesc
logFile.Close
On Error GoTo 0
If errNum <> 0 Then WScript.Quit 1
WScript.Quit code
