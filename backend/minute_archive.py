"""Daily compressed, replayable P25 tape. Never writes to the paper account."""
from contextlib import closing, contextmanager
from datetime import date, datetime
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import zlib

from . import intraday_market as market, minute_feed as feed, minute_book as book
from . import research_session, shadow_lab as shadow, expert_book
from .config import DATA_DIR
from .trading_calendar import CST, verified_session, latest_session
from .data_providers import provider_registry

ROOT = DATA_DIR / "minute"
PREFIX = "p25:minute:"


@lru_cache(maxsize=1)
def sources():
    from . import minute_lab, minute_validation, validation_gate, performance, forward_versions, short_route, shadow_execution, short_scan
    modules = [feed,book,minute_lab,minute_validation,validation_gate,performance,forward_versions,short_route,shadow_execution,short_scan,market]
    from . import minute_transport
    files = [Path(__file__), Path(minute_transport.__file__)] + [Path(m.__file__) for m in modules]
    return {p.name:hashlib.sha256(p.read_text(encoding="utf8").encode()).hexdigest() for p in files}


def version(protocol):
    from .minute_compat import strategy_sources
    return shadow._digest([protocol,strategy_sources(sources())])


def latest(c):
    row = c.execute("SELECT value FROM app_meta WHERE key GLOB ? ORDER BY key DESC LIMIT 1",
                    (PREFIX+"*",)).fetchone()
    if not row:
        return {}
    record = json.loads(row[0])
    seal = record.pop("seal")
    if seal != shadow._digest(record):
        raise ValueError("P25 归档校验失败")
    record["seal"] = seal
    return record


def pack(data):
    return zlib.compress(shadow._dump(data).encode(),3)


def unpack(blob):
    return json.loads(zlib.decompress(blob))


@contextmanager
def tape(day, write=False):
    if not verified_session(date.fromisoformat(day)):
        raise ValueError("分钟研究需要已核实交易日")
    path = ROOT / (day+".sqlite")
    if not write and not path.exists():
        yield None
        return
    if write:
        ROOT.mkdir(exist_ok=True,parents=True)
        if shutil.disk_usage(ROOT).free < 1024**3:
            raise ValueError("磁盘剩余不足 1 GiB，暂停分钟采集")
    with closing(sqlite3.connect(path,timeout=3)) as c,c:
        if write:
            c.executescript("""
            CREATE TABLE IF NOT EXISTS membership(id INTEGER PRIMARY KEY, digest TEXT, data BLOB);
            CREATE TABLE IF NOT EXISTS last_scan(id INTEGER PRIMARY KEY, fingerprints BLOB);
            CREATE TABLE IF NOT EXISTS ticks(slot TEXT PRIMARY KEY, frame BLOB, universe BLOB, hash TEXT);
            """)
        yield c


@lru_cache(maxsize=1)
def members(day):
    with tape(day,True) as c:
        row = c.execute("SELECT digest,data FROM membership WHERE id=1").fetchone()
        if not row:
            groups = feed.universe()
            if not groups:
                return {}, ""
            digest = shadow._digest(groups)
            c.execute("INSERT INTO membership VALUES(1,?,?)",(digest,pack(groups)))
            return groups,digest
        return unpack(row[1]),row[0]


def append(day,frame,rows):
    slot = frame["stamp"][11:16]
    with tape(day,True) as c:
        # Delta against the last minute; changed filters and rotating coverage remain replayable.
        latest_slot = c.execute("SELECT max(slot) FROM ticks").fetchone()[0]
        if latest_slot and latest_slot>=slot:
            return False
        prior = c.execute("SELECT fingerprints FROM last_scan WHERE id=1").fetchone()
        previous = unpack(prior[0]) if prior else {}
        hashes = {k:shadow._digest(row)[:20] for k,row in rows.items()}
        delta = {k:r for k,r in rows.items() if previous.get(k)!=hashes[k]}
        removed = sorted(previous.keys()-hashes.keys())
        c.execute("INSERT OR REPLACE INTO last_scan VALUES(1,?)",(pack(hashes),))
        a,b = pack(dict(frame,removed=removed)),pack(delta)
        digest = hashlib.sha256(a+b).hexdigest()
        return c.execute("INSERT OR IGNORE INTO ticks VALUES(?,?,?,?)",(slot,a,b,digest)).rowcount==1


def frames(day, v, *, include_universe=False):
    universe = {}
    with tape(day) as c:
        if c is None:
            return
        row = c.execute("SELECT digest,data FROM membership WHERE id=1").fetchone()
        if row and shadow._digest(unpack(row[1]))!=row[0]:
            raise ValueError("板块快照校验失败")
        for slot,a,b,seal in c.execute("SELECT slot,frame,universe,hash FROM ticks ORDER BY slot"):
            if hashlib.sha256(a+b).hexdigest()!=seal:
                raise ValueError("分钟样本校验失败")
            frame = unpack(a)
            if (frame["version"]!=v or frame["stamp"][:16]!=day+"T"+slot
                    or frame["membership"] and (not row or frame["membership"]!=row[0])):
                raise ValueError("分钟样本版本或时间不一致")
            removed = frame.pop("removed")
            if include_universe:
                for k in removed:
                    universe.pop(k,None)
                universe.update(unpack(b))
                if len(universe)!=frame["coverage"]:
                    raise ValueError("分钟样本覆盖不完整")
                frame["universe"] = dict(universe)
            yield frame, seal


def agents(c, keys, at, quotes):
    if not keys:
        return {}
    result, seen = {}, set()
    rows = c.execute("""SELECT symbol,batch_key,base_date,base_close,created_at,horizon_days,expected_return_pct
          FROM predictions WHERE source_engine='TradingAgents-AI' AND batch_key LIKE 'ta135-%'
          AND base_date IN (?,?) AND created_at<? ORDER BY id DESC""",
          (str(at.date()), str(latest_session(at.replace(hour=8))), at.isoformat(timespec="seconds")))
    batches = {}
    for k,b,d,px,stamp,h,pct in rows:
        if k not in keys or k in seen or h not in (1,3,5) or pct is None:
            continue
        q = quotes.get(k)
        if not market.fresh(q,at) or not market.positive(px):
            continue
        reference = q["price"] if d==str(at.date()) else q.get("previous")
        if not market.positive(reference) or abs(px/reference-1)>market.DRIFT:
            continue
        data = batches.setdefault((k,b,d,px,stamp),{})
        data[h] = pct
        if len(data)==3:
            result[k] = dict(batch=b,stamp=stamp,day=d,base=px,returns=list(map(data.get,(1,3,5))),
                             allow=data[1]>0 and data[3]>0 and data[5]>=0)
            seen.add(k)
    return result


def account_rules(c,account):
    row = c.execute("SELECT * FROM paper_accounts WHERE id=? AND status='active'",(account,)).fetchone()
    if not row:
        raise ValueError("研究账户不可用")
    return {k:float(row[k]) for k in expert_book.RULES}


def collect(cfg,at,*,snapshot=None):
    from . import intraday
    research_session.check_memory("minute_research",intraday=True)
    day = str(at.date())
    with intraday.db() as c:
        frozen = latest(c)
        if not frozen or frozen["day"]>=day:
            return dict(summary="等待盘后冻结分钟研究方案",orders=[])
        spec = frozen["protocol"]
        if (spec["account"]!=cfg["account_id"] or spec["rules"]!=account_rules(c,cfg["account_id"])
                or frozen["version"]!=version(spec)):
            raise ValueError("P25 账户、费率或版本变化，旧账本已保留")
    groups,digest = members(day)
    core = spec["core"]
    rows,source = feed.broad(at,groups,core)
    regime,ranks = feed.rank(rows,groups)
    # Copy before the tape annotates non-selected rows with display reasons.
    core_rows = {k:list(rows[k]) for k in core if k in rows} if snapshot is not None else {}
    tracked = {p["key"] for b in frozen["open"] for p in b["experiments"]
               if "qty" in p and len(p["sales"])<2}
    with tape(day) as c:
        prior = c.execute("SELECT frame FROM ticks ORDER BY slot DESC LIMIT 1").fetchone() if c else None
        prev = unpack(prior[0]) if prior else {}
    exits_only = len(tracked)>=72
    tracked.update(prev.get("tracking",[]))
    focus = sorted(tracked)
    for kind, names in ranks.items():
        if exits_only:
            break
        if cfg["pool_id"]==("etf_core" if kind=="stock" else "ashare_core"):
            continue
        # Keep leading names and rotate the remaining places for wider coverage.
        rest = names[4:40]
        start = (at.minute*2)%max(1,len(rest))
        focus.extend(names[:4]+(rest[start:]+rest[:start])[:2])
    focus = list(dict.fromkeys(focus))
    now = lambda: datetime.now(CST)
    from . import minute_transport
    bars,audit = minute_transport.confirmations(focus,at)
    quotes = minute_transport.live_quotes(focus)
    if not quotes and focus:
        audit["detail"] += " · 无可用盘口，仅留分钟观察"
    stamp = now()
    if at.strftime("%Y%m%d%H%M")!=stamp.strftime("%Y%m%d%H%M") or market.phase(stamp)!="live":
        raise ValueError("分钟窗口已过，丢弃过时观察")
    signals = {}
    for k in focus:
        if k not in rows:
            if k in bars:
                signals[k] = dict(base=False,entry=False,bar=bars[k],reason="仅跟踪退出",kind=feed.asset(k))
            continue
        item = feed.signal(k,rows[k],bars.get(k),quotes.get(k),regime,stamp)
        if exits_only or cfg["pool_id"]==("etf_core" if item["kind"]=="stock" else "ashare_core"):
            item.update(base=False,entry=False,reason="仅跟踪退出")
        if prev.get("signals",{}).get(k,{}).get("bar")==item["bar"] and item["bar"]:
            item.update(base=False,entry=False,reason="分钟重复")
        signals[k] = item
    with intraday.db() as c:
        if not intraday._valid(c,cfg):
            raise ValueError("工作台或运行配置发生变化")
        ai = agents(c,set(signals),stamp,quotes)
    for k,val in ai.items():
        signals[k]["agent"] = val
    selected = prev.get("selected",{"stock":[],"etf":[]})
    for k,item in book.ranked(signals):
        pool = selected[item["kind"]]
        if item["base"] and at.hour<10 and len(pool)<book.SLOTS and k not in pool:
            pool.append(k)
            tracked.add(k)
    for k,r in rows.items():
        if not r[9]:
            r[9] = signals[k]["reason"] if k in signals else "未进入本轮分时复核"
    frame = dict(stamp=stamp.isoformat(timespec="seconds"),version=frozen["version"],
                 membership=digest,source=source,pool=cfg["pool_id"],coverage=len(rows),
                 transport=shadow._digest(sources()),confirmation=audit,
                 quotes=quotes,signals=signals,tracking=sorted(tracked),selected=selected)
    if not append(day,frame,rows):
        return dict(summary="该分钟已归档，跳过重复采集",orders=[])
    if snapshot is not None:
        # Forward the same in-memory observation only after sealing the P25 tape.
        snapshot.update(frame=frame, core_rows=core_rows, regime=regime)
    leaders = [dict(symbol=k,name=x.get("name",k),reason=x["reason"],pct=x.get("pct"),
                    bar=x["bar"]["end"],entry=x["entry"],sector=x.get("sector",""))
               for k,x in signals.items() if x.get("bar") and x["base"]]
    leaders.sort(key=lambda x:not x["entry"])
    summary = dict(covered=len(rows),verified=len(bars),checked=len(focus),source=source,
                   confirmation=audit['detail'],missing=sorted(set(focus)-bars.keys()),regime=regime,accepted=sum(x["entry"] for x in leaders),cards=leaders[:6])
    return dict(summary=f"分钟覆盖 {len(rows)} · 分时核验 {len(bars)}/{len(focus)} · {regime}",
                minute=summary,orders=[])
