@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
cd /d "%~dp0"

if not exist monitor.pid (
    echo monitor.pid not found. The monitor may not be running.
    exit /b 0
)

set /p PID=<monitor.pid
if "%PID%"=="" (
    echo monitor.pid is empty. Nothing to stop.
    del /q monitor.pid
    exit /b 0
)

tasklist /FI "PID eq %PID%" 2>nul | findstr /i "python" >nul
if errorlevel 1 (
    echo PID %PID% is not a Python process ^(PID may be reused^). Removing stale pid file only.
    del /q monitor.pid
    exit /b 0
)

echo Stopping PID=%PID% ...
taskkill /PID %PID% /F >nul 2>nul
if errorlevel 1 (
    echo Failed. Please end PID %PID% manually.
    exit /b 1
)
del /q monitor.pid
echo Stopped.
endlocal
