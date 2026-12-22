"""Purged chronological comparisons. No candidate is routed to the order system."""
import math
import statistics

import numpy as np

from . import validation_gate, forward_versions, short_route
from .minute_book import ARMS


def split(rows):
    # The first 120 completed daily baskets are the minimum development set.
    # Reserve everything after its last exit for independent, non-overlapping rounds.
    if len(rows)<120:
        return [],[],[],[]
    train, test, hold = rows[:36], rows[36:96], rows[96:120]
    train = [x for x in train if x["end"]<test[0]["day"]]
    test = [x for x in test if x["end"]<hold[0]["day"]]
    frontier = max(x["end"] for x in rows[:120])
    rounds = []
    for r in rows[120:]:
        if r["day"]>frontier:
            rounds.append(r)
            frontier = r["end"]
    return train,test,hold,rounds


def paired_p(gaps):
    # Flip whole matched baskets, never individual names within a day.
    if len(gaps)<8 or sum(gaps)<=0:
        return 1.
    sample = np.asarray(gaps)
    simulations = np.random.default_rng(25).choice([-1.,1.],(4095,len(gaps)))
    return (1+int(((simulations*sample).sum(axis=1)>=sample.sum()).sum()))/4096


def stats(rows,arm):
    # Six staggered cohorts each have a sixth of the comparison index.
    def total(a,field):
        return sum(r[a][field] for r in rows)
    nav = [1.]
    regimes = {}
    for r in rows:
        ret = r[arm]["net"]/6
        nav.append(nav[-1]+ret)
        regimes.setdefault(r["regime"],[]).append(ret)
    n = total(arm,"n")
    attempts, fills = total(arm,"attempts"),total(arm,"fills")
    scores = [x[arm]["ic"] for x in rows if x[arm]["ic"] is not None]
    net = 100*(nav[-1]-1)
    return dict(net=net,stress=100*total(arm,"stress")/6,
                relative=net-100*total("base","net")/6,
                p24=net-100*sum(x["benchmark"] for x in rows)/6,
                ex_best=net-100*max([0.]+[x[arm]["best"] for x in rows])/6,
                dd=100*forward_versions.drawdown(nav),n=n,attempts=attempts,filled=fills,
                fill_pct=round(fills*100/attempts,1) if attempts else None,
                turnover=100*total(arm,"turnover")/6,locked=total(arm,"locked"),
                win=total(arm,"win")/max(total(arm,"wins"),1),
                loss=total(arm,"loss")/max(total(arm,"losses"),1),
                paired=total(arm,"paired"),ic=statistics.mean(scores) if scores else 0.,ic_days=len(scores),
                icir=statistics.mean(scores)/max(statistics.stdev(scores),1e-9) if len(scores)>1 else 0.,
                regimes={k:sum(v)*100 for k,v in regimes.items() if len(v)>=2 and k!="待核"})


def grade(rows, arm, trials, unresolved=False):
    train,test,hold,forward = split(rows)
    result = dict(metrics=stats(rows,arm),rounds=len(forward),grade="—",ready=False,reasons=[])
    if arm=="base":
        result["reasons"].append("同池动量对照")
        return result
    reasons = result["reasons"]
    if unresolved:
        reasons.append("缺失可卖盘口或交易日样本")
    if not hold:
        reasons.append(f"已结算 {len(rows)}/120 个交易日")
        return result
    ins,oos,last = [stats(x,arm) for x in (train,test,hold)]
    # Separate rolling out-of-sample diagnostics. The latest tail cannot select a new version.
    tail = rows[-120:]
    rolling = [stats([x for x in tail[i:i+30] if x["end"]<=tail[i+29]["day"]],arm)
               for i in range(0,120,30)]
    independent = []
    for r in test:
        if not independent or r["day"]>independent[-1]["end"]:
            independent.append(r)
    # All date offsets must face the same test. Use six-day blocks for paired permutations.
    gaps = [x[arm]["net"]-x["base"]["net"] for x in test]
    blocks = [sum(gaps[i:i+6]) for i in range(0,len(gaps),6)]
    p = paired_p(blocks)
    dsr = validation_gate.compute_deflated_sharpe([x[arm]["net"] for x in independent],6,trials)["dsr_prob"]
    gate = validation_gate.evaluate_validation_gate(is_rank_ic=ins["ic"],oos_rank_ic=oos["ic"],
        oos_icir=oos["icir"],oos_excess_ann_return_pct=oos["relative"]*252/max(1,len(test)),
        holdout_rank_ic=last["ic"],holdout_icir=last["icir"],
        holdout_excess_ann_return_pct=last["relative"]*252/len(hold),
        perm_p_value=p,dsr_prob=dsr,n_trials=trials)
    starts = sum(sum(gaps[i::6])>0 for i in range(6))
    reasons.extend(gate["reasons"])
    if min(ins["ic_days"],oos["ic_days"],last["ic_days"])<12:
        reasons.append("分段有效截面不足 12 日")
    if arm=="agent" and min(oos["paired"],last["paired"])<12:
        reasons.append("同时间 AI 对照不足")
    if min(oos["p24"],last["p24"])<=0:
        reasons.append("未跑赢 P24 原执行基准")
    if min(oos["net"],last["net"],oos["stress"],last["stress"],oos["ex_best"],last["ex_best"])<=0:
        reasons.append("扣费、双倍成本或剔除最佳交易未通过")
    if starts<3 or sum(x["relative"]>0 and x["net"]>0 for x in rolling)<3:
        reasons.append("多起点或滚动窗口未通过")
    lane = dict(selected="reference",rounds=[],changes=[],last_change=0,window60=0.,window120=0.)
    nav = 1.
    for x in forward:
        nav *= 1+x[arm]["net"]
        forward_versions.mark(lane,x["end"],nav)
        lane["rounds"].append(dict(invested=x[arm]["n"]>0,candidate=x[arm]["net"],
                                 stress=x[arm]["stress"],reference=x["base"]["net"]))
        forward_versions.decide(lane,x["end"])
    if stats(rows[-60:],arm)["dd"] < -8 or stats(tail,arm)["dd"] < -10:
        reasons.append("近 60 / 120 日滚动回撤超限")
    result.update(invested=sum(r["invested"] for r in lane["rounds"][-12:]),
                  wins=sum(r["candidate"]>r["reference"] for r in lane["rounds"][-12:]))
    if len(forward)<12:
        reasons.append("等待 12 期独立前瞻")
    if forward and (math.prod(1+x[arm]["net"] for x in forward[-12:]) <=
                    math.prod(1+x["benchmark"] for x in forward[-12:])):
        reasons.append("独立前瞻未超越 P24 对照")
    rating = dict(gate,dsr_ok=gate["dsr_passed"],dsr=dsr,p=p,hold=last["relative"],
                  periods=len(hold),starts={"positive":starts})
    info = dict(oos=oos,hold=last,rating=rating,reasons=reasons)
    ready = short_route.eligible(info,lane)
    if not ready and not reasons:
        reasons.append("独立胜期、有仓期、市场状态或回撤复核未通过")
    result.update(grade=gate["grade"],ready=ready,p=p,dsr=dsr,hold=last,oos=oos,starts=starts,
                  rolling=[x["net"] for x in rolling])
    return result
