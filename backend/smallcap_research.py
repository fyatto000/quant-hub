"""P38: the frozen P35 score on stocks outside CSI300 and CSI500. Offline test, CPU only, no orders.

python -m backend.smallcap_research download   resumable, needs data/long and data/long_early
python -m backend.smallcap_research check      offline
python -m backend.smallcap_research run        once, report in data/long_small/p38.md and p38.json

Two uses of one score are set here before the data is read: hold the best 100, or hold every stock
except the worst fifth, which may return once its rank is above 40%. After 2015 only one stock in three is downloaded, chosen by a hash of its code.
The rest stays unread, so a result that passes can still be confirmed on it.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import math
import sys
import time

import numpy as np
import pandas as pd

from . import backtest_engine as bt, controlled_research as cr, fundamental_research as fr
from . import long_history as store, long_research as lr, value_history
from .config import DATA_DIR
from .validation_gate import compute_fast_rank_ic

ROOT = DATA_DIR / "long_small"
PERIODS = {"early": "早期", "main": "近期"}
FOLDS = 3
A_SHARES = ("sh.60", "sh.68", "sz.00", "sz.30")
THIN = .20          # The least traded fifth cannot be bought in size and is left out of the pool.
WORST, BACK = .20, .40  # Dropped below the first level, bought back only above the second. This avoids needless trading.
NORMAL, STRESS = 1.5, 3.  # Multiples of the large-cap cost. Smaller stocks trade at wider spreads.
MIN_POOL = 300
MIN_EXCESS = 1.     # Percentage points a year. Less is not worth the extra work.
USES = {"best": "买得分最高的 100 只", "avoid": "剔除得分最低的 20%"}


def source_store(name):
    return value_history.EARLY if name == "early" else store.ROOT


def sampled(code, name):
    return name == "early" or int(hashlib.sha256(code.encode()).hexdigest()[:8], 16) % FOLDS == 0


def outside(listed, members):
    """Listed that month and in neither index that month. A later promotion must not remove a stock, that would be hindsight."""
    both = listed.merge(members[["date", "code"]].drop_duplicates(), on=["date", "code"], how="left", indicator=True)
    return both.loc[both["_merge"].eq("left_only"), ["date", "code"]].reset_index(drop=True)


def _read(path):
    frame = pd.read_parquet(path)
    frame["date"] = pd.to_datetime(frame["date"])
    return frame


def download(source=None, pause=.05, log=print):
    source = source or store.Baostock()
    for name, title in PERIODS.items():
        base, root = source_store(name), ROOT / name
        span = json.loads((base / "manifest.json").read_text(encoding="utf-8"))
        start, end = span["start"], span["end"]
        members = _read(base / "members.parquet")
        months = sorted(members["date"].unique())
        path = root / "listed.parquet"
        listed = _read(path) if path.exists() else pd.DataFrame(columns=["date", "code"])
        have = set(listed["date"])
        fresh = [m for m in months if m not in have]
        for i, month in enumerate(fresh, 1):
            got = cr._all_rows(source, "query_all_stock", day=pd.Timestamp(month).strftime("%Y-%m-%d"))
            codes = sorted({c.lower() for c in got["code"] if c.lower().startswith(A_SHARES)}) if len(got) else []
            if len(codes) < 1000:
                raise store.SourceError(f"{pd.Timestamp(month).date()} 股票名单只有 {len(codes)} 只")
            part = pd.DataFrame({"date": pd.Timestamp(month), "code": codes})
            listed = pd.concat([listed, part], ignore_index=True) if len(listed) else part
            if i % 12 == 0 or i == len(fresh):
                store._write(listed, path)
                log(f"{title} 股票名单 {i}/{len(fresh)} 个月")
            time.sleep(pause)
        pool = outside(listed, members)
        codes = [c for c in sorted(pool["code"].unique()) if sampled(c, name)]
        seen = listed.groupby("code")["date"].agg(["min", "max"])
        raw = root / "raw"
        todo = [c for c in codes if not (raw / f"{c}.parquet").exists()]
        log(f"{title} 行情待下载 {len(todo)} 只，已完成 {len(codes) - len(todo)} 只，中断后重新运行即可续传")
        began = time.monotonic()
        for i, code in enumerate(todo, 1):
            # Months before the listing or after the delisting would only cost empty requests.
            first = max(pd.Timestamp(start), seen.at[code, "min"] - pd.Timedelta(days=40)).date().isoformat()
            last = min(pd.Timestamp(end), seen.at[code, "max"] + pd.Timedelta(days=40)).date().isoformat()
            spans = [(first, last)] if name == "early" else store._periods(first, last)
            fields = ",".join((store.FIELDS, *value_history.EXTRA))
            spans = list(spans)
            for _ in range(2):
                parts = [source.rows("query_history_k_data_plus", code, fields, start_date=a, end_date=b, frequency="d", adjustflag="1")
                         for a, b in spans]
                if any(len(p) for p in parts):
                    break
            else:  # One odd stock must not stop the night. check counts these and refuses if there are many.
                log(f"{code} 没有日线，记为空")
                parts = [pd.DataFrame(columns=fields.split(","), dtype=str)]
            store._write(store._clean(pd.concat([p for p in parts if len(p)] or parts, ignore_index=True), value_history.EXTRA), raw / f"{code}.parquet")
            time.sleep(pause)
            if i % 50 == 0 or i == len(todo):
                log(f"{i}/{len(todo)}，约剩 {(time.monotonic() - began) / i * (len(todo) - i) / 60:.0f} 分钟")
        (root / "manifest.json").write_text(json.dumps(dict(start=start, end=end, codes=len(codes))), encoding="utf-8")


def load(name):
    root, base = ROOT / name, source_store(name)
    if not (root / "manifest.json").exists():
        raise FileNotFoundError("中小盘数据尚未下载完成，请先运行 python -m backend.smallcap_research download")
    days = pd.DatetimeIndex(pd.read_parquet(base / "calendar.parquet")["date"])
    members = _read(base / "members.parquet")
    pool = outside(_read(root / "listed.parquet"), members)
    pool = pool[[sampled(c, name) for c in pool["code"]]]
    codes, months = sorted(pool["code"].unique()), sorted(members["date"].unique())
    mask = (pool.assign(one=1.).pivot_table(index="date", columns="code", values="one", aggfunc="max")
            .reindex(index=months, columns=codes).fillna(0.).reindex(days, method="ffill").fillna(0.).gt(0))
    mask.columns = [store.key(c) for c in codes]
    return days, mask, {store.key(c): pd.read_parquet(root / "raw" / f"{c}.parquet") for c in codes}


def build(loaded):
    data = lr.build(*loaded)
    amount = pd.DataFrame({k: f.set_index("date")["amount"] for k, f in data["frames"].items()}).reindex(
        index=data["days"], columns=data["keys"])
    busy = amount.rolling(20, min_periods=10).mean().where(data["eligible"]).rank(axis=1, pct=True)
    data["eligible"] = data["eligible"] & busy.gt(THIN)
    return data


def pool_size(data):
    size = data["eligible"].sum(axis=1)
    return {str(y): int(v) for y, v in size.groupby(size.index.year).median().items()}


def check(labels=None):
    labels = cr.load_industry() if labels is None else labels
    out, problems = {}, []
    for name, title in PERIODS.items():
        loaded = load(name)
        days, mask, frames = loaded
        fields = value_history.inspect(name, loaded)
        data = build(loaded)
        bars = float((data["close"].notna() & mask).sum().sum() / mask.sum().sum())
        jumps = int((data["close"].pct_change(fill_method=None).abs() > .25).where(mask).sum().sum())
        empty = [k for k, f in frames.items() if f.empty]
        known, sizes = cr.coverage(data, labels), pool_size(data)
        tested = list(sizes.values())[2:]
        problems += [f"{title} {p}" for p in fields["problems"]]
        if bars < .80:
            problems.append(f"{title} 日线覆盖率 {bars:.1%}，低于 80%")
        if jumps > len(frames):
            problems.append(f"{title} 单日涨跌超过 25% 的记录有 {jumps} 条，复权可能有误")
        if len(empty) > .01 * len(frames):
            problems.append(f"{title} {len(empty)} 只没有有效日线")
        if known < cr.MIN_COVERAGE:
            problems.append(f"{title} 行业覆盖率 {known:.1%}，低于 {cr.MIN_COVERAGE:.0%}")
        if min(tested) < MIN_POOL:
            problems.append(f"{title} 可选股票最少的一年只有 {min(tested)} 只，低于 {MIN_POOL} 只")
        out[name] = dict(days=len(days), start=str(days[0].date()), end=str(days[-1].date()), codes=len(frames), coverage=round(bars, 4),
                         fields=fields["coverage"], industry=round(known, 4), jumps=jumps, empty=len(empty), pool=sizes)
    return dict(out, problems=problems)


def without_worst(score, data, start, offset):
    """Pool on each review day, less the stocks whose score fell into the worst fifth and has not recovered."""
    rank, pool = score.rank(axis=1, pct=True).to_numpy(), data["eligible"].to_numpy()
    out, dropped = np.zeros(pool.shape, bool), np.zeros(pool.shape[1], bool)
    for t in range(start + offset, len(rank), fr.HORIZON):
        dropped = (dropped & ~(rank[t] > BACK)) | (rank[t] <= WORST)
        out[t] = pool[t] & ~dropped
    return pd.DataFrame(out, index=score.index, columns=score.columns)


def hold(select, data, start, offset, cost):
    """Equal weight in every selected stock, reset at the open after each review. Locked stocks cannot be traded."""
    days, want_all = data["days"], select.to_numpy()
    open_, mark = data["open"].to_numpy(), data["mark"].to_numpy()
    up, down = data["locked_up"].to_numpy(), data["locked_down"].to_numpy()
    last_bar = np.array([data["close"][k].last_valid_index() or days[0] for k in data["keys"]], dtype="datetime64[ns]")
    values = days.to_numpy(dtype="datetime64[ns]")
    held, cash, nav, traded = np.zeros(want_all.shape[1]), 1., [1.], 0.
    for t in range(start + 1, len(days)):
        opened = np.isfinite(open_[t])
        moved = opened & (held > 0)
        held[moved] *= open_[t][moved] / mark[t - 1][moved]
        if (t - 1 - start) % fr.HORIZON == offset:
            want = want_all[t - 1]
            goal = np.where(want, (cash + held.sum()) / max(1, want.sum()), 0.)
            sell = np.where((opened & ~down[t]) | (values[t] > last_bar), np.clip(held - goal, 0, None), 0.)
            buy = np.where(opened & ~up[t], np.clip(goal - held, 0, None), 0.)
            buy_cost, sell_cost = (cost * c for c in lr.trade_costs(days[t]))
            cash += sell.sum() * (1 - sell_cost)
            if buy.sum() > 0:
                buy *= min(1., cash / (buy.sum() * (1 + buy_cost)))
            cash -= buy.sum() * (1 + buy_cost)
            traded += (buy.sum() + sell.sum()) / nav[-1]
            held = held + buy - sell
        moved = opened & (held > 0)
        held[moved] *= mark[t][moved] / open_[t][moved]
        nav.append(cash + held.sum())
    series = pd.Series(nav, index=days[start:])
    if series.isna().any():
        raise ValueError("账户净值出现空值，停止计算")
    return series.pct_change().fillna(0.), traded / 2 / max(1e-9, (len(series) - 1) / 252)


def test_store(name, labels, log=print):
    began = time.monotonic()
    data = build(load(name))
    known = cr.coverage(data, labels)
    if known < cr.MIN_COVERAGE:
        raise ValueError(f"{name} 行业覆盖率 {known:.1%}，低于 {cr.MIN_COVERAGE:.0%}")
    # Identical to the controlled score of P35. Only the stocks differ.
    _, size = fr.raw_factors(data)
    risk = cr.beta(data).where(data["eligible"])
    group = cr.groups(data["keys"], data["eligible"], labels)
    score = cr.remove_bets(fr.scores(data)[1]["combo"], size, fr.ranks(risk, data["eligible"]), group)
    log(f"{PERIODS[name]} 打分完成  {time.monotonic() - began:.0f}s")
    start = int(np.argmax(data["eligible"].sum(axis=1).ge(100).to_numpy())) + fr.YEAR + 20
    target = lr.labels(data, fr.HORIZON)
    span = slice(start, len(data["days"]) - fr.HORIZON - 1)
    ic = lr._ic(compute_fast_rank_ic(score, target).reindex(data["days"]).iloc[span], fr.HORIZON)
    kept = {k: without_worst(score, data, start, k) for k in fr.OFFSETS}
    average = lambda runs: pd.concat([r for r, _ in runs], axis=1).mean(axis=1)
    rows, excess = {k: dict(label=v) for k, v in USES.items()}, {}
    for label, cost in (("net", NORMAL), ("double", STRESS)):
        bench = average([hold(data["eligible"], data, start, k, cost) for k in fr.OFFSETS])
        runs = dict(best=[lr.simulate(score, data, start, fr.HORIZON, k, fr.TOP, cost, fr.KEEP) for k in fr.OFFSETS],
                    avoid=[hold(kept[k], data, start, k, cost) for k in fr.OFFSETS])
        for key, row in rows.items():
            ret = average(runs[key])
            row[label] = lr._stats(ret, bench)
            if label == "net":
                excess[key] = ret - bench
                row["bench_dd"] = lr._stats(bench, bench)["max_dd"]
                row["te"] = round(float(excess[key].std() * math.sqrt(252) * 100), 2)
                row["turnover"] = round(float(np.mean([a if key == "avoid" else a["turnover"] for _, a in runs[key]])), 1)
                row["years"] = {str(y): round(float(((1 + ret[i]).prod() - (1 + bench[i]).prod()) * 100), 1)
                                for y, i in ret.groupby(ret.index.year).groups.items() if len(i) >= 60}
        log(f"{PERIODS[name]} {cost:g} 倍成本回放完成  {time.monotonic() - began:.0f}s")
    return dict(start=str(data["days"][start].date()), end=str(data["days"][-1].date()), stocks=len(data["keys"]), pool=pool_size(data),
                industry=round(known, 4), ic=ic, deciles=fr.deciles(score.iloc[span], target.iloc[span]), uses=rows), excess


def run(labels=None, log=print):
    began = time.monotonic()
    labels = cr.load_industry() if labels is None else labels
    parts, excess = {}, {}
    for name in PERIODS:
        parts[name], excess[name] = test_store(name, labels, log)
    verdict = {}
    for key, title in USES.items():
        rows = [p["uses"][key] for p in parts.values()]
        test = lr.overlap_p_value(pd.concat([excess[n][key] for n in parts]), fr.HORIZON)
        verdict[key] = dict(label=title, p=test["p_value"], t=test["t_stat"], years=[v for r in rows for v in r["years"].values()], rows=rows)
    lr._holm(list(verdict.values()))
    for v in verdict.values():
        rows, years = v.pop("rows"), v.pop("years")
        v["checks"] = dict(ic=all(p["ic"]["p"] <= .05 for p in parts.values()), net=all(r["net"]["excess"] >= MIN_EXCESS for r in rows),
                           double=all(r["double"]["excess"] > 0 for r in rows), significant=v["p_holm"] <= .05,
                           years=sum(y > 0 for y in years) >= .6 * len(years))
        v.update(passed=all(v["checks"].values()), good_years=f"{sum(y > 0 for y in years)}/{len(years)}", worst_year=min(years))
    return dict(created=datetime.now().isoformat(timespec="seconds"), stores=parts, verdict=verdict, seconds=round(time.monotonic() - began))


def markdown(r):
    yes = {True: "过", False: "未过"}
    out = ["# P38 中小盘检验", "",
           "股票池是当月不在沪深 300 和中证 500 的 A 股，去掉 ST 和成交额最低的 20%。打分规则与 P35 完全相同。被剔除的股票得分回到 40% 以上才买回。"
           f"基准为池内全部股票等权持有，每 {fr.HORIZON} 日调仓，同样计费。成本按大盘股的 {NORMAL:g} 倍计，加压为 {STRESS:g} 倍。"
           f"2015-07 以后只用了三分之一的股票，其余没有下载，留作复核。", "",
           f"| 用法 | IC | 年化超额 ≥ {MIN_EXCESS:g}% | 加压成本 | 校正 p（要求 ≤ 0.05） | 跑赢年份 | 最差年份 | 结论 |", "|---|---|---|---|---:|---:|---:|---|"]
    for v in r["verdict"].values():
        c = v["checks"]
        out.append(f"| {v['label']} | {yes[c['ic']]} | {yes[c['net']]} | {yes[c['double']]} | {v['p_holm']:.3f} | {v['good_years']} | "
                   f"{v['worst_year']:+.1f} | {yes[v['passed']]} |")
    for name, p in r["stores"].items():
        out += ["", f"## {PERIODS[name]} {p['start']} 至 {p['end']}，共 {p['stocks']} 只", "",
                f"IC {p['ic']['ic']:+.4f}，p {p['ic']['p']:.4f}，为正的年份 {p['ic']['positive_years']}。", "",
                "| 用法 | 年化收益 | 基准年化 | 年化超额 | 加压超额 | 超额波动 | 信息比率 | 最大回撤 | 基准回撤 | 年换手（倍） |",
                "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
        out += [f"| {u['label']} | {u['net']['ann']:+.2f}% | {u['net']['bench']:+.2f}% | {u['net']['excess']:+.2f}% | {u['double']['excess']:+.2f}% | "
                f"{u['te']:.1f}% | {u['net']['ir']:+.2f} | {u['net']['max_dd']:.1f}% | {u['bench_dd']:.1f}% | {u['turnover']:.1f} |" for u in p["uses"].values()]
        years = list(p["uses"]["best"]["years"])
        out += ["", "逐年超额（百分点）", "", "| 用法 | " + " | ".join(years) + " |", "|---|" + "---:|" * len(years)]
        out += [f"| {u['label']} | " + " | ".join(f"{u['years'][y]:+.1f}" for y in years) + " |" for u in p["uses"].values()]
        out += ["", "| 每年可选股票数（中位数） | " + " | ".join(p["pool"]) + " |", "|---|" + "---:|" * len(p["pool"]),
                "| 只 | " + " | ".join(map(str, p["pool"].values())) + " |",
                "", "按得分从低到高分十组，每组未来 20 日相对平均收益（%，未扣费）", "",
                "| 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9 | 10 |", "|" + "---:|" * 10, "| " + " | ".join(f"{d:+.2f}" for d in p["deciles"]) + " |"]
    return "\n".join(out) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=("download", "check", "run"))
    action = ap.parse_args().action
    if action == "run":
        done = ROOT / "p38.json"
        if done.exists():
            sys.exit(f"P38 已经运行过，只看已有报告：{ROOT / 'p38.md'}")
        report = run(log=lambda m: print(m, flush=True))
        text = markdown(report)
        (ROOT / "p38.md").write_text(text, encoding="utf-8")
        done.write_text(json.dumps(bt.sanitize_json(report), ensure_ascii=False, indent=1), encoding="utf-8")
        print(text)
        return
    if action == "download":
        try:
            download(log=lambda m: print(m, flush=True))
        except store.SourceError as exc:
            sys.exit(f"下载中断：{exc}")
    result = check()
    print(json.dumps(result, ensure_ascii=False, indent=1))
    sys.exit(1 if result["problems"] else 0)


if __name__ == "__main__":
    main()
