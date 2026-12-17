@echo off
setlocal
cd /d "%~dp0"
set "ENVROOT=%LOCALAPPDATA%\BTD6Server\venv"
set "PY=%ENVROOT%\Scripts\python.exe"
where uv.exe >nul 2>&1
if errorlevel 1 goto pip
if not exist "%PY%" uv venv --python 3.11 "%ENVROOT%"
if not exist "%PY%" exit /b 1
uv pip install --python "%PY%" -r requirements.txt
if errorlevel 1 exit /b 1
goto verify
:pip
if exist "%PY%" goto install
where py.exe >nul 2>&1
if errorlevel 1 goto python
py -3.11 -m venv "%ENVROOT%"
if exist "%PY%" goto install
:python
python -m venv "%ENVROOT%"
if not exist "%PY%" exit /b 1
:install
"%PY%" -m pip install -r requirements.txt
if errorlevel 1 exit /b 1
:verify
"%PY%" -B -c "import aiohttp, numpy, discord; print('Server dependencies ready.')"
exit /b %errorlevel%
