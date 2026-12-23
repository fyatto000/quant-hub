import json
import sqlite3
import unittest
from datetime import timedelta

from backend import pilot_lab as lab, pilot_book as book, minute_feed
if __package__:
    from .test_pilot import T, K, state, frame, quote
else:
    from test_pilot import T, K, state, frame, quote

S = "XSHE:000001"
STOCKS = [S,"XSHG:600030","XSHG:600031","XSHE:002475","XSHG:600036"]
CFG = dict(account_id=1,limit=6,revision="abc",pool_id="mixed_all")


def stock_quote(at,price=20.):
    return dict(quote(at,price),name="示例银行",opening=19.64,previous=19.6,bid=price,ask=price+.01,
                limit_up=21.56,limit_down=17.64)


def fixture():
    b,f = state(),frame()
    b["pending"].clear()
    b["proof"].update(stocks=STOCKS,stock_arms=["reclaim"])
    f["quotes"].update({k:stock_quote(T,20. if k==S else 19.8) for k in STOCKS})
    bar = dict(end="09:35",close=20.,vwap=19.96,volume=80000,lift=True,high=20.,reclaim=True,weak=False)
    row = ["示例银行","09:35",None,None,None,20,500000,None,2.04,"","银行",.8,.75]
    x = minute_feed.signal(S,row,bar,f["quotes"][S],"上行",T)
    f["signals"][S] = dict(x,atr=.019,gap=-.01)
    return b,f


def entered():
    b,f = fixture()
    f["pool"]="ashare_core"
    lab.queue(b,CFG,T,lab.choose(b,f,T),f["signals"],f["quotes"])
    t = T+timedelta(seconds=15)
    book.advance(b,t,{S:stock_quote(t)},{}, "abc",6,True)
    return b


class MixedTests(unittest.TestCase):
    def test_mixed_pool_and_restrictions(self):
        b,f = fixture()
        self.assertEqual({k for _,k,_ in lab.choose(b,f,T)},{K,S})
        for pool,key in [("ashare_core",S),("etf_core",K)]:
            self.assertEqual([k for _,k,_ in lab.choose(b,dict(f,pool=pool),T)],[key])
        for extra in (dict(gap=-.06),dict(atr=None),dict(sector=""),dict(breadth=.4)):
            g = dict(f,signals={S:dict(f["signals"][S],**extra)})
            self.assertFalse(lab.choose(b,g,T))
        f["quotes"].pop(STOCKS[-1])
        f["quotes"].pop(STOCKS[-2])
        self.assertNotIn(S,[k for _,k,_ in lab.choose(b,f,T)])

    def test_relative_volume_never_uses_today_or_labels_cold_start(self):
        b,f=fixture()
        slot=S+"/09:35"
        b["volumes"]={f"2026-12-{d}":{slot:80000} for d in (17,18,21,22,24)}
        self.assertIsNone(lab.participation(b,S,f["signals"][S]["bar"])["ratio"])
        b["volumes"]["2026-12-23"]={slot:80000}
        lab.queue(b,CFG,T,[(1,S,"reclaim")],f["signals"],f["quotes"])
        self.assertFalse(b["pending"] or b["touched"])
        f["signals"][S]["bar"]["volume"]=96000
        lab.queue(b,CFG,T,[(1,S,"reclaim")],f["signals"],f["quotes"])
        self.assertAlmostEqual(b["pending"][S]["volume_ratio"],1.2)

    def test_stock_t1_duty_exit_and_attribution(self):
        b = entered()
        p = b["positions"][S]
        self.assertEqual(p["qty"]%100,0)
        self.assertEqual(p["kind"],"stock")
        self.assertLessEqual(p["cost"]-p["qty"]*17.64,1000)
        def advance(t):
            book.advance(b,t,{S:stock_quote(t,18.8)},{},"abc",6,False)
        advance(T+timedelta(minutes=1))
        self.assertTrue(p["stop"])
        advance(T+timedelta(minutes=2))
        self.assertEqual(b["trades"],1)
        advance(T+timedelta(days=1))
        self.assertFalse(b["positions"])
        self.assertGreater(b["orders"][-1]["tax"],0.)
        self.assertEqual(b["realized"]["stock"],round(b["nav"]-b["initial"],2))
        self.assertLess(b["orders"][-1]["trough_pct"],0.)
        self.assertEqual(b["streak"],1)

    def test_consecutive_exit_only_once_per_closed_minute(self):
        b = entered()
        for i in (0,0,1,2):
            t = T+timedelta(days=1,minutes=i)
            bar = dict(close=19.9,vwap=19.96,weak=True,end=(t-timedelta(minutes=1)).strftime("%H:%M"))
            book.advance(b,t,{S:stock_quote(t,19.9)},{S:bar},"abc",6,True)
            self.assertEqual(bool(b["positions"][S]["stop"]),i==2)
        self.assertEqual(b["positions"][S]["stop"]["why"],"连续三分钟走弱")

    def test_no_trial_on_unapproved_arm_or_wrong_seal(self):
        for change in [dict(evidence="other"),dict(arm="leader"),dict(sector=""),dict(vwap=20.6)]:
            b,f = fixture()
            lab.queue(b,CFG,T,[(1,S,"reclaim")],f["signals"],f["quotes"])
            b["pending"][S].update(change)
            t = T+timedelta(seconds=15)
            book.advance(b,t,{S:stock_quote(t)},{}, "abc",6,True)
            self.assertFalse(b["orders"])

    def test_spread_and_board_lots(self):
        b,f = fixture()
        q = f["quotes"][S]
        self.assertFalse(book.size(b,dict(key=S,capacity=5000),dict(q,bid=9.90)))
        self.assertFalse(book.size(b,dict(key=S,capacity=5000,excess_bps=10),q))
        self.assertFalse(book.size(b,dict(key="XSHG:688041",capacity=199),q))
        self.assertEqual(book.sell_size("XSHG:688041",399,199,False),0)
        self.assertEqual(book.sell_size("XSHG:688041",399,201,False),201)
        self.assertEqual(book.sell_size("XSHG:688041",198,198,False),198)
        self.assertFalse(book.asset("XSHG:000001"))
        self.assertFalse(book.asset("board:CPO"))

    def test_watch_never_places_orders_and_no_fill_assumed(self):
        b,f = fixture()
        t = T.replace(hour=14,minute=20)
        lab.queue(b,CFG,t,[(1,S,"reclaim")],f["signals"],f["quotes"])
        self.assertFalse(b["pending"])
        self.assertTrue(b["watch"])
        c = sqlite3.connect(":memory:")
        c.execute("CREATE TABLE app_meta(key TEXT PRIMARY KEY,value TEXT)")
        c.execute("INSERT INTO app_meta VALUES('p29:watch:1:2026-12-24',?)",(json.dumps(b["watch"]),))
        tomorrow = t+timedelta(days=1)
        lab.follow_up(c,CFG,tomorrow,str(t.date()),{S:stock_quote(tomorrow,20.2)})
        x = json.loads(c.execute("SELECT value FROM app_meta").fetchone()[0])
        self.assertEqual(x["14:00/reclaim"]["gross_pct"],1.)
        self.assertFalse(b["orders"])
        self.assertFalse(book.window(T.replace(hour=12)))
        self.assertFalse(book.window(T.replace(hour=14,minute=55)))

    def test_legacy_ledger_remains_exact_including_fuses(self):
        c = sqlite3.connect(":memory:")
        c.execute("CREATE TABLE app_meta(key TEXT PRIMARY KEY,value TEXT)")
        raw = json.dumps(dict(state(),cash=43000.,streak=2,peak=50800.))
        c.execute("INSERT INTO app_meta VALUES('p28:pilot:1',?)",(raw,))
        b = lab.read(c,CFG)
        self.assertFalse(b["pending"] or b["enabled"])
        lab.save(c,CFG,b,0)
        self.assertEqual(c.execute("SELECT value FROM app_meta WHERE key='p28:pilot:1'").fetchone()[0],raw)
        self.assertEqual(lab.read(c,CFG)["streak"],2)
        self.assertEqual(lab.read(c,CFG)["cash"],43000.)
        self.assertEqual(lab.read(c,CFG)["peak"],50800.)
