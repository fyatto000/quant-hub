"""One daily-bar simulator for historical replay and sealed P23 observation."""
import math

from . import performance, profit_signals as ps, shadow_execution
from .expert_signals import volumes
from .forward_versions import drawdown

FEES = ("commission_rate", "min_commission", "slippage_bps", "stamp_duty_rate")
RULES = FEES + ("initial_cash", "max_roundtrip_bps", "max_total_pct", "max_single_pct",
                "max_industry_pct", "default_stop_loss_pct", "drawdown_pause_pct")


def new(rules):
    cash = rules["initial_cash"]
    return dict(cash=cash, nav=cash, peak=cash, pos={}, buy={}, sell={}, fees=0.,
                traded=0., fills=0, blocked=0, best=0., invested=False, events=[])


def tape(panel, states, groups, flags, etf):
    close = panel["close"]
    ret = close.pct_change(fill_method=None)
    vol = volumes(panel)
    capacity = vol.shift().rolling(20).median()*.001
    caps = ps.exposure_lab._signals(close,states.to_numpy())
    # Only today's prints can constrain an already frozen order. No sizing
    # on today's close or final volume at the preceding decision.
    rows = []
    for i, dt in enumerate(close.index):
        rows.append(dict(day=str(dt.date()), etf=etf, state=states.iloc[i],
                         cap=caps[i]["cap"], groups=groups.get(dt,{}),
                         blocked={s for s,v in flags.get(dt,{}).items() if v}))
    for k, frame in dict(open=panel["open"], close=close, prev=close.shift(),
                         capacity=capacity, volume=vol, ma=close.rolling(20).mean(),
                         short=close.rolling(5).mean(), sigma=ret.rolling(20).std()).items():
        for row, values in zip(rows, frame.to_dict("records")):
            row[k] = values
    return rows


def event(b, row, symbol, reason, qty=0):
    b["events"].append(dict(day=row["day"], symbol=symbol, reason=reason, qty=qty))
    del b["events"][:-12]
    if not qty:
        b["blocked"] += 1


def execute(b, row, rules, stress=False):
    fees = dict(rules)
    if stress:
        fees.update({k:rules[k]*2 for k in FEES})
    etf = row["etf"]
    pos = b["pos"]
    # Rebase stored marks for newly adjusted history; no fictitious overnight P&L.
    for s,p in pos.items():
        prev = row["prev"][s]
        if not 0 < prev < math.inf:
            raise ValueError("影子持仓缺少前收")
        ratio = p["mark"]/prev
        p["scale"] *= ratio
        p["peak"] /= ratio
        p["entry"] /= ratio
    orders = [(s,False) for s in sorted(b["sell"])] + [(s,True) for s in b["buy"]]
    sold = set()
    for s,buy in orders:
        price, prev = row["open"][s], row["prev"][s]
        lot, step, _, maximum = shadow_execution._board(s)
        limit = ps.bt._limit_up_threshold(s)-1
        cap = min(maximum,row["capacity"][s],row["volume"][s])
        if (not all(math.isfinite(x) and x>0 for x in (price,prev,row["capacity"][s],row["volume"][s]))
                or (price/prev-1)*(1 if buy else -1) >= limit-1e-9):
            event(b,row,s,"限价或无成交")
            continue
        if buy:
            if s in pos or s in sold or s in b["sell"]:
                continue
            plan = b["buy"][s]
            used = sum(p["qty"]*p["scale"]*row["open"][sym] for sym,p in pos.items())
            group = sum(p["qty"]*p["scale"]*row["open"][sym] for sym,p in pos.items()
                        if p["group"]==plan["group"])
            nav = b["cash"] + used
            budget = min(b["cash"],plan["budget"],nav*rules["max_total_pct"]/100-used,
                         nav*rules["max_single_pct"]/100,nav*rules["max_industry_pct"]/100-group)
            qty = int(min(cap,budget/price))//step*step
            while qty >= lot:
                fill,gross,fee,tax,cost = performance.buy_amounts(price,qty,fees)
                if cost<=budget:
                    break
                qty -= step
            if qty<lot or performance.roundtrip(price,qty,rules,etf)["roundtrip_bps"] > rules["max_roundtrip_bps"]:
                event(b,row,s,"预算、整手或成本上限")
                continue
            pos[s] = dict(qty=qty, cost=cost, scale=1., peak=fill, entry=fill, mark=price,
                          day=row["day"], age=0, group=plan["group"])
            b["cash"] -= cost
            event(b,row,s,"建仓",qty)
        else:
            p = pos[s]
            qty = p["qty"] if cap>=p["qty"] else int(cap)//step*step
            if p["day"] >= row["day"] or qty<min(lot,p["qty"]):
                event(b,row,s,"T+1 或容量不足，顺延")
                continue
            fill,gross,fee,tax,net = performance.sell_amounts(price*p["scale"],qty,fees,etf)
            price *= p["scale"]
            if net+b["cash"] < 0:
                event(b,row,s,"费用超出可用资金")
                continue
            b["cash"] += net
            # Track the whole trade for leave-best-out, including partial fills.
            p["cost"] -= net
            p["qty"] -= qty
            if not p["qty"]:
                b["best"] = max(b["best"], -p["cost"])
                del pos[s]
                sold.add(s)
                event(b,row,s,b["sell"].pop(s),-qty)
            else:
                event(b,row,s,"部分成交，余量顺延",-qty)
        b["fills"] += 1
        b["fees"] += fee+tax+abs(fill-price)*qty
        b["traded"] += gross
    b["buy"] = {}
    for s,p in pos.items():
        px = row["close"][s]
        if not 0 < px < math.inf:
            raise ValueError("影子持仓缺少收盘价")
        p.update(mark=px, peak=max(p["peak"],px), age=p["age"]+1)
    b["invested"] |= bool(pos)
    b["nav"] = b["cash"]+sum(p["mark"]*p["qty"]*p["scale"] for p in pos.values())
    b["peak"] = max(b["peak"], b["nav"])


def plan(b,row,scores,rules,model,edge,open_cycle,*,observed=True):
    ranks = sorted((s for s,x in scores.items() if math.isfinite(x)),key=lambda s:(-scores[s],s))
    cap = min(row["cap"],rules["max_total_pct"]/100)
    if model=="C":
        cap *= .5 if row["state"]!="trend_bull" or b["nav"] < .97*b["peak"] else 1.
    if b["nav"] <= b["peak"]*(1-min(10,rules["drawdown_pause_pct"])/100):
        cap = 0.
    stop = min(rules["default_stop_loss_pct"], 3.5 if model=="C" else 5.)/100
    for s,p in b["pos"].items():
        if s in b["sell"]:
            continue
        reason = None
        if observed:
            price = p["mark"]
            if not cap or s in row["blocked"]:
                reason = "风险降仓"
            elif price<=p["entry"]*(1-stop):
                reason = "止损"
            elif price>p["entry"] and price<=p["peak"]*(.98 if model=="C" else .97):
                reason = "盈利回撤"
            elif price<p["entry"] and price<row["ma"][s] and s not in ranks[:len(ranks)*3//4]:
                reason = "趋势走弱"
            elif p["age"]>=4 and price<=p["entry"] and price<row["short"][s]:
                reason = "时间退出"
        if p["age"]>=5 and not reason:
            # Only B can carry a high-ranked winner across a boundary. A
            # missed review cannot extend an existing five-day mandate.
            keep = (observed and model=="B" and p["age"]<11 and s in ranks[:6]
                    and p["mark"]>p["entry"] and p["mark"]*p["scale"]*p["qty"]<=b["nav"]*cap/4)
            if not keep:
                reason = "到期"
        if reason:
            b["sell"][s] = reason
    if not observed or not open_cycle or cap<=0 or len(ranks)<4:
        return
    for s in ranks[:4]:
        if s in row["blocked"] or s in b["pos"] or len(b["pos"])+len(b["buy"])>=4:
            continue
        sigma = row["sigma"][s]
        if not 0<sigma<math.inf:
            continue
        fraction = min(.25,.25*.18/(sigma*math.sqrt(252)),.005/max(.04,2*sigma))
        group = row["groups"].get(s)
        if not row["etf"] and not group:
            fraction *= .5
        budget = b["nav"]*cap*fraction
        px = row["close"][s]
        qty = int(budget/px)//100*100
        if not qty:
            continue
        cost = performance.roundtrip(px,qty,rules,row["etf"])["roundtrip_bps"]
        if model=="B" and edge*10000<=cost:
            continue
        b["buy"][s] = dict(budget=round(budget,2),group=group or ("ETF" if row["etf"] else "未知"))


def replay(rows,scores,edge,rules,model,start,end,stress=False):
    b = new(rules)
    curve = [b["nav"]]
    outcomes = {}
    signals = cash = 0
    for i in range(start,end):
        row = rows[i]
        execute(b,row,rules,stress)
        curve.append(b["nav"])
        if (i-start)%6==0:
            if i>start:
                outcomes.setdefault(rows[i-6]["state"],[]).append(curve[-1]/curve[-7]-1)
        cycle = (i-start)%6==0 and i+6<end
        if cycle:
            signals += 1
            cash += int(not row["cap"] or not any(math.isfinite(v) for v in scores[i].values()))
        plan(b,row,scores[i],rules,model,edge[i],cycle)
    # Value any unsold positions net of estimated liquidation expenses.
    liquidation = b["cash"]
    best = b["best"]
    fees = {k:rules[k]*(2 if stress else 1) for k in FEES}
    for p in b["pos"].values():
        net = performance.sell_amounts(p["mark"]*p["scale"],p["qty"],fees,row["etf"])[-1]
        liquidation += net
        best = max(best,net-p["cost"])
    curve.append(liquidation)
    regimes = {k:round(100*(math.prod(1+r for r in v)-1),5) for k,v in outcomes.items() if len(v)>=2}
    return dict(net=round(100*(liquidation/curve[0]-1),5), dd=round(100*drawdown(curve),4),
                ex_best=round(100*((liquidation-best)/curve[0]-1),5), regimes=regimes,
                cycles=signals, idle=cash, trades=b["fills"], blocked=b["blocked"], costs=round(b["fees"],2),
                turnover=round(100*b["traded"]/curve[0],2))
