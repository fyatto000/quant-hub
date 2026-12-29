"""Valuation download, filing-date check, the holding buffer and the fixed score."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from backend import fundamental_research as fr, long_history as store, long_research as lr, value_history as value


def world(n=130, start="2008-01-01", days=900, bp=0., seed=1, leaked=False):
    """Earnings change on filing dates. bp is the daily return gap between high and low earnings yield."""
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range(start, periods=days)
    filings = [d for y in range(idx[0].year - 1, idx[-1].year + 1) for d in
               ((f"{y}-01-01", f"{y}-04-01", f"{y}-07-01", f"{y}-10-01") if leaked else
                (f"{y}-04-20", f"{y}-08-25", f"{y}-10-25"))]
    eps = np.empty((days, n))
    level, block = rng.uniform(.3, 1.5, n), -1
    dates = np.array(filings, dtype="datetime64[ns]")
    for t, known in enumerate(np.searchsorted(dates, idx.values, side="right")):
        if known != block:
            block, level = known, level * np.exp(rng.normal(0, .12, n))
        eps[t] = level
    price, close = level * rng.uniform(8, 40, n), np.empty((days, n))
    for t in range(days):
        rank = pd.Series(eps[t] / price).rank(pct=True).to_numpy() * 2 - 1
        price = price * (1 + np.clip(rng.normal(0, .015, n) + rank * bp / 1e4, -.09, .09))
        close[t] = price
    frames, cap = {}, np.exp(rng.normal(0, 1, n)) * 1e8
    for j in range(n):
        prev, turn = np.r_[close[0, j], close[:-1, j]], np.exp(rng.normal(0, .5, days))
        frames[f"XSHG:60{j:04d}"] = pd.DataFrame(dict(
            date=idx, open=prev, high=np.maximum(prev, close[:, j]), low=np.minimum(prev, close[:, j]), close=close[:, j],
            volume=cap[j] * turn, amount=cap[j] * turn * close[:, j], st=False, turn=turn, peTTM=close[:, j] / eps[:, j],
            pbMRQ=close[:, j] / 5))
    return idx, pd.DataFrame(True, index=idx, columns=list(frames)), frames


class Source:
    """Serves valuations for the main store and full bars for the early one."""

    def __init__(self, fail_at=None):
        self.calls, self.fail_at = [], fail_at

    def rows(self, name, *args, start_date=None, end_date=None, **_):
        self.calls.append((name, args, start_date))
        if self.fail_at and len(self.calls) == self.fail_at:
            raise store.SourceError("stopped")
        days = pd.bdate_range(start_date, end_date)
        return pd.DataFrame({c: days.strftime("%Y-%m-%d") if c == "date" else "" if c == "peTTM" and args[0].endswith("2") else "2"
                             for c in args[1].split(",")})


class ValueStore(unittest.TestCase):
    def test_values_resume_and_join_the_existing_bars(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(store, "ROOT", Path(tmp)):
            days = pd.bdate_range("2024-01-01", "2024-03-29")
            store._write(pd.DataFrame(dict(date=days)), store.ROOT / "calendar.parquet")
            codes = ["sh.600001", "sh.600002", "sz.000003"]
            store._write(pd.DataFrame(dict(date=days[0], index="hs300", code=codes)), store.ROOT / "members.parquet")
            bars = pd.DataFrame(dict(date=days[1:], open=1., high=1., low=1., close=1., volume=1., amount=1., st=False))
            for c in codes:
                store._write(bars, store.ROOT / "raw" / f"{c}.parquet")
            (store.ROOT / "manifest.json").write_text(json.dumps(dict(start="2024-01-01", end="2024-03-29")))
            with self.assertRaises(store.SourceError):
                value.download_values(Source(fail_at=2), pause=0, log=lambda *_: None)
            with self.assertRaises(FileNotFoundError):
                value.load("main")
            again = Source()
            value.download_values(again, pause=0, log=lambda *_: None)
            self.assertEqual([c[1][0] for c in again.calls], codes[1:])
            _, _, frames = value.load("main")
            self.assertEqual(len(frames["XSHG:600001"]), len(days) - 1)
            self.assertEqual(frames["XSHE:000003"].peTTM.iloc[0], 2.)
            self.assertTrue(frames["XSHG:600002"].peTTM.isna().all())  # An empty field is missing, not zero.

    def test_early_range_fits_one_page(self):
        self.assertLess(len(pd.bdate_range(*value.EARLY_RANGE)) * .95, store.PAGE)  # Exchange holidays remove more than 5% of weekdays.

    def test_leaked_earnings_are_refused(self):
        for leaked in (False, True):
            with patch.object(value, "load", return_value=world(n=40, days=700, leaked=leaked)):
                self.assertEqual(bool(value.inspect("early")["problems"]), leaked)


class FixedScore(unittest.TestCase):
    def test_costs_follow_stamp_duty_history(self):
        base = lr.COMMISSION + lr.SLIPPAGE
        for day, buy, sell in (("2008-01-02", .003, .003), ("2008-05-05", .001, .001), ("2010-01-04", 0, .001), ("2024-01-02", 0, .0005)):
            got = lr.trade_costs(pd.Timestamp(day))
            np.testing.assert_allclose(got, (base + buy, base + sell))

    def test_buffer_keeps_a_name_until_it_leaves_the_wider_list(self):
        days, mask, frames = world(n=12, days=200)
        data = lr.build(days, mask, frames)
        base = pd.DataFrame(np.tile(np.arange(12, 0, -1.), (200, 1)), index=days, columns=data["keys"])
        slip = base.copy()
        slip.iloc[165:, 0] = 8.5  # From first to fifth: outside the top two, inside the first six.
        same = lr.simulate(base, data, 150, 5, 0, top=2, keep=6)[1]["turnover"]
        self.assertAlmostEqual(lr.simulate(slip, data, 150, 5, 0, top=2, keep=6)[1]["turnover"], same)
        self.assertGreater(lr.simulate(slip, data, 150, 5, 0, top=2)[1]["turnover"], same)
        slip.iloc[165:, 0] = 0.
        self.assertGreater(lr.simulate(slip, data, 150, 5, 0, top=2, keep=6)[1]["turnover"], same)

    def test_benchmark_is_the_average_stock_less_costs(self):
        days, mask, frames = world(n=12, days=300)
        data = lr.build(days, mask, frames)
        free = fr.held_benchmark(data, 150, 0, 0.)
        mark = data["mark"]
        self.assertAlmostEqual(float((1 + free.iloc[:22]).prod()), float((mark.iloc[171] / mark.iloc[151]).mean()), places=10)
        self.assertLess(float((1 + fr.held_benchmark(data, 150, 0)).prod()), float((1 + free).prod()))

    def test_scores_never_change_when_the_future_does(self):
        days, mask, frames = world(n=40, days=450)
        before = fr.scores(lr.build(days, mask, frames))[1]["combo"]
        cut = 400
        for f in frames.values():
            f.loc[cut:, ["open", "high", "low", "close", "peTTM", "pbMRQ", "turn", "amount"]] *= 1.7
        after = fr.scores(lr.build(days, mask, frames))[1]["combo"]
        pd.testing.assert_frame_equal(before.iloc[:cut], after.iloc[:cut])
        self.assertTrue(before.iloc[cut - 1].notna().any())

    def test_value_signal_passes_and_noise_does_not(self):
        for bp, passed in ((0., False), (30., True)):
            stores = {n: world(start=s, bp=bp, seed=i) for i, (n, s) in enumerate((("early", "2009-01-01"), ("main", "2018-01-01")))}
            with patch.object(value, "load", side_effect=stores.get), patch.multiple(fr, TOP=20, KEEP=40):
                report = fr.run(log=lambda *_: None)
            self.assertEqual(report["verdict"]["fundamental"]["passed"], passed, report["verdict"]["fundamental"])
            self.assertIn("固定规则选股检验", fr.markdown(report))


if __name__ == "__main__":
    unittest.main()
