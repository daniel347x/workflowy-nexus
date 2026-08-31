"""S05 §18.6 — phase-aware dead-owner recovery: clean reaps, journal-proof
reaps, barrier_required flag + plan, double-fault retention, unknown-PID
liveness doctrine, and malformed-artifact preservation.
"""

from __future__ import annotations

import asyncio

import pytest
from coherence_harness import fault_ops
from mutation_lease_harness import (
    ACCOUNT_A,
    admission_lock_holder,
    append_tx,
    async_test,
    build_region_child_set,
    cache_of,
    dead_identity,
    effects_create,
    finish_lock_holder,
    live_identity,
    make_lease,
    make_lease_env,
    node,
)

from workflowy_mcp import carto_job_governance as gov
from workflowy_mcp import mutation_lease_governance as mlg
from workflowy_mcp.coherence.schema import read_manifest


def _leases_dir(env):
    return gov.governance_paths(env.jobs_root).mutation_leases_dir


def _files(env):
    directory = _leases_dir(env)
    return list(directory.glob("*.lease.json")) if directory.exists() else []


def _regions(key="file"):
    cache = cache_of(("vault", None), ("repo", "vault"), ("file", "repo"))
    return [build_region_child_set(key, cache_by_id=cache)]


@async_test
async def test_dead_acquired_reaps_clean(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A)
    lease = make_lease(env, regions=_regions(), phase="acquired", owner=dead_identity())
    sweep = gov.sweep_region_governance(env.jobs_root)
    assert lease.lease_id in sweep.reaped_mutation_lease_ids
    assert sweep.mutation_recovery_plans == []
    assert sweep.mutation_barrier_required == []
    assert _files(env) == []
    # No barrier was raised.
    assert read_manifest(env.paths).dirty_status.active is False


@async_test
async def test_dead_sent_without_journal_flags_and_plans(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A)
    lease = make_lease(env, regions=_regions(), phase="sent", owner=dead_identity())
    sweep = gov.sweep_region_governance(env.jobs_root)
    assert sweep.reaped_mutation_lease_ids == []
    assert [entry["lease_id"] for entry in sweep.mutation_barrier_required] == [lease.lease_id]
    assert [plan["lease_id"] for plan in sweep.mutation_recovery_plans] == [lease.lease_id]
    # The artifact is retained with the durable flag.
    flagged = mlg.read_mutation_lease_set(_files(env)[0])
    assert flagged.barrier_required is True
    # The post-lock advance publishes the hard barrier and cleans exactly.
    summary = await mlg.advance_mutation_recovery_plans_async(
        env.jobs_root, sweep.mutation_recovery_plans
    )
    assert summary["plans"][0]["outcome"] == "cleaned"
    manifest = read_manifest(env.paths)
    assert manifest.dirty_status.active is True
    assert manifest.dirty_status.reason_code == "lease_owner_died_after_send"
    assert manifest.dirty_status.transaction_id == lease.transaction_id
    assert _files(env) == []
    # A second sweep+advance is a clean no-op (idempotent, no duplicated
    # ownership deletion and no extra barrier generation).
    sweep2 = gov.sweep_region_governance(env.jobs_root)
    assert sweep2.mutation_recovery_plans == []
    assert read_manifest(env.paths).dirty_status.generation == 1


@async_test
async def test_dead_verified_with_committed_journal_reaps_clean(tmp_path):
    """A crash after journal publication but before the journaled phase
    update is recovered by exact transaction identity — never dirtied (§8.3)."""
    env = make_lease_env(tmp_path, ACCOUNT_A)
    lease = make_lease(env, regions=_regions(), phase="verified", owner=dead_identity())
    append_tx(env, lease.transaction_id, effects_create(node("committed")))
    sweep = gov.sweep_region_governance(env.jobs_root)
    assert lease.lease_id in sweep.reaped_mutation_lease_ids
    assert sweep.mutation_recovery_plans == []
    assert _files(env) == []
    assert read_manifest(env.paths).dirty_status.active is False


@async_test
async def test_dead_sent_with_committed_journal_reaps_clean(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A)
    lease = make_lease(env, regions=_regions(), phase="sent", owner=dead_identity())
    append_tx(env, lease.transaction_id, effects_create(node("committed")))
    sweep = gov.sweep_region_governance(env.jobs_root)
    assert lease.lease_id in sweep.reaped_mutation_lease_ids
    assert read_manifest(env.paths).dirty_status.active is False


@async_test
async def test_dead_journaled_with_valid_proof_reaps_clean(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A)
    record, _ = append_tx(env, "7" * 32, effects_create(node("committed")))
    lease = make_lease(
        env,
        regions=_regions(),
        phase="journaled",
        owner=dead_identity(),
        transaction_id=record.transaction_id,
        journal_sequence=record.sequence,
        journal_transaction_id=record.transaction_id,
    )
    sweep = gov.sweep_region_governance(env.jobs_root)
    assert lease.lease_id in sweep.reaped_mutation_lease_ids
    assert sweep.mutation_recovery_plans == []
    assert read_manifest(env.paths).dirty_status.active is False


@async_test
async def test_dead_journaled_with_missing_proof_dirties(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A)
    # Another transaction's record exists; this lease claims journaled at 9.
    append_tx(env, "6" * 32, effects_create(node("other")))
    lease = make_lease(
        env,
        regions=_regions(),
        phase="journaled",
        owner=dead_identity(),
        journal_sequence=9,
        journal_transaction_id="5" * 32,
    )
    sweep = gov.sweep_region_governance(env.jobs_root)
    assert [plan["lease_id"] for plan in sweep.mutation_recovery_plans] == [lease.lease_id]
    await mlg.advance_mutation_recovery_plans_async(
        env.jobs_root, sweep.mutation_recovery_plans
    )
    assert read_manifest(env.paths).dirty_status.active is True


@async_test
async def test_dead_sent_wrong_transaction_record_dirties(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A)
    append_tx(env, "4" * 32, effects_create(node("not-mine")))
    lease = make_lease(env, regions=_regions(), phase="sent", owner=dead_identity())
    sweep = gov.sweep_region_governance(env.jobs_root)
    assert [plan["lease_id"] for plan in sweep.mutation_recovery_plans] == [lease.lease_id]


@async_test
async def test_barrier_publication_failure_retains_and_recovers_later(tmp_path):
    """§9.5 double fault: the barrier write fails → the artifact is retained
    (globally hard-stopping through the flag) with ONE exact-token retry
    registered; the later retry publishes and cleans."""
    env = make_lease_env(tmp_path, ACCOUNT_A)
    lease = make_lease(env, regions=_regions(), phase="sent", owner=dead_identity())
    sweep = gov.sweep_region_governance(env.jobs_root)
    assert [plan["lease_id"] for plan in sweep.mutation_recovery_plans] == [lease.lease_id]
    failing = fault_ops("before_manifest_temp_write")
    summary = await mlg.advance_mutation_recovery_plans_async(
        env.jobs_root, sweep.mutation_recovery_plans, fs_ops=failing
    )
    assert summary["plans"][0]["outcome"] == "barrier_publication_failed"
    # Retained, flagged, globally hard-stopping; obligation registered once.
    assert _files(env) != []
    tokens = mlg.mutation_barrier_required_tokens(env.jobs_root, account_scope_id=env.account)
    assert tokens.tokens == (lease.lease_id,)
    obligations = gov.pending_cleanup_obligations()
    keys = [entry["key"] for entry in obligations]
    assert keys == [f"mutation-lease-recovery:{lease.lease_id}"]
    assert read_manifest(env.paths).dirty_status.active is False
    try:
        # The exact retry publishes the barrier and cleans the artifact.
        summary2 = await mlg.advance_mutation_recovery_plans_async(
            env.jobs_root, sweep.mutation_recovery_plans
        )
        assert summary2["plans"][0]["outcome"] == "cleaned"
        assert _files(env) == []
        manifest = read_manifest(env.paths)
        assert manifest.dirty_status.active is True
        assert manifest.dirty_status.reason_code == "lease_owner_died_after_send"
    finally:
        gov._clear_cleanup_obligation(f"mutation-lease-recovery:{lease.lease_id}")


@async_test
async def test_unknown_pid_state_remains_live_and_blocking(tmp_path):
    """Unknown/unclassifiable ownership is LIVE (invariant 18): an owner
    whose liveness cannot be classified is never reaped and still excludes."""
    env = make_lease_env(tmp_path, ACCOUNT_A)
    pid, created = live_identity()
    lease = make_lease(env, regions=_regions(), phase="sent", owner=(pid, created))

    def unknown_classifier(_pid, _created) -> str:
        return "unknown"

    sweep = gov.sweep_region_governance(
        env.jobs_root, liveness_classifier=unknown_classifier
    )
    assert sweep.reaped_mutation_lease_ids == []
    assert sweep.mutation_recovery_plans == []
    assert [entry["lease_id"] for entry in sweep.live_mutation_leases] == [lease.lease_id]
    # An unknown owner is LIVE: the lease conflicts normally.
    with pytest.raises(mlg.MutationLeaseConflictError):
        await mlg.acquire_mutation_lease_set_async(
            account_scope_id=env.account,
            operation_kind="test_op",
            regions=_regions(),
            jobs_root=env.jobs_root,
            cache_by_id=cache_of(("vault", None), ("repo", "vault"), ("file", "repo")),
        )


@async_test
async def test_malformed_artifact_preserved_unclassifiable(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A)
    _leases_dir(env).mkdir(parents=True, exist_ok=True)
    broken = _leases_dir(env) / "broken.lease.json"
    broken.write_text("{not json", encoding="utf-8")
    sweep = gov.sweep_region_governance(env.jobs_root)
    assert [str(broken)] == [path for path in sweep.unclassifiable_artifacts if "lease" in path]
    assert broken.exists()


@async_test
async def test_recover_dead_mutation_leases_async_sweep_and_advance(tmp_path):
    """The §4 stable recovery entry point: with no explicit plan set it
    discovers pending plans through the ONE shared sweep and advances them."""
    env = make_lease_env(tmp_path, ACCOUNT_A)
    lease = make_lease(env, regions=_regions(), phase="sent", owner=dead_identity())
    summary = await mlg.recover_dead_mutation_leases_async(env.jobs_root)
    assert summary["plans"][0]["outcome"] == "cleaned"
    assert read_manifest(env.paths).dirty_status.active is True
    assert read_manifest(env.paths).dirty_status.transaction_id == lease.transaction_id
    assert _files(env) == []


def test_recover_async_yields_while_admission_mutex_contended(tmp_path):
    """A1 (S05 Remediation Chain 1): another REAL process parks inside
    admission.mutex; the async recovery entry point must keep the event loop
    responsive while it waits (never the synchronous sweep wrapper), then
    complete the sweep-and-advance once the mutex is released."""
    env = make_lease_env(tmp_path, ACCOUNT_A)
    lease = make_lease(env, regions=_regions(), phase="sent", owner=dead_identity())
    paths = gov.governance_paths(env.jobs_root)
    process, _ready, release = admission_lock_holder(paths.admission_mutex, tmp_path)

    async def scenario() -> int:
        ticks = 0
        stop = asyncio.Event()

        async def ticker() -> None:
            nonlocal ticks
            while not stop.is_set():
                ticks += 1
                await asyncio.sleep(0.01)

        ticker_task = asyncio.create_task(ticker())
        recovery_task = asyncio.create_task(
            mlg.recover_dead_mutation_leases_async(env.jobs_root)
        )
        await asyncio.sleep(0.12)
        # The event loop stayed responsive while the sweep waited on the mutex.
        assert ticks >= 5
        release.write_text("release", encoding="utf-8")
        summary = await recovery_task
        assert summary["plans"][0]["outcome"] == "cleaned"
        stop.set()
        await ticker_task
        return ticks

    try:
        assert asyncio.run(scenario()) >= 5
        assert read_manifest(env.paths).dirty_status.active is True
        assert read_manifest(env.paths).dirty_status.transaction_id == lease.transaction_id
        assert _files(env) == []
    finally:
        if process.poll() is None:
            finish_lock_holder(process, release)
        else:
            out, err = process.communicate()
            assert process.returncode == 0, f"{out}\n{err}"
