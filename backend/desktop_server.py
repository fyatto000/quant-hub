"""Desktop-owned server only. The normal web launcher never installs this idle policy."""
import asyncio
import ctypes
import logging
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import uvicorn

from . import research_session

LOG = logging.getLogger("uvicorn.error")


def desktop_open():
    """The WinForms mutex lives through minimization and lock, even if JS is throttled."""
    if sys.platform != "win32":
        return False
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    lookup = kernel.OpenMutexW
    lookup.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR)
    lookup.restype = wintypes.HANDLE
    handle = lookup(0x00100000, False, r"Local\QuantHub.Workbench.8788")  # SYNCHRONIZE
    if not handle:
        return ctypes.get_last_error() != 2  # Only ERROR_FILE_NOT_FOUND means closed.
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    close(handle)
    return True


class DesktopWorkers(ThreadPoolExecutor):
    """Include queued and running asyncio.to_thread jobs, even after caller cancellation."""
    def __init__(self):
        super().__init__(thread_name_prefix="desktop")
        self.pending = set()

    def submit(self, *args, **kwargs):
        future = super().submit(*args, **kwargs)
        self.pending.add(future)
        future.add_done_callback(self.pending.discard)
        return future


class IdleExit:
    def __init__(self, now):
        self.deadline = now + 120  # Startup or failed WebView initialization.

    def due(self, now, *, connected, busy):
        if connected:
            self.deadline = now + 10  # Allow refreshes and rapid reopening.
        return not connected and not busy and now >= self.deadline


async def serve():
    from . import board_service

    workers = DesktopWorkers()
    asyncio.get_running_loop().set_default_executor(workers)
    idle = IdleExit(time.monotonic())

    async def check_idle():
        # The server awaits this callback on its own loop. Returning normally
        # through Uvicorn drains HTTP requests and runs the app's lifespan cleanup.
        connected = research_session.present() or desktop_open()
        busy = bool(server.server_state.tasks or workers.pending or board_service._refreshing.locked())
        if idle.due(time.monotonic(), connected=connected, busy=busy):
            LOG.info("Last workbench closed and jobs drained; stopping desktop server.")
            server.should_exit = True

    config = uvicorn.Config("backend.app:app", host="127.0.0.1", port=8788,
                            callback_notify=check_idle, timeout_notify=1)
    server = uvicorn.Server(config)
    await server.serve()


if __name__ == "__main__":
    asyncio.run(serve())
