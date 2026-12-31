"""Valuation fields for the P33 store, plus a 2007-2015 store that no earlier experiment has read.

python -m backend.value_history download     resumable
python -m backend.value_history check        offline
"""
from __future__ import annotations

import argparse
import json
import sys
import time

import numpy as np
import pandas as pd

from . import long_history as store
from .config import DATA_DIR

EARLY = DATA_DIR / "long_early"
EARLY_RANGE = ("2007-07-01", "2015-06-30")  # Fewer sessions than one server page.
EXTRA = ("turn", "peTTM", "pbMRQ")


def download_values(source, pause=.05, log=print):
    """Add turnover, PE and PB to the stocks already in data/long. Bars are not fetched again."""
    span = json.loads((store.ROOT / "manifest.json").read_text(encoding="utf-8"))
    start, end = span["start"], span["end"]
    folder = store.ROOT / "value"
    codes = sorted(pd.read_parquet(store.ROOT / "members.parquet")["code"].unique())
    todo = [c for c in codes if not (folder / f"{c}.parquet").exists()]
    log(f"估值待下载 {len(todo)} 只，已完成 {len(codes) - len(todo)} 只，中断后重新运行即可续传")
    began = time.monotonic()
    for i, code in enumerate(todo, 1):
        parts = [source.rows("query_history_k_data_plus", code, ",".join(("date", *EXTRA)), start_date=a, end_date=b,
                             frequency="d", adjustflag="3") for a, b in store._periods(start, end)]
        parts = [p for p in parts if len(p)]
        if not parts:
            raise store.SourceError(f"{code} 没有估值")
        raw = pd.concat(parts, ignore_index=True)
        frame = pd.DataFrame({"date": pd.to_datetime(raw["date"])})
        for col in EXTRA:
            frame[col] = pd.to_numeric(raw[col], errors="coerce")
        store._write(frame.drop_duplicates("date").sort_values("date"), folder / f"{code}.parquet")
        time.sleep(pause)
        if i % 50 == 0 or i == len(todo):
            left = (time.monotonic() - began) / i * (len(todo) - i) / 60
            log(f"{i}/{len(todo)}，约剩 {left:.0f} 分钟")
    (store.ROOT / "value.json").write_text(json.dumps(dict(start=start, end=end, codes=len(codes))), encoding="utf-8")


def load(name):
    """name is main or early. Every frame carries turn, peTTM and pbMRQ."""
    if name == "early":
        return store.load(EARLY)
    if not (store.ROOT / "value.json").exists():
        raise FileNotFoundError("估值尚未下载完成，请先运行 python -m backend.value_history download")
    days, mask, frames = store.load()
    for key in frames:
        code = ("sh." if key.startswith("XSHG") else "sz.") + key[5:]
        extra = pd.read_parquet(store.ROOT / "value" / f"{code}.parquet")
        frames[key] = frames[key].merge(extra, on="date", how="left")
    return days, mask, frames


def inspect(name, loaded=None):
    """Coverage, and whether earnings change on filing dates instead of at quarter ends."""
    days, mask, frames = loaded or load(name)
    wide = lambda col: pd.DataFrame({k: f.set_index("date")[col] for k, f in frames.items()}).reindex(
        index=days, columns=mask.columns)
    close = wide("close")
    member = mask & close.notna()
    coverage = {}
    for col in EXTRA:
        values = wide(col)
        coverage[col] = round(float((values.notna() & values.ne(0) & member).sum().sum() / member.sum().sum()), 4)
        if col == "peTTM":
            pe = values.where(values.ne(0))
    # Price moves cancel out of close / PE, so only an earnings update leaves a large step.
    step = (close / pe).where(member).pct_change(fill_method=None).abs().gt(.03).sum(axis=1)
    quarter = pd.Series(days, index=days).groupby(days.to_period("Q")).rank().le(3)
    at_quarter_start = float(step[quarter.to_numpy()].sum() / max(1, step.sum()))
    filing = float(step[days.month.isin([3, 4, 8, 10])].sum() / max(1, step.sum()))
    problems = [f"{c} 覆盖率 {v:.1%}，低于 90%" for c, v in coverage.items() if v < .9]
    if step.sum() < len(frames):
        problems.append("几乎没有盈利更新，估值字段可能有误")
    if at_quarter_start > .25 or filing < .5:
        problems.append(f"盈利更新有 {at_quarter_start:.0%} 落在季度开头，{filing:.0%} 落在财报月份，可能用了未公布的财报")
    return dict(store=name, coverage=coverage, updates=int(step.sum()), quarter_start_share=round(at_quarter_start, 3),
                filing_month_share=round(filing, 3), problems=problems)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=("download", "check"))
    if ap.parse_args().action == "download":
        try:
            source = store.Baostock()
            print("第 1 部分：2007 至 2015 年行情与估值", flush=True)
            store.download(*EARLY_RANGE, source=source, root=EARLY, extra=EXTRA, periods=lambda a, b: [(a, b)])
            print("第 2 部分：补充 2015 年以后的估值", flush=True)
            download_values(source)
        except store.SourceError as exc:
            sys.exit(f"下载中断：{exc}")
    bars = store.check(EARLY, .88)  # Long suspensions were common in these years.
    values = [inspect("early"), inspect("main")]
    print(json.dumps(values, ensure_ascii=False, indent=1))
    sys.exit(1 if bars["problems"] or any(v["problems"] for v in values) else 0)


if __name__ == "__main__":
    main()
