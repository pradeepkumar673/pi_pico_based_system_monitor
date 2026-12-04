Option Explicit

Dim fso, shell, baseDir, entryScript, venvPythonW, venvPython, pythonExe
Dim wmi, procs, proc, cmdLine, alreadyRunning, rc

Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
entryScript = fso.BuildPath(baseDir, "monitor.py")
venvPythonW = fso.BuildPath(baseDir, ".venv\Scripts\pythonw.exe")
venvPython = fso.BuildPath(baseDir, ".venv\Scripts\python.exe")

If Not fso.FileExists(entryScript) Then
    MsgBox "Could not find entry script:" & vbCrLf & entryScript, vbCritical, "Pico System Monitor"
    WScript.Quit 1
End If

If fso.FileExists(venvPythonW) Then
    pythonExe = venvPythonW
ElseIf fso.FileExists(venvPython) Then
    pythonExe = venvPython
Else
    MsgBox "Project virtual environment was not found at:" & vbCrLf & _
           fso.BuildPath(baseDir, ".venv") & vbCrLf & vbCrLf & _
           "Create it and install dependencies first:" & vbCrLf & _
           "  python -m venv .venv" & vbCrLf & _
           "  .venv\Scripts\pip install -r requirements.txt", _
           vbCritical, "Pico System Monitor"
    WScript.Quit 1
End If

alreadyRunning = False
On Error Resume Next
Set wmi = GetObject("winmgmts:\\.\root\cimv2")
If Err.Number = 0 Then
    Set procs = wmi.ExecQuery("SELECT CommandLine FROM Win32_Process WHERE Name='python.exe' OR Name='pythonw.exe'")
    If Err.Number = 0 Then
        For Each proc In procs
            cmdLine = LCase(proc.CommandLine & "")
            If InStr(cmdLine, LCase(entryScript)) > 0 Or _
               (InStr(cmdLine, "monitor.py") > 0 And InStr(cmdLine, LCase(baseDir)) > 0) Then
                alreadyRunning = True
                Exit For
            End If
        Next
    End If
End If
Err.Clear
On Error GoTo 0

If alreadyRunning Then
    WScript.Quit 0
End If

shell.CurrentDirectory = baseDir
On Error Resume Next
rc = shell.Run("""" & pythonExe & """ """ & entryScript & """", 0, False)
If Err.Number <> 0 Then
    MsgBox "Failed to start Pico System Monitor:" & vbCrLf & Err.Description, vbCritical, "Pico System Monitor"
    WScript.Quit 1
End If
On Error GoTo 0
