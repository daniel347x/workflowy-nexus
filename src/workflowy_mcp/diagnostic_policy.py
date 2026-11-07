"""Source-authored diagnostic decisions, independent of the HTTP output facade.

``record_event(message, source_id=..., template_id=..., severity=...,
disposition=..., component=..., args=...)`` is the inter-unit interface.
IDs are authored constants, never rendered text/arguments/UUIDs/line numbers.
Omitted templates use ``unattributed``. Unknown dispositions/severities KEEP.
``keep`` always emits; ``debug`` uses the resolved existing log-level choice;
``cut`` is silent. Warnings, exceptions, semantic failures and format failures
always emit. Severity alone never cuts a record (a DEBUG caller supplies
disposition='debug').

Logger adapters accept the same four metadata keywords (source_id,
template_id, severity, disposition), pass percent arguments through ``args``
without preformatting (a logger tuple or an already-unwrapped LogRecord
mapping), and wrap ``exc_info`` / ``semantic_failure`` using
``DiagnosticMessage``. Exception objects are also recognized directly.
An adapter derives an unedited caller's qualified source, not its wrapper or
rendered message, and leaves an unknown template unattributed.

``bind_event_sink(submit)`` explicitly installs ONE callback accepting one
immutable ``DiagnosticRecord``. Its message is already formatted; the callback
must submit once without calling this policy again. Binding the same callable
or the same owner's bound method is idempotent. A different sink is an error,
not a second destination. No sink is installed by import. Until binding, the
legacy route remains: CLIENT/CLIENT_DEBUG -> timestamped stderr; other server
components -> timestamped stderr plus best-effort server_log_file; BROKER ->
the existing broker stderr/file format. Path/flag decisions remain in
broker_protocol. No server/client import or HTTP facade is required.

``archive_notice_scope()`` holds ONLY the D1 live-cache-miss notice passed to
``defer_archive_notice``. The hook calls scope.resolve with
confirmed_successful_fallback=True only after a successful implicit archive
rerun. Normal scope exit then makes one DEBUG decision per notice; every
other outcome, including a raised exception or no resolution, emits the
original warning. Decisions/counts occur once, at resolution. Unscoped calls
emit immediately. Scopes belong to their opening task/thread: an inherited
child task without its own scope emits immediately rather than losing a notice
in its parent's state. Concurrent/nested scopes cannot resolve each other.

The lock protects decisions/counters/binding, never sink execution. No await,
queue, rate limit or cap is used. Emitted counts mean emission decisions, not
successful physical writes. Only the existing facade worker publishes cached
fixed-prefix file observations; public reads never sample a file or wait.
"""
from __future__ import annotations

import asyncio
import copy
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
import os
import sys
import threading
import time


POLICY_VERSION = 1
_lock = threading.Lock()
_sink = None
_debug_enabled = False
_sequence = 0
_sample_sequence = 0
_counts: dict[str, dict[str, dict[str, int]]] = {}
_output_state = None
_http_traffic: dict[str, dict[str, int]] = {}
_tool_traffic: dict[str, dict[str, int]] = {}
_archive_scope: ContextVar[_ArchiveNoticeScope | None] = ContextVar(
    "diagnostic_archive_notice_scope", default=None)
_levels = {"NOTSET": 0, "DEBUG": 10, "INFO": 20, "WARNING": 30,
           "WARN": 30, "ERROR": 40, "EXCEPTION": 40, "CRITICAL": 50,
           "FATAL": 50}


@dataclass(frozen=True)
class DiagnosticMessage:
    """Failure metadata and an already-rendered traceback suffix, not new API args."""

    message: object
    exception: bool = False
    semantic_failure: bool = False
    suffix: str = ""
    legacy_file: bool | None = None


@dataclass(frozen=True)
class DiagnosticRecord:
    """One formatted emission and its original source metadata for the owner."""

    message: str
    source_id: str
    template_id: str
    severity: str | int
    disposition: str
    component: str
    exception: bool
    semantic_failure: bool
    format_error: bool
    sequence: int
    legacy_file: bool | None = None


def _set_debug_from_log_level(log_level) -> None:
    """Accept setup_logging's resolved level; do not read env/config ourselves."""
    global _debug_enabled
    with _lock:
        _debug_enabled = (log_level.upper() == "DEBUG" if isinstance(log_level, str)
                          else log_level == 10)


def _same_sink(left, right) -> bool:
    """Recognize Python and built-in bound methods without user equality."""
    if left is right:
        return True
    owner = getattr(left, "__self__", None)
    if owner is None or owner is not getattr(right, "__self__", None):
        return False
    function = getattr(left, "__func__", None)
    if function is not None:
        return function is getattr(right, "__func__", None)
    name = getattr(left, "__name__", None)
    return type(left) is type(right) and name is not None and name == getattr(right, "__name__", None)


def bind_event_sink(submit) -> None:
    """Bind once explicitly; repeating the same owner's method is a no-op."""
    global _sink
    if not callable(submit):
        raise TypeError("the diagnostic sink must be callable")
    with _lock:
        if _sink is not None and not _same_sink(_sink, submit):
            raise ValueError("a diagnostic event sink is already bound")
        _sink = submit


def _format_message(message, args):
    failed = False
    try:
        text = str(message)
    except Exception:
        failed = True
        try:
            text = repr(message)
        except Exception:
            text = "<unprintable log message>"
    if not args:
        return text, failed
    # Logger calls supply a tuple; LogRecord has already unwrapped a single
    # mapping. Preserve either shape without indexing a mapping as a sequence.
    values = (args[0] if isinstance(args, tuple) and len(args) == 1
              and isinstance(args[0], Mapping) else args)
    try:
        return text % values, failed
    except Exception as error:
        try:
            detail = repr(values)
        except Exception:
            detail = "<unprintable arguments>"
        return (f"{text} [log format error: {type(error).__name__}; args={detail}]", True)


def _empty_counts():
    return {"seen": 0, "emitted": 0, "debug_muted": 0, "cut": 0}


def _record_http_traffic(method, status):
    """Count only verified structured access records; unknown is explicit."""
    with _lock:
        row = _http_traffic.setdefault(method or "unknown", {})
        key = str(status) if status is not None else "unknown"
        row[key] = row.get(key, 0) + 1


def _outcome_kind(result):
    """Use existing structured failure signals, never classify rendered text."""
    if isinstance(result, dict):
        if (result.get("success") is False or "error" in result
                or result.get("isError") is True or result.get("resolved") is False):
            return "error"
        return "success"
    if isinstance(result, str) and result:
        return "success"
    return "unknown"


class _ToolOutputScope:
    """Logging-only outcome counter; returns the exact original object."""
    def __init__(self, operation):
        self.operation, self.kind = operation, "unknown"

    def __enter__(self):
        return self

    def result(self, value):
        self.kind = _outcome_kind(value)
        return value

    def __exit__(self, exc_type, exc, tb):
        with _lock:
            row = _tool_traffic.setdefault(self.operation, {"seen": 0, "success": 0, "error": 0, "raised": 0, "unknown": 0})
            row["seen"] += 1
            row["raised" if exc_type is not None else self.kind] += 1
        return False


def _publish_output_state(state):
    """Only the existing facade worker publishes its cached fixed-prefix facts."""
    global _output_state
    with _lock:
        _output_state = copy.deepcopy(state)


# @beacon[
#   id=diagnostic-policy@record_event,
#   role=source-authored diagnostic decision and counting entry point,
#   slice_labels=ra-logging,
#   kind=ast,
#   comment=Counts every authored source/template decision once formats original arguments once then adds any traceback suffix; warnings exceptions semantic failures malformed formats and unknowns always reach the explicit owner or unchanged unbound route.,
# ]
def record_event(message, *, source_id, template_id=None, severity='INFO',
                 disposition='keep', component='SERVER', args=()):
    """Decide/count and format once; traceback suffixes cannot consume arguments."""
    global _sequence
    exception = isinstance(message, BaseException)
    semantic_failure = False
    legacy_file = None
    if isinstance(message, DiagnosticMessage):
        exception = bool(message.exception) or isinstance(message.message, BaseException)
        semantic_failure = bool(message.semantic_failure)
        suffix = message.suffix
        legacy_file = message.legacy_file
        message = message.message
    else:
        suffix = ""
    text, format_error = _format_message(message, args)
    text += suffix
    source_id = str(source_id) if source_id else "unattributed"
    template_id = str(template_id) if template_id else "unattributed"
    level = _levels.get(severity.upper()) if isinstance(severity, str) else severity
    failure = (exception or semantic_failure or format_error
               or not isinstance(level, (int, float)) or level >= 30)
    with _lock:
        decision = "emitted"
        if not failure:
            if disposition == "cut":
                decision = "cut"
            elif disposition == "debug" and not _debug_enabled:
                decision = "debug_muted"
        row = _counts.setdefault(source_id, {}).setdefault(template_id, _empty_counts())
        row["seen"] += 1
        row[decision] += 1
        _sequence += 1
        sequence, sink = _sequence, _sink
    if decision == "emitted":
        record = DiagnosticRecord(text, source_id, template_id, severity, disposition,
                                  component, exception, semantic_failure,
                                  format_error, sequence, legacy_file)
        if sink is None:
            _emit_unbound(record)
        else:
            sink(record)


def _emit_unbound(record: DiagnosticRecord) -> None:
    """Preserve today's component route without importing its heavy owner."""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if record.component == "BROKER":
        line = f"[glimpse-broker] {record.message}"
    else:
        line = f"[{timestamp}] 🗡️ [{record.component}] {record.message}"
    print(line, file=sys.stderr, flush=True)
    if record.component in {"CLIENT", "CLIENT_DEBUG"} or record.legacy_file is False:
        return
    try:
        from .broker_protocol import ensure_log_dir, server_log_file, broker_log_file
        if ensure_log_dir() is not None:
            path = broker_log_file() if record.component == "BROKER" else server_log_file()
            with open(path, "a", encoding="utf-8") as output:
                output.write(f"[{timestamp}] {line}\n" if record.component == "BROKER"
                             else line + "\n")
    except Exception:
        # This is precisely the legacy best-effort file route; stderr survived.
        pass


# @beacon[
#   id=diagnostic-policy@output-snapshot,
#   role=output_snapshot: local copied process output observability,
#   slice_labels=ra-logging,nexus--mcp-api,
#   kind=ast,
#   comment=Copies source/template decisions traffic and the existing worker's fixed-prefix byte/LF attribution with explicit unknown stale and unavailable coverage; no sink file cache broker call or fresh-sampling wait.,
# ]
def output_snapshot():
    """Copy decisions/traffic and cached worker facts, never query a file or sink."""
    global _sample_sequence
    with _lock:
        sources = {source: {template: dict(row) for template, row in templates.items()}
                   for source, templates in _counts.items()}
        totals, unattributed = _empty_counts(), _empty_counts()
        for templates in sources.values():
            for template, row in templates.items():
                for key, value in row.items():
                    totals[key] += value
                    if template == "unattributed":
                        unattributed[key] += value
        _sample_sequence += 1
        result = {"pid": os.getpid(), "policy_version": POLICY_VERSION,
                "sampled_at": datetime.now(timezone.utc).isoformat(),
                "sequence": _sequence, "sample_sequence": _sample_sequence,
                "debug_enabled": _debug_enabled, "sources": sources,
                "totals": totals, "unattributed": unattributed,
                "file_observation": {"status": "unavailable", "bytes": None,
                                     "lf_count": None, "observed_through": None,
                                     "sampled_at": None, "coverage_fraction": None,
                                     "attributed_bytes": None, "attributed_lfs": None,
                                      "unattributed_bytes": None, "unattributed_lfs": None,
                                      "write_failures": None}}
        result["http_traffic"] = copy.deepcopy(_http_traffic)
        result["tool_traffic"] = copy.deepcopy(_tool_traffic)
        result["managed_output"] = None
        result["broker"] = "separate process; not sampled"
        if _output_state is not None:
            state = copy.deepcopy(_output_state)
            sampled = state.pop("monotonic_sample", None)
            result.update(state)
            observation = result["file_observation"]
            observation["stale"] = (observation.get("status") != "available"
                                    or sampled is None or time.monotonic() - sampled > 1.0)
        return result


def _execution_owner():
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None
    return threading.get_ident(), task


@dataclass
class _ArchiveNoticeScope:
    """Operation-local notices; only a confirmed successful exit quiets D1."""

    notices: list = field(default_factory=list)
    confirmed_successful_fallback: bool = False

    def __enter__(self):
        self.owner = _execution_owner()
        self.token = _archive_scope.set(self)
        return self

    def resolve(self, *, confirmed_successful_fallback=False):
        self.confirmed_successful_fallback = bool(confirmed_successful_fallback)

    def __exit__(self, exc_type, exc_value, traceback):
        _archive_scope.reset(self.token)
        success = exc_type is None and self.confirmed_successful_fallback
        for message, metadata in self.notices:
            if success:
                metadata = {**metadata, "severity": "DEBUG", "disposition": "debug"}
            record_event(message, **metadata)
        return False


def archive_notice_scope():
    """Open the logging-only D1 scope; no archive/read/result work occurs here."""
    return _ArchiveNoticeScope()


# @beacon[
#   id=diagnostic-policy@defer_archive_notice,
#   role=operation-local D1 notice entry point,
#   slice_labels=ra-logging,
#   kind=ast,
#   comment=Defers only the explicitly identified live-cache-miss notice until confirmed successful implicit fallback; failure raised or unscoped paths preserve the original warning and unrelated warnings are never held.,
# ]
def defer_archive_notice(message, *, source_id, template_id=None,
                         severity='WARNING', component='CLIENT', args=()):
    """Defer the D1 notice only in this task/thread's own open scope."""
    metadata = {"source_id": source_id, "template_id": template_id,
                "severity": severity, "disposition": "keep",
                "component": component, "args": args}
    scope = _archive_scope.get()
    if scope is not None and scope.owner == _execution_owner():
        scope.notices.append((message, metadata))
    else:
        record_event(message, **metadata)
