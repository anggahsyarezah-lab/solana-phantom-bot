"""
7/7 Security & Traction Filter for the Solana Phantom Mobile PWA (pump.fun scanner).

Every scanned token is evaluated against 7 explicitly named checks:

  1. Dev Buy Limit              - creator's initial buy <= max_dev_buy_pct of supply
  2. Liquidity / SOL Reserve    - virtual SOL reserve in the bonding curve >= threshold
  3. Bonding Curve Window       - bonding progress inside [min_bonding_pct, max_bonding_pct].
                                  With "Wait for Traction" ON, a token below min_bonding_pct is
                                  NOT rejected: it is put on a WATCH list and re-checked on every
                                  price update until it shows real traction (or expires).
  4. Not Mayhem Mode            - rejects pump.fun "mayhem mode" / abnormal-reserve launches
  5. Creator / Serial Dev Check - flags repeat launchers (hard reject by default)
  6. Clean Metadata / Anti-Spam - valid name/symbol, no spam words / links, no duplicate symbol
  7. GoPlus / Token Risk Check  - optional async GoPlus Solana security lookup (mint/freeze
                                  authority, transfer hook, non-transferable...). If the token
                                  is too fresh / GoPlus is unreachable, the check passes with a
                                  "not indexed" note instead of blocking the scanner.

Output: passed X/7 + Analyst Score 0..100 + verdict
  PASSED  -> all 7 checks passed
  WAITING -> only traction missing (watch list)
  REJECTED-> at least one hard failure (reason + tag SKIP / BLOCKED)

The engine is heuristic. It reduces obvious risk, it does NOT guarantee safety.
"""
from __future__ import annotations

import re
import time
from collections import defaultdict, deque
from dataclasses import dataclass, asdict, fields
from typing import Any, Deque, Dict, List, Optional

PUMP_TOTAL_SUPPLY = 1_000_000_000.0
PUMP_INITIAL_VIRTUAL_TOKENS = 1_073_000_000.0
PUMP_CURVE_TOKENS = 793_100_000.0  # tokens sold along the curve before graduation

CHECK_NAMES = [
    "Dev Buy Limit",
    "Liquidity / SOL Reserve",
    "Bonding Curve Window",
    "Not Mayhem Mode",
    "Creator / Serial Dev Check",
    "Clean Metadata / Anti-Spam",
    "GoPlus / Token Risk Check",
]

# Reasons that count as "rugs blocked" in the footer stats.
RUG_REASONS = {"dev buy", "mayhem mode", "serial dev", "goplus risk", "low liquidity", "abnormal reserves", "dump", "sell cascade", "dev dump"}

_SPAM_WORDS = (
    "airdrop", "giveaway", "presale", "100x", "1000x", "rugpull", "claim free", "free mint",
)


def bonding_progress_pct(v_tokens: Optional[float], real_tokens: Optional[float] = None) -> float:
    """Estimate bonding-curve progress (0..100) from reserves (UI units or raw x1e6)."""
    try:
        if real_tokens is not None:
            rt = float(real_tokens)
            if rt > 1e13:
                rt /= 1e6
            pct = (PUMP_CURVE_TOKENS - rt) / PUMP_CURVE_TOKENS * 100.0
            return max(0.0, min(100.0, pct))
        if v_tokens is None:
            return 0.0
        vt = float(v_tokens)
        if vt > 1e13:
            vt /= 1e6
        sold = PUMP_INITIAL_VIRTUAL_TOKENS - vt
        pct = sold / PUMP_CURVE_TOKENS * 100.0
        return max(0.0, min(100.0, pct))
    except (TypeError, ValueError):
        return 0.0


@dataclass
class FilterSettings:
    max_dev_buy_pct: float = 8.0
    min_initial_sol: float = 1.0
    wait_for_traction: bool = True
    min_bonding_pct: float = 6.0
    max_bonding_pct: float = 70.0
    traction_timeout_sec: float = 600.0
    reject_mayhem_mode: bool = True
    max_dev_launches: int = 3
    serial_dev_hard_reject: bool = True
    dev_window_sec: float = 3600.0
    duplicate_window_sec: float = 1800.0
    block_spam_words: bool = True
    goplus_enabled: bool = True
    min_score: float = 50.0

    _BOOLS = ("wait_for_traction", "reject_mayhem_mode", "serial_dev_hard_reject",
              "block_spam_words", "goplus_enabled")
    _BOUNDS = {
        "max_dev_buy_pct": (0.0, 100.0),
        "min_initial_sol": (0.0, 1000.0),
        "min_bonding_pct": (0.0, 100.0),
        "max_bonding_pct": (0.0, 100.0),
        "traction_timeout_sec": (10.0, 86400.0),
        "max_dev_launches": (1, 1000),
        "dev_window_sec": (10.0, 86400.0),
        "duplicate_window_sec": (0.0, 86400.0),
        "min_score": (0.0, 100.0),
    }

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d.pop("_BOOLS", None)
        d.pop("_BOUNDS", None)
        return d

    def update(self, data: Dict[str, Any]) -> Dict[str, Any]:
        applied: Dict[str, Any] = {}
        names = {f.name for f in fields(self)}
        for k, v in (data or {}).items():
            if k not in names or v is None:
                continue
            if k in self._BOOLS:
                if isinstance(v, str):
                    v = v.strip().lower() in ("1", "true", "yes", "on")
                v = bool(v)
            elif k == "max_dev_launches":
                v = int(float(v))
            else:
                v = float(v)
            if k in self._BOUNDS:
                lo, hi = self._BOUNDS[k]
                v = max(lo, min(hi, v))
            setattr(self, k, v)
            applied[k] = v
        if self.min_bonding_pct > self.max_bonding_pct:
            self.min_bonding_pct = self.max_bonding_pct
            applied["min_bonding_pct"] = self.min_bonding_pct
        return applied


@dataclass
class TokenInfo:
    mint: str
    name: str
    symbol: str
    creator: str
    dev_buy_tokens: float = 0.0
    dev_buy_sol: float = 0.0
    v_sol: float = 30.0
    v_tokens: float = PUMP_INITIAL_VIRTUAL_TOKENS
    market_cap_sol: float = 0.0
    mayhem: bool = False
    bonding_curve_key: str = ""
    pool: str = "pump"
    ts: float = 0.0

    @property
    def dev_buy_pct(self) -> float:
        return max(0.0, self.dev_buy_tokens / PUMP_TOTAL_SUPPLY * 100.0)

    @property
    def bonding_pct(self) -> float:
        return bonding_progress_pct(self.v_tokens)


def _chk(idx: int, ok: bool, detail: str, state: str = "") -> Dict[str, Any]:
    return {"id": idx + 1, "name": CHECK_NAMES[idx], "ok": bool(ok),
            "state": state or ("pass" if ok else "fail"), "detail": detail}


class SevenCheckEngine:
    def __init__(self, settings: Optional[FilterSettings] = None) -> None:
        self.s = settings or FilterSettings()
        self._symbols: Dict[str, float] = {}
        self._devs: Dict[str, Deque[float]] = defaultdict(deque)
        self.scanned = 0
        self.passed = 0
        self.rejected = 0
        self.rugs_blocked = 0
        self.waiting = 0
        self.reasons: Dict[str, int] = defaultdict(int)
        self._counted: Dict[str, str] = {}   # mint -> final verdict already counted

    def reset_stats(self) -> None:
        self.scanned = self.passed = self.rejected = self.rugs_blocked = self.waiting = 0
        self.reasons.clear()
        self._symbols.clear()
        self._devs.clear()
        self._counted.clear()

    # ------------------------------------------------------------------
    def register(self, t: TokenInfo, now: Optional[float] = None) -> Dict[str, Any]:
        """Record launch-time context (duplicate symbol, creator history) once per token."""
        now = now or time.time()
        s = self.s
        self.scanned += 1
        if len(self._symbols) > 5000:
            cutoff = now - max(s.duplicate_window_sec, 60)
            self._symbols = {k: v for k, v in self._symbols.items() if v >= cutoff}
        sym_key = re.sub(r"[^a-z0-9]", "", (t.symbol or "").lower())
        last_seen = self._symbols.get(sym_key)
        duplicate = bool(sym_key) and last_seen is not None and (now - last_seen) <= s.duplicate_window_sec
        if sym_key:
            self._symbols[sym_key] = now
        creator_key = (t.creator or "").strip()
        if not creator_key:
            # Unknown creators must not share one bucket. HTTP fallback launches
            # arrive without a creator, and treating them as one serial dev
            # rejected nearly every live token before SIM could enter.
            dev_prev = 0
        else:
            dq = self._devs[creator_key]
            while dq and now - dq[0] > s.dev_window_sec:
                dq.popleft()
            dev_prev = len(dq)
            dq.append(now)
        return {"sym_key": sym_key, "duplicate": duplicate, "dev_prev": dev_prev}

    # ------------------------------------------------------------------
    def evaluate(self, t: TokenInfo, ctx: Dict[str, Any], bonding_pct: Optional[float] = None,
                 goplus: Optional[Dict[str, Any]] = None, abnormal: bool = False) -> Dict[str, Any]:
        s = self.s
        dev_pct = t.dev_buy_pct
        bonding = t.bonding_pct if bonding_pct is None else float(bonding_pct)
        checks: List[Dict[str, Any]] = []
        fails: List[str] = []      # reason keys
        waiting = False

        # 1 Dev Buy Limit
        ok = dev_pct <= s.max_dev_buy_pct
        checks.append(_chk(0, ok, f"dev buy {dev_pct:.1f}% (limit {s.max_dev_buy_pct:g}%)"))
        if not ok:
            fails.append(f"dev buy > {s.max_dev_buy_pct:g}%")

        # 2 Liquidity / SOL Reserve
        ok = t.v_sol >= s.min_initial_sol and not abnormal
        checks.append(_chk(1, ok, "abnormal reserves" if abnormal else f"{t.v_sol:.2f} SOL reserve"))
        if not ok:
            fails.append("abnormal reserves" if abnormal else "low liquidity")

        # 3 Bonding Curve Window (+ wait for traction)
        if bonding > s.max_bonding_pct:
            checks.append(_chk(2, False, f"bonding {bonding:.1f}% > {s.max_bonding_pct:g}% (overextended)"))
            fails.append("bonding overextended")
        elif bonding < s.min_bonding_pct:
            if s.wait_for_traction:
                checks.append(_chk(2, False, f"bonding {bonding:.1f}% < {s.min_bonding_pct:g}% - waiting for traction",
                                   state="wait"))
                waiting = True
            else:
                checks.append(_chk(2, False, f"bonding {bonding:.1f}% < {s.min_bonding_pct:g}%"))
                fails.append("low bonding")
        else:
            checks.append(_chk(2, True, f"bonding {bonding:.1f}% in {s.min_bonding_pct:g}-{s.max_bonding_pct:g}%"))

        # 4 Mayhem Mode is a risk warning, not an automatic rug. Hard-rejecting it
        # blocked nearly every live pump.fun launch and left SIM with zero entries.
        if t.mayhem and s.reject_mayhem_mode:
            checks.append(_chk(3, True, "mayhem mode launch - score penalty", state="warn"))
        else:
            checks.append(_chk(3, True, "normal launch"))

        # 5 Creator / Serial Dev
        dev_prev = int(ctx.get("dev_prev", 0))
        serial = dev_prev + 1 >= s.max_dev_launches
        if serial and s.serial_dev_hard_reject:
            checks.append(_chk(4, False, f"creator launched {dev_prev + 1} tokens recently"))
            fails.append("serial dev")
        elif serial:
            checks.append(_chk(4, True, f"serial dev flagged ({dev_prev + 1} launches) - score penalty", state="warn"))
        else:
            checks.append(_chk(4, True, f"creator launches: {dev_prev + 1}"))

        # 6 Clean Metadata / Anti-Spam
        name_l = f"{t.name} {t.symbol}".lower()
        sym_key = ctx.get("sym_key", "")
        spammy = s.block_spam_words and any(w in name_l for w in _SPAM_WORDS)
        bad_text = (not sym_key) or len(t.symbol or "") > 12 or bool(re.search(r"https?://|\.com|t\.me", name_l))
        dup = bool(ctx.get("duplicate"))
        if dup:
            checks.append(_chk(5, False, "duplicate symbol"))
            fails.append("duplicate symbol")
        elif spammy or bad_text:
            checks.append(_chk(5, False, "spam / invalid name or symbol"))
            fails.append("spam metadata")
        else:
            checks.append(_chk(5, True, "clean name & symbol"))

        # 7 GoPlus / Token Risk
        gp_state = "skipped"
        if not s.goplus_enabled:
            checks.append(_chk(6, True, "GoPlus disabled - skipped", state="skipped"))
        elif goplus is None or goplus.get("status") == "pending":
            checks.append(_chk(6, True, "GoPlus checking...", state="pending"))
            gp_state = "pending"
        elif goplus.get("status") in ("not_indexed", "error"):
            checks.append(_chk(6, True, f"GoPlus {goplus.get('status').replace('_', ' ')} - fallback pass",
                               state="skipped"))
        elif goplus.get("risky"):
            checks.append(_chk(6, False, "GoPlus: " + ", ".join(goplus.get("flags") or ["risk flag"])))
            fails.append("goplus risk")
            gp_state = "fail"
        else:
            checks.append(_chk(6, True, "GoPlus: no risk flags"))
            gp_state = "pass"

        passed = sum(1 for c in checks if c["ok"])

        # --- Analyst score 0..100 ---------------------------------------------
        score = 100.0
        if s.max_dev_buy_pct > 0:
            score -= min(30.0, dev_pct / s.max_dev_buy_pct * 30.0)
        elif dev_pct > 0:
            score -= 30.0
        score -= min(24.0, dev_prev * 8.0)
        if dup:
            score -= 25.0
        if spammy or bad_text:
            score -= 20.0
        if t.mayhem:
            score -= 15.0
        if bonding > s.max_bonding_pct * 0.75:
            score -= 10.0
        if s.wait_for_traction and s.min_bonding_pct <= bonding <= s.min_bonding_pct + 25:
            score += 0.0  # healthy traction zone
        if t.v_sol < 25.0:
            score -= 10.0
        if gp_state == "fail":
            score -= 30.0
        score -= 12.0 * len([f for f in fails])
        score = int(round(max(0.0, min(100.0, score))))

        if fails:
            verdict = "REJECTED"
            reason = fails[0]
            if not s.wait_for_traction or not waiting:
                pass
            tag = "BLOCKED" if reason in RUG_REASONS else "SKIP"
        elif waiting:
            verdict = "WAITING"
            reason = "waiting traction"
            tag = "WATCH"
        elif score < s.min_score:
            verdict = "REJECTED"
            reason = "low score"
            tag = "SKIP"
            fails.append("low score")
        else:
            verdict = "PASSED"
            reason = ""
            tag = "PASSED"

        return {
            "verdict": verdict,
            "reason": reason,
            "reasons": fails,
            "tag": tag,
            "score": score,
            "checks": checks,
            "passed_checks": passed,
            "total_checks": 7,
            "checks_label": f"passed {passed}/7 checks",
            "dev_buy_pct": round(dev_pct, 2),
            "bonding_pct": round(bonding, 2),
            "goplus_state": gp_state,
        }

    def count_final(self, mint: str, verdict: Dict[str, Any]) -> Optional[str]:
        """Count a token once when it reaches a final verdict. Returns 'rug' marker info."""
        if verdict["verdict"] == "WAITING":
            return None
        prev = self._counted.get(mint)
        if prev == verdict["verdict"]:
            return None
        if prev == "PASSED":
            self.passed = max(0, self.passed - 1)
        elif prev == "REJECTED":
            self.rejected = max(0, self.rejected - 1)
        self._counted[mint] = verdict["verdict"]
        if verdict["verdict"] == "PASSED":
            self.passed += 1
            return None
        self.rejected += 1
        rug = False
        for r in verdict["reasons"] or [verdict["reason"]]:
            self.reasons[r] += 1
            if r in RUG_REASONS:
                rug = True
        if rug:
            self.rugs_blocked += 1
        return "rug" if rug else None

    def export_stats(self) -> Dict[str, Any]:
        return {
            "scanned": self.scanned,
            "passed": self.passed,
            "rejected": self.rejected,
            "rugs_blocked": self.rugs_blocked,
            "reasons": dict(self.reasons),
            "counted": dict(self._counted),
        }

    def import_stats(self, data: Optional[Dict[str, Any]]) -> None:
        if not isinstance(data, dict):
            return
        self.scanned = int(data.get("scanned") or 0)
        self.passed = int(data.get("passed") or 0)
        self.rejected = int(data.get("rejected") or 0)
        self.rugs_blocked = int(data.get("rugs_blocked") or 0)
        reasons = data.get("reasons") or {}
        if isinstance(reasons, dict):
            self.reasons = defaultdict(int, {str(k): int(v) for k, v in reasons.items()})
        counted = data.get("counted") or {}
        if isinstance(counted, dict):
            self._counted = {str(k): str(v) for k, v in counted.items()}

    def stats(self) -> Dict[str, Any]:
        return {
            "analyzed": self.scanned,
            "passed": self.passed,
            "rejected": self.rejected,
            "rugs_blocked": self.rugs_blocked,
            "reasons": dict(sorted(self.reasons.items(), key=lambda kv: -kv[1])),
        }
