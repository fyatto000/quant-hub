"""P24 only contributes sealed next-session candidates to the existing paper gate."""
import math

from . import short_lab as lab, shadow_lab as shadow, expert_book as book
from .paper_gate import evaluate_paper_gate
from .trading_calendar import matches_target


def eligible(info,lane):
    rating = info["rating"]
    rows = lane["rounds"][-12:]
    if not all(math.isfinite(x[k]) for x in rows for k in ("candidate","stress","reference")):
        return False
    if (info["reasons"] or rating.get("passed") is not True or rating.get("grade") not in ("A","B")
            or not rating["dsr_ok"] or rating["dsr"] < .5 or rating["periods"]<12
            or rating["p"]>.1 or rating["starts"]["positive"]<3 or rating["hold"]<=0 or rating["reasons"]
            or lane["selected"]!="candidate" or lane["window60"]<-.08 or lane["window120"]<-.10
            or len(rows)<12 or sum(x["invested"] for x in rows)<8
            or sum(x["candidate"]>x["reference"] for x in rows)<8):
        return False
    wealth = {k:math.prod(1+x[k] for x in rows) for k in ("candidate","stress","reference")}
    if wealth["candidate"]<=max(1,wealth["reference"]) or wealth["stress"]<=1:
        return False
    return all(min(info[k][f] for f in ("relative","net","stress","ex_best"))>0
               and info[k]["dd"]>=-10 for k in ("oos","hold")) and sum(
               x>0 for x in info["hold"]["regimes"].values())>=2


def verified_record(c, account, day):
    record = lab.latest(c)
    if not record or not matches_target(record["day"],1,day):
        return None
    seal = record.pop("seal")
    p23 = lab.parent._previous(c)
    spec = p23["protocol"]
    if (seal != shadow._digest(record) or record["day"]!=p23["day"]
            or record["source"]!=p23["version"] or shadow._digest(spec)!=p23["version"]
            or record["version"]!=lab.version(record["source"])
            or spec["account"]!=account["id"] or any(float(account[k])!=spec["rules"][k] for k in book.RULES)):
        return None
    for pool,symbols in spec["pools"].items():
        current = [lab.parent.LAB.universe.parse_symbol(x).canonical_key
                   for x in lab.parent.LAB.universe.get_pool_symbols(pool)]
        if current!=symbols:
            return None
    return record


def fallback(record, base, original, pool, day, meta, held, at, *, sentiment_ok, sent_date, stale_positions):
    # Fallback is possible ONLY for a clean PRISM assessment whose sole veto is its own grade.
    grade = original["grade"]
    if (not record or grade not in ("C","D") or original["allow_buy"] or original["freshness_issues"]
            or original["reasons"]!=[f"组合验证未通过（{grade}）"]
            or original.get("entry_monitor",{}).get("paused") is not False
            or base.get("rejected_factors") or base.get("model_type")!="prism_moe"
            or base.get("pool_id")!=pool or not matches_target(record["day"],1,day)
            or str(at.date())!=day or not "09:30"<=at.strftime("%H:%M")<"10:00"):
        return None
    for name in lab.STOCK+lab.ETF:
        if name not in record["summary"]["ready"]:
            continue
        group = "etf_core" if name in lab.ETF else "ashare_core"
        if pool not in (group,"mixed_all"):
            continue
        state = record["states"][group]
        info = record["summary"]["models"][name]
        if state.get("frozen")!=record["day"] or not eligible(info,state["lanes"][name]):
            continue
        pending = state["books"][name]["buy"]
        # Require an intersection with today's fully refreshed top ten. No re-ranking of existing holdings.
        picks = []
        for item in base["top_picks"]:
            key = item["canonical_key"]
            if key not in pending or key in held:
                continue
            budget = pending[key]["budget"]
            maximum = pending[key].get("max_qty",0)
            if not (math.isfinite(budget) and budget>0 and type(maximum) is int and maximum>0):
                continue
            picks.append(dict(item,rank=len(picks)+1,short_budget=budget,short_max_qty=maximum,top_drivers=[name]))
        if not picks:
            continue
        model = "p24:"+name
        ranks = {x["canonical_key"]:dict(rank=x["rank"],score=x["score"]) for x in picks}
        proposal = dict(base,top_picks=picks,all_ranks=ranks,model_type=model,
                        backtest=dict(validation_gate=info["rating"]))
        gate = evaluate_paper_gate(proposal,expected_td=day,model=model,pool=pool,sentiment_ok=sentiment_ok,
                                   sent_date=sent_date,stale_positions=stale_positions,meta=meta)
        if gate["allow_buy"]:
            gate.update(strategy=model,source_day=record["day"],version_id=record["version"],
                        original_gate=original,entry_monitor=original["entry_monitor"])
            return gate,picks
    return None


def owned_exits(c,account,day,record):
    """Only act on a position opened exclusively by this version of a P24 strategy."""
    if not record:
        return {}
    result = {}
    for row in c.execute("""SELECT p.canonical_key,p.total_qty,o.qty,o.rationale,o.trade_date
              FROM paper_positions p JOIN paper_orders o ON o.id=(SELECT MAX(id) FROM paper_orders
              WHERE account_id=p.account_id AND canonical_key=p.canonical_key AND side='buy'
              AND risk_status='passed') WHERE p.account_id=? AND p.total_qty>0""",(account,)):
        if row["trade_date"]>=day or row["total_qty"]>row["qty"]:
            continue
        for name in lab.STOCK+lab.ETF:
            if f"[p24:{name}@{record['version'][:12]}]" not in (row["rationale"] or ""):
                continue
            pool = "etf_core" if name in lab.ETF else "ashare_core"
            b = record["states"][pool]["books"][name]
            key = row["canonical_key"]
            if key in b["sell"] or key not in b["pos"]:
                result[key] = f"P24 {name} · "+b["sell"].get(key,"影子持仓已退出")
    return result
