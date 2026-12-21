"""P23 append-only research. Never issues a ticket or mutates an account."""
from contextlib import closing
from datetime import date
from pathlib import Path
import hashlib
import json
import math

import pandas as pd

from . import expert_book as book, expert_signals as signals, forward_versions
from . import profit_lab as paired, profit_signals as ps, research_history as history
from . import research_session, shadow_lab as shadow, strategy_lab, system_ops as ops
from .fundamentals_store import point_in_time_fundamentals
from .trading_calendar import CLOSURES, future_sessions, verified_session

PREFIX = "p23:experts:"
LAB = paired.lab


def _previous(c):
    row = c.execute("SELECT value FROM app_meta WHERE key GLOB ? ORDER BY key DESC LIMIT 1",
                    (PREFIX+"*",)).fetchone()
    return json.loads(row[0]) if row else {}


def protocol(p22, rules):
    sources = [Path(m.__file__) for m in (signals,book)] + [Path(__file__)]
    hashes = {p.name:hashlib.sha256(p.read_text(encoding="utf8").encode()).hexdigest() for p in sources}
    return dict(version="p23-v1", sources=hashes, rules=rules, factors=p22["protocol"]["factors"],
                pools=p22["protocol"]["pools"], account=p22["protocol"]["account"])


def check(day):
    LAB._check(day)
    research_session.check_memory("expert_research",after_close=True)


def discovery(day,p22,previous):
    # Bounded, serial warm-up. Never place today's constituents into yesterday's pool.
    out = {}
    for pool in LAB.POOLS:
        check(day)
        old = previous.get(pool,{})
        meta = p22.get("expansion",{}).get("summary",{}).get(pool,{})
        members = meta.get("shortlist",[])
        pending = sorted(members,key=lambda s:old.get("seen",{}).get(s,""))
        seen = dict(old.get("seen",{}))
        data = dict(size=meta.get("size",0),screened=meta.get("screened",0),
                    seen=seen, status="无新增初筛标的")
        out[pool] = data
        if not pending:
            continue
        s = pending[0]
        seen[s] = day
        data.update(symbol=s)
        try:
            providers = history.available_sources()
            if not providers:
                raise ValueError("无可用行情源")
            frame = history._load(s,date.fromisoformat(day),providers[:1],enabled=history.enabled_sources())
            LAB.market_quality.require_uncontested([s],day)
            if pool=="ashare_core":
                known,risk = paired._fundamentals([s],day)
                if s not in known or s in risk:
                    raise ValueError("基本面未通过")
            if len(frame)<320 or str(frame.date.iloc[-1].date())!=day:
                raise ValueError("日线不足")
            data.update(status="仅观察",bars=len(frame),momentum=round(100*(frame.close.iloc[-1]/frame.close.iloc[-21]-1),3))
        except (OSError,RuntimeError,ValueError,KeyError,TypeError):
            data.update(status="长行情或基本面待核")
    return out


def new_state(models,rules):
    return dict(asof=None,due=None,books={m:book.new(rules) for m in models},
                stress={m:book.new(rules) for m in models if m!="PRISM"},
                lanes={m:dict(rounds=[],selected="reference",changes=[],window60=0.,window120=0.)
                       for m in models if m!="PRISM"})


def advance(state,rows,scores,edge,rules,day):
    last = state["asof"]
    indexes = {r["day"]:i for i,r in enumerate(rows)}
    for dt in pd.date_range(last or day, day)[1:]:
        if dt.year not in CLOSURES:
            raise ValueError("P23 等待确认交易日历")
        if not verified_session(dt.date()):
            continue
        d = str(dt.date())
        if d not in indexes:
            raise ValueError("P23 缺少结算日行情")
        i = indexes[d]
        for key in ("books","stress"):
            for model,b in state[key].items():
                book.execute(b,rows[i],rules,key=="stress")
                if d!=day:
                    book.plan(b,rows[i],{},rules,model,0.,False,observed=False)
        for m,lane in state["lanes"].items():
            forward_versions.mark(lane,d,state["books"][m]["nav"]/rules["initial_cash"])
        if d==state["due"]:
            base = state.pop("base")
            for m,lane in state["lanes"].items():
                def ret(key,name):
                    return state[key][name]["nav"]/base[key][name]-1
                lane["rounds"].append(dict(day=d,invested=state["books"][m]["invested"],
                                           reference=ret("books","PRISM"),candidate=ret("books",m),
                                           stress=ret("stress",m)))
            state["due"] = None
    freeze = not state["due"]
    if freeze:
        try:
            due = future_sessions(day,6,verified=True)[-1]
        except ValueError:
            freeze = False
        else:
            state.update(frozen=day,due=str(due.date()),base={})
            for key in ("books","stress"):
                state["base"][key] = {m:b["nav"] for m,b in state[key].items()}
                for b in state[key].values():
                    b["invested"] = bool(b["pos"])
    for key in ("books","stress"):
        for m,b in state[key].items():
            book.plan(b,rows[-1],scores[m][-1],rules,m,edge[-1],freeze)
    state["asof"] = day


def review(lane,rating,replays,day):
    reasons = list(rating["reasons"])
    if not (rating["passed"] and rating["grade"] in ("A","B") and rating["dsr_ok"]
            and rating["hold"]>0 and rating["periods"]>=12 and rating["starts"]["positive"]>=3):
        reasons.append("原评级、DSR 或留出门槛未通过")
    for label in ("oos","hold"):
        v = replays[label]
        if v["relative"]<=0:
            reasons.append(("样本外" if label=="oos" else "留出")+"未跑赢同池执行基准")
        if min(v["net"],v["stress"],v["ex_best"])<=0 or v["dd"] < -10:
            reasons.append(("样本外" if label=="oos" else "留出")+"净收益、压力、剔除最佳交易或回撤未通过")
    if sum(x>0 for x in replays["hold"]["regimes"].values())<2:
        reasons.append("留出期盈利状态不足两种")
    if reasons or lane["window60"]<-.08 or lane["window120"]<-.10:
        if lane["selected"]=="candidate":
            lane.update(selected="reference",last_change=len(lane["rounds"]))
            lane["changes"].append(dict(day=day,reason="回退影子基准"))
        lane["evaluated"] = len(lane["rounds"])
    else:
        forward_versions.decide(lane,day)
    if lane["selected"]!="candidate":
        reasons.append("独立前瞻未达标" if len(lane["rounds"])<12 else "尚未满足全部切换条件")
    return reasons


def evaluate(day,frames,etf,factors,trials,rules,state):
    panel,groups,coverage,prism,regimes = ps.reference_panel(frames,etf,factors,day)
    quality = {}
    flags = {} if etf else point_in_time_fundamentals(panel["symbols"],panel["dates"],quality=quality)[0]
    experts = signals.hypotheses(panel,etf,groups,quality)
    models,weights,edge = signals.models(panel,experts,prism,regimes,etf)
    rows = book.tape(panel,regimes,groups,flags,etf)
    n = len(rows)
    notes = {}
    for name,score in experts.items():
        check(day)
        days = int((score.count(axis=1)>=5).sum())
        weight = round(100*float(weights[name].iloc[-1]),2)
        stats = signals.grade(score,panel,trials) if days>=120 else {}
        if stats:
            # Standalone counterfactuals are recorded even for sleeping experts.
            # No retrospective winner is fed back into today's allocation.
            records = score.to_dict("records")
            stats["execution"] = {}
            for k,start,end in (("oos",int(.55*n),int(.8*n)), ("hold",int(.8*n),n)):
                args = rows,records,edge,rules,"A",start,end
                stats["execution"][k] = dict(book.replay(*args),stress=book.replay(*args,stress=True)["net"])
        notes[name] = dict(days=days, weight=weight, **stats)
    scores = {k:v.to_dict("records") for k,v in models.items()}
    state = state or new_state(models,rules)
    if set(state["books"])!=set(models):
        raise ValueError("P23 模型清单不一致")
    reports = {}
    for m,frame in models.items():
        check(day)
        rating = signals.grade(frame,panel,trials)
        replay = {}
        for key,start,end in (("oos",int(.55*n),int(.8*n)), ("hold",int(.8*n),n)):
            args = rows,scores[m],edge,rules,m,start,end
            replay[key] = book.replay(*args)
            replay[key]["stress"] = book.replay(*args,stress=True)["net"]
        reports[m] = dict(rating=rating,**replay)
    known,risk = paired.portfolio_risk.classifications(list(frames))
    rows[-1]["blocked"].update((set(frames)-known.keys())|risk)
    advance(state,rows,scores,edge,rules,day)
    for m,b in state["books"].items():
        info = reports[m]
        info.update(net=round(100*(b["nav"]/rules["initial_cash"]-1),4),
                    pending=list(b["buy"]),exits=b["sell"],holdings=list(b["pos"]),events=b["events"][-3:])
        if m!="PRISM":
            lane = state["lanes"][m]
            for key in ("oos","hold"):
                info[key]["relative"] = info[key]["net"]-reports["PRISM"][key]["net"]
            reasons = review(lane,info["rating"],info,day)
            info.update(selected=lane["selected"],samples=len(lane["rounds"]),reasons=reasons,
                        wins=sum(r["candidate"]>r["reference"] for r in lane["rounds"][-12:]),
                        stress=round(100*(state["stress"][m]["nav"]/rules["initial_cash"]-1),4))
    state["snapshot"] = dict(day=day, scores={m:{s:v for s,v in a[-1].items() if math.isfinite(v)}
                                               for m,a in scores.items()},
                             inputs={s:hashlib.sha256(pd.util.hash_pandas_object(f,index=False).values.tobytes()).hexdigest()
                                     for s,f in frames.items()})
    return state,dict(experts=notes,models=reports,regime=rows[-1]["state"],cap=round(100*rows[-1]["cap"],2),
                      due=state["due"],frozen=state.get("frozen"),coverage=coverage)


def run(day):
    check(day)
    if not strategy_lab._LOCK.acquire(blocking=False):
        raise ValueError("已有策略实验运行中")
    try:
        with closing(ops._connect()) as c:
            previous = _previous(c)
            if previous.get("day")==day:
                return previous["summary"]
            if previous.get("day","")>day:
                raise ValueError("P23 日期倒序")
            p22 = paired._previous(c)
            if p22.get("day")!=day or shadow._digest(p22["protocol"])!=p22["version"]:
                raise ValueError("等待当日 P22 归档")
            acc = c.execute("SELECT * FROM paper_accounts WHERE id=?",(p22["protocol"]["account"],)).fetchone()
            if not acc:
                raise ValueError("影子研究缺少费用基准")
            rules = {k:float(acc[k]) for k in book.RULES}
        frozen = protocol(p22,rules)
        version = shadow._digest(frozen)
        if previous and (shadow._digest(previous["protocol"])!=previous["version"] or previous["version"]!=version):
            raise ValueError("P23 研究条件变化，保留原版等待复核")
        factors = paired.frozen_factors(shadow.list_factors(),frozen["factors"])
        # All 14 hypotheses + five challengers + both controls count, even if dormant.
        trials = max(previous.get("trials",0),p22["trials"]+21)
        frames = LAB._load(day,frozen["pools"])
        states, lanes = {}, {}
        for pool in LAB.POOLS:
            check(day)
            if set(frames[pool])!=set(frozen["pools"][pool]):
                raise ValueError("P23 核心池成分不全")
            states[pool],lanes[pool] = evaluate(day,frames[pool],pool=="etf_core",factors,trials,rules,
                                               previous.get("states",{}).get(pool))
        queue = discovery(day,p22,previous.get("queue",{}))
        summary = dict(day=day,start=previous.get("summary",{}).get("start",day),research_only=True,
                       version=version[:12],lanes=lanes,trials=trials,
                       discovery={k:{n:v for n,v in item.items() if n!="seen"} for k,item in queue.items()},
                       action="股票 2 组 · ETF 3 组 · 仅影子对照")
        record = shadow._dump(dict(day=day,version=version,protocol=frozen,states=states,summary=summary,
                                   queue=queue,trials=trials))
        with closing(ops._connect()) as c,c:
            c.execute("BEGIN IMMEDIATE")
            LAB._check(day)
            if _previous(c).get("day")!=previous.get("day"):
                raise ValueError("前瞻记录已变化")
            c.execute("INSERT INTO app_meta(key,value) VALUES(?,?)",(PREFIX+day,record))
        return summary
    finally:
        strategy_lab._LOCK.release()
