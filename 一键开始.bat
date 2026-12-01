@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
title Daily sign-in and price watcher

call "%~dp0_python.bat"
if not defined PYEXE (
  echo [ERROR] Python 3.9+ not found on this machine.
  echo         Install it from https://www.python.org/downloads/
  echo         and tick "Add python.exe to PATH" during setup.
  pause
  exit /b 1
)

if not exist "config.json" (
  echo First run - please fill in your accounts.
  echo.
  %PYEXE% -X utf8 app.py setup
  echo.
)

%PYEXE% -X utf8 app.py
echo.
echo ---- done ----
pause
