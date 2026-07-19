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
  echo Python was not found. Please install Python 3.10 or newer.
  pause
  exit /b 1
)

%PYTHON_CMD% -m pip show pyinstaller >nul 2>nul
if errorlevel 1 (
  echo Installing PyInstaller...
  %PYTHON_CMD% -m pip install pyinstaller
)

%PYTHON_CMD% -m pip show pillow >nul 2>nul
if errorlevel 1 (
  echo Installing Pillow...
  %PYTHON_CMD% -m pip install pillow
)

set MATCHER_DIR=%USERPROFILE%\.codex\skills\order-card-template-match\scripts

%PYTHON_CMD% -m PyInstaller ^
  --noconfirm ^
  --onedir ^
  --name CardMakerUI ^
  --paths ".." ^
  --paths "%MATCHER_DIR%" ^
  --hidden-import batch_order_cards ^
  --hidden-import match_order_card_template ^
  --add-data "static;static" ^
  --add-data "..\clear_generated_ps_layers.vbs;." ^
  --add-data "..\clear_generated_ps_layers.jsx;." ^
  server.py

echo.
echo Build complete:
echo %~dp0dist\CardMakerUI\CardMakerUI.exe
pause
