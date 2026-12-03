@echo off
rem Music Format Converter - native window launcher
rem Double-click to start: local service + native WebView window.
rem Closing the window stops the service.
cd /d "%~dp0"
where pythonw >NUL 2>NUL
if errorlevel 1 (
  echo pythonw.exe not found. Please install Python and add it to PATH.
  pause
  exit /b 1
)
start "" pythonw "%~dp0app.py"
exit /b 0
