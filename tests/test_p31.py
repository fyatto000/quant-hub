import json
from contextlib import contextmanager
from datetime import timedelta
import unittest
from unittest.mock import patch

from backend import intraday, pilot_lab as lab, pilot_book as book, pilot_cycle as cycle
from backend import pilot_evolution as evo

if __package__:
    from .test_p30 import baseline, database, CFG, K, S, T, quote
else:
    from test_p30 import baseline, database, CFG, K, S, T, quote


class CycleTests(unittest.TestCase):
    def setUp(self):
        self.c = database()
        self.addCleanup(self.c.close)
        self.cfg = dict(CFG,enabled=True,mode="auto")
        self.b,self.f = baseline()
        self.b.update(generation=31)
        self.b["profiles"] = cycle.profiles(self.c,self.cfg,self.b,self.b["day"])
        self.c.execute("INSERT INTO app_meta VALUES('p17',?)",(json.dumps(self.cfg),))
        self.c.commit()

    def interrupt(self):
        self.b["streak"] = 3
        book.mark(self.b)
        cycle.latch(self.c,self.cfg,self.b,T)
        self.assertTrue(self.b["pause"])

    def eligible(self):
        self.interrupt()
        results = [dict(entry=f"2026-12-{day}T09:40:00+08:00",exit="2026-12-23T10:00:00+08:00",
                        stress_cash=20.,pnl=40.,key=self.b["proof"]["core"][i%2])
                   for i,day in enumerate([16,17,18,21,22])]
        at=T-timedelta(days=9)
        self.b["incident"].update(results=results,last_day=self.b["day"],at=at.isoformat(),fresh=True,
                                   version=cycle.version(self.b,self.cfg),busy=False)
        self.b.update(last_scan=T.isoformat())
        return cycle.recovery(self.b,self.b["day"])["token"]

    def test_migration_cannot_reset_losses_or_replay_intents(self):
        self.b.update(generation=30,pending={K:{"ref":11}},streak=3,peak=50200.)
        book.mark(self.b)
        raw=json.dumps(self.b)
        self.c.execute("INSERT INTO app_meta VALUES('p30:pilot:1',?)",(raw,))
        for _ in range(2):
            lab.migrate(self.c,self.cfg,T)
        b=lab.read(self.c,self.cfg)
        self.assertEqual(b["peak"],50200.)
        self.assertTrue(b["pause"] and b["incident"])
        self.assertFalse(b["pending"])
        self.assertEqual(b["generation"],31)
        self.assertEqual(self.c.execute("SELECT value FROM app_meta WHERE key='p30:pilot:1'").fetchone()[0],raw)
        self.assertEqual(self.c.execute("SELECT count(*) FROM app_meta WHERE key glob 'p31:1:audit:*'").fetchone()[0],1)

    def test_review_rejects_drawdown_missing_data_stale_busy_and_recent_loss(self):
        token=self.eligible()
        self.assertTrue(token)
        day=self.b["day"]
        for update in [dict(fresh=False),dict(busy=True),dict(last_day="2026-12-23"),dict(failed=True),
                       dict(results=[]),dict(reason="回撤触线")]:
            b=dict(self.b,incident=dict(self.b["incident"],**update))
            self.assertIsNone(cycle.recovery(b,day)["token"])
        for update in [dict(peak=53000.),dict(enabled=False),dict(stale=[K]),dict(positions={K:{}})]:
            self.assertIsNone(cycle.recovery(dict(self.b,**update),day)["token"])
        self.b["incident"]["results"][-1]["pnl"]=-5
        self.assertIsNone(cycle.recovery(self.b,day)["token"])

    def test_confirmation_is_once_only_preserves_peak_and_limits_positions(self):
        token=self.eligible()
        @contextmanager
        def db(write=False):
            with self.c:
                yield self.c
        lab.save(self.c,self.cfg,self.b,0)
        self.c.commit()
        self.enterContext(patch.object(intraday,"db",db))
        self.enterContext(patch.object(intraday,"now",return_value=T))
        self.enterContext(patch.object(intraday.research_session,"present",return_value=True))
        self.enterContext(patch.object(lab,"evidence",return_value=self.b["proof"]))
        self.enterContext(patch.object(lab.archive,"account_rules",return_value=self.b["rules"]))
        for revision,value in (("bad",token),("abc","0"*64)):
            with self.assertRaises(ValueError):
                cycle.resume(1,revision,value)
        self.assertTrue(lab.read(self.c,self.cfg)["pause"])
        cycle.resume(1,"abc",token)
        b=lab.read(self.c,self.cfg)
        self.assertEqual((b["peak"],b["cash"],b["probation"],book.slots(b)),(50000,50000,3,1))
        self.assertFalse(b["pause"])
        with self.assertRaises(ValueError):
            cycle.resume(1,"abc",token)
        self.assertEqual(json.loads(self.c.execute("SELECT value FROM app_meta WHERE key='p17'").fetchone()[0]),self.cfg)

    def test_paused_shadow_fills_and_final_sale_do_not_touch_real_cash(self):
        self.interrupt()
        picks=[(1,K,"volume")]
        t=T
        cycle.update_paths(self.c,self.cfg,self.b,t,picks,self.f["signals"],self.f["quotes"],"上行")
        paths=cycle.load(self.c,self.cfg)
        self.assertTrue(paths["recovery"]["pending"])
        def step(at,price,depth=30000):
            q=dict(quote(at,price),bid_qty=depth)
            cycle.advance(self.c,self.cfg,self.b,paths,at,{K:q},{},True)
        step(t,10.)
        self.assertFalse(paths["etf/base"]["positions"])
        step(t+timedelta(seconds=15),10.)
        self.assertTrue(paths["etf/base"]["positions"])
        step(t+timedelta(minutes=1),9.4)
        self.assertFalse(self.b["incident"].get("results"))
        day2=t+timedelta(days=1)
        step(day2,9.4,100)
        self.assertFalse(self.b["incident"].get("results"))
        step(day2+timedelta(seconds=15),9.4)
        x=self.b["incident"]["results"][0]
        self.assertLess(x["stress_cash"],x["pnl"])
        self.assertLess(x["net"],0)
        self.assertEqual(x["why"],"止损")
        self.assertEqual(self.b["cash"],50000)
        self.assertTrue(self.b["pause"])
        self.assertFalse(self.b["orders"])
        self.assertEqual(self.c.execute("SELECT count(*) FROM app_meta WHERE key glob 'p31:1:closed:*'").fetchone()[0],1)
        self.assertFalse(cycle.recovery(self.b,self.b["day"])["token"])

    def test_counterfactual_exits_need_same_minute_depth_no_catchup(self):
        x=dict(key=K,entry=T.isoformat(),qty=200,cost=2006)
        cycle.schedule_marks(self.c,self.cfg,"etf/base",x)
        refs=list(self.c.execute("SELECT key FROM app_meta WHERE key glob 'p31:1:marks:*'"))
        self.assertEqual(len(refs),3)
        for day in (1,5,7):
            at=T+timedelta(days=day)
            ref=cycle.mark_key(self.cfg,str(at.date()),"09:36")
            def mark(t,q):
                cycle.check_marks(self.c,self.cfg,t,{K:q},self.b["rules"])
                return list(evo.load(self.c,ref).values())[0]
            self.assertNotIn("net",mark(at,dict(quote(at),bid_qty=100)))
            self.assertNotIn("net",mark(at+timedelta(minutes=1),quote(at)))
            self.assertGreater(mark(at,quote(at,10.2))["net"],0)
            self.assertGreater(mark(at,quote(at,9.))["net"],0)
        cycle.progress(self.c,self.cfg,self.b,"2027-01-01")
        self.assertEqual(set(self.b["horizons"]),{"1","3","5"})

    def test_independent_profiles_ignore_incomplete_and_current_closures(self):
        day=self.b["day"]
        for i in range(20):
            key=cycle.root(self.cfg)+"closed:"+cycle.version(self.b,self.cfg)+":etf:"+f"2026-11-{i+1:02}"
            paths={"09:34/base":dict(signal="t",key=K,net=-25,stress=-40,regime="震荡"),
                   "09:34/rotation":dict(signal="u",key=str(i%2),net=50,stress=25,regime="震荡")}
            evo.store(self.c,key,dict(paths=paths,settled=day))
        self.assertEqual(cycle.profiles(self.c,self.cfg,self.b,day)["etf"]["days"],0)
        p=cycle.profiles(self.c,self.cfg,self.b,"2026-12-25")
        self.assertEqual(p["stock"]["policy"],"base")
        self.assertEqual(p["etf"]["regimes"]["震荡"]["policy"],"rotation")
        self.assertEqual(p["etf"]["regimes"]["上行"]["policy"],"base")

    def test_shadow_errors_cannot_undo_exit_or_approve_recovery(self):
        self.assertTrue(self.eligible())
        def fail(*args):
            evo.store(self.c,"partial",{"bad":True})
            self.b["incident"]["results"].clear()
            raise ValueError("test")
        evo.store(self.c,"prior_exit",{"qty":200})
        with patch.object(cycle,"advance",side_effect=fail), self.assertLogs(lab.__name__,level="ERROR"):
            lab.shadow_step(self.c,self.cfg,self.b,T,{},{},False)
        self.assertEqual(evo.load(self.c,"prior_exit"),{"qty":200})
        self.assertFalse(evo.load(self.c,"partial"))
        self.assertEqual(len(self.b["incident"]["results"]),5)
        self.assertIsNone(cycle.recovery(self.b,self.b["day"])["token"])

    def test_extended_stock_watch_and_only_post_incident_results(self):
        t=T.replace(hour=14)
        picks=cycle.update_paths(self.c,self.cfg,self.b,t,[(1,S,"reclaim")],
                                 self.f["signals"],self.f["quotes"],"震荡")
        lab.queue(self.b,self.cfg,t,picks,self.f["signals"],self.f["quotes"])
        self.assertIn("14:00/reclaim",self.b["watch"])
        self.assertFalse(self.b["pending"])
        self.assertTrue(self.eligible())
        self.b["incident"]["results"][0]["entry"]="2025-12-01T09:40:00+08:00"
        self.assertIsNone(cycle.recovery(self.b,self.b["day"])["token"])

    def test_idle_paused_shadow_can_start_new_audited_sample(self):
        self.interrupt()
        self.b.update(nav=49800,cash=49800)
        cycle.update_paths(self.c,self.cfg,self.b,T,[],{},{},'震荡')
        paths=cycle.load(self.c,self.cfg)
        self.assertEqual(paths["recovery"]["cash"],49800)
        paths["recovery"]["pause"]="连续亏损三笔"
        t=T+timedelta(days=1)
        cycle.advance(self.c,self.cfg,self.b,paths,t,{},{},True)
        cycle.update_paths(self.c,self.cfg,self.b,t,[],{},{},'震荡')
        self.assertFalse(cycle.load(self.c,self.cfg)["recovery"]["pause"])
        self.assertTrue(self.b["pause"])
        self.assertEqual(self.b["streak"],3)
