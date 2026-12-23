"""P28 exploratory comparisons on the already seen minute panel, never a promotion gate."""
import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd

from . import minute_validation, precision_history, precision_rules, replay_history as hist
from . import minute_archive, precision_lab, shadow_lab, research_session

LABELS = {"macd":"多周期 MACD", "pullback":"强势首次回踩", "breakout":"开盘放量突破",
          "late":"尾盘低隔夜风险", "rotation":"ETF 动量轮动"}
REPORT = "p28:comparison"


def trend(prices, period):
    # Emit completed bars only. At 09:34 the latest 5/15 minute values are yesterday's.
    steps = 240//period
    closes = pd.Series(prices[:,period::period].reshape(-1))
    dif = closes.ewm(span=12,adjust=False).mean()-closes.ewm(span=26,adjust=False).mean()
    signal = dif.ewm(span=9,adjust=False).mean()
    ok = ((dif>0)&(dif>signal)&(closes.index>=34)).to_numpy()
    ids = np.arange(len(prices))[:,None]*steps+np.arange(241)[None,:]//period-1
    return np.r_[False,ok][ids+1]


def prepare(d):
    prices = d["price"]
    d["aligned"] = trend(prices,5)&trend(prices,15)&trend(prices,240)
    gaps = prices[1:,1]/prices[:-1,-1]-1
    d["gap_risk"] = np.r_[np.nan,pd.Series(gaps).rolling(20).min().to_numpy()]
    d["prior_vol"] = pd.DataFrame(d["vol"]).shift().rolling(20,min_periods=5).median().to_numpy()


def candidates(d, day, i, etf):
    if i>=216:
        return ["late"] if d["gap_risk"][day]>=-.03 else []
    if etf:
        return ["rotation"]
    names = []
    if d["aligned"][day,i]:
        names.append("macd")
    price = d["price"][day]
    if (d["reclaim"][day,i] and not d["reclaim"][day,4:i].any()
            and price[:i].max()>d["vwap"][day,i] and d["vol"][day,i-1]<d["vol"][day,i]):
        names.append("pullback")
    if (price[i]>price[:i].max() and d["prior_vol"][day,i]>0
            and d["vol"][day,i]>=1.2*d["prior_vol"][day,i]):
        names.append("breakout")
    return names


def evaluate(data, spec, trials, check):
    # Same round-trip fee model, next-minute fills, capacity, locks and purged
    # 55/24 split as the historical controls. These are not account receipts.
    for d in data.values():
        prepare(d)
    stocks = sorted(k for k in data if hist.asset(k)=="stock")
    funds = sorted(set(data)-set(stocks))
    rules = spec["rules"]
    scenarios = {"stock":["macd","pullback","breakout","late"],"etf":["rotation","late"]}
    dates = [dict(day=hist.days[j],end=hist.days[j+5]) for j in range(1,121)]
    _,test,hold,_ = minute_validation.split(dates)
    result = {}
    for pool,keys in (("stock",stocks),("etf",funds)):
        if len(keys)<5:
            continue
        arms = scenarios[pool]+["morning_base","late_base"]
        trades = {a:[] for a in arms}
        for day in range(1,121):
            if day%4==1:
                check()
            seen = {a:set() for a in arms}
            for i in (*range(4,30),*range(216,235)):
                breadth = [data[k]["pct"][day,i] for k in stocks if data[k]["valid"][day,i]]
                if len(breadth)<24:
                    continue
                ratio = sum(x>0 for x in breadth)/len(breadth)
                regime = "退潮" if ratio<.32 else "震荡" if ratio<.60 else "上行"
                for _,k,passed in hist.signals(data,keys,day,i,regime):
                    d = data[k]
                    names = ["late_base" if i>=216 else "morning_base"]
                    if passed and not precision_rules.feasible(k,d["price"][day,i],d["vol"][day,i],rules):
                        names.extend(candidates(d,day,i,pool=="etf"))
                    ticket = None
                    for name in names:
                        if k in seen[name] or len(seen[name])>=6:
                            continue
                        seen[name].add(k)
                        if ticket is None:
                            ticket = hist.run_one(k,d,day,i,passed,regime,rules)
                        trades[name].append(ticket)
        metrics = {}
        for name,items in trades.items():
            metrics[name] = [hist.metrics(items,part,"base",rules["initial_cash"]) for part in (test,hold)]
        target = sum(hist.asset(k)==pool for k in spec["core"])
        for arm in scenarios[pool]:
            ref = "late_base" if arm=="late" else "morning_base"
            (oos,rets),(tail,_) = metrics[arm]
            pending = sum(t["status"]=="未结算" for t in trades[arm])
            stats = precision_rules.offsets(rets,metrics[ref][0][1],trials)
            reasons = precision_rules.checks(oos,tail,stats,len(keys)==target and not pending)
            if any(v[0]["net"]<=base[0]["net"] or not v[0]["per_cash"] or not base[0]["per_cash"]
                   or v[0]["per_cash"]<=base[0]["per_cash"] for v,base in zip(metrics[arm],metrics[ref])):
                reasons.append("相对动量对照未持续改善")
            result[pool+"_"+arm] = dict(label=LABELS[arm],pool=pool,oos=oos,hold=tail,pending=pending,
                stats=stats,reasons=reasons,covered=len(keys),target=target,baseline=metrics[ref][1][0]["net"])
    return shadow_lab._dump(result)


def run(day):
    from . import intraday
    with intraday.db() as c:
        minute = minute_archive.latest(c)
        parent = precision_lab.replay_lab.latest(c)
        if not minute or not parent or parent["day"]!=day or parent["source"]!=minute["seal"]:
            return
        version = precision_lab.version(parent)
        old,_,_ = precision_lab.previous(c,version,precision_lab.version(parent,legacy_freeze=True))
        if (not old or old["source"]!=parent["seal"] or old["day"]!=day
                or minute["version"]!=minute_archive.version(minute["protocol"])
                or parent["version"]!=precision_lab.replay_lab.version(minute,parent["inputs"])):
            return
        signature = shadow_lab._digest([version,old["price_flags"],
            hashlib.sha256(Path(__file__).read_text(encoding="utf8").encode()).hexdigest()])
        key = REPORT+":"+signature
        if c.execute("SELECT 1 FROM app_meta WHERE key=?",(key,)).fetchone():
            return True
    def check():
        if not research_session.present():
            raise InterruptedError("工作台已关闭")
        research_session.check_memory("precision_research",after_close=True)
    data = {}
    for k,digest in parent["inputs"].items():
        check()
        data[k] = hist.load(k,digest)
    precision_history.pin_audit(data,old["price_flags"])
    trials = old["trials"]+6
    arms = json.loads(evaluate(data,minute["protocol"],trials,check))
    report = dict(day=day, start=hist.days[1],end=hist.days[-1], source=old["seal"],
                  version=signature, research_only=True, trials=trials, arms=arms)
    check()
    with intraday.db(True) as c:
        if precision_lab.replay_lab.latest(c)["seal"]!=parent["seal"]:
            raise ValueError("分钟归档变化，停止对照")
        c.execute("INSERT OR IGNORE INTO app_meta(key,value) VALUES(?,?)",(key,shadow_lab._dump(report)))
    return True
