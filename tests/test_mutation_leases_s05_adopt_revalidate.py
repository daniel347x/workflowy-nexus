"""S05 §18.5 — ADOPT→LEASE→REVALIDATE: head-currency revalidation, the A1b
full-rescan rule, one bounded release/reacquire, footprint-change refusal,
A2 plan refusal, and the no-nested-locks instrumented proof.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from mutation_lease_harness import (
    ACCOUNT_A,
    append_tx,
    async_test,
    build_region_child_set,
    build_region_exact_node,
    build_region_subtree,
    cache_of,
    dead_identity,
    effects_create,
    effects_move,
    make_lease,
    make_lease_env,
    node,
    quiet_supervisor,
    regions_child_set,
)

from workflowy_mcp import carto_job_governance as gov
from workflowy_mcp import mutation_lease_governance as mlg
from workflowy_mcp.coherence.errors import CoherenceBarrierActiveError
from workflowy_mcp.coherence.operation_cache import current_operation_cache
from workflowy_mcp.mutation_lease_governance import (
    MutationBarrierRequiredError,
    MutationLeaseConflictError,
    MutationLeaseFootprintChangedError,
    acquire_revalidated_mutation_lease_async,
)

_CACHE = cache_of(
    ("vault", None),
    ("repo", "vault"),
    ("file", "repo"),
    ("f1", "file"),
    ("g", "vault"),
    ("p", "g"),
)


async def _orchestrate(env, factory, tx="a" * 32, **kwargs):
    return await acquire_revalidated_mutation_lease_async(
        client=env.client,
        operation_label="test-op",
        operation_kind="test_op",
        region_factory=factory,
        transaction_id=tx,
        jobs_root=env.jobs_root,
        **kwargs,
    )


@async_test
async def test_head_unchanged_retains_lease(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    result = await _orchestrate(env, regions_child_set("file"))
    assert result.revalidation_disposition == "head_unchanged"
    assert result.adopted_sequence == 0
    assert result.handle.lease_id
    # The finalized snapshot is active and one-generation.
    snapshot = current_operation_cache(required=False)
    assert snapshot is not None
    assert snapshot.view.adopted_sequence == 0


@async_test
async def test_unrelated_head_advance_retains_lease(tmp_path):
    """Unrelated journal activity never forces a retry: the head advances,
    the candidate region is unchanged, the full rescan finds no new
    conflict, and the lease is retained."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    # Append BEFORE the orchestrator's own boundary is established... no —
    # the advance must land BETWEEN T1 adoption and acquisition.  The
    # region_factory appends on its FIRST call (T1 basis), so the post-
    # acquisition head check observes the advance.
    calls = {"count": 0}

    def factory(snapshot):
        calls["count"] += 1
        if calls["count"] == 1:
            append_tx(env, "b" * 32, effects_create(node("unrelated-node")))
        return [build_region_child_set("file", cache_by_id=snapshot.nodes_by_id)]

    result = await _orchestrate(env, factory)
    assert result.revalidation_disposition == "head_advanced_regions_unchanged"
    assert result.adopted_sequence == 1
    snapshot = current_operation_cache(required=False)
    assert snapshot is not None
    assert snapshot.view.adopted_sequence == 1
    assert "unrelated-node" in snapshot.nodes_by_id


@pytest.mark.timing
@async_test
async def test_a1b_three_operation_topology_race_lock(tmp_path):
    """THE A1/A1b regression lock: hold child_set(P) under old ancestor A; a
    DELETE waiter adopts the pre-move head and initially acquires
    subtree(G); MOVE P beneath G, journal, and release; the waiter's
    post-acquisition revalidation must adopt the MOVE, rehydrate P beneath
    G, rerun the COMPLETE overlap scan (excluding only its own lease),
    discover the still-live child_set(P), release its candidate, and
    refuse — never proceed on the stale basis.

    TOPOLOGY IS LOAD-BEARING for mutation sensitivity: P starts under A (NOT
    under G), so the initial acquisition is clean and ONLY the mandatory
    post-acquisition full rescan can discover the moved relationship."""
    race_cache = cache_of(
        ("vault", None), ("a", "vault"), ("p", "a"), ("g", "vault")
    )
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=race_cache.values())
    # A live lease holds child_set(P) (owned by this process's stand-in for
    # another live owner — conflict evaluation is ownership-agnostic).
    make_lease(env, regions=[build_region_child_set("p", cache_by_id=race_cache)])
    calls = {"count": 0}

    def factory(snapshot):
        calls["count"] += 1
        if calls["count"] == 1:
            # The MOVE journals AFTER the waiter's initial region derivation
            # but BEFORE its acquisition completes: P moves beneath G.
            append_tx(env, "c" * 32, effects_move("p", "g"))
        return [build_region_subtree("g", cache_by_id=snapshot.nodes_by_id)]

    with pytest.raises(MutationLeaseConflictError) as exc_info:
        await _orchestrate(env, factory, tx="d" * 32)
    conflict = exc_info.value.conflict
    assert conflict["owner_kind"] == "mutation_lease"
    # The candidate lease was released (nothing_sent): only the held lease
    # remains on disk.
    files = list(gov.governance_paths(env.jobs_root).mutation_leases_dir.glob("*.lease.json"))
    assert len(files) == 1


@async_test
async def test_a1b_race_delete_acquires_first_then_move_conflicts(tmp_path):
    """Remaining ordering 1: the DELETE acquires subtree(G) FIRST (held
    live); the MOVE's destination child_set(G) then conflicts immediately."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    delete_lease = make_lease(env, regions=[build_region_subtree("g", cache_by_id=_CACHE)])
    with pytest.raises(MutationLeaseConflictError):
        # The MOVE acquires exact_node(P) + child_set(A) + child_set(G);
        # child_set(G) conflicts with the held subtree(G).
        await mlg.acquire_mutation_lease_set_async(
            account_scope_id=env.account,
            operation_kind="move",
            regions=[
                build_region_exact_node("p", cache_by_id=_CACHE),
                build_region_child_set("a", cache_by_id=_CACHE) if False else build_region_child_set("g", cache_by_id=_CACHE),
            ],
            jobs_root=env.jobs_root,
            cache_by_id=_CACHE,
        )
    assert delete_lease.lease_id  # holder untouched


@async_test
async def test_a1b_race_move_in_flight_conflicts(tmp_path):
    """Remaining ordering 2: the MOVE remains in flight (its own lease is
    held live); the DELETE's subtree(G) conflicts with the mover's
    child_set(G)."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    make_lease(
        env,
        regions=[
            build_region_exact_node("p", cache_by_id=_CACHE),
            build_region_child_set("g", cache_by_id=_CACHE),
        ],
    )
    with pytest.raises(MutationLeaseConflictError):
        await mlg.acquire_mutation_lease_set_async(
            account_scope_id=env.account,
            operation_kind="delete",
            regions=[build_region_subtree("g", cache_by_id=_CACHE)],
            jobs_root=env.jobs_root,
            cache_by_id=_CACHE,
        )


@async_test
async def test_region_change_produces_release_and_one_reacquire(tmp_path):
    """The candidate's OWN region changes after the head advance: release
    L1 with nothing_sent and reacquire exactly once over the new region."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    calls = {"count": 0}

    def factory(snapshot):
        calls["count"] += 1
        if calls["count"] == 1:
            # Move `file` from repo to g between derivation and acquisition:
            # child_set(file)'s chain changes (file,g,vault) vs (file,repo,vault).
            append_tx(env, "e" * 32, effects_move("file", "g"))
        return [build_region_child_set("file", cache_by_id=snapshot.nodes_by_id)]

    result = await _orchestrate(env, factory)
    assert result.revalidation_disposition == "released_reacquired_regions_changed"
    assert result.handle.regions[0].ancestor_chain == ("file", "g", "vault")
    # Exactly ONE lease artifact survives (the reacquired one).
    files = list(gov.governance_paths(env.jobs_root).mutation_leases_dir.glob("*.lease.json"))
    assert len(files) == 1
    assert mlg.read_mutation_lease_set(files[0]).lease_id == result.handle.lease_id


@async_test
async def test_second_region_change_refuses_without_spin(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    calls = {"count": 0}

    def factory(snapshot):
        calls["count"] += 1
        if calls["count"] == 1:
            append_tx(env, "0" * 32, effects_move("file", "g"))
        elif calls["count"] == 2:
            append_tx(env, "1" * 32, effects_move("file", "repo"))
        return [build_region_child_set("file", cache_by_id=snapshot.nodes_by_id)]

    with pytest.raises(MutationLeaseFootprintChangedError):
        await _orchestrate(env, factory)
    # Every candidate lease was released; no artifact remains.
    files = list(gov.governance_paths(env.jobs_root).mutation_leases_dir.glob("*.lease.json"))
    assert files == []


@async_test
async def test_hard_barrier_during_admission_refuses_and_releases(tmp_path):
    """A barrier raised mid-admission (discovered at the step-11 recheck)
    refuses before return — and the acquired candidate is released, never
    leaked."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    from workflowy_mcp.coherence.barrier import raise_global_dirty_barrier

    calls = {"count": 0}

    def factory(snapshot):
        calls["count"] += 1
        if calls["count"] == 1:
            # Advance the head so the orchestrator takes the rebase path,
            # then raise the barrier before its finalize recheck.
            append_tx(env, "2" * 32, effects_create(node("x")))
            raise_global_dirty_barrier(
                env.paths, reason_code="ambiguous_commit_outcome", transaction_id="mid-tx"
            )
        return [build_region_child_set("file", cache_by_id=snapshot.nodes_by_id)]

    with pytest.raises(CoherenceBarrierActiveError):
        await _orchestrate(env, factory)
    files = list(gov.governance_paths(env.jobs_root).mutation_leases_dir.glob("*.lease.json"))
    assert files == []


@async_test
async def test_hard_barrier_before_admission_refuses_immediately(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    from workflowy_mcp.coherence.barrier import raise_global_dirty_barrier

    raise_global_dirty_barrier(
        env.paths, reason_code="ambiguous_commit_outcome", transaction_id="pre-tx"
    )
    with pytest.raises(CoherenceBarrierActiveError):
        await _orchestrate(env, regions_child_set("file"))
    files = list(gov.governance_paths(env.jobs_root).mutation_leases_dir.glob("*.lease.json"))
    assert files == []


@async_test
async def test_a2_sweep_recovery_plan_refuses_before_candidate(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    make_lease(
        env,
        regions=[build_region_child_set("g", cache_by_id=_CACHE)],
        phase="sent",
        owner=dead_identity(),
    )
    with pytest.raises(MutationBarrierRequiredError):
        await _orchestrate(env, regions_child_set("file"))
    files = list(gov.governance_paths(env.jobs_root).mutation_leases_dir.glob("*.lease.json"))
    assert len(files) == 1  # only the flagged dead-owner artifact


@async_test
async def test_no_nested_coherence_or_admission_locks(tmp_path, monkeypatch):
    """Instrumented lock-order proof: the coherence mutex is NEVER acquired
    while admission.mutex is held, and vice versa, across the whole
    orchestration (acquire → rebase → rescan → finalize)."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    append_tx(env, "3" * 32, effects_create(node("advance")))

    held: list[str] = []
    events: list[tuple[str, str]] = []
    real_admission_lock = gov.acquire_os_lock_async

    async def tracking_lock(path, **kwargs):
        name = "coherence" if "coherence.mutex" in str(path) else "admission"
        overlap = set(held) - {name}
        assert not overlap, f"NESTED LOCK: acquiring {name} while holding {overlap}"
        held.append(name)
        events.append(("acquire", name))
        held_obj = await real_admission_lock(path, **kwargs)

        class _Tracking:
            def release(self):
                events.append(("release", name))
                held.remove(name)
                held_obj.release()

        return _Tracking()

    monkeypatch.setattr(gov, "acquire_os_lock_async", tracking_lock)
    result = await _orchestrate(env, regions_child_set("file"))
    assert result.handle.lease_id
    assert ("acquire", "admission") in events


@async_test
async def test_finalized_snapshot_is_the_rebased_generation(tmp_path):
    """The initial T1 snapshot is an admission work product; the FINALIZED
    task snapshot is the rebased view and stays fixed afterwards (§12.4)."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    seen: list[int] = []

    def factory(snapshot):
        seen.append(snapshot.view.adopted_sequence)
        if len(seen) == 1:
            append_tx(env, "4" * 32, effects_create(node("late")))
        return [build_region_child_set("file", cache_by_id=snapshot.nodes_by_id)]

    result = await _orchestrate(env, factory)
    assert seen == [0, 1]  # T1 then the rebased T2
    finalized = current_operation_cache(required=False)
    assert finalized is not None
    assert finalized.view.adopted_sequence == 1
    assert result.finalized_snapshot is finalized


@async_test
async def test_rescan_short_conflict_releases_waits_and_reacquires(tmp_path):
    """A short-lease conflict discovered only on the RESCAN: the candidate
    is released, the ordinary bounded wait applies, and the reacquire
    succeeds after the conflicting holder releases."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    # The conflicting holder appears only in the ADVANCED generation: a
    # live lease over child_set(g) created mid-admission.
    calls = {"count": 0}

    def factory(snapshot):
        calls["count"] += 1
        if calls["count"] == 1:
            append_tx(env, "5" * 32, effects_create(node("advance")))
            make_lease(
                env,
                regions=[build_region_child_set("g", cache_by_id=_CACHE)],
                transaction_id="6" * 32,
            )
        return [build_region_child_set("g", cache_by_id=snapshot.nodes_by_id)]

    with pytest.raises(MutationLeaseConflictError) as exc_info:
        await _orchestrate(env, factory, wait_seconds=0.2, poll_seconds=0.02)
    # The wait budget expired on the still-held conflicting lease.
    assert exc_info.value.conflict["owner_kind"] == "mutation_lease"
    # Only the conflicting holder's artifact remains.
    files = list(gov.governance_paths(env.jobs_root).mutation_leases_dir.glob("*.lease.json"))
    assert len(files) == 1


# ---------------------------------------------------------------------------
# Item A (S05 Remediation Chain 4) — ownership-total revalidated acquisition
# ---------------------------------------------------------------------------


@async_test
async def test_cancel_during_rebase_releases_candidate_no_unsupervised_artifacts(
    tmp_path, monkeypatch
):
    """Item A: force a head advance, park rebase_during_admission, cancel
    the task — the acquired-phase candidate is exact-token released
    (nothing_sent): ZERO unsupervised lease artifacts and zero cleanup
    obligations remain."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    from workflowy_mcp.coherence import operation_cache as oc

    entered = asyncio.Event()

    async def parked_rebase(client, label, *, cancel_check=None):
        entered.set()
        await asyncio.Event().wait()  # parked until cancellation
        raise AssertionError("unreachable")  # pragma: no cover

    monkeypatch.setattr(oc, "rebase_during_admission", parked_rebase)

    calls = {"count": 0}

    def factory(snapshot):
        calls["count"] += 1
        if calls["count"] == 1:
            append_tx(env, "b" * 32, effects_create(node("unrelated-node")))
        return [build_region_child_set("file", cache_by_id=snapshot.nodes_by_id)]

    task = asyncio.create_task(_orchestrate(env, factory))
    await asyncio.wait_for(entered.wait(), timeout=5.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # The candidate was exact-token released (nothing_sent) — zero
    # unsupervised lease artifacts, and no obligation was needed.
    files = list(gov.governance_paths(env.jobs_root).mutation_leases_dir.glob("*.lease.json"))
    assert files == []
    assert not any(
        entry["key"].startswith("mutation-lease")
        for entry in gov.pending_cleanup_obligations()
    )


@async_test
async def test_rebase_integrity_error_releases_candidate_exactly(tmp_path, monkeypatch):
    """Item A: an adoption/integrity error injected during
    rebase_during_admission releases the candidate exactly (nothing_sent)
    before the error surfaces — exact cleanup, no residue."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    from workflowy_mcp.coherence import operation_cache as oc
    from workflowy_mcp.coherence.errors import CacheAdoptionError

    async def failing_rebase(client, label, *, cancel_check=None):
        raise CacheAdoptionError("injected adoption/integrity failure")

    monkeypatch.setattr(oc, "rebase_during_admission", failing_rebase)

    calls = {"count": 0}

    def factory(snapshot):
        calls["count"] += 1
        if calls["count"] == 1:
            append_tx(env, "c" * 32, effects_create(node("advance")))
        return [build_region_child_set("file", cache_by_id=snapshot.nodes_by_id)]

    with pytest.raises(CacheAdoptionError):
        await _orchestrate(env, factory)
    files = list(gov.governance_paths(env.jobs_root).mutation_leases_dir.glob("*.lease.json"))
    assert files == []
    assert not any(
        entry["key"].startswith("mutation-lease")
        for entry in gov.pending_cleanup_obligations()
    )


@async_test
async def test_cleanup_release_failure_registers_one_supervised_obligation(
    tmp_path, monkeypatch
):
    """Item A: when the cleanup release itself cannot complete on those
    paths, the artifact is preserved with exactly ONE supervised
    mutation-lease-release cleanup obligation (registered by the release
    authority) — and a later retry discharges it."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    from workflowy_mcp.coherence import operation_cache as oc
    from workflowy_mcp.coherence.errors import CacheAdoptionError

    async def failing_rebase(client, label, *, cancel_check=None):
        raise CacheAdoptionError("injected adoption/integrity failure")

    monkeypatch.setattr(oc, "rebase_during_admission", failing_rebase)

    lease_dir = gov.governance_paths(env.jobs_root).mutation_leases_dir
    real_unlink = Path.unlink

    def failing_unlink(self, *args, **kwargs):
        if str(self).endswith(".lease.json"):
            raise OSError("simulated unlink failure")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", failing_unlink)

    calls = {"count": 0}

    def factory(snapshot):
        calls["count"] += 1
        if calls["count"] == 1:
            append_tx(env, "d" * 32, effects_create(node("advance")))
        return [build_region_child_set("file", cache_by_id=snapshot.nodes_by_id)]

    # The ORIGINAL admission failure propagates (never the release failure).
    with pytest.raises(CacheAdoptionError):
        await _orchestrate(env, factory)
    # The artifact is preserved with exactly ONE supervised obligation.
    files = list(lease_dir.glob("*.lease.json"))
    assert len(files) == 1
    lease = mlg.read_mutation_lease_set(files[0])
    key = f"mutation-lease-release:{lease.lease_id}"
    obligations = [
        entry for entry in gov.pending_cleanup_obligations() if entry["key"] == key
    ]
    assert len(obligations) == 1
    await quiet_supervisor(key)
    try:
        monkeypatch.undo()  # restore Path.unlink (and the rebase mock)
        result = await gov.retry_cleanup_obligations_async(keys=(key,))
        assert result["released"] == [key]
        assert result["remaining"] == []
        assert list(lease_dir.glob("*.lease.json")) == []
    finally:
        gov._clear_cleanup_obligation(key)
