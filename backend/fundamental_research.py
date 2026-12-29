"""P34: a fixed, unfitted stock score tested on two separate periods. Offline, CPU only, no orders.

python -m backend.fundamental_research       report in data/long/p34.md and p34.json

All directions, weights and portfolio rules are set here before the 2007-2015 data is read.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import time

import numpy as np
import pandas as pd

from . import backtest_engine as bt, long_history as store, long_research as lr, value_history
from .factor_engine import SEED_FACTORS
from .validation_gate import compute_fast_rank_ic

HORIZON, TOP, KEEP = 20, 100, 200
YEAR = 244
OFFSETS = range(0, HORIZON, 4)
GROUPS = {"value": ("ep",), "quality": ("roe", "growth"), "calm": ("low_vol", "low_turn"), "reversal": ("rev20", "pv_div")}
SCORES = {"combo": ("综合", ("value", "quality", "calm", "reversal")), "fundamental": ("仅基本面", ("value", "quality")),
          "price": ("仅量价", ("calm", "reversal"))}
TITLES = dict(ep="盈利收益率 EP", roe="净资产收益率", growth="盈利同比改善", low_vol="60 日低波动", low_turn="20 日低换手",
              rev20="20 日反转", pv_div="量价背离")


def ranks(frame, eligible):
    return frame.replace([np.inf, -np.inf], np.nan).where(eligible).rank(axis=1, pct=True) * 2 - 1


def neutral(x, size):
    """Remove the linear effect of size rank on each day, then rank again."""
    s = size.where(x.notna())
    s = s.sub(s.mean(axis=1), axis=0)
    y = x.sub(x.mean(axis=1), axis=0)
    beta = (s * y).sum(axis=1) / (s * s).sum(axis=1).replace(0, np.nan)
    return ranks(y - s.mul(beta.fillna(0.), axis=0), x.notna())


def raw_factors(data):
    """Higher is always better. Only information printed on or before the signal day is used."""
    wide = lambda col: pd.DataFrame({k: data["frames"][k].set_index("date")[col] for k in data["keys"]}).reindex(
        index=data["days"], columns=data["keys"])
    close, mark = data["close"], data["mark"]
    pe, pb, turn = wide("peTTM"), wide("pbMRQ"), wide("turn")
    ep = 1 / pe.where(pe.ne(0))
    bp = 1 / pb.where(pb.gt(0))
    # Per-share values in back-adjusted units, so splits do not look like earnings changes.
    eps, bps = (close * ep).ffill(limit=60), close * bp
    ret = mark.pct_change(fill_method=None).where(close.notna())
    pv = next(f["code"] for f in SEED_FACTORS if f["name"] == "vol_price_corr_20")
    out = dict(ep=ep, roe=ep / bp, growth=(eps - eps.shift(YEAR)) / bps, low_vol=-ret.rolling(60, min_periods=40).std(),
               low_turn=-turn.rolling(20, min_periods=15).mean(), rev20=-(mark / mark.shift(20) - 1), pv_div=-lr.factor_matrix(pv, data))
    size = wide("amount").rolling(20, min_periods=10).sum() / turn.where(turn.gt(0)).rolling(20, min_periods=10).sum()
    return out, ranks(size, data["eligible"])


def scores(data):
    raw, size = raw_factors(data)
    single = {k: neutral(ranks(v, data["eligible"]), size) for k, v in raw.items()}

    def mean(frames, need):
        count = sum(f.notna().astype("int8") for f in frames)
        return (sum(f.fillna(0.) for f in frames) / count.where(count >= need)).where(data["eligible"])

    groups = {g: ranks(mean([single[n] for n in names], 1), data["eligible"]) for g, names in GROUPS.items()}
    return single, {k: mean([groups[g] for g in names], max(2, len(names) - 1)) for k, (_, names) in SCORES.items()}


def held_benchmark(data, start, offset, cost=1.):
    """What an investor gets from owning every eligible stock equally on the same schedule, after costs."""
    days, mark = data["days"], data["mark"].to_numpy()
    eligible = data["eligible"].to_numpy()
    out = np.zeros(len(days) - start)
    weight = np.zeros(mark.shape[1])
    for signal in range(start + offset, len(days) - 1, HORIZON):
        t = signal + 1
        want = np.where(eligible[signal], 1., 0.)
        want /= want.sum()
        change = want - weight
        buy, sell = lr.trade_costs(days[t])
        out[t - start] -= cost * (change.clip(min=0).sum() * buy - change.clip(max=0).sum() * sell)
        stop = min(t + HORIZON, len(days) - 1)
        held = want > 0
        path = (mark[t:stop + 1][:, held] / mark[t][held]) @ want[held]
        out[t + 1 - start:stop + 1 - start] += path[1:] / path[:-1] - 1
        weight = np.zeros_like(want)
        weight[held] = want[held] * mark[stop][held] / mark[t][held] / path[-1]
    return pd.Series(out, index=days[start:])


def deciles(score, target):
    """Mean next-period return of each score tenth minus the average stock, in percent, before costs."""
    y = target.where(score.notna())
    y = y.sub(y.mean(axis=1), axis=0)
    tenth = np.ceil(score.where(y.notna()).rank(axis=1, pct=True) * 10)
    return [round(float(y.where(tenth.eq(d)).mean(axis=1).mean() * 100), 2) for d in range(1, 11)]


def test_store(name, log=print):
    began = time.monotonic()
    days, mask, frames = value_history.load(name)
    data = lr.build(days, mask, frames)
    single, combined = scores(data)
    log(f"{name} 因子完成  {time.monotonic() - began:.0f}s")
    first = int(np.argmax(data["eligible"].sum(axis=1).ge(100).to_numpy()))
    start, target = first + YEAR + 20, lr.labels(data, HORIZON)
    span = slice(start, len(days) - HORIZON - 1)
    factors = [dict(name=k, title=TITLES[k], **lr._ic(compute_fast_rank_ic(f, target).reindex(days).iloc[span], HORIZON))
               for k, f in single.items()]
    lr._holm(factors)
    average = lambda runs: pd.concat(runs, axis=1).mean(axis=1)
    bench = {c: average([held_benchmark(data, start, k, c) for k in OFFSETS]) for c in (1., 2.)}
    rows, excess = [], {}
    for key, score in combined.items():
        row = dict(score=key, label=SCORES[key][0], **lr._ic(compute_fast_rank_ic(score, target).reindex(days).iloc[span], HORIZON),
                   deciles=deciles(score.iloc[span], target.iloc[span]))
        for label, cost in (("net", 1.), ("double", 2.)):
            runs = [lr.simulate(score, data, start, HORIZON, k, TOP, cost, KEEP) for k in OFFSETS]
            ret = average([r for r, _ in runs])
            row[label] = lr._stats(ret, bench[cost])
            if cost == 1.:
                excess[key] = ret - bench[cost]
                row["starts"] = [lr._stats(r, held_benchmark(data, start, k))["excess"] for k, (r, _) in zip(OFFSETS, runs)]
                row["account"] = {k: round(float(np.mean([a[k] for _, a in runs])), 1) for k in runs[0][1]}
                row["years"] = {str(y): round(float(((1 + ret[i]).prod() - (1 + bench[cost][i]).prod()) * 100), 1)
                                for y, i in ret.groupby(ret.index.year).groups.items() if len(i) >= 60}
        rows.append(row)
        log(f"{name} {SCORES[key][0]} 回放完成  {time.monotonic() - began:.0f}s")
    lr._holm(rows)
    return dict(start=str(days[start].date()), end=str(days[-1].date()), stocks=len(data["keys"]), factors=factors, scores=rows,
                daily_bench=lr._stats(bench[1.], lr.benchmark(data, start))["bench"]), excess


def run(log=print):
    began = time.monotonic()
    parts, excess = {}, {}
    for name in ("early", "main"):
        parts[name], excess[name] = test_store(name, log)
    verdict = {}
    for i, key in enumerate(SCORES):
        rows = [parts[n]["scores"][i] for n in parts]
        # The two periods do not overlap, so their daily excess returns can be tested together.
        pooled = lr.overlap_p_value(pd.concat([excess[n][key] for n in parts]), HORIZON)
        years = [v for r in rows for v in r["years"].values()]
        checks = dict(ic=all(r["p_holm"] <= .05 for r in rows), net=all(r["net"]["excess"] > 0 for r in rows),
                      double=all(r["double"]["excess"] > 0 for r in rows), pooled=pooled["p_value"] <= .10,
                      years=sum(v > 0 for v in years) >= .6 * len(years))
        verdict[key] = dict(label=SCORES[key][0], checks=checks, passed=all(checks.values()), pooled=pooled,
                            good_years=f"{sum(v > 0 for v in years)}/{len(years)}")
    return dict(created=datetime.now().isoformat(timespec="seconds"), horizon=HORIZON, top=TOP, keep=KEEP, stores=parts,
                verdict=verdict, seconds=round(time.monotonic() - began))


def markdown(r):
    yes = {True: "过", False: "未过"}
    names = {"early": "早期（从未用过的数据）", "main": "近期"}
    out = ["# P34 固定规则选股检验", "",
           f"沪深 300 与中证 500 历史成分，持有 {r['top']} 只，每 {r['horizon']} 个交易日检查一次，跌出前 {r['keep']} 名才卖出。基准为同一批股票等权持有，同样计费。", "",
           "| 组合 | IC | 跑赢基准 | 双倍成本 | 合并 p | 跑赢年份 | 结论 |", "|---|---|---|---|---:|---:|---|"]
    for v in r["verdict"].values():
        c = v["checks"]
        out.append(f"| {v['label']} | {yes[c['ic']]} | {yes[c['net']]} | {yes[c['double']]} | {v['pooled']['p_value']:.3f} | {v['good_years']} | {yes[v['passed']]} |")
    for name, p in r["stores"].items():
        out += ["", f"## {names[name]} {p['start']} 至 {p['end']}，{p['stocks']} 只", "",
                "| 组合 | IC | 校正 p | 年化收益 | 基准年化 | 年化超额 | 双倍成本超额 | 最大回撤 | 年换手（倍） |", "|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
        out += [f"| {s['label']} | {s['ic']:+.4f} | {s['p_holm']:.3f} | {s['net']['ann']:+.2f}% | {s['net']['bench']:+.2f}% | {s['net']['excess']:+.2f}% | "
                f"{s['double']['excess']:+.2f}% | {s['net']['max_dd']:.1f}% | {s['account']['turnover']:.1f} |" for s in p["scores"]]
        years = list(p["scores"][0]["years"])
        out += ["", "逐年超额（百分点）", "", "| 组合 | " + " | ".join(years) + " |", "|---|" + "---:|" * len(years)]
        out += [f"| {s['label']} | " + " | ".join(f"{s['years'][y]:+.1f}" for y in years) + " |" for s in p["scores"]]
        out += ["", f"按得分从低到高分十组，每组未来 {r['horizon']} 日相对平均收益（%，未扣费）", "",
                "| 组合 | " + " | ".join(map(str, range(1, 11))) + " |", "|---|" + "---:|" * 10]
        out += [f"| {s['label']} | " + " | ".join(f"{d:+.2f}" for d in s["deciles"]) + " |" for s in p["scores"]]
        out += ["", "| 因子 | IC | t | 校正 p | IC 为正的年份 |", "|---|---:|---:|---:|---:|"]
        out += [f"| {f['title']} | {f['ic']:+.4f} | {f['t']:+.2f} | {f['p_holm']:.3f} | {f['positive_years']} |" for f in p["factors"]]
    return "\n".join(out) + "\n"


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    report = run(log=lambda m: print(m, flush=True))
    (store.ROOT / "p34.json").write_text(json.dumps(bt.sanitize_json(report), ensure_ascii=False, indent=1), encoding="utf-8")
    text = markdown(report)
    (store.ROOT / "p34.md").write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
