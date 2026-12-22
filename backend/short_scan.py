"""P24 discovery. Broad quotes are observations only, never execution quotes."""
from collections import defaultdict
from datetime import datetime
import csv
import math
import re

import httpx

from . import board_service, market_data, quant_universe, research_session
from .data_providers import provider_registry
from .trading_calendar import CST

COLUMNS = ["description","close","change","open","volume","Value.Traded","time|1",
           "MACD.macd","MACD.signal","relative_volume_10d_calc","high","low","industry"]
VENUES = {"SSE":"XSHG","SZSE":"XSHE","BSE":"BJSE"}
PREFIX = {"sh":"XSHG:", "sz":"XSHE:", "bj":"BJSE:"}


def acceptable(name):
    return bool(name and "ST" not in name.upper() and "退" not in name and not name.startswith(("N","C")))


def overseas():
    response = market_data._post_tv_scanner({
        "filter":[{"left":"exchange","operation":"in_range","right":list(VENUES)}],
        "markets":["china"], "options":{"lang":"zh"}, "columns":COLUMNS,
        "symbols":{"query":{"types":["stock","dr"]}}, "range":[0,7000],
    }, timeout=7.)
    quotes = {}
    for item in response.get("data") or []:
        try:
            venue, code = item["s"].split(":")
            if not re.fullmatch(r"(?:60|68|00|30|92|43|83|87|88)\d{4}",code):
                continue
            name,px,pct,opening,volume,amount,ts,dif,dea,rv,hi,lo,industry = item["d"]
            key = VENUES[venue]+":"+code
            quotes[key] = dict(name=name, price=px, pct=pct, opening=opening, volume=volume,
                amount=amount/10000, quoted_at=datetime.fromtimestamp(ts,CST).isoformat(),
                dif=dif, dea=dea, rv=rv, high=hi, low=lo, industry=industry)
        except (TypeError, KeyError, ValueError, OverflowError, OSError):
            continue
    return quotes, int(response.get("totalCount") or len(quotes))


def groups():
    result = defaultdict(list)
    for board in board_service._catalog().get("boards",{}).values():
        if board["kind"] not in ("行业","研究行业","概念"):
            continue
        for ticker in board.get("members",[]):
            if ticker[:2] in PREFIX:
                result[PREFIX[ticker[:2]]+ticker[2:]].append(board["name"])
    return result


def domestic(keys, at):
    # Rotate through the TDX directory without keeping a large quote cache.
    names = sorted(keys)
    start = ((at.hour*60+at.minute)//3*700) % max(1,len(names))
    wanted = (names[start:]+names[:start])[:700]
    out = {}
    with httpx.Client(trust_env=False,timeout=2.5,headers={"User-Agent":"Mozilla/5.0"}) as client:
        for i in range(0,len(wanted),70):
            if not research_session.present() or not provider_registry.available_ohlcv("tencent"):
                break
            codes = {k.lower().replace("xshg:","sh").replace("xshe:","sz").replace("bjse:","bj"):k
                     for k in wanted[i:i+70]}
            batch = board_service._batch(client,list(codes))
            if not batch:
                break
            out.update({codes[k]:q for k,q in batch.items() if k in codes})
    return out


def cached_macd(key,q,day):
    # Compute only for shortlisted domestic quotes with a contiguous prior close.
    from .config import OHLCV_CACHE_DIR
    from .trading_calendar import matches_target
    path = OHLCV_CACHE_DIR/(key.replace(":","_")+".csv")
    try:
        with path.open(encoding="utf-8-sig") as stream:
            rows = [r for r in csv.DictReader(stream) if r["date"]<day][-100:]
        if len(rows)<35 or not matches_target(rows[-1]["date"],1,day):
            return
        closes = [float(r["close"]) for r in rows]
        if abs(closes[-1]/q["previous"]-1)>.005 or not all(number(x) and x>0 for x in closes):
            return
        fast = slow = closes[0]
        signal = 0.
        for x in closes+[q["price"]]:
            fast += 2*(x-fast)/13
            slow += 2*(x-slow)/27
            signal += .2*(fast-slow-signal)
        q.update(dif=fast-slow,dea=signal)
    except (OSError,KeyError,ValueError,TypeError,ArithmeticError):
        return


def number(x):
    return type(x) in (float,int) and math.isfinite(x)


def screen(quotes, memberships, core, at):
    accepted, sectors = {}, defaultdict(list)
    for key,q in quotes.items():
        try:
            stamp = datetime.fromisoformat(q["quoted_at"])
            age = (at-stamp).total_seconds()
            local = stamp.astimezone(CST)
            post_close = at.hour>=15 and local.strftime("%H:%M")>="14:57" and age>=0
            if (local.date()!=at.date() or not (0<=age<=1200 or post_close) or
                    not isinstance(q["name"],str) or not acceptable(q["name"]) or
                    not all(number(q[k]) and q[k]>0 for k in ("opening","price","volume","amount"))
                    or not number(q["pct"]) or abs(q["pct"])>31):
                continue
            accepted[key] = (q,age)
            for g in memberships.get(key) or [q.get("industry")]:
                if g:
                    sectors[g].append(q["pct"])
        except (TypeError,KeyError,ValueError):
            continue
    strength = {g:sum(xs)/len(xs) for g,xs in sectors.items()
                if len(xs)>=5 and sum(x>0 for x in xs)>=len(xs)*.6}
    candidates = []
    for key,(q,age) in accepted.items():
        pct = q["pct"]
        if pct<2 or q["amount"]<2000:
            continue
        gs = memberships.get(key) or [q.get("industry")]
        industry = max((g for g in gs if g in strength),key=strength.get,default="")
        sector = strength.get(industry,0)
        if "dif" not in q:
            cached_macd(key,q,str(at.date()))
        macd = None
        if number(q.get("dif")) and number(q.get("dea")):
            macd = q["dif"]>q["dea"]
        rv = q.get("rv")
        flow = number(rv) and rv>=1.4
        high = q.get("high")
        strong = q["price"]>q["opening"] and number(high) and q["price"]>=.98*high
        tags = [s for s,ok in (("MACD 多头",macd),("放量",flow),("日内强势",strong),
                ("板块领涨",sector>1 and pct>=sector+2),("涨幅≥6%",pct>=6)) if ok]
        limit = key.split(":")[1][:2] in ("68","30")
        threshold = 29 if key.startswith("BJSE:") else 19 if limit else 9
        reasons = []
        if key not in core:
            reasons.append("扩展观察池")
        if age>90:
            reasons.append("延时报价")
        if pct>=threshold:
            reasons.append("接近涨停，成交待核")
        if macd is None:
            reasons.append("MACD 待核")
        if not tags:
            continue
        score = min(pct,8)+2*bool(macd)+2*flow+strong+min(3,max(0,sector))
        candidates.append(dict(symbol=key,name=q["name"],price=q["price"],pct=round(pct,2),
            tags=tags,sector=industry,score=round(score,3),stamp=q["quoted_at"][11:16],
            reason=" · ".join(reasons or ["等待独立验证及组合风控"])))
    candidates.sort(key=lambda r:("接近涨停" in r["reason"],-r["score"],r["symbol"]))
    return dict(covered=len(accepted), hot=sum(q["pct"]>=6 for q,_ in accepted.values()),
                count=len(candidates), cards=candidates[:12],
                leaders=[dict(name=g,pct=round(strength[g],2),size=len(sectors[g]))
                         for g in sorted(strength,key=strength.get,reverse=True)[:4] if strength[g]>0])


def scan(at,positions):
    research_session.check_memory("short_research", intraday=True)
    membership = groups()
    quotes, total, source = {}, len(membership), "无可用数据源"
    if provider_registry.available_ohlcv("yfinance"):
        try:
            quotes,total = overseas()
            source = "TradingView · 可能延时"
        except (ValueError,TypeError,httpx.HTTPError,RuntimeError,OSError):
            pass
    core = {market_data.parse_symbol(s).canonical_key for s in quant_universe.get_pool_symbols("ashare_core")}
    data = screen(quotes,membership,core,datetime.now(CST))
    if not data["covered"] and provider_registry.available_ohlcv("tencent"):
        quotes = domestic(membership,at)
        total, source = len(membership), "腾讯 · 分批轮询"
        data = screen(quotes,membership,core,datetime.now(CST))
    if provider_registry.available_ohlcv("tencent"):
        from .intraday_market import quotes as live_quotes
        verify_cards(data,lambda:datetime.now(CST),live_quotes)
        missing = [p["canonical_key"] for p in positions if p["canonical_key"] not in quotes]
        if missing:
            for sym,q in live_quotes(missing).items():
                cached_macd(sym,q,str(at.date()))
                quotes[sym] = q
    data["exits"] = exit_alerts(positions,quotes,datetime.now(CST))
    data.update(total=total,source=source,stamp=at.isoformat(timespec="seconds"))
    return dict(summary=f"短线观察 {data['covered']}/{total} · 涨幅≥6% {data['hot']} · 候选 {data['count']}",
                watch=data, orders=[], alerts=0)

def verify_cards(data, at, fetch):
    """Delayed signals must not be displayed as current prices."""
    if not data["cards"]:
        return
    from .intraday_market import fresh
    try:
        live = fetch([x["symbol"] for x in data["cards"]])
    except (ValueError,RuntimeError,OSError,httpx.HTTPError):
        return
    for item in data["cards"]:
        q = live.get(item["symbol"])
        if not fresh(q,at()) or not number(q.get("pct")):
            continue
        item["verified"] = dict(pct=q["pct"],price=q["price"],stamp=q["quoted_at"][11:19])
        if not q.get("ask") or not q.get("ask_qty"):
            item["reason"] = "暂无卖盘 · "+item["reason"]
        elif q["pct"]<2:
            item["reason"] = "冲高回落 · "+item["reason"]


def exit_alerts(positions, quotes, at):
    from .trading_calendar import held_sessions
    out = []
    for p in positions:
        key = p["canonical_key"]
        q = quotes.get(key)
        if not q or not number(q.get("price")) or q["price"]<=0 or not p["avg_cost"]:
            continue
        try:
            if not 0 <= (at-datetime.fromisoformat(q["quoted_at"])).total_seconds() <= 1200:
                continue
        except (KeyError,ValueError,TypeError):
            continue
        price = q["price"]
        pnl = 100*(price/p["avg_cost"]-1)
        age = held_sessions(p["last_buy_date"],str(at.date()))
        tags = []
        if number(q.get("dif")) and number(q.get("dea")) and q["dif"]<q["dea"]:
            tags.append("MACD 转弱")
        if number(q.get("opening")) and price<q["opening"] and q.get("pct",0)<-1:
            tags.append("日内趋势破坏")
        if age>=4 and pnl<=0:
            tags.append("资金效率偏低")
        if p.get("peak_price") and price>p["avg_cost"] and price<=p["peak_price"]*.97:
            tags.append("盈利回撤")
        if tags:
            out.append(dict(symbol=key,name=p["name"],price=price,stamp=q["quoted_at"][11:16],
                            pct=round(pnl,2),reason=" · ".join(tags)))
    return out
