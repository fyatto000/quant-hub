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
    """Single-source-of-truth 5-layer execution & risk policy shared between Backtest and Paper Trading.

    Fuses exit rules from QuantDinger (priority exit tree), Vibe-Trading (ETF vs equity vol stops),
    PRISM-VQ (regime-adaptive trailing stop), Qlib/VibeQuant (rank buffer decoupled from cost),
    tick-stock-panel (fundamental risk veto), and quant-strategy-factory (dead-money time exit).
    """

    rebalance_mode: str = "balanced"  # "balanced" | "active_rotation" | "adaptive"
    stop_loss_pct: float = 8.0
    etf_stop_loss_pct: float = 5.0
    take_profit_pct: float = 15.0
    etf_take_profit_pct: float = 10.0
    trailing_activate_pct: float = 6.0
    trailing_drawdown_pct: float = 4.0
    tight_trailing_activate_pct: float = 4.0
    tight_trailing_drawdown_pct: float = 2.5
    rank_buffer: int = 2
    deep_rank_buffer: int = 6
    dead_money_hold_days: int = 10
    weak_half_cut_pct: float = 2.0
    weak_full_cut_pct: float = 4.0
    anti_chase_5d_pct: float = 12.0


def evaluate_holding_exit(
    pnl_pct: float,
    in_top_rank: bool,
    policy: PortfolioPolicy,
    *,
    hit_stop_price: bool = False,
    hit_tp_price: bool = False,
    rank_cutoff: int = 6,
    is_etf: bool = False,
    peak_pnl_pct: float | None = None,
    drawdown_from_peak_pct: float | None = None,
    regime: str | None = None,
    factor_rank: int | None = None,
    deep_rank_cutoff: int = 10,
    factor_score: float | None = None,
    hold_days: int = 0,
    has_fundamental_risk: bool = False,
    rank_available: bool = True,
) -> tuple[str, float, str]:
    """Evaluate exit decision under the unified 5-layer A-share exit tree.

    Returns (action, sell_fraction, reason) where action is 'sell_full' | 'sell_half' | 'hold'.
    """
    eff_stop = min(policy.stop_loss_pct, policy.etf_stop_loss_pct) if is_etf else policy.stop_loss_pct
    eff_tp = min(policy.take_profit_pct, policy.etf_take_profit_pct) if is_etf else policy.take_profit_pct
    asset_tag = "ETF低波线" if is_etf else "个股风控线"

    # Layer 1: Hard Stop-Loss (QuantDinger + Vibe-Trading vol-tiered stop)
    if hit_stop_price or pnl_pct <= -eff_stop:
        return (
            "sell_full",
            1.0,
            f"[L1硬止损] 触发{asset_tag}（-{eff_stop:.0f}%，当前浮亏 {pnl_pct:+.2f}%），全额清仓风控",
        )

    # Layer 2: Fundamental Risk Veto (tick-stock-panel)
    if rank_available and has_fundamental_risk and not in_top_rank:
        return (
            "sell_full",
            1.0,
            f"[L2基本面排雷] 触发高危排雷标签且跌出多因子前 {rank_cutoff} 名（浮盈亏 {pnl_pct:+.2f}%），优先清仓排雷",
        )

    # Layer 3: Regime-Adaptive Trailing Stop (QuantDinger + PRISM-VQ)
    is_tight = regime in ("overheat", "defense_bear")
    act_pct = policy.tight_trailing_activate_pct if is_tight else policy.trailing_activate_pct
    dd_thr = policy.tight_trailing_drawdown_pct if is_tight else policy.trailing_drawdown_pct
    if peak_pnl_pct is not None and drawdown_from_peak_pct is not None:
        if peak_pnl_pct >= act_pct and drawdown_from_peak_pct >= dd_thr:
            regime_tag = "高潮/防御态收紧" if is_tight else "高位回撤"
            lock_txt = "全额锁利" if pnl_pct > 0 else "高位回撤止损离场"
            if (rank_available and not in_top_rank) or is_tight:
                return (
                    "sell_full",
                    1.0,
                    f"[L3移动止盈] {regime_tag}保护（最高浮盈 +{peak_pnl_pct:.1f}% → 回撤 -{drawdown_from_peak_pct:.1f}%，当前 {pnl_pct:+.2f}%），{lock_txt}",
                )
            rank_txt = "仍居前排" if rank_available else "排名暂不可用"
            half_txt = "先锁半仓利润" if pnl_pct > 0 else "先减半仓控回撤"
            return (
                "sell_half",
                0.5,
                f"[L3移动止盈] {rank_txt}但触发{regime_tag}保护（最高 +{peak_pnl_pct:.1f}% → 回撤 -{drawdown_from_peak_pct:.1f}%，当前 {pnl_pct:+.2f}%），{half_txt}",
            )

    # Layer 4: Tiered Take-Profit (A-share rally protection)
    if hit_tp_price or pnl_pct >= eff_tp:
        return (
            "sell_half",
            0.5,
            f"[L4目标止盈] 达到{'ETF' if is_etf else '个股'}目标止盈（≥+{eff_tp:.0f}%，浮盈 {pnl_pct:+.2f}%），先锁定一半利润",
        )

    if not rank_available:
        return ("hold", 0.0, "")

    # Layer 5: Cost-Decoupled Rank Buffer & Dead-Money Time Exit (Qlib + VibeQuant + Strategy-Factory)
    rotate = policy.rebalance_mode == "active_rotation" or (
        policy.rebalance_mode == "adaptive" and regime == "trend_bull"
    )
    if rotate and not in_top_rank:
        rank_txt = f"#{factor_rank}" if factor_rank is not None else "池外"
        return (
            "sell_full",
            1.0,
            f"[L5积极轮动] 跌出多因子前 {rank_cutoff} 名（当前 {rank_txt}，浮盈亏 {pnl_pct:+.2f}%），全额轮动换仓",
        )

    if not in_top_rank:
        eff_deep = max(rank_cutoff + 2, deep_rank_cutoff)
        outside_deep = (
            factor_rank is None
            or factor_rank > eff_deep
            or (factor_score is not None and factor_score < 0.0)
        )
        if outside_deep:
            why = (
                f"排名 #{factor_rank} 跌出深缓冲前 {eff_deep} 名"
                if factor_rank is not None and factor_rank > eff_deep
                else (
                    f"因子综合评分转负 ({factor_score:+.3f})"
                    if factor_score is not None and factor_score < 0.0
                    else f"已跌出深缓冲前 {eff_deep} 名"
                )
            )
            return (
                "sell_full",
                1.0,
                f"[L5深缓冲轮动] {why}（当前浮盈亏 {pnl_pct:+.2f}%），不看成本锚定直接换入新前排",
            )
        if hold_days >= policy.dead_money_hold_days and pnl_pct <= 2.0:
            return (
                "sell_full",
                1.0,
                f"[L5滞涨清理] 持仓满 {hold_days} 交易日仍滞涨且跌出前 {rank_cutoff} 名（浮盈亏 {pnl_pct:+.2f}%），释放资金换入新龙头",
            )
        if pnl_pct <= -policy.weak_full_cut_pct:
            return (
                "sell_full",
                1.0,
                f"[L5缓冲走弱] 跌出前 {rank_cutoff} 名且走弱超 -{policy.weak_full_cut_pct:.0f}%（{pnl_pct:+.2f}%），全额轮动卖出",
            )
        if pnl_pct <= -policy.weak_half_cut_pct:
            return (
                "sell_half",
                0.5,
                f"[L5缓冲走弱] 跌出前 {rank_cutoff} 名且小幅走弱（{pnl_pct:+.2f}%），先减半仓风控",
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
