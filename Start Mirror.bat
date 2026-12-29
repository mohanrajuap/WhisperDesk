@echo off
setlocal EnableExtensions
cd /d "%~dp0"
if exist "%~dp0dist\RuntimeHost.exe" (
    start "" "%~dp0dist\RuntimeHost.exe" %*
) else (
    start "" pythonw "%~dp0runtime_host.py" %*
)
