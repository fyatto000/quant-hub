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
from .market_data import _tdx_candidate_hosts, search_ashare_symbols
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
                           bid=_number(f[9]), ask=_number(f[19]))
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


def _snapshot(code, board):
    symbols = board["members"]
    quotes = {}
    with httpx.Client(trust_env=False, timeout=5, headers={"User-Agent": "Mozilla/5.0"}) as client:
        with ThreadPoolExecutor(max_workers=4) as pool:
            line = pool.submit(_intraday, client, code, board["name"])
            batches = [symbols[i:i+70] for i in range(0, len(symbols), 70)]
            for batch in pool.map(lambda group: _batch(client, group), batches):
                quotes.update(batch)
    return dict(ts=time.time(), quotes=quotes, trend=line.result())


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
        rows.append(dict(code=s[2:], key=venue+":"+s[2:], **snap["quotes"].get(s, {})))
    expected = latest_session(datetime.now(CST)).isoformat()
    for row in rows:
        row["current"] = row.get("stamp", "")[:10] == expected
    rows.sort(key=lambda r: (not r["current"], -r.get("pct", -1000), r["code"]))
    return dict(code=code, name=board["name"], kind=board["kind"], rows=rows,
                expected=expected, trend=snap.get("trend"), fetched=_stamp(snap["ts"]),
                member_source=source, note=note, stale=stale, cached=cached)
