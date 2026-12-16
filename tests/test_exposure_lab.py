import json
import unittest

import numpy as np
import pandas as pd

from backend import exposure_lab as risk, strategy_lab as lab


class ExposureTests(unittest.TestCase):
    def setUp(self):
        dates = pd.bdate_range("2026-01-05", periods=100)
        px = pd.DataFrame(100., index=dates, columns=list("abcde"))
        self.panel = dict(dates=dates, open=px.copy(), close=px.copy(), cost_rate=dict.fromkeys(px, .003))
        self.picks = [dict(symbol=k, cost=.003, limit=1.095) for k in px]
        self.period = dict(index=0, picks=self.picks)
        self.signal = dict(cap=1., reason="trend", recovered=True)
        self.account = risk._Account()

    def simulate(self, mode="guard"):
        return risk._period(self.account, mode, self.signal, self.period, self.panel, 5)

    def test_unchanged_basket_costs_and_blocked_slot(self):
        self.panel["open"].iloc[1, 0] = 110
        self.panel["open"].iloc[6] = 120
        raw = self.simulate("full")
        self.assertAlmostEqual(raw["filled"], .8)
        self.assertAlmostEqual(raw["net"], .8*(1.2*.9985/1.0015-1))
        half = self.simulate("half")
        self.assertAlmostEqual(half["net"], raw["net"]/2)
        stress = self.simulate("stress")
        self.assertAlmostEqual(stress["net"], .8*(1.2*.997/1.003-1))

    def test_stop_uses_next_open_not_signal_close_and_can_overshoot(self):
        self.panel["close"].iloc[2] = 89
        self.panel["open"].iloc[3] = 83
        row = self.simulate()
        self.assertEqual(row["stop"], str(self.panel["dates"][2].date()))
        self.assertEqual(row["last_sale"], str(self.panel["dates"][3].date()))
        self.assertAlmostEqual(row["net"], .83*.9985/1.0015-1)
        self.assertLess(self.account.worst, -.10)
        self.assertEqual(self.account.target("guard",self.signal)[0],0)
        self.assertEqual(self.account.target("guard",dict(self.signal,recovered=False))[0],0)
        self.assertEqual(self.account.target("guard",self.signal)[0],.25)
        self.account.mark(.96)
        self.assertEqual(self.account.target("guard",self.signal)[0],1.)
        self.assertFalse(self.account.paused)

    def test_missing_or_limit_down_early_exit_waits_and_keeps_position_marked(self):
        self.panel["close"].iloc[1] = 88
        self.panel["open"].iloc[2] = 78
        self.panel["open"].iloc[2,0] = np.nan
        self.panel["close"].iloc[2] = 80
        self.panel["close"].iloc[2,0] = np.nan
        self.panel["open"].iloc[3] = 84
        row = self.simulate()
        self.assertEqual(row["deferred"],5)
        self.assertEqual(row["stale"],1)
        self.assertEqual(row["last_sale"],str(self.panel["dates"][3].date()))
        self.assertAlmostEqual(row["net"], .84*.9985/1.0015-1)

    def test_probe_loss_rearms_pause_and_half_budget_never_increases_cap(self):
        a = self.account
        a.mark(.94)
        self.assertAlmostEqual(a.target("guard", dict(self.signal,cap=.4))[0],.2)
        a.mark(.89)
        self.assertTrue(a.trip())
        self.assertEqual(a.target("guard",self.signal)[0],0)
        self.assertEqual(a.target("guard",dict(self.signal,cap=.1))[0],.1)
        a.mark(.89*.96)
        self.assertTrue(a.trip())
        self.assertTrue(a.paused)

    def test_signal_does_not_read_future_bars(self):
        close = self.panel["close"]
        close.iloc[:] = np.arange(100)[:,None] + np.arange(5) + 100.
        states = ["trend_bull"]*100
        states[55] = "stress"
        before = risk._signals(close,states)
        close.iloc[60:] *= .7
        after = risk._signals(close,states)
        self.assertEqual(before[:60],after[:60])
        self.assertTrue(after[59]["recovered"])
        self.assertEqual(after[55]["cap"],0)
        self.assertEqual(after[60]["cap"],0)
        self.assertEqual(after[10]["cap"],0)

    def test_segments_reset_and_reconcile_to_p7(self):
        self.panel["close"].iloc[35] = 85
        self.panel["open"].iloc[36] = 85
        dates = self.panel["dates"]
        periods = []
        for start, segment in [(34,"oos"),(60,"holdout")]:
            realized = lab._returns(self.panel, {"ensemble":self.picks}, dates[start],dates[start+1],dates[start+6])
            periods.append(dict(self.period,index=start,segment=segment,returns=realized))
        result = risk.evaluate_exposure(self.panel,["trend_bull"]*100,periods,5,[])
        json.dumps(result,allow_nan=False)
        self.assertFalse(result["passed"])
        self.assertEqual(result["holdout"]["stats"]["guard"]["net"], 0)
        self.assertEqual(result["holdout"]["stats"]["guard"]["flat"], 1)
        periods[0]["returns"]["ensemble"] += .01
        with self.assertRaisesRegex(ValueError, "成交口径"):
            risk.evaluate_exposure(self.panel,["trend_bull"]*100,periods,5,[])

    def test_shifted_dates_cover_each_possible_holdout_signal_once(self):
        from backend import ensemble_lab
        states = ["trend_bull"] * 100
        scores = {"ensemble": self.panel["close"]}
        shifts = [ensemble_lab._paired_periods(self.panel,scores,states,5,holdout_offset=d) for d in range(6)]
        days = [p["index"] for periods, _ in shifts for p in periods]
        self.assertEqual(sorted(days), list(range(80,94)))
        self.assertEqual(6, len(shifts))
        report = risk.start_sensitivity(self.panel, states, shifts, 5)
        self.assertEqual(report["n"],6)
        self.assertEqual(report["median"],0)
        self.assertEqual(report["positive"],0)
        self.assertTrue(all(r["net"] == 0 and r["full"] < 0 for r in report["rows"]))

    def test_no_pass_for_missing_period_or_nonpositive_returns(self):
        segment = dict(n=14,dd_delta=3,stats={
            "full":{"net":2},"half":{"net":1},"guard":{"net":4,"drawdown":-9,"windows":[1,2,1]},
            "stress":{"net":3}})
        self.assertTrue(all(c["ok"] for c in risk._checks(segment,segment,[])))
        self.assertFalse(all(c["ok"] for c in risk._checks(segment,segment,["missing"])))
        segment["stats"]["guard"]["net"] = -1
        self.assertFalse(all(c["ok"] for c in risk._checks(segment,segment,[])))
