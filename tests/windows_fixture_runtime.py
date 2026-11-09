"""TEST ONLY: interpreter identity before dependency/server imports.

Imported by the private venv's first .pth line. Each process writes a separate
record atomically; no concurrent append or launcher-parent lifetime is assumed.
Repeated site-directory processing installs the fixture only once per process.
The selected broker lane adds early chain/handle/output observers without
changing the product's argv, creation flags or inherited standard handles.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import sys

_installed_pid = None
_public_shim_object_owners = None


def _census_stream(stream):
    """Describe a retained Python standard stream without writing to it."""
    if stream is None:
        return None
    record = {"object_id": id(stream), "type": type(stream).__module__ + "." + type(stream).__name__}
    for name in ("fileno", "isatty"):
        try:
            record[name] = getattr(stream, name)()
        except Exception as error:
            record[name + "_error"] = type(error).__name__
    for name in ("buffer", "raw"):
        child = getattr(stream, name, None)
        if child is not None and child is not stream:
            record[name] = _census_stream(child)
    return record


# @beacon[
#   id=windows-fixture@console-placement-oracles,
#   role=native_console_placement: independent owned-process console/location facts,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Reads actual station/desktop/flags console-window visibility and independent GetConsoleProcessList plus fresh CONOUT$ facts; does not allocate attach hide or write a console and never calls an unknown failure no-console.,
# ]
def native_console_placement():
    """Independent association, visibility and placement facts, not HWND/flags alone."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    user = ctypes.WinDLL("user32", use_last_error=True)
    kernel.GetCurrentThreadId.restype = wintypes.DWORD
    user.GetProcessWindowStation.restype = wintypes.HANDLE
    user.GetThreadDesktop.argtypes = [wintypes.DWORD]
    user.GetThreadDesktop.restype = wintypes.HANDLE
    user.GetUserObjectInformationW.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                               wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    user.GetUserObjectInformationW.restype = wintypes.BOOL
    def object_name(handle):
        size = wintypes.DWORD()
        buffer = ctypes.create_unicode_buffer(1024)
        if not user.GetUserObjectInformationW(handle, 2, buffer, ctypes.sizeof(buffer), ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        return buffer.value
    station = user.GetProcessWindowStation()
    desktop = user.GetThreadDesktop(kernel.GetCurrentThreadId())
    flags, size = (wintypes.DWORD * 3)(), wintypes.DWORD()
    if not user.GetUserObjectInformationW(station, 1, flags, ctypes.sizeof(flags), ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    kernel.GetConsoleProcessList.argtypes = [ctypes.POINTER(wintypes.DWORD), wintypes.DWORD]
    kernel.GetConsoleProcessList.restype = wintypes.DWORD
    process_ids = (wintypes.DWORD * 64)()
    ctypes.set_last_error(0)
    count = kernel.GetConsoleProcessList(process_ids, len(process_ids))
    list_error = ctypes.get_last_error() if count == 0 else None
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                  wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    ctypes.set_last_error(0)
    fresh = kernel.CreateFileW("CONOUT$", 0xc0000000, 3, None, 3, 0, None)
    opened = fresh not in (None, ctypes.c_void_p(-1).value)
    fresh_error = None if opened else ctypes.get_last_error()
    if opened and not kernel.CloseHandle(fresh):
        raise ctypes.WinError(ctypes.get_last_error())
    kernel.GetConsoleWindow.restype = wintypes.HWND
    user.IsWindowVisible.argtypes = [wintypes.HWND]
    user.IsWindowVisible.restype = wintypes.BOOL
    console = kernel.GetConsoleWindow()
    return {"station": object_name(station), "desktop": object_name(desktop), "uoi_flags": flags[2],
            "console_hwnd": console or 0, "console_visible": bool(console and user.IsWindowVisible(console)),
            "console_oracles": {"get_console_process_list_count": count, "get_console_process_list_error": list_error,
                "console_process_ids": list(process_ids[:min(count, len(process_ids))]),
                "console_process_ids_complete": count <= len(process_ids),
                "fresh_conout_opened": opened, "fresh_conout_error": fresh_error,
                "no_console": count == 0 and list_error == 6 and not opened and fresh_error in {2, 6}}}


# @beacon[
#   id=windows-fixture@native-thread-census,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Enumerates actual Toolhelp thread IDs for the current owned process at one checkpoint with the calling native thread marked; complements rather than infers from Python threading and is never a continuous descendant or final-exit census.,
# ]
def native_thread_inventory():
    """Return one actual native-thread census for this process, not a continuous trace."""
    import time

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)

    class ThreadEntry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ThreadID", wintypes.DWORD), ("th32OwnerProcessID", wintypes.DWORD),
                    ("tpBasePri", wintypes.LONG), ("tpDeltaPri", wintypes.LONG), ("dwFlags", wintypes.DWORD)]

    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.Thread32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(ThreadEntry)]
    kernel.Thread32First.restype = wintypes.BOOL
    kernel.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(ThreadEntry)]
    kernel.Thread32Next.restype = wintypes.BOOL
    kernel.GetCurrentThreadId.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    snapshot = kernel.CreateToolhelp32Snapshot(4, 0)  # TH32CS_SNAPTHREAD
    if snapshot in (None, ctypes.c_void_p(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    rows = []
    current = kernel.GetCurrentThreadId()
    try:
        entry = ThreadEntry()
        entry.dwSize = ctypes.sizeof(ThreadEntry)
        if not kernel.Thread32First(snapshot, ctypes.byref(entry)):
            raise ctypes.WinError(ctypes.get_last_error())
        while True:
            if entry.th32OwnerProcessID == os.getpid():
                rows.append({"thread_id": entry.th32ThreadID, "owner_process_id": entry.th32OwnerProcessID,
                             "base_priority": entry.tpBasePri, "delta_priority": entry.tpDeltaPri,
                             "is_current_thread": entry.th32ThreadID == current})
            entry = ThreadEntry()
            entry.dwSize = ctypes.sizeof(ThreadEntry)
            if kernel.Thread32Next(snapshot, ctypes.byref(entry)):
                continue
            error = ctypes.get_last_error()
            if error == 18:  # ERROR_NO_MORE_FILES: the complete system snapshot was traversed.
                break
            raise ctypes.WinError(error)
    finally:
        if not kernel.CloseHandle(snapshot):
            raise ctypes.WinError(ctypes.get_last_error())
    return {"native_threads": rows, "native_thread_ids": sorted(row["thread_id"] for row in rows),
            "native_thread_count": len(rows), "native_thread_inventory_complete": True,
            "native_thread_sample_qpc": time.perf_counter(),
            "native_thread_scope": "Toolhelp32 current-process census at one checkpoint; not continuous or post-exit"}


# @beacon[
#   id=windows-fixture@output-reachability-census,
#   role=native_output_inventory: test-only native modules and retained-output evidence,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Records loaded-image hashes streams CRT/standard/file handles actual placement both independent console oracles and a Toolhelp native-thread census; its fresh CONOUT$ attempt never attaches allocates or writes and pre-server/running/drain observations do not install capture or import the server early.,
# ]
def native_output_inventory(stage, *, lifecycle=None, traffic=None):
    """Pin native loaded images/retained handles in an owned fixture process.

    This observer does not capture output. In particular its pre-server-import
    sample is NOT a claim that the production capture call has been installed.
    Every path read is an already-loaded image or the fixture's own scratch.
    """
    import hashlib
    import time

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    current = kernel.GetCurrentProcess
    current.restype = wintypes.HANDLE
    process = current()
    kernel.GetStdHandle.argtypes = [wintypes.DWORD]
    kernel.GetStdHandle.restype = wintypes.HANDLE
    kernel.GetFileType.argtypes = [wintypes.HANDLE]
    kernel.GetFileType.restype = wintypes.DWORD
    kernel.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.GetConsoleMode.restype = wintypes.BOOL
    kernel.GetModuleFileNameW.argtypes = [wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD]
    kernel.GetModuleFileNameW.restype = wintypes.DWORD
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    psapi.EnumProcessModulesEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.HMODULE),
                                          wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.DWORD]
    psapi.EnumProcessModulesEx.restype = wintypes.BOOL
    capacity = 256
    while True:
        modules = (wintypes.HMODULE * capacity)()
        required = wintypes.DWORD()
        if not psapi.EnumProcessModulesEx(process, modules, ctypes.sizeof(modules), ctypes.byref(required), 3):
            raise ctypes.WinError(ctypes.get_last_error())
        if required.value <= ctypes.sizeof(modules):
            break
        capacity = required.value // ctypes.sizeof(wintypes.HMODULE) + 16

    images = []
    for handle in modules[:required.value // ctypes.sizeof(wintypes.HMODULE)]:
        name = ctypes.create_unicode_buffer(32768)
        if not kernel.GetModuleFileNameW(handle, name, len(name)):
            raise ctypes.WinError(ctypes.get_last_error())
        path = Path(name.value)
        info = path.stat()
        key = (str(path).casefold(), info.st_size, info.st_mtime_ns)
        hashes = getattr(native_output_inventory, "_hashes", None)
        if hashes is None:
            hashes = native_output_inventory._hashes = {}
        if key not in hashes:
            digest = hashlib.sha256()
            with path.open("rb") as source:
                for block in iter(lambda: source.read(1024 * 1024), b""):
                    digest.update(block)
            hashes[key] = digest.hexdigest()
        images.append({"path": str(path), "size": info.st_size, "sha256": hashes[key]})

    def describe_handle(value):
        mode = wintypes.DWORD()
        return {"value": value, "file_type": kernel.GetFileType(value),
                "console_mode": mode.value if kernel.GetConsoleMode(value, ctypes.byref(mode)) else None}

    std_handles = {name: describe_handle(kernel.GetStdHandle(number & 0xffffffff))
                   for name, number in (("stdin", -10), ("stdout", -11), ("stderr", -12))}
    import msvcrt
    # CPython uses the dynamic UCRT. Read its maximum and table; this is not a
    # claim that an extension with a private static CRT shares that table.
    ucrt = ctypes.CDLL("ucrtbase")
    ucrt._getmaxstdio.restype = ctypes.c_int
    max_stdio = ucrt._getmaxstdio()
    descriptors = []
    for fd in range(max_stdio):
        try:
            value = msvcrt.get_osfhandle(fd)
        except OSError:
            continue
        descriptors.append({"fd": fd, **describe_handle(value)})

    # ProcessHandleInformation describes THIS process's handle table. No
    # foreign process handle is opened, and no potentially blocking object-
    # name query is attempted on a pipe/socket.
    class HandleEntry(ctypes.Structure):
        _fields_ = [(name, ctypes.c_size_t) for name in ("handle", "handle_count", "pointer_count")] + [
            (name, wintypes.ULONG) for name in ("granted_access", "object_type_index", "handle_attributes", "reserved")]

    ntdll = ctypes.WinDLL("ntdll")
    query = ntdll.NtQueryInformationProcess
    query.argtypes = [wintypes.HANDLE, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)]
    query.restype = wintypes.LONG
    size = 65536
    while True:
        buffer = ctypes.create_string_buffer(size)
        required_bytes = wintypes.ULONG()
        status = query(process, 51, buffer, size, ctypes.byref(required_bytes))
        if status >= 0:
            break
        if status & 0xffffffff not in (0xc0000004, 0x80000005):
            raise OSError(f"NtQueryInformationProcess(ProcessHandleInformation): {status & 0xffffffff:#x}")
        size = max(size * 2, required_bytes.value)
    count = ctypes.c_size_t.from_buffer(buffer).value
    offset = 2 * ctypes.sizeof(ctypes.c_size_t)
    if offset + count * ctypes.sizeof(HandleEntry) > size:
        raise AssertionError("native handle inventory exceeds returned allocation")
    handles = []
    for i in range(count):
        item = HandleEntry.from_buffer_copy(buffer, offset + i * ctypes.sizeof(HandleEntry))
        handles.append({name: getattr(item, name) for name, _ in HandleEntry._fields_})

    record = {"schema": 1, "stage": stage, "pid": os.getpid(), "sampled": time.time(),
              "python": sys.version, "executable": sys.executable, "base_executable": sys._base_executable,
              "argv": sys.argv, "sys_path": sys.path, "lifecycle": lifecycle, "traffic": traffic,
              "observer_only_no_capture": True, "modules": sorted(images, key=lambda item: item["path"].casefold()),
              "streams": {name: _census_stream(getattr(sys, name)) for name in
                          ("stdin", "stdout", "stderr", "__stdin__", "__stdout__", "__stderr__")},
              "std_handles": std_handles, "ucrt_max_stdio": max_stdio, "ucrt_descriptors": descriptors,
              "process_handles": handles, "native_handle_snapshot_count": count,
              "handle_names_not_queried": "avoid blocking pipe/socket name queries"}
    record.update(native_console_placement())
    import threading
    record["python_threads"] = [{"name": item.name, "ident": item.ident, "daemon": item.daemon,
                                 "retained_stderr": _census_stream(getattr(item, "_stderr", None))}
                                for item in threading.enumerate()]
    record.update(native_thread_inventory())
    click = sys.modules.get("click._winconsole")
    record["click_cached_std_handles"] = ({name: getattr(click, name, None)
                                           for name in ("STDIN_HANDLE", "STDOUT_HANDLE", "STDERR_HANDLE")}
                                          if click is not None else None)
    record["pyrepl_console_imported"] = "_pyrepl.windows_console" in sys.modules
    scratch = Path(os.environ["NEXUS_FIXTURE_SCRATCH"])
    sequence = getattr(native_output_inventory, "_sequence", 0)
    native_output_inventory._sequence = sequence + 1
    target = scratch / f"output-census-{os.getpid()}-{sequence:03}-{stage}.json"
    target.write_text(json.dumps(record, indent=2), encoding="utf-8")
    return target.name


NATIVE_THREAD_REQUIRED_STAGES = ('earliest-file-graph', 'pre-capture', 'post-capture', 'late-finalization')


# @beacon[
#   id=windows-fixture@native-thread-oracle,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Independently requires staged actual native-thread identities and the new nexus-output-file worker at adoption while rejecting missing current-thread owner count stage or worker evidence; scoped staged evidence is not continuous descendant or installed-release proof.,
# ]
def verify_native_thread_censuses(records, expected_pids, *, required_stages=NATIVE_THREAD_REQUIRED_STAGES):
    """Verify staged native-thread records without treating them as a continuous trace."""
    expected_pids = set(expected_pids)
    assert expected_pids, 'native-thread verification requires at least one actual interpreter'
    required_stages = set(required_stages)
    grouped = {pid: {} for pid in expected_pids}
    for record in records:
        pid = record['pid']
        if pid not in expected_pids:
            continue
        assert record['native_thread_inventory_complete'] is True
        assert record['native_thread_scope'] == 'Toolhelp32 current-process census at one checkpoint; not continuous or post-exit'
        assert isinstance(record['native_thread_sample_qpc'], (int, float)) and record['native_thread_sample_qpc'] > 0
        rows = record['native_threads']
        assert rows and record['native_thread_count'] == len(rows)
        identifiers = [row['thread_id'] for row in rows]
        assert len(set(identifiers)) == len(identifiers)
        assert record['native_thread_ids'] == sorted(identifiers)
        for row in rows:
            assert isinstance(row['thread_id'], int) and row['thread_id'] > 0
            assert row['owner_process_id'] == pid
            assert isinstance(row['base_priority'], int) and isinstance(row['delta_priority'], int)
            assert isinstance(row['is_current_thread'], bool)
        assert sum(row['is_current_thread'] for row in rows) == 1
        if record['stage'] in required_stages:
            assert record['stage'] not in grouped[pid], 'duplicate required-stage census needs explicit chronology'
        grouped[pid][record['stage']] = record
    assert set(grouped) == expected_pids
    for pid, stages in grouped.items():
        assert set(stages) >= required_stages, (pid, sorted(required_stages - set(stages)))
        before = stages['pre-capture']
        after = stages['post-capture']
        before_workers = [row for row in before['python_threads'] if row['name'] == 'nexus-output-file']
        after_workers = [row for row in after['python_threads'] if row['name'] == 'nexus-output-file']
        assert not before_workers and len(after_workers) == 1
        worker = after_workers[0]
        assert isinstance(worker['ident'], int) and worker['ident'] > 0
        assert worker['ident'] in after['native_thread_ids']
        assert worker['ident'] not in before['native_thread_ids']
    return {'scope': 'staged actual native-thread censuses, not continuous descendants or installed-release proof',
            'required_stages': sorted(required_stages),
            'processes': [{'pid': pid, 'stages': sorted(grouped[pid]),
                           'native_thread_counts': {stage: grouped[pid][stage]['native_thread_count'] for stage in sorted(grouped[pid])},
                           'output_worker_ident': next(row['ident'] for row in grouped[pid]['post-capture']['python_threads']
                                                       if row['name'] == 'nexus-output-file')}
                          for pid in sorted(grouped)]}


def install():
    global _installed_pid
    if _installed_pid == os.getpid():
        return
    try:
        _install()
        _installed_pid = os.getpid()
    except Exception as error:
        # site.addpackage catches Exception and otherwise continues startup.
        # A fixture must not serve unowned if its first ownership write fails.
        import traceback
        try:
            (Path(os.environ['NEXUS_FIXTURE_SCRATCH']) / f'bootstrap-failure-{os.getpid()}.json').write_text(
                json.dumps({'error': repr(error), 'traceback': traceback.format_exc(), 'argv': sys.argv}),
                encoding='utf-8')
        except Exception:
            pass
        raise SystemExit("native fixture ownership/bootstrap failed") from error


def _broker_candidate_command():
    """Do not import test support during the pristine installed-inventory probe."""
    return bool(os.environ.get('D2_BROKER_QUALIFICATION') and sys.argv and sys.argv[0] == '-m'
                and 'http' not in sys.argv)


def _install():
    scratch = Path(os.environ["NEXUS_FIXTURE_SCRATCH"])
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(ctypes.c_uint64)] * 4
    handle = kernel.GetCurrentProcess()
    kernel.GetConsoleWindow.restype = wintypes.HWND
    console = kernel.GetConsoleWindow()
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.IsWindowVisible.argtypes = [wintypes.HWND]
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    console_owner = wintypes.DWORD()
    if console:
        user.GetWindowThreadProcessId(console, ctypes.byref(console_owner))
    times = [ctypes.c_uint64() for _ in range(4)]
    if not kernel.GetProcessTimes(handle, *(ctypes.byref(item) for item in times)):
        raise ctypes.WinError(ctypes.get_last_error())
    image, length = ctypes.create_unicode_buffer(32768), wintypes.DWORD(32768)
    if not kernel.QueryFullProcessImageNameW(handle, 0, image, ctypes.byref(length)):
        raise ctypes.WinError(ctypes.get_last_error())
    record = {
        "schema": 1, "lane_id": scratch.name, "phase": os.environ.get("NEXUS_FIXTURE_PHASE", "interpreter"),
        "pid": os.getpid(), "parent_pid": os.getppid(), "creation_filetime": times[0].value,
        "executable": image.value, "python_executable": sys.executable,
        "base_executable": sys._base_executable,
        "source_root": os.environ.get("NEXUS_RESTART_SOURCE_ROOT"),
        "port": int(os.environ.get("WORKFLOWY_MCP_HTTP_PORT", "0")),
        "spawn_kind": "venv-interpreter-before-heavy-imports", "before_server_import": True,
        "job_name": os.environ.get("NEXUS_FIXTURE_JOB_NAME"),
        "console_hwnd": console or 0, "console_owner_pid": console_owner.value,
        "console_visible": bool(console and user.IsWindowVisible(console)),
    }
    record.update(native_console_placement())
    records = scratch / "process-records"
    records.mkdir(exist_ok=True)
    target = records / f"{record['pid']}-{record['creation_filetime']}.json"
    temporary = target.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(record, stream)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(target)
    expected_path = scratch / "contained-desktop.json"
    if os.environ.get("NEXUS_FIXTURE_CIM_CHAIN") == "1":
        expected_path = scratch / "wmi-custody.json"
        expected = json.loads(expected_path.read_text(encoding="utf-8-sig"))["placement"]
    else:
        expected = json.loads(expected_path.read_text(encoding="utf-8-sig"))
    if (record["station"] != expected["station"] or record["desktop"] != expected["desktop"]
            or record["uoi_flags"] & 1):
        raise AssertionError("owned interpreter is outside the recorded non-visible station/desktop")
    if os.environ.get('D2_EXIT_MODE') in {'file', 'graph'}:
        # Pin current support while its overlay is still first. A dependency
        # site's own fixture .pth can otherwise prepend an older support copy.
        import windows_launch_file_fixture
        import windows_launch_graph_fixture
    if os.environ.get('D2_PUBLIC_SHIM_OBJECT_CASE') and sys.argv == ['-m']:
        # Only the unchanged default native shim has exactly this argv. The
        # outer -c driver, HTTP target and held script child cannot pass here.
        # Record-first custody is already durable; retain these exact-parent
        # sentinels until the real creator exits after its target creation.
        global _public_shim_object_owners
        from windows_launch_file_fixture import create_object_sentinels, write_json
        case = Path(os.environ['D2_PUBLIC_SHIM_OBJECT_CASE'])
        case.mkdir(parents=True, exist_ok=True)
        _public_shim_object_owners = create_object_sentinels(case)
        write_json(case / 'shim-environment.json', {
            'environment': dict(os.environ), 'argv': sys.argv,
            'executable': sys.executable, 'base_executable': sys._base_executable})
    if _broker_candidate_command():
        from windows_broker_qualification import bootstrap, is_broker_command
        if is_broker_command():
            bootstrap(scratch, record)
    if os.environ.get("D2_OUTPUT_QUALIFICATION") and "http" in sys.argv:
        from windows_output_qualification import bootstrap
        bootstrap(scratch)
    if os.environ.get('D2_SEMANTIC_QUALIFICATION') and 'http' in sys.argv:
        from windows_semantic_qualification import bootstrap
        bootstrap(scratch)
    if os.environ.get("D2_NATIVE_LANE") and "http" in sys.argv:
        # Install AFTER the normal server import finishes, never pre-import it.
        # U02 must see the actual production __main__ startup/capture ordering.
        import importlib.abc
        import importlib.machinery

        class FixtureLoader:
            def __init__(self, wrapped, fullname):
                self.wrapped = wrapped
                self.fullname = fullname

            def create_module(self, spec):
                return self.wrapped.create_module(spec)

            def exec_module(self, module):
                if self.fullname == "workflowy_mcp.daemon_output":
                    self.wrapped.exec_module(module)
                    original = module.install_daemon_output

                    def observed_install():
                        native_output_inventory("pre-capture")
                        if os.environ.get("D2_OUTPUT_QUALIFICATION"):
                            from windows_output_qualification import observe_install
                            owner = observe_install(module, scratch, original)
                        else:
                            owner = original()
                        native_output_inventory("post-capture")
                        return owner

                    module.install_daemon_output = observed_install
                    return
                if os.environ.get("D2_OUTPUT_CENSUS"):
                    native_output_inventory("pre-server-import")
                self.wrapped.exec_module(module)
                from windows_fixture_hooks import configure
                configure(module, scratch)

        class FixtureFinder:
            def find_spec(self, fullname, path=None, target=None):
                if fullname != "workflowy_mcp.server" and not (
                    fullname == "workflowy_mcp.daemon_output" and (os.environ.get("D2_OUTPUT_CENSUS") or os.environ.get("D2_OUTPUT_QUALIFICATION"))):
                    return None
                spec = importlib.machinery.PathFinder.find_spec(fullname, path, target)
                spec.loader = FixtureLoader(spec.loader, fullname)
                if fullname == "workflowy_mcp.server":
                    sys.meta_path.remove(self)
                return spec

        sys.meta_path.insert(0, FixtureFinder())
    if os.environ.get('D2_OUTPUT_CENSUS') and 'http' in sys.argv:
        import atexit
        # Registered before server/adoption callbacks, so this is the fixture's
        # last actual native-thread census during interpreter finalization.
        atexit.register(native_output_inventory, 'late-finalization')
        if not os.environ.get('D2_NATIVE_LANE'):
            # File mode's other fixture loader owns the import seam. Observe the
            # actual install return directly instead of requiring its hook order.
            def post_capture_profile(frame, event, arg):
                if (event == 'return' and frame.f_code.co_name == 'install_daemon_output'
                        and frame.f_code.co_filename.replace('\\', '/').endswith('/daemon_output.py')):
                    native_output_inventory('post-capture')
                return None
            sys.setprofile(post_capture_profile)
