import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from backend import minute_transport, minute_lab as lab, minute_feed as feed, minute_book as book
from backend import minute_archive as arc, minute_validation as val, intraday

DAY = "2026-12-22"
KEY = "XSHE:000001"
AT = datetime.fromisoformat(DAY+"T09:35:00+08:00")
RULES = dict(initial_cash=1000000., max_total_pct=85.,max_industry_pct=30.,max_single_pct=30.,
             default_stop_loss_pct=8.,commission_rate=.00025,slippage_bps=5.,min_commission=5.,
             stamp_duty_rate=.0005,max_roundtrip_bps=35.)


def quote(t,px=10.2):
    return dict(name="平安银行",price=px,previous=10.,ask=px+.01,bid=px-.01,volume=500000,
                ask_qty=3000,bid_qty=3000,limit_up=11.,limit_down=9.,quoted_at=t.isoformat())


def info():
    return dict(base=True,entry=True,kind="stock",regime="震荡",score=2.,reason="确认",
                bar=dict(end="09:34",volume=50000,weak=False,reclaim=False,lift=True,close=10.2,vwap=10.1))


def frame(t,q,signals):
    return dict(stamp=t.isoformat(),version="v",coverage=100,pool="mixed_all",membership="",
                signals=signals,quotes={KEY:q})


class MinuteTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(arc,"ROOT",self.root))
        arc.members.cache_clear()
        self.addCleanup(arc.members.cache_clear)

    def test_tape_replay_delta_integrity(self):
        one = dict(frame(AT,quote(AT),{KEY:info()}),coverage=1)
        self.assertTrue(arc.append(DAY,one,{KEY:[1]}))
        self.assertFalse(arc.append(DAY,one,{KEY:[2]}))
        two = dict(frame(AT+timedelta(minutes=1),{}, {}),coverage=1)
        self.assertTrue(arc.append(DAY,two,{KEY:[1]}))
        self.assertEqual([f for f,_ in arc.frames(DAY,"v")],[one,two])
        self.assertEqual([f["universe"] for f,_ in arc.frames(DAY,"v",include_universe=True)],[{KEY:[1]}]*2)
        with self.assertRaises(ValueError):
            list(arc.frames(DAY,"other"))
        with arc.tape(DAY,True) as c:
            self.assertEqual(arc.unpack(c.execute("select universe from ticks order by slot desc").fetchone()[0]),{})
            c.execute("update ticks set hash='bad'")
        with self.assertRaises(ValueError):
            list(arc.frames(DAY,"v"))

    def test_reclaim_and_regime_require_complete_minutes(self):
        tape = dict(date="20261222",data=["0931 10.1 100 101000","0932 10 200 201000",
            "0933 10 300 301000","0934 10.2 400 403000","0935 9 500 493000"])
        bar = feed.closed_minutes(tape,AT)
        self.assertEqual((bar["close"],bar["volume"],bar["reclaim"]),(10.2,10000,True))
        self.assertIsNone(feed.closed_minutes(dict(tape,date="20261221"),AT))
        self.assertIsNone(feed.closed_minutes(dict(tape,data=tape["data"][1:]),AT))
        row = ["平安银行","09:34",10,10.2,10,10.2,1,10.1,2,"","银行",1,.7]
        def test(b=bar,regime="震荡",q=None):
            return feed.signal(KEY,row,b,q or quote(AT),regime,AT)
        self.assertTrue(test()["entry"])
        self.assertFalse(test(dict(bar,reclaim=False))["entry"])
        self.assertFalse(test(regime="退潮")["entry"])
        self.assertFalse(test(q=quote(AT-timedelta(seconds=46)))["base"])
        self.assertFalse(test(None)["base"])
        self.assertEqual(feed.asset("XSHG:510300"),"etf")

    def test_entry_exit_locks_depth_costs_and_pairing(self):
        b = book.start(DAY)
        def step(t,q,data):
            today = b if str(t.date())==DAY else book.start(str(t.date()))
            book.step([b],today,frame(t,q,data),RULES)
        step(AT,quote(AT),{KEY:dict(info(),entry=False,agent={"allow":False})})
        p = b["experiments"][0]
        t = AT+timedelta(minutes=1)
        self.assertIsNone(book.fill(p,quote(AT),t,RULES))
        self.assertIsNone(book.fill(p,dict(quote(t),ask_qty=1),t,RULES))
        self.assertIsNone(book.fill(p,quote(t,10.3),t,RULES))
        self.assertIsNone(book.fill(p,quote(t),t,dict(RULES,max_roundtrip_bps=1)))
        self.assertIsNone(book.fill(p,quote(t+timedelta(minutes=1)),t+timedelta(minutes=1),RULES))
        step(t,quote(t),{KEY:info()})
        self.assertEqual(len(b["experiments"]),1)
        self.assertEqual(p["qty"],2500)
        self.assertLessEqual(p["cost"],50000)
        t += timedelta(minutes=2)
        step(t,quote(t),{KEY:dict(info(),bar=dict(info()["bar"],end="09:37",weak=True))})
        self.assertTrue(p["orders"]["exit"]["locked"])
        t += timedelta(minutes=1)
        step(t,quote(t,9.5),{})
        self.assertFalse(p["sales"])
        t += timedelta(days=1)
        step(t,dict(quote(t,9.5),bid_qty=2),{})
        self.assertIsNone(book.summarize(b,"stock",RULES))
        t += timedelta(minutes=1)
        step(t,quote(t,9.5),{})
        out = book.summarize(b,"stock",RULES)
        self.assertLess(out["base"]["stress"],out["base"]["net"])
        self.assertEqual(out["exit"]["locked"],1)
        self.assertEqual(out["agent"]["paired"],1)
        self.assertEqual(out["agent"]["n"],0)
        self.assertEqual(out["entry"]["attempts"],0)

    def test_agent_batches_are_not_three_observations(self):
        c = sqlite3.connect(":memory:")
        self.addCleanup(c.close)
        c.execute("create table predictions(id integer primary key,symbol,batch_key,base_date,base_close,"
                  "created_at,horizon_days,expected_return_pct,source_engine)")
        def add(h,stamp=AT-timedelta(seconds=1),batch="ta135-x",px=10.2):
            c.execute("insert into predictions values(null,?,?,?,?,?,?,?,?)",
                      (KEY,batch,DAY,px,stamp.isoformat(),h,1,"TradingAgents-AI"))
        def read():
            return arc.agents(c,{KEY},AT,{KEY:quote(AT)})
        add(1)
        add(3)
        add(5,AT)
        add(5,batch="ta135-z")
        add(5,px=11)
        self.assertEqual(read(),{})
        add(5)
        self.assertEqual(read()[KEY]["returns"],[1,1,1])

    def test_first_close_and_idempotent_ledger(self):
        path = self.root/"lab.db"
        spec=dict(rules=RULES)
        with sqlite3.connect(path) as c:
            c.execute("create table app_meta(key text primary key, value text)")
            c.execute("insert into app_meta values('p24:short:old','original')")
        c.close()
        with patch.object(lab.ops,"_connect",side_effect=lambda:sqlite3.connect(path)), \
             patch.object(lab.adaptive_lab,"_check"), patch.object(lab,"baseline",return_value=(spec,dict(stock=1,etf=1),64)):
            first = lab.run(DAY)
            self.assertEqual(first,lab.run(DAY))
            self.assertFalse(first["ready"])
            self.assertEqual(first["days"],dict(stock=0,etf=0))
            with sqlite3.connect(path) as c:
                self.assertEqual(c.execute("select value from app_meta where key like 'p24%'").fetchone()[0],"original")
                self.assertEqual(c.execute("select count(*) from app_meta").fetchone()[0],2)
                self.assertEqual(lab.history(c,arc.version(spec))["stock"],[])
                c.execute("update app_meta set value=replace(value,'64,','65,') where key like 'p25%'")
            c.close()
            with self.assertRaises(ValueError):
                lab.run(DAY)

    def test_gates_pass_only_on_complete_profitable_independent_rounds(self):
        rows = []
        for i in range(192):
            base = book.summarize(book.start(DAY),"stock",RULES)["base"]
            arm = dict(base,net=.01+.001*(i%5),stress=.009,best=.005,n=5,ic=.2+.01*(i%4))
            rows.append(dict(day=i,end=i+5,base=base,entry=arm,regime="震荡" if i%2 else "上行",benchmark=.001))
        train,test,hold,fwd = val.split(rows)
        self.assertLess(train[-1]["end"],test[0]["day"])
        self.assertLess(test[-1]["end"],hold[0]["day"])
        self.assertEqual(len(fwd),12)
        self.assertTrue(all(a["end"]<b["day"] for a,b in zip(fwd,fwd[1:])))
        self.assertFalse(val.grade(rows[:119],"entry",64)["ready"])
        self.assertFalse(val.grade(rows[:180],"entry",64)["ready"])
        self.assertFalse(val.grade(rows,"entry",64,True)["ready"])
        out = val.grade(rows,"entry",64)
        self.assertTrue(out["ready"],out["reasons"])
        rows[110]["entry"]["stress"]=-.9
        self.assertFalse(val.grade(rows,"entry",64)["ready"])

    def test_collect_replay_and_close_six_sessions(self):
        path = self.root/"main.db"
        db = lambda:sqlite3.connect(path)
        c = db()
        self.addCleanup(c.close)
        c.execute("create table app_meta(key text primary key,value text)")
        cfg = dict(account_id=1,pool_id="mixed_all")
        spec = dict(rules=RULES,account=1,core=[KEY])
        nav = dict(stock=1,etf=1)
        for module,name,value in [
            (lab.adaptive_lab,"_check",None),(lab,"baseline",(spec,nav,64)),(arc,"account_rules",RULES),
            (intraday,"_valid",True),(arc.research_session,"present",True),
            (arc.research_session,"check_memory",None),(arc.provider_registry,"available_ohlcv",True),
            (arc,"agents",{}),(feed,"universe",{KEY:["银行"]})]:
            self.enterContext(patch.object(module,name,return_value=value))
        self.enterContext(patch.object(lab.ops,"_connect",side_effect=db))
        self.enterContext(patch.object(intraday.paper,"_connect",side_effect=db))
        from backend import replay_lab as p26
        self.enterContext(patch.object(p26.replay_history,"manifest",return_value={}))
        self.enterContext(patch.object(p26,"datetime",wraps=datetime))
        p26.datetime.now.return_value = AT-timedelta(days=1)
        lab.run("2026-12-21")
        p26.bootstrap()
        self.assertEqual(p26.latest(c)["summary"]["lanes"]["stock"]["count"],0)
        times = [AT,AT+timedelta(minutes=1)]
        from backend.trading_calendar import future_sessions
        for d in future_sessions(DAY,5):
            t=AT.replace(day=d.day,hour=10)
            times.extend([t,t+timedelta(minutes=1)])
        for t in times:
            rows = {f"XSHE:{i:06d}":["公司","09:34",10.,10.2,10.,10.2,1,10.1,2.] for i in range(1,110)}
            with patch.object(arc,"datetime") as clock, patch.object(feed,"broad",return_value=(rows,"test")), \
                 patch.object(minute_transport,"confirmations",return_value=({KEY:info()["bar"]},{"detail":"测试源","providers":{KEY:"测试源"}})), \
                 patch.object(arc.market,"quotes",return_value={KEY:quote(t)}):
                clock.now.return_value=t
                result = arc.collect(cfg,t)
                self.assertEqual(result["orders"],[])
            if t.minute==36:
                out = lab.run(str(t.date()))
                sealed = arc.latest(c)["seal"]
                study=p26.run(str(t.date()))
                self.assertEqual(study,p26.run(str(t.date())))
                self.assertEqual(arc.latest(c)["seal"],sealed)
                if t.date()==AT.date():
                    self.assertEqual(out["today"]["filled"],1)
        self.assertEqual(study["lanes"]["stock"]["count"],1)
        self.assertEqual(study["lanes"]["stock"]["arms"]["confirm"]["fills"],1)
        self.assertEqual(study["lanes"]["etf"]["count"],0)
        self.assertTrue(study["research_only"])
        self.assertEqual(out["days"],{"stock":1,"etf":0})
        self.assertEqual(out["models"]["stock"]["base"]["metrics"]["n"],1)
        self.assertFalse(out["ready"])
        self.assertEqual(len(lab.history(c,arc.version(spec))["stock"]),1)
