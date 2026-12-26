"""Closed-bar research quality report. Remote checks are explicit, never run on page load."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import hashlib
import json
import threading
from uuid import uuid4

import pandas as pd

from . import research_history as history, adjusted_sources as sources
from .quant_universe import KNOWN_NAMES
from .bar_quality import validate
from .config import DB_PATH, OHLCV_CACHE_DIR
from .market_data import _fetch_sina_ohlcv, _fetch_tencent_ohlcv, parse_symbol, provider_registry
from .trading_calendar import CST, verified_session as is_session

REPORT = DB_PATH.with_name("market_quality.json")
_LOCK = threading.Lock()


def _read():
    if not REPORT.exists():
        return {}
    try:
        data = json.loads(REPORT.read_text(encoding="utf-8"))
        if data["version"] != 1 or not isinstance(data["checks"], dict):
            raise ValueError
        return data
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ValueError("交叉核验文件无效，请重新执行联网核对") from exc


def _digest(frame):
    # A verdict only applies to the exact adjusted series that was compared.
    cols = ["date", "open", "high", "low", "close", "volume", "amount", "provider"]
    rows = frame[cols].copy()
    rows["date"] = rows.date.dt.strftime("%Y-%m-%d")
    for col in cols[1:-1]:
        rows[col] = rows[col].astype(float)
    return hashlib.sha256(pd.util.hash_pandas_object(rows, index=False).values.tobytes()).hexdigest()


def _peer_quote(name, source, day):
    stock = parse_symbol(name)
    if source == "sina":
        try:
            frame = _fetch_sina_ohlcv(stock, 60)
        except RuntimeError:
            frame = pd.DataFrame()
        if frame.empty or pd.to_datetime(frame.date).max().date() < day:
            frame = sources.sina_close(stock, day)
    elif source in ("yfinance", "tdx", "akshare_em"):
        frame = history._source(stock, day, source)
    else:
        # A raw latest-day quote is sufficient for same-day price comparison only.
        # It is never injected into a research series.
        frame = _fetch_tencent_ohlcv(stock, 60, require_qfq=False)
    validate(frame)
    dates = pd.to_datetime(frame.date).dt.date
    same_day = frame.loc[dates == day]
    if len(same_day) != 1:
        raise ValueError("缺少唯一的同日收盘报价")
    if dates.iloc[-1] > day and frame.attrs.get("price_basis") in ("qfq","auto_adjust"):
        raise ValueError("对照源已按后续交易日复权")
    result = same_day.iloc[0]
    result.attrs["peer_route"] = frame.attrs.get("route", sources.LABELS[source])
    return result


def _compare(frame, peer, source, now):
    last = frame.iloc[-1]
    delta = abs(float(last.close) - float(peer.close))
    gap = delta / float(last.close)
    conflict = delta > .03 and gap > .005
    fields = [c for c in ("open", "high", "low")
              if abs(float(last[c])-float(peer[c])) > max(.03, .01*float(last[c]))]
    volume_gap = abs(float(peer.volume)/float(last.volume)-1) if last.volume > 0 else None
    units_conflict = min(peer.volume, last.volume) > 0 and max(peer.volume, last.volume) >= 50*min(peer.volume, last.volume)
    if units_conflict:
        fields.append("volume")
    if conflict:
        fields.insert(0, "close")
    return {"digest": _digest(frame), "checked_at": now.isoformat(timespec="seconds"),
            "peer_route": peer.attrs.get("peer_route", sources.LABELS[source]),
            "differences": {key: [float(last[key]), float(peer[key])] for key in fields},
            "secondary": source, "peer_close": float(peer.close), "gap_pct": round(gap*100, 4),
            "conflict": bool(fields), "fields": fields,
            "volume_warning": volume_gap is not None and volume_gap > .1}


def _issues(frame):
    problems = []
    notes = []
    if frame.close.pct_change(fill_method=None).abs().gt(.25).tail(60).any():
        problems.append("近 60 日存在超过 25% 的收盘跳变，请核查复权或停牌")
    if frame.volume.iloc[-1] <= 0:
        notes.append("最新成交量为零")
    dates = frame.date.tail(60)
    expected = sum(is_session(d.date()) for d in pd.date_range(dates.iloc[0], dates.iloc[-1]))
    if expected > len(dates):
        notes.append(f"近 60 根日线可能缺 {expected-len(dates)} 个交易日，含停牌可能")
    return problems, notes


def require_uncontested(name, *days):
    saved = _read()
    if saved.get("day") not in days:
        return
    names = [name] if isinstance(name, str) else name
    for key in names:
        if saved["checks"].get(key, {}).get("conflict"):
            raise ValueError(f"{key} 存在同日多源行情冲突，待重新核对后再锁定或结算")


def scheduled(*, weekend_day=None):
    result = inspect(True, reuse=True, weekend_day=weekend_day) if weekend_day else inspect(True, reuse=True)
    summary = {key: result[key] for key in ("day", "size", "confirmed", "blocked", "warnings", "single", "mode")}
    summary["issues"] = [{k:r.get(k) for k in ("symbol","name","source","errors","attempts","enabled")}
                         for r in result["rows"] if r["errors"]]
    summary["recovered"] = [dict(symbol=r["symbol"], name=r["name"], via=r["route"])
                            for r in result["rows"] if r.get("route") and set(r["attempts"]) - {"缓存"} and not r["errors"]]
    return summary


def _matching(checks, name, frame):
    check = checks.get(name)
    return check if check and check.get("digest") == _digest(frame) else None


def verified_screen_frame(name, count):
    """Reuse an exact, confirmed research series only for today's closed screening."""
    now = datetime.now(CST)
    day = now.date()
    if now.strftime("%H:%M") < "15:10" or not is_session(day):
        return None
    try:
        saved = _read()
        if saved.get("day") != day.isoformat():
            return None
        frame = history.cached_frame(name, day)
        check = _matching(saved["checks"], name, frame)
        if not check or check["conflict"] or len(frame) < count or _issues(frame)[0]:
            return None
        enabled = history.enabled_sources()
        primary, peer = frame.attrs["provider"], check["secondary"]
        if (primary == peer or primary not in enabled or peer not in enabled
                or (peer == "yfinance" and "peer_route" not in check)
                or (primary == "yfinance" and "verified_close_day" not in frame)):
            return None
        cols = ["date", "open", "high", "low", "close", "volume", "amount"]
        return frame[cols].tail(count).reset_index(drop=True)
    except (ValueError, KeyError, OSError, TypeError):
        return None


def require_clean(frames, day):
    saved = _read()
    checks = saved.get("checks", {}) if saved.get("day") == str(day) else {}
    failures = []
    for name, frame in frames.items():
        issues, _ = _issues(frame)
        check = checks.get(name)
        if check and check["conflict"]:
            issues.append("同日多源行情冲突")
        if issues:
            failures.append(f"{name} {issues[0]}")
    if failures:
        raise ValueError(f"行情质检拦截 {len(failures)} 只，未缩减股票池。{failures[0]}")


def _inspect(name, day, now, online, network, checks, enabled=(), reuse=False):
    row = {"symbol": name, "name": KNOWN_NAMES.get(name[-6:], name[-6:]),
           "errors": [], "notes": [], "check": None, "attempts": {},
           "enabled": [sources.LABELS[k] for k in enabled]}
    try:
        frame = history._load(name, day, network, enabled=enabled) if online else history.cached_frame(name, day)
    except history.HistoryUnavailable as exc:
        row["attempts"] = exc.attempts
        row["errors"].append("未取得完整的当日复权日线")
        return row
    except FileNotFoundError:
        row["errors"].append("缺少本地前复权长样本")
        return row
    except (ValueError, KeyError, OSError, TypeError) as exc:
        row["errors"].append(str(exc)[:140])
        return row
    row.update(attempts=frame.attrs.get("attempts", {}), route=frame.attrs.get("route"))
    issues, notes = _issues(frame)
    if frame.attrs.get("yahoo_note"):
        notes.append(frame.attrs["yahoo_note"])
    source = frame.provider.iloc[-1]
    quote = frame.iloc[-1]
    row.update(source=source, bars=len(frame), close=float(quote.close), errors=issues, notes=notes,
               corrected_volume=bool(frame.attrs.get("corrected_volume")))
    local = OHLCV_CACHE_DIR / (name.replace(":", "_") + ".csv")
    if local.exists():
        try:
            raw = pd.read_csv(local)
            if str(raw.date.iloc[-1])[:10] == str(day):
                diff = abs(float(raw.close.iloc[-1])-quote.close)
                if diff > max(.03, .005*quote.close):
                    notes.append("日常缓存收盘价不同，来源或复权口径可能不同")
        except (ValueError, KeyError, IndexError, OSError, AttributeError):
            notes.append("日常缓存无法比对")
    check = _matching(checks, name, frame)
    saved = checks.get(name)
    # A source switch or a failed peer request cannot erase an unresolved conflict.
    if check and enabled and check["secondary"] not in enabled and not check["conflict"]:
        check = None
    if online and check and check["secondary"] == "yfinance" and "peer_route" not in check and not check["conflict"]:
        check = None  # Pre-upgrade Yahoo checks did not verify the exchange timestamp.
    if online and not (reuse and check and not check["conflict"] and not issues):
        peers = [p for p in ("sina", "tencent", "akshare_em", "tdx", "yfinance")
                 if p != source and p in network]
        for other in peers:
            try:
                check = _compare(frame, _peer_quote(name, other, day), other, now)
                break
            except Exception as exc:
                row["attempts"]["对照·" + sources.LABELS[other]] = history._reason(exc)
        else:
            if len(enabled) != 1:
                notes.append("未取得新的同日对照")
    if check and check["conflict"]:
        labels = {"open":"开盘", "high":"最高", "low":"最低", "close":"收盘", "volume":"成交量"}
        peer = check.get("peer_route", sources.LABELS.get(check["secondary"], check["secondary"]))
        details = []
        for field in check["fields"]:
            values = check.get("differences", {}).get(field)
            if not values and field == "close":
                values = [row["close"], check["peer_close"]]
            label = labels.get(field, field)
            details.append(f"{label} {values[0]:.8g} / {values[1]:.8g}" if values else f"{label}待复核")
        row["attempts"]["对照"] = f"{sources.LABELS.get(source, source)} / {peer} · " + "，".join(details)
    elif check and check.get("peer_route") == "新浪收盘快照":
        if saved and saved.get("conflict"):
            row["route"] = "新浪收盘快照"
            row["attempts"]["复核"] = "原冲突已通过独立收盘快照核对"
    if not check and saved and saved.get("conflict"):
        issues.append("此前多源冲突未复核，不能按单源放行")
    row["check"] = check
    if check:
        if check["conflict"]:
            issues.append("多源行情冲突 " + "/".join(check["fields"]))
        if check["volume_warning"]:
            notes.append("成交量偏差超过 10%")
    return row


def inspect(online=False, *, reuse=False, weekend_day=None):
    if not _LOCK.acquire(blocking=False):
        raise ValueError("行情质检进行中，请稍后重试")
    try:
        now = datetime.now(CST)
        day = history.closed_day(now)
        if weekend_day:
            from .weekend import guard
            guard(weekend_day)
            if str(day) != weekend_day:
                raise ValueError("质检日期不匹配")
        elif online and (day != now.date() or now.strftime("%H:%M") < "15:10"):
            raise ValueError("联网核对仅在交易日北京时间 15:10 后进行，避免混用盘中或不同复权日数据")
        try:
            saved = _read()
        except ValueError:
            if not online:
                raise
            saved = {}
        checks = saved.get("checks", {}) if saved.get("day") == str(day) else {}
        enabled = history.enabled_sources() if online else ()
        network = history.available_sources() if online else ()
        foreign = "yfinance" in enabled
        mode = ("混合" if len(enabled) > 1 else "仅海外") if foreign else ("仅国内" if enabled else "本地")
        names = [parse_symbol(s).canonical_key for s in history.get_pool_symbols("ashare_peer")]
        with ThreadPoolExecutor(max_workers=3) as pool:
            rows = list(pool.map(lambda name: _inspect(name, day, now, online, network, checks, enabled, reuse), names))
        if online:
            if weekend_day:
                guard(weekend_day)
            elif datetime.now(CST).date() != day:
                raise ValueError("核对跨日，未写入本次结果")
            # A failed retry must never erase an already known conflict.
            for row in rows:
                if row["check"]:
                    checks[row["symbol"]] = row["check"]
                elif not checks.get(row["symbol"], {}).get("conflict"):
                    checks.pop(row["symbol"], None)
            REPORT.parent.mkdir(parents=True, exist_ok=True)
            tmp = REPORT.with_suffix(f".{uuid4().hex}.tmp")
            try:
                tmp.write_text(json.dumps(dict(version=1, day=str(day), checks=checks),
                                          ensure_ascii=False, allow_nan=False), encoding="utf-8")
                tmp.replace(REPORT)
            finally:
                tmp.unlink(missing_ok=True)
        rows.sort(key=lambda r: (not r["errors"], not r["notes"], bool(r["check"]), r["symbol"]))
        return {"day": str(day), "online": online, "mode": mode, "size": len(rows), "rows": rows,
                "blocked": sum(bool(r["errors"]) for r in rows),
                "corrected": sum(bool(r.get("corrected_volume")) for r in rows),
                "warnings": sum(bool(r["notes"]) for r in rows),
                "confirmed": sum(bool(r["check"]) and not r["errors"] for r in rows),
                "single": sum(not r["check"] and not r["errors"] for r in rows)}
    finally:
        _LOCK.release()
