@echo off
setlocal EnableExtensions
title Stop Screen Mirror
echo.
echo Stopping Screen Mirror (D:\voice_app_exe)...
echo.

set /a FOUND=0
set /a KILLED=0
set /a FAILED=0

if not defined TEMP set "TEMP=%USERPROFILE%\AppData\Local\Temp"
set "PIDFILE=%TEMP%\voice_app_exe_mirror_stop_%RANDOM%.txt"
del "%PIDFILE%" >nul 2>&1

set "MIRROR_PY=%~dp0runtime_host.py"
set "MIRROR_EXE=%~dp0dist\RuntimeHost.exe"

powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "$py=$env:MIRROR_PY; $exe=$env:MIRROR_EXE; $o=@('OK'); foreach ($p in (Get-CimInstance Win32_Process)) { $ep=[string]$p.ExecutablePath; $cmd=[string]$p.CommandLine; $n=[string]$p.Name; $hit=$false; if ($ep -and ($ep -ieq $exe)) { $hit=$true }; if ((($n -ieq 'python.exe') -or ($n -ieq 'pythonw.exe')) -and $cmd -and ($cmd -like ('*' + $py + '*'))) { $hit=$true }; if ($hit) { $o+=($p.ProcessId.ToString() + ' ' + $n) } }; $o | Set-Content -Encoding ASCII -LiteralPath '%PIDFILE%'" >nul 2>&1

if not exist "%PIDFILE%" goto :nodetect

for /f "usebackq tokens=1,2" %%A in ("%PIDFILE%") do (
    if not "%%A"=="" if not "%%A"=="OK" (
        set /a FOUND+=1
        echo   Stopping %%B ^(PID %%A^)
        taskkill /F /PID %%A >nul 2>&1
        if errorlevel 1 (
            tasklist /FI "PID eq %%A" /NH 2>nul | find "%%A" >nul
            if errorlevel 1 (set /a KILLED+=1) else (set /a FAILED+=1)
        ) else (
            set /a KILLED+=1
        )
    )
)
del "%PIDFILE%" >nul 2>&1

echo.
if %FOUND% EQU 0 (
    echo Screen Mirror was not running.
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
