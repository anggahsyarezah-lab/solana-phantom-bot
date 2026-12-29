@echo off
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
title ApexPump SIM - Pemasangan
echo.
echo ============================================================
echo  ApexPump SIM untuk VPS Windows
echo  Mode: SIMULASI SAJA. Tidak ada trading uang asli.
echo  MetaTrader 5 tidak diubah.
echo ============================================================
echo.

set "PY="
if exist "%ProgramFiles%\Python312\python.exe" set "PY=%ProgramFiles%\Python312\python.exe"
if not defined PY if exist "%LocalAppData%\Programs\Python\Python312\python.exe" set "PY=%LocalAppData%\Programs\Python\Python312\python.exe"
if not defined PY if exist "%SystemRoot%\py.exe" (
  for /f "delims=" %%I in ('"%SystemRoot%\py.exe" -3.12 -c "import sys; print(sys.executable)" 2^>nul') do set "PY=%%I"
)
if not defined PY if exist "%LocalAppData%\Programs\Python\Python311\python.exe" set "PY=%LocalAppData%\Programs\Python\Python311\python.exe"
if not defined PY if exist "%LocalAppData%\Programs\Python\Python310\python.exe" set "PY=%LocalAppData%\Programs\Python\Python310\python.exe"
if not defined PY if exist "%SystemRoot%\py.exe" (
  for /f "delims=" %%I in ('"%SystemRoot%\py.exe" -3 -c "import sys; print(sys.executable)" 2^>nul') do set "CAND=%%I"
  if defined CAND (
    "!CAND!" -c "import sys; raise SystemExit(0 if sys.version_info[:2] <= (3,12) else 1)"
    if not errorlevel 1 set "PY=!CAND!"
  )
)

if not defined PY (
  echo Python 3.12 belum ditemukan. Mengunduh Python 3.12 ...
  powershell -NoProfile -ExecutionPolicy Bypass -Command "[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; try { Invoke-WebRequest -UseBasicParsing -Uri 'https://www.python.org/ftp/python/3.12.8/python-3.12.8-amd64.exe' -OutFile '%TEMP%\python-apexpump.exe' } catch { exit 1 }"
  if errorlevel 1 (
    echo Gagal mengunduh Python. Coba lagi saat internet VPS aktif.
    pause
    exit /b 1
  )
  echo Memasang Python 3.12...
  "%TEMP%\python-apexpump.exe" /quiet InstallAllUsers=1 PrependPath=0 Include_launcher=1 Include_test=0 SimpleInstall=1
  if exist "%ProgramFiles%\Python312\python.exe" set "PY=%ProgramFiles%\Python312\python.exe"
  if not defined PY if exist "%LocalAppData%\Programs\Python\Python312\python.exe" set "PY=%LocalAppData%\Programs\Python\Python312\python.exe"
)

if not defined PY (
  echo Python 3.12 tetap tidak ditemukan. Buka file BACA_SAYA.txt.
  pause
  exit /b 1
)

echo Memakai Python:
echo   %PY%
"%PY%" -c "import sys; raise SystemExit(0 if (3,10) <= sys.version_info[:2] <= (3,12) else 1)"
if errorlevel 1 (
  echo Python ini terlalu baru atau terlalu lama. Paket ini memakai Python 3.10 sampai 3.12.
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
  echo Pemasangan pustaka gagal. Mencoba ulang dengan Python 3.12 jika tersedia...
  if exist "%ProgramFiles%\Python312\python.exe" (
    rmdir /s /q .venv
    "%ProgramFiles%\Python312\python.exe" -m venv .venv
    ".venv\Scripts\python.exe" -m pip install -r requirements-vps.txt
  )
)
if errorlevel 1 (
  echo Gagal memasang pustaka. Cek internet VPS lalu jalankan lagi.
  echo Log tidak ada karena pemasangan berhenti sebelum mesin jalan.
  pause
  exit /b 1
)

if not exist "cloudflared.exe" (
  echo Mengunduh Cloudflare Tunnel untuk pantauan dari HP...
  powershell -NoProfile -ExecutionPolicy Bypass -Command "[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; try { Invoke-WebRequest -UseBasicParsing -Uri 'https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe' -OutFile '%~dp0cloudflared.exe' } catch { exit 1 }"
  if errorlevel 1 echo Tunnel HP gagal diunduh. Dashboard tetap bisa dibuka di dalam VPS.
)

if not exist ".data" mkdir ".data"
if exist ".data\stop.flag" del /f /q ".data\stop.flag"

echo Mendaftarkan satu autostart saja...
".venv\Scripts\python.exe" vps_runtime.py register-autostart

".venv\Scripts\python.exe" vps_runtime.py is-running
if errorlevel 1 (
  echo Menjalankan satu mesin SIM di latar belakang...
  wscript.exe "%~dp0MULAI_TERSEMBUNYI.vbs"
) else (
  echo Mesin SIM sudah berjalan. Tidak menyalakan salinan kedua.
)

echo Menunggu /api/health ...
".venv\Scripts\python.exe" vps_runtime.py wait-health
if errorlevel 1 (
  echo.
  echo GAGAL. Mesin SIM belum siap.
  echo Lihat log: %~dp0.data\engine.log
  echo.
  pause
  exit /b 1
)

echo.
echo ============================================================
echo  Selesai. Mesin SIM sudah menjawab health check.
echo  Di VPS buka: http://127.0.0.1:8083
echo  Untuk berhenti, buka BERHENTI.bat
echo ============================================================
echo.
echo Menunggu tautan HP...
powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Sleep -Seconds 12"
".venv\Scripts\python.exe" vps_runtime.py show-link
if errorlevel 1 (
  echo Tautan HP belum siap. Nanti buka LIHAT_TAUTAN_HP.bat
  echo Atau pantau di dalam VPS: http://127.0.0.1:8083
)
echo.
pause
