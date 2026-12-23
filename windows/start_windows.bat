@echo off
setlocal
cd /d "%~dp0\.." || exit /b 1

if not exist ".venv\Scripts\python.exe" (
    echo [ERR] Virtual environment not found. Run windows\install_windows.bat first.
    exit /b 1
)

".venv\Scripts\python.exe" -X utf8 "windows\launch_windows.py"
exit /b %errorlevel%
