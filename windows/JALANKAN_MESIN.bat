@echo off
setlocal EnableExtensions
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "APEX_VPS_SIM_ONLY=1"
set "HOST=127.0.0.1"
set "PORT=8083"
set "DATABASE_URL="
set "CURSOR_APP_ID="
set "BOT_BURNER_PRIVATE_KEY="
set "FORCE_SIM_FEED=false"
if not exist ".data" mkdir ".data"
if exist ".data\stop.flag" del /f /q ".data\stop.flag"

:loop
if exist ".data\stop.flag" goto :eof
".venv\Scripts\python.exe" vps_runtime.py supervise >> ".data\watchdog.log" 2>&1
if errorlevel 3 goto :eof
if exist ".data\stop.flag" goto :eof
ping -n 6 127.0.0.1 >nul
goto loop
