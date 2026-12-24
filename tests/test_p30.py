from contextlib import contextmanager
import json
import sqlite3
import unittest
from datetime import timedelta
from unittest.mock import patch

from backend import intraday, pilot_lab as lab, pilot_book as book
from backend import pilot_evolution as evolution, pilot_volume as volume

if __package__:
    from .test_p29 import CFG, S, K, T, fixture, quote
else:
    from test_p29 import CFG, S, K, T, fixture, quote


def database():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE app_meta(key TEXT PRIMARY KEY,value TEXT)")
    return c


def baseline():
    b,f = fixture()
    b.update(generation=30,profiles=evolution.profiles(database(),CFG,b,b["day"]))
    f["signals"][K].update(sector="ETF",pct=2.,sector_pct=.6,participation=dict(volume=True,days=5,ratio=1.2))
    return b,f


def queue(t,b,f):
    lab.queue(b,CFG,t,[(2,S,"reclaim"),(1,K,"volume")],f["signals"],f["quotes"])


class P30Tests(unittest.TestCase):
    def test_extended_recheck_all_windows_and_stock_separation(self):
        for hour,minute in ((10,0),(10,45),(11,28),(13,5),(14,0),(14,40),(14,54)):
            b,f = baseline()
            t = T.replace(hour=hour,minute=minute)
            queue(t,b,f)
            self.assertEqual(list(b["pending"]),[K])
            later=t+timedelta(seconds=20)
            book.advance(b,later,{K:quote(later)},{},"abc",6,True)
            self.assertEqual(list(b["positions"]),[K])
            self.assertEqual(b["orders"][0]["window"],book.window(t))
        for hour,minute in ((9,33),(11,29),(12,0),(13,4),(14,55),(15,0)):
            b,f = baseline()
            queue(T.replace(hour=hour,minute=minute),b,f)
            self.assertFalse(b["pending"])
        b,f = baseline()
        queue(T,b,f)
        self.assertIn(S,b["pending"])

    def test_boundary_volume_proof_and_limit(self):
        t=T.replace(hour=14,minute=54)
        for updates in [dict(days=4),dict(ratio=None),dict(ratio=1.19)]:
            b,f=baseline()
            f["signals"][K]["participation"].update(updates)
            queue(t,b,f)
            self.assertFalse(b["pending"])
        for updates,delay in [({},60),(dict(arm="early"),15),(dict(evidence="changed"),15),
                              (dict(pool="ashare_core"),15),(dict(volume_days=4),15)]:
            b,f=baseline()
            queue(t,b,f)
            b["pending"][K].update(updates)
            later=t+timedelta(seconds=delay)
            book.advance(b,later,{K:quote(later)},{},"abc",6,True)
            self.assertFalse(b["orders"] or b["pending"])

    def test_volume_differences_never_splice_lunch(self):
        raw=dict(date="20261223",data=[f"{t} 10 {v} {v*1000}" for t,v in
                 [("1129",20),("1130",50),("1300",52),("1301",61),("1303",75),("1459",80)]])
        self.assertEqual(volume.unpack(raw,T.date()),{"11:30":3000,"13:01":900})
        self.assertEqual(volume.unpack(raw,T.date()-timedelta(days=2)),{})
        raw["data"].append("1304 10 60 60000")
        with self.assertRaises(ValueError):
            volume.unpack(raw,T.date())

    def test_previous_observations_not_duplicated(self):
        b,f = baseline()
        c = database()
        days={f"2026-12-{n}":{"09:35":40000} for n in (17,18,21,22,23)}
        c.execute("INSERT INTO app_meta VALUES('p30:vol:1:09:35:2026-12-23',?)",(json.dumps({K:3000}),))
        with patch.object(volume,"history",return_value=days):
            for _ in range(2):
                flags=volume.capture(c,CFG,b,f["signals"],T)
                self.assertEqual(flags[K]["days"],5)
                self.assertAlmostEqual(flags[K]["ratio"],2.)
        self.assertEqual(c.execute("select count(*) from app_meta").fetchone()[0],2)

    def test_stock_challenger_not_inherited_by_etf_and_not_today(self):
        b,_ = baseline()
        c = database()
        scope=evolution.scope(b,"stock")
        for n in range(20):
            d=str((T-timedelta(days=n+2)).date())
            paths={"09:34/base":dict(key=S,signal="a",net=-20.,stress=-40.),
                   "09:34/breakout":dict(key=str(n%4),signal="b",net=70.,stress=35.)}
            evolution.store(c,evolution.prefix(CFG,"stock")+d,dict(scope=scope,paths=paths,settled=b["day"]))
        today=evolution.profiles(c,CFG,b,b["day"])
        self.assertEqual(today["stock"]["days"],0)
        tomorrow=evolution.profiles(c,CFG,b,"2026-12-25")
        self.assertEqual(tomorrow["stock"]["policy"],"breakout")
        self.assertEqual(tomorrow["etf"]["policy"],"base")
        b["rules"]=dict(b["rules"],min_commission=7.)
        self.assertEqual(evolution.profiles(c,CFG,b,"2026-12-25")["stock"]["days"],0)

    def test_extended_stock_observations_cannot_select_opening_policy(self):
        days=[dict(paths={"13:05/base":dict(signal="a",key=S,net=-20.,stress=-40.),
                          "13:05/breakout":dict(signal="b",key=str(n%4),net=70.,stress=35.)})
              for n in range(21)]
        self.assertEqual(evolution.select("stock",days)["policy"],"base")
        self.assertEqual(evolution.select("stock",days,extended_stock=True)["days"],21)

    def test_concentration_and_insufficient_samples_never_promote(self):
        def pair(i):
            return dict(paths={"10:00/base":dict(key=S,signal="a",net=0.,stress=-1.),
                        "10:00/rotation":dict(key=K,signal="b",net=50.,stress=25.)})
        for count in (0,1,19,20,30):
            self.assertEqual(evolution.select("etf",[pair(i) for i in range(count)])["policy"],"base")

    def test_research_survives_fuse_and_requires_future_ask_and_next_day_bid(self):
        c = database()
        b,f = baseline()
        b.update(pause="回撤触线",streak=3)
        picks=[(2,S,"reclaim"),(1,K,"volume")]
        t=T.replace(hour=13,minute=20)
        evolution.update(c,CFG,b,t,picks,f["signals"],{K:quote(t),S:quote(t)})
        queue(t,b,f)
        self.assertFalse(b["pending"] or b["orders"])
        ref=evolution.prefix(CFG,"etf")+b["day"]
        def item():
            return evolution.load(c,ref)["paths"]["13:05/base"]
        self.assertNotIn("entered",item())
        at=t+timedelta(minutes=1)
        evolution.update(c,CFG,b,at,[],{},{K:quote(at)})
        self.assertIn("entered",item())
        tomorrow=at+timedelta(days=1)
        b["proof"]["day"]=b["day"]
        book.roll(b,str(tomorrow.date()))
        evolution.update(c,CFG,b,tomorrow,[],{},{K:quote(at)})
        self.assertNotIn("net",item())
        evolution.update(c,CFG,b,tomorrow,[],{},{K:quote(tomorrow,10.3)})
        self.assertGreater(item()["net"],item()["stress"])
        self.assertEqual(b["cash"],50000)
        self.assertFalse(b["orders"])

    def test_afternoon_scan_monitor_and_restart(self):
        c=database()
        @contextmanager
        def db(write=False):
            with c:
                yield c
        cfg=dict(CFG,enabled=True,mode="auto")
        b,f=baseline()
        c.execute("INSERT INTO app_meta VALUES('p17',?)",(json.dumps(cfg),))
        lab.save(c,cfg,b,0)
        t=T.replace(hour=13,minute=25)
        clock=self.enterContext(patch.object(intraday,"now",return_value=t))
        self.enterContext(patch.object(intraday,"db",db))
        self.enterContext(patch.object(intraday.research_session,"present",return_value=True))
        self.enterContext(patch.object(lab.archive,"account_rules",return_value=b["rules"]))
        self.enterContext(patch.object(lab,"evidence",return_value=b["proof"]))
        self.enterContext(patch.object(lab.feed,"live_quotes",
              side_effect=lambda keys:{k:quote(clock.return_value) for k in keys}))
        days={f"2026-12-{n}":{"13:24":40000} for n in (17,18,21,22,23)}
        self.enterContext(patch.object(volume,"history",return_value=days))
        f["signals"].pop(S)
        f["signals"][K].pop("participation")
        f["signals"][K]["bar"]["end"]="13:24"
        f["stamp"]=t.isoformat()
        f["quotes"]={k:dict(x,quoted_at=t.isoformat()) for k,x in f["quotes"].items()}
        snapshot=dict(frame=f,core_rows={},regime="上行")
        lab.observe(cfg,snapshot)
        lab.observe(cfg,snapshot)
        order=lab.read(c,cfg)["pending"][K]
        self.assertEqual(order["volume_ratio"],2.)
        self.assertEqual(order["volume_days"],5)
        lab.monitor(cfg)
        self.assertFalse(lab.read(c,cfg)["orders"])
        clock.return_value=t+timedelta(seconds=15)
        lab.monitor(cfg)
        ledger=lab.read(c,cfg)
        self.assertEqual(ledger["trades"],1)
        self.assertEqual(ledger["orders"][0]["kind"],"etf")
        self.assertEqual(ledger["orders"][0]["window"],"13:05")
        self.assertEqual(c.execute("SELECT count(*) FROM app_meta WHERE key glob 'p31:receipt:*'").fetchone()[0],1)
        self.assertEqual(c.execute("SELECT value FROM app_meta WHERE key='p17'").fetchone()[0],json.dumps(cfg))

    def test_copy_once_and_persist_only_p30(self):
        c=database()
        old,_=fixture()
        old.update(peak=51000.,streak=2)
        raw=json.dumps(old)
        c.execute("INSERT INTO app_meta VALUES('p29:pilot:1',?)",(raw,))
        b=lab.read(c,CFG)
        self.assertFalse(b["enabled"] or b["pending"])
        self.assertEqual(b["streak"],2)
        b.update(generation=30,enabled=True)
        lab.save(c,CFG,b,0)
        self.assertEqual(lab.read(c,CFG)["peak"],51000.)
        self.assertEqual(c.execute("SELECT value FROM app_meta WHERE key='p29:pilot:1'").fetchone()[0],raw)
