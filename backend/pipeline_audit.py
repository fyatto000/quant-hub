"""Post-close task dependencies and bounded retries. Scheduling remains opt-in."""
from datetime import datetime, timedelta

COVERED = {"sentiment", "settle_review", "meta_evolve"}
DEPENDENCIES = {
    "settle_review": ("market_quality",),
    "meta_evolve": ("market_quality", "settle_review"),
    "daily_evolution": ("market_quality",),
    "strategy_comparison": ("market_quality", "daily_evolution"),
    "shadow_forward": ("market_quality", "daily_evolution"),
}
# A failed scan may already have emitted a notification, or a backup may
# already exist. Do not automatically repeat those side effects.
NO_RETRY = {"monitor_scan", "auto_backup"}
DELAYS = (5, 15)


def plan(selected):
    included = [key for key in selected if "daily_evolution" in selected and key in COVERED]
    return [key for key in selected if key not in included], included


def incomplete(key, summary):
    conditions = {
        "market_quality": ("blocked", "行情质检拦截"),
        "settle_review": ("skipped_count", "到期复盘尚未结算"),
        "meta_evolve": ("unresolved_count", "到期五维预测尚未确认"),
        "paper_mtm": ("stale_count", "持仓未取得有效报价"),
    }
    if key in conditions:
        field, label = conditions[key]
        count = summary.get(field, 0)
        if count:
            if key == "market_quality" and summary.get("issues"):
                first = summary["issues"][0]
                return f"{label} {count} 项 · {first.get('name', '')} {first.get('symbol', '')}"
            return f"{label} {count} 项"
    if key == "sentiment" and not summary.get("limits_reconciled"):
        return "涨跌停数据尚未完成核对"
    return None


def previous(cfg, now):
    progress = cfg.get("scheduled_progress") or {}
    return progress if progress.get("day") == now.date().isoformat() else {}


def due(cfg, now):
    if cfg.get("last_run_date") == now.date().isoformat():
        if cfg.get("full_evolution") and now.strftime("%H:%M") >= cfg["run_time"]:
            from .autonomy import needs_update
            return needs_update(now.date().isoformat())
        return False
    if now.strftime("%H:%M") < cfg["run_time"]:
        return False
    progress = previous(cfg, now)
    if not progress or progress.get("running"):
        return True
    if progress.get("calendar_years") and any("日历" in v.get("error","") and not v.get("exhausted")
                                              for v in progress.get("steps",{}).values()):
        from .trading_calendar import CLOSURES
        if set(CLOSURES) - set(progress["calendar_years"]):
            return True
    retry = progress.get("retry_at")
    return bool(retry and now >= datetime.fromisoformat(retry))


def checkpoint(day, finished, attempt, steps):
    retry_at = None
    if attempt <= len(DELAYS) and any(
        not r["ok"] and k not in NO_RETRY and not r.get("exhausted") and not r.get("blocked_by")
        for k, r in steps.items()
    ):
        retry = finished + timedelta(minutes=DELAYS[attempt-1])
        if retry.date().isoformat() == day:
            retry_at = retry.isoformat(timespec="seconds")
    return dict(day=day, attempt=attempt, retry_at=retry_at, steps=steps)


def history_entry(day, summary):
    steps = summary["steps"]
    daily = steps.get("daily_evolution", {}).get("summary", {})
    return dict(day=day, attempt=summary["attempt"], finished_at=summary["finished_at"],
                elapsed_ms=summary["elapsed_ms"], resumed=summary["resumed"],
                failed=[k for k, v in steps.items() if not v["ok"] and not v.get("blocked_by")],
                blocked=[k for k, v in steps.items() if v.get("blocked_by")],
                reasons={k: v["error"][:240] for k, v in steps.items() if not v["ok"] and not v.get("blocked_by")},
                decision=daily.get("decision"), created=daily.get("created"), hibernated=daily.get("hibernated"),
                quality=steps.get("market_quality", {}).get("summary"))
