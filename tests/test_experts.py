"""Offline P23 execution, causality and promotion invariants."""
from copy import deepcopy
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from backend import expert_book as book, expert_lab as lab, expert_signals as signals
from backend import performance, profit_lab, shadow_lab

RULES = dict(initial_cash=1000000., commission_rate=.00025, min_commission=5.,
             stamp_duty_rate=.0005, slippage_bps=5., max_single_pct=30., max_total_pct=85.,
             max_industry_pct=30., default_stop_loss_pct=8., drawdown_pause_pct=10.,
             max_roundtrip_bps=35.)
KEY = "XSHE:000001"
NAMES = [KEY]+[f"XSHG:{i:06}" for i in range(2,7)]
SCORES = dict(zip(NAMES,[1.,.9,.8,.7,.6,.5]))


def row(day,price=10.):
    r = dict(day=day, etf=False, cap=1., state="trend_bull", groups={}, blocked=set())
    for k,v in dict(open=price,close=price,prev=10.,capacity=50000,volume=5000000,
                    sigma=.01,ma=10.,short=10.).items():
        r[k] = dict.fromkeys(NAMES,v)
    return r


def pending():
    b = book.new(RULES)
    b["buy"][KEY] = dict(group="金融",budget=12000.)
    return b


class Experts(unittest.TestCase):
    def test_adaptive_uses_only_mature_labels_and_sleeps(self):
        dates = pd.bdate_range("2025-01-01",periods=145)
        target = pd.DataFrame(np.tile([.02,.015,.01,.005,-.02,-.03],(145,1)),index=dates,columns=NAMES)
        scores = {"up":target.copy(),"down":-target.copy(),"missing":target*np.nan}
        panel = dict(net_fwd=target,gross_fwd=target+.002,unbuyable=target<-.9)
        states = pd.Series("trend_bull",index=dates)
        a,w,e = signals.route(panel,scores,states)
        self.assertTrue(a.iloc[:61].isna().all().all())
        self.assertEqual(w.iloc[100].tolist(),[1.,0.,0.])
        panel["net_fwd"].iloc[95:] *= -1
        b,w2,_ = signals.route(panel,scores,states)
        pd.testing.assert_frame_equal(a.iloc[:101],b.iloc[:101])
        pd.testing.assert_frame_equal(w.iloc[:101],w2.iloc[:101])
        self.assertFalse(w2.iloc[-1].equals(w.iloc[-1]))

    def test_cash_tax_stress_and_order_limits(self):
        for etf in (False,True):
            b = pending()
            d = row("2026-12-02")
            d["etf"] = etf
            book.execute(b,d,RULES)
            qty = b["pos"][KEY]["qty"]
            self.assertEqual(qty,1100)
            self.assertAlmostEqual(1e6-b["cash"],performance.buy_amounts(10,qty,RULES)[-1])
            b["sell"][KEY] = "止损"
            book.execute(b,d,RULES)
            self.assertIn(KEY,b["pos"])
            locked = row("2026-12-03",9.)
            locked["close"][KEY] = 10.  # locked at open, recovered before the close
            book.execute(b,locked,RULES)
            self.assertIn(KEY,b["sell"])
            d["day"] = "2026-12-04"
            book.execute(b,d,RULES)
            self.assertFalse(b["pos"])
            self.assertAlmostEqual(1e6-b["cash"],performance.roundtrip(10,qty,RULES,etf)["roundtrip_cost"])
        b = pending()
        book.execute(b,row("2026-12-02",11.),RULES)
        self.assertFalse(b["pos"])
        self.assertFalse(b["buy"])
        b = pending()
        book.execute(b,d,RULES,True)
        self.assertLess(b["nav"],1e6-10)
        b = pending()
        book.execute(b,d,dict(RULES,max_roundtrip_bps=1.))
        self.assertFalse(b["pos"])

    def test_sell_capacity_carries_only_unfilled_quantity(self):
        b = pending()
        book.execute(b,row("2026-12-02"),RULES)
        b["sell"][KEY] = "止损"
        limited = row("2026-12-03")
        limited["capacity"][KEY] = 599
        book.execute(b,limited,RULES)
        self.assertEqual(b["pos"][KEY]["qty"],600)
        self.assertIn(KEY,b["sell"])
        book.execute(b,row("2026-12-04"),RULES)
        self.assertFalse(b["pos"])
        self.assertEqual(b["fills"],3)

    def test_buffer_never_overrides_stop(self):
        d = row("2026-12-02")
        b = pending()
        book.execute(b,d,RULES)
        b["pos"][KEY].update(mark=9.4,age=5)
        book.plan(b,d,SCORES,RULES,"B",0.,True)
        self.assertEqual(b["sell"][KEY],"止损")
        self.assertFalse(b["buy"])
        b = book.new(RULES)
        book.plan(b,d,{},RULES,"A",1.,True)
        self.assertFalse(b["buy"])

    def test_frozen_cycle_settles_once_without_backfill(self):
        rows = [row(str(dt.date())) for dt in pd.bdate_range("2026-12-01",periods=9)]
        s = lab.new_state(["PRISM","A"],RULES)
        def advance(n):
            scores = {m:[SCORES]*n for m in s["books"]}
            lab.advance(s,rows[:n],scores,[.01]*n,RULES,rows[n-1]["day"])
        advance(1)
        self.assertEqual(s["due"],"2026-12-09")
        frozen = deepcopy(s)
        advance(9)
        self.assertEqual(s["frozen"],"2026-12-11")
        self.assertEqual(len(s["lanes"]["A"]["rounds"]),1)
        self.assertEqual(s["lanes"]["A"]["rounds"][0]["day"],"2026-12-09")
        self.assertTrue(s["lanes"]["A"]["rounds"][0]["invested"])
        self.assertLess(s["lanes"]["A"]["rounds"][0]["stress"],s["lanes"]["A"]["rounds"][0]["candidate"])
        self.assertFalse(s["books"]["A"]["pos"])
        self.assertTrue(s["books"]["A"]["buy"])
        s = frozen
        del rows[2]
        with self.assertRaisesRegex(ValueError,"缺少结算"):
            advance(7)

    def test_forward_only_shadow_stricter_than_grade(self):
        ok = dict(grade="B",passed=True,dsr_ok=True,hold=.1,periods=12,starts=dict(positive=3),reasons=[])
        results = dict.fromkeys(["oos","hold"],dict(net=.5,stress=.1,dd=-2.,relative=.3,
                                                  ex_best=.01,regimes={"a":.1,"b":.2}))
        def decide(n,grade=ok,stats=results):
            lane = lab.new_state(["PRISM","A"],RULES)["lanes"]["A"]
            lane["rounds"] = [dict(invested=True,candidate=.01,reference=0.,stress=.005)]*n
            lab.review(lane,grade,stats,"2026-12-01")
            return lane["selected"]
        self.assertEqual(decide(11),"reference")
        self.assertEqual(decide(12),"candidate")
        for bad in (dict(grade="C"),dict(dsr_ok=False),dict(hold=0),dict(periods=11),dict(starts=dict(positive=2))):
            self.assertEqual(decide(13,dict(ok,**bad)),"reference")
        for bad in (dict(ex_best=0.),dict(stress=0.),dict(regimes={"a":1.}),dict(relative=0.)):
            self.assertEqual(decide(12,ok,dict(results,hold=dict(results["hold"],**bad))),"reference")

    def test_pinned_library_and_no_backdating(self):
        f = dict(id=1,name="old",code="v1",status="retired")
        refs = [shadow_lab._identity(f)]
        self.assertEqual(profit_lab.frozen_factors([dict(f,id=2,status="active"),f],refs),[f])
        with self.assertRaises(ValueError):
            profit_lab.frozen_factors([dict(f,code="v2")],refs)
        with patch.object(lab,"check"),patch.object(lab.history,"available_sources",return_value=()):
            p22 = dict(expansion=dict(summary=dict(ashare_core=dict(shortlist=NAMES))))
            first = lab.discovery("2026-12-01",p22,{})
            second = lab.discovery("2026-12-02",p22,first)
            self.assertEqual(first["ashare_core"]["seen"],{KEY:"2026-12-01"})
            self.assertEqual(second["ashare_core"]["symbol"],NAMES[1])
            self.assertNotIn("bars",second["ashare_core"])
