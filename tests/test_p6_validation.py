import hashlib
import json
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

from backend import backtest_engine as bt, strategy_lab as lab, rd_agent_service as rd
from backend.prediction_quality import quality_report
from backend.trading_calendar import CST


class WindowTests(unittest.TestCase):
    def setUp(self):
        dates = pd.bdate_range("2024-01-01", periods=200)
        symbols = list("abcdefgh")
        rng = np.random.default_rng(6)
        prices = pd.DataFrame(rng.uniform(99, 101, (200, 8)), dates, symbols)
        self.scores = prices.copy()
        self.panel = dict(dates=dates, symbols=symbols, close=prices, open=prices, next_open=prices.shift(-1),
                          exit_open=prices.shift(-6), net_fwd=prices.shift(-6)/prices.shift(-1)-1,
                          cost_rate=dict.fromkeys(symbols, .003), unbuyable=prices < 0)

    def evaluate(self):
        return bt._evaluate_score_three_vaults(self.scores, self.panel, 5, 3, n_perms=50)[0]

    def test_holdout_cannot_change_oos_or_training(self):
        before = self.evaluate()
        w = before["validation_windows"]
        self.assertEqual(w["permutation_days"], 44)
        self.assertEqual(w["train"]["ic_days"], 104)
        self.assertLess(w["oos"]["last_exit"], w["holdout"]["start"])
        self.assertLess(before["curve"]["dates"][-1], before["holdout_curve"]["dates"][0])
        self.panel["net_fwd"].iloc[154:] *= -1
        self.panel["net_fwd"].iloc[104:110] *= -1
        self.panel["exit_open"].iloc[154:] *= 1.05
        after = self.evaluate()
        for key in ("is_rank_ic", "oos_rank_ic", "oos_icir", "oos_excess_ann_return_pct",
                    "oos_sharpe", "curve", "perm_p_value", "dsr_prob"):
            self.assertEqual(before[key], after[key], key)
        self.assertNotEqual(before["holdout_ann_return_pct"], after["holdout_ann_return_pct"])
        self.assertNotEqual(before["holdout_rank_ic"], after["holdout_rank_ic"])

    def test_no_hindsight_replacement_of_untradable_top_pick(self):
        first = self.scores.iloc[0].idxmax()
        self.panel["unbuyable"].loc[self.scores.index[0],first] = True
        for policy in (None, bt.PortfolioPolicy()):
            stats, excess = bt._simulate_slice_portfolio(self.scores, self.panel, 0, 7, 5, 1, policy=policy)
            self.assertEqual(stats["curve"]["strategy_nav"], [1., 1.])
            bench = (self.panel["exit_open"].iloc[0] / self.panel["next_open"].iloc[0] - 1).mean()
            self.assertAlmostEqual(excess[0], -bench)
        self.panel["unbuyable"].loc[self.scores.index[0],first] = False
        self.panel["exit_open"].loc[self.scores.index[0],first] = np.nan
        with self.assertRaisesRegex(ValueError, "退出行情"):
            bt._simulate_slice_portfolio(self.scores, self.panel, 0, 7, 5, 1)

    def test_factor_checks_do_not_see_holdout_or_forgive_prolonged_decay(self):
        pre = rd._compute_factor_health(self.scores)
        self.scores.iloc[160:] = np.nan
        self.assertEqual(pre, rd._compute_factor_health(self.scores))
        weak = np.r_[np.full(100, .3), np.full(40, -.1)]
        self.assertEqual(bt.factor_evidence(weak)["status"], "weak")
        self.assertEqual(bt.factor_evidence(weak[:-20])["status"], "mixed")
        self.assertEqual(bt.factor_evidence(weak[-39:])["status"], "insufficient")
        ic = np.column_stack([weak, np.tile([.05, .1], 70)])
        self.assertEqual(bt._compute_causal_icir_weights_arr(ic)[0], 0.)
        self.assertGreater(bt._compute_causal_icir_weights_arr(ic, adaptive=False)[0], 0.)
        self.assertFalse(bt._compute_causal_icir_weights_arr(ic[:, :1]).any())


class MonitorTests(unittest.TestCase):
    def test_pause_requires_new_settlements_and_matching_identity(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(lab, "LAB_PATH", Path(tmp)/"test.db"))
        seeds = [hashlib.sha256(f["code"].encode()).hexdigest() for f in lab.SEED_FACTORS]
        snapshot = json.dumps({"baskets":{}, "versions":{"active":["x"],"seed":seeds,"protocol":lab.PROTOCOL}})
        def add(i, value):
            outcome = json.dumps(dict(seed=0.,icir=value,prism_moe=.01,lgbm=.01,control=0.))
            with closing(lab._connect()) as conn, conn:
                conn.execute("INSERT INTO strategy_pairs VALUES ('ashare_peer',5,?,'b','c','d',?,?,'e')",
                             (f"{i:02}", snapshot, outcome))

        def paused(horizon=5, model="icir", code="x"):
            return lab.entry_monitor("ashare_peer", horizon, model, [{"code_hash":code}])["paused"]

        for i in range(6):
            add(i, -.01)
        self.assertFalse(paused())
        add(6, -.01)
        self.assertTrue(paused())
        self.assertFalse(paused(10))
        self.assertFalse(paused(model="lgbm"))
        self.assertFalse(paused(code="other"))
        add(7, .03)
        add(8, .02)
        self.assertTrue(paused())
        self.assertTrue(paused())
        add(9, -.01)
        self.assertFalse(paused())


class PredictionTests(unittest.TestCase):
    def test_batch_lock_saves_prediction_metadata_without_changing_raw_direction(self):
        from backend.kronos_service import KronosService
        service = KronosService()
        item = dict(horizon_days=1,target_date="2026-12-15",direction="bullish",expected_return_pct=2.,
                    up_probability=.7,support_price=9.,resistance_price=12.,confidence="medium",rationale="test",
                    p10_return_pct=-2,p90_return_pct=3,calibration={"active":True,"revision":"v"})
        result = dict(symbol="600519", canonical_key="XSHG:600519", name="test", fallback_bar=False,
                      base_date="2026-12-14",base_close=10.,sample_count=12,horizons=[item])
        with patch.object(service,"forecast_multi_horizon",return_value=result), \
                patch("backend.review_db.record_prediction",return_value={"id":1}) as save:
            service.batch_forecast_watchlist(symbols=["600519"], horizons=[1])
        locked = save.call_args.args[0]
        self.assertEqual(locked["direction"], "bullish")
        self.assertEqual(locked["global_context"]["p10"], -2)
        self.assertEqual(locked["global_context"]["calibration"]["revision"], "v")

    def test_direction_calls_and_interval_coverage_do_not_mix(self):
        ctx = dict(schema="kronos-lock-v1", p10=-1, p90=1,
                   calibration=dict(active=True, revision="v", calibrated_direction="bullish",
                                    calibrated_up_probability=.8, calibrated_expected_return_pct=1))
        row = dict(id=1, source_engine="Kronos-GPU", horizon_days=1, symbol="A", base_date="2026-12-14",
                   target_date="2026-12-15", actual_date="2026-12-15", created_at="2026-12-14T16:00:00+08:00",
                   settled_at="2026-12-15T16:00:00+08:00", direction="bearish", status="settled",
                   expected_return_pct=-1, up_probability=.1, actual_return_pct=2,
                   global_context_json=json.dumps(ctx))
        rows = [row, dict(row,id=2,symbol="B",direction="neutral",actual_return_pct=.3,global_context_json=None),
                dict(row,id=3,status="pending"),dict(row,id=4,symbol="C",actual_date="2026-12-16"),
                dict(row,id=5,symbol="D",created_at="2026-12-14T10:00:00+08:00"),dict(row,id=6)]
        report, = quality_report(rows,datetime(2026,12,16,17,tzinfo=CST))
        self.assertEqual(report["excluded"], 3)
        self.assertEqual(report["raw"]["samples"],2)
        self.assertEqual(report["raw"]["days"],1)
        self.assertEqual(report["raw"]["coverage_pct"],50)
        self.assertEqual(report["raw"]["direction_pct"],0)
        self.assertEqual(report["interval_n"],1)
        self.assertEqual(report["interval_pct"],0)
        self.assertEqual(report["paired_raw"]["mae"],3)
        self.assertEqual(report["adjusted"]["mae"],1)
        self.assertEqual(report["adjusted"]["direction_pct"],100)
        self.assertEqual(report["adjusted"]["brier"],.04)
