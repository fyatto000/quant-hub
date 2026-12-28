from __future__ import annotations

import hashlib
import math
import sqlite3
from contextlib import closing
from typing import Any, TYPE_CHECKING

import numpy as np
import pandas as pd

if TYPE_CHECKING:
    from lightgbm import LGBMRegressor

from .config import DB_PATH
from .trading_halts import resumed_exit
from .factor_engine import (
    execute_factor_safe,
    get_active_factors,
    list_factors,
    update_factor_metrics,
    verify_no_lookahead,
)
from .fundamentals_store import point_in_time_fundamentals
from .quant_universe import POOLS, load_pool_frames
from .strategy_policy import (
    PortfolioPolicy,
    REGIME_LABELS,
    evaluate_holding_exit,
    map_sentiment_cycle_to_regime,
)
from .validation_gate import (
    compute_deflated_sharpe,
    compute_fast_rank_ic,
    run_permutation_test,
)
from .gate_policy import evaluate_research_gate, overlap_p_value


def _clean_num(val: Any, digits: int = 4) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return round(f, digits)


def sanitize_json(obj: Any) -> Any:
    if isinstance(obj, bool):
        return obj
    if isinstance(obj, np.bool_):
        return bool(obj)
    if isinstance(obj, dict):
        return {k: sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [sanitize_json(v) for v in obj]
    if isinstance(obj, (np.floating, float)):
        return float(obj) if math.isfinite(float(obj)) else None
    if isinstance(obj, (np.integer, int)):
        return int(obj)
    return obj


def _limit_up_threshold(canonical_key: str) -> float:
    code = canonical_key.split(":")[-1]
    if code.startswith(("300", "301", "688", "689", "588")) or code == "159915":
        return 1.195
    return 1.095


def _locked_down_opens(open_df: pd.DataFrame, close_df: pd.DataFrame) -> pd.DataFrame:
    """Opens at the estimated daily limit-down, where a holder cannot expect a fill."""
    floor = {sym: 2.0 - _limit_up_threshold(sym) for sym in open_df.columns}
    return open_df <= close_df.ffill().shift(1) * pd.Series(floor) + 1e-9


def _build_panel(
    frames: dict[str, pd.DataFrame],
    meta: dict[str, dict[str, Any]],
    rebalance_days: int,
) -> dict[str, Any]:
    symbols = list(frames.keys())
    all_dates_set: set[pd.Timestamp] = set()
    norm_frames: dict[str, pd.DataFrame] = {}

    for sym, df in frames.items():
        d = df.copy()
        d["date"] = pd.to_datetime(d["date"]).dt.tz_localize(None).dt.normalize()
        d = d.sort_values("date").drop_duplicates(subset=["date"], keep="last").reset_index(drop=True)
        norm_frames[sym] = d
        all_dates_set.update(d["date"].tolist())

    all_dates = sorted(all_dates_set)
    idx = pd.DatetimeIndex(all_dates)

    open_df = pd.DataFrame(index=idx, columns=symbols, dtype="float64")
    close_df = pd.DataFrame(index=idx, columns=symbols, dtype="float64")
    for sym, d in norm_frames.items():
        s = d.set_index("date")
        open_df[sym] = s["open"]
        close_df[sym] = s["close"]

    min_valid = max(5, int(len(symbols) * 0.6))
    valid_mask = close_df.notna().sum(axis=1) >= min_valid
    idx = idx[valid_mask]
    open_df = open_df.loc[idx]
    close_df = close_df.loc[idx]

    if len(idx) < max(60, rebalance_days + 40):
        raise ValueError(f"有效共同交易日不足 ({len(idx)} 天)，无法开展严谨 Walk-Forward 回测")

    next_open = open_df.shift(-1)
    exit_open = open_df.shift(-1 - rebalance_days)
    gross_fwd = exit_open / next_open - 1.0

    # Unbuyable filter: next trading day open already hits A-share daily limit-up
    unbuyable_df = pd.DataFrame(False, index=idx, columns=symbols)
    cost_rate: dict[str, float] = {}
    is_etf_map: dict[str, bool] = {}
    for sym in symbols:
        thresh = _limit_up_threshold(sym)
        unbuyable_df[sym] = next_open[sym] >= (close_df[sym] * thresh)
        is_etf = bool((meta.get(sym) or {}).get("is_etf", False))
        is_etf_map[sym] = is_etf
        # Commission 0.025% + Slippage 0.1% each way; Stock stamp duty 0.05% on sell
        cost_rate[sym] = 0.0025 if is_etf else 0.0030

    net_fwd = gross_fwd.copy()
    for sym in symbols:
        c_rt = cost_rate[sym]
        net_fwd[sym] = (exit_open[sym] * (1.0 - c_rt * 0.5)) / (next_open[sym] * (1.0 + c_rt * 0.5)) - 1.0

    return {
        "dates": idx,
        "symbols": symbols,
        "frames": norm_frames,
        "open": open_df,
        "close": close_df,
        "next_open": next_open,
        "exit_open": exit_open,
        "gross_fwd": gross_fwd,
        "net_fwd": net_fwd,
        "unbuyable": unbuyable_df,
        "locked_down": _locked_down_opens(open_df, close_df),
        "cost_rate": cost_rate,
        "is_etf_map": is_etf_map,
    }


def _compute_factor_matrix(code: str, panel: dict[str, Any]) -> pd.DataFrame:
    idx = panel["dates"]
    symbols = panel["symbols"]
    mat = pd.DataFrame(index=idx, columns=symbols, dtype="float64")
    for sym in symbols:
        d = panel["frames"][sym]
        ser = execute_factor_safe(code, d)
        aligned = pd.Series(ser.to_numpy(dtype="float64"), index=pd.DatetimeIndex(d["date"]))
        mat[sym] = aligned.reindex(idx)
    return mat


def _calc_rank_ic_series(score_df: pd.DataFrame, target_df: pd.DataFrame) -> pd.Series:
    return compute_fast_rank_ic(score_df, target_df)


def _simulate_slice_portfolio(
    score_df: pd.DataFrame,
    panel: dict[str, Any],
    start_idx: int,
    end_idx: int,
    rebalance_days: int,
    top_k: int,
    *,
    holdout_date_str: str | None = None,
    policy: PortfolioPolicy | None = None,
    regime_series: pd.Series | None = None,
) -> tuple[dict[str, Any], list[float]]:
    dates = panel["dates"]
    next_open = panel["next_open"]
    exit_open = panel["exit_open"]
    open_df = panel["open"]
    close_df = panel["close"]
    unbuyable = panel["unbuyable"]
    cost_rate = panel["cost_rate"]
    locked = panel.get("locked_down")
    if locked is None:
        locked = _locked_down_opens(open_df, close_df)

    s_idx = max(0, min(start_idx, len(dates) - 1))
    e_idx = max(s_idx + 1, min(end_idx, len(dates)))

    strat_nav = 1.0
    bench_nav = 1.0
    curve_dates: list[str] = [dates[s_idx].strftime("%Y-%m-%d")]
    curve_strat: list[float] = [1.0]
    curve_bench: list[float] = [1.0]

    period_returns: list[float] = []
    bench_returns: list[float] = []
    turnovers: list[float] = []
    prev_picks: set[str] = set()
    prev_weights: dict[str, float] = {}
    holdings_state: dict[str, dict[str, float]] = {}
    is_etf_map: dict[str, bool] = panel.get("is_etf_map") or {}

    stop_loss_triggers = 0
    trailing_stop_triggers = 0
    take_profit_triggers = 0
    buffer_rotations = 0
    dead_money_exits = 0
    fund_checks = fund_known = fund_exits = 0
    held_through_count = 0
    anti_chase_filtered = 0
    locked_exits = 0

    g = s_idx
    total_bars = 0
    deferred = []
    while g + 1 + rebalance_days < e_idx:
        sig_dt = dates[g]
        planned = exit_idx = g + 1 + rebalance_days
        exit_dt = dates[planned]

        scores = score_df.loc[sig_dt].dropna()
        # Lock ranks before observing trade prices. Blocked slots stay cash.
        candidates = scores.sort_index().sort_values(ascending=False, kind="stable")

        def can_fill(sym):
            px = next_open.at[sig_dt, sym]
            return np.isfinite(px) and px > 0 and not unbuyable.at[sig_dt, sym]

        exits = exit_open.loc[sig_dt]
        if policy is None:
            picked = [s for s in candidates.index[:top_k] if can_fill(s)]
            for sym in picked:
                px = exits[sym]
                if np.isfinite(px) and px > 0:
                    if not locked.at[exit_dt, sym]:
                        continue
                    # Limit-down open. Wait for the first open that can be sold inside this slice.
                    actual = next((k for k in range(planned + 1, e_idx) if not locked.iloc[k][sym]
                                   and np.isfinite(open_df.iloc[k][sym]) and open_df.iloc[k][sym] > 0), None)
                    locked_exits += 1
                    if actual is None:
                        actual = e_idx - 1  # Mark at the last close. No sale is assumed.
                        fill = float(close_df[sym].iloc[:e_idx].ffill().iloc[-1])
                    else:
                        fill = float(open_df.iloc[actual][sym])
                    if exit_idx == planned:
                        exits = exits.copy()
                    exits[sym] = fill
                    exit_idx = max(exit_idx, actual)
                    deferred.append(dict(symbol=sym, planned=str(exit_dt.date()), actual=str(dates[actual].date()),
                                         price=fill, reason="limit_down"))
                    continue
                if not pd.isna(px):
                    raise ValueError(f"回测入选标的 {sym} {exit_dt.date()} 缺少退出行情，价格异常")
                actual, fill = resumed_exit(panel, sym, planned, e_idx, _limit_up_threshold(sym))
                if exit_idx == planned:
                    exits = exits.copy()  # Keep fixed-horizon IC labels and other portfolios intact.
                exits[sym] = fill
                exit_idx = max(exit_idx, actual)
                deferred.append(dict(symbol=sym, planned=str(exit_dt.date()),
                                     actual=str(dates[actual].date()), price=fill))

        # Compare with the whole universe over the same elapsed time.
        bench_exit = exits if exit_idx == planned else open_df.iloc[exit_idx]
        bench_valid = next_open.loc[sig_dt].notna() & bench_exit.notna()
        if int(bench_valid.sum()) > 0:
            b_ret = float((bench_exit[bench_valid] / next_open.loc[sig_dt, bench_valid] - 1.0).mean())
        else:
            b_ret = 0.0

        if policy is None:
            if picked:
                curr_set = set(picked)
                if not prev_picks:
                    turnover = 1.0
                else:
                    turnover = len(curr_set - prev_picks) / max(1, len(curr_set))
                gross_r = float((exits[picked] / next_open.loc[sig_dt, picked] - 1.0).mean())
                avg_cost = float(np.mean([cost_rate[s] for s in picked]))
                s_ret = (gross_r - turnover * avg_cost) * (len(picked) / top_k)
                # Non-halted slots exit on time and wait in cash. Do not spend
                # frozen capital or discount turnover on the following restart.
                prev_picks = curr_set if exit_idx == planned else set()
            else:
                prev_picks = set()
                turnover = 0.0
                s_ret = 0.0
        else:
            rank_cutoff = max(6, top_k + policy.rank_buffer)
            deep_rank_cutoff = max(10, top_k + policy.deep_rank_buffer)
            sorted_scores = scores.sort_values(ascending=False)
            rank_lookup = {s: idx_r for idx_r, s in enumerate(sorted_scores.index, start=1)}
            top_rank_set = set(sorted_scores.index[:rank_cutoff])
            cur_regime = (
                str(regime_series.loc[sig_dt])
                if (regime_series is not None and sig_dt in regime_series.index)
                else None
            )
            kept_weights: dict[str, float] = {}
            next_state: dict[str, dict[str, float]] = {}
            exited_this_bar: set[str] = set()
            unit_w = 1.0 / max(1, top_k)

            for sym, st in list(holdings_state.items()):
                entry_px = float(st["entry_price"])
                peak_px = float(st["peak_price"])
                h_days = int(st["hold_days"])
                px_in = next_open.loc[sig_dt, sym] if sym in next_open.columns else np.nan
                if not np.isfinite(px_in) or px_in <= 0 or entry_px <= 0:
                    raise ValueError("回测持仓缺少开盘行情，无法验证")
                px_in_f = float(px_in)
                peak_px = max(peak_px, entry_px, px_in_f)
                pnl_pct = (px_in_f / entry_px - 1.0) * 100.0
                peak_pnl_pct = (peak_px / entry_px - 1.0) * 100.0
                dd_from_peak_pct = max(0.0, (1.0 - px_in_f / peak_px) * 100.0) if peak_px > 0 else 0.0
                f_rank = rank_lookup.get(sym)
                f_score = float(sorted_scores.loc[sym]) if sym in sorted_scores.index else None

                flags = panel.get("fundamental_risk_at", {}).get(sig_dt, {})
                if not is_etf_map.get(sym, False):
                    fund_checks += 1
                    fund_known += int(sym in flags)
                action, _sell_frac, reason = evaluate_holding_exit(
                    pnl_pct,
                    sym in top_rank_set,
                    policy,
                    rank_cutoff=rank_cutoff,
                    is_etf=bool(is_etf_map.get(sym, False)),
                    peak_pnl_pct=peak_pnl_pct,
                    drawdown_from_peak_pct=dd_from_peak_pct,
                    regime=cur_regime,
                    factor_rank=f_rank,
                    deep_rank_cutoff=deep_rank_cutoff,
                    factor_score=f_score,
                    hold_days=h_days,
                    has_fundamental_risk=flags.get(sym, False),
                    rank_available=f_rank is not None,
                )
                if action != "hold" and locked.at[dates[g + 1], sym]:
                    action = "hold"  # The order cannot fill at a limit-down open. Decide again next time.
                    locked_exits += 1
                if action == "sell_full":
                    exited_this_bar.add(sym)
                    if "[L1硬止损]" in reason:
                        stop_loss_triggers += 1
                    elif "[L2基本面排雷]" in reason:
                        fund_exits += 1
                    elif "[L3移动止盈]" in reason:
                        trailing_stop_triggers += 1
                    elif "[L5滞涨清理]" in reason:
                        dead_money_exits += 1
                    elif "[L5" in reason:
                        buffer_rotations += 1
                    continue
                if action == "sell_half":
                    if "[L3移动止盈]" in reason:
                        trailing_stop_triggers += 1
                    elif "[L4目标止盈]" in reason:
                        take_profit_triggers += 1
                    else:
                        buffer_rotations += 1
                    prev_w = prev_weights.get(sym, unit_w)
                    kept_weights[sym] = min(unit_w, max(0.0, prev_w * 0.5))
                    next_state[sym] = {"entry_price": entry_px, "peak_price": peak_px, "hold_days": h_days}
                else:
                    kept_weights[sym] = min(unit_w, prev_weights.get(sym, unit_w))
                    next_state[sym] = {"entry_price": entry_px, "peak_price": peak_px, "hold_days": h_days}
                    held_through_count += 1

            is_overheat = cur_regime == "overheat"

            new_weights = dict(kept_weights)
            rem_w = max(0.0, 1.0 - sum(new_weights.values()))
            available_slots = top_k - len(new_weights)
            for sym in candidates.index:
                if rem_w < 1e-4 or available_slots <= 0:
                    break
                if sym in new_weights or sym in exited_this_bar:
                    continue
                if is_overheat and g >= 5:
                    c_now = close_df.iloc[g][sym]
                    c_prev5 = close_df.iloc[g - 5][sym]
                    if pd.notna(c_now) and pd.notna(c_prev5) and float(c_prev5) > 0:
                        ret5_pct = (float(c_now) / float(c_prev5) - 1.0) * 100.0
                        if ret5_pct > policy.anti_chase_5d_pct:
                            anti_chase_filtered += 1
                            continue
                available_slots -= 1
                if not can_fill(sym):
                    continue
                px_in = float(next_open.loc[sig_dt, sym])
                alloc = min(unit_w, rem_w)
                new_weights[sym] = alloc
                next_state[sym] = {"entry_price": px_in, "peak_price": px_in, "hold_days": 0}
                rem_w -= alloc

            total_w = sum(new_weights.values())
            if total_w > 1e-8:
                # Keep cash after a reduction. Normalizing would silently buy the sold half back.
                total_w = min(1.0, total_w)
                if not prev_weights:
                    turnover = total_w
                else:
                    all_syms = set(prev_weights) | set(new_weights)
                    cash_delta = abs(total_w - sum(prev_weights.values()))
                    turnover = 0.5 * (cash_delta + sum(
                        abs(new_weights.get(s, 0.0) - prev_weights.get(s, 0.0)) for s in all_syms
                    ))

                gross_r = 0.0
                surviving_state: dict[str, dict[str, float]] = {}
                surviving_weights: dict[str, float] = {}
                for sym, w in new_weights.items():
                    px_in = float(next_open.loc[sig_dt, sym])
                    px_out = float(exit_open.loc[sig_dt, sym])
                    st = next_state.get(sym) or {"entry_price": px_in, "peak_price": px_in, "hold_days": 0}
                    epx = float(st["entry_price"])
                    ppx = max(float(st["peak_price"]), px_in)
                    h_days = int(st["hold_days"])
                    sym_is_etf = bool(is_etf_map.get(sym, False))
                    eff_stop_pct = (
                        min(policy.stop_loss_pct, policy.etf_stop_loss_pct)
                        if sym_is_etf
                        else policy.stop_loss_pct
                    )
                    stop_floor = epx * (1.0 - eff_stop_pct / 100.0)
                    stopped_px: float | None = None
                    stopped_kind: str | None = None
                    pending_kind: str | None = None

                    for k in range(g + 1, min(g + 1 + rebalance_days, len(dates) - 1)):
                        if pending_kind is not None:  # Triggered earlier, still trying to sell.
                            o_next = open_df.iloc[k + 1][sym]
                            if pd.notna(o_next) and float(o_next) > 0 and not locked.iloc[k + 1][sym]:
                                stopped_px, stopped_kind = float(o_next), pending_kind
                                break
                            continue
                        c_k = close_df.iloc[k][sym]
                        if pd.isna(c_k):
                            continue
                        c_kf = float(c_k)
                        if c_kf > ppx:
                            ppx = c_kf
                        bar_regime = (
                            str(regime_series.iloc[k])
                            if (regime_series is not None and k < len(regime_series))
                            else cur_regime
                        )
                        is_tight = bar_regime in ("overheat", "defense_bear")
                        act_pct = policy.tight_trailing_activate_pct if is_tight else policy.trailing_activate_pct
                        dd_thr = policy.tight_trailing_drawdown_pct if is_tight else policy.trailing_drawdown_pct
                        hit_hard_sl = c_kf <= stop_floor
                        peak_gain = (ppx / epx - 1.0) * 100.0 if epx > 0 else 0.0
                        cur_dd = max(0.0, (1.0 - c_kf / ppx) * 100.0) if ppx > 0 else 0.0
                        hit_trailing = peak_gain >= act_pct and cur_dd >= dd_thr

                        if hit_hard_sl or hit_trailing:
                            o_next = open_df.iloc[k + 1][sym]
                            kind = "sl" if hit_hard_sl else "trail"
                            if pd.notna(o_next) and float(o_next) > 0 and not locked.iloc[k + 1][sym]:
                                stopped_px, stopped_kind = float(o_next), kind
                                break
                            pending_kind = kind
                            locked_exits += 1

                    if stopped_px is not None:
                        sym_ret = stopped_px / px_in - 1.0
                        if stopped_kind == "sl":
                            stop_loss_triggers += 1
                        else:
                            trailing_stop_triggers += 1
                    else:
                        if not np.isfinite(px_out) or px_out <= 0:
                            raise ValueError(f"回测持仓 {sym} {exit_dt.date()} 缺少退出行情，无法验证")
                        sym_ret = px_out / px_in - 1.0
                        surviving_state[sym] = {
                            "entry_price": epx,
                            "peak_price": max(ppx, px_out),
                            "hold_days": h_days + rebalance_days,
                        }
                        surviving_weights[sym] = w
                    gross_r += w * sym_ret

                # Turnover is already a share of the whole account, so the rate must not shrink with cash.
                avg_cost = float(sum(w * cost_rate[s] for s, w in new_weights.items())) / sum(new_weights.values())
                s_ret = gross_r - turnover * avg_cost
                prev_weights = surviving_weights
                holdings_state = surviving_state
            else:
                turnover = 0.0
                s_ret = 0.0
                prev_weights = {}
                holdings_state = {}

        strat_nav *= 1.0 + s_ret
        bench_nav *= 1.0 + b_ret
        period_returns.append(s_ret)
        bench_returns.append(b_ret)
        turnovers.append(turnover)
        elapsed = exit_idx - (g + 1)
        total_bars += elapsed

        curve_dates.append(dates[exit_idx].strftime("%Y-%m-%d"))
        curve_strat.append(round(strat_nav, 4))
        curve_bench.append(round(bench_nav, 4))
        g += elapsed

    if total_bars > 0 and strat_nav > 0 and bench_nav > 0:
        ann_factor = 252.0 / total_bars
        oos_ann = (strat_nav ** ann_factor - 1.0) * 100.0
        bench_ann = (bench_nav ** ann_factor - 1.0) * 100.0
        excess_ann = oos_ann - bench_ann
    else:
        oos_ann = 0.0
        bench_ann = 0.0
        excess_ann = 0.0

    if len(period_returns) >= 2 and np.std(period_returns) > 1e-10:
        mean_days = total_bars / len(period_returns)
        sharpe = float(np.mean(period_returns) / np.std(period_returns) * math.sqrt(252.0 / mean_days))
    else:
        sharpe = 0.0

    nav_arr = np.asarray(curve_strat, dtype="float64")
    peaks = np.maximum.accumulate(nav_arr)
    dd_arr = (nav_arr / np.maximum(peaks, 1e-8) - 1.0) * 100.0
    max_dd = float(np.min(dd_arr)) if len(dd_arr) else 0.0

    win_rate = float(np.mean([r > b for r, b in zip(period_returns, bench_returns)]) * 100.0) if period_returns else 0.0

    curve_obj: dict[str, Any] = {
        "dates": curve_dates,
        "strategy_nav": curve_strat,
        "benchmark_nav": curve_bench,
        "split_date": dates[s_idx].strftime("%Y-%m-%d"),
    }
    if deferred:
        curve_obj["deferred_exits"] = deferred
    if holdout_date_str:
        curve_obj["holdout_date"] = holdout_date_str

    stats = {
        "oos_periods": len(period_returns),
        "oos_ann_return_pct": _clean_num(oos_ann, 2) or 0.0,
        "oos_bench_ann_return_pct": _clean_num(bench_ann, 2) or 0.0,
        "oos_excess_ann_return_pct": _clean_num(excess_ann, 2) or 0.0,
        "oos_sharpe": _clean_num(sharpe, 2) or 0.0,
        "oos_max_dd_pct": _clean_num(max_dd, 2) or 0.0,
        "oos_beat_bench_pct": _clean_num(win_rate, 1) or 0.0,
        "avg_turnover_pct": _clean_num((np.mean(turnovers) * 100.0) if turnovers else 0.0, 1) or 0.0,
        "curve": curve_obj,
    }
    if policy is not None:
        stats["policy_parity"] = {
            "parity_version": "asof-v2",
            "fundamental_checks": fund_checks,
            "fundamental_known": fund_known,
            "fundamental_exits": fund_exits,
            "rebalance_mode": policy.rebalance_mode,
            "stop_loss_pct": policy.stop_loss_pct,
            "etf_stop_loss_pct": policy.etf_stop_loss_pct,
            "take_profit_pct": policy.take_profit_pct,
            "stop_loss_triggers": stop_loss_triggers,
            "trailing_stop_triggers": trailing_stop_triggers,
            "take_profit_triggers": take_profit_triggers,
            "buffer_rotations": buffer_rotations,
            "dead_money_exits": dead_money_exits,
            "held_through_count": held_through_count,
            "anti_chase_filtered": anti_chase_filtered,
            "locked_exits": locked_exits,
        }
    excess_returns = [r - b for r, b in zip(period_returns, bench_returns)]
    return stats, excess_returns


def _simulate_oos_portfolio(
    score_df: pd.DataFrame,
    panel: dict[str, Any],
    split_idx: int,
    rebalance_days: int,
    top_k: int,
) -> dict[str, Any]:
    stats, _ = _simulate_slice_portfolio(score_df, panel, split_idx, len(panel["dates"]), rebalance_days, top_k)
    return stats


def _summarize_ic(
    ic_series: pd.Series,
    split_date: pd.Timestamp,
    holdout_date: pd.Timestamp | None = None,
) -> dict[str, float]:
    is_ic = ic_series[ic_series.index < split_date]
    if holdout_date is not None:
        oos_ic = ic_series[(ic_series.index >= split_date) & (ic_series.index < holdout_date)]
        hold_ic = ic_series[ic_series.index >= holdout_date]
    else:
        oos_ic = ic_series[ic_series.index >= split_date]
        hold_ic = pd.Series(dtype="float64")

    is_mean = float(is_ic.mean()) if len(is_ic) else 0.0
    oos_mean = float(oos_ic.mean()) if len(oos_ic) else 0.0
    oos_std = float(oos_ic.std()) if len(oos_ic) > 1 else 0.0
    oos_icir = (oos_mean / oos_std) if oos_std > 1e-10 else 0.0
    oos_win = float((oos_ic > 0).mean() * 100.0) if len(oos_ic) else 0.0

    hold_mean = float(hold_ic.mean()) if len(hold_ic) else 0.0
    hold_std = float(hold_ic.std()) if len(hold_ic) > 1 else 0.0
    hold_icir = (hold_mean / hold_std) if hold_std > 1e-10 else 0.0
    return {
        "is_rank_ic": _clean_num(is_mean, 4) or 0.0,
        "oos_rank_ic": _clean_num(oos_mean, 4) or 0.0,
        "oos_icir": _clean_num(oos_icir, 3) or 0.0,
        "oos_ic_win_rate_pct": _clean_num(oos_win, 1) or 0.0,
        "holdout_rank_ic": _clean_num(hold_mean, 4) or 0.0,
        "holdout_icir": _clean_num(hold_icir, 3) or 0.0,
    }


def _evaluate_score_three_vaults(
    score_df: pd.DataFrame,
    panel: dict[str, Any],
    rebalance_days: int,
    top_k: int,
    *,
    n_trials: int = 1,
    n_perms: int = 200,
    ic_ser: pd.Series | None = None,
    policy: PortfolioPolicy | None = None,
    regime_series: pd.Series | None = None,
) -> tuple[dict[str, Any], pd.Series]:
    dates = panel["dates"]
    is_end_idx = int(len(dates) * 0.55)
    holdout_idx = int(len(dates) * 0.80)
    split_date = dates[is_end_idx]
    holdout_date = dates[holdout_idx]
    holdout_str = holdout_date.strftime("%Y-%m-%d")

    ic_series = ic_ser if ic_ser is not None else compute_fast_rank_ic(score_df, panel["net_fwd"])
    # The exit for signal t is the open at t+1+h. Exclude labels that
    # cross a boundary even when a precomputed series was provided.
    lag = rebalance_days + 1
    train = dates[:max(0, is_end_idx - lag)]
    oos = dates[is_end_idx:max(is_end_idx, holdout_idx - lag)]
    hold = dates[holdout_idx:max(holdout_idx, len(dates) - lag)]
    valid_ic = ic_series.reindex(train.append(oos).append(hold)).replace([np.inf, -np.inf], np.nan).dropna()
    ic_stats = _summarize_ic(valid_ic, split_date, holdout_date)

    post_is_stats, post_is_rets = _simulate_slice_portfolio(
        score_df,
        panel,
        is_end_idx,
        holdout_idx,
        rebalance_days,
        top_k,
        holdout_date_str=holdout_str,
        policy=policy,
        regime_series=regime_series,
    )
    holdout_stats, _ = _simulate_slice_portfolio(
        score_df,
        panel,
        holdout_idx,
        len(dates),
        rebalance_days,
        top_k,
        policy=policy,
        regime_series=regime_series,
    )
    perm_res = run_permutation_test(score_df.reindex(oos), panel["net_fwd"].reindex(oos),
                                    split_date, n_perms=n_perms)
    # The permutation shuffles each day independently and ignores label overlap. Diagnostic only.
    sig_res = overlap_p_value(valid_ic.reindex(oos), rebalance_days)
    dsr_res = compute_deflated_sharpe(post_is_rets, rebalance_days=rebalance_days, n_trials=n_trials)

    gate = evaluate_research_gate(
        is_rank_ic=ic_stats["is_rank_ic"],
        oos_rank_ic=ic_stats["oos_rank_ic"],
        oos_icir=ic_stats["oos_icir"],
        oos_excess_ann_return_pct=post_is_stats["oos_excess_ann_return_pct"],
        holdout_rank_ic=ic_stats["holdout_rank_ic"],
        holdout_icir=ic_stats["holdout_icir"],
        holdout_excess_ann_return_pct=holdout_stats["oos_excess_ann_return_pct"],
        perm_p_value=sig_res["p_value"],
        dsr_prob=dsr_res["dsr_prob"],
        n_trials=dsr_res["n_trials"],
    )

    def window(signals, end):
        return {"start": str(signals[0].date()) if len(signals) else None,
                "last_signal": str(signals[-1].date()) if len(signals) else None,
                "last_exit": str(dates[end - 1].date()) if len(signals) else None,
                "ic_days": int(valid_ic.index.isin(signals).sum())}

    combined = sanitize_json(
        {
            **ic_stats,
            **post_is_stats,
            "validation_windows": {"train": window(train, is_end_idx), "oos": window(oos, holdout_idx),
                                   "holdout": window(hold, len(dates)), "gap": lag,
                                   "permutation_days": perm_res["n_dates"]},
            "holdout_periods": holdout_stats["oos_periods"],
            "holdout_curve": holdout_stats["curve"],
            "holdout_ann_return_pct": holdout_stats["oos_ann_return_pct"],
            "holdout_excess_ann_return_pct": holdout_stats["oos_excess_ann_return_pct"],
            "holdout_sharpe": holdout_stats["oos_sharpe"],
            "holdout_max_dd_pct": holdout_stats["oos_max_dd_pct"],
            "perm_p_value": sig_res["p_value"],
            "perm_p_raw": perm_res["perm_p_value"],
            "significance": {"method": "newey-west", **sig_res},
            "perm_z_score": perm_res["perm_z_score"],
            "dsr_prob": dsr_res["dsr_prob"],
            "n_trials": dsr_res["n_trials"],
            "validation_gate": gate,
        }
    )
    return combined, ic_series


def evaluate_factor_with_matrix(
    code: str,
    frames: dict[str, pd.DataFrame],
    meta: dict[str, dict[str, Any]],
    rebalance_days: int = 5,
    top_k: int = 5,
    panel: dict[str, Any] | None = None,
    verify_lookahead: bool = True,
    n_trials: int | None = None,
    n_perms: int = 120,
) -> tuple[dict[str, Any], pd.DataFrame]:
    if verify_lookahead:
        verify_no_lookahead(code, frames)
    pnl = panel or _build_panel(frames, meta, rebalance_days)
    mat = _compute_factor_matrix(code, pnl)
    trials_cnt = n_trials if n_trials is not None else max(1, len(list_factors()))
    metrics, _ = _evaluate_score_three_vaults(
        mat,
        pnl,
        rebalance_days,
        top_k=min(top_k, max(2, len(pnl["symbols"]) // 4)),
        n_trials=trials_cnt,
        n_perms=n_perms,
    )
    return metrics, mat


def evaluate_single_factor(
    code: str,
    frames: dict[str, pd.DataFrame],
    meta: dict[str, dict[str, Any]],
    rebalance_days: int = 5,
    top_k: int = 5,
) -> dict[str, Any]:
    metrics, _ = evaluate_factor_with_matrix(code, frames, meta, rebalance_days=rebalance_days, top_k=top_k)
    return metrics


def compute_max_factor_corr(
    cand_matrix: pd.DataFrame,
    active_matrices: dict[str, pd.DataFrame],
) -> tuple[float, str | None]:
    from scipy.stats import spearmanr
    max_corr = 0.0
    max_name: str | None = None
    for name, ref_mat in active_matrices.items():
        common_dates = cand_matrix.index.intersection(ref_mat.index)
        corrs: list[float] = []
        for dt in common_dates[::3]:
            a = cand_matrix.loc[dt]
            b = ref_mat.loc[dt]
            valid = a.notna() & b.notna()
            if int(valid.sum()) < 5:
                continue
            av = a[valid].to_numpy(dtype="float64")
            bv = b[valid].to_numpy(dtype="float64")
            if np.std(av) < 1e-12 or np.std(bv) < 1e-12:
                continue
            rho, _ = spearmanr(av, bv)
            if math.isfinite(float(rho)):
                corrs.append(abs(float(rho)))
        if corrs:
            mean_c = float(np.mean(corrs))
            if mean_c > max_corr:
                max_corr = mean_c
                max_name = name
    return round(max_corr, 3), max_name


def _rank_normalize(mat: pd.DataFrame) -> pd.DataFrame:
    ranked = mat.rank(axis=1, pct=True)
    return ranked * 2.0 - 1.0


def _winsorize_and_neutralize(
    mat: pd.DataFrame,
    industry_map: dict[str, str] | None = None,
    industry_neutralize: bool = True,
) -> pd.DataFrame:
    """Vibe-Trading style cross-sectional MAD 3-sigma winsorization + optional industry neutralization."""
    arr = mat.to_numpy(dtype="float64", copy=True)
    n_rows, n_cols = arr.shape
    cols = list(mat.columns)

    ind_groups: list[np.ndarray] = []
    if industry_neutralize and industry_map:
        buckets: dict[str, list[int]] = {}
        for j, sym in enumerate(cols):
            ind = industry_map.get(sym)
            if ind:
                buckets.setdefault(ind, []).append(j)
        ind_groups = [np.asarray(idx, dtype=np.int64) for idx in buckets.values() if len(idx) >= 3]

    for i in range(n_rows):
        row = arr[i]
        valid = np.isfinite(row)
        if int(np.sum(valid)) < 3:
            continue
        vals = row[valid]
        med = float(np.median(vals))
        mad = 1.4826 * float(np.median(np.abs(vals - med)))
        if mad > 1e-12:
            lo, hi = med - 3.0 * mad, med + 3.0 * mad
            row[valid] = np.clip(vals, lo, hi)
        if industry_neutralize and ind_groups:
            for grp in ind_groups:
                gv = row[grp]
                gmask = np.isfinite(gv)
                if int(np.sum(gmask)) >= 3:
                    row[grp[gmask]] -= float(np.mean(gv[gmask]))

    cleaned = pd.DataFrame(arr, index=mat.index, columns=mat.columns)
    return _rank_normalize(cleaned)


def _classify_panel_regimes(panel: dict[str, Any]) -> pd.Series:
    """Strictly causal discrete market regime codebook (PRISM-VQ inspired)."""
    close_df = panel["close"]
    ret20 = close_df.pct_change(20, fill_method=None).mean(axis=1)
    ret5 = close_df.pct_change(5, fill_method=None).mean(axis=1)
    ma20 = close_df.rolling(20, min_periods=10).mean()
    above_ma20 = (close_df > ma20).mean(axis=1)

    labels: list[str] = []
    for r20, r5, br in zip(
        ret20.to_numpy(dtype="float64"),
        ret5.to_numpy(dtype="float64"),
        above_ma20.to_numpy(dtype="float64"),
    ):
        r20_v = float(r20) if math.isfinite(float(r20)) else 0.0
        r5_v = float(r5) if math.isfinite(float(r5)) else 0.0
        br_v = float(br) if math.isfinite(float(br)) else 0.5
        if r5_v > 0.045 or (br_v >= 0.80 and r20_v > 0.08):
            labels.append("overheat")
        elif r20_v >= 0.02 and br_v >= 0.55:
            labels.append("trend_bull")
        elif r20_v <= -0.025 or br_v <= 0.35:
            labels.append("defense_bear")
        else:
            labels.append("choppy_neutral")
    return pd.Series(labels, index=panel["dates"], dtype="object")


def _market_risk(panel):
    close = panel["close"].tail(21)
    daily = close.pct_change(fill_method=None).iloc[1:]
    valid = (close.notna().all() & (close > 0).all())
    if len(daily) != 20 or valid.sum() < max(5, len(close.columns) * .6):
        return {}
    prices = close.loc[:, valid]
    vol = daily.loc[:, valid].mean(axis=1).std() * math.sqrt(252) * 100
    breadth = (prices.iloc[-1] > prices.tail(20).mean()).mean() * 100
    return {"regime": _classify_panel_regimes(panel).iloc[-1], "ann_vol_pct": _clean_num(vol, 3),
            "above_ma20_pct": _clean_num(breadth, 1), "symbols": int(valid.sum())}


def _read_cached_sentiment_cycle(latest_bar_date: pd.Timestamp) -> tuple[str | None, str | None]:
    """Read locally cached sentiment cycle_stage without network requests."""
    if not DB_PATH.exists():
        return None, None
    try:
        with closing(sqlite3.connect(DB_PATH, timeout=5.0)) as conn:
            row = conn.execute(
                """SELECT trade_date, cycle_stage FROM market_sentiment_daily
                   WHERE trade_date <= ? AND substr(fetched_at, 1, 10) <= ?
                   ORDER BY trade_date DESC LIMIT 1""",
                (str(latest_bar_date.date()), str(latest_bar_date.date())),
            ).fetchone()
        if not row:
            return None, None
        td_str, stage = str(row[0] or ""), str(row[1] or "")
        if not td_str or not stage:
            return None, None
        delta_days = (latest_bar_date.normalize() - pd.Timestamp(td_str).normalize()).days
        if 0 <= delta_days <= 4:
            return stage, td_str
    except Exception:
        pass
    return None, None


def _display_weight_pct(weights):
    """Largest-remainder rounding for display only. Never used for ranking."""
    values = np.asarray(weights, dtype=float)
    if not len(values) or values.sum() <= 0:
        return [0.] * len(values)
    exact = values * (1000. / values.sum())
    units = np.floor(exact).astype(int)
    missing = 1000 - int(units.sum())
    units[np.argsort(units - exact, kind="stable")[:missing]] += 1
    return (units / 10.).tolist()


def _cap_positive(weights: np.ndarray) -> np.ndarray:
    """Redistribute excess proportionally, without reviving zero-weight factors."""
    free = weights > 0
    count = int(free.sum())
    if count < 3:
        return weights
    result = weights.copy()
    while (excess := (result > .35) & free).any():
        result[excess] = .35
        free[excess] = False
        result[free] = weights[free] * ((1 - result[~free].sum()) / weights[free].sum())
    return result


def factor_evidence(values):
    """Two consecutive blocks of matured, finite IC observations, oldest first."""
    finite = np.asarray(values, dtype=float)
    finite = finite[np.isfinite(finite)][-40:]
    if len(finite) < 40:
        return {"status": "insufficient", "n": len(finite)}
    blocks = np.split(finite, 2)
    means = [float(v.mean()) for v in blocks]
    wins = [int((v > 0).sum()) for v in blocks]
    weak = all(m < -.025 and w <= 8 for m, w in zip(means, wins))
    stable = all(m >= .01 and w >= 11 for m, w in zip(means, wins))
    return {"n": 40, "means": [round(m, 4) for m in means], "wins": wins,
            "status": "weak" if weak else "stable" if stable else "mixed"}


def _compute_causal_icir_weights_arr(
    ic_window: np.ndarray,
    use_factor_momentum: bool = True,
    *, adaptive: bool = True,
) -> np.ndarray:
    """Compute non-negative factor weights from strictly past IC rows, blending long-term ICIR & 40d Factor Momentum."""
    n_factors = ic_window.shape[1]
    if ic_window.shape[0] <= 2:
        return np.full(n_factors, 1.0 / max(1, n_factors), dtype="float64")

    eligible = np.ones(n_factors, dtype=bool)
    raw = np.zeros(n_factors, dtype="float64")
    for j in range(n_factors):
        col = ic_window[:, j]
        vals = col[np.isfinite(col)]
        if len(vals) <= 2:
            continue
        sd = float(np.std(vals, ddof=1))
        base_icir = max(0.0, float(np.mean(vals)) / (sd + 1e-8))
        if use_factor_momentum and len(vals) >= 20:
            recent = vals[-40:]
            rsd = float(np.std(recent, ddof=1))
            mom_icir = max(0.0, float(np.mean(recent)) / (rsd + 1e-8))
            if adaptive and len(vals) > 40:
                # Increase the recent share as its mean diverges from the historical IC.
                drift = abs(float(np.mean(recent) - np.mean(vals))) / (sd + 1e-8)
                alpha = .35 + .35 * min(1., drift)
                raw[j] = (1 - alpha) * base_icir + alpha * mom_icir
            else:
                raw[j] = 0.65 * base_icir + 0.35 * mom_icir
        else:
            raw[j] = base_icir
        if adaptive and use_factor_momentum and factor_evidence(vals)["status"] == "weak":
            raw[j] = 0.
            eligible[j] = False

    total = float(np.sum(raw))
    if total > 1e-8:
        weights = raw / total
        return _cap_positive(weights) if adaptive and use_factor_momentum else weights
    if eligible.any():
        return eligible.astype(float) / eligible.sum()
    return np.zeros(n_factors, dtype="float64")


def _combine_norm_mats_row(
    norm_arrs: list[np.ndarray],
    row_idx: int,
    weights_vec: np.ndarray,
) -> np.ndarray:
    n_syms = norm_arrs[0].shape[1]
    acc = np.zeros(n_syms, dtype="float64")
    any_ok = np.zeros(n_syms, dtype=bool)
    for j, arr in enumerate(norm_arrs):
        row = arr[row_idx]
        ok = np.isfinite(row)
        w = float(weights_vec[j])
        if w > 0.0:
            any_ok |= ok
            acc[ok] += row[ok] * w
    acc[~any_ok] = np.nan
    return acc


def _build_icir_scores(
    norm_mats: dict[str, pd.DataFrame],
    ic_by_factor: dict[str, pd.Series],
    panel: dict[str, Any],
    split_idx: int,
    rebalance_days: int,
    *,
    use_factor_momentum: bool = True,
    adaptive: bool = True,
    score_training: bool = True,
) -> tuple[pd.DataFrame, dict[str, float]]:
    dates = panel["dates"]
    symbols = panel["symbols"]
    feat_names = list(norm_mats.keys())
    norm_arrs = [norm_mats[fn].to_numpy(dtype="float64") for fn in feat_names]
    ic_arr = np.column_stack(
        [ic_by_factor[fn].reindex(dates).to_numpy(dtype="float64") for fn in feat_names]
    )

    out = np.full((len(dates), len(symbols)), np.nan, dtype="float64")
    # A signal at i exits at open i+1+h. Training-period scores must not
    # borrow weights fitted at the split. Static OOS weights freeze at split.
    for t in range(0 if score_training else split_idx, len(dates)):
        if use_factor_momentum or t <= split_idx:
            cutoff = max(0, t - rebalance_days)
            last_w = _compute_causal_icir_weights_arr(
                ic_arr[:cutoff], use_factor_momentum=use_factor_momentum, adaptive=adaptive)
        out[t] = _combine_norm_mats_row(norm_arrs, t, last_w)
    weights = {fn: float(w) for fn, w in zip(feat_names, last_w)}
    return pd.DataFrame(out, index=dates, columns=symbols, dtype="float64"), weights


def _build_prism_moe_scores(
    norm_mats: dict[str, pd.DataFrame],
    ic_by_factor: dict[str, pd.Series],
    panel: dict[str, Any],
    split_idx: int,
    rebalance_days: int,
    *,
    use_factor_momentum: bool = True,
    live_cycle_stage: str | None = None,
    use_cached_sentiment: bool = True,
    score_training: bool = True,
) -> tuple[pd.DataFrame, dict[str, float], pd.Series, dict[str, Any]]:
    """PRISM-VQ inspired regime-conditioned Mixture-of-Experts factor router (zero lookahead)."""
    dates = panel["dates"]
    symbols = panel["symbols"]
    feat_names = list(norm_mats.keys())
    norm_arrs = [norm_mats[fn].to_numpy(dtype="float64") for fn in feat_names]
    ic_arr = np.column_stack(
        [ic_by_factor[fn].reindex(dates).to_numpy(dtype="float64") for fn in feat_names]
    )

    regime_ser = _classify_panel_regimes(panel)
    reg_arr = regime_ser.to_numpy(dtype=object)
    regimes = ("trend_bull", "overheat", "choppy_neutral", "defense_bear")

    def _fit_expert_table(ic_hist: np.ndarray, reg_hist: np.ndarray) -> tuple[np.ndarray, dict[str, np.ndarray], dict[str, int]]:
        w_global = _compute_causal_icir_weights_arr(ic_hist, use_factor_momentum=use_factor_momentum)
        veto = np.array([factor_evidence(c)["status"] == "weak" for c in ic_hist.T]) if use_factor_momentum else None
        experts: dict[str, np.ndarray] = {}
        counts: dict[str, int] = {}
        for r in regimes:
            mask = reg_hist == r
            n_r = int(np.sum(mask))
            counts[r] = n_r
            if n_r >= 8:
                w_reg = _compute_causal_icir_weights_arr(ic_hist[mask], use_factor_momentum=use_factor_momentum)
                alpha = min(0.75, n_r / 40.0)
                w_blend = alpha * w_reg + (1.0 - alpha) * w_global
                if veto is not None:
                    w_blend[veto] = 0.
                s = float(np.sum(w_blend))
                blended = (w_blend / s) if s > 1e-8 else w_global
                experts[r] = _cap_positive(blended) if use_factor_momentum else blended
            else:
                experts[r] = w_global
        return w_global, experts, counts

    out = np.full((len(dates), len(symbols)), np.nan, dtype="float64")
    panel_latest_regime = str(reg_arr[-1])
    effective_live_regime = panel_latest_regime
    regime_source = "panel_causal"
    if live_cycle_stage:
        mapped = map_sentiment_cycle_to_regime(live_cycle_stage)
        if mapped:
            effective_live_regime = mapped
            regime_source = f"sentiment:{live_cycle_stage}"
    elif use_cached_sentiment:
        cached_stage, cached_td = _read_cached_sentiment_cycle(dates[-1])
        mapped = map_sentiment_cycle_to_regime(cached_stage)
        if mapped:
            effective_live_regime = mapped
            regime_source = f"sentiment:{cached_stage}({cached_td})"

    for t in range(0 if score_training else split_idx, len(dates)):
        cutoff = max(0, t - rebalance_days)
        w_global, experts, counts = _fit_expert_table(ic_arr[:cutoff], reg_arr[:cutoff])
        r_t = effective_live_regime if t == len(dates) - 1 else str(reg_arr[t])
        w_t = experts.get(r_t, w_global)
        out[t] = _combine_norm_mats_row(norm_arrs, t, w_t)
        if t == len(dates) - 1:
            latest_global = w_global
            latest_experts = experts
            latest_counts = counts

    active_w = latest_experts.get(effective_live_regime, latest_global)
    weights = {fn: float(w) for fn, w in zip(feat_names, active_w)}

    top_pairs = sorted(weights.items(), key=lambda kv: kv[1], reverse=True)[:3]
    moe_diag = {
        "active_regime": effective_live_regime,
        "active_regime_label": REGIME_LABELS.get(effective_live_regime, effective_live_regime),
        "panel_regime": panel_latest_regime,
        "panel_regime_label": REGIME_LABELS.get(panel_latest_regime, panel_latest_regime),
        "regime_source": regime_source,
        "regime_counts": latest_counts,
        "expert_weights": {
            r: {fn: round(float(w) * 100.0, 1) for fn, w in zip(feat_names, w_vec)}
            for r, w_vec in latest_experts.items()
        },
        "active_top_factors": [{"name": k, "weight_pct": round(v * 100.0, 1)} for k, v in top_pairs],
    }
    score_df = pd.DataFrame(out, index=dates, columns=symbols, dtype="float64")
    return score_df, weights, regime_ser, moe_diag


def _new_lgbm(n_jobs=None):
    from lightgbm import LGBMRegressor
    return LGBMRegressor(
        n_estimators=80,
        max_depth=4,
        learning_rate=0.05,
        num_leaves=15,
        min_child_samples=15,
        subsample=0.8,
        colsample_bytree=0.8,
        random_state=42,
        verbosity=-1, n_jobs=n_jobs,
    )


def _build_lgbm_walk_forward_scores(
    norm_mats: dict[str, pd.DataFrame],
    panel: dict[str, Any],
    split_idx: int,
    rebalance_days: int,
    *, n_jobs=None,
) -> tuple[pd.DataFrame, dict[str, float]]:
    dates = panel["dates"]
    symbols = panel["symbols"]
    net_fwd = panel["net_fwd"]
    feat_names = list(norm_mats.keys())

    # Assemble stacked panel features indexed by (date, symbol)
    stacked_cols: dict[str, pd.Series] = {}
    for fname, mat in norm_mats.items():
        stacked_cols[fname] = mat.stack(future_stack=True)
    feat_df = pd.DataFrame(stacked_cols)
    feat_df["target"] = net_fwd.stack(future_stack=True)
    feat_df = feat_df.dropna(subset=feat_names, how="all")

    pred_scores = pd.DataFrame(index=dates, columns=symbols, dtype="float64")
    dt_vals = feat_df.index.get_level_values(0)

    def _fit_and_predict(train_cutoff_dt: pd.Timestamp, pred_slice: pd.DatetimeIndex) -> tuple[pd.DataFrame, LGBMRegressor | None]:
        train_df = feat_df[(dt_vals <= train_cutoff_dt) & feat_df["target"].notna()]
        # Future missing rows must not decide whether an earlier fit was feasible.
        min_samples = 150
        if len(train_df) < min_samples:
            return pd.DataFrame(index=pred_slice, columns=symbols, dtype="float64"), None
        X_tr = train_df[feat_names].fillna(0.0).to_numpy(dtype="float32")
        y_tr = train_df["target"].to_numpy(dtype="float32")
        model = _new_lgbm(n_jobs)
        model.fit(X_tr, y_tr)

        sub = feat_df[dt_vals.isin(pred_slice)]
        out_mat = pd.DataFrame(index=pred_slice, columns=symbols, dtype="float64")
        if not sub.empty:
            preds = model.predict(sub[feat_names].fillna(0.0).to_numpy(dtype="float32"))
            p_ser = pd.Series(preds, index=sub.index).unstack(level=1)
            out_mat = p_ser.reindex(index=pred_slice, columns=symbols)
        return out_mat, model

    step = 20
    last_model: LGBMRegressor | None = None
    for g in range(split_idx, len(dates), step):
        cutoff_idx = g - rebalance_days - 1
        if cutoff_idx < 0:
            continue
        cutoff_dt = dates[cutoff_idx]
        pred_slice = dates[g : min(g + step, len(dates))]
        block, m = _fit_and_predict(cutoff_dt, pred_slice)
        pred_scores.loc[pred_slice] = block
        if m is not None:
            last_model = m

    # Final refit up to all settled bars before latest date for live top picks
    latest_cutoff_idx = len(dates) - rebalance_days - 2
    if latest_cutoff_idx < 0 or (len(dates) - 1 - split_idx) % step == 0:
        latest_block, latest_model = pred_scores.iloc[-1:], last_model
    else:
        latest_block, latest_model = _fit_and_predict(dates[latest_cutoff_idx], dates[-1:])
    if not latest_block.empty and latest_block.loc[dates[-1]].notna().any():
        pred_scores.loc[dates[-1]] = latest_block.loc[dates[-1]]
    elif pred_scores.loc[dates[-1]].isna().all():
        eq_latest = pd.DataFrame({fn: mat.loc[dates[-1]] for fn, mat in norm_mats.items()}).mean(axis=1)
        pred_scores.loc[dates[-1]] = eq_latest
    active_model = latest_model or last_model

    if active_model is not None and np.sum(active_model.feature_importances_) > 0:
        imps = active_model.feature_importances_.astype(float)
        imps = imps / np.sum(imps)
        weights = {fn: float(w) for fn, w in zip(feat_names, imps)}
    else:
        weights = {fn: 1.0 / len(feat_names) for fn in feat_names}

    return pred_scores, weights


def _restore_screen_history(frames, meta, sync_errors):
    # Never change quote, stop, execution or shared pool caches. Rebuild only
    # failed screening inputs from separately verified whole adjusted histories.
    from datetime import datetime
    from .market_quality import verified_screen_frame
    from .quant_universe import KNOWN_NAMES, get_pool_symbols, parse_symbol
    from .trading_calendar import CST
    today = datetime.now(CST).date()
    restored = []
    for symbol in get_pool_symbols("ashare_core"):
        key = parse_symbol(symbol).canonical_key
        current = frames.get(key)
        if (current is not None and not current.empty and meta.get(key, {}).get("source") != "cached_stale"
                and pd.Timestamp(current.date.iloc[-1]).date() >= today):
            continue
        verified = verified_screen_frame(key, 480)
        if verified is None:
            continue
        frames[key] = verified
        meta[key] = dict(canonical_key=key, name=meta.get(key, {}).get("name") or KNOWN_NAMES.get(key[-6:], key),
                         source="verified_close", bars=len(verified), last_date=str(today), is_etf=False)
        restored.append(key)
        sync_errors[:] = [e for e in sync_errors if e.get("symbol") not in (symbol, key)]
    return restored


def run_multi_factor_screener(
    pool_id: str = "ashare_core",
    model_type: str = "icir",
    rebalance_days: int = 5,
    top_k: int = 8,
    force_refresh: bool = False,
    industry_neutralize: bool = True,
    use_factor_momentum: bool = True,
    rebalance_mode: str = "balanced",
    live_cycle_stage: str | None = None,
) -> dict[str, Any]:
    if model_type not in ("icir", "lgbm", "prism_moe"):
        raise ValueError("model_type must be 'icir', 'lgbm', or 'prism_moe'")

    frames, meta, sync_errors = load_pool_frames(
        pool_id=pool_id,
        lookback_days=480,
        force_refresh=force_refresh,
    )
    restored = _restore_screen_history(frames, meta, sync_errors) if force_refresh and pool_id == "ashare_core" else []
    if len(frames) < 6:
        raise RuntimeError(f"有效标的数不足 ({len(frames)})，请检查网络后先同步行情池")

    active_factors = get_active_factors()
    if not active_factors:
        raise ValueError("因子库中暂无启用因子，请先启用至少 1 个因子")

    panel = _build_panel(frames, meta, rebalance_days=rebalance_days)
    dates = panel["dates"]
    split_idx = int(len(dates) * 0.55)
    total_trials = max(1, len(list_factors()))
    risk_at, industry_at = point_in_time_fundamentals(panel["symbols"], dates)
    panel["fundamental_risk_at"] = risk_at
    industry_map = industry_at.get(dates[-1], {}) if industry_neutralize else {}
    coverage = []

    factor_mats: dict[str, pd.DataFrame] = {}
    norm_mats: dict[str, pd.DataFrame] = {}
    ic_by_factor: dict[str, pd.Series] = {}
    factor_summaries: list[dict[str, Any]] = []
    title_by_name: dict[str, str] = {}

    rejected_factors = []
    for f in active_factors:
        try:
            f_metrics, mat = evaluate_factor_with_matrix(
                f["code"],
                frames,
                meta,
                rebalance_days=rebalance_days,
                top_k=min(5, top_k),
                panel=panel,
                verify_lookahead=True,
                n_trials=total_trials,
                n_perms=80,
            )
            update_factor_metrics(int(f["id"]), f_metrics)
        except Exception as exc:
            rejected_factors.append({"name": f["name"], "reason": str(exc)[:180]})
            continue

        fname = f["name"]
        title_by_name[fname] = f["title"]
        factor_mats[fname] = mat
        normalized = _winsorize_and_neutralize(mat, industry_neutralize=False)
        if industry_neutralize:
            for dt, mapping in industry_at.items():
                if dt in mat.index:
                    normalized.loc[dt] = _winsorize_and_neutralize(mat.loc[[dt]], mapping).iloc[0]
        counts = {}
        for sym, value in mat.loc[dates[-1]].items():
            sector = industry_map.get(sym)
            if sector and np.isfinite(value):
                counts[sector] = counts.get(sector, 0) + 1
        valid_counts = [n for n in counts.values() if n >= 3]
        coverage.append((sum(valid_counts), len(valid_counts)))
        norm_mats[fname] = normalized
        ic_by_factor[fname] = compute_fast_rank_ic(norm_mats[fname], panel["net_fwd"])

        factor_summaries.append(
            {
                "id": f["id"],
                "code_hash": hashlib.sha256(f["code"].encode()).hexdigest(),
                "name": fname,
                "title": f["title"],
                "category": f["category"],
                "is_rank_ic": f_metrics["is_rank_ic"],
                "oos_rank_ic": f_metrics["oos_rank_ic"],
                "oos_icir": f_metrics["oos_icir"],
                "holdout_rank_ic": f_metrics.get("holdout_rank_ic"),
                "perm_p_value": f_metrics.get("perm_p_value"),
                "gate_grade": (f_metrics.get("validation_gate") or {}).get("grade"),
                "oos_excess_ann_return_pct": f_metrics["oos_excess_ann_return_pct"],
            }
        )

    if not norm_mats:
        raise RuntimeError("没有可用因子成功计算出有效矩阵")

    regime_series = _classify_panel_regimes(panel)
    regime_moe: dict[str, Any] | None = None

    if model_type == "prism_moe":
        composite, weights, regime_series, regime_moe = _build_prism_moe_scores(
            norm_mats=norm_mats,
            ic_by_factor=ic_by_factor,
            panel=panel,
            split_idx=split_idx,
            rebalance_days=rebalance_days,
            use_factor_momentum=use_factor_momentum,
            live_cycle_stage=live_cycle_stage,
        )
    elif model_type == "icir":
        composite, weights = _build_icir_scores(
            norm_mats=norm_mats,
            ic_by_factor=ic_by_factor,
            panel=panel,
            split_idx=split_idx,
            rebalance_days=rebalance_days,
            use_factor_momentum=use_factor_momentum,
        )
    else:
        composite, weights = _build_lgbm_walk_forward_scores(
            norm_mats=norm_mats,
            panel=panel,
            split_idx=split_idx,
            rebalance_days=rebalance_days,
        )

    weight_method = ("lgbm-importance" if model_type == "lgbm" else
                     "adaptive-icir-v3" if use_factor_momentum else "icir-no-momentum")
    cutoff = max(0, len(panel["dates"]) - 1 - rebalance_days)
    mature_ic = np.column_stack([ic_by_factor[k].reindex(panel["dates"]).values[:cutoff] for k in norm_mats])
    legacy_pct = _display_weight_pct(_compute_causal_icir_weights_arr(mature_ic, adaptive=False))
    display_pct = _display_weight_pct([weights.get(fs["name"], 0.) for fs in factor_summaries])
    for j, fs in enumerate(factor_summaries):
        col = mature_ic[:, j]
        recent = col[np.isfinite(col)][-40:]
        fs["recent_ic"] = round(float(recent.mean()), 4) if len(recent) else None
        fs["recent_n"] = len(recent)
        fs["evidence"] = factor_evidence(col)
        if model_type == "icir" and use_factor_momentum:
            fs["legacy_weight_pct"] = legacy_pct[j]
        fs["weight_pct"] = display_pct[j]
        fs["weight_raw"] = float(weights.get(fs["name"], 0.))

    policy = PortfolioPolicy(
        rebalance_mode=rebalance_mode if rebalance_mode in ("adaptive", "active_rotation") else "balanced"
    )
    composite_eval, _ = _evaluate_score_three_vaults(
        composite,
        panel,
        rebalance_days,
        top_k=top_k,
        n_trials=total_trials,
        n_perms=200,
        policy=policy,
        regime_series=regime_series,
    )

    # Latest trading day ranking
    latest_dt = dates[-1]
    latest_scores = composite.loc[latest_dt].dropna().sort_values(ascending=False)
    all_ranks: dict[str, dict[str, Any]] = {
        sym: {"rank": idx_r, "score": _clean_num(val, 4)}
        for idx_r, (sym, val) in enumerate(latest_scores.items(), start=1)
    }

    top_picks: list[dict[str, Any]] = []
    for rank_idx, (sym, score_val) in enumerate(latest_scores.head(10).items(), start=1):
        df_sym = panel["frames"][sym]
        closes = df_sym["close"].astype(float)
        last_close = float(closes.iloc[-1])
        ret_5d = ((closes.iloc[-1] / closes.iloc[-6] - 1.0) * 100.0) if len(closes) >= 6 else 0.0
        ret_20d = ((closes.iloc[-1] / closes.iloc[-21] - 1.0) * 100.0) if len(closes) >= 21 else 0.0
        vol_20d = float(closes.pct_change().iloc[-20:].std() * math.sqrt(252.0) * 100.0) if len(closes) >= 21 else 0.0

        contribs: list[tuple[float, str]] = []
        for fname, nmat in norm_mats.items():
            fv = nmat.loc[latest_dt, sym] if latest_dt in nmat.index else np.nan
            if pd.notna(fv):
                contribs.append((float(fv) * weights.get(fname, 0.0), title_by_name[fname]))
        contribs.sort(key=lambda x: x[0], reverse=True)
        top_drivers = [name for _, name in contribs[:2]]

        sym_meta = meta.get(sym) or {}
        is_etf = bool(sym_meta.get("is_etf", False))
        top_picks.append(
            {
                "rank": rank_idx,
                "symbol": sym.split(":")[-1],
                "canonical_key": sym,
                "name": sym_meta.get("name") or sym,
                "type": "ETF" if is_etf else "股票",
                "industry": industry_map.get(sym),
                "last_date": pd.Timestamp(df_sym["date"].iloc[-1]).strftime("%Y-%m-%d"),
                "last_close": round(last_close, 3 if is_etf else 2),
                "ret_5d_pct": _clean_num(ret_5d, 2),
                "ret_20d_pct": _clean_num(ret_20d, 2),
                "ann_vol_20d_pct": _clean_num(vol_20d, 1),
                "score": _clean_num(score_val, 4),
                "top_drivers": top_drivers,
            }
        )

    return sanitize_json(
        {
            "as_of_date": latest_dt.strftime("%Y-%m-%d"),
            "pool_id": pool_id,
            "pool_label": POOLS[pool_id]["label"],
            "pool_size": len(panel["symbols"]),
            "sync_errors_count": len(sync_errors),
            "sync_failed_symbols": [e.get("symbol") for e in sync_errors],
            "verified_close_symbols": restored,
            "stale_symbols": [
                key for key, frame in panel["frames"].items()
                if frame["date"].iloc[-1] != latest_dt or meta.get(key, {}).get("source") == "cached_stale"
            ],
            "model_type": model_type,
            "rebalance_days": rebalance_days,
            "top_k": top_k,
            "industry_neutralize": bool(industry_neutralize),
            "market_risk": _market_risk(panel),
            "industry_mapped_count": len(industry_map),
            "industry_neutralized_count": min((n for n, _ in coverage), default=0),
            "industry_group_count": min((g for _, g in coverage), default=0),
            "use_factor_momentum": bool(use_factor_momentum),
            "rebalance_mode": policy.rebalance_mode,
            "regime_moe": regime_moe,
            "weight_method": weight_method,
            "active_factors": factor_summaries,
            "rejected_factors": rejected_factors,
            "top_picks": top_picks,
            "all_ranks": all_ranks,
            "backtest": composite_eval,
        }
    )
