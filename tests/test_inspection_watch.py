import asyncio
from contextlib import asynccontextmanager, suppress
import io
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from concert_launcher.inspection import _tail_follow_command
from concert_launcher.launcher import Launcher
from concert_launcher.main import _run_process
from concert_launcher.output import ConsoleReporter
from concert_launcher.remote import watch_process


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


@unittest.skipUnless(shutil.which("tail"), "requires tail")
class LogRotationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.log = Path(directory.name) / "controller's output.stdout"
        self.rotated = self.log.with_suffix(".stdout.1")

    @asynccontextmanager
    async def follow(self, num_lines="+1"):
        lines = asyncio.Queue()
        task = asyncio.create_task(watch_process(
            None, _tail_follow_command(str(self.log), num_lines), lines.put,
        ))
        try:
            yield lines
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def assert_next(self, events, expected):
        self.assertEqual(await asyncio.wait_for(events.get(), timeout=5), expected)

    async def test_open_watch_follows_the_renamed_file(self):
        with self.log.open("a", buffering=1) as writer:
            writer.write("before rotation\n")
            async with self.follow() as lines:
                await self.assert_next(lines, "before rotation\n")
                self.log.rename(self.rotated)
                self.log.write_text("replacement file\n")
                writer.write("existing writer after rename\n")
                await self.assert_next(lines, "existing writer after rename\n")

    async def test_open_watch_continues_after_copytruncate(self):
        self.log.write_text("a long line written before copytruncate\n")
        async with self.follow() as lines:
            await self.assert_next(lines, "a long line written before copytruncate\n")
            shutil.copyfile(self.log, self.rotated)
            # Keep the new contents shorter so tail can observe the truncation.
            self.log.write_text("after\n")
            await self.assert_next(lines, "after\n")

    async def test_reusing_an_old_line_number_skips_earlier_lines_after_rotation(self):
        self.log.write_text("one\ntwo\nthree\n")
        async with self.follow() as lines:
            for line in ("one\n", "two\n", "three\n"):
                await self.assert_next(lines, line)

        self.log.rename(self.rotated)
        self.log.write_text("first\nsecond\nthird\nfourth\n")
        async with self.follow("+4") as lines:
            await self.assert_next(lines, "fourth\n")
            with self.log.open("a") as writer:
                writer.write("fresh after reconnect\n")
            await self.assert_next(lines, "fresh after reconnect\n")

    async def test_watch_reports_history_boundary_before_replaying_lines(self):
        self.log.write_text("first\nsecond\n")
        name = "controller's output"
        launcher = Launcher({
            "context": {"session": "concert", "logs_dir": str(self.log.parent)},
            name: {"cmd": "echo hello"},
        })
        self.addAsyncCleanup(launcher.close)
        events = asyncio.Queue()

        with mock.patch("concert_launcher.process.ensure_resources"), \
                mock.patch("concert_launcher.inspection.tmux.list_windows", return_value={}):
            task = asyncio.create_task(launcher.watch(
                name,
                printer_coro_factory=lambda _: events.put,
                on_history=lambda process, count: events.put_nowait((process, count)),
            ))
            try:
                await self.assert_next(events, (name, 2))
                await self.assert_next(events, "first\n")
                await self.assert_next(events, "second\n")
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task


    async def test_history_callback_can_choose_the_tail_position(self):
        self.log.write_text("first\nsecond\nthird\n")
        name = "controller's output"
        launcher = Launcher({
            "context": {"session": "concert", "logs_dir": str(self.log.parent)},
            name: {"cmd": "echo hello"},
        })
        self.addAsyncCleanup(launcher.close)
        events = asyncio.Queue()

        with mock.patch("concert_launcher.process.ensure_resources"), \
                mock.patch("concert_launcher.inspection.tmux.list_windows", return_value={}):
            task = asyncio.create_task(launcher.watch(
                name,
                printer_coro_factory=lambda _: events.put,
                on_history=lambda process, count: "+{}".format(count),  # last line only
            ))
            try:
                await self.assert_next(events, "third\n")
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task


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
