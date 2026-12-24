"""P30 same-clock activity. Sources never authorize prices or fills."""
from datetime import datetime, timedelta
from functools import lru_cache
import json
import logging
import time

import httpx

from . import minute_feed, precision_rules, shadow_lab, pilot_book
from .config import DATA_DIR
from .trading_calendar import verified_session, held_sessions

ROOT = DATA_DIR/"p30"/"volume"
LOG = logging.getLogger(__name__)


def unpack(raw, through):
    """Tencent cumulative lots -> shares. No gap filling across sessions or lunch."""
    day = datetime.strptime(raw["date"],"%Y%m%d").date()
    if day>through or not verified_session(day):
        return {}
    prev, total, result = None, 0, {}
    for row in raw["data"]:
        stamp, price, lots, amount, *_ = row.split()
        at = datetime.strptime(stamp,"%H%M")
        if at.strftime("%H%M")!=stamp:
            raise ValueError("invalid clock")
        if not ("0930"<=stamp<="1130" or "1300"<=stamp<"1457"):
            continue
        value = int(lots)
        if (prev and at<=prev) or value<total or not float(price)>0 or not float(amount)>=0:
            raise ValueError("inconsistent cumulative volume")
        if prev and at-prev==timedelta(minutes=1) and value>total:
            result[at.strftime("%H:%M")] = 100*(value-total)
        prev,total = at,value
    return result


def refresh(at,keys,active):
    if at.strftime("%H:%M")<"15:10" or not verified_session(at.date()):
        return
    if not minute_feed.provider_registry.enabled_ohlcv("tencent"):
        return
    ROOT.mkdir(parents=True,exist_ok=True)
    with httpx.Client(trust_env=False,timeout=5.) as client:
        for k in keys:
            if not active() or not minute_feed.provider_registry.enabled_ohlcv("tencent"):
                break
            code = minute_feed.ticker(k)
            try:
                path = ROOT/(code+".json")
                cache = json.loads(path.read_text(encoding="utf8")) if path.exists() else {}
                if str(at.date()) in cache:
                    continue
                time.sleep(.25)
                resp = client.get("https://web.ifzq.gtimg.cn/appstock/app/day/query",params={"code":code})
                resp.raise_for_status()
                for item in resp.json()["data"][code]["data"]:
                    slots = unpack(item,at.date())
                    if slots:
                        day = datetime.strptime(item["date"],"%Y%m%d").date().isoformat()
                        cache.setdefault(day,slots)
                keep = {d:cache[d] for d in sorted(cache)[-22:]}
                path.with_suffix(".tmp").write_text(shadow_lab._dump(keep),encoding="utf8")
                path.with_suffix(".tmp").replace(path)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in (403,429):
                    break
            except (OSError,httpx.HTTPError,ValueError,KeyError,TypeError,AttributeError):
                LOG.warning("P30 同刻量未补齐 %s",k)


def after_close(at):
    from . import intraday, pilot_lab, research_session
    with intraday.db() as c:
        cfg = intraday.config(c)
        b = pilot_lab.read(c,cfg)
        if not b or not b["enabled"] or cfg["mode"]!="auto" or not cfg["enabled"]:
            return
    keys = b["proof"]["core"]+b["proof"].get("stocks",[])
    refresh(at,[k for k in keys if pilot_book.permitted(cfg["pool_id"],pilot_book.asset(k))],
            research_session.present)


@lru_cache(maxsize=48)
def history(key,day):
    try:
        path = ROOT/(minute_feed.ticker(key)+".json")
        data = json.loads(path.read_text(encoding="utf8"))
        return {d:slots for d,slots in data.items() if d<day and isinstance(slots,dict)
                and 1<=held_sessions(d,day)<=precision_rules.WINDOW}
    except (OSError,ValueError,AttributeError,TypeError):
        return {}


def capture(c,cfg,b,signals,at):
    """Save one compact minute row. Never load 20 days of ticks into the cash ledger."""
    end = (at-timedelta(minutes=1)).strftime("%H:%M")
    day = b["day"]
    keys = b["proof"]["core"]+b["proof"].get("stocks",[])
    current = {k:x["bar"]["volume"] for k,x in signals.items()
               if k in keys and x.get("bar") and x["bar"]["end"]==end and x["bar"]["volume"]>0}
    if not current:
        return {}
    prefix = f'p31:vol:{cfg["account_id"]}:{end}:'
    c.execute("INSERT OR IGNORE INTO app_meta(key,value) VALUES(?,?)",(prefix+day,shadow_lab._dump(current)))
    prior = {ref[len(prefix):]:json.loads(value) for ref,value in c.execute(
        "SELECT key,value FROM app_meta WHERE key>=? AND key<? ORDER BY key DESC LIMIT 20",(prefix,prefix+day))
        if 1<=held_sessions(ref[len(prefix):],day)<=precision_rules.WINDOW}
    legacy = prefix.replace("p31:","p30:")
    for ref,value in c.execute("SELECT key,value FROM app_meta WHERE key>=? AND key<? ORDER BY key DESC LIMIT 20",
                               (legacy,legacy+day)):
        d = ref[len(legacy):]
        if 1<=held_sessions(d,day)<=precision_rules.WINDOW:
            prior.setdefault(d,json.loads(value))
    result = {}
    for k,vol in current.items():
        samples = {d:x[end] for d,x in history(k,day).items() if end in x}
        samples.update({d:x[k] for d,x in prior.items() if k in x})
        counts = [v for v in samples.values() if isinstance(v,(int,float)) and 0<v<10**12]
        result[k] = dict(precision_rules.features(vol,counts,[]),days=len(counts))
    return result
