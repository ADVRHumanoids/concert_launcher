"""Command-line parsing helpers."""

import argparse
import os

import argcomplete

from .config_source import is_remote_config, load_config
from .errors import ConfigurationError


def default_config_path():
    configured = os.environ.get("CONCERT_LAUNCHER_DEFAULT_CONFIG")
    if configured:
        return configured if is_remote_config(configured) else os.path.abspath(configured)
    local_path = os.path.abspath("launcher.yaml")
    if os.path.exists(local_path):
        return local_path
    return None


def process_choices(path):
    if is_remote_config(path):
        return None
    try:
        config = load_config(path)
    except ConfigurationError:
        return None
    return sorted(name for name in config if name != "context")


def parse_assignments(values, option_name):
    result = {}
    for value in values or []:
        if ":=" not in value:
            raise ConfigurationError(
                "{} expects key:=value, got {!r}".format(option_name, value)
            )
        key, item = value.split(":=", 1)
        if not key:
            raise ConfigurationError(
                "{} expects a non-empty key, got {!r}".format(option_name, value)
            )
        result[key] = item
    return result


def build_parser(config_path=None):
    parser = argparse.ArgumentParser(
        description="Launch dependency graphs locally, over SSH, and in Docker"
    )
    commands = parser.add_subparsers(dest="command")
    commands.required = True

    def add_common(command):
        command.add_argument(
            "--config", "-c", default=config_path,
            help="local path or sftp:// URI for launcher YAML",
        )
        command.add_argument(
            "--refresh-config", action="store_true",
            help="invalidate the selected remote config cache entry and fetch it again",
        )
        command.add_argument(
            "--log-level",
            "-l",
            default="WARNING",
            choices=("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"),
        )

    def complete_process(parsed_args, **_):
        return process_choices(getattr(parsed_args, "config", config_path)) or []

    run = commands.add_parser("run", help="start a process and its dependencies")
    run.add_argument("process").completer = complete_process
    run.add_argument("--watch", "-w", action="store_true",
                     help="stream process output during startup and wait for exit")
    run.add_argument("--params", "-p", nargs="+")
    run.add_argument("--variants", "-v", nargs="+")
    run.add_argument("--monitor", "-m", action="store_true")
    run.add_argument(
        "--force", "-f", action="store_true",
        help="start even if another process holds a resource it needs",
    )
    run.add_argument(
        "--ssh-retries",
        type=int,
        default=0,
        help="reconnect and retry after an SSH transport failure",
    )
    add_common(run)

    kill = commands.add_parser("kill", help="stop a process and its dependants")
    kill.add_argument("process", nargs="?").completer = complete_process
    kill.add_argument("--all", "-a", action="store_true")
    kill.add_argument("--force", action="store_true", help="skip graceful SIGINT")
    add_common(kill)

    status = commands.add_parser("status", help="show process status")
    status.add_argument("process", nargs="?").completer = complete_process
    status.add_argument("--watch", "-w", action="store_true")
    status.add_argument("--pstree", "-t", action="store_true")
    add_common(status)

    monitor = commands.add_parser("mon", help="create a tmux monitoring session")
    monitor.add_argument("--replace", "-r", action="store_true")
    add_common(monitor)

    watch = commands.add_parser("watch", help="stream process output")
    watch.add_argument("process", nargs="?").completer = complete_process
    watch.add_argument("--num-lines", "-n", default="+1")
    add_common(watch)

    tui = commands.add_parser("tui", help="open the interactive process dashboard")
    add_common(tui)

    argcomplete.autocomplete(parser)
    return parser
