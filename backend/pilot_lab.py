"""Forward-only small-account trial. Independent of the main account's order router."""
from datetime import datetime, timedelta
import logging
import csv
import json
from functools import lru_cache
from .config import DATA_DIR
from . import pilot_evolution as evolution, pilot_volume, pilot_cycle as cycle

from . import intraday_market as market, minute_archive as archive, minute_transport as feed
from . import pilot_book as book, precision_rules, precision_lab, minute_feed, shadow_lab
from .trading_calendar import held_sessions, verified_session


def key(cfg):
    return "p31:pilot:"+str(cfg["account_id"])


def read(c, cfg):
    row = c.execute("SELECT value FROM app_meta WHERE key=?", (key(cfg),)).fetchone()
    if row:
        return json.loads(row[0])
    prev = evolution.load(c,"p30:pilot:"+str(cfg["account_id"]))
    if prev:
        prev.update(generation=31, pending={}, p30_profiles=prev.get("profiles",{}),profiles={},watch={},
                    note="保留原账户，等待新时段")
        return prev
    # Copy the existing account exactly once on first save. Never replay old intents.
    legacy = c.execute("SELECT value FROM app_meta WHERE key=?",("p29:pilot:"+str(cfg["account_id"]),)).fetchone()
    if not legacy:
        legacy = c.execute("SELECT value FROM app_meta WHERE key=?",("p28:pilot:"+str(cfg["account_id"]),)).fetchone()
    if legacy:
        b = json.loads(legacy[0])
        b.update(enabled=False, pending={}, watch={},note="升级后需确认全天模拟范围")
        return b


def migrate(c,cfg,at):
    if not cfg.get("account_id") or evolution.load(c,key(cfg)):
        return
    b = read(c,cfg)
    if not b or b.get("generation")!=31:
        return
    cycle.latch(c,cfg,b,at)
    b["profiles"] = cycle.profiles(c,cfg,b,str(at.date()))
    save(c,cfg,b,b["trades"])


def save(c, cfg, b, previous):
    # Serialize ledger and permanent execution receipts in the same SQLite transaction.
    for order in b["orders"]:
        if order["number"]>previous:
            receipt = f'p31:receipt:{cfg["account_id"]}:{order["number"]:09d}'
            c.execute("INSERT INTO app_meta(key,value) VALUES(?,?)",(receipt,shadow_lab._dump(order)))
    c.execute("INSERT OR REPLACE INTO app_meta(key,value) VALUES(?,?)",(key(cfg),shadow_lab._dump(b)))


def eligible(history):
    # Research-only qualification; never change a failed P27 grade to a pass.
    pool = history["pools"]["etf"]
    arms = []
    for name in book.ETF:
        x = pool["arms"].get(name)
        if (x and not x["pending"] and pool["days"]==120
                and all(x[s]["fills"]>=10 and x[s]["dd"]>=-3
                        and all(x[s][k]>0 for k in ("net","stress","ex_best","clean"))
                        for s in ("oos","hold"))):
            arms.append(name)
    return arms


def evidence(c, cfg):
    parent = precision_lab.replay_lab.latest(c)
    minute = archive.latest(c)
    if not parent or not minute:
        raise ValueError("等待 P25、P26 冻结")
    version = precision_lab.version(parent)
    record,_,_ = precision_lab.previous(c,version,precision_lab.version(parent,legacy_freeze=True))
    spec = minute["protocol"]
    if (not record or not record["day"] or record["day"]!=parent["day"] or record["version"]!=version
            or record["source"]!=parent["seal"] or parent["source"]!=minute["seal"]
            or minute["version"]!=archive.version(spec)
            or parent["version"]!=precision_lab.replay_lab.version(minute,parent["inputs"])
            or spec["account"]!=cfg["account_id"] or spec["rules"]!=archive.account_rules(c,cfg["account_id"])):
        raise ValueError("P25 至 P27 证据或费用未对齐，暂停新仓")
    history = record["summary"]["history"]
    codes = {v["code"] for v in history["pools"]["etf"]["coverage"] if v["verified"]}
    core = [k for k in spec["core"] if k in parent["inputs"] and k[-6:] in codes
            and minute_feed.asset(k)=="etf"]
    stock = history["pools"]["stock"]
    stocks = [k for k in spec["core"] if k in parent["inputs"] and book.asset(k)=="stock"]
    # The user's small trial is distinct from validated P27/P28 performance.
    complete = stock["days"]==120 and len(stocks)==stock["count"]==stock["target"]
    return dict(day=record["day"], seal=record["seal"], version=version, core=core,
                stocks=stocks, stock_arms=["reclaim"] if complete else [],
                arms=eligible(history), minute=minute["version"])


def configure(account, revision, enabled):
    from . import intraday
    with intraday.db(True) as c:
        cfg = intraday.config(c)
        if cfg["revision"]!=revision or cfg["account_id"]!=account:
            raise ValueError("请核对当前运行账户")
        b = read(c,cfg)
        if enabled:
            if cfg["mode"]!="auto" or not intraday._valid(c,cfg):
                raise ValueError("请打开工作台并启用自动模拟模式")
            proof = evidence(c,cfg)
            rules = archive.account_rules(c,account)
            b = b or book.new(intraday.now(),rules)
            if b["rules"]!=rules or (b["pause"] and not b.get("incident")):
                raise ValueError(b["pause"] or "费用或风控设置变化，需复核")
            day = str(intraday.now().date())
            book.roll(b,day)
            b.update(generation=31,proof=proof, enabled=True, pending={}, note="等待新交易时段")
            b["profiles"] = cycle.profiles(c,cfg,b,day)
        elif b:
            b.update(enabled=False, pending={}, note="已暂停开仓，保留持仓风控")
        if b:
            save(c,cfg,b,b["trades"])


def live(c, cfg, at):
    from . import intraday
    return (cfg["mode"]=="auto" and market.phase(at)=="live" and verified_session(at.date())
            and intraday._valid(c,cfg) and intraday.config(c)["mode"]=="auto")


@lru_cache(maxsize=128)
def daily_risk(key, day, updated):
    """Only settled rows before the scan. No fetching or refresh in the transaction."""
    path = DATA_DIR/"ohlcv_cache"/(key.replace(":","_")+".csv")
    with path.open(encoding="utf-8-sig") as f:
        rows = [r for r in csv.DictReader(f) if r["date"]<=day][-21:]
    if len(rows)!=21 or rows[-1]["date"]!=day:
        return
    ranges, gaps = [], []
    for prior,row in zip(rows,rows[1:]):
        prev = float(prior["close"])
        hi,lo,op,cl = (float(row[k]) for k in ("high","low","open","close"))
        if (prior["date"]>=row["date"] or not all(market.positive(v) for v in (prev,hi,lo,op,cl))
                or not lo<=op<=hi or not lo<=cl<=hi):
            return
        ranges.append((max(hi,prev)-min(lo,prev))/prev)
        gaps.append(op/prev-1)
    return sum(ranges[-14:])/14, min(gaps)


def enrich(key, day, x):
    try:
        path = DATA_DIR/"ohlcv_cache"/(key.replace(":","_")+".csv")
        risk = daily_risk(key,day,path.stat().st_mtime_ns)
        if risk:
            return dict(x,atr=risk[0],gap=risk[1])
    except (KeyError,ValueError,TypeError,OSError,csv.Error):
        pass
    return x


def breadth(keys, quotes, at):
    changes = [100*(q["price"]/q["previous"]-1) for k,q in quotes.items()
               if k in keys and market.fresh(q,at) and market.positive(q.get("previous"))]
    if (len(changes)>=max(5,.8*len(keys)) and sum(changes)>0
            and sum(x>0 for x in changes)>=.6*len(changes)):
        return sum(changes)/len(changes)


def participation(b,k,bar):
    slot = k+"/"+bar["end"]
    levels = [values[slot] for day,values in b.get("volumes",{}).items()
              if day<b["day"] and slot in values and held_sessions(day,b["day"])<=precision_rules.WINDOW]
    return precision_rules.features(bar["volume"],levels,[])


def choose(b, frame, at):
    stamp = datetime.fromisoformat(frame["stamp"])
    proof = b["proof"]
    if (not b["enabled"] or (not frame.get("research") and (b["pause"] or b["daily_pause"] or b["stale"]))
            or not book.window(at) or book.window(at)!=book.window(stamp)
            or proof["minute"]!=frame["version"] or held_sessions(proof["day"],str(at.date()))!=1
            or not 0 <= (at-stamp).total_seconds() <= 45):
        return []
    groups = {"stock":proof.get("stocks",[]),"etf":proof["core"]}
    means = {kind:breadth(keys,frame["quotes"],at) for kind,keys in groups.items()}
    picks = []
    for k,x in frame["signals"].items():
        kind = book.asset(k)
        q, bar = frame["quotes"].get(k), x.get("bar")
        if (not kind or means[kind] is None or k not in groups[kind]
                or not book.permitted(frame.get("pool","mixed_all"),kind)
                or (not frame.get("research") and (k in b["positions"] or k in b["touched"]))
                or x.get("kind")!=kind or not x.get("entry") or not x.get("base")
                or not bar or bar["end"]!=(stamp-timedelta(minutes=1)).strftime("%H:%M")
                or not market.fresh(q,at) or not market.positive(q.get("previous"))
                or 100*(q["price"]/q["previous"]-1)<=means[kind]
                or x["regime"] not in ("震荡","上行") or x["breadth"]<.6
                or abs(q["price"]/bar["close"]-1)>market.DRIFT):
            continue
        if kind=="stock":
            if at.strftime("%H:%M")<"09:35":
                continue
            if (not x.get("sector") or not market.positive(x.get("atr"))
                    or x["gap"]<-.05 or not market.positive(q.get("opening"))
                    or abs(q["opening"]/q["previous"]-1)>.04):
                continue
            arm = "reclaim" if bar["reclaim"] else "leader"
            if arm=="leader" and (x["regime"]!="上行" or bar["close"]<bar["high"]):
                continue
        else:
            flags = x.get("participation") or participation(b,k,bar)
            arm = next((a for a in ("volume","early") if a in proof["arms"] and flags[a]),None)
        if arm:
            picks.append((x["score"],k,arm))
    return sorted(picks,key=lambda v:(-v[0],v[1]))


def scan(frame, snapshot, proof, at, pool):
    from . import intraday
    signals, quotes = dict(frame["signals"]), dict(frame["quotes"])
    keys = [k for k in proof["core"]+proof.get("stocks",[]) if book.permitted(pool,book.asset(k))]
    quotes.update(feed.live_quotes([k for k in keys if not market.fresh(quotes.get(k),at)]))
    rows = snapshot["core_rows"]
    available = [k for k in keys if k not in signals and k in rows]
    extra = [k for k in available if book.asset(k)=="etf"]
    # Filter unaffordable minimum lots before spending additional minute requests.
    stocks = [k for k in available if book.asset(k)=="stock" and not rows[k][9]
              and rows[k][12]>=.6 and rows[k][8]>rows[k][11]>0
              and market.fresh(quotes.get(k),at)
              and market.positive(quotes[k].get("limit_down"))
              and (quotes[k]["price"]-quotes[k]["limit_down"])*book.shadow_execution._board(k)[0]<book.LOSS_BUDGET]
    extra += sorted(stocks,key=lambda k: (rows[k][11]-rows[k][8],k))[:6]
    bars,_ = feed.confirmations(extra,at) if extra else ({},{})
    for k in extra:
        signals[k] = minute_feed.signal(k,rows[k],bars.get(k),quotes.get(k),snapshot["regime"],intraday.now())
    for k in proof.get("stocks",[]):
        if signals.get(k,{}).get("entry"):
            signals[k] = enrich(k,proof["day"],signals[k])
    return signals,quotes


def queue(b,cfg,at,picks,signals,quotes):
    window = book.window(at)
    proof = b["proof"]
    watch = b.setdefault("watch",{})
    for _,k,arm in picks:
        x,q = signals[k],quotes[k]
        extended = b.get("generation") in (30,31) and book.asset(k)=="etf" and arm=="volume"
        if not window or (window!="09:34" and not extended) or arm not in proof["arms"]+proof.get("stock_arms",[]):
            watch.setdefault(window+"/"+arm,dict(key=k,at=at.isoformat(),price=q["price"],seal=proof["seal"]))
            continue
        if (not b["enabled"] or b["pause"] or b["daily_pause"] or b["stale"]
                or k in b["positions"] or k in b["touched"] or k in b["pending"]
                or (b.get("generation") in (30,31) and any(p.get("stop") for p in b["positions"].values()))
                or len(b["positions"])+len(b["pending"])>=book.slots(b)
                or b["buys"]+len(b["pending"])>=min(cfg["limit"],6)):
            continue
        if (not all(market.positive(q.get(f)) for f in ("limit_down","limit_up","ask","ask_qty","bid"))
                or not q["limit_down"]<q["bid"]<=q["ask"]<q["limit_up"]):
            continue
        # The replay supplies a full historical series. Forward observations
        # may still be warming up. Never treat missing values as a volume signal.
        flags = x.get("participation") or participation(b,k,x["bar"])
        if flags["ratio"] is not None and not flags["volume"]:
            b["note"] = "等待同刻放量确认"
            continue
        sector = x.get("sector") or "ETF"
        if any(p.get("sector","ETF")==sector for p in (*b["positions"].values(),*b["pending"].values())):
            continue
        order = dict(key=k,name=x["name"],arm=arm,signal=at.isoformat(timespec="seconds"),
                     window=window,sector=sector,volume_ratio=flags["ratio"],atr=x.get("atr"),vwap=x["bar"]["vwap"],
                     excess_bps=100*(x.get("pct",100*(q["price"]/q["previous"]-1))-x.get("sector_pct",0.)),
                     shock=max(book.STRESS,1-q["limit_down"]/q["ask"]),evidence=proof["seal"],
                     ref=q["price"],capacity=int(.05*x["bar"]["volume"]),revision=cfg["revision"])
        if b.get("generation") in (30,31):
            order.update(pool=cfg["pool_id"],volume_days=flags.get("days",0),
                         policy=b["profiles"][book.asset(k)].get("active",b["profiles"][book.asset(k)]["policy"]))
            if not book.entry_allowed(b,k,order,at):
                continue
        order["estimate"] = book.size(b,order,q)
        if not order["estimate"]:
            b["note"] = "预算、交易单位或费用不满足"
            continue
        b["pending"][k] = order
        b["touched"].append(k)
        b["note"] = "已锁定信号，等待后续盘口"


def follow_up(c,cfg,at,prior,quotes):
    """Record next-session observations only. No assumed fills, catch-up or promotion."""
    if held_sessions(prior,str(at.date()))!=1:
        return
    ref = f'p31:watch:{cfg["account_id"]}:{prior}'
    row = c.execute("SELECT value FROM app_meta WHERE key=?",(ref,)).fetchone()
    if not row:
        return
    watch = json.loads(row[0])
    changed = False
    for item in watch.values():
        q = quotes.get(item["key"])
        if ("next" not in item and item["at"][11:16]==at.strftime("%H:%M")
                and market.fresh(q,at) and q["quoted_at"][:16]==at.isoformat()[:16]):
            item.update(next=q["quoted_at"],next_price=q["price"],
                        gross_pct=round(100*(q["price"]/item["price"]-1),4))
            changed = True
    if changed:
        c.execute("UPDATE app_meta SET value=? WHERE key=?",(shadow_lab._dump(watch),ref))


def observe(cfg, snapshot):
    from . import intraday
    frame = snapshot["frame"]
    at = intraday.now()
    with intraday.db() as c:
        b = read(c,cfg)
        if (not b or not live(c,cfg,at) or not b["enabled"]
                or not book.window(at)):
            return
        if b.get("proof_checked")!=str(at.date()) or held_sessions(b["proof"]["day"],str(at.date()))!=1:
            proof = evidence(c,cfg)
        else:
            proof = b["proof"]
    signals,quotes = scan(frame,snapshot,proof,at,cfg["pool_id"])
    with intraday.db(True) as c:
        at = intraday.now()
        b = read(c,cfg)
        if (not b or not b["enabled"] or not live(c,cfg,at)
                or at.isoformat()[:16]!=frame["stamp"][:16] or b["last_scan"]>=frame["stamp"]):
            return
        day = str(at.date())
        book.roll(b,day)
        if b.get("incident"):
            b["incident"]["fresh"] = False
        b.update(last_scan=frame["stamp"],proof=proof,proof_checked=day)
        if held_sessions(proof["day"],day)!=1 or proof["minute"]!=frame["version"]:
            b.update(pending={},note="等待最新独立验证")
            save(c,cfg,b,b["trades"])
            return
        if any(b.get("profiles",{}).get(kind,{}).get("day")!=day
               or b["profiles"][kind].get("scope")!=cycle.version(b,cfg) for kind in evolution.CHALLENGER):
            b["profiles"] = cycle.profiles(c,cfg,b,day)
        flags = pilot_volume.capture(c,cfg,b,signals,at)
        for k,f in flags.items():
            signals[k] = dict(signals[k],participation=f)
        b["samples"] = {kind:sum(book.asset(k)==kind and f["days"]>=5 for k,f in flags.items())
                        for kind in evolution.CHALLENGER}
        research_frame = dict(frame,signals=signals,quotes=quotes,pool=cfg["pool_id"],research=True)
        picks = choose(b,research_frame,at)
        b["note"] = "等待有效盘口" if not quotes else "等待板块与价格确认"
        if b["rules"]!=archive.account_rules(c,cfg["account_id"]):
            b["pending"].clear()
            b["note"] = "风控设置变化，暂停开仓"
        else:
            follow_up(c,cfg,at,proof["day"],quotes)
            cycle.latch(c,cfg,b,at)
            picks = cycle.update_paths(c,cfg,b,at,picks,signals,quotes,snapshot["regime"])
            queue(b,cfg,at,picks,signals,quotes)
            for pending in b["pending"].values():
                pending.setdefault("regime",snapshot["regime"])
            if at.hour>=10 and not b["pending"] and b["note"]=="等待板块与价格确认":
                b["note"] = ("股票扩展时段仅观察" if cfg["pool_id"]=="ashare_core" else
                             "等待 ETF 同刻量样本" if not b["samples"]["etf"] else "等待 ETF 放量与盘口确认")
            if b.get("watch") and picks:
                ref = f'p31:watch:{cfg["account_id"]}:{day}'
                c.execute("INSERT OR REPLACE INTO app_meta(key,value) VALUES(?,?)",(ref,shadow_lab._dump(b["watch"])))
        save(c,cfg,b,b["trades"])


def shadow_step(c,cfg,b,now,quotes,bars,allow):
    # Never roll back a risk exit because an auxiliary comparison failed.
    from copy import deepcopy
    review = deepcopy(b.get("incident"))
    c.execute("SAVEPOINT shadow_step")
    try:
        cycle.check_marks(c,cfg,now,quotes,b["rules"])
        cycle.advance(c,cfg,b,cycle.load(c,cfg),now,quotes,bars,allow)
    except Exception:
        c.execute("ROLLBACK TO shadow_step")
        logging.getLogger(__name__).exception("P31 shadow step failed")
        if review:
            b["incident"] = dict(review,fresh=False,failed=True)
        b["note"] = "影子核验异常，等待下一轮复核"
    finally:
        c.execute("RELEASE shadow_step")


def monitor(cfg):
    """Independent of the expensive scanner, including during memory pressure."""
    from . import intraday
    at = intraday.now()
    with intraday.db() as c:
        old = read(c,cfg)
        if not old or not live(c,cfg,at):
            return
        paths = cycle.load(c,cfg)
        scheduled = evolution.load(c,cycle.mark_key(cfg,str(at.date()),at.strftime("%H:%M")))
        held = set(old["positions"])
        keys = held | set(old["pending"]) | {x["key"] for x in scheduled.values() if "net" not in x}
        for trial in paths.values():
            held.update(trial["positions"])
            keys.update(trial["positions"])
            keys.update(trial["pending"])
        keys = sorted(keys)
    if not keys:
        return
    quotes = feed.live_quotes(keys)
    bars = {}
    if held and old.get("bar_slot")!=at.isoformat()[:16]:
        bars,_ = feed.confirmations(list(old["positions"])+sorted(held-set(old["positions"])),at)
    with intraday.db(True) as c:
        now = intraday.now()
        if not live(c,cfg,now) or now.date()!=at.date():
            return
        b = read(c,cfg)
        if not b:
            return
        if bars and now.minute==at.minute:
            b["bar_slot"] = now.isoformat()[:16]
        else:
            bars = {}
        allow = (bool(book.window(now)) and held_sessions(b["proof"]["day"],str(now.date()))==1
                 and all(book.permitted(cfg["pool_id"],book.asset(k)) for k in b["pending"])
                 and b["rules"]==archive.account_rules(c,cfg["account_id"]))
        count = b["trades"]
        book.advance(b,now,quotes,bars,cfg["revision"],min(cfg["limit"],6),allow)
        cycle.latch(c,cfg,b,now)
        shadow_step(c,cfg,b,now,quotes,bars,allow)
        save(c,cfg,b,count)


@lru_cache(maxsize=4)
def rolling(updated,version="p29"):
    return json.loads((DATA_DIR/version/"rolling.json").read_text(encoding="utf8"))


@lru_cache(maxsize=1)
def continuous(updated):
    data = json.loads((DATA_DIR/"p31"/"continuous.json").read_text(encoding="utf8"))
    if data["research_only"]:
        return data["rules"],data["inputs"],{kind:float(data["continuous"][kind]["net"])
                                              for kind in ("mixed","stock","etf")}


def baseline(rules):
    try:
        report = rolling((DATA_DIR/"p30"/"rolling.json").stat().st_mtime_ns,"p30")
        fees,inputs,net = continuous((DATA_DIR/"p31"/"continuous.json").stat().st_mtime_ns)
        if rules==fees and inputs==report["inputs"]:
            return net
    except (OSError,KeyError,TypeError,ValueError):
        return None


def comparison(rules):
    try:
        data = rolling((DATA_DIR/"p30"/"rolling.json").stat().st_mtime_ns,"p30")
        if data["research_only"] and data["rules"]==rules:
            return {kind:dict(net=float(report["summary"]["net"]),dd=float(report["summary"]["worst_dd"]),
                              paused=int(report["summary"]["pauses"]))
                    for kind,report in data["results"].items()}
    except (OSError,KeyError,TypeError,ValueError,AttributeError):
        return None


def diagnostics(rules):
    # Historical summaries are display-only. An absent or outdated report
    # must not affect scheduling, eligibility or management of open positions.
    try:
        path = DATA_DIR/"p29"/"rolling.json"
        data = rolling(path.stat().st_mtime_ns)
        if data["research_only"] and data["rules"]==rules and "zero_spread" in data["results"]:
            x = data["results"]["mixed"]["summary"]
            volume = data["results"]["volume"]["summary"]
            return dict(start=data["start"],end=data["end"],net=float(x["net"]),
                        pauses=int(x["pauses"]),dd=float(x["worst_dd"]),volume=float(volume["net"]),
                        volume_dd=float(volume["worst_dd"]),volume_pauses=int(volume["pauses"]))
    except (OSError,KeyError,TypeError,ValueError):
        return None


def summary(c,cfg,at):
    b = read(c,cfg)
    if not b:
        return dict(enabled=False,account=cfg["account_id"],initial=book.START)
    book.roll(b,str(at.date()))
    return dict(enabled=b["enabled"], recovery=cycle.recovery(b,str(at.date())),
        horizons=b.get("horizons",{}),regime=b.get("regime"),probation=b.get("probation",0),generation=b.get("generation"),profiles=b.get("profiles",{}),
        samples=b.get("samples",{}),paused=bool(b["pause"] or b["daily_pause"]),
        rolling=diagnostics(b["rules"]),comparison=comparison(b["rules"]),continuous=baseline(b["rules"]),
        account=cfg["account_id"], initial=b["initial"],nav=b["nav"],
        cash=b["cash"], today=round(b["nav"]-b["opening"],2), drawdown=round(100*(1-b["nav"]/b["peak"]),2),
        positions=b["positions"], orders=b["orders"][-8:], pending=len(b["pending"]), trades=b["trades"],
        note=b["pause"] or ("当日亏损暂停" if b["daily_pause"] else b["note"]), stale=b["stale"],
        realized=b.get("realized",{}), watch=len(b.get("watch",{})), intents=list(b["pending"].values()),
        last_check=b["last_check"], last_scan=b["last_scan"], proof=b["proof"])
