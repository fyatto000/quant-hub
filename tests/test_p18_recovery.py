"""P18: provider boundaries, per-symbol recovery and adjusted-series integrity."""
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import pandas as pd

from backend import adjusted_sources as src, market_quality as mq, research_history as hist
from backend import data_providers as registry, full_evolution as full, market_data as md
from backend.trading_calendar import CST

DAY = date(2026, 12, 17)
SYMBOL = "XSHG:688981"


class RecoveryTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(hist, "CACHE", root))
        self.enterContext(patch.object(mq, "REPORT", root/"report.json"))
        self.enterContext(patch.object(mq, "OHLCV_CACHE_DIR", root/"other"))
        self.enterContext(patch.object(hist, "get_pool_symbols", return_value=["688981"]))
        clock = self.enterContext(patch.object(mq, "datetime"))
        clock.now.return_value = datetime(2026, 12, 17, 16, tzinfo=CST)
        self.providers = self.enterContext(patch.object(md.provider_registry, "list_providers"))
        self.select("tencent", "sina")
        self.path = root/"XSHG_688981.csv"
        self.data = pd.DataFrame(dict(date=pd.bdate_range(end=DAY, periods=800), open=10., close=10.,
                                      low=9., high=11., volume=200., amount=2000.))

    def test_preview_refills_only_unclassified_holdings_and_rechecks(self):
        from backend import evolution_steps as jobs
        etf = "XSHG:510300"
        fresh = "XSHG:600900"
        groups = {fresh: "电力", etf: "ETF"}
        with patch.object(jobs, "_rows", return_value=[(etf,), (fresh,), (SYMBOL,)]), patch(
                "backend.portfolio_risk.classifications", side_effect=[
                    (groups, set()), ({SYMBOL: "半导体"}, set()), (groups, set()), ({}, set()),
                    ({**groups, SYMBOL: "半导体"}, set())]), patch(
                "backend.fundamentals_store.sync_pool_fundamentals", return_value={"fetched": 1}) as sync:
            self.assertEqual(jobs._refresh_held_fundamentals(1), 1)
            sync.assert_called_once_with(symbols=[SYMBOL], force_refresh=True, require_industry=True)
            with self.assertRaisesRegex(ValueError, SYMBOL):
                jobs._refresh_held_fundamentals(1)
            self.assertEqual(jobs._refresh_held_fundamentals(1), 0)
            self.assertEqual(sync.call_count, 2)

    def test_failed_classification_refresh_preserves_prior_snapshot(self):
        from backend import fundamentals_store as funds
        path = self.path.with_suffix(".parquet")
        valid = {SYMBOL: dict(symbol=SYMBOL, source="fixture", industry="半导体")}
        with patch.object(funds.provider_registry, "fetch_fundamentals", side_effect=[(valid, {}), ({}, {})]):
            def sync():
                return funds.sync_pool_fundamentals(symbols=[SYMBOL], store_path=path,
                                                    force_refresh=True, require_industry=True)
            self.assertEqual(sync()["fetched"], 1)
            original = path.read_bytes()
            self.assertEqual(sync()["fetched"], 0)
            self.assertEqual(path.read_bytes(), original)

    def select(self, *sources):
        self.providers.return_value = {"ohlcv":[dict(id=k, enabled=k in sources, in_cooldown=False)
                                                for k in ("tencent","sina","yfinance","akshare_em","tdx")]}

    def test_688981_stale_replaced_and_retries_reuse_verified_digest(self):
        stale = self.data.iloc[:-1].assign(provider="sina")
        stale.to_csv(self.path, index=False)
        with patch.object(hist, "_source", side_effect=[pd.DataFrame(),stale,self.data]) as get, \
             patch.object(mq, "_peer_quote",return_value=self.data.iloc[-1]) as peer:
            first = mq.scheduled()
            self.assertEqual(first["confirmed"], 1)
            self.assertEqual(first["recovered"][0]["via"], "新浪因子")
            self.assertEqual([t.args[2] for t in get.call_args_list], ["tencent","sina","sina_factors"])
            self.assertEqual(mq.scheduled()["confirmed"], 1)
            self.assertEqual(peer.call_count, 1)
            self.assertEqual(get.call_count, 3)
            self.assertEqual(hist.cached_frame(SYMBOL, DAY).provider.unique().tolist(), ["sina"])
            self.data.assign(provider="sina",volume=201).to_csv(self.path,index=False)
            mq.scheduled()
            self.assertEqual(peer.call_count, 2)

    def test_switch_respects_enabled_source_and_prior_conflict(self):
        self.data.assign(provider="sina").to_csv(self.path,index=False)
        with patch.object(mq,"_peer_quote",return_value=self.data.assign(close=10.3).iloc[-1]):
            self.assertEqual(mq.scheduled()["blocked"], 1)
        self.select("yfinance")
        with patch.object(hist,"_source",return_value=self.data) as get, patch.object(mq,"_peer_quote") as peer:
            self.assertEqual(mq.scheduled()["blocked"], 1)
            self.assertEqual(get.call_args.args[2],"yfinance")
            peer.assert_not_called()
            with self.assertRaisesRegex(ValueError, "冲突"):
                mq.require_clean({SYMBOL:hist.cached_frame(SYMBOL, DAY)}, DAY)
        self.select("yfinance","tencent")
        with patch.object(mq,"_peer_quote",return_value=self.data.iloc[-1]):
            self.assertEqual(mq.scheduled()["confirmed"],1)
        self.select("yfinance")
        self.assertEqual(mq.scheduled()["single"],1)
        self.assertEqual(mq.inspect()["confirmed"],0)

    def test_overseas_only_never_tries_a_domestic_peer(self):
        self.select("yfinance")
        with patch.object(src,"yahoo",return_value=self.data), patch.object(mq,"_peer_quote") as peer:
            r = mq.scheduled()
            self.assertEqual((r["single"],r["mode"],r["blocked"]), (1,"仅海外",0))
            peer.assert_not_called()
        self.assertEqual(hist.cached_frame(SYMBOL, DAY).attrs["price_basis"],"auto_adjust")

    def test_disabled_and_cooling_providers_not_queried(self):
        self.select("sina")
        self.providers.return_value["ohlcv"][1]["in_cooldown"] = True
        with patch.object(hist,"_source") as get:
            result = mq.scheduled()
            self.assertEqual(result["blocked"],1)
            self.assertIn("冷却",str(result["issues"]))
            get.assert_not_called()

    def test_reject_raw_and_stale_report_source_without_replacing_cache(self):
        self.data.iloc[:-1].assign(provider="sina").to_csv(self.path,index=False)
        previous = self.path.read_bytes()
        self.select("tdx")
        raw = self.data.copy()
        raw.attrs["price_basis"] = "raw"
        with patch.object(md, "_fetch_tdx_ohlcv"), patch.object(hist, "_fetch_tdx_ohlcv", return_value=raw):
            r = mq.scheduled()
        self.assertEqual(self.path.read_bytes(),previous)
        self.assertEqual(r["issues"][0]["name"],"中芯国际")
        self.assertIn("通达信",r["issues"][0]["attempts"])
        self.assertIn("2026-12-16",str(r["issues"]))

    def test_adjustments_use_effective_dates_and_do_not_modify_volume(self):
        raw = self.data.tail(2).rename(columns={"date":"day"})
        result = src.sina_series(raw, [{"d":"2026-12-17","f":1},{"d":"1900-01-01","f":2}])
        self.assertEqual(result.close.tolist(),[5.,10.])
        self.assertEqual(result.volume.tolist(),[200.,200.])
        with self.assertRaises(ValueError):
            src.sina_series(raw,[{"d":"2026-12-17","f":1}])
        with self.assertRaises(ValueError):
            src.sina_series(raw,[{"d":"1900-01-01","f":2}])

    @staticmethod
    def chart(prices, clocks):
        return dict(meta={"symbol":"688981.SS"},
                    timestamp=[datetime.fromisoformat(t+"+08:00").timestamp() for t in clocks],
                    indicators=dict(quote=[dict(open=prices,close=[10.,10.],high=[11.,11.],
                                                low=[9.,9.],volume=[100.,100.])],
                                    adjclose=[dict(adjclose=[5.,10.])]))

    def test_yahoo_verifies_bad_open_and_rejects_disagreement(self):
        daily = self.chart([10.,15.],["2026-12-16T09:30","2026-12-17T09:30"])
        tape = self.chart([9.5,10.],["2026-12-17T09:30","2026-12-17T15:00"])
        with patch.object(src,"_chart",return_value=tape):
            result = src.yahoo_series(daily,"688981.SS")
            self.assertEqual(result.open.tolist(),[5.,9.5])
            self.assertEqual(result.close.tolist(),[5.,10.])
        other = self.chart([9.8,10.],["2026-12-17T09:30","2026-12-17T15:00"])
        with patch.object(src,"_chart",side_effect=[tape,other]), self.assertRaises(ValueError):
            src.yahoo_series(daily,"688981.SS")
        with self.assertRaises(ValueError):
            src.yahoo_series(daily,"000001.SZ")

    def test_switch_persists_selection_and_does_not_change_priority(self):
        path = self.path.with_suffix(".json")
        for cycle in range(2):
            r = registry.DataProviderRegistry(path)
            for name in src.LABELS:
                r.register_ohlcv(registry.OHLCVProvider(id=name,label=name,priority=17))
            if not cycle:
                r.set_ohlcv_mode("overseas")
            rows = r.list_providers()["ohlcv"]
            self.assertEqual([p["id"] for p in rows if p["enabled"]], ["yfinance"])
            self.assertTrue(all(p["priority"] == 17 for p in rows))
        r.set_ohlcv_mode("domestic")
        self.assertFalse(r.available_ohlcv("yfinance"))
        r.set_ohlcv_mode("mixed")
        self.assertTrue(r.available_ohlcv("yfinance"))
        with self.assertRaises(ValueError):
            r.set_ohlcv_mode("invalid")

    def test_independent_work_requires_known_disjoint_symbols(self):
        steps = {"market_quality":dict(ok=False,summary={"blocked":1, "issues":[{"symbol":SYMBOL}]})}
        with patch("backend.quant_universe.get_pool_symbols",return_value=["600519"]):
            self.assertTrue(full._unaffected("conditions",steps))
        self.assertFalse(full._unaffected("conditions",steps))
        self.assertFalse(full._unaffected("settle_review",steps))
        self.assertFalse(full._unaffected("paper_execute",steps))
        retry = full._retry(steps,datetime(2026,12,17,16,tzinfo=CST),5,str(DAY))
        self.assertEqual(retry,"2026-12-17T16:15:00+08:00")
        self.assertIsNone(full._retry(steps,datetime(2026,12,17,23,55,tzinfo=CST),5,str(DAY)))
