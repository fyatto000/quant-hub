"""P35: the P34 score with its industry, beta and size bets removed. Offline, CPU only, no orders.

python -m backend.controlled_research industry   about 60 small requests, resumable
python -m backend.controlled_research run        report in data/long/p35.md and p35.json

The factors, weights, holding count and schedule are those of P34. Only the bets are removed.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import math
import sys
import time

import numpy as np
import pandas as pd

from . import backtest_engine as bt, fundamental_research as fr, long_history as store, long_research as lr, value_history
from .validation_gate import compute_fast_rank_ic

SNAPSHOTS = [f"{y}-06-30" for y in range(2008, 2027)]
MIN_GROUP = 8
MIN_COVERAGE = .85
PERIODS = {"early": "早期", "main": "近期"}
NAMES = {"combo": "P34 综合（原样）", "controlled": "控制风险后"}


def _all_rows(source, name, **kwargs):
    """Several pages. The client reports a failed page as the end of data, so a full last page is an error."""
    problem = ""
    for attempt in range(4):
        if attempt:
            time.sleep(5 * attempt)
        try:
            if attempt:
                source.login()
            reply = getattr(source.api, name)(**kwargs)
            if reply is None or reply.error_code != "0":
                raise store.SourceError("无响应" if reply is None else f"{reply.error_code} {reply.error_msg}")
            rows = []
            while reply.next():
                rows.append(reply.get_row_data())
            if reply.error_code != "0" or (rows and len(rows) % store.PAGE == 0):
                raise store.SourceError("分页中断")
            return pd.DataFrame(rows, columns=reply.fields)
        except (store.SourceError, OSError) as exc:
            problem = str(exc)
    raise store.SourceError(f"{name} 连续失败 {problem}")


def download_industry(source=None, pause=.05, log=print):
    source = source or store.Baostock()
    folder = store.ROOT / "industry"
    for day in SNAPSHOTS:
        path = folder / f"{day}.parquet"
        if path.exists():
            continue
        got = _all_rows(source, "query_stock_industry", date=day)
        store._write(got[["code", "industry"]] if len(got) else pd.DataFrame(columns=["code", "industry"], dtype=str), path)
        log(f"{day} 行业 {len(got)} 只")
        time.sleep(pause)


def load_industry():
    """Latest known label of each stock. It limits risk and never ranks stocks, so a later label is acceptable."""
    labels = {}
    for day in SNAPSHOTS:
        path = store.ROOT / "industry" / f"{day}.parquet"
        if not path.exists():
            raise FileNotFoundError("行业尚未下载完成，请先运行 python -m backend.controlled_research industry")
        part = pd.read_parquet(path)
        part = part[part["industry"].fillna("").str.strip().ne("")]
        labels.update({store.key(c.lower()): i.strip() for c, i in zip(part["code"], part["industry"])})
    return labels


def groups(keys, eligible, labels):
    """Two-digit industry. Small ones fall back to their letter, then to one shared group."""
    weight = eligible.sum() / max(1, int(eligible.any(axis=1).sum()))
    fine = pd.Series([labels.get(k, "")[:3] or "未知" for k in keys], index=keys)
    for shorter in (fine.where(fine.eq("未知"), fine.str[:1]), pd.Series("其他", index=keys)):
        count = weight.groupby(fine).sum()
        small = fine.map(count).lt(MIN_GROUP)
        fine = fine.where(~small, shorter)
    return fine


def coverage(data, labels):
    known = pd.Series([bool(labels.get(k)) for k in data["keys"]], index=data["keys"])
    return float(data["eligible"].loc[:, known].sum().sum() / data["eligible"].sum().sum())


def beta(data, window=250):
    ret = data["mark"].pct_change(fill_method=None).where(data["close"].notna())
    market = ret.where(data["member"]).mean(axis=1)
    seen = ret.notna()
    mean = lambda x: x.rolling(window, min_periods=120).mean()
    m = seen.mul(market, axis=0).where(seen)
    cov = mean(ret.mul(market, axis=0)) - mean(ret) * mean(m)
    return cov / (mean(m * m) - mean(m) ** 2)


def remove_bets(score, size, risk, group):
    """Daily regression on industry, size rank and beta rank. The residual is ranked again."""
    code = pd.Categorical(group.reindex(score.columns)).codes
    k = code.max() + 1
    y, s, b = (f.to_numpy(dtype="float64") for f in (score, size, risk))
    out = np.full(y.shape, np.nan)
    for t in range(len(y)):
        ok = np.flatnonzero(np.isfinite(y[t]))
        if len(ok) < 100:
            continue
        g = code[ok]
        n = np.maximum(np.bincount(g, minlength=k), 1)
        inside = lambda v: v - (np.bincount(g, weights=v, minlength=k) / n)[g]
        x = np.column_stack([inside(np.nan_to_num(s[t, ok])), inside(np.nan_to_num(b[t, ok]))])
        z = inside(y[t, ok])
        out[t, ok] = z - x @ np.linalg.lstsq(x, z, rcond=None)[0]
    frame = pd.DataFrame(out, index=score.index, columns=score.columns)
    return fr.ranks(frame, frame.notna())


def tilt(score, risk, group, days):
    """Average bets of the first TOP names against all ranked stocks, on review days."""
    active, gap = [], []
    for t in days:
        row = score.iloc[t].dropna()
        if len(row) < 2 * fr.TOP:
            continue
        top = row.nlargest(fr.TOP).index
        mine, whole = (group[i].value_counts(normalize=True) for i in (top, row.index))
        active.append(mine.sub(whole, fill_value=0.).abs().sum() / 2)
        gap.append(risk.iloc[t][top].mean() - risk.iloc[t][row.index].mean())
    return dict(industry=round(float(np.mean(active)) * 100, 1), beta=round(float(np.mean(gap)), 2))


def evaluate(key, score, data, target, start, bench):
    span = slice(start, len(data["days"]) - fr.HORIZON - 1)
    ic = compute_fast_rank_ic(score, target).reindex(data["days"]).iloc[span]
    row = dict(score=key, label=NAMES[key], **lr._ic(ic, fr.HORIZON), deciles=fr.deciles(score.iloc[span], target.iloc[span]))
    for label, cost in (("net", 1.), ("double", 2.)):
        runs = [lr.simulate(score, data, start, fr.HORIZON, k, fr.TOP, cost, fr.KEEP) for k in fr.OFFSETS]
        ret = pd.concat([r for r, _ in runs], axis=1).mean(axis=1)
        row[label] = lr._stats(ret, bench[cost])
        if cost == 1.:
            excess = ret - bench[cost]
            row["te"] = round(float(excess.std() * math.sqrt(252) * 100), 2)
            row["turnover"] = round(float(np.mean([a["turnover"] for _, a in runs])), 1)
            row["years"] = {str(y): round(float(((1 + ret[i]).prod() - (1 + bench[cost][i]).prod()) * 100), 1)
                            for y, i in ret.groupby(ret.index.year).groups.items() if len(i) >= 60}
    return row, excess


def test_store(name, labels, log=print):
    began = time.monotonic()
    data = lr.build(*value_history.load(name))
    known = coverage(data, labels)
    if known < MIN_COVERAGE:
        raise ValueError(f"{name} 行业覆盖率 {known:.1%}，低于 {MIN_COVERAGE:.0%}")
    _, size = fr.raw_factors(data)
    combo = fr.scores(data)[1]["combo"]
    risk = beta(data).where(data["eligible"])
    group = groups(data["keys"], data["eligible"], labels)
    both = {"combo": combo, "controlled": remove_bets(combo, size, fr.ranks(risk, data["eligible"]), group)}
    log(f"{name} 打分完成，行业覆盖 {known:.1%}，{group.nunique()} 组  {time.monotonic() - began:.0f}s")
    first = int(np.argmax(data["eligible"].sum(axis=1).ge(100).to_numpy()))
    start, target = first + fr.YEAR + 20, lr.labels(data, fr.HORIZON)
    bench = {c: pd.concat([fr.held_benchmark(data, start, k, c) for k in fr.OFFSETS], axis=1).mean(axis=1) for c in (1., 2.)}
    rows, excess = [], {}
    for key, score in both.items():
        row, excess[key] = evaluate(key, score, data, target, start, bench)
        row["tilt"] = tilt(score, risk, group, range(start, len(data["days"]), fr.HORIZON))
        rows.append(row)
        log(f"{name} {NAMES[key]} 回放完成  {time.monotonic() - began:.0f}s")
    return dict(start=str(data["days"][start].date()), end=str(data["days"][-1].date()), coverage=round(known, 4),
                groups=int(group.nunique()), scores=rows), excess


def reproduced(parts):
    """The unchanged P34 row must match the earlier report, otherwise the comparison means nothing."""
    path = store.ROOT / "p34.json"
    if not path.exists():
        return None
    old = json.loads(path.read_text(encoding="utf-8"))["stores"]
    return all(old[n]["scores"][0]["net"] == p["scores"][0]["net"] and old[n]["scores"][0]["ic"] == p["scores"][0]["ic"]
               for n, p in parts.items())


def run(labels=None, log=print):
    began = time.monotonic()
    labels = load_industry() if labels is None else labels
    parts, excess = {}, {}
    for name in ("early", "main"):
        parts[name], excess[name] = test_store(name, labels, log)
    verdict = {}
    for i, key in enumerate(NAMES):
        rows = [p["scores"][i] for p in parts.values()]
        pooled = pd.concat([excess[n][key] for n in parts])
        test = lr.overlap_p_value(pooled, fr.HORIZON)
        years = [v for r in rows for v in r["years"].values()]
        checks = dict(ic=all(r["p"] <= .05 for r in rows), net=all(r["net"]["excess"] > 0 for r in rows),
                      double=all(r["double"]["excess"] > 0 for r in rows), pooled=test["p_value"] <= .05,
                      years=sum(v > 0 for v in years) >= .6 * len(years))
        verdict[key] = dict(label=NAMES[key], checks=checks, passed=all(checks.values()), pooled=test,
                            ir=round(float(pooled.mean() / pooled.std() * math.sqrt(252)), 2),
                            good_years=f"{sum(v > 0 for v in years)}/{len(years)}", worst_year=min(years))
    return dict(created=datetime.now().isoformat(timespec="seconds"), stores=parts, verdict=verdict,
                p34_reproduced=reproduced(parts), seconds=round(time.monotonic() - began))


def markdown(r):
    yes = {True: "过", False: "未过", None: "无旧报告"}
    out = ["# P35 控制风险后的选股检验", "",
           "选股因子、权重、持仓数和周期与 P34 相同，只去掉行业、贝塔和市值上的押注。判定只看「控制风险后」，原样一行用作对照。", "",
           f"P34 结果复现：{'一致' if r['p34_reproduced'] else yes[None] if r['p34_reproduced'] is None else '不一致'}", "",
           "| 组合 | IC | 跑赢基准 | 双倍成本 | 合并 p（要求 ≤ 0.05） | 合并信息比率 | 跑赢年份 | 最差年份 | 结论 |",
           "|---|---|---|---|---:|---:|---:|---:|---|"]
    for v in r["verdict"].values():
        c = v["checks"]
        out.append(f"| {v['label']} | {yes[c['ic']]} | {yes[c['net']]} | {yes[c['double']]} | {v['pooled']['p_value']:.3f} | {v['ir']:+.2f} | "
                   f"{v['good_years']} | {v['worst_year']:+.1f} | {yes[v['passed']]} |")
    for name, p in r["stores"].items():
        out += ["", f"## {PERIODS[name]} {p['start']} 至 {p['end']}，行业覆盖 {p['coverage']:.1%}", "",
                "| 组合 | IC | 年化收益 | 基准年化 | 年化超额 | 双倍成本超额 | 超额波动 | 信息比率 | 最大回撤 | 年换手（倍） | 行业偏离 | 贝塔差 |",
                "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
        out += [f"| {s['label']} | {s['ic']:+.4f} | {s['net']['ann']:+.2f}% | {s['net']['bench']:+.2f}% | {s['net']['excess']:+.2f}% | "
                f"{s['double']['excess']:+.2f}% | {s['te']:.1f}% | {s['net']['ir']:+.2f} | {s['net']['max_dd']:.1f}% | {s['turnover']:.1f} | "
                f"{s['tilt']['industry']:.0f}% | {s['tilt']['beta']:+.2f} |" for s in p["scores"]]
        years = list(p["scores"][0]["years"])
        out += ["", "逐年超额（百分点）", "", "| 组合 | " + " | ".join(years) + " |", "|---|" + "---:|" * len(years)]
        out += [f"| {s['label']} | " + " | ".join(f"{s['years'][y]:+.1f}" for y in years) + " |" for s in p["scores"]]
        out += ["", "按得分从低到高分十组，每组未来 20 日相对平均收益（%，未扣费）", "",
                "| 组合 | " + " | ".join(map(str, range(1, 11))) + " |", "|---|" + "---:|" * 10]
        out += [f"| {s['label']} | " + " | ".join(f"{d:+.2f}" for d in s["deciles"]) + " |" for s in p["scores"]]
    return "\n".join(out) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=("industry", "run"))
    if ap.parse_args().action == "industry":
        try:
            download_industry()
        except store.SourceError as exc:
            sys.exit(f"下载中断：{exc}")
        labels = load_industry()
        report = {}
        for name in ("early", "main"):
            data = lr.build(*value_history.load(name))
            report[name] = dict(coverage=round(coverage(data, labels), 4), groups=int(groups(data["keys"], data["eligible"], labels).nunique()))
        problems = [f"{n} 行业覆盖率 {v['coverage']:.1%}，低于 {MIN_COVERAGE:.0%}" for n, v in report.items() if v["coverage"] < MIN_COVERAGE]
        problems += [f"{n} 只有 {v['groups']} 个行业组" for n, v in report.items() if v["groups"] < 10]
        print(json.dumps(dict(labels=len(labels), **report, problems=problems), ensure_ascii=False, indent=1))
        sys.exit(1 if problems else 0)
    report = run(log=lambda m: print(m, flush=True))
    (store.ROOT / "p35.json").write_text(json.dumps(bt.sanitize_json(report), ensure_ascii=False, indent=1), encoding="utf-8")
    text = markdown(report)
    (store.ROOT / "p35.md").write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
