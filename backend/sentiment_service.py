from __future__ import annotations

import json
import math
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait as wait_futures
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pandas as pd

from .trading_calendar import latest_session
from .config import DATA_DIR, DB_PATH, OHLCV_CACHE_DIR
from .market_data import (
    _EM_HEADERS,
    fetch_daily_ohlcv,
    get_latest_market_turnover_snapshot,
    parse_symbol,
)

CST = timezone(timedelta(hours=8))
_AK_GUARD_LOCK = threading.Lock()
_AK_INFLIGHT: set[str] = set()
_AK_COOLDOWN_UNTIL: dict[str, float] = {}
_AK_TIMEOUT_COOLDOWN_SEC = 600.0


def _submit_ak_guarded(pool: ThreadPoolExecutor, key: str, fn):
    """Submit a heavy paginated akshare call only if not already in-flight or cooled down."""
    now_mono = time.monotonic()
    with _AK_GUARD_LOCK:
        if key in _AK_INFLIGHT or now_mono < _AK_COOLDOWN_UNTIL.get(key, 0.0):
            return None
        _AK_INFLIGHT.add(key)

    def _runner():
        try:
            return fn()
        except Exception:
            return None
        finally:
            with _AK_GUARD_LOCK:
                _AK_INFLIGHT.discard(key)

    return pool.submit(_runner)

SECTOR_ETF_PROXIES: list[tuple[str, str]] = [
    ("XSHG:512480", "半导体芯片"),
    ("XSHG:515880", "通信光模块"),
    ("XSHE:159819", "人工智能"),
    ("XSHG:515030", "新能源车"),
    ("XSHG:512880", "券商金融"),
    ("XSHG:512800", "银行高股息"),
    ("XSHG:510880", "红利价值"),
    ("XSHG:512010", "医药医疗"),
    ("XSHG:512660", "军工航天"),
    ("XSHE:159928", "消费白酒"),
    ("XSHG:518880", "黄金避险"),
    ("XSHE:159915", "创业板成长"),
]


def _connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def init_sentiment_db() -> None:
    with _connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS market_sentiment_daily (
                trade_date TEXT PRIMARY KEY,
                fetched_at TEXT NOT NULL,
                data_source TEXT NOT NULL,
                limit_up_count INTEGER NOT NULL DEFAULT 0,
                limit_down_count INTEGER NOT NULL DEFAULT 0,
                broken_board_count INTEGER NOT NULL DEFAULT 0,
                broken_rate_pct REAL NOT NULL DEFAULT 0.0,
                max_lbc INTEGER NOT NULL DEFAULT 0,
                advance_count INTEGER NOT NULL DEFAULT 0,
                decline_count INTEGER NOT NULL DEFAULT 0,
                advance_ratio_pct REAL NOT NULL DEFAULT 50.0,
                total_turnover_yi REAL NOT NULL DEFAULT 0.0,
                turnover_ma5_ratio REAL NOT NULL DEFAULT 1.0,
                sentiment_score REAL NOT NULL DEFAULT 50.0,
                cycle_stage TEXT NOT NULL DEFAULT '修复启动',
                lbc_ladder_json TEXT NOT NULL DEFAULT '[]',
                top_sectors_json TEXT NOT NULL DEFAULT '[]',
                bottom_sectors_json TEXT NOT NULL DEFAULT '[]',
                capital_flow_score REAL NOT NULL DEFAULT 0.0,
                sentiment_norm_score REAL NOT NULL DEFAULT 0.0,
                limit_up_st INTEGER NOT NULL DEFAULT 0,
                limit_down_st INTEGER NOT NULL DEFAULT 0,
                note TEXT
            )
            """
        )
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(market_sentiment_daily)").fetchall()}
        if "limit_up_st" not in cols:
            conn.execute("ALTER TABLE market_sentiment_daily ADD COLUMN limit_up_st INTEGER NOT NULL DEFAULT 0")
        if "limit_down_st" not in cols:
            conn.execute("ALTER TABLE market_sentiment_daily ADD COLUMN limit_down_st INTEGER NOT NULL DEFAULT 0")
        if "limits_reconciled" not in cols:
            conn.execute("ALTER TABLE market_sentiment_daily ADD COLUMN limits_reconciled INTEGER NOT NULL DEFAULT 0")
        conn.commit()


def _recent_trade_date_str() -> str:
    return latest_session(datetime.now(CST)).isoformat()


def _classify_sentiment_cycle(
    *,
    limit_up_count: int,
    limit_down_count: int,
    broken_rate_pct: float,
    max_lbc: int,
    advance_ratio_pct: float,
    turnover_ma5_ratio: float,
) -> tuple[float, str, float, float]:
    # 1. Capital flow / incremental volume score in [-1, 1]
    vol_impulse = math.tanh((turnover_ma5_ratio - 1.0) * 2.6)
    breadth_impulse = math.tanh((advance_ratio_pct - 50.0) / 22.0)
    capital_flow_score = round(max(-1.0, min(1.0, 0.72 * vol_impulse + 0.28 * breadth_impulse)), 4)

    # 2. Sentiment temperature score in [0, 100]
    lu_part = min(30.0, limit_up_count * 0.36)
    ld_penalty = min(28.0, limit_down_count * 0.9)
    lbc_part = min(18.0, max_lbc * 2.6)
    breadth_part = max(0.0, min(32.0, advance_ratio_pct * 0.36))
    broken_penalty = max(0.0, (broken_rate_pct - 26.0) * 0.45)
    vol_bonus = max(-8.0, min(10.0, (turnover_ma5_ratio - 1.0) * 25.0))

    raw_temp = 20.0 + lu_part - ld_penalty + lbc_part + breadth_part - broken_penalty + vol_bonus
    sentiment_score = round(max(0.0, min(100.0, raw_temp)), 1)

    if sentiment_score < 28.0 or (limit_down_count > limit_up_count and advance_ratio_pct < 32.0):
        cycle_stage = "冰点期"
    elif sentiment_score < 48.0:
        cycle_stage = "退潮分歧" if broken_rate_pct >= 38.0 or limit_down_count >= 20 else "修复启动"
    elif sentiment_score < 72.0:
        cycle_stage = "主升发酵"
    elif broken_rate_pct >= 38.0:
        cycle_stage = "退潮分歧"
    else:
        cycle_stage = "情绪高潮"

    # Normalized sentiment signal in [-1, 1]; apply slight overheat damping above 85
    norm = (sentiment_score - 50.0) / 38.0
    if sentiment_score > 85.0 and broken_rate_pct > 32.0:
        norm -= (sentiment_score - 85.0) * 0.03
    sentiment_norm_score = round(max(-1.0, min(1.0, norm)), 4)
    return sentiment_score, cycle_stage, capital_flow_score, sentiment_norm_score


def _safe_call(fn):
    try:
        return fn()
    except Exception:
        return None


def _is_non_limit_symbol(code: str, name: str = "") -> bool:
    """Return True if symbol is B-share (200/900), invalid code, or unrestricted IPO (N/C prefix)."""
    c = (code or "").strip()
    if len(c) != 6 or not c.isdigit() or c.startswith(("200", "900")):
        return True
    upper_name = (name or "").strip().upper()
    if upper_name.startswith(("N", "C")):
        return True
    return False


def _is_st_exact_limit_hit(
    code: str, last_px: float, prev_close: float, name: str = ""
) -> tuple[bool, bool]:
    """Check whether an A-share stock is locked at exact tick-rounded limit price (2026-07-06: mainboard ST = +/-10%)."""
    if last_px <= 0 or prev_close <= 0 or _is_non_limit_symbol(code, name):
        return False, False
    if code.startswith(("300", "301", "688", "689")):
        pct_cap = 0.20
    elif code.startswith(("8", "43", "920")):
        pct_cap = 0.30
    else:
        pct_cap = 0.10
    limit_up_px = round(prev_close * (1.0 + pct_cap) + 1e-9, 2)
    limit_dn_px = round(prev_close * (1.0 - pct_cap) + 1e-9, 2)
    return last_px >= limit_up_px - 1e-6, last_px <= limit_dn_px + 1e-6


def _is_st_limit_hit(code: str, name: str, chg_pct: float) -> tuple[bool, bool, bool]:
    """Return (is_st, is_limit_up, is_limit_down) with A-share 2026-07-06 board rules (+/-10% mainboard incl. ST, +/-20% 300/688, +/-30% BSE)."""
    upper_name = (name or "").strip().upper()
    is_st = "ST" in upper_name
    if _is_non_limit_symbol(code, name):
        return is_st, False, False
    is_20pct = code.startswith(("300", "301", "688", "689"))
    is_30pct = code.startswith(("8", "43", "920"))
    thr = 19.7 if is_20pct else (29.5 if is_30pct else 9.85)
    return is_st, chg_pct >= thr, chg_pct <= -thr


def _fetch_em_topic_pool_direct(
    endpoint: str, ymd: str, sort_expr: str = "fbt:asc"
) -> pd.DataFrame | None:
    """Fetch EastMoney limit-up / broken / limit-down pool bypassing system proxy."""
    try:
        with httpx.Client(trust_env=False, timeout=5.0, headers=_EM_HEADERS) as client:
            resp = client.get(
                f"https://push2ex.eastmoney.com/Topic/{endpoint}",
                params={
                    "ut": "7eea3edcaed734bea9cbfc24409ed989",
                    "dpt": "wz.ztzt",
                    "Pageindex": "0",
                    "pagesize": "500",
                    "sort": sort_expr,
                    "date": ymd,
                },
            )
            resp.raise_for_status()
            payload = resp.json() or {}
    except Exception:
        return None

    data = payload.get("data")
    if not isinstance(data, dict):
        return None

    pool = data.get("pool")
    if not isinstance(pool, list) or int(data.get("tc") or 0) > len(pool):
        return None

    rows = []
    for item in pool:
        rows.append(
            {
                "代码": str(item.get("c") or "").strip(),
                "名称": str(item.get("n") or "").strip(),
                "连板数": int(item.get("lbc") or 1),
                "所属行业": str(item.get("hybk") or "").strip(),
            }
        )
    return pd.DataFrame(rows, columns=["代码", "名称", "连板数", "所属行业"])


def _fetch_em_pool_with_fallback(
    endpoint: str, ymd: str, ak_fn, sort_expr: str = "fbt:asc"
) -> pd.DataFrame | None:
    df = _fetch_em_topic_pool_direct(endpoint, ymd, sort_expr=sort_expr)
    if df is not None:
        return df
    return _safe_call(lambda: ak_fn(date=ymd))


def _fetch_em_st_and_breadth_direct() -> dict[str, Any] | None:
    """Domestic-direct ST board (b:BK0511) exact limit scan + full-market breadth + non-ST backup."""
    res: dict[str, Any] = {
        "lu_nonst": 0,
        "lu_st": 0,
        "ld_nonst": 0,
        "ld_st": 0,
        "has_st_exact": False,
        "has_limits": False,
        "advance_count": 0,
        "decline_count": 0,
        "total_amount": 0.0,
    }
    try:
        with httpx.Client(trust_env=False, timeout=4.5, headers=_EM_HEADERS) as client:
            # 1. Dedicated EastMoney ST board (fs=b:BK0511, all ~140 ST stocks in one call)
            st_lu_fb = 0
            st_ld_fb = 0
            try:
                st_resp = client.get(
                    "https://push2.eastmoney.com/api/qt/clist/get",
                    params={
                        "pn": "1",
                        "pz": "300",
                        "po": "1",
                        "np": "1",
                        "fltt": "2",
                        "invt": "2",
                        "fid": "f3",
                        "fs": "b:BK0511",
                        "fields": "f12,f14,f2,f3,f18",
                    },
                )
                st_resp.raise_for_status()
                st_diff = ((st_resp.json() or {}).get("data") or {}).get("diff") or []
                if isinstance(st_diff, list) and st_diff:
                    lu_st_exact = 0
                    ld_st_exact = 0
                    for row in st_diff:
                        code = str(row.get("f12") or "").strip()
                        name = str(row.get("f14") or "").strip()
                        raw_last = row.get("f2")
                        raw_prev = row.get("f18")
                        if not code or raw_last in (None, "-") or raw_prev in (None, "-"):
                            continue
                        last_px = float(raw_last)
                        prev_close = float(raw_prev)
                        if not (math.isfinite(last_px) and math.isfinite(prev_close)):
                            continue
                        hit_up, hit_dn = _is_st_exact_limit_hit(code, last_px, prev_close, name=name)
                        if hit_up:
                            lu_st_exact += 1
                        elif hit_dn:
                            ld_st_exact += 1
                    res["lu_st"] = lu_st_exact
                    res["ld_st"] = ld_st_exact
                    res["has_st_exact"] = True
                    res["has_limits"] = True
            except Exception:
                pass

            # 2. Top-200 non-ST backup (+ ST fallback only if BK0511 failed)
            for po in ("1", "0"):
                try:
                    resp = client.get(
                        "https://push2.eastmoney.com/api/qt/clist/get",
                        params={
                            "pn": "1",
                            "pz": "200",
                            "po": po,
                            "np": "1",
                            "fltt": "2",
                            "invt": "2",
                            "fid": "f3",
                            "fs": "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23",
                            "fields": "f12,f14,f2,f3,f18",
                        },
                    )
                    resp.raise_for_status()
                    diff = ((resp.json() or {}).get("data") or {}).get("diff") or []
                    for row in diff:
                        code = str(row.get("f12") or "").strip()
                        name = str(row.get("f14") or "").strip()
                        raw_chg = row.get("f3")
                        if not code or raw_chg in (None, "-"):
                            continue
                        chg = float(raw_chg)
                        if not math.isfinite(chg):
                            continue
                        is_st, hit_up, hit_dn = _is_st_limit_hit(code, name, chg)
                        raw_last, raw_prev = row.get("f2"), row.get("f18")
                        if raw_last not in (None, "-") and raw_prev not in (None, "-"):
                            try:
                                lpx, ppx = float(raw_last), float(raw_prev)
                                if lpx > 0 and ppx > 0:
                                    hit_up, hit_dn = _is_st_exact_limit_hit(code, lpx, ppx, name=name)
                            except Exception:
                                pass
                        if po == "1" and hit_up:
                            if is_st:
                                st_lu_fb += 1
                            else:
                                res["lu_nonst"] += 1
                        elif po == "0" and hit_dn:
                            if is_st:
                                st_ld_fb += 1
                            else:
                                res["ld_nonst"] += 1
                    res["has_limits"] = True
                except Exception:
                    continue

            if not res["has_st_exact"]:
                res["lu_st"] = st_lu_fb
                res["ld_st"] = st_ld_fb

            # 3. Full-market breadth (1.000001 all SSE + 0.399106 all SZSE) with ut token
            adv_sum = 0
            dec_sum = 0
            amt_sum = 0.0
            try:
                u_resp = client.get(
                    "https://push2.eastmoney.com/api/qt/ulist.np/get",
                    params={
                        "fltt": "2",
                        "ut": "fa5fd1943c7b386f172d6893dbfba10b",
                        "secids": "1.000001,0.399106",
                        "fields": "f12,f14,f48,f104,f105,f106",
                    },
                )
                if u_resp.status_code == 200:
                    udiff = ((u_resp.json() or {}).get("data") or {}).get("diff") or []
                    for row in udiff:
                        adv_sum += int(row.get("f104") or 0)
                        dec_sum += int(row.get("f105") or 0)
                        amt_sum += float(row.get("f48") or 0.0)
            except Exception:
                pass

            if adv_sum + dec_sum == 0:
                for secid in ("1.000001", "0.399106"):
                    try:
                        idx_resp = client.get(
                            "https://push2.eastmoney.com/api/qt/stock/get",
                            params={
                                "ut": "fa5fd1943c7b386f172d6893dbfba10b",
                                "secid": secid,
                                "fields": "f43,f48,f104,f105,f106",
                            },
                        )
                        if idx_resp.status_code == 200:
                            idata = (idx_resp.json() or {}).get("data") or {}
                            adv_sum += int(idata.get("f104") or 0)
                            dec_sum += int(idata.get("f105") or 0)
                            amt_sum += float(idata.get("f48") or 0.0)
                    except Exception:
                        continue

            res["advance_count"] = adv_sum
            res["decline_count"] = dec_sum
            res["total_amount"] = amt_sum
        return res if (res["has_limits"] or adv_sum + dec_sum > 0) else None
    except Exception:
        return res if res["has_limits"] else None


def _fetch_sina_limits_direct() -> dict[str, Any] | None:
    """Pure-domestic Sina A-share gainers/losers top-200 scan for ST + non-ST limit counts."""
    url = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData"
    headers = {
        "User-Agent": _EM_HEADERS["User-Agent"],
        "Referer": "https://vip.stock.finance.sina.com.cn/",
    }
    lu_nonst = 0
    lu_st = 0
    ld_nonst = 0
    ld_st = 0
    parsed_any = False

    def _scan_side(asc_flag: str) -> tuple[int, int, bool]:
        nonst_cnt = 0
        st_cnt = 0
        ok = False
        seen_codes: set[str] = set()
        with httpx.Client(trust_env=False, timeout=4.5, headers=headers) as client:
            for page in ("1", "2"):
                try:
                    resp = client.get(
                        url,
                        params={
                            "page": page,
                            "num": "100",
                            "sort": "changepercent",
                            "asc": asc_flag,
                            "node": "hs_a",
                            "symbol": "",
                            "_s_r_a": "page",
                        },
                    )
                    resp.raise_for_status()
                    rows = resp.json()
                    if not isinstance(rows, list):
                        continue
                    ok = True
                    for r in rows:
                        code = str(r.get("code") or "").strip()
                        name = str(r.get("name") or "").strip()
                        raw_chg = r.get("changepercent")
                        if not code or code in seen_codes or raw_chg in (None, ""):
                            continue
                        seen_codes.add(code)
                        chg = float(raw_chg)
                        if not math.isfinite(chg):
                            continue
                        is_st, hit_up, hit_dn = _is_st_limit_hit(code, name, chg)
                        try:
                            tr_px = float(r.get("trade") or 0.0)
                            st_px = float(r.get("settlement") or 0.0)
                            if tr_px > 0 and st_px > 0:
                                hit_up, hit_dn = _is_st_exact_limit_hit(code, tr_px, st_px, name=name)
                        except Exception:
                            pass
                        if asc_flag == "0" and hit_up:
                            if is_st:
                                st_cnt += 1
                            else:
                                nonst_cnt += 1
                        elif asc_flag == "1" and hit_dn:
                            if is_st:
                                st_cnt += 1
                            else:
                                nonst_cnt += 1
                except Exception:
                    continue
        return nonst_cnt, st_cnt, ok

    lu_nonst, lu_st, ok_up = _scan_side("0")
    ld_nonst, ld_st, ok_dn = _scan_side("1")
    parsed_any = ok_up or ok_dn
    if not parsed_any:
        return None
    return {
        "lu_nonst": lu_nonst,
        "lu_st": lu_st,
        "ld_nonst": ld_nonst,
        "ld_st": ld_st,
        "has_limits": True,
    }


def _read_local_cache_df(sym: str) -> pd.DataFrame | None:
    try:
        p = parse_symbol(sym)
        fname = f"{p.canonical_key.replace(':', '_')}.csv"
        for cache_dir in (OHLCV_CACHE_DIR, DATA_DIR / "quant_cache"):
            cache_file = cache_dir / fname
            if cache_file.exists():
                df = pd.read_csv(cache_file)
                if not df.empty and "close" in df.columns:
                    return df
    except Exception:
        pass
    return None


def _compute_index_turnover_metrics() -> tuple[float, float, float]:
    """Return (total_turnover_yi, turnover_ma5_ratio, avg_index_chg_pct)."""
    turnovers_yi: list[float] = []
    ratios: list[float] = []
    chgs: list[float] = []
    for sym in ("XSHG:000001", "XSHE:159915"):
        try:
            _, _, df = fetch_daily_ohlcv(sym, lookback_days=25)
            if len(df) >= 6:
                amt = pd.to_numeric(df["amount"], errors="coerce").fillna(0.0)
                last_amt = float(amt.iloc[-1])
                ma5_amt = float(amt.iloc[-6:-1].mean())
                if last_amt > 0:
                    turnovers_yi.append(last_amt / 1e8)
                if ma5_amt > 0 and last_amt > 0:
                    ratios.append(last_amt / ma5_amt)
                c1 = float(df["close"].iloc[-1])
                c0 = float(df["close"].iloc[-2])
                if c0 > 0:
                    chgs.append((c1 / c0 - 1.0) * 100.0)
        except Exception:
            continue
    tot_yi = round(sum(turnovers_yi), 1) if turnovers_yi else 0.0
    if tot_yi > 50000.0:
        tot_yi = 0.0
    ratio = round(sum(ratios) / len(ratios), 3) if ratios else 1.0
    avg_chg = round(sum(chgs) / len(chgs), 2) if chgs else 0.0
    return tot_yi, ratio, avg_chg


def _proxy_item_from_df(sym: str, label: str, name: str, df: pd.DataFrame | None) -> dict[str, Any] | None:
    if df is not None and len(df) >= 2:
        c1 = float(df["close"].iloc[-1])
        c0 = float(df["close"].iloc[-2])
        pct = round((c1 / c0 - 1.0) * 100.0, 2) if c0 > 0 else 0.0
        return {"name": label, "symbol": sym, "change_pct": pct, "leader": name}
    return None


def _fetch_one_etf_proxy(item: tuple[str, str], target_date: str | None = None) -> dict[str, Any] | None:
    sym, label = item
    df = _read_local_cache_df(sym)
    name = label
    last_cached = ""
    if df is not None and not df.empty and "date" in df.columns:
        last_cached = str(df["date"].iloc[-1])[:10]
    if df is None or (target_date and last_cached < target_date):
        try:
            _, fetched_name, live_df = fetch_daily_ohlcv(sym, lookback_days=15)
            if live_df is not None and not live_df.empty:
                df = live_df
                name = fetched_name or label
        except Exception:
            pass
    return _proxy_item_from_df(sym, label, name, df)


def _fetch_sector_etf_proxies(
    target_date: str | None = None,
    *,
    allow_live_fetch: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    items_by_sym: dict[str, dict[str, Any]] = {}
    if allow_live_fetch:
        pool = ThreadPoolExecutor(max_workers=6)
        futs = [pool.submit(_fetch_one_etf_proxy, item, target_date) for item in SECTOR_ETF_PROXIES]
        done, _ = wait_futures(futs, timeout=4.5)
        for f in done:
            try:
                res = f.result()
                if res:
                    items_by_sym[res["symbol"]] = res
            except Exception:
                continue
        pool.shutdown(wait=False, cancel_futures=True)

    # Immediate local cache fallback for any symbol not resolved by live fetch (e.g. offline/timeout)
    for sym, label in SECTOR_ETF_PROXIES:
        if sym in items_by_sym:
            continue
        cached = _proxy_item_from_df(sym, label, label, _read_local_cache_df(sym))
        if cached:
            items_by_sym[sym] = cached

    items = sorted(items_by_sym.values(), key=lambda x: x["change_pct"], reverse=True)
    bottom = list(reversed(items[-4:])) if len(items) >= 4 else list(reversed(items))
    return items[:5], bottom


def _row_to_dict(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    d = dict(row)
    for k, target in (
        ("lbc_ladder_json", "lbc_ladder"),
        ("top_sectors_json", "top_sectors"),
        ("bottom_sectors_json", "bottom_sectors"),
    ):
        try:
            d[target] = json.loads(d.pop(k, "[]") or "[]")
        except Exception:
            d[target] = []
    lu = int(d.get("limit_up_count") or 0)
    ld = int(d.get("limit_down_count") or 0)
    lu_st = int(d.get("limit_up_st") or 0)
    ld_st = int(d.get("limit_down_st") or 0)
    # Legacy rows persisted ex-ST totals. Normalize once on read, without rewriting history.
    if str(d.get("note") or "").startswith("非ST主口径"):
        lu += lu_st
        ld += ld_st
        d["limit_up_count"], d["limit_down_count"] = lu, ld
        d["note"] = "旧版分项合计，尚未按代码交叉核对"
    d["limit_up_st"] = lu_st
    d["limit_down_st"] = ld_st
    d["limit_up_nonst"] = max(0, lu - lu_st)
    d["limit_down_nonst"] = max(0, ld - ld_st)
    d["limit_up_all"] = lu
    d["limit_down_all"] = ld
    return d


def _code_set(values) -> set[str]:
    """Normalize numeric codes without admitting nulls, malformed strings or ticker suffixes."""
    codes = set()
    for value in values:
        raw = str(value).strip().removesuffix(".0")
        if raw.isascii() and raw.isdigit() and len(raw) <= 6 and int(raw):
            codes.add(raw.zfill(6))
    return codes


class LimitsUnavailable(RuntimeError):
    """No observed limit totals and no same-day record to fall back on."""


def _beijing_limits(day):
    """Use quoted exchange price bands. Turnover and the SH/SZ breadth stay separate."""
    from . import board_service
    from .data_providers import provider_registry
    if not provider_registry.available_ohlcv("tencent"):
        return None
    symbols = sorted({key for board in board_service._catalog().get("boards", {}).values()
                      for key in board.get("members", []) if key.startswith("bj") and len(key)==8})
    if not symbols:
        return None
    quotes = {}
    with httpx.Client(trust_env=False,timeout=2.5,headers={"User-Agent":_EM_HEADERS["User-Agent"]}) as client:
        for start in range(0,len(symbols),80):
            batch = board_service._batch(client,symbols[start:start+80])
            if not batch:
                return None
            quotes.update(batch)
    result = {f"limit_{side}_{kind}_codes":[] for side in ("up","down") for kind in ("st","nonst")}
    covered = 0
    for key,q in quotes.items():
        code, name = key[2:],q["name"]
        if not q["quoted_at"].startswith(day+"T") or q.get("volume") is None:
            continue
        if q["volume"] <= 0 or _is_non_limit_symbol(code,name):
            covered += 1
            continue
        upper, lower = q.get("limit_up"),q.get("limit_down")
        if not upper or not lower or not 0 < lower < q["previous"] < upper:
            continue
        covered += 1
        kind = "st" if "ST" in name.upper() else "nonst"
        for side,price in (("up",upper),("down",lower)):
            if abs(q["price"]-price)<1e-6:
                result[f"limit_{side}_{kind}_codes"].append(code)
    if covered < len(symbols)*.98:
        return None
    return dict(codes=result,covered=covered,total=len(symbols))


def _current_pool(frame, excluded):
    if not excluded or not isinstance(frame,pd.DataFrame) or "代码" not in frame:
        return frame
    return frame.loc[~frame["代码"].map(lambda v:bool(_code_set([v]) & excluded))].copy()


def _include_beijing(snapshot, bj):
    # Preserve missing/partial SH/SZ lists as unverified; never promote a BJ-only scan.
    result = dict(snapshot)
    if bj:
        for key, values in bj["codes"].items():
            old = result.get(key)
            count_key = key.removesuffix("_codes")
            if isinstance(old,list) and len(_code_set(old)) == result.get(count_key,len(_code_set(old))):
                result[key] = sorted(_code_set(old) | set(values))
                result[count_key] = len(result[key])
    return result


def _limit_side(pool_df, snapshot, fallback, side: str) -> tuple[int | None, int, bool]:
    """Reconcile a single direction. Only combine code lists from the requested day."""
    prefix = f"limit_{side}"
    short = "lu" if side == "up" else "ld"
    pool_ok = isinstance(pool_df, pd.DataFrame) and "代码" in pool_df
    pool = _code_set(pool_df["代码"]) if pool_ok else set()
    pool_ok = pool_ok and len(pool) == len(pool_df["代码"].unique())
    ns = _code_set(snapshot.get(f"{prefix}_nonst_codes") or [])
    st = _code_set(snapshot.get(f"{prefix}_st_codes") or [])
    # Zero is a valid result only if the scanner actually supplied both lists.
    complete = all(
        isinstance(snapshot.get(f"{prefix}_{kind}_codes"), list)
        and len(codes) == snapshot.get(f"{prefix}_{kind}", len(codes))
        for kind, codes in (("nonst", ns), ("st", st))
    )
    if complete:
        return len(pool | ns | st), len(st), pool_ok

    # Aggregate scans have no identities. Never sum overlapping estimates.
    def estimate(kind: str, codes: set[str]) -> int | None:
        options = [len(codes)] if codes else []
        for value in [snapshot.get(f"{prefix}_{kind}"), *(s.get(f"{short}_{kind}") for s in fallback)]:
            if value is not None:
                options.append(int(value))
        return max(options, default=None)

    ns_count = estimate("nonst", (pool | ns) - st)
    st_count = estimate("st", st) or 0
    if pool_ok and ns_count is None:
        ns_count = 0
    if ns_count is None:
        # Turnover-only records carry placeholder zeroes, unlike explicit empty lists.
        total = snapshot.get(f"{prefix}_count")
        return (total if total else None), st_count, False
    return ns_count + st_count, st_count, False


def _has_closing_union(row: dict[str, Any] | None) -> bool:
    if not row or not row.get("limits_reconciled"):
        return False
    close = datetime.fromisoformat(f"{row['trade_date']}T15:05:00+08:00")
    return datetime.fromisoformat(row["fetched_at"]).astimezone(CST) >= close


def fetch_and_save_daily_sentiment(
    trade_date: str | None = None, force_refresh: bool = False
) -> dict[str, Any]:
    init_sentiment_db()
    target_date = trade_date or _recent_trade_date_str()
    prev_row: dict[str, Any] | None = None
    with _connect() as conn:
        existing = conn.execute(
            "SELECT * FROM market_sentiment_daily WHERE trade_date = ?", (target_date,)
        ).fetchone()
    if existing:
        prev_row = _row_to_dict(existing)
        if not force_refresh and (prev_row["limits_reconciled"] or target_date != _recent_trade_date_str()):
            return prev_row

    ymd = target_date.replace("-", "")
    is_latest_day = target_date == _recent_trade_date_str()
    sources: list[str] = []

    os.environ.setdefault("TQDM_DISABLE", "1")
    import akshare as ak
    pool = ThreadPoolExecutor(max_workers=9)
    f_zt = pool.submit(_fetch_em_pool_with_fallback, "getTopicZTPool", ymd, ak.stock_zt_pool_em, "fbt:asc")
    f_zb = pool.submit(_fetch_em_pool_with_fallback, "getTopicZBGCPool", ymd, ak.stock_zt_pool_zbgc_em, "fbt:asc")
    f_dt = pool.submit(_fetch_em_pool_with_fallback, "getTopicDTPool", ymd, ak.stock_zt_pool_dtgc_em, "fund:asc")
    f_em_st = pool.submit(_fetch_em_st_and_breadth_direct) if is_latest_day else None
    f_sina = pool.submit(_fetch_sina_limits_direct) if is_latest_day else None
    f_bj = pool.submit(_beijing_limits, target_date) if is_latest_day else None
    f_sec = _submit_ak_guarded(pool, "concept_em", ak.stock_board_concept_name_em)
    f_ind = _submit_ak_guarded(pool, "industry_em", ak.stock_board_industry_name_em)
    f_spot = _submit_ak_guarded(pool, "spot_em", ak.stock_zh_a_spot_em)
    f_idx = pool.submit(_compute_index_turnover_metrics)

    wait_list = [f for f in (f_zt, f_zb, f_dt, f_em_st, f_sina, f_bj, f_sec, f_ind, f_spot, f_idx) if f is not None]
    done, _ = wait_futures(wait_list, timeout=8.5)
    with _AK_GUARD_LOCK:
        for ak_key, ak_fut in (("concept_em", f_sec), ("industry_em", f_ind), ("spot_em", f_spot)):
            if ak_fut is not None and ak_fut not in done:
                _AK_COOLDOWN_UNTIL[ak_key] = time.monotonic() + _AK_TIMEOUT_COOLDOWN_SEC

    def _get_done(fut, default=None):
        if fut is not None and fut in done:
            try:
                return fut.result()
            except Exception:
                return default
        return default

    zt_df = _get_done(f_zt)
    zb_df = _get_done(f_zb)
    dt_df = _get_done(f_dt)
    em_direct = _get_done(f_em_st)
    sina_direct = _get_done(f_sina)
    bj = _get_done(f_bj)
    sec_df = _get_done(f_sec)
    ind_df = _get_done(f_ind)
    spot_df = _get_done(f_spot)
    tot_yi, turnover_ma5_ratio, avg_idx_chg = _get_done(f_idx, (0.0, 1.0, 0.0)) or (0.0, 1.0, 0.0)
    pool.shutdown(wait=False, cancel_futures=True)

    # Always cross-check the latest trade date, even when all domestic feeds responded.
    tv_snap = _safe_call(lambda: get_latest_market_turnover_snapshot(force_refresh=force_refresh)) if is_latest_day else None

    tv_same_day = isinstance(tv_snap, dict) and str(tv_snap.get("trade_date") or "") == target_date
    excluded = _code_set(tv_snap.get("limit_excluded_codes", [])) if tv_same_day else set()
    zt_df, dt_df, zb_df = (_current_pool(df, excluded) for df in (zt_df, dt_df, zb_df))
    broken_count = int(len(zb_df)) if isinstance(zb_df, pd.DataFrame) and not zb_df.empty else 0

    if isinstance(zt_df, pd.DataFrame) or isinstance(zb_df, pd.DataFrame) or isinstance(dt_df, pd.DataFrame):
        sources.append("东方财富涨跌停池")

    # Consecutive board ladder (连板梯队)
    lbc_ladder: list[dict[str, Any]] = []
    max_lbc = 0
    if isinstance(zt_df, pd.DataFrame) and not zt_df.empty:
        lbc_col = "连板数" if "连板数" in zt_df.columns else None
        name_col = "名称" if "名称" in zt_df.columns else None
        ind_col = "所属行业" if "所属行业" in zt_df.columns else None
        if lbc_col:
            zt_df = zt_df.copy()
            zt_df[lbc_col] = pd.to_numeric(zt_df[lbc_col], errors="coerce").fillna(1).astype(int)
            max_lbc = int(zt_df[lbc_col].max())
            for lvl, grp in zt_df.groupby(lbc_col):
                samples = []
                if name_col:
                    for _, r in grp.head(5).iterrows():
                        txt = str(r[name_col])
                        if ind_col and pd.notna(r.get(ind_col)):
                            txt += f"({r[ind_col]})"
                        samples.append(txt)
                lbc_ladder.append({"boards": int(lvl), "count": int(len(grp)), "leaders": samples})
            lbc_ladder.sort(key=lambda x: x["boards"], reverse=True)

    # Market breadth & turnover
    advance_count = 0
    decline_count = 0
    advance_ratio_pct = round(max(10.0, min(90.0, 50.0 + avg_idx_chg * 14.0)), 1)
    spot_limits: dict[str, int] | None = None

    if isinstance(spot_df, pd.DataFrame) and not spot_df.empty and "涨跌幅" in spot_df.columns:
        chg_s = pd.to_numeric(spot_df["涨跌幅"], errors="coerce").dropna()
        advance_count = int((chg_s > 0).sum())
        decline_count = int((chg_s < 0).sum())
        valid_tot = advance_count + decline_count
        if valid_tot > 0:
            advance_ratio_pct = round((advance_count / valid_tot) * 100.0, 1)
        if "成交额" in spot_df.columns:
            spot_amt = float(pd.to_numeric(spot_df["成交额"], errors="coerce").fillna(0.0).sum())
            if spot_amt > 1e10:
                tot_yi = round(spot_amt / 1e8, 1)
        if "代码" in spot_df.columns and "名称" in spot_df.columns:
            sp_lu_ns = sp_lu_st = sp_ld_ns = sp_ld_st = 0
            for _, sr in spot_df.iterrows():
                raw_chg = sr.get("涨跌幅")
                if pd.isna(raw_chg):
                    continue
                s_code = str(sr["代码"])
                s_name = str(sr["名称"])
                is_st, hit_up, hit_dn = _is_st_limit_hit(s_code, s_name, float(raw_chg))
                raw_lpx, raw_ppx = sr.get("最新价"), sr.get("昨收")
                if raw_lpx is not None and raw_ppx is not None and not pd.isna(raw_lpx) and not pd.isna(raw_ppx):
                    try:
                        lpx, ppx = float(raw_lpx), float(raw_ppx)
                        if lpx > 0 and ppx > 0:
                            hit_up, hit_dn = _is_st_exact_limit_hit(s_code, lpx, ppx, name=s_name)
                    except Exception:
                        pass
                if hit_up:
                    sp_lu_st += int(is_st)
                    sp_lu_ns += int(not is_st)
                elif hit_dn:
                    sp_ld_st += int(is_st)
                    sp_ld_ns += int(not is_st)
            spot_limits = {"lu_nonst": sp_lu_ns, "lu_st": sp_lu_st, "ld_nonst": sp_ld_ns, "ld_st": sp_ld_st}
        sources.append("全市场现货宽度")

    if tot_yi > 50000.0:
        tot_yi = 0.0

    # Domestic direct breadth & turnover fallback before/alongside TradingView
    if isinstance(em_direct, dict):
        if (advance_count + decline_count) == 0:
            em_adv = int(em_direct.get("advance_count") or 0)
            em_dec = int(em_direct.get("decline_count") or 0)
            if em_adv + em_dec > 0:
                advance_count = em_adv
                decline_count = em_dec
                advance_ratio_pct = round((em_adv / (em_adv + em_dec)) * 100.0, 1)
                sources.append("东财实盘宽度")
        em_amt = float(em_direct.get("total_amount") or 0.0)
        if em_amt > 1e11 and ("全市场现货宽度" not in sources or tot_yi <= 0):
            em_yi = round(em_amt / 1e8, 1)
            if 1000.0 <= em_yi <= 45000.0:
                tot_yi = em_yi

    if isinstance(tv_snap, dict) and float(tv_snap.get("total_amount") or 0.0) > 1e11:
        tv_tot_yi = round(float(tv_snap["total_amount"]) / 1e8, 1)
        if tv_same_day and 1000.0 <= tv_tot_yi <= 45000.0 and ("全市场现货宽度" not in sources or tot_yi <= 0):
            tot_yi = tv_tot_yi
        elif tot_yi <= 0 and 1000.0 <= tv_tot_yi <= 45000.0:
            tot_yi = tv_tot_yi
        if turnover_ma5_ratio == 1.0 and float(tv_snap.get("turnover_ma5_ratio") or 0.0) > 0:
            turnover_ma5_ratio = float(tv_snap["turnover_ma5_ratio"])
        if tv_same_day and (advance_count + decline_count == 0):
            adv_tv = int(tv_snap.get("advance_count") or 0)
            dec_tv = int(tv_snap.get("decline_count") or 0)
            if adv_tv + dec_tv > 0:
                advance_count = adv_tv
                decline_count = dec_tv
                advance_ratio_pct = round((adv_tv / (adv_tv + dec_tv)) * 100.0, 1)
        if tv_snap.get("source"):
            sources.append(str(tv_snap["source"]))

    # A topic pool and a same-session scanner can each contain exclusive symbols.
    scans = [spot_limits] if spot_limits is not None and is_latest_day else []
    for info, label in ((em_direct, "东财"), (sina_direct, "新浪")):
        if isinstance(info, dict) and info.get("has_limits"):
            scans.append(info)
            sources.append(f"{label}全A涨跌停扫描(含ST)")
    if isinstance(em_direct, dict) and em_direct.get("has_st_exact") and not em_direct.get("has_limits"):
        scans.append({k: em_direct.get(k) for k in ("lu_st", "ld_st")})
    snapshot = _include_beijing(tv_snap if tv_same_day else {}, bj)
    if "limit_up_st" in snapshot or "limit_down_st" in snapshot:
        sources.append("TradingView沪深逐股核日")
        if bj:
            sources.append(f"腾讯北交所 {bj['covered']}/{bj['total']}")
    lu, limit_up_st_val, up_ok = _limit_side(zt_df, snapshot, scans, "up")
    ld, limit_down_st_val, down_ok = _limit_side(dt_df, snapshot, scans, "down")
    limits_reconciled = up_ok and down_ok
    if (lu is None or ld is None) and not prev_row:
        raise LimitsUnavailable("涨跌停明细暂不可用，请稍后重新采集。")
    lost_bj = not bj and prev_row and "腾讯北交所" in str(prev_row.get("data_source"))
    if (not limits_reconciled or lost_bj) and _has_closing_union(prev_row):
        # A transient network failure must not overwrite a verified closing result.
        return {**prev_row, "used_cache": True, "note": f"{prev_row['note']}；本次数据源不完整，保留已核对的收盘记录"}
    has_fresh_lu, has_fresh_ld = lu is not None, ld is not None
    limit_up_count, limit_down_count = lu or 0, ld or 0

    # Concept / Industry sectors with ETF proxy & limit-up industry fallback
    top_sectors: list[dict[str, Any]] = []
    bottom_sectors: list[dict[str, Any]] = []
    board_df = None
    board_source = ""
    if isinstance(sec_df, pd.DataFrame) and not sec_df.empty and "涨跌幅" in sec_df.columns:
        board_df = sec_df
        board_source = "东方财富概念板块"
    elif isinstance(ind_df, pd.DataFrame) and not ind_df.empty and "涨跌幅" in ind_df.columns:
        board_df = ind_df
        board_source = "东方财富行业板块"

    if board_df is not None:
        s_copy = board_df.copy()
        s_copy["chg"] = pd.to_numeric(s_copy["涨跌幅"], errors="coerce").fillna(0.0)
        s_copy = s_copy.sort_values("chg", ascending=False)
        for _, r in s_copy.head(6).iterrows():
            top_sectors.append(
                {
                    "name": str(r.get("板块名称") or ""),
                    "change_pct": round(float(r["chg"]), 2),
                    "leader": str(r.get("领涨股票") or ""),
                }
            )
        for _, r in s_copy.tail(5).sort_values("chg", ascending=True).iterrows():
            bottom_sectors.append(
                {
                    "name": str(r.get("板块名称") or ""),
                    "change_pct": round(float(r["chg"]), 2),
                    "leader": str(r.get("领涨股票") or ""),
                }
            )
        sources.append(board_source)
    else:
        top_sectors, bottom_sectors = _fetch_sector_etf_proxies(target_date)
        sources.append("指数/行业ETF本地代理")

    if not top_sectors and isinstance(zt_df, pd.DataFrame) and not zt_df.empty and "所属行业" in zt_df.columns:
        counts = zt_df["所属行业"].dropna().astype(str).value_counts().head(6)
        for ind_name, cnt in counts.items():
            top_sectors.append(
                {
                    "name": ind_name,
                    "change_pct": 0.0,
                    "leader": f"涨停 {int(cnt)} 家",
                }
            )

    # Non-destructive merge: preserve previously captured valid metrics ONLY when no fresh value arrived
    preserved_parts: list[str] = []
    if prev_row:
        if not has_fresh_lu and int(prev_row.get("limit_up_count") or 0) > 0:
            limit_up_count = int(prev_row["limit_up_count"])
            limit_up_st_val = int(prev_row.get("limit_up_st") or limit_up_st_val)
            preserved_parts.append("涨停数")
        if zt_df is None and not lbc_ladder and prev_row.get("lbc_ladder"):
            lbc_ladder = list(prev_row.get("lbc_ladder") or [])
            max_lbc = int(prev_row.get("max_lbc") or 0)
            preserved_parts.append("连板梯队")
        if zb_df is None and int(prev_row.get("broken_board_count") or 0) > 0:
            broken_count = int(prev_row["broken_board_count"])
            preserved_parts.append("炸板池")
        if not has_fresh_ld and int(prev_row.get("limit_down_count") or 0) > 0:
            limit_down_count = int(prev_row["limit_down_count"])
            limit_down_st_val = int(prev_row.get("limit_down_st") or limit_down_st_val)
            preserved_parts.append("跌停数")
        prev_adv = int(prev_row.get("advance_count") or 0)
        prev_dec = int(prev_row.get("decline_count") or 0)
        if spot_df is None and (advance_count + decline_count == 0):
            if (prev_adv + prev_dec) > 0:
                advance_count = prev_adv
                decline_count = prev_dec
                advance_ratio_pct = float(prev_row.get("advance_ratio_pct") or advance_ratio_pct)
                preserved_parts.append("全市场宽度")
            elif tot_yi <= 0 and prev_row.get("advance_ratio_pct") is not None:
                advance_ratio_pct = float(prev_row["advance_ratio_pct"])
                preserved_parts.append("涨跌比估算")
        if (tot_yi <= 0 or tot_yi > 50000.0) and 0 < float(prev_row.get("total_turnover_yi") or 0.0) <= 50000.0:
            tot_yi = float(prev_row["total_turnover_yi"])
            turnover_ma5_ratio = float(prev_row.get("turnover_ma5_ratio") or turnover_ma5_ratio)
            preserved_parts.append("量能比")
        if not top_sectors and prev_row.get("top_sectors"):
            top_sectors = list(prev_row["top_sectors"])
        if not bottom_sectors and prev_row.get("bottom_sectors"):
            bottom_sectors = list(prev_row["bottom_sectors"])

    lu_broken_base = max(0, limit_up_count - limit_up_st_val)
    total_touched = lu_broken_base + broken_count
    broken_rate_pct = round((broken_count / total_touched) * 100.0, 2) if total_touched > 0 else 0.0

    note_parts: list[str] = []
    if has_fresh_lu and has_fresh_ld:
        ns_lu = max(0, limit_up_count - limit_up_st_val)
        ns_ld = max(0, limit_down_count - limit_down_st_val)
        scope = "沪深北含ST" if bj else "沪深含ST（北交所未核）"
        label = scope+" · 沪深双源代码去重" if limits_reconciled else "部分数据源可用，未完成双源核对"
        note_parts.append(
            f"{label}：涨停 {limit_up_count}家(非ST {ns_lu} / ST {limit_up_st_val}) · "
            f"跌停 {limit_down_count}家(非ST {ns_ld} / ST {limit_down_st_val})"
        )
    if preserved_parts:
        note_parts.append(f"部分超时接口（{'/'.join(preserved_parts)}）已沿用当日有效缓存")
    note = "；".join(note_parts)

    # Down-weight delisting-risk ST limit-downs when scoring broad market temperature so a broad rally isn't misread as panic
    eff_ld_for_score = max(0, limit_down_count - limit_down_st_val) + int(round(limit_down_st_val * 0.35))
    sentiment_score, cycle_stage, capital_flow_score, sentiment_norm_score = _classify_sentiment_cycle(
        limit_up_count=limit_up_count,
        limit_down_count=eff_ld_for_score,
        broken_rate_pct=broken_rate_pct,
        max_lbc=max_lbc,
        advance_ratio_pct=advance_ratio_pct,
        turnover_ma5_ratio=turnover_ma5_ratio,
    )

    now_iso = datetime.now(CST).isoformat(timespec="seconds")
    source_str = " + ".join(dict.fromkeys(sources)) if sources else "量价指数情绪代理"

    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO market_sentiment_daily (
                trade_date, fetched_at, data_source, limit_up_count, limit_down_count,
                broken_board_count, broken_rate_pct, max_lbc, advance_count, decline_count,
                advance_ratio_pct, total_turnover_yi, turnover_ma5_ratio, sentiment_score,
                cycle_stage, lbc_ladder_json, top_sectors_json, bottom_sectors_json,
                capital_flow_score, sentiment_norm_score, limit_up_st, limit_down_st, note, limits_reconciled
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(trade_date) DO UPDATE SET
                fetched_at = excluded.fetched_at,
                data_source = excluded.data_source,
                limit_up_count = excluded.limit_up_count,
                limit_down_count = excluded.limit_down_count,
                broken_board_count = excluded.broken_board_count,
                broken_rate_pct = excluded.broken_rate_pct,
                max_lbc = excluded.max_lbc,
                advance_count = excluded.advance_count,
                decline_count = excluded.decline_count,
                advance_ratio_pct = excluded.advance_ratio_pct,
                total_turnover_yi = excluded.total_turnover_yi,
                turnover_ma5_ratio = excluded.turnover_ma5_ratio,
                sentiment_score = excluded.sentiment_score,
                cycle_stage = excluded.cycle_stage,
                lbc_ladder_json = excluded.lbc_ladder_json,
                top_sectors_json = excluded.top_sectors_json,
                bottom_sectors_json = excluded.bottom_sectors_json,
                capital_flow_score = excluded.capital_flow_score,
                sentiment_norm_score = excluded.sentiment_norm_score,
                limit_up_st = excluded.limit_up_st,
                limit_down_st = excluded.limit_down_st,
                limits_reconciled = excluded.limits_reconciled,
                note = excluded.note
            """,
            (
                target_date,
                now_iso,
                source_str,
                limit_up_count,
                limit_down_count,
                broken_count,
                broken_rate_pct,
                max_lbc,
                advance_count,
                decline_count,
                advance_ratio_pct,
                tot_yi,
                turnover_ma5_ratio,
                sentiment_score,
                cycle_stage,
                json.dumps(lbc_ladder, ensure_ascii=False),
                json.dumps(top_sectors, ensure_ascii=False),
                json.dumps(bottom_sectors, ensure_ascii=False),
                capital_flow_score,
                sentiment_norm_score,
                limit_up_st_val,
                limit_down_st_val,
                note,
                int(limits_reconciled),
            ),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM market_sentiment_daily WHERE trade_date = ?", (target_date,)
        ).fetchone()
    return _row_to_dict(row) if row else {}


def get_latest_sentiment(limit_days: int = 14) -> dict[str, Any]:
    init_sentiment_db()
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM market_sentiment_daily ORDER BY trade_date DESC LIMIT ?",
            (max(1, min(limit_days, 60)),),
        ).fetchall()
    if not rows:
        try:
            latest = fetch_and_save_daily_sentiment(force_refresh=True)
        except LimitsUnavailable:
            return {"latest": None, "history": []}
        return {"latest": latest, "history": [latest] if latest else []}
    parsed = [_row_to_dict(r) for r in rows]
    latest_row = parsed[0]
    if not latest_row.get("top_sectors") and not latest_row.get("bottom_sectors"):
        top_s, bot_s = _fetch_sector_etf_proxies(latest_row.get("trade_date"), allow_live_fetch=False)
        if top_s or bot_s:
            latest_row["top_sectors"] = top_s
            latest_row["bottom_sectors"] = bot_s
            with _connect() as conn:
                conn.execute(
                    "UPDATE market_sentiment_daily SET top_sectors_json = ?, bottom_sectors_json = ? WHERE trade_date = ?",
                    (
                        json.dumps(top_s, ensure_ascii=False),
                        json.dumps(bot_s, ensure_ascii=False),
                        latest_row["trade_date"],
                    ),
                )
                conn.commit()
    return {"latest": parsed[0], "history": list(reversed(parsed))}


def sentiment_is_fresh(
    row: dict[str, Any], expected_td: str, max_intraday_age_s: float = 300.0,
    *, now: datetime | None = None,
) -> bool:
    """Apply the same checks before refresh and before using a possibly cached result."""
    if row.get("trade_date") != expected_td or row.get("limits_reconciled") != 1:
        return False
    now = (now or datetime.now(CST)).astimezone(CST)
    try:
        score = float(row["sentiment_score"])
        fetched = datetime.fromisoformat(row["fetched_at"])
        if fetched.tzinfo is None:
            fetched = fetched.replace(tzinfo=CST)
        close = datetime.fromisoformat(f"{expected_td}T15:05:00+08:00")
    except (KeyError, TypeError, ValueError):
        return False
    if not (0 <= score <= 100) or fetched > now or fetched.astimezone(CST).date() < close.date():
        return False
    if now.date() == close.date() and "09:30" <= now.strftime("%H:%M") <= "15:10":
        return (now - fetched).total_seconds() <= max_intraday_age_s
    return fetched >= close


def ensure_fresh_sentiment(max_intraday_age_s: float = 300.0) -> tuple[dict[str, Any], bool, str]:
    """Ensure sentiment matches the expected trading date and freshness rules (intraday & post-close)."""
    init_sentiment_db()
    expected_td = _recent_trade_date_str()
    latest = get_latest_sentiment(limit_days=3).get("latest") or {}
    latest_td = str(latest.get("trade_date") or "")
    need_refresh = not sentiment_is_fresh(latest, expected_td, max_intraday_age_s)
    if need_refresh:
        try:
            fresh = fetch_and_save_daily_sentiment(trade_date=expected_td, force_refresh=True)
            if fresh.get("used_cache"):
                return fresh, False, fresh["note"]
            if isinstance(fresh, dict) and fresh.get("trade_date"):
                stage = fresh.get("cycle_stage") or "--"
                score = fresh.get("sentiment_score") or "--"
                return fresh, True, f"已自动采集最新市场情绪（{fresh['trade_date']} · {stage} {score}分）"
        except Exception as exc:
            return latest, False, f"自动刷新最新情绪失败（{exc}），当前仍为 {latest_td or '无'}"

    return latest, False, f"当前市场情绪已为最新（{latest_td} · {latest.get('cycle_stage') or '--'}）"
