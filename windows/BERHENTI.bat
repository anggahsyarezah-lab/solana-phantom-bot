@echo off
setlocal EnableExtensions
cd /d "%~dp0"
if not exist ".data" mkdir ".data"
echo stop> ".data\stop.flag"
echo Menghentikan ApexPump SIM...
if exist ".data\engine.pid" (
  set /p EPID=<".data\engine.pid"
  if not "%EPID%"=="" taskkill /PID %EPID% /T /F >nul 2>&1
)
powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'cloudflared.exe' -and $_.CommandLine -like '*127.0.0.1:8083*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
echo Mesin dihentikan. MetaTrader tidak disentuh.
echo Untuk menjalankan lagi, buka PASANG_DAN_JALANKAN.bat
pause
