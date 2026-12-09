import asyncio
import io
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

from concert_launcher.launcher import Launcher
from concert_launcher.main import _run_process
from concert_launcher.output import ConsoleReporter


class InspectionWatchTests(unittest.TestCase):
    def test_tail_follow_command_uses_fast_gnu_tail_with_fallback(self):
        source = (
            Path(__file__).parents[1]
            / "src"
            / "concert_launcher"
            / "inspection.py"
        ).read_text()

        self.assertIn("tail --help", source)
        self.assertIn("tail -f -s 0.1 -n {lines} {path}", source)
        self.assertIn("tail -f -n {lines} {path}", source)


class RunWatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_watches_startup_output_and_keeps_same_stream_until_exit(self):
        output = io.StringIO()
        launcher = Launcher({
            "context": {"session": "robot", "logs_dir": "/var/log/concert"},
            "controller": {"cmd": "start-controller", "ready_check": "check-controller"},
        }, reporter=ConsoleReporter(stream=output, color=False))
        spawned = asyncio.Event()
        printed = asyncio.Event()
        stopped_watching = asyncio.Event()

        async def run_cmd(_connection, cmd, **_):
            if "wc -l" in cmd:
                self.assertFalse(spawned.is_set())
                self.assertIn("/var/log/concert/controller.stdout", cmd)
                return 0, "2", ""
            if cmd == "check-controller":
                await asyncio.wait_for(printed.wait(), 1)
            return 0, "", ""

        async def spawn_window(*_):
            spawned.set()

        async def watch(process, printer_coro_factory, num_lines):
            try:
                self.assertEqual(num_lines, "+3")
                await spawned.wait()
                await printer_coro_factory(process)("startup output\n")
                printed.set()
                await asyncio.Future()
            finally:
                stopped_watching.set()

        args = SimpleNamespace(process="controller", watch=True, ssh_retries=0)
        with mock.patch("concert_launcher.process.ensure_resources"), \
                mock.patch("concert_launcher.start.remote.run_cmd", side_effect=run_cmd), \
                mock.patch("concert_launcher.start.tmux.list_windows", return_value={}), \
                mock.patch("concert_launcher.start.tmux.window_alive", side_effect=[False, True]), \
                mock.patch("concert_launcher.start.tmux.spawn_window", side_effect=spawn_window), \
                mock.patch.object(launcher, "watch", side_effect=watch) as follow, \
                mock.patch.object(launcher, "wait_process", return_value=7) as wait:
            self.assertEqual(await _run_process(launcher, args, {}, []), 7)

        follow.assert_awaited_once()
        wait.assert_awaited_once_with("controller", watch_output=False)
        self.assertTrue(stopped_watching.is_set())
        self.assertLess(output.getvalue().index("startup output"), output.getvalue().index("] ready"))
