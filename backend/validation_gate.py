from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd


def _sanitize_float(val: Any, default: float = 0.0, digits: int = 4) -> float:
    try:
        f = float(val)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(f):
        return default
    return round(f, digits)


def _rank_pairs(x, y):
    """Batch the sorting, retaining paired finite observations, average ties and row order."""
    for start in range(0, len(x), 256):
        a, b = x[start:start+256], y[start:start+256]
        valid = np.isfinite(a) & np.isfinite(b)
        rows = np.flatnonzero(valid.sum(axis=1) >= 5)
        if not len(rows):
            continue
        def ranks(values):
            paired = np.where(valid[rows], values[rows], np.nan)
            return pd.DataFrame(paired).rank(axis=1, method="average").to_numpy()

        left, right = ranks(a), ranks(b)
        for j, i in enumerate(rows):
            mask = valid[i]
            if np.std(a[i, mask]) < 1e-12 or np.std(b[i, mask]) < 1e-12:
                continue
            rx, ry = left[j, mask], right[j, mask]
            rx -= rx.mean()
            ry -= ry.mean()
            yield start + i, rx, ry


def compute_fast_rank_ic(score_df: pd.DataFrame, target_df: pd.DataFrame) -> pd.Series:
    """Compute exact per-date Spearman RankIC across cross-section with average ranks."""
    common_cols = score_df.columns.intersection(target_df.columns)
    common_idx = score_df.index.intersection(target_df.index)
    if len(common_cols) < 5 or len(common_idx) == 0:
        return pd.Series(dtype="float64")

    x_mat = score_df.loc[common_idx, common_cols].to_numpy(dtype="float64")
    y_mat = target_df.loc[common_idx, common_cols].to_numpy(dtype="float64")
    ics: dict[pd.Timestamp, float] = {}
    for row_i, rx, ry in _rank_pairs(x_mat, y_mat):
        dt = common_idx[row_i]
        denom = math.sqrt(float(np.dot(rx, rx) * np.dot(ry, ry)))
        if denom > 1e-12:
            rho = float(np.dot(rx, ry) / denom)
            if math.isfinite(rho):
                ics[dt] = rho

    return pd.Series(ics, dtype="float64").sort_index()


def run_permutation_test(
    score_df: pd.DataFrame,
    target_df: pd.DataFrame,
    start_date: pd.Timestamp,
    n_perms: int = 200,
    seed: int = 42,
) -> dict[str, Any]:
    """Cross-sectional permutation test on dates >= start_date against random picking."""
    common_cols = score_df.columns.intersection(target_df.columns)
    dates = [dt for dt in score_df.index.intersection(target_df.index) if dt >= start_date]
    if len(dates) < 5 or len(common_cols) < 5:
        return {
            "perm_p_value": 1.0,
            "perm_z_score": 0.0,
            "obs_ic": 0.0,
            "null_mean": 0.0,
            "null_std": 0.0,
            "n_dates": len(dates),
            "n_perms": 0,
        }

    x_sub = score_df.loc[dates, common_cols].to_numpy(dtype="float64")
    y_sub = target_df.loc[dates, common_cols].to_numpy(dtype="float64")

    zx_rows: list[np.ndarray] = []
    zy_rows: list[np.ndarray] = []
    obs_ics: list[float] = []

    for _, rx, ry in _rank_pairs(x_sub, y_sub):
        nx = math.sqrt(float(np.dot(rx, rx)))
        ny = math.sqrt(float(np.dot(ry, ry)))
        if nx < 1e-12 or ny < 1e-12:
            continue
        zx = rx / nx
        zy = ry / ny
        obs_ics.append(float(np.dot(zx, zy)))
        zx_rows.append(zx)
        zy_rows.append(zy)

    n_valid = len(obs_ics)
    if n_valid < 5:
        return {
            "perm_p_value": 1.0,
            "perm_z_score": 0.0,
            "obs_ic": 0.0,
            "null_mean": 0.0,
            "null_std": 0.0,
            "n_dates": n_valid,
            "n_perms": 0,
        }

    obs_ic = float(np.mean(obs_ics))
    rng = np.random.default_rng(seed)
    n_p = max(50, int(n_perms))
    null_acc = np.zeros(n_p, dtype="float64")

    for zx, zy in zip(zx_rows, zy_rows):
        m = len(zx)
        perm_idx = np.argsort(rng.random((n_p, m)), axis=1)
        null_acc += zx[perm_idx] @ zy

    null_ics = null_acc / n_valid
    null_mean = float(np.mean(null_ics))
    null_std = float(np.std(null_ics))
    p_value = (1.0 + float(np.sum(null_ics >= obs_ic))) / (n_p + 1.0)
    z_score = (obs_ic - null_mean) / max(null_std, 1e-8)

    return {
        "perm_p_value": round(p_value, 4),
        "perm_z_score": round(z_score, 3),
        "obs_ic": round(obs_ic, 4),
        "null_mean": round(null_mean, 4),
        "null_std": round(null_std, 4),
        "n_dates": n_valid,
        "n_perms": n_p,
    }


def compute_deflated_sharpe(
    period_returns: list[float],
    rebalance_days: int = 5,
    n_trials: int = 1,
) -> dict[str, Any]:
    """Bailey & Lopez de Prado (2014) Deflated Sharpe Ratio correcting for multiple testing & non-normality."""
    arr = np.asarray([float(x) for x in period_returns if math.isfinite(float(x))], dtype="float64")
    t_obs = len(arr)
    trials = max(1, int(n_trials))
    if t_obs < 4 or float(np.std(arr)) < 1e-10:
        return {
            "dsr_prob": 0.5 if t_obs >= 4 and float(np.mean(arr)) > 0 else 0.0,
            "dsr_stat": 0.0,
            "sr_threshold": 0.0,
            "n_trials": trials,
            "n_periods": t_obs,
        }

    from scipy.stats import kurtosis, norm, skew
    sr_per_period = float(np.mean(arr) / np.std(arr))
    g3 = float(skew(arr, bias=False)) if t_obs >= 6 else 0.0
    g4_excess = float(kurtosis(arr, fisher=True, bias=False)) if t_obs >= 6 else 0.0
    if not math.isfinite(g3):
        g3 = 0.0
    if not math.isfinite(g4_excess):
        g4_excess = 0.0

    # Expected maximum Sharpe under N independent trials (Euler-Mascheroni constant gamma)
    if trials <= 1:
        sr_star = 0.0
    else:
        euler_gamma = 0.5772156649015329
        var_sr = 1.0 / max(1, t_obs - 1)
        p1 = min(1.0 - 1e-9, max(1e-9, 1.0 - 1.0 / trials))
        p2 = min(1.0 - 1e-9, max(1e-9, 1.0 - 1.0 / (trials * math.e)))
        sr_star = math.sqrt(var_sr) * ((1.0 - euler_gamma) * float(norm.ppf(p1)) + euler_gamma * float(norm.ppf(p2)))

    denom_inner = 1.0 - g3 * sr_per_period + ((g4_excess + 2.0) / 4.0) * (sr_per_period ** 2)
    denom = math.sqrt(max(1e-6, denom_inner))
    dsr_stat = (sr_per_period - sr_star) * math.sqrt(max(1, t_obs - 1)) / denom
    dsr_prob = float(norm.cdf(dsr_stat))

    return {
        "dsr_prob": round(max(0.0, min(1.0, dsr_prob)), 4),
        "dsr_stat": round(dsr_stat, 3),
        "sr_threshold": round(sr_star * math.sqrt(252.0 / max(1, rebalance_days)), 3),
        "n_trials": trials,
        "n_periods": t_obs,
    }


def evaluate_validation_gate(
    *,
    is_rank_ic: float,
    oos_rank_ic: float,
    oos_icir: float,
    oos_excess_ann_return_pct: float,
    holdout_rank_ic: float,
    holdout_icir: float,
    holdout_excess_ann_return_pct: float,
    perm_p_value: float,
    dsr_prob: float,
    n_trials: int = 1,
    max_corr: float | None = None,
) -> dict[str, Any]:
    """Three-Vault + Permutation Test + DSR Anti-Overfitting Validation Gate."""
    oos_passed = oos_rank_ic >= 0.015 and oos_icir >= 0.18 and oos_excess_ann_return_pct > 0.0
    holdout_passed = holdout_rank_ic > 0.0 and holdout_excess_ann_return_pct > -5.0
    perm_passed = perm_p_value <= 0.10
    dsr_passed = dsr_prob >= 0.50
    corr_passed = True if max_corr is None else float(max_corr) < 0.85

    is_to_holdout_ratio = round(holdout_rank_ic / is_rank_ic, 3) if abs(is_rank_ic) > 1e-6 else None

    if oos_passed and holdout_passed and perm_p_value <= 0.05 and dsr_prob >= 0.60 and corr_passed:
        grade = "A"
    elif oos_passed and holdout_passed and perm_passed and corr_passed:
        grade = "B"
    elif oos_rank_ic >= 0.008 and holdout_rank_ic >= 0.0 and corr_passed:
        grade = "C"
    else:
        grade = "D"

    passed = grade in ("A", "B")
    reasons: list[str] = []
    if max_corr is not None and not corr_passed:
        reasons.append(f"与现有活跃因子高度同质(|corr|={max_corr:.2f} >= 0.85)")
    if not oos_passed:
        reasons.append(
            f"Vault 2 样本外未达标(RankIC={oos_rank_ic:+.4f}, ICIR={oos_icir:.2f}, 超额={oos_excess_ann_return_pct:+.1f}%)"
        )
    if not holdout_passed:
        reasons.append(
            f"Vault 3 Holdout 留出终审未过(Holdout IC={holdout_rank_ic:+.4f}, 超额={holdout_excess_ann_return_pct:+.1f}%)"
        )
    if not perm_passed:
        reasons.append(f"排列检验显著性不足(p={perm_p_value:.3f} > 0.10，难排除随机运气)")
    if not dsr_passed:
        reasons.append(f"缩水夏普 DSR 偏低({dsr_prob:.1%} < 50%，在 {n_trials} 次历史试错下显著性不足)")

    summary = (
        f"质检评级 {grade}（{'通过' if passed else '未通过'}）："
        f"IS IC={is_rank_ic:+.4f} · OOS IC={oos_rank_ic:+.4f} · "
        f"Holdout 留出 IC={holdout_rank_ic:+.4f}(超额{holdout_excess_ann_return_pct:+.1f}%) · "
        f"排列检验 p={perm_p_value:.3f} · DSR={dsr_prob * 100:.1f}%"
    )

    return {
        "grade": grade,
        "passed": passed,
        "oos_passed": oos_passed,
        "holdout_passed": holdout_passed,
        "perm_passed": perm_passed,
        "dsr_passed": dsr_passed,
        "corr_passed": corr_passed,
        "is_to_holdout_ratio": is_to_holdout_ratio,
        "reasons": reasons,
        "summary": summary,
    }
