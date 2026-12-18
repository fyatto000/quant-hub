"""Read-only, short-lived price checks for the paper desk. No order submission."""
from datetime import datetime, timedelta

from . import intraday_market as market
from .forecast_exit import sell_amounts
from .performance import buy_amounts
from .trading_calendar import verified_session


def next_scan(at, slot):
    if slot:
        return f"今天 {slot}"
    day = at.date()
    if not verified_session(day) or at.strftime("%H:%M") >= "09:30":
        day += timedelta(days=1)
    while day.year in market.CLOSURES:
        if verified_session(day):
            return f"{day:%m-%d} 09:30"
        day += timedelta(days=1)
    return "等待交易日历核实"


def candidates(status):
    """Only the latest lane plans. A fill is evidence of a simulation, never a new ticket."""
    if not status["active"] or status["phase"] != "live":
        return
    mode = status["config"]["mode"]
    seen = set()
    for run in status["updates"]:  # risk first
        if run["job"] not in ("risk", "model") or run["remaining"] <= 0:
            continue
        for order in run["orders"]:
            key = order["symbol"]
            if key in seen:
                continue
            fill = next((f for f in status["fills"] if f["run_id"] == run["id"]
                         and f["symbol"] == key and f["side"] == order["side"]), None)
            if fill:
                if run["state"] not in ("filled", "blocked"):
                    continue
            elif (mode, run["state"]) not in (("advice", "observed"), ("confirm", "pending")):
                continue
            seen.add(key)
            yield run, order, fill


def check(status, prices, at, check_limits):
    cfg = status["config"]
    desk = status["desk"]
    fees = desk["fees"]
    cash_left = desk["cash"]
    for run, order, fill in candidates(status):
        key, side, qty = order["symbol"], order["side"], order["qty"]
        etf = market.parse_symbol(key).is_etf
        holding = next((p for p in desk["positions"] if p["symbol"] == key), None)
        try:
            if not fill:
                check_limits(status["fills"], cfg, at, order)
                if len(status["fills"]) + len(desk["signals"]) >= cfg["limit"]:
                    raise ValueError("已达到本轮可用模拟笔数")
                if side == "sell" and (not holding or holding["available"] < qty):
                    raise ValueError("可卖数量不足或仍在冻结")
            elif any(f["symbol"] == key and f["order_id"] > fill["order_id"] for f in status["fills"]):
                raise ValueError("已有后续成交")
            q = prices.get(key)
            px = market.executable(q, order, at)
            stamp = datetime.fromisoformat(q["quoted_at"])
            close = at.replace(hour=11, minute=30, second=0, microsecond=0) if at.hour < 12 else (
                at.replace(hour=14, minute=57, second=0, microsecond=0))
            until = min(close, stamp + timedelta(seconds=market.MAX_AGE),
                        at + timedelta(seconds=run["remaining"]))
            seconds = int((until - at).total_seconds())
            if seconds < 1:
                raise ValueError("报价或方案已过期")
            if side == "buy":
                amount = buy_amounts(px, qty, fees)[-1]
                if not fill and amount > cash_left:
                    raise ValueError("可用现金不足，等待资金复核")
                if order.get("stop_loss_price") and q["price"] <= order["stop_loss_price"]:
                    raise ValueError("已触及止损线")
                if order.get("take_profit_price") and q["price"] >= order["take_profit_price"]:
                    raise ValueError("已触及止盈线")
            else:
                amount = sell_amounts(px, qty, fees, etf)[-1]
            if not fill and side == "buy":
                cash_left = round(cash_left - amount, 2)
            desk["signals"].append(dict(symbol=key, name=order["name"], etf=etf, side=side,
                qty=qty, amount=amount, price=px, last=q["price"], ref=order["ref_price"],
                reason=order["reason"], stop=order.get("stop_loss_price"), target=order.get("take_profit_price"),
                available=holding["available"] if holding and not fill else None,
                quote_time=stamp.strftime("%H:%M:%S"), until=until.strftime("%H:%M:%S"),
                seconds=seconds, filled=fill and fill["order_id"]))
        except ValueError as exc:
            desk["wait"].append(f"{order['name']} · {exc}")
