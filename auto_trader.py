"""Owner-only autonomous burner-wallet trading engine.

The burner private key is read only from the process environment. It is never
logged, returned by APIs, or written to disk. The engine stays PAUSED on
startup until the owner explicitly starts it.
"""
from __future__ import annotations

import base64
import json
import os
import time
from collections import deque
from typing import Any, Callable, Deque, Dict, List, Optional, Set

from live import utc_day

DEFAULT_AUTO_CONFIG = {
    "buy_amount_sol": 0.02,
    "buy_amount_ceiling_sol": 0.05,
    "max_open_positions": 2,
    "daily_loss_limit_sol": 0.10,
    "min_sol_reserve": 0.015,
    "slippage_pct": 15.0,
    "priority_fee_sol": 0.0001,
    "min_mcap_sol": 20.0,
    "max_mcap_sol": 80.0,
    "confirm_sec": 8.0,
    "min_momentum": 0.4,
    "partial_tp_pct": 50.0,
    "partial_tp_sell_pct": 50.0,
    "full_tp_pct": 150.0,
    "trail_activate_pct": 25.0,
    "trail_drop_pct": 18.0,
    "stop_loss_pct": 25.0,
    "max_hold_sec": 900.0,
    "mint_cooldown_sec": 3600.0,
}


def clamp_auto_config(data: Dict[str, Any], current: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    out = dict(current or DEFAULT_AUTO_CONFIG)
    bounds = {
        "buy_amount_sol": (0.001, 1.0),
        "buy_amount_ceiling_sol": (0.001, 2.0),
        "max_open_positions": (1, 8),
        "daily_loss_limit_sol": (0.001, 20.0),
        "min_sol_reserve": (0.005, 1.0),
        "slippage_pct": (0.1, 90.0),
        "priority_fee_sol": (0.0, 0.05),
        "min_mcap_sol": (1.0, 10000.0),
        "max_mcap_sol": (1.0, 100000.0),
        "confirm_sec": (2.0, 120.0),
        "min_momentum": (0.0, 20.0),
        "partial_tp_pct": (5.0, 500.0),
        "partial_tp_sell_pct": (10.0, 90.0),
        "full_tp_pct": (10.0, 2000.0),
        "trail_activate_pct": (5.0, 500.0),
        "trail_drop_pct": (1.0, 80.0),
        "stop_loss_pct": (1.0, 90.0),
        "max_hold_sec": (30.0, 86400.0),
        "mint_cooldown_sec": (0.0, 86400.0),
    }
    ints = {"max_open_positions"}
    for key, (lo, hi) in bounds.items():
        if key in data and data[key] is not None:
            val = int(float(data[key])) if key in ints else float(data[key])
            out[key] = max(lo, min(hi, val))
    if out["buy_amount_sol"] > out["buy_amount_ceiling_sol"]:
        out["buy_amount_sol"] = out["buy_amount_ceiling_sol"]
    if out["min_mcap_sol"] > out["max_mcap_sol"]:
        out["min_mcap_sol"] = out["max_mcap_sol"]
    return out


def load_burner_keypair():
    """Return a solders Keypair or None. Never raises the secret value."""
    raw = (os.environ.get("BOT_BURNER_PRIVATE_KEY") or "").strip()
    if not raw:
        return None
    try:
        from solders.keypair import Keypair
        if raw.startswith("["):
            arr = json.loads(raw)
            if not isinstance(arr, list) or len(arr) not in (32, 64):
                return None
            blob = bytes(int(x) & 0xFF for x in arr)
        else:
            try:
                return Keypair.from_base58_string(raw)
            except Exception:
                import base58
                blob = base58.b58decode(raw)
        if len(blob) == 64:
            return Keypair.from_bytes(blob)
        if len(blob) == 32:
            return Keypair.from_seed(blob)
    except Exception:
        return None
    return None


def owner_wallet() -> str:
    return (os.environ.get("BOT_OWNER_WALLET") or "").strip()


def burner_pubkey() -> Optional[str]:
    kp = load_burner_keypair()
    return str(kp.pubkey()) if kp is not None else None


def secrets_ready() -> bool:
    return bool(burner_pubkey() and owner_wallet())


def sign_unsigned_tx(unsigned: bytes) -> bytes:
    kp = load_burner_keypair()
    if kp is None:
        raise RuntimeError("burner wallet is not configured")
    from solders.message import to_bytes_versioned
    from solders.transaction import VersionedTransaction
    try:
        tx = VersionedTransaction.from_bytes(unsigned)
        sig = kp.sign_message(to_bytes_versioned(tx.message))
        signed = VersionedTransaction.populate(tx.message, [sig])
        return bytes(signed)
    except Exception:
        from solders.transaction import Transaction
        legacy = Transaction.from_bytes(unsigned)
        legacy.sign([kp], legacy.message.recent_blockhash)
        return bytes(legacy)


def build_sol_transfer(from_kp, to_pubkey: str, lamports: int, recent_blockhash: str) -> bytes:
    from solders.hash import Hash
    from solders.message import MessageV0
    from solders.pubkey import Pubkey
    from solders.system_program import TransferParams, transfer
    from solders.transaction import VersionedTransaction

    ix = transfer(TransferParams(
        from_pubkey=from_kp.pubkey(),
        to_pubkey=Pubkey.from_string(to_pubkey),
        lamports=int(lamports),
    ))
    msg = MessageV0.try_compile(from_kp.pubkey(), [ix], [], Hash.from_string(recent_blockhash))
    return bytes(VersionedTransaction(msg, [from_kp]))


class AutoTrader:
    def __init__(self) -> None:
        self.running = False
        self.config = dict(DEFAULT_AUTO_CONFIG)
        self.positions: Dict[str, Dict[str, Any]] = {}
        self.traded: Dict[str, float] = {}
        self.watch: Dict[str, Dict[str, Any]] = {}
        self.log: Deque[Dict[str, Any]] = deque(maxlen=120)
        self.daily_loss_sol = 0.0
        self.realized_today_sol = 0.0
        self.daily_key = utc_day()
        self.last_error = ""

    def event(self, kind: str, text: str) -> None:
        self.log.appendleft({"t": time.time(), "kind": kind, "text": text})

    def roll_day(self) -> None:
        key = utc_day()
        if key != self.daily_key:
            self.daily_key = key
            self.daily_loss_sol = 0.0
            self.realized_today_sol = 0.0

    def status_label(self) -> str:
        if not secrets_ready():
            return "NEEDS SECRETS"
        return "RUNNING" if self.running else "PAUSED"

    def snapshot(self, sol_balance: Optional[float] = None) -> Dict[str, Any]:
        self.roll_day()
        positions = []
        for p in self.positions.values():
            positions.append({
                "mint": p["mint"],
                "symbol": p["symbol"],
                "entry_sol": p["entry_sol"],
                "token_amount": p.get("token_amount"),
                "entry_price": p["entry_price"],
                "live_price": p.get("live_price"),
                "peak_price": p.get("peak_price"),
                "pnl_pct": p.get("pnl_pct"),
                "peak_pnl_pct": p.get("peak_pnl_pct"),
                "opened_at": p["opened_at"],
                "partial_tp_done": p.get("partial_tp_done", False),
            })
        return {
            "status": self.status_label(),
            "running": self.running,
            "secrets_ready": secrets_ready(),
            "burner_pubkey": burner_pubkey(),
            "owner_configured": bool(owner_wallet()),
            "sol_balance": sol_balance,
            "config": self.config,
            "positions": positions,
            "realized_today_sol": round(self.realized_today_sol, 6),
            "daily_loss_sol": round(self.daily_loss_sol, 6),
            "log": list(self.log)[:40],
            "last_error": self.last_error,
        }

    def buy_block(self, sol_balance: float) -> Optional[str]:
        self.roll_day()
        if not self.running:
            return "auto bot is paused"
        if not secrets_ready():
            return "burner secrets are not configured"
        if self.daily_loss_sol >= float(self.config["daily_loss_limit_sol"]):
            return "daily loss limit reached"
        if len(self.positions) >= int(self.config["max_open_positions"]):
            return "max open positions"
        need = float(self.config["buy_amount_sol"]) + float(self.config["min_sol_reserve"])
        if sol_balance < need:
            return "burner SOL below reserve + buy amount"
        return None

    def note_candidate(self, mint: str, row: Dict[str, Any], price: float, mcap_sol: float) -> None:
        now = time.time()
        item = self.watch.get(mint)
        if item is None:
            self.watch[mint] = {
                "first": now, "prices": [price], "score": row.get("score") or 0,
                "symbol": row.get("symbol") or "?", "mcap_sol": mcap_sol,
            }
        else:
            item["prices"].append(price)
            item["prices"] = item["prices"][-12:]
            item["score"] = row.get("score") or item["score"]
            item["mcap_sol"] = mcap_sol

    def entry_ready(self, mint: str, row: Dict[str, Any], price: float, mcap_sol: float) -> Optional[str]:
        now = time.time()
        last = self.traded.get(mint)
        if last and now - last < float(self.config["mint_cooldown_sec"]):
            return "mint cooldown"
        if mint in self.positions:
            return "already open"
        if row.get("verdict") != "PASSED":
            return "not passed"
        if row.get("holder_warning") or row.get("sniper_risk"):
            return "anti-rug flag"
        if mcap_sol < float(self.config["min_mcap_sol"]) or mcap_sol > float(self.config["max_mcap_sol"]):
            return "mcap window"
        item = self.watch.get(mint)
        if not item or now - item["first"] < float(self.config["confirm_sec"]):
            return "confirming"
        prices = item.get("prices") or [price]
        if len(prices) < 2 or prices[-1] <= prices[0]:
            return "no momentum"
        mom = (prices[-1] / prices[0] - 1.0) * 100.0
        if mom < float(self.config["min_momentum"]):
            return "weak momentum"
        return None

    def open_position(self, mint: str, symbol: str, entry_sol: float, price: float, token_amount: float) -> None:
        self.positions[mint] = {
            "mint": mint, "symbol": symbol, "entry_sol": entry_sol, "token_amount": token_amount,
            "entry_price": price, "live_price": price, "peak_price": price,
            "pnl_pct": 0.0, "peak_pnl_pct": 0.0, "opened_at": time.time(), "partial_tp_done": False,
        }
        self.traded[mint] = time.time()
        self.event("buy", f"AUTO BUY ${symbol} | {entry_sol:.4f} SOL")

    def mark_price(self, mint: str, price: float) -> None:
        p = self.positions.get(mint)
        if not p or price <= 0:
            return
        p["live_price"] = price
        p["peak_price"] = max(float(p.get("peak_price") or price), price)
        entry = float(p["entry_price"] or price)
        p["pnl_pct"] = (price / entry - 1.0) * 100.0
        p["peak_pnl_pct"] = (p["peak_price"] / entry - 1.0) * 100.0

    def exit_signal(self, mint: str) -> Optional[Dict[str, Any]]:
        p = self.positions.get(mint)
        if not p:
            return None
        pnl = float(p.get("pnl_pct") or 0)
        peak = float(p.get("peak_pnl_pct") or 0)
        age = time.time() - float(p["opened_at"])
        cfg = self.config
        if pnl <= -float(cfg["stop_loss_pct"]):
            return {"pct": 100.0, "reason": "Hard Stop Loss"}
        if (not p.get("partial_tp_done")) and pnl >= float(cfg["partial_tp_pct"]):
            return {"pct": float(cfg["partial_tp_sell_pct"]), "reason": "Partial Take Profit"}
        if pnl >= float(cfg["full_tp_pct"]):
            return {"pct": 100.0, "reason": "Full Take Profit"}
        if peak >= float(cfg["trail_activate_pct"]) and pnl <= peak - float(cfg["trail_drop_pct"]):
            return {"pct": 100.0, "reason": "Trailing Stop"}
        if age >= float(cfg["max_hold_sec"]) and pnl < float(cfg["partial_tp_pct"]):
            return {"pct": 100.0, "reason": "Max Hold Time"}
        return None

    def close_position(self, mint: str, proceeds_sol: float, reason: str, sold_pct: float) -> None:
        p = self.positions.get(mint)
        if not p:
            return
        frac = max(0.0, min(100.0, sold_pct)) / 100.0
        cost = float(p["entry_sol"]) * frac
        pnl = proceeds_sol - cost
        self.realized_today_sol += pnl
        if pnl < 0:
            self.daily_loss_sol += abs(pnl)
        if frac >= 0.999:
            self.positions.pop(mint, None)
        else:
            p["partial_tp_done"] = True
            p["entry_sol"] = float(p["entry_sol"]) * (1.0 - frac)
            p["token_amount"] = float(p.get("token_amount") or 0) * (1.0 - frac)
        self.event("sell", f"AUTO SELL ${p['symbol']} | {reason} | {pnl:+.4f} SOL")
        if self.daily_loss_sol >= float(self.config["daily_loss_limit_sol"]):
            self.running = False
            self.event("risk", "Daily loss limit reached — new buys paused, exits stay active")
