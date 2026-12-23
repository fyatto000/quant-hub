"""Read-only diagnosis on the already seen P26 period. Never used as a fresh holdout."""
from collections import Counter, defaultdict

import numpy as np

from . import minute_book as book, minute_validation as validation, replay_history as hist
from . import precision_rules as rules


def attribution(t, data, day, field):
    """Split net P&L at the closing print and first executable next-day minute, including fees."""
    qty = t["qty"]
    sold = t[field+"_sold"]
    exits = np.flatnonzero(data["execute"][day+1] & (data["vol"][day+1]*.05 >= qty))
    if not len(exits) or hist.days[day+1]+" "+hist.minutes[exits[0]] > sold:
        return None
    close = data["price"][day,-1]
    next_price = float(data["fill"][day+1,exits[0]])
    before = round(float(close*qty-t["cost"]),2)
    gap = round(float((next_price-close)*qty),2)
    return before, gap, round(t[field]-before-gap,2)


def breakdown(sample, field, data):
    sums = Counter()
    reasons = Counter()
    for t in sample:
        if t["status"] != "完成":
            continue
        parts = attribution(t, data[t["key"]], hist.days.index(t["day"]), field)
        if parts is None:
            sums["unavailable"] += 1
            continue
        if t["flagged"]:
            sums["unverified"] += 1
            continue
        sums["matched"] += 1
        reasons[t[field+"_why"]] += 1
        for key, value in zip(("intraday", "overnight", "after"), parts):
            sums[key] += value
    return dict(totals={k:round(v,2) for k,v in sums.items()}, exits=dict(reasons))


def paired(sample, references, field, dates):
    """Diagnostic only. Match the first N fills in signal order per day at equal entry cash."""
    def group(items):
        groups = defaultdict(list)
        for t in items:
            if t["status"] == "完成":
                groups[t["day"]].append(t)
        return groups
    left, right = group(sample), group(references)
    count = 0
    values = []
    for d in dates:
        key = d["day"]
        for a,b in zip(left[key],right[key]):
            values.append(a[field]/a["cost"] - b["base"]/b["cost"])
            count += 1
    return dict(pairs=count, edge=100*sum(values)/count if count else None)


def summarize(samples, dates, count, target, capital, trials, data):
    _,test,hold,_ = validation.split(dates)
    measured = sum(x["observations"]>0 for x in dates)
    report = dict(days=measured, count=count, target=target, arms={})
    if not measured:
        return report
    arms = report["arms"]
    for name in rules.ARMS:
        trades = samples[name]
        field = "exit" if name=="early" else "base"
        oos, returns = hist.metrics(trades,test,name if name=="early" else "base",capital)
        tail, _ = hist.metrics(trades,hold,name if name=="early" else "base",capital)
        pending = sum(t["status"]=="未结算" for t in trades)
        if name == "base":
            control = returns
        stats = rules.offsets(returns,control,trials)
        reference = samples["base" if name in ("base","strength") else "strength"]
        pairs = [paired(trades,reference,field,s) for s in (test,hold)]
        vetoes = []
        if name != "base":
            vetoes = rules.checks(oos,tail,stats,measured==120 and count==target and
                                  not pending and not arms["base"]["pending"])
            if any(x["net"]<=ref["net"] or x["per_cash"] is None or ref["per_cash"] is None
                   or x["per_cash"]<=ref["per_cash"]
                   for x,ref in ((oos,arms["base"]["oos"]),(tail,arms["base"]["hold"]))):
                vetoes.append("未持续跑赢动量及单位资金对照")
            if any(not x["pairs"] or x["edge"]<=0 for x in pairs):
                vetoes.append("同日等笔数资金对照未改善")
        tail_days = {x["day"] for x in hold}
        split = breakdown([x for x in trades if x["day"] in tail_days],field,data)
        arms[name] = dict(oos=oos,hold=tail,stats=stats,paired=pairs,pending=pending,reasons=vetoes,
                          status="对照" if name=="base" else "淘汰" if vetoes else "保留观察", attribution=split)
    return report


def pin_audit(data, frozen):
    # P26 reads a rolling daily CSV to flag corporate-action or coverage mismatches.
    # The executable minute files already have separate, parent-verified checksums.
    if frozen is None:
        return {k:np.packbits(d["flags"]).tobytes().hex() for k,d in data.items()}
    if set(frozen)!=set(data):
        raise ValueError("价格核验清单与分钟清单不一致")
    for key, d in data.items():
        raw = np.frombuffer(bytes.fromhex(frozen[key]),dtype=np.uint8)
        if len(raw)!=(len(hist.days)+7)//8:
            raise ValueError("价格核验标记长度异常")
        d["flags"] = np.unpackbits(raw)[:len(hist.days)].astype(bool)
    return frozen


def compare_controls(report, original):
    for kind,pool in report["pools"].items():
        if not pool["arms"]:
            continue
        a,b = pool["arms"]["base"], original["pools"][kind]["arms"]["base"]
        diff = {}
        for stage in ("oos","hold"):
            for key in ("net","stress","ex_best","active","fills","locked","attempts","dd","per_cash"):
                if a[stage][key]!=b[stage][key]:
                    raise ValueError("P27 动量对照与 P26 执行结果不一致")
            if any(a[stage][k]!=b[stage][k] for k in ("clean","flagged")):
                diff[stage] = dict(previous=b[stage]["flagged"],current=a[stage]["flagged"])
        pool["audit_delta"] = diff


def evaluate(spec, inputs, trials, check, frozen=None):
    data = {}
    for k,digest in inputs.items():
        check()
        data[k] = hist.load(k,digest)
    price_flags = pin_audit(data,frozen)
    names = {p:[k for k in data if hist.asset(k)==p] for p in book.KINDS}
    samples = {p:{name:[] for name in rules.ARMS} for p in book.KINDS}
    dates = {p:[] for p in book.KINDS}
    audit = {p:Counter() for p in book.KINDS}
    for day in range(1,121):
        if day%4==1:
            check()
        observations = Counter()
        seen = {p:set() for p in book.KINDS}
        selected = {p:set() for p in book.KINDS}
        causes = {p:{} for p in book.KINDS}
        for i in range(4,29):
            breadth = [data[k]["pct"][day,i] for k in names["stock"] if data[k]["valid"][day,i]]
            if len(breadth)<24:
                continue
            width = sum(x>0 for x in breadth)/len(breadth)
            regime = "退潮" if width<.32 else "上行" if width>=.6 else "震荡"
            for p,keys in names.items():
                if sum(data[k]["valid"][day,i] for k in keys)<max(5,len(keys)*.8):
                    continue
                observations[p]+=1
                bucket = samples[p]
                for _,k,passed in hist.signals(data,keys,day,i,regime):
                    d = data[k]
                    trade = None
                    if k not in seen[p] and len(seen[p])<book.SLOTS:
                        seen[p].add(k)
                        trade = hist.run_one(k,d,day,i,passed,regime,spec["rules"])
                        bucket["base"].append(trade)
                    if k in selected[p]:
                        continue
                    reason = rules.feasible(k,d["price"][day,i],d["vol"][day,i],spec["rules"])
                    if reason or not passed or len(selected[p])>=book.SLOTS:
                        causes[p][k] = reason or ("未确认" if not passed else "名额已满")
                        continue
                    # Reserve once on signal, never retry on knowledge of the next fill.
                    selected[p].add(k)
                    causes[p].pop(k,None)
                    if trade is None:
                        trade = hist.run_one(k,d,day,i,passed,regime,spec["rules"])
                    prior = d["vol"][max(0,day-rules.WINDOW):day,i]
                    triple = [dict(close=d["price"][day,j], high=d["price"][day,:j+1].max(),
                                   vwap=d["vwap"][day,j]) for j in range(i-2,i+1)]
                    flags = rules.features(d["vol"][day,i],prior,triple)
                    if flags["ratio"] is None:
                        audit[p]["同刻量样本不足"]+=1
                    for name in rules.ARMS[1:]:
                        if flags[name]:
                            bucket[name].append(trade)
        for p in book.KINDS:
            audit[p].update(causes[p].values())
            dates[p].append(dict(day=hist.days[day],end=hist.days[day+5],observations=observations[p]))
    pools = {}
    for p in book.KINDS:
        check()
        target = sum(hist.asset(k)==p for k in spec["core"])
        pools[p] = summarize(samples[p],dates[p],len(names[p]),target,spec["rules"]["initial_cash"],trials,data)
        pools[p]["audit"] = dict(audit[p])
        if p=="etf":
            pools[p]["coverage"] = [dict(code=k[-6:], label=rules.ETF_TAGS.get(k[-6:],"类别待核"),
                                         verified=k in data) for k in spec["core"] if hist.asset(k)==p]
    return dict(price_flags=price_flags, pools=pools, bars=sum(d["audit"]["bars"] for d in data.values()),
                start=hist.days[1], end=hist.days[-1])
