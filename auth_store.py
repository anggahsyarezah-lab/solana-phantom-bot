"""Persistent Phantom sign-in sessions and nonces.

Published runs use Postgres. Local runs use the same SQLite file as auto state.
Raw session tokens are never stored; only SHA-256 hashes are kept.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, Optional

ROOT = Path(__file__).resolve().parent
LOCAL_DIR = ROOT / ".data"
LOCAL_DB = LOCAL_DIR / "auto_state.sqlite"


def _database_url() -> str:
    return (os.environ.get("DATABASE_URL") or "").strip()


def _published() -> bool:
    return bool(os.environ.get("CURSOR_APP_ID", "").strip())


def _sqlite() -> sqlite3.Connection:
    LOCAL_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(LOCAL_DB))
    conn.execute("CREATE TABLE IF NOT EXISTS auth_meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS auth_sessions (token_hash TEXT PRIMARY KEY, pubkey TEXT NOT NULL, exp REAL NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS auth_nonces (pubkey TEXT PRIMARY KEY, nonce TEXT NOT NULL, message TEXT NOT NULL, exp REAL NOT NULL)"
    )
    conn.commit()
    return conn


def _pg():
    import psycopg
    return psycopg.connect(_database_url())


def ensure_schema() -> None:
    if _database_url():
        with _pg() as conn:
            with conn.cursor() as cur:
                cur.execute("CREATE TABLE IF NOT EXISTS auth_meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
                cur.execute(
                    "CREATE TABLE IF NOT EXISTS auth_sessions (token_hash TEXT PRIMARY KEY, pubkey TEXT NOT NULL, exp DOUBLE PRECISION NOT NULL)"
                )
                cur.execute(
                    "CREATE TABLE IF NOT EXISTS auth_nonces (pubkey TEXT PRIMARY KEY, nonce TEXT NOT NULL, message TEXT NOT NULL, exp DOUBLE PRECISION NOT NULL)"
                )
            conn.commit()
        return
    if _published():
        raise RuntimeError("DATABASE_URL is not set")
    _sqlite().close()


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def get_meta(key: str) -> Optional[str]:
    ensure_schema()
    if _database_url():
        with _pg() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT v FROM auth_meta WHERE k = %s", (key,))
                row = cur.fetchone()
        return row[0] if row else None
    conn = _sqlite()
    try:
        row = conn.execute("SELECT v FROM auth_meta WHERE k = ?", (key,)).fetchone()
    finally:
        conn.close()
    return row[0] if row else None


def delete_meta(key: str) -> None:
    ensure_schema()
    if _database_url():
        with _pg() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM auth_meta WHERE k = %s", (key,))
            conn.commit()
        return
    conn = _sqlite()
    try:
        conn.execute("DELETE FROM auth_meta WHERE k = ?", (key,))
        conn.commit()
    finally:
        conn.close()


def set_meta(key: str, value: str) -> None:
    ensure_schema()
    if _database_url():
        with _pg() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO auth_meta (k, v) VALUES (%s, %s) ON CONFLICT (k) DO UPDATE SET v = EXCLUDED.v",
                    (key, value),
                )
            conn.commit()
        return
    conn = _sqlite()
    try:
        conn.execute(
            "INSERT INTO auth_meta (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
            (key, value),
        )
        conn.commit()
    finally:
        conn.close()


def save_nonce(pubkey: str, nonce: str, message: str, exp: float) -> None:
    ensure_schema()
    if _database_url():
        with _pg() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO auth_nonces (pubkey, nonce, message, exp) VALUES (%s, %s, %s, %s)
                       ON CONFLICT (pubkey) DO UPDATE SET nonce = EXCLUDED.nonce, message = EXCLUDED.message, exp = EXCLUDED.exp""",
                    (pubkey, nonce, message, exp),
                )
            conn.commit()
        return
    conn = _sqlite()
    try:
        conn.execute(
            "INSERT INTO auth_nonces (pubkey, nonce, message, exp) VALUES (?, ?, ?, ?) ON CONFLICT(pubkey) DO UPDATE SET nonce = excluded.nonce, message = excluded.message, exp = excluded.exp",
            (pubkey, nonce, message, exp),
        )
        conn.commit()
    finally:
        conn.close()


def consume_nonce(pubkey: str, nonce: str) -> Optional[str]:
    ensure_schema()
    now = time.time()
    if _database_url():
        with _pg() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT nonce, message, exp FROM auth_nonces WHERE pubkey = %s", (pubkey,))
                row = cur.fetchone()
                cur.execute("DELETE FROM auth_nonces WHERE pubkey = %s", (pubkey,))
            conn.commit()
    else:
        conn = _sqlite()
        try:
            row = conn.execute("SELECT nonce, message, exp FROM auth_nonces WHERE pubkey = ?", (pubkey,)).fetchone()
            conn.execute("DELETE FROM auth_nonces WHERE pubkey = ?", (pubkey,))
            conn.commit()
        finally:
            conn.close()
    if not row:
        return None
    stored, message, exp = row
    if now > float(exp) or stored != nonce:
        return None
    return message


def save_session(token: str, pubkey: str, exp: float) -> None:
    ensure_schema()
    digest = _token_hash(token)
    if _database_url():
        with _pg() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO auth_sessions (token_hash, pubkey, exp) VALUES (%s, %s, %s)
                       ON CONFLICT (token_hash) DO UPDATE SET pubkey = EXCLUDED.pubkey, exp = EXCLUDED.exp""",
                    (digest, pubkey, exp),
                )
            conn.commit()
        return
    conn = _sqlite()
    try:
        conn.execute(
            "INSERT INTO auth_sessions (token_hash, pubkey, exp) VALUES (?, ?, ?) ON CONFLICT(token_hash) DO UPDATE SET pubkey = excluded.pubkey, exp = excluded.exp",
            (digest, pubkey, exp),
        )
        conn.commit()
    finally:
        conn.close()


def read_session(token: str) -> Optional[str]:
    if not token:
        return None
    ensure_schema()
    digest = _token_hash(token)
    if _database_url():
        with _pg() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT pubkey, exp FROM auth_sessions WHERE token_hash = %s", (digest,))
                row = cur.fetchone()
    else:
        conn = _sqlite()
        try:
            row = conn.execute("SELECT pubkey, exp FROM auth_sessions WHERE token_hash = ?", (digest,)).fetchone()
        finally:
            conn.close()
    if not row or float(row[1]) < time.time():
        return None
    return str(row[0])


def delete_session(token: str) -> None:
    if not token:
        return
    ensure_schema()
    digest = _token_hash(token)
    if _database_url():
        with _pg() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM auth_sessions WHERE token_hash = %s", (digest,))
            conn.commit()
        return
    conn = _sqlite()
    try:
        conn.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (digest,))
        conn.commit()
    finally:
        conn.close()
