from __future__ import annotations

import math
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .backtest_engine import sanitize_json
from .config import DB_PATH, FUNDAMENTALS_PARQUET_PATH, OHLCV_CACHE_DIR, PARQUET_STORE_PATH
from .fundamentals_store import load_fundamentals_df
from .market_data import parse_symbol
from .quant_universe import (
    KNOWN_NAMES,
    POOLS,
    _load_meta,
    _read_cached_frame,
    _read_watchlist_keys,
    ensure_parquet_store,
    get_pool_symbols,
)

try:
    import polars as pl
except Exception:  # pragma: no cover
    pl = None  # type: ignore[assignment]


CONDITION_PRESETS: dict[str, dict[str, Any]] = {
    "breakout_bull": {
        "id": "breakout_bull",
        "label": "🔥 放量突破多头",
        "desc": "均线多头排列 + 放量 (>=1.2x) + 防追高 (5日<=15%, RSI<=78)",
        "params": {
            "ma_bull": True,
            "breakout_20d": False,
            "macd_golden": False,
            "min_vol_ratio": 1.2,
            "max_ret_5d": 15.0,
            "max_rsi": 78.0,
            "sort_by": "signal_score",
            "sort_asc": False,
        },
    },
    "steady_trend": {
        "id": "steady_trend",
        "label": "🛡️ 低波稳健趋势",
        "desc": "均线多头 + 年化波动率<=38% + RSI 45~72",
        "params": {
            "ma_bull": True,
            "max_ann_vol": 38.0,
            "min_rsi": 45.0,
            "max_rsi": 72.0,
            "sort_by": "signal_score",
            "sort_asc": False,
        },
    },
    "oversold_rebound": {
        "id": "oversold_rebound",
        "label": "💎 超跌企稳反弹",
        "desc": "RSI <= 45 + 20日回调状态 + 今日企稳收红",
        "params": {
            "max_rsi": 45.0,
            "min_pct_1d": 0.0,
            "max_ret_20d": 0.0,
            "sort_by": "rsi_14",
            "sort_asc": True,
        },
    },
    "active_etf": {
        "id": "active_etf",
        "label": "🚀 活跃 ETF 轮动",
        "desc": "仅 ETF + 20日正收益 + 日均成交额 >= 0.5 亿",
        "params": {
            "asset_type": "etf",
            "min_ret_20d": 0.0,
            "min_amount_yi": 0.5,
            "sort_by": "ret_20d_pct",
            "sort_asc": False,
        },
    },
    "value_quality": {
        "id": "value_quality",
        "label": "💎 低估高ROE白马",
        "desc": "仅 A 股 + 0<PE<=30 + ROE>=12% + 一键财务排雷",
        "params": {
            "asset_type": "stock",
            "max_pe": 30.0,
            "min_roe": 12.0,
            "exclude_risk_flags": True,
            "sort_by": "quality_score",
            "sort_asc": False,
        },
    },
    "gar_growth": {
        "id": "gar_growth",
        "label": "🌱 景气成长多头",
        "desc": "仅 A 股 + 均线多头 + 0<PE<=55 + 净利增速>=10% + 排雷",
        "params": {
            "asset_type": "stock",
            "ma_bull": True,
            "max_pe": 55.0,
            "min_profit_yoy": 10.0,
            "exclude_risk_flags": True,
            "sort_by": "signal_score",
            "sort_asc": False,
        },
    },
}

VALID_SORT_FIELDS = {
    "signal_score",
    "pct_1d_pct",
    "ret_5d_pct",
    "ret_20d_pct",
    "ret_60d_pct",
    "vol_ratio_5d",
    "rsi_14",
    "ann_vol_20d_pct",
    "avg_amount_5d_yi",
    "drawdown_60d_pct",
    "quality_score",
    "pe_ttm",
    "pb",
    "roe_pct",
    "profit_yoy_pct",
    "mkt_cap_yi",
    "div_yield_pct",
}


def _compute_composite_score(df: pd.DataFrame) -> pd.Series:
    score = pd.Series(40.0, index=df.index, dtype="float64")
    score += np.where(df["ma_bull_align"].fillna(False), 18.0, -5.0)
    score += np.where(df["breakout_20d"].fillna(False), 12.0, 0.0)
    score += np.where(df["macd_golden"].fillna(False), 10.0, -2.0)

    vol_ratio = pd.to_numeric(df["vol_ratio_5d"], errors="coerce").fillna(1.0)
    score += np.clip((vol_ratio - 1.0) * 10.0, -4.0, 10.0)

    ret20 = pd.to_numeric(df["ret_20d_pct"], errors="coerce").fillna(0.0)
    score += np.clip(ret20 * 0.5, -10.0, 12.0)

    rsi = pd.to_numeric(df["rsi_14"], errors="coerce").fillna(50.0)
    score += np.where((rsi >= 48.0) & (rsi <= 68.0), 6.0, np.where(rsi > 80.0, -8.0, 0.0))

    ann_vol = pd.to_numeric(df["ann_vol_20d_pct"], errors="coerce").fillna(25.0)
    score -= np.clip((ann_vol - 35.0) * 0.25, 0.0, 10.0)

    return np.clip(score, 0.0, 100.0).round(2)


def _compute_snapshot_polars(
    store_path: Path,
    symbols: list[str] | None = None,
    min_bars: int = 60,
) -> tuple[pd.DataFrame, float, float]:
    t0 = time.perf_counter()
    lf = pl.scan_parquet(store_path)
    if symbols:
        lf = lf.filter(pl.col("symbol").is_in(symbols))
    raw_df = lf.sort(["symbol", "date"]).collect()
    io_ms = (time.perf_counter() - t0) * 1000.0

    t1 = time.perf_counter()
    if raw_df.is_empty():
        return pd.DataFrame(), io_ms, 0.0

    sqrt_252 = math.sqrt(252.0)
    enriched = (
        raw_df.with_columns(
            pl.len().over("symbol").alias("bar_count"),
            pl.col("close").shift(1).over("symbol").alias("prev_close"),
            pl.col("close").shift(5).over("symbol").alias("close_5"),
            pl.col("close").shift(20).over("symbol").alias("close_20"),
            pl.col("close").shift(60).over("symbol").alias("close_60"),
            pl.col("close").rolling_mean(window_size=5).over("symbol").alias("ma5"),
            pl.col("close").rolling_mean(window_size=10).over("symbol").alias("ma10"),
            pl.col("close").rolling_mean(window_size=20).over("symbol").alias("ma20"),
            pl.col("close").rolling_mean(window_size=60).over("symbol").alias("ma60"),
            pl.col("high").rolling_max(window_size=20).over("symbol").alias("high_20d"),
            pl.col("high").rolling_max(window_size=60).over("symbol").alias("high_60d"),
            pl.col("volume").rolling_mean(window_size=5).over("symbol").alias("vol_ma5"),
            pl.col("close").ewm_mean(span=12, adjust=False).over("symbol").alias("ema12"),
            pl.col("close").ewm_mean(span=26, adjust=False).over("symbol").alias("ema26"),
            pl.when((pl.col("amount").is_not_null()) & (pl.col("amount") > 0))
            .then(pl.col("amount"))
            .otherwise(pl.col("close") * pl.col("volume"))
            .alias("eff_amount"),
        )
        .filter(pl.col("bar_count") >= min_bars)
        .with_columns(
            (pl.col("close") / pl.col("prev_close") - 1.0).alias("daily_ret"),
            (pl.col("close") - pl.col("prev_close")).alias("delta"),
            (pl.col("ema12") - pl.col("ema26")).alias("macd_dif"),
            (pl.col("eff_amount").rolling_mean(window_size=5).over("symbol") / 1e8).alias("avg_amount_5d_yi"),
        )
        .with_columns(
            (pl.col("daily_ret").rolling_std(window_size=20).over("symbol") * sqrt_252 * 100.0).alias(
                "ann_vol_20d_pct"
            ),
            pl.col("macd_dif").ewm_mean(span=9, adjust=False).over("symbol").alias("macd_dea"),
            pl.when(pl.col("delta") > 0).then(pl.col("delta")).otherwise(0.0).alias("gain"),
            pl.when(pl.col("delta") < 0).then(-pl.col("delta")).otherwise(0.0).alias("loss"),
        )
        .with_columns(
            pl.col("gain").rolling_mean(window_size=14).over("symbol").alias("avg_gain"),
            pl.col("loss").rolling_mean(window_size=14).over("symbol").alias("avg_loss"),
        )
    )

    last_pl = enriched.group_by("symbol", maintain_order=True).last()
    if last_pl.is_empty():
        compute_ms = (time.perf_counter() - t1) * 1000.0
        return pd.DataFrame(), io_ms, compute_ms

    snap_pl = last_pl.select(
        pl.col("symbol"),
        pl.col("date").dt.strftime("%Y-%m-%d").alias("last_date"),
        pl.col("close").alias("last_close"),
        ((pl.col("close") / pl.col("prev_close") - 1.0) * 100.0).alias("pct_1d_pct"),
        ((pl.col("close") / pl.col("close_5") - 1.0) * 100.0).alias("ret_5d_pct"),
        ((pl.col("close") / pl.col("close_20") - 1.0) * 100.0).alias("ret_20d_pct"),
        ((pl.col("close") / pl.col("close_60") - 1.0) * 100.0).alias("ret_60d_pct"),
        pl.col("ma5"),
        pl.col("ma10"),
        pl.col("ma20"),
        pl.col("ma60"),
        ((pl.col("ma5") > pl.col("ma10")) & (pl.col("ma10") > pl.col("ma20")) & (pl.col("close") >= pl.col("ma20"))).alias(
            "ma_bull_align"
        ),
        (pl.col("close") >= pl.col("high_20d") * 0.995).alias("breakout_20d"),
        ((pl.col("macd_dif") > pl.col("macd_dea")) & ((pl.col("macd_dif") - pl.col("macd_dea")) > 0)).alias(
            "macd_golden"
        ),
        (pl.col("volume") / (pl.col("vol_ma5") + 1e-9)).alias("vol_ratio_5d"),
        (100.0 - 100.0 / (1.0 + pl.col("avg_gain") / (pl.col("avg_loss") + 1e-9))).alias("rsi_14"),
        pl.col("ann_vol_20d_pct"),
        ((pl.col("close") / pl.col("high_60d") - 1.0) * 100.0).alias("drawdown_60d_pct"),
        pl.col("avg_amount_5d_yi"),
    )
    pdf = snap_pl.to_pandas()
    pdf["signal_score"] = _compute_composite_score(pdf)
    compute_ms = (time.perf_counter() - t1) * 1000.0
    return pdf, io_ms, compute_ms


def _compute_snapshot_pandas(
    store_path: Path,
    cache_dir: Path,
    symbols: list[str] | None = None,
    min_bars: int = 60,
) -> tuple[pd.DataFrame, float, float]:
    t0 = time.perf_counter()
    frames_map: dict[str, pd.DataFrame] = {}
    if store_path.exists():
        try:
            pdf_all = pd.read_parquet(store_path)
            if symbols:
                pdf_all = pdf_all[pdf_all["symbol"].isin(set(symbols))]
            for sym, grp in pdf_all.groupby("symbol", sort=False):
                frames_map[str(sym)] = grp.sort_values("date").reset_index(drop=True)
        except Exception:
            frames_map = {}

    if not frames_map and cache_dir.exists():
        target_syms = symbols or [p.stem.replace("_", ":", 1) for p in sorted(cache_dir.glob("*.csv"))]
        for sym in target_syms:
            df = _read_cached_frame(sym, min_bars=min_bars, allow_stale=True, cache_dir=cache_dir)
            if df is not None:
                frames_map[sym] = df
    io_ms = (time.perf_counter() - t0) * 1000.0

    t1 = time.perf_counter()
    rows: list[dict[str, Any]] = []
    sqrt_252 = math.sqrt(252.0)
    for sym, df in frames_map.items():
        if len(df) < min_bars:
            continue
        df = df.sort_values("date").reset_index(drop=True)
        close = pd.to_numeric(df["close"], errors="coerce")
        high = pd.to_numeric(df["high"], errors="coerce")
        vol = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0)
        amt = pd.to_numeric(df.get("amount", close * vol), errors="coerce")
        amt = amt.where(amt > 0, close * vol)

        c_last = float(close.iloc[-1])
        c_prev = float(close.iloc[-2]) if len(close) >= 2 else c_last
        c_5 = float(close.iloc[-6]) if len(close) >= 6 else float(close.iloc[0])
        c_20 = float(close.iloc[-21]) if len(close) >= 21 else float(close.iloc[0])
        c_60 = float(close.iloc[-61]) if len(close) >= 61 else float(close.iloc[0])

        ma5 = float(close.tail(5).mean())
        ma10 = float(close.tail(10).mean())
        ma20 = float(close.tail(20).mean())
        ma60 = float(close.tail(60).mean())
        high_20d = float(high.tail(20).max())
        high_60d = float(high.tail(60).max())

        vol_ma5 = float(vol.tail(5).mean())
        vol_ratio_5d = float(vol.iloc[-1]) / (vol_ma5 + 1e-9)

        daily_ret = close.pct_change()
        ann_vol_20d = float(daily_ret.tail(20).std() * sqrt_252 * 100.0) if len(daily_ret) >= 20 else 0.0

        ema12 = close.ewm(span=12, adjust=False).mean()
        ema26 = close.ewm(span=26, adjust=False).mean()
        dif = ema12 - ema26
        dea = dif.ewm(span=9, adjust=False).mean()

        delta = close.diff()
        gain = delta.clip(lower=0.0).tail(14).mean()
        loss = (-delta).clip(lower=0.0).tail(14).mean()
        rsi_14 = float(100.0 - 100.0 / (1.0 + gain / (loss + 1e-9)))

        rows.append(
            {
                "symbol": sym,
                "last_date": pd.Timestamp(df["date"].iloc[-1]).strftime("%Y-%m-%d"),
                "last_close": c_last,
                "pct_1d_pct": (c_last / c_prev - 1.0) * 100.0 if c_prev > 0 else 0.0,
                "ret_5d_pct": (c_last / c_5 - 1.0) * 100.0 if c_5 > 0 else 0.0,
                "ret_20d_pct": (c_last / c_20 - 1.0) * 100.0 if c_20 > 0 else 0.0,
                "ret_60d_pct": (c_last / c_60 - 1.0) * 100.0 if c_60 > 0 else 0.0,
                "ma5": ma5,
                "ma10": ma10,
                "ma20": ma20,
                "ma60": ma60,
                "ma_bull_align": bool(ma5 > ma10 > ma20 and c_last >= ma20),
                "breakout_20d": bool(c_last >= high_20d * 0.995),
                "macd_golden": bool(float(dif.iloc[-1]) > float(dea.iloc[-1])),
                "vol_ratio_5d": vol_ratio_5d,
                "rsi_14": rsi_14,
                "ann_vol_20d_pct": ann_vol_20d,
                "drawdown_60d_pct": (c_last / high_60d - 1.0) * 100.0 if high_60d > 0 else 0.0,
                "avg_amount_5d_yi": float(amt.tail(5).mean()) / 1e8,
            }
        )

    if not rows:
        compute_ms = (time.perf_counter() - t1) * 1000.0
        return pd.DataFrame(), io_ms, compute_ms
    pdf = pd.DataFrame(rows)
    pdf["signal_score"] = _compute_composite_score(pdf)
    compute_ms = (time.perf_counter() - t1) * 1000.0
    return pdf, io_ms, compute_ms


def run_condition_screen(
    pool_id: str = "all_local",
    preset: str | None = None,
    asset_type: str = "all",
    ma_bull: bool = False,
    breakout_20d: bool = False,
    macd_golden: bool = False,
    min_vol_ratio: float | None = None,
    min_pct_1d: float | None = None,
    max_pct_1d: float | None = None,
    min_ret_5d: float | None = None,
    max_ret_5d: float | None = None,
    min_ret_20d: float | None = None,
    max_ret_20d: float | None = None,
    min_rsi: float | None = None,
    max_rsi: float | None = None,
    max_ann_vol: float | None = None,
    min_amount_yi: float | None = None,
    max_pe: float | None = None,
    max_pb: float | None = None,
    min_roe: float | None = None,
    min_profit_yoy: float | None = None,
    min_mkt_cap_yi: float | None = None,
    min_div_yield: float | None = None,
    exclude_risk_flags: bool = False,
    exclude_watchlist: bool = False,
    sort_by: str = "signal_score",
    sort_asc: bool = False,
    limit: int = 30,
    store_path: Path = PARQUET_STORE_PATH,
    cache_dir: Path = OHLCV_CACHE_DIR,
    db_path: Path = DB_PATH,
    fundamentals_path: Path = FUNDAMENTALS_PARQUET_PATH,
) -> dict[str, Any]:
    """Run millisecond-scale vectorized multi-condition technical + fundamental screening over Parquet stores."""
    t_start = time.perf_counter()
    if pool_id not in POOLS:
        raise ValueError(f"Unsupported pool: {pool_id}. Choose from {list(POOLS)}")

    if preset and preset in CONDITION_PRESETS:
        p = CONDITION_PRESETS[preset]["params"]
        asset_type = p.get("asset_type", asset_type)
        ma_bull = bool(p.get("ma_bull", ma_bull))
        breakout_20d = bool(p.get("breakout_20d", breakout_20d))
        macd_golden = bool(p.get("macd_golden", macd_golden))
        min_vol_ratio = p.get("min_vol_ratio", min_vol_ratio)
        min_pct_1d = p.get("min_pct_1d", min_pct_1d)
        max_pct_1d = p.get("max_pct_1d", max_pct_1d)
        min_ret_5d = p.get("min_ret_5d", min_ret_5d)
        max_ret_5d = p.get("max_ret_5d", max_ret_5d)
        min_ret_20d = p.get("min_ret_20d", min_ret_20d)
        max_ret_20d = p.get("max_ret_20d", max_ret_20d)
        min_rsi = p.get("min_rsi", min_rsi)
        max_rsi = p.get("max_rsi", max_rsi)
        max_ann_vol = p.get("max_ann_vol", max_ann_vol)
        min_amount_yi = p.get("min_amount_yi", min_amount_yi)
        max_pe = p.get("max_pe", max_pe)
        max_pb = p.get("max_pb", max_pb)
        min_roe = p.get("min_roe", min_roe)
        min_profit_yoy = p.get("min_profit_yoy", min_profit_yoy)
        min_mkt_cap_yi = p.get("min_mkt_cap_yi", min_mkt_cap_yi)
        min_div_yield = p.get("min_div_yield", min_div_yield)
        exclude_risk_flags = bool(p.get("exclude_risk_flags", exclude_risk_flags))
        sort_by = p.get("sort_by", sort_by)
        sort_asc = bool(p.get("sort_asc", sort_asc))

    if sort_by not in VALID_SORT_FIELDS:
        sort_by = "signal_score"

    has_parquet = ensure_parquet_store(store_path=store_path, cache_dir=cache_dir)
    if pool_id == "all_local":
        target_symbols: list[str] | None = None
    else:
        target_symbols = [parse_symbol(s).canonical_key for s in get_pool_symbols(pool_id, store_path, cache_dir, db_path)]

    if pl is not None and has_parquet and store_path.exists():
        snap, io_ms, compute_ms = _compute_snapshot_polars(store_path, symbols=target_symbols)
        engine = "polars+parquet"
    else:
        snap, io_ms, compute_ms = _compute_snapshot_pandas(store_path, cache_dir, symbols=target_symbols)
        engine = "pandas+parquet" if (has_parquet and store_path.exists()) else "pandas+csv"

    scanned_count = int(len(snap))
    if snap.empty:
        return sanitize_json(
            {
                "engine": engine,
                "elapsed_ms": round((time.perf_counter() - t_start) * 1000.0, 2),
                "io_ms": round(io_ms, 2),
                "compute_ms": round(compute_ms, 2),
                "pool_id": pool_id,
                "pool_label": POOLS[pool_id]["label"],
                "preset": preset,
                "scanned_count": 0,
                "matched_count": 0,
                "fundamentals_covered": 0,
                "as_of_date": None,
                "active_filters": [],
                "items": [],
                "presets": list(CONDITION_PRESETS.values()),
            }
        )

    meta = _load_meta(cache_dir=cache_dir)
    watch_set = set(_read_watchlist_keys(db_path=db_path))

    fund_df = load_fundamentals_df(
        symbols=snap["symbol"].astype(str).tolist(),
        store_path=fundamentals_path,
    )
    fund_join_cols = [
        "symbol",
        "industry",
        "pe_ttm",
        "pb",
        "roe_pct",
        "rev_yoy_pct",
        "profit_yoy_pct",
        "debt_ratio_pct",
        "div_yield_pct",
        "mkt_cap_yi",
        "quality_score",
        "has_risk_flag",
        "risk_flags",
        "positive_tags",
    ]
    if not fund_df.empty:
        avail_cols = [c for c in fund_join_cols if c in fund_df.columns]
        snap = snap.merge(fund_df[avail_cols], on="symbol", how="left")
    for c in fund_join_cols:
        if c not in snap.columns:
            snap[c] = None
    snap["has_risk_flag"] = snap["has_risk_flag"].fillna(False).astype(bool)
    snap["risk_flags"] = snap["risk_flags"].apply(lambda x: x if isinstance(x, list) else [])
    snap["positive_tags"] = snap["positive_tags"].apply(lambda x: x if isinstance(x, list) else [])

    fundamentals_covered = int(
        pd.to_numeric(snap["pe_ttm"], errors="coerce").notna().sum()
        | 0
    )
    if "quality_score" in snap.columns:
        fundamentals_covered = int(
            (
                pd.to_numeric(snap["quality_score"], errors="coerce").notna()
                | pd.to_numeric(snap["pe_ttm"], errors="coerce").notna()
            ).sum()
        )

    names: list[str] = []
    is_etf_list: list[bool] = []
    in_watch_list: list[bool] = []
    for sym in snap["symbol"].astype(str):
        parsed = parse_symbol(sym)
        m_entry = meta.get(sym) or {}
        code = sym.split(":")[-1]
        disp_name = m_entry.get("name") or KNOWN_NAMES.get(code, code)
        if str(disp_name).strip() in ("", code, sym):
            disp_name = KNOWN_NAMES.get(code, code)
        names.append(str(disp_name))
        is_etf_list.append(bool(m_entry.get("is_etf", parsed.is_etf)))
        in_watch_list.append(sym in watch_set)

    snap["name"] = names
    snap["is_etf"] = is_etf_list
    snap["in_watchlist"] = in_watch_list

    mask = pd.Series(True, index=snap.index)
    active_filters: list[str] = []

    if asset_type == "etf":
        mask &= snap["is_etf"]
        active_filters.append("仅 ETF")
    elif asset_type == "stock":
        mask &= ~snap["is_etf"]
        active_filters.append("仅股票")

    if exclude_watchlist:
        mask &= ~snap["in_watchlist"]
        active_filters.append("排除已自选")

    if ma_bull:
        mask &= snap["ma_bull_align"].fillna(False)
        active_filters.append("均线多头(MA5>10>20)")

    if breakout_20d:
        mask &= snap["breakout_20d"].fillna(False)
        active_filters.append("突破20日新高")

    if macd_golden:
        mask &= snap["macd_golden"].fillna(False)
        active_filters.append("MACD多头")

    numeric_rules: list[tuple[str, str, float | None, str]] = [
        ("vol_ratio_5d", ">=", min_vol_ratio, "量比>="),
        ("pct_1d_pct", ">=", min_pct_1d, "今日涨幅>="),
        ("pct_1d_pct", "<=", max_pct_1d, "今日涨幅<="),
        ("ret_5d_pct", ">=", min_ret_5d, "5日涨幅>="),
        ("ret_5d_pct", "<=", max_ret_5d, "5日涨幅<="),
        ("ret_20d_pct", ">=", min_ret_20d, "20日涨幅>="),
        ("ret_20d_pct", "<=", max_ret_20d, "20日涨幅<="),
        ("rsi_14", ">=", min_rsi, "RSI>="),
        ("rsi_14", "<=", max_rsi, "RSI<="),
        ("ann_vol_20d_pct", "<=", max_ann_vol, "年化波动<="),
        ("avg_amount_5d_yi", ">=", min_amount_yi, "5日均额(亿)>="),
        ("roe_pct", ">=", min_roe, "ROE>="),
        ("profit_yoy_pct", ">=", min_profit_yoy, "净利增速>="),
        ("mkt_cap_yi", ">=", min_mkt_cap_yi, "总市值(亿)>="),
        ("div_yield_pct", ">=", min_div_yield, "股息率>="),
    ]
    for col, op, val, label in numeric_rules:
        if val is None:
            continue
        series = pd.to_numeric(snap[col], errors="coerce")
        if op == ">=":
            mask &= series >= float(val)
        else:
            mask &= series <= float(val)
        active_filters.append(f"{label}{val:g}")

    if max_pe is not None:
        pe_s = pd.to_numeric(snap["pe_ttm"], errors="coerce")
        mask &= (pe_s > 0.0) & (pe_s <= float(max_pe))
        active_filters.append(f"0<PE<={float(max_pe):g}")

    if max_pb is not None:
        pb_s = pd.to_numeric(snap["pb"], errors="coerce")
        mask &= (pb_s > 0.0) & (pb_s <= float(max_pb))
        active_filters.append(f"0<PB<={float(max_pb):g}")

    if exclude_risk_flags:
        mask &= ~snap["has_risk_flag"].fillna(False)
        active_filters.append("已开启财务排雷")

    filtered = snap.loc[mask].copy()
    matched_count = int(len(filtered))

    if not filtered.empty:
        filtered = filtered.sort_values(sort_by, ascending=sort_asc, na_position="last").head(limit)

    as_of_date = str(snap["last_date"].max()) if not snap["last_date"].empty else None

    items: list[dict[str, Any]] = []
    for rank_idx, (_, row) in enumerate(filtered.iterrows(), start=1):
        items.append(
            {
                "rank": rank_idx,
                "canonical_key": str(row["symbol"]),
                "name": str(row["name"]),
                "type": "ETF" if bool(row["is_etf"]) else "A股",
                "is_etf": bool(row["is_etf"]),
                "in_watchlist": bool(row["in_watchlist"]),
                "last_date": str(row["last_date"]),
                "last_close": round(float(row["last_close"]), 3),
                "pct_1d_pct": round(float(row["pct_1d_pct"]), 2) if pd.notna(row["pct_1d_pct"]) else None,
                "ret_5d_pct": round(float(row["ret_5d_pct"]), 2) if pd.notna(row["ret_5d_pct"]) else None,
                "ret_20d_pct": round(float(row["ret_20d_pct"]), 2) if pd.notna(row["ret_20d_pct"]) else None,
                "ret_60d_pct": round(float(row["ret_60d_pct"]), 2) if pd.notna(row["ret_60d_pct"]) else None,
                "ma_bull_align": bool(row["ma_bull_align"]),
                "breakout_20d": bool(row["breakout_20d"]),
                "macd_golden": bool(row["macd_golden"]),
                "vol_ratio_5d": round(float(row["vol_ratio_5d"]), 2) if pd.notna(row["vol_ratio_5d"]) else None,
                "rsi_14": round(float(row["rsi_14"]), 1) if pd.notna(row["rsi_14"]) else None,
                "ann_vol_20d_pct": round(float(row["ann_vol_20d_pct"]), 2)
                if pd.notna(row["ann_vol_20d_pct"])
                else None,
                "drawdown_60d_pct": round(float(row["drawdown_60d_pct"]), 2)
                if pd.notna(row["drawdown_60d_pct"])
                else None,
                "avg_amount_5d_yi": round(float(row["avg_amount_5d_yi"]), 2)
                if pd.notna(row["avg_amount_5d_yi"])
                else None,
                "signal_score": round(float(row["signal_score"]), 2),
                "industry": str(row["industry"]) if pd.notna(row["industry"]) and str(row["industry"]).strip() else None,
                "pe_ttm": round(float(row["pe_ttm"]), 2) if pd.notna(row["pe_ttm"]) else None,
                "pb": round(float(row["pb"]), 2) if pd.notna(row["pb"]) else None,
                "roe_pct": round(float(row["roe_pct"]), 2) if pd.notna(row["roe_pct"]) else None,
                "rev_yoy_pct": round(float(row["rev_yoy_pct"]), 2) if pd.notna(row["rev_yoy_pct"]) else None,
                "profit_yoy_pct": round(float(row["profit_yoy_pct"]), 2)
                if pd.notna(row["profit_yoy_pct"])
                else None,
                "debt_ratio_pct": round(float(row["debt_ratio_pct"]), 2)
                if pd.notna(row["debt_ratio_pct"])
                else None,
                "div_yield_pct": round(float(row["div_yield_pct"]), 2) if pd.notna(row["div_yield_pct"]) else None,
                "mkt_cap_yi": round(float(row["mkt_cap_yi"]), 1) if pd.notna(row["mkt_cap_yi"]) else None,
                "quality_score": round(float(row["quality_score"]), 1) if pd.notna(row["quality_score"]) else None,
                "has_risk_flag": bool(row["has_risk_flag"]),
                "risk_flags": list(row["risk_flags"]) if isinstance(row["risk_flags"], list) else [],
                "positive_tags": list(row["positive_tags"]) if isinstance(row["positive_tags"], list) else [],
            }
        )

    elapsed_ms = (time.perf_counter() - t_start) * 1000.0
    return sanitize_json(
        {
            "engine": engine,
            "elapsed_ms": round(elapsed_ms, 2),
            "io_ms": round(io_ms, 2),
            "compute_ms": round(compute_ms, 2),
            "pool_id": pool_id,
            "pool_label": POOLS[pool_id]["label"],
            "preset": preset,
            "scanned_count": scanned_count,
            "matched_count": matched_count,
            "fundamentals_covered": fundamentals_covered,
            "as_of_date": as_of_date,
            "active_filters": active_filters,
            "items": items,
            "presets": list(CONDITION_PRESETS.values()),
        }
    )
