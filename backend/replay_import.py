"""Explicit offline preparation for a second machine. No scheduled network access."""
from contextlib import closing
import csv
from datetime import datetime
import hashlib
import io
from pathlib import Path
import re
import tempfile

import httpx
import pyarrow.parquet as pq

from . import minute_archive, replay_history as history, system_ops
from .minute_feed import asset, ticker

ETF = {"159915","159845","510050","510210","510300","510500","588000"}
REVISIONS = {"stock":("a-share","ba589a11534825044fe5a6b84838f50ba8d8d188"),
             "etf":("etf","4b7e48c1e8265cc7d25baee55879dd5bbb24f74d")}


def url_for(key):
    if not re.fullmatch(r"(XSHG|XSHE):[0-9]{6}",key):
        return None
    code = ticker(key)
    kind = asset(key)
    if kind=="etf" and code[2:] not in ETF:
        return None
    name,rev = REVISIONS[kind]
    return (f"https://huggingface.co/datasets/neigezhu/china-{name}-1min-ohlcv/resolve/{rev}/"
            f"data/{kind}_1m/{code[:2].upper()}/{code[2:]}.parquet")


def fetch(client,key,path):
    url = url_for(key)
    with client.stream("GET",url) as response:
        response.raise_for_status()
        expected = response.history[0].headers["x-linked-etag"].strip('"')
        content = io.BytesIO()
        for chunk in response.iter_bytes(262144):
            if content.tell()+len(chunk)>36*1024**2:
                raise ValueError("单文件超限")
            content.write(chunk)
    if hashlib.sha256(content.getbuffer()).hexdigest()!=expected:
        raise ValueError("上游文件校验失败")
    content.seek(0)
    table = pq.read_table(content,filters=[("timestamp",">=",datetime(2025,12,1))],use_threads=False)
    table = table.replace_schema_metadata({b"url":url.encode(),b"source_etag":expected.encode()})
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        tmpfile=Path(tmp)/"bars.parquet"
        pq.write_table(table,tmpfile,compression="zstd")
        tmpfile.rename(path)


def prepare():
    with closing(system_ops._connect()) as c:
        parent=minute_archive.latest(c)
    if not parent:
        raise ValueError("需要先完成 P25 的首次冻结")
    keys=parent["protocol"]["core"]
    history.DATA.mkdir(parents=True,exist_ok=True)
    known=history.manifest(keys)
    rows=[]
    with httpx.Client(timeout=45,follow_redirects=True) as client:
        for key in keys:
            url=url_for(key)
            if not url:
                continue
            path=history.DATA/(key[-6:]+".parquet")
            if not path.exists():
                fetch(client,key,path)
            if (pq.ParquetFile(path).schema_arrow.metadata or {}).get(b"url")!=url.encode():
                raise ValueError(key+" 来源版本不一致")
            digest=known.get(key) or hashlib.sha256(path.read_bytes()).hexdigest()
            rows.append(history.load(key,digest)["audit"])
    if not rows:
        raise ValueError("未找到兼容标的")
    if len(known)!=len(rows):
        with tempfile.TemporaryDirectory(dir=history.ROOT) as tmp:
            manifest=Path(tmp)/"coverage.csv"
            with manifest.open("w",encoding="utf-8-sig",newline="") as f:
                out=csv.DictWriter(f,fieldnames=list(rows[0]))
                out.writeheader()
                out.writerows(rows)
            manifest.replace(history.ROOT/"coverage.csv")
    print(f"已校验 {len(rows)} / {len(keys)} 只，数据保存在 {history.DATA}")


if __name__=="__main__":
    prepare()
