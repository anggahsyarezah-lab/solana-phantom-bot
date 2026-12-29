"""Durable Auto Bot state.

Published runs use Postgres via DATABASE_URL. Local runs use SQLite under
.data/, which is gitignored. The burner private key is never stored here.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, Optional

ROOT = Path(__file__).resolve().parent
LOCAL_DIR = ROOT / ".data"
LOCAL_DB = LOCAL_DIR / "auto_state.sqlite"


def _published() -> bool:
    return bool(os.environ.get("CURSOR_APP_ID", "").strip())


def _database_url() -> str:
    return (os.environ.get("DATABASE_URL") or "").strip()


def _sqlite() -> sqlite3.Connection:
    LOCAL_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(LOCAL_DB))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS auto_state (id INTEGER PRIMARY KEY, payload TEXT NOT NULL, updated_at REAL NOT NULL)"
    )
    conn.commit()
    return conn


def _pg_conn():
    import psycopg
    return psycopg.connect(_database_url(), connect_timeout=5)


def ensure_schema() -> None:
    if _database_url():
        with _pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "CREATE TABLE IF NOT EXISTS auto_state (id INTEGER PRIMARY KEY, payload TEXT NOT NULL, updated_at DOUBLE PRECISION NOT NULL)"
                )
            conn.commit()
        return
    if _published():
        raise RuntimeError("DATABASE_URL is not set")
    conn = _sqlite()
    conn.close()


def load_state() -> Optional[Dict[str, Any]]:
    ensure_schema()
    if _database_url():
        with _pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT payload FROM auto_state WHERE id = 1")
                row = cur.fetchone()
        if not row:
            return None
        return json.loads(row[0])
    conn = _sqlite()
    try:
        row = conn.execute("SELECT payload FROM auto_state WHERE id = 1").fetchone()
    finally:
        conn.close()
    if not row:
        return None
    return json.loads(row[0])


def save_state(payload: Dict[str, Any]) -> None:
    ensure_schema()
    blob = json.dumps(payload, separators=(",", ":"), sort_keys=True, default=str)
    now = time.time()
    if _database_url():
        with _pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO auto_state (id, payload, updated_at) VALUES (1, %s, %s)
                       ON CONFLICT (id) DO UPDATE SET payload = EXCLUDED.payload, updated_at = EXCLUDED.updated_at""",
                    (blob, now),
                )
            conn.commit()
        return
    conn = _sqlite()
    try:
        conn.execute(
            "INSERT INTO auto_state (id, payload, updated_at) VALUES (1, ?, ?) ON CONFLICT(id) DO UPDATE SET payload = excluded.payload, updated_at = excluded.updated_at",
            (blob, now),
        )
        conn.commit()
    finally:
        conn.close()
