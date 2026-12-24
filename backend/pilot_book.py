"""P31 independent virtual cash ledger. No paper_orders or broker interface."""
from datetime import datetime
import re
from . import replay_rules, short_scan, shadow_execution

from . import minute_book, performance, intraday_market as market
from .trading_calendar import held_sessions

START = 50_000.
TRADE_CAP = 30_000.
LOSS_BUDGET = 1_000.
DAY_STOP = 5_000.
DD_STOP = .03
STRESS = .08
ETF = {"early":"提前退出", "volume":"同刻放量"}
STOCK = {"reclaim":"板块回踩 · 连续走弱退出", "leader":"板块领涨 · 趋势跟踪"}
NAMES = {**ETF, **STOCK}
SLOTS = 3


def asset(key):
    if re.fullmatch(r"XSHG:5[0-9]{5}|XSHE:1[56][0-9]{4}",key):
        return "etf"
    if re.fullmatch(r"XSHG:(60|68)[0-9]{4}|XSHE:(00|30)[0-9]{4}",key):
        return "stock"
    return None


def permitted(pool, kind):
    return pool=="mixed_all" or (pool=="ashare_core" and kind=="stock") or (pool=="etf_core" and kind=="etf")


def window(at):
    time = at.strftime("%H:%M")
    for start,end in (("09:34","10:00"),("10:00","10:45"),("10:45","11:29"),
                      ("13:05","14:00"),("14:00","14:40"),("14:40","14:55")):
        if start<=time<end:
            return start
    return ""


def entry_allowed(b,key,order,at):
    """Apply the same admission rule at signal and subsequent executable quote."""
    slot = window(at)
    if not slot or order.get("window")!=slot:
        return False
    kind = asset(key)
    if b.get("generation") not in (30,31):
        # Frozen P29 offline replay.
        return slot=="09:34"
    proof = b["proof"]
    if (order.get("evidence")!=proof["seal"] or not permitted(order.get("pool"),kind)
            or held_sessions(proof["day"],str(at.date()))!=1
            or b["pause"] or b["daily_pause"] or not b["enabled"]):
        return False
    ratio = order.get("volume_ratio")
    if ratio is not None and (not market.positive(ratio) or ratio<1.2):
        return False
    if kind=="stock":
        return (slot=="09:34" and at.strftime("%H:%M")>="09:35"
                and key in proof.get("stocks",[]) and order["arm"]=="reclaim"
                and "reclaim" in proof.get("stock_arms",[]) and market.positive(order.get("atr")))
    if kind!="etf" or key not in proof["core"] or order["arm"] not in proof["arms"]:
        return False
    if slot=="09:34" and order["arm"]=="early":
        return True
    return order["arm"]=="volume" and order.get("volume_days",0)>=5 and ratio is not None


def sell_size(key, available, depth, half):
    minimum, step, _, maximum = shadow_execution._board(key)
    if available < minimum:
        return available if depth>=available and not half else 0
    target = max(minimum,available//2) if half else available
    count = int(min(depth,target,maximum))//step*step
    return count if count>=minimum else 0


def new(at, rules):
    capital = min(START, round(rules["initial_cash"]*.05, 2))
    if not capital > 0:
        raise ValueError("缺少有效模拟资金")
    return dict(initial=capital, cash=capital, nav=capital, peak=capital, opening=capital,
                streak=0, day=str(at.date()), positions={}, pending={}, touched=[],
                pause="", daily_pause=False, trades=0, buys=0, last_scan="", last_check="",
                orders=[], enabled=False, note="等待开盘确认", rules=rules, stale=[])


def roll(b, day):
    if b["day"] > day:
        raise ValueError("独立账户日期倒序")
    if b["day"] != day:
        b.update(day=day, watch={}, samples={}, opening=b["nav"], touched=[], buys=0, pending={}, daily_pause=False)


def mark(b):
    positions = b["positions"]
    b["nav"] = round(b["cash"] + sum(p["mark"]*p["qty"] for p in positions.values()), 2)
    b["peak"] = max(b["peak"], b["nav"])
    if b["nav"] <= b["peak"]*(1-min(DD_STOP,b["rules"]["drawdown_pause_pct"]/100)):
        b["pause"] = "回撤触线，暂停新仓待复核"
    elif b["streak"] >= 3:
        b["pause"] = "连续亏损三笔，暂停新仓待复核"
    if b["opening"] - b["nav"] >= DAY_STOP:
        b["daily_pause"] = True
    if b["pause"] or b["daily_pause"]:
        b["pending"].clear()


def size(b, order, q):
    """Budget for adverse gap, two-way slippage and fees before reserving cash."""
    px, rules = q["ask"], b["rules"]
    cap = min(TRADE_CAP, b["initial"]*rules["max_single_pct"]/100)
    exposure = sum(p["mark"]*p["qty"] for p in b["positions"].values())
    key = order["key"]
    etf = asset(key)=="etf"
    minimum,step,_,board_max = shadow_execution._board(key)
    group = order.get("sector","ETF")
    used = sum(p["mark"]*p["qty"] for p in b["positions"].values() if p.get("sector","ETF")==group)
    remaining = b["initial"]*rules["max_total_pct"]/100-exposure
    budget = min(b["cash"], remaining, cap, b["initial"]*rules["max_industry_pct"]/100-used)
    # Aggregate stress losses must fit the *remaining* drawdown and daily room.
    risk = min(b["nav"]-b["peak"]*(1-min(DD_STOP,rules["drawdown_pause_pct"]/100)),
               b["nav"]-b["opening"]+DAY_STOP)
    for p in b["positions"].values():
        risk -= p["mark"]*p["qty"]-performance.sell_amounts(
            p["mark"]*(1-p["shock"]),p["qty"],rules,p.get("kind","etf")=="etf")[-1]
    loss = min(risk, LOSS_BUDGET)
    if loss <= 0 or budget <= 0:
        return 0
    shock = max(STRESS,order.get("shock",STRESS))
    maximum = min(board_max, q["ask_qty"], order["capacity"], budget/px, loss/(shock*px))
    for qty in range(int(maximum)//step*step, minimum-1, -step):
        cost = performance.roundtrip(px,qty,rules,etf)
        # Include the displayed spread as well as commissions, taxes and slippage.
        spread = 10000*max(0,1-q.get("bid",px)/px)
        friction = cost["roundtrip_bps"]+spread
        if friction > rules["max_roundtrip_bps"] or friction > order.get("excess_bps",float("inf")):
            return 0
        stress = performance.sell_amounts(px*(1-shock),qty,rules,etf)[-1]
        if cost["cash_required"] <= budget and cost["cash_required"]-stress <= loss:
            return qty
    return 0


def record(b, at, key, p, side, qty, amounts, reason, pnl=None):
    fill, gross, fee, tax, net = amounts
    b["cash"] = round(b["cash"] + (net if side=="sell" else -net), 2)
    if b["cash"] < 0:
        raise ValueError("独立模拟资金不足")
    b["trades"] += 1
    b["orders"].append(dict(number=b["trades"], stamp=at.isoformat(timespec="seconds"),
        symbol=key, name=p["name"], arm=p["arm"], side=side, qty=qty, price=fill, gross=gross,
        fee=fee, tax=tax, amount=net, pnl=pnl, reason=reason, signal=p["signal"],
        shock=p["shock"], evidence=p["evidence"],kind=asset(key), sector=p["sector"],
        entry=p["bought"], regime=p.get("regime"), window=p.get("window"), policy=p.get("policy"), volume_ratio=p.get("volume_ratio"), peak_pct=round(100*(p["peak"]/p["price"]-1),3),
        trough_pct=round(100*(p["trough"]/p["price"]-1),3), overnight=p.get("overnight")))
    del b["orders"][:-20]
    b["note"] = reason


def slots(b):
    return 1 if b.get("probation",0)>0 else SLOTS


def buy(b, key, o, q, at):
    kind = asset(key)
    etf = kind=="etf"
    stock_ok = (kind=="stock" and key in b["proof"].get("stocks",[])
                and o["arm"] in b["proof"].get("stock_arms",[]) and o.get("sector")
                and short_scan.acceptable(q.get("name","")) and o.get("evidence")==b["proof"]["seal"])
    if (b.get("generation") in (30,31) and not entry_allowed(b,key,o,at)):
        return
    if (key in b["positions"] or len(b["positions"])>=slots(b) or not (etf or stock_ok)
            or (etf and (key not in b["proof"]["core"] or o["arm"] not in b["proof"]["arms"]))
            or o["arm"] not in (ETF if etf else STOCK)
            or ("evidence" in o and o["evidence"]!=b["proof"]["seal"])
            or not minute_book.after(q,o["signal"],at,"ask",shadow_execution._board(key)[0])
            or (o.get("vwap") and q["price"]<=o["vwap"])
            or (b.get("generation") in (30,31) and not etf and q["price"]<o["ref"])
            or not market.positive(q.get("previous")) or q["ask"]>=q["previous"]*(1.05 if etf else 1.09)
            or max(abs(q[k]/o["ref"]-1) for k in ("ask","price")) > market.DRIFT):
        return
    shock = max(STRESS,o.get("shock",STRESS),1-q["limit_down"]/q["ask"])
    qty = size(b,dict(o,key=key,shock=shock),q)
    if not qty:
        b["note"] = "风险预算、费用或盘口容量不足"
        return
    amounts = performance.buy_amounts(q["ask"],qty,b["rules"])
    p = dict(name=o["name"], arm=o["arm"], qty=qty, signal=o["signal"], bought=q["quoted_at"],
             price=amounts[0], cost=amounts[-1], mark=q["price"], peak=q["price"],
             last=q["quoted_at"], stop=None, realized=0., reduced=False,
             kind=kind, sector=o.get("sector","ETF"), trough=q["price"], shock=shock,
             regime=o.get("regime"), window=o.get("window"), policy=o.get("policy"), atr=o.get("atr"), volume_ratio=o.get("volume_ratio"), evidence=o.get("evidence"))
    b["positions"][key] = p
    b["buys"] += 1
    record(b,at,key,p,"buy",qty,amounts,NAMES[p["arm"]]+" · 板块强势确认")
    mark(b)


def manage(b, key, p, q, at, bar):
    if not market.fresh(q,at) or q["quoted_at"] <= p["last"]:
        return
    p.setdefault("sector","ETF")
    p.setdefault("kind",asset(key))
    if p["last"][:10]!=b["day"] and "overnight" not in p:
        p["overnight"] = round((q["price"]-p["mark"])*p["qty"],2)
    p.update(last=q["quoted_at"], mark=q["price"], peak=max(p["peak"],q["price"]),
             trough=min(p.get("trough",p["price"]),q["price"]))
    age = held_sessions(p["bought"][:10],b["day"])
    hard, soft = minute_book.trigger(p,dict(bar=bar),age,b["rules"])
    # A stop is an instruction, never a guaranteed price. Only a newer bid can fill.
    if p.get("atr") and p["mark"]<=p["price"]*(1-min(.05,max(.02,2*p["atr"]))):
        hard = hard or "波动止损"
    if p["arm"]=="reclaim" and not hard and bar and b["day"]+"T"+bar["end"]!=p.get("checked_bar"):
        p["checked_bar"] = b["day"]+"T"+bar["end"]
        hard = replay_rules.confirmed(p.setdefault("weak",{}),p["checked_bar"],age,None,soft)
    stop = p["stop"]
    if stop and stop["half"] and (hard or b["pause"] or b["daily_pause"]):
        # The newly observed emergency exit also requires a subsequent quote.
        p["stop"] = dict(stamp=q["quoted_at"],why=hard or "账户保护退出",half=False)
        return
    if stop and age and minute_book.after(q,stop["stamp"],at,"bid",1):
        qty = sell_size(key,p["qty"],q["bid_qty"],stop["half"])
        if not qty:
            return
        amounts = performance.sell_amounts(q["bid"],qty,b["rules"],p["kind"]=="etf")
        cost = round(p["cost"]*qty/p["qty"],2)
        pnl = round(amounts[-1]-cost,2)
        record(b,at,key,p,"sell",qty,amounts,stop["why"],pnl)
        totals = b.setdefault("realized",{})
        totals[p["kind"]] = round(totals.get(p["kind"],0.)+pnl,2)
        p.update(qty=p["qty"]-qty, cost=round(p["cost"]-cost,2), realized=round(p["realized"]+pnl,2))
        if not p["qty"]:
            b["streak"] = b["streak"]+1 if p["realized"]<0 else 0
            if b.get("generation")==31 and b["streak"]>=3:
                b["pause"] = "连续亏损三笔，暂停新仓待复核"
                b["pending"].clear()
            if b.get("probation"):
                b["probation"] -= 1
            del b["positions"][key]
            if key not in b["touched"]:
                b["touched"].append(key)
        elif stop["half"]:
            p.update(stop=None,reduced=True)
        return
    if hard or b["pause"] or b["daily_pause"]:
        if not stop or stop["half"]:
            p["stop"] = dict(stamp=q["quoted_at"], why=hard or "账户保护退出", half=False)
    elif not stop and p["arm"] in ("early","leader","reclaim"):
        if soft and p["arm"]=="early":
            p["stop"] = dict(stamp=q["quoted_at"],why=soft,half=False)
        elif not p["reduced"] and p["qty"]>=2*shadow_execution._board(key)[0] and p["peak"]>=1.03*p["price"] and p["mark"]<=.985*p["peak"]:
            p["stop"] = dict(stamp=q["quoted_at"],why="盈利回落减半",half=True)


def advance(b, at, quotes, bars, revision, limit, allow):
    roll(b,str(at.date()))
    b["last_check"] = at.isoformat(timespec="seconds")
    b["stale"] = [k for k in b["positions"] if not market.fresh(quotes.get(k),at)]
    for key,p in list(b["positions"].items()):
        manage(b,key,p,quotes.get(key),at,bars.get(key))
    mark(b)
    if (not allow or not b["enabled"] or b["stale"] or b["pause"] or b["daily_pause"]
            or any(p["stop"] for p in b["positions"].values())):
        b["pending"].clear()
        return
    for key,o in list(b["pending"].items()):
        if b["pause"] or b["daily_pause"]:
            break
        if b["buys"]>=limit:
            b["pending"].clear()
            break
        delay = (at-datetime.fromisoformat(o["signal"])).total_seconds()
        if (o["revision"]!=revision or not 0 <= delay <= 90 or key in b["positions"]
                or (("window" in o or b.get("generation") in (30,31)) and not entry_allowed(b,key,o,at))):
            del b["pending"][key]
            continue
        q = quotes.get(key)
        if not market.fresh(q,at) or q["quoted_at"]<=o["signal"]:
            continue
        del b["pending"][key]
        buy(b,key,o,q,at)
