@echo off
chcp 65001 >nul
cd /d "%~dp0"

if exist ".venv\Scripts\pythonw.exe" goto check_deps
echo [Silver Palace Nav] First run: creating Python virtual environment...
where python >nul 2>&1
if errorlevel 1 goto no_python
python -m venv .venv
if errorlevel 1 goto venv_fail
goto install_deps

:check_deps
".venv\Scripts\python.exe" -c "import cv2, aiohttp, segno, PIL" >nul 2>&1
if errorlevel 1 goto install_deps
goto launch_app

:install_deps
echo [Silver Palace Nav] Installing required packages (one-time setup)...
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\pip.exe" install -r requirements.txt
if errorlevel 1 goto pip_fail
goto launch_app

:launch_app
start "" ".venv\Scripts\pythonw.exe" -m tracker.desktop_app
exit /b 0

:no_python
echo.
echo [Error] Python 3.10+ not found in PATH.
echo Please install Python from https://www.python.org/downloads/ and check Add Python to PATH.
pause
exit /b 1

:venv_fail
echo [Error] Failed to create .venv.
pause
exit /b 1

:pip_fail
echo [Error] Package installation failed. Please check network connection and retry.
pause
exit /b 1
