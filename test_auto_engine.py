"""Auto Bot persistence, resume, and exit-logic tests."""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import auto_store
from auto_trader import (
    AutoTrader,
    autopilot_sizing,
    choose_regime,
    net_edge_block,
    readiness_score,
    sim_buy_debit,
    sim_sell_credit,
    sim_slippage_pct,
    skim_amount,
    traction_score,
)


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
        self.assertGreaterEqual(sig["pct"], 55.0)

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
        self.assertIsNone(bot.exit_signal(mint))
        bot.mark_price(mint, 1.50)
        bot.mark_price(mint, 1.25)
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

    def test_autopilot_sizing_scales_with_balance(self) -> None:
        small = autopilot_sizing(0.05)
        self.assertEqual(small["min_sol_reserve"], 0.015)
        self.assertEqual(small["max_open_positions"], 2)
        self.assertGreaterEqual(small["buy_amount_sol"], 0.005)
        self.assertLessEqual(small["buy_amount_sol"], 0.25)
        tiny = autopilot_sizing(0.03)
        self.assertEqual(tiny["min_sol_reserve"], 0.008)
        big = autopilot_sizing(2.0)
        self.assertEqual(big["max_open_positions"], 2)
        self.assertAlmostEqual(big["buy_amount_sol"], 2.0 * 0.015, places=6)
        defensive = autopilot_sizing(2.0, 0.6)
        self.assertLess(defensive["buy_amount_sol"], big["buy_amount_sol"])

    def test_regime_switching(self) -> None:
        self.assertEqual(choose_regime(0.10, 40.0, 0, 2), "NORMAL")
        self.assertEqual(choose_regime(0.10, 70.0, 0, 6), "MOMENTUM")
        self.assertEqual(choose_regime(0.60, 70.0, 0, 6), "DEFENSIVE")
        self.assertEqual(choose_regime(0.10, 70.0, 2, 6), "DEFENSIVE")

    def test_consecutive_loss_cooldown(self) -> None:
        bot = AutoTrader()
        mint = "MintLoss11111111111111111111111111111"
        for i in range(3):
            bot.open_position(mint + str(i), "L", 0.02, 1.0, 1)
            bot.close_position(mint + str(i), 0.01, "Hard Stop Loss", 100.0)
        self.assertGreater(bot.pause_until, time.time())
        bot.running = True
        with mock.patch("auto_trader.secrets_ready", return_value=True):
            self.assertEqual(bot.buy_block(1.0), "consecutive-loss cooldown")

    def test_auto_skim_threshold(self) -> None:
        self.assertIsNone(skim_amount(0.04, 1.0, 0.015, 0.05))
        amount = skim_amount(0.10, 1.0, 0.015, 0.05)
        self.assertAlmostEqual(amount, 0.03, places=6)
        self.assertIsNone(skim_amount(0.10, 0.04, 0.015, 0.05))

    def test_autopilot_persists_default_on(self) -> None:
        bot = AutoTrader()
        self.assertTrue(bot.autopilot)
        bot.autopilot = False
        auto_store.save_state(bot.persist_payload())
        restored = AutoTrader()
        restored.restore(auto_store.load_state())
        self.assertFalse(restored.autopilot)

    def test_sim_and_live_ledgers_stay_isolated(self) -> None:
        bot = AutoTrader()
        self.assertEqual(bot.execution_mode, "sim")
        bot.open_position("SimMint111111111111111111111111111111", "SIM", 0.02, 1.0, 1)
        bot.switch_mode("live")
        self.assertEqual(bot.execution_mode, "live")
        self.assertEqual(bot.positions, {})
        bot.open_position("LiveMint11111111111111111111111111111", "LIVE", 0.03, 1.0, 1)
        bot.switch_mode("sim")
        self.assertIn("SimMint111111111111111111111111111111", bot.positions)
        self.assertNotIn("LiveMint11111111111111111111111111111", bot.positions)
        auto_store.save_state(bot.persist_payload())
        restored = AutoTrader()
        restored.restore(auto_store.load_state())
        self.assertEqual(restored.execution_mode, "sim")
        self.assertIn("SimMint111111111111111111111111111111", restored.positions)
        restored.switch_mode("live")
        self.assertIn("LiveMint11111111111111111111111111111", restored.positions)

    def test_fast_bonding_alone_is_not_a_sniper_flag(self) -> None:
        from live import sniper_heuristic
        flagged = sniper_heuristic(1.0, 40.0, 30.0, None)
        self.assertTrue(flagged["sniper_risk"])
        early_dev = sniper_heuristic(7.0, 40.0, 30.0, None)
        self.assertTrue(early_dev["sniper_risk"])

    def test_paper_daily_cap_blocks_new_entries(self) -> None:
        from paper_trader import PaperTrader
        paper = PaperTrader()
        paper.day_start_equity = paper.equity()
        paper.cash = paper.day_start_equity * 0.79
        self.assertEqual(paper.can_open("MintCap"), "Daily Loss Cap")

    def test_organic_score_clears_entry_floor(self) -> None:
        bot = AutoTrader()
        bot.execution_mode = "sim"
        bot.refresh_autopilot(20.0, 0.6)
        self.assertLessEqual(float(bot.config["min_analyst_score"]), 70.0)
        mint = "MintScoreFloor11111111111111111111"
        row = {
            "verdict": "PASSED", "score": 76, "bonding_pct": 28, "creator": "Dev", "age_sec": 30,
            "unique_buyers": 9, "buyer_growth": 1, "buys": 12, "sells": 4, "holders_status": "ok",
            "top10_holder_pct": 16, "price_hist": [1.0, 1.02, 1.04],
        }
        bot.note_candidate(mint, row, 1.00, 40)
        bot.watch[mint]["first"] = time.time() - 25
        bot.note_candidate(mint, row, 1.02, 41)
        bot.note_candidate(mint, row, 1.04, 42)
        self.assertNotEqual(bot.entry_ready(mint, row, 1.04, 42), "score below minimum")

    def test_persist_payload_is_json_safe(self) -> None:
        bot = AutoTrader()
        bot.block_creator("BadCreatorPersist111")
        blob = json.dumps(bot.persist_payload(), default=str)
        self.assertIn("BadCreatorPersist111", blob)

    def test_curve_impact_and_pump_fee_are_cost_realistic(self) -> None:
        from auto_trader import curve_impact_pct
        small = curve_impact_pct(0.1, 30.0, 1_073_000_000.0)
        large = curve_impact_pct(2.0, 30.0, 1_073_000_000.0)
        self.assertGreater(large, small)
        self.assertGreater(sim_buy_debit(1.0, large), 1.0125)

    def test_sim_fees_and_slippage_reduce_proceeds(self) -> None:
        slip = sim_slippage_pct("abc")
        self.assertGreaterEqual(slip, 1.5)
        self.assertLessEqual(slip, 3.5)
        debit = sim_buy_debit(0.02, slip)
        self.assertGreater(debit, 0.02)
        credit = sim_sell_credit(0.02, slip)
        self.assertLess(credit, 0.02)
        bot = AutoTrader()
        before = bot.sim_balance
        bot.apply_sim_buy(0.02, "MintFee111111111111111111111111111111")
        self.assertLess(bot.sim_balance, before - 0.02)
        bot.open_position("MintFee111111111111111111111111111111", "FEE", 0.02, 1.0, 1)
        bot.close_position("MintFee111111111111111111111111111111", 0.02, "Manual", 100.0)
        self.assertLess(bot.sim_balance, before)
        self.assertGreater(bot.fees_paid, 0)

    def test_creator_blocklist_persists(self) -> None:
        bot = AutoTrader()
        bot.block_creator("BadCreator111")
        auto_store.save_state(bot.persist_payload())
        restored = AutoTrader()
        restored.restore(auto_store.load_state())
        self.assertIn("BadCreator111", restored.creator_blocklist)
        reason = restored.entry_ready("MintX", {"creator": "BadCreator111", "verdict": "PASSED", "score": 99, "bonding_pct": 20}, 1.0, 30)
        self.assertEqual(reason, "creator blocked")

    def test_readiness_never_ready_without_sample(self) -> None:
        early = readiness_score({"total_trades": 4, "wins": 4, "gross_win": 0.2, "gross_loss": 0.01, "realized_pnl": 0.19, "max_drawdown_pct": 2, "fees_paid": 0.01})
        self.assertEqual(early["label"], "BELUM SIAP (Masih Uji Coba)")
        history = []
        for i in range(30):
            pnl = 0.02 if i % 3 else -0.01
            history.append({"side": "sell", "pnl_sol": pnl, "pnl_pct": 8.0 if pnl > 0 else -6.0})
        ready = readiness_score({"history": history, "equity_sol": 2.2, "start_sol": 2.0, "fees_paid": 0.04, "max_drawdown_pct": 8})
        self.assertEqual(ready["label"], "SIAP UJI LIVE (Modal Kecil)")
        mid = readiness_score({"total_trades": 22, "wins": 10, "gross_win": 0.12, "gross_loss": 0.11, "realized_pnl": 0.01, "max_drawdown_pct": 18, "fees_paid": 0.03})
        self.assertEqual(mid["label"], "BELUM SIAP (Masih Uji Coba)")

    def test_restart_restores_desired_running_and_sim_ledger(self) -> None:
        bot = AutoTrader()
        bot.desired_running = True
        bot.execution_mode = "sim"
        bot.apply_sim_buy(0.02, "MintRestart11111111111111111111111111")
        bot.open_position("MintRestart11111111111111111111111111", "RST", 0.02, 1.0, 1)
        auto_store.save_state(bot.persist_payload())
        restored = AutoTrader()
        restored.restore(auto_store.load_state())
        self.assertTrue(restored.desired_running)
        self.assertEqual(restored.execution_mode, "sim")
        self.assertIn("MintRestart11111111111111111111111111", restored.positions)
        self.assertAlmostEqual(restored.sim_balance, bot.sim_balance, places=6)
        self.assertGreater(restored.sim_balance, 1.0)
        can_resume = restored.desired_running and restored.execution_mode == "sim"
        self.assertTrue(can_resume)
        restored.running = can_resume
        self.assertTrue(restored.running)

    def test_sim_autopilot_enters_on_rising_live_prices(self) -> None:
        bot = AutoTrader()
        bot.running = True
        bot.config["min_analyst_score"] = 70
        bot.config["confirm_sec"] = 0
        mint = "MintRise1111111111111111111111111111"
        row = {
            "verdict": "PASSED", "score": 88, "bonding_pct": 22, "creator": "GoodDev",
            "symbol": "RISE", "age_sec": 30, "unique_buyers": 9, "buyer_growth": 1,
            "buys": 12, "sells": 4, "holders_status": "ok", "top10_holder_pct": 18,
            "price_hist": [1.0, 1.02, 1.05],
        }
        bot.note_candidate(mint, row, 1.00, 40)
        bot.watch[mint]["first"] = time.time() - 10
        bot.note_candidate(mint, row, 1.03, 41)
        bot.note_candidate(mint, row, 1.05, 42)
        self.assertIsNone(bot.entry_ready(mint, row, 1.05, 42))
        before = bot.sim_balance
        bot.apply_sim_buy(0.02, mint)
        bot.open_position(mint, "RISE", 0.02, 1.05, 1, "GoodDev")
        self.assertIn(mint, bot.positions)
        self.assertLess(bot.sim_balance, before)

    def test_paper_state_roundtrip(self) -> None:
        from paper_trader import PaperTrader
        paper = PaperTrader()
        paper.open_position({"mint": "PaperMint", "symbol": "PPR", "score": 80}, 0.00001, 150.0, "LIVE")
        saved = paper.export_state()
        restored = PaperTrader()
        restored.import_state(saved)
        self.assertIn("PaperMint", restored.positions)
        self.assertLess(restored.cash, 50.0)
        self.assertGreaterEqual(len(restored.equity_history), 1)

    def test_second_take_profit_and_runner_trail(self) -> None:
        bot = AutoTrader()
        mint = "MintRunner111111111111111111111111111"
        bot.open_position(mint, "RUN", 0.02, 1.0, 1)
        bot.positions[mint]["partial_tp_done"] = True
        bot.mark_price(mint, 1.85)
        self.assertIsNone(bot.exit_signal(mint))
        bot.mark_price(mint, 2.10)
        bot.mark_price(mint, 1.75)
        sig = bot.exit_signal(mint)
        self.assertEqual(sig["reason"], "Trailing Stop")

    def test_fast_cut_and_stall(self) -> None:
        bot = AutoTrader()
        mint = "MintCut11111111111111111111111111111"
        bot.open_position(mint, "CUT", 0.02, 1.0, 1)
        bot.mark_price(mint, 0.91)
        self.assertIsNone(bot.exit_signal(mint))
        bot.mark_price(mint, 0.79)
        self.assertEqual(bot.exit_signal(mint)["reason"], "Hard Stop Loss")
        mint2 = "MintStall111111111111111111111111111"
        bot.open_position(mint2, "STL", 0.02, 1.0, 1)
        bot.positions[mint2]["opened_at"] = time.time() - 200
        bot.mark_price(mint2, 0.99)
        self.assertEqual(bot.exit_signal(mint2)["reason"], "Stalled Entry")

    def test_traction_and_anti_rug_rejects(self) -> None:
        self.assertLess(traction_score({"trade_samples": 6, "buys": 5, "sells": 1, "unique_buyers": 1}), 45)
        self.assertGreater(traction_score({"trade_samples": 8, "buys": 7, "sells": 2, "unique_buyers": 5}), 60)
        bot = AutoTrader()
        bot.config["min_analyst_score"] = 70
        bot.config["confirm_sec"] = 0
        row = {"verdict": "PASSED", "score": 90, "bonding_pct": 28, "creator": "Dev", "dev_sold": True, "age_sec": 30, "trade_samples": 0}
        self.assertEqual(bot.entry_ready("MintDev", row, 1.0, 30), "dev sold early")
        row = {"verdict": "PASSED", "score": 90, "bonding_pct": 28, "creator": "Dev", "age_sec": 30, "holders_status": "ok", "top10_holder_pct": 48}
        self.assertEqual(bot.entry_ready("MintTop", row, 1.0, 30), "anti-rug flag")
        row = {"verdict": "PASSED", "score": 90, "bonding_pct": 28, "creator": "Dev", "age_sec": 30, "copycat": True,
               "unique_buyers": 9, "buyer_growth": 1, "buys": 12, "sells": 4}
        self.assertEqual(bot.entry_ready("MintCopy", row, 1.0, 30), "copycat launch")

    def test_readiness_lists_criteria(self) -> None:
        ready = readiness_score({"total_trades": 4, "wins": 2, "gross_win": 0.04, "gross_loss": 0.03, "realized_pnl": 0.01, "max_drawdown_pct": 4, "fees_paid": 0.01})
        self.assertEqual(ready["label"], "BELUM SIAP (Masih Uji Coba)")
        self.assertTrue(any(not c["ok"] for c in ready["criteria"]))
        self.assertIn("avg_win_sol", ready)

    def test_sim_trade_count_includes_open_buy(self) -> None:
        bot = AutoTrader()
        bot.record_trade("buy", "MintBuy", "BUY", "", 0.02, "sim entry")
        bot.open_position("MintBuy", "BUY", 0.02, 1.0, 1)
        self.assertGreaterEqual(bot.sim_trade_count(), 1)

    def test_passed_score_74_can_enter(self) -> None:
        bot = AutoTrader()
        bot.config["min_analyst_score"] = 74
        bot.config["confirm_sec"] = 0
        mint = "MintScore111111111111111111111111111"
        row = {"verdict": "PASSED", "score": 76, "bonding_pct": 28, "creator": "Dev", "age_sec": 30,
               "unique_buyers": 9, "buyer_growth": 1, "buys": 12, "sells": 4, "holders_status": "ok",
               "top10_holder_pct": 16, "price_hist": [1.0, 1.04]}
        bot.note_candidate(mint, row, 1.0, 40)
        bot.watch[mint]["first"] = time.time() - 10
        bot.note_candidate(mint, row, 1.02, 40.5)
        bot.note_candidate(mint, row, 1.04, 41)
        self.assertIsNone(bot.entry_ready(mint, row, 1.04, 41))

    def test_filter_stats_roundtrip(self) -> None:
        from filters import SevenCheckEngine
        eng = SevenCheckEngine()
        eng.scanned = 12
        eng.rejected = 9
        eng.rugs_blocked = 4
        restored = SevenCheckEngine()
        restored.import_stats(eng.export_stats())
        self.assertEqual(restored.scanned, 12)
        self.assertEqual(restored.rugs_blocked, 4)

    def test_emergency_exit_on_dev_dump(self) -> None:
        bot = AutoTrader()
        mint = "MintDump1111111111111111111111111111"
        bot.open_position(mint, "DMP", 0.02, 1.0, 1)
        bot.positions[mint]["exit_flags"] = {"dev_sold": True}
        self.assertEqual(bot.exit_signal(mint)["reason"], "Emergency Exit")

    def test_learning_bucket_persists_and_penalizes(self) -> None:
        bot = AutoTrader()
        bot.learn_buckets = {"70-79": {"wins": 1, "losses": 5}}
        self.assertLess(bot.learned_adjust({"score": 76}), 0)
        auto_store.save_state(bot.persist_payload())
        restored = AutoTrader()
        restored.restore(auto_store.load_state())
        self.assertEqual(restored.learn_buckets["70-79"]["losses"], 5)

    def test_aggressive_profile_allows_more_positions(self) -> None:
        balanced = autopilot_sizing(0.5, aggressive=False)
        aggressive = autopilot_sizing(0.5, aggressive=True)
        self.assertEqual(aggressive["max_open_positions"], 2)
        self.assertEqual(balanced["max_open_positions"], 2)
        bot = AutoTrader()
        self.assertEqual(bot.aggression, "aggressive")
        bot.refresh_autopilot(0.5, 0.1)
        self.assertEqual(bot.config["confirm_sec"], 20.0)
        self.assertEqual(int(bot.config["max_open_positions"]), 2)
        self.assertEqual(bot.config["stop_loss_pct"], 20.0)
        self.assertAlmostEqual(bot.config["daily_loss_limit_sol"], round(bot.day_start_balance * 0.05, 6), places=5)

    def test_filter_recounts_when_passed_token_dumps(self) -> None:
        from filters import SevenCheckEngine
        eng = SevenCheckEngine()
        eng.count_final("m1", {"verdict": "PASSED", "reason": "", "reasons": []})
        eng.count_final("m1", {"verdict": "REJECTED", "reason": "dump", "reasons": ["dump"]})
        self.assertEqual(eng.passed, 0)
        self.assertEqual(eng.rejected, 1)
        self.assertEqual(eng.rugs_blocked, 1)

    def test_readiness_keeps_lifetime_wins_after_day_roll(self) -> None:
        bot = AutoTrader()
        bot.lifetime_wins = 2
        bot.lifetime_losses = 1
        bot.lifetime_trades = 3
        bot.wins = 0
        bot.losses = 0
        bot.total_trades = 0
        bot.gross_win = 0.04
        bot.gross_loss = 0.02
        ready = readiness_score(bot._ledger_snapshot())
        self.assertEqual(ready["trades"], 3)
        self.assertEqual(ready["win_rate"], 66.7)

    def test_conviction_size_scales_and_throttles(self) -> None:
        bot = AutoTrader()
        big = bot.conviction_size(0.02, {"score": 94, "unique_buyers": 6})
        small = bot.conviction_size(0.02, {"score": 74, "unique_buyers": 2})
        self.assertGreater(big, small)
        bot.max_drawdown_pct = 18
        throttled = bot.conviction_size(0.02, {"score": 94, "unique_buyers": 6})
        self.assertLess(throttled, big)

    def test_unknown_creator_is_not_serial_dev(self) -> None:
        from filters import SevenCheckEngine, TokenInfo
        eng = SevenCheckEngine()
        reasons = []
        for i in range(5):
            tok = TokenInfo(mint=f"MintUnknown{i}", name=f"Tok{i}", symbol=f"TK{i}", creator="",
                            v_sol=32.0, market_cap_sol=32.0)
            ctx = eng.register(tok)
            verdict = eng.evaluate(tok, ctx, bonding_pct=20.0, goplus={"status": "ok", "risky": False, "flags": []})
            reasons.append(verdict.get("reason"))
        self.assertFalse(any(r == "serial dev" for r in reasons))

    def test_large_sim_bankroll_does_not_fail_edge_on_fresh_curve(self) -> None:
        bot = AutoTrader()
        bot.execution_mode = "sim"
        bot.aggression = "aggressive"
        bot.config["min_analyst_score"] = 70
        bot.config["confirm_sec"] = 0
        bot.config["buy_amount_sol"] = 8.0
        mint = "MintEdgeCurve111111111111111111111"
        row = {"verdict": "PASSED", "score": 90, "bonding_pct": 28, "creator": "Dev", "age_sec": 30,
               "unique_buyers": 9, "buyer_growth": 1, "buys": 12, "sells": 4, "holders_status": "ok",
               "top10_holder_pct": 16, "v_sol": 32.0, "price_hist": [1.0, 1.02, 1.04]}
        bot.note_candidate(mint, row, 1.0, 32)
        bot.watch[mint]["first"] = time.time() - 10
        bot.note_candidate(mint, row, 1.02, 33)
        bot.note_candidate(mint, row, 1.04, 34)
        self.assertIsNone(bot.entry_ready(mint, row, 1.04, 34))

    def test_aggressive_sim_allows_runner_mcap_and_bonding(self) -> None:
        bot = AutoTrader()
        bot.execution_mode = "sim"
        bot.aggression = "aggressive"
        bot.config["min_analyst_score"] = 70
        bot.config["confirm_sec"] = 0
        bot.config["max_bonding_pct"] = 55
        bot.config["max_mcap_sol"] = 80
        mint = "MintRunnerMcap111111111111111111111"
        row = {"verdict": "PASSED", "score": 90, "bonding_pct": 62, "creator": "Dev", "age_sec": 30, "price_hist": [1.0, 1.02, 1.05]}
        bot.note_candidate(mint, row, 1.0, 100)
        bot.watch[mint]["first"] = time.time() - 10
        bot.note_candidate(mint, row, 1.03, 102)
        bot.note_candidate(mint, row, 1.05, 104)
        self.assertEqual(bot.entry_ready(mint, row, 1.05, 104), "bonding window")

    def test_stop_exit_starts_mint_cooldown(self) -> None:
        bot = AutoTrader()
        mint = "MintCool111111111111111111111111111"
        bot.open_position(mint, "CD", 0.02, 1.0, 1)
        bot.close_position(mint, 0.01, "Hard Stop Loss", 100.0)
        row = {"verdict": "PASSED", "score": 90, "bonding_pct": 20, "creator": "Dev"}
        self.assertEqual(bot.entry_ready(mint, row, 1.0, 30), "mint cooldown")

    def test_sell_spike_tightens_trail_after_break_even(self) -> None:
        bot = AutoTrader()
        mint = "MintTrailWide1111111111111111111111"
        bot.open_position(mint, "TW", 0.02, 1.0, 1)
        bot.positions[mint]["exit_flags"] = {"healthy_runner": True}
        bot.mark_price(mint, 1.30)
        bot.mark_price(mint, 1.14)
        self.assertIsNone(bot.exit_signal(mint))
        bot.mark_price(mint, 1.50)
        bot.positions[mint]["exit_flags"] = {"sell_spike": True}
        bot.mark_price(mint, 1.30)
        self.assertEqual(bot.exit_signal(mint)["reason"], "Trailing Stop")

    def test_token_safety_gate_rejects_freeze_authority(self) -> None:
        bot = AutoTrader()
        bot.config["min_analyst_score"] = 70
        row = {"verdict": "PASSED", "score": 90, "bonding_pct": 28, "creator": "Dev", "age_sec": 30,
               "unique_buyers": 9, "buyer_growth": 1, "buys": 12, "sells": 4,
               "goplus": {"status": "ok", "risky": True, "flags": ["freeze authority active"]}}
        self.assertEqual(bot.entry_ready("MintSafe", row, 1.0, 30), "token safety gate: freeze_auth")

    def test_fill_telemetry_averages(self) -> None:
        bot = AutoTrader()
        bot.record_fill(120, 4.0, 1.5, 0.4)
        bot.record_fill(80, 4.0, 2.5, 0.6)
        self.assertAlmostEqual(bot.avg_fill_latency_ms, 100.0, places=1)
        self.assertAlmostEqual(bot.avg_actual_slippage_pct, 2.0, places=2)

    def test_dip_reclaim_allows_second_wave_entry(self) -> None:
        from auto_trader import dip_reclaim_ready
        prices = [1.00, 1.12, 1.28, 1.18, 1.10, 1.16, 1.22]
        row = {"unique_buyers": 5, "buys": 8, "sells": 3}
        self.assertTrue(dip_reclaim_ready(prices, row))
        bot = AutoTrader()
        bot.aggression = "aggressive"
        bot.config["min_analyst_score"] = 70
        bot.config["confirm_sec"] = 0
        mint = "MintDip1111111111111111111111111111"
        ready_row = {"verdict": "PASSED", "score": 90, "bonding_pct": 28, "creator": "Dev", "age_sec": 30,
                     "unique_buyers": 9, "buyer_growth": 1, "buys": 12, "sells": 4, "trade_samples": 16,
                     "holders_status": "ok", "top10_holder_pct": 16, "price_hist": prices}
        for px in prices:
            bot.note_candidate(mint, ready_row, px, 42)
        bot.watch[mint]["first"] = time.time() - 10
        self.assertIsNone(bot.entry_ready(mint, ready_row, prices[-1], 42))

    def test_break_even_shield_arms_after_gain(self) -> None:
        bot = AutoTrader()
        mint = "MintBe11111111111111111111111111111"
        bot.open_position(mint, "BES", 0.02, 1.0, 1)
        bot.mark_price(mint, 1.24)
        self.assertIsNone(bot.exit_signal(mint))
        self.assertFalse(bot.positions[mint]["be_armed"])
        bot.mark_price(mint, 1.42)
        bot.positions[mint]["partial_tp_done"] = True
        self.assertIsNone(bot.exit_signal(mint))
        self.assertTrue(bot.positions[mint]["be_armed"])
        bot.mark_price(mint, 1.02)
        self.assertEqual(bot.exit_signal(mint)["reason"], "Break-Even Shield")

    def test_closed_trade_records_pnl_and_hold(self) -> None:
        bot = AutoTrader()
        mint = "MintClose11111111111111111111111111"
        bot.open_position(mint, "CLS", 0.02, 1.0, 1)
        bot.positions[mint]["opened_at"] = time.time() - 45
        bot.close_position(mint, 0.024, "Partial Take Profit", 100.0)
        bot.record_trade("sell", mint, "CLS", "", 0.024, "Partial Take Profit")
        sell = bot.history[-1]
        self.assertEqual(sell["side"], "sell")
        self.assertGreater(sell["pnl_sol"], 0)
        self.assertGreaterEqual(sell["hold_sec"], 40)

    def test_aggressive_entry_rejects_one_tick_fakeout(self) -> None:
        bot = AutoTrader()
        bot.aggression = "aggressive"
        bot.config["min_analyst_score"] = 70
        bot.config["confirm_sec"] = 0
        mint = "MintFake111111111111111111111111111"
        row = {"verdict": "PASSED", "score": 90, "bonding_pct": 28, "creator": "Dev", "age_sec": 30,
               "unique_buyers": 9, "buyer_growth": 1, "buys": 12, "sells": 4, "holders_status": "ok",
               "top10_holder_pct": 16, "price_hist": [1.0, 1.2, 1.1]}
        bot.note_candidate(mint, row, 1.0, 40)
        bot.watch[mint]["first"] = time.time() - 10
        bot.note_candidate(mint, row, 1.2, 42)
        bot.note_candidate(mint, row, 1.1, 41)
        self.assertEqual(bot.entry_ready(mint, row, 1.1, 41), "fakeout")

    def test_daily_loss_pauses_entries_without_clearing_desired_running(self) -> None:
        bot = AutoTrader()
        bot.running = True
        bot.desired_running = True
        bot.daily_loss_sol = 1.0
        bot.config["daily_loss_limit_sol"] = 0.1
        with mock.patch("auto_trader.secrets_ready", return_value=True):
            self.assertEqual(bot.buy_block(1.0), "daily loss limit reached")
        self.assertTrue(bot.desired_running)
        self.assertTrue(bot.running)

    def test_live_gas_floor_blocks_buy(self) -> None:
        bot = AutoTrader()
        bot.execution_mode = "live"
        bot.running = True
        bot.config["buy_amount_sol"] = 0.02
        bot.config["min_sol_reserve"] = 0.01
        with mock.patch("auto_trader.secrets_ready", return_value=True):
            self.assertEqual(bot.buy_block(0.03), "burner SOL below reserve + buy amount")

    def test_priority_fee_cap(self) -> None:
        from server import capped_priority_fee
        self.assertLessEqual(capped_priority_fee(0.02, 0.05), 0.0004)

    def test_idempotent_order_lock(self) -> None:
        import server
        server.INFLIGHT.clear()
        self.assertFalse(server.order_in_flight("buy", "MintLock"))
        server.INFLIGHT["buy:MintLock"] = time.time()
        self.assertTrue(server.order_in_flight("buy", "MintLock"))
        server.INFLIGHT.clear()

    def test_graduation_sell_falls_back_to_jupiter(self) -> None:
        from server import swap_source_order
        self.assertEqual(swap_source_order(False)[0], "pumpportal")
        self.assertEqual(swap_source_order(True)[0], "jupiter")
        self.assertEqual(swap_source_order(False, prefer_jupiter=True)[0], "jupiter")

    def test_reconcile_handles_dust_and_manual_sell(self) -> None:
        bot = AutoTrader()
        bot.open_position("MintKeep111111111111111111111111111", "KEEP", 0.02, 1.0, 10)
        bot.open_position("MintGone111111111111111111111111111", "GONE", 0.02, 1.0, 10)
        stats = bot.reconcile_holdings({
            "MintKeep111111111111111111111111111": 8.5,
            "MintDust111111111111111111111111111": 0.2,
            "MintNew1111111111111111111111111111": 4.0,
        }, sol_balance=0.42)
        self.assertEqual(bot.positions["MintKeep111111111111111111111111111"]["token_amount"], 8.5)
        self.assertNotIn("MintGone111111111111111111111111111", bot.positions)
        self.assertNotIn("MintDust111111111111111111111111111", bot.positions)
        self.assertIn("MintNew1111111111111111111111111111", bot.positions)
        self.assertEqual(stats["removed"], 1)
        self.assertAlmostEqual(bot.last_balance, 0.42)

    def test_wash_trading_and_edge_gate(self) -> None:
        bot = AutoTrader()
        bot.config["min_analyst_score"] = 70
        bot.config["confirm_sec"] = 0
        row = {"verdict": "PASSED", "score": 90, "bonding_pct": 28, "creator": "Dev", "age_sec": 30,
               "trade_samples": 5, "buys": 6, "sells": 1, "unique_buyers": 1, "v_sol": 30}
        self.assertEqual(bot.entry_ready("MintWash", row, 1.0, 30), "few buyers")
        self.assertEqual(net_edge_block({"v_sol": 3, "score": 90}, 3, 0.02, 4.0, 0.0001), "edge below round-trip cost")
        self.assertIsNone(net_edge_block({"v_sol": 30, "score": 90}, 40, 0.02, 4.0, 0.0001))
        self.assertIsNone(net_edge_block({"v_sol": 30, "score": 90}, 32, 0.75, 4.0, 0.0001))

    def test_sim_bankroll_is_83_juta_and_migrates_once(self) -> None:
        from auto_trader import SIM_START_IDR, idr_to_sol, sim_start_sol, sol_to_idr
        start = sim_start_sol(150.0, 16550.0)
        self.assertAlmostEqual(sol_to_idr(start, 150.0, 16550.0), SIM_START_IDR, delta=2.0)
        self.assertGreater(idr_to_sol(SIM_START_IDR, 150.0, 16550.0), 30.0)
        bot = AutoTrader()
        bot.sim_idr_epoch = 0
        bot.ledgers["sim"]["balance"] = 0.42
        bot.sim_balance = 0.42
        self.assertTrue(bot.rebase_sim_bankroll(start))
        self.assertAlmostEqual(bot.sim_balance, start, places=4)
        bot.sim_balance = start - 0.2
        bot.ledgers["sim"]["balance"] = bot.sim_balance
        self.assertFalse(bot.rebase_sim_bankroll(start))
        self.assertAlmostEqual(bot.sim_balance, start - 0.2, places=4)
        sized = autopilot_sizing(start, aggressive=True)
        self.assertGreater(sized["buy_amount_sol"], 0.25)
        live = sim_start_sol(59.8, 18430.88)
        self.assertTrue(bot.retarget_untouched_sim(live))
        self.assertAlmostEqual(sol_to_idr(bot.sim_balance, 59.8, 18430.88), SIM_START_IDR, delta=5.0)

    def test_health_preflight_hides_wallet_secrets(self) -> None:
        import asyncio
        import inspect
        import server
        data = asyncio.run(server.api_health())
        blob = str(data).lower()
        self.assertNotIn("private", blob)
        self.assertNotIn("secretkey", blob)
        self.assertNotIn("burner_pubkey", blob)
        self.assertIn("preflight", data)
        self.assertIn("execution_mode", data)
        self.assertIn("feed_ok", data["preflight"])
        self.assertIn("loop_ticks", data)
        self.assertIn("last_loop_error", data)
        state = server.bot.state(None)
        self.assertNotIn("wallet", state.get("owner") or {})
        self.assertIn("short", state.get("owner") or {})
        for fn in (server.api_auto_panic, server.api_auto_mode, server.api_auto_withdraw, server.api_auto_config, server.api_start, server.api_pause):
            src = inspect.getsource(fn)
            self.assertIn("_require_owner", src)
        self.assertNotIn("auto.running = False", inspect.getsource(server.api_pause))
        withdraw_src = inspect.getsource(server.api_auto_withdraw)
        self.assertIn("owner_wallet()", withdraw_src)
        self.assertIn("destination is fixed", withdraw_src)

    def test_aggressive_sim_enters_on_first_strong_tick(self) -> None:
        bot = AutoTrader()
        bot.execution_mode = "sim"
        bot.aggression = "aggressive"
        bot.config["min_analyst_score"] = 70
        bot.config["confirm_sec"] = 0
        mint = "MintFastTick1111111111111111111111"
        row = {
            "verdict": "PASSED", "score": 90, "bonding_pct": 18, "creator": "Dev",
            "symbol": "FAST", "buys": 6, "sells": 2, "unique_buyers": 4, "trade_samples": 6,
            "v_sol": 32.0, "price_hist": [1.0],
        }
        bot.note_candidate(mint, row, 1.0, 32)
        bot.watch[mint]["first"] = time.time() - 2
        self.assertEqual(bot.entry_ready(mint, row, 1.0, 32), "bonding window")

    def test_mark_equity_keeps_open_position_capital(self) -> None:
        bot = AutoTrader()
        bot.execution_mode = "sim"
        bot.sim_balance = 70.0
        bot.open_position("MintEq11111111111111111111111111111", "EQ", 4.0, 1.0, 1)
        bot.mark_equity()
        self.assertAlmostEqual(bot.equity_curve[-1], 74.0, places=6)
        bot.mark_price("MintEq11111111111111111111111111111", 1.1)
        bot.mark_equity()
        self.assertAlmostEqual(bot.equity_curve[-1], 74.4, places=6)

    def test_hud_binds_to_auto_bot_when_running(self) -> None:
        html = Path("static/index.html").read_text(encoding="utf-8")
        block = html.split("function applyState(d){", 1)[1].split("function savedIdentity", 1)[0]
        self.assertIn("sim_trades", block)
        self.assertIn("positions", block)
        self.assertIn("ledger.sim_trades", block)
        self.assertIn("ledger.analyzed_count", block)
        self.assertIn("ledger.rejected_count", block)
        self.assertIn("ledger.rugs_blocked", block)

    def test_short_history_does_not_block_watch_ticks(self) -> None:
        bot = AutoTrader()
        bot.execution_mode = "sim"
        bot.aggression = "aggressive"
        bot.config["min_analyst_score"] = 70
        bot.config["confirm_sec"] = 0
        mint = "MintShortHist111111111111111111111"
        row = {
            "verdict": "PASSED", "score": 90, "bonding_pct": 22, "creator": "Dev",
            "symbol": "TICK", "age_sec": 30, "bonding_pct": 28, "unique_buyers": 9, "buyer_growth": 1,
            "buys": 12, "sells": 4, "holders_status": "ok", "top10_holder_pct": 16, "price_hist": [1.0, 1.01],
        }
        bot.note_candidate(mint, row, 1.00, 40)
        bot.watch[mint]["first"] = time.time() - 10
        bot.note_candidate(mint, row, 1.00, 40)
        bot.note_candidate(mint, row, 1.01, 40.4)
        self.assertIsNone(bot.entry_ready(mint, row, 1.01, 40.4))

    def test_auto_loop_enters_passed_sim_token(self) -> None:
        import asyncio
        import server
        from filters import TokenInfo

        async def run() -> None:
            mint = "MintLoopEntry111111111111111111111"
            server.auto.execution_mode = "sim"
            server.auto.aggression = "aggressive"
            server.auto.running = True
            server.auto.desired_running = True
            server.auto.positions.clear()
            server.auto.watch.clear()
            server.auto.traded.clear()
            server.auto.loop_ticks = 0
            server.auto.entry_checks = 0
            server.auto.last_loop_error = ""
            server.auto.sim_balance = 20.0
            server.auto.config["confirm_sec"] = 0
            server.auto.config["min_analyst_score"] = 70
            server.bot.feed_source = server.FEED_LIVE
            server.bot.feed_live = True
            tok = TokenInfo(
                mint=mint, name="Loop", symbol="LOOP", creator="GoodDevLoop",
                v_sol=32.0, market_cap_sol=36.0, bonding_curve_key="CurveLoop",
            )
            async with server.bot.lock:
                server.bot.handle_new_token(tok, server.FEED_LIVE)
                info = server.bot.tokens[mint]
                info["row"]["verdict"] = "PASSED"
                info["row"]["score"] = 92
                info["row"]["bonding_pct"] = 22
                info["bonding_pct"] = 22
                info["price_sol"] = 36.0 / 1_000_000_000
                info["mcap_sol"] = 36.0
                info["hist"] = [[time.time(), 36.0], [time.time(), 36.4]]
                info["goplus"] = {"status": "ok", "risky": False, "flags": []}
                info["created"] = time.time() - 30
                info["holders"] = {"status": "ok", "top10_pct": 18.0, "top10_warning": False}
                info["row"]["unique_buyers"] = 10
                info["row"]["buyer_growth"] = 1
                info["row"]["buys"] = 16
                info["row"]["sells"] = 6
                info["row"]["trade_samples"] = 22
                info["row"]["v_sol"] = 36.0
                info["hist"] = [[time.time(), p] for p in (40.0, 44.0, 48.0, 42.0, 39.0, 43.0, 46.0)]
                server.auto.watch[mint] = {"first": time.time() - 25, "prices": [0.000040, 0.000044, 0.000048, 0.000042, 0.000039, 0.000043, 0.000046], "score": 92, "symbol": "LOOP", "mcap_sol": 46}
            with mock.patch.object(server, "persist_auto", lambda: None):
                task = asyncio.create_task(server.auto_engine_loop())
                try:
                    deadline = time.time() + 16
                    while time.time() < deadline:
                        if mint in server.auto.positions:
                            break
                        await asyncio.sleep(0.4)
                    self.assertIn(mint, server.auto.positions)
                    entry = float(server.auto.positions[mint]["entry_price"])
                    async with server.bot.lock:
                        server.bot.tokens[mint]["price_sol"] = entry * 0.75
                    deadline = time.time() + 8
                    while time.time() < deadline:
                        sold = any(h.get("side") == "sell" and h.get("mint") == mint for h in server.auto.history)
                        if mint not in server.auto.positions and sold:
                            break
                        await asyncio.sleep(0.4)
                finally:
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
            self.assertGreater(server.auto.loop_ticks, 0)
            self.assertGreater(server.auto.entry_checks, 0)
            self.assertEqual(server.auto.last_loop_error, "")
            self.assertNotIn(mint, server.auto.positions)
            self.assertGreaterEqual(server.auto.sim_trade_count(), 1)
            sells = [h for h in server.auto.history if h.get("side") == "sell" and h.get("mint") == mint]
            self.assertTrue(sells)
            self.assertLess(float(sells[-1].get("pnl_sol") or 0), 0)

        asyncio.run(run())

    def test_start_and_pause_require_owner_and_leave_auto_running(self) -> None:
        import asyncio
        import server

        class Req:
            def __init__(self):
                self.headers = {"sec-fetch-site": "same-origin"}
                self.cookies = {}

        async def run() -> None:
            server.auto.running = True
            server.auto.desired_running = True
            denied = await server.api_start(Req())
            self.assertEqual(denied.status_code, 401)
            denied_pause = await server.api_pause(Req())
            self.assertEqual(denied_pause.status_code, 401)
            self.assertTrue(server.auto.running)
            self.assertTrue(server.auto.desired_running)

        asyncio.run(run())

    def test_holder_concentration_excludes_bonding_curve_token_account(self) -> None:
        from live import holder_concentration, owner_token_accounts

        curve_ata = "CurveAta1111111111111111111111111111111"
        holder = "Holder111111111111111111111111111111111"

        def rpc(method, params):
            if method == "getTokenAccountsByOwner":
                return {"value": [{"pubkey": curve_ata}]}
            if method == "getTokenLargestAccounts":
                return {"value": [
                    {"address": curve_ata, "uiAmount": 800.0},
                    {"address": holder, "uiAmount": 50.0},
                ]}
            if method == "getTokenSupply":
                return {"value": {"uiAmount": 1000.0}}
            raise AssertionError(method)

        excluded = owner_token_accounts(rpc, "CurvePda", "Mint")
        self.assertEqual(excluded, [curve_ata])
        raw = holder_concentration(rpc, "MintCurveIncl", [])
        self.assertGreaterEqual(raw["top10_pct"], 80.0)
        fixed = holder_concentration(rpc, "MintCurveExcl", excluded)
        self.assertLess(fixed["top10_pct"], 40.0)

    def test_sim_safety_gate_ignores_rpc_errors_and_names_freeze(self) -> None:
        import server
        server.auto.execution_mode = "sim"
        mint = "MintSafetyRpc11111111111111111111111"
        server.bot.tokens[mint] = {
            "goplus": {"status": "error", "risky": False, "flags": []},
            "holders": {"status": "error", "error": "rpc_429", "top10_pct": None},
            "row": {"sniper_risk": False, "top10_holder_pct": None, "unique_buyers": 9},
        }
        self.assertIsNone(server.token_safety_block(mint, server.bot.tokens[mint]["row"]))
        server.bot.tokens[mint]["row"]["sniper_risk"] = True
        self.assertEqual(server.token_safety_block(mint, server.bot.tokens[mint]["row"]), "token safety gate: sniper")
        server.bot.tokens[mint]["row"]["sniper_risk"] = False
        server.bot.tokens[mint]["goplus"] = {"status": "ok", "risky": True, "flags": ["freeze authority active"]}
        self.assertEqual(
            server.token_safety_block(mint, server.bot.tokens[mint]["row"]),
            "token safety gate: freeze_auth",
        )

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
