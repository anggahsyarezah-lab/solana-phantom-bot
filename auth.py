"""Phantom wallet sign-in and request rate limiting for the public ApexPump PWA.

Non-custodial: the browser asks Phantom to sign a one-time nonce. The server
verifies the Ed25519 signature and issues an HttpOnly session cookie. Private
keys and seed phrases are never accepted.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from collections import defaultdict, deque
from typing import Deque, Dict, Optional, Tuple

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

COOKIE_NAME = "apx_session"
SESSION_TTL_SEC = 7 * 24 * 3600
NONCE_TTL_SEC = 300
_B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _session_secret() -> bytes:
    env = os.environ.get("SESSION_SECRET", "").strip()
    if env:
        return hashlib.sha256(env.encode()).digest()
    cached = getattr(_session_secret, "_cached", None)
    if cached is not None:
        return cached
    # Persist the signing secret so a server restart does not invalidate sessions.
    try:
        import auth_store
        stored = auth_store.get_meta("session_secret")
        if stored:
            cached = bytes.fromhex(stored)
        else:
            cached = secrets.token_bytes(32)
            auth_store.set_meta("session_secret", cached.hex())
    except Exception:
        cached = secrets.token_bytes(32)
    setattr(_session_secret, "_cached", cached)
    return cached


def b58decode(s: str) -> bytes:
    n = 0
    for ch in s:
        n = n * 58 + _B58_ALPHABET.index(ch)
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    pad = len(s) - len(s.lstrip("1"))
    return bytes(pad) + raw


def sign_in_message(pubkey: str, nonce: str, issued_at: int) -> str:
    return (
        "ApexPump wants you to sign in with your Solana wallet.\n"
        f"Wallet: {pubkey}\n"
        f"Nonce: {nonce}\n"
        f"Issued At: {issued_at}\n"
        "This request will not trigger a blockchain transaction or cost any fees."
    )


def verify_ed25519(pubkey_b58: str, message: bytes, signature: bytes) -> bool:
    try:
        pk = b58decode(pubkey_b58)
        if len(pk) != 32 or len(signature) != 64:
            return False
        key = Ed25519PublicKey.from_public_bytes(pk)
        try:
            key.verify(signature, message)
            return True
        except InvalidSignature:
            prefix = b"\x19Solana Signed Message:\n" + str(len(message)).encode() + b"\n" + message
            try:
                key.verify(signature, prefix)
                return True
            except InvalidSignature:
                return False
    except Exception:
        return False


def decode_signature(raw: str) -> Optional[bytes]:
    if not isinstance(raw, str) or not raw:
        return None
    text = raw.strip()
    try:
        if all(ch in _B58_ALPHABET for ch in text) and 80 <= len(text) <= 90:
            sig = b58decode(text)
            if len(sig) == 64:
                return sig
    except Exception:
        pass
    try:
        pad = "=" * ((4 - len(text) % 4) % 4)
        sig = base64.b64decode(text + pad, validate=False)
        if len(sig) == 64:
            return sig
    except Exception:
        return None
    return None


def mint_session_cookie(pubkey: str, now: Optional[float] = None) -> str:
    now = time.time() if now is None else now
    payload = {"pk": pubkey, "exp": int(now + SESSION_TTL_SEC), "iat": int(now)}
    body = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
    sig = hmac.new(_session_secret(), body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def read_session_cookie(value: Optional[str], now: Optional[float] = None) -> Optional[str]:
    if not value or "." not in value:
        return None
    body, sig = value.rsplit(".", 1)
    expect = hmac.new(_session_secret(), body.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expect, sig):
        return None
    try:
        pad = "=" * ((4 - len(body) % 4) % 4)
        payload = json.loads(base64.urlsafe_b64decode(body + pad))
    except Exception:
        return None
    now = time.time() if now is None else now
    pubkey = payload.get("pk")
    exp = payload.get("exp")
    if not isinstance(pubkey, str) or not isinstance(exp, int) or exp < now:
        return None
    return pubkey


class NonceStore:
    def __init__(self) -> None:
        self._items: Dict[str, Tuple[str, str, int, float]] = {}

    def issue(self, pubkey: str) -> Tuple[str, str, int]:
        nonce = secrets.token_urlsafe(24)
        issued = int(time.time())
        message = sign_in_message(pubkey, nonce, issued)
        exp = time.time() + NONCE_TTL_SEC
        self._items[pubkey] = (nonce, message, issued, exp)
        try:
            import auth_store
            auth_store.save_nonce(pubkey, nonce, message, exp)
        except Exception:
            pass
        return nonce, message, issued

    def consume(self, pubkey: str, nonce: str) -> Optional[str]:
        try:
            import auth_store
            message = auth_store.consume_nonce(pubkey, nonce)
            self._items.pop(pubkey, None)
            if message:
                return message
        except Exception:
            pass
        item = self._items.pop(pubkey, None)
        if not item:
            return None
        stored_nonce, message, _issued, exp = item
        if time.time() > exp or not hmac.compare_digest(stored_nonce, nonce):
            return None
        return message


class RateLimiter:
    def __init__(self) -> None:
        self._hits: Dict[str, Deque[float]] = defaultdict(deque)

    def allow(self, key: str, limit: int, window_sec: float) -> bool:
        now = time.time()
        q = self._hits[key]
        cutoff = now - window_sec
        while q and q[0] < cutoff:
            q.popleft()
        if len(q) >= limit:
            return False
        q.append(now)
        if len(self._hits) > 20000:
            stale = [k for k, dq in self._hits.items() if not dq or dq[-1] < now - 3600]
            for k in stale[:5000]:
                self._hits.pop(k, None)
        return True
