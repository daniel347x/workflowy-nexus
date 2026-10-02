"""The per-operation archive context (Archive Reads U1).

One small context object rides the per-operation cache snapshot: it names
the operation's ARCHIVE MODE -- ``"fallback"`` (a read; archives may answer
a handle that misses live Workflowy), ``"include"`` (a read running on an
augmented view that already carries the overlay records), or ``"none"``
(everything else; archives never answer) -- plus WHY, the overlay when the
operation is augmented, and one mutable per-run state object.

Everything here is pure bookkeeping around that context: the marker that
partitions live records from overlay records (Axiom 1 holds even in plain
threads where no context is visible), the side-band record of what an
archive answered, the scope-root note (consumed by Unit 3's footer), the
fallback gate, and the three-site write guard.  No I/O, no Workflowy
access, no second ContextVar: the context lives on the ONE operation-cache
snapshot (``OperationCacheSnapshot.archive``).
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any

# The one archive marker key.  Overlay records are shallow copies of parsed
# archive records with this key ADDED; live records never carry it.  The
# marker -- not the operation context -- is the authority for the live/archive
# partition, so two-phase resolution stays correct in any thread (E39).
ARCHIVE_RECORD_KEY = "_nexus_archive"

# The leading-emoji mark every overlay record carries (Axiom 10).
ARCHIVE_MARK = "📦"

# The archive modes (§4.3).
ARCHIVE_MODE_FALLBACK = "fallback"
ARCHIVE_MODE_INCLUDE = "include"
ARCHIVE_MODE_NONE = "none"

# The context `reason` vocabulary (§4.3.1).  ``automatic`` marks the re-run
# a fallback answer causes; ``flag`` marks an ``include_archives: true`` run.
ARCHIVE_REASONS = (
    "write",
    "export",
    "purge_preview",
    "beacon",
    "system",
    "sink",
    "automatic",
    "flag",
)


@dataclass(frozen=True)
class ArchiveServed:
    """One handle an archive answered (drained into the §5.1 banner by U2)."""

    handle: str
    uuid: str
    archive_file: str
    archive_name: str
    exported_at: str
    archive_root: str


class ArchiveOperationState:
    """Mutable per-run state, guarded by a lock (one per handler invocation).

    ``rerun_requested`` -- set by the fallback gate when an archive would
    answer a handle the live phase missed; the invoker re-runs the handler
    once on an augmented view (§4.5).  ``served`` -- the archive-answered
    handles, deduplicated by uuid.  ``scope_roots`` -- the operation's
    resolved scope roots (noted by Unit 3's footer seams; state only in U1).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rerun_requested = False
        self._served: list[ArchiveServed] = []
        self._served_uuids: set[str] = set()
        self._scope_roots: list[str] = []

    @property
    def rerun_requested(self) -> bool:
        with self._lock:
            return self._rerun_requested

    def request_rerun(self) -> None:
        with self._lock:
            self._rerun_requested = True

    @property
    def served(self) -> list[ArchiveServed]:
        with self._lock:
            return list(self._served)

    def record_served(self, entry: ArchiveServed) -> bool:
        """Record one archive-answered handle; dedup by uuid.  True when new."""
        with self._lock:
            if entry.uuid in self._served_uuids:
                return False
            self._served_uuids.add(entry.uuid)
            self._served.append(entry)
            return True

    @property
    def scope_roots(self) -> list[str]:
        with self._lock:
            return list(self._scope_roots)

    def note_scope_roots(self, root_ids: list[str]) -> None:
        with self._lock:
            for root_id in root_ids or []:
                if root_id and root_id not in self._scope_roots:
                    self._scope_roots.append(root_id)


@dataclass(frozen=True)
class ArchiveOperationContext:
    """The per-operation archive decision (carried on the snapshot)."""

    mode: str
    reason: "str | None" = None
    overlay: Any = None
    state: ArchiveOperationState = field(default_factory=ArchiveOperationState)
    operation: str = ""


def current_archive_context() -> "ArchiveOperationContext | None":
    """The current task's archive context, or None outside any boundary."""
    from .coherence.operation_cache import current_operation_cache

    snapshot = current_operation_cache(required=False)
    if snapshot is None:
        return None
    return getattr(snapshot, "archive", None)


def is_archive_record(node: Any) -> bool:
    """True iff this node mapping is an overlay (archive) record.

    The partition authority (§4.4.1): reads the marker key off the record
    itself, never the operation context, so the partition is correct in any
    thread and everywhere the map travels.
    """
    if not isinstance(node, dict):
        return False
    return ARCHIVE_RECORD_KEY in node


def record_archive_served(supplied: str, uuid: str, provenance: Any) -> bool:
    """Note that an archive answered ``supplied`` with ``uuid``.

    ``provenance`` is the record's ``ARCHIVE_RECORD_KEY`` payload (the
    plain-dict ArchiveProvenance).  No-op (False) without a context or on a
    duplicate uuid.  A speculative resolution its caller discards can leave
    an entry; the banner may then name an archive that served nothing
    visible -- tolerated, never the reverse (§4.4.4).
    """
    context = current_archive_context()
    if context is None or context.state is None or not isinstance(provenance, dict):
        return False
    entry = ArchiveServed(
        handle=str(supplied),
        uuid=str(uuid),
        archive_file=str(provenance.get("archive_file") or ""),
        archive_name=str(provenance.get("archive_name") or ""),
        exported_at=str(provenance.get("exported_at") or ""),
        archive_root=str(provenance.get("archive_root") or ""),
    )
    return context.state.record_served(entry)


def note_archive_scope(root_ids: "list[str] | None") -> None:
    """Record the operation's resolved scope roots (state only in U1).

    Unit 3's footer consumes the recorded roots to count the archived
    subtrees left out of a non-augmented result (§5.5).  No-op without a
    context; never raises.
    """
    context = current_archive_context()
    if context is None or context.state is None:
        return
    context.state.note_scope_roots(list(root_ids or []))


# @beacon[
#   id=nexus-archives@archive-fallback-gate,
#   role=archive_fallback_gate,
#   slice_labels=nexus--archives,handle-resolution,
#   kind=ast,
#   comment=THE fallback gate (§4.4.3): called by the two resolution primitives in their archive phase when the map carries no archive partition, and by the UUID primitive when its live kernel returns a SHAVED unique hit (E2 — exact_only: only an exact visible archived id beats a shave). Inert unless the current operation context's mode is 'fallback'; on a store hit it sets state.rerun_requested so the invoker re-runs the whole handler ONCE on the augmented view (§4.5) and the primitive returns unresolved. Never raises, never resolves, never returns an archived node itself: the gate is a decision, not a resolver.,
# ]
def archive_fallback_gate(
    supplied: str,
    kind: str,
    *,
    exact_only: bool = False,
) -> bool:
    """Would an active archive answer this handle?  Side effect only.

    Called by the two resolution primitives in their archive phase when the
    map carries no archive partition, and by the UUID primitive when its
    live kernel returns a SHAVED unique hit (E2).  Does nothing -- and
    returns False -- unless the current context's mode is ``fallback``.
    On a store hit it sets ``state.rerun_requested`` so the invoker re-runs
    the whole handler on the augmented view, and the primitive returns
    unresolved.  Never raises, never resolves, never returns an archived
    node itself (§4.4.3).
    """
    context = current_archive_context()
    if context is None or context.mode != ARCHIVE_MODE_FALLBACK:
        return False
    from .archive_store import get_archive_store

    store = get_archive_store()
    from .coherence.operation_cache import current_operation_cache

    snapshot = current_operation_cache(required=False)
    view = snapshot.view if snapshot is not None else None
    if view is None:
        return False
    try:
        hit = store.lookup(supplied, kind, live_view=view, exact_only=exact_only)
    except Exception:  # noqa: BLE001 - the gate never raises (§4.4.3)
        return False
    if not hit:
        return False
    context.state.request_rerun()
    return True


class ArchiveReadOnlyViolation(RuntimeError):
    """Defence-in-depth guard: a write ran inside an augmented operation.

    The guards can only fire on a bug -- no write operation ever carries an
    overlay (§4.7.1).  Never caught anywhere: it propagates to the
    dispatcher's ``operation_failed``.
    """


def archive_write_guard(operation: str) -> None:
    """Raise :class:`ArchiveReadOnlyViolation` inside an augmented operation.

    Called as the FIRST statement of the three write chokepoints:
    ``WorkFlowyClientCore._send_workflowy_write`` (the sole mutating HTTP
    transport), ``publish_local_cache_view`` (the COW bridge every eager
    cache patch uses), and ``WorkFlowyClientCore.patch_nodes_export_snapshot_on_disk``
    (the compat epoch publication).  No-op without a context or without an
    overlay (every ordinary write operation runs context-free of overlays).
    """
    context = current_archive_context()
    if context is None or context.overlay is None:
        return
    raise ArchiveReadOnlyViolation(
        "archive_write_guard: operation "
        f"{operation or context.operation or '<unknown>'!r} attempted a write "
        "while the operation runs on an augmented (archive-including) view. "
        "Archived material is read-only; no write may ever happen in an "
        "augmented operation (Axiom 5)."
    )
