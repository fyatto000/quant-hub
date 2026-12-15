"""Offline paper execution tests. All positions, orders and audit rows use in-memory SQLite."""
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import time
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import pandas as pd

from backend import backtest_engine, evolution_hub, fundamentals_store, market_data, quant_universe
from backend import paper_trading as paper, sentiment_service as sentiment

DAY = "2026-12-15"
STAMP = DAY + "T16:00:00+08:00"
SYM = "XSHG:600519"
OTHER = "XSHE:000001"


class PaperGateTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.enterContext(patch.object(paper, "_connect", return_value=self.db))
        self.enterContext(patch.object(paper, "_today_cst", return_value=(DAY, STAMP)))
        self.enterContext(patch.object(sentiment, "_recent_trade_date_str", return_value=DAY))
        clock = self.enterContext(patch.object(sentiment, "datetime", wraps=datetime))
        clock.now.return_value = datetime.fromisoformat(STAMP)
        self.sent = dict(trade_date=DAY, fetched_at=STAMP, limits_reconciled=1,
                         cycle_stage="修复启动", sentiment_score=50)
        self.refresh = self.enterContext(patch.object(
            sentiment, "ensure_fresh_sentiment", return_value=(self.sent, False, "cache")))
        self.meta = self.enterContext(patch.object(evolution_hub, "get_meta_alpha_trade_gate",
                                                   return_value={"active": False, "symbol_signals": {}}))
        self.fund = self.enterContext(patch.object(fundamentals_store, "load_fundamentals_df"))
        self.fund.return_value = pd.DataFrame([
            dict(symbol=sym, updated_ts=time.time(), source="test", has_risk_flag=False)
            for sym in (SYM, OTHER)
        ])
        self.validation = dict(grade="B", passed=True, reasons=[])
        self.pick = dict(canonical_key=SYM, name="测试", last_close=10, last_date=DAY,
                         rank=1, score=0.8, ret_5d_pct=1)
        self.screen = dict(as_of_date=DAY, model_type="prism_moe", pool_id="ashare_core",
                           top_picks=[self.pick], all_ranks={SYM: dict(rank=1, score=0.8)},
                           sync_errors_count=0, stale_symbols=[], backtest={"validation_gate": self.validation})
        self.screener = self.enterContext(patch.object(
            backtest_engine, "run_multi_factor_screener", return_value=self.screen))
        self.bars = {}
        self.enterContext(patch.object(paper, "fetch_daily_ohlcv", side_effect=self.fetch))
        paper.init_paper_db()

    def fetch(self, sym, **kwargs):
        price, day = self.bars[sym]
        return None, None, pd.DataFrame([{"date": day, "close": price, "high": price}])

    def hold(self, price, sym=SYM, *, locked=False, day=DAY):
        paper.place_paper_order(1, sym, "buy", 1000, price=10, stop_loss_price=9)
        if not locked:
            self.db.execute("UPDATE paper_positions SET last_buy_date='2026-12-14' WHERE canonical_key=?", (sym,))
            self.db.commit()
        self.bars[sym] = (price, day)

    def rebalance(self, preview=False):
        return paper.run_auto_quant_rebalance(
            1, pool_id="ashare_core", dry_run=preview, rebalance_mode="active_rotation")

    def assert_locked(self, res):
        self.assertFalse(res["execution_gate"]["allow_buy"])
        self.assertTrue(res["execution_gate"]["reasons"])
        self.assertEqual(res["buy_plan"], [])
        self.assertFalse(any(o["side"] == "buy" for o in res["executed_orders"]))

    def test_allowed_preview_rechecked_at_execution_and_audited(self):
        preview = self.rebalance(True)
        self.assertTrue(preview["buy_plan"])
        self.assertFalse(preview["snapshot"]["orders"])
        self.validation.update(grade="C", passed=False)
        denied = self.rebalance()
        self.assert_locked(denied)
        self.assertFalse(denied["snapshot"]["orders"])
        self.validation.update(grade="A", passed=True)
        result = self.rebalance()
        self.assertEqual([o["side"] for o in result["executed_orders"]], ["buy"])
        self.assertIn(f"#{result['audit_id']}", result["executed_orders"][0]["rationale"])
        history = paper.get_account_snapshot(1)["recent_rebalances"]
        self.assertEqual(history, result["snapshot"]["recent_rebalances"])
        self.assertEqual([r["executed"] for r in history], [1, 0, None])
        rows = self.db.execute("SELECT * FROM paper_rebalance_audit ORDER BY id").fetchall()
        self.assertEqual([r["dry_run"] for r in rows], [1, 0, 0])
        self.assertEqual(json.loads(rows[1]["gate_json"])["grade"], "C")
        self.assertEqual(json.loads(rows[1]["result_json"])["executed_orders"], [])
        self.assertGreater(json.loads(rows[2]["result_json"])["executed_orders"][0]["fee"], 0)
        self.assertTrue(self.screener.call_args.kwargs["force_refresh"])

    def test_missing_negative_or_inconsistent_validation_never_buys_or_adds(self):
        self.hold(10)
        for gate in [None, {}, {"grade": "A", "passed": "false"}, {"grade": "B", "passed": False},
                     {"grade": "C", "passed": True}, {"grade": "D", "passed": False}]:
            with self.subTest(gate=gate):
                self.screen["backtest"]["validation_gate"] = gate
                res = self.rebalance()
                self.assert_locked(res)
                self.assertEqual(res["executed_orders"], [])
                self.assertEqual(res["snapshot"]["positions"][0]["total_qty"], 1000)

    def test_bad_pool_or_candidate_or_rank_blocks_execution(self):
        for obj, field, bad in [
            (self.screen, "as_of_date", "2026-12-14"), (self.screen, "sync_errors_count", 1),
            (self.screen, "stale_symbols", [OTHER]), (self.screen, "model_type", "icir"),
            (self.screen, "all_ranks", {}), (self.screen, "top_picks", []),
            (self.pick, "last_date", "2026-12-16"), (self.pick, "last_close", None),
            (self.pick, "score", float("nan")), (self.pick, "rank", 2),
        ]:
            with self.subTest(field=field), patch.dict(obj, {field: bad}):
                self.assert_locked(self.rebalance())

    def test_zero_sentiment_and_unreconciled_or_stale_cache(self):
        self.sent["sentiment_score"] = 0
        self.assertEqual(self.rebalance(True)["target_total_pct"], 35)
        for field, bad in [("limits_reconciled", 0), ("trade_date", "2026-12-16"),
                           ("sentiment_score", None), ("cycle_stage", ""),
                           ("fetched_at", DAY + "T14:45:00+08:00")]:
            with self.subTest(field=field), patch.dict(self.sent, {field: bad}):
                res = self.rebalance()
                self.assert_locked(res)
                self.assertFalse(res["data_freshness_ok"])

    def test_intraday_expiry(self):
        now = datetime.fromisoformat(DAY + "T10:00:00+08:00")
        for stamp, expected in [("09:55:00", True), ("09:54:59", False), ("10:00:01", False)]:
            self.sent["fetched_at"] = DAY + "T" + stamp + "+08:00"
            self.assertEqual(sentiment.sentiment_is_fresh(self.sent, DAY, now=now), expected)

    def test_screen_failure_keeps_stops_but_does_not_liquidate_for_missing_rank(self):
        self.hold(8)
        self.hold(10, OTHER)
        self.screener.side_effect = RuntimeError("offline")
        with self.assertLogs(paper.logger, level="ERROR"):
            res = self.rebalance()
        self.assert_locked(res)
        self.assertEqual([o["canonical_key"] for o in res["executed_orders"]], [SYM])
        self.assertIn("L1", res["sell_plan"][0]["reason"])
        self.assertEqual(res["snapshot"]["positions"][0]["canonical_key"], OTHER)

    def test_sentiment_failure_keeps_take_profit(self):
        self.hold(12)
        self.refresh.side_effect = RuntimeError("offline")
        with self.assertLogs(paper.logger, level="ERROR"):
            res = self.rebalance()
        self.assert_locked(res)
        self.assertEqual(res["executed_orders"][0]["qty"], 500)
        self.assertIn("L4", res["sell_plan"][0]["reason"])

    def test_partial_sell_not_bought_back(self):
        self.hold(12)
        res = self.rebalance()
        self.assertTrue(res["execution_gate"]["allow_buy"])
        self.assertEqual([o["side"] for o in res["executed_orders"]], ["sell"])

    def test_expired_position_price_does_not_block_other_stops(self):
        self.hold(8, day="2026-12-14")
        self.hold(8, OTHER)
        res = self.rebalance()
        self.assert_locked(res)
        self.assertEqual([o["canonical_key"] for o in res["executed_orders"]], [OTHER])
        self.assertFalse(res["mtm_refreshed"])
        self.assertIn(SYM, res["freshness_warning"])

    def test_t1_still_applies_on_failed_validation(self):
        self.hold(8, locked=True)
        self.validation.update(grade="D", passed=False)
        res = self.rebalance()
        self.assert_locked(res)
        self.assertEqual(len(res["skipped_t1"]), 1)
        self.assertEqual(res["executed_orders"], [])

    def test_meta_exception_invalid_response_and_veto(self):
        self.meta.side_effect = RuntimeError("offline")
        with self.assertLogs(paper.logger, level="ERROR"):
            self.assert_locked(self.rebalance())
        self.meta.side_effect = None
        self.meta.return_value = {"active": True, "symbol_signals": None}
        self.assert_locked(self.rebalance())
        self.meta.return_value = {"active": True, "symbol_signals": {
            SYM: {"gate_action": "veto_buy", "expected_return_pct": -2.0}}}
        res = self.rebalance()
        self.assertTrue(res["meta_gate_skipped"])
        self.assertEqual(res["executed_orders"], [])

    def test_local_fallback_with_matching_date_cannot_trigger_buy_or_stop(self):
        self.hold(8)
        cache = Path(self.enterContext(TemporaryDirectory()))
        pd.DataFrame([{"date": DAY, "close": 8}]).to_csv(cache / "XSHG_600519.csv", index=False)
        self.enterContext(patch.object(market_data, "OHLCV_CACHE_DIR", cache))
        self.enterContext(patch.object(market_data, "_OHLCV_CACHE", {}))
        self.enterContext(patch.object(market_data, "_LAST_DATA_SOURCE", {}))
        self.enterContext(patch.object(market_data.provider_registry, "fetch_ohlcv_candidates",
                                       return_value=([], None)))
        self.enterContext(patch.object(market_data, "_fetch_live_intraday_bar", return_value=None))
        self.enterContext(patch.object(market_data, "resolve_chinese_name", return_value="测试"))
        write = self.enterContext(patch.object(quant_universe, "_write_cached_frame"))
        item = quant_universe._load_one_symbol(SYM, 480, True)
        self.assertEqual(item["status"], "cached_stale")
        write.assert_not_called()
        with patch.object(paper, "fetch_daily_ohlcv", market_data.fetch_daily_ohlcv):
            result = self.rebalance()
        self.assert_locked(result)
        self.assertFalse(result["sell_plan"])
        self.assertFalse(result["mtm_refreshed"])

    def test_trailing_stop_still_works_without_rank(self):
        self.hold(10.5)
        self.db.execute("UPDATE paper_positions SET peak_price = 11.5")
        self.screen["all_ranks"] = {}
        result = self.rebalance()
        self.assert_locked(result)
        self.assertEqual(result["executed_orders"][0]["qty"], 500)
        self.assertIn("L3", result["sell_plan"][0]["reason"])

    def test_order_refusal_prevents_dependent_buys(self):
        self.hold(8, OTHER)
        with patch.object(paper, "place_paper_order", side_effect=ValueError("拒绝")) as place:
            result = self.rebalance()
        self.assertTrue(result["buy_plan"])
        self.assertEqual(place.call_count, 1)
        self.assertEqual([o["side"] for o in result["blocked"]], ["sell", "buy"])
        self.assertEqual(result["executed_orders"], [])

    def test_unavailable_fundamental_check_does_not_cancel_stop(self):
        self.hold(8)
        with patch.object(fundamentals_store, "load_fundamentals_df", side_effect=RuntimeError("offline")):
            with self.assertLogs(paper.logger, level="ERROR"):
                result = self.rebalance()
        self.assert_locked(result)
        self.assertIn("L1", result["sell_plan"][0]["reason"])

    def test_expired_fundamental_check_locks_buys(self):
        self.hold(10)
        self.fund.return_value["updated_ts"] = time.time() - 86401
        result = self.rebalance()
        self.assert_locked(result)
        self.assertIn("基本面", result["freshness_warning"])
        self.assertEqual(result["executed_orders"], [])

    def paired_forecast(self, price, changes=(-1, -2), probs=(.30, .30)):
        from backend import review_db
        with patch.object(review_db, "_connect", return_value=self.db), patch.object(
                review_db, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.fromisoformat(STAMP)
            for h, (change, prob) in enumerate(zip(changes, probs), 1):
                review_db.record_prediction(dict(
                    symbol=SYM, name="测试", base_date=DAY, base_close=price,
                    horizon_days=h, direction="bearish", expected_return_pct=change,
                    up_probability=prob, source_engine="Kronos-GPU", rationale="paired", overwrite=True,
                ), batch_key="test-pair")

    def test_forecast_reduces_at_peak_and_blocks_repeat(self):
        self.hold(10.30)
        self.paired_forecast(10.30)
        preview = self.rebalance(True)
        self.assertEqual(preview["sell_plan"][0]["qty"], 500)
        self.assertEqual(preview["buy_plan"], [])
        self.assertFalse(preview["executed_orders"])
        res = self.rebalance()
        self.assertEqual([o["qty"] for o in res["executed_orders"]], [500])
        order = res["executed_orders"][0]
        self.assertIn("预测止盈", order["rationale"])
        self.assertAlmostEqual(res["forecast_exits"][0]["net_profit"], order["net_amount"] - 500*10.01, 2)
        self.assertFalse(self.rebalance()["executed_orders"])
        with self.assertRaisesRegex(ValueError, "重复减仓"):
            paper.place_paper_order(1, SYM, "sell", 200, price=10.30, source="auto_quant", rationale="[预测止盈]")

    def test_adaptive_trim_and_manual_choices(self):
        self.hold(11)
        self.paired_forecast(11)
        for mode, qty in (("adaptive", 300), ("half", 500), ("full", 1000), ("alert", 0), ("off", 0)):
            res = paper.run_auto_quant_rebalance(1, pool_id="ashare_core", forecast_exit_mode=mode)
            self.assertEqual(sum(o["qty"] for o in res["sell_plan"]), qty)
        self.paired_forecast(11, (-2, -2.5), (.2, .25))
        self.assertEqual(self.rebalance(True)["sell_plan"][0]["qty"], 500)

    def test_bad_or_stale_forecast_skipped(self):
        self.hold(10.30)
        for change, prob in [((-1, -1.99), (.2, .2)), ((.1, -2.1), (.2, .2)), ((-1, -2), (.2, .4))]:
            self.paired_forecast(10.30, change, prob)
            self.assertFalse(self.rebalance(True)["sell_plan"])
        for field, value in (("batch_key", "mixed"), ("created_at", DAY+"T12:00:00+08:00"),
                             ("target_date", "2026-12-31"), ("base_close", 11), ("up_probability", None)):
            self.paired_forecast(10.30)
            self.db.execute(f"UPDATE predictions SET {field}=? WHERE horizon_days=1", (value,))
            self.db.commit()
            self.assertFalse(self.rebalance(True)["sell_plan"], field)

    def test_no_forecast_sales_on_frozen_or_negative_net(self):
        self.hold(10.02)
        self.paired_forecast(10.02)
        self.assertFalse(self.rebalance(True)["sell_plan"])
        self.hold(10.30, locked=True)
        self.paired_forecast(10.30)
        # Only the original 1000 are sellable.
        self.assertEqual(self.rebalance(True)["sell_plan"][0]["qty"], 500)
        self.db.execute("UPDATE paper_positions SET available_qty=0,locked_today_qty=total_qty")
        self.db.commit()
        self.assertFalse(self.rebalance(True)["sell_plan"])

    def test_forecast_reduction_independent_of_entry_gate_never_weakens_stop(self):
        self.hold(10.30)
        self.paired_forecast(10.30)
        self.validation.update(grade="D", passed=False)
        res = self.rebalance(True)
        self.assert_locked(res)
        self.assertEqual(res["sell_plan"][0]["qty"], 500)
        self.db.execute("UPDATE paper_positions SET stop_loss_price=10.4")
        self.db.commit()
        res = self.rebalance()
        self.assertEqual([o["qty"] for o in res["executed_orders"]], [1000])
        self.assertIn("L1", res["sell_plan"][0]["reason"])
