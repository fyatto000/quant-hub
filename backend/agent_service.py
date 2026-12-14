from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pandas as pd

from .config import HOST, PORT, TRADING_AGENTS_CLI
from .market_data import parse_symbol
from .rd_agent_service import DEEPSEEK_API_URL, _extract_json_obj, _read_deepseek_key


def _sse(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


async def stream_trading_agent(
    prompt: str,
    time_limit: str = "4m",
    model: str | None = None,
) -> AsyncIterator[str]:
    if not TRADING_AGENTS_CLI.exists():
        yield _sse({"type": "error", "message": f"TradingAgents 入口不存在: {TRADING_AGENTS_CLI}"})
        return

    enriched_prompt = prompt
    try:
        from .evolution_hub import build_trading_agent_evolution_brief

        m_sym = re.search(r"(XSHG|XSHE):\d{6}", prompt)
        hint_sym = m_sym.group(0) if m_sym else None
        ev_brief = await asyncio.to_thread(build_trading_agent_evolution_brief, hint_sym)
        if ev_brief:
            enriched_prompt = f"{ev_brief}\n\n{prompt}"
    except Exception:
        pass

    env = {**os.environ, "QUANT_HUB_URL": f"http://{HOST}:{PORT}"}
    args = [
        "node",
        str(TRADING_AGENTS_CLI),
        "-p",
        enriched_prompt,
        "--json",
        "--limit",
        f"question.time={time_limit}",
    ]
    if model:
        args.extend(["--model", model])

    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        limit=4 * 1024 * 1024,
    )

    yield _sse({"type": "started", "time_limit": time_limit, "model": model})

    saw_terminal = False
    last_thinking_ts = 0.0
    try:
        assert proc.stdout is not None
        while True:
            raw_line = await proc.stdout.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                envelope = json.loads(line)
            except json.JSONDecodeError:
                continue

            parent = envelope.get("parent")
            event = envelope.get("event") or {}
            ev_type = event.get("type")

            if ev_type == "tool.called":
                yield _sse(
                    {
                        "type": "tool_start",
                        "call": event.get("call"),
                        "name": event.get("name"),
                        "label": event.get("label") or event.get("name"),
                        "subagent": bool(parent),
                    }
                )
            elif ev_type == "tool.completed":
                yield _sse(
                    {
                        "type": "tool_done",
                        "call": event.get("call"),
                        "summary": event.get("summary") or "",
                        "source": event.get("source") or "",
                        "asOf": event.get("asOf") or "",
                    }
                )
            elif ev_type == "tool.failed":
                err = event.get("error") or {}
                yield _sse(
                    {
                        "type": "tool_error",
                        "call": event.get("call"),
                        "message": err.get("message") or "tool failed",
                    }
                )
            elif ev_type == "model.reasoning.delta" and not parent:
                now = time.monotonic()
                if now - last_thinking_ts >= 2.0:
                    last_thinking_ts = now
                    yield _sse({"type": "thinking"})
            elif ev_type == "model.text.delta" and not parent:
                text = event.get("text")
                if text:
                    yield _sse({"type": "text_delta", "text": text})
            elif ev_type == "notice" and not parent:
                level = event.get("level")
                if level in ("warn", "error"):
                    yield _sse({"type": "notice", "level": level, "text": event.get("text") or ""})
            elif ev_type == "turn.completed":
                saw_terminal = True
                yield _sse(
                    {
                        "type": "done",
                        "answer": event.get("answer") or "",
                        "sources": event.get("sources") or [],
                        "durationMs": event.get("durationMs") or 0,
                        "usage": event.get("usage") or {},
                    }
                )
            elif ev_type == "turn.failed":
                saw_terminal = True
                err = event.get("error") or {}
                yield _sse({"type": "error", "message": err.get("message") or "Agent failed"})
            elif ev_type == "turn.cancelled":
                saw_terminal = True
                yield _sse({"type": "error", "message": "已停止分析"})

        rc = await proc.wait()
        if not saw_terminal:
            stderr_bytes = await proc.stderr.read() if proc.stderr else b""
            err_text = stderr_bytes.decode("utf-8", errors="replace").strip()
            yield _sse(
                {
                    "type": "error",
                    "message": err_text or f"TradingAgents 进程提前退出 (code={rc})",
                }
            )
    except Exception as exc:
        if not saw_terminal:
            yield _sse({"type": "error", "message": f"后端流式异常: {exc}"})
    finally:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except Exception:
                proc.kill()


def _sanitize_bar(
    raw: dict[str, Any],
    date_str: str,
    prev_close: float,
    last_close: float,
    decimals: int,
) -> dict[str, Any]:
    lo_bound = last_close * 0.6
    hi_bound = last_close * 1.5

    def _num(val: Any, fallback: float) -> float:
        try:
            f = float(val)
        except (TypeError, ValueError):
            return fallback
        if not pd.notna(f) or f <= 0:
            return fallback
        return min(max(f, lo_bound), hi_bound)

    c = _num(raw.get("close"), prev_close)
    o = _num(raw.get("open"), prev_close)
    h_raw = _num(raw.get("high"), max(o, c))
    l_raw = _num(raw.get("low"), min(o, c))
    hi = max(h_raw, o, c)
    lo = min(l_raw, o, c)
    return {
        "date": date_str,
        "open": round(o, decimals),
        "high": round(hi, decimals),
        "low": round(lo, decimals),
        "close": round(c, decimals),
    }


async def extract_ta_forecast(
    *,
    symbol: str,
    name: str,
    last_date: str,
    last_close: float,
    report_text: str,
    pred_len: int = 5,
    llm_model: str = "deepseek-flash",
) -> dict[str, Any]:
    pred_len = max(1, min(pred_len, 10))
    parsed = parse_symbol(symbol)
    decimals = 3 if parsed.is_etf else 2
    api_key = _read_deepseek_key()

    future_dates = [
        d.strftime("%Y-%m-%d")
        for d in pd.bdate_range(start=pd.Timestamp(last_date) + pd.Timedelta(days=1), periods=pred_len)
    ]

    prompt = (
        f"请阅读下面对 {name}({parsed.canonical_key}) 的投研分析报告，"
        f"截至日期 {last_date}，基准收盘价 {last_close}。\n"
        f"请严格输出一个 JSON 对象，用于前端绘图与大白话解读，字段必须包含：\n"
        f'- "direction": "bullish" | "bearish" | "neutral"\n'
        f'- "next_day_bias": 用1句通俗大白话说明下一个交易日({future_dates[0]})的大概率走势与注意价位（不超过45字）\n'
        f'- "plain_summary": 字符串数组（3到4条），用没有任何专业黑话的大白话概括结论、该不该买、在哪买/止损\n'
        f'- "expected_return_pct": 未来{pred_len}日预期涨跌幅数字（如 1.5 或 -2.0）\n'
        f'- "support_price": 关键支撑位数字（或 null）\n'
        f'- "resistance_price": 关键压力位数字（或 null）\n'
        f'- "stop_loss_price": 硬止损位数字（或 null）\n'
        f'- "predicted_bars": 长度为 {pred_len} 的数组，对应日期 {future_dates}，每项含 open, high, low, close 四个数字，'
        f"走势形态与终点涨跌幅须严格忠实于报告推演（例如报告说先回踩支撑再修复，则前1-2根先小幅下探再回升至目标位）。\n\n"
        f"【研判报告原文】\n{report_text[:6500]}"
    )

    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.post(
            DEEPSEEK_API_URL,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": llm_model,
                "messages": [
                    {"role": "system", "content": "你是严谨的量化投研结构化抽取助手，只输出合法 JSON。"},
                    {"role": "user", "content": prompt},
                ],
                "response_format": {"type": "json_object"},
                "temperature": 0.2,
            },
        )
        resp.raise_for_status()
        payload = resp.json()

    raw_obj = _extract_json_obj(payload["choices"][0]["message"]["content"])
    raw_bars = raw_obj.get("predicted_bars")
    if not isinstance(raw_bars, list):
        raw_bars = []

    clean_bars: list[dict[str, Any]] = []
    prev_c = float(last_close)
    for i, dt in enumerate(future_dates):
        item = raw_bars[i] if i < len(raw_bars) and isinstance(raw_bars[i], dict) else {}
        bar = _sanitize_bar(item, dt, prev_c, float(last_close), decimals)
        clean_bars.append(bar)
        prev_c = float(bar["close"])

    def _opt_price(val: Any) -> float | None:
        if val is None:
            return None
        try:
            f = float(val)
        except (TypeError, ValueError):
            return None
        if not pd.notna(f) or f <= 0 or f < last_close * 0.5 or f > last_close * 1.8:
            return None
        return round(f, decimals)

    summary_list = raw_obj.get("plain_summary")
    if not isinstance(summary_list, list):
        summary_list = []
    plain_summary = [str(x).strip() for x in summary_list if str(x).strip()][:5]

    direction = str(raw_obj.get("direction") or "neutral").lower()
    if direction not in ("bullish", "bearish", "neutral"):
        direction = "neutral"

    try:
        exp_ret = round(float(raw_obj.get("expected_return_pct")), 2)
    except (TypeError, ValueError):
        exp_ret = round((clean_bars[-1]["close"] / last_close - 1.0) * 100.0, 2)

    return {
        "symbol": parsed.code,
        "canonical_key": parsed.canonical_key,
        "name": name,
        "is_etf": parsed.is_etf,
        "last_date": last_date,
        "last_close": round(float(last_close), decimals),
        "direction": direction,
        "next_day_bias": str(raw_obj.get("next_day_bias") or "").strip(),
        "plain_summary": plain_summary,
        "expected_return_pct": exp_ret,
        "support_price": _opt_price(raw_obj.get("support_price")),
        "resistance_price": _opt_price(raw_obj.get("resistance_price")),
        "stop_loss_price": _opt_price(raw_obj.get("stop_loss_price")),
        "predicted_bars": clean_bars,
    }


async def chat_with_report(
    *,
    symbol: str,
    name: str,
    last_date: str,
    last_close: float | None,
    report_text: str,
    kronos_summary: str,
    history: list[dict[str, str]],
    question: str,
    llm_model: str = "deepseek-flash",
) -> dict[str, Any]:
    api_key = _read_deepseek_key()
    ctx_parts = [
        f"当前标的：{name}({symbol})，最新日期 {last_date}，参考价格 {last_close if last_close is not None else '未知'}。",
    ]
    if kronos_summary:
        ctx_parts.append(f"【Kronos GPU 模型预测】{kronos_summary}")
    try:
        from .evolution_hub import build_trading_agent_evolution_brief

        ev_brief = build_trading_agent_evolution_brief(symbol=symbol)
        if ev_brief:
            ctx_parts.append(ev_brief)
    except Exception:
        pass
    if report_text:
        ctx_parts.append(f"【TradingAgents 研判报告】\n{report_text[:7000]}")
    else:
        ctx_parts.append("提示：用户尚未运行右侧 TradingAgents 研判报告，请按已有市场常识和 Kronos 摘要清晰解答，若缺少具体研判数值请诚实说明。")

    messages: list[dict[str, str]] = [
        {
            "role": "system",
            "content": (
                "你是接地气、严谨且不夸大确定性的私人量化投研顾问。\n"
                "你的职责是把复杂的投研报告翻译成普通投资者一听就懂的中文：\n"
                "1. 解释专业术语（如 ADX、VaR95、β、α、VWMA、PVO、MFI、RankIC、ICIR 等）时，用通俗比喻 + 报告中的真实数值解释它当前代表什么含义。\n"
                "2. 被问到“明天涨还是跌”或买卖操作时，必须诚实区分事实与概率，结合支撑位/压力位/硬止损位给出明确条件判断，严禁拍胸脯说必涨。\n"
                "3. 回答精炼直接，善用要点分条。\n\n"
                + "\n\n".join(ctx_parts)
            ),
        }
    ]
    for item in history[-8:]:
        role = item.get("role")
        content = (item.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content[:2500]})
    messages.append({"role": "user", "content": question.strip()})

    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.post(
            DEEPSEEK_API_URL,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": llm_model,
                "messages": messages,
                "temperature": 0.3,
            },
        )
        resp.raise_for_status()
        payload = resp.json()

    reply = str(payload["choices"][0]["message"]["content"] or "").strip()
    return {"reply": reply, "model": llm_model}
