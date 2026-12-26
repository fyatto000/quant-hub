"""Run the real screener and gate on synthetic markets. Offline, CPU only, never touches data/.

python tools/calibrate_gate.py --worlds 200              pure noise, reports false A/B grades
python tools/calibrate_gate.py --worlds 60 --signal 8    planted persistent alpha, reports detection
"""
import argparse
import os
from pathlib import Path
import sys
import warnings

os.environ.setdefault("OMP_NUM_THREADS", "1")
warnings.filterwarnings("ignore")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from multiprocessing import Pool

import numpy as np
import pandas as pd

import backend.backtest_engine as bt
from backend.factor_engine import SEED_FACTORS
from backend.market_data import parse_symbol
from backend.quant_universe import ASHARE_CORE_SYMBOLS

KEYS = [parse_symbol(s).canonical_key for s in ASHARE_CORE_SYMBOLS]
FACTORS = [dict(id=i, name=f["name"], title=f["title"], category="seed", code=f["code"])
           for i, f in enumerate(SEED_FACTORS)]
FRAMES = {}


def market(seed, signal_bp=0.0, days=540, keep=480):
    """Market, industry and stock noise. signal_bp is the daily spread of slow stock-level alpha."""
    rng = np.random.default_rng(seed)
    n = len(KEYS)
    group = np.arange(n) % 6
    ret = (rng.standard_t(5, days) * .0085)[:, None] * rng.uniform(.7, 1.3, n)
    ret = ret + (rng.standard_t(5, (days, 6)) * .0085)[:, group]
    ret += rng.standard_t(5, (days, n)) * rng.uniform(.010, .022, n) * .77
    if signal_bp:
        alpha = rng.normal(size=n)
        for t in range(days):
            alpha = .98 * alpha + (1 - .98 ** 2) ** .5 * rng.normal(size=n)
            ret[t] += (alpha - alpha.mean()) * signal_bp / 1e4
    ret = np.log1p(np.clip(ret, -.095, .095))
    close = 20 * np.exp(np.cumsum(ret, axis=0))
    dates = pd.bdate_range("2024-10-08", periods=days)
    frames = {}
    for j, key in enumerate(KEYS):
        c = close[:, j]
        prev = np.r_[20, c[:-1]]
        o = prev * np.exp(np.log(c / prev) * .3 + rng.normal(0, .003, days))
        high = np.maximum(o, c) * (1 + abs(rng.normal(0, .005, days)))
        low = np.minimum(o, c) * (1 - abs(rng.normal(0, .005, days)))
        vol = np.exp(16 + np.cumsum(rng.normal(0, .03, days)) + rng.normal(0, .3, days) + 8 * abs(ret[:, j]))
        frames[key] = pd.DataFrame(dict(date=dates, open=o, high=high, low=low, close=c, volume=vol,
                                        amount=vol * c)).iloc[-keep:].reset_index(drop=True)
    return frames


# Replace every data and database entry point of the screener.
bt.load_pool_frames = lambda **_: ({k: f.copy() for k, f in FRAMES.items()},
                                   {k: dict(is_etf=False, name=k) for k in FRAMES}, [])
bt.get_active_factors = lambda: FACTORS
bt.list_factors = lambda *_, **__: FACTORS
bt.update_factor_metrics = lambda *_: None
bt.point_in_time_fundamentals = lambda *_, **__: ({}, {})
bt._read_cached_sentiment_cycle = lambda *_: (None, None)


def run(job):
    seed, model, signal_bp = job
    FRAMES.clear()
    FRAMES.update(market(seed, signal_bp))
    b = bt.run_multi_factor_screener(pool_id="ashare_core", model_type=model, rebalance_days=5, top_k=4,
                                     rebalance_mode="adaptive")["backtest"]
    gate = b["validation_gate"]
    old = gate["oos_passed"] and gate["holdout_passed"] and b.get("perm_p_raw", b["perm_p_value"]) <= .10
    return model, gate["passed"], old, b["perm_p_value"] <= .10, b["oos_rank_ic"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--worlds", type=int, default=200)
    ap.add_argument("--signal", type=float, default=0.0, help="daily alpha spread in basis points, 0 = noise")
    ap.add_argument("--seed", type=int, default=5000)
    ap.add_argument("--jobs", type=int, default=2)
    ap.add_argument("--max-pass", type=float, help="exit 1 when the pass rate is above this fraction")
    args = ap.parse_args()
    jobs = [(args.seed + i, m, args.signal) for i in range(args.worlds) for m in ("prism_moe", "icir")]
    with Pool(args.jobs) as pool:
        rows = pool.map(run, jobs, chunksize=4)
    worst = 0.0
    for model in ("prism_moe", "icir"):
        x = np.array([r[1:] for r in rows if r[0] == model], dtype=float)
        worst = max(worst, x[:, 0].mean())
        print(f"{model:10s} worlds={len(x)} new_gate={x[:, 0].mean():.1%} old_gate={x[:, 1].mean():.1%} "
              f"p<=0.10={x[:, 2].mean():.1%} mean_oos_ic={x[:, 3].mean():+.4f}", flush=True)
    if args.max_pass is not None and worst > args.max_pass:
        raise SystemExit(f"FAIL: pass rate {worst:.1%} > {args.max_pass:.1%}")


if __name__ == "__main__":
    main()
