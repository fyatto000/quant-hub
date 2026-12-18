"""Read-only intraday inputs. Daily bars alone never authorize a paper fill."""
from datetime import datetime
import math

import httpx

from . import board_service
from .market_data import parse_symbol
from .trading_calendar import CST, CLOSURES, is_session

MAX_AGE = 45
DRIFT = .005


def phase(now):
    now = now.astimezone(CST)
    if now.year not in CLOSURES or not is_session(now.date()):
        return "closed"
    clock = now.strftime("%H:%M")
    if "09:15" <= clock < "09:25":
        return "pre"
    if "09:25" <= clock < "09:30":
        return "auction"
    if "09:30" <= clock < "11:30" or "13:00" <= clock < "14:57":
        return "live"
    if "11:30" <= clock < "13:00":
        return "lunch"
    return "closed"


def quotes(keys):
    mapping = {}
    for key in keys:
        p = parse_symbol(key)
        prefix = {"XSHG": "sh", "XSHE": "sz", "BJSE": "bj"}[p.venue]
        mapping[prefix+p.code] = p.canonical_key
    values = {}
    names = list(mapping)
    if names:
        with httpx.Client(trust_env=False, timeout=4, headers={"User-Agent":"Mozilla/5.0"}) as client:
            for i in range(0, len(names), 70):
                result = board_service._batch(client, names[i:i+70])
                values.update({mapping[k]: v for k, v in result.items()})
    return values


def positive(v):
    return isinstance(v, (int, float)) and math.isfinite(v) and v > 0


def fresh(q, now, auction=False):
    if not q or not positive(q.get("price")) or not positive(q.get("volume")):
        return False
    try:
        stamp = datetime.fromisoformat(q["quoted_at"])
        age = (now - stamp).total_seconds()
    except (ValueError, KeyError, TypeError):
        return False
    if auction:
        return 0 <= age <= 300 and phase(stamp) == "auction"
    return 0 <= age <= MAX_AGE and phase(stamp) == "live" and phase(now) == "live"


def executable(q, order, now):
    if not fresh(q, now):
        raise ValueError("报价缺失、超时或不在连续交易时段")
    ref = order["ref_price"]
    px = q.get("ask" if order["side"] == "buy" else "bid")
    if not positive(px) or not positive(ref):
        raise ValueError("缺少有效对手盘或参考价")
    if max(abs(px / ref - 1), abs(q["price"] / ref - 1)) > DRIFT + 1e-12:
        raise ValueError("报价偏离计划超过 0.5%，等待重新评估")
    if positive(q.get("bid")) and positive(q.get("ask")) and q["bid"] > q["ask"]:
        raise ValueError("盘口买卖价倒挂，暂停模拟成交")
    depth = q.get("ask_qty" if order["side"]=="buy" else "bid_qty")
    if depth is not None and (not positive(depth) or order["qty"] > depth):
        raise ValueError("对手盘可见数量不足，暂停整笔模拟成交")
    threshold = order.get("threshold")
    if threshold is not None:
        if order["reason"] == "止损" and q["price"] > threshold:
            raise ValueError("已脱离止损区间")
        if order["reason"] == "止盈" and q["price"] < threshold:
            raise ValueError("已脱离止盈区间")
    return px


def model_ideas(plan, at):
    """Keep research separate from the order list. Never turn blocked picks into tickets."""
    from .paper_trading import entry_levels
    from .strategy_policy import PortfolioPolicy

    gate = plan["execution_gate"]
    risk = plan["portfolio_risk"]
    policy = PortfolioPolicy(stop_loss_pct=plan["intraday_guard"]["settings"]["default_stop_loss_pct"])
    reasons = list(gate["reasons"])
    if not gate["allow_buy"] and not reasons:
        reasons.append("组合未通过开仓校验")
    buys = {o["symbol"]: o for o in plan["buy_plan"]}
    cards = []
    # Always include actual proposed entries, even if ranked below the first three.
    picks = [p for p in plan["intraday_picks"] if isinstance(p, dict)
             and isinstance(p.get("canonical_key"), str) and positive(p.get("last_close"))
             and p.get("last_date") == str(at.date()) and positive(p.get("rank"))]
    for pick in sorted(picks, key=lambda p: (p["canonical_key"] not in buys, p["rank"])):
        key = pick["canonical_key"]
        try:
            parsed = parse_symbol(key)
        except ValueError:
            continue
        if parsed.is_index or key != parsed.canonical_key:
            continue
        etf = parsed.is_etf
        if key not in buys and sum(x["etf"] == etf for x in cards) >= 3:
            continue
        px = pick["last_close"]
        stop, target = entry_levels(px, etf, policy)
        reason = next((s for s in risk["skipped"] if s.startswith(key)), "")
        if not reason and any(key in s for s in plan["anti_chase_skipped"]):
            reason = "短期涨幅过高，暂停追买"
        if not reason and any(key in s for s in plan["meta_gate_skipped"]):
            reason = "五维信号否决买入"
        drivers = pick.get("top_drivers") or []
        cards.append(dict(symbol=key, name=pick.get("name") or key, etf=etf, rank=pick["rank"],
                          price=px, stop=stop, target=target, reason=reason,
                          drivers=[x for x in drivers if isinstance(x, str)][:2]))
    account = plan["snapshot"]["account"]
    return dict(cards=cards, grade=gate.get("grade"), reasons=reasons,
                fees={k: account[k] for k in ("min_commission", "commission_rate", "slippage_bps")},
                cash=plan["snapshot"]["summary"]["cash"],
                validation=gate.get("validation_reasons", [])[:3],
                equity=plan["snapshot"]["summary"]["total_equity"])


def turnover_watch(data, universe):
    """Supplement model coverage with liquid instruments for observation only."""
    result = []
    for etf in (False, True):
        selected = [(k, q) for k, q in data.items() if k in universe and positive(q.get("amount"))
                    and parse_symbol(k).is_etf == etf]
        for k, q in sorted(selected, key=lambda x: -x[1]["amount"])[:3]:
            result.append(dict(symbol=k, name=q["name"], etf=etf, price=q["price"], pct=q["pct"],
                               turnover=round(q["amount"] / 10000, 2)))
    return result


def morning():
    from .meta_alpha import _fetch_domestic_flash_headlines, _filter_and_rank_headlines, _compute_global_macro_signal
    score, macro = _compute_global_macro_signal()
    headlines = _filter_and_rank_headlines(_fetch_domestic_flash_headlines(), set(), max_candidates=4)
    text = "外围数据不全" if macro.get("error") or macro.get("missing") else f"外围信号 {score:+.2f}"
    return dict(summary=f"{text} · 公开快讯 {len(headlines)} 条", notes=headlines)


def radar(symbols, now, previous=None, auction=False):
    from .quant_universe import get_pool_symbols
    universe = [parse_symbol(k).canonical_key for pool in ("ashare_peer", "etf_core")
                for k in get_pool_symbols(pool)]
    basket = list(dict.fromkeys([*symbols, *universe]))
    raw = quotes(basket)
    data = {k:q for k,q in raw.items() if fresh(q, now(), auction)}
    if not data:
        raise ValueError("无可用的当期报价，未生成信号")
    if auction:
        gaps = [(100*(q["opening"]/q["previous"]-1), q["name"]) for q in data.values()
                if positive(q.get("opening")) and positive(q.get("previous"))]
        gaps.sort(key=lambda x: abs(x[0]), reverse=True)
        return dict(summary=f"开盘价有效 {len(gaps)}/{len(basket)} · 仅观察",
                    notes=[f"{name} 跳空 {v:+.2f}%" for v,name in gaps[:6]])
    old = (previous or {}).get("sample", {})
    sample = {k:[x["price"],x["amount"]] for k,x in data.items()}
    movement = []
    amount = 0
    for k,q in data.items():
        if k in old:
            change = (q["price"]/old[k][0]-1)*100
            if q.get("amount") and old[k][1]:
                amount += max(0, q["amount"]-old[k][1])
            if abs(change) >= 1:
                movement.append((abs(change), f"{q['name']} 较上次扫描 {change:+.2f}%"))
        elif abs(q["pct"]) >= 5:
            movement.append((abs(q["pct"]), f"{q['name']} 日内 {q['pct']:+.2f}%"))
    sector, shifts = [], []
    catalog = board_service._catalog().get("boards", {})
    if not catalog:
        try:
            catalog = board_service.catalog()[0]["boards"]
        except RuntimeError:
            pass
    by_tdx = {{"XSHG":"sh","XSHE":"sz","BJSE":"bj"}[k.split(":")[0]]+k[-6:]: k for k in data}
    for item in catalog.values():
        if item["kind"] != "行业":
            continue
        members = [by_tdx[key] for key in item["members"] if key in by_tdx]
        if len(members) < 2:
            continue
        vals = [data[k]["pct"] for k in members]
        sector.append((sum(vals)/len(vals),item["name"],len(vals)))
        interval = [100*(data[k]["price"]/old[k][0]-1) for k in members if k in old]
        if len(interval) >= 2:
            shifts.append((sum(interval)/len(interval), item["name"]))
    sector.sort(reverse=True)
    notes = []
    if sector:
        notes.append("样本行业强度 · " + " / ".join(f"{n} {pct:+.2f}%（{count}只）" for pct,n,count in sector[:4]))
    if len(shifts) >= 2:
        strongest, weakest = max(shifts), min(shifts)
        notes.append(f"区间领涨跌 · {strongest[1]} {strongest[0]:+.2f}% / {weakest[1]} {weakest[0]:+.2f}%")
    if old:
        notes.append(f"同样本区间成交额增量 {amount/10000:.2f} 亿元")
    notes.extend(x[1] for x in sorted(movement, reverse=True)[:6])
    return dict(summary=f"自选与同业 {len(data)}/{len(basket)} · 上涨 {sum(q['pct']>0 for q in data.values())} · 异动 {len(movement)}",
                notes=notes, sample=sample, alerts=len(movement),
                ideas=dict(cards=turnover_watch(data, set(universe))))
