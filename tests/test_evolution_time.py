"""Causal input boundaries for mainland trading dates, risk replay and calibration."""
from datetime import datetime, date, timedelta
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

from backend import backtest_engine as bt, evolution_hub as hub, fundamentals_store as fund
from backend import paper_trading, review_db
from backend.strategy_policy import PortfolioPolicy
from backend.trading_calendar import CST, future_sessions, held_sessions, latest_session


class CalendarTests(unittest.TestCase):
    def test_spring_festival_and_horizon(self):
        self.assertEqual(list(future_sessions("2026-02-13", 2).strftime("%F")),
                         ["2026-02-24", "2026-02-25"])
        self.assertEqual(held_sessions("2026-02-13", "2026-02-24"), 1)
        self.assertEqual(latest_session(datetime(2026, 2, 24, 9, 29, tzinfo=CST)), date(2026, 2, 13))
        self.assertEqual(latest_session(datetime(2026, 2, 24, 9, 30, tzinfo=CST)), date(2026, 2, 24))
        self.assertEqual(review_db._next_business_date("2026-09-30", 2), "2026-10-09")

    def test_t1_unlock_only_in_new_session(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE paper_positions(account_id,last_buy_date,total_qty,available_qty,locked_today_qty)")
        db.execute("INSERT INTO paper_positions VALUES(1,'2026-02-13',100,0,100)")
        for day, qty in (("2026-02-14", 0), ("2026-02-20", 0), ("2026-02-24", 100)):
            paper_trading._roll_t1_unlock(db, 1, day)
            self.assertEqual(db.execute("SELECT available_qty FROM paper_positions").fetchone()[0], qty)

    def test_no_early_exit_verdict_before_fifth_close(self):
        dates = future_sessions("2025-09-30", 5)
        history = pd.DataFrame({"date": dates, "close": [9, 9, 9, 9, 11]})
        with patch.object(hub, "_load_local_cached_ohlcv", return_value=history.iloc[:4]):
            self.assertIsNone(hub._post_exit_follow_through("XSHG:600519", "2025-09-30", 10)[0])
        with patch.object(hub, "_load_local_cached_ohlcv", return_value=history):
            self.assertEqual(hub._post_exit_follow_through("XSHG:600519", "2025-09-30", 10)[0], 10.)

    def test_no_future_risk_or_industry_backfill(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(tmp) / "fund.parquet"
        sym = "XSHG:600519"
        dates = pd.date_range("2025-12-01", periods=4)
        def store(day, risk, industry):
            stamp = datetime(2025,12,day,14,tzinfo=CST).timestamp()
            return dict(symbol=sym, updated_ts=stamp, industry=industry, has_risk_flag=risk,
                        source="test", is_index=False, is_etf=False)
        fund._write_fundamentals_atomic(pd.DataFrame([store(2, True, "old")]), path.with_suffix(".history.parquet"))
        fund._write_fundamentals_atomic(pd.DataFrame([store(3, False, "new")]), path)
        risks, sectors = fund.point_in_time_fundamentals([sym], dates, path)
        self.assertEqual(risks, {dates[1]: {sym: True}, dates[2]: {sym: False}})
        self.assertEqual(sectors, {dates[1]: {sym: "old"}, dates[2]: {sym: "new"}})

    def test_risk_replay_only_on_observed_day(self):
        dates = pd.bdate_range("2025-01-02", periods=90)
        syms = [f"XSHG:{600000+i}" for i in range(7)]
        frames = {s: pd.DataFrame(dict(date=dates, open=10., close=10., high=10., low=10., volume=1000.))
                  for s in syms}
        panel = bt._build_panel(frames, {}, 5)
        scores = pd.DataFrame([[7,6,5,4,3,2,1]]*len(dates),index=dates,columns=syms,dtype=float)
        scores.iloc[5:,0] = .5
        def run(flags):
            panel["fundamental_risk_at"] = flags
            stats, _ = bt._simulate_slice_portfolio(scores, panel, 0, 25, 5, 1, policy=PortfolioPolicy())
            return stats["policy_parity"]["fundamental_exits"]
        self.assertEqual(run({}), 0)
        self.assertEqual(run({dates[5]:{syms[0]:True}}), 1)


class CalibrationTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        for mod in (hub, review_db):
            self.enterContext(patch.object(mod, "_connect", return_value=self.db))
        review_db.init_db()

    def rows(self, n):
        rows = []
        for i in range(n):
            day = date(2025,1,1) + timedelta(days=i)
            key = day.isoformat()
            end = (day + timedelta(days=1)).isoformat()
            rows.append(dict(base_date=key, known_day=end, horizon_days=1, symbol="XSHG:600519",
                             expected_return_pct=-1., up_probability=.2, actual_return_pct=2.,
                             sentiment_at_lock=None))
        return rows

    def test_temporal_split_label_purge_and_tuning_independence(self):
        rows = self.rows(50)
        rows[0]["known_day"] = rows[30]["base_date"]
        train, tune, test = hub._split_calibration(rows)
        self.assertNotIn(rows[0], train)
        self.assertLess(max(r["known_day"] for r in train), tune[0]["base_date"])
        self.assertLess(max(r["known_day"] for r in tune), test[0]["base_date"])
        before = hub._fit_horizon(rows, 20)
        self.assertTrue(before["active"])
        for row in test[-5:]:
            row["actual_return_pct"] = -1.
        after = hub._fit_horizon(rows, 20)
        self.assertFalse(after["active"])
        self.assertEqual(before["reg_lambda"], after["reg_lambda"])
        self.assertEqual(before["weights_ret"], after["weights_ret"])
        self.assertEqual(before["weights_prob"], after["weights_prob"])

    def test_lower_error_from_neutral_only_cannot_enable_calibration(self):
        rows = self.rows(60)
        for row in rows:
            row["actual_return_pct"] = .2
        fit = hub._fit_horizon(rows, 20)
        self.assertLess(fit["cal_mae"], fit["raw_mae"])
        self.assertFalse(fit["active"])
        for window in fit["windows"]:
            self.assertEqual(window["cal_calls"], 0)
            self.assertFalse(window["direction_ok"])

    def test_same_day_not_enough_and_equal_error_does_not_pass(self):
        self.assertFalse(hub._fit_horizon(self.rows(1)*100, 20)["active"])
        rows = self.rows(60)
        for r in rows:
            r.update(actual_return_pct=0.,expected_return_pct=0.)
        self.assertFalse(hub._fit_horizon(rows, 20)["active"])

    def test_snapshot_at_lock_and_no_future_sentiment(self):
        self.db.execute("CREATE TABLE market_sentiment_daily(trade_date,fetched_at,sentiment_score,limits_reconciled)")
        self.db.execute("INSERT INTO market_sentiment_daily VALUES('2026-12-15','2026-12-15T15:30:00+08:00',61,1)")
        payload = dict(symbol="XSHG:600519",name="test",base_date="2026-12-15",base_close=10,
                       source_engine="Kronos-GPU",horizon_days=1,direction="bearish",rationale="test")
        with patch.object(review_db, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026,12,15,15,tzinfo=CST)
            self.assertIsNone(review_db.record_prediction(payload)["sentiment_at_lock"])
            clock.now.return_value = datetime(2026,12,15,16,tzinfo=CST)
            self.assertEqual(review_db.record_prediction({**payload,"overwrite": True})["sentiment_at_lock"], 61)
        self.db.execute("UPDATE market_sentiment_daily SET sentiment_score=35")
        self.assertEqual(self.db.execute("SELECT sentiment_at_lock FROM predictions").fetchone()[0], 61)

    def test_legacy_cache_ignored_and_rollback_persists_across_refit(self):
        hub._write_meta("kronos_calibrator_v1", {"active": True})
        self.assertFalse(hub.get_kronos_calibrator()["active"])
        for row in self.rows(50):
            day, end = row["base_date"], row["known_day"]
            self.db.execute("""INSERT INTO predictions (base_date,created_at,base_close,symbol,horizon_days,
                target_date,direction,source_engine,status,rationale,actual_date,settled_at,expected_return_pct,
                up_probability,actual_return_pct) VALUES(?,?,10,'XSHG:600519',1,?,'bearish','Kronos-GPU',
                'settled','test',?,?,-1,.2,2)""", (day, day+"T16:00:00+08:00",end,end,end+"T16:00:00+08:00"))
        self.db.commit()
        self.assertTrue(hub.get_kronos_calibrator()["active"])
        self.assertEqual(hub.set_calibration_enabled(False)["status"], "paused")
        self.assertFalse(hub.fit_kronos_calibrator()["active"])
        self.assertTrue(hub.set_calibration_enabled(True)["active"])
        for h in (1,2):
            pred = hub.calibrate_kronos_prediction(symbol="XSHG:600519",horizon_days=h,
                                                   raw_expected_return_pct=-1.,raw_up_probability=.2)
            self.assertEqual(pred["active"],h==1)

    def test_consolidate_llm_rules_and_stale_stat_sync(self):
        hub._upsert_rule(
            rule_key="auto_kronos_systematic_bias", source="auto_stats", category="kronos_bias",
            condition_text="旧统计", rule_text="旧偏差", evidence={}, confidence=0.8, reactivate=True,
        )
        hub._upsert_rule(
            rule_key="llm_chip_cap_old", source="llm_reflexion", category="paper_loss",
            condition_text="半导体芯片持仓超过2只", rule_text="控制半导体芯片单主题仓位上限25%",
            evidence={}, confidence=0.75, reactivate=True,
        )
        hub._upsert_rule(
            rule_key="llm_chip_cap_new", source="llm_reflexion", category="paper_loss",
            condition_text="半导体芯片持仓超过2只或权重超25%", rule_text="严格控制半导体芯片单主题仓位上限25%",
            evidence={}, confidence=0.85, reactivate=True,
        )
        with patch.object(hub, "analyze_paper_trade_attribution", return_value={"available": False, "worst_losses": []}), \
             patch.object(hub, "get_meta_alpha_trade_gate", return_value={"active": False, "weights": {}}):
            hub.refresh_statistical_rules(cal={"active": False, "samples": 5})
        by_key = {r["rule_key"]: r for r in hub.list_evolution_rules()}
        self.assertFalse(by_key["auto_kronos_systematic_bias"]["active"])
        self.assertTrue(by_key["llm_chip_cap_new"]["active"])
        self.assertFalse(by_key["llm_chip_cap_old"]["active"])
