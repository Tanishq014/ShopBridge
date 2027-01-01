@echo off
setlocal

set "APP_DIR=C:\Users\HP\Desktop\s2"
if exist "%~dp0.venv\Scripts\pythonw.exe" set "APP_DIR=%~dp0"
if "%APP_DIR:~-1%"=="\" set "APP_DIR=%APP_DIR:~0,-1%"

if not exist "%APP_DIR%\.venv\Scripts\pythonw.exe" (
    echo ERROR: ShopBridge virtual environment not found in "%APP_DIR%".
    pause
    exit /b 1
)

start "" /D "%APP_DIR%" "%APP_DIR%\.venv\Scripts\pythonw.exe" -m app.desktop_launcher %*
exit /b 0
