import json
import sqlite3
import tempfile
import unittest
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from backend import intraday, precision_rules as rules, precision_history as history
from backend import precision_forward as forward, precision_lab as lab, shadow_lab as shadow


DAY = "2026-12-22"
KEY = "XSHE:000001"
AT = datetime.fromisoformat(DAY+"T09:35:00+08:00")
ACCOUNT = dict(initial_cash=1000000.,max_total_pct=85.,max_industry_pct=30.,max_single_pct=30.,
               default_stop_loss_pct=8.,commission_rate=.00025,slippage_bps=5.,min_commission=5.,
               stamp_duty_rate=.0005,max_roundtrip_bps=35.)


def frame(at, price=10., entry=True):
    bar = dict(end=(at-timedelta(minutes=1)).strftime("%H:%M"),volume=60000,close=price,high=10.,
               vwap=9.9,weak=False)
    signal = dict(entry=entry,base=True,reason="确认",regime="上行",score=1.,kind="stock",bar=bar)
    q = dict(price=price,previous=9.9,volume=100000,quoted_at=at.isoformat(),ask=price+.01,bid=price-.01,
             limit_up=10.89,limit_down=8.91,ask_qty=5000,bid_qty=5000)
    return dict(stamp=at.isoformat(),quotes={KEY:q},signals={KEY:signal},coverage=101,pool="mixed_all")


class PrecisionTests(unittest.TestCase):
    def test_budget_liquidity_and_fee_veto(self):
        self.assertIn("超预算",rules.feasible(KEY,510,90000,ACCOUNT))
        self.assertIn("成交量",rules.feasible(KEY,10,100,ACCOUNT))
        self.assertIn("成本",rules.feasible(KEY,10,500000,dict(ACCOUNT,max_roundtrip_bps=1)))
        self.assertIsNone(rules.feasible(KEY,10,500000,ACCOUNT))
        self.assertIn("超预算",rules.feasible("XSHG:688981",260,500000,ACCOUNT))

    def test_same_slot_only_closed_consecutive_observations(self):
        prior = [{KEY+"/09:36":50000} for _ in range(5)]
        current, trail = {}, {}
        for i,px in enumerate([10.,9.95,10.01]):
            f=frame(AT+timedelta(minutes=i,seconds=i),px)
            x=forward.annotate(f,prior,current,trail,ACCOUNT,Counter())["signals"][KEY]
            if i<2:
                self.assertIsNone(x["flags"]["ratio"])
        self.assertTrue(x["flags"]["combined"])
        self.assertNotIn("flags",f["signals"][KEY])
        self.assertEqual(x["flags"]["ratio"],1.2)
        x=forward.annotate(frame(AT+timedelta(minutes=4)),prior,current,trail,ACCOUNT,Counter())
        self.assertFalse(x["signals"][KEY]["flags"]["retest"])
        self.assertIsNone(rules.features(100,[20]*4,[])["ratio"])
        self.assertFalse(rules.features(100,[20]+[200]*20,[])["volume"])

    def test_missing_minutes_are_not_warmup_or_no_candidates(self):
        for hour in (9,13):
            start=AT.replace(hour=hour,minute=30 if hour==9 else 0)
            self.assertEqual(forward.quality(frame(start)),"warming")
            f=frame(start+timedelta(minutes=4))
            self.assertEqual(forward.quality(f),"verified")
            f["signals"][KEY]["bar"]=None
            self.assertEqual(forward.quality(f),"missing")
            self.assertEqual(forward.quality(dict(f,signals={})),"empty")

    def test_no_stale_or_unconfirmed_intent(self):
        stale=frame(AT)
        stale["quotes"][KEY]["quoted_at"]=(AT-timedelta(seconds=50)).isoformat()
        for f in (stale,frame(AT,entry=False),frame(AT,510)):
            self.assertFalse(forward.annotate(f,[],{},{},ACCOUNT,Counter())["signals"][KEY]["base"])

    def test_no_best_offset_selection_or_missing_data_pass(self):
        r=rules.offsets([0,.1,.1,.1,.1,.1]*10,[0]*60,92)
        self.assertIsNone(r["worst"])
        self.assertEqual(r["starts"][0]["active"],0)
        self.assertEqual(len(r["starts"]),6)
        a=dict(active=12,dd=-2,net=1,stress=1,clean=1,ex_best=1)
        self.assertIn("错峰样本不足",rules.checks(a,a,r,True))
        good=dict(worst=.5,p=.1,positive=3)
        self.assertFalse(rules.checks(a,a,good,True))
        self.assertTrue(rules.checks(a,a,good,False))
        self.assertTrue(rules.checks(a,dict(a,active=11),good,True))
        for field,value in (("dd",-10.01),("net",0),("clean",0),("ex_best",0),("stress",0)):
            self.assertTrue(rules.checks(a,dict(a,**{field:value}),good,True))
        self.assertTrue(rules.checks(a,a,dict(good,worst=.499),True))
        self.assertTrue(rules.checks(a,a,dict(good,p=.101),True))

    def test_attribution_excludes_missing_depth_and_reconciles_costs(self):
        np=history.np
        data=dict(price=np.full((3,4),10.),vol=np.full((3,4),5000),execute=np.full((3,4),True),
                  fill=np.full((3,4),9.7))
        data["vol"][2,0]=10
        trade=dict(qty=100,cost=980.,base=-21,base_sold=history.hist.days[2]+" 09:32")
        parts=history.attribution(trade,data,1,"base")
        self.assertEqual(parts,(20.,-30.,-11.))
        data["vol"][2,:]=0
        self.assertIsNone(history.attribution(trade,data,1,"base"))

    def test_freeze_prevents_same_session_fill_and_preserves_tape(self):
        frames=[(frame(AT),"a"),(frame(AT+timedelta(minutes=1)),"b")]
        parent=dict(day=DAY,version="v",nav=dict(stock=1.,etf=1.),protocol=dict(rules=ACCOUNT),
                    tape=shadow._digest(["a","b"]),resolved=dict(stock=[],etf=[]))
        with patch.object(forward.archive,"frames",return_value=frames):
            one=forward.advance(parent,{},[],lambda:None)
            self.assertEqual(one["attempts"],0)
            self.assertTrue(one["volumes"])
            old=dict(day="2026-12-21",frozen_at="2026-12-21T17:12:55+08:00",nav=parent["nav"])
            two=forward.advance(parent,old,[],lambda:None)
            self.assertEqual((two["attempts"],two["fills"]),(1,1))
            position=two["open"][0]["experiments"][0]
            self.assertGreater(position["bought"],position["signal"])
            self.assertFalse(position["flags"]["volume"])
            self.assertEqual(two["gaps"]["etf"],1)
            with self.assertRaisesRegex(ValueError,"归档"):
                forward.advance(dict(parent,tape="wrong"),old,[],lambda:None)

    def test_five_sessions_to_settle_without_early_credit(self):
        days=["2026-12-15","2026-12-16","2026-12-17","2026-12-18","2026-12-21","2026-12-22"]
        previous=dict(day="2026-12-14",frozen_at="2026-12-14T16:00:00+08:00")
        for i,day in enumerate(days):
            t=datetime.fromisoformat(day+"T09:35:00+08:00")
            frames=[(frame(t,entry=not i),"a"),(frame(t+timedelta(minutes=1),entry=not i),"b")]
            parent=dict(day=day,version="v",nav=dict(stock=1.,etf=1.),protocol=dict(rules=ACCOUNT),
                        tape=shadow._digest(["a","b"]),resolved=dict(stock=[],etf=[]))
            if i==5:
                parent["resolved"]["stock"].append(dict(day=days[0],end=day,gap=False,benchmark=0.,base={}))
            with patch.object(forward.archive,"frames",return_value=frames):
                state=forward.advance(parent,previous,[],lambda:None)
            self.assertEqual(len(state["resolved"]["stock"]),int(i==5))
            previous=dict(state,day=day,frozen_at=previous["frozen_at"])
        row,=state["resolved"]["stock"]
        self.assertEqual(row["strength"]["fills"],1)
        self.assertEqual(row["combined"]["fills"],0)
        self.assertLess(row["strength"]["net"],0)
        self.assertLess(row["strength"]["stress"],row["strength"]["net"])
        shadow._dump(state)

    def test_frozen_price_audit_survives_rolling_cache_changes(self):
        flags=history.np.arange(126)%3==0
        first={KEY:dict(flags=flags)}
        frozen=history.pin_audit(first,None)
        second={KEY:dict(flags=~flags)}
        history.pin_audit(second,frozen)
        self.assertTrue(history.np.array_equal(second[KEY]["flags"],flags))
        with self.assertRaises(ValueError):
            history.pin_audit(second,{KEY:"0a"})
        with self.assertRaises(ValueError):
            history.pin_audit({},frozen)

    def test_mismatched_fills_block_and_audit_difference_is_reported(self):
        m=dict(net=1.,stress=.9,ex_best=.8,active=20,fills=25,locked=3,attempts=30,dd=-.1,
               per_cash=.2,clean=1.,flagged=0)
        def control(stage):
            return dict(pools={"stock":{"arms":{"base":dict(oos=stage,hold=m)}}})
        report=control(dict(m,flagged=3,clean=.1))
        history.compare_controls(report,control(m))
        self.assertEqual(report["pools"]["stock"]["audit_delta"]["oos"]["current"],3)
        with self.assertRaisesRegex(ValueError,"执行结果"):
            history.compare_controls(report,control(dict(m,fills=15)))

    def test_signals_do_not_overwrite_frozen_price_flags(self):
        keys = [f"XSHE:{i:06d}" for i in range(1,25)]
        values = history.np.full((126,30),10.)
        mask = history.np.zeros_like(values, dtype=bool)
        mask[1,4] = True
        data = dict(price=values, high=values, vwap=values, vol=values*6000, pct=values,
                    valid=mask, flags=mask[:,4], audit=dict(bars=1))
        expected = history.pin_audit(dict.fromkeys(keys,data),None)
        with patch.object(history.hist,"load",return_value=data), \
                patch.object(history.hist,"signals",return_value=[(1,KEY,True)]), \
                patch.object(history.hist,"run_one",return_value={}), \
                patch.object(history,"summarize",side_effect=lambda *a:{}), \
                patch.object(rules,"features",wraps=rules.features) as features:
            report = history.evaluate(dict(core=keys,rules=ACCOUNT),dict.fromkeys(keys,"sha"),85,lambda:None)
            features.assert_called_once()
            self.assertEqual(report["price_flags"],expected)
            history.pin_audit(dict.fromkeys(keys,data),report["price_flags"])

    def test_recover_only_identical_bootstrap_report(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        def connect():
            return sqlite3.connect(Path(tmp)/"archive.sqlite")
        c = connect()
        self.addCleanup(c.close)
        c.execute("CREATE TABLE app_meta(key TEXT PRIMARY KEY,value TEXT)")
        source = dict(inputs={KEY:"sha"},version="v",history={})
        seal = shadow._digest(source)
        c.execute("INSERT INTO app_meta VALUES(?,?)",
                  (lab.replay_lab.PREFIX+"0000-freeze",shadow._dump(dict(source,seal=seal))))
        features = rules.features(50,[],[])
        report = dict(bars=126,pools={})
        old = dict(source=seal,price_flags=features,trials=96,
                   summary=dict(history=dict(report,audit_id=shadow._digest(features)[:12])))
        pinned = {KEY:"00"*16}
        legacy = lab.version(source,legacy_freeze=True)
        version = lab.version(source)
        self.assertNotEqual(legacy,version)
        record = dict(old,version=legacy,day="",prior=None,attempts=0,observed=0,fills=0,
                      open=[],resolved=dict(stock=[],etf=[]))
        def save(record):
            c.execute("INSERT INTO app_meta VALUES(?,?)",
                      (lab.PREFIX+(record["day"] or "0000-freeze"),
                       shadow._dump(dict(record,seal=shadow._digest(record)))))
            c.commit()
        save(record)
        self.assertEqual(lab.previous(c,version,legacy)[0]["source"],seal)
        with patch.object(lab.system_ops,"_connect",connect), \
                patch.object(history,"evaluate",return_value=dict(report,price_flags=pinned)) as replay:
            self.assertEqual(lab.recover_audit(old,source,{}),pinned)
            replay.assert_called_once_with({},source["inputs"],96,lab.guard,None)
            replay.return_value = dict(report,bars=125,price_flags=pinned)
            with self.assertRaisesRegex(ValueError,"原始冻结报告"):
                lab.recover_audit(old,source,{})
            with self.assertRaisesRegex(ValueError,"原始分钟归档"):
                lab.recover_audit(old,dict(source,inputs={}),{})
        save(dict(record,day=DAY,prior=shadow._digest(record)))
        with self.assertRaisesRegex(ValueError,"归档"):
            lab.previous(c,version,legacy)

    def test_p27_independent_append_only_and_seal(self):
        tmp=self.enterContext(tempfile.TemporaryDirectory())
        path=Path(tmp)/"review.sqlite"
        def connect():
            return sqlite3.connect(path)
        c=connect()
        self.addCleanup(c.close)
        c.execute("CREATE TABLE app_meta(key TEXT PRIMARY KEY,value TEXT)")
        c.execute("INSERT INTO app_meta VALUES('p25:minute:untouched','same')")
        c.commit()
        parent=dict(day="",seal="p26",version="v",source="p25",trials=80,inputs={})
        minute=dict(day=DAY,seal="p25",version="v",protocol=dict(core=[KEY],rules=ACCOUNT),nav={})
        with patch.object(lab.system_ops,"_connect",connect),patch.object(lab,"guard"), \
                patch.object(lab.minute_archive,"latest",return_value=minute), \
                patch.object(lab.replay_lab,"latest",return_value=parent), \
                patch.object(lab.minute_archive,"version",return_value="v"), \
                patch.object(lab.replay_lab,"version",return_value="v"), \
                patch.object(lab.research_session,"present",return_value=True):
            r=lab.run(None)
            self.assertEqual(r,lab.run(None))
            self.assertEqual(r["trials"],96)
            self.assertTrue(r["research_only"])
            self.assertEqual(c.execute("SELECT count(*) FROM app_meta").fetchone()[0],2)
            self.assertEqual(c.execute("SELECT value FROM app_meta WHERE key LIKE 'p25:%'").fetchone()[0],"same")
            k,v=c.execute("SELECT * FROM app_meta WHERE key LIKE 'p27:%'").fetchone()
            payload=json.loads(v)
            payload["trials"]=1
            c.execute("UPDATE app_meta SET value=? WHERE key=?",(json.dumps(payload),k))
            c.commit()
            with self.assertRaisesRegex(ValueError,"归档"):
                lab.run(None)

    def test_opening_retry_once_for_empty_observation_never_orders_twice(self):
        at=AT.replace(minute=30)
        missing=dict(holdings=[dict(price=None)],orders=[])
        plan=dict(holdings=[dict(price=10.)],orders=[dict(side="sell")],summary="复核")
        with patch.object(intraday,"_opening_retry",return_value=True), \
                patch.object(intraday,"risk",side_effect=[missing,plan,plan]) as run:
            self.assertEqual(len(intraday._work(dict(account_id=1),"risk",at)["orders"]),1)
            self.assertEqual(run.call_count,2)
            intraday._work(dict(account_id=1),"risk",at)
            self.assertEqual(run.call_count,3)
        with patch.object(intraday.time,"sleep"),patch.object(intraday,"now",return_value=at+timedelta(seconds=30)):
            self.assertFalse(intraday._opening_retry({},"risk",at))
            self.assertFalse(intraday._opening_retry({},"radar",AT))
