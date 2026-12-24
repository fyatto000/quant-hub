"""Regression tests for P0 (2027 calendar & warning cleanup), P1 (AI signal feedback), and P2 (network mode & storage prune)."""
import sqlite3
import tempfile
import unittest
import warnings
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from backend import board_service, data_providers, evolution_steps, paper_trading, system_ops, trading_calendar as tc


class P0P1P2OptimizationTests(unittest.TestCase):
    def test_network_mode_switch_and_board_overseas_fastpath(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "providers.json"
            reg = data_providers.DataProviderRegistry(config_path=cfg_path)
            reg.register_ohlcv(data_providers.OHLCVProvider(id="yfinance", label="YF", priority=50))
            reg.register_ohlcv(data_providers.OHLCVProvider(id="tencent", label="TC", priority=60))
            res = reg.set_network_mode("overseas_proxy")
            self.assertEqual(res["network_mode"], "overseas_proxy")
            self.assertEqual(reg.get_network_mode(), "overseas_proxy")
            by_id = {p["id"]: p for p in res["providers"]["ohlcv"]}
            self.assertEqual(by_id["yfinance"]["priority"], 95)
            self.assertEqual(by_id["tencent"]["priority"], 30)

            # Reloading from disk preserves persisted network_mode
            reg2 = data_providers.DataProviderRegistry(config_path=cfg_path)
            self.assertEqual(reg2.get_network_mode(), "overseas_proxy")

            # In overseas_proxy mode, board _snapshot skips domestic Tencent _batch and calls _batch_tradingview directly
            with patch.object(board_service, "_is_overseas_proxy_mode", return_value=True), \
                 patch.object(board_service, "_batch") as tc_batch, \
                 patch.object(board_service, "_batch_tradingview", return_value={
                     "sh600000": dict(name="浦发银行", price=10.5, pct=1.2, amount=5000.0,
                                      stamp="2026-12-24 15:00", quoted_at="2026-12-24T15:00:00+08:00",
                                      previous=10.38, opening=10.4, volume=100000, bid=None, ask=None)
                 }) as tv_batch:
                snap = board_service._snapshot("880656", {"name": "CPO概念", "members": ["sh600000"]})
                tc_batch.assert_not_called()
                tv_batch.assert_called_once()
                self.assertEqual(snap["quote_source"], "TradingView海外备源")

    def test_storage_prune_removes_old_backups_and_intraday_runs(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bdir = root / "backups"
            bdir.mkdir()
            db_path = root / "test.db"
            for i in range(6):
                p = bdir / f"quant_hub_2026120{i}_150000_auto.db"
                p.write_bytes(b"x" * 2048)
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE intraday_runs (id INTEGER PRIMARY KEY, day TEXT)")
            conn.execute("INSERT INTO intraday_runs(day) VALUES ('2025-01-01'), ('2026-12-24')")
            conn.commit()
            conn.close()

            with patch.multiple(system_ops, BACKUP_DIR=bdir, DB_PATH=db_path, DATA_DIR=root):
                out = system_ops.prune_storage(keep_backups=3, keep_intraday_days=30)
                self.assertEqual(out["removed_backups"], 3)
                self.assertGreater(out["reclaimed_kb"], 0)
                self.assertEqual(out["pruned_intraday_runs"], 1)
                self.assertEqual(len(out["backups"]), 3)

    def test_analysis_parses_optional_return_and_prob(self):
        picks = [dict(canonical_key="XSHG:600519", name="贵州茅台", last_close=1500.0)]
        fake_now = datetime(2026, 12, 24, 16, 0, tzinfo=tc.CST)
        recorded = []

        class _Clock:
            @staticmethod
            def now(_tz=None):
                return fake_now

        with patch.object(evolution_steps, "_rows", return_value=[]), \
             patch.object(evolution_steps, "datetime", _Clock), \
             patch("backend.rd_agent_service._read_deepseek_key", return_value="test-key"), \
             patch("backend.rd_agent_service._call_deepseek", return_value={
                 "XSHG:600519": {
                     "direction": "bullish",
                     "expected_return_pct": 3.25,
                     "up_probability": 0.72,
                     "rationale": "量价齐升",
                 }
             }), \
             patch("backend.review_db.record_prediction", side_effect=lambda rec: recorded.append(rec)):
            res = evolution_steps._analysis("2026-12-24", picks)
            self.assertEqual(res["created"], 1)
            self.assertEqual(recorded[0]["expected_return_pct"], 3.25)
            self.assertEqual(recorded[0]["up_probability"], 0.72)

    def test_recent_ai_signals_lookup(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        self.addCleanup(conn.close)
        conn.execute("""
            CREATE TABLE predictions (
                id INTEGER PRIMARY KEY, symbol TEXT, base_date TEXT, horizon_days INT,
                direction TEXT, expected_return_pct REAL, up_probability REAL,
                source_engine TEXT, status TEXT
            )
        """)
        conn.execute("""
            INSERT INTO predictions (symbol, base_date, horizon_days, direction, expected_return_pct, up_probability, source_engine, status)
            VALUES ('XSHG:518880', '2026-12-24', 5, 'bullish', 2.8, 0.74, 'TradingAgents-AI', 'pending')
        """)
        conn.commit()
        with patch.object(paper_trading, "_connect", return_value=conn):
            sigs = paper_trading._get_recent_ai_signals(["XSHG:518880"], "2026-12-24")
            self.assertIn("XSHG:518880", sigs)
            self.assertEqual(sigs["XSHG:518880"]["direction"], "bullish")
