"""Offline regression tests for read-only sector search."""
import os
import struct
import tempfile
import time
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from backend import board_service as b


def sample():
    return b._directory(
        "机器人概念|880904|4|||机器人\n电子|880333|2|||T12\nPCB|881334|12|||X400102\n"
        "PCB概念|880550|4|||PCB\n北京板块|880207|3|||7\n微盘股|880823|5|||微盘股\n"
        "空板块|880000|5|||空\n深圳板块|880218|3|||9",
        "1|600000|T1203|||X400102\n0|000001|T1203|||X400101",
        {"机器人": ["600000", "000001", "600000"], "PCB": ["920001"]},
        {"微盘股": ["000001"] * 400}, "#微盘股\n1600000\n1000001\n")


class BoardTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        config = patch.multiple(b, ROOT=root, CATALOG=root / "tdx.json", _retry_at=0)
        config.start()
        self.addCleanup(config.stop)
        self.boards = sample()
        b._save(b.CATALOG, dict(boards=self.boards, version=b.VERSION, ts=time.time()))

    def test_board_watchlist_persists_without_changing_predictable_symbols(self):
        from backend import app as server, review_db as db
        from fastapi.testclient import TestClient
        self.enterContext(patch.multiple(db, DATA_DIR=b.ROOT, DB_PATH=b.ROOT/"test.db"))
        client = TestClient(server.app)
        stocks = db.list_watchlist()
        self.assertTrue(stocks)
        self.assertEqual(client.get("/api/watchlist").json()["boards"], [])
        with patch.object(b, "detail", side_effect=AssertionError), patch.object(
                b, "board_daily_history", side_effect=AssertionError):
            for code in [*self.boards, "880656", "881321"]:
                result = client.post("/api/watchlist",json={"symbol":"TDX:"+code,"name":"untrusted"})
                self.assertEqual(result.status_code,200)
                item = result.json()["item"]
                self.assertEqual(item["canonical_key"],"TDX:"+code)
                self.assertEqual(item["type"],"board")
                self.assertNotEqual(item["name"],"untrusted")
                self.assertEqual(result.json()["items"],stocks)
            saved = client.post("/api/watchlist",json={"symbol":"tdx:880656"}).json()
            self.assertEqual(saved["item"]["name"],"CPO概念")
            self.assertEqual(len(saved["boards"]),len(self.boards)+2)
            self.assertEqual(db.list_watchlist(),stocks)
            self.assertEqual(client.post("/api/watchlist",json={"symbol":"880656"}).json()["boards"],saved["boards"])
        with patch.object(b,"_catalog",return_value={}):
            self.assertEqual(TestClient(server.app).get("/api/watchlist").json()["boards"],saved["boards"])
            for code in ("TDX:123456","TDX:880999","TDX:880656:extra"):
                self.assertEqual(client.post("/api/watchlist",json={"symbol":code}).status_code,400)
            self.assertEqual(client.delete("/api/watchlist/TDX%3A000001").status_code,400)
            res = client.delete("/api/watchlist/TDX%3A880656").json()
            self.assertTrue(res["removed"])
            self.assertEqual(res["boards"],[x for x in saved["boards"] if x["code"]!="880656"])
            self.assertFalse(client.delete("/api/watchlist/880656").json()["removed"])
            self.assertEqual(db.list_watchlist(), stocks)

    def test_block_layout_and_corruption(self):
        payload = bytearray(386+2813)
        struct.pack_into("<H9sH", payload, 384, 1, "机器人".encode("gbk"), 1)
        payload[399:405] = b"600000"
        self.assertEqual(b._blocks(payload), {"机器人": ["600000"]})
        with self.assertRaises(ValueError):
            b._blocks(payload[:-1])

    def test_every_kind_and_empty_board_searchable(self):
        self.assertEqual({x["kind"] for x in b.listing()["items"]}, set(b.KINDS.values()))
        for code, board in self.boards.items():
            for query in [code, board["name"], "TDX:"+code]:
                self.assertIn(code, [item["code"] for item in b.search(query)])
        self.assertEqual(self.boards["880333"]["members"], ["sh600000", "sz000001"])
        self.assertEqual(self.boards["881334"]["members"], ["sh600000"])
        self.assertEqual(self.boards["880550"]["members"], ["bj920001"])
        self.assertEqual(self.boards["880823"]["members"], ["sh600000", "sz000001"])
        self.assertTrue(self.boards["880823"]["capped"])
        self.assertEqual(self.boards["880000"]["members"], [])

    @patch.object(b, "search_ashare_symbols")
    def test_rank_and_separate_stock_from_sector(self, lookup):
        lookup.return_value = [{"type": "stock", "name": "机器人"}]
        self.assertEqual(b.combined_search("机器人板块", 8)[0]["code"], "880904")
        self.assertEqual(b.combined_search("880207", 8)[0]["name"], "北京板块")
        lookup.assert_not_called()
        items = b.combined_search("ｐｃｂ", 8, ai=True)
        self.assertEqual([x["code"] for x in items[:2]], ["880550", "881334"])
        self.assertEqual(items[-1]["type"], "stock")
        self.assertFalse(lookup.call_args.kwargs["allow_ai"])
        self.assertFalse(lookup.call_args.kwargs["auto_ai"])
        with patch.object(b, "catalog", side_effect=AssertionError):
            self.assertEqual(b.combined_search("600000", 8), lookup.return_value)

    def test_cold_search_syncs_once_and_offline_uses_stale(self):
        b._save(b.CATALOG, {})
        with patch.object(b, "TdxHq_API"), patch.object(b, "_download", return_value=self.boards) as get:
            self.assertEqual(b.search("微盘股")[0]["code"], "880823")
            self.assertEqual(b.search("机器人")[0]["code"], "880904")
            get.assert_called_once()
        b._save(b.CATALOG, dict(boards=self.boards, version=b.VERSION, ts=0))
        with patch.object(b, "_tdx_candidate_hosts", return_value=[]):
            self.assertTrue(b.listing()["stale"])
            self.assertEqual(b.search("微盘股")[0]["code"], "880823")

    def test_catalog_saved_twice_in_one_clock_tick(self):
        b._save(b.CATALOG, dict(boards={}, version=1, ts=0))
        stamp = b.CATALOG.stat().st_mtime_ns
        self.assertEqual(b._catalog()["version"], 1)
        b._save(b.CATALOG, dict(boards={}, version=2, ts=0))
        os.utime(b.CATALOG, ns=(stamp, stamp))
        self.assertEqual(b._catalog()["version"], 2)

    def test_regions(self):
        values = b._region_groups([
            dict(SECURITY_CODE="000001", PROVINCE="广东", REG_ADDRESS="广东省深圳市"),
            dict(SECURITY_CODE="600000", PROVINCE="广东"),
            dict(SECURITY_CODE="920001", PROVINCE="内蒙古")])
        self.assertEqual(values, {"广东": ["sh600000"], "深圳": ["sz000001"], "内蒙": ["bj920001"]})
        with patch.object(b, "_download_regions", return_value=values), patch.object(
                b, "_snapshot", return_value=dict(ts=time.time(), quotes={}, trend=None)):
            info = b.detail("880218")
            self.assertIn("注册地", info["member_source"])
            self.assertEqual(info["rows"][0]["key"], "XSHE:000001")

    def test_date_coverage_and_invalid_prices(self):
        fields = [""] * 38
        fields[1:5] = ["样本", "600000", "11", "10"]
        fields[30] = "20261216151000"
        fields[37] = "15"
        text = 'v_sh600000="' + "~".join(fields) + '";'
        quotes = b._quotes(text, ["sh600000"])
        self.assertEqual(quotes["sh600000"]["pct"], 10)
        self.assertFalse(b._quotes(text, ["sz000001"]))
        self.assertFalse(b._quotes(text.replace("~11~", "~nan~"), ["sh600000"]))
        with patch.object(b, "latest_session", return_value=date(2026, 12, 16)), patch.object(
                b, "_snapshot", return_value=dict(ts=time.time(), quotes=quotes, trend=None)) as get:
            self.assertEqual([r["current"] for r in b.detail("880904")["rows"]], [True, False])
            get.return_value = dict(ts=time.time(), quotes={}, trend=None)
            self.assertTrue(b.detail("880904", refresh=True)["cached"])
        with patch.object(b, "latest_session", return_value=date(2026, 12, 17)):
            self.assertFalse(any(r["current"] for r in b.detail("880904")["rows"]))
        with self.assertRaises(ValueError):
            b.detail("../600000")

    def test_tradingview_fallback_fills_missing_quotes_and_names(self):
        tv_rows = {
            "sh600000": dict(name="浦发银行", price=10.5, pct=2.34, amount=12345.6,
                             stamp="2026-12-17 15:00", quoted_at="2026-12-17T15:00:00+08:00",
                             previous=10.26, opening=10.3, volume=1175000, bid=None, ask=None),
            "sz000001": dict(name="平安银行", price=11.2, pct=-0.5, amount=8888.0,
                             stamp="2026-12-17 15:00", quoted_at="2026-12-17T15:00:00+08:00",
                             previous=11.26, opening=11.25, volume=790000, bid=None, ask=None),
        }
        with patch.object(b, "latest_session", return_value=date(2026, 12, 17)), \
             patch.object(b, "_batch", return_value={}), \
             patch.object(b, "_batch_tradingview", return_value=tv_rows) as tv_mock, \
             patch.object(b, "_intraday", return_value=None):
            info = b.detail("880904", refresh=True)
            tv_mock.assert_called_once()
            self.assertEqual(info["quote_source"], "TradingView海外备源")
            names = {r["code"]: r["name"] for r in info["rows"]}
            self.assertEqual(names["600000"], "浦发银行")
            self.assertEqual(names["000001"], "平安银行")
            self.assertTrue(all(r["current"] for r in info["rows"]))

    def test_windows_curl_keeps_original_certificate_bundle(self):
        import os
        import backend
        if os.name != "nt":
            self.skipTest("Windows-specific CA paths")
        from curl_cffi import curl
        import certifi
        if not any(os.environ.get(key) for key in ("SSL_CERT_FILE", "CURL_CA_BUNDLE", "REQUESTS_CA_BUNDLE")):
            bundle = Path(certifi.where()).resolve()
            if bundle.is_relative_to(Path.cwd().resolve()) and not str(Path.cwd()).isascii():
                with patch.object(curl, "DEFAULT_CACERT", str(bundle)):
                    backend._configure_windows_curl()
                    self.assertTrue(Path(curl.DEFAULT_CACERT).samefile(bundle))
                    self.assertTrue(str(curl.DEFAULT_CACERT).isascii())
        with patch.dict(os.environ, {"CURL_CA_BUNDLE": "custom.pem"}), patch.object(
                curl, "DEFAULT_CACERT", "custom.pem"):
            backend._configure_windows_curl()
            self.assertEqual(curl.DEFAULT_CACERT, "custom.pem")

    def test_real_market_history_route_dispatches_board_and_equity(self):
        from backend import app as server
        from fastapi.testclient import TestClient
        client = TestClient(server.app)
        with patch.object(b, "board_daily_history", return_value={"is_board":True}) as board, patch.object(
                server, "fetch_daily_ohlcv", side_effect=ValueError("equity lookup")) as equity:
            for key in ("880904", "TDX:880904"):
                result = client.get("/api/market/history", params={"symbol":key, "force":"true"})
                self.assertEqual(result.status_code, 200)
                board.assert_called_with(key, days=180, force=True)
            result = client.get("/api/market/history", params={"symbol":"XSHE:000001"})
            self.assertEqual(result.status_code, 400)
            equity.assert_called_once()
            self.assertEqual(board.call_count, 2)

    def test_overseas_quote_never_gets_the_computer_clock_as_quote_time(self):
        import datetime as dt
        stamp = int(dt.datetime(2025, 8, 20, 14, 59, tzinfo=b.CST).timestamp())
        values = ["600000", "浦发银行", 10.2, 2, 10, 500, 5100, stamp - 3600, stamp]
        with patch.object(b.httpx, "Client") as client:
            result = client.return_value.__enter__.return_value.post.return_value
            result.status_code = 200
            result.json.return_value = {"data":[dict(s="SSE:600000", d=values)]}
            quotes = b._batch_tradingview(["sh600000"])
            self.assertEqual(quotes["sh600000"]["stamp"], "2025-08-20 14:59")
            values[-1] = None
            self.assertEqual(b._batch_tradingview(["sh600000"]), {})

    def test_board_with_one_yahoo_ticker_multi_index(self):
        import pandas as pd
        raw = pd.DataFrame({key:[val]*22 for key,val in
                           zip(["Open","High","Low","Close","Volume"],[10,11,9,10,100])},
                           index=pd.bdate_range("2025-01-01", periods=22))
        with patch("yfinance.download", return_value=pd.concat({"600000.SS":raw}, axis=1)):
            bars = b._synthesize_board_kline_yahoo(["sh600000"], 10)
            self.assertEqual(len(bars), 10)
            self.assertEqual(bars[-1]["close"], 1000)

    def test_watch_index_uses_fresh_trend_without_member_downloads(self):
        from fastapi.testclient import TestClient
        from backend.app import app

        client = TestClient(app)
        path = "/api/market/boards/880550?trend_only=true"
        trend = {"code": "BK0877", "previous": 100, "points": [["2026-12-18 15:00", 101]]}
        b._save(b.ROOT / "880550.json", {"ts": time.time(), "trend": trend})
        with patch.object(b, "_snapshot", side_effect=AssertionError), patch.object(
                b, "_intraday", return_value=None) as intraday:
            result = client.get(path).json()
            self.assertEqual(result["trend"], trend)
            self.assertNotIn("rows", result)
            intraday.assert_not_called()
            self.assertIsNone(client.get(path + "&refresh=true").json()["trend"])
            intraday.assert_called_once()
            self.assertEqual(client.get("/api/market/boards/999999?trend_only=true").status_code, 404)

    def test_board_daily_history_and_validation(self):
        fake_bars = [
            dict(date="2026-12-16", open=1000.0, high=1015.0, low=995.0, close=1010.0, volume=100000, amount=1e9),
            dict(date="2026-12-17", open=1010.0, high=1030.0, low=1005.0, close=1025.0, volume=120000, amount=1.2e9),
        ]
        with patch.object(b, "_resolve_em_bk_code", return_value="BK0999"), \
             patch.object(b, "_fetch_em_board_kline", return_value=fake_bars):
            hist = b.board_daily_history("TDX:880904", days=60, force=True)
            self.assertEqual(hist["canonical_key"], "TDX:880904")
            self.assertEqual(hist["symbol"], "880904")
            self.assertTrue(hist["is_index"])
            self.assertTrue(hist["is_board"])
            self.assertEqual(len(hist["bars"]), 2)
            self.assertIn("东方财富", hist["data_source"])
        with patch.object(b, "_resolve_em_bk_code", return_value=None), \
             patch.object(b, "_synthesize_board_kline_yahoo", return_value=fake_bars):
            hist_fb = b.board_daily_history("TDX:880904", days=60, force=True)
            self.assertEqual(hist_fb["canonical_key"], "TDX:880904")
            self.assertIn("Yahoo海外备源", hist_fb["data_source"])
            self.assertIn("非正式指数", hist_fb["data_source"])
            self.assertIn("名单", hist_fb["data_source"])
        with self.assertRaises(ValueError):
            b.board_daily_history("TDX:999999")

