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
            dict(symbol=sym, updated_ts=time.time(), source="test", industry="同行业", has_risk_flag=False)
            for sym in (SYM, OTHER)
        ])
        self.validation = dict(grade="B", passed=True, reasons=[])
        self.pick = dict(canonical_key=SYM, name="测试", last_close=10, last_date=DAY,
                         rank=1, score=0.8, ret_5d_pct=1, ann_vol_20d_pct=15.)
        self.screen = dict(as_of_date=DAY, model_type="prism_moe", pool_id="ashare_core",
                           market_risk=dict(regime="choppy_neutral", ann_vol_pct=15., above_ma20_pct=50.),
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

    def test_conflict_blocks_rank_rotation_but_not_independent_stop(self):
        self.hold(8., OTHER)
        with patch("backend.market_quality._read", return_value={
                "day": DAY, "checks": {SYM: {"conflict": True}}}):
            result = self.rebalance()
        self.assert_locked(result)
        self.assertIn("行情冲突", "".join(result["execution_gate"]["reasons"]))
        self.assertEqual([o["side"] for o in result["executed_orders"]], ["sell"])

    def test_conflicted_holding_never_triggers_an_automatic_stop(self):
        self.hold(8., OTHER)
        with patch("backend.market_quality._read", return_value={
                "day": DAY, "checks": {OTHER: {"conflict": True}}}):
            result = self.rebalance()
            self.assert_locked(result)
            self.assertEqual(result["executed_orders"], [])
            with self.assertRaisesRegex(ValueError, "行情冲突"):
                paper.place_paper_order(1, OTHER, "sell", 100, price=8., source="auto_quant")

    def test_stale_mark_retries_once_and_only_uses_refreshed_price(self):
        self.hold(10.)
        old = pd.DataFrame([dict(date="2026-12-14", high=10., close=7.)])
        fresh = pd.DataFrame([dict(date=DAY, high=10.5, close=10.2)])
        with patch.object(paper, "fetch_daily_ohlcv", side_effect=[(None, None, old), (None, None, fresh)]) as get:
            marked = paper.mark_to_market(1, expected_trade_date=DAY, force_refresh=False)
            self.assertEqual([c.kwargs["force_refresh"] for c in get.call_args_list], [False, True])
            self.assertAlmostEqual(marked["snapshot"]["positions"][0]["last_price"], 10.2)
            self.assertFalse(marked["risk_alerts"])

    def test_intraday_forced_mark_retries_without_certifying_fallback_bars(self):
        self.hold(10.)
        stale = pd.DataFrame([dict(date=DAY, high=10., close=7.)])
        stale.attrs["fallback_bar"] = True
        fresh = pd.DataFrame([dict(date=DAY, high=10.5, close=10.2)])
        kwargs = dict(force_refresh=True, expected_trade_date=DAY, retry_intraday=True)
        with patch.object(paper, "fetch_daily_ohlcv", side_effect=[OSError(),(None,None,fresh)]):
            self.assertEqual(paper.mark_to_market(1, **kwargs)["refreshed_symbols"], [SYM])
        with patch.object(paper, "fetch_daily_ohlcv", return_value=(None,None,stale)) as get:
            marked = paper.mark_to_market(1, **kwargs)
            self.assertEqual(get.call_count, 2)
            self.assertFalse(marked["refreshed_symbols"])
            self.assertFalse(marked["risk_alerts"])

    def test_peak_ignores_buy_day_high_and_stale_auto_stop(self):
        self.hold(10.2, locked=True)
        bars = pd.DataFrame([dict(date=DAY, high=15., close=10.2)])
        with patch.object(paper, "fetch_daily_ohlcv", return_value=(None, None, bars)):
            marked = paper.mark_to_market(1, expected_trade_date=DAY)
            self.assertAlmostEqual(marked["snapshot"]["positions"][0]["peak_price"], 10.2)
            bars["close"] = 7.
            bars.attrs["fallback_bar"] = True
            stale = paper.mark_to_market(1, auto_stop_loss=True)
            self.assertEqual(stale["refreshed_symbols"], [])
            self.assertFalse(stale["risk_alerts"])

    def test_frozen_strategy_pause_blocks_entries_but_not_stop(self):
        self.screen["active_factors"] = [{"name":"a", "code_hash":"x"}]
        self.hold(8., OTHER)
        with patch("backend.strategy_lab.entry_monitor", return_value={"paused":True,"status":"alert"}) as monitor:
            result = self.rebalance()
        self.assert_locked(result)
        self.assertIn("前瞻持续落后", "".join(result["execution_gate"]["reasons"]))
        self.assertEqual([o["side"] for o in result["executed_orders"]], ["sell"])
        self.assertEqual(monitor.call_args.args[:3], ("ashare_core",5,"prism_moe"))

    def test_failed_factor_cannot_silently_change_buy_model(self):
        self.screen["rejected_factors"] = [{"name":"failed","reason":"invalid"}]
        self.assert_locked(self.rebalance())

    def test_cost_limit_blocks_only_auto_entries_and_keeps_exits(self):
        paper.update_account_risk(1, {"max_roundtrip_bps": 10})
        with self.assertRaises(ValueError):
            paper.update_account_risk(1, {"max_roundtrip_bps": 0})
        self.hold(8., OTHER)
        preview = self.rebalance(True)
        self.assertFalse(preview["buy_plan"])
        self.assertIn("往返成本超限", "".join(preview["no_trade_reasons"]))
        rejected = preview["portfolio_risk"]["cost_rejections"]
        self.assertEqual(rejected[0]["symbol"], SYM)
        self.assertGreater(rejected[0]["roundtrip_bps"], 10)
        with self.assertRaisesRegex(ValueError, "往返"):
            paper.place_paper_order(1, SYM, "buy", 1000, price=10, source="auto_quant")
        result = self.rebalance()
        self.assertEqual([o["side"] for o in result["executed_orders"]], ["sell"])
        self.assertGreater(result["portfolio_risk"]["estimated_sell_cost"], 0)
        self.assertTrue(result["snapshot"]["performance"]["reconciled"])

    def test_cost_ceiling_inclusive_and_audit_keeps_weights(self):
        self.screen.update(weight_method="adaptive-icir-v2", active_factors=[{"name":"a", "weight_pct":100, "weight_raw":1.0}])
        cap = self.rebalance(True)["buy_plan"][0]["roundtrip_bps"]
        paper.update_account_risk(1, {"max_roundtrip_bps": cap})
        result = self.rebalance()
        self.assertTrue(result["executed_orders"])
        audit = result["snapshot"]["recent_rebalances"][0]
        self.assertEqual(audit["weight_method"], "adaptive-icir-v2")
        self.assertEqual(audit["factor_weights_pct"], {"a":100})
        plan = self.db.execute("SELECT plan_json FROM paper_rebalance_audit WHERE id=?", (audit["id"],)).fetchone()
        self.assertEqual(json.loads(plan[0])["factor_weights"], {"a":1.})

    def test_cost_agrees_with_fills_and_accounts_are_independent(self):
        from backend.performance import roundtrip
        account = paper.get_account_snapshot(1)["account"]
        stock = roundtrip(10, 100, account, False)
        etf = roundtrip(10, 100, account, True)
        self.assertEqual(stock["roundtrip_cost"] - etf["roundtrip_cost"], .5)
        self.assertGreater(etf["roundtrip_bps"], 100)
        self.hold(10.)
        sale = paper.place_paper_order(1, SYM, "sell", 1000, price=10)
        stats = sale["snapshot"]["performance"]
        self.assertEqual(stats["total"]["net"], -roundtrip(10, 1000, account, False)["roundtrip_cost"])
        other = paper.create_paper_account("Other")["id"]
        self.assertFalse(paper.get_account_snapshot(other)["performance"]["sources"])

    def test_mixed_entries_exit_pro_rata_across_sources(self):
        run = self.rebalance()
        plan = run["buy_plan"][0]
        auto = run["executed_orders"][0]
        self.assertEqual(plan["cash_required"], -auto["net_amount"])
        self.assertEqual(run["snapshot"]["performance"]["sources"][0]["key"], "prism_moe")
        paper.place_paper_order(1, SYM, "buy", 1000, price=10)
        self.db.execute("UPDATE paper_positions SET last_buy_date='2026-12-14'")
        self.db.commit()
        sale = paper.place_paper_order(1, SYM, "sell", 1000, price=11)
        report = sale["snapshot"]["performance"]
        self.assertTrue(report["reconciled"])
        split = {r["key"]:r for r in report["sources"]}
        self.assertEqual(set(split), {"manual", "prism_moe"})
        share = 1000 / (auto["qty"] + 1000)
        self.assertAlmostEqual(split["manual"]["tax"], sale["order"]["tax"] * share, delta=.0051)
        self.assertAlmostEqual(split["manual"]["realized"], (sale["order"]["net_amount"] - 10010.) * share, delta=.0051)
        total = report["total"]
        self.assertEqual(total, {k:report["symbols"][0][k] for k in total})
        self.assertAlmostEqual(total["net"], total["price_pnl"] - total["cost"], places=2)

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

    def adaptive(self, dry=True, trim=False, **kwargs):
        return paper.run_auto_quant_rebalance(1, pool_id="ashare_core", dry_run=dry, trim_excess=trim,
                                              rebalance_mode="adaptive", **kwargs)

    def large_holding(self, qty=20000, locked=False):
        paper.place_paper_order(1, SYM, "buy", qty, price=10, stop_loss_price=8)
        if not locked:
            self.db.execute("UPDATE paper_positions SET last_buy_date='2026-12-14'")
            self.db.commit()
        self.bars[SYM] = (10, DAY)

    def second_pick(self):
        self.screen["all_ranks"][OTHER] = dict(rank=2, score=.7)
        self.screen["top_picks"].append(dict(self.pick, canonical_key=OTHER, rank=2, score=.7))

    def test_adaptive_requires_agreement_and_low_volatility(self):
        self.sent.update(cycle_stage="主升发酵", sentiment_score=68.)
        self.assertEqual(self.adaptive()["rebalance_mode"], "balanced")
        self.screen["market_risk"]["regime"] = "trend_bull"
        result = self.adaptive()
        self.assertEqual((result["rebalance_mode"], result["target_total_pct"]), ("active_rotation", 80))
        self.screen["market_risk"]["ann_vol_pct"] = 36.
        result = self.adaptive()
        self.assertEqual((result["rebalance_mode"], result["target_total_pct"]), ("balanced", 40))
        self.screen["market_risk"].update(regime="defense_bear", ann_vol_pct=12.)
        self.assertEqual(self.adaptive()["target_total_pct"], 35)

    def test_sector_budget_includes_sibling_orders_and_holds(self):
        self.second_pick()
        self.large_holding(12000)
        preview = self.adaptive(industry_neutralize=False)
        orders = preview["buy_plan"]
        self.assertTrue(orders)
        self.assertLessEqual(sum(o["est_amount"] for o in orders) + 120000, 300000)
        run = self.adaptive(False, industry_neutralize=False)
        self.assertEqual(run["buy_plan"], orders)
        self.assertEqual(run["blocked"], [])
        self.assertLessEqual(run["snapshot"]["summary"]["position_pct"], 30.)
        self.assertEqual(run["portfolio_risk"], run["snapshot"]["recent_rebalances"][0]["portfolio_risk"])
        self.assertEqual(self.adaptive()["buy_plan"], [])

    def test_two_industries_and_vol_scale(self):
        self.second_pick()
        self.fund.return_value.loc[1,"industry"] = "其他行业"
        self.pick["ann_vol_20d_pct"] = 36.
        plan = self.adaptive()
        self.assertEqual(len(plan["buy_plan"]), 2)
        first, second = plan["buy_plan"]
        self.assertEqual(first["vol_scale"], .5)
        self.assertLessEqual(first["qty"], second["qty"] / 2 + 100)
        plan = self.adaptive(False)
        self.assertEqual(len(plan["executed_orders"]), 2)

    def test_pause_survives_repeated_nav_refresh_and_preserves_stop(self):
        self.hold(8)
        self.db.execute("UPDATE paper_accounts SET cash=1200000")
        paper.get_account_snapshot(1)
        self.db.execute("UPDATE paper_accounts SET cash=990000")
        for _ in range(2):
            plan = self.adaptive()
            self.assertTrue(plan["portfolio_risk"]["paused"])
            self.assert_locked(plan)
            self.assertGreater(plan["portfolio_risk"]["drawdown_pct"], 10.)
        result = self.adaptive(False)
        self.assertEqual([o["side"] for o in result["executed_orders"]], ["sell"])

    def test_half_drawdown_threshold_cuts_budget_and_partial_settings_persist(self):
        paper.update_account_risk(1, {"max_industry_pct": 21})
        account = paper.update_account_risk(1, {"drawdown_pause_pct": 8})
        self.assertEqual(account["max_industry_pct"], 21)
        self.db.execute("UPDATE paper_accounts SET cash=960000")
        self.assertEqual(self.adaptive()["target_total_pct"], 32.5)
        self.db.execute("UPDATE paper_accounts SET cash=920000")
        self.assert_locked(self.adaptive())
        self.assertFalse(paper.reset_paper_account(1)["summary"]["max_drawdown_pct"])

    def test_optional_trim_respects_validation_independence_once_per_day(self):
        self.large_holding()
        paper.update_account_risk(1, {"max_industry_pct": 10})
        self.validation.update(grade="D", passed=False)
        self.assertFalse(self.adaptive()["sell_plan"])
        preview = self.adaptive(trim=True)
        self.assertTrue(preview["portfolio_risk"]["trimmed"])
        self.assertIn("组合降险", preview["sell_plan"][0]["reason"])
        self.assertEqual(len(preview["snapshot"]["orders"]), 1)
        result = self.adaptive(False, True)
        self.assertEqual(result["sell_plan"], preview["sell_plan"])
        self.assertEqual(len(result["executed_orders"]), 1)
        self.assert_locked(result)
        self.assertEqual(self.adaptive(False, True)["executed_orders"], [])

    def test_trim_residual_only_and_no_stack_with_take_profit(self):
        self.large_holding()
        paper.update_account_risk(1, {"max_industry_pct": 10})
        self.bars[SYM] = (12, DAY)
        result = self.adaptive(False, True)
        self.assertEqual(len(result["executed_orders"]), 1)
        sell = result["sell_plan"][0]
        self.assertIn("L4", sell["reason"])
        self.assertIn("组合降险", sell["reason"])
        self.assertLess(sell["qty"], 12000)
        self.assertGreater(sell["qty"], 10000)

    def test_locked_and_missing_inputs_never_force_trim(self):
        self.large_holding(locked=True)
        paper.update_account_risk(1, {"max_industry_pct": 5})
        self.assertFalse(self.adaptive(trim=True)["sell_plan"])
        self.db.execute("UPDATE paper_positions SET last_buy_date='2026-12-14'")
        for field, val in [("ann_vol_pct", None), ("ann_vol_pct", float("nan")), ("regime", "")]:
            with patch.dict(self.screen["market_risk"], {field: val}):
                result = self.adaptive(trim=True)
                self.assert_locked(result)
                self.assertFalse(result["sell_plan"])
        self.fund.return_value.loc[0,"industry"] = ""
        result = self.adaptive(trim=True)
        self.assert_locked(result)
        self.assertFalse(result["sell_plan"])

    def test_unknown_or_flagged_candidates_excluded_even_without_neutralization(self):
        self.fund.return_value["industry"] = ""
        self.assertFalse(self.adaptive(industry_neutralize=False)["buy_plan"])
        self.fund.return_value["industry"] = "test"
        self.fund.return_value["has_risk_flag"] = True
        self.assertFalse(self.adaptive()["buy_plan"])

    def test_execution_rechecks_budget_under_lock(self):
        original = paper.place_paper_order
        def tighten(**kwargs):
            paper.update_account_risk(1, {"max_industry_pct": 5})
            return original(**kwargs)
        with patch.object(paper, "place_paper_order", side_effect=tighten):
            res = self.adaptive(False)
        self.assertFalse(res["executed_orders"])
        self.assertIn("风控设置", res["blocked"][0]["detail"])

    def test_equity_cap_can_trigger_trim_without_sector_excess(self):
        self.large_holding()
        self.screen["market_risk"]["ann_vol_pct"] = 90.0
        preview = self.adaptive(trim=True)
        self.assertAlmostEqual(preview["target_total_pct"], 13.)
        self.assertFalse(preview["buy_plan"])
        self.assertIn("组合超限", preview["sell_plan"][0]["reason"])
        self.assertLessEqual(preview["portfolio_risk"]["projected_pct"], 13.1)

    def test_etfs_are_one_group_and_need_no_stock_classification(self):
        from backend.portfolio_risk import ETF_GROUP, classifications
        groups, flags = classifications({"XSHG:510300", "XSHE:159915"})
        self.assertEqual(set(groups.values()), {ETF_GROUP})
        self.assertFalse(flags)
        self.fund.assert_not_called()

    def test_check_buy_includes_fee_and_sibling_fills(self):
        from backend.portfolio_risk import check_buy
        guard = dict(groups={SYM:"银行", OTHER:"银行"}, peak=100000., target_pct=75., drawdown_pct=0.)
        account = dict(cash=80000, drawdown_pause_pct=10, max_industry_pct=30, max_single_pct=25)
        book = [dict(canonical_key=OTHER, total_qty=2000, last_price=10)]
        check_buy(guard, account, book, SYM, 900, 10, 9005, 100000)
        with self.assertRaisesRegex(ValueError, "行业"):
            check_buy(guard, account, book, SYM, 1000, 10, 10005, 100000)
        with self.assertRaisesRegex(ValueError, "回撤"):
            check_buy(guard, account, book, SYM, 900, 10, 9005, 120000)

    def test_short_history_cannot_supply_market_budget(self):
        panel = {"close": pd.DataFrame([[10.]*10]*20)}
        self.assertEqual(backtest_engine._market_risk(panel), {})
