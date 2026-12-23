@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" goto :no_venv
".venv\Scripts\python.exe" -m tracker.server
echo.
echo Server exited.
pause
exit /b 0
:no_venv
echo Missing .venv - please run install bat first.
pause
exit /b 1
