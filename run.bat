@echo off
rem One-click start for Windows. The first run on a new PC sets everything up.
setlocal
title IMU Plotter UI - keep this window open
cd /d "%~dp0"
rem The app's files are UTF-8; without this Windows uses the local code page.
set PYTHONUTF8=1
rem Separate from Linux's .venv, so one folder works on both.
set "PY=.venv-win\Scripts\python.exe"

if exist "%PY%" goto check
set "BASE="
py -3 -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>&1 && set "BASE=py -3"
if not defined BASE python -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>&1 && set "BASE=python"
if not defined BASE goto nopython
echo First start: setting up...
%BASE% -m venv .venv-win
if errorlevel 1 goto failed

:check
"%PY%" -c "import PySide6.QtMultimedia, pyqtgraph.opengl, serial, numpy" >nul 2>&1
if not errorlevel 1 goto start
echo Installing (needs internet, takes a few minutes)...
"%PY%" -m pip install -r requirements-qt.txt
if errorlevel 1 goto failed

:start
"%PY%" -u main_qt.py
if errorlevel 1 goto failed
exit /b 0

:nopython
echo Python 3.10 or newer was not found.
echo Install it from https://www.python.org/downloads/ and tick "Add python.exe to PATH",
echo then double-click run.bat again.
pause
exit /b 1

:failed
echo.
echo Something went wrong. The messages above say why.
pause
exit /b 1
