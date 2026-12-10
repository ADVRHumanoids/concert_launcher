"""Textual dashboard for launcher status, process controls, and live output."""

import asyncio
from collections import deque
from datetime import datetime
import logging
import re
import sys
import time
from urllib.parse import urlsplit, urlunsplit

from rich.highlighter import Highlighter
from rich.text import Text
from textual.app import App
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen, Screen
from textual.widgets import (
    DataTable, Footer, Log, OptionList, Static, TabbedContent, TabPane,
)
import yaml

from .errors import ConfigurationError, LauncherError
from .stop import _dependants


_LOG_HISTORY = 500
# a process counts as live while its last output is at most this many seconds old
_LIVE_SECONDS = 5
_ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_CONTROL_CHARS = dict.fromkeys((*range(32), *range(127, 160)))
# cycled through in configuration order: one per process name
_PROCESS_STYLES = (
    "bold cyan", "bold magenta", "bold green", "bold yellow", "bold blue",
    "bold bright_red", "bold bright_cyan", "bold bright_magenta",
    "bold bright_green", "bold bright_blue",
)
_PROCESS_PREFIX = re.compile(r"\[([^\]]*)\]")
_STATE_STYLES = {
    "RUNNING": "green",
    "STARTING": "yellow",
    "STOPPING": "yellow",
    "KILLING": "yellow",
    "ERROR": "bold red",
    "CONFLICT": "bold red",
    "UNAVAILABLE": "red",
    "STOPPED": "dim",
    "UNKNOWN": "dim",
}


def _plain(text):
    return _ANSI_ESCAPE.sub("", str(text)).expandtabs(4).translate(_CONTROL_CHARS)


def _config_label(source):
    """The config's path or URI as shown in the dashboard, without any password."""
    if not source:
        return "unknown"
    uri = urlsplit(source)
    if uri.scheme and uri.password is not None:
        netloc = "{}:***@{}".format(uri.username or "", uri.netloc.rpartition("@")[2])
        return urlunsplit(uri._replace(netloc=netloc))
    return source


def _definition(config):
    fields = {
        "cmd": config.pfield["cmd"],
        "machine": config.machine or "local",
        "container": config.docker,
        "dependencies": config.deps,
        "variants": config.pfield.get("variants", {}),
    }
    return yaml.safe_dump(fields, allow_unicode=True, sort_keys=False).splitlines()


class _ProcessHighlighter(Highlighter):
    """Colour each line's [process] prefix in the combined output."""

    def __init__(self, styles):
        self.styles = styles

    def highlight(self, text):
        match = _PROCESS_PREFIX.match(text.plain)
        if match and match.group(1) in self.styles:
            text.stylize(self.styles[match.group(1)], 0, match.end())


def _stop_targets(launcher, process):
    """Other processes a stop of ``process`` reaches, in the order stop.py visits them."""
    reached = []
    pending = [process]
    while pending:
        name = pending.pop(0)
        if name in reached or name not in launcher.cfg:
            continue
        reached.append(name)
        pending.extend(_dependants(launcher.cfg, name))
        config = launcher.cfg[name] or {}
        if not config.get("persistent", True):
            # a one-shot process stops its dependencies too
            pending.extend(config.get("depends", []))
    return reached[1:]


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

    @property
    def summary(self):
        if not self.selected:
            return "Configured defaults"
        return "{} selected".format(len(self.selected))

    @property
    def variants(self):
        return [choice for choice in self.choices if choice in self.selected]

    def label(self, choice):
        checked = "*" if choice in self.selected else " "
        marker = "({})" if choice in self.alternatives else "[{}]"
        return "{} {}  {}".format(
            marker.format(checked), choice, ", ".join(self.affected[choice]),
        )


class _Dashboard:
    """Dashboard state and background work, independent of the user interface."""

    def __init__(self, launcher, config_source=None):
        self.launcher = launcher
        self.config_label = _config_label(config_source)
        self.processes = {
            name: launcher.process(name) for name in launcher.cfg if name != "context"
        }
        self.names = list(self.processes)
        self.styles = {
            name: _PROCESS_STYLES[index % len(_PROCESS_STYLES)]
            for index, name in enumerate(self.names)
        }
        self.status = {}
        self.status_error = ""
        self.notice = ""
        self.diagnostic = ""
        # processes configured with show_ui: false start muted
        self.muted = {
            name for name, config in self.processes.items()
            if config.pfield.get("show_ui", True) is False
        }
        self.last_output = {}  # name -> monotonic time of its last live line
        self.last_output_at = {}  # name -> wall-clock time of that line, for display
        self.disconnected = set()
        self.logs = {name: deque(maxlen=_LOG_HISTORY) for name in self.names}
        self.sequence = 0
        # output view (a process name, or None for combined Output) -> last
        # sequence number cleared from it
        self.cleared = {}
        self.listeners = []
        self.tasks = []
        self.operation = None
        self.interrupted_run = None
        self.action = None

    @property
    def message(self):
        return self.status_error or self.notice or self.diagnostic

    def event(self, name, level, text):
        """Receive lifecycle events and the captured output of one-shot commands."""
        self.notice = "{}  {}".format(name, text)
        if not self.processes[name].persistent and text.startswith(("stdout | ", "stderr | ")):
            self.append_output(name, text, live=True)

    def append_output(self, name, text, live=False):
        if live:
            self.last_output[name] = time.monotonic()
            self.last_output_at[name] = datetime.now()
        self.sequence += 1
        row = (self.sequence, name, _plain(text))
        self.logs[name].append(row)
        for listener in list(self.listeners):
            listener(row)

    def output_rows(self, view):
        """Rows still shown in an output view: one process's, or all unmuted ones."""
        names = [view] if view is not None else [
            name for name in self.names if name not in self.muted
        ]
        floor = self.cleared.get(view, 0)
        return sorted(
            row for name in names for row in self.logs[name] if row[0] > floor
        )

    def clear_output(self, view):
        self.cleared[view] = self.sequence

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

    def start(self):
        self.tasks.append(asyncio.ensure_future(self.poll_status()))
        self.tasks.extend(
            asyncio.ensure_future(self.follow_output(name))
            for name, config in self.processes.items() if config.persistent
        )

    async def close(self):
        tasks = list(self.tasks)
        if self.operation is not None:
            tasks.append(self.operation)
        for task in tasks:
            task.cancel()
        if self.interrupted_run is not None:
            tasks.append(self.interrupted_run)
        await asyncio.gather(*tasks, return_exceptions=True)

    def choose_run(self, name):
        """Return a variant picker for the process, or start it when it has none."""
        try:
            picker = _RunPicker(name, self.processes)
        except ConfigurationError as exc:
            self.notice = "{}  Run failed: {}".format(name, exc)
            return None
        if not picker.choices:
            self.start_operation(name, "Run")
            return None
        return picker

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

    def toggle_mute(self, name):
        self.muted.symmetric_difference_update((name,))

    def is_live(self, name, now):
        return name in self.last_output and now - self.last_output[name] <= _LIVE_SECONDS

    def output_activity(self, name, state, now):
        if name in self.disconnected:
            activity = "disconnected"
        elif self.is_live(name, now):
            activity = "● live"
        elif name in self.last_output_at:
            # a fixed time rather than a ticking age: it changes only with new output
            at = self.last_output_at[name]
            same_day = at.date() == datetime.now().date()
            activity = at.strftime("%H:%M:%S" if same_day else "%b %d %H:%M")
        elif state in ("STARTING", "RUNNING"):
            activity = "waiting"
        else:
            activity = "—"
        if name in self.muted:
            activity += " · muted"
        return activity


class _OutputLog(Log):
    """Follow the output of one process, or of every unmuted process."""

    BINDINGS = [
        Binding("c", "clear_output", "Clear"),
        Binding("end", "follow", "Follow"),
    ]

    def __init__(self, dashboard, process=None, **kwargs):
        history = _LOG_HISTORY * (1 if process else max(len(dashboard.names), 1))
        super().__init__(max_lines=history, highlight=process is None, **kwargs)
        self.dashboard = dashboard
        self.process = process
        self.highlighter = _ProcessHighlighter(dashboard.styles)

    def format_row(self, row):
        _, name, line = row
        return line if self.process else "[{}] {}".format(name, line)

    def rebuild(self):
        self.clear()
        rows = self.dashboard.output_rows(self.process)
        self.write_lines([self.format_row(row) for row in rows], scroll_end=True)

    def receive(self, row):
        _, name, _ = row
        shown = name == self.process if self.process else name not in self.dashboard.muted
        if shown:
            self.write_line(self.format_row(row))

    def on_mount(self):
        self.rebuild()
        # Follow new output, also through layout changes (a view filled before
        # it is first sized, a resize, a tab switch), until the user scrolls
        # away; scrolling back to the bottom or End resumes following.
        self.anchor()
        self.dashboard.listeners.append(self.receive)

    def on_unmount(self):
        self.dashboard.listeners.remove(self.receive)

    def action_clear_output(self):
        self.dashboard.clear_output(self.process)
        self.clear()

    def action_follow(self):
        self.scroll_end(animate=False)


class _StatusTable(DataTable):
    BINDINGS = [
        Binding("r", "process('run')", "Run"),
        Binding("s", "process('stop')", "Stop"),
        Binding("k", "process('kill')", "Kill"),
        Binding("enter", "process('watch')", "Watch"),
        Binding("w", "process('watch')", "Watch", show=False),
        Binding("m", "process('mute')", "Mute"),
        Binding("i", "process('info')", "Info"),
        Binding("home", "select_row(0)", show=False),
        Binding("end", "select_row(-1)", show=False),
    ]
    _COLUMNS = (
        ("PROCESS", "process"), ("STATUS", "status"),
        ("MACHINE", "machine"), ("LAST OUTPUT", "activity"),
    )

    def __init__(self, dashboard, **kwargs):
        super().__init__(cursor_type="row", zebra_stripes=False, **kwargs)
        self.dashboard = dashboard

    def on_mount(self):
        for label, key in self._COLUMNS:
            self.add_column(label, key=key)
        for name in self.dashboard.names:
            config = self.dashboard.processes[name]
            label = Text(name, style=self.dashboard.styles[name])
            self.add_row(label, "", config.machine or "local", "", key=name)
        self.refresh_rows()

    @property
    def selected_name(self):
        if not self.dashboard.names:
            return None
        return self.dashboard.names[self.cursor_row]

    def refresh_rows(self):
        now = time.monotonic()
        for name in self.dashboard.names:
            state = self.dashboard.status.get(name, {}).get("state", "UNKNOWN")
            activity = self.dashboard.output_activity(name, state, now)
            self.update_cell(name, "status", Text(state, style=_STATE_STYLES.get(state, "")))
            if name in self.dashboard.disconnected:
                style = "red"
            elif self.dashboard.is_live(name, now):
                style = "green"
            else:
                style = "dim"
            self.update_cell(name, "activity", Text(activity, style=style))

    async def _on_click(self, event):
        # the first click moves the cursor to the row; the second watches it
        await super()._on_click(event)
        if event.chain == 2 and event.style.meta.get("row", -1) >= 0:
            self.action_process("watch")

    def action_select_row(self, row):
        if self.row_count:
            self.move_cursor(row=row % self.row_count)

    def action_process(self, action):
        name = self.selected_name
        if name is not None:
            self.app.process_action(name, action)


class _DetailScreen(Screen):
    """One process's live output or its definition, over the main view."""

    BINDINGS = [Binding("escape", "app.pop_screen", "Back")]

    def __init__(self, title, body):
        super().__init__()
        self.title_text = title
        self.body = body

    def compose(self):
        yield Static(self.title_text, classes="title")
        yield self.body
        yield Footer()

    def on_mount(self):
        self.body.focus()


class _WatchScreen(_DetailScreen):
    """One process's live output, with its state and the controls that change it."""

    BINDINGS = [
        Binding("r", "process('run')", "Run"),
        Binding("s", "process('stop')", "Stop"),
        Binding("k", "process('kill')", "Kill"),
    ]

    def __init__(self, dashboard, name):
        super().__init__("", _OutputLog(dashboard, process=name))
        self.dashboard = dashboard
        self.process = name

    def compose(self):
        yield Static(classes="title", id="watch-title")
        yield self.body
        yield Static(id="watch-message")
        yield Footer()

    def on_mount(self):
        super().on_mount()
        self.refresh_state()
        self.set_interval(0.5, self.refresh_state)

    def refresh_state(self):
        name = self.process
        state = self.dashboard.status.get(name, {}).get("state", "UNKNOWN")
        title = Text("{} output   ".format(name))
        title.append(state, style=_STATE_STYLES.get(state, ""))
        title.append("   " + self.dashboard.output_activity(name, state, time.monotonic()))
        self.query_one("#watch-title", Static).update(title)
        self.query_one("#watch-message", Static).update(Text(self.dashboard.message))

    def action_process(self, action):
        self.app.process_action(self.process, action)
        self.refresh_state()


class _ConfirmScreen(ModalScreen):
    """Ask before stopping; dismiss with True to go ahead."""

    BINDINGS = [
        Binding("y", "answer(True)", "Yes"),
        Binding("n", "answer(False)", "No"),
        Binding("escape", "answer(False)", "Cancel"),
    ]

    def __init__(self, question, detail):
        super().__init__()
        self.question = question
        self.detail = detail

    def compose(self):
        with Vertical(id="confirm"):
            yield Static(self.question, classes="title")
            yield Static(self.detail, id="detail")
            yield Static("y Yes   n No", id="answers")

    def action_answer(self, answer):
        self.dismiss(answer)


class _RunScreen(ModalScreen):
    """Choose variants, then dismiss with them (or with None to cancel)."""

    BINDINGS = [
        Binding("space", "toggle", "Toggle"),
        Binding("enter", "run", "Run", priority=True),
        Binding("escape", "cancel", "Cancel"),
    ]

    def __init__(self, picker):
        super().__init__()
        self.picker = picker

    def compose(self):
        with Vertical(id="picker"):
            yield Static("Run with variants   {}".format(self.picker.process), classes="title")
            yield Static(self.picker.summary, id="summary")
            yield OptionList(*map(self.picker.label, self.picker.choices))
            yield Footer()

    def action_toggle(self, index=None):
        options = self.query_one(OptionList)
        index = options.highlighted if index is None else index
        if index is None:
            return
        self.picker.toggle(self.picker.choices[index])
        for position, choice in enumerate(self.picker.choices):
            options.replace_option_prompt_at_index(position, self.picker.label(choice))
        self.query_one("#summary", Static).update(self.picker.summary)

    def on_option_list_option_selected(self, event):
        # a click; Enter runs instead (priority binding)
        self.action_toggle(event.option_index)

    def action_run(self):
        self.dismiss(self.picker.variants)

    def action_cancel(self):
        self.dismiss(None)


class _DashboardApp(App):
    CSS = """
    .title { background: $primary; color: $text; padding: 0 1; }
    #config { height: 1; color: $text-muted; padding: 0 1; }
    #message, #watch-message { height: 1; color: $text-muted; padding: 0 1; }
    _StatusTable { height: 1fr; }
    _RunScreen, _ConfirmScreen { align: center middle; }
    #confirm { width: 70%; height: auto; border: round $warning; background: $surface; }
    #detail { padding: 1 1 0 1; }
    #answers { padding: 1 1 0 1; color: $text-muted; }
    #picker { width: 90%; height: 80%; border: round $primary; background: $surface; }
    #summary { color: $text-muted; padding: 0 1; }
    OptionList { height: 1fr; }
    """
    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("tab", "toggle_tab", "Switch", priority=True),
        Binding("1", "show_tab('status')", "Status", show=False),
        Binding("2", "show_tab('output')", "Output", show=False),
    ]

    def __init__(self, dashboard):
        super().__init__()
        self.dashboard = dashboard
        self.title = "concert_launcher"
        # Held directly: a query searches the active screen, which may be a
        # watch, a dialog, or (around startup and exit) not the main view at all.
        self.tabs = TabbedContent(initial="status")
        self.table = _StatusTable(dashboard)
        self.message = Static(id="message")
        self.combined = _OutputLog(dashboard, id="combined")

    def compose(self):
        with self.tabs:
            with TabPane("Status", id="status"):
                yield Static(
                    Text("Config: {}".format(self.dashboard.config_label)), id="config",
                )
                yield self.table
                yield self.message
            with TabPane("Output", id="output"):
                yield self.combined
        yield Footer()

    def on_mount(self):
        self.dashboard.start()
        self.set_interval(0.5, self.refresh_status)
        self.table.focus()

    def refresh_status(self):
        if not (self.table.is_mounted and self.message.is_mounted):
            return
        self.table.refresh_rows()
        self.message.update(Text(self.dashboard.message))

    def on_tabbed_content_tab_activated(self, event):
        (self.table if event.pane.id == "status" else self.combined).focus()

    def action_show_tab(self, tab):
        while len(self.screen_stack) > 1:
            self.pop_screen()
        self.tabs.active = tab

    def action_toggle_tab(self):
        if len(self.screen_stack) > 1:
            self.action_show_tab("status")
            return
        self.action_show_tab("output" if self.tabs.active == "status" else "status")

    def process_action(self, name, action):
        dashboard = self.dashboard
        if action == "run":
            picker = dashboard.choose_run(name)
            if picker is not None:
                self.push_screen(_RunScreen(picker), lambda variants: self.run_variants(
                    picker.process, variants,
                ))
        elif action in ("stop", "kill"):
            self.confirm_stop(name, action.capitalize())
        elif action == "watch":
            self.push_screen(_WatchScreen(dashboard, name))
        elif action == "info":
            body = Log()
            body.write_lines(_definition(dashboard.processes[name]))
            self.push_screen(_DetailScreen("{} definition".format(name), body))
        elif action == "mute":
            dashboard.toggle_mute(name)
            self.combined.rebuild()
        self.refresh_status()

    def confirm_stop(self, name, action):
        verb = "Stop" if action == "Stop" else "Force-stop"
        others = _stop_targets(self.dashboard.launcher, name)
        detail = "Also stops: {}".format(", ".join(others)) if others \
            else "No other process is affected."
        if action == "Kill":
            detail += "\nSkips the initial SIGINT."

        def answered(confirmed):
            if confirmed:
                self.dashboard.start_operation(name, action)
                self.refresh_status()

        self.push_screen(_ConfirmScreen("{} {}?".format(verb, name), detail), answered)

    def run_variants(self, process, variants):
        if variants is not None:
            self.dashboard.start_operation(process, "Run", variants)


async def run_tui(launcher, config_source=None):
    """Run the interactive dashboard, restoring the launcher's reporting on exit."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise LauncherError("tui requires an interactive terminal")

    dashboard = _Dashboard(launcher, config_source)
    original_reporter = launcher.reporter
    root_logger = logging.getLogger()
    original_handlers = root_logger.handlers
    launcher.reporter = dashboard
    root_logger.handlers = [_DashboardLogHandler(dashboard)]
    try:
        # Run in the launcher's own event loop: its SSH connections belong to it.
        app = _DashboardApp(dashboard)
        await app.run_async()
        return app.return_code or 0
    finally:
        await dashboard.close()
        launcher.reporter = original_reporter
        root_logger.handlers = original_handlers
