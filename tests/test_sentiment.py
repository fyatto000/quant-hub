"""Offline regression tests for daily A-share limit counts."""
import sqlite3
import unittest
from unittest.mock import patch

import pandas as pd

from backend import sentiment_service as sentiment


class LimitTests(unittest.TestCase):
    def setUp(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        self.enterContext(patch.object(sentiment, "_connect", return_value=db))
        self.day = "2026-12-14"
        self.enterContext(patch.object(sentiment, "_recent_trade_date_str", return_value=self.day))
        self.pool = self.enterContext(patch.object(sentiment, "_fetch_em_pool_with_fallback"))
        self.pool.return_value = None
        self.bj = self.enterContext(patch.object(sentiment, "_beijing_limits", return_value=None))
        self.scan = self.enterContext(patch.object(sentiment, "get_latest_market_turnover_snapshot"))
        self.scan.return_value = None
        for name in ("_fetch_em_st_and_breadth_direct", "_fetch_sina_limits_direct",
                     "_compute_index_turnover_metrics"):
            self.enterContext(patch.object(sentiment, name, return_value=None))
        for name in ("stock_board_concept_name_em", "stock_board_industry_name_em", "stock_zh_a_spot_em"):
            self.enterContext(patch("akshare." + name, return_value=None))
        self.enterContext(patch.object(sentiment, "_fetch_sector_etf_proxies", return_value=([], [])))

    def test_suspended_from_both_sources_and_beijing(self):
        stale = ["603360","600180","600491","603359"]
        self.pool.side_effect = lambda endpoint,*_: {
            "getTopicZTPool": pd.DataFrame({"代码":["603360","000573"], "连板数":[8,4]}),
            "getTopicDTPool": pd.DataFrame({"代码":["603232","920575"]}),
        }.get(endpoint)
        self.scan.return_value = dict(trade_date=self.day,limit_up_nonst_codes=["000573"],
            limit_up_st_codes=[],limit_down_nonst_codes=["603232"],
            limit_down_st_codes=[],limit_excluded_codes=stale)
        self.bj.return_value = dict(covered=360,total=362,codes={"limit_down_st_codes":["920575"]})
        r=sentiment.fetch_and_save_daily_sentiment(force_refresh=True)
        self.assertEqual((r["limit_up_count"],r["limit_down_count"],r["limit_down_st"]),(1,2,1))
        self.assertEqual(r["max_lbc"],4)
        self.assertIn("沪深北",r["note"])
        self.assertIn("360/362",r["data_source"])
        with sentiment._connect() as c:
            c.execute("UPDATE market_sentiment_daily SET fetched_at=?", (self.day+"T16:00:00+08:00",))
        self.bj.return_value = None
        self.assertTrue(sentiment.fetch_and_save_daily_sentiment(force_refresh=True)["used_cache"])

    def test_union_and_closing_cache(self):
        # Equal-sized non-ST lists, one exclusive code on each side.
        common = list(range(1, 50))
        pools = {"getTopicZTPool": pd.DataFrame({"代码": common + [603448]}),
                 "getTopicDTPool": pd.DataFrame({"代码": list(range(101, 107))})}
        self.pool.side_effect = lambda endpoint, *_: pools.get(endpoint)
        self.scan.return_value = {
            "trade_date": self.day,
            "limit_up_nonst_codes": common + ["603119", "000001"],
            "limit_up_st_codes": ["600999"],
            "limit_down_nonst_codes": list(range(101, 107)) + ["002197"],
            "limit_down_st_codes": list(range(201, 210)),
        }
        result = sentiment.fetch_and_save_daily_sentiment(force_refresh=True)
        self.assertEqual((result["limit_up_count"], result["limit_down_count"]), (52, 16))
        self.assertEqual((result["limit_up_nonst"], result["limit_down_nonst"]), (51, 7))
        self.assertTrue(result["limits_reconciled"])
        with sentiment._connect() as conn:
            conn.execute("UPDATE market_sentiment_daily SET fetched_at=?", (self.day + "T16:00:00+08:00",))
        self.scan.return_value = None
        cached = sentiment.fetch_and_save_daily_sentiment(force_refresh=True)
        self.assertTrue(cached["used_cache"])
        saved = sentiment.get_latest_sentiment()["latest"]
        self.assertEqual((saved["limit_up_count"], saved["limit_down_count"]), (52, 16))

    def test_wrong_day_does_not_supply_missing_limits(self):
        self.scan.return_value = {"trade_date": "2026-12-11", "limit_up_count": 40, "limit_down_count": 8}
        with self.assertRaises(sentiment.LimitsUnavailable):
            sentiment.fetch_and_save_daily_sentiment(force_refresh=True)
        self.assertIsNone(sentiment.get_latest_sentiment()["latest"])

    def test_st_duplicate_and_real_zero(self):
        scan = {"limit_down_nonst_codes": [], "limit_down_st_codes": ["000001"]}
        self.assertEqual(sentiment._limit_side(pd.DataFrame({"代码": [1]}), scan, [], "down"), (1, 1, True))
        scan["limit_down_st_codes"] = []
        self.assertEqual(sentiment._limit_side(pd.DataFrame({"代码": []}), scan, [], "down"), (0, 0, True))

    def test_partial_scan_is_not_verified(self):
        scan = {"limit_up_nonst_codes": [1], "limit_up_nonst": 3, "limit_up_st_codes": []}
        self.assertEqual(sentiment._limit_side(pd.DataFrame({"代码": [1, 2]}), scan, [], "up"), (3, 0, False))

    def test_legacy_totals_are_normalized_once(self):
        raw = {"limit_up_count": 20, "limit_up_st": 2, "limit_down_count": 6,
               "limit_down_st": 4, "note": "非ST主口径"}
        result = sentiment._row_to_dict(sentiment._row_to_dict(raw))
        self.assertEqual((result["limit_up_count"], result["limit_down_count"]), (22, 10))

    def test_guarded_ak_skips_inflight_and_cooled_down_tasks(self):
        from concurrent.futures import ThreadPoolExecutor
        import threading
        import time

        started = threading.Event()
        release = threading.Event()

        def slow():
            started.set()
            release.wait(2.0)
            return "ok"

        with sentiment._AK_GUARD_LOCK:
            sentiment._AK_INFLIGHT.discard("test_slow")
            sentiment._AK_COOLDOWN_UNTIL.pop("test_slow", None)

        pool = ThreadPoolExecutor(max_workers=2)
        try:
            f1 = sentiment._submit_ak_guarded(pool, "test_slow", slow)
            self.assertIsNotNone(f1)
            self.assertTrue(started.wait(1.0))
            # While still in-flight, duplicate submission must be skipped
            self.assertIsNone(sentiment._submit_ak_guarded(pool, "test_slow", slow))
            release.set()
            self.assertEqual(f1.result(timeout=2.0), "ok")
            # Cooldown also skips submission
            with sentiment._AK_GUARD_LOCK:
                sentiment._AK_COOLDOWN_UNTIL["test_slow"] = time.monotonic() + 60.0
            self.assertIsNone(sentiment._submit_ak_guarded(pool, "test_slow", slow))
        finally:
            release.set()
            pool.shutdown(wait=True)
            with sentiment._AK_GUARD_LOCK:
                sentiment._AK_INFLIGHT.discard("test_slow")
                sentiment._AK_COOLDOWN_UNTIL.pop("test_slow", None)


class SessionScanTests(unittest.TestCase):
    def test_same_date_and_nonzero_volume_required(self):
        from backend import market_data as m
        day = "2026-12-22"
        ts = int(pd.Timestamp(day,tz="Asia/Shanghai").timestamp())
        def row(code,price=10,stamp=ts,volume=1,name="A"):
            market = "SSE" if code.startswith("6") else "SZSE"
            return dict(s=market+":"+code,d=[market,1e8,1e8,1e8,(price-10)*10,name,price,10,stamp,volume])
        rows = [row(str(v)) for v in range(600001,601601)] + [row(str(v)) for v in range(2001,3601)]
        for r in rows[1600:]:
            r["s"]="SZSE:"+r["s"].split(":")[1].zfill(6)
        rows.extend([row("603360",11,ts-86400),row("603359",9,ts-86400,name="*ST"),
                     row("603232",9),row("603395",11),row("603321",11,volume=0),
                     row("603322",11,stamp=None), row("603232",9)])
        with patch.object(m,"_recent_weekdays_cst",return_value=["2026-12-18","2026-12-21",day]), patch.object(
                m,"_post_tv_scanner",side_effect=[{},dict(data=rows)]):
            snap=m._fetch_tradingview_market_turnover()[day]
        self.assertEqual(snap["limit_down_nonst_codes"],["603232"])
        self.assertEqual(snap["limit_up_nonst_codes"],["603395"])
        self.assertEqual(snap["limit_down_st_codes"],[])
        self.assertEqual(snap["limit_excluded_codes"],["603321","603359","603360"])
        self.assertEqual((snap["advance_count"],snap["decline_count"]),(1,1))

    def test_bj_actual_price_band_and_trade_status(self):
        from backend import board_service
        base = dict(name="*ST康乐",price=7,volume=10,quoted_at="2026-12-22T15:00:00+08:00",
                    limit_down=7,limit_up=13,previous=10)
        quotes = dict(bj920575=base,bj920111=dict(base,price=7.01),
                      bj920222=dict(base,volume=0),bj920333=dict(base,name="N新股"))
        catalog = dict(boards={"b":dict(members=list(quotes))})
        with patch.object(board_service,"_catalog",return_value=catalog),patch.object(
                board_service,"_batch",return_value=quotes),patch("backend.data_providers.provider_registry.available_ohlcv",return_value=True):
            self.assertEqual(sentiment._beijing_limits("2026-12-22")["codes"]["limit_down_st_codes"],["920575"])
            self.assertIsNone(sentiment._beijing_limits("2026-12-23"))
