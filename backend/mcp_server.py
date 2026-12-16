from __future__ import annotations

import contextlib
import json
import sys
from typing import Any

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "quant-hub-mcp", "version": "1.5.0"}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "batch_forecast_watchlist",
        "description": (
            "对自选股池（或指定股票列表）一次性使用 RTX 4060 Kronos GPU 运行多周期预测（默认 1 天、3 天、5 天），"
            "并自动锁定入复盘数据库（支持跳过已有同周期未结算记录或覆盖更新）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "horizons": {
                    "type": "array",
                    "items": {"type": "integer", "minimum": 1, "maximum": 20},
                    "default": [1, 2, 3, 5],
                    "description": "预测交易日周期列表，默认 [1, 2, 3, 5]",
                },
                "auto_lock": {
                    "type": "boolean",
                    "default": True,
                    "description": "是否自动锁定入复盘数据库（默认 true）",
                },
                "overwrite": {
                    "type": "boolean",
                    "default": False,
                    "description": "若同标的同周期已有待结算预测，是否覆盖更新（默认 false 跳过重复）",
                },
                "sample_count": {
                    "type": "integer",
                    "minimum": 3,
                    "maximum": 20,
                    "default": 12,
                    "description": "蒙特卡洛采样路径数（3~20，默认 12 兼顾速度与精度）",
                },
                "symbols": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选：只预测指定代码列表；留空则自动读取全部自选股",
                },
            },
        },
    },
    {
        "name": "kronos_forecast",
        "description": "使用本地 Kronos-base GPU 对单只 A 股或 ETF 进行指定天数预测，并可选自动锁定入复盘库。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "股票或 ETF 代码，如 600519 或 XSHE:159050"},
                "pred_len": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5},
                "sample_count": {"type": "integer", "minimum": 3, "maximum": 20, "default": 16},
                "auto_lock": {"type": "boolean", "default": False},
                "overwrite": {"type": "boolean", "default": False},
            },
            "required": ["symbol"],
        },
    },
    {
        "name": "condition_screen",
        "description": "基于 Polars + Zstd Parquet 的毫秒级多条件技术面+基本面(PE/PB/ROE/排雷)联合选股器。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pool_id": {
                    "type": "string",
                    "enum": ["all_local", "mixed_all", "ashare_core", "etf_core", "ashare_broad", "ashare_peer"],
                    "default": "all_local",
                },
                "preset": {
                    "type": "string",
                    "enum": [
                        "breakout_bull",
                        "steady_trend",
                        "oversold_rebound",
                        "active_etf",
                        "value_quality",
                        "gar_growth",
                    ],
                },
                "asset_type": {"type": "string", "enum": ["all", "stock", "etf"], "default": "all"},
                "ma_bull": {"type": "boolean", "default": False},
                "breakout_20d": {"type": "boolean", "default": False},
                "macd_golden": {"type": "boolean", "default": False},
                "min_vol_ratio": {"type": "number"},
                "max_ret_5d": {"type": "number"},
                "min_rsi": {"type": "number"},
                "max_rsi": {"type": "number"},
                "max_pe": {"type": "number"},
                "max_pb": {"type": "number"},
                "min_roe": {"type": "number"},
                "min_profit_yoy": {"type": "number"},
                "exclude_risk_flags": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            },
        },
    },
    {
        "name": "technical_radar",
        "description": "毫秒级盘面技术异动雷达，扫描放量突破、急涨急跌、均线+MACD共振与 RSI 超买超卖信号。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {
                    "type": "string",
                    "enum": ["watchlist", "all_local", "mixed_all", "ashare_core", "etf_core", "ashare_broad", "ashare_peer"],
                    "default": "watchlist",
                },
                "min_vol_ratio": {"type": "number", "default": 1.8},
                "push_webhook": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "get_fundamentals",
        "description": "查询本地基本面 Parquet 库中指定标的的 PE(TTM)、PB、ROE、总市值、质量评分与财务风险标签。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "股票或 ETF 代码，如 600519"},
            },
            "required": ["symbol"],
        },
    },
    {
        "name": "settle_predictions",
        "description": "按最新真实收盘价自动结算复盘库中所有已到期的预测记录，核算胜率并归档错题本。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "horizon_days": {"type": "integer", "minimum": 1, "maximum": 30},
            },
        },
    },
    {
        "name": "get_review_summary",
        "description": "获取复盘数据库总览：已结算样本数、胜率、平均方向收益、待结算记录与最近错题教训。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            },
        },
    },
    {
        "name": "get_paper_portfolio",
        "description": "获取 A 股 T+1 模拟盘账户资产净值、现金、当前持仓与风控阈值概览。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "account_id": {"type": "integer", "default": 1},
            },
        },
    },
]


def _execute_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    with contextlib.redirect_stdout(sys.stderr):
        if name == "batch_forecast_watchlist":
            from .kronos_service import kronos_service

            return kronos_service.batch_forecast_watchlist(
                horizons=arguments.get("horizons"),
                auto_lock=bool(arguments.get("auto_lock", True)),
                overwrite=bool(arguments.get("overwrite", False)),
                sample_count=int(arguments.get("sample_count", 12)),
                symbols=arguments.get("symbols"),
            )

        if name == "kronos_forecast":
            from .kronos_service import kronos_service
            from .review_db import DuplicatePredictionError, record_prediction

            sym = str(arguments.get("symbol") or "").strip()
            if not sym:
                raise ValueError("symbol is required")
            pred_len = int(arguments.get("pred_len", 5))
            sample_count = int(arguments.get("sample_count", 16))
            res = kronos_service.forecast(symbol=sym, pred_len=pred_len, sample_count=sample_count)
            if arguments.get("auto_lock"):
                direction = "neutral"
                if res["up_probability"] >= 0.55 and res["expected_return_pct"] >= 0:
                    direction = "bullish"
                elif res["up_probability"] <= 0.45 and res["expected_return_pct"] <= 0:
                    direction = "bearish"
                decimals = 3 if res["is_etf"] else 2
                sup = round(min(b["p10_close"] for b in res["predicted_bars"]), decimals)
                res_p = round(max(b["p90_close"] for b in res["predicted_bars"]), decimals)
                try:
                    saved = record_prediction(
                        {
                            "symbol": res["canonical_key"],
                            "name": res["name"],
                            "direction": direction,
                            "horizon_days": pred_len,
                            "support_price": sup,
                            "resistance_price": res_p,
                            "expected_return_pct": res["expected_return_pct"],
                            "up_probability": res["up_probability"],
                            "source_engine": "Kronos-GPU",
                            "rationale": f"MCP Kronos {pred_len}d: 胜率 {res['up_probability']*100:.1f}%, 预期 {res['expected_return_pct']:+.2f}%",
                            "overwrite": bool(arguments.get("overwrite", False)),
                        }
                    )
                    res["lock_result"] = {"status": "overwritten" if saved.get("overwritten") else "locked", "id": saved.get("id")}
                except DuplicatePredictionError as exc:
                    res["lock_result"] = {"status": "skipped_duplicate", "detail": str(exc)}
            return res

        if name == "condition_screen":
            from .condition_screener import run_condition_screen

            allowed_keys = {
                "pool_id",
                "preset",
                "asset_type",
                "ma_bull",
                "breakout_20d",
                "macd_golden",
                "min_vol_ratio",
                "min_pct_1d",
                "max_pct_1d",
                "min_ret_5d",
                "max_ret_5d",
                "min_ret_20d",
                "max_ret_20d",
                "min_rsi",
                "max_rsi",
                "max_ann_vol",
                "min_amount_yi",
                "max_pe",
                "max_pb",
                "min_roe",
                "min_profit_yoy",
                "min_mkt_cap_yi",
                "min_div_yield",
                "exclude_risk_flags",
                "exclude_watchlist",
                "sort_by",
                "sort_asc",
                "limit",
            }
            kwargs = {k: v for k, v in arguments.items() if k in allowed_keys}
            return run_condition_screen(**kwargs)

        if name == "technical_radar":
            from .monitor_service import scan_technical_radar

            return scan_technical_radar(
                scope=str(arguments.get("scope") or "watchlist"),
                min_vol_ratio=float(arguments.get("min_vol_ratio", 1.8)),
                push_webhook=bool(arguments.get("push_webhook", False)),
                record_alerts=bool(arguments.get("push_webhook", False)),
            )

        if name == "get_fundamentals":
            from .fundamentals_store import get_symbol_fundamental

            sym = str(arguments.get("symbol") or "").strip()
            if not sym:
                raise ValueError("symbol is required")
            rec = get_symbol_fundamental(sym)
            if not rec:
                return {"found": False, "symbol": sym, "message": "本地基本面库暂无记录，请先在界面点击「📊 同步基本面」。"}
            return {"found": True, **rec}

        if name == "settle_predictions":
            from .review_db import settle_due_predictions

            hd = arguments.get("horizon_days")
            return settle_due_predictions(horizon_days=int(hd) if hd is not None else None)

        if name == "get_review_summary":
            from .review_db import get_review_summary

            return get_review_summary(
                symbol=arguments.get("symbol"),
                limit=int(arguments.get("limit", 20)),
            )

        if name == "get_paper_portfolio":
            from .paper_trading import get_account_snapshot, init_paper_db, list_paper_accounts

            init_paper_db()
            acc_id = arguments.get("account_id")
            if acc_id is None:
                accs = list_paper_accounts()
                acc_id = accs[0]["id"] if accs else 1
            return get_account_snapshot(int(acc_id))

        raise KeyError(f"Unknown tool: {name}")


def handle_jsonrpc_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    """Process one MCP JSON-RPC 2.0 request/notification and return response dict (or None for notifications)."""
    msg_id = msg.get("id")
    method = str(msg.get("method") or "")
    params = msg.get("params") or {}

    if method == "notifications/initialized" or msg_id is None:
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOL_DEFINITIONS}}

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32602, "message": "Invalid tool arguments: expected object"},
            }
        try:
            result = _execute_tool(tool_name, arguments)
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
                    "isError": False,
                },
            }
        except KeyError as exc:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32601, "message": str(exc)},
            }
        except ValueError as exc:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": f"参数错误: {exc}"}],
                    "isError": True,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": f"工具执行失败: {exc}"}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def _serve_stdio() -> None:
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer

    while True:
        line = stdin.readline()
        if not line:
            break
        raw_text = line.decode("utf-8", errors="replace").strip()
        if not raw_text:
            continue

        use_content_length = False
        if raw_text.lower().startswith("content-length:"):
            use_content_length = True
            try:
                length = int(raw_text.split(":", 1)[1].strip())
            except ValueError:
                continue
            while True:
                hdr = stdin.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = stdin.read(length)
            if not body:
                break
            payload_str = body.decode("utf-8", errors="replace")
        else:
            payload_str = raw_text

        try:
            msg = json.loads(payload_str)
        except json.JSONDecodeError as exc:
            err_resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            out_bytes = (json.dumps(err_resp, ensure_ascii=False) + "\n").encode("utf-8")
            stdout.write(out_bytes)
            stdout.flush()
            continue

        resp = handle_jsonrpc_message(msg)
        if resp is None:
            continue

        encoded = json.dumps(resp, ensure_ascii=False).encode("utf-8")
        if use_content_length:
            stdout.write(f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii") + encoded)
        else:
            stdout.write(encoded + b"\n")
        stdout.flush()


if __name__ == "__main__":
    _serve_stdio()
