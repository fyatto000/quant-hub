"""Dedicated long-window research cache, separate from live quotes and order data."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from uuid import uuid4

import numpy as np
import pandas as pd

from .config import DATA_DIR
from .market_data import _fetch_tencent_ohlcv, parse_symbol, provider_registry
from .quant_universe import get_pool_symbols
from .trading_calendar import CST, latest_session

CACHE = DATA_DIR / "research_qfq"
BARS = 800
MIN_BARS = 650


def closed_day(now):
    local = now.astimezone(CST)
    if local.strftime("%H:%M") < "15:10":
        local -= timedelta(days=1)
    return latest_session(local.replace(hour=16, minute=0))


def _validated(raw, day):
    if raw.empty or raw.attrs.get("fallback_bar"):
        raise ValueError("缺少前复权行情")
    data = raw.copy()
    data["date"] = pd.to_datetime(data["date"]).dt.normalize()
    data = data.loc[data["date"] <= pd.Timestamp(day)].tail(BARS).reset_index(drop=True)
    if len(data) < MIN_BARS or data.date.iloc[-1].date() != day:
        raise ValueError(f"截至 {day} 缺少最新行情或不足 {MIN_BARS} 根日线")
    if not data.date.is_monotonic_increasing or data.date.duplicated().any():
        raise ValueError("行情日期重复或乱序")
    prices = data[["open", "close", "high", "low"]].to_numpy(float)
    volume = data[["volume", "amount"]].to_numpy(float)
    if not np.isfinite(volume).all() or (volume < 0).any():
        raise ValueError("成交量或成交额无效")
    if not np.isfinite(prices).all() or (prices <= 0).any():
        raise ValueError("前复权价格无效")
    return data


def _load(symbol, day, network):
    parsed = parse_symbol(symbol)
    path = CACHE / (parsed.canonical_key.replace(":", "_") + ".csv")
    if path.exists():
        try:
            cached = _validated(pd.read_csv(path, float_precision="round_trip"), day)
            if cached["provider"].nunique(dropna=False) == 1 and cached["provider"].iloc[0] in ("tencent", "sina"):
                return cached
        except (KeyError, ValueError, OSError):
            pass
    if "tencent" not in network:
        raise ValueError("长样本缓存未就绪，腾讯行情源已关闭或冷却中")
    raw = _fetch_tencent_ohlcv(parsed, BARS, require_qfq=True)
    source = "tencent"
    # Some Tencent responses only include unadjusted 'day' rows. Never splice
    # them into an adjusted series. Request a complete adjusted frame instead.
    if raw.empty and "sina" in network:
        import akshare as ak
        code = ("sh" if parsed.venue == "XSHG" else "sz") + parsed.code
        fetch_sina = getattr(ak, "stock_zh_a_hist_sina", None) or ak.stock_zh_a_daily
        raw = fetch_sina(symbol=code, start_date=(day - timedelta(days=1400)).strftime("%Y%m%d"),
                         end_date=day.strftime("%Y%m%d"), adjust="qfq")
        source = "sina"
    data = _validated(raw, day)
    data["provider"] = source
    CACHE.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{uuid4().hex}.tmp")
    try:
        data.to_csv(tmp, index=False)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    return data


def load_history(pool):
    if pool not in ("ashare_core", "ashare_peer"):
        raise ValueError("仅支持核心池和同业扩展池")
    day = closed_day(datetime.now(CST))
    names = [parse_symbol(s).canonical_key for s in get_pool_symbols(pool)]
    network = {p["id"] for p in provider_registry.list_providers()["ohlcv"]
               if p["enabled"] and not p["in_cooldown"]}
    frames, errors = {}, []
    with ThreadPoolExecutor(max_workers=3) as workers:
        jobs = {s: workers.submit(_load, s, day, network) for s in names}
        for symbol, job in jobs.items():
            try:
                frames[symbol] = job.result()
            except Exception as exc:
                errors.append(f"{symbol} {str(exc)[:100]}")
    if errors:
        raise ValueError(f"长样本缺少 {len(errors)} 只，保留已同步数据，未缩减标的池。{errors[0]}")
    return frames
