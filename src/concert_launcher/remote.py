import logging
import os
import shutil
from . import config
import asyncssh, asyncio

# logger
logger = logging.getLogger(__name__)

async def putfile(remote: asyncssh.SSHClientConnection, 
                  local_path: str, 
                  remote_path: str):
    
    if remote is None:
        shutil.copy(local_path, os.path.expanduser(remote_path))
    else:
        await run_cmd(None, f'scp {local_path} {remote._username}@{remote._host}:{remote_path}', 
                      interactive=False, throw_on_failure=True)


async def run_cmd(remote: asyncssh.SSHClientConnection, 
                  cmd: str, 
                  timeout=None, 
                  interactive=False, 
                  throw_on_failure=True):
    
    verbose = config.ConfigOptions.verbose

    if interactive:
        cmd_real = f"bash -ic '{cmd}'"
    else:
        cmd_real = cmd
    
    logger.info(f'running {cmd_real}')

    if remote is None:
        proc = await asyncio.create_subprocess_shell(cmd_real, 
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE)
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        stdout, stderr = stdout.decode(), stderr.decode()
        retcode = proc.returncode
    else:
        res = await remote.run(cmd_real, check=False, timeout=timeout)
        retcode = res.returncode
        stdout = res.stdout
        stderr = res.stderr

    logger.debug(f'{cmd} exitcode: {retcode}')

    logger.debug(f'{cmd} stdout: {stdout}')

    logger.debug(f'{cmd} stderr: {stderr}')

    if throw_on_failure and retcode != 0:
        raise RuntimeError(f'command {cmd} returned {retcode}')

    return retcode, stdout.strip(), stderr.strip()


async def watch_process(remote: asyncssh.SSHClientConnection, 
                        cmd: str, 
                        stdout_coro,
                        interactive=False, 
                        throw_on_failure=True):
    
    if remote is None: 
        proc = await asyncio.create_subprocess_shell(cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                stdin=asyncio.subprocess.PIPE)
        decode = True
    else:
        proc = await remote.create_process(cmd)
        decode = False
    
    while True:
        try:
            l = await proc.stdout.readline()
        except BaseException as e:
            print(f'exception ({e}) while running {cmd} -> skipping line')
            continue
            
        if decode:
            try:
                l = l.decode('ascii')
            except BaseException as e:
                print(f'exception ({e}) while decoding line from {cmd} -> skipping line')
                continue
        if len(l) == 0:
            return
        await stdout_coro(l)


async def tmux_ls(remote: asyncssh.SSHClientConnection, session: str, logs_dir='/tmp'):
    
    list_w_cmd = "tmux list-w -t %s -F '#{session_name} #{window_name} #{pane_pid} #{pane_dead} #{pane_dead_status}'" % session
    
    retcode, stdout, _ = await run_cmd(remote, list_w_cmd, throw_on_failure=False)
    
    if retcode == 1:
        return {}
    
    if retcode != 0:
        raise RuntimeError(f'tmux list-w returned unexpected exit code {retcode}')
    
    logger.info(f'tmux ls got stdout: {stdout}')
    
    ret = dict()

    for l in stdout.split('\n'):
        
        tokens = l.strip().split(' ')

        if len(tokens) == 4:
            tokens.append(0)
        
        sname, wname, pid, dead, dead_status = tokens
        
        if sname != session:
            continue

        ret[wname] = {
            'pid': int(pid),
            'dead': int(dead) == 1,
            'exitstatus': int(dead_status),
            'run_pending': (await run_cmd(remote, f'ls {logs_dir}/{wname}.STARTING', throw_on_failure=False))[0] == 0,
            'kill_pending': (await run_cmd(remote, f'ls {logs_dir}/{wname}.KILLING', throw_on_failure=False))[0] == 0,
        }

    logger.info(f'tmux ls returns: {ret}')

    return ret



async def tmux_has_session(remote: asyncssh.SSHClientConnection, session: str, window: str):

    retcode, _, _ = await run_cmd(remote, f'tmux has-session -t {session}:{window}', throw_on_failure=False)

    if retcode == 0:
        return True
    elif retcode == 1:
        return False
    elif retcode == 127:
        # Specific check for command not found (tmux likely not installed)
        err_msg = (f"Failed to run 'tmux': Command not found (exit code 127).\n"
                   f"  Please ensure 'tmux' is installed on the machine  \n"
                   f"  and that it's accessible in the environment's PATH where concert_launcher runs.\n"
                   f"  (Checking for session='{session}', window='{window}')")
        logger.error(err_msg) # Log the detailed error
        raise RuntimeError(err_msg)
    else:
        # Handle other unexpected tmux errors
        err_msg = (f"Command 'tmux has-session -t {session}:{window}' failed with unexpected exit code {retcode}.\n")
        logger.error(err_msg)
        raise RuntimeError(err_msg)


async def tmux_session_alive(remote: asyncssh.SSHClientConnection, session: str, window: str, logs_dir='/tmp'):

    if not await tmux_has_session(remote, session, window):

        return False

    lsdict = await tmux_ls(remote, session, logs_dir)

    return window in lsdict.keys() and not lsdict[window]['dead']



tmux_spawn_new_session_lock = asyncio.Lock()

async def tmux_spawn_new_session(remote: asyncssh.SSHClientConnection, session: str, window: str, cmd: str,
                                 scripts_dir='/tmp', logs_dir='/tmp'):

    async with tmux_spawn_new_session_lock:
        logger.debug(f'>>>>>>>>>>> BEGIN _tmux_spawn_new_session {session}:{window}')
        ret = await _tmux_spawn_new_session(remote, session, window, cmd, scripts_dir, logs_dir)
        logger.debug(f'<<<<<<<<<<< END   _tmux_spawn_new_session {session}:{window}')
        return ret


async def _tmux_spawn_new_session(remote: asyncssh.SSHClientConnection, session: str, window: str, cmd: str,
                                  scripts_dir, logs_dir):

    lsdict = await tmux_ls(remote, session, logs_dir)

    # per-process session grouped with the main one (same windows, own current window), used
    # by the monitoring session; prefixed so that it MUST NOT clash with other launchers' sessions
    proc_session = f'{session}_{window}'

    if len(lsdict) == 0:
        
        cmds = [
            f"tmux new-session -d -s {session} -n {window} {scripts_dir}/concert_launcher_wrapper.bash {window} '{cmd}' {logs_dir}",
            f"tmux new-session -d -t {session} -s {proc_session}",
            f"tmux set -t {session} aggressive-resize on",
            f"tmux set -t {session} mouse on",
            f"tmux set -t {session} remain-on-exit on",
            f"tmux set -t {session} history-limit 10000",
            f"tmux set -t {proc_session} mouse on",
            f"tmux set -t {proc_session} remain-on-exit on",
            f"tmux set -t {proc_session} history-limit 10000",
        ]
        
        cmd_union = ' && '.join(cmds)

        await run_cmd(remote, cmd_union)
        
    elif window not in lsdict.keys():
        
        cmds = [
            f"tmux new-session -d -t {session} -s {proc_session}",
            f"tmux set -t {proc_session} mouse on",
            f"tmux set -t {proc_session} remain-on-exit on",
            f"tmux set -t {proc_session} history-limit 10000",
            f"tmux new-window -d -a -t {proc_session} -n {window} {scripts_dir}/concert_launcher_wrapper.bash {window} '{cmd}' {logs_dir}",
            f"tmux set -t {proc_session} aggressive-resize on",
        ]

        cmd_union = ' && '.join(cmds)

        await run_cmd(remote, cmd_union)
        
    elif lsdict[window]['dead']:

        await run_cmd(remote, 
                f"tmux respawn-window -t {session}:{window} {scripts_dir}/concert_launcher_wrapper.bash {window} '{cmd}' {logs_dir}") 

    else:

        raise RuntimeError(f'window {window} exists and is not dead')

    cmds = [
        f"tmux set -t {session}:{window} remain-on-exit on",
        f"tmux set -t {session}:{window} history-limit 10000",
    ]
        
    cmd_union = ' && '.join(cmds)

    await run_cmd(remote, cmd_union)
    
