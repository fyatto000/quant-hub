"""P19: immutable daily research coverage, weekly experiments and bounded opt-in AI."""
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import date, datetime
import json

from . import system_ops as ops
from .trading_calendar import CST

_SCOPE = ContextVar("scheduled_ai_budget", default=None)


def holdings():
    with closing(ops._connect()) as c:
        return {row[0] for row in c.execute(
            "SELECT DISTINCT canonical_key FROM paper_positions WHERE total_qty>0")}


def targets(watch, screen):
    picks = {p["canonical_key"] for p in screen.get("picks", [])[:5]}
    return sorted(set(watch) | picks)


def missing(day, symbols):
    """Only complete daily locks count. Intraday signals live in another table."""
    from .review_db import _engine_family
    with closing(ops._connect()) as c:
        # A new database may not yet have active accounts or a daily ledger.
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"predictions", "meta_forecasts"} <= tables:
            return set()
        locked = {(key, horizon) for key, horizon, engine in c.execute(
            "SELECT symbol,horizon_days,source_engine FROM predictions WHERE base_date=?", (day,))
            if _engine_family(engine) == "kronos"}
        meta = {r[0] for r in c.execute("""SELECT symbol FROM meta_forecasts
            WHERE base_date=? AND horizon_days=1 AND COALESCE(json_extract(feature_snapshot_json,'$.override'),0)=0
            AND (json_extract(feature_snapshot_json,'$.daily')=1 OR created_at>=base_date || 'T15:10')""", (day,))}
    return {s for s in symbols if s not in meta or any((s, h) not in locked for h in (1, 2, 3, 5))}


def needs_update(day):
    from .full_evolution import report, _watchlist
    old = report(day)
    if not old.get("full") or old.get("running") or old.get("fail_count"):
        return False
    watch = _watchlist()
    required = targets(watch, old.get("steps", {}).get("screen", {}).get("summary", {}))
    return (not old.get("p21") or not old.get("p22") or not old.get("p23") or not old.get("p24") or not old.get("p25") or not old.get("p26") or not old.get("p27") or watch != old.get("watch") or bool(missing(day, required)))


def weekly(day):
    """Freeze one successful comparison per ISO week. No model replacement."""
    from . import ensemble_lab, strategy_lab
    from .research_history import load_history
    year, week, _ = date.fromisoformat(day).isocalendar()
    key = f"p20:weekly:{year}-{week:02d}"
    old = ops._read_meta_json(key, {})
    if old:
        return dict(old, action=f"沿用 {old['day']} · " + old["action"])
    frames = load_history("ashare_peer")
    meta = {k: {"source":"research_qfq"} for k in frames}
    rolling = strategy_lab.run_comparison("ashare_peer", 5, track=False, _loaded=(frames, meta, []))
    from .research_session import present
    if not present():
        raise ValueError("工作台已关闭，暂停周验证")
    fusion = ensemble_lab.run_experiment("ashare_peer", 5, _frames=frames)
    if rolling["asof"] != day or fusion["asof"] != day or str(datetime.now(CST).date()) != day:
        raise ValueError("周验证日期不一致，等待补齐")
    candidate = next(x for x in fusion["rows"] if x["id"] == "ensemble")
    leader = strategy_lab.MODELS.get(rolling["winner"], "无胜出策略")
    verdict = ("预选无候选，未进入留出" if not rolling["winner"] else
               "通过留出" if rolling["qualified"] else "留出淘汰")
    exposure = fusion.get("exposure", {})
    gate = candidate.get("gate", {})
    hold = ("通过" if gate["holdout_passed"] else "未通过") if gate else "待核验"
    result = dict(day=day, bars=fusion["dates"], size=fusion["size"], horizon=5,
                  winner=leader, qualified=bool(rolling["qualified"]), grade=candidate["grade"],
                  passed=bool(candidate["passed"]), delta=fusion["delta"], research_only=True,
                  selection=verdict, folds=rolling.get("rows", []), candidate=candidate, hold=hold,
                  trials=fusion.get("trials"), counts=fusion.get("counts"), coverage=fusion.get("coverage"),
                  checks=exposure.get("checks", []), sensitivity=exposure.get("sensitivity", {}),
                  risk={name:exposure[name]["stats"] for name in ("oos","holdout") if exposure.get(name)},
                  action=f"{fusion['size']} 只 · {fusion['dates']} 日 · 滚动对照 {verdict} · 融合 {candidate['grade']} 级（留出{hold}）· 仅研究")
    ops._write_meta_json(key, result)
    return result


def performance(day):
    """End-of-day account equity movement, including unrealized P&L."""
    with closing(ops._connect()) as c:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE name='paper_nav_history'").fetchone():
            return []
        return [dict(row) for row in c.execute("""SELECT n.account_id, n.total_equity, n.max_drawdown_pct,
            (SELECT p.nav_date FROM paper_nav_history p WHERE p.account_id=n.account_id AND p.nav_date<n.nav_date
             ORDER BY p.nav_date DESC LIMIT 1) AS previous,
            round(n.total_equity-(SELECT p.total_equity FROM paper_nav_history p
             WHERE p.account_id=n.account_id AND p.nav_date<n.nav_date ORDER BY p.nav_date DESC LIMIT 1),2) AS change
            FROM paper_nav_history n WHERE n.nav_date=? ORDER BY n.account_id""", (day,))]


@contextmanager
def ai_scope(day, options, step):
    marker = _SCOPE.set((day, options, step))
    try:
        yield
    finally:
        _SCOPE.reset(marker)


def budget(day):
    return ops._read_meta_json("p19:ai:" + day, {"calls":0, "units":0, "steps":[]})


def bounded(payload):
    """Reserve each outbound request before sending, including retries and repairs.
    Units are UTF-8 request bytes + reserved output tokens, not a billing estimate.
    """
    scope = _SCOPE.get()
    if not scope:
        return payload
    day, options, step = scope
    flag = {"events":"ai_events", "daily_evolution":"ai_research",
            "reflection":"reflection", "analysis":"analysis"}.get(step)
    if not options.get(flag) or str(datetime.now(CST).date()) != day:
        raise ValueError("未启用对应 AI 功能或已跨日")
    payload = dict(payload, max_tokens=3072)
    units = len(json.dumps(payload, ensure_ascii=False).encode()) + 3072
    key = "p19:ai:" + day
    with closing(ops._connect()) as c, c:
        c.execute("BEGIN IMMEDIATE")
        prior = c.execute("SELECT value FROM app_meta WHERE key=?", (key,)).fetchone()
        usage = json.loads(prior[0]) if prior else {"calls":0, "units":0, "steps":[]}
        if (usage["calls"] >= options.get("ai_limit", 4)
                or usage["units"] + units > options.get("ai_units", 60000)):
            raise ValueError("当日自动 AI 请求或用量预算已达上限")
        usage["calls"] += 1
        usage["units"] += units
        usage["steps"].append(step)
        c.execute("INSERT OR REPLACE INTO app_meta(key,value) VALUES(?,?)", (key,json.dumps(usage)))
    return payload
