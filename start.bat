@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8

rem If something is already listening on 47823, the monitor is running.
for /f "tokens=5" %%p in ('netstat -aon ^| findstr ":47823" ^| findstr "LISTENING"') do (
    echo Monitor already running, PID=%%p
    exit /b 0
)

where pythonw.exe >nul 2>nul
if errorlevel 1 (
    echo pythonw.exe not found in PATH. Add Python to PATH and retry.
    exit /b 1
)

start "" pythonw.exe "%~dp0monitor.py"
ping -n 4 127.0.0.1 >nul

if exist monitor.pid (
    set /p PID=<monitor.pid
    echo Started, PID=!PID!
    echo Log: %~dp0logs\monitor.log
) else (
    echo Start failed. Run "python monitor.py" to see the error.
)
endlocal
