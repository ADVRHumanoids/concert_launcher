import asyncio
import unittest
from types import SimpleNamespace

from concert_launcher import inspection, tmux


class _Config:
    def __init__(self, machine, delay):
        self.machine = machine
        self.session = "s"
        self.ssh = None
        self.logs_dir = "/tmp"
        self.delay = delay

    async def connect(self, announce=False):
        await asyncio.sleep(self.delay)


class _Manager:
    async def invalidate(self, machine):
        pass


class StatusTimeoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_slow_machine_does_not_delay_the_others(self):
        configs = {"a": _Config("u@fast", 0), "b": _Config("u@dead", 10)}
        launcher = SimpleNamespace(
            cfg={"a": {}, "b": {}},
            process=lambda name, level=0: configs[name],
            connection_manager=_Manager(),
            reporter=None,
        )

        async def list_windows(connection, session, logs_dir="/tmp"):
            return {"a": {"dead": False, "pid": 1, "exitstatus": 0, "managed": True, "legacy_managed": False, "ambiguous": False}}

        original = tmux.list_windows
        tmux.list_windows = list_windows
        try:
            loop = asyncio.get_running_loop()
            start = loop.time()
            result = await inspection.status(
                launcher, raise_on_unavailable=False, group_timeout=0.2
            )
            elapsed = loop.time() - start
        finally:
            tmux.list_windows = original

        self.assertLess(elapsed, 1.0)
        self.assertEqual(result["s"]["b"]["state"], "UNAVAILABLE")
        self.assertEqual(result["s"]["a"]["state"], "RUNNING")


if __name__ == "__main__":
    unittest.main()
