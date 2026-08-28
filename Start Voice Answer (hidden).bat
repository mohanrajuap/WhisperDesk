@echo off
rem Hidden launcher for Voice Answer: no window, no console, no taskbar entry.
rem Control it from the phone page (PHONE_URL.txt) and the hotkeys:
rem   Right Ctrl hold  = talk     Caps Lock hold = type
rem   Ctrl+Alt+R       = record toggle    Ctrl+Alt+W = show window again
rem   Ctrl+Alt+Q       = quit
cd /d "%~dp0"
start "" pythonw voice_answer_bg.pyw --hidden
