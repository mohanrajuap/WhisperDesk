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
echo.
if exist "%DIST%" (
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
) else (
    echo Build failed. Check output above.
    pause
    exit /b 1
)
pause
exit /b 0

:noenv
echo ERROR: USERPROFILE is not defined; refusing to guess install paths.
pause
exit /b 1
