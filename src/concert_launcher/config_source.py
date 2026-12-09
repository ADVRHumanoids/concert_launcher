"""Read launcher YAML from disk or SFTP, with a short-lived remote cache."""

import asyncio
import hashlib
import json
import logging
import os
from pathlib import Path
import tempfile
import time
from urllib.parse import unquote, urlsplit

import asyncssh
import yaml

from .connections import ssh_connect_options
from .errors import ConfigurationError

logger = logging.getLogger(__name__)
REMOTE_CONFIG_TIMEOUT = 10
REMOTE_CONFIG_CACHE_TTL = 60


def is_remote_config(path):
    return isinstance(path, str) and path.lower().startswith(("sftp://", "ssh://"))


def _parse_yaml(stream, source):
    try:
        config = yaml.safe_load(stream)
    except yaml.YAMLError as exc:
        raise ConfigurationError("invalid YAML in {}: {}".format(source, exc)) from exc
    if not isinstance(config, dict):
        raise ConfigurationError("configuration root must be a mapping")
    return config


def load_config(path):
    if not path:
        raise ConfigurationError(
            "no configuration found; use --config or set "
            "CONCERT_LAUNCHER_DEFAULT_CONFIG"
        )
    try:
        with open(path, "r") as stream:
            return _parse_yaml(stream, path)
    except OSError as exc:
        raise ConfigurationError("cannot read config {}: {}".format(path, exc)) from exc


def _parse_remote_config(source):
    try:
        uri = urlsplit(source)
        path = unquote(uri.path, errors="strict")
        user = uri.username
        if user is not None:
            user = unquote(user, errors="strict")
        host, port = uri.hostname, uri.port
    except ValueError as exc:
        raise ConfigurationError("invalid remote config URI") from exc

    has_file_path = path.startswith("/") and not path.endswith("/") and "\0" not in path
    if (
        not host or user == "" or uri.password is not None or uri.netloc.endswith(":")
        or port == 0 or "?" in source or "#" in source or not has_file_path
    ):
        raise ConfigurationError(
            "remote config must use sftp://[user@]host[:port]/absolute/path.yaml "
            "with no password, query, or fragment"
        )
    return host, user, port, path


def _cache_path(target, options):
    root = Path(os.environ.get("XDG_CACHE_HOME") or ".")
    if not root.is_absolute():
        root = Path.home() / ".cache"
    key = json.dumps((target, options), sort_keys=True).encode("utf-8")
    filename = hashlib.sha256(key).hexdigest() + ".yaml"
    return root / "concert_launcher" / "configs" / filename


def _read_cache(path, source):
    try:
        with path.open("rb") as stream:
            age = time.time() - os.fstat(stream.fileno()).st_mtime
            if 0 <= age < REMOTE_CONFIG_CACHE_TTL:
                return _parse_yaml(stream, source)
    except FileNotFoundError:
        pass
    except (OSError, ConfigurationError):
        logger.debug("unable to use cached remote config", exc_info=True)
    return None


def _write_cache(path, contents):
    temp_path = None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=str(path.parent), delete=False) as stream:
            temp_path = Path(stream.name)
            stream.write(contents)
        temp_path.replace(path)
    except OSError:
        logger.debug("unable to cache remote config", exc_info=True)
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                logger.debug("unable to remove temporary config cache file", exc_info=True)


async def _fetch_config(host, path, options):
    async with asyncssh.connect(host=host, **options) as connection:
        async with connection.start_sftp_client() as sftp:
            async with sftp.open(path, "rb") as stream:
                return await stream.read()


async def load_config_source(source, refresh=False):
    """Load the selected config, evicting its remote cache entry on request."""
    if not is_remote_config(source):
        return load_config(os.path.abspath(source) if source else None)

    target = _parse_remote_config(source)
    host, user, port, path = target
    options = ssh_connect_options()
    if user is not None:
        options["username"] = user
    if port is not None:
        options["port"] = port
    cache_path = _cache_path(target, options)
    if refresh:
        try:
            cache_path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise ConfigurationError("cannot invalidate config cache: {}".format(exc)) from exc
    else:
        config = _read_cache(cache_path, source)
        if config is not None:
            return config

    try:
        contents = await asyncio.wait_for(
            _fetch_config(host, path, options), REMOTE_CONFIG_TIMEOUT
        )
    except asyncio.TimeoutError as exc:
        raise ConfigurationError(
            "timed out reading config {} after {} seconds".format(source, REMOTE_CONFIG_TIMEOUT)
        ) from exc
    except (asyncssh.Error, OSError, ValueError) as exc:
        raise ConfigurationError("cannot read config {}: {}".format(source, exc)) from exc

    config = _parse_yaml(contents, source)
    _write_cache(cache_path, contents)
    return config
