"""Point-in-time pool outside the two indexes, the equal-weight account and the two fixed uses."""
import json
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from backend import controlled_research as cr, fundamental_research as fr, long_history as store, long_research as lr
from backend import smallcap_research as sc, value_history as value
from tests.test_p34_value import world
from tests.test_p35_controlled import Reply

COLUMNS = ["code", "tradeStatus", "code_name"]


class Source:
    def __init__(self, fail_at=None):
        self.asked, self.lists, self.fail_at = [], 0, fail_at
        self.api = types.SimpleNamespace(query_all_stock=self.listing)

    def login(self):
        pass

    def listing(self, day):
        self.lists += 1
        # One new listing in 2011 and one delisting in 2012, plus an index and a fund that must be ignored.
        codes = [f"sh.60{i:04d}" for i in range(1200) if not (i == 7 and day < "2011-01-01") and not (i == 8 and day > "2012-01-01")]
        reply = Reply([[c, "1", ""] for c in codes + ["sh.000001", "sz.399001", "sh.510300", "bj.920001"]])
        reply.fields = COLUMNS
        return reply

    def rows(self, name, code, fields, start_date, end_date, **_):
        self.asked.append((code, start_date, end_date))
        if self.fail_at and len(self.asked) == self.fail_at:
            raise store.SourceError("stopped")
        days = pd.bdate_range(start_date, end_date)[:0 if code == "sh.600011" else 3]
        return pd.DataFrame({c: days.strftime("%Y-%m-%d") if c == "date" else "0" if c == "isST" else "1" for c in fields.split(",")})


class Pool(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(store, "ROOT", root / "long"))
        self.enterContext(patch.object(value, "EARLY", root / "early"))
        self.enterContext(patch.object(sc, "ROOT", root / "small"))
        for name, start, end in (("early", "2010-01-01", "2012-12-31"), ("main", "2016-01-01", "2017-12-31")):
            base, days = sc.source_store(name), pd.bdate_range(start, end)
            months = pd.Series(days, index=days).groupby(days.to_period("M")).first()
            # Stock 5 is promoted into the index half way through. The rest are members throughout.
            rows = [dict(date=m, index="hs300", code=f"sh.60{i:04d}") for j, m in enumerate(months) for i in (*range(20, 1200), *((5,) if j >= 12 else ()))]
            store._write(pd.DataFrame(rows), base / "members.parquet")
            store._write(pd.DataFrame({"date": days}), base / "calendar.parquet")
            (base / "manifest.json").write_text(json.dumps(dict(start=start, end=end)), encoding="utf-8")

    def test_download_resumes_and_the_pool_uses_no_hindsight(self):
        source = Source(fail_at=6)
        with self.assertRaises(store.SourceError):
            sc.download(source, pause=0, log=lambda *_: None)
        with self.assertRaises(FileNotFoundError):
            sc.load("early")
        done, lists = {c for c, *_ in source.asked[:5]}, source.lists
        source.asked = [None] * 10
        sc.download(source, pause=0, log=lambda *_: None)
        asked = source.asked[10:]
        self.assertEqual(source.lists, lists + 24)  # Only the main store still needed its lists.
        self.assertFalse(done & {c for c, a, _ in asked if a < "2013"})
        self.assertIn(("sh.600007", "2010-11-24", "2012-12-31"), asked)
        self.assertEqual({c for c, a, _ in asked if a > "2013"}, {c for c in (f"sh.60{i:04d}" for i in range(20)) if sc.sampled(c, "main")} - {"sh.600008"})
        days, mask, frames = sc.load("early")
        self.assertEqual(len(frames), 20)
        self.assertEqual([k for k, f in frames.items() if f.empty], ["XSHG:600011"])
        self.assertEqual(sum(c == "sh.600011" and a < "2013" for c, a, _ in asked), 2)  # Asked twice before it is accepted.
        promoted = mask["XSHG:600005"]
        self.assertTrue(promoted[:"2010-12-31"].all())
        self.assertFalse(promoted["2011-01-03":].any())
        self.assertFalse(mask["XSHG:600007"][:"2010-12-31"].any())
        self.assertFalse(mask["XSHG:600008"]["2012-02-01":].any())

    def test_one_stock_in_three_is_read_after_2015(self):
        codes = [f"sz.{i:06d}" for i in range(6000)]
        self.assertAlmostEqual(np.mean([sc.sampled(c, "main") for c in codes]), 1 / 3, delta=.03)
        self.assertTrue(all(sc.sampled(c, "early") for c in codes))


class Account(unittest.TestCase):
    def data(self, n=4, days=70):
        idx = pd.bdate_range("2024-01-01", periods=days)
        flat = pd.DataFrame(1., index=idx, columns=[f"XSHG:60{i:04d}" for i in range(n)])
        no = flat.ne(1.)
        return dict(days=idx, keys=list(flat), open=flat.copy(), close=flat.copy(), mark=flat.copy(), locked_up=no.copy(), locked_down=no.copy(),
                    eligible=~no)

    def test_costs_and_locked_stocks(self):
        d = self.data()
        buy, sell = lr.trade_costs(d["days"][0])
        ret, turnover = sc.hold(d["eligible"], d, 0, 0, 1.)
        self.assertAlmostEqual(float((1 + ret).prod()), 1 / (1 + buy), places=6)  # Bought once, never traded again.
        chosen = d["eligible"].copy()
        chosen.iloc[15:, 0] = False
        ret, _ = sc.hold(chosen, d, 0, 0, 1.)
        cost = 1 - float((1 + ret).prod())
        self.assertAlmostEqual(cost, buy + .25 * (buy + sell), delta=2e-5)
        # The rejected stock opens at its lower limit on the review day, so its loss is still suffered.
        d["locked_down"].iloc[21, 0] = True
        d["open"].iloc[21:, 0] = d["close"].iloc[21:, 0] = d["mark"].iloc[21:, 0] = .9
        ret, _ = sc.hold(chosen, d, 0, 0, 0.)
        self.assertAlmostEqual(float((1 + ret).prod()), .975, places=6)
        d["locked_down"].iloc[21, 0] = False
        d["open"].iloc[21, 0] = np.nan  # A halted stock keeps its last value.
        d["mark"].iloc[21, 0] = 1.
        ret, _ = sc.hold(chosen, d, 0, 0, 0.)
        self.assertAlmostEqual(float(ret.iloc[21]), 0., places=9)
        self.assertAlmostEqual(float((1 + ret).prod()), .975, places=6)

    def test_a_dropped_stock_returns_only_after_a_clear_recovery(self):
        d = self.data(5, 90)
        score = pd.DataFrame(np.tile([5., 4., 3., 2., 1.], (90, 1)), index=d["days"], columns=d["keys"])
        score.iloc[20:40] = [5., 4., 3., 1., 2.]   # The last stock is now second worst, still inside the band.
        score.iloc[40:60] = [5., 4., 1., 2., 3.]
        score.iloc[60:, 2] = np.nan                # A missing score does not bring a dropped stock back.
        got = sc.without_worst(score, d, 0, 0)
        self.assertEqual([list(got.iloc[t]) for t in (0, 20, 40, 60)],
                         [[True] * 4 + [False], [True] * 3 + [False] * 2, [True, True, False, False, True], [True, True, False, True, True]])

    def test_equal_weight_matches_a_direct_calculation(self):
        rng, d = np.random.default_rng(0), self.data(30, 61)
        close = pd.DataFrame(np.cumprod(1 + rng.normal(0, .02, (61, 30)), 0), index=d["days"], columns=d["keys"])
        d.update(close=close, mark=close, open=close.shift(1).fillna(1.))
        ret, _ = sc.hold(d["eligible"], d, 0, 0, 0.)
        nav = 1.
        for a, b in ((0, 20), (20, 40), (40, 60)):
            nav *= float((close.iloc[b] / close.iloc[a]).mean())
        self.assertAlmostEqual(float((1 + ret).prod()), nav, places=9)


class Study(unittest.TestCase):
    def test_whole_run_and_report(self):
        for bp, passed in ((0., False), (30., True)):
            stores = {n: world(n=240, start=s, bp=bp, seed=i) for i, (n, s) in enumerate((("early", "2009-01-01"), ("main", "2018-01-01")))}
            labels = {k: f"C{10 + i % 8}" for i, k in enumerate(stores["main"][2])}
            for _, _, frames in stores.values():
                frames["XSHG:600003"] = frames["XSHG:600003"].iloc[:0]  # A stock without bars is simply never held.
            with patch.object(sc, "load", side_effect=stores.get), patch.multiple(fr, TOP=30, KEEP=60):
                report = sc.run(labels, log=lambda *_: None)
            self.assertEqual({k: v["passed"] for k, v in report["verdict"].items()}, dict(best=passed, avoid=passed))
            self.assertIn("剔除得分最低的 20%", sc.markdown(report))
            json.dumps(report)

    def test_score_is_the_p35_score_when_no_stock_is_thin(self):
        loaded = world(n=150, bp=20)
        labels = {k: f"C{10 + i % 8}" for i, k in enumerate(loaded[2])}
        kept = {}
        real = cr.remove_bets

        def spy(*args):
            kept[len(kept)] = real(*args)
            return kept[len(kept) - 1]
        with patch.object(sc, "load", return_value=loaded), patch.object(value, "load", return_value=loaded), patch.object(sc, "THIN", 0.), \
                patch.multiple(fr, TOP=20, KEEP=40), patch.object(cr, "remove_bets", side_effect=spy):
            sc.test_store("main", labels, log=lambda *_: None)
            cr.test_store("main", labels, log=lambda *_: None)
        pd.testing.assert_frame_equal(kept[0], kept[1])


if __name__ == "__main__":
    unittest.main()
