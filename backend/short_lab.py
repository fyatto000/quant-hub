"""P24 independent short-horizon experiments and sealed next-session plans."""
from contextlib import closing
from pathlib import Path
import hashlib
import json
import math

import numpy as np
import pandas as pd

from . import expert_lab as parent, expert_signals, expert_book as book
from . import profit_signals, shadow_lab as shadow, strategy_lab, system_ops as ops

PREFIX = "p24:short:"
STOCK = ("MACD 加速","放量突破","主升趋势","强势回踩","板块龙头","日内动量")
ETF = ("ETF 轮动",)


def lanes(panel, groups, etf):
    """All indicators are trailing, ranks are cross-sectional at the same close."""
    c = panel["close"]
    opening = panel["open"]
    volume = expert_signals.volumes(panel)
    rank = expert_signals.rank
    daily = c.pct_change(fill_method=None)
    fast = c.pct_change(5,fill_method=None)
    mid = c.pct_change(20,fill_method=None)
    dif = c.ewm(span=12, adjust=False).mean()-c.ewm(span=26, adjust=False).mean()
    hist = dif-dif.ewm(span=9,adjust=False).mean()
    sigma = daily.rolling(20).std().replace(0,np.nan)
    pressure = volume/volume.shift().rolling(20).mean().replace(0,np.nan)
    ma5,ma10,ma20 = [c.rolling(n).mean() for n in (5,10,20)]
    weak = ((hist < 0) & (c < ma10)) | (c < ma20*(1-1.5*sigma.clip(.01,.04)))
    if etf:
        return {ETF[0]: .4*rank(mid/sigma)+.35*rank(fast)+.25*rank(-daily.clip(upper=0).rolling(10).std())}, weak
    peer = c.copy()*np.nan
    for stamp,mapping in groups.items():
        g = fast.loc[stamp].groupby(pd.Series(mapping))
        strength = g.transform("median").where(g.transform("count")>=3)
        peer.loc[stamp] = .6*strength+.4*fast.loc[stamp]
        weak.loc[stamp] |= ((strength<-.02)&(daily.loc[stamp]<0)).fillna(False)
    trend = .4*rank(ma5/ma10)+.3*rank(ma10/ma20)+.3*rank(mid/sigma)
    breakout = c/c.shift().rolling(20).max()
    return dict(zip(STOCK,(
        .45*rank(hist/c)+.35*rank(hist.diff()/c)+.2*rank(dif/c),
        .50*rank(breakout)+.3*rank(pressure)+.2*rank(daily),
        trend,
        .50*rank(mid)+.30*rank(-(c/ma5-1).abs())+.2*rank(-pressure),
        .60*rank(peer)+.25*rank(fast)+.15*rank(pressure),
        .50*rank(c/opening)+.30*rank(daily)+.2*rank(pressure),
    ))), weak


def evaluate(frames, factors, etf, day, trials, rules, old):
    panel,groups,_,prism,regimes = profit_signals.reference_panel(frames,etf,factors,day)
    scores, weak = lanes(panel,groups,etf)
    flags = {} if etf else parent.point_in_time_fundamentals(panel["symbols"],panel["dates"],quality={})[0]
    rows = book.tape(panel,regimes,groups,flags,etf)
    # The same safety overlay applies to the execution benchmark and candidates.
    for row,(_,bad) in zip(rows,weak.iterrows()):
        row["blocked"].update(bad[bad].index)
    known,risk = parent.paired.portfolio_risk.classifications(list(frames))
    rows[-1]["blocked"].update((set(frames)-known.keys())|risk)
    n = len(rows)
    edge = [0.]*n
    records = {k:v.to_dict("records") for k,v in dict(PRISM=prism,**scores).items()}
    state = old or parent.new_state(records,rules)
    if set(state["books"])!=set(records):
        raise ValueError("P24 冻结清单变化")
    reports = {}
    for name,values in records.items():
        parent.check(day)
        info = reports[name] = {}
        for split,start,end in (("oos",int(.55*n),int(.8*n)),("hold",int(.8*n),n)):
            args = rows,values,edge,rules,name,start,end
            replay = info[split] = book.replay(*args)
            if name!="PRISM":
                replay["stress"] = book.replay(*args,stress=True)["net"]
                replay["relative"] = replay["net"]-reports["PRISM"][split]["net"]
    parent.advance(state,rows,records,edge,rules,day)
    capacity = expert_signals.volumes(panel).tail(20).median()*.001
    for name,score in scores.items():
        parent.check(day)
        b, lane = state["books"][name],state["lanes"][name]
        for key,order in b["buy"].items():
            qty = capacity[key]
            order["max_qty"] = int(qty) if math.isfinite(qty) and qty>0 else 0
        info = reports[name]
        days = int((score.count(axis=1)>=5).sum())
        if days>=120:
            rating = expert_signals.grade(score,panel,trials)
            reasons = parent.review(lane,rating,info,day)
        else:
            rating = dict(grade="—",passed=False)
            reasons = ["有效横截面不足 120 日"]
        rounds = lane["rounds"][-12:]
        wins = sum(x["candidate"]>x["reference"] for x in rounds)
        if len(rounds)<12 or wins<8 or sum(x["invested"] for x in rounds)<8:
            reasons.append("前瞻需 12 期、8 胜且 8 期有仓")
        elif any(math.prod(1+x[k] for x in rounds)<=1 for k in ("candidate","stress")):
            reasons.append("净收益或双倍成本收益不足")
        info.update(rating=rating,days=days,reasons=list(dict.fromkeys(reasons)),wins=wins,
                    samples=len(lane["rounds"]),pending=list(b["buy"]),exits=b["sell"],due=state["due"],
                    net=round(100*(b["nav"]/rules["initial_cash"]-1),4))
    del reports["PRISM"]
    return state,reports


def latest(c):
    row = c.execute("SELECT value FROM app_meta WHERE key GLOB ? ORDER BY key DESC LIMIT 1",
                    (PREFIX+"*",)).fetchone()
    return json.loads(row[0]) if row else {}


def version(source):
    files = [Path(__file__), Path(__file__).with_name("short_route.py"), Path(parent.__file__), Path(book.__file__), Path(expert_signals.__file__)]
    return shadow._digest([source, [hashlib.sha256(p.read_text(encoding="utf8").encode()).hexdigest() for p in files]])


def run(day):
    parent.check(day)
    if not strategy_lab._LOCK.acquire(blocking=False):
        raise ValueError("等待其他策略实验结束")
    try:
        with closing(ops._connect()) as c:
            old, p23 = latest(c), parent._previous(c)
            if old.get("day")==day:
                return old["summary"]
            if old.get("day","")>day or p23.get("day")!=day or shadow._digest(p23["protocol"])!=p23["version"]:
                raise ValueError("等待当日 P23 完整归档")
            protocol = p23["protocol"]
            v = version(p23["version"])
            if old and old["version"]!=v:
                raise ValueError("短线研究版本变化，保留已有验证")
        frames = parent.LAB._load(day,protocol["pools"])
        factors = parent.paired.frozen_factors(shadow.list_factors(),protocol["factors"])
        trials = max(old.get("trials",0),p23["trials"]+len(STOCK)+len(ETF)+2)
        states,info = {},{}
        for pool,keys in protocol["pools"].items():
            if set(frames[pool])!=set(keys):
                raise ValueError("P24 核心池数据缺失")
            states[pool],reports = evaluate(frames[pool],factors,pool=="etf_core",day,trials,
                                            protocol["rules"],old.get("states",{}).get(pool))
            info.update(reports)
        from .short_review import review_day
        tracking,feedback = review_day(day,protocol["account"],old.get("tracking",[]),frames)
        from .short_route import eligible
        ready = []
        for name,x in info.items():
            lane = states["etf_core" if name in ETF else "ashare_core"]["lanes"][name]
            if eligible(x,lane):
                ready.append(name)
            elif not x["reasons"]:
                x["reasons"].append("近期相对收益或验证复核未通过")
        summary = dict(day=day,version=v[:12],trials=trials,models=info,ready=ready,feedback=feedback,
                       action=f"短线 {len(info)} 组 · 独立达标 {len(ready)} · 待盘中复核")
        record = dict(day=day,version=v,source=p23["version"],states=states,trials=trials,
                      tracking=tracking,summary=summary)
        record["seal"] = shadow._digest(record)
        with closing(ops._connect()) as c,c:
            c.execute("BEGIN IMMEDIATE")
            parent.LAB._check(day)
            if latest(c).get("day")!=old.get("day"):
                raise ValueError("P24 快照已更新")
            c.execute("INSERT INTO app_meta(key,value) VALUES(?,?)",(PREFIX+day,shadow._dump(record)))
        return summary
    finally:
        strategy_lab._LOCK.release()
