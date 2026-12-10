# Concert Launcher

Concert Launcher starts and supervises dependency graphs of processes locally,
over SSH, or inside Docker containers. Processes run in `tmux`, so they remain
alive after the launching shell or SSH connection exits.

## Highlights

- YAML process graphs with dependencies, parameters, and variants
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

Run `concert_launcher tui` in a terminal. It accepts the same `--config`
and `--refresh-config` options as the other commands. Use **Tab** to switch
between Status and Output, **1** or **2** to jump directly to either tab,
and **q** to quit.

Status shows each process's name, lifecycle status, machine, and time since
its last live output. **Last output** shows `waiting` when a starting or
running process has yet to emit a line and `disconnected` when its output
stream drops. Only new process output updates the timer. Muted processes show
`muted` alongside their activity. Use the arrow keys to select a process.

| Key | Action |
| --- | --- |
| `r` | Run the selected process and its dependencies, with a variant picker when choices are available |
| `s` | Stop the selected process and its dependants gracefully |
| `k` | Force-stop the selected process and its dependants, skipping the initial SIGINT |
| `w` | Watch the selected process's live output |
| `m` | Toggle whether the selected process appears in combined Output |
| `i` | Inspect the command, machine, container, dependencies, and variant definitions |

The Run picker lists variants from the selected process and its dependencies.
Use the arrow keys to move and **Space** to toggle a choice. Options in the
same group are mutually exclusive. Each row lists the processes it affects,
and shared variant names apply across the dependency graph just as they do with
`run --variants`. Press **Enter** to run with the current choices, or **Esc**
to cancel. An empty selection uses the configured defaults.

Output combines recent lines from all unmuted processes and prefixes each line
with its process name. Muting hides that process's lines from the combined view
while its individual watch stays available. Use the arrow keys or **Page Up**
and **Page Down** to scroll, **End** to resume following the newest output, and
**Esc** to return from a watch or definition to Status.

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
