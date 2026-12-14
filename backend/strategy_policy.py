from __future__ import annotations

from dataclasses import dataclass


REGIME_LABELS: dict[str, str] = {
    "trend_bull": "主升趋势",
    "overheat": "高潮过热",
    "choppy_neutral": "震荡修复",
    "defense_bear": "弱势防御",
}


@dataclass(frozen=True)
class PortfolioPolicy:
    """Single-source-of-truth execution & risk rules shared between Backtest and Paper Trading (QuantDinger V2)."""

    rebalance_mode: str = "balanced"  # "balanced" | "active_rotation"
    stop_loss_pct: float = 8.0
    take_profit_pct: float = 15.0
    weak_half_cut_pct: float = 2.0
    weak_full_cut_pct: float = 4.0
    rank_buffer: int = 2
    anti_chase_5d_pct: float = 12.0


def evaluate_holding_exit(
    pnl_pct: float,
    in_top_rank: bool,
    policy: PortfolioPolicy,
    *,
    hit_stop_price: bool = False,
    hit_tp_price: bool = False,
    rank_cutoff: int = 6,
) -> tuple[str, float, str]:
    """Evaluate exit decision for a holding under unified QuantDinger V2 rules.

    Returns (action, sell_fraction, reason) where action is 'sell_full' | 'sell_half' | 'hold'.
    """
    if hit_stop_price or pnl_pct <= -policy.stop_loss_pct:
        return (
            "sell_full",
            1.0,
            f"触发硬止损线（浮亏 {pnl_pct:+.2f}%），全额清仓风控",
        )
    if hit_tp_price or pnl_pct >= policy.take_profit_pct:
        return (
            "sell_half",
            0.5,
            f"触发止盈保护（浮盈 {pnl_pct:+.2f}%），逢高锁定一半利润",
        )
    if policy.rebalance_mode == "active_rotation" and not in_top_rank:
        return (
            "sell_full",
            1.0,
            f"积极轮动模式：跌出多因子前 {rank_cutoff} 名（浮盈亏 {pnl_pct:+.2f}%），全额轮动换仓",
        )
    if not in_top_rank and pnl_pct <= -policy.weak_full_cut_pct:
        return (
            "sell_full",
            1.0,
            f"跌出多因子前 {rank_cutoff} 名且走弱超 -{policy.weak_full_cut_pct:.0f}%（{pnl_pct:+.2f}%），全额轮动卖出",
        )
    if not in_top_rank and pnl_pct <= -policy.weak_half_cut_pct:
        return (
            "sell_half",
            0.5,
            f"跌出多因子前 {rank_cutoff} 名且小幅走弱（{pnl_pct:+.2f}%），先减半仓风控",
        )
    return ("hold", 0.0, "")


def get_regime_position_cap(
    cycle_stage: str,
    sent_score: float,
    max_total_pct: float,
    sent_date: str = "",
) -> tuple[float, bool, str]:
    """Return (target_total_pct, anti_chase_enabled, regime_note) based on market sentiment cycle."""
    prefix = f"[{sent_date}] " if sent_date else ""
    if cycle_stage == "冰点期" or sent_score < 30.0:
        cap = min(max_total_pct, 35.0)
        return cap, False, f"{prefix}当前情绪「{cycle_stage} ({sent_score}分)」，自动控仓防御上限 {cap:.0f}%"
    if cycle_stage == "退潮分歧":
        cap = min(max_total_pct, 50.0)
        return cap, False, f"{prefix}当前情绪「{cycle_stage} ({sent_score}分)」，退潮分歧控制总仓位上限 {cap:.0f}%"
    if cycle_stage == "情绪高潮" or sent_score >= 80.0:
        cap = min(max_total_pct, 65.0)
        return cap, True, f"{prefix}当前情绪「{cycle_stage} ({sent_score}分)」，自动限仓 ≤{cap:.0f}% 并过滤5日暴涨(>12%)防追高"
    cap = min(max_total_pct, 80.0)
    return cap, False, f"{prefix}当前情绪「{cycle_stage} ({sent_score}分)」，多头允许总仓位至 {cap:.0f}%"


def map_sentiment_cycle_to_regime(cycle_stage: str | None) -> str | None:
    """Map Chinese sentiment cycle stage to discrete PRISM-VQ regime key."""
    if not cycle_stage:
        return None
    stage = str(cycle_stage).strip()
    mapping = {
        "主升发酵": "trend_bull",
        "情绪高潮": "overheat",
        "冰点期": "defense_bear",
        "退潮分歧": "defense_bear",
        "修复启动": "choppy_neutral",
    }
    return mapping.get(stage)
