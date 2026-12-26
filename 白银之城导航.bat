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
".venv\Scripts\python.exe" -c "import cv2, numpy, mss, aiohttp, segno, PIL, tkinter" >nul 2>&1
if errorlevel 1 goto install_deps
goto launch_app

:install_deps
echo [Silver Palace Nav] Required packages are missing.
choice /C YN /M "Install or repair the required packages from PyPI now?"
if errorlevel 2 exit /b 1
".venv\Scripts\python.exe" -m pip install -r requirements.txt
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
