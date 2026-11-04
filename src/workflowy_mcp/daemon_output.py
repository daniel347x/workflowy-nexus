"""HTTP managed-output facade over the launcher's inherited append handles.

The launcher captures before the interpreter runs. Explicit HTTP installation
only ADOPTS its file descriptors: no pipe, drainer, console mirror, saved caller
handle, path-based write open or dup2. One unbounded ingress feeds one off-loop
managed writer. Native/CRT/faulthandler and retained initial streams write
directly to the same file and never depend on this thread or the Python GIL.

Normal drain fences only already-submitted managed buffers, including handled
failed appends. At interpreter teardown the file worker retires; routed late
writes use the unchanged inherited descriptor. Raw fd/StdHandle destinations
remain valid until actual OS exit. File metadata failure is diagnostic only;
no second canonical file, console fallback, launch refusal or timer is added.
"""
from __future__ import annotations

import atexit
from collections.abc import Mapping
import ctypes
from datetime import datetime
import os
from pathlib import Path
import queue
import stat
import sys
import threading
import traceback


_owner = None
_install_lock = threading.Lock()


def format_message(message, args=()):
    """Apply logging-style percent arguments once; bad formats are diagnostic."""
    try:
        text = str(message)
    except Exception:
        try:
            text = repr(message)
        except Exception:
            text = "<unprintable log message>"
    if not args:
        return text
    values = args[0] if len(args) == 1 and isinstance(args[0], Mapping) else args
    try:
        return text % values
    except Exception as error:
        try:
            detail = repr(values)
        except Exception:
            detail = "<unprintable arguments>"
        return f"{text} [log format error: {type(error).__name__}; args={detail}]"


def current_output_owner():
    return _owner


def _render_event(message, component):
    return f"[{datetime.now():%Y-%m-%d %H:%M:%S}] 🗡️ [{component}] {message}\n"


def _submit_policy_record(record):
    """P0 sink callback: already decided/formatted, never call the policy back."""
    _owner.submit(_render_event(record.message, record.component).encode("utf-8", "backslashreplace"),
                  2, component=record.component, severity=record.severity,
                  source_id=record.source_id, template_id=record.template_id)


def emit_event(message, component="SERVER", *, severity="INFO", legacy_file=False):
    """Submit once to the adopted HTTP owner or unchanged standalone route."""
    line = _render_event(message, component)
    owner = current_output_owner()
    if owner is not None:
        owner.submit(line.encode("utf-8", "backslashreplace"), 2,
                     component=component, severity=severity)
        return
    print(line, end="", file=sys.stderr, flush=True)
    if legacy_file:
        try:
            from .broker_protocol import ensure_log_dir, server_log_file
            if ensure_log_dir() is not None:
                with open(server_log_file(), "ab") as sink:
                    sink.write(line.encode("utf-8", "backslashreplace"))
        except Exception:
            pass


def _write_all(fd, data, write=os.write):
    """Complete partial writes without decoding or newline conversion."""
    view = memoryview(data)
    while view:
        try:
            count = write(fd, view)
        except InterruptedError:
            continue
        if count <= 0:
            raise OSError("canonical output write made no progress")
        view = view[count:]


class _Fence:
    def __init__(self, stop=False):
        self.done = threading.Event()
        self.stop = stop


class _RoutedBytes:
    def __init__(self, owner, channel):
        self.owner, self.channel = owner, channel
        self.closed = False

    def write(self, data):
        data = bytes(data)
        self.owner.submit(data, self.channel)
        return len(data)

    def flush(self):
        return None

    def fileno(self):
        return self.channel

    def isatty(self):
        return False

    def writable(self):
        return True

    def close(self):
        self.flush()


class _RoutedText:
    """Unbuffered canonical UTF-8 adapter, including library reconfiguration."""
    encoding = "utf-8"
    errors = "backslashreplace"
    closed = False

    def __init__(self, owner, channel):
        self.owner, self.channel = owner, channel
        self.buffer = _RoutedBytes(owner, channel)
        self.name = "<daemon stdout>" if channel == 1 else "<daemon stderr>"

    def write(self, text):
        if not isinstance(text, str):
            raise TypeError("write() argument must be str")
        self.owner.submit(text.encode("utf-8", "backslashreplace"), self.channel)
        return len(text)

    def writelines(self, lines):
        for line in lines:
            self.write(line)

    def flush(self):
        return None

    def reconfigure(self, *, encoding=None, errors=None, newline=None,
                    line_buffering=None, write_through=None):
        """Keep UTF-8/backslash routing; no producer buffer or console codec."""
        return None

    def fileno(self):
        return self.channel

    def isatty(self):
        return False

    def writable(self):
        return True

    def readable(self):
        return False

    def seekable(self):
        return False

    def close(self):
        self.flush()


# @beacon[
#   id=daemon-output@canonical-owner,
#   role=OutputOwner: sole managed append and queue lifetime,
#   slice_labels=ra-logging,nexus-loading-flow,
#   kind=ast,
#   comment=Duplicates an inherited append descriptor for one unbounded ingress and off-loop writer; raw native producers bypass the facade on their unchanged file handles and normal teardown retires only this managed worker before direct late writes.,
# ]
class OutputOwner:
    """One managed writer over an existing append file, never a capture pump."""
    def __init__(self, append_fd, *, path=None, _start=True):
        self.path = path
        self.ingress = queue.SimpleQueue()
        self._state_lock = threading.Lock()
        self._drain_lock = threading.RLock()
        self._finalized = False
        self._late_fd = append_fd
        self._file_fd = None
        self._owns_fd = False
        self._write = _write_all
        self.capture_errors = []
        self.file_error = None
        self.written_bytes = 0
        self.write_failures = 0
        self.file_thread = None
        self.stderr_stream = _RoutedText(self, 2)
        self.stdout_stream = _RoutedText(self, 1)
        if append_fd is not None:
            try:
                self._file_fd = os.dup(append_fd)
                self._owns_fd = True
                os.set_inheritable(self._file_fd, False)
            except OSError as error:
                # Existing append handle remains usable if duplication fails.
                if self._file_fd is None:
                    self._file_fd = append_fd
                self.capture_errors.append(f"managed handle: {error}")
        else:
            self.file_error = "no inherited regular-file output destination"
        if _start:
            self._start_workers()

    def _start_workers(self):
        if self.file_thread is None:
            self.file_thread = threading.Thread(target=self._file_worker, name="nexus-output-file", daemon=True)
            self.file_thread.start()

    def submit(self, data, channel=2, *, component=None, severity=None, source_id=None, template_id=None):
        if not data:
            return
        with self._state_lock:
            if not self._finalized:
                self.ingress.put_nowait((bytes(data), channel, component, severity, source_id, template_id))
                return
            fd = self._late_fd
        if fd is not None:
            try:
                self._write(fd, data)
            except OSError as error:
                self.file_error = f"late append: {error}"
                self.write_failures += 1

    def diagnostic(self, source, detail):
        self.submit(f"daemon output {source} failure:\n{detail}\n".encode("utf-8", "backslashreplace"))

    # @beacon[
    #   id=daemon-output@file-worker,
    #   role=_file_worker: sole off-loop managed appender,
    #   slice_labels=ra-logging,nexus-loading-flow,
    #   kind=ast,
    #   comment=Writes queued whole buffers through the adopted append handle and reports its own faults directly there rather than into its own queue; failed appends are handled once and never prevent later fences from completing.,
    # ]
    def _file_worker(self):
        """Supervise one writer; emergency diagnostics never use its own queue."""
        try:
            while True:
                try:
                    self._file_loop()
                    return
                except BaseException:
                    data = ("daemon output file worker failure:\n" + traceback.format_exc()).encode("utf-8", "backslashreplace")
                    try:
                        if self._file_fd is not None:
                            self._write(self._file_fd, data)
                            self.written_bytes += len(data)
                    except BaseException as error:
                        self.file_error = f"{type(error).__name__}: {error}"
                        self.write_failures += 1
        finally:
            if self._owns_fd and self._file_fd is not None:
                try:
                    os.close(self._file_fd)
                except OSError as error:
                    self.file_error = f"managed handle close: {error}"
            self._file_fd = None

    def _file_loop(self):
        """Only managed buffers/fences; never read or wait for native output."""
        while True:
            item = self.ingress.get()
            if isinstance(item, _Fence):
                item.done.set()
                if item.stop:
                    return
                continue
            data, _channel, _component, _severity, _source, _template = item
            try:
                if self._file_fd is None:
                    raise OSError("append destination unavailable")
                self._write(self._file_fd, data)
                self.written_bytes += len(data)
            except BaseException as error:
                self.file_error = f"{type(error).__name__}: {error}"
                self.write_failures += 1

    def drain(self):
        """Fence the FIFO's already-submitted managed writes; no native fence."""
        with self._drain_lock:
            with self._state_lock:
                if self._finalized:
                    return
                fence = _Fence()
                self.ingress.put_nowait(fence)
            fence.done.wait()

    # @beacon[
    #   id=daemon-output@finalize,
    #   role=finalize: managed retirement without descriptor handoff,
    #   slice_labels=ra-logging,nexus-loading-flow,
    #   kind=ast,
    #   comment=At interpreter teardown retires the sole managed worker after its FIFO fence and leaves fd 1/2 and native standard handles untouched; late adapters append directly to their already-valid inherited destination without pipe EOF mirror or timer dependencies.,
    # ]
    def finalize(self):
        """Teardown-only exclusive retirement; never replace raw descriptors."""
        with self._drain_lock:
            self._finalize_owned()

    def _finalize_owned(self):
        with self._state_lock:
            if self._finalized:
                return
            stop = _Fence(stop=True)
            self.ingress.put_nowait(stop)
            # No event loop remains at interpreter teardown. Serialize late
            # adapters behind prior managed submissions, never behind raw I/O.
            stop.done.wait()
            self.file_thread.join()
            self._finalized = True


def _inherited_path(fd):
    if os.name != "nt":
        return os.readlink(f"/proc/self/fd/{fd}")
    import msvcrt
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    get_path = kernel.GetFinalPathNameByHandleW
    get_path.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32]
    get_path.restype = ctypes.c_uint32
    handle = msvcrt.get_osfhandle(fd)
    size = get_path(handle, None, 0, 0)
    if not size:
        raise ctypes.WinError(ctypes.get_last_error())
    buffer = ctypes.create_unicode_buffer(size + 1)
    if not get_path(handle, buffer, len(buffer), 0):
        raise ctypes.WinError(ctypes.get_last_error())
    path = buffer.value
    if path.startswith('\\\\?\\UNC\\'):
        return '\\\\' + path[8:]
    return path[4:] if path.startswith('\\\\?\\') else path


def _clear_native_inheritance():
    if os.name != "nt":
        return
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetStdHandle.argtypes = [ctypes.c_uint32]
    kernel.GetStdHandle.restype = ctypes.c_void_p
    kernel.SetHandleInformation.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32]
    kernel.SetHandleInformation.restype = ctypes.c_int32
    for which in (-10, -11, -12):
        handle = kernel.GetStdHandle(which & 0xFFFFFFFF)
        if handle not in (None, ctypes.c_void_p(-1).value):
            if not kernel.SetHandleInformation(handle, 1, 0):
                raise ctypes.WinError(ctypes.get_last_error())


# @beacon[
#   id=daemon-output@install,
#   role=install_daemon_output: explicit HTTP inherited-file adoption,
#   slice_labels=ra-logging,nexus-loading-flow,
#   kind=ast,
#   comment=Flushes initial file buffers and adopts the inherited append destination once before server import; binds Python dunder streams and the P0 sink before starting the sole writer clears inheritance and checks file identity/path without opening another canonical file or replacing native descriptors.,
# ]
def install_daemon_output():
    """Adopt once; the launcher, not this Python call, already captured output."""
    global _owner
    with _install_lock:
        if _owner is not None:
            return _owner
        errors, path, append_fd = [], None, None
        for stream in (sys.stdout, sys.stderr, sys.__stdout__, sys.__stderr__):
            try:
                stream.flush()
            except Exception as error:
                errors.append(f"initial flush: {error}")
        try:
            info = os.fstat(2)
            if stat.S_ISREG(info.st_mode):
                append_fd = 2
                try:
                    path = _inherited_path(2)
                    from .broker_protocol import server_log_file
                    expected = os.path.abspath(server_log_file())
                    if os.path.normcase(os.path.abspath(path)) != os.path.normcase(expected):
                        errors.append("inherited path differs from server_log_file")
                    other = os.fstat(1)
                    if (other.st_dev, other.st_ino) != (info.st_dev, info.st_ino):
                        errors.append("stdout/stderr file identity differs")
                    try:
                        expected_info = os.stat(expected)
                        if (expected_info.st_dev, expected_info.st_ino) != (info.st_dev, info.st_ino):
                            errors.append("inherited file identity differs from server_log_file")
                    except OSError as error:
                        errors.append(f"canonical file identity unavailable: {error}")
                except Exception as error:
                    errors.append(f"file metadata unavailable: {error}")
            else:
                errors.append("no inherited regular-file output destination")
        except OSError as error:
            errors.append(f"inherited output unavailable: {error}")
        if append_fd is None:
            try:
                append_fd = os.open(os.devnull, os.O_WRONLY | getattr(os, "O_BINARY", 0))
            except OSError as error:
                errors.append(f"NUL output unavailable: {error}")
        owner = _owner = OutputOwner(append_fd, path=path, _start=False)
        owner.capture_errors.extend(errors)
        for fd in (1, 2):
            try:
                os.set_inheritable(fd, False)
            except OSError as error:
                owner.capture_errors.append(f"fd {fd} inheritance: {error}")
        try:
            _clear_native_inheritance()
        except Exception as error:
            owner.capture_errors.append(f"native inheritance: {error}")
        sys.stderr = sys.__stderr__ = owner.stderr_stream
        sys.stdout = sys.__stdout__ = owner.stdout_stream
        from .diagnostic_policy import bind_event_sink
        bind_event_sink(_submit_policy_record)
        # Thread caches stderr at construction: construct only after routing.
        owner._start_workers()
        for error in owner.capture_errors:
            owner.diagnostic("adoption", error)
        atexit.register(owner.finalize)
        return owner
