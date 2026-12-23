"""Opt-in download of public, pinned minute parquet. Never modifies P25 inputs."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import io
import json
import sqlite3

import httpx

from .config import DATA_DIR, DB_PATH
from .pilot_book import asset

ROOT = DATA_DIR/"p29"
BARS = ROOT/"bars"
START = datetime(2024,4,1)
REVISIONS = {
    "etf": ("etf","4b7e48c1e8265cc7d25baee55879dd5bbb24f74d"),
    "stock": ("a-share","ba589a11534825044fe5a6b84838f50ba8d8d188"),
}


def protocol():
    with sqlite3.connect(DB_PATH.as_uri()+"?mode=ro",uri=True) as c:
        row = c.execute("SELECT value FROM app_meta WHERE key GLOB 'p25:minute:*' ORDER BY key DESC LIMIT 1").fetchone()
        return json.loads(row[0])["protocol"]


def read(client,url,start=None):
    span = "bytes=-65536" if start is None else f"bytes={start}-"
    r = client.get(url,headers={"Range":span})
    r.raise_for_status()
    if r.status_code==200 and r.content[:4]==b"PAR1":
        return r.content,len(r.content)
    total = int(r.headers["content-range"].split("/")[-1])
    if not 0<total<50*1024**2 or r.status_code!=206 or len(r.content)!=(65536 if start is None else total-start):
        raise ValueError("Incomplete parquet range")
    return r.content,total


def download(url):
    import pyarrow.parquet as pq
    with httpx.Client(follow_redirects=True,timeout=35) as client:
        tail,size = read(client,url)
        meta = pq.read_metadata(io.BytesIO(tail))
        ids = [i for i in range(meta.num_row_groups) if meta.row_group(i).column(2).statistics.max>=START]
        col = meta.row_group(ids[0]).column(0)
        offset = col.dictionary_page_offset or col.data_page_offset
        body,total = read(client,url,offset) if len(tail)<size else (tail,size)
        if total!=size or body[-4096:]!=tail[-4096:]:
            raise ValueError("Version mismatch")
        buf = io.BytesIO()
        buf.write(b"PAR1")
        buf.seek(size-len(body))
        buf.write(body)
        return pq.ParquetFile(buf).read_row_groups(ids,use_threads=False)


def fetch(key):
    import pyarrow.parquet as pq
    import pyarrow.compute as pc
    kind = asset(key)
    name,version = REVISIONS[kind]
    code,venue = key[-6:],"SH" if key.startswith("XSHG") else "SZ"
    dest = BARS/(code+".parquet")
    if dest.exists():
        return
    raw = DATA_DIR/"p25-replay"/"raw"/(venue.lower()+code+".parquet")
    url = (f"https://huggingface.co/datasets/neigezhu/china-{name}-1min-ohlcv/resolve/"
           f"{version}/data/{kind}_1m/{venue}/{code}.parquet")
    try:
        t = pq.read_table(raw,filters=[("timestamp",">=",START)],use_threads=False) if raw.exists() else download(url)
        t = t.filter(pc.greater_equal(t["timestamp"],START))
        if pc.unique(t["symbol"]).to_pylist()!=[code] or pc.unique(t["exchange"]).to_pylist()!=[venue]:
            raise ValueError("Wrong security")
        t = t.replace_schema_metadata({b"url":url.encode()})
        pq.write_table(t,dest.with_suffix(".tmp"),compression="zstd")
        dest.with_suffix(".tmp").replace(dest)
        print(code,len(t))
    except (httpx.HTTPError,OSError,KeyError,ValueError,IndexError) as exc:
        print(code,type(exc).__name__,getattr(getattr(exc,"response",None),"status_code",""))


if __name__=="__main__":
    BARS.mkdir(parents=True,exist_ok=True)
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(fetch,protocol()["core"]))
