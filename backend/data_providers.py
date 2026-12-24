from __future__ import annotations

import json
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import httpx
import pandas as pd

from .config import DATA_PROVIDERS_CONFIG_PATH

_EM_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
    "Referer": "https://quote.eastmoney.com/",
}


def _safe_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, str):
        s = val.strip()
        if s in ("", "-", "--", "None", "null", "NaN", "nan"):
            return None
        val = s
    try:
        f = float(val)
    except Exception:
        return None
    return f if math.isfinite(f) else None


@dataclass
class _BaseProvider:
    id: str
    label: str
    priority: int
    enabled: bool = True
    cooldown_seconds: float = 45.0
    success_count: int = 0
    error_count: int = 0
    total_latency_ms: float = 0.0
    last_error: str | None = None
    last_used_at: float | None = None
    cooldown_until: float = 0.0

    def telemetry_dict(self, kind: str, now_ts: float) -> dict[str, Any]:
        calls = self.success_count + self.error_count
        avg_ms = round(self.total_latency_ms / calls, 1) if calls > 0 else None
        return {
            "kind": kind,
            "id": self.id,
            "label": self.label,
            "priority": self.priority,
            "enabled": self.enabled,
            "cooldown_seconds": self.cooldown_seconds,
            "in_cooldown": now_ts < self.cooldown_until,
            "cooldown_remaining_s": max(0, round(self.cooldown_until - now_ts)),
            "success_count": self.success_count,
            "error_count": self.error_count,
            "avg_latency_ms": avg_ms,
            "last_error": self.last_error,
            "last_used_at": self.last_used_at,
        }


@dataclass
class OHLCVProvider(_BaseProvider):
    fetcher: Callable[[Any, int], tuple[str | None, pd.DataFrame]] = field(
        default=lambda _p, _lb: (None, pd.DataFrame())
    )


@dataclass
class FundamentalProvider(_BaseProvider):
    cooldown_seconds: float = 60.0
    fetcher: Callable[[list[Any]], dict[str, dict[str, Any]]] = field(default=lambda _ps: {})


class DataProviderRegistry:
    """Thread-safe pluggable registry for OHLCV & Fundamental data providers."""

    def __init__(self, config_path: Path = DATA_PROVIDERS_CONFIG_PATH) -> None:
        self._lock = threading.Lock()
        self.config_path = config_path
        self._ohlcv: dict[str, OHLCVProvider] = {}
        self._fundamental: dict[str, FundamentalProvider] = {}
        self._network_mode: str = "auto"
        self._overrides: dict[str, dict[str, dict[str, Any]]] = self._load_overrides()

    def _load_overrides(self) -> dict[str, dict[str, dict[str, Any]]]:
        if not self.config_path.exists():
            return {"ohlcv": {}, "fundamental": {}}
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                nm = data.get("network_mode")
                if nm in ("auto", "domestic", "overseas_proxy"):
                    self._network_mode = nm
                return {
                    "ohlcv": data.get("ohlcv") if isinstance(data.get("ohlcv"), dict) else {},
                    "fundamental": data.get("fundamental") if isinstance(data.get("fundamental"), dict) else {},
                }
        except Exception:
            pass
        return {"ohlcv": {}, "fundamental": {}}

    def _save_overrides_locked(self) -> None:
        payload = {
            "network_mode": self._network_mode,
            "ohlcv": {
                pid: {"enabled": bool(p.enabled), "priority": int(p.priority)}
                for pid, p in self._ohlcv.items()
            },
            "fundamental": {
                pid: {"enabled": bool(p.enabled), "priority": int(p.priority)}
                for pid, p in self._fundamental.items()
            },
        }
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def _apply_override_locked(self, kind: str, provider: _BaseProvider) -> None:
        ov = self._overrides.get(kind, {}).get(provider.id)
        if not isinstance(ov, dict):
            return
        if "enabled" in ov:
            provider.enabled = bool(ov["enabled"])
        if "priority" in ov and isinstance(ov["priority"], (int, float)):
            provider.priority = max(1, min(100, int(ov["priority"])))

    def register_ohlcv(self, provider: OHLCVProvider) -> None:
        with self._lock:
            self._apply_override_locked("ohlcv", provider)
            self._ohlcv[provider.id] = provider

    def register_fundamental(self, provider: FundamentalProvider) -> None:
        with self._lock:
            self._apply_override_locked("fundamental", provider)
            self._fundamental[provider.id] = provider

    def list_providers(self) -> dict[str, list[dict[str, Any]]]:
        now_ts = time.time()
        with self._lock:
            ohlcv_list = [
                p.telemetry_dict("ohlcv", now_ts)
                for p in sorted(self._ohlcv.values(), key=lambda x: (-x.priority, x.id))
            ]
            fund_list = [
                p.telemetry_dict("fundamental", now_ts)
                for p in sorted(self._fundamental.values(), key=lambda x: (-x.priority, x.id))
            ]
        return {"ohlcv": ohlcv_list, "fundamental": fund_list}

    def enabled_ohlcv(self, provider_id):
        """User preference only. Daily bars and live quotes have separate health."""
        with self._lock:
            p = self._ohlcv.get(provider_id)
            return bool(p and p.enabled)

    def available_ohlcv(self, provider_id):
        with self._lock:
            p = self._ohlcv.get(provider_id)
            return bool(p and p.enabled and time.time() >= p.cooldown_until)

    def get_network_mode(self) -> str:
        with self._lock:
            return self._network_mode

    def set_network_mode(self, mode: str) -> dict[str, Any]:
        if mode not in ("auto", "domestic", "overseas_proxy"):
            raise ValueError("网络模式仅支持 auto / domestic / overseas_proxy")
        priority_presets = {
            "overseas_proxy": {"yfinance": 95, "tencent": 30, "sina": 25, "akshare_em": 10, "tdx": 5},
            "domestic": {"tencent": 85, "sina": 75, "akshare_em": 65, "yfinance": 25, "tdx": 15},
            "auto": {"tencent": 60, "yfinance": 50, "sina": 40, "akshare_em": 30, "tdx": 5},
        }
        with self._lock:
            self._network_mode = mode
            preset = priority_presets[mode]
            for pid, prio in preset.items():
                if pid in self._ohlcv:
                    self._ohlcv[pid].priority = prio
                    if pid == "yfinance" and mode == "overseas_proxy":
                        self._ohlcv[pid].enabled = True
                    self._overrides.setdefault("ohlcv", {})[pid] = {
                        "enabled": self._ohlcv[pid].enabled,
                        "priority": self._ohlcv[pid].priority,
                    }
            self._save_overrides_locked()
        return {"network_mode": mode, "providers": self.list_providers()}

    def set_ohlcv_mode(self, mode):
        if mode not in ("domestic", "overseas", "mixed"):
            raise ValueError("未知日线来源范围")
        with self._lock:
            previous = {k: p.enabled for k, p in self._ohlcv.items()}
            domestic = {"tdx", "tencent", "sina", "akshare_em"}
            selected = domestic if mode == "domestic" else {"yfinance"}
            if mode == "mixed":
                selected = domestic | {"yfinance"}
            if not selected.intersection(self._ohlcv):
                raise ValueError("所选范围暂无可用提供方")
            try:
                for k, p in self._ohlcv.items():
                    p.enabled = k in selected
                self._save_overrides_locked()
            except Exception:
                for k, p in self._ohlcv.items():
                    p.enabled = previous[k]
                raise
            for k, p in self._ohlcv.items():
                self._overrides["ohlcv"][k] = dict(enabled=p.enabled, priority=p.priority)

    def set_provider_enabled(self, kind: str, provider_id: str, enabled: bool) -> dict[str, Any]:
        if kind not in ("ohlcv", "fundamental"):
            raise ValueError(f"Unsupported provider kind: {kind}")
        with self._lock:
            pool = self._ohlcv if kind == "ohlcv" else self._fundamental
            if provider_id not in pool:
                raise ValueError(f"Unknown {kind} provider: {provider_id}")
            if kind == "ohlcv" and not enabled:
                other_enabled = [p for pid, p in pool.items() if pid != provider_id and p.enabled]
                if not other_enabled:
                    raise ValueError("至少需保留 1 个启用的行情数据源，不能全部关闭。")
            pool[provider_id].enabled = bool(enabled)
            self._overrides.setdefault(kind, {})[provider_id] = {
                "enabled": pool[provider_id].enabled,
                "priority": pool[provider_id].priority,
            }
            self._save_overrides_locked()
            return pool[provider_id].telemetry_dict(kind, time.time())

    def set_provider_priority(self, kind: str, provider_id: str, priority: int) -> dict[str, Any]:
        if kind not in ("ohlcv", "fundamental"):
            raise ValueError(f"Unsupported provider kind: {kind}")
        clamped = max(1, min(100, int(priority)))
        with self._lock:
            pool = self._ohlcv if kind == "ohlcv" else self._fundamental
            if provider_id not in pool:
                raise ValueError(f"Unknown {kind} provider: {provider_id}")
            pool[provider_id].priority = clamped
            self._overrides.setdefault(kind, {})[provider_id] = {
                "enabled": pool[provider_id].enabled,
                "priority": clamped,
            }
            self._save_overrides_locked()
            return pool[provider_id].telemetry_dict(kind, time.time())

    def _record_result(
        self,
        provider: _BaseProvider,
        latency_ms: float,
        ok: bool,
        error: str | None = None,
        trip_cooldown: bool = False,
    ) -> None:
        now_ts = time.time()
        with self._lock:
            provider.total_latency_ms += latency_ms
            provider.last_used_at = now_ts
            if ok:
                provider.success_count += 1
                provider.last_error = None
            else:
                provider.error_count += 1
                if error:
                    provider.last_error = error[:240]
                if trip_cooldown:
                    provider.cooldown_until = now_ts + provider.cooldown_seconds

    def is_in_cooldown(self, kind: str, provider_id: str) -> bool:
        now_ts = time.time()
        with self._lock:
            pool = self._ohlcv if kind == "ohlcv" else self._fundamental
            prov = pool.get(provider_id)
            return bool(prov and now_ts < prov.cooldown_until)

    def trip_cooldown(self, kind: str, provider_id: str, seconds: float | None = None) -> None:
        now_ts = time.time()
        with self._lock:
            pool = self._ohlcv if kind == "ohlcv" else self._fundamental
            prov = pool.get(provider_id)
            if prov:
                dur = float(seconds) if seconds is not None else float(prov.cooldown_seconds)
                prov.cooldown_until = max(prov.cooldown_until, now_ts + dur)

    def fetch_ohlcv_candidates(
        self,
        parsed: Any,
        lookback_days: int,
        expected_dt: pd.Timestamp,
    ) -> tuple[list[tuple[str, int, pd.DataFrame]], str | None]:
        now_ts = time.time()
        with self._lock:
            providers = [
                p
                for p in sorted(self._ohlcv.values(), key=lambda x: (-x.priority, x.id))
                if p.enabled and now_ts >= p.cooldown_until
            ]

        candidates: list[tuple[str, int, pd.DataFrame]] = []
        fallback_name: str | None = None

        for p in providers:
            # A stale domestic series must not prevent an enabled newer fallback.
            t0 = time.perf_counter()
            try:
                p_name, df = p.fetcher(parsed, lookback_days)
                lat_ms = (time.perf_counter() - t0) * 1000.0
                if p_name and not fallback_name:
                    fallback_name = p_name
                if df is not None and not df.empty:
                    self._record_result(p, lat_ms, ok=True)
                    candidates.append((p.label, p.priority, df))
                    max_dt = pd.Timestamp(df["date"].max()).normalize()
                    if max_dt >= expected_dt:
                        break
                else:
                    trip_cd = (p.id == "yfinance")
                    self._record_result(p, lat_ms, ok=False, error="empty dataframe", trip_cooldown=trip_cd)
            except Exception as exc:
                lat_ms = (time.perf_counter() - t0) * 1000.0
                self._record_result(p, lat_ms, ok=False, error=str(exc), trip_cooldown=True)

        return candidates, fallback_name

    def fetch_fundamentals(self, parsed_list: list[Any]) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
        results: dict[str, dict[str, Any]] = {}
        equity_items: list[Any] = []
        for p in parsed_list:
            key = p.canonical_key
            if p.is_etf or p.is_index:
                results[key] = {
                    "symbol": key,
                    "is_etf": bool(p.is_etf),
                    "is_index": bool(p.is_index),
                    "industry": "指数/行业ETF" if p.is_etf else "市场指数",
                    "source": "stub",
                }
            else:
                equity_items.append(p)
                results[key] = {
                    "symbol": key,
                    "is_etf": False,
                    "is_index": False,
                    "source": "",
                }

        now_ts = time.time()
        with self._lock:
            providers = [
                p
                for p in sorted(self._fundamental.values(), key=lambda x: (-x.priority, x.id))
                if p.enabled and now_ts >= p.cooldown_until
            ]

        telemetry: dict[str, Any] = {"providers": [], "equity_requested": len(equity_items)}
        if not equity_items:
            return results, telemetry

        for prov in providers:
            if prov.id == "yfinance_fundamentals":
                target_items = [
                    item
                    for item in equity_items
                    if results[item.canonical_key].get("pe_ttm") is None
                    or results[item.canonical_key].get("roe_pct") is None
                    or results[item.canonical_key].get("profit_yoy_pct") is None
                ]
            else:
                target_items = equity_items

            if not target_items:
                continue

            t0 = time.perf_counter()
            filled_syms = 0
            try:
                batch_map = prov.fetcher(target_items) or {}
                lat_ms = (time.perf_counter() - t0) * 1000.0
                for key, fields in batch_map.items():
                    if key not in results or not isinstance(fields, dict):
                        continue
                    changed = False
                    dest = results[key]
                    for fk, fv in fields.items():
                        if fv is None or (isinstance(fv, str) and not fv.strip()):
                            continue
                        if dest.get(fk) is None or (isinstance(dest.get(fk), str) and not str(dest.get(fk)).strip()):
                            dest[fk] = fv
                            changed = True
                    if changed:
                        filled_syms += 1
                        prev_src = str(dest.get("source") or "").strip()
                        if prov.id not in prev_src:
                            dest["source"] = f"{prev_src}+{prov.id}".strip("+")

                ok = filled_syms > 0
                self._record_result(
                    prov,
                    lat_ms,
                    ok=ok,
                    error=None if ok else "no fundamental rows returned",
                    trip_cooldown=(not ok and prov.id == "yfinance_fundamentals"),
                )
                telemetry["providers"].append(
                    {
                        "id": prov.id,
                        "label": prov.label,
                        "requested": len(target_items),
                        "filled": filled_syms,
                        "latency_ms": round(lat_ms, 1),
                    }
                )
            except Exception as exc:
                lat_ms = (time.perf_counter() - t0) * 1000.0
                self._record_result(prov, lat_ms, ok=False, error=str(exc), trip_cooldown=True)
                telemetry["providers"].append(
                    {
                        "id": prov.id,
                        "label": prov.label,
                        "requested": len(target_items),
                        "filled": 0,
                        "error": str(exc)[:180],
                        "latency_ms": round(lat_ms, 1),
                    }
                )

        return results, telemetry


def _fetch_eastmoney_fundamentals_batch(parsed_list: list[Any]) -> dict[str, dict[str, Any]]:
    secid_map: dict[str, Any] = {}
    for p in parsed_list:
        if p.venue not in ("XSHG", "XSHE"):
            continue
        mkt = "1" if p.venue == "XSHG" else "0"
        secid_map[f"{mkt}.{p.code}"] = p

    if not secid_map:
        return {}

    secids = list(secid_map.keys())
    out: dict[str, dict[str, Any]] = {}
    url = "https://push2.eastmoney.com/api/qt/ulist.np/get"
    fields = "f12,f13,f14,f9,f23,f20,f21,f37,f100,f184,f185,f186,f188"

    last_exc: Exception | None = None
    for te in (False, True):
        try:
            with httpx.Client(trust_env=te, timeout=6.0, headers=_EM_HEADERS) as client:
                for i in range(0, len(secids), 40):
                    chunk = secids[i : i + 40]
                    resp = client.get(
                        url,
                        params={
                            "fltt": "2",
                            "invt": "2",
                            "ut": "fa5fd1943c7b386f172d6893dbfba10b",
                            "fields": fields,
                            "secids": ",".join(chunk),
                        },
                    )
                    resp.raise_for_status()
                    diff_rows = ((resp.json() or {}).get("data") or {}).get("diff") or []
                    for row in diff_rows:
                        code = str(row.get("f12") or "").strip()
                        mkt = str(row.get("f13", "")).strip()  # 深圳市场标识是整数 0
                        parsed_obj = secid_map.get(f"{mkt}.{code}")
                        if not parsed_obj:
                            continue
                        mkt_cap = _safe_float(row.get("f20"))
                        float_cap = _safe_float(row.get("f21"))
                        ind_raw = str(row.get("f100") or "").strip()
                        out[parsed_obj.canonical_key] = {
                            "name": str(row.get("f14") or "").strip() or None,
                            "industry": None if ind_raw in ("", "-", "--") else ind_raw,
                            "pe_ttm": _safe_float(row.get("f9")),
                            "pb": _safe_float(row.get("f23")),
                            "mkt_cap_yi": round(mkt_cap / 1e8, 2) if mkt_cap is not None else None,
                            "float_cap_yi": round(float_cap / 1e8, 2) if float_cap is not None else None,
                            "roe_pct": _safe_float(row.get("f37")),
                            "rev_yoy_pct": _safe_float(row.get("f184")),
                            "profit_yoy_pct": _safe_float(row.get("f185")),
                            "gross_margin_pct": _safe_float(row.get("f186")),
                            "debt_ratio_pct": _safe_float(row.get("f188")),
                        }
            if out:
                return out
        except Exception as exc:
            last_exc = exc
            continue
    if last_exc and not out:
        raise last_exc
    return out


def _fetch_tencent_fundamentals_batch(parsed_list: list[Any]) -> dict[str, dict[str, Any]]:
    tx_map: dict[str, Any] = {}
    for p in parsed_list:
        if p.venue not in ("XSHG", "XSHE", "BJSE"):
            continue
        prefix = "sh" if p.venue == "XSHG" else ("sz" if p.venue == "XSHE" else "bj")
        tx_map[f"{prefix}{p.code}"] = p

    if not tx_map:
        return {}

    keys = list(tx_map.keys())
    out: dict[str, dict[str, Any]] = {}
    headers = {**_EM_HEADERS, "Referer": "https://gu.qq.com/"}

    last_exc: Exception | None = None
    for te in (False, True):
        try:
            with httpx.Client(trust_env=te, timeout=5.0, headers=headers) as client:
                for i in range(0, len(keys), 40):
                    chunk = keys[i : i + 40]
                    resp = client.get(f"https://qt.gtimg.cn/q={','.join(chunk)}")
                    resp.raise_for_status()
                    text = resp.content.decode("gbk", errors="ignore")
                    for line in text.split(";"):
                        if "=" not in line or '"' not in line:
                            continue
                        lhs, rhs = line.split("=", 1)
                        tx_code = lhs.strip().split("_")[-1]
                        parsed_obj = tx_map.get(tx_code)
                        if not parsed_obj:
                            continue
                        inner = rhs.strip().strip('"')
                        parts = inner.split("~")
                        if len(parts) < 47:
                            continue
                        pe_val = _safe_float(parts[39])
                        pb_val = _safe_float(parts[46])
                        mkt_cap = _safe_float(parts[45])
                        float_cap = _safe_float(parts[44])
                        out[parsed_obj.canonical_key] = {
                            "name": parts[1].strip() or None,
                            "pe_ttm": pe_val,
                            "pb": pb_val,
                            "mkt_cap_yi": round(mkt_cap, 2) if mkt_cap is not None else None,
                            "float_cap_yi": round(float_cap, 2) if float_cap is not None else None,
                        }
            if out:
                return out
        except Exception as exc:
            last_exc = exc
            continue
    if last_exc and not out:
        raise last_exc
    return out


def _fetch_one_yfinance_fundamental(parsed: Any) -> tuple[str, dict[str, Any]] | None:
    if not getattr(parsed, "yahoo_symbol", None):
        return None
    try:
        import yfinance as yf
        info = yf.Ticker(parsed.yahoo_symbol).info or {}
    except Exception:
        return None
    if not isinstance(info, dict) or not info:
        return None

    pe_ttm = _safe_float(info.get("trailingPE"))
    pb = _safe_float(info.get("priceToBook"))
    roe = _safe_float(info.get("returnOnEquity"))
    rev_g = _safe_float(info.get("revenueGrowth"))
    earn_g = _safe_float(info.get("earningsGrowth"))
    gm = _safe_float(info.get("grossMargins"))
    div_y = _safe_float(info.get("dividendYield"))
    mkt_cap = _safe_float(info.get("marketCap"))
    ind = str(info.get("industry") or info.get("sector") or "").strip() or None

    # yfinance >= 0.2.54 returns dividendYield already in percentage points (e.g. 3.44 means 3.44%, 0.1 means 0.1%).
    rec = {
        "industry": ind,
        "pe_ttm": round(pe_ttm, 2) if pe_ttm is not None else None,
        "pb": round(pb, 2) if pb is not None else None,
        "roe_pct": round(roe * 100.0, 2) if roe is not None else None,
        "rev_yoy_pct": round(rev_g * 100.0, 2) if rev_g is not None else None,
        "profit_yoy_pct": round(earn_g * 100.0, 2) if earn_g is not None else None,
        "gross_margin_pct": round(gm * 100.0, 2) if gm is not None else None,
        "div_yield_pct": round(div_y, 2) if div_y is not None else None,
        "mkt_cap_yi": round(mkt_cap / 1e8, 2) if mkt_cap is not None else None,
    }
    if all(v is None for v in rec.values()):
        return None
    return parsed.canonical_key, rec


def _fetch_yfinance_fundamentals(parsed_list: list[Any]) -> dict[str, dict[str, Any]]:
    targets = [p for p in parsed_list if getattr(p, "yahoo_symbol", None)][:40]
    if not targets:
        return {}
    # Fast single-symbol probe so domestic networks fail fast & trip cooldown instead of hanging 40 requests.
    first_res = _fetch_one_yfinance_fundamental(targets[0])
    if first_res is None:
        raise RuntimeError("Yahoo Finance 财报接口当前不可达（国内网络正常现象），已进入冷却跳过")
    out: dict[str, dict[str, Any]] = {first_res[0]: first_res[1]}
    rest = targets[1:]
    if rest:
        with ThreadPoolExecutor(max_workers=6) as pool:
            for res in pool.map(_fetch_one_yfinance_fundamental, rest):
                if res:
                    k, rec = res
                    out[k] = rec
    return out


provider_registry = DataProviderRegistry()
provider_registry.register_fundamental(
    FundamentalProvider(
        id="eastmoney_val_batch",
        label="东方财富批量估值与财务",
        priority=30,
        cooldown_seconds=60.0,
        fetcher=_fetch_eastmoney_fundamentals_batch,
    )
)
provider_registry.register_fundamental(
    FundamentalProvider(
        id="tencent_val_batch",
        label="腾讯财经批量估值",
        priority=20,
        cooldown_seconds=60.0,
        fetcher=_fetch_tencent_fundamentals_batch,
    )
)
provider_registry.register_fundamental(
    FundamentalProvider(
        id="yfinance_fundamentals",
        label="Yahoo Finance 财报补充",
        priority=10,
        cooldown_seconds=300.0,
        fetcher=_fetch_yfinance_fundamentals,
    )
)
