import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

from backend import backtest_engine as bt, data_providers, quant_universe as qu
from backend import fundamentals_store as funds, strategy_lab as lab, system_ops
from backend.trading_calendar import CST


class StrategyTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(lab, "LAB_PATH", directory / "lab.db"))
        self.dates = pd.bdate_range("2026-12-01", periods=14)
        self.symbols = list("abcdef")
        data = pd.DataFrame(100., index=self.dates, columns=self.symbols)
        self.panel = {"dates": self.dates, "open": data.copy(), "close": data.copy(),
                      "cost_rate": {s: 0.003 for s in self.symbols}}
        self.scores = {m: data.copy() for m in lab.MODELS}
        self.scores["icir"]["f"] = 200.
        self.snapshot = {"baskets": lab._basket(self.scores, self.panel, 0),
                         "versions": {"seed": ["a"], "active": ["b"]}}

    def track(self, i):
        panel = dict(self.panel, dates=self.dates[:i+1])
        now = datetime.combine(self.dates[i].date(), datetime.min.time(), CST).replace(hour=16)
        return lab._track("ashare_peer", 5, panel, self.snapshot, now)

    def test_frozen_control_separates_weight_change_and_preserves_legacy(self):
        self.track(0)
        self.snapshot["versions"]["protocol"] = "paired-v2"
        self.snapshot["control"] = self.snapshot["baskets"]["seed"]
        first = self.track(6)
        self.assertEqual(first["settled"], 1)
        self.assertEqual(first["health"]["icir"]["n"], 0)
        self.panel["open"].at[self.dates[12], "f"] = 110.
        self.snapshot["control"] = self.snapshot["baskets"]["icir"]
        nxt = self.track(12)
        self.assertEqual(nxt["evaluation"]["factors"]["mean_pp"], 0)
        self.assertAlmostEqual(nxt["evaluation"]["weighting"]["mean_pp"], 1.994, places=3)
        self.assertEqual(nxt["health"]["icir"]["n"], 1)
        self.assertEqual(nxt["health"]["icir"]["status"], "insufficient")

    def test_version_scoped_evaluation_and_health_recovery(self):
        def row(active, gap):
            return {"snapshot":json.dumps({"versions":{"seed":["a"],"active":[active],"protocol":"paired-v2"}}),
                    "outcome": None if gap is None else json.dumps(dict(seed=0., control=.002, icir=gap,
                                                                        prism_moe=.01, lgbm=0.))}
        rows = [row("a", -.02)] * 7
        report = lab._diagnostics(rows)
        self.assertFalse(report["evaluation"]["factors"]["n"])
        self.assertEqual(report["health"]["icir"]["status"], "alert")
        self.assertEqual(report["health"]["lgbm"]["status"], "normal")
        self.assertEqual(lab._diagnostics(rows[:-1])["health"]["icir"]["status"], "watch")
        self.assertEqual(lab._diagnostics(rows+[row("a", .10)])["health"]["icir"]["status"], "normal")
        self.assertEqual(lab._diagnostics(rows+[row("b", None)])["health"]["icir"]["n"], 0)
        result = lab._diagnostics(rows+[row("b", .01)])["evaluation"]
        self.assertEqual(result["factors"]["mean_pp"], .2)
        self.assertEqual(result["weighting"]["mean_pp"], .8)

    def test_rounding_keeps_displayed_weight_total_and_raw_inputs(self):
        weights = np.full(9, 1 / 9)
        shown = bt._display_weight_pct(weights)
        self.assertAlmostEqual(sum(shown), 100.)
        self.assertEqual(shown[0], 11.2)
        self.assertEqual(weights[0], 1 / 9)

    def test_adaptive_icir_caps_concentration_and_reacts_to_drift(self):
        noisy = np.tile([-.1, .2], 60)
        ic = np.column_stack([np.full(120, .1), noisy, noisy, -np.ones(120)])
        adaptive = bt._compute_causal_icir_weights_arr(ic)
        np.testing.assert_allclose(adaptive, [.35, .325, .325, 0.])
        self.assertGreater(bt._compute_causal_icir_weights_arr(ic, adaptive=False)[0], .99)
        drift = np.column_stack([np.repeat([.2, -.1], [80,40]), noisy])
        self.assertLess(bt._compute_causal_icir_weights_arr(drift)[0],
                        bt._compute_causal_icir_weights_arr(drift, adaptive=False)[0])
        np.testing.assert_allclose(bt._compute_causal_icir_weights_arr(ic * np.nan), np.full(4,.25))
        np.testing.assert_allclose(bt._compute_causal_icir_weights_arr(ic, False),
                                   bt._compute_causal_icir_weights_arr(ic, False, adaptive=False))

    def test_pool_is_fixed_and_unique(self):
        codes = [qu.parse_symbol(s).canonical_key for s in qu.get_pool_symbols("ashare_peer")]
        self.assertEqual(len(set(codes)), 60)
        self.assertEqual(len(codes), 60)
        self.assertLessEqual(set(qu.ASHARE_CORE_SYMBOLS), set(qu.ASHARE_PEER_SYMBOLS))
        self.assertFalse(system_ops.DEFAULT_SCHEDULER_CFG["tasks"]["strategy_comparison"])

    def test_refresh_preserves_first_snapshot_before_history_exists(self):
        path = lab.LAB_PATH.with_name("fundamentals.parquet")
        code = "XSHE:000568"
        def snapshot(industry):
            return {code: {"source": "fixture", "industry": industry, "symbol": code}}, {}
        with patch.object(funds.provider_registry, "fetch_fundamentals", side_effect=[snapshot("旧"), snapshot("新")]):
            funds.sync_pool_fundamentals(symbols=[code], store_path=path, force_refresh=True)
            history = path.with_suffix(".history.parquet")
            history.unlink()  # Simulate migration from a current-only store in the temporary directory.
            funds.sync_pool_fundamentals(symbols=[code], store_path=path, force_refresh=True)
            self.assertEqual(set(funds._read_raw_fundamentals(history)["industry"]), {"旧", "新"})

    def test_shenzhen_zero_is_a_valid_market_identifier(self):
        with patch.object(data_providers.httpx, "Client") as http:
            resp = http.return_value.__enter__.return_value.get.return_value
            resp.json.return_value = {"data": {"diff": [{"f13": 0, "f12": "000568", "f100": "白酒"}]}}
            result = data_providers._fetch_eastmoney_fundamentals_batch([qu.parse_symbol("000568")])
        self.assertEqual(result["XSHE:000568"]["industry"], "白酒")

    def test_blocked_top_pick_stays_cash_and_costs_apply(self):
        self.panel["open"].loc[self.dates[1], "a"] = 110
        self.panel["open"].loc[self.dates[6], "f"] = 150
        outcome = lab._returns(self.panel, self.snapshot["baskets"], self.dates[0], self.dates[1], self.dates[6])
        self.assertAlmostEqual(outcome["seed"], 0.8 * (0.9985 / 1.0015 - 1))
        self.assertGreater(outcome["icir"], outcome["seed"])

    def test_missing_exit_does_not_replace_position_or_settle_half_a_pair(self):
        self.track(0)
        self.panel["open"].loc[self.dates[6], "f"] = np.nan
        with self.assertRaises(ValueError):
            self.track(6)
        history = lab.get_history("ashare_peer", 5)
        self.assertEqual((history["pending"], history["settled"]), (1, 0))

    def test_duplicate_and_overlapping_snapshots_are_immutable(self):
        first = self.track(0)
        self.assertIsNone(first["factor_gap"])
        self.snapshot["baskets"]["icir"] = self.snapshot["baskets"]["seed"]
        self.assertEqual(self.track(0)["last_baskets"], first["last_baskets"])
        self.assertEqual(self.track(5)["signal"], first["signal"])
        self.panel["open"].loc[self.dates[6], "f"] = 110
        history = self.track(6)
        self.assertEqual((history["settled"], history["pending"], history["changed"]), (1, 1, 1))
        self.assertAlmostEqual(history["factor_gap"], 1.994, places=3)
        self.assertEqual(self.track(6)["factor_gap"], history["factor_gap"])
        self.assertEqual(lab.get_history("ashare_peer", 10)["pending"], 0)

    def test_scheduler_shares_one_snapshot_across_both_horizons(self):
        with patch.object(lab, "datetime") as clock, patch.object(lab, "load_pool_frames") as load, \
                patch.object(lab, "run_comparison", return_value={"history": {"action": "ok"}}) as compare:
            clock.now.return_value = datetime(2026, 12, 15, 16, tzinfo=CST)
            lab.scheduled_comparison()
            self.assertEqual([call.kwargs["horizon"] for call in compare.call_args_list], [5, 10])
            self.assertTrue(all(c.kwargs["track"] for c in compare.call_args_list))
            load.assert_called_once()

    def test_unknown_calendar_and_intraday_do_not_freeze(self):
        from backend import trading_calendar as tc
        panel = dict(self.panel, dates=pd.DatetimeIndex(["2026-12-31"]))
        with patch.dict(tc.CLOSURES, {2026: tc.CLOSURES[2026]}, clear=True):
            with self.assertRaises(ValueError):
                lab._track("ashare_peer", 5, panel, self.snapshot, datetime(2026, 12, 31, 14, tzinfo=CST))
            result = lab._track("ashare_peer", 5, panel, self.snapshot, datetime(2026, 12, 31, 16, tzinfo=CST))
            self.assertEqual(result["pending"], 0)

    def test_holdout_cannot_reselect_losing_candidate(self):
        panel = {"dates": pd.bdate_range("2026-01-01", periods=121)}
        first = dict(seed=0., icir=0.02, prism_moe=0.01, lgbm=0.)
        last = dict(seed=0., icir=-0.01, prism_moe=0.5, lgbm=0.)
        with patch.object(lab, "_basket", return_value={}), \
                patch.object(lab, "_returns", side_effect=[first]*16 + [last]*4):
            report = lab._compare(panel, {}, 0, 5)
        self.assertEqual(report["winner"], "icir")
        self.assertFalse(report["qualified"])
        self.assertEqual(report["rows"][1]["status"], "留出淘汰")
        self.assertEqual(report["rows"][2]["status"], "未入选")
        self.assertEqual(report["folds"][-1]["end"], str(panel["dates"][-1].date()))
        json.dumps(report, allow_nan=False)

    def test_icir_excludes_not_yet_mature_labels(self):
        dates = self.dates
        a = pd.DataFrame(1., index=dates, columns=self.symbols)
        matrices = {"a": a, "b": -a}
        ic = {"a": pd.Series(np.arange(len(dates)) + 1., index=dates),
              "b": pd.Series(1., index=dates)}
        for momentum in (True, False):
            before = bt._build_icir_scores(matrices, ic,
                                           self.panel | {"symbols": self.symbols}, 10, 5,
                                           use_factor_momentum=momentum)[0]
            changed = {k: v.copy() for k,v in ic.items()}
            changed["b"].iloc[5:] = -1000
            after = bt._build_icir_scores(matrices, changed, self.panel | {"symbols": self.symbols},
                                          10, 5, use_factor_momentum=momentum)[0]
            pd.testing.assert_series_equal(before.iloc[10], after.iloc[10])
