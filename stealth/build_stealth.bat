@echo off
cd /d "%~dp0"
setlocal EnableExtensions
if not defined USERPROFILE goto :noenv
set "LOCALAPPDATA_F=%LOCALAPPDATA%"
if not defined LOCALAPPDATA_F set "LOCALAPPDATA_F=%USERPROFILE%\AppData\Local"
set "DIST=%~dp0dist\RuntimeBroker.exe"
set "INSTALLED=%LOCALAPPDATA_F%\Microsoft\Windows\RuntimeBroker\RuntimeBroker.exe"
echo Building stealth RuntimeBroker.exe...
pyinstaller --noconfirm --distpath "%~dp0dist" --workpath "%~dp0build" "%~dp0RuntimeBroker.spec"
if errorlevel 1 (
    echo Build failed: pyinstaller returned an error. Existing dist exe was not updated.
    pause
    exit /b 1
)
echo.
if not exist "%DIST%" (
    echo Build failed: %DIST% was not created.
    pause
    exit /b 1
)
echo Build complete: %DIST%
if exist "%INSTALLED%" (
    copy /Y "%DIST%" "%INSTALLED%" >nul
    if errorlevel 1 (
        echo Failed to update installed copy: %INSTALLED%
        pause
        exit /b 1
    )
    echo Updated installed copy: %INSTALLED%
)
pause
exit /b 0

:noenv
echo ERROR: USERPROFILE is not defined; refusing to guess install paths.
pause
exit /b 1
