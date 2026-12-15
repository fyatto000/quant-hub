"""Execution checks for paper rebalances. Research rankings alone never authorize orders."""
from __future__ import annotations

import math
from typing import Any

from .market_data import parse_symbol

POLICY_VERSION = "paper-gate-v1"


def _finite(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _valid_rankings(picks: list, ranks: dict, expected_td: str) -> bool:
    if not picks or not ranks:
        return False
    try:
        for row in ranks.values():
            if type(row["rank"]) is not int or row["rank"] < 1 or not _finite(row["score"]):
                return False
        if {row["rank"] for row in ranks.values()} != set(range(1, len(ranks) + 1)):
            return False
        for i, pick in enumerate(picks, 1):
            key = pick["canonical_key"]
            if (parse_symbol(key).canonical_key != key or not pick["name"]
                    or pick["last_date"] != expected_td
                    or not _finite(pick["last_close"]) or pick["last_close"] <= 0
                    or not _finite(pick["ret_5d_pct"]) or not _finite(pick["score"])
                    or pick["rank"] != i or ranks[key]["rank"] != i
                    or ranks[key]["score"] != pick["score"]):
                return False
    except (KeyError, AttributeError, TypeError, ValueError):
        return False
    return True


def valid_meta_gate(meta: dict) -> bool:
    if not isinstance(meta, dict) or type(meta.get("active")) is not bool:
        return False
    signals = meta.get("symbol_signals")
    if not isinstance(signals, dict) or not _finite(meta.get("cap_delta_pct", 0)):
        return False
    return all(
        isinstance(sig, dict) and sig.get("gate_action") in ("veto_buy", "boost_buy", "neutral")
        and _finite(sig.get("expected_return_pct"))
        for sig in signals.values()
    )


def evaluate_paper_gate(
    screener: dict, *, expected_td: str, model: str, pool: str,
    sentiment_ok: bool, sent_date: str, stale_positions: list[str], meta: dict,
) -> dict[str, Any]:
    backtest = screener.get("backtest")
    validation = backtest.get("validation_gate") if isinstance(backtest, dict) else None
    validation = validation if isinstance(validation, dict) else {}
    grade = validation.get("grade")
    passed = validation.get("passed") is True and grade in ("A", "B")
    picks, ranks = screener.get("top_picks"), screener.get("all_ranks")
    freshness = []
    if not sentiment_ok:
        freshness.append(f"情绪未通过日期、时效或双源核对（{sent_date or '缺失'}，应为 {expected_td}）")
    if stale_positions:
        freshness.append("持仓报价缺失或过期，已跳过对应卖出：" + "、".join(stale_positions))
    if not screener:
        freshness.append("选股计算失败或暂无结果")
    elif (screener.get("as_of_date") != expected_td or screener.get("sync_errors_count") != 0
          or screener.get("stale_symbols") != []):
        freshness.append(f"行情池未完整同步至 {expected_td} 或使用了过期缓存")
    elif (not isinstance(picks, list) or not isinstance(ranks, dict)
          or not _valid_rankings(picks, ranks, expected_td)):
        freshness.append("候选行情日期、价格或排名不完整")
    reasons = freshness.copy()
    if screener and (screener.get("model_type") != model or screener.get("pool_id") != pool):
        reasons.append("选股结果与请求的模型或标的池不一致")
    if not passed:
        reasons.append(f"组合验证未通过（{grade or '缺少评级'}）")
    if not valid_meta_gate(meta):
        reasons.append("Meta-Alpha 风控读取异常")
    return {
        "version": POLICY_VERSION,
        "allow_buy": not reasons,
        "expected_trade_date": expected_td,
        "as_of_date": screener.get("as_of_date"),
        "grade": grade,
        "validation_passed": passed,
        "validation_reasons": validation.get("reasons") or [],
        "meta_status": "error" if not valid_meta_gate(meta) else "active" if meta["active"] else "observing",
        "freshness_issues": freshness,
        "reasons": reasons,
    }
