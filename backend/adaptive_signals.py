"""P20 shadow signals. No trade permissions, future labels or tuning on the P19 holdout."""
from datetime import datetime
import hashlib

import numpy as np
import pandas as pd

from . import ensemble_lab as fusion, strategy_lab as lab, exposure_lab as risk
from . import backtest_engine as bt
from .fundamentals_store import observed_industries
from .trading_calendar import CST
from .validation_gate import compute_fast_rank_ic

HORIZONS = (1, 5, 10)
EXPERTS = fusion.EXPERTS


def route(history, states, current):
    """Estimate expert health from matured observations only. Rebuild on each decision."""
    weights, statuses = [], []
    for col in history.T:
        good = np.isfinite(col)
        series = col[good]
        local = col[good & (states == current)]
        status, weight = "样本不足", 0.
        if len(series) >= 60:
            # Require two consecutive negative blocks to sleep, two positive to wake.
            blocks = series[-(len(series)//20)*20:].reshape(-1, 20).mean(axis=1)
            asleep = False
            for a, b in zip(blocks, blocks[1:]):
                if max(a, b) < 0:
                    asleep = True
                elif min(a, b) > 0:
                    asleep = False
            recent = series[-60:]
            edge = recent.mean()
            if len(local) >= 20:
                edge = .6*edge + .4*local.mean()
            weak = edge <= 0 or blocks[-1] < 0
            status = "休眠" if asleep else "降权" if weak else "参与"
            weight = 0. if asleep else (.25 if weak else 1.) * np.exp(
                np.clip(2*edge/(recent.std()+.05), -1., 1.))
        weights.append(weight)
        statuses.append(status)
    weights = np.array(weights, dtype=float)
    if weights.sum():
        weights /= weights.sum()
    return weights, statuses


def _votes(panel, scores, states):
    """Same expert predictions, scored independently against three realized horizons."""
    dates = panel["dates"]
    ranks = pd.concat({k:scores[k].iloc[-1].rank(pct=True) for k in EXPERTS}, axis=1)
    details, votes = {}, {}
    for h in HORIZONS:
        stop = len(dates) - 1 - h
        train = dates[stop-120:stop]
        target = panel["open"].shift(-1-h) / panel["next_open"] - 1
        history = np.column_stack([compute_fast_rank_ic(scores[k].loc[train], target.loc[train])
                                    .reindex(train) for k in EXPERTS])
        weights, statuses = route(history, states[stop-120:stop], states[-1])
        details[str(h)] = dict(weights=dict(zip(EXPERTS, (weights*100).round(2).tolist())),
                               status=dict(zip(EXPERTS, statuses)), last_label=str(train[-1].date()))
        if weights.sum():
            votes[h] = ranks @ weights
    return details, votes


def _snapshot(panel, scores, signal, day, digest):
    picks = lab._basket({"model":scores}, panel, -1)["model"]
    return dict(day=day, picks=picks, pool_size=len(panel["symbols"]), input_hash=digest, risk=signal,
                ranks={s:float(v) for s,v in scores.iloc[-1].items() if np.isfinite(v)})


def generate(frames, factors, day, etf):
    panel = bt._build_panel(frames, {s:dict(is_etf=etf) for s in frames}, 5)
    dates = panel["dates"]
    if len(dates) < 320 or str(dates[-1].date()) != day:
        raise ValueError("缺少 320 日共同样本或今日行情")
    industries = {} if etf else observed_industries(list(frames), dates, asof=datetime.now(CST))
    active, _, mats, ics, coverage = lab._prepare_factors(panel, factors, industries=industries)
    code_names = {hashlib.sha256(f["code"].encode()).hexdigest():f["name"] for f in active}
    states = fusion._states(panel).to_numpy()
    start = len(dates)-141
    scores, _ = fusion._rolling_experts(panel, mats, ics, [code_names[k] for k in mats], states, start, 5)
    base, _, _, _ = fusion._blend(scores, panel, states, start, 5)
    details, votes = _votes(panel, scores, states)
    signal = risk._signals(panel["close"], states)[-1]
    if signal["volatility"] is None or signal["breadth"] is None:
        raise ValueError("影子策略缺少市场风险输入")
    digest = hashlib.sha256()
    for name, data in frames.items():
        digest.update(name.encode())
        digest.update(pd.util.hash_pandas_object(data, index=False).values.tobytes())
    reference = _snapshot(panel, base, signal, day, digest.hexdigest())
    # Stay in cash when any horizon lacks a usable expert. Never silently replace it.
    ready = len(votes) == len(HORIZONS)
    adapted = base.tail(1).copy()
    if ready:
        adapted.iloc[-1] = (.25*votes[1] + .5*votes[5] + .25*votes[10]).to_numpy()
    candidate = _snapshot(panel, adapted, dict(signal), day, digest.hexdigest())
    symbols = [item["symbol"] for item in candidate["picks"]]
    cap = signal["cap"]
    reasons = [signal["reason"]]
    if not ready:
        cap = 0.
        reasons.append("有周期无有效模型，保留现金")
    else:
        confirmations = sum(all(votes[h][s] > .5 for h in HORIZONS) for s in symbols)
        cap *= confirmations/len(symbols)
        reasons.append(f"三周期共同看好 {confirmations}/{len(symbols)}")
        if sum(v == "参与" for v in details["5"]["status"].values()) < 2:
            cap *= .5
            reasons.append("健康模型不足两个，预算减半")
    if not etf:
        groups = industries.get(dates[-1], {})
        if any(s not in groups for s in symbols) or max(
                sum(groups[s] == g for s in symbols) for g in set(groups.values())) > 2:
            cap *= .5
            reasons.append("行业缺失或集中，预算减半")
    candidate["risk"].update(cap=float(cap), reason=" · ".join(reasons))
    return reference, candidate, dict(coverage=coverage, bars=len(dates), experts=details,
        regime=fusion.STATES[states[-1]], reason=candidate["risk"]["reason"], ready=ready)
