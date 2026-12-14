from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pandas as pd

from .backtest_engine import sanitize_json
from .config import (
    DATA_DIR,
    DB_PATH,
    FUNDAMENTALS_PARQUET_PATH,
    OHLCV_CACHE_DIR,
    PARQUET_STORE_PATH,
)
from .fundamentals_store import load_fundamentals_df
from .market_data import KNOWN_SYMBOL_NAMES, fetch_daily_ohlcv, parse_symbol, resolve_chinese_name
from .quant_universe import (
    KNOWN_NAMES,
    POOLS,
    _load_meta,
    _read_cached_frame,
    _read_watchlist_keys,
    ensure_parquet_store,
    get_pool_symbols,
    read_parquet_frames,
)

try:
    import polars as pl
except Exception:  # pragma: no cover
    pl = None  # type: ignore[assignment]

CST = timezone(timedelta(hours=8))

_RULE_LABELS: dict[str, str] = {
    "price_above": "价格上破",
    "price_below": "价格跌破",
    "pct_up": "日涨幅达到",
    "pct_down": "日跌幅达到",
    "vol_surge": "放量异动 (量比≥)",
    "ma_golden_cross": "均线金叉 (MA5上穿MA20)",
    "breakout_20d": "突破20日新高 (容差%)",
    "macd_golden": "MACD金叉/翻红",
    "rsi_overbought": "RSI超买预警 (≥)",
    "rsi_oversold": "RSI超卖机会 (≤)",
}

_TECHNICAL_RULE_TYPES = {
    "vol_surge",
    "ma_golden_cross",
    "breakout_20d",
    "macd_golden",
    "rsi_overbought",
    "rsi_oversold",
}

RULE_TYPE_META: list[dict[str, Any]] = [
    {"id": "price_below", "label": "价格跌破 (<=)", "category": "price", "default_threshold": 10.0, "needs_nonzero_threshold": True},
    {"id": "price_above", "label": "价格上破 (>=)", "category": "price", "default_threshold": 10.0, "needs_nonzero_threshold": True},
    {"id": "pct_up", "label": "日涨幅 (>= %)", "category": "price", "default_threshold": 5.0, "needs_nonzero_threshold": True},
    {"id": "pct_down", "label": "日跌幅 (>= %)", "category": "price", "default_threshold": 5.0, "needs_nonzero_threshold": True},
    {"id": "vol_surge", "label": "放量异动 (量比 ≥)", "category": "technical", "default_threshold": 1.8, "needs_nonzero_threshold": True},
    {"id": "ma_golden_cross", "label": "均线金叉 (MA5上穿MA20)", "category": "technical", "default_threshold": 0.0, "needs_nonzero_threshold": False},
    {"id": "breakout_20d", "label": "突破20日新高 (容差 %)", "category": "technical", "default_threshold": 0.5, "needs_nonzero_threshold": False},
    {"id": "macd_golden", "label": "MACD 金叉/翻红", "category": "technical", "default_threshold": 0.0, "needs_nonzero_threshold": False},
    {"id": "rsi_overbought", "label": "RSI 超买预警 (≥)", "category": "technical", "default_threshold": 75.0, "needs_nonzero_threshold": True},
    {"id": "rsi_oversold", "label": "RSI 超卖机会 (≤)", "category": "technical", "default_threshold": 30.0, "needs_nonzero_threshold": True},
]


def _connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def init_monitor_db() -> None:
    with _connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS app_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS monitor_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                canonical_key TEXT NOT NULL,
                code TEXT NOT NULL,
                name TEXT NOT NULL,
                rule_type TEXT NOT NULL,
                threshold REAL NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                note TEXT,
                last_triggered_at TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS monitor_alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                rule_id INTEGER,
                canonical_key TEXT NOT NULL,
                name TEXT NOT NULL,
                triggered_at TEXT NOT NULL,
                trigger_price REAL NOT NULL,
                change_pct REAL,
                message TEXT NOT NULL,
                webhook_sent INTEGER NOT NULL DEFAULT 0,
                webhook_detail TEXT
            )
            """
        )
        conn.commit()


def get_webhook_config() -> dict[str, Any]:
    init_monitor_db()
    with _connect() as conn:
        row = conn.execute("SELECT value FROM app_meta WHERE key = 'monitor_webhooks'").fetchone()
    default_cfg = {"feishu_url": "", "wecom_url": "", "dingtalk_url": "", "custom_url": "", "enabled": False}
    if not row:
        return default_cfg
    try:
        parsed = json.loads(row["value"])
        if isinstance(parsed, dict):
            return {
                "feishu_url": str(parsed.get("feishu_url") or ""),
                "wecom_url": str(parsed.get("wecom_url") or ""),
                "dingtalk_url": str(parsed.get("dingtalk_url") or ""),
                "custom_url": str(parsed.get("custom_url") or ""),
                "enabled": bool(parsed.get("enabled", False)),
            }
    except Exception:
        pass
    return default_cfg


def save_webhook_config(
    feishu_url: str = "",
    wecom_url: str = "",
    dingtalk_url: str = "",
    custom_url: str = "",
    enabled: bool = False,
) -> dict[str, Any]:
    init_monitor_db()
    cfg = {
        "feishu_url": feishu_url.strip(),
        "wecom_url": wecom_url.strip(),
        "dingtalk_url": dingtalk_url.strip(),
        "custom_url": custom_url.strip(),
        "enabled": bool(enabled),
    }
    with _connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO app_meta (key, value) VALUES ('monitor_webhooks', ?)",
            (json.dumps(cfg, ensure_ascii=False),),
        )
        conn.commit()
    return cfg


def send_webhook_notification(title: str, text: str, force: bool = False) -> tuple[bool, str]:
    cfg = get_webhook_config()
    if not force and not cfg.get("enabled"):
        return False, "Webhook 推送未启用"
    body_text = f"【Quant-Hub 监控提醒】{title}\n{text}"
    sent_ok = 0
    errors: list[str] = []

    targets = [
        ("飞书", cfg.get("feishu_url"), {"msg_type": "text", "content": {"text": body_text}}),
        ("企业微信", cfg.get("wecom_url"), {"msgtype": "text", "text": {"content": body_text}}),
        ("钉钉", cfg.get("dingtalk_url"), {"msgtype": "text", "text": {"content": body_text}}),
        ("自定义", cfg.get("custom_url"), {"title": title, "message": text}),
    ]
    configured = [t for t in targets if t[1]]
    if not configured:
        return False, "未配置任何飞书/企微/钉钉 Webhook URL"

    for label, url, payload in configured:
        try:
            resp = httpx.post(url, json=payload, timeout=5.0)
            if 200 <= resp.status_code < 300:
                sent_ok += 1
            else:
                errors.append(f"{label} HTTP {resp.status_code}")
        except Exception as exc:
            errors.append(f"{label} 异常: {exc}")

    detail = f"已推送 {sent_ok}/{len(configured)} 个通道"
    if errors:
        detail += f"（失败: {'; '.join(errors)}）"
    return sent_ok > 0, detail


def test_webhook() -> dict[str, Any]:
    now_str = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S CST")
    ok, detail = send_webhook_notification(
        "连通性测试",
        f"Quant-Hub 飞书 / 企微 / 钉钉 Webhook 推送通道测试成功（{now_str}）",
        force=True,
    )
    return {"ok": ok, "detail": detail}


def list_rules() -> list[dict[str, Any]]:
    init_monitor_db()
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM monitor_rules ORDER BY id DESC").fetchall()
    return [dict(r) for r in rows]


def add_rule(
    symbol: str,
    rule_type: str,
    threshold: float = 0.0,
    name: str | None = None,
    note: str = "",
) -> dict[str, Any]:
    init_monitor_db()
    if rule_type not in _RULE_LABELS:
        raise ValueError(f"不支持的监控类型: {rule_type}")
    parsed = parse_symbol(symbol)
    resolved_name = (
        (name or "").strip()
        or KNOWN_SYMBOL_NAMES.get(parsed.code)
        or KNOWN_NAMES.get(parsed.code)
        or resolve_chinese_name(parsed)
    )
    now_iso = datetime.now(CST).isoformat(timespec="seconds")
    with _connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO monitor_rules (canonical_key, code, name, rule_type, threshold, enabled, note, created_at)
            VALUES (?, ?, ?, ?, ?, 1, ?, ?)
            """,
            (parsed.canonical_key, parsed.code, resolved_name, rule_type, float(threshold), note.strip(), now_iso),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM monitor_rules WHERE id = ?", (cur.lastrowid,)).fetchone()
    return dict(row) if row else {}


def toggle_rule(rule_id: int) -> dict[str, Any]:
    init_monitor_db()
    with _connect() as conn:
        row = conn.execute("SELECT * FROM monitor_rules WHERE id = ?", (rule_id,)).fetchone()
        if not row:
            raise ValueError(f"监控规则不存在: {rule_id}")
        nxt = 0 if int(row["enabled"]) else 1
        conn.execute("UPDATE monitor_rules SET enabled = ? WHERE id = ?", (nxt, rule_id))
        conn.commit()
        updated = conn.execute("SELECT * FROM monitor_rules WHERE id = ?", (rule_id,)).fetchone()
    return dict(updated) if updated else {}


def delete_rule(rule_id: int) -> dict[str, Any]:
    init_monitor_db()
    with _connect() as conn:
        conn.execute("DELETE FROM monitor_alerts WHERE rule_id = ?", (rule_id,))
        cur = conn.execute("DELETE FROM monitor_rules WHERE id = ?", (rule_id,))
        conn.commit()
    return {"removed": bool(cur.rowcount), "id": rule_id}


def list_alerts(limit: int = 30) -> list[dict[str, Any]]:
    init_monitor_db()
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM monitor_alerts ORDER BY id DESC LIMIT ?", (max(1, min(limit, 100)),)
        ).fetchall()
    return [dict(r) for r in rows]


def _load_symbol_ohlcv_resilient(sym: str, lookback_days: int = 80) -> pd.DataFrame | None:
    try:
        _, _, df = fetch_daily_ohlcv(sym, lookback_days=lookback_days)
        if df is not None and not df.empty:
            return df
    except Exception:
        pass
    pq = read_parquet_frames([sym], min_bars=25)
    if sym in pq:
        return pq[sym].tail(lookback_days).reset_index(drop=True)
    csv_df = _read_cached_frame(sym, min_bars=25, allow_stale=True)
    if csv_df is not None:
        return csv_df.tail(lookback_days).reset_index(drop=True)
    return None


def _compute_bar_signals(df: pd.DataFrame) -> dict[str, Any]:
    work = df.sort_values("date").reset_index(drop=True)
    close = pd.to_numeric(work["close"], errors="coerce")
    high = pd.to_numeric(work["high"], errors="coerce")
    vol = pd.to_numeric(work["volume"], errors="coerce").fillna(0.0)

    c_last = float(close.iloc[-1])
    c_prev = float(close.iloc[-2]) if len(close) >= 2 else c_last
    pct_1d = ((c_last / c_prev) - 1.0) * 100.0 if c_prev > 0 else 0.0

    ma5_s = close.rolling(5, min_periods=1).mean()
    ma10_s = close.rolling(10, min_periods=1).mean()
    ma20_s = close.rolling(20, min_periods=1).mean()
    ma5 = float(ma5_s.iloc[-1])
    ma10 = float(ma10_s.iloc[-1])
    ma20 = float(ma20_s.iloc[-1])
    prev_ma5 = float(ma5_s.iloc[-2]) if len(ma5_s) >= 2 else ma5
    prev_ma20 = float(ma20_s.iloc[-2]) if len(ma20_s) >= 2 else ma20

    vol_ma5 = float(vol.tail(5).mean())
    vol_ratio_5d = float(vol.iloc[-1]) / (vol_ma5 + 1e-9)
    high_20d = float(high.tail(20).max())

    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    dif = ema12 - ema26
    dea = dif.ewm(span=9, adjust=False).mean()
    macd_dif = float(dif.iloc[-1])
    macd_dea = float(dea.iloc[-1])
    prev_dif = float(dif.iloc[-2]) if len(dif) >= 2 else macd_dif
    prev_dea = float(dea.iloc[-2]) if len(dea) >= 2 else macd_dea

    delta = close.diff()
    gain = float(delta.clip(lower=0.0).tail(14).mean() or 0.0)
    loss = float((-delta).clip(lower=0.0).tail(14).mean() or 0.0)
    rsi_14 = float(100.0 - 100.0 / (1.0 + gain / (loss + 1e-9)))

    return {
        "price": c_last,
        "change_pct": round(pct_1d, 2),
        "ma5": ma5,
        "ma10": ma10,
        "ma20": ma20,
        "prev_ma5": prev_ma5,
        "prev_ma20": prev_ma20,
        "ma_golden_cross": bool(prev_ma5 <= prev_ma20 and ma5 > ma20),
        "ma_bull_align": bool(ma5 > ma10 > ma20 and c_last >= ma20),
        "vol_ratio_5d": round(vol_ratio_5d, 2),
        "high_20d": high_20d,
        "macd_dif": macd_dif,
        "macd_dea": macd_dea,
        "prev_dif": prev_dif,
        "prev_dea": prev_dea,
        "macd_golden_cross": bool(prev_dif <= prev_dea and macd_dif > macd_dea),
        "macd_bull": bool(macd_dif > macd_dea),
        "rsi_14": round(rsi_14, 1),
    }


def _evaluate_rule(rtype: str, th: float, sig: dict[str, Any]) -> tuple[bool, str]:
    px = float(sig.get("price", 0.0))
    chg_pct = float(sig.get("change_pct", 0.0))
    vol_ratio = float(sig.get("vol_ratio_5d", 1.0))
    rsi_14 = float(sig.get("rsi_14", 50.0))
    high_20d = float(sig.get("high_20d", px))

    if rtype == "price_above" and px >= th:
        return True, f"现价 {px} ≥ {th}"
    if rtype == "price_below" and px <= th:
        return True, f"现价 {px} ≤ {th}"
    if rtype == "pct_up" and chg_pct >= abs(th):
        return True, f"日涨 {chg_pct:+.2f}% ≥ {abs(th):.2f}%"
    if rtype == "pct_down" and chg_pct <= -abs(th):
        return True, f"日跌 {chg_pct:+.2f}% ≤ -{abs(th):.2f}%"
    if rtype == "vol_surge":
        req_vol = max(1.0, th) if th > 0 else 1.8
        if vol_ratio >= req_vol:
            return True, f"量比 {vol_ratio:.2f}x ≥ {req_vol:.2f}x（现价 {px}，{chg_pct:+.2f}%）"
    if rtype == "ma_golden_cross":
        crossed = bool(sig.get("ma_golden_cross"))
        if crossed or (th > 0 and bool(sig.get("ma_bull_align")) and vol_ratio >= th):
            return True, f"MA5 上穿 MA20 多头信号（量比 {vol_ratio:.2f}x，现价 {px}）"
    if rtype == "breakout_20d":
        tol = max(0.0, th) / 100.0
        if high_20d > 0 and px >= high_20d * (1.0 - tol):
            return True, f"价格 {px} 突破/触及 20 日高点 {round(high_20d, 3)}（量比 {vol_ratio:.2f}x）"
    if rtype == "macd_golden":
        if bool(sig.get("macd_golden_cross")) or (
            bool(sig.get("macd_bull")) and float(sig.get("prev_dif", 0.0)) <= float(sig.get("prev_dea", 0.0))
        ):
            return True, f"MACD 金叉翻红（现价 {px}，{chg_pct:+.2f}%）"
    if rtype == "rsi_overbought":
        lim = th if th > 0 else 75.0
        if rsi_14 >= lim:
            return True, f"RSI(14) = {rsi_14:.1f} ≥ {lim:.1f}（超买区间，现价 {px}）"
    if rtype == "rsi_oversold":
        lim = th if th > 0 else 30.0
        if rsi_14 <= lim:
            return True, f"RSI(14) = {rsi_14:.1f} ≤ {lim:.1f}（超卖区间，现价 {px}）"
    return False, ""


def scan_monitor_rules(price_overrides: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    init_monitor_db()
    overrides = price_overrides or {}
    now_cst = datetime.now(CST)
    today_str = now_cst.strftime("%Y-%m-%d")
    now_iso = now_cst.isoformat(timespec="seconds")

    rules = [r for r in list_rules() if int(r["enabled"]) == 1]
    signal_cache: dict[str, dict[str, Any]] = {}
    new_alerts: list[dict[str, Any]] = []

    for r in rules:
        sym = r["canonical_key"]
        if (r.get("last_triggered_at") or "").startswith(today_str):
            continue

        if sym in overrides:
            ov = overrides[sym]
            sig = {
                "price": float(ov.get("price", 0.0)),
                "change_pct": float(ov.get("change_pct", 0.0)),
                "vol_ratio_5d": float(ov.get("vol_ratio_5d", 1.0)),
                "rsi_14": float(ov.get("rsi_14", 50.0)),
                "high_20d": float(ov.get("high_20d", ov.get("price", 0.0))),
                "ma_golden_cross": bool(ov.get("ma_golden_cross", False)),
                "ma_bull_align": bool(ov.get("ma_bull_align", False)),
                "macd_golden_cross": bool(ov.get("macd_golden_cross", False)),
                "macd_bull": bool(ov.get("macd_bull", False)),
                "prev_dif": float(ov.get("prev_dif", 0.0)),
                "prev_dea": float(ov.get("prev_dea", 0.0)),
            }
        else:
            if sym not in signal_cache:
                df = _load_symbol_ohlcv_resilient(sym, lookback_days=80)
                if df is None or df.empty:
                    continue
                signal_cache[sym] = _compute_bar_signals(df)
            sig = signal_cache[sym]

        th = float(r["threshold"])
        rtype = r["rule_type"]
        hit, detail_str = _evaluate_rule(rtype, th, sig)
        if not hit:
            continue

        px = float(sig.get("price", 0.0))
        chg_pct = float(sig.get("change_pct", 0.0))
        label = _RULE_LABELS.get(rtype, rtype)
        msg = f"{r['name']}({sym}) 触发【{label}】：{detail_str}"
        if r.get("note"):
            msg += f" · 备注：{r['note']}"

        sent_ok, detail = send_webhook_notification(f"{r['name']} 预警", msg)
        with _connect() as conn:
            conn.execute(
                "UPDATE monitor_rules SET last_triggered_at = ? WHERE id = ?",
                (now_iso, r["id"]),
            )
            cur = conn.execute(
                """
                INSERT INTO monitor_alerts (
                    rule_id, canonical_key, name, triggered_at, trigger_price, change_pct,
                    message, webhook_sent, webhook_detail
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (r["id"], sym, r["name"], now_iso, px, chg_pct, msg, 1 if sent_ok else 0, detail),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM monitor_alerts WHERE id = ?", (cur.lastrowid,)).fetchone()
        if row:
            new_alerts.append(dict(row))

    return {
        "scanned": len(rules),
        "triggered_count": len(new_alerts),
        "alerts": new_alerts,
    }


def scan_technical_radar(
    scope: str = "watchlist",
    min_vol_ratio: float = 1.8,
    rsi_high: float = 78.0,
    rsi_low: float = 32.0,
    pct_surge: float = 5.0,
    pct_drop: float = -4.5,
    push_webhook: bool = False,
    record_alerts: bool = False,
    store_path: Path = PARQUET_STORE_PATH,
    cache_dir: Path = OHLCV_CACHE_DIR,
    db_path: Path = DB_PATH,
    fundamentals_path: Path = FUNDAMENTALS_PARQUET_PATH,
) -> dict[str, Any]:
    """Millisecond Polars+Parquet technical anomaly radar across watchlist or pool."""
    from .condition_screener import _compute_snapshot_pandas, _compute_snapshot_polars

    t0 = time.perf_counter()
    init_monitor_db()

    if scope == "watchlist":
        target_symbols = _read_watchlist_keys(db_path=db_path)
        if not target_symbols:
            target_symbols = get_pool_symbols("all_local", store_path=store_path, cache_dir=cache_dir, db_path=db_path)
            scope_label = "我的自选 (自动回退本地全仓)"
        else:
            scope_label = f"我的自选 ({len(target_symbols)} 标)"
    else:
        if scope not in POOLS:
            raise ValueError(f"Unsupported radar scope: {scope}. Choose 'watchlist' or one of {list(POOLS)}")
        target_symbols = (
            None
            if scope == "all_local"
            else [parse_symbol(s).canonical_key for s in get_pool_symbols(scope, store_path, cache_dir, db_path)]
        )
        scope_label = POOLS[scope]["label"]

    has_parquet = ensure_parquet_store(store_path=store_path, cache_dir=cache_dir)
    if pl is not None and has_parquet and store_path.exists():
        snap, io_ms, compute_ms = _compute_snapshot_polars(store_path, symbols=target_symbols)
        engine = "polars+parquet"
    else:
        snap, io_ms, compute_ms = _compute_snapshot_pandas(store_path, cache_dir, symbols=target_symbols)
        engine = "pandas+parquet" if (has_parquet and store_path.exists()) else "pandas+csv"

    scanned_count = int(len(snap))
    if snap.empty:
        return sanitize_json(
            {
                "scope": scope,
                "scope_label": scope_label,
                "engine": engine,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "scanned_count": 0,
                "anomaly_count": 0,
                "high_count": 0,
                "bull_count": 0,
                "bear_count": 0,
                "as_of_date": None,
                "webhook_pushed": False,
                "webhook_detail": "",
                "items": [],
            }
        )

    fund_df = load_fundamentals_df(
        symbols=snap["symbol"].astype(str).tolist(),
        store_path=fundamentals_path,
    )
    if not fund_df.empty:
        keep_cols = [c for c in ("symbol", "industry", "pe_ttm", "roe_pct", "has_risk_flag", "risk_flags") if c in fund_df.columns]
        snap = snap.merge(fund_df[keep_cols], on="symbol", how="left")
    for col in ("industry", "pe_ttm", "roe_pct", "has_risk_flag", "risk_flags"):
        if col not in snap.columns:
            snap[col] = None

    meta = _load_meta(cache_dir=cache_dir)
    items: list[dict[str, Any]] = []
    high_count = 0
    bull_count = 0
    bear_count = 0

    for _, row in snap.iterrows():
        sym = str(row["symbol"])
        parsed = parse_symbol(sym)
        code = sym.split(":")[-1]
        m_entry = meta.get(sym) or {}
        disp_name = m_entry.get("name") or KNOWN_NAMES.get(code) or KNOWN_SYMBOL_NAMES.get(code, code)
        if str(disp_name).strip() in ("", code, sym):
            disp_name = KNOWN_NAMES.get(code) or KNOWN_SYMBOL_NAMES.get(code, code)

        close_px = round(float(row["last_close"]), 3)
        pct_1d = round(float(row["pct_1d_pct"]), 2) if pd.notna(row["pct_1d_pct"]) else 0.0
        vol_ratio = round(float(row["vol_ratio_5d"]), 2) if pd.notna(row["vol_ratio_5d"]) else 1.0
        rsi = round(float(row["rsi_14"]), 1) if pd.notna(row["rsi_14"]) else 50.0
        ma_bull = bool(row["ma_bull_align"]) if pd.notna(row["ma_bull_align"]) else False
        breakout = bool(row["breakout_20d"]) if pd.notna(row["breakout_20d"]) else False
        macd_gold = bool(row["macd_golden"]) if pd.notna(row["macd_golden"]) else False

        anomalies: list[dict[str, Any]] = []
        score = 0.0
        bull_pts = 0
        bear_pts = 0

        if breakout and vol_ratio >= max(1.3, min_vol_ratio * 0.8):
            anomalies.append({"code": "breakout_vol", "label": "🔥 放量突破20日新高", "severity": "high", "direction": "bull"})
            score += 38.0
            bull_pts += 2

        if vol_ratio >= min_vol_ratio:
            v_dir = "bull" if pct_1d >= 0 else "bear"
            anomalies.append({"code": "vol_surge", "label": f"⚡ 成交量异动 {vol_ratio:.2f}x", "severity": "high", "direction": v_dir})
            score += 30.0 + min(15.0, (vol_ratio - min_vol_ratio) * 8.0)
            if v_dir == "bull":
                bull_pts += 1
            else:
                bear_pts += 1

        if pct_1d >= pct_surge:
            anomalies.append({"code": "pct_surge", "label": f"🚀 单日强势拉升 +{pct_1d:.2f}%", "severity": "high", "direction": "bull"})
            score += 32.0
            bull_pts += 2

        if pct_1d <= pct_drop:
            anomalies.append({"code": "pct_drop", "label": f"🔻 单日急跌预警 {pct_1d:.2f}%", "severity": "high", "direction": "bear"})
            score += 34.0
            bear_pts += 2

        if ma_bull and macd_gold:
            anomalies.append({"code": "trend_resonance", "label": "📈 均线多头+MACD共振", "severity": "medium", "direction": "bull"})
            score += 18.0
            bull_pts += 1

        if rsi >= rsi_high:
            anomalies.append({"code": "rsi_overbought", "label": f"🔥 RSI超买 ({rsi:.1f})", "severity": "medium", "direction": "bear"})
            score += 20.0
            bear_pts += 1

        if rsi <= rsi_low:
            anomalies.append({"code": "rsi_oversold", "label": f"💎 RSI超跌 ({rsi:.1f})", "severity": "medium", "direction": "bull"})
            score += 20.0
            bull_pts += 1

        if not anomalies:
            continue

        max_severity = "high" if any(a["severity"] == "high" for a in anomalies) else "medium"
        direction = "bull" if bull_pts > bear_pts else ("bear" if bear_pts > bull_pts else "neutral")
        if max_severity == "high":
            high_count += 1
        if direction == "bull":
            bull_count += 1
        elif direction == "bear":
            bear_count += 1

        risk_flags = row["risk_flags"] if isinstance(row["risk_flags"], list) else []
        items.append(
            {
                "canonical_key": sym,
                "name": str(disp_name),
                "type": "ETF" if parsed.is_etf else "A股",
                "is_etf": bool(parsed.is_etf),
                "last_date": str(row["last_date"]),
                "last_close": close_px,
                "pct_1d_pct": pct_1d,
                "ret_5d_pct": round(float(row["ret_5d_pct"]), 2) if pd.notna(row["ret_5d_pct"]) else None,
                "vol_ratio_5d": vol_ratio,
                "rsi_14": rsi,
                "ma_bull_align": ma_bull,
                "breakout_20d": breakout,
                "macd_golden": macd_gold,
                "max_severity": max_severity,
                "direction": direction,
                "anomaly_score": round(score, 1),
                "anomalies": anomalies,
                "has_risk_flag": bool(row["has_risk_flag"]) if pd.notna(row["has_risk_flag"]) else False,
                "risk_flags": risk_flags,
                "pe_ttm": round(float(row["pe_ttm"]), 2) if pd.notna(row["pe_ttm"]) else None,
            }
        )

    items.sort(
        key=lambda x: (
            1 if x["max_severity"] == "high" else 0,
            x["anomaly_score"],
            abs(x["pct_1d_pct"] or 0.0),
        ),
        reverse=True,
    )

    webhook_pushed = False
    webhook_detail = ""
    if (record_alerts or push_webhook) and items:
        now_cst = datetime.now(CST)
        today_str = now_cst.strftime("%Y-%m-%d")
        now_iso = now_cst.isoformat(timespec="seconds")
        high_items = [x for x in items if x["max_severity"] == "high"][:5] or items[:3]
        new_lines: list[str] = []

        with _connect() as conn:
            for item in high_items:
                sym = item["canonical_key"]
                dup = conn.execute(
                    "SELECT id FROM monitor_alerts WHERE rule_id IS NULL AND canonical_key = ? AND triggered_at LIKE ? LIMIT 1",
                    (sym, f"{today_str}%"),
                ).fetchone()
                if dup:
                    continue
                labels = " / ".join(a["label"] for a in item["anomalies"][:2])
                msg = f"【技术雷达】{item['name']}({sym}) {labels} · 现价 {item['last_close']} ({item['pct_1d_pct']:+.2f}% · 量比 {item['vol_ratio_5d']}x)"
                sent_ok = False
                detail_str = "雷达记录"
                if push_webhook:
                    sent_ok, detail_str = send_webhook_notification(f"雷达异动: {item['name']}", msg)
                    if sent_ok:
                        webhook_pushed = True
                webhook_detail = detail_str
                conn.execute(
                    """
                    INSERT INTO monitor_alerts (
                        rule_id, canonical_key, name, triggered_at, trigger_price, change_pct,
                        message, webhook_sent, webhook_detail
                    ) VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sym,
                        item["name"],
                        now_iso,
                        item["last_close"],
                        item["pct_1d_pct"],
                        msg,
                        1 if sent_ok else 0,
                        detail_str,
                    ),
                )
                new_lines.append(msg)
            conn.commit()
        if not webhook_detail and push_webhook and not new_lines:
            webhook_detail = "今日高危异动均已触发过，已自动去重"

    as_of_date = str(snap["last_date"].max()) if "last_date" in snap.columns and not snap["last_date"].empty else None
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return sanitize_json(
        {
            "scope": scope,
            "scope_label": scope_label,
            "engine": engine,
            "elapsed_ms": elapsed_ms,
            "io_ms": round(io_ms, 2),
            "compute_ms": round(compute_ms, 2),
            "scanned_count": scanned_count,
            "anomaly_count": len(items),
            "high_count": high_count,
            "bull_count": bull_count,
            "bear_count": bear_count,
            "as_of_date": as_of_date,
            "webhook_pushed": webhook_pushed,
            "webhook_detail": webhook_detail,
            "items": items[:50],
        }
    )
