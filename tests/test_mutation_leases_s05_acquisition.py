"""S05 §18.2 — all-or-none lease acquisition: no freshness/cooldown/dedupe,
rollback, malformed-state fail-closed, conflict classes, and the A2
recovery-plan refusal — against REAL filesystem governance artifacts.
"""

from __future__ import annotations

import pytest
from mutation_lease_harness import (
    ACCOUNT_A,
    ACCOUNT_B,
    append_tx,
    async_test,
    build_region_ap_core,
    build_region_child_set,
    cache_of,
    dead_identity,
    effects_create,
    live_identity,
    make_lease,
    make_lease_env,
    node,
)

from workflowy_mcp import carto_job_governance as gov
from workflowy_mcp import mutation_lease_governance as mlg
from workflowy_mcp.coherence.errors import CoherenceBarrierActiveError
from workflowy_mcp.mutation_lease_governance import (
    MutationBarrierRequiredError,
    MutationLeaseAcquisitionError,
    MutationLeaseConflictError,
    MutationLeaseUnclassifiableError,
    acquire_mutation_lease_set_async,
)

_CACHE = cache_of(
    ("vault", None),
    ("repo", "vault"),
    ("file", "repo"),
    ("f1", "file"),
    ("g", "vault"),
    ("p", "g"),
)


def _regions(*keys: str):
    return [build_region_child_set(key, cache_by_id=_CACHE) for key in keys]


async def _acquire(env, regions, **kwargs):
    return await acquire_mutation_lease_set_async(
        account_scope_id=env.account,
        operation_kind="test_op",
        regions=regions,
        jobs_root=env.jobs_root,
        cache_by_id=_CACHE,
        **kwargs,
    )


@async_test
async def test_acquire_basic_one_artifact(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    handle = await _acquire(env, _regions("file"))
    assert handle.lease_id and handle.transaction_id
    assert handle.regions[0].parent_uuid == "file"
    files = list(gov.governance_paths(env.jobs_root).mutation_leases_dir.glob("*.lease.json"))
    assert len(files) == 1
    lease = mlg.read_mutation_lease_set(files[0])
    assert lease.phase == "acquired"
    assert lease.hold_mode == "short"
    assert lease.barrier_required is False


@async_test
async def test_no_freshness_read_bootstrap_manifest(tmp_path):
    """Acquisition performs NO freshness read: a bootstrap manifest with no
    base snapshot at all still admits (there is nothing to refresh from)."""
    jobs_root = tmp_path / "cartographer_jobs"
    jobs_root.mkdir(parents=True, exist_ok=True)
    from mutation_lease_harness import NOW

    from workflowy_mcp.coherence.paths import coherence_paths
    from workflowy_mcp.coherence.schema import (
        initialize_manifest_if_absent,
        new_bootstrap_manifest,
    )

    paths = coherence_paths(ACCOUNT_A, jobs_root=jobs_root)
    initialize_manifest_if_absent(paths, new_bootstrap_manifest(ACCOUNT_A, now=NOW))
    handle = await acquire_mutation_lease_set_async(
        account_scope_id=ACCOUNT_A,
        operation_kind="test_op",
        regions=_regions("file"),
        jobs_root=jobs_root,
        cache_by_id=_CACHE,
    )
    assert handle.lease_id


@async_test
async def test_no_cooldown_immediate_reacquire(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    first = await _acquire(env, _regions("file"))
    await mlg.release_mutation_lease_set_async(
        first, disposition="nothing_sent", jobs_root=env.jobs_root
    )
    second = await _acquire(env, _regions("file"))
    assert second.lease_id != first.lease_id


@async_test
async def test_no_dedupe_identical_requests_are_two_transactions(tmp_path):
    """Two identical captures are two intentional mutations: they serialize,
    never merge (invariant 2)."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    first = await _acquire(env, _regions("file"))
    # The second identical request conflicts (short lease) — waitable, never
    # deduplicated onto the first.
    with pytest.raises(MutationLeaseConflictError) as exc_info:
        await _acquire(env, _regions("file"))
    assert exc_info.value.waitable is True
    await mlg.release_mutation_lease_set_async(
        first, disposition="nothing_sent", jobs_root=env.jobs_root
    )
    second = await _acquire(env, _regions("file"))
    assert second.lease_id != first.lease_id
    assert second.transaction_id != first.transaction_id


@async_test
async def test_all_or_none_rollback_on_writer_failure(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    from workflowy_mcp.carto_job_governance import atomic_write_json

    def replacing_then_raising_writer(path, payload):
        atomic_write_json(path, payload)
        raise RuntimeError("simulated post-replace writer failure")

    with pytest.raises(MutationLeaseAcquisitionError) as exc_info:
        await acquire_mutation_lease_set_async(
            account_scope_id=env.account,
            operation_kind="test_op",
            regions=_regions("file"),
            jobs_root=env.jobs_root,
            cache_by_id=_CACHE,
            atomic_writer=replacing_then_raising_writer,
        )
    assert exc_info.value.residual_paths == ()
    # Exact rollback removed the just-written artifact.
    files = list(gov.governance_paths(env.jobs_root).mutation_leases_dir.glob("*.lease.json"))
    assert files == []


@async_test
async def test_malformed_artifact_blocks_fail_closed(tmp_path):
    """§9.4 clause 3: a malformed lease artifact (whose phase/flag state
    cannot be safely established) is hard-stop-EQUIVALENT — the §7.1 step-2
    hard-stop consultation refuses before the sweep even runs."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    leases_dir = gov.governance_paths(env.jobs_root).mutation_leases_dir
    leases_dir.mkdir(parents=True, exist_ok=True)
    broken = leases_dir / "broken.lease.json"
    broken.write_text("{not json", encoding="utf-8")
    from workflowy_mcp.coherence.errors import CoherenceBarrierActiveError

    with pytest.raises(CoherenceBarrierActiveError):
        await _acquire(env, _regions("file"))
    # The inspector names the blocking artifact exactly.
    tokens = mlg.mutation_barrier_required_tokens(env.jobs_root, account_scope_id=env.account)
    assert tokens.tokens == ()
    assert tokens.blocking_artifacts == (str(broken),)


@async_test
async def test_malformed_claim_blocks_via_sweep_fail_closed(tmp_path):
    """A malformed non-lease artifact (a CARTO claim) refuses through the
    sweep's shared unclassifiable path (the lease inspector is unaffected)."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    claims_dir = gov.governance_paths(env.jobs_root).claims_dir
    claims_dir.mkdir(parents=True, exist_ok=True)
    (claims_dir / "broken.lock.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(MutationLeaseUnclassifiableError):
        await _acquire(env, _regions("file"))


@async_test
async def test_long_lived_conflict_refuses_immediately(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    make_lease(env, regions=_regions("file"), hold_mode="long_lived")
    with pytest.raises(MutationLeaseConflictError) as exc_info:
        await _acquire(env, _regions("file"))
    assert exc_info.value.waitable is False
    assert exc_info.value.retry_after is not None
    assert exc_info.value.conflict["hold_mode"] == "long_lived"


@async_test
async def test_independent_regions_acquire_concurrently(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    first = await _acquire(env, _regions("file"))
    second = await _acquire(env, _regions("g"))
    assert first.lease_id != second.lease_id


@async_test
async def test_q3_lease_is_no_cross_class_conflict(tmp_path):
    """§7.2: an existing Q3 disk lease does NOT block a mutation lease (Q3 is
    disk-only under its existing semantics)."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    footprint = gov.compute_footprint(None, "file", _CACHE, kind="file")
    identity = gov.current_process_identity()
    gov.write_q3_lease(
        gov.build_q3_lease(
            lease_id="3" * 32,
            account_scope_id=env.account,
            footprint=footprint,
            pid=identity.pid,
            pid_create_time=identity.create_time,
            pid_start_ticks=identity.start_ticks,
            pid_boot_id=identity.boot_id,
        ),
        env.jobs_root,
    )
    handle = await _acquire(env, _regions("file"))
    assert handle.lease_id


@async_test
async def test_claimless_legacy_job_globally_blocks(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    (env.jobs_root / "claimless.json").write_text(
        '{"id": "legacy-1", "type": "CARTO_REFRESH", "status": "running", "pid": '
        + str(gov.current_process_identity().pid)
        + "}",
        encoding="utf-8",
    )
    with pytest.raises(MutationLeaseConflictError) as exc_info:
        await _acquire(env, _regions("file"))
    assert exc_info.value.waitable is False


@async_test
async def test_carto_claim_conflict_refuses_with_retry_after(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    footprint = gov.compute_footprint(None, "file", _CACHE, kind="file")
    identity = live_identity()
    gov.write_claim(
        gov.build_claim(
            job_id="job-1",
            job_type="CARTO_REFRESH",
            dedupe_key="d" * 64,
            account_scope_id=env.account,
            footprint=footprint,
            launcher="agent",
            parent_job_id=None,
            launcher_pid=identity.pid,
            pid=identity.pid,
            pid_create_time=identity.create_time,
            pid_start_ticks=identity.start_ticks,
            pid_boot_id=identity.boot_id,
            handoff_state="running",
            spawn_started_at=None,
            execution_owner="launcher",
        ),
        env.jobs_root,
    )
    with pytest.raises(MutationLeaseConflictError) as exc_info:
        await _acquire(env, _regions("file"))
    assert exc_info.value.waitable is False
    assert exc_info.value.retry_after is not None
    assert exc_info.value.conflict["owner_kind"] == "carto_claim"
    # An unrelated region proceeds.
    handle = await _acquire(env, _regions("g"))
    assert handle.lease_id


@async_test
async def test_ap_core_only_lease_ignores_carto_claim(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    footprint = gov.compute_footprint(None, "file", _CACHE, kind="file")
    identity = live_identity()
    gov.write_claim(
        gov.build_claim(
            job_id="job-2",
            job_type="CARTO_REFRESH",
            dedupe_key="e" * 64,
            account_scope_id=env.account,
            footprint=footprint,
            launcher="agent",
            parent_job_id=None,
            launcher_pid=identity.pid,
            pid=identity.pid,
            pid_create_time=identity.create_time,
            pid_start_ticks=identity.start_ticks,
            pid_boot_id=identity.boot_id,
            handoff_state="running",
            spawn_started_at=None,
            execution_owner="launcher",
        ),
        env.jobs_root,
    )
    handle = await _acquire(env, [build_region_ap_core("AAA111")])
    assert handle.lease_id


@async_test
async def test_cross_account_lease_does_not_conflict(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    make_lease(env, regions=_regions("file"), account=ACCOUNT_B)
    handle = await _acquire(env, _regions("file"))
    assert handle.lease_id


@async_test
async def test_hard_barrier_refuses_acquisition(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    from workflowy_mcp.coherence.barrier import raise_global_dirty_barrier

    raise_global_dirty_barrier(
        env.paths, reason_code="ambiguous_commit_outcome", transaction_id="tx-1"
    )
    with pytest.raises(CoherenceBarrierActiveError):
        await _acquire(env, _regions("file"))


@async_test
async def test_a2_recovery_plan_refuses_before_candidate_publication(tmp_path):
    """A dead uncertain lease in the sweep must refuse the acquisition BEFORE
    any candidate artifact is written (A2)."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    make_lease(env, regions=_regions("g"), phase="sent", owner=dead_identity())
    with pytest.raises(MutationBarrierRequiredError) as exc_info:
        await _acquire(env, _regions("file"))
    assert exc_info.value.recovery_plans
    # The refused acquisition wrote NO candidate artifact for itself; the
    # uncertain artifact is retained, flagged barrier_required.
    files = list(gov.governance_paths(env.jobs_root).mutation_leases_dir.glob("*.lease.json"))
    assert len(files) == 1
    flagged = mlg.read_mutation_lease_set(files[0])
    assert flagged.barrier_required is True


@async_test
async def test_multi_region_all_or_none_single_artifact(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    regions = [
        build_region_child_set("file", cache_by_id=_CACHE),
        build_region_ap_core("ZZZ999"),
    ]
    await _acquire(env, regions)
    files = list(gov.governance_paths(env.jobs_root).mutation_leases_dir.glob("*.lease.json"))
    assert len(files) == 1
    lease = mlg.read_mutation_lease_set(files[0])
    assert [region.kind for region in lease.regions] == ["ap_core", "child_set"]


@async_test
async def test_unresolvable_live_claim_key_fails_closed(tmp_path):
    """A1: a live CARTO claim whose root is unresolvable in the current view
    fails closed rather than allowing on the stored chain."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    footprint = gov.compute_footprint(None, "file", _CACHE, kind="file")
    identity = live_identity()
    claim = gov.build_claim(
        job_id="job-ghost",
        job_type="CARTO_REFRESH",
        dedupe_key="f" * 64,
        account_scope_id=env.account,
        footprint=footprint,
        launcher="agent",
        parent_job_id=None,
        launcher_pid=identity.pid,
        pid=identity.pid,
        pid_create_time=identity.create_time,
        pid_start_ticks=identity.start_ticks,
        pid_boot_id=identity.boot_id,
        handoff_state="running",
        spawn_started_at=None,
        execution_owner="launcher",
    )
    # Rewrite the claim with a root that never existed in the view.
    claim["root_uuid"] = "ghost"
    claim["ancestor_chain"] = ["ghost"]
    gov.write_claim(claim, env.jobs_root)
    with pytest.raises(mlg.MutationRegionError):
        await _acquire(env, _regions("file"))


@async_test
async def test_journaled_topology_revalidation_input_ignored_when_head_stable(tmp_path):
    """Unrelated journal activity never forces a retry (§12.3 step 5/8): an
    appended record unrelated to the candidate region still admits on the
    raw path (the orchestrator owns revalidation; this proves the substrate
    itself never consults the journal)."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    append_tx(env, "0" * 32, effects_create(node("unrelated")))
    handle = await _acquire(env, _regions("file"))
    assert handle.lease_id
