"""Payout-adjusted prices, the frozen rotation formula, the account and the three ETF rules."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from backend import etf_research as er, long_history as store, short_lab


def raw(closes, precloses):
    days = pd.bdate_range("2024-01-01", periods=len(closes)).strftime("%Y-%m-%d")
    return pd.DataFrame(dict(date=days, open=[str(p) for p in precloses], close=[str(c) for c in closes],
                             preclose=[str(p) for p in precloses], volume="100", tradestatus="1"))


def market(regime=0., seed=0):
    """All needed series on one calendar. regime adds long up and down phases."""
    rng = np.random.default_rng(seed)
    days = pd.bdate_range("2006-01-02", "2026-12-25")
    phase = np.repeat(np.where(np.arange(len(days) // 250 + 1) % 2, regime, -regime * .8), 250)[:len(days)]
    base = rng.normal(.0002, .009, len(days)) + phase

    def series(start, ret):
        close = np.cumprod(1 + ret)
        f = pd.DataFrame(dict(date=days, adj_open=np.r_[1., close[:-1]], adj_close=close, events=False))
        f.loc[::250, "events"] = True
        return f[f["date"] >= start].reset_index(drop=True)
    frames = {er.source_code(s): series("2013-08-01" if i < 9 or s in er.BASKET else "2017-01-03", base + rng.normal(0, .006, len(days)))
              for i, s in enumerate(er.ETF_CORE_SYMBOLS)}
    frames[er.source_code(er.BOND)] = series("2013-03-25", rng.normal(.00012, .0005, len(days)))
    frames.update({c: series("2006-01-02", base + rng.normal(0, .004, len(days))) for c in er.INDEXES})
    frames[er.BOND_INDEX] = series("2006-01-02", np.full(len(days), .00012))
    return frames


class Prices(unittest.TestCase):
    def test_payouts_and_splits_do_not_look_like_losses(self):
        got = er._clean(raw([10, 11, 5.6, 5.32], [10, 10, 5.5, 5.6]))  # A 2-for-1 split before the third day.
        np.testing.assert_allclose(got["adj_close"].pct_change().iloc[1:], [.1, 5.6 / 5.5 - 1, -.05])
        np.testing.assert_allclose(got["adj_open"].iloc[2], got["adj_close"].iloc[1])
        self.assertEqual(got["events"].tolist(), [False, False, True, False])

    def test_unadjusted_data_is_refused(self):
        frames = market()
        self.assertEqual(er.check(frames)["problems"], [])
        frames["sh.510880"]["events"] = False
        frames["sh.512880"].loc[500:, ["adj_open", "adj_close"]] /= 2
        problems = " ".join(er.check(frames)["problems"])
        self.assertIn("分红", problems)
        self.assertIn("sh.512880", problems)

    def test_download_resumes(self):
        class Source:
            calls = []

            def rows(self, name, code, *_, start_date, end_date, **__):
                self.calls.append(code)
                if len(self.calls) == 9:
                    raise store.SourceError("stopped")
                return raw([1, 1], [1, 1]).assign(date=[start_date, end_date])
        with tempfile.TemporaryDirectory() as tmp, patch.object(store, "ROOT", Path(tmp)):
            source = Source()
            with self.assertRaises(store.SourceError):
                er.download(source, end="2026-12-25", pause=0, log=lambda *_: None)
            with self.assertRaises(FileNotFoundError):
                er.load()
            done = set(source.calls[:8])
            source.calls = [None] * 20
            er.download(source, pause=0, log=lambda *_: None)
            self.assertFalse(done & set(source.calls))
            self.assertEqual(len(er.load()), 27)


class Rules(unittest.TestCase):
    def test_rotation_matches_the_live_formula(self):
        _, open_, close = er.table(market(), [er.source_code(s) for s in er.ETF_CORE_SYMBOLS])
        recent = close.index >= "2020-01-01"
        close, open_ = close[recent], open_[recent]
        panel = dict(close=close, open=open_, dates=close.index, symbols=list(close),
                     frames={c: pd.DataFrame(dict(date=close.index, volume=1.)) for c in close})
        live = short_lab.lanes(panel, {}, True)[0]["ETF 轮动"]
        pd.testing.assert_frame_equal(er.rotation_score(close).iloc[er.MIN_BARS:], live.iloc[er.MIN_BARS:])

    def test_account_charges_each_side_and_waits_for_a_bar(self):
        idx = pd.bdate_range("2024-01-01", periods=12)
        close = pd.DataFrame(1., index=idx, columns=["a", "b"])
        open_ = close.copy()
        choose = lambda t, held: np.array([1., 0.]) if t == 0 else np.array([0., 1.])
        ret, _ = er.account(open_, close, 0, 5, 0, choose)
        # Buy once, then sell and buy, then sell nothing. The first purchase leaves its fee as a small debit.
        self.assertAlmostEqual(float((1 + ret).prod()), (1 - er.COST) * (1 - 2 * er.COST), places=5)
        open_.loc[idx[6], "a"] = np.nan  # The sale has no price, so nothing can be bought either.
        ret, _ = er.account(open_, close, 0, 20, 0, choose)
        self.assertAlmostEqual(float(ret.sum()), -er.COST, places=9)
        close.loc[idx[3]:, "a"] = 1.1
        open_.loc[idx[4]:, "a"] = 1.1
        ret, _ = er.account(open_, close, 0, 20, 0, choose)
        self.assertAlmostEqual(ret.iloc[3], .1, places=3)

    def test_locked_holdings_do_not_blank_the_account(self):
        idx = pd.bdate_range("2024-01-01", periods=12)
        close = pd.DataFrame(1.01 ** np.arange(12)[:, None] * [1., 1., 1.], index=idx, columns=["a", "b", "c"])
        open_ = close.shift(1).fillna(1.)
        choose = lambda t, held: np.array([.5, .5, 0.])
        free, _ = er.account(open_, close, 0, 3, 0, choose)
        open_.loc[idx[7], ["a", "b"]] = np.nan  # Both holdings are locked on a review day while c still trades.
        locked, turnover = er.account(open_, close, 0, 3, 0, choose)
        self.assertFalse(locked.isna().any())
        self.assertTrue(np.isfinite(turnover))
        np.testing.assert_allclose(locked, free, atol=1e-5)
        broken = free.where(free.index != idx[5])
        with patch.object(er, "account", return_value=(broken, 1.)), self.assertRaisesRegex(ValueError, "空值"):
            er.blend(open_, close, 0, 20, choose)

    def test_decisions_ignore_the_future(self):
        frames = market(regime=.001)
        cut = pd.Timestamp("2020-06-30")
        base = {r: [x[0] for x in self._series(r, frames)] for r in er.RULES}
        for f in frames.values():
            f.loc[f["date"] > cut, ["adj_open", "adj_close"]] *= 1.05
        for rule in er.RULES:
            for old, (new,) in zip(base[rule], self._series(rule, frames)):
                pd.testing.assert_series_equal(old[old.index <= cut], new[new.index <= cut])

    @staticmethod
    def _series(rule, frames):
        return [(er.account(o, c, s, h, 0, choose)[0],) for _, o, c, s, choose, _, h in er.periods(rule, frames)]

    def test_trend_rule_passes_only_when_trends_exist(self):
        for regime, passed in ((0., False), (.0016, True)):
            report = er.run(market(regime), log=lambda *_: None)
            row = report["rules"][2]
            self.assertEqual(row["passed"], passed, row)
            first, second = (p["net"] for p in row["periods"].values())
            self.assertLess(first["end"], second["start"])
            self.assertIn("ETF 长历史检验", er.markdown(report))

    def test_forward_report_counts_only_unseen_sessions(self):
        frames = market(regime=.001)
        with self.assertRaisesRegex(ValueError, "至少需要"):
            er.forward(frames)
        with patch.object(er, "SEEN_TO", pd.Timestamp("2026-06-30")):
            rows = er.forward(frames)
            for f in frames.values():
                f.loc[f["date"] <= "2024-06-30", ["adj_open", "adj_close"]] *= 3.
            again = er.forward(frames)
        self.assertEqual([r["start"] for r in rows], ["2026-07-01"] * 3)
        self.assertEqual(rows, again)
        text = er.forward_markdown(rows)
        self.assertIn("趋势", text)
        self.assertNotIn("通过", text)


if __name__ == "__main__":
    unittest.main()
