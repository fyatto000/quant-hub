"""Observed opportunities, fills and early exits. Descriptive marks, never simulated profits."""
from collections import defaultdict
from contextlib import closing
from datetime import datetime
import json
import httpx

from . import system_ops as ops, intraday_market, board_service
from .data_providers import provider_registry
from .trading_calendar import CST, held_sessions

WINDOWS = (1,3,5)


def observations(c, day, account):
    orders = [dict(r) for r in c.execute("""SELECT canonical_key AS symbol,name,side,fill_price AS price,
               created_at AS stamp FROM paper_orders WHERE account_id=? AND trade_date=?
               AND risk_status='passed' ORDER BY id""",(account,day))]
    bought = {x["symbol"] for x in orders if x["side"]=="buy"}
    held = {row[0] for row in c.execute("SELECT canonical_key FROM paper_positions WHERE account_id=? AND total_qty>0",(account,))}
    seen = {}
    for row in c.execute("""SELECT result FROM intraday_runs WHERE account_id=? AND day=? AND job='short'
                            AND state='observed' ORDER BY id""",(account,day)):
        watch = json.loads(row[0]).get("watch",{})
        for card in watch.get("cards",[]):
            symbol = card["symbol"]
            if symbol in bought or symbol in held or symbol in seen:
                continue
            ref = card.get("verified",card)
            seen[symbol] = dict(symbol=symbol,name=card["name"],price=ref["price"],side="watch",
                                stamp=ref["stamp"],reason=card["reason"],verified="verified" in card)
    return [dict(x,day=day,marks={}) for x in orders+list(seen.values())]


def closing_marks(symbols,day):
    out = {}
    if not symbols:
        return out
    try:
        if provider_registry.available_ohlcv("tencent"):
            data = intraday_market.quotes(sorted(symbols))
        elif provider_registry.available_ohlcv("yfinance"):
            codes = {k.replace("XSHG:","sh").replace("XSHE:","sz").replace("BJSE:","bj"):k for k in symbols}
            data = {codes[k]:v for k,v in board_service._batch_tradingview(list(codes)).items()}
        else:
            return out
        for key,q in data.items():
            stamp = datetime.fromisoformat(q["quoted_at"]).astimezone(CST)
            if (str(stamp.date())==day and stamp.hour>=15 and stamp<=datetime.now(CST)
                    and intraday_market.positive(q["price"])):
                out[key] = q["price"]
    except (KeyError, ValueError, TypeError, OSError, RuntimeError, httpx.HTTPError):
        pass
    return out


def settle(tracking, day, prices):
    groups = defaultdict(list)
    for x in tracking:
        age = held_sessions(x["day"],day)
        if age not in WINDOWS:
            continue
        px = prices.get(x["symbol"])
        # Selling over holding has the opposite sign to subsequent price appreciation.
        change = (100*(px/x["price"]-1) if intraday_market.positive(px) and
                  intraday_market.positive(x["price"]) else None)
        if change is not None:
            change = round(change*(-1 if x["side"]=="sell" else 1),4)
        x["marks"][str(age)] = change
        groups[x["side"],age].append(change)
    result = []
    for (side,age),values in sorted(groups.items()):
        known = [v for v in values if v is not None]
        result.append(dict(side=side,days=age,count=len(known),total=len(values),
                           mean=round(sum(known)/len(known),3) if known else None,
                           positive=sum(v>0 for v in known)))
    return result


def review_day(day, account, previous, frames):
    with closing(ops._connect()) as c:
        today = observations(c,day,account)
    tracking = [x for x in previous if 0<held_sessions(x["day"],day)<=5]
    due = {x["symbol"] for x in tracking if held_sessions(x["day"],day) in WINDOWS}
    prices = {k:float(df.close.iloc[-1]) for pool in frames.values() for k,df in pool.items() if k in due}
    # Bounded lookups: if quotes are unavailable report coverage, never backfill a missed date.
    prices.update(closing_marks(sorted(due-prices.keys())[:210],day))
    result = settle(tracking,day,prices)
    return tracking+today,dict(results=result,observed=sum(x["side"]=="watch" for x in today),
                               sold=sum(x["side"]=="sell" for x in today),bought=sum(x["side"]=="buy" for x in today))


def diagnostic(c, cfg, day):
    from .profit_report import attribution
    from .short_lab import latest
    account = cfg["account_id"]
    acct = c.execute("SELECT * FROM paper_accounts WHERE id=?",(account,)).fetchone()
    if not acct:
        return {"issue":"未选定模拟账户"}
    watch = c.execute("""SELECT result FROM intraday_runs WHERE day=? AND revision=? AND account_id=?
                         AND job='short' AND state='observed' ORDER BY id DESC LIMIT 1""",
                      (day,cfg["revision"],account)).fetchone()
    scans = [dict(x) for x in c.execute("""SELECT job, state, count(*) AS count,min(started) AS first,max(started) AS last
               FROM intraday_runs WHERE account_id=? AND day=? GROUP BY job,state""",(account,day))]
    fills = [dict(x) for x in c.execute("""SELECT trade_date,created_at,canonical_key,side,qty,fill_price,net_amount,source
                FROM paper_orders WHERE account_id=? ORDER BY id DESC LIMIT 100""",(account,))]
    audits = [dict(x) for x in c.execute("""SELECT created_at,pool_id,model_type,json_extract(gate_json,'$.grade') AS grade,
                json_extract(gate_json,'$.allow_buy') AS allowed,json_extract(gate_json,'$.reasons') AS reasons
                FROM paper_rebalance_audit WHERE account_id=? AND created_at>=? ORDER BY id DESC LIMIT 50""",(account,day))]
    return dict(schema="p24-v1",day=day,settings={k:cfg[k] for k in ("account_id","enabled","mode","pool_id","limit","cooldown")},
                risk={k:acct[k] for k in acct.keys() if k not in ("id","name","created_at")},
                performance=attribution(c),scans=scans,fills=fills,audits=audits,
                watch=json.loads(watch[0]).get("watch") if watch else None,
                validation=latest(c).get("summary"))
