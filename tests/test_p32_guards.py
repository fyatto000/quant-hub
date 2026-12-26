"""Local access, factor sandbox, research ledger backup and the stricter gate."""
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd
from fastapi.testclient import TestClient

from backend import factor_engine as engine, system_ops
from backend.app import app
from backend.gate_policy import evaluate_research_gate, overlap_p_value
from backend.rd_agent_service import _hypotheses, _local_proposal


def frame(n=200):
    rng = np.random.default_rng(0)
    close = 10 * np.exp(np.cumsum(rng.normal(0, .02, n)))
    return pd.DataFrame(dict(open=close, high=close*1.01, low=close*.99, close=close,
                             volume=rng.uniform(1e5, 1e6, n), amount=close*1e6))


def factor(expr):
    return f"def compute_factor(df):\n    c = df['close']\n    return {expr}\n"


class LocalAccess(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app, base_url="http://127.0.0.1:8788")

    def test_other_sites_are_refused(self):
        for headers in ({"Origin": "https://evil.example"}, {"Origin": "null"}, {"Host": "evil.example"},
                        {"Origin": "http://localhost:3000"}, {"Sec-Fetch-Site": "cross-site"}):
            r = self.client.get("/api/system/scheduler", headers=headers)
            self.assertEqual(r.status_code, 403, headers)
            self.assertNotIn("access-control-allow-origin", r.headers)
        r = self.client.options("/api/system/llm-config", headers={
            "Origin": "https://evil.example", "Access-Control-Request-Method": "POST"})
        self.assertEqual(r.status_code, 403)

    def test_workbench_and_scripts_still_work(self):
        self.assertEqual(self.client.get("/", headers={"Sec-Fetch-Site": "cross-site"}).status_code, 200)
        for headers in ({}, {"Origin": "http://127.0.0.1:8788", "Sec-Fetch-Site": "same-origin"},
                        {"Sec-Fetch-Site": "none"}):
            self.assertNotEqual(self.client.get("/api/watchlist", headers=headers).status_code, 403, headers)


class FactorSandbox(unittest.TestCase):
    def test_escape_routes_are_rejected(self):
        for expr in ("pd.io.common.os.getpid()", "pd.read_csv('x')", "pd.read_pickle('x')", "np.load('x')",
                     "df.to_csv('x')", "c.agg('to_csv')", "c.apply('to_csv')", "c.pipe(len)", "df.eval('close')",
                     "'{0.index}'.format(c)"):
            with self.assertRaises(engine.FactorSecurityError, msg=expr):
                engine.validate_factor_ast(factor(expr))
        with self.assertRaises(engine.FactorSecurityError):
            engine.validate_factor_ast("def compute_factor(df):\n    while True:\n        pass\n")

    def test_existing_factors_pass(self):
        codes = [f["code"] for f in engine.SEED_FACTORS] + [p["code"] for p in _hypotheses([])]
        codes += [_local_proposal([])["code"], factor("c.rolling(5).apply(lambda x: x[-1] - x[0], raw=True)")]
        for code in codes:
            engine.validate_factor_ast(code)

    def test_probe_returns_and_kills(self):
        engine.probe_factor(engine.SEED_FACTORS[0]["code"], frame())
        loop = "def compute_factor(df):\n    for i in range(10**15):\n        pass\n    return df['close']\n"
        with self.assertRaises(engine.FactorExecutionError):
            engine.probe_factor(loop, frame(), timeout_s=5)


class LedgerBackup(unittest.TestCase):
    def test_forward_ledgers_and_captured_days_are_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, out = Path(tmp) / "data", Path(tmp) / "elsewhere"
            (root / "minute").mkdir(parents=True)
            (root / "p30" / "volume").mkdir(parents=True)
            (root / "p30" / "volume" / "sh510300.json").write_text("{}", encoding="utf-8")
            for path in (root / "strategy_lab.db", root / "shadow_forward.db",
                         root / "minute" / "2026-01-05.sqlite", root / "minute" / "2999-01-05.sqlite"):
                c = sqlite3.connect(path)
                c.execute("CREATE TABLE t(x)")
                c.execute("INSERT INTO t VALUES(7)")
                c.commit()
                c.close()
            with patch.multiple(system_ops, DATA_DIR=root, DB_PATH=root / "quant_hub.db", BACKUP_DIR=out,
                                BACKUP_ROOT=str(out)):
                first = system_ops._backup_research("20260105_160000_t")
                second = system_ops._backup_research("20260105_170000_t")
            self.assertEqual(len(first["ledgers"]), 2)
            self.assertEqual((first["mirrored_files"], second["mirrored_files"]), (2, 0))
            c = sqlite3.connect(out / "ledgers" / "shadow_forward_20260105_160000_t.db")
            self.assertEqual(c.execute("SELECT x FROM t").fetchone()[0], 7)
            c.close()
            self.assertFalse(list(out.rglob("*.tmp")))


class ResearchGate(unittest.TestCase):
    GOOD = dict(is_rank_ic=.05, oos_rank_ic=.05, oos_icir=.4, oos_excess_ann_return_pct=20.,
                holdout_rank_ic=.04, holdout_icir=.3, holdout_excess_ann_return_pct=10., perm_p_value=.01)

    def test_dsr_is_required(self):
        low = evaluate_research_gate(**self.GOOD, dsr_prob=.4)
        self.assertEqual((low["grade"], low["passed"]), ("C", False))
        self.assertIn("质检评级 C（未通过）", low["summary"])
        self.assertEqual(evaluate_research_gate(**self.GOOD, dsr_prob=.7)["grade"], "A")

    def test_overlapping_noise_is_not_significant_too_often(self):
        # Five-day moving sums of noise mimic overlapping labels. The nominal rate is 10%.
        rng = np.random.default_rng(1)
        hits = [overlap_p_value(pd.Series(np.convolve(rng.normal(size=118), np.ones(5), "valid")), 5)["p_value"] <= .10
                for _ in range(600)]
        self.assertLess(np.mean(hits), .16)
        self.assertLess(overlap_p_value(pd.Series(rng.normal(.3, .2, 114)), 5)["p_value"], .01)
        self.assertEqual(overlap_p_value(pd.Series([.1]*5), 5)["p_value"], 1.)


if __name__ == "__main__":
    unittest.main()
