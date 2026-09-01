"""S05 Remediation Chain 3 (WO-S05-CLEAN-ROOM-CLOSURE-001) — cross-feature
adversarial tests for mutation-lease recovery × recovery-refresh interoperation.

Item A — a stale mutation_lease_recovery obligation must not recreate hard
dirt after a successful recovery refresh exact-token-cleared its lease
(including the forced race where the retry begins before token deletion but
would publish after the covering refresh — closed with durable serialized
evidence, not an unlocked pre-check).

Item B — a queued hard_barrier_established release must remain releasable
after an authoritative covering refresh clears its exact barrier generation
(generation-monotonic historical evidence; an already-absent artifact
terminates stale cleanup idempotently).

Item C — advance_mutation_recovery_plans_async must never synchronously poll
coherence.mutex on the MCP event-loop thread (async-safe adapter around the
ONE S04 barrier authority; timeout/cancellation retains flag + obligation).

Every scenario runs against REAL filesystem governance artifacts; contention
is proven with REAL subprocess lock holders (Family-5 discipline).
"""

from __future__ import annotations

import asyncio
import contextlib
import subprocess
import sys
from pathlib import Path

import pytest
from coherence_harness import fault_ops
from mutation_lease_harness import (
    ACCOUNT_A,
    admission_lock_holder,
    async_test,
    build_region_child_set,
    cache_of,
    dead_identity,
    finish_lock_holder,
    make_lease,
    make_lease_env,
    node,
)

from workflowy_mcp import carto_job_governance as gov
from workflowy_mcp import mutation_lease_governance as mlg
from workflowy_mcp.coherence.barrier import raise_global_dirty_barrier
from workflowy_mcp.coherence.errors import CoherenceError
from workflowy_mcp.coherence.refresh_authority import run_compat_patch, run_full_refresh
from workflowy_mcp.coherence.schema import read_manifest, read_refresh_claim

_REPO_ROOT = Path(__file__).resolve().parents[1]

_NODES = [node("vault"), node("repo", parent_id="vault"), node("file", parent_id="repo")]
_CACHE = cache_of(("vault", None), ("repo", "vault"), ("file", "repo"))


def _regions():
    return [build_region_child_set("file", cache_by_id=_CACHE)]


def _files(env):
    directory = gov.governance_paths(env.jobs_root).mutation_leases_dir
    return list(directory.glob("*.lease.json")) if directory.exists() else []


def _fetch():
    async def fetch():
        return {"nodes": [dict(n) for n in _NODES]}

    return fetch


async def _quiet_supervisor(key: str) -> None:
    """Cancel the process-local cleanup supervisor for one obligation so the
    test drives ``retry_cleanup_obligations_async`` manually and
    deterministically (the obligation itself REMAINS registered)."""

    task = gov._CLEANUP_TASKS.get(key)
    if task is not None and not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def _flag_dead_sent_lease(env):
    """Dead sent lease → sweep flags barrier_required + returns the plan +
    the obligation key (the shared Chain-3 scenario seed)."""

    lease = make_lease(env, regions=_regions(), phase="sent", owner=dead_identity())
    sweep = gov.sweep_region_governance(env.jobs_root)
    assert [p["lease_id"] for p in sweep.mutation_recovery_plans] == [lease.lease_id]
    return lease, sweep.mutation_recovery_plans[0]


async def _queue_failed_recovery_obligation(env, plan):
    """The barrier write fails (injected) → the artifact is retained with the
    flag and the exact-token recovery obligation is registered."""

    failing = fault_ops("before_manifest_temp_write")
    summary = await mlg.advance_mutation_recovery_plans_async(
        env.jobs_root, [plan], fs_ops=failing
    )
    assert summary["plans"][0]["outcome"] == "barrier_publication_failed"
    key = f"mutation-lease-recovery:{plan['lease_id']}"
    assert any(entry["key"] == key for entry in gov.pending_cleanup_obligations())
    assert _files(env) != []
    assert read_manifest(env.paths).dirty_status.active is False
    await _quiet_supervisor(key)
    return key


# ---------------------------------------------------------------------------
# Mandatory scenario 1 — failed barrier publication → refresh clears → retry
# ---------------------------------------------------------------------------


@async_test
async def test_failed_barrier_publication_refresh_clears_then_stale_retry_heals(tmp_path):
    """Item A lifecycle: dead sent lease → barrier write fails → recovery
    obligation queued → a successful recovery refresh exact-token-clears the
    lease → the stale obligation retry terminates as already-healed.  Assert:
    no new hard barrier; obligation removed; lease absent; machine clean."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_NODES)
    lease, plan = await _flag_dead_sent_lease(env)
    key = await _queue_failed_recovery_obligation(env, plan)
    try:
        # The successful recovery refresh exact-token-clears the lease (the
        # artifact was flagged at cut capture; no barrier was ever minted).
        outcome = await run_full_refresh(
            paths=env.paths,
            fetch=_fetch(),
            refresh_kind="recovery",
            settle_seconds=0.0,
            snapshot_dir=env.snapshot_dir,
        )
        assert outcome.status == "published"
        assert outcome.barrier_required_cleared == (lease.lease_id,)
        assert _files(env) == []
        assert read_manifest(env.paths).dirty_status.active is False
        # The stale obligation retry: already-healed, obligation removed, and
        # NO new hard barrier generation is minted.
        result = await gov.retry_cleanup_obligations_async(keys=(key,))
        assert result["released"] == [key]
        assert result["remaining"] == []
        assert not any(entry["key"] == key for entry in gov.pending_cleanup_obligations())
        manifest = read_manifest(env.paths)
        assert manifest.dirty_status.active is False
        assert manifest.dirty_status.generation == 0  # no new hard barrier
        assert _files(env) == []
        tokens = mlg.mutation_barrier_required_tokens(
            env.jobs_root, account_scope_id=env.account
        )
        assert tokens.tokens == ()  # machine remains clean
    finally:
        gov._clear_cleanup_obligation(key)


# ---------------------------------------------------------------------------
# Mandatory scenario 2 — both forced race orders
# ---------------------------------------------------------------------------


@async_test
async def test_race_order_refresh_clears_before_stale_retry_starts(tmp_path):
    """Item A race order 1: the covering refresh exact-token-clears the token
    BEFORE the stale retry starts.  A direct stale advance terminates as
    already_healed; no new barrier; the obligation discharges."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_NODES)
    lease, plan = await _flag_dead_sent_lease(env)
    key = await _queue_failed_recovery_obligation(env, plan)
    try:
        outcome = await run_full_refresh(
            paths=env.paths,
            fetch=_fetch(),
            refresh_kind="recovery",
            settle_seconds=0.0,
            snapshot_dir=env.snapshot_dir,
        )
        assert outcome.barrier_required_cleared == (lease.lease_id,)
        # The stale retry begins only now.
        summary = await mlg.advance_mutation_recovery_plans_async(env.jobs_root, [plan])
        assert summary["plans"][0]["outcome"] == "already_healed"
        manifest = read_manifest(env.paths)
        assert manifest.dirty_status.active is False
        assert manifest.dirty_status.generation == 0
        assert _files(env) == []
        result = await gov.retry_cleanup_obligations_async(keys=(key,))
        assert result["released"] == [key]
    finally:
        gov._clear_cleanup_obligation(key)


@async_test
async def test_race_order_retry_begins_while_refresh_publishes_and_clears(tmp_path):
    """Item A race order 2: the stale retry begins while the covering refresh
    is IN FLIGHT with the token already captured in its persisted cut.  The
    retry must NOT publish a post-cut barrier: it reports
    covered_pending_refresh (obligation stays, artifact retained, no
    barrier), and once the refresh publishes + clears, the retry terminates
    healed.  Neither a post-refresh barrier nor an uncovered uncertain lease
    may remain."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_NODES)
    lease, plan = await _flag_dead_sent_lease(env)
    key = await _queue_failed_recovery_obligation(env, plan)
    gate = asyncio.Event()

    async def parked_fetch():
        await gate.wait()
        return {"nodes": [dict(n) for n in _NODES]}

    owner_task = asyncio.create_task(
        run_full_refresh(
            paths=env.paths,
            fetch=parked_fetch,
            refresh_kind="recovery",
            settle_seconds=0.0,
            snapshot_dir=env.snapshot_dir,
        )
    )
    try:
        # Wait until the covering refresh's claim is ACTIVE with the token
        # already captured in its persisted cut.
        for _ in range(200):
            claim = read_refresh_claim(env.paths)
            if claim is not None and not claim.is_terminal:
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("covering refresh never became active")
        assert claim.cut_token is not None
        assert claim.cut_token.barrier_required_lease_ids == (lease.lease_id,)

        # The stale retry begins mid-publish: it must NOT raise a barrier.
        summary = await mlg.advance_mutation_recovery_plans_async(env.jobs_root, [plan])
        assert summary["plans"][0]["outcome"] == "covered_pending_refresh"
        manifest = read_manifest(env.paths)
        assert manifest.dirty_status.active is False
        assert manifest.dirty_status.generation == 0
        # Coverage is not yet PROVEN: the flagged artifact remains (the
        # uncertainty is still represented) and the obligation stays pending.
        assert _files(env) != []
        assert any(entry["key"] == key for entry in gov.pending_cleanup_obligations())

        # Let the covering refresh publish + exact-token-clear the token.
        gate.set()
        outcome = await owner_task
        assert outcome.status == "published"
        assert outcome.barrier_required_cleared == (lease.lease_id,)
        assert _files(env) == []

        # The pending retry now terminates as healed and discharges — with
        # no post-refresh barrier and no uncovered uncertain lease.
        result = await gov.retry_cleanup_obligations_async(keys=(key,))
        assert result["released"] == [key]
        manifest = read_manifest(env.paths)
        assert manifest.dirty_status.active is False
        assert manifest.dirty_status.generation == 0
        tokens = mlg.mutation_barrier_required_tokens(
            env.jobs_root, account_scope_id=env.account
        )
        assert tokens.tokens == ()
    finally:
        gate.set()
        if not owner_task.done():
            owner_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await owner_task
        gov._clear_cleanup_obligation(key)


# ---------------------------------------------------------------------------
# Mandatory scenario 3 — hard-barrier release across the recovery refresh
# ---------------------------------------------------------------------------


@async_test
async def test_hard_barrier_release_survives_covering_refresh(tmp_path):
    """Item B lifecycle: live sent lease → barrier generation G durable →
    the release unlink fails and queues the obligation → a recovery refresh
    clears G → the retry.  Assert: the exact lease is removed; the cleanup
    obligation terminates; an overlapping new lease can subsequently
    acquire; no second false barrier is created."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_NODES)
    lease = make_lease(env, regions=_regions(), phase="sent")  # live owner
    # Barrier generation G is durable for this lease's ambiguous outcome.
    raise_global_dirty_barrier(
        env.paths,
        reason_code="ambiguous_commit_outcome",
        transaction_id=lease.transaction_id,
    )
    assert read_manifest(env.paths).dirty_status.generation == 1
    handle = mlg.MutationLeaseHandle.from_lease(
        lease, mlg.mutation_lease_path_for(lease.lease_id, env.jobs_root)
    )

    def failing_unlink(_path):
        raise OSError("simulated unlink failure")

    with pytest.raises(mlg.MutationLeaseReleaseError):
        await mlg.release_mutation_lease_set_async(
            handle,
            disposition="hard_barrier_established",
            barrier_generation=1,
            jobs_root=env.jobs_root,
            unlink_fn=failing_unlink,
            immediate_attempts=1,
        )
    key = f"mutation-lease-release:{lease.lease_id}"
    assert any(entry["key"] == key for entry in gov.pending_cleanup_obligations())
    await _quiet_supervisor(key)
    try:
        # The recovery refresh clears generation G (its cut covers it).
        outcome = await run_full_refresh(
            paths=env.paths,
            fetch=_fetch(),
            refresh_kind="recovery",
            settle_seconds=0.0,
            snapshot_dir=env.snapshot_dir,
        )
        assert outcome.status == "published"
        assert outcome.hard_barrier_cleared is True
        manifest = read_manifest(env.paths)
        assert manifest.dirty_status.active is False
        assert manifest.dirty_status.generation == 1  # monotonic reference preserved
        # The stale release obligation retries: the conclusively-cleared
        # generation is sufficient historical evidence for exact-token
        # release — the retry no longer fails before inspecting the lease.
        result = await gov.retry_cleanup_obligations_async(keys=(key,))
        assert result["released"] == [key]
        assert result["remaining"] == []
        assert not any(entry["key"] == key for entry in gov.pending_cleanup_obligations())
        # The exact lease is removed and NO second false barrier was created.
        assert _files(env) == []
        manifest = read_manifest(env.paths)
        assert manifest.dirty_status.active is False
        assert manifest.dirty_status.generation == 1
        # An overlapping new lease can subsequently acquire.
        acquired = await mlg.acquire_mutation_lease_set_async(
            account_scope_id=env.account,
            operation_kind="test_op",
            regions=_regions(),
            jobs_root=env.jobs_root,
            cache_by_id=_CACHE,
        )
        assert acquired.lease_id != lease.lease_id
    finally:
        gov._clear_cleanup_obligation(key)


# ---------------------------------------------------------------------------
# Mandatory scenario 4 — token replacement
# ---------------------------------------------------------------------------


@async_test
async def test_stale_obligation_preserves_replacement_artifact(tmp_path):
    """Item A token replacement: a stale recovery obligation must PRESERVE a
    replacement/mismatched artifact and must NOT use its historical barrier
    evidence to delete it."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_NODES)
    lease, plan = await _flag_dead_sent_lease(env)
    key = await _queue_failed_recovery_obligation(env, plan)
    try:
        # Replace the artifact at the same path: same lease id, DIFFERENT
        # transaction id — a replacement the stale plan must not touch.
        artifact_path = _files(env)[0]
        current = mlg.read_mutation_lease_set(artifact_path)
        replacement = current.with_updates(transaction_id="f" * 32, barrier_required=True)
        mlg.write_mutation_lease_set(replacement, env.jobs_root)

        summary = await mlg.advance_mutation_recovery_plans_async(env.jobs_root, [plan])
        assert summary["plans"][0]["outcome"] == "token_mismatch_preserved"
        # No barrier was raised on the stale plan's historical evidence ...
        manifest = read_manifest(env.paths)
        assert manifest.dirty_status.active is False
        assert manifest.dirty_status.generation == 0
        # ... and the replacement artifact is preserved, byte-for-token.
        survivors = _files(env)
        assert len(survivors) == 1
        preserved = mlg.read_mutation_lease_set(survivors[0])
        assert preserved.lease_id == lease.lease_id
        assert preserved.transaction_id == "f" * 32
        assert preserved.barrier_required is True
        # The stale obligation discharges (the replacement is re-planned by
        # the next sweep on its own exact token).
        result = await gov.retry_cleanup_obligations_async(keys=(key,))
        assert result["released"] == [key]
    finally:
        gov._clear_cleanup_obligation(key)


# ---------------------------------------------------------------------------
# Item A evidence completeness — completed covering refresh + retained artifact
# ---------------------------------------------------------------------------


@async_test
async def test_completed_covering_refresh_deletes_retained_artifact(tmp_path):
    """A COMPLETED full refresh whose cut covered the token proves coverage
    even when the artifact survives (the refresh's own clearing failed):
    the advance exact-token-deletes the retained artifact
    (cleaned_covered) with no new barrier."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_NODES)
    lease, plan = await _flag_dead_sent_lease(env)
    # A real full refresh runs with the token flagged: its completed claim
    # persists with the token in its cut.
    outcome = await run_full_refresh(
        paths=env.paths,
        fetch=_fetch(),
        refresh_kind="recovery",
        settle_seconds=0.0,
        snapshot_dir=env.snapshot_dir,
    )
    assert outcome.barrier_required_cleared == (lease.lease_id,)
    assert _files(env) == []
    # Simulate the retained-artifact residue (the clearing had failed):
    # recreate the exact flagged artifact.
    make_lease(
        env,
        regions=_regions(),
        phase="sent",
        owner=dead_identity(),
        lease_id=lease.lease_id,
        transaction_id=lease.transaction_id,
        barrier_required=True,
    )
    assert _files(env) != []
    summary = await mlg.advance_mutation_recovery_plans_async(env.jobs_root, [plan])
    assert summary["plans"][0]["outcome"] == "cleaned_covered"
    assert _files(env) == []
    manifest = read_manifest(env.paths)
    assert manifest.dirty_status.active is False
    assert manifest.dirty_status.generation == 0


# ---------------------------------------------------------------------------
# Round-2 F1 — completed-refresh coverage survives refresh-claim turnover
# ---------------------------------------------------------------------------


@async_test
async def test_completed_refresh_coverage_survives_claim_turnover(tmp_path, monkeypatch):
    """F1 (WO-S05-REMEDIATION-CHAIN-3-ROUND-2): a covering full refresh
    publishes → the exact token unlink fails and the artifact survives (the
    covering epoch/cut evidence is recorded ON the retained artifact) → a
    compat patch REPLACES refresh_publication.json (the claim-carried
    coverage is gone) → the stale recovery retry executes.  Assert: no
    barrier is raised, the exact artifact is cleaned, the obligation is
    removed.  Pre-fix the retry saw no surviving full-refresh coverage in
    the rotated claim and raised a FALSE dirty barrier
    (lease_owner_died_after_send)."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_NODES)
    lease, plan = await _flag_dead_sent_lease(env)
    key = await _queue_failed_recovery_obligation(env, plan)
    artifact_name = f"{lease.lease_id}.lease.json"
    try:
        # The covering refresh's exact-token deletion fails (injected, only
        # for the lease artifact): the artifact survives — WITH the covering
        # epoch evidence recorded on it.
        real_unlink = Path.unlink

        def failing_unlink(self, *args, **kwargs):
            if str(self).endswith(artifact_name):
                raise OSError("simulated unlink failure")
            return real_unlink(self, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", failing_unlink)
        outcome = await run_full_refresh(
            paths=env.paths,
            fetch=_fetch(),
            refresh_kind="recovery",
            settle_seconds=0.0,
            snapshot_dir=env.snapshot_dir,
        )
        assert outcome.status == "published"
        assert outcome.barrier_required_cleared == ()
        assert outcome.barrier_required_clear_failed is True
        survivors = _files(env)
        assert len(survivors) == 1
        retained = mlg.read_mutation_lease_set(survivors[0])
        assert retained.lease_id == lease.lease_id
        assert retained.barrier_required is True
        # The durable coverage evidence rides the retained artifact itself.
        assert getattr(retained, "covered_by_epoch_id", None) == outcome.epoch_id
        assert getattr(retained, "covered_at", None)
        monkeypatch.undo()  # restore Path.unlink so later cleanup can delete

        # A compat patch publishes an epoch and REPLACES
        # refresh_publication.json with its own claim — the completed
        # full-refresh coverage no longer appears in the fixed-path claim.
        patch_outcome = await run_compat_patch(
            paths=env.paths,
            patches=[{"id": "file", "name": "renamed-by-compat-patch"}],
            snapshot_dir=env.snapshot_dir,
        )
        assert patch_outcome.status == "published"
        claim = read_refresh_claim(env.paths)
        assert claim is not None and claim.refresh_kind == "compat_patch"

        # The stale recovery retry: the artifact-carried coverage evidence
        # survives the claim turnover — NO barrier is raised, the exact
        # artifact is cleaned, and the obligation discharges.
        summary = await mlg.advance_mutation_recovery_plans_async(env.jobs_root, [plan])
        assert summary["plans"][0]["outcome"] == "cleaned_covered"
        assert _files(env) == []
        manifest = read_manifest(env.paths)
        assert manifest.dirty_status.active is False
        assert manifest.dirty_status.generation == 0  # no false post-refresh barrier
        result = await gov.retry_cleanup_obligations_async(keys=(key,))
        assert result["released"] == [key]
        assert result["remaining"] == []
        assert not any(entry["key"] == key for entry in gov.pending_cleanup_obligations())
        tokens = mlg.mutation_barrier_required_tokens(
            env.jobs_root, account_scope_id=env.account
        )
        assert tokens.tokens == ()
    finally:
        gov._clear_cleanup_obligation(key)


# ---------------------------------------------------------------------------
# Mandatory scenario 5 — event-loop responsiveness (Item C)
# ---------------------------------------------------------------------------


def test_recovery_advance_event_loop_safe_under_coherence_contention(tmp_path):
    """Item C: a REAL subprocess parks inside coherence.mutex while recovery
    runs in the MCP event loop with a high-frequency ticker.  The ticker
    keeps advancing while the recovery waits (pre-fix the synchronous
    barrier acquisition parked the whole loop), then the recovery completes
    once the mutex is released."""
    env = make_lease_env(tmp_path, ACCOUNT_A)
    lease = make_lease(env, regions=_regions(), phase="sent", owner=dead_identity())
    sweep = gov.sweep_region_governance(env.jobs_root)
    plan = sweep.mutation_recovery_plans[0]
    process, _ready, release = admission_lock_holder(env.paths.coherence_mutex, tmp_path)

    async def scenario() -> int:
        ticks = 0
        stop = asyncio.Event()

        async def ticker() -> None:
            nonlocal ticks
            while not stop.is_set():
                ticks += 1
                await asyncio.sleep(0.01)

        ticker_task = asyncio.create_task(ticker())
        advance_task = asyncio.create_task(
            mlg.advance_mutation_recovery_plans_async(env.jobs_root, [plan])
        )
        await asyncio.sleep(0.12)
        # The event loop stayed responsive while the barrier publication
        # awaited the contended coherence mutex (pre-fix: a synchronous
        # sleep-poll parked the loop for the whole hold).
        assert ticks >= 5
        release.write_text("release", encoding="utf-8")
        summary = await advance_task
        assert summary["plans"][0]["outcome"] == "cleaned"
        stop.set()
        await ticker_task
        return ticks

    try:
        assert asyncio.run(scenario()) >= 5
        manifest = read_manifest(env.paths)
        assert manifest.dirty_status.active is True
        assert manifest.dirty_status.reason_code == "lease_owner_died_after_send"
        assert manifest.dirty_status.transaction_id == lease.transaction_id
        assert _files(env) == []
    finally:
        if process.poll() is None:
            finish_lock_holder(process, release)
        else:
            out, err = process.communicate()
            assert process.returncode == 0, f"{out}\n{err}"


@async_test
async def test_recovery_advance_lock_timeout_retains_flag_and_obligation(tmp_path):
    """Item C timeout path: with coherence.mutex held by a REAL subprocess,
    a bounded barrier-lock acquisition times out WITHOUT stalling the event
    loop — and the flagged artifact plus the retry obligation REMAIN
    (uncertain ownership is never cleaned on a timeout).  After the holder
    releases, the retry publishes and cleans."""
    env = make_lease_env(tmp_path, ACCOUNT_A)
    lease = make_lease(env, regions=_regions(), phase="sent", owner=dead_identity())
    sweep = gov.sweep_region_governance(env.jobs_root)
    plan = sweep.mutation_recovery_plans[0]
    key = f"mutation-lease-recovery:{lease.lease_id}"
    process, _ready, release = admission_lock_holder(env.paths.coherence_mutex, tmp_path)
    try:
        ticks = 0
        stop = asyncio.Event()

        async def ticker() -> None:
            nonlocal ticks
            while not stop.is_set():
                ticks += 1
                await asyncio.sleep(0.01)

        ticker_task = asyncio.create_task(ticker())
        summary = await mlg.advance_mutation_recovery_plans_async(
            env.jobs_root, [plan], barrier_lock_timeout_seconds=0.3
        )
        # The bounded acquisition timed out: ordinary publication failure —
        # the flagged artifact and the retry obligation REMAIN.
        assert summary["plans"][0]["outcome"] == "barrier_publication_failed"
        await _quiet_supervisor(key)
        survivors = _files(env)
        assert len(survivors) == 1
        assert mlg.read_mutation_lease_set(survivors[0]).barrier_required is True
        assert any(entry["key"] == key for entry in gov.pending_cleanup_obligations())
        assert read_manifest(env.paths).dirty_status.active is False
        # The ticker kept advancing while the recovery waited.
        assert ticks >= 5
        stop.set()
        await ticker_task
        # After the holder releases, the retry publishes and cleans.
        release.write_text("release", encoding="utf-8")
        summary2 = await mlg.advance_mutation_recovery_plans_async(env.jobs_root, [plan])
        assert summary2["plans"][0]["outcome"] == "cleaned"
        manifest = read_manifest(env.paths)
        assert manifest.dirty_status.active is True
        assert manifest.dirty_status.reason_code == "lease_owner_died_after_send"
        assert _files(env) == []
    finally:
        gov._clear_cleanup_obligation(key)
        if process.poll() is None:
            finish_lock_holder(process, release)
        else:
            out, err = process.communicate()
            assert process.returncode == 0, f"{out}\n{err}"


# ---------------------------------------------------------------------------
# Round-2 F2 — cancellation handoff across recovery advancement
# ---------------------------------------------------------------------------


def test_cancelled_recovery_advance_retains_flag_and_obligation(tmp_path):
    """F2 (WO-S05-REMEDIATION-CHAIN-3-ROUND-2): Task.cancel() during the
    recovery advance must not escape without trace — the explicit
    cancellation handoff registers/retains the exact mutation_lease_recovery
    obligation in the scheduler and leaves the flagged lease blocking, then
    re-raises CancelledError.  Pre-fix the cancellation escaped the
    `except Exception` handlers (BaseException) and NO obligation was
    registered."""
    env = make_lease_env(tmp_path, ACCOUNT_A)
    lease = make_lease(env, regions=_regions(), phase="sent", owner=dead_identity())
    sweep = gov.sweep_region_governance(env.jobs_root)
    plan = sweep.mutation_recovery_plans[0]
    key = f"mutation-lease-recovery:{lease.lease_id}"
    process, _ready, release = admission_lock_holder(env.paths.coherence_mutex, tmp_path)

    async def scenario() -> None:
        advance_task = asyncio.create_task(
            mlg.advance_mutation_recovery_plans_async(env.jobs_root, [plan])
        )
        # Let the advance reach the contended async coherence-mutex
        # acquisition (Stage B), then cancel it mid-advance.
        await asyncio.sleep(0.15)
        advance_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await advance_task
        # The flagged lease remains durable and globally blocking ...
        survivors = _files(env)
        assert len(survivors) == 1
        assert mlg.read_mutation_lease_set(survivors[0]).barrier_required is True
        # ... and the exact recovery obligation IS registered in the
        # scheduler (pre-fix the cancellation registered none).
        assert any(entry["key"] == key for entry in gov.pending_cleanup_obligations())
        assert read_manifest(env.paths).dirty_status.active is False
        await _quiet_supervisor(key)
        # After the holder releases, the retained obligation's plan still
        # publishes the barrier and cleans — recovery survived cancellation.
        release.write_text("release", encoding="utf-8")
        summary = await mlg.advance_mutation_recovery_plans_async(env.jobs_root, [plan])
        assert summary["plans"][0]["outcome"] == "cleaned"
        manifest = read_manifest(env.paths)
        assert manifest.dirty_status.active is True
        assert manifest.dirty_status.reason_code == "lease_owner_died_after_send"
        assert manifest.dirty_status.transaction_id == lease.transaction_id
        assert _files(env) == []
        result = await gov.retry_cleanup_obligations_async(keys=(key,))
        assert result["released"] == [key]

    try:
        asyncio.run(scenario())
    finally:
        gov._clear_cleanup_obligation(key)
        if process.poll() is None:
            finish_lock_holder(process, release)
        else:
            out, err = process.communicate()
            assert process.returncode == 0, f"{out}\n{err}"


# ---------------------------------------------------------------------------
# Controls — pass at baseline AND post-fix (guard the unchanged paths)
# ---------------------------------------------------------------------------


@async_test
async def test_uncovered_retry_publishes_barrier_and_cleans(tmp_path):
    """CONTROL: with no covering refresh, the dead-owner advance publishes
    the hard barrier and exact-token-cleans — the unchanged fail-closed
    path."""
    env = make_lease_env(tmp_path, ACCOUNT_A)
    lease = make_lease(env, regions=_regions(), phase="sent", owner=dead_identity())
    sweep = gov.sweep_region_governance(env.jobs_root)
    summary = await mlg.advance_mutation_recovery_plans_async(
        env.jobs_root, sweep.mutation_recovery_plans
    )
    assert summary["plans"][0]["outcome"] == "cleaned"
    manifest = read_manifest(env.paths)
    assert manifest.dirty_status.active is True
    assert manifest.dirty_status.generation == 1
    assert manifest.dirty_status.reason_code == "lease_owner_died_after_send"
    assert manifest.dirty_status.transaction_id == lease.transaction_id
    assert _files(env) == []


@async_test
async def test_release_evidence_with_active_barrier_unchanged(tmp_path):
    """CONTROL: hard_barrier_established with the barrier still ACTIVE
    releases exactly as before (Item B does not alter the represented
    case)."""
    env = make_lease_env(tmp_path, ACCOUNT_A)
    lease = make_lease(env, regions=_regions(), phase="sent")
    raise_global_dirty_barrier(
        env.paths,
        reason_code="ambiguous_commit_outcome",
        transaction_id=lease.transaction_id,
    )
    handle = mlg.MutationLeaseHandle.from_lease(
        lease, mlg.mutation_lease_path_for(lease.lease_id, env.jobs_root)
    )
    await mlg.release_mutation_lease_set_async(
        handle,
        disposition="hard_barrier_established",
        barrier_generation=1,
        jobs_root=env.jobs_root,
    )
    assert _files(env) == []
    assert read_manifest(env.paths).dirty_status.active is True


# ---------------------------------------------------------------------------
# Item C (S05 Remediation Chain 4) — durable epoch coverage receipt
# ---------------------------------------------------------------------------
# A full refresh that successfully publishes its epoch binds the durable,
# claim-turnover-resistant exact-token coverage receipt
# (CoherenceManifest.covered_barrier_required_lease_ids, written by the
# manifest CAS) even when the post-publication token clearing is (a)
# cancelled before it begins, (b) unable to acquire admission.mutex, (c)
# raising wholesale before per-token processing, or (d) interrupted by
# process death.  No later recovery retry may raise a new barrier for an
# exact lease token already covered by that published epoch.


@async_test
async def test_publish_cancel_before_clearing_rotate_claim_stale_retry_cleans_covered(
    tmp_path, monkeypatch
):
    """Item C case (a): the epoch publishes, then the token clearing is
    CANCELLED before it begins.  The durable receipt still proves coverage:
    after the claim rotates (compat patch), the stale recovery retry cleans
    the exact token as covered and raises NO new barrier."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_NODES)
    lease, plan = await _flag_dead_sent_lease(env)
    key = await _queue_failed_recovery_obligation(env, plan)
    try:

        async def cancelled_clearing(*args, **kwargs):
            raise asyncio.CancelledError()

        monkeypatch.setattr(
            mlg, "clear_covered_barrier_required_tokens", cancelled_clearing
        )
        with pytest.raises(asyncio.CancelledError):
            await run_full_refresh(
                paths=env.paths,
                fetch=_fetch(),
                refresh_kind="recovery",
                settle_seconds=0.0,
                snapshot_dir=env.snapshot_dir,
            )
        monkeypatch.undo()
        # The epoch published and the DURABLE receipt names the exact token.
        manifest = read_manifest(env.paths)
        assert manifest.epoch_number == 1
        assert manifest.covered_barrier_required_lease_ids == (lease.lease_id,)
        # The flagged artifact survives (the clearing never ran).
        assert _files(env) != []
        # Rotate the claim: a compat patch replaces refresh_publication.json.
        patch_outcome = await run_compat_patch(
            paths=env.paths,
            patches=[{"id": "file", "name": "rotated-by-compat-patch"}],
            snapshot_dir=env.snapshot_dir,
        )
        assert patch_outcome.status == "published"
        claim = read_refresh_claim(env.paths)
        assert claim is not None and claim.refresh_kind == "compat_patch"
        # The receipt survives the claim turnover.
        assert read_manifest(env.paths).covered_barrier_required_lease_ids == (
            lease.lease_id,
        )
        # The stale retry cleans as covered — NO new barrier.
        summary = await mlg.advance_mutation_recovery_plans_async(env.jobs_root, [plan])
        assert summary["plans"][0]["outcome"] == "cleaned_covered"
        assert _files(env) == []
        manifest = read_manifest(env.paths)
        assert manifest.dirty_status.active is False
        assert manifest.dirty_status.generation == 0
        result = await gov.retry_cleanup_obligations_async(keys=(key,))
        assert result["released"] == [key]
        tokens = mlg.mutation_barrier_required_tokens(
            env.jobs_root, account_scope_id=env.account
        )
        assert tokens.tokens == ()
    finally:
        gov._clear_cleanup_obligation(key)


@async_test
async def test_publish_clearing_admission_lock_timeout_rotate_claim_stale_retry_cleans_covered(
    tmp_path, monkeypatch
):
    """Item C case (b): the epoch publishes, then the exact-token clearing
    cannot acquire admission.mutex (a REAL subprocess parks it) and times
    out — the artifact is preserved with the advisory.  After claim
    turnover the stale retry still cleans as covered via the durable
    receipt — no new barrier."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_NODES)
    lease, plan = await _flag_dead_sent_lease(env)
    key = await _queue_failed_recovery_obligation(env, plan)

    # Bound the clearing's admission-mutex acquisition to a short timeout.
    real_async_lock = gov.async_os_lock

    def short_timeout_lock(path, **kwargs):
        if "admission.mutex" in str(path):
            kwargs["timeout_seconds"] = 0.3
        return real_async_lock(path, **kwargs)

    gate = asyncio.Event()

    async def parked_fetch():
        await gate.wait()
        return {"nodes": [dict(n) for n in _NODES]}

    owner_task = asyncio.create_task(
        run_full_refresh(
            paths=env.paths,
            fetch=parked_fetch,
            refresh_kind="recovery",
            settle_seconds=0.0,
            snapshot_dir=env.snapshot_dir,
        )
    )
    process = None
    release = None
    try:
        # Wait until the refresh's claim is ACTIVE (cut captured + claim
        # minted), THEN park the admission mutex before the clearing starts.
        for _ in range(200):
            claim = read_refresh_claim(env.paths)
            if claim is not None and not claim.is_terminal:
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("covering refresh never became active")
        assert claim.cut_token is not None
        assert claim.cut_token.barrier_required_lease_ids == (lease.lease_id,)
        process, _ready, release = admission_lock_holder(
            gov.governance_paths(env.jobs_root).admission_mutex, tmp_path
        )
        monkeypatch.setattr(gov, "async_os_lock", short_timeout_lock)
        gate.set()
        outcome = await owner_task
        assert outcome.status == "published"
        # The clearing timed out on admission.mutex: advisory, artifact kept.
        assert outcome.barrier_required_cleared == ()
        assert outcome.barrier_required_clear_failed is True
        assert _files(env) != []
        # The durable receipt still names the exact token.
        manifest = read_manifest(env.paths)
        assert manifest.covered_barrier_required_lease_ids == (lease.lease_id,)
        monkeypatch.undo()  # restore gov.async_os_lock for the retry paths
        release.write_text("release", encoding="utf-8")
        # Rotate the claim.
        patch_outcome = await run_compat_patch(
            paths=env.paths,
            patches=[{"id": "file", "name": "rotated-by-compat-patch"}],
            snapshot_dir=env.snapshot_dir,
        )
        assert patch_outcome.status == "published"
        claim = read_refresh_claim(env.paths)
        assert claim is not None and claim.refresh_kind == "compat_patch"
        # The stale retry cleans as covered — no new barrier.
        summary = await mlg.advance_mutation_recovery_plans_async(env.jobs_root, [plan])
        assert summary["plans"][0]["outcome"] == "cleaned_covered"
        assert _files(env) == []
        assert read_manifest(env.paths).dirty_status.generation == 0
        result = await gov.retry_cleanup_obligations_async(keys=(key,))
        assert result["released"] == [key]
    finally:
        gate.set()
        monkeypatch.undo()
        if not owner_task.done():
            owner_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await owner_task
        gov._clear_cleanup_obligation(key)
        if process is not None:
            if process.poll() is None:
                finish_lock_holder(process, release)
            else:
                out, err = process.communicate()
                assert process.returncode == 0, f"{out}\n{err}"


def test_real_subprocess_death_after_publication_before_clearing(tmp_path):
    """Item C case (d): a REAL subprocess dies via os._exit AFTER the
    manifest publication and BEFORE the per-token clearing.  The durable
    receipt is still bound to the published epoch; a later recovery retry
    cleans the exact token as covered with NO new barrier (even though the
    dead claim never terminalized)."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_NODES)
    lease = make_lease(env, regions=_regions(), phase="sent", owner=dead_identity())
    sweep = gov.sweep_region_governance(env.jobs_root)
    plan = sweep.mutation_recovery_plans[0]

    driver = r"""
import asyncio, os, sys
from pathlib import Path
from workflowy_mcp import mutation_lease_governance as mlg
from workflowy_mcp.coherence.paths import coherence_paths
from workflowy_mcp.coherence.refresh_authority import run_full_refresh

account, jobs_root, snapshot_dir = sys.argv[1], sys.argv[2], sys.argv[3]
paths = coherence_paths(account, jobs_root=Path(jobs_root))
NODES = [
    {"id": "vault", "name": "vault", "note": "", "parent_id": None,
     "priority": 0, "createdAt": 1, "modifiedAt": 1, "completed": None, "data": None},
    {"id": "repo", "name": "repo", "note": "", "parent_id": "vault",
     "priority": 0, "createdAt": 1, "modifiedAt": 1, "completed": None, "data": None},
    {"id": "file", "name": "file", "note": "", "parent_id": "repo",
     "priority": 0, "createdAt": 1, "modifiedAt": 1, "completed": None, "data": None},
]

async def fetch():
    return {"nodes": [dict(n) for n in NODES]}

def _die(*args, **kwargs):
    os._exit(0)  # death AFTER publication, BEFORE per-token clearing

mlg.clear_covered_barrier_required_tokens = _die
asyncio.run(
    run_full_refresh(
        paths=paths,
        fetch=fetch,
        refresh_kind="recovery",
        settle_seconds=0.0,
        snapshot_dir=snapshot_dir,
    )
)
"""
    process = subprocess.Popen(
        [sys.executable, "-c", driver, env.account, str(env.jobs_root), str(env.snapshot_dir)],
        cwd=_REPO_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    out, err = process.communicate(timeout=60)
    assert process.returncode == 0, f"driver failed before the kill point:\n{out}\n{err}"
    # Death occurred AFTER publication, BEFORE clearing: the epoch advanced
    # and the durable receipt names the exact token; the claim was never
    # terminalized; the flagged artifact survives.
    manifest = read_manifest(env.paths)
    assert manifest.epoch_number == 1
    assert manifest.covered_barrier_required_lease_ids == (lease.lease_id,)
    claim = read_refresh_claim(env.paths)
    assert claim is not None and not claim.is_terminal
    assert _files(env) != []
    # A later recovery retry cleans as covered — no new barrier (the
    # receipt is conclusive completed coverage even with the dead claim
    # still active).
    summary = asyncio.run(mlg.advance_mutation_recovery_plans_async(env.jobs_root, [plan]))
    assert summary["plans"][0]["outcome"] == "cleaned_covered"
    assert _files(env) == []
    manifest = read_manifest(env.paths)
    assert manifest.dirty_status.active is False
    assert manifest.dirty_status.generation == 0


@async_test
async def test_failed_before_publication_clears_no_token_control(tmp_path):
    """CONTROL: a refresh that fails BEFORE the publication CAS writes no
    receipt and clears no token — the recovery advance still publishes the
    hard barrier (and exact-token cleans)."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_NODES)
    lease, plan = await _flag_dead_sent_lease(env)

    async def bad_fetch():
        return {"bogus": []}  # invalid payload shape → pre-publication failure

    with pytest.raises(CoherenceError):
        await run_full_refresh(
            paths=env.paths,
            fetch=bad_fetch,
            refresh_kind="recovery",
            settle_seconds=0.0,
            snapshot_dir=env.snapshot_dir,
        )
    manifest = read_manifest(env.paths)
    assert manifest.epoch_number == 0
    # Baseline-tolerant receipt check (absent pre-Chain-4, empty post-fix):
    # a failed-before-publication refresh writes/clears NOTHING.  The
    # control's semantic core (the advance still barriers) is unchanged in
    # both worlds.
    assert getattr(manifest, "covered_barrier_required_lease_ids", None) in (None, ())
    # No coverage: the advance publishes the barrier and cleans.
    summary = await mlg.advance_mutation_recovery_plans_async(env.jobs_root, [plan])
    assert summary["plans"][0]["outcome"] == "cleaned"
    manifest = read_manifest(env.paths)
    assert manifest.dirty_status.active is True
    assert manifest.dirty_status.generation == 1
    assert manifest.dirty_status.reason_code == "lease_owner_died_after_send"
    assert manifest.dirty_status.transaction_id == lease.transaction_id
    assert _files(env) == []


@async_test
async def test_post_cut_token_survives_and_still_barriers_control(tmp_path, monkeypatch):
    """CONTROL (+ Item C case (c) interruption proof): coverage is
    EXACT-TOKEN.  The refresh publishes while its clearing raises
    wholesale before per-token processing — the receipt names only the
    pre-cut token.  The covered token cleans as covered (no new barrier)
    while a lease flagged AFTER the cut still publishes its barrier."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_NODES)
    lease1, plan1 = await _flag_dead_sent_lease(env)

    # Case (c): the clearing raises wholesale before per-token processing —
    # the artifact survives flagged with NO artifact-carried evidence, so
    # the advance below must rely on the MANIFEST receipt alone.
    async def wholesale_clearing(*args, **kwargs):
        raise RuntimeError("simulated wholesale clearing failure")

    monkeypatch.setattr(
        mlg, "clear_covered_barrier_required_tokens", wholesale_clearing
    )
    outcome = await run_full_refresh(
        paths=env.paths,
        fetch=_fetch(),
        refresh_kind="recovery",
        settle_seconds=0.0,
        snapshot_dir=env.snapshot_dir,
    )
    assert outcome.status == "published"
    assert outcome.barrier_required_cleared == ()
    assert outcome.barrier_required_clear_failed is True
    monkeypatch.undo()
    manifest = read_manifest(env.paths)
    # The receipt names only the pre-cut token (baseline-tolerant: absent
    # pre-Chain-4; the semantic control — lease1 covered, lease2 barriers —
    # holds in both worlds: claim coverage at baseline, the durable receipt
    # post-fix).
    receipt = getattr(manifest, "covered_barrier_required_lease_ids", None)
    assert receipt in (None, (lease1.lease_id,))
    retained = _files(env)
    assert len(retained) == 1
    assert mlg.read_mutation_lease_set(retained[0]).barrier_required is True
    assert mlg.read_mutation_lease_set(retained[0]).covered_by_epoch_id is None

    # A SECOND lease is flagged AFTER the cut (post-cut token).
    lease2 = make_lease(env, regions=_regions(), phase="sent", owner=dead_identity())
    sweep = gov.sweep_region_governance(env.jobs_root)
    plans = {p["lease_id"]: p for p in sweep.mutation_recovery_plans}
    plan2 = plans[lease2.lease_id]

    # Advance both: lease1 cleans as covered via the receipt (NO new
    # barrier for it); lease2 publishes its own barrier.
    summary = await mlg.advance_mutation_recovery_plans_async(
        env.jobs_root, [plan1, plan2]
    )
    outcomes = {p["lease_id"]: p["outcome"] for p in summary["plans"]}
    assert outcomes[lease1.lease_id] == "cleaned_covered"
    assert outcomes[lease2.lease_id] == "cleaned"
    manifest = read_manifest(env.paths)
    assert manifest.dirty_status.active is True
    assert manifest.dirty_status.generation == 1  # ONLY lease2's barrier
    assert manifest.dirty_status.transaction_id == lease2.transaction_id
    assert _files(env) == []
