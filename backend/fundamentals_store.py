from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import pandas as pd

from .config import FUNDAMENTALS_PARQUET_PATH
from .data_providers import _safe_float, provider_registry
from .market_data import parse_symbol
from .quant_universe import KNOWN_NAMES, POOLS, get_pool_symbols

try:
    import polars as pl
except Exception:  # pragma: no cover
    pl = None  # type: ignore[assignment]

try:
    import pyarrow  # noqa: F401

    _HAS_PYARROW = True
except Exception:  # pragma: no cover
    _HAS_PYARROW = False

_FUND_LOCK = threading.Lock()
FUNDAMENTAL_TTL_SECONDS = 24 * 3600

NUMERIC_FUND_COLS = (
    "pe_ttm",
    "pb",
    "roe_pct",
    "rev_yoy_pct",
    "profit_yoy_pct",
    "gross_margin_pct",
    "debt_ratio_pct",
    "div_yield_pct",
    "mkt_cap_yi",
    "float_cap_yi",
    "quality_score",
    "updated_ts",
)

ALL_FUND_COLS = [
    "symbol",
    "name",
    "industry",
    "is_etf",
    "is_index",
    "pe_ttm",
    "pb",
    "roe_pct",
    "rev_yoy_pct",
    "profit_yoy_pct",
    "gross_margin_pct",
    "debt_ratio_pct",
    "div_yield_pct",
    "mkt_cap_yi",
    "float_cap_yi",
    "quality_score",
    "has_risk_flag",
    "risk_flags_json",
    "positive_tags_json",
    "source",
    "updated_at",
    "updated_ts",
]

_FINANCIAL_KEYWORDS = ("银行", "保险", "证券", "金融", "Bank", "Insurance", "Financial")


def _parse_tag_json(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x) for x in raw]
    if not raw or not isinstance(raw, str):
        return []
    try:
        parsed = json.loads(raw)
        return [str(x) for x in parsed] if isinstance(parsed, list) else []
    except Exception:
        return []


def compute_fundamental_assessment(rec: dict[str, Any]) -> dict[str, Any]:
    """Compute quality score (0-100), risk flags (with financial debt exemption), and positive tags."""
    out = dict(rec)
    is_etf = bool(out.get("is_etf"))
    is_index = bool(out.get("is_index"))
    if is_etf or is_index:
        out["industry"] = out.get("industry") or ("指数/行业ETF" if is_etf else "市场指数")
        out["quality_score"] = None
        out["risk_flags"] = []
        out["positive_tags"] = []
        out["has_risk_flag"] = False
        return out

    pe = _safe_float(out.get("pe_ttm"))
    pb = _safe_float(out.get("pb"))
    roe = _safe_float(out.get("roe_pct"))
    rev_yoy = _safe_float(out.get("rev_yoy_pct"))
    profit_yoy = _safe_float(out.get("profit_yoy_pct"))
    div_yield = _safe_float(out.get("div_yield_pct"))
    debt = _safe_float(out.get("debt_ratio_pct"))
    industry = str(out.get("industry") or "").strip()
    is_financial = any(k in industry for k in _FINANCIAL_KEYWORDS)

    risk_flags: list[str] = []
    if pe is not None:
        if pe < 0:
            risk_flags.append("亏损(PE<0)")
        elif pe > 100.0:
            risk_flags.append("高估值(PE>100)")
    if roe is not None and roe < 3.0:
        risk_flags.append("低ROE(<3%)")
    if profit_yoy is not None and profit_yoy < -25.0:
        risk_flags.append("净利下滑(<-25%)")
    if debt is not None and (not is_financial) and debt > 75.0:
        risk_flags.append("高负债(>75%)")

    positive_tags: list[str] = []
    if roe is not None and roe >= 15.0:
        positive_tags.append("高ROE")
    if pe is not None and 0.0 < pe <= 20.0:
        positive_tags.append("低估价值")
    if profit_yoy is not None and profit_yoy >= 20.0:
        positive_tags.append("高成长")
    if div_yield is not None and div_yield >= 3.0:
        positive_tags.append("高股息")

    core_metrics = (pe, pb, roe, rev_yoy, profit_yoy, div_yield, debt)
    if all(v is None for v in core_metrics):
        quality_score: float | None = None
    else:
        score = 50.0
        if roe is not None:
            if roe >= 20.0:
                score += 18.0
            elif roe >= 12.0:
                score += 11.0
            elif roe >= 8.0:
                score += 4.0
            elif roe < 3.0:
                score -= 15.0
        if pe is not None:
            if pe < 0:
                score -= 20.0
            elif pe <= 18.0:
                score += 12.0
            elif pe <= 35.0:
                score += 6.0
            elif pe > 80.0:
                score -= 10.0
        if pb is not None and pb > 0:
            if pb <= 2.0:
                score += 6.0
            elif pb > 10.0:
                score -= 6.0
        if profit_yoy is not None:
            if profit_yoy >= 25.0:
                score += 12.0
            elif profit_yoy >= 10.0:
                score += 6.0
            elif profit_yoy < -25.0:
                score -= 14.0
            elif profit_yoy < 0.0:
                score -= 5.0
        if rev_yoy is not None:
            if rev_yoy >= 15.0:
                score += 5.0
            elif rev_yoy < -15.0:
                score -= 6.0
        if div_yield is not None and div_yield >= 3.0:
            score += 6.0
        if debt is not None and (not is_financial):
            if debt > 75.0:
                score -= 10.0
            elif debt < 45.0:
                score += 4.0
        quality_score = round(max(0.0, min(100.0, score)), 1)

    out["quality_score"] = quality_score
    out["risk_flags"] = risk_flags
    out["positive_tags"] = positive_tags
    out["has_risk_flag"] = len(risk_flags) > 0
    return out


def _normalize_df_for_parquet(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    for col in ALL_FUND_COLS:
        if col not in out.columns:
            out[col] = None
    for col in ("symbol", "name", "industry", "risk_flags_json", "positive_tags_json", "source", "updated_at"):
        out[col] = out[col].fillna("").astype(str)
    for col in ("is_etf", "is_index", "has_risk_flag"):
        out[col] = out[col].fillna(False).astype(bool)
    for col in NUMERIC_FUND_COLS:
        out[col] = pd.to_numeric(out[col], errors="coerce").astype("float64")
    return out[ALL_FUND_COLS]


def _write_fundamentals_atomic(df: pd.DataFrame, store_path: Path = FUNDAMENTALS_PARQUET_PATH) -> None:
    store_path.parent.mkdir(parents=True, exist_ok=True)
    norm = _normalize_df_for_parquet(df)
    tmp_path = store_path.with_suffix(".parquet.tmp")
    if pl is not None:
        pl.from_pandas(norm).write_parquet(tmp_path, compression="zstd")
    elif _HAS_PYARROW:
        norm.to_parquet(tmp_path, index=False, compression="zstd")
    else:
        raise RuntimeError("Neither polars nor pyarrow is installed for Parquet output.")
    os.replace(tmp_path, store_path)


def _read_raw_fundamentals(store_path: Path = FUNDAMENTALS_PARQUET_PATH) -> pd.DataFrame:
    if not store_path.exists():
        return pd.DataFrame(columns=ALL_FUND_COLS)
    try:
        if pl is not None:
            return pl.read_parquet(store_path).to_pandas()
        if _HAS_PYARROW:
            return pd.read_parquet(store_path)
    except Exception:
        pass
    return pd.DataFrame(columns=ALL_FUND_COLS)


def load_fundamentals_df(
    symbols: list[str] | None = None,
    store_path: Path = FUNDAMENTALS_PARQUET_PATH,
) -> pd.DataFrame:
    df = _read_raw_fundamentals(store_path=store_path)
    if df.empty:
        return pd.DataFrame(columns=[*ALL_FUND_COLS, "risk_flags", "positive_tags"])
    if symbols:
        sym_set = set(symbols)
        df = df[df["symbol"].isin(sym_set)].copy()
    if df.empty:
        return pd.DataFrame(columns=[*ALL_FUND_COLS, "risk_flags", "positive_tags"])
    df["risk_flags"] = df["risk_flags_json"].map(_parse_tag_json)
    df["positive_tags"] = df["positive_tags_json"].map(_parse_tag_json)
    return df.reset_index(drop=True)


def get_symbol_fundamental(
    symbol: str,
    store_path: Path = FUNDAMENTALS_PARQUET_PATH,
) -> dict[str, Any] | None:
    parsed = parse_symbol(symbol)
    df = load_fundamentals_df(symbols=[parsed.canonical_key], store_path=store_path)
    if df.empty:
        return None
    row = df.iloc[0].to_dict()
    cleaned: dict[str, Any] = {}
    for k, v in row.items():
        if k in ("risk_flags_json", "positive_tags_json"):
            continue
        if isinstance(v, list):
            cleaned[k] = v
        elif pd.isna(v):
            cleaned[k] = None
        elif isinstance(v, str):
            cleaned[k] = v if v != "" else None
        else:
            cleaned[k] = v
    return cleaned


def get_fundamentals_stats(store_path: Path = FUNDAMENTALS_PARQUET_PATH) -> dict[str, Any]:
    if not store_path.exists():
        return {
            "parquet_exists": False,
            "parquet_kb": 0.0,
            "total_symbols": 0,
            "stock_count": 0,
            "etf_count": 0,
            "risk_flagged_count": 0,
            "updated_at": None,
            "path": str(store_path),
        }
    df = _read_raw_fundamentals(store_path=store_path)
    parquet_kb = round(store_path.stat().st_size / 1024.0, 2)
    stock_df = df[~df["is_etf"].fillna(False)] if not df.empty else df
    etf_count = int(df["is_etf"].fillna(False).sum()) if not df.empty else 0
    risk_cnt = int(df["has_risk_flag"].fillna(False).sum()) if not df.empty else 0
    latest_upd = str(df["updated_at"].max()) if (not df.empty and "updated_at" in df.columns) else None
    return {
        "parquet_exists": True,
        "parquet_kb": parquet_kb,
        "total_symbols": int(len(df)),
        "stock_count": int(len(stock_df)),
        "etf_count": etf_count,
        "risk_flagged_count": risk_cnt,
        "updated_at": latest_upd or None,
        "path": str(store_path),
    }


def sync_pool_fundamentals(
    pool_id: str = "all_local",
    symbols: list[str] | None = None,
    force_refresh: bool = False,
    store_path: Path = FUNDAMENTALS_PARQUET_PATH,
    *, require_industry: bool = False,
) -> dict[str, Any]:
    """Fetch equity fundamentals via DataProviderRegistry, assess risk/quality, and upsert into Parquet."""
    t0 = time.perf_counter()
    if symbols is not None:
        raw_syms = list(symbols)
        pool_label = "自定义标的"
    else:
        if pool_id not in POOLS:
            raise ValueError(f"Unsupported pool: {pool_id}. Choose from {list(POOLS)}")
        raw_syms = get_pool_symbols(pool_id)
        pool_label = POOLS[pool_id]["label"]

    parsed_list = [parse_symbol(s) for s in raw_syms]
    existing_df = _read_raw_fundamentals(store_path=store_path)
    now_ts = time.time()

    need_fetch = list(parsed_list)
    skipped_fresh = 0
    if not force_refresh and not existing_df.empty:
        fresh_map = {
            str(r["symbol"]): float(r.get("updated_ts") or 0.0)
            for _, r in existing_df[["symbol", "updated_ts"]].iterrows()
        }
        filtered_fetch = []
        for p in parsed_list:
            ts = fresh_map.get(p.canonical_key)
            if ts and (now_ts - ts <= FUNDAMENTAL_TTL_SECONDS):
                skipped_fresh += 1
            else:
                filtered_fetch.append(p)
        need_fetch = filtered_fetch

    fetched_map: dict[str, dict[str, Any]] = {}
    telemetry: dict[str, Any] = {"providers": [], "equity_requested": 0}
    if need_fetch:
        fetched_map, telemetry = provider_registry.fetch_fundamentals(need_fetch)

    # A field becomes known only after the provider returned, never at request start.
    now_ts = time.time()
    now_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now_ts))
    new_rows: list[dict[str, Any]] = []
    for p in need_fetch:
        key = p.canonical_key
        raw_rec = fetched_map.get(key) or {"symbol": key, "is_etf": p.is_etf, "is_index": p.is_index}
        if require_industry:
            # Never replace a previously known classification with a fresh placeholder.
            industry = raw_rec.get("industry")
            if (not raw_rec.get("source") or raw_rec["source"] == "stub"
                    or not isinstance(industry, str) or industry.strip() in ("", "-", "--", "未知", "其他")):
                continue
        assessed = compute_fundamental_assessment(raw_rec)
        code = key.split(":")[-1]
        disp_name = assessed.get("name") or KNOWN_NAMES.get(code, code)
        new_rows.append(
            {
                "symbol": key,
                "name": str(disp_name),
                "industry": assessed.get("industry") or "",
                "is_etf": bool(assessed.get("is_etf")),
                "is_index": bool(assessed.get("is_index")),
                "pe_ttm": assessed.get("pe_ttm"),
                "pb": assessed.get("pb"),
                "roe_pct": assessed.get("roe_pct"),
                "rev_yoy_pct": assessed.get("rev_yoy_pct"),
                "profit_yoy_pct": assessed.get("profit_yoy_pct"),
                "gross_margin_pct": assessed.get("gross_margin_pct"),
                "debt_ratio_pct": assessed.get("debt_ratio_pct"),
                "div_yield_pct": assessed.get("div_yield_pct"),
                "mkt_cap_yi": assessed.get("mkt_cap_yi"),
                "float_cap_yi": assessed.get("float_cap_yi"),
                "quality_score": assessed.get("quality_score"),
                "has_risk_flag": bool(assessed.get("has_risk_flag")),
                "risk_flags_json": json.dumps(assessed.get("risk_flags") or [], ensure_ascii=False),
                "positive_tags_json": json.dumps(assessed.get("positive_tags") or [], ensure_ascii=False),
                "source": assessed.get("source") or "",
                "updated_at": now_str,
                "updated_ts": now_ts,
            }
        )

    if new_rows:
        def _safe_concat(frames: list[pd.DataFrame]) -> pd.DataFrame:
            non_empty = [f for f in frames if isinstance(f, pd.DataFrame) and not f.empty]
            if not non_empty:
                return pd.DataFrame()
            if len(non_empty) == 1:
                return non_empty[0].reset_index(drop=True)
            all_cols = list(dict.fromkeys(col for f in non_empty for col in f.columns))
            cleaned = [f.dropna(axis=1, how="all") for f in non_empty]
            cleaned = [f for f in cleaned if not f.empty and len(f.columns) > 0]
            if not cleaned:
                return pd.DataFrame(columns=all_cols)
            out = pd.concat(cleaned, ignore_index=True)
            for col in all_cols:
                if col not in out.columns:
                    out[col] = None
            return out[all_cols]

        new_df = pd.DataFrame(new_rows)
        updated_keys = {r["symbol"] for r in new_rows}
        with _FUND_LOCK:
            cur_df = _read_raw_fundamentals(store_path=store_path)
            if not cur_df.empty:
                unchanged = cur_df[~cur_df["symbol"].isin(updated_keys)]
                merged_df = _safe_concat([unchanged, new_df])
            else:
                merged_df = new_df
            merged_df = merged_df.sort_values("symbol").reset_index(drop=True)
            history_path = store_path.with_suffix(".history.parquet")
            history = _read_raw_fundamentals(history_path)
            if history_path.exists() and history.empty:
                raise RuntimeError("历史基本面快照不可读，已保留原文件")
            snapshots = _safe_concat([history, cur_df, new_df])
            snapshots = snapshots.drop_duplicates(["symbol", "updated_ts"], keep="last")
            _write_fundamentals_atomic(snapshots, store_path=history_path)
            _write_fundamentals_atomic(merged_df, store_path=store_path)

    stats = get_fundamentals_stats(store_path=store_path)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "ok": True,
        "pool_id": pool_id,
        "pool_label": pool_label,
        "requested": len(parsed_list),
        "fetched": len(new_rows),
        "skipped_fresh": skipped_fresh,
        "elapsed_ms": elapsed_ms,
        "telemetry": telemetry,
        "stats": stats,
    }


def point_in_time_fundamentals(
    symbols: list[str], dates: pd.DatetimeIndex, store_path: Path = FUNDAMENTALS_PARQUET_PATH, *, quality=None,
) -> tuple[dict, dict]:
    """Last observed snapshot by signal close. Unknown dates have no flags or industry."""
    history = _read_raw_fundamentals(store_path.with_suffix(".history.parquet"))
    current = _read_raw_fundamentals(store_path)
    data = [x for x in (history, current) if not x.empty]
    if not data or not len(dates):
        return {}, {}
    df = pd.concat(data, ignore_index=True)
    df = df[df["symbol"].isin(symbols) & ~df["is_etf"] & ~df["is_index"]].sort_values("updated_ts")
    # Pandas can store dates in microseconds or nanoseconds. Use explicit seconds.
    cutoffs = [int(dt.timestamp()) + 15 * 3600 for dt in dates.tz_localize("UTC+08:00")]
    today = pd.Timestamp.now(tz="UTC+08:00")
    if dates[-1].date() == today.date():
        cutoffs[-1] = today.timestamp()
    flags, industries = {}, {}
    for sym, group in df.groupby("symbol"):
        timestamps = group["updated_ts"].to_numpy()
        for day, cutoff, idx in zip(dates, cutoffs, timestamps.searchsorted(cutoffs, side="right") - 1):
            if idx < 0 or not 0 <= cutoff - timestamps[idx] <= FUNDAMENTAL_TTL_SECONDS:
                continue
            row = group.iloc[idx]
            if not row["source"] or row["source"] == "stub":
                continue
            flags.setdefault(day, {})[sym] = bool(row["has_risk_flag"])
            score = _safe_float(row.get("quality_score"))
            if quality is not None and score is not None and not row["has_risk_flag"]:
                quality.setdefault(day, {})[sym] = score
            if row["industry"]:
                industries.setdefault(day, {})[sym] = str(row["industry"])
    return flags, industries


def observed_industries(symbols, dates, *, asof, days=30, store_path=FUNDAMENTALS_PARQUET_PATH):
    """P20 industry history only. Do not extend the 24h life of risk flags."""
    tables = [_read_raw_fundamentals(p) for p in (store_path.with_suffix(".history.parquet"), store_path)]
    if not any(not t.empty for t in tables) or not len(dates):
        return {}
    data = pd.concat([t for t in tables if not t.empty], ignore_index=True)
    data = data[data.symbol.isin(symbols) & ~data.is_etf & ~data.is_index].copy()
    data = data[data.source.fillna("").str.strip().ne("") & data.source.ne("stub")]
    data["industry"] = data.industry.fillna("").str.strip()
    data = data[~data.industry.isin(["", "-", "--", "未知", "其他"])]
    cutoffs = [dt.timestamp() + 15*3600 for dt in dates.tz_localize("UTC+08:00")]
    if dates[-1].date() == asof.date():
        cutoffs[-1] = asof.timestamp()
    mappings = {}
    for sym, group in data.sort_values("updated_ts", kind="stable").groupby("symbol"):
        times = group.updated_ts.to_numpy(dtype=float)
        names = group.industry.to_numpy()
        for dt, end, i in zip(dates, cutoffs, times.searchsorted(cutoffs, side="right") - 1):
            if i >= 0 and 0 <= end - times[i] <= min(30,days)*86400 and end <= asof.timestamp():
                mappings.setdefault(dt, {})[sym] = str(names[i])
    return mappings
