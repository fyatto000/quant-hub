"""P11 matched shadow risk experiment. Inputs are frozen on the recording day."""
from collections import Counter
from itertools import combinations
import math

import pandas as pd

from .config import FUNDAMENTALS_PARQUET_PATH
from .fundamentals_store import _read_raw_fundamentals

VERSION = "risk-v1"
LIMIT = .06
UNKNOWN = "未分类"


def industries(symbols, now, path=FUNDAMENTALS_PARQUET_PATH):
    # Only industry labels have a 30-day lifetime here. Never reuse stale financial ratios.
    data = pd.concat([_read_raw_fundamentals(path.with_suffix(".history.parquet")),
                      _read_raw_fundamentals(path)], ignore_index=True)
    if data.empty:
        return {}
    cutoff = now.timestamp()
    valid = (data.symbol.isin(symbols) & data.updated_ts.between(cutoff - 30*86400, cutoff)
             & data.source.notna() & ~data.source.isin(["", "stub"]) & ~data.is_etf & ~data.is_index)
    latest = data[valid].sort_values("updated_ts").drop_duplicates("symbol", keep="last")
    return {r.symbol: r.industry.strip() for r in latest.itertuples()
            if isinstance(r.industry, str) and r.industry.strip()}


def market(frames, mapping, day):
    """Peer universe only. Sector turnover is a proxy, never signed order flow."""
    close = pd.DataFrame({s: f.set_index("date").close for s, f in frames.items()}).sort_index().loc[:day].tail(100)
    n = len(frames)
    result = {"day": day, "regime": "样本不足", "cap": 1., "size": n, "mapped": len(mapping),
              "breadth": None, "trend": None, "vol": None, "rotation": []}
    if len(close) < 26:
        return result
    valid = close.iloc[-26:].notna().all()
    if valid.sum() < .8*n:
        return result
    prices = close.loc[:, valid]
    breadth = float((prices.iloc[-1] > prices.iloc[-20:].mean()).mean())
    trend = float((prices.iloc[-1]/prices.iloc[-21] - 1).mean())
    daily = prices.pct_change(fill_method=None).mean(axis=1)
    vol = daily.rolling(20).std() * math.sqrt(252)
    level = float(vol.iloc[-1])
    baseline = vol.iloc[:-1].dropna()
    high = len(baseline) >= 40 and level > baseline.quantile(.8)
    five = prices.iloc[-1]/prices.iloc[-6] - 1
    if high and five.mean() < 0 and breadth < .40:
        regime, cap = "高波动下行", .5
    elif breadth < .4 and trend < 0:
        regime, cap = "普遍走弱", .75
    elif breadth >= .6 and trend > 0:
        regime, cap = "广泛上行", 1.
    else:
        regime, cap = "震荡分化", 1.
    result.update(regime=regime, cap=cap, breadth=breadth, trend=trend, vol=level)
    if len(mapping) < .8*n or not all("volume" in f for f in frames.values()):
        return result
    volume = pd.DataFrame({s: f.set_index("date").volume for s, f in frames.items()})
    amount = prices.iloc[-25:] * volume.reindex(index=prices.index[-25:], columns=prices.columns)
    # Require the same stocks in both non-overlapping windows.
    amount = amount.loc[:, (amount > 0).all() & (amount < math.inf).all()]
    if amount.shape[1] < .8*n:
        return result
    shares = amount.div(amount.sum(axis=1), axis=0)
    for sector in sorted(set(mapping.values())):
        group = [s for s in shares if mapping.get(s) == sector]
        if len(group) < 3:
            continue
        participation = shares[group].sum(axis=1)
        delta = float(participation.iloc[-5:].mean() - participation.iloc[:-5].mean())
        excess = float(five[group].mean() - five[shares.columns].mean())
        direction = ("升温" if delta >= .005 and excess > 0 else
                     "降温" if delta <= -.005 and excess < 0 else "中性")
        result["rotation"].append(dict(name=sector, count=len(group), delta=delta,
                                       excess=excess, direction=direction))
    result["rotation"].sort(key=lambda r: -r["delta"])
    return result


def new(books, capital, day):
    unit = capital / len(books)
    return {"start": day, "initial": capital, "version": VERSION, "returns": [],
            "reserve": {"guarded": 0., "base": 0.},
            "rows": {k: {"guarded": unit, "base": unit, "nav": None, "held": False,
                         "reason": "等待新周期", "day": None} for k in books}}


def _total(state, side):
    return state["reserve"][side] + sum(r[side] for r in state["rows"].values())


def mark(state, books, event):
    # Both accounts follow the same after-cost P9 unit returns. No historical allocations.
    changes = {}
    for key in event["records"]:
        row = state["rows"][key]
        if row["nav"] is None:
            continue
        book = books[key]
        nav = book["accounts"]["guard"]["nav"]
        growth = nav/row["nav"]
        row["base"] *= growth
        row["guarded"] *= growth
        held = bool(book["cycle"] and book["cycle"]["plans"]["guard"]["positions"])
        if held or row["held"]:
            changes[key] = growth - 1
        row.update(nav=nav if book["cycle"] else None, held=held)
    state["returns"] = (state["returns"] + [changes])[-60:]
    event["risk"] = {k: round(_total(state, k), 2) for k in ("guarded", "base")}


def pairs(history, baskets):
    rows = []
    for a, b in combinations(sorted(baskets), 2):
        matched = [(e[a], e[b]) for e in history if a in e and b in e]
        corr = None
        if len(matched) >= 20:
            x, y = pd.DataFrame(matched).values.T
            if min(x.std(), y.std()) > 1e-10:
                corr = float(pd.Series(x).corr(pd.Series(y)))
        overlap = sum(min(w, baskets[b].get(s, 0.)) for s, w in baskets[a].items())
        flag = overlap >= .6 or (corr is not None and corr >= .75)
        rows.append(dict(a=a, b=b, samples=len(matched), corr=corr, overlap=overlap, flag=flag))
    return rows


def _losses(values, mapping):
    # A separate scenario per sector and symbol avoids missing a change in the worst name.
    gross = sum(values.values())
    sectors = Counter()
    for s, v in values.items():
        sectors[mapping.get(s, UNKNOWN)] += v
    result = {("全池下跌 8%", ""): .08*gross}
    for sector in set(mapping.values()) | {UNKNOWN}:
        result[("行业下跌 15% · 其余 3%", sector)] = .03*gross + .12*sectors[sector]
    for s, v in values.items():
        result[("单股连续两日下跌 10%", s)] = .19*v
    return result


def stress(values, mapping, total):
    worst = {}
    for (kind, name), value in _losses(values, mapping).items():
        if kind not in worst or value > worst[kind]["loss"]:
            worst[kind] = {"scenario": kind, "name": name if value else "",
                           "loss": value, "ratio": value/total}
    return list(worst.values())


def headroom(locked, proposed, mapping, total):
    fixed = _losses(locked, mapping)
    if max(fixed.values()) > LIMIT*total:
        return 0.
    extra = _losses(proposed, mapping)
    return max(0., min([1.] + [(LIMIT*total-fixed.get(k, 0.))/v for k, v in extra.items() if v > 0]))


def _positions(state, books):
    values = Counter()
    for key, row in state["rows"].items():
        if row["nav"] and books[key]["cycle"]:
            plan = books[key]["cycle"]["plans"]["guard"]
            for s, value in plan["positions"].items():
                values[s] += value * row["guarded"]/row["nav"]
    return values


def _available(state, free, side):
    return state["reserve"][side] + sum(state["rows"][k][side] for k in free)


def _plan(state, free, side, shares):
    total = _total(state, side)
    desired = sum(shares.values()) * total
    scale = min(1., _available(state, free, side)/desired) if desired else 1.
    return {k: total*w*scale for k, w in shares.items()}


def review(state, books, allocation, frames, frozen, day, now):
    if state["version"] != VERSION:
        raise ValueError("影子风险规则版本不一致")
    free = sorted(frozen)
    mapping = industries(list(frames), now) if str(now.date()) == day else {}
    context = market(frames, mapping, day)
    cold = {r["name"] for r in context["rotation"] if r["direction"] == "降温"}
    total = _total(state, "guarded")
    locked = _positions(state, books)
    baskets = {}
    for key, book in books.items():
        cycle = book["cycle"]
        if not cycle:
            continue
        plan = cycle["plans"]["guard"]
        if key in free and plan["target"] > 0:
            picks = cycle["snapshot"]["picks"]
            baskets[key] = {p["symbol"]: 1/len(picks) for p in picks}
        elif plan["positions"] and state["rows"][key]["guarded"] and state["rows"][key]["nav"]:
            gross = sum(plan["positions"].values())
            baskets[key] = {k: v/gross for k, v in plan["positions"].items()}
    links = pairs(state["returns"], baskets)
    dynamic = allocation["rows"]
    budget = sum(r["value"] for r in dynamic.values()) + allocation["reserve"]
    weights = {k: dynamic[k]["value"]/budget for k in free}
    base = _plan(state, free, "base", weights)
    proposed = {}
    reasons = {k: [] for k in free}
    for k in free:
        multiplier = context["cap"]
        if multiplier < 1:
            reasons[k].append(context["regime"])
        if any(r["flag"] and k in (r["a"], r["b"]) and
               dynamic[r["a"]]["value"] > 0 and dynamic[r["b"]]["value"] > 0 for r in links):
            multiplier *= .75
            reasons[k].append("策略相关或持仓重叠")
        if sum(w for s, w in baskets.get(k, {}).items() if mapping.get(s) in cold) >= .4:
            multiplier *= .8
            reasons[k].append("降温行业集中")
        proposed[k] = weights[k]*multiplier
    guarded = _plan(state, free, "guarded", proposed)
    added = Counter()
    for k, value in guarded.items():
        target = books[k]["cycle"]["plans"]["guard"]["target"]
        for symbol, weight in baskets.get(k, {}).items():
            added[symbol] += value*weight*target
    scale = headroom(locked, added, mapping, total)
    for k in free:
        if scale < 1 and k in baskets and guarded[k]:
            guarded[k] *= scale
            reasons[k].append("压力上限")
        if not weights[k]:
            reasons[k] = ["上游预算为零"]
        elif k not in baskets:
            reasons[k] = ["上游空仓"]
        state["rows"][k].update(nav=books[k]["accounts"]["guard"]["nav"], day=day,
                                reason=" · ".join(reasons[k]) or "按对照预算")
    for side, plans in (("base", base), ("guarded", guarded)):
        before = _total(state, side)
        state["reserve"][side] = max(0., _available(state, free, side)-sum(plans.values()))
        for key, value in plans.items():
            state["rows"][key][side] = value
        if not math.isclose(_total(state, side), before, rel_tol=1e-10):
            raise ValueError("压力测试资金不守恒")
    projected = locked + Counter({s: v*scale for s, v in added.items()})
    state["analysis"] = {"market": context, "industries": mapping, "pairs": links,
                         "scale": scale, "limit": LIMIT, "active": sum(locked.values())/total,
                         "planned": sum(projected.values())/total,
                         "current": stress(locked, mapping, total),
                         "projected": stress(projected, mapping, total)}
    if free:
        state["last"] = {"day": day, "keys": free, "scale": scale,
                         "planned": sum(projected.values())/total}


def report(state):
    if not state or "analysis" not in state:
        return None
    total, base = _total(state, "guarded"), _total(state, "base")
    return {**state["analysis"], "start": state["start"], "last": state.get("last"),
            "version": state["version"], "guarded": round(total, 2), "base": round(base, 2),
            "reserve": round(state["reserve"]["guarded"], 2),
            "excess": 100*(total-base)/state["initial"],
            "rows": [dict(key=k, day=r["day"], reason=r["reason"], guarded=round(r["guarded"], 2),
                          base=round(r["base"], 2)) for k, r in sorted(state["rows"].items())]}
