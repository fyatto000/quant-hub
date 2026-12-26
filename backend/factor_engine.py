from __future__ import annotations

import ast
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

import numpy as np
import pandas as pd

from .config import DATA_DIR, DB_PATH
from .evolution_versions import record_change

CST = timezone(timedelta(hours=8))

_FACTOR_DB_INITIALIZED = False

SAFE_BUILTINS: dict[str, Any] = {
    "abs": abs,
    "min": min,
    "max": max,
    "sum": sum,
    "len": len,
    "range": range,
    "round": round,
    "float": float,
    "int": int,
    "bool": bool,
    "enumerate": enumerate,
    "zip": zip,
}

BLOCKED_NAMES = {
    "__import__",
    "eval",
    "exec",
    "compile",
    "open",
    "input",
    "globals",
    "locals",
    "vars",
    "dir",
    "getattr",
    "setattr",
    "delattr",
    "breakpoint",
    "os",
    "sys",
    "subprocess",
    "pathlib",
    "socket",
    "httpx",
    "requests",
    "urllib",
}


# Attribute allowlist. A blocklist cannot work: pandas exposes modules, file readers and writers.
# agg, transform, pipe, eval and query are left out because they accept method names as strings.
ALLOWED_ATTRS = frozenset("""
abs add all any apply arange arctan argmax argmin array asarray astype at bool_ clip columns
concatenate copy corr count cov cummax cummin cumprod cumsum DataFrame diff div divide dot dropna
dtype e empty ewm exp expanding expm1 ffill fillna finfo float32 float64 floor full full_like ge gt
iat idxmax idxmin iloc index inf int32 int64 isfinite isinf isna isnan isnull kurt le len loc log
log10 log1p log2 lt mask max maximum mean median min minimum mod mul multiply nan nan_to_num
nanmax nanmean nanmedian nanmin nanpercentile nanquantile nanstd nansum nanvar ndim ne notna
notnull ones ones_like pct_change percentile pi pow power prod quantile rank replace reset_index
rolling round sem Series shape shift sign sin cos size skew sqrt square std sub subtract sum tanh
to_numpy tolist true_divide values var where zeros zeros_like
""".split())


class FactorSecurityError(ValueError):
    """Raised when generated factor code violates AST sandbox rules."""


class LookaheadBiasError(ValueError):
    """Raised when generated factor fails causal truncation invariance."""


class FactorExecutionError(ValueError):
    """Raised when factor code crashes or produces unusable output."""


SEED_FACTORS: list[dict[str, str]] = [
    {
        "name": "mom_20_rev_5",
        "title": "中期动量扣减短期过热",
        "hypothesis": "A股与ETF兼具20日趋势延续与5日短期过度拉升均值回归特征，扣减5日超买涨幅可降低追高回撤。",
        "code": (
            "def compute_factor(df):\n"
            "    c = df['close'].astype(float)\n"
            "    mom20 = c.pct_change(20)\n"
            "    rev5 = c.pct_change(5)\n"
            "    return mom20 - 0.5 * rev5\n"
        ),
    },
    {
        "name": "vol_price_corr_20",
        "title": "20日量价齐升协同度",
        "hypothesis": "过去20日收盘价与对数成交量的正相关越强，说明放量上涨、缩量整理资金承接越健康。",
        "code": (
            "def compute_factor(df):\n"
            "    c = df['close'].astype(float)\n"
            "    v = np.log1p(df['volume'].clip(lower=0.0).astype(float))\n"
            "    return c.rolling(20, min_periods=10).corr(v)\n"
        ),
    },
    {
        "name": "low_vol_trend_60",
        "title": "60日低波风险调整动量",
        "hypothesis": "等幅上涨下波动率越低的稳步趋势更容易跑赢高波动情绪炒作标的。",
        "code": (
            "def compute_factor(df):\n"
            "    c = df['close'].astype(float)\n"
            "    ret60 = c.pct_change(60)\n"
            "    vol20 = c.pct_change().rolling(20, min_periods=10).std()\n"
            "    return ret60 / (vol20 + 1e-6)\n"
        ),
    },
    {
        "name": "ma_bull_align",
        "title": "多周期均线多头排列强度",
        "hypothesis": "MA5相对MA20以及MA20相对MA60的正向离散度反映中期资金一致性趋势结构。",
        "code": (
            "def compute_factor(df):\n"
            "    c = df['close'].astype(float)\n"
            "    ma5 = c.rolling(5, min_periods=3).mean()\n"
            "    ma20 = c.rolling(20, min_periods=10).mean()\n"
            "    ma60 = c.rolling(60, min_periods=20).mean()\n"
            "    return (ma5 - ma20) / (ma20 + 1e-8) + 0.5 * (ma20 - ma60) / (ma60 + 1e-8)\n"
        ),
    },
    {
        "name": "money_flow_efficiency",
        "title": "10日放量推升效率",
        "hypothesis": "成交额放大时对应的正向收益效率越高，代表主力主动净买入推升动越充足。",
        "code": (
            "def compute_factor(df):\n"
            "    c = df['close'].astype(float)\n"
            "    amt = df['amount'].clip(lower=0.0).astype(float)\n"
            "    rel_amt = amt / (amt.rolling(20, min_periods=5).mean() + 1e-8)\n"
            "    return (c.pct_change() * rel_amt).rolling(10, min_periods=5).mean()\n"
        ),
    },
    {
        "name": "drawdown_recovery_40",
        "title": "40日高点近端强势度",
        "hypothesis": "距40日滚动高点回撤小且近10日仍维持正斜率的标的，筹码抛压较轻、资金强势。",
        "code": (
            "def compute_factor(df):\n"
            "    c = df['close'].astype(float)\n"
            "    hi40 = c.rolling(40, min_periods=10).max()\n"
            "    return (c / (hi40 + 1e-8)) * (1.0 + c.pct_change(10))\n"
        ),
    },
    {
        "name": "overreaction_rev_rsi",
        "title": "过度反应反转",
        "hypothesis": "Vibe-Trading Alpha Zoo：基于14日EMA RSI与10日滚动收益Z-Score捕捉短期过度抛售反转，并结合60日均线稳态门控规避下跌飞刀。",
        "category": "alpha_zoo",
        "code": (
            "def compute_factor(df):\n"
            "    c = df['close'].astype(float)\n"
            "    diff = c.diff()\n"
            "    gain = diff.clip(lower=0.0).ewm(span=14, min_periods=5, adjust=False).mean()\n"
            "    loss = (-diff).clip(lower=0.0).ewm(span=14, min_periods=5, adjust=False).mean()\n"
            "    rsi = 100.0 - 100.0 / (1.0 + gain / (loss + 1e-8))\n"
            "    ret10 = c.pct_change(10)\n"
            "    ret_mu = ret10.rolling(60, min_periods=20).mean()\n"
            "    ret_sd = ret10.rolling(60, min_periods=20).std()\n"
            "    z10 = ((ret10 - ret_mu) / (ret_sd + 1e-6)).clip(-3.0, 3.0)\n"
            "    ma60 = c.rolling(60, min_periods=20).mean()\n"
            "    trend_gate = ((c / (ma60 + 1e-8)) - 0.92).clip(lower=0.0, upper=0.20) * 3.0 + 0.40\n"
            "    return ((50.0 - rsi) / 50.0 - 0.5 * z10) * trend_gate\n"
        ),
    },
    {
        "name": "low_vol_stability_30",
        "title": "低波防卫异象",
        "hypothesis": "Vibe-Trading Alpha Zoo：融合AQR低波防卫与30日路径效率系数，惩罚高下行半方差标的、偏好稳健慢牛结构。",
        "category": "alpha_zoo",
        "code": (
            "def compute_factor(df):\n"
            "    c = df['close'].astype(float)\n"
            "    ret = c.pct_change()\n"
            "    down_vol = ret.clip(upper=0.0).rolling(30, min_periods=12).std()\n"
            "    path_eff = (c - c.shift(30)).abs() / (c.diff().abs().rolling(30, min_periods=12).sum() + 1e-8)\n"
            "    return path_eff / (down_vol + 1e-4)\n"
        ),
    },
    {
        "name": "squeeze_carry_breakout",
        "title": "缩量整理突破",
        "hypothesis": "Vibe-Trading Alpha Zoo：通过10/40日真实波幅收敛识别筹码压缩，结合适度放量确认与15日风险调整动量筛选蓄势启动标的。",
        "category": "alpha_zoo",
        "code": (
            "def compute_factor(df):\n"
            "    c = df['close'].astype(float)\n"
            "    h = df['high'].astype(float)\n"
            "    l = df['low'].astype(float)\n"
            "    v = df['volume'].clip(lower=0.0).astype(float)\n"
            "    tr = (h - l) / (c.shift(1) + 1e-8)\n"
            "    tr10 = tr.rolling(10, min_periods=5).mean()\n"
            "    tr40 = tr.rolling(40, min_periods=15).mean()\n"
            "    squeeze = (1.0 - tr10 / (tr40 + 1e-6)).clip(-1.0, 1.0)\n"
            "    vol_ratio = (v.rolling(5, min_periods=3).mean() / (v.rolling(20, min_periods=8).mean() + 1e-8)).clip(0.5, 2.5)\n"
            "    drift15 = c.pct_change(15).clip(-0.35, 0.35)\n"
            "    return squeeze * vol_ratio + 0.5 * drift15 / (tr40 + 1e-4)\n"
        ),
    },
]


def _connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def init_factor_db() -> None:
    global _FACTOR_DB_INITIALIZED
    if _FACTOR_DB_INITIALIZED and DB_PATH.exists():
        return
    now_iso = datetime.now(CST).isoformat(timespec="seconds")
    with _connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS factors (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                category TEXT NOT NULL,
                hypothesis TEXT NOT NULL,
                code TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'candidate',
                round_no INTEGER,
                parent_id INTEGER,
                metrics_json TEXT,
                feedback TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS rd_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                pool_id TEXT NOT NULL,
                llm_model TEXT NOT NULL,
                rounds INTEGER NOT NULL,
                promoted_count INTEGER NOT NULL DEFAULT 0,
                summary_json TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        if "daily_key" not in {r[1] for r in conn.execute("PRAGMA table_info(factors)")}:
            conn.execute("ALTER TABLE factors ADD COLUMN daily_key TEXT")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_daily_factor ON factors(daily_key)")
        existing_names = {
            r["name"] for r in conn.execute("SELECT name FROM factors").fetchall()
        }
        for seed in SEED_FACTORS:
            if seed["name"] in existing_names:
                continue
            conn.execute(
                """
                INSERT INTO factors (
                    name, title, category, hypothesis, code, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'active', ?, ?)
                """,
                (
                    seed["name"],
                    seed["title"],
                    seed.get("category", "seed"),
                    seed["hypothesis"],
                    seed["code"],
                    now_iso,
                    now_iso,
                ),
            )
        conn.commit()
    _FACTOR_DB_INITIALIZED = True


def _extract_signed_int(node: ast.AST) -> int | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return int(node.value)
    if (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, ast.USub)
        and isinstance(node.operand, ast.Constant)
        and isinstance(node.operand.value, (int, float))
    ):
        return -int(node.operand.value)
    return None


def validate_factor_ast(code: str) -> None:
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        raise FactorSecurityError(f"语法错误: {exc}") from exc

    has_fn = False
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            raise FactorSecurityError("禁止在因子代码中使用 import 语句")
        if isinstance(node, ast.Attribute):
            if node.attr.startswith("_"):
                raise FactorSecurityError(f"禁止访问私有/双下划线属性: {node.attr}")
            if node.attr in ("bfill", "backfill"):
                raise FactorSecurityError(f"禁止使用未来填充方法: {node.attr}")
            if node.attr not in ALLOWED_ATTRS:
                raise FactorSecurityError(f"不在因子可用函数清单内: {node.attr}")
        if isinstance(node, ast.While):
            raise FactorSecurityError("禁止使用 while 循环，请改用 rolling / ewm")
        if isinstance(node, ast.Name):
            if node.id.startswith("__") or node.id in BLOCKED_NAMES:
                raise FactorSecurityError(f"禁止使用受限标识符: {node.id}")
        if isinstance(node, ast.FunctionDef) and node.name == "compute_factor":
            has_fn = True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            method = node.func.attr
            if method == "apply" and not (node.args and isinstance(node.args[0], ast.Lambda)):
                raise FactorSecurityError("apply 的第一个参数必须直接写成 lambda")
            if method == "shift":
                arg = node.args[0] if node.args else None
                for kw in node.keywords:
                    if kw.arg == "periods":
                        arg = kw.value
                val = _extract_signed_int(arg) if arg is not None else None
                if val is not None and val < 0:
                    raise FactorSecurityError(f"检测到未来函数 shift({val})，严禁使用负偏移")
            if method == "fillna":
                for kw in node.keywords:
                    if (
                        kw.arg == "method"
                        and isinstance(kw.value, ast.Constant)
                        and kw.value.value in ("bfill", "backfill")
                    ):
                        raise FactorSecurityError("检测到 fillna(method='bfill') 未来函数")

    if not has_fn:
        raise FactorSecurityError("因子代码必须定义顶层函数 def compute_factor(df):")


def execute_factor_safe(code: str, df: pd.DataFrame) -> pd.Series:
    validate_factor_ast(code)
    namespace: dict[str, Any] = {"__builtins__": SAFE_BUILTINS, "np": np, "pd": pd}
    try:
        exec(compile(code, "<factor>", "exec"), namespace)
        fn = namespace.get("compute_factor")
        if not callable(fn):
            raise FactorExecutionError("未找到可调用的 compute_factor(df)")
        df_in = df[["open", "high", "low", "close", "volume", "amount"]].copy().reset_index(drop=True)
        out = fn(df_in)
    except (FactorSecurityError, FactorExecutionError):
        raise
    except Exception as exc:
        raise FactorExecutionError(f"因子执行报错: {exc}") from exc

    if isinstance(out, pd.DataFrame):
        if out.shape[1] != 1:
            raise FactorExecutionError("compute_factor(df) 必须返回一维 Series，而不是多列 DataFrame")
        out = out.iloc[:, 0]

    try:
        ser = pd.Series(out, index=df_in.index, dtype="float64")
    except Exception as exc:
        raise FactorExecutionError(f"返回值无法转为长度 {len(df_in)} 的 float64 Series: {exc}") from exc

    if len(ser) != len(df_in):
        raise FactorExecutionError(f"输出长度 {len(ser)} 与输入长度 {len(df_in)} 不一致")

    ser = ser.replace([np.inf, -np.inf], np.nan)
    return ser


def _probe_worker(pipe, code: str, df: pd.DataFrame) -> None:
    try:
        execute_factor_safe(code, df)
        pipe.send(None)
    except Exception as exc:
        pipe.send(str(exc)[:300])


def probe_factor(code: str, df: pd.DataFrame, timeout_s: float = 30.0) -> None:
    """Run new model-written code once in a killable process before it reaches the server process."""
    import multiprocessing as mp

    validate_factor_ast(code)
    ctx = mp.get_context("spawn")
    parent, child = ctx.Pipe(duplex=False)
    proc = ctx.Process(target=_probe_worker, args=(child, code, df), daemon=True)
    proc.start()
    child.close()
    try:
        if not parent.poll(timeout_s):
            raise FactorExecutionError(f"因子试运行超过 {timeout_s:.0f} 秒，已终止")
        try:
            error = parent.recv()
        except EOFError as exc:
            raise FactorExecutionError("因子试运行进程异常退出") from exc
        if error:
            raise FactorExecutionError(error)
    finally:
        if proc.is_alive():
            proc.kill()
        proc.join(5)
        parent.close()


def verify_no_lookahead(code: str, frames: dict[str, pd.DataFrame], cut_bars: int = 10) -> None:
    checked = 0
    for sym, df in frames.items():
        if len(df) < 120:
            continue
        s_full = execute_factor_safe(code, df).iloc[:-cut_bars].reset_index(drop=True)
        s_trunc = execute_factor_safe(code, df.iloc[:-cut_bars].reset_index(drop=True)).reset_index(drop=True)

        na_full = s_full.isna().to_numpy()
        na_trunc = s_trunc.isna().to_numpy()
        if not np.array_equal(na_full, na_trunc):
            raise LookaheadBiasError(
                f"检测到未来函数泄露 ({sym}): 截断最后 {cut_bars} 天后有效值/缺失值位置发生变化，疑似使用了全样本统计量"
            )

        valid_mask = ~na_full
        if np.any(valid_mask):
            diff = np.abs(s_full.to_numpy()[valid_mask] - s_trunc.to_numpy()[valid_mask])
            max_diff = float(np.max(diff))
            if max_diff > 1e-8:
                raise LookaheadBiasError(
                    f"检测到未来函数泄露 ({sym}): 截断前后历史因子值偏差达 {max_diff:.3e}，疑似使用了全局 mean/std/max 或前瞻切片"
                )
        checked += 1
        if checked >= 3:
            break

    if checked == 0:
        raise FactorExecutionError("样本数据不足（少于120个交易日），无法执行防未来函数校验")


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    raw_metrics = d.get("metrics_json")
    try:
        d["metrics"] = json.loads(raw_metrics) if raw_metrics else None
    except Exception:
        d["metrics"] = None
    return d


def list_factors(status: str | None = None) -> list[dict[str, Any]]:
    init_factor_db()
    with _connect() as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM factors WHERE status = ? ORDER BY id DESC",
                (status,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM factors ORDER BY id DESC").fetchall()
    return [_row_to_dict(r) for r in rows]


def get_active_factors() -> list[dict[str, Any]]:
    return list_factors(status="active")


def update_factor_metrics(factor_id: int, metrics: dict[str, Any]) -> None:
    init_factor_db()
    now_iso = datetime.now(CST).isoformat(timespec="seconds")
    with _connect() as conn:
        conn.execute(
            "UPDATE factors SET metrics_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(metrics, ensure_ascii=False), now_iso, factor_id),
        )
        conn.commit()


def save_factor(
    *,
    name: str,
    title: str,
    category: str,
    hypothesis: str,
    code: str,
    status: str,
    metrics: dict[str, Any] | None = None,
    feedback: str | None = None,
    round_no: int | None = None,
    parent_id: int | None = None,
    daily_key: str | None = None,
) -> dict[str, Any]:
    init_factor_db()
    now_iso = datetime.now(CST).isoformat(timespec="seconds")
    metrics_json = json.dumps(metrics, ensure_ascii=False) if metrics is not None else None

    with _connect() as conn:
        unique_name = name.strip()
        exists = conn.execute("SELECT id FROM factors WHERE name = ?", (unique_name,)).fetchone()
        if exists:
            unique_name = f"{unique_name}_{datetime.now(CST).strftime('%H%M%S')}"
        cur = conn.execute(
            """
            INSERT INTO factors (
                name, title, category, hypothesis, code, status, round_no, parent_id,
                metrics_json, feedback, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                unique_name,
                title,
                category,
                hypothesis,
                code,
                status,
                round_no,
                parent_id,
                metrics_json,
                feedback,
                now_iso,
                now_iso,
            ),
        )
        if daily_key:
            conn.execute("UPDATE factors SET daily_key=? WHERE id=?", (daily_key, cur.lastrowid))
        if status == "active":
            record_change(conn, "factor", cur.lastrowid, title, "candidate", "active", feedback or "验证晋升")
        conn.commit()
        row = conn.execute("SELECT * FROM factors WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _row_to_dict(row) if row else {}


def hibernate_factor(factor_id: int, reason: str) -> bool:
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM factors WHERE id=? AND status='active'", (factor_id,)).fetchone()
        if not row or row["name"] in {f["name"] for f in SEED_FACTORS}:
            return False
        if conn.execute("SELECT COUNT(*) FROM factors WHERE status='active'").fetchone()[0] <= 1:
            return False
        conn.execute("UPDATE factors SET status='candidate',updated_at=? WHERE id=?",
                     (datetime.now(CST).isoformat(), factor_id))
        record_change(conn, "factor", factor_id, row["title"], "active", "candidate", reason)
        return True


def toggle_factor_status(factor_id: int) -> dict[str, Any]:
    init_factor_db()
    now_iso = datetime.now(CST).isoformat(timespec="seconds")
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM factors WHERE id = ?", (factor_id,)).fetchone()
        if not row:
            raise ValueError(f"Factor #{factor_id} not found")
        if row["status"] == "rejected":
            raise ValueError("已淘汰因子不能直接启用，请重新研发并验证")
        new_status = "disabled" if row["status"] == "active" else "active"
        conn.execute(
            "UPDATE factors SET status = ?, updated_at = ? WHERE id = ?",
            (new_status, now_iso, factor_id),
        )
        record_change(conn, "factor", factor_id, row["title"], row["status"], new_status, "手动切换")
        conn.commit()
        updated = conn.execute("SELECT * FROM factors WHERE id = ?", (factor_id,)).fetchone()
    return _row_to_dict(updated) if updated else {}


def save_rd_run(
    *,
    pool_id: str,
    llm_model: str,
    rounds: int,
    promoted_count: int,
    summary: dict[str, Any],
) -> dict[str, Any]:
    init_factor_db()
    now_iso = datetime.now(CST).isoformat(timespec="seconds")
    with _connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO rd_runs (pool_id, llm_model, rounds, promoted_count, summary_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (pool_id, llm_model, rounds, promoted_count, json.dumps(summary, ensure_ascii=False), now_iso),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM rd_runs WHERE id = ?", (cur.lastrowid,)).fetchone()
    return dict(row) if row else {}


def list_rd_runs(limit: int = 15) -> list[dict[str, Any]]:
    init_factor_db()
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM rd_runs ORDER BY id DESC LIMIT ?", (max(1, min(limit, 50)),)).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        try:
            d["summary"] = json.loads(d["summary_json"]) if d.get("summary_json") else None
        except Exception:
            d["summary"] = None
        out.append(d)
    return out
