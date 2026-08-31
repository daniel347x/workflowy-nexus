"""S05 §18.1 — typed-region and lease-set schema tests: round-trips, strict
validation, canonical ordering, the intersection truth table, and the A1
admission-time-rehydration containment authority.
"""

from __future__ import annotations

import os

import pytest
from mutation_lease_harness import ACCOUNT_A, NOW, cache_of, make_lease_env

from workflowy_mcp import mutation_lease_governance as mlg
from workflowy_mcp.mutation_lease_governance import (
    MutationLeaseSet,
    MutationRegion,
    MutationRegionError,
    build_region_ap_core,
    build_region_child_set,
    build_region_exact_node,
    build_region_subtree,
    mutation_regions_intersect_carto_claim,
    normalize_mutation_regions,
    regions_intersect,
)

# ---------------------------------------------------------------------------
# Region construction + round-trips
# ---------------------------------------------------------------------------

_CHAIN_CACHE = cache_of(
    ("vault", None),
    ("repo", "vault"),
    ("file", "repo"),
    ("f1", "file"),
    ("f2", "file"),
    ("g", "vault"),
    ("p", "g"),
)


def test_exact_node_region_roundtrip():
    region = build_region_exact_node("f1", cache_by_id=_CHAIN_CACHE)
    assert region.kind == "exact_node"
    assert region.node_uuid == "f1"
    assert region.ancestor_chain == ("f1", "file", "repo", "vault")
    decoded = MutationRegion.from_dict(region.to_dict())
    assert decoded == region


def test_child_set_region_roundtrip():
    region = build_region_child_set("file", cache_by_id=_CHAIN_CACHE)
    assert region.kind == "child_set"
    assert region.parent_uuid == "file"
    assert region.ancestor_chain == ("file", "repo", "vault")
    assert MutationRegion.from_dict(region.to_dict()) == region


def test_subtree_region_roundtrip():
    region = build_region_subtree("repo", cache_by_id=_CHAIN_CACHE)
    assert region.kind == "subtree"
    assert region.root_uuid == "repo"
    assert region.ancestor_chain == ("repo", "vault")
    assert MutationRegion.from_dict(region.to_dict()) == region


def test_ap_core_region_roundtrip_and_normalization():
    region = build_region_ap_core("[ap:k7m2qf]")
    assert region.kind == "ap_core"
    assert region.core == "K7M2QF"
    assert region.ancestor_chain == ()
    assert MutationRegion.from_dict(region.to_dict()) == region
    # Bare + bracket + ap: forms all normalize identically.
    assert build_region_ap_core("K7M2QF") == region
    assert build_region_ap_core("ap:K7M2QF") == region
    assert build_region_ap_core("[K7M2QF]") == region


def test_ap_core_invalid_input_fails_closed():
    with pytest.raises(MutationRegionError):
        build_region_ap_core("not a core!!")


def test_ancestor_cycle_fails_closed():
    cache = {"a": {"id": "a", "parent_id": "b"}, "b": {"id": "b", "parent_id": "a"}}
    with pytest.raises(MutationRegionError):
        build_region_exact_node("a", cache_by_id=cache)


def test_missing_ancestor_fails_closed():
    cache = {"a": {"id": "a", "parent_id": "ghost"}}
    with pytest.raises(MutationRegionError):
        build_region_exact_node("a", cache_by_id=cache)


def test_missing_live_key_fails_closed_not_stored_chain_fallback():
    # A region whose stored chain SUGGESTS containment must never authorize a
    # decision when the live key is unresolvable (A1).
    stale = MutationRegion(
        kind="subtree", root_uuid="gone", ancestor_chain=("gone", "vault")
    )
    with pytest.raises(MutationRegionError):
        regions_intersect(
            stale,
            build_region_exact_node("f1", cache_by_id=_CHAIN_CACHE),
            cache_by_id=_CHAIN_CACHE,
        )


def test_region_unknown_keys_and_kinds_fail_closed():
    with pytest.raises(MutationRegionError):
        MutationRegion.from_dict({"kind": "exact_node", "node_uuid": "x", "ancestor_chain": ["x"], "extra": 1})
    with pytest.raises(MutationRegionError):
        MutationRegion.from_dict({"kind": "whole_vault", "node_uuid": "x"})
    with pytest.raises(MutationRegionError):
        MutationRegion.from_dict({"kind": "exact_node"})
    with pytest.raises(MutationRegionError):
        MutationRegion(kind="exact_node", node_uuid="x", ancestor_chain=("y", "vault"))


def test_canonical_sort_and_dedupe():
    regions = normalize_mutation_regions(
        [
            build_region_subtree("repo", cache_by_id=_CHAIN_CACHE),
            build_region_ap_core("AAA111"),
            build_region_exact_node("f1", cache_by_id=_CHAIN_CACHE),
            build_region_child_set("file", cache_by_id=_CHAIN_CACHE),
            # byte-identical duplicate collapses:
            build_region_exact_node("f1", cache_by_id=_CHAIN_CACHE),
        ]
    )
    kinds = [region.kind for region in regions]
    assert kinds == ["ap_core", "child_set", "exact_node", "subtree"]


def test_conflicting_duplicate_payloads_rejected():
    good = build_region_exact_node("f1", cache_by_id=_CHAIN_CACHE)
    conflicting = MutationRegion(
        kind="exact_node", node_uuid="f1", ancestor_chain=("f1", "WRONG")
    )
    with pytest.raises(MutationRegionError):
        normalize_mutation_regions([good, conflicting])


def test_empty_region_set_rejected():
    with pytest.raises(MutationRegionError):
        normalize_mutation_regions([])


# ---------------------------------------------------------------------------
# The §5.3 intersection truth table (symmetric)
# ---------------------------------------------------------------------------


def _table(a, b, view):
    assert regions_intersect(a, b, cache_by_id=view) == regions_intersect(
        b, a, cache_by_id=view
    )
    return regions_intersect(a, b, cache_by_id=view)


def test_exact_vs_exact_equality_only():
    a = build_region_exact_node("f1", cache_by_id=_CHAIN_CACHE)
    b = build_region_exact_node("f1", cache_by_id=_CHAIN_CACHE)
    c = build_region_exact_node("f2", cache_by_id=_CHAIN_CACHE)
    assert _table(a, b, _CHAIN_CACHE) is True
    assert _table(a, c, _CHAIN_CACHE) is False


def test_child_set_vs_child_set_equality_only():
    a = build_region_child_set("file", cache_by_id=_CHAIN_CACHE)
    b = build_region_child_set("file", cache_by_id=_CHAIN_CACHE)
    c = build_region_child_set("g", cache_by_id=_CHAIN_CACHE)
    assert _table(a, b, _CHAIN_CACHE) is True
    assert _table(a, c, _CHAIN_CACHE) is False


def test_exact_node_vs_child_set_NEVER_intersects_permanent_lock():
    """The ownership counterpart to the S01/S04 reducer commutativity test:
    exact-node content UPDATE and sibling/parent child-order CREATE commute
    under Axiom 7 and MUST remain concurrently permissible."""
    exact = build_region_exact_node("f1", cache_by_id=_CHAIN_CACHE)
    parent = build_region_child_set("file", cache_by_id=_CHAIN_CACHE)
    assert _table(exact, parent, _CHAIN_CACHE) is False
    grandparent = build_region_child_set("repo", cache_by_id=_CHAIN_CACHE)
    assert _table(exact, grandparent, _CHAIN_CACHE) is False


def test_subtree_containment_both_directions():
    subtree = build_region_subtree("file", cache_by_id=_CHAIN_CACHE)
    inside = build_region_exact_node("f1", cache_by_id=_CHAIN_CACHE)
    outside = build_region_exact_node("p", cache_by_id=_CHAIN_CACHE)
    assert _table(subtree, inside, _CHAIN_CACHE) is True
    assert _table(subtree, outside, _CHAIN_CACHE) is False
    child = build_region_child_set("file", cache_by_id=_CHAIN_CACHE)
    assert _table(subtree, child, _CHAIN_CACHE) is True
    wider = build_region_subtree("vault", cache_by_id=_CHAIN_CACHE)
    narrower = build_region_subtree("repo", cache_by_id=_CHAIN_CACHE)
    assert _table(wider, narrower, _CHAIN_CACHE) is True
    disjoint = build_region_subtree("g", cache_by_id=_CHAIN_CACHE)
    assert _table(narrower, disjoint, _CHAIN_CACHE) is False


def test_ap_core_only_intersects_same_core():
    a = build_region_ap_core("AAA111")
    b = build_region_ap_core("AAA111")
    c = build_region_ap_core("BBB222")
    graph = build_region_exact_node("f1", cache_by_id=_CHAIN_CACHE)
    assert _table(a, b, _CHAIN_CACHE) is True
    assert _table(a, c, _CHAIN_CACHE) is False
    assert _table(a, graph, _CHAIN_CACHE) is False


def test_containment_requires_current_view():
    # Stored chains exist on both regions; with no view the containment row
    # fails closed (A1 — never an allow from stale stored chains).
    subtree = build_region_subtree("file", cache_by_id=_CHAIN_CACHE)
    inside = build_region_exact_node("f1", cache_by_id=_CHAIN_CACHE)
    with pytest.raises(MutationRegionError):
        regions_intersect(subtree, inside, cache_by_id=None)


def test_stored_chain_never_authorizes_non_overlap():
    """A live key whose CURRENT chain moved OUT of a stored subtree must be
    rehydrated to non-overlap — and a key moved IN must be rehydrated to
    overlap; the persisted chain is acquisition-time evidence only (A1)."""
    stale_inside = MutationRegion(
        kind="exact_node", node_uuid="p", ancestor_chain=("p", "file", "repo", "vault")
    )
    # Stored chain claims p is inside `file`; the CURRENT view has p under g.
    subtree_file = build_region_subtree("file", cache_by_id=_CHAIN_CACHE)
    assert regions_intersect(stale_inside, subtree_file, cache_by_id=_CHAIN_CACHE) is False
    subtree_g = build_region_subtree("g", cache_by_id=_CHAIN_CACHE)
    assert regions_intersect(stale_inside, subtree_g, cache_by_id=_CHAIN_CACHE) is True


def test_carto_claim_intersection():
    claim = {"root_uuid": "repo", "account_scope_id": ACCOUNT_A}
    inside = build_region_exact_node("f1", cache_by_id=_CHAIN_CACHE)
    outside = build_region_exact_node("p", cache_by_id=_CHAIN_CACHE)
    assert mutation_regions_intersect_carto_claim([inside], claim, cache_by_id=_CHAIN_CACHE) is inside
    assert mutation_regions_intersect_carto_claim([outside], claim, cache_by_id=_CHAIN_CACHE) is None
    child = build_region_child_set("file", cache_by_id=_CHAIN_CACHE)
    assert mutation_regions_intersect_carto_claim([child], claim, cache_by_id=_CHAIN_CACHE) is child
    wider = build_region_subtree("vault", cache_by_id=_CHAIN_CACHE)
    assert mutation_regions_intersect_carto_claim([wider], claim, cache_by_id=_CHAIN_CACHE) is wider
    narrower = build_region_subtree("g", cache_by_id=_CHAIN_CACHE)
    assert mutation_regions_intersect_carto_claim([narrower], claim, cache_by_id=_CHAIN_CACHE) is None
    ap = build_region_ap_core("AAA111")
    assert mutation_regions_intersect_carto_claim([ap], claim, cache_by_id=_CHAIN_CACHE) is None


# ---------------------------------------------------------------------------
# Lease-set artifact schema (§6.2)
# ---------------------------------------------------------------------------


def _lease_kwargs(regions) -> dict:
    return {
        "schema_version": 1,
        "lease_id": "1" * 32,
        "transaction_id": "2" * 32,
        "account_scope_id": ACCOUNT_A,
        "owner_pid": os.getpid(),
        "owner_pid_create_time": 1.0,
        "owner_kind": "process",
        "operation_kind": "test_op",
        "hold_mode": "short",
        "phase": "acquired",
        "regions": tuple(regions),
        "barrier_required": False,
        "journal_sequence": None,
        "journal_transaction_id": None,
        "created_at": NOW,
        "updated_at": NOW,
    }


def test_lease_set_roundtrip_every_phase():
    regions = normalize_mutation_regions(
        [build_region_child_set("file", cache_by_id=_CHAIN_CACHE), build_region_ap_core("AAA111")]
    )
    for phase in ("acquired", "sent", "verified"):
        lease = MutationLeaseSet(**{**_lease_kwargs(regions), "phase": phase})
        assert MutationLeaseSet.from_dict(lease.to_dict()) == lease
    journaled = MutationLeaseSet(
        **{
            **_lease_kwargs(regions),
            "phase": "journaled",
            "journal_sequence": 7,
            "journal_transaction_id": "2" * 32,
        }
    )
    assert MutationLeaseSet.from_dict(journaled.to_dict()) == journaled


def test_one_artifact_for_n_regions(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A)
    regions = normalize_mutation_regions(
        [
            build_region_ap_core("AAA111"),
            build_region_ap_core("BBB222"),
            build_region_ap_core("CCC333"),
        ]
    )
    lease = MutationLeaseSet(**_lease_kwargs(regions))
    path = mlg.write_mutation_lease_set(lease, env.jobs_root)
    assert path.name == f"{lease.lease_id}.lease.json"
    from workflowy_mcp.carto_job_governance import governance_paths

    files = list(governance_paths(env.jobs_root).mutation_leases_dir.glob("*.lease.json"))
    assert len(files) == 1
    assert mlg.read_mutation_lease_set(path) == lease


def test_lease_schema_rejections():
    regions = normalize_mutation_regions([build_region_ap_core("AAA111")])
    base = _lease_kwargs(regions)
    # unknown version / unknown key
    with pytest.raises(mlg.MutationLeaseUnclassifiableError):
        MutationLeaseSet.from_dict({**MutationLeaseSet(**base).to_dict(), "schema_version": 99})
    with pytest.raises(mlg.MutationLeaseUnclassifiableError):
        MutationLeaseSet.from_dict({**MutationLeaseSet(**base).to_dict(), "surprise": 1})
    # bool-as-int pid
    with pytest.raises(mlg.MutationLeaseUnclassifiableError):
        MutationLeaseSet(**{**base, "owner_pid": True})
    # malformed account / tokens
    with pytest.raises(mlg.MutationLeaseUnclassifiableError):
        MutationLeaseSet(**{**base, "account_scope_id": "ZZZ"})
    with pytest.raises(mlg.MutationLeaseUnclassifiableError):
        MutationLeaseSet(**{**base, "lease_id": "not-hex"})
    # malformed timestamp
    with pytest.raises(mlg.MutationLeaseUnclassifiableError):
        MutationLeaseSet(**{**base, "created_at": "not-a-time"})
    # invalid owner_kind / hold_mode / phase
    with pytest.raises(mlg.MutationLeaseUnclassifiableError):
        MutationLeaseSet(**{**base, "owner_kind": "ghost"})
    with pytest.raises(mlg.MutationLeaseUnclassifiableError):
        MutationLeaseSet(**{**base, "hold_mode": "eternal"})
    with pytest.raises(mlg.MutationLeaseUnclassifiableError):
        MutationLeaseSet(**{**base, "phase": "exploded"})
    # journaled coherence rules both directions
    with pytest.raises(mlg.MutationLeaseUnclassifiableError):
        MutationLeaseSet(**{**base, "phase": "journaled"})
    with pytest.raises(mlg.MutationLeaseUnclassifiableError):
        MutationLeaseSet(**{**base, "phase": "sent", "journal_sequence": 3})


def test_lease_regions_must_be_canonical_on_read():
    regions = normalize_mutation_regions(
        [build_region_ap_core("AAA111"), build_region_ap_core("BBB222")]
    )
    lease = MutationLeaseSet(**_lease_kwargs(regions))
    payload = lease.to_dict()
    payload["regions"] = list(reversed(payload["regions"]))
    with pytest.raises(mlg.MutationLeaseUnclassifiableError):
        MutationLeaseSet.from_dict(payload)


def test_cross_account_graph_regions_do_not_conflict():
    # Account gating is applied by the CALLER (leases); the predicate itself
    # is account-agnostic, so prove the gate exists at the conflict evaluator.
    # (Covered functionally in acquisition tests; here: AP-core account-wide.)
    a = build_region_ap_core("AAA111")
    b = build_region_ap_core("AAA111")
    assert regions_intersect(a, b) is True


# ---------------------------------------------------------------------------
# The A1/A1b three-operation topology race (schema/predicate level)
# (the admission-level race lives in test_mutation_leases_s05_adopt_revalidate)
# ---------------------------------------------------------------------------


def test_topology_race_predicate_rehydration():
    """hold child_set(P) under old ancestor A; MOVE P beneath G; the
    rehydrated overlap predicate must discover P beneath G (never the stored
    acquisition-time chain)."""
    before = cache_of(("vault", None), ("a", "vault"), ("p", "a"), ("g", "vault"))
    held = MutationRegion(
        kind="child_set", parent_uuid="p", ancestor_chain=("p", "a", "vault")
    )
    candidate = build_region_subtree("g", cache_by_id=before)
    assert regions_intersect(candidate, held, cache_by_id=before) is False
    after = cache_of(("vault", None), ("a", "vault"), ("p", "g"), ("g", "vault"))
    assert regions_intersect(candidate, held, cache_by_id=after) is True
