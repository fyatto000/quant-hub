"""P29 offline 5 x 100 day proxy, never imported by the live order path."""
from datetime import datetime
import hashlib
import json

import numpy as np
import pandas as pd

from . import pilot_book as book, pilot_data, pilot_lab, pilot_research
from .replay_history import minutes, trading
from .trading_calendar import verified_session, CST

DAYS = [str(d.date()) for d in pd.date_range(pilot_data.START,"2026-08-06") if verified_session(d.date())]
INDEX = pd.DatetimeIndex([d+" "+m for d in DAYS for m in minutes])


def load(key):
    path = pilot_data.BARS/(key[-6:]+".parquet")
    frame = pd.read_parquet(path)
    if (not frame.symbol.eq(key[-6:]).all() or not frame.exchange.eq("SH" if key.startswith("XSHG") else "SZ").all()
            or not frame.timestamp.is_monotonic_increasing or not frame.timestamp.is_unique):
        raise ValueError("证券或分钟时序异常 "+key)
    rows = frame.set_index("timestamp").reindex(INDEX)
    def matrix(name):
        return rows[name].to_numpy(dtype=float).reshape(-1,241)
    close,vol,amount = map(matrix,("close","volume","turnover"))
    high,low = matrix("high"),matrix("low")
    prior = np.roll(close[:,-1],1)
    prior[0] = np.nan
    with np.errstate(divide="ignore",invalid="ignore"):
        pct = close/prior[:,None]-1
        vwap = amount.cumsum(1)/vol.cumsum(1)
        px = amount/vol
        gaps = close[:,1]/prior-1
        tr = (np.maximum(high.max(1),prior)-np.minimum(low.min(1),prior))/prior
        atr = pd.Series(tr).shift().rolling(14).mean().to_numpy()
    ok = ((low>0)&(low<=close)&(close<=high)&(vol>0)&(amount>0)&np.isfinite(vwap)
          &np.isfinite(pct)&(px>=low-.0011)&(px<=high+.0011)&trading)
    prev = np.roll(close,1,1)
    below = close<=vwap
    weak = below & np.roll(below,1,1) & (close<prev)
    regain = ~below & (np.roll(below,1,1)|np.roll(below,2,1))
    etf = book.asset(key)=="etf"
    entry = (ok & (close>prev) & (pct>=(.002 if etf else .01)) & (pct<(.05 if etf else .09))
             & ~below & (close<=vwap*(1.01 if etf else 1.025)))
    if not etf:
        gap_ok = pd.Series(gaps).shift().rolling(20).min().to_numpy()>=-.05
        entry &= (regain & (gap_ok & (np.abs(gaps)<=.04) & (atr>0))[:,None])
    entry[:,:4] = False
    entry[:,120:125] = False
    # Diagnostic only, completed 5/15/daily MACD and same-minute volumes.
    aligned = np.logical_and.reduce([pilot_research.trend(close,n) for n in (5,15,240)])
    typical = pd.DataFrame(vol).where(vol>0).shift().rolling(20,min_periods=5).median().to_numpy()
    ratio = vol/typical
    volume = ratio>=1.2
    return dict(px=px,vol=vol,prior=prior,atr=atr,weak=weak,ok=ok,entry=entry,aligned=aligned,
                volume=volume,ratio=ratio,close=close,vwap=vwap,pct=pct,
                audit=dict(full=int(np.isfinite(close).all(1).sum()),sha256=hashlib.sha256(path.read_bytes()).hexdigest()))


def signals(data,keys):
    # Historical classifications for every industry aren't available. Use
    # contemporaneous fixed basket breadth as a labelled proxy, never a pass.
    ok = np.array([data[k]["ok"] for k in keys])
    pct = np.array([data[k]["pct"] for k in keys])
    valid = ok.sum(0)
    mean = np.where(ok,pct,0).sum(0)/np.maximum(1,valid)
    clear = (valid>=max(5,.8*len(keys))) & (((pct>0)&ok).sum(0)>=.6*valid) & (mean>0)
    for k in keys:
        d = data[k]
        d["entry"] &= clear & (d["pct"]>mean)
        d["score"] = d["pct"]-mean


def proxy(k,d,j,i,stamp,spread=True):
    if not d["ok"][j,i]:
        return
    cap = int(.05*d["vol"][j,i])
    band = book.shadow_execution._board(k)[2]
    prev = float(d["prior"][j])
    px = float(d["px"][j,i])
    half = (.0005 if book.asset(k)=="etf" else .005) if spread else 0.
    return dict(price=float(d["close"][j,i]),previous=prev,volume=cap,quoted_at=stamp,name=k[-6:],
                ask=px+half,bid=px-half,bid_qty=cap,ask_qty=cap,limit_down=prev*(1-band),limit_up=prev*(1+band))


def period(data,proof,rules,start,mode,*,extended=False,length=100,audit=None):
    # Each period starts flat. Do not revive a paused account within it.
    b = book.new(datetime.fromisoformat(DAYS[start]),rules)
    b.update(enabled=True,proof=proof)
    if extended:
        b.update(generation=30,profiles={kind:dict(policy="base") for kind in ("stock","etf")})
    orders,dd,extra = [],0.,0.
    for j in range(start,start+length):
        book.roll(b,DAYS[j])
        if extended:
            b["proof"] = dict(proof,day=DAYS[j-1])
        for i in range(1,237):
            if not trading[i]:
                continue
            window = (4<=i<119 or 125<=i<235) if extended else 4<=i<29
            check = (window and j<start+length-6 and not b["pause"] and not b["daily_pause"])
            held = set(b["positions"])|set(b["pending"])
            if not check and not held:
                continue
            at = datetime.fromisoformat(DAYS[j]+"T"+minutes[i]).replace(tzinfo=CST)
            quotes,bars = {},{}
            for k in held:
                d = data[k]
                q = proxy(k,d,j,i,at.isoformat(),mode!="zero_spread")
                if q:
                    quotes[k] = q
                    bars[k] = dict(end=minutes[i],weak=d["weak"][j,i],close=q["price"],vwap=d["vwap"][j,i])
            prev = b["trades"]
            book.advance(b,at,quotes,bars,"offline",6,True)
            if audit is not None and b["pause"]:
                audit.setdefault("paused",DAYS[j])
                audit.setdefault("pause_day",j-start+1)
            dd = min(dd,100*(b["nav"]/b["peak"]-1))
            for o in b["orders"]:
                if o["number"]>prev:
                    orders.append(o)
                    extra += o["fee"]+o["tax"]+o["gross"]*rules["slippage_bps"]/10000
            if not check or b["pause"] or b["stale"] or len(b["positions"])>=book.SLOTS:
                continue
            picks,items = [],{}
            for k,d in data.items():
                kind = book.asset(k)
                if (not d["entry"][j,i] or (kind=="stock" and i<5) or k in b["touched"] or k in b["positions"]
                        or (mode in ("etf","stock") and kind!=mode)):
                    continue
                if mode=="aligned" and not d["aligned"][j,i]:
                    continue
                if (extended or mode=="volume") and not d["volume"][j,i]:
                    continue
                q = proxy(k,d,j,i,at.isoformat(),mode!="zero_spread")
                quotes[k] = q
                arm = ("volume" if d["volume"][j,i] else "early") if kind=="etf" else "reclaim"
                ratio = d["ratio"][j,i]
                # A finite median requires at least five positive prior observations.
                flags = dict(ratio=float(ratio) if (extended or mode=="volume") and np.isfinite(ratio) else None,
                             days=5 if np.isfinite(ratio) else 0,
                             volume=bool(d["volume"][j,i]))
                items[k] = dict(participation=flags,name=k[-6:],sector="ETF" if kind=="etf" else k,atr=None if kind=="etf" else float(d["atr"][j]),
                                pct=100*d["score"][j,i],bar=dict(volume=d["vol"][j,i],vwap=d["vwap"][j,i]))
                picks.append((-d["score"][j,i],k,arm))
            pilot_lab.queue(b,dict(limit=6,revision="offline",pool_id="mixed_all"),at,sorted(picks),items,quotes)
    sells = [o for o in orders if o["side"]=="sell"]
    if audit is not None:
        for label in ("symbol","window","reason"):
            audit[label] = {v:round(sum(o["pnl"] for o in sells if o[label]==v),2)
                            for v in sorted({o[label] for o in sells})}
    return dict(start=DAYS[start],end=DAYS[start+length-1],orders=len(orders),sales=len(sells),
                realized=b.get("realized",{}),open=len(b["positions"]),net=round(b["nav"]-b["initial"],2),dd=round(dd,3),
                double_cost=round(b["nav"]-b["initial"]-extra,2),pause=b["pause"],
                worst_sale=min((o["pnl"] for o in sells),default=None))


def run(*,extended=False):
    spec = pilot_data.protocol()
    data = {k:load(k) for k in spec["core"] if (pilot_data.BARS/(k[-6:]+".parquet")).exists()}
    proof = dict(stocks=[k for k in data if book.asset(k)=="stock"],core=[k for k in data if book.asset(k)=="etf"],
                 seal="offline",arms=["early","volume"],stock_arms=["reclaim"])
    for keys in (proof["stocks"],proof["core"]):
        signals(data,keys)
    report = dict(research_only=True,days=500,start=DAYS[-500],end=DAYS[-1],inputs={k:d["audit"] for k,d in data.items()},
                  missing=sorted(set(spec["core"])-data.keys()),rules=spec["rules"],results={})
    modes = ("etf","stock","mixed") if extended else ("etf","stock","mixed","aligned","volume","zero_spread")
    for mode in modes:
        tests = [period(data,proof,spec["rules"],len(DAYS)-500+100*i,mode,extended=extended) for i in range(5)]
        summary = {k:round(sum(x[k] for x in tests),2) for k in ("net","double_cost","sales","open")}
        summary.update({kind:round(sum(x["realized"].get(kind,0.) for x in tests),2) for kind in ("stock","etf")})
        summary.update(worst_dd=min(x["dd"] for x in tests),pauses=sum(bool(x["pause"]) for x in tests))
        report["results"][mode] = dict(summary=summary,periods=tests)
        print(mode,summary,flush=True)
    target = pilot_data.ROOT.parent/"p30"/"rolling.json" if extended else pilot_data.ROOT/"rolling.json"
    target.parent.mkdir(parents=True,exist_ok=True)
    target.with_suffix(".tmp").write_text(json.dumps(report,ensure_ascii=False,indent=2,allow_nan=False),encoding="utf8")
    target.with_suffix(".tmp").replace(target)


if __name__=="__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--p30",action="store_true",help="Isolated full-session comparison")
    run(extended=parser.parse_args().p30)
