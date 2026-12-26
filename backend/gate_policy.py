"""Stricter research gate layered on validation_gate.py.

validation_gate.py is hashed into frozen P25-P31 forward protocols, so it must not be edited.
"""
from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

from .validation_gate import evaluate_validation_gate


def overlap_p_value(ic_series: pd.Series, rebalance_days: int) -> dict[str, Any]:
    """One-sided Newey-West t-test that the mean daily IC is positive.

    h-day labels overlap, so daily ICs are autocorrelated and must not count as independent days.
    """
    x = pd.Series(ic_series, dtype="float64").replace([np.inf, -np.inf], np.nan).dropna().to_numpy()
    lag = max(10, 2 * int(rebalance_days))
    n = len(x)
    if n < 2 * (lag + 1):
        return {"p_value": 1.0, "t_stat": 0.0, "lag": lag, "n_dates": n}
    e = x - x.mean()
    var = float(e @ e) / n
    for k in range(1, lag + 1):
        var += 2.0 * (1.0 - k / (lag + 1)) * float(e[k:] @ e[:-k]) / n
    if var <= 1e-12:
        return {"p_value": 1.0, "t_stat": 0.0, "lag": lag, "n_dates": n}
    from scipy.stats import t as student_t
    stat = float(x.mean()) / math.sqrt(var / n)
    # Effective sample size, not the raw number of overlapping days.
    p = float(student_t.sf(stat, max(3.0, n / (lag + 1) - 1)))
    return {"p_value": round(p, 4), "t_stat": round(stat, 3), "lag": lag, "n_dates": n}


def evaluate_research_gate(**kwargs: Any) -> dict[str, Any]:
    """A or B now also requires DSR >= 50%. Otherwise the result is capped at C."""
    gate = dict(evaluate_validation_gate(**kwargs))
    if gate["grade"] in ("A", "B") and not gate["dsr_passed"]:
        gate["grade"] = "C"
        gate["summary"] = gate["summary"].replace("质检评级 B（通过）", "质检评级 C（未通过）", 1)
    gate["passed"] = gate["grade"] in ("A", "B")
    gate["reasons"] = [r.replace("排列检验显著性不足", "重叠校正显著性不足") for r in gate["reasons"]]
    gate["summary"] = gate["summary"].replace("排列检验 p", "重叠校正 p")
    gate["policy"] = "research-gate-v2"
    return gate
