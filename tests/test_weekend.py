"""Weekend recovery never changes the normal session report or creates locks."""
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import pandas as pd

from backend import full_evolution as full, system_ops as ops, weekend
from backend import market_data, market_quality, research_session, review_db, meta_alpha
from backend.trading_calendar import CST


class WeekendTests(TestCase):
    def setUp(self):
        self.day = "2026-12-25"
        self.now = datetime(2026, 12, 26, 6, tzinfo=CST)
        self.time = self.enterContext(patch.object(full, "_now", return_value=self.now))
        root = Path(self.enterContext(TemporaryDirectory()))
        for module in (ops, review_db, meta_alpha):
            self.enterContext(patch.multiple(module, DATA_DIR=root, DB_PATH=root/"test.db"))
        self.enterContext(patch.object(market_quality, "REPORT", root/"quality.json"))
        self.present = self.enterContext(patch.object(research_session, "present", return_value=True))
        self.enterContext(patch.object(research_session, "check_memory"))
        self.cfg = dict(evolution_options=dict(full.OPTIONS, paper_execute=True, ai_research=True),
                        tasks={"monitor_scan": True}, last_run_date="2026-12-24")
        review_db.init_db()

    def test_exchange_clock_and_calendar(self):
        self.assertEqual(weekend.target(self.now.astimezone(timezone.utc)), self.day)
        self.assertEqual(weekend.target(datetime(2026, 10, 4, tzinfo=CST)), "2026-09-30")
        self.assertIsNone(weekend.target(datetime(2028, 1, 1, tzinfo=CST)))
        self.assertIsNone(weekend.target(datetime(2026, 12, 28, tzinfo=CST)))
        with self.assertRaises(ValueError):
            weekend.run(self.cfg, "2026-12-24")
        with self.assertRaises(ValueError):
            full.run(self.cfg, "scheduled")
        self.present.return_value = False
        with self.assertRaises(ValueError):
            full.run(self.cfg, "manual")

    def test_resume_after_failure_and_double_click(self):
        original = dict(ledger={"market_quality": {"ok": True, "summary": {}}})
        ops._write_documents({"p16:" + self.day: original})
        with patch.object(weekend, "perform", side_effect=[{"skipped_count": 1}, {}, {}, {}, {}]) as work:
            first = full.run(self.cfg, "manual")["result"]
            self.assertEqual(first["fail_count"], 4)
            self.assertTrue(first["steps"]["daily_evolution"]["blocked_by"])
            result = full.run(self.cfg, "manual")["result"]
            self.assertEqual(result["ok_count"], 5)
            self.assertIn("paper_execute", result["excluded"])
            self.assertIn("kronos", result["excluded"])
            self.assertEqual(full.run(self.cfg, "manual")["result"], result)
            self.assertEqual([c.args[0] for c in work.call_args_list],
                             ["settle_review", *weekend.STEPS[1:]])
        self.assertEqual(full.report(self.day), original)
        self.assertEqual(self.cfg["last_run_date"], "2026-12-24")

    def test_lean_mode_leaves_out_factor_research(self):
        self.cfg["evolution_options"]["lean"] = True
        with patch.object(weekend, "perform", return_value={}) as work:
            result = full.run(self.cfg, "manual")["result"]
        self.assertEqual([c.args[0] for c in work.call_args_list], list(weekend.STEPS[:-1]))
        self.assertEqual((result["ok_count"], result["fail_count"]), (4, 0))

    def test_complete_day_and_uncertain_claim(self):
        original = dict(finished_at=self.day, fail_count=0)
        ops._write_documents({"p16:" + self.day: original})
        with patch.object(weekend, "perform") as work:
            self.assertEqual(full.run(self.cfg, "manual")["result"], original)
            ops._write_documents({"p16:" + self.day: dict(ledger={"market_quality": dict(ok=False, claimed=True)})})
            self.assertEqual(full.run(self.cfg, "manual")["result"]["ok_count"], 0)
            work.assert_not_called()

    def test_only_frozen_rows_and_unique_target_quotes(self):
        row = dict(symbol="XSHG:510300", base_date="2026-12-24", target_date=self.day,
                   created_at="2026-12-25T00:01:00+08:00")
        for stamp in ("2026-12-25T09:15:00+08:00", "2026-12-24T16:00:00", "bad"):
            self.assertFalse(weekend.locked(dict(row, created_at=stamp)))
        with patch.object(market_data, "fetch_daily_ohlcv") as fetch:
            for dates in [[self.day]*2, ["2026-12-24"], [self.day, "2026-12-28"]]:
                frame = pd.DataFrame(dict(date=dates, close=12))
                frame.attrs["price_basis"] = "index_or_fund"
                fetch.return_value = None, None, frame
                with self.assertRaises(ValueError):
                    weekend.prepare(row, self.day, {})
            self.time.return_value = datetime(2026, 12, 28, tzinfo=CST)
            with self.assertRaises(ValueError):
                weekend.prepare(row, self.day, {})

    def test_real_sql_settlement_is_idempotent(self):
        with review_db._connect() as db:
            for h, target in [(1, self.day), (2, "2026-12-28")]:
                db.execute("""INSERT INTO predictions
                    (created_at,symbol,base_date,base_close,horizon_days,target_date,direction,source_engine,rationale)
                    VALUES ('2026-12-24T16:00:00+08:00','XSHG:510300','2026-12-24',10,?,?,'bullish','test','')""",
                           (h, target))
        frame = pd.DataFrame(dict(date=[self.day], close=[11]))
        frame.attrs["price_basis"] = "index_or_fund"
        with patch.object(market_data, "fetch_daily_ohlcv", return_value=(None,None,frame)), \
                patch.object(review_db, "fetch_daily_ohlcv", side_effect=AssertionError):
            for count in (1, 0):
                r = review_db.settle_due_predictions(weekend_day=self.day)
                self.assertEqual(r["settled_count"], count)
                self.assertEqual(r["pending_count"], 1)
        with review_db._connect() as db:
            row = db.execute("SELECT * FROM predictions WHERE status='settled'").fetchone()
            self.assertEqual(row["actual_date"], self.day)
            self.assertEqual(row["actual_return_pct"], 10)
        with self.assertRaises(ValueError):
            meta_alpha.evolve_meta_weights(force_settle_ids=[1], auto_prereq=False, weekend_day=self.day)

    def test_http_report_dates_and_rejected_overrides(self):
        from fastapi.testclient import TestClient
        from backend.app import app
        client = TestClient(app)
        self.addCleanup(client.close)
        url = "/api/system/scheduler/run-now"
        with patch.object(weekend, "perform", return_value={}) as work:
            self.assertEqual(client.post(url, json={"weekend_day": self.day, "full": False}).status_code, 400)
            self.assertEqual(client.post(url, json={"weekend_day": "2026-12-24", "full": True}).status_code, 400)
            work.assert_not_called()
            report = client.get("/api/system/evolution-report").json()
            self.assertEqual(report["target"], self.day)
            self.assertEqual(report["today"], "2026-12-26")
            self.assertTrue(report["weekend"])
            self.assertEqual(client.post(url, json={"weekend_day": self.day, "full": True}).status_code, 200)
            self.assertEqual(work.call_count, 5)
            self.assertEqual(client.get("/api/system/evolution-report").json()["report"]["ok_count"], 5)
