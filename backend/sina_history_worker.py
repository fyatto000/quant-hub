"""Run AkShare's V8-backed adjusted daily decoder outside the desktop server."""
from pathlib import Path
import subprocess
import sys
import threading
import time

_lock = threading.Lock()
_retry_after = 0.


def fetch(*, symbol, start_date, end_date, adjust):
    from io import BytesIO
    import pandas as pd

    global _retry_after
    if adjust != "qfq":
        raise ValueError("仅支持前复权")
    # One short-lived worker, even when several symbols need the fallback together.
    with _lock:
        if time.monotonic() < _retry_after:
            raise ValueError("新浪日线解码器冷却中")
        try:
            result = subprocess.run(
                [sys.executable,"-X","utf8","-m","backend.sina_history_worker",symbol,start_date,end_date],
                cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=25,
                creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        except subprocess.TimeoutExpired as exc:
            _retry_after = time.monotonic()+60
            raise ValueError("新浪日线解码超时") from exc
        if result.returncode:
            if result.returncode != 2:
                _retry_after = time.monotonic()+300
            raise ValueError("新浪日线解码未完成，尝试其他行情源")
        return pd.read_csv(BytesIO(result.stdout), float_precision="round_trip")


def main(symbol, start, end):
    from contextlib import redirect_stdout
    with redirect_stdout(sys.stderr):
        import akshare as ak
        loader = getattr(ak, "stock_zh_a_hist_sina", None) or ak.stock_zh_a_daily
        frame = loader(symbol=symbol,start_date=start,end_date=end,adjust="qfq")
    sys.stdout.buffer.write(frame.to_csv(index=False).encode("utf8"))


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except Exception:
        sys.exit(2)
