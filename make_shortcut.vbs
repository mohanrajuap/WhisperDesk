' Creates a "Voice Answer" shortcut on the current user's Desktop.
' Portable: uses this script's own folder - no hardcoded paths, works for
' anyone who clones the repo. Double-click it once, or run:
'     cscript //nologo make_shortcut.vbs
Set fso = CreateObject("Scripting.FileSystemObject")
Set ws  = CreateObject("WScript.Shell")

appDir  = fso.GetParentFolderName(WScript.ScriptFullName)
app     = appDir & "\voice_answer_bg.pyw"
desktop = ws.SpecialFolders("Desktop")

Set s = ws.CreateShortcut(desktop & "\Voice Answer.lnk")
' Target the .pyw directly: Windows runs it with its associated launcher
' (pythonw), so there's no console window and no hardcoded Python path.
s.TargetPath       = app
s.WorkingDirectory = appDir
s.Description       = "Voice Answer - offline system-audio/text to local LLM"
s.Save

WScript.Echo "Created shortcut: " & desktop & "\Voice Answer.lnk"
