import asyncio
import unittest
from unittest import mock

from concert_launcher import resources


class ResourceTests(unittest.TestCase):
    def run_async(self, coroutine):
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(coroutine)
        finally:
            loop.close()

    def test_ensure_resources_refreshes_all_helpers(self):
        copied = []
        commands = []

        async def putfile(connection, local_path, remote_path):
            copied.append((connection, local_path, remote_path))

        async def run_cmd(connection, command, **kwargs):
            del kwargs
            commands.append((connection, command))
            return 0, "", ""

        with mock.patch.object(resources.remote, "putfile", putfile):
            with mock.patch.object(resources.remote, "run_cmd", run_cmd):
                self.run_async(resources.ensure_resources("ssh"))

        self.assertEqual(len(copied), len(resources.RESOURCE_FILES))
        self.assertEqual(
            [item[1].split("/")[-1] for item in copied],
            list(resources.RESOURCE_FILES),
        )
        self.assertTrue(commands)
        self.assertIn("chmod 755", commands[-1][1])


class ResourceDirectoryTests(unittest.TestCase):
    def run_async(self, coroutine):
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(coroutine)
        finally:
            loop.close()

    def run_ensure(self, remote_md5, **dirs):
        copied = []
        commands = []

        async def putfile(connection, local_path, remote_path):
            copied.append((local_path.split("/")[-1], remote_path))

        async def run_cmd(connection, command, **kwargs):
            commands.append(command)
            if command.startswith("md5sum"):
                name = command.split("/")[-1].strip("'")
                return 0, "{}  {}".format(remote_md5(name), name), ""
            return 0, "", ""

        with mock.patch.object(resources.remote, "putfile", putfile):
            with mock.patch.object(resources.remote, "run_cmd", run_cmd):
                self.run_async(resources.ensure_resources("ssh", **dirs))
        return copied, commands

    def test_up_to_date_resources_are_not_uploaded_again(self):
        copied, commands = self.run_ensure(resources._local_md5)
        self.assertEqual(copied, [])
        self.assertFalse(any("chmod" in c for c in commands))

    def test_changed_resource_is_uploaded_to_the_scripts_dir(self):
        def remote_md5(name):
            return "stale" if name.endswith(".bash") else resources._local_md5(name)

        copied, commands = self.run_ensure(
            remote_md5, scripts_dir="/opt/s", logs_dir="/var/l"
        )
        self.assertEqual(copied, [("concert_launcher_wrapper.bash", "/opt/s")])
        self.assertEqual(commands[0], "mkdir -p /opt/s /var/l")
        self.assertIn("chmod 755 /opt/s/concert_launcher_wrapper.bash", commands[-1])
