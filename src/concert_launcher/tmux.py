"""Discover, classify, and control Concert Launcher tmux windows.

Window ownership is the central safety rule in this module. Launcher-created
windows are tagged, legacy wrapper windows remain recognized, and foreign or
ambiguous name collisions are never controlled.
"""

import asyncio
import logging
import shlex

from . import markers as markers_mod
from .errors import CommandError, ProcessError
from .remote import run_cmd

logger = logging.getLogger(__name__)

# New windows carry this tmux user option. WRAPPER_PATH recognizes windows
# created by older Concert Launcher versions before the option existed.
MANAGED_OPTION = "@concert_launcher_managed"
WRAPPER_PATH = "/tmp/concert_launcher_wrapper.bash"
WRAPPER_NAME = "concert_launcher_wrapper.bash"

# (window id, pane pid) of dead windows already given a SIGCHLD nudge (see
# list_windows): one nudge per window, not one per status poll
_nudged_panes = set()


async def list_windows(connection, session, logs_dir="/tmp", _nudged=False):
    """Return tmux windows keyed by name with ownership and lifecycle state."""
    # Request every field in one tab-delimited command. Tabs preserve an empty
    # live exit-status column, unlike ordinary whitespace splitting.
    list_command = (
        "tmux list-w -t {} -F "
        "'#{{session_name}}\t#{{window_name}}\t#{{window_id}}\t"
        "#{{pane_pid}}\t#{{pane_dead}}\texit=#{{pane_dead_status}}\t"
        "sig=#{{pane_dead_signal}}\tmanaged=#{{{}}}\t#{{pane_start_command}}'"
    ).format(shlex.quote(session), MANAGED_OPTION)

    # Everything is fetched with ONE remote command, i.e. one SSH channel per
    # poll however many windows exist: the tmux rows, then a line with tmux's
    # exit status, then the launcher marker files present in ``logs_dir`` with
    # their age in seconds, by the target's clock (no age if stat cannot tell).
    quoted_logs = shlex.quote(logs_dir)
    command = (
        "{list}; rc=$?; echo {rc}$rc; now=$(date +%s); "
        "for f in {d}/*.STARTING {d}/*.KILLING; do "
        '[ -f "$f" ] || continue; '
        'if m=$(stat -c %Y "$f" 2>/dev/null); then echo {marker}"$((now - m)) $f"; '
        'else echo {marker}"$f"; fi; done; true'
    ).format(list=list_command, rc=_RC_PREFIX, d=quoted_logs, marker=_MARKER_PREFIX)
    returncode, stdout, stderr = await run_cmd(
        connection, command, throw_on_failure=False
    )
    rows, tmux_rc, markers = _split_listing(stdout, logs_dir)
    if tmux_rc is None:
        # the command itself could not run: no sentinel was printed
        raise CommandError(command, returncode, stderr)
    if tmux_rc == 1:
        return {}
    if tmux_rc != 0:
        raise CommandError(list_command, tmux_rc, stderr)
    stdout = rows

    result = {}
    missed_exit = []
    for line in stdout.splitlines():
        # Limit splitting so a start command containing tabs remains one field.
        tokens = [token.strip() for token in line.split("\t", 8)]
        if (
            len(tokens) != 9
            or not tokens[5].startswith("exit=")
            or not tokens[6].startswith("sig=")
            or not tokens[7].startswith("managed=")
        ):
            logger.warning("ignoring unexpected tmux row: %r", line)
            continue

        (
            session_name,
            window,
            window_id,
            pid,
            dead,
            exit_field,
            signal_field,
            managed_field,
            start_command,
        ) = tokens
        if session_name != session:
            continue

        # Derive the stable process facts first, then layer ownership and marker
        # state on top. Marker files are checked only for windows we own.
        is_dead = dead == "1"
        dead_status = exit_field[len("exit="):]
        exitstatus = int(dead_status) if dead_status else (None if is_dead else 0)
        tagged = managed_field[len("managed="):] == "1"
        # the wrapper may live in a configured scripts dir, not only in /tmp
        legacy_managed = start_command.split(" ", 1)[0].endswith("/" + WRAPPER_NAME) \
            and start_command.startswith("/")
        managed = tagged or legacy_managed
        # dead with neither an exit status nor a signal: tmux has not reaped
        # the pane's process yet (see below)
        if managed and is_dead and not dead_status and not signal_field[len("sig="):] \
                and (window_id, pid) not in _nudged_panes:
            missed_exit.append((window_id, pid))
        run_pending = False
        kill_pending = False
        if managed:
            # a marker not refreshed for a while was left behind: ignored
            run_pending = (window + ".STARTING") in markers \
                and markers_mod.is_fresh(markers[window + ".STARTING"])
            kill_pending = (window + ".KILLING") in markers \
                and markers_mod.is_fresh(markers[window + ".KILLING"])

        entry = {
            "id": window_id,
            "window_ids": [window_id],
            "pid": int(pid),
            "dead": is_dead,
            "exitstatus": exitstatus,
            "managed": managed,
            "legacy_managed": legacy_managed and not tagged,
            "ambiguous": False,
            "run_pending": run_pending,
            "kill_pending": kill_pending,
        }

        # Tmux allows duplicate window names. Replace any duplicate with an
        # intentionally unusable record so later code cannot target by name.
        if window in result:
            previous = result[window]
            ids = list(previous.get("window_ids", [])) + [window_id]
            result[window] = {
                "id": None,
                "window_ids": ids,
                "pid": "-",
                "dead": False,
                "exitstatus": None,
                "managed": False,
                "legacy_managed": False,
                "ambiguous": True,
                "run_pending": False,
                "kill_pending": False,
            }
        else:
            result[window] = entry

    # tmux records a pane's exit status when it reaps the process on SIGCHLD.
    # It has been seen to miss that signal, leaving the process a zombie and
    # the window dead with no status, which would read as DEAD whatever the
    # real exit code. Sending the server SIGCHLD makes it reap and record it;
    # list once more, and only once, so a status that stays empty cannot loop.
    if missed_exit and not _nudged:
        _nudged_panes.update(missed_exit)
        logger.warning("tmux session %s has a dead window with no exit status: "
                       "asking the tmux server to reap it", session)
        await run_cmd(
            connection,
            "kill -CHLD $(tmux display -p -t {} '#{{pid}}')".format(shlex.quote(session)),
            throw_on_failure=False,
        )
        return await list_windows(connection, session, logs_dir, _nudged=True)
    return result


# Lines of the batched listing command that are not tmux rows.
_RC_PREFIX = "__concert_launcher_rc__="
_MARKER_PREFIX = "__concert_launcher_marker__ "


def _split_listing(stdout, logs_dir):
    """Split batched output into (tmux rows, tmux exit status, marker name -> age).

    A marker line is ``<prefix>[<age seconds> ]<path>``; age None when absent."""
    rows = []
    markers = {}
    tmux_rc = None
    for line in stdout.splitlines():
        if line.startswith(_RC_PREFIX):
            try:
                tmux_rc = int(line[len(_RC_PREFIX):])
            except ValueError:
                pass
        elif tmux_rc is not None and line.startswith(_MARKER_PREFIX):
            path = line[len(_MARKER_PREFIX):]
            age = None
            first, _, remainder = path.partition(" ")
            if remainder and first.lstrip("-").isdigit():
                age, path = int(first), remainder
            prefix = logs_dir.rstrip("/") + "/"
            name = path[len(prefix):] if path.startswith(prefix) else path.rsplit("/", 1)[-1]
            markers[name] = age
        elif tmux_rc is None:
            rows.append(line)
    return "\n".join(rows), tmux_rc, markers


# Ownership policy is expressed in one place so start, stop, monitoring, and
# status all agree on what constitutes a safe target.
def window_conflict_message(session, window, info):
    if info is None:
        return None
    target = "{}:{}".format(session, window)
    if info.get("ambiguous"):
        return (
            "ambiguous tmux target {!r}: multiple windows have that name"
        ).format(target)
    if not info.get("managed"):
        return "unmanaged tmux window {!r}".format(target)
    return None


def require_managed_window(session, window, info):
    """Return a managed window or refuse to control a foreign collision."""
    message = window_conflict_message(session, window, info)
    if message is not None:
        raise ProcessError("refusing to control {}".format(message))
    return info


async def has_window(connection, session, window):
    """Report whether tmux resolves the named session/window target."""
    target = "{}:{}".format(session, window)
    command = "tmux has-session -t {}".format(shlex.quote(target))
    returncode, _, stderr = await run_cmd(
        connection, command, throw_on_failure=False
    )
    if returncode == 0:
        return True
    if returncode == 1:
        return False
    if returncode == 127:
        raise CommandError(
            command,
            returncode,
            "tmux is not installed or is not available in PATH",
        )
    raise CommandError(command, returncode, stderr)


async def window_alive(connection, session, window, logs_dir="/tmp"):
    """Return true only for a unique, live, launcher-managed window."""
    windows = await list_windows(connection, session, logs_dir)
    info = windows.get(window)
    if info is None or info.get("ambiguous") or not info.get("managed"):
        return False
    return not info["dead"]


# Spawning is serialized because concurrent dependency branches may create the
# same tmux session at the same time.
_spawn_lock_value = None
_spawn_lock_loop = None


def _spawn_lock():
    global _spawn_lock_value, _spawn_lock_loop
    loop = asyncio.get_event_loop()
    if _spawn_lock_value is None or _spawn_lock_loop is not loop:
        _spawn_lock_value = asyncio.Lock()
        _spawn_lock_loop = loop
    return _spawn_lock_value


async def spawn_window(
    connection, session, window, cmd, scripts_dir="/tmp", logs_dir="/tmp"
):
    """Create or respawn one managed window under the global spawn lock."""
    async with _spawn_lock():
        return await _spawn_window(
            connection, session, window, cmd, scripts_dir, logs_dir
        )


async def _spawn_window(connection, session, window, cmd, scripts_dir, logs_dir):
    """Choose new session, new window, or safe managed respawn."""
    windows = await list_windows(connection, session, logs_dir)
    # wrapper invocation: script, process name, command, output/markers dir
    wrapper = "{}/{}".format(scripts_dir, WRAPPER_NAME)
    quoted_wrapper = shlex.quote(wrapper)
    quoted_logs = shlex.quote(logs_dir)
    quoted_cmd = shlex.quote(cmd)
    quoted_session = shlex.quote(session)
    quoted_window = shlex.quote(window)
    target = "{}:{}".format(session, window)
    quoted_target = shlex.quote(target)
    tag_command = "tmux set-option -w -t {} {} 1".format(
        quoted_target,
        MANAGED_OPTION,
    )

    # No windows means the session does not exist: create the session and apply
    # session-wide defaults before returning.
    if not windows:
        commands = [
            (
                "tmux new-session -d -s {s} -n {w} "
                "{x} {w} {c} {l}"
            ).format(x=quoted_wrapper, l=quoted_logs, s=quoted_session, w=quoted_window, c=quoted_cmd),
            tag_command,
            "tmux set -t {} aggressive-resize on".format(quoted_session),
            "tmux set -t {} mouse on".format(quoted_session),
            "tmux set -t {} remain-on-exit on".format(quoted_session),
            "tmux set -t {} history-limit 10000".format(quoted_session),
        ]
        await run_cmd(connection, " && ".join(commands))
    # An existing session without this name can safely accept a new window.
    elif window not in windows:
        commands = [
            (
                "tmux new-window -d -a -t {s} -n {w} "
                "{x} {w} {c} {l}"
            ).format(x=quoted_wrapper, l=quoted_logs, s=quoted_session, w=quoted_window, c=quoted_cmd),
            tag_command,
            "tmux set -t {target} aggressive-resize on".format(
                target=quoted_target
            ),
        ]
        await run_cmd(connection, " && ".join(commands))
    else:
        # A name collision is controllable only when ownership is proven. Live
        # managed windows are rejected; dead managed windows are respawned.
        info = require_managed_window(session, window, windows[window])
        if info["dead"]:
            await run_cmd(
                connection,
                (
                    "tmux respawn-window -t {target} "
                    "{x} {w} {c} {l} && {tag}"
                ).format(
                    x=quoted_wrapper,
                    l=quoted_logs,
                    target=quoted_target,
                    w=quoted_window,
                    c=quoted_cmd,
                    tag=tag_command,
                ),
            )
        else:
            raise CommandError(
                "tmux new-window",
                stderr="window {} exists and is not dead".format(window),
            )

    # Window-local defaults are applied after every creation or respawn path.
    await run_cmd(
        connection,
        (
            "tmux set -t {target} remain-on-exit on && "
            "tmux set -t {target} history-limit 10000"
        ).format(target=quoted_target),
    )


# Historical names kept for downstream imports.
tmux_ls = list_windows
tmux_has_session = has_window
tmux_session_alive = window_alive
tmux_spawn_new_session = spawn_window
