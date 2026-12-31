from __future__ import annotations

import asyncio
import copy
import json
import os
import re
import shutil
import sqlite3
import threading
from contextlib import closing, contextmanager
from time import perf_counter
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import pipeline_audit as audit, research_session
from .trading_calendar import verified_session as is_session, latest_session
from .config import BACKUP_DIR, BACKUP_ROOT, DATA_DIR, DB_PATH
from .meta_alpha import evolve_meta_weights
from .monitor_service import scan_monitor_rules
from .paper_trading import list_paper_accounts, mark_to_market
from .review_db import CST, init_db, settle_due_predictions
from .sentiment_service import fetch_and_save_daily_sentiment

BACKUP_NAME_RE = re.compile(r"^quant_hub_[0-9_a-zA-Z-]+\.db$")
MAX_BACKUPS = 14
# Forward ledgers outside the main database. They cannot be rebuilt from market data.
LEDGERS = ("strategy_lab.db", "shadow_forward.db")
# Captured intraday records, mirrored only when backups go to another location.
CAPTURED = (Path("minute"), Path("p30") / "volume")

TAURIC_DIR = Path.home() / ".tauric" / "tradingagents"
TAURIC_CONFIG_FILE = TAURIC_DIR / "config.json"
TAURIC_CRED_FILE = TAURIC_DIR / "credentials.json"

SUPPORTED_PROVIDERS: tuple[str, ...] = (
    "deepseek",
    "openai",
    "anthropic",
    "google",
    "openrouter",
    "tauric",
)

TASK_KEYS: tuple[str, ...] = (
    "market_quality",
    "sentiment",
    "settle_review",
    "meta_evolve",
    "daily_evolution",
    "strategy_comparison",
    "shadow_forward",
    "paper_mtm",
    "monitor_scan",
    "auto_backup",
)

DEFAULT_SCHEDULER_CFG: dict[str, Any] = {
    "full_evolution": False,
    "enabled": False,
    "interface_only": False,
    "run_time": "15:15",
    "weekdays_only": True,
    "tasks": {
        "sentiment": True,
        "settle_review": True,
        "meta_evolve": True,
        "daily_evolution": False,
        "strategy_comparison": False,
        "shadow_forward": False,
        "market_quality": False,
        "paper_mtm": True,
        "monitor_scan": True,
        "auto_backup": True,
    },
    "last_run_date": None,
    "last_run_at": None,
    "last_trigger": None,
    "last_result": None,
    "scheduled_progress": None,
    "run_history": [],
}

_pipeline_lock = threading.Lock()


def _connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def _read_meta_json(key: str, default: dict[str, Any]) -> dict[str, Any]:
    init_db()
    with closing(_connect()) as conn, conn:
        row = conn.execute("SELECT value FROM app_meta WHERE key = ?", (key,)).fetchone()
    if not row:
        return copy.deepcopy(default)
    try:
        parsed = json.loads(row["value"])
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    return copy.deepcopy(default)


def _write_meta_json(key: str, data: dict[str, Any]) -> None:
    _write_documents({key:data})


def _write_documents(documents):
    """Commit the task claim and schedule checkpoint together."""
    init_db()
    rows = [(k, json.dumps(v, ensure_ascii=False, allow_nan=False)) for k, v in documents.items()]
    with closing(_connect()) as conn, conn:
        conn.executemany("INSERT OR REPLACE INTO app_meta (key,value) VALUES (?,?)", rows)



# ---------------------------------------------------------------------------
# 1. SQLite Online Hot Backup (WAL-safe)
# ---------------------------------------------------------------------------


def _snapshot(source: Path, target: Path) -> None:
    """WAL-safe copy, checked before it takes its final name."""
    tmp = target.with_name(f"{target.name}.{uuid.uuid4().hex[:6]}.tmp")
    try:
        with closing(sqlite3.connect(str(source), timeout=30)) as src, closing(sqlite3.connect(str(tmp))) as dst:
            src.backup(dst)
            if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError(f"备份校验失败: {source.name}")
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def _backup_research(stamp: str) -> dict[str, Any]:
    folder = BACKUP_DIR / "ledgers"
    folder.mkdir(parents=True, exist_ok=True)
    saved = []
    for name in LEDGERS:
        source = DB_PATH.with_name(name)
        if not source.exists():
            continue
        target = folder / f"{source.stem}_{stamp}.db"
        _snapshot(source, target)
        saved.append(target.name)
        for stale in sorted(folder.glob(f"{source.stem}_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)[MAX_BACKUPS:]:
            stale.unlink(missing_ok=True)

    mirrored = 0
    if BACKUP_ROOT:
        today = datetime.now(CST).strftime("%Y-%m-%d")
        for relative in CAPTURED:
            root = DATA_DIR / relative
            for source in root.rglob("*") if root.exists() else ():
                if not source.is_file() or source.name.endswith(("-wal", "-shm", ".tmp")):
                    continue
                if source.suffix == ".sqlite" and source.stem >= today:
                    continue  # Today's tape is still being written.
                target = BACKUP_DIR / "captured" / source.relative_to(DATA_DIR)
                if target.exists() and target.stat().st_mtime >= source.stat().st_mtime:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                if source.suffix == ".sqlite":
                    _snapshot(source, target)
                else:
                    shutil.copy2(source, target)
                mirrored += 1
    return {"ledgers": saved, "mirrored_files": mirrored}


def create_db_backup(tag: str = "manual") -> dict[str, Any]:
    """Create a consistent WAL-safe SQLite snapshot via sqlite3.Connection.backup()."""
    init_db()
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    clean_tag = re.sub(r"[^a-zA-Z0-9-]", "", str(tag or "manual"))[:20] or "manual"
    now = datetime.now(CST)
    ts = now.strftime("%Y%m%d_%H%M%S")
    filename = f"quant_hub_{ts}_{clean_tag}.db"
    target_path = BACKUP_DIR / filename
    if target_path.exists():
        filename = f"quant_hub_{ts}_{clean_tag}_{uuid.uuid4().hex[:4]}.db"
        target_path = BACKUP_DIR / filename

    src: sqlite3.Connection | None = None
    dst: sqlite3.Connection | None = None
    try:
        src = sqlite3.connect(str(DB_PATH), check_same_thread=False)
        dst = sqlite3.connect(str(target_path), check_same_thread=False)
        src.backup(dst)
        dst.commit()
    finally:
        if dst is not None:
            dst.close()
        if src is not None:
            src.close()

    research = _backup_research(target_path.stem.removeprefix("quant_hub_"))

    # Auto-prune older snapshots beyond MAX_BACKUPS
    snapshots = sorted(
        [p for p in BACKUP_DIR.glob("quant_hub_*.db") if p.is_file() and BACKUP_NAME_RE.match(p.name)],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for stale in snapshots[MAX_BACKUPS:]:
        try:
            stale.unlink()
        except OSError:
            pass

    try:
        prune_storage(keep_backups=MAX_BACKUPS)
    except Exception:
        pass

    size_kb = round(target_path.stat().st_size / 1024, 1) if target_path.exists() else 0.0
    return {
        "filename": filename,
        "path": str(target_path),
        "size_kb": size_kb,
        "created_at": now.isoformat(timespec="seconds"),
        "backup_dir": str(BACKUP_DIR),
        **research,
    }


def prune_storage(
    keep_backups: int = MAX_BACKUPS,
    keep_intraday_days: int = 30,
) -> dict[str, Any]:
    """Prune old SQLite hot backups and aged intraday_runs rows, then run PRAGMA optimize."""
    keep_backups = max(3, min(int(keep_backups), 50))
    keep_intraday_days = max(7, min(int(keep_intraday_days), 365))
    removed_backups = 0
    reclaimed_bytes = 0
    if BACKUP_DIR.exists():
        snapshots = sorted(
            [p for p in BACKUP_DIR.glob("quant_hub_*.db") if p.is_file() and BACKUP_NAME_RE.match(p.name)],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for stale in snapshots[keep_backups:]:
            try:
                reclaimed_bytes += stale.stat().st_size
                stale.unlink()
                removed_backups += 1
            except OSError:
                pass

    pruned_intraday = 0
    cutoff_day = (datetime.now(CST) - timedelta(days=keep_intraday_days)).strftime("%Y-%m-%d")
    with closing(_connect()) as conn, conn:
        has_intraday = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='intraday_runs'"
        ).fetchone()
        if has_intraday:
            cur = conn.execute("DELETE FROM intraday_runs WHERE day < ?", (cutoff_day,))
            pruned_intraday = int(cur.rowcount or 0)
        conn.execute("PRAGMA optimize")

    return {
        "removed_backups": removed_backups,
        "reclaimed_kb": round(reclaimed_bytes / 1024.0, 1),
        "pruned_intraday_runs": pruned_intraday,
        "keep_backups": keep_backups,
        "keep_intraday_days": keep_intraday_days,
        "backups": list_db_backups(),
    }


def list_db_backups() -> list[dict[str, Any]]:
    if not BACKUP_DIR.exists():
        return []
    files = sorted(
        [p for p in BACKUP_DIR.glob("quant_hub_*.db") if p.is_file() and BACKUP_NAME_RE.match(p.name)],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    items: list[dict[str, Any]] = []
    for p in files:
        st = p.stat()
        mtime_str = datetime.fromtimestamp(st.st_mtime, CST).isoformat(timespec="seconds")
        items.append(
            {
                "filename": p.name,
                "size_kb": round(st.st_size / 1024, 1),
                "created_at": mtime_str,
            }
        )
    return items


def resolve_backup_path(filename: str) -> Path:
    if not isinstance(filename, str) or not BACKUP_NAME_RE.match(filename):
        raise ValueError("非法备份文件名")
    base_dir = BACKUP_DIR.resolve()
    target = (BACKUP_DIR / filename).resolve()
    if target.parent != base_dir:
        raise ValueError("非法备份文件路径")
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(f"未找到备份文件: {filename}")
    return target


def delete_db_backup(filename: str) -> dict[str, Any]:
    target = resolve_backup_path(filename)
    target.unlink()
    return {"deleted": filename, "backups": list_db_backups()}


# ---------------------------------------------------------------------------
# 2. LLM Config & Masked Credentials
# ---------------------------------------------------------------------------


def _mask_secret(raw: str | None) -> str:
    if not isinstance(raw, str):
        return ""
    s = raw.strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "***"
    return f"{s[:6]}...{s[-4:]}"


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(f".tmp_{uuid.uuid4().hex[:6]}")
    tmp_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp_path, path)


def get_llm_config_masked() -> dict[str, Any]:
    cfg = _read_json_dict(TAURIC_CONFIG_FILE)
    creds = _read_json_dict(TAURIC_CRED_FILE)

    default_model = cfg.get("model")
    if not isinstance(default_model, str) or not default_model.strip():
        default_model = "deepseek/deepseek-flash"

    providers: dict[str, dict[str, Any]] = {}
    for name in SUPPORTED_PROVIDERS:
        val = creds.get(name)
        s = val.strip() if isinstance(val, str) else ""
        providers[name] = {
            "configured": bool(s),
            "masked": _mask_secret(s),
        }

    compat_raw = cfg.get("providers", {})
    compat_cfg = compat_raw.get("openai-compatible", {}) if isinstance(compat_raw, dict) else {}
    if not isinstance(compat_cfg, dict):
        compat_cfg = {}
    compat_key = creds.get("model")
    compat_key_str = compat_key.strip() if isinstance(compat_key, str) else ""
    base_url = str(compat_cfg.get("baseURL") or "").strip()

    return {
        "default_model": default_model.strip(),
        "providers": providers,
        "openai_compatible": {
            "baseURL": base_url,
            "contextWindow": compat_cfg.get("contextWindow") or 1048576,
            "configured": bool(compat_key_str and base_url),
            "masked": _mask_secret(compat_key_str),
        },
        "config_dir": str(TAURIC_DIR),
    }


def save_llm_config(payload: dict[str, Any]) -> dict[str, Any]:
    TAURIC_DIR.mkdir(parents=True, exist_ok=True)
    cfg = _read_json_dict(TAURIC_CONFIG_FILE)
    creds = _read_json_dict(TAURIC_CRED_FILE)

    cfg_changed = False
    creds_changed = False

    default_model = payload.get("default_model")
    if isinstance(default_model, str) and default_model.strip():
        dm = default_model.strip()
        if not re.match(r"^[a-z0-9-]+/[a-zA-Z0-9._:-]+$", dm):
            raise ValueError("默认模型标识格式无效")
        cfg["model"] = dm
        cfg_changed = True

    providers_in = payload.get("providers")
    if isinstance(providers_in, dict):
        for name in SUPPORTED_PROVIDERS:
            val = providers_in.get(name)
            if isinstance(val, str) and val.strip():
                creds[name] = val.strip()
                creds_changed = True

    compat_in = payload.get("openai_compatible")
    if isinstance(compat_in, dict):
        base_url = compat_in.get("baseURL")
        if isinstance(base_url, str) and base_url.strip():
            providers_cfg = cfg.setdefault("providers", {})
            if not isinstance(providers_cfg, dict):
                providers_cfg = {}
                cfg["providers"] = providers_cfg
            compat_cfg = providers_cfg.setdefault("openai-compatible", {})
            if not isinstance(compat_cfg, dict):
                compat_cfg = {}
                providers_cfg["openai-compatible"] = compat_cfg
            compat_cfg["baseURL"] = base_url.strip()
            compat_cfg.setdefault("contextWindow", 1048576)
            cfg_changed = True

        compat_key = compat_in.get("api_key")
        if isinstance(compat_key, str) and compat_key.strip():
            creds["model"] = compat_key.strip()
            creds_changed = True

    if cfg_changed or not TAURIC_CONFIG_FILE.exists():
        _write_json_atomic(TAURIC_CONFIG_FILE, cfg)
    if creds_changed or (not TAURIC_CRED_FILE.exists() and creds):
        _write_json_atomic(TAURIC_CRED_FILE, creds)

    return get_llm_config_masked()


# ---------------------------------------------------------------------------
# 3. After-Close Scheduled Job Runner
# ---------------------------------------------------------------------------


def get_scheduler_config() -> dict[str, Any]:
    stored = _read_meta_json("scheduler_config", DEFAULT_SCHEDULER_CFG)
    merged = copy.deepcopy(DEFAULT_SCHEDULER_CFG)
    for key in ("enabled", "interface_only", "run_time", "weekdays_only", "last_run_date", "last_run_at", "last_trigger", "last_result", "scheduled_progress", "run_history"):
        if key in stored:
            merged[key] = stored[key]
    from .full_evolution import OPTIONS
    stored_tasks = stored.get("tasks")
    # Upgrade the existing in-app daily research preset, leave partial schedules alone.
    preset = isinstance(stored_tasks, dict) and merged["interface_only"] and all(stored_tasks.get(k) for k in
        ("market_quality", "daily_evolution", "strategy_comparison", "shadow_forward"))
    merged["full_evolution"] = bool(stored.get("full_evolution", preset))
    opts = stored.get("evolution_options") or {}
    merged["evolution_options"] = {k: opts.get(k, v) for k, v in OPTIONS.items()}
    if isinstance(stored_tasks, dict):
        for tk in TASK_KEYS:
            if tk in stored_tasks:
                merged["tasks"][tk] = bool(stored_tasks[tk])
    return merged


@contextmanager
def _exclusive_pipeline():
    # Separate backend processes must not both execute the same schedule.
    # A dedicated SQLite transaction is released by the OS on process exit.
    if not _pipeline_lock.acquire(blocking=False):
        raise RuntimeError("盘后任务正在运行，请稍后重试")
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(DATA_DIR / "pipeline.lock", timeout=0)) as lease:
            try:
                lease.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                raise RuntimeError("其他进程正在处理盘后任务") from exc
            yield
    finally:
        _pipeline_lock.release()


def save_scheduler_config(payload: dict[str, Any]) -> dict[str, Any]:
    try:
        with _exclusive_pipeline():
            return _save_schedule(payload)
    except RuntimeError as exc:
        raise ValueError(str(exc)) from exc


def _save_schedule(payload):
    cfg = get_scheduler_config()
    if "enabled" in payload:
        cfg["enabled"] = bool(payload["enabled"])
    if payload.get("interface_only") is not None:
        cfg["interface_only"] = bool(payload["interface_only"])
    if "weekdays_only" in payload:
        cfg["weekdays_only"] = bool(payload["weekdays_only"])
    if "run_time" in payload and payload["run_time"] is not None:
        rt = str(payload["run_time"]).strip()
        if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", rt):
            raise ValueError("执行时间格式必须为 HH:MM（如 15:15）")
        cfg["run_time"] = rt
    if payload.get("full_evolution") is not None:
        cfg["full_evolution"] = bool(payload["full_evolution"])
    if cfg["full_evolution"]:
        cfg["interface_only"] = cfg["weekdays_only"] = True
        if cfg["run_time"] < "15:10":
            raise ValueError("全系统进化需设在北京时间 15:10 或之后")
    opts = payload.get("evolution_options") or {}
    for key in cfg["evolution_options"]:
        if key in opts:
            cfg["evolution_options"][key] = opts[key]
    options = cfg["evolution_options"]
    if options["paper_execute"] and options["account_id"] not in {x["id"] for x in list_paper_accounts()}:
        raise ValueError("启用模拟买卖前请选择模拟账户")
    if options["lean"] and options["paper_execute"]:
        raise ValueError("精简模式不再更新策略监测，请先取消盘后自动模拟买卖")
    tasks_in = payload.get("tasks")
    if isinstance(tasks_in, dict):
        for tk in TASK_KEYS:
            if tk in tasks_in:
                cfg["tasks"][tk] = bool(tasks_in[tk])
    if any(cfg["tasks"][k] for k in ("daily_evolution", "strategy_comparison", "shadow_forward", "market_quality")) and cfg["run_time"] < "15:10":
        raise ValueError("收盘研究、策略对照、行情质检或影子记账需设置在北京时间 15:10 或之后")
    _write_meta_json("scheduler_config", cfg)
    return cfg


def _run_paper_mtm_all() -> dict[str, Any]:
    accounts = list_paper_accounts()
    alert_count = stale_count = 0
    expected = latest_session(datetime.now(CST)).isoformat()
    for acc in accounts:
        snap = mark_to_market(int(acc["id"]), auto_stop_loss=False, expected_trade_date=expected)
        alert_count += len(snap.get("risk_alerts") or [])
        held = {p["canonical_key"] for p in snap["snapshot"]["positions"]}
        stale_count += len(held.difference(snap["refreshed_symbols"]))
    return {"accounts": len(accounts), "risk_alerts": alert_count, "stale_count": stale_count}


def run_after_close_pipeline(
    task_filter: list[str] | None = None,
    trigger: str = "manual",
    *, full: bool = False,
) -> dict[str, Any]:
    """Execute enabled after-close closed-loop steps sequentially with per-step fault isolation."""
    with _exclusive_pipeline():
        cfg = get_scheduler_config()
        if task_filter is not None:
            selected = [k for k in TASK_KEYS if k in set(task_filter)]
        else:
            selected = [k for k in TASK_KEYS if cfg["tasks"].get(k, False)]

        now_cst = datetime.now(CST)
        started_at = now_cst.isoformat(timespec="seconds")
        selected, included = audit.plan(selected)
        scheduled = trigger == "scheduled" and task_filter is None
        if scheduled and cfg["interface_only"] and not research_session.present():
            return {"result": cfg["last_result"], "scheduler": cfg}
        if scheduled and (not cfg["enabled"] or (cfg["weekdays_only"] and not is_session(now_cst.date()))
                          or not audit.due(cfg, now_cst)):
            return {"result": cfg["last_result"], "scheduler": cfg}
        if task_filter is None and (full or cfg["full_evolution"]):
            from .full_evolution import run
            return run(cfg, trigger)
        progress = audit.previous(cfg, now_cst) if scheduled else {}
        if progress.get("full"):
            progress = {}
        resumed = bool(progress.get("running"))
        attempt = progress["attempt"] if resumed else progress.get("attempt", 0) + 1
        prior = progress.get("steps", {})
        interruptions = dict(progress.get("interruptions", {}))
        if resumed and progress.get("current"):
            key = progress["current"]
            interruptions[key] = interruptions.get(key, 0) + 1
        steps = {}
        day = now_cst.date().isoformat()
        started = perf_counter()

        def persist(current=None):
            if not scheduled:
                return
            # Preserve cached successes even if a second crash occurs before
            # reaching them during recovery. Never resend an uncertain alert.
            saved = {**prior, **steps}
            if current:
                saved[current] = {"ok": False, "interrupted": True, "attempt": attempt,
                                  "error": "执行中断，结果未确认", "elapsed_ms": 0}
            cfg["scheduled_progress"] = dict(day=day, started_at=started_at, running=True,
                                              current=current, retry_at=None, attempt=attempt, steps=saved,
                                              interruptions=interruptions)
            _write_meta_json("scheduler_config", cfg)

        def _exec(step_name: str, fn) -> None:
            persist(step_name)
            tick = perf_counter()
            try:
                if scheduled:
                    research_session.check_memory(step_name)
                res = fn()
                problem = audit.incomplete(step_name, res)
                steps[step_name] = {"ok": not problem, "summary": res}
                if problem:
                    steps[step_name]["error"] = problem
            except Exception as exc:
                steps[step_name] = {"ok": False, "error": str(exc)}
            steps[step_name]["elapsed_ms"] = round(1000*(perf_counter()-tick))
            steps[step_name]["attempt"] = attempt
            persist()

        for step_name in selected:
            if scheduled and cfg["interface_only"] and not research_session.present():
                # Pause between transactions. Do not interrupt an in-flight write.
                persist()
                return {"result": cfg["last_result"], "scheduler": cfg}
            if scheduled and datetime.now(CST).date() != now_cst.date():
                steps[step_name] = {"ok": False, "error": "已跨日，跳过旧信号", "elapsed_ms": 0}
                continue
            if interruptions.get(step_name, 0) >= 3:
                steps[step_name] = {"ok": False, "error": "进程连续中断三次，需手动检查",
                                    "elapsed_ms": 0, "exhausted": True}
                continue
            previous = prior.get(step_name)
            completed_here = (resumed and previous and previous.get("attempt") == attempt
                              and not previous.get("interrupted") and not previous.get("blocked_by"))
            if previous and (previous["ok"] or step_name in audit.NO_RETRY or completed_here):
                steps[step_name] = {**previous, "reused": True}
                continue
            failed = [k for k in audit.DEPENDENCIES.get(step_name, ()) if k in steps and not steps[k]["ok"]]
            if failed:
                steps[step_name] = {"ok": False, "blocked_by": failed, "error": "前置任务未通过，未执行",
                                    "elapsed_ms": 0, "attempt": attempt}
                continue
            if step_name == "market_quality":
                from .market_quality import scheduled as run_quality
                _exec(step_name, run_quality)
            elif step_name == "sentiment":
                _exec(
                    "sentiment",
                    lambda: (
                        lambda d: {
                            "trade_date": d.get("trade_date"),
                            "limits_reconciled": bool(d.get("limits_reconciled")),
                            "cycle_stage": d.get("cycle_stage"),
                            "sentiment_score": d.get("sentiment_score"),
                        }
                    )(fetch_and_save_daily_sentiment(force_refresh=True)),
                )
            elif step_name == "settle_review":
                _exec(
                    "settle_review",
                    lambda: (
                        lambda d: {
                            "settled_count": d.get("settled_count", 0),
                            "skipped_count": d.get("skipped_count", 0),
                            "pending_count": d.get("pending_count", 0),
                            "next_due_date": d.get("next_due_date"),
                        }
                    )(settle_due_predictions()),
                )
            elif step_name == "meta_evolve":
                _exec(
                    "meta_evolve",
                    lambda: (
                        lambda d: {
                            "evolved_count": d.get("evolved_count", 0),
                            "unresolved_count": d.get("unresolved_count", 0),
                            "weights": {
                                k: v
                                for k, v in (d.get("current_weights") or {}).items()
                                if str(k).startswith("w_")
                            },
                        }
                    )(evolve_meta_weights(auto_prereq=False)),
                )
            elif step_name == "daily_evolution":
                from .rd_agent_service import run_daily_research
                _exec(step_name, lambda: asyncio.run(run_daily_research()))
            elif step_name == "strategy_comparison":
                from .strategy_lab import scheduled_comparison
                _exec(step_name, scheduled_comparison)
            elif step_name == "shadow_forward":
                from .shadow_lab import run_shadow
                _exec(step_name, run_shadow)
            elif step_name == "paper_mtm":
                _exec("paper_mtm", _run_paper_mtm_all)
            elif step_name == "monitor_scan":
                _exec(
                    "monitor_scan",
                    lambda: (
                        lambda d: {
                            "triggered_count": d.get("triggered_count", 0),
                            "checked_rules": d.get("scanned", 0),
                        }
                    )(scan_monitor_rules()),
                )
            elif step_name == "auto_backup":
                bak_tag = "auto" if trigger == "scheduled" else "pipeline"
                _exec(
                    "auto_backup",
                    lambda: (
                        lambda d: {
                            "filename": d.get("filename"),
                            "size_kb": d.get("size_kb"),
                        }
                    )(create_db_backup(tag=bak_tag)),
                )

        finished = datetime.now(CST)
        finished_at = finished.isoformat(timespec="seconds")
        ok_count = sum(1 for v in steps.values() if v.get("ok"))
        fail_count = len(steps) - ok_count
        summary = {
            "started_at": started_at,
            "finished_at": finished_at,
            "trigger": trigger, "resumed": resumed,
            "ok_count": ok_count,
            "fail_count": fail_count,
            "steps": steps, "included": included, "attempt": attempt,
            "elapsed_ms": round(1000*(perf_counter()-started)),
            "blocked_count": sum(bool(s.get("blocked_by")) for s in steps.values()),
            "reused_count": sum(bool(s.get("reused")) for s in steps.values()),
        }

        cfg = get_scheduler_config()
        if scheduled:
            run = audit.history_entry(day, summary)
            cfg["run_history"] = (cfg["run_history"] + [run])[-90:]
            checkpoint = audit.checkpoint(day, finished, attempt, steps)
            checkpoint["interruptions"] = interruptions
            cfg["scheduled_progress"] = checkpoint
            summary["retry_at"] = checkpoint["retry_at"]
        if task_filter is None and not fail_count and now_cst.strftime("%H:%M") >= cfg["run_time"]:
            cfg["last_run_date"] = day
            cfg["scheduled_progress"] = None
        cfg["last_run_at"] = finished_at
        cfg["last_trigger"] = trigger
        cfg["last_result"] = summary
        _write_meta_json("scheduler_config", cfg)

        return {"result": summary, "scheduler": cfg}


async def scheduler_loop() -> None:
    """Background loop checking every 30s whether the daily after-close job should fire."""
    replay_checked = False
    precision_checked = False
    while True:
        try:
            await asyncio.sleep(30)
            cfg = await asyncio.to_thread(get_scheduler_config)
            if not cfg.get("enabled") or ((cfg["interface_only"] or cfg["full_evolution"]) and not research_session.present()):
                continue
            now_cst = datetime.now(CST)
            if (not replay_checked and cfg["full_evolution"] and research_session.present()
                    and (not is_session(now_cst.date()) or now_cst.hour < 9 or now_cst.hour >= 16)):
                from .replay_lab import bootstrap
                try:
                    await asyncio.to_thread(bootstrap)
                    replay_checked = True
                except research_session.MemoryPressure:
                    pass
                except Exception as exc:
                    replay_checked = True
                    print(f"[P26] 历史初筛待核查 {exc}")
            if (replay_checked and not precision_checked and cfg["full_evolution"] and research_session.present()
                    and (not is_session(now_cst.date()) or now_cst.hour < 9 or now_cst.hour >= 16)):
                from .precision_lab import bootstrap as freeze_precision
                try:
                    await asyncio.to_thread(freeze_precision)
                    precision_checked = True
                except research_session.MemoryPressure:
                    pass
                except Exception as exc:
                    precision_checked = True
                    print(f"[P27] 分时研究待核查 {exc}")
            if (cfg["full_evolution"] or cfg.get("weekdays_only", True)) and not is_session(now_cst.date()):
                continue
            if not await asyncio.to_thread(audit.due, cfg, now_cst):
                continue
            try:
                await asyncio.to_thread(run_after_close_pipeline, None, "scheduled")
            except RuntimeError:
                # Pipeline already running manually; skip this tick
                pass
        except asyncio.CancelledError:
            break
        except Exception as exc:
            print(f"[scheduler_loop] unexpected error: {exc}")
