import asyncio
import unittest
from unittest import mock

from concert_launcher.launcher import Launcher

try:
    from concert_launcher import tui
except ImportError as exc:
    if exc.name is None or exc.name.split(".")[0] not in ("textual", "rich"):
        raise
    tui = None


@unittest.skipIf(tui is None, "requires textual")
class DashboardVariantTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.launcher = Launcher({
            "context": {"session": "concert"},
            "controller": {
                "cmd": "echo controller",
                "depends": ["worker", "shared"],
                "variants": {"debug": {}, "mode": [{"position": {}}, {"bridge": {}}]},
            },
            "worker": {
                "cmd": "echo worker",
                "depends": ["shared"],
                "variants": {"feature": [{"position": {}}, {"safe": {}}]},
            },
            "shared": {
                "cmd": "echo shared",
                "variants": {"debug": {}, "trace": {}},
            },
            "other": {"cmd": "echo other"},
        })
        self.dashboard = tui._Dashboard(self.launcher)

        async def idle(*_, **__):
            await asyncio.Event().wait()

        patches = [
            mock.patch.object(self.launcher, "status", side_effect=idle),
            mock.patch.object(self.launcher, "watch", side_effect=idle),
            mock.patch.object(self.launcher, "execute_process", return_value=True),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.execute = self.launcher.execute_process
        self.addAsyncCleanup(self.dashboard.close)
        self.app = tui._DashboardApp(self.dashboard)

    def picker_rows(self):
        screen = self.app.screen
        options = screen.query_one(tui.OptionList)
        prompts = [str(options.get_option_at_index(i).prompt) for i in range(options.option_count)]
        summary = str(screen.query_one("#summary", tui.Static).render())
        return summary, prompts

    async def test_picker_passes_shared_and_dependency_choices_to_run(self):
        async with self.app.run_test(size=(120, 30)) as pilot:
            await pilot.press("r")
            self.execute.assert_not_awaited()
            self.assertIsInstance(self.app.screen, tui._RunScreen)
            summary, rows = self.picker_rows()
            self.assertEqual(summary, "Configured defaults")
            self.assertEqual(rows[0], "[ ] debug  controller, shared")
            self.assertEqual(rows[1], "( ) position  controller (mode), worker (feature)")
            self.assertEqual(rows[4], "[ ] trace  shared")

            await pilot.press("space", "down", "space", "down", "space", "down", "space")
            summary, rows = self.picker_rows()
            self.assertEqual(summary, "3 selected")
            self.assertEqual(rows[1], "( ) position  controller (mode), worker (feature)")
            await pilot.press("enter")
            await self.dashboard.operation
            self.execute.assert_awaited_once_with(
                "controller", variants=["debug", "bridge", "safe"],
            )
            self.assertNotIsInstance(self.app.screen, tui._RunScreen)

    async def test_conflicting_choice_removes_shared_selection(self):
        async with self.app.run_test(size=(120, 30)) as pilot:
            await pilot.press("r", "down", "space", "down", "down", "space", "enter")
            await self.dashboard.operation
            self.execute.assert_awaited_once_with("controller", variants=["safe"])

    async def test_cancel_discards_choices_and_enter_runs_with_defaults(self):
        async with self.app.run_test(size=(120, 30)) as pilot:
            await pilot.press("r", "space", "escape")
            self.assertNotIsInstance(self.app.screen, tui._RunScreen)
            self.assertIsNone(self.dashboard.operation)
            await pilot.press("r", "enter")
            await self.dashboard.operation
            self.execute.assert_awaited_once_with("controller", variants=[])

    async def test_process_without_variants_runs_immediately(self):
        async with self.app.run_test(size=(120, 30)) as pilot:
            await pilot.press("end", "r")
            self.assertNotIsInstance(self.app.screen, tui._RunScreen)
            await self.dashboard.operation
            self.execute.assert_awaited_once_with("other", variants=None)

    async def test_stop_and_kill_ask_first_and_name_dependants(self):
        with mock.patch.object(self.launcher, "kill", return_value=True) as kill:
            async with self.app.run_test(size=(120, 30)) as pilot:
                await pilot.press("down", "down", "s")  # shared
                screen = self.app.screen
                self.assertIsInstance(screen, tui._ConfirmScreen)
                self.assertEqual(screen.question, "Stop shared?")
                self.assertEqual(screen.detail, "Also stops: controller, worker")

                await pilot.press("n")
                self.assertNotIsInstance(self.app.screen, tui._ConfirmScreen)
                await pilot.press("s", "escape")
                self.assertIsNone(self.dashboard.operation)
                kill.assert_not_awaited()

                await pilot.press("s", "y")
                await self.dashboard.operation
                kill.assert_awaited_once_with("shared", graceful=True)

                kill.reset_mock()
                await pilot.press("end", "k")
                self.assertEqual(self.app.screen.question, "Force-stop other?")
                self.assertEqual(
                    self.app.screen.detail,
                    "No other process is affected.\nSkips the initial SIGINT.",
                )
                await pilot.press("y")
                await self.dashboard.operation
                kill.assert_awaited_once_with("other", graceful=False)

    async def test_watch_runs_stops_and_kills_its_process(self):
        with mock.patch.object(self.launcher, "kill", return_value=True) as kill:
            async with self.app.run_test(size=(120, 30)) as pilot:
                await pilot.press("w")
                watch = self.app.screen
                self.assertIsInstance(watch, tui._WatchScreen)
                self.dashboard.status["controller"] = {"state": "RUNNING"}
                watch.refresh_state()
                title = str(watch.query_one("#watch-title", tui.Static).render())
                self.assertTrue(title.startswith("controller output   RUNNING"))

                await pilot.press("r")
                self.assertIsInstance(self.app.screen, tui._RunScreen)
                await pilot.press("space", "enter")
                await self.dashboard.operation
                self.execute.assert_awaited_once_with("controller", variants=["debug"])
                self.assertIs(self.app.screen, watch)

                await pilot.press("s")
                self.assertEqual(self.app.screen.question, "Stop controller?")
                await pilot.press("y")
                await self.dashboard.operation
                kill.assert_awaited_once_with("controller", graceful=True)
                self.assertIs(self.app.screen, watch)

                kill.reset_mock()
                await pilot.press("k", "y")
                await self.dashboard.operation
                kill.assert_awaited_once_with("controller", graceful=False)
                watch.refresh_state()  # the screen's own timer does this every 0.5 s
                message = str(watch.query_one("#watch-message", tui.Static).render())
                self.assertEqual(message, "controller  Kill complete")

    async def test_enter_and_double_click_watch_the_process(self):
        async with self.app.run_test(size=(120, 30)) as pilot:
            await pilot.press("down", "enter")
            self.assertIsInstance(self.app.screen, tui._WatchScreen)
            self.assertEqual(self.app.screen.process, "worker")
            await pilot.press("escape")

            # rows start below the header: offset y=1 is the first process
            table = self.app.table
            await pilot.click(table, offset=(2, 3))
            self.assertNotIsInstance(self.app.screen, tui._WatchScreen)
            await pilot.click(table, offset=(2, 3), times=2)
            self.assertIsInstance(self.app.screen, tui._WatchScreen)
            self.assertEqual(self.app.screen.process, "shared")
            await pilot.press("escape")

            # a double click on the header watches nothing
            await pilot.click(table, offset=(2, 0), times=2)
            self.assertNotIsInstance(self.app.screen, tui._WatchScreen)
