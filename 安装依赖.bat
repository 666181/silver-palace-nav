@echo off
chcp 65001 >nul
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" goto :pip_install
echo [1/2] Creating Python venv .venv ...
python -m venv .venv
if errorlevel 1 goto :fail
:pip_install
echo [2/2] Installing dependencies ...
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto :fail
echo.
echo Done! Now double-click start script or ROI selector.
pause
exit /b 0
:fail
echo.
echo Install failed. Please check Python installation and network.
pause
exit /b 1
