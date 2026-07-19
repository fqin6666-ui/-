@echo off
setlocal
set PYTHONUTF8=1
cd /d "%~dp0"
set "PYTHON_CMD="
py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
if not errorlevel 1 set "PYTHON_CMD=py -3"
if not defined PYTHON_CMD (
  python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
  if not errorlevel 1 set "PYTHON_CMD=python"
)
if not defined PYTHON_CMD (
  echo Python was not found. Please install Python 3.10 or newer and try again.
  pause
  exit /b 1
)
set "CARD_MAKER_UI_PORT=8766"
start "" "http://127.0.0.1:8766"
%PYTHON_CMD% server.py
pause
