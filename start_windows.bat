@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion

cd /d "%~dp0"

echo ==================================================
echo   qual-coder｜質性文本分析工具（Windows 啟動器）
echo ==================================================
echo.

REM 1. 尋找 Python 3.12（與 pyproject.toml requires-python=">=3.12,<3.13" 一致）
set "PYTHON_CMD="
where py >nul 2>&1
if %errorlevel%==0 (
    py -3.12 -c "import sys; exit(0 if sys.version_info[:2] == (3, 12) else 1)" >nul 2>&1
    if !errorlevel!==0 (
        set "PYTHON_CMD=py -3.12"
    )
)

if "%PYTHON_CMD%"=="" (
    where python >nul 2>&1
    if !errorlevel!==0 (
        python -c "import sys; exit(0 if sys.version_info[:2] == (3, 12) else 1)" >nul 2>&1
        if !errorlevel!==0 (
            set "PYTHON_CMD=python"
        )
    )
)

if "%PYTHON_CMD%"=="" (
    echo [找不到 Python 3.12]
    echo.
    echo 本工具目前需要 Python 3.12（不支援 3.11 以下或 3.13 以上）。
    echo 請先前往 Python 官方網站下載並安裝 Python 3.12：
    echo   https://www.python.org/downloads/windows/
    echo.
    echo 安裝時請務必勾選「Add python.exe to PATH」，安裝完成後再雙擊 start_windows.bat。
    echo.
    pause
    exit /b 1
)

for /f "delims=" %%v in ('%PYTHON_CMD% --version') do echo 偵測到 Python：%%v

REM 2. 建立虛擬環境 .venv
if not exist ".venv\Scripts\python.exe" (
    echo 首次啟動：正在建立本機虛擬環境 (.venv)...
    %PYTHON_CMD% -m venv .venv
    if !errorlevel! neq 0 (
        echo 建立 .venv 失敗，請確認 Python 3.12 已正確安裝。
        pause
        exit /b 1
    )
)

REM 3. 安裝套件
echo 正在確認與安裝套件（首次需要 1–2 分鐘，請稍候）...
.venv\Scripts\python.exe -m pip install --upgrade pip >nul 2>&1
.venv\Scripts\pip.exe install -e .
if %errorlevel% neq 0 (
    echo 套件安裝失敗，請確認網路連線後再試一次。
    pause
    exit /b 1
)

echo.
echo 正在啟動 qual-coder，瀏覽器將自動開啟 http://localhost:8501 ...
echo （要關閉工具時，直接關閉此視窗或按 Ctrl+C 即可）
echo.

set "PYTHONPATH=%~dp0src"
.venv\Scripts\streamlit.exe run "%~dp0app.py" --server.headless false
if %errorlevel% neq 0 (
    echo.
    echo 程式異常結束。
    pause
)
endlocal
