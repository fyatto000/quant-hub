from __future__ import annotations

import asyncio
import json
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .agent_service import chat_with_report, extract_ta_forecast, stream_trading_agent
from . import board_service, intraday
from .backtest_engine import run_multi_factor_screener
from .config import DB_PATH, FRONTEND_DIR, KRONOS_MODEL_ID
from .factor_engine import init_factor_db, list_factors, list_rd_runs, toggle_factor_status
from .kronos_service import kronos_service
from .market_data import (
    enrich_index_bars_with_turnover,
    fetch_daily_ohlcv,
    fetch_global_markets,
    get_benchmark_index_info,
    get_last_data_source,
)
from .meta_alpha import (
    add_meta_event,
    auto_fetch_meta_events,
    delete_meta_event,
    evolve_meta_weights,
    export_a800_dataset,
    get_meta_overview,
    init_meta_db,
    run_meta_predict,
    run_meta_predict_watchlist,
)
from .monitor_service import (
    RULE_TYPE_META,
    add_rule,
    delete_rule,
    get_webhook_config,
    init_monitor_db,
    list_alerts,
    list_rules,
    save_webhook_config,
    scan_monitor_rules,
    scan_technical_radar,
    test_webhook,
    toggle_rule,
)
from .paper_trading import (
    create_paper_account,
    get_account_snapshot,
    init_paper_db,
    list_paper_accounts,
    mark_to_market,
    place_paper_order,
    reset_paper_account,
    run_auto_quant_rebalance,
    update_account_risk,
)
from .condition_screener import CONDITION_PRESETS, run_condition_screen
from .data_providers import provider_registry
from .fundamentals_store import (
    get_fundamentals_stats,
    get_symbol_fundamental,
    sync_pool_fundamentals,
)
from .quant_universe import (
    POOLS,
    build_parquet_store_from_csv,
    get_pools_summary,
    get_storage_stats,
    sync_pool_data,
)
from .rd_agent_service import stream_daily_evolve, stream_rd_evolution
from .review_db import (
    DuplicatePredictionError,
    add_watchlist_item,
    get_review_summary,
    init_db,
    list_watchlist,
    list_board_watchlist,
    record_prediction,
    remove_watchlist_item,
    settle_due_predictions,
)
from .sentiment_service import LimitsUnavailable, fetch_and_save_daily_sentiment, get_latest_sentiment, init_sentiment_db
from .system_ops import (
    BACKUP_DIR,
    create_db_backup,
    delete_db_backup,
    get_llm_config_masked,
    get_scheduler_config,
    list_db_backups,
    prune_storage,
    resolve_backup_path,
    run_after_close_pipeline,
    save_llm_config,
    save_scheduler_config,
    scheduler_loop,
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    init_factor_db()
    init_paper_db()
    init_monitor_db()
    init_sentiment_db()
    init_meta_db()
    intraday.init()
    from . import exchange_calendar
    exchange_calendar.restore()
    async def reclaim_predictor():
        from .research_session import present, release_predictor_if_needed
        while True:
            await asyncio.sleep(10 if kronos_service.is_loaded else 30)
            if kronos_service.is_loaded:
                await asyncio.to_thread(release_predictor_if_needed, kronos_service, connected=present())

    reclaim_task = asyncio.create_task(reclaim_predictor())
    calendar_task = asyncio.create_task(exchange_calendar.loop())
    assistant = asyncio.create_task(intraday.loop())
    sched_task = asyncio.create_task(scheduler_loop())
    try:
        yield
    finally:
        sched_task.cancel()
        assistant.cancel()
        calendar_task.cancel()
        reclaim_task.cancel()
        await asyncio.gather(assistant, sched_task, calendar_task, reclaim_task, return_exceptions=True)
        await asyncio.to_thread(kronos_service.release_idle)


app = FastAPI(title="Quant-Hub API", version="0.2.0", lifespan=lifespan)
# "testserver" is the TestClient default. It is a bare label that no public site can own.
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "testserver"}


def _is_local_request(request: Request) -> bool:
    """The page is same-origin, so no other website has a reason to reach this server."""
    if request.url.hostname not in _LOCAL_HOSTS:
        return False  # DNS rebinding keeps the attacker's Host header.
    path = request.url.path
    if path == "/" or path.startswith("/static/"):
        return True
    origin = request.headers.get("origin")
    if origin and origin != str(request.base_url).rstrip("/"):
        return False
    # Absent for scripts and MCP clients. "none" is an address typed by the user.
    return request.headers.get("sec-fetch-site", "none") in ("same-origin", "none")


@app.middleware("http")
async def local_only(request: Request, call_next):
    if not _is_local_request(request):
        return JSONResponse(status_code=403, content={"detail": "仅允许本机工作台访问"})
    return await call_next(request)


@app.middleware("http")
async def disable_static_cache(request: Request, call_next):
    response = await call_next(request)
    p = request.url.path
    if p == "/" or (p.startswith("/static/") and not p.startswith("/static/vendor/")):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
    return response


class ForecastRequest(BaseModel):
    symbol: str = Field(..., min_length=4, max_length=24)
    pred_len: int = Field(5, ge=1, le=20)
    lookback: int = Field(120, ge=30, le=400)
    sample_count: int = Field(16, ge=3, le=20)
    temperature: float = Field(1.0, ge=0.1, le=2.0)
    top_p: float = Field(0.9, ge=0.1, le=1.0)
    deterministic: bool = True


class RecordPredictionRequest(BaseModel):
    symbol: str = Field(..., min_length=4, max_length=24)
    direction: Literal["bullish", "bearish", "neutral"]
    horizon_days: int = Field(5, ge=1, le=30)
    rationale: str = Field(..., min_length=4, max_length=2000)
    name: str | None = None
    base_date: str | None = None
    base_close: float | None = None
    target_date: str | None = None
    expected_return_pct: float | None = None
    up_probability: float | None = Field(default=None, ge=0.0, le=1.0)
    support_price: float | None = None
    resistance_price: float | None = None
    stop_loss_price: float | None = None
    confidence: Literal["low", "medium", "high"] = "medium"
    source_engine: str = "TradingAgents+Kronos"
    global_context: dict | list | None = None
    overwrite: bool = False


class AgentForecastBase(BaseModel):
    base_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    base_close: float = Field(gt=0, allow_inf_nan=False)


class AgentReportRequest(AgentForecastBase):
    symbol: str = Field(min_length=4, max_length=24)
    name: str = Field("", max_length=120)
    report_text: str = Field(min_length=10, max_length=100000)
    overwrite: bool = False


class AgentStreamRequest(BaseModel):
    forecast: AgentForecastBase | None = None
    symbol: str | None = None
    prompt: str = Field(..., min_length=1, max_length=4000)
    mode: Literal["quick", "deep"] = "quick"
    model: str | None = Field(default=None, pattern=r"^[a-z0-9-]+/[a-zA-Z0-9._:-]+$", max_length=120)


def _read_llm_status() -> tuple[str | None, list[str]]:
    tauric_dir = Path.home() / ".tauric" / "tradingagents"
    default_llm: str | None = None
    cfg: dict = {}
    creds: dict = {}
    try:
        cfg_file = tauric_dir / "config.json"
        if cfg_file.exists():
            parsed = json.loads(cfg_file.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                cfg = parsed
                raw_model = parsed.get("model")
                if isinstance(raw_model, str) and raw_model.strip():
                    default_llm = raw_model.strip()
    except Exception:
        pass
    try:
        cred_file = tauric_dir / "credentials.json"
        if cred_file.exists():
            parsed = json.loads(cred_file.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                creds = parsed
    except Exception:
        pass

    providers: list[str] = []
    for name in ("deepseek", "openai", "anthropic", "google", "openrouter", "tauric"):
        val = creds.get(name)
        if isinstance(val, str) and val.strip():
            providers.append(name)
    compat_cfg = cfg.get("providers", {}).get("openai-compatible", {})
    if isinstance(creds.get("model"), str) and creds["model"].strip() and isinstance(compat_cfg, dict) and compat_cfg.get("baseURL"):
        providers.append("openai-compatible")
    return default_llm, providers


if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


_FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
    '<rect width="32" height="32" rx="8" fill="#10131a"/>'
    '<circle cx="16" cy="16" r="5" fill="#f2d594"/>'
    '<ellipse cx="16" cy="16" rx="12" ry="5" fill="none" stroke="#d8b36a" stroke-width="1.6" transform="rotate(-24 16 16)"/>'
    '<ellipse cx="16" cy="16" rx="12" ry="5" fill="none" stroke="#94a3b8" stroke-opacity="0.55" stroke-width="1.2" transform="rotate(28 16 16)"/>'
    "</svg>"
)
_BATCH_FORECAST_BUSY = False


@app.get("/")
def serve_index():
    index_file = FRONTEND_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="Frontend not found")
    return FileResponse(index_file)


@app.get("/favicon.ico", include_in_schema=False)
def serve_favicon():
    return Response(content=_FAVICON_SVG, media_type="image/svg+xml")


@app.get("/health")
def health():
    device, gpu_name = kronos_service.device_info()
    default_llm, configured_llm_providers = _read_llm_status()
    return {
        "status": "ok",
        "cuda_available": device.startswith("cuda"),
        "gpu_name": gpu_name,
        "kronos_model": KRONOS_MODEL_ID,
        "kronos_loaded": kronos_service.is_loaded,
        "default_llm": default_llm,
        "configured_llm_providers": configured_llm_providers,
        "db_path": str(DB_PATH),
    }


@app.get("/api/market/history")
def market_history(
    symbol: str = Query(...),
    days: int = Query(180, ge=10, le=500),
    force: bool = Query(False),
):
    raw_sym = symbol.strip()
    if raw_sym.upper().startswith("TDX:") or re.fullmatch(r"88[01]\d{3}", raw_sym):
        try:
            return board_service.board_daily_history(raw_sym, days=days, force=force)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        parsed, name, df = fetch_daily_ohlcv(symbol, lookback_days=days, force_refresh=force)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    decimals = 3 if parsed.is_etf else 2
    bars = [
        {
            "date": r["date"].strftime("%Y-%m-%d"),
            "open": round(float(r["open"]), decimals),
            "high": round(float(r["high"]), decimals),
            "low": round(float(r["low"]), decimals),
            "close": round(float(r["close"]), decimals),
            "volume": round(float(r["volume"]), 0),
            "amount": round(float(r["amount"]), 0) if "amount" in r else 0.0,
        }
        for _, r in df.iterrows()
    ]
    if parsed.is_index and bars:
        try:
            bars = enrich_index_bars_with_turnover(parsed.canonical_key, bars, df=df, force_refresh=force)
        except Exception:
            pass
    last_close = bars[-1]["close"] if bars else None
    prev_close = bars[-2]["close"] if len(bars) >= 2 else last_close
    change_amt = round(last_close - prev_close, decimals) if (last_close is not None and prev_close) else 0.0
    change_pct = round((change_amt / prev_close) * 100.0, 2) if prev_close else 0.0
    display_index = get_benchmark_index_info(parsed, float(last_close)) if last_close else None
    return {
        "symbol": parsed.code,
        "canonical_key": parsed.canonical_key,
        "name": name,
        "is_etf": parsed.is_etf,
        "is_index": parsed.is_index,
        "prev_close": prev_close,
        "change_amt": change_amt,
        "change_pct": change_pct,
        "display_index": display_index,
        "data_source": get_last_data_source(parsed.canonical_key) or "国内/Yahoo",
        "fallback_bar": bool(df.attrs.get("fallback_bar")),
        "bars": bars,
    }


@app.get("/api/market/global")
def global_markets():
    return {"markets": fetch_global_markets()}


@app.get("/api/market/search")
def market_search(
    q: str = Query(..., min_length=1, max_length=40),
    limit: int = Query(10, ge=1, le=20),
    ai: bool = Query(False),
):
    return {"matches": board_service.combined_search(q, limit, ai)}


@app.get("/api/market/boards")
def board_directory():
    try:
        return board_service.listing()
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/api/market/boards/{code}")
def board_detail(code: str, refresh: bool = False, trend_only: bool = False):
    try:
        if trend_only:
            return board_service.index_trend(code, refresh)
        return board_service.detail(code, refresh)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


class WatchlistAddRequest(BaseModel):
    symbol: str = Field(..., min_length=4, max_length=24)
    name: str | None = Field(default=None, max_length=60)


@app.get("/api/watchlist")
def watchlist_list():
    return {"items": list_watchlist(), "boards": list_board_watchlist()}


@app.post("/api/watchlist")
def watchlist_add(req: WatchlistAddRequest):
    try:
        item = add_watchlist_item(req.symbol, req.name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"item": item, **watchlist_list()}


@app.delete("/api/watchlist/{symbol:path}")
def watchlist_delete(symbol: str):
    try:
        res = remove_watchlist_item(symbol)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {**res, **watchlist_list()}


@app.post("/api/agent/stream")
async def agent_stream(req: AgentStreamRequest):
    prefix = (
        "请直接用你自己的工具完成查询与分析（不要派发子Agent），最后用简洁中文给出结论与引用："
        if req.mode == "quick"
        else ""
    )
    sym_hint = f"[当前聚焦标的: {req.symbol}] " if req.symbol else ""
    full_prompt = f"{prefix}{sym_hint}{req.prompt.strip()}"
    if req.forecast:
        from .agent_card import instruction
        from .market_data import parse_symbol
        try:
            key = parse_symbol(req.symbol or "").canonical_key
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        full_prompt += instruction(key, req.forecast.base_date, req.forecast.base_close)
    time_limit = "5m" if req.mode == "quick" else "8m"
    return StreamingResponse(
        stream_trading_agent(full_prompt, time_limit=time_limit, model=req.model),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/agent/lock")
def lock_agent_report(req: AgentReportRequest, request: Request):
    from .review_db import record_agent_report
    _workbench_only(request)
    try:
        return record_agent_report(**req.model_dump())
    except DuplicatePredictionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class AgentExtractRequest(BaseModel):
    symbol: str = Field(..., min_length=4, max_length=24)
    name: str = ""
    last_date: str
    last_close: float = Field(..., gt=0)
    report_text: str = Field(..., min_length=10, max_length=20000)
    pred_len: int = Field(5, ge=1, le=10)
    llm_model: Literal["deepseek-flash", "deepseek-v4-pro"] = "deepseek-flash"


class AgentChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(..., max_length=4000)


class AgentChatRequest(BaseModel):
    symbol: str = ""
    name: str = ""
    last_date: str = ""
    last_close: float | None = None
    report_text: str = Field("", max_length=20000)
    kronos_summary: str = Field("", max_length=2000)
    history: list[AgentChatMessage] = Field(default_factory=list)
    question: str = Field(..., min_length=1, max_length=2000)
    llm_model: Literal["deepseek-flash", "deepseek-v4-pro"] = "deepseek-flash"


@app.post("/api/agent/extract")
async def agent_extract(req: AgentExtractRequest):
    try:
        return await extract_ta_forecast(
            symbol=req.symbol,
            name=req.name or req.symbol,
            last_date=req.last_date,
            last_close=req.last_close,
            report_text=req.report_text,
            pred_len=req.pred_len,
            llm_model=req.llm_model,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"提取研判路径失败: {exc}") from exc


@app.post("/api/agent/chat")
async def agent_chat(req: AgentChatRequest):
    try:
        return await chat_with_report(
            symbol=req.symbol,
            name=req.name or req.symbol,
            last_date=req.last_date,
            last_close=req.last_close,
            report_text=req.report_text,
            kronos_summary=req.kronos_summary,
            history=[m.model_dump() for m in req.history],
            question=req.question,
            llm_model=req.llm_model,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"研判对话失败: {exc}") from exc


@app.post("/api/kronos/forecast")
def kronos_forecast(req: ForecastRequest):
    try:
        symbol = req.symbol.strip()
        if re.fullmatch(r"88[01]\d{3}", symbol):
            symbol = "TDX:" + symbol
        return kronos_service.forecast(
            symbol=symbol,
            pred_len=req.pred_len,
            lookback=req.lookback,
            sample_count=req.sample_count,
            temperature=req.temperature,
            top_p=req.top_p,
            deterministic=req.deterministic,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Kronos inference error: {exc}") from exc


class BoardLockRequest(BaseModel):
    ticket: str = Field(..., min_length=32, max_length=32)


@app.post("/api/boards/predictions")
def lock_board_prediction(req: BoardLockRequest):
    from . import board_review
    try:
        return board_review.lock(req.ticket)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/boards/predictions")
def board_predictions():
    from . import board_review
    return board_review.report()


class BatchWatchlistForecastRequest(BaseModel):
    horizons: list[int] = Field(default_factory=lambda: [1, 2, 3, 5])
    auto_lock: bool = True
    overwrite: bool = False
    sample_count: int = Field(12, ge=3, le=20)
    symbols: list[str] | None = None


@app.post("/api/kronos/batch-watchlist")
async def kronos_batch_watchlist(req: BatchWatchlistForecastRequest | None = None):
    global _BATCH_FORECAST_BUSY
    if _BATCH_FORECAST_BUSY:
        raise HTTPException(status_code=409, detail="正在执行全部自选批量 GPU 预测，请等待当前任务完成后再试。")
    payload = req or BatchWatchlistForecastRequest()
    _BATCH_FORECAST_BUSY = True
    try:
        return await asyncio.to_thread(
            kronos_service.batch_forecast_watchlist,
            horizons=payload.horizons,
            auto_lock=payload.auto_lock,
            overwrite=payload.overwrite,
            sample_count=payload.sample_count,
            symbols=payload.symbols,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"自选批量预测失败: {exc}") from exc
    finally:
        _BATCH_FORECAST_BUSY = False


@app.post("/api/predictions")
def create_prediction(req: RecordPredictionRequest):
    try:
        return record_prediction(req.model_dump())
    except DuplicatePredictionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


class SettlePredictionsRequest(BaseModel):
    horizon_days: int | None = Field(default=None, ge=1, le=30)


@app.post("/api/predictions/settle")
def settle_predictions(req: SettlePredictionsRequest | None = None):
    return settle_due_predictions(horizon_days=req.horizon_days if req else None)


@app.get("/api/predictions/review")
def review_predictions(
    symbol: str | None = Query(default=None),
    limit: int = Query(100, ge=1, le=500),
    status: Literal["all", "settled", "pending"] = Query(default="all"),
    engine: Literal["all", "kronos", "trading_agents", "p16", "manual"] = Query(default="all"),
):
    try:
        return get_review_summary(
            symbol=symbol,
            limit=limit,
            status=None if status == "all" else status,
            engine=None if engine == "all" else engine,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class QuantSyncRequest(BaseModel):
    pool_id: str = "ashare_core"
    lookback_days: int = Field(480, ge=150, le=800)
    force_refresh: bool = False


class QuantScreenRequest(BaseModel):
    pool_id: str = "ashare_core"
    model_type: Literal["icir", "lgbm", "prism_moe"] = "icir"
    rebalance_days: int = Field(5, ge=3, le=20)
    top_k: int = Field(8, ge=3, le=15)
    force_refresh: bool = False
    industry_neutralize: bool = True
    use_factor_momentum: bool = True
    rebalance_mode: Literal["balanced", "active_rotation", "adaptive"] = "balanced"


class RdEvolutionRequest(BaseModel):
    pool_id: str = "etf_core"
    rounds: int = Field(2, ge=1, le=5)
    llm_model: Literal["deepseek-flash", "deepseek-v4-pro"] = "deepseek-flash"
    rebalance_days: int = Field(5, ge=3, le=20)
    focus_note: str = Field("", max_length=500)


class ProviderToggleRequest(BaseModel):
    enabled: bool


class ProviderPriorityRequest(BaseModel):
    priority: int = Field(..., ge=1, le=100)


class FundamentalSyncRequest(BaseModel):
    pool_id: str = "all_local"
    symbols: list[str] | None = None
    force_refresh: bool = False


class ParquetRebuildRequest(BaseModel):
    sync_pool_id: str | None = None
    force_refresh: bool = False


class ConditionScreenRequest(BaseModel):
    pool_id: str = "all_local"
    preset: str | None = None
    asset_type: Literal["all", "stock", "etf"] = "all"
    ma_bull: bool = False
    breakout_20d: bool = False
    macd_golden: bool = False
    min_vol_ratio: float | None = None
    min_pct_1d: float | None = None
    max_pct_1d: float | None = None
    min_ret_5d: float | None = None
    max_ret_5d: float | None = None
    min_ret_20d: float | None = None
    max_ret_20d: float | None = None
    min_rsi: float | None = None
    max_rsi: float | None = None
    max_ann_vol: float | None = None
    min_amount_yi: float | None = None
    max_pe: float | None = None
    max_pb: float | None = None
    min_roe: float | None = None
    min_profit_yoy: float | None = None
    min_mkt_cap_yi: float | None = None
    min_div_yield: float | None = None
    exclude_risk_flags: bool = False
    exclude_watchlist: bool = False
    sort_by: str = "signal_score"
    sort_asc: bool = False
    limit: int = Field(30, ge=1, le=200)


@app.get("/api/data/providers")
def list_data_providers():
    return provider_registry.list_providers()


@app.post("/api/data/providers/ohlcv/mode/{mode}")
def set_ohlcv_mode(mode: Literal["domestic", "overseas", "mixed"], request: Request):
    from .market_data import clear_source_caches
    _workbench_only(request)
    provider_registry.set_ohlcv_mode(mode)
    clear_source_caches()
    return provider_registry.list_providers()


@app.post("/api/data/providers/{kind}/{provider_id}/toggle")
def toggle_data_provider(kind: str, provider_id: str, req: ProviderToggleRequest):
    try:
        updated = provider_registry.set_provider_enabled(kind, provider_id, req.enabled)
        if kind == "ohlcv":
            from .market_data import clear_source_caches
            clear_source_caches()
        return {"provider": updated, "providers": provider_registry.list_providers()}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/data/providers/{kind}/{provider_id}/priority")
def update_data_provider_priority(kind: str, provider_id: str, req: ProviderPriorityRequest):
    try:
        updated = provider_registry.set_provider_priority(kind, provider_id, req.priority)
        return {"provider": updated, "providers": provider_registry.list_providers()}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/quant/pools")
def quant_pools():
    return {"pools": get_pools_summary()}


@app.get("/api/quant/storage-stats")
def quant_storage_stats():
    return get_storage_stats()


@app.get("/api/quant/fundamentals/stats")
def quant_fundamentals_stats():
    return get_fundamentals_stats()


@app.post("/api/quant/fundamentals/sync")
def quant_fundamentals_sync(req: FundamentalSyncRequest | None = None):
    payload = req or FundamentalSyncRequest()
    try:
        return sync_pool_fundamentals(
            pool_id=payload.pool_id,
            symbols=payload.symbols,
            force_refresh=payload.force_refresh,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"同步基本面失败: {exc}") from exc


@app.get("/api/quant/fundamentals/{symbol:path}")
def quant_symbol_fundamental(symbol: str):
    try:
        rec = get_symbol_fundamental(symbol)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not rec:
        raise HTTPException(status_code=404, detail=f"未找到 {symbol} 的本地基本面缓存，请先同步基本面。")
    return rec


@app.post("/api/quant/parquet/rebuild")
def quant_parquet_rebuild(req: ParquetRebuildRequest | None = None):
    payload = req or ParquetRebuildRequest()
    sync_res = None
    if payload.sync_pool_id:
        try:
            sync_res = sync_pool_data(pool_id=payload.sync_pool_id, force_refresh=payload.force_refresh)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    rebuild = build_parquet_store_from_csv(force=True)
    return {"sync": sync_res, "rebuild": rebuild, "storage_stats": get_storage_stats()}


@app.post("/api/quant/condition-screen")
def quant_condition_screen(req: ConditionScreenRequest):
    try:
        return run_condition_screen(
            pool_id=req.pool_id,
            preset=req.preset,
            asset_type=req.asset_type,
            ma_bull=req.ma_bull,
            breakout_20d=req.breakout_20d,
            macd_golden=req.macd_golden,
            min_vol_ratio=req.min_vol_ratio,
            min_pct_1d=req.min_pct_1d,
            max_pct_1d=req.max_pct_1d,
            min_ret_5d=req.min_ret_5d,
            max_ret_5d=req.max_ret_5d,
            min_ret_20d=req.min_ret_20d,
            max_ret_20d=req.max_ret_20d,
            min_rsi=req.min_rsi,
            max_rsi=req.max_rsi,
            max_ann_vol=req.max_ann_vol,
            min_amount_yi=req.min_amount_yi,
            max_pe=req.max_pe,
            max_pb=req.max_pb,
            min_roe=req.min_roe,
            min_profit_yoy=req.min_profit_yoy,
            min_mkt_cap_yi=req.min_mkt_cap_yi,
            min_div_yield=req.min_div_yield,
            exclude_risk_flags=req.exclude_risk_flags,
            exclude_watchlist=req.exclude_watchlist,
            sort_by=req.sort_by,
            sort_asc=req.sort_asc,
            limit=req.limit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"多条件极速筛选失败: {exc}") from exc


@app.post("/api/quant/sync")
def quant_sync(req: QuantSyncRequest):
    try:
        return sync_pool_data(
            pool_id=req.pool_id,
            lookback_days=req.lookback_days,
            force_refresh=req.force_refresh,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"同步行情池失败: {exc}") from exc


@app.get("/api/quant/factors")
def quant_factors():
    return {"factors": list_factors(), "runs": list_rd_runs(limit=10)}


@app.post("/api/quant/factors/{factor_id}/toggle")
def quant_toggle_factor(factor_id: int):
    try:
        return toggle_factor_status(factor_id)
    except ValueError as exc:
        raise HTTPException(status_code=404 if "not found" in str(exc) else 409, detail=str(exc)) from exc


def _quality_report(online: bool):
    from .market_quality import inspect
    try:
        return inspect(online)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/quant/market-quality")
def local_market_quality():
    return _quality_report(False)


@app.post("/api/quant/market-quality")
def cross_check_market_quality():
    return _quality_report(True)


@app.get("/api/quant/shadow")
def shadow_summary():
    from .shadow_lab import overview
    return overview()


@app.post("/api/quant/shadow")
def shadow_record():
    from .shadow_lab import overview, run_shadow
    try:
        result = run_shadow()
        return {**overview(), **result}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class EnsembleRequest(BaseModel):
    pool: Literal["ashare_core", "ashare_peer"] = "ashare_peer"
    horizon: Literal[5, 10] = 5


@app.post("/api/quant/ensemble")
def research_ensemble(req: EnsembleRequest):
    from .ensemble_lab import run_experiment
    try:
        return run_experiment(req.pool, req.horizon)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class ComparisonRequest(BaseModel):
    pool: Literal["ashare_core", "ashare_peer"] = "ashare_peer"
    horizon: Literal[5, 10] = 5
    track: bool = False


@app.post("/api/quant/comparison")
def compare_strategies(req: ComparisonRequest):
    from .strategy_lab import run_comparison

    try:
        return run_comparison(req.pool, req.horizon, req.track)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/quant/comparison/history")
def strategy_comparison_history(pool: Literal["ashare_core", "ashare_peer"] = "ashare_peer", horizon: int = 5):
    from .strategy_lab import get_history

    if horizon not in (5, 10):
        raise HTTPException(status_code=400, detail="周期需为 5 或 10 个交易日")
    return get_history(pool, horizon)


@app.post("/api/quant/screen")
def quant_screen(req: QuantScreenRequest):
    try:
        return run_multi_factor_screener(
            pool_id=req.pool_id,
            model_type=req.model_type,
            rebalance_days=req.rebalance_days,
            top_k=req.top_k,
            force_refresh=req.force_refresh,
            industry_neutralize=req.industry_neutralize,
            use_factor_momentum=req.use_factor_momentum,
            rebalance_mode=req.rebalance_mode,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"量化选股回测异常: {exc}") from exc


@app.post("/api/quant/rd/stream")
async def quant_rd_stream(req: RdEvolutionRequest):
    return StreamingResponse(
        stream_rd_evolution(
            pool_id=req.pool_id,
            rounds=req.rounds,
            llm_model=req.llm_model,
            rebalance_days=req.rebalance_days,
            focus_note=req.focus_note,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


class DailyEvolveRequest(BaseModel):
    use_ai: bool = False
    pool_id: str = "ashare_core"
    llm_model: Literal["deepseek-flash", "deepseek-v4-pro"] = "deepseek-flash"
    rebalance_days: int = Field(5, ge=3, le=20)


@app.post("/api/quant/daily/stream")
async def quant_daily_stream(req: DailyEvolveRequest):
    return StreamingResponse(
        stream_daily_evolve(
            use_ai=req.use_ai,
            pool_id=req.pool_id,
            llm_model=req.llm_model,
            rebalance_days=req.rebalance_days,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ---------- Phase 5: A-Share T+1 Paper Trading & Monitor Center ----------


class PaperAccountCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=60)
    initial_cash: float = Field(1_000_000.0, ge=10_000.0, le=100_000_000.0)


class PaperOrderRequest(BaseModel):
    symbol: str = Field(..., min_length=4, max_length=24)
    side: Literal["buy", "sell"]
    qty: int = Field(..., ge=1, le=10_000_000)
    price: float | None = Field(default=None, gt=0)
    stop_loss_price: float | None = Field(default=None, gt=0)
    take_profit_price: float | None = Field(default=None, gt=0)
    source: str = Field(default="manual", max_length=32)
    rationale: str = Field(default="", max_length=400)


class PaperMtmRequest(BaseModel):
    price_overrides: dict[str, float] | None = None
    auto_stop_loss: bool = False


class PaperRiskUpdateRequest(BaseModel):
    max_industry_pct: float | None = Field(None, ge=5.0, le=100.0)
    drawdown_pause_pct: float | None = Field(None, ge=2.0, le=50.0)
    max_roundtrip_bps: float | None = Field(None, ge=10.0, le=200.0)
    target_vol_pct: float | None = Field(None, ge=5.0, le=60.0)
    max_single_pct: float = Field(30.0, ge=5.0, le=100.0)
    max_total_pct: float = Field(85.0, ge=10.0, le=100.0)
    default_stop_loss_pct: float = Field(8.0, ge=1.0, le=30.0)


class PaperAutoTradeRequest(BaseModel):
    trim_excess: bool = False
    forecast_exit_mode: Literal["adaptive", "off", "alert", "half", "full"] = "adaptive"
    pool_id: Literal["etf_core", "ashare_core", "mixed_all", "ashare_broad", "ashare_peer", "all_local"] = "mixed_all"
    top_n: int = Field(4, ge=1, le=8)
    dry_run: bool = True
    allow_odd_lots: bool = True
    rebalance_mode: Literal["balanced", "active_rotation", "adaptive"] = "balanced"
    model_type: Literal["prism_moe", "icir", "lgbm"] = "prism_moe"
    industry_neutralize: bool = True


@app.get("/api/paper/accounts")
def paper_list_accounts():
    accounts = list_paper_accounts()
    active = get_account_snapshot(accounts[0]["id"]) if accounts else None
    return {"accounts": accounts, "active_snapshot": active}


@app.post("/api/paper/accounts")
def paper_create_account(req: PaperAccountCreateRequest):
    acc = create_paper_account(req.name, req.initial_cash)
    return {"account": acc, "snapshot": get_account_snapshot(acc["id"])}


@app.get("/api/paper/accounts/{account_id}")
def paper_get_account(account_id: int):
    try:
        return get_account_snapshot(account_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/paper/accounts/{account_id}/order")
def paper_submit_order(account_id: int, req: PaperOrderRequest):
    if req.source.strip().lower() == "auto_quant":
        raise HTTPException(status_code=400, detail="自动调仓请使用 auto-trade 接口执行组合校验")
    try:
        return place_paper_order(
            account_id=account_id,
            symbol=req.symbol,
            side=req.side,
            qty=req.qty,
            price=req.price,
            stop_loss_price=req.stop_loss_price,
            take_profit_price=req.take_profit_price,
            source=req.source,
            rationale=req.rationale,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"模拟盘下单失败: {exc}") from exc


@app.post("/api/paper/accounts/{account_id}/mtm")
def paper_mtm(account_id: int, req: PaperMtmRequest | None = None):
    payload = req or PaperMtmRequest()
    try:
        return mark_to_market(
            account_id=account_id,
            price_overrides=payload.price_overrides,
            auto_stop_loss=payload.auto_stop_loss,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/paper/accounts/{account_id}/risk")
def paper_update_risk(account_id: int, req: PaperRiskUpdateRequest):
    try:
        acc = update_account_risk(account_id, req.model_dump(exclude_unset=True))
        return {"account": acc, "snapshot": get_account_snapshot(account_id)}
    except ValueError as exc:
        raise HTTPException(status_code=404 if "不存在" in str(exc) else 400, detail=str(exc)) from exc


@app.post("/api/paper/accounts/{account_id}/reset")
def paper_reset(account_id: int):
    try:
        return reset_paper_account(account_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/paper/accounts/{account_id}/auto-trade")
def paper_auto_trade(account_id: int, req: PaperAutoTradeRequest | None = None):
    payload = req or PaperAutoTradeRequest()
    try:
        return run_auto_quant_rebalance(
            account_id=account_id,
            pool_id=payload.pool_id,
            top_n=payload.top_n,
            dry_run=payload.dry_run,
            allow_odd_lots=payload.allow_odd_lots,
            rebalance_mode=payload.rebalance_mode,
            model_type=payload.model_type,
            industry_neutralize=payload.industry_neutralize,
            forecast_exit_mode=payload.forecast_exit_mode,
            trim_excess=payload.trim_excess,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"量化自动调仓失败: {exc}") from exc


class MonitorRuleCreateRequest(BaseModel):
    symbol: str = Field(..., min_length=4, max_length=24)
    rule_type: Literal[
        "price_above",
        "price_below",
        "pct_up",
        "pct_down",
        "vol_surge",
        "ma_golden_cross",
        "breakout_20d",
        "macd_golden",
        "rsi_overbought",
        "rsi_oversold",
    ]
    threshold: float = 0.0
    name: str | None = None
    note: str = Field(default="", max_length=200)


class MonitorScanRequest(BaseModel):
    price_overrides: dict[str, dict[str, Any]] | None = None


class RadarScanRequest(BaseModel):
    scope: str = "watchlist"
    min_vol_ratio: float = Field(1.8, ge=1.0, le=10.0)
    rsi_high: float = Field(78.0, ge=50.0, le=99.0)
    rsi_low: float = Field(32.0, ge=1.0, le=50.0)
    pct_surge: float = Field(5.0, ge=1.0, le=30.0)
    pct_drop: float = Field(-4.5, ge=-30.0, le=-1.0)
    push_webhook: bool = False
    record_alerts: bool = False


class WebhookConfigRequest(BaseModel):
    feishu_url: str = ""
    wecom_url: str = ""
    dingtalk_url: str = ""
    custom_url: str = ""
    enabled: bool = False


@app.get("/api/monitor/overview")
def monitor_overview():
    return {
        "rules": list_rules(),
        "alerts": list_alerts(limit=30),
        "webhooks": get_webhook_config(),
        "rule_types": RULE_TYPE_META,
    }


@app.post("/api/monitor/rules")
def monitor_add_rule(req: MonitorRuleCreateRequest):
    try:
        rule = add_rule(
            symbol=req.symbol,
            rule_type=req.rule_type,
            threshold=req.threshold,
            name=req.name,
            note=req.note,
        )
        return {"rule": rule, "rules": list_rules()}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/monitor/rules/{rule_id}/toggle")
def monitor_toggle_rule(rule_id: int):
    try:
        rule = toggle_rule(rule_id)
        return {"rule": rule, "rules": list_rules()}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.delete("/api/monitor/rules/{rule_id}")
def monitor_delete_rule(rule_id: int):
    res = delete_rule(rule_id)
    return {**res, "rules": list_rules(), "alerts": list_alerts(limit=30)}


@app.post("/api/monitor/scan")
def monitor_scan(req: MonitorScanRequest | None = None):
    payload = req or MonitorScanRequest()
    res = scan_monitor_rules(price_overrides=payload.price_overrides)
    return {**res, "rules": list_rules(), "alerts": list_alerts(limit=30)}


@app.post("/api/monitor/radar/scan")
def monitor_radar_scan(req: RadarScanRequest | None = None):
    payload = req or RadarScanRequest()
    try:
        res = scan_technical_radar(
            scope=payload.scope,
            min_vol_ratio=payload.min_vol_ratio,
            rsi_high=payload.rsi_high,
            rsi_low=payload.rsi_low,
            pct_surge=payload.pct_surge,
            pct_drop=payload.pct_drop,
            push_webhook=payload.push_webhook,
            record_alerts=payload.record_alerts,
        )
        return {**res, "alerts": list_alerts(limit=30)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"技术异动雷达扫描失败: {exc}") from exc


@app.post("/api/monitor/webhooks")
def monitor_save_webhooks(req: WebhookConfigRequest):
    cfg = save_webhook_config(
        feishu_url=req.feishu_url,
        wecom_url=req.wecom_url,
        dingtalk_url=req.dingtalk_url,
        custom_url=req.custom_url,
        enabled=req.enabled,
    )
    return {"webhooks": cfg}


@app.post("/api/monitor/webhooks/test")
def monitor_test_webhooks():
    return test_webhook()


# ---------- Phase 6: A-Share Sentiment Cycle & Custom Meta-Alpha 5-D Evolution ----------


class SentimentRefreshRequest(BaseModel):
    trade_date: str | None = None
    force_refresh: bool = True


class MetaEventCreateRequest(BaseModel):
    title: str = Field(default="", max_length=160)
    raw_text: str = Field(default="", max_length=4000)
    event_type: Literal["macro_policy", "industry_catalyst", "rumor_xiaozuowen"] = "industry_catalyst"
    symbol_scope: str = Field(default="MARKET", max_length=24)
    event_date: str | None = None
    score: float | None = Field(default=None, ge=-1.0, le=1.0)
    confidence: float | None = Field(default=None, ge=0.1, le=1.0)
    half_life_days: float | None = Field(default=None, ge=0.5, le=30.0)
    use_ai: bool = True


class MetaPredictRequest(BaseModel):
    symbol: str = Field(..., min_length=4, max_length=24)
    horizon_days: int = Field(1, ge=1, le=20)
    use_kronos: bool = True
    overrides: dict | None = None


class MetaEvolveRequest(BaseModel):
    price_overrides: dict[str, float] | None = None
    force_settle_ids: list[int] | None = None


@app.get("/api/sentiment/latest")
def sentiment_latest(limit: int = Query(14, ge=1, le=60)):
    return get_latest_sentiment(limit_days=limit)


@app.post("/api/sentiment/refresh")
def sentiment_refresh(req: SentimentRefreshRequest | None = None):
    payload = req or SentimentRefreshRequest()
    try:
        latest = fetch_and_save_daily_sentiment(
            trade_date=payload.trade_date,
            force_refresh=payload.force_refresh,
        )
    except LimitsUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    overview = get_latest_sentiment(limit_days=14)
    return {"latest": latest, "history": overview["history"]}


@app.get("/api/meta/overview")
def meta_overview():
    return get_meta_overview()


@app.post("/api/meta/events")
def meta_add_event(req: MetaEventCreateRequest):
    try:
        ev = add_meta_event(
            title=req.title,
            raw_text=req.raw_text,
            event_type=req.event_type,
            symbol_scope=req.symbol_scope,
            event_date=req.event_date,
            score=req.score,
            confidence=req.confidence,
            half_life_days=req.half_life_days,
            use_ai=req.use_ai,
        )
        return {"event": ev, "overview": get_meta_overview()}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/meta/events/{event_id}")
def meta_delete_event(event_id: int):
    res = delete_meta_event(event_id)
    return {**res, "overview": get_meta_overview()}


class MetaAutoFetchRequest(BaseModel):
    symbol: str | None = None
    custom_query: str = ""


@app.post("/api/meta/events/auto-fetch")
def meta_auto_fetch_events(req: MetaAutoFetchRequest | None = None):
    payload = req or MetaAutoFetchRequest()
    return auto_fetch_meta_events(symbol=payload.symbol, custom_query=payload.custom_query)


@app.post("/api/meta/predict")
def meta_predict(req: MetaPredictRequest):
    try:
        rec = run_meta_predict(
            symbol=req.symbol,
            horizon_days=req.horizon_days,
            use_kronos=req.use_kronos,
            overrides=req.overrides,
        )
        return {
            "forecast": rec,
            "prereq_steps": rec.get("prereq_steps", []),
            "overview": get_meta_overview(),
        }
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class MetaBatchPredictRequest(BaseModel):
    horizon_days: int = Field(1, ge=1, le=20)
    use_kronos: bool = True


@app.post("/api/meta/predict-watchlist")
def meta_predict_watchlist(req: MetaBatchPredictRequest | None = None):
    payload = req or MetaBatchPredictRequest()
    try:
        return run_meta_predict_watchlist(
            horizon_days=payload.horizon_days,
            use_kronos=payload.use_kronos,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/meta/evolve")
def meta_evolve(req: MetaEvolveRequest | None = None):
    payload = req or MetaEvolveRequest()
    res = evolve_meta_weights(
        price_overrides=payload.price_overrides,
        force_settle_ids=payload.force_settle_ids,
    )
    try:
        from .evolution_hub import refresh_statistical_rules

        refresh_statistical_rules()
    except Exception:
        pass
    return {**res, "overview": get_meta_overview()}


@app.post("/api/meta/export-a800")
def meta_export_a800():
    return export_a800_dataset()


class EvolutionRuleToggleRequest(BaseModel):
    active: bool


class EvolutionReflexionRequest(BaseModel):
    llm_model: str = "deepseek-flash"


@app.get("/api/evolution/hub")
def evolution_hub_overview(refresh: bool = False):
    from .evolution_hub import get_evolution_hub_overview

    return get_evolution_hub_overview(refresh=refresh)


@app.post("/api/evolution/versions/{version_id}/revert")
def revert_evolution_version(version_id: int):
    from .evolution_versions import revert_change

    try:
        return revert_change(version_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/evolution/calibration")
def evolution_calibration(req: EvolutionRuleToggleRequest):
    from .evolution_hub import set_calibration_enabled

    return set_calibration_enabled(req.active)


@app.post("/api/evolution/reflexion")
async def evolution_hub_reflexion(req: EvolutionReflexionRequest | None = None):
    from .evolution_hub import run_llm_reflexion

    payload = req or EvolutionReflexionRequest()
    try:
        return await run_llm_reflexion(llm_model=payload.llm_model)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.patch("/api/evolution/rules/{rule_id}")
def evolution_hub_toggle_rule(rule_id: int, req: EvolutionRuleToggleRequest):
    from .evolution_hub import toggle_evolution_rule

    try:
        rule = toggle_evolution_rule(rule_id, active=req.active)
        return {"ok": True, "rule": rule}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/system/research-session")
def research_session_ping(request: Request, tab: str = Query(min_length=16, max_length=64, pattern="^[a-f0-9]+$"),
                          close: bool = False):
    from .research_session import present
    if request.headers.get("sec-fetch-site", "same-origin") != "same-origin":
        raise HTTPException(status_code=403, detail="仅限本机工作台页面")
    return {"active": present(tab, close=close)}


@app.get("/api/system/research-status")
def research_status():
    from .research_status import overview
    return overview(get_scheduler_config())


class EvolutionOptions(BaseModel):
    lean: bool = False
    ai_research: bool = False
    ai_limit: int = Field(4, ge=0, le=20)
    ai_units: int = Field(60000, ge=0, le=500000)
    ai_events: bool = False
    reflection: bool = False
    analysis: bool = False
    paper_execute: bool = False
    account_id: int | None = Field(None, ge=1)


class SchedulerConfigRequest(BaseModel):
    full_evolution: bool | None = None
    evolution_options: EvolutionOptions | None = None
    interface_only: bool | None = None
    enabled: bool = False
    run_time: str = "15:15"
    weekdays_only: bool = True
    tasks: dict[str, bool] = Field(default_factory=dict)


class SchedulerRunNowRequest(BaseModel):
    full: bool = False
    weekend_day: str | None = None
    task_filter: list[str] | None = None


class BackupCreateRequest(BaseModel):
    tag: str = "manual"


class LlmConfigUpdateRequest(BaseModel):
    default_model: str | None = None
    providers: dict[str, str] = Field(default_factory=dict)
    openai_compatible: dict[str, Any] = Field(default_factory=dict)


@app.get("/api/system/overview")
def system_overview():
    return {
        "scheduler": get_scheduler_config(),
        "backups": list_db_backups(),
        "backup_dir": str(BACKUP_DIR),
        "llm_config": get_llm_config_masked(),
        "network_mode": provider_registry.get_network_mode(),
    }


class NetworkModeRequest(BaseModel):
    mode: Literal["auto", "domestic", "overseas_proxy"]


@app.get("/api/system/network-mode")
def system_get_network_mode():
    return {"network_mode": provider_registry.get_network_mode()}


@app.post("/api/system/network-mode")
def system_set_network_mode(req: NetworkModeRequest):
    try:
        return provider_registry.set_network_mode(req.mode)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/system/maintenance/prune")
async def system_prune_storage():
    return await asyncio.to_thread(prune_storage)


def _workbench_only(request: Request):
    origin = request.headers.get("origin")
    if (request.headers.get("sec-fetch-site", "same-origin") != "same-origin"
            or (origin and origin != str(request.base_url).rstrip("/"))):
        raise HTTPException(status_code=403, detail="请从本机工作台操作")


class IntradayOptions(BaseModel):
    pool_id: Literal["ashare_core", "mixed_all", "etf_core"] | None = None
    account_id: int = Field(ge=1)
    mode: Literal["advice", "confirm", "auto"]
    limit: int = Field(6, ge=1, le=30)
    cooldown: int = Field(30, ge=5, le=240)
    revision: str = Field(max_length=32)
    acknowledge_auto: bool = False


@app.get("/api/paper/short-report")
def short_report(request: Request):
    _workbench_only(request)
    from .short_review import diagnostic
    with intraday.db() as c:
        c.execute("BEGIN")
        return diagnostic(c,intraday.config(c),str(intraday.now().date()))


@app.get("/api/paper/short-snapshot")
def short_snapshot(request: Request):
    _workbench_only(request)
    from . import research_session, short_scan
    if not research_session.present():
        raise HTTPException(status_code=409,detail="等待本机工作台连接")
    with intraday.db() as c:
        cfg = intraday.config(c)
    try:
        return short_scan.scan(intraday.now(),intraday._positions(cfg["account_id"]))
    except (ValueError,RuntimeError,OSError) as exc:
        raise HTTPException(status_code=503,detail=str(exc)[:150]) from exc


@app.get("/api/paper/intraday")
def intraday_status(request: Request, guide: bool = False):
    _workbench_only(request)
    return intraday.overview(guide=guide)


@app.post("/api/paper/intraday/start")
def intraday_start(request: Request, req: IntradayOptions):
    _workbench_only(request)
    if req.mode == "auto" and not req.acknowledge_auto:
        raise HTTPException(status_code=400, detail="请明确确认启动全自动模拟交易")
    try:
        intraday.configure(req.account_id, req.mode, req.limit, req.cooldown, req.revision, req.pool_id)
        return intraday.overview()
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


class PilotOptions(BaseModel):
    account_id: int = Field(ge=1)
    revision: str
    enabled: bool


@app.post("/api/paper/intraday/pilot")
def intraday_pilot(request: Request, req: PilotOptions):
    _workbench_only(request)
    from . import pilot_lab
    try:
        pilot_lab.configure(req.account_id,req.revision,req.enabled)
        return intraday.overview(guide=True)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


class PilotReview(BaseModel):
    account_id: int = Field(ge=1)
    revision: str
    token: str = Field(min_length=64,max_length=64)


@app.post("/api/paper/intraday/pilot/resume")
def resume_pilot(request: Request, req: PilotReview):
    _workbench_only(request)
    from . import pilot_cycle
    try:
        pilot_cycle.resume(req.account_id,req.revision,req.token)
        return intraday.overview(guide=True)
    except ValueError as exc:
        raise HTTPException(status_code=409,detail=str(exc)) from exc


@app.post("/api/paper/intraday/stop")
def intraday_stop(request: Request):
    _workbench_only(request)
    intraday.stop()
    return intraday.overview()


@app.post("/api/paper/intraday/confirm/{run_id}")
def intraday_confirm(request: Request, run_id: int):
    _workbench_only(request)
    try:
        return intraday.execute(run_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/api/system/operations")
def operations_status(request: Request):
    from .operations import status
    _workbench_only(request)
    return status()


@app.post("/api/system/calendar/refresh")
def update_calendar(request: Request):
    from . import exchange_calendar, research_session
    _workbench_only(request)
    if not research_session.present():
        raise HTTPException(status_code=409,detail="请保持本机工作台连接")
    exchange_calendar.refresh(force=True)
    return exchange_calendar.status()


@app.get("/api/system/evolution-report")
def system_evolution_report(request: Request, day: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$")):
    from . import full_evolution, system_ops, weekend
    _workbench_only(request)
    now = full_evolution._now()
    today = str(now.date())
    cfg = get_scheduler_config()
    catchup = weekend.target(now)
    target = catchup or today
    chosen = day or target
    original = full_evolution.report(chosen)
    report = weekend.state(chosen, cfg) if chosen == catchup else (weekend.report(chosen) or original)
    return {"today": today, "target": target, "weekend": bool(catchup),
            "original": {k:v for k,v in original.items() if k not in ("watch","ledger")} if report.get("weekend") else None,
            "plan": full_evolution.plan(cfg), "options": cfg["evolution_options"],
            "scheduled": cfg["enabled"] and cfg["full_evolution"], "time": cfg["run_time"],
            "active": system_ops._pipeline_lock.locked(),
            "report": {k:v for k,v in report.items() if k not in ("watch","ledger")}}


@app.post("/api/system/scheduler")
def system_save_scheduler(req: SchedulerConfigRequest, request: Request):
    _workbench_only(request)
    try:
        cfg = save_scheduler_config(req.model_dump())
        return {"scheduler": cfg}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/system/scheduler/run-now")
async def system_run_scheduler_now(request: Request, req: SchedulerRunNowRequest | None = None):
    _workbench_only(request)
    payload = req or SchedulerRunNowRequest()
    try:
        if payload.weekend_day is not None:
            from . import weekend
            if not payload.full or payload.task_filter is not None:
                raise ValueError("周末补跑仅支持全系统进化入口")
            weekend.guard(payload.weekend_day)
        return await asyncio.to_thread(run_after_close_pipeline, payload.task_filter, "manual", full=payload.full)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/system/backups")
async def system_create_backup(req: BackupCreateRequest | None = None):
    payload = req or BackupCreateRequest()
    bak = await asyncio.to_thread(create_db_backup, payload.tag)
    return {"backup": bak, "backups": list_db_backups()}


@app.get("/api/system/backups/download/{filename}")
def system_download_backup(filename: str):
    try:
        path = resolve_backup_path(filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return FileResponse(path, media_type="application/octet-stream", filename=path.name)


@app.delete("/api/system/backups/{filename}")
def system_delete_backup(filename: str):
    try:
        return delete_db_backup(filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/system/llm-config")
def system_save_llm_config(req: LlmConfigUpdateRequest):
    try:
        masked = save_llm_config(req.model_dump())
        return {"llm_config": masked}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
