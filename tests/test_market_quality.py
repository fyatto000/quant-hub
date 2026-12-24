import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from backend import market_data as md, market_quality as mq, research_history as rh
from backend import bar_quality as bars, system_ops as ops, rd_agent_service as rd
from backend.trading_calendar import CST


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 15, 16, tzinfo=CST)


DAY = Clock.now().date()
NAME = "XSHG:688041"


class MarketQualityTests(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(rh, "CACHE", path))
        self.enterContext(patch.object(mq, "REPORT", path / "report.json"))
        self.enterContext(patch.object(mq, "OHLCV_CACHE_DIR", path/"other"))
        self.enterContext(patch.object(mq, "datetime", Clock))
        self.enterContext(patch.object(rh, "get_pool_symbols", return_value=["688041"]))
        self.path = path / "XSHG_688041.csv"
        self.frame = pd.DataFrame(dict(date=pd.bdate_range(end=DAY, periods=800), open=10.,
                                       high=11., low=9., close=10., volume=1000., amount=10000.,
                                       provider="tencent", volume_unit="shares"))
        self.frame.to_csv(self.path, index=False)
        providers = [dict(id=name, enabled=True, in_cooldown=False) for name in ("tencent", "sina")]
        self.enterContext(patch.object(md.provider_registry, "list_providers", return_value={"ohlcv": providers}))

    def test_delayed_sina_daily_uses_only_a_valid_same_session_snapshot(self):
        from backend import adjusted_sources as src
        stale = self.frame.iloc[:-1]
        def response(code="sh688041", stamp="2026-12-15,15:01:04", close="10"):
            cols = ["样本", "10", "9.7", close, "11", "9", "0", "0", "1000"] + ["0"]*21 + [stamp, "00"]
            return ('var hq_str_' + code + '="' + ','.join(cols) + '";').encode("gb18030")
        with patch.object(mq, "_fetch_sina_ohlcv", return_value=stale), patch.object(src.httpx, "get") as get:
            get.return_value.content = response()
            row = mq.inspect(True)["rows"][0]
            self.assertEqual(row["check"]["peer_route"], "新浪收盘快照")
            self.assertFalse(row["errors"])
            for bad in (response("sh600000"), response(stamp="2026-12-14,15:30:00"),
                        response(stamp="2026-12-15,14:59:59"), response(close="12")):
                get.return_value.content = bad
                with self.assertRaises(ValueError):
                    mq._peer_quote(NAME, "sina", DAY)

    def test_open_conflict_describes_open_even_if_closes_match(self):
        with patch.object(mq, "_peer_quote", return_value=self.frame.assign(open=10.5).iloc[-1]):
            report = mq.scheduled()
            self.assertEqual(report["blocked"], 1)
            self.assertIn("开盘 10 / 10.5", report["issues"][0]["attempts"]["对照"])
            self.assertEqual(mq.inspect()["rows"][0]["check"]["fields"], ["open"])

    def test_yahoo_date_alone_does_not_prove_a_closed_bar(self):
        from backend import adjusted_sources as src
        with patch.object(src, "_chart") as fetch, patch.object(src, "yahoo_series") as build:
            for minute in (None, Clock.now().replace(hour=14, minute=59), Clock.now().replace(day=14)):
                fetch.return_value = {"meta": {"regularMarketTime": minute and minute.timestamp()}}
                with self.assertRaises(ValueError):
                    rh._source(md.parse_symbol(NAME), DAY, "yfinance")
            build.assert_not_called()
            fetch.return_value = {"meta": {"regularMarketTime": Clock.now().timestamp()}}
            rh._source(md.parse_symbol(NAME), DAY, "yfinance")
            build.assert_called_once()

    def test_fallback_is_not_cached_and_next_fetch_retries_provider(self):
        local = mq.REPORT.parent
        with patch.object(md, "OHLCV_CACHE_DIR", local), patch.object(md, "_OHLCV_CACHE", {}), \
                patch.object(md, "_LAST_DATA_SOURCE", {}), patch.object(md, "resolve_chinese_name", return_value="样本"), \
                patch.object(md, "_patch_intraday_bar_if_needed", side_effect=lambda parsed, frame, label: (frame, label)), \
                patch.object(md.provider_registry, "fetch_ohlcv_candidates",
                             side_effect=[([], None), ([("腾讯", 10, self.frame)], None)]) as fetch:
            self.assertTrue(md.fetch_daily_ohlcv(NAME, 40)[2].attrs["fallback_bar"])
            self.assertEqual(md._OHLCV_CACHE, {})
            self.assertFalse(md.fetch_daily_ohlcv(NAME, 40)[2].attrs["fallback_bar"])
            self.assertEqual(fetch.call_count, 2)

    def test_screen_restores_only_matching_double_checked_history(self):
        from backend import backtest_engine as engine
        with patch.object(mq, "_peer_quote", return_value=self.frame.iloc[-1]):
            mq.inspect(True)
        prior = self.frame.tail(480).assign(close=9.)
        frames = {NAME: prior}
        meta = {NAME: {"source":"cached_stale"}}
        errors = [{"symbol":"688041"}, {"symbol":"000001"}]
        with patch("backend.quant_universe.get_pool_symbols", return_value=["688041"]):
            self.assertEqual(engine._restore_screen_history(frames, meta, errors), [NAME])
        self.assertEqual(errors, [{"symbol":"000001"}])
        self.assertEqual(meta[NAME]["source"], "verified_close")
        self.assertEqual(len(frames[NAME]), 480)
        self.assertTrue(frames[NAME].close.eq(10.).all())
        self.assertTrue(prior.close.eq(9.).all())
        with patch.object(rh, "enabled_sources", return_value=("tencent",)):
            self.assertIsNone(mq.verified_screen_frame(NAME, 480))
        with patch.object(mq, "_peer_quote", return_value=self.frame.assign(open=10.7).iloc[-1]):
            mq.inspect(True)
        self.assertIsNone(mq.verified_screen_frame(NAME, 480))
        with patch.object(mq, "_peer_quote", return_value=self.frame.iloc[-1]):
            mq.inspect(True)
        self.frame.assign(close=10.1).to_csv(self.path, index=False)
        self.assertIsNone(mq.verified_screen_frame(NAME, 480))

    def test_raw_and_legacy_volume_units(self):
        raw = [["2026-12-15", "10", "10", "10", "10", "12345"]]
        with patch.object(md.httpx, "get") as get:
            get.return_value.json.return_value = {"data": {s: {"qfqday": raw} for s in ("sh688041", "sh600519")}}
            for symbol, expected in ((NAME, 12345.), ("600519", 1234500.)):
                result = md._fetch_tencent_ohlcv(md.parse_symbol(symbol), 800, require_qfq=True)
                self.assertEqual(result.volume.iloc[-1], expected)
                self.assertEqual(result.amount.iloc[-1], 10*expected)
        self.frame.drop(columns="volume_unit").assign(volume=100000.).to_csv(self.path, index=False)
        data = rh.cached_frame(NAME, DAY)
        self.assertTrue(data.attrs["corrected_volume"])
        self.assertEqual(data.volume.iloc[-1], 1000)
        self.assertEqual(data.amount.iloc[-1], 10000.)
        self.assertEqual(pd.read_csv(self.path).volume.iloc[-1], 100000.)
        data.to_csv(self.path, index=False)
        self.assertEqual(rh.cached_frame(NAME, DAY).volume.iloc[-1], 1000.)
        self.frame.drop(columns="volume_unit").assign(provider="sina").to_csv(self.path, index=False)
        self.assertEqual(rh.cached_frame(NAME, DAY).volume.iloc[-1], 1000.)

    def test_conflict_persists_across_failed_retry_and_clears_on_recheck(self):
        with patch.object(mq, "_peer_quote") as peer:
            self.assertEqual(mq.inspect()["single"], 1)
            peer.assert_not_called()
            self.assertFalse(mq.REPORT.exists())
            peer.return_value = self.frame.assign(close=10.2).iloc[-1]
            self.assertEqual(mq.inspect(True)["blocked"], 1)
            peer.side_effect = ValueError("provider unavailable")
            self.assertEqual(mq.inspect(True)["blocked"], 1)
            with self.assertRaisesRegex(ValueError, "冲突"):
                mq.require_uncontested(NAME, str(DAY))
            with self.assertRaisesRegex(ValueError, "冲突"):
                mq.require_clean({NAME:rh.cached_frame(NAME, DAY)}, DAY)
            with self.assertRaisesRegex(ValueError, "冲突"):
                rd._check_pool({NAME:self.frame}, {}, [], str(DAY), 1)
            peer.side_effect = None
            peer.return_value = self.frame.iloc[-1]
            self.assertEqual(mq.inspect(True)["confirmed"], 1)
        mq.require_clean({NAME:rh.cached_frame(NAME, DAY)}, DAY)
        self.frame.assign(volume=1001.).to_csv(self.path, index=False)
        self.assertEqual(mq.inspect()["single"], 1)

    def test_peer_is_exact_session_only_and_volume_mismatch_blocks(self):
        extra = self.frame.tail(1).assign(date=pd.Timestamp("2026-12-16"), close=10.5)
        raw = pd.concat([self.frame, extra])
        with patch.object(mq, "_fetch_sina_ohlcv", return_value=raw):
            self.assertEqual(mq._peer_quote(NAME, "sina", DAY).close, 10.)
            raw.attrs["price_basis"] = "qfq"
            with self.assertRaises(ValueError):
                mq._peer_quote(NAME, "sina", DAY)
        with patch.object(mq, "_peer_quote", return_value=self.frame.assign(volume=100000.).iloc[-1]):
            self.assertEqual(mq.inspect(True)["blocked"], 1)

    def test_unavailable_provider_never_counts_as_two_sources(self):
        with patch.object(md.provider_registry, "list_providers", return_value={"ohlcv": []}), \
                patch.object(mq, "_peer_quote") as peer:
            report = mq.scheduled()
            self.assertEqual((report["confirmed"], report["single"]), (0, 1))
            peer.assert_not_called()
        with patch.object(mq, "_peer_quote", return_value=self.frame.iloc[-1]):
            self.assertEqual(mq.inspect(True)["confirmed"], 1)
        self.assertEqual(mq.inspect()["confirmed"], 1)

    def test_invalid_rows_stale_caches_and_jumps(self):
        for bad in (self.frame.assign(high=9.99), self.frame.assign(volume=-1), self.frame.iloc[:-1]):
            bad.to_csv(self.path, index=False)
            self.assertEqual(mq.inspect()["blocked"], 1)
        self.frame.loc[799, ["close", "high"]] = 14.
        self.frame.to_csv(self.path, index=False)
        with self.assertRaisesRegex(ValueError, "跳变"):
            mq.require_clean({NAME: rh.cached_frame(NAME, DAY)}, DAY)

    def test_entire_adjusted_series_fallback(self):
        self.path.unlink()
        with patch.object(rh, "_fetch_tencent_ohlcv", side_effect=TimeoutError), \
                patch("backend.sina_history_worker.fetch", return_value=self.frame) as sina:
            data = rh._load(NAME, DAY, {"sina", "tencent"})
            self.assertTrue(data.provider.eq("sina").all())
            self.assertEqual(sina.call_args.kwargs["adjust"], "qfq")
        self.assertTrue(rh.cached_frame(NAME, DAY).provider.eq("sina").all())

    def test_actions_are_ordered_not_repeated_or_applied_early(self):
        def action(day, **terms):
            return dict(category=1, year=2026, month=12, day=day, **terms)
        x = self.frame.tail(3).copy()
        x["date"] = pd.to_datetime(["2026-12-10","2026-12-11","2026-12-14"])
        payout, split = action(11, fenhong=10), action(14, songzhuangu=10)
        data = md._apply_tdx_qfq(x, [split, payout, payout, action(16, fenhong=20)])
        self.assertEqual(data.close.tolist(), [4.5, 5., 10.])
        self.assertEqual(x.close.tolist(), [10.]*3)
        with self.assertRaisesRegex(ValueError, "冲突"):
            md._apply_tdx_qfq(x, [payout, action(11, fenhong=5)])

    def test_intraday_and_closed_forecasts_use_different_bases(self):
        record = dict(symbol=NAME, base_date="2026-12-14", created_at="2026-12-14T16:00", base_close=11.)
        f = self.frame.tail(2).copy()
        f.attrs["price_basis"] = "qfq"
        self.assertEqual(bars.settlement_prices(record, f, str(DAY)), (10., 10., "qfq"))
        self.assertEqual(bars.settlement_prices(dict(record, created_at="2026-12-14T10:00"), f,
                                                 str(DAY)), (11., 10., "locked"))
        with self.assertRaisesRegex(ValueError, "基准"):
            bars.settlement_prices(record, f.tail(1), str(DAY))
        f.attrs["price_basis"] = "raw"
        self.assertEqual(bars.settlement_prices(record, f, str(DAY)), (10., 10., "research_qfq"))
        self.path.unlink()
        with self.assertRaisesRegex(ValueError, "等待"):
            bars.settlement_prices(record, f, str(DAY))

    def test_opt_in_scheduler_and_time_gate(self):
        self.assertFalse(ops.DEFAULT_SCHEDULER_CFG["tasks"]["market_quality"])
        self.assertLess(ops.TASK_KEYS.index("market_quality"), ops.TASK_KEYS.index("daily_evolution"))
        with patch.object(ops, "_read_meta_json", return_value={}):
            with self.assertRaisesRegex(ValueError, "15:10"):
                ops.save_scheduler_config({"tasks": {"market_quality": True}, "run_time":"15:09"})
        with patch.object(mq, "datetime") as clock:
            clock.now.return_value = Clock.now().replace(hour=12)
            with self.assertRaisesRegex(ValueError, "15:10"):
                mq.inspect(True)
