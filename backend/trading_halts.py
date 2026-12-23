"""Confirmed full-session A-share suspensions, for historical exit simulation only."""
import math

import pandas as pd


# Last traded day, first suspended day, first session back. Never infer from holes.
HALTS = {
    # https://static.cninfo.com.cn/finalpage/2025-05-26/1223675981.PDF
    # https://static.cninfo.com.cn/finalpage/2025-06-10/1223826971.PDF
    "XSHG:688041": [("2025-05-23", "2025-05-26", "2025-06-10")],
    # https://static.cninfo.com.cn/finalpage/2025-08-16/1224500923.PDF
    "XSHG:601088": [("2025-08-01", "2025-08-04", "2025-08-18")],
    # https://static.cninfo.com.cn/finalpage/2025-08-30/1224624974.PDF
    # https://star.sse.com.cn/disclosure/listedinfo/announcement/c/new/2025-09-09/688981_20250909_2BQ9.pdf
    "XSHG:688981": [("2025-08-29", "2025-09-01", "2025-09-09")],
}


def resumed_exit(panel, symbol, planned, end, limit):
    """Accept only a documented halt and a tradable resumption inside this slice."""
    dates = panel["dates"]
    day = str(dates[planned].date())
    error = f"回测入选标的 {symbol} {day} 缺少退出行情"
    for last, start, resume in HALTS.get(symbol, ()):
        if not start <= day < resume:
            continue
        window = dates[:end]
        actual = window.get_indexer([pd.Timestamp(resume)])[0]
        if actual < 0:
            raise ValueError(f"{error}，验证窗口内无 {resume} 复牌行情")
        frame = panel["frames"][symbol]
        bars = frame.loc[(frame.date >= last) & (frame.date <= resume)]
        if list(bars.date) != [pd.Timestamp(last), pd.Timestamp(resume)] or "volume" not in bars:
            raise ValueError(f"{error}，日线与停复牌记录不符")
        prev = bars.close.iloc[0]
        price = panel["open"].at[dates[actual], symbol]
        volume = bars.volume.iloc[-1]
        if (not all(math.isfinite(x) and x > 0 for x in (prev, price, volume))
                or price != bars.open.iloc[-1] or price / prev <= 2 - limit + 1e-9):
            raise ValueError(f"{error}，{resume} 复牌开盘不可卖")
        return int(actual), float(price)
    raise ValueError(f"{error}，无已核实的停牌记录")
