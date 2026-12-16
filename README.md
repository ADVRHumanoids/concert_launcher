# Concert Launcher

Concert Launcher starts and supervises dependency graphs of processes locally,
over SSH, or inside Docker containers. Processes run in `tmux`, so they remain
alive after the launching shell or SSH connection exits.

## Highlights

- YAML process graphs with dependencies, parameters, and variants
- Exclusive resources: processes which must not run together refuse to start
- Local, SSH, and Docker execution
- Start, stop, status, process-tree, and output-watch commands
- Readable terminal progress and aligned status tables
- A reusable asyncio API with typed, recoverable SSH errors

## Installation

```bash
pip install -e .
```

Both local and remote target machines need `tmux`. SSH authentication is handled
by AsyncSSH and normally uses the same keys and agent as OpenSSH.

## Runnable examples

[`examples/docker`](examples/docker) provides a two-host Docker laboratory based
on the integration-test architecture. It includes an annotated configuration,
a colored CLI walkthrough, an ANSI-free asyncio API example, and an SSH recovery
example using controllable proxies.

```bash
./examples/docker/prepare.sh
./examples/docker/run.sh cli
./examples/docker/run.sh api
./examples/docker/run.sh recovery
```

## Configuration

```yaml
context:
  session: robot
  scripts_dir: /tmp   # optional: launcher helper scripts on each machine (default /tmp)
  logs_dir: /tmp      # optional: process output and marker files on each machine (default /tmp)
  params:
    robot_name: centauro

robot_state:
  cmd: robot_state_publisher --robot {robot_name}
  machine: operator@robot-pc
  ready_check: pgrep -f robot_state_publisher

controller:
  cmd: controller --mode position
  machine: operator@robot-pc
  depends: [robot_state]
  variants:
    debug:
      cmd: "{cmd} --verbose"
    mode:
      - position:
          params: {control_mode: position}
      - torque:
          params: {control_mode: torque}
```

`machine` can be omitted or set to `local`. Remote machines use the
`user@host` form.

Set `show_ui: false` on a process to mute it in the
[dashboard](#interactive-dashboard)'s combined Output when the dashboard
opens. **m** still unmutes it.

Pass a local YAML path or an SFTP URI to `--config` (`-c`), or set
`CONCERT_LAUNCHER_DEFAULT_CONFIG` to either form. With no override, the CLI
looks for `launcher.yaml` in the current directory.

```bash
concert_launcher status -c 'sftp://operator@robot-pc/etc/concert/launcher.yaml'
concert_launcher run controller -c 'sftp://operator@robot-pc:2222/etc/concert/launcher.yaml' --refresh-config
```

Use an absolute remote path and percent-encode reserved characters in file
names, such as `%20` for a space. `ssh://` is accepted as an alias and also
uses SFTP. Config reads use the launcher's SSH authentication and host-key
settings, including `CONCERT_LAUNCHER_SSH_KEY` and
`CONCERT_LAUNCHER_KNOWN_HOSTS` when set. The config host supplies the YAML.
Each process still runs on the `machine` specified in that YAML.

The CLI caches remote YAML for 60 seconds under
`${XDG_CACHE_HOME:-$HOME/.cache}/concert_launcher/configs`. A fresh entry can
be used while the config server is offline. After expiry the CLI must fetch
the file successfully. `--refresh-config` evicts the selected remote entry and
fetches it immediately. Local files are read on every invocation.

### Resources

Processes which must not run at the same time, such as two controllers of the
same arm, list a resource they use. A resource is held by at most one running
process:

```yaml
context:
  session: robot
  resources:              # optional: descriptions, for user interfaces
    arm_control: Sends commands to the arm joints

controller:
  cmd: controller --mode position
  depends: [robot_state]
  resources: [arm_control]

teleop:
  cmd: teleop_arm
  resources: [arm_control]
```

`run` refuses to start a process when another one holds a resource that the
process, or any dependency the run would start, needs:

```text
concert_launcher: cannot start controller: arm_control is held by teleop
Stop the holder, or run with --force to start anyway.
```

A process holds its resources unless it is stopped or dead: starting,
stopping, and unreachable processes count as holders, since they may still
drive the hardware. `--force` (`force=True` in the API) skips the check and
stops nothing; both processes then use the resource. One-shot processes are
checked before they run. A process and one of its dependencies cannot use the
same resource: starting it fails as a configuration error, even with
`--force`. `Launcher.blockers(process)` returns what blocks a start without
starting anything.

## CLI

```bash
concert_launcher run controller
concert_launcher run controller --watch
concert_launcher run controller --variants debug torque
concert_launcher run controller --params robot_name:=kyon
concert_launcher run controller --ssh-retries 2
concert_launcher status
concert_launcher status --watch
concert_launcher watch controller
concert_launcher kill controller
concert_launcher kill --all
concert_launcher tui
```

`kill` sends SIGINT and escalates every 5 s while the process is still alive:
to SIGQUIT, then to SIGKILL (for every process of the window's session but the
launcher wrapper, which records the exit status). A process still alive 5 s
after SIGKILL fails the stop with an error instead of waiting for ever.
Killed processes report exit status 137.

While a start or stop is in progress, status shows STARTING or STOPPING by way
of a marker file (`<logs_dir>/<process>.STARTING` / `.KILLING`). The operation
refreshes its marker every 5 s, and status ignores a marker older than 15 s: one
left behind by an interrupted operation (launcher killed, connection lost)
stops affecting status within 15 s.

Status output is grouped into stable columns and explicitly marks unavailable
hosts instead of silently omitting them.

`run --watch` streams the requested persistent process during its readiness
checks and returns its exit status after it exits. Dependencies still need to
be ready before the requested process starts.

### Interactive dashboard

The dashboard is built with [Textual](https://textual.textualize.io), an
optional dependency (Python 3.9 or newer):

```bash
pip install 'concert_launcher[tui]'
```

Run `concert_launcher tui` in a terminal. It accepts the same `--config`
and `--refresh-config` options as the other commands. Use **Tab** to switch
between Status and Output, **1** or **2** to jump directly to either tab,
and **q** to quit.

Status shows each process's name, lifecycle status, machine, and output
activity. **Last output** shows `● live` while a process has printed within the
last 5 seconds, and otherwise the time of its last line (with the date when it
was not today). It shows `waiting` when a starting or running process has yet
to emit a line and `disconnected` when its output stream drops. Only new
process output counts, not the history replayed when the dashboard opens.
Muted processes show `muted` alongside their activity. Use the arrow keys, **Home**, and **End** to
select a process. The footer lists the keys available in the current view.
The config file path (or SFTP URI) the dashboard was opened with appears above
the table. Processes with `show_ui: false` start muted.

| Key | Action |
| --- | --- |
| `r` | Run the selected process and its dependencies, with a variant picker when choices are available |
| `s` | Stop the selected process and its dependants gracefully |
| `k` | Force-stop the selected process and its dependants, skipping the initial SIGINT |
| `Enter`, `w` | Watch the selected process's live output, with its state and `r`, `s`, `k` (double-clicking a row does the same) |
| `m` | Toggle whether the selected process appears in combined Output |
| `i` | Inspect the command, machine, container, dependencies, and variant definitions |

A watch shows the process's state and output activity above its output, and
the outcome of the latest run or stop below it. **r**, **s**, and **k** work
there as in Status.

Stop and force-stop ask for confirmation first, listing every other process
the stop also reaches. Press **y** to go ahead, or **n** or **Esc** to cancel.

The Run picker lists variants from the selected process and its dependencies.
Use the arrow keys to move and **Space** to toggle a choice. Options in the
same group are mutually exclusive. Each row lists the processes it affects,
and shared variant names apply across the dependency graph just as they do with
`run --variants`. Press **Enter** to run with the current choices, or **Esc**
to cancel. An empty selection uses the configured defaults.

Output combines recent lines from all unmuted processes and prefixes each line
with its process name. Muting hides that process's lines from the combined view
while its individual watch stays available. Use the arrow keys or **Page Up**
and **Page Down** to scroll. Output and watch views follow new lines until you
scroll up; scroll back to the bottom or press **End** to resume following. Press
**Esc** to return from a watch or definition to Status. Press **c** to clear the
current Output or watch view: only lines received afterwards appear there, while
the other views keep their history.

## Asyncio API

```python
import yaml
from concert_launcher import Launcher

with open("launcher.yaml") as stream:
    config = yaml.safe_load(stream)

launcher = Launcher(config)

try:
    await launcher.execute_process(
        "controller",
        variants=["debug"],
        params={"robot_name": "kyon"},
    )
finally:
    await launcher.close()
```

The class API does not terminate the Python interpreter. For example,
`wait_process()` returns the remote process exit status instead of calling
`exit()`.

## Recovering from SSH failures

AsyncSSH and socket transport errors are normalized into
`RemoteConnectionError`. The exception identifies the affected machine, keeps
the original exception in `cause`, and has `retryable = True`.

### Recover explicitly

```python
from concert_launcher import RemoteConnectionError

try:
    await launcher.execute_process("controller")
except RemoteConnectionError as error:
    # Drops the stale cached connection and verifies a fresh connection.
    await launcher.recover(error)
    await launcher.execute_process("controller")
```

### Retry automatically

```python
await launcher.execute_with_recovery(
    "controller",
    retries=3,
    retry_delay=2.0,
)
```

A failed SSH connection is never cached, and a closed cached connection is
replaced on the next operation. Concert Launcher never treats a failed remote
connection as local execution.

For status dashboards which should continue when one host is offline:

```python
status = await launcher.status(
    print_to_stdout=False,
    raise_on_unavailable=False,
)
```

Unavailable processes are returned with `state == "UNAVAILABLE"` and an
`error` field. The default library behavior is to raise
`RemoteConnectionError`, making recovery explicit.

## Event callback

```python
async def on_event(process, message):
    print(process, message)

await launcher.execute_process("controller", notify_event=on_event)
```

The callback receives the process name and a lifecycle message. This signature
is retained for compatibility with the existing function API.

## Backward compatibility

Existing imports continue to work:

```python
from concert_launcher import executor

await executor.execute_process("controller", config)
await executor.status(None, config)
```

New integrations should prefer `Launcher`, which owns connection recovery and
lifetime explicitly.
