"""Desktop ownership, task draining and grace periods, without a live account."""
import asyncio
import threading
import unittest
from unittest.mock import patch

from backend import desktop_server as desktop


class DesktopTests(unittest.TestCase):
    def test_startup_timeout(self):
        policy = desktop.IdleExit(100)
        self.assertFalse(policy.due(219, connected=False, busy=False))
        self.assertTrue(policy.due(220, connected=False, busy=False))

    def test_reopen_and_wait_for_work(self):
        policy = desktop.IdleExit(0)
        for now in (2, 600, 607):
            self.assertFalse(policy.due(now, connected=True, busy=False))
        self.assertFalse(policy.due(616, connected=False, busy=False))
        self.assertFalse(policy.due(620, connected=False, busy=True))
        self.assertTrue(policy.due(630, connected=False, busy=False))

    def test_cancelled_caller_does_not_hide_a_running_job(self):
        async def run():
            jobs = desktop.DesktopWorkers()
            asyncio.get_running_loop().set_default_executor(jobs)
            started = asyncio.Event()
            finish = threading.Event()
            loop = asyncio.get_running_loop()

            def worker():
                loop.call_soon_threadsafe(started.set)
                finish.wait(5)

            try:
                task = asyncio.create_task(asyncio.to_thread(worker))
                await asyncio.wait_for(started.wait(), 2)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertTrue(jobs.pending)
            finally:
                finish.set()
                jobs.shutdown(wait=True)
            self.assertFalse(jobs.pending)
        asyncio.run(run())

    def test_browser_lease_and_desktop_each_keep_service_alive(self):
        async def scenario(server):
            check = server.config.callback_notify
            with patch.object(desktop, "desktop_open", return_value=True) as window, \
                    patch.object(desktop.research_session, "present", return_value=False) as browser, \
                    patch.object(desktop.time, "monotonic") as clock:
                clock.return_value = 100
                await check()
                self.assertFalse(server.should_exit)
                window.return_value = False
                browser.return_value = True
                clock.return_value = 150
                await check()
                self.assertFalse(server.should_exit)
                browser.return_value = False
                clock.return_value = 156
                await check()
                self.assertFalse(server.should_exit)
                clock.return_value = 161
                server.server_state.tasks.add("stream")
                await check()
                self.assertFalse(server.should_exit)
                server.server_state.tasks.clear()
                await check()
                self.assertTrue(server.should_exit)

        with patch.object(desktop.uvicorn.Server, "serve", scenario):
            asyncio.run(desktop.serve())
