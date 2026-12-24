#!/usr/bin/env bash
# ApexPump - Solana Phantom Mobile PWA (Linux/macOS)
set -e
cd "$(dirname "$0")"
if [ ! -d ".venv" ]; then
  echo "[setup] Membuat virtual environment .venv ..."
  python3 -m venv .venv
fi
PY=".venv/bin/python"
echo "[setup] Memeriksa/menginstal requirements ..."
"$PY" -m pip install -q --upgrade pip >/dev/null 2>&1 || true
"$PY" -m pip install -q -r requirements.txt
[ -f .env ] || cp .env.example .env
export PORT="${PORT:-8083}"
export HOST="${HOST:-0.0.0.0}"
echo ""
echo "=============================================================="
echo " ApexPump - buka http://127.0.0.1:${PORT} di komputer ini"
echo " Alamat untuk HP akan ditampilkan di bawah. CTRL+C untuk berhenti."
echo "=============================================================="
exec "$PY" server.py
