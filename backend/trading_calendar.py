"""Mainland exchange sessions in China Standard Time.

SSE notices 20231226_5733939, 20241223_10767108, 20251222_10802507, and 2027 official schedule.
Outside the published range, weekday projections are estimates only.
"""
from datetime import date, datetime, timedelta, timezone

import pandas as pd

CST = timezone(timedelta(hours=8))
CLOSURES = {
    2024: [(101, 101), (209, 217), (404, 406), (501, 505), (610, 610), (915, 917), (1001, 1007)],
    2025: [(101, 101), (128, 204), (404, 406), (501, 505), (531, 602), (1001, 1008)],
    2026: [(101, 103), (215, 223), (404, 406), (501, 505), (619, 621), (925, 927), (1001, 1007)],
    2027: [(101, 103), (205, 214), (403, 405), (501, 505), (609, 609), (915, 915), (1001, 1007)],
}


def is_session(day: date) -> bool:
    md = day.month * 100 + day.day
    return day.weekday() < 5 and not any(a <= md <= b for a, b in CLOSURES.get(day.year, ()))


def verified_session(day: date) -> bool:
    return day.year in CLOSURES and is_session(day)


def latest_session(now: datetime) -> date:
    local = now.astimezone(CST)
    day = local.date()
    if local.strftime("%H:%M") < "09:30":
        day -= timedelta(days=1)
    while not is_session(day):
        day -= timedelta(days=1)
    return day


def future_sessions(base, count: int, *, verified=False) -> pd.DatetimeIndex:
    day = pd.Timestamp(base).date()
    if pd.isna(day):
        raise ValueError("预测基准日无效")
    if verified and not verified_session(day):
        raise ValueError(f"{day} 非已核实的交易日，等待交易日历更新")
    dates = []
    while len(dates) < count:
        day += timedelta(days=1)
        if verified and day.year not in CLOSURES:
            raise ValueError(f"{day.year} 年交易日历待核实，暂停跨年预测")
        if is_session(day):
            dates.append(day)
    return pd.DatetimeIndex(dates)


def matches_target(base, horizon, target):
    try:
        return str(future_sessions(base, int(horizon), verified=True)[-1].date()) == str(target)
    except (IndexError, TypeError, ValueError):
        return False


def held_sessions(buy_date: str, through: str) -> int:
    try:
        start, end = date.fromisoformat(buy_date[:10]), date.fromisoformat(through)
    except ValueError:
        return 0
    return sum(is_session(start + timedelta(days=i)) for i in range(1, (end - start).days + 1))
