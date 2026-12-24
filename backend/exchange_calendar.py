"""SSE mainland notices + SZSE daily flags. Only complete, agreeing years can be published."""
import asyncio
import calendar
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, timedelta
import hashlib
import json
import logging
import re
import threading
from urllib.parse import urljoin

from bs4 import BeautifulSoup
import httpx

from . import research_session, system_ops as ops, trading_calendar as tc

INDEX = "https://www.sse.com.cn/disclosure/dealinstruc/closed/list/"
MONTH = "https://www.szse.cn/api/report/exchange/onepersistenthour/monthList?month="
LINK = re.compile(r"https://www\.sse\.com\.cn/disclosure/announcement/general/c/c_\d{8}_\d+\.shtml")
ANNUAL = re.compile(r"关于上海证券交易所(20\d\d)年部分节假日休市安排的通知")
KEY = "p21:calendar:"
_LOCK = threading.Lock()
_LAST = {}
_YEARS = {}
LOG = logging.getLogger(__name__)


def _get(url):
    if url != INDEX and not LINK.fullmatch(url) and not re.fullmatch(re.escape(MONTH)+r"20\d\d-\d\d", url):
        raise ValueError("非交易所公告地址")
    headers = {"User-Agent": "Mozilla/5.0", "Referer": url.split("/api/")[0]}
    last_exc = None
    for trust_env in (False, True):
        try:
            with httpx.Client(timeout=10, trust_env=trust_env, headers=headers) as client:
                response = client.get(url)
                response.raise_for_status()
                if len(response.content) > 2_000_000:
                    raise ValueError("公告体积异常")
                return response.content.decode("utf-8-sig")
        except httpx.HTTPError as exc:
            last_exc = exc
            continue
    raise last_exc


def _index(html):
    years, extra = {}, []
    for a in BeautifulSoup(html,"html.parser").select("a[href]"):
        url = urljoin(INDEX,a["href"])
        if not LINK.fullmatch(url):
            continue
        title = "".join((a.get("title") or a.get_text()).split())
        match = ANNUAL.fullmatch(title)
        if match:
            years.setdefault(int(match[1]),url)
        elif "休市" in title and not any(s in title for s in ("港股通","沪股通","债券","期权")):
            extra.append((title,url))
    if not years:
        raise ValueError("上交所未返回可识别的年度安排")
    return years, extra


def _dates(year, start, end):
    left = date(year,start//100,start%100)
    right = date(year,end//100,end%100)
    if not 0 <= (right-left).days <= 15:
        raise ValueError("休市日期区间异常")
    return [left+timedelta(days=i) for i in range((right-left).days+1)]


def _parse(html, year, annual=True):
    soup = BeautifulSoup(html,"html.parser")
    title = "".join(soup.title.get_text().split()) if soup.title else ""
    if annual and not title.startswith(f"关于上海证券交易所{year}年部分节假日休市安排的通知"):
        raise ValueError("年度公告标题不符")
    if not annual and (str(year) not in title or "休市" not in title):
        raise ValueError("临时公告年份不符")
    result = []
    for tag in soup.select("p"):
        line = re.sub(r"[\s（(]星期[一二三四五六日天][）)]|\s+","",tag.get_text())
        if annual and not re.match(r"^[（(][一二三四五六七八九]+[）)]",line):
            continue
        m = re.search(r"(?:(20\d\d)年)?(\d{1,2})月(\d{1,2})日(?:[至到](?:(\d{1,2})月)?(\d{1,2})日)?(?:全天)?休市",line)
        if not m or (m[1] and int(m[1]) != year):
            continue
        start = int(m[2])*100+int(m[3])
        end = int(m[4] or m[2])*100+int(m[5] or m[3])
        _dates(year,start,end)
        label = re.sub(r"^[（(].+?[）)]","",line.split("：")[0])[:16] if annual else "临时休市"
        result.append([start,end,label])
    if annual and (not 5 <= len(result) <= 9 or
                   not all(k in str(result) for k in ("元旦","春节","清明","劳动","端午","中秋","国庆"))):
        raise ValueError("年度休市安排不完整")
    if not result:
        raise ValueError("无法核实临时休市范围")
    return result


def _month(ym):
    rows = json.loads(_get(MONTH+ym))["data"]
    y,m = map(int,ym.split("-"))
    expected = {date(y,m,i) for i in range(1,calendar.monthrange(y,m)[1]+1)}
    opened = set()
    for row in rows:
        day = date.fromisoformat(row["jyrq"])
        if day not in expected or row["jybz"] not in ("0","1"):
            raise ValueError("深交所日历重复或标记异常")
        expected.remove(day)
        if row["jybz"]=="1":
            opened.add(day)
    if expected or not opened:
        raise ValueError(f"深交所 {ym} 日历尚不完整")
    return opened


def _open_days(year, spans):
    closed = {d for a,b,_ in spans for d in _dates(year,a,b)}
    first = date(year,1,1)
    days = (first+timedelta(days=i) for i in range(365+calendar.isleap(year)))
    return {d for d in days if d.weekday()<5 and d not in closed}


def _digest(doc):
    raw = json.dumps(doc,sort_keys=True,ensure_ascii=False).encode()
    return hashlib.sha256(raw).hexdigest()


def collect(year, link, extra):
    spans = _parse(_get(link),year)
    sources = [link]
    for title,url in extra:
        if "临时" in title and (str(year) in title or (not re.search(r"20\d\d",title)
                                                        and f"c_{year}" in url)):
            spans += _parse(_get(url),year,False)
            sources.append(url)
    expected = _open_days(year,spans)
    if not 215 <= len(expected) <= 255:
        raise ValueError("年度开市天数异常")
    with ThreadPoolExecutor(max_workers=3) as pool:
        actual = set().union(*pool.map(_month,[f"{year}-{m:02d}" for m in range(1,13)]))
    diff = expected ^ actual
    if diff:
        raise ValueError(f"{year} 年两所日历不一致，首个差异 {min(diff)}，共 {len(diff)} 日")
    doc = dict(year=year, spans=spans, notices=sources, sessions=len(expected),
               daily_hash=_digest(sorted(map(str,actual))))
    return dict(doc, digest=_digest(doc))


def _valid(doc):
    fields = {k:v for k,v in doc.items() if k!="digest"}
    days = _open_days(doc["year"],doc["spans"])
    return (_digest(fields)==doc["digest"] and 215<=len(days)<=255 and len(days)==doc["sessions"]
            and doc["daily_hash"]==_digest(sorted(map(str,days))) and doc["notices"]
            and all(LINK.fullmatch(url) for url in doc["notices"]))


def _activate(years):
    global _YEARS
    tc.CLOSURES.update({y:[(a,b) for a,b,_ in d["spans"]] for y,d in years.items()})
    _YEARS = {**_YEARS,**years}


def restore():
    global _LAST
    with closing(ops._connect()) as c:
        rows = c.execute("SELECT value FROM app_meta WHERE key GLOB ? ORDER BY key DESC",(KEY+"version:*",))
        years = {}
        for row in rows:
            try:
                doc = json.loads(row[0])
                if doc["year"] not in years and _valid(doc):
                    years[doc["year"]] = doc
            except (TypeError,ValueError,KeyError,IndexError,AttributeError):
                LOG.warning("日历快照异常，回退至上一版")
        _activate(years)
    _LAST = ops._read_meta_json(KEY+"status",{})
    if datetime.now(tc.CST).year not in years:
        _LAST = {}


def status():
    now = datetime.now(tc.CST)
    years = [now.year,now.year+1]
    return dict(**_LAST, busy=_LOCK.locked(), today=str(now.date()), ready=now.year in tc.CLOSURES,
                future_ready=now.year+1 in tc.CLOSURES, source=INDEX, szse=MONTH+now.strftime("%Y-%m"),
                years=[_YEARS.get(y,dict(year=y,spans=[[a,b,"内置休市安排"] for a,b in tc.CLOSURES[y]]))
                       for y in years if y in tc.CLOSURES])


def refresh(force=False):
    global _LAST
    if not _LOCK.acquire(False):
        return
    try:
        now = datetime.now(tc.CST)
        if not research_session.present():
            return
        if force and _LAST.get("checked") and (now-datetime.fromisoformat(_LAST["checked"])).total_seconds()<60:
            return
        if not force and _LAST.get("retry","") > now.isoformat():
            return
        docs = {}
        try:
            years, extra = _index(_get(INDEX))
            if now.year not in years:
                raise ValueError("未找到当年公告，沿用已核实版本")
            for year in (now.year,now.year+1):
                if year in years:
                    if not research_session.present():
                        return
                    docs[year] = collect(year,years[year],extra)
            if not research_session.present():
                return
            message = "沪深两所逐日一致" + ("，次年公告待发布" if now.year+1 not in docs else "")
            success = True
        except Exception as exc:
            if isinstance(exc, ValueError):
                message = str(exc)[:125]
            elif isinstance(exc, httpx.ConnectError):
                message = "交易所直连受代理/网络阻断（ConnectError），已沿用内置已核实日历"
            else:
                message = f"交易所访问异常（{type(exc).__name__}）"
            success = False
        stamp = now.isoformat(timespec="microseconds")
        delay = 60 if not success else 360 if now.month>=11 or now.year not in tc.CLOSURES else 720
        retry = min(now+timedelta(minutes=delay),(now+timedelta(days=1)).replace(hour=0,minute=0,second=0))
        state = dict(checked=stamp,ok=success,message=message,retry=retry.isoformat(timespec="seconds"),
                     verified=stamp if now.year in docs else _LAST.get("verified"))
        changes = {KEY+"status":state}
        for y,doc in docs.items():
            if _YEARS.get(y)!=doc:
                changes[KEY+"version:"+stamp+":"+str(y)] = doc
        if not research_session.present() or datetime.now(tc.CST).date()!=now.date():
            return
        ops._write_documents(changes)
        _activate(docs)
        _LAST = state
    finally:
        _LOCK.release()


async def loop():
    while True:
        await asyncio.sleep(12)
        if research_session.present():
            try:
                await asyncio.to_thread(refresh)
            except Exception:
                LOG.exception("日历更新暂不可用，原版本未变")
                await asyncio.sleep(300)
