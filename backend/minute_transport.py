"""Bounded minute requests. Keep source identity, never splice bars across providers."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import math
import threading
import time

import httpx

from . import minute_feed as feed, research_session, intraday_market as market
from .data_providers import provider_registry

_LOCK = threading.Lock()
_pause_until = 0.
_pause_reason = ""
_ERRORS = (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError, httpx.HTTPError, OSError)


def _failure(exc):
    if isinstance(exc, httpx.HTTPStatusError):
        return "HTTP " + str(exc.response.status_code)
    if isinstance(exc, httpx.TimeoutException):
        return "超时"
    if isinstance(exc, (httpx.HTTPError, OSError)):
        return "连接失败"
    return "格式异常"


def _primary(client, code, at):
    global _pause_until, _pause_reason
    with _LOCK:
        if time.monotonic() < _pause_until:
            return None, _pause_reason
    try:
        r = client.get("https://web.ifzq.gtimg.cn/appstock/app/minute/query", params={"code": code})
        r.raise_for_status()
        if r.text.lstrip().startswith("<"):
            reason = "网页响应"
        else:
            bar = feed.closed_minutes(r.json()["data"][code]["data"], at)
            return bar, "" if bar else "分钟不合格"
    except _ERRORS as exc:
        reason = _failure(exc)
        if reason not in {"HTTP 501", "HTTP 403", "HTTP 429"}:
            return None, reason
    # A provider-wide refusal is not a reason to retry every symbol.
    with _LOCK:
        _pause_until, _pause_reason = time.monotonic() + 300, reason
    return None, reason


def _cls(client, code, day):
    r = client.get("https://x-quote.cls.cn/quote/stock/tline",
                   params=dict(secu_code=code, app="CailianpressWeb", os="web", sv="8.4.6"),
                   headers={"Referer": "https://www.cls.cn/"})
    r.raise_for_status()
    raw = r.json()
    if raw["code"] != 200 or not raw["data"]["line"]:
        raise ValueError("empty")
    for p in raw["data"]["line"]:
        if str(p["date"]) != day:
            raise ValueError("date")
        yield str(p["minute"]).zfill(4), p["last_px"], p["business_balance"], p["av_px"], p["business_amount"]


def _ths(client, code, day):
    symbol = "hs_" + code[2:]
    r = client.get("https://d.10jqka.com.cn/v6/time/" + symbol + "/last.js",
                   headers={"Referer": "https://stockpage.10jqka.com.cn/"})
    r.raise_for_status()
    text = r.text.strip().rstrip(";")
    prefix = "quotebridge_v6_time_" + symbol + "_last("
    if not text.startswith(prefix) or not text.endswith(")"):
        raise ValueError("envelope")
    raw = json.loads(text[len(prefix):-1])[symbol]
    if str(raw["date"]) != day or raw.get("stop"):
        raise ValueError("date or suspension")
    for row in raw["data"].rstrip(";").split(";"):
        yield row.split(",")


def normalize(points, at):
    """Both feeds give per-minute shares and yuan. Require the session from its open."""
    day = at.strftime("%Y%m%d")
    cutoff = at.strftime("%H%M")
    lines = []
    shares = 0
    amount = 0.
    last_volume = 0
    previous = 569
    for label, close, value, average, volume in points:
        if len(label) != 4 or not label.isdigit() or int(label[2:]) >= 60:
            return None
        if label >= cutoff:
            break
        slot = int(label[:2])*60 + int(label[2:])
        if not (570 <= slot <= 690 or 780 <= slot < 897):
            return None
        if slot != previous + 1 and not (previous == 690 and slot in (780, 781)):
            return None
        previous = slot
        close, value, average, volume = map(float, (close, value, average, volume))
        if (not all(map(math.isfinite, (close, value, average, volume))) or min(close, average) <= 0
                or min(volume, value) < 0 or not volume.is_integer() or bool(volume) != bool(value)):
            return None
        last_volume = int(volume)
        shares += last_volume
        amount += value
        if not shares or abs(amount / shares - average) > max(.0011, average * .001):
            return None
        lines.append(f"{label} {close} {shares/100} {amount}")
    # Reuse the frozen closed-minute, VWAP, turnover and continuity checks.
    bar = feed.closed_minutes(dict(date=day, data=lines), at)
    if bar:
        # Subtracting fractional lots can lose a share to floating-point truncation.
        bar["volume"] = last_volume
    return bar


def domestic_enabled():
    return any(provider_registry.enabled_ohlcv(k) for k in ("tencent","sina","tdx","akshare_em"))


def live_quotes(keys):
    if not keys or not research_session.present() or not provider_registry.enabled_ohlcv("tencent"):
        return {}
    try:
        return market.quotes(keys)
    except _ERRORS:
        return {}


def confirmations(keys, at):
    if not keys or not domestic_enabled():
        return {}, {"detail":"无候选或国内行情未启用", "providers":{}}

    if at.strftime("%H%M") < "0934" or "1300" <= at.strftime("%H%M") < "1304":
        return {}, {"detail": "等待连续 4 根已结束的分钟线", "providers": {}}
    day = at.strftime("%Y%m%d")
    deadline = time.monotonic() + 16

    def one(key):
        if not research_session.present() or time.monotonic() >= deadline:
            return key, None, "", "超时"
        code = feed.ticker(key)
        if provider_registry.enabled_ohlcv("tencent"):
            bar, reason = _primary(client, code, at)
        else:
            bar, reason = None, "已禁用"
        if bar:
            return key, bar, "腾讯", ""
        providers = [("同花顺", _ths)]
        if feed.asset(key) == "stock" and not code.startswith("bj"):
            providers.insert(0, ("财联社", _cls))
        issue = "未通过"
        for name, fetch in providers:
            if not research_session.present() or time.monotonic() >= deadline:
                issue = "超时"
                break
            try:
                bar = normalize(fetch(client, code, day), at)
                if bar:
                    return key, bar, name, reason
                issue = "延迟或不合格"
            except _ERRORS as exc:
                issue = _failure(exc)
        return key, None, "", reason + " / 备源" + issue

    with httpx.Client(timeout=2.5, trust_env=False, headers={"User-Agent": "Mozilla/5.0"}) as client, \
            ThreadPoolExecutor(max_workers=4) as workers:
        results = list(workers.map(one, keys))
        failed = [k for k,b,_,why in results if not b and "501" not in why and "403" not in why and "429" not in why]
        if (failed and at.second<15 and time.monotonic()+6<deadline and research_session.present()
                and any(b for _,b,_,_ in results)):
            time.sleep(.35)
            retry = {r[0]:r for r in workers.map(one,failed[:4]) if r[1]}
            results = [retry.get(r[0],r) for r in results]
    bars = {k: b for k, b, _, _ in results if b}
    sources = {k: src for k, b, src, _ in results if b}
    detail = [f"{src} {n}" for src, n in Counter(sources.values()).items()]
    issues = Counter(reason.split(" / ")[0] for _, _, _, reason in results if reason)
    detail.extend(f"腾讯{why} {n}" for why, n in issues.items())
    detail.extend(f"{why} {n}" for why, n in Counter(
        reason.split(" / ")[-1] for _, b, _, reason in results if not b and " / " in reason).items())
    return bars, {"detail": " · ".join(detail), "providers": sources}
