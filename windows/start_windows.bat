@echo off
setlocal
cd /d "%~dp0\.." || exit /b 1

if not exist ".venv\Scripts\python.exe" (
    echo [ERR] Virtual environment not found. Run windows\install_windows.bat first.
    exit /b 1
)

set "MIC_ARG="
if /i "%~1"=="--paused" set "MIC_ARG=--paused"
if /i "%~1"=="--live" set "MIC_ARG=--live"
".venv\Scripts\python.exe" -X utf8 "windows\launch_windows.py" %MIC_ARG%
exit /b %errorlevel%
