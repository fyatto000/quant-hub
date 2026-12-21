"""P22 tests. No networking, order routes, or writes to user data."""
from contextlib import closing
from datetime import datetime
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from backend import profit_lab as lab, profit_report, profit_signals as sig, profit_universe as pools
from backend import shadow_lab as shadow, system_ops as ops
from backend.trading_calendar import CST

DAY = "2026-12-01"
KEY = "XSHE:000001"


def data():
    dates = pd.bdate_range(end="2026-12-10",periods=98)
    rng = np.random.default_rng(422)
    frames = {}
    for i in range(1,7):
        price = 10*np.exp(np.cumsum(rng.normal(0,.01,len(dates))))
        frames[f"XSHE:{i:06}"] = pd.DataFrame(dict(date=dates,open=price,close=price,volume=5000))
    return sig.bt._build_panel(frames,{},5)


class ProfitTests(unittest.TestCase):
    def test_no_future_ranks_and_asset_models_differ(self):
        panel = data()
        def evaluate(etf):
            return sig.scores(panel,etf,panel["close"],sig.ensemble_lab._states(panel),{})
        fund = evaluate(True)
        equity = evaluate(False)
        self.assertFalse(fund.equals(equity))
        panel["close"].iloc[-1,0] *= 3.
        pd.testing.assert_frame_equal(fund.iloc[:-1],evaluate(True).iloc[:-1])
        pd.testing.assert_frame_equal(equity.iloc[:-1],evaluate(False).iloc[:-1])

    def test_slots_never_redistributed(self):
        panel = data()
        rank = panel["close"].copy()
        rank.iloc[-1] = [6,5,4,3,2,1]
        picks = sig.basket(panel,rank,dict.fromkeys(panel["symbols"],"A"),etf=False,
                           candidate=True, blocked={KEY},risk_budget=.005)
        self.assertEqual(picks[0]["fraction"],0)
        self.assertLessEqual(picks[2]["fraction"],.125)
        self.assertLessEqual(sum(p["fraction"] for p in picks),.5)
        with patch.object(pools,"etf_overlap",return_value={}):
            lab._overlap(picks,DAY,pd.DataFrame(),panel)
        self.assertLessEqual(picks[1]["fraction"],.125)

    def test_independent_selection_and_rollback(self):
        def winning():
            state = lab._new()
            state["rounds"] = [dict(reference=.01,candidate=.02,stress=.015,invested=True)]*12
            return state
        ok = dict(grade="B",passed=True,dsr_ok=True,periods=18,hold=2.,starts={"positive":3})
        for defect in [dict(grade="C"),dict(passed=False),dict(hold=-1),dict(dsr_ok=False),
                       dict(starts={"positive":2}),dict(periods=9)]:
            state = winning()
            self.assertFalse(lab._selection(state,{**ok,**defect},DAY))
            self.assertEqual(state["selected"],"reference")
        state = winning()
        state["rounds"].pop()
        lab._selection(state,ok,DAY)
        self.assertEqual(state["selected"],"reference")
        state["rounds"].append(state["rounds"][0])
        lab._selection(state,ok,DAY)
        self.assertEqual(state["selected"],"candidate")
        state["window120"] = -.12
        lab._selection(state,ok,DAY)
        self.assertEqual(state["selected"],"reference")

    def test_close_exit_never_same_day_and_limit_down_defers(self):
        panel = data()
        frame = panel["frames"][KEY]
        frame.loc[:,["open","close"]] = 10.
        frame.loc[frame.date=="2026-12-02","close"] = 9.4
        frame.loc[frame.date=="2026-12-03","open"] = 8.4
        state = lab._new()
        state["asof"] = DAY
        state["initial"] = dict(reference=1.,candidate=1.,stress=1.)
        for b in state["books"].values():
            shadow._freeze(b,dict(day=DAY,risk=dict(cap=.5,recovered=False,reason="test"),
                picks=[dict(symbol=KEY,cost=.003,limit=1.095,fraction=.25)]))
        for day in ("2026-12-02","2026-12-03","2026-12-04","2026-12-09"):
            lab._advance(state,panel,panel["close"],day)
            state["asof"] = day
            cycle = state["books"]["candidate"]["cycle"]
            if day<"2026-12-04":
                self.assertIn(KEY,cycle["plans"]["guard"]["positions"])
                self.assertIn(KEY,cycle["exit_next"])
            elif day=="2026-12-04":
                self.assertFalse(cycle["plans"]["guard"]["positions"])
                self.assertIn(KEY,state["books"]["reference"]["cycle"]["plans"]["guard"]["positions"])
        self.assertEqual(state["decisions"][0]["executed"],"2026-12-04")
        self.assertEqual(len(state["rounds"]),1)
        self.assertAlmostEqual(state["managed"],lab._nav(state,"reference"))
        self.assertLess(state["rounds"][0]["stress"],state["rounds"][0]["candidate"])

    def test_disclosures_do_not_travel_backwards(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (folder/"etf_disclosures.csv").write_text("published,etf,stock,weight_pct\n"
            "2026-11-29,510300,XSHE:000001,12\n2026-12-03,510300,XSHE:000001,25\n",encoding="utf8")
        with patch.object(pools,"DATA_DIR",folder):
            self.assertEqual(pools.etf_overlap(DAY,{KEY}),{"XSHG:510300":12})
            self.assertFalse(pools.etf_overlap("2026-11-29",{KEY}))

    def test_directory_filters_and_disabled_sources(self):
        row = dict(f2=5,f6=8e7,f12="000001",f14="银行",f26=20250101,
                   f124=datetime(2026,12,1,15,tzinfo=CST).timestamp())
        self.assertEqual(pools._screen([row],DAY,False),[KEY])
        for bad in [dict(f14="ST测试"),dict(f6=0),dict(f26=20261130),dict(f124=1)]:
            self.assertFalse(pools._screen([{**row,**bad}],DAY,False))
        with patch.object(pools.provider_registry,"available_ohlcv",return_value=False), \
             patch.object(pools.universe,"get_pool_symbols",return_value=[]), \
             patch.object(pools.board_service,"_catalog",return_value={}), \
             patch.object(pools,"_directory") as net:
            result = pools.discover(DAY,{},{"ashare_core":[KEY],"etf_core":[]})
            self.assertEqual(result["summary"]["ashare_core"]["screened"],0)
            net.assert_not_called()

    def test_account_filter_and_cashflow_reconciliation(self):
        c = self.enterContext(closing(sqlite3.connect(":memory:")))
        c.row_factory = sqlite3.Row
        c.executescript("""
            CREATE TABLE app_meta(key,value);
            INSERT INTO app_meta VALUES ('p17','{"account_id":1,"pool_id":"mixed_all"}');
            CREATE TABLE paper_orders(account_id,canonical_key,name,net_amount,side,qty,risk_status);
            INSERT INTO paper_orders VALUES(1,'a','A',-101,'buy',10,'passed'),(1,'a','A',39,'sell',5,'passed'),
            (2,'a','A',-500,'buy',1,'passed'),(1,'b','B',-60,'buy',10,'rejected');
            CREATE TABLE paper_positions(account_id,canonical_key,total_qty,last_price,stop_loss_price,updated_at);
            INSERT INTO paper_positions VALUES(1,'a',5,10,7,'date');
        """)
        self.assertEqual(profit_report.attribution(c)["total"],-12)
        c.execute("UPDATE paper_positions SET total_qty=4")
        self.assertIn("issue",profit_report.attribution(c))

    def test_daily_idempotence_atomicity_and_frozen_protocol(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(ops,DB_PATH=folder/"test.db",DATA_DIR=folder))
        with closing(ops._connect()) as c:
            c.execute("CREATE TABLE app_meta(key TEXT PRIMARY KEY,value TEXT)")
        self.enterContext(patch.object(lab.lab,"_check"))
        self.enterContext(patch.object(lab.research_session,"check_memory"))
        self.enterContext(patch.object(lab,"_fundamentals",side_effect=lambda x,d:(dict.fromkeys(x,"A"),set())))
        library = [dict(id=1,code="one",name="test",status="active")]
        self.enterContext(patch.object(shadow,"list_factors",return_value=library))
        self.enterContext(patch.object(lab.lab,"_load",side_effect=lambda d,s:{k:dict.fromkeys(x) for k,x in s.items()}))
        self.enterContext(patch.object(pools,"discover",return_value=dict(summary={})))
        self.enterContext(patch.object(pools,"etf_overlap",return_value={}))
        def analyse(*args):
            p = data()
            scores = dict.fromkeys(lab.MODELS,p["close"])
            grade = dict(grade="C",passed=False)
            return p,scores,{},dict(ratings=dict(candidate=grade),signal=dict(cap=.2,reason="test"),input_hash="h")
        with patch.object(sig,"analyse",side_effect=[analyse(),ValueError("incomplete")]):
            with self.assertRaises(ValueError):
                lab.run(DAY)
        with closing(ops._connect()) as c:
            self.assertEqual(lab._previous(c),{})
        with patch.object(sig,"analyse",side_effect=analyse) as fn:
            first = lab.run(DAY)
            self.assertEqual(first,lab.run(DAY))
            self.assertEqual(fn.call_count,2)
            library[0]["code"]="two"
            second = lab.run("2026-12-02")
            self.assertTrue(second["reset"])
            self.assertNotEqual(first["version"],second["version"])
            self.assertTrue(second["research_only"])
        with closing(ops._connect()) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM app_meta").fetchone()[0],2)
