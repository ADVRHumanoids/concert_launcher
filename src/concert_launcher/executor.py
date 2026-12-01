from typing import List, Dict
import os
import hashlib
import logging
import time
from concert_launcher import print_utils, config, remote
import asyncssh
import asyncio

logger = logging.getLogger(__name__)

# dict holding ssh connections (to avoid repeating them)
connection_map : Dict[str, asyncssh.SSHClientConnection] = dict()
connection_map_lock = asyncio.Lock()

# pending procs = processes that are being started
run_pending_proc = set()
kill_pending_proc = set()

# completed procs = processes that were successfully started
run_completed_proc = set()
run_completed_proc_cond = asyncio.Condition()
kill_completed_proc = set()
kill_completed_proc_cond = asyncio.Condition()



class Variant:

    def __init__(self, name: str, cfg: dict):
        
        self.name = name
        
        vfield = cfg[name]

        self.choices = []

        self.params = {}

        self.cmd = {}

        if isinstance(vfield, list):
            for v in vfield:
                self.choices.append(list(v.keys())[0])
            for i, c in enumerate(self.choices):
                self.params[c] = vfield[i][c].get('params', {})
                self.cmd[c] = vfield[i][c].get('cmd', None)
        else:
            self.choices = [name]
            self.params[name] = vfield.get('params', {})
            self.cmd[name] = vfield.get('cmd', None)
                    
        logger.debug(f'variant with name {name}')
        logger.debug(f'        with choices {self.choices}')
        logger.debug(f'        with params {self.params}')
        logger.debug(f'        with cmd {self.cmd}')


class ConfigParser:
    
    def __init__(self, process, cfg, notify_ev_callback=None, level=0) -> None:

        # master cfg
        self.cfg = cfg
        
        # print with intentation to reflect dependency tree
        self.print_fn = print_utils.ProgressReporter.get_print_fn(process, level)
        self.notify_ev_callback = notify_ev_callback
        
        # not used atm
        self.verbose = config.ConfigOptions.verbose
        
        # parse config
        pfield = cfg[process]
        self.pfield = pfield

        # cmd needs calling parse_cmd()
        self.cmd = None 
        
        # parse remote machine (none = local machine)
        self.machine = pfield.get('machine', None)

        if self.machine == 'local':
            self.machine = None

        # parse docker
        self.docker = pfield.get('docker', None)
        
        # cmd that returns 0 if proc is ready
        self.ready_check = pfield.get('ready_check', None)
        
        # not persistent means one shot command (does not stay alive)
        self.persistent = pfield.get('persistent', True)
        
        # session name for this proc (used to group procs into tmux sessions)
        self.session = pfield.get('session', cfg['context']['session'])

        # remote dirs for the launcher scripts, and for the process output and marker files
        self.scripts_dir = cfg['context'].get('scripts_dir', '/tmp')
        self.logs_dir = cfg['context'].get('logs_dir', '/tmp')
        
        # list of dependencies
        self.deps = pfield.get('depends', [])

        # parse variants
        self.variants = []
        
        if 'variants' in pfield.keys():
            for v in pfield['variants'].keys():
                var = Variant(v, pfield['variants'])
                self.variants.append(var)

        # save name
        self.name = process

        # force sigquit
        self.force_sigquit = pfield.get('force_sigquit', False)


    async def print(self, text, **kwargs):
        if self.notify_ev_callback is not None:
            await self.notify_ev_callback(self.name, text)
        self.print_fn(text)


    async def notify_state(self, state):
        if self.notify_ev_callback is not None:
            await self.notify_ev_callback(self.name, f'state is {state}')


    def parse_cmd(self, user_params, user_variants):

        # start with global params + user params
        params = self.cfg['context'].get('params', {})
        params = dict(params)
        params.update(**user_params)
            
        # parse variants to update cmd and params
        cmd = self.pfield['cmd']

        for v in self.variants:
            v : Variant = v
            for vuser in user_variants:
                if vuser not in v.choices:
                    continue
                if v.cmd[vuser] is not None:
                    cmd = v.cmd[vuser].replace('{cmd}', cmd)
                params.update(**v.params[vuser])

        # parse params
        try:
            self.cmd = cmd.format(**params)
        except KeyError as e:
            logger.error(f'{e}: specify missing params inside cfg.context.params or with --params key:=value')
            raise e

        # escape bash special chars
        self.cmd = self.cmd.replace('$', '\\$')
        self.cmd = self.cmd.replace('"', '\\"')

        # add docker
        if self.docker is not None:
            self.cmd = f'docker exec -it {self.docker} bash -ic \\"{self.cmd}\\"'
            if self.ready_check is not None:
                self.ready_check = f'docker exec -it {self.docker} bash -ic "{self.ready_check}"'


    async def connect(self):
        
        async with connection_map_lock:

            if self.machine is None:
                self.ssh = None
                await self._upload_resources()
                return True

            # a failed or closed connection is opened again: the remote may have been
            # unreachable (still booting) or rebooted since
            conn = connection_map.get(self.machine)
            if conn is None or conn.is_closed():
                connection_map.pop(self.machine, None)
                await self.print(f'opening ssh connection to remote {self.machine}')
                conn = await self._connect()
                if conn is None:
                    self.ssh = None
                    return False
                self.ssh = conn
                await self._upload_resources()
                connection_map[self.machine] = conn

            self.ssh = conn
            return True


    async def _connect(self):
        
        user, host = self.machine.split('@')
        conn = None

        try:
            logger.info(f'waiting for ssh connection to {self.machine}')
            # keepalive: a remote that reboots under an idle connection (e.g. tail -f) is
            # detected and the connection closed; connect_timeout bounds the time the
            # connection lock is held for an unreachable remote
            conn = await asyncssh.connect(host=host, username=user, request_pty='force',
                                          keepalive_interval=5, keepalive_count_max=3,
                                          connect_timeout=10)
            logger.info(f'created ssh connection to {self.machine}')
        except asyncssh.ChannelOpenError as ex:
            logging.error(f'asyncssh.ChannelOpenError: failed to connect to {self.machine} ({ex.reason})')
        except BaseException as ex:
            logging.error(f'{ex.__class__}: failed to connect to {self.machine} ({ex})')

        return conn 
    

    async def _upload_resources(self):

        if self.machine is None:
            user, host = 'local_user', 'local_host'
        else:
            user, host = self.machine.split('@')
        
        resource_files = [
            "concert_launcher_wrapper.bash",
            "concert_launcher_print_ps_tree.py"
        ]
        
        await remote.run_cmd(self.ssh, f'mkdir -p {self.scripts_dir} {self.logs_dir}')

        # upload a resource when missing or different: a stale copy MUST NOT be used
        for rf in resource_files:
            local_path = os.path.join(os.path.dirname(__file__), 'resources', rf)
            with open(local_path, 'rb') as f:
                local_md5 = hashlib.md5(f.read()).hexdigest()
            ret, stdout, _ = await remote.run_cmd(self.ssh, f'md5sum {self.scripts_dir}/{rf}', throw_on_failure=False)
            if ret == 0 and stdout.split()[0] == local_md5:
                continue
            logging.info(f'uploading {rf} to {self.scripts_dir} in {user}@{host}')
            await remote.putfile(self.ssh, local_path, self.scripts_dir)


async def execute_process(process, cfg, params={}, variants=[], notify_event=None, level=0):

    # parse config
    e = ConfigParser(process=process, cfg=cfg, level=level, notify_ev_callback=notify_event)

    # finalization fn
    async def notify_completed(process, ssh):

        # notify completion
        async with run_completed_proc_cond:
            run_completed_proc.add(process)
            run_completed_proc_cond.notify_all()
        
        # remove marker file
        await remote.run_cmd(ssh, f'rm -f {e.logs_dir}/{process}.STARTING')
    
    # actual execution
    try:

        # connect ssh
        if not await e.connect():
            raise RuntimeError(f'failed to connect to {e.machine}')

        # shorthand
        ssh = e.ssh

        return await _execute_process(process, cfg, e, params, variants, notify_event, level)

    except BaseException:

        raise

    finally:

        await notify_completed(process, e.ssh)

    
async def _execute_process(process: str, 
                           cfg,
                           config_parser: ConfigParser, 
                           params, 
                           variants, 
                           notify_event, 
                           level):

    # shothands
    e = config_parser
    ssh = e.ssh

    # clear proc cache
    if level == 0:
        run_completed_proc.clear()
        run_pending_proc.clear()
    
    # await for process completion if pending
    # i.e. the process was already started as a dependency of another
    await e.notify_state(state='WaitingDependencies')

    if process in run_pending_proc:
        
        logging.info(f'process {process} pending; waiting for completion..')
        
        def is_completed():
            return process in run_completed_proc
        
        async with run_completed_proc_cond:
            await run_completed_proc_cond.wait_for(is_completed)

        return
    
    # add to pending
    run_pending_proc.add(process)

    # create marker file
    # note: this will be removed by the caller function (finally block)
    await remote.run_cmd(ssh, f'touch {e.logs_dir}/{process}.STARTING')

    # process dependencies
    dep_coro_list = []

    for dep in e.deps:
        await e.print(f'depends on {dep}')
        dep_coro_list.append(execute_process(dep, cfg, params, variants, notify_event, level+1))

    if len(dep_coro_list) > 0:
        logger.info('waiting for dependencies..')
        await asyncio.gather(*dep_coro_list)
        logger.info('..ok')

    # non-persistent processes are just one shot commands
    if not e.persistent:
    
        await e.print(f'running command')
        
        # parse cmdline
        e.parse_cmd(params, variants)
        
        # run
        exitcode, stdout, stderr = await remote.run_cmd(ssh, e.cmd, 
                                                        interactive=True, 
                                                        throw_on_failure=False)
        # print stdout
        for l in stdout.split('\n'):
            await e.print(f'[stdout] {l}')
        
        # handle exit code
        if exitcode != 0:
            await e.print(f'failed (exit code {exitcode})')
        else:
            await e.print(f'success')
        
        return exitcode == 0

    # parse cmdline
    e.parse_cmd(params, variants)
        
    # check already running
    session_exists = await remote.tmux_session_alive(ssh, e.session, process, e.logs_dir)
    
    if session_exists:
        await e.print(f'exists')
    else:
        await e.print(f'running process..')
    
        
            
        # run
        await remote.tmux_spawn_new_session(ssh, e.session, process, e.cmd, e.scripts_dir, e.logs_dir)
        await e.print('..done')

    # ready check
    if e.ready_check is not None:

        while True:
            
            t0 = time.time()

            await e.print('checking for readiness')
            await e.notify_state(state='WaitingReady')

            retcode, _, _ = await remote.run_cmd(ssh, e.ready_check, interactive=False, throw_on_failure=False)

            if not await remote.tmux_session_alive(ssh, e.session, process, e.logs_dir):
                raise RuntimeError(f'process {e.session}:{process} no longer exists')
            
            if retcode == 0:
                logger.info(f'ready check for process {process} returned 0')
                break

            to_sleep = 0.666 - (time.time() - t0)  # at least 1 sec
            
            await asyncio.sleep(to_sleep)
    
    # post_execute


    await e.print(f'ready')
    await e.notify_state(state='Ready')
    return True


async def kill(process, cfg, level=0, graceful=True, notify_event=None):
    
    e = ConfigParser(process=process, cfg=cfg, level=level, notify_ev_callback=notify_event)

    try:

        # parse config and connect ssh
        if not await e.connect():
            raise RuntimeError(f'failed to connect to {e.machine}')

        # actual execution
        return await _kill(process, cfg, e, level, graceful, notify_event)

    except BaseException as ex:

        raise 

    finally:

        # complete fn
        async with kill_completed_proc_cond:
            kill_completed_proc.add(process)
            kill_completed_proc_cond.notify_all()
        
        # remove marker file
        await remote.run_cmd(e.ssh, f'rm -f {e.logs_dir}/{process}.KILLING')


async def _kill(process, 
                cfg,
                config_parser: ConfigParser, 
                level, 
                graceful, 
                notify_event):

    # shorthand
    e = config_parser

    # clear proc cache
    if level == 0:
        kill_completed_proc.clear()
        kill_pending_proc.clear()

    # if process is none, kill all
    if process is None:
        
        pprint = print_utils.ProgressReporter.get_print_fn('all', level=0)

        pprint('will kill all processes')

        proc_coro_list = []

        for process, pfield in cfg.items():

            if process == 'context':
                continue
            
            proc_coro_list.append(kill(process, cfg, level=level+1, graceful=graceful, notify_event=notify_event))

        await asyncio.gather(*proc_coro_list)
        return True
    

    # await for process completion if pending
    if process in kill_pending_proc:
        
        logging.info(f'process {process} pending; waiting for completion..')
        
        def is_completed():
            return process in kill_completed_proc
        
        async with kill_completed_proc_cond:
            await kill_completed_proc_cond.wait_for(is_completed)

        return True
    
    logger.info(f'kill {process}')

    # add to pending
    kill_pending_proc.add(process)

    # create marker file
    await remote.run_cmd(e.ssh, f'touch {e.logs_dir}/{process}.KILLING')
        
    # look up dependant processes
    proc_coro_list = []

    for pname, pfield in cfg.items():
        
        if pname == process or pname == 'context':
            continue
        
        try:
            deps = pfield['depends']
        except:
            logger.info(f'{pname} has no dependencies')
            continue

        if process in deps and pfield.get('persistent', True):
            
            await e.print(f'found dependant process {pname}')
            proc_coro_list.append(kill(pname, cfg, level+1, graceful=graceful, notify_event=notify_event))

    # wait until all killed
    if len(proc_coro_list) > 0:
        await asyncio.gather(*proc_coro_list)
        proc_coro_list.clear()

    # non-persistent are just one shot commands,
    # we use them as process groups and kill dependencies
    if not e.persistent:
        
        for dep in e.deps:
            proc_coro_list.append(kill(dep, cfg, level+1))
        
        # wait until all killed
        if len(proc_coro_list) > 0:
            await e.print('killing dependencies')
            await asyncio.gather(*proc_coro_list)
            proc_coro_list.clear()
            
        return True

    # get list of running windows
    lsdict = await remote.tmux_ls(e.ssh, e.session, e.logs_dir)

    # check if already dead or not running
    if process not in lsdict.keys():
        await e.print('not running')
        return True

    if lsdict[process]['dead']:
        await e.print('already dead')
        return True
    
    # check if we need to force sigquit
    if e.force_sigquit:
        graceful = False

    # perform actual killing
    signame = 'SIGINT' if graceful else 'SIGKILL'
    sigkey = 'C-c' if graceful else 'C-\\\ '
        
    await e.print(f'killing with {signame}')

    pid = lsdict[process]['pid']

    # send CTRL+C
    await remote.run_cmd(e.ssh, f'tmux send-keys -t {e.session}:{process} {sigkey} C-m Enter',
                   interactive=False,
                   throw_on_failure=True) 
    
    attempts = 0

    # wait for exit, possibly escalate to CTRL+\
    while await remote.tmux_session_alive(e.ssh, e.session, process, e.logs_dir):
        await e.print('waiting for exit..')
        await asyncio.sleep(1)
        attempts += 1
        if attempts > 5:
            await e.print('killing with SIGKILL')
            await remote.run_cmd(e.ssh, f'tmux send-keys -t {e.session}:{process} C-\\\ C-m Enter',
                                 interactive=False,
                                 throw_on_failure=True) 
    await e.print('killed')
    return True


async def status(process, cfg, print_to_stdout=True):

    status_dict = {}  

    proc_cfg = {}

    for process, pfield in cfg.items():

        if process == 'context':
            continue

        e = ConfigParser(process=process, cfg=cfg, level=0)

        proc_cfg[process] = e
        
        if not await e.connect():
            continue 
        
        try:
            lsdict = await remote.tmux_ls(e.ssh, e.session, e.logs_dir)
        except asyncssh.ChannelOpenError as ex:
            logging.error(f'ERROR {e.machine} {ex}')
            continue

        if e.session in status_dict.keys():
            status_dict[e.session].update(**lsdict)
        else:
            status_dict[e.session] = lsdict

    if print_to_stdout:
        print()

    for s, sdict in status_dict.items():

        for p, pdict in sdict.items():

            if p not in proc_cfg.keys():
                continue
            
            status = 'DEAD   ' if pdict['dead'] else 'RUNNING'
            pid = pdict['pid']
            ret = pdict['exitstatus']
            e = proc_cfg[p]
            machine = 'local' if e.machine is None else e.machine

            if print_to_stdout:
                print(f'{p :<15}\t{s}\t{machine :<20}\t{status}\t{pid}\t{ret}')

    return status_dict



            
async def pstree(process, cfg, level=0):
    
    tasks = []

    status_dict = {}

    for process, pfield in cfg.items():

        if process == 'context':
            continue

        e = ConfigParser(process=process, cfg=cfg, level=0)

        if not await e.connect():
            continue

        ssh = e.ssh

        # get list of running windows
        lsdict = await remote.tmux_ls(ssh, e.session, e.logs_dir)

        status_dict[e.session] = lsdict

        try:
            
            # this fails if windows does not exist
            pinfo = lsdict[process]

            if pinfo['dead']:
                await e.print('dead')
                continue
            
            logging.info(f'adding task for process {process}')
            
            tasks.append(_pstree(e, pinfo['pid']))

        except:
            pass
        
    logging.info('awaiting results')
        
    res = await asyncio.gather(*tasks)
    
    for r in res:
        await r()

    return status_dict
    
    
async def _pstree(e: ConfigParser, pid):
        
    # get process tree
    _, stdout, _ = await remote.run_cmd(
                    e.ssh,
                    f'python3 {e.scripts_dir}/concert_launcher_print_ps_tree.py {pid}')
    
    async def printer():
        await e.print('process tree: ')
        print('  ', stdout.replace('\n', '\n  '))
    
    return printer


# class for printing each process stdout
# with a nice prefix
class Printer:
    def __init__(self, process) -> None:
        self.process = process
    async def print(self,l):
        print(f'[{self.process}]', l, end='')

        
def default_get_printer(process):
    return Printer(process).print


# watch proc stdout
async def watch(process: str, cfg: Dict, printer_coro_factory=default_get_printer, num_lines='+1'):

    # process is none = watch all
    if process is None:

        tasks = []

        for process, _ in cfg.items():

            if process == 'context':
                continue

            e = ConfigParser(process=process, cfg=cfg, level=0)
            
            if not await e.connect():
                continue 

            watch_coro = remote.watch_process(e.ssh, 
                                              f'touch {e.logs_dir}/{process}.stdout && tail -f -n {num_lines} {e.logs_dir}/{process}.stdout', 
                                              stdout_coro=printer_coro_factory(process))

            tasks.append(watch_coro)

        await asyncio.gather(*tasks)

        return


    e = ConfigParser(process, cfg, level=0)

    # without a connection e.ssh is None, and the tail would run on the local host
    if not await e.connect():
        raise RuntimeError(f'failed to connect to {e.machine}')

    await remote.watch_process(e.ssh,
                        f'touch {e.logs_dir}/{process}.stdout && tail -f -n {num_lines} {e.logs_dir}/{process}.stdout', 
                        stdout_coro=printer_coro_factory(process))
    
    
async def wait_process(process, cfg, timeout=0):
    
    # connect
    e = ConfigParser(process=process, cfg=cfg, level=0)
    
    if not await e.connect():
        raise RuntimeError(f'failed to connect to {e.machine}')
    
    # coroutine for printing proc output to console
    watch_coro = watch(process, cfg, num_lines=0)
    
    async def poll_status():
        while True:
            lsdict = await remote.tmux_ls(e.ssh, e.session, e.logs_dir)
            proc_info = lsdict[process]
            if proc_info['dead']:
                exit(proc_info['exitstatus'])
            await asyncio.sleep(1)
    
    # run both coroutines
    await asyncio.gather(watch_coro, poll_status())