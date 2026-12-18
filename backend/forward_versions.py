"""Independent, bounded challengers. P20 baselines and their history remain immutable."""
from contextlib import closing
import json
import math

from . import adaptive_lab as lab, system_ops as ops
from . import strategy_lab

KEY = "p21:challengers:"
MAX_VERSIONS = 3


def drawdown(navs):
    high = 0.
    worst = 0.
    for value in navs:
        high = max(high,value)
        worst = min(worst,value/high-1)
    return round(worst,8)


def decide(state, day):
    rows = state["rounds"]
    if not rows or len(rows)==state.get("evaluated"):
        return
    n = len(rows)
    state["evaluated"] = n
    recent = rows[-12:]
    gaps = [x["candidate"]-x["reference"] for x in recent]
    since = n-state.get("last_change",0)
    wealth = {m:math.prod(1+r[m] for r in recent) for m in ("reference","candidate","stress")}
    if state["selected"]=="candidate":
        if state["window120"] >= -.10 and not (since >= 3 and max(gaps[-3:])<0 and sum(gaps[-3:])<-.03):
            return
        reason = "触及滚动回撤或连续落后限制，回退基准"
        state["selected"] = "reference"
    else:
        if (since<12 or state["window120"] < -.10 or state["window60"] < -.08
                or sum(x>0 for x in gaps)<8 or sum(r["invested"] for r in recent)<8
                or wealth["candidate"]<=max(1.,wealth["reference"]) or wealth["stress"]<=1.):
            return
        reason = "独立观察期达标，影子跟随候选"
        state["selected"] = "candidate"
    state["changes"].append(dict(day=day,reason=reason))
    state["last_change"] = n


def mark(state, day, nav):
    history = state.setdefault("nav_history", [1.])
    history.append(nav)
    del history[:-121]
    state["window60"] = drawdown(history[-61:])
    state["window120"] = drawdown(history)


def run(day):
    lab._check(day)
    if not strategy_lab._LOCK.acquire(blocking=False):
        raise ValueError("已有策略实验进行中")
    try:
        with closing(ops._connect()) as c:
            last = c.execute("SELECT key,value FROM app_meta WHERE key GLOB ? ORDER BY key DESC LIMIT 1",
                             (KEY+"*",)).fetchone()
        if last and last[0] > KEY+day:
            raise ValueError("前瞻日期倒序")
        if last and last[0] == KEY+day:
            return json.loads(last[1])["report"]
        versions = json.loads(last[1])["versions"] if last else {}
        spec = {p:[lab.universe.parse_symbol(s).canonical_key for s in lab.universe.get_pool_symbols(p)]
                for p in lab.POOLS}
        library = {f["id"]:f for f in lab.shadow.list_factors()}
        active = sorted((f for f in library.values() if f["status"]=="active"),key=lambda f:f["id"])
        pending = None
        if active:
            new = lab._new(day,spec,active)
            new["spec"]["version"] = "p21-rolling-v1"
            digest = new["fingerprint"] = lab.shadow._digest(new["spec"])
            if digest not in versions:
                if len(versions)<MAX_VERSIONS:
                    versions[digest] = dict(new, window60=0., window120=0.)
                else:
                    pending = digest[:10]
        if not versions:
            raise ValueError("没有可核实的因子版本")
        frames = lab._load(day,spec)
        reports = []
        for key,state in versions.items():
            lab._check(day)
            frozen = state["spec"]
            factors = [library.get(f["id"]) for f in frozen["factors"]]
            if (key!=lab.shadow._digest(frozen) or spec!=frozen["pool"] or not all(factors)
                    or [lab.shadow._identity(f) for f in factors]!=frozen["factors"]):
                reports.append(dict(id=key[:10],paused="因子或标的池变动，保留原版本"))
                continue
            events = lab._mark(state,frames,day,decision=decide,observe=mark)
            lab._freeze(state,frames,factors,day)
            state["asof"] = day
            state["events"] = events
            summary = lab._summary(state,{})
            reports.append(dict(id=key[:10],factors=len(factors),start=state["start"],
                samples=summary["samples"],selected=summary["selected"],managed=summary["managed"],
                lifetime=summary["drawdown"],dd60=round(100*state["window60"],2),
                dd120=round(100*state["window120"],2),latest=summary["latest"],paused=state.get("paused")))
        report = dict(day=day,versions=reports,pending=pending,research_only=True)
        with closing(ops._connect()) as c,c:
            c.execute("BEGIN IMMEDIATE")
            lab._check(day)
            c.execute("INSERT INTO app_meta(key,value) VALUES(?,?)",
                      (KEY+day,lab.shadow._dump(dict(versions=versions,report=report))))
        return report
    finally:
        strategy_lab._LOCK.release()
