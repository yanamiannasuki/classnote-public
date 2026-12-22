Option Explicit
Dim shell, fso, root, ps, q
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
root = fso.GetParentFolderName(WScript.ScriptFullName)
ps = shell.ExpandEnvironmentStrings("%SystemRoot%") & "\System32\WindowsPowerShell\v1.0\powershell.exe"
q = Chr(34)
shell.Run q & ps & q & " -NoLogo -NoProfile -ExecutionPolicy Bypass -File " & q & root & "\uninstall.ps1" & q, 0, False
