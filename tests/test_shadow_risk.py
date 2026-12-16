from datetime import datetime
import unittest
from unittest.mock import patch

import pandas as pd

from backend import shadow_risk as risk
from backend.trading_calendar import CST


NOW = datetime(2026, 12, 15, 16, 30, tzinfo=CST)
DAY = "2026-12-15"
SYMBOLS = list("ABCDEF")
MAPPING = {s: ("hot" if i < 3 else "cold") for i, s in enumerate(SYMBOLS)}


def frames():
    dates = pd.bdate_range(end=DAY, periods=90)
    return {s: pd.DataFrame({"date": dates, "close": [10.]*85 + [11. if i < 3 else 9.]*5,
                             "volume": [10.]*85 + [20. if i < 3 else 5.]*5})
            for i, s in enumerate(SYMBOLS)}


def book(symbols):
    return {"cycle": {"plans": {"guard": {"positions": {}, "target": 1.}},
                      "snapshot": {"picks": [{"symbol": s} for s in symbols]}},
            "accounts": {"guard": {"nav": 1.}}}


class RiskTests(unittest.TestCase):
    def setUp(self):
        self.books = {"a": book("ABC"), "b": book("DEF")}
        self.allocation = {"reserve": 0., "rows": {k: {"value": 500.} for k in self.books}}
        self.state = risk.new(self.books, 1000, DAY)
        self.frames = frames()

    def review(self, free=("a", "b")):
        with patch.object(risk, "industries", return_value=MAPPING):
            risk.review(self.state, self.books, self.allocation, self.frames, free, DAY, NOW)
        return risk.report(self.state)

    def test_snapshot_rejects_future_expired_and_stub(self):
        def row(key, age, source="ok"):
            return dict(symbol=key, updated_ts=NOW.timestamp()-age, industry=str(age),
                        source=source, is_etf=False, is_index=False)
        old = pd.DataFrame([row("A", 500), row("C", 31*86400)])
        current = pd.DataFrame([row("A", -5), row("B", 2, "stub"), row("E", 0), row("Z", 0)])
        with patch.object(risk, "_read_raw_fundamentals", side_effect=[old, current]):
            self.assertEqual(risk.industries(SYMBOLS, NOW), {"A": "500", "E": "0"})

    def test_rotation_uses_prior_windows_and_no_future_data(self):
        m = risk.market(self.frames, MAPPING, DAY)
        self.assertEqual([r["direction"] for r in m["rotation"]], ["升温", "降温"])
        self.assertTrue(m["rotation"][0]["delta"] > 0)
        for frame in self.frames.values():
            frame.loc[90] = [pd.Timestamp("2026-12-16"), 999, 999999]
        self.assertEqual(m, risk.market(self.frames, MAPPING, DAY))
        self.assertFalse(risk.market(self.frames, {"A": "hot"}, DAY)["rotation"])
        self.frames["A"]["volume"] = 0
        self.frames["B"]["volume"] = 0
        self.assertFalse(risk.market(self.frames, MAPPING, DAY)["rotation"])

    def test_stress_regime_and_cold_sector_budget(self):
        first = self.review()
        self.assertIn("降温", first["rows"][1]["reason"])
        self.assertAlmostEqual(first["rows"][1]["guarded"]/first["rows"][0]["guarded"], .8, places=4)
        for f in self.frames.values():
            f.loc[89, "close"] = 6.
        result = self.review()
        self.assertEqual(result["market"]["regime"], "高波动下行")
        self.assertEqual(result["market"]["cap"], .5)
        self.assertLessEqual(result["planned"], .5)

    def test_correlation_requires_common_live_days_and_variance(self):
        baskets = {"a": {"A": 1.}, "b": {"B": 1.}}
        history = [{"a": i*.01, "b": i*.02} for i in range(20)]
        get = lambda data: risk.pairs(data, baskets)[0]
        self.assertIsNone(get(history[:-1]+[{"a": 1.}])["corr"])
        self.assertIsNone(get([{"a": 1., "b": 2.}]*20)["corr"])
        self.assertTrue(get(history)["flag"])
        self.assertFalse(get([dict(a=r["a"], b=-r["b"]) for r in history])["flag"])
        baskets["b"] = {"A": .6, "B": .4}
        self.assertTrue(get([])["flag"])
        self.state["returns"] = history
        self.assertTrue(all("策略相关" in r["reason"] for r in self.review()["rows"]))

    def test_duplicate_names_limit_and_cash_conservation(self):
        self.books["b"] = book("ABC")
        d = self.review()
        self.assertAlmostEqual(max(s["ratio"] for s in d["projected"]), .06)
        self.assertAlmostEqual(d["planned"], .4)
        self.assertAlmostEqual(d["reserve"], 600)
        self.assertEqual(d["base"], d["guarded"])
        self.assertEqual(d["active"], 0.)
        self.assertTrue(all("压力上限" in r["reason"] for r in d["rows"]))

    def test_pressure_includes_worst_name_switch_and_unmapped_fallback(self):
        fixed = {"A": 200.}
        extra = {"B": 600.}
        scale = risk.headroom(fixed, extra, {"A": "x", "B": "y"}, 1000)
        self.assertAlmostEqual(scale, 60/(.19*600))
        self.assertAlmostEqual(risk.headroom({}, {"A": 500., "B": 500.}, {}, 1000), .4)
        self.assertAlmostEqual(risk.headroom({}, {s: 100 for s in range(10)}, {s: s for s in range(10)}, 1000), .75)

    def test_locked_breach_stops_new_exposure_only(self):
        row = self.state["rows"]["a"]
        row.update(nav=1., held=True)
        self.books["a"]["cycle"]["plans"]["guard"]["positions"] = {"A": 1.}
        d = self.review(["b"])
        self.assertEqual(d["scale"], 0.)
        self.assertEqual(d["rows"][0]["guarded"], 500)
        self.assertEqual(d["rows"][1]["guarded"], 0.)
        self.assertAlmostEqual(d["active"], .5)
        self.assertEqual(d["planned"], d["active"])
        self.assertGreater(max(s["ratio"] for s in d["projected"]), d["limit"])

    def test_only_mark_live_cycles_and_no_transfer_during_catchup(self):
        self.review()
        original = self.state["rows"]["a"]["guarded"]
        self.books["a"]["accounts"]["guard"]["nav"] = 1.1
        self.books["a"]["cycle"]["plans"]["guard"]["positions"] = {"A": 1.1}
        self.books["b"]["cycle"] = None
        event = {"records": {"a": {}, "b": {}}, "catchup": True}
        risk.mark(self.state, self.books, event)
        self.assertAlmostEqual(event["risk"]["guarded"], 1000 + original*.1, places=2)
        self.assertAlmostEqual(event["risk"]["base"], 1050.)
        self.assertNotIn("b", self.state["returns"][-1])
        self.assertIsNone(self.state["rows"]["b"]["nav"])
        self.assertAlmostEqual(self.state["returns"][-1]["a"], .1)

    def test_paused_upstream_stays_unfunded(self):
        self.allocation["rows"]["b"]["value"] = 0
        self.allocation["reserve"] = 500.
        report = self.review()
        self.assertEqual(report["rows"][1]["guarded"], 0)
        self.assertEqual(report["rows"][1]["base"], 0)
        self.assertTrue(report["reserve"] >= 500)
