"""Read-only operations and matched forward results for the in-app research panel."""
import hashlib
import json
import math
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

from . import market_quality, pipeline_audit, research_session, shadow_lab, strategy_lab as lab
from .research_history import closed_day
from .trading_calendar import CST, CLOSURES, is_session


def _metrics(values):
    if not values:
        return None
    nav = peak = 1.
    drawdown = 0.
    for value in values:
        if not math.isfinite(value) or value < -1:
            raise ValueError("对照收益无效")
        nav *= 1 + value
        peak = max(peak, nav)
        drawdown = min(drawdown, nav / peak - 1)
    return {"n": len(values), "net": round(100 * (nav - 1), 3),
            "win": round(100 * sum(v > 0 for v in values) / len(values), 1),
            "drawdown": round(100 * drawdown, 3)}


def paired(rows, horizon):
    # A pending version change resets the sample, even before its first exit.
    version = None
    settled = []
    route = due = None
    for row in reversed(rows):
        snapshot = json.loads(row["snapshot"])
        key = lab._version_key(snapshot["versions"])
        if version is None:
            version = key
            if not row["outcome"]:
                due = row["exit_day"]
                route = snapshot.get("guarded_icir")
        if key != version:
            break
        if row["outcome"]:
            result = json.loads(row["outcome"])
            choice = snapshot.get("guarded_icir")
            settled.append((result["seed"], result["icir"], result[choice] if choice in ("seed", "icir") else None))
    settled.reverse()
    n = len(settled)
    seed = _metrics([s for s, _, _ in settled])
    active = _metrics([a for _, a, _ in settled])
    shield = _metrics([g for _, _, g in settled if g is not None])
    return {"horizon": horizon, "due": due, "route": route,
            "version": hashlib.sha256(json.dumps(version).encode()).hexdigest()[:8] if version else None,
            "n": n, "seed": seed, "icir": active, "guard": shield,
            "gap": round(active["net"] - seed["net"], 3) if n else None,
            "wins": sum(a > s + 1e-11 for s, a, _ in settled),
            "health": lab._health([100*(a-s) for s, a, _ in settled])}


def _pairs():
    if not lab.LAB_PATH.exists():
        return [paired([], h) for h in (5, 10)]
    with closing(sqlite3.connect(lab.LAB_PATH.as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        return [paired(conn.execute(
            "SELECT snapshot,outcome,exit_day FROM strategy_pairs WHERE pool='ashare_peer' "
            "AND horizon=? ORDER BY signal", (h,)).fetchall(), h) for h in (5, 10)]


def _shadow():
    if not shadow_lab.PATH.exists():
        return {}
    with closing(sqlite3.connect(shadow_lab.PATH.as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
        row = conn.execute("SELECT day,state FROM shadow_days ORDER BY day DESC LIMIT 1").fetchone()
    if not row:
        return {}
    policy = json.loads(row[1]).get("policy", {})
    return {"day": row[0], "rollback": policy.get("rollback"), "activated": policy.get("activated"),
            "paused": sum(r["stage"] == "paused" for r in policy.get("rows", {}).values())}


def overview(cfg, now=None):
    now = now or datetime.now(CST)
    expected = closed_day(now)
    today = now.date().isoformat()
    progress = pipeline_audit.previous(cfg, now)
    history = cfg.get("run_history") or []
    active = research_session.present()
    if not cfg["enabled"]:
        state = "disabled"
    elif cfg.get("interface_only") and not active:
        state = "offline"
    elif cfg["weekdays_only"] and not is_session(now.date()):
        state = "holiday"
    elif cfg["last_run_date"] == today:
        state = "done"
    elif progress.get("running"):
        state = "running" if progress.get("current") else "resuming"
    elif progress:
        state = "retry" if progress.get("retry_at") else "failed"
    else:
        state = "due" if pipeline_audit.due(cfg, now) else "waiting"
    issues = []
    pairs = []
    shadow = {}
    if now.year not in CLOSURES or expected.year not in CLOSURES:
        issues.append("交易日历超出已核验年份")
    if not cfg.get("full_evolution") and not all(cfg["tasks"].get(k) for k in ("market_quality", "daily_evolution", "strategy_comparison", "shadow_forward")):
        issues.append("未启用全部研究步骤")
    try:
        pairs = _pairs()
        for item in pairs:
            if item["health"]["paused"]:
                issues.append(f"{item['horizon']} 日进化组持续落后，保护组下期优先种子策略")
            if not item["version"]:
                issues.append(f"{item['horizon']} 日对照尚未冻结")
            elif item["due"] and item["due"] <= str(expected):
                issues.append(f"{item['horizon']} 日对照已到期，等待结算")
            elif not item["due"]:
                issues.append(f"{item['horizon']} 日对照缺少下一期信号")
    except (sqlite3.Error, ValueError, TypeError, KeyError, OSError):
        issues.append("策略对照库暂不可读，请核查数据")
    try:
        shadow = _shadow()
        if not shadow:
            issues.append("影子账户等待首次收盘记账")
        elif shadow["day"] != str(expected):
            issues.append("影子账本未对齐最近收盘日")
    except (sqlite3.Error, ValueError, TypeError, KeyError, OSError):
        issues.append("影子账本暂不可读，请核查数据")
    try:
        report = market_quality._read()
        if report.get("day") != str(expected):
            issues.append("最近收盘日尚无同步核验记录")
        elif any(v.get("conflict") for v in report["checks"].values()):
            issues.append("存在双源行情冲突")
    except (ValueError, AttributeError):
        issues.append("行情核验文件异常")
    quality = next((r["quality"] for r in reversed(history) if r.get("quality")), None)
    if quality and quality.get("day") == str(expected):
        if quality.get("blocked"):
            issues.append(f"最近定时质检拦截 {quality['blocked']} 只")
        if quality.get("single"):
            issues.append(f"最近定时质检仅单源 {quality['single']} 只")
    next_day = now.date()
    if cfg["last_run_date"] == today or state == "failed":
        next_day += timedelta(days=1)
    while cfg["weekdays_only"] and not is_session(next_day):
        next_day += timedelta(days=1)
    from .profit_report import overview as profit_overview
    return {"profit": profit_overview(), "state": state, "expected": str(expected), "interface_only": cfg.get("interface_only", False),
            "time": cfg["run_time"], "next_day": str(next_day) if cfg["enabled"] and next_day.year in CLOSURES else None,
            "current": progress.get("current"), "retry_at": progress.get("retry_at"),
            "last_success": cfg["last_run_date"], "pairs": pairs, "shadow": shadow,
            "issues": issues, "recent": history[-12:][::-1], "quality": quality,
            "free_mb": research_session.available_mb()}
