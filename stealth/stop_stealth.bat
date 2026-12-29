@echo off
setlocal EnableExtensions
title Stop Stealth RuntimeBroker
echo.
echo Stopping stealth RuntimeBroker process...
echo.

rem Capture paths BEFORE delayed expansion so folders containing '!' stay intact.
if not defined USERPROFILE goto :noenv
set "APPDATA_F=%APPDATA%"
if not defined APPDATA_F set "APPDATA_F=%USERPROFILE%\AppData\Roaming"
set "LOCALAPPDATA_F=%LOCALAPPDATA%"
if not defined LOCALAPPDATA_F set "LOCALAPPDATA_F=%USERPROFILE%\AppData\Local"
if not defined APPDATA_F goto :noenv
if not defined LOCALAPPDATA_F goto :noenv
set "STEALTH_EXE=%~dp0dist\RuntimeBroker.exe"
set "STEALTH_EXE2=%LOCALAPPDATA_F%\Microsoft\Windows\RuntimeBroker\RuntimeBroker.exe"
if not defined TEMP set "TEMP=%USERPROFILE%\AppData\Local\Temp"
set "CACHE=%APPDATA_F%\Microsoft\Windows\Caches"
set "TMPDIR=%CACHE%\tmp"
set "PIDFILE=%CACHE%\rbroker.pid"
set "PIDFILE2=%CACHE%\rbroker_mirror.pid"
set "OLDPID1=%TEMP%\rbroker.pid"
set "OLDPID2=%TEMP%\rbroker_mirror.pid"
set "OUTFILE=%TEMP%\rbroker_stop_%RANDOM%.txt"
del "%OUTFILE%" >nul 2>&1

setlocal EnableDelayedExpansion
set /a FOUND=0
set /a KILLED=0
set /a FAILED=0

powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; $exe1=$env:STEALTH_EXE; $exe2=$env:STEALTH_EXE2; $pidVals=@(); foreach ($pf in @($env:PIDFILE, $env:PIDFILE2, $env:OLDPID1, $env:OLDPID2)) { if ($pf -and (Test-Path -LiteralPath $pf)) { $t=(Get-Content -LiteralPath $pf -ErrorAction SilentlyContinue | Select-Object -First 1); if ($t -match '^\d+$') { $pidVals+=[int]$t } } }; $procs=Get-CimInstance Win32_Process -ErrorAction Stop; $seen=@{}; $hits=@(); foreach ($p in $procs) { $n=[string]$p.Name; $allowed=(($n -ieq 'RuntimeBroker.exe') -or ($n -ieq 'python.exe') -or ($n -ieq 'pythonw.exe')); $hit=$false; if ($allowed) { $ep=[string]$p.ExecutablePath; $cmd=[string]$p.CommandLine; if ($ep -and (($ep -ieq $exe1) -or ($ep -ieq $exe2))) { $hit=$true }; if ($cmd -and (($cmd -match 'stealth_main\.py') -or ($cmd -match 'stealth[\\/]dist[\\/]RuntimeBroker\.exe'))) { $hit=$true }; if (($pidVals -contains $p.ProcessId) -and (($ep -ieq $exe1) -or ($ep -ieq $exe2) -or ($cmd -match 'stealth_main\.py'))) { $hit=$true } }; if ($hit -and -not $seen.ContainsKey($p.ProcessId)) { $seen[$p.ProcessId]=$true; $hits+=$p } }; $o=@('OK'); $hits | ForEach-Object { $o+=($_.ProcessId.ToString() + ' ' + $_.Name) }; $o | Set-Content -Encoding ASCII -LiteralPath $env:OUTFILE" >nul 2>&1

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
    del "%OLDPID1%" >nul 2>&1
    del "%OLDPID2%" >nul 2>&1
    rem PowerShell succeeded and no kill failed, so no stealth process is
    rem running: remove only our _MEI* extractions in the dedicated tmp
    rem folder (also clears stale ones after a crash), then the folder if
    rem empty. Never touch other files.
    if exist "%TMPDIR%" (
        for /d %%D in ("%TMPDIR%\_MEI*") do rmdir /S /Q "%%D" >nul 2>&1
        rmdir "%TMPDIR%" >nul 2>&1
        if exist "%TMPDIR%" (
            ping -n 2 127.0.0.1 >nul
            for /d %%D in ("%TMPDIR%\_MEI*") do rmdir /S /Q "%%D" >nul 2>&1
            rmdir "%TMPDIR%" >nul 2>&1
        )
    )
)
goto :report

:ps_fallback
echo PowerShell is unavailable or failed - refusing to kill by bare PID/image name
echo because Windows may reuse PIDs or run System32\RuntimeBroker.exe.
echo Close the process manually from Task Manager ^(Details tab^).
if exist "%PIDFILE%" type "%PIDFILE%"
if exist "%PIDFILE2%" type "%PIDFILE2%"
if exist "%OLDPID1%" type "%OLDPID1%"
if exist "%OLDPID2%" type "%OLDPID2%"
echo.
if /i not "%~1"=="--nopause" pause
exit /b 1

:noenv
echo ERROR: USERPROFILE/APPDATA is not defined; refusing to touch any paths.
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
