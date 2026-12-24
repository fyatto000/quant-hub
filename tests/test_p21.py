"""Calendar and operations tests. Never call exchanges, simulate orders or touch live state."""
import calendar
from contextlib import closing
from datetime import date, datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from backend import trading_calendar as tc, exchange_calendar as ex, system_ops as ops
from backend import forward_versions as versions, operations, intraday_market, board_service

LINK = "https://www.sse.com.cn/disclosure/announcement/general/c/c_20251222_10802507.shtml"
TITLE = "关于上海证券交易所2026年部分节假日休市安排的通知"
INDEX = '<a href="'+LINK+'">'+TITLE+'</a>'
SPANS = [[101,103,"元旦"],[215,223,"春节"],[404,406,"清明节"],[501,505,"劳动节"],
         [619,621,"端午节"],[925,927,"中秋节"],[1001,1007,"国庆节"]]
DAYS = ex._open_days(2026,SPANS)


def notice():
    return "<title>"+TITLE+"</title>"+"".join(
        f"<p>（{n}）{label}：{a//100}月{a%100}日（星期一）至{b//100}月{b%100}日休市。</p>"
        for n,(a,b,label) in zip("一二三四五六七",SPANS))


def fetch(url):
    if url == ex.INDEX:
        return INDEX
    if url == LINK:
        return notice()
    month = int(url[-2:])
    rows = []
    for d in range(1,calendar.monthrange(2026,month)[1]+1):
        day = date(2026,month,d)
        rows.append(dict(jyrq=str(day),jybz="1" if day in DAYS else "0"))
    return json.dumps(dict(data=rows))


class Exchange(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.multiple(ops,DATA_DIR=root,DB_PATH=root/"test.db",init_db=lambda:None))
        with closing(ops._connect()) as c:
            c.execute("CREATE TABLE app_meta(key TEXT PRIMARY KEY,value TEXT)")
        self.enterContext(patch.dict(tc.CLOSURES,{}))
        self.enterContext(patch.multiple(ex,_LAST={},_YEARS={}))
        self.present = self.enterContext(patch.object(ex.research_session,"present",return_value=True))
        clock = self.enterContext(patch.object(ex,"datetime",wraps=datetime))
        clock.now.return_value = datetime(2026,12,18,16,tzinfo=tc.CST)
        self.fetch = self.enterContext(patch.object(ex,"_get",side_effect=fetch))

    def test_full_year_live_activation_restore_and_idempotence(self):
        del tc.CLOSURES[2026]
        tc.CLOSURES.pop(2027, None)
        self.assertFalse(tc.verified_session(date(2026,12,18)))
        ex.refresh()
        self.assertEqual(ex.status()["years"][0]["sessions"],242)
        self.assertTrue(tc.verified_session(date(2026,12,18)))
        self.assertFalse(tc.verified_session(date(2026,2,19)))
        self.assertFalse(ex.status()["future_ready"])
        calls = self.fetch.call_count
        ex.refresh()
        self.assertEqual(self.fetch.call_count,calls)
        del tc.CLOSURES[2026]
        ops._write_meta_json(ex.KEY+"version:zzz",dict(year=2026,spans=[]))
        ex.restore()
        self.assertTrue(tc.verified_session(date(2026,12,18)))

    def test_offline_or_disagreement_does_not_replace_good_cache(self):
        ex.refresh()
        good = ex.status()["verified"]
        original = tc.CLOSURES[2026]
        for fail in (TimeoutError(),ValueError("两所不一致")):
            ex._LAST["retry"]=""
            self.fetch.side_effect=fail
            ex.refresh()
            self.assertFalse(ex.status()["ok"])
            self.assertEqual(good,ex.status()["verified"])
            self.assertEqual(tc.CLOSURES[2026],original)

    def test_refuse_incomplete_or_wrong_month(self):
        for rows in [[],[dict(jyrq="2026-02-01",jybz="0")]*28,[dict(jyrq="2026-01-01",jybz="1")]]:
            self.fetch.side_effect=None
            self.fetch.return_value=json.dumps(dict(data=rows))
            with self.assertRaises(ValueError):
                ex._month("2026-02")

    def test_cross_check_single_wrong_day_and_partial_announcement(self):
        self.fetch.side_effect=lambda url: fetch(url).replace('"2026-12-18", "jybz": "1"','"2026-12-18", "jybz": "0"')
        with self.assertRaisesRegex(ValueError,"2026-12-18"):
            ex.collect(2026,LINK,[])
        with self.assertRaises(ValueError):
            ex._parse(notice().replace("国庆节",""),2026)
        with self.assertRaises(ValueError):
            ex._index(INDEX.replace("www.sse.com.cn","other.example"))
        with self.assertRaises(ValueError):
            ex._index(INDEX.replace("上海证券交易所","沪港通"))

    def test_closed_workbench_never_checks(self):
        self.present.return_value=False
        ex.refresh()
        self.fetch.assert_not_called()

    def test_unverified_future_blocks_locks_and_auto_trading(self):
        tc.CLOSURES.pop(2027,None)
        self.assertFalse(tc.verified_session(date(2027,1,4)))
        self.assertFalse(tc.matches_target("2026-12-31",1,"2027-01-01"))
        with self.assertRaisesRegex(ValueError,"日历"):
            tc.future_sessions("2026-12-31",1,verified=True)
        tc.CLOSURES[2027]=[(101,103)]
        self.assertTrue(tc.matches_target("2026-12-31",1,"2027-01-04"))
        self.assertEqual(intraday_market.phase(datetime(2027,1,4,10,tzinfo=tc.CST)),"live")

    def test_builtin_2027_official_sse_calendar(self):
        self.assertIn(2027, tc.CLOSURES)
        self.assertFalse(tc.verified_session(date(2027, 1, 1)))
        self.assertTrue(tc.verified_session(date(2027, 1, 4)))
        self.assertFalse(tc.verified_session(date(2027, 2, 5)))
        self.assertFalse(tc.verified_session(date(2027, 2, 12)))
        self.assertTrue(tc.verified_session(date(2027, 2, 15)))
        self.assertFalse(tc.verified_session(date(2027, 10, 7)))
        self.assertTrue(tc.verified_session(date(2027, 10, 8)))
        open_2027 = ex._open_days(2027, [[a, b, ""] for a, b in tc.CLOSURES[2027]])
        self.assertEqual(len(open_2027), 243)
        # Cross-year 5-day forecast from 2026-12-25 must succeed cleanly
        fut = tc.future_sessions("2026-12-25", 5, verified=True)
        self.assertEqual(str(fut[-1].date()), "2027-01-04")


class Diagnostics(TestCase):
    def test_probability_score(self):
        rows=[dict(source_engine="X",horizon_days=1,up_probability=p,actual_return_pct=r,hit=1)
              for p,r in [(.8,2),(.2,-3),(None,1)]]
        result = operations.calibration(rows)[0]
        self.assertEqual((result["n"],result["brier"],result["gap"]),(2,.04,20.))

    def test_recovery_preserves_lifetime_drawdown(self):
        win = dict(invested=True,reference=.001,candidate=.02,stress=.01)
        state = dict(rounds=[win]*12,changes=[],selected="reference",worst=-.22)
        for i in range(125):
            versions.mark(state,str(i),.78 if i==0 else 1.)
        versions.decide(state,"day")
        self.assertEqual(state["selected"],"candidate")
        self.assertEqual(state["worst"],-.22)
        state["rounds"].append(win)
        versions.mark(state,"d2",.8)
        versions.decide(state,"d2")
        self.assertEqual(state["selected"],"reference")
        versions.decide(state,"d2")
        self.assertEqual(len(state["changes"]),2)

    def test_depth_limits(self):
        at=datetime(2026,12,18,10,tzinfo=tc.CST)
        q=dict(bid=10.,ask=10.01,price=10.,ask_qty=board_service._lots("1"),volume=500,quoted_at=at.isoformat())
        order=dict(side="buy",ref_price=10.,qty=200)
        with self.assertRaisesRegex(ValueError,"数量不足"):
            intraday_market.executable(q,order,at)
        order["qty"]=100
        self.assertEqual(intraday_market.executable(q,order,at),10.01)
        with self.assertRaisesRegex(ValueError,"倒挂"):
            intraday_market.executable(dict(q,bid=10.02),order,at)

    def test_daily_calendar_unblocks_only_pending_same_day_jobs(self):
        from backend.pipeline_audit import due
        now = datetime(2026,12,18,16,tzinfo=tc.CST)
        progress = dict(day=str(now.date()),calendar_years=sorted(tc.CLOSURES),
                        steps={"kronos":dict(error="交易日历待核实")})
        cfg = dict(run_time="15:15",scheduled_progress=progress)
        self.assertFalse(due(cfg,now))
        with patch.dict(tc.CLOSURES,{2099:[]}):
            self.assertTrue(due(cfg,now))
            progress["steps"]["kronos"]["exhausted"]=True
            self.assertFalse(due(cfg,now))

    def test_gpu_failure_backs_off_before_lock(self):
        from backend.kronos_service import kronos_service as ks
        from backend.kronos_worker import InferenceOOM
        with patch.object(ks,"forecast_multi_horizon",side_effect=[InferenceOOM(),{}]) as predict, \
             patch.object(ks,"release_idle",return_value=True), \
             patch.object(ex.research_session,"present",return_value=True):
            ks.resilient_forecast("test",horizons=[1,2],sample_count=12,force_refresh=True)
            self.assertEqual([c.kwargs["sample_count"] for c in predict.call_args_list],[12,6])
