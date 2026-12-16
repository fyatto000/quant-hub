import copy
from datetime import datetime, timedelta
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

from backend import backtest_engine as bt, pipeline_audit as audit, system_ops as ops
from backend.trading_calendar import CST


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 15, 16, tzinfo=CST)
        self.clock = self.enterContext(patch.object(ops, "datetime"))
        self.clock.now.return_value = self.now
        self.cfg = copy.deepcopy(ops.DEFAULT_SCHEDULER_CFG)
        self.cfg.update(enabled=True, tasks=dict.fromkeys(ops.TASK_KEYS, True))
        self.enterContext(patch.object(ops, "_read_meta_json", side_effect=lambda *_: copy.deepcopy(self.cfg)))
        self.enterContext(patch.object(ops, "_write_meta_json",
                                       side_effect=lambda _, d: self.cfg.update(copy.deepcopy(d))))
        def stub(target, result):
            return self.enterContext(patch(target, return_value=result))
        self.quality = stub("backend.market_quality.scheduled", {"blocked": 1})
        self.research = stub("backend.rd_agent_service.run_daily_research", {"decision": "ok"})
        self.compare = stub("backend.strategy_lab.scheduled_comparison", {"action": "ok"})
        self.shadow = stub("backend.shadow_lab.run_shadow", {"action": "ok"})
        self.mark = stub("backend.system_ops._run_paper_mtm_all", {"stale_count": 0})
        self.scan = stub("backend.system_ops.scan_monitor_rules", {"triggered_count": 0})
        self.backup = stub("backend.system_ops.create_db_backup", {"filename": "test.db"})
        self.settle = stub("backend.system_ops.settle_due_predictions", {"skipped_count": 0})
        self.weights = stub("backend.system_ops.evolve_meta_weights", {"unresolved_count": 0})
        self.sentiment = stub("backend.system_ops.fetch_and_save_daily_sentiment", {"limits_reconciled": 1})

    def run_at(self, minutes):
        self.clock.now.return_value = self.now + timedelta(minutes=minutes)
        return ops.run_after_close_pipeline(trigger="scheduled")["result"]

    def test_partial_failure_skips_dependent_steps_and_resumes_only_failed_work(self):
        first = self.run_at(0)
        self.assertEqual(first["fail_count"], 4)
        self.assertEqual(first["blocked_count"], 3)
        self.assertEqual(set(first["included"]), audit.COVERED)
        self.assertEqual(first["steps"]["daily_evolution"]["blocked_by"], ["market_quality"])
        self.assertIsNone(self.cfg["last_run_date"])
        self.assertIn("16:05", first["retry_at"])
        self.assertEqual(first, self.run_at(4))
        self.research.assert_not_called()
        self.quality.return_value = {"blocked": 0, "single": 3}
        retry = self.run_at(5)
        self.assertEqual(retry["fail_count"], 0)
        self.assertEqual(retry["reused_count"], 3)
        self.assertEqual(self.cfg["last_run_date"], "2026-12-15")
        self.assertIsNone(self.cfg["scheduled_progress"])
        self.run_at(35)
        for call in (self.scan, self.backup, self.mark, self.research, self.compare, self.shadow):
            call.assert_called_once()
        for call in (self.settle, self.weights, self.sentiment):
            call.assert_not_called()
        self.assertEqual(self.quality.call_count, 2)

    def test_retries_bounded_and_no_duplicate_side_effects(self):
        self.scan.side_effect = RuntimeError("delivery uncertain")
        self.backup.side_effect = ValueError("backup failed")
        self.run_at(0)
        self.assertIn("16:20", self.run_at(5)["retry_at"])
        self.assertIsNone(self.run_at(20)["retry_at"])
        self.run_at(40)
        self.assertEqual(self.quality.call_count, 3)
        self.assertFalse(audit.due(self.cfg, self.now + timedelta(hours=1)))
        self.assertTrue(audit.due(self.cfg, self.now + timedelta(days=1)))
        self.assertIsNone(self.cfg["last_run_date"])
        self.scan.assert_called_once()
        self.backup.assert_called_once()

    def test_skipped_reviews_and_unsettled_weights_are_not_successes(self):
        self.settle.return_value = {"skipped_count": 2}
        selected = ["settle_review", "meta_evolve"]
        report = ops.run_after_close_pipeline(selected)["result"]
        self.assertEqual(report["fail_count"], 2)
        self.weights.assert_not_called()
        self.settle.return_value = {"skipped_count": 0}
        self.weights.return_value = {"unresolved_count": 1}
        report = ops.run_after_close_pipeline(selected)["result"]
        self.assertEqual(report["fail_count"], 1)
        self.assertIn("未确认", report["steps"]["meta_evolve"]["error"])
        self.assertIsNone(self.cfg["last_run_date"])

    def test_manual_quality_does_not_consume_scheduled_run(self):
        report = ops.run_after_close_pipeline(["market_quality"])["result"]
        self.assertEqual(report["fail_count"], 1)
        self.assertIsNone(self.cfg["scheduled_progress"])
        self.assertTrue(audit.due(self.cfg, self.now))

    def test_cross_midnight_retry_is_cancelled(self):
        self.assertIsNone(audit.checkpoint("2026-12-15", self.now.replace(hour=23, minute=58),
                                           1, {"market_quality": {"ok":False}})["retry_at"])

    def test_failure_of_research_holds_new_signals_until_recovered(self):
        self.quality.return_value = {"blocked": 0}
        self.research.side_effect = RuntimeError("partial research")
        self.assertEqual(self.run_at(0)["blocked_count"], 2)
        self.shadow.assert_not_called()
        self.research.side_effect = None
        self.assertEqual(self.run_at(5)["fail_count"], 0)
        self.quality.assert_called_once()
        self.compare.assert_called_once()
        self.shadow.assert_called_once()


class ComparisonTests(unittest.TestCase):
    def test_only_due_horizons_train_and_share_a_single_pool(self):
        from backend import strategy_lab as lab
        clock = self.enterContext(patch.object(lab, "datetime"))
        clock.now.return_value = datetime(2026, 12, 15, 16, tzinfo=CST)
        future = dict(signal="2026-12-14", due="2026-12-16")
        due = dict(signal="2026-12-08", due="2026-12-15")
        with patch.object(lab, "get_history", side_effect=[future, future, due, future, due, due]), \
             patch.object(lab, "load_pool_frames") as load, \
             patch.object(lab, "run_comparison", return_value={"history": {"action": "done"}}) as compare:
            lab.scheduled_comparison()
            load.assert_not_called()
            compare.assert_not_called()
            lab.scheduled_comparison()
            compare.assert_called_once_with(horizon=5, track=True, _loaded=load.return_value)
            lab.scheduled_comparison()
            self.assertEqual(load.call_count, 2)
            self.assertEqual([c.kwargs["horizon"] for c in compare.call_args_list], [5, 5, 10])


class TimeIsolationTests(unittest.TestCase):
    def test_walk_forward_reuses_final_fit_and_excludes_unsettled_labels(self):
        dates = pd.bdate_range("2026-01-05", periods=61)
        x = pd.DataFrame(np.ones((61, 5)), index=dates, columns=list("ABCDE"))
        panel = dict(net_fwd=x, symbols=list(x.columns), dates=dates)
        with patch.object(bt, "_new_lgbm") as new:
            model = new.return_value
            model.feature_importances_ = np.array([1.])
            model.predict.side_effect = lambda rows: np.full(len(rows), 2.)
            scores, _ = bt._build_lgbm_walk_forward_scores({"x": x}, panel, 40, 5)
            self.assertEqual(new.call_count, 2)
            self.assertEqual([len(c.args[1]) for c in model.fit.call_args_list], [35*5, 55*5])
            self.assertTrue((scores.iloc[40:] == 2).all().all())


    def test_later_labels_do_not_change_training_period_scores(self):
        dates = pd.bdate_range("2026-01-05", periods=110)
        a = pd.DataFrame(np.ones((110, 3)), index=dates, columns=list("ABC"))
        panel = dict(close=a*10, symbols=list(a.columns), dates=dates)
        matrices = {"x": a, "y": -a}
        ic = {"x": pd.Series([.2, .1]*55,index=dates), "y": pd.Series([-.2, -.1]*55,index=dates)}
        changed = {k: v.copy() for k, v in ic.items()}
        changed["x"].iloc[35:] = -.9
        changed["y"].iloc[35:] = .9
        for fn, kwargs in ((bt._build_icir_scores, {}), (bt._build_icir_scores, {"use_factor_momentum":False}),
                           (bt._build_prism_moe_scores, {"use_cached_sentiment":False})):
            before = fn(matrices, ic, panel, 80, 5, **kwargs)[0]
            after = fn(matrices, changed, panel, 80, 5, **kwargs)[0]
            pd.testing.assert_frame_equal(before.iloc[:41], after.iloc[:41])
            self.assertFalse(before.iloc[80:].equals(after.iloc[80:]))
            fast = fn(matrices, ic, panel, 80, 5, score_training=False, **kwargs)[0]
            pd.testing.assert_frame_equal(before.iloc[80:], fast.iloc[80:])

    def test_cached_sentiment_has_both_market_and_observation_cutoffs(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(tmp)/"test.db"
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE market_sentiment_daily(trade_date,cycle_stage,fetched_at)")
        db.executemany("INSERT INTO market_sentiment_daily VALUES (?,?,?)", [
            ("2026-12-14", "available", "2026-12-14T16:00"),
            ("2026-12-15", "backfilled", "2026-12-16T09:00"),
            ("2026-12-16", "future", "2026-12-16T16:00")])
        db.commit()
        db.close()
        with patch.object(bt,"DB_PATH",path):
            self.assertEqual(bt._read_cached_sentiment_cycle(pd.Timestamp("2026-12-15")), ("available","2026-12-14"))
            self.assertEqual(bt._read_cached_sentiment_cycle(pd.Timestamp("2026-12-13")), (None,None))
            self.assertEqual(bt._read_cached_sentiment_cycle(pd.Timestamp("2026-12-22")), (None,None))
