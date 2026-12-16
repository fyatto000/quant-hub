"""Offline regression tests for read-only sector search."""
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
