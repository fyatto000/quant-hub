import copy
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from backend import research_session as session, research_status as status, strategy_lab as lab, system_ops
from backend.trading_calendar import CST


class ResearchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(lab, "LAB_PATH", self.root / "lab.db"))
        self.enterContext(patch.object(status.shadow_lab, "PATH", self.root / "shadow.db"))
        self.enterContext(patch.object(status.market_quality, "REPORT", self.root / "quality.json"))
        self.enterContext(patch.object(session, "_tabs", {}))

    def test_independent_tabs_expire(self):
        with patch.object(session.time, "monotonic", return_value=10) as clock:
            self.assertFalse(session.present())
            self.assertTrue(session.present("a"))
            self.assertTrue(session.present("b"))
            self.assertTrue(session.present("a", close=True))
            clock.return_value = 111
            self.assertFalse(session.present())

    def test_read_only_empty_status_and_damaged_store(self):
        cfg = copy.deepcopy(system_ops.DEFAULT_SCHEDULER_CFG)
        now = datetime(2026, 12, 15, 16, tzinfo=CST)
        cfg.update(interface_only=True, enabled=True)
        report = status.overview(cfg, now)
        self.assertEqual(report["state"], "offline")
        self.assertIsNone(report["pairs"][0]["icir"])
        self.assertEqual(list(self.root.iterdir()), [])
        session.present("page")
        lab.LAB_PATH.write_text("invalid")
        report = status.overview(cfg, now)
        self.assertEqual(report["state"], "due")
        self.assertTrue(any("不可读" in t for t in report["issues"]))

    @staticmethod
    def row(a, b, route=None, version="v1"):
        snap = dict(versions=dict(protocol=version, seed=["a"], active=["b"]), guarded_icir=route)
        outcome = None if a is None else json.dumps(dict(seed=a, icir=b))
        return dict(snapshot=json.dumps(snap), outcome=outcome, exit_day="2026-12-23")

    def test_matched_compounding_and_new_pending_version(self):
        rows = [self.row(.3, -.9, version="v0"), self.row(0, .1), self.row(.01, -.1, "seed"),
                self.row(None, None, "icir")]
        pair = status.paired(rows, 5)
        self.assertEqual(pair["n"], 2)
        self.assertEqual(pair["icir"], dict(n=2, net=-1., drawdown=-10., win=50.))
        self.assertEqual(pair["gap"], -2.)
        self.assertEqual(pair["guard"]["n"], 1)
        self.assertEqual(pair["guard"]["net"], 1.)
        rows.append(self.row(None, None, "icir", "v2"))
        self.assertIsNone(status.paired(rows, 5)["gap"])

    def test_rollback_is_frozen_before_future_outcome(self):
        import pandas as pd
        snapshot = {"baskets": {}, "versions": dict(protocol=lab.PROTOCOL, seed=["a"], active=["b"])}
        now = datetime(2026, 12, 15, 16, tzinfo=CST)
        with closing(lab._connect()) as conn, conn:
            for i in range(7):
                outcome = dict(seed=0., icir=-.02, prism_moe=0., lgbm=0.)
                conn.execute("INSERT INTO strategy_pairs VALUES(?,?,?,?,?,?,?,?,?)",
                             ("ashare_peer", 5, f"2026-11-0{i+1}", "", "", "", json.dumps(snapshot),
                              json.dumps(outcome), ""))
        lab._track("ashare_peer", 5, {"dates": [pd.Timestamp(now.date())]}, snapshot, now)
        pair = status._pairs()[0]
        self.assertEqual(pair["route"], "seed")
        self.assertEqual(pair["n"], 7)
        self.assertIsNone(pair["guard"])
        self.assertTrue(pair["health"]["paused"])
