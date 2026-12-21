"""Paired P22 paper research. Only writes to its own append-only app_meta namespace."""
from contextlib import closing
from dataclasses import asdict
import json

import pandas as pd

from . import adaptive_lab as lab, forward_versions, portfolio_risk, profit_signals as signals
from . import research_session, shadow_lab as shadow, strategy_lab, system_ops as ops
from .trading_calendar import CLOSURES, future_sessions, verified_session

PREFIX = "p22:paired:"
MODELS = ("reference", "candidate")


def _new():
    books = {m:dict(horizon=signals.HORIZON, cycle=None, settled=0,
                    accounts={mode:asdict(shadow.risk._Account()) for mode in shadow.MODES})
             for m in MODELS}
    return dict(books=books, rounds=[], changes=[], selected="reference", window60=0., window120=0.,
                asof=None, managed=1., decisions=[], invested=False, nav_history=[1.])


def _nav(state, model="candidate", mode="guard"):
    return state["books"][model]["accounts"][mode]["nav"]


def _monitor(book, data, stamp, ranks):
    cycle = book["cycle"]
    if not cycle or cycle["age"] > book["horizon"]:
        return
    for sym in cycle["plans"]["guard"]["positions"]:
        if sym in cycle.get("exit_next", {}):
            continue
        frame = data[sym].loc[:stamp]
        entry = frame.loc[pd.Timestamp(cycle["entry_day"]),"open"]
        reason = signals.exit_reason(frame.close.to_numpy(), entry, cycle["age"], ranks.get(sym))
        if reason:
            cycle.setdefault("exit_next", {})[sym] = dict(day=str(stamp.date()), reason=reason)


def _advance(state, panel, scores, day):
    """No backfilled signals on missed sessions. Only mark already frozen positions."""
    if not state["asof"]:
        return
    data = {s:df.set_index("date") for s,df in panel["frames"].items()}
    for stamp in pd.date_range(state["asof"],day)[1:]:
        if not verified_session(stamp.date()):
            if stamp.year not in CLOSURES:
                raise ValueError("交易日历未核实")
            continue
        if any(stamp not in f.index for f in data.values()) or stamp not in scores.index:
            raise ValueError("影子组合缺少结算日行情")
        date = str(stamp.date())
        # Apply the selection frozen before today's return was observable.
        selected = state["selected"]
        before = _nav(state, selected)
        for model, book in state["books"].items():
            if not book["cycle"]:
                continue
            cycle = book["cycle"]
            event = shadow._mark(book, data, date)
            if model == "candidate":
                for symbol in event["exits"].get("guard", []):
                    pending = cycle.get("exit_next", {}).get(symbol)
                    if pending:
                        state["decisions"].append(dict(**pending, symbol=symbol, executed=date))
                        state["decisions"] = state["decisions"][-12:]
                if event.get("invested"):
                    state["invested"] = True
                # A missed session may settle a previously scheduled sale, but
                # cannot originate an exit using a subsequently revised panel.
                if date == day:
                    _monitor(book, data, stamp, scores.loc[stamp].rank(pct=True).to_dict())
        state["managed"] *= _nav(state, selected)/before
        forward_versions.mark(state, date, _nav(state))
        if state.get("initial") and not any(b["cycle"] for b in state["books"].values()):
            base = state.pop("initial")
            state["rounds"].append(dict(day=date, invested=state.pop("invested",False),
                reference=_nav(state,"reference")/base["reference"]-1,
                candidate=_nav(state)/base["candidate"]-1,
                stress=_nav(state,mode="stress")/base["stress"]-1))


def _selection(state, rating, day):
    """Only change the shadow label. No permission token or trading configuration."""
    ready = (rating["grade"] in ("A","B") and rating["passed"] is True and rating["dsr_ok"] is True
             and rating["hold"] > 0 and rating["periods"] >= 12 and rating["starts"]["positive"] >= 3)
    if not ready:
        if state["selected"] == "candidate":
            state["changes"].append(dict(day=day, reason="评级或留出条件失效，退回影子基准"))
            state.update(selected="reference", last_change=len(state["rounds"]))
        state["evaluated"] = len(state["rounds"])
    elif state["window120"] < -.10 and state["selected"] == "candidate":
        state["changes"].append(dict(day=day, reason="影子回撤触线"))
        state.update(selected="reference", last_change=len(state["rounds"]))
    else:
        forward_versions.decide(state, day)
    return ready


def _overlap(picks, day, equities, panel):
    from .profit_universe import etf_overlap
    disclosed = etf_overlap(day, equities.columns)
    funds = panel["close"].tail(61).pct_change(fill_method=None)
    for p in picks:
        name = p["symbol"]
        if name not in disclosed:
            p["fraction"] *= .5
            p["reasons"].append("成分披露不足，预算减半")
        elif disclosed[name] >= 10:
            p["fraction"] *= .5
            p["reasons"].append("成分与股票组合重叠")
        if not equities.empty:
            correlation = equities.corrwith(funds[name])
            if correlation.isna().any() or (correlation >= .75).any():
                p["fraction"] *= .5
                p["reasons"].append("跨池相关性限制")


def _freeze(state, panel, scores, groups, info, day, etf, blocked, equities, attribution):
    if state.get("initial"):
        return
    try:
        future_sessions(day, signals.HORIZON+1, verified=True)
    except ValueError:
        state["pause"] = "等待跨年交易日历，保留已结算记录"
        return
    state.pop("pause", None)
    state["initial"] = dict(reference=_nav(state,"reference"), candidate=_nav(state),
                            stress=_nav(state,mode="stress"))
    loss = [r["candidate"] for r in state["rounds"][-2:]]
    for model, book in state["books"].items():
        signal = dict(info["signal"])
        candidate = model == "candidate"
        if candidate and len(loss)==2 and max(loss)<0:
            signal["cap"] *= .5
            signal["reason"] += " · 连续两期亏损减半"
        picks = signals.basket(panel, scores[model], groups, etf=etf, candidate=candidate,
                               blocked=blocked, risk_budget=.005)
        # This overlay is forward-only. Current paper losses cannot change any past score.
        if candidate and attribution.get("concentration",0)>=40:
            for pick in picks:
                if pick["symbol"]==attribution["leader"]:
                    pick["fraction"] *= .5
                    pick["reasons"].append("账户亏损集中，影子预算减半")
        if candidate and etf:
            _overlap(picks, day, equities, panel)
        snapshot = dict(day=day, picks=picks, risk=signal, input_hash=info["input_hash"])
        shadow._freeze(book, snapshot)


def _report(state, info):
    cycle = state["books"]["candidate"]["cycle"]
    rounds = state["rounds"]
    targets = []
    if cycle:
        budget = cycle["plans"]["guard"]["target"]
        for p in cycle["snapshot"]["picks"]:
            targets.append(dict(symbol=p["symbol"], weight=round(100*budget*p["fraction"],2),
                                reasons=p["reasons"]))
    pending = cycle.get("exit_next",{}) if cycle else {}
    pending = {s:v for s,v in pending.items() if s in cycle["plans"]["guard"]["positions"]}
    return dict(**info, selected=state["selected"], managed=round(100*(state["managed"]-1),3), samples=len(rounds), invested=sum(r["invested"] for r in rounds[-12:]),
        wins=sum(r["candidate"]>r["reference"] for r in rounds[-12:]),
        returns={k:round(100*(_nav(state,k)-1),3) for k in MODELS},
        stress=round(100*(_nav(state,mode="stress")-1),3), dd60=round(100*state["window60"],3),
        dd120=round(100*state["window120"],3), paused=state.get("pause"),
        frozen=cycle["snapshot"]["day"] if cycle else None, due=cycle["due"] if cycle else None,
        pending=pending, targets=targets,
        allocation=round(sum(t["weight"] for t in targets),2),
        reason=cycle["snapshot"]["risk"]["reason"] if cycle else state.get("pause"),
        exits=state["decisions"][-3:], latest=state["changes"][-1] if state["changes"] else None)


def _previous(c):
    row = c.execute("SELECT value FROM app_meta WHERE key GLOB ? ORDER BY key DESC LIMIT 1",
                    (PREFIX+"*",)).fetchone()
    return json.loads(row[0]) if row else {}


def _fundamentals(symbols, day):
    known, flagged = portfolio_risk.classifications(symbols)
    missing = sorted(set(symbols)-known.keys())
    for i in range(0,len(missing),10):
        lab._check(day)
        try:
            lab.sync_pool_fundamentals(symbols=missing[i:i+10], force_refresh=True, require_industry=True)
        except (ValueError, OSError, RuntimeError):
            continue
    return portfolio_risk.classifications(symbols) if missing else (known,flagged)


def frozen_factors(library, identities):
    by_id = {f["id"]: f for f in library}
    rows = [by_id.get(identity["id"]) for identity in identities]
    if any(not f or shadow._identity(f) != ref for f, ref in zip(rows, identities)):
        raise ValueError("冻结因子缺失或内容变化")
    return rows


def run(day):
    lab._check(day)
    if not strategy_lab._LOCK.acquire(blocking=False):
        raise ValueError("已有策略实验正在运行")
    try:
        with closing(ops._connect()) as c:
            previous = _previous(c)
            if previous.get("day") == day:
                return previous["summary"]
            from .profit_report import attribution
            feedback = attribution(c)
        if previous.get("day","") > day:
            raise ValueError("P22 前瞻日期倒序")
        spec = {k:[lab.universe.parse_symbol(x).canonical_key for x in lab.universe.get_pool_symbols(k)]
                for k in lab.POOLS}
        library = shadow.list_factors()
        factors = sorted((f for f in library if f["status"]=="active"), key=lambda f:f["id"])
        # Membership changes in the live library must not restart a pending
        # experiment. A changed formula still requires a separate version.
        if previous:
            identities = previous["protocol"]["factors"]
            if not {item["id"] for item in identities} <= {f["id"] for f in library}:
                raise ValueError("P22 冻结因子缺失，保留进度")
            try:
                factors = frozen_factors(library, identities)
            except ValueError:
                pass  # same ID edited: archive, never splice incompatible results
        if not factors:
            raise ValueError("无活跃因子")
        protocol = dict(version=signals.VERSION, account=feedback.get("account"), pools=spec, factors=[shadow._identity(f) for f in factors])
        digest = shadow._digest(protocol)
        if previous and shadow._digest(previous["protocol"]) != previous["version"]:
            raise ValueError("P22 版本记录不一致")
        changed = digest != previous.get("version")
        # Count both additional factor attempts and distinct model/pool trials.
        tests = previous.get("tests",0) + (4 if changed else 0)
        trials = max(previous.get("trials",0), len(library)+tests)
        states = {k:_new() for k in spec} if changed else previous["states"]
        if not changed and sorted(states)!=sorted(spec):
            raise ValueError("冻结分池与当前版本不匹配")
        frames = lab._load(day,spec)
        lanes = {}
        equities = pd.DataFrame()
        for pool, symbols in spec.items():
            lab._check(day)
            research_session.check_memory("profit_research", after_close=True)
            etf = pool=="etf_core"
            if set(frames[pool]) != set(symbols):
                raise ValueError("分池成分缺失")
            verified, flagged = _fundamentals(symbols,day)
            panel, scores, groups, info = signals.analyse(frames[pool], etf, factors, day, trials)
            state = states[pool]
            _advance(state, panel, scores["candidate"], day)
            info["review"] = _selection(state, info["ratings"]["candidate"], day)
            info["unverified"] = len(set(symbols)-verified.keys())
            _freeze(state, panel, scores, groups, info, day, etf, (set(symbols)-verified.keys()) | flagged, equities, feedback)
            if not etf:
                cycle = state["books"]["candidate"]["cycle"]
                if cycle:
                    keys = [p["symbol"] for p in cycle["snapshot"]["picks"] if p["fraction"]>0]
                    equities = panel["close"][keys].tail(61).pct_change(fill_method=None)
            state["asof"] = day
            lanes[pool] = _report(state, info)
        from .profit_universe import discover
        expansion = discover(day, previous.get("expansion",{}), spec)
        summary = dict(day=day, version=digest[:12], research_only=True, lanes=lanes,
                       start=day if changed else previous["summary"]["start"],
                       feedback={k:feedback.get(k) for k in ("account","leader","concentration","issue")},
                       expansion=expansion["summary"], reset=bool(previous and changed),
                       action=" · ".join(f"{label} {lanes[k]['ratings']['candidate']['grade']} 级 / {lanes[k]['samples']} 期"
                           for k,label in zip(lab.POOLS,("股票","ETF"))) + " · 仅影子验证")
        record = shadow._dump(dict(day=day, version=digest, protocol=protocol, trials=trials, tests=tests,
                                   states=states, summary=summary, expansion=expansion))
        with closing(ops._connect()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            lab._check(day)
            if _previous(c).get("day") != previous.get("day"):
                raise ValueError("前瞻记录已变化")
            c.execute("INSERT INTO app_meta(key,value) VALUES(?,?)", (PREFIX+day, record))
        return summary
    finally:
        strategy_lab._LOCK.release()
