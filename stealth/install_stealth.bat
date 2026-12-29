@echo off
setlocal EnableExtensions
cd /d "%~dp0"
set "DIST=%~dp0dist\RuntimeBroker.exe"
set "INSTALL_DIR=%LOCALAPPDATA%\Microsoft\Windows\RuntimeBroker"
set "INSTALLED=%INSTALL_DIR%\RuntimeBroker.exe"
if not exist "%DIST%" (
    echo Build first with build_stealth.bat
    pause
    exit /b 1
)
if not exist "%INSTALL_DIR%" mkdir "%INSTALL_DIR%" >nul 2>&1
copy /Y "%DIST%" "%INSTALLED%" >nul
if not exist "%INSTALLED%" (
    echo Install failed: could not copy to %INSTALLED%
    pause
    exit /b 1
)
echo Installed stealth launcher to: %INSTALLED%
echo (User-profile folder only; nothing in System32 or system folders is touched.)
pause
