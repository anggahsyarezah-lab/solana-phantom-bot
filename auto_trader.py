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
from vps_lock import vps_sim_locked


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
        "min_analyst_score": 74.0, "partial_tp_pct": 40.0, "partial_tp_sell_pct": 50.0,
        "full_tp_pct": 120.0, "trailing_stop_pct": 15.0, "trail_drop_pct": 15.0,
        "stop_loss_pct": 20.0, "max_hold_minutes": 12.0, "max_hold_sec": 720.0, "size_mult": 1.0,
    },
    "MOMENTUM": {
        "min_analyst_score": 74.0, "partial_tp_pct": 50.0, "partial_tp_sell_pct": 50.0,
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
SIM_START_IDR = 83_000_000.0
USD_IDR_FALLBACK = 16550.0
SOL_USD_FALLBACK = 150.0
SIM_IDR_EPOCH = 83_000_002
SIM_FEE_PCT = 0.0125
SIM_PRIORITY_SOL = 0.0002
SIM_FILL_LATENCY_MS = 1000.0
PUMP_FEE_PCT = 1.25


def sol_to_idr(sol: float, sol_usd: float, usd_idr: float) -> float:
    return float(sol) * max(0.0, float(sol_usd)) * max(0.0, float(usd_idr))


def idr_to_sol(idr: float, sol_usd: float, usd_idr: float) -> float:
    rate = max(0.0, float(sol_usd)) * max(0.0, float(usd_idr))
    if rate <= 0:
        return 0.0
    return float(idr) / rate


def sim_start_sol(sol_usd: float = SOL_USD_FALLBACK, usd_idr: float = USD_IDR_FALLBACK) -> float:
    return round(idr_to_sol(SIM_START_IDR, sol_usd or SOL_USD_FALLBACK, usd_idr or USD_IDR_FALLBACK), 6)


SIM_START_SOL = sim_start_sol()


def sim_slippage_pct(nonce: str) -> float:
    """Fallback impact only when curve reserves are missing. Prefer curve_impact_pct."""
    n = sum(ord(ch) for ch in str(nonce)) % 2001
    return 1.5 + (n / 1000.0)


def curve_impact_pct(amount_sol: float, v_sol: float, v_tokens: float = 0.0) -> float:
    """Constant-product price impact for a SOL buy against pump.fun virtual reserves."""
    amount = max(0.0, float(amount_sol))
    sol = float(v_sol or 0)
    tokens = float(v_tokens or 0)
    if amount <= 0 or sol <= 0:
        return 2.0
    if tokens <= 0:
        tokens = 1_073_000_000.0
    spot = sol / tokens
    out = tokens * amount / (sol + amount)
    if out <= 0 or spot <= 0:
        return 2.0
    avg = amount / out
    return max(0.0, (avg / spot - 1.0) * 100.0)


def curve_sell_sol(token_amount: float, v_sol: float, v_tokens: float) -> float:
    tokens = max(0.0, float(token_amount))
    sol = float(v_sol or 0)
    supply = float(v_tokens or 0)
    if tokens <= 0 or sol <= 0 or supply <= 0:
        return 0.0
    return sol * tokens / (supply + tokens)


def sim_buy_debit(amount_sol: float, slip_pct: float) -> float:
    return float(amount_sol) * (1.0 + SIM_FEE_PCT + float(slip_pct) / 100.0) + SIM_PRIORITY_SOL


def sim_sell_credit(gross_sol: float, slip_pct: float) -> float:
    return max(0.0, float(gross_sol) * (1.0 - SIM_FEE_PCT - float(slip_pct) / 100.0) - SIM_PRIORITY_SOL)


def new_ledger(mode: str) -> Dict[str, Any]:
    start = SIM_START_SOL if mode == "sim" else 0.0
    return {
        "balance": start,
        "positions": {},
        "history": [],
        "daily_key": day_utc7(),
        "realized_today_sol": 0.0,
        "daily_loss_sol": 0.0,
        "wins": 0,
        "losses": 0,
        "total_trades": 0,
        "lifetime_wins": 0,
        "lifetime_losses": 0,
        "lifetime_trades": 0,
        "best_trade_pct": 0.0,
        "realized_pnl": 0.0,
        "fees_paid": 0.0,
        "gross_win": 0.0,
        "gross_loss": 0.0,
        "peak_equity": start,
        "max_drawdown_pct": 0.0,
        "consecutive_losses": 0,
        "recent_outcomes": [],
        "day_start_balance": start if mode == "sim" else 0.0,
        "realized_since_skim": 0.0,
    }


def readiness_score(ledger: Dict[str, Any]) -> Dict[str, Any]:
    history = ledger.get("history") or []
    sells = [h for h in history if isinstance(h, dict) and h.get("side") == "sell" and h.get("pnl_sol") is not None]
    pnls = [float(h.get("pnl_sol") or 0) for h in sells]
    pcts = [float(h.get("pnl_pct") or 0) for h in sells]
    trades = len(pnls) if pnls else int(ledger.get("lifetime_trades") or ledger.get("total_trades") or 0)
    wins = sum(1 for x in pnls if x > 0) if pnls else int(ledger.get("lifetime_wins") or ledger.get("wins") or 0)
    win_rate = (wins / trades * 100.0) if trades else 0.0
    gross_win = sum(x for x in pnls if x > 0) if pnls else float(ledger.get("gross_win") or 0)
    gross_loss = abs(sum(x for x in pnls if x < 0)) if pnls else float(ledger.get("gross_loss") or 0)
    if gross_loss > 0:
        profit_factor = gross_win / gross_loss
    elif gross_win > 0:
        profit_factor = 99.0
    else:
        profit_factor = 0.0
    net = sum(pnls) if pnls else float(ledger.get("realized_pnl") or 0)
    dd = float(ledger.get("max_drawdown_pct") or 0)
    fees = float(ledger.get("fees_paid") or 0)
    equity = float(ledger.get("equity_sol") or 0)
    start = float(ledger.get("start_sol") or 0)
    equity_ok = equity > start if start > 0 and equity > 0 else net > 0
    worst = min(pcts) if pcts else 0.0
    ranked = sorted(pnls, reverse=True)
    without_best = sum(ranked[3:]) if len(ranked) > 3 else (sum(ranked) if ranked else 0.0)
    later = pnls[len(pnls) // 2:] if pnls else []
    later_net = sum(later) if later else 0.0
    sample_ok = trades >= 30
    robust_ok = bool(pnls) and without_best > 0 and later_net > 0
    loss_ok = (not pcts) or worst >= -25.0
    ready_live = sample_ok and equity_ok and profit_factor >= 1.2 and robust_ok and loss_ok
    if ready_live:
        label = "SIAP UJI LIVE (Modal Kecil)"
    else:
        label = "BELUM SIAP (Masih Uji Coba)"
    return {
        "trades": trades,
        "win_rate": round(win_rate, 1),
        "profit_factor": round(profit_factor, 2),
        "max_drawdown_pct": round(dd, 2),
        "net_pnl_sol": round(net, 6),
        "fee_impact_sol": round(fees, 6),
        "avg_win_sol": round(gross_win / wins, 6) if wins else 0.0,
        "avg_loss_sol": round(gross_loss / max(trades - wins, 1), 6) if gross_loss else 0.0,
        "worst_trade_pct": round(worst, 2),
        "without_best3_sol": round(without_best, 6),
        "later_half_sol": round(later_net, 6),
        "ready_live": ready_live,
        "label": label,
        "note": "Hasil SIM setelah fee kurva, fee pump.fun 1,25%, dan latensi isi. Ini bukan jaminan profit.",
        "criteria": [
            {"name": "Minimal 30 trade SIM tertutup", "ok": sample_ok, "detail": f"{trades}/30"},
            {"name": "Ekuitas di atas Rp 83.000.000", "ok": equity_ok, "detail": f"{net:+.4f} SOL"},
            {"name": "Profit factor minimal 1.20", "ok": profit_factor >= 1.2, "detail": f"{profit_factor:.2f}"},
            {"name": "Tetap positif tanpa 3 trade terbaik", "ok": bool(pnls) and without_best > 0, "detail": f"{without_best:+.4f} SOL"},
            {"name": "Paruh akhir sampel positif", "ok": bool(later) and later_net > 0, "detail": f"{later_net:+.4f} SOL"},
            {"name": "Rugi satu trade maksimal 25%", "ok": loss_ok, "detail": f"{worst:.1f}%"},
        ],
    }


def autopilot_sizing(balance: float, size_mult: float = 1.0, aggressive: bool = False) -> Dict[str, Any]:
    balance = max(0.0, float(balance))
    if balance >= 0.05:
        reserve = 0.015
    elif balance >= 0.02:
        reserve = 0.008
    else:
        reserve = 0.005
    tradable = max(0.0, balance - reserve)
    buy_cap = 0.25 if tradable < 2.0 else max(0.25, tradable * 0.12)
    buy = tradable * 0.15 * max(0.1, float(size_mult))
    buy = max(0.005, min(buy_cap, buy)) if tradable >= 0.005 else 0.0
    if buy > tradable:
        buy = tradable
    # Same fractional size in SIM and LIVE: 1.5% of equity, never more than 2%.
    max_pos = 2
    frac = min(0.02, max(0.01, 0.015 * max(0.1, float(size_mult))))
    buy = balance * frac
    buy = max(0.005, buy) if tradable >= 0.005 else 0.0
    if buy > tradable:
        buy = tradable
    return {
        "min_sol_reserve": reserve,
        "tradable_sol": round(tradable, 6),
        "buy_amount_sol": round(buy, 6),
        "max_open_positions": max_pos,
    }


def choose_regime(rug_ratio: float, win_rate: float, consecutive_losses: int, trade_count: int, profit_factor: float = 1.3) -> str:
    if float(rug_ratio) >= 0.50 or int(consecutive_losses) >= 2:
        return "DEFENSIVE"
    if int(trade_count) >= 6 and float(profit_factor) < 0.9:
        return "DEFENSIVE"
    if int(trade_count) >= 5 and float(win_rate) >= 60.0 and float(rug_ratio) < 0.25 and float(profit_factor) >= 1.2:
        return "MOMENTUM"
    return "NORMAL"


LIVE_GAS_FLOOR_SOL = 0.015
LIVE_HARD_TRADE_CAP_SOL = 0.08
DUST_TOKEN_AMOUNT = 1.0


BE_ARM_PCT = 40.0
BE_FLOOR_PCT = 3.0
TRAIL_ARM_PCT = 40.0
HARD_STOP_PCT = 20.0


def dip_reclaim_ready(prices: List[float], row: Dict[str, Any]) -> bool:
    clean = [float(x) for x in prices if float(x) > 0]
    if len(clean) < 5:
        return False
    peak_i = max(range(len(clean) - 2), key=lambda i: clean[i])
    peak = clean[peak_i]
    after = clean[peak_i + 1:]
    if len(after) < 2 or peak <= 0:
        return False
    low = min(after[:-1])
    dip = (peak - low) / peak * 100.0
    if dip < 6.0 or dip > 28.0:
        return False
    if not (clean[-1] > clean[-2] and clean[-1] > low):
        return False
    reclaim = (clean[-1] - low) / max(peak - low, 1e-12)
    if reclaim < 0.45:
        return False
    unique = int(row.get("unique_buyers") or 0)
    buys = float(row.get("buys") or 0)
    sells = float(row.get("sells") or 0)
    if unique and unique < 3:
        return False
    if buys and sells and buys < sells:
        return False
    return True


def net_edge_block(row: Dict[str, Any], mcap_sol: float, buy_sol: float, slippage_pct: float, priority_fee_sol: float) -> Optional[str]:
    liquidity = float(row.get("v_sol") or row.get("market_cap_sol") or mcap_sol or 0)
    buy_sol = max(0.005, float(buy_sol or 0.02))
    if liquidity > 0 and liquidity < max(8.0, buy_sol * 12.0):
        return "edge below round-trip cost"
    round_trip_pct = 2.0 + max(0.0, float(slippage_pct)) + (float(priority_fee_sol) / buy_sol) * 100.0
    expected_edge_pct = max(float(row.get("score") or 0) - 70.0, 0.0) * 0.15
    if expected_edge_pct and expected_edge_pct < round_trip_pct * 0.35 and liquidity and liquidity < 18:
        return "edge below round-trip cost"
    return None


def traction_score(row: Dict[str, Any]) -> float:
    samples = int(row.get("trade_samples") or 0)
    if samples < 4:
        return 55.0
    buys = float(row.get("buys") or 0)
    sells = float(row.get("sells") or 0)
    unique = int(row.get("unique_buyers") or 0)
    ratio = buys / max(sells, 1.0)
    score = 35.0 + min(30.0, unique * 6.0) + min(25.0, max(0.0, ratio - 1.0) * 18.0)
    if unique <= 1:
        score -= 35.0
    if ratio < 1.0:
        score -= 15.0
    return max(0.0, min(100.0, score))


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
    if vps_sim_locked():
        return None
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
        self.lifetime_wins = 0
        self.lifetime_losses = 0
        self.lifetime_trades = 0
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
        self.skip_counts: Dict[str, int] = {}
        self.tokens_seen = 0
        self.pending_sim = None
        self.jito_status = "fallback rpc"
        self.entry_checks = 0
        self.last_entry_reason = ""
        self.loop_ticks = 0
        self.last_loop_error = ""
        self.last_buy_block = ""
        self.last_balance = 0.0
        self.execution_mode = "sim"
        self.ledgers = {"sim": new_ledger("sim"), "live": new_ledger("live")}
        self.sim_balance = SIM_START_SOL
        self.sim_idr_epoch = SIM_IDR_EPOCH
        self.sim_start_sol_usd = 0.0
        self.sim_start_usd_idr = 0.0
        self.sim_start_sol_idr = 0.0
        self.sim_start_bankroll_sol = 0.0
        self.fees_paid = 0.0
        self.gross_win = 0.0
        self.gross_loss = 0.0
        self.realized_pnl = 0.0
        self.peak_equity = SIM_START_SOL
        self.max_drawdown_pct = 0.0
        self.creator_blocklist: Set[str] = set()
        self.learn_buckets: Dict[str, Dict[str, float]] = {}
        self.aggression = "aggressive"
        self.owner_label = ""
        self.equity_curve: List[float] = []
        self.fill_log: List[Dict[str, Any]] = []
        self.avg_fill_latency_ms = 0.0
        self.avg_actual_slippage_pct = 0.0
        self._load_ledger("sim")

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
            if self.pause_reason == "daily loss limit reached":
                self.pause_reason = ""

    def sim_trade_count(self) -> int:
        buys = sum(1 for h in self.history if h.get("side") == "buy")
        return max(int(self.total_trades), buys, len(self.positions))

    def status_label(self) -> str:
        if self.execution_mode == "live" and not secrets_ready():
            return "NEEDS SECRETS"
        if self.running and self.execution_mode == "sim":
            return "AUTO-PILOT SIM · 24/7"
        if self.running and self.execution_mode == "live":
            return "AUTO-PILOT LIVE · 24/7"
        return "PAUSED"

    def _ledger_snapshot(self) -> Dict[str, Any]:
        return {
            "balance": self.sim_balance if self.execution_mode == "sim" else self.last_balance,
            "positions": self.positions,
            "history": self.history[-100:],
            "daily_key": self.daily_key,
            "realized_today_sol": self.realized_today_sol,
            "daily_loss_sol": self.daily_loss_sol,
            "wins": self.wins,
            "losses": self.losses,
            "total_trades": self.total_trades,
            "lifetime_wins": self.lifetime_wins,
            "lifetime_losses": self.lifetime_losses,
            "lifetime_trades": self.lifetime_trades,
            "best_trade_pct": self.best_trade_pct,
            "realized_pnl": self.realized_pnl,
            "equity_sol": (self.sim_balance if self.execution_mode == "sim" else self.last_balance) + sum(
                float(p.get("entry_sol") or 0) * (1.0 + float(p.get("pnl_pct") or 0) / 100.0) for p in self.positions.values()
            ),
            "start_sol": float(self.day_start_balance or SIM_START_SOL),
            "fees_paid": self.fees_paid,
            "gross_win": self.gross_win,
            "gross_loss": self.gross_loss,
            "peak_equity": self.peak_equity,
            "max_drawdown_pct": self.max_drawdown_pct,
            "consecutive_losses": self.consecutive_losses,
            "recent_outcomes": list(self.recent_outcomes),
            "day_start_balance": self.day_start_balance,
            "realized_since_skim": self.realized_since_skim,
        }

    def _load_ledger(self, mode: str) -> None:
        led = self.ledgers.get(mode) or new_ledger(mode)
        self.ledgers[mode] = led
        self.positions = led["positions"]
        self.history = list(led.get("history") or [])
        self.daily_key = led.get("daily_key") or day_utc7()
        self.realized_today_sol = float(led.get("realized_today_sol") or 0)
        self.daily_loss_sol = float(led.get("daily_loss_sol") or 0)
        self.wins = int(led.get("wins") or 0)
        self.losses = int(led.get("losses") or 0)
        self.total_trades = int(led.get("total_trades") or 0)
        self.lifetime_wins = int(led.get("lifetime_wins") or self.wins)
        self.lifetime_losses = int(led.get("lifetime_losses") or self.losses)
        self.lifetime_trades = int(led.get("lifetime_trades") or self.total_trades)
        if self.lifetime_trades == 0:
            sells = sum(1 for h in (led.get("history") or []) if h.get("side") == "sell")
            if sells:
                self.lifetime_trades = sells
        self.best_trade_pct = float(led.get("best_trade_pct") or 0)
        self.realized_pnl = float(led.get("realized_pnl") or 0)
        self.fees_paid = float(led.get("fees_paid") or 0)
        self.gross_win = float(led.get("gross_win") or 0)
        self.gross_loss = float(led.get("gross_loss") or 0)
        self.peak_equity = float(led.get("peak_equity") or 0)
        self.max_drawdown_pct = float(led.get("max_drawdown_pct") or 0)
        self.consecutive_losses = int(led.get("consecutive_losses") or 0)
        self.recent_outcomes = deque((1 if int(x) else 0 for x in (led.get("recent_outcomes") or [])[-20:]), maxlen=20)
        self.day_start_balance = float(led.get("day_start_balance") or 0)
        self.realized_since_skim = float(led.get("realized_since_skim") or 0)
        if mode == "sim":
            self.sim_balance = float(led.get("balance") or SIM_START_SOL)

    def switch_mode(self, mode: str) -> None:
        if mode not in ("sim", "live"):
            raise ValueError("mode must be sim or live")
        if mode == "live" and vps_sim_locked():
            raise ValueError("LIVE trading is disabled on this VPS package")
        self.ledgers[self.execution_mode] = self._ledger_snapshot()
        self.execution_mode = mode
        self._load_ledger(mode)
        self.running = False
        self.desired_running = False
        self.event("ctrl", "Mode diganti ke SIM paper" if mode == "sim" else "Mode diganti ke LIVE. SIM tetap tersimpan terpisah.")

    def rebase_sim_bankroll(self, start_sol: float) -> bool:
        if int(self.sim_idr_epoch or 0) == SIM_IDR_EPOCH:
            return False
        start = max(0.01, float(start_sol))
        sim = dict(self.ledgers.get("sim") or new_ledger("sim"))
        lifetime = {
            "lifetime_wins": sim.get("lifetime_wins") or 0,
            "lifetime_losses": sim.get("lifetime_losses") or 0,
            "lifetime_trades": sim.get("lifetime_trades") or 0,
        }
        fresh = new_ledger("sim")
        if int(self.sim_idr_epoch or 0) < 83_000_002:
            lifetime = {"lifetime_wins": 0, "lifetime_losses": 0, "lifetime_trades": 0}
        fresh.update(lifetime)
        fresh["balance"] = start
        fresh["peak_equity"] = start
        fresh["day_start_balance"] = start
        self.ledgers["sim"] = fresh
        if self.execution_mode == "sim":
            self._load_ledger("sim")
            self.sim_balance = start
            self.peak_equity = start
            self.day_start_balance = start
        self.sim_idr_epoch = SIM_IDR_EPOCH
        self.event("ctrl", "Saldo SIM ditop-up ke Rp 83.000.000")
        return True

    def retarget_untouched_sim(self, start_sol: float) -> bool:
        if self.execution_mode != "sim" or self.history or self.positions:
            return False
        start = max(0.01, float(start_sol))
        if abs(float(self.sim_balance) - start) < 0.000001:
            return False
        self.sim_balance = start
        self.peak_equity = start
        self.day_start_balance = start
        self.ledgers["sim"]["balance"] = start
        self.ledgers["sim"]["peak_equity"] = start
        self.ledgers["sim"]["day_start_balance"] = start
        self.sim_start_bankroll_sol = start
        return True

    def lock_sim_fx(self, sol_usd: float, usd_idr: float) -> bool:
        """Remember the SOL/IDR rate used when this SIM ledger started."""
        if float(self.sim_start_sol_idr or 0) > 0:
            if not self.history and not self.positions:
                self.sim_start_bankroll_sol = float(self.sim_balance or 0)
            return False
        sol = float(sol_usd or 0)
        fx = float(usd_idr or 0)
        if sol <= 0 or fx <= 0:
            return False
        self.sim_start_sol_usd = sol
        self.sim_start_usd_idr = fx
        self.sim_start_sol_idr = sol * fx
        if not self.history and not self.positions:
            self.sim_start_bankroll_sol = float(self.sim_balance or 0)
        elif not self.sim_start_bankroll_sol:
            self.sim_start_bankroll_sol = sim_start_sol(sol, fx)
        return True

    def sim_pnl_split(self, equity_sol: float, sol_usd: float, usd_idr: float) -> Dict[str, float]:
        start_rate = float(self.sim_start_sol_idr or 0)
        start_sol = float(self.sim_start_bankroll_sol or 0)
        now_rate = max(0.0, float(sol_usd or 0) * float(usd_idr or 0))
        equity = float(equity_sol or 0)
        if start_rate <= 0 or start_sol <= 0:
            return {
                "trading_pnl_idr": 0.0,
                "fx_pnl_idr": 0.0,
                "start_sol_idr": start_rate,
                "start_bankroll_sol": start_sol,
            }
        trading = (equity - start_sol) * start_rate
        fx = equity * (now_rate - start_rate)
        return {
            "trading_pnl_idr": trading,
            "fx_pnl_idr": fx,
            "start_sol_idr": start_rate,
            "start_bankroll_sol": start_sol,
        }

    def reset_sim(self, start_sol: Optional[float] = None) -> None:
        start = float(start_sol or SIM_START_SOL)
        fresh = new_ledger("sim")
        fresh["balance"] = start
        fresh["peak_equity"] = start
        fresh["day_start_balance"] = start
        self.ledgers["sim"] = fresh
        self.sim_idr_epoch = SIM_IDR_EPOCH
        self.sim_start_sol_usd = 0.0
        self.sim_start_usd_idr = 0.0
        self.sim_start_sol_idr = 0.0
        self.sim_start_bankroll_sol = start
        if self.execution_mode == "sim":
            self._load_ledger("sim")
            self.running = False
            self.desired_running = False
        self.event("ctrl", "SIM direset ke Rp 83.000.000")

    def mark_equity(self) -> None:
        locked = 0.0
        for p in self.positions.values():
            locked += float(p.get("entry_sol") or 0) * (1.0 + float(p.get("pnl_pct") or 0) / 100.0)
        equity = (self.sim_balance if self.execution_mode == "sim" else self.last_balance) + locked
        self.equity_curve.append(round(equity, 6))
        self.equity_curve = self.equity_curve[-80:]
        self.peak_equity = max(self.peak_equity, equity)
        if self.peak_equity > 0:
            dd = (self.peak_equity - equity) / self.peak_equity * 100.0
            self.max_drawdown_pct = max(self.max_drawdown_pct, dd)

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
        pf = (self.gross_win / self.gross_loss) if self.gross_loss > 0 else (1.3 if self.gross_win > 0 else 1.0)
        nxt = choose_regime(self.rug_ratio, self.rolling_win_rate(), self.consecutive_losses, len(self.recent_outcomes), pf)
        if nxt != self.regime:
            self.event("regime", f"Switched to {nxt} mode")
            self.regime = nxt
        params = REGIME_PARAMS[self.regime]
        sized = autopilot_sizing(self.last_balance, float(params["size_mult"]), self.aggression == "aggressive")
        self.config.update(params)
        reserve = float(sized["min_sol_reserve"])
        if self.execution_mode == "live":
            reserve = max(reserve, LIVE_GAS_FLOOR_SOL)
        buy = float(sized["buy_amount_sol"])
        if self.execution_mode == "live":
            buy = min(buy, max(0.0, self.last_balance * 0.02))
        self.config["min_sol_reserve"] = reserve
        self.config["buy_amount_sol"] = buy
        self.config["buy_amount_ceiling_sol"] = max(buy, 0.005)
        self.config["max_open_positions"] = 2
        start = self.day_start_balance or self.last_balance
        self.config["daily_loss_limit_sol"] = max(0.005, round(start * 0.05, 6))
        self.config["slippage_bps"] = self.slippage_bps_live
        self.config["slippage_pct"] = self.slippage_bps_live / 100.0
        self.config["priority_fee_sol"] = self.priority_fee_live
        self.config["consecutive_loss_limit"] = 3
        self.config["consecutive_loss_pause_sec"] = 300.0
        self.config["confirm_sec"] = 20.0
        self.config["min_momentum"] = 0.4
        self.config["min_bonding_pct"] = 20.0
        self.config["max_bonding_pct"] = 55.0
        self.config["partial_tp_pct"] = 40.0
        self.config["stop_loss_pct"] = HARD_STOP_PCT
        self.config["trailing_stop_pct"] = 12.0
        self.config["max_hold_sec"] = 120.0
        self.config["max_hold_minutes"] = 2.0
        self.config["min_analyst_score"] = 70.0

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
        self.last_entry_reason = reason
        self.skip_counts[reason] = int(self.skip_counts.get(reason) or 0) + 1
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
            "execution_mode": self.execution_mode,
            "creator_blocklist": sorted(self.creator_blocklist),
            "learn_buckets": self.learn_buckets,
            "aggression": self.aggression,
            "sim_idr_epoch": int(self.sim_idr_epoch or 0),
            "sim_start_sol_usd": float(self.sim_start_sol_usd or 0),
            "sim_start_usd_idr": float(self.sim_start_usd_idr or 0),
            "sim_start_sol_idr": float(self.sim_start_sol_idr or 0),
            "sim_start_bankroll_sol": float(self.sim_start_bankroll_sol or 0),
            "owner_label": self.owner_label,
            "equity_curve": self.equity_curve[-80:],
            "fill_log": self.fill_log[-40:],
            "ledgers": {
                "sim": self._ledger_snapshot() if self.execution_mode == "sim" else self.ledgers["sim"],
                "live": self._ledger_snapshot() if self.execution_mode == "live" else self.ledgers["live"],
            },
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
        self.creator_blocklist = set(payload.get("creator_blocklist") or [])
        buckets = payload.get("learn_buckets") or {}
        self.learn_buckets = buckets if isinstance(buckets, dict) else {}
        profile = str(payload.get("aggression") or "aggressive")
        self.aggression = profile if profile in ("aggressive", "balanced") else "aggressive"
        self.sim_idr_epoch = int(payload.get("sim_idr_epoch") or 0)
        self.sim_start_sol_usd = float(payload.get("sim_start_sol_usd") or 0)
        self.sim_start_usd_idr = float(payload.get("sim_start_usd_idr") or 0)
        self.sim_start_sol_idr = float(payload.get("sim_start_sol_idr") or 0)
        self.sim_start_bankroll_sol = float(payload.get("sim_start_bankroll_sol") or 0)
        self.owner_label = str(payload.get("owner_label") or "")[:32]
        curve = payload.get("equity_curve") or []
        self.equity_curve = [float(x) for x in curve[-80:]] if isinstance(curve, list) else []
        fills = payload.get("fill_log") or []
        self.fill_log = fills[-40:] if isinstance(fills, list) else []
        self._refresh_fill_averages()
        ledgers = payload.get("ledgers")
        if isinstance(ledgers, dict) and isinstance(ledgers.get("sim"), dict) and isinstance(ledgers.get("live"), dict):
            self.ledgers = {"sim": ledgers["sim"], "live": ledgers["live"]}
            self.ledgers["sim"].setdefault("positions", {})
            self.ledgers["live"].setdefault("positions", {})
        else:
            # Older saves were live-only. Keep that ledger isolated and start the owner in SIM.
            live = new_ledger("live")
            live["positions"] = self.positions
            live["history"] = self.history
            live["realized_today_sol"] = self.realized_today_sol
            live["daily_loss_sol"] = self.daily_loss_sol
            live["wins"] = self.wins
            live["losses"] = self.losses
            live["total_trades"] = self.total_trades
            live["best_trade_pct"] = self.best_trade_pct
            self.ledgers = {"sim": new_ledger("sim"), "live": live}
        mode = str(payload.get("execution_mode") or "sim")
        self.execution_mode = mode if mode in ("sim", "live") else "sim"
        if vps_sim_locked():
            self.execution_mode = "sim"
        self._load_ledger(self.execution_mode)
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
            "aggression": self.aggression,
            "pilot_summary": self.pilot_summary(),
            "rug_ratio": round(self.rug_ratio, 3),
            "day_start_balance": round(self.day_start_balance, 6),
            "realized_since_skim": round(self.realized_since_skim, 6),
            "execution_mode": self.execution_mode,
            "sim_balance": round(self.sim_balance, 6),
            "readiness": readiness_score(self.ledgers["sim"] if self.execution_mode != "sim" else self._ledger_snapshot()),
            "creator_blocklist_count": len(self.creator_blocklist),
            "diagnostics": {
                "tokens_seen": self.tokens_seen,
                "skip_reasons": dict(sorted(self.skip_counts.items(), key=lambda kv: -kv[1])[:8]),
            },
        }

    def buy_block(self, sol_balance: float) -> Optional[str]:
        self.roll_day()
        if not self.running:
            return "auto bot is paused"
        if self.execution_mode == "live" and not secrets_ready():
            return "burner secrets are not configured"
        if time.time() < self.pause_until:
            return self.pause_reason or "consecutive-loss cooldown"
        if self.daily_loss_sol >= float(self.config["daily_loss_limit_sol"]):
            self.pause_reason = "daily loss limit reached"
            return "daily loss limit reached"
        if self.execution_mode == "live":
            open_exposure = sum(float(p.get("entry_sol") or 0) for p in self.positions.values())
            if open_exposure >= max(0.02, sol_balance * 0.6):
                return "exposure cap"
            if float(self.config["buy_amount_sol"]) > LIVE_HARD_TRADE_CAP_SOL:
                return "per-trade cap"
        if len(self.positions) >= int(self.config["max_open_positions"]):
            return "max open positions"
        reserve = float(self.config["min_sol_reserve"])
        if self.execution_mode == "live":
            reserve = max(reserve, LIVE_GAS_FLOOR_SOL)
        need = float(self.config["buy_amount_sol"]) + reserve
        if sol_balance < need:
            return "burner SOL below reserve + buy amount"
        if self.execution_mode == "live" and sol_balance - float(self.config["buy_amount_sol"]) < LIVE_GAS_FLOOR_SOL:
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
        if creator and creator in self.creator_blocklist:
            return "creator blocked"
        blocked = self.blocked_creators.get(creator)
        if creator and blocked and now - float(blocked) < float(self.config["creator_cooldown_sec"]):
            return "creator cooldown"
        if row.get("verdict") != "PASSED":
            return "not passed"
        score = float(row.get("score") or 0) + self.learned_adjust(row)
        if score < float(self.config["min_analyst_score"]):
            return "score below minimum"
        bonding = float(row.get("bonding_pct") or 0)
        max_bond = float(self.config["max_bonding_pct"])
        max_mcap = float(self.config["max_mcap_sol"])
        min_bond = float(self.config["min_bonding_pct"])
        min_bond = max(min_bond, 20.0)
        max_bond = min(max_bond, 55.0) if max_bond > 0 else 55.0
        if bonding < min_bond or bonding > max_bond:
            return "bonding window"
        age = float(row.get("age_sec") or 0)
        if age < 20.0:
            return "too early"
        if row.get("bundle_risk") or row.get("sniper_risk"):
            return "sniper or bundle"
        top10 = row.get("top10_holder_pct")
        holders_known = str(row.get("holders_status") or "") == "ok" and top10 is not None
        if holders_known and (row.get("holder_warning") or float(top10) >= 40.0):
            return "anti-rug flag"
        if row.get("dev_sold") or row.get("cluster_dump"):
            return "dev sold early"
        gp = row.get("goplus") or {}
        flags = " ".join(str(x).lower() for x in (gp.get("flags") or []))
        if gp.get("status") == "ok" and "freeze authority" in flags:
            return "token safety gate: freeze_auth"
        if gp.get("status") == "ok" and "mint authority" in flags:
            return "token safety gate: mint_auth"
        if gp.get("status") == "ok" and ("non-transferable" in flags or "transfer hook" in flags):
            return "token safety gate: transfer_hook"
        if float(row.get("dev_buy_pct") or 0) > 8.0:
            return "dev buy too large"
        if row.get("copycat"):
            return "copycat launch"
        samples = int(row.get("trade_samples") or 0)
        unique = int(row.get("unique_buyers") or 0)
        buys = float(row.get("buys") or 0)
        sells = float(row.get("sells") or 0)
        if unique < 8:
            return "few buyers"
        if float(row.get("buyer_growth") or 0) <= 0 and unique < 12:
            return "buyers not growing"
        if buys / max(sells, 1.0) < 1.8:
            return "weak buy pressure"
        if not holders_known and (unique < 8 or row.get("dev_sold")):
            return "holder data unknown"
        buy_for_edge = float(self.config.get("buy_amount_sol") or 0.02)
        liquidity = float(row.get("v_sol") or mcap_sol or 0)
        if liquidity > 0:
            # Keep the checked size inside the curve depth the edge gate accepts.
            buy_for_edge = min(buy_for_edge, max(0.01, liquidity / 12.0))
        edge_block = net_edge_block(row, mcap_sol, buy_for_edge,
                                    float(self.config.get("slippage_pct") or 4.0),
                                    float(self.config.get("priority_fee_sol") or 0.0001))
        if edge_block:
            return edge_block
        if mcap_sol < float(self.config["min_mcap_sol"]) or mcap_sol > max_mcap:
            return "mcap window"
        item = self.watch.get(mint)
        if not item or now - item["first"] < float(self.config["confirm_sec"]):
            return "confirming"
        watch_prices = [float(x) for x in (item.get("prices") or []) if float(x) > 0]
        hist = [float(x) for x in (row.get("price_hist") or []) if float(x) > 0]
        # A short chart history must not replace a longer watch series.
        # Live pump.fun tokens often have only two RPC points; swapping those in
        # made every aggressive entry fail "confirming ticks" forever.
        if len(hist) > len(watch_prices):
            prices = hist[-12:]
        else:
            prices = watch_prices or ([price] if price > 0 else [])
        series = prices if len(prices) >= 5 else hist
        if dip_reclaim_ready(series, row):
            return None
        if len(series) >= 2 and series[-1] < series[-2]:
            return "fakeout"
        if len(series) >= 2 and series[-1] >= series[-2]:
            return None
        return "waiting dip reclaim"

    def open_position(self, mint: str, symbol: str, entry_sol: float, price: float, token_amount: float, creator: str = "") -> None:
        self.positions[mint] = {
            "mint": mint, "symbol": symbol, "creator": creator, "entry_sol": entry_sol, "token_amount": token_amount,
            "entry_age_sec": None, "entry_bonding_pct": None, "entry_buyers": None, "entry_ratio": None,
            "entry_price": price, "live_price": price, "peak_price": price,
            "pnl_pct": 0.0, "peak_pnl_pct": 0.0, "opened_at": time.time(),
            "last_price_at": time.time(), "price_updates": 0,
            "partial_tp_done": False, "second_tp_done": False, "be_armed": False,
            "entry_reason": f"skor lolos, traction {traction_score({'trade_samples': 0}):.0f}, regime {self.regime}",
        }
        self.traded[mint] = time.time()
        self.event("buy", f"Beli ${symbol} sebesar {entry_sol:.4f} SOL karena skor dan momentum lolos filter {self.regime}")

    def mark_price(self, mint: str, price: float) -> None:
        p = self.positions.get(mint)
        if not p or price <= 0:
            return
        p["live_price"] = price
        p["peak_price"] = max(float(p.get("peak_price") or price), price)
        p["last_price_at"] = time.time()
        p["price_updates"] = int(p.get("price_updates") or 0) + 1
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
        info_flags = p.get("exit_flags") or {}
        if info_flags.get("dev_sold") or info_flags.get("cluster_dump") or info_flags.get("sell_cascade"):
            return {"pct": 100.0, "reason": "Emergency Exit"}
        stop = min(22.0, max(18.0, float(cfg.get("stop_loss_pct") or HARD_STOP_PCT)))
        if pnl <= -stop:
            p["stop_gap_pct"] = round(pnl, 2)
            return {"pct": 100.0, "reason": "Hard Stop Loss"}
        stall_after = 120.0
        if age >= stall_after and float(p.get("peak_pnl_pct") or 0) < 3.0 and pnl <= 0:
            return {"pct": 100.0, "reason": "Stalled Entry"}
        if peak >= BE_ARM_PCT or p.get("partial_tp_done"):
            p["be_armed"] = True
        if p.get("be_armed") and pnl <= BE_FLOOR_PCT and pnl < peak:
            return {"pct": 100.0, "reason": "Break-Even Shield"}
        if (not p.get("partial_tp_done")) and pnl >= float(cfg.get("partial_tp_pct") or 40.0):
            # Sell enough of the runner to recover capital plus round-trip fees.
            recover = min(90.0, max(55.0, 100.0 / (1.0 + pnl / 100.0) + 8.0))
            return {"pct": round(recover, 1), "reason": "Partial Take Profit"}
        if pnl >= float(cfg.get("full_tp_pct") or 120.0):
            return {"pct": 100.0, "reason": "Full Take Profit"}
        if peak >= TRAIL_ARM_PCT:
            trail = float(cfg.get("trailing_stop_pct") or 12.0)
            if info_flags.get("sell_spike"):
                trail = min(trail, 8.0)
            peak_price = float(p.get("peak_price") or 0)
            live = float(p.get("live_price") or 0)
            if peak_price > 0 and live <= peak_price * (1.0 - trail / 100.0):
                return {"pct": 100.0, "reason": "Trailing Stop"}
        if age >= stall_after and not p.get("partial_tp_done") and pnl < 8.0:
            return {"pct": 100.0, "reason": "Max Hold Time"}
        return None

    def close_position(self, mint: str, proceeds_sol: float, reason: str, sold_pct: float) -> None:
        p = self.positions.get(mint)
        if not p:
            return
        frac = max(0.0, min(100.0, sold_pct)) / 100.0
        cost = float(p["entry_sol"]) * frac
        if self.execution_mode == "sim":
            slip = float(p.get("exit_impact_pct") or sim_slippage_pct(mint + reason))
            gross = max(0.0, proceeds_sol)
            credit = sim_sell_credit(gross, slip)
            self.fees_paid += max(0.0, gross - credit)
            self.sim_balance += credit
            proceeds_sol = credit
        pnl = proceeds_sol - cost
        self.realized_today_sol += pnl
        pnl_pct = (pnl / cost * 100.0) if cost else 0.0
        self.total_trades += 1
        self.lifetime_trades += 1
        self.realized_since_skim += pnl
        self.realized_pnl += pnl
        if pnl >= 0:
            self.gross_win += pnl
        else:
            self.gross_loss += abs(pnl)
        if pnl >= 0:
            self.wins += 1
            self.lifetime_wins += 1
            self.consecutive_losses = 0
            self.recent_outcomes.append(1)
        else:
            self.losses += 1
            self.lifetime_losses += 1
            self.daily_loss_sol += abs(pnl)
            self.consecutive_losses += 1
            self.recent_outcomes.append(0)
        self.best_trade_pct = max(self.best_trade_pct, pnl_pct)
        self.learn_outcome(p, pnl)
        self.last_close = {
            "pnl_sol": pnl,
            "pnl_pct": pnl_pct,
            "hold_sec": max(0.0, time.time() - float(p.get("opened_at") or time.time())),
            "reason": reason,
            "symbol": p.get("symbol"),
            "entry_age_sec": p.get("entry_age_sec"),
            "entry_bonding_pct": p.get("entry_bonding_pct"),
            "entry_buyers": p.get("entry_buyers"),
            "entry_ratio": p.get("entry_ratio"),
            "exit_price": p.get("live_price"),
            "entry_price": p.get("entry_price"),
        }
        if frac >= 0.999:
            self.positions.pop(mint, None)
        else:
            if reason == "Second Take Profit":
                p["second_tp_done"] = True
            else:
                p["partial_tp_done"] = True
            p["entry_sol"] = float(p["entry_sol"]) * (1.0 - frac)
            p["token_amount"] = float(p.get("token_amount") or 0) * (1.0 - frac)
        self.event("sell", f"Jual ${p['symbol']}: {reason} · hasil {pnl:+.4f} SOL")
        if frac >= 0.999:
            self.traded[mint] = time.time()
        if pnl < 0 and ("Stop" in reason or "Rug" in reason or "Hold" in reason or "Emergency" in reason or "dump" in reason.lower()):
            self.block_creator(str(p.get("creator") or ""))
            self.traded[mint] = time.time()
        self.mark_equity()
        if self.consecutive_losses >= int(self.config["consecutive_loss_limit"]):
            self.pause_until = time.time() + float(self.config["consecutive_loss_pause_sec"])
            self.pause_reason = "consecutive-loss cooldown"
            self.event("risk", "Tiga kali rugi beruntun — bot istirahat 5 menit, lalu jalan lagi otomatis")
        if self.daily_loss_sol >= float(self.config["daily_loss_limit_sol"]):
            self.pause_reason = "daily loss limit reached"
            self.event("risk", "Batas rugi harian tercapai. Entri baru berhenti sampai hari berikutnya, posisi terbuka tetap dijaga.")

    def record_trade(self, side: str, mint: str, symbol: str, signature: str, sol: float, reason: str = "") -> None:
        row = {
            "t": time.time(), "side": side, "mint": mint, "symbol": symbol,
            "signature": signature, "sol": sol, "reason": reason,
            "solscan": f"https://solscan.io/tx/{signature}" if signature else "",
        }
        closed = getattr(self, "last_close", None) if side == "sell" else None
        if isinstance(closed, dict):
            row["pnl_sol"] = round(float(closed.get("pnl_sol") or 0), 6)
            row["pnl_pct"] = round(float(closed.get("pnl_pct") or 0), 2)
            row["hold_sec"] = round(float(closed.get("hold_sec") or 0), 1)
            row["reason"] = closed.get("reason") or reason
            for key in ("entry_age_sec", "entry_bonding_pct", "entry_buyers", "entry_ratio", "entry_price", "exit_price"):
                if closed.get(key) is not None:
                    row[key] = closed.get(key)
        self.history.append(row)
        self.history = self.history[-100:]

    def record_fill(self, latency_ms: float, expected_slip_pct: float, actual_slip_pct: float, impact_pct: float = 0.0) -> None:
        self.fill_log.append({
            "t": time.time(),
            "latency_ms": round(float(latency_ms), 1),
            "expected_slip_pct": round(float(expected_slip_pct), 2),
            "actual_slip_pct": round(float(actual_slip_pct), 2),
            "impact_pct": round(float(impact_pct), 2),
        })
        self.fill_log = self.fill_log[-40:]
        self._refresh_fill_averages()

    def _refresh_fill_averages(self) -> None:
        if not self.fill_log:
            self.avg_fill_latency_ms = 0.0
            self.avg_actual_slippage_pct = 0.0
            return
        self.avg_fill_latency_ms = sum(float(x.get("latency_ms") or 0) for x in self.fill_log) / len(self.fill_log)
        self.avg_actual_slippage_pct = sum(float(x.get("actual_slip_pct") or 0) for x in self.fill_log) / len(self.fill_log)

    def portfolio_stats(self) -> Dict[str, Any]:
        sells = [h for h in self.history if h.get("side") == "sell" and h.get("pnl_sol") is not None]
        pnls = [float(h.get("pnl_sol") or 0) for h in sells]
        wins = [x for x in pnls if x > 0]
        losses = [x for x in pnls if x < 0]
        streak = 0
        for pnl in reversed(pnls):
            if pnl > 0:
                streak += 1
            else:
                break
        return {
            "best_sol": round(max(pnls), 6) if pnls else 0.0,
            "worst_sol": round(min(pnls), 6) if pnls else 0.0,
            "avg_win_sol": round(sum(wins) / len(wins), 6) if wins else 0.0,
            "avg_loss_sol": round(sum(losses) / len(losses), 6) if losses else 0.0,
            "win_streak": streak,
            "equity_curve": list(self.equity_curve[-40:]),
        }

    def conviction_size(self, base: float, row: Dict[str, Any]) -> float:
        score = float(row.get("score") or 0) + self.learned_adjust(row)
        buyers = int(row.get("unique_buyers") or 0)
        mult = 1.15 if score >= 90 and buyers >= 4 else (0.55 if score < 80 else 0.85)
        if self.max_drawdown_pct >= 15 or self.consecutive_losses >= 2:
            mult *= 0.6
        return max(0.005, min(float(self.config.get("buy_amount_ceiling_sol") or 0.25), base * mult))

    def setup_key(self, row: Dict[str, Any]) -> str:
        bonding = float(row.get("bonding_pct") or 0)
        zone = "early" if bonding < 20 else ("mid" if bonding < 40 else "late")
        vel = "fast" if int(row.get("unique_buyers") or 0) >= 4 else "slow"
        return self.score_bucket(row) + "|" + zone + "|" + vel

    def score_bucket(self, row_or_pos: Dict[str, Any]) -> str:
        score = float(row_or_pos.get("score") or row_or_pos.get("entry_score") or 0)
        if score >= 90:
            return "90+"
        if score >= 80:
            return "80-89"
        return "70-79"

    def learned_adjust(self, row: Dict[str, Any]) -> float:
        bucket = self.learn_buckets.get(self.score_bucket(row)) or {}
        wins = float(bucket.get("wins") or 0)
        losses = float(bucket.get("losses") or 0)
        n = wins + losses
        if n < 4:
            return 0.0
        rate = wins / n
        if rate < 0.4:
            return -6.0
        if rate > 0.6:
            return 3.0
        return 0.0

    def learn_outcome(self, pos: Dict[str, Any], pnl: float) -> None:
        key = self.setup_key(pos)
        bucket = self.learn_buckets.setdefault(key, {"wins": 0, "losses": 0})
        if pnl >= 0:
            bucket["wins"] = float(bucket.get("wins") or 0) + 1
        else:
            bucket["losses"] = float(bucket.get("losses") or 0) + 1

    def reconcile_holdings(self, held: Dict[str, float], sol_balance: Optional[float] = None) -> Dict[str, int]:
        added = removed = updated = 0
        clean = {mint: float(amount) for mint, amount in held.items() if float(amount) >= DUST_TOKEN_AMOUNT}
        for mint, amount in clean.items():
            if mint in self.positions:
                self.positions[mint]["token_amount"] = amount
                updated += 1
                continue
            self.positions[mint] = {
                "mint": mint, "symbol": mint[:4], "creator": "", "entry_sol": 0.0, "token_amount": amount,
                "entry_price": 1e-12, "live_price": 0.0, "peak_price": 0.0, "pnl_pct": 0.0, "peak_pnl_pct": 0.0,
                "opened_at": time.time(), "partial_tp_done": False, "second_tp_done": False, "reconciled": True,
            }
            added += 1
        for mint in list(self.positions.keys()):
            if mint not in clean:
                self.positions.pop(mint, None)
                removed += 1
        if sol_balance is not None:
            self.last_balance = float(sol_balance)
        return {"added": added, "removed": removed, "updated": updated}

    def block_creator(self, creator: str) -> None:
        if creator:
            self.blocked_creators[creator] = time.time()
            self.creator_blocklist.add(creator)

    def apply_sim_buy(self, amount_sol: float, mint: str, v_sol: float = 0.0, v_tokens: float = 0.0) -> float:
        slip = curve_impact_pct(amount_sol, v_sol, v_tokens) if float(v_sol or 0) > 0 else sim_slippage_pct(mint)
        debit = sim_buy_debit(amount_sol, slip)
        if self.sim_balance < debit:
            raise RuntimeError("sim balance too low")
        self.sim_balance -= debit
        fee = max(0.0, debit - amount_sol)
        self.fees_paid += fee
        self.realized_pnl -= fee
        return debit
