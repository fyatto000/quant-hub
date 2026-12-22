"""Replay already sealed P25 baskets for research only, with no additional quote requests."""
import json
from datetime import datetime, timedelta

from . import minute_archive as archive, minute_book as book, replay_rules as ruleset
from . import performance, shadow_lab as shadow
from .trading_calendar import future_sessions, held_sessions


def resolve(c, basket, parent, check):
    day = basket["day"]
    if basket.get("gap") or held_sessions(day,parent["day"]) != 5:
        return None
    rules = parent["protocol"]["rules"]
    positions = [p for p in basket["experiments"] if "qty" in p]
    states = {p["key"]:{} for p in positions}
    sessions = [day] + [str(x.date()) for x in future_sessions(day,5,verified=True)]
    prior = None
    for age, session in enumerate(sessions):
        check()
        row = c.execute("SELECT value FROM app_meta WHERE key=?", (archive.PREFIX+session,)).fetchone()
        if not row:
            return None
        r = json.loads(row[0])
        seal = r.pop("seal")
        if (r["day"]!=session or r["version"]!=parent["version"] or shadow._digest(r)!=seal
                or age and r["prior"]!=prior):
            raise ValueError("P25 前瞻链不一致")
        prior = seal
        seals = []
        previous = {}
        for frame, digest in archive.frames(session, parent["version"]):
            seals.append(digest)
            for p in positions:
                k = p["key"]
                step(states[k],p,frame,previous.get(k),age,rules)
            previous = frame["signals"]
        if not seals or shadow._digest(seals)!=r["tape"]:
            return None
    if prior!=parent["seal"] or any("breakout" not in s or "sale" not in s for s in states.values()):
        return None
    return {k:score([p for p in positions if p["kind"]==k], states, rules["initial_cash"])
            for k in book.KINDS if basket["measured"][k]}


def step(state,p,frame,previous,age,rules):
    stamp = frame["stamp"]
    k = p["key"]
    bar = frame["signals"].get(k,{}).get("bar")
    if stamp==p["signal"]:
        prev = (previous or {}).get("bar")
        adjacent = (bar and prev and datetime.strptime(bar["end"],"%H:%M")
                    - datetime.strptime(prev["end"],"%H:%M")==timedelta(minutes=1))
        state["breakout"] = ruleset.breakout(p["entry"],bar,prev["volume"] if adjacent else None)
    if stamp<=p["bought"] or "sale" in state:
        return
    at = datetime.fromisoformat(stamp)
    q = frame["quotes"].get(k)
    if not book.market.fresh(q,at) or q["quoted_at"]<=state.get("last",p["bought"]):
        return
    state["last"] = q["quoted_at"]
    if "order" in state:
        if age>0 and book.after(q,state["order"],at,"bid",p["qty"]):
            proceeds = performance.sell_amounts(q["bid"],p["qty"],rules,p["kind"]=="etf")[-1]
            net = proceeds-p["cost"]
            state["sale"] = dict(net=round(net,2),stress=round(2*net-(q["bid"]-p["price"])*p["qty"],2),
                                 sold=q["quoted_at"],locked=state["locked"],why=state["why"])
        return
    state["peak"] = max(q["price"],state.get("peak",p["price"]))
    hard,soft = book.trigger(dict(p,peak=state["peak"],mark=q["price"]),dict(bar=bar),age,rules)
    closed = stamp[:11]+bar["end"] if bar else stamp[:16]
    why = ruleset.confirmed(state.setdefault("weak",{}),closed,age,hard,soft)
    if why:
        state.update(order=stamp,why=why,locked=age==0)


def score(positions,states,capital):
    outcomes = {}
    for arm in ruleset.ARMS:
        sales = []
        for p in positions:
            state = states[p["key"]]
            if ruleset.accepted(arm,state):
                key = ruleset.exit_key(arm)
                sales.append(state["sale"] if key=="confirm" else p["sales"][key])
        outcomes[arm] = dict(net=sum(s["net"] for s in sales)/capital,
                             stress=sum(s["stress"] for s in sales)/capital,
                             fills=len(sales),locked=sum(s["locked"] for s in sales))
    return outcomes


def advance(c, parent, old, check):
    # The start of the FIRST eligible trading session must be after the protocol freeze.
    lanes = old["lanes"]
    for basket in sorted(parent["closed"],key=lambda b:b["day"]):
        start = basket["day"]
        if start+"T09:30:00+08:00" <= old["frozen_at"]:
            continue
        keys = [k for k,lane in lanes.items() if start>lane["through"] and basket["measured"][k]]
        if not keys:
            continue
        outcomes = resolve(c,basket,parent,check)
        for k in keys:
            lane = lanes[k]
            lane["through"] = parent["day"]
            if not outcomes or k not in outcomes:
                lane["gaps"] += 1
                continue
            lane["count"] += 1
            lane["recent"].append(dict(day=start,end=parent["day"],arms=outcomes[k]))
            del lane["recent"][:-12]
    return lanes
