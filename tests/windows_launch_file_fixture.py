"""TEST ONLY: direct native launch/file graph, including observed suspended cells.

Exact bindings are exercised separately from source-identical observational
seams. No observer changes a product flag, handle list, argv or environment.
Failure conditions are real locks/paths on owned files, not mocked Win32 calls.
"""
from __future__ import annotations

import atexit
import ctypes
from ctypes import wintypes as w
import hashlib
import json
import os
from pathlib import Path
import sys
import time

SCENARIOS = ('normal', 'collision', 'rename-handle', 'locked-collision', 'lifetime', 'open', 'acl')
OUT = b'U02-FILE-OUT\x00\xff\n'
ERR = b'U02-FILE-ERR\xfe\n'
MANAGED = b'U02-FILE-MANAGED\n'
LATE = b'U02-FILE-LATE\xfd\n'
OLD = b'U02-COLLIDED-OLD\x00\xff\n'
OBJECT_NAMES = ('event', 'mutex', 'semaphore', 'waitable_timer', 'job', 'section', 'io_completion',
                'guard', 'pipe_read', 'pipe_write')
NATIVE_OBJECT_NAMES = OBJECT_NAMES[:7]
OBJECT_PROBE_ARGUMENTS = ('argument Ω 🗡️ with spaces', '', 'quote " and backslash \\ and = equals', '尾部')
OBJECT_PROBE_ENVIRONMENT = {
    'D2_NATIVE_OBJECT_PROBE': 'Ω 🗡️ = value with spaces',
    'D2_NATIVE_OBJECT_EMPTY': '',
    'D2_NATIVE_OBJECT_COMPLEX': 'leading = equals, quote " and backslash \\ with 雪',
}


def write_json(path, value):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, indent=2), encoding='utf-8')
    temporary.replace(path)


def wait_file(path):
    deadline = time.monotonic() + 120
    while not path.exists():
        if time.monotonic() >= deadline:
            raise AssertionError(f'owned file-graph observation did not arrive: {path}')
        time.sleep(.01)


def native_api():
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    signatures = {
        'OpenProcess': (w.HANDLE, [w.DWORD, w.BOOL, w.DWORD]),
        'GetCurrentProcess': (w.HANDLE, []),
        'GetCurrentProcessId': (w.DWORD, []),
        'GetProcessId': (w.DWORD, [w.HANDLE]),
        'GetThreadId': (w.DWORD, [w.HANDLE]),
        'GetProcessTimes': (w.BOOL, [w.HANDLE] + [ctypes.POINTER(ctypes.c_uint64)] * 4),
        'QueryFullProcessImageNameW': (w.BOOL, [w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD)]),
        'ReadProcessMemory': (w.BOOL, [w.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]),
        'DuplicateHandle': (w.BOOL, [w.HANDLE, w.HANDLE, w.HANDLE, ctypes.POINTER(w.HANDLE), w.DWORD, w.BOOL, w.DWORD]),
        'GetFileType': (w.DWORD, [w.HANDLE]),
        'GetFileInformationByHandleEx': (w.BOOL, [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]),
        'GetFinalPathNameByHandleW': (w.DWORD, [w.HANDLE, w.LPWSTR, w.DWORD, w.DWORD]),
        'GetHandleInformation': (w.BOOL, [w.HANDLE, ctypes.POINTER(w.DWORD)]),
        'SetHandleInformation': (w.BOOL, [w.HANDLE, w.DWORD, w.DWORD]),
        'GetStdHandle': (w.HANDLE, [w.DWORD]),
        'SetStdHandle': (w.BOOL, [w.DWORD, w.HANDLE]),
        'CloseHandle': (w.BOOL, [w.HANDLE]),
    }
    for name, (restype, arguments) in signatures.items():
        function = getattr(kernel, name)
        function.restype, function.argtypes = restype, arguments
    return kernel


def file_identity(kernel, handle):
    if kernel.GetFileType(handle) != 1:
        return None
    data = ctypes.create_string_buffer(24)
    if not kernel.GetFileInformationByHandleEx(handle, 18, data, len(data)):
        raise ctypes.WinError(ctypes.get_last_error())
    path = ctypes.create_unicode_buffer(32768)
    if not kernel.GetFinalPathNameByHandleW(handle, path, len(path), 0):
        raise ctypes.WinError(ctypes.get_last_error())
    return {'file_id_hex': data.raw.hex(), 'path': path.value}


# @beacon[
#   id=windows-launch-file@suspended-snapshot,
#   role=snapshot: exact-owned suspended native handle and parameter observation,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Validates exact owned birth/image before read-only remote handle and complete initial-parameter reads; retains full environment bytes plus zero user CPU standard slots file rights inheritance command and venv identity before resume without relocation or changed product flags.,
# ]
def snapshot(pid, birth, image, destination):
    """Read only a recorded owned process; this observer never changes it."""
    kernel = native_api()
    process = kernel.OpenProcess(0x1450, False, pid)
    if not process:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        times = [ctypes.c_uint64() for _ in range(4)]
        assert kernel.GetProcessTimes(process, *(ctypes.byref(value) for value in times))
        actual_image, length = ctypes.create_unicode_buffer(32768), w.DWORD(32768)
        assert kernel.QueryFullProcessImageNameW(process, 0, actual_image, ctypes.byref(length))
        assert times[0].value == birth and actual_image.value.casefold() == image.casefold()
        ntdll = ctypes.WinDLL('ntdll')
        query = ntdll.NtQueryInformationProcess
        query.argtypes = [w.HANDLE, w.ULONG, ctypes.c_void_p, w.ULONG, ctypes.POINTER(w.ULONG)]
        query.restype = w.LONG
        assert ctypes.sizeof(ctypes.c_void_p) == 8, 'this admitted rig is Windows x64'
        basic = (ctypes.c_size_t * 6)()
        assert query(process, 0, basic, ctypes.sizeof(basic), None) >= 0

        def read(address, size):
            data = ctypes.create_string_buffer(size)
            count = ctypes.c_size_t()
            assert kernel.ReadProcessMemory(process, address, data, size, ctypes.byref(count)) and count.value == size
            return data.raw

        parameters = int.from_bytes(read(basic[1] + 0x20, 8), 'little')
        initial = read(parameters, 0x90)
        slots = {name: int.from_bytes(initial[offset:offset + 8], 'little')
                 for name, offset in (('stdin', 0x20), ('stdout', 0x28), ('stderr', 0x30))}

        def unicode(offset):
            length = int.from_bytes(initial[offset:offset + 2], 'little')
            pointer = int.from_bytes(initial[offset + 8:offset + 16], 'little')
            return read(pointer, length).decode('utf-16-le', 'surrogatepass')

        environment_pointer = int.from_bytes(initial[0x80:0x88], 'little')
        environment = bytearray()
        # Read the owned initial environment one WCHAR at a time so no page
        # beyond its terminator is presumed accessible. No live environment read.
        for offset in range(0, 2 * 1024 * 1024, 2):
            pair = read(environment_pointer + offset, 2)
            environment.extend(pair)
            if environment.endswith(b'\0\0\0\0'):
                break
        else:
            raise AssertionError('owned environment terminator not observed')
        env_entries = environment.decode('utf-16-le', 'surrogatepass').rstrip('\0').split('\0')
        hook = [entry for entry in env_entries if entry.upper().startswith('__PYVENV_LAUNCHER__=')]

        class HandleEntry(ctypes.Structure):
            _fields_ = [(name, ctypes.c_size_t) for name in ('handle', 'handle_count', 'pointer_count')] + [
                (name, w.ULONG) for name in ('granted_access', 'object_type_index', 'handle_attributes', 'reserved')]

        size = 65536
        while True:
            buffer = ctypes.create_string_buffer(size)
            required = w.ULONG()
            status = query(process, 51, buffer, size, ctypes.byref(required))
            if status >= 0:
                break
            assert status & 0xffffffff in {0xc0000004, 0x80000005}
            size = max(size * 2, required.value)
        count = ctypes.c_size_t.from_buffer(buffer).value
        offset = 2 * ctypes.sizeof(ctypes.c_size_t)
        assert offset + count * ctypes.sizeof(HandleEntry) <= size
        handles = []
        for index in range(count):
            item = HandleEntry.from_buffer_copy(buffer, offset + index * ctypes.sizeof(HandleEntry))
            duplicate = w.HANDLE()
            assert kernel.DuplicateHandle(process, item.handle, kernel.GetCurrentProcess(), ctypes.byref(duplicate), 0, False, 2)
            try:
                row = {name: getattr(item, name) for name, _ in HandleEntry._fields_}
                row.update(file_type=kernel.GetFileType(duplicate))
                identity = file_identity(kernel, duplicate)
                if identity:
                    row.update(identity)
                handles.append(row)
            finally:
                kernel.CloseHandle(duplicate)
        result = {'pid': pid, 'creation_filetime': birth, 'image': actual_image.value,
            'user_cpu_100ns': times[3].value, 'kernel_cpu_100ns': times[2].value,
            'std_slots': slots, 'handles': handles, 'command': unicode(0x70),
            'image_path_parameter': unicode(0x60), 'cwd': unicode(0x38), 'child_venv_hook': hook,
             'environment_sha256': hashlib.sha256(environment).hexdigest(),
            'environment_utf16_hex': environment.hex(), 'environment_entries': env_entries,
             'read_only_initial_parameters': True, 'before_resume': True}
        write_json(Path(destination), result)
        return result
    finally:
        kernel.CloseHandle(process)


# @beacon[
#   id=windows-launch-file@object-snapshot,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Duplicates exact birth/image-validated parent sentinels and uses the existing generic comparison owner for positive parent and suspended target or running child scans; no pipe-name query relocation CPU fabrication or product flag change.,
# ]
def object_snapshot(pid, birth, image, specification, destination, *, suspended=True):
    """Compare exact-parent objects with a suspended target or a running held child."""
    from windows_launch_graph_fixture import api, compare_objects, identity
    spec = json.loads(Path(specification).read_text(encoding='utf-8-sig'))
    kernel = api()
    parent = spec['parent']
    process = kernel.OpenProcess(0x1440, False, parent['pid'])
    copied = {}
    try:
        actual = identity(process, parent['pid'])
        assert actual['creation_filetime'] == parent['creation_filetime']
        assert actual['executable'].casefold() == parent['executable'].casefold()
        for name, original in spec['sentinels'].items():
            handle = w.HANDLE()
            assert kernel.DuplicateHandle(process, original, kernel.GetCurrentProcess(), ctypes.byref(handle), 0, False, 2)
            copied[name] = handle.value
        positive = compare_objects(parent, copied)
        target = compare_objects({'pid': pid, 'creation_filetime': birth, 'executable': image}, copied)
        assert all(positive['matches'].values()) and not positive['errors']
        assert not target['errors']
        if suspended:
            assert target['identity']['user_cpu_100ns'] == 0
        write_json(Path(destination), {'parent_positive': positive, 'target': target,
            'before_original_resume': suspended,
            'observation_kind': 'suspended-before-original-resume' if suspended else 'running-child-before-release',
            'names': sorted(copied)})
    finally:
        for handle in copied.values():
            kernel.CloseHandle(handle)
        kernel.CloseHandle(process)


# @beacon[
#   id=windows-launch-file@object-sentinels,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Creates and persists ten inheritable exact-parent native sentinels for observed bindings or the actual public shim; callers retain the returned handles through target creation so independent comparison can require parent positives and target exclusions.,
# ]
def create_object_sentinels(case):
    """Create the common ten-class object probe in its future creator process."""
    import msvcrt
    from windows_launch_graph_fixture import api, identity
    case = Path(case)
    kernel = native_api()
    object_api = api()
    signatures = {
        'CreateSemaphoreW': (w.HANDLE, [ctypes.c_void_p, w.LONG, w.LONG, w.LPCWSTR]),
        'CreateWaitableTimerW': (w.HANDLE, [ctypes.c_void_p, w.BOOL, w.LPCWSTR]),
        'CreateJobObjectW': (w.HANDLE, [ctypes.c_void_p, w.LPCWSTR]),
        'CreateFileMappingW': (w.HANDLE, [w.HANDLE, ctypes.c_void_p, w.DWORD, w.DWORD, w.DWORD, w.LPCWSTR]),
        'CreateIoCompletionPort': (w.HANDLE, [w.HANDLE, w.HANDLE, w.HANDLE, w.DWORD]),
    }
    for name, (result, arguments) in signatures.items():
        function = getattr(object_api, name)
        function.restype, function.argtypes = result, arguments
    object_handles = {
        'event': object_api.CreateEventW(None, True, False, None),
        'mutex': object_api.CreateMutexW(None, False, None),
        'semaphore': object_api.CreateSemaphoreW(None, 1, 1, None),
        'waitable_timer': object_api.CreateWaitableTimerW(None, True, None),
        'job': object_api.CreateJobObjectW(None, None),
        'section': object_api.CreateFileMappingW(w.HANDLE(-1).value, None, 4, 0, 4096, None),
        'io_completion': object_api.CreateIoCompletionPort(w.HANDLE(-1).value, None, None, 1),
    }
    object_fds = []
    pipe = os.pipe()
    object_fds.extend(pipe)
    object_handles.update(pipe_read=msvcrt.get_osfhandle(pipe[0]), pipe_write=msvcrt.get_osfhandle(pipe[1]))
    guard = os.open(case / 'sentinel-guard.lock', os.O_CREAT | os.O_RDWR)
    object_fds.append(guard)
    os.write(guard, b'G')
    os.lseek(guard, 0, os.SEEK_SET)
    msvcrt.locking(guard, msvcrt.LK_NBLCK, 1)
    object_handles['guard'] = msvcrt.get_osfhandle(guard)
    assert all(object_handles.values()) and set(object_handles) == set(OBJECT_NAMES)
    for handle in object_handles.values():
        assert kernel.SetHandleInformation(handle, 1, 1)
    spec = {'parent': identity(kernel.GetCurrentProcess(), os.getpid()), 'sentinels': object_handles}
    write_json(case / 'objects.json', spec)
    return object_handles, object_fds


def late(case, owner):
    from windows_fixture_runtime import native_console_placement
    os.write(2, LATE)
    write_json(case / 'late.json', {'entered': True, 'managed_retired': owner._finalized,
        'worker_alive': owner.file_thread.is_alive(), **native_console_placement()})


# @beacon[
#   id=windows-launch-file@target,
#   role=target: actual interpreter file and child-exclusion fixture,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Uses inherited native slots unchanged for exact binary append after seek and managed adoption; records actual venv placement early/running/late console facts plus real explicit-NUL child file and arbitrary-object censuses before ordinary release and natural exit with original file handles retained.,
# ]
def target():
    import msvcrt
    import subprocess
    from windows_fixture_runtime import native_console_placement, native_output_inventory
    from windows_output_qualification import file_graph
    from workflowy_mcp.daemon_output import install_daemon_output
    case = Path(os.environ['D2_FILE_CASE_ROOT'])
    kernel = native_api()
    row = {'pid': os.getpid(), 'executable': sys.executable, 'base_executable': sys._base_executable,
        'prefix': sys.prefix, 'cwd': os.getcwd(), 'argv': sys.argv, 'python': sys.version,
        'server_imported': 'workflowy_mcp.server' in sys.modules, **native_console_placement()}
    regular = kernel.GetFileType(kernel.GetStdHandle((-12) & 0xffffffff)) == 1
    row['regular_file'] = regular
    if regular and os.environ.get('D2_FILE_SCENARIO') != 'lifetime':
        row.update(file_graph())
    elif regular:
        # This deliberate no-read-sharing condition is the lifetime-open fault.
        # Do not manufacture a successful viewer/read-lifetime observation.
        inventory_name = native_output_inventory('file-no-read-sharing')
        inventory = json.loads((Path(os.environ['NEXUS_FIXTURE_SCRATCH']) / inventory_name).read_text())
        by_handle = {item['handle']: item for item in inventory['process_handles']}
        channels = {}
        for name, number in (('stdout', -11), ('stderr', -12)):
            value = kernel.GetStdHandle(number & 0xffffffff)
            channels[name] = {**by_handle[value], **file_identity(kernel, value)}
        row.update(channels=channels, read_lifetime_handles=[], ordinary_live_read_error='not attempted: deliberate read-sharing denial')
    else:
        row['std_file_types'] = {name: kernel.GetFileType(kernel.GetStdHandle(number & 0xffffffff))
            for name, number in (('stdout', -11), ('stderr', -12))}
    write_json(case / 'target.ready.json', row)
    wait_file(case / 'target.go')
    # FILE_APPEND_DATA must defeat an explicit position reset. No replacement
    # handle, CRT table or std slot is installed by this target.
    if regular:
        os.lseek(1, 0, os.SEEK_SET)
    assert os.write(1, OUT) == len(OUT)
    if regular:
        os.lseek(2, 0, os.SEEK_SET)
    assert os.write(2, ERR) == len(ERR)
    owner = install_daemon_output()
    atexit.register(late, case, owner)
    # Register the late witness before the finalizer in atexit's LIFO order.
    atexit.unregister(owner.finalize)
    atexit.register(owner.finalize)
    owner.submit(MANAGED, source_id='fixture.file', template_id='managed')
    owner.drain()
    child = subprocess.Popen([sys._base_executable, '-B', '-I', __file__, 'child'],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        close_fds=True, creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
    if os.environ['D2_FILE_SCENARIO'] == 'objects':
        wait_file(case / 'child.json')
        child_record = json.loads((case / 'child.json').read_text(encoding='utf-8-sig'))
        object_snapshot(child.pid, child_record['creation_filetime'], child_record['executable'],
            case / 'objects.json', case / 'child-objects.json', suspended=False)
        (case / 'child.go').write_text('running child object census retained; ordinary child release')
    assert child.wait(timeout=60) == 0
    running_inventory = native_output_inventory('file-running')
    write_json(case / 'running.json', {'pid': os.getpid(), 'capture_errors': owner.capture_errors,
        'path': owner.path, 'child_pid': child.pid, 'inventory': running_inventory,
        'stdout_crt_handle': msvcrt.get_osfhandle(1), 'stderr_crt_handle': msvcrt.get_osfhandle(2),
        **native_console_placement()})


def child():
    from windows_fixture_runtime import install, native_output_inventory
    from windows_launch_graph_fixture import identity
    install()
    kernel = native_api()
    root = Path(os.environ['NEXUS_FIXTURE_SCRATCH'])
    case = Path(os.environ['D2_FILE_CASE_ROOT'])
    inventory_name = native_output_inventory('file-child')
    inventory = json.loads((root / inventory_name).read_text())
    identities = [file_identity(kernel, item['handle']) for item in inventory['process_handles']]
    write_json(case / 'child.json', {'pid': os.getpid(), 'parent_pid': os.getppid(),
        **identity(kernel.GetCurrentProcess(), os.getpid()),
        'file_ids': [item['file_id_hex'] for item in identities if item],
        'inventory': inventory_name, 'console_oracles': inventory['console_oracles'],
        'station': inventory['station'], 'desktop': inventory['desktop'], 'uoi_flags': inventory['uoi_flags']})
    if os.environ['D2_FILE_SCENARIO'] == 'objects':
        wait_file(case / 'child.go')


# @beacon[
#   id=windows-launch-file@python-cases,
#   role=python_cases: observed actual ctypes binding cases,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Uses thin native-method observers for selected path faults actual owned-directory ACL denial or the expanded suspended arbitrary-object parameter and running-child graph while preserving current ctypes launch flags handles parent outputs and actual process-handle exits; comparisons include positive exact-parent witnesses and ten named object classes.,
# ]
def python_cases(scenarios=SCENARIOS):
    """The actual ctypes implementation with only ordered native observers."""
    from workflowy_mcp import daemon_launch as launch
    kernel = native_api()
    root = Path(os.environ['D2_FILE_ROOT'])
    parent_hook = os.environ.get('__PYVENV_LAUNCHER__')
    results = []
    for scenario in scenarios:
        case = root / ('python-' + scenario)
        case.mkdir()
        directory = case / 'logs'
        if scenario == 'open':
            directory.write_bytes(b'owned path is a file, not a directory')
        sentinels, originals, locks = [], {}, []
        object_handles, object_fds = {}, []
        probe = launch._WindowsAPI()
        for name, number in (('stdout', -11), ('stderr', -12), ('extra', None)):
            path = case / ('parent-' + name + '.bin')
            value = probe.open_file(str(path), 0xc0000000, 3, inherit=True, creation=1)
            sentinels.append({'handle': value, 'file_id_hex': file_identity(kernel, value)['file_id_hex']})
            if number is not None:
                originals[number] = kernel.GetStdHandle(number & 0xffffffff)
                assert kernel.SetStdHandle(number & 0xffffffff, value)
        process_info = {}
        acl_backup = None
        acl_evidence = {}
        if scenario == 'acl':
            import csv
            import subprocess
            directory.mkdir(parents=True, exist_ok=True)
            identity_rows = list(csv.reader(subprocess.check_output(['whoami', '/user', '/fo', 'csv'], text=True).splitlines()))
            acl_sid = identity_rows[1][1]
            acl_backup = case / 'acl-backup.txt'
            subprocess.run(['icacls', str(directory), '/save', str(acl_backup), '/c'], check=True,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            original_sddl = acl_backup.read_text(encoding='utf-16-le').splitlines()[-1]
            # Only append data is denied, never WRITE_DAC/WRITE_OWNER/DELETE:
            # the owned ACL must remain restorable without elevation or lockout.
            subprocess.run(['icacls', str(directory), '/deny', f'*{acl_sid}:WD'], check=True,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            acl_evidence = {'binding': 'python', 'sid': acl_sid, 'original_sddl': original_sddl,
                            'backup_sha256': hashlib.sha256(acl_backup.read_bytes()).hexdigest()}
        if scenario == 'objects':
            object_handles, object_fds = create_object_sentinels(case)

        class Observed(launch._WindowsAPI):
            def open_file(self, path, access, share, **kwargs):
                if access & 1 and scenario == 'lifetime' and path != 'NUL':
                    locks.append(probe.open_file(path, 4, 2))
                value = super().open_file(path, access, share, **kwargs)
                if kwargs.get('creation') == 1 and scenario == 'rename-handle':
                    locks.append(probe.open_file(path, 1, 3))
                return value

            def create_process(self, base, argv, cwd, env, handles):
                answer = super().create_process(base, argv, cwd, env, handles)
                pid, process, thread = answer
                times = [ctypes.c_uint64() for _ in range(4)]
                assert kernel.GetProcessTimes(process, *(ctypes.byref(item) for item in times))
                process_info.update(pid=pid, birth=times[0].value, process=process, thread=thread)
                # The unlimited inherited fixture job owns this child before any
                # observer can fail; persist the exact creation handle immediately.
                write_json(case / 'created.json', {'pid': pid, 'creation_filetime': times[0].value,
                 'image': base, 'actual_process_handle': process, 'primary_thread_handle': thread,
                    'primary_thread_id': kernel.GetThreadId(thread),
                    'before_resume': True, 'creation_flags_unchanged': True})
                snapshot(pid, times[0].value, base, case / 'created-snapshot.json')
                if scenario == 'objects':
                    write_json(case / 'create-request.json', {'base': base, 'argv': argv, 'cwd': cwd, 'environment': env})
                    object_snapshot(pid, times[0].value, base, case / 'objects.json', case / 'created-objects.json')
                if scenario in {'collision', 'locked-collision'}:
                    old = directory / f'workflowy-mcp-server-{pid}.log'
                    old.write_bytes(OLD)
                    if scenario == 'locked-collision':
                        locks.append(probe.open_file(str(old), 1, 3))
                return answer

            def resume(self, thread):
                snapshot(process_info['pid'], process_info['birth'], sys._base_executable, case / 'suspended.json')
                if scenario == 'objects':
                    object_snapshot(process_info['pid'], process_info['birth'], sys._base_executable,
                        case / 'objects.json', case / 'suspended-objects.json')
                return super().resume(thread)

        environment = {**os.environ, 'D2_FILE_CASE_ROOT': str(case), 'D2_FILE_SCENARIO': scenario,
             'WORKFLOWY_LOG_DIR': str(directory)}
        argv = [sys.executable, '-m', 'windows_launch_file_fixture']
        if scenario == 'objects':
            environment.update(OBJECT_PROBE_ENVIRONMENT)
            argv.extend(OBJECT_PROBE_ARGUMENTS)
        descriptor = None
        try:
            descriptor = launch.launch_daemon(sys._base_executable, sys.executable,
                argv, cwd=str(root), env=environment,
                log_directory=str(directory), _kernel=Observed())
            write_json(case / 'descriptor.json', {'pid': descriptor.pid, 'path': descriptor.log_path,
                'logging_error': descriptor.logging_error, 'actual_process_handle': descriptor._process,
                'binding': 'python', 'scenario': scenario, 'observation_kind': 'native-method-observers'})
            if scenario == 'acl':
                error_text = descriptor.logging_error or ''
                acl_evidence['winerror'] = 5 if ('WinError 5' in error_text or '0x80070005' in error_text.lower()
                    or 'access is denied' in error_text.lower()) else None
            wait_file(case / 'target.ready.json')
            (case / 'target.go').write_text('exact owned pre-resume and earliest facts retained')
            deadline = time.monotonic() + 120
            while (code := descriptor.poll()) is None:
                assert time.monotonic() < deadline, 'fixture process-exit observation budget exceeded'
                time.sleep(.01)
            assert code == 0
            for handle in locks:
                probe.close(handle)
            locks.clear()
            released = False
            if descriptor.log_path:
                path = Path(descriptor.log_path)
                data = path.read_bytes()
                path.rename(path.with_suffix('.release-check'))
                path.with_suffix('.release-check').rename(path)
                released = True
                (case / 'canonical.bin').write_bytes(data)
            row = json.loads((case / 'descriptor.json').read_text())
            row.update(exit_code=code, actual_handle_observation=True, post_exit_file_released=released,
                creation_filetime=process_info['birth'], image=sys._base_executable,
                parent_hook_before=parent_hook, parent_hook_after=os.environ.get('__PYVENV_LAUNCHER__'),
                sentinel_ids=[item['file_id_hex'] for item in sentinels],
                parent_std_unchanged=all(kernel.GetStdHandle(number & 0xffffffff) == sentinels[index]['handle']
                    for index, number in enumerate((-11, -12))))
            results.append(row)
            write_json(root / 'python-results.json', results)
        finally:
            for number, original in originals.items():
                kernel.SetStdHandle(number & 0xffffffff, original)
            for item in sentinels:
                probe.close(item['handle'])
            for handle in locks:
                probe.close(handle)
            for name in NATIVE_OBJECT_NAMES:
                if name in object_handles:
                    kernel.CloseHandle(object_handles[name])
            for fd in object_fds:
                os.close(fd)
            if scenario == 'acl' and acl_backup is not None and acl_backup.exists():
                subprocess.run(['icacls', str(directory), '/reset', '/c'], check=True,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                after = case / 'acl-after.txt'
                subprocess.run(['icacls', str(directory), '/save', str(after), '/c'], check=True,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                current_sddl = next(line for line in after.read_text(encoding='utf-16-le').splitlines()
                                    if line.startswith('D:'))
                acl_evidence['restored_sddl_equal'] = current_sddl == acl_evidence['original_sddl']
                assert acl_evidence['restored_sddl_equal']
                acl_evidence['restored'] = True
                write_json(case / 'acl-evidence.json', acl_evidence)
            if descriptor:
                descriptor.close()


# @beacon[
#   id=windows-launch-file@launch-fault-cases,
#   role=launch_fault_cases: actual ctypes create-to-resume fault cells,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Drives the unchanged ctypes binding through a real nonexistent-interpreter CreateProcessW failure and one labelled injected resume failure; records the existing technical errors, terminated-never-resumed child identity with zero user CPU, exact parent handle close bookkeeping and the product-rule file removal without changing product flags or API calls.,
# ]
def launch_fault_cases(root=None):
    """Actual create-to-resume launch faults; observation seams only, no edits."""
    from workflowy_mcp import daemon_launch as launch
    kernel = native_api()
    root = Path(root or os.environ['D2_LAUNCH_FAULT_ROOT'])
    results = []
    for kind in ('create-failure', 'resume-failure'):
        case = root / ('python-' + kind)
        case.mkdir(parents=True, exist_ok=True)
        directory = case / 'logs'
        missing = case / 'missing-interpreter' / 'python.exe'
        opened, closed, removed, child_handles = [], [], [], []
        record = {'binding': 'python', 'kind': kind, 'observation_kind': 'native-method-observers'}

        class Observed(launch._WindowsAPI):
            def open_file(self, path, access, share, **kwargs):
                value = super().open_file(path, access, share, **kwargs)
                opened.append({'handle': value, 'path': path, 'access': access,
                               'creation': kwargs.get('creation')})
                return value

            def duplicate(self, handle, **kwargs):
                value = super().duplicate(handle, **kwargs)
                if kwargs.get('target') is None:
                    opened.append({'handle': value, 'path': None, 'duplicate_of': handle})
                else:
                    child_handles.append(value)
                return value

            def close(self, handle):
                if handle:
                    closed.append(handle)
                return super().close(handle)

            def remove_file(self, path):
                removed.append(path)
                return super().remove_file(path)

            def create_process(self, base, argv, cwd, env, handles):
                answer = super().create_process(base, argv, cwd, env, handles)
                pid, process, thread = answer
                # The binding owns and must close these two creation handles too.
                opened.append({'handle': thread, 'path': None, 'creation_handle': 'thread'})
                opened.append({'handle': process, 'path': None, 'creation_handle': 'process'})
                times = [ctypes.c_uint64() for _ in range(4)]
                assert kernel.GetProcessTimes(process, *(ctypes.byref(item) for item in times))
                own = kernel.OpenProcess(0x00100000 | 0x1000, False, pid)
                assert own, 'cannot retain an own observation handle for the suspended child'
                record.update(pid=pid, birth=times[0].value,
                              own_observation_handle=own)
                write_json(case / 'created.json', {'pid': pid, 'creation_filetime': times[0].value,
                    'image': base, 'before_resume': True, 'observation': 'fixture own handle'})
                return answer

            def resume(self, thread):
                if kind == 'resume-failure':
                    # The one labelled injected failure, before any ResumeThread.
                    raise RuntimeError('D2 labelled injected resume failure in the create-to-resume window')
                return super().resume(thread)

        error = None
        try:
            base = str(missing) if kind == 'create-failure' else sys._base_executable
            launch.launch_daemon(base, sys.executable,
                [sys.executable, '-B', '-I', '-m', 'windows_launch_file_fixture'], cwd=str(case),
                env={**os.environ, 'D2_LAUNCH_FAULT_KIND': kind}, log_directory=str(directory),
                _kernel=Observed())
            raise AssertionError(f'{kind}: launch_daemon unexpectedly succeeded')
        except OSError as failure:
            assert kind == 'create-failure', f'{kind} raised an OS error: {failure}'
            error = {'type': type(failure).__name__, 'winerror': failure.winerror,
                     'strerror': failure.strerror, 'message': str(failure)}
        except RuntimeError as failure:
            assert kind == 'resume-failure', f'{kind} raised {failure}'
            error = {'type': type(failure).__name__, 'message': str(failure),
                     'labelled_injected_resume_failure': True}
        finally:
            own = record.pop('own_observation_handle', None)
            if own is not None:
                assert kernel.WaitForSingleObject(own, 10000) == 0, 'terminated child handle never signalled'
                code = ctypes.c_uint32()
                assert kernel.GetExitCodeProcess(own, ctypes.byref(code))
                times = [ctypes.c_uint64() for _ in range(4)]
                assert kernel.GetProcessTimes(own, *(ctypes.byref(item) for item in times))
                fresh = kernel.OpenProcess(0x1000, False, record['pid'])
                fresh_created = None
                if fresh:
                    fresh_times = [ctypes.c_uint64() for _ in range(4)]
                    assert kernel.GetProcessTimes(fresh, *(ctypes.byref(item) for item in fresh_times))
                    fresh_created = fresh_times[0].value == record['birth']
                    kernel.CloseHandle(fresh)
                record.update(terminated_child={'exited': True, 'exit_code': code.value,
                    'user_cpu_100ns': times[3].value, 'kernel_cpu_100ns': times[2].value,
                    'creation_filetime_still_exact': times[0].value == record['birth'],
                    'never_resumed': True, 'fresh_open_same_birth': fresh_created})
                kernel.CloseHandle(own)
        from collections import Counter
        opens, closes = Counter(item['handle'] for item in opened), Counter(closed)
        record.update(error=error, opened=opened, closed=closed,
            handle_bookkeeping={'opened': len(opened), 'closed': len(closed),
                               'every_handle_closed_exactly_once': opens == closes},
            removed_files=removed,
            duplicated_into_child=[handle for handle in child_handles])
        names = sorted(path.name for path in directory.glob('*')) if directory.exists() else []
        record['directory_after'] = names
        write_json(case / 'launch-fault.json', record)
        results.append(record)
    write_json(root / 'launch-fault-results.json', results)


# @beacon[
#   id=windows-launch-file@verify-launch-faults,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Independently requires the existing technical create error with no child and a fully released pending name on both bindings, the terminated-never-resumed zero-CPU child with exact-handle close bookkeeping and product-rule file removal on resume failure, and the stated honest C-sharp resume-failure limit; never a full-volume storage or other-creator pass.,
# ]
def verify_launch_fault_cases(root):
    """Saved-record launch-fault oracle, independent of native collection."""
    root = Path(root)
    rows = json.loads((root / 'launch-fault-results.json').read_text(encoding='utf-8-sig'))
    powershell = json.loads((root / 'launch-fault-powershell.json').read_text(encoding='utf-8-sig'))
    by_key = {(row['binding'], row['kind']): row for row in rows + powershell}
    assert ('python', 'create-failure') in by_key and ('python', 'resume-failure') in by_key
    assert ('powershell', 'create-failure') in by_key and ('powershell', 'resume-failure') in by_key
    totals = []
    for binding in ('python', 'powershell'):
        row = by_key[(binding, 'create-failure')]
        case = root / (binding + '-create-failure')
        assert row['error'] and not (case / 'created.json').exists(), 'a child existed despite creation failure'
        if binding == 'python':
            assert row['error']['type'] == 'FileNotFoundError' and row['error']['winerror'] in (2, 3)
            book = row['handle_bookkeeping']
            assert book['every_handle_closed_exactly_once'] and book['opened'] == book['closed'] >= 4
            assert not row['duplicated_into_child']
        else:
            assert 'CreateProcessW failed for' in row['error']['message']
            assert row['error']['native_error'] in (2, 3)
            stages = [json.loads(line) for line in (case / 'observed-stages.jsonl').read_text(encoding='utf-8-sig').splitlines() if line.strip()]
            assert [item['stage'] for item in stages] == ['opened'], stages
            assert row['pending_name_recreated_after_failure']
            assert row['removed_files'] and all(name.endswith('.log.tmp') for name in row['removed_files'])
        assert not [name for name in row['directory_after'] if name.endswith(('.log', '.log.tmp'))], \
            'an unused pending or bound log file survived a failed creation'
        totals.append({'binding': binding, 'kind': 'create-failure', 'error': row['error'],
                       'no_child': True, 'pending_removed_by_product_rule': True,
                       'parent_handles_closed_exactly_once': row['handle_bookkeeping']
                           if binding == 'python' else 'C# finally-owned; pending-name recreation witnessed'})
    row = by_key[('python', 'resume-failure')]
    case = root / 'python-resume-failure'
    child = json.loads((case / 'created.json').read_text(encoding='utf-8-sig'))
    assert row['error']['labelled_injected_resume_failure'] and 'D2 labelled injected resume failure' in row['error']['message']
    assert row['pid'] == child['pid'] and row['birth'] == child['creation_filetime']
    terminated = row['terminated_child']
    assert terminated['exited'] and terminated['exit_code'] == 1 and terminated['never_resumed']
    assert terminated['user_cpu_100ns'] == 0 and terminated['creation_filetime_still_exact']
    book = row['handle_bookkeeping']
    assert book['every_handle_closed_exactly_once'] and book['opened'] == book['closed'] >= 5
    assert len(row['duplicated_into_child']) == 1
    canonical = f"workflowy-mcp-server-{row['pid']}.log"
    assert any(name.replace('\\', '/').endswith(canonical) or name.endswith('.log.tmp')
               for name in row['removed_files'])
    assert not [name for name in row['directory_after'] if name.endswith(('.log', '.log.tmp'))], \
        'the suspended child\'s file survived its termination'
    totals.append({'binding': 'python', 'kind': 'resume-failure',
                   'terminated_never_resumed': True, 'zero_user_cpu': True,
                   'exact_birth_at_termination': True, 'exit_code': 1,
                   'parent_handles_closed_exactly_once': True,
                   'removed_files': row['removed_files']})
    limit = by_key[('powershell', 'resume-failure')]
    assert limit['disposition'] == ('honest limit: no real condition fails between creation and '
        'resume without a product edit; every intermediate step is best-effort by design')
    assert not limit.get('claimed')
    totals.append({'binding': 'powershell', 'kind': 'resume-failure', 'stated_limit': True})
    return {'cases': totals, 'scope': 'create-to-resume fault cells on the unchanged in-process '
        'bindings; not a full-volume storage, other-creator or installed-release claim'}


# @beacon[
#   id=windows-launch-file@managed-fault-target,
#   role=output_fault_target: native managed-fence and retirement liveness,
#   slice_labels=ra-logging,nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Exercises actual Windows worker fences and retirement with two labelled injected errno dependencies and a real read-only append-handle failure; each failed buffer is handled once before later raw bytes and normal interpreter exit with no product timeout retry or sink change.,
# ]
def output_fault_target():
    """A native facade fault fixture, not actual full-volume disk exhaustion."""
    import errno
    from workflowy_mcp.daemon_output import install_daemon_output, _write_all
    from windows_fixture_runtime import native_console_placement
    from windows_output_qualification import file_graph
    case = Path(os.environ['D2_FILE_CASE_ROOT'])
    mode = os.environ['D2_OUTPUT_FAULT']
    write_json(case / 'target.ready.json', {'pid': os.getpid(), **native_console_placement(), **file_graph()})
    wait_file(case / 'target.go')
    owner = install_daemon_output()
    atexit.register(late, case, owner)
    atexit.unregister(owner.finalize)
    atexit.register(owner.finalize)
    attempted = []
    native_fd = os.open(owner.path, os.O_RDONLY | os.O_BINARY) if mode == 'read-only' else None

    def failed(fd, data):
        attempted.append({'hex': data.hex(), 'bytes': len(data)})
        if mode == 'read-only':
            return _write_all(native_fd, data)
        raise OSError(errno.ENOSPC if mode == 'disk-full-injected' else errno.EIO, 'owned injected append failure')

    owner._write = failed
    for data in (b'U02-FAILED-FIRST\n', b'U02-FAILED-SECOND\n'):
        owner.submit(data, source_id='fixture.fault', template_id='failed')
    owner.drain()
    drained = {'attempts': len(attempted), 'write_failures': owner.write_failures, 'error': owner.file_error}
    owner._write = _write_all
    owner.submit(b'U02-AFTER-FAILED-FENCE\n', source_id='fixture.fault', template_id='recovered')
    owner.drain()
    owner._write = failed
    owner.submit(b'U02-FAILED-RETIRE\n', source_id='fixture.fault', template_id='retire')
    owner.finalize()
    retired = {'attempts': len(attempted), 'write_failures': owner.write_failures,
        'finalized': owner._finalized, 'worker_alive': owner.file_thread.is_alive(), 'error': owner.file_error}
    owner._write = _write_all
    os.write(2, b'U02-RAW-AFTER-FAILED-RETIRE\n')
    if native_fd is not None:
        os.close(native_fd)
    write_json(case / 'fault-result.json', {'mode': mode, 'drained': drained, 'retired': retired,
        'attempted': attempted, 'managed': owner._managed, 'capture_errors': owner.capture_errors,
        'condition': 'actual read-only OS handle' if mode == 'read-only' else 'injected writer dependency, not a full disk',
        **native_console_placement()})


def verify_fault_cases(root):
    """Exact attempted/failed/appended facts, never a no-loss storage claim."""
    rows = json.loads((root / 'fault-results.json').read_text(encoding='utf-8-sig'))
    assert {row['mode'] for row in rows} == {'disk-full-injected', 'io-injected', 'read-only'} and len(rows) == 3
    totals = []
    expected_failed = (b'U02-FAILED-FIRST\n', b'U02-FAILED-SECOND\n', b'U02-FAILED-RETIRE\n')
    for row in rows:
        case = root / ('fault-' + row['mode'])
        result = json.loads((case / 'fault-result.json').read_text())
        early = json.loads((case / 'target.ready.json').read_text())
        late_row = json.loads((case / 'late.json').read_text())
        assert row['exit_code'] == 0 and row['actual_handle_observation'] and row['post_exit_file_released'] and not row['logging_error']
        assert result['mode'] == row['mode'] and row['pid'] == early['pid']
        assert result['drained']['attempts'] == result['drained']['write_failures'] == 2
        assert result['retired']['attempts'] == result['retired']['write_failures'] == 3
        assert result['retired']['finalized'] and not result['retired']['worker_alive']
        assert result['drained']['error'] and result['retired']['error'] and not result['capture_errors']
        assert [item['hex'] for item in result['attempted']] == [data.hex() for data in expected_failed]
        for record in (early, result, late_row):
            oracle = record['console_oracles']
            assert oracle['get_console_process_list_count'] == 0 and oracle['get_console_process_list_error'] == 6
            assert not oracle['fresh_conout_opened'] and oracle['fresh_conout_error'] in {2, 6}
        assert late_row['entered'] and late_row['managed_retired'] and not late_row['worker_alive']
        source = result['managed']['sources']['fixture.fault']
        assert source['failed']['write_failures'] == 2 and source['retire']['write_failures'] == 1
        data = (case / 'canonical.bin').read_bytes()
        assert all(data.count(marker) == 0 for marker in expected_failed)
        kept = (b'U02-AFTER-FAILED-FENCE\n', b'U02-RAW-AFTER-FAILED-RETIRE\n', LATE)
        assert all(data.count(marker) == 1 for marker in kept)
        assert data.index(kept[0]) < data.index(kept[1]) < data.index(kept[2])
        totals.append({'mode': row['mode'], 'pid': row['pid'], 'bytes': len(data), 'physical_lfs': data.count(b'\n'),
            'sha256': hashlib.sha256(data).hexdigest(), 'failed_attempts': result['attempted'],
            'failed_buffers_expected': 3, 'failed_buffers_handled': 3, 'failed_payload_occurrences': [0, 0, 0],
            'condition': result['condition'], 'retired_before_later_raw_bytes': True})
    return {'cases': totals}


def verify_file_cases(root, scenarios=SCENARIOS):
    """Saved-record byte and handle oracle, independent of native collection."""
    parity = json.loads((root / 'binding-observation-parity.json').read_text(encoding='utf-8-sig'))
    assert parity['reconstructed_exact'] and parity['observation_calls'] == 4
    assert parity['product_flags_unchanged'] and parity['product_api_calls_unchanged']
    rows = json.loads((root / 'file-results.json').read_text(encoding='utf-8-sig'))
    assert {(row['binding'], row['scenario']) for row in rows} == {
        (binding, scenario) for binding in ('python', 'powershell') for scenario in scenarios}
    totals = []
    for row in rows:
        case = root / (row['binding'] + '-' + row['scenario'])
        early = json.loads((case / 'target.ready.json').read_text())
        assert row['pid'] == early['pid'] and row['exit_code'] == 0 and row['actual_handle_observation']
        assert row['parent_std_unchanged'] and row['parent_hook_before'] == row['parent_hook_after']
        assert early['console_oracles']['no_console'] and early['uoi_flags'] & 1 == 0
        assert not early['server_imported']
        running = json.loads((case / 'running.json').read_text())
        late_row = json.loads((case / 'late.json').read_text())
        assert running['console_oracles']['no_console'] and late_row['console_oracles']['no_console']
        assert late_row['entered'] and late_row['managed_retired'] and not late_row['worker_alive']
        child_row = json.loads((case / 'child.json').read_text())
        assert child_row['parent_pid'] == row['pid'] and child_row['pid'] == running['child_pid']
        assert child_row['console_oracles']['no_console']
        for record in (early, running, late_row, child_row):
            console = record['console_oracles']
            assert console['get_console_process_list_count'] == 0 and console['get_console_process_list_error'] == 6
            assert not console['fresh_conout_opened'] and console['fresh_conout_error'] in {2, 6}
        suspended = json.loads((case / 'suspended.json').read_text())
        assert suspended['pid'] == row['pid'] and suspended['user_cpu_100ns'] == 0 and suspended['before_resume']
        assert suspended['creation_filetime'] == row['creation_filetime'] and suspended['image'].casefold() == row['image'].casefold()
        created = json.loads((case / 'created-snapshot.json').read_text())
        assert created['creation_filetime'] == row['creation_filetime'] and created['user_cpu_100ns'] == 0
        assert suspended['child_venv_hook'] == ['__PYVENV_LAUNCHER__=' + early['executable']]
        file_ids = {item['file_id_hex'] for item in suspended['handles'] if 'file_id_hex' in item}
        assert not file_ids.intersection(row['sentinel_ids'])
        assert row['logging_error'] if row['scenario'] not in {'normal', 'collision', 'objects'} else row['logging_error'] is None
        if row['scenario'] in {'open', 'acl'}:
            assert row['path'] is None and not early['regular_file']
            assert early['std_file_types'] == {'stdout': 2, 'stderr': 2}
            assert running['path'] is None and running['capture_errors']
            condition = 'path is a file, not a directory'
            if row['scenario'] == 'acl':
                evidence = json.loads((case / 'acl-evidence.json').read_text(encoding='utf-8-sig'))
                assert evidence['binding'] == row['binding'] and evidence['winerror'] == 5
                assert evidence['restored'] and evidence['restored_sddl_equal']
                assert len(evidence['backup_sha256']) == 64
                condition = 'actual owned-directory ACL denial, not a full-volume or generic storage claim'
            totals.append({'binding': row['binding'], 'scenario': row['scenario'], 'destination': 'NUL',
                'condition': condition, 'emitted_bytes_recoverable': False,
                'expected_file_bytes': None, 'actual_file_bytes': None})
            continue
        assert early['regular_file'] and row['post_exit_file_released']
        channels = early['channels']
        assert channels['stdout']['handle'] != channels['stderr']['handle']
        identity = channels['stdout']['file_id_hex']
        assert identity == channels['stderr']['file_id_hex'] and identity not in child_row['file_ids']
        for channel in channels.values():
            assert channel['granted_access'] & 4 and not channel['granted_access'] & 2
        slots = suspended['std_slots']
        assert slots['stdout'] != slots['stderr']
        for name in ('stdout', 'stderr'):
            entry = next(item for item in suspended['handles'] if item['handle'] == slots[name])
            assert entry['file_id_hex'] == identity and entry['granted_access'] & 4 and not entry['granted_access'] & 2
            initial = next(item for item in created['handles'] if item['handle'] == created['std_slots'][name])
            assert initial['file_id_hex'] == identity and 'pending-' in initial['path']
        if row['scenario'] == 'lifetime':
            assert not early['read_lifetime_handles']
        else:
            lifetime = [item for item in suspended['handles'] if item.get('file_id_hex') == identity
                and item['granted_access'] & 1 and not item['handle_attributes'] & 2]
            assert lifetime and early['read_lifetime_handles'] and early['delete_file_error'] == 32
        assert row['path'].endswith(f"workflowy-mcp-server-{row['pid']}.log") if row['scenario'] in {'normal', 'collision', 'lifetime', 'objects'} else 'pending-' in row['path']
        object_graph = verify_objects(case, row, created, suspended) if row['scenario'] == 'objects' else None
        data = (case / 'canonical.bin').read_bytes()
        marker_rows = []
        for marker in (OUT, ERR, MANAGED, LATE):
            assert data.count(marker) == 1
            marker_rows.append({'hex': marker.hex(), 'expected': 1, 'actual': data.count(marker),
                'bytes': len(marker), 'lfs': marker.count(b'\n'), 'sha256': hashlib.sha256(marker).hexdigest()})
        assert data.index(OUT) < data.index(ERR) < data.index(MANAGED) < data.index(LATE)
        if row['scenario'] in {'collision', 'locked-collision'}:
            old_files = list((case / 'logs').glob('*.closed-*.log')) if row['scenario'] == 'collision' else [case / 'logs' / f"workflowy-mcp-server-{row['pid']}.log"]
            assert len(old_files) == 1 and old_files[0].read_bytes() == OLD
        totals.append({'binding': row['binding'], 'scenario': row['scenario'], 'pid': row['pid'],
            'bytes': len(data), 'physical_lfs': data.count(b'\n'), 'sha256': hashlib.sha256(data).hexdigest(),
            'markers': marker_rows, 'observation_kind': row['observation_kind'], 'suspended_objects': object_graph})
    return {'cases': totals}


# @beacon[
#   id=windows-launch-file@verify-objects,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Requires complete expected-versus-readback Unicode environment empty and complex fields command and cwd at both suspended checkpoints plus ten positive exact-parent object classes and zero-CPU target and running-child exclusions; observed binding evidence is not public-path or installed-release proof.,
# ]
def verify_objects(case, row, created, suspended):
    """Complete parameter bytes plus suspended-target and running-child object graphs."""
    import subprocess
    expected = json.loads((case / 'create-request.json').read_text(encoding='utf-8-sig'))
    specification = json.loads((case / 'objects.json').read_text(encoding='utf-8-sig'))
    names = set(OBJECT_NAMES)
    assert set(specification['sentinels']) == names
    for key, value in OBJECT_PROBE_ENVIRONMENT.items():
        assert expected['environment'][key] == value
    assert expected['argv'][-len(OBJECT_PROBE_ARGUMENTS):] == list(OBJECT_PROBE_ARGUMENTS)
    custody = json.loads((case / 'created.json').read_text(encoding='utf-8-sig'))
    assert custody['primary_thread_handle'] and custody['primary_thread_id'] and custody['before_resume']
    for snapshot, filename in ((created, 'created-objects.json'), (suspended, 'suspended-objects.json')):
        raw = bytes.fromhex(snapshot['environment_utf16_hex'])
        assert hashlib.sha256(raw).hexdigest() == snapshot['environment_sha256']
        assert raw.endswith(b'\0\0\0\0')
        entries = raw.decode('utf-16-le').rstrip('\0').split('\0')
        environment = {entry[:entry.index('=', 1)]: entry[entry.index('=', 1) + 1:] for entry in entries}
        assert environment == expected['environment']
        assert snapshot['command'] == subprocess.list2cmdline(expected['argv'])
        assert snapshot['cwd'].rstrip('\\/').casefold() == expected['cwd'].rstrip('\\/').casefold()
        objects = json.loads((case / filename).read_text(encoding='utf-8-sig'))
        assert objects['before_original_resume'] and set(objects['names']) == names
        assert objects['observation_kind'] == 'suspended-before-original-resume'
        parent, target = objects['parent_positive'], objects['target']
        assert set(parent['matches']) == set(target['matches']) == names
        assert all(parent['matches'].values()) and not parent['errors']
        assert not any(target['matches'].values()) and not target['errors']
        assert target['identity']['pid'] == row['pid'] and target['identity']['creation_filetime'] == row['creation_filetime']
        assert target['identity']['user_cpu_100ns'] == 0
        assert parent['identity']['creation_filetime'] == specification['parent']['creation_filetime']
        assert parent['identity']['pid'] == specification['parent']['pid']
        assert parent['identity']['executable'].casefold() == specification['parent']['executable'].casefold()
        assert target['identity']['executable'].casefold() == row['image'].casefold()
        assert parent['sentinel_types'] == target['sentinel_types']

    child_row = json.loads((case / 'child.json').read_text(encoding='utf-8-sig'))
    child = json.loads((case / 'child-objects.json').read_text(encoding='utf-8-sig'))
    assert not child['before_original_resume'] and child['observation_kind'] == 'running-child-before-release'
    assert set(child['names']) == names
    parent, target = child['parent_positive'], child['target']
    assert set(parent['matches']) == set(target['matches']) == names
    assert all(parent['matches'].values()) and not parent['errors']
    assert not any(target['matches'].values()) and not target['errors']
    assert target['identity']['pid'] == child_row['pid']
    assert target['identity']['creation_filetime'] == child_row['creation_filetime']
    assert target['identity']['executable'].casefold() == child_row['executable'].casefold()
    assert parent['identity']['creation_filetime'] == specification['parent']['creation_filetime']
    assert parent['identity']['pid'] == specification['parent']['pid']
    assert parent['identity']['executable'].casefold() == specification['parent']['executable'].casefold()
    assert parent['sentinel_types'] == target['sentinel_types']
    return {'names': sorted(names), 'primary_thread_id': custody['primary_thread_id'],
        'environment_sha256': suspended['environment_sha256'],
        'environment_bytes': len(bytes.fromhex(suspended['environment_utf16_hex'])),
        'complete_parameter_readback': True, 'created_and_pre_resume_exclusions': True,
        'running_child_exclusions': True, 'child_pid': child_row['pid'],
        'child_observation_kind': child['observation_kind'],
        'scope': 'ten named arbitrary objects and complete parameters in observed current bindings, not every public creator object class or installed release'}


# @beacon[
#   id=windows-launch-file@verify-public-create,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Independently requires unchanged public Start native-shim or real-WMI CIM create-event graphs with exact-parent positives zero-CPU target exclusions complete parameters natural drain exit canonical bytes output-worker events expected roles and complete process and thread create/exit graphs with parentage and attributed terminal hosts plus protocol isolation and real-WMI suspended-cmd custody first-wrapper placement and station flags; not installed-release or system-wide thread proof.,
# ]
def verify_public_object_case(root, kind='public-start'):
    """Verify one actual public create-event tree, never another native launch."""
    assert kind in {'public-start', 'public-shim', 'public-cim', 'public-start-witness'}
    root = Path(root)
    case = root / kind
    result = json.loads((case / 'result.json').read_text(encoding='utf-8-sig'))
    assert result['kind'] == kind and result['caller_exit_code'] == 0
    target = result['target_pid']
    assert result['target_exit_code'] == 0 and result['actual_handle_observation']
    assert result['actual_drain_requested'] and result['post_exit_file_released']
    created = json.loads((case / 'created.json').read_text(encoding='utf-8-sig'))
    assert created['pid'] == target and created['before_resume'] and created['debug_create_event']
    assert created['primary_thread_id'] and created['creation_filetime'] == result['creation_filetime']
    snapshot = json.loads((case / 'created-snapshot.json').read_text(encoding='utf-8-sig'))
    assert snapshot['before_resume'] and snapshot['read_only_initial_parameters']
    assert snapshot['user_cpu_100ns'] == 0 and '--transport http' in snapshot['command'].casefold()
    assert len(snapshot['child_venv_hook']) == 1
    assert snapshot['child_venv_hook'][0].casefold().endswith('scripts\\python.exe')
    raw_environment = bytes.fromhex(snapshot['environment_utf16_hex'])
    assert raw_environment.endswith(b'\0\0\0\0')
    assert hashlib.sha256(raw_environment).hexdigest() == snapshot['environment_sha256']
    objects = json.loads((case / 'created-objects.json').read_text(encoding='utf-8-sig'))
    names = set(OBJECT_NAMES)
    assert objects['before_original_resume'] and set(objects['names']) == names
    parent, observed = objects['parent_positive'], objects['target']
    assert set(parent['matches']) == set(observed['matches']) == names
    assert all(parent['matches'].values()) and not parent['errors']
    assert not any(observed['matches'].values()) and not observed['errors']
    assert observed['identity']['pid'] == target
    assert observed['identity']['creation_filetime'] == result['creation_filetime']
    assert observed['identity']['user_cpu_100ns'] == 0
    specification = json.loads((case / 'objects.json').read_text(encoding='utf-8-sig'))
    assert set(specification['sentinels']) == names
    assert parent['identity']['pid'] == specification['parent']['pid']
    assert parent['identity']['creation_filetime'] == specification['parent']['creation_filetime']
    assert parent['identity']['executable'].casefold() == specification['parent']['executable'].casefold()
    assert parent['sentinel_types'] == observed['sentinel_types']
    events = result['events']
    assert any(row['code'] == 3 and row['pid'] == target for row in events)
    creates = [row for row in events if row['code'] == 3]
    exits = [row for row in events if row['code'] == 5]
    assert len(creates) == len(exits) and len({row['pid'] for row in creates}) == len(creates)
    process_graph = {}
    for create in creates:
        pid = create['pid']
        assert pid not in process_graph
        matching = [row for row in exits if row['pid'] == pid]
        assert len(matching) == 1
        exit_row = matching[0]
        assert create['qpc'] <= exit_row['qpc'] and exit_row['exit_code'] == 0
        assert create['parent_pid'] > 0
        process_graph[pid] = (create, exit_row)
    assert len(process_graph) == len(creates)
    allowed_images = {'pwsh.exe', 'python.exe', 'conhost.exe'}
    images = {create['pid']: create['image'].replace('\\', '/').rsplit('/', 1)[-1].casefold() for create in creates}
    image_names = set(images.values())
    assert not image_names - allowed_images
    by_image = {name: sorted(pid for pid, image in images.items() if image == name) for name in allowed_images}
    terminal_hosts = sorted(image_names & {'conhost.exe', 'openconsole.exe', 'windowsterminal.exe', 'wt.exe'})
    assert terminal_hosts == ['conhost.exe']
    external_parents = set()
    for pid in process_graph:
        seen = set()
        current = pid
        while current in process_graph:
            assert current not in seen
            seen.add(current)
            current = process_graph[current][0]['parent_pid']
        external_parents.add(current)
    expected_creator = result['caller_pid'] if kind in {'public-start', 'public-cim', 'public-start-witness'} else result['creator_pid']
    assert process_graph[target][0]['parent_pid'] == expected_creator
    caller = result['caller_pid']
    process_roles = {'target': target}
    if kind in {'public-start', 'public-cim', 'public-start-witness'}:
        assert {name: len(by_image[name]) for name in allowed_images} == {
            'pwsh.exe': 2, 'python.exe': 2, 'conhost.exe': 2}
        assert caller in by_image['pwsh.exe'] and target in by_image['python.exe']
        controller = next(pid for pid in by_image['pwsh.exe'] if pid != caller)
        held_child = next(pid for pid in by_image['python.exe'] if pid != target)
        assert process_graph[controller][0]['parent_pid'] == caller
        assert process_graph[held_child][0]['parent_pid'] == target
        assert sorted(process_graph[pid][0]['parent_pid'] for pid in by_image['conhost.exe']) == sorted([caller, controller])
        process_roles.update(caller=caller, start_controller=controller, held_child=held_child)
    else:
        assert {name: len(by_image[name]) for name in allowed_images} == {
            'pwsh.exe': 0, 'python.exe': 6, 'conhost.exe': 2}
        creator = result['creator_pid']
        protocol = json.loads((root / 'protocol-result.json').read_text(encoding='utf-8-sig'))
        launcher = protocol['shim_launcher_pid']
        assert caller in by_image['python.exe'] and creator in by_image['python.exe'] and launcher in by_image['python.exe']
        intermediate = process_graph[launcher][0]['parent_pid']
        assert intermediate in by_image['python.exe']
        assert process_graph[intermediate][0]['parent_pid'] == caller
        assert process_graph[creator][0]['parent_pid'] == launcher
        held_children = [pid for pid in by_image['python.exe']
                         if pid not in {target, caller, creator, launcher, intermediate}]
        assert len(held_children) == 1
        held_child = held_children[0]
        assert process_graph[held_child][0]['parent_pid'] == target
        assert sorted(process_graph[pid][0]['parent_pid'] for pid in by_image['conhost.exe']) == sorted([caller, launcher])
        process_roles.update(outer_driver=caller, intermediate_driver=intermediate,
                             protocol_launcher=launcher, shim_creator=creator, held_child=held_child)
    for pid in by_image['conhost.exe']:
        parent = process_graph[pid][0]['parent_pid']
        role = 'caller_conhost' if parent in {caller, process_roles.get('outer_driver')} else 'controller_conhost'
        process_roles[role] = pid
    if kind == 'public-cim':
        process_roles['cim_cmd'] = result['cim_cmd_pid']
    process_evidence = {
        'complete_debug_process_tree': True,
        'selected_process_roles': process_roles,
        'processes': [{'pid': pid, 'parent_pid': create['parent_pid'], 'image': create['image'],
                       'creation_filetime': create['creation_filetime'], 'exit_code': exit_row['exit_code'],
                       'create_qpc': create['qpc'], 'exit_qpc': exit_row['qpc']}
                      for pid, (create, exit_row) in sorted(process_graph.items())],
        'external_parents': sorted(external_parents),
        'terminal_host_images': terminal_hosts,
        'unexpected_process_images': []}
    # CREATE_PROCESS also creates the initial thread. EXIT_PROCESS supplies the
    # final thread's exit, which need not be that initial thread (conhost shows
    # both forms). Every other thread uses CREATE_THREAD / EXIT_THREAD. Walking
    # the unsampled event stream therefore closes the whole selected thread
    # graph, including short-lived threads absent from staged Toolhelp samples.
    active_threads = {}
    thread_pairs = []
    for event in events:
        code, pid, tid, qpc = event['code'], event['pid'], event['tid'], event['qpc']
        if code not in {2, 3, 4, 5}:
            continue
        assert pid in process_graph and isinstance(tid, int) and tid > 0
        assert isinstance(qpc, (int, float))
        active = active_threads.setdefault(pid, {})
        if code in {2, 3}:
            assert tid not in active, ('overlapping duplicate thread creation', pid, tid)
            active[tid] = event
            continue
        assert tid in active, ('thread exit without a live creation', pid, tid, code)
        create = active.pop(tid)
        assert create['qpc'] <= qpc, ('thread exit before creation', pid, tid)
        thread_pairs.append({'pid': pid, 'tid': tid, 'initial_thread': create['code'] == 3,
                             'create_qpc': create['qpc'], 'exit_qpc': qpc,
                             'exit_event_code': code, 'process_exit': code == 5})
        if code == 5:
            assert not active, ('process exit left another thread live', pid, sorted(active))
    assert all(not active for active in active_threads.values()), active_threads
    thread_evidence = {
        'complete_debug_thread_graph': True,
        'thread_count': len(thread_pairs),
        'threads': thread_pairs,
        'thread_event_scope': 'every create/exit in the selected attached debug tree; process exit closes its final thread'}
    cim_evidence = {}
    if kind == 'public-cim':
        def jsonl(name):
            return [json.loads(line) for line in (root / name).read_text(encoding='utf-8-sig').splitlines() if line.strip()]

        cmd_pid = result['cim_cmd_pid']
        assert result['cim_method'] == 'real Win32_Process.Create'
        assert result['actual_production_start'] and not result['substituted_start_step']
        controller = result['cim_controller']
        assert controller['pid'] == process_graph[caller][0]['parent_pid']
        assert controller['parent_pid'] == cmd_pid
        controller_record = json.loads(next((root / 'process-records').glob(f"{controller['pid']}-*.json")).read_text(encoding='utf-8-sig'))
        assert controller['creation_filetime'] == controller_record['creation_filetime']
        assert controller['executable'].casefold() == controller_record['executable'].casefold()
        assert controller['pid'] > 0 and controller['parent_pid'] > 0
        method = next(row for row in jsonl('cim-method-results.jsonl') if row['phase'] == 'public-cim-caller')
        assert method['creator'] == 'real-Win32_Process.Create' and method['pid'] == cmd_pid and method['return_value'] == 0
        observed = next(row for row in jsonl('cim-create-observations.jsonl') if row['pid'] == cmd_pid)
        assert observed['before_resume'] and observed['expected_command_line'] == result['cim_command_line']
        assert observed['expected_image'].casefold() == observed['image'].casefold()
        assert observed['expected_image'].casefold().endswith('cmd.exe')
        initial = next(row for row in jsonl('wmi-initial-desktop-intent.jsonl') if row['pid'] == cmd_pid)
        assert initial['creation_filetime'] == observed['creation_filetime']
        assert initial['command_line'] == result['cim_command_line']
        assert initial['primary_tid'] > 0 and initial['primary_user_time_ticks'] == 0
        assert initial['primary_thread_state'] == 'Wait' and initial['primary_wait_reason'] == 'Suspended'
        resumed = next(row for row in jsonl('cim-resume.jsonl') if row['pid'] == cmd_pid)
        assert resumed['creation_filetime'] == initial['creation_filetime']
        assert resumed['primary_tid'] == initial['primary_tid'] and resumed['command_line'] == result['cim_command_line']
        post = next(row for row in jsonl('cim-post-wrapper-placement.jsonl') if row['pid'] == cmd_pid)
        assert post['phase'] == 'public-cim-caller' and post['primary_tid'] == initial['primary_tid']
        assert post['creation_filetime'] == initial['creation_filetime']
        placements = [row for row in jsonl('placement-witnesses.jsonl') if row['parent_pid'] == cmd_pid]
        assert placements and all(not row['uoi_flags'] & 1 for row in placements)
        available = [row for row in placements if row.get('desktop_object_witness', {}).get('available')]
        assert available
        witness = available[0]
        assert witness['desktop_object_witness']['same_owned_desktop_object']
        phases = {'public-cim-caller-pre-CIM', 'public-cim-caller-before-WMI-resume'}
        checks = [row for row in jsonl('station-prechecks.jsonl') if row['phase'] in phases]
        assert len(checks) == 2 and {row['phase'] for row in checks} == phases
        assert all(not row['uoi_flags'] & 1 and not row['wsf_visible'] for row in checks)
        assert all(row['station'] == witness['station'] for row in checks)
        qualified_desktop = witness['station'] + '\\' + witness['desktop']
        assert all(row['desktop'] == qualified_desktop for row in checks)
        cim_evidence = {
            'real_wmi_cim': True,
            'cim_cmd_pid': cmd_pid,
            'cim_cmd_primary_tid': initial['primary_tid'],
            'cim_suspended_zero_cpu': True,
            'cim_first_wrapper_placement': True,
            'cim_station_flags_clear': True,
            'cim_controller_parent_cmd': True,
            'actual_production_start': True,
            'substituted_start_step': False}
    final_census = json.loads(next(root.glob(f'output-census-{target}-*-post-capture.json')).read_text(encoding='utf-8-sig'))
    worker = [row['ident'] for row in final_census['python_threads'] if row['name'] == 'nexus-output-file']
    assert len(worker) == 1 and worker == result['output_worker_tids']
    for code in (2, 4):
        matching = [row for row in events if row['code'] == code and row['pid'] == target and row['tid'] == worker[0]]
        assert len(matching) == 1, (code, worker, matching)
    early = json.loads((root / f'target-{target}.ready.json').read_text(encoding='utf-8-sig'))
    assert early['console_oracles']['no_console'] and not early['server_imported']
    shim_evidence = {}
    if kind == 'public-shim':
        import subprocess
        creator = result['creator_pid']
        assert creator == specification['parent']['pid'] == early['parent_pid']
        candidates = [row for row in result['candidates'] if row['pid'] == creator]
        assert len(candidates) == 1
        candidate = candidates[0]
        assert '--transport http' not in candidate['command'].casefold()
        selected = json.loads((root / 'deployments' / 'selected.json').read_text(encoding='utf-8-sig'))
        interpreter = selected['interpreter']
        expected_command = subprocess.list2cmdline([interpreter, '-m', 'workflowy_mcp', '--transport', 'http'])
        assert snapshot['command'] == expected_command
        assert snapshot['child_venv_hook'][0].casefold() == ('__PYVENV_LAUNCHER__=' + interpreter).casefold()
        shim_record = json.loads((case / 'shim-environment.json').read_text(encoding='utf-8-sig'))
        expected_environment = {key.casefold(): value for key, value in shim_record['environment'].items()}
        expected_environment['workflowy_mcp_transport'] = 'http'
        expected_environment['__pyvenv_launcher__'] = interpreter

        def environment_map(raw):
            entries = raw.decode('utf-16-le', 'surrogatepass').rstrip('\0').split('\0')
            return {entry[:entry.index('=', 1)].casefold(): entry[entry.index('=', 1) + 1:] for entry in entries}

        assert environment_map(raw_environment) == expected_environment
        shim_command = json.loads((root / 'shim-command.json').read_text(encoding='utf-8-sig'))
        assert shim_command['transport'] == 'shim' and shim_command['venv'].casefold() == selected['environment_path'].casefold()
        assert shim_command['argv'][-2:] == ['-m', 'workflowy_mcp'] and '--transport' not in shim_command['argv']
        assert shim_command['argv'][0].casefold() == shim_record['executable'].casefold() == interpreter.casefold()
        assert shim_record['base_executable'].casefold() == snapshot['image'].casefold() == early['base_executable'].casefold()
        assert early['executable'].casefold() == interpreter.casefold()
        assert snapshot['cwd'].rstrip('\\/').casefold() == shim_command['cwd'].rstrip('\\/').casefold()
        protocol = json.loads((root / 'protocol-result.json').read_text(encoding='utf-8-sig'))
        assert protocol['transport'] == 'shim' and protocol['shim_exit_code'] == 0
        assert protocol['catalog_size'] > 0 and protocol['safe_not_sent_retries'] == 0
        assert not protocol['ping']['result'].get('isError')
        assert protocol['shim_launcher_pid'] == protocol['protocol_target_pid'] != target
        protocol_bytes = (root / 'shim.stdout.bin').read_bytes()
        assert len(protocol_bytes) == protocol['stdout_bytes']
        assert protocol_bytes.count(b'\n') == protocol['stdout_lfs']
        assert hashlib.sha256(protocol_bytes).hexdigest() == protocol['stdout_sha256']
        messages = [json.loads(line) for line in protocol_bytes.splitlines()]
        assert len(messages) == protocol['messages'] and all(row.get('jsonrpc') == '2.0' for row in messages)
        assert b'U02-EXIT-' not in protocol_bytes
        shim_evidence = {
            'creator_pid': creator, 'exact_creator_parentage': True,
            'complete_command_and_environment_parity': True,
            'shim_launcher_pid': protocol['shim_launcher_pid'],
            'protocol_only_stdout': True, 'protocol_stdout_bytes': len(protocol_bytes),
            'protocol_stdout_sha256': protocol['stdout_sha256'], 'safe_not_sent_retries': 0}
    late = json.loads((root / f'late-{target}.json').read_text(encoding='utf-8-sig'))
    assert late['entered'] and late['managed_retired']
    data = (case / 'canonical.bin').read_bytes()
    markers = []
    for marker in (f'U02-EXIT-FIRST-OUT:{target}\n', f'U02-EXIT-FIRST-ERR:{target}\n', f'U02-EXIT-LATE:{target}\n'):
        encoded = marker.encode()
        assert data.count(encoded) == 1, (marker, data.count(encoded))
        markers.append({'marker': marker, 'expected': 1, 'actual': 1, 'bytes': len(encoded),
                        'sha256': hashlib.sha256(encoded).hexdigest()})
    if kind == 'public-start':
        scope = 'unchanged public Start with complete selected debug process and thread graphs, not installed-release, real-WSL, other-creator or system-wide thread proof'
    elif kind == 'public-start-witness':
        scope = 'one continuous debug-attached public Start witness through real WSL renders, parse, whole drain with an accepted held child, late finalization and natural exit; not installed-release, other-creator or system-wide thread proof'
    elif kind == 'public-shim':
        scope = 'unchanged native shim with exact creator, parameters, protocol and complete selected debug process and thread graphs, not installed-release, real-WSL, other-creator or system-wide thread proof'
    else:
        scope = 'real Win32_Process.Create CIM controller with suspended-cmd custody and complete selected attached target process and thread graphs, not installed-release, full real-WSL workload, other-creator or system-wide thread proof'
    return {'kind': kind, 'target_pid': target, 'object_classes': sorted(names),
            'pre_resume_zero_cpu': True, 'natural_exit': 0, 'output_worker_tid': worker[0],
            'output_worker_create_exit_events': True, 'canonical_bytes': len(data),
            'canonical_sha256': hashlib.sha256(data).hexdigest(), 'markers': markers,
            **process_evidence, **thread_evidence, **shim_evidence, **cim_evidence, 'scope': scope}


# @beacon[
#   id=windows-launch-file@wsl-witness-client,
#   role=wsl_witness_main: real WSL render, parse and accepted-job client,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Drives one continuous witness workload from WSL through the existing real client path; nonempty GLIMPSE and Dock renders, the already-exercised Cartographer parse, the accepted held child and a during-render console census, then publishes the workload-complete gate the hidden controller drains after.,
# ]
def wsl_witness_main(argv):
    """Real WSL client workload for the continuous witness; no second engine."""
    import argparse
    import asyncio
    parser = argparse.ArgumentParser(description='continuous public Start WSL witness client')
    parser.add_argument('--url', required=True)
    parser.add_argument('--scratch', required=True)
    parser.add_argument('--companion', required=True)
    parser.add_argument('--output', required=True)
    args = parser.parse_args(argv)
    scratch = Path(args.scratch)
    companion = Path(args.companion)
    from windows_wsl_clients import decode_call, private_environment, rpc_value, semantic_calls, write_json
    sys.path.insert(0, str(companion / 'scripts'))
    from oc_common import WorkflowyHTTP

    async def workload():
        render = await semantic_calls(companion, scratch, 'witness')
        async with WorkflowyHTTP() as client:
            ping = decode_call(await client.call('system', 'ping', {}))
            job = rpc_value(await client._rpc('tools/call', {'name': 'd2_native_job', 'arguments': {}}))
            metrics = rpc_value(await client._rpc('tools/call', {'name': 'd2_native_metrics', 'arguments': {}}))
        assert ping['pid'] == render['pid'], 'WSL renders and ping answered different processes'
        return {'pid': ping['pid'], 'instance_id': ping['daemon']['instance_id'],
                'render': render, 'job': job, 'metrics': metrics,
                'real_wsl_adapter': 'oc_common.WorkflowyHTTP from WSL across the NAT boundary'}

    result = asyncio.run(workload())
    write_json(scratch / 'wsl-witness-result.json', result)
    write_json(scratch / 'witness-workload-complete.json', {
        'pid': result['pid'], 'instance_id': result['instance_id'],
        'job_id': result['job'].get('job_id'), 'job_status': result['job'].get('status'),
        'renders_nonempty': True, 'parse_exercised': True, 'metrics_stage': 'running',
        'client': 'real WSL oc_common.WorkflowyHTTP'})
    write_json(Path(args.output), {'ok': True, 'pid': result['pid']})
    return 0


def _no_console_oracle(record, where):
    oracle = record['console_oracles']
    assert oracle['get_console_process_list_count'] == 0 and oracle['get_console_process_list_error'] == 6, where
    assert not oracle['fresh_conout_opened'] and oracle['fresh_conout_error'] in {2, 6}, where
    assert record.get('uoi_flags', 0) & 1 == 0, where


# @beacon[
#   id=windows-launch-file@verify-public-witness,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Joins the complete selected debug process and thread graphs to real WSL nonempty render and parse evidence, whole drain with an accepted held child, late finalization, natural exit and console oracles failing at startup render drain and finalization; the planted default-flag console child must still fail the oracle and no WSL-work role is silently admitted.,
# ]
def verify_public_witness(root):
    """The one continuous descendant witness oracle over one saved record."""
    from windows_semantic_qualification import BODY, DELIVERY, EARLY, FINALIZER, LATE, QUALNAMES, corpus
    base = verify_public_object_case(root, 'public-start-witness')
    target = base['target_pid']
    root = Path(root)
    case = root / 'public-start-witness'
    result = json.loads((case / 'result.json').read_text(encoding='utf-8-sig'))
    witness = result['witness']
    assert witness['workload_complete_gate'] and witness['accepted_released_during_drain']
    assert witness['finalizer_release_after_entered'] and witness['plants_run']
    render = json.loads((root / 'semantic-wsl-witness.json').read_text(encoding='utf-8-sig'))
    assert render['stage'] == 'witness' and render['pid'] == target
    assert render['oracle'] and all(row['bytes'] > 0 for row in render['oracle'].values())
    assert render['parse']['qualnames'] == QUALNAMES
    assert render['real_wsl_adapter'] == 'oc_common.WorkflowyHTTP'
    workload = json.loads((root / 'witness-workload-complete.json').read_text(encoding='utf-8-sig'))
    assert workload['pid'] == target and workload['job_id'] and workload['renders_nonempty']
    metrics = json.loads((root / f'native-metrics-{target}.json').read_text(encoding='utf-8-sig'))
    render_inventory = (json.loads((root / render['inventory']).read_text(encoding='utf-8-sig'))
                        if isinstance(render['inventory'], str) else render['inventory'])
    render_census = (json.loads((root / metrics['output_census']).read_text(encoding='utf-8-sig'))
                     if isinstance(metrics['output_census'], str) else metrics['output_census'])
    checkpoints = {
        'startup_ready': json.loads((root / f'target-{target}.ready.json').read_text(encoding='utf-8-sig')),
        'startup_semantic': json.loads((root / f'semantic-early-{target}.json').read_text(encoding='utf-8-sig')),
        'during_render_parse': render_inventory,
        'during_render_census': render_census,
        'drain_body': json.loads((root / f'semantic-body-entered-{target}.json').read_text(encoding='utf-8-sig')),
        'finalization_semantic': json.loads((root / f'semantic-late-{target}.json').read_text(encoding='utf-8-sig')),
        'finalization_exit': json.loads((root / f'late-{target}.json').read_text(encoding='utf-8-sig')),
    }
    for where, record in checkpoints.items():
        _no_console_oracle(record, where)
    census = json.loads(next(root.glob(f'output-census-{target}-*-late-finalization.json')).read_text(encoding='utf-8-sig'))
    _no_console_oracle(census, 'late_finalization_census')
    entered = json.loads((root / f'semantic-finalizer-entered-{target}.json').read_text(encoding='utf-8-sig'))
    completed = json.loads((root / f'semantic-finalizer-completed-{target}.json').read_text(encoding='utf-8-sig'))
    body = json.loads((root / f'semantic-body-completed-{target}.json').read_text(encoding='utf-8-sig'))
    assert entered['qpc'] >= body['qpc'] and completed['qpc'] >= entered['qpc']
    assert (root / 'job-started').exists() and (root / 'job-completed').exists()
    # The accepted body's own lifecycle snapshot is the drain-phase witness;
    # the optional drain-observed marker is write-racy against the release.
    assert checkpoints['drain_body'].get('lifecycle', {}).get('phase') == 'draining'
    assert (root / 'semantic-delivery.json').exists(), 'witness delivery missing'
    delivery = (root / 'semantic-delivery.json').read_bytes()
    assert json.loads(delivery)['parse']['qualnames'] == QUALNAMES and len(delivery) > 0
    data = (case / 'canonical.bin').read_bytes()
    for marker in (EARLY, BODY, FINALIZER, DELIVERY, LATE):
        assert data.count(marker) == 1, (marker, data.count(marker))
    plants = json.loads((root / 'graph-plants.json').read_text(encoding='utf-8-sig'))
    from windows_launch_graph_fixture import PLANT
    assert {row['name'] for row in plants} == {'invisible-console', 'default-flag-child'}
    for row in plants:
        assert row['exit_code'] == 0 and row['record']['user_cpu_100ns'] == 0
        assert not row['record']['station_precheck']['uoi_flags'] & 1
        placement = json.loads((root / (row['name'] + '-placement.json')).read_text(encoding='utf-8-sig'))
        oracle = placement['console_oracles']
        assert oracle['get_console_process_list_count'] > 0 and oracle['fresh_conout_opened'], row['name']
        assert (root / (row['name'] + '.bin')).read_bytes() == PLANT
    return {**base, 'witness_checkpoints': sorted(checkpoints), 'console_oracles_all_failed': True,
        'real_wsl_renders': {'pid': target, 'adapter': render['real_wsl_adapter'],
            'glimpse_bytes': render['oracle']['glimpse']['bytes'], 'dock_bytes': render['oracle']['dock']['bytes']},
        'parse_qualnames': QUALNAMES, 'accepted_job_released_during_drain': True,
        'finalizer_entered_released_completed': True, 'delivery_bytes': len(delivery),
        'semantic_markers_once_each': True, 'planted_default_flag_console_child_caught': True,
        'wsl_work_roles_admitted': [],
        'scope': 'one continuous debug-attached public Start descendant witness through a real WSL nonempty '
            'GLIMPSE and Dock render, an already-exercised Cartographer parse, whole drain with an accepted '
            'held child, late finalization and natural exit 0; not installed-release, other-creator or '
            'system-wide thread proof'}


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == 'wsl-witness':
        raise SystemExit(wsl_witness_main(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == 'child':
        # -I deliberately excludes the script directory. Add only this pinned
        # fixture's own support directory before record-first child imports.
        sys.path.insert(0, str(Path(__file__).parent))
        try:
            child()
        except BaseException:
            import traceback
            (Path(os.environ['D2_FILE_CASE_ROOT']) / 'child-failure.txt').write_text(traceback.format_exc())
            raise
    elif os.environ.get('D2_OUTPUT_FAULT'):
        output_fault_target()
    else:
        target()
