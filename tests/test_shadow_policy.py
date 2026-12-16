import unittest

import pandas as pd

from backend import shadow_policy as policy


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.p = policy.new("ABCD", 1000, "start")
        self.rows = self.p["rows"]
        self.books = {k: {"cycle": None, "accounts": {"guard": {"nav": 1.}}} for k in self.rows}

    def observe(self, k, count, ic, net, half=0., stress=None):
        for i in range(count):
            policy._observe(self.p, k, {
                "invested": True, "ranking": {"ic": ic, "n": 30},
                "returns": {"guard": net, "half": half, "stress": net if stress is None else stress}
            }, str(i))
        return self.rows[k]["stage"]

    def advance(self, day="today", catchup=False, records=None):
        event = {"day": day, "records": records or {}, "catchup": catchup}
        policy.update(self.p, self.books, event)
        return event["allocation"]

    def test_rank_ic_uses_scheduled_opens_and_requires_coverage_and_variation(self):
        dates = pd.date_range("2026-12-01", periods=3)
        snapshot = {"ranks": {str(i): i for i in range(10)}, "pool_size": 10}
        frames = {str(i): pd.DataFrame({"open": [10, 10+i, 10-i], "volume": 1}, index=dates)
                  for i in range(10)}
        def score():
            return policy.score_ic(snapshot, frames, dates[0], dates[1])
        self.assertEqual(score()["ic"], 1.)
        for i in range(2):
            frames[str(i)].at[dates[1], "volume"] = 0
        self.assertEqual(score()["n"], 8)
        self.assertEqual(score()["ic"], 1.)
        snapshot["ranks"]["2"] = 3
        frames["2"] = frames["2"].drop(dates[1])
        self.assertIsNone(score()["ic"])
        snapshot["pool_size"] = 8
        for f in frames.values():
            f["open"] = 10
        self.assertIsNone(score()["ic"])

    def test_insufficient_and_non_trading_periods_do_not_change_budgets(self):
        self.assertEqual(self.observe("A", 11, -.2, -.03), "collecting")
        policy._observe(self.p, "A", {"invested": False}, "t")
        self.observe("A", 1, None, -.1)
        self.advance()
        self.assertEqual(len(self.rows["A"]["history"]), 11)
        self.assertEqual(self.rows["A"]["value"], 250)
        self.assertIsNone(self.p["activated"])

    def test_pause_recovery_and_trial_failure(self):
        self.assertEqual(self.observe("A", 12, -.1, -.03), "paused")
        self.assertEqual(self.observe("A", 2, .1, .02), "paused")
        self.assertEqual(self.observe("A", 1, .1, .02), "probe")
        self.assertEqual(self.observe("A", 3, .1, .02), "normal")
        self.assertEqual(self.observe("A", 6, -.1, -.03), "paused")
        self.assertEqual(self.observe("A", 3, .1, .02), "probe")
        self.assertEqual(self.observe("A", 3, -.1, -.02), "paused")

    def test_ranking_degradation_and_stress_gate(self):
        self.observe("A", 6, .25, .01)
        self.assertEqual(self.observe("A", 6, .08, .01), "watch")
        self.assertEqual(self.observe("B", 12, .1, .01, stress=-.01), "normal")
        self.assertEqual(self.observe("C", 12, .1, .01), "strong")
        self.advance()
        self.assertEqual(self.rows["A"]["value"], 125.)
        self.assertEqual(self.rows["C"]["value"], 312.5)
        self.assertEqual(self.p["reserve"], 62.5)

    def test_locked_books_no_backdated_moves_and_no_borrowing(self):
        self.observe("A", 12, -.1, -.03)
        self.observe("B", 12, .2, .02)
        self.advance(catchup=True)
        self.assertIsNone(self.p["activated"])
        self.books["A"]["cycle"] = {"age": 2}
        self.advance()
        self.assertEqual(self.rows["B"]["value"], 250)
        self.books["A"]["cycle"] = None
        self.books["B"]["cycle"] = {"age": 1}
        self.advance()
        self.assertEqual(self.rows["A"]["value"], 0)
        self.assertEqual(self.p["reserve"], 250)
        self.books["B"]["cycle"] = None
        self.advance()
        self.assertEqual(self.rows["B"]["value"], 312.5)
        self.assertEqual(policy._totals(self.p), (1000, 1000))

    def test_relative_rollback_keeps_gains_and_waits_for_unlock(self):
        self.observe("A", 12, -.1, -.03)
        self.advance()
        self.rows["A"]["nav"] = 1
        self.books["A"]["accounts"]["guard"]["nav"] = 1.2
        self.books["A"]["cycle"] = {"age": 2}
        result = self.advance("later", records={"A": {}})
        self.assertEqual(result["dynamic"], 1000.)
        self.assertEqual(result["reference"], 1050.)
        self.assertIn("3%", self.p["rollback"]["reason"])
        self.assertEqual(self.rows["A"]["value"], 0.)
        self.books["A"]["cycle"] = None
        self.advance("exit")
        self.assertAlmostEqual(self.rows["A"]["value"], 1000*300/1050)
        self.assertAlmostEqual(self.p["reserve"], 0.)
        self.assertEqual(self.p["rollback"]["day"], "later")
        self.assertAlmostEqual(policy._totals(self.p)[0], 1000.)

    def test_absolute_rollback_does_not_reset_losses(self):
        self.observe("A", 12, -.1, -.03)
        self.advance()
        for k in self.rows:
            self.rows[k]["nav"] = 1
            self.books[k]["accounts"]["guard"]["nav"] = .88
        self.advance(records={k: {} for k in self.rows})
        self.assertIn("8%", self.p["rollback"]["reason"])
        for r in self.rows.values():
            self.assertAlmostEqual(r["value"], 227.5)
        self.assertAlmostEqual(policy._totals(self.p)[0], 910.)

    def test_legacy_in_flight_books_do_not_receive_retroactive_returns(self):
        self.books["A"]["accounts"]["guard"]["nav"] = 1.5
        self.advance(records={"A": {"invested": True, "returns": {"guard": .5}}})
        self.assertEqual(policy._totals(self.p), (1000, 1000))
        self.assertFalse(self.rows["A"]["history"])
