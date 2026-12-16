"""Console entry point."""

import asyncio
import contextlib
from datetime import datetime
import io
import logging
import os
import shutil
import sys
import time

from . import monitoring_session
from .cli import (
    build_parser,
    default_config_path,
    parse_assignments,
)
from .config_source import is_remote_config, load_config_source
from .errors import LauncherError, RemoteConnectionError, ResourceConflictError
from .inspection import output_line_count
from .launcher import Launcher
from .output import ConsoleReporter, cli_color_enabled


async def _render_status_watch_frame(launcher, args, timestamp):
    """Build one complete status-watch frame before touching the terminal."""
    original_reporter = launcher.reporter
    stream = io.StringIO()
    launcher.reporter = ConsoleReporter(stream=stream, color=original_reporter.color)
    try:
        launcher.reporter.refresh_header("Updated: {}".format(timestamp))
        if args.pstree:
            await launcher.pstree(args.process)
        else:
            await launcher.status(
                args.process,
                print_to_stdout=True,
                raise_on_unavailable=False,
            )
        print(file=stream)
        return stream.getvalue()
    finally:
        launcher.reporter = original_reporter


def _paint_watch_frame(reporter, frame):
    """Paint a pre-rendered frame with one terminal write."""
    stream = reporter.stream
    if getattr(stream, "isatty", lambda: False)():
        frame = _fit_watch_frame(frame, shutil.get_terminal_size((80, 24)).lines)
        frame = "\033[H" + frame + "\033[J"
    stream.write(frame)
    stream.flush()


def _clear_watch_screen(reporter):
    """Clear the terminal once when entering status-watch mode."""
    stream = reporter.stream
    if getattr(stream, "isatty", lambda: False)():
        stream.write("\033[2J\033[H")
        stream.flush()


def _fit_watch_frame(frame, rows):
    """Fit a frame to the terminal height without emitting a scrolling newline."""
    lines = frame.splitlines()
    if len(lines) > rows:
        hidden = len(lines) - rows + 1
        if rows <= 1:
            return "... truncated {} lines ...".format(hidden)
        lines = lines[: rows - 1] + ["... truncated {} lines ...".format(hidden)]
    return "\n".join(lines)


async def _run_process(launcher, args, params, variants):
    watch_task = None
    next_line = None
    process = args.process
    watch = args.watch and launcher.process(process).persistent

    async def stop_watch():
        if watch_task is not None:
            watch_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await watch_task

    def watch_printer(name):
        print_line = launcher.reporter.watch_printer(name)

        async def print_and_advance(line):
            nonlocal next_line
            await print_line(line)
            next_line += 1

        return print_and_advance

    async def watch_startup(name, event):
        nonlocal next_line, watch_task
        if name != process or event not in (
            "state is Starting", "state is WaitingReady", "state is Ready",
        ):
            return
        if watch_task is not None and not watch_task.done():
            return
        await stop_watch()
        if next_line is None:
            config = launcher.process(process)
            connection = await launcher.connection_manager.get(config.machine)
            path = "{}/{}.stdout".format(config.logs_dir, process)
            # The wrapper appends across launches. Capture the boundary before
            # spawn so tail can catch up even if the first lines arrive quickly.
            next_line = await output_line_count(connection, path) + 1
        watch_task = asyncio.ensure_future(
            launcher.watch(
                process, printer_coro_factory=watch_printer,
                num_lines="+{}".format(next_line),
            )
        )

    options = {"params": params, "variants": variants, "force": getattr(args, "force", False)}
    if watch:
        options["notify_event"] = watch_startup
    try:
        if args.ssh_retries:
            success = await launcher.execute_with_recovery(
                process, retries=args.ssh_retries, **options
            )
        else:
            success = await launcher.execute_process(process, **options)
        if watch and success:
            return await launcher.wait_process(process, watch_output=False)
        return 0 if success else 1
    finally:
        await stop_watch()


async def do_main(argv=None):
    parser = build_parser(default_config_path())
    args = parser.parse_args(argv)

    logging.basicConfig(level=getattr(logging, args.log_level.upper()))
    config = await load_config_source(args.config, refresh=args.refresh_config)
    process = getattr(args, "process", None)
    if process is not None and (process == "context" or process not in config):
        parser.error("unknown process {!r}".format(process))
    launcher = Launcher(
        config,
        reporter=ConsoleReporter(
            stream=sys.stdout,
            color=cli_color_enabled(sys.stdout),
        ),
    )

    def spawn_monitor():
        if args.command == "mon" and args.replace:
            os.execvpe(
                "bash",
                ["bash", "-ic", "tmux attach -t {}_mon".format(session)],
                os.environ,
            )
        os.system(
            'x-terminal-emulator -x "tmux a -t {0}_mon; bash"'.format(session)
        )

    try:
        if args.command == "tui":
            try:
                from .tui import run_tui
            except ImportError as exc:
                if exc.name is None or exc.name.split(".")[0] not in ("textual", "rich"):
                    raise
                raise LauncherError(
                    "tui requires Textual: pip install 'concert_launcher[tui]'"
                ) from exc

            config_source = args.config
            if config_source and not is_remote_config(config_source):
                config_source = os.path.abspath(config_source)
            return await run_tui(launcher, config_source)

        session = config["context"]["session"]
        if args.command == "run":
            params = parse_assignments(args.params, "--params")
            variants = args.variants or []
            if args.monitor:
                await monitoring_session.create_monitoring_session(
                    process=args.process, cfg=config
                )
                spawn_monitor()
            return await _run_process(launcher, args, params, variants)

        if args.command == "kill":
            target = None if args.all else args.process
            success = await launcher.kill(target, graceful=not args.force)
            return 0 if success else 1

        if args.command == "status":
            if args.watch:
                _clear_watch_screen(launcher.reporter)
                while True:
                    started = time.monotonic()
                    frame = await _render_status_watch_frame(
                        launcher,
                        args,
                        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    )
                    _paint_watch_frame(launcher.reporter, frame)
                    await asyncio.sleep(
                        max(0.0, 1.0 - (time.monotonic() - started))
                    )
            elif args.pstree:
                await launcher.pstree(args.process)
            else:
                await launcher.status(
                    args.process,
                    print_to_stdout=True,
                    raise_on_unavailable=False,
                )
            return 0

        if args.command == "mon":
            await monitoring_session.create_monitoring_session(
                process=None, cfg=config
            )
            spawn_monitor()
            return 0

        if args.command == "watch":
            await launcher.watch(args.process, num_lines=args.num_lines)
            return 0

        parser.error("unknown command {!r}".format(args.command))
    finally:
        await launcher.close()


def main(argv=None):
    try:
        return asyncio.run(do_main(argv))
    except KeyboardInterrupt:
        return 130
    except RemoteConnectionError as exc:
        print("Remote host unavailable: {}".format(exc), file=sys.stderr)
        print(
            "Retry the command, use --ssh-retries, or call Launcher.recover() "
            "from the asyncio API.",
            file=sys.stderr,
        )
        return 2
    except ResourceConflictError as exc:
        print("concert_launcher: {}".format(exc), file=sys.stderr)
        print("Stop the holder, or run with --force to start anyway.", file=sys.stderr)
        return 2
    except LauncherError as exc:
        print("concert_launcher: {}".format(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
