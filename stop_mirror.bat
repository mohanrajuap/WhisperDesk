@echo off
setlocal EnableExtensions
title Stop Screen Mirror
echo.
echo Stopping Screen Mirror if it is running...
echo.

set /a FOUND=0

rem Detection uses PowerShell (wmic.exe was removed from Windows 11 24H2+).
rem The process name is checked first, so only python/pythonw running
rem mirror_server.pyw is matched - nothing else on the PC.
if not defined TEMP set "TEMP=%USERPROFILE%\AppData\Local\Temp"
set "PIDFILE=%TEMP%\mirror_stop_%RANDOM%.txt"
del "%PIDFILE%" >nul 2>&1

powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "$o=@('OK'); $o+=(Get-CimInstance Win32_Process).Where({($_.Name -eq 'python.exe' -or $_.Name -eq 'pythonw.exe') -and $_.CommandLine -like '*mirror_server.pyw*'}).ForEach({$_.ProcessId.ToString()}); $o | Set-Content -Encoding ASCII -LiteralPath '%PIDFILE%'" >nul 2>&1

if not exist "%PIDFILE%" goto :nodetect

for /f "usebackq delims=" %%P in ("%PIDFILE%") do (
    if not "%%P"=="" if not "%%P"=="OK" (
        set /a FOUND+=1
        echo   Killing PID %%P
        taskkill /F /PID %%P >nul 2>&1
    )
)
del "%PIDFILE%" >nul 2>&1

echo.
if %FOUND% EQU 0 (
    echo Screen Mirror was not running.
) else (
    echo Done - stopped Screen Mirror ^(%FOUND% process^(es^)^).
)
goto :done

:nodetect
echo.
echo ERROR: could not detect processes - PowerShell is unavailable or blocked.
echo.

:done
echo.
pause
