@echo off
setlocal
cd /d "%~dp0"
py -3 -m venv .build-venv || exit /b 1
set "PYTHON=.build-venv\Scripts\python.exe"
"%PYTHON%" -m pip install -r requirements.txt pyinstaller || exit /b 1
"%PYTHON%" prepare_licenses.py %* || exit /b 1
"%PYTHON%" -m PyInstaller --noconfirm --clean --onefile --windowed --copy-metadata pyte --copy-metadata wcwidth --name Terminal-Log-Replayer putty_replay.py || exit /b 1
echo Ready: dist\Terminal-Log-Replayer.exe
