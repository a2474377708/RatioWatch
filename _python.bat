@echo off
rem Sets PYEXE to a working Python interpreter.
rem Do NOT test with "where py": the WindowsApps py.exe stub exists on PATH
rem but fails with "the system cannot execute the specified program".
set "PYEXE="

for /d %%D in ("%USERPROFILE%\.workbuddy\binaries\python\versions\*") do (
  if exist "%%D\python.exe" (
    "%%D\python.exe" -c "import sys" >nul 2>nul
    if not errorlevel 1 set "PYEXE=%%D\python.exe"
  )
)
if defined PYEXE exit /b 0

python -c "import sys" >nul 2>nul
if not errorlevel 1 (
  set "PYEXE=python"
  exit /b 0
)

py -3 -c "import sys" >nul 2>nul
if not errorlevel 1 (
  set "PYEXE=py -3"
  exit /b 0
)

exit /b 1
