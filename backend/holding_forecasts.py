"""Rolling pairs for the active simulator. These never overwrite review locks."""
from datetime import datetime
import json
import math
from uuid import uuid4

from . import intraday_market as market, research_session
from .trading_calendar import future_sessions

SCHEMA = """
CREATE TABLE IF NOT EXISTS holding_forecasts(
 account_id INTEGER NOT NULL, symbol TEXT NOT NULL, revision TEXT NOT NULL,
 position_id INTEGER NOT NULL, day TEXT NOT NULL, created_at TEXT NOT NULL,
 batch_key TEXT PRIMARY KEY, base_close REAL NOT NULL, payload TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS holding_latest ON holding_forecasts(
 account_id,symbol,revision,position_id,day,created_at);
"""


def latest(c, account, pos, revision, day):
    row = c.execute("""SELECT payload FROM holding_forecasts WHERE account_id=? AND symbol=?
        AND revision=? AND position_id=? AND day=? ORDER BY created_at DESC,rowid DESC LIMIT 1""",
        (account, pos["canonical_key"], revision, pos["id"], day)).fetchone()
    return json.loads(row[0]) if row else []


def usable(rows, at, price, max_age=1800):
    if not rows or not market.positive(price):
        return False
    age = (at - datetime.fromisoformat(rows[0]["created_at"])).total_seconds()
    return 0 <= age <= max_age and abs(price / rows[0]["base_close"] - 1) <= market.DRIFT


def _pair(data, key, at, quote):
    base = data["base_close"]
    if (data.get("fallback_bar", True) or data["base_date"] != str(at.date())
            or data["canonical_key"] != key or not market.positive(base)
            or not market.fresh(quote, at) or abs(quote["price"]/base-1) > market.DRIFT):
        raise ValueError("预测未对齐今日有效报价")
    items = sorted(data["horizons"], key=lambda x:x["horizon_days"])
    if [x["horizon_days"] for x in items] != [1, 2]:
        raise ValueError("缺少同批次 1 / 2 日预测")
    batch = uuid4().hex
    rows = []
    for item, target in zip(items, future_sessions(str(at.date()), 2, verified=True)):
        ret, prob = item["expected_return_pct"], item["up_probability"]
        if (not math.isfinite(ret) or ret <= -100 or not 0 <= prob <= 1
                or item["direction"] not in ("bullish","bearish","neutral")
                or item["target_date"] != target.date().isoformat()):
            raise ValueError("预测值或目标日无效")
        rows.append(dict(id=batch + "-" + str(item["horizon_days"]), batch_key=batch,
                         created_at=at.isoformat(timespec="seconds"), base_close=base, samples=data.get("sample_count"),
                         **{k:item[k] for k in ("horizon_days","target_date","direction",
                                               "expected_return_pct","up_probability")}))
    return rows


def refresh(cfg, started):
    from .kronos_service import kronos_service
    try:
        return _refresh(cfg, started, kronos_service)
    finally:
        research_session.release_predictor_if_needed(kronos_service, batch_finished=True)


def _refresh(cfg, started, kronos_service):
    from . import intraday as agent
    from .market_quality import require_uncontested
    account, revision = cfg["account_id"], cfg["revision"]
    positions = agent._positions(account)
    quotes = market.quotes([x["canonical_key"] for x in positions])
    day = str(started.date())
    # Do not let one volatile holding consume every budget-limited round.
    # Missing pairs first, then the oldest, rotating ties between five-minute slots.
    if positions:
        offset = (started.hour * 12 + started.minute // 5) % len(positions)
        positions = positions[offset:] + positions[:offset]
        with agent.db() as c:
            ages = {r[0]: r[1] for r in c.execute("""
                SELECT position_id, max(created_at) FROM holding_forecasts
                WHERE account_id=? AND revision=? AND day=? GROUP BY position_id
            """, (account, revision, day))}
        positions.sort(key=lambda p: ages.get(p["id"], ""))
    count = reused = 0
    notes = []
    for pos in positions:
        key = pos["canonical_key"]
        try:
            at = agent.now()
            with agent.db() as c:
                if (not agent._valid(c, cfg) or market.phase(at) != "live" or at.date() != started.date()
                        or (at-started).total_seconds() > 150):
                    notes.append("工作台、时段或任务已变化，等待下一轮")
                    break
                rows = latest(c, account, pos, revision, day)
            quote = quotes.get(key)
            if not market.fresh(quote, at):
                quote = market.quotes([key]).get(key)
            if not market.fresh(quote, agent.now()):
                raise ValueError("等待实时行情")
            if usable(rows, at, quote["price"], max_age=14*60):
                reused += 1
                continue
            research_session.check_memory("kronos", intraday=True)
            require_uncontested(key, day)
            data = kronos_service.resilient_forecast(key, horizons=[1,2], sample_count=12, force_refresh=True)
            if not market.fresh(quote, agent.now()):
                quote = market.quotes([key]).get(key)
            end = agent.now()
            if (end.date() != started.date() or (end-started).total_seconds() > 180
                    or market.phase(end) != "live" or (started.hour < 12 <= end.hour)):
                notes.append("预测已跨时段或超时")
                break
            rows = _pair(data, key, end, quote)
            with agent.db(True) as c:
                if not agent._valid(c, cfg):
                    break
                if not c.execute("""SELECT 1 FROM paper_positions WHERE account_id=? AND canonical_key=?
                        AND id=? AND total_qty=? AND avg_cost=?""",
                        (account,key,pos["id"],pos["total_qty"],pos["avg_cost"])).fetchone():
                    raise ValueError("持仓变化，等待下一轮")
                c.execute("""INSERT INTO holding_forecasts
                    (account_id,symbol,revision,position_id,day,created_at,batch_key,base_close,payload)
                    VALUES(?,?,?,?,?,?,?,?,?)""", (account,key,revision,pos["id"],day,rows[0]["created_at"],
                              rows[0]["batch_key"],rows[0]["base_close"],agent._dump(rows)))
            count += 1
        except Exception as exc:
            reason = str(exc)[:65] if isinstance(exc, (RuntimeError, ValueError)) and "://" not in str(exc) else "行情或模型暂不可用"
            notes.append(f"{pos['name']} · {reason}")
    return dict(summary=f"持仓双周期 {count+reused}/{len(positions)} · 新增 {count} · 沿用 {reused}",
                notes=notes, alerts=len(notes), orders=[])


def signal(c, cfg, pos, account, at, price):
    from .forecast_exit import forecast_exit
    from .market_data import parse_symbol
    from .market_quality import require_uncontested
    day = str(at.date())
    rows = latest(c, account["id"], pos, cfg["revision"], day)
    if not usable(rows, at, price):
        return {}
    require_uncontested(pos["canonical_key"], day)
    equity = float(account["cash"]) + c.execute(
        "SELECT COALESCE(SUM(total_qty*last_price),0) FROM paper_positions WHERE account_id=?",
        (account["id"],)).fetchone()[0]
    result = forecast_exit(c, dict(pos, last_price=price), account, mode="adaptive",
                           is_etf=parse_symbol(pos["canonical_key"]).is_etf,
                           day=day, now=at, equity=equity, pair=rows)
    return result
