"""Point-in-time CSI300 + CSI500 daily history, 2015 onwards. Research only.

python -m backend.long_history download     resumable, several thousand small requests
python -m backend.long_history check        offline, refuses a store that cannot support research

Nothing here is read by the live screener, the paper account or any forward ledger.
"""
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import sys
import time

import numpy as np
import pandas as pd

from .config import DATA_DIR

ROOT = DATA_DIR / "long"
START = "2015-07-01"
INDEXES = {"hs300": 300, "zz500": 500}
FIELDS = "date,open,high,low,close,volume,amount,tradestatus,isST"
PAGE = 2000  # Server page size. Requests are split so that one page is always enough.
CHUNK_YEARS = 6


class SourceError(RuntimeError):
    pass


class _Socket:
    """The client loops forever when the server closes the connection. Turn that into an error."""

    def __init__(self, sock):
        self.sock = sock
        sock.settimeout(45)

    def send(self, data):
        return self.sock.sendall(data)

    def recv(self, size):
        data = self.sock.recv(size)
        if not data:
            raise ConnectionError("行情服务器已断开连接")
        return data

    def close(self):
        self.sock.close()


class Baostock:
    def __init__(self):
        import baostock
        self.api = baostock
        self.login()

    def login(self):
        import baostock.common.context as context
        old = getattr(context, "default_socket", None)
        if old is not None:
            try:
                old.close()
            except OSError:
                pass
        reply = self.api.login()
        if reply.error_code != "0":
            raise SourceError(f"登录失败 {reply.error_code} {reply.error_msg}")
        context.default_socket = _Socket(context.default_socket)

    def rows(self, name, *args, **kwargs):
        """One request, one page, retried after a fresh login. An empty reply is returned as such."""
        problem = ""
        for attempt in range(4):
            if attempt:
                time.sleep(5 * attempt)
                try:
                    self.login()
                except (SourceError, OSError, AttributeError) as exc:
                    problem = str(exc)
                    continue
            reply = getattr(self.api, name)(*args, **kwargs)
            if reply is None or reply.error_code != "0":
                problem = "无响应" if reply is None else f"{reply.error_code} {reply.error_msg}"
                if reply is not None and reply.error_code in ("10001011", "10001006"):
                    raise SourceError(f"数据源拒绝访问 {problem}。已下载部分会保留，请隔日再续传")
                continue
            if len(reply.data) >= PAGE:
                raise SourceError(f"{name} 返回满页，可能被截断")
            return pd.DataFrame(reply.data, columns=reply.fields)
        raise SourceError(f"{name} 连续失败 {problem}")


def _write(frame: pd.DataFrame, path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    frame.to_parquet(tmp, index=False)
    tmp.replace(path)


def _periods(start: str, end: str):
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    while first <= last:
        stop = min(last, date(first.year + CHUNK_YEARS - 1, 12, 31))
        yield first.isoformat(), stop.isoformat()
        first = stop + timedelta(days=1)


def _clean(raw: pd.DataFrame, extra=()) -> pd.DataFrame:
    """Back-adjusted bars. Each value depends only on past corporate actions, never on later ones."""
    out = pd.DataFrame({"date": pd.to_datetime(raw["date"])})
    for col in ("open", "high", "low", "close", "volume", "amount", *extra):
        out[col] = pd.to_numeric(raw[col], errors="coerce")
    out["st"] = raw["isST"].eq("1")
    traded = raw["tradestatus"].eq("1") & out["volume"].gt(0) & out[["open", "high", "low", "close"]].gt(0).all(axis=1)
    out = out[traded].sort_values("date").reset_index(drop=True)
    if out["date"].duplicated().any():
        raise SourceError("日线日期重复")
    return out


def download(start=START, end=None, source=None, pause=.05, log=print, root=None, extra=(), periods=None):
    """extra adds numeric source fields to each bar. periods overrides how one stock is split into requests."""
    root, periods = root or ROOT, periods or _periods
    fields = ",".join((FIELDS, *extra))
    end = end or (date.today() - timedelta(days=1)).isoformat()
    source = source or Baostock()
    raw = root / "raw"
    calendar = pd.concat(
        [source.rows("query_trade_dates", a, b) for a, b in _calendar_periods(start, end)], ignore_index=True)
    days = pd.to_datetime(calendar.loc[calendar["is_trading_day"].eq("1"), "calendar_date"]).sort_values().unique()
    days = pd.DatetimeIndex(days)
    if not len(days):
        raise SourceError("交易日历为空")
    _write(pd.DataFrame({"date": days}), root / "calendar.parquet")

    # Membership on the first session of each month. It is used only from that session onwards.
    month_starts = pd.Series(days, index=days).groupby(days.to_period("M")).first()
    path = root / "members.parquet"
    known = pd.read_parquet(path) if path.exists() else pd.DataFrame(columns=["date", "index", "code"])
    have = set(zip(pd.to_datetime(known["date"]), known["index"]))
    fresh = []
    for day in month_starts:
        for index in INDEXES:
            if (day, index) in have:
                continue
            got = source.rows(f"query_{index}_stocks", day.strftime("%Y-%m-%d"))
            if got.empty:
                raise SourceError(f"{day.date()} {index} 成分股为空")
            fresh.append(pd.DataFrame({"date": day, "index": index, "code": got["code"].str.lower()}))
            time.sleep(pause)
    if fresh:
        known = pd.concat([x for x in (known, *fresh) if len(x)], ignore_index=True)
        _write(known, path)
    codes = sorted(known["code"].unique())
    log(f"成分股 {len(month_starts)} 个月，合计 {len(codes)} 只")

    todo = []
    for code in codes:
        done = raw / f"{code}.json"
        if not done.exists() or json.loads(done.read_text(encoding="utf-8"))["range"] != [start, end]:
            todo.append(code)
    log(f"日线待下载 {len(todo)} 只，已完成 {len(codes) - len(todo)} 只，中断后重新运行即可续传")
    began = time.monotonic()
    for i, code in enumerate(todo, 1):
        parts = [source.rows("query_history_k_data_plus", code, fields, start_date=a, end_date=b,
                             frequency="d", adjustflag="1") for a, b in periods(start, end)]
        parts = [p for p in parts if len(p)]
        if not parts:
            raise SourceError(f"{code} 没有日线")
        frame = _clean(pd.concat(parts, ignore_index=True), extra)
        _write(frame, raw / f"{code}.parquet")
        (raw / f"{code}.json").write_text(json.dumps({"range": [start, end], "bars": len(frame)}), encoding="utf-8")
        time.sleep(pause)
        if i % 50 == 0 or i == len(todo):
            left = (time.monotonic() - began) / i * (len(todo) - i) / 60
            log(f"{i}/{len(todo)}，约剩 {left:.0f} 分钟")
    (root / "manifest.json").write_text(json.dumps(
        dict(source="baostock", adjust="back", start=start, end=end, codes=len(codes),
             finished=datetime.now().isoformat(timespec="seconds"))), encoding="utf-8")


def _calendar_periods(start, end):
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    while first <= last:  # Every calendar day is one row.
        stop = min(last, date(first.year + 3, 12, 31))
        yield first.isoformat(), stop.isoformat()
        first = stop + timedelta(days=1)


def key(code: str) -> str:
    return ("XSHG:" if code.startswith("sh.") else "XSHE:") + code[3:]


def load(root=None):
    """Return calendar, member mask and traded-only frames keyed like the rest of the project."""
    root = root or ROOT
    if not (root / "manifest.json").exists():
        raise FileNotFoundError("长样本尚未下载完成，请先运行 python -m backend.long_history download")
    days = pd.DatetimeIndex(pd.read_parquet(root / "calendar.parquet")["date"])
    members = pd.read_parquet(root / "members.parquet")
    members["date"] = pd.to_datetime(members["date"])
    codes = sorted(members["code"].unique())
    mask = (members.assign(one=1.).pivot_table(index="date", columns="code", values="one", aggfunc="max")
            .reindex(columns=codes).fillna(0.).reindex(days, method="ffill").fillna(0.).gt(0))
    frames = {key(c): pd.read_parquet(root / "raw" / f"{c}.parquet") for c in codes}
    mask.columns = [key(c) for c in codes]
    return days, mask, frames


def check(root=None, min_coverage=.93):
    """Fail loudly when the source ignored the requested dates or left holes."""
    root = root or ROOT
    days, mask, frames = load(root)
    members = pd.read_parquet(root / "members.parquet")
    members["date"] = pd.to_datetime(members["date"])
    problems = []
    sizes = members.groupby(["index", "date"]).size()
    for index, expected in INDEXES.items():
        off = sizes[index][(sizes[index] - expected).abs() > expected * .02]
        if len(off):
            problems.append(f"{index} 有 {len(off)} 个月成分数不接近 {expected}，首个 {off.index[0].date()} 为 {off.iloc[0]}")
    first, last = (set(mask.columns[mask.iloc[i]]) for i in (0, -1))
    overlap = len(first & last) / max(1, len(first))
    if overlap > .9:
        problems.append(f"首尾成分重合 {overlap:.0%}，数据源可能忽略了查询日期")
    bars = pd.DataFrame({k: f.set_index("date")["close"] for k, f in frames.items()}).reindex(index=days, columns=mask.columns)
    covered = float((bars.notna() & mask).sum().sum() / mask.sum().sum())
    if covered < min_coverage:
        problems.append(f"成分股日线覆盖率 {covered:.1%}，低于 {min_coverage:.0%}")
    ret = bars.pct_change(fill_method=None)
    jumps = int((ret.abs() > .25).where(mask).sum().sum())
    if jumps > 200:
        problems.append(f"单日涨跌超过 25% 的记录有 {jumps} 条，复权可能有误")
    dates = [f["date"].iloc[-1] for f in frames.values() if len(f)]
    gone = sum(d < days[-1] - pd.Timedelta(days=60) for d in dates)
    empty = [k for k, f in frames.items() if f.empty]
    if empty:
        problems.append(f"{len(empty)} 只没有有效日线，首只 {empty[0]}")
    result = dict(days=len(days), start=str(days[0].date()), end=str(days[-1].date()), codes=len(frames),
                  first_last_overlap=round(overlap, 3), coverage=round(covered, 4), jumps=jumps,
                  ended_early=int(gone), problems=problems)
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return result


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=("download", "check"))
    ap.add_argument("--start", default=START)
    ap.add_argument("--end")
    args = ap.parse_args()
    if args.action == "download":
        manifest, marker = ROOT / "manifest.json", ROOT / "target.json"
        # Resuming keeps the first end date. Pass --end to extend, which refetches every stock.
        end = args.end or (json.loads(marker.read_text(encoding="utf-8"))["end"] if marker.exists()
                           else (date.today() - timedelta(days=1)).isoformat())
        ROOT.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"end": end}), encoding="utf-8")
        try:
            manifest.unlink(missing_ok=True)
            download(args.start, end)
        except SourceError as exc:
            sys.exit(f"下载中断：{exc}")
    sys.exit(1 if check()["problems"] else 0)


if __name__ == "__main__":
    main()
