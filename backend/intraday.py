"""P17 intraday supervisor. No broker, paid model, or operating-system daemon."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager, closing
from datetime import datetime
import json
import logging
import sqlite3
import time
from uuid import uuid4

from . import holding_forecasts, intraday_market as market, paper_trading as paper, research_session
from .trading_calendar import CST, verified_session
from . import trade_reference

LOG = logging.getLogger(__name__)
DEFAULT = dict(pool_id="ashare_core", enabled=False, account_id=None, mode="advice", limit=6, cooldown=30, revision="")
TTL = 90


def now():
    return datetime.now(CST)


def _dump(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


@contextmanager
def db(write=False):
    with closing(paper._connect()) as conn, conn:
        if write:
            conn.execute("BEGIN IMMEDIATE")
        yield conn


def init():
    with db() as c:
        c.executescript(holding_forecasts.SCHEMA + """
        CREATE TABLE IF NOT EXISTS intraday_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, account_id INTEGER NOT NULL, day TEXT NOT NULL,
            revision TEXT NOT NULL, job TEXT NOT NULL, slot INTEGER NOT NULL,
            started TEXT NOT NULL, finished TEXT, state TEXT NOT NULL, result TEXT NOT NULL DEFAULT '{}',
            UNIQUE(account_id, day, revision, job, slot));
        CREATE INDEX IF NOT EXISTS intraday_by_day ON intraday_runs(account_id, day, job, id);
        CREATE TABLE IF NOT EXISTS intraday_fills (
            account_id INTEGER NOT NULL, day TEXT NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL,
            order_id INTEGER NOT NULL UNIQUE, run_id INTEGER NOT NULL, created TEXT NOT NULL,
            PRIMARY KEY(account_id, day, symbol, side));
        """)
    from . import pilot_lab
    with db(True) as c:
        pilot_lab.migrate(c,config(c),now())


def config(c):
    row = c.execute("SELECT value FROM app_meta WHERE key='p17'").fetchone()
    return {**DEFAULT, **json.loads(row[0])} if row else dict(DEFAULT)


def _save(c, cfg):
    cfg["revision"] = uuid4().hex
    c.execute("INSERT OR REPLACE INTO app_meta(key,value) VALUES ('p17',?)", (_dump(cfg),))
    c.execute("UPDATE intraday_runs SET state='cancelled' WHERE state IN ('pending','running','executing')")


def configure(account_id, mode, limit, cooldown, revision, pool_id=None):
    if pool_id is not None and pool_id not in ("ashare_core", "mixed_all", "etf_core"):
        raise ValueError("未知的盘中选股范围")
    if mode not in ("advice", "confirm", "auto") or not 1 <= limit <= 30 or not 5 <= cooldown <= 240:
        raise ValueError("运行方式或风控参数无效")
    with db(True) as c:
        current = config(c)
        pool_id = pool_id or current["pool_id"]
        if current["revision"] != revision:
            raise ValueError("其他页面已修改设置，请刷新后重试")
        if not c.execute("SELECT 1 FROM paper_accounts WHERE id=? AND status='active'", (account_id,)).fetchone():
            raise ValueError("无可用模拟账户")
        cfg = dict(account_id=account_id, pool_id=pool_id, enabled=True, mode=mode, limit=limit, cooldown=cooldown)
        _save(c, cfg)
    return cfg


def stop():
    with db(True) as c:
        cfg = dict(config(c), enabled=False, mode="advice")
        _save(c, cfg)
    return cfg


def reset_account(c, account_id):
    if not c.execute("SELECT 1 FROM sqlite_master WHERE name='intraday_runs'").fetchone():
        return
    if config(c)["account_id"] == account_id:
        _save(c, dict(DEFAULT))
    for table in ("intraday_runs","intraday_fills","holding_forecasts"):
        c.execute(f"DELETE FROM {table} WHERE account_id=?", (account_id,))


def _valid(c, cfg):
    current = config(c)
    return (current["enabled"] and current["revision"] == cfg["revision"]
            and current["account_id"] == cfg["account_id"] and research_session.present())


def _check_run(c, cfg, run_id, at, required_state):
    row = c.execute("SELECT * FROM intraday_runs WHERE id=?", (run_id,)).fetchone()
    if (not row or row["account_id"] != cfg["account_id"] or row["revision"] != cfg["revision"]
            or row["state"] != required_state or not _valid(c, cfg)):
        raise ValueError("任务已暂停、失效或已处理")
    if market.phase(at) != "live" or row["day"] != str(at.date()):
        raise ValueError("当前不在允许模拟成交的时段")
    if not 0 <= (at - datetime.fromisoformat(row["finished"])).total_seconds() <= TTL:
        raise ValueError("计划已过期，请等待下次评估")
    return row


def check_ticket(c, ticket, account, pos, symbol, side, qty, px, day, guard):
    """Repeat all volatile conditions inside the same write transaction as the fill."""
    at = now()
    cfg = ticket["config"]
    row = _check_run(c, cfg, ticket["run_id"], at, "executing")
    if (cfg["mode"] not in ("auto","confirm") or cfg["account_id"] != account["id"]
            or account["status"] != "active" or day != str(at.date())):
        raise ValueError("账户或交易日已变化")
    order = ticket["order"]
    if ((symbol, side, qty) != (order["symbol"],order["side"],order["qty"])
            or order not in json.loads(row["result"])["orders"]):
        raise ValueError("委托与原计划不一致")
    live = market.executable(ticket["quote"], order, at)
    if abs(live - px) > .00051:
        raise ValueError("对手价发生变化")
    if side == "buy" and (not guard or row["job"] != "model"):
        raise ValueError("买入缺少组合风控")
    if side=="buy" and order.get("short_version"):
        from .short_route import verified_record
        record = verified_record(c,account,day)
        q = ticket["quote"]
        if (pos or at.strftime("%H:%M")>="10:00" or not record or record["version"]!=order["short_version"]
                or order["short_strategy"].removeprefix("p24:") not in record["summary"]["ready"]
                or not market.positive(q.get("ask_qty")) or not market.positive(q.get("previous"))
                or px/q["previous"]>=1.09):
            raise ValueError("短线授权、盘口或追涨限制未通过复核")
    if side == "buy" and pos:
        active = holding_forecasts.signal(c, cfg, pos, account, at, ticket["quote"]["price"])
        if active.get("avoid_add"):
            raise ValueError("持仓双周期预测触发减仓保护，取消加仓")
    if row["job"] == "risk":
        if (not pos or pos["id"] != order["position_id"] or
                pos["total_qty"] != order["position_qty"] or pos["avg_cost"] != order["position_cost"]):
            raise ValueError("持仓或风控线已变化")
        if order.get("forecast_batch"):
            for price in (ticket["quote"]["price"], px):
                active = holding_forecasts.signal(c, cfg, pos, account, at, price)
                if (not active.get("triggered") or active.get("batch_key") != order["forecast_batch"]
                        or active["qty"] != qty or (pos["stop_loss_price"] and price <= pos["stop_loss_price"])
                        or (pos["take_profit_price"] and price >= pos["take_profit_price"])):
                    raise ValueError("预测、可卖数量或止盈条件变化，取消模拟减仓")
        else:
            column = "stop_loss_price" if order["reason"] == "止损" else "take_profit_price"
            if pos[column] != order["threshold"]:
                raise ValueError("持仓或风控线已变化")
    _check_limits(_fills_today(c, cfg, at), cfg, at, order)


def _fills_today(c, cfg, at):
    return c.execute("SELECT symbol,side,created FROM intraday_fills WHERE account_id=? AND day=?",
                     (cfg["account_id"], str(at.date()))).fetchall()


def _check_limits(fills, cfg, at, order):
    symbol, side = order["symbol"], order["side"]
    if len(fills) >= cfg["limit"]:
        raise ValueError("达到盘中模拟每日成交上限")
    for f in fills:
        if f["symbol"] == symbol:
            if f["side"] == side or side == "buy":
                raise ValueError("同日同向已成交或已卖出，禁止重复下单和买回")
            if (at - datetime.fromisoformat(f["created"])).total_seconds() < cfg["cooldown"]*60:
                raise ValueError("该标的处于冷却期")


def record_fill(c, ticket, order_id):
    c.execute("""INSERT INTO intraday_fills(account_id,day,symbol,side,order_id,run_id,created)
                 SELECT account_id,trade_date,canonical_key,side,id,?,created_at FROM paper_orders
                 WHERE id=? AND risk_status='passed'""", (ticket["run_id"],order_id))
    if not c.execute("SELECT changes()").fetchone()[0]:
        raise ValueError("盘中模拟成交登记失败")
    _link_audit(c, ticket["run_id"])


def _link_audit(c, run_id, errors=()):
    """Promote the preview on its first fill, atomically linking every entry to its model."""
    run = c.execute("SELECT account_id,job,result FROM intraday_runs WHERE id=?", (run_id,)).fetchone()
    if not run or run["job"] != "model":
        return
    executions = [dict(row) for row in c.execute(
        """SELECT o.* FROM intraday_fills f JOIN paper_orders o ON f.order_id=o.id
           WHERE f.run_id=? AND f.account_id=? ORDER BY o.id""", (run_id, run["account_id"]))]
    if not executions:
        return
    audit_id = json.loads(run["result"])["audit_id"]
    result = dict(executed_orders=executions, blocked=[{"detail": msg} for msg in errors], intraday_run=run_id)
    changed = c.execute("""UPDATE paper_rebalance_audit SET dry_run=0, result_json=?
                           WHERE id=? AND account_id=?""", (_dump(result), audit_id, run["account_id"]))
    if changed.rowcount != 1:
        raise ValueError("组合校验记录已失效")


def execute(run_id, *, automatic=False):
    with db(True) as c:
        cfg = config(c)
        if cfg["mode"] != ("auto" if automatic else "confirm"):
            raise ValueError("当前模式不允许此操作")
        row = _check_run(c, cfg, run_id, now(), "pending")
        plan = json.loads(row["result"])
        c.execute("UPDATE intraday_runs SET state='executing' WHERE id=?", (run_id,))
    guard = plan.get("guard")
    fills, errors = [], []
    try:
        prices = market.quotes([x["symbol"] for x in plan["orders"]])
        for order in plan["orders"]:
            if errors and order["side"] == "buy":
                errors.append("前序委托未通过，取消后续买入")
                break
            try:
                key = order["symbol"]
                quote = prices.get(key)
                px = market.executable(quote, order, now())
                ticket = dict(config=cfg, run_id=run_id, order=order, quote=quote)
                result = paper.place_paper_order(account_id=cfg["account_id"], symbol=key,
                    side=order["side"], qty=order["qty"], price=px, name=order["name"],
                    stop_loss_price=order.get("stop_loss_price"), take_profit_price=order.get("take_profit_price"),
                    source="auto_quant", rationale=f"[盘中模拟 #{run_id}] {order['reason']}",
                    portfolio_guard=guard, intraday_ticket=ticket)
                filled = result["order"]
                unit = "份" if market.parse_symbol(key).is_etf else "股"
                fills.append(f"#{filled['id']} {filled['name']} {filled['qty']} {unit} @ {filled['fill_price']}")
                if guard:
                    guard["last_order"] = filled["id"]
            except ValueError as exc:
                errors.append(f"{order['name']} · {exc}")
    except Exception as exc:
        errors.append(f"执行中断，请核对模拟成交记录 · {str(exc)[:120]}")
    errors.extend(plan.get("errors", []))
    plan.update(fills=fills, errors=errors)
    with db(True) as c:
        if errors:
            _link_audit(c, run_id, errors)
        c.execute("""UPDATE intraday_runs SET result=?, state=CASE WHEN state='cancelled' THEN state ELSE ? END
                     WHERE id=?""", (_dump(plan), "blocked" if errors else "filled", run_id))
    return dict(fills=fills, errors=errors)


def _positions(account):
    with db() as c:
        return [dict(x) for x in c.execute("SELECT * FROM paper_positions WHERE account_id=? AND total_qty>0", (account,))]


def risk(account):
    positions = _positions(account)
    quotes = market.quotes([p["canonical_key"] for p in positions])
    at = now()
    notes, orders, missing, levels, holdings = [], [], [], [], []
    for p in positions:
        key = p["canonical_key"]
        q = quotes.get(key)
        prior = p["last_buy_date"] and p["last_buy_date"] < str(at.date())
        qty = int(p["total_qty"] if prior else p["available_qty"])
        holdings.append(dict(symbol=key, name=p["name"], qty=p["total_qty"], available=qty,
                             stop=p["stop_loss_price"], target=p["take_profit_price"],
                             price=q["price"] if market.fresh(q, at) else None))
        if not market.fresh(q, at):
            missing.append(p["name"])
            continue
        sl, tp = p["stop_loss_price"], p["take_profit_price"]
        reason = "止损" if sl and q["price"] <= sl else "止盈" if tp and q["price"] >= tp else None
        if not reason:
            try:
                with db() as c:
                    cfg = config(c)
                    account_row = c.execute("SELECT * FROM paper_accounts WHERE id=?", (account,)).fetchone()
                    active = holding_forecasts.signal(c, cfg, dict(p, available_qty=qty), account_row, at, q["price"])
                if active:
                    holdings[-1]["pair"] = active.get("returns_pct")
                    holdings[-1]["forecast_note"] = active.get("note")
                if active.get("triggered") and active["qty"] > 0:
                    orders.append(dict(symbol=key,name=p["name"],side="sell",qty=active["qty"],
                        ref_price=q["price"],reason=active["note"],forecast_batch=active["batch_key"],
                        position_id=p["id"],position_qty=p["total_qty"],position_cost=p["avg_cost"]))
            except (ValueError, KeyError, TypeError, sqlite3.Error):
                notes.append(f"{p['name']} · 预测无法核对，保留独立止损止盈")
        cost = p["avg_cost"]
        pnl = f" · 浮动 {100*(q['price']/cost-1):+.2f}%" if cost else ""
        gap = f"（再跌 {100*(1-sl/q['price']):.2f}%）" if sl and q["price"] > sl else ""
        holdings[-1]["avg_cost"] = cost
        levels.append(f"{p['name']} · 现价 {q['price']}{pnl} · 止损 {sl or '未设'}{gap} · 止盈 {tp or '未设'}")
        if reason:
            if qty > 0:
                orders.append(dict(symbol=key,name=p["name"],side="sell",qty=qty,ref_price=q["price"],
                                   threshold=sl if reason=="止损" else tp,reason=reason,position_id=p["id"],
                                   position_qty=p["total_qty"], position_cost=p["avg_cost"]))
            else:
                notes.append(f"{p['name']} 触发{reason}，T+1 冻结")
    if missing:
        notes.append("缺少有效报价 · " + "、".join(missing))
    return dict(summary=f"持仓报价 {len(positions)-len(missing)}/{len(positions)} · 风险触发 {len(orders)}",
                holdings=holdings, notes=notes+levels, orders=orders, alerts=len(notes)+len(orders), warnings=notes)


def _refresh_held_data(account):
    # A 24 h TTL can expire between Friday and Monday. Never replace a
    # classification with a stub or refresh the whole stock universe here.
    from .fundamentals_store import sync_pool_fundamentals
    from .portfolio_risk import classifications
    held = {p["canonical_key"] for p in _positions(account)}
    if held:
        groups, _ = classifications(held)
        missing = sorted(held - groups.keys())
        if missing:
            sync_pool_fundamentals(symbols=missing, force_refresh=True, require_industry=True)


def model(account, at, pool_id="ashare_core"):
    plan = paper.run_auto_quant_rebalance(account_id=account, pool_id=pool_id, top_n=4,
        # The risk worker owns rolling exits and validates their batch again before a fill.
        model_type="prism_moe", dry_run=True, intraday_preview=True, allow_odd_lots=False,
        forecast_exit_mode="off")
    guard = plan["intraday_guard"]
    gate = plan["execution_gate"]
    orders = list(plan["sell_plan"])
    if gate["allow_buy"] and plan["data_freshness_ok"] and plan["mtm_refreshed"]:
        orders.extend(plan["buy_plan"])
    notes = [*plan["no_trade_reasons"][:2], *gate["reasons"]]
    if not gate.get("validation_passed"):
        notes.extend(gate.get("validation_reasons") or [])
    notes.extend(f"{x['name']} · {x['reason']}" for x in plan["skipped_t1"])
    notes.extend(x["note"] for x in plan["forecast_exits"] if x.get("note"))
    notes.extend(f"{x['name']} · {x['reason']}" for x in plan["hold_diagnostics"][:6])
    label = "隔夜风险" if at.strftime("%H:%M") >= "14:50" else "尾盘评估" if at.strftime("%H:%M") >= "14:30" else "组合复核"
    if not orders and not notes:
        notes.append("维持当前仓位，本轮没有符合条件的买卖信号")
    return dict(summary=f"{label} · 目标仓位 {plan['target_total_pct']}% · 回撤 {plan['portfolio_risk']['drawdown_pct']:.2f}%",
                notes=list(dict.fromkeys(notes)), orders=orders, guard=guard, audit_id=plan["audit_id"],
                ideas=market.model_ideas(plan, at))


def schedule(at):
    phase = market.phase(at)
    minutes = at.hour*60+at.minute
    if phase == "pre":
        return {"morning": 1}
    if phase == "auction":
        return {"auction": 1}
    if phase != "live":
        return {}
    return {"risk":minutes*2+at.second//30, "radar":minutes//5, "short":minutes//3, "minute":minutes,
            "model":100 if minutes >= 14*60+50 else minutes//15, "forecast":minutes//5}


def next_model(at):
    if market.phase(at) == "closed":
        return None
    slots = ("09:30", "09:45", "10:00", "10:15", "10:30", "10:45", "11:00", "11:15",
             "13:00", "13:15", "13:30", "13:45", "14:00", "14:15", "14:30", "14:45", "14:50")
    return next((t for t in slots if t > at.strftime("%H:%M")), None)


def _claim(cfg, at, job, slot):
    with db(True) as c:
        if not _valid(c,cfg):
            return None
        result = c.execute("""INSERT OR IGNORE INTO intraday_runs
            (account_id,day,revision,job,slot,started,state) VALUES (?,?,?,?,?,?,'running')""",
            (cfg["account_id"],str(at.date()),cfg["revision"],job,slot,at.isoformat(timespec="seconds")))
        return result.lastrowid if result.rowcount else None


def _previous(c, account, day, job):
    row = c.execute("""SELECT result,finished FROM intraday_runs WHERE account_id=? AND day=? AND job=?
                       AND finished IS NOT NULL AND state!='cancelled'
                       ORDER BY id DESC LIMIT 1""", (account,day,job)).fetchone()
    return (json.loads(row[0]),datetime.fromisoformat(row[1])) if row else ({},None)


def _opening_retry(cfg, job, at):
    # Only observations with no valid opening print may retry within their existing claim.
    if at.strftime("%H:%M") not in ("09:30", "13:00") or at.second >= 15:
        return False
    time.sleep(4)
    current = now()
    if (current.date()!=at.date() or current.strftime("%H:%M")!=at.strftime("%H:%M")
            or current.second>=25 or schedule(current).get(job)!=schedule(at).get(job)):
        return False
    with db() as c:
        return _valid(c,cfg)


def _work(cfg, job, at):
    account = cfg["account_id"]
    if job == "forecast":
        return holding_forecasts.refresh(cfg, at)
    if job == "risk":
        result = risk(account)
        positions = result.get("holdings")
        if (positions and not result.get("orders") and all(p.get("price") is None for p in positions)
                and _opening_retry(cfg,job,at)):
            result = risk(account)
            result["summary"] += " · 开盘复核 " + now().strftime("%H:%M:%S")
        return result
    if job == "model":
        # Retry only a preflight refusal. No second plan, claim or order may
        # be created, and the original 180 s execution deadline still applies.
        refreshed = False
        for delay in (0, 5, 10):
            if delay:
                time.sleep(delay)
                current = now()
                with db() as c:
                    if (not _valid(c, cfg) or current.date() != at.date()
                            or schedule(current).get("model") != schedule(at).get("model")
                            or not 0 <= (current-at).total_seconds() < 60):
                        raise RuntimeError("账户、时段或工作台已变化，取消内存重试")
            try:
                research_session.check_memory("screen", intraday=True)
                if not refreshed:
                    refreshed = True
                    try:
                        _refresh_held_data(account)
                    except Exception:
                        # The rebalance gate re-reads and rejects missing inputs.
                        LOG.warning("持仓基本面刷新未完成，继续独立风控", exc_info=True)
                    research_session.check_memory("screen", intraday=True)
                break
            except research_session.MemoryPressure:
                if delay == 10:
                    raise
        with db() as c:
            current = now()
            if (not _valid(c,cfg) or current.date() != at.date()
                    or schedule(current).get("model") != schedule(at).get("model")):
                raise RuntimeError("时段或账户已变化，取消本轮评估")
        return model(account, at, cfg["pool_id"])
    if job == "minute":
        from .minute_archive import collect
        snapshot = {}
        try:
            result = collect(cfg,at,snapshot=snapshot)
        except research_session.MemoryPressure:
            # Only the preflight guard may retry, never replay a published tick.
            research_session.release_after_research()
            current = now()
            with db() as c:
                if (not _valid(c,cfg) or current.isoformat()[:16]!=at.isoformat()[:16]
                        or current.second>=30 or snapshot):
                    raise
            result = collect(cfg,current,snapshot=snapshot)
        if snapshot and cfg["mode"]=="auto":
            try:
                from . import pilot_lab
                pilot_lab.observe(cfg,snapshot)
            except Exception:
                LOG.exception("P31 未通过，保留原分钟研究")
                result.setdefault("notes",[]).append("独立短线观察未完成，未创建新信号")
        if "minute" in result and at.hour<10:
            try:
                from .precision_forward import preview
                result["minute"]["precision"] = preview(at,cfg)
            except Exception:
                LOG.warning("P27 观察卡待核验，分钟归档已保留",exc_info=True)
        return result
    if job == "short":
        from .short_scan import scan
        return scan(at,_positions(account))
    if job == "morning":
        return market.morning()
    symbols = [x["canonical_key"] for x in _positions(account)]
    with db() as c:
        symbols.extend(r[0] for r in c.execute("SELECT canonical_key FROM watchlist"))
        prior, stamp = _previous(c,account,str(at.date()),job)
    previous = prior if stamp and (at-stamp).total_seconds()<420 else None
    try:
        return market.radar(symbols, now, previous, auction=job=="auction")
    except ValueError as exc:
        if job!="radar" or "无可用的当期报价" not in str(exc) or not _opening_retry(cfg,job,at):
            raise
        result = market.radar(symbols, now, previous)
        result["summary"] += " · 开盘复核 " + now().strftime("%H:%M:%S")
        return result


def _finish(cfg, run_id, job, at, result, failed=False):
    account = cfg["account_id"]
    end = now()
    day = str(at.date())
    state = "error" if failed else "observed"
    with db(True) as c:
        if (not _valid(c,cfg) or end.date() != at.date() or market.phase(at) != market.phase(end)
                or (at.hour < 12 <= end.hour)):
            c.execute("UPDATE intraday_runs SET state='cancelled' WHERE id=?", (run_id,))
            return False
        last, _ = _previous(c,account,day,job)
        if job in ("model","risk"):
            c.execute("""UPDATE intraday_runs SET state='expired' WHERE account_id=? AND day=?
                         AND job=? AND state='pending' AND id<?""", (account,day,job,run_id))
        if job in ("minute","short") and result.get("orders"):
            state, result = "error", dict(summary="观察任务不得生成委托")
        if result.get("orders") and (end-at).total_seconds() > 180:
            state = "error"
            result = dict(summary="评估耗时超过 3 分钟，已丢弃方案")
        orders = result.get("orders", [])
        if orders:
            result["alerts"] = len(orders)
            if cfg["mode"] != "advice":
                fills = _fills_today(c, cfg, end)
                eligible, errors = [], []
                for order in orders:
                    try:
                        _check_limits(fills, cfg, end, order)
                        if len(fills) + len(eligible) >= cfg["limit"]:
                            raise ValueError("达到盘中模拟每日成交上限")
                        if errors and order["side"] == "buy":
                            raise ValueError("前序委托未通过，本轮暂停买入")
                        eligible.append(order)
                    except ValueError as exc:
                        errors.append(f"{order['name']} · {exc}")
                result.update(orders=eligible, errors=errors)
                state = "pending" if eligible else "blocked"
        if state == "error":
            result["alerts"] = 1
        # Notify once on a change in the underlying signal, not every price tick.
        fingerprint = ([[x["symbol"], x["side"], x["qty"], x["reason"][:6]] for x in orders]
                       or result.get("warnings", result.get("notes")) or result["summary"])
        result["fingerprint"] = fingerprint
        result["notify"] = bool(result.get("alerts") and fingerprint != last.get("fingerprint"))
        c.execute("UPDATE intraday_runs SET finished=?,state=?,result=? WHERE id=?",
                  (end.isoformat(timespec="seconds"),state,_dump(result),run_id))
        if job=="risk" and at.minute==30 and at.second<30:
            c.execute("""DELETE FROM intraday_runs WHERE day<? AND job='risk'
                         AND state IN ('observed','expired','error','cancelled')""",
                      (str(at.date().replace(day=1)),))
    return state=="pending" and cfg["mode"]=="auto"


def tick(cfg, job, slot):
    at = now()
    if schedule(at).get(job) != slot:
        return
    run_id = _claim(cfg,at,job,slot)
    if not run_id:
        return
    try:
        result = _work(cfg,job,at)
    except Exception as exc:
        _finish(cfg,run_id,job,at,dict(summary=str(exc)[:220] or "评估失败"),True)
        return
    try:
        auto = _finish(cfg,run_id,job,at,result)
    except (TypeError, ValueError, KeyError, OverflowError):
        LOG.exception("盘中评估结果无效")
        _finish(cfg,run_id,job,at,dict(summary="评估数据异常，方案已拦截"),True)
        return
    if auto:
        execute(run_id, automatic=True)


def overview(guide=False):
    status = _overview(guide)
    if not guide or "desk" not in status:
        return status
    keys = [order["symbol"] for _, order, _ in trade_reference.candidates(status)]
    if not keys:
        return status
    # Never keep the SQLite read transaction open during the network request.
    try:
        prices = market.quotes(keys)
    except Exception:
        LOG.warning("参考卡暂时无法复核行情", exc_info=True)
        prices = {}
    # A stop, new run, fill or account change during the quote invalidates old plans.
    current = _overview(True)
    if "desk" in current and current["config"]["revision"] == status["config"]["revision"]:
        trade_reference.check(current, prices, now(), _check_limits)
    return current


def _overview(guide):
    at = now()
    phase = market.phase(at)
    with db() as c:
        c.execute("BEGIN")
        cfg = config(c)
        active = cfg["enabled"] and research_session.present()
        account = cfg["account_id"]
        args = (account,str(at.date()))
        fills = [dict(x) for x in c.execute("""SELECT f.order_id,f.run_id,f.symbol,f.side,f.created,o.name,o.qty,o.fill_price,o.net_amount,o.rationale
            FROM intraday_fills f JOIN paper_orders o ON o.id=f.order_id
            WHERE f.account_id=? AND f.day=? ORDER BY f.order_id DESC""",args)]
        for f in fills:
            f["etf"] = market.parse_symbol(f["symbol"]).is_etf
        updates = []
        for job in ("risk","model","forecast","radar","auction","morning","short","minute"):
            row = c.execute("""SELECT * FROM intraday_runs WHERE account_id=? AND day=? AND revision=?
                               AND job=? AND state!='cancelled' ORDER BY id DESC LIMIT 1""",
                            (*args,cfg["revision"],job)).fetchone()
            if not row:
                continue
            # Retain the previous holdings snapshot while refreshing, without re-offering old orders.
            previous_holdings = []
            if row["state"] == "running" and job == "risk":
                previous, timestamp = _previous(c, account, str(at.date()), job)
                if timestamp and 0 <= (at-timestamp).total_seconds() < 45:
                    previous_holdings = previous.get("holdings", [])
            r = json.loads(row["result"])
            state = row["state"]
            stamp = datetime.fromisoformat(row["finished"] or row["started"])
            elapsed = (at-stamp).total_seconds()
            if state=="pending" and (not active or phase!="live" or elapsed>TTL):
                state="expired"
            if state in ("running","executing") and elapsed>180:
                state="interrupted"
            if job=="minute" and r.get("minute"):
                audit = c.execute("SELECT value FROM app_meta WHERE key=?",
                                  ("minute:review:"+str(row["id"]),)).fetchone()
                if audit:
                    report = json.loads(audit[0])
                    if report["day"]==row["day"] and report["mode"]=="post_close_only":
                        r["minute"]["review"] = {k:report[k] for k in ("added","checked","live","missing")}
            updates.append(dict(id=row["id"], job=job, state=state, stamp=stamp.isoformat(timespec="seconds"),
                age=max(0, int(elapsed)),
                minute=r.get("minute",{}), watch=r.get("watch",{}), ideas=r.get("ideas", {}), holdings=r.get("holdings", previous_holdings),
                summary=r.get("summary",""), orders=r.get("orders",[]), notes=r.get("notes",[]),
                fills=r.get("fills",[]), errors=r.get("errors",[]), notify=r.get("notify") and elapsed<=60,
                remaining=max(0,int(TTL-elapsed))))
        status = dict(config=cfg, phase=phase, active=active, day=str(at.date()), updates=updates, fills=fills,
                    next_model=next_model(at), drift=market.DRIFT,
                    calendar_ready=at.year in market.CLOSURES, session_day=verified_session(at.date()))
        minute = c.execute("SELECT json_extract(value,'$.summary') FROM app_meta "
                           "WHERE key GLOB 'p25:minute:*' AND json_valid(value) ORDER BY key DESC LIMIT 1").fetchone()
        if minute and minute[0]:
            status["minute"] = json.loads(minute[0])
        replay = c.execute("SELECT json_extract(value,'$.summary') FROM app_meta "
                           "WHERE key GLOB 'p26:replay:*' AND json_valid(value) ORDER BY key DESC LIMIT 1").fetchone()
        if replay and replay[0]:
            status["replay"] = json.loads(replay[0])
        # The full six-offset tables are only needed on the visible paper tab.
        if guide:
            precision = c.execute("SELECT json_extract(value,'$.summary') FROM app_meta "
                                  "WHERE key GLOB 'p27:precision:*' AND json_valid(value) ORDER BY key DESC LIMIT 1").fetchone()
            status["precision"] = json.loads(precision[0]) if precision and precision[0] else None
        if guide:
            from . import pilot_lab
            status["pilot"] = pilot_lab.summary(c,cfg,at)
            audit = c.execute("SELECT value FROM app_meta WHERE key GLOB 'p28:gaps:*' ORDER BY key DESC LIMIT 1").fetchone()
            status["gap_audit"] = json.loads(audit[0]) if audit else None
            report = c.execute("SELECT value FROM app_meta WHERE key GLOB 'p28:comparison:*' "
                               "ORDER BY rowid DESC LIMIT 1").fetchone()
            if report:
                comparison = json.loads(report[0])
                status["pilot_tests"] = [dict(pool=x["pool"],label=x["label"],fills=x["hold"]["fills"],
                    net=x["hold"]["net"],reasons=x["reasons"]) for x in comparison["arms"].values()]
        if guide and active:
            acc = c.execute("SELECT * FROM paper_accounts WHERE id=? AND status='active'", (account,)).fetchone()
            if acc:
                fees = {k:acc[k] for k in ("commission_rate", "min_commission", "slippage_bps", "stamp_duty_rate")}
                positions = []
                for p in c.execute("SELECT * FROM paper_positions WHERE account_id=? AND total_qty>0", (account,)):
                    prior = p["last_buy_date"] and p["last_buy_date"] < str(at.date())
                    qty = p["total_qty"] if prior and verified_session(at.date()) else p["available_qty"]
                    positions.append(dict(symbol=p["canonical_key"], name=p["name"], qty=p["total_qty"],
                        available=qty, stop=p["stop_loss_price"], target=p["take_profit_price"],
                        etf=market.parse_symbol(p["canonical_key"]).is_etf))
                status["desk"] = dict(fees=fees, cash=acc["cash"], signals=[], wait=[], positions=positions,
                                      next_scan=trade_reference.next_scan(at, status["next_model"]))
        return status


def _read_config():
    with db() as c:
        return config(c)


async def loop():
    # Each lane has at most one in-flight worker. Slow model work never queues
    # old ticks or prevents the independent 30-second holdings scan.
    from . import pilot_lab, minute_recovery, pilot_volume
    running = {}
    seen = {}
    recovered = None
    while True:
        try:
            await asyncio.sleep(3)
            for key, task in list(running.items()):
                if task.done():
                    del running[key]
                    if not task.cancelled() and task.exception():
                        LOG.warning("盘中任务 %s 未完成: %s", key, task.exception())
                    elif key=="recovery" and not task.cancelled() and task.result():
                        recovered = seen[key][:10]
            if not research_session.present():
                continue
            at = now()
            due = schedule(at)
            if (not due and at.strftime("%H:%M")>="15:10" and recovered!=str(at.date())
                    and "recovery" not in running and seen.get("recovery")!=at.isoformat()[:16]):
                seen["recovery"] = at.isoformat()[:16]
                running["recovery"] = asyncio.create_task(asyncio.to_thread(minute_recovery.run,at))
            if (not due and at.strftime("%H:%M")>="15:10" and "pilot_volume" not in running
                    and seen.get("pilot_volume")!=at.date()):
                seen["pilot_volume"] = at.date()
                running["pilot_volume"] = asyncio.create_task(asyncio.to_thread(pilot_volume.after_close,at))
            if not due:
                continue
            cfg = await asyncio.to_thread(_read_config)
            if not cfg["enabled"]:
                continue
            pilot_slot = (cfg["revision"],int(at.timestamp())//15)
            if ("minute" in due and cfg["mode"]=="auto" and "pilot" not in running
                    and seen.get("pilot")!=pilot_slot):
                seen["pilot"] = pilot_slot
                running["pilot"] = asyncio.create_task(asyncio.to_thread(pilot_lab.monitor,cfg))
            for key,slot in due.items():
                # Reserve the shared compute lane for the 15-minute model first.
                # Do not consume the other job's slot until it really starts.
                # Risk and radar continue independently even during a memory retry.
                if key=="short" and cfg["pool_id"]=="etf_core":
                    continue
                if key in ("forecast", "model") and ("model" in running or "forecast" in running):
                    continue
                identity = (cfg["revision"],at.date(),slot)
                if key not in running and seen.get(key) != identity:
                    seen[key] = identity
                    running[key] = asyncio.create_task(asyncio.to_thread(tick,cfg,key,slot))
        except asyncio.CancelledError:
            for task in running.values():
                task.cancel()
            raise
        except (sqlite3.Error, ValueError, OSError):
            LOG.exception("盘中助手调度失败")
