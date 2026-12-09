import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from concert_launcher.cli import default_config_path
from concert_launcher.config_source import REMOTE_CONFIG_CACHE_TTL, load_config_source
from concert_launcher.errors import ConfigurationError
from concert_launcher.main import main


class CliConfigTests(unittest.TestCase):
    def test_default_config_env_overrides_local_launcher_yaml(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            local_config = root / "launcher.yaml"
            env_config = root / "host.yaml"
            local_config.write_text("context: {}\n")
            env_config.write_text("context: {}\n")

            with mock.patch.dict(
                os.environ,
                {"CONCERT_LAUNCHER_DEFAULT_CONFIG": str(env_config)},
            ):
                old_cwd = os.getcwd()
                try:
                    os.chdir(root)
                    self.assertEqual(default_config_path(), str(env_config))
                finally:
                    os.chdir(old_cwd)

    def test_default_config_uses_local_launcher_yaml_without_env(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            local_config = root / "launcher.yaml"
            local_config.write_text("context: {}\n")

            with mock.patch.dict(os.environ, {}, clear=True):
                old_cwd = os.getcwd()
                try:
                    os.chdir(root)
                    self.assertEqual(default_config_path(), str(local_config))
                finally:
                    os.chdir(old_cwd)


class RemoteConfigTests(unittest.IsolatedAsyncioTestCase):
    source = "sftp://operator@[::1]:2222/config/robot%20setup.yaml"
    config = b"context: {session: robot}\ncontroller: {cmd: echo ready}\n"

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        env = mock.patch.dict(os.environ, {"XDG_CACHE_HOME": directory.name})
        env.start()
        self.addCleanup(env.stop)
        patcher = mock.patch(
            "concert_launcher.config_source.asyncssh.connect", new_callable=mock.MagicMock
        )
        self.connect = patcher.start()
        self.addCleanup(patcher.stop)
        connection = mock.MagicMock()
        self.connect.return_value.__aenter__.return_value = connection
        sftp_context = connection.start_sftp_client.return_value
        self.sftp = mock.MagicMock()
        sftp_context.__aenter__.return_value = self.sftp
        self.read = mock.AsyncMock(return_value=self.config)
        self.sftp.open.return_value.__aenter__.return_value.read = self.read

    async def test_fetch_decodes_uri_and_reuses_cache_across_aliases(self):
        with mock.patch.dict(os.environ, {
            "CONCERT_LAUNCHER_SSH_KEY": "/keys/user",
            "CONCERT_LAUNCHER_KNOWN_HOSTS": "/keys/hosts",
        }):
            config = await load_config_source(self.source)
            cached = await load_config_source(self.source.replace("sftp://", "ssh://"))

        self.assertEqual(config, cached)
        self.assertIn("controller", config)
        self.connect.assert_called_once()
        for key, value in {
            "host": "::1", "username": "operator", "port": 2222,
            "client_keys": ["/keys/user"], "known_hosts": "/keys/hosts",
        }.items():
            self.assertEqual(self.connect.call_args.kwargs[key], value)
        self.sftp.open.assert_called_once_with("/config/robot setup.yaml", "rb")
        self.connect.return_value.__aexit__.assert_awaited_once()

    async def test_refresh_replaces_cached_content(self):
        await load_config_source(self.source)
        self.read.return_value = b"context: {session: updated}\n"

        refreshed = await load_config_source(self.source, refresh=True)

        self.assertEqual(refreshed["context"]["session"], "updated")
        self.assertEqual(await load_config_source(self.source), refreshed)
        self.assertEqual(self.connect.call_count, 2)

    async def test_expired_cache_requires_a_successful_fetch(self):
        await load_config_source(self.source)
        cache_file, = self.root.rglob("*.yaml")
        timestamp = cache_file.stat().st_mtime - REMOTE_CONFIG_CACHE_TTL - 1
        os.utime(cache_file, (timestamp, timestamp))
        self.read.side_effect = OSError("remote unavailable")

        with self.assertRaisesRegex(ConfigurationError, "remote unavailable"):
            await load_config_source(self.source)
        self.assertEqual(self.connect.call_count, 2)

    async def test_failed_refresh_evicts_old_entry(self):
        await load_config_source(self.source)
        self.read.return_value = b"- invalid root\n"

        with self.assertRaisesRegex(ConfigurationError, "root must be a mapping"):
            await load_config_source(self.source, refresh=True)
        self.assertEqual(list(self.root.rglob("*.yaml")), [])

    async def test_invalid_uri_fails_before_network_access(self):
        for source in ("sftp:///config.yaml", "ssh://host:bad/config.yaml",
                       "sftp://user:password@host/config.yaml", "sftp://host/"):
            with self.subTest(source=source):
                with self.assertRaises(ConfigurationError):
                    await load_config_source(source)
        self.connect.assert_not_called()


class RemoteConfigCliTests(unittest.TestCase):
    def test_explicit_config_uses_its_own_process_names_and_refresh_option(self):
        source = "sftp://operator@robot-pc/config.yaml"
        config = {"context": {"session": "remote"}, "controller": {"cmd": "true"}}
        with tempfile.TemporaryDirectory() as directory:
            default = Path(directory) / "launcher.yaml"
            default.write_text("context: {session: local}\nlocal_process: {cmd: true}\n")
            with mock.patch.dict(os.environ, {"CONCERT_LAUNCHER_DEFAULT_CONFIG": str(default)}), \
                    mock.patch("concert_launcher.main.load_config_source", return_value=config) as load, \
                    mock.patch("concert_launcher.inspection.tmux.list_windows", return_value={}), \
                    mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
                result = main(["status", "controller", "-c", source, "--refresh-config"])

        self.assertEqual(result, 0)
        self.assertIn("controller", stdout.getvalue())
        load.assert_awaited_once_with(source, refresh=True)

    def test_default_environment_variable_preserves_remote_uri(self):
        source = "sftp://operator@robot-pc/config.yaml"
        with mock.patch.dict(os.environ, {"CONCERT_LAUNCHER_DEFAULT_CONFIG": source}):
            self.assertEqual(default_config_path(), source)
