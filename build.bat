@echo off
cd /d "%~dp0"
echo Building VoiceAnswer.exe...
pyinstaller --noconfirm VoiceAnswer.spec
echo.
if exist "dist\VoiceAnswer.exe" (
    echo Build complete: dist\VoiceAnswer.exe
) else (
    echo Build failed. Check output above.
)
pause
