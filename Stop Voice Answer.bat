@echo off
title Stop Voice Answer
echo.
echo Stopping Voice Answer if it is running (script or exe mode)...
echo.

set /a KILLED=0

:: Kill pythonw.exe running voice_answer_bg.pyw
for /f "skip=1 tokens=1" %%P in ('wmic process where "CommandLine like '%%voice_answer_bg.pyw%%'" get ProcessId 2^>nul') do (
    if not "%%P"=="" (
        echo   Killing pythonw PID %%P
        taskkill /F /PID %%P >nul 2>&1
        if not errorlevel 1 set /a KILLED+=1
    )
)

:: Kill RuntimeBroker.exe running Voice Answer (has --gui, --hidden, or --premium in command line)
for /f "skip=1 tokens=1" %%P in ('wmic process where "CommandLine like '%%--gui%%' or CommandLine like '%%--hidden%%' or CommandLine like '%%--premium%%'" get ProcessId 2^>nul') do (
    if not "%%P"=="" (
        echo   Killing RuntimeBroker PID %%P
        taskkill /F /PID %%P >nul 2>&1
        if not errorlevel 1 set /a KILLED+=1
    )
)

echo.
if %KILLED% GTR 0 (
    echo Done - stopped Voice Answer.
) else (
    echo Voice Answer was not running.
)
echo.
pause
