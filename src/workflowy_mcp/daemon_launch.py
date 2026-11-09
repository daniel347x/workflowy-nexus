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
import subprocess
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


class _WindowsAPI:
    """Thin native operations; policy/ordering lives only in launch_daemon."""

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

    def duplicate(self, handle, *, target=None, inherit=False):
        result = HANDLE()
        current = self.dll.GetCurrentProcess()
        if not self.dll.DuplicateHandle(current, handle, current if target is None else target,
                                        ctypes.byref(result), 0, inherit, 2):
            raise self._error()
        return result.value

    def close(self, handle):
        if handle:
            self.dll.CloseHandle(handle)

    def create_process(self, base, argv, cwd, env, handles):
        size = ctypes.c_size_t()
        self.dll.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
        if not size.value:
            raise self._error()
        attributes = ctypes.create_string_buffer(size.value)
        if not self.dll.InitializeProcThreadAttributeList(attributes, 1, 0, ctypes.byref(size)):
            raise self._error()
        try:
            handle_list = (HANDLE * 3)(*handles)
            if not self.dll.UpdateProcThreadAttribute(attributes, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                                                      handle_list, ctypes.sizeof(handle_list), None, None):
                raise self._error()
            startup = _StartupInfoEx()
            startup.startup.cb = ctypes.sizeof(startup)
            startup.startup.flags = STARTF_USESTDHANDLES
            startup.startup.stdin, startup.startup.stdout, startup.startup.stderr = handles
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
        stdin = kernel.open_file("NUL", GENERIC_READ, 3, inherit=True)
        owned.append(stdin)
        try:
            directory = resolve_log_directory(cwd, log_directory)
            os.makedirs(directory, exist_ok=True)
            pending = os.path.join(directory, f"workflowy-mcp-server-pending-{uuid4().hex}.log.tmp")
            stdout = kernel.open_file(pending, FILE_APPEND_DATA | SYNCHRONIZE | FILE_READ_ATTRIBUTES,
                                      7, inherit=True, creation=CREATE_NEW)
            owned.append(stdout)
            actual_path, file_obtained = pending, True
        except (OSError, ValueError) as error:
            errors.append(f"log open: {error}")
            stdout = kernel.open_file("NUL", GENERIC_WRITE, 3, inherit=True)
            owned.append(stdout)
        stderr = kernel.duplicate(stdout, inherit=True)
        owned.append(stderr)
        if file_obtained:
            try:
                rename_handle = kernel.open_file(actual_path, DELETE | SYNCHRONIZE | FILE_READ_ATTRIBUTES, 7)
                owned.append(rename_handle)
            except OSError as error:
                errors.append(f"log rename handle: {error}")
        pid, process, thread = kernel.create_process(base_executable, argv, cwd, child_env,
                                                     (stdin, stdout, stderr))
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
