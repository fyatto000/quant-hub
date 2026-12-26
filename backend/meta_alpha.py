from __future__ import annotations

import json
import math
import re
import sqlite3
import urllib.parse
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, wait as wait_futures
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pandas as pd

from .bar_quality import settlement_prices
from .trading_calendar import future_sessions, matches_target, verified_session
from .config import DATA_DIR, DB_PATH
from .kronos_service import kronos_service
from .market_data import KNOWN_SYMBOL_NAMES, fetch_daily_ohlcv, fetch_global_markets, parse_symbol
from .rd_agent_service import DEEPSEEK_API_URL, _extract_json_obj, _read_deepseek_key
from .sentiment_service import _recent_trade_date_str, ensure_fresh_sentiment, get_latest_sentiment, sentiment_is_fresh
from .evolution_versions import record_change

CST = timezone(timedelta(hours=8))

EXPERT_KEYS = (
    "price_kronos",
    "capital_flow",
    "sentiment_cycle",
    "global_macro",
    "policy_rumor",
)

EXPERT_LABELS_ZH: dict[str, str] = {
    "price_kronos": "量价/Kronos",
    "capital_flow": "资金增量",
    "sentiment_cycle": "情绪周期",
    "global_macro": "外围宏观",
    "policy_rumor": "政策小作文",
}
WEIGHT_COLS = tuple(f"w_{k}" for k in EXPERT_KEYS)
PRIOR_WEIGHTS = {
    "price_kronos": 0.30,
    "capital_flow": 0.20,
    "sentiment_cycle": 0.18,
    "global_macro": 0.12,
    "policy_rumor": 0.20,
}

DEFAULT_HALF_LIFE = {
    "macro_policy": 7.0,
    "industry_catalyst": 4.0,
    "rumor_xiaozuowen": 1.5,
}

_POS_KEYWORDS = ("利好", "降准", "降息", "突破", "回购", "增持", "大涨", "补贴", "超预期", "支持", "改革", "井喷")
_NEG_KEYWORDS = ("利空", "减持", "暴跌", "制裁", "收紧", "下调", "问询", "亏损", "爆雷", "加息", "不及预期", "限制")


def _connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def init_meta_db() -> None:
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
            CREATE TABLE IF NOT EXISTS meta_weights_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                updated_at TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                w_price_kronos REAL NOT NULL,
                w_capital_flow REAL NOT NULL,
                w_sentiment_cycle REAL NOT NULL,
                w_global_macro REAL NOT NULL,
                w_policy_rumor REAL NOT NULL,
                bias_correction REAL NOT NULL DEFAULT 0.0,
                rumor_reliability REAL NOT NULL DEFAULT 0.85,
                learning_rate REAL NOT NULL DEFAULT 0.22,
                settled_samples INTEGER NOT NULL DEFAULT 0,
                cumulative_hit_rate REAL,
                mae_pct REAL,
                note TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS meta_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                event_date TEXT NOT NULL,
                symbol_scope TEXT NOT NULL DEFAULT 'MARKET',
                event_type TEXT NOT NULL,
                title TEXT NOT NULL,
                raw_text TEXT NOT NULL,
                score REAL NOT NULL,
                confidence REAL NOT NULL DEFAULT 0.7,
                half_life_days REAL NOT NULL DEFAULT 4.0,
                ai_reasoning TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS meta_forecasts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                symbol TEXT NOT NULL,
                name TEXT NOT NULL,
                base_date TEXT NOT NULL,
                base_close REAL NOT NULL,
                horizon_days INTEGER NOT NULL,
                target_date TEXT NOT NULL,
                x_price_kronos REAL NOT NULL,
                x_capital_flow REAL NOT NULL,
                x_sentiment_cycle REAL NOT NULL,
                x_global_macro REAL NOT NULL,
                x_policy_rumor REAL NOT NULL,
                weights_json TEXT NOT NULL,
                composite_score REAL NOT NULL,
                predicted_return_pct REAL NOT NULL,
                up_probability REAL NOT NULL,
                direction TEXT NOT NULL,
                regime TEXT NOT NULL,
                feature_snapshot_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                actual_date TEXT,
                actual_close REAL,
                actual_return_pct REAL,
                residual_pct REAL,
                hit INTEGER,
                lesson_note TEXT,
                evolved_at TEXT
            )
            """
        )
        cols = {r[1] for r in conn.execute("PRAGMA table_info(meta_forecasts)").fetchall()}
        if "settlement_base" not in cols:
            conn.execute("ALTER TABLE meta_forecasts ADD COLUMN settlement_base REAL")
        if "settlement_basis" not in cols:
            conn.execute("ALTER TABLE meta_forecasts ADD COLUMN settlement_basis TEXT")
        if "settlement_override" not in cols:
            conn.execute("ALTER TABLE meta_forecasts ADD COLUMN settlement_override INTEGER DEFAULT 0")
        if "lesson_note" not in cols:
            conn.execute("ALTER TABLE meta_forecasts ADD COLUMN lesson_note TEXT")
        seeded = conn.execute("SELECT value FROM app_meta WHERE key = 'meta_seeded'").fetchone()
        if not seeded:
            cnt = conn.execute("SELECT COUNT(*) FROM meta_weights_history").fetchone()[0]
            if cnt == 0:
                now_cst = datetime.now(CST)
                conn.execute(
                    """
                    INSERT INTO meta_weights_history (
                        updated_at, trade_date, w_price_kronos, w_capital_flow,
                        w_sentiment_cycle, w_global_macro, w_policy_rumor,
                        bias_correction, rumor_reliability, learning_rate,
                        settled_samples, cumulative_hit_rate, mae_pct, note
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0.0, 0.85, 0.22, 0, NULL, NULL, ?)
                    """,
                    (
                        now_cst.isoformat(timespec="seconds"),
                        now_cst.strftime("%Y-%m-%d"),
                        PRIOR_WEIGHTS["price_kronos"],
                        PRIOR_WEIGHTS["capital_flow"],
                        PRIOR_WEIGHTS["sentiment_cycle"],
                        PRIOR_WEIGHTS["global_macro"],
                        PRIOR_WEIGHTS["policy_rumor"],
                        "初始先验权重（冷启动：量价Kronos 30% + 资金 20% + 情绪 18% + 外围 12% + 政策小作文 20%）",
                    ),
                )
            conn.execute("INSERT OR REPLACE INTO app_meta (key, value) VALUES ('meta_seeded', '1')")
        conn.commit()


def _latest_weight_row(conn: sqlite3.Connection) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM meta_weights_history ORDER BY id DESC LIMIT 1").fetchone()
    if row:
        return dict(row)
    return {
        "w_price_kronos": PRIOR_WEIGHTS["price_kronos"],
        "w_capital_flow": PRIOR_WEIGHTS["capital_flow"],
        "w_sentiment_cycle": PRIOR_WEIGHTS["sentiment_cycle"],
        "w_global_macro": PRIOR_WEIGHTS["global_macro"],
        "w_policy_rumor": PRIOR_WEIGHTS["policy_rumor"],
        "bias_correction": 0.0,
        "rumor_reliability": 0.85,
        "learning_rate": 0.22,
        "settled_samples": 0,
        "cumulative_hit_rate": None,
        "mae_pct": None,
    }


def _heuristic_title(raw_text: str, event_type: str) -> str:
    cleaned = re.sub(r"\s+", " ", (raw_text or "")).strip()
    if cleaned:
        first_clause = re.split(r"[。！？!?；;\n]", cleaned)[0].strip()
        if len(first_clause) >= 4:
            return first_clause[:22] + ("…" if len(first_clause) > 22 else "")
        return cleaned[:22] + ("…" if len(cleaned) > 22 else "")
    return {
        "macro_policy": "宏观政策催化信号",
        "industry_catalyst": "行业利好催化信号",
        "rumor_xiaozuowen": "市场传闻小作文信号",
    }.get(event_type, "市场政策催化信号")


def _heuristic_event_score(title: str, raw_text: str, event_type: str) -> tuple[float, float, float, str, str]:
    blob = f"{title} {raw_text}"
    pos = sum(1 for kw in _POS_KEYWORDS if kw in blob)
    neg = sum(1 for kw in _NEG_KEYWORDS if kw in blob)
    raw_score = (pos - neg) * 0.28
    score = round(max(-0.95, min(0.95, raw_score if raw_score != 0 else 0.15)), 3)
    conf = 0.55 if event_type == "rumor_xiaozuowen" else 0.72
    hl = DEFAULT_HALF_LIFE.get(event_type, 4.0)
    reason = f"关键词启发式解析（利多词 {pos} / 利空词 {neg}），半衰期 {hl} 天"
    final_title = title.strip() or _heuristic_title(raw_text, event_type)
    return score, conf, hl, reason, final_title


def _ai_score_event(title: str, raw_text: str, event_type: str) -> tuple[float, float, float, str, str]:
    clean_title = title.strip()
    try:
        api_key = _read_deepseek_key()
        title_line = f"原标题：{clean_title}" if clean_title else "标题：（未填写，请根据正文自动提炼 10~22 字精炼中文新闻标题）"
        prompt = (
            f"请把下面这条 A 股事件/会议政策/市场传闻转化为量化交易打分 JSON。\n"
            f"事件类型：{event_type}（macro_policy=宏观重磅会议政策, industry_catalyst=行业催化, rumor_xiaozuowen=传闻小作文）\n"
            f"{title_line}\n内容：{raw_text[:1200]}\n"
            f"仅返回严格 JSON 对象，字段：\n"
            f'- "title": 10~22字精炼中文新闻标题（若原标题为空则根据正文自动提炼总结；若已有标题则保留）\n'
            f'- "score": float，范围 [-1.0, 1.0]，正值利多、负值利空\n'
            f'- "confidence": float，范围 [0.2, 1.0]，传闻/小作文可信度应更低\n'
            f'- "half_life_days": float，市场消化半衰期天数（小作文 1~2，行业催化 3~5，重磅政策 5~10）\n'
            f'- "reasoning": 一句简洁中文逻辑'
        )
        from .autonomy import bounded
        resp = httpx.post(
            DEEPSEEK_API_URL,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json=bounded({
                "model": "deepseek-chat",
                "messages": [{"role": "user", "content": prompt}],
                "response_format": {"type": "json_object"},
                "temperature": 0.2,
            }),
            timeout=18.0,
        )
        resp.raise_for_status()
        parsed = _extract_json_obj(resp.json()["choices"][0]["message"]["content"])
        score = round(max(-1.0, min(1.0, float(parsed.get("score", 0.0)))), 3)
        conf = round(max(0.2, min(1.0, float(parsed.get("confidence", 0.65)))), 3)
        hl = round(max(0.5, min(15.0, float(parsed.get("half_life_days", DEFAULT_HALF_LIFE.get(event_type, 4.0))))), 2)
        reason = str(parsed.get("reasoning") or "DeepSeek 结构化事件评估").strip()
        ai_title = str(parsed.get("title") or "").strip()[:60]
        final_title = clean_title or ai_title or _heuristic_title(raw_text, event_type)
        return score, conf, hl, reason, final_title
    except Exception:
        return _heuristic_event_score(clean_title, raw_text, event_type)


def add_meta_event(
    *,
    title: str = "",
    raw_text: str = "",
    event_type: str = "industry_catalyst",
    symbol_scope: str = "MARKET",
    event_date: str | None = None,
    score: float | None = None,
    confidence: float | None = None,
    half_life_days: float | None = None,
    use_ai: bool = True,
) -> dict[str, Any]:
    init_meta_db()
    if event_type not in DEFAULT_HALF_LIFE:
        raise ValueError(f"不支持的事件类型: {event_type}")

    clean_title = (title or "").strip()
    clean_text = (raw_text or "").strip()
    if len(clean_title) < 2 and len(clean_text) < 2:
        raise ValueError("请至少填写事件标题或粘贴会议/政策/小作文正文（标题留空将由 AI 自动总结）")

    scope = symbol_scope.strip().upper() or "MARKET"
    if scope != "MARKET":
        try:
            scope = parse_symbol(scope).canonical_key
        except Exception:
            pass

    now_cst = datetime.now(CST)
    ev_date = (event_date or now_cst.strftime("%Y-%m-%d")).strip()

    if score is None:
        if use_ai:
            s_val, c_val, hl_val, reason, final_title = _ai_score_event(clean_title, clean_text, event_type)
        else:
            s_val, c_val, hl_val, reason, final_title = _heuristic_event_score(clean_title, clean_text, event_type)
    else:
        s_val = round(max(-1.0, min(1.0, float(score))), 3)
        c_val = round(max(0.2, min(1.0, float(confidence if confidence is not None else 0.75))), 3)
        hl_val = round(max(0.5, min(15.0, float(half_life_days if half_life_days is not None else DEFAULT_HALF_LIFE[event_type]))), 2)
        reason = "人工定量录入"
        final_title = clean_title or _heuristic_title(clean_text, event_type)

    if confidence is not None:
        c_val = round(max(0.2, min(1.0, float(confidence))), 3)
    if half_life_days is not None:
        hl_val = round(max(0.5, min(15.0, float(half_life_days))), 2)

    with _connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO meta_events (
                created_at, event_date, symbol_scope, event_type, title, raw_text,
                score, confidence, half_life_days, ai_reasoning
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now_cst.isoformat(timespec="seconds"),
                ev_date,
                scope,
                event_type,
                final_title.strip(),
                clean_text or final_title.strip(),
                s_val,
                c_val,
                hl_val,
                reason,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM meta_events WHERE id = ?", (cur.lastrowid,)).fetchone()
    return dict(row) if row else {}


def list_meta_events(limit: int = 30) -> list[dict[str, Any]]:
    init_meta_db()
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM meta_events ORDER BY id DESC LIMIT ?", (max(1, min(limit, 100)),)
        ).fetchall()
    return [dict(r) for r in rows]


def delete_meta_event(event_id: int) -> dict[str, Any]:
    init_meta_db()
    with _connect() as conn:
        cur = conn.execute("DELETE FROM meta_events WHERE id = ?", (event_id,))
        conn.commit()
    return {"removed": bool(cur.rowcount), "id": event_id}


def compute_decayed_event_signal(
    canonical_key: str, as_of_date: str, rumor_reliability: float = 0.85
) -> tuple[float, list[dict[str, Any]]]:
    init_meta_db()
    as_of_ts = pd.Timestamp(as_of_date)
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT * FROM meta_events
            WHERE event_date <= ? AND (symbol_scope = 'MARKET' OR symbol_scope = ?)
            ORDER BY id DESC LIMIT 60
            """,
            (as_of_date, canonical_key),
        ).fetchall()

    weighted_sum = 0.0
    details: list[dict[str, Any]] = []
    for r in rows:
        ev_ts = pd.Timestamp(r["event_date"])
        age_days = max(0.0, float((as_of_ts - ev_ts).days))
        if age_days > 21.0:
            continue
        hl = max(0.5, float(r["half_life_days"]))
        decay = 2.0 ** (-age_days / hl)
        scope_mul = 1.15 if r["symbol_scope"] == canonical_key else 0.85
        rel_mul = float(rumor_reliability) if r["event_type"] == "rumor_xiaozuowen" else 1.0
        contrib = float(r["score"]) * float(r["confidence"]) * decay * scope_mul * rel_mul
        weighted_sum += contrib
        details.append(
            {
                "id": r["id"],
                "title": r["title"],
                "event_type": r["event_type"],
                "decay": round(decay, 3),
                "contrib": round(contrib, 4),
            }
        )
    return round(math.tanh(weighted_sum), 4), details


def _compute_price_kronos_and_flow(
    canonical_key: str, df: pd.DataFrame, use_kronos: bool, horizon_days: int
) -> tuple[float, float, dict[str, Any]]:
    closes = df["close"].astype(float)
    vols = df["volume"].astype(float)
    last_c = float(closes.iloc[-1])
    prev_c = float(closes.iloc[-2]) if len(closes) >= 2 else last_c
    ret_1d = (last_c / prev_c - 1.0) * 100.0 if prev_c > 0 else 0.0
    ret_5d = (last_c / float(closes.iloc[-6]) - 1.0) * 100.0 if len(closes) >= 6 else ret_1d

    ma5 = float(closes.iloc[-5:].mean()) if len(closes) >= 5 else last_c
    ma20 = float(closes.iloc[-20:].mean()) if len(closes) >= 20 else last_c
    ma_bias = (ma5 / ma20 - 1.0) * 100.0 if ma20 > 0 else 0.0

    # RSI(14) mean-reversion/momentum blend
    delta = closes.diff().dropna()
    gains = delta.clip(lower=0).iloc[-14:]
    losses = (-delta.clip(upper=0)).iloc[-14:]
    avg_g = float(gains.mean()) if not gains.empty else 0.0
    avg_l = float(losses.mean()) if not losses.empty else 0.0
    rsi14 = 100.0 - (100.0 / (1.0 + avg_g / avg_l)) if avg_l > 0 else (75.0 if avg_g > 0 else 50.0)
    tech_sig = math.tanh(ma_bias / 4.5) * 0.55 + math.tanh((50.0 - rsi14) / 22.0) * 0.45

    kronos_info: dict[str, Any] = {"used": False}
    if use_kronos:
        try:
            kf = kronos_service.forecast(canonical_key, pred_len=horizon_days, lookback=120, sample_count=16)
            if kf.get("fallback_bar") or kf.get("last_date") != str(df["date"].iloc[-1])[:10]:
                raise ValueError("Kronos 行情日期不一致或已降级")
            k_ret = float(kf.get("expected_return_pct", 0.0))
            k_prob = float(kf.get("up_probability", 0.5))
            k_sig = math.tanh(k_ret / 3.5) * 0.6 + ((k_prob - 0.5) * 2.0) * 0.4
            x_price = round(max(-1.0, min(1.0, 0.65 * k_sig + 0.35 * tech_sig)), 4)
            kronos_info = {"used": True, "expected_return_pct": k_ret, "up_probability": k_prob,
                           "model": kf.get("model"), "last_date": kf["last_date"]}
        except Exception as exc:
            x_price = round(max(-1.0, min(1.0, tech_sig)), 4)
            kronos_info = {"used": False, "error": str(exc)}
    else:
        x_price = round(max(-1.0, min(1.0, tech_sig)), 4)

    # Stock capital flow proxy: signed volume ratio + 5-day volume-weighted direction
    vol_ma5 = float(vols.iloc[-6:-1].mean()) if len(vols) >= 6 else float(vols.mean() or 1.0)
    vol_ratio = float(vols.iloc[-1]) / vol_ma5 if vol_ma5 > 0 else 1.0
    signed_vol = math.tanh((vol_ratio - 1.0) * 1.6) * (1.0 if ret_1d >= 0 else -1.0)
    stock_flow_sig = 0.6 * signed_vol + 0.4 * math.tanh(ret_5d / 6.0)
    return x_price, round(max(-1.0, min(1.0, stock_flow_sig)), 4), {
        "ret_1d_pct": round(ret_1d, 2),
        "ret_5d_pct": round(ret_5d, 2),
        "rsi14": round(rsi14, 1),
        "vol_ratio": round(vol_ratio, 2),
        "kronos": kronos_info,
    }


def _compute_global_macro_signal() -> tuple[float, dict[str, Any]]:
    try:
        mkts = fetch_global_markets()
        by_sym = {m["symbol"]: float(m["change_pct"]) for m in mkts}
        required = {"^IXIC", "3033.HK", "^TNX", "CNY=X"}
        missing = sorted(k for k in required if not math.isfinite(by_sym.get(k, math.nan)))
        if len(missing) == len(required):
            raise ValueError("外围信号全部缺失")
        for key in missing:
            by_sym[key] = 0.0
        nas = by_sym.get("^IXIC", 0.0)
        hktech = by_sym.get("3033.HK", 0.0)
        tnx = by_sym.get("^TNX", 0.0)
        cnh = by_sym.get("CNY=X", 0.0)
        raw = 0.40 * math.tanh(hktech / 2.2) + 0.35 * math.tanh(nas / 2.0) - 0.15 * math.tanh(tnx / 3.0) - 0.10 * math.tanh(cnh / 0.8)
        return round(max(-1.0, min(1.0, raw)), 4), {"missing": missing, "nasdaq_pct": nas, "hktech_pct": hktech, "us10y_pct": tnx, "cny_pct": cnh}
    except Exception as exc:
        return 0.0, {"error": str(exc)}


def _next_business_date(base_date: str, horizon_days: int) -> str:
    dates = future_sessions(base_date, max(1, horizon_days), verified=True)
    return dates[-1].strftime("%Y-%m-%d")


def _ensure_meta_prerequisites(
    symbol: str | None = None,
    *,
    include_events: bool = True,
) -> list[str]:
    """Automatically ensure sentiment & daily news events are fresh before Meta-Alpha steps."""
    steps: list[str] = []
    try:
        _lat, was_refreshed, msg = ensure_fresh_sentiment(max_intraday_age_s=300.0)
        if was_refreshed:
            steps.append(msg)
    except Exception:
        pass

    if include_events:
        try:
            expected_td = _recent_trade_date_str()
            with _connect() as conn:
                ev_cnt = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM meta_events WHERE event_date >= ?",
                        (expected_td,),
                    ).fetchone()[0]
                )
            if ev_cnt == 0:
                ev_res = auto_fetch_meta_events(symbol=symbol)
                added = int(ev_res.get("added_count") or 0)
                if added > 0:
                    steps.append(f"已自动搜集今日政策/快讯（{added}条高信号入库）")
        except Exception:
            pass
    return steps


def run_meta_predict(
    symbol: str,
    horizon_days: int = 1,
    use_kronos: bool = True,
    overrides: dict[str, Any] | None = None,
    auto_prereq: bool = True,
    required_base_date: str | None = None,
    macro_snapshot: tuple | None = None,
) -> dict[str, Any]:
    init_meta_db()
    ov = overrides or {}
    prereq_steps: list[str] = []
    if auto_prereq and not ov:
        prereq_steps = _ensure_meta_prerequisites(symbol=symbol, include_events=True)
    parsed = parse_symbol(symbol)
    dec = 3 if parsed.is_etf else 2
    all_x_overridden = all(f"x_{k}" in ov for k in EXPERT_KEYS)
    if all_x_overridden and "base_date" in ov and "base_close" in ov:
        name = str(ov.get("name") or KNOWN_SYMBOL_NAMES.get(parsed.code) or parsed.code)
        df = pd.DataFrame()
        base_date = str(ov["base_date"])
        base_close = round(float(ov["base_close"]), dec)
    else:
        parsed, name, df = fetch_daily_ohlcv(symbol, lookback_days=150)
        base_date = str(ov.get("base_date") or pd.Timestamp(df["date"].iloc[-1]).strftime("%Y-%m-%d"))
        base_close = round(float(ov.get("base_close") or df["close"].iloc[-1]), dec)
    horizon = max(1, min(int(horizon_days), 20))
    if not math.isfinite(base_close) or base_close <= 0 or df.attrs.get("fallback_bar"):
        raise ValueError("基准收盘价无效或行情为降级数据")
    from .market_quality import require_uncontested
    require_uncontested(parsed.canonical_key, str(base_date))
    if required_base_date and (ov or base_date != required_base_date or
                               datetime.now(CST).date().isoformat() != required_base_date or
                               datetime.now(CST).strftime("%H:%M") < "15:10"):
        raise ValueError(f"需要 {required_base_date} 的真实收盘日线")
    target_date = str(ov.get("target_date") or _next_business_date(base_date, horizon))

    with _connect() as conn:
        w_row = _latest_weight_row(conn)

    weights = {k: float(w_row[f"w_{k}"]) for k in EXPERT_KEYS}
    bias_corr = float(w_row.get("bias_correction") or 0.0)
    rumor_rel = float(w_row.get("rumor_reliability") or 0.85)

    # 1 & 2. Price/Kronos + Stock Capital Flow
    if "x_price_kronos" in ov and ("x_capital_flow" in ov or df.empty):
        x_pk = float(ov["x_price_kronos"])
        stock_flow = float(ov.get("x_capital_flow", 0.0))
        tech_meta: dict[str, Any] = {"source": "override"}
    else:
        x_pk, stock_flow, tech_meta = _compute_price_kronos_and_flow(
            parsed.canonical_key, df, use_kronos=bool(use_kronos and "x_price_kronos" not in ov), horizon_days=horizon
        )
        if "x_price_kronos" in ov:
            x_pk = float(ov["x_price_kronos"])

    if required_base_date and use_kronos and not tech_meta.get("kronos", {}).get("used"):
        raise ValueError("本地 Kronos 不可用，保留缺口以便重试")
    # 2b & 3. Market Sentiment & Market Turnover Flow
    if "x_capital_flow" in ov and "x_sentiment_cycle" in ov:
        x_flow = float(ov["x_capital_flow"])
        x_sent = float(ov["x_sentiment_cycle"])
        sent_latest = {"cycle_stage": ov.get("cycle_stage", "离线模拟"), "sentiment_score": 50.0, "turnover_ma5_ratio": 1.0}
    else:
        sent_latest = get_latest_sentiment(limit_days=3).get("latest") or {}
        mkt_flow = float(sent_latest.get("capital_flow_score") or 0.0)
        x_flow = round(max(-1.0, min(1.0, float(ov.get("x_capital_flow", 0.55 * stock_flow + 0.45 * mkt_flow)))), 4)
        x_sent = round(max(-1.0, min(1.0, float(ov.get("x_sentiment_cycle", sent_latest.get("sentiment_norm_score") or 0.0)))), 4)

    if required_base_date and not sentiment_is_fresh(sent_latest, required_base_date):
        raise ValueError("收盘情绪未通过当日对账")
    # 4. Global Macro
    if "x_global_macro" in ov:
        x_glob = float(ov["x_global_macro"])
        glob_meta: dict[str, Any] = {"source": "override"}
    else:
        x_glob, glob_meta = macro_snapshot or _compute_global_macro_signal()

    if required_base_date and (glob_meta.get("error") or glob_meta.get("missing")):
        raise ValueError("外围行情不可用，保留缺口以便重试")
    # 5. Policy / Meetings / Xiaozuowen with half-life decay
    if "x_policy_rumor" in ov:
        x_ev = float(ov["x_policy_rumor"])
        ev_details: list[dict[str, Any]] = []
    else:
        x_ev, ev_details = compute_decayed_event_signal(parsed.canonical_key, base_date, rumor_reliability=rumor_rel)

    vec = {
        "price_kronos": round(max(-1.0, min(1.0, x_pk)), 4),
        "capital_flow": round(max(-1.0, min(1.0, x_flow)), 4),
        "sentiment_cycle": round(max(-1.0, min(1.0, x_sent)), 4),
        "global_macro": round(max(-1.0, min(1.0, x_glob)), 4),
        "policy_rumor": round(max(-1.0, min(1.0, x_ev)), 4),
    }

    composite = max(-1.0, min(1.0, sum(weights[k] * vec[k] for k in EXPERT_KEYS)))
    horizon_scale = 2.2 * math.sqrt(horizon)
    pred_ret_pct = round(composite * horizon_scale + bias_corr, 2)
    up_prob = round(1.0 / (1.0 + math.exp(-2.2 * (composite + bias_corr / max(1.0, horizon_scale)))), 4)
    direction = "bullish" if pred_ret_pct > 0.35 else ("bearish" if pred_ret_pct < -0.35 else "neutral")

    # Classify current market regime
    cycle_stage = str(sent_latest.get("cycle_stage") or "修复启动")
    if abs(vec["policy_rumor"]) >= 0.35:
        regime = "政策与事件催化"
    elif cycle_stage in ("情绪高潮", "退潮分歧"):
        regime = f"{cycle_stage}防回撤"
    elif float(sent_latest.get("turnover_ma5_ratio") or 1.0) >= 1.08:
        regime = "放量趋势行情"
    else:
        regime = "缩量震荡行情"

    snapshot = {
        "weight_version": w_row["id"],
        "daily": bool(required_base_date),
        "sentiment_fetched_at": sent_latest.get("fetched_at"),
        "override": bool(ov),
        "tech": tech_meta,
        "sentiment": {
            "cycle_stage": cycle_stage,
            "sentiment_score": sent_latest.get("sentiment_score"),
            "turnover_ma5_ratio": sent_latest.get("turnover_ma5_ratio"),
        },
        "global": glob_meta,
        "active_events": ev_details,
        "bias_correction": bias_corr,
        "rumor_reliability": rumor_rel,
    }

    now_iso = datetime.now(CST).isoformat(timespec="seconds")
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if _latest_weight_row(conn)["id"] != w_row["id"]:
            raise ValueError("计算期间权重已更新，请重试")
        if not ov:
            existing = conn.execute("""
                SELECT * FROM meta_forecasts WHERE symbol=? AND base_date=? AND horizon_days=?
                AND COALESCE(json_extract(feature_snapshot_json,'$.override'),0)=0
                AND (json_extract(feature_snapshot_json,'$.daily')=1 OR created_at >= base_date || 'T15:10')
                ORDER BY id LIMIT 1
            """, (parsed.canonical_key, base_date, horizon)).fetchone()
            if existing:
                return {**dict(existing), "already_frozen": True}
        cur = conn.execute(
            """
            INSERT INTO meta_forecasts (
                created_at, symbol, name, base_date, base_close, horizon_days, target_date,
                x_price_kronos, x_capital_flow, x_sentiment_cycle, x_global_macro, x_policy_rumor,
                weights_json, composite_score, predicted_return_pct, up_probability,
                direction, regime, feature_snapshot_json, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')
            """,
            (
                now_iso,
                parsed.canonical_key,
                name,
                base_date,
                base_close,
                horizon,
                target_date,
                vec["price_kronos"],
                vec["capital_flow"],
                vec["sentiment_cycle"],
                vec["global_macro"],
                vec["policy_rumor"],
                json.dumps(weights),
                round(composite, 4),
                pred_ret_pct,
                up_prob,
                direction,
                regime,
                json.dumps(snapshot, ensure_ascii=False),
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM meta_forecasts WHERE id = ?", (cur.lastrowid,)).fetchone()
    out = dict(row) if row else {}
    if prereq_steps:
        out["prereq_steps"] = prereq_steps
    return out


def evolve_meta_weights(
    price_overrides: dict[str, float] | None = None,
    force_settle_ids: list[int] | None = None,
    auto_prereq: bool = True,
    *, weekend_day=None,
) -> dict[str, Any]:
    if weekend_day:
        from . import weekend
        weekend.guard(weekend_day)
        if price_overrides or force_settle_ids or auto_prereq:
            raise ValueError("周末只允许按原始到期行情结算")
    init_meta_db()
    overrides = price_overrides or {}
    force_ids = set(force_settle_ids or [])
    prereq_steps: list[str] = []
    if auto_prereq and not overrides:
        try:
            _, was_refreshed, s_msg = ensure_fresh_sentiment(max_intraday_age_s=300.0)
            if was_refreshed:
                prereq_steps.append(s_msg)
        except Exception:
            pass

    now_cst = datetime.now(CST)
    today_str = now_cst.strftime("%Y-%m-%d")
    hhmm = now_cst.strftime("%H:%M")

    with _connect() as conn:
        pending_rows = conn.execute(
            "SELECT * FROM meta_forecasts WHERE status = 'pending' ORDER BY target_date ASC, id ASC"
        ).fetchall()
        cur_state = _latest_weight_row(conn)
        if weekend_day and conn.execute(
            "SELECT 1 FROM meta_forecasts WHERE status='settled' AND (actual_date>? OR target_date>?) LIMIT 1",
            (weekend_day, weekend_day)
        ).fetchone():
            raise ValueError("五维权重包含后续交易日结果")

    weights = {k: float(cur_state[f"w_{k}"]) for k in EXPERT_KEYS}
    bias_corr = float(cur_state.get("bias_correction") or 0.0)
    rumor_rel = float(cur_state.get("rumor_reliability") or 0.85)
    eta = float(cur_state.get("learning_rate") or 0.22)

    settled_items: list[dict[str, Any]] = []
    skipped_count = 0
    price_cache: dict[str, pd.DataFrame] = {}
    updates = []
    due_count = 0

    for row in pending_rows:
        fid = int(row["id"])
        sym = row["symbol"]
        t_date = row["target_date"]
        if weekend_day and t_date > weekend_day:
            continue
        is_forced = fid in force_ids

        if not is_forced:
            if t_date > today_str or (t_date == today_str and hhmm < "15:10"):
                skipped_count += 1
                continue

        due_count += 1
        if not is_forced and not matches_target(row["base_date"],row["horizon_days"],t_date):
            skipped_count += 1
            continue
        if sym in overrides:
            actual_date = today_str if is_forced else t_date
            actual_close = float(overrides[sym])
            base_close, basis = float(row["base_close"]), "override"
        else:
            if weekend_day:
                try:
                    weekend.prepare(row, weekend_day, price_cache)
                except Exception:
                    skipped_count += 1
                    continue
            if sym not in price_cache:
                try:
                    _, _, df = fetch_daily_ohlcv(sym, lookback_days=90)
                    df["date_str"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
                    price_cache[sym] = df
                except Exception:
                    skipped_count += 1
                    continue
            df = price_cache[sym]
            cand = df[df["date_str"] >= t_date]
            if cand.empty and not overrides:
                try:
                    _, _, df_fresh = fetch_daily_ohlcv(sym, lookback_days=90, force_refresh=True)
                    df_fresh["date_str"] = pd.to_datetime(df_fresh["date"]).dt.strftime("%Y-%m-%d")
                    price_cache[sym] = df_fresh
                    df = df_fresh
                    cand = df[df["date_str"] >= t_date]
                except Exception:
                    pass
            if cand.empty or df.attrs.get("fallback_bar"):
                skipped_count += 1
                continue
            actual_row = cand.iloc[0]
            actual_date = str(actual_row["date_str"])
            if not verified_session(pd.Timestamp(actual_date).date()):
                skipped_count += 1
                continue
            if actual_date > today_str or (actual_date == today_str and hhmm < "15:10"):
                skipped_count += 1
                continue
            try:
                base_close, actual_close, basis = settlement_prices(row, df, actual_date)
            except ValueError:
                skipped_count += 1
                continue

        if not all(math.isfinite(v) and v > 0 for v in (base_close, actual_close)):
            skipped_count += 1
            continue
        actual_ret_pct = round((actual_close / base_close - 1.0) * 100.0, 2)
        pred_ret_pct = float(row["predicted_return_pct"])
        residual_pct = round(actual_ret_pct - pred_ret_pct, 2)
        direction = row["direction"]
        if direction == "bullish":
            hit = 1 if actual_ret_pct > 0 else 0
        elif direction == "bearish":
            hit = 1 if actual_ret_pct < 0 else 0
        else:
            hit = 1 if abs(actual_ret_pct) <= 2.0 else 0

        # Multiplicative Weights (Hedge) evolution step across the 5 experts
        target_signal = math.tanh(actual_ret_pct / (3.0 * math.sqrt(max(1, int(row["horizon_days"])))))
        raw_new: dict[str, float] = {}
        losses: dict[str, float] = {}
        for k in EXPERT_KEYS:
            xk = float(row[f"x_{k}"])
            loss = (xk - target_signal) ** 2
            losses[k] = loss
            raw_new[k] = weights[k] * math.exp(-eta * loss)

        worst_k = max(EXPERT_KEYS, key=lambda k: losses[k])
        best_k = min(EXPERT_KEYS, key=lambda k: losses[k])

        # Normalize with 5% minimum exploration floor so no expert dies permanently
        tot = sum(raw_new.values()) or 1.0
        floor = 0.05
        scaled = {k: floor + (1.0 - floor * len(EXPERT_KEYS)) * (raw_new[k] / tot) for k in EXPERT_KEYS}
        norm_sum = sum(scaled.values())
        weights = {k: round(scaled[k] / norm_sum, 4) for k in EXPERT_KEYS}
        # Ensure exact sum 1.0000 by adjusting the largest weight
        top_k = max(EXPERT_KEYS, key=lambda k: weights[k])
        weights[top_k] = round(weights[top_k] + (1.0 - sum(weights.values())), 4)

        # EMA bias calibration (correct systematic optimism/pessimism)
        bias_corr = round(max(-2.5, min(2.5, 0.85 * bias_corr + 0.15 * residual_pct)), 3)

        # Update rumor/policy credibility factor when event signal was active
        ev_sig = float(row["x_policy_rumor"])
        if abs(ev_sig) > 0.15:
            aligned = (ev_sig * actual_ret_pct) > 0
            rumor_rel = round(max(0.35, min(1.35, rumor_rel + (0.04 if aligned else -0.06))), 3)

        if hit == 0:
            lesson_note = (
                f"方向失误（预期{pred_ret_pct:+.2f}% vs 实际{actual_ret_pct:+.2f}%）：最大误导源为「{EXPERT_LABELS_ZH[worst_k]}」"
                f"（信号{float(row[f'x_{worst_k}']):+.2f}），已自动下调权重并累计偏差校准 {bias_corr:+.2f}%；"
                f"「{EXPERT_LABELS_ZH[best_k]}」相对最准。"
            )
        elif abs(residual_pct) > 1.5:
            lesson_note = (
                f"方向命中但幅度偏差较大（残差{residual_pct:+.2f}%）：「{EXPERT_LABELS_ZH[best_k]}」贡献最佳，"
                f"已按平方误差收敛「{EXPERT_LABELS_ZH[worst_k]}」权重。"
            )
        else:
            lesson_note = (
                f"精准命中（残差{residual_pct:+.2f}%）：「{EXPERT_LABELS_ZH[best_k]}」预判最准，已上调其权重。"
            )

        updates.append((actual_date, actual_close, actual_ret_pct, residual_pct, hit, lesson_note,
                        now_cst.isoformat(timespec="seconds"), int(is_forced or sym in overrides), base_close, basis, fid))
        settled_items.append(
            {
                "id": fid,
                "symbol": sym,
                "actual_return_pct": actual_ret_pct,
                "hit": hit,
                "lesson_note": lesson_note,
            }
        )

    new_weight_record = None
    if settled_items:
        with _connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if weekend_day:
                weekend.guard(weekend_day)
            if _latest_weight_row(conn)["id"] != cur_state["id"]:
                raise ValueError("五维权重已变化，请重新结算")
            updated = conn.executemany("""
                UPDATE meta_forecasts SET status='settled', actual_date=?, actual_close=?,
                    actual_return_pct=?, residual_pct=?, hit=?, lesson_note=?, evolved_at=?,
                    settlement_override=?, settlement_base=?, settlement_basis=?
                WHERE id=? AND status='pending'
            """, updates)
            if updated.rowcount != len(updates):
                raise ValueError("预测已被其他任务结算，本批取消")
            stats = conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(AVG(hit), 0.0) * 100.0 AS wr, COALESCE(AVG(ABS(residual_pct)), 0.0) AS mae FROM meta_forecasts WHERE status = 'settled'"
            ).fetchone()
            n_settled = int(stats["n"])
            wr = round(float(stats["wr"]), 2)
            mae = round(float(stats["mae"]), 2)
            note = (
                f"完成 {len(settled_items)} 笔残差学习：累计胜率 {wr}% · MAE {mae}% · "
                f"偏差校准 {bias_corr:+.2f}% · 传闻信用度 {rumor_rel}"
            )
            cur = conn.execute(
                """
                INSERT INTO meta_weights_history (
                    updated_at, trade_date, w_price_kronos, w_capital_flow,
                    w_sentiment_cycle, w_global_macro, w_policy_rumor,
                    bias_correction, rumor_reliability, learning_rate,
                    settled_samples, cumulative_hit_rate, mae_pct, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now_cst.isoformat(timespec="seconds"),
                    weekend_day or today_str,
                    weights["price_kronos"],
                    weights["capital_flow"],
                    weights["sentiment_cycle"],
                    weights["global_macro"],
                    weights["policy_rumor"],
                    bias_corr,
                    rumor_rel,
                    eta,
                    n_settled,
                    wr,
                    mae,
                    note,
                ),
            )
            record_change(conn, "weights", 0, "五维权重", cur_state["id"], cur.lastrowid, note)
            conn.commit()
            w_row = conn.execute("SELECT * FROM meta_weights_history WHERE id = ?", (cur.lastrowid,)).fetchone()
            new_weight_record = dict(w_row) if w_row else None

    if auto_prereq and not overrides:
        try:
            from .review_db import settle_due_predictions

            rev_res = settle_due_predictions()
            rev_cnt = int(rev_res.get("settled_count") or 0)
            if rev_cnt > 0:
                prereq_steps.append(f"已联动结算复盘台账（{rev_cnt}条）")
        except Exception:
            pass

    return {
        "evolved_count": len(settled_items),
        "unresolved_count": due_count - len(settled_items),
        "skipped_count": skipped_count,
        "settled": settled_items,
        "current_weights": new_weight_record or cur_state,
        "prereq_steps": prereq_steps,
    }


def export_a800_dataset() -> dict[str, Any]:
    init_meta_db()
    export_dir = DATA_DIR / "exports"
    export_dir.mkdir(parents=True, exist_ok=True)
    with _connect() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM meta_forecasts ORDER BY id ASC").fetchall()]

    df = pd.DataFrame(rows)
    csv_path = export_dir / "meta_alpha_a800_dataset.csv"
    df.to_csv(csv_path, index=False, encoding="utf-8-sig")

    parquet_path = export_dir / "meta_alpha_a800_dataset.parquet"
    parquet_ok = False
    parquet_msg = ""
    try:
        df.to_parquet(parquet_path, index=False)
        parquet_ok = True
    except Exception as exc:
        parquet_msg = str(exc)

    return {
        "row_count": len(rows),
        "settled_count": sum(1 for r in rows if r.get("status") == "settled"),
        "csv_path": str(csv_path),
        "parquet_path": str(parquet_path) if parquet_ok else None,
        "parquet_note": "Parquet + CSV 已就绪，可直接传至 A800 (80GB) 训练" if parquet_ok else f"CSV 已就绪（Parquet 需 pyarrow: {parquet_msg}）",
    }


def get_meta_overview() -> dict[str, Any]:
    init_meta_db()
    with _connect() as conn:
        w_hist = [
            dict(r)
            for r in conn.execute("SELECT * FROM (SELECT * FROM meta_weights_history ORDER BY id DESC LIMIT 60) ORDER BY id").fetchall()
        ]
        forecasts = [
            dict(r)
            for r in conn.execute("SELECT * FROM meta_forecasts ORDER BY id DESC LIMIT 30").fetchall()
        ]
        events = [
            dict(r)
            for r in conn.execute("SELECT * FROM meta_events ORDER BY id DESC LIMIT 30").fetchall()
        ]
        next_due = conn.execute(
            "SELECT MIN(target_date) FROM meta_forecasts WHERE status = 'pending'"
        ).fetchone()[0]
        all_settled_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT target_date, hit, residual_pct FROM meta_forecasts WHERE status = 'settled' ORDER BY target_date ASC, id ASC"
            ).fetchall()
        ]

    # Build daily & cumulative accuracy progression for evolution tracking chart
    daily_buckets: dict[str, list[dict[str, Any]]] = {}
    for sr in all_settled_rows:
        td = str(sr.get("target_date") or "")[:10]
        if td:
            daily_buckets.setdefault(td, []).append(sr)

    daily_accuracy_series: list[dict[str, Any]] = []
    cum_n = 0
    cum_hits = 0
    for td in sorted(daily_buckets.keys()):
        grp = daily_buckets[td]
        n = len(grp)
        h = sum(1 for x in grp if int(x.get("hit") or 0) == 1)
        m = n - h
        cum_n += n
        cum_hits += h
        res_vals = [abs(float(x["residual_pct"])) for x in grp if x.get("residual_pct") is not None]
        avg_abs_res = round(sum(res_vals) / len(res_vals), 2) if res_vals else None
        daily_accuracy_series.append(
            {
                "date": td,
                "settled": n,
                "hits": h,
                "misses": m,
                "daily_hit_rate_pct": round((h / n) * 100.0, 2) if n else 0.0,
                "cumulative_hit_rate_pct": round((cum_hits / cum_n) * 100.0, 2) if cum_n else 0.0,
                "avg_abs_residual_pct": avg_abs_res,
            }
        )

    def _agg_meta_period(rows_list: list[dict[str, Any]]) -> dict[str, Any] | None:
        if not rows_list:
            return None
        n = len(rows_list)
        h = sum(1 for x in rows_list if int(x.get("hit") or 0) == 1)
        res_vals = [abs(float(x["residual_pct"])) for x in rows_list if x.get("residual_pct") is not None]
        return {
            "settled": n,
            "hits": h,
            "misses": n - h,
            "win_rate_pct": round((h / n) * 100.0, 2),
            "avg_abs_residual_pct": round(sum(res_vals) / len(res_vals), 2) if res_vals else None,
        }

    latest_day_entry = daily_accuracy_series[-1] if daily_accuracy_series else None
    week_metrics = None
    if daily_accuracy_series:
        latest_dt_str = daily_accuracy_series[-1]["date"]
        week_cutoff = (datetime.strptime(latest_dt_str, "%Y-%m-%d").date() - timedelta(days=6)).isoformat()
        week_rows = [r for r in all_settled_rows if str(r.get("target_date") or "")[:10] >= week_cutoff]
        week_metrics = _agg_meta_period(week_rows)
        if week_metrics:
            week_metrics["start_date"] = week_cutoff
            week_metrics["end_date"] = latest_dt_str
    all_metrics = _agg_meta_period(all_settled_rows)
    multi_sample_days = [d for d in daily_accuracy_series if int(d.get("settled") or 0) >= 3]
    baseline_day = multi_sample_days[0] if len(multi_sample_days) >= 2 else (daily_accuracy_series[0] if len(daily_accuracy_series) >= 2 else None)
    improvement_pct = (
        round(
            daily_accuracy_series[-1]["cumulative_hit_rate_pct"]
            - baseline_day["cumulative_hit_rate_pct"],
            2,
        )
        if baseline_day is not None and daily_accuracy_series[-1]["date"] != baseline_day["date"]
        else None
    )
    evolution_metrics = {
        "latest_day": latest_day_entry,
        "week": week_metrics,
        "all": all_metrics,
        "improvement_pct": improvement_pct,
        "daily_accuracy_series": daily_accuracy_series[-30:],
    }

    for fc in forecasts:
        if fc.get("status") != "settled":
            fc["hit_grade"] = "待进化"
        elif int(fc.get("hit") or 0) == 1:
            res_abs = abs(float(fc.get("residual_pct") or 0.0))
            fc["hit_grade"] = "精准命中" if res_abs <= 1.5 else "方向命中·幅度偏大"
        else:
            fc["hit_grade"] = "方向失误"

    recent_lessons = [
        {
            "id": fc["id"],
            "symbol": fc["symbol"],
            "name": fc["name"],
            "base_date": fc["base_date"],
            "target_date": fc["target_date"],
            "hit": fc["hit"],
            "hit_grade": fc["hit_grade"],
            "lesson_note": fc["lesson_note"],
        }
        for fc in forecasts
        if fc.get("status") == "settled" and fc.get("lesson_note")
    ][:8]

    latest_w = w_hist[-1] if w_hist else {}
    return {
        "latest_weights": latest_w,
        "weights_history": w_hist,
        "forecasts": forecasts,
        "events": events,
        "recent_lessons": recent_lessons,
        "next_due_date": next_due,
        "evolution_metrics": evolution_metrics,
    }


def run_meta_predict_watchlist(
    horizon_days: int = 1,
    use_kronos: bool = True,
    auto_prereq: bool = True,
    required_base_date: str | None = None,
    macro_snapshot=None,
    symbols: list[str] | None = None,
) -> dict[str, Any]:
    from .review_db import list_watchlist

    init_meta_db()
    prereq_steps: list[str] = []
    if auto_prereq:
        prereq_steps.extend(_ensure_meta_prerequisites(symbol=None, include_events=True))
        try:
            ev_res = evolve_meta_weights(auto_prereq=False)
            ev_cnt = int(ev_res.get("evolved_count") or 0)
            if ev_cnt > 0:
                prereq_steps.append(f"已自动先结算到期 5 维预测（{ev_cnt}条并更新进化权重）")
        except Exception:
            pass

    items = list_watchlist() if symbols is None else [{"canonical_key": s} for s in dict.fromkeys(symbols)]
    horizon = max(1, min(int(horizon_days or 1), 20))

    with _connect() as conn:
        pending_syms = {
            r["symbol"]
            for r in conn.execute(
                """SELECT symbol FROM meta_forecasts WHERE horizon_days=? AND
                   ((? IS NULL AND status='pending') OR
                    (base_date=? AND COALESCE(json_extract(feature_snapshot_json,'$.override'),0)=0
                     AND (json_extract(feature_snapshot_json,'$.daily')=1 OR created_at>=base_date || 'T15:10')))""",
                (horizon, required_base_date, required_base_date),
            ).fetchall()
        }

    created: list[dict[str, Any]] = []
    skipped = 0
    failed: list[dict[str, str]] = []
    for w in items:
        sym = w["canonical_key"]
        if sym in pending_syms:
            skipped += 1
            continue
        try:
            if macro_snapshot is None:
                macro_snapshot = _compute_global_macro_signal()
            rec = run_meta_predict(
                symbol=sym, macro_snapshot=macro_snapshot, horizon_days=horizon, use_kronos=use_kronos, auto_prereq=False,
                required_base_date=required_base_date,
            )
            if rec.get("already_frozen"):
                skipped += 1
                continue
            created.append(rec)
            pending_syms.add(sym)
        except Exception as exc:
            failed.append({"symbol": sym, "error": str(exc)})

    return {
        "created_count": len(created),
        "skipped_count": skipped,
        "failed_count": len(failed),
        "failed": failed,
        "items": created,
        "prereq_steps": prereq_steps,
        "overview": get_meta_overview(),
    }


_NOISE_PATTERNS: tuple[str, ...] = (
    "早评",
    "收评",
    "午评",
    "涨停复盘",
    "盘中异动",
    "龙虎榜",
    "大宗交易",
    "融资融券",
    "股价异动",
    "早盘速递",
    "午间公告",
    "资金净流入",
)

_CATALYST_KEYWORDS: tuple[str, ...] = (
    "国常会",
    "政治局",
    "央行",
    "证监会",
    "发改委",
    "工信部",
    "财政部",
    "降准",
    "降息",
    "补贴",
    "关税",
    "制裁",
    "限制",
    "突破",
    "订单",
    "中标",
    "涨价",
    "业绩",
    "预增",
    "预亏",
    "回购",
    "并购",
    "重组",
    "算力",
    "芯片",
    "光模块",
    "半导体",
    "人工智能",
    "小作文",
    "传闻",
    "回应",
    "万亿",
)


def _headline_bigrams(text: str) -> set[str]:
    clean = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", (text or "").lower())
    if len(clean) < 2:
        return {clean} if clean else set()
    return {clean[i : i + 2] for i in range(len(clean) - 1)}


def _headline_similarity(a: str, b: str) -> float:
    ba = _headline_bigrams(a)
    bb = _headline_bigrams(b)
    if not ba or not bb:
        return 0.0
    inter = len(ba & bb)
    union = len(ba | bb)
    return inter / union if union else 0.0


def _filter_and_rank_headlines(
    raw_headlines: list[str],
    existing_titles: set[str],
    sym_name: str = "",
    max_candidates: int = 16,
) -> list[str]:
    scored: list[tuple[float, str]] = []
    kept_texts: list[str] = []
    clean_sym = (sym_name or "").strip()

    for raw in raw_headlines:
        h = re.sub(r"\s+", " ", (raw or "")).strip()
        if len(h) < 6:
            continue
        if any(_headline_similarity(h, ex) >= 0.58 for ex in existing_titles):
            continue
        if any(_headline_similarity(h, kp) >= 0.58 for kp in kept_texts):
            continue

        s = 0.0
        for kw in _CATALYST_KEYWORDS:
            if kw in h:
                s += 1.2
        if clean_sym and clean_sym in h:
            s += 1.5
        for np_kw in _NOISE_PATTERNS:
            if np_kw in h:
                s -= 2.0

        kept_texts.append(h)
        scored.append((s, h))

    non_noise = [item for item in scored if item[0] >= -1.0]
    pool_list = non_noise if non_noise else scored
    pool_list.sort(key=lambda x: x[0], reverse=True)
    return [h for _, h in pool_list[:max_candidates]]


def _fetch_cls_direct_headlines() -> list[str]:
    titles: list[str] = []
    try:
        resp = httpx.get(
            "https://www.cls.cn/nodeapi/updateTelegraphList",
            params={"app": "CailianpressWeb", "os": "web", "sv": "7.7.5", "rn": "30"},
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0", "Referer": "https://www.cls.cn/telegraph"},
            timeout=4.5,
            trust_env=False,
        )
        resp.raise_for_status()
        roll = ((resp.json() or {}).get("data") or {}).get("roll_data") or []
        for item in roll:
            txt = str(item.get("title") or item.get("brief") or item.get("content") or "").strip()
            txt = re.sub(r"\s+", " ", txt)
            if len(txt) >= 6:
                titles.append(txt[:160])
    except Exception:
        pass
    return titles


def _fetch_sina_zhibo_headlines() -> list[str]:
    titles: list[str] = []
    try:
        resp = httpx.get(
            "https://zhibo.sina.com.cn/api/zhibo/feed",
            params={"page": "1", "page_size": "30", "zhibo_id": "152", "tag_id": "0", "dire": "f", "dpc": "1"},
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0", "Referer": "https://finance.sina.com.cn/7x24/"},
            timeout=4.5,
            trust_env=False,
        )
        resp.raise_for_status()
        items = ((((resp.json() or {}).get("result") or {}).get("data") or {}).get("feed") or {}).get("list") or []
        for item in items:
            raw = str(item.get("rich_text") or "")
            txt = re.sub(r"<[^>]+>", "", raw)
            txt = re.sub(r"\s+", " ", txt).strip()
            if len(txt) >= 6:
                titles.append(txt[:160])
    except Exception:
        pass
    return titles


def _fetch_em_news_direct_headlines() -> list[str]:
    titles: list[str] = []
    try:
        resp = httpx.get(
            "https://np-listapi.eastmoney.com/comm/web/getNewsByColumns",
            params={
                "client": "web",
                "biz": "web_news_col",
                "column": "350",
                "order": "1",
                "needInteractData": "0",
                "page_index": "1",
                "page_size": "30",
            },
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0", "Referer": "https://kuaixun.eastmoney.com/"},
            timeout=4.5,
            trust_env=False,
        )
        resp.raise_for_status()
        rows = ((resp.json() or {}).get("data") or {}).get("list") or []
        for item in rows:
            txt = str(item.get("title") or item.get("summary") or "").strip()
            txt = re.sub(r"\s+", " ", txt)
            if len(txt) >= 6:
                titles.append(txt[:160])
    except Exception:
        pass
    return titles


def _fetch_domestic_flash_headlines(sym_name: str = "") -> list[str]:
    titles: list[str] = []
    seen: set[str] = set()
    with ThreadPoolExecutor(max_workers=3) as pool:
        futs = [
            pool.submit(_fetch_cls_direct_headlines),
            pool.submit(_fetch_sina_zhibo_headlines),
            pool.submit(_fetch_em_news_direct_headlines),
        ]
        done, _ = wait_futures(futs, timeout=5.0)
        for f in done:
            try:
                for t in f.result() or []:
                    if t not in seen:
                        seen.add(t)
                        titles.append(t)
            except Exception:
                continue
        pool.shutdown(wait=False, cancel_futures=True)

    if not titles:
        try:
            import akshare as ak

            df = ak.stock_info_global_cls()
            if df is not None and not df.empty:
                title_col = next((c for c in ("标题", "title", "内容", "content") if c in df.columns), None)
                if title_col:
                    for val in df[title_col].head(15):
                        txt = str(val or "").strip()
                        if len(txt) >= 6 and txt not in seen:
                            seen.add(txt)
                            titles.append(txt[:160])
        except Exception:
            pass
    if not titles:
        try:
            import akshare as ak

            df_em = ak.stock_info_global_em()
            if df_em is not None and not df_em.empty:
                title_col = next((c for c in ("标题", "摘要", "内容") if c in df_em.columns), None)
                if title_col:
                    for val in df_em[title_col].head(15):
                        txt = str(val or "").strip()
                        if len(txt) >= 6 and txt not in seen:
                            seen.add(txt)
                            titles.append(txt[:160])
        except Exception:
            pass
    if sym_name:
        titles.sort(key=lambda t: (0 if sym_name in t else 1))
    return titles


def _fetch_google_rss_headlines(query: str) -> list[str]:
    encoded = urllib.parse.quote(query)
    url = f"https://news.google.com/rss/search?q={encoded}&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    try:
        resp = httpx.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0"},
            timeout=5.5,
            follow_redirects=True,
        )
        resp.raise_for_status()
        root = ET.fromstring(resp.text)
        titles: list[str] = []
        for item in root.findall("./channel/item")[:10]:
            t = item.findtext("title")
            if t and t.strip():
                titles.append(t.strip())
        return titles
    except Exception:
        return []


def _fetch_yahoo_news_headlines(yahoo_symbol: str | None) -> list[str]:
    if not yahoo_symbol:
        return []
    try:
        import yfinance as yf

        news = yf.Ticker(yahoo_symbol).news or []
        out: list[str] = []
        for n in news[:6]:
            title = (n.get("content") or {}).get("title") if isinstance(n.get("content"), dict) else n.get("title")
            if title:
                out.append(str(title).strip())
        return out
    except Exception:
        return []


def auto_fetch_meta_events(symbol: str | None = None, custom_query: str = "", *, use_ai: bool = True) -> dict[str, Any]:
    from .autonomy import bounded
    init_meta_db()
    parsed = None
    sym_name = ""
    if symbol and symbol.strip():
        try:
            parsed = parse_symbol(symbol)
            sym_name = KNOWN_SYMBOL_NAMES.get(parsed.code) or parsed.code
        except Exception:
            sym_name = symbol.strip()

    queries = [custom_query.strip() or "A股 政策 OR 会议 OR 利好 OR 证监会 OR 央行"]
    if sym_name:
        queries.append(f"{sym_name} A股 OR 公告 OR 利好 OR 传闻")
    elif not custom_query.strip():
        queries.append("A股 市场传闻 OR 小作文 OR 公司澄清")

    pool = ThreadPoolExecutor(max_workers=4)
    futs = [pool.submit(_fetch_domestic_flash_headlines, sym_name)]
    futs.extend(pool.submit(_fetch_google_rss_headlines, q) for q in queries)
    if parsed and parsed.yahoo_symbol:
        futs.append(pool.submit(_fetch_yahoo_news_headlines, parsed.yahoo_symbol))
    done, _ = wait_futures(futs, timeout=7.5)

    headlines: list[str] = []
    seen_h: set[str] = set()
    for f in done:
        try:
            for h in f.result() or []:
                if h not in seen_h:
                    seen_h.add(h)
                    headlines.append(h)
        except Exception:
            continue
    pool.shutdown(wait=False, cancel_futures=True)

    if not headlines:
        return {
            "fetched_headlines": 0,
            "filtered_headlines": 0,
            "added_count": 0,
            "events": [],
            "message": "暂未抓取到最新资讯（可能是网络限制或暂无新快讯），你也可手动粘贴文本投喂。",
            "overview": get_meta_overview(),
        }

    cutoff_date = (datetime.now(CST) - timedelta(days=3)).strftime("%Y-%m-%d")
    with _connect() as conn:
        existing_titles = {
            r["title"]
            for r in conn.execute("SELECT title FROM meta_events WHERE event_date >= ?", (cutoff_date,)).fetchall()
        }

    # Stage 2: Quantitative bigram dedup + catalyst/noise pre-filter
    filtered_headlines = _filter_and_rank_headlines(headlines, existing_titles, sym_name=sym_name, max_candidates=16)
    if not filtered_headlines:
        return {
            "fetched_headlines": len(headlines),
            "filtered_headlines": 0,
            "added_count": 0,
            "events": [],
            "message": f"已抓取 {len(headlines)} 条实时快讯，经去重与噪音过滤后暂无新增高信号事件（近3日已有重复事件不再重复入库）。",
            "overview": get_meta_overview(),
        }

    # Stage 3: DeepSeek materiality & novelty scoring gate
    extracted_items: list[dict[str, Any]] = []
    ai_used = False
    if use_ai:
        try:
            api_key = _read_deepseek_key()
            joined = "\n".join(f"{i+1}. {h}" for i, h in enumerate(filtered_headlines))
            scope_hint = parsed.canonical_key if parsed else "MARKET"
            prompt = (
                f"请作为专业量化事件筛选器，从以下已去重快讯中筛选 2~5 条对 A 股/当前关注标的({sym_name or '大盘'})"
                f"真正具备短期定价权与实质催化的高信号事件（自动剔除无实质影响的常规播报）。\n"
                f"新闻列表：\n{joined}\n\n"
                f"仅返回严格 JSON 对象：\n"
                f'{{"events": [{{"title": "10~22字精炼中文标题", "event_type": "macro_policy|industry_catalyst|rumor_xiaozuowen", '
                f'"symbol_scope": "MARKET 或 {scope_hint}", "materiality": 0.8, "novelty": 0.85, '
                f'"score": 0.45, "confidence": 0.75, "half_life_days": 4.0, "reasoning": "一句核心交易逻辑"}}]}}'
            )
            with httpx.Client(trust_env=False, timeout=20.0) as client:
                resp = client.post(
                    DEEPSEEK_API_URL,
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json=bounded({
                        "model": "deepseek-chat",
                        "messages": [{"role": "user", "content": prompt}],
                        "response_format": {"type": "json_object"},
                        "temperature": 0.2,
                    }),
                )
                resp.raise_for_status()
                parsed_json = _extract_json_obj(resp.json()["choices"][0]["message"]["content"])
                extracted_items = list(parsed_json.get("events") or [])
            ai_used = True
        except Exception:
            pass
    if not ai_used:
        for h in filtered_headlines[:4]:
            kind = "industry_catalyst"
            if any(token in h for token in ("传闻", "小作文", "网传", "据传", "传言", "澄清", "辟谣")):
                kind = "rumor_xiaozuowen"
            elif any(token in h for token in ("国常会", "央行", "证监会", "国务院", "政策", "财政部")):
                kind = "macro_policy"
            s_val, c_val, hl_val, reason, h_title = _heuristic_event_score("", h, kind)
            extracted_items.append(
                {
                    "title": h_title,
                    "raw_text": h,
                    "event_type": kind,
                    "symbol_scope": parsed.canonical_key if parsed else "MARKET",
                    "materiality": 0.7,
                    "novelty": 0.7,
                    "score": s_val,
                    "confidence": c_val,
                    "half_life_days": hl_val,
                    "reasoning": reason,
                }
            )

    added: list[dict[str, Any]] = []
    for item in extracted_items[:6]:
        t = str(item.get("title") or "").strip()[:120]
        mat = float(item.get("materiality", 0.7))
        sc = float(item.get("score", 0.0))
        if not t or mat < 0.45 or abs(sc) < 0.15:
            continue
        if any(_headline_similarity(t, ex) >= 0.62 for ex in existing_titles):
            continue
        existing_titles.add(t)
        ev_type = str(item.get("event_type") or "industry_catalyst")
        if ev_type not in DEFAULT_HALF_LIFE:
            ev_type = "industry_catalyst"
        scope = str(item.get("symbol_scope") or "MARKET").strip().upper()
        if scope not in ("MARKET",) and parsed:
            scope = parsed.canonical_key
        rec = add_meta_event(
            title=t,
            raw_text=str(item.get("raw_text") or item.get("reasoning") or t),
            event_type=ev_type,
            symbol_scope=scope,
            score=sc,
            confidence=float(item.get("confidence", 0.7)),
            half_life_days=float(item.get("half_life_days", DEFAULT_HALF_LIFE[ev_type])),
            use_ai=False,
        )
        added.append(rec)

    return {
        "fetched_headlines": len(headlines),
        "filtered_headlines": len(filtered_headlines),
        "added_count": len(added),
        "events": added,
        "ai_used": ai_used,
        "message": (
            f"资讯筛选完成，抓取 {len(headlines)} 条 → 去重降噪初筛 {len(filtered_headlines)} 条 → "
            f"筛选入库 {len(added)} 条高信号事件。"
        ),
        "overview": get_meta_overview(),
    }
