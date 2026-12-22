"""Offline P24 safety tests, using synthetic quotes and isolated ledgers."""
from datetime import datetime,timedelta
import json
import sqlite3
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from backend import short_lab as lab, short_scan as scan, short_route as route, short_review as review
from backend import paper_gate, shadow_lab

KEY = "XSHG:600519"
DAY = "2026-12-22"
AT = datetime.fromisoformat(DAY+"T09:42:00+08:00")


def fixture():
    name = lab.STOCK[0]
    history = [dict(invested=True,candidate=.02,reference=.001,stress=.01) for _ in range(12)]
    lane = dict(selected="candidate",rounds=history,window60=-.02,window120=-.04)
    rating = dict(grade="B",passed=True,dsr_ok=True,dsr=.6,p=.08,hold=3.,periods=15,starts=dict(positive=3),reasons=[])
    stats = dict(net=2.,stress=.7,ex_best=.4,relative=1.,dd=-6.,regimes={"bull":1,"flat":.5})
    info = dict(rating=rating,oos=stats,hold=stats,reasons=[])
    state = dict(frozen="2026-12-21",lanes={name:lane},books={name:dict(buy={KEY:dict(budget=25000.,max_qty=1200)})})
    record = dict(states={"ashare_core":state},day=state["frozen"],version="a"*64,
                  summary=dict(models={name:info},ready=[name]))
    pick = dict(canonical_key=KEY,rank=1,score=.8,name="测试",last_date=DAY,last_close=11.,ret_5d_pct=2.)
    base = dict(pool_id="mixed_all",model_type="prism_moe",as_of_date=DAY,sync_errors_count=0,
                stale_symbols=[],top_picks=[pick],all_ranks={KEY:dict(rank=1,score=.8)},
                backtest=dict(validation_gate=dict(grade="C",passed=False)))
    meta = dict(active=False,symbol_signals={})
    args = dict(sentiment_ok=True,sent_date=DAY,stale_positions=[])
    original = paper_gate.evaluate_paper_gate(base,expected_td=DAY,model="prism_moe",pool="mixed_all",meta=meta,**args)
    original["entry_monitor"] = dict(paused=False)
    return dict(record=record,base=base,original=original,pool="mixed_all",day=DAY,meta=meta,held=set(),at=AT,**args)


class ShortTests(unittest.TestCase):
    def test_scanner_separates_delays_and_rejects_bad_quotes(self):
        q = dict(name="样本",price=11.,opening=10.,pct=6.5,amount=7000.,volume=30000,
                 dif=.2,dea=.1,rv=1.7,high=11.,quoted_at=(AT-timedelta(minutes=16)).isoformat())
        data = scan.screen({KEY:q,"a":dict(q,name="ST样本"),"b":dict(q,price=np.nan),
                            "c":dict(q,quoted_at=(AT-timedelta(days=1)).isoformat()),
                            "d":dict(q,quoted_at=(AT+timedelta(seconds=3)).isoformat())},{},set(),AT)
        self.assertEqual((data["covered"],data["hot"],data["count"]),(1,1,1))
        card = data["cards"][0]
        self.assertIn("延时",card["reason"])
        self.assertIn("MACD 多头",card["tags"])
        scan.verify_cards(data,lambda:AT,lambda keys:{KEY:q})
        self.assertNotIn("verified",card)
        scan.verify_cards(data,lambda:AT,lambda keys:{KEY:dict(q,quoted_at=AT.isoformat(),pct=1.)})
        self.assertEqual(card["verified"]["pct"],1.)
        self.assertNotIn("orders",card)

    def test_price_comparison_is_not_backdated(self):
        items = [dict(side=k,day="2026-12-21",symbol=KEY,price=10.,marks={}) for k in ("watch","sell","buy")]
        result = review.settle(items,DAY,{KEY:9.})
        self.assertEqual({r["side"]:r["mean"] for r in result},dict(watch=-10,sell=10,buy=-10))
        self.assertEqual(review.settle(items,"2026-12-23",{}),[])
        self.assertEqual(review.settle(items,"2026-12-24",{})[0]["count"],0)
        self.assertIsNone(items[0]["marks"]["3"])

    def test_independent_qualified_lane_cannot_rewrite_prism(self):
        args = fixture()
        gate,picks = route.fallback(**args)
        self.assertTrue(gate["allow_buy"])
        self.assertFalse(args["original"]["allow_buy"])
        self.assertEqual(gate["original_gate"]["grade"],"C")
        self.assertEqual(picks[0]["short_budget"],25000.)
        self.assertNotIn("short_budget",args["base"]["top_picks"])
        for extra in (dict(held={KEY}),dict(at=AT.replace(hour=10)),dict(record=None),
                      dict(stale_positions=[KEY]),dict(sentiment_ok=False),dict(meta={}),dict(pool="etf_core")):
            self.assertIsNone(route.fallback(**{**args,**extra}))
        for k,v in (("reasons",["风险暂停"]),("entry_monitor",{"paused":True}),("freshness_issues",["过期"])):
            self.assertIsNone(route.fallback(**{**args,"original":dict(args["original"],**{k:v})}))

    def test_every_gate_must_pass(self):
        for key,val in (("grade","C"),("dsr",.49),("hold",0),("periods",11),("p",.11),("passed",False)):
            args = fixture()
            args["record"]["summary"]["models"][lab.STOCK[0]]["rating"][key]=val
            self.assertIsNone(route.fallback(**args),key)
        for key,val in (("stress",0),("dd",-10.1),("ex_best",-1),("relative",-1)):
            args = fixture()
            args["record"]["summary"]["models"][lab.STOCK[0]]["hold"][key]=val
            self.assertIsNone(route.fallback(**args),key)
        args = fixture()
        args["record"]["states"]["ashare_core"]["lanes"][lab.STOCK[0]]["rounds"].pop()
        self.assertIsNone(route.fallback(**args))

    def test_no_future_values(self):
        index = pd.date_range("2026-01-01",periods=80)
        c = pd.DataFrame(np.random.default_rng(32).uniform(9,11,(80,6)),index=index)
        panel = dict(close=c,open=c*.99,frames={k:pd.DataFrame({"date":index,"volume":c[k]*1000}) for k in c})
        groups = {dt:{k:"test" for k in c} for dt in index}
        before,weak = lab.lanes(panel,groups,False)
        c.iloc[-1] *= 4
        after,changed = lab.lanes(panel,groups,False)
        self.assertEqual(set(before),set(lab.STOCK))
        for k in before:
            pd.testing.assert_frame_equal(before[k].iloc[:-1],after[k].iloc[:-1])
        pd.testing.assert_frame_equal(weak.iloc[:-1],changed.iloc[:-1])

    def test_append_only_and_idempotent(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        tmp = Path(self.enterContext(TemporaryDirectory()))/"data.db"
        conn = sqlite3.connect(tmp)
        self.addCleanup(conn.close)
        conn.execute("CREATE TABLE app_meta (key TEXT PRIMARY KEY, value TEXT)")
        protocol = dict(pools={},account=1,factors=[],rules={})
        baseline = json.dumps(dict(day=DAY,protocol=protocol,version=shadow_lab._digest(protocol),trials=42))
        conn.executemany("INSERT INTO app_meta VALUES(?,?)",[("p22:paired:"+DAY,"p22"),("p23:experts:"+DAY,baseline)])
        conn.commit()
        with patch.object(lab.parent,"check"),patch.object(lab.parent.LAB,"_check"),patch.object(
                lab.ops,"_connect",side_effect=lambda:sqlite3.connect(tmp)),patch.object(lab.shadow,"list_factors",return_value=[]),patch.object(
                lab.parent.LAB,"_load",return_value={}) as load,patch.object(review,"review_day",return_value=([],{})):
            self.assertEqual(lab.run(DAY),lab.run(DAY))
            load.assert_called_once()
        self.assertEqual([x[0] for x in conn.execute("SELECT value FROM app_meta ORDER BY key")][:2],["p22",baseline])
        record = lab.latest(conn)
        seal = record.pop("seal")
        self.assertEqual(shadow_lab._digest(record),seal)
        self.assertEqual(conn.execute("SELECT count(*) FROM app_meta").fetchone()[0],3)
