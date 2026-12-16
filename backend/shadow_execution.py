"""P12: independent, daily-bar execution estimate for frozen P11 budgets."""
from decimal import Decimal, ROUND_HALF_UP
import math

import pandas as pd

VERSION = "execution-v1"
RULES = dict(commission=.00025, minimum=5., sell_tax=.0005, slip_bps=5.,
             impact_bps=10., participation=.001, window=20)


def _money(value):
    return float(Decimal(str(value)).quantize(Decimal(".01"), rounding=ROUND_HALF_UP))


def _board(symbol):
    code = symbol.split(":")[-1]
    if code.startswith(("688", "689")):
        return 200, 1, .20, 100_000
    if code.startswith(("300", "301")):
        return 100, 100, .20, 300_000
    return 100, 100, .10, 1_000_000


def _bar(frame, day, rules):
    day = pd.Timestamp(day)
    if day not in frame.index:
        return None
    i = frame.index.get_loc(day)
    if i < 1 or "volume" not in frame or not frame.iloc[i].volume > 0:
        return None
    # The size estimate excludes today's not-yet-known total volume. At settlement
    # the entire reported volume is a physical ceiling, not an opening auction quote.
    window = rules["window"]
    prior = frame.volume.iloc[max(0, i-window):i]
    cap = int(prior.median()*rules["participation"]) if len(prior) == window else 0
    return {"open": float(frame.iloc[i].open), "prev": float(frame.iloc[i-1].close),
            "close": float(frame.iloc[i].close), "cap": min(cap, int(frame.iloc[i].volume)),
            "used": 0, "short": len(prior) < window}


def _order(key, symbol, day, bar, rules, *, budget=None, holding=None, available_cash=0.):
    buy = holding is None
    lot, step, band, maximum = _board(symbol)
    result = dict(day=day, key=key, symbol=symbol, side="买" if buy else "卖",
                  budget=budget, qty=0, gross=0., commission=0., tax=0., slip=0., impact=0.,
                  price=None, requested=0 if buy else holding["qty"])

    def reject(reason):
        return dict(result, reason=reason)

    if buy and budget <= 0:
        return reject("无可用预算")
    if not buy and day <= holding["entry"]:
        return reject("T+1 锁定")
    if not bar:
        return reject("缺报价或零成交")
    opening = _money(bar["open"])
    prev = Decimal(str(bar["prev"]))
    rate = Decimal(str(band))
    high = max(_money(prev*(1+rate)), _money(prev+Decimal(".01")))
    low = max(.01, min(_money(prev*(1-rate)), _money(prev-Decimal(".01"))))
    result.update(open=opening, capacity=bar["cap"]-bar["used"])
    if buy and opening >= high:
        return reject("开盘涨停")
    if not buy and opening <= low:
        return reject("开盘跌停")
    if opening < low or opening > high or opening <= 0:
        return reject("超出常规价格区间")
    if bar["short"]:
        return reject("历史成交量不足")
    # With front-adjusted bars, roll the prior booked value onto the fresh price
    # basis. This is an approximation, not a reconstruction of corporate actions.
    factor = 1. if buy else holding["mark"]/bar["prev"]
    if buy:
        result["requested"] = int(budget / opening) // step * step
        if result["requested"] < lot:
            return reject("不足起买股数")
    ceiling = min(result["requested"], maximum, result["capacity"])
    odd_exit = not buy and ceiling == holding["qty"] and ceiling < lot
    if ceiling < lot and not odd_exit:
        return reject("流动性不足")

    def fill(qty):
        fraction = (bar["used"] + qty)/bar["cap"]
        impact = rules["impact_bps"]*math.sqrt(fraction)

        def adverse(bps):
            adjusted = opening*(1 + (1 if buy else -1)*bps/10000)
            return min(high, max(low, _money(adjusted)))

        baseline = adverse(rules["slip_bps"])
        price = adverse(rules["slip_bps"] + impact)
        gross = _money(price*qty*factor)
        commission = max(rules["minimum"], _money(gross*rules["commission"]))
        tax = 0. if buy else _money(gross*rules["sell_tax"])
        return dict(qty=qty, price=price, gross=gross, commission=commission, tax=tax,
                    slip=_money(abs(baseline-opening)*qty*factor),
                    impact=_money(abs(price-baseline)*qty*factor), factor=factor)

    if buy:
        # Budget includes fees and size-dependent impact, both monotone in size.
        left, right = lot//step, ceiling//step
        while left <= right:
            mid = (left+right)//2
            trial = fill(mid*step)
            if _money(trial["gross"] + trial["commission"]) <= budget:
                left = mid + 1
            else:
                right = mid - 1
        qty = right*step
        if qty < lot:
            return reject("含费用不足起买股数")
    else:
        qty = ceiling if odd_exit else ceiling//step*step
    execution = fill(qty)
    shortfall = _money(execution["commission"] + execution["tax"] - execution["gross"])
    if not buy and shortfall > available_cash:
        return reject("卖出金额不足费用")
    result.update(execution)
    bar["used"] += qty
    if qty < result["requested"]:
        result["reason"] = "部分成交" if ceiling < result["requested"] else "费用后缩量"
    else:
        result["reason"] = "成交"
    return result


def new(capital, day):
    return dict(version=VERSION, start=day, initial=capital, cash=capital, rules=dict(RULES),
                positions={}, pending={}, benchmark={}, reference=capital, recent=[],
                totals=dict(orders=0, fills=0, partial=0, delayed=0, skipped=0,
                            commission=0., tax=0., slip=0., impact=0., budget=0., deployed=0.))


def _equity(state):
    return state["cash"] + sum(p["mark"]*p["qty"] for group in state["positions"].values()
                                for p in group.values())


def freeze(state, books, overlay, frozen, day):
    if state["version"] != VERSION:
        raise ValueError("成交模型版本不一致")
    weights = overlay["rows"]
    total = sum(r["guarded"] for r in weights.values()) + overlay["reserve"]["guarded"]
    targets = {}
    reference_cash = max(0., state["reference"] - sum(r["value"] for r in state["benchmark"].values()))
    free = sum(weights[k]["guarded"] for k in frozen)/total
    reference_scale = min(state["reference"], reference_cash/free) if free else 0.
    for key in sorted(frozen):
        book = books[key]
        weight = weights[key]["guarded"]/total
        state["benchmark"][key] = {"nav": book["accounts"]["guard"]["nav"],
                                    "value": reference_scale*weight}
        cycle = book["cycle"]
        target = weight * cycle["plans"]["guard"]["target"]
        if not target:
            continue
        if state["positions"].get(key):
            state["totals"]["skipped"] += 1
            continue
        targets[key] = target
    # Splitting only uncommitted cash avoids financing today's order with a
    # hoped-for exit tomorrow. Orders do not retry after their first open.
    scale = min(_equity(state), state["cash"]/sum(targets.values())) if targets else 0.
    for key, target in targets.items():
        book = books[key]
        names = [p["symbol"] for p in book["cycle"]["snapshot"]["picks"]]
        amount = math.floor(scale*target/len(names)*100)/100
        state["pending"][key] = dict(signal=day, names=names, amount=amount, horizon=book["horizon"])


def mark(state, books, data, event):
    day = event["day"]
    orders, bars = [], {}
    positions = state["positions"]
    rules = state["rules"]
    totals = state["totals"]
    for key, record in event["records"].items():
        unit = state["benchmark"].get(key)
        if unit:
            current = books[key]["accounts"]["guard"]["nav"]
            updated = unit["value"] * current/unit["nav"]
            state["reference"] += updated - unit["value"]
            unit.update(value=updated, nav=current)
            if "returns" in record:
                del state["benchmark"][key]

    def quote(symbol):
        if symbol not in bars:
            bars[symbol] = _bar(data[symbol], day, rules)
        return bars[symbol]

    # All sleeves share one participation budget per stock. Pending exits first.
    reserved = _money(sum(p["amount"]*len(p["names"]) for p in state["pending"].values()))
    for key in sorted(positions):
        group = positions[key]
        for symbol in sorted(group):
            h = group[symbol]
            bar = quote(symbol)
            h["left"] -= 1
            if h["left"] <= 0 or h["stop"]:
                order = _order(key, symbol, day, bar, rules, holding=h,
                               available_cash=max(0., _money(state["cash"] - reserved)))
                orders.append(order)
                h["qty"] -= order["qty"]
                state["cash"] = _money(state["cash"] + order["gross"] - order["commission"] - order["tax"])
                if not h["qty"]:
                    del group[symbol]
                    continue
                totals["delayed"] += 1
            if bar:
                h["mark"] *= bar["close"]/bar["prev"]
        if not group:
            del positions[key]

    for key, plan in sorted(state["pending"].items()):
        if day <= plan["signal"]:
            raise ValueError("禁止在冻结日或更早成交")
        for symbol in plan["names"]:
            bar = quote(symbol)
            order = _order(key, symbol, day, bar, rules, budget=plan["amount"])
            orders.append(order)
            totals["budget"] = _money(totals["budget"] + plan["amount"])
            if order["qty"]:
                spend = _money(order["gross"] + order["commission"])
                state["cash"] = _money(state["cash"] - spend)
                totals["deployed"] = _money(totals["deployed"] + spend)
                positions.setdefault(key, {})[symbol] = dict(qty=order["qty"], entry=day, mark=bar["close"],
                                                             left=plan["horizon"], stop=False)
    state["pending"].clear()
    for key, group in positions.items():
        if "guard" in event["records"].get(key, {}).get("stops", []):
            for h in group.values():
                h["stop"] = True

    for order in orders:
        totals["orders"] += 1
        totals["fills"] += int(order["qty"] > 0)
        totals["partial"] += int(0 < order["qty"] < order["requested"])
        for field in ("commission", "tax", "slip", "impact"):
            totals[field] = _money(totals[field] + order[field])
    equity = _equity(state)
    if state["cash"] < 0 or not math.isfinite(equity):
        raise ValueError("仿真成交资金异常，取消本批记账")
    state["recent"] = (state["recent"] + orders)[-60:]
    event["execution"] = {"equity": _money(equity), "cash": state["cash"],
                          "reference": _money(state["reference"]), "orders": orders}


def report(state):
    if not state:
        return None
    equity = _equity(state)
    positions = [dict(key=k, symbol=s, qty=h["qty"], value=_money(h["qty"]*h["mark"]),
                      entry=h["entry"], left=max(h["left"], 0), stop=h["stop"])
                 for k, group in sorted(state["positions"].items()) for s, h in sorted(group.items())]
    totals = state["totals"]
    return {"version": state["version"], "start": state["start"], "rules": state["rules"],
            "cash": state["cash"], "equity": _money(equity), "reference": _money(state["reference"]),
            "excess": 100*(equity-state["reference"])/state["initial"],
            "positions": positions, "totals": totals, "recent": state["recent"][::-1],
            "pending": sum(len(p["names"]) for p in state["pending"].values()),
            "utilization": 100*totals["deployed"]/totals["budget"] if totals["budget"] else None}
