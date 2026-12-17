"""Marker files are leases: stale ones do not affect status."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from concert_launcher import markers, tmux

ROW = "\t".join(["robot", "proc", "@1", "42", "0", "exit=", "sig=", "managed=1", "cmd"])


def listing(*marker_lines):
    out = ROW + "\n__concert_launcher_rc__=0\n"
    for line in marker_lines:
        out += "__concert_launcher_marker__ " + line + "\n"
    return out


class MarkerAgeTests(unittest.IsolatedAsyncioTestCase):
    async def list_with(self, *marker_lines):
        async def run_cmd(connection, command, **kwargs):
            return 0, listing(*marker_lines), ""
        with mock.patch.object(tmux, "run_cmd", run_cmd):
            return (await tmux.list_windows(None, "robot", "/var/logs"))["proc"]

    async def test_fresh_marker_is_pending(self):
        info = await self.list_with("3 /var/logs/proc.STARTING")
        self.assertTrue(info["run_pending"])

    async def test_stale_marker_is_ignored(self):
        info = await self.list_with(
            "{} /var/logs/proc.STARTING".format(markers.MARKER_LEASE + 1),
            "3600 /var/logs/proc.KILLING",
        )
        self.assertFalse(info["run_pending"])
        self.assertFalse(info["kill_pending"])

    async def test_marker_of_unknown_age_is_pending(self):
        info = await self.list_with("/var/logs/proc.KILLING")
        self.assertTrue(info["kill_pending"])

    async def test_path_with_spaces(self):
        _, _, found = tmux._split_listing(
            "__concert_launcher_rc__=0\n"
            "__concert_launcher_marker__ 2 /var/my logs/proc.STARTING\n",
            "/var/my logs",
        )
        self.assertEqual(found, {"proc.STARTING": 2})

    def test_listing_command_reports_ages(self):
        commands = []

        async def run_cmd(connection, command, **kwargs):
            commands.append(command)
            return 0, listing(), ""
        with mock.patch.object(tmux, "run_cmd", run_cmd):
            asyncio.run(tmux.list_windows(None, "robot", "/var/logs"))
        self.assertIn("stat -c %Y", commands[0])
        self.assertIn("date +%s", commands[0])


class HeldMarkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_marker_is_refreshed_then_removed(self):
        commands = []

        async def run_cmd(connection, command, **kwargs):
            commands.append(command)
            return 0, "", ""
        config = SimpleNamespace(ssh=None, logs_dir="/var/logs")
        with mock.patch.object(markers.remote, "run_cmd", run_cmd), \
                mock.patch.object(markers, "MARKER_REFRESH", 0.01):
            async with markers.held_marker(config, "proc", "KILLING"):
                await asyncio.sleep(0.05)
        self.assertEqual(commands[0], "touch /var/logs/proc.KILLING")
        self.assertGreaterEqual(commands.count("touch /var/logs/proc.KILLING"), 3)
        self.assertEqual(commands[-1], "rm -f /var/logs/proc.KILLING")

    async def test_marker_removed_when_operation_fails(self):
        commands = []

        async def run_cmd(connection, command, **kwargs):
            commands.append(command)
            return 0, "", ""
        config = SimpleNamespace(ssh=None, logs_dir="/var/logs")
        with mock.patch.object(markers.remote, "run_cmd", run_cmd):
            with self.assertRaises(RuntimeError):
                async with markers.held_marker(config, "proc", "STARTING"):
                    raise RuntimeError("start failed")
        self.assertEqual(commands[-1], "rm -f /var/logs/proc.STARTING")


if __name__ == "__main__":
    unittest.main()
