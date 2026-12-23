"""Forward-only small-account trial. Independent of the main account's order router."""
from datetime import datetime, timedelta
import json

from . import intraday_market as market, minute_archive as archive, minute_transport as feed
from . import pilot_book as book, precision_rules, precision_lab, minute_feed, shadow_lab
from .trading_calendar import held_sessions, verified_session


def key(cfg):
    return "p28:pilot:"+str(cfg["account_id"])


def read(c, cfg):
    row = c.execute("SELECT value FROM app_meta WHERE key=?", (key(cfg),)).fetchone()
    return json.loads(row[0]) if row else None


def save(c, cfg, b, previous):
    # Serialize ledger and permanent execution receipts in the same SQLite transaction.
    for order in b["orders"]:
        if order["number"]>previous:
            receipt = f'p28:receipt:{cfg["account_id"]}:{order["number"]:09d}'
            c.execute("INSERT INTO app_meta(key,value) VALUES(?,?)",(receipt,shadow_lab._dump(order)))
    c.execute("INSERT OR REPLACE INTO app_meta(key,value) VALUES(?,?)",(key(cfg),shadow_lab._dump(b)))


def eligible(history):
    # Research-only qualification; never change a failed P27 grade to a pass.
    pool = history["pools"]["etf"]
    arms = []
    for name in book.NAMES:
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
    return dict(day=record["day"], seal=record["seal"], version=version, core=core,
                arms=eligible(history), minute=minute["version"])


def configure(account, revision, enabled):
    from . import intraday
    with intraday.db(True) as c:
        cfg = intraday.config(c)
        if cfg["revision"]!=revision or cfg["account_id"]!=account:
            raise ValueError("请核对当前运行账户")
        b = read(c,cfg)
        if enabled:
            if cfg["mode"]!="auto" or not intraday._valid(c,cfg) or cfg["pool_id"]=="ashare_core":
                raise ValueError("请打开工作台并启用含 ETF 的自动模拟模式")
            proof = evidence(c,cfg)
            rules = archive.account_rules(c,account)
            b = b or book.new(intraday.now(),rules)
            if b["rules"]!=rules or b["pause"]:
                raise ValueError(b["pause"] or "费用或风控设置变化，需复核")
            b.update(proof=proof, enabled=True, pending={}, note="等待新交易时段")
        elif b:
            b.update(enabled=False, pending={}, note="已暂停开仓，保留持仓风控")
        if b:
            save(c,cfg,b,b["trades"])


def live(c, cfg, at):
    from . import intraday
    return (cfg["mode"]=="auto" and market.phase(at)=="live" and verified_session(at.date())
            and intraday._valid(c,cfg) and intraday.config(c)["mode"]=="auto")


def choose(b, frame, at):
    stamp = datetime.fromisoformat(frame["stamp"])
    proof = b["proof"]
    if (not b["enabled"] or b["pause"] or b["daily_pause"] or b["stale"]
            or stamp.strftime("%H:%M")<"09:34" or stamp.hour>=10
            or proof["minute"]!=frame["version"] or held_sessions(proof["day"],str(at.date()))!=1
            or not 0 <= (at-stamp).total_seconds() <= 45):
        return []
    # Require independent live breadth in the verified ETF subset too. The
    # discovery feed alone can be delayed and must never authorize a trial.
    live_pct = [100*(q["price"]/q["previous"]-1) for k,q in frame["quotes"].items()
                if k in proof["core"] and market.fresh(q,at) and market.positive(q.get("previous"))]
    if (len(live_pct)<max(5,.8*len(proof["core"])) or sum(live_pct)<=0
            or sum(x>0 for x in live_pct)<.6*len(live_pct)):
        return []
    picks = []
    for k,x in frame["signals"].items():
        q, bar = frame["quotes"].get(k), x.get("bar")
        if (k not in proof["core"] or k in b["positions"] or k in b["touched"]
                or x.get("kind")!="etf" or not x.get("entry") or not x.get("base")
                or not bar or bar["end"]!=(stamp-timedelta(minutes=1)).strftime("%H:%M")
                or not market.fresh(q,at) or not market.positive(q.get("previous"))
                or 100*(q["price"]/q["previous"]-1)<=sum(live_pct)/len(live_pct)
                or x["regime"] not in ("震荡","上行") or x["breadth"]<.6
                or abs(q["price"]/bar["close"]-1)>market.DRIFT):
            continue
        # Same minute on prior live days only. Missing volume history cannot pass the volume arm.
        slot = k+"/"+bar["end"]
        prior = list(b.get("volumes",{}).items())
        levels = [values[slot] for day,values in prior if day<b["day"] and slot in values
                  and held_sessions(day,b["day"])<=precision_rules.WINDOW]
        flags = precision_rules.features(bar["volume"],levels,[])
        arm = next((a for a in ("volume","early") if a in proof["arms"] and flags[a]),None)
        if arm:
            picks.append((x["score"],k,arm))
    return sorted(picks,key=lambda v:(-v[0],v[1]))


def observe(cfg, snapshot):
    from . import intraday
    frame = snapshot["frame"]
    at = intraday.now()
    with intraday.db() as c:
        b = read(c,cfg)
        if (not b or not live(c,cfg,at) or not b["enabled"] or cfg["pool_id"]=="ashare_core"
                or at.hour>=10 or at.minute<34):
            return
        if b["proof"]["day"]!=str(at.date()) and b.get("proof_checked")!=str(at.date()):
            proof = evidence(c,cfg)
        else:
            proof = b["proof"]
    # Supplement the rotating list without adding any symbols to the frozen research basket.
    signals, quotes = dict(frame["signals"]),dict(frame["quotes"])
    if at.hour==9 and at.minute>=34:
        extra = [k for k in proof["core"] if k not in signals and k in snapshot["core_rows"]]
        bars,_ = feed.confirmations(extra,at) if extra else ({}, {})
        quotes.update(feed.live_quotes([k for k in proof["core"] if k not in quotes]))
        if extra:
            for k in extra:
                signals[k] = minute_feed.signal(k,snapshot["core_rows"][k],bars.get(k),
                                                quotes.get(k),snapshot["regime"],intraday.now())
    with intraday.db(True) as c:
        at = intraday.now()
        b = read(c,cfg)
        if (not b or not b["enabled"] or not live(c,cfg,at)
                or at.isoformat()[:16]!=frame["stamp"][:16] or b["last_scan"]>=frame["stamp"]):
            return
        day = str(at.date())
        book.roll(b,day)
        b.update(last_scan=frame["stamp"],proof=proof,proof_checked=day)
        if at.hour<10:
            volumes = b.setdefault("volumes",{})
            today = volumes.setdefault(day,{})
            for k,x in signals.items():
                bar = x.get("bar")
                if bar and k in proof["core"]:
                    today[k+"/"+bar["end"]] = bar["volume"]
            for d in sorted(volumes)[:-precision_rules.WINDOW-1]:
                del volumes[d]
        picks = choose(b,dict(frame,signals=signals,quotes=quotes),at)
        b["note"] = ("等待最新独立验证" if held_sessions(proof["day"],day)!=1 else
                     "等待有效盘口" if not quotes else "等待板块与价格确认")
        if b["rules"]!=archive.account_rules(c,cfg["account_id"]):
            b["pending"].clear()
            b["note"] = "风控设置变化，暂停开仓"
        else:
            for _,k,arm in picks[:max(0,min(cfg["limit"],6)-b["buys"]-len(b["pending"]))]:
                x = signals[k]
                # Raise the stress allowance for wider daily bands. Never size off an
                # optimistic stop fill; a T+1 opening gap can exceed either estimate.
                q = quotes[k]
                if not market.positive(q.get("limit_down")) or not q["limit_down"]<q["price"]:
                    continue
                shock = max(book.STRESS,1-q["limit_down"]/q["price"])
                b["pending"][k] = dict(name=x["name"],arm=arm,signal=at.isoformat(timespec="seconds"),
                    shock=shock,evidence=proof["seal"],
                    ref=quotes[k]["price"],capacity=int(.05*x["bar"]["volume"]),revision=cfg["revision"])
                b["touched"].append(k)
                b["note"] = "已锁定信号，等待后续盘口"
        save(c,cfg,b,b["trades"])


def monitor(cfg):
    """Independent of the expensive scanner, including during memory pressure."""
    from . import intraday
    at = intraday.now()
    with intraday.db() as c:
        old = read(c,cfg)
        if not old or not live(c,cfg,at):
            return
        keys = sorted(set(old["positions"]) | set(old["pending"]))
    if not keys:
        return
    quotes = feed.live_quotes(keys)
    bars = {}
    if old["positions"] and old.get("bar_slot")!=at.isoformat()[:16]:
        bars,_ = feed.confirmations(list(old["positions"]),at)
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
        allow = (cfg["pool_id"]!="ashare_core" and now.hour==9
                 and b["rules"]==archive.account_rules(c,cfg["account_id"]))
        count = b["trades"]
        book.advance(b,now,quotes,bars,cfg["revision"],min(cfg["limit"],6),allow)
        save(c,cfg,b,count)


def summary(c,cfg,at):
    b = read(c,cfg)
    if not b:
        return dict(enabled=False,account=cfg["account_id"],initial=book.START)
    book.roll(b,str(at.date()))
    return dict(enabled=b["enabled"], account=cfg["account_id"], initial=b["initial"], nav=b["nav"],
        cash=b["cash"], today=round(b["nav"]-b["opening"],2), drawdown=round(100*(1-b["nav"]/b["peak"]),2),
        positions=b["positions"], orders=b["orders"][-8:], pending=len(b["pending"]), trades=b["trades"],
        note=b["pause"] or ("当日亏损暂停" if b["daily_pause"] else b["note"]), stale=b["stale"],
        last_check=b["last_check"], last_scan=b["last_scan"], proof=b["proof"])
