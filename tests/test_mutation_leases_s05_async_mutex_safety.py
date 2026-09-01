"""S05 Remediation Chain 2 (A1) — event-loop safety of every S05-added async
mutex-contention path (work order WO-S05-WHOLE-SESSION-AUDIT-002).

Three REAL-OS-PROCESS contention proofs (never in-process lock mocking):

1. A child process parks inside ``coherence.mutex`` while the inline
   checkpoint/refresh JOURNAL-RETIREMENT path runs: the warning-only pass
   defers non-blockingly and the 10ms ticker keeps advancing.
2. A child process parks inside ``admission.mutex`` while
   ``run_full_refresh`` reaches the REFRESH-CUT token capture: the refresh
   awaits through the async admission-lock facade while the ticker keeps
   advancing, then completes after release.
3. A child process parks inside ``admission.mutex`` AFTER cut capture and
   BEFORE exact-token clearing: the ticker keeps advancing while the owning
   refresh awaits the clearing mutex, and the covered token clears after
   the async acquisition.
"""

from __future__ import annotations

import asyncio
import time

from coherence_harness import RecordedSleep, s04_checkpoint_config
from mutation_lease_harness import (
    ACCOUNT_A,
    admission_lock_holder,
    append_tx,
    build_region_child_set,
    cache_of,
    effects_create,
    finish_lock_holder,
    live_identity,
    make_lease,
    make_lease_env,
    node,
)

from workflowy_mcp import carto_job_governance as gov
from workflowy_mcp import mutation_lease_governance as mlg
from workflowy_mcp.coherence.checkpoint import run_checkpoint_rotation
from workflowy_mcp.coherence.journal_store import retire_incorporated_journal_records
from workflowy_mcp.coherence.paths import journal_record_filename
from workflowy_mcp.coherence.refresh_authority import run_full_refresh
from workflowy_mcp.coherence.schema import read_manifest

_NODES = [node("vault"), node("repo", parent_id="vault"), node("file", parent_id="repo")]
_CACHE = cache_of(("vault", None), ("repo", "vault"), ("file", "repo"))


def _regions():
    return [build_region_child_set("file", cache_by_id=_CACHE)]


def _leases_dir(env):
    return gov.governance_paths(env.jobs_root).mutation_leases_dir


def _fetch():
    async def fetch():
        return {"nodes": [dict(n) for n in _NODES]}

    return fetch


class _Ticker:
    """A 10ms event-loop ticker: if the loop stalls, ticks stop accumulating."""

    def __init__(self) -> None:
        self.ticks = 0
        self._stop = asyncio.Event()
        self.task: asyncio.Task | None = None

    async def _run(self) -> None:
        while not self._stop.is_set():
            self.ticks += 1
            await asyncio.sleep(0.01)

    async def __aenter__(self) -> _Ticker:
        self.task = asyncio.create_task(self._run())
        await asyncio.sleep(0.12)  # ~10 ticks: the loop is demonstrably alive
        return self

    async def __aexit__(self, *exc) -> None:
        self._stop.set()
        await self.task


def test_retirement_defers_nonblocking_when_coherence_mutex_held(tmp_path):
    """A1 case 1: a REAL child process parks inside coherence.mutex; the async
    checkpoint/refresh journal-retirement path (the exact inline call shape
    used at checkpoint.py:286/559 and refresh_authority.py:764/1021) must NOT
    synchronously poll or wait — it defers the entire warning-only pass and
    the event-loop ticker keeps advancing.  After release the same pass
    retries and completes with exact-proof preservation intact."""
    env = make_lease_env(tmp_path, ACCOUNT_A)
    lease = make_lease(env, regions=_regions(), phase="verified", owner=live_identity())
    record, _manifest = append_tx(
        env, lease.transaction_id, effects_create(node("committed"))
    )
    record_path = env.paths.journal_dir / journal_record_filename(record.sequence)

    async def scenario() -> int:
        # Publish a checkpoint FIRST (needs the coherence mutex, currently
        # free): the record is incorporated; retirement preserves it because
        # the live verified lease references its transaction.
        result = await run_checkpoint_rotation(
            env.paths,
            snapshot_dir=env.snapshot_dir,
            config=s04_checkpoint_config(record_threshold=1),
        )
        assert result.status == "published", result.warnings
        manifest = read_manifest(env.paths, required=True)
        assert record.sequence < manifest.journal_floor_seq  # incorporated
        assert record_path.exists()  # referenced proof preserved

        process, _ready, release = admission_lock_holder(env.paths.coherence_mutex, tmp_path)
        try:
            async with _Ticker() as ticker:
                # The exact inline retirement call from an async body, with
                # the coherence mutex parked by the child process.
                before = time.monotonic()
                retired, warnings = retire_incorporated_journal_records(env.paths)
                elapsed = time.monotonic() - before
                ticks_at_call = ticker.ticks
                await asyncio.sleep(0.05)
                assert ticker.ticks > ticks_at_call  # the loop kept advancing
                assert elapsed < 5.0  # pre-fix: the ~10s synchronous ceiling stall
                assert retired == 0
                assert any("coherence.mutex busy" in warning for warning in warnings)
                assert not any("failed" in warning for warning in warnings)
                assert record_path.exists()  # deferred, never retired
            return ticker.ticks
        finally:
            if process.poll() is None:
                finish_lock_holder(process, release)
            else:
                out, err = process.communicate()
                assert process.returncode == 0, f"{out}\n{err}"

    assert asyncio.run(scenario()) >= 5
    # Mutex freed: the deferred pass retries — the live reference preserves
    # the exact proof (retires nothing), and once the lease disappears the
    # same pass completes ordinary retirement.
    retired, warnings = retire_incorporated_journal_records(env.paths)
    assert warnings == []
    assert retired == 0
    assert record_path.exists()
    mlg.mutation_lease_path_for(lease.lease_id, env.jobs_root).unlink()
    retired, warnings = retire_incorporated_journal_records(env.paths)
    assert warnings == []
    assert retired == 1
    assert not record_path.exists()


def test_full_refresh_cut_capture_awaits_async_when_admission_mutex_held(tmp_path):
    """A1 case 2: a REAL child process parks inside admission.mutex while
    run_full_refresh reaches the §10.2 token capture.  The cut MUST be
    captured before claim publication, so the refresh awaits through the
    async admission-lock facade — the ticker keeps advancing during the
    wait — and the refresh completes after release, clearing the covered
    token."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_NODES)
    lease = make_lease(
        env, regions=_regions(), phase="sent", barrier_required=True, owner=live_identity()
    )
    paths = gov.governance_paths(env.jobs_root)
    process, _ready, release = admission_lock_holder(paths.admission_mutex, tmp_path)

    async def scenario() -> None:
        async with _Ticker() as ticker:
            refresh_task = asyncio.create_task(
                run_full_refresh(
                    paths=env.paths,
                    fetch=_fetch(),
                    settle_seconds=0,
                    snapshot_dir=env.snapshot_dir,
                    sleep=RecordedSleep(),
                    poll_seconds=0.01,
                )
            )
            ticks_at_start = ticker.ticks
            before = time.monotonic()
            await asyncio.sleep(0.4)  # the refresh is awaiting the cut capture
            window_elapsed = time.monotonic() - before
            assert window_elapsed < 5.0  # pre-fix: the loop blocked ~10s behind the synchronous capture
            assert ticker.ticks > ticks_at_start  # the loop kept advancing
            assert not refresh_task.done()  # still parked at the capture
            finish_lock_holder(process, release)
            outcome = await refresh_task
        assert outcome.status == "published"
        # The captured cut covered the flagged token and step-7c cleared it.
        assert outcome.barrier_required_cleared == (lease.lease_id,)
        assert not list(_leases_dir(env).glob("*.lease.json"))

    try:
        asyncio.run(scenario())
    finally:
        if process.poll() is None:
            finish_lock_holder(process, release)


def test_full_refresh_token_clearing_awaits_async_when_admission_mutex_held(tmp_path):
    """A1 case 3: a REAL child process parks inside admission.mutex AFTER the
    cut capture and BEFORE the step-7c exact-token clearing.  The ticker
    keeps advancing while the owning refresh awaits the clearing mutex; the
    covered token clears after the async acquisition (the alternative
    allowed outcome — preserved token + explicit advisory — is unchanged
    behavior covered by the acquisition-ceiling error channel)."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_NODES)
    lease = make_lease(
        env, regions=_regions(), phase="sent", barrier_required=True, owner=live_identity()
    )
    paths = gov.governance_paths(env.jobs_root)
    holder2_dir = tmp_path / "holder2"
    holder2_dir.mkdir()
    holder2: dict = {}

    def _fetch_parking_second_holder():
        async def fetch():
            # The cut capture and claim mint already completed; park the
            # second holder BEFORE publication + step-7c clearing.
            proc, _ready, release = admission_lock_holder(
                paths.admission_mutex, holder2_dir
            )
            holder2["proc"] = proc
            holder2["release"] = release
            return {"nodes": [dict(n) for n in _NODES]}

        return fetch

    process1, _ready1, release1 = admission_lock_holder(paths.admission_mutex, tmp_path)

    async def scenario() -> None:
        async with _Ticker() as ticker:
            refresh_task = asyncio.create_task(
                run_full_refresh(
                    paths=env.paths,
                    fetch=_fetch_parking_second_holder(),
                    settle_seconds=0,
                    snapshot_dir=env.snapshot_dir,
                    sleep=RecordedSleep(),
                    poll_seconds=0.01,
                )
            )
            # Window A: the refresh awaits the cut capture behind holder1.
            ticks_window_a = ticker.ticks
            before = time.monotonic()
            await asyncio.sleep(0.4)
            window_a_elapsed = time.monotonic() - before
            assert window_a_elapsed < 5.0  # pre-fix: ~10s loop block at the synchronous capture
            assert ticker.ticks > ticks_window_a
            assert not refresh_task.done()
            # Release holder1: capture completes; the fetch seam parks
            # holder2 before publication and the 7c clearing.
            finish_lock_holder(process1, release1)
            deadline = time.monotonic() + 10.0
            while "release" not in holder2 and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert "release" in holder2  # the second holder is parked
            # Window B: the refresh awaits the step-7c clearing behind holder2.
            before = time.monotonic()
            await asyncio.sleep(0.4)
            window_b_elapsed = time.monotonic() - before
            ticks_window_b = ticker.ticks
            await asyncio.sleep(0.05)
            assert window_b_elapsed < 5.0  # pre-fix: ~10s loop block at the synchronous clearing
            assert ticker.ticks > ticks_window_b
            assert not refresh_task.done()  # parked at the clearing mutex
            finish_lock_holder(holder2["proc"], holder2["release"])
            outcome = await refresh_task
        assert outcome.status == "published"
        # The covered token cleared after the async acquisition.
        assert outcome.barrier_required_cleared == (lease.lease_id,)
        assert not list(_leases_dir(env).glob("*.lease.json"))

    try:
        asyncio.run(scenario())
    finally:
        if process1.poll() is None:
            finish_lock_holder(process1, release1)
        proc2 = holder2.get("proc")
        if proc2 is not None and proc2.poll() is None:
            finish_lock_holder(proc2, holder2["release"])
