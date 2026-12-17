import asyncio
import unittest
from unittest import mock

from concert_launcher import tmux
from concert_launcher.errors import CommandError


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class CustomDirectoryTests(unittest.TestCase):
    def test_spawn_uses_configured_wrapper_and_logs_dir(self):
        commands = []

        async def list_windows(connection, session, logs_dir="/tmp"):
            return {}

        async def run_cmd(connection, command, **kwargs):
            commands.append(command)
            return 0, "", ""

        with mock.patch.object(tmux, "list_windows", list_windows):
            with mock.patch.object(tmux, "run_cmd", run_cmd):
                run(tmux.spawn_window(
                    None, "robot", "proc", "echo hi", "/opt/scripts", "/var/logs"
                ))
        self.assertIn("/opt/scripts/concert_launcher_wrapper.bash proc", commands[0])
        self.assertIn("/var/logs", commands[0])

    def test_markers_are_read_from_the_logs_dir_in_one_command(self):
        commands = []
        row = "\t".join([
            "robot", "proc", "@1", "42", "0", "exit=", "sig=", "managed=1", "cmd",
        ])

        async def run_cmd(connection, command, **kwargs):
            commands.append(command)
            out = row + "\n__concert_launcher_rc__=0\n"
            out += "__concert_launcher_marker__ /var/logs/proc.STARTING\n"
            out += "__concert_launcher_marker__ /var/logs/other.KILLING\n"
            return 0, out, ""

        with mock.patch.object(tmux, "run_cmd", run_cmd):
            result = run(tmux.list_windows(None, "robot", "/var/logs"))
        self.assertEqual(len(commands), 1)
        self.assertIn("/var/logs/*.STARTING", commands[0])
        self.assertIn("/var/logs/*.KILLING", commands[0])
        self.assertTrue(result["proc"]["run_pending"])
        self.assertFalse(result["proc"]["kill_pending"])

    def test_tmux_failure_status_is_reported(self):
        async def run_cmd(connection, command, **kwargs):
            return 0, "__concert_launcher_rc__=127\n", "tmux: not found"

        with mock.patch.object(tmux, "run_cmd", run_cmd):
            with self.assertRaises(CommandError):
                run(tmux.list_windows(None, "robot"))

    def test_missing_session_is_an_empty_listing(self):
        async def run_cmd(connection, command, **kwargs):
            return 0, "__concert_launcher_rc__=1\n", ""

        with mock.patch.object(tmux, "run_cmd", run_cmd):
            self.assertEqual(run(tmux.list_windows(None, "robot")), {})

    def test_legacy_wrapper_is_recognized_in_any_scripts_dir(self):
        async def run_cmd(connection, command, **kwargs):
            row = "\t".join([
                "robot", "proc", "@1", "42", "0", "exit=", "sig=", "managed=",
                "/opt/scripts/concert_launcher_wrapper.bash proc 'cmd'",
            ])
            return 0, row + "\n__concert_launcher_rc__=0\n", ""

        with mock.patch.object(tmux, "run_cmd", run_cmd):
            result = run(tmux.list_windows(None, "robot"))
        self.assertTrue(result["proc"]["managed"])
