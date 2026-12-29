"""Live Phantom portfolio, pricing, simulation and anti-rug helpers.

All functions are read-only against public Solana RPC / DexScreener / Jupiter.
Nothing here signs, stores keys, or broadcasts transactions.
"""
from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
SOL_MINT = "So11111111111111111111111111111111111111112"
LAMPORTS = 1_000_000_000.0

DEFAULT_LIVE_SETTINGS = {
    "tp_pct": 50.0,
    "sl_pct": 25.0,
    "sound_alert": False,
    "slippage_pct": 15.0,
    "priority_fee_sol": 0.0001,
    "max_sol_per_trade": 0.05,
    "daily_loss_limit_sol": 0.20,
}

_PRICE_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_HOLDER_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
PRICE_TTL = 12.0
HOLDER_TTL = 45.0


def utc_day(now: Optional[float] = None) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(now or time.time()))


def clamp_live_settings(data: Dict[str, Any], current: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    out = dict(current or DEFAULT_LIVE_SETTINGS)
    bounds = {
        "tp_pct": (1.0, 1000.0),
        "sl_pct": (1.0, 99.0),
        "slippage_pct": (0.1, 90.0),
        "priority_fee_sol": (0.0, 0.05),
        "max_sol_per_trade": (0.001, 5.0),
        "daily_loss_limit_sol": (0.001, 50.0),
    }
    for key, (lo, hi) in bounds.items():
        if key in data and data[key] is not None:
            out[key] = max(lo, min(hi, float(data[key])))
    if "sound_alert" in data and data["sound_alert"] is not None:
        v = data["sound_alert"]
        if isinstance(v, str):
            v = v.strip().lower() in ("1", "true", "yes", "on")
        out["sound_alert"] = bool(v)
    return out


def _http_json(url: str, payload: Optional[Any] = None, timeout: float = 8.0) -> Any:
    data = None
    hdrs = {"User-Agent": "ApexPump-PWA/1.1", "Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode()
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def parse_token_accounts(result: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for acc in (result or {}).get("value") or []:
        try:
            info = acc["account"]["data"]["parsed"]["info"]
            ta = info["tokenAmount"]
            raw = int(ta.get("amount") or 0)
            ui = float(ta.get("uiAmount") or 0)
            if raw <= 0 and ui <= 0:
                continue
            out.append({
                "mint": str(info.get("mint") or ""),
                "amount": ui,
                "raw": str(raw),
                "decimals": int(ta.get("decimals") or 0),
            })
        except (KeyError, TypeError, ValueError):
            continue
    return out


def dexscreener_price(mint: str) -> Optional[Dict[str, Any]]:
    try:
        d = _http_json(f"https://api.dexscreener.com/latest/dex/tokens/{urllib.parse.quote(mint)}", timeout=6.0)
    except Exception:
        return None
    pairs = d.get("pairs") if isinstance(d, dict) else None
    if not pairs:
        return None
    best = None
    best_liq = -1.0
    for p in pairs:
        if not isinstance(p, dict):
            continue
        try:
            liq = float(((p.get("liquidity") or {}).get("usd")) or 0)
        except (TypeError, ValueError):
            liq = 0.0
        if liq >= best_liq:
            best_liq = liq
            best = p
    if not best:
        return None
    try:
        price_usd = float(best.get("priceUsd") or 0)
    except (TypeError, ValueError):
        price_usd = 0.0
    price_native = None
    try:
        if best.get("priceNative") is not None:
            price_native = float(best.get("priceNative"))
    except (TypeError, ValueError):
        price_native = None
    base = best.get("baseToken") or {}
    dex = str(best.get("dexId") or "")
    migrated = dex.lower() not in ("", "pumpfun", "pump.fun", "pump")
    return {
        "symbol": str(base.get("symbol") or ""),
        "name": str(base.get("name") or ""),
        "price_usd": price_usd,
        "price_sol": price_native,
        "dex": dex,
        "migrated": migrated,
        "source": "dexscreener",
    }


def jupiter_price(mint: str, sol_usd: float) -> Optional[Dict[str, Any]]:
    urls = (
        f"https://lite-api.jup.ag/price/v2?ids={urllib.parse.quote(mint)}",
        f"https://api.jup.ag/price/v2?ids={urllib.parse.quote(mint)}",
    )
    for url in urls:
        try:
            d = _http_json(url, timeout=6.0)
            info = ((d or {}).get("data") or {}).get(mint) or {}
            px = float(info.get("price") or 0)
            if px > 0:
                return {
                    "symbol": "",
                    "name": "",
                    "price_usd": px,
                    "price_sol": (px / sol_usd) if sol_usd else None,
                    "dex": "",
                    "migrated": False,
                    "source": "jupiter",
                }
        except Exception:
            continue
    return None


def lookup_price(mint: str, sol_usd: float, local: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    now = time.time()
    cached = _PRICE_CACHE.get(mint)
    if cached and now - cached[0] < PRICE_TTL:
        return dict(cached[1])
    info = dexscreener_price(mint) or jupiter_price(mint, sol_usd)
    if not info and local:
        price_sol = float(local.get("price_sol") or 0)
        info = {
            "symbol": str((local.get("row") or {}).get("symbol") or local.get("symbol") or ""),
            "name": str((local.get("row") or {}).get("name") or local.get("name") or ""),
            "price_usd": price_sol * sol_usd if price_sol else 0.0,
            "price_sol": price_sol or None,
            "dex": "pumpfun" if not local.get("complete") else "migrated",
            "migrated": bool(local.get("complete")),
            "source": "local",
        }
    if not info:
        info = {
            "symbol": "", "name": "", "price_usd": 0.0, "price_sol": None,
            "dex": "", "migrated": False, "source": "unavailable",
        }
    if info.get("price_sol") in (None, 0) and info.get("price_usd") and sol_usd:
        info["price_sol"] = float(info["price_usd"]) / sol_usd
    _PRICE_CACHE[mint] = (now, dict(info))
    if len(_PRICE_CACHE) > 2000:
        cutoff = now - 120
        for k, (ts, _) in list(_PRICE_CACHE.items()):
            if ts < cutoff:
                _PRICE_CACHE.pop(k, None)
    return info


def owner_token_accounts(rpc: Callable[..., Any], owner: str, mint: str) -> List[str]:
    """Token-account addresses owned by a wallet or PDA. Largest-account rows use these, not the owner."""
    if not owner or not mint:
        return []
    try:
        res = rpc("getTokenAccountsByOwner", [owner, {"mint": mint}, {"encoding": "jsonParsed", "commitment": "confirmed"}])
    except Exception:
        return []
    out = []
    for item in (res or {}).get("value") or []:
        pubkey = str(item.get("pubkey") or "")
        if pubkey:
            out.append(pubkey)
    return out


def holder_concentration(rpc: Callable[..., Any], mint: str, exclude: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    now = time.time()
    cached = _HOLDER_CACHE.get(mint)
    if cached and now - cached[0] < HOLDER_TTL:
        return dict(cached[1])
    exclude_set = {x for x in (exclude or []) if x}
    try:
        largest = rpc("getTokenLargestAccounts", [mint, {"commitment": "confirmed"}])
        supply = rpc("getTokenSupply", [mint, {"commitment": "confirmed"}])
        total = float(((supply or {}).get("value") or {}).get("uiAmount") or 0)
        rows = []
        for item in (largest or {}).get("value") or []:
            addr = str(item.get("address") or "")
            amt = float(item.get("uiAmount") or 0)
            if addr in exclude_set:
                continue
            rows.append((addr, amt))
        rows.sort(key=lambda x: -x[1])
        top = rows[:10]
        top_amt = sum(a for _, a in top)
        pct = (top_amt / total * 100.0) if total > 0 else 0.0
        out = {
            "status": "ok",
            "top10_pct": round(pct, 2),
            "top10_warning": pct >= 45.0,
            "excluded": sorted(exclude_set),
        }
    except Exception as e:
        out = {"status": "error", "top10_pct": None, "top10_warning": False, "error": type(e).__name__}
    _HOLDER_CACHE[mint] = (now, dict(out))
    return out


def sniper_heuristic(dev_buy_pct: float, bonding_pct: float, age_sec: float, top10_pct: Optional[float]) -> Dict[str, Any]:
    reasons = []
    if dev_buy_pct >= 6.0 and age_sec <= 90:
        reasons.append("large early dev buy")
    if bonding_pct >= 25.0 and age_sec <= 45:
        reasons.append("bonding jumped in first seconds")
    if top10_pct is not None and top10_pct >= 55.0 and age_sec <= 180:
        reasons.append("top holders concentrated early")
    return {"sniper_risk": bool(reasons), "sniper_reasons": reasons}


def dex_badge(complete: bool, price_info: Optional[Dict[str, Any]] = None) -> str:
    if price_info and price_info.get("migrated"):
        dex = str(price_info.get("dex") or "").lower()
        if "raydium" in dex:
            return "Raydium"
        if "pump" in dex:
            return "PumpSwap"
        return "Migrated"
    if complete:
        return "Migrated"
    return "Bonding Curve"
