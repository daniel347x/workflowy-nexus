"""Broker-owned Python diagnostics; no daemon handle, mirror or native pipe.

Startup is buffered until the listener bind establishes ownership. The winner
uses broker_log_file; every other starter uses the existing per-PID name.
Every actual append opens and closes its own append/share-delete handle, so
startup GC can rename a generation without moving a writer's file offset.
Storage is best-effort. Retired adapters still accept late Python tracebacks;
native/CRT first-byte capture is deliberately not this module's contract.
"""
from __future__ import annotations

import ast
import atexit
import dis
from datetime import datetime
from functools import lru_cache
import io
import logging
import os
from pathlib import Path
import sys
import threading
import types

from . import diagnostic_policy as policy
from .broker_protocol import (broker_log_file, ensure_log_dir,
                              file_logging_enabled, server_log_file)


_owner = None
_install_lock = threading.RLock()


def _windows_kernel():
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
                                  wintypes.DWORD, ctypes.c_void_p,
                                  wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.WriteFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p,
                                wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                ctypes.c_void_p]
    kernel.WriteFile.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    return kernel


# @beacon[
#   id=broker-output@append-windows,
#   role=broker append and share-delete backend,
#   slice_labels=ra-logging,nexus--broker,
#   kind=ast,
#   comment=Opens only FILE_APPEND_DATA with read write delete sharing for each complete append and closes on every path; an in-flight rename keeps this write in its old generation and the next opens canonical.,
# ]
def _append_windows(path, payload, *, kernel=None):
    """Append with Windows sharing; an injected kernel is a portable test seam."""
    import ctypes
    from ctypes import wintypes

    kernel = _windows_kernel() if kernel is None else kernel
    handle = kernel.CreateFileW(str(path), 0x0004, 0x0007, None, 4, 0x80, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        raise OSError("Cannot open the broker append handle")
    try:
        buffer = ctypes.create_string_buffer(payload)
        offset = 0
        while offset < len(payload):
            written = wintypes.DWORD()
            size = min(len(payload) - offset, 0xFFFFFFFF)
            if not kernel.WriteFile(handle, ctypes.byref(buffer, offset), size,
                                    ctypes.byref(written), None):
                raise OSError("Cannot append broker diagnostics")
            if not 0 < written.value <= size:
                raise OSError("Incomplete broker append")
            offset += written.value
    finally:
        if not kernel.CloseHandle(handle):
            raise OSError("Cannot close the broker append handle")


def _append(path, payload):
    if sys.platform == "win32":
        return _append_windows(path, payload)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o666)
    try:
        remaining = memoryview(payload)
        while remaining:
            try:
                size = os.write(descriptor, remaining)
            except InterruptedError:
                continue
            if size <= 0:
                raise OSError("Incomplete broker append")
            remaining = remaining[size:]
    finally:
        os.close(descriptor)


# @beacon[
#   id=broker-output@owner,
#   role=one broker managed diagnostic owner,
#   slice_labels=ra-logging,nexus--broker,
#   kind=ast,
#   comment=Serializes formatted policy records and raw Python chunks through one unbounded startup buffer and per-write backend; only a listener winner activates canonical and failures use the per-PID path without console fallback or routing gates.,
# ]
class BrokerOutputOwner:
    """One process-local owner; no worker, asyncio task or persistent log handle."""

    def __init__(self):
        self.lock = threading.RLock()
        self.pending = []
        self.path = None
        self.route = "startup"
        self.retired = False
        self.policy_bound = False
        self.appended_bytes = 0
        self.appended_lfs = 0
        self.raw_chunks = 0
        self.records = 0
        self.write_failures = 0
        self.disabled_chunks = 0
        self.last_error = None

    def fault(self, error):
        # Never log a logging failure recursively, retry a partly written
        # record, or route it to the daemon/caller console.
        with self.lock:
            self.write_failures += 1
            self.last_error = type(error).__name__

    def initialization_fault(self, error):
        self.fault(error)
        try:
            self.write((f"Broker diagnostic initialization failed: {type(error).__name__}: {error}\n")
                       .encode("utf-8", "backslashreplace"))
        except Exception:
            pass

    def _write(self, payload):
        try:
            if ensure_log_dir() is None:
                if file_logging_enabled():
                    self.fault(OSError("Broker log directory is unavailable"))
                else:
                    self.disabled_chunks += 1
                return
            _append(self.path, payload)
            self.appended_bytes += len(payload)
            self.appended_lfs += payload.count(b"\n")
        except Exception as error:
            self.fault(error)

    def write(self, payload, *, raw=True):
        with self.lock:
            if raw:
                self.raw_chunks += 1
            if not payload:
                return
            if self.route == "startup":
                self.pending.append(payload)
            else:
                self._write(payload)

    def submit(self, record):
        """The policy already formatted/decided; do not invoke it again here."""
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        payload = f"[{timestamp}] [glimpse-broker] {record.message}\n".encode(
            "utf-8", "backslashreplace")
        with self.lock:
            self.records += 1
            self.write(payload, raw=False)

    def activate(self, *, winner):
        with self.lock:
            if self.route != "startup":
                return
            self.route = "canonical" if winner else "failure"
            try:
                self.path = broker_log_file() if winner else server_log_file()
            except Exception as error:
                self.fault(error)
            pending, self.pending = self.pending, []
            for payload in pending:
                self._write(payload)

    def retire(self):
        """Flush a failed startup; keep the selected route for late Python output."""
        with self.lock:
            self.activate(winner=False)
            self.retired = True

    def snapshot(self):
        """Copy broker-only physical facts; never claim native/file observation."""
        with self.lock:
            return {"pid": os.getpid(), "route": self.route, "path": self.path,
                    "retired": self.retired, "buffered_chunks": len(self.pending),
                    "records": self.records, "raw_chunks": self.raw_chunks,
                    "appended_bytes": self.appended_bytes,
                    "appended_lfs": self.appended_lfs,
                    "write_failures": self.write_failures,
                    "disabled_chunks": self.disabled_chunks,
                    "last_error": self.last_error,
                    "file_observation": "unavailable"}


class _RoutedBytes:
    def __init__(self, owner):
        self.owner = owner

    def write(self, payload):
        payload = bytes(payload)
        self.owner.write(payload)
        return len(payload)

    def flush(self):
        pass

    def close(self):
        self.flush()

    def fileno(self):
        raise io.UnsupportedOperation("Broker capture covers Python writes, not native handles")

    def isatty(self):
        return False

    def writable(self):
        return True

    @property
    def closed(self):
        return False


class _RoutedText(_RoutedBytes):
    def __init__(self, owner):
        super().__init__(owner)
        self.buffer = _RoutedBytes(owner)
        self.encoding = "utf-8"
        self.errors = "backslashreplace"
        self.newline = None
        self.line_buffering = True
        self.write_through = True

    def write(self, text):
        if not isinstance(text, str):
            raise TypeError("The broker text stream requires str")
        self.owner.write(text.encode(self.encoding, self.errors))
        return len(text)

    def writelines(self, lines):
        for line in lines:
            self.write(line)

    def reconfigure(self, *, encoding=None, errors=None, newline=None,
                    line_buffering=None, write_through=None):
        # Markdown and other Python libraries may reconfigure their streams.
        # There is no buffered codec state or native descriptor to replace.
        import codecs

        if encoding is not None:
            codecs.lookup(encoding)
            self.encoding = encoding
        if errors is not None:
            codecs.lookup_error(errors)
            self.errors = errors
        self.newline = newline
        if line_buffering is not None:
            self.line_buffering = line_buffering
        if write_through is not None:
            self.write_through = write_through


class _LoggingMessage:
    def __init__(self, record):
        self.record = record

    def __str__(self):
        return logging.Formatter().format(self.record)

    def __repr__(self):
        return f"Malformed logging record: {self.record.msg!r}; args={self.record.args!r}"


class BrokerLogHandler(logging.Handler):
    def emit(self, record):
        try:
            if _owner is not None and not _owner.policy_bound:
                _owner.write((str(_LoggingMessage(record)) + "\n").encode(
                    "utf-8", "backslashreplace"))
                return
            policy.record_event(
                policy.DiagnosticMessage(_LoggingMessage(record),
                                         exception=bool(record.exc_info)),
                source_id=f"{record.name}.{record.funcName}",
                severity=record.levelno,
                disposition="debug" if record.levelno == logging.DEBUG else "keep",
                component="BROKER")
        except Exception as error:
            if _owner is not None:
                _owner.fault(error)


@lru_cache(maxsize=None)
def _routine_offsets(code):
    """Verify source geometry after emit_broker_event proves live ownership.

    The unchanged routing owner cannot receive diagnostic-only edits in this
    source grant. Compile our canonical sibling broker.py and require runtime
    code equality, then map only the handler's exact registration expression.
    Positions are lookup geometry only; counter IDs never contain line numbers.
    This cached map is not producer authority: copied code can compare equal.
    Unknown expressions, unavailable source and runtime/source mismatches KEEP.
    """
    if code.co_qualname != "_handle_connection":
        return {}
    try:
        path = Path(__file__).with_name("broker.py").resolve()
        if Path(code.co_filename).resolve() != path:
            return {}
        text = path.read_text(encoding="utf-8")
        compiled = compile(text, code.co_filename, "exec", dont_inherit=True)
        verified = next(item for item in compiled.co_consts
                        if isinstance(item, types.CodeType)
                        and item.co_qualname == code.co_qualname)
        if verified != code:
            return {}
        expression = ast.dump(ast.parse(
            'f"Endpoint registered: {ep.endpoint_id} " '
            'f"(alias={ep.alias!r}) on {ep.connection.connection_id}"',
            mode="eval").body)
        handler = next(node for node in ast.parse(text).body
                       if isinstance(node, ast.AsyncFunctionDef)
                       and node.name == "_handle_connection")
        sites = [node for node in ast.walk(handler)
                 if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                 and node.func.id == "_log" and len(node.args) == 1
                 and not node.keywords and ast.dump(node.args[0]) == expression]
        return {instruction.offset: "broker.endpoint.registered"
                for instruction in dis.get_instructions(code, show_caches=True)
                for site in sites
                if instruction.positions.lineno == site.lineno
                and instruction.positions.col_offset == site.col_offset
                and instruction.positions.end_lineno == site.end_lineno
                and instruction.positions.end_col_offset == site.end_col_offset}
    except Exception:
        return {}


# @beacon[
#   id=broker-output@emit_broker_event,
#   slice_labels=ra-logging,nexus--broker,
#   kind=ast,
#   comment=Submits once after verifying the live imported or module-entry handler owns the caller globals and exact code; canonical source geometry cuts only authored registration successes while unknown producers and initialization faults retain their existing route.,
# ]
def emit_broker_event(message, frame):
    """Attribute the genuine handler in either entry form; unknowns still KEEP.

    Module names, copied globals/specs, equal code and filenames are not ownership.
    Require the registered module's actual globals, its canonical package origin
    and the live bound handler's exact code identity before consulting cached
    source geometry. Only this verified producer gets the stable package source
    ID when -m executes it as __main__; unrecognized identities stay unattributed.
    """
    module_name = frame.f_globals.get("__name__", "unattributed")
    source = f"{module_name}.{frame.f_code.co_qualname}"
    template = None
    try:
        module = sys.modules.get(module_name)
        spec = frame.f_globals.get("__spec__")
        handler = frame.f_globals.get("_handle_connection")
        path = Path(__file__).with_name("broker.py").resolve()
        if (module_name in ("workflowy_mcp.broker", "__main__")
                and isinstance(frame, types.FrameType)
                and isinstance(module, types.ModuleType)
                and vars(module) is frame.f_globals
                and getattr(spec, "name", None) == "workflowy_mcp.broker"
                and Path(spec.origin).resolve() == path
                and Path(frame.f_code.co_filename).resolve() == path
                and isinstance(handler, types.FunctionType)
                and handler.__globals__ is frame.f_globals
                and handler.__code__ is frame.f_code):
            source = f"workflowy_mcp.broker.{frame.f_code.co_qualname}"
            template = _routine_offsets(frame.f_code).get(frame.f_lasti)
    except Exception:
        # Attribution failure is not permission to lose the diagnostic.
        pass
    if _owner is not None and not _owner.policy_bound:
        # Initialization failure cannot accidentally enter P0's legacy
        # print-plus-append route or another process role's sink.
        _owner.write(f"[glimpse-broker] {message}\n".encode("utf-8", "backslashreplace"))
        return
    policy.record_event(message, source_id=source, template_id=template,
                        disposition="cut" if template else "keep", component="BROKER")


# @beacon[
#   id=broker-output@install,
#   role=explicit broker Python diagnostic initialization,
#   slice_labels=ra-logging,nexus--broker,
#   kind=ast,
#   comment=Binds the real shared policy once and adopts Python diagnostics without a severity threshold; reuses existing config discovery precedence and level normalization without demanding daemon credentials while faults never gate the listener or restore a console sink.,
# ]
def install_broker_output(*, log_level=None):
    """Bind after WSL refusal; resolve DEBUG without full daemon validation."""
    global _owner
    with _install_lock:
        if _owner is not None:
            if log_level is not None:
                policy._set_debug_from_log_level(log_level)
            return _owner
        owner = _owner = BrokerOutputOwner()
        try:
            policy.bind_event_sink(owner.submit)
            owner.policy_bound = True
        except Exception as error:
            owner.initialization_fault(error)
        try:
            sys.stdout = sys.__stdout__ = _RoutedText(owner)
            sys.stderr = sys.__stderr__ = _RoutedText(owner)
            root = logging.getLogger()
            root.handlers.clear()
            root.addHandler(BrokerLogHandler())
            root.setLevel(logging.NOTSET)
            for logger in list(logging.Logger.manager.loggerDict.values()):
                if isinstance(logger, logging.Logger):
                    logger.handlers[:] = []
                    logger.propagate = True
                    logger.setLevel(logging.NOTSET)
            atexit.register(owner.retire)
        except Exception as error:
            owner.initialization_fault(error)
        try:
            if log_level is None:
                from . import config

                if config._CONFIG_CACHE is not None:
                    log_level = config._CONFIG_CACHE.log_level
                else:
                    raw, _metadata = config._discover_raw_config()
                    resolved = config._merge_env_overrides(raw)
                    log_level = config.ServerConfig.validate_log_level(
                        resolved.get("LOG_LEVEL", resolved.get("log_level", "INFO")))
            policy._set_debug_from_log_level(log_level)
        except Exception as error:
            owner.initialization_fault(error)
            policy._set_debug_from_log_level(os.getenv("LOG_LEVEL", "INFO"))
        return owner
