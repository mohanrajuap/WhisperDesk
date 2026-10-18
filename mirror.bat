@echo off
rem Screen Mirror - share this PC's screen + audio on your Wi-Fi (standalone).
rem Runs in the background with no tray icon and no window; the address
rem (ip:port) is written to MIRROR_URL.txt. Stop it with stop_mirror.bat.
rem The phone page has a "Tap to hear PC audio" button (browsers need a tap
rem before they allow sound). Audio is on by default; --no-audio disables it.
rem Options: mirror.bat --port 8700 --monitor 1 --quality 70 --fps 8 --max-width 1600
rem          mirror.bat --show-url   (opens MIRROR_URL.txt in Notepad at startup)
rem          mirror.bat --no-audio   (screen only)
rem          mirror.bat --tray       (show the optional tray icon + menu)
rem          mirror.bat --window     (small on-screen indicator window)
cd /d "%~dp0"
start "" pythonw mirror_server.pyw %*
