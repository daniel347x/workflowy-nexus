"""TEST ONLY: unchanged public launch graphs, stopped callers and sensitive plants.

The only pipes in this module are deliberately blocked caller originals or MCP
protocol channels. They never capture daemon output. All processes are owned
under the shared unlimited job and non-visible station; plants are test-only.
"""
from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes as w
import hashlib
import json
import os
from pathlib import Path
import sys
import threading
import time

from windows_launch_exit_fixture import await_file, write_json

PROGRESS = b'U02-GRAPH-NATIVE\x00\xff\n'
MANAGED = b'U02-GRAPH-MANAGED\n'
PLANT = b'U02-GRAPH-HEALTHY-FILE\n'
DIAGNOSTICS = {name: ('U02-GRAPH-DIAGNOSTIC-' + name).encode() for name in
    ('root', 'retained', 'last_resort', 'rich', 'warning', 'asyncio', 'thread', 'unraisable', 'policy_keep')}


def private_environment():
    """Retain isolated fixture/OS inputs, never a provider credential in a payload."""
    ordinary = {'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'PATH', 'PATHEXT', 'TEMP', 'TMP',
        'LOCALAPPDATA', 'APPDATA', 'USERPROFILE', 'HOME', 'PROGRAMFILES', 'PROGRAMFILES(X86)',
        'PROGRAMDATA', 'PUBLIC', 'ALLUSERSPROFILE', 'SYSTEMDRIVE', 'PROCESSOR_ARCHITECTURE',
        'NUMBER_OF_PROCESSORS', 'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY', 'PYTHONDONTWRITEBYTECODE'}
    return {key: value for key, value in os.environ.items() if key.upper() in ordinary
        or key.startswith(('WORKFLOWY_', 'NEXUS_FIXTURE_', 'D2_', 'XDG_'))
        or key == 'NEXUS_RESTART_SOURCE_ROOT'}


def api():
    from windows_launch_file_fixture import native_api
    kernel = native_api()
    # This API is exported by KernelBase, not kernel32 on the allowed host.
    kernel.CompareObjectHandles = ctypes.WinDLL('kernelbase', use_last_error=True).CompareObjectHandles
    signatures = {
        'CompareObjectHandles': (w.BOOL, [w.HANDLE, w.HANDLE]),
        'CreateEventW': (w.HANDLE, [ctypes.c_void_p, w.BOOL, w.BOOL, w.LPCWSTR]),
        'CreateMutexW': (w.HANDLE, [ctypes.c_void_p, w.BOOL, w.LPCWSTR]),
        'ResumeThread': (w.DWORD, [w.HANDLE]),
        'WaitForSingleObject': (w.DWORD, [w.HANDLE, w.DWORD]),
        'GetExitCodeProcess': (w.BOOL, [w.HANDLE, ctypes.POINTER(w.DWORD)]),
        'PeekNamedPipe': (w.BOOL, [w.HANDLE, ctypes.c_void_p, w.DWORD, ctypes.c_void_p,
                                   ctypes.POINTER(w.DWORD), ctypes.c_void_p]),
    }
    for name, (result, arguments) in signatures.items():
        getattr(kernel, name).restype = result
        getattr(kernel, name).argtypes = arguments
    return kernel


def identity(handle, pid):
    kernel = api()
    times = [ctypes.c_uint64() for _ in range(4)]
    assert kernel.GetProcessTimes(handle, *(ctypes.byref(item) for item in times))
    image, length = ctypes.create_unicode_buffer(32768), w.DWORD(32768)
    assert kernel.QueryFullProcessImageNameW(handle, 0, image, ctypes.byref(length))
    return {'pid': pid, 'creation_filetime': times[0].value, 'executable': image.value,
            'user_cpu_100ns': times[3].value}


def process_handles(process):
    class Entry(ctypes.Structure):
        _fields_ = [(name, ctypes.c_size_t) for name in ('handle', 'handle_count', 'pointer_count')] + [
            (name, w.ULONG) for name in ('granted_access', 'object_type_index', 'handle_attributes', 'reserved')]
    query = ctypes.WinDLL('ntdll').NtQueryInformationProcess
    query.argtypes = [w.HANDLE, w.ULONG, ctypes.c_void_p, w.ULONG, ctypes.POINTER(w.ULONG)]
    query.restype = w.LONG
    size = 65536
    while True:
        buffer, required = ctypes.create_string_buffer(size), w.ULONG()
        status = query(process, 51, buffer, size, ctypes.byref(required))
        if status >= 0:
            break
        assert status & 0xffffffff in {0xc0000004, 0x80000005}, hex(status & 0xffffffff)
        size = max(size * 2, required.value)
    count = ctypes.c_size_t.from_buffer(buffer).value
    offset = 2 * ctypes.sizeof(ctypes.c_size_t)
    assert offset + count * ctypes.sizeof(Entry) <= size
    return [{name: getattr(item, name) for name, _ in Entry._fields_}
            for item in (Entry.from_buffer_copy(buffer, offset + i * ctypes.sizeof(Entry)) for i in range(count))]


# @beacon[
#   id=windows-launch-graph@object-exclusion,
#   role=compare_objects: exact-owned arbitrary native handle comparison,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Compares duplicated native objects rather than numeric handles or blocking pipe-name queries; validates exact birth/image and records errors separately while distinguishing positive caller inheritance from earliest target exclusion.,
# ]
def compare_objects(record, sentinels):
    kernel = api()
    process = kernel.OpenProcess(0x1440, False, record['pid'])
    assert process, ctypes.get_last_error()
    try:
        actual = identity(process, record['pid'])
        assert actual['creation_filetime'] == record['creation_filetime']
        assert actual['executable'].casefold() == record['executable'].casefold()
        rows = process_handles(process)
        local_types = {row['handle']: row['object_type_index'] for row in process_handles(kernel.GetCurrentProcess())}
        sentinel_types = {name: local_types[handle] for name, handle in sentinels.items()}
        matches = {name: [] for name in sentinels}
        errors = []
        different_types = []
        for row in rows:
            if row['object_type_index'] not in sentinel_types.values():
                different_types.append(row['handle'])
                continue
            duplicate = w.HANDLE()
            if not kernel.DuplicateHandle(process, row['handle'], kernel.GetCurrentProcess(),
                                          ctypes.byref(duplicate), 0, False, 2):
                errors.append({'handle': row['handle'], 'error': ctypes.get_last_error()})
                continue
            try:
                for name, original in sentinels.items():
                    if kernel.CompareObjectHandles(duplicate, original):
                        matches[name].append(row['handle'])
            finally:
                kernel.CloseHandle(duplicate)
        return {'identity': actual, 'handles': rows, 'matches': matches, 'errors': errors,
                'sentinel_types': sentinel_types, 'different_object_types': different_types,
                'object_comparison': 'CompareObjectHandles; no pipe-name query', 'qpc': time.perf_counter()}
    finally:
        kernel.CloseHandle(process)


# @beacon[
#   id=windows-launch-graph@owned-test-create,
#   role=owned_process: suspended fixture caller or sensitivity plant custody,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Creates only test callers viewers and plants suspended in the inherited contained station; retains original thread exact birth/image complete command/environment bytes zero pre-execution CPU and fresh station facts before resume without replacing product Start/shim children.,
# ]
def owned_process(command, *, environment, handles, stdin, stdout, stderr, flags, label, cwd=None):
    import subprocess
    from windows_fixture_runtime import native_console_placement
    from workflowy_mcp.daemon_launch import _WindowsAPI, _StartupInfoEx, _ProcessInformation
    root = Path(os.environ['D2_EXIT_CASE_ROOT'])
    kernel = api()
    inherited = list(dict.fromkeys([stdin, stdout, stderr, *handles]))
    for handle in inherited:
        assert kernel.SetHandleInformation(handle, 1, 1)
    command_line = subprocess.list2cmdline(command)
    write_json(root / (label + '-command.json'), {'argv': command, 'command_line': command_line,
        'cwd': cwd or os.getcwd(), 'environment': environment, 'flags': flags | 4,
        'handles': inherited, 'product_target': False})
    precheck = native_console_placement()
    assert not precheck['uoi_flags'] & 1
    # Explicit desktop belongs only to these fixture callers/plants. Product
    # Start/shim still creates its target without a desktop parameter.
    native = _WindowsAPI()
    size = ctypes.c_size_t()
    native.dll.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
    attributes = ctypes.create_string_buffer(size.value)
    assert native.dll.InitializeProcThreadAttributeList(attributes, 1, 0, ctypes.byref(size))
    try:
        values = (w.HANDLE * len(inherited))(*inherited)
        assert native.dll.UpdateProcThreadAttribute(attributes, 0, 0x20002, values, ctypes.sizeof(values), None, None)
        startup = _StartupInfoEx()
        startup.startup.cb = ctypes.sizeof(startup)
        startup.startup.flags = 0x100
        startup.startup.desktop = precheck['station'] + '\\' + precheck['desktop']
        startup.startup.stdin, startup.startup.stdout, startup.startup.stderr = stdin, stdout, stderr
        startup.attributes = ctypes.cast(attributes, ctypes.c_void_p)
        block_text = '\0'.join(f'{key}={value}' for key, value in sorted(environment.items(), key=lambda item: item[0].upper())) + '\0\0'
        block = ctypes.create_unicode_buffer(block_text)
        info = _ProcessInformation()
        assert native.dll.CreateProcessW(command[0], ctypes.create_unicode_buffer(command_line), None, None,
            True, flags | 4 | 0x400 | 0x80000, block, cwd, ctypes.byref(startup), ctypes.byref(info)), ctypes.WinError(ctypes.get_last_error())
        hp, ht, pid, tid = info.process, info.thread, info.pid, info.tid
    finally:
        native.dll.DeleteProcThreadAttributeList(attributes)
    record = {**identity(hp, pid), 'parent_pid': os.getpid(), 'phase': label,
        'job_name': os.environ['NEXUS_FIXTURE_JOB_NAME'], 'source_root': os.environ['NEXUS_RESTART_SOURCE_ROOT'],
        'spawn_kind': 'test-only suspended caller/viewer/plant', 'before_resume': True,
        'primary_thread_id': tid, 'original_primary_thread_handle': ht, 'station_precheck': precheck}
    write_json(root / (label + '-created.json'), record)
    write_json(root / 'process-records' / f"{pid}-{record['creation_filetime']}.json", record)
    assert record['user_cpu_100ns'] == 0
    from windows_launch_file_fixture import snapshot
    observed = snapshot(pid, record['creation_filetime'], record['executable'], root / (label + '-initial.json'))
    assert observed['command'] == command_line and observed['std_slots'] == {'stdin': stdin, 'stdout': stdout, 'stderr': stderr}
    assert observed['environment_sha256'] == hashlib.sha256(block_text.encode('utf-16-le')).hexdigest()
    assert kernel.ResumeThread(ht) != 0xffffffff
    kernel.CloseHandle(ht)
    return hp, record


def wait_exit(handle, budget=120):
    kernel = api()
    assert kernel.WaitForSingleObject(handle, int(budget * 1000)) == 0, 'fixture actual handle has not exited'
    code = w.DWORD()
    assert kernel.GetExitCodeProcess(handle, ctypes.byref(code))
    return code.value


def packaged_caller(command, environment, inherited):
    """Ask the existing packaged controller to create only its test caller."""
    import subprocess
    from windows_launch_file_fixture import snapshot
    root = Path(os.environ['D2_EXIT_CASE_ROOT'])
    owner = target_record(os.getpid())
    block = '\0'.join(f'{key}={value}' for key, value in sorted(environment.items(), key=lambda item: item[0].upper())) + '\0\0'
    line = subprocess.list2cmdline(command)
    write_json(root / 'graph-caller-request.json', {'owner': owner, 'app': command[0], 'command': line,
        'environment': block, 'cwd': os.getcwd(), 'handles': inherited, 'product_target': False})
    await_file(root / 'graph-caller-created.json')
    record = json.loads((root / 'graph-caller-created.json').read_text(encoding='utf-8-sig'))
    observed = snapshot(record['pid'], record['creation_filetime'], record['executable'], root / 'graph-caller-initial.json')
    assert observed['command'] == line and observed['environment_sha256'] == hashlib.sha256(block.encode('utf-16-le')).hexdigest()
    assert observed['std_slots'] == dict(zip(('stdin', 'stdout', 'stderr'), record['inherited_handles'][:3]))
    handle = api().OpenProcess(0x101000, False, record['pid'])
    assert handle and identity(handle, record['pid'])['creation_filetime'] == record['creation_filetime']
    (root / 'graph-caller-resume').write_text('complete initial command/environment/slots readback retained')
    return handle, record


def target_record(pid):
    root = Path(os.environ['D2_EXIT_CASE_ROOT'])
    paths = list((root / 'process-records').glob(f'{pid}-*.json'))
    assert len(paths) == 1, paths
    return json.loads(paths[0].read_text(encoding='utf-8-sig'))


# @beacon[
#   id=windows-launch-graph@second-crt,
#   role=crt_writes: real UCRT and loaded legacy CRT descriptor writes,
#   slice_labels=nexus-loading-flow,ra-logging,mci-harness,
#   kind=ast,
#   comment=Calls each real CRT write on fd 1 and 2 without changing its mode or table; retains exact invalid-byte partial buffers descriptor file identities actual module paths and returned byte counts separately from managed policy attribution and native DLL finalization.,
# ]
def crt_writes():
    from windows_launch_file_fixture import file_identity
    kernel = api()
    kernel.GetModuleFileNameW.argtypes = [w.HMODULE, w.LPWSTR, w.DWORD]
    kernel.GetModuleFileNameW.restype = w.DWORD
    rows = []
    for library in ('ucrtbase', 'msvcrt'):
        crt = ctypes.CDLL(library, use_errno=True)
        crt._write.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint]
        crt._write.restype = ctypes.c_int
        crt._get_osfhandle.argtypes = [ctypes.c_int]
        crt._get_osfhandle.restype = ctypes.c_ssize_t
        module = ctypes.create_unicode_buffer(32768)
        assert kernel.GetModuleFileNameW(crt._handle, module, len(module))
        for fd in (1, 2):
            # No LF avoids changing or guessing either CRT's initial text mode.
            payload = f'U02-GRAPH-CRT-{library}-{fd}'.encode() + b'\xfe'
            buffer = ctypes.create_string_buffer(payload)
            written = crt._write(fd, buffer, len(payload))
            handle = crt._get_osfhandle(fd)
            row = {'library': library, 'module_path': module.value, 'fd': fd, 'handle': handle,
                'payload_hex': payload.hex(), 'expected_bytes': len(payload), 'actual_bytes': written,
                'physical_lfs': 0, 'file': file_identity(kernel, handle),
                'mode_and_table_unchanged': True, 'attribution': 'native bypass; no authored policy source inferred'}
            rows.append(row)
            assert written == len(payload), row
    root = Path(os.environ['D2_EXIT_CASE_ROOT'])
    write_json(root / f'crt-{os.getpid()}.json', rows)
    return rows


# @beacon[
#   id=windows-launch-graph@diagnostic-routes,
#   role=install: deferred real diagnostic route and policy observations,
#   slice_labels=nexus-loading-flow,ra-logging,mci-harness,
#   kind=ast,
#   comment=Retains a pre-adoption handler and adds fixture tools after normal server import; selected logger/HTTP ASGI/validation session-edge default-hook callback/Task emergency CRT or DLL witnesses keep exact bodies policy and console facts independent of blocked callers and a stopped viewer.,
# ]
def install():
    """Observe selected real diagnostic routes, never replace a diagnostic hook."""
    if os.environ.get('D2_EXIT_MODE') != 'graph' or getattr(install, '_done', False):
        return
    install._done = True
    if 'http' not in sys.argv:
        return
    if os.environ.get('D2_GRAPH_CASE') == 'dll':
        import atexit
        from windows_native_finalizer import late
        # Registered before the product owner exists: its ordinary managed
        # retirement runs first under atexit's LIFO ordering.
        atexit.register(late)
    from windows_fixture_runtime import native_console_placement, native_output_inventory
    import logging
    retained = logging.StreamHandler(sys.stderr)
    import windows_fixture_hooks
    original = windows_fixture_hooks.configure

    def configure(server, lane):
        original(server, lane)
        if os.environ.get('D2_GRAPH_CASE') in {'diagnostics', 'asgi-errors', 'session-edges'}:
            from windows_diagnostic_qualification import configure as configure_diagnostics
            configure_diagnostics(server, lane)

        @server.mcp.tool(name='d2_graph_progress')
        async def progress() -> dict:
            from workflowy_mcp.daemon_output import current_output_owner
            from workflowy_mcp.diagnostic_policy import record_event, output_snapshot
            import warnings
            from rich.console import Console
            os.write(1, PROGRESS)
            owner = current_output_owner()
            owner.submit(MANAGED, source_id='fixture.graph', template_id='managed')
            messages = {name: value.decode() for name, value in DIAGNOSTICS.items()}
            logging.getLogger().warning(messages['root'])
            retained.handle(logging.LogRecord('fixture.retained', logging.WARNING, __file__, 1, messages['retained'], (), None))
            logging.lastResort.handle(logging.LogRecord('fixture.lastResort', logging.WARNING, __file__, 1, messages['last_resort'], (), None))
            Console(file=sys.stderr, force_terminal=False, color_system=None).print(messages['rich'], markup=False, highlight=False)
            with warnings.catch_warnings():
                warnings.simplefilter('always')
                warnings.warn(messages['warning'], UserWarning)
            asyncio.get_running_loop().call_exception_handler({'message': messages['asyncio'], 'exception': RuntimeError('fixture asyncio detail')})

            def failed_thread():
                raise RuntimeError(messages['thread'])

            thread = threading.Thread(target=failed_thread, name='u02-fixture-exception')
            thread.start()
            await asyncio.to_thread(thread.join)

            class Unraisable:
                def __del__(self):
                    raise RuntimeError(messages['unraisable'])

            unraisable = Unraisable()
            del unraisable
            record_event('U02-GRAPH-CUT', source_id='fixture.graph.policy', template_id='cut', disposition='cut')
            record_event('U02-GRAPH-DEBUG', source_id='fixture.graph.policy', template_id='debug', disposition='debug')
            record_event(messages['policy_keep'], source_id='fixture.graph.policy', template_id='keep', severity='WARNING')
            if os.environ.get('D2_GRAPH_CASE') == 'crt':
                crt_writes()
            if os.environ.get('D2_GRAPH_CASE') == 'dll':
                from windows_native_finalizer import load
                load()
            await asyncio.to_thread(owner.drain)
            sample = output_snapshot()
            write_json(lane / f'diagnostics-{os.getpid()}.json', {'sample': sample,
                'expected_occurrences': {name: 1 for name in DIAGNOSTICS}, 'expected_cut_bytes': 0,
                'expected_debug_bytes': 0, 'retained_handler_before_adoption': True})
            if os.environ.get('D2_GRAPH_CASE') == 'diagnostics':
                from windows_diagnostic_qualification import exercise
                await exercise(server, lane, retained)
            if os.environ.get('D2_GRAPH_CASE') == 'error-hooks':
                from windows_diagnostic_qualification import exercise_error_hooks
                await exercise_error_hooks(lane)
            if os.environ.get('D2_GRAPH_CASE') == 'asgi-errors':
                from windows_diagnostic_qualification import exercise_asgi
                await exercise_asgi(lane)
            if os.environ.get('D2_GRAPH_CASE') == 'session-edges':
                from windows_diagnostic_qualification import exercise_session_edges
                await exercise_session_edges(lane)
            if os.environ.get('D2_GRAPH_CASE') == 'asyncio-errors':
                from windows_diagnostic_qualification import exercise_asyncio
                await exercise_asyncio(lane)
            return {'pid': os.getpid(), 'placement': native_console_placement(),
                    'inventory': native_output_inventory('graph-progress'), 'path': owner.path}

    windows_fixture_hooks.configure = configure


def control(method='GET', body=None):
    import urllib.request
    url = f"http://127.0.0.1:{os.environ['WORKFLOWY_MCP_HTTP_PORT']}/mcp/_nexus/drain"
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, method=method,
        headers={'Authorization': 'Bearer d2-native-fixture-bearer', 'Content-Type': 'application/json'})
    with urllib.request.urlopen(request, timeout=10) as reply:
        return json.load(reply)


def tool_result(value):
    """The pinned FastMCP parsed result is a dataclass, not a Pydantic model."""
    return {'is_error': value.is_error, 'structured_content': value.structured_content,
            'meta': value.meta, 'content': [block.model_dump(mode='json') for block in value.content]}


async def calls():
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport
    url = f"http://127.0.0.1:{os.environ['WORKFLOWY_MCP_HTTP_PORT']}/mcp"
    async with Client(StreamableHttpTransport(url, headers={'Authorization': 'Bearer d2-native-fixture-bearer'})) as client:
        ping = await client.call_tool('system', {'verb': 'ping', 'params': {}})
        progress = await client.call_tool('d2_graph_progress', {})
        job = await client.call_tool('d2_native_job', {})
        assert not any(item.is_error for item in (ping, progress, job))
        return {'ping': tool_result(ping), 'progress': tool_result(progress), 'job': tool_result(job)}


def wait_ready():
    deadline = time.monotonic() + 120
    while True:
        try:
            snapshot = control()
            if snapshot['phase'] == 'running':
                return snapshot
        except (OSError, ValueError):
            pass
        assert time.monotonic() < deadline, 'fixture target did not become ready'
        time.sleep(.05)


def drain(handle, snapshot):
    root = Path(os.environ['D2_EXIT_CASE_ROOT'])
    reply = control('POST', {'protocol': 1, 'expected_instance_id': snapshot['instance_id']})
    await_file(root / 'drain-observed')
    write_json(root / 'graph-drain-start.json', {'reply': reply, 'old': snapshot, 'qpc': time.perf_counter()})
    (root / 'release-job').write_text('drain began; accepted fixture child may complete')
    code = wait_exit(handle)
    assert code == 0 and (root / 'job-completed').exists()
    return {'actual_handle_exit': code, 'qpc': time.perf_counter(), 'accepted_fixture_child_completed': True}


def viewer():
    root = Path(os.environ['D2_EXIT_CASE_ROOT'])
    path = Path(os.environ['D2_GRAPH_VIEW_FILE'])
    with path.open('rb') as source:
        prefix = source.read()
        write_json(root / 'viewer-paused.json', {'pid': os.getpid(), 'path': str(path),
            'bytes_read': len(prefix), 'sha256': hashlib.sha256(prefix).hexdigest(),
            'qpc': time.perf_counter(), 'file_open_while_paused': True})
        await_file(root / 'release-viewer')


# @beacon[
#   id=windows-launch-graph@caller-holds,
#   role=hold_case: both caller originals stopped after real daemon creation,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Runs unchanged public Start or native shim with actual inherited event mutex guard and pipe sentinels; fills both original pipes only after target creation then witnesses independent HTTP/file/accepted-child drain and actual target exit while an independent file viewer is paused before releasing caller pipes.,
# ]
def hold_case(kind):
    import msvcrt
    import subprocess
    root = Path(os.environ['D2_EXIT_CASE_ROOT'])
    kernel = api()
    pipes = [os.pipe(), os.pipe(), os.pipe()]
    null = os.open(os.devnull, os.O_RDWR)
    guard = os.open(root / 'inherited-guard.lock', os.O_CREAT | os.O_RDWR)
    os.write(guard, b'guard')
    os.lseek(guard, 0, os.SEEK_SET)
    msvcrt.locking(guard, msvcrt.LK_NBLCK, 1)
    event = kernel.CreateEventW(None, True, False, None)
    mutex = kernel.CreateMutexW(None, False, None)
    assert event and mutex
    sentinels = {'event': event, 'mutex': mutex, 'guard': msvcrt.get_osfhandle(guard),
        'extra_pipe': msvcrt.get_osfhandle(pipes[2][1]),
        'caller_stdout': msvcrt.get_osfhandle(pipes[0][1]), 'caller_stderr': msvcrt.get_osfhandle(pipes[1][1])}
    environment = private_environment()
    if kind == 'hold-start':
        wrapper = root / 'graph-public-start.ps1'
        assert wrapper.exists()
        command = [str(Path(os.environ['D2_GRAPH_PWSH'])), '-NoProfile', '-NonInteractive', '-File', str(wrapper)]
    else:
        command = [sys.executable, '-B', '-m', 'workflowy_mcp']
    threads, readers, caller_handle, viewer_handle, target_handle = [], [], None, None, None
    fill_results = [{}, {}]
    try:
        if kind == 'hold-start':
            caller_handle, caller_record = packaged_caller(command, environment,
                [msvcrt.get_osfhandle(null), sentinels['caller_stdout'], sentinels['caller_stderr'], *sentinels.values()])
        else:
            caller_handle, caller_record = owned_process(command, environment=environment, handles=list(sentinels.values()),
                stdin=msvcrt.get_osfhandle(null), stdout=sentinels['caller_stdout'], stderr=sentinels['caller_stderr'],
                flags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP, label='graph-caller')
        deadline = time.monotonic() + 120
        while not list(root.glob('target-*.ready.json')):
            assert time.monotonic() < deadline
            time.sleep(.01)
        ready_path = next(root.glob('target-*.ready.json'))
        early = json.loads(ready_path.read_text())
        target = target_record(early['pid'])
        creator = target_record(target['parent_pid'])
        inherited = compare_objects(creator, sentinels)
        write_json(root / 'caller-inherited-objects.json', inherited)
        assert all(inherited['matches'].values()), inherited
        exclusion = compare_objects(target, sentinels)
        write_json(root / 'target-excluded-objects.json', exclusion)
        assert not exclusion['errors'] and not any(exclusion['matches'].values()), exclusion
        (root / f"target-{target['pid']}.inspected").write_text('earliest object inspection completed')
        target_handle = kernel.OpenProcess(0x101000, False, target['pid'])
        assert target_handle and identity(target_handle, target['pid'])['creation_filetime'] == target['creation_filetime']

        def fill(index):
            fill_results[index]['entered_qpc'] = time.perf_counter()
            try:
                fill_results[index]['written'] = os.write(pipes[index][1], b'F' * (2 * 1024 * 1024))
            except OSError as error:
                fill_results[index]['error'] = repr(error)
            finally:
                fill_results[index]['returned_qpc'] = time.perf_counter()

        for index in (0, 1):
            thread = threading.Thread(target=fill, args=(index,), daemon=True)
            thread.start(); threads.append(thread)
        deadline = time.monotonic() + 10
        while True:
            buffered = []
            for read, _ in pipes[:2]:
                count = w.DWORD()
                assert kernel.PeekNamedPipe(msvcrt.get_osfhandle(read), None, 0, None, ctypes.byref(count), None)
                buffered.append(count.value)
            if all(buffered) and all(thread.is_alive() for thread in threads):
                break
            assert time.monotonic() < deadline
            time.sleep(.01)
        held = {'trigger': str(ready_path), 'after_target_creation': True, 'target': target,
                'buffered': buffered, 'fill_entered': [dict(row) for row in fill_results], 'qpc': time.perf_counter()}
        write_json(root / 'caller-holds-started.json', held)
        snapshot = wait_ready()
        assert snapshot['pid'] == target['pid']
        log = root / 'logs' / f"workflowy-mcp-server-{target['pid']}.log"
        viewer_environment = {**environment, 'D2_GRAPH_VIEW_FILE': str(log), '__PYVENV_LAUNCHER__': sys.executable}
        viewer_handle, viewer_record = owned_process([sys._base_executable, '-B', '-I', '-c',
            'from windows_launch_graph_fixture import viewer; viewer()'], environment=viewer_environment,
            handles=[], stdin=msvcrt.get_osfhandle(null), stdout=msvcrt.get_osfhandle(null), stderr=msvcrt.get_osfhandle(null),
            flags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP, label='graph-viewer')
        await_file(root / 'viewer-paused.json')
        initial_bytes = log.stat().st_size
        responses = asyncio.run(calls())
        progress_bytes = log.stat().st_size
        assert progress_bytes > initial_bytes
        outcome = drain(target_handle, snapshot)
        assert all(thread.is_alive() for thread in threads)
        assert all('returned_qpc' not in row for row in fill_results)
        assert kernel.WaitForSingleObject(viewer_handle, 0) == 258
        write_json(root / 'graph-outcome.json', {'case': kind, 'target': target, 'caller': caller_record, 'actual_creator': creator,
            'snapshot': snapshot, 'responses': responses, 'outcome': outcome,
            'initial_bytes': initial_bytes, 'progress_bytes': progress_bytes,
            'both_original_writes_still_pending_at_actual_target_exit': True,
            'viewer_still_paused_at_actual_target_exit': True, 'viewer': viewer_record,
            'evidence_scope': 'native Windows loopback; accepted fixture child; not real WSL workload'})
        kernel.CloseHandle(target_handle)
        target_handle = None
    finally:
        (root / 'release-viewer').write_text('ordinary viewer release')
        (root / 'release-job').write_text('ordinary fixture child release')
        if target_handle and not (root / 'graph-outcome.json').exists():
            # A failed fixture earns no exit credit. Still give its exact owned
            # target the ordinary drain opportunity before shared cleanup.
            cleanup = {'failed_fixture_only': True}
            try:
                current = control()
                assert current['pid'] == target['pid']
                cleanup['reply'] = control('POST', {'protocol': 1, 'expected_instance_id': current['instance_id']})
                cleanup['exit_code'] = wait_exit(target_handle, 30)
            except Exception as error:
                cleanup['unqualified_cleanup_error'] = repr(error)
            write_json(root / 'graph-failed-cleanup.json', cleanup)
        if target_handle:
            kernel.CloseHandle(target_handle)
        # Only now read the original channels. This cleanup is independent of
        # daemon output; it cannot turn an earlier blocked target into success.
        def read_original(index):
            data = bytearray()
            while True:
                block = os.read(pipes[index][0], 65536)
                if not block:
                    break
                data.extend(block)
            (root / f'caller-original-{index}.bin').write_bytes(data)
        for index in (0, 1):
            reader = threading.Thread(target=read_original, args=(index,), daemon=True)
            reader.start(); readers.append(reader)
        for thread in threads:
            thread.join(timeout=10)
        for _, write in pipes[:2]:
            os.close(write)
        if caller_handle:
            caller_exit = wait_exit(caller_handle, 60)
            write_json(root / 'graph-caller-exit.json', {'code': caller_exit, 'actual_handle': True,
                'pipe_fill': fill_results, 'after_target_exit_proof': (root / 'graph-outcome.json').exists()})
            assert caller_exit == 0
            kernel.CloseHandle(caller_handle)
        if viewer_handle:
            assert wait_exit(viewer_handle, 10) == 0
            kernel.CloseHandle(viewer_handle)
        for reader in readers:
            reader.join(timeout=10)
            assert not reader.is_alive()
        for read, _ in pipes[:2]:
            os.close(read)
        for fd in pipes[2]:
            os.close(fd)
        os.close(null); os.close(guard)
        kernel.CloseHandle(event); kernel.CloseHandle(mutex)


def plant():
    from windows_fixture_runtime import install as record_owner, native_console_placement
    record_owner()
    os.write(1, PLANT)
    root = Path(os.environ['D2_EXIT_CASE_ROOT'])
    write_json(root / (os.environ['D2_GRAPH_PLANT'] + '-placement.json'), {
        'pid': os.getpid(), 'qpc': time.perf_counter(), **native_console_placement()})


def plants():
    import msvcrt
    import subprocess
    root = Path(os.environ['D2_EXIT_CASE_ROOT'])
    rows = []
    with open(os.devnull, 'rb') as null:
        for name, flags in [('invisible-console', subprocess.CREATE_NO_WINDOW), ('default-flag-child', 0)]:
            with (root / (name + '.bin')).open('ab', buffering=0) as output:
                environment = {**private_environment(), 'D2_GRAPH_PLANT': name, '__PYVENV_LAUNCHER__': sys.executable}
                handle, record = owned_process([sys._base_executable, '-B', '-I', '-c',
                    'from windows_launch_graph_fixture import plant; plant()'], environment=environment, handles=[],
                    stdin=msvcrt.get_osfhandle(null.fileno()), stdout=msvcrt.get_osfhandle(output.fileno()),
                    stderr=msvcrt.get_osfhandle(output.fileno()), flags=flags, label=name)
                code = wait_exit(handle)
                api().CloseHandle(handle)
                assert code == 0
                rows.append({'name': name, 'record': record, 'exit_code': code, 'normal_creation_flags': flags})
    write_json(root / 'graph-plants.json', rows)


def driver():
    root = Path(os.environ['D2_EXIT_CASE_ROOT'])
    try:
        case = os.environ['D2_GRAPH_CASE']
        if case == 'plants':
            plants()
        else:
            hold_case(case)
    except BaseException:
        import traceback
        (root / 'graph-driver-traceback.txt').write_text(traceback.format_exc())
        raise


def no_console_oracle(placement):
    oracle = placement['console_oracles']
    assert oracle['get_console_process_list_count'] == 0 and oracle['get_console_process_list_error'] == 6
    assert not oracle['fresh_conout_opened'] and oracle['fresh_conout_error'] in {2, 6}
    assert oracle['no_console']


def verify_graph(root):
    """Check saved graph bytes/identity and the selected detailed workload oracle."""
    result = json.loads((root / 'result.json').read_text(encoding='utf-8-sig'))
    case = result['graph_case']
    if case == 'plants':
        rows = json.loads((root / 'graph-plants.json').read_text())
        assert {row['name'] for row in rows} == {'invisible-console', 'default-flag-child'}
        for row in rows:
            assert row['exit_code'] == 0 and row['record']['user_cpu_100ns'] == 0
            assert not row['record']['station_precheck']['uoi_flags'] & 1
            data = (root / (row['name'] + '.bin')).read_bytes()
            assert data == PLANT
            placement = json.loads((root / (row['name'] + '-placement.json')).read_text())
            assert placement['pid'] == row['record']['pid']
            oracle = placement['console_oracles']
            assert oracle['get_console_process_list_count'] > 0 and oracle['fresh_conout_opened']
            try:
                no_console_oracle(placement)
            except AssertionError:
                pass
            else:
                raise AssertionError('native console plant escaped the independent oracle')
        return {'plants': rows, 'healthy_file_bytes': len(PLANT), 'independent_oracle_rejected_both': True}
    assert case in {'hold-start', 'hold-shim', 'crt', 'dll', 'diagnostics', 'error-hooks', 'asgi-errors', 'session-edges', 'asyncio-errors'}
    outcome = json.loads((root / 'graph-outcome.json').read_text())
    assert outcome['case'] == case
    assert outcome['outcome']['actual_handle_exit'] == 0 and outcome['outcome']['accepted_fixture_child_completed']
    assert outcome['both_original_writes_still_pending_at_actual_target_exit']
    assert outcome['viewer_still_paused_at_actual_target_exit']
    assert outcome['progress_bytes'] > outcome['initial_bytes']
    holds = json.loads((root / 'caller-holds-started.json').read_text())
    assert holds['after_target_creation'] and all(holds['buffered'])
    assert len(holds['fill_entered']) == 2 and all('returned_qpc' not in row for row in holds['fill_entered'])
    assert holds['qpc'] < outcome['outcome']['qpc']
    inherited = json.loads((root / 'caller-inherited-objects.json').read_text())
    excluded = json.loads((root / 'target-excluded-objects.json').read_text())
    expected = {'event', 'mutex', 'guard', 'extra_pipe', 'caller_stdout', 'caller_stderr'}
    assert set(inherited['matches']) == set(excluded['matches']) == expected
    assert set(inherited['sentinel_types']) == set(excluded['sentinel_types']) == expected
    assert inherited['sentinel_types'] == excluded['sentinel_types']
    assert all(inherited['matches'].values()) and not any(excluded['matches'].values()) and not excluded['errors']
    target = outcome['target']
    assert excluded['identity']['creation_filetime'] == target['creation_filetime']
    row = next(row for row in result['targets'] if row['pid'] == target['pid'])
    assert len(result['targets']) == 1 and row['actual_handle_observation'] and row['exit_code'] == 0 and row['post_exit_file_released']
    early = json.loads((root / f"target-{target['pid']}.ready.json").read_text())
    late = json.loads((root / f"late-{target['pid']}.json").read_text())
    no_console_oracle(early); no_console_oracle(late)
    assert late['entered'] and late['managed_retired']
    assert early['channels']['stdout']['file_id_hex'] == early['channels']['stderr']['file_id_hex']
    assert early['read_lifetime_handles'] and early['delete_file_error'] == 32
    data = (root / f"canonical-{target['pid']}.bin").read_bytes()
    dll = None
    if case == 'dll':
        from windows_native_finalizer import verify
        dll = verify(root, row, early, data)
    diagnostic_matrix = None
    if case in {'diagnostics', 'error-hooks', 'asgi-errors', 'session-edges', 'asyncio-errors'}:
        from windows_diagnostic_qualification import verify
        diagnostic_matrix = verify(root, row, data)
    markers = [PROGRESS, MANAGED, f"U02-EXIT-FIRST-OUT:{target['pid']}\n".encode(),
               f"U02-EXIT-FIRST-ERR:{target['pid']}\n".encode(), f"U02-EXIT-LATE:{target['pid']}\n".encode()]
    for marker in markers:
        assert data.count(marker) == 1
    crt_rows = []
    if case == 'crt':
        crt_rows = json.loads((root / f"crt-{target['pid']}.json").read_text())
        assert {(row['library'], row['fd']) for row in crt_rows} == {('ucrtbase', 1), ('ucrtbase', 2), ('msvcrt', 1), ('msvcrt', 2)}
        for row in crt_rows:
            payload = bytes.fromhex(row['payload_hex'])
            assert row['expected_bytes'] == row['actual_bytes'] == len(payload)
            assert row['mode_and_table_unchanged'] and payload.count(b'\n') == row['physical_lfs'] == 0
            assert data.count(payload) == 1
            assert row['file']['file_id_hex'] == early['channels']['stdout']['file_id_hex']
    diagnostics = json.loads((root / f"diagnostics-{target['pid']}.json").read_text())
    assert diagnostics['retained_handler_before_adoption']
    assert set(diagnostics['expected_occurrences']) == set(DIAGNOSTICS)
    diagnostic_rows = []
    for name, marker in DIAGNOSTICS.items():
        assert diagnostics['expected_occurrences'][name] == 1 and data.count(marker) == 1, (name, data.count(marker))
        lines = [line for line in data.splitlines(keepends=True) if marker in line]
        diagnostic_rows.append({'route': name, 'marker_hex': marker.hex(), 'expected': 1, 'actual': data.count(marker),
            'matched_lines_hex': [line.hex() for line in lines], 'matched_line_bytes': sum(map(len, lines)),
            'matched_physical_lfs': sum(line.count(b'\n') for line in lines),
            'matched_lines_sha256': hashlib.sha256(b''.join(lines)).hexdigest()})
    assert data.count(b'U02-GRAPH-CUT') == 0 and data.count(b'U02-GRAPH-DEBUG') == 0
    sample = diagnostics['sample']
    assert not sample['debug_enabled']
    decisions = sample['sources']['fixture.graph.policy']
    for template, decision in [('cut', 'cut'), ('debug', 'debug_muted'), ('keep', 'emitted')]:
        assert decisions[template]['seen'] == 1 and decisions[template][decision] == 1
    return {'case': case, 'pid': target['pid'], 'actual_exit': 0, 'bytes': len(data),
        'lfs': data.count(b'\n'), 'sha256': hashlib.sha256(data).hexdigest(),
        'markers': [{'hex': marker.hex(), 'bytes': len(marker), 'lfs': marker.count(b'\n'),
                     'expected': 1, 'actual': data.count(marker)} for marker in markers],
        'arbitrary_object_exclusion_scope': 'earliest target checkpoint, not suspended pre-resume',
        'diagnostics': diagnostic_rows, 'policy': decisions, 'cached_prefix': sample['file_observation'],
        'crt_rows': crt_rows, 'native_dll': dll, 'diagnostic_matrix': diagnostic_matrix,
        'caller_originals_held_after_creation': True, 'viewer_paused_through_actual_exit': True}
