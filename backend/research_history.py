"""Dedicated long-window research cache, separate from live quotes and order data."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from uuid import uuid4

import numpy as np
import pandas as pd

from .bar_quality import validate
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
    if not {"date", "amount"}.issubset(data.columns):
        raise ValueError("长样本缺少日期或成交额")
    data["date"] = pd.to_datetime(data["date"]).dt.normalize()
    if data.date.isna().any():
        raise ValueError("日线包含无效日期")
    data = data.loc[data["date"] <= pd.Timestamp(day)].tail(BARS).reset_index(drop=True)
    if len(data) < MIN_BARS or data.date.iloc[-1].date() != day:
        raise ValueError(f"截至 {day} 缺少最新行情或不足 {MIN_BARS} 根日线")
    validate(data)
    amount = data["amount"].to_numpy(float)
    if not np.isfinite(amount).all() or (amount < 0).any():
        raise ValueError("成交额无效")
    data.attrs["price_basis"] = "research_qfq"
    return data


def cached_frame(symbol, day):
    key = parse_symbol(symbol).canonical_key
    path = CACHE / (key.replace(":", "_") + ".csv")
    data = _validated(pd.read_csv(path, float_precision="round_trip"), day)
    if ("provider" not in data or data.provider.nunique(dropna=False) != 1
            or data.provider.iloc[0] not in ("tencent", "sina")):
        raise ValueError("前复权来源混用或未知")
    # Legacy Tencent caches unconditionally multiplied A-share volume by 100.
    # Correct only those STAR rows on read, without rewriting the original CSV.
    if data.provider.iloc[0] == "tencent" and key.startswith(("XSHG:688", "XSHG:689")):
        if "volume_unit" not in data:
            data["volume"] = data.volume / 100.
            data["amount"] = data.close * data.volume
            data.attrs["corrected_volume"] = True
        elif not data.volume_unit.eq("shares").all():
            raise ValueError("科创板行情成交量单位不一致")
    data["volume_unit"] = "shares"
    data.attrs["provider"] = data.provider.iloc[0]
    return data


def _source(parsed, day, source):
    if source == "tencent":
        return _fetch_tencent_ohlcv(parsed, BARS, require_qfq=True)
    import akshare as ak
    code = ("sh" if parsed.venue == "XSHG" else "sz") + parsed.code
    fetch_sina = getattr(ak, "stock_zh_a_hist_sina", None) or ak.stock_zh_a_daily
    return fetch_sina(symbol=code, start_date=(day - timedelta(days=1400)).strftime("%Y%m%d"),
                      end_date=day.strftime("%Y%m%d"), adjust="qfq")


def _load(symbol, day, network):
    parsed = parse_symbol(symbol)
    path = CACHE / (parsed.canonical_key.replace(":", "_") + ".csv")
    errors = []
    if path.exists():
        try:
            return cached_frame(symbol, day)
        except (KeyError, ValueError, OSError) as exc:
            errors.append(f"缓存 {str(exc)[:80]}")
    # Switch whole adjusted series only. Never splice a raw day into QFQ.
    for source in ("tencent", "sina"):
        if source not in network:
            continue
        try:
            data = _validated(_source(parsed, day, source), day)
            data["volume_unit"] = "shares"
            data["provider"] = source
            data.attrs["provider"] = source
            break
        except Exception as exc:
            errors.append(f"{source} {str(exc)[:80]}")
    else:
        raise ValueError("；".join(errors) or "长样本缓存未就绪，可用行情源已关闭或冷却中")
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
    from .market_quality import require_clean
    require_clean(frames, day)
    return frames
