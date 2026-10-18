"""One process-local typed-region ownership plane (N05).

Complete canonical sets are checked and installed synchronously. Ownership
may span network/governor waits, but registry bookkeeping never awaits or
performs I/O. Short contention waits on registered Events with conflict-FIFO
precedence and ONE lengthenable acquisition deadline; long-lived holders and
observed CARTO claims refuse with advice, never expire or kill ownership.

The sole production door is mutation_region_locks: ADOPT is the existing
operation boundary, then LOCK and view-identity/full-holder REVALIDATE. One
replacement grant is permitted under the original budget. First admission
may finalize execution's view; later/nested admissions use proof-only views.
Nested callers are the closed covered-or-fresh inventory in N05 §7.3 and its
HG2R5B/VA5ZZO extensions, not arbitrary upgrades of unrelated existing nodes.

mutation_node_locks is only the exact-node compatibility delegate. Typed
readers report actual held regions, never waiters; old UUID-key readers are
diagnostics, not ownership proofs. MUTATION_LOCK_STATE shares one logical
operation's hold references and successful wait accounting. New-operation
spawns clear it alongside the cache snapshot. No lock file, PID, TTL, task
spawn, polling loop, per-key lock, second registry or durable phase exists.
The interim CARTO memo only observes existing claims until N07/CUT-2B.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import math
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Literal

from .coherence.cache_view import CacheView, CacheViewPublisher
from .coherence.errors import CacheViewError
from .coherence.operation_cache import (
    OperationCacheSnapshot, _authority_identity, current_operation_cache, establish_admission_snapshot,
    rebase_during_admission,
)
from .models.config import ServerConfig
from .mutation_lease_governance import (
    MutationRegion, MutationRegionError, ReservedMutationParent,
    build_region_exact_node, mutation_regions_intersect_carto_claim,
    normalize_mutation_regions, region_display_key, regions_intersect,
)

LOGGER = logging.getLogger(__name__)
__all__ = [
    "MUTATION_LOCK_STATE", "MutationRegionGrant", "RegistryMutationRegions",
    "MutationSerializationTimeoutError", "MutationSerializationConflictError",
    "mutation_region_locks", "mutation_node_locks", "held_mutation_lock_regions",
    "registry_held_regions", "held_mutation_lock_keys", "registry_held_keys",
]
_DEFAULT_ACQUIRE_TIMEOUT_SECONDS = float(
    ServerConfig.model_fields["mutation_lock_acquire_timeout_seconds"].default
)


# @beacon[
#   id=mutation-locks@timeout-error,
#   slice_labels=mutation-serialization,mci-lock-plane,
#   kind=ast,
#   comment=Unchanged typed timeout envelope and message for the one total region-acquisition budget; retry_after remains twice the governor interval and contended keys are diagnostic displays; ownership is never expired.,
# ]
class MutationSerializationTimeoutError(RuntimeError):
    """The existing typed bounded-wait refusal, never a hold-duration limit."""

    code = "mutation_serialization_timeout"

    def __init__(self, *, retry_after: float, contended_keys: list[str], timeout_seconds: float) -> None:
        self.retry_after = float(retry_after)
        self.contended_keys = [str(key) for key in contended_keys]
        self.timeout_seconds = float(timeout_seconds)
        super().__init__(
            f"mutation serialization: timed out after {self.timeout_seconds:g}s "
            f"waiting for the node mutation lock on {', '.join(self.contended_keys)} "
            "(another operation is mid read-modify-write on the same node); "
            f"refusing rather than queueing — retry after {self.retry_after:g}s."
        )


class MutationSerializationConflictError(RuntimeError):
    """Immediate pre-send refusal against declared long ownership/claims."""

    code = "mutation_serialization_conflict"

    def __init__(
        self, message: str, *, retry_after: float, contended_keys: list[str],
        holder_kind: str, holder_id: str, reason: str,
    ) -> None:
        self.retry_after = float(retry_after)
        self.contended_keys = sorted(set(contended_keys))
        self.holder_kind, self.holder_id, self.reason = holder_kind, holder_id, reason
        super().__init__(message)


@dataclass(eq=False)
class _TaskLockState:
    """References to this logical operation's actual entries, not a second set."""

    operation_id: str
    owner: Any
    client: Any
    holds: list[_RegionHold] = field(default_factory=list)
    waits: list[tuple[str, float]] = field(default_factory=list)
    execution_finalized: bool = False
    depth: int = 0

    @property
    def held(self) -> frozenset[str]:
        return frozenset(r.key for h in self.holds if not h.released for r in h.regions if _real_graph_region(r))

    def serialization(self, since: int = 0) -> dict[str, Any] | None:
        events = self.waits[since:]
        if not events:
            return None
        return {
            "waited_seconds": round(sum(seconds for _, seconds in events), 3),
            "waited_on": sorted({key for key, _ in events}),
        }


# @beacon[
#   id=mutation-locks@state-contextvar,
#   slice_labels=mutation-serialization,mci-lock-plane,
#   kind=ast,
#   comment=Logical-operation state references actual typed holds and successful wait events; operation-id/cache authority prevent borrowing a foreign owner and isolated new-operation spawns clear this ContextVar beside the cache snapshot.,
# ]
MUTATION_LOCK_STATE: contextvars.ContextVar[_TaskLockState | None] = contextvars.ContextVar(
    "MUTATION_LOCK_STATE", default=None,
)


@dataclass(eq=False)
class _RegionHold:
    token: object
    state: _TaskLockState
    regions: tuple[MutationRegion, ...]
    client: Any
    hold_mode: Literal["short", "long_lived"]
    expected_release_at: float | None
    released: bool = False


@dataclass(eq=False)
class _RegionWaiter:
    ticket: int
    state: _TaskLockState
    regions: tuple[MutationRegion, ...]
    snapshot: OperationCacheSnapshot
    deadline: float
    event: asyncio.Event = field(default_factory=asyncio.Event)
    waits: list[tuple[str, float]] = field(default_factory=list)
    blockers: tuple[str, ...] = ()


@dataclass
class _RegionRegistry:
    holders: dict[object, _RegionHold] = field(default_factory=dict)
    waiters: list[_RegionWaiter] = field(default_factory=list)
    next_ticket: int = 0


_LOCKS = _RegionRegistry()


@dataclass(frozen=True)
class RegistryMutationRegions:
    regions: tuple[MutationRegion, ...]
    view: CacheView | None
    authority_consistent: bool


@dataclass(frozen=True)
class _RegionAcquireResult:
    hold: _RegionHold | None
    regions: tuple[MutationRegion, ...]
    snapshot: OperationCacheSnapshot
    waits: tuple[tuple[str, float], ...] = ()


class MutationRegionGrant:
    """Read-only receipt; the orchestrator's context finally owns release.

    No public owner/token injection or release-by-key API. A covered grant
    has no token and cannot remove an outer hold. N07/N08 retain this context
    through their own job or SENT→JOURNALED lifetime.
    """

    __slots__ = ("_hold", "_state", "_regions", "_snapshot", "_mode", "_waits", "_active")

    def __init__(self) -> None:
        raise TypeError("MutationRegionGrant is issued only by mutation_region_locks")

    @property
    def token(self) -> object | None:
        return self._hold.token if self._hold is not None else None

    @property
    def regions(self) -> tuple[MutationRegion, ...]:
        return self._regions

    @property
    def snapshot(self) -> OperationCacheSnapshot:
        return self._snapshot

    @property
    def hold_mode(self) -> str:
        return self._mode

    @property
    def waited_seconds(self) -> float:
        return round(sum(seconds for _, seconds in self._waits), 3)

    @property
    def waited_on(self) -> list[str]:
        return sorted({key for key, _ in self._waits})

    @property
    def is_active(self) -> bool:
        return self._active and (self._hold is None or not self._hold.released)


def _acquire_timeout_seconds() -> float:
    try:
        from .config import get_server_config
        return float(get_server_config().mutation_lock_acquire_timeout_seconds)
    except Exception:
        return _DEFAULT_ACQUIRE_TIMEOUT_SECONDS


def _governor_interval_seconds() -> float:
    try:
        from .config import get_server_config
        return float(get_server_config().write_governor.interval_seconds)
    except Exception:
        from .carto_write_governor import DEFAULT_WRITE_INTERVAL_SECONDS
        return float(DEFAULT_WRITE_INTERVAL_SECONDS)


def _long_lived_retry_after_seconds() -> float:
    default = float(ServerConfig.model_fields["mutation_lock_long_lived_retry_after_seconds"].default)
    try:
        from .config import get_server_config
        advice = float(get_server_config().mutation_lock_long_lived_retry_after_seconds)
        return advice if math.isfinite(advice) and advice > 0 else default
    except Exception:
        return default


def _real_graph_region(region: MutationRegion) -> bool:
    return region.kind != "ap_core" and not isinstance(region.key, ReservedMutationParent)


def _identity(regions: Iterable[MutationRegion]) -> tuple:
    return tuple((r.kind, r.key) for r in regions)


def _regions_cover_request(held, requested, *, cache_by_id) -> bool:
    """Identical identity or real subtree coverage, never mere intersection."""
    for requested_region in requested:
        if any(h.kind == requested_region.kind and h.key == requested_region.key for h in held):
            continue
        if _real_graph_region(requested_region) and any(
            h.kind == "subtree" and regions_intersect(h, requested_region, cache_by_id=cache_by_id)
            # A requested subtree is covered only in the containing direction.
            and (requested_region.kind != "subtree" or h.root_uuid in _current_chain(requested_region, cache_by_id))
            for h in held
        ):
            continue
        return False
    return True


def _current_chain(region, view):
    from .mutation_lease_governance import rehydrate_ancestor_chain
    return rehydrate_ancestor_chain(region.key, view)


def _scan_region_blockers(regions, *, snapshot, state, exclude_token=None, waiter=None) -> tuple[str, ...]:
    """Scan every actual other holder/claim on this proof view.

    Complete current chains are reused only in this call's local memo. Every
    decision and every advanced-view rescan starts empty; no topology state
    survives a scan or authorizes a later decision (75JCT1 / N05 §6.1).
    """
    chain_memo: dict[str, tuple[str, ...]] = {}
    blockers: set[str] = set()
    for token, hold in _LOCKS.holders.items():
        if token is exclude_token or hold.state is state:
            continue
        overlaps = [r for r in regions if any(
            regions_intersect(r, other, cache_by_id=snapshot.nodes_by_id, _chain_memo=chain_memo) for other in hold.regions
        )]
        if not overlaps:
            continue
        keys = sorted({region_display_key(r) for r in overlaps})
        if hold.hold_mode == "long_lived":
            remaining = (hold.expected_release_at or 0) - asyncio.get_running_loop().time()
            advice = remaining if remaining > 0 else _long_lived_retry_after_seconds()
            holder_id = hold.state.operation_id
            raise MutationSerializationConflictError(
                f"Mutation region is held by long-lived operation '{holder_id}'; no write was attempted. "
                f"Retry after about {advice:g}s; the holder may still be running.",
                retry_after=advice, contended_keys=keys, holder_kind="long_lived",
                holder_id=holder_id, reason="long_lived_holder",
            )
        blockers.update(keys)
    if any(_real_graph_region(r) for r in regions):
        from .carto_job_governance import read_interactive_carto_claims
        paths = state.client._write_governor.paths
        for claim in read_interactive_carto_claims(paths.jobs_root):
            if "_problem" in claim or claim["account_scope_id"] != paths.account_scope_id:
                continue
            overlap = mutation_regions_intersect_carto_claim(regions, claim, cache_by_id=snapshot.nodes_by_id, _chain_memo=chain_memo)
            if overlap is not None:
                advice = _long_lived_retry_after_seconds()
                claim_id, job_id = claim["claim_id"], claim["job_id"]
                raise MutationSerializationConflictError(
                    f"Mutation region overlaps active Cartographer job '{job_id}' (claim '{claim_id}'); "
                    f"no write was attempted. Retry after about {advice:g}s or check system.job.status.",
                    retry_after=advice, contended_keys=[region_display_key(overlap)],
                    holder_kind="carto_claim", holder_id=claim_id, reason="carto_claim",
                )
    return tuple(sorted(blockers))


def _wake_region_waiters() -> None:
    for waiter in _LOCKS.waiters:
        waiter.event.set()


def _release_region_hold(token, state) -> None:
    hold = _LOCKS.holders.get(token)
    if hold is None or hold.token is not token or hold.state is not state:
        return
    hold.released = True
    del _LOCKS.holders[token]
    state.holds.remove(hold)
    _wake_region_waiters()


async def _wait_for_region_change(waiter, *, deadline, timeout_seconds) -> None:
    remaining = deadline - asyncio.get_running_loop().time()
    try:
        await asyncio.wait_for(waiter.event.wait(), timeout=max(remaining, 0.0))
    except (asyncio.TimeoutError, TimeoutError):
        raise MutationSerializationTimeoutError(
            retry_after=2 * _governor_interval_seconds(), contended_keys=list(waiter.blockers),
            timeout_seconds=timeout_seconds,
        ) from None


# @beacon[
#   id=mutation-locks@acquire-region-set,
#   role=_acquire_region_set: sole raw all-or-none acquisition primitive,
#   slice_labels=mutation-serialization,mci-lock-plane,
#   kind=ast,
#   comment=Refreshes the injected ownership proof before every blocker decision including wakes; scans complete typed sets and installs one opaque token synchronously under the original ticket Event and deadline; conflict-FIFO permits disjoint work and pending tickets never obstruct the closed nested fresh-root completion edges.,
# ]
async def _acquire_region_set(
    regions, *, snapshot, state, deadline, timeout_seconds, hold_mode, expected_release_at,
    refresh_proof,
) -> _RegionAcquireResult:
    waiter = None
    try:
        while True:
            regions, snapshot = await refresh_proof(regions, snapshot)
            if waiter is not None:
                waiter.regions, waiter.snapshot = regions, snapshot
            held = tuple(r for h in state.holds for r in h.regions)
            additions = tuple(r for r in regions if not _regions_cover_request(held, (r,), cache_by_id=snapshot.nodes_by_id))
            blockers = set(_scan_region_blockers(regions, snapshot=snapshot, state=state, waiter=waiter))
            # The caller inventory authorizes only covered or fresh nested
            # additions. Never wait behind tickets which may depend on us.
            if additions and not state.holds:
                for earlier in _LOCKS.waiters:
                    if earlier is waiter:
                        break
                    try:
                        blockers.update(region_display_key(r) for r in regions if any(
                            regions_intersect(r, pending, cache_by_id=snapshot.nodes_by_id)
                            for pending in earlier.regions
                        ))
                    except MutationRegionError:
                        # A pending request is not ownership. Wake it to prove
                        # its own topology, never refuse unrelated work for it.
                        earlier.event.set()
            if not blockers:
                hold = None
                if additions:
                    hold = _RegionHold(object(), state, additions, state.client, hold_mode, expected_release_at)
                    _LOCKS.holders[hold.token] = hold
                    state.holds.append(hold)
                return _RegionAcquireResult(hold, regions, snapshot, tuple(waiter.waits) if waiter else ())
            if waiter is None:
                waiter = _RegionWaiter(_LOCKS.next_ticket, state, regions, snapshot, deadline)
                _LOCKS.next_ticket += 1
                _LOCKS.waiters.append(waiter)
            waiter.blockers = tuple(sorted(blockers))
            waiter.event.clear()
            started = asyncio.get_running_loop().time()
            await _wait_for_region_change(waiter, deadline=deadline, timeout_seconds=timeout_seconds)
            elapsed = max(asyncio.get_running_loop().time() - started, 0.0)
            waiter.waits.extend((key, elapsed if index == 0 else 0.0) for index, key in enumerate(waiter.blockers))
    finally:
        if waiter is not None:
            _LOCKS.waiters.remove(waiter)
            _wake_region_waiters()


def _public_region_error(exc: MutationRegionError) -> MutationRegionError:
    advice = 2 * _governor_interval_seconds()
    if exc.reason == "unresolvable_region":
        region = exc.region
        display = region_display_key(region) if isinstance(region, MutationRegion) else str(region or "unknown")[:8]
        message = (
            f"Cannot place mutation region '{display}' in the current cache view; no write was attempted. "
            f"Run system.cache.refresh, then retry after {advice:g}s. Refusing unproved containment "
            "prevents one MCP writer silently overwriting another."
        )
    elif exc.reason == "unstable_topology":
        message = (
            "Mutation topology changed again during admission; no write was attempted. "
            f"Re-read the target and retry after {advice:g}s. Refusing a stale region prevents "
            "one MCP writer silently overwriting another."
        )
    else:
        message = (
            f"Cannot acquire a typed mutation region ({exc}); no write was attempted. Resolve "
            "non-special handles to full UUIDs and retry. Refusing an unproved region prevents "
            "one MCP writer silently overwriting another."
        )
    return MutationRegionError(message, reason=exc.reason, retry_after=advice, region=exc.region)


# @beacon[
#   id=mutation-locks@mutation-region-locks,
#   role=mutation_region_locks: sole production ADOPT LOCK REVALIDATE door,
#   slice_labels=mutation-serialization,mci-lock-plane,
#   kind=ast,
#   comment=Derives pure typed factories on current proof views before initial derivation and every raw blocker decision or wake; post-grant view-identity advance still rescans every holder and claim with at most one replacement under the original budget; only first execution admission installs and finally releases exact additions.,
# ]
@asynccontextmanager
async def mutation_region_locks(
    *, client, operation_label: str,
    region_factory: Callable[[OperationCacheSnapshot], Iterable[MutationRegion]],
    hold_mode: Literal["short", "long_lived"] = "short",
    expected_duration_seconds: float | None = None,
) -> AsyncIterator[MutationRegionGrant]:
    boundary = current_operation_cache(required=True)
    publisher = _authority_identity(client)
    if boundary.owner is not publisher or not isinstance(publisher, CacheViewPublisher):
        raise CacheViewError("typed-region acquisition requires this client's existing operation boundary")
    state = MUTATION_LOCK_STATE.get()
    if state is None or state.operation_id != boundary.operation_id or state.owner is not boundary.owner:
        state = _TaskLockState(boundary.operation_id, boundary.owner, client)
        MUTATION_LOCK_STATE.set(state)
    token = None
    events = []
    try:
        if hold_mode not in ("short", "long_lived"):
            raise MutationRegionError("mutation region: hold_mode must be short or long_lived")
        expected_release_at = None
        if hold_mode == "long_lived" and expected_duration_seconds is None:
            LOGGER.warning("Long-lived mutation hold has no duration estimate; using configured retry advice, never expiring ownership.")
        if expected_duration_seconds is not None:
            try:
                estimate = float(expected_duration_seconds)
                if not math.isfinite(estimate) or estimate <= 0 or isinstance(expected_duration_seconds, bool):
                    raise ValueError("invalid estimate")
                expected_release_at = asyncio.get_running_loop().time() + estimate
            except (ValueError, TypeError, OverflowError):
                LOGGER.warning("Invalid mutation hold-duration estimate; using configured retry advice, never expiring ownership.")
        async def refresh_proof(regions, proof):
            # Proof-only capture, not execution adoption/repinning. In the
            # unchanged case this coroutine neither suspends nor performs I/O.
            if publisher.capture() is proof.view:
                return regions, proof
            fresh = await rebase_during_admission(client, operation_label, install=False)
            return normalize_mutation_regions(region_factory(fresh)), fresh

        initial = await establish_admission_snapshot(client, operation_label)
        if state.depth or state.execution_finalized:
            initial = await rebase_during_admission(client, operation_label, install=False)
        regions, initial = await refresh_proof(None, initial)
        if regions is None:
            regions = normalize_mutation_regions(region_factory(initial))
        timeout_seconds = _acquire_timeout_seconds()
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        proof = initial
        for attempt in range(2):
            result = await _acquire_region_set(
                regions, snapshot=proof, state=state, deadline=deadline,
                timeout_seconds=timeout_seconds, hold_mode=hold_mode,
                expected_release_at=expected_release_at,
                refresh_proof=refresh_proof,
            )
            regions, proof = result.regions, result.snapshot
            token = result.hold.token if result.hold is not None else None
            events.extend(result.waits)
            if publisher.capture() is proof.view:
                break
            fresh = await rebase_during_admission(client, operation_label, install=False)
            requested = normalize_mutation_regions(region_factory(fresh))
            try:
                blockers = _scan_region_blockers(requested, snapshot=fresh, state=state, exclude_token=token)
                conflict = bool(blockers)
            except MutationSerializationConflictError:
                conflict = True
            changed = _identity(requested) != _identity(regions)
            if not changed and not conflict:
                proof, regions = fresh, requested
                if result.hold is not None:
                    # Preserve exact additions, not the whole covered request.
                    keys = set(_identity(result.hold.regions))
                    result.hold.regions = tuple(r for r in requested if (r.kind, r.key) in keys)
                break
            if token is not None:
                _release_region_hold(token, state)
                token = None
            if attempt:
                raise MutationRegionError("second relevant topology advance", reason="unstable_topology")
            proof, regions = fresh, requested
        if not state.depth and not state.execution_finalized:
            if current_operation_cache().view is not proof.view:
                await rebase_during_admission(client, operation_label, snapshot=proof, install=True)
            state.execution_finalized = True
        state.waits.extend(events)
        grant = object.__new__(MutationRegionGrant)
        grant._state = state
        grant._hold, grant._regions, grant._snapshot = result.hold, regions, proof
        grant._mode, grant._waits, grant._active = hold_mode, tuple(events), True
    except BaseException as exc:
        if token is not None:
            _release_region_hold(token, state)
        if isinstance(exc, MutationRegionError):
            raise _public_region_error(exc) from exc
        raise
    state.depth += 1
    try:
        yield grant
    finally:
        grant._active = False
        state.depth -= 1
        if token is not None:
            _release_region_hold(token, state)


# @beacon[
#   id=mutation-locks@acquire,
#   slice_labels=mutation-serialization,mci-lock-plane,
#   kind=ast,
#   comment=Exact-node compatibility delegate only: resolves no handles and owns no registry or wait logic; requires the same existing client boundary and enters the single typed-region orchestrator.,
# ]
@asynccontextmanager
async def mutation_node_locks(*uuids: str, client, operation_label: str = "mutation_node_locks") -> AsyncIterator[MutationRegionGrant]:
    async with mutation_region_locks(
        client=client, operation_label=operation_label,
        region_factory=lambda snapshot: tuple(build_region_exact_node(key, cache_by_id=snapshot.nodes_by_id) for key in uuids),
    ) as grant:
        yield grant


def held_mutation_lock_regions() -> tuple[MutationRegion, ...]:
    state = MUTATION_LOCK_STATE.get()
    if state is None:
        return ()
    unique = {(r.kind, r.key): r for hold in state.holds for r in hold.regions}
    return tuple(sorted(unique.values(), key=lambda r: r.sort_key()))


# @beacon[
#   id=mutation-locks@registry-held-regions,
#   role=registry_held_regions: immutable actual-holder observation,
#   slice_labels=mutation-serialization,mci-lock-plane,
#   kind=ast,
#   comment=Deduplicates typed held identities without rejecting historical chain differences; real graph owners must share one cache publisher whose current view is captured once synchronously; pending requests never appear.,
# ]
def registry_held_regions() -> RegistryMutationRegions:
    unique = {(r.kind, r.key): r for hold in _LOCKS.holders.values() for r in hold.regions}
    regions = tuple(sorted(unique.values(), key=lambda r: r.sort_key()))
    authorities = {hold.state.owner for hold in _LOCKS.holders.values() if any(_real_graph_region(r) for r in hold.regions)}
    if not authorities:
        return RegistryMutationRegions(regions, None, True)
    if len(authorities) != 1 or not all(isinstance(owner, CacheViewPublisher) for owner in authorities):
        return RegistryMutationRegions(regions, None, False)
    return RegistryMutationRegions(regions, next(iter(authorities)).capture(), True)


# @beacon[
#   id=mutation-locks@held-keys,
#   slice_labels=mutation-serialization,mci-lock-plane,
#   kind=ast,
#   comment=Read-only diagnostic UUID projection of this logical owner's actual holds; omits AP/special identities and never proves ownership or reports pending requests.,
# ]
def held_mutation_lock_keys() -> frozenset[str]:
    state = MUTATION_LOCK_STATE.get()
    return state.held if state is not None else frozenset()


# @beacon[
#   id=mutation-locks@registry-held-keys,
#   slice_labels=mutation-serialization,mci-lock-plane,
#   kind=ast,
#   comment=Direct diagnostic UUID projection of actual typed registry entries without a view capture; N06's named drain observer uses it, not CARTO admission; AP/special-only holds are deliberately absent.,
# ]
def registry_held_keys() -> frozenset[str]:
    return frozenset(r.key for hold in _LOCKS.holders.values() for r in hold.regions if _real_graph_region(r))
