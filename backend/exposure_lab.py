"""P8 fixed-policy research replay. No account access, orders or parameter selection."""
from dataclasses import dataclass
import math

import numpy as np

MODES = {"full": "原融合", "half": "固定半仓", "market": "仅市场择时",
         "guard": "择时与回撤控制", "stress": "控仓 · 双倍成本"}
CAPS = {"trend_bull": 1., "choppy_neutral": .65, "overheat": .55, "defense_bear": .25, "stress": 0.}
VOL_TARGET = .18
PAUSE = .10
PROBE = .25
PROBE_STOP = .03


def _signals(close, states):
    """Only completed prices through the signal close, including for re-entry."""
    daily = close.pct_change(fill_method=None)
    pool = daily.mean(axis=1).where(daily.notna().mean(axis=1) >= .80)
    vol = pool.rolling(20).std() * math.sqrt(252)
    ma = close.rolling(20).mean()
    valid = ma.notna() & close.notna()
    breadth = (close > ma).where(valid).mean(axis=1).where(valid.mean(axis=1) >= .8)
    trend = close.pct_change(20, fill_method=None).mean(axis=1)
    result = []
    consecutive = 0
    for state, v, b, r in zip(states, vol, breadth, trend):
        ok = state in CAPS and all(math.isfinite(x) for x in (v, b, r)) and v > 0
        consecutive = consecutive + 1 if ok and b >= .55 and r > 0 and state == "trend_bull" else 0
        if not ok:
            cap, label = 0., "行情指标不足"
        elif state == "stress":
            cap, label = 0., "高波动回落"
        elif b <= .35 and r < 0:
            cap, label = 0., "市场广度与趋势同步走弱"
        else:
            cap = CAPS[state] * min(1., VOL_TARGET / v)
            label = "市场仓位上限" if v <= VOL_TARGET else "波动超出预算"
        result.append(dict(cap=cap, reason=label, recovered=consecutive >= 2,
                           volatility=round(v*100, 2) if ok else None,
                           breadth=round(b*100, 2) if ok else None))
    return result


@dataclass
class _Account:
    nav: float = 1.
    peak: float = 1.
    worst: float = 0.
    cooldown: int = 0
    paused: bool = False
    probe_start: float = 0.

    def mark(self, value):
        self.nav = value
        self.peak = max(self.peak, value)
        self.worst = min(self.worst, value / self.peak - 1)

    def target(self, mode, signal):
        if mode == "full":
            return 1., "原融合"
        if mode == "half":
            return .5, "固定半仓"
        cap = signal["cap"]
        if mode == "market":
            return cap, signal["reason"]
        if self.cooldown:
            self.cooldown -= 1
            return 0., "回撤后冷静一期"
        if self.paused:
            if not signal["recovered"]:
                return 0., "等待连续两日恢复"
            self.probe_start = self.nav
            self.paused = False
        if self.probe_start:
            if self.nav / self.peak < 1 - PAUSE/2:
                return min(cap, PROBE), "恢复试仓" if cap else signal["reason"]
            self.probe_start = 0.
        if self.nav / self.peak <= 1 - PAUSE/2 and cap:
            return cap / 2, "回撤达 5%，预算减半"
        return cap, signal["reason"]

    def trip(self):
        # Recovery has its own stop. A permanent high-water lock would prevent
        # a cash account from ever participating after a large loss.
        if self.probe_start:
            breached = self.nav <= self.probe_start * (1 - PROBE_STOP)
        else:
            breached = self.nav <= self.peak * (1 - PAUSE)
        if breached:
            self.paused = True
            self.cooldown = 1
            self.probe_start = 0.
        return breached


def _period(account, mode, signal, period, panel, horizon):
    dates = panel["dates"]
    g = period["index"]
    end = g + 1 + horizon
    initial = account.nav
    target, reason = account.target(mode, signal)
    cash = initial
    holdings = {}
    for pick in period["picks"] if target else ():
        sym = pick["symbol"]
        buy = float(panel["open"].at[dates[g+1], sym])
        ref = panel["close"].at[dates[g], sym]
        if buy >= ref * pick["limit"]:
            continue
        budget = initial * target / len(period["picks"])
        fee = pick["cost"] * (1 if mode == "stress" else .5)
        holdings[sym] = (budget / (buy * (1 + fee)), fee, buy, 2 - pick["limit"])
        cash -= budget
    filled = (initial - cash) / initial
    stop = None
    deferred = 0
    stale = 0
    exposure = 0.
    last_sale = None
    guarded = mode in ("guard", "stress")
    for day in range(g + 1, end + 1):
        dt = dates[day]
        if stop or day == end:
            for sym, (shares, fee, mark, floor) in list(holdings.items()):
                px = float(panel["open"].at[dt, sym])
                if day < end and (not math.isfinite(px) or px <= 0 or px <= mark * floor):
                    deferred += 1
                    continue
                if not math.isfinite(px) or px <= 0:
                    raise ValueError(f"{sym} {dt.date()} 退出价格无效")
                cash += shares * px * (1 - fee)
                last_sale = str(dt.date())
                del holdings[sym]
        if day == end:
            account.mark(cash)
        else:
            value = 0.
            for sym, (shares, fee, mark, floor) in holdings.items():
                close = float(panel["close"].at[dt, sym])
                if math.isfinite(close) and close > 0:
                    mark = close
                    holdings[sym] = (shares, fee, mark, floor)
                else:
                    stale += 1
                value += shares * mark
            account.mark(cash + value)
            exposure += value / account.nav
        if guarded and not stop and filled > 0 and account.trip():
            stop = str(dt.date())

    return {"signal": str(dates[g].date()), "end": str(dates[end].date()), "reason": reason,
            "target": target, "filled": filled, "exposure": exposure / horizon,
            "stop": stop, "last_sale": last_sale, "deferred": deferred, "stale": stale,
            "net": account.nav / initial - 1, "nav": account.nav,
            "drawdown": account.nav / account.peak - 1}


def _pct(number):
    return round(100 * float(number), 3)


def _path(mode, periods, signals, panel, horizon):
    account = _Account()
    rows = [_period(account, mode, signals[p["index"]], p, panel, horizon) for p in periods]
    n = len(rows)
    if mode == "full":
        for row, p in zip(rows, periods):
            if abs(row["net"] - p["returns"]["ensemble"]) > 1e-9:
                raise ValueError("控仓实验与原融合的成交口径不一致")
    parts = np.array_split([r["net"] for r in rows], 3)
    stats = dict(net=_pct(account.nav - 1), drawdown=_pct(account.worst),
                 exposure=_pct(sum(r["exposure"] for r in rows)/n),
                 flat=sum(1 for r in rows if r["filled"] < 1e-9),
                 triggers=sum(bool(r["stop"]) for r in rows),
                 deferred=sum(r["deferred"] for r in rows), stale=sum(r["stale"] for r in rows),
                 windows=[_pct(float(np.prod(1 + part)) - 1) for part in parts if len(part)])
    return stats, rows


def _segment(periods, signals, panel, horizon):
    if not periods:
        return None
    stats, paths = {}, {}
    for mode in MODES:
        stats[mode], paths[mode] = _path(mode, periods, signals, panel, horizon)
    ledger = []
    for i, row in enumerate(paths["guard"]):
        signal = signals[periods[i]["index"]]
        ledger.append({"signal": row["signal"], "end": row["end"], "reason": row["reason"],
                       "target": _pct(row["target"]), "filled": _pct(row["filled"]),
                       "net": _pct(row["net"]), "exposure": _pct(row["exposure"]),
                       "breadth": signal["breadth"], "volatility": signal["volatility"],
                       "stop": row["stop"], "last_sale": row["last_sale"], "deferred": row["deferred"],
                       "curve": {m: _pct(r[i]["nav"] - 1) for m, r in paths.items()}})
    return {"n": len(periods), "stats": stats, "ledger": ledger,
            "return_delta": round(stats["guard"]["net"] - stats["full"]["net"], 3),
            "dd_delta": round(stats["guard"]["drawdown"] - stats["full"]["drawdown"], 3)}


def _checks(oos, holdout, gaps):
    if not oos or not holdout:
        return [{"label": "两段均需要可结算样本", "ok": False}]
    h = holdout["stats"]
    guard = h["guard"]
    return [{"label": label, "ok": ok} for label, ok in (
        ("两段各至少 12 期且无共同缺期", min(oos["n"], holdout["n"]) >= 12 and not gaps),
        ("样本外与留出控仓收益均为正", oos["stats"]["guard"]["net"] > 0 and guard["net"] > 0),
        ("留出跑赢原融合和固定半仓", guard["net"] > max(h["full"]["net"], h["half"]["net"])),
        ("留出回撤改善且不超过 10%", holdout["dd_delta"] > 0 and guard["drawdown"] >= -100*PAUSE),
        ("留出分三段至少两段盈利", sum(x > 0 for x in guard["windows"]) >= 2),
        ("留出双倍成本后仍盈利", h["stress"]["net"] > 0),
    )]


def evaluate_exposure(panel, states, periods, horizon, gaps):
    signals = _signals(panel["close"], states)
    sections = {s: _segment([p for p in periods if p["segment"] == s], signals, panel, horizon)
                for s in ("oos", "holdout")}
    checks = _checks(sections["oos"], sections["holdout"], gaps)
    latest = signals[-1]
    return {**sections, "checks": checks, "passed": all(c["ok"] for c in checks),
            "latest": {"market_cap": _pct(latest["cap"]), "reason": latest["reason"],
                       "breadth": latest["breadth"], "volatility": latest["volatility"]},
            "policy": "cash-v1", "research_only": True}


def start_sensitivity(panel, states, shifts, horizon):
    """Replay every possible holdout phase, never selecting a winning phase."""
    signals = _signals(panel["close"], states)
    rows = []
    for offset, (periods, gaps) in enumerate(shifts):
        row = {"offset": offset, "n": len(periods), "gaps": len(gaps)}
        if periods:
            baseline, _ = _path("full", periods, signals, panel, horizon)
            guarded, _ = _path("guard", periods, signals, panel, horizon)
            row.update(full=baseline["net"], net=guarded["net"], drawdown=guarded["drawdown"])
        rows.append(row)
    valid = [r for r in rows if r["n"]]
    return {"rows": rows, "n": len(valid), "positive": sum(r["net"] > 0 for r in valid),
            "better": sum(r["net"] > r["full"] for r in valid),
            "median": round(float(np.median([r["net"] for r in valid])), 3) if valid else None}
