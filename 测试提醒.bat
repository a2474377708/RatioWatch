@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
title Notification preview

call "%~dp0_python.bat"
if not defined PYEXE (
  echo [ERROR] No working Python interpreter found.
  pause
  exit /b 1
)

echo Showing a sample notification card... (click it to close)
%PYEXE% -X utf8 notify.py --demo
echo.
pause
