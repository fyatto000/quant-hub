"""Frozen 120-date historical proxy only. Reads the existing P25 configuration. No live writes."""
import hashlib
import csv
from collections import Counter
import numpy as np
import pandas as pd

from . import minute_book as book, minute_validation as val, performance, replay_rules as ruleset
from .config import DATA_DIR
from .minute_feed import asset
from .trading_calendar import verified_session
from .shadow_execution import _board
from .validation_gate import compute_deflated_sharpe

ROOT = DATA_DIR / "p25-replay"
DATA = ROOT / "bars"

days=[str(d.date()) for d in pd.date_range("2025-12-01","2026-08-06") if verified_session(d.date())][-126:]
minutes=[f"{m//60:02}:{m%60:02}" for m in [*range(570,691),*range(781,901)]]
if len(days)!=126 or days[0]!="2026-01-28":
    raise ValueError("历史日历不匹配")
# 09:30 auction print, 09:31 first completed minute. No use of close-auction prints for fills.
idx=pd.DatetimeIndex([pd.Timestamp(day+" "+minute) for day in days for minute in minutes])
trading=np.array([0<i<120 or 121<=i<237 for i in range(241)])

def manifest(keys):
    path = ROOT / "coverage.csv"
    if not path.exists():
        return {}
    with path.open(encoding="utf-8-sig",newline="") as f:
        return {r["key"]:r["sha256"] for r in csv.DictReader(f)
                if r["key"] in keys and (DATA/(r["key"][-6:]+".parquet")).is_file()}


def load(key, expected):
    f=DATA/(key[-6:]+".parquet")
    if f.stat().st_size>16*1024**2 or hashlib.sha256(f.read_bytes()).hexdigest()!=expected:
        raise ValueError(key+" 分钟文件校验失败")
    d=pd.read_parquet(f)
    if (not d.symbol.eq(key[-6:]).all() or not d.exchange.eq("SH" if key.startswith("XSHG") else "SZ").all()
            or not d.timestamp.is_monotonic_increasing or not d.timestamp.is_unique):
        raise ValueError(key+" 标的或分时时序异常")
    d=d.set_index("timestamp").reindex(idx)
    price=d.close.to_numpy().reshape(126,241).round(3)
    vol=d.volume.to_numpy().reshape(126,241)
    amt=d.turnover.to_numpy().reshape(126,241)
    hi=d.high.to_numpy().reshape(126,241).round(3)
    lo=d.low.to_numpy().reshape(126,241).round(3)
    if (not all(np.isfinite(a).all() for a in (price,vol,amt,hi,lo)) or
            ((vol<0)|(amt<0)|(price<=0)|(price<lo)|(price>hi)).any()):
        raise ValueError(key+" 历史分钟缺失或异常")
    with np.errstate(invalid='ignore',divide='ignore'):
        fill=amt/vol
        vwap=np.cumsum(amt,axis=1)/np.cumsum(vol,axis=1)
        pct=(price/np.roll(price[:,-1],1)[:,None]-1)*100
    pct[0,:]=np.nan
    valid=np.isfinite(price)&np.isfinite(vwap)&(vol>0)&(amt>0)&(lo<=price)&(hi>=price)&(lo>0)
    execute=valid&(fill>=lo-.0011)&(fill<=hi+.0011)&trading
    prev=np.roll(price[:,-1],1)[:,None]
    # Conservative exclusion of sealed bars near common price bands.
    execute &= ((hi>lo)|(np.abs(pct)<9.4)) & (prev>0)
    use=valid&np.isfinite(pct)
    entry=use&(price>np.roll(price,1,axis=1))
    weak=(price<vwap)&(np.roll(price,1,axis=1)<np.roll(vwap,1,axis=1))&(price<np.roll(price,1,axis=1))
    weak[:,:4]=False
    weak[:,120:124]=False
    reclaim=(price>vwap)&(np.roll(price<=vwap,1,axis=1)|np.roll(price<=vwap,2,axis=1))
    # Audit unadjusted close-to-close price changes against local adjusted daily cache.
    daily=ROOT.parent/"ohlcv_cache"/(key.replace(":","_")+".csv")
    flags=np.ones(len(days),dtype=bool)
    mismatches=checked=0
    if daily.exists():
        q=pd.read_csv(daily,index_col="date")["close"].reindex(days).diff().to_numpy()
        ok=np.isfinite(q)&np.isfinite(price[:,-1])
        checked=int(ok.sum())
        flags=~ok|(np.abs(q-np.r_[np.nan,np.diff(price[:,-1])])>(.002 if asset(key)=="etf" else .02))
        mismatches=int(flags[1:].sum())
    audit=dict(key=key,sha256=hashlib.sha256(f.read_bytes()).hexdigest(),bars=int(np.isfinite(price).sum()),
               full=int(np.isfinite(price).all(axis=1).sum()),checked=checked,mismatches=mismatches,
               inactive=int((~valid.any(axis=1)).sum()))
    return dict(price=price,flags=flags,vol=vol,fill=fill,vwap=vwap,pct=pct,valid=use,entry=entry,weak=weak,
                reclaim=reclaim,execute=execute,audit=audit)

def signals(data,names,day,i,regime):
    values={k:float(data[k]["pct"][day,i]) for k in names if data[k]["valid"][day,i]}
    if len(values)<.8*len(names):return []
    mean=sum(values.values())/len(values)
    width=sum(x>0 for x in values.values())/len(values)
    scored=[]
    for k,pct in values.items():
        d=data[k]
        etf=asset(k)=="etf"
        if not d["entry"][day,i] or not (.2 if etf else 1)<=pct<(5 if etf else 9):continue
        if not d["valid"][day,i-3:i+1].all():continue
        ratio=d["price"][day,i]/d["vwap"][day,i]
        passed=bool(regime!="退潮" and width>=.60 and mean>0 and pct>mean
                and (regime!="震荡" or d["reclaim"][day,i]) and 1<ratio<=(1.01 if etf else 1.025))
        scored.append((-(pct-mean+width),k,passed))
    return sorted(scored)

def run_one(k,d,day,i,entry,regime,rules):
    etf=asset(k)=="etf"
    ref=d["price"][day,i]
    lot,step,_,maximum=_board(k)
    budget=rules["initial_cash"]*min(.05,rules["max_single_pct"]/100,
             rules["max_total_pct"]/600,rules["max_industry_pct"]/600)
    qty=int(min(maximum,d["vol"][day,i]*.05,budget/(ref*1.003)))//step*step
    row=dict(day=days[day],key=k,kind=asset(k),signal=minutes[i],entry=entry,regime=regime,status="未匹配")
    row["breakout"]=ruleset.breakout(entry,dict(volume=d["vol"][day,i],close=ref,
        high=d["price"][day,:i+1].max(),vwap=d["vwap"][day,i]),d["vol"][day,i-1])
    if qty<lot or not d["execute"][day,i+1] or d["vol"][day,i+1]*.05<qty:return row
    px=d["fill"][day,i+1]
    if (abs(px/ref-1)>.005 or abs(d["price"][day,i+1]/ref-1)>.005 or
        px>=d["price"][day-1,-1]*(1.05 if etf else 1.09)):return row
    buy=performance.roundtrip(px,qty,rules,etf)
    if buy["cash_required"]>budget or buy["roundtrip_bps"]>rules["max_roundtrip_bps"]:return row
    row.update(qty=qty,bought=minutes[i+1],px=round(float(px),5),cost=buy["cash_required"],status="未结算")
    p=dict(mark=px,peak=px,price=px,bought=days[day]+"T"+minutes[i+1])
    waiting,weak={},{}
    for age in range(6):
        a=day+age
        for b in range(i+2 if age==0 else 1,237):
            if not trading[b] or not d["valid"][a,b]:continue
            if age>0 and waiting and d["execute"][a,b] and d["vol"][a,b]*.05>=qty:
                bid=float(d["fill"][a,b])
                pnl=performance.sell_amounts(bid,qty,rules,etf)[-1]-buy["cash_required"]
                for arm,why in waiting.items():
                    row.update({arm:round(pnl,2),arm+"_stress":round(2*pnl-(bid-px)*qty,2),
                                arm+"_why":why,arm+"_sold":days[a]+" "+minutes[b],arm+"_px":round(bid,5)})
                waiting.clear()
                if all(key in row for key in ("base","exit","confirm")):
                    row["flagged"]=bool(d["flags"][day:a+1].any())
                    row["status"]="完成"
                    return row
            p["mark"]=d["price"][a,b]
            p["peak"]=max(p["peak"],p["mark"])
            bar=dict(end=minutes[b],close=p["mark"],vwap=d["vwap"][a,b],weak=d["weak"][a,b])
            hard,soft=book.trigger(p,dict(bar=bar),age,rules)
            confirm=ruleset.confirmed(weak,days[a]+"T"+minutes[b],age,hard,soft)
            for arm,why in (("base",hard),("exit",soft),("confirm",confirm)):
                if why and arm not in row and arm not in waiting:
                    waiting[arm]=why
                    row[arm+"_trigger"]=days[a]+" "+minutes[b]
    return row

def evaluate(spec, inputs, trials, check):
    data={}
    for k,digest in inputs.items():
        check()
        data[k]=load(k,digest)
    names={kind:[k for k in data if asset(k)==kind] for kind in book.KINDS}
    attempts=[]
    daily=[]
    for a in range(1,121):
        if a%10==1:
            check()
        seen={k:set() for k in book.KINDS}
        observations=Counter()
        for i in range(4,29):
            breadth=[data[k]["pct"][a,i] for k in names["stock"] if data[k]["valid"][a,i]]
            if len(breadth)<24:continue
            width=sum(x>0 for x in breadth)/len(breadth)
            regime="退潮" if width<.32 else "上行" if width>=.6 else "震荡"
            for kind in book.KINDS:
                if sum(data[k]["valid"][a,i] for k in names[kind])<max(5,len(names[kind])*.8):continue
                observations[kind]+=1
                for _,k,passed in signals(data,names[kind],a,i,regime):
                    if k in seen[kind] or len(seen[kind])>=book.SLOTS:continue
                    seen[kind].add(k)
                    attempts.append(run_one(k,data[k],a,i,passed,regime,spec["rules"]))
        for k in book.KINDS:
            daily.append(dict(day=days[a],end=days[a+5],kind=k,observations=observations[k],signals=len(seen[k])))
    reports={}
    for k in book.KINDS:
        dates=[d for d in daily if d["kind"]==k]
        sample=[t for t in attempts if t["kind"]==k]
        target=sum(asset(key)==k for key in spec["core"])
        reports[k]=screen(sample,dates,len(names[k]),target,spec["rules"]["initial_cash"],trials)
    return dict(start=days[1],last=days[-6],end=days[-1],pools=reports,
                bars=sum(x["audit"]["bars"] for x in data.values()),
                missing=[k for k in spec["core"] if k not in data])


def metrics(sample, dates, arm, capital):
    field=ruleset.exit_key(arm)
    series={d["day"]:0. for d in dates}
    selected=[t for t in sample if t["day"] in series and ruleset.accepted(arm,t)]
    done=[t for t in selected if t["status"]=="完成"]
    for t in done:
        series[t["day"]]+=t[field]/capital
    scale=100/6
    net=sum(series.values())*scale
    wealth=1+np.cumsum([0.]+list(series.values()))/6
    invested=sum(t["cost"] for t in done)
    return dict(net=net,per_cash=100*sum(t[field] for t in done)/invested if invested else None,
        stress=sum(t[field+"_stress"] for t in done)*scale/capital,
        dd=float((wealth/np.maximum.accumulate(wealth)-1).min()*100),
        clean=sum(t[field] for t in done if not t["flagged"])*scale/capital,
        ex_best=net-max([0.]+[t[field] for t in done])*scale/capital,
        active=len({t["day"] for t in done}),fills=len(done),attempts=len(selected),
        flagged=sum(t["flagged"] for t in done),
        locked=sum(t[field+"_trigger"][:10]==t["day"] for t in done)),list(series.values())


def screen(sample,dates,count,target,capital,trials):
    _,test,hold,_=val.split(dates)
    observed=sum(d["observations"]>0 for d in dates)
    pending=sum(t["status"]=="未结算" for t in sample)
    result=dict(count=count,target=target,days=observed,pending=pending,arms={})
    if not count or not observed:
        return result
    for arm in ruleset.ARMS:
        total,_=metrics(sample,dates,arm,capital)
        oos,rets=metrics(sample,test,arm,capital)
        last,_=metrics(sample,hold,arm,capital)
        dsr=compute_deflated_sharpe(rets[::6],6,trials)["dsr_prob"]
        reasons=[]
        if arm not in ("base","early"):
            baseline=result["arms"]["base"]
            if min(x[m] for x in (oos,last) for m in ("net","stress","clean","ex_best"))<=0:
                reasons.append("扣费、双倍成本或稳健性未通过")
            if oos["net"]<=baseline["oos"]["net"] or last["net"]<=baseline["hold"]["net"]:
                reasons.append("未持续跑赢动量")
            # A filter that merely holds more cash cannot win on avoided losses alone.
            if any(x["per_cash"] is None or baseline[stage]["per_cash"] is None
                   or x["per_cash"]<=baseline[stage]["per_cash"] for x,stage in ((oos,"oos"),(last,"hold"))):
                reasons.append("单位买入金额收益未持续改善")
            if min(oos["active"],last["active"])<12:
                reasons.append("分段有仓不足 12 日")
            if dsr<.5 or min(oos["dd"],last["dd"]) < -10:
                reasons.append("DSR 或回撤未通过")
            if count<target or observed<120 or pending:
                reasons.append("覆盖不全或有未结算样本")
        status="对照" if arm in ("base","early") else "淘汰" if reasons else "保留观察"
        result["arms"][arm]=dict(total=total,oos=oos,hold=last,dsr=dsr,reasons=reasons,status=status)
    return result
