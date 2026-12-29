@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"
title ApexPump SIM - Pemasangan
echo.
echo ============================================================
echo  ApexPump SIM untuk VPS Windows
echo  Mode: SIMULASI SAJA. Tidak ada trading uang asli.
echo  MetaTrader 5 tidak diubah.
echo ============================================================
echo.

set "PY="
if exist "%LocalAppData%\Programs\Python\Python312\python.exe" set "PY=%LocalAppData%\Programs\Python\Python312\python.exe"
if not defined PY if exist "%LocalAppData%\Programs\Python\Python313\python.exe" set "PY=%LocalAppData%\Programs\Python\Python313\python.exe"
if not defined PY if exist "%LocalAppData%\Programs\Python\Python311\python.exe" set "PY=%LocalAppData%\Programs\Python\Python311\python.exe"
if not defined PY if exist "%ProgramFiles%\Python312\python.exe" set "PY=%ProgramFiles%\Python312\python.exe"
if not defined PY if exist "%SystemRoot%\py.exe" (
  for /f "delims=" %%I in ('"%SystemRoot%\py.exe" -3 -c "import sys; print(sys.executable)" 2^>nul') do set "PY=%%I"
)

if not defined PY (
  echo Python belum ditemukan. Mengunduh Python 3.12 ...
  echo Pastikan VPS terhubung ke internet.
  powershell -NoProfile -ExecutionPolicy Bypass -Command "try { Invoke-WebRequest -UseBasicParsing -Uri 'https://www.python.org/ftp/python/3.12.8/python-3.12.8-amd64.exe' -OutFile '%TEMP%\python-apexpump.exe' } catch { exit 1 }"
  if errorlevel 1 (
    echo Gagal mengunduh Python. Coba lagi saat internet VPS aktif.
    pause
    exit /b 1
  )
  echo Memasang Python untuk akun Windows ini saja...
  "%TEMP%\python-apexpump.exe" /quiet InstallAllUsers=0 PrependPath=0 Include_launcher=1 Include_test=0 SimpleInstall=1
  if exist "%LocalAppData%\Programs\Python\Python312\python.exe" set "PY=%LocalAppData%\Programs\Python\Python312\python.exe"
)

if not defined PY (
  echo Python tetap tidak ditemukan. Buka file BACA_SAYA.txt.
  pause
  exit /b 1
)

echo Memakai Python:
echo   %PY%
"%PY%" -c "import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)"
if errorlevel 1 (
  echo Python terlalu lama. Butuh Python 3.10 atau lebih baru.
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo Membuat lingkungan terpisah .venv ...
  "%PY%" -m venv .venv
)
if not exist ".venv\Scripts\python.exe" (
  echo Gagal membuat .venv
  pause
  exit /b 1
)

echo Memasang pustaka yang dibutuhkan...
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements-vps.txt
if errorlevel 1 (
  echo Gagal memasang pustaka. Cek internet VPS lalu jalankan lagi.
  pause
  exit /b 1
)

if not exist "cloudflared.exe" (
  echo Mengunduh Cloudflare Tunnel untuk pantauan dari HP...
  powershell -NoProfile -ExecutionPolicy Bypass -Command "try { Invoke-WebRequest -UseBasicParsing -Uri 'https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe' -OutFile 'cloudflared.exe' } catch { exit 1 }"
  if errorlevel 1 echo Tunnel HP gagal diunduh. Dashboard tetap bisa dibuka di dalam VPS.
)

if not exist ".data" mkdir ".data"
if exist ".data\stop.flag" del /f /q ".data\stop.flag"

echo Mendaftarkan mulai otomatis setelah login Windows...
schtasks /Create /TN "ApexPumpSIM" /SC ONLOGON /RL LIMITED /F /TR "wscript.exe \"%~dp0MULAI_TERSEMBUNYI.vbs\"" >nul 2>&1
set "STARTUP=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
if exist "%STARTUP%" (
  powershell -NoProfile -ExecutionPolicy Bypass -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Startup') + '\ApexPumpSIM.lnk'); $s.TargetPath='wscript.exe'; $s.Arguments='\"%~dp0MULAI_TERSEMBUNYI.vbs\"'; $s.WorkingDirectory='%~dp0'; $s.Save()"
)

echo Menjalankan mesin SIM di latar belakang...
wscript.exe "%~dp0MULAI_TERSEMBUNYI.vbs"

echo Menunggu mesin siap...
powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Sleep -Seconds 8"
echo.
echo ============================================================
echo  Selesai. Mesin SIM sudah berjalan.
echo  Di VPS buka: http://127.0.0.1:8083
echo  Untuk HP, buka file LIHAT_TAUTAN_HP.bat
echo  Untuk berhenti, buka BERHENTI.bat
echo ============================================================
echo.
if exist ".data\tautan_hp.txt" type ".data\tautan_hp.txt"
echo.
pause
