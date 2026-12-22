"""P25 point-in-time market discovery and independent minute confirmations."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import re

import httpx

from . import board_service, intraday_market as market, market_data, research_session, short_scan
from .data_providers import provider_registry
from .trading_calendar import CST

COLUMNS = ["description","time[1]|1","open[1]|1","high[1]|1","low[1]|1","close[1]|1",
           "volume[1]|1","VWAP[1]|1","close[1]"]
PREFIX = {"XSHG":"sh","XSHE":"sz","BJSE":"bj"}


def ticker(key):
    venue, code = key.split(":")
    return PREFIX[venue]+code


def universe():
    # Freeze membership at the first observation; never replace with end-of-day constituents.
    groups = defaultdict(list)
    for board in board_service._catalog().get("boards",{}).values():
        if board["kind"] not in ("行业","研究行业","概念"):
            continue
        for item in board.get("members",[]):
            if item[:2] in short_scan.PREFIX:
                groups[short_scan.PREFIX[item[:2]]+item[2:]].append(board["name"])
    return {k:sorted(set(v)) for k,v in groups.items()}


def asset(key):
    return "etf" if key.startswith(("XSHG:5","XSHE:15","XSHE:16")) else "stock"


def discover(at):
    raw = market_data._post_tv_scanner({
        "filter":[{"left":"exchange","operation":"in_range","right":["SSE","SZSE","BSE"]}],
        "options":{"lang":"zh"}, "markets":["china"], "columns":COLUMNS,
        "symbols":{"query":{"types":["stock","dr","fund"]}}, "range":[0,10000],
    },timeout=9.)
    rows = {}
    for item in raw.get("data") or []:
        try:
            venue,code = item["s"].split(":")
            if not re.fullmatch(r"(?:60|68|00|30|92|43|83|87|88|51|52|56|58|15)\d{4}",code):
                continue
            key = short_scan.VENUES[venue]+":"+code
            name,stamp,o,h,l,c,v,w,prior = item["d"]
            dt = datetime.fromtimestamp(stamp,CST)
            if dt.date()!=at.date() or not 60 <= (at-dt).total_seconds() <= 22*60:
                continue
            if not all(market.positive(x) for x in (o,h,l,c,v,prior)) or not l<=min(o,c)<=max(o,c)<=h:
                continue
            rows[key] = [name,dt.strftime("%H:%M"),o,h,l,c,v,round(w,5) if market.positive(w) else None,
                         round(100*(c/prior-1),3)]
        except (ValueError,KeyError,IndexError,TypeError,OverflowError,OSError):
            continue
    return rows


def broad(at, groups, core):
    source = "等待可用数据源"
    rows = {}
    if provider_registry.available_ohlcv("yfinance"):
        try:
            rows = discover(at)
            source = "TradingView 分钟线 · 可能延时"
        except (KeyError,ValueError,TypeError,OSError,RuntimeError,httpx.HTTPError):
            pass
    if provider_registry.available_ohlcv("tencent"):
        # Supplement unsupported venues, or rotate a bounded domestic directory when overseas data is unavailable.
        wanted = sorted(k for k in groups if not rows or k.startswith("BJSE:"))
        if not rows:
            source = "腾讯目录轮询"
            offset = ((at.hour*60+at.minute)*560) % max(1,len(wanted))
            wanted = (wanted[offset:]+wanted[:offset])[:560]
        else:
            source += " + 腾讯补充"
        wanted += sorted(set(core)-rows.keys()-set(wanted))
        for start in range(0,len(wanted),70):
            if not research_session.present():
                break
            for key,q in market.quotes(wanted[start:start+70]).items():
                if market.fresh(q,datetime.now(CST)):
                    # Spot snapshots are labelled and cannot substitute for a closed minute.
                    rows[key] = [q["name"],q["quoted_at"][11:16],None,None,None,q["price"],q["volume"],None,q["pct"]]
    return rows,source


def rank(rows,groups):
    sectors = defaultdict(list)
    changes = []
    for k,r in rows.items():
        if not short_scan.acceptable(r[0]):
            continue
        if asset(k)=="stock":
            changes.append(r[8])
            for sector in groups.get(k,[]):
                sectors[sector].append(r[8])
        else:
            sectors["ETF"].append(r[8])
    stats = {s:(round(sum(xs)/len(xs),3),round(sum(x>0 for x in xs)/len(xs),3))
             for s,xs in sectors.items() if len(xs)>=5}
    fraction = sum(x>0 for x in changes)/max(1,len(changes))
    regime = ("待核" if len(changes)<100 else "退潮" if fraction<.32 else
              "上行" if fraction>=.60 else "震荡")
    picks = {"stock":[],"etf":[]}
    for k,r in rows.items():
        kind = asset(k)
        etf = kind=="etf"
        pct = r[8]
        peers = ["ETF"] if etf else groups.get(k,[])
        sector = max((s for s in peers if s in stats),key=lambda s:stats[s],default="")
        avg,width = stats.get(sector,(0.,0.))
        reason = ("风险名称" if not short_scan.acceptable(r[0]) else
                  "动量不足" if pct < (.2 if etf else 1) else
                  "过热" if pct >= (5 if etf else 9) else "")
        r.extend([reason,sector,avg,width])
        if not reason:
            score = min(pct,4)+width*2+min(2,avg)+int(bool(r[7] and r[5]>=r[7]))
            picks[kind].append((-score,k))
    return regime, {pool:[k for _,k in sorted(items)] for pool,items in picks.items()}


def closed_minutes(data, at):
    """Tencent minute labels and cumulative volume (lots), amount (yuan)."""
    if data.get("date") != at.strftime("%Y%m%d"):
        return None
    rows = []
    for line in data["data"]:
        parts = line.split()
        if len(parts)<4:
            continue
        hhmm = parts[0]
        if not ("0930"<=hhmm<"1130" or "1300"<=hhmm<"1457") or hhmm>=at.strftime("%H%M"):
            continue
        price,lots,amount = map(float,parts[1:4])
        if not all(market.positive(x) for x in (price,lots,amount)):
            continue
        rows.append((int(hhmm[:2])*60+int(hhmm[2:]),price,lots,amount/(100*lots)))
    last = at.hour*60+at.minute-1
    if len(rows)<4 or [r[0] for r in rows[-4:]]!=list(range(last-3,last+1)):
        return None
    a,b,c,d = rows[-4:]
    if not a[2]<=b[2]<=c[2]<d[2] or not .65<d[1]/d[3]<1.45:
        return None
    return dict(end=f"{last//60:02}:{last%60:02}",close=d[1],vwap=round(d[3],5),
                volume=int((d[2]-c[2])*100),high=max(x[1] for x in rows),
                reclaim=(b[1]<=b[3] or c[1]<=c[3]) and d[1]>d[3] and d[1]>c[1],
                weak=d[1]<d[3] and c[1]<c[3] and d[1]<c[1],lift=d[1]>c[1])


def confirmations(keys,at):
    def one(k):
        if not research_session.present():
            return k,None
        try:
            code = ticker(k)
            r = client.get("https://web.ifzq.gtimg.cn/appstock/app/minute/query",params={"code":code})
            r.raise_for_status()
            return k,closed_minutes(r.json()["data"][code]["data"],at)
        except (ValueError,TypeError,KeyError,IndexError,AttributeError,httpx.HTTPError,OSError):
            return k,None
    with httpx.Client(timeout=2.5,trust_env=False) as client, ThreadPoolExecutor(max_workers=4) as workers:
        return {k:v for k,v in workers.map(one,keys) if v}


def signal(k, row, bar, q, regime, at):
    etf = asset(k)=="etf"
    name = row[0]
    item = dict(name=name,kind=asset(k),sector=row[10],breadth=row[12],sector_pct=row[11],
                bar=bar,regime=regime,base=False,entry=False,score=0.)
    if row[9]:
        return dict(item,reason=row[9])
    if not bar or not market.fresh(q,at) or not market.positive(q.get("previous")):
        return dict(item,reason="分钟或实时盘口待核")
    pct = round((bar["close"]/q["previous"]-1)*100,3)
    item.update(pct=pct,score=round(pct-row[11]+row[12],3))
    if (not short_scan.acceptable(q["name"]) or not (.2 if etf else 1)<=pct<(5 if etf else 9)
            or not bar["lift"] or abs(q["price"]/bar["close"]-1)>.005):
        return dict(item,reason="动量或价格偏离")
    if regime=="待核":
        return dict(item,reason="市场广度待核")
    item["base"] = True
    if regime=="退潮":
        return dict(item,reason=regime+" · 暂停新信号")
    if not row[10] or row[12]<.6 or row[11]<=0 or pct<=row[11]:
        return dict(item,reason="板块广度或相对强度不足")
    if regime=="震荡" and not bar["reclaim"]:
        return dict(item,reason="等待回踩站回均价")
    if bar["close"] <= bar["vwap"] or bar["close"]/bar["vwap"] > (1.01 if etf else 1.025):
        return dict(item,reason="距均价过远")
    return dict(item,entry=True,reason="回踩确认" if bar["reclaim"] else "板块共振")
