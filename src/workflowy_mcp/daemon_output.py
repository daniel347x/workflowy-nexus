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
from datetime import datetime, timezone
import hashlib
import logging
import os
from pathlib import Path
import queue
import stat
import sys
import threading
import time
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


def _caller_source():
    """Skip only our known adapters, not arbitrary functions called 'debug'."""
    frame = sys._getframe(1)
    try:
        while frame is not None:
            module = frame.f_globals.get("__name__", "unattributed")
            name = frame.f_code.co_qualname
            adapter = (module == __name__ or (
                module in {"workflowy_mcp.server", "workflowy_mcp.client.api_client_core"}
                and (name in {"log_event", "_log", "WorkFlowyClientCore._log_debug"}
                     or name.startswith("_ClientLogger."))))
            if not adapter:
                return f"{module}.{name}"
            frame = frame.f_back
        return "unattributed"
    finally:
        del frame


class _PrefixedMessage:
    """Keep the old logger label without consuming percent arguments early."""
    def __init__(self, message, prefix):
        self.message, self.prefix = message, prefix

    def __str__(self):
        return self.prefix + str(self.message)


def emit_logger_call(message, args, component, level, metadata, *, legacy_file=False):
    """Both compatibility loggers pass the original message/args exactly once."""
    prefixes = {"WARNING": "WARNING: ", "ERROR": "ERROR: ",
                "DEBUG": "DEBUG: ", "EXCEPTION": "EXCEPTION: "}
    values = dict(metadata)
    values.setdefault("severity", "ERROR" if level == "EXCEPTION" else level)
    values.setdefault("exc_info", level == "EXCEPTION")
    # A typed warning/error remains a diagnostic even when forwarded metadata
    # describes its severity as INFO or explicitly disables traceback details.
    if level in {"WARNING", "ERROR", "EXCEPTION"}:
        values["semantic_failure"] = True
    # Standard component routes stay P0's; retain the old stderr-only route for
    # specialized display components authored by the core client as well.
    values.setdefault("legacy_file", legacy_file)
    emit_event(message, component, args=args, _prefix=prefixes.get(level, ""), **values)


# @beacon[
#   id=daemon-output@emit-event,
#   role=emit_event: shared compatibility metadata and policy entry,
#   slice_labels=ra-logging,
#   kind=ast,
#   comment=Both logger copies and wrappers pass original arguments to one P0 decision; derives the qualified caller through known adapters keeps protected refresh/init sources and lets failure metadata override every success or DEBUG cut.,
# ]
def emit_event(message, component="SERVER", *, severity="INFO", legacy_file=False,
               source_id=None, template_id=None, disposition=None, args=(),
               exc_info=False, semantic_failure=False, _prefix="", **_logging_kwargs):
    """One format/decision/submission; unknown events KEEP, DEBUG is genuine."""
    from .diagnostic_policy import DiagnosticMessage, record_event

    caller = _caller_source()
    protected = caller in {
        "workflowy_mcp.client.api_client_core.WorkFlowyClientCore.__init__",
        "workflowy_mcp.client.api_client_core.WorkFlowyClientCore.refresh_nodes_export_cache",
    }
    if protected:
        disposition = "keep"
    elif disposition is None:
        is_debug = severity.upper() == "DEBUG" if isinstance(severity, str) else isinstance(severity, (int, float)) and severity == 10
        disposition = "debug" if is_debug else "keep"
    exception = bool(exc_info) or isinstance(message, BaseException)
    if isinstance(message, DiagnosticMessage):
        exception |= message.exception
        semantic_failure |= message.semantic_failure
        suffix = message.suffix
        message = message.message
    else:
        suffix = ""
    error_info = sys.exc_info() if exc_info is True else exc_info
    if isinstance(error_info, tuple) and len(error_info) == 3 and error_info[0] is not None:
        suffix += "\n" + logging.Formatter().formatException(error_info)
    if _prefix:
        message = _PrefixedMessage(message, _prefix)
    record_event(DiagnosticMessage(message, exception=exception,
                                  semantic_failure=semantic_failure, suffix=suffix,
                                  legacy_file=legacy_file),
                 source_id=source_id or caller, template_id=template_id,
                 severity=severity, disposition=disposition, component=component, args=args)


# Exact verified source bytes, not session IDs or a rendered-message blacklist.
# A moved/unknown dependency site is KEEP. Verification happens at handler setup,
# never per record and never imposes a runtime/dependency admission requirement.
_LIBRARY_ORIGINS = {
    "uvicorn.protocols.http.h11_impl": "a3154a6c2cfaaaebe19ac7aa255dfe9b6b7b490de1da95274c033aa093e8c322",
    "mcp.server.streamable_http_manager": "7820bb1566550ffe7b6955b7f5474c774aa9ddefc9fe4fdd15f352a7e8563170",
    "mcp.server.streamable_http": "7d7c146f26de348e86afee74aa74ea3f9273b1450ef91a2cedac0dfea9eb0eac",
    "httpx._client": "c43f941baefe58c91e96d00039e1868fe719d91453026d7db1647194563bff8d",
}


def _verified_library_origins():
    origins = {}
    for name, digest in _LIBRARY_ORIGINS.items():
        module = sys.modules.get(name)
        path = getattr(module, "__file__", None)
        if path is None:
            continue
        try:
            if hashlib.sha256(Path(path).read_bytes()).hexdigest() == digest:
                origins[name] = os.path.normcase(os.path.abspath(path))
        except OSError:
            pass  # Unverifiable provenance keeps diagnostics, never blocks start.
    return origins


def _log_record_source(record):
    frame = sys._getframe(1)
    try:
        while frame is not None:
            if (frame.f_code.co_filename == record.pathname
                    and frame.f_code.co_name == record.funcName):
                return f"{frame.f_globals.get('__name__', record.name)}.{frame.f_code.co_qualname}"
            frame = frame.f_back
        return f"{record.name}.{record.funcName}"
    finally:
        del frame


# @beacon[
#   id=daemon-output@policy-log-handler,
#   role=PolicyLogHandler: source-aware stdlib and transport diagnostics,
#   slice_labels=ra-logging,nexus-loading-flow,
#   kind=ast,
#   comment=Uses verified original LogRecord provenance and structured status before one P0 format; normal access httpx 2xx requests and two pinned MCP lifecycle sites are DEBUG decisions while non-2xx httpx unknowns warnings exceptions semantic failures and malformed formats remain visible.,
# ]
class PolicyLogHandler(logging.Handler):
    """One sink; verified access and httpx success metadata precede formatting."""
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.stream = current_output_owner().stderr_stream if current_output_owner() else sys.stderr
        # Import only the already-required HTTP implementations, at setup, so
        # original emission sites can be verified before their first records.
        import uvicorn.protocols.http.h11_impl  # noqa: F401
        import httpx._client  # noqa: F401
        self.origins = _verified_library_origins()

    def emit(self, record):
        from .diagnostic_policy import DiagnosticMessage, record_event, _record_http_traffic

        source = _log_record_source(record)
        template, disposition = None, "debug" if record.levelno == logging.DEBUG else "keep"
        path = os.path.normcase(os.path.abspath(record.pathname))
        if (path == self.origins.get("uvicorn.protocols.http.h11_impl")
                and record.name == "uvicorn.access" and record.funcName == "send" and record.lineno == 477
                and record.msg == '%s - "%s %s HTTP/%s" %d'):
            source, template = "http.access", "http.access.unknown"
            args = record.args
            if (isinstance(args, tuple) and len(args) == 5
                    and isinstance(args[1], str) and args[1]
                    and isinstance(args[4], int) and not isinstance(args[4], bool)
                    and 100 <= args[4] <= 599):
                status = int(args[4])
                _record_http_traffic(args[1], status)
                template = "http.access.success" if 200 <= status < 400 else "http.access.failure"
                disposition = "debug" if 200 <= status < 400 else "keep"
            else:
                _record_http_traffic(None, None)
        elif (path == self.origins.get("httpx._client")
              and record.name == "httpx" and record.funcName == "_send_single_request"
              and record.lineno in (1025, 1740) and record.levelno == logging.INFO
              and record.msg == 'HTTP Request: %s %s "%s %d %s"'
              and isinstance(record.args, tuple) and len(record.args) == 5
              and isinstance(record.args[3], int) and not isinstance(record.args[3], bool)
              and 200 <= record.args[3] < 300):
            source, template, disposition = "httpx.request", "httpx.request.success", "debug"
        elif (path == self.origins.get("mcp.server.streamable_http_manager")
              and record.name == "mcp.server.streamable_http_manager"
              and record.funcName == "_admit_session" and record.lineno == 325
              and record.levelno == logging.INFO):
            source, template, disposition = "mcp.session", "mcp.session.created", "debug"
        elif (path == self.origins.get("mcp.server.streamable_http")
              and record.name == "mcp.server.streamable_http" and record.funcName == "terminate"
              and record.lineno == 855 and record.levelno == logging.INFO):
            source, template, disposition = "mcp.session", "mcp.session.terminated", "debug"
        if record.name == "uvicorn.access" and source != "http.access":
            _record_http_traffic(None, None)
        suffix = ""
        if record.exc_info:
            suffix += "\n" + logging.Formatter().formatException(record.exc_info)
        if record.stack_info:
            suffix += "\n" + record.stack_info
        record_event(DiagnosticMessage(record.msg, exception=bool(record.exc_info),
                     semantic_failure=bool(getattr(record, "semantic_failure", False)), suffix=suffix),
                     source_id=getattr(record, "source_id", None) or source,
                     template_id=getattr(record, "template_id", None) or template,
                     severity=record.levelno, disposition=disposition,
                     component=record.name, args=record.args)


def uvicorn_log_config():
    """Preserve both uvicorn routes while making decisions before formatting."""
    return {"version": 1, "disable_existing_loggers": False,
            "handlers": {"policy": {"()": PolicyLogHandler}},
            "loggers": {"uvicorn": {"handlers": ["policy"], "level": "DEBUG", "propagate": False},
                        "uvicorn.error": {"handlers": [], "level": "DEBUG", "propagate": True},
                        "uvicorn.access": {"handlers": ["policy"], "level": "DEBUG", "propagate": False}}}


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
#   comment=Duplicates the inherited append descriptor for one unbounded ingress and off-loop writer; that same worker observes only incremental fixed file prefixes and publishes honest attribution while raw/native output bypasses it and teardown retires only managed work.,
# ]
class OutputOwner:
    """One managed writer and passive prefix observer, never a capture pump."""
    def __init__(self, append_fd, *, path=None, _start=True):
        self.path = path
        self.ingress = queue.SimpleQueue()
        self._state_lock = threading.Lock()
        self._drain_lock = threading.RLock()
        self._metrics_lock = threading.Lock()
        self._finalized = False
        self._late_fd = append_fd
        self._file_fd = None
        self._owns_fd = False
        self._write = _write_all
        self.capture_errors = []
        self.file_error = None
        self.written_bytes = 0
        self.write_failures = 0
        self._managed = {"rendered_records": 0, "stream_chunks": 0,
                         "rendered_bytes": 0, "rendered_lfs": 0,
                         "appended_bytes": 0, "appended_lfs": 0, "sources": {}}
        self._attributed_bytes = self._attributed_lfs = 0
        self._read_fd = None
        self._file_identity = None
        self._observation_lost = False
        self._observed_offset = self._observed_lfs = 0
        self._last_sample = 0.0
        self._observation = None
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
        """Only enqueue serving-loop bytes; physical observation is worker-only."""
        if not data:
            return
        with self._state_lock:
            self._record_buffer(data, source_id, template_id, rendered=True)
            if not self._finalized:
                self.ingress.put_nowait((bytes(data), channel, component, severity, source_id, template_id))
                return
            fd = self._late_fd
        if fd is not None:
            try:
                self._write(fd, data)
                self._record_buffer(data, source_id, template_id, appended=True)
            except OSError as error:
                self.file_error = f"late append: {error}"
                self.write_failures += 1
                self._record_buffer(data, source_id, template_id, failed=True)

    def _record_buffer(self, data, source=None, template=None, *, rendered=False, appended=False, failed=False):
        with self._metrics_lock:
            totals = self._managed
            row = None
            if source:
                row = totals["sources"].setdefault(source, {}).setdefault(template or "unattributed", {
                    "rendered_records": 0, "rendered_bytes": 0, "rendered_lfs": 0,
                    "appended_bytes": 0, "appended_lfs": 0, "write_failures": 0})
            if failed and row is not None:
                row["write_failures"] += 1
            if rendered:
                totals["rendered_records" if source else "stream_chunks"] += 1
                if row is not None:
                    row["rendered_records"] += 1
            for action, enabled in (("rendered", rendered), ("appended", appended)):
                if enabled:
                    for metric, value in (("bytes", len(data)), ("lfs", data.count(b"\n"))):
                        totals[f"{action}_{metric}"] += value
                        if row is not None:
                            row[f"{action}_{metric}"] += value
            if appended and source:
                self._attributed_bytes += len(data)
                self._attributed_lfs += data.count(b"\n")

    # @beacon[
    #   id=daemon-output@observe-file-prefix,
    #   role=_sample_output: worker-only incremental physical observation,
    #   slice_labels=ra-logging,
    #   kind=ast,
    #   comment=The existing worker reads only the next fixed prefix and pairs it with completed attribution; a lost identity or truncated prefix stays unknown rather than falsely recovering after regrowth with old LF counts; no raw producer gate or extra reader thread.,
    # ]
    def _sample_output(self, *, retired=False):
        """Observe fixed prefixes; an erased/unreconciled prefix cannot be guessed."""
        from .diagnostic_policy import _publish_output_state
        import copy

        now = time.monotonic()
        observation = {"status": "unavailable", "bytes": None, "lf_count": None,
                       "observed_through": None, "sampled_at": None,
                       "coverage_fraction": None, "attributed_bytes": None,
                       "attributed_lfs": None, "unattributed_bytes": None,
                       "unattributed_lfs": None, "file_identity": None,
                       "write_failures": self.write_failures, "error": None}
        try:
            if self._observation_lost:
                raise OSError("previous regular-file prefix no longer reconciles")
            if self._read_fd is None:
                if self.path is None or self._file_fd is None:
                    raise OSError("regular-file observation destination unavailable")
                self._read_fd = os.open(self.path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
                os.set_inheritable(self._read_fd, False)
            info = os.fstat(self._read_fd)
            writer = os.fstat(self._file_fd)
            identity = (info.st_dev, info.st_ino)
            if (not stat.S_ISREG(info.st_mode) or identity != (writer.st_dev, writer.st_ino)
                    or (self._file_identity is not None and identity != self._file_identity)
                    or info.st_size < self._observed_offset):
                self._observation_lost = True
                raise OSError("regular-file observation identity/offset no longer reconciles")
            self._file_identity = identity
            end = info.st_size
            # The same worker is the only managed appender: all its completed
            # source buffers precede 'end'. Native writers may append beyond it
            # and do not wait for this read. No source is inferred from bytes.
            with self._metrics_lock:
                attributed_bytes, attributed_lfs = self._attributed_bytes, self._attributed_lfs
            os.lseek(self._read_fd, self._observed_offset, os.SEEK_SET)
            while self._observed_offset < end:
                data = os.read(self._read_fd, min(65536, end - self._observed_offset))
                if not data:
                    self._observation_lost = True
                    raise OSError("regular-file observation ended before the fixed prefix")
                self._observed_offset += len(data)
                self._observed_lfs += data.count(b"\n")
            if attributed_bytes > end or attributed_lfs > self._observed_lfs:
                self._observation_lost = True
                raise OSError("completed attribution does not reconcile with observed prefix")
            observation.update(status="retired" if retired else "available", bytes=end,
                lf_count=self._observed_lfs, observed_through=end,
                sampled_at=datetime.now(timezone.utc).isoformat(),
                file_identity={"device": identity[0], "inode": identity[1]},
                attributed_bytes=attributed_bytes, attributed_lfs=attributed_lfs,
                unattributed_bytes=end-attributed_bytes,
                unattributed_lfs=self._observed_lfs-attributed_lfs,
                coverage_fraction=attributed_bytes/end if end else None)
        except OSError as error:
            observation["error"] = f"{type(error).__name__}: {error}"
        with self._metrics_lock:
            managed = copy.deepcopy(self._managed)
        managed.update(write_failures=self.write_failures, last_write_error=self.file_error,
                       failed_partial_bytes="unknown" if self.write_failures else None)
        self._last_sample, self._observation = now, observation
        _publish_output_state({"monotonic_sample": now,
                               "file_observation": observation, "managed_output": managed})

    def diagnostic(self, source, detail):
        self.submit(f"daemon output {source} failure:\n{detail}\n".encode("utf-8", "backslashreplace"))

    # @beacon[
    #   id=daemon-output@file-worker,
    #   role=_file_worker: sole off-loop managed appender,
    #   slice_labels=ra-logging,nexus-loading-flow,
    #   kind=ast,
    #   comment=Writes queued whole buffers and samples physical prefixes on this same worker at work/idle points; faults use the existing file directly and handled failed appends cannot strand fences no raw producer depends on the observer.,
    # ]
    def _file_worker(self):
        """Supervise one writer/observer; emergency faults never use its queue."""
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
                            self._record_buffer(data, rendered=True, appended=True)
                    except BaseException as error:
                        self.file_error = f"{type(error).__name__}: {error}"
                        self.write_failures += 1
        finally:
            self._sample_output(retired=True)
            if self._read_fd is not None:
                try:
                    os.close(self._read_fd)
                except OSError:
                    pass
                self._read_fd = None
            if self._owns_fd and self._file_fd is not None:
                try:
                    os.close(self._file_fd)
                except OSError as error:
                    self.file_error = f"managed handle close: {error}"
            self._file_fd = None

    def _file_loop(self):
        """Managed FIFO and passive work/idle sampling; never drain native output."""
        while True:
            try:
                item = self.ingress.get(timeout=0.25)
            except queue.Empty:
                self._sample_output()
                continue
            if isinstance(item, _Fence):
                self._sample_output()
                item.done.set()
                if item.stop:
                    return
                continue
            data, _channel, _component, _severity, source, template = item
            try:
                if self._file_fd is None:
                    raise OSError("append destination unavailable")
                self._write(self._file_fd, data)
                self.written_bytes += len(data)
                self._record_buffer(data, source, template, appended=True)
            except BaseException as error:
                self.file_error = f"{type(error).__name__}: {error}"
                self.write_failures += 1
                self._record_buffer(data, source, template, failed=True)
            if time.monotonic() - self._last_sample >= 0.25:
                self._sample_output()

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
