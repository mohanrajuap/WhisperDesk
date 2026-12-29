@echo off
setlocal EnableExtensions
title Stop Voice Answer and Screen Mirror
echo.
echo Stopping Voice Answer and Screen Mirror...
echo.

set /a FOUND=0
set /a KILLED=0
set /a FAILED=0

if not defined TEMP set "TEMP=%USERPROFILE%\AppData\Local\Temp"
set "PIDFILE=%TEMP%\voice_app_exe_stop_all_%RANDOM%.txt"
del "%PIDFILE%" >nul 2>&1

set "VA_PY=%~dp0main.py"
set "VA_EXE=%~dp0dist\VoiceAnswer.exe"
set "MIRROR_PY=%~dp0runtime_host.py"
set "MIRROR_EXE=%~dp0dist\RuntimeHost.exe"

powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; $vaPy=$env:VA_PY.Replace('/','\'); $vaExe=$env:VA_EXE.Replace('/','\'); $mPy=$env:MIRROR_PY.Replace('/','\'); $mExe=$env:MIRROR_EXE.Replace('/','\'); $procs=Get-CimInstance Win32_Process -ErrorAction Stop; $o=@('OK'); foreach ($p in $procs) { $ep=([string]$p.ExecutablePath).Replace('/','\'); $cmd=([string]$p.CommandLine).Replace('/','\'); $n=[string]$p.Name; $label=$null; if ($ep -and ($ep -ieq $vaExe)) { $label='VoiceAnswer' } elseif ((($n -ieq 'python.exe') -or ($n -ieq 'pythonw.exe')) -and $cmd -and ($cmd -like ('*' + $vaPy + '*'))) { $label='VoiceAnswer' } elseif ($ep -and ($ep -ieq $mExe)) { $label='ScreenMirror' } elseif ((($n -ieq 'python.exe') -or ($n -ieq 'pythonw.exe')) -and $cmd -and ($cmd -like ('*' + $mPy + '*'))) { $label='ScreenMirror' }; if ($label) { $o+=($p.ProcessId.ToString() + ' ' + $n + ' ' + $label) } }; $o | Set-Content -Encoding ASCII -LiteralPath '%PIDFILE%'" >nul 2>&1

if errorlevel 1 goto :nodetect
if not exist "%PIDFILE%" goto :nodetect

for /f "usebackq tokens=1,2,3" %%A in ("%PIDFILE%") do (
    if not "%%A"=="" if not "%%A"=="OK" (
        set /a FOUND+=1
        echo   Stopping %%C - %%B ^(PID %%A^)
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
    echo Neither Voice Answer nor Screen Mirror was running.
) else if %FAILED% GTR 0 (
    echo Found %FOUND% process^(es^) but failed to stop %FAILED%. Try running as administrator.
    goto :fail
) else (
    echo Done - stopped %KILLED% process^(es^).
)
goto :done

:fail
echo.
if /i not "%~1"=="--nopause" pause
exit /b 1

:nodetect
echo.
echo ERROR: could not detect processes - PowerShell is unavailable or blocked.
echo.
if /i not "%~1"=="--nopause" pause
exit /b 1

:done
echo.
if /i not "%~1"=="--nopause" pause
exit /b 0
