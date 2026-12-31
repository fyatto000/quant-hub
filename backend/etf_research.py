"""P36: three fixed ETF rules on long history. Offline after a short download, CPU only, no orders.

python -m backend.etf_research download      about 110 small requests, resumable
python -m backend.etf_research run           report in data/long/p36.md and p36.json
python -m backend.etf_research forward       refetch and report only the sessions after the P36 data

rotate5   the live P24 formula, best 4 of the core pool, reviewed every 5 sessions
rotate20  the same formula, reviewed every 20 sessions, sold only after leaving the best 8
trend     six assets in equal slots, each held only above its 200-session average, otherwise in bonds
"""
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta
import json
import math
import sys
import time

import numpy as np
import pandas as pd

from . import backtest_engine as bt, long_history as store, long_research as lr
from .market_data import parse_symbol
from .quant_universe import ETF_CORE_SYMBOLS

FIELDS = "date,open,close,preclose,volume,tradestatus"
BASKET = ("510300", "510500", "159915", "510880", "518880", "513100")
BOND = "511010"
# The trend rule also gets 2006-2013, before most of these funds existed, with price indexes in their place.
INDEXES = {"sh.000300": "沪深300", "sh.000905": "中证500", "sh.000015": "上证红利", "sh.000016": "上证50", "sz.399005": "中小100"}
BOND_INDEX = "sh.000012"
START = "2005-01-01"
AVERAGE, MIN_BARS, MIN_POOL = 200, 120, 8
SPLIT = pd.Timestamp("2020-01-01")
SEEN_TO = pd.Timestamp("2026-12-30")  # Last session of the P36 test. Later sessions are new to every rule.
COST = lr.COMMISSION + lr.SLIPPAGE  # One way. Funds pay no stamp duty.
DIVIDEND = .02 / 244                # Price indexes leave dividends out, which would flatter staying in bonds.
CASH = .02 / 244
RULES = {"rotate5": "现有轮动（5 日）", "rotate20": "现有轮动放慢（20 日）", "trend": "趋势配置"}


def source_code(symbol):
    key = parse_symbol(symbol).canonical_key
    return ("sh." if key.startswith("XSHG") else "sz.") + key[-6:]


def _clean(raw):
    """Total-return prices from each day's official previous close, which already reflects payouts and splits."""
    out = pd.DataFrame({"date": pd.to_datetime(raw["date"])})
    for col in ("open", "close", "preclose", "volume"):
        out[col] = pd.to_numeric(raw[col], errors="coerce")
    ok = raw["tradestatus"].ne("0") & out[["open", "close", "preclose"]].gt(0).all(axis=1) & out["volume"].gt(0)
    out = out[ok].drop_duplicates("date").sort_values("date").reset_index(drop=True)
    out["events"] = (out["preclose"] / out["close"].shift(1) - 1).abs().gt(.002)
    growth = (out["close"] / out["preclose"]).cumprod()
    out["adj_open"], out["adj_close"] = out["open"] * growth / out["close"], growth
    return out[["date", "adj_open", "adj_close", "events"]]


def download(source=None, end=None, pause=.05, log=print, folder=None):
    source = source or store.Baostock()
    folder = folder or store.ROOT / "etf"
    marker = folder / "target.json"
    folder.mkdir(parents=True, exist_ok=True)
    end = end or (json.loads(marker.read_text(encoding="utf-8"))["end"] if marker.exists()
                  else (date.today() - timedelta(days=1)).isoformat())
    marker.write_text(json.dumps({"end": end}), encoding="utf-8")
    for code in [*dict.fromkeys(source_code(s) for s in (*ETF_CORE_SYMBOLS, *BASKET, BOND)), *INDEXES, BOND_INDEX]:
        path = folder / f"{code}.parquet"
        if path.exists():
            continue
        parts = [source.rows("query_history_k_data_plus", code, FIELDS, start_date=a, end_date=b, frequency="d", adjustflag="3")
                 for a, b in store._periods(START, end)]
        parts = [p for p in parts if len(p)]
        frame = _clean(pd.concat(parts, ignore_index=True)) if parts else pd.DataFrame(columns=["date", "adj_open", "adj_close", "events"])
        store._write(frame, path)
        log(f"{code} {len(frame)} 根" + (f"，自 {frame['date'].iloc[0].date()}" if len(frame) else ""))
        time.sleep(pause)


def load(folder=None):
    folder = folder or store.ROOT / "etf"
    frames = {}
    for code in [*dict.fromkeys(source_code(s) for s in (*ETF_CORE_SYMBOLS, *BASKET, BOND)), *INDEXES, BOND_INDEX]:
        path = folder / f"{code}.parquet"
        if not path.exists():
            raise FileNotFoundError("ETF 历史尚未下载完成，请先运行 python -m backend.etf_research download")
        frames[code] = pd.read_parquet(path)
    return frames


def check(frames):
    problems = []
    needed = [source_code(s) for s in (*BASKET, BOND)]
    last = max((f["date"].iloc[-1] for f in frames.values() if len(f)), default=None)
    info = {}
    for code, f in frames.items():
        if code in INDEXES or code == BOND_INDEX:
            continue
        info[code] = dict(bars=len(f), start=str(f["date"].iloc[0].date()) if len(f) else None, payouts=int(f["events"].sum()) if len(f) else 0)
        if len(f) < 250:
            problems.append(f"{code} 只有 {len(f)} 根日线")
            continue
        if f["date"].iloc[-1] < last - pd.Timedelta(days=15):
            problems.append(f"{code} 只更新到 {f['date'].iloc[-1].date()}")
        jumps = int(f["adj_close"].pct_change().abs().gt(.21).sum())
        if jumps:
            problems.append(f"{code} 有 {jumps} 次超过 21% 的单日涨跌，拆分可能未复权")
    late = [c for c in needed if len(frames[c]) and frames[c]["date"].iloc[0] > pd.Timestamp("2015-01-01")]
    if late:
        problems.append(f"{'、'.join(late)} 历史不足，趋势配置无法从 2015 年前开始")
    if len(frames["sh.510880"]) and not frames["sh.510880"]["events"].any():
        problems.append("红利 ETF 没有任何分红记录，昨收价可能未除息")
    indexes = [c for c in INDEXES if len(frames[c]) and frames[c]["date"].iloc[0] < pd.Timestamp("2008-01-01")]
    if len(indexes) < 3 or "sh.000300" not in indexes:
        problems.append(f"2008 年前可用的指数只有 {len(indexes)} 个")
    return dict(end=str(last.date()) if last is not None else None, etf=info, early_indexes=indexes,
                early_bond="国债指数" if len(frames[BOND_INDEX]) else "固定 2% 年化", problems=problems)


def table(frames, codes, dividend=0.):
    """Aligned adjusted open and close. A session without a bar keeps the last close and cannot be traded."""
    days = pd.DatetimeIndex(sorted(set().union(*(frames[c]["date"] for c in codes))))
    wide = lambda col: pd.DataFrame({c: frames[c].set_index("date")[col] for c in codes}).reindex(days).astype(float)
    open_, close = wide("adj_open"), wide("adj_close")
    if dividend:
        growth = pd.Series(np.cumprod(np.full(len(days), 1 + dividend)), index=days)
        open_, close = open_.mul(growth, axis=0), close.mul(growth, axis=0)
    return days, open_, close


def add_bond(open_, close, frame=None):
    """Bonds are the parking place of every rule. Sessions before their first bar earn a fixed cash rate."""
    ret = pd.Series(np.nan, index=close.index)
    overnight = pd.Series(np.nan, index=close.index)
    if frame is not None and len(frame):
        f = frame.set_index("date")
        last = f["adj_close"].reindex(close.index.union(f.index)).ffill()
        ret = (last / last.shift(1) - 1).reindex(close.index)
        overnight = (f["adj_open"] / last.shift(1) - 1).reindex(close.index)
        overnight = overnight.where(ret.notna())
    before = ret.isna()
    level = (1 + ret.fillna(CASH)).cumprod()
    start = level.shift(1).fillna(1.)
    return open_.assign(bond=(start * (1 + overnight)).mask(before, start)), close.assign(bond=level)


def rotation_score(close):
    """The P24 formula from short_lab.lanes, copied because that file is frozen by its forward ledger."""
    rank = lambda f: f.rank(axis=1, pct=True)
    daily = close.pct_change(fill_method=None)
    sigma = daily.rolling(20).std().replace(0, np.nan)
    score = (.4 * rank(close.pct_change(20, fill_method=None) / sigma) + .35 * rank(close.pct_change(5, fill_method=None))
             + .25 * rank(-daily.clip(upper=0).rolling(10).std()))
    return score.where(close.notna().cumsum().ge(MIN_BARS) & close.notna())


def account(open_, close, start, horizon, offset, choose, cost=1.):
    """choose(row, held) returns target weights at a close. Orders fill at the next open, the rest waits."""
    names = list(close.columns)
    o, mark = open_.to_numpy(), close.ffill().to_numpy()
    held = np.zeros(len(names))
    value, out, traded = 1., [0.], 0.
    pending = None
    for t in range(start + 1, len(close)):
        if (t - 1 - start) % horizon == offset % horizon:
            pending = choose(t - 1, held > 1e-9)
        prev = np.nan_to_num(mark[t - 1])
        if pending is None:
            new = held * np.where(held > 0, mark[t] / np.where(prev > 0, prev, 1.), 0.)
            ret = new.sum() - held.sum()  # Idle cash earns nothing.
        else:
            # Overnight move of the old holdings, trade at the open, then the session move of the new ones.
            can = np.isfinite(o[t]) & (prev > 0) & (o[t] < prev * 1.095) & (o[t] > prev * .905)
            gap = np.where(can, o[t] / np.where(prev > 0, prev, 1.), 1.)
            at_open = held * np.where(held > 0, gap, 0.)
            cash = 1. - held.sum()
            total = at_open.sum() + cash
            want = pending * total
            want = np.where(can, want, at_open)
            spare = total - want[~can].sum()
            free = want[can].sum()
            if free > max(0., spare):  # Nothing to scale when every wanted holding is locked.
                want[can] *= max(0., spare) / free
            move = np.abs(want - at_open).sum()
            fee = move * COST * cost
            traded += move / total
            rest = total - want.sum() - fee
            step = np.where(want > 0, mark[t] / np.where(can, o[t], np.where(prev > 0, prev, 1.)), 0.)
            new = want * step
            ret = new.sum() + rest - 1.
            pending = None
        out.append(ret)
        held = new / (1 + ret)
    years = max(1e-9, len(out) / 244)
    return pd.Series(out, index=close.index[start:]), traded / 2 / years


def rotation(score, columns, top=4, keep=None):
    values = score.reindex(columns=columns).to_numpy()

    def choose(t, held):
        ok = np.flatnonzero(np.isfinite(values[t]))
        want = np.zeros(len(columns))
        if len(ok) < MIN_POOL:
            return want
        order = ok[np.argsort(-values[t][ok], kind="stable")]
        stay = [i for i in order[:keep] if held[i]][:top] if keep else []
        picked = (stay + [i for i in order if i not in stay])[:top]
        want[picked] = 1 / top
        return want
    return choose


def everything(mask):
    m = mask.to_numpy()

    def choose(t, held):
        return m[t] / m[t].sum() if m[t].sum() else np.zeros(m.shape[1])
    return choose


def above_average(close, risky):
    good = (close[risky] > close[risky].ffill().rolling(AVERAGE).mean()).to_numpy()
    where = [close.columns.get_loc(c) for c in risky]
    bond = close.columns.get_loc("bond")

    def choose(t, held):
        want = np.zeros(close.shape[1])
        want[where] = good[t] / len(risky)
        want[bond] = 1 - want.sum()
        return want
    return choose


def blend(open_, close, start, horizon, choose, cost=1.):
    """Average of accounts that start on different days, so one lucky calendar cannot decide the result."""
    runs = [account(open_, close, start, horizon, k, choose, cost) for k in range(0, horizon, max(1, horizon // 5))]
    paths = pd.concat([r for r, _ in runs], axis=1)
    if paths.isna().any(axis=None):
        raise ValueError("账户收益出现空值，停止计算")  # A mean would silently drop that account.
    return paths.mean(axis=1), float(np.mean([t for _, t in runs]))


def alpha(ret, bench, bond):
    """Return beyond what the same market exposure would have earned."""
    y, x = ret - bond, bench - bond
    b = float(y.cov(x) / x.var()) if x.var() > 0 else 0.
    return y - b * x, b


def measure(ret, bench, bond):
    extra, b = alpha(ret, bench, bond)
    ann = lambda r: float(((1 + r).prod() ** (244 / len(r)) - 1) * 100)
    sharpe = lambda r: float((r - bond).mean() / (r - bond).std() * math.sqrt(244)) if (r - bond).std() > 0 else 0.
    down = lambda r: float(((1 + r).cumprod() / (1 + r).cumprod().cummax() - 1).min() * 100)
    return dict(start=str(ret.index[0].date()), end=str(ret.index[-1].date()), ann=round(ann(ret), 2), bench=round(ann(bench), 2),
                bond=round(ann(bond), 2), alpha=round(float(extra.mean() * 244 * 100), 2), beta=round(b, 2),
                sharpe=round(sharpe(ret), 2), bench_sharpe=round(sharpe(bench), 2), max_dd=round(down(ret), 1), bench_dd=round(down(bench), 1))


def periods(rule, frames):
    """Yield period name, prices, first signal, rule function, benchmark function and review interval."""
    if rule == "trend":
        proxies = [c for c in INDEXES if len(frames[c]) and frames[c]["date"].iloc[0] < pd.Timestamp("2008-01-01")]
        codes = [source_code(s) for s in BASKET]
        for name, group, bond, dividend in (("early", proxies, frames[BOND_INDEX], DIVIDEND), ("etf", codes, frames[source_code(BOND)], 0.)):
            _, open_, close = table(frames, group, dividend)
            open_, close = add_bond(open_, close, bond)
            start = int(np.argmax(close[group].notna().cumsum().ge(AVERAGE).all(axis=1).to_numpy()))
            held = pd.DataFrame(False, index=close.index, columns=close.columns)
            held[group] = True
            yield name, open_, close, start, above_average(close, group), everything(held), 20
        return
    codes = [source_code(s) for s in ETF_CORE_SYMBOLS]
    _, open_, close = table(frames, codes)
    score = rotation_score(close)
    open_, close = add_bond(open_, close, frames[source_code(BOND)])
    mask = score.notna().reindex(columns=close.columns, fill_value=False)
    start = int(np.argmax(mask.sum(axis=1).ge(MIN_POOL).to_numpy()))
    horizon, keep = (5, None) if rule == "rotate5" else (20, 8)
    yield "all", open_, close, start, rotation(score, close.columns, keep=keep), everything(mask), horizon


def test_rule(rule, frames):
    parts, series = {}, {1.: {}, 2.: {}}
    turnover = {}
    etf_start = None
    if rule == "trend":  # The index stand-ins stop where the real funds begin, so no day is counted twice.
        for name, _, close, start, *_ in periods(rule, frames):
            if name == "etf":
                etf_start = close.index[start]
    for name, open_, close, start, choose, whole, horizon in periods(rule, frames):
        bond = close["bond"].ffill().pct_change(fill_method=None).fillna(0.).iloc[start:]
        for cost in (1., 2.):
            ret, turn = blend(open_, close, start, horizon, choose, cost)
            bench, _ = blend(open_, close, start, 20, whole, cost)
            frame = pd.DataFrame(dict(ret=ret, bench=bench, bond=bond))
            if name == "early":
                series[cost]["第一段"] = frame[frame.index < etf_start]
            elif name == "etf":
                series[cost]["第二段"] = frame
            else:
                series[cost]["第一段"], series[cost]["第二段"] = frame[frame.index < SPLIT], frame[frame.index >= SPLIT]
            if cost == 1.:
                turnover[name] = round(turn, 1)
    for period in ("第一段", "第二段"):
        one, two = series[1.][period], series[2.][period]
        parts[period] = dict(net=measure(one["ret"], one["bench"], one["bond"]), double=measure(two["ret"], two["bench"], two["bond"]))
    pooled = pd.concat([alpha(f["ret"], f["bench"], f["bond"])[0] for f in series[1.].values()])
    whole = pd.concat(series[1.].values())
    test = lr.overlap_p_value(pooled, 20)
    years = {str(y): [round(float(((1 + g[c]).prod() - 1) * 100), 1) for c in ("ret", "bench")]
             for y, g in whole.groupby(whole.index.year) if len(g) >= 60}
    return dict(rule=rule, label=RULES[rule], periods=parts, turnover=turnover, years=years, p=test["p_value"], t=test["t_stat"])


def run(frames=None, log=print):
    began = time.monotonic()
    frames = load() if frames is None else frames
    rows = []
    for rule in RULES:
        rows.append(test_rule(rule, frames))
        log(f"{RULES[rule]} 完成  {time.monotonic() - began:.0f}s")
    lr._holm(rows)
    for row in rows:
        net, double = ([p[k] for p in row["periods"].values()] for k in ("net", "double"))
        row["checks"] = dict(alpha=all(m["alpha"] > 0 for m in net), double=all(m["alpha"] > 0 for m in double),
                             sharpe=all(m["sharpe"] > m["bench_sharpe"] for m in net), drawdown=all(m["max_dd"] >= m["bench_dd"] for m in net),
                             significant=row["p_holm"] <= .05)
        row["passed"] = all(row["checks"].values())
    return dict(created=datetime.now().isoformat(timespec="seconds"), data=check(frames), rules=rows, seconds=round(time.monotonic() - began))


def markdown(r):
    yes = {True: "过", False: "未过"}
    out = ["# P36 ETF 长历史检验", "",
           "阿尔法是扣除市场涨跌影响后的年化收益。基准为同一批标的等权持有、每 20 日调仓、同样计费。空仓部分放国债。", "",
           "| 规则 | 阿尔法 | 双倍成本 | 夏普更高 | 回撤更小 | 校正 p | 结论 |", "|---|---|---|---|---|---:|---|"]
    for x in r["rules"]:
        c = x["checks"]
        out.append(f"| {x['label']} | {yes[c['alpha']]} | {yes[c['double']]} | {yes[c['sharpe']]} | {yes[c['drawdown']]} | {x['p_holm']:.3f} | {yes[x['passed']]} |")
    for x in r["rules"]:
        out += ["", f"## {x['label']}", "",
                "| 区间 | 年化收益 | 基准年化 | 国债年化 | 阿尔法 | 双倍成本阿尔法 | 贝塔 | 夏普 | 基准夏普 | 最大回撤 | 基准回撤 |", "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
        for p in x["periods"].values():
            m = p["net"]
            out.append(f"| {m['start']} 至 {m['end']} | {m['ann']:+.2f}% | {m['bench']:+.2f}% | {m['bond']:+.2f}% | {m['alpha']:+.2f}% | {p['double']['alpha']:+.2f}% | "
                       f"{m['beta']:.2f} | {m['sharpe']:.2f} | {m['bench_sharpe']:.2f} | {m['max_dd']:.1f}% | {m['bench_dd']:.1f}% |")
        out += ["", "年换手（倍）：" + "，".join(str(v) for v in x["turnover"].values()), "", "| 年份 | " + " | ".join(x["years"]) + " |",
                "|---|" + "---:|" * len(x["years"]), "| 策略 | " + " | ".join(f"{v[0]:+.1f}" for v in x["years"].values()) + " |",
                "| 基准 | " + " | ".join(f"{v[1]:+.1f}" for v in x["years"].values()) + " |"]
    return "\n".join(out) + "\n"


def forward(frames, minimum=20):
    """Plain cumulative results on sessions no rule had seen. Too short for a verdict, so none is given."""
    rows = []
    for rule in RULES:
        *_, (_, open_, close, start, choose, whole, horizon) = periods(rule, frames)
        ret, _ = blend(open_, close, start, horizon, choose)
        bench, _ = blend(open_, close, start, 20, whole)
        new = ret.index > SEEN_TO
        if new.sum() < minimum:
            raise ValueError(f"新数据只有 {int(new.sum())} 个交易日，至少需要 {minimum} 个")
        both = {}
        for name, r in (("ret", ret[new]), ("bench", bench[new])):
            nav = (1 + r).cumprod()
            both[name] = round(float(nav.iloc[-1] - 1) * 100, 2)
            both[name + "_dd"] = round(float((nav / nav.cummax().clip(lower=1.) - 1).min()) * 100, 2)
        rows.append(dict(label=RULES[rule], days=int(new.sum()), start=str(ret.index[new][0].date()), end=str(ret.index[-1].date()), **both))
    return rows


def forward_markdown(rows):
    out = ["# P36 规则的新数据表现", "", f"{rows[0]['start']} 至 {rows[0]['end']}，{rows[0]['days']} 个交易日，已扣费。按 P36 时的稳定程度，约需十年才能得出显著结论，这里只看有没有明显异常。", "",
           "| 规则 | 累计收益 | 基准 | 最大回撤 | 基准回撤 |", "|---|---:|---:|---:|---:|"]
    out += [f"| {r['label']} | {r['ret']:+.2f}% | {r['bench']:+.2f}% | {r['ret_dd']:.2f}% | {r['bench_dd']:.2f}% |" for r in rows]
    return "\n".join(out) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=("download", "run", "forward"))
    action = ap.parse_args().action
    if action == "forward":
        end = (date.today() - timedelta(days=1)).isoformat()
        folder = store.ROOT / "etf_forward" / end
        try:
            download(end=end, folder=folder)
            frames = load(folder)
            if check(frames)["problems"]:
                raise ValueError("数据检查未通过：" + "；".join(check(frames)["problems"]))
            text = forward_markdown(forward(frames))
        except (store.SourceError, ValueError) as exc:
            sys.exit(str(exc))
        (store.ROOT / "p36-forward.md").write_text(text, encoding="utf-8")
        print(text)
        return
    if action == "download":
        try:
            download()
        except store.SourceError as exc:
            sys.exit(f"下载中断：{exc}")
        result = check(load())
        print(json.dumps(result, ensure_ascii=False, indent=1))
        sys.exit(1 if result["problems"] else 0)
    report = run(log=lambda m: print(m, flush=True))
    if report["data"]["problems"]:
        sys.exit("数据检查未通过：" + "；".join(report["data"]["problems"]))
    (store.ROOT / "p36.json").write_text(json.dumps(bt.sanitize_json(report), ensure_ascii=False, indent=1), encoding="utf-8")
    text = markdown(report)
    (store.ROOT / "p36.md").write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
