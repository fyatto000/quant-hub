"""Pre-registered P23 signals. No grade or holdout summary enters the router."""

import numpy as np
import pandas as pd

from . import profit_signals as ps
from .validation_gate import compute_fast_rank_ic


def rank(x):
    return x.replace([np.inf, -np.inf], np.nan).rank(axis=1, pct=True)


def hypotheses(panel, etf, groups, quality):
    c = panel["close"]
    d = c.pct_change(fill_method=None)
    fast, mid, slow = [c.pct_change(i, fill_method=None) for i in (5, 20, 60)]
    vol = d.rolling(20).std()
    safe = rank(-vol)
    steady = rank(-d.clip(upper=0).rolling(20).std())
    trend = .45*rank(slow) + .35*rank(mid) + .2*rank(mid/d.abs().rolling(20).sum())
    if etf:
        # Fixed product roles, not today's constituents projected back in time.
        broad = {"510300", "510500", "159915", "588000", "512100", "510050"}
        external = {"518880", "513180", "513100", "513050"}
        def tilt(roles):
            return pd.Series({s:float(s.split(":")[-1] in roles) for s in c})
        return {"行业轮动": .7*trend+.2*rank(fast)+.1*(1-tilt(broad|external)),
                "多周期动量": trend, "宽基趋势": .75*trend+.25*tilt(broad),
                "防御": .65*steady+.35*rank(slow),
                "跨市场": .55*trend+.25*safe+.2*tilt(external),
                "逆波动": .7*safe+.3*rank(mid/vol)}
    volume = volumes(panel)
    pressure = (volume/volume.rolling(20).mean()).clip(upper=4)
    flow = rank((d*pressure).rolling(10).sum())
    peers = mid.copy()*np.nan
    for dt, mapping in groups.items():
        g = mid.loc[dt].groupby(pd.Series(mapping))
        peers.loc[dt] = (mid.loc[dt]-g.transform("median")).where(g.transform("count")>=3)
    pit = pd.DataFrame.from_dict(quality, orient="index").reindex_like(c)
    return {"趋势突破": .6*trend+.4*rank(c/c.shift().rolling(40).max()),
            "趋势回踩": .6*rank(slow)+.4*rank(-fast),
            "行业龙头": .65*rank(peers)+.35*flow, "量价": .65*flow+.35*rank(mid),
            "低波稳健": .6*safe+.4*trend, "超跌反转": .7*rank(-fast/vol)+.3*steady,
            "财务质量": .7*rank(pit)+.3*safe, "避险": .7*steady+.3*rank(-d.abs().rolling(10).max())}


def volumes(panel):
    return pd.DataFrame({s:f.set_index("date").volume for s,f in panel["frames"].items()}).reindex_like(panel["close"])


def route(panel, experts, regimes):
    # Each cohort uses disjoint five-session labels. Today's last matured
    # observation was scored six sessions ago and sold at today's open.
    net = panel["net_fwd"].mask(panel["unbuyable"], 0.)
    excess, absolute, ic = {}, {}, {}
    for name, score in experts.items():
        valid = score.count(axis=1) >= 5
        top = score.rank(axis=1, ascending=False, method="first") <= 4
        absolute[name] = net.where(top).sum(axis=1, min_count=4).where(valid)/4
        excess[name] = absolute[name]-panel["gross_fwd"].mean(axis=1)
        ic[name] = compute_fast_rank_ic(score, net)
    dates = net.index
    active = np.zeros((len(dates),len(experts)))
    edge = np.zeros(len(dates))
    arrays = [pd.DataFrame(x).reindex(dates).to_numpy(float) for x in (excess, absolute, ic)]
    states = regimes.to_numpy()
    for t in range(61,len(dates)):
        ids = np.arange(t-6,max(-1,t-126),-5)
        x, r, rho = (a[ids] for a in arrays)
        ok = np.isfinite(x+r+rho)
        counts = ok.sum(axis=0)
        w = ok * np.where(states[ids,None]==states[t], 1.5, 1.)
        w /= np.maximum(1.,w.sum(axis=0))
        def avg(v):
            return (np.nan_to_num(v)*w).sum(axis=0)
        alpha, gain, skill = avg(x), avg(r), avg(rho)
        nav = np.cumprod(1+np.where(ok,r,0.)[::-1],axis=0)
        dd = (1-nav/np.maximum(1.,np.maximum.accumulate(nav,axis=0))).max(axis=0)
        risk = np.sqrt(avg((x-alpha)**2))+.005
        centered = np.where(ok,x-alpha,0.)
        norm = centered/np.maximum(1e-9,np.linalg.norm(centered,axis=0))
        awake = (counts>=12)&(alpha>0)&(gain>0)&(skill>0)&(dd<.10)
        redundancy = np.maximum(0,norm.T@norm-.7)@awake
        strength = awake*np.maximum(0,alpha)/risk * (1-dd*10) * (avg(x>0)+.1)/(1+redundancy)
        if strength.sum()>0:
            active[t] = strength/strength.sum()
            edge[t] = active[t]@alpha
    weight = pd.DataFrame(active,index=dates,columns=list(experts))
    combined = sum(rank(v).fillna(.5).mul(weight[k],axis=0) for k,v in experts.items())
    combined.loc[weight.sum(axis=1)==0] = np.nan
    return combined, weight, edge


def grade(frame, panel, trials):
    result, _ = ps.bt._evaluate_score_three_vaults(frame,panel,5,4,n_trials=trials)
    gate = result["validation_gate"]
    return dict(grade=gate["grade"], passed=gate["passed"], dsr_ok=gate["dsr_passed"],
                reasons=gate["reasons"], ic=result["oos_rank_ic"], icir=result["oos_icir"],
                excess=result["oos_excess_ann_return_pct"], hold=result["holdout_excess_ann_return_pct"],
                dsr=result["dsr_prob"], p=result["perm_p_value"], periods=result["holdout_periods"],
                starts=ps.start_checks(panel,frame))


def models(panel, experts, prism, regimes, etf):
    score, weights, edge = route(panel,experts,regimes)
    frames = {"PRISM":prism,"A":score}
    if etf:
        frames["B"] = .5*score+.5*score.rolling(5,min_periods=3).mean()
    downside = panel["close"].pct_change(fill_method=None).clip(upper=0).rolling(20).std()
    frames["C"] = .65*score+.35*rank(-downside)
    return frames, weights, edge
