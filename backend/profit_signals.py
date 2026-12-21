"""P22 frozen cross-sectional experiments. No account access or executable orders."""
from datetime import datetime
import hashlib
import math

import numpy as np
import pandas as pd

from . import backtest_engine as bt, ensemble_lab, exposure_lab, strategy_lab
from .fundamentals_store import observed_industries
from .trading_calendar import CST

HORIZON = 5
TOP = 4
VERSION = "p22-v1"


def scores(panel, etf, prism, states, industries):
    """Use only information observable by the close. Rank within an asset class."""
    close = panel["close"]
    def rank(frame):
        return frame.rank(axis=1, pct=True)
    daily = close.pct_change(fill_method=None)
    fast, medium, slow = [close.pct_change(i, fill_method=None) for i in (5, 20, 60)]
    vol = daily.rolling(20).std() * math.sqrt(252)
    stability = rank(-vol)
    if etf:
        # Persistent relative strength, penalising paths dominated by noise.
        efficiency = medium / daily.abs().rolling(20).sum().replace(0, np.nan)
        trend = .4*rank(slow) + .35*rank(medium) + .25*rank(efficiency)
        defense = .65*stability + .35*rank(slow)
    else:
        volume = pd.DataFrame({s: f.set_index("date").volume for s, f in panel["frames"].items()})
        volume = volume.reindex(close.index)
        pressure = (volume / volume.rolling(20).mean().replace(0, np.nan)).clip(upper=4)
        flow = rank((daily * pressure).rolling(10).sum())
        relative = medium.copy()
        for stamp, groups in industries.items():
            series = medium.loc[stamp]
            labels = pd.Series(groups).reindex(series.index)
            peers = series.groupby(labels)
            relative.loc[stamp] = series - peers.transform("median").where(peers.transform("count") >= 3, 0)
        trend = .4*rank(relative) + .3*flow + .3*rank(slow)
        defense = .5*stability + .3*rank(-fast) + .2*flow
    blend = states.map(dict(trend_bull=.8, choppy_neutral=.45, overheat=.25, defense_bear=.15, stress=0.))
    routed = defense + (trend-defense).mul(blend, axis=0)
    return .45*rank(prism) + .45*routed + .10*stability


def start_checks(panel, frame):
    """Use all distinct starts of the existing 5-day ranking backtest, never pick the best."""
    length = len(panel["dates"])
    results = []
    for offset in range(HORIZON):
        stats, _ = bt._simulate_slice_portfolio(frame, panel, int(.80*length)+offset, length, HORIZON, TOP)
        results.append(stats["oos_excess_ann_return_pct"])
    return dict(offsets=results, positive=sum(x>0 for x in results), worst=min(results))


def reference_panel(frames, etf, factors, day):
    panel = bt._build_panel(frames, {s:{"is_etf":etf} for s in frames}, HORIZON)
    dates = panel["dates"]
    if len(dates) < 320 or str(dates[-1].date()) != day:
        raise ValueError("分池研究需要截至今日的至少 320 个共同交易日")
    groups = {} if etf else observed_industries(list(frames), dates, asof=datetime.now(CST))
    _, _, mats, ics, coverage = strategy_lab._prepare_factors(panel, factors, industries=groups)
    prism, *_ = bt._build_prism_moe_scores(mats, ics, panel, int(len(dates)*.55), HORIZON,
                                           use_cached_sentiment=False, score_training=False)
    states = ensemble_lab._states(panel)
    return panel, groups, coverage, prism, states


def analyse(frames, etf, factors, day, trials):
    panel, groups, coverage, prism, states = reference_panel(frames, etf, factors, day)
    dates = panel["dates"]
    candidate = scores(panel, etf, prism, states, groups)
    ratings = {}
    for key, frame in (("reference",prism), ("candidate",candidate)):
        result, _ = bt._evaluate_score_three_vaults(frame, panel, HORIZON, TOP, n_trials=trials)
        gate = result["validation_gate"]
        ratings[key] = dict(starts=start_checks(panel, frame), grade=gate["grade"], passed=gate["passed"], dsr_ok=gate["dsr_passed"],
            reasons=gate["reasons"], ic=result["oos_rank_ic"], icir=result["oos_icir"],
            excess=result["oos_excess_ann_return_pct"], hold=result["holdout_excess_ann_return_pct"],
            dsr=result["dsr_prob"], p=result["perm_p_value"], periods=result["holdout_periods"])
    signal = exposure_lab._signals(panel["close"], states.to_numpy())[-1]
    if signal["volatility"] is None or signal["breadth"] is None:
        raise ValueError("市场状态不可核实，暂停冻结")
    digest = hashlib.sha256()
    for symbol in sorted(frames):
        digest.update(symbol.encode())
        digest.update(pd.util.hash_pandas_object(frames[symbol], index=False).values.tobytes())
    info = dict(bars=len(dates), coverage=coverage, ratings=ratings, regime=ensemble_lab.STATES[states.iloc[-1]],
                signal=signal, input_hash=digest.hexdigest(), trials=trials)
    return panel, {"reference":prism,"candidate":candidate}, groups.get(dates[-1], {}), info


def basket(panel, frame, groups, *, etf, candidate, blocked, risk_budget):
    """A skipped slot remains cash. Shares of the original budget never increase."""
    row = frame.iloc[-1].replace([np.inf,-np.inf],np.nan).dropna()
    if len(row) < TOP:
        raise ValueError("当期可比排名不足")
    selected = row.sort_index().sort_values(ascending=False, kind="stable").head(TOP)
    returns = panel["close"].tail(61).pct_change(fill_method=None).iloc[1:]
    risk = returns.tail(20).std() * math.sqrt(252)
    corr = returns.corr(min_periods=40)
    accepted, picks = [], []
    for sym, value in selected.items():
        weight = 1/TOP
        reasons = []
        if sym in blocked:
            weight = 0.
            reasons.append("基本面风险或资料未核实")
        if candidate:
            v = float(risk[sym])
            if not math.isfinite(v) or v <= 0 or returns[sym].count() < 40:
                weight = 0.
                reasons.append("波动样本不足")
            else:
                # Annual volatility and a 2-sigma loss budget per sleeve.
                weight = min(weight, weight*.18/v, risk_budget/max(.04, 2*v/math.sqrt(252)))
                if weight < 1/TOP:
                    reasons.append("波动与单笔风险预算")
            if not etf and not groups.get(sym):
                weight *= .5
                reasons.append("行业不明")
            elif not etf and any(groups.get(s)==groups[sym] for s in accepted):
                weight *= .5
                reasons.append("同业集中")
            if any(pd.isna(corr.at[sym,s]) or corr.at[sym,s] >= .75 for s in accepted):
                weight *= .5
                reasons.append("高相关或相关样本不足")
        if weight:
            accepted.append(sym)
        picks.append(dict(symbol=sym, score=float(value), cost=panel["cost_rate"][sym],
                          limit=bt._limit_up_threshold(sym), fraction=float(weight), reasons=reasons))
    return picks


def exit_reason(close, entry, age, percentile):
    """A close can only schedule an exit for a later tradable open."""
    if len(close) < 21 or not np.isfinite(close[-21:]).all() or not entry > 0:
        return None
    last = close[-1]
    if last <= entry*.95:
        return "风险止损"
    if last < entry and last < close[-20:].mean() and percentile is not None and percentile <= .25:
        return "趋势与排名走弱"
    if age >= 4 and last <= entry and last < close[-5:].mean():
        return "时间退出"
    if last > entry and last < close[-age:].max()*.97:
        return "盈利回撤"
    return None
