import json
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from backend import backtest_engine as bt, evolution_hub as hub, factor_engine as fe
from backend import meta_alpha as ma, rd_agent_service as rd, review_db, system_ops as ops
from backend.evolution_versions import recent_changes, revert_change
from backend.trading_calendar import CST


class Clock(datetime):
    day = 14
    hour_now = 16

    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, cls.day, cls.hour_now, 30, tzinfo=CST)


class EvolutionTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        connect = sqlite3.connect

        def tracked(*args, **kwargs):
            conn = connect(*args, **kwargs)
            self.addCleanup(conn.close)
            return conn

        self.enterContext(patch.object(sqlite3, "connect", tracked))
        for mod in (hub, ma, fe, ops, review_db):
            self.enterContext(patch.object(mod, "DB_PATH", Path(tmp) / "test.db"))
        self.enterContext(patch.object(fe, "_FACTOR_DB_INITIALIZED", False))
        Clock.day, Clock.hour_now = 14, 16
        for mod in (ma, rd, hub):
            self.enterContext(patch.object(mod, "datetime", Clock))
        self.fetch = self.enterContext(patch.object(ma, "fetch_daily_ohlcv", side_effect=self.bars))
        self.enterContext(patch.object(ma, "sentiment_is_fresh", return_value=True))
        self.enterContext(patch.object(ma, "get_latest_sentiment", return_value={"latest": {}}))
        self.enterContext(patch.object(ma, "_compute_global_macro_signal", return_value=(0, {})))
        ma.init_meta_db()

    @staticmethod
    def bars(symbol, **kwargs):
        return ma.parse_symbol(symbol), "test", pd.DataFrame({
            "date": [Clock.now().date()], "close": [100 + Clock.day], "volume": [20]})

    def predict(self, symbol="600519"):
        return ma.run_meta_predict(symbol, use_kronos=False, auto_prereq=False,
                                   required_base_date=Clock.now().date().isoformat())

    def changes(self):
        with ma._connect() as c:
            return recent_changes(c)

    def test_freeze_maturity_and_revert_keep_outcomes(self):
        pred = self.predict()
        self.assertEqual(pred["id"], self.predict()["id"])
        self.assertEqual(json.loads(pred["feature_snapshot_json"])["weight_version"], 1)
        Clock.day, Clock.hour_now = 15, 14
        self.assertEqual(ma.evolve_meta_weights(auto_prereq=False)["evolved_count"], 0)
        self.assertEqual(hub.get_meta_alpha_trade_gate()["pending_count"], 1)
        Clock.hour_now = 16
        self.assertEqual(ma.evolve_meta_weights(auto_prereq=False)["evolved_count"], 1)
        self.assertEqual(ma.evolve_meta_weights(auto_prereq=False)["evolved_count"], 0)
        self.predict()
        self.assertEqual(hub.get_meta_alpha_trade_gate()["pending_count"], 1)
        version = self.changes()[0]["id"]
        revert_change(version)
        self.assertEqual(hub.get_meta_alpha_trade_gate()["pending_count"], 0)
        with self.assertRaises(ValueError):
            revert_change(version)
        overview = ma.get_meta_overview()
        self.assertEqual(len(overview["weights_history"]), 3)
        self.assertEqual(overview["latest_weights"]["settled_samples"], 1)
        self.assertEqual(overview["forecasts"][-1]["status"], "settled")
        for key in ma.EXPERT_KEYS:
            self.assertEqual(overview["latest_weights"]["w_" + key], ma.PRIOR_WEIGHTS[key])

    def test_post_close_legacy_record_does_not_get_counted_twice(self):
        pred = self.predict()
        with ma._connect() as conn:
            conn.execute("UPDATE meta_forecasts SET feature_snapshot_json='{}'")
        self.assertEqual(self.predict()["id"], pred["id"])
        self.assertEqual(hub.get_meta_alpha_trade_gate()["pending_count"], 0)

    def test_rows_cannot_substitute_for_mature_dates(self):
        for s in ("600519", "600036", "600000"):
            self.predict(s)
        Clock.day = 15
        ma.evolve_meta_weights(auto_prereq=False)
        self.predict()
        gate = hub.get_meta_alpha_trade_gate(min_settled=2, min_hit_rate=0)
        self.assertEqual((gate["settled_samples"], gate["settled_dates"]), (3, 1))
        self.assertFalse(gate["active"])
        self.assertTrue(hub.get_meta_alpha_trade_gate(min_settled=1, min_hit_rate=0)["active"])

    def test_future_and_fallback_cannot_train(self):
        self.predict()
        Clock.day = 15
        for day, fallback in [(16, False), (15, True)]:
            frame = self.bars("600519")[2]
            frame["date"] = f"2026-12-{day}"
            frame.attrs["fallback_bar"] = fallback
            self.fetch.side_effect = lambda *a, **kw: (None, None, frame)
            result = ma.evolve_meta_weights(auto_prereq=False)
            self.assertEqual((result["evolved_count"], result["unresolved_count"]), (0, 1))
        self.assertEqual(self.changes(), [])

    def test_rebased_review_and_evolution_preserve_frozen_price(self):
        self.predict()
        with patch.object(review_db, "datetime", Clock):
            review_db.record_prediction(dict(symbol="600519", name="test", base_date="2026-12-14",
                                             base_close=114., horizon_days=1, direction="bullish", rationale="test"))
        Clock.day = 15
        frame = pd.DataFrame({"date": pd.to_datetime(["2026-12-14", "2026-12-15"]),
                              "close": [110., 111.1]})
        frame.attrs["price_basis"] = "qfq"
        self.fetch.side_effect = lambda *args, **kwargs: (None, None, frame)
        with patch.object(review_db, "fetch_daily_ohlcv", side_effect=self.fetch.side_effect), \
                patch.object(review_db, "datetime", Clock), patch.object(hub, "refresh_statistical_rules"):
            outcome = review_db.settle_due_predictions()["settled"][0]
        ma.evolve_meta_weights(auto_prereq=False)
        with ma._connect() as c:
            meta = c.execute("SELECT * FROM meta_forecasts").fetchone()
        for row in (meta, outcome):
            self.assertEqual(row["base_close"], 114.)
            self.assertEqual(row["settlement_base"], 110.)
            self.assertEqual(row["settlement_basis"], "qfq")
            self.assertEqual(row["actual_return_pct"], 1.)

    def test_version_failure_rolls_back_whole_batch(self):
        self.predict()
        Clock.day = 15
        with patch.object(ma, "record_change", side_effect=sqlite3.OperationalError):
            with self.assertRaises(sqlite3.OperationalError):
                ma.evolve_meta_weights(auto_prereq=False)
        self.assertEqual(ma.get_meta_overview()["forecasts"][0]["status"], "pending")
        self.assertEqual(len(ma.get_meta_overview()["weights_history"]), 1)

    def test_seed_protection_hibernation_and_reversion(self):
        seed = fe.get_active_factors()[0]
        other = fe.save_factor(name="test", title="test", category="test", code=seed["code"],
                               hypothesis="test", status="active")
        promotion = self.changes()[0]["id"]
        vals = pd.DataFrame([list(range(6))] * 40)
        with patch.object(fe, "get_active_factors", return_value=[seed, other]), \
                patch.object(bt, "_build_panel", return_value={"gross_fwd": vals}), \
                patch.object(bt, "_compute_factor_matrix", return_value=-vals):
            result = hub.audit_active_factors_rolling_ic(auto_hibernate=True, loaded=(dict.fromkeys(range(6)), {}))
        self.assertEqual(result["decaying_count"], 2)
        self.assertEqual([f["id"] for f in result["hibernated"]], [other["id"]])
        self.assertFalse(fe.hibernate_factor(seed["id"], "seed"))
        self.assertFalse(fe.hibernate_factor(other["id"], "repeat"))
        with self.assertRaises(ValueError):
            revert_change(promotion)
        revert_change(self.changes()[0]["id"])
        self.assertIn(other["id"], [f["id"] for f in fe.get_active_factors()])

    def test_unrelated_small_industries_are_not_pooled(self):
        frame = pd.DataFrame([[1., 2., 3., 4., 5., 6.]])
        result = bt._winsorize_and_neutralize(frame, {0:"A", 1:"A", 2:"A", 3:"B", 4:"C"})
        pd.testing.assert_frame_equal(result, bt._rank_normalize(pd.DataFrame([[-1., 0., 1., 4., 5., 6.]])))

    def test_stale_pool_and_missing_symbols_block_research(self):
        frame = self.bars("600519")[2]
        frames = dict.fromkeys(range(6), frame)
        for meta, requested in [({0: {"source": "cached_stale"}}, 6), ({}, 7)]:
            with self.assertRaises(ValueError):
                rd._check_pool(frames, meta, [], "2026-12-14", requested)

    def test_daily_research_is_opt_in(self):
        self.assertFalse(ops.get_scheduler_config()["tasks"]["daily_evolution"])
        self.assertFalse(ops.get_scheduler_config()["enabled"])

    def test_local_proposals_are_finite_and_distinct(self):
        factors = fe.list_factors()
        for _ in range(12):
            proposal = rd._local_proposal(factors)
            self.assertIsNotNone(proposal)
            fe.validate_factor_ast(proposal["code"])
            factors.append(proposal)
        self.assertIsNone(rd._local_proposal(factors))

    def test_grade_b_alone_cannot_bypass_dsr_or_health(self):
        gate = {"passed": True, "grade": "B", "dsr_passed": False}
        self.assertFalse(rd._eligible_for_promotion(gate, {"nan_ratio_pct": 0}))
        gate["dsr_passed"] = True
        self.assertFalse(rd._eligible_for_promotion(gate, {"nan_ratio_pct": 46}))
        self.assertTrue(rd._eligible_for_promotion(gate, {"nan_ratio_pct": 0}))

    def test_rejected_factor_cannot_be_toggled_into_production(self):
        f = fe.save_factor(name="test", title="test", category="test", code="invalid",
                           hypothesis="test", status="rejected")
        with self.assertRaises(ValueError):
            fe.toggle_factor_status(f["id"])

    def test_no_research_before_close_or_with_missing_macro(self):
        with self.assertRaises(ValueError):
            ops.save_scheduler_config({"run_time": "14:59", "tasks": {"daily_evolution": True}})
        with patch.object(ma, "_compute_global_macro_signal", return_value=(0, {"missing": ["^TNX"]})):
            with self.assertRaises(ValueError):
                self.predict()
        Clock.hour_now = 14
        with self.assertRaises(ValueError):
            self.predict()
        self.assertEqual(ma.get_meta_overview()["forecasts"], [])

    def test_manual_change_invalidates_previous_version(self):
        seed = fe.get_active_factors()[0]
        fe.toggle_factor_status(seed["id"])
        version = self.changes()[0]["id"]
        fe.toggle_factor_status(seed["id"])
        fe.toggle_factor_status(seed["id"])
        with self.assertRaises(ValueError):
            revert_change(version)
