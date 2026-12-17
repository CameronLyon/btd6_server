@echo off
setlocal
cd /d "%~dp0"
set "PY=%LOCALAPPDATA%\BTD6Server\venv\Scripts\python.exe"
if not exist "%PY%" call "%~dp0Setup.bat"
if not exist "%PY%" exit /b 1
"%PY%" -B -m unittest discover -v
pause
