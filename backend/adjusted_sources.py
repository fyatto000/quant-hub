"""Whole daily series for research. No quote splicing or fabricated OHLC values."""
import json
from datetime import datetime, time

import httpx
import numpy as np
import pandas as pd

from .bar_quality import validate
from .trading_calendar import CST

LABELS = {"sina": "新浪", "tencent": "腾讯", "tdx": "通达信",
          "akshare_em": "东方财富", "yfinance": "Yahoo Finance"}
PRICES = ["open", "high", "low", "close"]
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130.0.0.0 Safari/537.36"}


def _daily(data):
    if data.empty:
        raise ValueError("未返回日线")
    data = data.copy()
    data["date"] = pd.to_datetime(data["date"]).dt.normalize()
    for col in PRICES + ["volume"]:
        data[col] = pd.to_numeric(data[col], errors="raise").astype(float)
    validate(data)
    return data


def _adjust(raw, multiplier, basis):
    data = _daily(raw)
    ratio = np.asarray(multiplier, dtype=float)
    if (len(ratio) != len(data) or not np.isfinite(ratio).all() or (ratio <= 0).any()
            or not np.isclose(ratio[-1], 1, rtol=1e-5)):
        raise ValueError("复权因子无效或未对齐最新交易日")
    data["amount"] = data.close * data.volume
    data[PRICES] = data[PRICES].mul(ratio, axis=0)
    validate(data)
    data.attrs["price_basis"] = basis
    return data


def sina_series(raw, factors):
    factors = pd.DataFrame(factors)
    if factors.empty or not {"d", "f"}.issubset(factors):
        raise ValueError("缺少新浪前复权因子")
    dates = pd.to_datetime(factors.d)
    if dates.isna().any() or dates.duplicated().any():
        raise ValueError("复权因子日期重复或无效")
    values = pd.Series(factors.f.to_numpy(dtype=float), index=dates).sort_index()
    if not np.isfinite(values).all() or (values <= 0).any():
        raise ValueError("新浪复权因子无效")
    df = pd.DataFrame(raw).rename(columns={"day":"date"})
    # Same divisor convention as AkShare's Sina qfq series. Never backfill future events.
    aligned = values.reindex(pd.to_datetime(df.date), method="ffill")
    return _adjust(df, 1 / aligned.to_numpy(), "qfq")


def sina(parsed, count):
    code = ("sh" if parsed.venue == "XSHG" else "sz") + parsed.code
    with httpx.Client(timeout=5, trust_env=False,
                      headers={**HEADERS, "Referer":"https://finance.sina.com.cn/"}) as client:
        bars = client.get("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData",
                          params=dict(symbol=code, scale=240, ma="no", datalen=count))
        bars.raise_for_status()
        factors = client.get(f"https://finance.sina.com.cn/realstock/company/{code}/qfq.js")
        factors.raise_for_status()
    name, _, payload = factors.text.partition("=")
    if name.strip() != "var " + code + "qfq":
        raise ValueError("新浪因子代码不匹配")
    obj, _ = json.JSONDecoder().raw_decode(payload.lstrip())
    if int(obj["total"]) != len(obj["data"]):
        raise ValueError("新浪复权因子不完整")
    return sina_series(bars.json(), obj["data"])


def sina_close(parsed, day):
    """An independent check against a non-Sina series, never a historical bar."""
    code = ("sh" if parsed.venue == "XSHG" else "sz") + parsed.code
    response = httpx.get("https://hq.sinajs.cn/list=" + code, timeout=4, trust_env=False,
                         headers={**HEADERS, "Referer": "https://finance.sina.com.cn/"})
    response.raise_for_status()
    line = response.content.decode("gb18030").strip()
    prefix = f'var hq_str_{code}="'
    if not line.startswith(prefix) or not line.endswith('";') or len(line.splitlines()) != 1:
        raise ValueError("新浪快照证券代码不匹配")
    cols = line[len(prefix):-2].split(",")
    if len(cols) < 32 or cols[30] != day.isoformat() or time.fromisoformat(cols[31]) < time(15):
        raise ValueError("新浪快照尚未覆盖目标交易日收盘")
    df = _daily(pd.DataFrame([dict(date=cols[30], open=cols[1], close=cols[3],
                                   high=cols[4], low=cols[5], volume=cols[8])]))
    if df.volume.iloc[0] <= 0:
        raise ValueError("新浪收盘快照缺少成交量")
    df.attrs["route"] = "新浪收盘快照"
    return df


def eastmoney(parsed, day, count):
    market = 1 if parsed.venue == "XSHG" else 0
    response = httpx.get("https://push2his.eastmoney.com/api/qt/stock/kline/get",
        params=dict(secid=f"{market}.{parsed.code}", klt=101, fqt=1, lmt=count, end=day.strftime("%Y%m%d"),
                    fields1="f1,f2,f3,f4,f5,f6", fields2="f51,f52,f53,f54,f55,f56,f57"),
        timeout=5, trust_env=False, headers={**HEADERS, "Referer":"https://quote.eastmoney.com/"})
    response.raise_for_status()
    node = response.json()["data"]
    if not node or node["code"] != parsed.code or int(node["market"]) != market:
        raise ValueError("东方财富未返回匹配的证券")
    rows = [line.split(",")[:7] for line in node["klines"]]
    data = _daily(pd.DataFrame(rows, columns=["date","open","close","high","low","volume","amount"]))
    data["amount"] = pd.to_numeric(data.amount, errors="raise")
    data["volume"] *= 100
    data.attrs["price_basis"] = "qfq"
    return data


def _chart(symbol, interval, span):
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        try:
            response = httpx.get(f"https://{host}/v8/finance/chart/{symbol}", timeout=6,
                                 params={"range":span, "interval":interval}, headers=HEADERS)
            response.raise_for_status()
            result = response.json()["chart"]["result"]
            if not result or len(result) != 1 or result[0]["meta"]["symbol"] != symbol:
                raise ValueError("Yahoo 缺少匹配的证券序列")
            return result[0]
        except (httpx.HTTPError, ValueError, TypeError, IndexError, KeyError):
            if host == "query2.finance.yahoo.com":
                raise


def _quotes(node):
    raw = pd.DataFrame(node["indicators"]["quote"][0])[PRICES + ["volume"]]
    raw["date"] = pd.to_datetime(node["timestamp"], unit="s", utc=True).tz_convert(CST).tz_localize(None)
    return raw


def _opening(symbol, row):
    # Daily extremes can include ticks absent from the sampled intraday tape.
    # Only replace the bad opening field. Require matching opening samples in
    # two resolutions, a matching close, and prices contained in the daily range.
    openings = []
    for interval in ("5m", "1m"):
        parts = _quotes(_chart(symbol, interval, "1d"))
        first, last = parts.iloc[0], parts.iloc[-1]
        if (not (parts.date.dt.date == row.date.date()).all() or not parts.date.is_monotonic_increasing
                or parts.date.duplicated().any() or first.date.strftime("%H:%M") != "09:30"
                or last.date.strftime("%H:%M") != "15:00" or not first.low <= first.open <= first.high
                or parts.high.max() > row.high + .001 or parts.low.min() < row.low - .001
                or not np.isclose(last.close, row.close, atol=.001, rtol=1e-6)):
            raise ValueError("Yahoo 同日分时无法印证日线")
        openings.append(first.open)
    if not np.isclose(*openings, atol=.001, rtol=1e-6):
        raise ValueError("Yahoo 09:30 两种分时开盘价不符")
    return openings[0]


def yahoo_series(node, symbol, count=800):
    if node["meta"]["symbol"] != symbol:
        raise ValueError("Yahoo 证券代码不匹配")
    raw = _quotes(node)
    adjusted = np.asarray(node["indicators"]["adjclose"][0]["adjclose"], dtype=float)
    if len(adjusted) != len(raw) or not len(raw):
        raise ValueError("Yahoo 调整价覆盖不完整")
    raw["adjusted"] = adjusted
    raw = raw.tail(count).reset_index(drop=True)
    notes = []
    last = raw.iloc[-1]
    if not last.low <= last.open <= last.high and last.low <= last.close <= last.high:
        raw.loc[raw.index[-1], "open"] = _opening(symbol, last)
        notes.append("开盘价已用同日分时核对")
    bad = (raw.open < raw.low) | (raw.open > raw.high) | (raw.close < raw.low) | (raw.close > raw.high)
    if bad.any():
        start = raw[bad].index[-1] + 1
        if len(raw) - start < 650:
            raise ValueError("Yahoo 价格区间异常，合格连续尾段不足 650 根")
        raw = raw.iloc[start:].reset_index(drop=True)
        notes.append(f"仅使用最近连续合格 {len(raw)} 根")
    ratio = raw.pop("adjusted").to_numpy() / raw.close.to_numpy()
    data = _adjust(raw, ratio, "auto_adjust")
    if notes:
        data.attrs["yahoo_note"] = "、".join(notes)
    return data


def yahoo(parsed, count, *, closed_day=None):
    symbol = parsed.yahoo_symbol
    if not symbol:
        raise ValueError("Yahoo 无该证券代码")
    # Standard TLS avoids curl CA path failures with non-ASCII Windows venv paths.
    node = _chart(symbol, "1d", "5y" if count > 450 else "2y")
    if closed_day is not None:
        stamp = node["meta"].get("regularMarketTime")
        if not isinstance(stamp, (int, float)):
            raise ValueError("Yahoo 缺少最后交易时间")
        as_of = datetime.fromtimestamp(stamp, CST)
        if as_of.date() != closed_day or as_of.time() < time(15):
            raise ValueError(f"Yahoo 仅更新至 {as_of:%Y-%m-%d %H:%M}，等待收盘")
    return yahoo_series(node, symbol, count)
