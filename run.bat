@echo off
REM ApexPump - Solana Phantom Mobile PWA (Windows)
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo [setup] Membuat virtual environment .venv ...
  py -3 -m venv .venv 2>nul || python -m venv .venv
)
set PY=.venv\Scripts\python.exe
echo [setup] Memeriksa/menginstal requirements ...
%PY% -m pip install -q -r requirements.txt
if not exist ".env" copy ".env.example" ".env" >nul
if "%PORT%"=="" set PORT=8083
if "%HOST%"=="" set HOST=0.0.0.0
echo.
echo ==============================================================
echo  ApexPump - buka http://127.0.0.1:%PORT% di komputer ini
echo  Alamat untuk HP akan ditampilkan di bawah. CTRL+C untuk berhenti.
echo ==============================================================
%PY% server.py
pause
