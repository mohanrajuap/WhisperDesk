@echo off
rem Voice Answer with local hidden-from-capture GUI window.
rem The window is invisible to Teams/Zoom screen sharing and does not
rem appear in the taskbar. Control it with the hotkeys or its on-screen buttons.
rem   Right Ctrl hold = talk     Caps Lock hold = type
rem   Ctrl+Alt+R       = record toggle    Ctrl+Alt+Q = quit
rem   Ctrl+Alt+W       = show/hide PC window
cd /d "%~dp0"
start "" pythonw voice_answer_bg.pyw --gui
