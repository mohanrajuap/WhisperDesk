@echo off
setlocal EnableExtensions
title Stop Voice Answer
echo.
echo Stopping Voice Answer if it is running (script or exe mode)...
echo.

set /a FOUND=0
set /a KILLED=0
set /a FAILED=0

rem wmic.exe was removed from Windows 11 24H2+, so process detection uses
rem PowerShell (bundled with Windows 10/11). Get-CimInstance reads each
rem process's command line. The process NAME is always checked first, so
rem this script can never match itself, its own helper process, or the
rem Windows system RuntimeBroker.exe (which never has --gui/--hidden/--premium).
rem   - python.exe / pythonw.exe running voice_answer_bg.pyw (any launch mode)
rem   - the stealth build RuntimeBroker.exe started with --gui / --hidden / --premium
if not defined TEMP set "TEMP=%USERPROFILE%\AppData\Local\Temp"
set "PIDFILE=%TEMP%\voice_answer_stop_%RANDOM%.txt"
del "%PIDFILE%" >nul 2>&1

powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "$o=@('OK'); $o+=(Get-CimInstance Win32_Process).Where({($_.Name -eq 'python.exe' -or $_.Name -eq 'pythonw.exe') -and $_.CommandLine -like '*voice_answer_bg.pyw*'}).ForEach({$_.ProcessId.ToString() + ' ' + $_.Name}); $o+=(Get-CimInstance Win32_Process).Where({$_.Name -eq 'RuntimeBroker.exe' -and ($_.CommandLine -like '*--gui*' -or $_.CommandLine -like '*--hidden*' -or $_.CommandLine -like '*--premium*')}).ForEach({$_.ProcessId.ToString() + ' ' + $_.Name}); $o | Set-Content -Encoding ASCII -LiteralPath '%PIDFILE%'" >nul 2>&1

if not exist "%PIDFILE%" goto :nodetect

for /f "usebackq tokens=1,2" %%A in ("%PIDFILE%") do (
    if not "%%A"=="" if not "%%A"=="OK" (
        set /a FOUND+=1
        echo   Killing %%B PID %%A
        taskkill /F /PID %%A >nul 2>&1
        if not errorlevel 1 (set /a KILLED+=1) else (set /a FAILED+=1)
    )
)
del "%PIDFILE%" >nul 2>&1

echo.
if %FOUND% EQU 0 (
    echo Voice Answer was not running.
) else if %FAILED% GTR 0 (
    echo Found %FOUND% Voice Answer process^(es^) but failed to stop %FAILED% of them.
    echo Try running this script as administrator.
) else (
    echo Done - stopped Voice Answer ^(%KILLED% process^(es^)^).
)
goto :done

:nodetect
echo.
echo ERROR: could not detect processes - PowerShell is unavailable or blocked.
echo PowerShell is required to find Voice Answer processes (wmic was removed
echo from Windows 11 24H2+).
echo.
pause
exit /b 1

:done
echo.
pause
