"""Long point-in-time test of the existing factors and models. Offline, CPU only, no orders.

python -m backend.long_research            report in data/long/report.json and report.md

The current factors were chosen on data after 2023-08. Everything before that is therefore the
cleaner test, and the later window is shown only as already-seen data.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime
import hashlib
import json
import math
import sqlite3
import time

import numpy as np
import pandas as pd

from . import backtest_engine as bt, long_history as store
from .config import DB_PATH
from .factor_engine import SEED_FACTORS, FactorExecutionError, execute_factor_safe
from .gate_policy import overlap_p_value
from .validation_gate import compute_fast_rank_ic

SEEN_FROM = pd.Timestamp("2023-08-01")
WARMUP = 250        # Sessions of matured IC before the first model score.
MIN_BARS = 120      # A stock needs this much history before it can be ranked.
HORIZONS = (5, 20)
TOP = 50
COMMISSION, SLIPPAGE = .00025, .001
STAMP_CUT = pd.Timestamp("2023-08-28")
GEM_WIDE = pd.Timestamp("2020-08-24")
MODELS = {"equal": "种子等权", "seed": "种子 ICIR", "icir": "活跃 ICIR", "prism_moe": "PRISM", "lgbm": "LightGBM"}


def stored_factors():
    """Read-only. Seeds are always included."""
    rows = {}
    if DB_PATH.exists():
        with closing(sqlite3.connect(f"{DB_PATH.resolve().as_uri()}?mode=ro", uri=True)) as c:
            if c.execute("SELECT 1 FROM sqlite_master WHERE name='factors'").fetchone():
                for name, title, code, status in c.execute(
                        "SELECT name,title,code,status FROM factors WHERE status IN ('active','candidate') ORDER BY id"):
                    rows[code] = dict(name=name, title=title, code=code, status=status, seed=False)
    for f in SEED_FACTORS:
        old = rows.get(f["code"])
        rows[f["code"]] = dict(name=f["name"], title=f["title"], code=f["code"],
                               status=old["status"] if old else "seed", seed=True)
    return list(rows.values())


def limit_width(keys, days, st):
    """Daily price limit by board and date. Special-treatment names use the tighter 5%."""
    width = pd.DataFrame(.10, index=days, columns=keys)
    codes = pd.Index([k[-6:] for k in keys])
    star = codes.str.startswith(("688", "689"))
    gem = codes.str.startswith(("300", "301", "302"))
    width.loc[:, star] = .20
    width.loc[days >= GEM_WIDE, gem] = .20
    return width.mask(st & ~(star | gem), .05)


def trade_costs(day):
    """One-way buy and sell cost. Stamp duty follows its history, commission and slippage stay at today's level."""
    base = COMMISSION + SLIPPAGE
    if day < pd.Timestamp("2008-09-19"):
        both = .003 if day < pd.Timestamp("2008-04-24") else .001
        return base + both, base + both
    return base, base + (.0005 if day >= STAMP_CUT else .001)


def build(days, mask, frames):
    keys = list(mask.columns)

    def wide(col):
        return pd.DataFrame({k: frames[k].set_index("date")[col] for k in keys}).reindex(index=days, columns=keys)

    open_, close = wide("open"), wide("close")
    st = wide("st").eq(True)
    mark = close.ffill()
    prev = mark.shift(1)
    width = limit_width(keys, days, st)
    # A half-tick tolerance, since back-adjusted ratios are not rounded to the cent.
    locked_up = open_ >= prev * (1 + width) * .9985
    locked_down = open_ <= prev * (1 - width) * 1.0015
    age = close.notna().cumsum()
    eligible = mask & close.notna() & ~st & age.ge(MIN_BARS)
    return dict(days=days, keys=keys, frames=frames, open=open_, close=close, mark=mark, locked_up=locked_up,
                locked_down=locked_down, eligible=eligible, member=mask)


def labels(data, horizon):
    """Next open to the open h sessions later. A halted exit is marked at the last close."""
    entry = data["open"].shift(-1).where(~data["locked_up"].shift(-1, fill_value=False))
    leave = data["open"].fillna(data["mark"]).shift(-1 - horizon)
    return (leave / entry - 1).where(data["eligible"])


def factor_matrix(code, data):
    columns = {}
    for k in data["keys"]:
        f = data["frames"][k]
        if len(f) < MIN_BARS:
            continue
        columns[k] = pd.Series(execute_factor_safe(code, f).to_numpy(dtype="float32"), index=pd.DatetimeIndex(f["date"]))
    raw = pd.DataFrame(columns).reindex(index=data["days"], columns=data["keys"]).where(data["eligible"])
    # Ranks already bound outliers, so no separate winsorizing step is needed.
    return (raw.rank(axis=1, pct=True) * 2 - 1).astype("float32")


def lgbm_scores(norm, target, start, horizon, *, refit=60, window=750):
    names = list(norm)
    cube = np.stack([norm[n].to_numpy() for n in names], axis=2)
    y = target.to_numpy(dtype="float32")
    out = np.full(y.shape, np.nan, dtype="float32")
    usable = np.isfinite(cube).any(axis=2)
    for g in range(start, len(y), refit):
        stop = g - horizon  # The label of row stop-1 exits at the open of session g.
        rows = slice(max(0, stop - window), stop)
        fit = usable[rows] & np.isfinite(y[rows])
        if fit.sum() < 5000:
            continue
        model = bt._new_lgbm(-1)
        model.fit(np.nan_to_num(cube[rows][fit]), y[rows][fit])
        block = slice(g, min(g + refit, len(y)))
        out[block][usable[block]] = model.predict(np.nan_to_num(cube[block][usable[block]]))
    return pd.DataFrame(out, index=target.index, columns=target.columns)


def simulate(score, data, start, horizon, offset, top=TOP, cost=1., keep=None):
    """Daily cash account. Signals at the close, orders at the next open, T+1 by construction.

    With keep, a holding is sold only after it falls out of the first keep names.
    """
    days = data["days"]
    open_, mark = data["open"].to_numpy(), data["mark"].to_numpy()
    up, down = data["locked_up"].to_numpy(), data["locked_down"].to_numpy()
    s = score.to_numpy(dtype="float64")
    last_bar = np.array([data["close"][k].last_valid_index() or days[0] for k in data["keys"]], dtype="datetime64[ns]")
    values = days.to_numpy(dtype="datetime64[ns]")
    shares = np.zeros(s.shape[1])
    selling = np.zeros(s.shape[1], bool)
    cash, nav = 1., [1.]
    traded = blocked_buy = blocked_sell = 0
    target = None
    for t in range(start + 1, len(days)):
        if (t - 1 - start) % horizon == offset % horizon:  # Yesterday's close was a signal.
            row = s[t - 1]
            ok = np.flatnonzero(np.isfinite(row))
            if len(ok) >= top * 2:
                order = ok[np.argsort(-row[ok], kind="stable")]
                target = np.zeros(len(row), bool)
                if keep:
                    stay = np.zeros(len(row), bool)
                    stay[order[:keep]] = True
                    stay &= shares > 0
                    fresh = order[shares[order] <= 0][:max(0, top - int(stay.sum()))]
                    target[stay] = target[fresh] = True
                else:
                    target[order[:top]] = True
                selling = (shares > 0) & ~target
                buying = target & (shares <= 0)
            else:
                target, selling, buying = None, shares > 0, None
        else:
            buying = None
        price = open_[t]
        buy_cost, sell_cost = (cost * c for c in trade_costs(days[t]))
        ended = selling & (values[t] > last_bar)  # Delisted or merged. Settle at the last close.
        can = selling & np.isfinite(price) & ~down[t]
        blocked_sell += int((selling & ~can & ~ended).sum())
        for where, px in ((can, price), (ended, mark[t])):
            if where.any():
                gross = float((shares[where] * px[where]).sum())
                cash += gross * (1 - sell_cost)
                traded += gross / nav[-1]
                shares[where] = 0
                selling[where] = False
        if buying is not None and buying.any():
            fill = buying & np.isfinite(price) & ~up[t]
            blocked_buy += int((buying & ~fill).sum())
            slots = int(buying.sum())
            # A blocked slot stays in cash. It is not spread over the others.
            each = min(nav[-1] / top, cash / slots)
            if fill.any() and each > 0:
                shares[fill] = each / (price[fill] * (1 + buy_cost))
                cash -= each * int(fill.sum())
                traded += each * int(fill.sum()) / nav[-1]
        held = shares > 0
        nav.append(cash + float((shares[held] * mark[t][held]).sum()))
    series = pd.Series(nav, index=days[start:])
    years = max(1e-9, (len(series) - 1) / 252)
    return series.pct_change().fillna(0.), dict(turnover=traded / 2 / years, blocked_buy=blocked_buy, blocked_sell=blocked_sell)


def benchmark(data, start):
    """Equal-weight members, rebalanced daily at the close and free of costs. A demanding reference."""
    member = data["eligible"].shift(1, fill_value=False)
    ret = data["mark"].pct_change(fill_method=None).where(member)
    out = ret.mean(axis=1).iloc[start:].fillna(0.)
    out.iloc[0] = 0.  # The account is still in cash on the first signal day.
    return out


def _stats(ret, bench):
    nav = (1 + ret).cumprod()
    years = max(1e-9, len(ret) / 252)
    excess = ret - bench
    sd = excess.std()
    t = overlap_p_value(excess, 10)
    ann = lambda r: float(((1 + r).prod() ** (1 / years) - 1) * 100)
    return dict(days=len(ret), ann=round(ann(ret), 2), bench=round(ann(bench), 2), excess=round(ann(ret) - ann(bench), 2),
                ir=round(float(excess.mean() / sd * math.sqrt(252)), 2) if sd > 0 else 0.,
                max_dd=round(float((nav / nav.cummax() - 1).min() * 100), 2), p=t["p_value"])


def _ic(series, horizon):
    x = series.dropna()
    t = overlap_p_value(x, horizon)
    by_year = x.groupby(x.index.year).mean()
    return dict(ic=round(float(x.mean()), 4) if len(x) else 0., days=len(x), t=t["t_stat"], p=t["p_value"],
                positive_years=f"{int((by_year > 0).sum())}/{len(by_year)}")


def _holm(items):
    """Family-wise correction inside one table."""
    order = sorted(items, key=lambda r: r["p"])
    worst = 0.
    for i, row in enumerate(order):
        worst = max(worst, min(1., row["p"] * (len(order) - i)))
        row["p_holm"] = round(worst, 4)


def run(top=TOP, horizons=HORIZONS, models=tuple(MODELS), log=print):
    began = time.monotonic()
    days, mask, frames = store.load()
    data = build(days, mask, frames)
    factors = stored_factors()
    norm, failed = {}, []
    for i, f in enumerate(factors, 1):
        try:
            norm[f["name"]] = factor_matrix(f["code"], data)
        except FactorExecutionError as exc:
            failed.append(dict(name=f["name"], error=str(exc)[:120]))
        log(f"因子 {i}/{len(factors)} {f['name']}  {time.monotonic() - began:.0f}s")
    seeds = [f["name"] for f in factors if f["seed"] and f["name"] in norm]
    active = [f["name"] for f in factors if f["status"] in ("active", "seed") and f["name"] in norm] or seeds
    clean_end = int(days.searchsorted(SEEN_FROM))
    first = int(np.argmax(data["eligible"].sum(axis=1).ge(100).to_numpy()))
    report = dict(created=datetime.now().isoformat(timespec="seconds"), start=str(days[0].date()), end=str(days[-1].date()),
                  stocks=len(data["keys"]), top=top, failed=failed, horizons={},
                  factors_hash=hashlib.sha256("".join(sorted(f["code"] for f in factors)).encode()).hexdigest()[:12])
    for h in horizons:
        lag = h + 1
        target = labels(data, h)
        windows = {"clean": slice(first, clean_end - lag), "seen": slice(clean_end, len(days) - lag)}
        ics = {n: compute_fast_rank_ic(m, target).reindex(days) for n, m in norm.items()}
        table = []
        for f in factors:
            if f["name"] in ics:
                table.append(dict(name=f["name"], title=f["title"], status=f["status"], **_ic(ics[f["name"]].iloc[windows["clean"]], h),
                                  seen=_ic(ics[f["name"]].iloc[windows["seen"]], h)))
        _holm(table)
        start = first + WARMUP
        panel = dict(dates=days, symbols=data["keys"], close=data["close"].where(data["member"]))
        pick = lambda names: {n: norm[n] for n in names}
        scores = {}
        for model in models:
            if model == "equal":
                total, count = 0., 0
                for n in seeds:
                    total, count = total + norm[n].fillna(0.), count + norm[n].notna().astype("int8")
                scores[model] = (total / count.where(count > 0)).astype("float32")
            elif model in ("seed", "icir"):
                names = seeds if model == "seed" else active
                scores[model], _ = bt._build_icir_scores(pick(names), ics, panel, start, h, score_training=False,
                                                         adaptive=model == "icir")
            elif model == "prism_moe":
                scores[model], *_ = bt._build_prism_moe_scores(pick(active), ics, panel, start, h,
                                                               use_cached_sentiment=False, score_training=False)
            else:
                scores[model] = lgbm_scores(pick(active), target, start, h)
            scores[model] = scores[model].where(data["eligible"])
            log(f"{h} 日 {MODELS[model]} 打分完成  {time.monotonic() - began:.0f}s")
        bench = benchmark(data, start)
        cut = clean_end - start
        rows = []
        for model, score in scores.items():
            ic = compute_fast_rank_ic(score, target).reindex(days)
            row = dict(model=model, label=MODELS[model],
                       **_ic(ic.iloc[start:clean_end - lag], h), seen_ic=_ic(ic.iloc[windows["seen"]], h))
            step = max(1, h // 5)
            for name, cost in (("net", 1.), ("double", 2.)):
                runs = [simulate(score, data, start, h, k, top, cost) for k in range(0, h, step)]
                daily = pd.concat([r for r, _ in runs], axis=1)
                mean = daily.mean(axis=1)
                row[name] = dict(clean=_stats(mean.iloc[:cut], bench.iloc[:cut]), seen=_stats(mean.iloc[cut:], bench.iloc[cut:]))
                if cost == 1.:
                    row["starts"] = [_stats(daily.iloc[:cut, j], bench.iloc[:cut])["excess"] for j in range(daily.shape[1])]
                    row["account"] = {k: round(float(np.mean([a[k] for _, a in runs])), 1) for k in runs[0][1]}
                    ex = (mean - bench)
                    row["years"] = {str(y): round(float(((1 + mean[i]).prod() - (1 + bench[i]).prod()) * 100), 1)
                                    for y, i in ex.groupby(ex.index.year).groups.items() if len(i) >= 60}
            rows.append(row)
            log(f"{h} 日 {MODELS[model]} 回放完成  {time.monotonic() - began:.0f}s")
        _holm(rows)
        for row in rows:
            clean_years = [v for y, v in row["years"].items() if int(y) < SEEN_FROM.year]
            row["checks"] = dict(ic=row["p_holm"] <= .05, net=row["net"]["clean"]["excess"] > 0 and row["net"]["clean"]["p"] <= .10,
                                 double=row["double"]["clean"]["excess"] > 0,
                                 years=sum(v > 0 for v in clean_years) >= .6 * len(clean_years),
                                 seen=row["double"]["seen"]["excess"] > 0)
            row["passed"] = all(row["checks"].values())
        report["horizons"][str(h)] = dict(clean=[str(days[start].date()), str(days[clean_end - 1].date())],
                                          factors=table, models=rows)
    report["seconds"] = round(time.monotonic() - began)
    return report


def markdown(r):
    out = [f"# 长样本检验 {r['start']} 至 {r['end']}", "",
           f"沪深 300 与中证 500 历史成分，共 {r['stocks']} 只，持有前 {r['top']} 名。2023-08 之前没有参与过现有因子的筛选，以它为准。之后的数据已经用过，只作对照。", ""]
    mark = {True: "过", False: "未过"}
    for h, part in r["horizons"].items():
        out += [f"## 持有 {h} 日", "", f"模型检验区间 {part['clean'][0]} 至 {part['clean'][1]}，收益已扣费，超额相对成分股等权。", "",
                "| 模型 | IC | 校正 p | 年化超额 | 双倍成本超额 | 最大回撤 | 年换手（倍） | 已见区间超额 | 结论 |", "|---|---:|---:|---:|---:|---:|---:|---:|---|"]
        for m in part["models"]:
            out.append(f"| {m['label']} | {m['ic']:+.4f} | {m['p_holm']:.3f} | {m['net']['clean']['excess']:+.2f}% | {m['double']['clean']['excess']:+.2f}% | "
                       f"{m['net']['clean']['max_dd']:.1f}% | {m['account']['turnover']:.1f} | {m['net']['seen']['excess']:+.2f}% | {mark[m['passed']]} |")
        years = list(part["models"][0]["years"])
        out += ["", "逐年超额（百分点）", "", "| 模型 | " + " | ".join(years) + " |", "|---|" + "---:|" * len(years)]
        out += [f"| {m['label']} | " + " | ".join(f"{m['years'][y]:+.1f}" for y in years) + " |" for m in part["models"]]
        out += ["", "| 因子 | 状态 | IC | t | 校正 p | 正收益年份 | 已见区间 IC |", "|---|---|---:|---:|---:|---:|---:|"]
        out += [f"| {f['title']} | {f['status']} | {f['ic']:+.4f} | {f['t']:+.2f} | {f['p_holm']:.3f} | {f['positive_years']} | {f['seen']['ic']:+.4f} |"
                for f in sorted(part["factors"], key=lambda f: -f["ic"])]
        out.append("")
    if r["failed"]:
        out += ["未能计算的因子：" + "、".join(f["name"] for f in r["failed"]), ""]
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--top", type=int, default=TOP)
    ap.add_argument("--horizons", type=int, nargs="+", default=list(HORIZONS))
    ap.add_argument("--models", nargs="+", choices=list(MODELS), default=list(MODELS))
    args = ap.parse_args()
    report = run(args.top, tuple(args.horizons), tuple(args.models), log=lambda m: print(m, flush=True))
    (store.ROOT / "report.json").write_text(json.dumps(bt.sanitize_json(report), ensure_ascii=False, indent=1), encoding="utf-8")
    text = markdown(report)
    (store.ROOT / "report.md").write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
