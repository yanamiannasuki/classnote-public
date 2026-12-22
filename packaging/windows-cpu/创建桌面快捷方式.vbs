Option Explicit
Dim shell, fso, root, q
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
root = fso.GetParentFolderName(WScript.ScriptFullName)
q = Chr(34)
shell.Run q & root & "\runtime\python\python.exe" & q & " " & q & root & "\bootstrap.py" & q & " --shortcut", 0, False
