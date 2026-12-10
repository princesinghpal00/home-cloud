' Home Cloud agent launcher: starts agent.ps1 from this folder, hidden (no console window)
Dim d : d = CreateObject("Scripting.FileSystemObject").GetParentFolderName(WScript.ScriptFullName)
CreateObject("WScript.Shell").Run "powershell.exe -NoProfile -STA -ExecutionPolicy Bypass -WindowStyle Hidden -File """ & d & "\agent.ps1""", 0, False
