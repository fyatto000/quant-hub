"""P10: forward-only changes in shadow budgets. P9 supplies independent unit returns."""
import math
from statistics import mean

import pandas as pd


VERSION = "allocation-v1"
MULTIPLIER = {"collecting": 1., "normal": 1., "watch": .5, "paused": 0., "probe": .5, "strong": 1.25}


def new(keys, capital, day):
    unit = capital / len(keys)
    return {"version": VERSION, "start": day, "initial": capital, "reserve": 0.,
            "activated": None, "rollback": None, "log": [],
            "rows": {k: {"value": unit, "reference": unit, "nav": None, "history": [],
                         "stage": "collecting", "reason": "等待有效前瞻样本", "since": 0}
                     for k in keys}}


def score_ic(snapshot, data, entry, exit_day):
    """Rank correlation on the originally scheduled open-to-open interval.
    Diagnostic only. No substitution of a later, more favourable exit day.
    """
    scores = snapshot.get("ranks", {})
    pairs = []
    for key, score in scores.items():
        frame = data[key]
        if entry not in frame.index or exit_day not in frame.index:
            continue
        bars = frame.loc[[entry, exit_day]]
        if "volume" in bars and (bars.volume <= 0).any():
            continue
        a, b = bars.open
        if all(math.isfinite(x) and x > 0 for x in (a, b)):
            pairs.append((score, b/a - 1))
    n = len(pairs)
    ic = None
    if n >= max(5, .8 * snapshot.get("pool_size", len(scores))):
        ranks = pd.DataFrame(pairs).rank()
        if ranks.nunique().min() > 1:
            ic = round(float(ranks[0].corr(ranks[1])), 6)
    return {"n": n, "ic": ic, "entry": str(entry.date()), "exit": str(exit_day.date())}


def _net(history, key):
    return math.prod(1 + e[key] for e in history) - 1


def _classify(row):
    history = row["history"]
    stage = row["stage"]
    if len(history) < 12:
        return "collecting", "等待 12 期已成交且有有效 IC 的结算"
    recent = history[-6:]
    ic = mean(r["ic"] for r in recent)
    prior = mean(r["ic"] for r in history[:-6])
    net, half = _net(recent, "guard"), _net(recent, "half")
    lag = sum(r["guard"] < r["half"] for r in recent)
    row["metrics"] = {"ic": ic, "prior": prior, "net": net, "half": half, "lag": lag}
    weak = ic <= 0 and net < 0 and net < half and lag >= 4
    last = history[-3:]
    healthy = (_net(last, "guard") > max(0, _net(last, "half"))
               and sum(r["ic"] > 0 for r in last) >= 2)
    if stage == "paused":
        if row["since"] >= 3 and healthy:
            return "probe", "新增三期恢复，按半份预算试运行"
        return "paused", "暂停分配，继续跟踪原组合"
    if weak:
        return "paused", "近六期 IC 非正、净亏损且至少四期跑输半仓"
    if stage == "probe":
        if row["since"] < 3:
            return "probe", "试运行满三期后复核"
        if not healthy:
            return "paused", "试运行未通过，重新暂停"
        return "normal", "试运行通过，恢复常规预算"
    if ic <= 0 or prior - ic >= .10 or (net < 0 and net < half):
        return "watch", "近期 IC 转弱或亏损且跑输半仓"
    if (ic >= .05 and net > max(0, half) and lag <= 2
            and _net(recent, "stress") > 0 and _net(history, "guard") > 0):
        return "strong", "排名有效，近六期领先半仓且双倍成本后盈利"
    return "normal", "保持原组合预算"


def _log(policy, day, key, detail, **fields):
    policy["log"].append(dict(day=day, key=key, detail=detail, **fields))
    policy["log"] = policy["log"][-40:]


def _observe(policy, key, event, day):
    row = policy["rows"][key]
    if not event.get("invested"):
        return
    label = event.get("ranking", {})
    row["latest"] = label
    if label.get("ic") is None:
        _log(policy, day, key, "排名样本不足或无差异，本期不参与评估")
        return
    row["history"] = (row["history"] + [dict(event["returns"], ic=label["ic"], day=day)])[-12:]
    row["since"] += 1
    stage, reason = _classify(row)
    if stage != row["stage"]:
        _log(policy, day, key, reason, before=row["stage"], after=stage)
        row["since"] = 0
    row.update(stage=stage, reason=reason)


def _totals(policy):
    rows = policy["rows"].values()
    return (policy["reserve"] + sum(r["value"] for r in rows),
            sum(r["reference"] for r in rows))


def _targets(policy):
    # Fund extra exposure only out of actual reductions. Never borrow.
    total, reference = _totals(policy)
    base = {k: total*r["reference"]/reference for k, r in policy["rows"].items()}
    if policy["rollback"]:
        return base
    targets, bonus = {}, {}
    for k, r in policy["rows"].items():
        factor = MULTIPLIER[r["stage"]]
        targets[k] = base[k] * min(1., factor)
        bonus[k] = max(0., min(base[k]*(factor-1), .35*total-base[k]))
    requested = sum(bonus.values())
    fraction = min(1., max(0., total-sum(targets.values()))/requested) if requested else 0.
    return {k: t + fraction*bonus[k] for k, t in targets.items()}


def _allocate(policy, free, day):
    rows = policy["rows"]
    targets = _targets(policy)
    total, reference = _totals(policy)
    old = {k: rows[k]["value"] for k in free}
    retained = {k: min(old[k], targets[k]) for k in free}
    cash = policy["reserve"] + sum(old[k]-retained[k] for k in free)
    demand = sum(targets[k]-retained[k] for k in free)
    fraction = min(1., cash/demand) if demand else 0.
    policy["reserve"] = max(0., cash-demand*fraction)
    for k in free:
        value = retained[k] + fraction*(targets[k]-retained[k])
        rows[k]["value"] = value
        if abs(value-old[k]) >= .005:
            if not policy["activated"]:
                policy.update(activated=day, peak=total, ratio_peak=total/reference)
            _log(policy, day, k, "回滚至同期对照权重" if policy["rollback"] else "调整下期预算",
                 amount=round(value-old[k], 2))
    if not math.isclose(_totals(policy)[0], total, rel_tol=1e-10):
        raise ValueError("影子预算资金不守恒，取消本次写入")


def update(policy, books, event):
    if policy["version"] != VERSION:
        raise ValueError("影子分配规则版本不一致")
    day = event["day"]
    for k, record in event["records"].items():
        row = policy["rows"][k]
        if row["nav"] is None:  # Older P9 cycle already underway on upgrade.
            continue
        nav = books[k]["accounts"]["guard"]["nav"]
        growth = nav / row["nav"]
        if not math.isfinite(growth) or growth <= 0:
            raise ValueError("影子持仓估值无效")
        for field in ("value", "reference"):
            row[field] *= growth
        row["nav"] = nav
        if "returns" in record:
            _observe(policy, k, record, day)
            row["nav"] = None
    total, reference = _totals(policy)
    if policy["activated"] and not policy["rollback"]:
        policy["peak"] = max(total, policy["peak"])
        policy["ratio_peak"] = max(total/reference, policy["ratio_peak"])
        relative = total/reference / policy["ratio_peak"] - 1
        drawdown = total / policy["peak"] - 1
        if relative <= -.03 or drawdown <= -.08:
            reason = "相对对照回撤达 3%" if relative <= -.03 else "动态组合回撤达 8%"
            policy["rollback"] = dict(day=day, reason=reason, relative=relative, drawdown=drawdown)
            _log(policy, day, None, reason + "，停止动态分配")
    if not event["catchup"]:
        _allocate(policy, sorted(k for k, b in books.items() if b["cycle"] is None), day)
    event["allocation"] = {"dynamic": round(total, 2), "reference": round(reference, 2),
                           "reserve": round(policy["reserve"], 2)}


def report(policy, books):
    total, reference = _totals(policy)
    target = _targets(policy)
    rows = []
    cash = policy["reserve"]
    for k in sorted(policy["rows"]):
        r = policy["rows"][k]
        cycle = books[k]["cycle"]
        invested = 0.
        if r["nav"] is not None and cycle:
            invested = sum(cycle["plans"]["guard"]["positions"].values()) / r["nav"]
        cash += r["value"] * (1 - invested)
        rows.append({"key": k, "stage": r["stage"], "reason": r["reason"], "samples": len(r["history"]),
                     "value": round(r["value"], 2), "target": round(target[k], 2),
                     "weight": 100*r["value"]/total, "metrics": r.get("metrics"), "latest": r.get("latest")})
    return {"version": VERSION, "start": policy["start"], "activated": policy["activated"],
            "rollback": policy["rollback"], "dynamic": round(total, 2), "reference": round(reference, 2),
            "reserve": round(policy["reserve"], 2), "cash": round(cash, 2),
            "excess": 100*(total-reference)/policy["initial"], "rows": rows, "log": policy["log"][::-1]}
