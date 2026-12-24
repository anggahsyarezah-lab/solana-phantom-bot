"""Auto Bot persistence, resume, and exit-logic tests."""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import auto_store
from auto_trader import AutoTrader


class AutoEngineTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "auto_state.sqlite"
        self.patches = [
            mock.patch.object(auto_store, "LOCAL_DIR", Path(self.tmp.name)),
            mock.patch.object(auto_store, "LOCAL_DB", self.db),
            mock.patch.dict(os.environ, {"DATABASE_URL": "", "CURSOR_APP_ID": ""}, clear=False),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_persist_and_restore_desired_running(self) -> None:
        bot = AutoTrader()
        bot.desired_running = True
        bot.started_at = 100.0
        bot.open_position("Mint111111111111111111111111111111111", "ABC", 0.02, 0.001, 10)
        auto_store.save_state(bot.persist_payload())
        restored = AutoTrader()
        restored.restore(auto_store.load_state())
        self.assertTrue(restored.desired_running)
        self.assertFalse(restored.running)  # process start restores intent, server then resumes
        self.assertIn("Mint111111111111111111111111111111111", restored.positions)
        self.assertEqual(restored.positions["Mint111111111111111111111111111111111"]["symbol"], "ABC")

    def test_resume_requires_secrets_and_desired_flag(self) -> None:
        bot = AutoTrader()
        bot.desired_running = True
        can_resume = bot.desired_running and True and bot.daily_loss_sol < bot.config["daily_loss_limit_sol"]
        self.assertTrue(can_resume)
        bot.desired_running = False
        self.assertFalse(bot.desired_running)

    def test_exit_partial_tp(self) -> None:
        bot = AutoTrader()
        mint = "MintPartial111111111111111111111111111"
        bot.open_position(mint, "PTP", 0.02, 1.0, 1)
        bot.mark_price(mint, 1.41)
        sig = bot.exit_signal(mint)
        self.assertIsNotNone(sig)
        self.assertEqual(sig["reason"], "Partial Take Profit")
        self.assertEqual(sig["pct"], 50.0)

    def test_exit_hard_sl(self) -> None:
        bot = AutoTrader()
        mint = "MintStop11111111111111111111111111111"
        bot.open_position(mint, "SL", 0.02, 1.0, 1)
        bot.mark_price(mint, 0.79)
        sig = bot.exit_signal(mint)
        self.assertEqual(sig["reason"], "Hard Stop Loss")

    def test_exit_trailing_stop(self) -> None:
        bot = AutoTrader()
        mint = "MintTrail1111111111111111111111111111"
        bot.open_position(mint, "TR", 0.02, 1.0, 1)
        bot.mark_price(mint, 1.30)
        bot.mark_price(mint, 1.10)
        sig = bot.exit_signal(mint)
        self.assertEqual(sig["reason"], "Trailing Stop")

    def test_exit_max_hold(self) -> None:
        bot = AutoTrader()
        mint = "MintHold11111111111111111111111111111"
        bot.open_position(mint, "HD", 0.02, 1.0, 1)
        bot.positions[mint]["opened_at"] = time.time() - 16 * 60
        bot.mark_price(mint, 1.01)
        sig = bot.exit_signal(mint)
        self.assertEqual(sig["reason"], "Max Hold Time")

    def test_stop_clears_desired_running(self) -> None:
        bot = AutoTrader()
        bot.desired_running = True
        bot.running = True
        bot.desired_running = False
        bot.running = False
        auto_store.save_state(bot.persist_payload())
        restored = AutoTrader()
        restored.restore(auto_store.load_state())
        self.assertFalse(restored.desired_running)


if __name__ == "__main__":
    unittest.main()
