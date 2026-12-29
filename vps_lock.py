"""Hard lock for the Windows VPS package.

When locked, LIVE trading, burner keys, and withdrawals stay disabled even if
environment variables are present. The lock is a file shipped in the package
plus an environment flag set by the Windows launcher.
"""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LOCK_FILE = ROOT / "VPS_SIM_ONLY"


def vps_sim_locked() -> bool:
    flag = os.environ.get("APEX_VPS_SIM_ONLY", "").strip().lower()
    if flag in ("1", "true", "yes"):
        return True
    return LOCK_FILE.exists()
