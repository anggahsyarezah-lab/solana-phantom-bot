@echo off
setlocal EnableExtensions
cd /d "%~dp0"
set "APEX_VPS_SIM_ONLY=1"
set "HOST=127.0.0.1"
set "PORT=8083"
set "DATABASE_URL="
set "CURSOR_APP_ID="
set "BOT_BURNER_PRIVATE_KEY="
set "FORCE_SIM_FEED=false"
if not exist ".data" mkdir ".data"
if exist ".data\stop.flag" del /f /q ".data\stop.flag"

if exist "cloudflared.exe" (
  start "ApexPumpTunnel" /min cmd /c "cloudflared.exe tunnel --url http://127.0.0.1:8083 --no-autoupdate > .data\tunnel.log 2>&1"
)

:loop
if exist ".data\stop.flag" goto :eof
echo %DATE% %TIME% start>> ".data\watchdog.log"
".venv\Scripts\python.exe" server.py >> ".data\engine.log" 2>&1
echo %DATE% %TIME% exit %ERRORLEVEL%>> ".data\watchdog.log"
if exist ".data\stop.flag" goto :eof
ping -n 6 127.0.0.1 >nul
goto loop
