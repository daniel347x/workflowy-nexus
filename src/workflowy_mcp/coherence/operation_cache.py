"""Operation-boundary cache authority and the transition COW bridge (S03 §4/§6/§7).

Every cache-backed operation adopts exactly ONCE at its async boundary,
captures one immutable :class:`OperationCacheSnapshot`, and sees that one
generation end-to-end (invariants 2/3).  Nested calls reuse the task-local
snapshot; they never re-check the manifest.  Synchronous pure helpers
receive the captured map explicitly (or read the task-local snapshot in
transitional adapters) and never perform manifest/replay I/O.

The transition COW bridge (:func:`publish_local_cache_view`, §6.2) wraps
the surviving legacy eager cache patchers: each transform runs against a
PRIVATE working copy (containers copied by the bridge; node dicts cloned
by the transform before mutation — the H4-sanctioned extraction), the
successor publishes atomically with UNCHANGED adopted markers, and legacy
dirty-ID bookkeeping commits under the same publisher mutex (§6.2 dirty
coupling).

Read-your-writes (§6.3, task-scoped per W1): a successful COW publication
from the current operation replaces that TASK's snapshot with a same
operation-id / same-epoch / same-sequence snapshot carrying the new
content, so sequential post-mutation verifiers observe their own writes.
Other already-running operations remain pinned to their prior immutable
views; subtasks spawned AFTER the publication inherit the advanced
snapshot; concurrently-running sibling subtasks legitimately keep the
prior same-generation snapshot.
"""

from __future__ import annotations

import asyncio
import contextvars
import secrets
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from .adoption import is_unpopulated_view
from .cache_view import CacheView, CacheViewPublisher
from .errors import CacheViewError, CoherenceStateMissingError

# ---------------------------------------------------------------------------
# Operation snapshot + task-local transport
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OperationCacheSnapshot:
    """One operation's pinned cache generation (S03 §4).

    ``nodes_export`` and ``nodes_by_id`` are the EXACT structures owned by
    ``view`` — never reacquired independently.

    S03-B1 additions:

    - ``dirty_ids`` (B1.1): the legacy dirty-ID set captured ATOMICALLY with
      ``view`` under one publisher-synchronized read, so consumers never
      observe content/dirty bookkeeping half-transitioned.  Empty for
      coherence-internal/test publishers with no dirty bookkeeping.
    - ``owner`` (B1.2): the originating cache authority identity (the
      client's ``CacheViewPublisher`` when one exists, else the client).
      A nested boundary reuses this snapshot ONLY when its own authority
      is the same object — a cross-client nested call captures a fresh
      snapshot for its own authority instead of borrowing a foreign
      generation.
    """

    operation_id: str
    label: str
    view: CacheView
    nodes_export: Mapping[str, Any]
    nodes_by_id: Mapping[str, Mapping[str, Any]]
    dirty_ids: frozenset = frozenset()
    owner: Any = None


_OPERATION_CACHE_SNAPSHOT: contextvars.ContextVar[OperationCacheSnapshot | None] = (
    contextvars.ContextVar("workflowy_operation_cache_snapshot", default=None)
)


def current_operation_cache(*, required: bool = True) -> OperationCacheSnapshot | None:
    """The current task's captured snapshot (transitional adapters only).

    Never triggers I/O, replay, or adoption.  With ``required=True``
    (default) a missing snapshot is a loud error — a cache consumer outside
    an operation boundary is a migration bug.
    """

    snapshot = _OPERATION_CACHE_SNAPSHOT.get()
    if snapshot is None and required:
        raise CacheViewError(
            "no operation cache snapshot is active in this task "
            "(cache-backed code must run inside a cache_operation_boundary)"
        )
    return snapshot


def _authority_identity(client: Any) -> Any:
    """The cache-authority identity for a client (B1.2).

    The client's ``CacheViewPublisher`` when one exists (two handles to the
    same publisher are the same authority), else the client object itself.
    """

    publisher = getattr(client, "_cache_view_publisher", None)
    return publisher if publisher is not None else client


def _snapshot_for_view(
    snapshot: OperationCacheSnapshot,
    view: CacheView,
    *,
    dirty_ids: frozenset | None = None,
) -> OperationCacheSnapshot:
    return OperationCacheSnapshot(
        operation_id=snapshot.operation_id,
        label=snapshot.label,
        view=view,
        nodes_export=view.nodes_export,
        nodes_by_id=view.nodes_by_id,
        dirty_ids=snapshot.dirty_ids if dirty_ids is None else dirty_ids,
        owner=snapshot.owner,
    )


async def capture_operation_cache(
    client: Any, label: str, *, cancel_check: Any = None
) -> OperationCacheSnapshot:
    """Adopt the manifest head once and pin one immutable snapshot (§7.1).

    Seal item 8: an operation boundary is a CACHE-BACKED contract — the
    unpopulated sentinel (no adopted cache) is never converted into an
    empty-vault snapshot, which downstream consumers would misread as an
    authoritative zero-node vault.  The refusal uses the actionable
    refresh-required dialect, creates no snapshot, and sets no ContextVar.
    """

    result = await client._adopt_coherence_head(cancel_check=cancel_check)
    view = result.view
    if is_unpopulated_view(view):
        raise CoherenceStateMissingError(
            "nodes-export cache lineage is not populated (bootstrap state); "
            "run an explicit cache refresh (system.cache.refresh) before "
            "cache-backed operations",
        )
    # B1.1: weld the pinned view to the legacy dirty-ID bookkeeping under
    # ONE publisher-synchronized read when the client provides the hook.
    # The welded view is the publisher's CURRENT at capture time — never
    # older than the adoption result (the publisher is monotonic), possibly
    # a newer same-generation local COW successor, which is the correct
    # cumulative local state for this operation to pin.
    dirty_ids: frozenset = frozenset()
    welded = getattr(client, "_capture_view_and_dirty", None)
    if callable(welded):
        welded_view, welded_dirty = welded()
        if not is_unpopulated_view(welded_view):
            view = welded_view
            dirty_ids = frozenset(welded_dirty)
    return OperationCacheSnapshot(
        operation_id=secrets.token_hex(8),
        label=label,
        view=view,
        nodes_export=view.nodes_export,
        nodes_by_id=view.nodes_by_id,
        dirty_ids=dirty_ids,
        owner=_authority_identity(client),
    )


# @beacon[
#   id=coherence@operation-boundary,
#   slice_labels=ra-coherence,ra-workflowy-cache,nexus--architecture,core-v1-keep,
#   kind=ast,
#   comment=S03 operation-boundary authority (§7): one adoption per cache-backed operation via a ContextVar snapshot; nested reuse; cancellation-safe set/reset; create_isolated_context_task clears the snapshot for NEW-operation spawns (asyncio.create_task copies context by default); publish_local_cache_view COW bridge with task-scoped read-your-writes overlay (§6.3/W1).,
# ]
@asynccontextmanager
async def cache_operation_boundary(
    client: Any, label: str, *, cancel_check: Any = None
) -> AsyncIterator[OperationCacheSnapshot]:
    """The ONE adoption boundary per cache-backed operation (§7.3).

    A nested boundary reuses the current task-local snapshot unchanged (no
    second manifest check).  Cancellation before capture leaves no
    context; cancellation/exception during the operation resets the
    context but never alters the captured view.
    """

    existing = _OPERATION_CACHE_SNAPSHOT.get()
    if existing is not None and existing.owner is _authority_identity(client):
        # B1.2: nested reuse ONLY within the same cache authority.  A nested
        # boundary naming a DIFFERENT client captures a fresh snapshot for
        # its own authority (shadowing the outer one until reset) instead of
        # borrowing a foreign generation.
        yield existing
        return
    snapshot = await capture_operation_cache(client, label, cancel_check=cancel_check)
    token = _OPERATION_CACHE_SNAPSHOT.set(snapshot)
    try:
        yield snapshot
    finally:
        _OPERATION_CACHE_SNAPSHOT.reset(token)


def create_isolated_context_task(coro: Any, *, name: str | None = None) -> asyncio.Task[Any]:
    """Spawn a NEW-operation task with the cache-operation ContextVar cleared.

    ``asyncio.create_task`` COPIES the current context by default (audit
    amendment F2): a long-lived watcher, an independently dispatched
    WS/background job, a detached-job runner, or any task representing a
    NEW operation must be spawned through this helper so it establishes
    its own boundary instead of silently pinning the spawner's generation.
    Short-lived subtasks that ARE the same logical operation should use
    plain ``asyncio.create_task`` and legitimately inherit the snapshot.
    Python 3.10+.
    """

    ctx = contextvars.copy_context()
    ctx.run(_OPERATION_CACHE_SNAPSHOT.set, None)
    kwargs: dict[str, Any] = {"name": name} if name is not None else {}
    return ctx.run(asyncio.create_task, coro, **kwargs)


# @beacon[
#   id=coherence@pin-worker-operation-cache,
#   slice_labels=ra-coherence,ra-workflowy-cache,nexus--architecture,core-v1-keep,
#   kind=ast,
#   comment=S03-B Gate (c) worker-scope pin (§7.1 bullet 3): capture + pin the operation snapshot for a process-lifetime worker/job scope (detached CARTO/MARKDOWN workers) where the process IS the operation and no nested reset exists; interactive/async operations use cache_operation_boundary (automatic reset) instead.,
# ]
async def pin_worker_operation_cache(
    client: Any, label: str, *, cancel_check: Any = None
) -> OperationCacheSnapshot:
    """Capture + pin the operation snapshot for a top-level worker/job scope.

    S03 §7.1 (worker-job bullet): a detached worker's process IS the
    operation — it pins ONE snapshot at bootstrap and never resets (there is
    no nested scope to unwind; process teardown is the reset).  Interactive
    and async operations must use :func:`cache_operation_boundary` instead.
    """

    snapshot = await capture_operation_cache(client, label, cancel_check=cancel_check)
    _OPERATION_CACHE_SNAPSHOT.set(snapshot)
    return snapshot


# ---------------------------------------------------------------------------
# Transition COW bridge (§6.2) + read-your-writes overlay (§6.3)
# ---------------------------------------------------------------------------


# @beacon[
#   id=coherence@publish-local-cache-view,
#   slice_labels=ra-coherence,ra-workflowy-cache,nexus--architecture,core-v1-keep,
#   kind=ast,
#   comment=S03 transition COW bridge (§6.2): legacy eager patchers run against a private clone (bridge copies containers, transforms clone nodes before mutation), publish atomically with unchanged adopted markers + atomic dirty-ID commit, bounded CAS rebase on race (§12.4), and the §6.3 task-scoped read-your-writes snapshot overlay on success. S03-B audit amendments: A1 — the post-commit dirty sample is captured INSIDE the publisher critical section (commit wrapper -> attempt-local buffer, reset per CAS retry); A2 — the task-snapshot advance requires the publishing authority to match the snapshot owner (B1.2), never borrowing a foreign publisher's equal-marker COW chain. S03-CR-02: the winning attempt's touched node-ID set is computed per attempt (identity diff) and passed to the touched-aware commit INSIDE the critical section (the client's transition-COW overlay accumulator); the task-snapshot advance now follows FORWARD marker movement of the operation's own rebased publication (cross-epoch refresh race), never foreign/backward movement.
# ]
def publish_local_cache_view(
    publisher: CacheViewPublisher,
    transform: Callable[[dict[str, Any]], None | dict[str, Any]],
    *,
    expected_view: CacheView | None = None,
    reason: str,
    commit: Callable[[frozenset], None] | None = None,
    snapshot_dirty_ids: Callable[[], frozenset] | None = None,
    publishing_authority: Any = None,
    max_attempts: int = 4,
) -> CacheView:
    """Run one legacy eager-cache transform copy-on-write and publish it.

    Contract (§6.2):

    - capture the current view;
    - clone the private working containers (the bridge copies the payload
      dict and nodes LIST; ``transform`` must clone any NODE dict before
      mutating it and may replace ``working["nodes"]`` wholesale);
    - run the legacy transform privately (semantics unchanged — H4);
    - build the successor with epoch and adopted sequence UNCHANGED;
    - CAS-publish, running ``commit`` (legacy dirty-ID bookkeeping) under
      the same publisher mutex so content and bookkeeping never appear
      half-transitioned;
    - on a lost race, rebase by re-running the transform against the
      newer current view (bounded); a perpetual race is a loud
      ``CacheViewError`` and the legacy dirty/refresh healer operates.

    ``expected_view`` documents the caller's basis INTENT (diagnostic
    optimism for a pre-computed transform); a stale basis never refuses —
    it selects the sanctioned rebase onto the newer current view (§12.4).

    ``commit`` (S03-CR-02) is TOUCHED-AWARE: it receives the WINNING
    attempt's touched node-ID set (an identity diff — a replaced/cloned
    node object or an id absent from the final list marks that id), so the
    caller can weld per-node overlay bookkeeping into the same critical
    section as the swap.  The set is recomputed per attempt; a CAS-losing
    attempt's set is discarded with the iteration.

    On success the current TASK's operation snapshot advances to the
    successor when it belongs to the SAME cache authority (the §6.3
    read-your-writes overlay).  S03-CR-02 amendment: the advance follows
    FORWARD marker movement of the operation's OWN rebased publication
    (a lineage publication racing the transform basis rebuilds the
    successor onto the newer generation via §12.4; the advance carries
    read-your-writes across that boundary so sequential same-operation
    verification observes its own successful write).  Foreign-authority,
    epoch-identity-collision, and backward movement still never advance.

    S03-B audit amendments (A1/A2):

    - A1: the post-commit dirty state (``snapshot_dirty_ids``) is sampled
      INSIDE the same publisher critical section as the view swap and the
      dirty ``commit`` — the bridge wraps ``commit`` so the sample lands in
      attempt-local storage while the mutex is still held.  A dirty state
      sampled after the lock could belong to a LATER interleaved
      publication, welding the wrong bookkeeping to this successor.  The
      per-attempt capture buffer is re-created on every CAS retry, so a
      losing attempt can never leak a stale sample into the winning one.
    - A2: ``publishing_authority`` (default: ``publisher`` itself, which is
      exactly the B1.2 authority token for publisher-owning clients) is
      threaded into the task-snapshot advance — a publication from a
      DIFFERENT client/publisher never rewrites this task's snapshot,
      even when both authorities legitimately carry identical
      (epoch, adopted_sequence) markers from the same shared manifest.
    """

    authority = publisher if publishing_authority is None else publishing_authority
    last_error: Exception | None = None
    for attempt in range(max_attempts):
        current = publisher.capture()
        if expected_view is not None and attempt == 0 and current is not expected_view:
            # Stale expected basis: rebase onto the newer current view by
            # simply re-running the transform against it (§12.4).
            pass
        working = dict(current.nodes_export)
        working["nodes"] = list(current.nodes_export["nodes"])
        result = transform(working)
        if isinstance(result, Mapping):
            working = dict(result)
        # S03-CR-02: this attempt's touched node-ID set (identity diff
        # against the pre-transform containers; transforms clone node dicts
        # before mutating, so a replaced object IS a touched node and an id
        # absent from the final list IS a local deletion).  Computed BEFORE
        # CacheView.build deep-owns the payload; consumed only by the
        # WINNING attempt's commit inside the critical section.
        touched = _touched_node_ids(current.nodes_export["nodes"], working["nodes"])
        successor = CacheView.build(
            epoch_number=current.epoch_number,
            epoch_id=current.epoch_id,
            adopted_sequence=current.adopted_sequence,
            nodes_export=working,
            account_scope_id=current.account_scope_id,
        )
        # A1: attempt-local dirty-capture buffer — re-created per attempt,
        # so a CAS-losing attempt's buffer is discarded with the iteration
        # and can never leak into the winning attempt.
        captured_dirty: list[frozenset] = []
        effective_commit = None
        if commit is not None or snapshot_dirty_ids is not None:

            def _effective_commit(_touched=touched, _captured=captured_dirty) -> None:
                # Runs INSIDE publish_with_commit's critical section: the
                # view swap, the touched-aware dirty/overlay bookkeeping,
                # and the post-transition dirty sample are ONE atomic
                # publication (B1.1).  Both bindings close over THIS
                # attempt's values explicitly (default args) so a later
                # retry's rebinding can never redirect this attempt's call.
                if commit is not None:
                    commit(_touched)
                if snapshot_dirty_ids is not None:
                    _captured.append(snapshot_dirty_ids())

            effective_commit = _effective_commit
        try:
            published = publisher.publish_with_commit(
                successor, expected_current=current, commit=effective_commit
            )
        except CacheViewError as exc:
            last_error = exc
            continue
        _advance_task_snapshot(
            published,
            publishing_authority=authority,
            dirty_ids=captured_dirty[0] if captured_dirty else None,
        )
        return published
    raise CacheViewError(
        f"publish_local_cache_view: publication raced {max_attempts} times "
        f"(reason={reason!r})"
    ) from last_error


def _touched_node_ids(before_nodes: Any, after_nodes: Any) -> frozenset:
    """Identity-based touched-ID diff for one COW attempt (S03-CR-02).

    ``before_nodes``/``after_nodes`` are the pre- and post-transform
    container lists (NOT views): transforms clone node dicts before
    mutating and append fresh dicts for creates, so a node object that is
    not identity-equal to its predecessor marks that id as touched, and an
    id present before but absent after is a local deletion.  Pure
    container reordering with identical objects is NOT a touch.
    """

    before_by_id = {
        str(node.get("id")): node
        for node in before_nodes
        if isinstance(node, dict) and node.get("id") is not None
    }
    seen: set[str] = set()
    touched: set[str] = set()
    for node in after_nodes:
        if not isinstance(node, dict):
            continue
        node_id = node.get("id")
        if node_id is None:
            continue
        node_id = str(node_id)
        seen.add(node_id)
        if before_by_id.get(node_id) is not node:
            touched.add(node_id)
    for node_id in before_by_id:
        if node_id not in seen:
            touched.add(node_id)
    return frozenset(touched)


def _advance_task_snapshot(
    published: CacheView,
    *,
    publishing_authority: Any = None,
    dirty_ids: frozenset | None = None,
) -> None:
    """§6.3 / W1: advance the PUBLISHING task's snapshot to its own write.

    Fires only when the active snapshot belongs to the SAME cache authority
    as the publication.  The sole caller is the transition COW bridge, on
    behalf of the publishing task's OWN transform — so the successor always
    contains this operation's own write.  A publication from an unrelated
    task can never rewrite this task's ContextVar.

    S03-CR-02 amendment (cross-epoch refresh race): the advance follows
    FORWARD marker movement, not only equal markers.  When a lineage
    publication (refresh/epoch adoption) races the transform's basis, the
    §12.4 rebase rebuilds the transform onto the newer generation, and the
    successor's markers legitimately move.  Refusing to advance then hid
    the operation's own successful write from sequential same-operation
    verification — the defect this amendment closes.  The one-generation
    invariant is preserved for everything NOT the operation's own
    publication: foreign adoptions still never touch this snapshot (the
    advance fires only from the bridge on the publishing task), sibling
    tasks remain pinned (W1 task-scoping), backward movement and
    epoch-identity collisions never advance.

    S03-B audit amendment A2 (B1.2 completion): the authority check is
    load-bearing, not redundant.  Two distinct publishers for one account
    can legitimately carry identical (epoch, adopted_sequence) markers
    from the same shared manifest while owning SEPARATE process-local COW
    chains; the equal-marker cumulative-COW rule holds only WITHIN one
    publisher.  ``publishing_authority`` is the same identity token
    :func:`_authority_identity` derives at capture (the client's
    ``CacheViewPublisher`` when one exists, else the client); a
    publication from any other authority never advances this snapshot.

    DEPENDENCY (seal item 4): within one authority the equal-marker case
    is sound because the equal-marker lineage rule (seal item 3,
    ``_publish_lineage_view``) guarantees that same-(epoch, sequence)
    publications arise ONLY through the cumulative process-local COW chain
    — never from an arbitrary equal-marker lineage payload replacing the
    chain.  Forward movement is sound because the bridge is the only
    caller and only ever publishes the calling task's own rebased
    transform output.
    """

    snapshot = _OPERATION_CACHE_SNAPSHOT.get()
    if snapshot is None:
        return
    if publishing_authority is not None and snapshot.owner is not publishing_authority:
        # A2: a foreign authority's publication never rewrites this task's
        # snapshot — equal markers do not make another publisher's COW
        # chain a valid successor of this operation's pinned view.
        return
    if (
        snapshot.view.epoch_number == published.epoch_number
        and snapshot.view.epoch_id != published.epoch_id
    ):
        # Same epoch number wearing a different identity: never advance
        # (defensive; identity collisions fail closed elsewhere).
        return
    if (published.epoch_number, published.adopted_sequence) < (
        snapshot.view.epoch_number,
        snapshot.view.adopted_sequence,
    ):
        # Publisher monotonicity makes a backward successor impossible;
        # guard anyway — never move the pinned generation backwards.
        return
    _OPERATION_CACHE_SNAPSHOT.set(
        _snapshot_for_view(snapshot, published, dirty_ids=dirty_ids)
    )
