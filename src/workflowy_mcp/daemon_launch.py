"""No-host Windows launch contract v1 (also WorkflowyNexusDeployment.psm1).

The two in-process bindings implement this ONE sequence, before Python runs:
1. Resolve broker_protocol.log_dir against the CHILD cwd. Create a unique
   workflowy-mcp-server-pending-<nonce>.log.tmp. Open FILE_APPEND_DATA (never
   FILE_WRITE_DATA), SYNCHRONIZE and FILE_READ_ATTRIBUTES, share R/W/DELETE.
   Duplicate distinct inheritable stdout/stderr handles to that file object;
   stdin is NUL. A separate noninherited DELETE handle owns the name binding.
2. Create the allowed base python.exe with logical argv[0]=the caller's venv
   interpreter, __PYVENV_LAUNCHER__ in a copied CHILD environment only, and
   DETACHED|NEW_PROCESS_GROUP|SUSPENDED|UNICODE_ENV|EXTENDED_STARTUP. The exact
   inherited handle list contains ONLY stdin/stdout/stderr. No desktop setting.
3. While suspended, preserve a canonical PID-name collision under a unique
   same-prefix .closed-<UTC>-<nonce>.log; rename the pending OPEN file to
   workflowy-mcp-server-<actual PID>.log with FileRenameInfo. Never copy bytes
   or overwrite an old file. Close the DELETE handle. Open FILE_READ_DATA with
   share R/W (NOT DELETE), duplicate it noninheritable INTO the child and close
   the parent copy. This is lifetime custody, not a reader or capture worker.
4. Resume; close parent standard/thread/attribute handles. The descriptor owns
   the actual process handle/PID, actual log path and logging-error status.
   poll observes that handle (including real exit 259); close never kills.

Storage failure is best-effort: keep an obtained file even if binding fails;
use NUL only when no file was obtained, report actual path/error, and continue
the ordinary start. No console, host, pipe, retry-until-disk-recovers, log gate,
new setting, readiness/shutdown deadline or running-daemon termination policy.
Only a technical creation/resume failure releases an OWNED UNRESUMED process;
it never terminates a process that executed. Failed creation removes its own
unused file. The Start and shim controllers retain their existing observation
and retry policies; this module imposes none. Raw bytes append directly; the
separate managed facade adopts, rather than replaces, these destinations.

Import is stdlib-only and creates no file, DLL binding, sink or process.
"""
from __future__ import annotations

import ctypes
from datetime import datetime, timezone
import os
import json
import subprocess
import sys
from uuid import uuid4


LAUNCH_CONTRACT_VERSION = 1
FILE_APPEND_DATA = 0x0004
FILE_READ_DATA = 0x0001
FILE_READ_ATTRIBUTES = 0x0080
SYNCHRONIZE = 0x00100000
DELETE = 0x00010000
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 1
FILE_SHARE_WRITE = 2
FILE_SHARE_DELETE = 4
CREATE_NEW = 1
OPEN_EXISTING = 3
DETACHED_PROCESS = 8
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_SUSPENDED = 4
CREATE_UNICODE_ENVIRONMENT = 0x00000400
EXTENDED_STARTUPINFO_PRESENT = 0x00080000
CREATION_FLAGS = (DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_SUSPENDED
                  | CREATE_UNICODE_ENVIRONMENT | EXTENDED_STARTUPINFO_PRESENT)
STARTF_USESTDHANDLES = 0x100
PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
PROC_THREAD_ATTRIBUTE_JOB_LIST = 0x0002000D
INFINITE = 0xFFFFFFFF
DWORD, WORD, BOOL, HANDLE = ctypes.c_uint32, ctypes.c_uint16, ctypes.c_int32, ctypes.c_void_p


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [("length", DWORD), ("descriptor", ctypes.c_void_p), ("inherit", BOOL)]


class _StartupInfo(ctypes.Structure):
    _fields_ = [("cb", DWORD), ("reserved", ctypes.c_wchar_p),
                ("desktop", ctypes.c_wchar_p), ("title", ctypes.c_wchar_p),
                ("x", DWORD), ("y", DWORD), ("x_size", DWORD), ("y_size", DWORD),
                ("x_chars", DWORD), ("y_chars", DWORD), ("fill", DWORD),
                ("flags", DWORD), ("show", WORD), ("reserved_size", WORD),
                ("reserved_bytes", ctypes.c_void_p), ("stdin", HANDLE),
                ("stdout", HANDLE), ("stderr", HANDLE)]


class _StartupInfoEx(ctypes.Structure):
    _fields_ = [("startup", _StartupInfo), ("attributes", ctypes.c_void_p)]


class _ProcessInformation(ctypes.Structure):
    _fields_ = [("process", HANDLE), ("thread", HANDLE), ("pid", DWORD), ("tid", DWORD)]


class _FileRenameInfo(ctypes.Structure):
    _fields_ = [("flags", DWORD), ("root", HANDLE), ("name_bytes", DWORD), ("name", WORD * 1)]


class _JobBasicLimits(ctypes.Structure):
    _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
                ("flags", DWORD), ("min_working_set", ctypes.c_size_t),
                ("max_working_set", ctypes.c_size_t), ("active_processes", DWORD),
                ("affinity", ctypes.c_size_t), ("priority", DWORD), ("scheduling", DWORD)]


class _IOCounters(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint64) for name in
                ("read_ops", "write_ops", "other_ops", "read_bytes", "write_bytes", "other_bytes")]


class _JobExtendedLimits(ctypes.Structure):
    _fields_ = [("basic", _JobBasicLimits), ("io", _IOCounters),
                ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t)]


class _WindowsAPI:
    """Thin native operations; launch and frontend owners supply ordering."""

    def __init__(self):
        k = self.dll = ctypes.WinDLL("kernel32", use_last_error=True)
        pointer = ctypes.c_void_p
        signatures = {
            "CreateFileW": (HANDLE, [ctypes.c_wchar_p, DWORD, DWORD, pointer, DWORD, DWORD, HANDLE]),
            "CloseHandle": (BOOL, [HANDLE]),
            "GetCurrentProcess": (HANDLE, []),
            "DuplicateHandle": (BOOL, [HANDLE, HANDLE, HANDLE, ctypes.POINTER(HANDLE), DWORD, BOOL, DWORD]),
            "InitializeProcThreadAttributeList": (BOOL, [pointer, DWORD, DWORD, ctypes.POINTER(ctypes.c_size_t)]),
            "UpdateProcThreadAttribute": (BOOL, [pointer, DWORD, ctypes.c_size_t, pointer, ctypes.c_size_t, pointer, pointer]),
            "DeleteProcThreadAttributeList": (None, [pointer]),
            "CreateProcessW": (BOOL, [ctypes.c_wchar_p, ctypes.c_wchar_p, pointer, pointer, BOOL, DWORD, pointer, ctypes.c_wchar_p, pointer, pointer]),
            "MoveFileExW": (BOOL, [ctypes.c_wchar_p, ctypes.c_wchar_p, DWORD]),
            "SetFileInformationByHandle": (BOOL, [HANDLE, ctypes.c_int, pointer, DWORD]),
            "ResumeThread": (DWORD, [HANDLE]),
            "WaitForSingleObject": (DWORD, [HANDLE, DWORD]),
            "GetExitCodeProcess": (BOOL, [HANDLE, ctypes.POINTER(DWORD)]),
            "TerminateProcess": (BOOL, [HANDLE, ctypes.c_uint]),
            "DeleteFileW": (BOOL, [ctypes.c_wchar_p]),
            "CreateFileMappingW": (HANDLE, [HANDLE, pointer, DWORD, DWORD, DWORD, ctypes.c_wchar_p]),
            "MapViewOfFile": (pointer, [HANDLE, DWORD, DWORD, DWORD, ctypes.c_size_t]),
            "UnmapViewOfFile": (BOOL, [pointer]),
            "CreateSemaphoreW": (HANDLE, [pointer, ctypes.c_int32, ctypes.c_int32, ctypes.c_wchar_p]),
            "ReleaseSemaphore": (BOOL, [HANDLE, ctypes.c_int32, pointer]),
            "SetHandleInformation": (BOOL, [HANDLE, DWORD, DWORD]),
            "GetStdHandle": (HANDLE, [DWORD]),
            "CreateEventW": (HANDLE, [pointer, BOOL, BOOL, ctypes.c_wchar_p]),
            "SetEvent": (BOOL, [HANDLE]),
            "CreatePipe": (BOOL, [ctypes.POINTER(HANDLE), ctypes.POINTER(HANDLE), pointer, DWORD]),
            "ReadFile": (BOOL, [HANDLE, pointer, DWORD, ctypes.POINTER(DWORD), pointer]),
            "WriteFile": (BOOL, [HANDLE, pointer, DWORD, ctypes.POINTER(DWORD), pointer]),
            "WaitForMultipleObjects": (DWORD, [DWORD, ctypes.POINTER(HANDLE), BOOL, DWORD]),
            "CreateJobObjectW": (HANDLE, [pointer, ctypes.c_wchar_p]),
            "SetInformationJobObject": (BOOL, [HANDLE, ctypes.c_int, pointer, DWORD]),
            "AssignProcessToJobObject": (BOOL, [HANDLE, HANDLE]),
        }
        for name, (restype, argtypes) in signatures.items():
            function = getattr(k, name)
            function.restype, function.argtypes = restype, argtypes

    def _error(self):
        return ctypes.WinError(ctypes.get_last_error())

    def open_file(self, path, access, share, *, inherit=False, creation=OPEN_EXISTING):
        attributes = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), None, inherit)
        value = self.dll.CreateFileW(path, access, share, ctypes.byref(attributes), creation, 0x80, None)
        if value == ctypes.c_void_p(-1).value:
            raise self._error()
        return value

    def duplicate(self, handle, *, target=None, inherit=False, access=None):
        result = HANDLE()
        current = self.dll.GetCurrentProcess()
        if not self.dll.DuplicateHandle(current, handle, current if target is None else target,
                                        ctypes.byref(result), access or 0, inherit, 2 if access is None else 0):
            raise self._error()
        return result.value

    def close(self, handle):
        if handle:
            self.dll.CloseHandle(handle)

    def create_process(self, base, argv, cwd, env, handles, *, jobs=()):
        size = ctypes.c_size_t()
        count = 2 if jobs else 1
        self.dll.InitializeProcThreadAttributeList(None, count, 0, ctypes.byref(size))
        if not size.value:
            raise self._error()
        attributes = ctypes.create_string_buffer(size.value)
        if not self.dll.InitializeProcThreadAttributeList(attributes, count, 0, ctypes.byref(size)):
            raise self._error()
        try:
            handle_list = (HANDLE * len(handles))(*handles)
            if not self.dll.UpdateProcThreadAttribute(attributes, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                                                      handle_list, ctypes.sizeof(handle_list), None, None):
                raise self._error()
            if jobs:
                job_list = (HANDLE * len(jobs))(*jobs)
                if not self.dll.UpdateProcThreadAttribute(attributes, 0, PROC_THREAD_ATTRIBUTE_JOB_LIST,
                                                          job_list, ctypes.sizeof(job_list), None, None):
                    raise self._error()
            startup = _StartupInfoEx()
            startup.startup.cb = ctypes.sizeof(startup)
            startup.startup.flags = STARTF_USESTDHANDLES
            startup.startup.stdin, startup.startup.stdout, startup.startup.stderr = handles[:3]
            startup.attributes = ctypes.cast(attributes, ctypes.c_void_p)
            process = _ProcessInformation()
            command = ctypes.create_unicode_buffer(subprocess.list2cmdline(argv))
            block = ctypes.create_unicode_buffer("\0".join(f"{key}={value}" for key, value in
                sorted(env.items(), key=lambda item: item[0].upper())) + "\0\0")
            if not self.dll.CreateProcessW(base, command, None, None, True, CREATION_FLAGS,
                                           block, cwd, ctypes.byref(startup), ctypes.byref(process)):
                raise self._error()
            return process.pid, process.process, process.thread
        finally:
            self.dll.DeleteProcThreadAttributeList(attributes)

    def preserve_collision(self, path, closed_path):
        if not self.dll.MoveFileExW(path, closed_path, 0):
            if ctypes.get_last_error() not in (2, 3):
                raise self._error()

    def rename(self, handle, path):
        """Count UTF-16 bytes, with a separate NUL for Win32 path conversion."""
        encoded = path.encode("utf-16-le", "surrogatepass")
        # FileNameLength excludes the terminator. SetFileInformationByHandle's
        # DOS-to-NT conversion also consumes FileName as a NUL-terminated path;
        # leaving it at the allocation boundary made real CIM Start intermittent.
        buffer = ctypes.create_string_buffer(_FileRenameInfo.name.offset + len(encoded) + ctypes.sizeof(WORD))
        info = ctypes.cast(buffer, ctypes.POINTER(_FileRenameInfo)).contents
        info.flags, info.root, info.name_bytes = 0, None, len(encoded)
        ctypes.memmove(ctypes.addressof(buffer) + _FileRenameInfo.name.offset, encoded, len(encoded))
        if not self.dll.SetFileInformationByHandle(handle, 3, buffer, len(buffer)):
            raise self._error()

    def resume(self, thread):
        if self.dll.ResumeThread(thread) == 0xFFFFFFFF:
            raise self._error()

    def poll(self, process):
        state = self.dll.WaitForSingleObject(process, 0)
        if state == 258:
            return None
        if state != 0:
            raise self._error()
        code = DWORD()
        if not self.dll.GetExitCodeProcess(process, ctypes.byref(code)):
            raise self._error()
        return code.value

    def terminate_unstarted(self, process):
        # Only technical creation cleanup, before ANY ResumeThread succeeded.
        if not self.dll.TerminateProcess(process, 1):
            raise self._error()
        if self.dll.WaitForSingleObject(process, 0xFFFFFFFF) != 0:
            raise self._error()

    def remove_file(self, path):
        self.dll.DeleteFileW(path)

    def noninheritable(self, handle):
        if not self.dll.SetHandleInformation(handle, 1, 0):
            raise self._error()

    def clear_standard_inheritance(self):
        for which in (-10, -11, -12):
            handle = self.dll.GetStdHandle(which & 0xFFFFFFFF)
            if handle not in (None, ctypes.c_void_p(-1).value):
                self.noninheritable(handle)

    def create_mapping(self, size):
        handle = self.dll.CreateFileMappingW(HANDLE(-1), None, 4, 0, size, None)
        if not handle:
            raise self._error()
        return handle

    def map_view(self, handle, size, *, readonly=False):
        address = self.dll.MapViewOfFile(handle, 4 if readonly else 6, 0, 0, size)
        if not address:
            raise self._error()
        return address

    def unmap_view(self, address):
        if address and not self.dll.UnmapViewOfFile(address):
            raise self._error()

    def create_semaphore(self):
        handle = self.dll.CreateSemaphoreW(None, 1, 1, None)
        if not handle:
            raise self._error()
        return handle

    def wait(self, handle):
        if self.dll.WaitForSingleObject(handle, INFINITE) != 0:
            raise self._error()

    def release_semaphore(self, handle):
        if not self.dll.ReleaseSemaphore(handle, 1, None):
            raise self._error()

    def create_event(self):
        handle = self.dll.CreateEventW(None, True, False, None)
        if not handle:
            raise self._error()
        return handle

    def set_event(self, handle):
        if not self.dll.SetEvent(handle):
            raise self._error()

    def wait_ready_or_exit(self, ready, process):
        handles = (HANDLE * 2)(ready, process)
        result = self.dll.WaitForMultipleObjects(2, handles, False, INFINITE)
        if result not in (0, 1):
            raise self._error()
        if result == 1:
            raise RuntimeError(f"public frontend exited before listener startup (exit {self.poll(process)})")

    def create_pipe(self):
        read, write = HANDLE(), HANDLE()
        if not self.dll.CreatePipe(ctypes.byref(read), ctypes.byref(write), None, 0):
            raise self._error()
        return read.value, write.value

    def write_pipe(self, handle, data):
        while data:
            count = DWORD()
            if not self.dll.WriteFile(handle, data, len(data), ctypes.byref(count), None):
                raise self._error()
            data = data[count.value:]

    def read_pipe(self, handle):
        parts = []
        while True:
            buffer, count = ctypes.create_string_buffer(4096), DWORD()
            if not self.dll.ReadFile(handle, buffer, len(buffer), ctypes.byref(count), None):
                if ctypes.get_last_error() == 109:  # The bootstrap writer closed its end.
                    break
                raise self._error()
            if not count.value:
                break
            parts.append(buffer.raw[:count.value])
        return b"".join(parts)

    def create_job(self):
        job = self.dll.CreateJobObjectW(None, None)
        if not job:
            raise self._error()
        try:
            self.configure_job(job, kill_on_close=True)
        except BaseException:
            self.close(job)
            raise
        return job

    def configure_job(self, job, *, kill_on_close):
        limits = _JobExtendedLimits()
        # SILENT_BREAKAWAY_OK keeps unrelated subprocess lifetimes unchanged.
        limits.basic.flags = 0x1000 | (0x2000 if kill_on_close else 0)
        if not self.dll.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise self._error()

    def assign_current_process(self, job):
        if not self.dll.AssignProcessToJobObject(job, self.dll.GetCurrentProcess()):
            raise self._error()


class LaunchDescriptor:
    """Custody of one actual interpreter observation handle, never a wrapper."""

    def __init__(self, kernel, process, pid, log_path, logging_error):
        self._kernel, self._process = kernel, process
        self.pid, self.log_path, self.logging_error = pid, log_path, logging_error

    def poll(self):
        return self._kernel.poll(self._process)

    def close(self):
        process, self._process = self._process, None
        self._kernel.close(process)

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


def resolve_log_directory(cwd, log_directory=None):
    """Use the existing path authority; relative overrides use the child cwd."""
    if log_directory is None:
        from .broker_protocol import log_dir
        log_directory = log_dir()
    return os.path.abspath(os.path.join(cwd, log_directory))


# @beacon[
#   id=daemon-launch@launch_daemon,
#   role=no-host actual-interpreter launch and pre-resume file custody,
#   slice_labels=ra-logging,nexus-loading-flow,
#   kind=ast,
#   comment=Creates the base interpreter detached and suspended with only explicit append-file standard handles; binds that same file to its actual PID and installs noninherited read-lifetime custody before resume; storage errors keep ordinary startup and actual-process observation without a capture host console or pipe.,
# ]
def launch_daemon(base_executable, venv_executable, argv, *, cwd=None, env=None,
                  log_directory=None, _kernel=None):
    """Implement launch contract v1; preserve argv and the parent's environment."""
    return _launch_bound_process(
        base_executable, venv_executable, argv, cwd=cwd, env=env,
        log_directory=log_directory, _kernel=_kernel,
    )


def _launch_bound_process(base_executable, venv_executable, argv, *, cwd=None, env=None,
                          log_directory=None, _kernel=None, extra_handles=(), jobs=(),
                          before_resume=None):
    """One native output binding sequence for both actual interpreter roles."""
    kernel = _kernel if _kernel is not None else _WindowsAPI()
    cwd = os.path.abspath(cwd or os.getcwd())
    child_env = dict(os.environ if env is None else env)
    # Windows env names are case-insensitive: replace rather than duplicate.
    for key in list(child_env):
        if key.upper() == "__PYVENV_LAUNCHER__":
            del child_env[key]
    child_env["__PYVENV_LAUNCHER__"] = venv_executable
    owned, errors = [], []
    process = None
    resumed = False
    actual_path = None
    file_obtained = False
    rename_handle = None
    try:
        stdin_original = kernel.open_file("NUL", GENERIC_READ, 3)
        owned.append(stdin_original)
        stdin = kernel.duplicate(stdin_original, inherit=True)
        owned.append(stdin)
        try:
            directory = resolve_log_directory(cwd, log_directory)
            os.makedirs(directory, exist_ok=True)
            pending = os.path.join(directory, f"workflowy-mcp-server-pending-{uuid4().hex}.log.tmp")
            original = kernel.open_file(pending, FILE_APPEND_DATA | SYNCHRONIZE | FILE_READ_ATTRIBUTES,
                                        7, creation=CREATE_NEW)
            owned.append(original)
            stdout = kernel.duplicate(original, inherit=True)
            owned.append(stdout)
            actual_path, file_obtained = pending, True
        except (OSError, ValueError) as error:
            errors.append(f"log open: {error}")
            original = kernel.open_file("NUL", GENERIC_WRITE, 3)
            owned.append(original)
            stdout = kernel.duplicate(original, inherit=True)
            owned.append(stdout)
        stderr = kernel.duplicate(stdout, inherit=True)
        owned.append(stderr)
        if file_obtained:
            try:
                rename_handle = kernel.open_file(actual_path, DELETE | SYNCHRONIZE | FILE_READ_ATTRIBUTES, 7)
                owned.append(rename_handle)
            except OSError as error:
                errors.append(f"log rename handle: {error}")
        options = {"jobs": jobs} if jobs else {}
        pid, process, thread = kernel.create_process(
            base_executable, argv, cwd, child_env,
            (stdin, stdout, stderr, *extra_handles), **options,
        )
        owned.append(thread)
        if file_obtained:
            if rename_handle is not None:
                try:
                    canonical = os.path.join(directory, f"workflowy-mcp-server-{pid}.log")
                    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
                    closed = canonical[:-4] + f".closed-{stamp}-{uuid4().hex}.log"
                    kernel.preserve_collision(canonical, closed)
                    kernel.rename(rename_handle, canonical)
                    actual_path = canonical
                except OSError as error:
                    errors.append(f"log PID binding: {error}")
                finally:
                    kernel.close(rename_handle)
                    owned.remove(rename_handle)
            try:
                lifetime = kernel.open_file(actual_path, FILE_READ_DATA | SYNCHRONIZE | FILE_READ_ATTRIBUTES, 3)
                try:
                    kernel.duplicate(lifetime, target=process, inherit=False)
                finally:
                    kernel.close(lifetime)
            except OSError as error:
                errors.append(f"log lifetime handle: {error}")
        if before_resume is not None:
            before_resume()
        kernel.resume(thread)
        resumed = True
        return LaunchDescriptor(kernel, process, pid, actual_path, "; ".join(errors) or None)
    except BaseException:
        if process is not None and not resumed:
            kernel.terminate_unstarted(process)
        raise
    finally:
        for handle in reversed(owned):
            kernel.close(handle)
        if not resumed:
            kernel.close(process)
            if actual_path is not None:
                kernel.remove_file(actual_path)


class FrontendProcess:
    """Construction and planned join handles, never a supervisor or death watcher."""

    def __init__(self, kernel, child, frontend_job, planned_exit, listener_ready):
        self.kernel, self.child = kernel, child
        self.frontend_job = frontend_job
        self.planned_exit, self.listener_ready = planned_exit, listener_ready

    def request_planned_exit(self):
        self.kernel.set_event(self.planned_exit)

    def join(self):
        self.kernel.wait(self.child._process)

    def close(self):
        # The runner calls this after the actual process join on the planned
        # path. Closing an occupied job on an aborted start is cold failure.
        self.child.close()
        for name in ("frontend_job", "planned_exit", "listener_ready"):
            handle = getattr(self, name)
            setattr(self, name, None)
            self.kernel.close(handle)


# @beacon[
#   id=daemon-launch@launch_public_frontend,
#   slice_labels=nexus-loading-flow,nexus--daemon,nexus--mcp-api,
#   kind=ast,
#   comment=Creates the public interpreter atomically in its kill-on-close job with explicit bootstrap read capabilities and pre-resume PID-bound output; gives it the sole execution-job handle before assigning the owner and resuming. Joined bootstrap and listener readiness add no timer watcher or restart policy.,
# ]
def launch_public_frontend(metadata, *, private_url, token, public_options,
                           log_directory=None):
    """Run off-loop; capture the actual base/venv pair without deployment selection."""
    kernel = _WindowsAPI()
    owned, inherited = [], []
    child = None
    try:
        frontend_job = kernel.create_job()
        owned.append(frontend_job)
        execution_job = kernel.create_job()
        owned.append(execution_job)
        planned_exit, listener_ready = kernel.create_event(), kernel.create_event()
        owned.extend((planned_exit, listener_ready))
        pipe_read, pipe_write = kernel.create_pipe()
        owned.extend((pipe_read, pipe_write))
        handles = {}
        for name, handle, access in (
            ("metadata", metadata.mapping_handle, 4),  # FILE_MAP_READ only.
            ("semaphore", metadata.semaphore_handle, None),
            ("planned_exit", planned_exit, None),
            ("listener_ready", listener_ready, None),
            ("execution_job", execution_job, None),
            ("bootstrap", pipe_read, None),
        ):
            duplicate = kernel.duplicate(handle, inherit=True, access=access)
            inherited.append(duplicate)
            handles[name] = duplicate

        def bind_execution():
            kernel.assign_current_process(execution_job)
            # The suspended child already owns its inherited handle. Neither
            # the original nor the spawn-only duplicate may keep that job alive.
            kernel.close(execution_job)
            owned.remove(execution_job)
            kernel.close(handles["execution_job"])
            inherited.remove(handles["execution_job"])

        child = _launch_bound_process(
            sys._base_executable, sys.executable,
            [sys.executable, "-I", "-m", "workflowy_mcp.daemon_frontend",
             "--bootstrap-handle", str(handles["bootstrap"])],
            cwd=os.getcwd(), env=dict(os.environ), log_directory=log_directory,
            _kernel=kernel, extra_handles=tuple(inherited), jobs=(frontend_job,),
            before_resume=bind_execution,
        )
        for handle in inherited:
            kernel.close(handle)
        inherited.clear()
        kernel.close(pipe_read)
        owned.remove(pipe_read)
        # Closing the write end is the only bootstrap framing. The child may
        # import the app only after this complete payload has been read.
        try:
            kernel.write_pipe(pipe_write, json.dumps({
                "role": "public", "private_url": private_url, "token": token,
                "public_options": public_options, "handles": {key: value for key, value in handles.items() if key != "bootstrap"},
                "identity": metadata.identity_metadata(),
            }).encode("utf-8"))
        finally:
            kernel.close(pipe_write)
            owned.remove(pipe_write)
        kernel.wait_ready_or_exit(listener_ready, child._process)
        result = FrontendProcess(kernel, child, frontend_job, planned_exit, listener_ready)
        owned.clear()
        return result
    except BaseException:
        # No serving fallback. When assignment has happened, a bound frontend
        # failure also closes the sole execution-job handle in the kernel.
        if child is not None:
            child.close()
        raise
    finally:
        for handle in inherited:
            kernel.close(handle)
        for handle in reversed(owned):
            kernel.close(handle)
