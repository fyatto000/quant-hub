"""Research-only rolling ensemble. Does not write account, factor or paired strategy state."""
from collections import Counter
import hashlib
from typing import NamedTuple

import numpy as np
import pandas as pd

from . import backtest_engine as bt, strategy_lab as lab
from .exposure_lab import evaluate_exposure, start_sensitivity
from .factor_engine import list_factors
from .research_history import load_history
from .validation_gate import compute_fast_rank_ic

TRAIN = 252
REFIT = 20
EXPERTS = ("icir", "prism_moe", "lgbm")
LABELS = {**lab.MODELS, "equal": "滚动等权", "ensemble": "状态融合"}
STATES = {"trend_bull": "上行", "overheat": "过热", "choppy_neutral": "震荡",
          "defense_bear": "防御", "stress": "高波动回落"}


def _states(panel):
    labels = bt._classify_panel_regimes(panel).copy()
    daily = panel["close"].pct_change(fill_method=None).mean(axis=1)
    vol = daily.rolling(20).std()
    threshold = vol.shift().rolling(120, min_periods=60).quantile(.8)
    labels[(vol > threshold) & (daily.rolling(5).sum() < 0)] = "stress"
    return labels


def _redundancy(a, b):
    # Inputs are already cross-sectional ranks. Measure dependence on the
    # intersection each day, without treating missing symbols as tied zeros.
    valid = np.isfinite(a) & np.isfinite(b)
    counts = valid.sum(axis=1)
    def center(x):
        filled = np.where(valid, x, 0.)
        means = filled.sum(axis=1) / np.maximum(counts, 1)
        return np.where(valid, x - means[:, None], 0.)

    x, y = center(a), center(b)
    scale = np.sqrt((x*x).sum(axis=1) * (y*y).sum(axis=1))
    ok = (counts >= 6) & (scale > 1e-10)
    if ok.sum() < 30:
        return None
    return float(np.mean(np.abs((x*y).sum(axis=1)[ok] / scale[ok])))


def _select_features(x, ic, names):
    # Ranking and pruning both end on the last matured signal date.
    priority = []
    dropped = []
    for j, name in enumerate(names):
        values = ic[:, j]
        finite = values[np.isfinite(values)]
        reason = None
        if len(finite) < 60 or np.isfinite(x[-60:, :, j]).mean() < .6:
            reason = "覆盖不足"
        elif bt.factor_evidence(finite)["status"] == "weak":
            reason = "连续衰减"
        if reason:
            dropped.append({"name": name, "reason": reason})
            continue
        strength = float(finite.mean() / (finite.std() + .05))
        priority.append((-strength, name, j))
    keep = []
    for _, name, j in sorted(priority):
        for k in keep:
            corr = _redundancy(x[-60:, :, j], x[-60:, :, k])
            if corr is not None and corr >= .80:
                dropped.append({"name": name, "reason": "高度相关", "with": names[k], "corr": round(corr, 3)})
                break
        else:
            keep.append(j)
    if not keep:
        raise ValueError("该训练窗口无可用因子，停止融合验证")
    return keep, dropped


def _rolling_experts(panel, mats, ics, names, states, start, horizon):
    dates, symbols = panel["dates"], panel["symbols"]
    x = np.stack([m.to_numpy(dtype=float) for m in mats.values()], axis=2)
    ic = np.column_stack([ics[k].reindex(dates).to_numpy(dtype=float) for k in mats])
    y = panel["net_fwd"].to_numpy(dtype=float)
    result = {key: np.full(y.shape, np.nan) for key in EXPERTS}
    info = []
    for first in range(start, len(dates), REFIT):
        stop = first - horizon
        begin = max(0, stop - TRAIN)
        end = min(len(dates), first + REFIT)
        keep, dropped = _select_features(x[begin:stop], ic[begin:stop], names)
        train_x = x[begin:stop][:, :, keep]
        train_y = y[begin:stop]
        valid = np.isfinite(train_y) & np.isfinite(train_x).any(axis=2)
        if valid.sum() < 150:
            raise ValueError("滚动训练有效样本不足")
        mdl = bt._new_lgbm(n_jobs=2)
        mdl.fit(np.nan_to_num(train_x[valid]), train_y[valid])
        future_x = x[first:end][:, :, keep]
        eligible = np.isfinite(future_x).any(axis=2)
        if eligible.any():
            result["lgbm"][first:end][eligible] = mdl.booster_.predict(
                np.nan_to_num(future_x[eligible]), num_threads=2)
        info.append({"date": str(dates[first].date()), "first_train": str(dates[begin].date()),
                     "last_train": str(dates[stop-1].date()), "train_rows": int(valid.sum()),
                     "kept": [names[k] for k in keep], "dropped": dropped})
        arrays = [x[:, :, k] for k in keep]
        for t in range(first, end):
            right = t - horizon
            left = max(0, right - TRAIN)
            history = ic[left:right][:, keep]
            w = bt._compute_causal_icir_weights_arr(history)
            local = history[states[left:right] == states[t]]
            route = w
            if len(local) >= 20:
                alpha = min(.65, len(local) / 100.)
                routed = (1 - alpha) * w + alpha * bt._compute_causal_icir_weights_arr(local)
                routed[[bt.factor_evidence(col)["status"] == "weak" for col in history.T]] = 0.
                if routed.sum() > 0:
                    route = bt._cap_positive(routed / routed.sum())
            result["icir"][t] = bt._combine_norm_mats_row(arrays, t, w)
            result["prism_moe"][t] = bt._combine_norm_mats_row(arrays, t, route)
    return {k: pd.DataFrame(v, index=dates, columns=symbols) for k, v in result.items()}, info


def _mix_weights(history, regimes, current):
    valid = np.isfinite(history).all(axis=1)
    common = history[valid]
    similar = history[valid & (regimes == current)]
    if len(common) < 40:
        return np.full(3, 1/3), len(similar)
    def strength(values):
        return values.mean(axis=0) / (values.std(axis=0) + .05)
    signal = strength(common)
    if len(similar) >= 20:
        alpha = min(.6, len(similar)/100.)
        signal = (1 - alpha) * signal + alpha * strength(similar)
    raw = np.exp(np.clip(signal * 2., -2., 2.))
    # Shrink halfway to equal weight so a single expert cannot dominate.
    return .5 * raw / raw.sum() + 1/6, len(similar)


def _blend(scores, panel, states, start, horizon):
    dates = panel["dates"]
    ranks = np.stack([scores[k].rank(axis=1, pct=True).to_numpy() for k in EXPERTS], axis=2)
    ic = np.column_stack([compute_fast_rank_ic(scores[k], panel["net_fwd"]).reindex(dates) for k in EXPERTS])
    mix = np.full(ranks.shape[:2], np.nan)
    for t in range(start, len(dates)):
        stop = t - horizon
        begin = max(start, stop - 120)
        weights, similar = _mix_weights(ic[begin:stop], states[begin:stop], states[t])
        mix[t] = ranks[t] @ weights
    return (pd.DataFrame(mix, index=dates, columns=panel["symbols"]),
            pd.DataFrame(ranks.mean(axis=2), index=dates, columns=panel["symbols"]), weights, similar)


def _paired_periods(panel, scores, states, horizon, *, holdout_offset=None):
    """Disjoint periods with a common execution rule. Never replace a failed pick."""
    dates = panel["dates"]
    split, holdout = int(.55*len(dates)), int(.80*len(dates))
    periods = []
    gaps = []
    ranges = [("oos", split, holdout), ("holdout", holdout, len(dates))]
    if holdout_offset is not None:
        ranges = [("holdout", holdout + holdout_offset, len(dates))]
    for segment, first, end in ranges:
        for g in range(first, end - horizon - 1, horizon + 1):
            try:
                baskets = lab._basket(scores, panel, g)
                returns = lab._returns(panel, baskets, dates[g], dates[g+1], dates[g+1+horizon])
            except ValueError as exc:
                gaps.append({"day": str(dates[g].date()), "reason": str(exc), "segment": segment})
                continue
            periods.append({"segment": segment, "state": states[g], "returns": returns,
                            "index": g, "picks": baskets["ensemble"]})
    if not periods and holdout_offset is None:
        raise ValueError("没有可共同结算的回放期次")

    return periods, gaps


def _matched(panel, scores, states, horizon, *, paired=None):
    periods, gaps = paired if paired is not None else _paired_periods(panel, scores, states, horizon)

    def summary(rows, model):
        if not rows:
            return None
        return round(lab._compound(p["returns"][model] for p in rows), 3)
    segments = {k: [p for p in periods if p["segment"] == k] for k in ("oos","holdout")}
    by_state = []
    for key, label in STATES.items():
        rows = [p for p in periods if p["state"] == key]
        if rows:
            delta = [(p["returns"]["ensemble"]-p["returns"]["equal"])*100 for p in rows]
            by_state.append({"label": label, "n": len(rows), "wins": sum(d > 1e-9 for d in delta),
                             "gap": round(sum(delta)/len(rows), 3)})
    returns = {k: {segment: summary(rows, k) for segment, rows in segments.items()} for k in scores}
    for model, row in returns.items():
        hold = [p["returns"][model] for p in segments["holdout"]]
        nav = np.cumprod([1., *(1 + x for x in hold)])
        row["drawdown"] = round(float((nav / np.maximum.accumulate(nav) - 1).min()) * 100, 3) if hold else None
        row["positive"] = sum(x > 0 for x in hold)
    return returns, {k: len(v) for k, v in segments.items()}, gaps, by_state


def _evaluate(panel, scores, states, horizon):
    periods, gaps = _paired_periods(panel, scores, states, horizon)
    paired, counts, gaps, by_state = _matched(panel, scores, states, horizon, paired=(periods, gaps))
    exposure = evaluate_exposure(panel, states, periods, horizon, gaps)
    shifts = [_paired_periods(panel, scores, states, horizon, holdout_offset=d) for d in range(horizon + 1)]
    exposure["sensitivity"] = start_sensitivity(panel, states, shifts, horizon)
    rows = []
    trials = max(len(scores), len(list_factors()))
    for key, score in scores.items():
        row = {"id": key, "label": LABELS[key], **paired[key]}
        try:
            metrics, _ = bt._evaluate_score_three_vaults(
                score, panel, horizon, lab.TOP, n_trials=trials, n_perms=200)
        except ValueError as exc:
            if "退出行情" not in str(exc):
                raise
            row.update(grade="待核验", passed=False, reasons=[str(exc)])
        else:
            gate = metrics["validation_gate"]
            row.update(grade=gate["grade"], passed=gate["passed"], reasons=gate["reasons"],
                       gate=gate, icir=metrics["oos_icir"], excess=metrics["oos_excess_ann_return_pct"],
                       holdout_excess=metrics["holdout_excess_ann_return_pct"],
                       ic=metrics["oos_rank_ic"], holdout_ic=metrics["holdout_rank_ic"],
                       p=metrics["perm_p_value"], dsr=metrics["dsr_prob"],
                       windows=metrics["validation_windows"])
        rows.append(row)
    # Fixed candidate. No winner selection or tuning on the holdout.
    delta = {}
    for segment in counts:
        delta[segment] = (round(paired["ensemble"][segment]-paired["equal"][segment], 3)
                          if counts[segment] else None)
    return {"rows": rows, "counts": counts, "gaps": gaps, "by_state": by_state,
            "delta": delta, "trials": trials, "exposure": exposure}


class _Fusion(NamedTuple):
    start: int
    active: list
    seeds: dict
    current: dict
    ics: dict
    coverage: dict
    states: np.ndarray
    refits: list
    blend: pd.DataFrame
    equal: pd.DataFrame
    weights: np.ndarray
    similar: int


def _fusion(panel, horizon, factors=None):
    dates = panel["dates"]
    start = int(.55 * len(dates))
    warmup = start - 140
    if warmup - horizon < 150:
        raise ValueError("共同历史过短，不能完成预热与滚动训练")
    active, seeds, current, ics, coverage = lab._prepare_factors(panel, factors)
    code_names = {hashlib.sha256(f["code"].encode()).hexdigest(): f["name"] for f in active}
    names = [code_names[k] for k in current]
    states = _states(panel).to_numpy()
    experts, refits = _rolling_experts(panel, current, ics, names, states, warmup, horizon)
    blend, equal, weights, similar = _blend(experts, panel, states, warmup, horizon)
    return _Fusion(start, active, seeds, current, ics, coverage, states, refits, blend, equal, weights, similar)


def run_experiment(pool="ashare_peer", horizon=5, *, _frames=None):
    if pool not in ("ashare_core", "ashare_peer") or horizon not in (5, 10):
        raise ValueError("仅支持核心池、同业扩展池及 5 / 10 日周期")
    if not lab._LOCK.acquire(blocking=False):
        raise ValueError("策略实验运行中，请稍后重试")
    try:
        frames = load_history(pool) if _frames is None else _frames
        panel = bt._build_panel(frames, {}, horizon)
        dates = panel["dates"]
        (start, active, seeds, current, ics, coverage, states, refits,
         blend, equal, weights, similar) = _fusion(panel, horizon)
        scores = {}
        scores["seed"], _ = bt._build_icir_scores(seeds, ics, panel, start, horizon, score_training=False, adaptive=False)
        scores["icir"], _ = bt._build_icir_scores(current, ics, panel, start, horizon, score_training=False)
        scores["prism_moe"], *_ = bt._build_prism_moe_scores(
            current, ics, panel, start, horizon, use_cached_sentiment=False, score_training=False)
        scores["lgbm"], _ = bt._build_lgbm_walk_forward_scores(current, panel, start, horizon, n_jobs=2)
        scores.update(equal=equal, ensemble=blend)
        result = _evaluate(panel, scores, states, horizon)
        return {**result, "pool": pool, "horizon": horizon, "size": len(frames),
                "dates": len(dates), "from": str(dates[0].date()), "asof": str(dates[-1].date()),
                "state": STATES[states[-1]], "similar": similar, "coverage": coverage,
                "sources": dict(Counter(d["provider"].iloc[0] for d in frames.values())),
                "weight_pct": dict(zip(EXPERTS, bt._display_weight_pct(weights))),
                "factor_count": len(active), "unique_count": len(current), "refits": refits,
                "window": TRAIN, "refit_step": REFIT, "research_only": True}
    finally:
        lab._LOCK.release()
