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

from .trading_calendar import future_sessions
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
            elif ev_type == "turn.completed" and not parent:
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


def _parse_float_loose(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if pd.notna(f) else None
    s = str(val).strip().replace(",", "")
    if not s:
        return None
    m = re.search(r"[+-]?\d+(?:\.\d+)?", s)
    if not m:
        return None
    try:
        f = float(m.group(0))
        return f if pd.notna(f) else None
    except ValueError:
        return None


def _clip_report_for_extract(report_text: str, max_chars: int = 9000) -> str:
    txt = str(report_text or "").strip()
    if len(txt) <= max_chars:
        return txt
    head = max_chars // 2
    tail = max_chars - head
    return f"{txt[:head]}\n\n[...报告中段略，以下保留末尾标准预测复盘卡...]\n\n{txt[-tail:]}"


def _extract_report_card_fallback(
    report_text: str,
    last_close: float,
    decimals: int,
) -> dict[str, Any]:
    """Deterministically parse direction, expected return & key price levels from Markdown report card."""
    txt = str(report_text or "")
    out: dict[str, Any] = {
        "direction": None,
        "expected_return_pct": None,
        "support_price": None,
        "resistance_price": None,
        "stop_loss_price": None,
    }
    lo_b, hi_b = last_close * 0.5, last_close * 1.8

    def _valid_px(v: float | None) -> float | None:
        if v is None or v <= 0 or v < lo_b or v > hi_b:
            return None
        return round(v, decimals)

    # Direction
    m_dir = re.search(r"(?:方向判断|综合方向|方向)[^\n]{0,40}\b(bullish|bearish|neutral)\b", txt, re.I)
    if m_dir:
        out["direction"] = m_dir.group(1).lower()
    else:
        m_cn = re.search(r"(?:方向判断|方向)[^\n]{0,25}(看多|偏多|看空|偏空|震荡)", txt)
        if m_cn:
            tok = m_cn.group(1)
            out["direction"] = "bullish" if "多" in tok else ("bearish" if "空" in tok else "neutral")

    # Expected return %
    for pat in (
        r"(?:方向判断|预期涨跌|中位预期|预期幅度|预期)[^\n]{0,40}?([+-]?\d+(?:\.\d+)?)\s*%",
        r"\bbearish\b[^\n]{0,30}?([+-]?\d+(?:\.\d+)?)\s*%",
        r"\bbullish\b[^\n]{0,30}?([+-]?\d+(?:\.\d+)?)\s*%",
    ):
        m_ret = re.search(pat, txt, re.I)
        if m_ret:
            val = _parse_float_loose(m_ret.group(1))
            if val is not None and -40.0 <= val <= 40.0:
                if out["direction"] == "bearish" and val > 0 and "-" in m_ret.group(0):
                    val = -val
                out["expected_return_pct"] = round(val, 2)
                break

    # Key price levels: support, resistance, stop-loss
    for key, pat in (
        ("support_price", r"(?:关键支撑|支撑位|支撑)\s*[:：]?\s*([0-9]+(?:\.[0-9]+)?)"),
        ("resistance_price", r"(?:关键阻力|关键压力|压力位|阻力位|压力|阻力)\s*[:：]?\s*([0-9]+(?:\.[0-9]+)?)"),
        ("stop_loss_price", r"(?:失效止损|硬止损|止损位|止损)\s*[:：]?\s*([0-9]+(?:\.[0-9]+)?)"),
    ):
        for m in re.finditer(pat, txt):
            px = _valid_px(_parse_float_loose(m.group(1)))
            if px is not None:
                out[key] = px
                break

    return out


def _lookup_locked_ta_prediction(canonical_key: str, last_date: str, pred_len: int) -> dict[str, Any]:
    """Read matching same-day TradingAgents locked prediction from DB as an authoritative fallback."""
    try:
        from .review_db import _connect

        with _connect() as conn:
            row = conn.execute(
                """
                SELECT direction, expected_return_pct, support_price, resistance_price, stop_loss_price
                FROM predictions
                WHERE symbol = ? AND base_date = ? AND source_engine LIKE '%TradingAgents%'
                AND horizon_days = ? ORDER BY id DESC
                LIMIT 1
                """,
                (canonical_key, last_date, int(pred_len)),
            ).fetchone()
        return dict(row) if row else {}
    except Exception:
        return {}


def _synthesize_bars_from_return(
    *,
    future_dates: list[str],
    last_close: float,
    expected_return_pct: float,
    decimals: int,
    support_price: float | None = None,
    resistance_price: float | None = None,
) -> list[dict[str, Any]]:
    """Build a realistic non-flat OHLC path anchored to expected_return_pct when LLM bars are missing/flat."""
    n = len(future_dates)
    if n <= 0 or last_close <= 0:
        return []
    target_close = last_close * (1.0 + expected_return_pct / 100.0)
    lo_b, hi_b = last_close * 0.6, last_close * 1.5
    target_close = min(max(target_close, lo_b), hi_b)
    step_vol = max(abs(expected_return_pct) / 100.0 * 0.28, 0.006)

    bars: list[dict[str, Any]] = []
    prev_c = float(last_close)
    for i, dt in enumerate(future_dates):
        frac = (i + 1) / n
        # Smooth ease path with a subtle mid-path wave so candles aren't a robotic straight line
        wave = 0.0
        if n >= 3 and i < n - 1:
            sign = -1.0 if expected_return_pct < 0 else 1.0
            wave = sign * (-0.15 if i == 0 else 0.08) * abs(target_close - last_close)
        c = last_close + (target_close - last_close) * frac + wave
        if i == n - 1:
            c = target_close
        c = min(max(c, lo_b), hi_b)
        o = prev_c
        pad = last_close * min(step_vol, 0.025)
        hi = max(o, c) + pad * 0.55
        lo = min(o, c) - pad * 0.55
        if resistance_price is not None and expected_return_pct <= 0:
            hi = min(hi, max(o, c, resistance_price))
        if support_price is not None and expected_return_pct >= 0:
            lo = max(lo, min(o, c, support_price))
        hi = max(hi, o, c)
        lo = min(lo, o, c)
        bars.append(
            {
                "date": dt,
                "open": round(o, decimals),
                "high": round(hi, decimals),
                "low": round(lo, decimals),
                "close": round(c, decimals),
            }
        )
        prev_c = c
    return bars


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
        f = _parse_float_loose(val)
        if f is None or f <= 0:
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
        for d in future_sessions(last_date, pred_len, verified=True)
    ]

    clipped_report = _clip_report_for_extract(report_text, max_chars=9000)
    prompt = (
        f"请阅读下面对 {name}({parsed.canonical_key}) 的投研分析报告，"
        f"截至日期 {last_date}，基准收盘价 {last_close}。\n"
        f"请严格输出一个 JSON 对象，用于前端绘图与大白话解读，字段必须包含（所有数值字段必须为纯数字，不要带%或单位）：\n"
        f'- "direction": "bullish" | "bearish" | "neutral"\n'
        f'- "next_day_bias": 用1句通俗大白话说明下一个交易日({future_dates[0]})的大概率走势与注意价位（不超过45字）\n'
        f'- "plain_summary": 字符串数组（3到4条），用没有任何专业黑话的大白话概括结论、该不该买、在哪买/止损\n'
        f'- "expected_return_pct": 未来{pred_len}日预期涨跌幅纯数字（如 1.5 或 -2.0，严格对齐报告中的标准预测复盘卡）\n'
        f'- "support_price": 第一关键支撑位纯数字（或 null）\n'
        f'- "resistance_price": 第一关键压力/阻力位纯数字（或 null）\n'
        f'- "stop_loss_price": 硬止损/失效止损位纯数字（或 null）\n'
        f'- "predicted_bars": 长度为 {pred_len} 的数组，对应日期 {future_dates}，每项含 open, high, low, close 四个纯数字，'
        f"终点收盘价必须与 expected_return_pct 一致（不能全部填成基准价 {last_close} 的水平直线）。\n\n"
        f"【研判报告原文】\n{clipped_report}"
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

    fb_card = _extract_report_card_fallback(report_text, float(last_close), decimals)
    fb_db = _lookup_locked_ta_prediction(parsed.canonical_key, last_date, pred_len)

    def _opt_price(val: Any) -> float | None:
        f = _parse_float_loose(val)
        if f is None or f <= 0 or f < last_close * 0.5 or f > last_close * 1.8:
            return None
        return round(f, decimals)

    support_price = (
        _opt_price(raw_obj.get("support_price"))
        or _opt_price(fb_card.get("support_price"))
        or _opt_price(fb_db.get("support_price"))
    )
    resistance_price = (
        _opt_price(raw_obj.get("resistance_price"))
        or _opt_price(fb_card.get("resistance_price"))
        or _opt_price(fb_db.get("resistance_price"))
    )
    stop_loss_price = (
        _opt_price(raw_obj.get("stop_loss_price"))
        or _opt_price(fb_card.get("stop_loss_price"))
        or _opt_price(fb_db.get("stop_loss_price"))
    )

    clean_bars: list[dict[str, Any]] = []
    prev_c = float(last_close)
    for i, dt in enumerate(future_dates):
        item = raw_bars[i] if i < len(raw_bars) and isinstance(raw_bars[i], dict) else {}
        bar = _sanitize_bar(item, dt, prev_c, float(last_close), decimals)
        clean_bars.append(bar)
        prev_c = float(bar["close"])

    summary_list = raw_obj.get("plain_summary")
    if not isinstance(summary_list, list):
        summary_list = []
    plain_summary = [str(x).strip() for x in summary_list if str(x).strip()][:5]

    direction = str(raw_obj.get("direction") or fb_card.get("direction") or fb_db.get("direction") or "neutral").lower()
    if direction not in ("bullish", "bearish", "neutral"):
        direction = "neutral"

    parsed_exp = _parse_float_loose(raw_obj.get("expected_return_pct"))
    fb_exp = _parse_float_loose(fb_card.get("expected_return_pct"))
    if fb_exp is None:
        fb_exp = _parse_float_loose(fb_db.get("expected_return_pct"))

    bars_end_ret = round((clean_bars[-1]["close"] / last_close - 1.0) * 100.0, 2) if clean_bars and last_close > 0 else 0.0
    closes_all = [b["close"] for b in clean_bars]
    bars_are_flat = (not closes_all) or (max(closes_all) - min(closes_all) < last_close * 0.001 and abs(bars_end_ret) < 0.05)

    if parsed_exp is not None and not (parsed_exp == 0.0 and fb_exp is not None and abs(fb_exp) >= 0.25):
        exp_ret = round(parsed_exp, 2)
    elif fb_exp is not None:
        exp_ret = round(fb_exp, 2)
    else:
        exp_ret = bars_end_ret

    # Guard against flat horizontal dummy bars when the report has a non-zero directional forecast
    if bars_are_flat and abs(exp_ret) >= 0.2:
        clean_bars = _synthesize_bars_from_return(
            future_dates=future_dates,
            last_close=float(last_close),
            expected_return_pct=exp_ret,
            decimals=decimals,
            support_price=support_price,
            resistance_price=resistance_price,
        )

    # The helper may illustrate the path, but the report owns its three endpoints.
    if pred_len == 5 and "QH135" in report_text:
        from .agent_card import parse_card
        explicit = parse_card(report_text, parsed.canonical_key, last_date, last_close)
        for h, pct in explicit.items():
            bar = clean_bars[h-1]
            price = round(last_close * (1 + pct / 100), decimals)
            bar.update(close=price, high=max(bar["high"],price), low=min(bar["low"],price))
        exp_ret = explicit[pred_len]
        direction = "bullish" if exp_ret >= .4 else "bearish" if exp_ret <= -.4 else "neutral"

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
        "support_price": support_price,
        "resistance_price": resistance_price,
        "stop_loss_price": stop_loss_price,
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
