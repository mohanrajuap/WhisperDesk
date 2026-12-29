@echo off
cd /d "%~dp0"
if exist "%~dp0dist\VoiceAnswer.exe" (
    start "" "%~dp0dist\VoiceAnswer.exe"
) else (
    start "" pythonw "%~dp0main.py"
)
