@echo off
setlocal EnableExtensions
title Stop Voice Answer
echo.
echo Stopping Voice Answer (D:\voice_app_exe)...
echo.

set /a FOUND=0
set /a KILLED=0
set /a FAILED=0

if not defined TEMP set "TEMP=%USERPROFILE%\AppData\Local\Temp"
set "PIDFILE=%TEMP%\voice_app_exe_stop_%RANDOM%.txt"
del "%PIDFILE%" >nul 2>&1

powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "$o=@('OK'); $o+=(Get-CimInstance Win32_Process).Where({($_.Name -eq 'VoiceAnswer.exe') -or (($_.Name -eq 'python.exe' -or $_.Name -eq 'pythonw.exe') -and ($_.CommandLine -like '*voice_app_exe*main.py*'))}).ForEach({$_.ProcessId.ToString() + ' ' + $_.Name}); $o | Set-Content -Encoding ASCII -LiteralPath '%PIDFILE%'" >nul 2>&1

if not exist "%PIDFILE%" goto :nodetect

for /f "usebackq tokens=1,2" %%A in ("%PIDFILE%") do (
    if not "%%A"=="" if not "%%A"=="OK" (
        set /a FOUND+=1
        echo   Stopping %%B ^(PID %%A^)
        taskkill /F /PID %%A >nul 2>&1
        if not errorlevel 1 (set /a KILLED+=1) else (set /a FAILED+=1)
    )
)
del "%PIDFILE%" >nul 2>&1

echo.
if %FOUND% EQU 0 (
    echo Voice Answer was not running.
) else if %FAILED% GTR 0 (
    echo Found %FOUND% process^(es^) but failed to stop %FAILED%. Try running as administrator.
) else (
    echo Done - stopped %KILLED% process^(es^).
)
goto :done

:nodetect
echo.
echo ERROR: could not detect processes - PowerShell is unavailable or blocked.
echo.
pause
exit /b 1

:done
echo.
pause
