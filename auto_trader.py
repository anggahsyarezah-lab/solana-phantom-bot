"""Owner-only autonomous burner-wallet trading engine.

The burner private key is read only from the process environment. It is never
logged, returned by APIs, or written to disk. On startup the engine resumes
only when persisted desired_running is true and secrets are configured.
"""
from __future__ import annotations

import base64
import json
import os
import time
from collections import deque
from typing import Any, Callable, Deque, Dict, List, Optional, Set

from live import utc_day


def day_utc7(now: Optional[float] = None) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime((now or time.time()) + 7 * 3600))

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
    "partial_tp_pct": 40.0,
    "partial_tp_sell_pct": 50.0,
    "full_tp_pct": 120.0,
    "trail_activate_pct": 1.0,
    "trail_drop_pct": 15.0,
    "trailing_stop_pct": 15.0,
    "stop_loss_pct": 20.0,
    "max_hold_sec": 900.0,
    "max_hold_minutes": 15.0,
    "mint_cooldown_sec": 3600.0,
    "creator_cooldown_sec": 3600.0,
    "min_analyst_score": 82.0,
    "min_bonding_pct": 8.0,
    "max_bonding_pct": 55.0,
    "slippage_bps": 1500.0,
    "consecutive_loss_limit": 3,
    "consecutive_loss_pause_sec": 300.0,
}

REGIME_PARAMS = {
    "NORMAL": {
        "min_analyst_score": 84.0, "partial_tp_pct": 40.0, "partial_tp_sell_pct": 50.0,
        "full_tp_pct": 120.0, "trailing_stop_pct": 15.0, "trail_drop_pct": 15.0,
        "stop_loss_pct": 20.0, "max_hold_minutes": 12.0, "max_hold_sec": 720.0, "size_mult": 1.0,
    },
    "MOMENTUM": {
        "min_analyst_score": 84.0, "partial_tp_pct": 50.0, "partial_tp_sell_pct": 50.0,
        "full_tp_pct": 180.0, "trailing_stop_pct": 18.0, "trail_drop_pct": 18.0,
        "stop_loss_pct": 20.0, "max_hold_minutes": 12.0, "max_hold_sec": 720.0, "size_mult": 1.0,
    },
    "DEFENSIVE": {
        "min_analyst_score": 90.0, "partial_tp_pct": 25.0, "partial_tp_sell_pct": 50.0,
        "full_tp_pct": 120.0, "trailing_stop_pct": 10.0, "trail_drop_pct": 10.0,
        "stop_loss_pct": 14.0, "max_hold_minutes": 8.0, "max_hold_sec": 480.0, "size_mult": 0.6,
    },
}

BASE_SLIPPAGE_BPS = 400.0
BASE_PRIORITY_FEE_SOL = 0.00005
SKIM_PROFIT_SOL = 0.05
SKIM_FRACTION = 0.30


def autopilot_sizing(balance: float, size_mult: float = 1.0) -> Dict[str, Any]:
    balance = max(0.0, float(balance))
    if balance >= 0.05:
        reserve = 0.015
    elif balance >= 0.02:
        reserve = 0.008
    else:
        reserve = 0.005
    tradable = max(0.0, balance - reserve)
    buy = tradable * 0.15 * max(0.1, float(size_mult))
    buy = max(0.005, min(0.25, buy)) if tradable >= 0.005 else 0.0
    if buy > tradable:
        buy = tradable
    if tradable < 0.08:
        max_pos = 1
    elif tradable < 0.25:
        max_pos = 2
    else:
        max_pos = 3
    return {
        "min_sol_reserve": reserve,
        "tradable_sol": round(tradable, 6),
        "buy_amount_sol": round(buy, 6),
        "max_open_positions": max_pos,
    }


def choose_regime(rug_ratio: float, win_rate: float, consecutive_losses: int, trade_count: int) -> str:
    if float(rug_ratio) >= 0.50 or int(consecutive_losses) >= 2:
        return "DEFENSIVE"
    if int(trade_count) >= 5 and float(win_rate) >= 60.0 and float(rug_ratio) < 0.25:
        return "MOMENTUM"
    return "NORMAL"


def skim_amount(realized_since_skim: float, balance: float, reserve: float, working_capital: float) -> Optional[float]:
    if float(realized_since_skim) < SKIM_PROFIT_SOL:
        return None
    amount = float(realized_since_skim) * SKIM_FRACTION
    floor = float(reserve) + float(working_capital) + 0.005
    if float(balance) - amount < floor or amount < 0.001:
        return None
    return round(amount, 6)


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
        "trail_activate_pct": (0.0, 500.0),
        "trail_drop_pct": (1.0, 80.0),
        "trailing_stop_pct": (1.0, 80.0),
        "stop_loss_pct": (1.0, 90.0),
        "max_hold_sec": (30.0, 86400.0),
        "max_hold_minutes": (1.0, 1440.0),
        "mint_cooldown_sec": (0.0, 86400.0),
        "creator_cooldown_sec": (0.0, 86400.0),
        "min_analyst_score": (0.0, 100.0),
        "min_bonding_pct": (0.0, 100.0),
        "max_bonding_pct": (0.0, 100.0),
        "slippage_bps": (10.0, 9000.0),
        "consecutive_loss_limit": (1, 20),
        "consecutive_loss_pause_sec": (30.0, 3600.0),
    }
    ints = {"max_open_positions", "consecutive_loss_limit"}
    for key, (lo, hi) in bounds.items():
        if key in data and data[key] is not None:
            val = int(float(data[key])) if key in ints else float(data[key])
            out[key] = max(lo, min(hi, val))
    if out["buy_amount_sol"] > out["buy_amount_ceiling_sol"]:
        out["buy_amount_sol"] = out["buy_amount_ceiling_sol"]
    if out["min_mcap_sol"] > out["max_mcap_sol"]:
        out["min_mcap_sol"] = out["max_mcap_sol"]
    if "max_hold_minutes" in data and data["max_hold_minutes"] is not None:
        out["max_hold_sec"] = float(out["max_hold_minutes"]) * 60.0
    elif "max_hold_sec" in data and data["max_hold_sec"] is not None:
        out["max_hold_minutes"] = float(out["max_hold_sec"]) / 60.0
    if "trailing_stop_pct" in data and data["trailing_stop_pct"] is not None:
        out["trail_drop_pct"] = float(out["trailing_stop_pct"])
    elif "trail_drop_pct" in data and data["trail_drop_pct"] is not None:
        out["trailing_stop_pct"] = float(out["trail_drop_pct"])
    if "slippage_bps" in data and data["slippage_bps"] is not None:
        out["slippage_pct"] = float(out["slippage_bps"]) / 100.0
    elif "slippage_pct" in data and data["slippage_pct"] is not None:
        out["slippage_bps"] = float(out["slippage_pct"]) * 100.0
    if out["min_bonding_pct"] > out["max_bonding_pct"]:
        out["min_bonding_pct"] = out["max_bonding_pct"]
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
        self.desired_running = False
        self.started_at = 0.0
        self.config = dict(DEFAULT_AUTO_CONFIG)
        self.positions: Dict[str, Dict[str, Any]] = {}
        self.traded: Dict[str, float] = {}
        self.blocked_creators: Dict[str, float] = {}
        self.watch: Dict[str, Dict[str, Any]] = {}
        self.log: Deque[Dict[str, Any]] = deque(maxlen=120)
        self.history: List[Dict[str, Any]] = []
        self.daily_loss_sol = 0.0
        self.realized_today_sol = 0.0
        self.wins = 0
        self.losses = 0
        self.total_trades = 0
        self.best_trade_pct = 0.0
        self.consecutive_losses = 0
        self.pause_until = 0.0
        self.daily_key = day_utc7()
        self.last_error = ""
        self.last_heartbeat = 0.0
        self.pause_reason = ""
        self.autopilot = True
        self.auto_skim_profit = True
        self.regime = "NORMAL"
        self.day_start_balance = 0.0
        self.realized_since_skim = 0.0
        self.recent_outcomes: Deque[int] = deque(maxlen=20)
        self.rug_ratio = 0.0
        self.slippage_bps_live = BASE_SLIPPAGE_BPS
        self.priority_fee_live = BASE_PRIORITY_FEE_SOL
        self.skip_logged: Set[str] = set()
        self.last_balance = 0.0

    def event(self, kind: str, text: str) -> None:
        self.log.appendleft({"t": time.time(), "kind": kind, "text": text})

    def roll_day(self) -> None:
        key = day_utc7()
        if key != self.daily_key:
            self.daily_key = key
            self.daily_loss_sol = 0.0
            self.realized_today_sol = 0.0
            self.wins = 0
            self.losses = 0
            self.total_trades = 0
            self.best_trade_pct = 0.0
            self.day_start_balance = 0.0

    def status_label(self) -> str:
        if not secrets_ready():
            return "NEEDS SECRETS"
        if self.running and self.autopilot:
            return "AUTO-PILOT: ACTIVE (24/7)"
        return "PAUSED" if not self.running else "RUNNING"

    def rolling_win_rate(self) -> float:
        if not self.recent_outcomes:
            return 0.0
        return 100.0 * sum(self.recent_outcomes) / len(self.recent_outcomes)

    def refresh_autopilot(self, balance: float, rug_ratio: float) -> None:
        self.last_balance = float(balance or 0)
        self.rug_ratio = float(rug_ratio or 0)
        if self.day_start_balance <= 0 and self.last_balance > 0:
            self.day_start_balance = self.last_balance
        if not self.autopilot:
            return
        nxt = choose_regime(self.rug_ratio, self.rolling_win_rate(), self.consecutive_losses, len(self.recent_outcomes))
        if nxt != self.regime:
            self.event("regime", f"Switched to {nxt} mode")
            self.regime = nxt
        params = REGIME_PARAMS[self.regime]
        sized = autopilot_sizing(self.last_balance, float(params["size_mult"]))
        self.config.update(params)
        self.config["min_sol_reserve"] = sized["min_sol_reserve"]
        self.config["buy_amount_sol"] = sized["buy_amount_sol"]
        self.config["buy_amount_ceiling_sol"] = 0.25
        self.config["max_open_positions"] = sized["max_open_positions"]
        start = self.day_start_balance or self.last_balance
        self.config["daily_loss_limit_sol"] = max(0.005, round(start * 0.25, 6))
        self.config["slippage_bps"] = self.slippage_bps_live
        self.config["slippage_pct"] = self.slippage_bps_live / 100.0
        self.config["priority_fee_sol"] = self.priority_fee_live
        self.config["consecutive_loss_limit"] = 3
        self.config["consecutive_loss_pause_sec"] = 300.0

    def bump_fees(self) -> None:
        self.slippage_bps_live = min(800.0, self.slippage_bps_live + 150.0)
        self.priority_fee_live = min(0.0004, self.priority_fee_live * 1.6)
        self.config["slippage_bps"] = self.slippage_bps_live
        self.config["slippage_pct"] = self.slippage_bps_live / 100.0
        self.config["priority_fee_sol"] = self.priority_fee_live

    def reset_fees(self) -> None:
        self.slippage_bps_live = BASE_SLIPPAGE_BPS
        self.priority_fee_live = BASE_PRIORITY_FEE_SOL
        self.config["slippage_bps"] = self.slippage_bps_live
        self.config["slippage_pct"] = self.slippage_bps_live / 100.0
        self.config["priority_fee_sol"] = self.priority_fee_live

    def pilot_summary(self) -> str:
        c = self.config
        return (
            f"Bot otomatis mengatur: {float(c['buy_amount_sol']):.3f} SOL/trade · "
            f"Max {int(c['max_open_positions'])} posisi · Regime: {self.regime} · "
            f"TP +{float(c['partial_tp_pct']):.0f}%/+{float(c['full_tp_pct']):.0f}% · "
            f"Trailing {float(c['trailing_stop_pct']):.0f}% · SL -{float(c['stop_loss_pct']):.0f}%"
        )

    def note_skip(self, mint: str, symbol: str, reason: str) -> None:
        if mint in self.skip_logged:
            return
        if len(self.skip_logged) > 200:
            self.skip_logged.clear()
        self.skip_logged.add(mint)
        plain = {
            "score below minimum": "skor masih di bawah batas aman",
            "weak momentum": "harga belum naik cukup kuat",
            "no momentum": "belum ada momentum beli",
            "bonding window": "kurva bonding di luar zona aman",
            "anti-rug flag": "ada tanda risiko rug",
            "mint cooldown": "token ini baru saja ditrade",
            "creator cooldown": "kreator ini baru saja rug",
            "mcap window": "market cap di luar zona entry",
            "confirming": "masih menunggu konfirmasi",
        }.get(reason, reason)
        if reason != "confirming":
            self.event("skip", f"Lewati ${symbol}: {plain}")

    def persist_payload(self) -> Dict[str, Any]:
        self.roll_day()
        return {
            "desired_running": bool(self.desired_running),
            "started_at": self.started_at,
            "config": self.config,
            "open_positions": self.positions,
            "daily_stats": {
                "date": self.daily_key,
                "realized_pnl_sol": self.realized_today_sol,
                "daily_loss_sol": self.daily_loss_sol,
                "wins": self.wins,
                "losses": self.losses,
                "total_trades": self.total_trades,
                "best_trade_pct": self.best_trade_pct,
            },
            "trade_history": self.history[-100:],
            "cooldowns": {"mints": self.traded, "creators": self.blocked_creators},
            "consecutive_losses": self.consecutive_losses,
            "pause_until": self.pause_until,
            "pause_reason": self.pause_reason,
            "autopilot": bool(self.autopilot),
            "auto_skim_profit": bool(self.auto_skim_profit),
            "regime": self.regime,
            "day_start_balance": self.day_start_balance,
            "realized_since_skim": self.realized_since_skim,
            "recent_outcomes": list(self.recent_outcomes),
            "rug_ratio": self.rug_ratio,
            "slippage_bps_live": self.slippage_bps_live,
            "priority_fee_live": self.priority_fee_live,
        }

    def restore(self, payload: Optional[Dict[str, Any]]) -> None:
        if not payload:
            return
        self.desired_running = bool(payload.get("desired_running"))
        self.started_at = float(payload.get("started_at") or 0)
        if isinstance(payload.get("config"), dict):
            self.config = clamp_auto_config(payload["config"], DEFAULT_AUTO_CONFIG)
        positions = payload.get("open_positions") or {}
        if isinstance(positions, dict):
            self.positions = positions
        stats = payload.get("daily_stats") or {}
        if stats.get("date") == day_utc7():
            self.daily_key = stats.get("date")
            self.realized_today_sol = float(stats.get("realized_pnl_sol") or 0)
            self.daily_loss_sol = float(stats.get("daily_loss_sol") or 0)
            self.wins = int(stats.get("wins") or 0)
            self.losses = int(stats.get("losses") or 0)
            self.total_trades = int(stats.get("total_trades") or 0)
            self.best_trade_pct = float(stats.get("best_trade_pct") or 0)
        hist = payload.get("trade_history") or []
        if isinstance(hist, list):
            self.history = hist[-100:]
        cool = payload.get("cooldowns") or {}
        self.traded = dict(cool.get("mints") or {})
        self.blocked_creators = dict(cool.get("creators") or {})
        self.consecutive_losses = int(payload.get("consecutive_losses") or 0)
        self.pause_until = float(payload.get("pause_until") or 0)
        self.pause_reason = str(payload.get("pause_reason") or "")
        self.autopilot = bool(payload.get("autopilot", True))
        self.auto_skim_profit = bool(payload.get("auto_skim_profit", True))
        regime = str(payload.get("regime") or "NORMAL")
        self.regime = regime if regime in REGIME_PARAMS else "NORMAL"
        self.day_start_balance = float(payload.get("day_start_balance") or 0)
        self.realized_since_skim = float(payload.get("realized_since_skim") or 0)
        outcomes = payload.get("recent_outcomes") or []
        self.recent_outcomes = deque((1 if int(x) else 0 for x in outcomes[-20:]), maxlen=20)
        self.rug_ratio = float(payload.get("rug_ratio") or 0)
        self.slippage_bps_live = float(payload.get("slippage_bps_live") or BASE_SLIPPAGE_BPS)
        self.priority_fee_live = float(payload.get("priority_fee_live") or BASE_PRIORITY_FEE_SOL)
        self.running = False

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
            "desired_running": self.desired_running,
            "started_at": self.started_at,
            "last_heartbeat": self.last_heartbeat,
            "pause_reason": self.pause_reason,
            "secrets_ready": secrets_ready(),
            "burner_pubkey": burner_pubkey(),
            "owner_configured": bool(owner_wallet()),
            "sol_balance": sol_balance,
            "config": self.config,
            "positions": positions,
            "realized_today_sol": round(self.realized_today_sol, 6),
            "daily_loss_sol": round(self.daily_loss_sol, 6),
            "wins": self.wins,
            "losses": self.losses,
            "total_trades": self.total_trades,
            "win_rate": round((self.wins / self.total_trades) * 100.0, 1) if self.total_trades else 0.0,
            "best_trade_pct": round(self.best_trade_pct, 2),
            "history": list(reversed(self.history[-40:])),
            "log": list(self.log)[:40],
            "last_error": self.last_error,
            "autopilot": self.autopilot,
            "auto_skim_profit": self.auto_skim_profit,
            "regime": self.regime,
            "pilot_summary": self.pilot_summary(),
            "rug_ratio": round(self.rug_ratio, 3),
            "day_start_balance": round(self.day_start_balance, 6),
            "realized_since_skim": round(self.realized_since_skim, 6),
        }

    def buy_block(self, sol_balance: float) -> Optional[str]:
        self.roll_day()
        if not self.running:
            return "auto bot is paused"
        if not secrets_ready():
            return "burner secrets are not configured"
        if time.time() < self.pause_until:
            return self.pause_reason or "consecutive-loss cooldown"
        if self.daily_loss_sol >= float(self.config["daily_loss_limit_sol"]):
            self.running = False
            self.desired_running = False
            self.pause_reason = "daily loss limit reached"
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
        creator = str(row.get("creator") or "")
        blocked = self.blocked_creators.get(creator)
        if creator and blocked and now - float(blocked) < float(self.config["creator_cooldown_sec"]):
            return "creator cooldown"
        if row.get("verdict") != "PASSED":
            return "not passed"
        if float(row.get("score") or 0) < float(self.config["min_analyst_score"]):
            return "score below minimum"
        bonding = float(row.get("bonding_pct") or 0)
        if bonding < float(self.config["min_bonding_pct"]) or bonding > float(self.config["max_bonding_pct"]):
            return "bonding window"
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

    def open_position(self, mint: str, symbol: str, entry_sol: float, price: float, token_amount: float, creator: str = "") -> None:
        self.positions[mint] = {
            "mint": mint, "symbol": symbol, "creator": creator, "entry_sol": entry_sol, "token_amount": token_amount,
            "entry_price": price, "live_price": price, "peak_price": price,
            "pnl_pct": 0.0, "peak_pnl_pct": 0.0, "opened_at": time.time(), "partial_tp_done": False,
        }
        self.traded[mint] = time.time()
        self.event("buy", f"Beli ${symbol} sebesar {entry_sol:.4f} SOL karena skor dan momentum lolos filter {self.regime}")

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
        trail = float(cfg.get("trailing_stop_pct") or cfg["trail_drop_pct"])
        if pnl > 0 and peak > 0:
            peak_price = float(p.get("peak_price") or 0)
            live = float(p.get("live_price") or 0)
            if peak_price > 0 and live <= peak_price * (1.0 - trail / 100.0):
                return {"pct": 100.0, "reason": "Trailing Stop"}
        hold = float(cfg.get("max_hold_minutes") or 15) * 60.0
        if age >= hold and pnl < float(cfg["partial_tp_pct"]):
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
        pnl_pct = (pnl / cost * 100.0) if cost else 0.0
        self.total_trades += 1
        self.realized_since_skim += pnl
        if pnl >= 0:
            self.wins += 1
            self.consecutive_losses = 0
            self.recent_outcomes.append(1)
        else:
            self.losses += 1
            self.daily_loss_sol += abs(pnl)
            self.consecutive_losses += 1
            self.recent_outcomes.append(0)
        self.best_trade_pct = max(self.best_trade_pct, pnl_pct)
        if frac >= 0.999:
            self.positions.pop(mint, None)
        else:
            p["partial_tp_done"] = True
            p["entry_sol"] = float(p["entry_sol"]) * (1.0 - frac)
            p["token_amount"] = float(p.get("token_amount") or 0) * (1.0 - frac)
        self.event("sell", f"Jual ${p['symbol']}: {reason} · hasil {pnl:+.4f} SOL")
        if pnl < 0 and ("Stop" in reason or "Rug" in reason):
            self.block_creator(str(p.get("creator") or ""))
        if self.consecutive_losses >= int(self.config["consecutive_loss_limit"]):
            self.pause_until = time.time() + float(self.config["consecutive_loss_pause_sec"])
            self.pause_reason = "consecutive-loss cooldown"
            self.event("risk", "Tiga kali rugi beruntun — bot istirahat 5 menit, lalu jalan lagi otomatis")
        if self.daily_loss_sol >= float(self.config["daily_loss_limit_sol"]):
            self.running = False
            self.desired_running = False
            self.pause_reason = "daily loss limit reached"
            self.event("risk", "Batas rugi harian tercapai (25% saldo awal hari ini). Bot berhenti beli dan tetap menjaga posisi terbuka.")

    def record_trade(self, side: str, mint: str, symbol: str, signature: str, sol: float, reason: str = "") -> None:
        self.history.append({
            "t": time.time(), "side": side, "mint": mint, "symbol": symbol,
            "signature": signature, "sol": sol, "reason": reason,
            "solscan": f"https://solscan.io/tx/{signature}" if signature else "",
        })
        self.history = self.history[-100:]

    def block_creator(self, creator: str) -> None:
        if creator:
            self.blocked_creators[creator] = time.time()
