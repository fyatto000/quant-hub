import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import numpy as np

from backend import intraday, minute_transport as mt, minute_recovery as gaps
from backend import pilot_book as book, pilot_lab as pilot, pilot_research as study, performance

T = datetime.fromisoformat("2026-12-24T09:36:05+08:00")
CORE = ["XSHG:510300","XSHG:510050","XSHG:510500","XSHG:588000","XSHE:159915"]
K = CORE[0]
RULES = dict(initial_cash=1_000_000., commission_rate=.00025, min_commission=5.,
             slippage_bps=5., stamp_duty_rate=.0005, max_roundtrip_bps=35.,
             default_stop_loss_pct=8., max_total_pct=85.,max_industry_pct=30.,
             max_single_pct=30.,drawdown_pause_pct=10.)


def quote(t, price=10.):
    return dict(name="测试ETF",price=price,previous=9.8,bid=price-.001,ask=price+.001,volume=500000,
                quoted_at=t.isoformat(),ask_qty=30000,bid_qty=30000,limit_up=10.78,limit_down=8.82)


def frame():
    quotes = {k:quote(T,9.9 if k!=K else 10.) for k in CORE}
    bar = dict(end="09:35",close=10.,volume=80000,high=10.,vwap=9.99)
    item = dict(entry=True,base=True,kind="etf",bar=bar,breadth=.8,name="测试ETF",score=1.,regime="上行")
    return dict(stamp=T.isoformat(),quotes=quotes,signals={K:item},version="p25")


def state():
    b = book.new(T,RULES)
    b.update(enabled=True,proof=dict(day="2026-12-23",seal="signed",minute="p25",arms=["early","volume"],core=CORE))
    b["pending"][K] = dict(name="测试ETF",signal=T.isoformat(),arm="early",ref=10.,capacity=4000,revision="abc")
    return b


def step(b,t,q=None):
    book.advance(b,t,{K:q or quote(t)},{}, "abc",6,True)


class LedgerTests(unittest.TestCase):
    def test_forward_only_costs_and_stressed_loss_budget(self):
        b = state()
        step(b,T)
        self.assertFalse(b["orders"])
        step(b,T+timedelta(seconds=16))
        self.assertEqual(b["trades"],1)
        q = b["positions"][K]["qty"]
        self.assertEqual(q%100,0)
        cost = b["orders"][0]["amount"]
        self.assertAlmostEqual(cost+b["cash"],50000)
        self.assertLessEqual(cost-performance.sell_amounts(10.001*.92,q,RULES,True)[-1],1000)
        self.assertLessEqual(cost,30000)
        self.assertGreater(b["orders"][0]["fee"],0)
        step(b,T+timedelta(seconds=30))
        self.assertEqual(b["trades"],1)

    def test_no_automatic_promotion_of_rejected_arms_or_uncertain_results(self):
        stats=dict(fills=20,net=.1,dd=-.2,stress=.01,clean=.1,ex_best=.02)
        arm=dict(pending=0, oos=stats, hold=stats, status="淘汰")
        pool=dict(days=120,arms=dict(early=arm,volume=dict(arm,hold=dict(stats,stress=-.1))))
        self.assertEqual(pilot.eligible(dict(pools=dict(etf=pool))),["early"])
        self.assertEqual(arm["status"],"淘汰")
        self.assertFalse(pilot.eligible(dict(pools=dict(etf=dict(pool,days=119)))))

    def test_position_scaling_and_partial_take_profit(self):
        b=state()
        # Leave room for the bid/ask spread in the 35 bp all-in cost ceiling.
        b["pending"][K].update(shock=.20,ref=9.8)
        step(b,T+timedelta(seconds=10),quote(T+timedelta(seconds=10),9.8))
        qty=b["positions"][K]["qty"]
        self.assertLessEqual(qty*10,5000)
        for i,price in enumerate([10.6,10.4]):
            t=T+timedelta(minutes=i+1)
            step(b,t,quote(t,price))
        self.assertTrue(b["positions"][K]["stop"]["half"])
        day2=T+timedelta(days=1)
        step(b,day2,quote(day2,10.4))
        self.assertTrue(b["positions"][K]["reduced"])
        self.assertGreater(b["orders"][-1]["pnl"],0)
        self.assertLess(b["positions"][K]["qty"],qty)

    def test_stale_drift_depth_limit_revision_and_timeout(self):
        t = T+timedelta(seconds=12)
        for q in [dict(quote(t),ask_qty=99),dict(quote(t),ask=10.78),
                  quote(t,10.1),quote(T-timedelta(minutes=1)),dict(quote(t),bid=0)]:
            b = state()
            step(b,t,q)
            self.assertFalse(b["trades"])
        for rev,delay in [("changed",12),("abc",91)]:
            b = state()
            at = T+timedelta(seconds=delay)
            book.advance(b,at,{K:quote(at)}, {},rev,6,True)
            self.assertFalse(b["trades"] or b["pending"])

    def test_stop_locked_t1_and_partial_depth_continue_during_pause(self):
        b = state()
        step(b,T+timedelta(seconds=10))
        t = T+timedelta(minutes=4)
        step(b,t,quote(t,9.3))
        self.assertEqual(b["positions"][K]["stop"]["why"],"止损")
        b.update(enabled=False,streak=2)
        step(b,t+timedelta(minutes=1))
        self.assertEqual(b["trades"],1)
        day2 = t+timedelta(days=1)
        step(b,day2,dict(quote(day2,9.3),bid_qty=100))
        self.assertEqual(b["orders"][-1]["qty"],100)
        self.assertIn(K,b["positions"])
        later = day2+timedelta(seconds=30)
        step(b,later,quote(later,9.25))
        self.assertFalse(b["positions"])
        self.assertIn("三笔",b["pause"])
        self.assertLess(b["nav"],50000)
        self.assertEqual(b["trades"],3)

    def test_fuses_preserve_exits_and_cash(self):
        for name,value in (("peak",52000),("opening",56000),("streak",3)):
            b=state()
            b[name]=value
            step(b,T+timedelta(seconds=20))
            self.assertFalse(b["orders"] or b["pending"])
            self.assertTrue(b["pause"] or b["daily_pause"])
            self.assertEqual(b["cash"],50000)

    def test_core_breadth_previous_day_and_no_future_volume(self):
        b=state()
        f=frame()
        self.assertEqual(pilot.choose(b,f,T)[0][-1],"early")
        b["volumes"]={f"2026-12-{d}":{K+"/09:35":20000} for d in [17,18,21,22,24]}
        self.assertEqual(pilot.choose(b,f,T)[0][-1],"early")
        b["volumes"]["2026-12-23"]={K+"/09:35":20000}
        self.assertEqual(pilot.choose(b,f,T)[0][-1],"volume")
        self.assertFalse(pilot.choose(b,dict(f,quotes={K:quote(T)}),T))
        self.assertFalse(pilot.choose(b,dict(f,version="other"),T))
        b["proof"]["day"]="2026-12-22"
        self.assertFalse(pilot.choose(b,f,T))

    def test_sqlite_roundtrip_never_touches_main_and_respects_stop(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        def connect():
            return sqlite3.connect(root/"test.sqlite")
        cfg = dict(account_id=1,revision="abc",mode="auto",enabled=True,limit=6,pool_id="mixed_all")
        self.enterContext(patch.object(intraday.paper,"_connect",connect))
        self.enterContext(patch.object(intraday.research_session,"present",return_value=True))
        self.enterContext(patch.object(pilot.archive,"account_rules",return_value=RULES))
        self.enterContext(patch.object(pilot,"evidence",return_value=state()["proof"]))
        self.enterContext(patch.object(pilot.pilot_volume,"history",return_value={}))
        clock=self.enterContext(patch.object(intraday,"now",return_value=T))
        self.enterContext(patch.object(mt,"live_quotes",side_effect=lambda keys:{k:quote(clock.return_value) for k in keys}))
        self.enterContext(patch.object(mt,"confirmations",return_value=({},{})))
        with intraday.db() as c:
            c.execute("CREATE TABLE app_meta(key TEXT PRIMARY KEY,value TEXT)")
            c.execute("INSERT INTO app_meta VALUES('p17',?)",(json.dumps(cfg),))
            c.execute("INSERT INTO app_meta VALUES('p27:precision:test','old')")
        pilot.configure(1,"abc",True)
        pilot.observe(cfg,dict(frame=frame(),core_rows={},regime="上行"))
        pilot.monitor(cfg)
        with intraday.db() as c:
            self.assertIn(K,pilot.read(c,cfg)["pending"])
            self.assertEqual(pilot.summary(c,cfg,T)["pending"],1)
            self.assertGreater(pilot.read(c,cfg)["pending"][K]["shock"],.10)
        clock.return_value=T+timedelta(seconds=16)
        pilot.monitor(cfg)
        pilot.monitor(cfg)
        with intraday.db() as c:
            self.assertEqual(pilot.read(c,cfg)["trades"],1)
            self.assertEqual(c.execute("select count(*) from app_meta where key like 'p31:receipt:%'").fetchone()[0],1)
            self.assertEqual(c.execute("select value from app_meta where key like 'p27:%'").fetchone()[0],"old")
            self.assertEqual(json.loads(c.execute("select value from app_meta where key='p17'").fetchone()[0]),cfg)
            c.execute("UPDATE app_meta SET value=? WHERE key='p17'",(json.dumps(dict(cfg,enabled=False)),))
        clock.return_value=T+timedelta(minutes=1)
        pilot.monitor(cfg)
        with intraday.db() as c:
            self.assertEqual(pilot.read(c,cfg)["last_check"],(T+timedelta(seconds=16)).isoformat())


class RecoveryTests(unittest.TestCase):
    def test_independent_quote_switch_and_user_preference(self):
        with patch.object(mt.research_session,"present",return_value=True), \
                patch.object(mt.provider_registry,"available_ohlcv",return_value=False), \
                patch.object(mt.provider_registry,"enabled_ohlcv",return_value=True) as enabled, \
                patch.object(mt.market,"quotes",return_value={K:quote(T)}) as get:
            self.assertIn(K,mt.live_quotes([K]))
            enabled.return_value=False
            self.assertFalse(mt.live_quotes([K]))
            self.assertFalse(mt.confirmations([K],T)[0])
            get.assert_called_once()

    def test_reconstruction_never_invents_volume_or_quotes(self):
        slots={T.isoformat():False,(T+timedelta(minutes=1)).isoformat():True}
        raw=dict(date="20261224",data=[f"09{32+i} 10 {v} {v*1000}" for i,v in enumerate([1,2,3,4,4])])
        with patch.object(gaps,"fetch",side_effect=[raw,None,None]):
            a,b=gaps.restore(None,K,slots,"2026-12-24")
        self.assertEqual(a["bar"]["end"],"09:35")
        self.assertFalse(a["quote_saved"])
        self.assertIsNone(b["bar"])
        self.assertEqual(b["issue"],"无新增成交")

    def test_signal_cannot_see_incomplete_five_or_fifteen_minute_bars(self):
        prices=np.random.default_rng(25).normal(10.,.1,(50,241))
        changed=prices.copy()
        changed[42,14:]*=3
        for period in (5,15,240):
            a,b=study.trend(prices,period),study.trend(changed,period)
            self.assertTrue(np.array_equal(a[42,:15],b[42,:15]))
            self.assertTrue(np.array_equal(a[:42],b[:42]))
