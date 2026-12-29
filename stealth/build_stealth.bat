@echo off
cd /d "%~dp0"
setlocal EnableExtensions
echo Building stealth RuntimeBroker.exe...
pyinstaller --noconfirm --distpath "%~dp0dist" --workpath "%~dp0build" "%~dp0RuntimeBroker.spec"
echo.
if exist "%~dp0dist\RuntimeBroker.exe" (
    echo Build complete: %~dp0dist\RuntimeBroker.exe
) else (
    echo Build failed. Check output above.
)
pause
