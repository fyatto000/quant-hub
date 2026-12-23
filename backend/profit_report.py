"""P22 read-only attribution. Keep grades scoped to their pool, model and purpose."""
from contextlib import closing
import json
import math
import sqlite3

from . import system_ops as ops


def attribution(c):
    from .intraday import config
    cfg = config(c)
    account = cfg.get("account_id")
    if not account:
        return {}
    rows = c.execute("""WITH flow AS (
            SELECT canonical_key, MAX(name) AS name, SUM(net_amount) AS flow,
                   SUM(CASE WHEN side='buy' THEN qty ELSE -qty END) AS balance
            FROM paper_orders WHERE account_id=? AND risk_status='passed' GROUP BY canonical_key)
        SELECT f.*, COALESCE(p.total_qty,0) AS qty, p.last_price, p.stop_loss_price, p.updated_at
        FROM flow f LEFT JOIN paper_positions p ON f.canonical_key=p.canonical_key AND p.account_id=?""",
        (account,account))
    items = []
    for row in rows:
        if row["qty"] != row["balance"] or (row["qty"] and not (row["last_price"] or 0)>0):
            return dict(account=account,issue="持仓与成交流水未对齐，暂停归因")
        price = row["last_price"] or 0.
        pnl = row["flow"] + row["qty"]*price
        if not math.isfinite(pnl):
            return dict(account=account,issue="持仓估值异常")
        items.append(dict(symbol=row["canonical_key"],name=row["name"],pnl=round(pnl,2),
                          held=bool(row["qty"]),stop=row["stop_loss_price"],price=price,
                          stamp=row["updated_at"]))
    items.sort(key=lambda r:r["pnl"])
    losses = -sum(min(r["pnl"],0) for r in items)
    top = items[0] if losses else None
    return dict(account=account, pool=cfg["pool_id"], items=items,
                total=round(sum(r["pnl"] for r in items),2),
                concentration=round(-100*top["pnl"]/losses,1) if top else 0,
                leader=top["symbol"] if top else None)


def snapshot(c):
    from .profit_lab import _previous
    acct = attribution(c)
    account = acct.get("account")
    gates = []
    for pool in dict.fromkeys((acct.get("pool"),"ashare_core")):
        row = c.execute("""SELECT created_at,gate_json FROM paper_rebalance_audit
                    WHERE account_id=? AND pool_id=? AND model_type='prism_moe' ORDER BY id DESC LIMIT 1""",
                    (account,pool)).fetchone()
        if row:
            gate = json.loads(row[1])
            reasons = (gate.get("validation_reasons") or []) + (gate.get("reasons") or [])
            gates.append(dict(pool=pool,day=row[0][:16].replace("T"," "),grade=gate.get("grade"),
                              reasons=list(dict.fromkeys(reasons)), allowed=gate.get("allow_buy") is True))
    def latest(prefix):
        row = c.execute("SELECT value FROM app_meta WHERE key GLOB ? ORDER BY key DESC LIMIT 1",
                        (prefix+"*",)).fetchone()
        return json.loads(row[0]) if row else {}
    weekly = latest("p20:weekly:")
    daily = latest("p16:")
    step = daily.get("steps",{}).get("daily_evolution",{}).get("summary",{})
    model = c.execute("""SELECT started,state,result FROM intraday_runs WHERE job='model' AND account_id=?
                         ORDER BY id DESC LIMIT 1""",(account,)).fetchone()
    scan = {}
    if model:
        data = json.loads(model["result"])
        scan = dict(stamp=model[0][:16].replace("T"," "), state=model[1], summary=data.get("summary"),
                    notes=data.get("notes",[])[:10])
    return dict(account=acct, gates=gates, scan=scan, replay=latest("p26:replay:").get("summary"),
                precision=latest("p27:precision:").get("summary"),
                minute=latest("p25:minute:").get("summary"),
                short=latest("p24:short:").get("summary"), experts=latest("p23:experts:").get("summary"),
                paired=_previous(c).get("summary"),
                daily=dict(day=daily.get("day"),action=step.get("action"),promoted=step.get("promoted")),
                weekly=dict(day=weekly.get("day"),grade=weekly.get("grade"),
                            reasons=weekly.get("candidate",{}).get("reasons",[])))


def overview():
    try:
        with closing(ops._connect()) as c:
            c.execute("PRAGMA query_only=ON")
            c.execute("BEGIN")
            return snapshot(c)
    except (sqlite3.Error,ValueError,KeyError,TypeError,AttributeError):
        return {"issue":"诊断数据暂不可用，原有研究记录不受影响"}
