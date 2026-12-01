@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
title Install daily sign-in task
echo ============================================
echo  Install daily sign-in scheduled task
echo ============================================
echo.

call "%~dp0_python.bat"
if not defined PYEXE (
  echo [ERROR] No working Python interpreter found.
  pause
  exit /b 1
)

%PYEXE% -X utf8 setup_task.py %*
set RC=%errorlevel%

echo.
echo ---- finished, exit code %RC% ----
pause
