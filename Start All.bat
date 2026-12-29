@echo off
setlocal EnableExtensions
cd /d "%~dp0"
echo Starting Voice Answer...
call "%~dp0Start Voice Answer.bat"
echo Starting Screen Mirror...
call "%~dp0Start Mirror.bat"
