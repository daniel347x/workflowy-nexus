"""HTTP-only canonical output owner; the console is a disposable display.

Installation is explicit in __main__, never a side effect of importing this
module. Python text is UTF-8 (unencodable surrogates use backslash escapes);
native bytes are preserved verbatim. The canonical ingress is unbounded. Only
the isolated daemon mirror thread touches saved original output handles.

At interpreter exit the SAME owner drains and retires its file worker, then
hands its already-open append descriptor to fd 1/2 and the routed streams.
Late finalization therefore needs neither a Python reader nor a live GIL-owning
writer thread. This exclusive teardown handoff never restores a console.
"""
from __future__ import annotations

import atexit
import ctypes
from datetime import datetime
import os
from pathlib import Path
import queue
import re
import sys
import threading
import traceback
from collections.abc import Mapping


_owner = None
_install_lock = threading.Lock()
_client_line = re.compile(rb"^\[[^\]\r\n]+\] \S+ \[(?:CLIENT|CLIENT_DEBUG)\](?: |$)")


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


def emit_event(message, component="SERVER", *, severity="INFO", legacy_file=False):
    """Submit one formatted event, retaining standalone/stdio legacy behavior."""
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] 🗡️ [{component}] {message}\n"
    owner = current_output_owner()
    if owner is not None:
        owner.submit(line.encode("utf-8", "backslashreplace"), 2,
                     mirror=component not in {"CLIENT", "CLIENT_DEBUG"},
                     component=component, severity=severity)
        return
    # Neither importing this module nor using a standalone client installs
    # HTTP capture. MCP stdio stdout remains exclusively the protocol stream.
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
    """Complete partial canonical writes; no decoding or newline conversion."""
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
        # Process-standard streams stay available to late interpreter output.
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
        # No producer buffer, console/file I/O, queue acknowledgement or wait.
        return None

    def reconfigure(self, *, encoding=None, errors=None, newline=None,
                    line_buffering=None, write_through=None):
        """Keep canonical UTF-8 routing when libraries configure console text.

        There is no text buffer or console codec here to reconfigure. Native
        bytes stay verbatim; Python text retains the sink's UTF-8/backslash
        policy rather than changing a process-wide file's encoding midstream.
        """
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


class _ConsoleMirror:
    def __init__(self, owner, destinations, capacity, write=None):
        self.owner = owner
        self.destinations = destinations
        self.queue = queue.Queue(maxsize=capacity)
        self.stopped = threading.Event()
        self.write = write or self._native_write
        self.dropped = 0
        self.thread = None

    def start(self):
        if self.thread is not None:
            return
        self.thread = threading.Thread(target=self._run, name="nexus-output-mirror", daemon=True)
        self.thread.start()

    def offer(self, channel, data):
        if self.stopped.is_set():
            self.dropped += 1
            return
        try:
            self.queue.put_nowait((channel, data))
        except queue.Full:
            self.dropped += 1

    def stop(self):
        self.stopped.set()
        try:
            self.queue.put_nowait(None)
        except queue.Full:
            pass
        # NEVER join, flush, cancel a blocked write, or await an acknowledgement.

    def _native_write(self, channel, data):
        target = self.destinations.get(channel)
        if target is None:
            return
        if os.name != "nt":
            os.write(target, data)  # One best-effort write; a partial is display loss.
            return
        from ctypes import wintypes as w
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetConsoleMode.argtypes = [w.HANDLE, ctypes.POINTER(w.DWORD)]
        kernel.WriteConsoleW.argtypes = [w.HANDLE, ctypes.c_void_p, w.DWORD,
                                        ctypes.POINTER(w.DWORD), ctypes.c_void_p]
        kernel.WriteFile.argtypes = [w.HANDLE, ctypes.c_void_p, w.DWORD,
                                     ctypes.POINTER(w.DWORD), ctypes.c_void_p]
        mode, written = w.DWORD(), w.DWORD()
        if kernel.GetConsoleMode(target, ctypes.byref(mode)):
            encoded = data.decode("utf-8", "backslashreplace").encode("utf-16-le")
            buffer = ctypes.create_string_buffer(encoded)
            kernel.WriteConsoleW(target, buffer, len(encoded) // 2, ctypes.byref(written), None)
        else:
            kernel.WriteFile(target, data, len(data), ctypes.byref(written), None)

    # @beacon[
    #   id=daemon-output@mirror-worker,
    #   role=_run: sole best-effort original-console writer,
    #   slice_labels=ra-logging,nexus-loading-flow,
    #   kind=ast,
    #   comment=Consumes only a bounded nonblocking display queue and owns saved original handles; a permanently blocked native write is isolated in this daemon thread and is never joined or flushed at exit.,
    # ]
    def _run(self):
        """Own original handles, never canonical ingress/file locks or work."""
        try:
            while not self.stopped.is_set():
                item = self.queue.get()
                if item is None:
                    break
                self.write(*item)
        except BaseException:
            self.owner.diagnostic("mirror", traceback.format_exc())
        finally:
            # A blocked worker never reaches here; OS exit releases its handles.
            for handle in self.destinations.values():
                if handle is not None:
                    try:
                        if os.name == "nt":
                            from ctypes import wintypes
                            close = ctypes.WinDLL("kernel32").CloseHandle
                            close.argtypes = [wintypes.HANDLE]
                            close(handle)
                        else:
                            os.close(handle)
                    except Exception:
                        pass


class _PipeReader:
    def __init__(self, owner, channel, fd):
        self.owner, self.channel, self.fd = owner, channel, fd
        self.requests = queue.SimpleQueue()
        self.wake = threading.Event()
        self.stopped = threading.Event()
        self.finished = threading.Event()
        self.request_lock = threading.Lock()
        self.thread = threading.Thread(target=self._run, name=f"nexus-output-reader-{channel}", daemon=True)
        self.thread.start()

    def fence(self):
        request = _Fence()
        with self.request_lock:
            if self.finished.is_set():
                request.done.set()
            else:
                self.requests.put_nowait(request)
        self.wake.set()
        return request

    # @beacon[
    #   id=daemon-output@native-reader,
    #   role=_run: native stdout or stderr capture reader,
    #   slice_labels=ra-logging,nexus-loading-flow,
    #   kind=ast,
    #   comment=Drains nonblocking pipe reads into unbounded canonical ingress without a mirror dependency and acknowledges fences only after a subsequent empty read; no in-band marker can consume native producer bytes.,
    # ]
    def _run(self):
        pending = []
        try:
            while True:
                # Only requests already observed BEFORE this read can be
                # acknowledged by its empty result. A request arriving just
                # after EAGAIN must force another read, not miss pending bytes.
                while True:
                    try:
                        pending.append(self.requests.get_nowait())
                    except queue.Empty:
                        break
                try:
                    data = os.read(self.fd, 65536)
                except BlockingIOError:
                    # The SAME reader acknowledges only after every completed
                    # read has entered canonical ingress. No in-band sentinel
                    # can collide with or remove a producer's native bytes.
                    for request in pending:
                        request.done.set()
                    pending.clear()
                    if self.stopped.is_set():
                        return
                    self.wake.wait(0.01)
                    self.wake.clear()
                    continue
                if not data:
                    return
                self.owner.submit(data, self.channel)
        except BaseException:
            self.owner.diagnostic(f"reader-{self.channel}", traceback.format_exc())
        finally:
            with self.request_lock:
                self.finished.set()
                for request in pending:
                    request.done.set()
                while True:
                    try:
                        self.requests.get_nowait().done.set()
                    except queue.Empty:
                        break
            try:
                os.close(self.fd)
            except OSError:
                pass


# @beacon[
#   id=daemon-output@canonical-owner,
#   role=OutputOwner: sole canonical daemon output lifetime,
#   slice_labels=ra-logging,nexus-loading-flow,
#   kind=ast,
#   comment=Owns one unbounded canonical ingress and per-PID append descriptor independently of the lossy mirror; HTTP workers are born with routed stderr and teardown exclusively hands the same append descriptor to late finalization without restoring console producers or depending on worker lifetime.,
# ]
class OutputOwner:
    """One canonical file lifetime; no mirror lock or queue can impede it."""
    def __init__(self, path=None, *, destinations=None, mirror_capacity=256, mirror_write=None, _start=True):
        self.path = path
        self.ingress = queue.SimpleQueue()
        self._state_lock = threading.Lock()
        self._drain_lock = threading.RLock()
        self._finalized = False
        self._late_fd = None
        self._file_fd = None
        self._crt_flush = None
        self._write = _write_all
        self.readers = []
        self.capture_errors = []
        self.file_error = None
        self.written_bytes = 0
        self.stderr_stream = _RoutedText(self, 2)
        self.stdout_stream = _RoutedText(self, 1)
        self._mirror = _ConsoleMirror(self, destinations or {}, mirror_capacity, mirror_write)
        self.file_thread = None
        if _start:
            self._start_workers()

    def _start_workers(self):
        if self.file_thread is not None:
            return
        self._mirror.start()
        self.file_thread = threading.Thread(target=self._file_worker, name="nexus-output-file", daemon=True)
        self.file_thread.start()

    def submit(self, data, channel=2, *, mirror=None, component=None, severity=None):
        if not data:
            return
        with self._state_lock:
            if not self._finalized:
                self.ingress.put_nowait((data, channel, mirror, component, severity))
                return
            fd = self._late_fd
        # Only interpreter teardown reaches this exclusive handoff phase;
        # there is no Workflowy event loop or second file worker to wait for.
        if fd is not None:
            try:
                self._write(fd, data)
            except OSError:
                pass

    def diagnostic(self, source, detail):
        self.submit(f"daemon output {source} failure:\n{detail}\n".encode("utf-8", "backslashreplace"))

    def _open_file(self):
        if self.path is None:
            from .broker_protocol import server_log_file
            self.path = server_log_file()
        path = Path(self.path)
        # HTTP canonical capture deliberately does NOT call ensure_log_dir:
        # its legacy WORKFLOWY_FILE_LOGGING=0 check is not an HTTP escape hatch.
        path.parent.mkdir(parents=True, exist_ok=True)
        return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o600)

    # @beacon[
    #   id=daemon-output@file-worker,
    #   role=_file_worker: sole normal-running canonical writer,
    #   slice_labels=ra-logging,nexus-loading-flow,
    #   kind=ast,
    #   comment=Supervises the sole byte-serializing append loop on one thread; an unexpected worker exception is recorded through its already-owned descriptor then the same thread resumes while storage failure stays best-effort and mirror offers never block canonical progress.,
    # ]
    def _file_worker(self):
        """Keep worker diagnostics on its own descriptor, not its own queue."""
        while True:
            try:
                self._file_loop()
                return
            except BaseException:
                data = ("daemon output file worker failure:\n" + traceback.format_exc()).encode("utf-8", "backslashreplace")
                if self._file_fd is not None:
                    try:
                        self._write(self._file_fd, data)
                        self.written_bytes += len(data)
                    except OSError:
                        pass
                self._mirror.offer(2, data)

    def _file_loop(self):
        """Write canonical bytes first; mirror progress is never acknowledged."""
        pending = bytearray()
        try:
            if self._file_fd is None:
                self._file_fd = self._open_file()
        except Exception as error:
            self.file_error = f"{type(error).__name__}: {error}"
        while True:
            item = self.ingress.get()
            if isinstance(item, _Fence):
                if pending and not _client_line.match(pending):
                    self._mirror.offer(2, bytes(pending))
                pending.clear()
                item.done.set()
                if item.stop:
                    return
                continue
            data, channel, eligible, component, severity = item
            try:
                if self._file_fd is None:
                    self._file_fd = self._open_file()
                self._write(self._file_fd, data)
                self.written_bytes += len(data)
            except BaseException as error:
                self.file_error = f"{type(error).__name__}: {error}"
                # Storage itself is best-effort. Never refuse startup, wait on
                # console, or bound/drop ingress because display is stopped.
            if channel == 2 and eligible is not False:
                pending.extend(data)
                while b"\n" in pending:
                    end = pending.index(10) + 1
                    line = bytes(pending[:end])
                    del pending[:end]
                    if eligible is True or not _client_line.match(line):
                        self._mirror.offer(2, line)

    def drain(self):
        """Drain native-reader ingress then the file worker, never the mirror."""
        with self._drain_lock:
            if self._finalized:
                return
            if self._crt_flush is not None:
                self._crt_flush(None)
            for reader in self.readers:
                reader.fence().done.wait()
            fence = _Fence()
            self.ingress.put_nowait(fence)
            if self.file_thread.is_alive():
                fence.done.wait()

    # @beacon[
    #   id=daemon-output@finalize,
    #   role=finalize: exclusive canonical finalization handoff,
    #   slice_labels=ra-logging,nexus-loading-flow,
    #   kind=ast,
    #   comment=Drains and retires the normal file worker then hands its same append descriptor to native standard slots and routed streams for late interpreter output; never restores joins or flushes the console mirror and adds no shutdown timer.,
    # ]
    def finalize(self):
        """Retire normal workers and retain canonical coverage after the GIL."""
        with self._drain_lock:
            self._finalize_owned()

    def _finalize_owned(self):
        self.drain()
        with self._state_lock:
            if self._finalized:
                return
            stop = _Fence(stop=True)
            self.ingress.put_nowait(stop)
            if self.file_thread.is_alive():
                stop.done.wait()
            self._late_fd = self._file_fd
            if self.readers:
                target = self._late_fd
                temporary = None
                if target is None:
                    # Storage failed: no synchronous-console fallback, even
                    # during finalization. Python event records remain best-effort.
                    temporary = target = os.open(os.devnull, os.O_WRONLY)
                for channel in (1, 2):
                    os.dup2(target, channel)
                    try:
                        _set_native_standard_handle(channel)
                    except Exception as error:
                        self.capture_errors.append(f"late fd {channel}: {type(error).__name__}: {error}")
                if temporary is not None and temporary not in (1, 2):
                    os.close(temporary)
            self._finalized = True
        for reader in self.readers:
            reader.stopped.set()
            reader.wake.set()
        self._mirror.stop()
        # No reader/mirror join or buffered-original-stream flush. The file
        # worker has acknowledged its retirement and no longer writes this fd.


def _set_native_standard_handle(channel):
    if os.name == "nt":
        import msvcrt
        from ctypes import wintypes as w
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.SetStdHandle.argtypes = [w.DWORD, w.HANDLE]
        kernel.SetStdHandle.restype = w.BOOL
        msvcrt.setmode(channel, os.O_BINARY)
        if not kernel.SetStdHandle((-10 - channel) & 0xffffffff, msvcrt.get_osfhandle(channel)):
            raise ctypes.WinError(ctypes.get_last_error())


def _save_mirror_destinations():
    result = {}
    if os.name != "nt":
        for fd in (1, 2):
            try:
                result[fd] = os.dup(fd)
            except OSError:
                result[fd] = None
        return result
    from ctypes import wintypes as w
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = w.HANDLE
    kernel.GetStdHandle.argtypes = [w.DWORD]
    kernel.GetStdHandle.restype = w.HANDLE
    kernel.DuplicateHandle.argtypes = [w.HANDLE, w.HANDLE, w.HANDLE, ctypes.POINTER(w.HANDLE), w.DWORD, w.BOOL, w.DWORD]
    kernel.DuplicateHandle.restype = w.BOOL
    process = kernel.GetCurrentProcess()
    for fd in (1, 2):
        copy = w.HANDLE()
        original = kernel.GetStdHandle((-10 - fd) & 0xffffffff)
        if original in (None, 0, ctypes.c_void_p(-1).value):
            result[fd] = None
        elif kernel.DuplicateHandle(process, original, process, ctypes.byref(copy), 0, False, 2):
            result[fd] = copy.value
        else:
            result[fd] = None
    return result


# @beacon[
#   id=daemon-output@install,
#   role=install_daemon_output: explicit HTTP-only pre-server capture,
#   slice_labels=ra-logging,nexus-loading-flow,
#   kind=ast,
#   comment=Installs once at the explicit HTTP entrypoint before server import; rebinds Python and dunder streams before constructing workers captures CRT descriptors and Windows standard slots and gives only the mirror original-destination duplicates so worker exception fallbacks never retain old console streams.,
# ]
def install_daemon_output():
    """Install once, binding streams before workers; ordinary imports do not."""
    global _owner
    with _install_lock:
        if _owner is not None:
            return _owner
        destinations = _save_mirror_destinations()
        # Reserve missing CRT descriptors BEFORE a file worker can reuse 1/2.
        for fd in (1, 2):
            try:
                os.fstat(fd)
            except OSError:
                null = os.open(os.devnull, os.O_WRONLY)
                os.dup2(null, fd)
                if null != fd:
                    os.close(null)
        owner = _owner = OutputOwner(destinations=destinations, _start=False)
        sys.stderr = sys.__stderr__ = owner.stderr_stream
        sys.stdout = sys.__stdout__ = owner.stdout_stream
        # threading.Thread caches sys.stderr in its constructor. Construct our
        # workers only AFTER rebinding, so even their exception fallback cannot
        # retain an original console stream in the file owner or capture reader.
        owner._start_workers()
        for channel in (1, 2):
            read = write = None
            try:
                read, write = os.pipe()
                os.set_blocking(read, False)
                os.dup2(write, channel)
                _set_native_standard_handle(channel)
                os.close(write)
                write = None
                owner.readers.append(_PipeReader(owner, channel, read))
                read = None
            except Exception as error:
                owner.capture_errors.append(f"fd {channel}: {type(error).__name__}: {error}")
                null = os.open(os.devnull, os.O_WRONLY)
                os.dup2(null, channel)
                try:
                    _set_native_standard_handle(channel)
                except Exception as fallback_error:
                    owner.capture_errors.append(f"fd {channel} native slot: {type(fallback_error).__name__}: {fallback_error}")
                if null != channel:
                    os.close(null)
            finally:
                for fd in (read, write):
                    if fd is not None:
                        os.close(fd)
        try:
            crt = ctypes.CDLL("ucrtbase" if os.name == "nt" else None)
            owner._crt_flush = crt.fflush
            owner._crt_flush.argtypes = [ctypes.c_void_p]
            owner._crt_flush.restype = ctypes.c_int
        except Exception as error:
            owner.capture_errors.append(f"CRT flush: {type(error).__name__}: {error}")
        for error in owner.capture_errors:
            owner.diagnostic("installation", error)
        atexit.register(owner.finalize)
        return owner
