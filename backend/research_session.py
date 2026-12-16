"""Short-lived, per-tab leases for in-app research. No system task or background daemon."""
import os
import threading
import time

_tabs = {}
_lock = threading.Lock()


def present(tab=None, *, close=False):
    with _lock:
        now = time.monotonic()
        for key in list(_tabs):
            if _tabs[key] <= now:
                del _tabs[key]
        if tab:
            if close:
                _tabs.pop(tab, None)
            elif tab in _tabs or len(_tabs) < 256:
                _tabs[tab] = now + 100
        return bool(_tabs)


def available_mb():
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        class MemoryStatus(ctypes.Structure):
            _fields_ = [("length", wintypes.DWORD), ("load", wintypes.DWORD),
                        ("total", ctypes.c_uint64), ("available", ctypes.c_uint64),
                        ("remaining", ctypes.c_uint64 * 5)]
        status = MemoryStatus()
        status.length = ctypes.sizeof(status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return status.available // (1024 * 1024)
    return None


def check_memory(step):
    if step in ("daily_evolution", "strategy_comparison", "shadow_forward", "screen", "kronos", "meta_predict", "preview"):
        free = available_mb()
        if free is not None and free < 1024:
            raise RuntimeError(f"可用物理内存仅 {free} MB，低于 1 GiB，推迟研究")
