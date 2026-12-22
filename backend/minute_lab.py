"""P25 append-only close. No P22–P24 write access or transaction routing."""
from contextlib import closing
import json
import math

from . import adaptive_lab, short_lab, shadow_lab as shadow, system_ops as ops
from . import minute_archive as archive, minute_book as book, minute_validation as validation
from .trading_calendar import held_sessions


def baseline(c,day):
    parent = short_lab.latest(c)
    experts = short_lab.parent._previous(c)
    spec = experts["protocol"]
    seal = parent.pop("seal",None)
    if (parent.get("day")!=day or experts.get("day")!=day or seal!=shadow._digest(parent)
            or parent["source"]!=experts["version"] or shadow._digest(spec)!=parent["source"]
            or parent["version"]!=short_lab.version(parent["source"])
            or spec["rules"]!=archive.account_rules(c,spec["account"])):
        raise ValueError("等待同日 P24、账户和费用核验")
    nav = {k:parent["states"][pool]["books"]["PRISM"]["nav"]
           for k,pool in zip(book.KINDS,("ashare_core","etf_core"))}
    if not all(math.isfinite(x) and x>0 for x in nav.values()):
        raise ValueError("原执行基准净值无效")
    protocol = dict(account=spec["account"],rules=spec["rules"],p24=parent["version"],
                    core=sorted({x for pool in spec["pools"].values() for x in pool}))
    return protocol,nav,parent["trials"]+len(book.ARMS)*len(book.KINDS)


def history(c,v):
    rows = {k:[] for k in book.KINDS}
    prior = None
    for key,value in c.execute("SELECT key,value FROM app_meta WHERE key GLOB ? ORDER BY key",
                               (archive.PREFIX+"*",)):
        r = json.loads(value)
        seal = r.pop("seal")
        if (r["version"]!=v or r["prior"]!=prior or key!=archive.PREFIX+r["day"]
                or shadow._digest(r)!=seal):
            raise ValueError("P25 版本或归档链不一致，已保留已有记录")
        prior = seal
        for k in rows:
            rows[k].extend(r["resolved"][k])
    return rows


def settle(old, today, nav, rules):
    day = today["day"]
    baskets = old.get("open",[])+[today]
    missing_day = old and held_sessions(old["day"],day)>1
    pending,closed = [],[]
    resolved = {k:[] for k in book.KINDS}
    for b in baskets:
        for p in b["experiments"]:
            if "qty" not in p:
                p["miss"] = True
        if not b["experiments"] and not any(b["measured"].values()):
            continue
        age = held_sessions(b["day"],day)
        if b is not today and (missing_day or any(
                "qty" in p and len(p["sales"])<2 and p.get("marked")!=day for p in b["experiments"])):
            b["gap"] = True
        pairs = {k:book.summarize(b,k,rules) for k in book.KINDS} if age>=5 else {}
        # Never jump an unresolved earlier cohort, or change chronological boundaries later.
        if pending or not pairs or None in pairs.values():
            pending.append(b)
            continue
        closed.append(b)
        for k,results in pairs.items():
            if b["measured"][k] or results["base"]["attempts"]:
                resolved[k].append(dict(day=b["day"],end=day,regime=b.get("regime","待核"),
                    gap=bool(b.get("gap") or age!=5 or not b["measured"][k]),
                    benchmark=nav[k]/b["start_nav"][k]-1,**results))
    return pending,closed,resolved


def run(day):
    adaptive_lab._check(day)
    with closing(ops._connect()) as c:
        old = archive.latest(c)
        if old.get("day")==day:
            return old["summary"]
        if old.get("day","")>day:
            raise ValueError("禁止倒填分钟研究")
        spec,nav,trials = baseline(c,day)
        v = archive.version(spec)
        rows = history(c,v)
    trials = max(trials,old.get("trials",0))
    today = book.start(day)
    today["start_nav"] = old.get("nav",nav)
    seals = []
    for frame,seal in archive.frames(day,v):
        if not old:
            raise ValueError("没有前一日冻结方案")
        book.step(old["open"]+[today],today,frame,spec["rules"])
        seals.append(seal)
    pending,closed,resolved = settle(old,today,nav,spec["rules"])
    models,ready = {},[]
    for k in book.KINDS:
        rows[k].extend(resolved[k])
        gap = any(r["gap"] for r in rows[k]) or any(b.get("gap") or
              held_sessions(b["day"],day)>=5 for b in pending)
        models[k] = {arm:validation.grade(rows[k],arm,trials,gap) for arm in book.ARMS}
        ready.extend(k+"/"+a for a,m in models[k].items() if m["ready"])
    coverage = {k:today[k] for k in ("ticks","minutes","peak_coverage","candidates","verified",
                                     "rejected","scopes","measured")}
    coverage["attempts"] = len(today["experiments"])
    coverage["filled"] = sum("qty" in p for p in today["experiments"])
    summary = dict(day=day,version=v[:12],trials=trials,models=models,ready=ready,research_only=True,
        pending=len(pending),days={k:len(rows[k]) for k in rows},today=coverage,
        action=(f"分时核验 {today['minutes']} 分钟 · 待结算 {len(pending)} 组" if today["minutes"]
                else "已冻结 · 等待下一交易日分钟采样" if not seals else "已记录行情 · 缺少可验证分时"))
    record = dict(day=day,version=v,protocol=spec,trials=trials,nav=nav,open=pending,closed=closed,
                  resolved=resolved,summary=summary,tape=shadow._digest(seals),prior=old.get("seal"))
    record["seal"] = shadow._digest(record)
    with closing(ops._connect()) as c,c:
        c.execute("BEGIN IMMEDIATE")
        adaptive_lab._check(day)
        if archive.latest(c).get("seal")!=record["prior"] or baseline(c,day)[:2]!=(spec,nav):
            raise ValueError("分钟研究基准已更新")
        c.execute("INSERT INTO app_meta(key,value) VALUES(?,?)",(archive.PREFIX+day,shadow._dump(record)))
    return summary
