@echo off
setlocal
cd /d "%~dp0"

echo ==================================================
echo   qual-coder Windows Launcher
echo ==================================================
echo.

set "PYTHON_CMD="

where py >nul 2>&1
if %errorlevel% neq 0 goto :try_python
py -3.12 -c "import sys; exit(0 if sys.version_info[:2] == (3, 12) else 1)" >nul 2>&1
if %errorlevel% neq 0 goto :try_python
set "PYTHON_CMD=py -3.12"
goto :run_launcher

:try_python
where python >nul 2>&1
if %errorlevel% neq 0 goto :no_python
python -c "import sys; exit(0 if sys.version_info[:2] == (3, 12) else 1)" >nul 2>&1
if %errorlevel% neq 0 goto :no_python
set "PYTHON_CMD=python"
goto :run_launcher

:no_python
echo [ERROR] Python 3.12 was not found on this computer.
echo.
echo Please install Python 3.12 and check "Add python.exe to PATH".
echo Opening the Python 3.12 download page in your browser...
echo   https://www.python.org/downloads/windows/
echo.
echo After installing Python 3.12, double-click start_windows.bat again.
echo.
start "" https://www.python.org/downloads/windows/
pause
endlocal & exit /b 1

:run_launcher
chcp 65001 >nul 2>&1
%PYTHON_CMD% "%~dp0scripts\launch_windows.py"
set "EXIT_CODE=%errorlevel%"
if %EXIT_CODE% neq 0 goto :launcher_failed
endlocal & exit /b 0

:launcher_failed
echo.
echo Launcher exited with error code %EXIT_CODE%.
pause
endlocal & exit /b %EXIT_CODE%
