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
    if exc.name is None or exc.name.split(".")[0] not in ("textual", "rich"):
        raise
    tui = None


@unittest.skipIf(tui is None, "requires textual")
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
            activity = self.dashboard.output_activity
            self.assertEqual(activity(name, "RUNNING", observed), "● live")
            self.assertEqual(activity(name, "RUNNING", observed + tui._LIVE_SECONDS), "● live")
            # once quiet: the time of the last line, which does not tick
            self.dashboard.last_output_at[name] = tui.datetime.now().replace(
                hour=14, minute=32, second=5,
            )
            quiet = observed + tui._LIVE_SECONDS + 1
            self.assertEqual(activity(name, "RUNNING", quiet), "14:32:05")
            self.assertEqual(activity(name, "RUNNING", quiet + 600), "14:32:05")
            self.dashboard.last_output_at[name] = tui.datetime(2026, 12, 9, 14, 32, 5)
            self.assertEqual(activity(name, "RUNNING", quiet), "Dec 09 14:32")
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

    def app(self):
        # no SSH: the background loops find nothing and wait
        async def idle(*_, **__):
            await asyncio.Event().wait()

        patches = [
            mock.patch.object(self.launcher, "status", side_effect=idle),
            mock.patch.object(self.launcher, "watch", side_effect=idle),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.addAsyncCleanup(self.dashboard.close)
        return tui._DashboardApp(self.dashboard)

    async def test_mute_shows_in_status_and_keeps_individual_output(self):
        app = self.app()
        async with app.run_test(size=(100, 30)) as pilot:
            self.dashboard.append_output("controller", "control message", live=True)
            self.dashboard.append_output("camera", "camera message", live=True)
            await pilot.press("m")
            table = app.query_one(tui._StatusTable)
            row = table.get_row("controller")
            self.assertEqual(str(row[1]), "RUNNING")
            self.assertEqual(row[2], "user@robot")
            self.assertEqual(str(row[3]), "● live · muted")

            await pilot.press("2")
            combined = app.query_one("#combined", tui._OutputLog)
            self.assertEqual(list(combined.lines), ["[camera] camera message"])
            prefix = combined.highlighter(tui.Text("[camera] camera message"))
            self.assertEqual(
                [(span.start, span.end, span.style) for span in prefix.spans],
                [(0, 8, self.dashboard.styles["camera"])],
            )
            self.assertNotEqual(self.dashboard.styles["camera"], self.dashboard.styles["controller"])
            self.dashboard.append_output("controller", "hidden", live=True)
            self.dashboard.append_output("camera", "shown", live=True)
            self.assertEqual(combined.lines[-1], "[camera] shown")

            await pilot.press("1", "w")
            watch = app.screen.query_one(tui._OutputLog)
            self.assertEqual(list(watch.lines), ["control message", "hidden"])

    async def test_clear_hides_earlier_output_in_that_view_only(self):
        app = self.app()
        async with app.run_test(size=(100, 30)) as pilot:
            self.dashboard.append_output("controller", "old", live=True)
            await pilot.press("2", "c")
            combined = app.query_one("#combined", tui._OutputLog)
            self.assertEqual(list(combined.lines), [])
            self.dashboard.append_output("camera", "new", live=True)
            self.assertEqual(list(combined.lines), ["[camera] new"])

            # a mute rebuilds the view: cleared lines stay cleared
            await pilot.press("1", "down", "m", "m", "2")
            self.assertEqual(list(combined.lines), ["[camera] new"])

            # the individual watch keeps its own history
            await pilot.press("1", "up", "w")
            watch = app.screen.query_one(tui._OutputLog)
            self.assertEqual(list(watch.lines), ["old"])
            await pilot.press("c", "escape", "w")
            self.assertEqual(list(app.screen.query_one(tui._OutputLog).lines), [])

    async def test_output_follows_until_scrolled_away(self):
        app = self.app()

        def burst(count=60):
            for index in range(count):
                self.dashboard.append_output("controller", "line {}".format(index), live=True)

        async with app.run_test(size=(80, 20)) as pilot:
            # a watch filled with history before its first layout still follows
            burst()
            await pilot.press("w")
            watch = app.screen.query_one(tui._OutputLog)
            burst()
            await pilot.pause()
            self.assertEqual(watch.scroll_y, watch.max_scroll_y)

            await pilot.press("up")
            paused_at = watch.scroll_y
            burst()
            await pilot.pause()
            self.assertEqual(watch.scroll_y, paused_at)
            self.assertLess(watch.scroll_y, watch.max_scroll_y)

            await pilot.press("end")
            burst()
            await pilot.pause()
            self.assertEqual(watch.scroll_y, watch.max_scroll_y)


@unittest.skipIf(tui is None, "requires textual")
class DashboardConfigTests(unittest.TestCase):
    def test_show_ui_false_starts_muted(self):
        launcher = Launcher({
            "context": {"session": "concert"},
            "controller": {"cmd": "echo hello"},
            "camera": {"cmd": "echo frame", "show_ui": False},
            "lidar": {"cmd": "echo scan", "show_ui": True},
        })
        dashboard = tui._Dashboard(launcher)
        self.assertEqual(dashboard.muted, {"camera"})
        self.assertTrue(dashboard.output_activity("camera", "STOPPED", 0).endswith(" · muted"))

    def test_config_label_hides_passwords(self):
        self.assertEqual(tui._config_label("/etc/launcher.yaml"), "/etc/launcher.yaml")
        self.assertEqual(
            tui._config_label("sftp://op@robot:2222/etc/launcher.yaml"),
            "sftp://op@robot:2222/etc/launcher.yaml",
        )
        self.assertEqual(
            tui._config_label("sftp://op:secret@robot/etc/launcher.yaml"),
            "sftp://op:***@robot/etc/launcher.yaml",
        )
        self.assertEqual(tui._config_label(None), "unknown")
