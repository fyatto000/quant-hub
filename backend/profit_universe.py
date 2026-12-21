"""A bounded discovery pool, never an execution universe or a historical constituent list."""
from datetime import datetime
import csv
import json
import math
import re

import httpx

from . import board_service, quant_universe as universe, research_session
from .data_providers import provider_registry
from .trading_calendar import CST
from .config import DATA_DIR

LIMITS = {"ashare_core":300, "etf_core":80}
FILTERS = {"ashare_core":"m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23",
           "etf_core":"b:MK0021,b:MK0022,b:MK0023,b:MK0024,b:MK0827"}


def _screen(rows, day, etf):
    found = {}
    for r in rows:
        try:
            code = str(r["f12"])
            if not re.fullmatch(r"(?:(?:51|56|58|15)\d{4})" if etf else r"(?:60|68|00|30)\d{4}",code):
                continue
            name = str(r["f14"]).strip().upper()
            if name in ("","-","NONE") or "ST" in name or "退" in name or (not etf and name.startswith(("N","C"))):
                continue
            stamp = datetime.fromtimestamp(float(r["f124"]), CST)
            if str(stamp.date()) != day or stamp.hour < 15:
                continue
            if not all(math.isfinite(float(r[k])) and float(r[k])>=minimum
                       for k,minimum in (("f2",.01),("f6",2e7),("f26",19900101))):
                continue
            if (stamp.date()-datetime.strptime(str(r["f26"]),"%Y%m%d").date()).days < 180:
                continue
            key = universe.parse_symbol(("sh" if code[0] in "56" else "sz")+code).canonical_key
            found[key] = float(r["f6"])
        except (ValueError, KeyError, TypeError, OverflowError, OSError):
            continue
    return sorted(found, key=lambda k:(-found[k], k))


def _directory(pool, day):
    rows = []
    with httpx.Client(timeout=3.,trust_env=False) as client:
        for page in range(1, 6 if pool=="ashare_core" else 3):
            if not research_session.present() or not provider_registry.available_ohlcv("akshare_em"):
                break
            result = client.get("https://push2delay.eastmoney.com/api/qt/clist/get",
                params=dict(pn=page,pz=100,po=1,np=1,fltt=2,invt=2,fid="f6",fs=FILTERS[pool],
                            fields="f2,f6,f12,f14,f26,f124"))
            result.raise_for_status()
            batch = result.json()["data"]["diff"]
            if not isinstance(batch,list):
                break
            rows.extend(batch)
            if len(_screen(rows,day,pool=="etf_core"))>=LIMITS[pool]:
                break
    return _screen(rows, day, pool=="etf_core")


def _sina_etfs():
    url = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData"
    response = httpx.get(url, params=dict(page=1,num=100,sort="amount",asc=0,node="etf_hq_fund"),
                         timeout=4.,trust_env=False)
    response.raise_for_status()
    rows = json.loads(response.content.decode("gb18030", "replace"))
    return [r["symbol"] for r in rows if isinstance(r,dict) and
            re.fullmatch(r"(sh(51|56|58)|sz15)[0-9]{4}",str(r.get("symbol","")))]


def _liquidity(members, day):
    from .intraday_market import quotes
    ranked = {}
    for i in range(0, len(members), 70):
        if not research_session.present() or not provider_registry.available_ohlcv("tencent"):
            break
        for symbol,q in quotes(members[i:i+70]).items():
            ts = datetime.fromisoformat(q["quoted_at"])
            if str(ts.date())!=day or ts.hour < 15 or not q.get("volume") or q["volume"] <= 0:
                continue
            if not q["name"] or "ST" in q["name"].upper() or "退" in q["name"]:
                continue
            if q["amount"] and math.isfinite(q["amount"]) and q["amount"]>=2000:  # 万元
                ranked[symbol] = q["amount"]
    return sorted(ranked, key=lambda k:(-ranked[k], k))


def discover(day, previous, spec):
    # Today's membership is stored as observed. Unverified directory names
    # can be queued for data collection, never counted as screened.
    pools, summary = {}, {}
    cached = universe.get_pool_symbols("all_local")
    boards = board_service._catalog().get("boards", {})
    stocks = sorted({s for row in boards.values() if row.get("kind")=="行业"
                     for s in row.get("members", []) if re.fullmatch("sh6[08]\\d{4}|sz[03]0\\d{4}",s)})
    for pool, limit in LIMITS.items():
        etf = pool=="etf_core"
        verified = []
        if provider_registry.available_ohlcv("akshare_em"):
            try:
                verified = _directory(pool,day)
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                pass
        pool_keys = list(spec[pool]) + verified
        if etf and len(verified)<limit and provider_registry.available_ohlcv("sina") and research_session.present():
            try:
                pool_keys += _sina_etfs()
            except (httpx.HTTPError, ValueError, TypeError):
                pass
        pool_keys += previous.get("pools",{}).get(pool,[])
        pool_keys += cached + ([] if etf else universe.get_pool_symbols("ashare_broad")+stocks)
        members = {}
        for raw in pool_keys:
            try:
                item = universe.parse_symbol(raw)
            except ValueError:
                continue
            if item.is_etf==etf and not item.is_index and item.venue in ("XSHE","XSHG"):
                members[item.canonical_key] = True
            if len(members) >= limit:
                break
        pools[pool] = list(members)
        eligible = [s for s in verified if s in members]
        source = "当日成交额和上市时长初筛"
        if not eligible and provider_registry.available_ohlcv("tencent"):
            try:
                eligible = _liquidity(pools[pool], day)
                source = "当日成交额初筛，上市时长待核"
            except (httpx.HTTPError, ValueError, TypeError, KeyError):
                pass
        summary[pool] = dict(size=len(members), target=limit, screened=len(eligible),
                             shortlist=[s for s in eligible if s not in spec[pool]][:5],
                             source=source if eligible else "仅目录，未核实当日流动性")
    return dict(pools=pools,summary=summary)


def etf_overlap(day, stocks):
    """Optional local disclosures. No backdating a report to its period end."""
    path = DATA_DIR / "etf_disclosures.csv"
    latest = {}
    if not path.exists():
        return {}
    with path.open(encoding="utf-8-sig",newline="") as f:
        for row in csv.DictReader(f):
            try:
                public = datetime.strptime(row["published"],"%Y-%m-%d").date()
                if not 0 < (datetime.fromisoformat(day).date()-public).days <= 120:
                    continue
                etf = universe.parse_symbol(row["etf"])
                key = universe.parse_symbol(row["stock"]).canonical_key
                size = float(row["weight_pct"])
                if not etf.is_etf or not 0 < size <= 100:
                    continue
                symbol = etf.canonical_key
                if symbol not in latest or public > latest[symbol][0]:
                    latest[symbol] = (public,{})
                if latest[symbol][0]==public:
                    latest[symbol][1][key] = size
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
    return {k:sum(v for s,v in parts.items() if s in stocks) for k,(_,parts) in latest.items()
            if sum(parts.values()) <= 100.01}
