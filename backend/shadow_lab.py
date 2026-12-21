"""Forward-only research ledger. No paper trading, historical signal generation or model promotion."""
from contextlib import closing
from dataclasses import asdict
from datetime import datetime
import hashlib
import json
import math
import sqlite3

import pandas as pd

from . import ensemble_lab as fusion, exposure_lab as risk, strategy_lab as lab
from . import shadow_execution, shadow_policy as policy, shadow_risk
from .config import DB_PATH
from .factor_engine import list_factors
from .quant_universe import get_pool_symbols
from .market_data import parse_symbol
from .research_history import load_history
from .trading_calendar import CST, CLOSURES, future_sessions, verified_session as is_session

PATH = DB_PATH.with_name("shadow_forward.db")
VERSION = "shadow-v1"
CAPITAL = 1_000_000.
POOLS = ("ashare_core", "ashare_peer")
SLEEVES = {f"{p}-{h}": (p, h) for p in POOLS for h in (5, 10)}
MODES = ("guard", "full", "half", "stress")
UNIT = CAPITAL / len(SLEEVES)


def _dump(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _digest(value):
    return hashlib.sha256(_dump(value).encode()).hexdigest()


def _universe():
    return {p: [parse_symbol(s).canonical_key for s in get_pool_symbols(p)] for p in POOLS}


def _identity(f):
    return {"name": f["name"], "id": f["id"], "sha256": hashlib.sha256(f["code"].encode()).hexdigest()}


def _new(factors, universe):
    if factors is not None and not factors:
        raise ValueError("缺少活跃因子，未启动影子账户")
    spec = {"protocol": VERSION, "starting_capital": CAPITAL, "universe": universe,
            "factors": [_identity(f) for f in factors or []], "allocation": dict.fromkeys(SLEEVES, UNIT)}
    books = {}
    for key, (pool, horizon) in SLEEVES.items():
        books[key] = {"pool": pool, "horizon": horizon, "cycle": None, "settled": 0,
                      "accounts": {m: asdict(risk._Account()) for m in MODES}}
    return {"spec": spec, "fingerprint": _digest(spec) if factors is not None else None, "books": books}


def _signal(frames, horizon, factors, day):
    panel = fusion.bt._build_panel(frames, {}, horizon)
    dates = panel["dates"]
    if dates[-1].date().isoformat() != day:
        raise ValueError("信号日期与当前交易日不一致")
    model = fusion._fusion(panel, horizon, factors)
    picks = lab._basket({"ensemble": model.blend}, panel, -1)["ensemble"]
    signal = risk._signals(panel["close"], model.states)[-1]
    if signal["volatility"] is None or signal["breadth"] is None:
        raise ValueError("市场指标不足，未冻结新名单")
    # Keep a digest of all input bars, not just the selected five.
    history = hashlib.sha256()
    for name, data in frames.items():
        history.update(name.encode())
        history.update(pd.util.hash_pandas_object(data, index=False).values.tobytes())
    ranks = {s: float(v) for s, v in model.blend.iloc[-1].items() if math.isfinite(v)}
    return {"day": day, "ranks": ranks, "pool_size": len(frames), "picks": picks,
            "risk": signal, "regime": fusion.STATES[model.states[-1]],
            "weights": dict(zip(fusion.EXPERTS, model.weights.tolist())), "similar": model.similar,
            "refit": model.refits[-1], "coverage": model.coverage, "input_hash": history.hexdigest(),
            "start": str(dates[0].date()), "bars": len(dates)}


def _freeze(book, snapshot):
    horizon = book["horizon"]
    dates = future_sessions(snapshot["day"], horizon + 1)
    plans = {}
    for mode in MODES:
        account = risk._Account(**book["accounts"][mode])
        target, reason = account.target(mode, snapshot["risk"])
        book["accounts"][mode] = asdict(account)
        plans[mode] = {"initial": account.nav, "cash": account.nav, "positions": {},
                       "target": target, "reason": reason, "stop": None, "invested": False}
    book["cycle"] = {"snapshot": snapshot, "plans": plans, "age": 0,
                     "due": str(dates[-1].date()) if dates[-1].year in CLOSURES else None}


def _quote(data, day):
    # Each return uses a common adjustment basis within the current download.
    # Previously booked values and executed fills are never repriced.
    day = pd.Timestamp(day)
    if day not in data.index:
        return None
    i = data.index.get_loc(day)
    if i < 1:
        raise ValueError("缺少前一收盘价，不能换算持仓收益")
    prev = float(data.iloc[i-1]["close"])
    opening, close = float(data.iloc[i]["open"]), float(data.iloc[i]["close"])
    if "volume" in data and data.iloc[i]["volume"] == 0:
        return None
    if not all(math.isfinite(p) and p > 0 for p in (prev, opening, close)):
        raise ValueError("影子账户行情价格无效")
    return {"prev": prev, "open": opening, "close": close}


def _mark(book, data, day):
    cycle = book["cycle"]
    picks = cycle["snapshot"]["picks"]
    cycle["age"] += 1
    first = cycle["age"] == 1
    due = cycle["age"] > book["horizon"]
    if first:
        cycle["entry_day"] = day
    if cycle["age"] == book["horizon"] + 1 and cycle.get("entry_day") and cycle["snapshot"].get("ranks"):
        cycle["ranking"] = policy.score_ic(cycle["snapshot"], data, pd.Timestamp(cycle["entry_day"]),
                                           pd.Timestamp(day))
    quotes = {p["symbol"]: _quote(data[p["symbol"]], day) for p in picks}
    event = {"day": day, "signal": cycle["snapshot"]["day"], "quotes": quotes,
             "blocked": [], "deferred": [], "exits": {}, "stops": []}
    for mode, plan in cycle["plans"].items():
        acc = risk._Account(**book["accounts"][mode])
        positions = plan["positions"]
        for pick in picks:
            key = pick["symbol"]
            q = quotes[key]
            fee = pick["cost"] * (1 if mode == "stress" else .5)
            if first:
                if not q or q["open"] >= q["prev"] * pick["limit"]:
                    if mode == "guard" and plan["target"]:
                        event["blocked"].append(key)
                    continue
                allocated = plan["initial"] * plan["target"] / len(picks)
                # P22 can only shrink a frozen slot. Never redistribute unused cash.
                if "fraction" in pick:
                    share = pick["fraction"]
                    if not 0 <= share <= 1 / len(picks):
                        raise ValueError("影子权重超过单槽预算")
                    allocated = plan["initial"] * plan["target"] * share
                if allocated:
                    plan["invested"] = True
                    plan["cash"] -= allocated
                    positions[key] = allocated * q["close"] / (q["open"] * (1 + fee))
            elif key in positions:
                if due or plan["stop"] or key in cycle.get("exit_next", {}):
                    if q and q["open"] > q["prev"] * (2 - pick["limit"]):
                        plan["cash"] += positions.pop(key) * q["open"] / q["prev"] * (1 - fee)
                        event["exits"].setdefault(mode, []).append(key)
                        continue
                    event["deferred"].append([mode, key])
                if q:
                    positions[key] *= q["close"] / q["prev"]
        acc.mark(plan["cash"] + sum(positions.values()))
        if mode in ("guard", "stress") and not plan["stop"] and (positions or mode in event["exits"]) and acc.trip():
            plan["stop"] = day
            event["stops"].append(mode)
        book["accounts"][mode] = asdict(acc)
    if due and not any(p["positions"] for p in cycle["plans"].values()):
        event["ranking"] = cycle.get("ranking", {})
        event["invested"] = cycle["plans"]["guard"]["invested"]
        event["returns"] = {m: book["accounts"][m]["nav"] / p["initial"] - 1
                            for m, p in cycle["plans"].items()}
        book["settled"] += 1
        book["cycle"] = None
    return event



def _advance(state, frames, day, factors):
    previous = state.get("asof")
    today = pd.Timestamp(day)
    if previous and previous >= day:
        raise ValueError("不能重复或倒序记录影子账户")
    symbols = state["spec"]["universe"]["ashare_peer"]
    if any(s not in frames or frames[s].empty or frames[s].attrs.get("fallback_bar")
           or pd.Timestamp(frames[s].date.iloc[-1]) != today for s in symbols):
        raise ValueError("全池收盘数据未齐，暂不入账")
    if "policy" not in state:
        state["policy"] = policy.new(SLEEVES, CAPITAL, day)
    allocation = state["policy"]
    if "risk_overlay" not in state:
        state["risk_overlay"] = shadow_risk.new(state["books"], CAPITAL, day)
    overlay = state["risk_overlay"]
    if "execution" not in state:
        state["execution"] = shadow_execution.new(CAPITAL, day)
    execution = state["execution"]
    events = []
    if previous:
        data = {s: frames[s].set_index("date") for s in symbols}
        observed = pd.concat([d.close for d in data.values()], axis=1).count(axis=1)
        if pd.Timestamp(previous) not in observed.index:
            raise ValueError("历史缓存未覆盖上次入账日，不能跨越未知行情")
        # A missing full session must not shorten a holding period. Outside
        # the verified calendar use actual pool trading dates only.
        for dt in pd.date_range(previous, today)[1:]:
            if dt.year not in CLOSURES:
                raise ValueError("影子结算等待核实交易日历")
            if not is_session(dt.date()):
                continue
            available = int(observed.get(dt, 0))
            if available < len(symbols)*.8:
                raise ValueError(f"{dt.date()} 行情覆盖不足，暂停整批入账")
            records = {}
            for key, book in state["books"].items():
                if book["cycle"]:
                    records[key] = _mark(book, data, dt.strftime("%Y-%m-%d"))
            events.append({"day": str(dt.date()), "records": records,
                           "equity": _equity(state), "catchup": dt < today})
            if events[-1]["day"] >= allocation["start"]:
                policy.update(allocation, state["books"], events[-1])
            if events[-1]["day"] >= overlay["start"]:
                shadow_risk.mark(overlay, state["books"], events[-1])
            if events[-1]["day"] >= execution["start"]:
                shadow_execution.mark(execution, state["books"], data, events[-1])
    frozen = []
    for key, book in state["books"].items():
        if book["cycle"]:
            continue
        selected = {s: frames[s] for s in state["spec"]["universe"][book["pool"]]}
        if any(d.year not in CLOSURES for d in future_sessions(day, book["horizon"] + 1)):
            continue
        snapshot = _signal(selected, book["horizon"], factors, day)
        _freeze(book, snapshot)
        allocation["rows"][key]["nav"] = book["accounts"]["guard"]["nav"]
        frozen.append(key)
    shadow_risk.review(overlay, state["books"], allocation, frames, frozen, day, datetime.now(CST))
    shadow_execution.freeze(execution, state["books"], overlay, frozen, day)
    state.setdefault("inception", day)
    state["asof"] = day
    return events, frozen


def _equity(state):
    return {m: round(sum(b["accounts"][m]["nav"] * UNIT for b in state["books"].values()), 2)
            for m in MODES}


def _report(state, events):
    curve = [e["equity"] for e in events]
    totals = _equity(state)
    peak, worst = CAPITAL, 0.
    for row in curve:
        peak = max(peak, row["guard"])
        worst = min(worst, row["guard"]/peak - 1)
    items = []
    for key in SLEEVES:
        book = state["books"][key]
        cycle = book["cycle"]
        acc = book["accounts"]["guard"]
        plan = cycle["plans"]["guard"] if cycle else None
        cash = plan["cash"] if plan else acc["nav"]
        snap = cycle["snapshot"] if cycle else {}
        settled = [e["records"][key] for e in events if "returns" in e["records"].get(key, {})]
        items.append({"id": key, "pool": book["pool"], "horizon": book["horizon"],
                      "equity": round(acc["nav"]*UNIT, 2), "cash": round(cash*UNIT, 2),
                      "pnl": round((acc["nav"]-1)*UNIT, 2), "weight": round(100*UNIT*acc["nav"]/totals["guard"], 2),
                      "settled": len(settled), "invested": sum(r["invested"] for r in settled),
                      "positive": sum(r["returns"]["guard"] > 0 for r in settled),
                      "last_return": risk._pct(settled[-1]["returns"]["guard"]) if settled else None,
                      "status": ("待冻结" if not cycle else "待入场" if not cycle["age"] and plan["target"] else
                                 "延期退出" if cycle["age"] > book["horizon"] else
                                 "待止损退出" if plan["positions"] and plan["stop"] else
                                 "持仓中" if plan["positions"] else "现金观察"),
                      "snapshot": snap, "age": cycle["age"] if cycle else None,
                      "due": cycle["due"] if cycle else None,
                      "positions": {s: round(v*UNIT, 2) for s, v in plan["positions"].items()} if plan else {},
                      "reason": plan["reason"] if plan else "", "target": risk._pct(plan["target"]) if plan else None})
    returns = {m: risk._pct(v/CAPITAL - 1) for m, v in totals.items()}
    checkpoints = [0, len(curve)//3, len(curve)*2//3, len(curve)]
    values = [CAPITAL] + [d["guard"] for d in curve]
    windows = [risk._pct(values[b]/values[a]-1) for a, b in zip(checkpoints, checkpoints[1:]) if b > a]
    # Concentration is measured across books, including overlapping pools.
    positions = {}
    for item in items:
        for symbol, value in item["positions"].items():
            holding = positions.setdefault(symbol, {"symbol": symbol, "value": 0., "groups": 0})
            holding["value"] += value
            holding["groups"] += 1
    for holding in positions.values():
        holding["weight"] = risk._pct(holding["value"] / totals["guard"])
    ready = min(i["invested"] for i in items) >= 12
    checks = [{"label": label, "ok": bool(ok)} for label, ok in (
        ("四组各结算至少 12 期有成交的控仓组合", ready),
        ("组合盈利且超过原融合和固定半仓", returns["guard"] > max(0, returns["full"], returns["half"])),
        ("组合日终最大回撤不超过 10%", worst >= -.1),
        ("双倍成本后盈利", returns["stress"] > 0),
        ("按交易日三等分，至少两段盈利", len(windows) == 3 and sum(w > 0 for w in windows) >= 2),
    )]
    allocation = state.get("policy") or policy.new(SLEEVES, CAPITAL, None)
    return {"execution": shadow_execution.report(state.get("execution")),
            "risk_overlay": shadow_risk.report(state.get("risk_overlay")),
            "allocation": policy.report(allocation, state["books"]),
            "version": VERSION, "initial": CAPITAL, "asof": state.get("asof"), "sleeves": items,
            "holdings": sorted(positions.values(), key=lambda row: -row["value"]),
            "cash": round(sum(i["cash"] for i in items), 2), "equity": totals, "returns": returns,
            "drawdown": risk._pct(worst), "days": len(events), "windows": windows, "checks": checks,
            "catchup": sum(e["catchup"] for e in events), "fingerprint": state.get("fingerprint"),
            "status": "collecting" if not ready else "passed" if all(c["ok"] for c in checks) else "observing",
            "curve": [{"signal": state.get("inception"), "end": e["day"],
                       "curve": {m: risk._pct(v/CAPITAL - 1) for m, v in e["equity"].items()}}
                      for e in events],
            "recent": events[-20:][::-1], "research_only": True}


def overview():
    if not PATH.exists():
        return _report(_new(None, {}), [])
    with closing(sqlite3.connect(PATH.as_uri()+"?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        last = conn.execute("SELECT state,created_at FROM shadow_days ORDER BY day DESC LIMIT 1").fetchone()
        if not last:
            return _report(_new(None, {}), [])
        events = [e for (s,) in conn.execute("SELECT events FROM shadow_days ORDER BY day") for e in json.loads(s)]
        return {**_report(json.loads(last[0]), events), "created_at": last[1]}


def _allowed(now):
    if not is_session(now.date()) or now.strftime("%H:%M") < "15:10":
        raise ValueError("影子账户仅在交易日北京时间 15:10 后记录当日信号")


def run_shadow():
    now = datetime.now(CST)
    _allowed(now)
    day = now.date().isoformat()
    if not lab._LOCK.acquire(blocking=False):
        raise ValueError("策略实验运行中，请稍后重试")
    try:
        PATH.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(PATH, timeout=5)) as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS shadow_days(
                day TEXT PRIMARY KEY, created_at TEXT NOT NULL, state TEXT NOT NULL,
                events TEXT NOT NULL, frozen TEXT NOT NULL)""")
            last = conn.execute("SELECT day,state FROM shadow_days ORDER BY day DESC LIMIT 1").fetchone()
            if last and last[0] == day:
                return {"day": day, "action": "今日已冻结，未重复记录"}
            if last and last[0] > day:
                raise ValueError("影子账户日期倒序")
            universe = _universe()
            if last:
                state = json.loads(last[1])
                spec = state["spec"]
                if (spec["protocol"] != VERSION or spec["universe"] != universe or
                        _digest(spec) != state["fingerprint"]):
                    raise ValueError("影子实验版本或股票池已变更，保留原记录")
                library = {f["id"]: f for f in list_factors()}
                factors = [library.get(ref["id"]) for ref in spec["factors"]]
                if not all(factors) or [_identity(f) for f in factors] != spec["factors"]:
                    raise ValueError("冻结因子代码变更或缺失，暂停记录")
            else:
                factors = list_factors(status="active")
                state = _new(factors, universe)
            events, frozen = _advance(state, load_history("ashare_peer"), day, factors)
            finished = datetime.now(CST)
            if finished.date() != now.date():
                raise ValueError("已跨日，未追补历史信号")
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                current = conn.execute("SELECT MAX(day) FROM shadow_days").fetchone()[0]
                if current != (last[0] if last else None):
                    raise ValueError("其他任务已更新影子账本，请刷新")
                conn.execute("INSERT INTO shadow_days VALUES(?,?,?,?,?)",
                             (day, finished.isoformat(timespec="seconds"), _dump(state), _dump(events), _dump(frozen)))
        closed = sum("returns" in r for e in events for r in e["records"].values())
        waiting = sum(not b["cycle"] for b in state["books"].values())
        note = f" · {waiting} 组待核实跨年日历" if waiting else ""
        return {"day": day, "action": f"结算 {closed} 组，冻结 {len(frozen)} 组，更新 {len(events)} 个交易日"+note}
    finally:
        lab._LOCK.release()
