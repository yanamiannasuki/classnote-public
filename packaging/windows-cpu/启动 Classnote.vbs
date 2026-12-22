Option Explicit
Dim shell, fso, root, python, script, q
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
root = fso.GetParentFolderName(WScript.ScriptFullName)
python = root & "\runtime\python\python.exe"
script = root & "\bootstrap.py"
q = Chr(34)
If Not fso.FileExists(python) Then
  MsgBox "Bundled Python was not found. Extract the entire archive first.", 16, "Classnote"
  WScript.Quit 1
End If
shell.Run q & python & q & " " & q & script & q, 0, False
