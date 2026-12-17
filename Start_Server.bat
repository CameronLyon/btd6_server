@echo off
setlocal
cd /d "%~dp0"
set "PY=%LOCALAPPDATA%\BTD6Server\venv\Scripts\python.exe"
if not exist "%PY%" goto setup
"%PY%" -B -c "import aiohttp, numpy, discord" >nul 2>&1
if not errorlevel 1 goto launch
:setup
call "%~dp0Setup.bat"
if errorlevel 1 goto failed
if not exist "%PY%" goto failed
:launch
"%PY%" -B server.py %*
if errorlevel 1 goto failed
exit /b 0
:failed
echo Startup failed. Check the error above and README.md.
pause
exit /b 1
