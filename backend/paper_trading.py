from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import logging
import math
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from .trading_calendar import held_sessions, verified_session as is_session
from .config import DATA_DIR, DB_PATH
from .market_data import KNOWN_SYMBOL_NAMES, fetch_daily_ohlcv, parse_symbol
from .performance import attribution, buy_amounts, roundtrip
from .forecast_exit import forecast_exit, reduced_today, sell_amounts
from . import portfolio_risk as portfolio
from .paper_gate import evaluate_paper_gate, valid_meta_gate
from .strategy_policy import (
    PortfolioPolicy,
    evaluate_holding_exit,
    get_regime_position_cap,
    map_sentiment_cycle_to_regime,
)

logger = logging.getLogger(__name__)
CST = timezone(timedelta(hours=8))


def _connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init_paper_db() -> None:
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
            CREATE TABLE IF NOT EXISTS paper_accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                initial_cash REAL NOT NULL,
                cash REAL NOT NULL,
                commission_rate REAL NOT NULL DEFAULT 0.00025,
                min_commission REAL NOT NULL DEFAULT 5.0,
                stamp_duty_rate REAL NOT NULL DEFAULT 0.0005,
                slippage_bps REAL NOT NULL DEFAULT 5.0,
                max_single_pct REAL NOT NULL DEFAULT 30.0,
                max_total_pct REAL NOT NULL DEFAULT 85.0,
                default_stop_loss_pct REAL NOT NULL DEFAULT 8.0,
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS paper_positions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL,
                canonical_key TEXT NOT NULL,
                code TEXT NOT NULL,
                name TEXT NOT NULL,
                total_qty INTEGER NOT NULL,
                available_qty INTEGER NOT NULL,
                locked_today_qty INTEGER NOT NULL DEFAULT 0,
                last_buy_date TEXT NOT NULL,
                avg_cost REAL NOT NULL,
                last_price REAL NOT NULL,
                peak_price REAL,
                stop_loss_price REAL,
                take_profit_price REAL,
                updated_at TEXT NOT NULL,
                UNIQUE(account_id, canonical_key)
            )
            """
        )
        pos_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(paper_positions)").fetchall()}
        if "peak_price" not in pos_cols:
            conn.execute("ALTER TABLE paper_positions ADD COLUMN peak_price REAL")
        conn.execute(
            "UPDATE paper_positions SET peak_price = MAX(avg_cost, last_price) WHERE peak_price IS NULL OR peak_price <= 0"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS paper_orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                canonical_key TEXT NOT NULL,
                name TEXT NOT NULL,
                side TEXT NOT NULL,
                qty INTEGER NOT NULL,
                ref_price REAL NOT NULL,
                fill_price REAL NOT NULL,
                gross_amount REAL NOT NULL,
                fee REAL NOT NULL,
                tax REAL NOT NULL,
                net_amount REAL NOT NULL,
                risk_status TEXT NOT NULL,
                risk_note TEXT,
                source TEXT NOT NULL DEFAULT 'manual',
                rationale TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS paper_nav_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL,
                nav_date TEXT NOT NULL,
                total_equity REAL NOT NULL,
                cash REAL NOT NULL,
                market_value REAL NOT NULL,
                total_return_pct REAL NOT NULL,
                max_drawdown_pct REAL NOT NULL,
                UNIQUE(account_id, nav_date)
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS paper_rebalance_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                dry_run INTEGER NOT NULL,
                model_type TEXT NOT NULL,
                pool_id TEXT NOT NULL,
                gate_json TEXT NOT NULL,
                plan_json TEXT NOT NULL,
                result_json TEXT
            )
            """
        )
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(paper_accounts)")}
        for field, default in (("max_industry_pct", 30), ("drawdown_pause_pct", 10), ("target_vol_pct", 18),
                               ("max_roundtrip_bps", 35)):
            if field not in columns:
                conn.execute(f"ALTER TABLE paper_accounts ADD COLUMN {field} REAL NOT NULL DEFAULT {default}")
        if "peak_equity" not in {r[1] for r in conn.execute("PRAGMA table_info(paper_nav_history)")}:
            conn.execute("ALTER TABLE paper_nav_history ADD COLUMN peak_equity REAL")
        seeded = conn.execute("SELECT value FROM app_meta WHERE key = 'paper_seeded'").fetchone()
        if not seeded:
            cnt = conn.execute("SELECT COUNT(*) FROM paper_accounts").fetchone()[0]
            now_cst = datetime.now(CST)
            if cnt == 0:
                cur = conn.execute(
                    """
                    INSERT INTO paper_accounts (
                        name, initial_cash, cash, commission_rate, min_commission,
                        stamp_duty_rate, slippage_bps, max_single_pct, max_total_pct,
                        default_stop_loss_pct, status, created_at
                    ) VALUES (?, 1000000.0, 1000000.0, 0.00025, 5.0, 0.0005, 5.0, 30.0, 85.0, 8.0, 'active', ?)
                    """,
                    ("A股 T+1 模拟主账户", now_cst.isoformat(timespec="seconds")),
                )
                acc_id = cur.lastrowid
                conn.execute(
                    """
                    INSERT OR IGNORE INTO paper_nav_history (
                        account_id, nav_date, total_equity, cash, market_value, total_return_pct, max_drawdown_pct
                    ) VALUES (?, ?, 1000000.0, 1000000.0, 0.0, 0.0, 0.0)
                    """,
                    (acc_id, now_cst.strftime("%Y-%m-%d")),
                )
            conn.execute("INSERT OR REPLACE INTO app_meta (key, value) VALUES ('paper_seeded', '1')")
        for code, cn_name in KNOWN_SYMBOL_NAMES.items():
            conn.execute("UPDATE paper_positions SET name = ? WHERE code = ? AND (name = code OR name = '')", (cn_name, code))
            conn.execute("UPDATE paper_orders SET name = ? WHERE canonical_key LIKE ? AND (name = ? OR name = '')", (cn_name, f"%:{code}", code))
        conn.commit()


def _today_cst() -> tuple[str, str]:
    now_cst = datetime.now(CST)
    return now_cst.strftime("%Y-%m-%d"), now_cst.isoformat(timespec="seconds")


def _roll_t1_unlock(conn: sqlite3.Connection, account_id: int, today_str: str) -> None:
    if not is_session(datetime.fromisoformat(today_str).date()):
        return
    need_unlock = conn.execute(
        """
        SELECT 1 FROM paper_positions
        WHERE account_id = ? AND last_buy_date < ? AND (available_qty != total_qty OR locked_today_qty != 0)
        LIMIT 1
        """,
        (account_id, today_str),
    ).fetchone()
    if need_unlock:
        conn.execute(
            """
            UPDATE paper_positions
            SET available_qty = total_qty,
                locked_today_qty = 0
            WHERE account_id = ? AND last_buy_date < ? AND (available_qty != total_qty OR locked_today_qty != 0)
            """,
            (account_id, today_str),
        )


def _record_nav_point(
    conn: sqlite3.Connection, account_id: int, nav_date: str
) -> dict[str, Any]:
    acc = conn.execute("SELECT * FROM paper_accounts WHERE id = ?", (account_id,)).fetchone()
    if not acc:
        raise ValueError(f"模拟盘账户不存在: {account_id}")
    pos_rows = conn.execute(
        "SELECT total_qty, last_price FROM paper_positions WHERE account_id = ?", (account_id,)
    ).fetchall()
    market_val = sum(float(r["total_qty"]) * float(r["last_price"]) for r in pos_rows)
    cash = float(acc["cash"])
    equity = round(cash + market_val, 2)
    initial = float(acc["initial_cash"]) or 1.0
    total_ret_pct = round((equity / initial - 1.0) * 100.0, 2)

    prev_peaks = conn.execute(
        "SELECT COALESCE(MAX(COALESCE(peak_equity,total_equity)), ?) FROM paper_nav_history WHERE account_id = ? AND nav_date <= ?",
        (initial, account_id, nav_date),
    ).fetchone()[0]
    peak = max(float(prev_peaks or initial), equity, initial)
    dd_pct = round(((equity / peak) - 1.0) * 100.0, 2) if peak > 0 else 0.0

    cash_r = round(cash, 2)
    mv_r = round(market_val, 2)
    existing_nav = conn.execute(
        """
        SELECT total_equity, cash, market_value, total_return_pct, max_drawdown_pct
        FROM paper_nav_history WHERE account_id = ? AND nav_date = ?
        """,
        (account_id, nav_date),
    ).fetchone()
    if not existing_nav or (
        round(float(existing_nav["total_equity"]), 2),
        round(float(existing_nav["cash"]), 2),
        round(float(existing_nav["market_value"]), 2),
        round(float(existing_nav["total_return_pct"]), 2),
        round(float(existing_nav["max_drawdown_pct"]), 2),
    ) != (equity, cash_r, mv_r, total_ret_pct, dd_pct):
        conn.execute(
            """
            INSERT INTO paper_nav_history (
                account_id, nav_date, total_equity, cash, market_value, total_return_pct, max_drawdown_pct, peak_equity
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id, nav_date) DO UPDATE SET
                total_equity = excluded.total_equity,
                cash = excluded.cash,
                market_value = excluded.market_value,
                total_return_pct = excluded.total_return_pct,
                peak_equity = excluded.peak_equity, max_drawdown_pct = excluded.max_drawdown_pct
            """,
            (account_id, nav_date, equity, cash_r, mv_r, total_ret_pct, dd_pct, peak),
        )
    return {
        "total_equity": equity,
        "cash": cash_r,
        "market_value": mv_r,
        "total_return_pct": total_ret_pct,
        "max_drawdown_pct": dd_pct, "peak_equity": peak,
    }


def list_paper_accounts() -> list[dict[str, Any]]:
    init_paper_db()
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM paper_accounts ORDER BY id ASC").fetchall()
    return [dict(r) for r in rows]


def create_paper_account(name: str, initial_cash: float = 1_000_000.0) -> dict[str, Any]:
    init_paper_db()
    clean_name = name.strip() or f"模拟账户 {datetime.now(CST).strftime('%m-%d %H:%M')}"
    cash = max(10_000.0, float(initial_cash))
    today_str, now_iso = _today_cst()
    with _connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO paper_accounts (
                name, initial_cash, cash, commission_rate, min_commission,
                stamp_duty_rate, slippage_bps, max_single_pct, max_total_pct,
                default_stop_loss_pct, status, created_at
            ) VALUES (?, ?, ?, 0.00025, 5.0, 0.0005, 5.0, 30.0, 85.0, 8.0, 'active', ?)
            """,
            (clean_name, cash, cash, now_iso),
        )
        acc_id = int(cur.lastrowid)
        conn.execute(
            """
            INSERT INTO paper_nav_history (
                account_id, nav_date, total_equity, cash, market_value, total_return_pct, max_drawdown_pct
            ) VALUES (?, ?, ?, ?, 0.0, 0.0, 0.0)
            """,
            (acc_id, today_str, cash, cash),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM paper_accounts WHERE id = ?", (acc_id,)).fetchone()
    return dict(row) if row else {}


def update_account_risk(account_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    init_paper_db()
    bounds = {"max_single_pct": (5, 100), "max_total_pct": (10, 100), "default_stop_loss_pct": (1, 30),
              "max_industry_pct": (5, 100), "drawdown_pause_pct": (2, 50), "target_vol_pct": (5, 60),
              "max_roundtrip_bps": (10, 200)}
    updates = {k: float(payload[k]) for k in bounds if payload.get(k) is not None}
    if not updates or any(not bounds[k][0] <= v <= bounds[k][1] for k, v in updates.items()):
        raise ValueError("风控参数超出范围或为空")
    with _connect() as conn:
        assignments = ", ".join(f"{k}=?" for k in updates)
        cur = conn.execute(f"UPDATE paper_accounts SET {assignments} WHERE id=?", (*updates.values(), account_id))
        if cur.rowcount == 0:
            raise ValueError(f"模拟盘账户不存在: {account_id}")
        conn.commit()
        row = conn.execute("SELECT * FROM paper_accounts WHERE id = ?", (account_id,)).fetchone()
    return dict(row) if row else {}


def reset_paper_account(account_id: int) -> dict[str, Any]:
    init_paper_db()
    today_str, _ = _today_cst()
    with _connect() as conn:
        acc = conn.execute("SELECT * FROM paper_accounts WHERE id = ?", (account_id,)).fetchone()
        if not acc:
            raise ValueError(f"模拟盘账户不存在: {account_id}")
        initial = float(acc["initial_cash"])
        from .intraday import reset_account
        conn.execute("BEGIN IMMEDIATE")
        reset_account(conn, account_id)
        conn.execute("UPDATE paper_accounts SET cash = ? WHERE id = ?", (initial, account_id))
        conn.execute("DELETE FROM paper_positions WHERE account_id = ?", (account_id,))
        conn.execute("DELETE FROM paper_orders WHERE account_id = ?", (account_id,))
        conn.execute("DELETE FROM paper_rebalance_audit WHERE account_id = ?", (account_id,))
        conn.execute("DELETE FROM paper_nav_history WHERE account_id = ?", (account_id,))
        conn.execute(
            """
            INSERT INTO paper_nav_history (
                account_id, nav_date, total_equity, cash, market_value, total_return_pct, max_drawdown_pct
            ) VALUES (?, ?, ?, ?, 0.0, 0.0, 0.0)
            """,
            (account_id, today_str, initial, initial),
        )
        conn.commit()
    return get_account_snapshot(account_id)


def _recent_rebalances(conn: sqlite3.Connection, account_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT id, created_at, dry_run, model_type, pool_id, gate_json, result_json, plan_json
           FROM paper_rebalance_audit WHERE account_id = ? ORDER BY id DESC LIMIT 5""",
        (account_id,),
    )
    recent = []
    for row in rows:
        gate = json.loads(row["gate_json"])
        result = json.loads(row["result_json"]) if row["result_json"] else None
        plan = json.loads(row["plan_json"])
        recent.append({
            "id": row["id"], "created_at": row["created_at"], "dry_run": bool(row["dry_run"]),
            "model_type": row["model_type"], "pool_id": row["pool_id"], "grade": gate["grade"],
            "allow_buy": gate["allow_buy"], "reasons": gate["reasons"], "version": gate["version"],
            "executed": len(result["executed_orders"]) if result else None,
            "blocked": len(result["blocked"]) if result else None,
            "portfolio_risk": plan.get("portfolio_risk"),
            "weight_method": plan.get("weight_method"), "factor_weights_pct": plan.get("factor_weights_pct"),
        })
    return recent


def get_account_snapshot(account_id: int) -> dict[str, Any]:
    init_paper_db()
    today_str, _ = _today_cst()
    with _connect() as conn:
        acc = conn.execute("SELECT * FROM paper_accounts WHERE id = ?", (account_id,)).fetchone()
        if not acc:
            raise ValueError(f"模拟盘账户不存在: {account_id}")
        _roll_t1_unlock(conn, account_id, today_str)
        summary = _record_nav_point(conn, account_id, today_str)
        conn.commit()

        pos_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM paper_positions WHERE account_id = ? ORDER BY updated_at DESC",
                (account_id,),
            ).fetchall()
        ]
        recent_rebalances = _recent_rebalances(conn, account_id)
        all_passed_orders = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM paper_orders WHERE account_id = ? AND risk_status = 'passed' ORDER BY id ASC",
                (account_id,),
            ).fetchall()
        ]
        models = {
            order["id"]: row["model_type"]
            for row in conn.execute(
                """SELECT model_type, result_json FROM paper_rebalance_audit
                   WHERE account_id=? AND dry_run=0 AND result_json IS NOT NULL""", (account_id,))
            for order in json.loads(row["result_json"])["executed_orders"]
        }
        order_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM paper_orders WHERE account_id = ? ORDER BY id DESC LIMIT 40",
                (account_id,),
            ).fetchall()
        ]
        nav_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM paper_nav_history WHERE account_id = ? ORDER BY nav_date ASC",
                (account_id,),
            ).fetchall()
        ]

    equity = float(summary["total_equity"]) or 1.0
    unrealized_total = 0.0
    total_cost_val = 0.0
    total_profit_amt = 0.0
    total_loss_amt = 0.0
    win_pcts: list[float] = []
    loss_pcts: list[float] = []
    planned_rrs: list[float] = []

    for p in pos_rows:
        qty_f = float(p["total_qty"])
        last_px = float(p["last_price"])
        avg_cost = float(p["avg_cost"])
        mv = qty_f * last_px
        cost_val = qty_f * avg_cost
        pnl = mv - cost_val
        pnl_pct = ((last_px / avg_cost) - 1.0) * 100.0 if avg_cost > 0 else 0.0

        is_etf = parse_symbol(p["canonical_key"]).is_etf
        p_dec = 3 if is_etf else 2
        sl_px = p.get("stop_loss_price")
        tp_px = p.get("take_profit_price")

        planned_rr = None
        if sl_px is not None and tp_px is not None and avg_cost > float(sl_px) and float(tp_px) > avg_cost:
            planned_rr = round((float(tp_px) - avg_cost) / (avg_cost - float(sl_px)), 2)
            planned_rrs.append(planned_rr)

        risk_to_stop_pct = round((float(sl_px) / last_px - 1.0) * 100.0, 2) if (sl_px is not None and last_px > 0) else None
        reward_to_tp_pct = round((float(tp_px) / last_px - 1.0) * 100.0, 2) if (tp_px is not None and last_px > 0) else None

        p["cost_value"] = round(cost_val, 2)
        p["market_value"] = round(mv, 2)
        p["unrealized_pnl"] = round(pnl, 2)
        p["unrealized_pnl_pct"] = round(pnl_pct, 2)
        p["price_diff"] = round(last_px - avg_cost, p_dec)
        p["price_decimals"] = p_dec
        p["weight_pct"] = round(mv / equity * 100.0, 2)
        p["planned_rr"] = planned_rr
        p["risk_to_stop_pct"] = risk_to_stop_pct
        p["reward_to_tp_pct"] = reward_to_tp_pct

        unrealized_total += pnl
        total_cost_val += cost_val
        if pnl > 0:
            total_profit_amt += pnl
            win_pcts.append(pnl_pct)
        elif pnl < 0:
            total_loss_amt += abs(pnl)
            loss_pcts.append(abs(pnl_pct))

    win_cnt = len(win_pcts)
    loss_cnt = len(loss_pcts)
    profit_loss_ratio = None
    if win_cnt > 0 and loss_cnt > 0 and total_loss_amt > 0:
        avg_win_amt = total_profit_amt / win_cnt
        avg_loss_amt = total_loss_amt / loss_cnt
        if avg_loss_amt > 0:
            profit_loss_ratio = round(avg_win_amt / avg_loss_amt, 2)

    profit_loss_pct_ratio = None
    if win_cnt > 0 and loss_cnt > 0:
        avg_win_pct = sum(win_pcts) / win_cnt
        avg_loss_pct = sum(loss_pcts) / loss_cnt
        if avg_loss_pct > 0:
            profit_loss_pct_ratio = round(avg_win_pct / avg_loss_pct, 2)

    summary["position_pct"] = round(float(summary["market_value"]) / equity * 100.0, 2)
    summary["unrealized_pnl"] = round(unrealized_total, 2)
    summary["position_count"] = len(pos_rows)
    summary["total_cost_value"] = round(total_cost_val, 2)
    summary["total_profit_amount"] = round(total_profit_amt, 2)
    summary["total_loss_amount"] = round(total_loss_amt, 2)
    summary["win_positions_count"] = win_cnt
    summary["loss_positions_count"] = loss_cnt
    summary["holding_return_pct"] = round((unrealized_total / total_cost_val) * 100.0, 2) if total_cost_val > 0 else 0.0
    summary["profit_loss_ratio"] = profit_loss_ratio
    summary["profit_loss_pct_ratio"] = profit_loss_pct_ratio
    summary["profit_factor"] = round(total_profit_amt / total_loss_amt, 2) if total_loss_amt > 0 else None
    summary["avg_planned_rr"] = round(sum(planned_rrs) / len(planned_rrs), 2) if planned_rrs else None

    # Build per-symbol realized + unrealized PnL ledger (including 0-share completely cleared stocks)
    pos_by_key = {p["canonical_key"]: p for p in pos_rows}
    ledger_state: dict[str, dict[str, Any]] = {}
    for o in all_passed_orders:
        sym = str(o["canonical_key"])
        st = ledger_state.get(sym)
        if st is None:
            is_etf_s = parse_symbol(sym).is_etf
            st = {
                "canonical_key": sym,
                "code": sym.split(":")[-1],
                "name": str(o.get("name") or sym),
                "price_decimals": 3 if is_etf_s else 2,
                "open_qty": 0,
                "open_cost_basis": 0.0,
                "realized_pnl": 0.0,
                "total_buy_qty": 0,
                "total_sell_qty": 0,
                "total_buy_amount": 0.0,
                "total_sell_amount": 0.0,
                "total_fees": 0.0,
                "buy_count": 0,
                "sell_count": 0,
                "first_trade_date": str(o.get("trade_date") or ""),
                "last_trade_date": str(o.get("trade_date") or ""),
                "last_sell_price": None,
            }
            ledger_state[sym] = st
        o_name = str(o.get("name") or "").strip()
        if o_name and not o_name.isdigit():
            st["name"] = o_name
        qty_o = int(o.get("qty") or 0)
        fee_o = float(o.get("fee") or 0.0) + float(o.get("tax") or 0.0)
        st["total_fees"] += fee_o
        st["last_trade_date"] = str(o.get("trade_date") or st["last_trade_date"])
        if str(o.get("side") or "") == "buy":
            buy_cost = abs(float(o.get("net_amount") or 0.0))
            st["open_qty"] += qty_o
            st["open_cost_basis"] += buy_cost
            st["total_buy_qty"] += qty_o
            st["total_buy_amount"] += buy_cost
            st["buy_count"] += 1
        elif str(o.get("side") or "") == "sell":
            proceeds = float(o.get("net_amount") or 0.0)
            avg_c = (st["open_cost_basis"] / st["open_qty"]) if st["open_qty"] > 0 else 0.0
            matched_qty = min(st["open_qty"], qty_o)
            sold_cost = avg_c * matched_qty
            st["realized_pnl"] += proceeds - sold_cost
            st["open_qty"] = max(0, st["open_qty"] - qty_o)
            st["open_cost_basis"] = max(0.0, st["open_cost_basis"] - sold_cost) if st["open_qty"] > 0 else 0.0
            st["total_sell_qty"] += qty_o
            st["total_sell_amount"] += proceeds
            st["sell_count"] += 1
            st["last_sell_price"] = float(o.get("fill_price") or 0.0)

    symbol_pnl_ledger: list[dict[str, Any]] = []
    closed_positions: list[dict[str, Any]] = []
    realized_total = 0.0
    closed_win_cnt = 0
    closed_loss_cnt = 0
    closed_profit_amt = 0.0
    closed_loss_amt = 0.0

    for sym, st in ledger_state.items():
        cur_p = pos_by_key.get(sym)
        is_holding = cur_p is not None and int(cur_p.get("total_qty") or 0) > 0
        dec = int(st["price_decimals"])
        realized_val = round(float(st["realized_pnl"]), 2)
        unrealized_val = round(float(cur_p["unrealized_pnl"]), 2) if is_holding else 0.0
        total_pnl_val = round(realized_val + unrealized_val, 2)
        buy_amt = round(float(st["total_buy_amount"]), 2)
        sell_amt = round(float(st["total_sell_amount"]), 2)
        ret_pct = round((total_pnl_val / buy_amt) * 100.0, 2) if buy_amt > 0 else 0.0
        avg_buy_px = round(buy_amt / st["total_buy_qty"], dec) if st["total_buy_qty"] > 0 else 0.0
        avg_sell_px = round(sell_amt / st["total_sell_qty"], dec) if st["total_sell_qty"] > 0 else None

        rec = {
            "canonical_key": sym,
            "code": st["code"],
            "name": (cur_p["name"] if is_holding and cur_p.get("name") else st["name"]),
            "status": "holding" if is_holding else "closed",
            "holding_qty": int(cur_p["total_qty"]) if is_holding else 0,
            "last_price": float(cur_p["last_price"]) if is_holding else st["last_sell_price"],
            "price_decimals": dec,
            "avg_buy_price": avg_buy_px,
            "avg_sell_price": avg_sell_px,
            "total_buy_qty": int(st["total_buy_qty"]),
            "total_sell_qty": int(st["total_sell_qty"]),
            "total_buy_amount": buy_amt,
            "total_sell_amount": sell_amt,
            "total_fees": round(float(st["total_fees"]), 2),
            "buy_count": int(st["buy_count"]),
            "sell_count": int(st["sell_count"]),
            "realized_pnl": realized_val,
            "unrealized_pnl": unrealized_val,
            "total_pnl": total_pnl_val,
            "return_pct": ret_pct,
            "first_trade_date": st["first_trade_date"],
            "last_trade_date": st["last_trade_date"],
        }
        symbol_pnl_ledger.append(rec)
        realized_total += realized_val
        if not is_holding and st["sell_count"] > 0:
            closed_positions.append(rec)
            if realized_val > 0:
                closed_win_cnt += 1
                closed_profit_amt += realized_val
            elif realized_val < 0:
                closed_loss_cnt += 1
                closed_loss_amt += abs(realized_val)

    closed_positions.sort(key=lambda x: (x["last_trade_date"], x["realized_pnl"]), reverse=True)
    symbol_pnl_ledger.sort(key=lambda x: x["total_pnl"], reverse=True)

    summary["realized_pnl"] = round(realized_total, 2)
    summary["closed_positions_count"] = len(closed_positions)
    summary["closed_win_count"] = closed_win_cnt
    summary["closed_loss_count"] = closed_loss_cnt
    summary["closed_win_rate_pct"] = (
        round(closed_win_cnt / (closed_win_cnt + closed_loss_cnt) * 100.0, 1)
        if (closed_win_cnt + closed_loss_cnt) > 0
        else None
    )
    summary["closed_profit_amount"] = round(closed_profit_amt, 2)
    summary["closed_loss_amount"] = round(closed_loss_amt, 2)
    summary["all_traded_symbols_count"] = len(symbol_pnl_ledger)

    return {
        "account": dict(acc),
        "summary": summary,
        "performance": attribution(all_passed_orders, pos_rows, models, acc["initial_cash"], summary["total_equity"]),
        "positions": pos_rows,
        "closed_positions": closed_positions,
        "symbol_pnl_ledger": symbol_pnl_ledger,
        "orders": order_rows,
        "recent_rebalances": recent_rebalances,
        "nav_history": nav_rows,
    }


def _log_blocked_order(
    conn: sqlite3.Connection,
    account_id: int,
    today_str: str,
    now_iso: str,
    canonical_key: str,
    name: str,
    side: str,
    qty: int,
    ref_price: float,
    reason: str,
    source: str,
    rationale: str,
) -> None:
    conn.execute(
        """
        INSERT INTO paper_orders (
            account_id, created_at, trade_date, canonical_key, name, side, qty,
            ref_price, fill_price, gross_amount, fee, tax, net_amount,
            risk_status, risk_note, source, rationale
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, 0.0, 0.0, 'blocked', ?, ?, ?)
        """,
        (
            account_id,
            now_iso,
            today_str,
            canonical_key,
            name,
            side,
            qty,
            round(ref_price, 4),
            round(ref_price, 4),
            round(ref_price * qty, 2),
            reason,
            source,
            rationale,
        ),
    )
    conn.commit()


def place_paper_order(
    account_id: int,
    symbol: str,
    side: str,
    qty: int,
    price: float | None = None,
    stop_loss_price: float | None = None,
    take_profit_price: float | None = None,
    source: str = "manual",
    rationale: str = "",
    name: str | None = None,
    portfolio_guard: dict | None = None,
    intraday_ticket: dict | None = None,
) -> dict[str, Any]:
    init_paper_db()
    parsed = parse_symbol(symbol)
    if parsed.is_index:
        raise ValueError("指数代码不能直接模拟交易，请改用对应 ETF（如 510300 / 159915 / 588000）")

    side_clean = side.strip().lower()
    if side_clean not in ("buy", "sell"):
        raise ValueError("交易方向必须为 buy 或 sell")
    qty_int = int(qty)
    if qty_int <= 0:
        raise ValueError("下单数量必须大于 0")
    is_odd_lot = qty_int % 100 != 0

    today_str, now_iso = _today_cst()
    if source in ("auto_quant", "auto_stop_loss"):
        from .market_quality import require_uncontested
        if not is_session(datetime.fromisoformat(today_str).date()):
            raise ValueError("当日非已核实交易日，禁止自动模拟成交")
        require_uncontested(parsed.canonical_key, today_str)
    decimals = 3 if parsed.is_etf else 2
    explicit_name = (name or "").strip()
    sym_name = (
        explicit_name
        if explicit_name and not explicit_name.isdigit()
        else (KNOWN_SYMBOL_NAMES.get(parsed.code) or parsed.code)
    )

    if price is not None and float(price) > 0:
        ref_price = round(float(price), decimals)
    else:
        _, fetched_name, df = fetch_daily_ohlcv(parsed.canonical_key, lookback_days=30)
        if fetched_name and not str(fetched_name).isdigit():
            sym_name = fetched_name
        ref_price = round(float(df["close"].iloc[-1]), decimals)

    with _connect() as conn:
        if source == "auto_quant":
            if not is_session(datetime.fromisoformat(today_str).date()):
                raise ValueError("休市日不执行自动模拟委托")
            # Check again under the SQLite write lock in case two previews raced.
            conn.execute("BEGIN IMMEDIATE")
            if portfolio_guard:
                last = conn.execute("SELECT MAX(id) FROM paper_orders WHERE account_id=?", (account_id,)).fetchone()[0]
                if portfolio_guard["date"] != today_str or last != portfolio_guard["last_order"]:
                    raise ValueError("交易日或账户委托已变化，请重新生成调仓方案")
            if (side_clean == "buy" or portfolio.TRIM_TAG in rationale) and conn.execute(
                """SELECT 1 FROM paper_orders WHERE account_id=? AND trade_date=? AND canonical_key=?
                   AND source='auto_quant' AND side='sell' AND risk_status='passed' AND instr(rationale,?)>0""",
                (account_id, today_str, parsed.canonical_key, portfolio.TRIM_TAG)
            ).fetchone():
                raise ValueError("今日已执行组合降险，不重复减仓或买回")
            if (side_clean == "buy" or "[预测止盈]" in rationale) and reduced_today(
                conn, account_id, parsed.canonical_key, today_str
            ):
                raise ValueError("今日已经预测止盈，禁止重复减仓或自动买回")
        acc = conn.execute("SELECT * FROM paper_accounts WHERE id = ?", (account_id,)).fetchone()
        if not acc:
            raise ValueError(f"模拟盘账户不存在: {account_id}")
        _roll_t1_unlock(conn, account_id, today_str)

        pos = conn.execute(
            "SELECT * FROM paper_positions WHERE account_id = ? AND canonical_key = ?",
            (account_id, parsed.canonical_key),
        ).fetchone()
        if pos and pos["name"] and not str(pos["name"]).isdigit():
            sym_name = pos["name"]

        if intraday_ticket is not None:
            from .intraday import check_ticket
            check_ticket(conn, intraday_ticket, acc, pos, parsed.canonical_key, side_clean,
                         qty_int, ref_price, today_str, portfolio_guard)
        if portfolio_guard and any(float(acc[k]) != v for k, v in portfolio_guard["settings"].items()):
            raise ValueError("风控设置已变化，请重新生成调仓方案")

        if side_clean == "buy":
            fill_price, gross, fee, tax, total_cost = buy_amounts(ref_price, qty_int, acc)
            if source == "auto_quant":
                estimate = roundtrip(ref_price, qty_int, acc, parsed.is_etf)
                if estimate["roundtrip_bps"] > acc["max_roundtrip_bps"] + 1e-9:
                    raise ValueError("预计同价往返交易成本超过账户上限")
            if float(acc["cash"]) < total_cost:
                reason = f"可用资金不足：需 ¥{total_cost:,.2f}，账户现金 ¥{float(acc['cash']):,.2f}"
                _log_blocked_order(conn, account_id, today_str, now_iso, parsed.canonical_key, sym_name, "buy", qty_int, ref_price, reason, source, rationale)
                raise ValueError(f"硬风控拦截：{reason}")

            all_pos = conn.execute(
                "SELECT canonical_key, total_qty, last_price FROM paper_positions WHERE account_id = ?",
                (account_id,),
            ).fetchall()
            if portfolio_guard:
                peak = conn.execute("SELECT MAX(COALESCE(peak_equity,total_equity)) FROM paper_nav_history WHERE account_id=? AND nav_date<=?",
                                    (account_id, today_str)).fetchone()[0]
                portfolio.check_buy(portfolio_guard, acc, all_pos, parsed.canonical_key,
                                    qty_int, ref_price, total_cost, peak)
            cur_mv = sum(float(r["total_qty"]) * float(r["last_price"]) for r in all_pos)
            equity_est = max(1.0, float(acc["cash"]) + cur_mv)
            existing_mv = float(pos["total_qty"]) * float(pos["last_price"]) if pos else 0.0
            if intraday_ticket and intraday_ticket["order"].get("short_version"):
                # Reprice at the actual ask, including slippage and fees, after preceding fills.
                limit = intraday_ticket["order"].get("short_cash_limit")
                nav_after = equity_est - total_cost + qty_int * ref_price
                if (type(limit) not in (int, float) or not math.isfinite(limit)
                        or not 0 < total_cost <= min(limit, nav_after * .05)):
                    raise ValueError("短线含费成交金额超过计划或净值上限，请重新评估")
            single_pct_after = ((existing_mv + gross) / equity_est) * 100.0
            total_pct_after = ((cur_mv + gross) / equity_est) * 100.0

            if single_pct_after > float(acc["max_single_pct"]):
                reason = f"单标仓位将达 {single_pct_after:.1f}%，超过风控上限 {float(acc['max_single_pct']):.1f}%"
                _log_blocked_order(conn, account_id, today_str, now_iso, parsed.canonical_key, sym_name, "buy", qty_int, ref_price, reason, source, rationale)
                raise ValueError(f"硬风控拦截：{reason}")

            if total_pct_after > float(acc["max_total_pct"]):
                reason = f"账户总仓位将达 {total_pct_after:.1f}%，超过风控上限 {float(acc['max_total_pct']):.1f}%"
                _log_blocked_order(conn, account_id, today_str, now_iso, parsed.canonical_key, sym_name, "buy", qty_int, ref_price, reason, source, rationale)
                raise ValueError(f"硬风控拦截：{reason}")

            new_cash = round(float(acc["cash"]) - total_cost, 2)
            conn.execute("UPDATE paper_accounts SET cash = ? WHERE id = ?", (new_cash, account_id))

            def_stop_pct = float(acc["default_stop_loss_pct"]) / 100.0
            sl = round(float(stop_loss_price), decimals) if stop_loss_price else round(fill_price * (1.0 - def_stop_pct), decimals)
            tp = round(float(take_profit_price), decimals) if take_profit_price else None

            if pos:
                old_qty = int(pos["total_qty"])
                new_qty = old_qty + qty_int
                new_avg = round((old_qty * float(pos["avg_cost"]) + gross + fee) / new_qty, 4)
                new_locked = int(pos["locked_today_qty"]) + qty_int
                new_peak = max(float(pos["peak_price"] or 0.0), new_avg, ref_price, fill_price)
                conn.execute(
                    """
                    UPDATE paper_positions
                    SET total_qty = ?, locked_today_qty = ?, last_buy_date = ?,
                        avg_cost = ?, last_price = ?, peak_price = ?, stop_loss_price = COALESCE(?, stop_loss_price),
                        take_profit_price = COALESCE(?, take_profit_price), updated_at = ?
                    WHERE id = ?
                    """,
                    (new_qty, new_locked, today_str, new_avg, ref_price, new_peak, sl if stop_loss_price else None, tp, now_iso, pos["id"]),
                )
            else:
                new_avg = round((gross + fee) / qty_int, 4)
                init_peak = max(new_avg, ref_price, fill_price)
                conn.execute(
                    """
                    INSERT INTO paper_positions (
                        account_id, canonical_key, code, name, total_qty, available_qty,
                        locked_today_qty, last_buy_date, avg_cost, last_price, peak_price,
                        stop_loss_price, take_profit_price, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (account_id, parsed.canonical_key, parsed.code, sym_name, qty_int, qty_int, today_str, new_avg, ref_price, init_peak, sl, tp, now_iso),
                )

            net_amount = -total_cost
            odd_tag = "（零股自由测试）" if is_odd_lot else ""
            risk_note = f"通过{odd_tag}：T+1 今日锁定 {qty_int} 股；单标仓位 {single_pct_after:.1f}% / 止损 {sl}"

        else:
            if not pos:
                reason = f"未持有 {parsed.canonical_key}"
                _log_blocked_order(conn, account_id, today_str, now_iso, parsed.canonical_key, sym_name, "sell", qty_int, ref_price, reason, source, rationale)
                raise ValueError(f"硬风控拦截：{reason}")

            avail = int(pos["available_qty"])
            locked = int(pos["locked_today_qty"])
            if qty_int > avail:
                reason = f"A股 T+1 限制：当前可用 {avail} 股，今日新买锁定 {locked} 股（次日解锁），请求卖出 {qty_int} 股"
                _log_blocked_order(conn, account_id, today_str, now_iso, parsed.canonical_key, sym_name, "sell", qty_int, ref_price, reason, source, rationale)
                raise ValueError(f"T+1 风控拦截：{reason}")

            fill_price, gross, fee, tax, proceeds = sell_amounts(ref_price, qty_int, acc, parsed.is_etf)
            if source == "auto_quant" and "[预测止盈]" in rationale:
                if round(proceeds - float(pos["avg_cost"]) * qty_int, 2) <= 0:
                    raise ValueError("持仓成本变化，预计卖出后不再盈利")
            new_cash = round(float(acc["cash"]) + proceeds, 2)
            conn.execute("UPDATE paper_accounts SET cash = ? WHERE id = ?", (new_cash, account_id))

            rem_total = int(pos["total_qty"]) - qty_int
            rem_avail = avail - qty_int
            if rem_total <= 0:
                conn.execute("DELETE FROM paper_positions WHERE id = ?", (pos["id"],))
            else:
                conn.execute(
                    """
                    UPDATE paper_positions
                    SET total_qty = ?, available_qty = ?, last_price = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (rem_total, rem_avail, ref_price, now_iso, pos["id"]),
                )
            net_amount = proceeds
            risk_note = f"通过：成交均价 {fill_price}，手续费 ¥{fee}，印花税 ¥{tax}"

        cur_order = conn.execute(
            """
            INSERT INTO paper_orders (
                account_id, created_at, trade_date, canonical_key, name, side, qty,
                ref_price, fill_price, gross_amount, fee, tax, net_amount,
                risk_status, risk_note, source, rationale
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'passed', ?, ?, ?)
            """,
            (
                account_id,
                now_iso,
                today_str,
                parsed.canonical_key,
                sym_name,
                side_clean,
                qty_int,
                round(ref_price, 4),
                fill_price,
                gross,
                fee,
                tax,
                net_amount,
                risk_note,
                source,
                rationale,
            ),
        )
        if intraday_ticket is not None:
            from .intraday import record_fill
            record_fill(conn, intraday_ticket, cur_order.lastrowid)
        conn.commit()
        order_row = conn.execute("SELECT * FROM paper_orders WHERE id = ?", (cur_order.lastrowid,)).fetchone()

    snapshot = get_account_snapshot(account_id)
    return {"order": dict(order_row) if order_row else {}, "snapshot": snapshot}


def mark_to_market(
    account_id: int,
    price_overrides: dict[str, float] | None = None,
    auto_stop_loss: bool = False,
    force_refresh: bool = False,
    expected_trade_date: str | None = None,
    *, retry_intraday: bool = False,
) -> dict[str, Any]:
    init_paper_db()
    today_str, now_iso = _today_cst()
    overrides = price_overrides or {}
    if auto_stop_loss and not expected_trade_date:
        expected_trade_date = today_str
    from .market_quality import require_uncontested
    risk_alerts: list[dict[str, Any]] = []
    auto_sold: list[dict[str, Any]] = []

    with _connect() as conn:
        acc = conn.execute("SELECT * FROM paper_accounts WHERE id = ?", (account_id,)).fetchone()
        if not acc:
            raise ValueError(f"模拟盘账户不存在: {account_id}")
        positions = [
            dict(r)
            for r in conn.execute("SELECT * FROM paper_positions WHERE account_id = ?", (account_id,)).fetchall()
        ]

    # Fetch latest prices & peak highs since buy OUTSIDE any SQLite transaction so network latency never locks DB.
    fetched_prices: dict[str, tuple[float, float]] = {}
    initial = {p["canonical_key"]: p for p in positions}
    symbols_to_fetch = [p["canonical_key"] for p in positions if p["canonical_key"] not in overrides]
    if symbols_to_fetch:
        def _fetch_px(sym: str) -> tuple[str, float | None, float | None]:
            try:
                try:
                    _, _, df = fetch_daily_ohlcv(sym, lookback_days=40, force_refresh=force_refresh)
                except Exception:
                    if not retry_intraday:
                        raise
                    df = None
                if (not force_refresh or retry_intraday) and (
                    df is None
                    or df.empty
                    or df.attrs.get("fallback_bar")
                    or (expected_trade_date and str(df["date"].iloc[-1])[:10] != expected_trade_date)
                ):
                    _, _, df = fetch_daily_ohlcv(sym, lookback_days=40, force_refresh=True)
                if df is not None and not df.empty:
                    bar_day = str(df["date"].iloc[-1])[:10]
                    require_uncontested(sym, bar_day)
                    if df.attrs.get("fallback_bar") or bar_day > today_str or (
                        expected_trade_date and bar_day != expected_trade_date
                    ):
                        return sym, None, None
                    last_c = float(df["close"].iloc[-1])
                    if not math.isfinite(last_c) or last_c <= 0:
                        return sym, None, None
                    bdt = str(initial[sym].get("last_buy_date") or "")
                    # A purchase-day high can precede our fill. Keep only observed
                    # marks and daily highs strictly after the most recent buy.
                    d_str = df["date"].astype(str).str.slice(0, 10)
                    sub = df[(d_str > bdt) & (d_str <= bar_day)] if bdt else df.iloc[:0]
                    hi_col = "high" if "high" in sub.columns else "close"
                    peak_h = max(last_c, float(sub[hi_col].astype(float).max()))
                    return sym, last_c, peak_h if math.isfinite(peak_h) else last_c
            except Exception:
                pass
            return sym, None, None

        with ThreadPoolExecutor(max_workers=min(4, len(symbols_to_fetch))) as pool:
            for sym, px, peak_h in pool.map(_fetch_px, symbols_to_fetch):
                if px is not None:
                    fetched_prices[sym] = (px, peak_h if peak_h is not None else px)

    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _roll_t1_unlock(conn, account_id, today_str)
        # A network refresh may overlap a buy or sell. Use post-unlock quantities
        # and never apply a quote to a replacement position.
        current = conn.execute("SELECT * FROM paper_positions WHERE account_id=?", (account_id,)).fetchall()
        for row in current:
            p = dict(row)
            sym = p["canonical_key"]
            original = initial.get(sym)
            if not original or any(original[k] != p[k] for k in ("id", "last_buy_date", "total_qty", "updated_at")):
                fetched_prices.pop(sym, None)
                continue
            latest_px = float(p["last_price"])
            bar_peak = latest_px
            if sym in overrides:
                latest_px = float(overrides[sym])
                bar_peak = latest_px
            elif sym in fetched_prices:
                latest_px, bar_peak = fetched_prices[sym]
            else:
                # Keep the old mark for display only. Never fabricate a fresh quote or stop.
                continue
            new_peak = max(float(p.get("peak_price") or 0.0), float(p.get("avg_cost") or 0.0), latest_px, bar_peak)
            conn.execute(
                "UPDATE paper_positions SET last_price = ?, peak_price = ?, updated_at = ? WHERE id = ?",
                (latest_px, new_peak, now_iso, p["id"]),
            )
            sl = p.get("stop_loss_price")
            tp = p.get("take_profit_price")
            if sl is not None and latest_px <= float(sl):
                risk_alerts.append(
                    {
                        "symbol": sym,
                        "name": p["name"],
                        "type": "stop_loss",
                        "price": latest_px,
                        "threshold": float(sl),
                        "available_qty": int(p["available_qty"]),
                        "message": f"{p['name']}({sym}) 现价 {latest_px} 跌破止损线 {sl}",
                    }
                )
            elif tp is not None and latest_px >= float(tp):
                risk_alerts.append(
                    {
                        "symbol": sym,
                        "name": p["name"],
                        "type": "take_profit",
                        "price": latest_px,
                        "threshold": float(tp),
                        "available_qty": int(p["available_qty"]),
                        "message": f"{p['name']}({sym}) 现价 {latest_px} 触及止盈线 {tp}",
                    }
                )
        conn.commit()

    if auto_stop_loss:
        for alert in risk_alerts:
            if alert["type"] == "stop_loss" and alert["available_qty"] > 0:
                res = place_paper_order(
                    account_id=account_id,
                    symbol=alert["symbol"],
                    side="sell",
                    qty=alert["available_qty"],
                    price=alert["price"],
                    source="auto_stop_loss",
                    rationale=alert["message"],
                )
                auto_sold.append(res["order"])

    snapshot = get_account_snapshot(account_id)
    return {
        "snapshot": snapshot,
        "risk_alerts": risk_alerts,
        "auto_sold": auto_sold,
        "refreshed_symbols": list(fetched_prices),
    }


def _get_recent_ai_signals(symbols: list[str], as_of_date: str) -> dict[str, dict[str, Any]]:
    """Read recent unsettled TradingAgents-AI / P16-DeepSeek signals within 3 calendar days for soft sizing alignment."""
    if not symbols or not as_of_date:
        return {}
    try:
        cutoff = (datetime.strptime(as_of_date[:10], "%Y-%m-%d") - timedelta(days=3)).strftime("%Y-%m-%d")
        placeholders = ",".join("?" for _ in symbols)
        with _connect() as conn:
            rows = conn.execute(
                f"""
                SELECT symbol, base_date, horizon_days, direction, expected_return_pct, up_probability, source_engine
                FROM predictions
                WHERE symbol IN ({placeholders})
                  AND status = 'pending'
                  AND base_date >= ? AND base_date <= ?
                  AND source_engine IN ('TradingAgents-AI', 'P16-DeepSeek', 'TradingAgents+Kronos')
                ORDER BY base_date DESC, id DESC
                """,
                (*symbols, cutoff, as_of_date[:10]),
            ).fetchall()
    except Exception:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        sym = r["symbol"]
        if sym in out:
            continue
        out[sym] = dict(r)
    return out


def entry_levels(px, is_etf, policy):
    """Use the very same exit references for a watch card and a simulated order."""
    stop = min(policy.stop_loss_pct, policy.etf_stop_loss_pct) if is_etf else policy.stop_loss_pct
    target = min(policy.take_profit_pct, policy.etf_take_profit_pct) if is_etf else policy.take_profit_pct
    digits = 3 if is_etf else 2
    return round(px * (1 - stop / 100), digits), round(px * (1 + target / 100), digits)


def run_auto_quant_rebalance(
    account_id: int,
    pool_id: str = "mixed_all",
    top_n: int = 4,
    dry_run: bool = True,
    allow_odd_lots: bool = True,
    rebalance_mode: str = "balanced",
    model_type: str = "prism_moe",
    industry_neutralize: bool = True,
    forecast_exit_mode: str = "adaptive",
    trim_excess: bool = False,
    intraday_preview: bool = False,
) -> dict[str, Any]:
    """Generate and optionally execute an end-to-end quantitative paper rebalance."""
    from .backtest_engine import run_multi_factor_screener
    from .sentiment_service import _recent_trade_date_str, ensure_fresh_sentiment, sentiment_is_fresh

    if rebalance_mode not in ("balanced", "active_rotation", "adaptive"):
        raise ValueError("未知的模拟调仓策略")
    mode = rebalance_mode
    if not 1 <= top_n <= 8:
        raise ValueError("自动调仓持仓数应为 1 至 8")
    if forecast_exit_mode not in ("adaptive", "alert", "half", "full", "off"):
        raise ValueError("未知的预测止盈方式")
    if model_type not in ("prism_moe", "icir", "lgbm"):
        raise ValueError("未知的自动调仓模型")
    prereq_steps: list[str] = []
    expected_td = _recent_trade_date_str()
    if not dry_run and _today_cst()[0] != expected_td:
        raise ValueError("开盘前或休市日仅可预览，暂不执行自动模拟委托")
    try:
        latest_sent, _, _ = ensure_fresh_sentiment(max_intraday_age_s=300.0)
    except Exception:
        logger.exception("Sentiment unavailable for paper rebalance")
        latest_sent = {}
    latest_sent = latest_sent if isinstance(latest_sent, dict) else {}
    sent_date = str(latest_sent.get("trade_date") or "")
    cycle_stage = str(latest_sent.get("cycle_stage") or "")
    sentiment_ok = sentiment_is_fresh(latest_sent, expected_td) and bool(map_sentiment_cycle_to_regime(cycle_stage))

    # Validate the actual data used by the screener, not the newest date in a separate preload.
    try:
        screener = run_multi_factor_screener(
            pool_id=pool_id,
            model_type=model_type,
            rebalance_days=5,
            top_k=top_n,
            force_refresh=True,
            industry_neutralize=industry_neutralize,
            use_factor_momentum=True,
            rebalance_mode=mode,
            live_cycle_stage=cycle_stage if sentiment_ok else None,
        )
    except Exception:
        logger.exception("Screener unavailable for paper rebalance")
        screener = {}
    screener = screener if isinstance(screener, dict) else {}
    top_picks = screener.get("top_picks") or []
    if not isinstance(top_picks, list):
        top_picks = []
    try:
        from .evolution_hub import get_meta_alpha_trade_gate

        meta_gate = get_meta_alpha_trade_gate(symbols=[p["canonical_key"] for p in top_picks]) if top_picks else {
            "active": False, "symbol_signals": {}
        }
    except Exception:
        logger.exception("Meta-Alpha unavailable for paper rebalance")
        meta_gate = {}
    if not valid_meta_gate(meta_gate):
        meta_gate = {}

    # Recheck after the potentially slow screen. A failed input must not prevent independent exits.
    expected_td = _recent_trade_date_str()
    mtm_res = mark_to_market(account_id, auto_stop_loss=False, force_refresh=True,
                             expected_trade_date=expected_td, retry_intraday=intraday_preview and dry_run)
    snap = mtm_res["snapshot"]
    mtm_alerts = mtm_res.get("risk_alerts") or []
    acc, summary, positions = snap["account"], snap["summary"], snap["positions"]
    refreshed = set(mtm_res["refreshed_symbols"])
    stale_positions = [p["canonical_key"] for p in positions if p["canonical_key"] not in refreshed]
    prereq_steps.append(f"持仓报价有效 {len(positions) - len(stale_positions)}/{len(positions)}")
    sentiment_ok = sentiment_ok and sentiment_is_fresh(latest_sent, expected_td)
    gate = evaluate_paper_gate(
        screener, expected_td=expected_td, model=model_type, pool=pool_id,
        sentiment_ok=sentiment_ok, sent_date=sent_date, stale_positions=stale_positions, meta=meta_gate,
    )
    held = {p["canonical_key"] for p in positions}
    from .market_quality import require_uncontested
    try:
        require_uncontested(set(screener.get("all_ranks") or {}) |
                            {p["canonical_key"] for p in top_picks if isinstance(p, dict) and "canonical_key" in p},
                            expected_td)
    except ValueError as exc:
        gate["allow_buy"] = False
        gate["freshness_issues"].append(str(exc))
        gate["reasons"].append(str(exc))
    from .strategy_lab import entry_monitor
    monitored = screener.get("active_factors") or []
    if screener.get("rejected_factors"):
        gate["allow_buy"] = False
        gate["reasons"].append("部分活跃因子检验失败，禁止使用残缺组合自动买入")
    if monitored and all(isinstance(f, dict) and f.get("code_hash") for f in monitored):
        try:
            monitor = entry_monitor(pool_id, 5, model_type, monitored)
        except (sqlite3.Error, KeyError, TypeError, ValueError, OSError):
            logger.exception("Unable to read frozen strategy monitor")
            monitor = {"paused": True, "status": "unavailable"}
        gate["entry_monitor"] = monitor
        if monitor["paused"]:
            gate["allow_buy"] = False
            gate["reasons"].append("策略监测不可用，暂停自动买入" if monitor["status"] == "unavailable"
                                   else "同版本 5 日前瞻持续落后，暂停自动买入和排名轮动，继续跟踪")
    short_exits = {}
    short_name = ""
    if intraday_preview and dry_run and model_type=="prism_moe":
        from . import short_route
        try:
            with _connect() as conn:
                record = short_route.verified_record(conn,acc,expected_td)
                short_exits = short_route.owned_exits(conn,account_id,expected_td,record)
            candidate = short_route.fallback(record,screener,gate,pool_id,expected_td,meta_gate,held,
                datetime.now(CST),sentiment_ok=sentiment_ok,sent_date=sent_date,stale_positions=stale_positions)
            if candidate:
                gate, top_picks = candidate
                short_name = gate["strategy"]
        except (OSError,ValueError,TypeError,KeyError,AttributeError,sqlite3.Error):
            logger.exception("P24 unavailable, keeping original controls")
    symbols = held | ({p["canonical_key"] for p in top_picks} if gate["allow_buy"] else set())
    try:
        groups, risk_flags = portfolio.classifications(symbols)
    except Exception:
        logger.exception("Industry and fundamental risk data unavailable")
        groups, risk_flags = {}, set()
    missing = sorted(held - groups.keys())
    if missing:
        issue = "持仓行业或基本面缺失、过期，请同步基本面：" + "、".join(missing)
        gate["reasons"].append(issue)
        gate["freshness_issues"].append(issue)
        gate["allow_buy"] = False
    fund_risk_syms = risk_flags & held if gate["allow_buy"] else set()
    sent_score = float(latest_sent["sentiment_score"]) if sentiment_ok else None
    if not sentiment_ok:
        cycle_stage = "不可用"

    max_single_pct = float(acc.get("max_single_pct") or 30.0)
    max_total_pct = float(acc.get("max_total_pct") or 85.0)
    def_stop_pct = float(acc.get("default_stop_loss_pct") or 8.0)

    if sent_score is not None:
        target_total_pct, anti_chase_enabled, regime_note = get_regime_position_cap(
            cycle_stage, sent_score, max_total_pct, sent_date=sent_date,
        )
    else:
        target_total_pct, anti_chase_enabled, regime_note = 0.0, False, "情绪不可用，暂停新增仓位"
    if meta_gate.get("active"):
        cap_delta = float(meta_gate.get("cap_delta_pct") or 0.0)
        if cap_delta < 0:
            target_total_pct = min(target_total_pct, max(20.0, target_total_pct + cap_delta))
        if meta_gate.get("note"):
            regime_note = f"{regime_note} · {meta_gate['note']}"

    risk = portfolio.build_budget(acc, summary, screener.get("market_risk"), cycle_stage,
                                  sent_score, target_total_pct, mode)
    risk["requested_mode"] = mode
    risk["trim_requested"] = trim_excess
    mode = risk["effective_mode"]
    policy = PortfolioPolicy(rebalance_mode=mode, stop_loss_pct=def_stop_pct)
    target_total_pct = risk["target_pct"]
    anti_chase_enabled |= risk["regime"] == "overheat"
    if not risk["valid"]:
        gate["freshness_issues"].append("缺少有效行情池波动率、广度或市场情绪")
        gate["reasons"].append(gate["freshness_issues"][-1])
        gate["allow_buy"] = False
    if risk["paused"]:
        gate["reasons"].append("账户净值回撤达到暂停线，禁止开仓和加仓")
        gate["allow_buy"] = False
    allow_buy = gate["allow_buy"]
    risk["can_trim"] = (not gate["freshness_issues"] and valid_meta_gate(meta_gate)
                        and screener.get("pool_id") == pool_id and screener.get("model_type") == model_type)
    guard = {"groups": groups, "target_pct": target_total_pct, "date": expected_td,
             "last_order": snap["orders"][0]["id"] if snap["orders"] else None,
             "peak": summary["peak_equity"], "drawdown_pct": risk["drawdown_pct"],
             "settings": {k: float(acc[k]) for k in ("max_industry_pct", "max_single_pct", "max_total_pct",
                                                       "target_vol_pct", "drawdown_pause_pct", "default_stop_loss_pct",
                                                       "max_roundtrip_bps", "slippage_bps", "min_commission",
                                                       "commission_rate", "stamp_duty_rate")}}
    equity = float(summary["total_equity"]) or 1.
    risk["before_pct"] = round(summary["market_value"] / equity * 100, 2)
    risk["before_groups"] = {k: round(v / equity * 100, 2)
                             for k, v in portfolio.exposure(positions, groups).items()}
    sell_plan: list[dict[str, Any]] = []
    skipped_t1: list[dict[str, Any]] = []
    hold_diagnostics: list[dict[str, Any]] = []
    pos_by_sym: dict[str, dict[str, Any]] = {p["canonical_key"]: p for p in positions}
    with _connect() as conn:
        exiting_syms = {r[0] for r in conn.execute(
            """SELECT canonical_key FROM paper_orders WHERE account_id=? AND trade_date=?
               AND source='auto_quant' AND side='sell' AND risk_status='passed'
               AND instr(rationale, '[预测止盈]') > 0""", (account_id, expected_td)
        )}
        already_trimmed = {r[0] for r in conn.execute(
            """SELECT canonical_key FROM paper_orders WHERE account_id=? AND trade_date=?
               AND source='auto_quant' AND side='sell' AND risk_status='passed'
               AND instr(rationale,?)>0""", (account_id, expected_td, portfolio.TRIM_TAG)
        )}
        exiting_syms.update(already_trimmed)
    rank_cutoff = max(6, top_n + policy.rank_buffer)
    deep_rank_cutoff = max(10, top_n + policy.deep_rank_buffer)
    all_ranks = screener["all_ranks"] if allow_buy and not short_name else {}
    regime_key = risk["regime"] if risk["valid"] else map_sentiment_cycle_to_regime(cycle_stage)
    signals = {}
    if positions and forecast_exit_mode != "off":
        decision_at = datetime.fromisoformat(_today_cst()[1])
        with _connect() as conn:
            for pos in positions:
                key = pos["canonical_key"]
                if key in refreshed:
                    signals[key] = forecast_exit(
                        conn, pos, acc, mode=forecast_exit_mode, is_etf=parse_symbol(key).is_etf,
                        day=expected_td, now=decision_at, equity=float(summary["total_equity"]),
                    )

    for p in positions:
        sym = p["canonical_key"]
        name = p["name"]
        if sym not in refreshed:
            hold_diagnostics.append({"symbol": sym, "name": name, "in_top_rank": None,
                                     "reason": "持仓报价未更新，暂停此标的自动委托"})
            continue
        last_px = float(p["last_price"])
        avg_cost = float(p["avg_cost"]) or last_px
        raw_pnl = p.get("unrealized_pnl_pct")
        pnl_pct = round(float(raw_pnl) if raw_pnl is not None else ((last_px / avg_cost - 1.0) * 100.0), 2)
        peak_px = max(float(p.get("peak_price") or 0.0), avg_cost, last_px)
        peak_pnl_pct = round(((peak_px / avg_cost) - 1.0) * 100.0, 2) if avg_cost > 0 else pnl_pct
        dd_from_peak_pct = round(max(0.0, (1.0 - last_px / peak_px) * 100.0), 2) if peak_px > 0 else 0.0
        hold_days = held_sessions(str(p.get("last_buy_date") or ""), expected_td)
        parsed_pos = parse_symbol(sym)
        rk_info = all_ranks.get(sym) or {}
        factor_rank = int(rk_info["rank"]) if rk_info.get("rank") is not None else None
        factor_score = float(rk_info["score"]) if rk_info.get("score") is not None else None
        in_top = factor_rank is not None and factor_rank <= rank_cutoff

        sl = p.get("stop_loss_price")
        tp = p.get("take_profit_price")
        total_qty = int(p["total_qty"])
        avail_qty = int(p["available_qty"])

        action, _sell_frac, reason = evaluate_holding_exit(
            pnl_pct,
            in_top,
            policy,
            hit_stop_price=(sl is not None and last_px <= float(sl)),
            hit_tp_price=(tp is not None and last_px >= float(tp)),
            rank_cutoff=rank_cutoff,
            is_etf=parsed_pos.is_etf,
            peak_pnl_pct=peak_pnl_pct,
            drawdown_from_peak_pct=dd_from_peak_pct,
            regime=regime_key,
            factor_rank=factor_rank,
            deep_rank_cutoff=deep_rank_cutoff,
            factor_score=factor_score,
            hold_days=hold_days,
            has_fundamental_risk=(sym in fund_risk_syms),
            rank_available=factor_rank is not None,
        )
        if sym in short_exits and action != "sell_full":
            action, reason = "sell_full", short_exits[sym]
        if action == "sell_full":
            sell_qty = avail_qty
        elif action == "sell_half":
            sell_qty = max(1, (avail_qty // 2 // 100) * 100) if avail_qty >= 200 else max(1, avail_qty // 2)
        else:
            sell_qty = 0

        # A forecast must never weaken an existing stop or cause a second order.
        signal = signals.get(sym)
        if signal and (signal.get("already_reduced") or signal.get("avoid_add")):
            exiting_syms.add(sym)
        if signal and signal["triggered"]:
            if signal["qty"] > sell_qty:
                sell_qty, reason = signal["qty"], signal["note"]
            elif sell_qty > 0:
                signal["note"] += "。本次按原有退出条件执行，不叠加卖出"
        if not reason:
            rk_disp = factor_rank
            hold_reason = (
                f"仍居多因子前 #{rk_disp}（浮盈亏 {pnl_pct:+.2f}% · 最高 {peak_pnl_pct:+.1f}% · 持仓{hold_days}日），继续持有"
                if in_top
                else f"位于排名缓冲带 #{rk_disp}（前 {deep_rank_cutoff} 内 · 浮盈亏 {pnl_pct:+.2f}% · 最高 {peak_pnl_pct:+.1f}% · 回撤 -{dd_from_peak_pct:.1f}% · 持仓{hold_days}日），暂保留控换手"
            )
            if factor_rank is None:
                hold_reason = f"无可执行排名，检查持仓风控（浮盈亏 {pnl_pct:+.2f}%），本次未触发"
            hold_diagnostics.append(
                {
                    "symbol": sym,
                    "name": name,
                    "pnl_pct": pnl_pct,
                    "peak_pnl_pct": peak_pnl_pct,
                    "drawdown_from_peak_pct": dd_from_peak_pct,
                    "factor_rank": rk_disp,
                    "hold_days": hold_days,
                    "in_top_rank": in_top,
                    "reason": hold_reason,
                }
            )
            continue

        exiting_syms.add(sym)
        if avail_qty <= 0:
            skipped_t1.append(
                {
                    "symbol": sym,
                    "name": name,
                    "total_qty": total_qty,
                    "reason": f"{reason}；受 A股 T+1 限制今日买入冻结，下一交易日解锁后需重新评估",
                }
            )
        elif sell_qty > 0:
            est_val = round(sell_qty * last_px, 2)
            sell_plan.append(
                {
                    "symbol": sym,
                    "name": name,
                    "side": "sell",
                    "qty": sell_qty,
                    "ref_price": last_px,
                    "est_amount": est_val,
                    "reason": reason,
                }
            )

    if trim_excess and risk["can_trim"]:
        portfolio.trim_excess(positions, groups, equity, risk, sell_plan, already_trimmed)
        if risk["trimmed"]:
            exiting_syms.update(s["symbol"] for s in sell_plan)
            hold_diagnostics = [h for h in hold_diagnostics if h["symbol"] not in exiting_syms]
            gate["reasons"].append("本轮主动降险，暂停新增仓位")
            gate["allow_buy"] = allow_buy = False
    elif trim_excess:
        risk["notes"].append("输入校验未通过，已跳过主动降险")
    projected_cash = float(summary["cash"]) + sum(
        sell_amounts(s["ref_price"], s["qty"], acc, parse_symbol(s["symbol"]).is_etf)[-1] for s in sell_plan)
    by_group = portfolio.exposure(positions, groups, sell_plan)
    projected_mv = sum(by_group.values())
    equity = max(1., projected_cash + projected_mv)
    sector_cap = equity * risk["industry_limit_pct"] / 100
    if risk["valid"] and projected_mv > equity * target_total_pct / 100:
        risk["unresolved"].append(f"总仓超限 ¥{projected_mv-equity*target_total_pct/100:,.0f}")
    for group, amount in by_group.items():
        if group != "待核验" and amount > sector_cap:
            risk["unresolved"].append(f"{group}超限 ¥{amount-sector_cap:,.0f}")
    if risk["unresolved"]:
        if not trim_excess:
            risk["notes"].append("主动降险未开启，超限不触发额外卖出")
        elif risk["can_trim"]:
            risk["notes"].append("超限部分按 1 个百分点缓冲、可卖股数及当日已减仓记录处理")
            for pos in positions:
                sym = pos["canonical_key"]
                if pos["locked_today_qty"] and (by_group[groups[sym]] > sector_cap
                                               or projected_mv > equity * target_total_pct / 100):
                    risk["notes"].append(f"{sym} T+1 冻结 {pos['locked_today_qty']} 股")
    cur_pos_pct = (projected_mv / equity) * 100.0
    buy_budget = max(0.0, equity * (target_total_pct / 100.0) - projected_mv)
    buy_budget = min(buy_budget, projected_cash * 0.98) if allow_buy else 0.0
    min_order_notional = max(2000.0, equity * 0.015)
    regime_note = (
        f"{regime_note} · 最终上限 {target_total_pct:.1f}% · 卖后仓位 {cur_pos_pct:.1f}% · 买入预算 ¥{buy_budget:,.0f}"
    )

    candidates: list[dict[str, Any]] = []
    anti_chase_skipped: list[str] = []
    meta_gate_skipped: list[str] = []
    sym_meta_sigs: dict[str, Any] = meta_gate.get("symbol_signals") or {}
    for pick in top_picks if allow_buy else []:
        sym = pick["canonical_key"]
        parsed_pick = parse_symbol(sym)
        if parsed_pick.is_index:
            continue
        if sym in exiting_syms:
            continue
        if sym not in groups or sym in risk_flags:
            risk["skipped"].append(f"{sym} 行业或基本面未核验、存在风险")
            continue
        vol = pick.get("ann_vol_20d_pct")
        if type(vol) not in (float, int) or not math.isfinite(vol) or vol <= 0:
            risk["skipped"].append(f"{sym} 波动率缺失")
            continue
        ret5 = float(pick.get("ret_5d_pct") or 0.0)
        if anti_chase_enabled and ret5 > policy.anti_chase_5d_pct:
            anti_chase_skipped.append(f"{pick['name']}({sym}, 5日{ret5:+.1f}%)")
            continue
        msig = sym_meta_sigs.get(sym)
        if meta_gate.get("active") and msig and msig.get("gate_action") == "veto_buy":
            meta_gate_skipped.append(
                f"{pick['name']}({sym}, Meta-Alpha 5维强看空 {float(msig.get('expected_return_pct') or 0):+.2f}%)"
            )
            continue
        existing = pos_by_sym.get(sym)
        existing_mv = 0.0 if not existing else float(existing["market_value"])
        if existing_mv >= equity * (max_single_pct * 0.85 / 100.0):
            risk["skipped"].append(f"{sym} 已接近单标上限")
            continue
        candidates.append(pick)

    buy_plan: list[dict[str, Any]] = []
    risk["max_roundtrip_bps"] = acc["max_roundtrip_bps"]
    risk["cost_rejections"] = []
    ai_sigs = _get_recent_ai_signals([c["canonical_key"] for c in candidates], expected_td) if candidates else {}
    rem_budget = buy_budget
    slots = min(len(candidates), top_n)
    for pick in candidates:
        if len(buy_plan) >= slots or rem_budget < min_order_notional:
            break
        sym = pick["canonical_key"]
        parsed_pick = parse_symbol(sym)
        dec = 3 if parsed_pick.is_etf else 2
        px = round(float(pick.get("last_close") or 0.0), dec)
        if px <= 0:
            continue
        existing = pos_by_sym.get(sym)
        existing_mv = 0.0 if not existing else float(existing["market_value"])
        single_cap_left = max(0.0, equity * (max_single_pct * 0.92 / 100.0) - existing_mv)
        msig = sym_meta_sigs.get(sym)
        boost_mult = 1.15 if (meta_gate.get("active") and msig and msig.get("gate_action") == "boost_buy") else 1.0
        aisig = ai_sigs.get(sym)
        ai_tag = ""
        if aisig:
            ai_dir = str(aisig.get("direction") or "")
            ai_prob = aisig.get("up_probability")
            if ai_dir == "bullish" and (ai_prob is None or float(ai_prob) >= 0.60):
                boost_mult = min(1.20, boost_mult * 1.08)
                ai_tag = f" · AI研判看多({aisig.get('source_engine')})"
            elif ai_dir == "bearish" and (ai_prob is None or float(ai_prob) <= 0.38):
                boost_mult = max(0.75, boost_mult * 0.82)
                ai_tag = f" · AI研判谨慎缩仓({aisig.get('source_engine')})"
        group = groups[sym]
        remaining_sector = max(0., sector_cap - by_group[group])
        vol_scale = min(1., risk["target_vol_pct"] / pick["ann_vol_20d_pct"])
        weight_cap = min(target_total_pct / slots * boost_mult, max_single_pct * .92) * vol_scale
        alloc = min(equity * weight_cap / 100 - existing_mv, rem_budget, single_cap_left, remaining_sector)
        if short_name:
            alloc = min(alloc, pick["short_budget"], equity*.05, pick["short_max_qty"]*px*1.002)
        if remaining_sector < min_order_notional:
            risk["skipped"].append(f"{sym} {group}剩余额度不足")
            continue
        if alloc < max(min_order_notional, px * 1.002):
            risk["skipped"].append(f"{sym} 波动调整后额度不足")
            continue

        raw_shares = int(alloc // (px * 1.002))
        qty = (raw_shares // 100) * 100
        if qty <= 0 and allow_odd_lots and (px * 100.0 > alloc) and raw_shares >= 1:
            qty = raw_shares
        if qty <= 0 or (qty * px) < min_order_notional:
            continue

        if short_name:
            from .shadow_execution import _board
            lot, step, _, maximum = _board(sym)
            if qty<lot or qty>maximum or qty%step:
                risk["skipped"].append(f"{sym} 短线整手与容量限制")
                continue
        est_amt = round(qty * px, 2)
        estimate = roundtrip(px, qty, acc, parsed_pick.is_etf)
        if estimate["roundtrip_bps"] > acc["max_roundtrip_bps"] + 1e-9:
            risk["cost_rejections"].append({"symbol": sym, "qty": qty, **estimate})
            risk["skipped"].append(f"{sym} 同价往返成本 {estimate['roundtrip_bps']:.2f} bp 超过上限")
            continue
        if estimate["cash_required"] > alloc:
            risk["skipped"].append(f"{sym} 含费金额超出额度")
            continue
        rem_budget -= estimate["cash_required"]
        by_group[group] += est_amt
        sl_px, tp_px = entry_levels(px, parsed_pick.is_etf, policy)
        strategy_label = "多因子"
        if short_name:
            sl_px = max(sl_px,round(px*.95,dec))
            strategy_label = f"[{short_name}@{gate['version_id'][:12]}] 短线"
        meta_tag = (
            f" · Meta-Alpha 5维共振看多({float(msig.get('expected_return_pct') or 0):+.1f}%)"
            if boost_mult > 1.0 and msig
            else ""
        )
        buy_plan.append(
            {
                "symbol": sym,
                "name": pick["name"],
                "side": "buy",
                **({"short_version":gate["version_id"], "short_strategy":short_name,
                    "short_cash_limit":alloc} if short_name else {}),
                "qty": qty,
                "ref_price": px,
                "est_amount": est_amt, **estimate,
                "industry": group, "ann_vol_20d_pct": pick["ann_vol_20d_pct"],
                "vol_scale": round(vol_scale, 4), "score": pick["score"],
                "ret_5d_pct": pick.get("ret_5d_pct"),
                "stop_loss_price": sl_px,
                "take_profit_price": tp_px,
                "reason": f"{strategy_label}排名 #{pick['rank']}（评分 {pick['score']} · 5日 {float(pick.get('ret_5d_pct') or 0):+.2f}%{meta_tag}{ai_tag}） · {group} · 波动缩放 {vol_scale:.0%}",
            }
        )

    if allow_buy and not candidates and risk["skipped"]:
        gate["allow_buy"] = allow_buy = False
        gate["reasons"].append("候选经行业、仓位及风险过滤后无可买标的")
    risk["estimated_roundtrip"] = round(sum(b["roundtrip_cost"] for b in buy_plan), 2)
    risk["estimated_sell_cost"] = round(sum(
        s["qty"] * s["ref_price"] - sell_amounts(s["ref_price"], s["qty"], acc, parse_symbol(s["symbol"]).is_etf)[-1]
        for s in sell_plan), 2)
    risk["industry_by_symbol"] = groups
    risk["projected_groups"] = {k: round(v/equity*100, 2) for k,v in by_group.items() if v > 0}
    risk["projected_pct"] = round(sum(by_group.values())/equity*100, 2)
    executed: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []

    # Persist the decision before execution, including refusals with no orders.
    # A null result on a non-preview run indicates interrupted execution.
    _, now_iso = _today_cst()
    audit_plan = {
        "portfolio_risk": risk, "forecast_version": "paired-v1", "forecast_exit_mode": forecast_exit_mode, "forecast_exits": list(signals.values()),
        "mode": mode, "top_n": top_n, "industry_neutralize": industry_neutralize,
        "sentiment_date": sent_date, "sentiment_score": sent_score, "cycle_stage": cycle_stage,
        "factors": [f.get("name") for f in (screener.get("active_factors") or []) if isinstance(f, dict)],
        "weight_method": screener.get("weight_method"),
        "factor_weights": {f["name"]: f["weight_raw"] for f in screener.get("active_factors") or []
                           if isinstance(f, dict) and f.get("name") and "weight_raw" in f},
        "factor_weights_pct": {f["name"]: f.get("weight_pct") for f in screener.get("active_factors") or []
                               if isinstance(f, dict) and f.get("name")},
        "fundamental_risks": sorted(fund_risk_syms),
        "research_ranks": screener.get("all_ranks") or {},
        "meta_gate_skipped": meta_gate_skipped, "anti_chase_skipped": anti_chase_skipped,
        "buy_plan": buy_plan, "sell_plan": sell_plan, "skipped_t1": skipped_t1,
    }
    with _connect() as conn:
        audit_id = conn.execute(
            """INSERT INTO paper_rebalance_audit
               (account_id, created_at, dry_run, model_type, pool_id, gate_json, plan_json)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (account_id, now_iso, int(dry_run), short_name or model_type, pool_id,
             json.dumps(gate, ensure_ascii=False), json.dumps(audit_plan, ensure_ascii=False)),
        ).lastrowid

    if not dry_run:
        for order_req in [*sell_plan, *(buy_plan if allow_buy else [])]:
            if order_req["side"] == "buy" and blocked:
                blocked.append({"symbol": order_req["symbol"], "side": "buy", "detail": "前序委托被拒，暂停后续买入"})
                continue
            try:
                res = place_paper_order(
                    account_id=account_id,
                    symbol=order_req["symbol"],
                    side=order_req["side"],
                    qty=int(order_req["qty"]),
                    price=float(order_req["ref_price"]),
                    stop_loss_price=order_req.get("stop_loss_price"),
                    take_profit_price=order_req.get("take_profit_price"),
                    source="auto_quant",
                    rationale=f"[量化自动调仓 #{audit_id} · {gate['version']}] {order_req['reason']}",
                    name=order_req.get("name"), portfolio_guard=guard,
                )
                executed.append(res["order"])
                guard["last_order"] = res["order"]["id"]
            except ValueError as exc:
                blocked.append({"symbol": order_req["symbol"], "side": order_req["side"], "detail": str(exc)})

        with _connect() as conn:
            conn.execute(
                "UPDATE paper_rebalance_audit SET result_json = ? WHERE id = ?",
                (json.dumps({"executed_orders": executed, "blocked": blocked}, ensure_ascii=False), audit_id),
            )

    no_trade_reasons: list[str] = []
    if not sell_plan and positions and not skipped_t1 and not stale_positions:
        no_trade_reasons.append("本次持仓未触发可用的退出条件。")
    if not allow_buy:
        no_trade_reasons.extend(gate["reasons"])
    elif not buy_plan:
        if buy_budget < min_order_notional:
            no_trade_reasons.append(
                f"当前总仓位 {cur_pos_pct:.1f}% 已接近今日「{cycle_stage}」情绪控仓上限 {target_total_pct:.0f}%，剩余可用买入预算 ¥{buy_budget:,.0f} 低于最小单笔门槛 ¥{min_order_notional:,.0f}，故不新增买入。"
            )
        elif risk["cost_rejections"]:
            no_trade_reasons.append(f"有 {len(risk['cost_rejections'])} 笔预计往返成本超限，过滤后没有可执行买单。")
        elif not candidates:
            no_trade_reasons.append("持仓、退出、行业、波动或信号过滤后暂无可买标的。")
        else:
            no_trade_reasons.append("动态额度或可买股数不足，保留现金。")

    # Resolve entry sources only after the audit's executed order IDs are committed.
    final_snapshot = get_account_snapshot(account_id)

    return {
        **({"intraday_guard": guard, "intraday_picks": top_picks} if intraday_preview and dry_run else {}),
        "dry_run": dry_run,
        "rebalance_mode": mode,
        "model_type": model_type,
        "industry_neutralize": bool(industry_neutralize),
        "regime_moe": screener.get("regime_moe"),
        "policy_parity": screener["backtest"].get("policy_parity") if isinstance(screener.get("backtest"), dict) else None,
        "audit_id": audit_id,
        "execution_gate": gate, "portfolio_risk": risk,
        "forecast_exit_mode": forecast_exit_mode,
        "forecast_exits": list(signals.values()),
        "mtm_refreshed": not stale_positions,
        "mtm_risk_alerts": mtm_alerts,
        "prereq_steps": prereq_steps,
        "data_freshness_ok": not gate["freshness_issues"],
        "freshness_warning": "；".join(gate["freshness_issues"]),
        "hold_diagnostics": hold_diagnostics,
        "no_trade_reasons": no_trade_reasons,
        "pool_id": pool_id,
        "pool_label": screener.get("pool_label"),
        "sentiment_trade_date": sent_date,
        "cycle_stage": cycle_stage,
        "sentiment_score": sent_score,
        "target_total_pct": round(target_total_pct, 1),
        "regime_note": regime_note,
        "anti_chase_skipped": anti_chase_skipped,
        "meta_gate": {k: v for k, v in meta_gate.items() if k != "symbol_signals"},
        "meta_gate_skipped": meta_gate_skipped,
        "sell_plan": sell_plan,
        "buy_plan": buy_plan,
        "skipped_t1": skipped_t1,
        "executed_orders": executed,
        "blocked": blocked,
        "snapshot": final_snapshot,
    }
