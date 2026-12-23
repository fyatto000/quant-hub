import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from backend import board_review as br, board_service as boards, review_db
from backend.kronos_service import KronosService
from backend.trading_calendar import CST, future_sessions


class BoardReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(review_db, "DB_PATH", Path(tmp.name) / "test.db"))
        self.enterContext(patch.object(br, "_tickets", {}))
        self.day = self.enterContext(patch.object(br, "completed", return_value="2026-12-22"))
        clock = self.enterContext(patch.object(br, "datetime", wraps=datetime))
        clock.now.return_value = datetime(2026, 12, 23, 10, 0, tzinfo=CST)
        self.key = "TDX:880656"
        self.members = ["sz300308", "sz300502"]
        self.basis = {"kind": "equal", "members": self.members}
        self.data = dict(canonical_key=self.key, symbol="880656", name="CPO", board_basis=self.basis,
                         data_source="等权估算")
        dates = future_sessions("2026-11-02", 37, verified=True).strftime("%Y-%m-%d")
        bars = boards._EqualBars(self.members, {"2026-12-22": .01})
        bars.extend(dict(date=d, open=99, high=101, low=98, close=100, volume=10, amount=1000)
                    for d in dates)
        self.data["bars"] = bars
        self.enterContext(patch.object(boards, "board_daily_history", return_value=self.data))

    def forecast(self):
        model = KronosService()
        model._info = ("cpu", None)
        paths = [pd.DataFrame(self.data["bars"][-2:])] * 3
        with patch.object(model, "_predict", return_value=paths) as predict, \
                patch("backend.kronos_service.fetch_daily_ohlcv", side_effect=AssertionError):
            result = model.forecast(self.key, pred_len=2, sample_count=3, lookback=30)
        self.assertEqual(str(predict.call_args.kwargs["x_timestamp_list"][0].iloc[-1].date()), "2026-12-22")
        self.assertIsNone(result["calibration"])
        self.assertTrue(result["is_board"])
        return result

    def test_frozen_ticket_and_duplicate_isolation(self):
        review_db.init_db()
        result = self.forecast()
        result["expected_return_pct"] = 9999
        result["board_basis"]["members"].clear()
        ticket = result["board_ticket"]
        self.assertFalse(br.lock(ticket)["reused"])
        self.assertTrue(br.lock(ticket)["reused"])
        item, = br.report()["items"]
        self.assertEqual(item["expected"], 0)
        self.assertEqual(len(item["basis"]["members"]), 2)
        with review_db._connect() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM predictions").fetchone()[0], 0)
        with self.assertRaises(ValueError):
            br.lock("0" * 32)
        with patch.object(br.time, "monotonic", return_value=float("inf")), self.assertRaises(ValueError):
            br.lock(ticket)
        self.day.return_value = "2026-12-23"
        with self.assertRaises(ValueError):
            br.lock(ticket)

    def test_no_roll_or_substitute_and_compound(self):
        br.lock(self.forecast()["board_ticket"])
        series = boards._EqualBars(self.members[:1], {"2026-12-22": .03, "2026-12-23": .1})
        series.append({"close": 2000})
        with patch.object(boards, "_synthesize_board_kline_yahoo", return_value=series) as source:
            self.assertEqual(br.settle()["settled"], 0)
            source.assert_not_called()
            self.day.return_value = "2026-12-24"
            self.assertEqual(br.settle(1)["settled"], 0)
            self.assertEqual(br.settle()["waiting"], 1)
            series.members = self.members
            self.assertEqual(br.settle()["waiting"], 1)
            series.returns["2026-12-24"] = -.1
            self.assertEqual(review_db.settle_due_predictions()["boards"]["settled"], 1)
            source.assert_called_with(self.members, 500)
            self.assertEqual(br.report()["items"][0]["actual"], -1)
            self.assertEqual(br.settle()["settled"], 0)

    def test_index_exact_target_and_original_base(self):
        self.data.update(board_basis=dict(kind="index", code="BK1128"), data_source="东方财富板块指数")
        br.lock(self.forecast()["board_ticket"])
        self.day.return_value = "2026-12-25"
        quotes = [dict(date="2026-12-22", close=95), dict(date="2026-12-25", close=111)]
        with patch.object(boards, "_fetch_em_board_kline", return_value=quotes) as source:
            self.assertEqual(br.settle()["waiting"], 1)
            quotes.append(dict(date="2026-12-24", close=105))
            self.assertEqual(br.settle()["waiting"], 1)
            quotes[0]["close"] = 100
            self.assertEqual(br.settle()["settled"], 1)
            source.assert_called_with("BK1128", 500)
            self.assertEqual(br.report()["items"][0]["actual"], 5)

    def test_missing_data_and_stale_close_rejected(self):
        bars = self.data["bars"]
        bars.pop(-5)
        with self.assertRaisesRegex(ValueError, "缺口"):
            br.inputs(self.key, 30)
        bars.returns.clear()
        with self.assertRaisesRegex(ValueError, "不完整"):
            br.inputs(self.key, 30)
        self.data["board_basis"] = {"kind": "index", "code": "BK1128"}
        self.day.return_value = "2026-12-24"
        with self.assertRaisesRegex(ValueError, "截至"):
            br.inputs(self.key, 30)

    def test_board_endpoints_only_lock_backend_forecast(self):
        from backend import app as server
        from fastapi.testclient import TestClient
        client = TestClient(server.app)
        path = "/api/boards/predictions"
        self.assertEqual(client.post(path, json={"ticket": "a" * 32}).status_code, 400)
        self.assertEqual(client.post(path, json={"symbol": self.key}).status_code, 422)
        result = self.forecast()
        with patch.object(server.kronos_service, "forecast", return_value=result) as predict:
            r = client.post("/api/kronos/forecast", json={"symbol": "880656"})
            self.assertEqual(predict.call_args.kwargs["symbol"], self.key)
            ticket = r.json()["board_ticket"]
        self.assertFalse(client.post(path, json={"ticket": ticket, "expected": 99}).json()["reused"])
        item, = client.get(path).json()["items"]
        self.assertEqual(item["expected"], 0)
        self.assertNotIn("snapshot", item)

    def test_cutoff_is_beijing_close(self):
        with patch.object(br, "datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 23, 15, 9, tzinfo=CST)
            self.assertEqual(self.original_completed(), "2026-12-22")
            with self.assertRaisesRegex(ValueError, "15:10"):
                br._forecast_base()
            clock.now.return_value = datetime(2026, 12, 23, 15, 10, tzinfo=CST)
            self.assertEqual(self.original_completed(), "2026-12-23")

    original_completed = staticmethod(br.completed)
