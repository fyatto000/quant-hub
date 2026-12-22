import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend import replay_rules as rules, replay_history as hist, replay_lab as lab
from backend import replay_forward as forward, replay_import as importer


class ReplayTests(unittest.TestCase):
    def test_breakout_needs_fresh_confirmed_volume_and_price(self):
        b=dict(close=11.,volume=120,high=11.,vwap=10.9)
        self.assertTrue(rules.breakout(True,b,100))
        self.assertFalse(rules.breakout(True,b,None))
        self.assertFalse(rules.breakout(False,b,100))
        self.assertFalse(rules.breakout(True,b,101))
        self.assertFalse(rules.breakout(True,dict(b,high=11.01),100))

    def test_new_exit_cannot_suppress_protective_exits(self):
        for why in ("止损","盈利回撤","到期"):
            self.assertEqual(rules.confirmed({},"2026-07-01T10:00",0,why,"趋势破坏"),why)
        s={}
        for m in range(10):
            self.assertIsNone(rules.confirmed(s,f"2026-07-01T10:0{m}",0,None,"趋势破坏"))
        for minute in ("09:35","09:35","09:36","09:38","09:39"):
            self.assertIsNone(rules.confirmed(s,"2026-07-02T"+minute,1,None,"趋势破坏"))
        self.assertTrue(rules.confirmed(s,"2026-07-02T09:40",1,None,"趋势破坏"))

    def test_no_history_no_qualification(self):
        report=hist.evaluate(dict(core=["XSHG:600519"],rules=dict(initial_cash=1)),{},80,lambda:None)
        self.assertEqual(report["bars"],0)
        self.assertEqual(report["pools"]["stock"]["arms"],{})
        self.assertIsNone(importer.url_for("XSHE:159819"))
        self.assertIsNone(importer.url_for("XSHG:../abc"))
        self.assertIn("/etf_1m/SH/",importer.url_for("XSHG:510300"))

    def test_checksum_failure_before_decode(self):
        directory=Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.object(hist,"DATA",directory):
            (directory/"600519.parquet").write_bytes(b"corrupt")
            with self.assertRaisesRegex(ValueError,"校验失败"):
                hist.load("XSHG:600519","0"*64)
        c=sqlite3.connect(":memory:")
        self.addCleanup(c.close)
        c.execute("CREATE TABLE app_meta(key text,value text)")
        c.execute("""INSERT INTO app_meta VALUES('p26:replay:0000-freeze','{"seal":"bad"}')""")
        with self.assertRaisesRegex(ValueError,"校验失败"):
            lab.latest(c)

    def test_unprofitable_and_sparse_hypotheses_are_filtered(self):
        dates=[dict(day=i,end=i+5,observations=25) for i in range(120)]
        sample=[]
        for i in range(120):
            s=dict(day=i,status="完成",breakout=False,flagged=False,cost=100)
            for x in ("base","exit","confirm"):
                s[x]=1.
                s[x+"_stress"]=-1.
                s[x+"_trigger"]="2026-01-01"
            sample.append(s)
        report=hist.screen(sample,dates,5,20,100000,80)
        self.assertEqual(report["arms"]["confirm"]["status"],"淘汰")
        self.assertEqual(report["arms"]["combined"]["total"]["fills"],0)
        self.assertEqual(report["arms"]["base"]["status"],"对照")
        self.assertNotIn("ready",report)

    def test_pre_freeze_and_overlap_never_count_twice(self):
        lanes={k:dict(count=0,through="",recent=[],gaps=0) for k in ("stock","etf")}
        old=dict(frozen_at="2026-07-01T15:00:00+08:00",lanes=lanes)
        def day(d):
            return dict(day=f"2026-07-{d:02}",measured=dict(stock=1,etf=0))
        with patch.object(forward,"resolve",return_value={"stock":{}}) as replay:
            forward.advance(None,dict(day="2026-07-09",closed=[day(1),day(2)]),old,None)
            forward.advance(None,dict(day="2026-07-10",closed=[day(3)]),old,None)
            self.assertEqual(replay.call_count,1)
            self.assertEqual(lanes["stock"]["count"],1)
            replay.return_value=None
            forward.advance(None,dict(day="2026-07-17",closed=[day(10)]),old,None)
            self.assertEqual(lanes["stock"]["gaps"],1)
            self.assertEqual(lanes["stock"]["count"],1)

    def test_offline_never_starts(self):
        with patch.object(lab.research_session,"present",return_value=False):
            with self.assertRaisesRegex(ValueError,"工作台已关闭"):
                lab.bootstrap()
