"""Industry download, grouping, and removal of industry, beta and size bets."""
import json
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from backend import controlled_research as cr, fundamental_research as fr, long_history as store, long_research as lr, value_history as value
from tests.test_p34_value import world


class Reply:
    error_code, error_msg, fields = "0", "", ["updateDate", "code", "code_name", "industry", "industryClassification"]

    def __init__(self, rows):
        self.left = list(rows)

    def next(self):
        return bool(self.left)

    def get_row_data(self):
        return self.left.pop(0)


class Industry(unittest.TestCase):
    def test_download_resumes_and_latest_label_wins(self):
        asked = []

        def query(date):
            asked.append(date)
            if date < "2012":
                return Reply([])
            return Reply([["", "sh.600001", "", "C39计算机" if date < "2020" else "I65软件", ""],
                          ["", "sh.600002", "", "J66货币金融" if date < "2020" else "", ""]])
        source = types.SimpleNamespace(api=types.SimpleNamespace(query_stock_industry=query), login=lambda: None)
        with tempfile.TemporaryDirectory() as tmp, patch.object(store, "ROOT", Path(tmp)):
            with self.assertRaises(FileNotFoundError):
                cr.load_industry()
            cr.download_industry(source, pause=0, log=lambda *_: None)
            self.assertEqual(asked, cr.SNAPSHOTS)
            cr.download_industry(source, pause=0, log=lambda *_: None)
            self.assertEqual(len(asked), len(cr.SNAPSHOTS))
            self.assertEqual(cr.load_industry(), {"XSHG:600001": "I65软件", "XSHG:600002": "J66货币金融"})

    def test_broken_paging_is_an_error(self):
        full = [["", f"sh.{i:06d}", "", "C39", ""] for i in range(store.PAGE)]
        source = types.SimpleNamespace(api=types.SimpleNamespace(q=lambda: Reply(full)), login=lambda: None)
        with patch.object(cr.time, "sleep"), self.assertRaises(store.SourceError):
            cr._all_rows(source, "q")
        source.api.q = lambda: Reply(full + full[:5])
        self.assertEqual(len(cr._all_rows(source, "q")), store.PAGE + 5)

    def test_small_groups_are_merged(self):
        keys = [f"k{i}" for i in range(40)]
        labels = {k: "C39电子" if i < 10 else "C26化工" if i < 14 else "C27医药" if i < 20 else "J66银行" if i < 30 else "K70地产"
                  for i, k in enumerate(keys) if i < 33}
        got = cr.groups(keys, pd.DataFrame(True, index=range(3), columns=keys), labels)
        self.assertEqual((got["k0"], got["k10"], got["k15"], got["k25"]), ("C39", "C", "C", "J66"))
        self.assertEqual((got["k31"], got["k39"]), ("其他", "其他"))


class Control(unittest.TestCase):
    def test_bets_are_gone_and_the_rest_of_the_score_stays(self):
        rng = np.random.default_rng(0)
        keys = [f"k{i}" for i in range(400)]
        group = pd.Series([f"C{10 + i % 10}" for i in range(400)], index=keys)
        make = lambda x: pd.DataFrame(np.tile(x, (2, 1)), columns=keys)
        size, risk, own = rng.uniform(-1, 1, 400), rng.uniform(-1, 1, 400), rng.normal(size=400)
        score = make(own + 2 * size - 3 * risk + np.arange(400) % 10)
        got = cr.remove_bets(score, make(size), make(risk), group).iloc[0]
        self.assertLess(abs(got.corr(pd.Series(size, keys))), .05)
        self.assertLess(abs(got.corr(pd.Series(risk, keys))), .05)
        self.assertLess(got.groupby(group).mean().abs().max(), .06)
        self.assertGreater(got.corr(pd.Series(own, keys), method="spearman"), .95)

    def test_beta_matches_a_direct_estimate_and_ignores_the_future(self):
        days, mask, frames = world(n=30, days=420)
        data = lr.build(days, mask, frames)
        got = cr.beta(data)
        ret = data["mark"].pct_change()
        market, k = ret.mean(axis=1), data["keys"][3]
        x, y = market.iloc[151:401], ret[k].iloc[151:401]
        self.assertAlmostEqual(got.iloc[400][k], y.cov(x) / x.var(), places=6)
        for f in frames.values():
            f.loc[401:, ["open", "high", "low", "close"]] *= 2
        pd.testing.assert_series_equal(cr.beta(lr.build(days, mask, frames)).iloc[400], got.iloc[400])

    def test_unchanged_row_reproduces_p34(self):
        stores = {n: world(start=s, bp=30, seed=i) for i, (n, s) in enumerate((("early", "2009-01-01"), ("main", "2018-01-01")))}
        labels = {k: f"C{10 + i % 8}" for i, k in enumerate(stores["main"][2])}
        with tempfile.TemporaryDirectory() as tmp, patch.object(store, "ROOT", Path(tmp)), \
                patch.object(value, "load", side_effect=stores.get), patch.multiple(fr, TOP=20, KEEP=40):
            old = fr.run(log=lambda *_: None)
            (store.ROOT / "p34.json").write_text(json.dumps(old), encoding="utf-8")
            new = cr.run(labels, log=lambda *_: None)
            self.assertTrue(new["p34_reproduced"])
            self.assertTrue(new["verdict"]["controlled"]["passed"])
            self.assertIn("控制风险后", cr.markdown(new))
            old["stores"]["main"]["scores"][0]["net"]["ann"] += .1
            (store.ROOT / "p34.json").write_text(json.dumps(old), encoding="utf-8")
            self.assertFalse(cr.reproduced(new["stores"]))
            with self.assertRaises(ValueError):
                cr.run({}, log=lambda *_: None)


if __name__ == "__main__":
    unittest.main()
