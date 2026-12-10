import unittest
from unittest import mock

from concert_launcher.launcher import Launcher

try:
    from concert_launcher import tui
except ImportError as exc:
    if exc.name not in ("curses", "_curses"):
        raise
    tui = None


@unittest.skipIf(tui is None, "requires curses")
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

    def press(self, *keys):
        for key in keys:
            self.dashboard.handle_key(ord(key) if isinstance(key, str) else key, 10)

    async def test_picker_passes_shared_and_dependency_choices_to_run(self):
        with mock.patch.object(self.launcher, "execute_process", return_value=True) as execute:
            self.press("r")
            execute.assert_not_awaited()
            self.assertEqual(self.dashboard.view, "run")
            rows = {}

            def write(row, text, style=0):
                rows[row] = text

            picker = self.dashboard.run_picker
            picker.draw(write, page=10, horizontal=0)
            self.assertEqual(rows[1], "Configured defaults")
            self.assertEqual(rows[2], "[ ] debug  controller, shared")
            self.assertEqual(rows[3], "( ) position  controller (mode), worker (feature)")
            self.assertEqual(rows[6], "[ ] trace  shared")

            down = tui.curses.KEY_DOWN
            self.press(" ", down, " ", down, " ", down, " ", "\n")
            await self.dashboard.operation
            execute.assert_awaited_once_with("controller", variants=["debug", "bridge", "safe"])
            self.assertEqual(self.dashboard.view, "status")

    async def test_conflicting_choice_removes_shared_selection(self):
        with mock.patch.object(self.launcher, "execute_process", return_value=True) as execute:
            down = tui.curses.KEY_DOWN
            self.press("r", down, " ", down, down, " ", "\n")
            await self.dashboard.operation
            execute.assert_awaited_once_with("controller", variants=["safe"])

    async def test_cancel_discards_choices_and_enter_runs_with_defaults(self):
        with mock.patch.object(self.launcher, "execute_process", return_value=True) as execute:
            self.press("r", " ", "\x1b")
            self.assertEqual(self.dashboard.view, "status")
            self.assertIsNone(self.dashboard.operation)
            self.press("r", "\n")
            await self.dashboard.operation
            execute.assert_awaited_once_with("controller", variants=[])

    async def test_process_without_variants_runs_immediately(self):
        with mock.patch.object(self.launcher, "execute_process", return_value=True) as execute:
            self.press(tui.curses.KEY_END, "r")
            self.assertEqual(self.dashboard.view, "status")
            await self.dashboard.operation
            execute.assert_awaited_once_with("other", variants=None)
