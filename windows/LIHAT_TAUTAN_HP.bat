@echo off
setlocal EnableExtensions
cd /d "%~dp0"
echo Mencari tautan HTTPS untuk HP...
if not exist ".data\tunnel.log" (
  echo Tunnel belum jalan. Jalankan PASANG_DAN_JALANKAN.bat dulu.
  echo Atau buka dashboard di dalam VPS: http://127.0.0.1:8083
  pause
  exit /b 1
)
powershell -NoProfile -ExecutionPolicy Bypass -Command "$log=Get-Content -Raw '.data\tunnel.log' -ErrorAction SilentlyContinue; if($log -match 'https://[a-z0-9-]+\.trycloudflare\.com'){ $url=$Matches[0]; Set-Content -Encoding ASCII '.data\tautan_hp.txt' $url; Write-Output $url } else { exit 1 }"
if errorlevel 1 (
  echo Tautan HP belum muncul. Tunggu 20 detik lalu buka file ini lagi.
  echo Kalau tetap gagal, pantau dari dalam VPS: http://127.0.0.1:8083
  pause
  exit /b 1
)
echo.
echo Buka tautan di atas dari browser HP.
echo Tautan ini hanya untuk melihat. Tombol kontrol tetap minta login pemilik.
echo Jangan bagikan tautan ini.
echo.
type ".data\tautan_hp.txt"
echo.
pause
