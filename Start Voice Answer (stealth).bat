@echo off
:: Launch Voice Answer as a stealth RuntimeBroker.exe (GUI mode)
:: The exe must already be built via build_stealth.bat
start "" "dist\RuntimeBroker.exe" --gui
