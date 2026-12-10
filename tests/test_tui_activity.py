import asyncio
import unittest
from unittest import mock

from concert_launcher.errors import LauncherError
from concert_launcher.launcher import Launcher

# tests patch asyncio.sleep (to skip the retry delays): their own waits use this
_real_sleep = asyncio.sleep

try:
    from concert_launcher import tui
except ImportError as exc:
    if exc.name not in ("curses", "_curses"):
        raise
    tui = None


@unittest.skipIf(tui is None, "requires curses")
class DashboardActivityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.launcher = Launcher({
            "context": {"session": "concert"},
            "controller": {"cmd": "echo hello", "machine": "user@robot"},
            "camera": {"cmd": "echo frame"},
        })
        self.dashboard = tui._Dashboard(self.launcher)
        self.dashboard.status["controller"] = {"state": "RUNNING"}

    async def test_watch_tracks_fresh_output_and_disconnects(self):
        async def watch(name, printer_coro_factory, on_history):
            self.assertEqual(on_history(name, 1), "+1")
            receive = printer_coro_factory(name)
            await receive("replayed output\n")
            await receive("starting process controller (echo hello)\n")
            self.assertEqual(self.dashboard.output_activity(name, "RUNNING", 0), "waiting")

            await receive("live output\n")
            observed = self.dashboard.last_output[name]
            self.assertEqual(self.dashboard.output_activity(name, "RUNNING", observed), "just now")
            self.assertEqual(self.dashboard.output_activity(name, "RUNNING", observed + 42), "42s ago")
            raise LauncherError("stream closed")

        with mock.patch.object(self.launcher, "watch", side_effect=watch):
            task = asyncio.create_task(self.dashboard.follow_output("controller"))
            try:
                await asyncio.sleep(0)
                self.assertEqual(
                    self.dashboard.output_activity("controller", "RUNNING", 0),
                    "disconnected",
                )
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

    async def test_first_watch_replays_only_the_kept_history(self):
        positions = []

        async def watch(name, printer_coro_factory, on_history):
            # a long log first, then a reconnect after two lines were received
            positions.append(on_history(name, 10000))
            receive = printer_coro_factory(name)
            await receive("line\n")
            await receive("line\n")
            if len(positions) == 2:
                await asyncio.Event().wait()
            raise LauncherError("stream closed")

        with mock.patch.object(self.launcher, "watch", side_effect=watch), \
                mock.patch.object(tui.asyncio, "sleep", mock.AsyncMock()):
            task = asyncio.create_task(self.dashboard.follow_output("controller"))
            try:
                while len(positions) < 2:
                    await _real_sleep(0.01)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        first = 10000 - tui._LOG_HISTORY + 1
        self.assertEqual(positions, ["+{}".format(first), "+{}".format(first + 2)])

    async def test_unexpected_watch_error_is_reported_and_retried(self):
        calls = []

        async def watch(name, printer_coro_factory, on_history):
            calls.append(name)
            if len(calls) == 2:
                await asyncio.Event().wait()
            raise KeyError("boom")

        with mock.patch.object(self.launcher, "watch", side_effect=watch), \
                mock.patch.object(tui.asyncio, "sleep", mock.AsyncMock()):
            task = asyncio.create_task(self.dashboard.follow_output("controller"))
            try:
                while len(calls) < 2:
                    await _real_sleep(0.01)
                self.assertFalse(task.done())
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        lines = [line for _, _, line in self.dashboard.logs["controller"]]
        self.assertEqual(lines, ["Watch: KeyError: 'boom' (retrying)"])

    async def test_unexpected_status_error_is_shown(self):
        polls = []

        async def status(**_):
            polls.append(None)
            if len(polls) == 2:
                await asyncio.Event().wait()
            raise KeyError("boom")

        with mock.patch.object(self.launcher, "status", side_effect=status), \
                mock.patch.object(tui.asyncio, "sleep", mock.AsyncMock()):
            task = asyncio.create_task(self.dashboard.poll_status())
            try:
                while len(polls) < 2:
                    await _real_sleep(0.01)
                self.assertFalse(task.done())
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.assertEqual(self.dashboard.status_error, "Status refresh failed: KeyError: 'boom'")

    def test_mute_shows_in_status_and_keeps_individual_output(self):
        self.dashboard.append_output("controller", "control message", live=True)
        self.dashboard.append_output("camera", "camera message", live=True)
        self.dashboard.handle_key(ord("m"), 10)

        rows = {}

        def write(row, text, style=0):
            rows[row] = text

        self.dashboard.draw_status(write, columns=80, page=10)
        self.assertEqual(rows[1].split(), ["PROCESS", "STATUS", "MACHINE", "LAST", "OUTPUT"])
        self.assertEqual(rows[2].split()[:3], ["controller", "RUNNING", "user@robot"])
        self.assertTrue(rows[2].endswith(" · muted"))

        rows.clear()
        self.dashboard.handle_key(ord("2"), 10)
        self.dashboard.draw_output(write, page=10)
        self.assertEqual(rows, {1: "FOLLOWING", 2: "[camera] camera message"})

        rows.clear()
        self.dashboard.handle_key(ord("1"), 10)
        self.dashboard.handle_key(ord("w"), 10)
        self.dashboard.draw_output(write, page=10)
        self.assertEqual(rows, {1: "FOLLOWING", 2: "control message"})
