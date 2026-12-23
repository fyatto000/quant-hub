"""Append-only P27 reports. No trade, model, or P22-P26 write access."""
from contextlib import closing
from datetime import datetime
import hashlib
import json
from pathlib import Path
import threading

from . import adaptive_lab, minute_archive, minute_book, minute_lab, replay_lab, research_session
from . import precision_forward, precision_history, precision_rules, shadow_lab, system_ops
from .trading_calendar import CST, held_sessions

PREFIX = "p27:precision:"
_LOCK = threading.Lock()


def version(parent):
    modules = (precision_rules, precision_history, precision_forward, minute_lab)
    files = [Path(__file__)] + [Path(x.__file__) for x in modules]
    return shadow_lab._digest([parent["version"],parent["inputs"],
        [hashlib.sha256(p.read_text(encoding="utf8").encode()).hexdigest() for p in files]])


def previous(c, expected):
    old = {}
    rows = {k:[] for k in minute_book.KINDS}
    prior = []
    for key,value in c.execute("SELECT key,value FROM app_meta WHERE key GLOB ? ORDER BY key",(PREFIX+"*",)):
        record = json.loads(value)
        seal = record.pop("seal")
        if (record["version"]!=expected or key!=PREFIX+(record["day"] or "0000-freeze")
                or record["prior"]!=old.get("seal") or shadow_lab._digest(record)!=seal):
            raise ValueError("P27 版本或归档不一致，保留原进度")
        record["seal"] = seal
        old = record
        for kind in rows:
            rows[kind].extend(record["resolved"][kind])
        if record["day"]:
            prior.append((record["day"],record["volumes"]))
            del prior[:-precision_rules.WINDOW]
    return old,rows,prior


def guard():
    if not research_session.present():
        raise ValueError("工作台未连接，暂停 P27")
    research_session.check_memory("precision_research",after_close=True)


def bootstrap():
    with closing(system_ops._connect()) as c:
        if c.execute("SELECT 1 FROM app_meta WHERE key GLOB ?",(PREFIX+"*",)).fetchone():
            return
        if not replay_lab.latest(c):
            return
    run(None)


def run(day):
    with _LOCK:
        return _run(day)


def _run(day):
    guard()
    if day:
        adaptive_lab._check(day)
    with closing(system_ops._connect()) as c:
        parent = replay_lab.latest(c)
        minute = minute_archive.latest(c)
        if not parent or not minute:
            raise ValueError("等待 P25 和 P26 归档")
        v = version(parent)
        old,rows,prior = previous(c,v)
    if (minute["version"]!=minute_archive.version(minute["protocol"])
            or parent["version"]!=replay_lab.version(minute,parent["inputs"])
            or parent["source"]!=minute["seal"]
            or day and (day!=minute["day"] or day!=parent["day"])):
        raise ValueError("P25、P26 归档版本或日期未对齐")
    if old and (not day or day==old["day"]):
        if day and old["source"]!=parent["seal"]:
            raise ValueError("P26 同日来源变化，保留原归档")
        return old["summary"]
    same_freeze = old and not old["day"] and old["source"]==parent["seal"]
    if old and (day<old["day"] or (not same_freeze and parent["prior"]!=old["source"])):
        raise ValueError("禁止倒填或跳过已封存的 P26 研究")
    # Charge both preliminary screening-order experiments per pool as well as all six arms.
    trials = max(old.get("trials",0),parent["trials"]+(len(precision_rules.ARMS)+2)*2)
    flags = old.get("price_flags")
    if old and old["trials"]==trials:
        history = old["summary"]["history"]
    else:
        history = precision_history.evaluate(minute["protocol"],parent["inputs"],trials,guard,flags)
        flags = history.pop("price_flags")
        if parent["inputs"]:
            precision_history.compare_controls(history,parent["history"])
        history["audit_id"] = shadow_lab._digest(flags)[:12]
    frozen = old.get("frozen_at") or datetime.now(CST).isoformat(timespec="seconds")
    if day:
        observations = [values for date,values in prior if held_sessions(date,day)<=precision_rules.WINDOW]
        state = precision_forward.advance(minute,old,observations,guard)
    else:
        state = dict(observed=0,attempts=0,fills=0,open=[],quality={},audit={},volumes={},nav=minute["nav"],
                     resolved={k:[] for k in rows},gaps={k:0 for k in rows})
    for k in rows:
        rows[k].extend(state["resolved"][k])
    record = dict(state,price_flags=flags,version=v,day=day or "",trials=trials,frozen_at=frozen,
                  source=parent["seal"],prior=old.get("seal"))
    lanes = precision_forward.grades(rows,trials,record,history)
    failures = sum(x["status"]=="淘汰" for p in history["pools"].values() for x in p["arms"].values())
    summary = dict(day=day or "",version=v[:12],trials=trials,frozen_at=frozen,history=history,
        lanes=lanes,pending=len(state["open"]),research_only=True,
        today={k:state[k] for k in ("observed","attempts","fills","audit","quality")},
        action=f"历史诊断 {history['bars']:,} 行 · 未通过 {failures} 组 · 仅研究")
    record["summary"] = summary
    record["seal"] = shadow_lab._digest(record)
    guard()
    with closing(system_ops._connect()) as c,c:
        c.execute("BEGIN IMMEDIATE")
        if day:
            adaptive_lab._check(day)
        last = c.execute("SELECT json_extract(value,'$.seal') FROM app_meta WHERE key GLOB ? "
                         "ORDER BY key DESC LIMIT 1",(PREFIX+"*",)).fetchone()
        if ((last[0] if last else None)!=record["prior"] or not research_session.present()
                or replay_lab.latest(c)["seal"]!=parent["seal"] or minute_archive.latest(c)["seal"]!=minute["seal"]):
            raise ValueError("P27 写入前状态变化")
        c.execute("INSERT INTO app_meta(key,value) VALUES(?,?)",
                  (PREFIX+(day or "0000-freeze"),shadow_lab._dump(record)))
    return summary
