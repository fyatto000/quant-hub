"""Post-close minute reconstruction. Never feeds an observation or execution path."""
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
import logging
import time

import httpx

from . import minute_archive as tape, minute_transport as sources, research_session, shadow_lab
from .config import DATA_DIR
from .trading_calendar import CST, verified_session

ROOT = DATA_DIR / "research-gap-audit"
LOG = logging.getLogger(__name__)


def active(day):
    if not research_session.present() or day!=str(datetime.now(CST).date()):
        raise InterruptedError("盘后补采暂停")


def fetch(client, code, day, provider):
    """One full-day request for all missing observations of a symbol."""
    active(day)
    if not sources.domestic_enabled():
        raise InterruptedError("国内行情已关闭")
    if provider=="tencent" and not sources.provider_registry.enabled_ohlcv("tencent"):
        return None
    cache = ROOT/day/"downloads"/(code+"-"+provider+".json")
    compact = day.replace("-","")
    if cache.exists():
        return json.loads(cache.read_text(encoding="utf8"))
    time.sleep(.25)
    if provider=="tencent":
        resp = client.get("https://web.ifzq.gtimg.cn/appstock/app/minute/query",params={"code":code})
        resp.raise_for_status()
        data = resp.json()["data"][code]["data"]
        if data["date"]!=compact:
            raise ValueError("分时日期不符")
    else:
        loader = sources._cls if provider=="cls" else sources._ths
        data = list(loader(client,code,compact))
    cache.parent.mkdir(exist_ok=True,parents=True)
    cache.write_text(shadow_lab._dump(data),encoding="utf8")
    return data


def restore(client, symbol, slots, day):
    code = sources.feed.ticker(symbol)
    providers = ["tencent","ths"]
    if sources.feed.asset(symbol)=="stock" and not code.startswith("bj"):
        providers.insert(1,"cls")
    found, inactive = {}, set()
    for provider in providers:
        if len(found)==len(slots):
            break
        try:
            raw = fetch(client,code,day,provider)
            if not raw:
                continue
            if provider=="tencent":
                if raw["date"]!=day.replace("-",""):
                    continue
                volumes = {v[0]:float(v[2]) for v in map(str.split,raw["data"]) if len(v)>=3}
            for stamp in slots:
                if stamp in found:
                    continue
                at = datetime.fromisoformat(stamp)
                if provider=="tencent":
                    end,prev = ((at-timedelta(minutes=i)).strftime("%H%M") for i in (1,2))
                    if end in volumes and volumes[end]==volumes.get(prev):
                        inactive.add(stamp)
                    bar = sources.feed.closed_minutes(raw,at)
                else:
                    bar = sources.normalize(raw,at)
                if bar and bar["volume"]>0:
                    found[stamp] = (provider,bar)
        except InterruptedError:
            raise
        except sources._ERRORS:
            continue
    return [dict(stamp=stamp,symbol=symbol,quote_saved=quoted,source=found.get(stamp,("",))[0],
                 bar=found.get(stamp,(None,None))[1],
                 issue="" if stamp in found else "无新增成交" if stamp in inactive else "资料不足")
            for stamp,quoted in slots.items()]


def reconstruct(day, parent):
    grouped, seals = defaultdict(dict), []
    for f,seal in tape.frames(day,parent["version"]):
        seals.append(seal)
        hm = f["stamp"][11:16]
        if hm<"09:34" or "13:00"<=hm<"13:04":
            continue
        # A missing slot is a frame with candidates but no valid bars. A period
        # without a workbench has no frozen candidate list and cannot be replayed.
        if f["signals"] and not any(x.get("bar") for x in f["signals"].values()):
            for key in f["signals"]:
                grouped[key][f["stamp"]] = key in f["quotes"]
    if day!=parent["day"] or shadow_lab._digest(seals)!=parent["tape"]:
        raise ValueError("分钟采集清单与 P25 不符")
    with httpx.Client(timeout=4.,trust_env=False,headers={"User-Agent":"Mozilla/5.0"}) as client, \
            ThreadPoolExecutor(max_workers=3) as workers:
        chunks = workers.map(lambda k:restore(client,k,grouped[k],day),sorted(grouped))
        rows = [v for chunk in chunks for v in chunk]
    active(day)
    valid = [r for r in rows if r["bar"]]
    summary = dict(day=day, tape=parent["tape"], slots=len({r["stamp"] for r in rows}),
                   restored=len({r["stamp"] for r in valid}), records=len(rows), bars=len(valid),
                   inactive=sum(r["issue"]=="无新增成交" for r in rows),
                   without_quotes=sum(not r["quote_saved"] for r in rows),
                   providers=dict(Counter(r["source"] for r in valid)), mode="post_close_only")
    target = ROOT/day/"p28-research.json"
    target.parent.mkdir(exist_ok=True,parents=True)
    temp = target.with_suffix(".tmp")
    temp.write_text(shadow_lab._dump(dict(summary=summary,rows=rows)),encoding="utf8")
    temp.replace(target)
    return summary


def recover(at):
    """Retry unfinished downloads after restart, never write into the frozen tape."""
    from . import intraday
    day = str(at.date())
    if not verified_session(at.date()) or at.strftime("%H:%M")<"15:10" or not sources.domestic_enabled():
        return
    active(day)
    with intraday.db() as c:
        parent = tape.latest(c)
        if not parent or parent["day"]!=day:
            return
        cfg = c.execute("SELECT value FROM app_meta WHERE key='scheduler_config'").fetchone()
        cfg = json.loads(cfg[0]) if cfg else {}
        if not (cfg.get("enabled") and cfg.get("full_evolution") and cfg.get("last_run_date")==day):
            return
        key = "p28:gaps:"+day
        if c.execute("SELECT 1 FROM app_meta WHERE key=?",(key,)).fetchone():
            return True
    research_session.check_memory("minute_research",after_close=True)
    report = reconstruct(day,parent)
    with intraday.db(True) as c:
        active(day)
        if tape.latest(c)["seal"]!=parent["seal"]:
            raise ValueError("补采期间归档变化")
        c.execute("INSERT OR IGNORE INTO app_meta(key,value) VALUES(?,?)",(key,shadow_lab._dump(report)))
    return True


def run(at):
    if recover(at):
        from . import pilot_research
        return pilot_research.run(str(at.date()))
