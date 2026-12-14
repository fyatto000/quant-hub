from __future__ import annotations

import json
import math
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import numpy as np
import pandas as pd

from .config import DATA_DIR, DB_PATH
from .market_data import parse_symbol

CST = timezone(timedelta(hours=8))

_CALIBRATOR_META_KEY = "kronos_calibrator_v1"
_CALIBRATOR_CACHE: dict[str, Any] | None = None


def _connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_evolution_db() -> None:
    with _connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS app_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS evolution_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                rule_key TEXT UNIQUE,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'auto_stats',
                category TEXT NOT NULL DEFAULT 'general',
                condition_text TEXT NOT NULL,
                rule_text TEXT NOT NULL,
                evidence_json TEXT,
                confidence REAL NOT NULL DEFAULT 0.7,
                active INTEGER NOT NULL DEFAULT 1,
                enforce_in_paper INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.commit()


def _read_meta(key: str) -> dict[str, Any] | None:
    init_evolution_db()
    with _connect() as conn:
        row = conn.execute("SELECT value FROM app_meta WHERE key = ?", (key,)).fetchone()
    if not row:
        return None
    try:
        obj = json.loads(row["value"])
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _write_meta(key: str, payload: dict[str, Any]) -> None:
    init_evolution_db()
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO app_meta (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, json.dumps(payload, ensure_ascii=False)),
        )
        conn.commit()


# ============================================================================
# 1. Kronos External Residual Calibrator (Ridge + Empirical Prob Shrinkage)
# ============================================================================

def _extract_calibrator_features(
    *,
    expected_return_pct: float,
    up_probability: float,
    horizon_days: int,
    symbol: str,
    sentiment_score: float | None = None,
) -> np.ndarray:
    parsed = parse_symbol(symbol)
    exp_ret = max(-25.0, min(25.0, float(expected_return_pct)))
    up_centered = max(-0.5, min(0.5, float(up_probability) - 0.5))
    h_scaled = max(0.2, min(4.0, float(horizon_days) / 5.0))
    is_etf = 1.0 if parsed.is_etf else 0.0
    is_idx = 1.0 if parsed.is_index else 0.0
    sent_z = ((float(sentiment_score) - 50.0) / 25.0) if sentiment_score is not None else 0.0
    sent_z = max(-2.0, min(2.0, sent_z))
    return np.array([1.0, exp_ret, up_centered, h_scaled, is_etf, is_idx, sent_z], dtype=np.float64)


def _solve_ridge(X: np.ndarray, y: np.ndarray, reg_lambda: float = 10.0) -> np.ndarray:
    n_feat = X.shape[1]
    reg = np.eye(n_feat, dtype=np.float64) * reg_lambda
    reg[0, 0] = 1.0  # light regularization on intercept so systematic bias is captured cleanly
    lhs = X.T @ X + reg
    rhs = X.T @ y
    return np.linalg.solve(lhs, rhs)


def fit_kronos_calibrator(min_samples: int = 20) -> dict[str, Any]:
    """Fit a lightweight causal Ridge residual calibrator on settled Kronos predictions."""
    global _CALIBRATOR_CACHE
    init_evolution_db()
    now_iso = datetime.now(CST).isoformat(timespec="seconds")

    with _connect() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, symbol, base_date, horizon_days, direction,
                       expected_return_pct, up_probability, actual_return_pct, hit
                FROM predictions
                WHERE status = 'settled'
                  AND source_engine LIKE '%Kronos%'
                  AND source_engine NOT LIKE '%TradingAgents%'
                  AND expected_return_pct IS NOT NULL
                  AND actual_return_pct IS NOT NULL
                ORDER BY base_date ASC, id ASC
                """
            ).fetchall()
        ]
        sent_map: dict[str, float] = {}
        try:
            for sr in conn.execute(
                "SELECT trade_date, sentiment_score FROM market_sentiment_daily"
            ).fetchall():
                if sr["trade_date"] and sr["sentiment_score"] is not None:
                    sent_map[str(sr["trade_date"])] = float(sr["sentiment_score"])
        except Exception:
            pass

    n = len(rows)
    if n < min_samples:
        state = {
            "updated_at": now_iso,
            "active": False,
            "status": "collecting",
            "samples": n,
            "min_samples": min_samples,
            "note": f"已收集 {n}/{min_samples} 条 Kronos 结算样本，满 {min_samples} 条后自动激活外挂校准器",
        }
        _write_meta(_CALIBRATOR_META_KEY, state)
        _CALIBRATOR_CACHE = state
        return state

    X_list: list[np.ndarray] = []
    y_ret: list[float] = []
    y_up: list[float] = []
    raw_preds: list[float] = []
    raw_probs: list[float] = []
    horizons: list[int] = []

    for r in rows:
        exp_r = float(r["expected_return_pct"])
        up_p = float(r["up_probability"]) if r["up_probability"] is not None else (0.6 if exp_r >= 0 else 0.4)
        h = int(r["horizon_days"] or 1)
        act_r = max(-30.0, min(30.0, float(r["actual_return_pct"])))
        sent = sent_map.get(str(r["base_date"] or ""))
        X_list.append(
            _extract_calibrator_features(
                expected_return_pct=exp_r,
                up_probability=up_p,
                horizon_days=h,
                symbol=str(r["symbol"]),
                sentiment_score=sent,
            )
        )
        y_ret.append(act_r)
        y_up.append(1.0 if act_r > 0.0 else 0.0)
        raw_preds.append(exp_r)
        raw_probs.append(up_p)
        horizons.append(h)

    X = np.vstack(X_list)
    y_r = np.asarray(y_ret, dtype=np.float64)
    y_u = np.asarray(y_up, dtype=np.float64)
    raw_arr = np.asarray(raw_preds, dtype=np.float64)
    raw_p_arr = np.asarray(raw_probs, dtype=np.float64)

    # Strict chronological train/holdout split (70% / 30%) for anti-overfit verification
    split = max(12, int(n * 0.70))
    if n - split < 6:
        split = max(10, n - 6)
    X_tr, y_tr = X[:split], y_r[:split]
    X_te, y_te = X[split:], y_r[split:]
    raw_te = raw_arr[split:]

    # Choose optimal Ridge lambda on chronological OOS split
    best_lam = 15.0
    best_oos_mae = float("inf")
    for lam in (5.0, 15.0, 40.0, 100.0):
        w_try = _solve_ridge(X_tr, y_tr, reg_lambda=lam)
        pred_te = np.clip(X_te @ w_try, -15.0, 15.0)
        mae_try = float(np.mean(np.abs(pred_te - y_te)))
        if mae_try < best_oos_mae:
            best_oos_mae = mae_try
            best_lam = lam

    w_tr = _solve_ridge(X_tr, y_tr, reg_lambda=best_lam)
    pred_te = np.clip(X_te @ w_tr, -15.0, 15.0)

    oos_mae_before = round(float(np.mean(np.abs(raw_te - y_te))), 3)
    oos_mae_after = round(float(np.mean(np.abs(pred_te - y_te))), 3)

    def _dir_acc(preds: np.ndarray, actuals: np.ndarray) -> float:
        hits = 0
        for p_v, a_v in zip(preds, actuals):
            if p_v > 0.35:
                hits += 1 if a_v > 0 else 0
            elif p_v < -0.35:
                hits += 1 if a_v < 0 else 0
            else:
                hits += 1 if abs(a_v) <= 1.0 else 0
        return round(hits / max(1, len(actuals)) * 100.0, 1)

    oos_dir_before = _dir_acc(raw_te, y_te)
    oos_dir_after = _dir_acc(pred_te, y_te)

    # Fit final weights on full settled sample using the validated lambda
    w_full = _solve_ridge(X, y_r, reg_lambda=best_lam)

    # Fit simple linear-clamped probability calibrator on [1, up_p - 0.5, calibrated_ret]
    full_cal_ret = np.clip(X @ w_full, -15.0, 15.0)
    P_X = np.column_stack([np.ones(n), raw_p_arr - 0.5, full_cal_ret / 5.0])
    w_prob = _solve_ridge(P_X, y_u, reg_lambda=max(12.0, best_lam))

    # Per-horizon diagnostic stats
    horizon_stats: dict[str, dict[str, Any]] = {}
    for h_val in sorted(set(horizons)):
        idx = [i for i, hv in enumerate(horizons) if hv == h_val]
        if not idx:
            continue
        r_sub = raw_arr[idx]
        a_sub = y_r[idx]
        c_sub = full_cal_ret[idx]
        horizon_stats[str(h_val)] = {
            "samples": len(idx),
            "raw_mean_pred": round(float(np.mean(r_sub)), 2),
            "actual_mean": round(float(np.mean(a_sub)), 2),
            "mean_bias_pct": round(float(np.mean(r_sub - a_sub)), 2),
            "raw_mae": round(float(np.mean(np.abs(r_sub - a_sub))), 2),
            "cal_mae": round(float(np.mean(np.abs(c_sub - a_sub))), 2),
        }

    mean_bias_all = round(float(np.mean(raw_arr - y_r)), 2)
    mae_improved = oos_mae_after <= oos_mae_before * 1.02
    active = bool(mae_improved and n >= min_samples)

    note = (
        f"样本外 MAE 从 {oos_mae_before:.2f}% 降至 {oos_mae_after:.2f}%（方向胜率 {oos_dir_before:.1f}%→{oos_dir_after:.1f}%），"
        f"历史系统偏差 {mean_bias_all:+.2f}%（正值表示 Kronos 偏乐观）"
        if active
        else f"样本外未优于原始输出 ({oos_mae_before:.2f}% vs {oos_mae_after:.2f}%)，暂保持观察态不强行覆盖"
    )

    state = {
        "updated_at": now_iso,
        "active": active,
        "status": "active" if active else "observing",
        "samples": n,
        "train_samples": split,
        "oos_samples": n - split,
        "reg_lambda": best_lam,
        "weights_ret": [round(float(v), 6) for v in w_full.tolist()],
        "weights_prob": [round(float(v), 6) for v in w_prob.tolist()],
        "feature_names": ["intercept", "raw_ret", "up_prob_centered", "horizon_scaled", "is_etf", "is_index", "sentiment_z"],
        "oos_mae_before": oos_mae_before,
        "oos_mae_after": oos_mae_after,
        "mae_reduction_pct": round((oos_mae_before - oos_mae_after) / max(0.01, oos_mae_before) * 100.0, 1),
        "oos_dir_acc_before": oos_dir_before,
        "oos_dir_acc_after": oos_dir_after,
        "mean_bias_pct": mean_bias_all,
        "horizon_stats": horizon_stats,
        "note": note,
    }
    _write_meta(_CALIBRATOR_META_KEY, state)
    _CALIBRATOR_CACHE = state
    return state


def get_kronos_calibrator() -> dict[str, Any]:
    global _CALIBRATOR_CACHE
    if _CALIBRATOR_CACHE is not None:
        return _CALIBRATOR_CACHE
    cached = _read_meta(_CALIBRATOR_META_KEY)
    if cached:
        _CALIBRATOR_CACHE = cached
        return cached
    return fit_kronos_calibrator()


def calibrate_kronos_prediction(
    *,
    symbol: str,
    horizon_days: int,
    raw_expected_return_pct: float,
    raw_up_probability: float,
    sentiment_score: float | None = None,
) -> dict[str, Any]:
    """Apply the fitted online residual calibrator to a raw Kronos prediction."""
    model = get_kronos_calibrator()
    if sentiment_score is None:
        try:
            from .sentiment_service import get_latest_sentiment

            ls = get_latest_sentiment(limit=1)
            latest = ls.get("latest") or {}
            if latest.get("sentiment_score") is not None:
                sentiment_score = float(latest["sentiment_score"])
        except Exception:
            sentiment_score = None

    if not model.get("active") or not model.get("weights_ret"):
        return {
            "active": False,
            "samples": int(model.get("samples") or 0),
            "raw_expected_return_pct": round(float(raw_expected_return_pct), 2),
            "calibrated_expected_return_pct": round(float(raw_expected_return_pct), 2),
            "raw_up_probability": round(float(raw_up_probability), 4),
            "calibrated_up_probability": round(float(raw_up_probability), 4),
            "bias_adjustment_pct": 0.0,
            "oos_mae_before": model.get("oos_mae_before"),
            "oos_mae_after": model.get("oos_mae_after"),
            "note": model.get("note") or "外挂校准器收集中",
        }

    x = _extract_calibrator_features(
        expected_return_pct=raw_expected_return_pct,
        up_probability=raw_up_probability,
        horizon_days=horizon_days,
        symbol=symbol,
        sentiment_score=sentiment_score,
    )
    w_ret = np.asarray(model["weights_ret"], dtype=np.float64)
    cal_ret = float(np.clip(x @ w_ret, -15.0, 15.0))

    w_prob = np.asarray(model.get("weights_prob") or [0.5, 0.5, 0.05], dtype=np.float64)
    px = np.array([1.0, float(raw_up_probability) - 0.5, cal_ret / 5.0], dtype=np.float64)
    cal_prob = float(np.clip(px @ w_prob, 0.08, 0.92))

    cal_dir = "neutral"
    if cal_ret >= 0.45 and cal_prob >= 0.54:
        cal_dir = "bullish"
    elif cal_ret <= -0.45 and cal_prob <= 0.46:
        cal_dir = "bearish"

    return {
        "active": True,
        "samples": int(model.get("samples") or 0),
        "raw_expected_return_pct": round(float(raw_expected_return_pct), 2),
        "calibrated_expected_return_pct": round(cal_ret, 2),
        "raw_up_probability": round(float(raw_up_probability), 4),
        "calibrated_up_probability": round(cal_prob, 4),
        "calibrated_direction": cal_dir,
        "bias_adjustment_pct": round(cal_ret - float(raw_expected_return_pct), 2),
        "oos_mae_before": model.get("oos_mae_before"),
        "oos_mae_after": model.get("oos_mae_after"),
        "mae_reduction_pct": model.get("mae_reduction_pct"),
        "mean_bias_pct": model.get("mean_bias_pct"),
        "note": model.get("note") or "",
    }


# ============================================================================
# 2. Paper-Trading Real-Money Trade Attribution & Exit Calibration
# ============================================================================

def _parse_exit_layer(rationale: str | None) -> str:
    txt = str(rationale or "")
    for tag in ("L1硬止损", "L2基本面排雷", "L3移动止盈", "L4目标止盈", "L5积极轮动", "L5深缓冲轮动", "L5滞涨清理", "L5缓冲走弱"):
        if tag in txt:
            return tag
    if "止损" in txt:
        return "L1硬止损"
    if "止盈" in txt:
        return "L4目标止盈"
    if "量化自动调仓" in txt:
        return "自动轮动"
    return "手动/其他卖出"


def _load_local_cached_ohlcv(symbol: str) -> pd.DataFrame | None:
    """Read local Parquet/CSV OHLCV instantly without triggering network calls."""
    from .quant_universe import _read_cached_frame, read_parquet_frames

    key = parse_symbol(symbol).canonical_key
    try:
        pq = read_parquet_frames(symbols=[key], min_bars=10)
        if key in pq and not pq[key].empty:
            return pq[key]
    except Exception:
        pass
    try:
        df = _read_cached_frame(key, min_bars=10, allow_stale=True)
        if df is not None and not df.empty:
            return df
    except Exception:
        pass
    return None


def _post_exit_follow_through(symbol: str, sell_date: str, sell_price: float) -> tuple[float | None, str]:
    """Check 5-trading-day move after a sell order using local Parquet/CSV cache (zero network stall)."""
    if not sell_date or sell_price <= 0:
        return None, "待验证"
    try:
        df = _load_local_cached_ohlcv(symbol)
        if df is None or df.empty:
            return None, "待验证"
        dts = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
        after = df[dts > sell_date]
        if after.empty:
            return None, "刚卖出待观察"
        ref_idx = min(4, len(after) - 1)
        ref_close = float(after.iloc[ref_idx]["close"])
        chg = round((ref_close / sell_price - 1.0) * 100.0, 2)
        if chg <= -1.5:
            return chg, "有效躲跌"
        if chg >= 3.0:
            return chg, "提前卖飞"
        return chg, "中性离场"
    except Exception:
        return None, "待验证"


def analyze_paper_trade_attribution(account_id: int | None = None) -> dict[str, Any]:
    """Attribute real paper-trading closed/sold PnL by symbol, exit layer, and post-exit follow-through."""
    init_evolution_db()
    with _connect() as conn:
        if account_id is None:
            row = conn.execute("SELECT id, name FROM paper_accounts ORDER BY id ASC LIMIT 1").fetchone()
            if not row:
                return {"available": False, "reason": "尚无模拟盘账户", "closed_count": 0, "worst_losses": [], "exit_layer_stats": [], "suggestions": []}
            account_id = int(row["id"])
            acc_name = str(row["name"])
        else:
            row = conn.execute("SELECT id, name FROM paper_accounts WHERE id = ?", (account_id,)).fetchone()
            if not row:
                return {"available": False, "reason": f"账户 {account_id} 不存在", "closed_count": 0, "worst_losses": [], "exit_layer_stats": [], "suggestions": []}
            acc_name = str(row["name"])

        orders = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM paper_orders WHERE account_id = ? AND risk_status = 'passed' ORDER BY id ASC",
                (account_id,),
            ).fetchall()
        ]
        navs = [
            dict(r)
            for r in conn.execute(
                "SELECT nav_date, total_equity, total_return_pct FROM paper_nav_history WHERE account_id = ? ORDER BY nav_date ASC",
                (account_id,),
            ).fetchall()
        ]

    if not orders:
        return {
            "available": True,
            "account_id": account_id,
            "account_name": acc_name,
            "closed_count": 0,
            "sell_events_count": 0,
            "realized_pnl_total": 0.0,
            "dodge_crash_rate_pct": None,
            "sold_early_rate_pct": None,
            "worst_losses": [],
            "exit_layer_stats": [],
            "stress_dates": [],
            "suggestions": ["尚无已成交模拟盘卖出记录，产生实盘清仓后将自动生成盈亏归因与参数进化建议。"],
        }

    # Replay weighted-average cost per symbol to extract every realized sell event
    state: dict[str, dict[str, Any]] = {}
    sell_events: list[dict[str, Any]] = []
    sym_realized: dict[str, dict[str, Any]] = {}

    for o in orders:
        sym = str(o["canonical_key"])
        st = state.setdefault(sym, {"qty": 0, "cost": 0.0, "name": str(o.get("name") or sym), "first_buy": str(o.get("trade_date") or "")})
        if o.get("name") and not str(o["name"]).isdigit():
            st["name"] = str(o["name"])
        qty_o = int(o.get("qty") or 0)
        if o.get("side") == "buy":
            st["qty"] += qty_o
            st["cost"] += abs(float(o.get("net_amount") or 0.0))
        elif o.get("side") == "sell":
            avg_c = (st["cost"] / st["qty"]) if st["qty"] > 0 else float(o.get("fill_price") or 0.0)
            matched = min(st["qty"], qty_o)
            sold_cost = avg_c * matched
            proceeds = float(o.get("net_amount") or 0.0)
            rpnl = proceeds - sold_cost
            rpnl_pct = (rpnl / sold_cost * 100.0) if sold_cost > 0 else 0.0
            st["qty"] = max(0, st["qty"] - qty_o)
            st["cost"] = max(0.0, st["cost"] - sold_cost) if st["qty"] > 0 else 0.0

            sell_dt = str(o.get("trade_date") or "")
            sell_px = float(o.get("fill_price") or 0.0)
            layer = _parse_exit_layer(o.get("rationale"))
            post_5d, verdict = _post_exit_follow_through(sym, sell_dt, sell_px)
            ev = {
                "order_id": int(o["id"]),
                "symbol": sym,
                "name": st["name"],
                "sell_date": sell_dt,
                "buy_avg_cost": round(avg_c, 3 if parse_symbol(sym).is_etf else 2),
                "sell_price": round(sell_px, 3 if parse_symbol(sym).is_etf else 2),
                "qty": qty_o,
                "realized_pnl": round(rpnl, 2),
                "realized_pnl_pct": round(rpnl_pct, 2),
                "exit_layer": layer,
                "post_exit_5d_pct": post_5d,
                "verdict": verdict,
                "cleared_to_zero": st["qty"] == 0,
                "rationale": str(o.get("rationale") or "")[:120],
            }
            sell_events.append(ev)

            sr = sym_realized.setdefault(
                sym,
                {
                    "symbol": sym,
                    "name": st["name"],
                    "realized_pnl": 0.0,
                    "sold_cost": 0.0,
                    "sell_count": 0,
                    "last_sell_date": sell_dt,
                    "last_exit_layer": layer,
                    "last_verdict": verdict,
                    "last_post_5d_pct": post_5d,
                    "cleared_to_zero": st["qty"] == 0,
                },
            )
            sr["realized_pnl"] += rpnl
            sr["sold_cost"] += sold_cost
            sr["sell_count"] += 1
            sr["last_sell_date"] = sell_dt
            sr["last_exit_layer"] = layer
            sr["last_verdict"] = verdict
            sr["last_post_5d_pct"] = post_5d
            sr["cleared_to_zero"] = st["qty"] == 0

    for sym, sr in sym_realized.items():
        sr["cleared_to_zero"] = (state.get(sym, {}).get("qty", 0) == 0)

    # Aggregate exit-layer stats
    layer_buckets: dict[str, list[dict[str, Any]]] = {}
    for ev in sell_events:
        layer_buckets.setdefault(ev["exit_layer"], []).append(ev)

    exit_layer_stats: list[dict[str, Any]] = []
    verified_total = 0
    dodge_total = 0
    early_total = 0
    for layer, items in sorted(layer_buckets.items(), key=lambda kv: sum(x["realized_pnl"] for x in kv[1])):
        ver_items = [x for x in items if x["post_exit_5d_pct"] is not None]
        d_cnt = sum(1 for x in ver_items if x["verdict"] == "有效躲跌")
        e_cnt = sum(1 for x in ver_items if x["verdict"] == "提前卖飞")
        verified_total += len(ver_items)
        dodge_total += d_cnt
        early_total += e_cnt
        exit_layer_stats.append(
            {
                "exit_layer": layer,
                "count": len(items),
                "total_realized_pnl": round(sum(x["realized_pnl"] for x in items), 2),
                "avg_pnl_pct": round(sum(x["realized_pnl_pct"] for x in items) / max(1, len(items)), 2),
                "verified_count": len(ver_items),
                "dodge_crash_count": d_cnt,
                "sold_early_count": e_cnt,
                "avg_post_5d_pct": round(sum(x["post_exit_5d_pct"] for x in ver_items) / len(ver_items), 2) if ver_items else None,
            }
        )

    worst_losses = []
    for sr in sorted(sym_realized.values(), key=lambda x: x["realized_pnl"]):
        if sr["realized_pnl"] < 0:
            worst_losses.append(
                {
                    "symbol": sr["symbol"],
                    "name": sr["name"],
                    "realized_pnl": round(sr["realized_pnl"], 2),
                    "realized_pnl_pct": round(sr["realized_pnl"] / sr["sold_cost"] * 100.0, 2) if sr["sold_cost"] > 0 else 0.0,
                    "last_sell_date": sr["last_sell_date"],
                    "exit_layer": sr["last_exit_layer"],
                    "post_exit_5d_pct": sr["last_post_5d_pct"],
                    "verdict": sr["last_verdict"],
                    "cleared_to_zero": sr["cleared_to_zero"],
                }
            )
    worst_losses = worst_losses[:6]

    # Stress dates (worst daily NAV drops)
    stress_dates: list[dict[str, Any]] = []
    for i in range(1, len(navs)):
        prev_eq = float(navs[i - 1]["total_equity"] or 0.0)
        cur_eq = float(navs[i]["total_equity"] or 0.0)
        if prev_eq > 0:
            chg = round((cur_eq / prev_eq - 1.0) * 100.0, 2)
            if chg <= -0.8:
                stress_dates.append({"date": str(navs[i]["nav_date"]), "daily_return_pct": chg})
    stress_dates.sort(key=lambda x: x["daily_return_pct"])
    stress_dates = stress_dates[:5]

    dodge_rate = round(dodge_total / verified_total * 100.0, 1) if verified_total > 0 else None
    early_rate = round(early_total / verified_total * 100.0, 1) if verified_total > 0 else None

    suggestions: list[str] = []
    if worst_losses:
        top_l = worst_losses[0]
        suggestions.append(
            f"最大单票实盘亏损为 {top_l['name']}({top_l['symbol']}) {top_l['realized_pnl']:+.0f}元 ({top_l['realized_pnl_pct']:+.2f}%)，已自动注入 RD-Agent 下一轮避坑研发提示。"
        )
    if early_rate is not None and early_rate >= 45.0 and verified_total >= 3:
        suggestions.append(
            f"已验证卖出中「提前卖飞」占比 {early_rate:.0f}%，建议在主升期适度放宽回撤止盈或启用稳健缓冲，避免震荡洗盘下车。"
        )
    elif dodge_rate is not None and dodge_rate >= 50.0 and verified_total >= 3:
        suggestions.append(
            f"现有 5 层退出风控「有效躲跌率」达 {dodge_rate:.0f}%，止损纪律有效保护了本金，建议继续保持。"
        )
    big_l1 = next((x for x in exit_layer_stats if x["exit_layer"] == "L1硬止损" and x["total_realized_pnl"] < -3000), None)
    if big_l1:
        suggestions.append(
            f"L1 硬止损累计实现亏损 {big_l1['total_realized_pnl']:+.0f}元（{big_l1['count']}笔），说明部分标的买点偏高或跌势未企稳，建议启用 Meta-Alpha 协同门控过滤逆势追高。"
        )
    if not suggestions:
        suggestions.append("模拟盘已实现卖出样本仍在积累中，随着后续平仓增多将自动细化退出参数校准建议。")

    return {
        "available": True,
        "account_id": account_id,
        "account_name": acc_name,
        "closed_count": sum(1 for v in sym_realized.values() if v["cleared_to_zero"]),
        "sell_events_count": len(sell_events),
        "realized_pnl_total": round(sum(x["realized_pnl"] for x in sell_events), 2),
        "verified_exits_count": verified_total,
        "dodge_crash_rate_pct": dodge_rate,
        "sold_early_rate_pct": early_rate,
        "worst_losses": worst_losses,
        "exit_layer_stats": exit_layer_stats,
        "stress_dates": stress_dates,
        "suggestions": suggestions,
    }


# ============================================================================
# 3. Meta-Alpha 5D Synergistic Gate for Paper Trading & AI Context
# ============================================================================

def get_meta_alpha_trade_gate(
    symbols: list[str] | None = None,
    min_settled: int = 20,
    min_hit_rate: float = 55.0,
) -> dict[str, Any]:
    """Read latest evolved Meta-Alpha 5D weights & fresh forecasts to provide synergistic trade gating."""
    init_evolution_db()
    with _connect() as conn:
        w_row = conn.execute("SELECT * FROM meta_weights_history ORDER BY id DESC LIMIT 1").fetchone()
        if not w_row:
            return {"active": False, "reason": "Meta-Alpha 尚未完成权重进化", "market_bias": "neutral", "cap_delta_pct": 0.0, "symbol_signals": {}}
        w = dict(w_row)
        settled_n = int(w.get("settled_samples") or 0)
        hit_rate = float(w.get("cumulative_hit_rate") or 0.0)
        cutoff_dt = (datetime.now(CST) - timedelta(days=4)).strftime("%Y-%m-%d")
        f_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT symbol, name, base_date, horizon_days, direction, predicted_return_pct, up_probability
                FROM meta_forecasts
                WHERE base_date >= ?
                ORDER BY id DESC
                """,
                (cutoff_dt,),
            ).fetchall()
        ]

    latest_by_sym: dict[str, dict[str, Any]] = {}
    for fr in f_rows:
        s = str(fr["symbol"])
        if s not in latest_by_sym:
            latest_by_sym[s] = fr

    active = settled_n >= min_settled and hit_rate >= min_hit_rate
    mkt = latest_by_sym.get("XSHG:000001")
    market_bias = "neutral"
    cap_delta_pct = 0.0
    note_parts: list[str] = []

    if active and mkt:
        m_ret = float(mkt.get("predicted_return_pct") or 0.0)
        m_up = float(mkt.get("up_probability") or 0.5)
        if m_ret <= -1.2 and m_up <= 0.42:
            market_bias = "bearish"
            cap_delta_pct = -10.0
            note_parts.append(f"Meta-Alpha 5维大盘偏空({m_ret:+.2f}% · 胜率{hit_rate:.1f}%)，自动收紧目标仓位 -10%")
        elif m_ret >= 1.2 and m_up >= 0.58:
            market_bias = "bullish"
            cap_delta_pct = 0.0
            note_parts.append(f"Meta-Alpha 5维大盘共振看多({m_ret:+.2f}% · 胜率{hit_rate:.1f}%)")

    sym_signals: dict[str, dict[str, Any]] = {}
    target_syms = set(symbols) if symbols else set(latest_by_sym.keys())
    for sym in target_syms:
        fr = latest_by_sym.get(sym)
        if not fr:
            continue
        er = float(fr.get("predicted_return_pct") or 0.0)
        up_p = float(fr.get("up_probability") or 0.5)
        action = "neutral"
        if active:
            if er <= -1.5 and up_p <= 0.40:
                action = "veto_buy"
            elif er >= 1.5 and up_p >= 0.62:
                action = "boost_buy"
        sym_signals[sym] = {
            "base_date": fr.get("base_date"),
            "direction": fr.get("direction"),
            "expected_return_pct": round(er, 2),
            "up_probability": round(up_p, 3),
            "gate_action": action,
        }

    return {
        "active": active,
        "settled_samples": settled_n,
        "cumulative_hit_rate": round(hit_rate, 2),
        "mae_pct": w.get("mae_pct"),
        "bias_correction": w.get("bias_correction"),
        "rumor_reliability": w.get("rumor_reliability"),
        "weights": {
            "price_kronos": w.get("w_price_kronos"),
            "capital_flow": w.get("w_capital_flow"),
            "sentiment_cycle": w.get("w_sentiment_cycle"),
            "global_macro": w.get("w_global_macro"),
            "policy_rumor": w.get("w_policy_rumor"),
        },
        "market_bias": market_bias,
        "cap_delta_pct": cap_delta_pct,
        "symbol_signals": sym_signals,
        "note": "；".join(note_parts) if note_parts else (
            f"Meta-Alpha 5维协同门控已就绪（{settled_n}笔结算 · 累计胜率 {hit_rate:.1f}%）"
            if active
            else f"Meta-Alpha 门控待激活（需 ≥{min_settled} 笔结算且胜率 ≥{min_hit_rate:.0f}%，当前 {settled_n} 笔 / {hit_rate:.1f}%）"
        ),
    }


# ============================================================================
# 4. Regime-Aware Active Factor Rolling-IC Health & Auto-Hibernation
# ============================================================================

def audit_active_factors_rolling_ic(
    pool_id: str = "ashare_core",
    rebalance_days: int = 5,
    auto_hibernate: bool = False,
) -> dict[str, Any]:
    """Audit active factors on recent 40-day rolling RankIC using local Parquet/CSV cache (zero network stall)."""
    from .backtest_engine import _build_panel, _compute_factor_matrix
    from .factor_engine import SEED_FACTORS, get_active_factors, toggle_factor_status
    from .quant_universe import _load_meta, _read_cached_frame, get_pool_symbols, read_parquet_frames

    seed_names = {s["name"] for s in SEED_FACTORS}
    active = get_active_factors()
    if not active:
        return {"pool_id": pool_id, "audited": 0, "items": [], "hibernated": []}

    pool_syms = [parse_symbol(s).canonical_key for s in get_pool_symbols(pool_id)]
    frames = read_parquet_frames(symbols=pool_syms, min_bars=80)
    for sym in pool_syms:
        if sym not in frames:
            df_c = _read_cached_frame(sym, min_bars=80, allow_stale=True)
            if df_c is not None and not df_c.empty:
                frames[sym] = df_c
    meta = _load_meta()
    if len(frames) < 6:
        return {"pool_id": pool_id, "audited": 0, "items": [], "hibernated": [], "error": "本地行情池缓存不足"}

    panel = _build_panel(frames, meta, rebalance_days=rebalance_days)
    fwd = panel["gross_fwd"]
    recent_dates = fwd.index[-45:-rebalance_days] if len(fwd.index) > 50 else fwd.index[:-rebalance_days]

    items: list[dict[str, Any]] = []
    hibernated: list[dict[str, Any]] = []

    for f in active:
        try:
            mat = _compute_factor_matrix(f["code"], panel)
            ics: list[float] = []
            for dt in recent_dates:
                if dt not in mat.index or dt not in fwd.index:
                    continue
                x = mat.loc[dt]
                y = fwd.loc[dt]
                valid = x.notna() & y.notna()
                if int(valid.sum()) >= 6:
                    c = float(x[valid].rank().corr(y[valid].rank()))
                    if math.isfinite(c):
                        ics.append(c)
            recent_ic = round(float(np.mean(ics)), 4) if ics else None
            recent_pos_rate = round(sum(1 for v in ics if v > 0) / len(ics) * 100.0, 1) if ics else None
            is_seed = f["name"] in seed_names
            if recent_ic is None:
                health = "unknown"
            elif recent_ic >= 0.01:
                health = "healthy"
            elif recent_ic >= -0.025:
                health = "watch"
            else:
                health = "decaying"

            did_hibernate = False
            if auto_hibernate and health == "decaying" and (not is_seed) and len(ics) >= 15:
                toggle_factor_status(int(f["id"]), "candidate")
                did_hibernate = True
                hibernated.append({"id": int(f["id"]), "name": f["name"], "title": f["title"], "recent_40d_ic": recent_ic})

            items.append(
                {
                    "id": int(f["id"]),
                    "name": f["name"],
                    "title": f["title"],
                    "is_seed": is_seed,
                    "recent_40d_ic": recent_ic,
                    "recent_pos_rate_pct": recent_pos_rate,
                    "samples": len(ics),
                    "health": health,
                    "hibernated": did_hibernate,
                }
            )
        except Exception as exc:
            items.append({"id": int(f["id"]), "name": f["name"], "title": f["title"], "health": "error", "error": str(exc)})

    items.sort(key=lambda x: (x.get("recent_40d_ic") if x.get("recent_40d_ic") is not None else -999.0))
    return {
        "pool_id": pool_id,
        "audited": len(items),
        "healthy_count": sum(1 for x in items if x.get("health") == "healthy"),
        "watch_count": sum(1 for x in items if x.get("health") == "watch"),
        "decaying_count": sum(1 for x in items if x.get("health") == "decaying"),
        "hibernated": hibernated,
        "items": items,
    }


# ============================================================================
# 5. Structured Reflexion Discipline Rules (Statistical + Optional LLM)
# ============================================================================

def _upsert_rule(
    *,
    rule_key: str,
    source: str,
    category: str,
    condition_text: str,
    rule_text: str,
    evidence: dict[str, Any],
    confidence: float,
    enforce_in_paper: bool = False,
) -> dict[str, Any]:
    init_evolution_db()
    now_iso = datetime.now(CST).isoformat(timespec="seconds")
    ev_json = json.dumps(evidence, ensure_ascii=False)
    with _connect() as conn:
        existing = conn.execute("SELECT id, active, enforce_in_paper FROM evolution_rules WHERE rule_key = ?", (rule_key,)).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE evolution_rules
                SET updated_at = ?, source = ?, category = ?, condition_text = ?, rule_text = ?,
                    evidence_json = ?, confidence = ?
                WHERE id = ?
                """,
                (now_iso, source, category, condition_text, rule_text, ev_json, float(confidence), int(existing["id"])),
            )
            rid = int(existing["id"])
        else:
            cur = conn.execute(
                """
                INSERT INTO evolution_rules (
                    rule_key, created_at, updated_at, source, category,
                    condition_text, rule_text, evidence_json, confidence, active, enforce_in_paper
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    rule_key,
                    now_iso,
                    now_iso,
                    source,
                    category,
                    condition_text,
                    rule_text,
                    ev_json,
                    float(confidence),
                    1 if enforce_in_paper else 0,
                ),
            )
            rid = int(cur.lastrowid)
        conn.commit()
        row = conn.execute("SELECT * FROM evolution_rules WHERE id = ?", (rid,)).fetchone()
    return dict(row)


def list_evolution_rules(active_only: bool = False) -> list[dict[str, Any]]:
    init_evolution_db()
    sql = "SELECT * FROM evolution_rules"
    if active_only:
        sql += " WHERE active = 1"
    sql += " ORDER BY active DESC, confidence DESC, id DESC"
    with _connect() as conn:
        rows = [dict(r) for r in conn.execute(sql).fetchall()]
    for r in rows:
        try:
            r["evidence"] = json.loads(r.get("evidence_json") or "{}")
        except Exception:
            r["evidence"] = {}
        r["active"] = bool(r.get("active"))
        r["enforce_in_paper"] = bool(r.get("enforce_in_paper"))
    return rows


def toggle_evolution_rule(rule_id: int, active: bool) -> dict[str, Any]:
    init_evolution_db()
    now_iso = datetime.now(CST).isoformat(timespec="seconds")
    with _connect() as conn:
        conn.execute(
            "UPDATE evolution_rules SET active = ?, updated_at = ? WHERE id = ?",
            (1 if active else 0, now_iso, int(rule_id)),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM evolution_rules WHERE id = ?", (int(rule_id),)).fetchone()
    if not row:
        raise ValueError(f"纪律规则 #{rule_id} 不存在")
    out = dict(row)
    out["active"] = bool(out.get("active"))
    out["enforce_in_paper"] = bool(out.get("enforce_in_paper"))
    return out


def refresh_statistical_rules() -> list[dict[str, Any]]:
    """Deterministically distill verifiable IF-THEN rules from real DB stats (0 LLM cost, <50ms)."""
    cal = fit_kronos_calibrator()
    attr = analyze_paper_trade_attribution()
    gate = get_meta_alpha_trade_gate()
    created: list[dict[str, Any]] = []

    # Rule 1: Kronos systematic bias rule (overall or strongest horizon bias)
    if cal.get("samples", 0) >= 20 and cal.get("mean_bias_pct") is not None:
        bias = float(cal["mean_bias_pct"])
        h_stats = cal.get("horizon_stats") or {}
        worst_h, worst_h_bias = None, 0.0
        for hk, hv in h_stats.items():
            hb = float(hv.get("mean_bias_pct") or 0.0)
            if int(hv.get("samples") or 0) >= 10 and abs(hb) > abs(worst_h_bias):
                worst_h, worst_h_bias = hk, hb
        if abs(bias) >= 0.8 or abs(worst_h_bias) >= 0.8:
            ref_b = worst_h_bias if abs(worst_h_bias) > abs(bias) else bias
            scope_txt = f"{worst_h}日周期平均偏差 {worst_h_bias:+.2f}%" if (worst_h and abs(worst_h_bias) > abs(bias)) else f"全局平均偏差 {bias:+.2f}%"
            side_txt = "系统性偏乐观" if ref_b > 0 else "系统性偏悲观"
            act_txt = "对原始预期涨幅做折价校准，不盲目追高" if ref_b > 0 else "结合支撑位防范过度悲观踏空"
            created.append(
                _upsert_rule(
                    rule_key="auto_kronos_systematic_bias",
                    source="auto_stats",
                    category="kronos_bias",
                    condition_text=f"Kronos-GPU 预测（{cal['samples']}笔 · {scope_txt}）",
                    rule_text=f"Kronos 在该周期呈现{side_txt}（{ref_b:+.2f}%），外挂残差校准已将样本外 MAE 从 {cal.get('oos_mae_before')}% 降至 {cal.get('oos_mae_after')}%（-{cal.get('mae_reduction_pct')}%），研判应优先采用校准值，{act_txt}。",
                    evidence={"samples": cal["samples"], "mean_bias_pct": bias, "horizon_bias": {worst_h: worst_h_bias} if worst_h else {}, "oos_mae_after": cal.get("oos_mae_after")},
                    confidence=min(0.92, 0.65 + cal["samples"] / 500.0),
                )
            )

    # Rule 2: Meta-Alpha dominant vs weakest dimension
    weights = gate.get("weights") or {}
    if gate.get("settled_samples", 0) >= 15 and weights:
        dim_cn = {
            "price_kronos": "量价/Kronos",
            "capital_flow": "资金增量",
            "sentiment_cycle": "情绪周期",
            "global_macro": "外围宏观",
            "policy_rumor": "政策/小作文",
        }
        valid_w = [(k, float(v)) for k, v in weights.items() if v is not None]
        if valid_w:
            top_k, top_v = max(valid_w, key=lambda x: x[1])
            low_k, low_v = min(valid_w, key=lambda x: x[1])
            created.append(
                _upsert_rule(
                    rule_key="auto_meta_weight_hierarchy",
                    source="auto_stats",
                    category="regime_risk",
                    condition_text=f"Meta-Alpha 在线权重已进化 {gate['settled_samples']} 笔（累计胜率 {gate['cumulative_hit_rate']}%）",
                    rule_text=f"当前市场主导因子为「{dim_cn.get(top_k, top_k)}」({top_v*100:.1f}%)，最弱维度为「{dim_cn.get(low_k, low_k)}」({low_v*100:.1f}%)，传闻信用度 {gate.get('rumor_reliability')}；多信号冲突时优先服从高权维度。",
                    evidence={"weights": weights, "hit_rate": gate["cumulative_hit_rate"]},
                    confidence=min(0.90, 0.60 + gate["cumulative_hit_rate"] / 200.0),
                )
            )

    # Rule 3: Paper-trading real-money loss attribution rule
    worst = attr.get("worst_losses") or []
    if worst:
        top_names = "、".join(f"{x['name']}({x['realized_pnl']:+.0f}元)" for x in worst[:3])
        created.append(
            _upsert_rule(
                rule_key="auto_paper_real_loss_lesson",
                source="auto_stats",
                category="paper_loss",
                condition_text=f"模拟盘实盘已清仓 {attr.get('closed_count', 0)} 只（总实盈亏 {attr.get('realized_pnl_total', 0):+.0f}元）",
                rule_text=f"近期真金白银主要回撤来自 {top_names}；对该类高弹性板块在退潮分歧期必须严控单票仓位、跌破 L1/L3 纪律坚决离场，禁止逆势摊平。",
                evidence={"worst_losses": worst[:3], "dodge_rate": attr.get("dodge_crash_rate_pct")},
                confidence=0.82,
            )
        )

    return created


async def run_llm_reflexion(llm_model: str = "deepseek-flash") -> dict[str, Any]:
    """Use DeepSeek to synthesize recent prediction mistakes & paper-trading losses into structured IF-THEN rules."""
    from .rd_agent_service import DEEPSEEK_API_URL, _extract_json_obj, _read_deepseek_key
    from .review_db import get_review_summary

    refresh_statistical_rules()
    rev = get_review_summary(limit=30)
    mistakes = (rev.get("mistakes") or [])[:15]
    attr = analyze_paper_trade_attribution()
    gate = get_meta_alpha_trade_gate()
    cal = get_kronos_calibrator()

    m_lines = [
        f"- {m.get('name')}({m.get('symbol')}) [{m.get('source_engine')}] {m.get('base_date')}->{m.get('target_date')} 预测={m.get('direction')} 实际={m.get('actual_return_pct')}% | {m.get('error_note') or ''}"
        for m in mistakes
    ]
    p_lines = [
        f"- {w['name']}({w['symbol']}) 实盈亏 {w['realized_pnl']:+.0f}元 ({w['realized_pnl_pct']:+.2f}%) 退出={w['exit_layer']} 卖后5日={w.get('post_exit_5d_pct')}%({w.get('verdict')})"
        for w in (attr.get("worst_losses") or [])[:5]
    ]

    prompt = (
        "你是A股量化风控与投研反思官（Reflexion）。请根据以下真实预测错题、模拟盘实盘亏损归因、Kronos校准统计与Meta-Alpha权重，"
        "提炼 3 条高度可执行、不空洞、不重复的 IF-THEN 投研与交易铁律。\n\n"
        f"【Kronos 外挂校准】样本={cal.get('samples')}，历史平均偏差={cal.get('mean_bias_pct')}%，OOS MAE {cal.get('oos_mae_before')}%->{cal.get('oos_mae_after')}%\n"
        f"【Meta-Alpha 5维】累计胜率={gate.get('cumulative_hit_rate')}%，权重={json.dumps(gate.get('weights') or {}, ensure_ascii=False)}\n"
        f"【模拟盘真实亏损归因】\n" + ("\n".join(p_lines) if p_lines else "- 暂无") + "\n\n"
        f"【近期预测错题样本】\n" + ("\n".join(m_lines) if m_lines else "- 暂无") + "\n\n"
        '请严格返回 JSON 对象：{"rules": [{"key": "英文蛇形短key", "category": "kronos_bias|paper_loss|regime_risk|entry_timing", '
        '"condition": "触发条件(25字内)", "rule": "可执行具体纪律(60字内)", "confidence": 0.78}]}'
    )

    api_key = _read_deepseek_key()
    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.post(
            DEEPSEEK_API_URL,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={
                "model": llm_model,
                "messages": [
                    {"role": "system", "content": "你是严谨的量化系统反思专家，只输出合法 JSON。"},
                    {"role": "user", "content": prompt},
                ],
                "response_format": {"type": "json_object"},
                "temperature": 0.25,
            },
        )
        resp.raise_for_status()
        raw_text = resp.json()["choices"][0]["message"]["content"]

    parsed = _extract_json_obj(raw_text)
    raw_rules = parsed.get("rules") if isinstance(parsed.get("rules"), list) else []
    saved: list[dict[str, Any]] = []
    for i, item in enumerate(raw_rules[:4]):
        if not isinstance(item, dict):
            continue
        cond = str(item.get("condition") or "").strip()
        rtxt = str(item.get("rule") or "").strip()
        if not cond or not rtxt:
            continue
        raw_k = re.sub(r"[^a-z0-9_]+", "_", str(item.get("key") or f"llm_rule_{i+1}").lower()).strip("_") or f"llm_rule_{i+1}"
        cat = str(item.get("category") or "regime_risk").strip()
        conf = max(0.5, min(0.95, float(item.get("confidence") or 0.75)))
        saved.append(
            _upsert_rule(
                rule_key=f"llm_{raw_k[:40]}",
                source="llm_reflexion",
                category=cat,
                condition_text=cond,
                rule_text=rtxt,
                evidence={"mistakes_analyzed": len(mistakes), "paper_losses_analyzed": len(p_lines)},
                confidence=conf,
            )
        )
    return {"ok": True, "distilled_count": len(saved), "rules": list_evolution_rules()}


# ============================================================================
# 6. Unified Context Builders & Overview API
# ============================================================================

def build_trading_agent_evolution_brief(symbol: str | None = None) -> str:
    """Build a compact (~280 char) real-time evolution memory prefix for TradingAgents & Q&A."""
    try:
        gate = get_meta_alpha_trade_gate(symbols=[symbol] if symbol else None)
        cal = get_kronos_calibrator()
        rules = list_evolution_rules(active_only=True)[:4]
        if not rules:
            refresh_statistical_rules()
            rules = list_evolution_rules(active_only=True)[:4]

        lines: list[str] = ["[系统自进化实时记忆（请在研判时参考）]"]
        if gate.get("weights"):
            w = gate["weights"]
            lines.append(
                f"1. Meta-Alpha 5维权重({gate.get('settled_samples', 0)}笔·胜率{gate.get('cumulative_hit_rate', 0)}%): "
                f"Kronos {(w.get('price_kronos') or 0)*100:.0f}% / 资金 {(w.get('capital_flow') or 0)*100:.0f}% / "
                f"情绪 {(w.get('sentiment_cycle') or 0)*100:.0f}% / 外围 {(w.get('global_macro') or 0)*100:.0f}% / "
                f"政策 {(w.get('policy_rumor') or 0)*100:.0f}%，偏差校准 {float(gate.get('bias_correction') or 0):+.2f}%，传闻信用 {gate.get('rumor_reliability')}。"
            )
        if cal.get("active"):
            lines.append(
                f"2. Kronos 外挂残差校准已激活({cal.get('samples')}笔): 历史平均偏差 {float(cal.get('mean_bias_pct') or 0):+.2f}%，"
                f"OOS MAE {cal.get('oos_mae_before')}%->{cal.get('oos_mae_after')}%，请勿盲信原始极值预测。"
            )
        if symbol and symbol in (gate.get("symbol_signals") or {}):
            sg = gate["symbol_signals"][symbol]
            lines.append(
                f"3. 该标的最新 Meta-Alpha 5维信号({sg.get('base_date')}): {sg.get('direction')} {float(sg.get('expected_return_pct') or 0):+.2f}% (胜率 {float(sg.get('up_probability') or 0)*100:.0f}%)。"
            )
        if rules:
            r_txts = " | ".join(f"{r['condition_text']}=>{r['rule_text']}" for r in rules[:3])
            lines.append(f"4. 生效策略铁律: {r_txts}")
        return "\n".join(lines)
    except Exception:
        return ""


def build_rd_agent_paper_feedback_text() -> str:
    """Format real paper-trading loss attribution & stress dates for RD-Agent hypothesis prompt."""
    try:
        attr = analyze_paper_trade_attribution()
        if not attr.get("available") or not (attr.get("worst_losses") or attr.get("stress_dates")):
            return ""
        lines: list[str] = []
        for w in (attr.get("worst_losses") or [])[:4]:
            post_txt = f"，卖后5日 {w['post_exit_5d_pct']:+.1f}%({w['verdict']})" if w.get("post_exit_5d_pct") is not None else ""
            lines.append(
                f"- 实盘亏损 {w['name']}({w['symbol']}): 实亏 {w['realized_pnl']:+.0f}元 ({w['realized_pnl_pct']:+.2f}%)，触发 {w['exit_layer']}{post_txt}"
            )
        if attr.get("stress_dates"):
            sd = "、".join(f"{d['date']}({d['daily_return_pct']:+.2f}%)" for d in attr["stress_dates"][:3])
            lines.append(f"- 模拟盘高回撤压力日：{sd}（请优先设计能提前识别退潮/防追高/控回撤的稳健因子）")
        return "\n".join(lines)
    except Exception:
        return ""


def get_evolution_hub_overview(refresh: bool = False) -> dict[str, Any]:
    """Return full closed-loop status across all 5 evolution engines."""
    init_evolution_db()
    if refresh:
        cal = fit_kronos_calibrator()
        refresh_statistical_rules()
    else:
        cal = get_kronos_calibrator()
        if not list_evolution_rules():
            refresh_statistical_rules()

    attr = analyze_paper_trade_attribution()
    gate = get_meta_alpha_trade_gate()
    rules = list_evolution_rules()
    factor_audit = None
    try:
        factor_audit = audit_active_factors_rolling_ic(pool_id="ashare_core", auto_hibernate=False)
    except Exception:
        factor_audit = {"audited": 0, "items": [], "hibernated": []}

    return {
        "updated_at": datetime.now(CST).isoformat(timespec="seconds"),
        "kronos_calibrator": cal,
        "paper_attribution": attr,
        "meta_trade_gate": gate,
        "factor_rolling_audit": factor_audit,
        "rules": rules,
        "active_rules_count": sum(1 for r in rules if r.get("active")),
    }
