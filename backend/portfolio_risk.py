"""Paper-only exposure budgets. No broker access or model promotion."""
from __future__ import annotations

from collections import defaultdict
import math
import time

from .market_data import parse_symbol
from .strategy_policy import REGIME_LABELS, map_sentiment_cycle_to_regime

ETF_GROUP = "ETF 合计（未穿透）"
TRIM_TAG = "[组合降险]"


def _number(x):
    return type(x) in (int, float) and math.isfinite(x)


def build_budget(account, summary, market, stage, score, sentiment_cap, mode):
    """A risk overlay can only lower the account, sentiment and Meta-Alpha ceilings."""
    limit = float(account["max_industry_pct"])
    pause = float(account["drawdown_pause_pct"])
    vol_limit = float(account["target_vol_pct"])
    dd = max(0., -float(summary["max_drawdown_pct"]))
    market = market if isinstance(market, dict) else {}
    pool = market.get("regime")
    vol = market.get("ann_vol_pct")
    breadth = market.get("above_ma20_pct")
    valid = (isinstance(pool, str) and pool in REGIME_LABELS and _number(vol) and vol > 0
             and _number(breadth) and 0 <= breadth <= 100)
    cycle = map_sentiment_cycle_to_regime(stage)
    factors = []
    cap = float(sentiment_cap)
    if not valid or score is None or not cycle:
        regime = "unknown"
        cap = 0.
        factors.append("行情池风险指标或情绪不完整，禁止据此减仓")
    else:
        if "defense_bear" in (cycle, pool) or score < 30:
            regime = "defense_bear"
            cap = min(cap, 35.)
        elif "overheat" in (cycle, pool) or score >= 80:
            regime = "overheat"
            cap = min(cap, 55.)
        elif cycle == pool == "trend_bull":
            regime = "trend_bull"
        else:
            regime = "choppy_neutral"
            cap = min(cap, 65.)
        if vol > vol_limit:
            cap *= vol_limit / vol
            factors.append(f"池波动 {vol:.1f}% 超过预算 {vol_limit:g}%，按比例收紧")
    paused = dd >= pause
    if paused:
        cap = min(cap, float(account["max_total_pct"]) * .25)
        factors.append(f"净值回撤 {dd:.2f}% 达到 {pause:g}% 暂停线")
    elif dd >= pause / 2:
        cap *= .5
        factors.append(f"净值回撤达到 {pause/2:g}%，仓位预算减半")
    if mode == "adaptive":
        rotate = regime == "trend_bull" and dd < pause / 2 and vol <= vol_limit
        mode = "active_rotation" if rotate else "balanced"
    return {
        "version": "portfolio-v1", "regime": regime, "label": REGIME_LABELS.get(regime, "待核验"),
        "pool_regime": REGIME_LABELS.get(pool, "待核验") if valid else "待核验",
        "effective_mode": mode, "valid": regime != "unknown", "paused": paused,
        "drawdown_pct": dd, "pause_pct": pause, "ann_vol_pct": vol if valid else None,
        "target_vol_pct": vol_limit, "above_ma20_pct": breadth if valid else None,
        "industry_limit_pct": limit, "base_cap_pct": sentiment_cap, "target_pct": round(cap, 3),
        "notes": factors, "skipped": [], "trimmed": [], "unresolved": [],
    }


def classifications(symbols):
    """Read industry independently from the optional score-neutralization setting."""
    from .fundamentals_store import FUNDAMENTAL_TTL_SECONDS, load_fundamentals_df
    groups = {sym: ETF_GROUP for sym in symbols if parse_symbol(sym).is_etf}
    stocks = set(symbols) - groups.keys()
    risks = set()
    if stocks:
        rows = load_fundamentals_df(symbols=sorted(stocks)).to_dict("records")
        now = time.time()
        for row in rows:
            key = row.get("symbol")
            stamp = row.get("updated_ts")
            if (key not in stocks or not row.get("source") or row["source"] == "stub"
                    or not _number(stamp) or not 0 <= now - stamp <= FUNDAMENTAL_TTL_SECONDS
                    or not isinstance(row.get("has_risk_flag"), bool)):
                continue
            if row["has_risk_flag"]:
                risks.add(key)
            industry = row.get("industry")
            if isinstance(industry, str) and industry.strip() not in ("", "-", "--", "未知", "其他"):
                groups[key] = industry.strip()
    return groups, risks


def exposure(positions, groups, sales=()):
    sold = {s["symbol"]: s["qty"] for s in sales}
    totals = defaultdict(float)
    for p in positions:
        sym = p["canonical_key"]
        totals[groups.get(sym, "待核验")] += (p["total_qty"] - sold.get(sym, 0)) * p["last_price"]
    return totals


def trim_excess(positions, groups, equity, risk, sales, excluded):
    """Apply sector then overall caps to residual shares. Never stack sell orders."""
    orders = {s["symbol"]: s for s in sales}
    by_key = {p["canonical_key"]: p for p in positions}
    free = {sym: max(0, p["available_qty"] - orders.get(sym, {}).get("qty", 0))
            for sym, p in by_key.items() if sym not in excluded}
    # Avoid churn from fees or small price moves around the ceiling.
    tolerance = equity * .01

    def reduce(keys, amount, label):
        if amount <= tolerance:
            return
        keys = [k for k in keys if free.get(k, 0) > 0]
        available = sum(free[k] * by_key[k]["last_price"] for k in keys)
        if available <= 0:
            return
        fraction = min(1., amount / available)
        for sym in keys:
            p = by_key[sym]
            qty = min(free[sym], math.floor(free[sym] * fraction))
            if not qty:
                continue
            if sym not in orders:
                orders[sym] = dict(symbol=sym, name=p["name"], side="sell", qty=0,
                                   ref_price=p["last_price"], reason="")
                sales.append(orders[sym])
            order = orders[sym]
            order["qty"] += qty
            order["est_amount"] = round(order["ref_price"] * order["qty"], 2)
            order["reason"] = (order["reason"] + f" {TRIM_TAG} {label}超限，补减 {qty} 股").strip()
            free[sym] -= qty
            risk["trimmed"].append({"symbol": sym, "qty": qty, "reason": label})

    sector_cap = equity * risk["industry_limit_pct"] / 100
    for group, value in exposure(positions, groups, sales).items():
        reduce([k for k in by_key if groups[k] == group], value - sector_cap, group)
    remaining = sum(exposure(positions, groups, sales).values())
    reduce(by_key, remaining - equity * risk["target_pct"] / 100, "组合")


def check_buy(guard, account, positions, key, qty, ref_price, total_cost, high_water):
    """Repeat limits using the book under BEGIN IMMEDIATE, after any preceding fills."""
    groups = guard["groups"]
    if key not in groups or any(p["canonical_key"] not in groups for p in positions):
        raise ValueError("组合持仓已变化，请重新校验行业")
    sectors = defaultdict(float)
    single = ref_price * qty
    for pos in positions:
        sym = pos["canonical_key"]
        mark = ref_price if sym == key else pos["last_price"]
        sectors[groups[sym]] += mark * pos["total_qty"]
        if sym == key:
            single += mark * pos["total_qty"]
    sectors[groups[key]] += ref_price * qty
    value = sum(sectors.values())
    nav = float(account["cash"]) - total_cost + value
    peak = max(guard["peak"], float(high_water or 0))
    drawdown = round(100 * (1 - nav / peak), 2)
    pause = float(account["drawdown_pause_pct"])
    if drawdown >= pause or guard["drawdown_pct"] < pause / 2 <= drawdown:
        raise ValueError("成交后将触发新的回撤限制，请重新评估仓位")
    if nav <= 0 or value > nav * guard["target_pct"] / 100:
        raise ValueError("成交后将超过组合动态仓位上限")
    if single > nav * float(account["max_single_pct"]) / 100:
        raise ValueError("按最新价格估值将超过单标仓位上限")
    if sectors[groups[key]] > nav * float(account["max_industry_pct"]) / 100:
        raise ValueError("成交后将超过行业集中度上限")
