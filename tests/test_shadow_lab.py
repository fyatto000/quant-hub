import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from backend import shadow_lab as sh, system_ops as ops


SYMBOLS = list("ABCDE")
FACTORS = [{"id": 1, "name": "one", "code": "original"}]
DATES = pd.bdate_range("2026-12-01", periods=16)


def snapshot(frames, horizon, factors, day):
    return {"day": day, "risk": {"cap": 1., "reason": "normal", "recovered": False},
            "picks": [{"symbol": s, "cost": .003, "limit": 1.099} for s in SYMBOLS]}


class TestShadow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.prices = {s: pd.DataFrame(dict(date=DATES, open=10., close=10., volume=10.)) for s in SYMBOLS}
        self.startPatch(sh, "PATH", Path(tmp.name)/"test.db")
        self.clock = self.startPatch(sh, "datetime")
        self.startPatch(sh, "_universe", return_value=dict.fromkeys(sh.POOLS, SYMBOLS))
        self.factors = self.startPatch(sh, "list_factors", return_value=FACTORS)
        self.signals = self.startPatch(sh, "_signal", side_effect=snapshot)
        self.market = self.startPatch(sh, "load_history")
        self.at(0)

    def startPatch(self, *args, **kwargs):
        p = patch.object(*args, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def at(self, i, hour=16, minute=0):
        self.clock.now.return_value = datetime(2026, 12, DATES[i].day, hour, minute, tzinfo=sh.CST)
        self.market.return_value = {s: f.iloc[:i+1].copy() for s, f in self.prices.items()}

    def test_read_only_start_and_same_day(self):
        self.assertIsNone(sh.overview()["asof"])
        self.assertFalse(sh.PATH.exists())
        self.at(0, 15, 9)
        with self.assertRaisesRegex(ValueError, "15:10"):
            sh.run_shadow()
        self.assertFalse(sh.PATH.exists())
        self.at(0, 15, 10)
        sh.run_shadow()
        self.assertIn("未重复", sh.run_shadow()["action"])
        self.assertEqual(self.signals.call_count, 4)
        d = sh.overview()
        self.assertEqual(d["cash"], 1_000_000)
        self.assertEqual(d["days"], 0)
        self.assertEqual(d["status"], "collecting")
        self.assertTrue(all(b["weight"] == 25 and b["positions"] == {} for b in d["sleeves"]))

    def test_unverified_year_keeps_long_book_in_cash(self):
        sh.run_shadow()
        self.at(13)
        with patch.object(sh,"CLOSURES",{2026:[]}):
            result = sh.run_shadow()
        self.assertIn("2 组待核实跨年日历",result["action"])
        self.assertEqual(self.signals.call_count,6)
        self.assertEqual(sum(r["status"]=="待冻结" for r in sh.overview()["sleeves"]),2)

    @patch.dict(sh.CLOSURES,{2027:[]})
    def test_no_historical_selection_and_fee_math(self):
        sh.run_shadow()
        self.at(13)
        sh.run_shadow()
        d = sh.overview()
        self.assertEqual((d["days"], d["catchup"]), (13, 12))
        self.assertEqual([r.args[-1] for r in self.signals.call_args_list],
                         ["2026-12-01"]*4 + ["2026-12-18"]*4)
        for b in d["sleeves"]:
            self.assertEqual(b["settled"], 1)
            self.assertEqual(b["age"], 0)
            self.assertEqual(b["equity"], b["cash"])
        self.assertAlmostEqual(d["equity"]["guard"], 1_000_000*.9985/1.0015, places=2)
        self.assertAlmostEqual(d["equity"]["stress"], 1_000_000*.997/1.003, places=2)
        self.assertEqual(len(d["curve"]), 13)
        self.assertLess(d["drawdown"], 0)
        self.assertEqual(d["status"], "collecting")

    def test_blocked_entry_and_delayed_sale(self):
        sh.run_shadow()
        self.prices["A"].at[1, "open"] = 11.
        self.prices["B"].at[1, "volume"] = 0.
        self.prices["C"].at[6, "open"] = 9.
        self.at(6)
        sh.run_shadow()
        d = sh.overview()
        book = d["sleeves"][0]
        self.assertEqual(book["horizon"], 5)
        self.assertEqual(book["status"], "延期退出")
        self.assertEqual(list(book["positions"]), ["C"])
        self.assertEqual(book["settled"], 0)
        self.assertEqual(d["recent"][-1]["records"][book["id"]]["blocked"], ["A", "B"])
        self.assertEqual(self.signals.call_count, 4)
        self.at(7)
        sh.run_shadow()
        self.assertEqual(sh.overview()["sleeves"][0]["settled"], 1)
        self.assertEqual(self.signals.call_count, 6)

    def test_stop_at_close_exits_next_open_only_then_cools_down(self):
        sh.run_shadow()
        for p in self.prices.values():
            p.at[1, "close"] = 8.9
            p.at[2, "open"] = 9.
        self.at(1)
        sh.run_shadow()
        self.assertEqual(sh.overview()["sleeves"][0]["status"], "待止损退出")
        self.at(2)
        sh.run_shadow()
        d = sh.overview()
        self.assertEqual(d["cash"], d["equity"]["guard"])
        self.assertGreater(d["equity"]["full"], d["cash"])
        self.at(6)
        sh.run_shadow()
        self.assertEqual(sh.overview()["sleeves"][0]["target"], 0)

    def test_pin_factors_and_abort_on_drift(self):
        sh.run_shadow()
        self.factors.return_value = [dict(FACTORS[0], code="changed")]
        self.at(1)
        with self.assertRaisesRegex(ValueError, "冻结因子"):
            sh.run_shadow()
        self.assertEqual(sh.overview()["asof"], "2026-12-01")
        self.factors.return_value = [dict(FACTORS[0], id=2), FACTORS[0]]
        self.at(6)
        sh.run_shadow()
        self.assertEqual(self.signals.call_args.args[2], FACTORS)

    def test_stale_or_incomplete_data_and_failed_refreeze_roll_back(self):
        sh.run_shadow()
        self.at(6)
        self.market.return_value["A"] = self.prices["A"].iloc[:4]
        with self.assertRaisesRegex(ValueError, "未齐"):
            sh.run_shadow()
        self.at(6)
        for s in SYMBOLS[:2]:
            self.market.return_value[s] = self.market.return_value[s].drop(2)
        with self.assertRaisesRegex(ValueError, "覆盖不足"):
            sh.run_shadow()
        self.at(6)
        self.signals.side_effect = ValueError("training failed")
        with self.assertRaisesRegex(ValueError, "training failed"):
            sh.run_shadow()
        self.assertEqual(sh.overview()["days"], 0)

    def test_scheduler_off_by_default_and_isolated(self):
        self.startPatch(ops, "_read_meta_json", return_value={})
        self.startPatch(ops, "_write_meta_json")
        self.assertFalse(ops.get_scheduler_config()["tasks"]["shadow_forward"])
        with self.assertRaisesRegex(ValueError, "15:10"):
            ops.save_scheduler_config({"tasks": {"shadow_forward": True}, "run_time": "15:00"})
        result = ops.run_after_close_pipeline(["shadow_forward"])["result"]
        self.assertEqual(list(result["steps"]), ["shadow_forward"])
        self.assertEqual(result["ok_count"], 1)
        self.assertTrue(sh.PATH.exists())

    def test_aggregate_identical_names_across_sleeves(self):
        sh.run_shadow()
        self.at(1)
        sh.run_shadow()
        d = sh.overview()
        self.assertEqual(len(d["holdings"]), 5)
        self.assertTrue(all(h["groups"] == 4 and h["weight"] == 20 for h in d["holdings"]))
        self.assertAlmostEqual(sum(h["value"] for h in d["holdings"]), d["equity"]["guard"], delta=.1)

    def test_flat_periods_do_not_qualify_and_positive_returns_alone_do_not_pass(self):
        state = sh._new(FACTORS, {})
        events = []
        for i in range(1, 13):
            records = {key: {"invested": True, "returns": {"guard": .01}} for key in sh.SLEEVES}
            events.append({"day": str(i), "records": records, "catchup": False,
                           "equity": {"guard": sh.CAPITAL * (1 + .01*i)}})
        for book in state["books"].values():
            book["accounts"]["guard"]["nav"] = 1.12
            book["accounts"]["stress"]["nav"] = 1.05
        self.assertEqual(sh._report(state, events)["status"], "passed")
        key = next(iter(sh.SLEEVES))
        events[0]["records"][key]["invested"] = False
        self.assertEqual(sh._report(state, events)["status"], "collecting")
        events[0]["records"][key]["invested"] = True
        state["books"][key]["accounts"]["full"]["nav"] = 1.6
        self.assertEqual(sh._report(state, events)["status"], "observing")

    def test_dynamic_ranking_frozen_at_maturity_even_when_exit_deferred(self):
        def ranked(*args):
            return dict(snapshot(*args), ranks={k: i for i, k in enumerate(SYMBOLS)}, pool_size=5)
        self.signals.side_effect = ranked
        sh.run_shadow()
        for i, key in enumerate(SYMBOLS):
            self.prices[key].at[6, "open"] = 9 + i*.3
            self.prices[key].at[7, "open"] = 10.5 - i*.1
        self.at(6)
        sh.run_shadow()
        d = sh.overview()
        self.assertTrue(all(not r["samples"] for r in d["allocation"]["rows"]))
        self.at(7)
        sh.run_shadow()
        d = sh.overview()
        p = d["allocation"]
        self.assertAlmostEqual(d["cash"], p["cash"], delta=.05)
        self.assertEqual(p["dynamic"], d["equity"]["guard"])
        self.assertEqual(p["reference"], p["dynamic"])
        for row in p["rows"]:
            if row["key"].endswith("-5"):
                self.assertEqual(row["latest"]["ic"], 1.)
                self.assertEqual(row["latest"]["exit"], "2026-12-09")
                self.assertEqual(row["samples"], 1)
            else:
                self.assertEqual(row["samples"], 0)

    def test_upgrade_mid_cycle_only_follows_new_freezes(self):
        state = sh._new(FACTORS, dict.fromkeys(sh.POOLS, SYMBOLS))
        sh._advance(state, self.market.return_value, "2026-12-01", FACTORS)
        # Simulate the P9 state format, including already open positions.
        self.at(1)
        sh._advance(state, self.market.return_value, "2026-12-02", FACTORS)
        state.pop("policy")
        state.pop("risk_overlay")
        state.pop("execution")
        for b in state["books"].values():
            b["cycle"].pop("entry_day")
        self.assertIsNone(sh._report(state, [])["allocation"]["start"])
        self.assertIsNone(sh._report(state, [])["risk_overlay"])
        self.assertIsNone(sh._report(state, [])["execution"])
        self.at(7)
        events, frozen = sh._advance(state, self.market.return_value, "2026-12-10", FACTORS)
        self.assertEqual(len(frozen), 2)
        self.assertEqual(sum("allocation" in e for e in events), 1)
        self.assertEqual(sum("risk" in e for e in events), 1)
        self.assertEqual(sum("execution" in e for e in events), 1)
        execution = sh._report(state, events)["execution"]
        self.assertEqual(execution["equity"], sh.CAPITAL)
        self.assertEqual(execution["pending"], 10)
        overlay = sh._report(state, events)["risk_overlay"]
        self.assertEqual(overlay["start"], "2026-12-10")
        self.assertEqual(overlay["base"], sh.CAPITAL)
        self.assertEqual(overlay["active"], 0.)
        p = sh._report(state, events)["allocation"]
        self.assertEqual(p["start"], "2026-12-10")
        self.assertEqual(p["cash"], sh.CAPITAL)
        self.assertTrue(all(not r["samples"] for r in p["rows"]))
        self.at(8)
        events, _ = sh._advance(state, self.market.return_value, "2026-12-11", FACTORS)
        p = sh._report(state, events)["allocation"]
        self.assertAlmostEqual(p["cash"], sh.CAPITAL/2)
        self.assertEqual(p["reference"], p["dynamic"])

    def test_risk_overlay_persists_across_mixed_maturities_and_catchup(self):
        self.startPatch(sh.shadow_risk, "industries", return_value={})
        dates = pd.bdate_range("2026-10-08", "2026-12-15")
        prices = [10 + (i % 5)*.02 for i in range(len(dates))]
        frame = pd.DataFrame(dict(date=dates, open=prices, close=prices, volume=1_000_000.))
        for i, dt in enumerate(dates):
            if i in (8, 9, 12, 21, 22, 23):
                continue
            self.clock.now.return_value = dt.to_pydatetime().replace(hour=16, tzinfo=sh.CST)
            self.market.return_value = {s: frame.iloc[:i+1].copy() for s in SYMBOLS}
            sh.run_shadow()
        d = sh.overview()
        risk = d["risk_overlay"]
        self.assertEqual(d["catchup"], 6)
        self.assertEqual(d["days"], len(dates)-1)
        self.assertEqual(risk["base"], d["allocation"]["dynamic"])
        self.assertTrue(all(row["samples"] >= 20 for row in risk["pairs"]))
        self.assertEqual(len(risk["pairs"]), 6)
        self.assertAlmostEqual(risk["guarded"], risk["reserve"] +
                               sum(r["guarded"] for r in risk["rows"]), delta=.05)
        self.assertTrue(all("risk" in e for e in d["recent"]))
        self.assertIn("未重复", sh.run_shadow()["action"])
        self.assertEqual(risk, sh.overview()["risk_overlay"])
        self.assertEqual(d["execution"]["reference"], risk["guarded"])
        self.assertTrue(all("execution" in e for e in d["recent"]))
        executed = d["execution"]
        self.assertGreater(executed["totals"]["fills"], 0)
        self.assertGreater(executed["totals"]["tax"], 0)
        self.assertAlmostEqual(executed["cash"] + sum(h["value"] for h in executed["positions"]),
                               executed["equity"], delta=.11)
        self.assertEqual(d["execution"], sh.overview()["execution"])
