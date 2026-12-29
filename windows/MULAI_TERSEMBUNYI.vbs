Set fso = CreateObject("Scripting.FileSystemObject")
folder = fso.GetParentFolderName(WScript.ScriptFullName)
Set sh = CreateObject("Wscript.Shell")
sh.CurrentDirectory = folder
sh.Run "cmd /c """ & folder & "\JALANKAN_MESIN.bat""", 0, False
