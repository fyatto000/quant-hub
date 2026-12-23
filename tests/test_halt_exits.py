import unittest

import pandas as pd

from backend import backtest_engine as bt
from backend.trading_halts import HALTS


class HistoricalHaltTests(unittest.TestCase):
    def make_panel(self, symbol="XSHG:688981", event=None, resume_price=102., volume=2000.):
        last, first, resume = event or HALTS["XSHG:688981"][0]
        dates = pd.bdate_range(end=last, periods=70).append(pd.bdate_range(first, periods=24))
        frames = {}
        for s in [symbol, "B", "C", "D", "E", "F"]:
            frame = pd.DataFrame(dict(date=dates, open=114., close=114., volume=1000.))
            if s == symbol:
                frame = frame.loc[(dates < first) | (dates >= resume)].copy()
                frame.loc[frame.date == resume, ["open", "volume"]] = [resume_price, volume]
            frames[s] = frame
        panel = bt._build_panel(frames, {}, 5)
        scores = panel["open"] * 0
        scores.loc[dates[68], symbol] = 5.
        scores.loc[dates[68], "B"] = 4.
        return scores, panel

    def test_p23_keeps_loss_and_costs_without_reusing_capital_or_mutating_labels(self):
        scores, panel = self.make_panel()
        before = panel["exit_open"].copy()
        # The other slot sells on schedule. The benchmark holds to the actual end.
        panel["open"].loc["2025-09-09", "B"] = 126.
        stats, returns = bt._simulate_slice_portfolio(scores, panel, 68, 82, 5, 2)
        curve = stats["curve"]
        self.assertEqual(curve["deferred_exits"], [dict(symbol="XSHG:688981",
                         planned="2025-09-05", actual="2025-09-09", price=102.)])
        self.assertEqual(curve["dates"], ["2025-08-28", "2025-09-09", "2025-09-16"])
        self.assertAlmostEqual(returns[0], (102 / 114 - 1) / 2 - .003)
        self.assertEqual(stats["avg_turnover_pct"], 100.)
        pd.testing.assert_frame_equal(panel["exit_open"], before)
        self.assertTrue(pd.isna(panel["net_fwd"].iloc[68, 0]))

    def test_all_confirmed_halts_respect_exclusive_vault_end(self):
        for symbol, events in HALTS.items():
            for event in events:
                with self.subTest(symbol=symbol):
                    scores, panel = self.make_panel(symbol, event, resume_price=110.)
                    end = panel["dates"].get_loc(event[2])
                    with self.assertRaisesRegex(ValueError, "窗口内无"):
                        bt._simulate_slice_portfolio(scores, panel, 68, end, 5, 1)
                    stats, _ = bt._simulate_slice_portfolio(scores, panel, 68, end+1, 5, 1)
                    self.assertEqual(stats["curve"]["dates"][-1], event[2])
                    self.assertAlmostEqual(stats["oos_ann_return_pct"],
                                           100*((110/114-.003)**(252/(end-69))-1), places=2)

    def test_unverified_gap_and_untradable_resumption_still_block(self):
        for kwargs in (dict(symbol="XSHE:688981"), dict(volume=0.), dict(resume_price=90.),
                       dict(resume_price=float("nan")), dict(resume_price=float("inf"))):
            with self.subTest(kwargs=kwargs):
                scores, panel = self.make_panel(**kwargs)
                with self.assertRaisesRegex(ValueError, "688981 2025-09-05 缺少退出行情"):
                    bt._simulate_slice_portfolio(scores, panel, 68, 83, 5, 1)

    def test_missing_pre_halt_bar_is_not_a_halt(self):
        scores, panel = self.make_panel()
        symbol = "XSHG:688981"
        frame = panel["frames"][symbol]
        panel["frames"][symbol] = frame.loc[frame.date != "2025-08-29"]
        with self.assertRaisesRegex(ValueError, "停复牌记录不符"):
            bt._simulate_slice_portfolio(scores, panel, 68, 83, 5, 1)
