"""Replay each sealed minute once, using only prior sessions for volume references."""
from collections import Counter
import hashlib
from datetime import datetime, timedelta

from . import minute_archive as archive, minute_book as book, minute_lab, minute_validation
from . import precision_rules as rules, shadow_lab as shadow
from .trading_calendar import held_sessions


def annotate(frame, prior, current, trail, account, audit):
    """Filter at observation time. Never fill on this quote or use a subsequent price to rank."""
    signals = {}
    stamp = datetime.fromisoformat(frame["stamp"])
    for key,x in frame["signals"].items():
        item = signals[key] = dict(x, base=False)
        bar = x.get("bar")
        if not bar or stamp.hour>=10:
            continue
        if bar["end"] != (stamp-timedelta(minutes=1)).strftime("%H:%M"):
            audit["分钟未对齐"] += 1
            continue
        slot = key+"/"+bar["end"]
        current[slot] = bar["volume"]
        path = trail.setdefault(key,[])
        if path and stamp.replace(second=0,microsecond=0)-path[-1][0] != timedelta(minutes=1):
            path.clear()
        path.append((stamp.replace(second=0,microsecond=0),bar))
        del path[:-3]
        if not x["base"] or not x["entry"]:
            audit[x.get("reason") or "未确认"] += 1
            continue
        q = frame["quotes"].get(key)
        if not book.market.fresh(q,stamp):
            audit["报价过期"] += 1
            continue
        reason = rules.feasible(key,q["price"],bar["volume"],account)
        if reason:
            audit[reason] += 1
            continue
        flags = rules.features(bar["volume"],[d.get(slot) for d in prior],[b for _,b in path])
        item.update(base=True,flags=flags)
        if flags["ratio"] is None:
            audit["同刻量样本不足"] += 1
    return dict(frame,signals=signals)


def result(basket, pool, account, name):
    # Keep all executed names in the IC comparison. Filtered names earn only cash.
    positions = []
    for p in basket["experiments"]:
        copy = dict(p,entry=p["flags"][name])
        if name=="early" and "qty" in p:
            copy["sales"] = dict(p["sales"],base=p["sales"]["exit"])
        positions.append(copy)
    return book.summarize(dict(basket,experiments=positions),pool,account)["entry"]


def quality(frame):
    # The P25 feed requires four consecutive closed bars after each session opens.
    hm = frame["stamp"][11:16]
    if "09:30" <= hm < "09:34" or "13:00" <= hm < "13:04":
        return "warming"
    signals = frame["signals"]
    if not signals:
        return "empty"
    return "verified" if any(x.get("bar") for x in signals.values()) else "missing"


def advance(parent, old, prior, check):
    day = parent["day"]
    account = parent["protocol"]["rules"]
    eligible = bool(old and day+"T09:30:00+08:00" > old["frozen_at"])
    today = book.start(day)
    today["start_nav"] = old.get("nav",parent["nav"])
    opened = old.get("open",[])
    volumes, trail, audit, seals = {}, {}, Counter(), []
    quality_counts = Counter()
    for frame,seal in archive.frames(day,parent["version"]):
        if len(seals)%30==0:
            check()
        seals.append(seal)
        quality_counts[quality(frame)] += 1
        view = annotate(frame,prior,volumes,trail,account,audit)
        if not eligible:
            continue
        before = len(today["experiments"])
        book.step(opened+[today],today,view,account)
        for p in today["experiments"][before:]:
            p["flags"] = view["signals"][p["key"]]["flags"]
    if shadow._digest(seals)!=parent["tape"]:
        raise ValueError("P27 分钟归档与 P25 收盘快照不一致")
    gaps = dict(old.get("gaps",{k:0 for k in book.KINDS}))
    resolved = {k:[] for k in book.KINDS}
    pending = []
    if eligible:
        pending,closed,_ = minute_lab.settle(dict(day=old["day"],open=opened) if old["day"] else {},
                                            today,parent["nav"],account)
        for kind in book.KINDS:
            if not today["measured"][kind]:
                gaps[kind]+=1
            baseline = {x["day"]:x for x in parent["resolved"][kind]}
            for b in closed:
                if not b["measured"][kind]:
                    continue
                base = baseline.get(b["day"])
                if (not base or base["gap"] or b.get("gap") or held_sessions(b["day"],day)!=5
                        or base["end"]!=day):
                    gaps[kind]+=1
                    continue
                row = dict(day=b["day"],end=day,regime=b.get("regime","待核"),
                           benchmark=base["benchmark"],base=base["base"])
                for arm in rules.ARMS[1:]:
                    row[arm] = result(b,kind,account,arm)
                resolved[kind].append(row)
    return dict(open=pending, resolved=resolved, gaps=gaps, volumes=volumes, nav=parent["nav"],
                quality=dict(quality_counts),
                audit=dict(audit), observed=len(seals), attempts=len(today["experiments"]),
                fills=sum("qty" in p for p in today["experiments"]))


def grades(rows, trials, record, history):
    lanes = {}
    delayed = any(b.get("gap") or held_sessions(b["day"],record["day"])>=5 for b in record["open"])
    for kind,series in rows.items():
        blocked = bool(delayed or record["gaps"][kind])
        arms = {}
        _,test,tail,forward = minute_validation.split(series)
        for name in rules.ARMS[1:]:
            g = minute_validation.grade(series,name,trials,blocked)
            reasons = list(g["reasons"])
            past = history["pools"][kind]["arms"].get(name)
            if not past or past["reasons"]:
                reasons.append("历史初筛未通过")
            if test:
                stats = rules.offsets([x[name]["net"] for x in test],[x["base"]["net"] for x in test],trials)
                if stats["worst"] is None or stats["worst"]<.5 or stats["p"]>.1:
                    reasons.append("错峰 DSR 或区块检验未通过")
                if min(sum(x[name]["fills"]>0 for x in group) for group in (test,tail))<12:
                    reasons.append("分段有仓不足 12 日")
            arms[name] = dict(grade=g["grade"],reasons=reasons,qualified=bool(g["ready"] and not reasons),
                              net=g["metrics"]["net"] if series else None, fills=g["metrics"]["filled"])
        lanes[kind] = dict(days=len(series),rounds=len(forward),gaps=record["gaps"][kind],
                           delayed=delayed,arms=arms)
    return lanes


def preview(at, cfg):
    """Read the just-recorded frame, never issue another market-data request or order."""
    from . import intraday
    day = str(at.date())
    with intraday.db() as c:
        parent = archive.latest(c)
        if not parent or parent["protocol"]["account"] != cfg["account_id"]:
            return []
        account = parent["protocol"]["rules"]
    with archive.tape(day) as c:
        if c is None:
            return []
        row = c.execute("SELECT frame, universe, hash FROM ticks WHERE slot=?",(at.strftime("%H:%M"),)).fetchone()
        if not row or hashlib.sha256(row[0]+row[1]).hexdigest()!=row[2]:
            return []
        frame = archive.unpack(row[0])
    if frame["version"]!=parent["version"] or frame["stamp"][:16]!=at.isoformat()[:16]:
        return []
    stamp = datetime.fromisoformat(frame["stamp"])
    cards = []
    for k,x in book.ranked(frame["signals"]):
        if not x.get("base") or not x.get("bar"):
            continue
        q = frame["quotes"].get(k)
        if not book.market.fresh(q,stamp):
            continue
        blocked = rules.feasible(k,q["price"],x["bar"]["volume"],account)
        reason = blocked or (x["reason"] if not x["entry"] else "待后续盘口确认")
        tag = rules.ETF_TAGS.get(k[-6:],"ETF") if x["kind"]=="etf" else x.get("sector")
        cards.append(dict(symbol=k,name=x["name"],reason=reason,tag=tag,
                          eligible=not blocked and x["entry"],breadth=x["breadth"]))
    return sorted(cards,key=lambda x:not x["eligible"])[:6]
