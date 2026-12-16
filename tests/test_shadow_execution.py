import unittest

import pandas as pd

from backend import shadow_execution as ex


MAIN = "XSHG:600519"
STAR = "XSHG:688041"
GROWTH = "XSHE:300750"
DAY = "2026-12-01"


def quote(price=10., capacity=1000, prev=10.):
    return dict(open=price, prev=prev, close=price, cap=capacity, used=0, short=False)


def buy(symbol=MAIN, budget=5000., bar=None):
    return ex._order("A", symbol, DAY, bar or quote(), ex.RULES, budget=budget)


def sell(symbol=MAIN, qty=500, entry="2026-11-30", bar=None):
    return ex._order("A", symbol, DAY, bar or quote(), ex.RULES,
                     holding={"qty": qty, "mark": 10., "entry": entry})


def frames():
    dates = pd.bdate_range(end="2026-12-08", periods=30)
    return {MAIN: pd.DataFrame(dict(open=10., close=10., volume=1_000_000.), index=dates)}


def book():
    return {"cycle": {"plans": {"guard": {"target": 1.}}, "snapshot": {"picks": [{"symbol": MAIN}]}},
            "accounts": {"guard": {"nav": 1.}}, "horizon": 2}


class TestExecution(unittest.TestCase):
    def setUp(self):
        self.state = ex.new(20_000, "2026-11-30")
        self.data = frames()
        self.books = {"A": book(), "B": book()}
        self.overlay = {"rows": {k: {"guarded": 10_000.} for k in self.books}, "reserve": {"guarded": 0.}}

    def freeze(self, keys=("A", "B"), day="2026-11-30"):
        ex.freeze(self.state, self.books, self.overlay, keys, day)

    def mark(self, day=DAY, records=None):
        event = dict(day=day, records=records or {})
        ex.mark(self.state, self.books, self.data, event)
        self.assertGreaterEqual(self.state["cash"], 0)
        return event["execution"]["orders"]

    def test_board_sizes_affordability_and_price_ticks(self):
        self.assertEqual(buy(budget=1000)["qty"], 0)
        self.assertEqual(buy(budget=1007)["qty"], 100)
        self.assertEqual(buy(GROWTH, budget=2500)["qty"], 200)
        self.assertEqual(buy(STAR, budget=1999)["qty"], 0)
        order = buy(STAR, budget=2550)
        self.assertGreater(order["qty"], 200)
        self.assertNotEqual(order["qty"] % 100, 0)
        self.assertLessEqual(order["gross"] + order["commission"], 2550)
        self.assertEqual(order["price"], round(order["price"], 2))
        self.assertEqual(sell(STAR, qty=50)["qty"], 50)
        self.assertEqual(sell(STAR, qty=300, bar=quote(capacity=199))["qty"], 0)

    def test_price_limits_round_half_up_and_t_plus_one(self):
        self.assertEqual(buy(bar=quote(11.06, prev=10.05))["reason"], "开盘涨停")
        self.assertGreater(buy(bar=quote(11.05, prev=10.05))["qty"], 0)
        self.assertEqual(sell(bar=quote(9.05, prev=10.05))["reason"], "开盘跌停")
        for symbol in (STAR, GROWTH):
            self.assertEqual(buy(symbol, bar=quote(12))["qty"], 0)
            self.assertGreater(buy(symbol, bar=quote(11))["qty"], 0)
            self.assertEqual(sell(symbol, bar=quote(8))["qty"], 0)
        self.assertEqual(sell(entry=DAY)["reason"], "T+1 锁定")

    def test_capacity_from_past_only_and_missing_quotes(self):
        f = self.data[MAIN]
        self.assertEqual(ex._bar(f, DAY, ex.RULES)["cap"], 1000)
        f.loc[DAY:, "volume"] = 50_000_000
        self.assertEqual(ex._bar(f, DAY, ex.RULES)["cap"], 1000)
        self.assertTrue(ex._bar(f.tail(10), DAY, ex.RULES)["short"])
        f.at[pd.Timestamp(DAY), "volume"] = 0
        self.assertIsNone(ex._bar(f, DAY, ex.RULES))
        self.assertIsNone(ex._bar(f, "2027-01-01", ex.RULES))

    def test_shared_daily_capacity_no_borrowing_and_no_retries(self):
        self.freeze()
        orders = self.mark()
        self.assertEqual([o["qty"] for o in orders], [900, 100])
        self.assertEqual(self.state["totals"]["partial"], 2)
        self.assertEqual(self.state["cash"], round(20_000 - sum(o["gross"]+o["commission"] for o in orders), 2))
        self.assertEqual(self.mark("2026-12-02"), [])
        self.assertFalse(self.state["pending"])

    def test_partial_deferred_exit_blocks_new_signal_then_releases(self):
        self.freeze(["A"])
        self.mark()
        self.mark("2026-12-02")
        self.data[MAIN].at[pd.Timestamp("2026-12-03"), "volume"] = 200
        orders = self.mark("2026-12-03")
        self.assertEqual(orders[0]["qty"], 200)
        self.assertEqual(self.state["positions"]["A"][MAIN]["qty"], 700)
        self.freeze(["A"], "2026-12-03")
        self.assertEqual(self.state["totals"]["skipped"], 1)
        self.assertFalse(self.state["pending"])
        order, = self.mark("2026-12-04")
        self.assertEqual(order["qty"], 700)
        self.assertFalse(self.state["positions"])
        self.assertGreater(order["tax"], 0)

    def test_stop_next_day_limit_down_and_cash_reconciliation(self):
        self.freeze(["A"])
        entry, = self.mark(records={"A": {"stops": ["guard"]}})
        self.assertEqual(entry["side"], "买")
        self.data[MAIN].at[pd.Timestamp("2026-12-02"), "open"] = 9.
        blocked, = self.mark("2026-12-02")
        self.assertEqual(blocked["reason"], "开盘跌停")
        exit_order, = self.mark("2026-12-03")
        self.assertEqual(exit_order["qty"], entry["qty"])
        self.assertGreater(exit_order["tax"], 0)
        t = self.state["totals"]
        self.assertEqual(t["delayed"], 1)
        self.assertEqual(t["commission"], 10)
        self.assertAlmostEqual(self.state["cash"], 20_000 - sum(t[k] for k in ("commission","tax","slip","impact")))

    def test_same_basis_repricing_does_not_create_spurious_return(self):
        self.freeze(["A"])
        self.mark()
        equity = ex.report(self.state)["equity"]
        self.data[MAIN][["close", "open"]] *= .5
        self.mark("2026-12-02")
        self.assertEqual(ex.report(self.state)["equity"], equity)
        order, = self.mark("2026-12-03")
        self.assertEqual(order["factor"], 2)
        self.assertAlmostEqual(order["gross"], 2*order["qty"]*order["price"])

    def test_expensive_share_and_halt_keep_cash(self):
        self.freeze()
        self.data[MAIN].at[pd.Timestamp(DAY), "volume"] = 0
        self.assertTrue(all(not r["qty"] for r in self.mark()))
        self.assertEqual(ex.report(self.state)["cash"], 20_000)
        self.assertEqual(ex.report(self.state)["utilization"], 0)
        self.assertEqual(buy(bar=quote(1000, prev=1000))["reason"], "不足起买股数")

    def test_impact_rises_with_participation_and_is_in_fill(self):
        small = buy(budget=12_000, bar=quote(100., prev=100.))
        large = buy(budget=100_000, bar=quote(100., prev=100.))
        self.assertGreater(large["price"], small["price"])
        self.assertAlmostEqual(large["gross"], 100*large["qty"] + large["impact"] + large["slip"])
        self.assertEqual(large["tax"], 0)
        self.assertEqual(large["commission"], ex._money(large["gross"]*.00025))

    def test_small_odd_exit_pays_minimum_commission_from_unreserved_cash(self):
        stock = self.data.pop(MAIN)
        stock[["open", "close"]] = 2.
        self.data[STAR] = stock
        self.state["positions"]["A"] = {STAR: dict(qty=1, mark=2., entry="2026-11-30", left=1, stop=False)}
        self.state["cash"] = 2.
        rejected, = self.mark()
        self.assertEqual(rejected["qty"], 0)
        self.assertEqual(self.state["cash"], 2.)
        self.state["cash"] = 4.
        order, = self.mark("2026-12-02")
        self.assertEqual(order["qty"], 1)
        self.assertEqual(self.state["cash"], 1.)
        self.assertFalse(self.state["positions"])

    def test_exit_priority_competes_with_new_entries_for_same_stock(self):
        self.freeze(["A"])
        self.mark()
        self.mark("2026-12-02")
        self.freeze(["B"], "2026-12-02")
        sell_order, buy_order = self.mark("2026-12-03")
        self.assertEqual(sell_order["side"], "卖")
        self.assertEqual(sell_order["qty"], 900)
        self.assertEqual(buy_order["side"], "买")
        self.assertEqual(buy_order["qty"], 100)
        self.assertEqual(buy_order["capacity"], 100)
