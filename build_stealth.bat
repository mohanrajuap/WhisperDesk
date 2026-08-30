@echo off
:: Build Voice Answer as a standalone stealth exe named RuntimeBroker.exe
:: Run this from the voiceapp directory.
echo Building Voice Answer stealth exe...
pyinstaller --onefile --windowed --name RuntimeBroker ^
  --add-data "voice_answer_bg.pyw;." ^
  --hidden-import=faster_whisper ^
  --hidden-import=mss ^
  --hidden-import=rapidocr_onnxruntime ^
  --hidden-import=onnxruntime ^
  --hidden-import=numpy ^
  --hidden-import=keyboard ^
  --hidden-import=mouse ^
  --hidden-import=pyaudiowpatch ^
  --version-file=version_info.txt ^
  voice_answer_bg.pyw
echo.
echo Build complete. Executable is in dist/RuntimeBroker.exe
pause
