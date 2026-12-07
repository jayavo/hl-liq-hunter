@echo off
rem Liquidation Desk - Windows launcher. Double-click to install (first time) and run in PAPER mode.
rem Add "demo" after the file name to run on a fake market instead: start-windows.bat demo
cd /d "%~dp0"
set PY=
where py >nul 2>nul
if %errorlevel%==0 (set "PY=py -3") else (set "PY=python")
%PY% --version >nul 2>nul
if not %errorlevel%==0 (
  echo Python is not installed. Get Python 3.12 from https://www.python.org/downloads/
  echo During install, tick "Add python.exe to PATH". Then run this file again.
  pause
  exit /b 1
)
if not exist .venv (
  echo First run: setting up, this takes a minute...
  %PY% -m venv .venv || goto :fail
  .venv\Scripts\python -m pip install -q --upgrade pip
  .venv\Scripts\python -m pip install -q -e .[dev] || goto :fail
  .venv\Scripts\python -m pytest -q || goto :fail
)
if not exist config.toml copy config.example.toml config.toml >nul
if /i "%1"=="demo" (
  .venv\Scripts\liqhunter run --demo -c config.toml
) else (
  .venv\Scripts\liqhunter run -c config.toml
)
pause
exit /b 0
:fail
echo Setup failed. Copy the text above and send it to Claude.
pause
exit /b 1
