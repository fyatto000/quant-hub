"""Forward evaluation of predictions as originally locked, never refitted on outcomes."""
from collections import defaultdict
from datetime import datetime
import json
import math

from .trading_calendar import CST


def timely(row, now):
    """Same-day, post-close lock and exact target settlement only."""
    try:
        lock = datetime.fromisoformat(row["created_at"])
        settled = datetime.fromisoformat(row["settled_at"])
        if not lock.tzinfo or not settled.tzinfo:
            return False
        lock, settled = lock.astimezone(CST), settled.astimezone(CST)
        return (lock.date().isoformat() == row["base_date"] < row["target_date"]
                == row["actual_date"] <= settled.date().isoformat()
                and lock.strftime("%H:%M") >= "15:10" and lock < settled <= now
                and (settled.date().isoformat() > row["actual_date"] or settled.strftime("%H:%M") >= "15:10"))
    except (KeyError, TypeError, ValueError):
        return False


def _number(x):
    return isinstance(x, (float, int)) and not isinstance(x, bool) and math.isfinite(x)


def _score(samples):
    # Each item is (outcome, direction, return forecast, up probability, signal date).
    calls = [(y, d) for y, d, *_ in samples if d in ("bullish", "bearish")]
    hits = sum(y > 0 if d == "bullish" else y < 0 for y, d in calls)
    errors = [abs(y-r) for y, _, r, *_ in samples if _number(r)]
    losses = [(p-int(y > 0))**2 for y, _, _, p, _ in samples if _number(p) and 0 <= p <= 1]
    dates = len({s[-1] for s in samples})
    n = len(samples)
    return {"samples": n, "days": dates, "calls": len(calls), "hits": hits,
            "coverage_pct": round(100*len(calls)/n, 2) if n else None,
            "direction_pct": round(100*hits/len(calls), 2) if calls else None,
            "mae": round(sum(errors)/len(errors), 3) if errors else None, "mae_n": len(errors),
            "brier": round(sum(losses)/len(losses), 4) if losses else None, "brier_n": len(losses)}


def quality_report(rows, now):
    groups = defaultdict(list)
    for row in rows:
        if row["status"] == "settled":
            groups[(row["source_engine"], row["horizon_days"])].append(row)
    reports = []
    for (engine, horizon), items in sorted(groups.items()):
        samples, paired, adjusted, bands = [], [], [], []
        seen = set()
        for r in sorted(items, key=lambda x: (x["created_at"], x["id"])):
            y, ret, prob = r["actual_return_pct"], r["expected_return_pct"], r["up_probability"]
            key = (r["symbol"], r["base_date"])
            if (not timely(r, now) or not _number(y) or key in seen or
                    r["direction"] not in ("neutral", "bullish", "bearish")):
                continue
            seen.add(key)
            sample = (y, r["direction"], ret, prob, r["base_date"])
            samples.append(sample)
            try:
                context = json.loads(r.get("global_context_json") or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(context, dict) or context.get("schema") != "kronos-lock-v1" or engine != "Kronos-GPU":
                continue
            lo, hi = context.get("p10"), context.get("p90")
            if _number(lo) and _number(hi) and lo <= hi:
                bands.append(lo <= y <= hi)
            cal = context.get("calibration")
            if not isinstance(cal, dict) or cal.get("active") is not True or not cal.get("revision"):
                continue
            cr, cp, cd = (cal.get(k) for k in ("calibrated_expected_return_pct", "calibrated_up_probability",
                                               "calibrated_direction"))
            if (all(_number(v) for v in (cr, cp, ret, prob)) and 0 <= cp <= 1 and 0 <= prob <= 1
                    and cd in ("bullish", "bearish", "neutral")):
                paired.append(sample)
                adjusted.append((y, cd, cr, cp, r["base_date"]))
        reports.append({"engine": engine, "horizon": horizon, "excluded": len(items)-len(samples),
                        "raw": _score(samples), "paired_raw": _score(paired), "adjusted": _score(adjusted),
                        "interval_n": len(bands),
                        "interval_pct": round(100*sum(bands)/len(bands), 2) if bands else None})
    return reports
