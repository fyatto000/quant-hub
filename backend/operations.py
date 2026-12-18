"""Local operational diagnostics and an immutable daily scorecard."""
from collections import defaultdict
from contextlib import closing
from datetime import datetime
import math
import sqlite3
import pandas as pd

from . import exchange_calendar, research_session, system_ops as ops
from .trading_calendar import CST, future_sessions, verified_session


def calibration(rows):
    groups = defaultdict(list)
    for row in rows:
        p, actual = row["up_probability"],row["actual_return_pct"]
        if p is None or not 0<=p<=1 or actual is None or not math.isfinite(actual):
            continue
        groups[row["source_engine"],row["horizon_days"]].append((p,int(actual>0),row["hit"]))
    results = []
    for (model,h),group in sorted(groups.items()):
        n = len(group)
        hits = [hit for _,_,hit in group if hit in (0,1)]
        buckets = defaultdict(list)
        for p,y,_ in group:
            buckets[min(4,int(p*5))].append(p-y)
        results.append(dict(model=model,horizon=h,n=n,
            accuracy=round(100*sum(hits)/len(hits),2) if hits else None,
            brier=round(sum((p-y)**2 for p,y,_ in group)/n,4),
            gap=round(100*sum(abs(sum(ds)) for ds in buckets.values())/n,2)))
    return results


def alternatives(sales, day):
    """Matched cached close comparison. No simulated cash or trade history changes."""
    from .evolution_hub import _load_local_cached_ohlcv
    from .market_quality import require_uncontested
    cache, values = {}, []
    for order in sales:
        key,base = order["canonical_key"],order["trade_date"]
        try:
            end = str(future_sessions(base,5,verified=True)[-1].date())
            if end>day:
                continue
            require_uncontested(key,base,end)
            if key not in cache:
                cache[key] = _load_local_cached_ohlcv(key)
            df = cache[key]
            if df is None or df.attrs.get("fallback_bar"):
                continue
            d = df.set_index(pd.to_datetime(df.date).dt.strftime("%Y-%m-%d"))
            pair = d.loc[[base,end]]
            if len(pair)!=2 or (pair.volume<=0).any() or not all(math.isfinite(v) and v>0 for v in pair.close):
                continue
            change = float(pair.close.iloc[1]/pair.close.iloc[0]-1)
            values.append(dict(id=order["id"],symbol=key,day=base,end=end,change=round(100*change,2)))
        except (KeyError,ValueError,TypeError,AttributeError,OSError):
            continue
    return dict(checked=len(values),sample=len(sales),higher=sum(x["change"]>0 for x in values),
                examples=values[:5])


def daily(day):
    from . import forward_versions
    version = forward_versions.run(day)
    with closing(ops._connect()) as c:
        scores = calibration(c.execute("""SELECT source_engine,horizon_days,up_probability,actual_return_pct,hit
            FROM predictions WHERE status='settled' AND actual_date<=? AND actual_date>=date(?,'-90 days')
            AND substr(created_at,1,10)<actual_date AND target_date=actual_date""",(day,day)))
        fills = c.execute("""SELECT * FROM paper_orders WHERE trade_date=? AND risk_status='passed'""",(day,)).fetchall()
        sales = c.execute("""SELECT * FROM paper_orders WHERE trade_date<? AND risk_status='passed'
                         AND side='sell' ORDER BY id DESC LIMIT 30""",(day,)).fetchall()
    costs = round(sum(o["fee"]+o["tax"] for o in fills),2)
    slip = round(sum((1 if o["side"]=="buy" else -1)*(o["fill_price"]-o["ref_price"])*o["qty"] for o in fills),2)
    return dict(day=day,versions=version["versions"],pending=version["pending"],scores=scores,
                count=len(fills),costs=costs,slip=slip,exits=alternatives(sales,day),
                action=f"影子版本 {len(version['versions'])} · 90 日概率样本 {sum(s['n'] for s in scores)} 条 · 模拟成交 {len(fills)} 笔")


def status():
    from . import intraday, full_evolution
    now = datetime.now(CST)
    day = str(now.date())
    checks = []
    def add(name,good,detail):
        checks.append(dict(name=name,ok=bool(good),detail=detail))
    cal = exchange_calendar.status()
    add("交易日历",cal["ready"] and cal.get("ok",True),cal.get("message","等待工作台首次核验"))
    free = research_session.available_mb()
    add("可用内存",free is not None and free>=1024,f"{free} MB" if free is not None else "暂不可读")
    try:
        with closing(ops._connect()) as c:
            c.execute("PRAGMA query_only=ON")
            schema = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            needed = {"predictions","app_meta","meta_forecasts","paper_orders","intraday_runs","paper_positions"}
            missing = sorted(needed-schema)
            add("数据库结构",not missing,"核心表齐全" if not missing else "缺表 "+", ".join(missing))
            if not missing:
                for table,label in (("predictions","普通预测"),("meta_forecasts","五维预测")):
                    total, overdue = c.execute(f"""SELECT COUNT(*),SUM(target_date<?) FROM {table}
                        WHERE status='pending'""",(day,)).fetchone()
                    add(label,not overdue,f"待结算 {total} · 逾期 {overdue or 0}")
        info = intraday.overview()
        cfg = info["config"]
        add("盘中模拟",info["active"] or not cfg["enabled"],
            ("自动模拟" if cfg["mode"]=="auto" else "非自动模式")+
            (" · 已连接" if info["active"] else " · 暂停") + f" · 当日 {len(info['fills'])} 笔")
        report = full_evolution.report(day)
        if report:
            done = sum(x["ok"] for x in report["steps"].values())
            add("盘后进化",not report.get("fail_count"), f"{done}/{len(report['selected'])} 项成功"+
                (" · 执行中" if report["running"] else ""))
        else:
            add("盘后进化",not verified_session(now.date()) or now.hour<16,"今日尚无记录")
    except (sqlite3.Error,KeyError,TypeError,ValueError):
        add("本机数据读取",False,"读取异常，保留现有记录，请检查日志")
    return dict(calendar=cal,checks=checks,connected=research_session.present(),
                checked=now.isoformat(timespec="seconds"))
