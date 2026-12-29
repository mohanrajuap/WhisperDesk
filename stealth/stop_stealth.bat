@echo off
setlocal EnableExtensions
title Stop Stealth Voice Answer
echo.
echo Stopping stealth RuntimeBroker process...
echo.

rem Capture paths BEFORE delayed expansion so folders containing '!' stay intact.
set "STEALTH_EXE=%~dp0dist\RuntimeBroker.exe"
if not defined TEMP set "TEMP=%USERPROFILE%\AppData\Local\Temp"
set "PIDFILE=%TEMP%\rbroker.pid"
set "PIDFILE2=%TEMP%\rbroker_mirror.pid"
set "OUTFILE=%TEMP%\rbroker_stop_%RANDOM%.txt"
del "%OUTFILE%" >nul 2>&1

setlocal EnableDelayedExpansion
set /a FOUND=0
set /a KILLED=0
set /a FAILED=0

powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; $exe=$env:STEALTH_EXE; $pidVals=@(); foreach ($pf in @($env:PIDFILE, $env:PIDFILE2)) { if ($pf -and (Test-Path -LiteralPath $pf)) { $t=(Get-Content -LiteralPath $pf -ErrorAction SilentlyContinue | Select-Object -First 1); if ($t -match '^\d+$') { $pidVals+=[int]$t } } }; $procs=Get-CimInstance Win32_Process -ErrorAction Stop; $seen=@{}; $hits=@(); foreach ($p in $procs) { $n=[string]$p.Name; $allowed=(($n -ieq 'RuntimeBroker.exe') -or ($n -ieq 'python.exe') -or ($n -ieq 'pythonw.exe')); $hit=$false; if ($allowed) { $ep=[string]$p.ExecutablePath; $cmd=[string]$p.CommandLine; if ($ep -and ($ep -ieq $exe)) { $hit=$true }; if ($cmd -and (($cmd -match 'stealth_main\.py') -or ($cmd -match 'stealth[\\/]dist[\\/]RuntimeBroker\.exe'))) { $hit=$true }; if (($pidVals -contains $p.ProcessId) -and (($ep -ieq $exe) -or ($cmd -match 'stealth_main\.py'))) { $hit=$true } }; if ($hit -and -not $seen.ContainsKey($p.ProcessId)) { $seen[$p.ProcessId]=$true; $hits+=$p } }; $o=@('OK'); $hits | ForEach-Object { $o+=($_.ProcessId.ToString() + ' ' + $_.Name) }; $o | Set-Content -Encoding ASCII -LiteralPath $env:OUTFILE" >nul 2>&1

if errorlevel 1 goto :ps_fallback
if not exist "%OUTFILE%" goto :ps_fallback

for /f "usebackq tokens=1,2" %%A in ("%OUTFILE%") do (
    if not "%%A"=="" if not "%%A"=="OK" (
        set /a FOUND+=1
        echo   Stopping %%B PID %%A
        taskkill /F /T /PID %%A >nul 2>&1
        if errorlevel 1 (
            tasklist /FI "PID eq %%A" /NH 2>nul | find "%%A" >nul
            if errorlevel 1 (set /a KILLED+=1) else (set /a FAILED+=1)
        ) else (
            set /a KILLED+=1
        )
    )
)
del "%OUTFILE%" >nul 2>&1
if !FAILED! EQU 0 (
    del "%PIDFILE%" >nul 2>&1
    del "%PIDFILE2%" >nul 2>&1
)
goto :report

:ps_fallback
echo PowerShell is unavailable - refusing to kill by bare PID/image name
echo because Windows may reuse PIDs or run System32\RuntimeBroker.exe.
echo Close the process manually from Task Manager ^(Details tab^).
if exist "%PIDFILE%" type "%PIDFILE%"
if exist "%PIDFILE2%" type "%PIDFILE2%"
echo.
if /i not "%~1"=="--nopause" pause
exit /b 1

:report
echo.
if !FOUND! EQU 0 (
    echo Stealth RuntimeBroker was not running.
) else if !FAILED! GTR 0 (
    echo Found !FOUND! process^(es^) but failed to stop !FAILED!. Try running as administrator.
    echo.
    if /i not "%~1"=="--nopause" pause
    exit /b 1
) else (
    echo Done - stopped !KILLED! process^(es^).
)
echo.
if /i not "%~1"=="--nopause" pause
exit /b 0
