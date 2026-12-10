"""Stop escalates SIGINT -> SIGQUIT -> SIGKILL and never waits for ever."""

import unittest
from types import SimpleNamespace
from unittest import mock

from concert_launcher import stop
from concert_launcher.errors import ProcessError


def make_config():
    async def noop(*_):
        pass
    return SimpleNamespace(ssh=None, session="robot", logs_dir="/tmp", docker=None,
                           force_sigquit=False, notify_state=noop, print=noop)


class StopEscalationTests(unittest.IsolatedAsyncioTestCase):
    async def run_stop(self, alive_polls, graceful=True):
        """alive_polls: window_alive answers, then False (with zero timeouts, each True
        past the first signal escalates once); returns the signals sent"""
        actions = []
        answers = iter(alive_polls)

        async def window_alive(*_):
            return next(answers, False)

        async def send_key(_config, _process, signal_name):
            actions.append(signal_name)

        async def kill_tree(_config, _process):
            actions.append("KILL")

        with mock.patch.object(stop, "INT_TIMEOUT", 0), \
                mock.patch.object(stop, "QUIT_TIMEOUT", 0), \
                mock.patch.object(stop, "KILL_TIMEOUT", 0), \
                mock.patch.object(stop.tmux, "window_alive", window_alive), \
                mock.patch.object(stop, "_send_tmux_signal_key", send_key), \
                mock.patch.object(stop, "_kill_process_tree", kill_tree), \
                mock.patch.object(stop.asyncio, "sleep", mock.AsyncMock()):
            await stop._send_stop_signal(make_config(), "controller", graceful)
        return actions

    async def test_process_exiting_on_sigint_gets_nothing_else(self):
        self.assertEqual(await self.run_stop([]), ["INT"])

    async def test_escalates_to_sigquit_then_sigkill(self):
        self.assertEqual(await self.run_stop([True, True]), ["INT", "QUIT", "KILL"])

    async def test_non_graceful_starts_with_sigquit(self):
        self.assertEqual(await self.run_stop([True], graceful=False), ["QUIT", "KILL"])

    async def test_gives_up_after_sigkill(self):
        with self.assertRaises(ProcessError):
            await self.run_stop([True] * 10)


if __name__ == "__main__":
    unittest.main()
