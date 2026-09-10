"""Stage2-04 (Locked Work Order §6.4) — REAL dead-lease / sweeper /
recovery-refresh composition (PAIR-022 / T3-05 / T3-02).

REAL OS processes on one jobs/coherence root:
  - OWNER      — a real subprocess killed (``os._exit``) after the durable
                 ``sent`` phase (and after ``verified`` in the second arm);
  - SWEEPER    — the parent process running the ONE shared sweep and the
                 recovery advance (the dead owner is the real process whose
                 death is being recovered — the established S05 shape);
  - REFRESH    — real recovery-refresh publisher subprocess(es).

Deterministic forcing (never probability sleeps):

  TEST 1 (sent kill + covered cleanup): the sweep PERSISTS
  ``barrier_required=true`` on the dead owner's artifact (asserted on
  disk); the covering refresh parks its fetch until its persisted cut
  names the exact token; the advance mid-flight reports
  ``covered_pending_refresh`` (NO barrier minted, artifact retained); the
  refresh then publishes and exact-token-clears the artifact; the durable
  manifest receipt names the token; the stale advance heals with NO new
  barrier generation.

  TEST 2 (verified kill + claim turnover): the covering refresh publishes
  with its exact-token clearing forced to fail wholesale via the
  CF-S05-H13 NAMED fs-ops seam (Stage2-14: the injected DurableFileOps
  fails the clearing's unlink AND evidence write — no module patching),
  retaining the flagged artifact with NO artifact-carried
  evidence; a REAL compat-patch subprocess rotates
  ``refresh_publication.json``; the stale advance then cleans as
  ``cleaned_covered`` via the DURABLE MANIFEST RECEIPT alone
  (``covered_barrier_required_lease_ids`` survives the turnover) — no new
  barrier.

  TEST 3 (T3-02 successor coverage): refresh1's cut captures token1 only;
  token2 is flagged AFTER that cut while refresh1 is in flight; requester2
  NEVER dedupes (its motivating token is uncovered) — it waits through
  refresh1's publication and acquires ONE serialized SUCCESSOR refresh
  (two real fetches), whose own cut clears token2.

Every actor logs its real PID; the parent asserts pairwise distinctness.
"""

from __future__ import annotations

import os
import time

from mutation_lease_harness import ACCOUNT_A, make_lease_env, node
from stage2_harness import (
    REPO,
    collect_distinct_pids,
    finish_actor,
    launch_actor,
    read_result,
    touch,
    wait_for_file,
)

from workflowy_mcp import carto_job_governance as gov
from workflowy_mcp import mutation_lease_governance as mlg
from workflowy_mcp.coherence.schema import read_manifest, read_refresh_claim

_TOPO = [
    node("vault"),
    node("repo", "vault"),
    node("file", "repo"),
    node("other", "vault"),
]

_CACHE_LITERAL = """{
    "vault": {"id": "vault"},
    "repo": {"id": "repo", "parent_id": "vault"},
    "file": {"id": "file", "parent_id": "repo"},
    "other": {"id": "other", "parent_id": "vault"},
}"""

_NODES_LITERAL = """[
    {"id": "vault", "name": "vault", "note": "", "parent_id": None, "priority": 0},
    {"id": "repo", "name": "repo", "note": "", "parent_id": "vault", "priority": 0},
    {"id": "file", "name": "file", "note": "", "parent_id": "repo", "priority": 0},
    {"id": "other", "name": "other", "note": "", "parent_id": "vault", "priority": 0},
]"""

_COMMON = (
    "import asyncio, os, sys\n"
    "sys.path.insert(0, sys.argv[2] + '/tests')\n"
    "from pathlib import Path\n"
    "from coherence_harness import touch, wait_for_file\n"
    "from workflowy_mcp import mutation_lease_governance as mlg\n"
    "root = Path(sys.argv[1])\n"
    "JOBS = str(root / 'cartographer_jobs')\n"
    "ACCOUNT = 'a' * 32\n"
    f"CACHE = {_CACHE_LITERAL}\n"
    f"NODES = {_NODES_LITERAL}\n"
)

# ---------------------------------------------------------------------------
# The killed owner (argv[3] = phase to die after: "sent" | "verified")
# ---------------------------------------------------------------------------

_OWNER = (
    _COMMON
    + """
phase = sys.argv[3]
touch(root / f"pid_owner_{phase}", str(os.getpid()))
handle = asyncio.run(mlg.acquire_mutation_lease_set_async(
    account_scope_id=ACCOUNT, operation_kind="capture",
    regions=[mlg.build_region_child_set("file", cache_by_id=CACHE)],
    jobs_root=JOBS, cache_by_id=CACHE,
))
asyncio.run(mlg.mark_mutation_sent(handle, jobs_root=JOBS))
if phase == "verified":
    asyncio.run(mlg.mark_mutation_verified(handle, "canonical_get", jobs_root=JOBS))
touch(root / f"owner_{phase}_ready", handle.lease_id)
# REAL process death at the durable phase boundary.
os._exit(42)
"""
)


def _kill_owner(tmp_path, phase: str):
    """Launch the owner subprocess, wait for its durable phase marker and
    its real death, then return (process, lease_id)."""

    proc = launch_actor(_OWNER, str(tmp_path), str(REPO), phase)
    assert wait_for_file(tmp_path / f"owner_{phase}_ready", timeout=60)
    lease_id = (tmp_path / f"owner_{phase}_ready").read_text().strip()
    out, err = proc.communicate(timeout=60)
    assert proc.returncode == 42, f"owner did not die at its kill point:\n{out}\n{err}"
    time.sleep(0.05)  # let the OS reap the handle (classification beat)
    return lease_id


def _sweep_flags(env, lease_id: str, *, exclusive: bool = True):
    """Run the ONE shared sweep; assert the dead owner produced a recovery
    plan AND the artifact on disk now carries barrier_required=true.

    ``exclusive=True`` asserts the plan list is EXACTLY ``[lease_id]`` (no
    other unadvanced flagged lease exists); ``False`` asserts membership
    (an earlier flagged lease legitimately re-plans alongside)."""

    sweep = gov.sweep_region_governance(env.jobs_root)
    plan_ids = [p["lease_id"] for p in sweep.mutation_recovery_plans]
    if exclusive:
        assert plan_ids == [lease_id]
    else:
        assert lease_id in plan_ids
    artifact = mlg.mutation_lease_path_for(lease_id, env.jobs_root)
    persisted = mlg.read_mutation_lease_set(artifact)
    assert persisted.barrier_required is True
    return next(p for p in sweep.mutation_recovery_plans if p["lease_id"] == lease_id)


# ---------------------------------------------------------------------------
# Covering refresh with a parked fetch (deterministic cut capture)
# ---------------------------------------------------------------------------

_REFRESH_COVERING = (
    _COMMON
    + """
from stage2_harness import write_result
from workflowy_mcp.coherence import run_full_refresh

touch(root / "pid_refresh", str(os.getpid()))

fs_ops = None
if os.environ.get("STAGE2_SEAM_TOKEN_CLEAR_WHOLESALE"):
    # CF-S05-H13 named fs-ops seam (Stage2-14): the exact-token clearing's
    # unlink AND evidence write both fail through the injected
    # DurableFileOps surface — the wholesale clearing failure with NO
    # module patching.  The flagged artifact is retained with NO
    # artifact-carried evidence, so the durable MANIFEST receipt has to
    # carry the coverage proof alone across the claim turnover.
    from workflowy_mcp.carto_job_governance import (
        DurableFileOps,
        _default_unlink,
        _default_write_fsync,
    )

    def _fail_unlink(path):
        if ".lease.json" in path.name:
            raise RuntimeError("simulated token-clear unlink failure (named seam)")
        return _default_unlink(path)

    def _fail_tmp_write(path, text):
        if ".lease.json" in path.name:
            raise RuntimeError("simulated evidence-write failure (named seam)")
        return _default_write_fsync(path, text)

    fs_ops = DurableFileOps(unlink=_fail_unlink, write_fsync=_fail_tmp_write)

async def fetch():
    assert wait_for_file(root / "r1_go", timeout=120)
    return {"nodes": [dict(n) for n in NODES]}

outcome = asyncio.run(run_full_refresh(
    paths=__import__("workflowy_mcp.coherence.paths", fromlist=["coherence_paths"]).coherence_paths(ACCOUNT, jobs_root=JOBS),
    fetch=fetch, refresh_kind="recovery", settle_seconds=0.0,
    snapshot_dir=str(root / "snapshots"), poll_seconds=0.05,
    fs_ops=fs_ops,
))
write_result(root / "refresh_result.json", {
    "status": outcome.status,
    "epoch_number": outcome.epoch_number,
    "barrier_required_cleared": list(outcome.barrier_required_cleared),
    "barrier_required_clear_failed": outcome.barrier_required_clear_failed,
})
"""
)


# @beacon[
#   id=auto-beacon@test_dead_sent_lease_sweeper_flags_covering_refresh_clears_exact_token-vlpo,
#   role=test_dead_sent_lease_sweeper_flags_covering_refresh_clears_exact_token,
#   slice_labels=mci-harness-tests,
#   kind=ast,
# ]
def test_dead_sent_lease_sweeper_flags_covering_refresh_clears_exact_token(tmp_path):
    """TEST 1 (sent kill): sweep persists barrier_required; the covering
    refresh's cut names the exact token; the mid-flight advance reports
    covered_pending_refresh (no barrier); the publish exact-token-clears;
    the stale advance heals with NO new barrier generation."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_TOPO)
    lease_id = _kill_owner(tmp_path, "sent")
    if os.environ.get("STAGE2_NEUTRALIZE_LIVENESS"):
        # SENSITIVITY-ONLY (never set in the shipped test): simulate the
        # sweep that cannot classify the dead owner — no phase-aware
        # recovery, NO barrier_required persistence (the pre-S05 shape).
        # The flag assertion below then fails (no plan is produced).
        gov.classify_pid_liveness = lambda pid, create_time: "live"
    plan = _sweep_flags(env, lease_id)

    refresh = launch_actor(_REFRESH_COVERING, str(tmp_path), str(REPO))
    try:
        # The covering refresh's persisted cut names the exact token.
        for _ in range(600):
            claim = read_refresh_claim(env.paths)
            if claim is not None and not claim.is_terminal and claim.cut_token is not None:
                break
            time.sleep(0.05)
        else:
            raise AssertionError("covering refresh never became active with a cut")
        assert claim.cut_token.barrier_required_lease_ids == (lease_id,)

        # The advance MID-FLIGHT: in-flight coverage — no barrier, retained.
        summary = asyncio_run(
            mlg.advance_mutation_recovery_plans_async(env.jobs_root, [plan])
        )
        assert summary["plans"][0]["outcome"] == "covered_pending_refresh"
        artifact = mlg.mutation_lease_path_for(lease_id, env.jobs_root)
        assert artifact.exists()
        assert read_manifest(env.paths).dirty_status.generation == 0

        # The publish exact-token-clears the flagged artifact.
        touch(tmp_path / "r1_go")
        result = read_result(tmp_path / "refresh_result.json", timeout=120)
        assert result["status"] == "published"
        assert result["barrier_required_cleared"] == [lease_id]
        assert not artifact.exists()
        manifest = read_manifest(env.paths)
        # The DURABLE RECEIPT names the token; no barrier was ever minted.
        assert manifest.covered_barrier_required_lease_ids == (lease_id,)
        assert manifest.dirty_status.active is False
        assert manifest.dirty_status.generation == 0

        # The stale advance heals with no new barrier generation.
        summary2 = asyncio_run(
            mlg.advance_mutation_recovery_plans_async(env.jobs_root, [plan])
        )
        assert summary2["plans"][0]["outcome"] == "already_healed"
        assert read_manifest(env.paths).dirty_status.generation == 0

        pids = collect_distinct_pids(tmp_path, ["owner_sent", "refresh"])
        assert len(set(pids.values())) == 2
    finally:
        finish_actor(refresh, label="covering refresh")


# ---------------------------------------------------------------------------
# Compat patch (claim rotation)
# ---------------------------------------------------------------------------

_COMPAT_ROTATOR = (
    _COMMON
    + """
from stage2_harness import write_result
from workflowy_mcp.coherence import run_compat_patch
from workflowy_mcp.coherence.paths import coherence_paths

touch(root / "pid_compat", str(os.getpid()))
outcome = asyncio.run(run_compat_patch(
    paths=coherence_paths(ACCOUNT, jobs_root=JOBS),
    patches=[{"id": "file", "name": "rotated-by-compat-patch"}],
    snapshot_dir=str(root / "snapshots"),
))
write_result(root / "compat_result.json", {"status": outcome.status,
                                           "epoch_number": outcome.epoch_number})
"""
)


# @beacon[
#   id=auto-beacon@test_dead_verified_lease_receipt_survives_claim_turnover_exact_cleanup-g6z2,
#   role=test_dead_verified_lease_receipt_survives_claim_turnover_exact_cleanup,
#   slice_labels=mci-harness-tests,
#   kind=ast,
# ]
def test_dead_verified_lease_receipt_survives_claim_turnover_exact_cleanup(tmp_path):
    """TEST 2 (verified kill + turnover): the covering refresh publishes
    with its clearing failed wholesale (CF-S05-H13 seam shape); a REAL
    compat patch rotates the claim; the stale advance cleans as
    cleaned_covered via the DURABLE MANIFEST RECEIPT alone — no new
    barrier, exact cleanup."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_TOPO)
    lease_id = _kill_owner(tmp_path, "verified")
    plan = _sweep_flags(env, lease_id)

    envvars = {"STAGE2_SEAM_TOKEN_CLEAR_WHOLESALE": "1"}
    refresh = launch_actor(_REFRESH_COVERING, str(tmp_path), str(REPO), env=envvars)
    try:
        for _ in range(600):
            claim = read_refresh_claim(env.paths)
            if claim is not None and not claim.is_terminal and claim.cut_token is not None:
                break
            time.sleep(0.05)
        else:
            raise AssertionError("covering refresh never became active with a cut")
        assert claim.cut_token.barrier_required_lease_ids == (lease_id,)
        touch(tmp_path / "r1_go")

        result = read_result(tmp_path / "refresh_result.json", timeout=120)
        assert result["status"] == "published"
        assert result["barrier_required_cleared"] == []
        assert result["barrier_required_clear_failed"] is True
        # The flagged artifact survives with NO artifact-carried evidence.
        artifact = mlg.mutation_lease_path_for(lease_id, env.jobs_root)
        retained = mlg.read_mutation_lease_set(artifact)
        assert retained.barrier_required is True
        assert retained.covered_by_epoch_id is None
        # The DURABLE RECEIPT names the token.
        manifest = read_manifest(env.paths)
        assert manifest.covered_barrier_required_lease_ids == (lease_id,)

        # A REAL compat patch rotates refresh_publication.json.
        compat = launch_actor(_COMPAT_ROTATOR, str(tmp_path), str(REPO))
        try:
            compat_result = read_result(tmp_path / "compat_result.json", timeout=120)
            assert compat_result["status"] == "published"
            claim = read_refresh_claim(env.paths)
            assert claim is not None and claim.refresh_kind == "compat_patch"
        finally:
            finish_actor(compat, label="compat rotator")

        # The stale advance cleans as covered via the MANIFEST RECEIPT
        # alone — surviving the claim turnover; no new barrier generation.
        if os.environ.get("STAGE2_NEUTRALIZE_RECEIPT"):
            # SENSITIVITY-ONLY (never set in the shipped test): simulate the
            # pre-Chain-4 world with NO durable manifest receipt — the stale
            # advance then mints a NEW barrier (outcome cleaned, not
            # cleaned_covered) and the assertions below fail.
            import workflowy_mcp.coherence.barrier as _barrier_mod
            from workflowy_mcp.coherence import manifest_with_updates as _mwu

            _real_read = _barrier_mod.read_manifest

            def _no_receipt(paths, *, required=True):
                manifest = _real_read(paths, required=required)
                if manifest is not None and manifest.covered_barrier_required_lease_ids:
                    manifest = _mwu(manifest, covered_barrier_required_lease_ids=())
                return manifest

            _barrier_mod.read_manifest = _no_receipt
        summary = asyncio_run(
            mlg.advance_mutation_recovery_plans_async(env.jobs_root, [plan])
        )
        assert summary["plans"][0]["outcome"] == "cleaned_covered"
        assert not artifact.exists()
        manifest = read_manifest(env.paths)
        assert manifest.dirty_status.active is False
        assert manifest.dirty_status.generation == 0

        pids = collect_distinct_pids(tmp_path, ["owner_verified", "refresh", "compat"])
        assert len(set(pids.values())) == 3
    finally:
        finish_actor(refresh, label="covering refresh (neutralized clearing)")


# ---------------------------------------------------------------------------
# TEST 3 — T3-02 successor coverage
# ---------------------------------------------------------------------------

_REFRESH_PARKED_MARKED = (
    _COMMON
    + """
from workflowy_mcp.coherence import run_full_refresh
from workflowy_mcp.coherence.paths import coherence_paths

touch(root / "pid_refresh1", str(os.getpid()))

async def fetch():
    with open(root / "fetch-marker", "a", encoding="utf-8") as handle:
        handle.write("x")
    assert wait_for_file(root / "r1_go", timeout=120)
    return {"nodes": [dict(n) for n in NODES]}

outcome = asyncio.run(run_full_refresh(
    paths=coherence_paths(ACCOUNT, jobs_root=JOBS),
    fetch=fetch, refresh_kind="recovery", settle_seconds=0.0,
    snapshot_dir=str(root / "snapshots"), poll_seconds=0.05,
))
from stage2_harness import write_result
write_result(root / "refresh1_result.json", {
    "status": outcome.status,
    "epoch_number": outcome.epoch_number,
    "barrier_required_cleared": list(outcome.barrier_required_cleared),
})
"""
)

_REQUESTER2 = (
    _COMMON
    + """
import asyncio as _asyncio
from stage2_harness import write_result
from workflowy_mcp.coherence import run_full_refresh
from workflowy_mcp.coherence.paths import coherence_paths

touch(root / "pid_requester2", str(os.getpid()))
if os.environ.get("STAGE2_NEUTRALIZE_TOKEN_COVERAGE"):
    # SENSITIVITY-ONLY (never set in the shipped test): simulate the
    # pre-W1 coverage predicate with no exact-token check — this requester
    # DEDUPES onto refresh1 despite its uncovered token, never fetches,
    # and the two-fetch assertion fails.
    import workflowy_mcp.coherence.refresh_authority as ra
    _real_cut_covers = ra._cut_covers
    def _no_token_check(cut, req_hard, req_external, req_lease_ids=()):
        return _real_cut_covers(cut, req_hard, req_external, ())
    ra._cut_covers = _no_token_check
assert wait_for_file(root / "token2_flagged", timeout=120)

_contended = {"done": False}
async def ack_sleep(seconds):
    # The first acquisition-loop POLL sleep (seconds > 0) acknowledges the
    # contended path: this requester observed refresh1's active claim and
    # could NOT join (its motivating token is uncovered by that cut).
    if seconds > 0 and not _contended["done"]:
        _contended["done"] = True
        touch(root / "r2_contending")
    await _asyncio.sleep(seconds)

async def fetch():
    with open(root / "fetch-marker", "a", encoding="utf-8") as handle:
        handle.write("x")
    return {"nodes": [dict(n) for n in NODES]}

outcome = asyncio.run(run_full_refresh(
    paths=coherence_paths(ACCOUNT, jobs_root=JOBS),
    fetch=fetch, refresh_kind="recovery", settle_seconds=0.0,
    snapshot_dir=str(root / "snapshots"), sleep=ack_sleep, poll_seconds=0.05,
    max_wait_seconds=120,
))
write_result(root / "requester2_result.json", {
    "status": outcome.status,
    "epoch_number": outcome.epoch_number,
    "barrier_required_cleared": list(outcome.barrier_required_cleared),
    "successor_refresh_performed": outcome.successor_refresh_performed,
})
"""
)


_T3_OWNER1 = (
    _COMMON
    + """
touch(root / "pid_owner1", str(os.getpid()))
handle = asyncio.run(mlg.acquire_mutation_lease_set_async(
    account_scope_id=ACCOUNT, operation_kind="capture",
    regions=[mlg.build_region_child_set("file", cache_by_id=CACHE)],
    jobs_root=JOBS, cache_by_id=CACHE,
))
asyncio.run(mlg.mark_mutation_sent(handle, jobs_root=JOBS))
touch(root / "owner1_ready", handle.lease_id)
os._exit(42)
"""
)

_T3_OWNER2 = (
    _COMMON
    + """
touch(root / "pid_owner2", str(os.getpid()))
handle = asyncio.run(mlg.acquire_mutation_lease_set_async(
    account_scope_id=ACCOUNT, operation_kind="capture",
    regions=[mlg.build_region_child_set("other", cache_by_id=CACHE)],
    jobs_root=JOBS, cache_by_id=CACHE,
))
asyncio.run(mlg.mark_mutation_sent(handle, jobs_root=JOBS))
asyncio.run(mlg.mark_mutation_verified(handle, "canonical_get", jobs_root=JOBS))
touch(root / "owner2_ready", handle.lease_id)
assert wait_for_file(root / "owner2_die", timeout=180)
os._exit(42)
"""
)


# @beacon[
#   id=auto-beacon@test_successor_refresh_for_uncovered_barrier_required_token-g22e,
#   role=test_successor_refresh_for_uncovered_barrier_required_token,
#   slice_labels=mci-harness-tests,
#   kind=ast,
# ]
def test_successor_refresh_for_uncovered_barrier_required_token(tmp_path):
    """TEST 3 (T3-02): a requester whose motivating LIVE barrier_required
    token is NOT in the active refresh's cut never dedupes — it waits, then
    acquires ONE serialized successor (two real fetches); the successor's
    cut clears the newer token.

    Sequencing note (the A2 rule shapes this composition): a sweep-produced
    recovery plan refuses any NEW mutation-lease acquisition, so owner2
    must acquire and phase-advance BEFORE token1 is flagged, then die on
    signal AFTER refresh1's cut — both owners hold DISJOINT regions so
    owner1's acquisition never conflicts with owner2's live lease."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_TOPO)

    # owner2 acquires FIRST (clean sweep, disjoint region child_set(other)),
    # advances to verified, and parks alive until signalled.
    owner2 = launch_actor(_T3_OWNER2, str(tmp_path), str(REPO))
    assert wait_for_file(tmp_path / "owner2_ready", timeout=60)
    lease2 = (tmp_path / "owner2_ready").read_text().strip()

    # owner1 (child_set(file)) acquires cleanly against owner2's live
    # disjoint lease, marks sent, and dies for real.
    owner1 = launch_actor(_T3_OWNER1, str(tmp_path), str(REPO))
    assert wait_for_file(tmp_path / "owner1_ready", timeout=60)
    lease1 = (tmp_path / "owner1_ready").read_text().strip()
    out1, err1 = owner1.communicate(timeout=60)
    assert owner1.returncode == 42, f"owner1 did not die at its kill point:\n{err1}"
    time.sleep(0.05)  # let the OS reap the handle (classification beat)

    # token1 flagged; owner2's LIVE lease is untouched by the sweep.
    plan1 = _sweep_flags(env, lease1)  # noqa: F841 — the plan exists; refresh covers instead

    refresh1 = launch_actor(_REFRESH_PARKED_MARKED, str(tmp_path), str(REPO))
    try:
        # refresh1's persisted cut names token1 only.
        for _ in range(600):
            claim = read_refresh_claim(env.paths)
            if claim is not None and not claim.is_terminal and claim.cut_token is not None:
                break
            time.sleep(0.05)
        else:
            raise AssertionError("refresh1 never became active with a cut")
        assert claim.cut_token.barrier_required_lease_ids == (lease1,)

        # owner2 now dies for real AFTER refresh1's cut (verified phase).
        touch(tmp_path / "owner2_die")
        out2, err2 = owner2.communicate(timeout=60)
        assert owner2.returncode == 42, f"owner2 did not die at its kill point:\n{err2}"
        time.sleep(0.05)  # let the OS reap the handle (classification beat)
        _sweep_flags(env, lease2, exclusive=False)
        touch(tmp_path / "token2_flagged")

        # requester2 cannot join (its motivating token is uncovered).
        requester2 = launch_actor(_REQUESTER2, str(tmp_path), str(REPO))
        try:
            assert wait_for_file(tmp_path / "r2_contending", timeout=120)
            # refresh1 publishes first; its cut clears token1 only.
            touch(tmp_path / "r1_go")
            result1 = read_result(tmp_path / "refresh1_result.json", timeout=120)
            assert result1["status"] == "published"
            assert result1["epoch_number"] == 1
            assert result1["barrier_required_cleared"] == [lease1]
            # token2 survives refresh1 (it postdated that cut).
            artifact2 = mlg.mutation_lease_path_for(lease2, env.jobs_root)
            assert artifact2.exists()

            # requester2 acquires as the SUCCESSOR and clears token2.
            result2 = read_result(tmp_path / "requester2_result.json", timeout=180)
            assert result2["status"] == "published"
            assert result2["epoch_number"] == 2
            assert result2["barrier_required_cleared"] == [lease2]
            assert result2["successor_refresh_performed"] is True
            assert not artifact2.exists()

            # Exactly TWO real fetches (never deduped onto refresh1).
            assert (tmp_path / "fetch-marker").read_text(encoding="utf-8") == "xx"
            assert read_manifest(env.paths).epoch_number == 2
            assert read_manifest(env.paths).dirty_status.generation == 0

            pids = collect_distinct_pids(
                tmp_path, ["owner1", "owner2", "refresh1", "requester2"]
            )
            assert len(set(pids.values())) == 4
        finally:
            finish_actor(requester2, label="requester2 (successor)")
    finally:
        finish_actor(refresh1, label="refresh1 (covering)")


def asyncio_run(coro):
    import asyncio

    return asyncio.run(coro)
