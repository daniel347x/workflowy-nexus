"""S05 short mutation leases — the second governance class (typed semantic regions).

One atomic lease-set artifact per transaction over TYPED regions
(``exact_node`` / ``child_set`` / ``subtree`` / ``ap_core``), sharing the
audited CARTO/Q3 ownership substrate while deliberately omitting CARTO's
freshness admission, cooldown, and identical-request dedupe (S05 §1).

Load-bearing contracts implemented here:

- **Typed semantic regions are the authority** (invariant 3): mutation
  overlap is defined over the four region kinds — never broad disk paths
  and never an untyped ancestor rule.  Persisted ancestor chains are
  ACQUISITION-TIME EVIDENCE/diagnostics only (A1): every admission decision
  rehydrates the CURRENT chain for each live region key from the admitting
  operation's adopted view and FAILS CLOSED on an unresolvable key.
- **One lease-set artifact per transaction** (invariant 5): all-or-none
  acquisition, canonical sorted duplicate-free region tuple, one lifecycle
  phase — phase state can never split across files.
- **Durable write-ahead phase ordering** (invariants 6/7):
  ``acquired -> sent -> verified -> journaled`` is monotonic; ``sent`` is
  durably fsynced BEFORE any network mutation (a failed phase write means
  DO NOT SEND); ``journaled`` requires exact durable journal proof.
- **Phase-aware dead-owner recovery** (invariant 9): dead at ``acquired``
  reaps clean; dead with a durably journaled transaction reaps clean; dead
  at ``sent``/``verified`` (or unproven ``journaled``) persists
  ``barrier_required=true`` and yields a recovery plan — the post-lock
  advance publishes S04's hard barrier (reason
  ``lease_owner_died_after_send``) before ownership may disappear.
- **barrier_required global equivalence** (invariant 10, §9.4):
  :func:`mutation_barrier_required_tokens` is the ONE narrow read-only
  hard-stop-equivalence inspector (H1); S04's sole ``hard_stop_state``
  predicate treats its results as equivalent to the hard barrier.
- **Symmetric CARTO interoperation** (invariant 13, §11): refuse with short
  ``retry_after`` in both directions; no hidden queue, no dedupe, no
  cooldown.
- **Bounded lease-vs-lease waiting** (invariant 14, §7.3): routine
  short-vs-short same-region contention serializes through cancel-aware
  polling OUTSIDE ``admission.mutex`` — an adapter around repeated small
  admission transactions, never a change to the refuse-only Q3 substrate.

This module imports the governance substrate (``carto_job_governance``) and
the coherence package eagerly; the substrate instead imports THIS module
lazily inside the shared sweep / admission authority (circular safety — the
same pattern the substrate already uses for ``coherence.errors``).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import os
import re
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from . import carto_job_governance as gov
from .carto_job_governance import (
    DEFAULT_MUTEX_WAIT_SECONDS,
    CleanupAttemptResult,
    GovernanceError,
    atomic_write_json,
    current_process_identity,
    governance_paths,
)
from .coherence.barrier import hard_stop_state, raise_global_dirty_barrier_async
from .coherence.journal_store import _read_record_file
from .coherence.paths import CoherencePaths, coherence_paths
from .coherence.schema import read_manifest

LOGGER = logging.getLogger(__name__)

MUTATION_LEASE_SCHEMA_VERSION = 1
MUTATION_LEASE_PHASES = frozenset({"acquired", "sent", "verified", "journaled"})
_PHASE_ORDER = {"acquired": 0, "sent": 1, "verified": 2, "journaled": 3}
_REGION_KINDS = frozenset({"exact_node", "child_set", "subtree", "ap_core"})
# Frozen canonical multi-key acquisition order (§5.2): the cross-process
# deterministic ordering S10/S12 inherit for deadlock freedom.
_REGION_KIND_ORDER = {"ap_core": 0, "child_set": 1, "exact_node": 2, "subtree": 3}
_OWNER_KINDS = frozenset({"process", "detached_worker", "system"})
_HOLD_MODES = frozenset({"short", "long_lived"})
_RELEASE_DISPOSITIONS = frozenset(
    {"journaled", "nothing_sent", "conclusively_not_committed", "hard_barrier_established"}
)
_PERSISTED_CORE_RE = re.compile(r"^[A-Z0-9]{3,}$")
_HEX_32_RE = re.compile(r"^[0-9a-f]{32}$")

LEASE_OWNER_DIED_AFTER_SEND = "lease_owner_died_after_send"


# ---------------------------------------------------------------------------
# Error taxonomy (§4.1) — rooted in the audited governance errors
# ---------------------------------------------------------------------------


class MutationRegionError(GovernanceError):
    """Malformed/unresolvable typed region (including an unresolvable live key)."""

    code = "mutation_region_error"


class MutationLeaseAcquisitionError(GovernanceError):
    """All-or-none lease-set artifact creation failed before any mutation."""

    code = "mutation_lease_acquisition_failed"

    def __init__(
        self,
        message: str,
        *,
        created_paths: Sequence[str] = (),
        residual_paths: Sequence[str] = (),
    ) -> None:
        self.created_paths = tuple(created_paths)
        self.residual_paths = tuple(residual_paths)
        super().__init__(message)


class MutationLeaseConflictError(GovernanceError):
    """An overlapping CARTO claim or mutation lease blocks acquisition."""

    code = "overlap_conflict"

    def __init__(
        self,
        message: str,
        *,
        conflict: Mapping[str, Any] | None = None,
        retry_after: float | None = None,
        waitable: bool = False,
    ) -> None:
        self.conflict = dict(conflict or {})
        self.retry_after = retry_after
        self.waitable = bool(waitable)
        super().__init__(message)


class MutationLeasePhaseError(GovernanceError):
    """Illegal/regressive phase transition, missing durability evidence, or a
    release disposition whose preconditions are not met."""

    code = "mutation_lease_phase_error"


class MutationLeaseReleaseError(GovernanceError):
    """A live owner could not exact-token release after bounded retry."""

    code = "mutation_lease_release_failed"

    def __init__(self, message: str, *, artifact_paths: Sequence[str] = ()) -> None:
        self.artifact_paths = tuple(str(path) for path in artifact_paths)
        super().__init__(message, path=self.artifact_paths[0] if self.artifact_paths else None)


class MutationLeaseFootprintChangedError(GovernanceError):
    """ADOPT->LEASE->REVALIDATE: the derived region set changed repeatedly."""

    code = "mutation_lease_footprint_changed"


class MutationBarrierRequiredError(GovernanceError):
    """Uncertain dead-owner state is retained and globally hard-stopping (A2)."""

    code = "barrier_required"

    def __init__(
        self,
        message: str,
        *,
        recovery_plans: Sequence[Mapping[str, Any]] = (),
        blocking_artifacts: Sequence[str] = (),
    ) -> None:
        self.recovery_plans = [dict(plan) for plan in recovery_plans]
        self.blocking_artifacts = tuple(str(path) for path in blocking_artifacts)
        super().__init__(
            message,
            path=self.blocking_artifacts[0] if self.blocking_artifacts else None,
        )


class MutationLeaseUnclassifiableError(GovernanceError):
    """A mutation-lease artifact cannot safely be decoded (preserved fail-closed)."""

    code = "governance_state_unclassifiable"


# ---------------------------------------------------------------------------
# Governance configuration resolution (config-less test doubles get defaults)
# ---------------------------------------------------------------------------


def _governance_config() -> Any:
    """Resolve the shared GovernanceConfiguration; defaults when unconfigured."""

    try:
        from .config import get_server_config

        return get_server_config().governance
    except Exception:  # noqa: BLE001 — tests/detached contexts without config
        from .models.config import GovernanceConfiguration

        return GovernanceConfiguration()


# ---------------------------------------------------------------------------
# Typed semantic regions (§5)
# ---------------------------------------------------------------------------


def _validate_uuid_text(value: Any, label: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        raise MutationRegionError(f"mutation region: {label} must be nonempty")
    return raw


def normalize_ap_core(value: Any) -> str:
    """Normalize a supplied AP-ID handle to its uppercase base36 core.

    INPUT normalization delegates to the existing AP-ID normalizer (§5.1) —
    lazily imported so the lease substrate never drags the client modules
    into the governance sweep path.  Invalid input fails closed.
    """

    from .client.api_client_nexus import _normalize_ap_id_input

    core = _normalize_ap_id_input(str(value or ""))
    if core is None:
        raise MutationRegionError(f"mutation region: invalid AP core {value!r}")
    return core


def rehydrate_ancestor_chain(
    key_uuid: str, cache_by_id: Mapping[str, Mapping[str, Any]]
) -> tuple[str, ...]:
    """Rebuild the CURRENT region-key-first ancestor chain from one adopted view.

    The ONE audited fail-closed ancestor walk (``compute_footprint`` A1)
    remains the authority — cycle-guarded, complete-to-vault, fail closed on
    a missing ancestor.  A stored chain is never consulted here (A1).
    """

    try:
        footprint = gov.compute_footprint(None, str(key_uuid), cache_by_id, kind="file")
    except gov.FootprintUnresolvableError as exc:
        raise MutationRegionError(
            f"mutation region: live key {key_uuid!r} is unresolvable in the "
            f"admitting operation's current adopted view: {exc}"
        ) from exc
    return tuple(footprint["ancestor_chain"])


@dataclass(frozen=True)
# @beacon[
#   id=auto-beacon@MutationRegion-54et,
#   role=MutationRegion,
#   slice_labels=mci-lease-ontology,
#   kind=ast,
# ]
class MutationRegion:
    """One typed semantic region (§5.1 closed union, schema v1).

    ``ancestor_chain`` is region-key-first (H2e): the region's own
    node/parent/root UUID first, then successive parents through the vault
    root.  It records topology AT ACQUISITION for evidence/diagnostics; it
    is never the containment authority at a later admission (A1 — chains
    are rehydrated from the admitting operation's current adopted view).
    ``ap_core`` carries no graph chain.
    """

    kind: str
    node_uuid: str | None = None
    parent_uuid: str | None = None
    root_uuid: str | None = None
    core: str | None = None
    ancestor_chain: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.kind not in _REGION_KINDS:
            raise MutationRegionError(f"mutation region: unknown kind {self.kind!r}")
        if self.kind == "ap_core":
            if not isinstance(self.core, str) or not _PERSISTED_CORE_RE.fullmatch(self.core):
                raise MutationRegionError(
                    "mutation region: ap_core core must be uppercase base36 (>=3 chars)"
                )
            for absent in ("node_uuid", "parent_uuid", "root_uuid"):
                if getattr(self, absent) is not None:
                    raise MutationRegionError(f"mutation region: ap_core carries no {absent}")
            if self.ancestor_chain:
                raise MutationRegionError("mutation region: ap_core carries no ancestor chain")
            return
        key_field = {"exact_node": "node_uuid", "child_set": "parent_uuid", "subtree": "root_uuid"}[
            self.kind
        ]
        key_value = getattr(self, key_field)
        if not isinstance(key_value, str) or not key_value:
            raise MutationRegionError(f"mutation region: {self.kind} requires {key_field}")
        for other in ("node_uuid", "parent_uuid", "root_uuid"):
            if other != key_field and getattr(self, other) is not None:
                raise MutationRegionError(
                    f"mutation region: {self.kind} carries no {other}"
                )
        if self.core is not None:
            raise MutationRegionError(f"mutation region: {self.kind} carries no core")
        if (
            not isinstance(self.ancestor_chain, tuple)
            or not self.ancestor_chain
            or not all(isinstance(item, str) and item for item in self.ancestor_chain)
        ):
            raise MutationRegionError(
                f"mutation region: {self.kind} requires a nonempty ancestor chain"
            )
        if self.ancestor_chain[0] != key_value:
            raise MutationRegionError(
                "mutation region: ancestor chain must be region-key-first (H2e)"
            )

    @property
    def key(self) -> str:
        """The region's identity key (graph UUID or normalized AP core)."""

        if self.kind == "ap_core":
            return str(self.core)
        return str(getattr(self, {"exact_node": "node_uuid", "child_set": "parent_uuid", "subtree": "root_uuid"}[self.kind]))

    def sort_key(self) -> tuple[int, str]:
        return (_REGION_KIND_ORDER[self.kind], self.key)

    def to_dict(self) -> dict[str, Any]:
        if self.kind == "ap_core":
            return {"kind": "ap_core", "core": self.core}
        key_field = {"exact_node": "node_uuid", "child_set": "parent_uuid", "subtree": "root_uuid"}[
            self.kind
        ]
        return {
            "kind": self.kind,
            key_field: getattr(self, key_field),
            "ancestor_chain": list(self.ancestor_chain),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> MutationRegion:
        if not isinstance(payload, Mapping):
            raise MutationRegionError("mutation region: payload must be an object")
        kind = payload.get("kind")
        if kind == "ap_core":
            allowed = {"kind", "core"}
        elif kind in {"exact_node", "child_set", "subtree"}:
            allowed = {
                "kind",
                {"exact_node": "node_uuid", "child_set": "parent_uuid", "subtree": "root_uuid"}[kind],
                "ancestor_chain",
            }
        else:
            raise MutationRegionError(f"mutation region: unknown kind {kind!r}")
        extra = sorted(set(payload) - allowed)
        if extra:
            raise MutationRegionError(f"mutation region: unknown keys fail closed: {extra}")
        chain = payload.get("ancestor_chain", ())
        return cls(
            kind=str(kind),
            node_uuid=payload.get("node_uuid"),
            parent_uuid=payload.get("parent_uuid"),
            root_uuid=payload.get("root_uuid"),
            core=payload.get("core"),
            ancestor_chain=tuple(chain) if isinstance(chain, (list, tuple)) else (),
        )


def build_region_exact_node(
    node_uuid: str, *, cache_by_id: Mapping[str, Mapping[str, Any]]
) -> MutationRegion:
    key = _validate_uuid_text(node_uuid, "node_uuid")
    return MutationRegion(
        kind="exact_node",
        node_uuid=key,
        ancestor_chain=rehydrate_ancestor_chain(key, cache_by_id),
    )


def build_region_child_set(
    parent_uuid: str, *, cache_by_id: Mapping[str, Mapping[str, Any]]
) -> MutationRegion:
    key = _validate_uuid_text(parent_uuid, "parent_uuid")
    return MutationRegion(
        kind="child_set",
        parent_uuid=key,
        ancestor_chain=rehydrate_ancestor_chain(key, cache_by_id),
    )


def build_region_subtree(
    root_uuid: str, *, cache_by_id: Mapping[str, Mapping[str, Any]]
) -> MutationRegion:
    key = _validate_uuid_text(root_uuid, "root_uuid")
    return MutationRegion(
        kind="subtree",
        root_uuid=key,
        ancestor_chain=rehydrate_ancestor_chain(key, cache_by_id),
    )


def build_region_ap_core(core: Any) -> MutationRegion:
    return MutationRegion(kind="ap_core", core=normalize_ap_core(core))


# @beacon[
#   id=auto-beacon@normalize_mutation_regions-9iz6,
#   role=normalize_mutation_regions,
#   slice_labels=mci-lease-ontology,
#   kind=ast,
# ]
def normalize_mutation_regions(
    regions: Iterable[MutationRegion | Mapping[str, Any]],
) -> tuple[MutationRegion, ...]:
    """Canonical all-or-none region normalization (§5.2).

    Validates every region, collapses byte-identical duplicates, rejects
    conflicting duplicate payloads, and returns the canonical sorted tuple
    (ap_core, child_set, exact_node, subtree; then by key).  The same order
    is persisted in the artifact and returned in the handle.
    """

    normalized: dict[tuple[int, str], MutationRegion] = {}
    for region in regions:
        candidate = (
            region
            if isinstance(region, MutationRegion)
            else MutationRegion.from_dict(region)
        )
        key = candidate.sort_key()
        existing = normalized.get(key)
        if existing is not None and existing != candidate:
            raise MutationRegionError(
                f"mutation regions: conflicting duplicate payloads for {candidate.kind}:{candidate.key}"
            )
        normalized[key] = candidate
    if not normalized:
        raise MutationRegionError("mutation regions: at least one region is required")
    return tuple(normalized[key] for key in sorted(normalized))


# ---------------------------------------------------------------------------
# Region intersection (§5.3 truth table) + CARTO claim intersection (§11.1)
# ---------------------------------------------------------------------------


def _chain_for(key_uuid: str, cache_by_id: Mapping[str, Mapping[str, Any]] | None) -> tuple[str, ...]:
    if cache_by_id is None:
        raise MutationRegionError(
            "mutation region containment requires the admitting operation's "
            "current adopted view (cache_by_id); stored chains are never an "
            "allow-decision authority (A1)"
        )
    return rehydrate_ancestor_chain(key_uuid, cache_by_id)


# @beacon[
#   id=auto-beacon@regions_intersect-7sfh,
#   role=regions_intersect,
#   slice_labels=mci-lease-ontology,
#   kind=ast,
# ]
def regions_intersect(
    a: MutationRegion,
    b: MutationRegion,
    *,
    cache_by_id: Mapping[str, Mapping[str, Any]] | None = None,
) -> bool:
    """The symmetric §5.3 region-intersection truth table.

    Equality rows are pure over region keys.  Containment rows rehydrate
    CURRENT ancestor chains from ``cache_by_id`` (A1) and fail closed when
    it is absent or a key is unresolvable.  ``exact_node`` vs ``child_set``
    NEVER intersects (content and child-order effects commute under Axiom
    7); ``ap_core`` never intersects a graph region.
    """

    if a.kind == "ap_core" or b.kind == "ap_core":
        return a.kind == b.kind == "ap_core" and a.core == b.core
    if a.kind == "exact_node" and b.kind == "exact_node":
        return a.node_uuid == b.node_uuid
    if a.kind == "child_set" and b.kind == "child_set":
        return a.parent_uuid == b.parent_uuid
    if {a.kind, b.kind} == {"exact_node", "child_set"}:
        return False
    # At least one subtree: containment rows (rehydrated, fail closed).
    # A1: EVERY participating live key's current chain is rehydrated — an
    # unresolvable key on EITHER side fails closed, never answers from the
    # stale stored chain.
    if a.kind == "subtree" and b.kind in {"exact_node", "child_set"}:
        _chain_for(str(a.root_uuid), cache_by_id)  # validates the subtree key
        return str(a.root_uuid) in _chain_for(b.key, cache_by_id)
    if b.kind == "subtree" and a.kind in {"exact_node", "child_set"}:
        _chain_for(str(b.root_uuid), cache_by_id)  # validates the subtree key
        return str(b.root_uuid) in _chain_for(a.key, cache_by_id)
    if a.kind == "subtree" and b.kind == "subtree":
        return str(a.root_uuid) in _chain_for(str(b.root_uuid), cache_by_id) or str(
            b.root_uuid
        ) in _chain_for(str(a.root_uuid), cache_by_id)
    return False


def regions_conflict_details(
    regions_a: Sequence[MutationRegion],
    regions_b: Sequence[MutationRegion],
    *,
    cache_by_id: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """First canonical conflicting pair across two region sets, or None."""

    for left in normalize_mutation_regions(regions_a):
        for right in normalize_mutation_regions(regions_b):
            if regions_intersect(left, right, cache_by_id=cache_by_id):
                return {
                    "region_a": left.to_dict(),
                    "region_b": right.to_dict(),
                    "conflicting_regions_a": [r.to_dict() for r in normalize_mutation_regions(regions_a)][:8],
                    "conflicting_regions_b": [r.to_dict() for r in normalize_mutation_regions(regions_b)][:8],
                }
    return None


# @beacon[
#   id=auto-beacon@mutation_regions_intersect_carto_claim-tz0u,
#   role=mutation_regions_intersect_carto_claim,
#   slice_labels=mci-lease-ontology,
#   kind=ast,
# ]
def mutation_regions_intersect_carto_claim(
    regions: Sequence[MutationRegion],
    claim: Mapping[str, Any],
    *,
    cache_by_id: Mapping[str, Mapping[str, Any]] | None = None,
) -> MutationRegion | None:
    """The §11.1 mutation-region vs CARTO-claim footprint intersection.

    Returns the first conflicting region, or None.  ``claim`` is any mapping
    carrying ``root_uuid`` (a live claim artifact or a CARTO admission
    candidate footprint).  Every chain is rehydrated from ``cache_by_id``
    (A1 — for BOTH the lease region keys and the claim root key); AP-core
    alone never overlaps a CARTO claim.
    """

    claim_root = str(claim.get("root_uuid") or "")
    if not claim_root:
        raise MutationRegionError("carto claim overlap: claim lacks root_uuid")
    # A1: the claim root is a live region key too — rehydrate its CURRENT
    # chain once (existence-validated, fail closed), and rehydrate every
    # lease region key's chain per comparison.
    claim_chain = _chain_for(claim_root, cache_by_id)
    for region in normalize_mutation_regions(regions):
        if region.kind == "ap_core":
            continue
        region_chain = _chain_for(region.key, cache_by_id)
        if region.kind in {"exact_node", "child_set"}:
            # claim root is X or appears in X's (rehydrated) ancestor chain.
            if claim_root == region.key or claim_root in region_chain:
                return region
            continue
        # subtree S: claim root within S (S.root in claim's chain), or S
        # within claim root (claim root in S's chain).
        if claim_root in region_chain or str(region.root_uuid) in claim_chain:
            return region
    return None


# ---------------------------------------------------------------------------
# Mutation lease-set artifact (§6)
# ---------------------------------------------------------------------------


def _require_lease_str(payload: Mapping[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value:
        raise MutationLeaseUnclassifiableError(f"mutation lease: {key} must be a nonempty string")
    return value


def _require_lease_bool(payload: Mapping[str, Any], key: str) -> bool:
    value = payload.get(key)
    if not isinstance(value, bool):
        raise MutationLeaseUnclassifiableError(f"mutation lease: {key} must be a boolean")
    return value


def _validate_lease_timestamp(value: Any, key: str) -> str:
    try:
        gov._parse_time(value)
    except Exception as exc:
        raise MutationLeaseUnclassifiableError(
            f"mutation lease: {key} is not a valid timestamp: {exc}"
        ) from exc
    return str(value)


@dataclass(frozen=True)
# @beacon[
#   id=auto-beacon@MutationLeaseSet-5dr7,
#   role=MutationLeaseSet,
#   slice_labels=mci-lease-ontology,
#   kind=ast,
# ]
class MutationLeaseSet:
    """The ONE atomic lease-set artifact for one transaction (§6.2, schema v1).

    No TTL, expires-at, heartbeat, cooldown, or dedupe key exists (invariant
    19): clock-independent owner-incarnation identity (start ticks + boot id,
    U01) and the exact phase — never age — control recovery.  The legacy
    ``owner_pid_create_time`` epoch float is write-only provenance, never
    consulted as authority.
    """

    schema_version: int
    lease_id: str
    transaction_id: str
    account_scope_id: str
    owner_pid: int
    owner_pid_create_time: float
    owner_kind: str
    operation_kind: str
    hold_mode: str
    phase: str
    regions: tuple[MutationRegion, ...]
    barrier_required: bool
    journal_sequence: int | None
    journal_transaction_id: str | None
    created_at: str
    updated_at: str
    # F1 (S05 Remediation Chain 3, Round 2): ADDITIVE-OPTIONAL completed-
    # refresh coverage evidence (both None when uncovered).  Written onto a
    # RETAINED artifact by the full-refresh exact-token clearing when its
    # deletion failed, so a later stale recovery retry can verify that this
    # exact lease was covered by that epoch even after
    # refresh_publication.json has rotated to a newer (compat-patch/
    # checkpoint) claim — the claim-carried coverage the barrier guard
    # consults is then gone, but this artifact-carried evidence survives.
    covered_by_epoch_id: str | None = None
    covered_at: str | None = None
    # U01: ADDITIVE-OPTIONAL clock-independent owner identity (both None on
    # pre-upgrade artifacts — such LEGACY artifacts fail closed: never reaped
    # while their pid exists, epoch never consulted).
    owner_start_ticks: int | None = None
    owner_boot_id: str | None = None

    _KEYS = (
        "schema_version",
        "lease_id",
        "transaction_id",
        "account_scope_id",
        "owner_pid",
        "owner_pid_create_time",
        "owner_kind",
        "operation_kind",
        "hold_mode",
        "phase",
        "regions",
        "barrier_required",
        "journal_sequence",
        "journal_transaction_id",
        "created_at",
        "updated_at",
        "covered_by_epoch_id",
        "covered_at",
        "owner_start_ticks",
        "owner_boot_id",
    )

    def __post_init__(self) -> None:
        if isinstance(self.schema_version, bool) or self.schema_version != MUTATION_LEASE_SCHEMA_VERSION:
            raise MutationLeaseUnclassifiableError(
                f"mutation lease: schema_version must be {MUTATION_LEASE_SCHEMA_VERSION}"
            )
        for label, value in (("lease_id", self.lease_id), ("transaction_id", self.transaction_id)):
            if not isinstance(value, str) or not _HEX_32_RE.fullmatch(value):
                raise MutationLeaseUnclassifiableError(
                    f"mutation lease: {label} must be 32 lowercase hex characters"
                )
        if not isinstance(self.account_scope_id, str) or not _HEX_32_RE.fullmatch(self.account_scope_id):
            raise MutationLeaseUnclassifiableError(
                "mutation lease: account_scope_id must be 32 lowercase hex characters"
            )
        if not isinstance(self.owner_pid, int) or isinstance(self.owner_pid, bool) or self.owner_pid <= 0:
            raise MutationLeaseUnclassifiableError("mutation lease: invalid owner_pid")
        if (
            not isinstance(self.owner_pid_create_time, (int, float))
            or isinstance(self.owner_pid_create_time, bool)
            or not math.isfinite(float(self.owner_pid_create_time))
        ):
            raise MutationLeaseUnclassifiableError("mutation lease: invalid owner_pid_create_time")
        if self.owner_kind not in _OWNER_KINDS:
            raise MutationLeaseUnclassifiableError(
                f"mutation lease: owner_kind must be one of {sorted(_OWNER_KINDS)}"
            )
        if not isinstance(self.operation_kind, str) or not self.operation_kind:
            raise MutationLeaseUnclassifiableError("mutation lease: operation_kind must be nonempty")
        if self.hold_mode not in _HOLD_MODES:
            raise MutationLeaseUnclassifiableError(
                f"mutation lease: hold_mode must be one of {sorted(_HOLD_MODES)}"
            )
        if self.phase not in MUTATION_LEASE_PHASES:
            raise MutationLeaseUnclassifiableError(
                f"mutation lease: phase must be one of {sorted(MUTATION_LEASE_PHASES)}"
            )
        canonical = normalize_mutation_regions(self.regions)
        if tuple(canonical) != tuple(self.regions):
            raise MutationLeaseUnclassifiableError(
                "mutation lease: regions must be canonical, sorted, and duplicate-free"
            )
        if not isinstance(self.barrier_required, bool):
            raise MutationLeaseUnclassifiableError("mutation lease: barrier_required must be a boolean")
        if self.phase == "journaled":
            if (
            isinstance(self.journal_sequence, bool)
            or not isinstance(self.journal_sequence, int)
            or self.journal_sequence is None
            or self.journal_sequence < 1
            ):
                raise MutationLeaseUnclassifiableError(
                    "mutation lease: journaled phase requires journal_sequence >= 1"
                )
            if not isinstance(self.journal_transaction_id, str) or not self.journal_transaction_id:
                raise MutationLeaseUnclassifiableError(
                    "mutation lease: journaled phase requires journal_transaction_id"
                )
        else:
            if self.journal_sequence is not None or self.journal_transaction_id is not None:
                raise MutationLeaseUnclassifiableError(
                    "mutation lease: journal evidence is null before the journaled phase"
                )
        _validate_lease_timestamp(self.created_at, "created_at")
        _validate_lease_timestamp(self.updated_at, "updated_at")
        # F1 (S05 Remediation Chain 3, Round 2): the coverage-evidence pair
        # is all-or-nothing — the covering epoch id (32-hex) plus its
        # recording timestamp.
        if self.covered_by_epoch_id is None:
            if self.covered_at is not None:
                raise MutationLeaseUnclassifiableError(
                    "mutation lease: covered_at requires covered_by_epoch_id"
                )
        else:
            if not isinstance(self.covered_by_epoch_id, str) or not _HEX_32_RE.fullmatch(
                self.covered_by_epoch_id
            ):
                raise MutationLeaseUnclassifiableError(
                    "mutation lease: covered_by_epoch_id must be 32 lowercase hex characters"
                )
            if self.covered_at is None:
                raise MutationLeaseUnclassifiableError(
                    "mutation lease: covered_by_epoch_id requires covered_at"
                )
            _validate_lease_timestamp(self.covered_at, "covered_at")
        # U01: additive-optional stable identity — int >= 0 or None; non-empty
        # str or None.
        if self.owner_start_ticks is not None and (
            isinstance(self.owner_start_ticks, bool)
            or not isinstance(self.owner_start_ticks, int)
            or self.owner_start_ticks < 0
        ):
            raise MutationLeaseUnclassifiableError(
                "mutation lease: owner_start_ticks must be a non-negative integer or null"
            )
        if self.owner_boot_id is not None and (
            not isinstance(self.owner_boot_id, str) or not self.owner_boot_id
        ):
            raise MutationLeaseUnclassifiableError(
                "mutation lease: owner_boot_id must be a nonempty string or null"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "lease_id": self.lease_id,
            "transaction_id": self.transaction_id,
            "account_scope_id": self.account_scope_id,
            "owner_pid": self.owner_pid,
            "owner_pid_create_time": float(self.owner_pid_create_time),
            "owner_kind": self.owner_kind,
            "operation_kind": self.operation_kind,
            "hold_mode": self.hold_mode,
            "phase": self.phase,
            "regions": [region.to_dict() for region in self.regions],
            "barrier_required": self.barrier_required,
            "journal_sequence": self.journal_sequence,
            "journal_transaction_id": self.journal_transaction_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "covered_by_epoch_id": self.covered_by_epoch_id,
            "covered_at": self.covered_at,
            "owner_start_ticks": self.owner_start_ticks,
            "owner_boot_id": self.owner_boot_id,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> MutationLeaseSet:
        if not isinstance(payload, Mapping):
            raise MutationLeaseUnclassifiableError("mutation lease: payload must be an object")
        version = payload.get("schema_version")
        if isinstance(version, bool) or not isinstance(version, int):
            raise MutationLeaseUnclassifiableError(
                "mutation lease: schema_version missing or not an integer"
            )
        if version != MUTATION_LEASE_SCHEMA_VERSION:
            raise MutationLeaseUnclassifiableError(
                f"mutation lease: unsupported schema_version {version}"
            )
        extra = sorted(set(payload) - set(cls._KEYS))
        if extra:
            raise MutationLeaseUnclassifiableError(
                f"mutation lease: unknown keys fail closed: {extra}"
            )
        regions = payload.get("regions")
        if not isinstance(regions, list) or not regions:
            raise MutationLeaseUnclassifiableError("mutation lease: regions must be a nonempty array")
        return cls(
            schema_version=version,
            lease_id=_require_lease_str(payload, "lease_id"),
            transaction_id=_require_lease_str(payload, "transaction_id"),
            account_scope_id=_require_lease_str(payload, "account_scope_id"),
            owner_pid=payload.get("owner_pid"),
            owner_pid_create_time=payload.get("owner_pid_create_time"),
            owner_kind=_require_lease_str(payload, "owner_kind"),
            operation_kind=_require_lease_str(payload, "operation_kind"),
            hold_mode=_require_lease_str(payload, "hold_mode"),
            phase=_require_lease_str(payload, "phase"),
            regions=tuple(MutationRegion.from_dict(entry) for entry in regions),
            barrier_required=_require_lease_bool(payload, "barrier_required"),
            journal_sequence=payload.get("journal_sequence"),
            journal_transaction_id=payload.get("journal_transaction_id"),
            created_at=_validate_lease_timestamp(payload.get("created_at"), "created_at"),
            updated_at=_validate_lease_timestamp(payload.get("updated_at"), "updated_at"),
            # F1 (Round 2): additive-optional — artifacts written before this
            # field existed read as uncovered (None).
            covered_by_epoch_id=payload.get("covered_by_epoch_id"),
            covered_at=payload.get("covered_at"),
            # U01: additive-optional — pre-upgrade artifacts read as legacy
            # (None) and fail closed at classification.
            owner_start_ticks=payload.get("owner_start_ticks"),
            owner_boot_id=payload.get("owner_boot_id"),
        )

    def with_updates(self, *, now: str | None = None, **changes: Any) -> MutationLeaseSet:
        unknown = sorted(set(changes) - set(self._KEYS))
        if unknown:
            raise MutationLeaseUnclassifiableError(
                f"mutation lease: cannot update unknown fields {unknown}"
            )
        payload = self.to_dict()
        created_at = payload["created_at"]
        payload.update(changes)
        payload["created_at"] = created_at  # phase updates preserve created_at (§6.2)
        payload["updated_at"] = now or gov.utc_now_iso()
        return MutationLeaseSet.from_dict(payload)


@dataclass(frozen=True)
class MutationLeaseHandle:
    """The public ownership token threaded to phase/release APIs (§4.1)."""

    lease_id: str
    transaction_id: str
    account_scope_id: str
    regions: tuple[MutationRegion, ...]
    hold_mode: str
    artifact_path: str

    @classmethod
    def from_lease(cls, lease: MutationLeaseSet, artifact_path: str | os.PathLike[str]) -> MutationLeaseHandle:
        return cls(
            lease_id=lease.lease_id,
            transaction_id=lease.transaction_id,
            account_scope_id=lease.account_scope_id,
            regions=lease.regions,
            hold_mode=lease.hold_mode,
            artifact_path=str(artifact_path),
        )


_TIMING_KEYS = (
    "adoption_ms",
    "region_derivation_ms",
    "admission_sweep_ms",
    "waited_ms",
    "phase_write_ms",
    "release_ms",
)


@dataclass(frozen=True)
class MutationLeaseTimingRecord:
    """§15.3 bounded internal production timing record (Chain 2, A3).

    ONE record type covers revalidated acquisition, phase transitions, and
    release; each surface populates only its own spans and leaves the rest
    at 0.0, so every emitted record carries ALL locked keys.  Internal
    diagnostics only — never a verbose payload on public MCP replies
    (S18 owns any verbose surface).
    """

    adoption_ms: float = 0.0
    region_derivation_ms: float = 0.0
    admission_sweep_ms: float = 0.0
    waited_ms: float = 0.0
    phase_write_ms: float = 0.0
    release_ms: float = 0.0

    def to_dict(self) -> dict[str, float]:
        return {key: float(getattr(self, key)) for key in _TIMING_KEYS}


def _emit_lease_timing(operation: str, record: MutationLeaseTimingRecord) -> None:
    """The ONE structured §15.3 timing log event (Chain 2, A3).

    Diagnostic-only: a logging failure must never break a mutation
    lifecycle, and there is no second timing authority anywhere.
    """

    try:
        LOGGER.info(
            "mutation_lease_timing operation=%s %s",
            operation,
            json.dumps(record.to_dict(), sort_keys=True),
        )
    except Exception:  # noqa: BLE001 — diagnostics never break mutations
        pass


def _sweep_with_optional_timing(
    jobs_root: Any,
    sweep_kwargs: Mapping[str, Any] | None,
    *,
    monotonic_fn: Callable[[], float],
    sweep_timing: dict[str, float] | None,
) -> Any:
    """The ONE shared-sweep call with optional §15.3 admission_sweep_ms
    accumulation (Chain 2, A3) — never a second sweep, only measurement."""

    if sweep_timing is None:
        return gov.sweep_region_governance_locked(jobs_root, **dict(sweep_kwargs or {}))
    started = monotonic_fn()
    try:
        return gov.sweep_region_governance_locked(jobs_root, **dict(sweep_kwargs or {}))
    finally:
        sweep_timing["admission_sweep_ms"] = sweep_timing.get(
            "admission_sweep_ms", 0.0
        ) + max(0.0, (monotonic_fn() - started) * 1000.0)


@dataclass(frozen=True)
class MutationLeaseAcquisitionResult:
    """The orchestrator's finalized acquisition outcome (§4.1/§12)."""

    handle: MutationLeaseHandle
    waited_seconds: float
    contention_count: int
    revalidation_disposition: str
    adopted_epoch_id: str
    adopted_sequence: int
    finalized_snapshot: Any = None
    timings: MutationLeaseTimingRecord | None = None


def mutation_lease_path_for(
    lease_id: str, jobs_root: str | os.PathLike[str] | None = None
) -> Path:
    if not isinstance(lease_id, str) or not _HEX_32_RE.fullmatch(lease_id):
        raise MutationLeaseUnclassifiableError(
            "mutation lease: lease_id must be 32 lowercase hex characters"
        )
    return governance_paths(jobs_root).mutation_leases_dir / f"{lease_id}.lease.json"


def build_mutation_lease_set(
    *,
    account_scope_id: str,
    operation_kind: str,
    regions: Iterable[MutationRegion | Mapping[str, Any]],
    transaction_id: str | None = None,
    lease_id: str | None = None,
    owner_pid: int | None = None,
    owner_pid_create_time: float | None = None,
    owner_start_ticks: int | None = None,
    owner_boot_id: str | None = None,
    owner_kind: str = "process",
    hold_mode: str = "short",
    now_epoch: float | None = None,
) -> MutationLeaseSet:
    """Construct one validated lease set at phase ``acquired`` (no I/O)."""

    identity = gov._caller_identity_or_defaults(
        pid=owner_pid,
        pid_create_time=owner_pid_create_time,
        pid_start_ticks=owner_start_ticks,
        pid_boot_id=owner_boot_id,
    )
    stamp = gov.utc_now_iso(now_epoch)
    return MutationLeaseSet(
        schema_version=MUTATION_LEASE_SCHEMA_VERSION,
        lease_id=lease_id or uuid4().hex,
        transaction_id=transaction_id or uuid4().hex,
        account_scope_id=str(account_scope_id),
        owner_pid=identity.pid,
        owner_pid_create_time=float(identity.create_time),
        owner_start_ticks=identity.start_ticks,
        owner_boot_id=identity.boot_id,
        owner_kind=str(owner_kind),
        operation_kind=str(operation_kind),
        hold_mode=str(hold_mode),
        phase="acquired",
        regions=normalize_mutation_regions(regions),
        barrier_required=False,
        journal_sequence=None,
        journal_transaction_id=None,
        created_at=stamp,
        updated_at=stamp,
    )


def read_mutation_lease_set(path: str | os.PathLike[str]) -> MutationLeaseSet:
    try:
        value = gov._read_json(Path(path))
    except MutationLeaseUnclassifiableError:
        raise
    except Exception as exc:
        raise MutationLeaseUnclassifiableError(
            f"mutation lease artifact unreadable/malformed at '{path}': {exc}", path=path
        ) from exc
    try:
        return MutationLeaseSet.from_dict(value)
    except MutationLeaseUnclassifiableError as exc:
        if exc.path is None:
            exc.path = str(path)
        raise


def write_mutation_lease_set(
    lease: MutationLeaseSet,
    jobs_root: str | os.PathLike[str] | None = None,
    *,
    atomic_writer: Callable[[str | os.PathLike[str], Mapping[str, Any]], Any] = atomic_write_json,
) -> Path:
    path = mutation_lease_path_for(lease.lease_id, jobs_root)
    atomic_writer(path, lease.to_dict())
    return path


# ---------------------------------------------------------------------------
# Journal proof lookup (§8.3/§9.2) — lock-free, complete-old-or-new reads
# ---------------------------------------------------------------------------


def _transaction_journaled_proof(
    paths: CoherencePaths,
    *,
    transaction_id: str,
    journal_sequence: int | None = None,
) -> bool:
    """Exact-transaction committed-journal proof for dead-owner recovery (§9.2).

    Uses the S01/S04 authorities only and never guesses from operation text
    or node state.  Lock-free reads are complete-old-or-new under the S01/S02
    durable-replacement doctrine (the sweep runs under ``admission.mutex``
    and must NEVER acquire the coherence mutex — invariant 12).

    Proof holds when a valid journal record identifies the transaction AND
    either the manifest head covers its sequence, the base incorporation
    watermark has already incorporated it, or it is a valid above-head
    orphan (recoverable evidence the deterministic adoption will fold).

    A2 (S05 Remediation Chain 1): when the artifact carries NO sequence
    (sent/verified), the scan also covers PRESERVED below-floor
    incorporated residue — retirement defers records still referenced by a
    sent/verified lease, so an incorporated record naming the transaction
    remains readable and is CONCLUSIVE committed proof.  This is never a
    watermark-only guess: the exact record must name the transaction.
    """

    try:
        manifest = read_manifest(paths, required=False)
    except Exception:  # noqa: BLE001 — unclassifiable lineage is NO proof
        return False
    if manifest is None:
        return False

    def _record_matches(sequence: int) -> bool | None:
        from .coherence.paths import journal_record_filename

        record_path = paths.journal_dir / journal_record_filename(sequence)
        if not record_path.exists():
            return None
        try:
            record = _read_record_file(record_path, paths)
        except Exception:  # noqa: BLE001 — corrupt evidence is not proof
            return False
        return record.transaction_id == transaction_id

    watermark = manifest.base_incorporated_through_seq
    head = manifest.journal_head_seq
    if journal_sequence is not None:
        if journal_sequence <= watermark:
            return True
        if journal_sequence <= head:
            # Committed-range record must exist and name the transaction.
            return _record_matches(journal_sequence) is True
        # Above-head: a valid orphan naming the transaction is durable
        # recoverable evidence (deterministic adoption folds it).
        return _record_matches(journal_sequence) is True
    # No sequence on the artifact (sent/verified): scan every record file
    # for an exact transaction match — the active tail, any above-head
    # orphan, AND preserved below-floor incorporated residue (A2: an
    # incorporated record naming the transaction is conclusive committed
    # proof; retirement defers it while a sent/verified lease references
    # it, so exact proof survives incorporation/retirement races).
    candidates: list[int] = []
    if paths.journal_dir.exists():
        from .coherence.paths import parse_journal_record_filename

        for entry in sorted(paths.journal_dir.iterdir()):
            sequence = parse_journal_record_filename(entry.name)
            if sequence is not None:
                candidates.append(sequence)
    for sequence in candidates:
        if _record_matches(sequence) is True:
            return True
    return False


# ---------------------------------------------------------------------------
# The mutation-lease sweep scan (H1: ONE caller — sweep_region_governance_locked)
# ---------------------------------------------------------------------------


@dataclass
class MutationSweepOutcome:
    """The scan's additive collections (merged into the shared SweepResult)."""

    live_mutation_leases: list[dict[str, Any]]
    reaped_mutation_lease_ids: list[str]
    mutation_barrier_required: list[dict[str, Any]]
    mutation_recovery_plans: list[dict[str, Any]]
    unclassifiable_artifacts: list[str]


def _recovery_plan_for(lease: MutationLeaseSet, artifact_path: Path) -> dict[str, Any]:
    return {
        "kind": "mutation_lease_barrier_recovery",
        "lease_id": lease.lease_id,
        "transaction_id": lease.transaction_id,
        "account_scope_id": lease.account_scope_id,
        "artifact_path": str(artifact_path),
        "phase": lease.phase,
        "hold_mode": lease.hold_mode,
        "operation_kind": lease.operation_kind,
        "journal_sequence": lease.journal_sequence,
        "regions": [region.to_dict() for region in lease.regions],
    }


# @beacon[
#   id=carto-governance@mutation-lease-scan,
#   slice_labels=carto-governance,ra-carto-jobs,ra-workflowy-cache,core-v1-keep,mci-lease-recovery,
#   kind=ast,
#   comment=S05 phase-aware dead-owner mutation-lease scan (H1: ONE production caller — the shared locked governance sweep): malformed artifacts preserve fail-closed, live/unknown owners stay live, dead-at-acquired and durably-journaled reap clean via exact transaction journal proof (lock-free complete-old-or-new S01/S04 authority reads, never the coherence mutex under admission.mutex), and uncertain sent/verified/unproven-journaled dead owners persist barrier_required=true durably under the mutex and return post-lock recovery plans — never silent clean ownership loss.,
# ]
def scan_mutation_leases_locked(
    jobs_root: str | os.PathLike[str] | None = None,
    *,
    now_epoch: float | None = None,
    liveness_classifier: Callable[[gov.StoredOwnerIdentity], str] | None = None,
    diagnostic: Callable[[str], Any] | None = None,
    atomic_writer: Callable[[str | os.PathLike[str], Mapping[str, Any]], Any] = atomic_write_json,
    unlink_fn: Callable[[Path], Any] | None = None,
) -> MutationSweepOutcome:
    """The phase-aware mutation-lease ownership scan (S05 §9.1/§9.2).

    H1: its ONE production ownership-classification caller is
    ``sweep_region_governance_locked`` (invoked while ``admission.mutex`` is
    held).  It performs NO barrier publication (that needs the coherence
    mutex — invariant 12); uncertain dead-owner state is flagged
    ``barrier_required=true`` durably under this mutex and returned as a
    recovery plan for the post-lock advance.
    """

    paths = governance_paths(jobs_root)
    classify = liveness_classifier or gov.classify_owner_liveness
    remover = unlink_fn or (lambda path: path.unlink())
    outcome = MutationSweepOutcome([], [], [], [], [])
    if not paths.mutation_leases_dir.exists():
        return outcome

    def _emit(message: str) -> None:
        if diagnostic is not None:
            diagnostic(message)
        else:
            LOGGER.warning(message)

    for artifact_path in sorted(paths.mutation_leases_dir.glob("*.lease.json")):
        try:
            lease = read_mutation_lease_set(artifact_path)
        except Exception as exc:  # noqa: BLE001 — preserve fail-closed
            outcome.unclassifiable_artifacts.append(str(artifact_path))
            _emit(f"Unclassifiable mutation lease preserved at '{artifact_path}': {exc}")
            continue
        state = classify(gov.StoredOwnerIdentity.from_lease(lease))
        if state != "dead":
            # Alive or UNKNOWN ownership is LIVE (invariant 18); a flagged
            # live/unknown lease still hard-stops via the flag inspector but
            # is not recovery-planned here (its owner may resolve it).
            outcome.live_mutation_leases.append(lease.to_dict())
            continue

        # Verified-dead owner: phase-aware recovery (§9.2 truth table).
        if lease.barrier_required:
            # Already flagged by an earlier sweep (a dead owner cannot
            # un-flag); re-plan idempotently until the post-lock advance
            # publishes the barrier and exact-token-cleans the artifact.
            outcome.mutation_barrier_required.append(lease.to_dict())
            outcome.mutation_recovery_plans.append(_recovery_plan_for(lease, artifact_path))
            continue

        def _reap_clean(artifact_path: Path = artifact_path, lease: MutationLeaseSet = lease) -> None:
            try:
                remover(artifact_path)
                outcome.reaped_mutation_lease_ids.append(lease.lease_id)
            except Exception as exc:  # noqa: BLE001 — stays blocking/live
                _emit(
                    f"Verified-dead mutation lease could not be deleted at "
                    f"'{artifact_path}': {exc}"
                )
                outcome.live_mutation_leases.append(lease.to_dict())

        if lease.phase == "acquired":
            # Nothing was ever sent: clean reap, no barrier (§9.2).
            _reap_clean()
            continue

        coherence = coherence_paths(lease.account_scope_id, jobs_root=paths.jobs_root)
        proven = _transaction_journaled_proof(
            coherence,
            transaction_id=lease.transaction_id,
            journal_sequence=lease.journal_sequence if lease.phase == "journaled" else None,
        )
        if proven:
            # Durably journaled (despite the phase lag or with valid proof):
            # treat as journaled and reap clean (§9.2).
            _reap_clean()
            continue

        # Uncertain dead-owner outcome: durably persist the flag under THIS
        # mutex, retain the artifact, and hand a recovery plan to the
        # post-lock advance (never silent clean ownership loss).
        try:
            flagged = lease.with_updates(barrier_required=True, now=gov.utc_now_iso(now_epoch))
            atomic_writer(artifact_path, flagged.to_dict())
            lease = flagged
        except Exception as exc:  # noqa: BLE001 — unclassifiable state blocks
            outcome.unclassifiable_artifacts.append(str(artifact_path))
            _emit(
                f"Dead uncertain mutation lease at '{artifact_path}' could not "
                f"persist barrier_required=true and remains globally blocking: {exc}"
            )
            continue
        outcome.mutation_barrier_required.append(lease.to_dict())
        outcome.mutation_recovery_plans.append(_recovery_plan_for(lease, artifact_path))
    return outcome


# ---------------------------------------------------------------------------
# barrier_required hard-stop-equivalence inspector (H1) + cut capture/clearing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MutationBarrierTokens:
    """The inspector's read-only result: exact flagged lease IDs + every
    blocking artifact path (flagged or unclassifiable)."""

    tokens: tuple[str, ...]
    blocking_artifacts: tuple[str, ...]


# @beacon[
#   id=carto-governance@mutation-barrier-inspector,
#   slice_labels=carto-governance,ra-carto-jobs,ra-coherence,core-v1-keep,mci-lease-recovery,
#   kind=ast,
#   comment=S05 ONE narrow read-only barrier_required hard-stop-equivalence inspector (H1): lock-free complete-old-or-new lease-directory read returning exact flagged lease IDs plus blocking artifacts (flagged, or unclassifiable such that the flag cannot be safely established — §9.4 clause 3); called by S04's sole hard_stop_state predicate and enumerated diagnostics only — no recovery, no overlap classification, no admission authorization.,
# ]
def mutation_barrier_required_tokens(
    jobs_root: str | os.PathLike[str] | None = None,
    *,
    account_scope_id: str | None = None,
) -> MutationBarrierTokens:
    """The ONE narrow read-only barrier_required inspector (S05 §9.4, H1).

    Called by S04's sole ``hard_stop_state`` predicate and explicitly
    enumerated diagnostics only.  Performs NO recovery, NO overlap
    classification, and NO admission authorization — a lock-free
    complete-old-or-new read of the lease directory.  A flagged lease
    contributes its exact lease id (``tokens``); a flagged lease AND any
    unreadable/unclassifiable lease artifact (whose phase — and therefore
    flag state — cannot be safely established, §9.4 clause 3) is globally
    hard-stopping via ``blocking_artifacts``.
    """

    paths = governance_paths(jobs_root)
    tokens: list[str] = []
    blocking: list[str] = []
    if not paths.mutation_leases_dir.exists():
        return MutationBarrierTokens((), ())
    for artifact_path in sorted(paths.mutation_leases_dir.glob("*.lease.json")):
        try:
            lease = read_mutation_lease_set(artifact_path)
        except Exception:  # noqa: BLE001 — fail closed (§9.4 clause 3)
            blocking.append(str(artifact_path))
            continue
        if account_scope_id is not None and lease.account_scope_id != account_scope_id:
            continue
        if lease.barrier_required:
            tokens.append(lease.lease_id)
            blocking.append(str(artifact_path))
    return MutationBarrierTokens(tuple(sorted(tokens)), tuple(sorted(blocking)))


async def capture_barrier_required_token_ids(
    jobs_root: str | os.PathLike[str] | None,
    account_scope_id: str,
    *,
    cancel_check: Callable[[], Any] | None = None,
) -> tuple[str, ...]:
    """§10.2 step 1: capture the sorted exact flagged lease IDs for one account
    under ``admission.mutex`` (released before any coherence-mutex use — no
    nested locks).  Lock-free early exit when no lease directory exists.

    Chain 2 (A1): the mutex is acquired through the ASYNC admission-lock
    facade.  The sole caller is the async refresh orchestration
    (``_acquire_or_join``), where the cut MUST be captured before claim
    publication — so the capture awaits contention with cancel-aware
    event-loop-safe polling rather than stalling the loop in a
    synchronous wait (and rather than deferring: the cut cannot be
    skipped).
    """

    paths = governance_paths(jobs_root)
    if not paths.mutation_leases_dir.exists():
        return ()
    async with gov.async_os_lock(paths.admission_mutex, cancel_check=cancel_check):
        return mutation_barrier_required_tokens(
            paths.jobs_root, account_scope_id=account_scope_id
        ).tokens


async def clear_covered_barrier_required_tokens(
    jobs_root: str | os.PathLike[str] | None,
    account_scope_id: str,
    lease_ids: Iterable[str],
    *,
    unlink_fn: Callable[[Path], Any] | None = None,
    cancel_check: Callable[[], Any] | None = None,
    covered_epoch_id: str | None = None,
    atomic_writer: Callable[[str | os.PathLike[str], Mapping[str, Any]], Any] = atomic_write_json,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """§10.3 exact-token clearing after a successful full-refresh publication.

    Under ``admission.mutex``, re-read each artifact and verify the EXACT
    lease id + ``barrier_required=true`` + account before deleting — even
    when no ordinary barrier generation was minted.  Absent artifacts are
    idempotent no-ops; a replacement/mismatch/newer token is preserved.
    Checkpoint/compat-patch publications NEVER call this.  Cleanup failure
    returns an advisory and keeps the artifact (hard-stop stays active).

    Chain 2 (A1): the mutex is acquired through the ASYNC admission-lock
    facade.  The sole caller is the async owning full refresh (step 7c),
    so a contended mutex is awaited with cancel-aware event-loop-safe
    polling; on inability to clear (including the acquisition ceiling
    surfacing as an error to the caller's advisory channel) the token is
    preserved and hard-stop equivalence stays active.

    F1 (S05 Remediation Chain 3, Round 2): when the exact-token deletion
    FAILS, the covering epoch/cut evidence is first recorded directly onto
    the RETAINED artifact (``covered_by_epoch_id``/``covered_at``,
    best-effort) — so a later stale recovery retry can verify this exact
    lease was covered by that epoch even after ``refresh_publication.json``
    rotates to a newer (compat-patch/checkpoint) claim, where the
    claim-carried coverage the barrier guard consults is gone.  If the
    evidence write ALSO fails, the artifact stays flagged without evidence
    (fail-closed): the claim-carried coverage still heals it while the
    claim survives, and the next covering refresh re-covers it.
    """

    paths = governance_paths(jobs_root)
    remover = unlink_fn or (lambda path: path.unlink())
    cleared: list[str] = []
    preserved: list[str] = []
    advisories: list[str] = []
    ids = [str(value) for value in lease_ids if str(value or "").strip()]
    if not ids:
        return {"cleared": cleared, "preserved": preserved, "advisories": advisories}
    async with gov.async_os_lock(paths.admission_mutex, cancel_check=cancel_check):
        for lease_id in ids:
            try:
                artifact_path = mutation_lease_path_for(lease_id, paths.jobs_root)
            except MutationLeaseUnclassifiableError:
                preserved.append(str(lease_id))
                continue
            if not artifact_path.exists():
                continue  # idempotent absent cleanup (§10.2)
            try:
                lease = read_mutation_lease_set(artifact_path)
            except Exception as exc:  # noqa: BLE001 — preserve fail-closed
                advisories.append(
                    f"barrier_required clear: artifact unreadable at '{artifact_path}': {exc}"
                )
                preserved.append(str(artifact_path))
                continue
            if (
                lease.lease_id != lease_id
                or lease.account_scope_id != account_scope_id
                or not lease.barrier_required
            ):
                preserved.append(str(artifact_path))
                continue
            try:
                remover(artifact_path)
                cleared.append(lease_id)
            except Exception as exc:  # noqa: BLE001 — advisory; stays blocking
                # F1 (S05 Remediation Chain 3, Round 2): record the covering
                # epoch/cut evidence onto the RETAINED artifact FIRST
                # (best-effort), so a stale recovery retry can verify this
                # exact lease was covered even after refresh_publication.json
                # rotates away from the covering full-refresh claim.
                if covered_epoch_id is not None:
                    try:
                        atomic_writer(
                            artifact_path,
                            lease.with_updates(
                                covered_by_epoch_id=str(covered_epoch_id),
                                covered_at=gov.utc_now_iso(now_epoch),
                            ).to_dict(),
                        )
                    except Exception:  # noqa: BLE001 — advisory only; the
                        pass  # artifact stays flagged (fail-closed).
                advisories.append(
                    f"barrier_required clear: could not delete '{artifact_path}': {exc}"
                )
                preserved.append(str(artifact_path))
    return {"cleared": cleared, "preserved": preserved, "advisories": advisories}


# ---------------------------------------------------------------------------
# Referenced-transaction collector (A2: journal-retirement proof preservation)
# ---------------------------------------------------------------------------


# @beacon[
#   id=carto-governance@mutation-proof-references,
#   slice_labels=carto-governance,ra-carto-jobs,ra-coherence,core-v1-keep,
#   kind=ast,
#   comment=S05 Remediation A2 narrow read-only reference collector (the retirement twin of the H1 barrier inspector): the exact transaction IDs referenced by sent/verified mutation leases of one account, gathered under admission.mutex as a STAGED — never coherence-nested — read so S04 journal retirement can defer incorporated records whose exact proof a later dead-owner sweep may still require; an unclassifiable lease artifact fails closed (defer-all + warning) because an unreadable lease may reference any transaction; journaled/released/removed leases never block retirement. Remediation Round 2 (F1): the admission.mutex attempt is NON-BLOCKING (timeout_seconds=0) because the callers are ASYNC checkpoint/refresh retirement paths — a busy mutex defers the whole warning-only pass to the next run instead of stalling the MCP event loop (the same defer-all channel as unclassifiable, with a distinct diagnostic).,
# ]
# F1 (S05 Remediation Chain 1, Round 2): the reference collection runs from
# ASYNC checkpoint/refresh retirement paths (checkpoint rotation start/finish
# and refresh post-publish / compat-patch), where a synchronous admission.mutex
# wait would block the MCP event loop for the whole 10-second ceiling.  Journal
# retirement is optional, warning-only background cleanup, so the collection
# attempts the mutex NON-BLOCKINGLY (one try, zero wait) and defers the pass
# to the next run when busy.
_REFERENCE_COLLECTION_MUTEX_TIMEOUT_SECONDS = 0.0


# @beacon[
#   id=auto-beacon@sent_verified_transaction_references-rh98,
#   role=sent_verified_transaction_references,
#   slice_labels=mci-lease-recovery,
#   kind=ast,
# ]
def sent_verified_transaction_references(
    jobs_root: str | os.PathLike[str] | None,
    account_scope_id: str,
) -> tuple[frozenset[str] | None, str | None]:
    """Exact transaction IDs referenced by sent/verified mutation leases.

    A2 (S05 Remediation Chain 1): the journal-retirement preservation
    authority collects these under ``admission.mutex`` as a STAGED read
    (never nested inside the coherence mutex — invariant 12) and defers
    physical retirement of incorporated records whose transaction IDs a
    sent/verified lease still references, so the dead-owner exact proof
    remains recoverable until the lease reaches ``journaled`` or
    disappears.  Only ``sent``/``verified`` phases need record-level
    proof: ``acquired`` never sent, and ``journaled`` carries its own
    durable sequence evidence (watermark-covered without the record).

    F1 (S05 Remediation Chain 1, Round 2): the mutex attempt is
    NON-BLOCKING (``timeout_seconds=0`` — a single try).  The callers are
    async checkpoint/refresh retirement paths, and a busy
    ``admission.mutex`` must never synchronously stall the MCP event loop
    (up to the 10-second ceiling).  Because journal retirement is
    optional, warning-only background cleanup, a busy mutex returns
    ``(None, warning)`` and the whole retirement pass defers to the next
    run — the same defer-all channel as an unclassifiable artifact, with
    a distinct diagnostic.

    Returns ``(refs, None)`` normally; an unclassifiable lease artifact
    fails closed as ``(None, warning)`` — an unreadable lease may
    reference any transaction, so the whole retirement pass defers
    (warning-only cleanup semantics; the artifact already hard-stops the
    machine through §9.4 clause 3).
    """

    paths = governance_paths(jobs_root)
    if not paths.mutation_leases_dir.exists():
        return frozenset(), None
    referenced: set[str] = set()
    try:
        with gov.os_lock(
            paths.admission_mutex,
            timeout_seconds=_REFERENCE_COLLECTION_MUTEX_TIMEOUT_SECONDS,
        ):
            for artifact_path in sorted(paths.mutation_leases_dir.glob("*.lease.json")):
                try:
                    lease = read_mutation_lease_set(artifact_path)
                except Exception as exc:  # noqa: BLE001 — fail closed (defer-all)
                    return None, (
                        f"journal retirement deferred: mutation lease unreadable at "
                        f"'{artifact_path}': {exc}"
                    )
                if lease.account_scope_id != account_scope_id:
                    continue
                if lease.phase in ("sent", "verified"):
                    referenced.add(lease.transaction_id)
    except gov.AdmissionBusyTimeoutError:
        # Round-2 F1: busy — defer the whole warning-only pass to the next
        # run rather than stalling the caller's event loop.  Fail-closed in
        # effect (references unknown => nothing may be retired), exactly
        # like an unclassifiable artifact, with a distinct diagnostic.
        return None, (
            "journal retirement deferred: admission.mutex busy; "
            f"reference collection deferred to the next pass: '{paths.admission_mutex}'"
        )
    return frozenset(referenced), None


# ---------------------------------------------------------------------------
# Post-lock recovery advance (§9.3 two-stage protocol)
# ---------------------------------------------------------------------------


# @beacon[
#   id=carto-governance@mutation-recovery-advance,
#   slice_labels=carto-governance,ra-carto-jobs,ra-coherence,core-v1-keep,mci-lease-recovery,
#   kind=ast,
#   comment=S05 no-nested-lock dead-owner recovery advance (§9.3 stage 2+): after admission.mutex release, publish S04's hard barrier (lease_owner_died_after_send; lease transaction id makes trigger retries idempotently dedupe), then reacquire admission.mutex and exact-token-clean the covered artifact; barrier-publication failure retains the artifact (globally hard-stopping through barrier_required) and registers ONE exact-token cleanup/barrier supervisor (§9.5) — the only durable evidence of a possibly-committed unjournaled mutation is never discarded. Remediation Chain 3 (Items A+C): advancement is now generation/token aware — an exact-token pre-check under admission.mutex terminates an already-absent plan as healed (already_healed) and preserves a replacement artifact (token_mismatch_preserved) without any barrier, the barrier publication runs through the ASYNC adapter (event-loop-safe; timeout/cancellation retains flag + obligation), and its exact lease-token coverage guard (evaluated under the same coherence-mutex hold as the raise) skips the raise when an authoritative full refresh's claim cut covers the token — completed coverage exact-token-deletes a retained artifact (cleaned_covered), in-flight coverage keeps the obligation pending (covered_pending_refresh) — closing the stale-retry/publish-after-refresh race with durable serialized evidence, never a mere unlocked pre-check. Remediation Chain 3 Round 2 (F1+F2): completed-refresh coverage ALSO rides the retained artifact itself (covered_by_epoch_id/covered_at, written by the full-refresh clearing when its exact-token deletion failed), so coverage proof survives refresh_publication.json turnover — an artifact carrying it skips the barrier publication entirely and is exact-token-cleaned (cleaned_covered); and the whole per-plan advance is wrapped in an explicit asyncio.CancelledError handoff that registers/retains the exact mutation_lease_recovery obligation (flagged lease left blocking) before re-raising.,
# ]
async def advance_mutation_recovery_plans_async(
    jobs_root: str | os.PathLike[str] | None,
    plans: Iterable[Mapping[str, Any]],
    *,
    now_epoch: float | None = None,
    cancel_check: Callable[[], Any] | None = None,
    atomic_writer: Callable[[str | os.PathLike[str], Mapping[str, Any]], Any] = atomic_write_json,
    unlink_fn: Callable[[Path], Any] | None = None,
    fs_ops: Any = None,
    barrier_lock_timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Advance sweep-produced recovery plans AFTER ``admission.mutex`` release.

    Stage 2+ of the no-nested-lock protocol (§9.3), generation/token aware
    (S05 Remediation Chain 3, Items A+C):

    * STAGE A (``admission.mutex``) — exact-token liveness check BEFORE any
      barrier consideration.  An already-absent exact artifact terminates
      as ``already_healed`` (only exact-token authorities ever delete it:
      a covering refresh's clearing or a completed advance's cleanup — the
      uncertainty is represented/resolved either way, so NO new barrier is
      raised).  A replacement/mismatch artifact is preserved and the stale
      plan terminates (``token_mismatch_preserved``) — historical barrier
      evidence never authorizes touching someone else's artifact.  An
      exact match missing its flag is re-flagged durably (fail-closed).
      F1 (Round 2): an exact match carrying completed-refresh coverage
      evidence ON THE ARTIFACT (``covered_by_epoch_id`` — recorded by the
      covering full refresh's clearing when its exact-token deletion
      failed) is conclusively covered even after
      ``refresh_publication.json`` rotates to a newer claim: the barrier
      publication is SKIPPED entirely and Stage C exact-token-cleans it
      (``cleaned_covered``).
    * STAGE B (``coherence.mutex``, ASYNC — never a synchronous sleep-poll
      on the event-loop thread) — publish S04's hard barrier through the
      async adapter (reason ``lease_owner_died_after_send``; the lease's
      transaction id makes retries idempotently dedupe).  The adapter's
      exact lease-token coverage guard is evaluated UNDER THE SAME
      coherence-mutex hold as the raise, and the refresh claim (with its
      cut) is minted under that same mutex, so the decision is atomic
      against cut finalization: a token covered by a COMPLETED full
      refresh skips the raise (``covered_by_completed_refresh``) and a
      token captured by an IN-FLIGHT full refresh skips it pending proof
      (``covered_by_active_refresh``).  Acquisition timeout/cancellation
      and every other publication failure retains the artifact (still
      globally hard-stopping through ``barrier_required``) and registers
      ONE exact-token async cleanup/barrier supervisor (§9.5) — uncertain
      ownership is never cleaned on this path.
    * STAGE C (``admission.mutex``) — exact-token cleanup: delete after a
      raise (``cleaned``) or after completed-refresh coverage proven by
      the claim OR by the artifact itself (``cleaned_covered``); a token
      captured by an in-flight refresh is left for the refresh's own
      clearing and the obligation stays pending (``covered_pending_refresh``).

    F2 (Round 2): the whole per-plan advance is wrapped in an explicit
    :class:`asyncio.CancelledError` handoff (BaseException — it escapes
    ``except Exception``).  On cancellation the flagged lease artifact is
    left durable and globally blocking, the exact
    ``mutation_lease_recovery`` cleanup obligation is registered/retained
    with the ONE scheduler, and the cancellation is re-raised.
    """

    root = gov.get_jobs_root(jobs_root)
    outcomes: list[dict[str, Any]] = []
    for plan in plans:
        lease_id = str(plan.get("lease_id") or "")
        transaction_id = str(plan.get("transaction_id") or "")
        account = str(plan.get("account_scope_id") or "")
        artifact_path = Path(str(plan.get("artifact_path") or ""))
        entry: dict[str, Any] = {"lease_id": lease_id, "artifact_path": str(artifact_path)}
        try:
            # ── Stage A (admission.mutex): exact-token liveness check (Item A) ──
            paths = governance_paths(root)
            covered_by_artifact_evidence = False
            covered_by_completed = False
            async with gov.async_os_lock(paths.admission_mutex, cancel_check=cancel_check):
                if not artifact_path.exists():
                    # Already exact-token-cleared (a covering refresh's clearing
                    # or a completed advance's cleanup): terminate as healed —
                    # a stale obligation must NOT recreate hard dirt (Item A).
                    entry["outcome"] = "already_healed"
                    outcomes.append(entry)
                    continue
                try:
                    current = read_mutation_lease_set(artifact_path)
                except Exception as exc:  # noqa: BLE001 — preserve fail-closed
                    entry["outcome"] = "unclassifiable_preserved"
                    entry["error"] = str(exc)
                    outcomes.append(entry)
                    continue
                if (
                    current.lease_id != lease_id
                    or current.transaction_id != transaction_id
                    or current.account_scope_id != account
                ):
                    # A replacement/mismatch artifact is NOT this plan's lease:
                    # preserve it and terminate the stale plan — never delete it
                    # on this plan's historical barrier evidence.
                    entry["outcome"] = "token_mismatch_preserved"
                    outcomes.append(entry)
                    continue
                if current.covered_by_epoch_id:
                    # F1 (S05 Remediation Chain 3, Round 2): this exact lease
                    # carries durable completed-refresh coverage evidence ON
                    # THE ARTIFACT ITSELF (recorded by the covering full
                    # refresh's clearing when its deletion failed).  Coverage
                    # is conclusively proven — the evidence survives
                    # refresh_publication.json turnover, so NO barrier is
                    # raised: skip Stage B and exact-token-clean at Stage C.
                    covered_by_artifact_evidence = True
                elif not current.barrier_required:
                    # The exact artifact lost its flag (anomalous — no shipped
                    # path unsets it): re-establish the durable evidence under
                    # this mutex before proceeding (fail-closed; invariant 10).
                    try:
                        atomic_writer(
                            artifact_path,
                            current.with_updates(
                                barrier_required=True, now=gov.utc_now_iso(now_epoch)
                            ).to_dict(),
                        )
                    except Exception as exc:  # noqa: BLE001
                        entry["outcome"] = "unclassifiable_preserved"
                        entry["error"] = str(exc)
                        outcomes.append(entry)
                        continue
            # ── Stage B (coherence.mutex, ASYNC — Item C): conditional publish ──
            if not covered_by_artifact_evidence:
                try:
                    publication = await raise_global_dirty_barrier_async(
                        coherence_paths(account, jobs_root=root),
                        reason_code=LEASE_OWNER_DIED_AFTER_SEND,
                        transaction_id=transaction_id or None,
                        affected_region={"regions": plan.get("regions") or []},
                        detail=(
                            f"mutation lease owner died at phase {plan.get('phase')!r} "
                            f"without durable journal evidence (lease {lease_id}, "
                            f"operation {plan.get('operation_kind')!r})"
                        ),
                        fs_ops=fs_ops,
                        skip_if_lease_token_covered=lease_id or None,
                        lock_timeout_seconds=barrier_lock_timeout_seconds,
                        cancel_check=cancel_check,
                    )
                except Exception as exc:  # noqa: BLE001 — double-fault retention (§9.5)
                    entry["outcome"] = "barrier_publication_failed"
                    entry["error"] = str(exc)
                    outcomes.append(entry)
                    key = f"mutation-lease-recovery:{lease_id}"
                    gov._schedule_cleanup_obligation(
                        key,
                        {
                            "key": key,
                            "kind": "mutation_lease_recovery",
                            "jobs_root": str(root),
                            "plan": dict(plan),
                            "artifact_paths": [str(artifact_path)],
                        },
                    )
                    LOGGER.error(
                        "mutation lease barrier publication failed for %s; artifact retained "
                        "and globally hard-stopping; automatic retry registered: %s",
                        lease_id,
                        exc,
                    )
                    continue
                if publication.disposition == "covered_by_active_refresh":
                    # An authoritative full refresh IN FLIGHT already captured this
                    # exact token in its persisted cut: raising now would mint a
                    # post-cut generation that survives the refresh (the Item A
                    # race).  Coverage is not yet PROVEN (the refresh may fail), so
                    # the plan is NOT discharged: no barrier, no deletion — the
                    # obligation stays pending and re-evaluates after the refresh
                    # resolves (its own clearing deletes the artifact on success;
                    # a failed refresh re-plans at the next sweep and the barrier
                    # is raised then).
                    entry["outcome"] = "covered_pending_refresh"
                    outcomes.append(entry)
                    continue
                covered_by_completed = (
                    publication.disposition == "covered_by_completed_refresh"
                )
            # ── Stage C (admission.mutex): exact-token cleanup ──
            async with gov.async_os_lock(paths.admission_mutex, cancel_check=cancel_check):
                if not artifact_path.exists():
                    entry["outcome"] = "already_absent"
                    outcomes.append(entry)
                    continue
                try:
                    current = read_mutation_lease_set(artifact_path)
                except Exception as exc:  # noqa: BLE001 — preserve fail-closed
                    entry["outcome"] = "unclassifiable_preserved"
                    entry["error"] = str(exc)
                    outcomes.append(entry)
                    continue
                if (
                    current.lease_id != lease_id
                    or current.transaction_id != transaction_id
                    or current.account_scope_id != account
                    or (not current.barrier_required and not current.covered_by_epoch_id)
                ):
                    entry["outcome"] = "token_mismatch_preserved"
                    outcomes.append(entry)
                    continue
                try:
                    (unlink_fn or (lambda path: path.unlink()))(artifact_path)
                    entry["outcome"] = (
                        "cleaned_covered"
                        if (covered_by_completed or current.covered_by_epoch_id)
                        else "cleaned"
                    )
                except Exception as exc:  # noqa: BLE001 — retry next trigger
                    entry["outcome"] = "cleanup_failed"
                    entry["error"] = str(exc)
            outcomes.append(entry)
        except asyncio.CancelledError:
            # F2 (S05 Remediation Chain 3, Round 2): task cancellation escapes
            # `except Exception` (asyncio.CancelledError is BaseException).
            # The flagged lease artifact is already durable and REMAINS
            # globally blocking (never deleted or unflagged here); register/
            # retain the exact recovery obligation so the ONE cleanup
            # scheduler keeps this recovery alive across the cancellation,
            # then re-raise — uncertain ownership is never abandoned.
            key = f"mutation-lease-recovery:{lease_id}"
            gov._schedule_cleanup_obligation(
                key,
                {
                    "key": key,
                    "kind": "mutation_lease_recovery",
                    "jobs_root": str(root),
                    "plan": dict(plan),
                    "artifact_paths": [str(artifact_path)],
                },
            )
            LOGGER.info(
                "mutation lease recovery advance cancelled for %s; the flagged "
                "lease remains blocking and the exact recovery obligation is "
                "registered for retry",
                lease_id,
            )
            raise
    return {"plans": outcomes}


# @beacon[
#   id=carto-governance@mutation-recovery-entry,
#   slice_labels=carto-governance,ra-carto-jobs,ra-coherence,core-v1-keep,mci-lease-recovery,
#   kind=ast,
#   comment=S05 §4 stable dead-owner recovery entry point: with plans=None it discovers pending recovery plans through the ONE shared sweep — acquiring admission.mutex through the ASYNC facade only (the gov02 fence; never the synchronous sweep wrapper from async production code, which could park the event loop for the admission-mutex ceiling), running sweep_region_governance_locked under it, and releasing BEFORE the post-lock barrier publication/exact-token cleanup advance (§9.3 staged, no nested locks); with an explicit plan set it advances exactly those; barrier publication is idempotent per transaction id so overlapping triggers never duplicate ownership deletion.,
# ]
async def recover_dead_mutation_leases_async(
    jobs_root: str | os.PathLike[str] | None = None,
    plans: Iterable[Mapping[str, Any]] | None = None,
    **advance_kwargs: Any,
) -> dict[str, Any]:
    """The S05 §4 stable recovery entry point: one dead-owner recovery pass.

    With ``plans=None`` (the ordinary trigger path), runs the ONE shared
    governance sweep to discover every pending mutation-lease recovery plan
    and advances them through the no-nested-lock two-stage protocol; with an
    explicit plan set, advances exactly those (the admission/watcher
    wrappers' shape).  Barrier publication is idempotent on each lease's
    transaction id, so overlapping triggers never duplicate ownership
    deletion or manufacture generations.

    A1 (S05 Remediation Chain 1): the sweep is driven ASYNCHRONOUSLY —
    ``admission.mutex`` is acquired through :func:`async_os_lock` (never the
    synchronous :func:`sweep_region_governance` wrapper from async code, the
    gov02 fence), ONLY :func:`sweep_region_governance_locked` runs while the
    mutex is held, and the mutex is released BEFORE any barrier publication
    or exact-token cleanup is awaited (§9.3 staged protocol).
    """

    if plans is None:
        paths = governance_paths(jobs_root)
        async with gov.async_os_lock(
            paths.admission_mutex,
            cancel_check=advance_kwargs.get("cancel_check"),
        ):
            sweep = gov.sweep_region_governance_locked(paths.jobs_root)
        plans = sweep.mutation_recovery_plans
    return await advance_mutation_recovery_plans_async(jobs_root, plans, **advance_kwargs)


# ---------------------------------------------------------------------------
# Conflict evaluation (shared by acquisition + the A1b revalidation rescan)
# ---------------------------------------------------------------------------


def _first_conflict_locked(
    *,
    regions: Sequence[MutationRegion],
    account_scope_id: str,
    hold_mode: str,
    sweep: Any,
    cache_by_id: Mapping[str, Mapping[str, Any]] | None,
    config: Any,
    exclude_lease_id: str | None = None,
) -> MutationLeaseConflictError | None:
    """First canonical conflict for a candidate region set, or None.

    Consumes the ONE shared sweep's collections (H1 — never walks the
    governance directories itself).  CARTO claims and mutation leases are
    checked symmetrically (§11); Q3 leases add NO new cross-class conflict
    in S05 (§7.2 — Q3 is disk-only under its existing semantics).  Graph
    overlap is same-account only (mirroring the CARTO footprint doctrine);
    AP-core uniqueness is account-wide.
    """

    for claim in sweep.live_claims:
        if str(claim.get("account_scope_id") or "") != account_scope_id:
            continue
        region = mutation_regions_intersect_carto_claim(
            regions, claim, cache_by_id=cache_by_id
        )
        if region is not None:
            return MutationLeaseConflictError(
                f"Mutation lease region {region.kind}:{region.key} overlaps active "
                f"CARTO job '{claim.get('job_id')}'; retry shortly (refuse, never queue).",
                conflict={
                    "owner_kind": "carto_claim",
                    "claim_id": claim.get("claim_id"),
                    "job_id": claim.get("job_id"),
                    "job_type": claim.get("job_type"),
                    "region": region.to_dict(),
                },
                retry_after=float(config.carto_mutation_lease_retry_after_seconds),
                waitable=False,
            )
    for lease_dict in sweep.live_mutation_leases:
        try:
            other = MutationLeaseSet.from_dict(lease_dict)
        except MutationLeaseUnclassifiableError:
            # The sweep already preserves malformed artifacts fail-closed via
            # unclassifiable_artifacts (checked before conflict evaluation).
            continue
        if exclude_lease_id is not None and other.lease_id == exclude_lease_id:
            continue
        if other.account_scope_id != account_scope_id:
            continue
        details = regions_conflict_details(regions, other.regions, cache_by_id=cache_by_id)
        if details is None:
            continue
        waitable = other.hold_mode == "short" and hold_mode == "short"
        return MutationLeaseConflictError(
            f"Mutation lease regions overlap active lease {other.lease_id} "
            f"(transaction {other.transaction_id}, phase {other.phase}, "
            f"hold_mode {other.hold_mode}).",
            conflict={
                "owner_kind": "mutation_lease",
                "lease_id": other.lease_id,
                "transaction_id": other.transaction_id,
                "phase": other.phase,
                "hold_mode": other.hold_mode,
                **details,
            },
            retry_after=(
                None if waitable else float(config.mutation_lease_retry_after_seconds)
            ),
            waitable=waitable,
        )
    return None


# ---------------------------------------------------------------------------
# All-or-none acquisition (§7.1) — the RAW primitive (fenced callers, H5a)
# ---------------------------------------------------------------------------


async def acquire_mutation_lease_set_async(
    *,
    account_scope_id: str,
    operation_kind: str,
    regions: Iterable[MutationRegion | Mapping[str, Any]],
    transaction_id: str | None = None,
    lease_id: str | None = None,
    hold_mode: str = "short",
    owner_kind: str = "process",
    jobs_root: str | os.PathLike[str] | None = None,
    cache_by_id: Mapping[str, Mapping[str, Any]] | None = None,
    mutex_wait_seconds: float = DEFAULT_MUTEX_WAIT_SECONDS,
    cancel_check: Callable[[], Any] | None = None,
    atomic_writer: Callable[[str | os.PathLike[str], Mapping[str, Any]], Any] = atomic_write_json,
    unlink_fn: Callable[[Path], Any] | None = None,
    sweep_kwargs: Mapping[str, Any] | None = None,
    now_epoch: float | None = None,
    monotonic_fn: Callable[[], float] = time.monotonic,
    sweep_timing: dict[str, float] | None = None,
) -> MutationLeaseHandle:
    """Acquire one all-or-none lease set over typed regions (§7.1).

    SUBSTRATE-INTERNAL primitive (H5a / A1c): production mutation flow calls
    it ONLY through the revalidated acquisition orchestrator (and its
    bounded-wait helper).  No freshness read, no cooldown, no dedupe: two
    identical requests are two intentional transactions and serialize.
    """

    canonical = normalize_mutation_regions(regions)
    if hold_mode not in _HOLD_MODES:
        raise MutationLeaseAcquisitionError(
            f"hold_mode must be one of {sorted(_HOLD_MODES)}, not {hold_mode!r}"
        )
    config = _governance_config()
    root = gov.get_jobs_root(jobs_root)
    # §7.1 step 2: S04 hard-stop consultation BEFORE any artifact write —
    # through the ONE shared admission gate (a hard barrier OR a live
    # barrier_required artifact refuses identically, §9.4).
    from .coherence.admission import require_coherence_mutation_admission

    await require_coherence_mutation_admission(
        coherence_paths(account_scope_id, jobs_root=root),
        operation=f"mutation lease acquisition ({operation_kind})",
    )
    paths = governance_paths(root)
    async with gov.async_os_lock(
        paths.admission_mutex,
        timeout_seconds=mutex_wait_seconds,
        cancel_check=cancel_check,
    ):
        sweep = _sweep_with_optional_timing(
            paths.jobs_root,
            sweep_kwargs,
            monotonic_fn=monotonic_fn,
            sweep_timing=sweep_timing,
        )
        # A2: a sweep-produced recovery plan / newly established
        # barrier_required artifact refuses the acquisition BEFORE the
        # candidate artifact is written.
        if sweep.mutation_recovery_plans:
            raise MutationBarrierRequiredError(
                "mutation lease acquisition refused before candidate publication: "
                "the sweep established a barrier-required recovery plan (A2); "
                "retry after hard-stop recovery completes.",
                recovery_plans=sweep.mutation_recovery_plans,
                blocking_artifacts=[
                    str(plan.get("artifact_path")) for plan in sweep.mutation_recovery_plans
                ],
            )
        if sweep.unclassifiable_artifacts:
            artifact = sweep.unclassifiable_artifacts[0]
            raise MutationLeaseUnclassifiableError(
                f"Governance state is unclassifiable at '{artifact}'; inspect or "
                "remove it manually.",
                path=artifact,
            )
        if sweep.claimless_conflicts:
            conflict = sweep.claimless_conflicts[0]
            raise MutationLeaseConflictError(
                f"Claimless legacy CARTO job '{conflict.get('id')}' is alive or "
                "unverifiable and globally blocks mutation-lease acquisition.",
                conflict=conflict,
                retry_after=float(config.mutation_lease_retry_after_seconds),
                waitable=False,
            )
        conflict = _first_conflict_locked(
            regions=canonical,
            account_scope_id=account_scope_id,
            hold_mode=hold_mode,
            sweep=sweep,
            cache_by_id=cache_by_id,
            config=config,
        )
        if conflict is not None:
            raise conflict
        lease = build_mutation_lease_set(
            account_scope_id=account_scope_id,
            operation_kind=operation_kind,
            regions=canonical,
            transaction_id=transaction_id,
            lease_id=lease_id,
            owner_kind=owner_kind,
            hold_mode=hold_mode,
            now_epoch=now_epoch,
        )
        artifact_path = mutation_lease_path_for(lease.lease_id, paths.jobs_root)
        if artifact_path.exists():
            raise MutationLeaseConflictError(
                f"Mutation lease artifact already exists at '{artifact_path}'; "
                "refusing to overwrite another acquisition.",
                conflict={"artifact_path": str(artifact_path)},
                waitable=False,
            )
        remover = unlink_fn or (lambda path: path.unlink(missing_ok=True))
        created: list[Path] = []
        try:
            atomic_writer(artifact_path, lease.to_dict())
            created.append(artifact_path)
        except Exception as exc:
            # A writer can theoretically replace the target and then raise
            # before returning; the fresh lease_id identifies the artifact as
            # ours, so attempt exact rollback (Q3 doctrine); any residual
            # stays blocking and is reported.
            if not created and artifact_path.exists():
                created.append(artifact_path)
            residual: list[str] = []
            for path in reversed(created):
                try:
                    remover(path)
                except Exception:
                    residual.append(str(path))
            raise MutationLeaseAcquisitionError(
                "Mutation lease acquisition failed; every artifact created by "
                "this acquisition was rolled back before any mutation."
                + (
                    f" Residual blocking artifacts require manual recovery: {residual}"
                    if residual
                    else ""
                ),
                created_paths=[str(path) for path in created],
                residual_paths=residual,
            ) from exc
        return MutationLeaseHandle.from_lease(lease, artifact_path)


# ---------------------------------------------------------------------------
# Bounded lease-vs-lease waiting adapter (§7.3, H3) — outside every mutex
# ---------------------------------------------------------------------------


async def _cancel_check_async(cancel_check: Callable[[], Any] | None, path: Path) -> None:
    if cancel_check is None:
        return
    result = cancel_check()
    if inspect.isawaitable(result):
        result = await result
    if result:
        raise gov.MutexWaitCancelledError(
            f"Cancelled while waiting for a conflicting mutation lease to clear '{path}'.",
            path=path,
        )


async def _acquire_lease_with_bounded_wait_async(
    *,
    wait_seconds: float | None = None,
    poll_seconds: float | None = None,
    sleep_fn: Callable[[float], Any] = asyncio.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
    cancel_check: Callable[[], Any] | None = None,
    contention: dict[str, Any] | None = None,
    **acquire_kwargs: Any,
) -> MutationLeaseHandle:
    """The §7.3 bounded-wait adapter around repeated small admission
    transactions (H3: the SANCTIONED shape — waiting exists ONLY for
    mutation-lease-vs-mutation-lease contention, NEVER under
    ``admission.mutex``, and NEVER inside the substrate primitive).

    Two identical captures each receive their own lease/transaction and
    execute serially; a pathological hold returns the typed conflict with
    retry-after after the budget expires (no multi-minute hidden wait).
    """

    config = _governance_config()
    budget = (
        float(config.mutation_lease_wait_seconds) if wait_seconds is None else float(wait_seconds)
    )
    poll = (
        float(config.mutation_lease_poll_seconds) if poll_seconds is None else float(poll_seconds)
    )
    start = monotonic_fn()
    deadline = start + max(0.0, budget)
    count = 0
    while True:
        try:
            # Chain 2 Round 2 (F1): forward the adapter's clock into the raw
            # acquisition helper so its §15.3 sweep measurement uses the SAME
            # injected monotonic_fn as every other span (previously the raw
            # helper fell back to real time.monotonic).
            handle = await acquire_mutation_lease_set_async(
                cancel_check=cancel_check, monotonic_fn=monotonic_fn, **acquire_kwargs
            )
            if contention is not None:
                contention["waited_seconds"] = max(0.0, monotonic_fn() - start)
                contention["contention_count"] = count
            return handle
        except MutationLeaseConflictError as exc:
            if not exc.waitable:
                raise
            count += 1
            now = monotonic_fn()
            if now >= deadline:
                # Chain 2 (A2): the bounded wait has ENDED — the re-raised
                # refusal carries the configured retry guidance, the waited
                # duration, and the contention count, and is no longer
                # marked waitable (a fresh wait is the caller's decision,
                # never a hidden continuation of this one).  Immediate
                # long-lived/CARTO refusals (waitable=False above) are
                # untouched.
                exc.conflict["waited_seconds"] = max(0.0, now - start)
                exc.conflict["contention_count"] = count
                exc.retry_after = float(config.mutation_lease_retry_after_seconds)
                exc.waitable = False
                raise
            paths = governance_paths(acquire_kwargs.get("jobs_root"))
            await _cancel_check_async(cancel_check, paths.admission_mutex)
            awaited = sleep_fn(min(poll, max(0.0, deadline - now)))
            if inspect.isawaitable(awaited):
                await awaited


# ---------------------------------------------------------------------------
# Lifecycle phases (§8) — durable write-ahead, token-verified, idempotent
# ---------------------------------------------------------------------------


def _verify_owner_token(
    handle: MutationLeaseHandle,
    lease: MutationLeaseSet,
    *,
    pid_identity: gov.ProcessIdentity | None = None,
) -> None:
    if (
        lease.lease_id != handle.lease_id
        or lease.transaction_id != handle.transaction_id
        or lease.account_scope_id != handle.account_scope_id
    ):
        raise MutationLeasePhaseError(
            f"mutation lease token mismatch at '{handle.artifact_path}'; "
            "the replacement artifact is preserved."
        )
    # U01 C7 (R2 self-authority): the token triple is unchanged; then pid
    # equal AND the lease's stable fields — when present — exactly equal the
    # caller's (a legacy lease decides on pid equality alone; the epoch
    # create-time is never consulted).
    identity = pid_identity or current_process_identity()
    if not gov._stored_identity_matches_current(
        gov.StoredOwnerIdentity.from_lease(lease), identity
    ):
        raise MutationLeasePhaseError(
            f"mutation lease at '{handle.artifact_path}' is owned by another "
            f"process (pid {lease.owner_pid}); this caller cannot advance it."
        )


# @beacon[
#   id=carto-governance@mutation-lease-phases,
#   slice_labels=carto-governance,ra-carto-jobs,ra-coherence,core-v1-keep,mci-lease-lifecycle,
#   kind=ast,
#   comment=S05 durable write-ahead lease lifecycle authority: monotonic acquired->sent->verified->journaled with same-phase exact-retry idempotence and skip/regression failure; sent must be durably fsynced BEFORE any network mutation (a failed phase write means DO NOT SEND); verified requires a verification kind; journaled requires exact durable journal proof (manifest head/base watermark + the immutable record naming the same transaction) before the phase is written; every update runs as a brief token-verified admission.mutex fsync+replace with no network/coherence replay.,
# ]
async def advance_mutation_lease_phase_async(
    handle: MutationLeaseHandle,
    *,
    target_phase: str,
    verification_kind: str | None = None,
    bounded_summary: str | None = None,
    journal_sequence: int | None = None,
    journal_transaction_id: str | None = None,
    jobs_root: str | os.PathLike[str] | None = None,
    mutex_wait_seconds: float = DEFAULT_MUTEX_WAIT_SECONDS,
    cancel_check: Callable[[], Any] | None = None,
    atomic_writer: Callable[[str | os.PathLike[str], Mapping[str, Any]], Any] = atomic_write_json,
    now_epoch: float | None = None,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> MutationLeaseSet:
    """Advance one live-owned lease through its monotonic lifecycle (§8.1).

    ``sent`` must be DURABLE before the network mutation (§8.2 — on a failed
    phase write the caller MUST NOT send).  ``verified`` means a conclusive
    canonical outcome exists.  ``journaled`` additionally requires exact
    durable journal proof BEFORE the phase is written (§8.3): the manifest
    head (or base watermark) covers the sequence AND the immutable record
    names the same transaction.
    """

    if target_phase not in {"sent", "verified", "journaled"}:
        raise MutationLeasePhaseError(
            f"mutation lease phase target must be sent/verified/journaled, not {target_phase!r}"
        )
    if target_phase == "verified" and not (verification_kind and str(verification_kind).strip()):
        raise MutationLeasePhaseError("verified requires a nonblank verification_kind")
    if target_phase == "journaled":
        if (
            isinstance(journal_sequence, bool)
            or not isinstance(journal_sequence, int)
            or journal_sequence < 1
        ):
            raise MutationLeasePhaseError("journaled requires journal_sequence >= 1")
        if not journal_transaction_id or not str(journal_transaction_id).strip():
            raise MutationLeasePhaseError("journaled requires a nonblank journal_transaction_id")
        if str(journal_transaction_id) != handle.transaction_id:
            raise MutationLeasePhaseError(
                "journaled journal_transaction_id must equal the lease transaction id "
                "(lease identity IS transaction identity, invariant 2)"
            )
        root = gov.get_jobs_root(jobs_root)
        if not _transaction_journaled_proof(
            coherence_paths(handle.account_scope_id, jobs_root=root),
            transaction_id=str(journal_transaction_id),
            journal_sequence=int(journal_sequence),
        ):
            raise MutationLeasePhaseError(
                "journaled requires exact durable journal proof BEFORE the phase "
                "write (§8.3): the manifest head/base watermark does not cover "
                f"sequence {journal_sequence} with a record naming this transaction"
            )
    root = gov.get_jobs_root(jobs_root)
    paths = governance_paths(root)
    artifact_path = Path(handle.artifact_path)
    # §15.3 (Chain 2, A3): measure the durable phase-write block and emit the
    # ONE structured timing event (fires on success AND failure — a failed
    # phase write is exactly the DO-NOT-SEND signal and its cost is real).
    write_started = monotonic_fn()
    try:
        async with gov.async_os_lock(
            paths.admission_mutex,
            timeout_seconds=mutex_wait_seconds,
            cancel_check=cancel_check,
        ):
            try:
                lease = read_mutation_lease_set(artifact_path)
            except FileNotFoundError as exc:
                raise MutationLeasePhaseError(
                    f"mutation lease artifact is absent at '{artifact_path}'"
                ) from exc
            _verify_owner_token(handle, lease)
            current = _PHASE_ORDER[lease.phase]
            target = _PHASE_ORDER[target_phase]
            if target == current:
                # Same-phase exact retry is idempotent (§8.1) — identical
                # evidence only; conflicting evidence on a retry fails loudly.
                if target_phase == "journaled" and (
                    lease.journal_sequence != journal_sequence
                    or lease.journal_transaction_id != journal_transaction_id
                ):
                    raise MutationLeasePhaseError(
                        "journaled retry carries different journal evidence"
                    )
                return lease
            if target != current + 1:
                raise MutationLeasePhaseError(
                    f"illegal lease phase transition {lease.phase} -> {target_phase} "
                    "(monotonic acquired->sent->verified->journaled; no skips/regressions)"
                )
            changes: dict[str, Any] = {"phase": target_phase}
            if target_phase == "journaled":
                changes["journal_sequence"] = int(journal_sequence)
                changes["journal_transaction_id"] = str(journal_transaction_id)
            updated = lease.with_updates(now=gov.utc_now_iso(now_epoch), **changes)
            atomic_writer(artifact_path, updated.to_dict())
            return updated
    finally:
        _emit_lease_timing(
            f"phase_write:{target_phase}",
            MutationLeaseTimingRecord(
                phase_write_ms=max(0.0, (monotonic_fn() - write_started) * 1000.0)
            ),
        )


# @beacon[
#   id=auto-beacon@mark_mutation_sent-srqe,
#   role=mark_mutation_sent,
#   slice_labels=mci-lease-lifecycle,
#   kind=ast,
# ]
async def mark_mutation_sent(handle: MutationLeaseHandle, **kwargs: Any) -> MutationLeaseSet:
    """§8.2 write-ahead send mark: DURABLE before the network mutation."""

    return await advance_mutation_lease_phase_async(handle, target_phase="sent", **kwargs)


# @beacon[
#   id=auto-beacon@mark_mutation_verified-phsc,
#   role=mark_mutation_verified,
#   slice_labels=mci-lease-lifecycle,
#   kind=ast,
# ]
async def mark_mutation_verified(
    handle: MutationLeaseHandle,
    verification_kind: str,
    bounded_summary: str | None = None,
    **kwargs: Any,
) -> MutationLeaseSet:
    """§8.1 verified mark: a conclusive canonical outcome exists."""

    return await advance_mutation_lease_phase_async(
        handle,
        target_phase="verified",
        verification_kind=verification_kind,
        bounded_summary=bounded_summary,
        **kwargs,
    )


# @beacon[
#   id=auto-beacon@mark_mutation_journaled-wrc9,
#   role=mark_mutation_journaled,
#   slice_labels=mci-lease-lifecycle,
#   kind=ast,
# ]
async def mark_mutation_journaled(
    handle: MutationLeaseHandle,
    journal_sequence: int,
    journal_transaction_id: str,
    **kwargs: Any,
) -> MutationLeaseSet:
    """§8.3 journaled mark: exact durable record+head proof required first."""

    return await advance_mutation_lease_phase_async(
        handle,
        target_phase="journaled",
        journal_sequence=journal_sequence,
        journal_transaction_id=journal_transaction_id,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# Live-owner release (§8.4) — exact-token, disposition-gated, supervised
# ---------------------------------------------------------------------------


def _release_mutation_lease_locked_outcome(
    handle: MutationLeaseHandle,
    *,
    disposition: str,
    barrier_evidence_ok: bool,
    jobs_root: str | os.PathLike[str] | None = None,
    unlink_fn: Callable[[Path], Any] | None = None,
) -> CleanupAttemptResult:
    """Classify one exact lease release while ``admission.mutex`` is held."""

    artifact_path = Path(handle.artifact_path)
    artifact_paths = (str(artifact_path),)
    try:
        lease = read_mutation_lease_set(artifact_path)
    except FileNotFoundError:
        return CleanupAttemptResult("already_absent", artifact_paths)
    except Exception as exc:  # noqa: BLE001 — blocked fail-closed
        return CleanupAttemptResult("blocked", artifact_paths, str(exc))
    if (
        lease.lease_id != handle.lease_id
        or lease.transaction_id != handle.transaction_id
        or lease.account_scope_id != handle.account_scope_id
    ):
        return CleanupAttemptResult(
            "token_mismatch_or_ambiguous",
            artifact_paths,
            "lease token mismatch; replacement artifact preserved",
        )
    # Disposition preconditions (§8.4): a plain release from sent/verified
    # is FORBIDDEN — an unresolved outcome never disappears cleanly.
    if disposition == "journaled":
        if lease.phase != "journaled":
            raise MutationLeasePhaseError(
                f"release disposition 'journaled' requires the journaled phase "
                f"(durable publication proven first); current phase is {lease.phase!r}"
            )
    elif disposition == "nothing_sent":
        if lease.phase != "acquired":
            raise MutationLeasePhaseError(
                f"release disposition 'nothing_sent' requires the acquired phase; "
                f"current phase is {lease.phase!r} — a sent/verified lease is never "
                "released without a resolved outcome"
            )
    elif disposition == "conclusively_not_committed":
        if lease.phase not in {"sent", "verified"}:
            raise MutationLeasePhaseError(
                "release disposition 'conclusively_not_committed' requires the "
                f"sent or verified phase; current phase is {lease.phase!r}"
            )
    elif disposition == "hard_barrier_established":
        if not (lease.barrier_required or barrier_evidence_ok):
            raise MutationLeasePhaseError(
                "release disposition 'hard_barrier_established' requires the "
                "artifact's own barrier_required flag or exact S04 barrier "
                "generation evidence covered by the active barrier"
            )
    else:
        raise MutationLeasePhaseError(
            f"unknown release disposition {disposition!r} "
            f"(closed set: {sorted(_RELEASE_DISPOSITIONS)})"
        )
    remover = unlink_fn or (lambda path: path.unlink())
    try:
        remover(artifact_path)
    except FileNotFoundError:
        return CleanupAttemptResult("already_absent", artifact_paths)
    except Exception as exc:  # noqa: BLE001
        return CleanupAttemptResult("blocked", artifact_paths, str(exc))
    return CleanupAttemptResult("released", artifact_paths)


# @beacon[
#   id=carto-governance@mutation-lease-release,
#   slice_labels=carto-governance,ra-carto-jobs,ra-coherence,core-v1-keep,mci-lease-lifecycle,
#   kind=ast,
#   comment=S05 live-owner mutation-lease release authority: four closed dispositions (journaled / nothing_sent / conclusively_not_committed / hard_barrier_established) with phase/evidence preconditions enforced under admission.mutex — a plain sent/verified release is forbidden; exact-token bounded retry mirrors the audited Q3 release with one persistent process-local cleanup supervisor per obligation; token mismatch preserves the replacement and reports non-release without deleting it. Remediation Chain 3 (Item B): hard_barrier_established barrier-generation evidence is now generation-MONOTONIC — the counter is preserved across clears and the S02 epoch publisher is the only clearing authority, so hard_generation >= G is valid evidence whether G remains active (uncertainty represented) OR was conclusively cleared by a covering full refresh (uncertainty healed); a queued release obligation therefore survives an authoritative covering refresh instead of failing before the artifact is ever inspected, while a generation that was never reached (or an unrelated non-covering event) can never authorize deletion. Remediation Chain 4 (Item B — whole-body supervision): the exact cleanup-obligation handoff is established BEFORE the awaited hard_stop_state/barrier-generation evidence precheck, so cancellation, CoherenceLockError, or an equivalent infrastructure failure anywhere in the asynchronous body leaves either a released artifact or a retained artifact with exactly ONE supervised release obligation; caller-contract errors (unknown disposition, unmet phase/evidence preconditions) still fail loudly and are never queued.,
# ]
async def release_mutation_lease_set_async(
    handle: MutationLeaseHandle,
    *,
    disposition: str,
    barrier_generation: int | None = None,
    jobs_root: str | os.PathLike[str] | None = None,
    mutex_wait_seconds: float = DEFAULT_MUTEX_WAIT_SECONDS,
    cancel_check: Callable[[], Any] | None = None,
    unlink_fn: Callable[[Path], Any] | None = None,
    immediate_attempts: int = 3,
    retry_delay_seconds: float = 0.02,
    sleep_fn: Callable[[float], Any] = asyncio.sleep,
    queue_on_failure: bool = True,
    raise_on_failure: bool = True,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> list[str]:
    """Release one live-owned lease with bounded retry + supervision (§8.4).

    ``hard_barrier_established`` accepts the artifact's own
    ``barrier_required`` flag, or an exact S04 barrier generation that is
    either still ACTIVE or was CONCLUSIVELY CLEARED by a covering full
    refresh (generation-monotonic evidence, S05 Remediation Chain 3 Item B;
    verified OUTSIDE the mutex — the hard-stop read takes the coherence
    mutex and must never nest under ``admission.mutex``, invariant 12).
    """

    if disposition not in _RELEASE_DISPOSITIONS:
        raise MutationLeasePhaseError(
            f"unknown release disposition {disposition!r} "
            f"(closed set: {sorted(_RELEASE_DISPOSITIONS)})"
        )
    # §15.3 (Chain 2, A3): measure the release operation and emit the ONE
    # structured timing event on every exit (success, token-mismatch, and
    # bounded-retry failure alike).
    release_started = monotonic_fn()
    try:
        root = gov.get_jobs_root(jobs_root)
        paths = governance_paths(root)
        key = f"mutation-lease-release:{handle.lease_id}"
        artifact_paths = [handle.artifact_path]

        def _queue() -> None:
            if queue_on_failure:
                gov._schedule_cleanup_obligation(
                    key,
                    {
                        "key": key,
                        "kind": "mutation_lease_release",
                        "jobs_root": str(root),
                        "handle": {
                            "lease_id": handle.lease_id,
                            "transaction_id": handle.transaction_id,
                            "account_scope_id": handle.account_scope_id,
                            "regions": [region.to_dict() for region in handle.regions],
                            "hold_mode": handle.hold_mode,
                            "artifact_path": handle.artifact_path,
                        },
                        "disposition": disposition,
                        "barrier_generation": barrier_generation,
                        "mutex_wait_seconds": float(mutex_wait_seconds),
                        "artifact_paths": list(artifact_paths),
                    },
                )

        # Item B (S05 Remediation Chain 4): the exact cleanup-obligation
        # handoff is established HERE — before any awaited barrier-evidence
        # operation — and covers the whole asynchronous body: cancellation,
        # CoherenceLockError, or an equivalent infrastructure failure during
        # the hard_stop_state precheck (or any later step) leaves either a
        # released artifact or a retained artifact with exactly ONE
        # supervised release obligation.  Caller-contract errors (the
        # unknown disposition above; unmet phase/evidence preconditions
        # below) continue to fail loudly and are NEVER queued.
        barrier_evidence_ok = False
        if disposition == "hard_barrier_established" and barrier_generation is not None:
            status = await hard_stop_state(
                coherence_paths(handle.account_scope_id, jobs_root=root)
            )
            # S05 Remediation Chain 3 (Item B): generation-MONOTONIC
            # historical evidence.  The barrier generation counter is
            # monotonic and PRESERVED across clears, and the S02 epoch
            # publisher is the ONLY clearing authority — so a counter >= G
            # means exactly one of two safe states: (a) the barrier is
            # still ACTIVE at/above G (the lease's uncertainty remains
            # represented — the pre-Chain-3 case), or (b) generation G was
            # CONCLUSIVELY CLEARED by an authoritative full refresh whose
            # cut covered it (the uncertainty G represented is healed,
            # which is sufficient historical evidence for exact-token
            # release).  A counter < G is unreachable once G was genuinely
            # raised, so an unrelated non-covering event can never
            # authorize the deletion — and a queued release obligation
            # survives the covering refresh instead of failing before the
            # artifact is ever inspected.
            barrier_evidence_ok = bool(
                int(barrier_generation) >= 1
                and status.hard_generation >= int(barrier_generation)
            )
            if not barrier_evidence_ok:
                raise MutationLeasePhaseError(
                    f"release disposition 'hard_barrier_established': generation "
                    f"{barrier_generation} was never raised, or was neither active "
                    f"nor conclusively cleared by a covering refresh (current "
                    f"barrier generation counter {status.hard_generation})"
                )
        outcome = CleanupAttemptResult("blocked", tuple(artifact_paths))
        try:
            for attempt in range(max(1, int(immediate_attempts))):
                async with gov.async_os_lock(
                    paths.admission_mutex,
                    timeout_seconds=mutex_wait_seconds,
                    cancel_check=cancel_check,
                ):
                    outcome = _release_mutation_lease_locked_outcome(
                        handle,
                        disposition=disposition,
                        barrier_evidence_ok=barrier_evidence_ok,
                        jobs_root=paths.jobs_root,
                        unlink_fn=unlink_fn,
                    )
                artifact_paths = list(outcome.artifact_paths)
                if outcome.status in {"released", "already_absent"}:
                    gov._clear_cleanup_obligation(key)
                    return []
                if outcome.status == "token_mismatch_or_ambiguous":
                    gov._clear_cleanup_obligation(key)
                    LOGGER.warning(
                        "Mutation lease release token mismatch at %s; exact original "
                        "artifact is absent and the replacement is preserved.",
                        outcome.artifact_paths[0] if outcome.artifact_paths else handle.artifact_path,
                    )
                    return []
                if attempt + 1 < max(1, int(immediate_attempts)):
                    awaited = sleep_fn(float(retry_delay_seconds))
                    if inspect.isawaitable(awaited):
                        await awaited
        except asyncio.CancelledError:
            _queue()
            raise
        except MutationLeasePhaseError:
            raise
        except BaseException as exc:  # noqa: BLE001
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            _queue()
            message = (
                "Mutation lease release could not acquire or use admission.mutex; "
                f"region ownership remains fail-closed at {artifact_paths}: {exc}"
            )
            if raise_on_failure:
                raise MutationLeaseReleaseError(message, artifact_paths=artifact_paths) from exc
            return list(artifact_paths)
        _queue()
        message = (
            f"Mutation lease release remains fail-closed after bounded retry; blocking "
            f"artifacts: {artifact_paths}. Automatic cleanup retry remains active."
        )
        if raise_on_failure:
            raise MutationLeaseReleaseError(message, artifact_paths=artifact_paths)
        return list(artifact_paths)
    except asyncio.CancelledError:
        # Item B (S05 Remediation Chain 4): cancellation anywhere in the
        # asynchronous body (including the barrier-evidence precheck)
        # preserves the artifact under the ONE supervised obligation.
        _queue()
        raise
    except (MutationLeasePhaseError, MutationLeaseReleaseError):
        # Caller-contract errors and the already-supervised bounded-retry
        # failure: fail loudly — never (re)queued by this outer handoff.
        raise
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as exc:  # noqa: BLE001
        # CoherenceLockError / equivalent infrastructure failure during the
        # barrier-evidence precheck or any other awaited step before the
        # artifact was released: the lease remains owned — retain it under
        # exactly ONE supervised release obligation.
        _queue()
        message = (
            "Mutation lease release could not complete its barrier-evidence "
            "precheck or an equivalent infrastructure step; region ownership "
            f"remains fail-closed at {artifact_paths}: {exc}"
        )
        if raise_on_failure:
            raise MutationLeaseReleaseError(message, artifact_paths=artifact_paths) from exc
        return list(artifact_paths)
    finally:
        _emit_lease_timing(
            "release",
            MutationLeaseTimingRecord(
                release_ms=max(0.0, (monotonic_fn() - release_started) * 1000.0)
            ),
        )


# ---------------------------------------------------------------------------
# ADOPT -> LEASE -> REVALIDATE (§12) — the SOLE production acquisition path
# ---------------------------------------------------------------------------


async def _rescan_conflicts_after_rebase(
    *,
    jobs_root: str | os.PathLike[str] | None,
    regions: Sequence[MutationRegion],
    account_scope_id: str,
    hold_mode: str,
    cache_by_id: Mapping[str, Mapping[str, Any]] | None,
    exclude_lease_id: str,
    config: Any,
    sweep_kwargs: Mapping[str, Any] | None,
    cancel_check: Callable[[], Any] | None,
    monotonic_fn: Callable[[], float] = time.monotonic,
    sweep_timing: dict[str, float] | None = None,
) -> MutationLeaseConflictError | None:
    """The A1b post-acquisition COMPLETE overlap rescan (§12.3 step 7).

    Under ``admission.mutex`` (briefly — chain rehydration is pure dict
    walks over the immutable rebased view, no I/O), rerun the ENTIRE
    overlap predicate against ALL live CARTO claims and mutation leases
    with ancestor chains rehydrated from the rebased view, excluding ONLY
    the candidate's own lease id.  Mandatory even when the candidate
    region set is unchanged: another live key may have moved relative to
    the unchanged candidate key (the S05 three-operation topology race).
    """

    paths = governance_paths(jobs_root)
    async with gov.async_os_lock(paths.admission_mutex, cancel_check=cancel_check):
        sweep = _sweep_with_optional_timing(
            paths.jobs_root,
            sweep_kwargs,
            monotonic_fn=monotonic_fn,
            sweep_timing=sweep_timing,
        )
        if sweep.mutation_recovery_plans:
            raise MutationBarrierRequiredError(
                "mutation lease revalidation refused: the sweep established a "
                "barrier-required recovery plan (A2); retry after hard-stop "
                "recovery completes.",
                recovery_plans=sweep.mutation_recovery_plans,
                blocking_artifacts=[
                    str(plan.get("artifact_path")) for plan in sweep.mutation_recovery_plans
                ],
            )
        if sweep.unclassifiable_artifacts:
            artifact = sweep.unclassifiable_artifacts[0]
            raise MutationLeaseUnclassifiableError(
                f"Governance state is unclassifiable at '{artifact}'; inspect or "
                "remove it manually.",
                path=artifact,
            )
        if sweep.claimless_conflicts:
            conflict = sweep.claimless_conflicts[0]
            raise MutationLeaseConflictError(
                f"Claimless legacy CARTO job '{conflict.get('id')}' is alive or "
                "unverifiable and globally blocks mutation-lease revalidation.",
                conflict=conflict,
                retry_after=float(config.mutation_lease_retry_after_seconds),
                waitable=False,
            )
        return _first_conflict_locked(
            regions=regions,
            account_scope_id=account_scope_id,
            hold_mode=hold_mode,
            sweep=sweep,
            cache_by_id=cache_by_id,
            config=config,
            exclude_lease_id=exclude_lease_id,
        )


async def _release_candidate_lease_after_failure(
    handle: MutationLeaseHandle, *, jobs_root: Any
) -> None:
    """Item A (S05 Remediation Chain 4): ownership-total admission cleanup.

    Release an ACQUIRED candidate lease whose revalidated admission failed
    before the result returned — manifest-head read failure, cancellation
    or error during ``rebase_during_admission``, rebased region derivation
    failure, rescan failure, or the final hard-stop recheck, across every
    BaseException class.  The exact-token release runs with disposition
    ``nothing_sent`` (the candidate is acquired-phase, so nothing was ever
    sent).  When the release itself cannot complete, the release authority
    has already registered the ONE supervised mutation-lease-release
    cleanup obligation and the artifact is preserved — the original
    admission failure propagates regardless.
    """

    try:
        await release_mutation_lease_set_async(
            handle, disposition="nothing_sent", jobs_root=jobs_root
        )
    except BaseException as exc:  # noqa: BLE001 — best-effort cleanup; the
        LOGGER.warning(  # supervised release obligation retains the artifact.
            "mutation lease admission cleanup: candidate release did not complete "
            "for lease %s; the supervised mutation-lease-release obligation "
            "retains the artifact: %s",
            getattr(handle, "lease_id", "?"),
            exc,
        )


# @beacon[
#   id=carto-governance@mutation-lease-orchestrator,
#   slice_labels=carto-governance,ra-carto-jobs,ra-coherence,nexus--architecture,core-v1-keep,mci-lease-lifecycle,
#   kind=ast,
#   comment=S05 ADOPT->LEASE->REVALIDATE orchestrator (A1/A1b/A1c — the SOLE production mutation-lease acquisition path; raw acquisition is fenced to substrate internals): adopt manifest head T1, derive typed regions from the immutable view, acquire via the bounded-wait adapter, then re-read the manifest head; on an advanced head rebase through the narrow admission-phase seam, re-derive regions, and rerun the COMPLETE overlap rescan against every live owner (excluding only the candidate lease id) with chains rehydrated from the rebased view; unchanged candidate regions with no newly discovered conflict retain the lease (unrelated journal activity never forces a retry); changed regions or a discovered conflict release with nothing_sent and reacquire exactly once — never spin; the hard-stop gate rechecks before the finalized handle/snapshot returns; the finalized task snapshot then stays frozen one-generation end-to-end (§12.4). S05 Remediation Chain 4 (Item A — ownership-total): from the moment the candidate handle exists, EVERY BaseException path before the result returns (manifest-head read, rebase cancellation/error, rebased region derivation, rescan, final hard-stop recheck) exact-token releases the candidate with nothing_sent via the per-attempt wrapper — or, when the release cannot complete, preserves the artifact under the ONE supervised mutation-lease-release obligation; ownership successfully returned to the caller is never released.,
# ]
async def acquire_revalidated_mutation_lease_async(
    *,
    client: Any,
    operation_label: str,
    operation_kind: str,
    region_factory: Callable[[Any], Iterable[MutationRegion | Mapping[str, Any]]],
    transaction_id: str,
    hold_mode: str = "short",
    owner_kind: str = "process",
    cancel_check: Callable[[], Any] | None = None,
    jobs_root: str | os.PathLike[str] | None = None,
    wait_seconds: float | None = None,
    poll_seconds: float | None = None,
    sleep_fn: Callable[[float], Any] = asyncio.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
    atomic_writer: Callable[[str | os.PathLike[str], Mapping[str, Any]], Any] = atomic_write_json,
    unlink_fn: Callable[[Path], Any] | None = None,
    sweep_kwargs: Mapping[str, Any] | None = None,
) -> MutationLeaseAcquisitionResult:
    """ADOPT -> LEASE -> REVALIDATE — the universal production acquisition
    contract for EVERY governed mutation lease (A1c universality).

    The caller MUST invoke this as the operation's adoption point (S07's
    ADOPT step): the initial T1 snapshot is an admission work product, not
    yet exposed as the operation's stable execution view; after this
    returns, the finalized task-local snapshot is frozen one-generation
    end-to-end (§12.4).  Pure synchronous region factories receive the
    explicit snapshot and perform no manifest I/O.
    """

    from .coherence.admission import require_coherence_mutation_admission
    from .coherence.operation_cache import (
        _authority_identity,
        current_operation_cache,
        establish_admission_snapshot,
        rebase_during_admission,
    )

    if not transaction_id or not str(transaction_id).strip():
        raise MutationLeaseAcquisitionError(
            "transaction_id is required (lease identity is transaction identity)"
        )
    transaction_id = str(transaction_id)
    config = _governance_config()
    coherence = client._coherence_paths()
    account = coherence.account_root.name
    if jobs_root is not None:
        root = gov.get_jobs_root(jobs_root)
        coherence = coherence_paths(account, jobs_root=root)
    else:
        root = coherence.account_root.parent.parent

    # 1. Establish/enter the S03 operation boundary and adopt manifest head T1.
    # §15.3 (Chain 2, A3): bounded internal timing accumulators — populated
    # through the admission and emitted as ONE record at finalization.
    adoption_ms = 0.0
    region_derivation_ms = 0.0
    sweep_timing: dict[str, float] = {}
    existing = current_operation_cache(required=False)
    if existing is not None and existing.owner is _authority_identity(client):
        snapshot = existing
    else:
        adoption_started = monotonic_fn()
        snapshot = await establish_admission_snapshot(
            client, operation_label, cancel_check=cancel_check
        )
        adoption_ms += max(0.0, (monotonic_fn() - adoption_started) * 1000.0)

    def _head_advanced_since(view: Any) -> bool:
        manifest = read_manifest(coherence, required=True)
        assert manifest is not None
        return (
            manifest.epoch_id != view.epoch_id
            or manifest.journal_head_seq != view.adopted_sequence
        )

    async def _finalize(handle: MutationLeaseHandle, view: Any, contention: dict[str, Any], disposition: str) -> MutationLeaseAcquisitionResult:
        # §12.3 step 11: recheck the S04 hard-stop state before returning.
        # A barrier raised MID-ADMISSION refuses here; the per-attempt
        # ownership wrapper below exact-token releases the acquired
        # candidate before the refusal escapes (Item A — never leaked).
        await require_coherence_mutation_admission(
            coherence, operation=f"mutation lease acquisition ({operation_kind})"
        )
        timings = MutationLeaseTimingRecord(
            adoption_ms=adoption_ms,
            region_derivation_ms=region_derivation_ms,
            admission_sweep_ms=float(sweep_timing.get("admission_sweep_ms", 0.0)),
            waited_ms=max(0.0, float(contention.get("waited_seconds", 0.0)) * 1000.0),
        )
        _emit_lease_timing("acquisition", timings)
        return MutationLeaseAcquisitionResult(
            handle=handle,
            waited_seconds=float(contention.get("waited_seconds", 0.0)),
            contention_count=int(contention.get("contention_count", 0)),
            revalidation_disposition=disposition,
            adopted_epoch_id=view.epoch_id,
            adopted_sequence=view.adopted_sequence,
            finalized_snapshot=current_operation_cache(required=False),
            timings=timings,
        )

    contention: dict[str, Any] = {"waited_seconds": 0.0, "contention_count": 0}
    region_started = monotonic_fn()
    regions = normalize_mutation_regions(region_factory(snapshot))
    region_derivation_ms += max(0.0, (monotonic_fn() - region_started) * 1000.0)
    reacquired = False
    for attempt in (1, 2):
        # 3/9. Acquire the lease set over the current region derivation.
        per_attempt: dict[str, Any] = {}
        handle = await _acquire_lease_with_bounded_wait_async(
            account_scope_id=account,
            operation_kind=operation_kind,
            regions=regions,
            transaction_id=transaction_id,
            hold_mode=hold_mode,
            owner_kind=owner_kind,
            jobs_root=root,
            cache_by_id=snapshot.nodes_by_id,
            wait_seconds=wait_seconds,
            poll_seconds=poll_seconds,
            sleep_fn=sleep_fn,
            monotonic_fn=monotonic_fn,
            cancel_check=cancel_check,
            atomic_writer=atomic_writer,
            unlink_fn=unlink_fn,
            sweep_kwargs=sweep_kwargs,
            sweep_timing=sweep_timing,
            contention=per_attempt,
        )
        contention["waited_seconds"] += float(per_attempt.get("waited_seconds", 0.0))
        contention["contention_count"] += int(per_attempt.get("contention_count", 0))

        # 4/5. Post-acquisition manifest-head revalidation (lock-free read).
        # Item A (S05 Remediation Chain 4): the candidate lease is OWNED
        # from here until the result returns.  EVERY BaseException path —
        # manifest-head read failure, cancellation/error during
        # rebase_during_admission, rebased region derivation failure,
        # rescan failure, or the final hard-stop recheck — either
        # exact-token releases it (disposition nothing_sent) or, when the
        # release itself cannot complete, preserves the artifact under the
        # ONE supervised mutation-lease-release obligation.  Deliberate
        # release sites null the handle so the wrapper never re-releases;
        # ownership successfully returned to the caller is never released.
        try:
            if not _head_advanced_since(snapshot.view):
                # Head unchanged: any governed topology mutation that could
                # change overlap is already in T1 or still holds a
                # conflicting lease/claim.  For the SECOND (reacquired)
                # acquisition the spec repeats the full overlap rescan
                # (§12.3 step 9).
                if attempt == 2:
                    conflict = await _rescan_conflicts_after_rebase(
                        jobs_root=root,
                        regions=regions,
                        account_scope_id=account,
                        hold_mode=hold_mode,
                        cache_by_id=snapshot.nodes_by_id,
                        exclude_lease_id=handle.lease_id,
                        config=config,
                        sweep_kwargs=sweep_kwargs,
                        cancel_check=cancel_check,
                        monotonic_fn=monotonic_fn,
                        sweep_timing=sweep_timing,
                    )
                    if conflict is not None:
                        await release_mutation_lease_set_async(
                            handle, disposition="nothing_sent", jobs_root=root
                        )
                        handle = None
                        raise conflict
                return await _finalize(
                    handle,
                    snapshot.view,
                    contention,
                    "released_reacquired_regions_changed" if reacquired else "head_unchanged",
                )

            # 6/7. Head advanced: rebase during the admission phase,
            # re-derive, and rerun the COMPLETE overlap predicate (A1b).
            adoption_started = monotonic_fn()
            rebased = await rebase_during_admission(
                client, operation_label, cancel_check=cancel_check
            )
            adoption_ms += max(0.0, (monotonic_fn() - adoption_started) * 1000.0)
            region_started = monotonic_fn()
            regions2 = normalize_mutation_regions(region_factory(rebased))
            region_derivation_ms += max(0.0, (monotonic_fn() - region_started) * 1000.0)
            conflict = await _rescan_conflicts_after_rebase(
                jobs_root=root,
                regions=regions2,
                account_scope_id=account,
                hold_mode=hold_mode,
                cache_by_id=rebased.nodes_by_id,
                exclude_lease_id=handle.lease_id,
                config=config,
                sweep_kwargs=sweep_kwargs,
                cancel_check=cancel_check,
                monotonic_fn=monotonic_fn,
                sweep_timing=sweep_timing,
            )
            # 8. Unchanged candidate regions AND no newly discovered
            # conflict: retain the lease; unrelated journal activity never
            # forces a retry.
            if regions2 == regions and conflict is None:
                return await _finalize(
                    handle,
                    rebased.view,
                    contention,
                    "released_reacquired_regions_changed" if reacquired else "head_advanced_regions_unchanged",
                )
            # 9/10. Changed regions or a discovered conflict: release and
            # either reacquire exactly once (attempt 1) or fail without
            # spinning.
            await release_mutation_lease_set_async(
                handle, disposition="nothing_sent", jobs_root=root
            )
            handle = None
            if attempt == 2:
                if conflict is not None:
                    raise conflict
                raise MutationLeaseFootprintChangedError(
                    "mutation lease region set changed across two admissions; "
                    "refusing to spin (retry the operation for a fresh basis)"
                )
            if conflict is not None and not conflict.waitable:
                raise conflict
            snapshot = rebased
            regions = regions2
            reacquired = True
        except BaseException:
            if handle is not None:
                await _release_candidate_lease_after_failure(handle, jobs_root=root)
            raise
    raise MutationLeaseFootprintChangedError(  # pragma: no cover - unreachable
        "mutation lease revalidation exhausted its bounded acquisition attempts"
    )


# ---------------------------------------------------------------------------
# Transition-mode CREATE coverage warning (§14) — diagnostic, never authority
# ---------------------------------------------------------------------------

_COVERAGE_WARNED_KEYS: set[str] = set()


def _hint_covers_parent(coverage_hint: Any, account_scope_id: str | None, parent_uuid: str | None) -> bool:
    """Basic account/region ownership identity for a PASSED hint (§14.2).

    Inspects only the passed token/handle — NEVER the governance directory
    (a directory scan could let an ungoverned caller borrow another
    operation's lease).  Stored chains are sufficient here because this is a
    diagnostic suppressor, never an authorization decision.
    """

    if coverage_hint is None:
        return False
    hint_account: str | None = None
    covers = False
    if isinstance(coverage_hint, MutationLeaseHandle):
        hint_account = coverage_hint.account_scope_id
        if parent_uuid:
            for region in coverage_hint.regions:
                if region.kind == "child_set" and region.parent_uuid == parent_uuid:
                    covers = True
                elif region.kind == "exact_node" and region.node_uuid == parent_uuid:
                    covers = True
                elif region.kind == "subtree" and parent_uuid in region.ancestor_chain:
                    covers = True
    elif isinstance(coverage_hint, Mapping):
        # A CARTO claim artifact: account + footprint ancestor coverage.
        hint_account = str(coverage_hint.get("account_scope_id") or "") or None
        if parent_uuid:
            chain = coverage_hint.get("ancestor_chain") or []
            if coverage_hint.get("root_uuid") == parent_uuid or parent_uuid in chain:
                covers = True
    else:
        return False
    if account_scope_id and hint_account and account_scope_id != hint_account:
        return False
    return covers


# @beacon[
#   id=carto-governance@create-coverage-warning,
#   slice_labels=carto-governance,ra-carto-jobs,ra-workflowy-cache,core-v1-keep,mci-lease-seams,
#   kind=ast,
#   comment=S05 §14 transition-mode create-funnel coverage warning (diagnostic only, never authorization): invoked by WorkFlowyClientCore.create_node itself on every production entry before the send path; a passed lease/claim hint suppresses the structured warning ONLY on basic account/region ownership identity; no hint (or a mismatched hint) logs once per callsite per process; the helper NEVER scans the governance directory for a convenient overlapping owner — S07 replaces the hint with transaction-bound MutationContext and S11 flips to hard enforcement.,
# ]
def warn_create_governance_coverage(
    *,
    operation_label: str,
    caller_summary: str,
    account_scope_id: str | None = None,
    parent_uuid: str | None = None,
    coverage_hint: Any = None,
    logger: Any = None,
    dedupe_key: str | None = None,
) -> bool:
    """§14 transition-mode create-funnel coverage warning (diagnostic only).

    Returns True when a warning was emitted.  A passed hint suppresses the
    warning ONLY via :func:`_hint_covers_parent` identity — the hint confers
    NO authorization, and this helper performs NO governance-directory scan
    (permanent-fence locked).  Warning volume is bounded: one emission per
    dedupe key (default: operation + caller summary) per process.
    """

    if _hint_covers_parent(coverage_hint, account_scope_id, parent_uuid):
        return False
    key = dedupe_key or f"{operation_label}:{caller_summary}"
    if key in _COVERAGE_WARNED_KEYS:
        return False
    _COVERAGE_WARNED_KEYS.add(key)
    log = logger or LOGGER
    log.warning(
        "TRANSITION COVERAGE WARNING: %s called WITHOUT a governance coverage "
        "hint (account=%s parent=%s caller=%s). Ungoverned creates are "
        "unsupported at coherence_mode=enforced (S07 MutationContext / S11 "
        "hard enforcement). This is a transition-mode diagnostic only.",
        operation_label,
        account_scope_id or "unknown",
        parent_uuid or "unknown",
        caller_summary,
    )
    return True
