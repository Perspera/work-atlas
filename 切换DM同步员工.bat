@echo off
rem DM DataDrive profile switcher. Keep this file ASCII-only with CRLF endings.
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
title DM Sync - Employee Profile Switcher
cd /d "%~dp0"

if not exist "%~dp0tools\dm_sync\cloud_client.py" (
    echo This zip is an update overlay. Copy its contents into the sync project root first, then double-click this script.
    pause
    exit /b 1
)

set "PY="
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python311\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
if not defined PY (
    where python >nul 2>nul
    if not errorlevel 1 set "PY=python"
)
if not defined PY (
    echo Python not found. Install Python 3 or edit this file to use the python.exe of the scheduled task.
    pause
    exit /b 1
)

"%PY%" -m tools.dm_sync.menu %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" pause
exit /b %RC%
