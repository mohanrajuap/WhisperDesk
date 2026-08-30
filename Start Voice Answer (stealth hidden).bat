@echo off
:: Launch Voice Answer as a stealth RuntimeBroker.exe (fully hidden mode)
:: No windows shown — control via phone web UI or hotkeys
:: The exe must already be built via build_stealth.bat
start "" "dist\RuntimeBroker.exe" --hidden
