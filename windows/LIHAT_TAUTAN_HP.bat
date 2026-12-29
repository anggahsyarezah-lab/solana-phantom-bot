@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHONUTF8=1"
echo Mencari tautan HTTPS untuk HP...
if not exist ".venv\Scripts\python.exe" (
  echo Jalankan PASANG_DAN_JALANKAN.bat dulu.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" vps_runtime.py show-link
if errorlevel 1 (
  echo Tunggu sebentar lalu buka file ini lagi.
  echo Kalau tetap gagal, pantau dari dalam VPS: http://127.0.0.1:8083
)
echo Jangan bagikan tautan ini.
pause
