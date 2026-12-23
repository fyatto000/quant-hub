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


def _reclaim_idle_memory():
    """Once between heavy after-close jobs, trim only this process under pressure."""
    import gc
    import sys
    service = getattr(sys.modules.get("backend.kronos_service"), "kronos_service", None)
    if service is not None and not service.release_idle():
        return
    gc.collect()
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        try:
            handle = ctypes.windll.kernel32.GetCurrentProcess
            handle.restype = wintypes.HANDLE
            trim = ctypes.windll.psapi.EmptyWorkingSet
            trim.argtypes = [wintypes.HANDLE]
            if trim(handle()):
                time.sleep(0.5)
        except (AttributeError, OSError):
            pass  # Recheck actual free memory, regardless of OS support.


def release_after_research():
    """Keep a long-running workbench ready for the next session."""
    try:
        free = available_mb()
        if free is not None and free < 1024:
            _reclaim_idle_memory()
    except Exception:
        import logging
        logging.getLogger(__name__).warning("无法回收空闲模型内存", exc_info=True)


class MemoryPressure(RuntimeError):
    """The operation has not started and may be retried within its original slot."""


def release_predictor_if_needed(service, *, connected=True, batch_finished=False):
    """Retain a warm worker only with headroom. Never wait for an in-flight inference."""
    if not service.is_loaded:
        return False
    free = available_mb()
    if free is not None and free < 1536:
        return service.release_idle(0 if batch_finished else 10)
    if batch_finished:
        return False
    idle_seconds = 180 if free is not None and free < 3072 else 600
    return service.release_idle(idle_seconds if connected else 90)


def check_memory(step, *, after_close=False, intraday=False):
    if step in ("precision_research", "replay_research", "minute_research", "short_research", "expert_research", "profit_research", "daily_diagnostics", "adaptive_forward", "weekly_validation", "daily_evolution", "strategy_comparison", "shadow_forward", "screen", "kronos", "meta_predict", "preview"):
        free = available_mb()
        if intraday and free is not None and free < 1024:
            # Release only our idle model. Do not page the API or risk monitor out.
            from .kronos_service import kronos_service
            if kronos_service.is_loaded and kronos_service.release_idle():
                measured = available_mb()
                if measured is not None:
                    free = measured
        if after_close and free is not None and free < 1024:
            _reclaim_idle_memory()
            measured = available_mb()
            if measured is not None:
                free = measured
        if free is not None and free < 1024:
            action = "本轮盘中评估未完成" if intraday else "推迟研究"
            raise MemoryPressure(f"可用物理内存仅 {free} MB，低于 1 GiB，{action}")
