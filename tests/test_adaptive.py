"""P20 research is isolated from both the live application and simulated orders."""
from contextlib import closing
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import asyncio
import json
import sqlite3

import numpy as np
import pandas as pd

from backend import adaptive_lab as a, adaptive_signals as signals, rd_agent_service as rd
from backend import fundamentals_store as funds, system_ops as ops
from backend.trading_calendar import CST

DAY = "2026-12-18"


class Routing(TestCase):
    def test_sleep_recovery_and_missing(self):
        series = np.zeros((120, 3)) + .1
        series[-40:,0] = -.04
        series[-20:,1] = -.05
        states = np.array(["stress"]*120)
        w, status = signals.route(series, states, "stress")
        self.assertEqual(status,["休眠","降权","参与"])
        self.assertEqual(w[0],0.)
        self.assertLess(w[1],w[2])
        self.assertAlmostEqual(w.sum(),1.)
        series[-80:-40,0] = -.04
        series[-40:,0] = .2
        self.assertEqual(signals.route(series,states,"stress")[1][0],"参与")
        series[:,:] = np.nan
        self.assertEqual(signals.route(series,states,"stress")[0].sum(),0.)

    def test_each_horizon_purges_immature_labels(self):
        dates = pd.bdate_range(end=DAY,periods=150)
        price = pd.DataFrame(np.random.default_rng(1).uniform(1.,10.,(150,10)),index=dates)
        scores = {k:price for k in signals.EXPERTS}
        info, _ = signals._votes(dict(dates=dates,open=price,next_open=price.shift(-1)),
                                 scores,np.array(["stress"]*150))
        for h in signals.HORIZONS:
            self.assertEqual(info[str(h)]["last_label"],str(dates[-h-2].date()))

    def test_focus_is_constrained_by_actual_mistakes(self):
        for attribution, family in [({"worst_losses":[1]},"pressure"),({"stress_dates":[1,2]},"tail"),
                                    (dict(sold_early_rate_pct=55, verified_exits_count=3),"body")]:
            target, _ = rd.research_focus(attribution)
            self.assertEqual(target,family)
            pick = asyncio.run(rd._daily_proposal([],"","","",target))
            self.assertTrue(pick["name"].startswith("local_"+family+"_"))
        self.assertFalse(rd.research_focus(dict(sold_early_rate_pct=100, verified_exits_count=1))[0])

    def test_observations_never_backfill_or_extend_risk_flags(self):
        dates = pd.DatetimeIndex(["2026-10-01","2026-10-02","2026-10-08","2026-11-15"])
        def row(i,name,source="test"):
            return dict(symbol="ABC",industry=name,source=source,is_etf=False,is_index=False,
                        updated_ts=datetime.fromisoformat(str(dates[i].date())+"T14:00:00+08:00").timestamp())
        df = pd.DataFrame([row(1,"银行"),row(2,"其他"),row(2,"未来","stub")])
        with patch.object(funds,"_read_raw_fundamentals",return_value=df):
            result = funds.observed_industries(["ABC"],dates,asof=datetime(2026,12,18,tzinfo=CST))
        self.assertEqual(result,{dates[1]:{"ABC":"银行"},dates[2]:{"ABC":"银行"}})


class ForwardTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.multiple(ops,DATA_DIR=root,DB_PATH=root/"test.db"))
        with closing(ops._connect()) as c:
            c.execute("CREATE TABLE app_meta(key TEXT PRIMARY KEY, value TEXT)")
        self.clock = self.enterContext(patch.object(a,"datetime",wraps=datetime))
        self.online = self.enterContext(patch.object(a.research_session,"present",return_value=True))
        self.enterContext(patch.object(a.shadow,"list_factors",return_value=[dict(id=1,name="test",code="fixed")]))
        self.enterContext(patch.object(a,"_industry",return_value=dict(mapped=1)))
        self.feed = self.enterContext(patch.object(a,"_load",side_effect=self.frames))
        self.gen = self.enterContext(patch.object(signals,"generate",side_effect=self.generate))

    def frames(self,day,spec):
        dates = pd.bdate_range(start="2026-12-17",end=day)
        return {pool:{pool:pd.DataFrame(dict(date=dates,open=10.,close=10.,volume=10.))} for pool in a.POOLS}

    def generate(self,frames,factors,day,etf):
        def snap():
            return dict(day=day,picks=[dict(symbol=next(iter(frames)),cost=.002,limit=1.1)],
                        risk=dict(cap=.6,reason="test",recovered=True))
        return snap(),snap(),dict(reason="test")

    def record(self,day):
        self.clock.now.return_value = datetime.fromisoformat(day+"T15:15:00+08:00")
        return a.run(day)

    def test_frozen_no_replay_then_forward_only_settlement(self):
        first = self.record(DAY)
        self.assertEqual(first["samples"],0)
        self.assertEqual(self.record(DAY),first)
        self.feed.assert_called_once()
        self.assertEqual(self.gen.call_count,2)
        self.enterContext(patch.object(a,"CLOSURES",{2026:[]}))
        later = self.record("2026-12-25")
        self.assertEqual(later["samples"],0)
        self.assertEqual(later["pools"]["etf_core"]["signal"],DAY)
        settled = self.record("2026-12-28")
        self.assertEqual(settled["samples"],1)
        self.assertLess(settled["returns"]["candidate"],0)
        # The next cycle spans a new calendar year. No unverified January dates.
        self.assertEqual(self.gen.call_count,2)
        self.assertIn("交易日历",settled["action"])
        self.assertEqual(settled["managed"],settled["returns"]["reference"])
        with self.assertRaisesRegex(ValueError,"倒序"):
            self.record(DAY)
        with closing(ops._connect()) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM app_meta").fetchone()[0],3)
            doc = json.loads(c.execute("SELECT value FROM app_meta WHERE key=?",(a.PREFIX+DAY,)).fetchone()[0])
            self.assertEqual(doc["summary"],first)

    def test_freezes_next_cycle_only_on_the_observation_day(self):
        self.enterContext(patch.object(a,"CLOSURES",{2026:[]}))
        self.record(DAY)
        # Explicitly verify the additional year in this fixture only.
        with patch.dict(a.CLOSURES,{2027:[]}):
            later = self.record("2026-12-29")
        self.assertEqual(later["samples"],1)
        self.assertEqual(later["pools"]["etf_core"]["signal"],"2026-12-29")
        self.assertEqual(self.gen.call_count,4)

    def test_offline_and_commit_race(self):
        self.online.return_value=False
        with self.assertRaises(ValueError):
            self.record(DAY)
        self.feed.assert_not_called()
        self.online.side_effect=[True,True,True,True,False]
        with self.assertRaises(ValueError):
            self.record(DAY)
        with closing(ops._connect()) as c:
            self.assertIsNone(c.execute("SELECT * FROM app_meta").fetchone())

    def test_historical_gap_stops_the_pair(self):
        self.record(DAY)
        def gap(day,spec):
            frames = self.frames(day,spec)
            del_frame = frames["etf_core"]["etf_core"]
            del_frame.drop(del_frame.index[-2],inplace=True)
            return frames
        self.feed.side_effect=gap
        with self.assertRaisesRegex(ValueError,"行情或日历"):
            self.record("2026-12-23")

    def test_research_promotion_and_rollback(self):
        state = a._new(DAY,{},[])
        win = dict(candidate=.01,reference=0,stress=.005,invested=True)
        state["rounds"]=[win]*11
        a._decision(state,DAY)
        self.assertEqual(state["selected"],"reference")
        state["rounds"].append(win)
        a._decision(state,DAY)
        self.assertEqual(state["selected"],"candidate")
        state["rounds"].extend([dict(win,candidate=-.02)]*3)
        a._decision(state,DAY)
        self.assertEqual(state["selected"],"reference")
        self.assertEqual(len(state["changes"]),2)
