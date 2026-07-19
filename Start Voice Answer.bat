@echo off
rem Double-click launcher for Voice Answer (no console stays open).
cd /d "%~dp0"
start "" pythonw voice_answer_bg.pyw
