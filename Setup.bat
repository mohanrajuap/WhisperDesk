@echo off
setlocal EnableExtensions
title Voice Answer - Setup ^& Test
cd /d "%~dp0"

echo.
echo ============================================================
echo   Voice Answer - Setup, Dependency Installer ^& Self-Test
echo ============================================================
echo.

rem Locate Python (prefer python on PATH, fall back to py -3 launcher)
set "PYCMD="
where python >nul 2>&1
if not errorlevel 1 (
    set "PYCMD=python"
) else (
    where py >nul 2>&1
    if not errorlevel 1 set "PYCMD=py -3"
)

if "%PYCMD%"=="" (
    echo [FAIL] Python was not found on this system.
    echo.
    echo Please install Python 3.10 or newer from:
    echo   https://www.python.org/downloads/
    echo.
    echo IMPORTANT: Check "Add Python to PATH" during installation,
    echo then double-click Setup.bat again.
    echo.
    pause
    exit /b 1
)

echo Using interpreter: %PYCMD%
%PYCMD% --version
echo.

rem Step 1: Check and install any missing required packages + run full test suite
%PYCMD% "%~dp0setup_check.py" --install --test
set "RC=%ERRORLEVEL%"

echo.
if %RC% EQU 0 (
    echo Setup complete! You can now double-click "Start Voice Answer.bat" ^(or "Start All.bat"^) to launch.
) else (
    echo Setup finished with errors ^(exit code %RC%^). Review the output above.
)
echo.
pause
exit /b %RC%
