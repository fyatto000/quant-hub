"""Dedicated long-window research cache, separate from live quotes and order data."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from uuid import uuid4

import numpy as np
import pandas as pd

from . import adjusted_sources as sources
from .bar_quality import validate
from .config import DATA_DIR
from .market_data import _fetch_tdx_ohlcv, _fetch_tencent_ohlcv, parse_symbol, provider_registry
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
    if len(data) < MIN_BARS:
        raise ValueError(f"只有 {len(data)} 根日线，至少需 {MIN_BARS} 根")
    if data.date.iloc[-1].date() != day:
        raise ValueError(f"仅更新至 {data.date.iloc[-1].date()}，缺少 {day}")
    validate(data)
    amount = data["amount"].to_numpy(float)
    if not np.isfinite(amount).all() or (amount < 0).any():
        raise ValueError("成交额无效")
    data.attrs["price_basis"] = "research_qfq"
    return data


def cached_frame(symbol, day):
    key = parse_symbol(symbol).canonical_key
    path = CACHE / (key.replace(":", "_") + ".csv")
    raw = pd.read_csv(path, float_precision="round_trip")
    if pd.to_datetime(raw.date).max().date() > day and day == closed_day(datetime.now(CST)):
        raise ValueError("复权缓存包含尚未收盘的后续日期")
    data = _validated(raw, day)
    if ("provider" not in data or data.provider.nunique(dropna=False) != 1
            or data.provider.iloc[0] not in sources.LABELS):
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
    if "source_note" in data and pd.notna(data.source_note.iloc[-1]):
        data.attrs["yahoo_note"] = str(data.source_note.iloc[-1])
    if data.attrs["provider"] == "yfinance":
        data.attrs["price_basis"] = "auto_adjust"
    return data


def _source(parsed, day, source):
    if source == "tencent":
        return _fetch_tencent_ohlcv(parsed, BARS, require_qfq=True)
    if source == "tdx":
        data = _fetch_tdx_ohlcv(parsed, BARS, strict=True)
        if data.attrs.get("price_basis") != "qfq":
            raise ValueError("除权资料不可用，拒绝使用普通日线")
        return data
    if source == "akshare_em":
        return sources.eastmoney(parsed, day, BARS)
    if source == "yfinance":
        return sources.yahoo(parsed, BARS, closed_day=day)
    if source == "sina_factors":
        return sources.sina(parsed, BARS)
    if source != "sina":
        raise ValueError("不支持的行情源")
    from .sina_history_worker import fetch as fetch_sina
    code = ("sh" if parsed.venue == "XSHG" else "sz") + parsed.code
    return fetch_sina(symbol=code, start_date=(day - timedelta(days=1400)).strftime("%Y%m%d"),
                      end_date=day.strftime("%Y%m%d"), adjust="qfq")


class HistoryUnavailable(ValueError):
    def __init__(self, attempts):
        self.attempts = attempts
        super().__init__("；".join(f"{name} {message}" for name, message in attempts.items())
                         or "长样本未就绪，可用行情源已关闭或冷却中")


def enabled_sources():
    providers = provider_registry.list_providers()["ohlcv"]
    return tuple(p["id"] for p in providers if p["enabled"] and p["id"] in sources.LABELS)


def available_sources():
    return tuple(p["id"] for p in provider_registry.list_providers()["ohlcv"]
                 if p["enabled"] and not p["in_cooldown"] and p["id"] in sources.LABELS)


def _reason(exc):
    # Do not persist provider URLs, proxy details or credentials.
    if isinstance(exc, ValueError) and not isinstance(exc, UnicodeError):
        msg = str(exc)
        if msg and "://" not in msg and any("一" <= ch <= "鿿" for ch in msg):
            return msg[:90]
    return f"未取得合格日线（{type(exc).__name__}）"


def _load(symbol, day, network, *, enabled=None):
    parsed = parse_symbol(symbol)
    path = CACHE / (parsed.canonical_key.replace(":", "_") + ".csv")
    errors = {}
    if path.exists():
        try:
            saved = cached_frame(symbol, day)
            if saved.attrs["provider"] == "yfinance" and "verified_close_day" not in saved:
                raise ValueError("海外旧缓存需要重新确认收盘时间")
            if not enabled or saved.attrs["provider"] in enabled:
                return saved
            errors["缓存"] = "上次使用的来源已停用"
        except (KeyError, ValueError, OSError) as exc:
            errors["缓存"] = _reason(exc)
    # Never splice series. Both Sina routes are a single source for cross-checks.
    order = [p for p in sources.LABELS if p in network] if isinstance(network, set) else list(network)
    if isinstance(network, set) and "tencent" in order:
        order.insert(0, order.pop(order.index("tencent")))
    if "sina" in order:
        order.insert(order.index("sina")+1, "sina_factors")
    for route in order:
        source = "sina" if route == "sina_factors" else route
        label = "新浪因子" if route == "sina_factors" else sources.LABELS[source]
        try:
            raw = _source(parsed, day, route)
            if raw.attrs.get("price_basis") in ("mixed", "raw"):
                raise ValueError("仅有普通日线，未获复权数据")
            if (raw.attrs.get("price_basis") in ("qfq", "auto_adjust") and not raw.empty
                    and pd.to_datetime(raw.date).max().date() > day):
                raise ValueError("包含后续交易日，无法确认复权基准")
            data = _validated(raw, day)
            data["volume_unit"] = "shares"
            data["provider"] = source
            data.attrs["provider"] = source
            data.attrs["attempts"] = errors
            data.attrs["route"] = label
            if source == "yfinance":
                data.attrs["price_basis"] = "auto_adjust"
                data["verified_close_day"] = day.isoformat()
                if data.attrs.get("yahoo_note"):
                    data["source_note"] = data.attrs["yahoo_note"]
            break
        except Exception as exc:
            errors[label] = _reason(exc)
    else:
        if not order:
            errors["网络"] = "来源已关闭或冷却中"
        raise HistoryUnavailable(errors)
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
    enabled = enabled_sources()
    network = available_sources()
    frames, errors = {}, []
    with ThreadPoolExecutor(max_workers=3) as workers:
        jobs = {s: workers.submit(_load, s, day, network, enabled=enabled) for s in names}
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
