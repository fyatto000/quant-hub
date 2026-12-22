"""One frozen daily basket per asset class. P25 has no paper order interface."""
from datetime import datetime
import math

from . import performance, shadow_execution, intraday_market as market
from .trading_calendar import held_sessions

ARMS = ("base","entry","exit","agent")
KINDS = ("stock","etf")
SLOTS = 6


def after(q, when, now, side, qty):
    if not market.fresh(q,now) or q["quoted_at"] <= when:
        return False
    depth = q.get(side+"_qty")
    if not market.positive(depth) or depth < qty:
        return False
    if not all(market.positive(q.get(k)) for k in ("ask","bid","limit_down","limit_up")):
        return False
    return q["limit_down"] < q["bid"] <= q["ask"] < q["limit_up"]


def fill(p, q, at, rules):
    """Only the first subsequent observed executable ask inside the original TTL."""
    if not after(q,p["signal"],at,"ask",1) or (at-datetime.fromisoformat(p["signal"])).total_seconds()>90:
        return None
    px = q["ask"]
    if (max(abs(q[k]/p["ref"]-1) for k in ("ask","price")) > market.DRIFT
            or not market.positive(q.get("previous")) or px >= q["previous"]*(1.05 if p["kind"]=="etf" else 1.09)):
        return None
    etf = p["kind"]=="etf"
    lot,step,_,maximum = shadow_execution._board(p["key"])
    cap = min(.05, rules["max_single_pct"]/100, rules["max_total_pct"]/100/SLOTS,
              rules["max_industry_pct"]/100/SLOTS)
    budget = cap*rules["initial_cash"]
    qty = int(min(maximum, p["capacity"], q['ask_qty'], budget/(px*1.003)))//step*step
    if qty < lot or not after(q,p["signal"],at,"ask",qty):
        return None
    estimate = performance.roundtrip(px,qty,rules,etf)
    if estimate["cash_required"]>budget or estimate["roundtrip_bps"]>rules["max_roundtrip_bps"]:
        return None
    return dict(qty=qty,price=px,cost=estimate["cash_required"],bought=q["quoted_at"],
                peak=px,mark=px,orders={},sales={})


def trigger(p, info, age, rules):
    bar = info.get("bar") if info else None
    if p["mark"] <= p["price"]*(1-min(5.,rules["default_stop_loss_pct"])/100):
        return "止损","止损"
    if p["mark"]>p["price"] and p["mark"]<=p["peak"]*.97:
        return "盈利回撤","盈利回撤"
    if age>=5:
        return "到期","到期"
    if not bar or (age==0 and bar["end"]<=p["bought"][11:16]):
        return None,None
    if bar["close"] <= p["peak"]*.98 and bar["close"]<bar["vwap"]:
        return None,"冲高失败"
    if bar["weak"]:
        return None,"趋势破坏"
    if age>=2 and bar["close"]<=p["price"]:
        return None,"时间退出"
    return None,None


def mark(p, q, info, day, at, rules):
    if not market.fresh(q,at) or q["quoted_at"]<=p.get("last_quote",p["bought"]):
        return
    age = held_sessions(p["day"],day)
    p["last_quote"] = q["quoted_at"]
    p["mark"] = q["price"]
    p["marked"] = day
    p["peak"] = max(p["mark"],p["peak"])
    # The signal and fill must never use the same quote. T+1 alerts remain pending.
    for arm,order in list(p["orders"].items()):
        if age<1 or not after(q,order["stamp"],at,"bid",p["qty"]):
            continue
        px = q["bid"]
        cash = performance.sell_amounts(px,p["qty"],rules,p["kind"]=="etf")[-1]
        gross = (px-p["price"])*p["qty"]
        pnl = cash-p["cost"]
        p["sales"][arm] = dict(net=round(pnl,2),stress=round(2*pnl-gross,2),
                              traded=(p["price"]+px)*p["qty"],sold=q["quoted_at"],
                              why=order["why"],locked=order["locked"],bid=px)
        del p["orders"][arm]
    base,early = trigger(p,info,age,rules)
    for arm,why in (("base",base),("exit",early)):
        if why and arm not in p["orders"] and arm not in p["sales"]:
            p["orders"][arm] = dict(why=why,stamp=at.isoformat(timespec="seconds"),locked=age==0)


def start(day):
    return dict(day=day, measured={k:0 for k in KINDS}, experiments=[], seen=[], rejected=0, candidates=0, ticks=0,
                verified=0,minutes=0, scopes=[], breadth=0, peak_coverage=0)


def ranked(signals):
    return sorted(signals.items(), key=lambda pair:(-pair[1].get("score",0),pair[0]))


def step(baskets, today, frame, rules):
    at = datetime.fromisoformat(frame["stamp"])
    day = today["day"]
    if str(at.date())!=day or market.phase(at)!="live":
        raise ValueError("分钟回放日期或时段不符")
    quotes,signals = frame["quotes"],frame["signals"]
    today["ticks"] += 1
    today["peak_coverage"] = max(today["peak_coverage"],frame["coverage"])
    today["breadth"] += frame["coverage"]
    today["verified"] += sum(bool(x.get("bar")) for x in signals.values())
    today["minutes"] += int(any(x.get("bar") for x in signals.values()))
    if frame["pool"] not in today["scopes"]:
        today["scopes"].append(frame["pool"])
    for basket in baskets:
        for p in basket["experiments"]:
            if p.get("miss") or len(p.get("sales",{}))==2:
                continue
            key = p["key"]
            if "qty" not in p:
                elapsed = (at-datetime.fromisoformat(p["signal"])).total_seconds()
                if (basket is not today or elapsed>90 or at.hour>=10):
                    p["miss"] = True
                elif elapsed>0:
                    filled = fill(p,quotes.get(key),at,rules)
                    if filled:
                        p.update(filled)
                continue
            mark(p,quotes.get(key),signals.get(key),day,at,rules)
    # Compare the same names, clocks, fills and costs. A rejected entry is held as cash.
    for k,x in ranked(signals):
        if (at.hour<10 and x.get("bar") and market.fresh(quotes.get(k),at)
                and x["reason"] not in ("分钟重复","仅跟踪退出") and x["regime"]!="待核"):
            today["measured"][x["kind"]] += 1
            today.setdefault("regime",x["regime"])
        if not x["base"] or k in today["seen"] or at.hour>=10:
            continue
        today["candidates"] += 1
        today["seen"].append(k)
        if sum(t["kind"]==x["kind"] for t in today["experiments"])>=SLOTS:
            today["rejected"] += 1
            continue
        q = quotes.get(k)
        if not market.fresh(q,at):
            continue
        today["experiments"].append(dict(day=day,key=k,kind=x["kind"],score=x["score"],
            entry=x["entry"],regime=x["regime"],signal=frame["stamp"],ref=q["price"],
            agent=x.get("agent"),capacity=int(x["bar"]["volume"]*.05)))


def summarize(basket,kind,rules):
    """A missing exit leaves the entire pair unresolved, never a zero-return success."""
    items = [p for p in basket["experiments"] if p["kind"]==kind]
    fills = [p for p in items if "qty" in p]
    if any(len(p["sales"])<2 for p in fills):
        return None
    capital = rules["initial_cash"]
    result = {}
    for arm in ARMS:
        sales, scores, outcomes = [], [], []
        paired = 0
        def allowed(p):
            if arm=="entry":
                return p["entry"]
            if arm=="agent" and p["agent"]:
                return p["agent"]["allow"]
            return True
        for p in fills:
            use = allowed(p)
            if arm=="agent" and p["agent"]:
                paired += 1
            sale = p["sales"]["exit" if arm=="exit" else "base"]
            scores.append(p["score"] if use else -100.)
            outcomes.append(sale["net"]/p["cost"])
            if use:
                sales.append(sale)
        wins = [x["net"] for x in sales if x["net"]>0]
        losses = [x["net"] for x in sales if x["net"]<0]
        ic = None
        if len(scores)>=5 and len(set(scores))>1 and len(set(outcomes))>1:
            from scipy.stats import spearmanr
            value = float(spearmanr(scores,outcomes).statistic)
            if math.isfinite(value):
                ic = value
        result[arm] = dict(net=sum(s["net"] for s in sales)/capital,
             stress=sum(s["stress"] for s in sales)/capital,best=max([0.]+wins)/capital,
             turnover=sum(s["traded"] for s in sales)/capital,n=len(sales),attempts=sum(allowed(p) for p in items),
             fills=len(sales),locked=sum(s["locked"] for s in sales),paired=paired,
             win=sum(wins),loss=sum(losses),wins=len(wins),losses=len(losses),ic=ic)
    return result
