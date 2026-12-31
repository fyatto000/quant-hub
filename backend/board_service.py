"""Read-only TDX sectors. A sector ID is never an orderable security."""
import io
import json
import math
import re
import struct
import threading
import time
import unicodedata
import zipfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from functools import lru_cache
from uuid import uuid4

import httpx
from pytdx.hq import TdxHq_API

from .config import DATA_DIR
from .market_data import KNOWN_SYMBOL_NAMES, _tdx_candidate_hosts, search_ashare_symbols
from .trading_calendar import CST, latest_session

ROOT = DATA_DIR / "boards"
CATALOG = ROOT / "tdx.json"
FEATURED = {
    "880656": ("CPO概念", "概念", ("CPO", "共封装光学", "光电共封装"), "BK1128"),
    "880550": ("PCB概念", "概念", ("PCB", "印制电路板概念"), "BK0877"),
    "881321": ("半导体设备", "研究行业", ("半导体装备", "BDTSB"), "BK1326"),
    "881334": ("PCB", "研究行业", ("印制电路板", "印刷电路板"), "BK1340"),
}
KINDS = {"4": "概念", "12": "研究行业", "2": "行业", "5": "风格", "3": "地域"}
VERSION = 2
_sync = threading.Lock()
_refreshing = threading.Lock()
_region_lock = threading.Lock()
_retry_at = 0
_fetch = threading.BoundedSemaphore(3)


def _save(path, data):
    path.parent.mkdir(exist_ok=True, parents=True)
    tmp = path.with_suffix("." + uuid4().hex + ".tmp")
    try:
        tmp.write_text(json.dumps(data, allow_nan=False, ensure_ascii=False), encoding="utf8")
        tmp.replace(path)
        if path == CATALOG:
            _cached.cache_clear()  # Two saves within one clock tick share a timestamp on Windows.
    finally:
        tmp.unlink(missing_ok=True)


def _read(path):
    try:
        return json.loads(path.read_text(encoding="utf8"))
    except (OSError, ValueError):
        return {}


def _symbol(code):
    if not re.fullmatch(r"(?:[03648]\d{5}|92\d{4})", code):
        return None
    return ("sh" if code[0] == "6" else "sz" if code[0] in "03" else "bj") + code


def _blocks(raw):
    count = struct.unpack_from("<H", raw, 384)[0]
    if len(raw) != 386 + count * 2813:
        raise ValueError("板块文件长度不符")
    result = {}
    for offset in range(386, len(raw), 2813):
        name, n = struct.unpack_from("<9sH", raw, offset)
        if n > 400:
            raise ValueError("板块记录超长")
        codes = [raw[i:i+6].decode("ascii") for i in range(offset+13, offset+13+7*n, 7)]
        result[name.split(b"\0")[0].decode("gbk").strip()] = codes
    return result


def _directory(indices, industries, concepts, styles, extra):
    extended = defaultdict(set)
    group = None
    for line in extra.splitlines():
        if line.startswith("#"):
            group = line[1:].strip()
        elif group and len(line) == 7 and line[0] in "012":
            symbol = _symbol(line[1:])
            if symbol and symbol.startswith({"0": "sz", "1": "sh", "2": "bj"}[line[0]]):
                extended[group].add(symbol)
    groups = defaultdict(list)
    for line in industries.splitlines():
        fields = line.split("|")
        if len(fields) < 6 or not _symbol(fields[1]):
            continue
        # Both traditional (T) and research (X) industry hierarchies.
        for tag in (fields[2], fields[5]):
            for end in range(3, len(tag)+1, 2):
                groups[tag[:end]].append(fields[1])
    boards = {}
    for line in indices.splitlines():
        fields = line.split("|")
        if len(fields) < 6:
            continue
        name, code, kind, _, _, key = fields[:6]
        label = KINDS.get(kind)
        if not label or not name or not re.fullmatch(r"88[01]\d{3}", code):
            continue
        source = {"4": concepts, "5": styles, "3": {}}.get(kind, groups)
        codes = source.get(key, [])
        members = {s for c in codes if (s := _symbol(c))}
        capped = kind in ("4", "5") and len(codes) == 400
        if kind == "5":
            members.update(extended.get(key, ()), extended.get(name, ()))
        boards[code] = dict(name=name, kind=label, members=sorted(members), capped=capped)
    return boards


def _download(api):
    raw = bytearray()
    for _ in range(256):
        part = api.get_report_file("zhb.zip", len(raw))
        if not part or len(raw) > 8_000_000:
            raise ValueError("板块目录下载中断")
        if not part["chunksize"]:
            break
        raw.extend(part["chunkdata"])
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        name = "tdxzs3.cfg"
        if archive.getinfo(name).file_size > 3_000_000:
            raise ValueError("目录过大")
        indices = archive.read(name).decode("gbk")
        extra = ""
        if "spblock.dat" in archive.namelist() and archive.getinfo("spblock.dat").file_size <= 8000000:
            extra = archive.read("spblock.dat").decode("gbk", "replace")

    def block(name):
        size = api.get_block_info_meta(name)["size"]
        if not 0 < size <= 8_000_000:
            raise ValueError("成分数据缺失")
        payload = b"".join(api.get_block_info(name, i, min(30000, size-i)) for i in range(0, size, 30000))
        if len(payload) != size:
            raise ValueError("成分数据不完整")
        return payload

    boards = _directory(indices, block("tdxhy.cfg").decode("gbk"),
                        _blocks(block("block_gn.dat")), _blocks(block("block_fg.dat")), extra)
    if len(boards) < 500 or set(KINDS.values()) != {b["kind"] for b in boards.values()}:
        raise ValueError("板块目录不完整，保留旧目录")
    return boards


@lru_cache(maxsize=1)
def _cached(path, stamp):
    return _read(path)


def _catalog():
    try:
        return _cached(CATALOG, CATALOG.stat().st_mtime_ns)
    except OSError:
        return {}


def _fresh(data):
    return data.get("version") == VERSION and data.get("boards") and 0 <= time.time() - data["ts"] < 21600


def catalog():
    global _retry_at
    with _sync:
        old = _catalog()
        now = time.time()
        if _fresh(old):
            return old, False
        if now < _retry_at:
            if old.get("boards"):
                return old, True
            raise RuntimeError("通达信目录暂不可用，请稍后重试")
        for ip, port in _tdx_candidate_hosts()[:3]:
            try:
                with TdxHq_API().connect(ip, port, time_out=3) as api:
                    boards = _download(api)
                value = dict(version=VERSION, ts=time.time(), boards=boards)
                _save(CATALOG, value)
                return value, False
            except Exception:
                continue
        _retry_at = time.time() + 60
        if old.get("boards"):
            return old, True
        raise RuntimeError("通达信板块目录暂不可用，请稍后重试")


def _refresh_catalog():
    try:
        catalog()
    except RuntimeError:
        pass
    finally:
        _refreshing.release()


def _search_catalog():
    # Stock autocomplete should not wait for a periodic full catalog download.
    data = _catalog()
    if data.get("version") != VERSION or not data.get("boards"):
        return catalog()[0]["boards"]
    if not _fresh(data) and time.time() >= _retry_at and _refreshing.acquire(blocking=False):
        threading.Thread(target=_refresh_catalog, daemon=True).start()
    return data["boards"]


def _normalize(text):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text)).upper().removesuffix("板块")


def _aliases(code, name):
    aliases = list(FEATURED[code][2]) if code in FEATURED else []
    if name.endswith("概念") and len(name) > 2:
        aliases.append(_normalize(name[:-2]))
    return list(dict.fromkeys(aliases))


def search(query, limit=10):
    key = _normalize(query).removeprefix("TDX:")
    if not key or (key.isdecimal() and not key.startswith(("880", "881"))):
        return []
    try:
        boards = _search_catalog()
    except RuntimeError:
        boards = {c: dict(name=f[0], kind=f[1]) for c, f in FEATURED.items()}
    hits = []
    for code, board in boards.items():
        aliases = _aliases(code, board["name"])
        names = [code, _normalize(board["name"]), *aliases]
        if not any(key in s for s in names):
            continue
        rank = 0 if key in names else 1 if any(s.startswith(key) for s in names) else 2
        hits.append((rank, code, dict(type="board", name=board["name"], code=code,
                                      canonical_key="TDX:" + code, source="通达信", kind=board["kind"])))
    return [item for _, _, item in sorted(hits)[:limit]]


def combined_search(query, limit, ai=False):
    raw = query.strip()
    explicit = raw.endswith("板块") or raw.upper().startswith("TDX:") or re.fullmatch(r"88[01]\d{3}", raw)
    key = _normalize(raw).removeprefix("TDX:")
    hits = search(key, limit)
    if explicit:
        return hits
    if hits and raw.endswith("概念"):
        return hits
    # Generic names may also match a stock or ETF. Keep the stock lookup
    # available, but never ask the LLM to invent a board identifier.
    stocks = search_ashare_symbols(query, limit=limit, allow_ai=ai and not hits,
                                   auto_ai=not hits)
    if hits:
        exact = [x for x in hits if key == _normalize(x["name"]) or key in _aliases(x["code"], x["name"])]
        others = [x for x in hits if x not in exact]
        return (exact + stocks[:max(1, limit-3)] + others + stocks[max(1, limit-3):])[:limit]
    return stocks


def listing():
    data, stale = catalog()
    items = [dict(code=k, name=v["name"], kind=v["kind"], aliases=_aliases(k, v["name"]))
             for k, v in data["boards"].items()]
    return dict(items=items, stale=stale, asof=_stamp(data["ts"]))


def _stamp(ts):
    return datetime.fromtimestamp(ts, CST).strftime("%Y-%m-%d %H:%M")


def _number(raw):
    try:
        v = float(raw)
        return v if math.isfinite(v) else None
    except (ValueError, TypeError):
        return None


def _lots(raw):
    lots = _number(raw)
    return int(lots)*100 if lots is not None and lots >= 0 and lots.is_integer() else None


def _quotes(text, allowed):
    out = {}
    for symbol, value in re.findall(r'v_((?:sz|sh|bj)\d{6})="([^"]*)"', text):
        f = value.split("~")
        if symbol not in allowed or len(f) < 38 or f[2] != symbol[2:]:
            continue
        try:
            stamp = datetime.strptime(f[30][:14], "%Y%m%d%H%M%S")
        except ValueError:
            continue
        price, prev, amount = map(_number, (f[3], f[4], f[37]))
        if not price or not prev or price < 0 or prev < 0:
            continue
        out[symbol] = dict(name=f[1], price=price, pct=round(100*(price/prev-1), 2),
                           amount=amount, stamp=stamp.strftime("%Y-%m-%d %H:%M"),
                           quoted_at=stamp.replace(tzinfo=CST).isoformat(timespec="seconds"),
                           previous=prev, opening=_number(f[5]), volume=_number(f[6]),
                           bid=_number(f[9]), ask=_number(f[19]),
                           limit_up=_number(f[47]) if len(f)>47 else None,
                           limit_down=_number(f[48]) if len(f)>48 else None,
                           bid_qty=_lots(f[10]), ask_qty=_lots(f[20]))
    return out


def _batch(client, symbols):
    try:
        r = client.get("https://qt.gtimg.cn/q=" + ",".join(symbols), headers={"Referer": "https://gu.qq.com/"})
        r.raise_for_status()
        return _quotes(r.content.decode("gbk", "replace"), symbols)
    except httpx.HTTPError:
        return {}


def _intraday(client, code, name):
    # Cross-provider reference only. Never synthesize index values from today's members.
    header = {"Referer": "https://quote.eastmoney.com/"}
    try:
        if code in FEATURED:
            bk = FEATURED[code][3]
        else:
            r = client.get("https://searchapi.eastmoney.com/api/suggest/get", headers=header, params={
                "input": name, "type": "14", "count": 12, "token": "D43BF722C8E33BDC906FB84D85E326E8"})
            rows = r.json()["QuotationCodeTable"]["Data"] or []
            bk = next(x["Code"] for x in rows if str(x["MktNum"]) == "90"
                      and x["Name"] == name and re.fullmatch(r"BK\d+", x["Code"]))
        r = client.get("https://push2.eastmoney.com/api/qt/stock/trends2/get", headers=header, params={
            "secid": "90." + bk, "fields1": "f1,f2,f3,f4,f5,f6,f7,f8,f9,f10,f11,f12,f13",
            "fields2": "f51,f52,f53,f54,f55,f56,f57,f58", "ndays": 1, "iscr": 0})
        d = r.json()["data"]
        prev = _number(d["preClose"])
        if not prev or prev <= 0 or d["code"] != bk:
            return None
        points = []
        for line in d["trends"]:
            stamp, _, close, *_ = line.split(",")
            price = _number(close)
            if price and price > 0:
                points.append([datetime.strptime(stamp, "%Y-%m-%d %H:%M").strftime("%Y-%m-%d %H:%M"), price])
        if points:
            return dict(code=bk, name=d["name"], points=points, previous=prev)
    except (httpx.HTTPError, KeyError, ValueError, TypeError, StopIteration, AttributeError):
        return None


def _region_groups(rows):
    groups = defaultdict(set)
    for row in rows:
        province = row.get("PROVINCE") or ""
        symbol = _symbol(row.get("SECURITY_CODE") or "")
        if not symbol or not province:
            continue
        if province == "广东" and "深圳市" in (row.get("REG_ADDRESS") or ""):
            province = "深圳"
        if province == "内蒙古":
            province = "内蒙"
        groups[province].add(symbol)
    return {k: sorted(v) for k, v in groups.items()}


def _download_regions():
    with httpx.Client(trust_env=False, timeout=7) as client:
        def page(i):
            response = client.get("https://datacenter-web.eastmoney.com/api/data/v1/get", params={
                "reportName": "RPT_F10_ORG_BASICINFO", "columns": "SECURITY_CODE,PROVINCE,REG_ADDRESS",
                "pageNumber": i, "pageSize": 500, "sortColumns": "SECURITY_CODE", "sortTypes": 1,
                "source": "WEB", "client": "WEB", "filter": '(SECURITY_TYPE_CODE="058001001")(LISTING_STATE="0")'})
            response.raise_for_status()
            return response.json()["result"]
        first = page(1)
        pages = int(first["pages"])
        if not 1 <= pages <= 30:
            raise ValueError("地域资料页数异常")
        rows = list(first["data"])
        with ThreadPoolExecutor(max_workers=3) as pool:
            for part in pool.map(page, range(2, pages + 1)):
                rows.extend(part["data"])
        if len({r["SECURITY_CODE"] for r in rows}) != first["count"]:
            raise ValueError("地域资料不完整")
        return _region_groups(rows)


def _regions():
    path = ROOT / "regions.json"
    with _region_lock:
        data = _read(path)
        if not 0 <= time.time() - data.get("ts", 0) < 86400:
            try:
                data = dict(ts=time.time(), groups=_download_regions())
                _save(path, data)
            except (httpx.HTTPError, ValueError, TypeError, KeyError, OSError):
                return data, True
        return data, False


def _batch_tradingview(symbols):
    """Overseas fallback for A-share board constituent Chinese names & quotes (works under Global TUN proxy)."""
    tv_map = {}
    for s in symbols:
        if len(s) != 8 or not s[2:].isdigit():
            continue
        ex = {"sh": "SSE", "sz": "SZSE", "bj": "BSE"}.get(s[:2])
        if ex:
            tv_map[f"{ex}:{s[2:]}"] = s
    if not tv_map:
        return {}

    tickers = list(tv_map.keys())
    out = {}
    for i in range(0, len(tickers), 200):
        chunk = tickers[i : i + 200]
        payload = {
            "options": {"lang": "zh"},
            "symbols": {"tickers": chunk, "query": {"types": []}},
            "columns": ["name", "description", "close", "change", "open", "volume", "Value.Traded", "time", "time|1"],
        }
        data = None
        for te in (True, False):
            try:
                with httpx.Client(trust_env=te, timeout=6.0, headers={"User-Agent": "Mozilla/5.0"}) as client:
                    r = client.post(
                        "https://scanner.tradingview.com/china/scan?label-product=screener-stock",
                        json=payload,
                    )
                    if r.status_code == 200:
                        data = (r.json() or {}).get("data") or []
                        break
            except Exception:
                continue
        if not data:
            continue
        for item in data:
            tv_sym = item.get("s")
            orig = tv_map.get(tv_sym)
            vals = item.get("d") or []
            if tv_sym not in chunk or not orig or len(vals) < 9 or str(vals[0]) != orig[2:]:
                continue
            price = _number(vals[2])
            if not price or price <= 0:
                continue
            chg = _number(vals[3])
            if chg is None or chg <= -100:
                continue
            try:
                session = datetime.fromtimestamp(vals[7], CST).date()
                minute = datetime.fromtimestamp(vals[8], CST)
            except (ValueError, TypeError, OverflowError, OSError):
                continue
            if minute.date() != session or minute > datetime.now(CST):
                continue
            stamp_str = minute.strftime("%Y-%m-%d %H:%M")
            quoted_iso = minute.isoformat(timespec="seconds")
            pct = round(chg, 2)
            prev = round(price / (1.0 + pct / 100.0), 4) if abs(1.0 + pct / 100.0) > 1e-6 else price
            opening = _number(vals[4])
            vol = _number(vals[5])
            val_traded = _number(vals[6])
            amount_wan = round(val_traded / 10000.0, 2) if (val_traded is not None and val_traded >= 0) else None
            zh_name = str(vals[1] or "").strip() or KNOWN_SYMBOL_NAMES.get(orig[2:]) or orig[2:]
            out[orig] = dict(
                name=zh_name,
                price=round(price, 3),
                pct=pct,
                amount=amount_wan,
                stamp=stamp_str,
                quoted_at=quoted_iso,
                previous=prev,
                opening=opening,
                volume=vol,
                bid=None,
                ask=None,
            )
    return out


def _is_overseas_proxy_mode() -> bool:
    try:
        from .data_providers import provider_registry
        return provider_registry.get_network_mode() == "overseas_proxy"
    except Exception:
        return False


def _snapshot(code, board):
    symbols = board["members"]
    quotes = {}
    tc_count = 0
    tv_count = 0
    trend_val = None
    if not _is_overseas_proxy_mode():
        with httpx.Client(trust_env=False, timeout=3.5, headers={"User-Agent": "Mozilla/5.0"}) as client:
            with ThreadPoolExecutor(max_workers=4) as pool:
                line = pool.submit(_intraday, client, code, board["name"])
                batches = [symbols[i:i+70] for i in range(0, len(symbols), 70)]
                for batch in pool.map(lambda group: _batch(client, group), batches):
                    quotes.update(batch)
            trend_val = line.result()
    tc_count = len(quotes)
    session = latest_session(datetime.now(CST)).isoformat()
    missing = [s for s in symbols if quotes.get(s, {}).get("stamp", "")[:10] != session]
    if missing:
        tv_quotes = _batch_tradingview(missing)
        for symbol, quote in tv_quotes.items():
            if quote["stamp"] > quotes.get(symbol, {}).get("stamp", ""):
                quotes[symbol] = quote
                tv_count += 1
    if tc_count and tv_count:
        q_source = "腾讯 + TradingView备源"
    elif tv_count:
        q_source = "TradingView海外备源"
    else:
        q_source = "腾讯行情"
    return dict(ts=time.time(), quotes=quotes, trend=trend_val, quote_source=q_source, verified_stamps=True)


def index_trend(code, refresh=False):
    """A watch card only needs the mapped index, never hundreds of member quotes."""
    if not re.fullmatch(r"88[01]\d{3}", code):
        raise ValueError("板块代码无效")
    data, _ = catalog()
    board = data["boards"].get(code)
    if not board:
        raise ValueError("未找到该通达信板块")
    snap = _read(ROOT / (code + ".json"))
    trend = snap.get("trend")
    if refresh or not trend or not 0 <= time.time() - snap.get("ts", 0) < 90:
        with _fetch, httpx.Client(trust_env=False, timeout=3.5, headers={"User-Agent": "Mozilla/5.0"}) as client:
            trend = _intraday(client, code, board["name"])
    return dict(code=code, expected=latest_session(datetime.now(CST)).isoformat(), trend=trend)


def detail(code, refresh=False):
    if not re.fullmatch(r"88[01]\d{3}", code):
        raise ValueError("板块代码无效")
    data, stale = catalog()
    if code not in data["boards"]:
        raise ValueError("未找到该通达信板块")
    board = data["boards"][code]
    source = "通达信名单 " + _stamp(data["ts"])
    note = ""
    if board["kind"] == "地域":
        regions, old = _regions()
        members = regions.get("groups", {}).get(board["name"].removesuffix("板块"), [])
        board = dict(board, members=members)
        source = "东财注册地匹配" + (" " + _stamp(regions["ts"]) if regions else "")
        note = "地域按在市 A 股注册地近似划分，深圳单列，可能与通达信不同"
        if old:
            note += "，地域资料同步失败"
    elif board.get("capped"):
        note = "原始文件有 400 只上限，统计仅覆盖已取得的成分"
    if not board["members"]:
        note = "暂无可用的成分名单" + (" · " + note if note else "")
    path = ROOT / (code + ".json")
    snap = _read(path)
    if "TradingView" in snap.get("quote_source", "") and not snap.get("verified_stamps"):
        snap = {}
    cached = False
    stamp = snap.get("ts", 0)
    if refresh or stamp < data["ts"] or not 0 <= time.time() - stamp < 90:
        with _fetch:
            result = _snapshot(code, board)
        if result["quotes"] or not snap or not board["members"]:
            snap = result
            if result["quotes"]:
                _save(path, snap)
        else:
            cached = True
    rows = []
    for s in board["members"]:
        venue = {"sh":"XSHG", "sz":"XSHE", "bj":"BJSE"}[s[:2]]
        q_row = dict(snap["quotes"].get(s, {}))
        if not q_row.get("name"):
            fallback_n = KNOWN_SYMBOL_NAMES.get(s[2:])
            if fallback_n:
                q_row["name"] = fallback_n
        rows.append(dict(code=s[2:], key=venue+":"+s[2:], **q_row))
    expected = latest_session(datetime.now(CST)).isoformat()
    for row in rows:
        row["current"] = row.get("stamp", "")[:10] == expected
    rows.sort(key=lambda r: (not r["current"], -r.get("pct", -1000), r["code"]))
    return dict(code=code, name=board["name"], kind=board["kind"], rows=rows,
                expected=expected, trend=snap.get("trend"), fetched=_stamp(snap["ts"]),
                member_source=source, quote_source=snap.get("quote_source") or "腾讯行情",
                note=note, stale=stale, cached=cached)


_BOARD_HIST_CACHE: dict[tuple[str, int], tuple[float, dict]] = {}


def _resolve_em_bk_code(code: str, name: str) -> str | None:
    if code in FEATURED:
        return FEATURED[code][3]
    header = {"Referer": "https://quote.eastmoney.com/", "User-Agent": "Mozilla/5.0"}
    for te in (False, True):
        try:
            with httpx.Client(trust_env=te, timeout=3.0, headers=header) as client:
                r = client.get(
                    "https://searchapi.eastmoney.com/api/suggest/get",
                    params={
                        "input": name,
                        "type": "14",
                        "count": 12,
                        "token": "D43BF722C8E33BDC906FB84D85E326E8",
                    },
                )
                rows = (r.json() or {}).get("QuotationCodeTable", {}).get("Data") or []
                for x in rows:
                    if str(x.get("MktNum")) == "90" and re.fullmatch(r"BK\d+", str(x.get("Code") or "")):
                        if _normalize(str(x.get("Name") or "")) == _normalize(name):
                            return str(x["Code"])
        except Exception:
            continue
    return None


def _fetch_em_board_kline(bk_code: str, days: int) -> list[dict] | None:
    header = {"Referer": "https://quote.eastmoney.com/", "User-Agent": "Mozilla/5.0"}
    for te in (False, True):
        try:
            with httpx.Client(trust_env=te, timeout=4.0, headers=header) as client:
                r = client.get(
                    "https://push2his.eastmoney.com/api/qt/stock/kline/get",
                    params={
                        "secid": f"90.{bk_code}",
                        "fields1": "f1,f2,f3,f4,f5,f6",
                        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58",
                        "klt": "101",
                        "fqt": "1",
                        "lmt": str(max(60, min(days, 500))),
                        "end": "20500101",
                    },
                )
                node = (r.json() or {}).get("data") or {}
                if node.get("code") != bk_code:
                    continue
                klines = node.get("klines") or []
                bars = []
                for row in klines:
                    parts = str(row).split(",")
                    if len(parts) < 7:
                        continue
                    o, c, h, l, v, amt = map(_number, parts[1:7])
                    stamp = datetime.strptime(parts[0], "%Y-%m-%d").date()
                    if (None in (o, c, h, l, v, amt) or min(v, amt) < 0 or not 0 < l <= min(o, c)
                            or h < max(o, c) or stamp > datetime.now(CST).date()
                            or (bars and parts[0] <= bars[-1]["date"])):
                        raise ValueError("板块日线日期或价格异常")
                    bars.append(
                        {
                            "date": parts[0],
                            "open": round(o, 2),
                            "high": round(max(h, o, c), 2),
                            "low": round(min(l, o, c), 2),
                            "close": round(c, 2),
                            "volume": round(max(0.0, v or 0.0), 0),
                            "amount": round(max(0.0, amt or 0.0), 0),
                        }
                    )
                if len(bars) >= 10:
                    return bars[-days:]
        except Exception:
            continue
    return None


class _EqualBars(list):
    """Keep the frozen basket and unrounded one-session returns off the chart rows."""

    def __init__(self, members, returns):
        super().__init__()
        self.members = members
        self.returns = returns


def _synthesize_board_kline_yahoo(members: list[str], days: int) -> list[dict] | None:
    """Overseas fallback: build an equal-weighted board OHLCV index (base 1000) from top constituents via Yahoo Finance."""
    import pandas as pd
    import yfinance as yf

    yf_tickers = []
    for s in members[:14]:
        if s.startswith("sh"):
            yf_tickers.append(f"{s[2:]}.SS")
        elif s.startswith("sz"):
            yf_tickers.append(f"{s[2:]}.SZ")
    if not yf_tickers:
        return None
    period = "5y" if days >= 460 else ("2y" if days > 220 else "1y")
    try:
        raw = yf.download(
            tickers=yf_tickers,
            period=period,
            interval="1d",
            auto_adjust=True,
            group_by="ticker",
            threads=True,
            progress=False,
            timeout=10,
        )
    except Exception:
        return None
    if raw is None or raw.empty:
        return None

    o_ret_cols, h_ret_cols, l_ret_cols, c_ret_cols, vol_cols, amt_cols = [], [], [], [], [], []
    single = len(yf_tickers) == 1
    used = []
    for tk in yf_tickers:
        try:
            sub = raw if single and not isinstance(raw.columns, pd.MultiIndex) else raw[tk]
            sub = sub.dropna(subset=["Close"])
            if len(sub) < 20:
                continue
            prev_c = sub["Close"].shift(1)
            valid = (prev_c > 0) & (sub["Close"] > 0)
            c_ret = (sub["Close"] / prev_c - 1.0).where(valid).clip(-0.22, 0.22)
            o_ret = (sub["Open"] / prev_c - 1.0).where(valid & (sub["Open"] > 0)).clip(-0.22, 0.22)
            h_ret = (sub["High"] / prev_c - 1.0).where(valid & (sub["High"] > 0)).clip(-0.22, 0.22)
            l_ret = (sub["Low"] / prev_c - 1.0).where(valid & (sub["Low"] > 0)).clip(-0.22, 0.22)
            vol = sub["Volume"].fillna(0.0)
            used.append(("sh" if tk.endswith(".SS") else "sz") + tk[:6])
            c_ret_cols.append(c_ret)
            o_ret_cols.append(o_ret)
            h_ret_cols.append(h_ret)
            l_ret_cols.append(l_ret)
            vol_cols.append(vol)
            amt_cols.append(vol * sub["Close"])
        except Exception:
            continue
    if not c_ret_cols:
        return None

    c_df = pd.concat(c_ret_cols, axis=1)
    o_df = pd.concat(o_ret_cols, axis=1)
    h_df = pd.concat(h_ret_cols, axis=1)
    l_df = pd.concat(l_ret_cols, axis=1)
    v_sum = pd.concat(vol_cols, axis=1).sum(axis=1)
    a_sum = pd.concat(amt_cols, axis=1).sum(axis=1)

    c_mean = c_df.mean(axis=1).dropna()
    if len(c_mean) < 10:
        return None
    c_mean = c_mean.iloc[-days:]
    idx_close = 1000.0
    # Do not settle a frozen basket on a day with missing constituent returns.
    complete = c_df.dropna().mean(axis=1)
    bars = _EqualBars(used, {str(dt.date()): float(value) for dt, value in complete.items()})
    for dt, cr in c_mean.items():
        if not math.isfinite(float(cr)):
            continue
        prev_idx = idx_close
        or_v = float(o_df.loc[dt].mean()) if dt in o_df.index and pd.notna(o_df.loc[dt].mean()) else 0.0
        hr_v = float(h_df.loc[dt].mean()) if dt in h_df.index and pd.notna(h_df.loc[dt].mean()) else max(0.0, float(cr))
        lr_v = float(l_df.loc[dt].mean()) if dt in l_df.index and pd.notna(l_df.loc[dt].mean()) else min(0.0, float(cr))
        o = prev_idx * (1.0 + or_v)
        c = prev_idx * (1.0 + float(cr))
        h = max(o, c, prev_idx * (1.0 + hr_v))
        l = min(o, c, prev_idx * (1.0 + lr_v))
        idx_close = c
        bars.append(
            {
                "date": pd.Timestamp(dt).strftime("%Y-%m-%d"),
                "open": round(o, 2),
                "high": round(h, 2),
                "low": round(l, 2),
                "close": round(c, 2),
                "volume": round(float(v_sum.loc[dt]) if dt in v_sum.index else 0.0, 0),
                "amount": round(float(a_sum.loc[dt]) if dt in a_sum.index else 0.0, 0),
            }
        )
    return bars if len(bars) >= 10 else None


def board_daily_history(code: str, days: int = 180, force: bool = False) -> dict:
    """Return Workbench-compatible daily OHLCV history for a TDX board (EastMoney primary, Yahoo equal-weight fallback)."""
    clean_code = code.upper().removeprefix("TDX:").strip()
    if not re.fullmatch(r"88[01]\d{3}", clean_code):
        raise ValueError("板块代码无效")
    days = max(10, min(int(days), 500))
    ck = (clean_code, days)
    if not force:
        cached = _BOARD_HIST_CACHE.get(ck)
        if cached and time.time() - cached[0] < 300:
            return cached[1]

    data, _ = catalog()
    if clean_code not in data["boards"]:
        raise ValueError(f"未找到通达信板块: {clean_code}")
    board = data["boards"][clean_code]
    members = list(board.get("members") or [])
    if board.get("kind") == "地域" and not members:
        regions, _ = _regions()
        members = list(regions.get("groups", {}).get(board["name"].removesuffix("板块"), []))

    bars = None
    data_source = ""
    if not _is_overseas_proxy_mode():
        bk_code = _resolve_em_bk_code(clean_code, board["name"])
        if bk_code:
            bars = _fetch_em_board_kline(bk_code, days)
            if bars:
                basis = {"kind": "index", "code": bk_code}
                data_source = f"东方财富板块指数 ({bk_code})"

    if not bars and members:
        # Sort by latest cached turnover if available so top liquid leaders represent the board
        snap = _read(ROOT / f"{clean_code}.json")
        q_map = snap.get("quotes") or {}
        if q_map:
            members.sort(key=lambda s: float((q_map.get(s) or {}).get("amount") or 0.0), reverse=True)
        bars = _synthesize_board_kline_yahoo(members, days)
        if bars:
            sample = getattr(bars, "members", [])
            basis = {"kind": "equal", "members": sample}
            data_source = (f"成分等权估算（Yahoo海外备源 · 样本 {len(sample)} 只"
                           f" / 名单 {len(members)} 只 · 非正式指数）")

    if not bars:
        raise ValueError(f"暂无法获取板块 {board['name']}({clean_code}) 历史日K线")

    latest = bars[-1]
    prev_c = bars[-2]["close"] if len(bars) >= 2 else latest["close"]
    chg_pct = round((latest["close"] / prev_c - 1.0) * 100.0, 2) if prev_c > 0 else 0.0
    payload = {
        "symbol": clean_code,
        "canonical_key": f"TDX:{clean_code}",
        "name": f"{board['name']}板块",
        "is_etf": False,
        "is_index": True,
        "is_board": True,
        "data_source": data_source,
        "price_basis": "board_index",
        "board_basis": basis,
        "fallback_bar": False,
        "count": len(bars),
        "latest": latest,
        "today_change_pct": chg_pct,
        "prev_close": prev_c,
        "change_amt": round(latest["close"] - prev_c, 2),
        "change_pct": chg_pct,
        "display_index": None,
        "bars": bars,
    }
    _BOARD_HIST_CACHE[ck] = (time.time(), payload)
    return payload
