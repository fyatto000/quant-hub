from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import pandas as pd

from .config import DB_PATH, OHLCV_CACHE_DIR, PARQUET_STORE_PATH
from .market_data import fetch_daily_ohlcv, parse_symbol

try:
    import polars as pl
except Exception:  # pragma: no cover
    pl = None  # type: ignore[assignment]

try:
    import pyarrow  # noqa: F401

    _HAS_PYARROW = True
except Exception:  # pragma: no cover
    _HAS_PYARROW = False

_CACHE_LOCK = threading.Lock()
CACHE_TTL_SECONDS = 6 * 3600
PARQUET_COLUMNS = ["symbol", "date", "open", "high", "low", "close", "volume", "amount"]

ETF_CORE_SYMBOLS: list[str] = [
    "510300",  # 沪深300ETF
    "510500",  # 中证500ETF
    "159915",  # 创业板ETF
    "588000",  # 科创50ETF
    "512100",  # 中证1000ETF
    "510050",  # 上证50ETF
    "510880",  # 红利ETF
    "512880",  # 证券ETF
    "512480",  # 半导体ETF
    "159995",  # 芯片ETF
    "159819",  # 人工智能ETF
    "512660",  # 军工ETF
    "512010",  # 医药ETF
    "515030",  # 新能源车ETF
    "159928",  # 消费ETF
    "512800",  # 银行ETF
    "518880",  # 黄金ETF
    "513180",  # 恒生科技ETF
    "513100",  # 纳指ETF
    "513050",  # 中概互联ETF
]

ASHARE_CORE_SYMBOLS: list[str] = [
    "600519",  # 贵州茅台
    "300750",  # 宁德时代
    "600036",  # 招商银行
    "601318",  # 中国平安
    "002594",  # 比亚迪
    "000858",  # 五粮液
    "000333",  # 美的集团
    "601899",  # 紫金矿业
    "600900",  # 长江电力
    "002475",  # 立讯精密
    "300308",  # 中际旭创
    "601138",  # 工业富联
    "688041",  # 海光信息
    "688256",  # 寒武纪
    "002371",  # 北方华创
    "688981",  # 中芯国际
    "300760",  # 迈瑞医疗
    "603259",  # 药明康德
    "600276",  # 恒瑞医药
    "300059",  # 东方财富
    "600030",  # 中信证券
    "601166",  # 兴业银行
    "601398",  # 工商银行
    "601857",  # 中国石油
    "601088",  # 中国神华
    "600941",  # 中国移动
    "600690",  # 海尔智家
    "600031",  # 三一重工
    "600309",  # 万华化学
    "000001",  # 平安银行
]

ASHARE_BROAD_EXTRA_SYMBOLS: list[str] = [
    # 算力 / 光模块 / 半导体 / AI软件
    "300502",  # 新易盛
    "000063",  # 中兴通讯
    "002230",  # 科大讯飞
    "688111",  # 金山办公
    "688012",  # 中微公司
    "688008",  # 澜起科技
    "603501",  # 韦尔股份
    "603986",  # 兆易创新
    "002049",  # 紫光国微
    "300476",  # 胜宏科技
    "002463",  # 沪电股份
    # 汽车 / 新能源 / 电力设备
    "601127",  # 赛力斯
    "600104",  # 上汽集团
    "000625",  # 长安汽车
    "601633",  # 长城汽车
    "002129",  # TCL中环
    "601012",  # 隆基绿能
    "300274",  # 阳光电源
    "600438",  # 通威股份
    "300014",  # 亿纬锂能
    "002460",  # 赣锋锂业
    "002466",  # 天齐锂业
    "600406",  # 国电南瑞
    "600089",  # 特变电工
    "601985",  # 中国核电
    # 周期资源 / 有色 / 黄金
    "600028",  # 中国石化
    "600019",  # 宝钢股份
    "601600",  # 中国铝业
    "603993",  # 洛阳钼业
    "600547",  # 山东黄金
    "600489",  # 中金黄金
    # 消费 / 食品饮料 / 农牧 / 家电制造
    "600809",  # 山西汾酒
    "000568",  # 泸州老窖
    "002304",  # 洋河股份
    "600887",  # 伊利股份
    "603288",  # 海天味业
    "000895",  # 双汇发展
    "601888",  # 中国中免
    "002714",  # 牧原股份
    "300498",  # 温氏股份
    "000651",  # 格力电器
    "000725",  # 京东方A
    "002415",  # 海康威视
    # 军工 / 制造 / 交运 / 基建
    "600760",  # 中航沈飞
    "600893",  # 航发动力
    "002179",  # 中航光电
    "600150",  # 中国船舶
    "601766",  # 中国中车
    "601668",  # 中国建筑
    "601390",  # 中国中铁
    "601919",  # 中远海控
    "600009",  # 上海机场
    "601111",  # 中国国航
    "002352",  # 顺丰控股
    # 大金融 / 银行 / 保险 / 券商
    "601288",  # 农业银行
    "601988",  # 中国银行
    "601939",  # 建设银行
    "601328",  # 交通银行
    "601658",  # 邮储银行
    "600000",  # 浦发银行
    "601628",  # 中国人寿
    "601601",  # 中国太保
    "601211",  # 国泰君安
    "600837",  # 海通证券
    # 医药 / 运营商
    "300015",  # 爱尔眼科
    "000538",  # 云南白药
    "600436",  # 片仔癀
    "300122",  # 智飞生物
    "600050",  # 中国联通
    "601728",  # 中国电信
]

ASHARE_BROAD_SYMBOLS: list[str] = list(dict.fromkeys([*ASHARE_CORE_SYMBOLS, *ASHARE_BROAD_EXTRA_SYMBOLS]))

# Fixed research universe. Membership does not depend on returns, validation or data availability.
ASHARE_PEER_EXTRA = [
    "688012", "688008", "603501", "603986", "002049", "300502",
    "300476", "002463", "601127", "600104", "000625", "601633",
    "300014", "002460", "002466", "601288", "601988", "601628",
    "601601", "600809", "000568", "002304", "000651", "601985",
    "600050", "601728", "601600", "603993", "600547", "600489",
]
ASHARE_PEER_SYMBOLS = [*ASHARE_CORE_SYMBOLS, *ASHARE_PEER_EXTRA]

POOLS: dict[str, dict[str, Any]] = {
    "ashare_peer": {
        "id": "ashare_peer",
        "label": "A股同业扩展池 (60只)",
        "symbols": ASHARE_PEER_SYMBOLS,
    },
    "etf_core": {
        "id": "etf_core",
        "label": "核心 ETF 池 (20只)",
        "symbols": ETF_CORE_SYMBOLS,
    },
    "ashare_core": {
        "id": "ashare_core",
        "label": "A股核心龙头池 (30只)",
        "symbols": ASHARE_CORE_SYMBOLS,
    },
    "mixed_all": {
        "id": "mixed_all",
        "label": "A股 + ETF 全池 (50只)",
        "symbols": list(dict.fromkeys([*ASHARE_CORE_SYMBOLS, *ETF_CORE_SYMBOLS])),
    },
    "ashare_broad": {
        "id": "ashare_broad",
        "label": "A股百股扩容池 (100只)",
        "symbols": ASHARE_BROAD_SYMBOLS,
    },
    "all_local": {
        "id": "all_local",
        "label": "本地全仓池 (已缓存 + 自选)",
        "symbols": [],
        "dynamic": True,
    },
}

KNOWN_NAMES: dict[str, str] = {
    "510300": "沪深300ETF",
    "510500": "中证500ETF",
    "159915": "创业板ETF",
    "588000": "科创50ETF",
    "512100": "中证1000ETF",
    "510050": "上证50ETF",
    "510880": "红利ETF",
    "512880": "证券ETF",
    "512480": "半导体ETF",
    "159995": "芯片ETF",
    "159819": "人工智能ETF",
    "159050": "机器人ETF广发",
    "512660": "军工ETF",
    "512010": "医药ETF",
    "515030": "新能源车ETF",
    "159928": "消费ETF",
    "512800": "银行ETF",
    "518880": "黄金ETF",
    "513180": "恒生科技ETF",
    "513100": "纳指ETF",
    "513050": "中概互联ETF",
    "600519": "贵州茅台",
    "300750": "宁德时代",
    "600036": "招商银行",
    "601318": "中国平安",
    "002594": "比亚迪",
    "000858": "五粮液",
    "000333": "美的集团",
    "601899": "紫金矿业",
    "600900": "长江电力",
    "002475": "立讯精密",
    "300308": "中际旭创",
    "601138": "工业富联",
    "688041": "海光信息",
    "688256": "寒武纪",
    "002371": "北方华创",
    "688981": "中芯国际",
    "300760": "迈瑞医疗",
    "603259": "药明康德",
    "600276": "恒瑞医药",
    "300059": "东方财富",
    "600030": "中信证券",
    "601166": "兴业银行",
    "601398": "工商银行",
    "601857": "中国石油",
    "601088": "中国神华",
    "600941": "中国移动",
    "600690": "海尔智家",
    "600031": "三一重工",
    "600309": "万华化学",
    "000001": "平安银行",
    "300502": "新易盛",
    "000063": "中兴通讯",
    "002230": "科大讯飞",
    "688111": "金山办公",
    "688012": "中微公司",
    "688008": "澜起科技",
    "603501": "韦尔股份",
    "603986": "兆易创新",
    "002049": "紫光国微",
    "300476": "胜宏科技",
    "002463": "沪电股份",
    "601127": "赛力斯",
    "600104": "上汽集团",
    "000625": "长安汽车",
    "601633": "长城汽车",
    "002129": "TCL中环",
    "601012": "隆基绿能",
    "300274": "阳光电源",
    "600438": "通威股份",
    "300014": "亿纬锂能",
    "002460": "赣锋锂业",
    "002466": "天齐锂业",
    "600406": "国电南瑞",
    "600089": "特变电工",
    "601985": "中国核电",
    "600028": "中国石化",
    "600019": "宝钢股份",
    "601600": "中国铝业",
    "603993": "洛阳钼业",
    "600547": "山东黄金",
    "600489": "中金黄金",
    "600809": "山西汾酒",
    "000568": "泸州老窖",
    "002304": "洋河股份",
    "600887": "伊利股份",
    "603288": "海天味业",
    "000895": "双汇发展",
    "601888": "中国中免",
    "002714": "牧原股份",
    "300498": "温氏股份",
    "000651": "格力电器",
    "000725": "京东方A",
    "002415": "海康威视",
    "600760": "中航沈飞",
    "600893": "航发动力",
    "002179": "中航光电",
    "600150": "中国船舶",
    "601766": "中国中车",
    "601668": "中国建筑",
    "601390": "中国中铁",
    "601919": "中远海控",
    "600009": "上海机场",
    "601111": "中国国航",
    "002352": "顺丰控股",
    "601288": "农业银行",
    "601988": "中国银行",
    "601939": "建设银行",
    "601328": "交通银行",
    "601658": "邮储银行",
    "600000": "浦发银行",
    "601628": "中国人寿",
    "601601": "中国太保",
    "601211": "国泰君安",
    "600837": "海通证券",
    "300015": "爱尔眼科",
    "000538": "云南白药",
    "600436": "片仔癀",
    "300122": "智飞生物",
    "600050": "中国联通",
    "601728": "中国电信",
}


def parquet_capable() -> bool:
    return bool(pl is not None or _HAS_PYARROW)


def _storage_engine_name(parquet_exists: bool) -> str:
    if parquet_exists:
        if pl is not None:
            return "polars+parquet"
        if _HAS_PYARROW:
            return "pandas+parquet"
    return "csv-only"


def _resolve_display_name(key: str, fetched: str | None, existing: str | None) -> str:
    code = key.split(":")[-1]
    for candidate in (fetched, existing):
        if candidate and candidate.strip() not in ("", code, key):
            return candidate.strip()
    return KNOWN_NAMES.get(code, code)


def _meta_path(cache_dir: Path = OHLCV_CACHE_DIR) -> Path:
    return cache_dir / "meta.json"


def _load_meta(cache_dir: Path = OHLCV_CACHE_DIR) -> dict[str, dict[str, Any]]:
    path = _meta_path(cache_dir)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_meta(meta: dict[str, dict[str, Any]], cache_dir: Path = OHLCV_CACHE_DIR) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    _meta_path(cache_dir).write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")


def _csv_path(canonical_key: str, cache_dir: Path = OHLCV_CACHE_DIR) -> Path:
    return cache_dir / f"{canonical_key.replace(':', '_')}.csv"


def _read_cached_frame(
    canonical_key: str,
    min_bars: int = 120,
    allow_stale: bool = False,
    cache_dir: Path = OHLCV_CACHE_DIR,
) -> pd.DataFrame | None:
    path = _csv_path(canonical_key, cache_dir=cache_dir)
    if not path.exists():
        return None
    if not allow_stale and (time.time() - path.stat().st_mtime > CACHE_TTL_SECONDS):
        return None
    try:
        df = pd.read_csv(path, parse_dates=["date"])
        if len(df) < min_bars:
            return None
        return df.sort_values("date").reset_index(drop=True)
    except Exception:
        return None


def _write_cached_frame(canonical_key: str, df: pd.DataFrame, cache_dir: Path = OHLCV_CACHE_DIR) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    out = df.copy()
    out["date"] = pd.to_datetime(out["date"]).dt.strftime("%Y-%m-%d")
    out.to_csv(_csv_path(canonical_key, cache_dir=cache_dir), index=False)


def _normalize_frame_for_parquet(canonical_key: str, df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    out["symbol"] = canonical_key
    out["date"] = pd.to_datetime(out["date"]).dt.tz_localize(None)
    for col in ("open", "high", "low", "close", "volume", "amount"):
        if col not in out.columns:
            out[col] = 0.0
        out[col] = pd.to_numeric(out[col], errors="coerce").fillna(0.0).astype("float64")
    return out[PARQUET_COLUMNS]


def _write_parquet_atomic(df_or_pl: Any, path: Path = PARQUET_STORE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".parquet.tmp")
    if pl is not None and isinstance(df_or_pl, pl.DataFrame):
        df_or_pl.write_parquet(tmp_path, compression="zstd")
    elif pl is not None and isinstance(df_or_pl, pd.DataFrame):
        pl.from_pandas(df_or_pl).write_parquet(tmp_path, compression="zstd")
    elif _HAS_PYARROW and isinstance(df_or_pl, pd.DataFrame):
        df_or_pl.to_parquet(tmp_path, index=False, compression="zstd")
    else:
        raise RuntimeError("Neither polars nor pyarrow is installed for Parquet output.")
    os.replace(tmp_path, path)


def build_parquet_store_from_csv(
    force: bool = False,
    store_path: Path = PARQUET_STORE_PATH,
    cache_dir: Path = OHLCV_CACHE_DIR,
) -> dict[str, Any]:
    """Consolidate all CSVs in ohlcv_cache into a unified zstd-compressed Parquet store."""
    t0 = time.perf_counter()
    if not parquet_capable():
        return {
            "ok": False,
            "engine": "csv-only",
            "reason": "polars and pyarrow not installed",
        }
    csv_files = sorted(cache_dir.glob("*.csv")) if cache_dir.exists() else []
    csv_kb = sum(p.stat().st_size for p in csv_files) / 1024.0
    if not csv_files:
        return {
            "ok": False,
            "engine": _storage_engine_name(store_path.exists()),
            "symbols": 0,
            "rows": 0,
            "csv_kb": 0.0,
            "parquet_kb": round(store_path.stat().st_size / 1024.0, 2) if store_path.exists() else 0.0,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }
    if store_path.exists() and not force:
        latest_csv_mtime = max(p.stat().st_mtime for p in csv_files)
        if store_path.stat().st_mtime >= latest_csv_mtime:
            stats = get_storage_stats(store_path=store_path, cache_dir=cache_dir)
            stats["ok"] = True
            stats["rebuilt"] = False
            stats["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            return stats

    chunks: list[pd.DataFrame] = []
    with _CACHE_LOCK:
        for csv_file in csv_files:
            stem = csv_file.stem
            canonical_key = stem.replace("_", ":", 1) if "_" in stem else parse_symbol(stem).canonical_key
            try:
                df = pd.read_csv(csv_file)
                if df.empty or "date" not in df.columns or "close" not in df.columns:
                    continue
                chunks.append(_normalize_frame_for_parquet(canonical_key, df))
            except Exception:
                continue

        if not chunks:
            return {"ok": False, "engine": _storage_engine_name(store_path.exists()), "symbols": 0, "rows": 0}

        if pl is not None:
            combined_pl = pl.concat([pl.from_pandas(c) for c in chunks], how="vertical_relaxed")
            combined_pl = (
                combined_pl.with_columns(pl.col("date").cast(pl.Datetime("ns")))
                .sort(["symbol", "date"])
                .unique(subset=["symbol", "date"], keep="last", maintain_order=True)
            )
            _write_parquet_atomic(combined_pl, store_path)
            total_rows = int(combined_pl.height)
            total_syms = int(combined_pl.select(pl.col("symbol").n_unique()).item())
        else:
            combined_pd = pd.concat(chunks, ignore_index=True)
            combined_pd = (
                combined_pd.sort_values(["symbol", "date"])
                .drop_duplicates(subset=["symbol", "date"], keep="last")
                .reset_index(drop=True)
            )
            _write_parquet_atomic(combined_pd, store_path)
            total_rows = int(len(combined_pd))
            total_syms = int(combined_pd["symbol"].nunique())

    parquet_kb = store_path.stat().st_size / 1024.0
    ratio = round(csv_kb / parquet_kb, 2) if parquet_kb > 0 else 0.0
    return {
        "ok": True,
        "rebuilt": True,
        "engine": _storage_engine_name(True),
        "symbols": total_syms,
        "rows": total_rows,
        "csv_count": len(csv_files),
        "csv_kb": round(csv_kb, 2),
        "parquet_kb": round(parquet_kb, 2),
        "compression_ratio": ratio,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "path": str(store_path),
    }


def ensure_parquet_store(
    store_path: Path = PARQUET_STORE_PATH,
    cache_dir: Path = OHLCV_CACHE_DIR,
) -> bool:
    if not parquet_capable():
        return False
    if store_path.exists():
        return True
    res = build_parquet_store_from_csv(force=True, store_path=store_path, cache_dir=cache_dir)
    return bool(res.get("ok") and store_path.exists())


def upsert_parquet_frames(
    frames: dict[str, pd.DataFrame],
    store_path: Path = PARQUET_STORE_PATH,
) -> None:
    if not frames or not parquet_capable():
        return
    chunks = [_normalize_frame_for_parquet(k, df) for k, df in frames.items() if df is not None and not df.empty]
    if not chunks:
        return
    updated_keys = sorted(frames.keys())
    with _CACHE_LOCK:
        if pl is not None:
            new_pl = pl.concat([pl.from_pandas(c) for c in chunks], how="vertical_relaxed").with_columns(
                pl.col("date").cast(pl.Datetime("ns"))
            )
            if store_path.exists():
                existing_pl = pl.read_parquet(store_path).filter(~pl.col("symbol").is_in(updated_keys))
                merged_pl = pl.concat([existing_pl, new_pl], how="vertical_relaxed")
            else:
                merged_pl = new_pl
            merged_pl = merged_pl.sort(["symbol", "date"]).unique(
                subset=["symbol", "date"], keep="last", maintain_order=True
            )
            _write_parquet_atomic(merged_pl, store_path)
        else:
            new_pd = pd.concat(chunks, ignore_index=True)
            if store_path.exists():
                existing_pd = pd.read_parquet(store_path)
                existing_pd = existing_pd[~existing_pd["symbol"].isin(updated_keys)]
                merged_pd = pd.concat([existing_pd, new_pd], ignore_index=True)
            else:
                merged_pd = new_pd
            merged_pd = (
                merged_pd.sort_values(["symbol", "date"])
                .drop_duplicates(subset=["symbol", "date"], keep="last")
                .reset_index(drop=True)
            )
            _write_parquet_atomic(merged_pd, store_path)


def read_parquet_frames(
    symbols: list[str] | None = None,
    min_bars: int = 120,
    store_path: Path = PARQUET_STORE_PATH,
) -> dict[str, pd.DataFrame]:
    if not store_path.exists() or not parquet_capable():
        return {}
    try:
        if pl is not None:
            lf = pl.scan_parquet(store_path)
            if symbols:
                lf = lf.filter(pl.col("symbol").is_in(symbols))
            pdf = lf.sort(["symbol", "date"]).collect().to_pandas()
        else:
            pdf = pd.read_parquet(store_path)
            if symbols:
                sym_set = set(symbols)
                pdf = pdf[pdf["symbol"].isin(sym_set)]
            pdf = pdf.sort_values(["symbol", "date"])
    except Exception:
        return {}

    if pdf.empty:
        return {}

    cols = ["date", "open", "high", "low", "close", "volume", "amount"]
    out: dict[str, pd.DataFrame] = {}
    for sym, grp in pdf.groupby("symbol", sort=False):
        if len(grp) < min_bars:
            continue
        sub = grp[cols].reset_index(drop=True)
        out[str(sym)] = sub
    return out


def get_storage_stats(
    store_path: Path = PARQUET_STORE_PATH,
    cache_dir: Path = OHLCV_CACHE_DIR,
) -> dict[str, Any]:
    csv_files = sorted(cache_dir.glob("*.csv")) if cache_dir.exists() else []
    csv_kb = sum(p.stat().st_size for p in csv_files) / 1024.0
    parquet_exists = store_path.exists()
    parquet_kb = (store_path.stat().st_size / 1024.0) if parquet_exists else 0.0

    symbol_count = len(csv_files)
    row_count = 0
    latest_date = None
    if parquet_exists and parquet_capable():
        try:
            if pl is not None:
                stats_row = (
                    pl.scan_parquet(store_path)
                    .select(
                        pl.len().alias("rows"),
                        pl.col("symbol").n_unique().alias("syms"),
                        pl.col("date").max().alias("max_date"),
                    )
                    .collect()
                    .to_dicts()[0]
                )
                row_count = int(stats_row["rows"] or 0)
                symbol_count = int(stats_row["syms"] or 0)
                if stats_row["max_date"] is not None:
                    latest_date = pd.Timestamp(stats_row["max_date"]).strftime("%Y-%m-%d")
            else:
                pdf = pd.read_parquet(store_path, columns=["symbol", "date"])
                row_count = int(len(pdf))
                symbol_count = int(pdf["symbol"].nunique())
                if not pdf.empty:
                    latest_date = pd.Timestamp(pdf["date"].max()).strftime("%Y-%m-%d")
        except Exception:
            pass

    ratio = round(csv_kb / parquet_kb, 2) if parquet_kb > 0 and csv_kb > 0 else 0.0
    return {
        "engine": _storage_engine_name(parquet_exists),
        "polars_installed": pl is not None,
        "pyarrow_installed": _HAS_PYARROW,
        "parquet_exists": parquet_exists,
        "parquet_kb": round(parquet_kb, 2),
        "csv_count": len(csv_files),
        "csv_kb": round(csv_kb, 2),
        "compression_ratio": ratio,
        "symbol_count": symbol_count,
        "row_count": row_count,
        "latest_date": latest_date,
        "parquet_path": str(store_path),
    }


def _read_watchlist_keys(db_path: Path = DB_PATH) -> list[str]:
    if not db_path.exists():
        return []
    try:
        conn = sqlite3.connect(db_path, timeout=30.0)
        try:
            conn.execute("PRAGMA busy_timeout=15000")
            rows = conn.execute("SELECT canonical_key FROM watchlist ORDER BY id ASC").fetchall()
            return [str(r[0]) for r in rows if r and r[0]]
        finally:
            conn.close()
    except Exception:
        return []


def get_pool_symbols(
    pool_id: str,
    store_path: Path = PARQUET_STORE_PATH,
    cache_dir: Path = OHLCV_CACHE_DIR,
    db_path: Path = DB_PATH,
) -> list[str]:
    if pool_id not in POOLS:
        raise ValueError(f"Unsupported pool: {pool_id}. Choose from {list(POOLS)}")
    if pool_id != "all_local":
        return list(POOLS[pool_id]["symbols"])

    ordered: list[str] = []
    seen: set[str] = set()

    def _add(sym: str) -> None:
        key = parse_symbol(sym).canonical_key
        if key not in seen:
            seen.add(key)
            ordered.append(key)

    if store_path.exists() and parquet_capable():
        try:
            if pl is not None:
                syms = pl.scan_parquet(store_path).select("symbol").unique().collect()["symbol"].to_list()
            else:
                syms = pd.read_parquet(store_path, columns=["symbol"])["symbol"].unique().tolist()
            for s in sorted(str(x) for x in syms):
                _add(s)
        except Exception:
            pass

    if cache_dir.exists():
        for csv_file in sorted(cache_dir.glob("*.csv")):
            stem = csv_file.stem
            _add(stem.replace("_", ":", 1) if "_" in stem else stem)

    for w in _read_watchlist_keys(db_path=db_path):
        _add(w)

    if not ordered:
        return [parse_symbol(s).canonical_key for s in POOLS["mixed_all"]["symbols"]]
    return ordered


def get_pools_summary() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for k, v in POOLS.items():
        syms = get_pool_symbols(k) if k == "all_local" else v["symbols"]
        out.append({"id": k, "label": v["label"], "count": len(syms)})
    return out


def _is_symbol_fresh(
    canonical_key: str,
    meta: dict[str, dict[str, Any]],
    cache_dir: Path = OHLCV_CACHE_DIR,
) -> bool:
    now = time.time()
    entry = meta.get(canonical_key) or {}
    updated_ts = entry.get("updated_ts")
    if isinstance(updated_ts, (int, float)) and (now - float(updated_ts) <= CACHE_TTL_SECONDS):
        return True
    csv_file = _csv_path(canonical_key, cache_dir=cache_dir)
    if csv_file.exists() and (now - csv_file.stat().st_mtime <= CACHE_TTL_SECONDS):
        return True
    return False


def _load_one_symbol(
    raw_sym: str,
    lookback_days: int,
    force_refresh: bool,
    stale_frame: pd.DataFrame | None = None,
) -> dict[str, Any]:
    parsed = parse_symbol(raw_sym)
    key = parsed.canonical_key
    if not force_refresh:
        cached = _read_cached_frame(key)
        if cached is not None:
            return {
                "status": "cached",
                "key": key,
                "name": None,
                "is_etf": parsed.is_etf,
                "df": cached,
            }

    try:
        parsed_res, name, df = fetch_daily_ohlcv(key, lookback_days=lookback_days, force_refresh=force_refresh)
        if df.attrs.get("fallback_bar"):
            return {"status": "cached_stale", "key": key, "name": name,
                    "is_etf": parsed_res.is_etf, "df": df}
        _write_cached_frame(parsed_res.canonical_key, df)
        return {
            "status": "fetched",
            "key": parsed_res.canonical_key,
            "name": name,
            "is_etf": parsed_res.is_etf,
            "df": df,
        }
    except Exception:
        fallback = stale_frame if stale_frame is not None else _read_cached_frame(key, allow_stale=True)
        if fallback is not None:
            return {
                "status": "cached_stale",
                "key": key,
                "name": None,
                "is_etf": parsed.is_etf,
                "df": fallback,
            }
        raise


def load_pool_frames(
    pool_id: str = "ashare_core",
    lookback_days: int = 480,
    force_refresh: bool = False,
) -> tuple[dict[str, pd.DataFrame], dict[str, dict[str, Any]], list[dict[str, str]]]:
    symbols = get_pool_symbols(pool_id)
    ordered_keys = [parse_symbol(s).canonical_key for s in symbols]
    frames: dict[str, pd.DataFrame] = {}
    errors: list[dict[str, str]] = []

    ensure_parquet_store()

    with _CACHE_LOCK:
        meta = _load_meta()

    parquet_frames = read_parquet_frames(ordered_keys, min_bars=120)
    to_fetch: list[str] = []

    if not force_refresh:
        for raw_sym, key in zip(symbols, ordered_keys):
            p_df = parquet_frames.get(key)
            is_fresh = pool_id == "all_local" or _is_symbol_fresh(key, meta)
            if p_df is not None and is_fresh:
                parsed = parse_symbol(key)
                frames[key] = p_df
                existing_name = (meta.get(key) or {}).get("name")
                meta[key] = {
                    "canonical_key": key,
                    "name": _resolve_display_name(key, None, existing_name),
                    "is_etf": bool(parsed.is_etf),
                    "bars": int(len(p_df)),
                    "last_date": pd.Timestamp(p_df["date"].iloc[-1]).strftime("%Y-%m-%d"),
                    "source": "parquet_cache",
                    "updated_ts": (meta.get(key) or {}).get("updated_ts", time.time()),
                }
            else:
                to_fetch.append(raw_sym)
    else:
        to_fetch = list(symbols)

    fetched_for_parquet: dict[str, pd.DataFrame] = {}
    if to_fetch:
        now_ts = time.time()
        with ThreadPoolExecutor(max_workers=4) as pool:
            fut_map = {
                pool.submit(
                    _load_one_symbol,
                    sym,
                    lookback_days,
                    force_refresh,
                    parquet_frames.get(parse_symbol(sym).canonical_key),
                ): sym
                for sym in to_fetch
            }
            for fut in as_completed(fut_map):
                raw_sym = fut_map[fut]
                try:
                    res = fut.result()
                    key = res["key"]
                    frames[key] = res["df"]
                    if res["status"] == "fetched":
                        fetched_for_parquet[key] = res["df"]
                    existing_name = (meta.get(key) or {}).get("name")
                    resolved_name = _resolve_display_name(key, res["name"], existing_name)
                    meta[key] = {
                        "canonical_key": key,
                        "name": resolved_name,
                        "is_etf": bool(res["is_etf"]),
                        "bars": int(len(res["df"])),
                        "last_date": pd.Timestamp(res["df"]["date"].iloc[-1]).strftime("%Y-%m-%d"),
                        "source": res["status"],
                        "updated_ts": now_ts if res["status"] == "fetched" else (meta.get(key) or {}).get("updated_ts"),
                    }
                except Exception as exc:
                    errors.append({"symbol": raw_sym, "error": str(exc)})

    if fetched_for_parquet:
        try:
            upsert_parquet_frames(fetched_for_parquet)
        except Exception:
            pass

    with _CACHE_LOCK:
        merged_meta = _load_meta()
        merged_meta.update(meta)
        _save_meta(merged_meta)

    ordered_frames = {k: frames[k] for k in ordered_keys if k in frames}
    pool_meta = {
        k: merged_meta.get(k, {"canonical_key": k, "name": KNOWN_NAMES.get(k.split(":")[-1], k), "is_etf": False})
        for k in ordered_frames
    }
    return ordered_frames, pool_meta, errors


def sync_pool_data(
    pool_id: str = "ashare_core",
    lookback_days: int = 480,
    force_refresh: bool = False,
) -> dict[str, Any]:
    symbols = get_pool_symbols(pool_id)
    frames, meta, errors = load_pool_frames(
        pool_id=pool_id,
        lookback_days=lookback_days,
        force_refresh=force_refresh,
    )
    fetched_count = sum(1 for v in meta.values() if v.get("source") == "fetched")
    cached_count = sum(
        1 for v in meta.values() if v.get("source") in ("cached", "parquet_cache", "cached_stale")
    )
    last_dates = [v.get("last_date", "") for v in meta.values() if v.get("last_date")]
    return {
        "pool_id": pool_id,
        "pool_label": POOLS[pool_id]["label"],
        "requested": len(symbols),
        "loaded": len(frames),
        "fetched": fetched_count,
        "cached": cached_count,
        "latest_date": max(last_dates) if last_dates else None,
        "storage": get_storage_stats(),
        "errors": errors,
    }
