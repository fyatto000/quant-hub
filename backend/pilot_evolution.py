"""Independent forward comparisons. No trading API, shared cash, or main-account promotion."""
from collections import defaultdict
from datetime import datetime
import json
from statistics import mean

from . import pilot_book as book, intraday_market as market, minute_book, performance, shadow_lab
from .trading_calendar import held_sessions

CHALLENGER = {"stock":"breakout","etf":"rotation"}
MIN_DAYS = 20


def prefix(cfg,kind):
    return f'p30:research:{cfg["account_id"]}:{kind}:'


def load(c,ref):
    row = c.execute("SELECT value FROM app_meta WHERE key=?",(ref,)).fetchone()
    return json.loads(row[0]) if row else {}


def store(c,ref,report):
    c.execute("INSERT OR REPLACE INTO app_meta(key,value) VALUES(?,?)",(ref,shadow_lab._dump(report)))


def scope(b,kind):
    p = b["proof"]
    keys = p["core"] if kind=="etf" else p.get("stocks",[])
    return shadow_lab._digest(["p30-v1",p.get("version"),b["rules"],kind,keys])


def select(kind,days,*,extended_stock=False):
    """One vote per date, compare the same windows, and exclude the best day and top name."""
    candidate = CHALLENGER[kind]
    pairs, by_symbol = [],defaultdict(float)
    for day in days:
        done = day["paths"]
        matched = []
        for key,base in done.items():
            if not key.endswith("/base") or "net" not in base:
                continue
            # Afternoon stock experiments must not select a morning trading rule.
            if kind=="stock" and (key.startswith("09:34/")==extended_stock):
                continue
            other = done.get(key[:-4]+candidate,{})
            if "net" in other and (other["signal"]!=base["signal"] or other["key"]!=base["key"]):
                matched.append((base,other))
        if matched:
            for _,x in matched:
                by_symbol[x["key"]] += x["stress"]/len(matched)
            pairs.append((mean(x["net"]-base["net"] for base,x in matched),
                          mean(x["stress"] for _,x in matched)))
    n = len(pairs)
    extra = sum(p[0] for p in pairs)
    stress = sum(p[1] for p in pairs)
    passed = (n>=MIN_DAYS and extra>max(p[0] for p in pairs)
              and stress>max(0,max(p[1] for p in pairs),max(by_symbol.values()))
              and all(sum(x[i] for x in part)>0 for i in (0,1)
                      for part in (pairs[:n//2],pairs[n//2:])))
    return dict(policy=candidate if passed else "base",days=n,target=MIN_DAYS,
                lift_bps=round(extra/max(n,1),2),stress_bps=round(stress/max(n,1),2))


def profiles(c,cfg,b,day):
    result = {}
    for kind in CHALLENGER:
        start = prefix(cfg,kind)
        version = scope(b,kind)
        rows = c.execute("SELECT value FROM app_meta WHERE key>=? AND key<? ORDER BY key DESC LIMIT 60",
                         (start,start+day))
        reports = [json.loads(v) for v, in rows]
        # Freeze at the start of each session. Never learn from today's exits intraday.
        history = [r for r in reports if r["scope"]==version and r.get("settled","")<day]
        result[kind] = dict(select(kind,history),scope=version,day=day)
        if kind=="stock":
            extra = select(kind,history,extended_stock=True)
            result[kind]["observation_days"] = extra["days"]
            result[kind]["observation_lift_bps"] = extra["lift_bps"]
    return result


def targets(kind,picks,signals):
    """Predeclared alternative rankings. They cannot add candidates or allow new windows."""
    base = [p for p in picks if book.asset(p[1])==kind
            and p[2]==("volume" if kind=="etf" else "reclaim")
            and (signals[p[1]].get("participation",{}).get("ratio") is None
                 or signals[p[1]]["participation"]["volume"])]
    if kind=="stock":
        # A recapture at the recent high with broad participation. The subsequent
        # quote must hold that price to qualify as a second confirmation.
        alt = [p for p in base if signals[p[1]]["bar"]["close"]>=signals[p[1]]["bar"]["high"]
               and signals[p[1]]["breadth"]>=.7]
    else:
        alt = sorted(base,key=lambda p:(-signals[p[1]]["participation"]["ratio"],-p[0],p[1]))
    return {"base":base,CHALLENGER[kind]:alt}


def entry(b,item,q,at):
    signal = item["signal"]
    if (not minute_book.after(q,signal,at,"ask",book.shadow_execution._board(item["key"])[0])
            or q["quoted_at"][:16]!=at.isoformat()[:16]
            or not market.positive(q.get("previous")) or not book.short_scan.acceptable(q.get("name",""))
            or q["price"]<=item["vwap"] or q["ask"]>=q["previous"]*(1.09 if item["stock"] else 1.05)
            or (item["stock"] and q["price"]<item["ref"])
            or max(abs(q[k]/item["ref"]-1) for k in ("ask","price"))>market.DRIFT):
        return
    # Equal-capital hypothetical opportunity, not a cash transfer or booked fill.
    trial = book.new(at,b["rules"])
    item["shock"] = max(book.STRESS,1-q["limit_down"]/q["ask"])
    qty = book.size(trial,item,q)
    if qty:
        _,gross,fee,_,cost = performance.buy_amounts(q["ask"],qty,b["rules"])
        item.update(qty=qty,cost=cost,entered=q["quoted_at"],gross=gross,fee=fee)


def settle(item,q,at,rules):
    if ("net" in item or "entered" not in item or item["entered"][11:16]!=at.strftime("%H:%M")
            or held_sessions(item["entered"][:10],str(at.date()))!=1
            or not minute_book.after(q,item["entered"],at,"bid",item["qty"])
            or q["quoted_at"][:16]!=at.isoformat()[:16]):
        return False
    _,gross,fee,tax,cash = performance.sell_amounts(q["bid"],item["qty"],rules,not item["stock"])
    cost = item["cost"]
    extra = item["fee"]+fee+tax+(gross+item["gross"])*rules["slippage_bps"]/10000
    item.update(exit=q["quoted_at"],net=round(10000*(cash-cost)/cost,3),
                stress=round(10000*(cash-cost-extra)/cost,3))
    return True


def update(c,cfg,b,at,picks,signals,quotes):
    """First opportunity per arm/window. A later quote is required on both sides."""
    day, prior = str(at.date()), b["proof"]["day"]
    window = book.window(at)
    ranked = []
    if not window or held_sessions(prior,day)!=1:
        return ranked
    for kind,challenger in CHALLENGER.items():
        if not book.permitted(cfg["pool_id"],kind):
            continue
        ref = prefix(cfg,kind)
        profile = b["profiles"][kind]
        old = load(c,ref+prior)
        if old and old["scope"]==profile["scope"]:
            changes = [settle(x,quotes.get(x["key"]),at,b["rules"]) for x in old["paths"].values()]
            if any(changes):
                old["settled"] = day
                store(c,ref+prior,old)
        today = load(c,ref+day) or dict(scope=profile["scope"],paths={},evidence=b["proof"]["seal"])
        if today["scope"]!=profile["scope"] or today["evidence"]!=b["proof"]["seal"]:
            continue
        paths = today["paths"]
        changed = False
        for key,x in paths.items():
            if "entered" in x or "expired" in x:
                continue
            delay = (at-datetime.fromisoformat(x["signal"])).total_seconds()
            if 0<delay<=90 and key.startswith(window+"/"):
                entry(b,x,quotes.get(x["key"]),at)
            if delay>90 or not key.startswith(window+"/"):
                x["expired"] = True
            changed = True
        groups = targets(kind,picks,signals)
        for arm,items in groups.items():
            label = window+"/"+arm
            if not items or label in paths:
                continue
            _,k,_ = items[0]
            x = signals[k]
            bar = x["bar"]
            paths[label] = dict(key=k,stock=kind=="stock",signal=at.isoformat(timespec="seconds"),
                                ref=quotes[k]["price"],sector=x["sector"],vwap=bar["vwap"],
                                capacity=int(.05*bar["volume"]),excess_bps=100*(x["pct"]-x["sector_pct"]))
            changed = True
        if changed:
            store(c,ref+day,today)
        if profile["policy"]==challenger and (kind=="etf" or window=="09:34"):
            ranked.extend(groups[challenger][:1])
        else:
            ranked.extend(p for p in picks if book.asset(p[1])==kind)
    return sorted(ranked,key=lambda p:(-p[0],p[1]))
