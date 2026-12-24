"""P31 continuous paper comparisons and audited recovery. Never routes a main order."""
from datetime import datetime
import json

from . import intraday_market as market, pilot_book as book, pilot_evolution as evo
from . import minute_book, performance, shadow_lab
from .trading_calendar import held_sessions, verified_session

RECOVERY_DAYS = 5
KINDS = ("stock","etf")


def root(cfg):
    return f'p31:{cfg["account_id"]}:'


def version(b,cfg):
    return shadow_lab._digest(["cycle-v1",cfg["pool_id"],cfg["limit"],
                               *[evo.scope(b,k) for k in KINDS]])


def journal(c,cfg,event,at,info):
    ref = root(cfg)+"audit:"+at.isoformat()+":"+event
    c.execute("INSERT INTO app_meta(key,value) VALUES(?,?)",(ref,shadow_lab._dump(info)))


def latch(c,cfg,b,at):
    if b.get("incident") and "回撤" in b["pause"]:
        b["incident"]["drawdown"] = True
    if not b["pause"] or b.get("incident"):
        return
    record = dict(at=at.isoformat(),reason=b["pause"],nav=b["nav"],peak=b["peak"],
                  streak=b["streak"],trades=b["trades"],orders=b["orders"][-6:])
    journal(c,cfg,"pause",at,record)
    b["incident"] = dict(at=record["at"],id=shadow_lab._digest(record),reason=b["pause"])
    b["pending"].clear()


def recovery(b,day):
    incident = b.get("incident")
    if not incident:
        return {}
    blocked = ""
    rows = incident.get("results",[])
    days = len({x["entry"][:10] for x in rows})
    gains = [x["stress_cash"] for x in rows]
    pnl = round(sum(gains),2)
    floor = b["peak"]*(1-min(book.DD_STOP,b["rules"]["drawdown_pause_pct"]/100))
    if b["nav"]<=floor or "回撤" in incident["reason"] or incident.get("drawdown"):
        blocked = "回撤保护未解除，禁止恢复"
    elif b["positions"] or b["pending"] or b["stale"] or b["daily_pause"]:
        blocked = "等待原仓位结清和风险核验"
    elif not b["enabled"]:
        blocked = "请先恢复影子观察"
    elif any(x["entry"]<incident["at"] or x["exit"]<x["entry"] or x["exit"][:10]>day for x in rows):
        blocked = "影子时间线异常，禁止恢复"
    elif days<RECOVERY_DAYS or len({x["key"] for x in rows})<2:
        blocked = "等待暂停后的多标的完整周期"
    elif pnl<=max(0,max(gains)) or any(x["pnl"]<0 for x in rows[-2:]):
        blocked = "双倍费用或近期表现未通过"
    elif incident.get("busy") or incident.get("failed"):
        blocked = "等待影子结清或新一轮复核"
    elif not rows or held_sessions(rows[-1]["exit"][:10],day)>2:
        blocked = "等待近期影子结果"
    elif not incident.get("fresh") or incident.get("last_day")!=day:
        blocked = "等待今日有效行情"
    token = shadow_lab._digest([incident,b["nav"],b["peak"],b["trades"],day,b["last_scan"]]) if not blocked else None
    return dict(days=days,target=RECOVERY_DAYS,after_cost=pnl,reason=incident["reason"],
                since=incident["at"],message=blocked or "已满足复核条件，等待人工确认",token=token)


def resume(account,revision,token):
    """A toggle, restart, stale confirmation or missing proof can never clear a fuse."""
    from . import intraday, pilot_lab
    with intraday.db(True) as c:
        cfg = intraday.config(c)
        if (cfg["revision"]!=revision or cfg["account_id"]!=account or cfg["mode"]!="auto"
                or not intraday._valid(c,cfg)):
            raise ValueError("运行设置已变化，请刷新")
        b = pilot_lab.read(c,cfg)
        at = intraday.now()
        day = str(at.date())
        if (not b or not b["pause"] or not token or recovery(b,day).get("token")!=token
                or not verified_session(at.date()) or b["day"]!=day):
            raise ValueError("复核未满足或已过期，请重新查看独立账户")
        proof = pilot_lab.evidence(c,cfg)
        if (proof["seal"]!=b["proof"]["seal"] or held_sessions(proof["day"],day)!=1
                or b["incident"].get("version")!=version(b,cfg)
                or b["rules"]!=pilot_lab.archive.account_rules(c,account)
                or not pilot_lab.live(c,cfg,at)
                or not 0<=(at-datetime.fromisoformat(b["last_scan"])).total_seconds()<=90):
            raise ValueError("需在交易时段使用最新行情、费用及冻结验证记录复核")
        journal(c,cfg,"resume",at,dict(review=b.pop("incident"),nav=b["nav"],peak=b["peak"],
                                       revision=revision,streak=b["streak"],proof=proof["seal"]))
        b.update(streak=0,pause="",pending={},probation=3,note="复核通过，前三次平仓期间限一仓")
        pilot_lab.save(c,cfg,b,b["trades"])


def progress(c,cfg,b,day):
    """Summarize retained outcomes without rewriting a frozen ledger."""
    summary = {}
    prefix = root(cfg)+"marks:"
    for value, in c.execute("SELECT value FROM app_meta WHERE key>=? AND key<? ORDER BY key DESC LIMIT 600",
                            (prefix,prefix+day)):
        for x in json.loads(value).values():
            if "net" in x:
                stat = summary.setdefault(str(x["age"]),dict(count=0,net=0.))
                stat["count"] += 1
                stat["net"] = round(stat["net"]+x["net"],2)
    b["horizons"] = summary


def profiles(c,cfg,b,day):
    result = {}
    progress(c,cfg,b,day)
    for kind in KINDS:
        prefix = root(cfg)+"closed:"+version(b,cfg)+":"+kind+":"
        rows = c.execute("SELECT value FROM app_meta WHERE key>=? AND key<? ORDER BY key DESC LIMIT 120",
                         (prefix,prefix+day))
        history = []
        for value, in rows:
            r = json.loads(value)
            if r["settled"]<day:
                history.append(r)
        profile = evo.select(kind,history)
        profile["regimes"] = {}
        for regime in ("上行","震荡"):
            group = [dict(paths={label:x for label,x in r["paths"].items()
                                 if x.get("regime")==regime}) for r in history]
            profile["regimes"][regime] = evo.select(kind,group)
        profile.update(day=day,scope=version(b,cfg),settled_days=len(history),
                       legacy_days=b.get("p30_profiles",{}).get(kind,{}).get("days",0))
        result[kind] = profile
    return result


def path_key(cfg):
    return root(cfg)+"tracks"


def load(c,cfg):
    return evo.load(c,path_key(cfg))


def update_paths(c,cfg,b,at,picks,signals,quotes,regime):
    """Independent continuous cash books, each evaluated with the actual execution engine."""
    from .pilot_lab import queue
    today = str(at.date())
    paths = load(c,cfg)
    v = version(b,cfg)
    b["regime"] = regime
    result = []
    for kind in KINDS:
        if not book.permitted(cfg["pool_id"],kind):
            continue
        pool = [p for p in picks if book.asset(p[1])==kind]
        if kind=="stock":
            # Extended stock research stays in P30's observation track, never authorizes cash.
            if book.window(at)!="09:34":
                result.extend(pool)  # queue() records the observation without opening a position.
                continue
            pool = [p for p in pool if p[2]=="reclaim"]
        groups = evo.targets(kind,pool,signals)
        profile = b["profiles"][kind]
        selected = profile["policy"]
        if profile.get("regimes",{}).get(regime,{}).get("policy")!=selected:
            selected = "base"
        profile["active"] = selected
        result.extend(pool if selected=="base" else groups[selected][:1])
        for arm,items in groups.items():
            label = kind+"/"+arm
            trial = paths.get(label)
            if trial and (trial["version"]!=v or trial["pause"]):
                if trial["positions"] or trial["day"]==today:
                    continue
                journal(c,cfg,"shadow-end-"+label,at,dict(nav=trial["nav"],reason=trial["pause"],
                                                           origin=trial["version"],trades=trial["trades"]))
                trial = None
            if not trial:
                trial = start(at,b,v)
                paths[label] = trial
            book.roll(trial,today)
            trial.update(proof=b["proof"],profiles=b["profiles"])
            queue(trial,cfg,at,items if arm=="base" else items[:1],signals,quotes)
            tag(trial,regime,arm)
    result.sort(key=lambda p:(-p[0],p[1]))
    incident = b.get("incident")
    if incident:
        if b["positions"] or b["pending"] or b["stale"] or b["daily_pause"]:
            incident["fresh"] = False
            evo.store(c,path_key(cfg),paths)
            return result
        trial = paths.get("recovery")
        if trial and (trial["version"]!=v or trial["pause"] or trial.get("incident")!=incident["id"]):
            if trial["positions"] or trial["day"]==today:
                incident["failed"] = True
                evo.store(c,path_key(cfg),paths)
                return result
            journal(c,cfg,"recovery-end",at,dict(nav=trial["nav"],reason=trial["pause"],incident=incident))
            trial = None
        if not trial:
            trial = start(at,b,v)
            paths["recovery"] = trial
            trial.update(incident=incident["id"],probation=3,cash=b["cash"],nav=b["nav"],
                         opening=b["nav"],peak=b["peak"],initial=b["initial"])
            incident.update(results=[],version=v,failed=False)
        book.roll(trial,today)
        trial.update(proof=b["proof"],profiles=b["profiles"])
        required = {x["key"] for x in incident["results"][-5:]}
        incident.update(last_day=today,fresh=bool(required) and all(
            market.fresh(quotes.get(k),at) and market.positive(quotes[k].get("bid"))
            and market.positive(quotes[k].get("ask")) for k in required))
        # Stop adding shadow positions as soon as there is a reviewable sample.
        incident["busy"] = False
        if not recovery(b,today).get("token"):
            queue(trial,cfg,at,result,signals,quotes)
            tag(trial,regime,"recovery")
        incident["busy"] = bool(trial["positions"] or trial["pending"])
    elif "recovery" in paths and not paths["recovery"]["positions"]:
        del paths["recovery"]
    evo.store(c,path_key(cfg),paths)
    return result


def start(at,b,v):
    trial = book.new(at,b["rules"])
    trial.update(enabled=True,generation=31,version=v,cycles={},max_dd=0.)
    return trial


def tag(trial,regime,arm):
    for item in trial["pending"].values():
        item.setdefault("regime",regime)
        item["policy"] = arm


def record_fill(trial,o):
    cycles = trial["cycles"]
    k = o["symbol"]
    costs = o["fee"]+o["tax"]+o["gross"]*trial["rules"]["slippage_bps"]/10000
    if o["side"]=="buy":
        cycles[k] = dict(key=k,entry=o["entry"],cost=o["amount"],qty=o["qty"],signal=o["signal"],
                         arm=o["arm"],window=o["window"],regime=o.get("regime"),extra=costs,pnl=0.,marks={})
        return
    x = cycles[k]
    x["extra"] += costs
    x["pnl"] = round(x["pnl"]+o["pnl"],2)
    if k in trial["positions"]:
        return
    cycles.pop(k)
    x.update(exit=o["stamp"],why=o["reason"],stress_cash=round(x["pnl"]-x["extra"],2),
             net=round(10000*x["pnl"]/x["cost"],3),stress=round(10000*(x["pnl"]-x["extra"])/x["cost"],3),
             peak=o["peak_pct"],trough=o["trough_pct"],overnight=o["overnight"])
    return x


def mark_key(cfg,day,slot):
    return root(cfg)+"marks:"+day+":"+slot


def schedule_marks(c,cfg,label,x):
    from datetime import timedelta
    cursor = datetime.fromisoformat(x["entry"]).date()
    # Queue counterfactual exits at the same clock, even if the real trial sells early.
    for age in range(1,6):
        cursor += timedelta(days=1)
        for _ in range(30):
            if verified_session(cursor):
                break
            cursor += timedelta(days=1)
        else:
            return
        if age not in (1,3,5):
            continue
        ref = mark_key(cfg,str(cursor),x["entry"][11:16])
        items = evo.load(c,ref)
        items[label+"/"+x["key"]] = dict(key=x["key"],age=age,entry=x["entry"],qty=x["qty"],cost=x["cost"])
        evo.store(c,ref,items)


def check_marks(c,cfg,at,quotes,rules):
    ref = mark_key(cfg,str(at.date()),at.strftime("%H:%M"))
    items = evo.load(c,ref)
    changed = False
    for x in items.values():
        q = quotes.get(x["key"])
        if ("net" in x or held_sessions(x["entry"][:10],str(at.date()))!=x["age"]
                or not minute_book.after(q,x["entry"],at,"bid",x["qty"])
                or q["quoted_at"][:16]!=at.isoformat()[:16]):
            continue
        proceeds = performance.sell_amounts(q["bid"],x["qty"],rules,book.asset(x["key"])=="etf")[-1]
        x.update(net=round(proceeds-x["cost"],2),stamp=q["quoted_at"])
        changed = True
    if changed:
        evo.store(c,ref,items)


def persist_closed(c,cfg,trial,label,x):
    key = root(cfg)+"history:"+label+":"+x["entry"]+":"+x["key"]
    c.execute("INSERT INTO app_meta(key,value) VALUES(?,?)",(key,shadow_lab._dump(x)))
    if label=="recovery":
        return
    kind,arm = label.split("/")
    ref = root(cfg)+"closed:"+trial["version"]+":"+kind+":"+x["entry"][:10]
    day = evo.load(c,ref) or dict(paths={})
    day["paths"].setdefault(x["window"]+"/"+arm,x)
    day["settled"] = x["exit"][:10]
    evo.store(c,ref,day)


def advance(c,cfg,b,paths,at,quotes,bars,allow):
    day = str(at.date())
    v = version(b,cfg)
    for label,t in paths.items():
        if not t["positions"] and not t["pending"]:
            continue
        for k,x in list(t["cycles"].items()):
            age = held_sessions(x["entry"][:10],day)
            q = quotes.get(k)
            if (age in (1,3,5) and str(age) not in x["marks"] and at.strftime("%H:%M")==x["entry"][11:16]
                    and minute_book.after(q,x["entry"],at,"bid",x["qty"])):
                proceeds = performance.sell_amounts(q["bid"],x["qty"],t["rules"],book.asset(k)=="etf")[-1]
                x["marks"][str(age)] = round(proceeds-x["cost"],2)
        count = t["trades"]
        book.advance(t,at,quotes,bars,cfg["revision"],min(cfg["limit"],6),
                     allow and t["version"]==v and b["enabled"])
        t["max_dd"] = max(t["max_dd"],round(100*(1-t["nav"]/t["peak"]),3))
        for o in t["orders"]:
            if o["number"]<=count:
                continue
            closed = record_fill(t,o)
            if o["side"]=="buy":
                schedule_marks(c,cfg,label,t["cycles"][o["symbol"]])
            if closed:
                persist_closed(c,cfg,t,label,closed)
                if label=="recovery" and b.get("incident",{}).get("id")==t["incident"]:
                    b["incident"].setdefault("results",[]).append(closed)
        if label=="recovery" and b.get("incident"):
            b["incident"].update(busy=bool(t["positions"] or t["pending"]),failed=bool(t["pause"]))
    if paths:
        evo.store(c,path_key(cfg),paths)
