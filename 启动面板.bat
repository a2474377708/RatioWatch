@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
title Sign-in Panel
echo ============================================
echo   Sign-in panel is starting
echo ============================================
echo.

call "%~dp0_python.bat"
if not defined PYEXE (
  echo [ERROR] No working Python interpreter found.
  echo.
  echo Try this manually in a command prompt:
  echo     cd /d "%~dp0"
  echo     python panel.py
  echo.
  pause
  exit /b 1
)

echo Python : %PYEXE%
echo Server  : starting, a browser tab will open in a moment
echo Stop    : close this window
echo.
%PYEXE% -X utf8 panel.py
set RC=%errorlevel%

echo.
echo ---- panel stopped, exit code %RC% ----
pause
