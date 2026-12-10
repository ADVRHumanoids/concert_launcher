"""Status of a subset of processes, and the per-connection helper-script check."""

import unittest
from unittest import mock

from concert_launcher import process as process_module
from concert_launcher.launcher import Launcher


class FakeConnection:
    """Weak-referenceable stand-in for an AsyncSSH connection."""


class FakeManager:
    def __init__(self):
        self.connection = FakeConnection()

    async def get(self, machine):
        return None if machine in (None, "local") else self.connection

    async def invalidate(self, machine):
        pass


CONFIG = {
    "context": {"session": "robot"},
    "a": {"cmd": "run-a", "machine": "op@host-a"},
    "b": {"cmd": "run-b", "machine": "op@host-b"},
    "c": {"cmd": "run-c", "machine": "op@host-a"},
}


class StatusSubsetTests(unittest.IsolatedAsyncioTestCase):
    async def test_status_accepts_a_list_of_names(self):
        launcher = Launcher(CONFIG, connection_manager=FakeManager())
        with mock.patch("concert_launcher.process.ensure_resources"), \
                mock.patch("concert_launcher.inspection.tmux.list_windows",
                           return_value={}) as list_windows:
            result = await launcher.status(process=["a", "c"])
        self.assertEqual(sorted(result["robot"]), ["a", "c"])
        # both on host-a, same session: one query
        self.assertEqual(list_windows.call_count, 1)


class ResourceCacheTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        process_module._resources_ready.clear()

    async def test_resources_checked_once_per_connection(self):
        manager = FakeManager()
        launcher = Launcher(CONFIG, connection_manager=manager)
        with mock.patch("concert_launcher.process.ensure_resources") as ensure:
            for _ in range(3):
                await launcher.process("a").connect(announce=False)
            self.assertEqual(ensure.call_count, 1)

            # a new connection (e.g. after a reconnect) is checked again
            manager.connection = FakeConnection()
            await launcher.process("a").connect(announce=False)
            self.assertEqual(ensure.call_count, 2)

    async def test_failed_check_is_retried(self):
        launcher = Launcher(CONFIG, connection_manager=FakeManager())
        with mock.patch("concert_launcher.process.ensure_resources",
                        side_effect=[OSError("scp failed"), None]) as ensure:
            with self.assertRaises(OSError):
                await launcher.process("a").connect(announce=False)
            await launcher.process("a").connect(announce=False)
            self.assertEqual(ensure.call_count, 2)


if __name__ == "__main__":
    unittest.main()
