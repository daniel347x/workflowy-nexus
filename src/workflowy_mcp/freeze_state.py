"""The frozen state (MasterSpec [ap:NMAS6N] §4, §5.1, §5.5).

A page whose name carries the trailing ``#frozen`` mark (daemon setting
``freeze_tag``) is frozen with its whole subtree: every agent write to it is
refused with ``frozen_target`` (§4.3, §4.4), while it stays in place and
readable.  ``#pinned`` (``pin_tag``) marks a page that will be written; a
pinned page cannot be frozen.

This module holds the whole of it, so the write path gains two calls only:

- the marks, read from the operation cache by name alone (no network call,
  no tab connected): :func:`frozen_chain`, :func:`marked_nodes`;
- the §4.3 check at the seam (:func:`seam_admit` / :func:`seam_exit`,
  called by ``mutation_region_locks``) and its backstop at the sole mutating
  HTTP send (:func:`backstop_before_send` / :func:`backstop_after_send`);
- the refusal :class:`FrozenTargetError` and its §4.4 text;
- the register ``‹archive folder›/state/freeze-register.jsonl`` (§4.2): an
  append-only event file whose state is the fold of its events;
- the journal ``‹archive folder›/state/activity-‹YYYY-MM›.jsonl`` (§5.1):
  one line per mutating call, accepted or refused, facts only;
- the §4.7 fingerprint, the §4.6 reconciliation of hand-typed marks, and the
  freeze-family verbs the node registry exposes.

NEXUS stays generic (A-6): nothing here reads a Toolkit record or decides
what counts as work; the companion classifies the journal's facts (§5.2).
Unknown stays (A-3): no archive folder means no register and no journal,
and every mark is still enforced.
"""

from __future__ import annotations

import contextvars
import html
import json
import logging
import os
import re
import threading
import weakref
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .cache_index import node_priority_key

LOGGER = logging.getLogger(__name__)

FROZEN_TARGET_CODE = "frozen_target"
# §4.8's two refusals of a delete naming verified_export, as their own codes
# when no frozen material is involved (with frozen material the code stays
# frozen_target and these are its rule).
EXPORT_MISMATCH_CODE = "export_mismatch"
PINNED_TARGET_CODE = "pinned_target"
REGISTER_UNAVAILABLE_CODE = "freeze_register_unavailable"
STATE_SUBDIR = "state"
REGISTER_FILENAME = "freeze-register.jsonl"
JOURNAL_PREFIX = "activity-"
RECORD_VERSION = 1

REGISTER_EVENTS = (
    "freeze", "refused", "changed_outside", "reaffirm", "thaw",
    "adopt_hand_mark", "hand_thaw", "archived", "release", "release_revoked",
)

# §4.4: the doctrine every agent is told (N3), one line, appended to the
# describe text of every Workflowy-mutating verb by the registry policy.
FREEZE_DOCTRINE = (
    "A page marked #frozen refuses this write with frozen_target and nothing is "
    "written: if the page is yours and its work continues, node.unfreeze it with a "
    "reason, then write; otherwise leave it and continue in a new page that cites it."
)

# The §4.3 rows, as the refusal's `rule`.
RULE_TARGET = "target_frozen"
RULE_PARENT = "parent_frozen"
RULE_MOVE_INSIDE = "move_inside_frozen"
RULE_DELETE = "delete_frozen"
RULE_MARK = "mark_change"
RULE_EXPORT = EXPORT_MISMATCH_CODE
RULE_PINNED = PINNED_TARGET_CODE

# The §4.8 contract this daemon declares to its callers (system.ping
# `capabilities`): a caller relies on it only when the running daemon names it,
# never because node.delete accepts the parameter.  Version 1: EVERY
# node.delete naming verified_export, frozen material or not, refuses with
# nothing deleted when a node at or below the target carries #pinned (rule
# pinned_target) or the export's §4.7 fingerprint differs from the live
# subtree's (rule export_mismatch).
VERIFIED_EXPORT_CAPABILITY = "node.delete.verified_export"
VERIFIED_EXPORT_VERSION = 1


def declared_capabilities() -> dict[str, dict[str, Any]]:
    """The contracts this daemon declares, by name (system.ping `capabilities`)."""

    return {
        VERIFIED_EXPORT_CAPABILITY: {
            "version": VERIFIED_EXPORT_VERSION,
            "unconditional": True,
            "rules": [RULE_PINNED, RULE_EXPORT],
        },
    }


# ---------------------------------------------------------------------------
# Settings (daemon settings: config.py `freeze`, never extension settings)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FreezeSettings:
    """The four marks settings, normalized ('#'-stripped, lowercase)."""

    freeze_tag: str = "frozen"
    pin_tag: str = "pinned"
    freeze_refuse_tags: tuple[str, ...] = ("prog-root",)
    program_root_tags: tuple[str, ...] = ("prog-root",)


_SETTINGS_OVERRIDE: FreezeSettings | None = None
_SETTINGS_CACHE: tuple[Any, FreezeSettings] | None = None


def _norm_tag(value: Any) -> str:
    return str(value or "").strip().lstrip("#").strip().lower()


def _norm_tags(values: Iterable[Any]) -> tuple[str, ...]:
    out: list[str] = []
    for value in values or ():
        tag = _norm_tag(value)
        if tag and tag not in out:
            out.append(tag)
    return tuple(out)


def freeze_settings() -> FreezeSettings:
    """The daemon's marks settings; the defaults when the config cannot load.

    A missing setting never disables enforcement (A-3): the defaults name
    ``#frozen`` and ``#pinned``.
    """

    if _SETTINGS_OVERRIDE is not None:
        return _SETTINGS_OVERRIDE
    global _SETTINGS_CACHE
    try:
        from .config import get_freeze_configuration

        configuration = get_freeze_configuration()
    except Exception:  # noqa: BLE001 - an unreadable config keeps the defaults
        configuration = None
    cached = _SETTINGS_CACHE
    if cached is not None and cached[0] is configuration:
        return cached[1]
    if configuration is None:
        settings = FreezeSettings()
    else:
        settings = FreezeSettings(
            freeze_tag=_norm_tag(getattr(configuration, "freeze_tag", "")) or "frozen",
            pin_tag=_norm_tag(getattr(configuration, "pin_tag", "")) or "pinned",
            freeze_refuse_tags=_norm_tags(getattr(configuration, "freeze_refuse_tags", ())),
            program_root_tags=_norm_tags(getattr(configuration, "program_root_tags", ())),
        )
    _SETTINGS_CACHE = (configuration, settings)
    return settings


def set_freeze_settings_for_tests(settings: FreezeSettings | None) -> None:
    global _SETTINGS_OVERRIDE
    _SETTINGS_OVERRIDE = settings


# ---------------------------------------------------------------------------
# Marks, read from the cache by name alone
# ---------------------------------------------------------------------------


def record_name(record: Mapping[str, Any] | None) -> str:
    if not record:
        return ""
    value = record.get("name") if "name" in record else record.get("nm")
    return str(value or "")


def record_note(record: Mapping[str, Any] | None) -> str:
    if not record:
        return ""
    value = record.get("note") if "note" in record else record.get("no")
    return str(value or "")


def record_parent(record: Mapping[str, Any] | None) -> str | None:
    if not record:
        return None
    value = record.get("parent_id") if "parent_id" in record else record.get("parentId")
    if value in (None, ""):
        return None
    return str(value)


@lru_cache(maxsize=32768)
def name_tags(name: str) -> tuple[str, ...]:
    """Normalized trailing tags through the ONE name-only reader."""

    from .f8_slice_policy import _core_trailing_name_tags

    return _norm_tags(_core_trailing_name_tags(name or ""))


@lru_cache(maxsize=32768)
def name_base(name: str) -> str:
    """The name without its trailing tag region (entity-decoded, spaces folded)."""

    from nexus_map_codebase import split_name_and_tags  # type: ignore[import-not-found]

    base, _tags = split_name_and_tags(html.unescape(name or ""))
    return " ".join(str(base).split())


def _note_text(value: Any) -> str:
    return html.unescape(str(value or "")).replace("\r\n", "\n").replace("\r", "\n")


def marks_of(record: Mapping[str, Any] | None, settings: FreezeSettings) -> tuple[bool, bool]:
    """(carries the freeze mark, carries the pin mark) for one cached record."""

    tags = name_tags(record_name(record))
    return settings.freeze_tag in tags, settings.pin_tag in tags


def ap_core_of(record: Mapping[str, Any] | None) -> str | None:
    from .archive_store import _record_ap_core

    return _record_ap_core(record_name(record))


def frozen_chain(
    node_id: str | None, nodes_by_id: Mapping[str, Mapping[str, Any]], settings: FreezeSettings,
) -> tuple[list[str], list[str]]:
    """(ancestry root→node inclusive, its frozen roots outermost first).

    An id absent from the cache has no known ancestry and no frozen root: a
    node created in this operation is not frozen.
    """

    if not node_id:
        return [], []
    from .ancestor_path import walk_ancestor_chain

    chain = walk_ancestor_chain(str(node_id), nodes_by_id)
    ids = [str(entry["id"]) for entry in chain]
    roots = [
        str(entry["id"]) for entry in chain
        if settings.freeze_tag in name_tags(record_name(nodes_by_id.get(str(entry["id"]))))
    ]
    return ids, roots


_MARKED_MEMO: dict[int, tuple[Any, tuple[str, str], dict[str, tuple[bool, bool]]]] = {}
_MARKED_LOCK = threading.Lock()


def marked_nodes(
    nodes_by_id: Mapping[str, Mapping[str, Any]], settings: FreezeSettings, *, view: Any = None,
) -> dict[str, tuple[bool, bool]]:
    """Every cached node carrying the freeze or pin mark: id → (frozen, pinned).

    One prefiltered scan per view (memoized on the immutable view).
    """

    key = (settings.freeze_tag, settings.pin_tag)
    if view is not None:
        with _MARKED_LOCK:
            hit = _MARKED_MEMO.get(id(view))
        if hit is not None and hit[0]() is view and hit[1] == key:
            return hit[2]
    needles = tuple(tag for tag in key if tag)
    out: dict[str, tuple[bool, bool]] = {}
    for uid, record in nodes_by_id.items():
        name = record_name(record)
        if "#" not in name:
            continue
        lowered = name.lower()
        if not any(needle in lowered for needle in needles):
            continue
        frozen, pinned = marks_of(record, settings)
        if frozen or pinned:
            out[str(uid)] = (frozen, pinned)
    if view is not None:
        try:
            reference = weakref.ref(view)
        except TypeError:
            return out
        with _MARKED_LOCK:
            for stale in [k for k, v in _MARKED_MEMO.items() if v[0]() is None]:
                del _MARKED_MEMO[stale]
            _MARKED_MEMO[id(view)] = (reference, key, out)
    return out


def marked_within(
    node_id: str, nodes_by_id: Mapping[str, Mapping[str, Any]],
    marked: Mapping[str, tuple[bool, bool]], *, pinned: bool = False,
) -> list[str]:
    """Marked nodes (frozen, or pinned with ``pinned=True``) at or below ``node_id``."""

    from .ancestor_path import walk_ancestor_chain

    index = 1 if pinned else 0
    out: list[str] = []
    for uid, flags in marked.items():
        if not flags[index]:
            continue
        if uid == node_id or any(
            str(entry["id"]) == node_id for entry in walk_ancestor_chain(uid, nodes_by_id)
        ):
            out.append(uid)
    return sorted(out)


def program_root_of(
    node_id: str | None, nodes_by_id: Mapping[str, Mapping[str, Any]], settings: FreezeSettings,
) -> str | None:
    """The nearest ancestor-or-self carrying a ``program_root_tags`` tag."""

    if not node_id or not settings.program_root_tags:
        return None
    from .ancestor_path import walk_ancestor_chain

    for entry in reversed(walk_ancestor_chain(str(node_id), nodes_by_id)):
        tags = name_tags(record_name(nodes_by_id.get(str(entry["id"]))))
        if any(tag in settings.program_root_tags for tag in tags):
            return str(entry["id"])
    return None


# ---------------------------------------------------------------------------
# §4.7 fingerprint
# ---------------------------------------------------------------------------


def raw_children_of(nodes_by_id: Mapping[str, Mapping[str, Any]]) -> dict[str, list[str]]:
    """Parent → child ids for a private record map (an export's records)."""

    children: dict[str, list[str]] = {}
    for uid, record in nodes_by_id.items():
        parent = record_parent(record)
        if parent is not None:
            children.setdefault(parent, []).append(str(uid))
    return children


def subtree_fingerprint(
    root_id: str, nodes_by_id: Mapping[str, Mapping[str, Any]],
    raw_children: Mapping[str, Sequence[str]] | None = None,
) -> tuple[str, int] | None:
    """§4.7: (hash, node count) of one subtree, or None when the root is absent.

    In document order, each node's id, its name without trailing tags, its
    note and child order (the shared unknown-last priority key, then id).
    Tags, completion and timestamps are left out, so a tag change, a completion or the freeze
    mark itself never changes it. The canonical-JSON hash is
    ``node_archive.nodes_sha256``'s (the pattern, not the archive records).
    """

    if root_id not in nodes_by_id:
        return None
    if raw_children is None:
        raw_children = raw_children_of(nodes_by_id)
    from .node_archive import nodes_sha256

    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    stack = [str(root_id)]
    while stack:
        uid = stack.pop()
        if uid in seen:
            continue
        seen.add(uid)
        record = nodes_by_id.get(uid)
        if record is None:
            continue
        kids = sorted(
            (str(child) for child in (raw_children.get(uid) or ()) if str(child) in nodes_by_id),
            key=lambda child: (node_priority_key(nodes_by_id[child]), child),
        )
        entries.append({
            "id": uid,
            "name": name_base(record_name(record)),
            "note": _note_text(record_note(record)),
            "children": kids,
        })
        stack.extend(reversed(kids))
    return nodes_sha256(entries), len(entries)


def view_raw_children(view: Any) -> Mapping[str, Sequence[str]] | None:
    """The topology index's raw adjacency for a live view (None: build privately)."""

    try:
        from .cache_index import TOPOLOGY, index_facts

        return index_facts(view, TOPOLOGY).raw_children
    except Exception:  # noqa: BLE001 - an index miss falls back to a private build
        return None


async def view_raw_children_async(view: Any) -> Mapping[str, Sequence[str]] | None:
    try:
        from .cache_index import TOPOLOGY, index_facts_async

        return (await index_facts_async(view, TOPOLOGY)).raw_children
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# The state folder: register and journal
# ---------------------------------------------------------------------------

_UNSET = object()
_STATE_DIR_OVERRIDE: Any = _UNSET
_FILE_LOCK = threading.RLock()


class RegisterUnavailable(RuntimeError):
    """No archive folder is configured, or its state folder cannot be read."""

    code = REGISTER_UNAVAILABLE_CODE


def set_state_dir_for_tests(path: Path | str | None | object = _UNSET) -> None:
    global _STATE_DIR_OVERRIDE, _FOLD_MEMO
    _STATE_DIR_OVERRIDE = Path(path) if isinstance(path, (str, Path)) else path
    _FOLD_MEMO = None


def state_dir() -> Path | None:
    """``‹archive folder›/state``, or None when no archive folder is configured."""

    if _STATE_DIR_OVERRIDE is not _UNSET:
        return _STATE_DIR_OVERRIDE
    try:
        from .archive_store import read_remembered_archive_folder

        folder = read_remembered_archive_folder()
    except Exception:  # noqa: BLE001 - unknown stays: no folder, no files
        return None
    if not folder:
        return None
    return Path(folder) / STATE_SUBDIR


def register_path() -> Path | None:
    folder = state_dir()
    return None if folder is None else folder / REGISTER_FILENAME


def journal_path(moment: datetime) -> Path | None:
    folder = state_dir()
    if folder is None:
        return None
    return folder / f"{JOURNAL_PREFIX}{moment.astimezone(timezone.utc):%Y-%m}.jsonl"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _append_lines(path: Path, records: Sequence[Mapping[str, Any]], *, durable: bool) -> None:
    text = "".join(
        json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        for record in records
    )
    with _FILE_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            if durable:
                os.fsync(handle.fileno())


# @beacon[
#   id=freeze@append-register-events,
#   slice_labels=nexus-freeze,
#   kind=ast,
#   comment=The register's only writer (§4.2): appends stamped events to ‹archive folder›/state/freeze-register.jsonl (fsynced, never rewritten) and drops the fold memo. No archive folder raises RegisterUnavailable; marks stay enforced either way (A-3).,
# ]
def append_register_events(events: Sequence[Mapping[str, Any]]) -> Path:
    """Append register events; each carries ``event`` and ``at``."""

    path = register_path()
    if path is None:
        raise RegisterUnavailable(
            "No archive folder is configured, so the freeze register cannot be written "
            "(set the extension's archive folder option once)."
        )
    stamped = []
    for event in events:
        kind = event.get("event")
        if kind not in REGISTER_EVENTS:
            raise ValueError(f"unknown register event {kind!r}")
        stamped.append({"v": RECORD_VERSION, **dict(event)})
    if not stamped:
        return path
    global _FOLD_MEMO
    _append_lines(path, stamped, durable=True)
    _FOLD_MEMO = None
    return path


@dataclass
class RegisterState:
    """The fold of the register's events."""

    path: str | None
    readable: bool
    events: int = 0
    malformed: int = 0
    roots: dict[str, dict[str, Any]] = field(default_factory=dict)
    programs: dict[str, dict[str, Any]] = field(default_factory=dict)

    def entry(self, root: str | None) -> dict[str, Any] | None:
        return self.roots.get(str(root)) if root else None

    def is_frozen(self, root: str | None) -> bool:
        entry = self.entry(root)
        return bool(entry and entry.get("status") == "frozen")


_FOLD_MEMO: tuple[tuple[str, int, int], RegisterState] | None = None


def _fold(state: RegisterState, event: Mapping[str, Any]) -> bool:
    kind = event.get("event")
    at = event.get("at")
    if kind in ("release", "release_revoked"):
        program = event.get("program")
        if not program:
            return False
        entry = state.programs.setdefault(str(program), {"program": str(program)})
        entry.update(
            released=kind == "release", at=at, by=event.get("by"),
            reason=event.get("reason"), event=kind,
        )
        return True
    root = event.get("root")
    if not root or kind not in REGISTER_EVENTS:
        return False
    entry = state.roots.setdefault(
        str(root), {"root": str(root), "status": "unregistered", "contested": False},
    )
    if kind in ("freeze", "adopt_hand_mark"):
        entry.update(
            status="frozen", frozen_at=at, by=event.get("by"), basis=event.get("basis"),
            basis_ref=event.get("basis_ref"), program_root=event.get("program_root"),
            node_count=event.get("node_count"), fingerprint=event.get("fingerprint"),
            ap_id=event.get("ap_id"), adopted=kind == "adopt_hand_mark",
            contested=False, contest=None,
        )
    elif kind == "reaffirm":
        entry.update(
            status="frozen", frozen_at=at, reaffirmed_at=at, reaffirmed_by=event.get("by"),
            fingerprint=event.get("fingerprint", entry.get("fingerprint")),
            node_count=event.get("node_count", entry.get("node_count")),
            contested=False, contest=None,
        )
    elif kind in ("refused", "changed_outside"):
        entry["contested"] = True
        entry["contest"] = {
            "event": kind, "at": at, "verb": event.get("verb"),
            "target": event.get("target"), "rule": event.get("rule"),
        }
        entry[f"{kind}_count"] = int(entry.get(f"{kind}_count") or 0) + 1
    elif kind in ("thaw", "hand_thaw"):
        entry.update(
            status="thawed", thawed_at=at, thawed_by=event.get("by"),
            thaw_reason=event.get("reason"), thaw_event=kind, contested=False, contest=None,
        )
    elif kind == "archived":
        entry.update(status="archived", archived_at=at, export=event.get("export"))
    return True


# @beacon[
#   id=freeze@read-register,
#   slice_labels=nexus-freeze,
#   kind=ast,
#   comment=Reads and folds the register (memoized on path, size and mtime): per root its status (frozen/thawed/archived/unregistered), time, by, basis, program root, fingerprint and contest; per program its release. Malformed lines are counted, never fatal; an unreadable file reports readable=False so callers keep pages (A-3).,
# ]
def read_register() -> RegisterState:
    """The register's state; ``readable=False`` when it cannot be read."""

    global _FOLD_MEMO
    path = register_path()
    if path is None:
        return RegisterState(path=None, readable=False)
    try:
        stat = path.stat()
    except FileNotFoundError:
        return RegisterState(path=str(path), readable=True)
    except OSError:
        return RegisterState(path=str(path), readable=False)
    key = (str(path), stat.st_size, stat.st_mtime_ns)
    memo = _FOLD_MEMO
    if memo is not None and memo[0] == key:
        return memo[1]
    try:
        with _FILE_LOCK:
            text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return RegisterState(path=str(path), readable=False)
    state = RegisterState(path=str(path), readable=True)
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            state.malformed += 1
            continue
        if not isinstance(event, dict) or not _fold(state, event):
            state.malformed += 1
            continue
        state.events += 1
    _FOLD_MEMO = (key, state)
    return state


# ---------------------------------------------------------------------------
# The journal (§5.1)
# ---------------------------------------------------------------------------


@dataclass
class _CallDetail:
    by: str | None = None
    detail: dict[str, Any] | None = None


_CALL_DETAIL: contextvars.ContextVar[_CallDetail | None] = contextvars.ContextVar(
    "freeze_call_detail", default=None,
)


@contextmanager
def call_detail(*, by: str | None, detail: Mapping[str, Any] | None = None) -> Iterator[None]:
    """The freeze-family call's own `by` and detail, carried to its journal line."""

    token = _CALL_DETAIL.set(_CallDetail(by=by or None, detail=dict(detail or {}) or None))
    try:
        yield
    finally:
        _CALL_DETAIL.reset(token)


def current_caller() -> dict[str, Any] | None:
    """The caller as the call itself supplies it (`by`, `_nexus` receipt), else None."""

    out: dict[str, Any] = {}
    detail = _CALL_DETAIL.get()
    if detail is not None and detail.by:
        out["by"] = detail.by
    try:
        from .invocations import current_invocation_id

        invocation = current_invocation_id()
    except Exception:  # noqa: BLE001
        invocation = None
    if invocation:
        out["invocation_id"] = invocation
    return out or None


# @beacon[
#   id=freeze@journal-append,
#   slice_labels=nexus-freeze,
#   kind=ast,
#   comment=§5.1 journal writer: one line, stamped with UTC time, appended to ‹archive folder›/state/activity-‹YYYY-MM›.jsonl; files are written once and never rewritten. Best effort by design: no folder or an I/O error is logged and the write it records is unaffected (T5).,
# ]
def journal_append(record: Mapping[str, Any]) -> None:
    """Append one journal line; never raises."""

    try:
        moment = utc_now()
        path = journal_path(moment)
        if path is None:
            return
        line = {"v": RECORD_VERSION, "t": iso(moment), **dict(record)}
        _append_lines(path, [line], durable=False)
    except Exception as exc:  # noqa: BLE001 - a journal gap only makes pages wait (T5)
        LOGGER.warning("freeze journal append failed: %s", exc)


def _journal_files(since: datetime | None) -> list[Path]:
    folder = state_dir()
    if folder is None or not folder.is_dir():
        return []
    pattern = re.compile(rf"^{re.escape(JOURNAL_PREFIX)}(\d{{4}})-(\d{{2}})\.jsonl$")
    files = []
    for path in folder.iterdir():
        match = pattern.match(path.name)
        if not match:
            continue
        if since is not None and (int(match.group(1)), int(match.group(2))) < (since.year, since.month):
            continue
        files.append(path)
    return sorted(files)


def parse_since(value: Any) -> datetime | None:
    """An ISO date or date-time (UTC unless it says otherwise); None for empty."""

    if value in (None, ""):
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"since must be an ISO date or date-time; got {value!r}") from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _line_in_program(line: Mapping[str, Any], program: str) -> bool:
    if line.get("target") == program or line.get("parent") == program:
        return True
    for key in ("ancestors", "parent_ancestors"):
        value = line.get(key)
        if isinstance(value, list) and program in value:
            return True
    return False


# @beacon[
#   id=freeze@read-activity,
#   slice_labels=nexus-freeze,
#   kind=ast,
#   comment=activity(program, since): the journal lines whose ancestry (before or after a move), target or parent includes the program root, oldest first, capped by limit with the newest kept. Facts only; which lines are work writes is the companion's (§5.2).,
# ]
def read_activity(program: str, *, since: datetime | None, limit: int) -> dict[str, Any]:
    lines: list[dict[str, Any]] = []
    malformed = 0
    files = _journal_files(since)
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            malformed += 1
            continue
        for raw in text.splitlines():
            if not raw.strip():
                continue
            try:
                line = json.loads(raw)
            except ValueError:
                malformed += 1
                continue
            if not isinstance(line, dict) or not _line_in_program(line, program):
                continue
            if since is not None:
                try:
                    moment = parse_since(line.get("t"))
                except ValueError:
                    malformed += 1
                    continue
                if moment is None or moment < since:
                    continue
            lines.append(line)
    lines.sort(key=lambda line: str(line.get("t") or ""))
    truncated = max(0, len(lines) - limit)
    if truncated:
        lines = lines[-limit:]
    return {
        "program": program,
        "since": iso(since) if since is not None else None,
        "journal": str(state_dir()) if state_dir() is not None else None,
        "files": [path.name for path in files],
        "count": len(lines),
        "truncated": truncated,
        "malformed": malformed,
        "lines": lines,
    }


# ---------------------------------------------------------------------------
# The refusal (§4.4)
# ---------------------------------------------------------------------------


class FrozenTargetError(RuntimeError):
    """A write refused by the frozen state; nothing was written.

    ``_mcp_exception_mapper`` turns it into the ``frozen_target`` envelope
    with ``extra`` = frozen_root, frozen_at, basis, by, program_root (§4.4)
    plus the target, the rule and every enclosing frozen root.  A §4.8
    refusal that involves no frozen material carries its rule's own code
    (``export_mismatch`` or ``pinned_target``) instead.
    """

    code = FROZEN_TARGET_CODE

    def __init__(self, message: str, extra: Mapping[str, Any], *, code: str = FROZEN_TARGET_CODE) -> None:
        super().__init__(message)
        self.extra = dict(extra)
        self.code = code


def _handle_of(uid: str | None, nodes_by_id: Mapping[str, Mapping[str, Any]]) -> str:
    if not uid:
        return "?"
    core = ap_core_of(nodes_by_id.get(uid))
    return f"[ap:{core}]" if core else str(uid)[:8]


def _display(uid: str | None, nodes_by_id: Mapping[str, Mapping[str, Any]]) -> str:
    if not uid:
        return "?"
    record = nodes_by_id.get(uid)
    title = name_base(record_name(record)) if record else ""
    core = ap_core_of(record)
    if core:
        title = re.sub(r"^\s*\[ap:[A-Za-z0-9]+\]\s*", "", title)
    if len(title) > 48:
        title = title[:47] + "…"
    handle = _handle_of(uid, nodes_by_id)
    short = str(uid)[:8]
    label = handle if handle == short else f"{handle} ({short})"
    return f"{label} '{title}'" if title else label


def _frozen_when(entry: Mapping[str, Any] | None, readable: bool) -> str:
    if entry is None or entry.get("status") != "frozen":
        if not readable:
            return "(the freeze register cannot be read)"
        return "(a mark not yet in the register: typed by hand, adopted at the next cache refresh)"
    stamp = str(entry.get("frozen_at") or "?")
    basis = entry.get("basis") or "no basis recorded"
    return f"{stamp[:16].replace('T', ' ')} UTC ({basis})"


def refusal_text(
    *, verb: str, rule: str, target: str | None, parent: str | None, frozen_root: str | None,
    nodes_by_id: Mapping[str, Mapping[str, Any]], entry: Mapping[str, Any] | None,
    readable: bool, settings: FreezeSettings, export: str | None = None, holds: bool = False,
    pins: Sequence[str] = (),
) -> str:
    """The §4.4 message: what is frozen, since when and why, that nothing was written,
    and what to do, readable cold by an agent of any model family.

    ``holds``: the frozen root lies strictly below the target (a delete of an
    ancestor), rather than enclosing it.  ``pins``: the pinned pages a §4.8
    delete found at or below its target.
    """

    target_text = _display(target, nodes_by_id)
    root_text = _display(frozen_root, nodes_by_id)
    root_handle = _handle_of(frozen_root, nodes_by_id)
    when = _frozen_when(entry, readable)
    advice = (
        "If this page is yours and its work continues, unfreeze it with a reason — "
        f"node(verb='unfreeze', params={{'handles': ['{root_handle}'], 'reason': '…'}}) — "
        "then write. Otherwise leave it and continue in a new page that cites it."
    )
    if rule == RULE_MARK:
        lead = (
            f"{verb}: #{settings.freeze_tag} and #{settings.pin_tag} are changed only by "
            "node.freeze, node.unfreeze, node.pin and node.unpin. Nothing was written."
        )
        if frozen_root:
            return f"{lead} {target_text} is inside the frozen page {root_text}, frozen {when}."
        return lead
    if rule == RULE_PARENT:
        where = f"{_display(parent, nodes_by_id)}, where this write would put a node,"
        if parent == frozen_root:
            return f"{verb}: {where} is the frozen page, frozen {when}. Nothing was written. " + advice
        return (
            f"{verb}: {where} is inside the frozen page {root_text}, frozen {when}. "
            "Nothing was written. " + advice
        )
    if rule == RULE_MOVE_INSIDE:
        return (
            f"{verb}: {target_text} is inside the frozen page {root_text}, frozen {when}, and is "
            "not itself a frozen root, so it cannot be moved out on its own. Nothing was written. "
            + advice
        )
    if rule == RULE_PINNED:
        shown = ", ".join(_display(pin, nodes_by_id) for pin in list(pins)[:5]) or "?"
        where = "is the pinned page" if list(pins) == [target] else f"holds the pinned page {shown}"
        return (
            f"{verb}: {target_text} {where}. A pinned page will still be written, so a delete "
            "naming verified_export never removes it. Nothing was deleted. If its work is over, "
            "node.unpin it with a reason, then delete again (a mark is not part of the fingerprint)."
        )
    if rule == RULE_EXPORT:
        lead = (
            f"{verb}: {target_text} holds frozen material (the frozen page {root_text}, frozen "
            f"{when}) and the export {export or '?'} does not match the live page"
            if frozen_root else
            f"{verb}: the export {export or '?'} does not match the live page {target_text}"
        )
        return (
            lead + ": its fingerprint differs (or the page is gone from the cache), so the page "
            "changed after the export. Nothing was deleted. Export it again, refresh the cache, "
            "then delete naming the new export."
        )
    if rule == RULE_DELETE and holds:
        return (
            f"{verb}: {target_text} holds the frozen page {root_text}, frozen {when}. A frozen "
            "page is deleted only by the archive step, which names its verified export "
            "(node.delete verified_export). Nothing was written. " + advice
        )
    if target == frozen_root:
        return f"{verb}: {target_text} is the frozen page, frozen {when}. Nothing was written. " + advice
    return (
        f"{verb}: {target_text} is inside the frozen page {root_text}, frozen {when}. "
        "Nothing was written. " + advice
    )


# @beacon[
#   id=freeze@refuse,
#   slice_labels=nexus-freeze,
#   kind=ast,
#   comment=Builds the §4.4 frozen_target refusal (frozen_root, frozen_at, basis, by, program_root, plus target, rule and every frozen root involved) and appends one `refused` register event per frozen root, so each becomes contested. A §4.8 refusal (rule export_mismatch or pinned_target) with no frozen root involved carries its rule as its code instead; pins found are listed in extra. Writes nothing to Workflowy; a register that cannot be written is logged, never fatal.,
# ]
def refuse(
    *, verb: str, rule: str, target: str | None, roots: Sequence[str],
    nodes_by_id: Mapping[str, Mapping[str, Any]], settings: FreezeSettings,
    parent: str | None = None, frozen_root: str | None = None, export: str | None = None,
    pins: Sequence[str] = (),
) -> FrozenTargetError:
    """The refusal for one write; its frozen roots become contested.

    The code is ``frozen_target`` whenever frozen material is involved (the
    §4.4 doctrine holds for every frozen page); a §4.8 refusal involving none
    carries its rule (``export_mismatch``, ``pinned_target``) as its code.
    """

    roots = [str(root) for root in roots]
    if frozen_root is None and roots:
        frozen_root = roots[-1]
    state = read_register()
    entry = state.entry(frozen_root)
    program_root = (entry or {}).get("program_root") or program_root_of(
        frozen_root or target or parent, nodes_by_id, settings,
    )
    holds = bool(
        rule in (RULE_DELETE, RULE_EXPORT) and frozen_root and target
        and frozen_root not in frozen_chain(target, nodes_by_id, settings)[0]
    )
    message = refusal_text(
        verb=verb, rule=rule, target=target, parent=parent, frozen_root=frozen_root,
        nodes_by_id=nodes_by_id, entry=entry, readable=state.readable, settings=settings,
        export=export, holds=holds, pins=pins,
    )
    extra = {
        "frozen_root": frozen_root,
        "frozen_at": (entry or {}).get("frozen_at") if state.is_frozen(frozen_root) else None,
        "basis": (entry or {}).get("basis") if state.is_frozen(frozen_root) else None,
        "by": (entry or {}).get("by") if state.is_frozen(frozen_root) else None,
        "program_root": program_root,
        "target": target,
        "parent": parent,
        "rule": rule,
        "frozen_roots": roots,
        "registered": state.is_frozen(frozen_root),
        "nothing_written": True,
    }
    if export is not None:
        extra["export"] = export
    if pins:
        extra["pins"] = [str(pin) for pin in pins]
    code = FROZEN_TARGET_CODE
    if not roots and rule in (RULE_EXPORT, RULE_PINNED):
        code = rule
    if roots and register_path() is not None:
        moment = iso(utc_now())
        caller = current_caller()
        try:
            append_register_events([
                {"event": "refused", "at": moment, "root": root, "verb": verb,
                 "target": target, "rule": rule, "caller": caller}
                for root in roots
            ])
        except Exception as exc:  # noqa: BLE001 - the refusal stands without its record
            LOGGER.warning("freeze register: refused event not written: %s", exc)
    return FrozenTargetError(message, extra, code=code)


# ---------------------------------------------------------------------------
# Authorizations: the freeze verbs' own mark writes, and §4.8 deletes
# ---------------------------------------------------------------------------

_MARK_AUTH: contextvars.ContextVar[frozenset[tuple[str, str]]] = contextvars.ContextVar(
    "freeze_mark_auth", default=frozenset(),
)


@contextmanager
def authorized_mark_change(node_id: str, tag: str) -> Iterator[None]:
    """Only the freeze and pin verbs change #frozen / #pinned (§4.3, last row)."""

    token = _MARK_AUTH.set(_MARK_AUTH.get() | {(str(node_id), _norm_tag(tag))})
    try:
        yield
    finally:
        _MARK_AUTH.reset(token)


@dataclass(frozen=True)
class DeleteAuthorization:
    """§4.8: a delete that names its verified export."""

    node_id: str
    export: str
    fingerprint: str
    node_count: int


_DELETE_AUTH: contextvars.ContextVar[DeleteAuthorization | None] = contextvars.ContextVar(
    "freeze_delete_auth", default=None,
)


@contextmanager
def authorized_delete(authorization: DeleteAuthorization) -> Iterator[None]:
    token = _DELETE_AUTH.set(authorization)
    try:
        yield
    finally:
        _DELETE_AUTH.reset(token)


def export_fingerprint(path: str, node_id: str) -> DeleteAuthorization:
    """Read and verify one archive written by node.export; fingerprint its subtree.

    The format authority (``node_archive.parse_archive``) verifies the file
    (count, hash, order). The archive must hold ``node_id``.
    """

    from .archive_store import _archive_nest
    from .node_archive import parse_archive

    data = Path(path).read_bytes()
    document = parse_archive(data, nest=_archive_nest)
    records = {str(record["id"]): record for record in document["nodes"]}
    if node_id not in records:
        raise ValueError(
            f"verified_export {path} does not hold node {node_id}; nothing was deleted"
        )
    result = subtree_fingerprint(node_id, records, raw_children_of(records))
    if result is None:  # unreachable: node_id is in records
        raise ValueError(f"verified_export {path}: cannot fingerprint {node_id}")
    return DeleteAuthorization(node_id=node_id, export=str(path), fingerprint=result[0], node_count=result[1])


# ---------------------------------------------------------------------------
# The §4.3 check at the seam (mutation_region_locks)
# ---------------------------------------------------------------------------

EDIT_LABELS = frozenset({
    "node.edit", "workflowy_edit_node", "node.update_emoji", "node.prepend_emoji",
    "node.append_emoji", "node.append_note", "node.prepend_note",
    "anchor.point.assign_id", "anchor.point.remove_id", "anchor.dock.update",
    "update_anchor", "anchor.point.touch:item",
})
TAG_LABELS = frozenset({"tag.add", "tag.remove", "tag.rename"})
COMPLETE_LABELS = frozenset({
    "workflowy_complete_node", "workflowy_uncomplete_node", "anchor.point.promote:recomplete",
})
CREATE_LABELS = frozenset({
    "node.etch", "node.etch:async", "anchor.dock.create", "anchor.point.capture",
    "create_anchor", "add_to_anchor",
})
MOVE_LABELS = frozenset({"node.move"})
DELETE_LABELS = frozenset({"node.delete"})
EXTRACT_LABELS = frozenset({"anchor.point.extract"})
PROMOTE_LABELS = frozenset({"anchor.point.promote:item"})


@dataclass
class JournalFrame:
    """One outermost seam hold: the facts its journal line will carry."""

    label: str
    verb: str
    kind: str
    target: str | None = None
    parent: str | None = None
    ancestors: list[str] = field(default_factory=list)
    parent_ancestors: list[str] | None = None
    caller: dict[str, Any] | None = None
    detail: dict[str, Any] | None = None
    writes_ok: int = 0
    archived: list[dict[str, Any]] = field(default_factory=list)
    delete_authorized: bool = False
    token: Any = None
    births: list[dict[str, Any]] = field(default_factory=list)
    created_roots: list[str] = field(default_factory=list)


RECORD_KIND_FIX = (
    "Pass record_kind, a word from config/record_kinds.toml in opencode-companion "
    "(for example socket, decision, note or human)."
)


def validate_birth_metadata(record_kind, refs) -> None:
    """Validate transport shape only, never membership in a kind catalog."""
    from .mcp_api_registry import OperationValidationError
    if record_kind is not None and (
        not isinstance(record_kind, str) or not re.fullmatch(r"[a-z][a-z0-9_]{1,31}", record_kind)
    ):
        raise OperationValidationError("invalid_parameter_value", "record_kind must match ^[a-z][a-z0-9_]{1,31}$.")
    if refs is not None and (
        not isinstance(refs, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in refs.items())
    ):
        raise OperationValidationError("invalid_parameter_type", "refs must be a JSON object of string values.")


def birth_policy_warnings(parent, records, nodes_by_id) -> list[str]:
    """Check missing arguments only inside the cached program ancestry."""
    from .ancestor_path import walk_ancestor_chain
    from .config import get_record_kind_policy
    from .mcp_api_registry import OperationValidationError
    chain = walk_ancestor_chain(str(parent), nodes_by_id)
    if not any("prog-root" in name_tags(record_name(row)) for row in chain):
        return []
    if not any(row.get("record_kind") is None and not row.get("derived_from") for row in records):
        return []
    if get_record_kind_policy() == "require":
        raise OperationValidationError("record_kind_required", RECORD_KIND_FIX)
    return ["Missing record_kind beneath #prog-root. " + RECORD_KIND_FIX]


def record_birth(node, name, record_kind=None, refs=None, *, derived_from=None, root=False) -> None:
    """Attach acknowledged create facts to the existing outermost journal frame."""
    frame = _JOURNAL_FRAME.get()
    if frame is None:
        return
    if root:
        frame.created_roots.append(str(node))
    core = ap_core_of({"name": name})
    if core or record_kind is not None:
        frame.births.append({"node": str(node), "ap": f"[ap:{core.upper()}]" if core else None,
                             "record_kind": record_kind, "refs": refs, "derived_from": derived_from})


_JOURNAL_FRAME: contextvars.ContextVar[JournalFrame | None] = contextvars.ContextVar(
    "freeze_journal_frame", default=None,
)


def _region_keys(regions: Iterable[Any]) -> tuple[list[str], list[str], list[str]]:
    exact, child_sets, subtrees = [], [], []
    for region in regions:
        kind = getattr(region, "kind", None)
        if kind == "exact_node":
            exact.append(str(region.node_uuid))
        elif kind == "child_set" and isinstance(region.parent_uuid, str):
            child_sets.append(str(region.parent_uuid))
        elif kind == "subtree":
            subtrees.append(str(region.root_uuid))
    return exact, child_sets, subtrees


def _label_kind(label: str) -> str:
    if label in EDIT_LABELS:
        return "edit"
    if label in TAG_LABELS:
        return "tags"
    if label in COMPLETE_LABELS:
        return "complete"
    if label in CREATE_LABELS:
        return "create"
    if label in MOVE_LABELS:
        return "move"
    if label in DELETE_LABELS:
        return "delete"
    if label in EXTRACT_LABELS:
        return "extract"
    if label in PROMOTE_LABELS:
        return "promote"
    if label.endswith(":fresh-root"):
        return "fresh"
    return "other"


def _move_destination(node_id: str, child_sets: list[str], nodes_by_id) -> str | None:
    old_parent = record_parent(nodes_by_id.get(node_id))
    others = [key for key in child_sets if key != old_parent]
    if others:
        return others[0]
    return old_parent if old_parent in child_sets else None


def _frozen_within(node_id: str, nodes_by_id, settings: FreezeSettings, view: Any) -> list[str]:
    """Frozen roots at or below ``node_id``: a walk of the subtree when the view's
    topology index is already installed (never built here), else the mark scan."""

    topology = None
    if view is not None:
        try:
            from .cache_index import TOPOLOGY, installed_facts

            topology = installed_facts(view, TOPOLOGY)
        except Exception:  # noqa: BLE001 - fall back to the memoized mark scan
            topology = None
    if topology is None:
        return marked_within(node_id, nodes_by_id, marked_nodes(nodes_by_id, settings, view=view))
    found: list[str] = []
    stack, seen = [str(node_id)], set()
    while stack:
        uid = stack.pop()
        if uid in seen:
            continue
        seen.add(uid)
        if marks_of(nodes_by_id.get(uid), settings)[0]:
            found.append(uid)
        stack.extend(str(child) for child in (topology.raw_children.get(uid) or ()))
    return sorted(found)


# @beacon[
#   id=freeze@delete-check,
#   slice_labels=nexus-freeze,node-ops,
#   kind=ast,
#   comment=The one delete check, at the seam and the backstop (§4.3 delete row, §4.8). A delete naming verified_export is checked unconditionally, frozen material or not: a #pinned node at or below the target refuses it (pinned_target), then the export's §4.7 fingerprint must equal the live subtree's (export_mismatch); the code is frozen_target whenever frozen roots are involved. Without verified_export, frozen material refuses (delete_frozen). This is what system.ping's node.delete.verified_export capability declares.,
# ]
def _delete_check(
    *, verb: str, node_id: str, nodes_by_id, settings: FreezeSettings, view: Any,
) -> tuple[list[str], DeleteAuthorization | None]:
    """§4.3 delete row and §4.8: returns the frozen roots the delete removes and the
    authorization that admits it; raises when the delete is refused.

    A delete naming its verified export is checked whether or not any frozen
    page remains (``VERIFIED_EXPORT_CAPABILITY``): pins first, then the
    fingerprint; neither depends on the frozen marks.
    """

    _ids, enclosing = frozen_chain(node_id, nodes_by_id, settings)
    within = _frozen_within(node_id, nodes_by_id, settings, view)
    involved = list(dict.fromkeys([*enclosing, *within]))
    named = enclosing[-1] if enclosing else (within[0] if within else None)
    authorization = _DELETE_AUTH.get()
    if authorization is not None and authorization.node_id == node_id:
        pins = marked_within(node_id, nodes_by_id, marked_nodes(nodes_by_id, settings, view=view), pinned=True)
        if pins:
            raise refuse(
                verb=verb, rule=RULE_PINNED, target=node_id, roots=involved,
                nodes_by_id=nodes_by_id, settings=settings, frozen_root=named,
                export=authorization.export, pins=pins,
            )
        raw_children = view_raw_children(view) if view is not None else None
        live = subtree_fingerprint(node_id, nodes_by_id, raw_children)
        if live is None or live[0] != authorization.fingerprint:
            raise refuse(
                verb=verb, rule=RULE_EXPORT, target=node_id, roots=involved,
                nodes_by_id=nodes_by_id, settings=settings, frozen_root=named,
                export=authorization.export,
            )
        return involved, authorization
    if involved:
        raise refuse(
            verb=verb, rule=RULE_DELETE, target=node_id, roots=involved,
            nodes_by_id=nodes_by_id, settings=settings, frozen_root=named,
        )
    return [], None


# @beacon[
#   id=freeze@seam-admit,
#   slice_labels=nexus-freeze,mutation-serialization,
#   kind=ast,
#   comment=Check existing frozen-state rules on the admitted regions and cached proof view; the outermost hold opens the journal frame. Extract keeps source ancestry and separately carries its already-read landing-parent ancestry for birth program recovery; other edit create move delete tag and completion rules are unchanged.,
# ]
def seam_admit(*, label: str, verb: str | None, regions: Iterable[Any], snapshot: Any, outermost: bool) -> JournalFrame | None:
    """Check one admission; open the journal frame for an outermost hold."""

    nodes_by_id = getattr(snapshot, "nodes_by_id", None)
    if nodes_by_id is None:
        return None
    view = getattr(snapshot, "view", None)
    settings = freeze_settings()
    verb = verb or label
    kind = _label_kind(label)
    exact, child_sets, subtrees = _region_keys(regions)
    frame = JournalFrame(label=label, verb=verb, kind=kind, caller=current_caller())
    detail = _CALL_DETAIL.get()
    if detail is not None and detail.detail:
        frame.detail = dict(detail.detail)
    try:
        if kind in ("edit", "tags", "complete"):
            target = exact[0] if exact else None
            frame.target = target
            frame.ancestors, roots = frozen_chain(target, nodes_by_id, settings)
            if kind == "edit" and roots:
                raise refuse(verb=verb, rule=RULE_TARGET, target=target, roots=roots,
                             nodes_by_id=nodes_by_id, settings=settings)
        elif kind == "create":
            parent = child_sets[0] if child_sets else None
            frame.parent = parent
            frame.ancestors, roots = frozen_chain(parent, nodes_by_id, settings)
            if roots:
                raise refuse(verb=verb, rule=RULE_PARENT, target=None, parent=parent,
                             roots=roots, nodes_by_id=nodes_by_id, settings=settings)
        elif kind == "extract":
            source = exact[0] if exact else None
            parent = child_sets[0] if child_sets else None
            frame.target, frame.parent = source, parent
            frame.ancestors, roots = frozen_chain(source, nodes_by_id, settings)
            if roots:
                raise refuse(verb=verb, rule=RULE_TARGET, target=source, roots=roots,
                             nodes_by_id=nodes_by_id, settings=settings)
            _parent_ids, parent_roots = frozen_chain(parent, nodes_by_id, settings)
            frame.parent_ancestors = _parent_ids
            if parent_roots:
                raise refuse(verb=verb, rule=RULE_PARENT, target=source, parent=parent,
                             roots=parent_roots, nodes_by_id=nodes_by_id, settings=settings)
        elif kind in ("move", "promote"):
            node_id = exact[0] if exact else None
            if node_id is None:  # promote's derivative mode: creates beneath the destination
                parent = child_sets[0] if child_sets else None
                frame.kind, frame.parent = "create", parent
                frame.ancestors, roots = frozen_chain(parent, nodes_by_id, settings)
                if roots:
                    raise refuse(verb=verb, rule=RULE_PARENT, target=None, parent=parent,
                                 roots=roots, nodes_by_id=nodes_by_id, settings=settings)
            else:
                destination = _move_destination(node_id, child_sets, nodes_by_id)
                frame.kind, frame.target, frame.parent = "move", node_id, destination
                frame.ancestors, roots = frozen_chain(node_id, nodes_by_id, settings)
                frame.parent_ancestors, dest_roots = frozen_chain(destination, nodes_by_id, settings)
                if dest_roots:
                    raise refuse(verb=verb, rule=RULE_PARENT, target=node_id, parent=destination,
                                 roots=dest_roots, nodes_by_id=nodes_by_id, settings=settings)
                if kind == "promote" and roots:
                    # promote writes its trail line into the moved node's note.
                    raise refuse(verb=verb, rule=RULE_TARGET, target=node_id, roots=roots,
                                 nodes_by_id=nodes_by_id, settings=settings)
                if roots and roots[-1] != node_id:
                    raise refuse(verb=verb, rule=RULE_MOVE_INSIDE, target=node_id, roots=roots,
                                 nodes_by_id=nodes_by_id, settings=settings)
        elif kind == "delete":
            node_id = subtrees[0] if subtrees else None
            frame.target = node_id
            frame.ancestors, _roots = frozen_chain(node_id, nodes_by_id, settings)
            if node_id is not None:
                involved, authorization = _delete_check(
                    verb=verb, node_id=node_id, nodes_by_id=nodes_by_id, settings=settings, view=view,
                )
                if authorization is not None:
                    frame.delete_authorized = True
                    frame.archived = [
                        {"root": root, "export": authorization.export,
                         "fingerprint": authorization.fingerprint}
                        for root in involved
                    ]
        else:
            frame.target = (exact or subtrees or [None])[0]
            frame.parent = child_sets[0] if child_sets else None
            frame.ancestors, _roots = frozen_chain(frame.target or frame.parent, nodes_by_id, settings)
    except FrozenTargetError as exc:
        if outermost:
            _journal_refusal(frame, exc)
        raise
    if not outermost:
        return None
    frame.token = _JOURNAL_FRAME.set(frame)
    return frame


def _journal_refusal(frame: JournalFrame, exc: FrozenTargetError) -> None:
    line = _frame_line(frame, outcome="refused", tags=None)
    line["frozen_root"] = exc.extra.get("frozen_root")
    line["frozen_roots"] = exc.extra.get("frozen_roots")
    line["rule"] = exc.extra.get("rule")
    journal_append(line)


# @beacon[
#   id=freeze@frame_line,
#   slice_labels=nexus-freeze,
#   kind=ast,
#   comment=Serialize existing write facts with ordered accepted births; a single-root create fills its null target. Extract retains its source target and ancestry while parent_ancestors carries the destination chain.,
# ]
def _frame_line(frame: JournalFrame, *, outcome: str, tags: list[str] | None) -> dict[str, Any]:
    line: dict[str, Any] = {
        "verb": frame.verb,
        "seam": frame.label,
        "kind": frame.kind,
        "outcome": outcome,
        "target": frame.target,
        "parent": frame.parent,
        "ancestors": list(frame.ancestors),
        "tags": tags,
        "caller": frame.caller,
    }
    if frame.kind in ("move", "extract"):
        line["parent_ancestors"] = list(frame.parent_ancestors or [])
    if frame.detail:
        line["detail"] = frame.detail
    if outcome == "accepted" and (frame.kind in ("create", "extract") or frame.label == "anchor.point.assign_id"):
        line["births"] = list(frame.births)
        if frame.kind == "create" and len(frame.created_roots) == 1:
            line["target"] = frame.created_roots[0]
    return line


def refusal_in(exc: BaseException | None) -> FrozenTargetError | None:
    seen = 0
    while exc is not None and seen < 8:
        if isinstance(exc, FrozenTargetError):
            return exc
        exc = exc.__cause__ or exc.__context__
        seen += 1
    return None


# @beacon[
#   id=freeze@seam-exit,
#   slice_labels=nexus-freeze,mutation-serialization,
#   kind=ast,
#   comment=Close the outermost seam with one journal outcome and its acknowledged births; retain target parent ancestry move ancestry tags caller and freeze detail. A landed authorized delete still appends one archived event per frozen root removed. Journaling never fails a write.,
# ]
def seam_exit(frame: JournalFrame | None, exc: BaseException | None, *, publisher: Any = None) -> None:
    """Journal one outermost hold's outcome and acknowledged births; never raises."""

    if frame is None:
        return
    try:
        if frame.token is not None:
            try:
                _JOURNAL_FRAME.reset(frame.token)
            except ValueError:
                _JOURNAL_FRAME.set(None)
        refusal = refusal_in(exc)
        if refusal is not None and frame.writes_ok == 0:
            _journal_refusal(frame, refusal)
            return
        if getattr(exc, "code", None) in ("record_kind_required", "duplicate_ap_id") and frame.writes_ok == 0:
            line = _frame_line(frame, outcome="refused", tags=None)
            line["rule"] = exc.code
            journal_append(line)
            return
        if exc is not None and frame.writes_ok == 0:
            outcome = "failed"
        elif frame.writes_ok == 0:
            outcome = "noop"
        else:
            outcome = "accepted"
        tags = None
        if frame.kind != "delete" and frame.target and publisher is not None:
            try:
                record = publisher.capture().nodes_by_id.get(frame.target)
            except Exception:  # noqa: BLE001
                record = None
            if record is not None:
                tags = list(name_tags(record_name(record)))
        line = _frame_line(frame, outcome=outcome, tags=tags)
        if exc is not None:
            line["error"] = type(exc).__name__
        journal_append(line)
        if outcome == "accepted" and frame.delete_authorized and frame.archived:
            moment = iso(utc_now())
            try:
                append_register_events([
                    {"event": "archived", "at": moment, **item} for item in frame.archived
                ])
            except Exception as error:  # noqa: BLE001
                LOGGER.warning("freeze register: archived events not written: %s", error)
    except Exception as error:  # noqa: BLE001 - journaling never fails a write
        LOGGER.warning("freeze seam exit failed: %s", error)


# ---------------------------------------------------------------------------
# The backstop at the sole mutating HTTP send
# ---------------------------------------------------------------------------


def parse_http_write(method: str, url: str, payload: Any, write_parent: str | None = None) -> dict[str, Any] | None:
    """What one Workflowy write does, from its method, URL and body."""

    verb = str(method or "").upper()
    path = urlsplit(str(url)).path if "://" in str(url) else str(url)
    parts = [part for part in path.split("/") if part]
    body = payload if isinstance(payload, Mapping) else {}
    if "nodes" in parts:
        index = len(parts) - 1 - parts[::-1].index("nodes")
        rest = parts[index + 1:]
        if verb == "POST" and not rest:
            parent = body.get("parent_id")
            return {"kind": "create", "node": None, "parent": str(parent) if parent else None,
                    "name": body.get("name")}
        if verb == "POST" and len(rest) == 1:
            return {"kind": "update", "node": rest[0], "name": body.get("name"),
                    "note": body.get("note"), "has_name": "name" in body, "has_note": "note" in body}
        if verb == "DELETE" and len(rest) == 1:
            return {"kind": "delete", "node": rest[0]}
        if verb == "POST" and len(rest) == 2 and rest[1] in ("complete", "uncomplete"):
            return {"kind": "complete", "node": rest[0]}
        if verb == "POST" and len(rest) == 2 and rest[1] == "move":
            parent = body.get("parent_id")
            return {"kind": "move", "node": rest[0], "parent": str(parent) if parent else None}
        return None
    if write_parent and verb == "POST":
        return {"kind": "create", "node": None, "parent": str(write_parent), "name": None}
    return None


def _backstop_nodes(client: Any) -> tuple[Mapping[str, Mapping[str, Any]] | None, Any]:
    """The running operation's adopted cache view (every write runs inside one)."""

    from .coherence.operation_cache import current_operation_cache

    snapshot = current_operation_cache(required=False)
    if snapshot is None:
        return None, None
    return snapshot.nodes_by_id, snapshot.view


# @beacon[
#   id=freeze@backstop-before-send,
#   slice_labels=nexus-freeze,ra-carto-jobs,
#   kind=ast,
#   comment=The backstop at _send_workflowy_write, beside archive_write_guard: classifies the HTTP write (create, update, delete, complete, move) and applies §4.3 from the running operation's cache view, so writes outside the verb registries are covered. An update's mark change is seen by comparing the new name's trailing tags with the cached name's; on a frozen page only the base name and the note are compared, so other tags pass. Completion always passes.,
# ]
def backstop_before_send(
    client: Any, method: str, url: str, payload: Any, *, operation: str,
    write_parent: str | None = None,
) -> dict[str, Any] | None:
    """Refuse a write §4.3 forbids, before it is sent; return its facts."""

    facts = parse_http_write(method, url, payload, write_parent)
    if facts is None:
        return None
    nodes_by_id, view = _backstop_nodes(client)
    if nodes_by_id is None:
        return facts
    settings = freeze_settings()
    frame = _JOURNAL_FRAME.get()
    verb = frame.verb if frame is not None else operation
    kind = facts["kind"]
    try:
        if kind == "create":
            facts["ancestors"], roots = frozen_chain(facts["parent"], nodes_by_id, settings)
            if roots:
                raise refuse(verb=verb, rule=RULE_PARENT, target=None, parent=facts["parent"],
                             roots=roots, nodes_by_id=nodes_by_id, settings=settings)
        elif kind == "update":
            node_id = str(facts["node"])
            cached = nodes_by_id.get(node_id)
            facts["ancestors"], roots = frozen_chain(node_id, nodes_by_id, settings)
            if cached is not None:
                authorized = False
                if facts["has_name"] and facts["name"] is not None:
                    old_tags = name_tags(record_name(cached))
                    new_tags = name_tags(str(facts["name"]))
                    changed = {
                        tag for tag in (settings.freeze_tag, settings.pin_tag)
                        if (tag in old_tags) != (tag in new_tags)
                    }
                    if changed:
                        allowed = _MARK_AUTH.get()
                        if not all((node_id, tag) in allowed for tag in changed):
                            raise refuse(verb=verb, rule=RULE_MARK, target=node_id, roots=roots,
                                         nodes_by_id=nodes_by_id, settings=settings)
                        authorized = True
                if roots and not authorized:
                    if facts["has_name"] and facts["name"] is not None and (
                        name_base(str(facts["name"])) != name_base(record_name(cached))
                    ):
                        raise refuse(verb=verb, rule=RULE_TARGET, target=node_id, roots=roots,
                                     nodes_by_id=nodes_by_id, settings=settings)
                    if facts["has_note"] and _note_text(facts["note"]) != _note_text(record_note(cached)):
                        raise refuse(verb=verb, rule=RULE_TARGET, target=node_id, roots=roots,
                                     nodes_by_id=nodes_by_id, settings=settings)
        elif kind == "move":
            node_id = str(facts["node"])
            facts["ancestors"], roots = frozen_chain(node_id, nodes_by_id, settings)
            facts["parent_ancestors"], dest_roots = frozen_chain(facts["parent"], nodes_by_id, settings)
            if dest_roots:
                raise refuse(verb=verb, rule=RULE_PARENT, target=node_id, parent=facts["parent"],
                             roots=dest_roots, nodes_by_id=nodes_by_id, settings=settings)
            if roots and roots[-1] != node_id:
                raise refuse(verb=verb, rule=RULE_MOVE_INSIDE, target=node_id, roots=roots,
                             nodes_by_id=nodes_by_id, settings=settings)
        elif kind == "delete":
            node_id = str(facts["node"])
            facts["ancestors"], _roots = frozen_chain(node_id, nodes_by_id, settings)
            if not (frame is not None and frame.delete_authorized and frame.target == node_id):
                _delete_check(verb=verb, node_id=node_id, nodes_by_id=nodes_by_id,
                              settings=settings, view=view)
        elif kind == "complete":
            facts["ancestors"], _roots = frozen_chain(str(facts["node"]), nodes_by_id, settings)
    except FrozenTargetError as exc:
        if frame is None:
            journal_append({
                "verb": operation, "seam": None, "kind": kind, "outcome": "refused",
                "target": facts.get("node"), "parent": facts.get("parent"),
                "ancestors": facts.get("ancestors") or [], "tags": None,
                "caller": current_caller(), "frozen_root": exc.extra.get("frozen_root"),
                "frozen_roots": exc.extra.get("frozen_roots"), "rule": exc.extra.get("rule"),
            })
        raise
    facts["operation"] = operation
    return facts


def backstop_after_send(facts: dict[str, Any] | None, *, ok: bool, client: Any = None) -> None:
    """Record one sent write: into the open seam frame, or as its own journal line."""

    if facts is None or not ok:
        return
    try:
        frame = _JOURNAL_FRAME.get()
        if frame is not None:
            frame.writes_ok += 1
            return
        tags = None
        if facts.get("kind") == "update" and facts.get("has_name") and facts.get("name") is not None:
            tags = list(name_tags(str(facts["name"])))
        line = {
            "verb": facts.get("operation"), "seam": None, "kind": facts.get("kind"),
            "outcome": "accepted", "target": facts.get("node"), "parent": facts.get("parent"),
            "ancestors": facts.get("ancestors") or [], "tags": tags, "caller": current_caller(),
        }
        if facts.get("kind") == "move":
            line["parent_ancestors"] = facts.get("parent_ancestors") or []
        journal_append(line)
    except Exception as error:  # noqa: BLE001
        LOGGER.warning("freeze backstop journal failed: %s", error)


# ---------------------------------------------------------------------------
# §4.6 reconciliation after each full refresh
# ---------------------------------------------------------------------------


def _freeze_record(
    root: str, nodes_by_id, settings: FreezeSettings, raw_children,
) -> dict[str, Any]:
    result = subtree_fingerprint(root, nodes_by_id, raw_children)
    fingerprint, count = result if result is not None else (None, None)
    return {
        "root": root,
        "ap_id": ap_core_of(nodes_by_id.get(root)),
        "program_root": program_root_of(root, nodes_by_id, settings),
        "node_count": count,
        "fingerprint": fingerprint,
    }


# @beacon[
#   id=freeze@reconcile-after-refresh,
#   slice_labels=nexus-freeze,ra-workflowy-cache,
#   kind=ast,
#   comment=§4.6 after each full refresh (the only way hand-typed marks reach the cache): a #frozen the register does not hold as frozen is adopted with the time first seen (adopt_hand_mark, basis hand_mark), and a registered root whose mark is gone is thawed (hand_thaw). A lost register therefore re-adopts every marked root. No folder or an unreadable register skips it; never fails a refresh.,
# ]
async def reconcile_after_refresh(view: Any) -> dict[str, Any] | None:
    """Reconcile the register with the marks of a freshly published view."""

    if register_path() is None or view is None:
        return None
    state = read_register()
    if not state.readable:
        LOGGER.warning("freeze reconciliation skipped: the register cannot be read")
        return {"skipped": "register_unreadable"}
    settings = freeze_settings()
    nodes_by_id = view.nodes_by_id
    marked = marked_nodes(nodes_by_id, settings, view=view)
    frozen_now = sorted(uid for uid, (frozen, _pinned) in marked.items() if frozen)
    moment = iso(utc_now())
    events: list[dict[str, Any]] = []
    raw_children = None
    adopted = [uid for uid in frozen_now if not state.is_frozen(uid)]
    if adopted:
        raw_children = await view_raw_children_async(view)
    for uid in adopted:
        events.append({
            "event": "adopt_hand_mark", "at": moment, "by": None, "basis": "hand_mark",
            "basis_ref": None, **_freeze_record(uid, nodes_by_id, settings, raw_children),
        })
    marked_set = set(frozen_now)
    thawed = sorted(
        root for root, entry in state.roots.items()
        if entry.get("status") == "frozen" and root in nodes_by_id and root not in marked_set
    )
    for root in thawed:
        events.append({"event": "hand_thaw", "at": moment, "root": root})
    if events:
        append_register_events(events)
    return {"adopted": adopted, "thawed": thawed}


# ---------------------------------------------------------------------------
# The freeze-family verbs (node.freeze, node.unfreeze, ...), handles resolved
# by the server; each item is (handle, uuid or None, resolution error or None).
# ---------------------------------------------------------------------------

Item = tuple[str, "str | None", "str | None"]


def _operation_view():
    from .coherence.operation_cache import current_operation_cache

    snapshot = current_operation_cache(required=True)
    return snapshot.view, snapshot.nodes_by_id


def _refused(handle: str, root: str | None, reason: str, detail: str, **extra: Any) -> dict[str, Any]:
    return {"handle": handle, "root": root, "reason": reason, "detail": detail, **extra}


# @beacon[
#   id=freeze@freeze-nodes,
#   slice_labels=nexus-freeze,node-ops,
#   kind=ast,
#   comment=node.freeze (§4.1, §7.1): retains excluded-target and pin refusals, adds the freeze mark under mark authorization, then registers the §4.7 fingerprint from the operation's post-mark view so the tag write's observed final title and note replace a stale pre-rename record. Changes no content, position, order or identity.,
# ]
async def freeze_nodes(client: Any, items: Sequence[Item], *, basis: str, basis_ref: str | None, by: str | None) -> dict[str, Any]:
    """Mark eligible roots and register their post-mark operation-view content.

    The tag primitive reads the live root and publishes its observed update.
    Reacquire this task's view afterwards, not the immutable pre-mark map:
    an earlier rename response may have omitted name while its note landed.
    The fingerprint definition and all existing freeze refusals are unchanged.
    """
    settings = freeze_settings()
    view, nodes_by_id = _operation_view()
    marked = marked_nodes(nodes_by_id, settings, view=view)
    state = read_register()
    frozen: list[dict[str, Any]] = []
    refused: list[dict[str, Any]] = []
    from .client.api_client_nexus import _classify_node_map_state

    for handle, uid, error in items:
        if uid is None:
            refused.append(_refused(handle, None, "not_found", error or "unresolved handle"))
            continue
        record = nodes_by_id.get(uid)
        if record is None:
            refused.append(_refused(handle, uid, "not_in_cache",
                                    "the node is not in the cache; refresh it (system.cache.refresh) and retry"))
            continue
        tags = name_tags(record_name(record))
        refused_tags = [tag for tag in tags if tag in settings.freeze_refuse_tags]
        if refused_tags:
            refused.append(_refused(handle, uid, "refused_tag",
                                    f"a node tagged #{refused_tags[0]} is never frozen (freeze_refuse_tags)"))
            continue
        map_state = str((_classify_node_map_state(uid, nodes_by_id) or {}).get("state") or "unmapped")
        if map_state != "unmapped":
            refused.append(_refused(handle, uid, "mapped",
                                    f"a Cartographer-mapped node ({map_state}) is never frozen: disk is its truth"))
            continue
        pins = marked_within(uid, nodes_by_id, marked, pinned=True)
        if pins:
            refused.append(_refused(handle, uid, "pinned",
                                    "a pin beats a freeze: the subtree holds the pinned page "
                                    + ", ".join(_display(pin, nodes_by_id) for pin in pins[:5]),
                                    pins=pins))
            continue
        if register_path() is None:
            refused.append(_refused(handle, uid, "no_archive_folder",
                                    "no archive folder is configured, so the freeze cannot be registered"))
            continue
        already_marked = settings.freeze_tag in tags
        if already_marked and state.is_frozen(uid):
            entry = state.entry(uid) or {}
            frozen.append({"handle": handle, "root": uid, "already": True,
                           "frozen_at": entry.get("frozen_at"), "basis": entry.get("basis")})
            continue
        if not already_marked:
            try:
                with call_detail(by=by, detail={"basis": basis, "basis_ref": basis_ref}):
                    with authorized_mark_change(uid, settings.freeze_tag):
                        await client.workflowy_add_tag(uid, settings.freeze_tag)
            except FrozenTargetError:
                raise
            except Exception as exc:  # noqa: BLE001 - reported per item
                refused.append(_refused(handle, uid, "write_failed", f"{type(exc).__name__}: {exc}"))
                continue
        view, nodes_by_id = _operation_view()
        raw_children = await view_raw_children_async(view)
        record_fields = _freeze_record(uid, nodes_by_id, settings, raw_children)
        moment = iso(utc_now())
        try:
            append_register_events([{
                "event": "freeze", "at": moment, "by": by, "basis": basis,
                "basis_ref": basis_ref, **record_fields,
            }])
            registered = True
        except Exception as exc:  # noqa: BLE001 - the mark stands; reconciliation adopts it
            LOGGER.warning("freeze register: freeze event not written: %s", exc)
            registered = False
        frozen.append({"handle": handle, "already": already_marked, "frozen_at": moment,
                       "registered": registered, **record_fields})
    return {
        "success": not refused,
        "frozen": frozen,
        "refused": refused,
        "register": str(register_path()) if register_path() else None,
    }


# @beacon[
#   id=freeze@unfreeze-nodes,
#   slice_labels=nexus-freeze,node-ops,
#   kind=ast,
#   comment=node.unfreeze (§4.5): removes the freeze mark through the tag primitive under the mark authorization and appends `thaw` with reason and by. Works with no archive folder (the mark is the escape hatch; the thaw is then reported unregistered). A node only inside a frozen page is not a root: the answer names its enclosing frozen roots.,
# ]
async def unfreeze_nodes(client: Any, items: Sequence[Item], *, reason: str, by: str | None) -> dict[str, Any]:
    settings = freeze_settings()
    _view, nodes_by_id = _operation_view()
    state = read_register()
    thawed: list[dict[str, Any]] = []
    refused: list[dict[str, Any]] = []
    for handle, uid, error in items:
        if uid is None:
            refused.append(_refused(handle, None, "not_found", error or "unresolved handle"))
            continue
        record = nodes_by_id.get(uid)
        marked = bool(record) and settings.freeze_tag in name_tags(record_name(record))
        if not marked and not state.is_frozen(uid):
            _ids, roots = frozen_chain(uid, nodes_by_id, settings)
            refused.append(_refused(
                handle, uid, "not_frozen_root",
                "this node carries no freeze mark"
                + (": it is inside the frozen page " + ", ".join(_display(r, nodes_by_id) for r in roots)
                   + "; unfreeze that root instead" if roots else ""),
                frozen_roots=roots,
            ))
            continue
        if marked:
            try:
                with call_detail(by=by, detail={"reason": reason}):
                    with authorized_mark_change(uid, settings.freeze_tag):
                        await client.workflowy_remove_tag(uid, settings.freeze_tag)
            except FrozenTargetError:
                raise
            except Exception as exc:  # noqa: BLE001
                refused.append(_refused(handle, uid, "write_failed", f"{type(exc).__name__}: {exc}"))
                continue
        moment = iso(utc_now())
        registered = False
        if register_path() is not None:
            try:
                append_register_events([{"event": "thaw", "at": moment, "root": uid,
                                         "by": by, "reason": reason}])
                registered = True
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("freeze register: thaw event not written: %s", exc)
        thawed.append({"handle": handle, "root": uid, "mark_removed": marked,
                       "thawed_at": moment, "registered": registered})
    return {"success": not refused, "thawed": thawed, "refused": refused,
            "register": str(register_path()) if register_path() else None}


async def pin_nodes(client: Any, items: Sequence[Item], *, pin: bool, reason: str, by: str | None) -> dict[str, Any]:
    """node.pin / node.unpin (§8.1): the pin mark through the tag primitive."""

    settings = freeze_settings()
    _view, nodes_by_id = _operation_view()
    done: list[dict[str, Any]] = []
    refused: list[dict[str, Any]] = []
    for handle, uid, error in items:
        if uid is None:
            refused.append(_refused(handle, None, "not_found", error or "unresolved handle"))
            continue
        record = nodes_by_id.get(uid)
        has_pin = bool(record) and settings.pin_tag in name_tags(record_name(record))
        if has_pin == pin:
            done.append({"handle": handle, "node": uid, "already": True})
            continue
        try:
            with call_detail(by=by, detail={"reason": reason}):
                with authorized_mark_change(uid, settings.pin_tag):
                    if pin:
                        await client.workflowy_add_tag(uid, settings.pin_tag)
                    else:
                        await client.workflowy_remove_tag(uid, settings.pin_tag)
        except FrozenTargetError:
            raise
        except Exception as exc:  # noqa: BLE001
            refused.append(_refused(handle, uid, "write_failed", f"{type(exc).__name__}: {exc}"))
            continue
        done.append({"handle": handle, "node": uid, "already": False})
    key = "pinned" if pin else "unpinned"
    return {"success": not refused, key: done, "refused": refused}


def _require_register() -> RegisterState:
    if register_path() is None:
        raise RegisterUnavailable(
            "No archive folder is configured, so the freeze register cannot be written."
        )
    state = read_register()
    if not state.readable:
        raise RegisterUnavailable(f"The freeze register {state.path} cannot be read.")
    return state


# @beacon[
#   id=freeze@reaffirm-nodes,
#   slice_labels=nexus-freeze,
#   kind=ast,
#   comment=node.freeze.reaffirm (§4.5): keeps the mark, clears the contest and restarts the root's time with a fresh fingerprint (`reaffirm` event). Requires the mark on the page and a readable register.,
# ]
async def reaffirm_nodes(items: Sequence[Item], *, reason: str | None, by: str | None) -> dict[str, Any]:
    _require_register()
    settings = freeze_settings()
    view, nodes_by_id = _operation_view()
    raw_children = await view_raw_children_async(view)
    done: list[dict[str, Any]] = []
    refused: list[dict[str, Any]] = []
    for handle, uid, error in items:
        if uid is None:
            refused.append(_refused(handle, None, "not_found", error or "unresolved handle"))
            continue
        record = nodes_by_id.get(uid)
        if not record or settings.freeze_tag not in name_tags(record_name(record)):
            refused.append(_refused(handle, uid, "not_frozen_root", "the node carries no freeze mark"))
            continue
        fields = _freeze_record(uid, nodes_by_id, settings, raw_children)
        moment = iso(utc_now())
        append_register_events([{
            "event": "reaffirm", "at": moment, "root": uid, "by": by, "reason": reason,
            "fingerprint": fields["fingerprint"], "node_count": fields["node_count"],
        }])
        done.append({"handle": handle, "root": uid, "reaffirmed_at": moment,
                     "fingerprint": fields["fingerprint"], "node_count": fields["node_count"]})
    return {"success": not refused, "reaffirmed": done, "refused": refused}


# @beacon[
#   id=freeze@verify-nodes,
#   slice_labels=nexus-freeze,
#   kind=ast,
#   comment=node.freeze.verify (§4.7): recomputes each root's fingerprint from the cache and answers equal, changed or unknown (no registered fingerprint); a change appends `changed_outside`, so the root is contested. Reads no network and no tab.,
# ]
async def verify_nodes(items: Sequence[Item]) -> dict[str, Any]:
    view, nodes_by_id = _operation_view()
    state = read_register()
    raw_children = await view_raw_children_async(view)
    results: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    moment = iso(utc_now())
    for handle, uid, error in items:
        if uid is None:
            results.append({"handle": handle, "root": None, "answer": "unknown",
                            "detail": error or "unresolved handle"})
            continue
        entry = state.entry(uid)
        live = subtree_fingerprint(uid, nodes_by_id, raw_children)
        expected = (entry or {}).get("fingerprint") if state.is_frozen(uid) else None
        if live is None:
            results.append({"handle": handle, "root": uid, "answer": "unknown",
                            "detail": "the node is not in the cache"})
            continue
        if not expected:
            results.append({"handle": handle, "root": uid, "answer": "unknown",
                            "fingerprint": live[0], "node_count": live[1],
                            "detail": "the register holds no fingerprint for this root"})
            continue
        if live[0] == expected:
            results.append({"handle": handle, "root": uid, "answer": "equal",
                            "fingerprint": live[0], "node_count": live[1]})
            continue
        results.append({"handle": handle, "root": uid, "answer": "changed",
                        "fingerprint": live[0], "registered_fingerprint": expected,
                        "node_count": live[1]})
        events.append({"event": "changed_outside", "at": moment, "root": uid,
                       "fingerprint": live[0], "registered_fingerprint": expected})
    if events and register_path() is not None:
        append_register_events(events)
    return {"success": True, "results": results}


def _root_status(uid: str, nodes_by_id, state: RegisterState, settings: FreezeSettings) -> dict[str, Any]:
    entry = dict(state.entry(uid) or {})
    record = nodes_by_id.get(uid)
    return {
        "root": uid,
        "handle": _handle_of(uid, nodes_by_id),
        "title": name_base(record_name(record)) if record else None,
        "marked": bool(record) and settings.freeze_tag in name_tags(record_name(record)),
        "registered": state.is_frozen(uid),
        "status": entry.get("status") or "unregistered",
        "frozen_at": entry.get("frozen_at"),
        "basis": entry.get("basis"),
        "basis_ref": entry.get("basis_ref"),
        "by": entry.get("by"),
        "program_root": entry.get("program_root") or program_root_of(uid, nodes_by_id, settings),
        "contested": bool(entry.get("contested")),
        "contest": entry.get("contest"),
        "fingerprint": entry.get("fingerprint"),
        "node_count": entry.get("node_count"),
    }


# @beacon[
#   id=freeze@freeze-status,
#   slice_labels=nexus-freeze,
#   kind=ast,
#   comment=node.freeze.status: with no handle, the health line (settings, register path and counts, journal file, marks in the cache); with a handle, every frozen root and pin at or below it with its register state (time, basis, by, contest, fingerprint), registered roots whose mark is missing, and the program's release. Pure read.,
# ]
def freeze_status(uid: str | None) -> dict[str, Any]:
    settings = freeze_settings()
    view, nodes_by_id = _operation_view()
    marked = marked_nodes(nodes_by_id, settings, view=view)
    state = read_register()
    folder = state_dir()
    journal = journal_path(utc_now())
    out: dict[str, Any] = {
        "success": True,
        "settings": {
            "freeze_tag": settings.freeze_tag, "pin_tag": settings.pin_tag,
            "freeze_refuse_tags": list(settings.freeze_refuse_tags),
            "program_root_tags": list(settings.program_root_tags),
        },
        "state_dir": str(folder) if folder is not None else None,
        "register": {"path": state.path, "readable": state.readable, "events": state.events,
                     "malformed": state.malformed},
        "journal": {"path": str(journal) if journal is not None else None,
                    "exists": bool(journal is not None and journal.exists())},
    }
    if uid is None:
        out["cache"] = {
            "frozen_roots": sum(1 for flags in marked.values() if flags[0]),
            "pinned": sum(1 for flags in marked.values() if flags[1]),
        }
        out["register"]["frozen"] = sum(1 for e in state.roots.values() if e.get("status") == "frozen")
        out["register"]["contested"] = sum(
            1 for e in state.roots.values() if e.get("status") == "frozen" and e.get("contested")
        )
        return out
    frozen = marked_within(uid, nodes_by_id, marked)
    pins = marked_within(uid, nodes_by_id, marked, pinned=True)
    _ids, enclosing = frozen_chain(uid, nodes_by_id, settings)
    unmarked = []
    for root, entry in state.roots.items():
        if entry.get("status") != "frozen" or root in frozen:
            continue
        if root not in nodes_by_id:
            continue
        if root == uid or uid in frozen_chain(root, nodes_by_id, settings)[0]:
            unmarked.append(root)
    out.update({
        "node": uid,
        "frozen_roots": [_root_status(root, nodes_by_id, state, settings) for root in frozen],
        "registered_without_mark": [_root_status(root, nodes_by_id, state, settings) for root in sorted(unmarked)],
        "enclosing_frozen_roots": enclosing,
        "pins": [{"node": pin, "handle": _handle_of(pin, nodes_by_id),
                  "title": name_base(record_name(nodes_by_id.get(pin)))} for pin in pins],
        "release": state.programs.get(uid),
    })
    return out


# @beacon[
#   id=freeze@release-program,
#   slice_labels=nexus-freeze,
#   kind=ast,
#   comment=node.freeze.release and node.freeze.release_revoked (§5.5): append a `release` or `release_revoked` register event for one program root (a node carrying a program_root_tags tag), with by and reason. Records only; when a release ripens anything is the companion's.,
# ]
def release_program(uid: str, *, revoke: bool, by: str, reason: str) -> dict[str, Any]:
    _require_register()
    settings = freeze_settings()
    _view, nodes_by_id = _operation_view()
    record = nodes_by_id.get(uid)
    if record is None:
        raise ValueError(f"program {uid} is not in the cache; refresh it and retry")
    tags = name_tags(record_name(record))
    if settings.program_root_tags and not any(tag in settings.program_root_tags for tag in tags):
        raise ValueError(
            f"{_display(uid, nodes_by_id)} is not a program root (it carries none of "
            + ", ".join("#" + tag for tag in settings.program_root_tags) + ")"
        )
    event = "release_revoked" if revoke else "release"
    moment = iso(utc_now())
    append_register_events([{"event": event, "at": moment, "program": uid, "by": by, "reason": reason}])
    state = read_register()
    return {"success": True, "event": event, "program": uid, "at": moment,
            "release": state.programs.get(uid)}
