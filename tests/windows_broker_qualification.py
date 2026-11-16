"""Test-only installed broker observers, native append race and private peers.

The product connection, Popen argv/flags/environment, real venv launcher and
broker module remain intact. Only selected test processes receive these .pth
observers. The broker's otherwise infinite wait gets a file-driven fixture stop;
that is not a product stop API or a daemon shutdown deadline. No native pipe or
alternate diagnostic sink is installed.

The breadth additions seed dated generations and pending leftovers beside the
live rollover race, reconcile the public physical bytes with the owner across
every producer marker, and require time-separated window coverage of the whole
owned tree.
"""
from __future__ import annotations
import asyncio
import ctypes
from ctypes import wintypes
import hashlib
import inspect
import json
import logging
import os
from pathlib import Path, PureWindowsPath
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

PREFILL = b'U03-NATIVE-PREFILL-ERROR\n'
PREFILL_COUNT = 250000
RACE = b'U03-NATIVE-INFLIGHT-ERROR-\xff\n' * 2000
NEXT = b'U03-NATIVE-NEXT-CANONICAL-ERROR\n'


def write(path, value):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, indent=2), encoding='utf-8')
    temporary.replace(path)


def await_file(path, budget=60):
    deadline = time.monotonic() + budget
    while not path.exists():
        assert time.monotonic() < deadline, 'owned broker fixture observation expired: ' + str(path)
        time.sleep(.02)
    return json.loads(path.read_text(encoding='utf-8-sig'))


def is_broker_command():
    kernel = ctypes.WinDLL('kernel32')
    kernel.GetCommandLineW.restype = wintypes.LPWSTR
    return ' -m workflowy_mcp.broker' in kernel.GetCommandLineW()


# @beacon[
#   id=windows-broker-qualification@native-backend,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Delegates the real append/share-delete/open/write/close APIs while a selected race thread holds its actual handle across startup rename and asks for short real writes; records the injection separately from spontaneous filesystem behavior.,
# ]
class NativeBackend:
    """Delegate every native operation; select short real writes only in the race."""
    def __init__(self, kernel, lane):
        self.kernel, self.lane, self.calls = kernel, lane, []
        self.race_thread = None
        self.race_started = threading.Event()

    def CreateFileW(self, *args):
        handle = self.kernel.CreateFileW(*args)
        self.calls.append({'operation': 'open', 'path': args[0], 'access': args[1],
            'share': args[2], 'disposition': args[4], 'handle': handle, 'thread': threading.get_ident()})
        if threading.get_ident() == self.race_thread:
            from windows_launch_file_fixture import file_identity, native_api
            write(self.lane / 'broker-race-open.json', {'pid': os.getpid(), 'handle': handle,
                'file': file_identity(native_api(), handle), 'qpc': time.perf_counter(),
                'actual_native_open': True, 'access': args[1], 'share': args[2]})
            self.race_started.set()
            await_file(self.lane / 'broker-race-release.json')
        return handle

    def WriteFile(self, handle, data, size, written, overlapped):
        short = threading.get_ident() == self.race_thread
        requested = min(size, 17) if short else size
        result = self.kernel.WriteFile(handle, data, requested, written, overlapped)
        self.calls.append({'operation': 'write', 'handle': handle, 'product_requested': size,
            'native_requested': requested, 'written': written._obj.value, 'success': bool(result),
            'short_native_request_injection': short, 'thread': threading.get_ident()})
        return result

    def CloseHandle(self, handle):
        result = self.kernel.CloseHandle(handle)
        self.calls.append({'operation': 'close', 'handle': handle, 'success': bool(result),
                           'thread': threading.get_ident()})
        return result


def console_host(record):
    """Read an exact-owned process's native console-host field without attaching."""
    from windows_launch_graph_fixture import api, identity
    kernel = api()
    process = kernel.OpenProcess(0x1400, False, record['pid'])
    assert process
    try:
        actual = identity(process, record['pid'])
        assert actual['creation_filetime'] == record['creation_filetime']
        assert actual['executable'].casefold() == record['executable'].casefold()
        query = ctypes.WinDLL('ntdll').NtQueryInformationProcess
        query.argtypes = [wintypes.HANDLE, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG,
                          ctypes.POINTER(wintypes.ULONG)]
        query.restype = wintypes.LONG
        value, required = ctypes.c_size_t(), wintypes.ULONG()
        status = query(process, 49, ctypes.byref(value), ctypes.sizeof(value), ctypes.byref(required))
        return {'pid': record['pid'], 'information_class': 49, 'ntstatus': status,
            'console_host_raw': value.value if status >= 0 else None,
            'unavailable_is_not_absence': True, 'required_bytes': required.value}
    finally:
        kernel.CloseHandle(process)


# @beacon[
#   id=windows-broker-qualification@bootstrap,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Records the actual broker interpreter before module execution and delegates the real output install native backend and bind decision; private command files exercise real writes and a scoped ordinary stop without changing production argv flags routing or diagnostic ownership.,
# ]
def bootstrap(lane, record):
    import atexit
    from workflowy_mcp import broker_output as output, broker_protocol as bp
    from windows_fixture_runtime import native_console_placement
    from windows_launch_graph_fixture import api, process_handles
    from windows_launch_file_fixture import file_identity
    kernel = api()
    std = {}
    for name, number in (('stdin', -10), ('stdout', -11), ('stderr', -12)):
        handle = kernel.GetStdHandle(number & 0xffffffff)
        std[name] = {'handle': handle, 'file_type': kernel.GetFileType(handle),
                     'file': file_identity(kernel, handle)}
    early = {**record, 'role': 'broker', 'std_handles': std,
        'initial_handles': process_handles(kernel.GetCurrentProcess()), 'argv': sys.argv,
        'module_command_observed': True, **native_console_placement()}
    write(lane / f'broker-early-{os.getpid()}.json', early)
    await_file(lane / f'broker-go-{os.getpid()}.json')
    backend = NativeBackend(output._windows_kernel(), lane)
    output._windows_kernel = lambda: backend
    real_install, real_gc = output.install_broker_output, bp.gc_logs
    state = {'pid': os.getpid(), 'early': early, 'activations': [], 'gc_calls': [],
             'kind': os.environ.get('D2_BROKER_TEST_MODE', 'actual-auto-spawn'), 'commands': []}
    owner = None

    def gc_observer(*args, **kwargs):
        row = {'scope': kwargs.get('scope', 'daemon'), 'server_imported': 'workflowy_mcp.server' in sys.modules,
               'started_qpc': time.perf_counter()}
        state['gc_calls'].append(row)
        try:
            return real_gc(*args, **kwargs)
        finally:
            row['completed_qpc'] = time.perf_counter()

    bp.gc_logs = gc_observer

    def save(stage):
        from workflowy_mcp.diagnostic_policy import output_snapshot
        value = {**state, 'stage': stage, 'backend_calls': backend.calls,
            'owner': owner.snapshot() if owner is not None else None,
            'policy': output_snapshot(), 'qpc': time.perf_counter(), **native_console_placement()}
        write(lane / f'broker-{stage}-{os.getpid()}.json', value)
        return value

    def install_owner(*args, **kwargs):
        nonlocal owner
        owner = real_install(*args, **kwargs)
        globals_ = inspect.currentframe().f_back.f_globals
        state['executing_module_name'] = globals_['__name__']
        activate = owner.activate

        def observe_activation(*, winner):
            result = activate(winner=winner)
            state['activations'].append({'winner': winner, 'snapshot': owner.snapshot(),
                                        'qpc': time.perf_counter()})
            save('activated')
            return result

        owner.activate = observe_activation
        print(f'U03-STARTUP-PREFIX-{os.getpid()}')
        logging.getLogger('u03.native.broker').warning('U03-UNIQUE-WARNING-%s', os.getpid())
        logging.getLogger('u03.native.broker').debug('U03-RESOLVED-DEBUG-%s', os.getpid())
        if state['kind'] == 'crash':
            def broken_token():
                print(f'U03-FAILED-TOKEN-{os.getpid()}')
                raise RuntimeError('U03-UNCAUGHT-TOKEN-' + str(os.getpid()))
            globals_['get_or_create_token'] = broken_token

        def race_writer():
            backend.race_thread = threading.get_ident()
            try:
                owner.write(RACE)
                backend.race_thread = None
                owner.write(NEXT)
                save('race-completed')
            finally:
                backend.race_thread = None

        class Stop:
            async def wait(self):
                save('ready')
                seen = set()
                while not (lane / 'broker-stop-all').exists():
                    for path in sorted(lane.glob(f'broker-command-{os.getpid()}-*.json')):
                        if path.name in seen:
                            continue
                        seen.add(path.name)
                        command = json.loads(path.read_text())
                        state['commands'].append(command)
                        if command['action'] == 'prefill':
                            owner.write(PREFILL * PREFILL_COUNT)
                        elif command['action'] == 'race':
                            thread = threading.Thread(target=race_writer, name='u03-real-native-append')
                            thread.start()
                            state['race_thread_name'] = thread.name
                        elif command['action'] != 'snapshot':
                            raise AssertionError('unknown private broker fixture command')
                        # A race writer holds the owner lock until startup GC
                        # releases it. Never join that lock from this event loop.
                        if command['action'] != 'race':
                            write(path.with_suffix('.answer'), save('observed'))
                    await asyncio.sleep(.02)
                save('ordinary-stop')

        globals_['asyncio'] = SimpleNamespace(Event=Stop, run=asyncio.run)
        return owner

    output.install_broker_output = install_owner
    atexit.register(save, 'final')


# @beacon[
#   id=windows-broker-qualification@server,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Leaves the actual broker connection and spawn reachable while observing unchanged Popen inputs actual launcher/base identities and native object exclusion; manual losing and failing starters are separately labelled and remain exact-owned.,
# ]
def configure(server, lane):
    from windows_launch_graph_fixture import api, compare_objects, identity
    from windows_output_qualification import file_graph
    real_popen = subprocess.Popen
    launches = []

    def observed_popen(*args, **kwargs):
        argv = args[0] if args else kwargs.get('args')
        if not (isinstance(argv, (list, tuple)) and list(argv[-2:]) == ['-m', 'workflowy_mcp.broker']):
            return real_popen(*args, **kwargs)
        graph = file_graph()
        sentinels = {name: row['handle'] for name, row in graph['channels'].items()}
        sentinels.update({'lifetime-' + str(index): row['handle']
                          for index, row in enumerate(graph['read_lifetime_handles'])})
        child = real_popen(*args, **kwargs)
        launcher = {**identity(child._handle, child.pid), 'parent_pid': os.getpid(),
            'phase': 'real-broker-venv-launcher', 'spawn_kind': 'actual unchanged Popen',
            'job_name': os.environ['NEXUS_FIXTURE_JOB_NAME'], 'role': 'broker-launcher'}
        write(lane / 'process-records' / f"{child.pid}-{launcher['creation_filetime']}.json", launcher)
        deadline = time.monotonic() + 60
        early = None
        while early is None:
            for path in lane.glob('broker-early-*.json'):
                row = json.loads(path.read_text())
                if row['parent_pid'] == child.pid:
                    early = row
                    break
            assert time.monotonic() < deadline and child.poll() is None, 'broker real interpreter never reached owned bootstrap'
            if early is None:
                time.sleep(.02)
        try:
            parent = identity(api().GetCurrentProcess(), os.getpid())
            record = {'argv': list(argv), 'creationflags': kwargs['creationflags'],
                'stdio': {key: kwargs[key] for key in ('stdin', 'stdout', 'stderr')},
                'close_fds': kwargs['close_fds'], 'explicit_environment': kwargs.get('env') is not None,
                'inherited_environment_sha256': hashlib.sha256(json.dumps(
                    kwargs.get('env') or dict(os.environ), sort_keys=True).encode()).hexdigest(),
                'launcher': launcher, 'interpreter': early, 'daemon_file_graph': graph,
                'parent_positive': compare_objects(parent, sentinels),
                'launcher_exclusion': compare_objects(launcher, sentinels),
                'interpreter_exclusion': compare_objects(early, sentinels),
                'console_host_observations': [console_host(launcher), console_host(early)],
                'caller': inspect.currentframe().f_back.f_code.co_name,
                'phase': os.environ['NEXUS_FIXTURE_PHASE']}
            launches.append(record)
            write(lane / f'broker-launch-{child.pid}.json', record)
        finally:
            write(lane / f"broker-go-{early['pid']}.json", {'actual_owned_chain_observed': True})
        return child

    subprocess.Popen = observed_popen

    @server.mcp.tool(name='d2_broker_native')
    async def control(action: str = 'snapshot') -> dict:
        if action in {'loser', 'crash', 'debug-loser'}:
            assert launches, 'actual server spawn must precede manual starter controls'
            first = launches[0]
            environment = dict(os.environ, D2_BROKER_TEST_MODE='crash' if action == 'crash' else 'loser')
            if action == 'debug-loser':
                environment['LOG_LEVEL'] = 'DEBUG'
            child = await asyncio.to_thread(observed_popen, first['argv'],
                **first['stdio'], creationflags=first['creationflags'], close_fds=first['close_fds'], env=environment)
            code = await asyncio.to_thread(child.wait, 30)
            return {'manual_fixture_starter': action, 'launcher_pid': child.pid, 'exit_code': code}
        ready = [json.loads(path.read_text()) for path in lane.glob('broker-ready-*.json')]
        assert len(ready) == 1, 'exactly one actual bind winner must be ready'
        pid = ready[0]['pid']
        command = lane / f'broker-command-{pid}-{time.time_ns()}.json'
        write(command, {'action': action})
        answer = await asyncio.to_thread(await_file, command.with_suffix('.answer'))
        return answer

    @server.mcp.tool(name='d2_broker_reuse')
    async def reuse() -> dict:
        before = len(launches)
        await server._ensure_broker_running()
        return {'pid': os.getpid(), 'before': before, 'after': len(launches),
                'actual_probe_reused': len(launches) == before, 'websocket_connected': server._ws_connection is not None}


ROLLOVER_AGING_SEEDS = (
    ('glimpse-broker.20200101T000000Z-b157aged.log', 'aged dated broker generation', 30 * 86400, False),
    ('glimpse-broker.20261109T000000Z-b157young.log', 'young dated broker generation', 60, True),
    ('workflowy-mcp-server-pending-b157aged.log.tmp', 'aged stale pending name-bind leftover', 30 * 86400, False),
    ('workflowy-mcp-server-pending-b157young.log.tmp', 'young pending name-bind leftover', 60, True),
)


def seed_rollover_aging(lane):
    """Seed aged/young broker generations and pending leftovers before GC.

    The same real lifespan GC that renames the live canonical log must also
    age out the dated generations and stale pending names beside it, while
    young siblings survive byte-identical. Seeding stays inside the startup
    stopwatch, like every other fixture cost.
    """
    import hashlib as _hashlib
    directory = lane / 'logs'
    directory.mkdir(parents=True, exist_ok=True)
    now = time.time()
    rows = []
    for name, policy, age, keep in ROLLOVER_AGING_SEEDS:
        path = directory / name
        data = ('U03-B157-ROLLOVER-AGING ' + name + '\n').encode()
        path.write_bytes(data)
        stamp = now - age
        os.utime(path, (stamp, stamp))
        rows.append({'path': str(path), 'policy': policy, 'expected_exists': keep,
                     'before': {'bytes': len(data), 'sha256': _hashlib.sha256(data).hexdigest()},
                     'mtime': stamp})
    return rows


def evaluate_rollover_aging(lane, rows):
    """Record the actual post-GC disposition of every seeded aging row."""
    import hashlib as _hashlib
    for row in rows:
        path = Path(row['path'])
        row['actual_exists'] = path.exists()
        data = path.read_bytes() if path.is_file() else b''
        row['actual_after'] = {'bytes': len(data), 'sha256': _hashlib.sha256(data).hexdigest()} if row['actual_exists'] else None
    return {'rows': rows, 'seeded_qpc': time.perf_counter(), 'evaluated_qpc': time.perf_counter()}


def verify_rollover_aging(record):
    """Aged generations/pending names sweep; young siblings never change."""
    assert record and record['rows'], 'rollover-aging evidence is missing'
    for row in record['rows']:
        assert row['actual_exists'] == row['expected_exists'], 'rollover-aging disposition: ' + row['path']
        if row['expected_exists']:
            assert row['actual_after'] == row['before'], 'rollover-aging kept bytes: ' + row['path']
    return {'removed': sum(not row['actual_exists'] for row in record['rows']),
            'kept': sum(row['actual_exists'] for row in record['rows'])}


# @beacon[
#   id=windows-broker-qualification@startup-race,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Arms the existing broker's real append only after old daemon exit and wraps unchanged successor lifespan GC; releases the actual open handle after rename and retains complete partial/next-append evidence inside the startup stopwatch while the same GC ages out seeded dated generations and stale pending names beside the live rollover.,
# ]
def startup_race(lane, original, args, kwargs):
    """Run the real U08 lifespan collector while the real broker append is open."""
    phase = os.environ['NEXUS_FIXTURE_PHASE']
    if phase != 'same-version':
        return original(*args, **kwargs)
    ready = [json.loads(path.read_text()) for path in lane.glob('broker-ready-*.json')]
    assert len(ready) == 1
    pid = ready[0]['pid']
    write(lane / f'broker-command-{pid}-{time.time_ns()}.json', {'action': 'race'})
    opened = await_file(lane / 'broker-race-open.json')
    aging_rows = seed_rollover_aging(lane)
    try:
        start = time.perf_counter()
        result = original(*args, **kwargs)
        completed = time.perf_counter()
    finally:
        write(lane / 'broker-race-release.json', {'real_lifespan_gc_completed': True})
    finished = await_file(lane / f'broker-race-completed-{pid}.json')
    write(lane / 'broker-startup-race.json', {'opened': opened, 'completed': finished,
        'gc_started_qpc': start, 'gc_completed_qpc': completed,
        'caller': [{'function': row.function, 'file': row.filename, 'line': row.lineno} for row in inspect.stack()]})
    write(lane / 'broker-rollover-aging.json', evaluate_rollover_aging(lane, aging_rows))
    return result


# @beacon[
#   id=windows-broker-qualification@wsl-peers,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Uses actual private WSL WebSocket browser/MCP peers and the real daemon tools to observe registry traffic manual losing/failing starters prefill and exact broker reuse across three daemon identities without a browser window model turn or live endpoint.,
# ]
async def exercise(companion, lane, stage, daemon_pid):
    """Real WSL software and private WebSocket peers; no browser or model turn."""
    from windows_wsl_clients import rpc_value
    sys.path.insert(0, str(companion / 'scripts'))
    from oc_common import WorkflowyHTTP
    import websockets
    control = json.loads((lane / 'broker-control.json').read_text(encoding='utf-8-sig'))

    async def native(action, tool='d2_broker_native'):
        async with WorkflowyHTTP() as client:
            arguments = {} if tool == 'd2_broker_reuse' else {'action': action}
            return rpc_value(await client._rpc('tools/call', {'name': tool, 'arguments': arguments}))

    reuse = await native(None, 'd2_broker_reuse')
    write(lane / ('broker-reuse-' + stage + '.json'), reuse)
    url = control['url']
    token = 'd2-native-fixture-bearer'
    async with websockets.connect(url) as mcp:
        await mcp.send(json.dumps({'action': 'hello', 'role': 'mcp', 'token': token,
            'client_id': 'u03-private-peer-' + stage, 'protocol': 'workflowy-glimpse-broker', 'protocol_version': 1}))
        assert json.loads(await mcp.recv())['accepted']
        if stage == 'old':
            async with websockets.connect(url) as browser:
                await browser.send(json.dumps({'action': 'hello', 'role': 'browser', 'token': token,
                    'connection_id': 'u03-private-browser', 'protocol': 'workflowy-glimpse-broker', 'protocol_version': 1}))
                assert json.loads(await browser.recv())['accepted']
                for action in ('endpoint_register', 'endpoint_update'):
                    await browser.send(json.dumps({'action': action, 'endpoint_id': 'u03-private-endpoint'}))
                    assert json.loads(await browser.recv())['type'] == 'default_endpoint_changed'
                await browser.send('not JSON: U03 private malformed peer')
                await browser.send(json.dumps({'action': 'ping'}))
                assert json.loads(await browser.recv())['action'] == 'pong'
            async with websockets.connect(url) as rejected:
                await rejected.send(json.dumps({'action': 'hello', 'role': 'browser', 'token': 'u03-wrong-private-token'}))
                assert json.loads(await rejected.recv())['accepted'] is False
            for mode in ('loser', 'crash', 'debug-loser'):
                write(lane / ('broker-manual-' + mode + '.json'), await native(mode))
        await mcp.send(json.dumps({'action': 'broker_status', 'request_id': 'u03-registry-' + stage}))
        registry = json.loads(await mcp.recv())
        write(lane / ('broker-peer-registry-' + stage + '.json'), registry)
        assert ('mcp-' + str(daemon_pid) + '-') in json.dumps(registry), 'actual daemon did not connect to the real broker'
    if stage == 'old':
        await native('prefill')
    snapshot = await native('snapshot')
    write(lane / ('broker-stage-' + stage + '.json'), snapshot)
    return {'stage': stage, 'daemon_pid': daemon_pid, 'broker_pid': snapshot['pid'], 'reuse': reuse}


def starter_kinds(record):
    """Map every broker interpreter pid to its labelled starter role."""
    launchers = {row['launcher_pid']: row['manual_fixture_starter'] for row in record['manual_starters']}
    kinds = {}
    for row in record['finals']:
        starter = launchers.get(row['early']['parent_pid'])
        kinds[row['pid']] = starter if starter else row['kind']
    return kinds


def verify_public_producers(record):
    """Every producer marker lands exactly once in its own destination.

    The routed print, logging handler, muted DEBUG record, failed-token print
    and uncaught traceback are separate producers; the physical public bytes
    across the canonical file and every dated generation must also reconcile
    exactly with the winner owner's own appended totals, while the broker's
    in-process file observation stays honestly unavailable (it has no daemon
    observation worker; the public read is this test's own).
    """
    kinds = starter_kinds(record)
    by_kind = {kind: pid for pid, kind in kinds.items()}
    failure = record['failure_bytes']
    destinations = {'canonical': record['canonical_bytes']}
    destinations.update({'failure-' + str(pid): data for pid, data in failure.items()})
    for kind, marker in (('crash', 'U03-UNCAUGHT-TOKEN-{}'), ('crash', 'U03-FAILED-TOKEN-{}'),
                         ('debug-loser', 'U03-RESOLVED-DEBUG-{}')):
        pid = by_kind[kind]
        own = 'failure-' + str(pid)
        needle = marker.format(pid).encode()
        assert destinations[own].count(needle) == 1, f'{kind} producer marker missing from its own destination'
        assert all(value.count(needle) == 0 for name, value in destinations.items() if name != own), \
            f'{kind} producer marker escaped to another destination'
    for kind in ('actual-auto-spawn', 'loser'):
        pid = by_kind[kind]
        needle = f'U03-RESOLVED-DEBUG-{pid}'.encode()
        assert all(value.count(needle) == 0 for value in destinations.values()), \
            f'DEBUG producer was emitted without LOG_LEVEL=DEBUG in a {kind} starter'
    winner = next(row for row in record['finals'] if row['owner']['route'] == 'canonical')
    # The seeded aging rows are fixture bytes, not owner writes: the public
    # reconciliation covers exactly the canonical file plus every generation
    # the owner/rollover itself produced. PureWindowsPath reads either spelling:
    # the daemon-side aging record uses Windows paths and this reader uses WSL.
    seeded_names = {PureWindowsPath(row['path']).name for row in record['rollover_aging']['rows']}
    owned_files = [row for row in record['files'] if PureWindowsPath(row['path']).name not in seeded_names]
    physical_bytes = sum(row['bytes'] for row in owned_files)
    physical_lfs = sum(row['physical_lfs'] for row in owned_files)
    assert physical_bytes == winner['owner']['appended_bytes'], 'public physical bytes disagree with the owner'
    assert physical_lfs == winner['owner']['appended_lfs'], 'public physical LFs disagree with the owner'
    observation = winner['policy'].get('file_observation') or {}
    assert observation.get('status') == 'unavailable', 'broker self-observation must stay honestly unavailable'
    return {'destinations': len(destinations), 'physical_bytes': physical_bytes, 'physical_lfs': physical_lfs,
            'owner_appended_bytes': winner['owner']['appended_bytes'],
            'owner_appended_lfs': winner['owner']['appended_lfs'],
            'excluded_fixture_files': len(record['files']) - len(owned_files),
            'public_observation': 'test-side physical read; broker self-observation unavailable'}


def verify_continuous_windows(record):
    """Window observation spans the run and covers the whole owned tree."""
    samples = record['window_witnesses']
    assert len(samples) >= 2, 'continuous window observation needs time-separated samples'
    stamps = [row['observed_utc'] for row in samples]
    assert len(set(stamps)) == len(stamps), 'window samples are not time-separated'
    tree = set()
    for launch in record['launches']:
        tree.add(launch['launcher']['pid'])
        tree.add(launch['interpreter']['pid'])
    covered = set()
    for row in samples:
        covered.update(row['owned_pids'])
    missing = tree - covered
    assert not missing, f'broker tree pids absent from window observation: {sorted(missing)}'
    console = record['console_witnesses']
    assert len(console) >= 3 and len({row['pid'] for row in console}) == len(console), \
        'console witnesses must span several distinct controllers across the run'
    return {'window_samples': len(samples), 'console_samples': len(console),
            'tree_pids_covered': sorted(tree)}


# @beacon[
#   id=windows-broker-qualification@verify,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Requires actual chain non-visible containment and window witnesses while retaining positive console association separately; handle exclusion sole canonical ownership exact native rollover next append reuse policy and original exits remain independent requirements; breadth also proves rollover-aging dispositions per-producer marker destinations public physical reconciliation with the owner and time-separated window coverage of the whole owned tree.,
# ]
def verify(record):
    """Check no visible broker window, not console absence; keep raw association facts.

    RZUWAY withdraws only the added zero-console-association requirement. Daemon
    no-console oracles are unchanged. This prospective detector does not rewrite
    or transfer the original native red, including its module-entry policy red.
    """
    assert len(record['launches']) == 4, 'actual spawn plus three labelled manual starter controls required'
    placement = record['placement']
    assert placement['station'].casefold() != 'winsta0' and not placement['uoi_flags'] & 1
    assert record['console_witnesses'] and all(not row['visible'] for row in record['console_witnesses'])
    assert record['window_witnesses'] and all(not row['visible_owned_pids'] for row in record['window_witnesses'])
    assert record['contained_windows'], 'missing contained-desktop window observations'
    for sample in record['contained_windows']:
        assert sample['includes_invisible'] and sample['sensitivity']['enum_api_succeeded']
        assert sample['sensitivity']['sentinel_seen']
        assert sample['windows'] and all(not row['visible'] for row in sample['windows']), 'visible contained window'
    for launch in record['launches']:
        assert launch['argv'][-2:] == ['-m', 'workflowy_mcp.broker']
        assert launch['creationflags'] == 0x08000200 and launch['close_fds']
        assert set(launch['stdio'].values()) == {-3}
        assert all(launch['parent_positive']['matches'].values()) and not launch['parent_positive']['errors']
        for name in ('launcher_exclusion', 'interpreter_exclusion'):
            assert not any(launch[name]['matches'].values()) and not launch[name]['errors'], 'daemon file handle inherited by broker'
        early = launch['interpreter']
        assert early['parent_pid'] == launch['launcher']['pid']
        assert not early['console_visible'], 'real broker interpreter has a visible console'
        assert (early['station'], early['desktop']) == (placement['station'], placement['desktop'])
        assert not early['uoi_flags'] & 1
        assert len(launch['console_host_observations']) == 2
        assert all(row['file_type'] == 2 for row in early['std_handles'].values()), 'broker stdio is not NUL'
    winners = [row for row in record['finals'] if row['owner']['route'] == 'canonical']
    assert len(winners) == 1 and all(row['scope'] == 'broker' and not row['server_imported'] for final in record['finals'] for row in final['gc_calls'])
    winner = winners[0]
    assert all(row['owner']['write_failures'] == 0 for row in record['finals'])
    assert not winner['console_visible'], 'broker final checkpoint has a visible console'
    assert len(record['reuse']) == 3 and all(row['actual_probe_reused'] and row['websocket_connected'] for row in record['reuse'])
    assert {row['exit_code'] for row in record['manual_starters']} == {1, 3}
    assert all(row['exit_code'] == (1 if row['manual_fixture_starter'] == 'crash' else 3) for row in record['manual_starters'])
    assert len(record['winner_exit']) == 1 and record['winner_exit'][0]['pid'] == winner['pid']
    assert all(row['exited'] and row['exit_code'] == 0 for row in record['winner_exit'])
    for final in record['finals']:
        pid = final['pid']
        destination = record['canonical_bytes'] if final['owner']['route'] == 'canonical' else record['failure_bytes'][str(pid)]
        assert destination.count(f'U03-STARTUP-PREFIX-{pid}'.encode()) == 1
        assert destination.count(f'U03-UNIQUE-WARNING-{pid}'.encode()) == 1
        if final['owner']['route'] != 'canonical':
            assert f'U03-STARTUP-PREFIX-{pid}'.encode() not in record['canonical_bytes']
    aggregate = record['canonical_bytes']
    assert aggregate.count(PREFILL) == PREFILL_COUNT
    assert aggregate.count(b'U03-NATIVE-INFLIGHT-ERROR-\xff\n') == 2000
    assert aggregate.count(NEXT) == 1 and record['current_bytes'].count(NEXT) == 1
    assert record['race']['opened']['actual_native_open']
    assert record['race']['opened']['access'] == 4 and record['race']['opened']['share'] == 7
    calls = record['race']['completed']['backend_calls']
    short = [row for row in calls if row.get('short_native_request_injection')]
    assert len(short) > 1 and all(row['success'] and row['written'] == row['native_requested'] for row in short)
    assert any(row['function'] == 'lifespan' for row in record['race']['caller'])
    # Do not silently reinterpret a module-entry policy recognition failure as
    # success just because an imported-module portable test passed.
    sources = winner['policy']['sources']
    traffic = sources['workflowy_mcp.broker._handle_connection']['broker.endpoint.registered']
    assert traffic['seen'] == traffic['cut'] == 2 and traffic['emitted'] == 0
    rollover_aging = verify_rollover_aging(record['rollover_aging'])
    public_producers = verify_public_producers(record)
    continuous_windows = verify_continuous_windows(record)
    return {'winner_pid': winner['pid'], 'launches': len(record['launches']), 'short_real_writes': len(short),
        'console_association_observations': [{'pid': row['interpreter']['pid'],
            'oracles': row['interpreter']['console_oracles'], 'hosts': row['console_host_observations']}
            for row in record['launches']],
        'association_is_not_visibility': True,
        'rollover_aging': rollover_aging, 'public_producers': public_producers,
        'continuous_windows': continuous_windows}


def load(lane):
    def reads(pattern):
        return [json.loads(path.read_text(encoding='utf-8-sig')) for path in sorted(lane.glob(pattern))]
    paths = sorted((lane / 'logs').glob('glimpse-broker*.log'))
    current = lane / 'logs/glimpse-broker.log'
    finals = reads('broker-final-*.json')
    record = {'launches': reads('broker-launch-*.json'), 'finals': finals,
        'placement': json.loads((lane / 'contained-desktop.json').read_text(encoding='utf-8-sig')),
        'console_witnesses': [json.loads(line) for line in (lane / 'console-witnesses.jsonl').read_text().splitlines()],
        'window_witnesses': [json.loads(line) for line in (lane / 'window-witnesses.jsonl').read_text().splitlines()],
        'contained_windows': [json.loads(line) for line in (lane / 'contained-window-inventory.jsonl').read_text().splitlines()],
        'reuse': reads('broker-reuse-*.json'), 'manual_starters': reads('broker-manual-*.json'),
        'winner_exit': [json.loads(line) for line in (lane / 'broker-native-exits.jsonl').read_text().splitlines()
                        if json.loads(line)['kind'] == 'actual-auto-spawn'],
        'race': json.loads((lane / 'broker-startup-race.json').read_text()),
        'rollover_aging': json.loads((lane / 'broker-rollover-aging.json').read_text(encoding='utf-8-sig')),
        'canonical_bytes': b''.join(path.read_bytes() for path in paths), 'current_bytes': current.read_bytes(),
        'failure_bytes': {str(row['pid']): (lane / 'logs' / f"workflowy-mcp-server-{row['pid']}.log").read_bytes()
                          for row in finals if row['owner']['route'] == 'failure'},
        'files': [{'path': str(path), 'bytes': path.stat().st_size,
                   'physical_lfs': path.read_bytes().count(b'\n'),
                   'sha256': hashlib.sha256(path.read_bytes()).hexdigest()} for path in paths]}
    return record


def collect(lane):
    record = load(lane)
    serializable = {key: value for key, value in record.items() if key not in {'canonical_bytes', 'current_bytes', 'failure_bytes'}}
    write(lane / 'independent-broker-record.json', serializable)
    result = verify(record)
    write(lane / 'independent-broker-oracle.json', result)
    return result


def test_broker_breadth_models(tmp_path):
    """Model sensitivity of the three new broker breadth verifiers."""
    import pytest
    from copy import deepcopy

    # Rollover aging: seed, sweep the aged rows like the real GC, verify green.
    rows = seed_rollover_aging(tmp_path)
    for row in rows:
        if not row['expected_exists']:
            os.unlink(row['path'])
    record = evaluate_rollover_aging(tmp_path, rows)
    assert verify_rollover_aging(record) == {'removed': 2, 'kept': 2}

    aged_survives = deepcopy(record)
    kept_row = next(row for row in aged_survives['rows'] if not row['expected_exists'])
    kept_row['actual_exists'], kept_row['actual_after'] = True, kept_row['before']
    with pytest.raises(AssertionError, match='rollover-aging disposition'):
        verify_rollover_aging(aged_survives)
    young_changed = deepcopy(record)
    young_row = next(row for row in young_changed['rows'] if row['expected_exists'])
    young_row['actual_after'] = {'bytes': 1, 'sha256': '0' * 64}
    with pytest.raises(AssertionError, match='rollover-aging kept bytes'):
        verify_rollover_aging(young_changed)

    def producer_record():
        def final(pid, kind, route):
            return {'pid': pid, 'kind': kind, 'owner': {'route': route}, 'early': {'parent_pid': 9000 + pid},
                    'policy': {'file_observation': {'status': 'unavailable'}}}
        winner, loser, debug, crash = 11, 22, 33, 44
        files = []
        canonical = b''
        failure = {}
        for pid, kind in ((winner, 'actual-auto-spawn'), (loser, 'loser'), (debug, 'loser'), (crash, 'crash')):
            data = [f'U03-STARTUP-PREFIX-{pid}\n'.encode(), f'U03-UNIQUE-WARNING-{pid}\n'.encode()]
            if kind == 'crash':
                data += [f'U03-FAILED-TOKEN-{pid}\n'.encode(), f'U03-UNCAUGHT-TOKEN-{pid}\n'.encode()]
            if pid == debug:
                data += [f'U03-RESOLVED-DEBUG-{pid}\n'.encode()]
            payload = b''.join(data)
            if kind == 'actual-auto-spawn':
                files = [{'path': '/mnt/lane/logs/glimpse-broker.log',
                          'bytes': len(payload), 'physical_lfs': payload.count(b'\n'), 'sha256': 'x'}]
                canonical = payload
            else:
                failure[str(pid)] = payload
        winner_owner = {'appended_bytes': len(canonical), 'appended_lfs': canonical.count(b'\n')}
        built = {'finals': [final(winner, 'actual-auto-spawn', 'canonical'),
                            final(loser, 'loser', 'failure'), final(debug, 'loser', 'failure'),
                            final(crash, 'crash', 'failure')],
                 'manual_starters': [{'launcher_pid': 9000 + loser, 'manual_fixture_starter': 'loser'},
                                     {'launcher_pid': 9000 + debug, 'manual_fixture_starter': 'debug-loser'},
                                     {'launcher_pid': 9000 + crash, 'manual_fixture_starter': 'crash'}],
                 'files': files, 'canonical_bytes': canonical, 'failure_bytes': failure,
                 'rollover_aging': {'rows': [{'path': r'C:\tmp\daemon-fixes\C157-b-qualification\logs\glimpse-broker.20261109T000000Z-b157young.log'}]}}
        built['files'].append({'path': '/mnt/lane/logs/glimpse-broker.20261109T000000Z-b157young.log',
                               'bytes': 51, 'physical_lfs': 1, 'sha256': 'y'})
        built['finals'][0]['owner'].update(winner_owner)
        return built

    accepted = verify_public_producers(producer_record())
    assert accepted['destinations'] == 4 and accepted['owner_appended_bytes'] == accepted['physical_bytes']
    assert accepted['excluded_fixture_files'] == 1, 'seeded fixture bytes must not enter the owner reconciliation'
    duplicated_marker = producer_record()
    duplicated_marker['canonical_bytes'] += b'U03-UNCAUGHT-TOKEN-44\n'
    duplicated_marker['files'][0]['bytes'] += len(b'U03-UNCAUGHT-TOKEN-44\n')
    with pytest.raises(AssertionError, match='escaped to another destination'):
        verify_public_producers(duplicated_marker)
    wrong_debug = producer_record()
    wrong_debug['failure_bytes']['22'] += b'U03-RESOLVED-DEBUG-22\n'
    with pytest.raises(AssertionError, match='emitted without LOG_LEVEL=DEBUG'):
        verify_public_producers(wrong_debug)
    physical_mismatch = producer_record()
    physical_mismatch['files'][0]['bytes'] += 1
    with pytest.raises(AssertionError, match='physical bytes disagree'):
        verify_public_producers(physical_mismatch)
    fake_observation = producer_record()
    fake_observation['finals'][0]['policy']['file_observation']['status'] = 'complete'
    with pytest.raises(AssertionError, match='honestly unavailable'):
        verify_public_producers(fake_observation)

    def window_record():
        return {'launches': [{'launcher': {'pid': 1}, 'interpreter': {'pid': 2}},
                             {'launcher': {'pid': 3}, 'interpreter': {'pid': 4}}],
                'window_witnesses': [{'observed_utc': 't1', 'owned_pids': [1, 2, 3, 4], 'visible_owned_pids': []},
                                     {'observed_utc': 't2', 'owned_pids': [1, 2, 3, 4, 5], 'visible_owned_pids': []}],
                'console_witnesses': [{'pid': 10, 'visible': False}, {'pid': 11, 'visible': False},
                                      {'pid': 12, 'visible': False}]}
    assert verify_continuous_windows(window_record())['tree_pids_covered'] == [1, 2, 3, 4]
    single_sample = window_record()
    single_sample['window_witnesses'] = single_sample['window_witnesses'][:1]
    with pytest.raises(AssertionError, match='time-separated samples'):
        verify_continuous_windows(single_sample)
    uncovered = window_record()
    for sample in uncovered['window_witnesses']:
        sample['owned_pids'] = [5]
    with pytest.raises(AssertionError, match='absent from window observation'):
        verify_continuous_windows(uncovered)
    thin_console = window_record()
    thin_console['console_witnesses'] = thin_console['console_witnesses'][:1]
    with pytest.raises(AssertionError, match='distinct controllers'):
        verify_continuous_windows(thin_console)
