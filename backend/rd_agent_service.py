from __future__ import annotations

import asyncio
import json
import math
import re
import threading
from datetime import datetime
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pandas as pd

from .backtest_engine import (
    _build_panel,
    _compute_factor_matrix,
    compute_max_factor_corr,
    evaluate_factor_with_matrix,
)
from .factor_engine import (
    FactorExecutionError,
    FactorSecurityError,
    LookaheadBiasError,
    get_active_factors,
    list_factors,
    probe_factor,
    save_factor,
    save_rd_run,
)
from .quant_universe import POOLS, load_pool_frames, get_pool_symbols
from .trading_calendar import CST, latest_session, verified_session as is_session
from .review_db import get_review_summary, settle_due_predictions
from .gate_policy import evaluate_research_gate

DEEPSEEK_API_URL = "https://api.deepseek.com/v1/chat/completions"
_ACTIVE_EVOLVE_TASK: str | None = None
_EVOLVE_LOCK = threading.Lock()


def _sse(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _read_deepseek_key() -> str:
    cred_path = Path.home() / ".tauric" / "tradingagents" / "credentials.json"
    if not cred_path.exists():
        raise RuntimeError(f"未找到凭据文件 {cred_path}，请先配置 DeepSeek API Key")
    data = json.loads(cred_path.read_text(encoding="utf-8"))
    key = data.get("deepseek") if isinstance(data, dict) else None
    if not isinstance(key, str) or not key.strip():
        raise RuntimeError("credentials.json 中尚未配置 deepseek 密钥")
    return key.strip()


def _compute_factor_health(cand_mat: pd.DataFrame) -> dict[str, Any]:
    """VibeQuant-style deterministic Critic checks on OOS factor distribution & turnover."""
    if cand_mat is None or cand_mat.empty:
        return {
            "nan_ratio_pct": 100.0,
            "abs_skewness": None,
            "rank_autocorr_5d": None,
            "health_warnings": ["因子输出矩阵为空"],
        }
    oos_slice = cand_mat.iloc[int(len(cand_mat) * .55):int(len(cand_mat) * .80)]
    arr = oos_slice.to_numpy(dtype="float64")
    total_cells = max(1, arr.size)
    finite_mask = np.isfinite(arr)
    nan_ratio_pct = round((1.0 - float(np.sum(finite_mask)) / total_cells) * 100.0, 2)

    skews: list[float] = []
    for row in arr[::2]:
        v = row[np.isfinite(row)]
        if len(v) >= 8 and float(np.std(v)) > 1e-12:
            m = float(np.mean(v))
            s = float(np.std(v))
            skews.append(abs(float(np.mean(((v - m) / s) ** 3))))
    abs_skewness = round(float(np.mean(skews)), 2) if skews else None

    ranked = oos_slice.rank(axis=1, pct=True)
    ac_vals: list[float] = []
    if len(ranked) > 6:
        for i in range(5, len(ranked), 3):
            cur = ranked.iloc[i]
            prev = ranked.iloc[i - 5]
            both = cur.notna() & prev.notna()
            if int(both.sum()) >= 6:
                c_val = float(cur[both].corr(prev[both]))
                if math.isfinite(c_val):
                    ac_vals.append(c_val)
    rank_autocorr_5d = round(float(np.mean(ac_vals)), 3) if ac_vals else None

    warnings: list[str] = []
    if nan_ratio_pct > 35.0:
        warnings.append(f"样本外缺失率偏高 ({nan_ratio_pct:.1f}%)")
    if abs_skewness is not None and abs_skewness > 6.0:
        warnings.append(f"截面偏度极端 (|skew|={abs_skewness:.2f}，建议加 np.clip/log1p 抗极端值)")
    if rank_autocorr_5d is not None and rank_autocorr_5d < 0.15:
        warnings.append(f"5日秩自相关偏低 ({rank_autocorr_5d:.2f}，信号翻转快/换手偏高)")
    if float(np.std(arr[finite_mask])) < 1e-10 if np.any(finite_mask) else True:
        warnings.append("有效因子值近似常量，缺乏截面区分度")

    return {
        "nan_ratio_pct": nan_ratio_pct,
        "abs_skewness": abs_skewness,
        "rank_autocorr_5d": rank_autocorr_5d,
        "health_warnings": warnings,
    }


def _extract_json_obj(raw: str) -> dict[str, Any]:
    text = raw.strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass

    m = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if not m:
        raise ValueError(f"模型未返回有效的 JSON 对象: {text[:240]}")
    parsed = json.loads(m.group(0))
    if not isinstance(parsed, dict):
        raise ValueError("模型返回的 JSON 不是对象格式")
    return parsed


async def _call_deepseek(
    api_key: str,
    llm_model: str,
    messages: list[dict[str, str]],
) -> dict[str, Any]:
    from .autonomy import bounded
    async with httpx.AsyncClient(timeout=90.0) as client:
        resp = await client.post(
            DEEPSEEK_API_URL,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=bounded({
                "model": llm_model,
                "messages": messages,
                "response_format": {"type": "json_object"},
                "temperature": 0.4,
            }),
        )
        resp.raise_for_status()
        payload = resp.json()
    content = payload["choices"][0]["message"]["content"]
    return _extract_json_obj(content)


def _format_context_prompt(
    *,
    pool_id: str,
    rebalance_days: int,
    focus_note: str,
    mistakes: list[dict[str, Any]],
    factors: list[dict[str, Any]],
    round_feedback: list[str],
    round_no: int,
    paper_feedback: str = "",
) -> str:
    mistake_lines = [
        f"- #{m['id']} {m['symbol']}({m.get('name') or ''}) {m['base_date']}->{m['target_date']} 方向={m['direction']} 实际={m.get('actual_return_pct')}% | 教训: {m.get('error_note') or m.get('rationale', '')[:80]}"
        for m in mistakes[:6]
    ]
    active_lines = [
        f"- {f['name']} ({f['title']}): OOS_RankIC={((f.get('metrics') or {}).get('oos_rank_ic'))}, ICIR={((f.get('metrics') or {}).get('oos_icir'))}, 超额年化={((f.get('metrics') or {}).get('oos_excess_ann_return_pct'))}%"
        for f in factors
        if f["status"] == "active"
    ]
    rejected_lines = [
        f"- {f['name']} ({f['title']}): 状态={f['status']} | 诊断={f.get('feedback') or '无'}"
        for f in factors
        if f["status"] in ("rejected", "candidate")
    ][:8]

    parts = [
        f"你正在执行 RD-Agent 第 {round_no} 轮 A股/ETF Alpha 因子研发。",
        f"目标资产池：{POOLS[pool_id]['label']}，调仓持有周期：{rebalance_days} 个交易日。",
        f"用户研究偏好：{focus_note.strip() or '无特定偏好，请围绕低回撤、高RankIC、低相关性设计稳健因子'}",
        "\n【历史实盘错题本（请从失误教训中提炼风控/反转/量价灵感）】\n"
        + ("\n".join(mistake_lines) if mistake_lines else "- 暂无已结算错题，可重点结合量价微结构与波动调整趋势。"),
        "\n【模拟盘真实成交盈亏归因（真金白银亏损教训，请重点研发能规避此类回撤的防追高/退潮识别因子）】\n"
        + (paper_feedback if paper_feedback else "- 暂无实盘清仓亏损样本"),
        "\n【当前已入库活跃因子（严禁与它们高度同质，需争取最大相关性 < 0.85）】\n"
        + ("\n".join(active_lines) if active_lines else "- 暂无"),
        "\n【近期淘汰/候选因子及失败诊断（请吸取教训，勿重复同类低效思路）】\n"
        + ("\n".join(rejected_lines) if rejected_lines else "- 暂无"),
    ]
    if round_feedback:
        parts.append("\n【本轮次前序实验反馈】\n" + "\n".join(round_feedback))

    parts.append(
        """
【VibeQuant 机构级研究与防过拟合纪律】
1. 经济学直觉优先：必须基于 Fama-French / AQR 风险溢价、行为金融过度反应、资金微结构或波动率收敛逻辑构建（禁止无意义的算式拼接）。
2. 抗极端值与分布健康：A股存在涨跌停与极端放量，优先对比率型特征施加 `.clip(...)`、`np.log1p(...)` 或滚动排名 `.rolling(...).mean()` 平滑，避免截面偏度过大。
3. 换手率与 T+1 适配：调仓周期为 5~10 日，鼓励 10~40 日平滑窗口或 EMA 阻尼，避免高频噪音引发高换手损耗。
4. 简洁抗过拟合（Bailey & Lopez de Prado 准则）：核心自由参数不超过 3 个，严禁拟合魔法常数；避开与活跃库高相关（>=0.85）的同质因子。

【严格编码与返回规范】
请严格返回一个 JSON 对象，字段必须包含：
- "name": 英文蛇形标识（如 "amihud_liq_mom_15"）
- "title": 简短中文名称（15字以内）
- "hypothesis": 金融经济学逻辑假设（说明为何能在未来5日产生正超额收益且避免过拟合）
- "code": 完整 Python 函数代码字符串，必须满足以下硬约束：
  1. 必须定义 `def compute_factor(df):` 并返回与 `df` 等长的一维 `pd.Series`（数值越大代表预期未来收益越高）。
  2. 可用列仅限 `df['open']`, `df['high']`, `df['low']`, `df['close']`, `df['volume']`, `df['amount']`；环境中已预置 `pd` 和 `np`。
  3. 严禁写任何 `import` 语句，严禁使用双下划线属性。
  4. **严禁未来函数**：严禁 `.shift(-k)`、`.bfill()`、`fillna(method='bfill')`；**严禁对整列做全局 `df['close'].mean()` 或 `.std()`**，所有统计量必须使用 `.rolling(N, min_periods=...)`、`.ewm(span=N)`、`.pct_change(N)` 或正数 `.shift(k)`。
  5. 只能使用常规的 rolling / ewm / shift / pct_change / clip / where / rank 及 np 数学函数；禁止读写文件、`while`、`agg`、`transform`、`pipe`，`apply` 只能直接接 lambda。
  6. 注意除零保护（分母加 `+ 1e-8`）。
"""
    )
    return "\n".join(parts)


def _local_proposal(factors):
    """Finite, causal hypotheses. Never retry the same code as a new experiment."""
    seen = {f["code"].strip() for f in factors}
    for window in (20, 10, 40, 60):
        for key, title, expr in (
            ("eff", "趋势效率", "r.rolling(n).sum() / (r.abs().rolling(n).sum() + 1e-8)"),
            ("risk", "下行波动调整动量", "c.pct_change(n) / (r.clip(upper=0).rolling(n).std() + 1e-8)"),
            ("reversal", "偏离均线反转", "(c.rolling(n).mean() - c) / (c.rolling(n).std() + 1e-8)"),
        ):
            code = ("def compute_factor(df):\n    c = df['close'].astype(float)\n"
                    f"    r = c.pct_change()\n    n = {window}\n    return {expr}")
            if code not in seen:
                return dict(name=f"local_{key}_{window}", title=f"{window}日{title}",
                            hypothesis=f"检验{window}日{title}与后续持有期收益的正向关系", code=code)
    return None


def _hypotheses(factors):
    """Predeclared causal search space. Never recycle a rejected expression."""
    seen = {f["code"].strip() for f in factors}
    signals = {
        "flow": ("量价协同", "r * (v / (v.rolling(n).mean() + 1e-8)).clip(0, 3)"),
        "range": ("收盘强度", "(2*c - h - l) / (h - l + 1e-8)"),
        "body": ("日内动量", "c / o - 1"),
        "gap": ("隔夜回补", "1 - o / c.shift(1)"),
        "liquid": ("流动性", "-r.abs() / (a + 1)"),
        "draw": ("回撤修复", "c / c.rolling(n).max() - 1"),
        "tail": ("下行保护", "-r.clip(upper=0).abs()"),
        "pressure": ("抛压", "-(h - c) / (h - l + 1e-8) * v / (v.rolling(n).mean() + 1e-8)"),
    }
    transforms = {
        "mean": ("均值", "x.rolling(m).mean()"),
        "stable": ("稳定度", "x.rolling(m).mean() / (x.rolling(m).std() + 1e-8)"),
        "change": ("变化", "x.rolling(m).mean() - x.rolling(n).mean()"),
    }
    for n in (20, 40, 60, 30, 50, 80, 90, 120):
        for m in (5, 10, 3, 15, 8, 12):
            for op, (label, aggregate) in transforms.items():
                for family, (title, expr) in signals.items():
                    if "rolling(n)" not in expr and op != "change" and n != 20:
                        continue
                    code = ("def compute_factor(df):\n"
                            "    c = df['close'].astype(float)\n    r = c.pct_change()\n"
                            "    o = df['open']\n    h = df['high']\n    l = df['low']\n"
                            "    v = df['volume']\n    a = df['amount']\n"
                            f"    n = {n}\n    m = {m}\n    x = {expr}\n    return {aggregate}")
                    if code not in seen:
                        yield dict(name=f"local_{family}_{op}_{n}_{m}", title=f"{title} · {m}日{label}",
                                   hypothesis=f"检验{title}的{m}日{label}是否能区分后续持有期收益", code=code)


def research_focus(report):
    """Select a hypothesis family, never adjust trading thresholds from the loss sample."""
    if report.get("verified_exits_count", 0) >= 3 and (report.get("sold_early_rate_pct") or 0) >= 45:
        return "body", "提前退出，检验趋势延续"
    if len(report.get("stress_dates", [])) >= 2:
        return "tail", "多次净值回撤，检验下行风险"
    if report.get("worst_losses"):
        return "pressure", "个股亏损，检验高位抛压"
    return "", "常规探索"


async def _daily_proposal(factors, api_key, model, feedback, family=""):
    from itertools import islice
    choices = list(islice(_hypotheses(factors), 12))
    if family:
        focus = [p for p in islice((p for p in _hypotheses(factors)
                                     if p["name"].startswith("local_"+family+"_")), 12)]
        if focus:
            choices = focus
        else:
            family = ""
    original = None if family else _local_proposal(factors)
    if original:
        choices.insert(0, original)
    if not choices:
        return None
    if not api_key:
        # Alternate hypothesis families before the original library is exhausted.
        return choices[min(1, len(choices)-1) if original and len(factors) % 2 else 0]
    menu = [{"name": x["name"], "title": x["title"]} for x in choices]
    result = await _call_deepseek(api_key, model, [
        {"role":"system","content":"参考历史失误，从候选中选择一个可检验假设。仅返回 JSON，字段 name。不要生成代码。"},
        {"role":"user","content":json.dumps(dict(context=feedback[:1800], candidates=menu), ensure_ascii=False)}])
    for choice in choices:
        if result.get("name") == choice["name"]:
            return choice
    raise ValueError("AI 未选择合法候选")


def _eligible_for_promotion(gate, health):
    return gate["passed"] and gate["dsr_passed"] and health.get("nan_ratio_pct", 100) <= 45.0


def _check_pool(frames, meta, errors, expected, requested):
    from .market_quality import require_uncontested
    require_uncontested(frames, expected)
    stale = [key for key, df in frames.items() if df.empty or df.attrs.get("fallback_bar")
             or meta.get(key, {}).get("source") == "cached_stale"
             or str(df["date"].iloc[-1])[:10] != expected]
    if errors or stale or len(frames) < max(6, requested):
        raise ValueError(f"{expected} 行情未齐，载入 {len(frames)}/{requested}，过期 {len(stale)}，错误 {len(errors)}，暂停因子变更")


async def stream_rd_evolution(
    pool_id: str = "etf_core",
    rounds: int = 2,
    llm_model: str = "deepseek-flash",
    rebalance_days: int = 5,
    focus_note: str = "",
    _nested: bool = False,
    _loaded: tuple | None = None,
    _daily_key: str | None = None,
    _local: bool = False,
    _family: str = "",
) -> AsyncIterator[str]:
    global _ACTIVE_EVOLVE_TASK
    rounds = max(1, min(rounds, 5))
    if pool_id not in POOLS:
        yield _sse({"type": "rd_error", "message": f"未知资产池: {pool_id}"})
        return

    acquired = False
    if not _nested:
        if not _EVOLVE_LOCK.acquire(blocking=False):
            yield _sse(
                {
                    "type": "rd_error",
                    "message": f"已有任务「{_ACTIVE_EVOLVE_TASK}」正在运行，请等待其完成或停止后再试，避免并发冲突。",
                }
            )
            return
        _ACTIVE_EVOLVE_TASK = "RD-Agent 自动进化"
        acquired = True

    try:
        try:
            api_key = "" if _local else _read_deepseek_key()
        except Exception as exc:
            yield _sse({"type": "rd_error", "message": str(exc)})
            return

        yield _sse(
            {
                "type": "rd_started",
                "pool_id": pool_id,
                "pool_label": POOLS[pool_id]["label"],
                "rounds": rounds,
                "llm_model": llm_model,
                "rebalance_days": rebalance_days,
            }
        )

        if not _nested:
            yield _sse({"type": "rd_status", "message": "正在自动结算到期复盘预测并刷新错题本..."})
            try:
                s_res = await asyncio.to_thread(settle_due_predictions)
                if s_res.get("settled_count", 0) > 0:
                    yield _sse({"type": "rd_status", "message": f"已先行结算 {s_res['settled_count']} 条到期预测并更新错题本"})
            except Exception:
                pass

        yield _sse({"type": "rd_status", "message": f"正在异步加载 {POOLS[pool_id]['label']} 行情与构建验证面板..."})
        frames, meta, sync_errors = _loaded or await asyncio.to_thread(
            load_pool_frames, pool_id=pool_id, lookback_days=480, force_refresh=False
        )
        if not _nested and frames:
            try:
                from .sentiment_service import _recent_trade_date_str

                expected_td = _recent_trade_date_str()
                pool_latest = max((str(v.get("last_date") or "") for v in meta.values()), default="")
                if not pool_latest or pool_latest < expected_td:
                    yield _sse({"type": "rd_status", "message": f"检测到行情池缓存({pool_latest or '旧'})落后于 {expected_td}，正在自动同步最新日线..."})
                    frames, meta, sync_errors = await asyncio.to_thread(
                        load_pool_frames, pool_id=pool_id, lookback_days=480, force_refresh=True
                    )
            except Exception:
                pass
        _check_pool(frames, meta, sync_errors, latest_session(datetime.now(CST)).isoformat(),
                    len(get_pool_symbols(pool_id)))

        panel = await asyncio.to_thread(_build_panel, frames, meta, rebalance_days=rebalance_days)
        active_factors = await asyncio.to_thread(get_active_factors)

        def _precompute_active() -> dict[str, Any]:
            mats: dict[str, Any] = {}
            for af in active_factors:
                try:
                    mats[af["name"]] = _compute_factor_matrix(af["code"], panel)
                except Exception:
                    continue
            return mats

        active_matrices = await asyncio.to_thread(_precompute_active)
        if len(active_matrices) != len(active_factors):
            raise ValueError("活跃因子计算不完整，暂停相关性检验及晋升")
        mistakes, paper_feedback = [], ""
        if not _local:
            review_sum = await asyncio.to_thread(get_review_summary, limit=15)
            mistakes = review_sum.get("mistakes", [])
            try:
                from .evolution_hub import build_rd_agent_paper_feedback_text

                paper_feedback = await asyncio.to_thread(build_rd_agent_paper_feedback_text)
            except Exception:
                paper_feedback = ""
        all_factors_snapshot = await asyncio.to_thread(list_factors)
        round_feedback: list[str] = []
        round_results: list[dict[str, Any]] = []
        promoted_count = 0

        system_msg = {
            "role": "system",
            "content": "你是精通微软 RD-Agent 与 Qlib 量化体系的资深 A股/ETF 多因子研究员，严格输出合法 JSON，不泄露任何未来函数。",
        }

        for rno in range(1, rounds + 1):
            yield _sse({"type": "rd_round_start", "round": rno, "total_rounds": rounds})
            user_prompt = _format_context_prompt(
                pool_id=pool_id,
                rebalance_days=rebalance_days,
                focus_note=focus_note,
                mistakes=mistakes,
                factors=all_factors_snapshot,
                round_feedback=round_feedback,
                round_no=rno,
                paper_feedback=paper_feedback,
            )

            try:
                if _nested or _local:
                    proposal = await _daily_proposal(all_factors_snapshot, api_key, llm_model, paper_feedback, _family)
                else:
                    proposal = await _call_deepseek(api_key, llm_model,
                                                    [system_msg, {"role":"user","content":user_prompt}])
            except Exception as exc:
                err_msg = f"第 {rno} 轮调用 {llm_model} 失败: {exc}"
                yield _sse({"type": "rd_error", "message": err_msg})
                round_feedback.append(err_msg)
                continue

            if not proposal:
                yield _sse({"type": "rd_status", "message": "本地研究模板已全部检验，跳过重复试验"})
                break
            name = str(proposal.get("name") or f"rd_factor_r{rno}").strip()
            title = str(proposal.get("title") or name).strip()
            hypothesis = str(proposal.get("hypothesis") or "").strip()
            code = str(proposal.get("code") or "").strip()

            yield _sse(
                {
                    "type": "rd_hypothesis",
                    "round": rno,
                    "name": name,
                    "title": title,
                    "hypothesis": hypothesis,
                }
            )
            yield _sse({"type": "rd_code", "round": rno, "name": name, "code": code})

            # Evaluate with up to 2 LLM self-repair attempts on AST/lookahead/runtime errors
            metrics: dict[str, Any] | None = None
            cand_mat = None
            last_err: str | None = None

            for attempt in range(3):
                try:
                    if not (_nested or _local):
                        await asyncio.to_thread(probe_factor, code, max(frames.values(), key=len))
                    metrics, cand_mat = await asyncio.to_thread(
                        evaluate_factor_with_matrix,
                        code,
                        frames,
                        meta,
                        rebalance_days=rebalance_days,
                        top_k=5,
                        panel=panel,
                        n_trials=max(1, len(all_factors_snapshot) + rno),
                        n_perms=150,
                    )
                    last_err = None
                    break
                except (FactorSecurityError, LookaheadBiasError, FactorExecutionError, Exception) as exc:
                    last_err = str(exc)
                    if _nested or _local or attempt >= 2:
                        break
                    yield _sse(
                        {
                            "type": "rd_repair",
                            "round": rno,
                            "attempt": attempt + 1,
                            "error": last_err,
                        }
                    )
                    repair_prompt = (
                        f"你刚才编写的因子 `{name}` 未通过安全沙箱 / 防未来函数 / 回测验证：\n"
                        f"错误信息：{last_err}\n\n"
                        f"原代码：\n```python\n{code}\n```\n\n"
                        "请修复该错误，确保仅使用严格因果滚动计算（禁止全局统计量、禁止 import、禁止负向 shift），并返回完整 JSON 对象（含 name, title, hypothesis, code）。"
                    )
                    try:
                        repaired = await _call_deepseek(
                            api_key,
                            llm_model,
                            [system_msg, {"role": "user", "content": repair_prompt}],
                        )
                        code = str(repaired.get("code") or code).strip()
                        hypothesis = str(repaired.get("hypothesis") or hypothesis).strip()
                        yield _sse({"type": "rd_code", "round": rno, "name": name, "code": code})
                    except Exception as rep_exc:
                        last_err = f"{last_err} | 自动修复请求失败: {rep_exc}"
                        break

            if last_err is not None or metrics is None or cand_mat is None:
                feedback = f"未通过防未来函数或代码执行检查：{last_err}"
                saved = await asyncio.to_thread(
                    save_factor,
                    name=name,
                    title=title,
                    category="local" if _local else "rd_agent", daily_key=_daily_key,
                    hypothesis=hypothesis,
                    code=code,
                    status="rejected",
                    metrics=None,
                    feedback=feedback,
                    round_no=rno,
                )
                all_factors_snapshot.insert(0, saved)
                round_feedback.append(f"第{rno}轮 {saved['name']} 失败：{feedback}")
                round_results.append({"round": rno, "factor": saved, "decision": "rejected"})
                yield _sse(
                    {
                        "type": "rd_decision",
                        "round": rno,
                        "factor_id": saved.get("id"),
                        "name": saved.get("name"),
                        "title": title,
                        "decision": "rejected",
                        "feedback": feedback,
                        "metrics": None,
                    }
                )
                continue

            pre_holdout = cand_mat.iloc[:int(len(cand_mat) * .80)]
            max_corr, corr_name = await asyncio.to_thread(compute_max_factor_corr, pre_holdout, active_matrices)
            health = await asyncio.to_thread(_compute_factor_health, cand_mat)
            metrics["max_corr_with_active"] = max_corr
            metrics["most_correlated_factor"] = corr_name
            metrics["factor_health"] = health

            oos_ic = metrics.get("oos_rank_ic") or 0.0
            oos_icir = metrics.get("oos_icir") or 0.0
            excess_ann = metrics.get("oos_excess_ann_return_pct") or 0.0
            hold_ic = metrics.get("holdout_rank_ic") or 0.0
            hold_excess = metrics.get("holdout_excess_ann_return_pct") or 0.0
            perm_p = float(metrics["perm_p_value"] if metrics.get("perm_p_value") is not None else 1.0)
            dsr_p = float(metrics.get("dsr_prob") or 0.0)
            trials_n = int(metrics.get("n_trials") or len(all_factors_snapshot) + 1)

            gate = evaluate_research_gate(
                is_rank_ic=float(metrics.get("is_rank_ic") or 0.0),
                oos_rank_ic=oos_ic,
                oos_icir=oos_icir,
                oos_excess_ann_return_pct=excess_ann,
                holdout_rank_ic=hold_ic,
                holdout_icir=float(metrics.get("holdout_icir") or 0.0),
                holdout_excess_ann_return_pct=hold_excess,
                perm_p_value=perm_p,
                dsr_prob=dsr_p,
                n_trials=trials_n,
                max_corr=max_corr,
            )
            metrics["validation_gate"] = gate

            health_note = ""
            if health.get("health_warnings"):
                health_note = f" | 分布健康提示：{'；'.join(health['health_warnings'])}"

            if _eligible_for_promotion(gate, health):
                decision = "active"
                promoted_count += 1
                feedback = (
                    f"晋升活跃库 [质检 {gate['grade']} 级]：OOS RankIC={oos_ic:+.4f}, ICIR={oos_icir:.2f}, "
                    f"Holdout 留出 IC={hold_ic:+.4f}(超额{hold_excess:+.1f}%), 重叠校正 p={perm_p:.3f}, "
                    f"DSR={dsr_p * 100:.0f}%, 最大相关性={max_corr:.2f} (<0.85)。{health_note}"
                )
            elif gate["grade"] == "C" or gate["passed"]:
                decision = "candidate"
                feedback = (
                    f"存入候选池 [质检 {gate['grade']} 级]：OOS RankIC={oos_ic:+.4f}, Holdout IC={hold_ic:+.4f}, p={perm_p:.3f}（未全过严格晋升门槛："
                    + "；".join(gate["reasons"] or ["仅满足候选基准"])
                    + f"）。{health_note}"
                )
            else:
                decision = "rejected"
                feedback = "淘汰原因 [质检 D 级]：" + "；".join(gate["reasons"] or ["防过拟合质检未通过"]) + health_note

            saved = await asyncio.to_thread(
                save_factor,
                name=name,
                title=title,
                category="local" if _local else "rd_agent", daily_key=_daily_key,
                hypothesis=hypothesis,
                code=code,
                status=decision,
                metrics=metrics,
                feedback=feedback,
                round_no=rno,
            )
            all_factors_snapshot.insert(0, saved)
            if decision == "active":
                active_matrices[saved["name"]] = cand_mat

            round_feedback.append(f"第{rno}轮 {saved['name']}({title}) -> {decision}：{feedback}")
            round_results.append({"round": rno, "factor": saved, "decision": decision})
            yield _sse(
                {
                    "type": "rd_decision",
                    "round": rno,
                    "factor_id": saved.get("id"),
                    "name": saved.get("name"),
                    "title": title,
                    "decision": decision,
                    "feedback": feedback,
                    "metrics": metrics,
                }
            )

        run_summary = {
            "pool_id": pool_id,
            "rounds": rounds,
            "promoted_count": promoted_count,
            "sync_errors": len(sync_errors),
            "results": [
                {
                    "round": x["round"],
                    "name": x["factor"]["name"],
                    "title": x["factor"]["title"],
                    "decision": x["decision"],
                    "metrics": x["factor"].get("metrics"),
                }
                for x in round_results
            ],
        }
        await asyncio.to_thread(
            save_rd_run,
            pool_id=pool_id,
            llm_model=llm_model,
            rounds=rounds,
            promoted_count=promoted_count,
            summary=run_summary,
        )
        yield _sse({"type": "rd_done", **run_summary})
    except Exception as exc:
        yield _sse({"type": "rd_error", "message": f"RD-Agent 运行异常: {exc}"})
    finally:
        if acquired:
            _ACTIVE_EVOLVE_TASK = None
            _EVOLVE_LOCK.release()


async def stream_daily_evolve(
    pool_id: str = "ashare_core",
    llm_model: str = "deepseek-flash",
    rebalance_days: int = 5,
    use_ai: bool = False,
    _research_only: bool = False,
    _weekend_day: str | None = None,
    _family: str = "",
) -> AsyncIterator[str]:
    from .evolution_hub import audit_active_factors_rolling_ic, refresh_statistical_rules
    from .meta_alpha import evolve_meta_weights, run_meta_predict_watchlist
    from .sentiment_service import ensure_fresh_sentiment, sentiment_is_fresh

    global _ACTIVE_EVOLVE_TASK
    if pool_id not in POOLS:
        yield _sse({"type": "rd_error", "message": f"未知资产池: {pool_id}"})
        return
    if not _EVOLVE_LOCK.acquire(blocking=False):
        yield _sse({"type": "rd_error", "message": f"已有任务「{_ACTIVE_EVOLVE_TASK}」正在运行"})
        return

    _ACTIVE_EVOLVE_TASK = "每日复盘与进化"
    try:
        now = datetime.now(CST)
        if _weekend_day:
            from . import weekend, research_history
            weekend.guard(_weekend_day)
            if not _research_only or use_ai or pool_id != "ashare_core":
                raise ValueError("周末仅允许本地核心池研究")
        elif not is_session(now.date()) or now.strftime("%H:%M") < "15:10":
            raise ValueError("每日进化仅在交易日北京时间 15:10 收盘确认后运行")
        day = _weekend_day or now.date().isoformat()
        result = {"pool_id": pool_id, "date": day, "promoted": 0}
        yield _sse({"type": "daily_started", "pool_id": pool_id, "pool_label": POOLS[pool_id]["label"]})
        if not _research_only:
            yield _sse({"type": "rd_status", "message": "正在结算到期预测及五维权重"})
            settled = await asyncio.to_thread(settle_due_predictions, refresh_rules=False)
            summary = await asyncio.to_thread(get_review_summary, limit=15)
            result["settled"] = settled.get("settled_count", 0)
            yield _sse({"type": "daily_settle", "settled_count": result["settled"],
                        "skipped_count": settled.get("skipped_count", 0), "win_rate_pct": summary.get("win_rate_pct"),
                        "pending_count": summary.get("pending_count", 0), "mistakes_count": len(summary.get("mistakes") or [])})
            if settled.get("skipped_count"):
                raise ValueError(f"复盘有 {settled['skipped_count']} 笔到期未确认，请核对日线后重试")
            learned = await asyncio.to_thread(evolve_meta_weights, auto_prereq=False)
            result["evolved"] = learned["evolved_count"]
            if learned["unresolved_count"]:
                raise ValueError(f"五维预测还有 {learned['unresolved_count']} 笔到期行情未确认，补齐后重试")

            yield _sse({"type": "rd_status", "message": "核验收盘情绪，生成自选股下一交易日五维预测"})
            sentiment, _, msg = await asyncio.to_thread(ensure_fresh_sentiment)
            if not sentiment_is_fresh(sentiment, day):
                raise ValueError(f"情绪对账失败，暂停生成预测。{msg}")
            batch = await asyncio.to_thread(run_meta_predict_watchlist, auto_prereq=False, required_base_date=day)
            result.update(created=batch["created_count"], frozen=batch["skipped_count"])
            yield _sse({"type": "rd_status", "message": f"五维结算 {result['evolved']} 笔，新增 {result['created']} 笔，保留已冻结 {result['frozen']} 笔"})
            if batch["failed_count"]:
                first = batch["failed"][0]
                raise ValueError(f"五维预测 {batch['failed_count']} 笔失败，{first['symbol']} {first['error']}，重试仅补缺")
        yield _sse({"type": "rd_status", "message": "正在同步收盘日线并检查行情完整性"})
        if _weekend_day:
            frames = await asyncio.to_thread(research_history.load_history, pool_id)
            weekend.guard(day)
            if any(str(df.date.max())[:10] != day for df in frames.values()):
                raise ValueError("研究样本超出补跑交易日")
            loaded = ({k: df.tail(480).reset_index(drop=True) for k,df in frames.items()},
                      {k: {"is_etf": False, "source": "verified_close"} for k in frames}, [])
        else:
            loaded = await asyncio.to_thread(load_pool_frames, pool_id=pool_id, lookback_days=480, force_refresh=True)
        frames, meta, errors = loaded
        requested = len(get_pool_symbols(pool_id))
        _check_pool(frames, meta, errors, day, requested)
        yield _sse({"type": "daily_sync", "pool_id": pool_id, "loaded": len(frames),
                    "requested": requested, "latest_date": day})
        if not _weekend_day:
            await asyncio.to_thread(refresh_statistical_rules)
        audit = await asyncio.to_thread(audit_active_factors_rolling_ic, pool_id=pool_id,
                                        rebalance_days=rebalance_days, auto_hibernate=True, loaded=(frames, meta))
        if audit.get("error") or any(it["health"] == "error" for it in audit["items"]):
            raise ValueError(audit.get("error") or "因子审计异常，请检查健康度详情")
        result["hibernated"] = len(audit["hibernated"])
        yield _sse({"type": "rd_status", "message": f"已刷新校准及模拟盘归因，审计 {audit['audited']} 个因子，休眠 {result['hibernated']} 个"})
        key = f"{day}/{pool_id}/{rebalance_days}"
        prior = next((f for f in await asyncio.to_thread(list_factors) if f.get("daily_key") == key), None)
        if _weekend_day:
            weekend.guard(day)
        if prior:
            result["decision"] = "skipped"
            yield _sse({"type": "rd_status", "message": "本交易日该池与周期已有研究记录，跳过重复生成"})
        else:
            async for chunk in stream_rd_evolution(
                pool_id=pool_id, rounds=1, llm_model=llm_model if use_ai else "local",
                rebalance_days=rebalance_days, focus_note="针对近期错题检验新假设",
                _nested=True, _loaded=loaded, _daily_key=key, _local=not use_ai, _family=_family,
            ):
                event = json.loads(chunk.removeprefix("data: "))
                yield chunk
                if event["type"] == "rd_error":
                    return
                if event["type"] == "rd_done":
                    result["promoted"] = event["promoted_count"]
                    result["decision"] = event["results"][0]["decision"] if event["results"] else "exhausted"
            if "decision" not in result:
                raise RuntimeError("研究流程未返回验证结果")
        yield _sse({"type": "daily_done", **result})
    except Exception as exc:
        yield _sse({"type": "rd_error", "message": f"每日进化未完成，{exc}"})
    finally:
        _ACTIVE_EVOLVE_TASK = None
        _EVOLVE_LOCK.release()


async def run_daily_research(*, research_only=False, use_ai=False, family="", weekend_day=None) -> dict:
    """Use the daily workflow with local proposals unless AI selection is explicitly enabled."""
    result = None
    async for chunk in stream_daily_evolve(_research_only=research_only, use_ai=use_ai, _family=family, _weekend_day=weekend_day):
        event = json.loads(chunk.removeprefix("data: "))
        if event["type"] == "rd_error":
            raise RuntimeError(event["message"])
        if event["type"] == "daily_done":
            result = event
    if not result:
        raise RuntimeError("每日进化未完成")
    return result
