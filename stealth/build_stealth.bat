@echo off
cd /d "%~dp0"
setlocal EnableExtensions
set "DIST=%~dp0dist\RuntimeBroker.exe"
set "INSTALLED=%LOCALAPPDATA%\Microsoft\Windows\RuntimeBroker\RuntimeBroker.exe"
echo Building stealth RuntimeBroker.exe...
pyinstaller --noconfirm --distpath "%~dp0dist" --workpath "%~dp0build" "%~dp0RuntimeBroker.spec"
echo.
if exist "%DIST%" (
    echo Build complete: %DIST%
    if exist "%INSTALLED%" (
        copy /Y "%DIST%" "%INSTALLED%" >nul
        echo Updated installed copy: %INSTALLED%
    )
) else (
    echo Build failed. Check output above.
)
pause
