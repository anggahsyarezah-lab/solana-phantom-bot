"""VPS SIM lock, FX split, and open-position price watch."""
from __future__ import annotations

import os
import time
import unittest
from unittest import mock

from auto_trader import AutoTrader, sim_start_sol
from vps_lock import vps_sim_locked


class VpsPackageTest(unittest.TestCase):
    def test_lock_file_and_env(self) -> None:
        with mock.patch.dict(os.environ, {"APEX_VPS_SIM_ONLY": "1"}, clear=False):
            self.assertTrue(vps_sim_locked())

    def test_locked_engine_ignores_burner_key(self) -> None:
        with mock.patch.dict(os.environ, {"APEX_VPS_SIM_ONLY": "1", "BOT_BURNER_PRIVATE_KEY": "1" * 64}, clear=False):
            from auto_trader import load_burner_keypair, secrets_ready
            self.assertIsNone(load_burner_keypair())
            self.assertFalse(secrets_ready())
            bot = AutoTrader()
            with self.assertRaises(ValueError):
                bot.switch_mode("live")

    def test_fx_split_separates_trading_and_sol_move(self) -> None:
        bot = AutoTrader()
        start = sim_start_sol(100.0, 16000.0)
        bot.sim_balance = start
        self.assertTrue(bot.lock_sim_fx(100.0, 16000.0))
        # Same SOL equity, SOL/IDR up 10% -> FX only.
        split = bot.sim_pnl_split(start, 110.0, 16000.0)
        self.assertAlmostEqual(split["trading_pnl_idr"], 0.0, delta=2.0)
        self.assertGreater(split["fx_pnl_idr"], 1_000_000)
        # Trading loss of 1 SOL at the starting rate, FX unchanged.
        split2 = bot.sim_pnl_split(start - 1.0, 100.0, 16000.0)
        self.assertAlmostEqual(split2["trading_pnl_idr"], -1_600_000.0, delta=2.0)
        self.assertAlmostEqual(split2["fx_pnl_idr"], 0.0, delta=2.0)

    def test_open_auto_position_is_watched_and_marked(self) -> None:
        import server
        mint = "So11111111111111111111111111111111111111112"
        server.auto.positions[mint] = {
            "mint": mint, "symbol": "HOLD", "entry_price": 1.0, "live_price": 1.0,
            "peak_price": 1.0, "pnl_pct": 0.0, "peak_pnl_pct": 0.0, "opened_at": time.time(),
            "entry_sol": 0.1, "price_updates": 0,
        }
        try:
            self.assertIn(mint, server.bot.held_mints())
            server.bot.handle_price(mint, 1.25)
            pos = server.auto.positions[mint]
            self.assertAlmostEqual(float(pos["live_price"]), 1.25)
            self.assertGreaterEqual(int(pos.get("price_updates") or 0), 1)
        finally:
            server.auto.positions.pop(mint, None)


if __name__ == "__main__":
    unittest.main()
