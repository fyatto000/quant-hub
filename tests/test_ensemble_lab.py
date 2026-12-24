import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

from backend import ensemble_lab as lab, research_history as hist
from backend.trading_calendar import CST


class CacheTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(hist, "CACHE", Path(folder)))
        self.day = date(2026, 12, 15)
        self.frame = pd.DataFrame({"date": pd.bdate_range(end="2026-12-16", periods=805),
                                   "open": 10., "close": 10., "high": 10., "low": 10.,
                                   "volume": 100., "amount": 1000.})

    def test_cutoff_and_cache_preserve_full_closed_history(self):
        self.assertEqual(hist.closed_day(datetime(2026,12,16,15,9,tzinfo=CST)), self.day)
        self.assertEqual(hist.closed_day(datetime(2026,12,15,15,10,tzinfo=CST)), self.day)
        self.assertEqual(hist.closed_day(datetime(2026,12,14,10,tzinfo=CST)), date(2026,12,11))
        with patch.object(hist,"_fetch_tencent_ohlcv",return_value=self.frame) as fetch:
            loaded = hist._load("600519", self.day, {"tencent"})
            again = hist._load("600519", self.day, set())
        self.assertEqual(fetch.call_count, 1)
        self.assertTrue(fetch.call_args.kwargs["require_qfq"])
        self.assertEqual(len(loaded), 800)
        self.assertEqual(again.date.iloc[-1].date(), self.day)
        self.assertEqual(again.provider.unique().tolist(), ["tencent"])
        with self.assertRaises(ValueError):
            hist._load("600519", date(2026,12,16), set())

    def test_research_does_not_accept_unadjusted_quote_rows(self):
        from backend import market_data as md
        rows = [["2026-12-15","10","10","10","10","100"]]
        with patch.object(md.httpx, "get") as get:
            get.return_value.json.return_value = {"data":{"sh600519":{"day":rows}}}
            parsed = md.parse_symbol("600519")
            self.assertTrue(md._fetch_tencent_ohlcv(parsed, 800, require_qfq=True).empty)
            self.assertEqual(len(md._fetch_tencent_ohlcv(parsed, 480)), 1)

    def test_reject_short_stale_and_mixed_history(self):
        for case in (self.frame.tail(480), self.frame.iloc[:-2], self.frame.assign(close=np.nan)):
            with self.assertRaises(ValueError):
                hist._validated(case, self.day)
        with patch.object(hist,"_fetch_tencent_ohlcv",return_value=pd.DataFrame()), \
                patch("backend.sina_history_worker.fetch",return_value=self.frame) as fallback:
            data = hist._load("688981",self.day,{"tencent","sina"})
            self.assertEqual(fallback.call_args.kwargs["adjust"], "qfq")
            self.assertEqual(data.provider.unique().tolist(), ["sina"])
        data.loc[100,"provider"] = "tencent"
        data.to_csv(hist.CACHE / "XSHG_688981.csv",index=False)
        with self.assertRaises(ValueError):
            hist._load("688981", self.day, set())


class RollingTests(unittest.TestCase):
    def setUp(self):
        self.rng = np.random.default_rng(29)
        self.dates = pd.bdate_range("2020-01-01",periods=200)
        self.syms = list("abcdefgh")
        self.values = self.rng.normal(size=(200,8))
        self.frame = pd.DataFrame(self.values, self.dates, self.syms)
        self.states = np.array(["defense_bear"] * 200)
        self.panel = {"dates":self.dates,"symbols":self.syms,"close":100 + self.frame,
                      "open":100 + self.frame,"net_fwd":self.frame / 100,
                      "cost_rate":dict.fromkeys(self.syms,.003)}

    def test_redundancy_prunes_inverse_and_weak_factors_with_stable_ties(self):
        rng = self.rng
        x = np.stack([self.values,-self.values,rng.normal(size=self.values.shape),
                      rng.normal(size=self.values.shape)], axis=2)
        ic = np.tile([.1,.05,-.2,.03],(200,1))
        keep, dropped = lab._select_features(x,ic,list("abcd"))
        self.assertEqual(keep,[0,3])
        self.assertEqual({d["name"] for d in dropped},{"b","c"})
        self.assertEqual(next(d["corr"] for d in dropped if d["name"] == "b"),1.)

    def test_regime_and_rolling_experts_ignore_unavailable_data(self):
        before = lab._states(self.panel)
        self.panel["close"].iloc[161:] *= 2
        pd.testing.assert_series_equal(before.iloc[:161], lab._states(self.panel).iloc[:161])
        features = {"x":self.frame.copy()}
        ic = {"x":pd.Series(.1,index=self.dates)}
        def run():
            return lab._rolling_experts(self.panel,features,ic,["x"],self.states,160,5)
        a, refits = run()
        self.assertEqual(refits[0]["last_train"],str(self.dates[154].date()))
        self.panel["net_fwd"].iloc[155:] *= -1
        features["x"].iloc[161:] *= -1
        ic["x"].iloc[155:] *= -1
        b, _ = run()
        for k in lab.EXPERTS:
            pd.testing.assert_series_equal(a[k].iloc[160],b[k].iloc[160])

    def test_blending_purges_labels_and_shrinks_to_equal(self):
        scores = dict(icir=self.frame,prism_moe=-self.frame,lgbm=self.frame.shift(1))
        a, equal, weights, _ = lab._blend(scores,self.panel,self.states,40,5)
        self.assertGreater(weights[0],weights[1])
        self.assertAlmostEqual(weights.sum(),1)
        self.assertLessEqual(weights.max(),2/3)
        np.testing.assert_allclose(a.iloc[75],equal.iloc[75])
        self.panel["net_fwd"].iloc[155:] *= -1
        b = lab._blend(scores,self.panel,self.states,40,5)[0]
        pd.testing.assert_series_equal(a.iloc[160], b.iloc[160])

    def test_one_missing_exit_excludes_same_period_for_every_group(self):
        scores = {"ensemble":self.frame,"equal":-self.frame}
        before, counts, gaps, _ = lab._matched(self.panel,scores,self.states,5)
        self.assertEqual(gaps,[])
        first = self.frame.iloc[110].idxmax()
        self.panel["open"].loc[self.dates[116],first] = np.nan
        after, kept, gaps, _ = lab._matched(self.panel,scores,self.states,5)
        self.assertEqual(len(gaps),1)
        self.assertEqual(kept["oos"],counts["oos"]-1)
        self.assertEqual(kept["holdout"],counts["holdout"])
        for k in scores:
            self.assertEqual(before[k]["holdout"],after[k]["holdout"])

    def test_experiment_unlocks_on_failure(self):
        with patch.object(lab,"load_history",side_effect=ValueError("no prices")):
            with self.assertRaisesRegex(ValueError,"no prices"):
                lab.run_experiment()
        self.assertFalse(lab.lab._LOCK.locked())
