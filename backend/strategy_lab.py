"""Matched, research-only strategy comparisons. No order or account access."""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import threading
from collections import Counter
from contextlib import closing
from datetime import datetime

import numpy as np
import pandas as pd

from . import backtest_engine as bt
from .config import DB_PATH
from .factor_engine import SEED_FACTORS, get_active_factors, verify_no_lookahead
from .fundamentals_store import point_in_time_fundamentals
from .market_data import parse_symbol
from .quant_universe import get_pool_symbols, load_pool_frames
from .trading_calendar import CST, CLOSURES, future_sessions, verified_session as is_session, latest_session
from .validation_gate import compute_fast_rank_ic

MODELS = {"seed": "种子 ICIR", "icir": "活跃 ICIR", "prism_moe": "PRISM", "lgbm": "LightGBM"}
LAB_PATH = DB_PATH.with_name("strategy_lab.db")
PROTOCOL = "paired-v3"
TOP = 5
PER_FOLD = 4
FOLDS = 5
_LOCK = threading.Lock()


def _prepare_factors(panel, active=None, *, industries=None):
    if active is None:
        active = get_active_factors()
    if not active:
        raise ValueError("没有活跃因子")
    dates = panel["dates"]
    if industries is None:
        _, industries = point_in_time_fundamentals(panel["symbols"], dates)
    latest_groups = Counter(industries.get(dates[-1], {}).values())
    coverage = {"mapped": sum(latest_groups.values()), "groups": sum(n >= 3 for n in latest_groups.values()),
                "eligible": sum(n for n in latest_groups.values() if n >= 3),
                "industry_days": len(industries)}
    matrices = {}
    ics = {}

    def prepare(factors):
        subset = {}
        for factor in sorted(factors, key=lambda item: item["name"]):
            code = factor["code"]
            digest = hashlib.sha256(code.encode()).hexdigest()
            if digest not in matrices:
                verify_no_lookahead(code, panel["frames"])
                mat = bt._compute_factor_matrix(code, panel)
                norm = bt._winsorize_and_neutralize(mat, industry_neutralize=False)
                for dt, mapping in industries.items():
                    norm.loc[dt] = bt._winsorize_and_neutralize(mat.loc[[dt]], mapping).iloc[0]
                matrices[digest] = norm
                ics[digest] = compute_fast_rank_ic(norm, panel["net_fwd"])
            subset[digest] = matrices[digest]
        return subset

    seeds = prepare(SEED_FACTORS)
    current = prepare(active)
    return active, seeds, current, ics, coverage


def _scores(panel, horizon, start):
    active, seeds, current, ics, coverage = _prepare_factors(panel)
    scores = {}
    weights = {}
    for model, subset in (("seed", seeds), ("icir", current)):
        scores[model], weights[model] = bt._build_icir_scores(
            subset, ics, panel, start, horizon, score_training=False, adaptive=model != "seed")
    # Freeze an auxiliary basket, never eligible for model selection.
    if list(current) == list(seeds):
        control, weights["control"] = scores["seed"], weights["seed"]
    else:
        control, weights["control"] = bt._build_icir_scores(current, ics, panel, start, horizon, score_training=False, adaptive=False)
    scores["prism_moe"], weights["prism_moe"], _, _ = bt._build_prism_moe_scores(
        current, ics, panel, start, horizon, use_cached_sentiment=False, score_training=False)
    scores["lgbm"], weights["lgbm"] = bt._build_lgbm_walk_forward_scores(current, panel, start, horizon, n_jobs=2)
    versions = {"seed": list(seeds), "active": list(current), "weights": weights,
                "factor_ids": [f["id"] for f in active], "protocol": PROTOCOL}
    return scores, versions, coverage, control


def _basket(scores, panel, idx):
    # Freeze ranks before inspecting any execution bar. A blocked slot stays cash.
    dt = panel["dates"][idx]
    basket = {}
    for model, matrix in scores.items():
        row = matrix.loc[dt]
        valid = row[np.isfinite(row) & (panel["close"].loc[dt] > 0)]
        if len(valid) < TOP:
            raise ValueError(f"{dt.date()} {model} 有效分数不足 {TOP} 只")
        ranked = valid.sort_index().sort_values(ascending=False, kind="stable").head(TOP)
        basket[model] = [{"symbol": sym, "score": float(score), "cost": panel["cost_rate"][sym],
                          "limit": bt._limit_up_threshold(sym)} for sym, score in ranked.items()]
    return basket


def _returns(panel, baskets, signal, entry, exit_day):
    result = {}
    for model, picks in baskets.items():
        total = 0.0
        for pick in picks:
            sym = pick["symbol"]
            # Use one common adjustment basis on settlement, including the reference close.
            close = panel["close"].at[signal, sym]
            buy = panel["open"].at[entry, sym]
            sell = panel["open"].at[exit_day, sym]
            if not all(math.isfinite(v) and v > 0 for v in (close, buy)):
                raise ValueError(f"{sym} {entry.date()} 缺少有效入场行情")
            if buy >= close * pick["limit"]:
                continue
            if not math.isfinite(sell) or sell <= 0:
                raise ValueError(f"{sym} {exit_day.date()} 缺少有效退出行情")
            half = pick["cost"] / 2
            total += sell * (1 - half) / (buy * (1 + half)) - 1
        result[model] = float(total / TOP)
    return result


def _compound(returns):
    return (math.prod(1 + r for r in returns) - 1) * 100


def _select(folds):
    # Only the first four blocks are available at selection time.
    candidates = []
    for name in MODELS:
        if name == "seed":
            continue
        gaps = [f["returns"][name] - f["returns"]["seed"] for f in folds]
        if sum(g > 0 for g in gaps) >= 3 and sum(gaps) > 0:
            candidates.append((sum(gaps), name))
    return max(candidates)[1] if candidates else None


def _compare(panel, scores, start, horizon):
    dates = panel["dates"]
    folds = []
    winner = None
    for block in range(FOLDS):
        if block == FOLDS - 1:
            winner = _select(folds)
        first = start + block * PER_FOLD * (horizon + 1)
        results = []
        for i in range(PER_FOLD):
            g = first + i * (horizon + 1)
            results.append(_returns(panel, _basket(scores, panel, g), dates[g], dates[g+1], dates[g+1+horizon]))
        folds.append({
            "start": str(dates[first].date()), "end": str(dates[g+1+horizon].date()),
            "returns": {m: _compound(r[m] for r in results) for m in MODELS},
        })
    rows = []
    for model, label in MODELS.items():
        gaps = [f["returns"][model] - f["returns"]["seed"] for f in folds]
        status = "基准" if model == "seed" else "未入选"
        if model == winner:
            status = "通过留出" if gaps[-1] > 0 else "留出淘汰"
        rows.append({"model": model, "label": label, "status": status, "wins": sum(v > 0 for v in gaps[:-1]),
                     "gaps": [round(v, 3) for v in gaps], "mean_gap": round(sum(gaps[:-1])/4, 3),
                     "holdout_return": round(folds[-1]["returns"][model], 3)})
    return {"rows": rows, "folds": folds, "winner": winner,
            "qualified": bool(winner and folds[-1]["returns"][winner] > folds[-1]["returns"]["seed"])}


def _connect():
    LAB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(LAB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS strategy_pairs (
        pool TEXT NOT NULL, horizon INTEGER NOT NULL, signal TEXT NOT NULL,
        entry TEXT NOT NULL, exit_day TEXT NOT NULL, created_at TEXT NOT NULL,
        snapshot TEXT NOT NULL, outcome TEXT, settled_at TEXT,
        PRIMARY KEY(pool,horizon,signal))""")
    return conn


def _spread(values):
    n = len(values)
    return {"n": n, "mean_pp": round(sum(values) / n, 4) if n else None,
            "worst_pp": round(min(values), 4) if n else None,
            "wins": sum(x > 1e-9 for x in values), "sufficient": n >= 6}


def _health(gaps):
    def weak(window):
        return len(window) == 6 and sum(x > 1e-9 for x in window) <= 2 and sum(window) <= -3 + 1e-9

    window = gaps[-6:]
    status = "insufficient" if len(window) < 6 else "normal"
    if weak(window):
        status = "alert" if weak(gaps[-7:-1]) else "watch"
    # Recompute the state from frozen returns. Re-reading the same cohort
    # cannot advance either the quarantine or its recovery clock.
    paused_at = None
    for end in range(7, len(gaps) + 1):
        if paused_at is not None:
            recent = gaps[end-3:end]
            if end - paused_at >= 3 and sum(x > 1e-9 for x in recent) >= 2 and sum(recent) > 0:
                paused_at = None
        elif weak(gaps[end-6:end]) and weak(gaps[end-7:end-1]):
            paused_at = end
    return {**_spread(window), "status": status, "paused": paused_at is not None,
            "since_pause": len(gaps) - paused_at if paused_at is not None else None}


def _version_key(version):
    return (version.get("protocol", "paired-v1"), sorted(version["seed"]), sorted(version["active"]))


def _diagnostics(rows):
    # Only the uninterrupted run of the latest frozen protocol and factor set.
    # A new pending version resets monitoring, and never contributes a return.
    gaps = {m: [] for m in MODELS if m != "seed"}
    factors, weighting = [], []
    latest = None
    for row in reversed(rows):
        version = json.loads(row["snapshot"])["versions"]
        key = _version_key(version)
        if latest is None:
            latest = key
        if key != latest:
            break
        if not row["outcome"]:
            continue
        result = json.loads(row["outcome"])
        for model in gaps:
            gaps[model].append(100 * (result[model] - result["seed"]))
        if key[0] in ("paired-v2", PROTOCOL) and "control" in result:
            if key[1] != key[2]:
                factors.append(100 * (result["control"] - result["seed"]))
            weighting.append(100 * (result["icir"] - result["control"]))
    return {"health": {m: _health(v[::-1]) for m, v in gaps.items()},
            "evaluation": {"factors": _spread(factors), "weighting": _spread(weighting)},
            "protocol": latest[0] if latest else None}


def _history(conn, pool, horizon):
    rows = conn.execute("""SELECT * FROM strategy_pairs WHERE pool=? AND horizon=?
                           ORDER BY signal""", (pool, horizon)).fetchall()
    settled = [json.loads(r["outcome"]) for r in rows if r["outcome"]]
    pending = [r for r in rows if not r["outcome"]]
    values = {m: _compound(row[m] for row in settled) for m in MODELS}
    last = rows[-1] if rows else None
    changed = 0
    for row in rows:
        if row["outcome"]:
            versions = json.loads(row["snapshot"])["versions"]
            changed += set(versions["seed"]) != set(versions["active"])
    return {**_diagnostics(rows), "horizon": horizon, "pool": pool,
            "last_control": json.loads(last["snapshot"]).get("control", []) if last else [],
            "settled": len(settled), "pending": len(pending), "changed": changed,
            "signal": last["signal"] if last else None, "due": pending[0]["exit_day"] if pending else None,
            "returns": {m: round(v, 3) for m, v in values.items()},
            "factor_gap": round(values["icir"] - values["seed"], 3) if settled else None,
            "last_baskets": json.loads(last["snapshot"])["baskets"] if last else {},
            "last_version": json.loads(last["snapshot"])["versions"] if last else {}}


def entry_monitor(pool, horizon, model, factors):
    """Only apply a forward pause to the exact strategy family that earned it."""
    if not LAB_PATH.exists():
        return {"paused": False, "status": "insufficient"}
    with closing(sqlite3.connect(LAB_PATH.as_uri() + "?mode=ro", uri=True, timeout=3)) as conn:
        conn.row_factory = sqlite3.Row
        history = _history(conn, pool, horizon)
    version = history["last_version"]
    seeds = {hashlib.sha256(f["code"].encode()).hexdigest() for f in SEED_FACTORS}
    if (history["protocol"] != PROTOCOL or set(version["seed"]) != seeds or
            set(version["active"]) != {f["code_hash"] for f in factors}):
        return {"paused": False, "status": "unmatched"}
    return {**history["health"][model], "signal": history["signal"], "protocol": PROTOCOL}


def get_history(pool, horizon):
    with closing(_connect()) as conn:
        return _history(conn, pool, horizon)


def _track(pool, horizon, panel, snapshot, now):
    dates = panel["dates"]
    day = dates[-1]
    if day.date() != now.date() or not is_session(now.date()) or now.strftime("%H:%M") < "15:10":
        raise ValueError("前瞻对照仅可在交易日北京时间 15:10 后用当日收盘数据记录")
    future = future_sessions(day, horizon + 1)
    with closing(_connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute("""SELECT * FROM strategy_pairs WHERE pool=? AND horizon=? AND outcome IS NULL""",
                            (pool, horizon)).fetchall()
        for row in rows:
            if row["exit_day"] > str(day.date()):
                continue
            signal, entry, exit_day = [pd.Timestamp(row[k]) for k in ("signal", "entry", "exit_day")]
            if any(dt not in dates for dt in (signal, entry, exit_day)):
                raise ValueError("对照组所需日期不全，保留待结算记录")
            frozen = json.loads(row["snapshot"])
            baskets = frozen["baskets"].copy()
            if "control" in frozen:
                baskets["control"] = frozen["control"]
            outcome = _returns(panel, baskets, signal, entry, exit_day)
            conn.execute("""UPDATE strategy_pairs SET outcome=?,settled_at=?
                            WHERE pool=? AND horizon=? AND signal=? AND outcome IS NULL""",
                         (json.dumps(outcome, allow_nan=False), now.isoformat(), pool, horizon, row["signal"]))
        history = _history(conn, pool, horizon)
        if history["pending"] or (history["signal"] and history["signal"] >= str(day.date())):
            return {**history, "action": "保留原对照，未重复记录"}
        if future[-1].year not in CLOSURES:
            return {**history, "action": "日历超出已核对年度，暂停新增对照"}
        # Decide using only outcomes available at this close. Preserve both
        # original baskets so recovery can still be evaluated after rollback.
        same = history["last_version"] and _version_key(history["last_version"]) == _version_key(snapshot["versions"])
        paused = same and history["health"]["icir"]["paused"]
        snapshot = {**snapshot, "guarded_icir": "seed" if paused else "icir"}
        conn.execute("""INSERT INTO strategy_pairs
            (pool,horizon,signal,entry,exit_day,created_at,snapshot) VALUES (?,?,?,?,?,?,?)""",
            (pool, horizon, str(day.date()), str(future[0].date()), str(future[-1].date()), now.isoformat(),
             json.dumps(snapshot, ensure_ascii=False, allow_nan=False)))
        return {**_history(conn, pool, horizon), "action": "已冻结下一期四组对照"}


def run_comparison(pool="ashare_peer", horizon=5, track=False, *, _loaded=None):
    if pool not in ("ashare_peer", "ashare_core") or horizon not in (5, 10):
        raise ValueError("仅支持核心池、同业扩展池及 5 / 10 日周期")
    if not _LOCK.acquire(blocking=False):
        raise ValueError("已有策略对照正在运行")
    try:
        now = datetime.now(CST)
        if track and (not is_session(now.date()) or now.strftime("%H:%M") < "15:10"):
            raise ValueError("记录对照需在交易日北京时间 15:10 之后")
        frames, meta, errors = _loaded or load_pool_frames(pool, lookback_days=480, force_refresh=track)
        expected = latest_session(now).isoformat()
        stale = [k for k, df in frames.items() if df.empty or str(df.date.iloc[-1])[:10] != expected
                 or df.attrs.get("fallback_bar") or meta[k].get("source") == "cached_stale"]
        ordered = [parse_symbol(s).canonical_key for s in get_pool_symbols(pool)]
        if errors or stale or set(frames) != set(ordered):
            raise ValueError(f"{expected} 行情不齐，过期 {len(stale)}，错误 {len(errors)}，请同步行情池")
        from .market_quality import require_uncontested
        require_uncontested(ordered, expected)
        # Parquet's column order may differ from a live refresh. Keep tie handling deterministic.
        frames = {k: frames[k] for k in ordered}
        panel = bt._build_panel(frames, meta, horizon)
        dates = panel["dates"]
        start = len(dates) - 1 - FOLDS * PER_FOLD * (horizon + 1)
        if start < 120:
            raise ValueError("共同交易日不足，至少需预留 120 日训练数据")
        scores, versions, coverage, control = _scores(panel, horizon, start)
        comparison = _compare(panel, scores, start, horizon)
        if track:
            snapshot = {"control": _basket({"control": control}, panel, -1)["control"],
                        "baskets": _basket(scores, panel, -1), "versions": versions,
                        "validation": comparison["rows"], "coverage": coverage,
                        "selection": comparison["winner"], "qualified": comparison["qualified"]}
            history = _track(pool, horizon, panel, snapshot, datetime.now(CST))
        else:
            history = get_history(pool, horizon)
        return {**comparison, "same_factors": set(versions["seed"]) == set(versions["active"]),
                "history": history, "coverage": coverage, "pool": pool, "size": len(frames),
                "horizon": horizon, "asof": expected, "training_days": start}
    finally:
        _LOCK.release()


def scheduled_comparison():
    now = datetime.now(CST)
    if not is_session(now.date()) or now.strftime("%H:%M") < "15:10":
        raise ValueError("策略对照需在交易日北京时间 15:10 之后运行")
    loaded = None
    actions = []
    for horizon in (5, 10):
        history = get_history("ashare_peer", horizon)
        day = now.date().isoformat()
        if (history["signal"] and history["signal"] >= day) or (history["due"] and history["due"] > day):
            history["action"] = "保留已冻结对照，未到期免重训"
        else:
            if loaded is None:
                loaded = load_pool_frames("ashare_peer", lookback_days=480, force_refresh=True)
            result = run_comparison(horizon=horizon, track=True, _loaded=loaded)
            history = result["history"]
        alerts = [MODELS[m] for m, item in history.get("health", {}).items()
                  if item["status"] == "alert" or (history.get("protocol") == PROTOCOL
                                                  and horizon == 5 and item.get("paused"))]
        warning = " · 持续落后 " + "、".join(alerts) if alerts else ""
        actions.append(f"{horizon} 日 {history['action']}{warning}")
    return {"date": now.date().isoformat(), "action": "，".join(actions)}
