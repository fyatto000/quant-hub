"""P26 hypotheses. No order routing or modification of P25 state."""
from datetime import datetime, timedelta

ARMS = ("base", "early", "breakout", "confirm", "combined")
NAMES = dict(base="动量对照", early="原提前退出", breakout="放量突破", confirm="持续走弱退出", combined="突破与退出")


def breakout(entry, bar, previous_volume):
    # A missing prior closed bar is not evidence of increasing volume.
    return bool(entry and bar and previous_volume and previous_volume > 0
                and bar["volume"] >= 1.2 * previous_volume
                and bar["close"] >= bar["high"] and bar["close"] > bar["vwap"])


def confirmed(state, stamp, age, hard, soft):
    """Keep every hard exit. A locked soft alert must be re-established after T+1."""
    if hard:
        return hard
    if age < 1 or soft not in ("趋势破坏", "冲高失败", "时间退出"):
        state.clear()
        return None
    if soft == "时间退出":
        return soft
    if stamp == state.get("last"):
        return None
    adjacent = (state.get("last") and
                datetime.fromisoformat(stamp) - datetime.fromisoformat(state["last"]) == timedelta(minutes=1))
    state.update(last=stamp, streak=state["streak"]+1 if adjacent else 1)
    return "连续三分钟走弱" if state["streak"] >= 3 else None


def accepted(arm, position):
    return arm not in ("breakout", "combined") or position["breakout"]


def exit_key(arm):
    return "exit" if arm == "early" else "confirm" if arm in ("confirm","combined") else "base"
