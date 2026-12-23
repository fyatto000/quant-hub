"""P28 independent virtual cash ledger. No paper_orders or broker interface."""
from datetime import datetime

from . import minute_book, performance, intraday_market as market
from .trading_calendar import held_sessions

START = 50_000.
TRADE_CAP = 30_000.
LOSS_BUDGET = 1_000.
DAY_STOP = 5_000.
DD_STOP = .03
STRESS = .08
NAMES = {"early":"提前退出", "volume":"同刻放量"}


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
        b.update(day=day, opening=b["nav"], touched=[], buys=0, pending={}, daily_pause=False)


def mark(b):
    positions = b["positions"]
    b["nav"] = round(b["cash"] + sum(p["mark"]*p["qty"] for p in positions.values()), 2)
    b["peak"] = max(b["peak"], b["nav"])
    if b["nav"] <= b["peak"]*(1-min(DD_STOP,b["rules"]["drawdown_pause_pct"]/100)):
        b["pause"] = "回撤触线，暂停新仓待复核"
    if b["streak"] >= 3:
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
    remaining = b["initial"]*min(rules["max_total_pct"],rules["max_industry_pct"])/100-exposure
    budget = min(b["cash"], remaining, cap)
    # Aggregate stress losses must fit the *remaining* drawdown and daily room.
    risk = min(b["nav"]-b["peak"]*(1-min(DD_STOP,rules["drawdown_pause_pct"]/100)),
               b["nav"]-b["opening"]+DAY_STOP)
    for p in b["positions"].values():
        risk -= p["mark"]*p["qty"]-performance.sell_amounts(
            p["mark"]*(1-p["shock"]),p["qty"],rules,True)[-1]
    loss = min(risk, LOSS_BUDGET)
    if loss <= 0 or budget <= 0:
        return 0
    shock = max(STRESS,order.get("shock",STRESS))
    maximum = min(1000000, q["ask_qty"], order["capacity"], budget/px, loss/(shock*px))
    for qty in range(int(maximum)//100*100, 0, -100):
        cost = performance.roundtrip(px,qty,rules,True)
        if cost["roundtrip_bps"] > rules["max_roundtrip_bps"]:
            return 0
        stress = performance.sell_amounts(px*(1-shock),qty,rules,True)[-1]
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
        shock=p["shock"], evidence=p["evidence"]))
    del b["orders"][:-20]
    b["note"] = reason


def buy(b, key, o, q, at):
    if (not key.startswith(("XSHG:5","XSHE:15","XSHE:16")) or o["arm"] not in NAMES
            or not minute_book.after(q,o["signal"],at,"ask",100)
            or not market.positive(q.get("previous")) or q["ask"]>=q["previous"]*1.05
            or max(abs(q[k]/o["ref"]-1) for k in ("ask","price")) > market.DRIFT):
        return
    qty = size(b,o,q)
    if not qty:
        b["note"] = "风险预算、费用或盘口容量不足"
        return
    amounts = performance.buy_amounts(q["ask"],qty,b["rules"])
    p = dict(name=o["name"], arm=o["arm"], qty=qty, signal=o["signal"], bought=q["quoted_at"],
             price=amounts[0], cost=amounts[-1], mark=q["price"], peak=q["price"],
             last=q["quoted_at"], stop=None, realized=0., reduced=False,
             shock=max(STRESS,o.get("shock",STRESS)), evidence=o.get("evidence"))
    b["positions"][key] = p
    b["buys"] += 1
    record(b,at,key,p,"buy",qty,amounts,NAMES[p["arm"]]+" · 板块强势确认")
    mark(b)


def manage(b, key, p, q, at, bar):
    if not market.fresh(q,at) or q["quoted_at"] <= p["last"]:
        return
    p.update(last=q["quoted_at"], mark=q["price"], peak=max(p["peak"],q["price"]))
    age = held_sessions(p["bought"][:10],b["day"])
    hard, soft = minute_book.trigger(p,dict(bar=bar),age,b["rules"])
    # A stop is an instruction, never a guaranteed price. Only a newer bid can fill.
    stop = p["stop"]
    if stop and stop["half"] and (hard or b["pause"] or b["daily_pause"]):
        # The newly observed emergency exit also requires a subsequent quote.
        p["stop"] = dict(stamp=q["quoted_at"],why=hard or "账户保护退出",half=False)
        return
    if stop and age and minute_book.after(q,stop["stamp"],at,"bid",100):
        requested = p["qty"] if not stop["half"] else max(100,p["qty"]//200*100)
        qty = min(int(q["bid_qty"])//100*100, requested)
        amounts = performance.sell_amounts(q["bid"],qty,b["rules"],True)
        cost = round(p["cost"]*qty/p["qty"],2)
        pnl = round(amounts[-1]-cost,2)
        record(b,at,key,p,"sell",qty,amounts,stop["why"],pnl)
        p.update(qty=p["qty"]-qty, cost=round(p["cost"]-cost,2), realized=round(p["realized"]+pnl,2))
        if not p["qty"]:
            b["streak"] = b["streak"]+1 if p["realized"]<0 else 0
            del b["positions"][key]
            if key not in b["touched"]:
                b["touched"].append(key)
        elif stop["half"]:
            p.update(stop=None,reduced=True)
        return
    if hard or b["pause"] or b["daily_pause"]:
        if not stop or stop["half"]:
            p["stop"] = dict(stamp=q["quoted_at"], why=hard or "账户保护退出", half=False)
    elif not stop and p["arm"]=="early":
        if soft:
            p["stop"] = dict(stamp=q["quoted_at"],why=soft,half=False)
        elif not p["reduced"] and p["qty"]>=200 and p["peak"]>=1.03*p["price"] and p["mark"]<=.985*p["peak"]:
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
        if o["revision"]!=revision or not 0 <= delay <= 90 or key in b["positions"]:
            del b["pending"][key]
            continue
        q = quotes.get(key)
        if not market.fresh(q,at) or q["quoted_at"]<=o["signal"]:
            continue
        del b["pending"][key]
        buy(b,key,o,q,at)
