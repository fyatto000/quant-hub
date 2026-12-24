from contextlib import nullcontext
from datetime import datetime
import hashlib
import json
import sqlite3
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from backend import minute_transport as mt, minute_recovery as recovery, intraday
from backend import sina_history_worker as worker

AT = datetime.fromisoformat("2026-12-24T14:56:07+08:00")
ETF = "XSHG:510500"


def rows():
    return [dict(day=f"2026-12-24 {i//60:02}:{i%60:02}:00",open="6",low="5.99",high="6.01",
                 close="6",volume="144",amount="864") for i in (*range(571,691),*range(781,897))]


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(mt.research_session,"present",return_value=True))
        self.enterContext(patch.object(mt.provider_registry,"enabled_ohlcv",return_value=True))

    def test_sina_lunch_break_exact_shares_and_no_future_bar(self):
        data = rows()
        data[-1]["close"] = 1000
        bar = mt.sina_bar(data,AT)
        self.assertEqual((bar["end"],bar["volume"],bar["vwap"],bar["high"]),("14:55",144,6,6))
        self.assertIsNone(mt.sina_bar(data,AT.replace(hour=13,minute=4)))
        self.assertEqual(mt.sina_bar(data,AT.replace(hour=13,minute=5))["end"],"13:04")
        for invalid in [data[1:], data[:-2], data[:3]+data[4:], data[:3]+data[2:]]:
            self.assertIsNone(mt.sina_bar(invalid,AT))
        for x in [dict(volume=0,amount=0),dict(volume=1),dict(amount="nan"),
                  dict(day="2026-12-23 14:55:00"),dict(volume=-100),dict(close=10)]:
            self.assertIsNone(mt.sina_bar(data[:-2]+[dict(data[-2],**x)],AT))

    def test_501_has_independent_etf_fallback_with_ths_unavailable(self):
        keys=[f"XSHG:51{i:04d}" for i in range(15)]
        with patch.object(mt,"_primary",return_value=(None,"HTTP 501")), \
                patch.object(mt,"_sina_rows",return_value=rows()),patch.object(mt,"_ths") as ths:
            bars,audit=mt.confirmations(keys,AT)
        self.assertEqual(len(bars),15)
        self.assertEqual(set(audit["providers"].values()),{"新浪"})
        ths.assert_not_called()

    def test_respects_disabled_sina_and_rate_limit_no_retry_on_day_route(self):
        mt.provider_registry.enabled_ohlcv.side_effect=lambda k:k!="sina"
        with patch.object(mt,"_primary",return_value=(None,"HTTP 429")), \
                patch.object(mt,"_sina_rows") as sina,patch.object(mt,"_ths",side_effect=ValueError), \
                patch.object(mt,"_day_rows") as day:
            bars,audit=mt.confirmations([ETF],AT)
        self.assertFalse(bars)
        self.assertIn(ETF,audit["failures"])
        day.assert_not_called()
        sina.assert_not_called()

    def test_day_requires_exactly_one_matching_date_and_symbol(self):
        data={"date":"20261224","data":[]}
        for candidates in [[data,data],[dict(data,date="20261223")],[data]]:
            payload={"data":{"sh510500":{"data":candidates}}}
            reply=SimpleNamespace(raise_for_status=lambda:None,json=lambda:payload)
            client=SimpleNamespace(get=lambda *a,**k:reply)
            if candidates==[data]:
                self.assertEqual(mt._day_rows(client,"sh510500","20261224"),data)
            else:
                with self.assertRaises(ValueError):
                    mt._day_rows(client,"sh510500","20261224")
            with self.assertRaises(KeyError):
                mt._day_rows(client,"sh510501","20261224")

    def test_review_only_fills_missing_symbol_in_separate_report(self):
        c=sqlite3.connect(":memory:")
        self.addCleanup(c.close)
        c.executescript("""CREATE TABLE app_meta(key TEXT PRIMARY KEY,value TEXT);
            CREATE TABLE intraday_runs(id,slot,result,day,job,account_id,revision,state);
            CREATE TABLE ticks(slot,frame,universe,hash);""")
        cfg=dict(enabled=True,account_id=1,revision="abc",full_evolution=True)
        for key in ("p17","scheduler_config"):
            c.execute("INSERT INTO app_meta VALUES (?,?)",(key,json.dumps(cfg)))
        result=json.dumps(dict(minute=dict(checked=2,verified=1)))
        c.execute("INSERT INTO intraday_runs VALUES (1,896,?,'2026-12-24','minute',1,'abc','observed')",(result,))
        frame=recovery.tape.pack(dict(stamp=AT.isoformat(),signals={ETF:{}, "XSHE:000001":{"bar":{"volume":100}}}))
        c.execute("INSERT INTO ticks VALUES ('14:56',?,?,?)",(frame,b"",hashlib.sha256(frame).hexdigest()))
        with patch.object(intraday,"db",return_value=nullcontext(c)), \
                patch.object(recovery.tape,"tape",return_value=nullcontext(c)), \
                patch.object(recovery,"active"),patch.object(mt.research_session,"check_memory"), \
                patch.object(mt,"confirmations",return_value=({ETF:{"volume":100}},{})) as verify:
            for hour in [14,15,15]:
                recovery.review_last(AT.replace(hour=hour))
            verify.assert_called_once_with([ETF],AT)
        self.assertEqual(c.execute("SELECT result FROM intraday_runs").fetchone()[0],result)
        self.assertEqual(c.execute("SELECT frame FROM ticks").fetchone()[0],frame)
        review=json.loads(c.execute("SELECT value FROM app_meta WHERE key='minute:review:1'").fetchone()[0])
        self.assertEqual((review["live"],review["added"],review["mode"]),(1,1,"post_close_only"))

    def test_native_crash_is_contained_and_cooled_down(self):
        with patch.object(worker,"_retry_after",0),patch.object(worker.subprocess,"run",
                return_value=SimpleNamespace(returncode=-1)) as run:
            for _ in range(2):
                with self.assertRaises(ValueError):
                    worker.fetch(symbol="sh600519",start_date="20230101",end_date="20261224",adjust="qfq")
            run.assert_called_once()
