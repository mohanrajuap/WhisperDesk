@echo off
rem Screen Mirror - share this PC's screen + audio on your Wi-Fi (standalone).
rem A tray icon labelled "Screen Mirror - ACTIVE" stays in the notification
rem area while sharing; its menu has Copy URL / Show URL in Notepad / Stop.
rem The address (ip:port) is written to MIRROR_URL.txt. Use stop_mirror.bat
rem to stop it from a file, or choose "Stop sharing" on the tray icon.
rem The phone page has a "Tap to hear PC audio" button (browsers need a tap
rem before they allow sound). Audio is on by default; --no-audio disables it.
rem Options: mirror.bat --port 8700 --monitor 1 --quality 70 --fps 8 --max-width 1600
rem          mirror.bat --show-url   (also opens MIRROR_URL.txt in Notepad)
rem          mirror.bat --no-audio   (screen only)
cd /d "%~dp0"
start "" pythonw mirror_server.pyw %*
