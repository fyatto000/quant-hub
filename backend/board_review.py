"""Kronos board research. Never write securities, calibration or order tables."""
import json
import math
import threading
import time
import uuid
from datetime import datetime
from types import SimpleNamespace

import pandas as pd

from . import board_service as boards, review_db
from .trading_calendar import CST, future_sessions, latest_session, matches_target, verified_session


def completed():
    now = datetime.now(CST)
    if now.strftime("%H:%M") < "15:10":
        now = now.replace(hour=8)
    return latest_session(now).isoformat()


def _forecast_base():
    now = datetime.now(CST)
    if verified_session(now.date()) and "15:00" <= now.strftime("%H:%M") < "15:10":
        raise ValueError("正在核验收盘行情，请在北京时间 15:10 后重新预测")
    return completed()


def inputs(key, lookback):
    data = boards.board_daily_history(key, max(180, lookback + 1))
    cutoff = _forecast_base()
    bars = data["bars"]
    basis = data["board_basis"]
    if data["canonical_key"] != key or data.get("fallback_bar"):
        raise ValueError("板块行情标识异常")
    if basis["kind"] == "equal" and (not basis["members"] or cutoff not in bars.returns):
        raise ValueError("板块估算样本的基准日收盘数据不完整，请刷新行情后重试")
    df = pd.DataFrame([b for b in bars if b["date"] <= cutoff][-lookback:])
    if len(df) < lookback or df.iloc[-1]["date"] != cutoff:
        raise ValueError(f"需要截至 {cutoff} 的 {lookback} 根已收盘板块日线")
    dates = list(df.date)
    if dates[1:] != list(future_sessions(dates[0], len(dates)-1, verified=True).strftime("%Y-%m-%d")):
        raise ValueError("板块日线有缺口或重复，请更新行情")
    for row in df.itertuples():
        if (not all(map(math.isfinite, (row.open, row.high, row.low, row.close, row.volume, row.amount)))
                or not 0 < row.low <= min(row.open, row.close) <= max(row.open, row.close) <= row.high
                or min(row.volume, row.amount) < 0):
            raise ValueError("板块日线价格或成交数据异常")
    parsed = SimpleNamespace(canonical_key=key, code=data["symbol"], is_etf=False)
    return parsed, data["name"], df, dict(basis=basis, data_source=data["data_source"], lookback=lookback)


_tickets = {}
_guard = threading.Lock()


def stage(result, meta):
    """Only the backend can supply forecast values. Receipts expire after 30 minutes."""
    ticket = uuid.uuid4().hex
    result.update(is_board=True, is_index=True, data_source=meta["data_source"], board_basis=meta["basis"])
    frozen = json.dumps(dict(result, lookback=meta["lookback"]), ensure_ascii=False, allow_nan=False)
    with _guard:
        if len(_tickets) >= 64:
            del _tickets[next(iter(_tickets))]
        _tickets[ticket] = (time.monotonic() + 1800, frozen)
    result["board_ticket"] = ticket


def _ensure(c):
    c.execute("""CREATE TABLE IF NOT EXISTS board_predictions(
        id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, name TEXT NOT NULL,
        base_date TEXT NOT NULL, base_close REAL NOT NULL, horizon INTEGER NOT NULL,
        target_date TEXT NOT NULL, source TEXT NOT NULL, expected REAL NOT NULL,
        probability REAL NOT NULL, snapshot TEXT NOT NULL, created TEXT NOT NULL,
        actual REAL, settled TEXT, reason TEXT,
        UNIQUE(symbol, base_date, horizon))""")


def lock(ticket):
    with _guard:
        record = _tickets.get(ticket)
    if not record or record[0] <= time.monotonic():
        raise ValueError("板块预测凭证已失效，请重新预测")
    frozen = record[1]
    f = json.loads(frozen)
    target = f["predicted_bars"][-1]["date"]
    if f["last_date"] != _forecast_base() or not matches_target(f["last_date"], f["pred_len"], target):
        raise ValueError("收盘基准或交易日历已更新，请重新预测")
    key = f["canonical_key"], f["last_date"], f["pred_len"]
    with review_db._connect() as c:
        _ensure(c)
        saved = c.execute("""INSERT INTO board_predictions
            (symbol,base_date,horizon,name,base_close,target_date,source,expected,probability,snapshot,created)
            VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(symbol,base_date,horizon) DO NOTHING""",
            (*key, f["name"], f["last_close"], target, f["data_source"], f["expected_return_pct"],
             f["up_probability"], frozen, datetime.now(CST).isoformat(timespec="seconds")))
        row = c.execute("SELECT id FROM board_predictions WHERE symbol=? AND base_date=? AND horizon=?", key).fetchone()
        return dict(id=row[0], reused=not saved.rowcount)


def report():
    with review_db._connect() as c:
        _ensure(c)
        rows = c.execute("""SELECT id,symbol,name,base_date,base_close,horizon,target_date,source,
            expected,probability,created,actual,settled,reason,snapshot
            FROM board_predictions ORDER BY id DESC LIMIT 50""")
        items = []
        for row in rows:
            item = dict(row)
            item["basis"] = json.loads(item.pop("snapshot"))["board_basis"]
            items.append(item)
        return dict(items=items)


def _actual(row, cache):
    base, target = row["base_date"], row["target_date"]
    if not matches_target(base, row["horizon"], target):
        raise ValueError("目标日历待核验")
    basis = json.loads(row["snapshot"])["board_basis"]
    key = json.dumps(basis, sort_keys=True)
    if basis["kind"] == "index":
        if key not in cache:
            bars = boards._fetch_em_board_kline(basis["code"], 500) or []
            cache[key] = {b["date"]: b["close"] for b in bars}
        closes = cache[key]
        if closes.get(base) != row["base_close"] or not closes.get(target):
            raise ValueError("原指数基准或到期收盘待核验")
        return (closes[target] / row["base_close"] - 1) * 100

    if basis["kind"] != "equal" or not basis["members"]:
        raise ValueError("缺少原始板块样本")
    if key not in cache:
        cache[key] = boards._synthesize_board_kline_yahoo(basis["members"], 500)
    series = cache[key]
    dates = future_sessions(base, row["horizon"], verified=True).strftime("%Y-%m-%d")
    if (not series or series.members != basis["members"] or base not in series.returns
            or any(day not in series.returns for day in dates)):
        raise ValueError("原等权样本缺少收盘数据")
    # The chart rebases at 1000 with every rolling window. Compound the frozen basket instead.
    return (math.prod(1 + series.returns[day] for day in dates) - 1) * 100


def settle(horizon=None):
    cutoff = completed()
    if not verified_session(datetime.fromisoformat(cutoff).date()):
        return dict(settled=0, waiting=0, error="交易日历待更新")
    with review_db._connect() as c:
        _ensure(c)
        rows = c.execute("""SELECT * FROM board_predictions WHERE settled IS NULL
            AND target_date<=? AND (? IS NULL OR horizon=?)""", (cutoff, horizon, horizon)).fetchall()
    cache = {}
    count = waiting = 0
    for row in rows:
        try:
            actual = round(_actual(row, cache), 4)
            if not math.isfinite(actual):
                raise ValueError("到期行情异常")
        except Exception as exc:
            reason = str(exc) if isinstance(exc, ValueError) else "板块行情暂不可用"
            with review_db._connect() as c:
                c.execute("UPDATE board_predictions SET reason=? WHERE id=? AND settled IS NULL",
                          (reason, row["id"]))
            waiting += 1
            continue
        with review_db._connect() as c:
            count += c.execute("""UPDATE board_predictions SET actual=?, settled=?, reason=NULL
                WHERE id=? AND settled IS NULL""",
                (actual, datetime.now(CST).isoformat(timespec="seconds"), row["id"])).rowcount
    return dict(settled=count, waiting=waiting)
