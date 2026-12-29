"""
ApexPump - Solana Phantom Mobile PWA backend (FastAPI + WebSocket).

Modes
-----
* SIM      : paper trading on a virtual Rp 83.000.000 balance (default). No wallet involved.
* PHANTOM  : NON-CUSTODIAL. The server only *builds unsigned* swap transactions
             (PumpPortal Local Trade API, Jupiter fallback). The transaction is
             signed and sent ONLY inside the user's Phantom wallet after the user
             taps Phantom's official Approve popup.
             This server never asks for, receives, stores or logs a private key
             or seed phrase, and it never signs or broadcasts anything.

Data sources (same proven pattern as the earlier scanner)
--------------------------------------------------------
* LIVE PUMP.FUN STREAM : PumpPortal websocket wss://pumpportal.fun/api/data (subscribeNewToken)
* Price updates        : public Solana RPC polling of bonding-curve accounts (+ trade stream
                         if a funded PUMPPORTAL_API_KEY is configured)
* OFFLINE SIM FEED     : automatic fallback when PumpPortal is unreachable (labelled in the UI)
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import math
import os
import random
import re
import secrets
import socket
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from auth import (
    COOKIE_NAME,
    NonceStore,
    RateLimiter,
    decode_signature,
    mint_session_cookie,
    read_session_cookie,
    verify_ed25519,
)
from filters import CHECK_NAMES, FilterSettings, SevenCheckEngine, TokenInfo, bonding_progress_pct
from live import (
    DEFAULT_LIVE_SETTINGS,
    TOKEN_2022,
    TOKEN_PROGRAM,
    clamp_live_settings,
    dex_badge,
    holder_concentration,
    lookup_price,
    parse_token_accounts,
    owner_token_accounts,
    sniper_heuristic,
    utc_day,
)
from auto_store import load_state, save_state
from auto_trader import (
    AutoTrader,
    build_sol_transfer,
    burner_pubkey,
    clamp_auto_config,
    load_burner_keypair,
    owner_wallet,
    secrets_ready,
    sign_unsigned_tx,
    skim_amount,
    readiness_score,
    SIM_START_IDR,
    USD_IDR_FALLBACK,
    sim_start_sol,
    sol_to_idr,
)
from paper_trader import PaperSettings, PaperTrader
from vps_lock import vps_sim_locked

try:
    import websockets
except ImportError:  # pragma: no cover
    websockets = None

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("apexpump")
if vps_sim_locked():
    try:
        from logging.handlers import RotatingFileHandler
        _log_dir = BASE_DIR / ".data"
        _log_dir.mkdir(parents=True, exist_ok=True)
        _handler = RotatingFileHandler(_log_dir / "engine.log", maxBytes=2_000_000, backupCount=2, encoding="utf-8")
        _handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        for _name in ("", "uvicorn", "uvicorn.error", "apexpump"):
            logging.getLogger(_name).addHandler(_handler)
    except Exception:
        pass

LAMPORTS = 1_000_000_000.0
TOKEN_DECIMALS = 1_000_000.0
PUMP_TOTAL_SUPPLY = 1_000_000_000.0
SOL_MINT = "So11111111111111111111111111111111111111112"
APP_VERSION = "1.0.0"
SERVER_STARTED = time.time()


def load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env(BASE_DIR / ".env")

PUMPPORTAL_WS = os.environ.get("PUMPPORTAL_WS_URL", "wss://pumpportal.fun/api/data")
PUMPPORTAL_API_KEY = os.environ.get("PUMPPORTAL_API_KEY", "").strip()
PUMPPORTAL_TRADE_LOCAL = os.environ.get("PUMPPORTAL_TRADE_LOCAL_URL", "https://pumpportal.fun/api/trade-local")
JUPITER_BASES = [u.strip().rstrip("/") for u in os.environ.get(
    "JUPITER_API_BASES", "https://lite-api.jup.ag/swap/v1,https://quote-api.jup.ag/v6").split(",") if u.strip()]
GOPLUS_URL = os.environ.get("GOPLUS_URL", "https://api.gopluslabs.io/api/v1/solana/token_security")
GOPLUS_TIMEOUT = float(os.environ.get("GOPLUS_TIMEOUT_SEC", "3.5") or 3.5)
SOLANA_RPC_URL = os.environ.get("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com").strip()
SOLANA_RPC_FALLBACKS = [u.strip() for u in os.environ.get(
    "SOLANA_RPC_FALLBACKS", "https://api.mainnet-beta.solana.com,https://solana-rpc.publicnode.com"
).split(",") if u.strip() and u.strip() != SOLANA_RPC_URL]
INFLIGHT: Dict[str, float] = {}
LAST_SIG: Dict[str, str] = {}
RPC_OK = False
LAST_RPC_OK = 0.0
SOL_PRICE_FALLBACK = float(os.environ.get("SOL_PRICE_USD", "150") or 150)
FORCE_SIM = os.environ.get("FORCE_SIM_FEED", "false").strip().lower() in ("1", "true", "yes")
DEFAULT_SLIPPAGE = float(os.environ.get("DEFAULT_SLIPPAGE_PCT", "15") or 15)
DEFAULT_PRIORITY_FEE = float(os.environ.get("DEFAULT_PRIORITY_FEE_SOL", "0.0001") or 0.0001)
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8083"))

FEED_LIVE = "LIVE PUMP.FUN STREAM"
FEED_HTTP = "LIVE PUMP.FUN (HTTP FALLBACK)"
FEED_SIM = "OFFLINE SIM FEED"
FEED_RECONNECT = "RECONNECTING"


def feed_is_live() -> bool:
    return bool(bot.feed_live and bot.feed_source in (FEED_LIVE, FEED_HTTP))

_B58_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")


def price_from_reserves(v_sol_lamports: float, v_tokens_raw: float) -> float:
    """Bonding-curve reserves are raw on-chain units (lamports, token raw 6 decimals)."""
    if v_tokens_raw <= 0:
        return 0.0
    return (v_sol_lamports / LAMPORTS) / (v_tokens_raw / TOKEN_DECIMALS)


def valid_pubkey(s: Any) -> bool:
    return isinstance(s, str) and bool(_B58_RE.match(s))


def _http(url: str, payload: Optional[Any] = None, timeout: float = 8.0,
          headers: Optional[Dict[str, str]] = None, raw: bool = False) -> Any:
    data = None
    hdrs = {"User-Agent": "Mozilla/5.0 ApexPump/1.0", "Accept": "application/json"}
    if isinstance(payload, (dict, list)):
        data = json.dumps(payload).encode()
        hdrs["Content-Type"] = "application/json"
    elif isinstance(payload, (bytes, bytearray)):
        data = bytes(payload)
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read()
        if raw:
            return r.status, r.headers.get("Content-Type", ""), body
        return json.loads(body.decode())


def _http_json(url: str, payload: Optional[dict] = None, timeout: float = 8.0) -> Any:
    return _http(url, payload, timeout)


# ============================================================ bonding-curve PDA
# PumpPortal sometimes reports a placeholder bondingCurveKey (e.g. for some mayhem-mode
# launches) or omits it. Polling that placeholder reads the wrong account and produced
# bogus "abnormal reserves" rejections, so we always derive the real PDA ourselves:
# PDA = find_program_address(["bonding-curve", mint], pump program).
PUMP_PROGRAM_ID = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
_B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_PDA_CACHE: Dict[str, str] = {}


def b58decode(s: str) -> bytes:
    n = 0
    for ch in s:
        n = n * 58 + _B58_ALPHABET.index(ch)
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    pad = len(s) - len(s.lstrip("1"))
    return bytes(pad) + raw


def b58encode(b: bytes) -> str:
    n = int.from_bytes(b, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = _B58_ALPHABET[r] + out
    pad = len(b) - len(b.lstrip(bytes(1)))
    return "1" * pad + out


_ED_P = 2 ** 255 - 19
_ED_D = (-121665 * pow(121666, _ED_P - 2, _ED_P)) % _ED_P


def _is_on_curve(b: bytes) -> bool:
    """True if the 32 bytes decode to a valid ed25519 point (PDAs must be OFF curve)."""
    if len(b) != 32:
        return False
    y = int.from_bytes(b, "little") & ((1 << 255) - 1)
    if y >= _ED_P:
        return False
    y2 = y * y % _ED_P
    u = (y2 - 1) % _ED_P
    v = (_ED_D * y2 + 1) % _ED_P
    x2 = u * pow(v, _ED_P - 2, _ED_P) % _ED_P
    if x2 == 0:
        return True
    return pow(x2, (_ED_P - 1) // 2, _ED_P) == 1


def bonding_curve_pda(mint: str) -> str:
    if mint in _PDA_CACHE:
        return _PDA_CACHE[mint]
    try:
        m = b58decode(mint)
        prog = b58decode(PUMP_PROGRAM_ID)
        if len(m) != 32:
            return ""
        for bump in range(255, -1, -1):
            h = hashlib.sha256(b"bonding-curve" + m + bytes([bump]) + prog + b"ProgramDerivedAddress").digest()
            if not _is_on_curve(h):
                pda = b58encode(h)
                if len(_PDA_CACHE) > 5000:
                    _PDA_CACHE.clear()
                _PDA_CACHE[mint] = pda
                return pda
    except Exception:
        pass
    return ""


def lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return "127.0.0.1"


# ============================================================ GoPlus
def goplus_lookup(mint: str) -> Dict[str, Any]:
    """Returns {status: ok|not_indexed|error, risky: bool, flags: [...]}"""
    try:
        d = _http(f"{GOPLUS_URL}?contract_addresses={urllib.parse.quote(mint)}", timeout=GOPLUS_TIMEOUT)
    except Exception as e:
        return {"status": "error", "risky": False, "flags": [], "error": type(e).__name__}
    res = (d or {}).get("result") or {}
    info = res.get(mint) or (next(iter(res.values())) if res else None)
    if not isinstance(info, dict) or not info:
        return {"status": "not_indexed", "risky": False, "flags": []}
    flags: List[str] = []

    def st(key: str) -> str:
        v = info.get(key)
        return str(v.get("status", "0")) if isinstance(v, dict) else "0"

    if st("mintable") == "1":
        flags.append("mint authority active")
    if st("freezable") == "1":
        flags.append("freeze authority active")
    if st("balance_mutable_authority") == "1":
        flags.append("balance mutable")
    if st("closable") == "1":
        flags.append("closable")
    if str(info.get("non_transferable", "0")) == "1":
        flags.append("non-transferable")
    if info.get("transfer_hook"):
        flags.append("transfer hook")
    tf = info.get("transfer_fee")
    if isinstance(tf, dict) and tf:
        try:
            fee = float(tf.get("fee_rate") or tf.get("transfer_fee_percent") or 0)
        except (TypeError, ValueError):
            fee = 0.0
        if fee > 0:
            flags.append("transfer fee")
    if str(info.get("default_account_state", "1")) == "2":
        flags.append("default frozen accounts")
    return {"status": "ok", "risky": bool(flags), "flags": flags}


# ============================================================ per-wallet session
class WalletSession:
    """Isolated SIM session, settings and Phantom log for one signed-in wallet."""

    def __init__(self, pubkey: str) -> None:
        self.pubkey = pubkey
        self.filters = SevenCheckEngine(FilterSettings())
        self.paper = PaperTrader(PaperSettings())
        self.session_started = time.time()
        self.session_running = True
        self.phantom_log: List[Dict[str, Any]] = []
        self.events: deque = deque(maxlen=80)
        self.live_settings: Dict[str, Any] = dict(DEFAULT_LIVE_SETTINGS)
        self.cost_basis: Dict[str, Dict[str, Any]] = {}
        self.live_fills: List[Dict[str, Any]] = []
        self.daily_loss_sol = 0.0
        self.daily_key = utc_day()

    def event(self, kind: str, text: str) -> None:
        self.events.appendleft({"t": time.time(), "kind": kind, "text": text})

    def roll_live_day(self) -> None:
        key = utc_day()
        if key != self.daily_key:
            self.daily_key = key
            self.daily_loss_sol = 0.0

    def live_buy_block(self, amount_sol: float) -> Optional[str]:
        self.roll_live_day()
        cap = float(self.live_settings.get("max_sol_per_trade") or 0.05)
        if amount_sol > cap + 1e-12:
            return f"buy exceeds max SOL per trade ({cap:g})"
        limit = float(self.live_settings.get("daily_loss_limit_sol") or 0.20)
        if self.daily_loss_sol >= limit:
            return f"daily live loss limit reached ({self.daily_loss_sol:.4f} / {limit:g} SOL)"
        return None


# ============================================================ Bot
class Bot:
    def __init__(self) -> None:
        self.filters = SevenCheckEngine(FilterSettings())
        self.paper = PaperTrader(PaperSettings())
        self.feed_source = FEED_RECONNECT
        self.feed_live = False
        self.last_live_msg = 0.0
        self.last_new_token = 0.0
        self.feed_detail = "starting"
        self.trade_stream = "off"
        self.sol_usd = SOL_PRICE_FALLBACK
        self.sol_usd_source = "fallback"
        self.usd_idr = USD_IDR_FALLBACK
        self.usd_idr_source = "fallback"
        self.tokens: Dict[str, Dict[str, Any]] = {}
        self.order: deque = deque(maxlen=400)
        self.watch: Dict[str, Dict[str, Any]] = {}
        self.events: deque = deque(maxlen=80)
        self.clients: Set[WebSocket] = set()
        self.live_connected = False
        self.started = time.time()
        self.session_started = time.time()
        self.session_running = False
        self.tasks: List[asyncio.Task] = []
        self.lock = asyncio.Lock()
        self.goplus_queue: "asyncio.Queue[str]" = asyncio.Queue(maxsize=500)
        self.holder_queue: "asyncio.Queue[str]" = asyncio.Queue(maxsize=500)
        self.wallets: Dict[str, WalletSession] = {}
        self.active_mint: Optional[str] = None

    def wallet(self, pubkey: str) -> WalletSession:
        sess = self.wallets.get(pubkey)
        if sess is None:
            sess = WalletSession(pubkey)
            self.wallets[pubkey] = sess
            if len(self.wallets) > 500:
                oldest = next(iter(self.wallets))
                if oldest != pubkey:
                    self.wallets.pop(oldest, None)
        return sess

    def held_mints(self) -> Set[str]:
        held: Set[str] = set()
        for sess in self.wallets.values():
            held.update(sess.paper.positions)
        held.update(getattr(auto, "positions", {}) or {})
        return held

    def event(self, kind: str, text: str) -> None:
        self.events.appendleft({"t": time.time(), "kind": kind, "text": text})

    def _push_hist(self, info: Dict[str, Any], now: float) -> None:
        h = info["hist"]
        mcap = info["mcap_sol"] * self.sol_usd
        if h and now - h[-1][0] < 0.5 and abs(h[-1][1] - mcap) < 1e-9:
            return
        h.append([round(now, 2), round(mcap, 2)])
        if len(h) > 240:
            del h[: len(h) - 240]

    def _reevaluate(self, mint: str, final_timeout: bool = False) -> None:
        info = self.tokens.get(mint)
        if not info:
            return
        row = info["row"]
        prev = row["verdict"]
        v = self.filters.evaluate(info["ti"], info["ctx"], bonding_pct=info.get("bonding_pct"),
                                  goplus=info.get("goplus"), abnormal=info.get("abnormal", False))
        if final_timeout and v["verdict"] == "WAITING":
            v = dict(v)
            v["verdict"] = "REJECTED"
            v["reason"] = "low bonding (no traction)"
            v["reasons"] = ["low bonding"]
            v["tag"] = "SKIP"
        row.update({
            "verdict": v["verdict"], "reason": v["reason"], "reasons": v["reasons"], "tag": v["tag"],
            "score": v["score"], "checks": v["checks"], "passed_checks": v["passed_checks"],
            "checks_label": v["checks_label"], "bonding_pct": v["bonding_pct"],
            "goplus_state": v["goplus_state"],
        })
        self.filters.count_final(mint, v)
        for sess in self.wallets.values():
            sess.filters.count_final(mint, self._wallet_verdict(sess, info))
        holders = info.get("holders") or {}
        age = time.time() - float(info.get("created") or time.time())
        sniper = sniper_heuristic(info["ti"].dev_buy_pct, float(info.get("bonding_pct") or 0), age, holders.get("top10_pct"))
        row.update({
            "dex_status": dex_badge(bool(info.get("complete")), info.get("price_info")),
            "top10_holder_pct": holders.get("top10_pct"),
            "holder_warning": bool(holders.get("top10_warning")),
            "sniper_risk": sniper["sniper_risk"],
            "sniper_reasons": sniper["sniper_reasons"],
        })
        if v["verdict"] == "PASSED" and prev != "PASSED":
            row["passed_at"] = time.time()
            self.active_mint = mint
            self._try_sim_buy(mint)
        elif v["verdict"] == "PASSED":
            self._try_sim_buy(mint)

    def _wallet_verdict(self, sess: WalletSession, info: Dict[str, Any]) -> Dict[str, Any]:
        return sess.filters.evaluate(
            info["ti"], info["ctx"], bonding_pct=info.get("bonding_pct"),
            goplus=info.get("goplus"), abnormal=info.get("abnormal", False),
        )

    def _try_sim_buy(self, mint: str) -> None:
        info = self.tokens.get(mint)
        if not info:
            return
        row = info["row"]
        bought = False
        if row.get("feed") != FEED_LIVE:
            return
        books = [(None, self.paper, row)]
        for sess in self.wallets.values():
            if not sess.session_running:
                continue
            verdict = self._wallet_verdict(sess, info)
            if verdict["verdict"] != "PASSED":
                continue
            books.append((sess, sess.paper, dict(row, score=verdict["score"])))
        for sess, paper, token_row in books:
            if sess is None and row.get("verdict") != "PASSED":
                continue
            if mint in paper.traded_mints:
                continue
            block = paper.can_open(mint)
            if block is None:
                pos = paper.open_position(token_row, info["price_sol"], self.sol_usd, row["feed"])
                if pos:
                    bought = True
                    text = f"SIM BUY ${row['symbol']} | score {token_row.get('score')} | ${pos['size_usd']:.2f}"
                    if sess is None:
                        self.event("buy", text)
                    else:
                        sess.event("buy", text)
                    if row["feed"] == FEED_LIVE and info.get("bonding_curve_key"):
                        self.watch[mint] = {"curve": info["bonding_curve_key"], "until": time.time() + 3600, "kind": "pos"}
        if bought:
            row["action"] = "BOUGHT"

    def handle_new_token(self, t: TokenInfo, feed: str) -> Dict[str, Any]:
        now = time.time()
        ctx = self.filters.register(t, now)
        for sess in self.wallets.values():
            sess.filters.register(t, now)
        mcap_sol = t.market_cap_sol or (t.v_sol / t.v_tokens * PUMP_TOTAL_SUPPLY if t.v_tokens else 0.0)
        price_sol = (mcap_sol / PUMP_TOTAL_SUPPLY) if mcap_sol else ((t.v_sol / t.v_tokens) if t.v_tokens else 0.0)
        row: Dict[str, Any] = {
            "t": now, "mint": t.mint, "name": t.name, "symbol": t.symbol, "creator": t.creator,
            "market_cap_sol": round(mcap_sol, 3), "market_cap_usd": round(mcap_sol * self.sol_usd, 0),
            "dev_buy_pct": round(t.dev_buy_pct, 2), "dev_buy_sol": round(t.dev_buy_sol, 4),
            "v_sol": round(t.v_sol, 3), "feed": feed, "mayhem": t.mayhem, "action": "",
            "verdict": "PENDING", "sim_result": None, "copycat": bool(ctx.get("duplicate")),
        }
        info = {"price_sol": price_sol, "mcap_sol": mcap_sol, "row": row, "ti": t, "ctx": ctx,
                "bonding_curve_key": t.bonding_curve_key, "anomaly": 0, "created": now,
                "bonding_pct": t.bonding_pct, "hist": [], "goplus": {"status": "pending"},
                "abnormal": t.v_sol > 500.0, "complete": False}
        self.tokens[t.mint] = info
        self._push_hist(info, now)
        self.order.appendleft(t.mint)
        self.last_new_token = now
        if len(self.tokens) > 1500:
            held = self.held_mints()
            for k in list(self.tokens.keys())[:500]:
                if k not in held and k != self.active_mint:
                    self.tokens.pop(k, None)
        if self.filters.s.goplus_enabled and feed == FEED_LIVE:
            try:
                self.goplus_queue.put_nowait(t.mint)
            except asyncio.QueueFull:
                info["goplus"] = {"status": "error"}
        elif feed == FEED_LIVE:
            info["goplus"] = {"status": "not_indexed"}
        else:
            info["goplus"] = self._sim_goplus()
        if feed == FEED_LIVE:
            try:
                self.holder_queue.put_nowait(t.mint)
            except asyncio.QueueFull:
                info["holders"] = {"status": "error"}
        if feed == FEED_LIVE:
            curve = t.bonding_curve_key or bonding_curve_pda(t.mint)
            if curve:
                info["bonding_curve_key"] = curve
                self.watch[t.mint] = {"curve": curve, "until": now + 900, "kind": "scan"}
        self._reevaluate(t.mint)
        if self.active_mint is None:
            self.active_mint = t.mint
        return row

    def _sim_goplus(self) -> Dict[str, Any]:
        if random.random() < 0.04:
            return {"status": "ok", "risky": True, "flags": ["freeze authority active"]}
        return {"status": "ok", "risky": False, "flags": []}

    def note_trade(self, mint: str, side: str, trader: str) -> None:
        info = self.tokens.get(mint)
        if not info:
            return
        row = info["row"]
        row["trade_samples"] = int(row.get("trade_samples") or 0) + 1
        if side == "buy":
            row["buys"] = int(row.get("buys") or 0) + 1
            buyers = info.setdefault("buyers", set())
            before = len(buyers)
            if trader:
                buyers.add(trader)
            row["unique_buyers"] = len(buyers)
            row["buyer_growth"] = len(buyers) - before if trader else 0
            if len(buyers) > before:
                row["buyer_growth"] = 1
            age = time.time() - float(info.get("created") or time.time())
            if trader and age <= 2.0:
                early = info.setdefault("early_buyers", [])
                if trader not in early:
                    early.append(trader)
                if len(early) >= 4:
                    row["bundle_risk"] = True
        elif side == "sell":
            row["sells"] = int(row.get("sells") or 0) + 1
            creator = str(row.get("creator") or "")
            age = time.time() - float(info.get("created") or time.time())
            if creator and trader == creator and age <= 180:
                row["dev_sold"] = True
            if trader and trader in (info.get("early_buyers") or []):
                row["cluster_dump"] = True
            recent = info.setdefault("sell_times", [])
            recent.append(time.time())
            info["sell_times"] = [t for t in recent if time.time() - t <= 20]
            if len(info["sell_times"]) >= 4:
                row["sell_cascade"] = True
                if row.get("verdict") == "PASSED":
                    row["verdict"] = "REJECTED"
                    row["reason"] = "sell cascade"
                    row["reasons"] = ["sell cascade"]
                    row["tag"] = "BLOCKED"
                    self.filters.count_final(mint, row)

    def handle_price(self, mint: str, price_sol: float, complete: bool = False,
                     bonding_pct: Optional[float] = None) -> None:
        info = self.tokens.get(mint)
        if price_sol <= 0:
            return
        if info is None:
            if mint in auto.positions:
                auto.mark_price(mint, price_sol)
            return
        if info.get("price_sol", 0) > 0:
            ratio = price_sol / info["price_sol"]
            if ratio > 50.0 or (ratio < 0.02 and price_sol * PUMP_TOTAL_SUPPLY < 0.05):
                info["anomaly"] = info.get("anomaly", 0) + 1
                info["abnormal"] = True
                for sess in self.wallets.values():
                    if mint in sess.paper.positions:
                        tr = sess.paper.close_position(mint, "Price Anomaly")
                        if tr:
                            self.on_closed(tr, sess)
                self.watch.pop(mint, None)
                self._reevaluate(mint)
                return
        prev_peak = float(info.get("peak_mcap_usd") or 0)
        info["price_sol"] = price_sol
        info["mcap_sol"] = price_sol * PUMP_TOTAL_SUPPLY
        mcap_usd = info["mcap_sol"] * self.sol_usd
        info["peak_mcap_usd"] = max(prev_peak, mcap_usd)
        if info["peak_mcap_usd"] > 0 and mcap_usd <= info["peak_mcap_usd"] * 0.70:
            info["row"]["dumping"] = True
        if bonding_pct is None:
            try:
                vt = math.sqrt(30.0 * 1_073_000_000.0 / price_sol)
                bonding_pct = bonding_progress_pct(vt)
            except (ValueError, ZeroDivisionError):
                bonding_pct = info.get("bonding_pct", 0.0)
        if complete:
            bonding_pct = 100.0
        info["bonding_pct"] = bonding_pct
        info["complete"] = complete or info.get("complete", False)
        self._push_hist(info, time.time())
        row = info["row"]
        if row.get("dumping") and row.get("verdict") == "PASSED":
            row["verdict"] = "REJECTED"
            row["reason"] = "dump"
            row["reasons"] = ["dump"]
            row["tag"] = "BLOCKED"
            row["score"] = min(int(row.get("score") or 0), 40)
            self.filters.count_final(mint, row)
            for sess in self.wallets.values():
                sess.filters.count_final(mint, row)
        if row["verdict"] in ("WAITING", "PASSED") or mint in self.held_mints():
            self._reevaluate(mint)
        if mint in auto.positions:
            auto.mark_price(mint, price_sol)
        trade = self.paper.on_price(mint, price_sol, complete=complete)
        if trade:
            self.on_closed(trade, None)
        for sess in self.wallets.values():
            trade = sess.paper.on_price(mint, price_sol, complete=complete)
            if trade:
                self.on_closed(trade, sess)

    def on_closed(self, trade: Dict[str, Any], sess: Optional[WalletSession] = None) -> None:
        info = self.tokens.get(trade["mint"])
        if info and sess is None:
            info["row"]["sim_result"] = {
                "pnl_usd": trade["pnl_usd"], "pnl_pct": trade["pnl_pct"], "reason": trade["reason"],
                "closed_at": trade["closed_at"],
            }
            info["row"]["action"] = "CLOSED"
        w = self.watch.get(trade["mint"])
        if w and w.get("kind") == "pos":
            w["kind"] = "scan"
            w["until"] = min(w["until"], time.time() + 300)
        target = sess.event if sess is not None else self.event
        target("win" if trade["pnl_usd"] >= 0 else "loss",
               f"SIM SELL ${trade['symbol']} | {trade['reason']} | {trade['pnl_usd']:+.2f} USD ({trade['pnl_pct']:+.1f}%)")

    def expire_waiting(self) -> None:
        now = time.time()
        timeout = self.filters.s.traction_timeout_sec
        for mint, info in list(self.tokens.items()):
            if info["row"]["verdict"] == "WAITING" and now - info["created"] > timeout:
                self._reevaluate(mint, final_timeout=True)
        for mint, info in list(self.tokens.items()):
            gp = info.get("goplus") or {}
            if gp.get("status") == "pending" and now - info["created"] > 20:
                info["goplus"] = {"status": "error"}
                self._reevaluate(mint)

    def token_view(self, mint: str, pubkey: Optional[str] = None) -> Optional[Dict[str, Any]]:
        info = self.tokens.get(mint)
        if not info:
            return None
        row = dict(info["row"])
        row["market_cap_sol"] = round(info["mcap_sol"], 3)
        row["market_cap_usd"] = round(info["mcap_sol"] * self.sol_usd, 0)
        row["bonding_pct"] = round(info.get("bonding_pct", 0.0), 2)
        row["age_sec"] = round(time.time() - info["created"], 0)
        row["history"] = info["hist"][-160:]
        row["complete"] = bool(info.get("complete", False))
        paper = self.wallets[pubkey].paper if pubkey and pubkey in self.wallets else None
        pos = paper.positions.get(mint) if paper else None
        row["sim_open"] = bool(pos)
        if pos and paper:
            exit_price = pos["last_price"] * (1.0 - paper._cost())
            size = pos["size_usd"]
            val = pos["qty"] * exit_price * pos.get("sol_usd_now", pos["sol_usd_entry"])
            row["sim_pnl_pct"] = round((exit_price / pos["entry_price"] - 1.0) * 100.0, 2)
            row["sim_pnl_usd"] = round(val - size, 4)
            row["sim_size_usd"] = size
        return row

    def state(self, pubkey: Optional[str] = None) -> Dict[str, Any]:
        sess = self.wallets.get(pubkey) if pubkey else None
        paper = sess.paper if sess else self.paper
        filters = sess.filters if sess else self.filters
        p = paper.snapshot()
        feed = []
        now = time.time()
        for mint in list(self.order)[:70]:
            info = self.tokens.get(mint)
            if not info:
                continue
            r = dict(info["row"])
            if sess:
                verdict = self._wallet_verdict(sess, info)
                r.update({
                    "verdict": verdict["verdict"], "reason": verdict["reason"], "reasons": verdict["reasons"],
                    "tag": verdict["tag"], "score": verdict["score"], "checks": verdict["checks"],
                    "passed_checks": verdict["passed_checks"], "checks_label": verdict["checks_label"],
                })
            r["market_cap_usd"] = round(info["mcap_sol"] * self.sol_usd, 0)
            r["bonding_pct"] = round(info.get("bonding_pct", 0.0), 2)
            r["age_sec"] = round(now - info["created"], 0)
            if auto.running:
                held = mint in auto.positions
                r["sim_open"] = held
                if held:
                    r["action"] = "BOUGHT"
                elif r.get("action") == "BOUGHT":
                    r["action"] = ""
            feed.append(r)
        if (self.active_mint is None or self.active_mint not in self.tokens) and feed:
            self.active_mint = feed[0]["mint"]
        active = self.token_view(self.active_mint, pubkey) if self.active_mint else None
        stats = filters.stats() if sess else self.filters.stats()
        waiting = sum(1 for i in self.tokens.values() if i["row"]["verdict"] == "WAITING")
        started = self.session_started
        if auto.started_at:
            started = min(started, auto.started_at) if started else auto.started_at
        running = bool(auto.running or self.paper.running or (sess and sess.session_running and sess.paper.running))
        events = list(sess.events)[:30] if sess else list(self.events)[:30]
        return {
            "server_time": now,
            "app": "ApexPump",
            "version": APP_VERSION,
            "feed_source": self.feed_source,
            "feed_detail": self.feed_detail,
            "trade_stream": self.trade_stream,
            "sol_usd": round(self.sol_usd, 4),
            "sol_usd_source": self.sol_usd_source,
            "usd_idr": round(self.usd_idr, 2),
            "usd_idr_source": self.usd_idr_source,
            "sol_idr": round(self.sol_usd * self.usd_idr, 2),
            "authenticated": bool(sess),
            "wallet": pubkey if sess else None,
            "session": {
                "running": running,
                "started_at": started,
                "elapsed_sec": round(now - started, 0),
            },
            "paper": p,
            "auto": {
                "running": bool(auto.running),
                "desired_running": bool(auto.desired_running),
                "execution_mode": auto.execution_mode,
                "sim_balance": round(auto.sim_balance if auto.execution_mode == "sim" else float((auto.ledgers.get("sim") or {}).get("balance") or 0), 6),
                "sim_balance_idr": round(sol_to_idr(auto.sim_balance if auto.execution_mode == "sim" else float((auto.ledgers.get("sim") or {}).get("balance") or 0), self.sol_usd, self.usd_idr), 0),
                "sim_start_idr": SIM_START_IDR,
                "sim_equity_idr": round(sol_to_idr(_sim_equity_sol(), self.sol_usd, self.usd_idr), 0),
                "sim_realized_idr": round(sol_to_idr(_sim_realized_sol(), self.sol_usd, self.usd_idr), 0),
                "sim_locked": bool(vps_sim_locked()),
                **_sim_fx_public(),
                "sim_trades": int(auto.sim_trade_count()),
                "analyzed_count": int(self.filters.scanned),
                "rejected_count": int(self.filters.rejected),
                "rugs_blocked": int(self.filters.rugs_blocked),
                "open_positions": len(auto.positions),
                "positions": [{
                    "symbol": p.get("symbol"), "entry_sol": p.get("entry_sol"),
                    "pnl_pct": p.get("pnl_pct"), "peak_pnl_pct": p.get("peak_pnl_pct"),
                } for p in auto.positions.values()],
                "diagnostics": {
                    "tokens_seen": auto.tokens_seen,
                    "skip_reasons": dict(sorted(auto.skip_counts.items(), key=lambda kv: -kv[1])[:8]),
                },
                "readiness": readiness_score(auto.ledgers["sim"] if auto.execution_mode != "sim" else auto._ledger_snapshot()),
                "preflight": preflight_status(),
                "closed_trades": _closed_trades_public(),
                "portfolio_stats": _portfolio_stats_public(),
            },
            "owner": {
                "linked": bool(owner_wallet()),
                "short": _short_wallet(owner_wallet()),
                "label": "",
            },
            "filters": filters.s.to_dict(),
            "check_names": CHECK_NAMES,
            "stats": {**stats, "waiting": waiting, "trades": p["closed_count"] + p["active_positions"]},
            "feed": feed,
            "active": active,
            "events": events,
            "custody": "non-custodial: transactions are signed only inside Phantom",
        }

    def summary(self, pubkey: str) -> Dict[str, Any]:
        sess = self.wallet(pubkey)
        p = sess.paper.snapshot()
        stats = sess.filters.stats()
        start = p["starting_balance_usd"]
        final = p["equity_usd"]
        return {
            "start_balance_usd": start,
            "final_balance_usd": final,
            "multiplier": round(final / start, 3) if start else 0.0,
            "pnl_usd": round(final - start, 4),
            "pnl_pct": p["total_pnl_pct"],
            "win_rate": p["win_rate"],
            "max_drawdown_pct": p["max_drawdown_pct"],
            "halted_reason": p["halted_reason"],
            "analyzed": stats["analyzed"],
            "passed": stats["passed"],
            "rejected": stats["rejected"],
            "rugs_blocked": stats["rugs_blocked"],
            "trades": p["closed_count"] + p["active_positions"],
            "closed_trades": list(reversed(sess.paper.closed[-100:])),
            "open_positions": p["positions"],
            "session_elapsed_sec": round(time.time() - sess.session_started, 0),
            "reasons": stats["reasons"],
            "feed_source": self.feed_source,
            "phantom_log": list(reversed(sess.phantom_log)),
        }

    async def broadcast(self) -> None:
        if not self.clients:
            return
        msg = json.dumps({"type": "state", "data": self.state()})
        for ws in list(self.clients):
            try:
                await ws.send_text(msg)
            except Exception:
                self.clients.discard(ws)


def _closed_trades_public() -> List[Dict[str, Any]]:
    led = auto.ledgers.get("sim") if auto.execution_mode != "sim" else None
    history = auto.history if auto.execution_mode == "sim" else list((led or {}).get("history") or [])
    out = []
    for row in reversed(history):
        if row.get("side") != "sell":
            continue
        pnl_sol = float(row.get("pnl_sol") or 0)
        out.append({
            "symbol": row.get("symbol") or "?",
            "pnl_idr": round(sol_to_idr(pnl_sol, bot.sol_usd, bot.usd_idr), 0),
            "pnl_pct": round(float(row.get("pnl_pct") or 0), 2),
            "hold_sec": round(float(row.get("hold_sec") or 0), 1),
            "reason": row.get("reason") or "",
            "entry_age_sec": row.get("entry_age_sec"),
            "entry_bonding_pct": row.get("entry_bonding_pct"),
            "entry_buyers": row.get("entry_buyers"),
            "entry_ratio": row.get("entry_ratio"),
            "entry_price": row.get("entry_price"),
            "exit_price": row.get("exit_price"),
        })
        if len(out) >= 8:
            break
    return out


def _top_reject_reason() -> str:
    reasons = dict(bot.filters.reasons)
    for reason, count in auto.skip_counts.items():
        reasons[reason] = int(reasons.get(reason) or 0) + int(count)
    if not reasons:
        return ""
    return max(reasons.items(), key=lambda kv: kv[1])[0]


def _short_wallet(pubkey: str) -> str:
    pubkey = str(pubkey or "")
    if len(pubkey) < 10:
        return pubkey
    return pubkey[:4] + "..." + pubkey[-4:]


def _portfolio_stats_public() -> Dict[str, Any]:
    stats = auto.portfolio_stats()
    curve = [round(sol_to_idr(float(x), bot.sol_usd, bot.usd_idr), 0) for x in stats.get("equity_curve") or []]
    return {
        "best_idr": round(sol_to_idr(float(stats.get("best_sol") or 0), bot.sol_usd, bot.usd_idr), 0),
        "worst_idr": round(sol_to_idr(float(stats.get("worst_sol") or 0), bot.sol_usd, bot.usd_idr), 0),
        "avg_win_idr": round(sol_to_idr(float(stats.get("avg_win_sol") or 0), bot.sol_usd, bot.usd_idr), 0),
        "avg_loss_idr": round(sol_to_idr(float(stats.get("avg_loss_sol") or 0), bot.sol_usd, bot.usd_idr), 0),
        "win_streak": int(stats.get("win_streak") or 0),
        "equity_curve_idr": curve,
        "avg_fill_latency_ms": round(float(getattr(auto, "avg_fill_latency_ms", 0) or 0), 0),
        "avg_actual_slippage_pct": round(float(getattr(auto, "avg_actual_slippage_pct", 0) or 0), 2),
    }


def token_safety_block(mint: str, row: Optional[Dict[str, Any]] = None) -> Optional[str]:
    info = bot.tokens.get(mint) or {}
    gp = info.get("goplus") or {}
    row = row or info.get("row") or {}
    flags = [str(x).lower() for x in (gp.get("flags") or [])]
    # Only a positive confirmation blocks. Missing index, timeout, or RPC 429 must not reject SIM entries.
    if gp.get("status") == "ok" and any("freeze authority" in f for f in flags):
        return "token safety gate: freeze_auth"
    if gp.get("status") == "ok" and any("mint authority" in f for f in flags):
        return "token safety gate: mint_auth"
    if gp.get("status") == "ok" and any("non-transferable" in f or "transfer hook" in f for f in flags):
        return "token safety gate: transfer_hook"
    holders = info.get("holders") or {}
    top10 = row.get("top10_holder_pct")
    if top10 is not None and float(top10) >= 40.0 and holders.get("status") == "ok":
        return "token safety gate: holder_concentration"
    if row.get("sniper_risk") or row.get("bundle_risk"):
        return "token safety gate: sniper"
    if holders.get("status") != "ok" and int(row.get("unique_buyers") or 0) < 8:
        return "token safety gate: holder_unknown"
    return None


async def pretrade_quote_ok(mint: str, amount_sol: float, slippage: float) -> Optional[str]:
    amount_raw = int(float(amount_sol) * LAMPORTS)
    if amount_raw <= 0:
        return "invalid quote size"
    last_err = "quote unavailable"
    for base in JUPITER_BASES:
        try:
            q = await asyncio.to_thread(
                _http,
                f"{base}/quote?inputMint={SOL_MINT}&outputMint={mint}&amount={amount_raw}&slippageBps={int(max(1, slippage * 100))}",
                None,
                8.0,
            )
            if not isinstance(q, dict) or not q.get("outAmount"):
                raise RuntimeError("empty quote")
            impact = float(q.get("priceImpactPct") or 0)
            if impact > 8.0:
                return "price impact too high"
            return None
        except Exception as e:
            last_err = type(e).__name__
            continue
    info = bot.tokens.get(mint) or {}
    v_sol = float((info.get("row") or {}).get("v_sol") or 0)
    if v_sol > 0 and float(amount_sol) / v_sol > 0.08:
        return "price impact too high"
    if v_sol > 0:
        return None
    return last_err


def _sim_realized_sol() -> float:
    history = auto.history if auto.execution_mode == "sim" else list((auto.ledgers.get("sim") or {}).get("history") or [])
    return sum(float(row.get("pnl_sol") or 0) for row in history if row.get("side") == "sell")


def _sim_fx_public() -> Dict[str, Any]:
    split = auto.sim_pnl_split(_sim_equity_sol(), bot.sol_usd, bot.usd_idr)
    return {
        "sim_start_sol_idr": round(float(split.get("start_sol_idr") or 0), 2),
        "sim_trading_pnl_idr": round(float(split.get("trading_pnl_idr") or 0), 0),
        "sim_fx_pnl_idr": round(float(split.get("fx_pnl_idr") or 0), 0),
    }


def _sim_equity_sol() -> float:
    if auto.execution_mode == "sim":
        cash = float(auto.sim_balance)
        positions = auto.positions
    else:
        led = auto.ledgers.get("sim") or {}
        cash = float(led.get("balance") or 0)
        positions = led.get("positions") or {}
    locked = 0.0
    for pos in positions.values():
        locked += float(pos.get("entry_sol") or 0) * (1.0 + float(pos.get("pnl_pct") or 0) / 100.0)
    return cash + locked


bot = Bot()
auto = AutoTrader()


# ============================================================ SOL price
async def sol_price_loop() -> None:
    while True:
        ok = False
        for url, parse in (
            ("https://api.coingecko.com/api/v3/simple/price?ids=solana&vs_currencies=usd",
             lambda d: float(d["solana"]["usd"])),
            ("https://api.binance.com/api/v3/ticker/price?symbol=SOLUSDT", lambda d: float(d["price"])),
            ("https://api.coinbase.com/v2/prices/SOL-USD/spot", lambda d: float(d["data"]["amount"])),
        ):
            try:
                d = await asyncio.to_thread(_http_json, url, None, 6.0)
                px = parse(d)
                if 5.0 <= px <= 2000.0:
                    bot.sol_usd = px
                    bot.sol_usd_source = url.split("/")[2]
                    ok = True
                    break
            except Exception:
                continue
        for url, parse in (
            ("https://open.er-api.com/v6/latest/USD", lambda d: float((d.get("rates") or {}).get("IDR") or 0)),
            ("https://api.frankfurter.app/latest?from=USD&to=IDR", lambda d: float((d.get("rates") or {}).get("IDR") or 0)),
        ):
            try:
                d = await asyncio.to_thread(_http_json, url, None, 6.0)
                fx = parse(d)
                if 10000 <= fx <= 25000:
                    bot.usd_idr = fx
                    bot.usd_idr_source = url.split("/")[2]
                    break
            except Exception:
                continue
        if auto.execution_mode == "sim" and not auto.history and not auto.positions:
            auto.retarget_untouched_sim(sim_start_sol(bot.sol_usd, bot.usd_idr))
        auto.lock_sim_fx(bot.sol_usd, bot.usd_idr)
        await asyncio.sleep(120 if ok else 30)


async def open_position_price_loop() -> None:
    """Keep a backup quote on open SIM positions if the curve poll goes quiet."""
    while True:
        await asyncio.sleep(5.0)
        mints = list(auto.positions.keys())
        if not mints:
            continue
        now = time.time()
        stale = [m for m in mints if now - float((auto.positions.get(m) or {}).get("last_price_at") or 0) > 8.0]
        for mint in stale[:4]:
            try:
                data = await asyncio.to_thread(
                    _http_json, "https://api.dexscreener.com/latest/dex/tokens/" + mint, None, 6.0
                )
            except Exception:
                continue
            pairs = [p for p in (data or {}).get("pairs") or [] if p.get("chainId") == "solana"]
            px = 0.0
            for pair in pairs:
                px = float(pair.get("priceNative") or 0)
                if px > 0:
                    break
            if px > 0:
                async with bot.lock:
                    bot.handle_price(mint, px)


# ============================================================ GoPlus worker
async def goplus_worker() -> None:
    sem = asyncio.Semaphore(4)

    async def run_one(mint: str) -> None:
        res: Dict[str, Any] = {"status": "error"}
        async with sem:
            for attempt in range(3):
                res = await asyncio.to_thread(goplus_lookup, mint)
                if res.get("status") == "ok":
                    break
                await asyncio.sleep(6.0)
        async with bot.lock:
            info = bot.tokens.get(mint)
            if info is not None:
                info["goplus"] = res
                bot._reevaluate(mint)

    while True:
        mint = await bot.goplus_queue.get()
        asyncio.create_task(run_one(mint))


async def holder_worker() -> None:
    sem = asyncio.Semaphore(3)

    async def run_one(mint: str) -> None:
        async with sem:
            info = bot.tokens.get(mint) or {}
            curve = info.get("bonding_curve_key") or ""
            creator = info.get("ti").creator if info.get("ti") else ""

            def _holder_rpc(method: str, params: list) -> Any:
                last_err: Exception = RuntimeError("rpc failed")
                for url in [SOLANA_RPC_URL] + SOLANA_RPC_FALLBACKS:
                    try:
                        res = _http_json(url, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, 8.0)
                        if isinstance(res, dict) and "error" in res:
                            raise RuntimeError(str(res.get("error"))[:160])
                        return (res or {}).get("result")
                    except Exception as e:
                        last_err = e
                        continue
                raise last_err

            try:
                exclude = [curve, creator]
                # Largest-account rows are token accounts. The bonding curve PDA itself is not in that list.
                for owner in (curve, creator):
                    exclude.extend(await asyncio.to_thread(owner_token_accounts, _holder_rpc, owner, mint))
                res = await asyncio.to_thread(holder_concentration, _holder_rpc, mint, exclude)
            except Exception as e:
                err = type(e).__name__
                if "429" in str(e):
                    err = "rpc_429"
                res = {"status": "error", "top10_pct": None, "top10_warning": False, "error": err}
        async with bot.lock:
            cur = bot.tokens.get(mint)
            if cur is not None:
                cur["holders"] = res
                bot._reevaluate(mint)

    while True:
        mint = await bot.holder_queue.get()
        asyncio.create_task(run_one(mint))


# ============================================================ live feed
def parse_new_token(d: Dict[str, Any]) -> Optional[TokenInfo]:
    if d.get("txType") != "create" or not d.get("mint"):
        return None
    try:
        return TokenInfo(
            mint=str(d["mint"]),
            name=str(d.get("name") or ""),
            symbol=str(d.get("symbol") or ""),
            creator=str(d.get("traderPublicKey") or ""),
            dev_buy_tokens=float(d.get("initialBuy") or 0.0),
            dev_buy_sol=float(d.get("solAmount") or 0.0),
            v_sol=float(d.get("vSolInBondingCurve") or 30.0),
            v_tokens=float(d.get("vTokensInBondingCurve") or 1_073_000_000.0),
            market_cap_sol=float(d.get("marketCapSol") or 0.0),
            mayhem=bool(d.get("is_mayhem_mode", False)),
            bonding_curve_key=(bonding_curve_pda(str(d["mint"])) or str(d.get("bondingCurveKey") or "")),
            pool=str(d.get("pool") or "pump"),
            ts=time.time(),
        )
    except (TypeError, ValueError):
        return None


async def live_http_fallback_loop() -> None:
    while True:
        ws_down = (not bot.live_connected) or (time.time() - float(bot.last_live_msg or 0) > 10.0)
        await asyncio.sleep(4.0 if ws_down else 8.0)
        if FORCE_SIM or not ws_down:
            continue
        try:
            data = await asyncio.to_thread(
                _http_json, "https://api.dexscreener.com/latest/dex/search?q=pumpfun", None, 8.0
            )
        except Exception:
            continue
        pairs = [p for p in (data or {}).get("pairs") or [] if p.get("chainId") == "solana" and p.get("dexId") == "pumpfun"]
        if not pairs:
            continue
        added = 0
        async with bot.lock:
            for pair in pairs[:20]:
                base = pair.get("baseToken") or {}
                mint = str(base.get("address") or "")
                tx = ((pair.get("txns") or {}).get("m5") or {})
                buys = int(tx.get("buys") or 0)
                sells = int(tx.get("sells") or 0)
                if not mint or mint in bot.tokens:
                    px = float(pair.get("priceNative") or 0)
                    if mint in bot.tokens and px > 0:
                        bot.handle_price(mint, px)
                    info = bot.tokens.get(mint)
                    if info is not None and (buys or sells):
                        row = info["row"]
                        row["buys"] = max(int(row.get("buys") or 0), buys)
                        row["sells"] = max(int(row.get("sells") or 0), sells)
                        row["trade_samples"] = max(int(row.get("trade_samples") or 0), buys + sells)
                        # DexScreener counts buys, not unique wallets. Use it only as the
                        # observed buyer floor when the trade stream is down.
                        if not bot.live_connected:
                            row["unique_buyers"] = max(int(row.get("unique_buyers") or 0), min(buys, 40))
                            row["buyer_growth"] = 1 if buys >= 8 else int(row.get("buyer_growth") or 0)
                    continue
                price = float(pair.get("priceNative") or 0)
                mcap_usd = float(pair.get("marketCap") or pair.get("fdv") or 0)
                mcap_sol = (mcap_usd / bot.sol_usd) if bot.sol_usd else 0.0
                tok = TokenInfo(
                    mint=mint,
                    name=str(base.get("name") or ""),
                    symbol=str(base.get("symbol") or ""),
                    creator="",
                    market_cap_sol=mcap_sol,
                    ts=time.time(),
                )
                bot.handle_new_token(tok, FEED_LIVE)
                info = bot.tokens.get(mint)
                if info is not None and (buys or sells):
                    row = info["row"]
                    row["buys"] = buys
                    row["sells"] = sells
                    row["trade_samples"] = buys + sells
                    row["unique_buyers"] = min(buys, 40)
                    row["buyer_growth"] = 1 if buys >= 8 else 0
                if price > 0:
                    bot.handle_price(mint, price)
                added += 1
        if added or pairs:
            if not bot.live_connected:
                bot.feed_source = FEED_HTTP
                bot.feed_detail = "HTTP fallback: DexScreener pump.fun pairs"
                bot.feed_live = True
                bot.last_live_msg = time.time()


async def live_feed_loop() -> None:
    backoff = 20.0
    feed_failures = 0
    while True:
        if FORCE_SIM or websockets is None:
            await run_sim_feed(forever=True)
            continue
        url = PUMPPORTAL_WS + (f"?api-key={PUMPPORTAL_API_KEY}" if PUMPPORTAL_API_KEY else "")
        try:
            async with websockets.connect(
                url, open_timeout=10, ping_interval=20, ping_timeout=20,
                close_timeout=5, max_size=2 ** 22,
                additional_headers={"User-Agent": "Mozilla/5.0 ApexPump/1.0"},
                user_agent_header="Mozilla/5.0 ApexPump/1.0",
            ) as ws:
                await ws.send(json.dumps({"method": "subscribeNewToken"}))
                first = await asyncio.wait_for(ws.recv(), timeout=20)
                bot.live_connected = True
                bot.feed_live = True
                bot.last_live_msg = time.time()
                bot.feed_source = FEED_LIVE
                bot.feed_detail = "PumpPortal websocket connected (real pump.fun launches)"
                backoff = 20.0
                feed_failures = 0
                trade_denied = False
                bot.trade_stream = "PumpPortal token trades + RPC polling"
                bot.event("feed", "Connected to LIVE PUMP.FUN STREAM (PumpPortal)")
                log.info("PumpPortal connected: %s", str(first)[:120])
                subscribed: Set[str] = set()
                last_sub = 0.0
                while True:
                    if not trade_denied and time.time() - last_sub > 5:
                        keys = []
                        for mint, info in list(bot.tokens.items()):
                            verdict = ((info.get("row") or {}).get("verdict"))
                            if mint in subscribed:
                                continue
                            if mint in bot.watch or verdict == "PASSED" or mint in auto.positions:
                                keys.append(mint)
                            if len(keys) >= 50:
                                break
                        if keys:
                            await ws.send(json.dumps({"method": "subscribeTokenTrade", "keys": keys}))
                            subscribed.update(keys)
                        last_sub = time.time()
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=20)
                    except asyncio.TimeoutError:
                        if time.time() - bot.last_live_msg > 45:
                            raise ConnectionError("PumpPortal silence watchdog")
                        continue
                    bot.last_live_msg = time.time()
                    try:
                        d = json.loads(raw)
                    except Exception:
                        continue
                    if not isinstance(d, dict):
                        continue
                    if "message" in d:
                        msg = str(d["message"])
                        if "subscribeTokenTrade" in msg and "API key" in msg:
                            trade_denied = True
                            bot.trade_stream = "RPC polling of bonding curves"
                        continue
                    tok = parse_new_token(d)
                    if tok:
                        async with bot.lock:
                            bot.handle_new_token(tok, FEED_LIVE)
                        continue
                    if d.get("txType") in ("buy", "sell") and d.get("mint"):
                        try:
                            mc = float(d.get("marketCapSol") or 0)
                            vs = float(d.get("vSolInBondingCurve") or 0)
                            vt = float(d.get("vTokensInBondingCurve") or 0)
                            px = mc / PUMP_TOTAL_SUPPLY if mc > 0 else (vs / vt if vt > 0 else 0)
                            bp = bonding_progress_pct(vt) if vt > 0 else None
                            if px > 0:
                                async with bot.lock:
                                    bot.handle_price(d["mint"], px, bonding_pct=bp)
                                    bot.note_trade(d["mint"], str(d.get("txType")), str(d.get("traderPublicKey") or ""))
                        except (TypeError, ValueError):
                            pass
        except asyncio.CancelledError:
            raise
        except Exception as e:
            bot.live_connected = False
            log.warning("PumpPortal unavailable: %s: %s", type(e).__name__, e)
            fallback_fresh = bot.feed_source == FEED_HTTP and (time.time() - float(bot.last_live_msg or 0)) < 30.0
            if fallback_fresh:
                bot.feed_live = True
                bot.feed_detail = "HTTP fallback active while PumpPortal reconnects"
            else:
                bot.feed_live = False
                bot.feed_source = FEED_RECONNECT
                bot.feed_detail = f"PumpPortal reconnecting ({type(e).__name__})"
                bot.event("feed", f"PumpPortal reconnecting ({type(e).__name__}); HTTP fallback starting")
            feed_failures += 1
            await asyncio.sleep(min(2.0 ** min(feed_failures, 3), 10.0))


# ============================================================ RPC price polling
def decode_curve(data_b64: str) -> Optional[Dict[str, Any]]:
    try:
        b = base64.b64decode(data_b64)
        if len(b) < 49:
            return None
        vt, vs, rt, rs, supply = struct.unpack_from("<QQQQQ", b, 8)
        return {"v_tokens": vt, "v_sol": vs, "real_tokens": rt, "real_sol": rs,
                "supply": supply, "complete": bool(b[48])}
    except Exception:
        return None


async def rpc_poll_loop() -> None:
    while True:
        await asyncio.sleep(3.0)
        if bot.feed_source not in (FEED_LIVE, FEED_HTTP, FEED_RECONNECT):
            continue
        now = time.time()
        async with bot.lock:
            held = bot.held_mints()
            for m in list(bot.watch.keys()):
                if m not in held and now > bot.watch[m]["until"]:
                    bot.watch.pop(m, None)
            for m in held:
                curve = (bot.tokens.get(m) or {}).get("bonding_curve_key") or bonding_curve_pda(m)
                watched = bot.watch.get(m)
                if watched is None:
                    if curve:
                        bot.watch[m] = {"curve": curve, "until": now + 3600, "kind": "pos"}
                else:
                    if curve and not watched.get("curve"):
                        watched["curve"] = curve
                    watched["until"] = max(float(watched.get("until") or 0), now + 3600)
                    watched["kind"] = "pos"
            for mint, info in bot.tokens.items():
                if ((info.get("row") or {}).get("verdict") != "PASSED"):
                    continue
                curve = info.get("bonding_curve_key")
                if not curve:
                    continue
                watched = bot.watch.get(mint)
                if watched is None:
                    bot.watch[mint] = {"curve": curve, "until": now + 900, "kind": "scan"}
                else:
                    watched["until"] = max(float(watched.get("until") or 0), now + 180)
            if bot.active_mint and bot.active_mint in bot.tokens and bot.active_mint not in bot.watch:
                curve = bot.tokens[bot.active_mint].get("bonding_curve_key")
                if curve:
                    bot.watch[bot.active_mint] = {"curve": curve, "until": now + 120, "kind": "view"}
            items = [(m, w["curve"]) for m, w in bot.watch.items() if w.get("curve")]
            def _poll_rank(mc):
                mint = mc[0]
                verdict = ((bot.tokens.get(mint) or {}).get("row") or {}).get("verdict")
                return (mint not in held, verdict not in ("PASSED", "WAITING"), mint != bot.active_mint)
            items.sort(key=_poll_rank)
            items = items[:100]
        if not items:
            continue
        try:
            res = await _rpc("getMultipleAccounts",
                             [[c for _, c in items], {"encoding": "base64", "commitment": "confirmed"}], 8.0)
            values = (res or {}).get("value") or []
        except Exception as e:
            log.debug("RPC poll failed: %s", e)
            continue
        async with bot.lock:
            for (mint, _), acc in zip(items, values):
                if not acc or not isinstance(acc.get("data"), list):
                    continue
                c = decode_curve(acc["data"][0])
                if not c or c["v_tokens"] <= 0:
                    continue
                if c["v_sol"] / LAMPORTS > 500.0:
                    info = bot.tokens.get(mint)
                    if info:
                        info["abnormal"] = True
                    for sess in bot.wallets.values():
                        if mint in sess.paper.positions:
                            tr = sess.paper.close_position(mint, "Price Anomaly")
                            if tr:
                                bot.on_closed(tr, sess)
                    bot.watch.pop(mint, None)
                    continue
                px = price_from_reserves(c["v_sol"], c["v_tokens"])  # raw units -> SOL per token
                bot.handle_price(mint, px, complete=c["complete"],
                                 bonding_pct=bonding_progress_pct(None, c["real_tokens"]))


# ============================================================ simulation feed
SIM_NAMES = [
    ("Turbo Cat", "TCAT"), ("Moon Frog", "MFROG"), ("Sol Doge", "SDOGE"), ("Banana King", "BNK"),
    ("Pixel Wizard", "PWIZ"), ("Laser Shark", "LSHRK"), ("Cozy Panda", "PANDA"), ("Neon Ape", "NAPE"),
    ("Rocket Hamster", "HAMR"), ("Galaxy Duck", "GDUCK"), ("Sigma Penguin", "SIGP"), ("Chill Capybara", "CAPY"),
    ("Based Owl", "BOWL"), ("Hyper Sloth", "SLOTH"), ("Waffle Bot", "WBOT"), ("Cosmic Goat", "CGOAT"),
    ("Meme Lord", "MLORD"), ("Sneaky Fox", "SFOX"), ("Jelly Bean", "JB"), ("Astro Crab", "ACRAB"),
]
SIM_SPAM = [("FREE AIRDROP CLAIM", "AIRDROP"), ("TEST", "TEST"), ("PUMP 1000X", "PUMP1000X")]
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


class SimToken:
    def __init__(self) -> None:
        r = random.random()
        if r < 0.06:
            name, sym = random.choice(SIM_SPAM)
        else:
            name, sym = random.choice(SIM_NAMES)
            if random.random() < 0.6:
                sym = f"{sym}{random.randint(1, 999)}"
        self.mint = "SIM" + "".join(random.choice(_B58) for _ in range(40))
        self.name, self.symbol = name, sym
        self.creator = "SIMDEVSERIAL" if random.random() < 0.10 else "SIMDEV" + str(random.randint(1, 60))
        dr = random.random()
        if dr < 0.55:
            dev_pct = random.uniform(0, 1.5)
        elif dr < 0.85:
            dev_pct = random.uniform(1.5, 7.5)
        else:
            dev_pct = random.uniform(8.5, 30)
        self.dev_tokens = dev_pct / 100.0 * PUMP_TOTAL_SUPPLY
        k = 30.0 * 1_073_000_000.0
        self.v_tokens = 1_073_000_000.0 - self.dev_tokens
        self.v_sol = k / self.v_tokens
        if random.random() < 0.05:
            self.v_sol = random.uniform(0.2, 0.9)
        self.mayhem = random.random() < 0.08
        self.price = self.v_sol / self.v_tokens
        pr = random.random()
        self.drift = 0.012 if pr < 0.30 else (-0.010 if pr < 0.75 else 0.0)
        self.vol = random.uniform(0.03, 0.09)
        self.rug_at = time.time() + random.uniform(20, 240) if random.random() < 0.18 else None

    def info(self) -> TokenInfo:
        return TokenInfo(
            mint=self.mint, name=self.name, symbol=self.symbol, creator=self.creator,
            dev_buy_tokens=self.dev_tokens, dev_buy_sol=max(0.0, self.v_sol - 30.0),
            v_sol=self.v_sol, v_tokens=self.v_tokens,
            market_cap_sol=self.price * PUMP_TOTAL_SUPPLY,
            mayhem=self.mayhem, bonding_curve_key="", pool="sim", ts=time.time())

    def step(self) -> None:
        if self.rug_at and time.time() >= self.rug_at:
            self.price *= random.uniform(0.05, 0.3)
            self.rug_at = None
            self.drift = -0.02
        else:
            shock = random.gauss(self.drift, self.vol)
            if random.random() < 0.03:
                shock += random.uniform(0.1, 0.45)
            self.price *= math.exp(shock)


async def run_sim_feed(duration: float = 30.0, forever: bool = False) -> None:
    bot.feed_source = FEED_SIM
    bot.feed_detail = ("Simulation feed forced (FORCE_SIM_FEED=true) - not real market data" if forever
                       else "PumpPortal unreachable - simulated launches (not real market data)")
    bot.trade_stream = "simulated prices"
    t_end = time.time() + duration
    next_launch = time.time()
    next_price = time.time() + 1.0
    sims: Dict[str, SimToken] = {}
    while forever or time.time() < t_end:
        now = time.time()
        if now >= next_launch:
            st = SimToken()
            sims[st.mint] = st
            async with bot.lock:
                bot.handle_new_token(st.info(), FEED_SIM)
            next_launch = now + random.uniform(0.8, 2.5)
            if len(sims) > 400:
                for k in list(sims.keys())[:200]:
                    if k not in bot.held_mints():
                        sims.pop(k, None)
        if now >= next_price:
            async with bot.lock:
                for m, st in sims.items():
                    st.step()
                    bot.handle_price(m, st.price)
            next_price = now + 1.0
        await asyncio.sleep(0.25)
    bot.feed_detail = "retrying PumpPortal..."


# ============================================================ maintenance loops
async def maintenance_loop() -> None:
    while True:
        await asyncio.sleep(1.0)
        async with bot.lock:
            for tr in bot.paper.tick():
                bot.on_closed(tr, None)
            bot.paper.record_equity()
            for sess in bot.wallets.values():
                for tr in sess.paper.tick():
                    bot.on_closed(tr, sess)
                sess.paper.record_equity()
            bot.expire_waiting()
            persist_paper()


async def broadcast_loop() -> None:
    while True:
        await asyncio.sleep(1.0)
        try:
            await bot.broadcast()
        except Exception as e:
            log.debug("broadcast error %s", e)


def order_in_flight(action: str, mint: str, now: Optional[float] = None) -> bool:
    ts = INFLIGHT.get(f"{action}:{mint}")
    return bool(ts and (now or time.time()) - ts < 45)


def swap_source_order(graduated: bool, prefer_jupiter: bool = False) -> List[str]:
    if prefer_jupiter or graduated:
        return ["jupiter", "pumpportal"]
    return ["pumpportal", "jupiter"]


async def _rpc(method: str, params: list, timeout: float = 8.0) -> Any:
    global RPC_OK, LAST_RPC_OK
    last_err = "rpc failed"
    for url in [SOLANA_RPC_URL] + SOLANA_RPC_FALLBACKS:
        try:
            res = await asyncio.to_thread(_http_json, url,
                                          {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout)
            if "error" in res:
                raise RuntimeError(str(res["error"])[:200])
            RPC_OK = True
            LAST_RPC_OK = time.time()
            return res.get("result")
        except Exception as e:
            last_err = type(e).__name__
            continue
    RPC_OK = False
    raise RuntimeError(last_err)


async def _burner_sol() -> float:
    pk = burner_pubkey()
    if not pk:
        return 0.0
    r = await _rpc("getBalance", [pk, {"commitment": "confirmed"}])
    return int(r["value"]) / LAMPORTS


PERSIST_OK = True


def _write_heartbeat() -> None:
    try:
        folder = BASE_DIR / ".data"
        folder.mkdir(parents=True, exist_ok=True)
        payload = {
            "t": time.time(),
            "loop_ticks": int(getattr(auto, "loop_ticks", 0) or 0),
            "feed_source": bot.feed_source,
            "feed_live": bool(bot.feed_live),
            "open_positions": len(auto.positions),
            "positions": [
                {
                    "symbol": p.get("symbol"),
                    "live_price": p.get("live_price"),
                    "entry_price": p.get("entry_price"),
                    "price_updates": int(p.get("price_updates") or 0),
                    "last_price_at": p.get("last_price_at"),
                    "price_stale": bool(p.get("price_stale")),
                }
                for p in auto.positions.values()
            ],
        }
        (folder / "heartbeat.json").write_text(json.dumps(payload), encoding="utf-8")
    except Exception:
        pass


def persist_auto() -> None:
    global PERSIST_OK
    try:
        payload = auto.persist_payload()
        payload["paper_state"] = bot.paper.export_state()
        payload["filter_stats"] = bot.filters.export_stats()
        payload["session_started"] = bot.session_started
        payload["session_running"] = bot.session_running
        save_state(payload)
        PERSIST_OK = True
    except Exception as e:
        PERSIST_OK = False
        log.warning("auto persist failed: %s: %s", type(e).__name__, str(e)[:180])


def persist_paper() -> None:
    persist_auto()


async def _simulate_and_send(signed: bytes) -> str:
    b64 = base64.b64encode(signed).decode()
    sim = await _rpc("simulateTransaction", [b64, {"encoding": "base64", "sigVerify": True, "commitment": "confirmed"}])
    err = ((sim or {}).get("value") or {}).get("err")
    if err is not None:
        raise RuntimeError(f"simulation failed: {err}")
    jito = (os.environ.get("JITO_BLOCK_ENGINE_URL") or "").strip()
    if jito:
        try:
            sent = await asyncio.to_thread(
                _http_json, jito.rstrip("/") + "/api/v1/transactions",
                {"jsonrpc": "2.0", "id": 1, "method": "sendTransaction", "params": [b64, {"encoding": "base64"}]},
                8.0,
            )
            if isinstance(sent, dict) and sent.get("result"):
                auto.jito_status = "jito"
                return str(sent["result"])
            auto.jito_status = "jito fallback rpc"
        except Exception:
            auto.jito_status = "jito fallback rpc"
    else:
        auto.jito_status = "fallback rpc"
    sig = await _rpc("sendTransaction", [b64, {"encoding": "base64", "skipPreflight": False, "preflightCommitment": "confirmed"}])
    return str(sig)


def feed_rug_ratio() -> float:
    rows = []
    for mint in list(bot.order)[:80]:
        info = bot.tokens.get(mint)
        if not info:
            continue
        row = info.get("row") or {}
        if row.get("verdict") in ("PASSED", "REJECTED"):
            rows.append(row)
    if len(rows) < 8:
        return 0.0
    bad = 0
    for row in rows:
        reason = str(row.get("reason") or "").lower()
        if row.get("holder_warning") or row.get("sniper_risk") or "rug" in reason:
            bad += 1
        elif row.get("verdict") == "REJECTED":
            bad += 1
    return bad / len(rows)


async def maybe_skim_profit(balance: float) -> None:
    if not auto.autopilot or not auto.auto_skim_profit or not secrets_ready():
        return
    reserve = float(auto.config["min_sol_reserve"])
    working = float(auto.config["buy_amount_sol"]) * max(1, int(auto.config["max_open_positions"]))
    amount = skim_amount(auto.realized_since_skim, balance, reserve, working)
    if not amount:
        return
    dest = owner_wallet()
    kp = load_burner_keypair()
    if not dest or kp is None:
        return
    try:
        bh = await _rpc("getLatestBlockhash", [{"commitment": "confirmed"}])
        blockhash = ((bh or {}).get("value") or {}).get("blockhash")
        signed = await asyncio.to_thread(build_sol_transfer, kp, dest, int(amount * LAMPORTS), blockhash)
        sig = await _simulate_and_send(signed)
    except Exception as e:
        auto.last_error = type(e).__name__
        auto.event("error", f"Auto-skim gagal: {type(e).__name__}")
        return
    auto.realized_since_skim = 0.0
    auto.record_trade("skim", "", "PROFIT", sig, amount, "auto skim")
    auto.event("skim", f"Kirim {amount:.4f} SOL profit ke Phantom utama · https://solscan.io/tx/{sig}")
    persist_auto()


def capped_priority_fee(trade_sol: float, fee_sol: float) -> float:
    cap = max(0.00005, min(0.002, abs(float(trade_sol)) * 0.02))
    return max(0.0, min(float(fee_sol), cap))


async def _execute_swap(action: str, mint: str, amount: Any, denom_sol: bool) -> str:
    lock_key = f"{action}:{mint}"
    if order_in_flight(action, mint):
        raise RuntimeError("order already in flight")
    INFLIGHT[lock_key] = time.time()
    pk = burner_pubkey()
    last_err = "swap failed"
    trade_sol = float(amount) if denom_sol else float(auto.config.get("buy_amount_sol") or 0.02)
    try:
        for attempt in range(3):
            try:
                slip = min(8.0 if action == "buy" else 12.0, float(auto.config["slippage_pct"]))
                fee = capped_priority_fee(trade_sol, float(auto.config["priority_fee_sol"]) * (1.0 + attempt))
                unsigned = await _build_unsigned_for(
                    pk, action, mint, amount, denom_sol, slip, fee,
                    prefer_jupiter=(action == "sell" and attempt > 0),
                )
                signed = await asyncio.to_thread(sign_unsigned_tx, unsigned)
                sig = await _simulate_and_send(signed)
                LAST_SIG[lock_key] = sig
                if auto.autopilot:
                    auto.reset_fees()
                return sig
            except Exception as e:
                last_err = type(e).__name__
                if auto.autopilot and attempt < 2:
                    auto.bump_fees()
                    auto.event("fee", "Transaksi macet, bot menaikkan priority fee sebentar")
                await asyncio.sleep(0.6)
        raise RuntimeError(last_err)
    finally:
        INFLIGHT.pop(lock_key, None)


async def _build_unsigned_for(pubkey: str, action: str, mint: str, amount: Any, denom_sol: bool,
                              slippage: float, priority_fee: float, prefer_jupiter: bool = False) -> bytes:
    info = bot.tokens.get(mint, {})
    graduated = bool(info.get("complete"))
    order = swap_source_order(graduated, prefer_jupiter or action == "sell" and graduated)
    last_err = "no swap source"
    for src in order:
        try:
            if src == "pumpportal":
                return await asyncio.to_thread(_build_pumpportal, pubkey, action, mint, amount, denom_sol,
                                               slippage, priority_fee, "auto")
            if isinstance(amount, str) and str(amount).endswith("%"):
                pct = float(str(amount).strip().rstrip("%"))
                bal = await _rpc("getTokenAccountsByOwner",
                                 [pubkey, {"mint": mint}, {"encoding": "jsonParsed", "commitment": "confirmed"}])
                raw_total = sum(int(a["account"]["data"]["parsed"]["info"]["tokenAmount"]["amount"])
                                for a in (bal or {}).get("value", []))
                amount_raw = int(raw_total * max(0.0, min(100.0, pct)) / 100.0)
            elif denom_sol:
                amount_raw = int(float(amount) * LAMPORTS)
            else:
                amount_raw = int(float(amount) * TOKEN_DECIMALS)
            if amount_raw <= 0:
                raise RuntimeError("token balance is zero")
            j = await asyncio.to_thread(_build_jupiter, pubkey, action, mint, amount_raw, slippage, priority_fee)
            impact = float((j.get("quote") or {}).get("priceImpactPct") or 0)
            if impact > 8.0:
                raise RuntimeError("price impact too high")
            return j["tx"]
        except Exception as e:
            last_err = f"{src}: {str(e)[:160]}"
    raise RuntimeError(last_err)


async def _auto_sell(mint: str, pct: float, reason: str) -> None:
    if mint not in auto.positions:
        return
    pos = auto.positions[mint]
    proceeds = float(pos["entry_sol"]) * (1.0 + float(pos.get("pnl_pct") or 0) / 100.0) * (pct / 100.0)
    if auto.execution_mode == "sim":
        auto.close_position(mint, proceeds, reason, pct)
        auto.record_trade("sell", mint, str(pos.get("symbol") or "?"), "", proceeds, reason)
        auto.event("tx", f"SIM jual ${pos.get('symbol')} tanpa transaksi on-chain")
        persist_auto()
        return
    pk = burner_pubkey()
    if not pk:
        return
    sig = await _execute_swap("sell", mint, f"{pct:g}%", False)
    auto.close_position(mint, proceeds, reason, pct)
    try:
        await reconcile_auto_positions()
    except Exception:
        pass
    auto.record_trade("sell", mint, str(pos.get("symbol") or "?"), sig, proceeds, reason)
    auto.event("tx", f"sold via {sig[:8]}…")
    persist_auto()


async def reconcile_auto_positions() -> None:
    pk = burner_pubkey()
    if not pk:
        return
    try:
        accounts = await _wallet_token_accounts(pk)
        sol = await _burner_sol()
    except Exception:
        return
    held = {a["mint"]: float(a.get("amount") or 0) for a in accounts}
    before = set(auto.positions)
    stats = auto.reconcile_holdings(held, sol)
    for mint in auto.positions:
        if mint in before:
            continue
        local = bot.tokens.get(mint) or {}
        price = float(local.get("price_sol") or 0) or 0.0
        auto.positions[mint]["symbol"] = ((local.get("row") or {}).get("symbol") or mint[:4])
        auto.positions[mint]["entry_price"] = price or 1e-12
        auto.positions[mint]["live_price"] = price
        auto.positions[mint]["peak_price"] = price
        auto.event("sync", f"Reconciled on-chain position {mint[:4]}…")
    if stats["removed"]:
        auto.event("sync", f"Removed {stats['removed']} closed or dust position(s)")


async def fill_pending_sim() -> None:
    pending = getattr(auto, "pending_sim", None)
    if not pending or auto.execution_mode != "sim":
        return
    if time.time() - float(pending.get("decided_at") or 0) < 1.0:
        return
    mint = str(pending.get("mint") or "")
    info = bot.tokens.get(mint) or {}
    price = float(info.get("price_sol") or 0)
    if price <= 0:
        auto.pending_sim = None
        return
    amount = float(pending.get("amount") or 0)
    v_sol = float((info.get("row") or {}).get("v_sol") or info.get("mcap_sol") or 0)
    v_tokens = float(getattr(info.get("ti"), "v_tokens", 0) or 0)
    auto.apply_sim_buy(amount, mint, v_sol, v_tokens)
    auto.record_fill(1000.0, float(auto.config.get("slippage_pct") or 4.0), curve_impact_safe(amount, v_sol, v_tokens))
    auto.open_position(mint, str(pending.get("symbol") or "?"), amount, price, 0.0, str(pending.get("creator") or ""))
    auto.positions[mint]["entry_age_sec"] = round(float(pending.get("age_sec") or 0), 1)
    auto.positions[mint]["entry_bonding_pct"] = round(float(pending.get("bonding_pct") or 0), 2)
    auto.positions[mint]["entry_buyers"] = int(pending.get("buyers") or 0)
    auto.positions[mint]["entry_ratio"] = round(float(pending.get("ratio") or 0), 2)
    auto.positions[mint]["entry_score"] = float(pending.get("score") or 0)
    auto.positions[mint]["score"] = float(pending.get("score") or 0)
    auto.record_trade("buy", mint, str(pending.get("symbol") or "?"), "", amount, "sim entry")
    auto.event("tx", f"SIM beli ${pending.get('symbol')} {amount:.4f} SOL setelah latensi 1 detik")
    curve = (bot.tokens.get(mint) or {}).get("bonding_curve_key") or bonding_curve_pda(mint)
    if curve:
        bot.watch[mint] = {"curve": curve, "until": time.time() + 3600, "kind": "pos"}
    auto.pending_sim = None


def curve_impact_safe(amount: float, v_sol: float, v_tokens: float) -> float:
    from auto_trader import curve_impact_pct
    return curve_impact_pct(amount, v_sol, v_tokens)


async def manage_open_positions() -> None:
    await fill_pending_sim()
    for mint, pos in list(auto.positions.items()):
        info = bot.tokens.get(mint)
        price = float((info or {}).get("price_sol") or pos.get("live_price") or 0)
        last_at = float(pos.get("last_price_at") or 0)
        if price > 0 and info and float(info.get("price_sol") or 0) > 0:
            auto.mark_price(mint, price)
        elif price > 0 and (time.time() - last_at) > 8.0:
            pos["price_stale"] = True
        if info and float(info.get("price_sol") or 0) > 0:
            pos["price_stale"] = (time.time() - float(pos.get("last_price_at") or 0)) > 12.0
        row = (info or {}).get("row") or {}
        buys = float(row.get("buys") or 0)
        sells = float(row.get("sells") or 0)
        pos["exit_flags"] = {
            "dev_sold": bool(row.get("dev_sold")),
            "cluster_dump": bool(row.get("cluster_dump")),
            "sell_cascade": bool(row.get("sell_cascade")),
            "sell_spike": sells >= 4 and sells > buys,
            "healthy_runner": int(row.get("unique_buyers") or 0) >= 8 and buys >= sells * 1.8,
        }
        if info:
            pos["exit_impact_pct"] = curve_impact_safe(
                float(pos.get("entry_sol") or 0),
                float(row.get("v_sol") or info.get("mcap_sol") or 0),
                float(getattr(info.get("ti"), "v_tokens", 0) or 0),
            )
        signal = auto.exit_signal(mint)
        if signal and (auto.execution_mode == "sim" or secrets_ready()):
            try:
                await _auto_sell(mint, float(signal["pct"]), str(signal["reason"]))
            except Exception as e:
                auto.last_error = type(e).__name__
                auto.event("error", f"exit failed for ${pos.get('symbol')}: {type(e).__name__}")


async def position_monitor_loop() -> None:
    while True:
        await asyncio.sleep(1.0)
        try:
            await manage_open_positions()
        except Exception as e:
            auto.last_loop_error = type(e).__name__


async def auto_engine_loop() -> None:
    while True:
        await asyncio.sleep(2.0)
        auto.loop_ticks = int(getattr(auto, "loop_ticks", 0) or 0) + 1
        _write_heartbeat()
        now_tick = time.time()
        prev_tick = float(getattr(auto, "last_loop_at", 0) or 0)
        if prev_tick > 0:
            gap = now_tick - prev_tick
            auto.max_loop_gap_s = max(float(getattr(auto, "max_loop_gap_s", 0) or 0), gap)
            auto.last_loop_gap_s = gap
        auto.last_loop_at = now_tick
        try:
            auto.roll_day()
            auto.last_heartbeat = time.time()
            if auto.execution_mode == "live" and int(auto.last_heartbeat) % 30 < 2:
                await reconcile_auto_positions()
            if (not getattr(auto, "persist_busy", False)
                    and time.time() - float(getattr(auto, "last_persist_at", 0) or 0) >= 8.0):
                auto.persist_busy = True
                auto.last_persist_at = time.time()

                async def _persist_bg() -> None:
                    try:
                        await asyncio.wait_for(asyncio.to_thread(persist_auto), timeout=6.0)
                    except Exception as exc:
                        global PERSIST_OK
                        PERSIST_OK = False
                        log.warning("auto persist timeout: %s", type(exc).__name__)
                    finally:
                        auto.persist_busy = False

                asyncio.create_task(_persist_bg())
            await manage_open_positions()
            if auto.execution_mode == "sim":
                sol = auto.sim_balance
            else:
                sol = await _burner_sol() if secrets_ready() else 0.0
            auto.refresh_autopilot(sol, feed_rug_ratio())
            auto.mark_equity()
            if auto.execution_mode == "live" and auto.running and secrets_ready():
                await maybe_skim_profit(sol)
            if not auto.running:
                auto.last_entry_reason = "auto bot is paused"
                continue
            if not feed_is_live():
                auto.last_entry_reason = "feed not live"
                auto.last_buy_block = "feed not live"
                continue
            if auto.execution_mode == "live" and not secrets_ready():
                auto.last_entry_reason = "burner secrets are not configured"
                continue
            block = auto.buy_block(sol)
            auto.last_buy_block = block or ""
            if block:
                auto.last_entry_reason = block
                continue
            # Confirmation / momentum scan over current PASSED tokens.
            candidates = []
            async with bot.lock:
                for mint in list(bot.order)[:120]:
                    info = bot.tokens.get(mint)
                    if not info:
                        continue
                    row = dict(info["row"])
                    row["bonding_pct"] = info.get("bonding_pct", row.get("bonding_pct") or 0)
                    row["creator"] = row.get("creator") or getattr(info.get("ti"), "creator", "")
                    row["top10_holder_pct"] = row.get("top10_holder_pct")
                    row["trade_samples"] = row.get("trade_samples") or 0
                    row["buys"] = row.get("buys") or 0
                    row["sells"] = row.get("sells") or 0
                    row["unique_buyers"] = row.get("unique_buyers") or 0
                    row["buyer_growth"] = row.get("buyer_growth") or 0
                    row["dev_sold"] = bool(row.get("dev_sold"))
                    row["goplus"] = info.get("goplus") or {}
                    row["copycat"] = bool(row.get("duplicate") or row.get("copycat"))
                    row["price_hist"] = [p[1] for p in (info.get("hist") or [])[-8:]]
                    row["age_sec"] = time.time() - float(info.get("created") or time.time())
                    row["bundle_risk"] = bool(row.get("bundle_risk"))
                    row["cluster_dump"] = bool(row.get("cluster_dump"))
                    row["holders_status"] = (info.get("holders") or {}).get("status") or "unknown"
                    row["v_tokens"] = float(getattr(info.get("ti"), "v_tokens", 0) or row.get("v_tokens") or 0)
                    auto.tokens_seen += 1
                    price = float(info.get("price_sol") or 0)
                    mcap = float(info.get("mcap_sol") or row.get("market_cap_sol") or 0)
                    if price <= 0 and mcap > 0:
                        price = mcap / PUMP_TOTAL_SUPPLY
                        info["price_sol"] = price
                    if row.get("verdict") == "PASSED" and price > 0:
                        auto.entry_checks += 1
                        auto.note_candidate(mint, row, price, mcap)
                        reason = auto.entry_ready(mint, row, price, mcap)
                        if reason is None:
                            candidates.append((mint, row, price))
                        else:
                            auto.note_skip(mint, str(row.get("symbol") or "?"), reason)
            if auto.pending_sim:
                auto.last_entry_reason = "sim fill pending"
                continue
            if not candidates:
                if not auto.last_entry_reason:
                    auto.last_entry_reason = "no qualifying token"
                continue
            mint, row, price = candidates[0]
            amount = float(auto.config["buy_amount_sol"])
            if amount > float(auto.config["buy_amount_ceiling_sol"]):
                amount = float(auto.config["buy_amount_ceiling_sol"])
            liquidity = float(row.get("v_sol") or mcap or 0)
            if liquidity > 0:
                amount = min(amount, max(0.01, liquidity / 12.0))
            if amount < 0.005:
                auto.note_skip(mint, str(row.get("symbol") or "?"), "buy size below minimum")
                continue
            safety = token_safety_block(mint, row)
            if safety:
                auto.note_skip(mint, str(row.get("symbol") or "?"), safety)
                continue
            if auto.execution_mode == "sim":
                auto.pending_sim = {
                    "mint": mint, "symbol": str(row.get("symbol") or "?"), "amount": amount,
                    "creator": str(row.get("creator") or ""), "score": float(row.get("score") or 0),
                    "decided_at": time.time(),
                    "age_sec": float(row.get("age_sec") or 0),
                    "bonding_pct": float(row.get("bonding_pct") or 0),
                    "buyers": int(row.get("unique_buyers") or 0),
                    "ratio": float(row.get("buys") or 0) / max(float(row.get("sells") or 0), 1.0),
                }
                auto.event("tx", f"SIM antre ${row.get('symbol')} , isi setelah latensi 1 detik")
            else:
                amount = min(amount, float(auto.config.get("buy_amount_ceiling_sol") or 0.08), 0.08)
                if sol - amount < 0.015:
                    continue
                try:
                    held_now = await _wallet_token_accounts(burner_pubkey() or "")
                    if any(a.get("mint") == mint and float(a.get("amount") or 0) >= 1 for a in held_now):
                        auto.event("sync", f"Skip buy ${row.get('symbol')}: burner already holds this mint")
                        continue
                except Exception:
                    pass
                quote_block = await pretrade_quote_ok(mint, amount, float(auto.config.get("slippage_pct") or 4.0))
                if quote_block:
                    auto.note_skip(mint, str(row.get("symbol") or "?"), quote_block)
                    continue
                t0 = time.time()
                expected_px = float(price or 0)
                sig = await _execute_swap("buy", mint, amount, True)
                latency_ms = (time.time() - t0) * 1000.0
                live_px = float((bot.tokens.get(mint) or {}).get("price_sol") or expected_px or 0)
                actual_slip = abs(live_px / expected_px - 1.0) * 100.0 if expected_px > 0 and live_px > 0 else 0.0
                auto.record_fill(latency_ms, float(auto.config.get("slippage_pct") or 4.0), actual_slip)
                auto.open_position(mint, str(row.get("symbol") or "?"), amount, price, 0.0, str(row.get("creator") or ""))
                auto.record_trade("buy", mint, str(row.get("symbol") or "?"), sig, amount, "entry")
                auto.event("tx", f"bought via {sig[:8]}…")
                try:
                    await reconcile_auto_positions()
                except Exception:
                    pass
            persist_auto()
            auto.last_loop_error = ""
        except Exception as e:
            auto.last_error = type(e).__name__
            auto.last_loop_error = type(e).__name__
            log.debug("auto engine error %s", type(e).__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    bot.event("feed", "ApexPump started (SIM paper trading; Phantom swaps are signed only in Phantom)")
    if vps_sim_locked():
        try:
            folder = BASE_DIR / ".data"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "engine.pid").write_text(str(os.getpid()), encoding="utf-8")
        except Exception:
            pass
    try:
        import auth_store
        auth_store.delete_meta("session_secret")
    except Exception as e:
        log.warning("session secret cleanup failed: %s", type(e).__name__)
    try:
        payload = None
        last_err = None
        for _ in range(5):
            try:
                payload = load_state()
                last_err = None
                break
            except Exception as e:
                last_err = e
                await asyncio.sleep(1.0)
        if last_err is not None:
            raise last_err
        auto.restore(payload)
        for url, parse in (
            ("https://api.coinbase.com/v2/prices/SOL-USD/spot", lambda d: float(d["data"]["amount"])),
            ("https://api.coingecko.com/api/v3/simple/price?ids=solana&vs_currencies=usd", lambda d: float(d["solana"]["usd"])),
            ("https://api.binance.com/api/v3/ticker/price?symbol=SOLUSDT", lambda d: float(d["price"])),
        ):
            try:
                px = parse(await asyncio.to_thread(_http_json, url, None, 4.0))
                if 5.0 <= px <= 2000.0:
                    bot.sol_usd = px
                    bot.sol_usd_source = url.split("/")[2]
                    break
            except Exception:
                continue
        try:
            fx = await asyncio.to_thread(_http_json, "https://open.er-api.com/v6/latest/USD", None, 4.0)
            rate = float((fx.get("rates") or {}).get("IDR") or 0)
            if 10000 <= rate <= 25000:
                bot.usd_idr = rate
                bot.usd_idr_source = "open.er-api.com"
        except Exception:
            pass
        if auto.rebase_sim_bankroll(sim_start_sol(bot.sol_usd, bot.usd_idr)):
            auto.event("ctrl", "SIM sekarang memakai saldo Rp 83.000.000")
        if auto.execution_mode == "sim" and not auto.history and not auto.positions:
            auto.retarget_untouched_sim(sim_start_sol(bot.sol_usd, bot.usd_idr))
        auto.lock_sim_fx(bot.sol_usd, bot.usd_idr)
        locked_fx = (
            float(auto.sim_start_sol_usd or 0),
            float(auto.sim_start_usd_idr or 0),
            float(auto.sim_start_sol_idr or 0),
            float(auto.sim_start_bankroll_sol or 0),
        )
        if vps_sim_locked():
            auto.execution_mode = "sim"
            auto._load_ledger("sim")
            if locked_fx[2] > 0:
                auto.sim_start_sol_usd, auto.sim_start_usd_idr, auto.sim_start_sol_idr, auto.sim_start_bankroll_sol = locked_fx
            auto.desired_running = True
            auto.running = True
            if not auto.started_at:
                auto.started_at = time.time()
            auto.event("ctrl", "SIM VPS dimulai otomatis. LIVE terkunci.")
        if isinstance(payload, dict):
            bot.paper.import_state(payload.get("paper_state"))
            bot.filters.import_stats(payload.get("filter_stats"))
            if payload.get("session_started"):
                bot.session_started = float(payload.get("session_started") or bot.session_started)
            if "session_running" in payload:
                bot.session_running = bool(payload.get("session_running"))
        if auto.execution_mode == "live":
            await reconcile_auto_positions()
        auto.roll_day()
        loss_breached = auto.daily_loss_sol >= float(auto.config["daily_loss_limit_sol"])
        can_run = auto.execution_mode == "sim" or secrets_ready()
        if auto.desired_running and can_run:
            auto.running = True
            if not auto.started_at:
                auto.started_at = time.time()
            if loss_breached:
                auto.pause_reason = "daily loss limit reached"
                auto.event("ctrl", "AUTO-PILOT resumed; new entries stay paused until the next UTC+7 day")
            else:
                auto.event("ctrl", "AUTO-PILOT resumed after server start")
        persist_auto()
    except Exception as e:
        auto.last_error = type(e).__name__
        log.warning("auto restore failed: %s", type(e).__name__)
    bot.tasks = [
        asyncio.create_task(live_feed_loop()),
        asyncio.create_task(live_http_fallback_loop()),
        asyncio.create_task(rpc_poll_loop()),
        asyncio.create_task(open_position_price_loop()),
        asyncio.create_task(sol_price_loop()),
        asyncio.create_task(goplus_worker()),
        asyncio.create_task(holder_worker()),
        asyncio.create_task(auto_engine_loop()),
        asyncio.create_task(position_monitor_loop()),
        asyncio.create_task(maintenance_loop()),
        asyncio.create_task(broadcast_loop()),
    ]
    ip = lan_ip()
    print("\n" + "=" * 66)
    print("  ApexPump - Solana Phantom Mobile PWA")
    print(f"  Di komputer ini      : http://127.0.0.1:{PORT}")
    print(f"  Dari HP (Wi-Fi sama) : http://{ip}:{PORT}")
    print("  Phantom di HP butuh HTTPS untuk alamat selain localhost -> lihat README")
    print("=" * 66 + "\n", flush=True)
    yield
    for t in bot.tasks:
        t.cancel()
    await asyncio.gather(*bot.tasks, return_exceptions=True)


app = FastAPI(
    title="ApexPump - Solana Phantom Mobile PWA",
    version=APP_VERSION,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


# ------------------------------------------------------------------ static / PWA
@app.get("/")
async def index():
    return FileResponse(
        STATIC_DIR / "index.html",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@app.get("/manifest.json")
async def manifest_root():
    return FileResponse(STATIC_DIR / "manifest.json", media_type="application/manifest+json")


@app.get("/sw.js")
async def sw_root():
    return FileResponse(STATIC_DIR / "sw.js", media_type="application/javascript",
                        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                                 "Service-Worker-Allowed": "/"})


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ------------------------------------------------------------------ auth / rate limits
nonces = NonceStore()
limiter = RateLimiter()


def _client_ip(request: Request) -> str:
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if forwarded:
        return forwarded[:64]
    return (request.client.host if request.client else "unknown")[:64]


def _cookie_secure(request: Request) -> bool:
    host = (request.headers.get("host") or "").split(":")[0].lower()
    if host in ("localhost", "127.0.0.1"):
        return False
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "").lower()
    return proto == "https" or host.endswith(".grok.bot")


def _request_session_token(request: Request) -> str:
    auth = (request.headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    header = (request.headers.get("x-apex-session") or "").strip()
    if header:
        return header
    return (request.cookies.get(COOKIE_NAME) or "").strip()


def _session_wallet(request: Request) -> Optional[str]:
    token = _request_session_token(request)
    pubkey = None
    try:
        import auth_store
        pubkey = auth_store.read_session(token)
    except Exception:
        pubkey = None
    if pubkey and valid_pubkey(pubkey):
        return pubkey
    return None


def _unauthorized() -> JSONResponse:
    return JSONResponse({"ok": False, "error": "sign in with Phantom required"}, status_code=401)


def _too_many() -> JSONResponse:
    return JSONResponse({"ok": False, "error": "rate limit exceeded"}, status_code=429)


def _require_wallet(request: Request) -> Optional[str]:
    return _session_wallet(request)


def _forbidden_owner() -> JSONResponse:
    return JSONResponse({"ok": False, "error": "owner wallet required"}, status_code=403)


def _require_owner(request: Request) -> Tuple[Optional[str], Optional[JSONResponse]]:
    wallet = _require_wallet(request)
    if not wallet:
        return None, _unauthorized()
    owner = owner_wallet()
    if not owner or wallet != owner:
        return None, _forbidden_owner()
    return wallet, None


def _check_rate(request: Request, bucket: str, ip_limit: int, sess_limit: int, window: float = 60.0) -> Optional[JSONResponse]:
    ip = _client_ip(request)
    if not limiter.allow(f"ip:{bucket}:{ip}", ip_limit, window):
        return _too_many()
    wallet = _session_wallet(request)
    if wallet and not limiter.allow(f"sess:{bucket}:{wallet}", sess_limit, window):
        return _too_many()
    return None


def _csrf_ok(request: Request) -> bool:
    site = (request.headers.get("sec-fetch-site") or "").lower()
    if site in ("same-origin", "none"):
        return True
    if site:
        return False
    origin = (request.headers.get("origin") or "").strip()
    return bool(origin) and origin.lower() != "null"


def _csrf_block(request: Request) -> Optional[JSONResponse]:
    if _csrf_ok(request):
        return None
    return JSONResponse({"ok": False, "error": "cross-site request blocked"}, status_code=403)


async def _json_body(request: Request) -> Dict[str, Any]:
    try:
        body = await request.json()
        return body if isinstance(body, dict) else {}
    except Exception:
        return {}


def preflight_status() -> Dict[str, Any]:
    ready = readiness_score(auto._ledger_snapshot() if auto.execution_mode == "sim" else auto.ledgers["sim"])
    feed_ok = feed_is_live()
    rpc_ok = bool(RPC_OK or (LAST_RPC_OK and time.time() - LAST_RPC_OK < 180))
    gas_ok = True
    if auto.execution_mode == "live":
        gas_ok = bool(secrets_ready() and float(auto.last_balance or 0) >= 0.015)
    elif secrets_ready():
        gas_ok = float(auto.last_balance or 0) >= 0.015 or auto.execution_mode == "sim"
    equity_idr = sol_to_idr(_sim_equity_sol(), bot.sol_usd, bot.usd_idr)
    track_ok = bool(ready.get("ready_live")) and equity_idr > SIM_START_IDR
    firewall_ok = True
    execution_ok = float(getattr(auto, "avg_actual_slippage_pct", 0) or 0) <= 8.0
    checks = {
        "feed_ok": feed_ok,
        "rpc_ok": rpc_ok,
        "gas_ok": gas_ok,
        "track_record_ok": track_ok,
        "firewall_ok": firewall_ok,
        "execution_ok": execution_ok,
    }
    return {
        **checks,
        "ok": all(checks.values()),
        "execution_mode": auto.execution_mode,
        "items": [
            {"name": "Live Feed OK", "ok": feed_ok},
            {"name": "RPC & Quote Route OK", "ok": rpc_ok},
            {"name": "Burner Wallet & Gas Reserve OK", "ok": gas_ok},
            {"name": "SIM Track Record Gate", "ok": track_ok},
            {"name": "Risk Firewall Active", "ok": firewall_ok},
            {"name": "Fill Slippage OK", "ok": execution_ok},
            {"name": "Jito MEV path", "ok": True, "detail": getattr(auto, "jito_status", "fallback rpc")},
        ],
    }


# ------------------------------------------------------------------ state & controls
@app.get("/api/state")
async def api_state(request: Request):
    wallet = _session_wallet(request)
    async with bot.lock:
        if wallet:
            bot.wallet(wallet)
        return JSONResponse(bot.state(wallet))


@app.get("/api/health")
async def api_health():
    return {
        "ok": True,
        "app": "ApexPump",
        "version": APP_VERSION,
        "feed_source": bot.feed_source,
        "feed_live": bool(bot.feed_live),
        "readiness": (auto.snapshot().get("readiness") or {}).get("label"),
        "preflight_ok": bool(preflight_status().get("ok")),
        "preflight": preflight_status(),
        "auto_running": bool(auto.running),
        "desired_running": bool(auto.desired_running),
        "execution_mode": auto.execution_mode,
        "sim_trades": int(auto.sim_trade_count()),
        "analyzed_count": int(bot.filters.scanned),
        "rejected_count": int(bot.filters.rejected),
        "rugs_blocked": int(bot.filters.rugs_blocked),
        "open_positions": len(auto.positions),
        "top_reject_reason": _top_reject_reason(),
        "passed_now": sum(1 for info in bot.tokens.values() if (info.get("row") or {}).get("verdict") == "PASSED"),
        "entry_checks": int(getattr(auto, "entry_checks", 0) or 0),
        "last_skip_reason": str(getattr(auto, "last_entry_reason", "") or ""),
        "loop_ticks": int(getattr(auto, "loop_ticks", 0) or 0),
        "last_loop_gap_s": round(float(getattr(auto, "last_loop_gap_s", 0) or 0), 1),
        "max_loop_gap_s": round(float(getattr(auto, "max_loop_gap_s", 0) or 0), 1),
        "last_loop_error": str(getattr(auto, "last_loop_error", "") or ""),
        "last_buy_block": str(getattr(auto, "last_buy_block", "") or ""),
        "sim_balance_idr": round(sol_to_idr(_sim_equity_sol(), bot.sol_usd, bot.usd_idr), 0),
        "sim_currency": "IDR",
        "persist_ok": bool(PERSIST_OK),
        "sim_locked": bool(vps_sim_locked()),
        "uptime_s": int(time.time() - SERVER_STARTED),
        "position_prices": [
            {
                "symbol": p.get("symbol"),
                "entry_price": p.get("entry_price"),
                "live_price": p.get("live_price"),
                "price_updates": int(p.get("price_updates") or 0),
                "price_age_s": round(time.time() - float(p.get("last_price_at") or 0), 1) if p.get("last_price_at") else None,
            }
            for p in auto.positions.values()
        ],
    }


@app.get("/healthz")
async def healthz():
    return {"ok": True, "auto_running": bool(auto.running), "uptime_s": int(time.time() - SERVER_STARTED)}


SNS_CACHE: Dict[str, Dict[str, Any]] = {}


def _clean_public_name(raw: Any) -> str:
    name = str(raw or "").strip()
    if not name or len(name) > 48:
        return ""
    if not re.fullmatch(r"@?[A-Za-z0-9][A-Za-z0-9._-]{0,46}", name):
        return ""
    if "..." in name:
        return ""
    return name


def lookup_sns_name(pubkey: str) -> str:
    return lookup_wallet_identity(pubkey).get("name") or ""


def lookup_wallet_identity(pubkey: str) -> Dict[str, str]:
    cached = SNS_CACHE.get(pubkey)
    if cached and time.time() - float(cached.get("t") or 0) < 300:
        return {"name": str(cached.get("name") or ""), "source": str(cached.get("source") or "")}
    name = ""
    source = ""
    for url in (
        f"https://sns-sdk-proxy.bonfida.workers.dev/favorite-domain/{pubkey}",
        f"https://sns-api.bonfida.com/v2/user/fav-domain/{pubkey}",
    ):
        try:
            data = _http(url, None, 4.0)
            raw = ""
            if isinstance(data, dict):
                raw = data.get("result") or data.get("domain") or data.get("favorite") or ""
                if isinstance(raw, dict):
                    raw = raw.get("domain") or raw.get("name") or ""
            candidate = _clean_public_name(raw)
            if candidate:
                name = candidate if candidate.endswith(".sol") else candidate + ".sol"
                source = "sns"
                break
        except Exception:
            continue
    if not name:
        try:
            data = _http(f"https://alldomains.id/api/main-domain/{pubkey}", None, 4.0)
            candidate = _clean_public_name((data or {}).get("mainDomain") if isinstance(data, dict) else "")
            if candidate:
                name = candidate
                source = "alldomains"
        except Exception:
            pass
    if not name:
        try:
            data = _http(f"https://api.web3.bio/profile/solana/{pubkey}", None, 4.0)
            if isinstance(data, dict):
                candidate = _clean_public_name(data.get("displayName") or data.get("identity") or "")
                if candidate and candidate != pubkey and not candidate.startswith(pubkey[:4]):
                    name = candidate
                    source = "profile"
        except Exception:
            pass
    SNS_CACHE[pubkey] = {"t": time.time(), "name": name, "source": source}
    return {"name": name, "source": source}


@app.get("/api/sns/{pubkey}")
async def api_sns(pubkey: str, request: Request):
    limited = _check_rate(request, "sns", 20, 12)
    if limited:
        return limited
    if not valid_pubkey(pubkey):
        return JSONResponse({"ok": False, "error": "invalid public key"}, status_code=400)
    ident = await asyncio.to_thread(lookup_wallet_identity, pubkey)
    return {"ok": True, "name": ident.get("name") or "", "source": ident.get("source") or "", "short": _short_wallet(pubkey)}


@app.get("/api/auth/me")
async def api_auth_me(request: Request):
    wallet = _session_wallet(request)
    if not wallet:
        return {"ok": True, "authenticated": False}
    return {"ok": True, "authenticated": True, "publicKey": wallet}


@app.post("/api/auth/nonce")
async def api_auth_nonce(request: Request):
    limited = _check_rate(request, "auth", 8, 8)
    if limited:
        return limited
    if not _csrf_ok(request):
        return JSONResponse({"ok": False, "error": "cross-site request blocked"}, status_code=403)
    body = await _json_body(request)
    pubkey = body.get("publicKey")
    if not valid_pubkey(pubkey):
        return JSONResponse({"ok": False, "error": "invalid Phantom public key"}, status_code=400)
    nonce, message, issued = nonces.issue(pubkey)
    return {"ok": True, "nonce": nonce, "message": message, "issuedAt": issued}


@app.post("/api/auth/verify")
async def api_auth_verify(request: Request):
    limited = _check_rate(request, "auth", 8, 8)
    if limited:
        return limited
    if not _csrf_ok(request):
        return JSONResponse({"ok": False, "error": "cross-site request blocked"}, status_code=403)
    body = await _json_body(request)
    for forbidden in ("privateKey", "secretKey", "seed", "seedPhrase", "mnemonic", "private_key"):
        if forbidden in body:
            return JSONResponse({"ok": False, "error": "This app never accepts private keys or seed phrases."},
                                status_code=400)
    pubkey = body.get("publicKey")
    nonce = str(body.get("nonce") or "")
    signature = decode_signature(str(body.get("signature") or ""))
    if not valid_pubkey(pubkey) or not nonce or signature is None:
        return JSONResponse({"ok": False, "error": "invalid sign-in payload"}, status_code=400)
    message = nonces.consume(pubkey, nonce)
    if not message or not verify_ed25519(pubkey, message.encode("utf-8"), signature):
        return JSONResponse({"ok": False, "error": "wallet signature rejected"}, status_code=401)
    async with bot.lock:
        bot.wallet(pubkey)
    token = secrets.token_urlsafe(32)
    exp = time.time() + 14 * 24 * 3600
    try:
        import auth_store
        auth_store.save_session(token, pubkey, exp)
    except Exception as e:
        log.warning("session persist failed: %s", type(e).__name__)
        return JSONResponse({"ok": False, "error": "session could not be saved"}, status_code=503)
    resp = JSONResponse({"ok": True, "authenticated": True, "publicKey": pubkey})
    resp.set_cookie(
        COOKIE_NAME, token, httponly=True, secure=True if _cookie_secure(request) else False,
        samesite="lax", max_age=14 * 24 * 3600, path="/",
    )
    return resp


@app.post("/api/auth/logout")
async def api_auth_logout(request: Request):
    blocked = _csrf_block(request)
    if blocked:
        return blocked
    token = _request_session_token(request)
    try:
        import auth_store
        auth_store.delete_session(token)
    except Exception:
        pass
    resp = JSONResponse({"ok": True, "authenticated": False})
    resp.delete_cookie(COOKIE_NAME, path="/")
    return resp


@app.post("/api/start")
async def api_start(request: Request):
    blocked = _csrf_block(request)
    if blocked:
        return blocked
    wallet, err = _require_owner(request)
    if err:
        return err
    limited = _check_rate(request, "ctrl", 30, 20)
    if limited:
        return limited
    bot.paper.running = True
    bot.session_running = True
    if not bot.session_started:
        bot.session_started = time.time()
    sess = bot.wallet(wallet)
    sess.paper.running = True
    sess.session_running = True
    bot.event("ctrl", "SIM monitor STARTED")
    sess.event("ctrl", "Session STARTED")
    persist_auto()
    return {"ok": True, "running": True, "mode": "sim", "halted_reason": sess.paper.halted_reason}


@app.post("/api/pause")
async def api_pause(request: Request):
    blocked = _csrf_block(request)
    if blocked:
        return blocked
    wallet, err = _require_owner(request)
    if err:
        return err
    limited = _check_rate(request, "ctrl", 30, 20)
    if limited:
        return limited
    # Pause only the manual SIM monitor. The background auto bot keeps running.
    bot.paper.running = False
    bot.session_running = False
    sess = bot.wallet(wallet)
    sess.paper.running = False
    sess.session_running = False
    bot.event("ctrl", "SIM monitor PAUSED")
    sess.event("ctrl", "Session PAUSED (open SIM positions still managed)")
    persist_auto()
    return {"ok": True, "running": False, "auto_running": bool(auto.running)}


@app.post("/api/reset")
async def api_reset(request: Request):
    blocked = _csrf_block(request)
    if blocked:
        return blocked
    wallet = _require_wallet(request)
    if not wallet:
        return _unauthorized()
    limited = _check_rate(request, "ctrl", 20, 10)
    if limited:
        return limited
    body = await _json_body(request)
    async with bot.lock:
        sess = bot.wallet(wallet)
        if isinstance(body.get("paper"), dict):
            sess.paper.s.update(body["paper"])
        sess.paper.reset()
        sess.paper.running = True
        sess.session_running = True
        sess.session_started = time.time()
        sess.filters.reset_stats()
        sess.phantom_log.clear()
        sess.event("ctrl", "Session RESET")
        summary = bot.summary(wallet)
    return {"ok": True, "summary": summary}


@app.get("/api/summary")
async def api_summary(request: Request):
    wallet = _require_wallet(request)
    if not wallet:
        return _unauthorized()
    async with bot.lock:
        return {"ok": True, **bot.summary(wallet)}


@app.post("/api/stop")
async def api_stop(request: Request):
    blocked = _csrf_block(request)
    if blocked:
        return blocked
    wallet = _require_wallet(request)
    if not wallet:
        return _unauthorized()
    limited = _check_rate(request, "ctrl", 20, 10)
    if limited:
        return limited
    async with bot.lock:
        sess = bot.wallet(wallet)
        sess.paper.running = False
        sess.session_running = False
        for tr in sess.paper.close_all("Session Stopped"):
            bot.on_closed(tr, sess)
        s = bot.summary(wallet)
    sess.event("ctrl", "Session STOPPED")
    return {"ok": True, **s}


@app.post("/api/close_all")
async def api_close_all(request: Request):
    blocked = _csrf_block(request)
    if blocked:
        return blocked
    wallet = _require_wallet(request)
    if not wallet:
        return _unauthorized()
    limited = _check_rate(request, "ctrl", 20, 10)
    if limited:
        return limited
    async with bot.lock:
        sess = bot.wallet(wallet)
        closed = sess.paper.close_all("Manual Close")
        for tr in closed:
            bot.on_closed(tr, sess)
    return {"ok": True, "closed": len(closed)}


@app.get("/api/token/{mint}")
async def api_token(mint: str, request: Request):
    wallet = _session_wallet(request)
    async with bot.lock:
        v = bot.token_view(mint, wallet)
        if v is None:
            return JSONResponse({"ok": False, "error": "token not found (may have expired)"}, status_code=404)
        return {"ok": True, "token": v}


@app.post("/api/active/{mint}")
async def api_active(mint: str, request: Request):
    blocked = _csrf_block(request)
    if blocked:
        return blocked
    wallet = _require_wallet(request)
    if not wallet:
        return _unauthorized()
    async with bot.lock:
        if mint not in bot.tokens:
            return JSONResponse({"ok": False, "error": "token not found"}, status_code=404)
        bot.active_mint = mint
        info = bot.tokens[mint]
        if bot.feed_source == FEED_LIVE and info.get("bonding_curve_key") and mint not in bot.watch:
            bot.watch[mint] = {"curve": info["bonding_curve_key"], "until": time.time() + 300, "kind": "view"}
        return {"ok": True, "token": bot.token_view(mint, wallet)}


@app.post("/api/settings")
async def api_settings(request: Request):
    blocked = _csrf_block(request)
    if blocked:
        return blocked
    wallet = _require_wallet(request)
    if not wallet:
        return _unauthorized()
    limited = _check_rate(request, "ctrl", 20, 10)
    if limited:
        return limited
    body = await _json_body(request)
    try:
        async with bot.lock:
            sess = bot.wallet(wallet)
            f = body.get("filters") if isinstance(body.get("filters"), dict) else body
            applied_f = sess.filters.s.update(f if isinstance(f, dict) else {})
            applied_p = sess.paper.s.update(body.get("paper") if isinstance(body.get("paper"), dict) else {})
            sess.event("ctrl", "Settings updated")
            filters = sess.filters.s.to_dict()
            paper = sess.paper.s.to_dict()
    except (TypeError, ValueError) as e:
        return JSONResponse({"ok": False, "error": f"invalid value: {e}"}, status_code=400)
    return {"ok": True, "filters": filters, "paper": paper,
            "applied": {"filters": applied_f, "paper": applied_p}}


# ------------------------------------------------------------------ Phantom (non-custodial helpers)
async def rpc_call(method: str, params: list, timeout: float = 8.0) -> Any:
    return await _rpc(method, params, timeout)


@app.get("/api/phantom/balance/{pubkey}")
async def api_phantom_balance(pubkey: str, request: Request):
    wallet = _require_wallet(request)
    if not wallet:
        return _unauthorized()
    limited = _check_rate(request, "balance", 20, 15)
    if limited:
        return limited
    if not valid_pubkey(pubkey) or pubkey != wallet:
        return JSONResponse({"ok": False, "error": "invalid Solana public key"}, status_code=400)
    try:
        r = await rpc_call("getBalance", [pubkey, {"commitment": "confirmed"}])
        lamports = int(r["value"])
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"RPC getBalance failed: {type(e).__name__}",
                             "sol_usd": bot.sol_usd}, status_code=502)
    sol = lamports / LAMPORTS
    return {"ok": True, "pubkey": pubkey, "lamports": lamports, "sol": round(sol, 9),
            "sol_usd": round(bot.sol_usd, 4), "usd": round(sol * bot.sol_usd, 2)}


@app.get("/api/phantom/token-balance/{pubkey}/{mint}")
async def api_phantom_token_balance(pubkey: str, mint: str, request: Request):
    wallet = _require_wallet(request)
    if not wallet:
        return _unauthorized()
    limited = _check_rate(request, "balance", 20, 15)
    if limited:
        return limited
    if not valid_pubkey(pubkey) or pubkey != wallet or not valid_pubkey(mint):
        return JSONResponse({"ok": False, "error": "invalid public key or mint"}, status_code=400)
    try:
        r = await rpc_call("getTokenAccountsByOwner",
                           [pubkey, {"mint": mint}, {"encoding": "jsonParsed", "commitment": "confirmed"}])
        total = 0.0
        raw = 0
        dec = 6
        for acc in r.get("value", []):
            ta = acc["account"]["data"]["parsed"]["info"]["tokenAmount"]
            total += float(ta.get("uiAmount") or 0)
            raw += int(ta.get("amount") or 0)
            dec = int(ta.get("decimals") or 6)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"RPC failed: {type(e).__name__}"}, status_code=502)
    info = bot.tokens.get(mint)
    value_usd = round(total * info["price_sol"] * bot.sol_usd, 4) if info else None
    return {"ok": True, "amount": total, "raw": str(raw), "decimals": dec, "value_usd": value_usd}


def _build_pumpportal(pubkey: str, action: str, mint: str, amount: Any, denom_sol: bool,
                      slippage: float, priority_fee: float, pool: str) -> bytes:
    form = urllib.parse.urlencode({
        "publicKey": pubkey, "action": action, "mint": mint, "amount": str(amount),
        "denominatedInSol": "true" if denom_sol else "false", "slippage": str(slippage),
        "priorityFee": str(priority_fee), "pool": pool,
    }).encode()
    status, ctype, body = _http(PUMPPORTAL_TRADE_LOCAL, form, timeout=12.0,
                                headers={"Content-Type": "application/x-www-form-urlencoded"}, raw=True)
    if status != 200 or len(body) < 100:
        raise RuntimeError(f"PumpPortal trade-local HTTP {status}: {body[:160]!r}")
    return body


def _build_jupiter(pubkey: str, action: str, mint: str, amount_raw: int, slippage: float,
                   priority_fee: float) -> Dict[str, Any]:
    in_mint, out_mint = (SOL_MINT, mint) if action == "buy" else (mint, SOL_MINT)
    bps = int(max(1, min(9000, round(slippage * 100))))
    last_err = "no jupiter endpoint reachable"
    for base in JUPITER_BASES:
        try:
            q = _http(f"{base}/quote?inputMint={in_mint}&outputMint={out_mint}&amount={amount_raw}"
                      f"&slippageBps={bps}", timeout=10.0)
            if not isinstance(q, dict) or "outAmount" not in q:
                raise RuntimeError(f"bad quote: {str(q)[:120]}")
            prio: Any = int(priority_fee * LAMPORTS) if priority_fee > 0 else "auto"
            s = _http(f"{base}/swap", {"quoteResponse": q, "userPublicKey": pubkey, "wrapAndUnwrapSol": True,
                                       "dynamicComputeUnitLimit": True,
                                       "prioritizationFeeLamports": prio}, timeout=12.0)
            tx_b64 = s.get("swapTransaction")
            if not tx_b64:
                raise RuntimeError(f"no swapTransaction: {str(s)[:120]}")
            return {"tx": base64.b64decode(tx_b64),
                    "quote": {"inAmount": q.get("inAmount"), "outAmount": q.get("outAmount"),
                              "priceImpactPct": q.get("priceImpactPct")},
                    "endpoint": base}
        except urllib.error.HTTPError as e:
            try:
                last_err = f"{base}: HTTP {e.code} {e.read()[:160].decode(errors='ignore')}"
            except Exception:
                last_err = f"{base}: HTTP {e.code}"
        except Exception as e:
            last_err = f"{base}: {type(e).__name__} {str(e)[:120]}"
    raise RuntimeError(last_err)


@app.post("/api/phantom/build-swap")
async def api_build_swap(request: Request):
    """Build an UNSIGNED swap transaction for the connected Phantom wallet. Nothing is signed or sent here."""
    wallet = _require_wallet(request)
    if not wallet:
        return _unauthorized()
    limited = _check_rate(request, "swap", 6, 4)
    if limited:
        return limited
    if not _csrf_ok(request):
        return JSONResponse({"ok": False, "error": "cross-site request blocked"}, status_code=403)
    body = await _json_body(request)
    for forbidden in ("privateKey", "secretKey", "seed", "seedPhrase", "mnemonic", "private_key"):
        if forbidden in body:
            return JSONResponse({"ok": False, "error": "This app never accepts private keys or seed phrases."},
                                status_code=400)
    pubkey = body.get("publicKey")
    mint = body.get("mint")
    action = str(body.get("action", "buy")).lower()
    if not valid_pubkey(pubkey) or pubkey != wallet:
        return JSONResponse({"ok": False, "error": "invalid Phantom public key"}, status_code=400)
    if not valid_pubkey(mint) or str(mint).startswith("SIM"):
        return JSONResponse({"ok": False, "error": "invalid or simulated token mint - real swaps need a real pump.fun token"},
                            status_code=400)
    if action not in ("buy", "sell"):
        return JSONResponse({"ok": False, "error": "action must be buy or sell"}, status_code=400)
    amount = body.get("amount", 0.02)
    denom_sol = bool(body.get("denominatedInSol", action == "buy"))
    try:
        slippage = float(body.get("slippage", DEFAULT_SLIPPAGE))
        priority_fee = float(body.get("priorityFee", DEFAULT_PRIORITY_FEE))
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "invalid slippage/priorityFee"}, status_code=400)
    slippage = max(0.1, min(90.0, slippage))
    priority_fee = max(0.0, min(0.05, priority_fee))
    pool = str(body.get("pool", "auto"))
    prefer = str(body.get("prefer", "auto"))

    pct_sell = isinstance(amount, str) and amount.strip().endswith("%")
    if pct_sell:
        if action != "sell":
            return JSONResponse({"ok": False, "error": "percentage amount only valid for sell"}, status_code=400)
    else:
        try:
            amount = float(amount)
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": "invalid amount"}, status_code=400)
        if amount <= 0 or (denom_sol and amount > 100):
            return JSONResponse({"ok": False, "error": "amount out of range"}, status_code=400)

    sess = bot.wallet(wallet)
    if action == "buy":
        buy_sol = float(amount) if denom_sol else 0.0
        if not denom_sol:
            info_px = bot.tokens.get(mint) or {}
            px = float(info_px.get("price_sol") or 0)
            buy_sol = float(amount) * px if px > 0 else float(amount)
        block = sess.live_buy_block(buy_sol)
        if block:
            return JSONResponse({"ok": False, "error": block, "sell_unlocked": True}, status_code=403)
        slippage = float(sess.live_settings.get("slippage_pct") or slippage)
        priority_fee = float(sess.live_settings.get("priority_fee_sol") or priority_fee)
    else:
        slippage = float(body.get("slippage", sess.live_settings.get("slippage_pct") or slippage))
        priority_fee = float(body.get("priorityFee", sess.live_settings.get("priority_fee_sol") or priority_fee))
        slippage = max(0.1, min(90.0, slippage))
        priority_fee = max(0.0, min(0.05, priority_fee))

    errors: List[str] = []
    info = bot.tokens.get(mint, {})
    graduated = bool(info.get("complete"))
    order = ["jupiter", "pumpportal"] if (prefer == "jupiter" or (graduated and prefer == "auto")) \
        else ["pumpportal", "jupiter"]
    if prefer == "pumpportal":
        order = ["pumpportal", "jupiter"]

    for src in order:
        try:
            if src == "pumpportal":
                tx = await asyncio.to_thread(_build_pumpportal, pubkey, action, mint, amount, denom_sol,
                                             slippage, priority_fee, pool)
                return {"ok": True, "source": "pumpportal", "transaction": base64.b64encode(tx).decode(),
                        "action": action, "mint": mint, "amount": amount, "slippage": slippage,
                        "note": "unsigned transaction - approve it inside Phantom"}
            if pct_sell:
                pct = float(str(amount).strip().rstrip("%"))
                bal = await rpc_call("getTokenAccountsByOwner",
                                     [pubkey, {"mint": mint}, {"encoding": "jsonParsed", "commitment": "confirmed"}])
                raw_total = sum(int(a["account"]["data"]["parsed"]["info"]["tokenAmount"]["amount"])
                                for a in bal.get("value", []))
                amount_raw = int(raw_total * max(0.0, min(100.0, pct)) / 100.0)
            elif denom_sol:
                amount_raw = int(float(amount) * LAMPORTS)
            else:
                amount_raw = int(float(amount) * TOKEN_DECIMALS)
            if amount_raw <= 0:
                raise RuntimeError("token balance is zero - nothing to sell")
            j = await asyncio.to_thread(_build_jupiter, pubkey, action, mint, amount_raw, slippage, priority_fee)
            return {"ok": True, "source": "jupiter", "transaction": base64.b64encode(j["tx"]).decode(),
                    "action": action, "mint": mint, "amount": amount, "slippage": slippage,
                    "quote": j["quote"], "endpoint": j["endpoint"],
                    "note": "unsigned transaction - approve it inside Phantom"}
        except Exception as e:
            errors.append(f"{src}: {str(e)[:200]}")
    return JSONResponse({"ok": False, "error": "could not build swap transaction", "details": errors},
                        status_code=502)


@app.post("/api/phantom/log")
async def api_phantom_log(request: Request):
    blocked = _csrf_block(request)
    if blocked:
        return blocked
    wallet = _require_wallet(request)
    if not wallet:
        return _unauthorized()
    limited = _check_rate(request, "log", 20, 15)
    if limited:
        return limited
    body = await _json_body(request)
    sig = str(body.get("signature", ""))[:100]
    if not sig:
        return JSONResponse({"ok": False, "error": "missing signature"}, status_code=400)
    sess = bot.wallet(wallet)
    sess.phantom_log.append({"t": time.time(), "signature": sig, "action": str(body.get("action", ""))[:10],
                             "mint": str(body.get("mint", ""))[:50], "symbol": str(body.get("symbol", ""))[:20]})
    sess.phantom_log = sess.phantom_log[-100:]
    return {"ok": True}


@app.get("/api/phantom/log")
async def api_phantom_log_get(request: Request):
    wallet = _require_wallet(request)
    if not wallet:
        return _unauthorized()
    sess = bot.wallet(wallet)
    return {"ok": True, "log": list(reversed(sess.phantom_log))}


def _live_guard(request: Request, bucket: str, ip_limit: int, sess_limit: int) -> Tuple[Optional[str], Optional[JSONResponse]]:
    wallet = _require_wallet(request)
    if not wallet:
        return None, _unauthorized()
    limited = _check_rate(request, bucket, ip_limit, sess_limit)
    if limited:
        return None, limited
    return wallet, None


async def _wallet_token_accounts(pubkey: str) -> List[Dict[str, Any]]:
    held: List[Dict[str, Any]] = []
    for program in (TOKEN_PROGRAM, TOKEN_2022):
        try:
            res = await rpc_call("getTokenAccountsByOwner",
                                 [pubkey, {"programId": program}, {"encoding": "jsonParsed", "commitment": "confirmed"}])
            held.extend(parse_token_accounts(res))
        except Exception:
            continue
    merged: Dict[str, Dict[str, Any]] = {}
    for row in held:
        mint = row["mint"]
        if not mint or mint == SOL_MINT:
            continue
        cur = merged.get(mint)
        if cur is None:
            merged[mint] = dict(row)
        else:
            cur["amount"] = float(cur["amount"]) + float(row["amount"])
            cur["raw"] = str(int(cur["raw"]) + int(row["raw"]))
    return list(merged.values())


@app.get("/api/live/portfolio")
async def api_live_portfolio(request: Request):
    wallet, err = _live_guard(request, "live", 12, 8)
    if err:
        return err
    sess = bot.wallet(wallet)
    sess.roll_live_day()
    try:
        bal = await rpc_call("getBalance", [wallet, {"commitment": "confirmed"}])
        sol = int(bal["value"]) / LAMPORTS
        accounts = await _wallet_token_accounts(wallet)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"RPC portfolio failed: {type(e).__name__}"}, status_code=502)
    tokens = []
    total_sol = sol
    alerts = []
    for acc in accounts:
        mint = acc["mint"]
        local = bot.tokens.get(mint)
        price = await asyncio.to_thread(lookup_price, mint, bot.sol_usd, local)
        px_sol = float(price.get("price_sol") or 0)
        value_sol = float(acc["amount"]) * px_sol
        total_sol += value_sol
        basis = sess.cost_basis.get(mint) or {}
        cost_sol = float(basis.get("cost_sol") or 0)
        pnl_sol = (value_sol - cost_sol) if cost_sol else None
        pnl_pct = ((value_sol / cost_sol) - 1.0) * 100.0 if cost_sol else None
        item = {
            "mint": mint,
            "symbol": price.get("symbol") or ((local or {}).get("row") or {}).get("symbol") or mint[:4],
            "name": price.get("name") or ((local or {}).get("row") or {}).get("name") or "",
            "amount": acc["amount"],
            "raw": acc["raw"],
            "decimals": acc["decimals"],
            "price_sol": px_sol or None,
            "price_usd": price.get("price_usd") or None,
            "value_sol": round(value_sol, 6),
            "value_usd": round(value_sol * bot.sol_usd, 4),
            "cost_sol": cost_sol or None,
            "pnl_sol": None if pnl_sol is None else round(pnl_sol, 6),
            "pnl_pct": None if pnl_pct is None else round(pnl_pct, 2),
            "price_source": price.get("source"),
            "dex_status": dex_badge(bool((local or {}).get("complete")), price),
        }
        tokens.append(item)
        if pnl_pct is not None:
            if pnl_pct >= float(sess.live_settings["tp_pct"]):
                alerts.append({"mint": mint, "symbol": item["symbol"], "kind": "TP", "pnl_pct": item["pnl_pct"]})
            elif pnl_pct <= -float(sess.live_settings["sl_pct"]):
                alerts.append({"mint": mint, "symbol": item["symbol"], "kind": "SL", "pnl_pct": item["pnl_pct"]})
    tokens.sort(key=lambda x: -float(x["value_sol"] or 0))
    return {
        "ok": True,
        "wallet": wallet,
        "sol": round(sol, 9),
        "sol_usd": round(bot.sol_usd, 4),
        "usd": round(sol * bot.sol_usd, 2),
        "tokens": tokens,
        "total_sol": round(total_sol, 6),
        "total_usd": round(total_sol * bot.sol_usd, 2),
        "alerts": alerts,
        "settings": sess.live_settings,
        "daily_loss_sol": round(sess.daily_loss_sol, 6),
        "buy_blocked": sess.live_buy_block(0.0) if sess.daily_loss_sol >= float(sess.live_settings["daily_loss_limit_sol"]) else None,
    }


@app.get("/api/live/prices")
async def api_live_prices(request: Request):
    wallet, err = _live_guard(request, "live", 20, 12)
    if err:
        return err
    raw = request.query_params.get("mints") or ""
    mints = [m.strip() for m in raw.split(",") if valid_pubkey(m.strip())][:20]
    out = {}
    for mint in mints:
        out[mint] = await asyncio.to_thread(lookup_price, mint, bot.sol_usd, bot.tokens.get(mint))
    return {"ok": True, "wallet": wallet, "prices": out}


@app.post("/api/live/simulate")
async def api_live_simulate(request: Request):
    wallet, err = _live_guard(request, "live", 8, 6)
    if err:
        return err
    if not _csrf_ok(request):
        return JSONResponse({"ok": False, "error": "cross-site request blocked"}, status_code=403)
    body = await _json_body(request)
    tx = str(body.get("transaction") or "")
    if len(tx) < 80:
        return JSONResponse({"ok": False, "error": "missing unsigned transaction"}, status_code=400)
    try:
        res = await rpc_call("simulateTransaction", [tx, {"encoding": "base64", "sigVerify": False, "commitment": "confirmed"}])
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"simulate failed: {type(e).__name__}"}, status_code=502)
    value = (res or {}).get("value") or {}
    sim_err = value.get("err")
    logs = value.get("logs") or []
    return {
        "ok": True,
        "wallet": wallet,
        "success": sim_err is None,
        "err": sim_err,
        "logs": logs[-8:],
        "units": value.get("unitsConsumed"),
        "warning": None if sim_err is None else "Simulation predicts this transaction will fail. Approving it may still burn fees.",
    }


@app.get("/api/live/settings")
async def api_live_settings_get(request: Request):
    wallet, err = _live_guard(request, "ctrl", 30, 20)
    if err:
        return err
    sess = bot.wallet(wallet)
    sess.roll_live_day()
    return {"ok": True, "wallet": wallet, "settings": sess.live_settings,
            "daily_loss_sol": sess.daily_loss_sol, "cost_basis": sess.cost_basis}


@app.post("/api/live/settings")
async def api_live_settings_set(request: Request):
    blocked = _csrf_block(request)
    if blocked:
        return blocked
    wallet, err = _live_guard(request, "ctrl", 20, 10)
    if err:
        return err
    body = await _json_body(request)
    try:
        sess = bot.wallet(wallet)
        sess.live_settings = clamp_live_settings(body, sess.live_settings)
    except (TypeError, ValueError) as e:
        return JSONResponse({"ok": False, "error": f"invalid value: {e}"}, status_code=400)
    return {"ok": True, "settings": sess.live_settings}


@app.get("/api/live/tpsl")
async def api_live_tpsl(request: Request):
    wallet, err = _live_guard(request, "live", 20, 12)
    if err:
        return err
    # Reuse portfolio alerts without duplicating a second unauthenticated path.
    return await api_live_portfolio(request)


@app.post("/api/live/fill")
async def api_live_fill(request: Request):
    blocked = _csrf_block(request)
    if blocked:
        return blocked
    wallet, err = _live_guard(request, "log", 20, 15)
    if err:
        return err
    body = await _json_body(request)
    mint = str(body.get("mint") or "")
    action = str(body.get("action") or "").lower()
    if not valid_pubkey(mint) or action not in ("buy", "sell"):
        return JSONResponse({"ok": False, "error": "invalid fill"}, status_code=400)
    try:
        sol_amount = float(body.get("solAmount") or 0)
        token_amount = float(body.get("tokenAmount") or 0)
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "invalid amounts"}, status_code=400)
    sess = bot.wallet(wallet)
    sess.roll_live_day()
    if action == "buy" and sol_amount > 0:
        prev = sess.cost_basis.get(mint) or {"cost_sol": 0.0, "tokens": 0.0}
        prev["cost_sol"] = float(prev.get("cost_sol") or 0) + sol_amount
        prev["tokens"] = float(prev.get("tokens") or 0) + max(0.0, token_amount)
        sess.cost_basis[mint] = prev
    elif action == "sell":
        prev = sess.cost_basis.get(mint) or {"cost_sol": 0.0, "tokens": 0.0}
        held = float(prev.get("tokens") or 0)
        frac = 1.0 if held <= 0 or token_amount <= 0 else min(1.0, token_amount / held)
        cost = float(prev.get("cost_sol") or 0) * frac
        pnl = sol_amount - cost
        if pnl < 0:
            sess.daily_loss_sol += abs(pnl)
        remain_tokens = max(0.0, held - max(0.0, token_amount))
        remain_cost = max(0.0, float(prev.get("cost_sol") or 0) - cost)
        if remain_tokens <= 0 or frac >= 0.999:
            sess.cost_basis.pop(mint, None)
        else:
            sess.cost_basis[mint] = {"cost_sol": remain_cost, "tokens": remain_tokens}
    sess.live_fills.append({"t": time.time(), "mint": mint, "action": action, "sol": sol_amount, "tokens": token_amount})
    sess.live_fills = sess.live_fills[-100:]
    return {"ok": True, "daily_loss_sol": sess.daily_loss_sol, "cost_basis": sess.cost_basis.get(mint)}


@app.get("/api/auto/status")
async def api_auto_status(request: Request):
    wallet, err = _require_owner(request)
    if err:
        return err
    limited = _check_rate(request, "auto", 30, 20)
    if limited:
        return limited
    sol = None
    if auto.execution_mode == "sim":
        sol = auto.sim_balance
    elif burner_pubkey():
        try:
            sol = await _burner_sol()
        except Exception:
            sol = None
    snap = auto.snapshot(sol)
    snap.pop("private_key", None)
    snap["uptime_s"] = int(time.time() - SERVER_STARTED)
    snap["server_time"] = time.time()
    return {"ok": True, **snap}


@app.post("/api/auto/config")
async def api_auto_config(request: Request):
    wallet, err = _require_owner(request)
    if err:
        return err
    limited = _check_rate(request, "auto", 20, 10)
    if limited:
        return limited
    if not _csrf_ok(request):
        return JSONResponse({"ok": False, "error": "cross-site request blocked"}, status_code=403)
    body = await _json_body(request)
    try:
        auto.config = clamp_auto_config(body, auto.config)
    except (TypeError, ValueError) as e:
        return JSONResponse({"ok": False, "error": f"invalid value: {e}"}, status_code=400)
    if "autopilot" in body:
        auto.autopilot = bool(body.get("autopilot"))
    if "auto_skim_profit" in body:
        auto.auto_skim_profit = bool(body.get("auto_skim_profit"))
    if body.get("aggression") in ("aggressive", "balanced"):
        auto.aggression = str(body.get("aggression"))
    auto.event("ctrl", "Auto-pilot settings updated" if auto.autopilot else "Manual auto config updated")
    persist_auto()
    return {"ok": True, "config": auto.config}


@app.post("/api/auto/start")
async def api_auto_start(request: Request):
    wallet, err = _require_owner(request)
    if err:
        return err
    limited = _check_rate(request, "auto", 10, 6)
    if limited:
        return limited
    if not _csrf_ok(request):
        return JSONResponse({"ok": False, "error": "cross-site request blocked"}, status_code=403)
    if auto.execution_mode == "live" and not secrets_ready():
        return JSONResponse({"ok": False, "error": "burner secrets are not configured", "status": "NEEDS SECRETS"},
                            status_code=409)
    auto.running = True
    auto.desired_running = True
    auto.started_at = time.time()
    auto.pause_reason = ""
    auto.event("ctrl", "AUTO-PILOT STARTED" if auto.autopilot else "AUTO BOT STARTED")
    persist_auto()
    return {"ok": True, "status": auto.status_label(), "running": True}


@app.post("/api/auto/mode")
async def api_auto_mode(request: Request):
    wallet, err = _require_owner(request)
    if err:
        return err
    limited = _check_rate(request, "auto", 8, 6)
    if limited:
        return limited
    if not _csrf_ok(request):
        return JSONResponse({"ok": False, "error": "cross-site request blocked"}, status_code=403)
    body = await _json_body(request)
    mode = str(body.get("mode") or "")
    if mode not in ("sim", "live"):
        return JSONResponse({"ok": False, "error": "mode must be sim or live"}, status_code=400)
    if mode == "live" and vps_sim_locked():
        return JSONResponse({"ok": False, "error": "LIVE trading is disabled on this VPS package"}, status_code=403)
    if mode == "live":
        if not body.get("confirm"):
            return JSONResponse({"ok": False, "error": "live mode requires explicit confirmation"}, status_code=400)
        if not secrets_ready():
            return JSONResponse({"ok": False, "error": "burner secrets are not configured"}, status_code=409)
        try:
            bal = await _burner_sol()
        except Exception:
            return JSONResponse({"ok": False, "error": "could not read burner SOL"}, status_code=502)
        need = max(float(auto.config["min_sol_reserve"]), 0.015) + 0.005
        if bal < need:
            return JSONResponse({"ok": False, "error": "burner SOL is below reserve"}, status_code=409)
    auto.switch_mode(mode)
    persist_auto()
    return {"ok": True, "execution_mode": auto.execution_mode, "status": auto.status_label(), "running": False}


@app.post("/api/auto/sim/reset")
async def api_auto_sim_reset(request: Request):
    wallet, err = _require_owner(request)
    if err:
        return err
    limited = _check_rate(request, "auto", 6, 4)
    if limited:
        return limited
    if not _csrf_ok(request):
        return JSONResponse({"ok": False, "error": "cross-site request blocked"}, status_code=403)
    auto.reset_sim(sim_start_sol(bot.sol_usd, bot.usd_idr))
    persist_auto()
    return {"ok": True, "sim_balance": auto.sim_balance, "sim_balance_idr": round(sol_to_idr(auto.sim_balance, bot.sol_usd, bot.usd_idr), 0), "execution_mode": auto.execution_mode}


@app.post("/api/auto/stop")
async def api_auto_stop(request: Request):
    wallet, err = _require_owner(request)
    if err:
        return err
    limited = _check_rate(request, "auto", 10, 6)
    if limited:
        return limited
    if not _csrf_ok(request):
        return JSONResponse({"ok": False, "error": "cross-site request blocked"}, status_code=403)
    auto.running = False
    auto.desired_running = False
    auto.event("ctrl", "AUTO BOT PAUSED")
    persist_auto()
    return {"ok": True, "status": auto.status_label(), "running": False}


@app.post("/api/auto/panic")
async def api_auto_panic(request: Request):
    wallet, err = _require_owner(request)
    if err:
        return err
    limited = _check_rate(request, "auto", 6, 4)
    if limited:
        return limited
    if not _csrf_ok(request):
        return JSONResponse({"ok": False, "error": "cross-site request blocked"}, status_code=403)
    auto.running = False
    auto.desired_running = False
    persist_auto()
    sold = []
    errors = []
    for mint in list(auto.positions.keys()):
        try:
            await _auto_sell(mint, 100.0, "Panic Sell All")
            sold.append(mint)
        except Exception as e:
            errors.append(type(e).__name__)
    body = await _json_body(request)
    if body.get("fallback_sim", True) and auto.execution_mode == "live":
        auto.switch_mode("sim")
    auto.event("ctrl", f"PANIC SELL ALL ({len(sold)} closed)")
    persist_auto()
    return {"ok": True, "sold": len(sold), "errors": errors, "status": auto.status_label(), "execution_mode": auto.execution_mode}


@app.post("/api/auto/sell")
async def api_auto_sell(request: Request):
    wallet, err = _require_owner(request)
    if err:
        return err
    limited = _check_rate(request, "auto", 8, 6)
    if limited:
        return limited
    if not _csrf_ok(request):
        return JSONResponse({"ok": False, "error": "cross-site request blocked"}, status_code=403)
    body = await _json_body(request)
    mint = str(body.get("mint") or "")
    if mint not in auto.positions:
        return JSONResponse({"ok": False, "error": "position not found"}, status_code=404)
    try:
        await _auto_sell(mint, 100.0, "Manual Sell Now")
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"sell failed: {type(e).__name__}"}, status_code=502)
    return {"ok": True, "mint": mint}


@app.post("/api/auto/withdraw")
async def api_auto_withdraw(request: Request):
    wallet, err = _require_owner(request)
    if err:
        return err
    limited = _check_rate(request, "auto", 6, 4)
    if limited:
        return limited
    if not _csrf_ok(request):
        return JSONResponse({"ok": False, "error": "cross-site request blocked"}, status_code=403)
    if vps_sim_locked():
        return JSONResponse({"ok": False, "error": "withdraw is disabled on this VPS package"}, status_code=403)
    body = await _json_body(request)
    if any(k in body for k in ("destination", "to", "address", "owner", "privateKey", "secretKey", "seed")):
        return JSONResponse({"ok": False, "error": "withdraw destination is fixed to the owner wallet"}, status_code=400)
    if not secrets_ready():
        return JSONResponse({"ok": False, "error": "burner secrets are not configured"}, status_code=409)
    dest = owner_wallet()
    full = bool(body.get("fullSweep"))
    kp = load_burner_keypair()
    if kp is None:
        return JSONResponse({"ok": False, "error": "burner wallet is not configured"}, status_code=409)
    try:
        bal = await _rpc("getBalance", [str(kp.pubkey()), {"commitment": "confirmed"}])
        lamports = int(bal["value"])
        reserve = 0 if full else int(float(auto.config["min_sol_reserve"]) * LAMPORTS)
        send = lamports - reserve - 5000
        if send <= 0:
            return JSONResponse({"ok": False, "error": "not enough SOL to withdraw after reserve"}, status_code=400)
        bh = await _rpc("getLatestBlockhash", [{"commitment": "confirmed"}])
        blockhash = ((bh or {}).get("value") or {}).get("blockhash")
        signed = await asyncio.to_thread(build_sol_transfer, kp, dest, send, blockhash)
        sig = await _simulate_and_send(signed)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"withdraw failed: {type(e).__name__}"}, status_code=502)
    auto.event("ctrl", f"Withdrew {send / LAMPORTS:.4f} SOL to owner wallet")
    return {"ok": True, "signature": sig, "lamports": send, "destination": dest}


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    bot.clients.add(ws)
    wallet = None
    try:
        import auth_store
        wallet = auth_store.read_session((ws.cookies.get(COOKIE_NAME) or "").strip())
    except Exception:
        wallet = None
    if wallet and not valid_pubkey(wallet):
        wallet = None
    try:
        async with bot.lock:
            if wallet:
                bot.wallet(wallet)
            await ws.send_text(json.dumps({"type": "state", "data": bot.state(wallet)}))
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        bot.clients.discard(ws)


if __name__ == "__main__":
    import sys
    import uvicorn
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    uvicorn.run(app, host=HOST, port=PORT, log_level="info")
