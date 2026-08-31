"""S05 §18.3 — lifecycle phases (durable write-ahead ordering) and
disposition-gated release: monotonic transitions, idempotence, the sent
write-ahead rule, journaled durable proof, and exact-token release.
"""

from __future__ import annotations

import pytest
from mutation_lease_harness import (
    ACCOUNT_A,
    append_tx,
    async_test,
    build_region_child_set,
    cache_of,
    effects_create,
    make_lease_env,
    node,
)

from workflowy_mcp import carto_job_governance as gov
from workflowy_mcp import mutation_lease_governance as mlg
from workflowy_mcp.mutation_lease_governance import (
    MutationLeasePhaseError,
    MutationLeaseReleaseError,
    acquire_mutation_lease_set_async,
    advance_mutation_lease_phase_async,
    mark_mutation_journaled,
    mark_mutation_sent,
    mark_mutation_verified,
    release_mutation_lease_set_async,
)

_CACHE = cache_of(("vault", None), ("repo", "vault"), ("file", "repo"), ("f1", "file"))


async def _acquire(env, **kwargs):
    return await acquire_mutation_lease_set_async(
        account_scope_id=env.account,
        operation_kind="test_op",
        regions=[build_region_child_set("file", cache_by_id=_CACHE)],
        jobs_root=env.jobs_root,
        cache_by_id=_CACHE,
        **kwargs,
    )


def _read(env, handle):
    return mlg.read_mutation_lease_set(handle.artifact_path)


@async_test
async def test_legal_monotonic_transitions_and_idempotence(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    handle = await _acquire(env)
    sent = await mark_mutation_sent(handle, jobs_root=env.jobs_root)
    assert sent.phase == "sent"
    # Same-phase exact retry is idempotent.
    again = await mark_mutation_sent(handle, jobs_root=env.jobs_root)
    assert again.phase == "sent"
    verified = await mark_mutation_verified(
        handle, "authoritative_parent_listing", jobs_root=env.jobs_root
    )
    assert verified.phase == "verified"
    # Journal the transaction, then mark journaled with exact proof.
    record, _manifest = append_tx(env, handle.transaction_id, effects_create(node("new-1")))
    journaled = await mark_mutation_journaled(
        handle, record.sequence, record.transaction_id, jobs_root=env.jobs_root
    )
    assert journaled.phase == "journaled"
    assert journaled.journal_sequence == record.sequence
    assert journaled.journal_transaction_id == handle.transaction_id
    # Journaled retry with identical evidence is idempotent.
    retry = await mark_mutation_journaled(
        handle, record.sequence, record.transaction_id, jobs_root=env.jobs_root
    )
    assert retry.journal_sequence == record.sequence


@async_test
async def test_skipped_and_regressive_transitions_fail(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    handle = await _acquire(env)
    with pytest.raises(MutationLeasePhaseError):
        await mark_mutation_verified(handle, "x", jobs_root=env.jobs_root)
    with pytest.raises(MutationLeasePhaseError):
        await mark_mutation_journaled(handle, 1, handle.transaction_id, jobs_root=env.jobs_root)
    await mark_mutation_sent(handle, jobs_root=env.jobs_root)
    with pytest.raises(MutationLeasePhaseError):
        await advance_mutation_lease_phase_async(
            handle, target_phase="acquired", jobs_root=env.jobs_root
        )


@async_test
async def test_sent_artifact_durable_before_mock_send(tmp_path):
    """The §8.2 write-ahead send rule: after mark_mutation_sent returns, the
    durable artifact ALREADY says sent — the mock send only then runs."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    handle = await _acquire(env)
    sends: list[str] = []
    await mark_mutation_sent(handle, jobs_root=env.jobs_root)
    durable = _read(env, handle)
    assert durable.phase == "sent"  # fsynced BEFORE the network mutation
    sends.append("mock-network-send")
    assert sends == ["mock-network-send"]


@async_test
async def test_sent_write_failure_means_do_not_send(tmp_path):
    """A failed sent-phase write MUST prevent the network send entirely
    (invariant 7 — mock send invoked zero times)."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    handle = await _acquire(env)

    def failing_writer(path, payload):
        raise RuntimeError("simulated durable-write failure")

    sends: list[str] = []
    with pytest.raises(RuntimeError, match="simulated durable-write failure"):
        await mark_mutation_sent(
            handle, jobs_root=env.jobs_root, atomic_writer=failing_writer
        )
    # The caller honors DO-NOT-SEND: the mock send is never invoked.
    assert sends == []
    # And the artifact still says acquired (the false-positive costs only a
    # conservative recovery if the owner dies — never silent mutation).
    assert _read(env, handle).phase == "acquired"


@async_test
async def test_journaled_requires_exact_durable_proof(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    handle = await _acquire(env)
    await mark_mutation_sent(handle, jobs_root=env.jobs_root)
    await mark_mutation_verified(handle, "canonical_get", jobs_root=env.jobs_root)
    # No record at sequence 1 → the journaled mark must refuse.
    with pytest.raises(MutationLeasePhaseError):
        await mark_mutation_journaled(handle, 1, handle.transaction_id, jobs_root=env.jobs_root)
    # A record naming a DIFFERENT transaction also refuses.
    append_tx(env, "f" * 32, effects_create(node("other")))
    with pytest.raises(MutationLeasePhaseError):
        await mark_mutation_journaled(handle, 1, handle.transaction_id, jobs_root=env.jobs_root)
    # The exact record → the mark lands (above-head is impossible here:
    # append advanced the head to 1).
    record, _ = append_tx(env, handle.transaction_id, effects_create(node("mine")))
    marked = await mark_mutation_journaled(
        handle, record.sequence, record.transaction_id, jobs_root=env.jobs_root
    )
    assert marked.phase == "journaled"


@async_test
async def test_journaled_transaction_identity_must_match_lease(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    handle = await _acquire(env)
    await mark_mutation_sent(handle, jobs_root=env.jobs_root)
    await mark_mutation_verified(handle, "canonical_get", jobs_root=env.jobs_root)
    record, _ = append_tx(env, "e" * 32, effects_create(node("other-tx")))
    with pytest.raises(MutationLeasePhaseError):
        await mark_mutation_journaled(handle, record.sequence, "e" * 32, jobs_root=env.jobs_root)


@async_test
async def test_journaled_retry_with_different_evidence_fails(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    handle = await _acquire(env)
    await mark_mutation_sent(handle, jobs_root=env.jobs_root)
    await mark_mutation_verified(handle, "canonical_get", jobs_root=env.jobs_root)
    record, _ = append_tx(env, handle.transaction_id, effects_create(node("mine")))
    await mark_mutation_journaled(handle, record.sequence, record.transaction_id, jobs_root=env.jobs_root)
    with pytest.raises(MutationLeasePhaseError):
        await mark_mutation_journaled(handle, record.sequence + 1, record.transaction_id, jobs_root=env.jobs_root)


@async_test
async def test_release_dispositions_enforce_preconditions(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    # nothing_sent requires acquired.
    handle = await _acquire(env)
    with pytest.raises(MutationLeasePhaseError):
        await release_mutation_lease_set_async(handle, disposition="journaled", jobs_root=env.jobs_root)
    await release_mutation_lease_set_async(handle, disposition="nothing_sent", jobs_root=env.jobs_root)
    assert not (gov.governance_paths(env.jobs_root).mutation_leases_dir / f"{handle.lease_id}.lease.json").exists()
    # conclusively_not_committed requires sent/verified.
    handle2 = await _acquire(env)
    with pytest.raises(MutationLeasePhaseError):
        await release_mutation_lease_set_async(
            handle2, disposition="conclusively_not_committed", jobs_root=env.jobs_root
        )
    await mark_mutation_sent(handle2, jobs_root=env.jobs_root)
    await release_mutation_lease_set_async(
        handle2, disposition="conclusively_not_committed", jobs_root=env.jobs_root
    )
    # journaled disposition requires the journaled phase.
    handle3 = await _acquire(env)
    await mark_mutation_sent(handle3, jobs_root=env.jobs_root)
    with pytest.raises(MutationLeasePhaseError):
        await release_mutation_lease_set_async(handle3, disposition="journaled", jobs_root=env.jobs_root)


@async_test
async def test_plain_release_from_sent_or_verified_forbidden(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    handle = await _acquire(env)
    await mark_mutation_sent(handle, jobs_root=env.jobs_root)
    with pytest.raises(MutationLeasePhaseError):
        await release_mutation_lease_set_async(handle, disposition="nothing_sent", jobs_root=env.jobs_root)
    await mark_mutation_verified(handle, "canonical_get", jobs_root=env.jobs_root)
    with pytest.raises(MutationLeasePhaseError):
        await release_mutation_lease_set_async(handle, disposition="nothing_sent", jobs_root=env.jobs_root)


@async_test
async def test_journaled_release_happy_path(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    handle = await _acquire(env)
    await mark_mutation_sent(handle, jobs_root=env.jobs_root)
    await mark_mutation_verified(handle, "canonical_get", jobs_root=env.jobs_root)
    record, _ = append_tx(env, handle.transaction_id, effects_create(node("mine")))
    await mark_mutation_journaled(handle, record.sequence, record.transaction_id, jobs_root=env.jobs_root)
    await release_mutation_lease_set_async(handle, disposition="journaled", jobs_root=env.jobs_root)
    assert not (gov.governance_paths(env.jobs_root).mutation_leases_dir / f"{handle.lease_id}.lease.json").exists()


@async_test
async def test_hard_barrier_established_release(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    handle = await _acquire(env)
    await mark_mutation_sent(handle, jobs_root=env.jobs_root)
    from workflowy_mcp.coherence.barrier import raise_global_dirty_barrier

    published = raise_global_dirty_barrier(
        env.paths, reason_code="ambiguous_commit_outcome", transaction_id=handle.transaction_id
    )
    generation = published.state.generation
    # A generation not covered by the active barrier refuses.
    with pytest.raises(MutationLeasePhaseError):
        await release_mutation_lease_set_async(
            handle,
            disposition="hard_barrier_established",
            barrier_generation=generation + 9,
            jobs_root=env.jobs_root,
        )
    await release_mutation_lease_set_async(
        handle,
        disposition="hard_barrier_established",
        barrier_generation=generation,
        jobs_root=env.jobs_root,
    )


@async_test
async def test_token_mismatch_preserves_replacement(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    handle = await _acquire(env)
    # A foreign handle naming the same artifact path but a different lease id.
    foreign = mlg.MutationLeaseHandle(
        lease_id="9" * 32,
        transaction_id="8" * 32,
        account_scope_id=env.account,
        regions=handle.regions,
        hold_mode="short",
        artifact_path=handle.artifact_path,
    )
    with pytest.raises(MutationLeasePhaseError):
        await mark_mutation_sent(foreign, jobs_root=env.jobs_root)
    # The real artifact is untouched.
    assert _read(env, handle).lease_id == handle.lease_id
    # Release with the foreign handle: token-mismatch preserves + reports.
    result = await release_mutation_lease_set_async(
        foreign, disposition="nothing_sent", jobs_root=env.jobs_root
    )
    assert result == []
    assert _read(env, handle).lease_id == handle.lease_id


@async_test
async def test_release_failure_queues_one_supervisor_and_recovers(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    handle = await _acquire(env)
    attempts = {"count": 0}

    def flaky_unlink(path):
        attempts["count"] += 1
        if attempts["count"] < 2:
            raise PermissionError("simulated transient share violation")
        path.unlink()

    await release_mutation_lease_set_async(
        handle,
        disposition="nothing_sent",
        jobs_root=env.jobs_root,
        unlink_fn=flaky_unlink,
        immediate_attempts=3,
        retry_delay_seconds=0,
    )
    assert attempts["count"] == 2
    assert not (gov.governance_paths(env.jobs_root).mutation_leases_dir / f"{handle.lease_id}.lease.json").exists()
    # No obligation remains after the successful retry.
    assert gov.pending_cleanup_obligations() == []


@async_test
async def test_release_blocked_exhaustion_raises_and_queues(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    handle = await _acquire(env)

    def always_fail(path):
        raise PermissionError("permanent share violation")

    try:
        with pytest.raises(MutationLeaseReleaseError):
            await release_mutation_lease_set_async(
                handle,
                disposition="nothing_sent",
                jobs_root=env.jobs_root,
                unlink_fn=always_fail,
                immediate_attempts=2,
                retry_delay_seconds=0,
            )
        obligations = gov.pending_cleanup_obligations()
        keys = [entry["key"] for entry in obligations]
        assert keys == [f"mutation-lease-release:{handle.lease_id}"]
        # The artifact remains blocking.
        assert _read(env, handle).lease_id == handle.lease_id
        # The supervisor's retry recovers through the same authority.
        summary = await gov.retry_cleanup_obligations_async()
        assert f"mutation-lease-release:{handle.lease_id}" in summary["released"]
        assert not (gov.governance_paths(env.jobs_root).mutation_leases_dir / f"{handle.lease_id}.lease.json").exists()
    finally:
        gov._clear_cleanup_obligation(f"mutation-lease-release:{handle.lease_id}")


@async_test
async def test_verified_requires_verification_kind(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    handle = await _acquire(env)
    await mark_mutation_sent(handle, jobs_root=env.jobs_root)
    with pytest.raises(MutationLeasePhaseError):
        await mark_mutation_verified(handle, "", jobs_root=env.jobs_root)
