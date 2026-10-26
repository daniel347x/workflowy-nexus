"""The GLIMPSE widget's job list: compact rows from job-record heads.

The widget in every Workflowy tab asks for ``carto_list_jobs`` once a second.
Its rows need a job's identity, status, progress and warnings, never the
per-file evidence a folder refresh keeps in ``result_summary`` (tens of MB for
~500 files). Until 2026-10-26 every poll decoded every record in full and sent
it whole: a 522-file refresh's reply passed the 16 MiB WebSocket limit, and the
decoding starved the refresh itself ([ap:3VXWG7]).

Here records are read through ``read_carto_job_record_head`` (records are
written head-first, see ``carto_job_record_layout``) and remembered per path
by (mtime_ns, size): an unchanged record is never read again, a changing one
costs only its head. Rows carry only the fields the widget renders, and the
reply has a hard byte budget. ``system.job.status`` keeps its own full reads.
"""
from __future__ import annotations

import json
import os
import threading
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from .config import is_carto_job_terminal, read_carto_job_record_head

# Hard budget for one carto_list_jobs_result frame: far below the broker's
# 16 MiB WebSocket limit, and cheap to broadcast to every tab each second.
CARTO_WIDGET_REPLY_BUDGET_BYTES = 512 * 1024
# The scanner already caps forwarded warnings at 200; the widget's tooltip
# lists 40 of them. Only a reply over budget trims lists to the tooltip's 40.
_WIDGET_WARNINGS_CAP = 200
_WIDGET_WARNINGS_TRIMMED = 40
_WIDGET_TEXT_CAP = 2000
_WIDGET_WARNING_TEXT_CAP = 500
# What handleCartoJobsResult / formatCartoHeartbeatDiagnostic read, plus the
# timestamps and error kind that identify a row. Never result_summary.
_WIDGET_ROW_FIELDS = frozenset({
    "job_id", "kind", "status", "mode", "root_uuid", "detached", "created_at", "updated_at",
    "progress", "error", "error_kind", "warning_count", "warnings", "heartbeat",
})
_WIDGET_WARNING_FIELDS = ("type", "message", "error", "file", "source_path")
_TRUNCATION_NOTE_RESERVE = 512

_record_cache: dict[str, tuple[tuple[int, int], dict[str, Any] | None, str | None]] = {}
_record_cache_lock = threading.Lock()


# @beacon[
#   id=carto-widget@read-record,
#   role=read_carto_widget_record(job_path),
#   slice_labels=ra-carto-jobs,
#   kind=ast,
#   comment=The widget scan's record reader: the record head (no per-file evidence), remembered per path by (mtime_ns, size) so an unchanged record costs one stat per poll. A malformed record is remembered too; an OSError (a writer mid-replace) is not.,
# ]
def read_carto_widget_record(job_path: str | os.PathLike[str]) -> dict[str, Any]:
    """One job record for the widget's scan; re-read only when its file changed."""
    path = Path(job_path)
    stat = path.stat()
    identity = (stat.st_mtime_ns, stat.st_size)
    name = str(path)
    with _record_cache_lock:
        cached = _record_cache.get(name)
    if cached is None or cached[0] != identity:
        try:
            record = read_carto_job_record_head(path)
            if not isinstance(record, dict):
                raise ValueError("job record is not an object")
            cached = (identity, record, None)
        except OSError:
            raise
        except Exception as exc:
            cached = (identity, None, str(exc))
        with _record_cache_lock:
            _record_cache[name] = cached
    if cached[1] is None:
        raise ValueError(cached[2])
    # The scanner overlays live values onto its copy; the cached head stays.
    return dict(cached[1])


def prune_carto_widget_record_cache() -> None:
    """Forget records whose files are gone (cleared history or GC)."""
    with _record_cache_lock:
        names = list(_record_cache)
    gone = [name for name in names if not os.path.exists(name)]
    if gone:
        with _record_cache_lock:
            for name in gone:
                _record_cache.pop(name, None)


def _is_scalar(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


def _clip(value: Any, cap: int) -> Any:
    if not _is_scalar(value):
        value = str(value)
    if isinstance(value, str) and len(value) > cap:
        return value[:cap] + "…"
    return value


def _widget_warning(entry: Any) -> Any:
    if isinstance(entry, Mapping):
        return {key: _clip(entry[key], _WIDGET_WARNING_TEXT_CAP)
                for key in _WIDGET_WARNING_FIELDS if key in entry}
    return _clip(entry, _WIDGET_WARNING_TEXT_CAP)


# @beacon[
#   id=carto-widget@compact-row,
#   role=compact_carto_widget_row(job),
#   slice_labels=ra-carto-jobs,
#   kind=ast,
#   comment=One scanner row reduced to what the widget renders (id kind status mode root progress scalars error warnings heartbeat timestamps), in the row's own key order; strings clipped, warnings to type/message/error/file/source_path. result_summary and other evidence never pass.,
# ]
def compact_carto_widget_row(job: Mapping[str, Any]) -> dict[str, Any]:
    """The widget's view of one scanner row; small values pass unchanged."""
    row: dict[str, Any] = {}
    for key, value in job.items():
        if key not in _WIDGET_ROW_FIELDS:
            continue
        if key in {"progress", "heartbeat"}:
            if isinstance(value, Mapping):
                value = {name: _clip(item, _WIDGET_TEXT_CAP) for name, item in value.items() if _is_scalar(item)}
            elif not _is_scalar(value):
                continue
        elif key == "warnings" and isinstance(value, list):
            value = [_widget_warning(entry) for entry in value[:_WIDGET_WARNINGS_CAP]]
        else:
            value = _clip(value, _WIDGET_TEXT_CAP)
        row[key] = value
    return row


def _reply_text(rows: list[dict[str, Any]], truncated: dict[str, Any] | None) -> str:
    reply: dict[str, Any] = {"action": "carto_list_jobs_result", "success": True, "jobs": rows}
    if truncated is not None:
        reply["truncated"] = truncated
    return json.dumps(reply)


# @beacon[
#   id=carto-widget@encode-reply,
#   role=encode_carto_widget_reply(jobs),
#   slice_labels=ra-carto-jobs,
#   kind=ast,
#   comment=Encodes the widget's carto_list_jobs_result from compact rows in scanner order under a hard 512 KiB budget. Over budget it omits the oldest finished jobs first then trims warning lists to the tooltip's 40 then omits the oldest remaining, and says so in a truncated field.,
# ]
def encode_carto_widget_reply(
    jobs: Iterable[Mapping[str, Any]], *, budget: int = CARTO_WIDGET_REPLY_BUDGET_BYTES,
) -> str:
    """The widget reply text (``action``, ``success``, ``jobs``), never over ``budget`` bytes."""
    rows = [compact_carto_widget_row(job) for job in jobs]
    text = _reply_text(rows, None)
    if len(text) <= budget:
        return text
    # Oldest first, finished jobs before active ones.
    order = sorted(range(len(rows)), key=lambda i: (
        not is_carto_job_terminal(rows[i].get("status")), str(rows[i].get("created_at") or ""), i))
    sizes = [len(json.dumps(row)) + 2 for row in rows]
    total = len(text) + _TRUNCATION_NOTE_RESERVE
    dropped: set[int] = set()
    for index in order:
        if total <= budget or not is_carto_job_terminal(rows[index].get("status")):
            break
        dropped.add(index)
        total -= sizes[index]
    trimmed = False
    if total > budget:
        trimmed = True
        for index, row in enumerate(rows):
            warnings = row.get("warnings")
            if index not in dropped and isinstance(warnings, list) and len(warnings) > _WIDGET_WARNINGS_TRIMMED:
                rows[index] = {**row, "warnings": warnings[:_WIDGET_WARNINGS_TRIMMED]}
                size = len(json.dumps(rows[index])) + 2
                total -= sizes[index] - size
                sizes[index] = size
    while True:
        for index in order:
            if total <= budget:
                break
            if index not in dropped:
                dropped.add(index)
                total -= sizes[index]
        kept = [row for index, row in enumerate(rows) if index not in dropped]
        text = _reply_text(kept, {
            "jobs_omitted": len(dropped),
            "warnings_trimmed_to": _WIDGET_WARNINGS_TRIMMED if trimmed else None,
            "budget_bytes": budget,
            "detail": ("Reply over its byte budget: the oldest finished jobs were left out first. "
                       "system.job.status lists every job and its full record."),
        })
        if len(text) <= budget or not kept:
            return text
        total = len(text) + 1  # the estimate was short: keep omitting oldest first
