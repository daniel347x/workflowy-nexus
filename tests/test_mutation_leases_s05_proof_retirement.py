"""S05 Remediation Chain 1 (A2) — exact journal proof preserved across epoch
incorporation/retirement.

The race (work order WO-S05-WHOLE-SESSION-AUDIT-001, item A2): a mutation
lease may remain ``sent``/``verified`` after its exact transaction has been
durably sealed; a checkpoint or full refresh can incorporate and physically
retire the record before ``mark_mutation_journaled`` persists sequence
evidence.  If the owner then dies, ``_transaction_journaled_proof`` can no
longer identify the incorporated transaction and incorrectly establishes a
global hard barrier.

The fix: physical retirement DEFERS incorporated records still referenced by
a sent/verified mutation lease (staged, non-nested admission/coherence
locking), and the dead-owner exact proof reads preserved below-floor
residue — never a watermark-only guess.  Truly unproven sent/verified
deaths still establish hard dirt.  Once the lease reaches ``journaled`` or
disappears, ordinary maintenance retires the residue.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import contextmanager

from coherence_harness import (
    RecordedSleep,
    s02_fetch,
    s02_make_export,
    s02_node,
    s04_checkpoint_config,
)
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
    kill_owner,
    live_identity,
    live_subprocess_owner,
    make_lease,
    make_lease_env,
    node,
)

from workflowy_mcp import carto_job_governance as gov
from workflowy_mcp import mutation_lease_governance as mlg
from workflowy_mcp.coherence import journal_store as journal_store_module
from workflowy_mcp.coherence.checkpoint import run_checkpoint_rotation
from workflowy_mcp.coherence.journal_store import retire_incorporated_journal_records
from workflowy_mcp.coherence.paths import journal_record_filename
from workflowy_mcp.coherence.refresh_authority import run_full_refresh
from workflowy_mcp.coherence.schema import read_manifest


def _leases_dir(env):
    return gov.governance_paths(env.jobs_root).mutation_leases_dir


def _record_path(env, sequence):
    return env.paths.journal_dir / journal_record_filename(sequence)


def _regions(*keys):
    cache = cache_of(
        ("vault", None),
        ("repo", "vault"),
        ("file", "repo"),
        ("other", "repo"),
    )
    return [build_region_child_set(key, cache_by_id=cache) for key in keys]


async def _publish_checkpoint(env):
    return await run_checkpoint_rotation(
        env.paths,
        snapshot_dir=env.snapshot_dir,
        config=s04_checkpoint_config(record_threshold=1),
    )


@async_test
async def test_checkpoint_incorporation_preserves_referenced_proof_then_clean_reap(tmp_path):
    """verified lease + exact sealed transaction + checkpoint incorporates and
    retires + owner dies before the journaled phase => clean proof reap, no
    barrier (the work order's exact adversarial ordering)."""
    env = make_lease_env(tmp_path, ACCOUNT_A)
    process, identity = live_subprocess_owner()
    try:
        lease = make_lease(env, regions=_regions("file"), phase="verified", owner=identity)
        record, _manifest = append_tx(
            env, lease.transaction_id, effects_create(node("committed"))
        )
        result = await _publish_checkpoint(env)
        assert result.status == "published", result.warnings
        manifest = read_manifest(env.paths, required=True)
        assert record.sequence < manifest.journal_floor_seq  # incorporated
        record_path = _record_path(env, record.sequence)
        # A2: the exact proof survives incorporation — retirement deferred.
        assert record_path.exists()
        # The owner dies before the journaled phase.
        kill_owner(process)
        sweep = gov.sweep_region_governance(env.jobs_root)
        assert lease.lease_id in sweep.reaped_mutation_lease_ids
        assert sweep.mutation_recovery_plans == []
        assert sweep.mutation_barrier_required == []
        assert read_manifest(env.paths, required=True).dirty_status.active is False
    finally:
        if process.poll() is None:
            kill_owner(process)


@async_test
async def test_full_refresh_incorporation_preserves_referenced_proof_then_clean_reap(tmp_path):
    """The same ordering through full-refresh publication (step-7b retirement
    defers the referenced record; the dead-owner sweep then proves exactly)."""
    env = make_lease_env(tmp_path, ACCOUNT_A)
    process, identity = live_subprocess_owner()
    try:
        lease = make_lease(env, regions=_regions("file"), phase="verified", owner=identity)
        record, _manifest = append_tx(
            env, lease.transaction_id, effects_create(node("committed"))
        )
        outcome = await run_full_refresh(
            paths=env.paths,
            fetch=s02_fetch(s02_make_export([s02_node("committed")])),
            settle_seconds=0,
            snapshot_dir=env.snapshot_dir,
            sleep=RecordedSleep(),
            poll_seconds=0.01,
        )
        assert outcome.status == "published"
        manifest = read_manifest(env.paths, required=True)
        assert record.sequence < manifest.journal_floor_seq  # incorporated
        record_path = _record_path(env, record.sequence)
        assert record_path.exists()  # A2: proof preserved
        kill_owner(process)
        sweep = gov.sweep_region_governance(env.jobs_root)
        assert lease.lease_id in sweep.reaped_mutation_lease_ids
        assert sweep.mutation_recovery_plans == []
        assert read_manifest(env.paths, required=True).dirty_status.active is False
    finally:
        if process.poll() is None:
            kill_owner(process)


@async_test
async def test_unproven_death_after_incorporation_still_barriers(tmp_path):
    """A sent lease with NO matching transaction anywhere still establishes
    hard dirt — preservation never invents a proof (work-order rule 6)."""
    env = make_lease_env(tmp_path, ACCOUNT_A)
    lease = make_lease(env, regions=_regions("file"), phase="sent", owner=dead_identity())
    # An unrelated sealed + incorporated transaction exists.
    append_tx(env, "4" * 32, effects_create(node("other")))
    result = await _publish_checkpoint(env)
    assert result.status == "published", result.warnings
    sweep = gov.sweep_region_governance(env.jobs_root)
    assert [plan["lease_id"] for plan in sweep.mutation_recovery_plans] == [lease.lease_id]
    summary = await mlg.advance_mutation_recovery_plans_async(
        env.jobs_root, sweep.mutation_recovery_plans
    )
    assert summary["plans"][0]["outcome"] == "cleaned"
    manifest = read_manifest(env.paths, required=True)
    assert manifest.dirty_status.active is True
    assert manifest.dirty_status.reason_code == "lease_owner_died_after_send"
    assert manifest.dirty_status.transaction_id == lease.transaction_id


@async_test
async def test_wrong_transaction_preserved_record_still_barriers(tmp_path):
    """A preserved record naming a DIFFERENT transaction is never a proof:
    the preservation path is exact-identity, not a watermark guess.  Here the
    LIVE lease's transaction is sealed/incorporated/preserved while the DEAD
    lease's transaction was never sealed anywhere."""
    env = make_lease_env(tmp_path, ACCOUNT_A)
    live = make_lease(
        env, regions=_regions("file"), phase="verified", owner=live_identity()
    )
    record, _manifest = append_tx(env, live.transaction_id, effects_create(node("live-tx")))
    dead = make_lease(
        env,
        regions=_regions("other"),
        phase="sent",
        owner=dead_identity(),
        transaction_id="9" * 32,
    )
    result = await _publish_checkpoint(env)
    assert result.status == "published", result.warnings
    # The LIVE lease's referenced record is preserved through incorporation.
    assert _record_path(env, record.sequence).exists()
    # The dead lease still has no matching transaction anywhere: barrier plan.
    sweep = gov.sweep_region_governance(env.jobs_root)
    assert [plan["lease_id"] for plan in sweep.mutation_recovery_plans] == [dead.lease_id]
    summary = await mlg.advance_mutation_recovery_plans_async(
        env.jobs_root, sweep.mutation_recovery_plans
    )
    assert summary["plans"][0]["outcome"] == "cleaned"
    manifest = read_manifest(env.paths, required=True)
    assert manifest.dirty_status.active is True
    assert manifest.dirty_status.transaction_id == dead.transaction_id


@async_test
async def test_preserved_residue_retires_after_lease_journaled(tmp_path):
    """Once the referencing lease reaches journaled, ordinary maintenance may
    retire the preserved residue (work-order rule 4)."""
    env = make_lease_env(tmp_path, ACCOUNT_A)
    lease = make_lease(env, regions=_regions("file"), phase="verified", owner=live_identity())
    record, _manifest = append_tx(
        env, lease.transaction_id, effects_create(node("committed"))
    )
    result = await _publish_checkpoint(env)
    assert result.status == "published", result.warnings
    record_path = _record_path(env, record.sequence)
    assert record_path.exists()  # preserved while sent/verified
    # The lease reaches journaled (durable sequence evidence persisted).
    make_lease(
        env,
        regions=_regions("file"),
        phase="journaled",
        owner=live_identity(),
        transaction_id=lease.transaction_id,
        lease_id=lease.lease_id,
        journal_sequence=record.sequence,
        journal_transaction_id=record.transaction_id,
    )
    retired, warnings = retire_incorporated_journal_records(env.paths)
    assert warnings == []
    assert retired == 1
    assert not record_path.exists()


@async_test
async def test_preserved_residue_retires_after_lease_removed(tmp_path):
    """Once the referencing lease disappears, ordinary maintenance retires
    the preserved residue (work-order rule 4, the 'or disappears' branch)."""
    env = make_lease_env(tmp_path, ACCOUNT_A)
    lease = make_lease(env, regions=_regions("file"), phase="verified", owner=live_identity())
    record, _manifest = append_tx(
        env, lease.transaction_id, effects_create(node("committed"))
    )
    result = await _publish_checkpoint(env)
    assert result.status == "published", result.warnings
    record_path = _record_path(env, record.sequence)
    assert record_path.exists()
    mlg.mutation_lease_path_for(lease.lease_id, env.jobs_root).unlink()
    retired, warnings = retire_incorporated_journal_records(env.paths)
    assert warnings == []
    assert retired == 1
    assert not record_path.exists()


@async_test
async def test_retirement_lock_order_is_staged_never_nested(tmp_path):
    """The A2 reference collection acquires admission.mutex only AFTER the
    coherence-mutex floor capture has been released — never nested
    (invariant 12, instrumented)."""
    env = make_lease_env(tmp_path, ACCOUNT_A)
    lease = make_lease(env, regions=_regions("file"), phase="verified", owner=live_identity())
    record, _manifest = append_tx(
        env, lease.transaction_id, effects_create(node("committed"))
    )
    result = await _publish_checkpoint(env)
    assert result.status == "published", result.warnings

    events: list[tuple[str, str]] = []
    held: list[str] = []
    real_coherence_lock = journal_store_module.coherence_lock
    real_os_lock = gov.os_lock

    @contextmanager
    def tracking_coherence_lock(paths, **kwargs):
        assert "admission" not in held, "coherence acquired while admission held"
        held.append("coherence")
        events.append(("coherence", "enter"))
        try:
            with real_coherence_lock(paths, **kwargs):
                yield
        finally:
            held.remove("coherence")
            events.append(("coherence", "exit"))

    @contextmanager
    def tracking_os_lock(path, **kwargs):
        assert "coherence" not in held, "admission acquired while coherence held"
        held.append("admission")
        events.append(("admission", "enter"))
        try:
            with real_os_lock(path, **kwargs):
                yield
        finally:
            held.remove("admission")
            events.append(("admission", "exit"))

    journal_store_module.coherence_lock = tracking_coherence_lock
    gov.os_lock = tracking_os_lock
    try:
        retired, warnings = retire_incorporated_journal_records(env.paths)
    finally:
        journal_store_module.coherence_lock = real_coherence_lock
        gov.os_lock = real_os_lock
    # The referenced record was preserved (not retired), with no warnings.
    assert retired == 0
    assert warnings == []
    assert _record_path(env, record.sequence).exists()
    enters = [name for name, direction in events if direction == "enter"]
    assert "coherence" in enters and "admission" in enters
    # Staging proof: the coherence mutex fully exited before admission entered.
    assert events.index(("coherence", "exit")) < events.index(("admission", "enter"))


@async_test
async def test_retirement_defers_all_when_lease_artifact_unclassifiable(tmp_path):
    """Fail closed: an unclassifiable lease artifact may reference any
    transaction, so the whole retirement pass defers with a warning
    (warning-only cleanup semantics; the artifact already hard-stops)."""
    env = make_lease_env(tmp_path, ACCOUNT_A)
    lease = make_lease(env, regions=_regions("file"), phase="verified", owner=live_identity())
    record, _manifest = append_tx(
        env, lease.transaction_id, effects_create(node("committed"))
    )
    result = await _publish_checkpoint(env)
    assert result.status == "published", result.warnings
    broken = _leases_dir(env) / "broken.lease.json"
    broken.write_text("{not json", encoding="utf-8")
    retired, warnings = retire_incorporated_journal_records(env.paths)
    assert retired == 0
    assert any("deferred" in warning for warning in warnings)
    assert _record_path(env, record.sequence).exists()


def test_retirement_defers_nonblocking_when_admission_mutex_held(tmp_path):
    """F1 (S05 Remediation Chain 1, Round 2): a REAL child process parks
    inside admission.mutex; the async checkpoint/refresh retirement path
    must NOT block the MCP event loop.  The reference collection attempts
    the mutex non-blockingly and defers the whole warning-only pass to the
    next run; once the mutex frees, the same pass retries — exact-proof
    preservation intact."""
    env = make_lease_env(tmp_path, ACCOUNT_A)
    lease = make_lease(env, regions=_regions("file"), phase="verified", owner=live_identity())
    record, _manifest = append_tx(
        env, lease.transaction_id, effects_create(node("committed"))
    )
    record_path = _record_path(env, record.sequence)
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
        await asyncio.sleep(0.12)  # ~10 ticks: the loop is demonstrably alive
        # The REAL async checkpoint retirement path with the mutex held:
        # its finish retirement defers instead of stalling the event loop.
        result = await _publish_checkpoint(env)
        assert result.status == "published", result.warnings
        assert any("admission.mutex busy" in warning for warning in result.warnings)
        assert ticks >= 5
        manifest = read_manifest(env.paths, required=True)
        assert record.sequence < manifest.journal_floor_seq  # incorporated
        assert record_path.exists()  # deferred, never retired

        # The exact inline call shape used from the async bodies at
        # checkpoint.py:286/559 and refresh_authority.py:764/1021 — with
        # the mutex STILL held by the child process.
        before = time.monotonic()
        retired, warnings = retire_incorporated_journal_records(env.paths)
        elapsed = time.monotonic() - before
        ticks_at_call = ticks
        await asyncio.sleep(0.05)
        assert ticks > ticks_at_call  # the event loop kept advancing
        assert elapsed < 5.0  # pre-fix: the ~10 s synchronous ceiling stall
        assert retired == 0
        assert any("admission.mutex busy" in warning for warning in warnings)
        assert not any("failed" in warning for warning in warnings)
        assert record_path.exists()
        stop.set()
        await ticker_task
        return ticks

    try:
        assert asyncio.run(scenario()) >= 5
        # Mutex freed: the deferred pass retries — the live reference
        # preserves the exact proof (retires nothing), and once the lease
        # disappears the same pass completes ordinary retirement.
        finish_lock_holder(process, release)
        retired, warnings = retire_incorporated_journal_records(env.paths)
        assert warnings == []
        assert retired == 0
        assert record_path.exists()
        mlg.mutation_lease_path_for(lease.lease_id, env.jobs_root).unlink()
        retired, warnings = retire_incorporated_journal_records(env.paths)
        assert warnings == []
        assert retired == 1
        assert not record_path.exists()
    finally:
        if process.poll() is None:
            finish_lock_holder(process, release)
        else:
            out, err = process.communicate()
            assert process.returncode == 0, f"{out}\n{err}"
