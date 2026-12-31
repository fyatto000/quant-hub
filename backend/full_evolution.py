"""Transaction boundaries and same-session-day recovery for P16.

The caller holds system_ops._exclusive_pipeline across this run. The durable
claim precedes any billable call, notification, backup or simulated order.
"""
from datetime import timedelta
from time import perf_counter

from . import autonomy, evolution_steps, pipeline_audit as audit, research_session, system_ops as ops
from .trading_calendar import CST, verified_session as is_session

OPTIONS = dict(lean=False, ai_research=False, ai_limit=4, ai_units=60000, ai_events=False, reflection=False, analysis=False, paper_execute=False, account_id=None)
DELAYS = (5, 15, 30, 60, 90, 120, 120)
DEPENDENCIES = {
    "market_quality": (), "events": (), "global": (), "sentiment": (),
    "settle_review": ("market_quality",),
    "meta_evolve": ("settle_review",),
    "attribution": ("meta_evolve",),
    "reflection": ("attribution",),
    "daily_evolution": ("attribution", "sentiment"),
    "screen": ("daily_evolution",),
    "conditions": ("screen",),
    "kronos": ("attribution", "sentiment"),
    "meta_predict": ("global", "sentiment", "meta_evolve", "events"),
    "analysis": ("screen",),
    "paper_mtm": ("market_quality",),
    "preview": ("paper_mtm", "screen", "meta_predict", "kronos"),
    "paper_execute": ("preview",),
    "strategy_comparison": ("daily_evolution",),
    "shadow_forward": ("daily_evolution",),
    "weekly_validation": ("daily_evolution", "market_quality"),
    "adaptive_forward": ("market_quality", "daily_evolution"),
    "daily_diagnostics": ("adaptive_forward", "attribution"),
    "profit_research": ("adaptive_forward", "daily_diagnostics", "market_quality"),
    "expert_research": ("profit_research",),
    "short_research": ("expert_research",),
    "minute_research": ("short_research",),
    "replay_research": ("minute_research",),
    "precision_research": ("replay_research",),
    "monitor_scan": (),
    "auto_backup": ("kronos", "meta_predict", "strategy_comparison", "shadow_forward", "screen"),
}
# Searches and shadow ledgers of strategies that failed the long-history tests in P33-P36.
RETIRED = {"daily_evolution", "strategy_comparison", "shadow_forward", "weekly_validation", "adaptive_forward",
           "daily_diagnostics", "profit_research", "expert_research", "short_research", "minute_research",
           "replay_research", "precision_research"}
ONCE = {"analysis", "reflection", "paper_execute", "monitor_scan", "auto_backup"}


def plan(cfg):
    opts = cfg["evolution_options"]
    return [key for key in DEPENDENCIES
            if (key not in opts or opts[key]) and (key != "monitor_scan" or cfg["tasks"][key])
            and not (opts.get("lean") and key in RETIRED)]


def report(day):
    return ops._read_meta_json("p16:" + day, {})


def _now():
    return ops.datetime.now(CST)


def _progress(day, attempt, steps, current=None, **extra):
    return dict(day=day, attempt=attempt, running=True, current=current,
                steps=steps, full=True, retry_at=None, **extra)


def _retry(steps, finished, attempt, day):
    quality = steps.get("market_quality", {})
    # A lagging close can arrive between model retries. Keep checking just
    # incomplete inputs while the workbench is open, never across trading days.
    if (not quality.get("ok", True) and not quality.get("exhausted")
            and quality.get("summary", {}).get("blocked") and attempt <= 24):
        when = finished + timedelta(minutes=5 if attempt <= 3 else 15)
        return when.isoformat(timespec="seconds") if str(when.date()) == day else None
    if attempt > len(DELAYS) or not any(not x["ok"] and not x.get("blocked_by")
            and not x.get("exhausted") for x in steps.values()):
        return None
    when = finished + timedelta(minutes=DELAYS[attempt-1])
    return when.isoformat(timespec="seconds") if str(when.date()) == day else None


def _watchlist():
    from .review_db import list_watchlist
    return sorted({x["canonical_key"] for x in list_watchlist()} | autonomy.holdings())


def _unaffected(key, steps):
    """Only independent read/valuation steps may proceed on a known, disjoint scope."""
    quality = steps.get("market_quality", {})
    if quality.get("ok") or key not in ("paper_mtm", "conditions"):
        return False
    summary = quality.get("summary") or {}
    blocked = {x.get("symbol") for x in summary.get("issues", [])}
    if not blocked or None in blocked or len(blocked) != summary.get("blocked"):
        return False
    if key == "conditions":
        from .quant_universe import get_pool_symbols
        from .market_data import parse_symbol
        core = {parse_symbol(s).canonical_key for s in get_pool_symbols("ashare_core")}
        return core.isdisjoint(blocked)
    from contextlib import closing
    import sqlite3
    try:
        with closing(ops._connect()) as c:
            held = {r[0] for r in c.execute("SELECT canonical_key FROM paper_positions WHERE total_qty>0")}
        return held.isdisjoint(blocked)
    except sqlite3.Error:
        return False


def run(cfg, trigger):
    now = _now()
    day = str(now.date())
    scheduled = trigger == "scheduled"
    if trigger == "manual" and now.weekday() >= 5:
        from . import weekend
        return weekend.run(cfg, weekend.target(now))
    if not is_session(now.date()) or now.strftime("%H:%M") < "15:10":
        raise ValueError("全系统进化仅在交易日北京时间 15:10 之后执行")
    if not research_session.present():
        raise ValueError("请保持工作台页面打开后重试")
    options = cfg["evolution_options"]
    selected = plan(cfg)
    old = report(day)
    # Preserve claims across changes to optional steps. A disabled step drops
    # out of the active report but must never silently become retryable.
    ledger = old.get("ledger", {})
    resumed = bool(old.get("running"))
    attempt = max(1, old.get("attempt", 0) + int(not resumed))
    watch = _watchlist()
    # Completion repairs must not enable new paid jobs or trades, even after settings change.
    repair = scheduled and (old.get("repair") or (old.get("finished_at") and not old.get("fail_count")))
    if repair:
        selected = [k for k in selected if k in old["selected"] or k in ("weekly_validation", "adaptive_forward", "daily_diagnostics", "profit_research", "expert_research", "short_research", "minute_research", "replay_research", "precision_research")]
    if old and not old.get("p20"):
        # Preserve the P19 weekly archive. Only the research report needs new diagnostics.
        ledger.pop("weekly_validation", None)
    previous_picks = ledger.get("screen", {}).get("summary", {})
    if (watch != old.get("watch") or not old.get("p19") or
            (ledger.get("kronos", {}).get("ok") and ledger.get("meta_predict", {}).get("ok")
             and autonomy.missing(day, autonomy.targets(watch, previous_picks)))):
        for k in ("meta_predict", "kronos", "preview"):
            ledger.pop(k, None)
    if not ledger.get("screen", {}).get("ok") and "screen" in old.get("steps", {}):
        for k in ("kronos", "meta_predict", "preview"):
            ledger.pop(k, None)
    if old.get("account_id") != options["account_id"]:
        ledger.pop("preview", None)
    if old.get("current"):
        key = old["current"]
        previous = ledger.get(key, {})
        if previous.get("claimed"):
            ledger[key] = dict(ok=False, exhausted=True, elapsed_ms=0, error="上次执行中断，结果不确定，请人工核对")
        else:
            n = previous.get("interruptions", 0) + 1
            ledger[key] = dict(ok=False, interruptions=n, exhausted=n >= 3,
                               elapsed_ms=0, error="执行中断，请核对")
    once = ONCE | ({"events"} if options["ai_events"] else set())
    if options.get("ai_research"):
        once = once | {"daily_evolution"}
    steps = {}
    started = perf_counter()
    start_iso = now.isoformat(timespec="seconds")
    cfg["last_run_date"] = None
    info = dict(day=day, full=True, p19=True, p20=True, p21=True, p22=True, p23=True, p24=True, p25=True, p26=True, p27=True, repair=bool(repair), attempt=attempt, selected=selected, ledger=ledger,
                started_at=start_iso, trigger=trigger, resumed=resumed, watch=watch,
                account_id=options["account_id"], running=True, steps=steps)

    def persist(current=None):
        info["current"] = current
        info["elapsed_ms"] = round((perf_counter() - started)*1000)
        cfg["scheduled_progress"] = _progress(day, attempt, steps, current, started_at=start_iso)
        ops._write_documents({"p16:" + day: info, "scheduler_config": cfg})

    # Completed work is immutable for this trading day. Do not recalculate
    # forecasts after observing their outcomes, even on an explicit second click.
    for key in selected:
        prior = ledger.get(key)
        if prior and (prior["ok"] or prior.get("exhausted")):
            steps[key] = dict(prior, reused=True)
    persist()
    for key in selected:
        if key in steps:
            continue
        blocked = [p for p in DEPENDENCIES[key] if not (options.get("lean") and p in RETIRED) and not steps[p]["ok"]]
        if blocked and not _unaffected(key, steps):
            steps[key] = dict(ok=False, blocked_by=blocked, error="前置任务未通过", elapsed_ms=0)
            continue
        if str(_now().date()) != day:
            steps[key] = dict(ok=False, error="已跨日，未追补旧信号", exhausted=True, elapsed_ms=0)
            continue
        if not research_session.present():
            persist()
            return {"result": dict(info, paused=True), "scheduler": cfg}
        if key in once:
            ledger[key] = dict(ok=False, claimed=True, exhausted=True, error="等待核对执行结果")
        persist(key)
        tick = perf_counter()
        try:
            research_session.check_memory(key, after_close=True)
            summaries = {k: v["summary"] for k, v in steps.items() if v["ok"]}
            if key in ("kronos", "meta_predict"):
                summaries["targets"] = autonomy.targets(watch, summaries.get("screen", {}))
            with autonomy.ai_scope(day, options, key):
                result = evolution_steps.perform(key, day, options, summaries)
            problem = audit.incomplete(key, result)
            if key == "meta_predict" and steps["kronos"]["ok"]:
                gaps = autonomy.missing(day, summaries["targets"])
                if gaps:
                    problem = f"预测入库复核仍缺 {len(gaps)} 只，含 {min(gaps)}"
            row = dict(ok=not problem, summary=result)
            if problem:
                row["error"] = problem
        except Exception as exc:
            row = dict(ok=False, error=str(exc)[:320] or type(exc).__name__)
        if key in once and not row["ok"]:
            row["exhausted"] = True
        if not row["ok"] and ledger.get(key, {}).get("interruptions"):
            row["interruptions"] = ledger[key]["interruptions"]
        row.update(attempt=attempt, elapsed_ms=round((perf_counter()-tick)*1000))
        steps[key] = ledger[key] = row
        persist()
    finished = _now()
    failures = sum(not x["ok"] for x in steps.values())
    retry = _retry(steps, finished, attempt, day) if cfg["enabled"] and cfg["full_evolution"] else None
    info.update(running=False, current=None, finished_at=finished.isoformat(timespec="seconds"),
                elapsed_ms=round((perf_counter()-started)*1000), ok_count=len(steps)-failures,
                fail_count=failures, retry_at=retry, blocked_count=sum(bool(x.get("blocked_by")) for x in steps.values()),
                reused_count=sum(bool(x.get("reused")) for x in steps.values()))
    info["ai_usage"] = autonomy.budget(day)
    info["accounts"] = autonomy.performance(day) if steps.get("paper_mtm", {}).get("ok") else []
    info["targets"] = autonomy.targets(watch, steps.get("screen", {}).get("summary", {}))
    summary = {k:v for k,v in info.items() if k not in ("ledger","watch")}
    if not failures:
        cfg["last_run_date"] = day
        cfg["scheduled_progress"] = None
    else:
        from .trading_calendar import CLOSURES
        cfg["scheduled_progress"] = dict(day=day, attempt=attempt, full=True, retry_at=retry, steps=steps,
                                         calendar_years=sorted(CLOSURES))
    cfg.update(last_run_at=summary["finished_at"], last_trigger=trigger, last_result=summary,
               run_history=(cfg["run_history"] + [audit.history_entry(day, summary)])[-90:])
    ops._write_documents({"p16:" + day: info, "scheduler_config": cfg})
    if any(k in steps and not steps[k].get("reused") for k in ("weekly_validation", "adaptive_forward", "daily_diagnostics", "profit_research", "expert_research", "short_research", "minute_research", "replay_research", "precision_research", "kronos")):
        research_session.release_after_research()
    return {"result": summary, "scheduler": cfg}
