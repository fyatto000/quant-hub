"""Forward-only, paired P20 shadow portfolios. Never writes orders or changes P17."""
from contextlib import closing
from dataclasses import asdict
from datetime import datetime
import json
import math

import pandas as pd

from . import adaptive_signals, market_quality, quant_universe as universe, research_session
from . import shadow_lab as shadow, system_ops as ops, strategy_lab as lab
from .bar_quality import validate
from .fundamentals_store import observed_industries, sync_pool_fundamentals
from .research_history import load_history
from .trading_calendar import CST, is_session, CLOSURES

VERSION = "p20-v1"
POOLS = ("ashare_core", "etf_core")
MODELS = ("reference", "candidate")
PREFIX = VERSION + ":forward:"


def _check(day):
    now = datetime.now(CST)
    if (not research_session.present() or day != str(now.date()) or now.hour*60+now.minute < 910
            or not is_session(now.date()) or now.year not in CLOSURES):
        raise ValueError("前瞻研究仅在已核实的当日收盘后、工作台在线时记录")


def _load(day, spec):
    equities = load_history("ashare_peer")
    keys = spec["etf_core"]
    meta = universe._load_meta()
    cutoff = datetime.fromisoformat(day+"T15:10:00+08:00").timestamp()
    fresh = all(cutoff <= (meta.get(k, {}).get("updated_ts") or 0) <= datetime.now(CST).timestamp()
                and meta[k].get("source") in ("fetched","parquet_cache") for k in keys)
    funds = universe.read_parquet_frames(keys, min_bars=320) if fresh else {}
    if set(funds) != set(keys) or any(str(f.date.iloc[-1])[:10] != day for f in funds.values()):
        funds, meta, errors = universe.load_pool_frames("etf_core", lookback_days=480, force_refresh=True)
        if errors or set(funds) != set(keys) or any(meta[k]["source"] != "fetched" for k in keys):
            raise ValueError("ETF 收盘行情未齐或回退，未缩减标的池")
    market_quality.require_uncontested(keys, day)
    for df in funds.values():
        validate(df)
        if df.attrs.get("fallback_bar") or str(df.date.iloc[-1])[:10] != day or len(df) < 320:
            raise ValueError("ETF 历史不足或未更新至收盘")
    return {"ashare_core":{k:equities[k] for k in spec["ashare_core"]},
            "etf_core":{k:funds[k] for k in keys}}


def _industry(day):
    keys = shadow._universe()["ashare_peer"]
    # Refresh on a shorter cadence than the maximum industry age. Never extend risk flags.
    dates = pd.DatetimeIndex([day])
    def observed(days=30):
        return observed_industries(keys, dates, asof=datetime.now(CST), days=days).get(dates[-1], {})
    missing = sorted(set(keys) - observed(7).keys())
    if missing:
        sync_pool_fundamentals(symbols=missing, force_refresh=True, require_industry=True)
    return dict(mapped=len(observed()), total=len(keys), requested=len(missing))


def _new(day, spec, factors):
    books = {k:{m:dict(horizon=5, cycle=None, settled=0,
                       accounts={mode:asdict(shadow.risk._Account()) for mode in shadow.MODES})
                for m in MODELS} for k in POOLS}
    protocol = dict(pool=spec, factors=[shadow._identity(f) for f in factors], version=VERSION)
    return dict(start=day, spec=protocol, fingerprint=shadow._digest(protocol), books=books,
                asof=None, peak=1., worst=0., managed=1., rounds=[], selected="reference", changes=[], diagnostics={})


def _nav(state, model, mode="guard"):
    # Equal initial capital. No rebalancing between the stock and fund allocations.
    return sum(group[model]["accounts"][mode]["nav"] for group in state["books"].values())/len(POOLS)


def _decision(state, day):
    """Only promote inside the shadow portfolio. Count non-overlapping settled pairs."""
    rows = state["rounds"]
    current = state["selected"]
    n = len(rows)
    if n < 12:
        return
    recent = rows[-12:]
    gaps = [r["candidate"]-r["reference"] for r in recent]
    if current == "reference":
        wealth = {k:math.prod(1 + r[k] for r in recent) for k in (*MODELS, "stress")}
        eligible = (sum(g > 0 for g in gaps) >= 8 and wealth["candidate"] > max(1.,wealth["reference"]) and
                    wealth["stress"] > 1. and state["worst"] >= -.10
                    and sum(r["invested"] for r in recent) >= 8
                    and n - state.get("last_change", 0) >= 12)
        if not eligible:
            return
        reason = "12 期前瞻对照达标，影子组合切换至候选"
    elif state["worst"] < -.10 or (max(gaps[-3:]) < 0 and sum(gaps[-3:]) < -.03):
        reason = "回撤或近期相对表现触线，影子组合退回基准"
    else:
        return
    state["last_change"] = n
    state["selected"] = "candidate" if current == "reference" else "reference"
    state["changes"].append(dict(day=day, reason=reason))


def _mark(state, frames, day, *, decision=_decision, observe=None):
    if not state["asof"]:
        return []
    data = {s:df.assign(date=pd.to_datetime(df.date).dt.normalize()).set_index("date")
            for group in frames.values() for s,df in group.items()}
    if any(pd.Timestamp(state["asof"]) not in d.index for d in data.values()):
        raise ValueError("缺少上次前瞻结算基准日")
    events = []
    for dt in pd.date_range(state["asof"],day)[1:]:
        if not is_session(dt.date()):
            continue
        if dt.year not in CLOSURES or any(dt not in f.index for f in data.values()):
            raise ValueError(f"{dt.date()} 前瞻行情或日历不齐，未跨日跳算")
        stamp = str(dt.date())
        # Rebase the selected track at each close. Selection changes only after both books close.
        selected = state["selected"]
        previous = _nav(state, selected)
        for pool, group in state["books"].items():
            for model, book in group.items():
                if book["cycle"]:
                    event = shadow._mark(book, data, stamp)
                    events.append(dict(pool=pool, model=model, **event))
                    if "returns" in event and model == "candidate" and event.get("invested"):
                        state["invested"] = True
        state["managed"] *= _nav(state, selected)/previous
        nav = _nav(state,"candidate")
        if observe:
            observe(state, stamp, nav)
        state["peak"] = max(state["peak"], nav)
        state["worst"] = min(state["worst"], nav/state["peak"]-1)
        if state.get("initial") and not any(b["cycle"] for g in state["books"].values() for b in g.values()):
            init = state.pop("initial")
            state["rounds"].append(dict(day=stamp, invested=state.pop("invested",False),
                reference=_nav(state,"reference")/init["reference"]-1,
                candidate=nav/init["candidate"]-1,
                stress=_nav(state,"candidate","stress")/init["stress"]-1))
            decision(state, stamp)
    return events


def _freeze(state, frames, factors, day):
    if state.get("initial"):
        return
    if any(t.year not in CLOSURES for t in shadow.future_sessions(day,6)):
        state["paused"] = "跨出已核实交易日历，暂不冻结下一期"
        state["diagnostics"] = {}
        return
    state.pop("paused", None)
    state["initial"] = dict(reference=_nav(state,"reference"), candidate=_nav(state,"candidate"),
                            stress=_nav(state,"candidate","stress"))
    dd = 1 - state["initial"]["candidate"]/state["peak"]
    for pool in POOLS:
        _check(day)
        base, challenger, info = adaptive_signals.generate(frames[pool], factors, day, pool=="etf_core")
        if dd >= .05:
            challenger["risk"]["cap"] *= .25 if dd >= .08 else .5
            info["reason"] += " · 组合回撤收紧"
        for model, snap in zip(MODELS, (base, challenger)):
            book = state["books"][pool][model]
            shadow._freeze(book, snap)
            info[model] = round(book["cycle"]["plans"]["guard"]["target"]*100, 2)
        state["diagnostics"][pool] = dict(info, signal=day)


def _summary(state, industry):
    n = len(state["rounds"])
    status = "影子候选" if state["selected"]=="candidate" else "影子基准"
    return dict(day=state["asof"], start=state["start"], version=VERSION, research_only=True,
                samples=n, selected=status, managed=round(100*(state["managed"]-1),3), latest=state["changes"][-1] if state["changes"] else None,
                industry=industry, pools=state["diagnostics"], drawdown=round(100*state["worst"],3),
                returns={m:round(100*(_nav(state,m)-1),3) for m in MODELS},
                action=state.get("paused") or f"股票 30 + ETF 20 · 前瞻已结算 {n} 期 · {status} · 仅研究")


def run(day):
    _check(day)
    if not lab._LOCK.acquire(blocking=False):
        raise ValueError("已有策略实验正在进行")
    try:
        with closing(ops._connect()) as c:
            last = c.execute("SELECT key,value FROM app_meta WHERE key GLOB ? ORDER BY key DESC LIMIT 1",
                             (PREFIX+"*",)).fetchone()
        if last and last[0] > PREFIX+day:
            raise ValueError("前瞻账本日期倒序")
        if last and last[0] == PREFIX+day:
            return json.loads(last[1])["summary"]
        spec = {p:[universe.parse_symbol(s).canonical_key for s in universe.get_pool_symbols(p)] for p in POOLS}
        if last:
            state = json.loads(last[1])["state"]
            frozen = state["spec"]
            if (frozen["version"] != VERSION or spec != frozen["pool"]
                    or shadow._digest(frozen) != state["fingerprint"]):
                raise ValueError("前瞻协议或标的池变化，保留旧记录")
            library = {f["id"]:f for f in shadow.list_factors()}
            factors = [library.get(f["id"]) for f in frozen["factors"]]
            if not all(factors) or [shadow._identity(f) for f in factors] != frozen["factors"]:
                raise ValueError("前瞻因子版本变化")
        else:
            factors = shadow.list_factors(status="active")
            if not factors:
                raise ValueError("没有活跃因子")
            state = _new(day, spec, factors)
        frames = _load(day,spec)
        _check(day)
        industry = _industry(day)
        events = _mark(state, frames, day)
        _freeze(state, frames, factors, day)
        state["asof"] = day
        summary = _summary(state, industry)
        value = shadow._dump(dict(state=state, summary=summary, events=events))
        with closing(ops._connect()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            _check(day)
            c.execute("INSERT INTO app_meta(key,value) VALUES(?,?)", (PREFIX+day,value))
        return summary
    finally:
        lab._LOCK.release()
