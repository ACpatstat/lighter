Set WshShell = CreateObject("WScript.Shell")
Set FSO = CreateObject("Scripting.FileSystemObject")
AppDir = FSO.GetParentFolderName(WScript.ScriptFullName)
WshShell.Run Chr(34) & AppDir & "\launch_lighter.bat" & Chr(34), 0, False
