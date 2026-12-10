"""Curses dashboard for launcher status, process controls, and live output."""

import asyncio
from collections import deque
import contextlib
import curses
import logging
import re
import sys
import time
import unicodedata

import yaml

from .errors import ConfigurationError, LauncherError


_LOG_HISTORY = 500
_ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_CONTROL_CHARS = dict.fromkeys((*range(32), *range(127, 160)))


def _plain(text):
    return _ANSI_ESCAPE.sub("", str(text)).expandtabs(4).translate(_CONTROL_CHARS)


def _clip(text, width):
    cells = 0
    for index, char in enumerate(text):
        if not unicodedata.combining(char):
            cells += 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
        if cells > width:
            return text[:index]
    return text


def _definition(config):
    fields = {
        "cmd": config.pfield["cmd"],
        "machine": config.machine or "local",
        "container": config.docker,
        "dependencies": config.deps,
        "variants": config.pfield.get("variants", {}),
    }
    return yaml.safe_dump(fields, allow_unicode=True, sort_keys=False).splitlines()


class _DashboardLogHandler(logging.Handler):
    def __init__(self, dashboard):
        super().__init__()
        self.dashboard = dashboard

    def emit(self, record):
        self.dashboard.diagnostic = self.format(record)


class _RunPicker:
    """Offer the same named variant selections that a CLI run accepts."""

    def __init__(self, process, processes):
        self.process = process
        self.affected = {}
        self.alternatives = {}
        self.selected = set()
        self.cursor = 0
        self.first_option = 0

        pending = [process]
        visited = set()
        while pending:
            name = pending.pop()
            if name in visited:
                continue
            visited.add(name)
            if name not in processes:
                raise ConfigurationError("unknown process {!r}".format(name))
            config = processes[name]
            pending.extend(reversed(config.deps))
            for variant in config.variants:
                choices = set(variant.choices)
                exclusive = len(choices) > 1
                label = "{} ({})".format(name, variant.name) if exclusive else name
                for choice in variant.choices:
                    self.affected.setdefault(choice, {})[label] = None
                    if exclusive:
                        self.alternatives.setdefault(choice, set()).update(choices - {choice})

        self.choices = list(self.affected)

    def toggle(self, choice):
        if choice in self.selected:
            self.selected.remove(choice)
        else:
            self.selected.difference_update(self.alternatives.get(choice, ()))
            self.selected.add(choice)

    def draw(self, write, page, horizontal):
        summary = "Configured defaults" if not self.selected else "{} selected".format(len(self.selected))
        write(1, summary, curses.A_DIM)
        self.first_option = max(min(self.first_option, self.cursor), self.cursor - page + 1)
        visible = self.choices[self.first_option:self.first_option + page]
        for index, choice in enumerate(visible, self.first_option):
            checked = "*" if choice in self.selected else " "
            marker = "({})" if choice in self.alternatives else "[{}]"
            affected = ", ".join(self.affected[choice])
            text = "{} {}  {}".format(marker.format(checked), choice, affected)
            style = curses.A_REVERSE if index == self.cursor else 0
            write(index - self.first_option + 2, text[horizontal:], style)


class _Dashboard:
    def __init__(self, launcher):
        self.launcher = launcher
        self.processes = {
            name: launcher.process(name) for name in launcher.cfg if name != "context"
        }
        self.names = list(self.processes)
        self.status = {}
        self.status_error = ""
        self.notice = ""
        self.diagnostic = ""
        self.muted = set()
        self.last_output = {}
        self.disconnected = set()
        self.logs = {name: deque(maxlen=_LOG_HISTORY) for name in self.names}
        self.sequence = 0
        self.view = "status"
        self.selected = 0
        self.first_process = 0
        self.offset = 0
        self.horizontal = 0
        self.anchor = None
        self.operation = None
        self.interrupted_run = None
        self.action = None
        self.run_picker = None

    @property
    def selected_name(self):
        return self.names[self.selected] if self.names else None

    def event(self, name, level, text):
        """Receive lifecycle events and the captured output of one-shot commands."""
        self.notice = "{}  {}".format(name, text)
        if not self.processes[name].persistent and text.startswith(("stdout | ", "stderr | ")):
            self.append_output(name, text, live=True)

    def append_output(self, name, text, live=False):
        if live:
            self.last_output[name] = time.monotonic()
        self.sequence += 1
        self.logs[name].append((self.sequence, name, _plain(text)))

    async def poll_status(self):
        while True:
            try:
                status = await self.launcher.status(raise_on_unavailable=False)
                self.status = {
                    name: entry
                    for entries in status.values()
                    for name, entry in entries.items()
                }
                self.status_error = ""
            except Exception as exc:
                # any failure: report it and retry (an exception escaping this
                # loop would silently freeze the status table)
                detail = exc if isinstance(exc, (LauncherError, OSError)) \
                    else "{}: {}".format(type(exc).__name__, exc)
                self.status_error = "Status refresh failed: {}".format(detail)
            await asyncio.sleep(1)

    async def follow_output(self, name):
        next_line = None  # absolute log line received next; None: not connected yet
        history_lines = 0
        last_error = None

        def set_history(_, count):
            nonlocal history_lines, next_line
            history_lines = count
            self.disconnected.discard(name)
            if next_line is None:
                # The wrapper appends across launches, so the log can be long:
                # replay only the lines the dashboard keeps.
                next_line = max(count - _LOG_HISTORY, 0) + 1
            return "+{}".format(next_line)

        async def receive(line):
            nonlocal next_line, last_error
            # Keep the absolute offset when reconnecting to an append-only log.
            line = line.rstrip("\r\n")
            wrapper_message = (
                line.startswith("starting process {} (".format(name))
                or line.startswith("process exited with code ")
            )
            self.append_output(
                name, line, live=next_line > history_lines and not wrapper_message,
            )
            next_line += 1
            last_error = None
            if next_line % 128 == 0:
                await asyncio.sleep(0)

        while True:
            try:
                await self.launcher.watch(
                    name, printer_coro_factory=lambda _: receive,
                    on_history=set_history,  # chooses the tail position
                )
                error = "stream closed"
            except Exception as exc:
                # any failure: report it and retry (an exception escaping this
                # loop would silently stop this process's output for good)
                error = str(exc) if isinstance(exc, (LauncherError, OSError, ValueError)) \
                    else "{}: {}".format(type(exc).__name__, exc)
            self.disconnected.add(name)
            if error != last_error:
                self.append_output(name, "Watch: {} (retrying)".format(error))
                last_error = error
            await asyncio.sleep(3)

    def start_operation(self, name, action, variants=None):
        previous = None
        if self.operation is not None and not self.operation.done():
            active_name, active_action = self.action
            if active_name == name and active_action == "Run" and action != "Run":
                previous = self.operation
                self.interrupted_run = previous
                previous.cancel()
            else:
                self.notice = "{} in progress for {}".format(active_action, active_name)
                return
        self.action = (name, action)
        self.notice = "{}  {} in progress".format(name, action)
        self.operation = asyncio.ensure_future(self.operate(name, action, previous, variants))

    async def operate(self, name, action, previous, variants):
        if previous is not None:
            await asyncio.shield(asyncio.gather(previous, return_exceptions=True))
        try:
            if action == "Run":
                success = await self.launcher.execute_process(name, variants=variants)
            else:
                success = await self.launcher.kill(name, graceful=action == "Stop")
            self.notice = "{}  {} {}".format(name, action, "complete" if success else "failed")
        except (LauncherError, OSError) as exc:
            self.notice = "{}  {} failed: {}".format(name, action, exc)

    def switch(self, view):
        self.view = view
        if view != "run":
            self.run_picker = None
        self.offset = 0
        self.horizontal = 0
        self.anchor = None

    def handle_key(self, key, page):
        if key == ord("q"):
            return False
        if self.view == "run":
            self.run_key(key, page)
        elif key in (9, curses.KEY_BTAB):
            self.switch("status" if self.view == "output" else "output")
        elif key == ord("1") or (key == 27 and self.view in ("watch", "info")):
            self.switch("status")
        elif key == ord("2"):
            self.switch("output")
        elif self.view == "status":
            self.status_key(key, page)
        else:
            self.scroll_key(key, page)
        return True

    def status_key(self, key, page):
        name = self.selected_name
        if name is None:
            return
        moves = {
            curses.KEY_UP: -1, curses.KEY_DOWN: 1,
            curses.KEY_PPAGE: -page, curses.KEY_NPAGE: page,
            curses.KEY_HOME: -len(self.names), curses.KEY_END: len(self.names),
        }
        actions = {ord("s"): "Stop", ord("k"): "Kill"}
        if key in moves:
            self.selected = max(0, min(self.selected + moves[key], len(self.names) - 1))
        elif key == ord("r"):
            self.choose_run(name)
        elif key in actions:
            self.start_operation(name, actions[key])
        elif key == ord("w"):
            self.switch("watch")
        elif key == ord("i"):
            self.switch("info")
        elif key == ord("m"):
            self.muted.symmetric_difference_update((name,))

    def choose_run(self, name):
        try:
            picker = _RunPicker(name, self.processes)
        except ConfigurationError as exc:
            self.notice = "{}  Run failed: {}".format(name, exc)
            return
        if not picker.choices:
            self.start_operation(name, "Run")
            return
        self.run_picker = picker
        self.switch("run")

    def run_key(self, key, page):
        picker = self.run_picker
        count = len(picker.choices)
        moves = {
            curses.KEY_UP: -1, curses.KEY_DOWN: 1,
            curses.KEY_PPAGE: -page, curses.KEY_NPAGE: page,
            curses.KEY_HOME: -count, curses.KEY_END: count,
        }
        if key in moves:
            picker.cursor = max(0, min(picker.cursor + moves[key], count - 1))
        elif key == ord(" "):
            picker.toggle(picker.choices[picker.cursor])
        elif key in (10, 13, curses.KEY_ENTER):
            variants = [choice for choice in picker.choices if choice in picker.selected]
            self.switch("status")
            self.start_operation(picker.process, "Run", variants)
        elif key == 27:
            self.switch("status")
        elif key in (curses.KEY_LEFT, curses.KEY_RIGHT):
            self.scroll_key(key, page)

    def scroll_key(self, key, page):
        if key == curses.KEY_LEFT:
            self.horizontal = max(0, self.horizontal - 8)
        elif key == curses.KEY_RIGHT:
            self.horizontal += 8
        elif self.view == "info":
            moves = {
                curses.KEY_UP: -1, curses.KEY_DOWN: 1,
                curses.KEY_PPAGE: -page, curses.KEY_NPAGE: page,
            }
            self.offset = max(0, self.offset + moves.get(key, 0))
        else:
            moves = {
                curses.KEY_UP: 1, curses.KEY_DOWN: -1,
                curses.KEY_PPAGE: page, curses.KEY_NPAGE: -page,
            }
            self.offset = (
                0 if key == curses.KEY_END else max(0, self.offset + moves.get(key, 0))
            )
            if self.offset == 0:
                self.anchor = None
            elif self.anchor is None:
                self.anchor = self.sequence

    def draw(self, screen):
        rows, columns = screen.getmaxyx()
        screen.erase()

        def write(row, text, style=0):
            if 0 <= row < rows and columns > 1:
                with contextlib.suppress(curses.error):
                    screen.addstr(row, 0, _clip(_plain(text), columns - 1), style)

        tabs = {
            "status": "[1 Status]   2 Output",
            "output": " 1 Status   [2 Output]",
            "watch": " 1 Status    2 Output   [{} output]".format(self.selected_name),
            "info": " 1 Status    2 Output   [{} definition]".format(self.selected_name),
        }
        if self.view == "run":
            write(0, "Run with variants   {}".format(self.run_picker.process), curses.A_REVERSE)
        else:
            write(0, tabs[self.view] + "   Tab Switch   q Quit", curses.A_REVERSE)
        if rows < 6:
            write(1, "Enlarge the terminal to see the dashboard.")
            screen.refresh()
            return

        page = rows - 4
        if self.view == "status":
            self.draw_status(write, columns, page)
            write(rows - 2, self.status_error or self.notice or self.diagnostic, curses.A_DIM)
            help_text = "Up/Down Select   r Run   s Stop   k Kill   w Watch   m Mute   i Info"
        elif self.view == "run":
            self.run_picker.draw(write, page, self.horizontal)
            help_text = "Up/Down Move   Left/Right Scroll   Space Toggle   Enter Run   Esc Cancel"
        elif self.view == "info":
            lines = _definition(self.processes[self.selected_name])
            self.offset = min(self.offset, max(0, len(lines) - page))
            for row, line in enumerate(lines[self.offset:self.offset + page], 2):
                write(row, line[self.horizontal:])
            help_text = "Esc Back   Arrows/PgUp/PgDn Scroll"
        else:
            self.draw_output(write, page)
            help_text = "Arrows/PgUp/PgDn Scroll   End Follow"
            if self.view == "watch":
                help_text = "Esc Back   " + help_text

        write(rows - 1, help_text, curses.A_REVERSE)
        screen.refresh()
        return page

    def draw_status(self, write, columns, page):
        if not self.names:
            write(2, "No processes configured.")
            return
        max_width = max(7, (columns - 42) // 2)
        name_width = min(max(7, max(map(len, self.names))), max_width)
        machine_width = min(
            max(7, max(len(config.machine or "local") for config in self.processes.values())),
            max_width,
        )
        template = "{{:<{}}}  {{:<11}}  {{:<{}}}  {{}}".format(name_width, machine_width)
        write(1, template.format("PROCESS", "STATUS", "MACHINE", "LAST OUTPUT"), curses.A_BOLD)
        self.first_process = max(
            min(self.first_process, self.selected), self.selected - page + 1,
        )
        now = time.monotonic()
        for row, name in enumerate(self.names[self.first_process:self.first_process + page], 2):
            entry = self.status.get(name, {})
            state = entry.get("state", "UNKNOWN")
            machine = self.processes[name].machine or "local"
            if len(machine) > machine_width:
                machine = machine[:machine_width - 1] + "…"
            label = name if len(name) <= name_width else name[:name_width - 1] + "…"
            style = curses.A_REVERSE if name == self.selected_name else 0
            activity = self.output_activity(name, state, now)
            write(row, template.format(label, state, machine, activity), style)

    def output_activity(self, name, state, now):
        if name in self.disconnected:
            activity = "disconnected"
        elif name in self.last_output:
            elapsed = int(now - self.last_output[name])
            activity = "just now"
            if elapsed >= 2:
                for seconds, unit in ((86400, "d"), (3600, "h"), (60, "m"), (1, "s")):
                    if elapsed >= seconds:
                        activity = "{}{} ago".format(elapsed // seconds, unit)
                        break
        elif state in ("STARTING", "RUNNING"):
            activity = "waiting"
        else:
            activity = "—"
        if name in self.muted:
            activity += " · muted"
        return activity

    def draw_output(self, write, page):
        if self.view == "watch":
            names = [self.selected_name]
        else:
            names = [name for name in self.names if name not in self.muted]
        lines = sorted(
            row for name in names for row in self.logs[name]
            if self.anchor is None or row[0] <= self.anchor
        )
        self.offset = min(self.offset, max(0, len(lines) - page))
        if self.offset == 0:
            self.anchor = None
        end = len(lines) - self.offset
        write(1, "FOLLOWING" if self.anchor is None else "PAUSED", curses.A_BOLD)
        if not lines:
            write(2, "Waiting for output…" if names else "No unmuted processes.")
        for row, (_, name, line) in enumerate(lines[max(0, end - page):end], 2):
            text = "[{}] {}".format(name, line) if self.view == "output" else line
            write(row, text[self.horizontal:])

    async def run(self, screen):
        screen.nodelay(True)
        with contextlib.suppress(curses.error):
            curses.curs_set(0)
        tasks = [asyncio.ensure_future(self.poll_status())]
        tasks.extend(
            asyncio.ensure_future(self.follow_output(name))
            for name, config in self.processes.items() if config.persistent
        )
        try:
            while True:
                page = self.draw(screen) or 1
                key = screen.getch()
                while key != -1:
                    if not self.handle_key(key, page):
                        return 0
                    key = screen.getch()
                await asyncio.sleep(0.1)
        finally:
            if self.operation is not None:
                tasks.append(self.operation)
            for task in tasks:
                task.cancel()
            if self.interrupted_run is not None:
                tasks.append(self.interrupted_run)
            await asyncio.gather(*tasks, return_exceptions=True)


async def run_tui(launcher):
    """Run the interactive dashboard and restore the terminal on exit."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise LauncherError("tui requires an interactive terminal")

    dashboard = _Dashboard(launcher)
    original_reporter = launcher.reporter
    root_logger = logging.getLogger()
    original_handlers = root_logger.handlers
    launcher.reporter = dashboard
    root_logger.handlers = [_DashboardLogHandler(dashboard)]

    # Keep curses active across awaits in the dashboard's own event loop.
    screen = None
    esc_delay = None
    try:
        screen = curses.initscr()
        curses.noecho()
        curses.cbreak()
        screen.keypad(True)
        if hasattr(curses, "get_escdelay"):
            esc_delay = curses.get_escdelay()
            curses.set_escdelay(25)
        return await dashboard.run(screen)
    except curses.error as exc:
        raise LauncherError("tui terminal error: {}".format(exc)) from exc
    finally:
        if screen is not None:
            if esc_delay is not None:
                with contextlib.suppress(curses.error):
                    curses.set_escdelay(esc_delay)
            with contextlib.suppress(curses.error):
                screen.keypad(False)
            with contextlib.suppress(curses.error):
                curses.echo()
            with contextlib.suppress(curses.error):
                curses.nocbreak()
            with contextlib.suppress(curses.error):
                curses.endwin()
        launcher.reporter = original_reporter
        root_logger.handlers = original_handlers
