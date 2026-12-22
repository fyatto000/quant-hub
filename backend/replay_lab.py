"""P26 isolated history screen and prospective diagnostics. Never produces orders."""
from contextlib import closing
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
import threading

from . import adaptive_lab, minute_archive as archive, minute_book as book
from . import replay_forward, replay_history, replay_rules, research_session, shadow_lab as shadow
from . import system_ops as ops
from .trading_calendar import CST

PREFIX = "p26:replay:"
_LOCK = threading.Lock()


def version(parent,inputs):
    files = [Path(__file__)]+[Path(m.__file__) for m in (replay_history,replay_rules,replay_forward)]
    return shadow._digest([parent["version"],inputs,
        [hashlib.sha256(p.read_text(encoding="utf8").encode()).hexdigest() for p in files]])


def latest(c):
    row = c.execute("SELECT value FROM app_meta WHERE key GLOB ? ORDER BY key DESC LIMIT 1",
                    (PREFIX+"*",)).fetchone()
    if not row:
        return {}
    r = json.loads(row[0])
    seal = r.pop("seal")
    if shadow._digest(r)!=seal:
        raise ValueError("P26 研究归档校验失败")
    r["seal"] = seal
    return r


def guard():
    if not research_session.present():
        raise ValueError("工作台已关闭，暂停 P26 研究")
    research_session.check_memory("replay_research",after_close=True)


def report(record):
    lanes = {}
    for k,lane in record["lanes"].items():
        recent = lane["recent"]
        metrics = {}
        for arm in replay_rules.ARMS:
            rows = [x["arms"][arm] for x in recent]
            metrics[arm] = dict(net=100*(math.prod(1+x["net"] for x in rows)-1) if rows else None,
                stress=100*(math.prod(1+x["stress"] for x in rows)-1) if rows else None,
                invested=sum(x["fills"]>0 for x in rows),
                wins=sum(r["arms"][arm]["net"]>r["arms"]["base"]["net"] for r in recent),
                locked=sum(x["locked"] for x in rows),fills=sum(x["fills"] for x in rows))
        lanes[k] = dict(count=lane["count"],gaps=lane["gaps"],arms=metrics)
    h = record["history"]
    eliminated = sum(x["status"]=="淘汰" for p in h["pools"].values() for x in p["arms"].values())
    action = (f"历史初筛 {h['bars']:,} 行 · 淘汰 {eliminated} 组 · 仅研究" if h["bars"]
              else "历史缓存未就绪 · 仅记录独立前瞻")
    return dict(day=record["day"],version=record["version"][:12],trials=record["trials"],
                frozen_at=record["frozen_at"],history=h,lanes=lanes,action=action,research_only=True)


def bootstrap():
    """One off-hours attempt per process. Never modify yesterday's pipeline or count old signals."""
    guard()
    with closing(ops._connect()) as c:
        if latest(c) or not archive.latest(c):
            return
    run(None)


def run(day):
    with _LOCK:
        return _run(day)


def _run(day):
    guard()
    if day:
        adaptive_lab._check(day)
    with closing(ops._connect()) as c:
        parent,old = archive.latest(c),latest(c)
    if not parent or (day and parent["day"]!=day):
        raise ValueError("等待 P25 当日归档")
    if parent["version"]!=archive.version(parent["protocol"]):
        raise ValueError("P25 版本已变，保留原研究")
    if old and (not day or old["day"]==day):
        return old["summary"]
    if old and day<old["day"]:
        raise ValueError("禁止回填旧前瞻")
    # Freeze the exact input digest list and cost model once. Do not re-select on repeated closes.
    spec = parent["protocol"]
    inputs = old.get("inputs") or replay_history.manifest(spec["core"])
    v = version(parent,inputs)
    if old and old["version"]!=version(parent,old["inputs"]):
        raise ValueError("P26 版本已变，保留旧账本")
    trials = max(old.get("trials",0),parent["trials"]+6+2*len(replay_rules.ARMS))
    if old:
        history = (old["history"] if old["inputs"]==inputs and old["trials"]==trials
                   else replay_history.evaluate(spec,inputs,trials,guard))
        with closing(ops._connect()) as c:
            lanes = replay_forward.advance(c,parent,old,guard)
    else:
        history = replay_history.evaluate(spec,inputs,trials,guard)
        lanes = {k:dict(count=0,gaps=0,through="",recent=[]) for k in book.KINDS}
    guard()
    frozen = old.get("frozen_at") or datetime.now(CST).isoformat(timespec="seconds")
    record = dict(version=v,day=day or "",frozen_at=frozen,inputs=inputs,source=parent["seal"],
                  trials=trials,lanes=lanes,prior=old.get("seal"),history=history)
    record["summary"] = report(record)
    record["seal"] = shadow._digest(record)
    with closing(ops._connect()) as c,c:
        c.execute("BEGIN IMMEDIATE")
        if day:
            adaptive_lab._check(day)
        if (not research_session.present() or latest(c).get("seal")!=record["prior"]
                or archive.latest(c)["seal"]!=parent["seal"]):
            raise ValueError("工作台或研究快照已变化")
        c.execute("INSERT INTO app_meta(key,value) VALUES(?,?)",
                  (PREFIX+(day or "0000-freeze"),shadow._dump(record)))
    return record["summary"]
