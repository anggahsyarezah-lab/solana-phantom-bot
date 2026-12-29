"""
Paper Trading Engine (SIM mode, 100% virtual funds).

No wallet, private key or transaction is ever touched here. Positions are
simulated fills against the observed market-cap of pump.fun tokens, including
configurable simulated fees and slippage so results are not unrealistically rosy.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, asdict, fields
from typing import Any, Dict, List, Optional


@dataclass
class PaperSettings:
    starting_balance_usd: float = 50.0
    max_position_usd: float = 5.0
    max_position_pct: float = 10.0       # position = min(max_position_usd, equity * pct)
    take_profit_pct: float = 35.0
    stop_loss_pct: float = 15.0
    trailing_stop_pct: float = 10.0      # armed once price has been >= entry * (1 + trail)
    max_concurrent: int = 3
    daily_loss_cap_pct: float = 20.0
    fee_pct: float = 1.0                 # simulated pump.fun fee per side
    slippage_pct: float = 1.5            # simulated slippage per side
    max_hold_sec: float = 900.0          # time stop (0 = off)
    stale_exit_sec: float = 180.0        # exit if no price update for this long (0 = off)
    min_entry_score: float = 50.0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def update(self, data: Dict[str, Any]) -> Dict[str, Any]:
        applied: Dict[str, Any] = {}
        names = {f.name for f in fields(self)}
        bounds = {
            "starting_balance_usd": (1.0, 1_000_000.0),
            "max_position_usd": (0.1, 1_000_000.0),
            "max_position_pct": (0.1, 100.0),
            "take_profit_pct": (0.5, 10_000.0),
            "stop_loss_pct": (0.5, 99.0),
            "trailing_stop_pct": (0.0, 99.0),
            "max_concurrent": (1, 50),
            "daily_loss_cap_pct": (0.5, 100.0),
            "fee_pct": (0.0, 20.0),
            "slippage_pct": (0.0, 50.0),
            "max_hold_sec": (0.0, 7 * 86400.0),
            "stale_exit_sec": (0.0, 86400.0),
            "min_entry_score": (0.0, 100.0),
        }
        for k, v in (data or {}).items():
            if k not in names or v is None:
                continue
            v = int(float(v)) if k == "max_concurrent" else float(v)
            lo, hi = bounds[k]
            v = max(lo, min(hi, v))
            setattr(self, k, v)
            applied[k] = v
        return applied


class PaperTrader:
    def __init__(self, settings: Optional[PaperSettings] = None) -> None:
        self.s = settings or PaperSettings()
        self.running = True
        self.reset()

    # ------------------------------------------------------------------ state
    def reset(self) -> None:
        now = time.time()
        self.cash = float(self.s.starting_balance_usd)
        self.start_balance = float(self.s.starting_balance_usd)
        self.day_start_equity = self.cash
        self.day_key = time.strftime("%Y-%m-%d", time.gmtime(now))
        self.positions: Dict[str, Dict[str, Any]] = {}
        self.closed: List[Dict[str, Any]] = []
        self.equity_history: List[Dict[str, float]] = [{"t": now, "equity": round(self.cash, 4)}]
        self.halted_reason = ""
        self.started_at = now
        self.traded_mints: set = set()

    # ------------------------------------------------------------- helpers
    def _cost(self) -> float:
        return (self.s.fee_pct + self.s.slippage_pct) / 100.0

    def positions_value(self) -> float:
        total = 0.0
        for p in self.positions.values():
            total += p["qty"] * p["last_price"] * (1.0 - self._cost()) * p.get("sol_usd_now", p["sol_usd_entry"])
        return total

    def equity(self) -> float:
        return self.cash + self.positions_value()

    def _roll_day(self, now: float) -> None:
        key = time.strftime("%Y-%m-%d", time.gmtime(now))
        if key != self.day_key:
            self.day_key = key
            self.day_start_equity = self.equity()
            if self.halted_reason == "Daily Loss Cap":
                self.halted_reason = ""

    def record_equity(self, now: Optional[float] = None) -> None:
        now = now or time.time()
        self.equity_history.append({"t": now, "equity": round(self.equity(), 4)})
        if len(self.equity_history) > 1500:
            self.equity_history = self.equity_history[-1500:]

    # ------------------------------------------------------------- trading
    def can_open(self, mint: str) -> Optional[str]:
        if not self.running:
            return "paused"
        if self.halted_reason:
            return self.halted_reason
        eq = self.equity()
        if self.day_start_equity > 0:
            dd = (self.day_start_equity - eq) / self.day_start_equity * 100.0
            if dd >= self.s.daily_loss_cap_pct:
                self.halted_reason = "Daily Loss Cap"
                return self.halted_reason
        if mint in self.positions or mint in self.traded_mints:
            return "already traded"
        if len(self.positions) >= self.s.max_concurrent:
            return "max positions"
        return None

    def open_position(self, token: Dict[str, Any], price_sol: float, sol_usd: float,
                      feed: str, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        now = now or time.time()
        mint = token["mint"]
        if self.can_open(mint) is not None or price_sol <= 0:
            return None
        eq = self.equity()
        size = min(self.s.max_position_usd, eq * self.s.max_position_pct / 100.0, self.cash)
        if size < 0.10:
            return None
        fill = price_sol * (1.0 + self._cost())
        qty = size / (fill * sol_usd)          # token quantity (in SOL terms priced)
        self.cash -= size
        pos = {
            "mint": mint,
            "symbol": token.get("symbol", "?"),
            "name": token.get("name", ""),
            "score": token.get("score", 0),
            "entry_price": fill,
            "entry_price_raw": price_sol,
            "last_price": price_sol,
            "peak_price": price_sol,
            "qty": qty,
            "size_usd": round(size, 4),
            "sol_usd_entry": sol_usd,
            "opened_at": now,
            "last_update": now,
            "trail_armed": False,
            "feed": feed,
            "entry_bonding_pct": token.get("bonding_pct", 0.0),
        }
        self.positions[mint] = pos
        self.traded_mints.add(mint)
        self.record_equity(now)
        return pos

    def on_price(self, mint: str, price_sol: float, now: Optional[float] = None,
                 complete: bool = False) -> Optional[Dict[str, Any]]:
        now = now or time.time()
        p = self.positions.get(mint)
        if p is None or price_sol <= 0:
            return None
        p["last_price"] = price_sol
        p["last_update"] = now
        p["peak_price"] = max(p["peak_price"], price_sol)
        entry = p["entry_price"]
        exit_price = price_sol * (1.0 - self._cost())
        change = (exit_price / entry - 1.0) * 100.0
        if self.s.trailing_stop_pct > 0 and not p["trail_armed"]:
            if p["peak_price"] >= entry * (1.0 + self.s.trailing_stop_pct / 100.0):
                p["trail_armed"] = True
        reason = None
        if change >= self.s.take_profit_pct:
            reason = "Take Profit"
        elif change <= -self.s.stop_loss_pct:
            reason = "Stop Loss"
        elif p["trail_armed"] and price_sol <= p["peak_price"] * (1.0 - self.s.trailing_stop_pct / 100.0):
            reason = "Trailing Stop"
        elif complete:
            reason = "Graduated"
        if reason:
            return self.close_position(mint, reason, now)
        return None

    def close_position(self, mint: str, reason: str, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        now = now or time.time()
        p = self.positions.pop(mint, None)
        if p is None:
            return None
        sol_usd = p.get("sol_usd_now", p["sol_usd_entry"])
        proceeds = p["qty"] * p["last_price"] * (1.0 - self._cost()) * sol_usd
        self.cash += proceeds
        pnl = proceeds - p["size_usd"]
        trade = {
            "mint": mint,
            "symbol": p["symbol"],
            "score": p["score"],
            "size_usd": round(p["size_usd"], 4),
            "proceeds_usd": round(proceeds, 4),
            "pnl_usd": round(pnl, 4),
            "pnl_pct": round(pnl / p["size_usd"] * 100.0, 2) if p["size_usd"] else 0.0,
            "entry_price": p["entry_price"],
            "exit_price": p["last_price"],
            "opened_at": p["opened_at"],
            "closed_at": now,
            "hold_sec": round(now - p["opened_at"], 1),
            "reason": reason,
            "feed": p["feed"],
        }
        self.closed.append(trade)
        if len(self.closed) > 500:
            self.closed = self.closed[-500:]
        self.record_equity(now)
        return trade

    def tick(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        """Time-based checks: time stop, stale prices, daily loss cap."""
        now = now or time.time()
        self._roll_day(now)
        events: List[Dict[str, Any]] = []
        for mint, p in list(self.positions.items()):
            if self.s.max_hold_sec > 0 and now - p["opened_at"] >= self.s.max_hold_sec:
                events.append(self.close_position(mint, "Time Stop", now))
            elif self.s.stale_exit_sec > 0 and now - p["last_update"] >= self.s.stale_exit_sec:
                events.append(self.close_position(mint, "Stale Price", now))
        eq = self.equity()
        if self.day_start_equity > 0:
            dd = (self.day_start_equity - eq) / self.day_start_equity * 100.0
            if dd >= self.s.daily_loss_cap_pct and self.halted_reason != "Daily Loss Cap":
                self.halted_reason = "Daily Loss Cap"
                for mint in list(self.positions.keys()):
                    events.append(self.close_position(mint, "Daily Loss Cap", now))
        return [e for e in events if e]

    def close_all(self, reason: str) -> List[Dict[str, Any]]:
        out = []
        for mint in list(self.positions.keys()):
            t = self.close_position(mint, reason)
            if t:
                out.append(t)
        return out

    # ------------------------------------------------------------- report
    def export_state(self) -> Dict[str, Any]:
        return {
            "running": self.running,
            "cash": self.cash,
            "start_balance": self.start_balance,
            "day_start_equity": self.day_start_equity,
            "day_key": self.day_key,
            "positions": self.positions,
            "closed": self.closed[-200:],
            "equity_history": self.equity_history[-600:],
            "halted_reason": self.halted_reason,
            "started_at": self.started_at,
            "traded_mints": sorted(self.traded_mints),
        }

    def import_state(self, data: Optional[Dict[str, Any]]) -> None:
        if not isinstance(data, dict):
            return
        self.running = bool(data.get("running", True))
        self.cash = float(data.get("cash") or self.s.starting_balance_usd)
        self.start_balance = float(data.get("start_balance") or self.s.starting_balance_usd)
        self.day_start_equity = float(data.get("day_start_equity") or self.cash)
        self.day_key = str(data.get("day_key") or self.day_key)
        positions = data.get("positions") or {}
        self.positions = positions if isinstance(positions, dict) else {}
        closed = data.get("closed") or []
        self.closed = closed if isinstance(closed, list) else []
        hist = data.get("equity_history") or []
        self.equity_history = hist if isinstance(hist, list) and hist else self.equity_history
        self.halted_reason = str(data.get("halted_reason") or "")
        self.started_at = float(data.get("started_at") or time.time())
        self.traded_mints = set(data.get("traded_mints") or [])

    def snapshot(self) -> Dict[str, Any]:
        now = time.time()
        eq = self.equity()
        wins = sum(1 for t in self.closed if t["pnl_usd"] > 0)
        n = len(self.closed)
        positions = []
        for p in self.positions.values():
            exit_price = p["last_price"] * (1.0 - self._cost())
            value = p["qty"] * exit_price * p.get("sol_usd_now", p["sol_usd_entry"])
            positions.append({
                "mint": p["mint"],
                "symbol": p["symbol"],
                "score": p["score"],
                "size_usd": p["size_usd"],
                "value_usd": round(value, 4),
                "pnl_usd": round(value - p["size_usd"], 4),
                "pnl_pct": round((exit_price / p["entry_price"] - 1.0) * 100.0, 2),
                "peak_pct": round((p["peak_price"] / p["entry_price_raw"] - 1.0) * 100.0, 2),
                "trail_armed": p["trail_armed"],
                "age_sec": round(now - p["opened_at"], 0),
                "feed": p["feed"],
            })
        peak = max([h["equity"] for h in self.equity_history] + [eq])
        return {
            "mode": "PAPER TRADING / SIM",
            "running": self.running,
            "halted_reason": self.halted_reason,
            "starting_balance_usd": round(self.start_balance, 2),
            "cash_usd": round(self.cash, 4),
            "equity_usd": round(eq, 4),
            "total_pnl_usd": round(eq - self.start_balance, 4),
            "total_pnl_pct": round((eq / self.start_balance - 1.0) * 100.0, 2) if self.start_balance else 0.0,
            "win_rate": round(wins / n * 100.0, 1) if n else 0.0,
            "wins": wins,
            "losses": n - wins,
            "closed_count": n,
            "active_positions": len(self.positions),
            "max_drawdown_pct": round((peak - eq) / peak * 100.0, 2) if peak else 0.0,
            "day_pnl_pct": round((eq / self.day_start_equity - 1.0) * 100.0, 2) if self.day_start_equity else 0.0,
            "positions": positions,
            "closed": list(reversed(self.closed[-60:])),
            "equity_history": self.equity_history[-600:],
            "settings": self.s.to_dict(),
            "uptime_sec": round(now - self.started_at, 0),
        }
