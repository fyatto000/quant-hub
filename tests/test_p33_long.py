"""Limit-down exits, cash cost, the point-in-time store and the long-sample account."""
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from backend import backtest_engine as bt, long_history as store, long_research as research
from backend.strategy_policy import PortfolioPolicy

A, B = "XSHG:600001", "XSHG:600002"


def falling_panel(drops, days=40, first=5):
    """A opens and closes at the limit for a few sessions. B never moves."""
    idx = pd.bdate_range("2026-01-05", periods=days)
    open_ = pd.DataFrame(10., index=idx, columns=[A, B])
    price = 10.
    for i in range(first, first + drops):
        price *= .9
        open_.loc[idx[i]:, A] = price
    close = open_.copy()
    return dict(dates=idx, symbols=[A, B], open=open_, close=close, next_open=open_.shift(-1), exit_open=open_.shift(-6),
                unbuyable=pd.DataFrame(False, index=idx, columns=[A, B]), cost_rate={A: 0., B: 0.}, is_etf_map={}, frames={})


class BacktestFixes(unittest.TestCase):
    def test_stop_waits_for_a_sellable_open(self):
        panel = falling_panel(3, first=2)
        score = pd.DataFrame({A: 1., B: 0.}, index=panel["dates"])
        stats, _ = bt._simulate_slice_portfolio(score, panel, 0, 8, 5, 1, policy=PortfolioPolicy())
        self.assertAlmostEqual(stats["curve"]["strategy_nav"][1], .9**3, places=3)  # Not the first locked open.
        self.assertGreater(stats["policy_parity"]["locked_exits"], 0)

    def test_scheduled_exit_waits_too(self):
        panel = falling_panel(3, first=5)  # The planned exit is session 6, locked until session 7.
        score = pd.DataFrame({A: 1., B: 0.}, index=panel["dates"])
        stats, _ = bt._simulate_slice_portfolio(score, panel, 0, 30, 5, 1)
        moved = stats["curve"]["deferred_exits"][0]
        self.assertEqual((moved["reason"], moved["actual"]), ("limit_down", str(panel["dates"][8].date())))
        self.assertAlmostEqual(stats["curve"]["strategy_nav"][1], .9**3, places=3)

    def test_cash_does_not_dilute_cost(self):
        idx = pd.bdate_range("2026-01-05", periods=30)
        names = [f"XSHG:6000{i:02d}" for i in range(10)]
        flat = pd.DataFrame(10., index=idx, columns=names)
        blocked = pd.DataFrame(False, index=idx, columns=names)
        blocked[names[1]] = True
        panel = dict(dates=idx, symbols=names, open=flat, close=flat, next_open=flat.shift(-1), exit_open=flat.shift(-6),
                     unbuyable=blocked, cost_rate=dict.fromkeys(names, .01), is_etf_map={}, frames={})
        score = pd.DataFrame([np.arange(10, 0, -1.)] * 30, index=idx, columns=names)
        score.iloc[3:, 0] = -9.  # Swap the only holding. The blocked slot keeps half of the account in cash.
        policy = PortfolioPolicy(rebalance_mode="active_rotation", rank_buffer=0)
        stats, _ = bt._simulate_slice_portfolio(score, panel, 0, 13, 5, 2, policy=policy)
        nav = stats["curve"]["strategy_nav"]
        self.assertAlmostEqual(1 - nav[1], .005, places=4)
        self.assertAlmostEqual(1 - nav[2] / nav[1], .005, places=4)  # Was half of this before the fix.


class FakeSource:
    def __init__(self, days, stop_after=None):
        self.days, self.calls, self.stop_after = days, [], stop_after

    def rows(self, name, *args, **kwargs):
        self.calls.append((name, args, kwargs))
        if self.stop_after and len(self.calls) > self.stop_after:
            raise store.SourceError("stopped")
        if name == "query_trade_dates":
            all_days = pd.date_range(*args)
            return pd.DataFrame(dict(calendar_date=all_days.strftime("%Y-%m-%d"),
                                     is_trading_day=np.where(all_days.isin(self.days), "1", "0")))
        if name.endswith("_stocks"):
            late = args[0] >= "2016-01-01"
            return pd.DataFrame(dict(code=["sh.600002" if late else "sh.600001"] if "hs300" in name else ["sz.300001"]))
        days = self.days[(self.days >= kwargs["start_date"]) & (self.days <= kwargs["end_date"])]
        out = pd.DataFrame(dict(date=days.strftime("%Y-%m-%d"), open="10", high="11", low="9", close="10", volume="100",
                                amount="1000", tradestatus="1", isST="0"))
        out.loc[out.index[:1], ["volume", "tradestatus"]] = ["", "0"]
        return out


class Store(unittest.TestCase):
    def test_download_resumes_and_membership_is_point_in_time(self):
        days = pd.bdate_range("2015-11-02", "2016-02-26")
        with tempfile.TemporaryDirectory() as tmp, patch.object(store, "ROOT", Path(tmp)):
            args = dict(start="2015-11-02", end="2016-02-26", pause=0, log=lambda *_: None)
            with self.assertRaises(store.SourceError):
                store.download(source=FakeSource(days, stop_after=11), **args)
            with self.assertRaises(FileNotFoundError):
                store.load()
            again = FakeSource(days)
            store.download(source=again, **args)
            bars = [c[1][0] for c in again.calls if c[0].startswith("query_history")]
            self.assertLess(len(bars), 3)  # Finished stocks are kept.
            loaded, mask, frames = store.load()
            self.assertTrue(mask.loc["2015-12-31", A] and not mask.loc["2015-12-31", B])
            self.assertTrue(mask.loc["2016-01-04", B] and not mask.loc["2016-01-04", A])
            self.assertEqual(len(frames[A]), len(loaded) - 1)  # A suspended day is not a bar.

    def test_requests_fit_one_page(self):
        for periods in (store._periods, store._calendar_periods):
            spans = list(periods("2015-07-01", "2026-12-25"))
            self.assertEqual((spans[0][0], spans[-1][1]), ("2015-07-01", "2026-12-25"))
        for a, b in store._calendar_periods("2015-07-01", "2026-12-25"):
            self.assertLess(len(pd.date_range(a, b)), store.PAGE)
        for a, b in store._periods("2015-07-01", "2026-12-25"):
            self.assertLess(len(pd.bdate_range(a, b)), store.PAGE)

    def test_closed_connection_and_full_page_are_errors(self):
        sock = types.SimpleNamespace(settimeout=lambda _: None, recv=lambda _: b"")
        with self.assertRaises(ConnectionError):
            store._Socket(sock).recv(8)
        source = object.__new__(store.Baostock)
        full = types.SimpleNamespace(error_code="0", error_msg="", data=[["1"]] * store.PAGE, fields=["a"])
        source.api = types.SimpleNamespace(q=lambda: full)
        with self.assertRaises(store.SourceError):
            source.rows("q")
        bad = types.SimpleNamespace(error_code="10002007", error_msg="x")
        replies = iter([bad, types.SimpleNamespace(error_code="0", error_msg="", data=[["7"]], fields=["a"])])
        source.api, source.login = types.SimpleNamespace(q=lambda: next(replies)), lambda: None
        with patch.object(store.time, "sleep"):
            self.assertEqual(source.rows("q").a.tolist(), ["7"])


def market(n=80, days=900, bp=0., seed=3):
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2020-06-01", periods=days)
    alpha, ret = rng.normal(size=n), np.empty((days, n))
    for t in range(days):
        alpha = .98 * alpha + .2 * rng.normal(size=n)
        ret[t] = rng.normal(0, .015, n) + (alpha - alpha.mean()) * bp / 1e4
    close = 20 * np.cumprod(1 + np.clip(ret, -.099, .099), axis=0)
    keys = [f"XSHG:60{i:04d}" for i in range(n)]
    frames = {}
    for j, k in enumerate(keys):
        prev = np.r_[20, close[:-1, j]]
        frames[k] = pd.DataFrame(dict(date=idx, open=prev, high=np.maximum(prev, close[:, j]), low=np.minimum(prev, close[:, j]),
                                      close=close[:, j], volume=rng.uniform(1e5, 2e5, days), amount=1e6, st=False))
    return idx, pd.DataFrame(True, index=idx, columns=keys), frames


class Research(unittest.TestCase):
    def test_limits_follow_board_and_date(self):
        days = pd.DatetimeIndex(["2020-08-21", "2020-08-24"])
        keys = [A, "XSHE:300001", "XSHG:688001"]
        st = pd.DataFrame(False, index=days, columns=keys)
        st.iloc[1, 0] = True
        width = research.limit_width(keys, days, st)
        self.assertEqual(width.to_numpy().tolist(), [[.10, .10, .20], [.05, .20, .20]])

    def test_label_uses_the_next_open_and_skips_locked_entries(self):
        days, mask, frames = market(days=200)
        data = research.build(days, mask, frames)
        got = research.labels(data, 5)
        k, t = data["keys"][0], 150
        self.assertAlmostEqual(got.iloc[t][k], data["open"].iloc[t + 6][k] / data["open"].iloc[t + 1][k] - 1)
        data["locked_up"].iloc[t + 1, 0] = True
        self.assertTrue(np.isnan(research.labels(data, 5).iloc[t][k]))

    def test_account_defers_locked_sales_and_charges_both_sides(self):
        days, mask, frames = market(n=8, days=60)
        data = research.build(days, mask, frames)
        data["open"].iloc[:] = data["mark"].iloc[:] = 10.
        for name in ("locked_up", "locked_down"):
            data[name].iloc[:] = False
        score = pd.DataFrame(np.tile(np.arange(8, 0, -1.), (60, 1)), index=days, columns=data["keys"])
        score.iloc[25:, :2] = -1.  # The first two names leave the target at session 25.
        data["locked_down"].iloc[26:28, 0] = True
        ret, info = research.simulate(score, data, 20, 5, 0, top=2)
        self.assertEqual(info["blocked_sell"], 2)
        unit = research.COMMISSION + research.SLIPPAGE
        self.assertAlmostEqual(float((1 + ret).prod()), (1 - 2 * unit - .001) / 1, delta=4e-3)
        self.assertLess(float((1 + ret).prod()), 1 - unit)

    def test_scores_never_change_when_the_future_does(self):
        def score(frames, days, mask):
            data = research.build(days, mask, frames)
            norm = {f["name"]: research.factor_matrix(f["code"], data) for f in research.SEED_FACTORS[:3]}
            target = research.labels(data, 5)
            return research.lgbm_scores(norm, target, 200, 5)
        days, mask, frames = market(days=420)
        base = score(frames, days, mask)
        cut = 330
        for f in frames.values():
            f.loc[cut:, ["open", "high", "low", "close"]] *= np.random.default_rng(1).uniform(.5, 2, (len(f) - cut, 1))
        changed = score(frames, days, mask)
        pd.testing.assert_frame_equal(base.iloc[:cut], changed.iloc[:cut])

    def test_planted_signal_is_found_and_noise_is_not(self):
        seeds = research.SEED_FACTORS
        for bp, found in ((0., False), (45., True)):
            world = market(n=120, days=1000, bp=bp)
            with patch.object(store, "load", return_value=world), patch.object(research, "DB_PATH", Path("missing.db")), \
                    patch.object(research, "SEED_FACTORS", seeds[:4]):
                report = research.run(top=15, horizons=(5,), models=("equal", "seed"), log=lambda *_: None)
            for row in report["horizons"]["5"]["models"]:
                self.assertEqual(row["checks"]["ic"] and row["checks"]["double"], found, (bp, row))
            self.assertIn("长样本检验", research.markdown(report))


if __name__ == "__main__":
    unittest.main()
