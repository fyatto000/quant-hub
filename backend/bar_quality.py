"""Shared validation for OHLCV inputs and matched-basis forecast settlement."""
import math

import numpy as np
import pandas as pd


def validate(data):
    cols = ["open", "high", "low", "close", "volume"]
    if data.empty or not set(cols + ["date"]).issubset(data.columns):
        raise ValueError("缺少日线或必要字段")
    dates = pd.to_datetime(data["date"], errors="coerce").dt.normalize()
    if dates.isna().any() or not dates.is_monotonic_increasing or dates.duplicated().any():
        raise ValueError("行情日期无效、重复或乱序")
    values = data[cols].to_numpy(float)
    if not np.isfinite(values).all() or (values[:, :4] <= 0).any() or (values[:, 4] < 0).any():
        raise ValueError("价格或成交量无效")
    o, h, l, c, _ = values.T
    bad = (h < np.maximum(o, c)) | (l > np.minimum(o, c))
    if bad.any():
        raise ValueError(f"{dates.iloc[np.argmax(bad)].date()} 开盘或收盘超出高低价区间")


def settlement_prices(row, frame, actual_date):
    """Keep original locks intact. Rebase closed signals only, never intraday entries."""
    from .market_quality import require_uncontested
    base, close = row["base_date"], float(row["base_close"])
    require_uncontested(row["symbol"], base, actual_date)
    if frame.attrs.get("fallback_bar"):
        raise ValueError("回退行情不可结算")
    source = frame.attrs.get("price_basis", "unknown")
    closed = row["created_at"] >= base + "T15:10"
    if closed and source in ("raw", "mixed"):
        # A raw domestic stock chart can be displayed but cannot implicitly
        # substitute for a dividend-adjusted outcome.
        from .research_history import cached_frame
        try:
            frame = cached_frame(row["symbol"], pd.Timestamp(actual_date).date())
        except (ValueError, OSError, KeyError) as exc:
            raise ValueError("缺少同口径前复权行情，等待补齐") from exc
        source = "research_qfq"
    dates = pd.to_datetime(frame["date"]).dt.strftime("%Y-%m-%d")
    actual = frame.loc[dates == actual_date, "close"]
    if len(actual) != 1 or actual_date <= base:
        raise ValueError("结算日期无效或有重复报价")
    basis = "locked"
    if closed and source in ("qfq", "research_qfq", "auto_adjust"):
        matched = frame.loc[dates == base, "close"]
        if len(matched) != 1:
            raise ValueError("缺少唯一的同口径基准日收盘价")
        close = float(matched.iloc[0])
        basis = source
    actual_close = float(actual.iloc[0])
    if not all(math.isfinite(v) and v > 0 for v in (float(row["base_close"]), close, actual_close)):
        raise ValueError("结算价格无效")
    return close, actual_close, basis
