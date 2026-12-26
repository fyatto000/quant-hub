from __future__ import annotations

import math
import re
import socket
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Any

import httpx
import pandas as pd
from pytdx.config.hosts import hq_hosts
from pytdx.hq import TdxHq_API

from .trading_calendar import is_session, latest_session
from .bar_quality import validate as validate_bars
from .config import DATA_DIR, DB_PATH, OHLCV_CACHE_DIR
from .data_providers import OHLCVProvider, provider_registry

CST = timezone(timedelta(hours=8))
_NAME_CACHE: dict[str, str] = {}
_TDX_LOCK = threading.Lock()
_LAST_TDX_HOST: tuple[str, int] | None = None
_COOLDOWN_UNTIL: dict[str, float] = {}
_YAHOO_GLOBAL_COOLDOWN_UNTIL: float = 0.0
_OHLCV_CACHE: dict[tuple[str, int], tuple[float, Any, str, pd.DataFrame, str]] = {}
_LAST_DATA_SOURCE: dict[str, str] = {}
_OHLCV_CACHE_TTL = 1800.0

KNOWN_CANONICAL_NAMES: dict[str, str] = {
    "XSHG:000001": "上证指数",
    "XSHE:000001": "平安银行",
    "XSHG:000016": "上证50",
    "XSHG:000300": "沪深300",
    "XSHG:000688": "科创50",
    "XSHG:000852": "中证1000",
    "XSHG:000905": "中证500",
    "XSHE:399006": "创业板指",
}

KNOWN_SYMBOL_NAMES: dict[str, str] = {
    "000001": "平安银行",
    "000016": "上证50",
    "000300": "沪深300",
    "000688": "科创50",
    "000852": "中证1000",
    "000905": "中证500",
    "399006": "创业板指",
    "600519": "贵州茅台",
    "300750": "宁德时代",
    "300502": "新易盛",
    "002371": "北方华创",
    "688041": "海光信息",
    "002475": "立讯精密",
    "510300": "沪深300ETF",
    "510500": "中证500ETF",
    "159915": "创业板ETF易方达",
    "588000": "科创50ETF华夏",
    "588080": "科创板50ETF",
    "588170": "科创半导体ETF华夏",
    "588200": "科创芯片ETF",
    "588220": "科创100ETF",
    "512100": "中证1000ETF",
    "510050": "上证50ETF",
    "510880": "红利ETF",
    "512880": "证券ETF",
    "512480": "半导体ETF",
    "159558": "半导体设备ETF易方达",
    "159995": "芯片ETF",
    "512760": "芯片ETF",
    "515880": "通信ETF",
    "159819": "人工智能ETF",
    "159050": "机器人ETF广发",
    "515030": "新能源车ETF",
    "159928": "消费ETF",
    "513050": "中概互联ETF",
    "512800": "银行ETF",
    "688981": "中芯国际",
    "688256": "寒武纪",
}

GLOBAL_TICKERS: list[tuple[str, str, str]] = [
    ("^GSPC", "标普500", "美股"),
    ("^IXIC", "纳斯达克", "美股"),
    ("^DJI", "道琼斯", "美股"),
    ("^HSI", "恒生指数", "港股"),
    ("3033.HK", "恒生科技ETF", "港股"),
    ("CNY=X", "美元/离岸人民币", "汇率"),
    ("GC=F", "COMEX黄金", "商品"),
    ("CL=F", "WTI原油", "商品"),
    ("^TNX", "美债10Y收益率(%)", "利率"),
]

_EM_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
    "Referer": "https://quote.eastmoney.com/",
}

SH_INDEX_CODES = {"000016", "000300", "000688", "000852", "000905"}

ETF_INDEX_MAP: dict[str, tuple[str, str, str]] = {
    "159915": ("XSHE:399006", "399006.SZ", "创业板指"),
    "588000": ("XSHG:000688", "000688.SS", "科创50"),
    "510300": ("XSHG:000300", "000300.SS", "沪深300"),
    "510500": ("XSHG:000905", "000905.SS", "中证500"),
    "510050": ("XSHG:000016", "000016.SS", "上证50"),
    "512100": ("XSHG:000852", "000852.SS", "中证1000"),
}

_INDEX_CACHE: dict[str, tuple[float, float, str]] = {}


@dataclass(frozen=True)
class ParsedSymbol:
    code: str
    venue: str
    canonical_key: str
    yahoo_symbol: str | None
    is_etf: bool
    is_index: bool


def _infer_venue(code: str) -> str:
    if code in SH_INDEX_CODES:
        return "XSHG"
    if re.match(r"^(60|68|50|51|52|56|58)", code):
        return "XSHG"
    if re.match(r"^(00|30|15|16|18|399)", code):
        return "XSHE"
    if re.match(r"^(8|43|920)", code):
        return "BJSE"
    raise ValueError(f"Unsupported A-share/ETF code: {code}")


def parse_symbol(raw: str) -> ParsedSymbol:
    text = raw.strip().upper()
    if text.startswith("SECURITY:"):
        text = text[len("SECURITY:") :]

    venue: str | None = None
    code: str | None = None

    m_colon = re.match(r"^([A-Z0-9]{2,6}):(\d{6})$", text)
    m_dot = re.match(r"^(\d{6})\.(SH|SS|SZ|BJ)$", text)
    m_prefix = re.match(r"^(SH|SZ|BJ)(\d{6})$", text)
    m_bare = re.match(r"^(\d{6})$", text)

    def map_venue(v: str) -> str:
        if v in ("XSHG", "SH", "SS", "SSE"):
            return "XSHG"
        if v in ("XSHE", "SZ", "SZSE"):
            return "XSHE"
        if v in ("BJSE", "XBEJ", "BJ", "BSE"):
            return "BJSE"
        raise ValueError(f"Unsupported exchange prefix: {v}")

    if m_colon:
        venue = map_venue(m_colon.group(1))
        code = m_colon.group(2)
    elif m_dot:
        venue = map_venue(m_dot.group(2))
        code = m_dot.group(1)
    elif m_prefix:
        venue = map_venue(m_prefix.group(1))
        code = m_prefix.group(2)
    elif m_bare:
        code = m_bare.group(1)
        venue = _infer_venue(code)
    else:
        raise ValueError(f"Unsupported symbol format: {raw}")

    is_etf = bool(re.match(r"^(50|51|52|56|58|15|16|18)", code))
    is_index = (venue == "XSHG" and code.startswith("000")) or (
        venue == "XSHE" and code.startswith("399")
    )
    yahoo_symbol = f"{code}.SS" if venue == "XSHG" else f"{code}.SZ" if venue == "XSHE" else None
    return ParsedSymbol(
        code=code,
        venue=venue,
        canonical_key=f"{venue}:{code}",
        yahoo_symbol=yahoo_symbol,
        is_etf=is_etf,
        is_index=is_index,
    )


def _is_valid_display_name(val: str | None, code: str) -> bool:
    if not val:
        return False
    s = str(val).strip()
    if not s or s == code or s.upper() in (f"{code}.SS", f"{code}.SZ", f"{code}.BJ"):
        return False
    return not bool(re.fullmatch(r"[\d.\sA-Za-z:-]+", s) and code in s)


def _fetch_tencent_name(parsed: ParsedSymbol) -> str | None:
    if parsed.venue not in ("XSHG", "XSHE", "BJSE"):
        return None
    prefix = "sh" if parsed.venue == "XSHG" else ("sz" if parsed.venue == "XSHE" else "bj")
    try:
        with httpx.Client(
            trust_env=False,
            timeout=2.5,
            headers={**_EM_HEADERS, "Referer": "https://gu.qq.com/"},
        ) as client:
            resp = client.get(f"https://qt.gtimg.cn/q={prefix}{parsed.code}")
        if resp.status_code != 200:
            return None
        text = resp.content.decode("gbk", errors="ignore")
        m = re.search(r'"([^"]+)"', text)
        if not m:
            return None
        parts = m.group(1).split("~")
        if len(parts) > 1:
            candidate = parts[1].strip()
            if _is_valid_display_name(candidate, parsed.code):
                return candidate
    except Exception:
        pass
    return None


def resolve_chinese_name(parsed: ParsedSymbol, fallback_name: str | None = None) -> str:
    if parsed.canonical_key in KNOWN_CANONICAL_NAMES:
        name = KNOWN_CANONICAL_NAMES[parsed.canonical_key]
        _NAME_CACHE[parsed.canonical_key] = name
        return name
    if parsed.canonical_key in _NAME_CACHE:
        return _NAME_CACHE[parsed.canonical_key]
    if provider_registry.available_ohlcv("akshare_em"):
        try:
            with httpx.Client(trust_env=False, timeout=4.0, headers=_EM_HEADERS) as client:
                resp = client.get(
                    "https://searchapi.eastmoney.com/api/suggest/get",
                    params={
                        "input": parsed.code,
                        "type": "14",
                        "token": "D43BF722C8E33BDC906FB84D85E326E8",
                        "count": "6",
                    },
                )
            if resp.status_code == 200:
                rows = resp.json().get("QuotationCodeTable", {}).get("Data") or []
                target_mkt = "1" if parsed.venue == "XSHG" else "0"
                for row in rows:
                    if (
                        str(row.get("Code") or "").strip() == parsed.code
                        and str(row.get("MktNum") or "").strip() == target_mkt
                    ):
                        name = str(row.get("Name") or "").strip()
                        if _is_valid_display_name(name, parsed.code):
                            _NAME_CACHE[parsed.canonical_key] = name
                            return name
        except Exception:
            pass

    tx_name = _fetch_tencent_name(parsed) if provider_registry.available_ohlcv("tencent") else None
    if tx_name:
        _NAME_CACHE[parsed.canonical_key] = tx_name
        return tx_name

    known = KNOWN_CANONICAL_NAMES.get(parsed.canonical_key) or (
        None if parsed.is_index else KNOWN_SYMBOL_NAMES.get(parsed.code)
    )
    valid_fallback = fallback_name.strip() if _is_valid_display_name(fallback_name, parsed.code) else None
    resolved = known or valid_fallback or parsed.code
    if resolved != parsed.code:
        _NAME_CACHE[parsed.canonical_key] = resolved
    return resolved


def _clean_ohlcv_df(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["date"] = pd.to_datetime(df["date"]).dt.tz_localize(None).dt.normalize()
    for col in ("open", "high", "low", "close", "volume", "amount"):
        if col not in df.columns:
            df[col] = 0.0
        df[col] = pd.to_numeric(df[col], errors="coerce")

    df = df.dropna(subset=["date", "close"])
    df = df[df["close"] > 0]
    df = df.sort_values("date").drop_duplicates(subset=["date"], keep="last").reset_index(drop=True)

    for col in ("open", "high", "low"):
        bad = df[col].isna() | (df[col] <= 0)
        df.loc[bad, col] = df.loc[bad, "close"]

    hi_raw = df[["high", "low"]].max(axis=1)
    lo_raw = df[["high", "low"]].min(axis=1)
    close_in_range = (df["close"] >= lo_raw) & (df["close"] <= hi_raw)
    bad_open = close_in_range & ((df["open"] > hi_raw * 1.015) | (df["open"] < lo_raw * 0.985))
    if bool(bad_open.any()):
        df.loc[bad_open, "open"] = df.loc[bad_open, "open"].clip(
            lower=lo_raw[bad_open], upper=hi_raw[bad_open]
        )

    df["high"] = pd.concat([hi_raw, df["open"], df["close"]], axis=1).max(axis=1)
    df["low"] = pd.concat([lo_raw, df["open"], df["close"]], axis=1).min(axis=1)

    df["volume"] = df["volume"].fillna(0.0).clip(lower=0.0)
    bad_amt = df["amount"].isna() | (df["amount"] <= 0)
    df.loc[bad_amt, "amount"] = df.loc[bad_amt, "close"] * df.loc[bad_amt, "volume"]
    return df[["date", "open", "high", "low", "close", "volume", "amount"]]


def _fetch_yfinance_ohlcv(parsed: ParsedSymbol, lookback_days: int) -> tuple[str | None, pd.DataFrame]:
    if not parsed.yahoo_symbol:
        return None, pd.DataFrame()
    period = "5y" if lookback_days > 490 else ("2y" if lookback_days > 250 else "1y")
    import yfinance as yf
    ticker = yf.Ticker(parsed.yahoo_symbol)
    hist = ticker.history(period=period, interval="1d", auto_adjust=True)
    if hist is None or hist.empty:
        time.sleep(0.35)
        retry_period = "1y" if period != "1y" else period
        hist = ticker.history(period=retry_period, interval="1d", auto_adjust=True)
    df = pd.DataFrame()
    if hist is not None and not hist.empty:
        hist = hist.reset_index()
        date_col = "Date" if "Date" in hist.columns else hist.columns[0]
        raw_df = pd.DataFrame(
            {
                "date": hist[date_col],
                "open": hist["Open"],
                "high": hist["High"],
                "low": hist["Low"],
                "close": hist["Close"],
                "volume": hist["Volume"],
            }
        )
        raw_df["amount"] = raw_df["close"] * raw_df["volume"]
        df = _clean_ohlcv_df(raw_df)

    # Yahoo 1d bars often drop the prior trading day (e.g. gap day) or emit corrupted intraday Open while 60m bars are clean.
    expected_dt = _expected_latest_trade_date()
    now_cst = datetime.now(CST)
    today_dt = pd.Timestamp(now_cst.date())
    max_dt = pd.Timestamp(df["date"].max()).normalize() if not df.empty else None
    existing_dates = set(pd.to_datetime(df["date"]).dt.normalize()) if not df.empty else set()

    has_recent_gap = False
    if not df.empty and is_session(now_cst.date()):
        recent_bdays = [d for d in pd.date_range(end=max(expected_dt, max_dt or expected_dt), periods=24)
                        if is_session(d.date())][-5:]
        present_recent = [d for d in recent_bdays if d in existing_dates]
        if len(present_recent) >= 1 and present_recent[-1] > present_recent[0]:
            span_days = [d for d in recent_bdays if present_recent[0] <= d <= present_recent[-1]]
            has_recent_gap = any(d not in existing_dates for d in span_days)

    intraday_active = (
        max_dt is not None
        and max_dt == today_dt
        and is_session(now_cst.date())
        and ((now_cst.hour > 9 or (now_cst.hour == 9 and now_cst.minute >= 25)))
    )

    degenerate_open = False
    if not df.empty:
        r_last = df.iloc[-1]
        lo_o, lo_h, lo_l, lo_c = float(r_last["open"]), float(r_last["high"]), float(r_last["low"]), float(r_last["close"])
        degenerate_open = (
            (abs(lo_o - lo_c) <= 1e-6 and lo_h > lo_l * 1.002)
            or lo_o < lo_l * 0.985
            or lo_o > lo_h * 1.015
        )

    name = None
    last_price: float | None = None
    need_fast_info = (
        (parsed.is_index and intraday_active)
        or degenerate_open
        or (parsed.canonical_key not in KNOWN_CANONICAL_NAMES and parsed.code not in KNOWN_SYMBOL_NAMES)
    )
    if need_fast_info:
        try:
            info = ticker.fast_info
            if info and hasattr(info, "get"):
                name = info.get("shortName")
                raw_lp = info.get("lastPrice")
                if raw_lp is not None and math.isfinite(float(raw_lp)) and float(raw_lp) > 0:
                    last_price = float(raw_lp)
        except Exception:
            pass

    if df.empty:
        return None, df

    need_60m = (
        max_dt is None
        or max_dt < expected_dt
        or has_recent_gap
        or (parsed.is_index and intraday_active)
        or degenerate_open
    )
    agg_vol_by_date: dict[pd.Timestamp, float] = {}
    if need_60m:
        try:
            intraday = ticker.history(period="5d", interval="60m", auto_adjust=True)
            if intraday is not None and not intraday.empty:
                idx = pd.to_datetime(intraday.index)
                if idx.tz is not None:
                    idx = idx.tz_convert("Asia/Shanghai").tz_localize(None)
                intra_df = pd.DataFrame(
                    {
                        "date": idx.normalize(),
                        "open": pd.to_numeric(intraday["Open"], errors="coerce"),
                        "high": pd.to_numeric(intraday["High"], errors="coerce"),
                        "low": pd.to_numeric(intraday["Low"], errors="coerce"),
                        "close": pd.to_numeric(intraday["Close"], errors="coerce"),
                        "volume": pd.to_numeric(intraday["Volume"], errors="coerce").fillna(0.0),
                    }
                ).dropna(subset=["close"])
                intra_df = intra_df[intra_df["close"] > 0]
                if not intra_df.empty:
                    agg = (
                        intra_df.groupby("date", as_index=False)
                        .agg(
                            open=("open", "first"),
                            high=("high", "max"),
                            low=("low", "min"),
                            close=("close", "last"),
                            volume=("volume", "sum"),
                        )
                    )
                    agg["amount"] = agg["close"] * agg["volume"]

                    # Normalize volume scale mismatch between Yahoo 1d (often 10k-share/lot units on indices) and 60m (shares)
                    if not df.empty:
                        pos_1d = df.tail(30)
                        pos_1d_vol = pos_1d.loc[pos_1d["volume"] > 0, "volume"]
                        pos_60m_vol = agg.loc[agg["volume"] > 0, "volume"]
                        if not pos_1d_vol.empty and not pos_60m_vol.empty:
                            med_1d = float(pos_1d_vol.median())
                            med_60m = float(pos_60m_vol.median())
                            if med_1d > 0 and med_60m > 0:
                                ratio = med_60m / med_1d
                                if ratio >= 20.0:
                                    if parsed.is_index:
                                        df["volume"] = df["volume"].astype(float)
                                        small_mask = (df["volume"] > 0) & (df["volume"] < (med_60m / 20.0))
                                        df.loc[small_mask, "volume"] = df.loc[small_mask, "volume"] * ratio
                                        df.loc[small_mask, "amount"] = (
                                            df.loc[small_mask, "close"] * df.loc[small_mask, "volume"]
                                        )
                                    else:
                                        agg["volume"] = agg["volume"] / ratio
                                        agg["amount"] = agg["close"] * agg["volume"]
                                elif ratio <= 0.05:
                                    agg["volume"] = agg["volume"] / ratio
                                    agg["amount"] = agg["close"] * agg["volume"]

                    for _, ar in agg.iterrows():
                        av = float(ar["volume"] or 0.0)
                        if av > 0:
                            agg_vol_by_date[pd.Timestamp(ar["date"]).normalize()] = av

                    # 1) Patch ALL missing dates (not only dates > max_dt) to fix gap days like 12-01
                    missing_rows = agg[~agg["date"].isin(existing_dates)] if existing_dates else agg
                    if not missing_rows.empty:
                        df = pd.concat([df, missing_rows], ignore_index=True)

                    # 2) Repair latest/today's bar if Yahoo 1d Open is out-of-range, Open==Close flat, or trading is active
                    repair_dt = max_dt if max_dt is not None else today_dt
                    if not df.empty and repair_dt in set(agg["date"]):
                        agg_target = agg[agg["date"] == repair_dt].iloc[-1]
                        t_mask = pd.to_datetime(df["date"]).dt.normalize() == repair_dt
                        if bool(t_mask.any()):
                            row_open = float(df.loc[t_mask, "open"].iloc[-1])
                            row_close = float(df.loc[t_mask, "close"].iloc[-1])
                            row_high = float(df.loc[t_mask, "high"].iloc[-1])
                            row_low = float(df.loc[t_mask, "low"].iloc[-1])
                            row_vol = float(df.loc[t_mask, "volume"].iloc[-1])
                            corrupted_open = (
                                row_open < row_low * 0.985
                                or row_open > row_high * 1.015
                                or (abs(row_open - row_close) <= 1e-6 and row_high > row_low * 1.002)
                            )
                            in_session = (
                                (now_cst.hour == 9 and now_cst.minute >= 25)
                                or (10 <= now_cst.hour < 15)
                                or (now_cst.hour == 15 and now_cst.minute <= 10)
                            )
                            if corrupted_open or (repair_dt == today_dt and in_session):
                                new_close = float(agg_target["close"])
                                new_high = max(float(agg_target["high"]), new_close)
                                new_low = min(float(agg_target["low"]), new_close)
                                if last_price is not None and repair_dt == today_dt and in_session:
                                    new_close = last_price
                                    new_high = max(new_high, last_price)
                                    new_low = min(new_low, last_price)
                                agg_vol = float(agg_target["volume"])
                                new_vol = max(row_vol, agg_vol) if agg_vol > 0 else row_vol
                                df.loc[t_mask, "open"] = float(agg_target["open"])
                                df.loc[t_mask, "high"] = new_high
                                df.loc[t_mask, "low"] = new_low
                                df.loc[t_mask, "close"] = new_close
                                df.loc[t_mask, "volume"] = new_vol
                                df.loc[t_mask, "amount"] = new_close * new_vol

                    df = _clean_ohlcv_df(df)
        except Exception:
            pass

    if df.empty:
        return None, df

    if parsed.is_index:
        # Guard against Yahoo 1d latest-bar raw-share spikes (~5x-10x scaled historical index bars).
        if len(df) >= 12:
            hist_pos = df["volume"].iloc[:-3]
            hist_pos = hist_pos[hist_pos > 0]
            if not hist_pos.empty:
                med_vol = float(hist_pos.median())
                if med_vol > 0:
                    df["volume"] = df["volume"].astype(float)
                    for idx_i in range(max(0, len(df) - 3), len(df)):
                        v_cur = float(df.at[idx_i, "volume"] or 0.0)
                        if v_cur > med_vol * 3.5:
                            dt_i = pd.Timestamp(df.at[idx_i, "date"]).normalize()
                            v_agg = agg_vol_by_date.get(dt_i, 0.0)
                            if (0.15 * med_vol) <= v_agg <= (3.0 * med_vol):
                                df.at[idx_i, "volume"] = v_agg
                            elif (0.25 * med_vol) <= (v_cur / 10.0) <= (2.8 * med_vol):
                                df.at[idx_i, "volume"] = v_cur / 10.0
                            else:
                                df.at[idx_i, "volume"] = med_vol
        # Yahoo index feed provides no market-wide RMB turnover; avoid fabricating point*volume trillions.
        df["amount"] = 0.0

    return name, df


def _fetch_akshare_ohlcv(parsed: ParsedSymbol) -> pd.DataFrame:
    # 1. Direct EastMoney HTTP kline bypassing system proxy (faster & avoids AkShare proxy SSL issues)
    if parsed.venue in ("XSHG", "XSHE"):
        secid = f"{'1' if parsed.venue == 'XSHG' else '0'}.{parsed.code}"
        fqt = "0" if parsed.is_index else "1"
        try:
            with httpx.Client(trust_env=False, timeout=4.5, headers=_EM_HEADERS) as client:
                resp = client.get(
                    "https://push2his.eastmoney.com/api/qt/stock/kline/get",
                    params={
                        "secid": secid,
                        "fields1": "f1,f2,f3,f4,f5,f6",
                        "fields2": "f51,f52,f53,f54,f55,f56,f57",
                        "klt": "101",
                        "fqt": fqt,
                        "lmt": "500",
                        "end": "20500101",
                    },
                )
                resp.raise_for_status()
                klines = ((resp.json() or {}).get("data") or {}).get("klines") or []
            rows_em = []
            for line in klines:
                parts = str(line).split(",")
                if len(parts) >= 7:
                    rows_em.append(
                        {
                            "date": parts[0],
                            "open": parts[1],
                            "close": parts[2],
                            "high": parts[3],
                            "low": parts[4],
                            "volume": parts[5],
                            "amount": parts[6],
                        }
                    )
            if rows_em:
                em_df = pd.DataFrame(rows_em)
                for col in ("open", "close", "high", "low", "volume", "amount"):
                    em_df[col] = pd.to_numeric(em_df[col], errors="coerce")
                valid = (em_df["volume"] > 0) & (em_df["amount"] > 0) & (em_df["close"] > 0)
                if not parsed.is_index and bool(valid.any()):
                    med_ratio = float(
                        (em_df.loc[valid, "amount"] / (em_df.loc[valid, "close"] * em_df.loc[valid, "volume"])).median()
                    )
                    if 50.0 <= med_ratio <= 200.0:
                        em_df["volume"] = em_df["volume"] * 100.0
                return _clean_ohlcv_df(em_df)
        except Exception:
            pass

    # 2. AkShare fallback
    import akshare as ak
    if parsed.is_etf:
        raw = ak.fund_etf_hist_em(symbol=parsed.code, period="daily", adjust="qfq")
    elif parsed.is_index:
        prefix = "sh" if parsed.venue == "XSHG" else "sz"
        raw = ak.index_zh_daily_em(symbol=f"{prefix}{parsed.code}")
    else:
        raw = ak.stock_zh_a_hist_em(symbol=parsed.code, period="daily", adjust="qfq")
    if raw is None or raw.empty:
        return pd.DataFrame()
    rename_map = {
        "日期": "date",
        "开盘": "open",
        "收盘": "close",
        "最高": "high",
        "最低": "low",
        "成交量": "volume",
        "成交额": "amount",
    }
    raw = raw.rename(columns=rename_map)
    return _clean_ohlcv_df(raw)


def _in_cooldown(key: str) -> bool:
    return time.time() < _COOLDOWN_UNTIL.get(key, 0.0)


def _trip_cooldown(key: str, seconds: float = 45.0) -> None:
    _COOLDOWN_UNTIL[key] = time.time() + seconds


def _apply_tdx_qfq(df: pd.DataFrame, xdxr_list: list[dict[str, Any]]) -> pd.DataFrame:
    if df.empty or not xdxr_list:
        return df
    out = df.copy()
    dates = pd.to_datetime(out["date"]).dt.tz_localize(None).dt.normalize()
    # Cash distributions and share changes are affine operations. Apply in
    # ex-date order, never apply a future announcement to an earlier series.
    events = {}
    for ev in xdxr_list:
        if ev.get("category") != 1:
            continue
        try:
            ex_dt = pd.Timestamp(year=int(ev["year"]), month=int(ev["month"]), day=int(ev["day"]))
        except Exception:
            continue
        if ex_dt > dates.max() or ex_dt <= dates.min():
            continue
        fenhong = float(ev.get("fenhong") or 0.0)
        peigu = float(ev.get("peigu") or 0.0)
        peigujia = float(ev.get("peigujia") or 0.0)
        songzhuangu = float(ev.get("songzhuangu") or 0.0)
        terms = (fenhong, peigu, peigujia, songzhuangu)
        if not all(math.isfinite(x) and x >= 0 for x in terms):
            raise ValueError("分红送配参数无效")
        if ex_dt in events and events[ex_dt] != terms:
            raise ValueError("同一除权日有冲突的分红送配记录")
        events[ex_dt] = terms
    out = out.astype({c: float for c in ("open", "high", "low", "close")})
    for ex_dt, (fenhong, peigu, peigujia, songzhuangu) in sorted(events.items()):
        denom = 10.0 + songzhuangu + peigu
        if denom <= 0:
            continue
        mask = dates < ex_dt
        if not bool(mask.any()):
            continue
        for col in ("open", "high", "low", "close"):
            out.loc[mask, col] = (out.loc[mask, col] * 10.0 - fenhong + peigu * peigujia) / denom
    if (out[["open", "high", "low", "close"]] <= 0).any().any():
        raise ValueError("前复权产生非正价格")
    return out


def _tdx_candidate_hosts() -> list[tuple[str, int]]:
    preferred: list[tuple[str, int]] = [
        ("115.238.56.198", 7709),
        ("218.75.126.9", 7709),
        ("124.160.88.183", 7709),
        ("119.147.212.81", 7709),
        ("114.80.63.12", 7709),
        ("180.153.18.170", 7709),
        *[(ip, int(port)) for _name, ip, port in hq_hosts[:20]],
    ]
    deduped = list(dict.fromkeys(preferred))
    if _LAST_TDX_HOST and _LAST_TDX_HOST in deduped:
        deduped.remove(_LAST_TDX_HOST)
        deduped.insert(0, _LAST_TDX_HOST)
    return deduped


def _probe_fast_tdx_host(candidates: list[tuple[str, int]], max_probe: int = 16) -> list[tuple[str, int]]:
    """Concurrently TCP-probe candidate TDX servers and return reachable ones fastest-first."""
    subset = candidates[:max_probe]
    if not subset:
        return []

    def _try_tcp(hp: tuple[str, int]) -> tuple[float, tuple[str, int]] | None:
        t0 = time.perf_counter()
        try:
            with socket.create_connection(hp, timeout=1.0):
                return (time.perf_counter() - t0, hp)
        except Exception:
            return None

    hits: list[tuple[float, tuple[str, int]]] = []
    with ThreadPoolExecutor(max_workers=min(10, len(subset))) as pool:
        for res in pool.map(_try_tcp, subset):
            if res is not None:
                hits.append(res)
    hits.sort(key=lambda x: x[0])
    return [hp for _, hp in hits]


def _fetch_tdx_ohlcv(parsed: ParsedSymbol, lookback_days: int, *, strict: bool = False) -> pd.DataFrame:
    if parsed.venue not in ("XSHG", "XSHE"):
        return pd.DataFrame()
    market = 1 if parsed.venue == "XSHG" else 0
    count = max(60, min(int(lookback_days), 800))

    with _TDX_LOCK:
        global _LAST_TDX_HOST
        if provider_registry.is_in_cooldown("ohlcv", "tdx"):
            return pd.DataFrame()
        rows: list[dict[str, Any]] | None = None
        xdxr_known = False
        xdxr: list[dict[str, Any]] = []
        candidates = _tdx_candidate_hosts()
        reachable = _probe_fast_tdx_host(candidates)
        ordered_hosts: list[tuple[str, int]] = []
        if _LAST_TDX_HOST:
            ordered_hosts.append(_LAST_TDX_HOST)
        for hp in reachable[:3]:
            if hp not in ordered_hosts:
                ordered_hosts.append(hp)
        if not ordered_hosts:
            ordered_hosts = candidates[:4]

        for ip, port in ordered_hosts:
            api = TdxHq_API()
            try:
                if api.connect(ip, port, time_out=1.5):
                    bars = (
                        api.get_index_bars(9, market, parsed.code, 0, count)
                        if parsed.is_index
                        else api.get_security_bars(9, market, parsed.code, 0, count)
                    )
                    if bars:
                        rows = list(bars)
                        if not parsed.is_index:
                            try:
                                actions = api.get_xdxr_info(market, parsed.code)
                                xdxr_known = actions is not None
                                xdxr = list(actions or [])
                            except Exception:
                                xdxr_known = False
                                xdxr = []
                        _LAST_TDX_HOST = (ip, port)
                        api.disconnect()
                        break
            except Exception:
                pass
            finally:
                try:
                    api.disconnect()
                except Exception:
                    pass

        if not rows:
            _trip_cooldown("tdx", 180.0)
            provider_registry.trip_cooldown("ohlcv", "tdx", 180.0)
            raise RuntimeError("TDX 行情节点不可达，已进入 180s 冷却")

    raw = pd.DataFrame(rows)
    if raw.empty or "datetime" not in raw.columns:
        return pd.DataFrame()
    raw = raw.rename(columns={"datetime": "date", "vol": "volume"})
    raw["date"] = pd.to_datetime(raw["date"]).dt.tz_localize(None).dt.normalize()
    for col in ("open", "high", "low", "close", "volume", "amount"):
        if col in raw.columns:
            raw[col] = pd.to_numeric(raw[col], errors="coerce")

    # TDX daily bar `vol` may be reported in hands (100 shares); normalize via notional sanity ratio.
    if "amount" in raw.columns and "volume" in raw.columns and "close" in raw.columns:
        valid = (raw["volume"] > 0) & (raw["amount"] > 0) & (raw["close"] > 0)
        if bool(valid.any()):
            med_ratio = float((raw.loc[valid, "amount"] / (raw.loc[valid, "close"] * raw.loc[valid, "volume"])).median())
            if 50.0 <= med_ratio <= 200.0:
                raw["volume"] = raw["volume"] * 100.0

    if strict:
        validate_bars(raw)
        if not xdxr_known or any(ev.get("category") == 1 and
                                 not all(ev.get(k) for k in ("year", "month", "day")) for ev in xdxr):
            raise ValueError("通达信除权资料不完整")
    if not parsed.is_index and xdxr:
        raw = _apply_tdx_qfq(raw, xdxr)
    out = _clean_ohlcv_df(raw)
    if not parsed.is_index:
        out.attrs["price_basis"] = "qfq" if xdxr_known else "raw"
    return out


def _fetch_tencent_ohlcv(parsed: ParsedSymbol, lookback_days: int, *, require_qfq: bool = False) -> pd.DataFrame:
    if parsed.venue not in ("XSHG", "XSHE"):
        return pd.DataFrame()
    prefix = "sh" if parsed.venue == "XSHG" else "sz"
    tx_sym = f"{prefix}{parsed.code}"
    count = max(60, min(int(lookback_days), 800))
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={tx_sym},day,,,{count},qfq"
    try:
        resp = httpx.get(
            url,
            headers={**_EM_HEADERS, "Referer": "https://gu.qq.com/"},
            timeout=3.5,
            trust_env=False,
        )
        resp.raise_for_status()
        payload = resp.json()
        node = (payload.get("data") or {}).get(tx_sym) or {}
        rows = node.get("qfqday") or ([] if require_qfq else node.get("day") or [])
    except Exception as exc:
        _trip_cooldown("tencent", 180.0)
        raise RuntimeError(f"腾讯财经接口不可用: {exc}") from exc

    if not rows:
        return pd.DataFrame()
    # Tencent fqkline already reports STAR equity volume in shares.
    star = parsed.venue == "XSHG" and parsed.code.startswith(("688", "689"))
    vol_mul = 1.0 if star or parsed.is_index or parsed.is_etf else 100.0
    records = []
    for row in rows:
        if len(row) < 6:
            continue
        raw_vol = pd.to_numeric(row[5], errors="coerce")
        vol_val = float(raw_vol) * vol_mul if pd.notna(raw_vol) else 0.0
        records.append(
            {
                "date": row[0],
                "open": row[1],
                "close": row[2],
                "high": row[3],
                "low": row[4],
                "volume": vol_val,
            }
        )
    if not records:
        return pd.DataFrame()
    raw = pd.DataFrame(records)
    if require_qfq:
        validate_bars(raw)
    out = _clean_ohlcv_df(raw)
    out.attrs["price_basis"] = "qfq" if node.get("qfqday") else "raw"
    if parsed.is_index and not out.empty:
        # Tencent index daily kline volume is in hands/shares and has no market RMB turnover; avoid close*vol trillions.
        out["amount"] = 0.0
    return out


def _fetch_sina_ohlcv(parsed: ParsedSymbol, lookback_days: int) -> pd.DataFrame:
    if parsed.venue not in ("XSHG", "XSHE"):
        return pd.DataFrame()
    prefix = "sh" if parsed.venue == "XSHG" else "sz"
    sina_sym = f"{prefix}{parsed.code}"
    datalen = max(60, min(int(lookback_days), 500))
    url = "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData"
    try:
        resp = httpx.get(
            url,
            params={"symbol": sina_sym, "scale": "240", "ma": "no", "datalen": str(datalen)},
            headers={"User-Agent": _EM_HEADERS["User-Agent"], "Referer": "https://finance.sina.com.cn/"},
            timeout=4.0,
            trust_env=False,
        )
        resp.raise_for_status()
        rows = resp.json()
    except Exception as exc:
        raise RuntimeError(f"新浪财经直连接口不可用: {exc}") from exc

    if not isinstance(rows, list) or not rows:
        return pd.DataFrame()
    records = []
    for r in rows:
        if not isinstance(r, dict) or not r.get("day"):
            continue
        records.append(
            {
                "date": r.get("day"),
                "open": r.get("open"),
                "high": r.get("high"),
                "low": r.get("low"),
                "close": r.get("close"),
                "volume": r.get("volume", 0.0),
            }
        )
    if not records:
        return pd.DataFrame()
    out = _clean_ohlcv_df(pd.DataFrame(records))
    if parsed.is_index and not out.empty:
        out["amount"] = 0.0
    return out


def _expected_latest_trade_date() -> pd.Timestamp:
    return pd.Timestamp(latest_session(datetime.now(CST)))


def _fetch_live_intraday_bar(parsed: ParsedSymbol) -> dict[str, Any] | None:
    """Fetch today's real-time bar from fast domestic quote APIs (Tencent -> Sina)."""
    if parsed.venue not in ("XSHG", "XSHE"):
        return None
    prefix = "sh" if parsed.venue == "XSHG" else "sz"
    q_sym = f"{prefix}{parsed.code}"
    today_str = datetime.now(CST).strftime("%Y-%m-%d")

    if provider_registry.available_ohlcv("tencent"):
        # 1. Tencent real-time quote
        try:
            resp = httpx.get(
                f"https://qt.gtimg.cn/q={q_sym}",
                headers={**_EM_HEADERS, "Referer": "https://gu.qq.com/"},
                timeout=2.5,
                trust_env=False,
            )
            if resp.status_code == 200:
                text = resp.content.decode("gbk", errors="ignore")
                m = re.search(r'"([^"]+)"', text)
                if m:
                    parts = m.group(1).split("~")
                    if len(parts) > 37:
                        dt_raw = str(parts[30] or "")[:8]
                        bar_dt = (
                            f"{dt_raw[:4]}-{dt_raw[4:6]}-{dt_raw[6:8]}"
                            if len(dt_raw) == 8 and dt_raw.isdigit()
                            else ""
                        )
                        close_px = float(parts[3] or 0.0)
                        if bar_dt == today_str and close_px > 0:
                            open_px = float(parts[5] or 0.0) or close_px
                            high_px = float(parts[33] or 0.0) or max(open_px, close_px)
                            low_px = float(parts[34] or 0.0) or min(open_px, close_px)
                            vol_raw = float(parts[6] or 0.0)
                            vol_val = vol_raw * (100.0 if (not parsed.is_index and not parsed.is_etf) else 1.0)
                            amt_val = 0.0 if parsed.is_index else float(parts[37] or 0.0) * 1e4
                            return {
                                "date": bar_dt,
                                "open": open_px,
                                "high": max(high_px, open_px, close_px),
                                "low": min(low_px, open_px, close_px),
                                "close": close_px,
                                "volume": max(0.0, vol_val),
                                "amount": max(0.0, amt_val),
                            }
        except Exception:
            pass

    if not provider_registry.available_ohlcv("sina"):
        return None
    # 2. Sina real-time quote fallback
    try:
        resp2 = httpx.get(
            f"https://hq.sinajs.cn/list={q_sym}",
            headers={"User-Agent": _EM_HEADERS["User-Agent"], "Referer": "https://finance.sina.com.cn/"},
            timeout=2.5,
            trust_env=False,
        )
        if resp2.status_code == 200 and '="' in resp2.text:
            m2 = re.search(r'="([^"]*)"', resp2.text)
            if m2:
                cols = m2.group(1).split(",")
                if len(cols) >= 31:
                    bar_dt = str(cols[30] or "")[:10]
                    close_px = float(cols[3] or 0.0)
                    if bar_dt == today_str and close_px > 0:
                        open_px = float(cols[1] or 0.0) or close_px
                        high_px = float(cols[4] or 0.0) or max(open_px, close_px)
                        low_px = float(cols[5] or 0.0) or min(open_px, close_px)
                        vol_val = float(cols[8] or 0.0)
                        amt_val = 0.0 if parsed.is_index else float(cols[9] or 0.0)
                        return {
                            "date": bar_dt,
                            "open": open_px,
                            "high": max(high_px, open_px, close_px),
                            "low": min(low_px, open_px, close_px),
                            "close": close_px,
                            "volume": max(0.0, vol_val),
                            "amount": max(0.0, amt_val),
                        }
    except Exception:
        pass
    return None


def _patch_intraday_bar_if_needed(
    parsed: ParsedSymbol, df: pd.DataFrame, best_src: str
) -> tuple[pd.DataFrame, str]:
    now_cst = datetime.now(CST)
    if not is_session(now_cst.date()):
        return df, best_src
    hhmm = now_cst.strftime("%H:%M")
    if hhmm < "09:30":
        return df, best_src

    today_ts = pd.Timestamp(now_cst.date())
    max_dt = pd.Timestamp(df["date"].max()).normalize() if not df.empty else None
    need_patch = (
        df.empty
        or max_dt is None
        or max_dt < today_ts
        or (
            "09:30" <= hhmm <= "15:10"
            and any(tag in best_src for tag in ("新浪", "本地缓存", "Yahoo"))
        )
    )
    if not need_patch:
        return df, best_src

    live_bar = _fetch_live_intraday_bar(parsed)
    if not live_bar:
        return df, best_src

    patched = pd.concat([df, pd.DataFrame([live_bar])], ignore_index=True)
    cleaned = _clean_ohlcv_df(patched)
    if parsed.is_index and not cleaned.empty:
        cleaned.loc[pd.to_datetime(cleaned["date"]).dt.normalize() == today_ts, "amount"] = 0.0
    src_label = best_src if "实时" in best_src else f"{best_src}+实时盘中"
    return cleaned, src_label


def _active_ohlcv_cache_ttl() -> float:
    now_cst = datetime.now(CST)
    if is_session(now_cst.date()):
        hhmm = now_cst.hour * 60 + now_cst.minute
        if (9 * 60 + 25) <= hhmm <= (15 * 60 + 10):
            return 180.0
    return _OHLCV_CACHE_TTL


def clear_source_caches():
    _OHLCV_CACHE.clear()
    _LAST_DATA_SOURCE.clear()
    _INDEX_CACHE.clear()


def get_last_data_source(canonical_key: str) -> str | None:
    return _LAST_DATA_SOURCE.get(canonical_key)


def _fetch_yfinance_provider(parsed: ParsedSymbol, lookback_days: int) -> tuple[str | None, pd.DataFrame]:
    if not parsed.yahoo_symbol:
        return None, pd.DataFrame()
    if not parsed.is_index:
        from .adjusted_sources import yahoo
        try:
            return None, yahoo(parsed, max(lookback_days, 260))
        except (ValueError, KeyError, TypeError, IndexError, httpx.HTTPError):
            # The legacy Yahoo client handles intraday gaps and incomplete sessions.
            pass
    yf_name, yf_df = _fetch_yfinance_ohlcv(parsed, lookback_days)
    if len(yf_df) < 10 and parsed.is_index:
        return yf_name, pd.DataFrame()
    return yf_name, yf_df


def _register_builtin_ohlcv_providers() -> None:
    provider_registry.register_ohlcv(
        OHLCVProvider(
            id="tdx",
            label="通达信(TDX)",
            priority=5,
            cooldown_seconds=600.0,
            fetcher=lambda parsed, lb: (None, _fetch_tdx_ohlcv(parsed, lb)),
        )
    )
    provider_registry.register_ohlcv(
        OHLCVProvider(
            id="tencent",
            label="腾讯财经(前复权)",
            priority=25,
            cooldown_seconds=20.0,
            fetcher=lambda parsed, lb: (None, _fetch_tencent_ohlcv(parsed, lb)),
        )
    )
    provider_registry.register_ohlcv(
        OHLCVProvider(
            id="akshare_em",
            label="东方财富(AkShare)",
            priority=24,
            cooldown_seconds=20.0,
            fetcher=lambda parsed, _lb: (None, _fetch_akshare_ohlcv(parsed)),
        )
    )
    provider_registry.register_ohlcv(
        OHLCVProvider(
            id="sina",
            label="新浪财经(国内直连)",
            priority=20,
            cooldown_seconds=30.0,
            fetcher=lambda parsed, lb: (None, _fetch_sina_ohlcv(parsed, lb)),
        )
    )
    provider_registry.register_ohlcv(
        OHLCVProvider(
            id="yfinance",
            label="Yahoo Finance",
            priority=10,
            cooldown_seconds=30.0,
            fetcher=_fetch_yfinance_provider,
        )
    )


_register_builtin_ohlcv_providers()


def fetch_daily_ohlcv(
    symbol: str, lookback_days: int = 260, force_refresh: bool = False
) -> tuple[ParsedSymbol, str, pd.DataFrame]:
    parsed = parse_symbol(symbol)
    req_lb = int(lookback_days)
    cache_key = (parsed.canonical_key, req_lb)
    now_ts = time.time()
    cache_ttl = _active_ohlcv_cache_ttl()
    if not force_refresh:
        cached = _OHLCV_CACHE.get(cache_key)
        if not cached or (now_ts - cached[0]) >= cache_ttl:
            # Superset cache lookup: reuse any fresh larger-window entry for the same symbol.
            best_sup: tuple[int, tuple[float, Any, str, pd.DataFrame, str]] | None = None
            for (c_sym, c_lb), entry in list(_OHLCV_CACHE.items()):
                if c_sym == parsed.canonical_key and c_lb >= req_lb and (now_ts - entry[0]) < cache_ttl:
                    if best_sup is None or c_lb < best_sup[0]:
                        best_sup = (c_lb, entry)
            if best_sup is not None:
                cached = best_sup[1]
        if cached and (now_ts - cached[0]) < cache_ttl:
            c_parsed, c_name, c_df, c_src = cached[1], cached[2], cached[3], cached[4]
            _LAST_DATA_SOURCE[parsed.canonical_key] = c_src
            sliced = c_df.iloc[-req_lb:].reset_index(drop=True) if len(c_df) > req_lb else c_df
            return c_parsed, c_name, sliced.copy()

    fallback_name: str | None = KNOWN_CANONICAL_NAMES.get(parsed.canonical_key) or KNOWN_SYMBOL_NAMES.get(parsed.code)
    expected_dt = _expected_latest_trade_date()
    candidates, provider_name = provider_registry.fetch_ohlcv_candidates(parsed, lookback_days, expected_dt)
    if provider_name:
        fallback_name = provider_name

    if not candidates:
        csv_path = OHLCV_CACHE_DIR / f"{parsed.canonical_key.replace(':', '_')}.csv"
        if csv_path.exists():
            try:
                local_df = _clean_ohlcv_df(pd.read_csv(csv_path))
                if not local_df.empty:
                    candidates.append(("本地缓存(回退)", 0, local_df))
            except Exception:
                pass

    if not candidates:
        raise ValueError(
            f"无法加载 {parsed.canonical_key} 日线：若正在使用 Clash，请开启「规则模式(Rule)」或将国内域名/IP设为直连；"
            f"若处于全局模式，大盘指数代码（如 {parsed.code}）在 Yahoo 缺少完整日线。"
        )

    # Pick the freshest trading date across all collected sources (tie-break by source priority)
    best_src, _, best_df = max(
        candidates,
        key=lambda item: (pd.Timestamp(item[2]["date"].max()).normalize(), item[1]),
    )
    basis = best_df.attrs.get("price_basis")
    if not basis:
        basis = ("auto_adjust" if "Yahoo" in best_src else "qfq" if "东方财富" in best_src else "raw")
    fallback_bar = best_src == "本地缓存(回退)"
    df, best_src = _patch_intraday_bar_if_needed(parsed, best_df.copy(), best_src)
    if "实时盘中" in best_src:
        fallback_bar = False

    # Monotonicity guard: never overwrite a strictly newer cached bar with a stale older date
    new_max_dt = pd.Timestamp(df["date"].max()).normalize() if not df.empty else None
    for (c_sym, _c_lb), entry in list(_OHLCV_CACHE.items()):
        if c_sym == parsed.canonical_key:
            ex_df, ex_src = entry[3], entry[4]
            if ex_df is not None and not ex_df.empty and new_max_dt is not None:
                ex_max_dt = pd.Timestamp(ex_df["date"].max()).normalize()
                if ex_max_dt > new_max_dt:
                    fallback_bar = True
                    merged_bars = pd.concat([df, ex_df[pd.to_datetime(ex_df["date"]).dt.normalize() > new_max_dt]], ignore_index=True)
                    df = _clean_ohlcv_df(merged_bars)
                    best_src = ex_src if "实时" in ex_src else f"{best_src}+保留当日Bar"
                    new_max_dt = ex_max_dt
            break

    if len(df) > lookback_days:
        df = df.iloc[-lookback_days:].reset_index(drop=True)

    name = resolve_chinese_name(parsed, fallback_name)
    # Keep the origin on this exact frame, independent of concurrent requests for this symbol.
    if parsed.is_index or parsed.is_etf:
        basis = "index_or_fund"
    elif "实时盘中" in best_src or "保留当日Bar" in best_src:
        basis = "mixed"
    df.attrs["price_basis"] = basis
    df.attrs["intraday_patch"] = "实时盘中" in best_src
    df.attrs["fallback_bar"] = fallback_bar
    _LAST_DATA_SOURCE[parsed.canonical_key] = best_src
    if not fallback_bar:
        _OHLCV_CACHE[cache_key] = (time.time(), parsed, name, df.copy(), best_src)
    return parsed, name, df


def get_benchmark_index_info(parsed: ParsedSymbol, latest_etf_close: float) -> dict[str, Any] | None:
    if not parsed.is_etf or parsed.code not in ETF_INDEX_MAP or latest_etf_close <= 0:
        return None
    canonical_idx, yahoo_sym, idx_name = ETF_INDEX_MAP[parsed.code]
    now = time.time()
    cached = _INDEX_CACHE.get(parsed.code)
    if cached and (now - cached[0]) < 300:
        idx_close, idx_date = cached[1], cached[2]
    else:
        idx_close = None
        idx_date = ""
        if provider_registry.available_ohlcv("tencent"):
            # 1. Fast domestic quote via Tencent (works without proxy)
            try:
                prefix = "sh" if canonical_idx.startswith("XSHG:") else "sz"
                q_sym = f"{prefix}{canonical_idx.split(':')[1]}"
                r = httpx.get(
                    f"https://qt.gtimg.cn/q={q_sym}",
                    headers={**_EM_HEADERS, "Referer": "https://gu.qq.com/"},
                    timeout=2.5,
                    trust_env=False,
                )
                if r.status_code == 200 and "~" in r.text:
                    parts = r.text.split("~")
                    if len(parts) > 31 and float(parts[3] or 0) > 0:
                        idx_close = float(parts[3])
                        raw_dt = str(parts[30] or "")[:8]
                        idx_date = f"{raw_dt[:4]}-{raw_dt[4:6]}-{raw_dt[6:8]}" if len(raw_dt) == 8 else datetime.now(CST).strftime("%Y-%m-%d")
            except Exception:
                idx_close = None

        # 2. Fallback to domestic/cached OHLCV pipeline (Tencent/EM/TDX)
        if idx_close is None or idx_close <= 0:
            try:
                _, _, idx_df = fetch_daily_ohlcv(canonical_idx, lookback_days=20)
                idx_close = float(idx_df["close"].iloc[-1])
                idx_date = pd.Timestamp(idx_df["date"].iloc[-1]).strftime("%Y-%m-%d")
            except Exception:
                idx_close = None

        # 3. Last-resort Yahoo Finance fallback (skip when Yahoo is in domestic cooldown)
        if (idx_close is None or idx_close <= 0) and (
            time.time() >= _YAHOO_GLOBAL_COOLDOWN_UNTIL
            and provider_registry.available_ohlcv("yfinance")
        ):
            try:
                import yfinance as yf
                hist = yf.Ticker(yahoo_sym).history(period="5d", interval="1d", timeout=5)
                if hist is not None and not hist.empty:
                    closes = hist["Close"].dropna()
                    if not closes.empty:
                        idx_close = float(closes.iloc[-1])
                        idx_date = pd.to_datetime(closes.index[-1]).strftime("%Y-%m-%d")
                else:
                    provider_registry.trip_cooldown("ohlcv", "yfinance", 300.0)
            except Exception:
                idx_close = None
                provider_registry.trip_cooldown("ohlcv", "yfinance", 300.0)
        if idx_close is None or idx_close <= 0:
            return None
        _INDEX_CACHE[parsed.code] = (now, idx_close, idx_date)

    scale_ratio = idx_close / latest_etf_close
    return {
        "index_key": canonical_idx,
        "index_name": idx_name,
        "index_close": round(idx_close, 2),
        "index_date": idx_date,
        "scale_ratio": round(scale_ratio, 6),
    }


def _fetch_domestic_global_markets() -> dict[str, dict[str, Any]]:
    """Fast domestic batch quote for US/HK indices, FX, gold & crude without requiring a proxy."""
    out: dict[str, dict[str, Any]] = {}
    today_str = datetime.now(CST).strftime("%Y-%m-%d")
    try:
        r = httpx.get(
            "https://qt.gtimg.cn/q=usINX,usIXIC,usDJI,r_hkHSI,r_hk03033",
            headers={**_EM_HEADERS, "Referer": "https://gu.qq.com/"},
            timeout=3.0,
            trust_env=False,
        )
        qt_map = {
            "usINX": ("^GSPC", "标普500", "美股"),
            "usIXIC": ("^IXIC", "纳斯达克", "美股"),
            "usDJI": ("^DJI", "道琼斯", "美股"),
            "r_hkHSI": ("^HSI", "恒生指数", "港股"),
            "r_hk03033": ("3033.HK", "恒生科技ETF", "港股"),
        }
        if r.status_code == 200 and "~" in r.text:
            for line in r.text.strip().splitlines():
                m = re.match(r"v_([^=]+)=", line)
                if not m or m.group(1) not in qt_map:
                    continue
                parts = line.split("~")
                if len(parts) < 33:
                    continue
                px = float(parts[3] or 0.0)
                if px <= 0:
                    continue
                chg = float(parts[32] or 0.0)
                raw_dt = str(parts[30] or "")[:10]
                dt_str = raw_dt if "-" in raw_dt else (
                    f"{raw_dt[:4]}-{raw_dt[4:6]}-{raw_dt[6:8]}" if len(raw_dt) >= 8 and raw_dt[:8].isdigit() else today_str
                )
                t_sym, label, cat = qt_map[m.group(1)]
                out[t_sym] = {
                    "symbol": t_sym,
                    "name": label,
                    "category": cat,
                    "price": round(px, 4),
                    "change_pct": round(chg, 2),
                    "date": dt_str,
                }
    except Exception:
        pass

    try:
        r2 = httpx.get(
            "https://hq.sinajs.cn/list=fx_susdcnh,hf_GC,hf_CL",
            headers={"User-Agent": _EM_HEADERS["User-Agent"], "Referer": "https://finance.sina.com.cn/"},
            timeout=3.0,
            trust_env=False,
        )
        if r2.status_code == 200 and '="' in r2.text:
            for line in r2.text.strip().splitlines():
                m = re.match(r'var hq_str_([^=]+)="([^"]*)"', line)
                if not m:
                    continue
                key, body = m.group(1), m.group(2)
                cols = body.split(",")
                if key == "fx_susdcnh" and len(cols) >= 18:
                    px = float(cols[1] or 0.0)
                    prev = float(cols[3] or px)
                    if px > 0 and prev > 0:
                        out["CNY=X"] = {
                            "symbol": "CNY=X",
                            "name": "美元/离岸人民币",
                            "category": "汇率",
                            "price": round(px, 4),
                            "change_pct": round((px / prev - 1.0) * 100.0, 2),
                            "date": str(cols[17] or today_str)[:10],
                        }
                elif key in ("hf_GC", "hf_CL") and len(cols) >= 13:
                    px = float(cols[0] or 0.0)
                    prev = float(cols[7] or px)
                    if px > 0 and prev > 0:
                        t_sym = "GC=F" if key == "hf_GC" else "CL=F"
                        label = "COMEX黄金" if key == "hf_GC" else "WTI原油"
                        out[t_sym] = {
                            "symbol": t_sym,
                            "name": label,
                            "category": "商品",
                            "price": round(px, 4),
                            "change_pct": round((px / prev - 1.0) * 100.0, 2),
                            "date": str(cols[12] or today_str)[:10],
                        }
    except Exception:
        pass

    # Domestic US 10Y Treasury yield via EastMoney quote (avoids Yahoo ^TNX timeouts)
    for te in (False, True):
        try:
            r3 = httpx.get(
                "https://push2.eastmoney.com/api/qt/stock/get",
                params={
                    "secid": "171.US10Y",
                    "ut": "fa5fd1943c7b386f172d6893dbfba10b",
                    "fields": "f43,f60,f170,f59",
                },
                headers=_EM_HEADERS,
                timeout=2.5,
                trust_env=te,
            )
            if r3.status_code == 200:
                data = (r3.json() or {}).get("data") or {}
                raw_px = data.get("f43")
                if raw_px not in (None, "-"):
                    f_px = float(raw_px)
                    f59 = data.get("f59")
                    scale = (10 ** int(f59)) if isinstance(f59, int) and 0 <= f59 <= 6 else (1000.0 if f_px > 50 else 1.0)
                    px = f_px / scale
                    if 0.5 <= px <= 15.0:
                        raw_chg = data.get("f170")
                        chg = (float(raw_chg) / 100.0) if raw_chg not in (None, "-") else 0.0
                        if raw_chg in (None, "-") and data.get("f60") not in (None, "-"):
                            prev_px = float(data["f60"]) / scale
                            if prev_px > 0:
                                chg = (px / prev_px - 1.0) * 100.0
                        out["^TNX"] = {
                            "symbol": "^TNX",
                            "name": "美债10Y收益率(%)",
                            "category": "利率",
                            "price": round(px, 4),
                            "change_pct": round(chg, 2),
                            "date": today_str,
                        }
                        break
        except Exception:
            continue
    return out


def _fetch_one_global(item: tuple[str, str, str]) -> dict[str, Any] | None:
    ticker_sym, label, category = item
    try:
        import yfinance as yf
        hist = yf.Ticker(ticker_sym).history(period="10d", interval="1d", timeout=5)
        if hist is None or hist.empty:
            return None
        closes = hist["Close"].dropna()
        if closes.empty:
            return None
        latest = float(closes.iloc[-1])
        prev = float(closes.iloc[-2]) if len(closes) >= 2 else latest
        chg_pct = ((latest - prev) / prev * 100.0) if prev and math.isfinite(prev) else 0.0
        last_dt = pd.to_datetime(closes.index[-1]).strftime("%Y-%m-%d")
        return {
            "symbol": ticker_sym,
            "name": label,
            "category": category,
            "price": round(latest, 4),
            "change_pct": round(chg_pct, 2),
            "date": last_dt,
        }
    except Exception:
        return None


def fetch_global_markets() -> list[dict[str, Any]]:
    global _YAHOO_GLOBAL_COOLDOWN_UNTIL
    resolved = _fetch_domestic_global_markets()
    missing = [item for item in GLOBAL_TICKERS if item[0] not in resolved]
    now_ts = time.time()
    if missing and now_ts >= _YAHOO_GLOBAL_COOLDOWN_UNTIL:
        got_any = False
        with ThreadPoolExecutor(max_workers=min(5, len(missing))) as pool:
            for res in pool.map(_fetch_one_global, missing):
                if res is not None:
                    resolved[res["symbol"]] = res
                    got_any = True
        if not got_any:
            _YAHOO_GLOBAL_COOLDOWN_UNTIL = time.time() + 300.0
    return [resolved[sym] for sym, _, _ in GLOBAL_TICKERS if sym in resolved]


LOCAL_SYMBOL_CATALOG: list[tuple[str, str, str, list[str]]] = [
    ("600519", "贵州茅台", "stock", ["茅台", "白酒", "消费", "酿酒", "gzmt"]),
    ("000858", "五粮液", "stock", ["五粮液", "白酒", "消费", "wly"]),
    ("300750", "宁德时代", "stock", ["宁德", "新能源", "电池", "锂电", "创业板", "ndsd"]),
    ("002594", "比亚迪", "stock", ["比亚迪", "新能源车", "汽车", "智驾", "byd"]),
    ("688981", "中芯国际", "stock", ["中芯", "半导体", "芯片", "晶圆", "国产替代", "科创", "zxgj"]),
    ("688256", "寒武纪", "stock", ["寒武纪", "ai芯片", "算力", "人工智能", "半导体", "芯片", "科创", "hwj"]),
    ("688041", "海光信息", "stock", ["海光", "芯片", "算力", "cpu", "半导体", "科创", "hgxx"]),
    ("002371", "北方华创", "stock", ["北方华创", "半导体", "半导体设备", "芯片", "光刻机", "bfhc"]),
    ("601138", "工业富联", "stock", ["富联", "ai", "算力", "服务器", "cpo", "gyfl"]),
    ("300308", "中际旭创", "stock", ["旭创", "光模块", "cpo", "算力", "ai", "zjxc"]),
    ("300502", "新易盛", "stock", ["新易盛", "光模块", "cpo", "算力", "ai", "xys"]),
    ("002475", "立讯精密", "stock", ["立讯", "消费电子", "ai硬件", "果链", "lxjm"]),
    ("002230", "科大讯飞", "stock", ["讯飞", "ai", "人工智能", "大模型", "kdxf"]),
    ("000001", "平安银行", "stock", ["平安", "银行", "金融", "payh"]),
    ("601398", "工商银行", "stock", ["工行", "银行", "高股息", "红利", "gsyh"]),
    ("600036", "招商银行", "stock", ["招行", "银行", "金融", "zsyh"]),
    ("601318", "中国平安", "stock", ["平安", "保险", "金融", "zgpa"]),
    ("600900", "长江电力", "stock", ["长电", "电力", "水电", "红利", "cjdl"]),
    ("601899", "紫金矿业", "stock", ["紫金", "黄金", "铜", "有色", "zjky"]),
    ("600030", "中信证券", "stock", ["中信", "券商", "牛市旗手", "证券", "zxzq"]),
    ("600690", "海尔智家", "stock", ["海尔", "家电", "消费", "he"]),
    ("600941", "中国移动", "stock", ["移动", "运营商", "红利", "高股息"]),
    ("588200", "科创芯片ETF", "etf", ["科创芯片", "科创", "芯片", "半导体", "国产替代", "硬科技", "kcxx"]),
    ("588170", "科创半导体ETF华夏", "etf", ["科创半导体", "科创", "半导体", "芯片", "国产替代", "硬科技"]),
    ("159558", "半导体设备ETF易方达", "etf", ["半导体设备", "半导体", "芯片", "设备", "光刻机", "国产替代"]),
    ("512480", "半导体ETF", "etf", ["半导体", "芯片", "国产替代", "光刻机"]),
    ("159995", "芯片ETF", "etf", ["芯片", "半导体", "国产替代"]),
    ("512760", "芯片ETF", "etf", ["芯片", "半导体", "国产替代"]),
    ("588000", "科创50ETF华夏", "etf", ["科创", "科创50", "芯片", "硬科技", "kc50"]),
    ("588080", "科创板50ETF", "etf", ["科创", "科创50", "硬科技", "芯片"]),
    ("588220", "科创100ETF", "etf", ["科创", "科创100", "硬科技", "成长"]),
    ("510300", "沪深300ETF", "etf", ["300", "沪深300", "宽基", "蓝筹", "大盘"]),
    ("159915", "创业板ETF易方达", "etf", ["创业板", "成长", "科技", "cyb"]),
    ("510500", "中证500ETF", "etf", ["中证500", "中盘", "宽基"]),
    ("512100", "中证1000ETF", "etf", ["中证1000", "小盘", "宽基"]),
    ("510050", "上证50ETF", "etf", ["上证50", "权重", "蓝筹"]),
    ("510880", "红利ETF", "etf", ["红利", "高股息", "防御"]),
    ("515880", "通信ETF", "etf", ["通信", "光模块", "算力", "cpo", "ai"]),
    ("159819", "人工智能ETF", "etf", ["人工智能", "ai", "大模型", "算力"]),
    ("562500", "机器人ETF", "etf", ["机器人", "人形机器人", "自动化"]),
    ("515030", "新能源车ETF", "etf", ["新能源车", "新能源", "锂电", "汽车"]),
    ("159928", "消费ETF", "etf", ["消费", "白酒", "食品饮料"]),
    ("512880", "证券ETF", "etf", ["证券", "券商", "金融"]),
    ("512800", "银行ETF", "etf", ["银行", "金融", "高股息"]),
    ("512010", "医药ETF", "etf", ["医药", "医疗", "创新药"]),
    ("512660", "军工ETF", "etf", ["军工", "航天", "国防"]),
    ("518880", "黄金ETF", "etf", ["黄金", "避险", "贵金属", "金价"]),
    ("518800", "黄金基金ETF", "etf", ["黄金", "避险", "贵金属", "金价"]),
    ("159934", "黄金ETF易方达", "etf", ["黄金", "避险", "贵金属", "金价"]),
    ("600489", "中金黄金", "stock", ["黄金", "贵金属", "金矿"]),
    ("600547", "山东黄金", "stock", ["黄金", "贵金属", "金矿"]),
    ("600988", "赤峰黄金", "stock", ["黄金", "贵金属", "金矿"]),
    ("513050", "中概互联ETF", "etf", ["中概", "互联网", "港股", "科技"]),
    ("513100", "纳指ETF", "etf", ["纳指", "纳斯达克", "美股", "科技"]),
    ("513180", "恒生科技ETF", "etf", ["恒生科技", "港股", "互联网"]),
    ("399006", "创业板指", "index", ["创业板指", "创业板", "大盘"]),
    ("000300", "沪深300", "index", ["沪深300", "指数"]),
    ("000688", "科创50", "index", ["科创50", "科创", "指数"]),
]

for _cat_code, _cat_name, _cat_typ, _ in LOCAL_SYMBOL_CATALOG:
    if _cat_code not in KNOWN_SYMBOL_NAMES:
        KNOWN_SYMBOL_NAMES[_cat_code] = _cat_name
    if _cat_typ == "index":
        _ck = f"{'XSHE' if _cat_code.startswith('399') else 'XSHG'}:{_cat_code}"
        if _ck not in KNOWN_CANONICAL_NAMES:
            KNOWN_CANONICAL_NAMES[_ck] = _cat_name

_THEME_KEYWORDS: tuple[str, ...] = (
    "科创", "芯片", "半导体", "人工智能", "算力", "光模块", "通信",
    "新能源", "锂电", "白酒", "消费", "银行", "券商", "证券", "红利",
    "医药", "医疗", "军工", "黄金", "机器人", "创业板", "沪深300",
    "中证500", "中证1000", "港股", "恒生", "纳指", "电力", "消费电子",
)


def _normalize_search_query(raw: str) -> str:
    q = raw.strip()
    m_prefixed = re.match(r"^(?:[A-Za-z]{2,6}:)?(\d{6})(?:\.(?:SH|SS|SZ|BJ))?(?:\s+.*)?$", q, re.I)
    if m_prefixed:
        return m_prefixed.group(1)
    q = re.sub(r"^(?:XSHG|XSHE|BJSE|SH|SZ|BJ):", "", q, flags=re.I).strip()
    return q


def _ai_resolve_ashare_symbols(query: str, limit: int = 8) -> list[dict[str, Any]]:
    try:
        from .rd_agent_service import DEEPSEEK_API_URL, _extract_json_obj, _read_deepseek_key

        api_key = _read_deepseek_key()
        q_clean = _normalize_search_query(query)
        q_hint = q_clean
        if re.fullmatch(r"\d{6}", q_clean):
            try:
                p_hint = parse_symbol(q_clean)
                known = _NAME_CACHE.get(p_hint.canonical_key) or KNOWN_SYMBOL_NAMES.get(q_clean)
                if known:
                    q_hint = f"{q_clean}（{known}）"
            except Exception:
                pass

        prompt = (
            f"用户在 A 股/场内 ETF 中搜索：「{q_hint}」。\n"
            f"请返回最多 {min(limit, 8)} 个最直接对应或高度关联同板块/同主题的 6 位 A 股股票或场内 ETF 代码及中文简称。\n"
            f'仅返回 JSON 对象：{{"items": [{{"code": "600519", "name": "贵州茅台", "reason": "简短关联原因"}}]}}'
        )
        with httpx.Client(trust_env=False, timeout=12.0) as client:
            resp = client.post(
                DEEPSEEK_API_URL,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={
                    "model": "deepseek-chat",
                    "messages": [{"role": "user", "content": prompt}],
                    "response_format": {"type": "json_object"},
                    "temperature": 0.1,
                },
            )
            resp.raise_for_status()
            parsed_json = _extract_json_obj(resp.json()["choices"][0]["message"]["content"])
        out: list[dict[str, Any]] = []
        for item in parsed_json.get("items") or []:
            raw_code = str(item.get("code") or "").strip()
            m = re.search(r"(\d{6})", raw_code)
            if not m:
                continue
            try:
                p = parse_symbol(m.group(1))
            except Exception:
                continue
            resolved_name = str(item.get("name") or KNOWN_SYMBOL_NAMES.get(p.code) or p.code).strip()
            if _is_valid_display_name(resolved_name, p.code):
                _NAME_CACHE[p.canonical_key] = resolved_name
            out.append(
                {
                    "code": p.code,
                    "canonical_key": p.canonical_key,
                    "name": resolved_name,
                    "type": "etf" if p.is_etf else ("index" if p.is_index else "stock"),
                    "source": "AI联想",
                    "reason": str(item.get("reason") or "").strip(),
                }
            )
        return out
    except Exception:
        return []


def search_ashare_symbols(query: str, limit: int = 10, allow_ai: bool = False, *, auto_ai: bool = True) -> list[dict[str, Any]]:
    q = _normalize_search_query(query)
    if not q:
        return []
    q_low = q.lower()
    is_digits = q_low.isdigit()
    seen: set[str] = set()
    matches: list[dict[str, Any]] = []

    def _add_match(item: dict[str, Any]) -> None:
        ck = item["canonical_key"]
        if ck in seen:
            return
        seen.add(ck)
        matches.append(item)

    # 1. Instant local catalog matching (prefix code match when typing digits; name/alias match otherwise)
    local_hits: list[tuple[int, dict[str, Any]]] = []
    for code, name, typ, aliases in LOCAL_SYMBOL_CATALOG:
        matched_rank: int | None = None
        if is_digits:
            if code == q_low:
                matched_rank = 0
            elif code.startswith(q_low):
                matched_rank = 1
        else:
            name_low = name.lower()
            if q_low == name_low:
                matched_rank = 0
            elif q_low in name_low or q_low in code:
                matched_rank = 1
            elif any(q_low in a or (len(a) >= 2 and a in q_low) for a in aliases):
                matched_rank = 2
        if matched_rank is None:
            continue
        try:
            p = parse_symbol(code)
        except Exception:
            continue
        _NAME_CACHE[p.canonical_key] = name
        local_hits.append(
            (
                matched_rank,
                {
                    "code": p.code,
                    "canonical_key": p.canonical_key,
                    "name": name,
                    "type": typ,
                    "source": "本地关联",
                },
            )
        )
    local_hits.sort(key=lambda x: x[0])
    for _, item in local_hits:
        _add_match(item)

    # 2. Eastmoney Suggest API (skipped in overseas_proxy mode to avoid guaranteed timeout)
    rows = []
    if provider_registry.get_network_mode() != "overseas_proxy":
        try:
            with httpx.Client(trust_env=False, timeout=1.8, headers=_EM_HEADERS) as client:
                resp = client.get(
                    "https://searchapi.eastmoney.com/api/suggest/get",
                    params={
                        "input": q,
                        "type": "14",
                        "token": "D43BF722C8E33BDC906FB84D85E326E8",
                        "count": str(max(1, min(limit * 2, 24))),
                    },
                )
                resp.raise_for_status()
                rows = resp.json().get("QuotationCodeTable", {}).get("Data") or []
        except Exception:
            rows = []

    # 2b. Overseas TradingView search fallback when Eastmoney is unreachable (e.g. Global TUN proxy)
    if not rows and len(matches) < limit and not is_digits:
        try:
            tv_payload = {
                "options": {"lang": "zh"},
                "filter": [{"left": "description", "operation": "match", "right": q}],
                "columns": ["name", "description", "type"],
                "sort": {"sortBy": "Value.Traded", "sortOrder": "desc"},
                "range": [0, max(1, min(limit, 12))],
            }
            with httpx.Client(trust_env=True, timeout=2.5, headers={"User-Agent": "Mozilla/5.0"}) as client:
                r_tv = client.post(
                    "https://scanner.tradingview.com/china/scan?label-product=screener-stock",
                    json=tv_payload,
                )
                if r_tv.status_code == 200:
                    for item in (r_tv.json() or {}).get("data") or []:
                        vals = item.get("d") or []
                        if len(vals) < 2:
                            continue
                        code_tv = str(vals[0] or "").strip()
                        name_tv = str(vals[1] or "").strip()
                        if not (len(code_tv) == 6 and code_tv.isdigit() and name_tv):
                            continue
                        try:
                            venue, sep, returned = str(item.get("s") or "").partition(":")
                            if not sep or returned != code_tv or venue not in ("SSE", "SZSE", "BSE"):
                                continue
                            p_tv = parse_symbol(f"{venue}:{code_tv}")
                        except Exception:
                            continue
                        _NAME_CACHE[p_tv.canonical_key] = name_tv
                        _add_match(
                            {
                                "code": p_tv.code,
                                "canonical_key": p_tv.canonical_key,
                                "name": name_tv,
                                "type": "etf" if p_tv.is_etf else ("index" if p_tv.is_index else "stock"),
                                "source": "TradingView备源",
                            }
                        )
        except Exception:
            pass

    for row in rows:
        code = str(row.get("Code") or "").strip()
        mkt = str(row.get("MktNum") or "").strip()
        if not re.match(r"^\d{6}$", code) or mkt not in ("0", "1"):
            continue
        venue = "XSHG" if mkt == "1" else ("BJSE" if re.match(r"^(8|43|920)", code) else "XSHE")
        is_etf = bool(re.match(r"^(50|51|52|56|58|15|16|18)", code))
        is_idx = (venue == "XSHG" and code.startswith("000")) or (
            venue == "XSHE" and code.startswith("399")
        )
        name = str(row.get("Name") or code).strip()
        ck = f"{venue}:{code}"
        if _is_valid_display_name(name, code):
            _NAME_CACHE[ck] = name
        _add_match(
            {
                "code": code,
                "canonical_key": ck,
                "name": name,
                "type": "etf" if is_etf else ("index" if is_idx else "stock"),
                "source": "东财搜索",
            }
        )

    # 3. Direct 6-digit code fallback name (if neither local catalog nor Eastmoney returned it)
    if re.fullmatch(r"\d{6}", q_low) and not any(m["code"] == q_low for m in matches):
        try:
            p_exact = parse_symbol(q_low)
            resolved_exact = resolve_chinese_name(p_exact)
            matches.insert(
                0,
                {
                    "code": p_exact.code,
                    "canonical_key": p_exact.canonical_key,
                    "name": resolved_exact,
                    "type": "etf" if p_exact.is_etf else ("index" if p_exact.is_index else "stock"),
                    "source": "精准代码",
                },
            )
            seen.add(p_exact.canonical_key)
        except Exception:
            pass

    # 4. Expand with similar-category / same-theme peers (同类关联)
    if matches and len(matches) < limit:
        top = matches[0]
        top_code = top["code"]
        top_name = str(top.get("name") or "")
        theme_tokens: list[str] = []
        for c_code, _c_name, _c_typ, c_aliases in LOCAL_SYMBOL_CATALOG:
            if c_code == top_code:
                theme_tokens.extend(c_aliases)
                break
        for kw in _THEME_KEYWORDS:
            if kw in top_name.lower() and kw not in theme_tokens:
                theme_tokens.append(kw)
        if theme_tokens:
            peer_scored: list[tuple[int, int, list[str], tuple[str, str, str, list[str]]]] = []
            for entry in LOCAL_SYMBOL_CATALOG:
                e_code, e_name, e_typ, e_aliases = entry
                try:
                    e_p = parse_symbol(e_code)
                except Exception:
                    continue
                if e_p.canonical_key in seen:
                    continue
                e_hay = f"{e_name.lower()} {' '.join(e_aliases).lower()}"
                shared = [t for t in dict.fromkeys(theme_tokens) if len(t) >= 2 and t.lower() in e_hay]
                if not shared:
                    continue
                same_type_bonus = 1 if e_typ == top.get("type") else 0
                peer_scored.append((len(shared), same_type_bonus, shared, entry))
            peer_scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
            for _, _, shared, (e_code, e_name, e_typ, _) in peer_scored:
                if len(matches) >= limit:
                    break
                e_p = parse_symbol(e_code)
                _add_match(
                    {
                        "code": e_p.code,
                        "canonical_key": e_p.canonical_key,
                        "name": e_name,
                        "type": e_typ,
                        "source": "同类关联",
                        "reason": f"与 {top_name} 同属「{'/'.join(shared[:2])}」",
                    }
                )

    # 5. DeepSeek AI semantic resolution (explicit or when Chinese text has no local/Eastmoney hits)
    has_chinese = bool(re.search(r"[\u4e00-\u9fff]", q))
    if allow_ai or (auto_ai and not matches and has_chinese):
        for ai_item in _ai_resolve_ashare_symbols(q, limit=limit):
            _add_match(ai_item)

    return matches[:limit]


# ---------------------------------------------------------------------------
# A-Share Total Market Turnover Store & Index Bar Enrichment (沪深两市总成交额)
# ---------------------------------------------------------------------------

_TURNOVER_LOCK = threading.Lock()
_TURNOVER_CACHE_TS: float = 0.0
_TURNOVER_CACHE_DATA: dict[str, dict[str, Any]] = {}
_SZ_VOL_CACHE_TS: float = 0.0
_SZ_VOL_CACHE_MAP: dict[str, float] = {}


def _connect_turnover_db() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def _init_turnover_db() -> None:
    with _connect_turnover_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS market_turnover_daily (
                trade_date TEXT PRIMARY KEY,
                sh_amount REAL NOT NULL DEFAULT 0.0,
                sz_amount REAL NOT NULL DEFAULT 0.0,
                total_amount REAL NOT NULL DEFAULT 0.0,
                advance_count INTEGER NOT NULL DEFAULT 0,
                decline_count INTEGER NOT NULL DEFAULT 0,
                limit_up_count INTEGER NOT NULL DEFAULT 0,
                limit_down_count INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(market_turnover_daily)").fetchall()}
        if "limit_up_count" not in cols:
            conn.execute("ALTER TABLE market_turnover_daily ADD COLUMN limit_up_count INTEGER NOT NULL DEFAULT 0")
        if "limit_down_count" not in cols:
            conn.execute("ALTER TABLE market_turnover_daily ADD COLUMN limit_down_count INTEGER NOT NULL DEFAULT 0")
        conn.commit()


def _load_turnover_rows_from_db() -> dict[str, dict[str, Any]]:
    _init_turnover_db()
    with _connect_turnover_db() as conn:
        rows = conn.execute(
            "SELECT trade_date, sh_amount, sz_amount, total_amount, advance_count, decline_count, "
            "limit_up_count, limit_down_count, source "
            "FROM market_turnover_daily ORDER BY trade_date ASC"
        ).fetchall()
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        tot_amt = float(r["total_amount"] or 0.0)
        if not (1e11 < tot_amt <= 4.5e12):
            continue
        out[str(r["trade_date"])] = {
            "sh_amount": float(r["sh_amount"] or 0.0),
            "sz_amount": float(r["sz_amount"] or 0.0),
            "total_amount": tot_amt,
            "advance_count": int(r["advance_count"] or 0),
            "decline_count": int(r["decline_count"] or 0),
            "limit_up_count": int(r["limit_up_count"] or 0),
            "limit_down_count": int(r["limit_down_count"] or 0),
            "source": str(r["source"] or "本地归档"),
        }
    return out


def _upsert_turnover_rows(records: dict[str, dict[str, Any]]) -> None:
    if not records:
        return
    _init_turnover_db()
    now_iso = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
    with _connect_turnover_db() as conn:
        for td, rec in records.items():
            sh_amt = float(rec.get("sh_amount") or 0.0)
            sz_amt = float(rec.get("sz_amount") or 0.0)
            tot_amt = float(rec.get("total_amount") or (sh_amt + sz_amt))
            if not (1e11 < tot_amt <= 4.5e12):
                continue
            conn.execute(
                """
                INSERT INTO market_turnover_daily
                    (trade_date, sh_amount, sz_amount, total_amount, advance_count, decline_count,
                     limit_up_count, limit_down_count, source, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(trade_date) DO UPDATE SET
                    sh_amount = excluded.sh_amount,
                    sz_amount = excluded.sz_amount,
                    total_amount = excluded.total_amount,
                    advance_count = CASE
                        WHEN excluded.advance_count + excluded.decline_count > 0 THEN excluded.advance_count
                        ELSE market_turnover_daily.advance_count
                    END,
                    decline_count = CASE
                        WHEN excluded.advance_count + excluded.decline_count > 0 THEN excluded.decline_count
                        ELSE market_turnover_daily.decline_count
                    END,
                    limit_up_count = CASE
                        WHEN excluded.limit_up_count + excluded.limit_down_count > 0 THEN excluded.limit_up_count
                        ELSE market_turnover_daily.limit_up_count
                    END,
                    limit_down_count = CASE
                        WHEN excluded.limit_up_count + excluded.limit_down_count > 0 THEN excluded.limit_down_count
                        ELSE market_turnover_daily.limit_down_count
                    END,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                (
                    str(td)[:10],
                    round(sh_amt, 2),
                    round(sz_amt, 2),
                    round(tot_amt, 2),
                    int(rec.get("advance_count") or 0),
                    int(rec.get("decline_count") or 0),
                    int(rec.get("limit_up_count") or 0),
                    int(rec.get("limit_down_count") or 0),
                    str(rec.get("source") or ""),
                    now_iso,
                ),
            )
        conn.commit()


def _recent_weekdays_cst(count: int = 4) -> list[str]:
    d = datetime.now(CST).date()
    dates: list[str] = []
    while len(dates) < count:
        if is_session(d):
            dates.append(d.strftime("%Y-%m-%d"))
        d = d - timedelta(days=1)
    return list(reversed(dates))


def _post_tv_scanner(payload: dict[str, Any], timeout: float = 6.0) -> dict[str, Any]:
    url = "https://scanner.tradingview.com/china/scan"
    headers = {"User-Agent": "Mozilla/5.0", "Content-Type": "application/json"}
    last_exc: Exception | None = None
    for te in (True, False):
        try:
            with httpx.Client(trust_env=te, timeout=timeout, headers=headers) as client:
                resp = client.post(url, json=payload)
                resp.raise_for_status()
                data = resp.json()
                if isinstance(data, dict):
                    return data
        except Exception as exc:
            last_exc = exc
            continue
    if last_exc:
        raise last_exc
    return {}


def _fetch_tradingview_market_turnover(
    sh_dates_closes: list[tuple[str, float]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Fetch exact SSE+SZSE daily RMB turnover for latest 3 trading days via TradingView scanner."""
    # 1. Align lag 0..2 dates against SH index closes to avoid holiday/pre-open date drift.
    idx_resp = _post_tv_scanner(
        {
            "symbols": {"tickers": ["SSE:000001"]},
            "columns": ["close", "close[1]", "close[2]"],
        },
        timeout=5.0,
    )
    tv_closes: list[float | None] = [None, None, None]
    idx_rows = idx_resp.get("data") or []
    if idx_rows and isinstance(idx_rows[0].get("d"), list):
        raw_d = idx_rows[0]["d"]
        for k in range(min(3, len(raw_d))):
            if raw_d[k] is not None:
                tv_closes[k] = float(raw_d[k])

    lag_dates: list[str] = []
    if sh_dates_closes and tv_closes[0] is not None:
        tv0 = tv_closes[0]
        anchor_idx: int | None = None
        start_i = max(0, len(sh_dates_closes) - 5)
        for i in range(len(sh_dates_closes) - 1, start_i - 1, -1):
            bar_c = float(sh_dates_closes[i][1] or 0.0)
            if bar_c > 0 and abs(tv0 - bar_c) / bar_c < 0.008:
                anchor_idx = i
                break
        if anchor_idx is not None:
            for k in range(3):
                if anchor_idx - k >= 0:
                    lag_dates.append(sh_dates_closes[anchor_idx - k][0])
    if len(lag_dates) < 3:
        fallback = _recent_weekdays_cst(4)
        lag_dates = [fallback[-1 - k] for k in range(3)]

    # 2. Aggregate all SSE + SZSE stocks/DRs (~5,300+ symbols)
    scan_resp = _post_tv_scanner(
        {
            "filter": [{"left": "exchange", "operation": "in_range", "right": ["SSE", "SZSE"]}],
            "options": {"lang": "zh"},
            "markets": ["china"],
            "symbols": {"query": {"types": ["stock", "dr"]}},
            "columns": ["exchange", "Value.Traded", "Value.Traded[1]", "Value.Traded[2]", "change", "description", "close", "close[1]", "time", "volume"],
            "sort": {"sortBy": "Value.Traded", "sortOrder": "desc"},
            "range": [0, 6000],
        },
        timeout=8.0,
    )
    rows = scan_resp.get("data") or []
    if len(rows) < 3000:
        return {}

    sh_sums = [0.0, 0.0, 0.0]
    sz_sums = [0.0, 0.0, 0.0]
    adv_0 = 0
    dec_0 = 0
    lu_nonst_codes: list[str] = []
    lu_st_codes: list[str] = []
    ld_nonst_codes: list[str] = []
    ld_st_codes: list[str] = []
    excluded_codes = set()
    active_codes = set()
    for item in rows:
        d = item.get("d") or []
        if len(d) < 5:
            continue
        ex = d[0]
        if ex not in ("SSE", "SZSE"):
            continue
        code = str(item.get("s") or "").split(":")[-1].strip()
        if len(code) != 6 or not code.isdigit() or code.startswith(("200", "900")):
            continue
        # A halted stock's latest daily candle can predate the market by many sessions.
        # Check each row before aggregating breadth, turnover or price limits.
        try:
            day = str(datetime.fromtimestamp(float(d[8]), CST).date())
            volume = float(d[9])
        except (IndexError, TypeError, ValueError, OSError, OverflowError):
            continue
        if day != lag_dates[0] or not math.isfinite(volume) or volume <= 0:
            excluded_codes.add(code)
            continue
        if code in active_codes:
            continue
        active_codes.add(code)
        for k in range(3):
            val = d[1 + k]
            if val is not None:
                fval = float(val)
                if math.isfinite(fval) and fval > 0:
                    if ex == "SSE":
                        sh_sums[k] += fval
                    else:
                        sz_sums[k] += fval
        chg = d[4]
        if chg is not None:
            fchg = float(chg)
            if fchg > 0:
                adv_0 += 1
            elif fchg < 0:
                dec_0 += 1
            desc = str(d[5] or "").strip().upper()
            if desc.startswith(("N", "C")):
                continue
            is_st = "ST" in desc
            is_20pct = code.startswith(("300", "301", "688", "689"))
            is_30pct = code.startswith(("8", "43", "920"))
            cap = 0.20 if is_20pct else (0.30 if is_30pct else 0.10)
            c_now = float(d[6]) if len(d) > 6 and d[6] is not None else 0.0
            c_prev = float(d[7]) if len(d) > 7 and d[7] is not None else 0.0
            if math.isfinite(c_now) and math.isfinite(c_prev) and c_now > 0 and c_prev > 0:
                up_px = round(c_prev * (1.0 + cap) + 1e-9, 2)
                dn_px = round(c_prev * (1.0 - cap) + 1e-9, 2)
                hit_up = c_now >= up_px - 1e-6
                hit_dn = c_now <= dn_px + 1e-6
            else:
                thr = 19.7 if is_20pct else (29.5 if is_30pct else 9.85)
                hit_up = fchg >= thr
                hit_dn = fchg <= -thr
            if hit_up:
                if is_st:
                    lu_st_codes.append(code)
                else:
                    lu_nonst_codes.append(code)
            elif hit_dn:
                if is_st:
                    ld_st_codes.append(code)
                else:
                    ld_nonst_codes.append(code)

    if len(active_codes) < 3000:
        return {}
    lu_nonst = len(lu_nonst_codes)
    lu_st = len(lu_st_codes)
    ld_nonst = len(ld_nonst_codes)
    ld_st = len(ld_st_codes)

    out: dict[str, dict[str, Any]] = {}
    for k, dt_str in enumerate(lag_dates[:3]):
        if sh_sums[k] > 1e11 and sz_sums[k] > 1e11:
            out[dt_str] = {
                "sh_amount": sh_sums[k],
                "sz_amount": sz_sums[k],
                "total_amount": sh_sums[k] + sz_sums[k],
                "advance_count": adv_0 if k == 0 else 0,
                "decline_count": dec_0 if k == 0 else 0,
                "limit_up_count": (lu_nonst + lu_st) if k == 0 else 0,
                "limit_down_count": (ld_nonst + ld_st) if k == 0 else 0,
                "limit_up_nonst": lu_nonst if k == 0 else 0,
                "limit_up_st": lu_st if k == 0 else 0,
                "limit_down_nonst": ld_nonst if k == 0 else 0,
                "limit_down_st": ld_st if k == 0 else 0,
                "limit_excluded_codes": sorted(excluded_codes - active_codes) if k == 0 else [],
                "limit_up_nonst_codes": lu_nonst_codes if k == 0 else [],
                "limit_up_st_codes": lu_st_codes if k == 0 else [],
                "limit_down_nonst_codes": ld_nonst_codes if k == 0 else [],
                "limit_down_st_codes": ld_st_codes if k == 0 else [],
                "source": "TradingView沪深汇总",
            }
    return out


def _fetch_domestic_index_turnover(skip_tdx: bool = False) -> dict[str, dict[str, Any]]:
    """Fetch exact SH + SZ index RMB turnover from fast domestic sources (Tencent -> EastMoney -> TDX)."""
    out: dict[str, dict[str, Any]] = {}

    # 1. Tencent real-time quote (parts[37] is turnover in 万元, 0 delay on domestic network)
    try:
        r = httpx.get(
            "https://qt.gtimg.cn/q=sh000001,sz399001",
            headers={**_EM_HEADERS, "Referer": "https://gu.qq.com/"},
            timeout=3.0,
            trust_env=False,
        )
        if r.status_code == 200 and "~" in r.text:
            parsed_qt: dict[str, tuple[str, float]] = {}
            for line in r.text.strip().splitlines():
                parts = line.split("~")
                if len(parts) > 37:
                    amt_yuan = float(parts[37] or 0.0) * 1e4
                    raw_dt = str(parts[30] or "")[:8]
                    if len(raw_dt) == 8 and amt_yuan > 1e11:
                        ds = f"{raw_dt[:4]}-{raw_dt[4:6]}-{raw_dt[6:8]}"
                        key = "sh" if "sh000001" in parts[0] else ("sz" if "sz399001" in parts[0] else "")
                        if key:
                            parsed_qt[key] = (ds, amt_yuan)
            if "sh" in parsed_qt and "sz" in parsed_qt and parsed_qt["sh"][0] == parsed_qt["sz"][0]:
                ds = parsed_qt["sh"][0]
                sh_amt, sz_amt = parsed_qt["sh"][1], parsed_qt["sz"][1]
                out[ds] = {
                    "sh_amount": sh_amt,
                    "sz_amount": sz_amt,
                    "total_amount": sh_amt + sz_amt,
                    "advance_count": 0,
                    "decline_count": 0,
                    "source": "腾讯实盘两市",
                }
    except Exception:
        pass

    # 2. EastMoney daily kline (f57 is exact daily RMB turnover)
    try:
        sh_em: dict[str, float] = {}
        sz_em: dict[str, float] = {}
        with httpx.Client(trust_env=False, timeout=4.0, headers=_EM_HEADERS) as client:
            for secid, dest in (("1.000001", sh_em), ("0.399001", sz_em)):
                resp = client.get(
                    "https://push2his.eastmoney.com/api/qt/stock/kline/get",
                    params={
                        "secid": secid,
                        "fields1": "f1,f2,f3,f4,f5,f6",
                        "fields2": "f51,f52,f53,f54,f55,f56,f57",
                        "klt": "101",
                        "fqt": "0",
                        "lmt": "120",
                        "end": "20500101",
                    },
                )
                resp.raise_for_status()
                klines = ((resp.json() or {}).get("data") or {}).get("klines") or []
                for line in klines:
                    parts = str(line).split(",")
                    if len(parts) >= 7:
                        amt = float(parts[6] or 0.0)
                        if amt > 1e11:
                            dest[parts[0][:10]] = amt
        for dt_str, sh_amt in sh_em.items():
            sz_amt = sz_em.get(dt_str, 0.0)
            if sh_amt > 1e11 and sz_amt > 1e11 and dt_str not in out:
                out[dt_str] = {
                    "sh_amount": sh_amt,
                    "sz_amount": sz_amt,
                    "total_amount": sh_amt + sz_amt,
                    "advance_count": 0,
                    "decline_count": 0,
                    "source": "东财实盘两市",
                }
    except Exception:
        pass

    if out:
        latest_ds = max(out.keys())
        try:
            adv_sum = 0
            dec_sum = 0
            with httpx.Client(trust_env=False, timeout=3.5, headers=_EM_HEADERS) as client:
                resp = client.get(
                    "https://push2.eastmoney.com/api/qt/ulist.np/get",
                    params={
                        "fltt": "2",
                        "ut": "fa5fd1943c7b386f172d6893dbfba10b",
                        "secids": "1.000001,0.399106",
                        "fields": "f12,f14,f48,f104,f105,f106",
                    },
                )
                if resp.status_code == 200:
                    diff = ((resp.json() or {}).get("data") or {}).get("diff") or []
                    for row in diff:
                        adv_sum += int(row.get("f104") or 0)
                        dec_sum += int(row.get("f105") or 0)
            if adv_sum + dec_sum > 2000:
                out[latest_ds]["advance_count"] = adv_sum
                out[latest_ds]["decline_count"] = dec_sum
        except Exception:
            pass
        return out

    # 3. TDX fallback only if neither Tencent nor EastMoney responded and TDX is not skipped/in cooldown
    if skip_tdx or provider_registry.is_in_cooldown("ohlcv", "tdx"):
        return {}
    sh_map: dict[str, float] = {}
    sz_map: dict[str, float] = {}
    try:
        sh_p = parse_symbol("XSHG:000001")
        sz_p = parse_symbol("XSHE:399001")
        sh_df = _fetch_tdx_ohlcv(sh_p, 180)
        sz_df = _fetch_tdx_ohlcv(sz_p, 180)
        if not sh_df.empty and not sz_df.empty:
            for _, r in sh_df.iterrows():
                amt = float(r.get("amount") or 0.0)
                if amt > 1e11:
                    sh_map[pd.Timestamp(r["date"]).strftime("%Y-%m-%d")] = amt
            for _, r in sz_df.iterrows():
                amt = float(r.get("amount") or 0.0)
                if amt > 1e11:
                    sz_map[pd.Timestamp(r["date"]).strftime("%Y-%m-%d")] = amt
    except Exception:
        sh_map.clear()
        sz_map.clear()

    for dt_str, sh_amt in sh_map.items():
        sz_amt = sz_map.get(dt_str, 0.0)
        if sh_amt > 1e11 and sz_amt > 1e11:
            out[dt_str] = {
                "sh_amount": sh_amt,
                "sz_amount": sz_amt,
                "total_amount": sh_amt + sz_amt,
                "advance_count": 0,
                "decline_count": 0,
                "source": "通达信实盘两市",
            }
    return out


def _active_turnover_cache_ttl() -> float:
    now_cst = datetime.now(CST)
    if is_session(now_cst.date()):
        hhmm = now_cst.hour * 60 + now_cst.minute
        if (9 * 60 + 20) <= hhmm <= (15 * 60 + 20):
            return 120.0
    return 600.0


def get_market_turnover_map(
    sh_dates_closes: list[tuple[str, float]] | None = None,
    force_refresh: bool = False,
) -> dict[str, dict[str, Any]]:
    global _TURNOVER_CACHE_TS, _TURNOVER_CACHE_DATA
    now_ts = time.time()
    ttl = _active_turnover_cache_ttl()
    latest_sh_date = sh_dates_closes[-1][0] if sh_dates_closes else None

    with _TURNOVER_LOCK:
        if (
            not force_refresh
            and _TURNOVER_CACHE_DATA
            and (now_ts - _TURNOVER_CACHE_TS) < ttl
            and (not latest_sh_date or latest_sh_date in _TURNOVER_CACHE_DATA)
        ):
            return {k: dict(v) for k, v in _TURNOVER_CACHE_DATA.items()}

        merged = _load_turnover_rows_from_db()
        need_fetch = (
            force_refresh
            or not merged
            or (now_ts - _TURNOVER_CACHE_TS) >= ttl
            or (latest_sh_date is not None and latest_sh_date not in merged)
        )
        if need_fetch:
            dom: dict[str, dict[str, Any]] = {}
            tv: dict[str, dict[str, Any]] = {}
            with ThreadPoolExecutor(max_workers=2) as pool:
                f_dom = pool.submit(_fetch_domestic_index_turnover, True)
                f_tv = pool.submit(_fetch_tradingview_market_turnover, sh_dates_closes)
                try:
                    dom = f_dom.result(timeout=6.0) or {}
                except Exception:
                    dom = {}
                try:
                    tv = f_tv.result(timeout=9.0) or {}
                except Exception:
                    tv = {}
            if not dom and not tv:
                try:
                    dom = _fetch_domestic_index_turnover(skip_tdx=False)
                except Exception:
                    dom = {}

            fetched: dict[str, dict[str, Any]] = {}
            for dt_str in set(dom.keys()) | set(tv.keys()):
                d_rec = dom.get(dt_str) or {}
                t_rec = tv.get(dt_str) or {}
                ex_rec = merged.get(dt_str) or {}
                # Turnover: prefer domestic exchange figures if present, else TradingView sum
                turn_src = d_rec if float(d_rec.get("total_amount") or 0.0) > 1e11 else t_rec
                if float(turn_src.get("total_amount") or 0.0) <= 1e11:
                    continue
                adv_v = (
                    int(t_rec.get("advance_count") or 0)
                    if int(t_rec.get("advance_count") or 0) + int(t_rec.get("decline_count") or 0) > 0
                    else (
                        int(d_rec.get("advance_count") or 0)
                        if int(d_rec.get("advance_count") or 0) + int(d_rec.get("decline_count") or 0) > 0
                        else int(ex_rec.get("advance_count") or 0)
                    )
                )
                dec_v = (
                    int(t_rec.get("decline_count") or 0)
                    if int(t_rec.get("advance_count") or 0) + int(t_rec.get("decline_count") or 0) > 0
                    else (
                        int(d_rec.get("decline_count") or 0)
                        if int(d_rec.get("advance_count") or 0) + int(d_rec.get("decline_count") or 0) > 0
                        else int(ex_rec.get("decline_count") or 0)
                    )
                )
                use_tv_limits = int(t_rec.get("limit_up_count") or 0) + int(t_rec.get("limit_down_count") or 0) > 0
                lu_v = int(t_rec["limit_up_count"]) if use_tv_limits else int(ex_rec.get("limit_up_count") or 0)
                ld_v = int(t_rec["limit_down_count"]) if use_tv_limits else int(ex_rec.get("limit_down_count") or 0)

                combined: dict[str, Any] = {
                    "sh_amount": float(turn_src["sh_amount"]),
                    "sz_amount": float(turn_src["sz_amount"]),
                    "total_amount": float(turn_src["total_amount"]),
                    "advance_count": adv_v,
                    "decline_count": dec_v,
                    "limit_up_count": lu_v,
                    "limit_down_count": ld_v,
                    "source": str(turn_src.get("source") or ex_rec.get("source") or ""),
                }
                for opt_k in ("limit_up_nonst", "limit_up_st", "limit_down_nonst", "limit_down_st"):
                    if opt_k in t_rec:
                        combined[opt_k] = int(t_rec[opt_k])
                    elif opt_k in ex_rec:
                        combined[opt_k] = int(ex_rec[opt_k])
                for code_k in (
                    "limit_excluded_codes",
                    "limit_up_nonst_codes",
                    "limit_up_st_codes",
                    "limit_down_nonst_codes",
                    "limit_down_st_codes",
                ):
                    if code_k in t_rec:
                        combined[code_k] = list(t_rec[code_k])
                    elif code_k in ex_rec:
                        combined[code_k] = list(ex_rec[code_k])
                fetched[dt_str] = combined

            if fetched:
                _upsert_turnover_rows(fetched)
                for dt_str, rec in fetched.items():
                    merged[dt_str] = rec
            _TURNOVER_CACHE_TS = time.time()
            _TURNOVER_CACHE_DATA = merged

        return {k: dict(v) for k, v in (merged if need_fetch else _TURNOVER_CACHE_DATA).items()}


def _get_sz_index_vol_map() -> dict[str, float]:
    """Cached Yahoo 399001.SZ daily share volumes for calibrated SZSE historical estimation."""
    global _SZ_VOL_CACHE_TS, _SZ_VOL_CACHE_MAP
    now_ts = time.time()
    if _SZ_VOL_CACHE_MAP and (now_ts - _SZ_VOL_CACHE_TS) < 600.0:
        return _SZ_VOL_CACHE_MAP
    try:
        _, df_sz = _fetch_yfinance_ohlcv(parse_symbol("XSHE:399001"), lookback_days=260)
        if df_sz is not None and not df_sz.empty:
            vmap = {
                pd.Timestamp(r["date"]).strftime("%Y-%m-%d"): float(r["volume"] or 0.0)
                for _, r in df_sz.iterrows()
                if float(r.get("volume") or 0.0) > 0
            }
            if vmap:
                _SZ_VOL_CACHE_TS = now_ts
                _SZ_VOL_CACHE_MAP = vmap
                return _SZ_VOL_CACHE_MAP
    except Exception:
        pass
    return _SZ_VOL_CACHE_MAP


def enrich_index_bars_with_turnover(
    canonical_key: str,
    bars: list[dict[str, Any]],
    df: pd.DataFrame | None = None,
    force_refresh: bool = False,
) -> list[dict[str, Any]]:
    if not bars:
        return bars

    if canonical_key == "XSHG:000001":
        sh_dates_closes = [(str(b["date"]), float(b["close"])) for b in bars]
        sh_vol_by_date = {str(b["date"]): float(b.get("volume") or 0.0) for b in bars}
    else:
        sh_dates_closes = []
        sh_vol_by_date = {}
        try:
            _, _, sh_df = fetch_daily_ohlcv("XSHG:000001", lookback_days=max(20, len(bars)))
            if sh_df is not None and not sh_df.empty:
                for _, r in sh_df.iterrows():
                    ds = pd.Timestamp(r["date"]).strftime("%Y-%m-%d")
                    sh_dates_closes.append((ds, float(r["close"])))
                    sh_vol_by_date[ds] = float(r.get("volume") or 0.0)
        except Exception:
            pass

    exact_map = get_market_turnover_map(sh_dates_closes=sh_dates_closes, force_refresh=force_refresh)

    for b in bars:
        ds = str(b.get("date") or "")
        rec = exact_map.get(ds)
        if rec and float(rec.get("total_amount") or 0.0) > 1e11:
            sh_amt = round(float(rec["sh_amount"]), 0)
            sz_amt = round(float(rec["sz_amount"]), 0)
            tot_amt = round(float(rec["total_amount"]), 0)
            b["market_total_amount"] = tot_amt
            b["sh_amount"] = sh_amt
            b["sz_amount"] = sz_amt
            b["turnover_estimated"] = False
            b["turnover_source"] = rec.get("source") or "TradingView全A汇总"
            if canonical_key == "XSHG:000001":
                b["amount"] = sh_amt
            elif canonical_key == "XSHE:399001":
                b["amount"] = sz_amt

    # Calibrated historical backfill for older bars not yet in market_turnover_daily
    hist_vols = [v for b in bars[:-1] for v in [sh_vol_by_date.get(str(b.get("date") or ""), 0.0)] if v > 0]
    med_sh_vol = median(hist_vols) if hist_vols else 0.0
    if med_sh_vol > 0 and exact_map:
        sh_ratios: list[float] = []
        tot_ratios: list[float] = []
        for ds, rec in exact_map.items():
            v_sh = sh_vol_by_date.get(ds, 0.0)
            if (0.25 * med_sh_vol) <= v_sh <= (4.0 * med_sh_vol) and rec["sh_amount"] > 1e11:
                sh_ratios.append(float(rec["sh_amount"]) / v_sh)
                tot_ratios.append(float(rec["total_amount"]) / float(rec["sh_amount"]))
        if sh_ratios:
            sh_yuan_per_vol = median(sh_ratios)
            tot_to_sh = max(1.6, min(2.8, median(tot_ratios)))
            sz_vol_map = _get_sz_index_vol_map() if any(
                "market_total_amount" not in b for b in bars[-60:]
            ) else {}
            sz_hist_vols = [v for v in sz_vol_map.values() if v > 0]
            med_sz_vol = median(sz_hist_vols[:-1] if len(sz_hist_vols) > 2 else sz_hist_vols) if sz_hist_vols else 0.0
            sz_ratios = [
                float(rec["sz_amount"]) / sz_vol_map[ds]
                for ds, rec in exact_map.items()
                if ds in sz_vol_map and med_sz_vol > 0 and (0.25 * med_sz_vol) <= sz_vol_map[ds] <= (4.0 * med_sz_vol)
            ]
            sz_yuan_per_vol = median(sz_ratios) if sz_ratios else 0.0

            for b in bars:
                if "market_total_amount" in b:
                    continue
                ds = str(b.get("date") or "")
                v_sh = sh_vol_by_date.get(ds, 0.0)
                if not ((0.15 * med_sh_vol) <= v_sh <= (6.0 * med_sh_vol)):
                    continue
                sh_est = v_sh * sh_yuan_per_vol
                v_sz = sz_vol_map.get(ds, 0.0)
                if sz_yuan_per_vol > 0 and med_sz_vol > 0 and (0.15 * med_sz_vol) <= v_sz <= (6.0 * med_sz_vol):
                    sz_est = v_sz * sz_yuan_per_vol
                    if not ((0.75 * sh_est) <= sz_est <= (1.85 * sh_est)):
                        sz_est = sh_est * (tot_to_sh - 1.0)
                else:
                    sz_est = sh_est * (tot_to_sh - 1.0)
                tot_est = sh_est + sz_est
                if 3e11 <= tot_est <= 4.5e12:
                    b["sh_amount"] = round(sh_est, 0)
                    b["sz_amount"] = round(sz_est, 0)
                    b["market_total_amount"] = round(tot_est, 0)
                    b["turnover_estimated"] = True
                    b["turnover_source"] = "量能锚定估算"
                    if canonical_key == "XSHG:000001":
                        b["amount"] = b["sh_amount"]
                    elif canonical_key == "XSHE:399001":
                        b["amount"] = b["sz_amount"]

    return bars


def get_latest_market_turnover_snapshot(
    force_refresh: bool = False,
    sh_dates_closes: list[tuple[str, float]] | None = None,
) -> dict[str, Any] | None:
    if sh_dates_closes is None:
        sh_dates_closes = []
        now_ts = time.time()
        # Reuse warm OHLCV cache first to avoid duplicate 10s cold network fetches
        for (c_sym, _c_lb), entry in list(_OHLCV_CACHE.items()):
            if c_sym == "XSHG:000001" and (now_ts - entry[0]) < 600.0:
                c_df = entry[3]
                if c_df is not None and not c_df.empty:
                    sh_dates_closes = [
                        (pd.Timestamp(r["date"]).strftime("%Y-%m-%d"), float(r["close"]))
                        for _, r in c_df.tail(15).iterrows()
                    ]
                    break
        if not sh_dates_closes:
            try:
                _, _, sh_df = fetch_daily_ohlcv("XSHG:000001", lookback_days=10)
                if sh_df is not None and not sh_df.empty:
                    sh_dates_closes = [
                        (pd.Timestamp(r["date"]).strftime("%Y-%m-%d"), float(r["close"]))
                        for _, r in sh_df.iterrows()
                    ]
            except Exception:
                pass
    tmap = get_market_turnover_map(sh_dates_closes=sh_dates_closes, force_refresh=force_refresh)
    if not tmap:
        return None
    dates = sorted(tmap.keys())
    latest_dt = dates[-1]
    rec = dict(tmap[latest_dt])
    rec["trade_date"] = latest_dt
    prev_dates = dates[-6:-1]
    if prev_dates:
        ma_prev = sum(float(tmap[d]["total_amount"]) for d in prev_dates) / len(prev_dates)
        rec["turnover_ma5_ratio"] = round(float(rec["total_amount"]) / ma_prev, 3) if ma_prev > 0 else 1.0
    else:
        rec["turnover_ma5_ratio"] = 1.0
    return rec
