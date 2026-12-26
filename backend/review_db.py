from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

import pandas as pd

from .prediction_quality import quality_report
from .bar_quality import settlement_prices
from .trading_calendar import future_sessions, matches_target, verified_session
from .config import DATA_DIR, DB_PATH
from .market_data import KNOWN_SYMBOL_NAMES, fetch_daily_ohlcv, parse_symbol, resolve_chinese_name

CST = timezone(timedelta(hours=8))


class DuplicatePredictionError(ValueError):
    """Raised when locking a duplicate pending prediction for the same symbol and horizon."""


DEFAULT_WATCHLIST: list[tuple[str, str, str]] = [
    ("XSHG:600519", "600519", "贵州茅台"),
    ("XSHG:510300", "510300", "沪深300ETF"),
    ("XSHE:159915", "159915", "创业板ETF"),
    ("XSHG:588000", "588000", "科创50ETF"),
    ("XSHE:000001", "000001", "平安银行"),
    ("XSHE:300750", "300750", "宁德时代"),
]


@contextmanager
def _connect():
    """Own the connection here. Callers can also supply a borrowed transaction."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=15000")
        yield conn


def init_db(connection: sqlite3.Connection | None = None) -> None:
    with (connection if connection is not None else _connect()) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS predictions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                symbol TEXT NOT NULL,
                name TEXT,
                base_date TEXT NOT NULL,
                base_close REAL NOT NULL,
                horizon_days INTEGER NOT NULL,
                target_date TEXT NOT NULL,
                direction TEXT NOT NULL,
                expected_return_pct REAL,
                up_probability REAL,
                support_price REAL,
                resistance_price REAL,
                stop_loss_price REAL,
                confidence TEXT,
                source_engine TEXT NOT NULL,
                rationale TEXT NOT NULL,
                global_context_json TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                actual_date TEXT,
                actual_close REAL,
                actual_return_pct REAL,
                hit INTEGER,
                error_note TEXT,
                settled_at TEXT
            )
            """
        )
        columns = {row[1] for row in conn.execute("PRAGMA table_info(predictions)")}
        if "settlement_base" not in columns:
            conn.execute("ALTER TABLE predictions ADD COLUMN settlement_base REAL")
        if "settlement_basis" not in columns:
            conn.execute("ALTER TABLE predictions ADD COLUMN settlement_basis TEXT")
        if "batch_key" not in columns:
            conn.execute("ALTER TABLE predictions ADD COLUMN batch_key TEXT")
        if "sentiment_at_lock" not in columns:
            conn.execute("ALTER TABLE predictions ADD COLUMN sentiment_at_lock REAL")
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
            CREATE TABLE IF NOT EXISTS watchlist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                canonical_key TEXT NOT NULL UNIQUE,
                code TEXT NOT NULL,
                name TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        # Keep non-tradable collections out of every stock/ETF consumer,
        # including workflows which read the watchlist table directly.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS board_watchlist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                canonical_key TEXT NOT NULL UNIQUE,
                code TEXT NOT NULL,
                name TEXT NOT NULL,
                kind TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        seeded = conn.execute(
            "SELECT value FROM app_meta WHERE key = 'watchlist_seeded'"
        ).fetchone()
        if not seeded:
            now_iso = datetime.now(CST).isoformat(timespec="seconds")
            existing_count = conn.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0]
            if existing_count == 0:
                for canonical_key, code, name in DEFAULT_WATCHLIST:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO watchlist (canonical_key, code, name, created_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (canonical_key, code, name, now_iso),
                    )
            conn.execute(
                "INSERT OR REPLACE INTO app_meta (key, value) VALUES ('watchlist_seeded', '1')"
            )
        conn.commit()


def _next_business_date(base_date: str, horizon_days: int) -> str:
    dates = future_sessions(base_date, max(1, horizon_days), verified=True)
    return dates[-1].strftime("%Y-%m-%d")


def _engine_family(source_engine: str | None) -> str:
    s = str(source_engine or "").strip().lower()
    if s == "p16-deepseek":
        return "p16"
    if "tradingagents" in s or "trading_agents" in s:
        return "trading_agents"
    if "kronos" in s:
        return "kronos"
    return "manual"


def _engine_label(family: str) -> str:
    return {"kronos": "Kronos", "trading_agents": "AI研判", "p16": "综合研判", "manual": "手动"}.get(family, family)


def known_sentiment(conn: sqlite3.Connection, base_date: str, as_of: datetime) -> float | None:
    """Only use a reconciled observation already available at this prediction time."""
    try:
        row = conn.execute(
            "SELECT fetched_at, sentiment_score FROM market_sentiment_daily WHERE trade_date=? AND limits_reconciled=1",
            (base_date,),
        ).fetchone()
        if row and datetime.fromisoformat(row[0]) <= as_of and 0 <= float(row[1]) <= 100:
            return float(row[1])
    except (sqlite3.OperationalError, TypeError, ValueError):
        pass
    return None


def record_prediction(payload: dict[str, Any], *, batch_key: str | None = None) -> dict[str, Any]:
    init_db()
    with _connect() as conn:
        return _record_prediction(conn, payload, batch_key, datetime.now(CST).isoformat(timespec="seconds"))


def _record_prediction(conn, payload, batch_key, now_iso):
    parsed = parse_symbol(payload["symbol"])
    base_date = payload.get("base_date")
    base_close = payload.get("base_close")
    name = payload.get("name")

    if not base_date or base_close is None or not name:
        _, fetched_name, df = fetch_daily_ohlcv(parsed.canonical_key, lookback_days=30)
        if not base_date:
            base_date = pd.Timestamp(df["date"].iloc[-1]).strftime("%Y-%m-%d")
        if base_close is None:
            base_close = float(df["close"].iloc[-1])
        if not name:
            name = fetched_name

    from .market_quality import require_uncontested
    require_uncontested(parsed.canonical_key, str(base_date))
    horizon = int(payload.get("horizon_days") or 5)
    target_date = _next_business_date(base_date, horizon)
    if payload.get("target_date") and str(payload["target_date"]) != target_date:
        raise ValueError("预测目标日与已核实交易日历不一致")
    overwrite = bool(payload.get("overwrite", False))
    incoming_source = str(payload.get("source_engine") or "TradingAgents+Kronos")
    incoming_family = _engine_family(incoming_source)
    global_ctx = payload.get("global_context")
    global_json = json.dumps(global_ctx, ensure_ascii=False) if global_ctx is not None else None

    sentiment = known_sentiment(conn, base_date, datetime.fromisoformat(now_iso))
    pending_same = conn.execute(
        """
        SELECT id, base_date, target_date, horizon_days, source_engine
        FROM predictions
        WHERE status = 'pending'
          AND symbol = ?
          AND horizon_days = ?
          AND (base_date = ? OR target_date = ?)
        ORDER BY id DESC
        """,
        (parsed.canonical_key, horizon, base_date, target_date),
    ).fetchall()
    dup = next((r for r in pending_same if _engine_family(r["source_engine"]) == incoming_family), None)
    if dup:
        if not overwrite:
            raise DuplicatePredictionError(
                f"{name} ({parsed.canonical_key}) 已有同来源「{_engine_label(incoming_family)}」的待结算 {horizon} 天预测"
                f"（记录 #{dup['id']}，基准日 {dup['base_date']} → 目标日 {dup['target_date']}），"
                f"同一来源相同预测天数不可重复入库；不同来源（如 Kronos 与 AI 研判）可直接共存。"
            )
        updated_rationale = f"{payload['rationale']} [覆盖更新于 {now_iso[11:16]}]"
        conn.execute(
            """
            UPDATE predictions
            SET created_at = ?, name = ?, base_date = ?, base_close = ?, target_date = ?,
                direction = ?, expected_return_pct = ?, up_probability = ?, support_price = ?,
                resistance_price = ?, stop_loss_price = ?, confidence = ?, source_engine = ?,
                rationale = ?, global_context_json = ?, batch_key = ?, sentiment_at_lock = ?
            WHERE id = ?
            """,
            (
                now_iso,
                name,
                base_date,
                round(float(base_close), 3 if parsed.is_etf else 2),
                target_date,
                payload["direction"],
                payload.get("expected_return_pct"),
                payload.get("up_probability"),
                payload.get("support_price"),
                payload.get("resistance_price"),
                payload.get("stop_loss_price"),
                payload.get("confidence") or "medium",
                incoming_source,
                updated_rationale,
                global_json, batch_key, sentiment,
                dup["id"],
            ),
        )
        row = conn.execute("SELECT * FROM predictions WHERE id = ?", (dup["id"],)).fetchone()
        return {**(dict(row) if row else {}), "overwritten": True}
    cur = conn.execute(
        """
        INSERT INTO predictions (
            created_at, symbol, name, base_date, base_close, horizon_days, target_date,
            direction, expected_return_pct, up_probability, support_price, resistance_price,
            stop_loss_price, confidence, source_engine, rationale, global_context_json, batch_key, sentiment_at_lock, status
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')
        """,
        (
            now_iso,
            parsed.canonical_key,
            name,
            base_date,
            round(float(base_close), 3 if parsed.is_etf else 2),
            horizon,
            target_date,
            payload["direction"],
            payload.get("expected_return_pct"),
            payload.get("up_probability"),
            payload.get("support_price"),
            payload.get("resistance_price"),
            payload.get("stop_loss_price"),
            payload.get("confidence") or "medium",
            payload.get("source_engine") or "TradingAgents+Kronos",
            payload["rationale"],
            global_json, batch_key, sentiment,
        ),
    )
    row = conn.execute("SELECT * FROM predictions WHERE id = ?", (cur.lastrowid,)).fetchone()
    return dict(row) if row else {}


def record_agent_report(*, symbol, name, base_date, base_close, report_text, overwrite=False):
    """One transaction for all explicit horizons, including user-confirmed replacements."""
    import hashlib
    from .agent_card import parse_card
    from .trading_calendar import latest_session

    key = parse_symbol(symbol).canonical_key
    values = parse_card(report_text, key, base_date, base_close)
    now = datetime.now(CST)
    if base_date != str(latest_session(now)):
        raise ValueError("行情基准日已过期，请刷新后重新研判")
    batch = "ta135-" + hashlib.sha256(report_text.encode()).hexdigest()
    init_db()
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        previous = conn.execute(
            "SELECT id,horizon_days,target_date,expected_return_pct FROM predictions "
            "WHERE symbol=? AND base_date=? AND batch_key=? ORDER BY horizon_days",
            (key, base_date, batch),
        ).fetchall()
        if [r["horizon_days"] for r in previous] == list(values):
            return {"records": [dict(r) for r in previous], "reused": True}
        result = []
        for h, pct in values.items():
            direction = "bullish" if pct >= .4 else "bearish" if pct <= -.4 else "neutral"
            payload = dict(symbol=key, name=name or key, base_date=base_date, base_close=base_close,
                           horizon_days=h, expected_return_pct=pct, direction=direction,
                           rationale=f"TradingAgents 第 {h} 个交易日累计预期 {pct:+.3f}% · {report_text[:600]}",
                           source_engine="TradingAgents-AI", overwrite=overwrite)
            row = _record_prediction(conn, payload, batch, now.isoformat(timespec="seconds"))
            result.append({k: row[k] for k in ("id","horizon_days","target_date","expected_return_pct")})
        return {"records": result, "reused": False}


def _evaluate_hit(direction: str, actual_return_pct: float) -> tuple[int, str | None]:
    if direction == "bullish":
        hit = 1 if actual_return_pct > 0 else 0
        note = None if hit else f"看多失误：实际涨跌幅 {actual_return_pct:+.2f}%，需复盘当时支撑与外围风险"
        return hit, note
    if direction == "bearish":
        hit = 1 if actual_return_pct < 0 else 0
        note = None if hit else f"看空失误：实际涨跌幅 {actual_return_pct:+.2f}%，反弹超预期"
        return hit, note
    hit = 1 if abs(actual_return_pct) <= 1.0 else 0
    note = None if hit else f"震荡判断偏差：实际波动 {actual_return_pct:+.2f}% 超出 ±1% 区间"
    return hit, note


def settle_due_predictions(horizon_days: int | None = None, *, refresh_rules: bool = True, weekend_day=None) -> dict[str, Any]:
    init_db()
    now_cst = datetime.now(CST)
    today_str = now_cst.strftime("%Y-%m-%d")
    hhmm = now_cst.strftime("%H:%M")
    if weekend_day:
        from . import weekend
        weekend.guard(weekend_day)
    cutoff = weekend_day or today_str

    with _connect() as conn:
        if horizon_days is not None:
            pending = conn.execute(
                "SELECT * FROM predictions WHERE status = 'pending' AND target_date <= ? AND horizon_days = ? ORDER BY target_date ASC",
                (cutoff, int(horizon_days)),
            ).fetchall()
        else:
            pending = conn.execute(
                "SELECT * FROM predictions WHERE status = 'pending' AND target_date <= ? ORDER BY target_date ASC",
                (cutoff,),
            ).fetchall()

    settled_items: list[dict[str, Any]] = []
    skipped_items: list[dict[str, Any]] = []
    cache_bars: dict[str, pd.DataFrame] = {}

    for row in pending:
        sym = row["symbol"]
        target_date = row["target_date"]
        if not matches_target(row["base_date"],row["horizon_days"],target_date):
            skipped_items.append({"id":row["id"],"symbol":sym,"reason":"目标日与已核实日历不一致，保留原记录"})
            continue
        if target_date == today_str and hhmm < "15:10":
            skipped_items.append({"id": row["id"], "symbol": sym, "reason": "今日尚未收盘结算"})
            continue

        if weekend_day:
            try:
                weekend.prepare(row, weekend_day, cache_bars)
            except Exception as exc:
                skipped_items.append({"id": row["id"], "symbol": sym, "reason": str(exc)[:160]})
                continue
        if sym not in cache_bars:
            try:
                _, _, df = fetch_daily_ohlcv(sym, lookback_days=120)
                df["date_str"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
                cache_bars[sym] = df
            except Exception as exc:
                skipped_items.append({"id": row["id"], "symbol": sym, "reason": str(exc)})
                continue

        df = cache_bars[sym]
        candidates = df[df["date_str"] >= target_date]
        if candidates.empty and target_date <= today_str:
            try:
                _, _, df_fresh = fetch_daily_ohlcv(sym, lookback_days=120, force_refresh=True)
                df_fresh["date_str"] = pd.to_datetime(df_fresh["date"]).dt.strftime("%Y-%m-%d")
                cache_bars[sym] = df_fresh
                df = df_fresh
                candidates = df[df["date_str"] >= target_date]
            except Exception:
                pass
        if candidates.empty or df.attrs.get("fallback_bar"):
            skipped_items.append({"id": row["id"], "symbol": sym, "reason": f"尚无 >= {target_date} 的收盘数据"})
            continue

        actual_row = candidates.iloc[0]
        actual_date = str(actual_row["date_str"])
        if not verified_session(pd.Timestamp(actual_date).date()):
            skipped_items.append({"id":row["id"],"symbol":sym,"reason":"实际结算日未核实"})
            continue
        if actual_date > today_str or (actual_date == today_str and hhmm < "15:10"):
            skipped_items.append({"id": row["id"], "symbol": sym, "reason": "今日尚未收盘结算"})
            continue

        try:
            base_close, actual_close, basis = settlement_prices(row, df, actual_date)
        except ValueError as exc:
            skipped_items.append({"id": row["id"], "symbol": sym, "reason": str(exc)})
            continue
        actual_ret = round((actual_close / base_close - 1.0) * 100.0, 2)
        hit, error_note = _evaluate_hit(row["direction"], actual_ret)
        if weekend_day:
            weekend.guard(weekend_day)
        settled_at = datetime.now(CST).isoformat(timespec="seconds")

        with _connect() as conn:
            changed = conn.execute(
                """
                UPDATE predictions
                SET status = 'settled', actual_date = ?, actual_close = ?, actual_return_pct = ?,
                    hit = ?, error_note = ?, settled_at = ?, settlement_base = ?, settlement_basis = ?
                WHERE id = ? AND status = 'pending' AND created_at = ?
                """,
                (actual_date, actual_close, actual_ret, hit, error_note, settled_at, base_close, basis, row["id"], row["created_at"]),
            )
            conn.commit()
            if changed.rowcount != 1:
                continue
            updated = conn.execute("SELECT * FROM predictions WHERE id = ?", (row["id"],)).fetchone()
            if updated:
                settled_items.append(dict(updated))

    with _connect() as conn:
        if horizon_days is not None:
            pending_meta = conn.execute(
                "SELECT COUNT(*) AS cnt, MIN(target_date) AS next_due FROM predictions WHERE status = 'pending' AND horizon_days = ?",
                (int(horizon_days),),
            ).fetchone()
            settled_today_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM predictions WHERE status = 'settled' AND substr(settled_at, 1, 10) = ? AND horizon_days = ?",
                (today_str, int(horizon_days)),
            ).fetchone()
        else:
            pending_meta = conn.execute(
                "SELECT COUNT(*) AS cnt, MIN(target_date) AS next_due FROM predictions WHERE status = 'pending'"
            ).fetchone()
            settled_today_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM predictions WHERE status = 'settled' AND substr(settled_at, 1, 10) = ?",
                (today_str,),
            ).fetchone()
    next_due_date = pending_meta["next_due"] if pending_meta else None
    pending_total = int(pending_meta["cnt"]) if pending_meta else 0
    settled_today_count = int(settled_today_row["cnt"]) if settled_today_row else 0

    if settled_items and refresh_rules and not weekend_day:
        try:
            from .evolution_hub import refresh_statistical_rules

            refresh_statistical_rules()
        except Exception:
            pass

    try:
        from . import board_review
        board_stats = {"deferred": True} if weekend_day else board_review.settle(horizon_days)
    except Exception:
        # A board outage must not invalidate completed securities reviews.
        board_stats = {"error": "板块结算暂不可用，请稍后重试"}

    return {
        "boards": board_stats,
        "horizon_filter": horizon_days,
        "settled_count": len(settled_items),
        "settled_today_count": settled_today_count,
        "skipped_count": len(skipped_items),
        "pending_count": pending_total,
        "next_due_date": next_due_date,
        "settled": settled_items,
        "skipped": skipped_items,
    }


def _calc_engine_bucket(bucket_rows: list[dict[str, Any]], label: str) -> dict[str, Any]:
    settled = [r for r in bucket_rows if r["status"] == "settled"]
    pending = sum(1 for r in bucket_rows if r["status"] == "pending")
    hits = sum(1 for r in settled if r["hit"] == 1)
    win_rate = round(hits / len(settled) * 100.0, 2) if settled else None
    signed = [
        (-float(r["actual_return_pct"]) if r["direction"] == "bearish" else float(r["actual_return_pct"]))
        for r in settled
        if r["actual_return_pct"] is not None
    ]
    avg_ret = round(sum(signed) / len(signed), 2) if signed else None
    return {
        "label": label,
        "total": len(bucket_rows),
        "settled": len(settled),
        "hits": hits,
        "pending": pending,
        "win_rate_pct": win_rate,
        "avg_directional_return_pct": avg_ret,
    }


def get_review_summary(
    symbol: str | None = None,
    limit: int = 100,
    status: str | None = None,
    engine: str | None = None,
) -> dict[str, Any]:
    init_db()
    canonical = parse_symbol(symbol).canonical_key if symbol else None
    sym_where = "WHERE symbol = ?" if canonical else ""
    sym_params: tuple[Any, ...] = (canonical,) if canonical else ()
    safe_limit = max(1, min(int(limit), 500))
    engine_filter = engine if engine in ("kronos", "trading_agents", "p16", "manual") else None

    with _connect() as conn:
        all_sym_rows = [
            {**dict(r), "engine_family": _engine_family(r["source_engine"])}
            for r in conn.execute(
                f"SELECT * FROM predictions {sym_where} ORDER BY id DESC",
                sym_params,
            ).fetchall()
        ]

    engine_stats = {
        fam: _calc_engine_bucket(
            [r for r in all_sym_rows if r["engine_family"] == fam],
            _engine_label(fam),
        )
        for fam in ("trading_agents", "kronos", "p16", "manual")
    }

    scoped_rows = (
        [r for r in all_sym_rows if r["engine_family"] == engine_filter]
        if engine_filter
        else all_sym_rows
    )
    all_settled = [r for r in scoped_rows if r["status"] == "settled"]
    pending_count = sum(1 for r in scoped_rows if r["status"] == "pending")

    hits = sum(1 for r in all_settled if r["hit"] == 1)
    settled_count = len(all_settled)
    win_rate = round(hits / settled_count * 100.0, 2) if settled_count else None

    signed_returns = [
        (-float(r["actual_return_pct"]) if r["direction"] == "bearish" else float(r["actual_return_pct"]))
        for r in all_settled
        if r["actual_return_pct"] is not None
    ]
    avg_signed = round(sum(signed_returns) / len(signed_returns), 2) if signed_returns else None

    mistakes_all = sorted(
        (r for r in all_settled if r["hit"] == 0),
        key=lambda r: (str(r.get("settled_at") or r.get("target_date") or ""), int(r["id"])),
        reverse=True,
    )
    mistakes = [
        {
            "id": r["id"],
            "symbol": r["symbol"],
            "name": r["name"],
            "base_date": r["base_date"],
            "target_date": r["target_date"],
            "direction": r["direction"],
            "actual_return_pct": r["actual_return_pct"],
            "error_note": r["error_note"],
            "rationale": r["rationale"],
            "source_engine": r["source_engine"],
            "engine_family": r["engine_family"],
        }
        for r in mistakes_all[:30]
    ]

    filtered_records = (
        [r for r in scoped_rows if r["status"] == status]
        if status in ("settled", "pending")
        else scoped_rows
    )[:safe_limit]

    # Analytics: daily/week/all accuracy, daily trend series, status breakdown & horizon buckets
    settled_by_date: dict[str, list[dict[str, Any]]] = {}
    for r in all_settled:
        td = str(r.get("target_date") or "")[:10]
        if td:
            settled_by_date.setdefault(td, []).append(r)

    def _agg_review_bucket(rows_list: list[dict[str, Any]], label: str, pend_cnt: int = 0) -> dict[str, Any]:
        n = len(rows_list)
        h = sum(1 for x in rows_list if int(x.get("hit") or 0) == 1)
        m = n - h
        signed = [
            (-float(x["actual_return_pct"]) if x["direction"] == "bearish" else float(x["actual_return_pct"]))
            for x in rows_list
            if x.get("actual_return_pct") is not None
        ]
        return {
            "date_label": label,
            "settled": n,
            "hits": h,
            "misses": m,
            "pending": pend_cnt,
            "win_rate_pct": round((h / n) * 100.0, 2) if n else None,
            "avg_return_pct": round(sum(signed) / len(signed), 2) if signed else None,
        }

    daily_trend: list[dict[str, Any]] = []
    cum_n = 0
    cum_h = 0
    sorted_dates = sorted(settled_by_date.keys())
    for td in sorted_dates:
        grp = settled_by_date[td]
        b = _agg_review_bucket(grp, td)
        cum_n += b["settled"]
        cum_h += b["hits"]
        daily_trend.append(
            {
                "date": td,
                "settled": b["settled"],
                "hits": b["hits"],
                "misses": b["misses"],
                "win_rate_pct": b["win_rate_pct"] or 0.0,
                "cumulative_win_rate_pct": round((cum_h / cum_n) * 100.0, 2) if cum_n else 0.0,
                "avg_return_pct": b["avg_return_pct"] or 0.0,
            }
        )

    latest_td = sorted_dates[-1] if sorted_dates else None
    latest_day_stat = (
        _agg_review_bucket(
            settled_by_date[latest_td],
            latest_td,
            sum(1 for r in scoped_rows if r["status"] == "pending" and str(r.get("target_date") or "")[:10] == latest_td),
        )
        if latest_td
        else _agg_review_bucket([], "--", 0)
    )
    if latest_td:
        wk_cutoff = (datetime.strptime(latest_td[:10], "%Y-%m-%d") - timedelta(days=6)).strftime("%Y-%m-%d")
        wk_rows = [r for r in all_settled if str(r.get("target_date") or "")[:10] >= wk_cutoff]
        wk_pend = sum(
            1 for r in scoped_rows if r["status"] == "pending" and str(r.get("target_date") or "")[:10] >= wk_cutoff
        )
        week_stat = _agg_review_bucket(wk_rows, f"{wk_cutoff[5:]} ~ {latest_td[5:]}", wk_pend)
    else:
        week_stat = _agg_review_bucket([], "--", 0)
    all_stat = _agg_review_bucket(all_settled, "历史累计", pending_count)

    horizon_stats: list[dict[str, Any]] = []
    for h_key, h_lbl in ((1, "1天 (次日)"), (2, "2天"), (3, "3天"), (5, "5天"), ("other", "其他周期")):
        if h_key == "other":
            h_rows = [r for r in scoped_rows if int(r.get("horizon_days") or 0) not in (1, 2, 3, 5)]
        else:
            h_rows = [r for r in scoped_rows if int(r.get("horizon_days") or 0) == h_key]
        if not h_rows:
            continue
        h_settled = [r for r in h_rows if r["status"] == "settled"]
        h_hits = sum(1 for r in h_settled if int(r.get("hit") or 0) == 1)
        h_pend = sum(1 for r in h_rows if r["status"] == "pending")
        horizon_stats.append(
            {
                "horizon_days": h_key,
                "label": h_lbl,
                "settled": len(h_settled),
                "hits": h_hits,
                "misses": len(h_settled) - h_hits,
                "pending": h_pend,
                "win_rate_pct": round((h_hits / len(h_settled)) * 100.0, 2) if h_settled else None,
            }
        )

    analytics = {
        "period_stats": {
            "latest_day": latest_day_stat,
            "week": week_stat,
            "all": all_stat,
        },
        "daily_trend": daily_trend[-20:],
        "status_breakdown": {
            "hits": hits,
            "misses": settled_count - hits,
            "pending": pending_count,
        },
        "horizon_stats": horizon_stats,
        "quality": quality_report(all_settled, datetime.now(CST)),
    }

    return {
        "filter_symbol": canonical,
        "filter_status": status or "all",
        "filter_engine": engine_filter or "all",
        "total_listed": len(filtered_records),
        "total_records": len(scoped_rows),
        "settled_count": settled_count,
        "pending_count": pending_count,
        "hits": hits,
        "win_rate_pct": win_rate,
        "avg_directional_return_pct": avg_signed,
        "mistakes_total": len(mistakes_all),
        "mistakes": mistakes,
        "engine_stats": engine_stats,
        "analytics": analytics,
        "records": filtered_records,
    }


@contextmanager
def _watch_db():
    with _connect() as conn:
        init_db(conn)
        with conn:
            yield conn


def list_watchlist() -> list[dict[str, Any]]:
    with _watch_db() as conn:
        rows = conn.execute(
            "SELECT canonical_key, code, name, created_at FROM watchlist ORDER BY id ASC"
        ).fetchall()
    return [dict(r) for r in rows]


def list_board_watchlist() -> list[dict[str, Any]]:
    with _watch_db() as conn:
        rows = conn.execute("""
            SELECT canonical_key, code, name, kind, created_at
            FROM board_watchlist ORDER BY id DESC
        """).fetchall()
    return [dict(row, type="board") for row in rows]


def _board_code(symbol: str) -> str | None:
    raw = symbol.strip().upper()
    code = raw.removeprefix("TDX:")
    if re.fullmatch(r"88[01][0-9]{3}", code):
        return code
    if raw.startswith("TDX:"):
        raise ValueError("板块代码无效")
    return None


def _save_board(code: str) -> dict[str, Any]:
    from . import board_service
    # Saving does not depend on live member quotes or a working K-line source.
    entry = board_service._catalog().get("boards", {}).get(code)
    if not entry and code in board_service.FEATURED:
        name, kind = board_service.FEATURED[code][:2]
        entry = dict(name=name, kind=kind)
    if not entry:
        raise ValueError("未找到通达信板块，请刷新板块目录后重试")
    key = "TDX:" + code
    with _watch_db() as conn:
        conn.execute("""
            INSERT INTO board_watchlist (canonical_key, code, name, kind, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(canonical_key) DO UPDATE SET name=excluded.name, kind=excluded.kind
        """, (key, code, entry["name"], entry["kind"], datetime.now(CST).isoformat(timespec="seconds")))
        row = conn.execute("""
            SELECT canonical_key, code, name, kind, created_at
            FROM board_watchlist WHERE canonical_key=?
        """, (key,)).fetchone()
    return dict(row, type="board")


def add_watchlist_item(symbol: str, name: str | None = None) -> dict[str, Any]:
    code = _board_code(symbol)
    if code:
        return _save_board(code)
    parsed = parse_symbol(symbol)
    resolved_name = (name or "").strip() or KNOWN_SYMBOL_NAMES.get(parsed.code) or resolve_chinese_name(parsed)
    now_iso = datetime.now(CST).isoformat(timespec="seconds")
    with _watch_db() as conn:
        conn.execute(
            """
            INSERT INTO watchlist (canonical_key, code, name, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(canonical_key) DO UPDATE SET name = excluded.name
            """,
            (parsed.canonical_key, parsed.code, resolved_name, now_iso),
        )
        conn.commit()
        row = conn.execute(
            "SELECT canonical_key, code, name, created_at FROM watchlist WHERE canonical_key = ?",
            (parsed.canonical_key,),
        ).fetchone()
    return dict(row) if row else {
        "canonical_key": parsed.canonical_key,
        "code": parsed.code,
        "name": resolved_name,
        "created_at": now_iso,
    }


def remove_watchlist_item(symbol: str) -> dict[str, Any]:
    raw = symbol.strip()
    board = _board_code(raw)
    if board:
        key = "TDX:" + board
        with _watch_db() as conn:
            cur = conn.execute("DELETE FROM board_watchlist WHERE canonical_key = ?", (key,))
        return {"removed": bool(cur.rowcount), "canonical_key": key}
    try:
        parsed = parse_symbol(raw)
        key = parsed.canonical_key
        code = parsed.code
    except ValueError:
        key = raw.upper()
        code = raw
    with _watch_db() as conn:
        cur = conn.execute(
            "DELETE FROM watchlist WHERE canonical_key = ? OR (code = ? AND ?)",
            (key, code, ":" not in raw),
        )
        conn.commit()
    return {"removed": bool(cur.rowcount), "canonical_key": key}
