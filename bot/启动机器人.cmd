@echo off
setlocal
set "botpython=%LOCALAPPDATA%\QQGroupChatBot\runtime\Scripts\pythonw.exe"
if not exist "%botpython%" (
  echo The bot runtime is missing.
  pause
  exit /b 1
)
start "" "%botpython%" "%~dp0start.py"
timeout /t 1 /nobreak >nul
start "" "http://127.0.0.1:18471/"
