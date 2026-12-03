@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"
set "PID="
if exist "data\pid" set /p PID=<data\pid
if defined PID (
  set "FOUND="
  for /f "tokens=1,2" %%a in ('tasklist /FI "PID eq %PID%" /NH 2^>NUL ^| findstr /I "python"') do set "FOUND=1"
  if defined FOUND (
    echo Stopping service PID %PID% ...
    taskkill /PID %PID% /T /F >NUL 2>&1
  ) else (
    echo No running service found for recorded PID %PID%.
  )
) else (
  for /f "tokens=5" %%p in ('netstat -ano ^| findstr "127.0.0.1:8765" ^| findstr "LISTENING"') do set "PID=%%p"
  if defined PID (
    echo Stopping service PID !PID! (found by port 8765) ...
    taskkill /PID !PID! /T /F >NUL 2>&1
  ) else (
    echo No running service found on port 8765.
  )
)
del "data\pid" "data\port" >NUL 2>&1
echo Music Convert service stopped.
pause
