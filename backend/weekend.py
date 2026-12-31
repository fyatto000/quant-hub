"""Manual weekend catch-up. Never replay signals, orders or forward validations."""
import asyncio
from datetime import datetime
from time import perf_counter

import pandas as pd

from . import full_evolution as full, research_session, system_ops as ops
from .trading_calendar import CST, CLOSURES, future_sessions, latest_session, verified_session

# Local factor tests consume only verified bars and closed attribution. They do
# not need (and must not synthesize) the normal live sentiment or news snapshot.
STEPS = ("market_quality", "settle_review", "meta_evolve", "attribution", "daily_evolution")


def wanted(cfg):
    lean = cfg["evolution_options"].get("lean")
    return tuple(k for k in STEPS if not (lean and k in full.RETIRED))


def target(now):
    today = now.astimezone(CST).date()
    if today.weekday() < 5 or today.year not in CLOSURES:
        return None
    day = latest_session(now)
    return str(day) if verified_session(day) else None


def guard(day):
    if not day or day != target(full._now()):
        raise ValueError("仅可在北京时间周末补跑最近已核实交易日")


def locked(row):
    try:
        created = datetime.fromisoformat(row["created_at"])
        if not created.tzinfo:
            return False
        stamp = created.astimezone(CST)
        first = future_sessions(row["base_date"], 1, verified=True)[0].date()
        return (str(stamp.date()) >= row["base_date"] and
                stamp < datetime.combine(first, datetime.min.time(), CST).replace(hour=9, minute=15))
    except (TypeError, ValueError):
        return False


def prepare(row, day, cache):
    """Never use a later close, even if the requested security was suspended."""
    from . import market_data, research_history as history
    guard(day)
    name, due = row["symbol"], row["target_date"]
    if not locked(row) or due > day:
        raise ValueError("缺少首个交易时段开始前的预测锁定记录")
    if name not in cache:
        parsed = market_data.parse_symbol(name)
        if parsed.is_etf or parsed.is_index:
            _, _, frame = market_data.fetch_daily_ohlcv(name, lookback_days=120, force_refresh=True)
            if frame.attrs.get("intraday_patch") or frame.attrs.get("price_basis") != "index_or_fund":
                raise ValueError("缺少正式指数或基金日线")
        else:
            frame = history._load(name, datetime.fromisoformat(day).date(), history.available_sources(),
                                  enabled=history.enabled_sources())
        dates = pd.to_datetime(frame["date"]).dt.strftime("%Y-%m-%d")
        if frame.empty or dates.isna().any() or dates.max() > day or frame.attrs.get("fallback_bar"):
            raise ValueError("行情越过补跑日或来源无效")
        cache[name] = frame.assign(date_str=dates)
    if not cache[name]["date_str"].is_monotonic_increasing or (cache[name]["date_str"] == due).sum() != 1:
        raise ValueError(f"缺少唯一到期收盘价 {due}")


def perform(key, day, cfg, steps):
    guard(day)
    if key == "market_quality":
        from .market_quality import scheduled
        r = scheduled(weekend_day=day)
        if r["day"] != day or not r["size"]:
            raise ValueError("质检日期或覆盖数量异常")
        return dict(r, action=f"双源 {r['confirmed']} · 单源 {r['single']} · 拦截 {r['blocked']}")
    if key == "settle_review":
        r = ops.settle_due_predictions(refresh_rules=False, weekend_day=day)
        return dict(action=f"到期结算 {r['settled_count']} 笔", settled_count=r["settled_count"],
                    skipped_count=r["skipped_count"], issues=r["skipped"][:5])
    if key == "meta_evolve":
        r = ops.evolve_meta_weights(auto_prereq=False, weekend_day=day)
        return dict(action=f"五维学习 {r['evolved_count']} 笔", evolved_count=r["evolved_count"],
                    unresolved_count=r["unresolved_count"])
    if key == "attribution":
        from . import evolution_hub as hub
        from .rd_agent_service import research_focus
        attr = hub.analyze_paper_trade_attribution(cfg["evolution_options"]["account_id"], through=day)
        family, focus = research_focus(attr)
        cal = hub.fit_kronos_calibrator(through=day)
        return dict(family=family, focus=focus, samples=cal["samples"],
                    action=f"模拟平仓 {attr['closed_count']} 笔 · 校准样本 {cal['samples']} · {focus}")
    if key == "daily_evolution":
        from .rd_agent_service import run_daily_research
        family = steps["attribution"]["summary"].get("family", "")
        r = asyncio.run(run_daily_research(research_only=True, family=family, weekend_day=day))
        label = {"active":"晋升", "candidate":"进入候选", "rejected":"淘汰",
                 "skipped":"已有记录", "exhausted":"模板用完"}.get(r["decision"], r["decision"])
        return dict(r, action=f"本地因子研究 · {label} · 休眠 {r['hibernated']} 个因子")
    raise ValueError("不支持回填此步骤")


def report(day):
    return ops._read_meta_json("weekend:" + day, {})


def state(day, cfg):
    original = full.report(day)
    if original.get("finished_at") and original.get("fail_count") == 0:
        return original
    previous = report(day)
    if previous:
        return previous
    prior = {**original.get("steps", {}), **original.get("ledger", {})}
    keys = wanted(cfg)
    steps = {k: dict(prior[k], reused=True) for k in keys if k in prior and
             (prior[k].get("ok") or prior[k].get("exhausted") or prior[k].get("claimed"))}
    return dict(weekend=True, day=day, selected=list(keys), steps=steps,
                excluded=[k for k in original.get("selected", full.plan(cfg))
                          if k not in keys and not prior.get(k, {}).get("ok")])


def run(cfg, day):
    # The caller holds the regular pipeline lock. Persist separately so the
    # trading day ledger and scheduler never claim a full trading-day run.
    guard(day)
    if not research_session.present():
        raise ValueError("请保持工作台页面打开后重试")
    prior = state(day, cfg)
    if not prior.get("weekend") or (prior.get("finished_at") and not prior.get("fail_count")):
        return {"result": {k:v for k,v in prior.items() if k not in ("ledger", "watch")}, "scheduler": cfg}
    keys = wanted(cfg)
    steps = {k: dict(v, reused=True) for k,v in prior["steps"].items()
             if k in keys and (v.get("ok") or v.get("exhausted") or v.get("claimed"))}
    start = perf_counter()
    info = dict(day=day, weekend=True, steps=steps, selected=list(keys), excluded=prior["excluded"],
                started_at=full._now().isoformat(timespec="seconds"), running=True,
                attempt=prior.get("attempt", 0)+1, reused_count=len(steps))

    def save(current=None):
        info.update(current=current, elapsed_ms=round((perf_counter()-start)*1000))
        ops._write_documents({"weekend:" + day: info})

    for i, key in enumerate(keys):
        if key in steps:
            continue
        blockers = [k for k in keys[:i] if not steps[k].get("ok")]
        if blockers:
            steps[key] = dict(ok=False, blocked_by=blockers[:1], elapsed_ms=0)
            continue
        if not research_session.present():
            save()
            return {"result": dict(info, paused=True), "scheduler": cfg}
        save(key)
        tick = perf_counter()
        try:
            research_session.check_memory(key, after_close=True)
            summary = perform(key, day, cfg, steps)
            problem = full.audit.incomplete(key, summary)
            row = dict(ok=not problem, summary=summary, error=problem)
        except Exception as exc:
            row = dict(ok=False, error=str(exc)[:300])
        row["elapsed_ms"] = round((perf_counter()-tick)*1000)
        steps[key] = row
        save()
    ok = sum(bool(s["ok"]) for s in steps.values())
    info.update(running=False, finished_at=full._now().isoformat(timespec="seconds"),
                ok_count=ok, fail_count=len(keys)-ok)
    save()
    return {"result": info, "scheduler": cfg}
