"""Paper exits using a paired, locked Kronos forecast. No buy authorization."""
from datetime import datetime, timedelta
import math
import sqlite3

from .trading_calendar import CST, CLOSURES, future_sessions, verified_session as is_session


def sell_amounts(price: float, qty: int, account: dict, is_etf: bool) -> tuple:
    fill = round(price * (1 - float(account["slippage_bps"]) / 10000), 4)
    gross = round(fill * qty, 2)
    fee = round(max(float(account["min_commission"]), gross * float(account["commission_rate"])), 2)
    tax = 0.0 if is_etf else round(gross * float(account["stamp_duty_rate"]), 2)
    return fill, gross, fee, tax, round(gross - fee - tax, 2)


def reduce_qty(available: int, pct: int) -> int:
    # The paper simulator permits whole shares. Never exceed the selected fraction.
    return available * pct // 100


def reduced_today(conn: sqlite3.Connection, account_id: int, symbol: str, day: str) -> bool:
    return conn.execute(
        """SELECT 1 FROM paper_orders WHERE account_id=? AND canonical_key=? AND trade_date=?
           AND source='auto_quant' AND side='sell' AND risk_status='passed'
           AND instr(rationale, '[预测止盈]') > 0 LIMIT 1""", (account_id, symbol, day)
    ).fetchone() is not None


def forecast_exit(conn: sqlite3.Connection, pos: dict, account: dict, *, mode: str, is_etf: bool,
                  day: str, now: datetime, equity: float, pair=None) -> dict:
    symbol = pos["canonical_key"]
    result = dict(symbol=symbol, name=pos["name"], mode=mode, triggered=False, qty=0)
    if reduced_today(conn, account["id"], symbol, day):
        return dict(result, already_reduced=True, note="今日已执行过预测止盈")
    now = now.astimezone(CST)
    if day != now.date().isoformat() or not is_session(now.date()) or now.strftime("%H:%M") < "09:30":
        return dict(result, note="没有当日交易时段的预测")
    targets = future_sessions(day, 2)
    if any(dt.year not in CLOSURES for dt in targets):
        return dict(result, note="预测跨出已核对交易日历，暂停提前止盈")
    try:
        rows = pair if pair is not None else conn.execute(
            """SELECT id,batch_key,created_at,horizon_days,target_date,direction,base_close,
                      expected_return_pct,up_probability FROM predictions
               WHERE symbol=? AND base_date=? AND status='pending' AND source_engine='Kronos-GPU'
                 AND horizon_days IN (1,2) ORDER BY horizon_days""", (symbol, day)
        ).fetchall()
    except sqlite3.OperationalError:
        return dict(result, note="未取得可核对的批量预测")
    if (len(rows) != 2 or [r["horizon_days"] for r in rows] != [1, 2]
            or not rows[0]["batch_key"] or rows[0]["batch_key"] != rows[1]["batch_key"]
            or rows[0]["base_close"] != rows[1]["base_close"]):
        return dict(result, note="缺少同批次 1 日和 2 日预测")
    result["prediction_ids"] = [r["id"] for r in rows]
    result["batch_key"] = rows[0]["batch_key"]
    price = float(pos["last_price"])
    changes, probabilities = [], []
    for row, target in zip(rows, targets):
        try:
            ts = datetime.fromisoformat(row["created_at"]).astimezone(CST)
            expected = float(row["expected_return_pct"])
            prob = float(row["up_probability"])
            base = float(row["base_close"])
        except (ValueError, TypeError):
            return dict(result, note="预测字段缺失")
        if (ts > now or ts.date() != now.date() or ts.strftime("%H:%M") < "09:30"
                or row["target_date"] != target.date().isoformat()
                or (ts.hour < 15 and (now.hour >= 15 or now - ts > timedelta(minutes=30)))):
            return dict(result, note="预测已过期或目标日期不匹配")
        if (not math.isfinite(expected) or not math.isfinite(base) or base <= 0 or price <= 0
                or not 0 <= prob <= 1 or expected <= -100):
            return dict(result, note="预测数值无效")
        # Probability is relative to the forecast base, not a materially different new mark.
        if abs(price / base - 1) > .005:
            return dict(result, note="现价偏离预测基准超过 0.5%，请重新预测")
        changes.append((base * (1 + expected / 100) / price - 1) * 100)
        probabilities.append(prob)
    result.update(returns_pct=[round(v, 2) for v in changes], up_probabilities=probabilities)
    if (any(row["direction"] != "bearish" or row["expected_return_pct"] >= 0 for row in rows)
            or max(probabilities) > .35 or max(changes) > -.5 + 1e-9):
        return dict(result, note="两个期限未同时达到看跌阈值")
    available = int(pos["available_qty"])
    # Two cumulative forecasts are correlated. The larger decline sets the alert,
    # and the second horizon must confirm weakness. Never compound reductions.
    depth = -min(changes)
    if depth < 2.0 - 1e-9:
        return dict(result, note=f"预计最大跌幅 {depth:.2f}% 未达 2%，仅提示")
    result["avoid_add"] = mode != "alert"
    if not available:
        return dict(result, note="T+1 冻结，无可卖股数")
    net_all = sell_amounts(price, available, account, is_etf)[-1] - float(pos["avg_cost"]) * available
    if net_all <= 0:
        return dict(result, note="扣除费用和滑点后未盈利")
    # A stress estimate, not a probability-weighted P&L or a second independent model.
    stress = price * available * depth / 100
    giveback = stress / net_all
    equity_risk = price * int(pos["total_qty"]) * depth / 100 / max(equity, 1)
    strong = max(changes) <= -2 + 1e-9 and max(probabilities) <= .25
    high_risk = giveback >= .5 or equity_risk >= .005 or strong
    pct = {"full": 100, "half": 50}.get(mode, 50 if high_risk else 30)
    qty = reduce_qty(available, pct)
    result.update(target_pct=pct, giveback_pct=round(giveback*100, 1),
                  equity_risk_pct=round(equity_risk*100, 3), strong=strong)
    if qty == 0:
        return dict(result, note="T+1 冻结或可卖数量不足，未安排卖出")
    proceeds = sell_amounts(price, qty, account, is_etf)[-1]
    if price * qty * depth / 100 <= price * qty - proceeds:
        return dict(result, note="情景跌幅不足以覆盖本次卖出成本")
    net = round(proceeds - float(pos["avg_cost"]) * qty, 2)
    result["net_profit"] = net
    if net <= 0:
        return dict(result, note="扣除费用和滑点后未盈利")
    note = (f"[预测止盈] 1 日 / 2 日相对现价 {changes[0]:+.2f}% / {changes[1]:+.2f}%，"
            f"上涨概率 {probabilities[0]:.0%} / {probabilities[1]:.0%}，"
            f"若按较大跌幅回落，可卖部分预计回吐净浮盈 {giveback:.0%}，持仓对账户净值影响 {equity_risk:.2%}。"
            f"按可卖数量减仓 {qty/available:.0%}，卖出 {qty} 股预计净盈利 ¥{net:,.2f}")
    return dict(result, triggered=True, qty=qty if mode != "alert" else 0, note=note)
