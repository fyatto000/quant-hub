"""P27 shadow hypotheses. All decisions use only observations available at signal time."""
import math
from statistics import median

from . import minute_book as book, minute_validation, performance
from .minute_feed import asset
from .validation_gate import compute_deflated_sharpe

ARMS = ("base", "strength", "volume", "retest", "combined", "early")
WINDOW = 20
MIN_VOLUME_DAYS = 5
# Known instruments in the fixed P25 universe. Labels only, never infer settlement rules.
ETF_TAGS = {
    "513050": "中概互联 · 跨境时差", "513100": "纳指 · 跨境时差", "513180": "恒生科技 · 港股时段",
    "518880": "黄金 · 商品时段", "510300": "沪深300", "510500": "中证500", "510050": "上证50",
    "159915": "创业板", "588000": "科创50", "510880": "红利", "512100": "中证1000",
    "512880": "证券", "512480": "半导体", "159995": "芯片", "159819": "人工智能",
    "512660": "军工", "512010": "医药", "515030": "新能源车", "159928": "消费", "512800": "银行",
}


def feasible(key, price, volume, rules):
    """Reject impossible size BEFORE reserving a slot. A later fill must still pass every check."""
    lot, step, _, maximum = book.shadow_execution._board(key)
    budget = rules["initial_cash"] * min(.05, rules["max_single_pct"]/100,
        rules["max_total_pct"]/100/book.SLOTS, rules["max_industry_pct"]/100/book.SLOTS)
    if not math.isfinite(price) or price <= 0 or not math.isfinite(volume) or volume <= 0:
        return "行情缺失"
    cap = int(budget / (price * 1.003))
    if cap < lot:
        return "最低买入超预算"
    qty = int(min(cap, maximum, volume*.05)) // step * step
    if qty < lot:
        return "成交量不足"
    charge = performance.roundtrip(price, qty, rules, asset(key) == "etf")
    if charge["cash_required"] > budget or charge["roundtrip_bps"] > rules["max_roundtrip_bps"]:
        return "成本超限"
    return None


def features(volume, prior, triple):
    # No current-day or future volumes. Insufficient observations are unknown, not zero.
    prior = [float(x) for x in prior[-WINDOW:] if x and x > 0 and math.isfinite(x)]
    ratio = float(volume / median(prior)) if len(prior) >= MIN_VOLUME_DAYS else None
    retest = False
    if len(triple) == 3 and all(triple):
        first, dip, last = triple
        retest = (first["close"] >= first["high"] and first["close"] > first["vwap"]
                  and dip["vwap"] <= dip["close"] < first["close"]
                  and last["close"] >= first["close"] and last["close"] > last["vwap"])
    high_volume = ratio is not None and ratio >= 1.2
    return dict(volume=high_volume, ratio=ratio, retest=bool(retest),
                combined=bool(retest and high_volume), strength=True, early=True)


def offsets(rets, control, trials):
    if len(rets) != len(control):
        raise ValueError("P27 对照日期数量不一致")
    rets = list(map(float, rets))
    control = list(map(float, control))
    starts = []
    for i in range(6):
        sample = rets[i::6]
        active = sum(x != 0 for x in sample)
        score = compute_deflated_sharpe(sample, 6, trials)["dsr_prob"] if active and len(sample)>=4 else None
        starts.append(dict(n=len(sample), active=active, dsr=score,
                           excess=100*(sum(sample)-sum(control[i::6]))))
    gaps = [a-b for a,b in zip(rets,control)]
    p = minute_validation.paired_p([sum(gaps[i:i+6]) for i in range(0,len(gaps),6)])
    scores = [r["dsr"] for r in starts if r["dsr"] is not None]
    return dict(starts=starts, worst=min(scores) if len(scores)==6 else None, p=p,
                positive=sum(r["excess"]>0 for r in starts))


def checks(oos, hold, stats, complete):
    # Preserve every P26 veto and require all offsets plus a six-session block test.
    reasons = []
    if not complete:
        reasons.append("覆盖不全或未结算")
    if min(oos["active"],hold["active"]) < 12:
        reasons.append("分段有仓不足 12 日")
    if min(m[x] for m in (oos,hold) for x in ("net","stress","clean","ex_best")) <= 0:
        reasons.append("净收益、双倍成本或稳健性未通过")
    if min(oos["dd"],hold["dd"]) < -10:
        reasons.append("回撤超过 10%")
    if stats["worst"] is None:
        reasons.append("错峰样本不足")
    elif stats["worst"] < .50:
        reasons.append("最低 DSR 低于 50%")
    if stats["positive"] < 3 or stats["p"] > .1:
        reasons.append("多起点或区块排列检验未通过")
    return reasons
