@echo off
rem Builds the standalone IMU Plotter UI.exe (run run.bat once before this).
rem It goes to ..\output if that folder exists, else to dist. Profiles there are kept.
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
set "OUT=dist"
if exist "..\output\" set "OUT=..\output"
set "PY=.venv-win\Scripts\python.exe"
if not exist "%PY%" (
    echo Run run.bat once first, it installs what is needed.
    exit /b 1
)
"%PY%" -m pip install -q pyinstaller==6.16.0 || exit /b 1
"%PY%" -m PyInstaller --noconfirm --clean --onefile --windowed --name "IMU Plotter UI" --distpath "%OUT%" ^
    --python-option "X utf8=1" ^
    --add-data "profiles\*.json;profiles" ^
    --exclude-module tkinter ^
    main_qt.py || (
    echo Failed. If the app is open, close it and try again.
    exit /b 1
)
echo Built: %OUT%\IMU Plotter UI.exe
