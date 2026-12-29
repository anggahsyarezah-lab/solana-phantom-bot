@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHONUTF8=1"
echo Menghentikan ApexPump SIM milik folder ini saja...
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" vps_runtime.py stop
) else (
  if not exist ".data" mkdir ".data"
  echo stop> ".data\stop.flag"
  echo off> ".data\autostart.off"
  if exist "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\ApexPumpSIM.lnk" del /f /q "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\ApexPumpSIM.lnk"
  echo Lingkungan Python belum ada. Flag berhenti sudah ditulis.
)
echo MetaTrader tidak disentuh.
echo Untuk menjalankan lagi, buka PASANG_DAN_JALANKAN.bat
pause
