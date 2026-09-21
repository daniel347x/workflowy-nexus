"""Stage2-14 (Locked Work Order §6.14) — the NAMED epoch→token-clear fault
seam (CF-S05-H13) exercised end-to-end on real processes.

The seam: ``refresh_authority._own_full_refresh`` step 7c threads the
injected ``DurableFileOps`` surface into the exact-token clearing
(``clear_covered_barrier_required_tokens``) — the clearing's
lease-artifact unlink and its covered-by evidence write now ride the SAME
fs-ops injection surface as the durable ``publish_epoch`` itself.  A fault
or kill test therefore names the seam (``lease_unlink`` /
``lease_temp_write``) instead of broadly patching the refresh or lease
modules inside a subprocess — which is how Stage2-04's wholesale-clearing
case ran before this task.

REAL OS processes on one jobs/coherence root, deterministic rendezvous
(sentinel files / result payloads, never probability sleeps):

  TEST 1 (wholesale clearing failure — the Stage2-04 shape, via the named
  seam): the covering refresh publishes E1 while the seam fails BOTH the
  token unlink AND the evidence write (inline DurableFileOps — no module
  patching anywhere); the flagged artifact is retained with NO
  artifact-carried evidence; the durable MANIFEST receipt
  (``covered_barrier_required_lease_ids``) carries the coverage proof; a
  stale recovery advance then cleans as ``cleaned_covered`` with NO new
  barrier generation.

  TEST 2 (unlink failure with surviving evidence write — the F1 evidence
  shape, via the named ``lease_unlink`` fault point): the unlink trips,
  the evidence write succeeds, and the retained artifact carries
  ``covered_by_epoch_id``; a stale advance cleans via the ARTIFACT-carried
  evidence.

  TEST 3 (process death AT the seam — ``lease_unlink`` exit point): the
  refresh owner dies for real (``os._exit``) between the durable
  publish_epoch and the token clearing; the epoch is wholly published
  (never a half epoch), the claim stays active with a dead owner, and a
  REAL successor refresh recovers the dead owner (manifest names the
  target epoch → completed classification), publishes E2, and clears the
  still-flagged token through its own cut.

Every actor logs its real PID; the parent asserts pairwise distinctness.
"""

from __future__ import annotations

import os

from mutation_lease_harness import (
    ACCOUNT_A,
    dead_identity,
    make_lease_env,
    node,
)
from stage2_harness import (
    REPO,
    collect_distinct_pids,
    finish_actor,
    launch_actor,
    read_result,
    touch,
)

from workflowy_mcp import carto_job_governance as gov
from workflowy_mcp import mutation_lease_governance as mlg
from workflowy_mcp.coherence.schema import read_manifest, read_refresh_claim

_TOPO = [
    node("vault"),
    node("repo", "vault"),
    node("file", "repo"),
]

_CACHE_LITERAL = """{
    "vault": {"id": "vault"},
    "repo": {"id": "repo", "parent_id": "vault"},
    "file": {"id": "file", "parent_id": "repo"},
}"""

_NODES_LITERAL = """[
    {"id": "vault", "name": "vault", "note": "", "parent_id": None, "priority": 0},
    {"id": "repo", "name": "repo", "note": "", "parent_id": "vault", "priority": 0},
    {"id": "file", "name": "file", "note": "", "parent_id": "repo", "priority": 0},
]"""

_COMMON = (
    "import asyncio, os, sys\n"
    "sys.path.insert(0, sys.argv[2] + '/tests')\n"
    "from pathlib import Path\n"
    "from coherence_harness import touch, wait_for_file\n"
    "from stage2_harness import write_result\n"
    "from workflowy_mcp.coherence import run_full_refresh\n"
    "from workflowy_mcp.coherence.paths import coherence_paths\n"
    "root = Path(sys.argv[1])\n"
    "JOBS = str(root / 'cartographer_jobs')\n"
    "ACCOUNT = 'a' * 32\n"
    f"NODES = {_NODES_LITERAL}\n"
)


def _plant_flagged_lease(env) -> str:
    """Plant one dead-owner lease already flagged barrier_required (the
    covered token the refresh must clear through the named seam)."""

    identity = dead_identity()
    lease = mlg.build_mutation_lease_set(
        account_scope_id=env.account,
        operation_kind="capture",
        regions=[
            mlg.build_region_child_set(
                "file",
                cache_by_id={
                    "vault": {"id": "vault"},
                    "repo": {"id": "repo", "parent_id": "vault"},
                    "file": {"id": "file", "parent_id": "repo"},
                },
            )
        ],
        owner_pid=identity.pid,
        owner_pid_create_time=identity.create_time,
        owner_start_ticks=identity.start_ticks,
        owner_boot_id=identity.boot_id,
    )
    flagged = lease.with_updates(barrier_required=True)
    mlg.write_mutation_lease_set(flagged, env.jobs_root)
    return flagged.lease_id


# ---------------------------------------------------------------------------
# Refresh actors (one per fault shape)
# ---------------------------------------------------------------------------

# TEST 1 actor: inline DurableFileOps failing BOTH the token unlink AND
# the evidence write — the wholesale clearing failure with NO
# module patching (the CF-S05-H13 seam's exact purpose).
_REFRESH_WHOLESALE = (
    _COMMON
    + """
from workflowy_mcp.carto_job_governance import (
    DurableFileOps,
    _default_unlink,
    _default_write_fsync,
)

touch(root / "pid_refresh", str(os.getpid()))


def _fail_unlink(path):
    if ".lease.json" in path.name:
        raise RuntimeError("simulated token-clear unlink failure (named seam)")
    return _default_unlink(path)


def _fail_tmp_write(path, text):
    if ".lease.json" in path.name:
        raise RuntimeError("simulated evidence-write failure (named seam)")
    return _default_write_fsync(path, text)


ops = DurableFileOps(unlink=_fail_unlink, write_fsync=_fail_tmp_write)

async def fetch():
    return {"nodes": [dict(n) for n in NODES]}

outcome = asyncio.run(run_full_refresh(
    paths=coherence_paths(ACCOUNT, jobs_root=JOBS),
    fetch=fetch, refresh_kind="recovery", settle_seconds=0.0,
    snapshot_dir=str(root / "snapshots"), poll_seconds=0.05,
    fs_ops=ops,
))
write_result(root / "refresh_result.json", {
    "status": outcome.status,
    "epoch_number": outcome.epoch_number,
    "epoch_id": outcome.epoch_id,
    "barrier_required_cleared": list(outcome.barrier_required_cleared),
    "barrier_required_clear_failed": outcome.barrier_required_clear_failed,
})
"""
)

# TEST 2 actor: the named ``lease_unlink`` fault point (harness
# s02_fault_ops) — the unlink trips, the evidence write succeeds.
_REFRESH_UNLINK_FAULT = (
    _COMMON
    + """
from coherence_harness import s02_fault_ops

touch(root / "pid_refresh", str(os.getpid()))

async def fetch():
    return {"nodes": [dict(n) for n in NODES]}

outcome = asyncio.run(run_full_refresh(
    paths=coherence_paths(ACCOUNT, jobs_root=JOBS),
    fetch=fetch, refresh_kind="recovery", settle_seconds=0.0,
    snapshot_dir=str(root / "snapshots"), poll_seconds=0.05,
    fs_ops=s02_fault_ops("lease_unlink"),
))
write_result(root / "refresh_result.json", {
    "status": outcome.status,
    "epoch_number": outcome.epoch_number,
    "epoch_id": outcome.epoch_id,
    "barrier_required_cleared": list(outcome.barrier_required_cleared),
    "barrier_required_clear_failed": outcome.barrier_required_clear_failed,
})
"""
)

# TEST 3 actors: the named ``lease_unlink`` EXIT point (process death at
# the seam), then a fault-free successor.
_REFRESH_EXIT_AT_SEAM = (
    _COMMON
    + """
from coherence_harness import s02_exit_ops

touch(root / "pid_refresh1", str(os.getpid()))

async def fetch():
    return {"nodes": [dict(n) for n in NODES]}

outcome = asyncio.run(run_full_refresh(
    paths=coherence_paths(ACCOUNT, jobs_root=JOBS),
    fetch=fetch, refresh_kind="recovery", settle_seconds=0.0,
    snapshot_dir=str(root / "snapshots"), poll_seconds=0.05,
    fs_ops=s02_exit_ops("lease_unlink", exit_code=42),
))
# Never reached — the exit fires at the token unlink.
"""
)

_REFRESH_SUCCESSOR = (
    _COMMON
    + """
touch(root / "pid_refresh2", str(os.getpid()))

async def fetch():
    return {"nodes": [dict(n) for n in NODES]}

outcome = asyncio.run(run_full_refresh(
    paths=coherence_paths(ACCOUNT, jobs_root=JOBS),
    fetch=fetch, refresh_kind="recovery", settle_seconds=0.0,
    snapshot_dir=str(root / "snapshots"), poll_seconds=0.05,
))
write_result(root / "refresh2_result.json", {
    "status": outcome.status,
    "epoch_number": outcome.epoch_number,
    "barrier_required_cleared": list(outcome.barrier_required_cleared),
    "barrier_required_clear_failed": outcome.barrier_required_clear_failed,
    "successor_refresh_performed": outcome.successor_refresh_performed,
})
"""
)


def _latest_plan(env, lease_id: str) -> dict:
    sweep = gov.sweep_region_governance(env.jobs_root)
    plans = [p for p in sweep.mutation_recovery_plans if p["lease_id"] == lease_id]
    assert len(plans) == 1
    return plans[0]


def _advance(env, plan) -> dict:
    import asyncio

    return asyncio.run(mlg.advance_mutation_recovery_plans_async(env.jobs_root, [plan]))


# ---------------------------------------------------------------------------
# TEST 1 — wholesale clearing failure via the named seam (no module patch)
# ---------------------------------------------------------------------------


def test_named_seam_wholesale_clearing_failure_manifest_receipt_carries(tmp_path):
    """The covering refresh publishes E1 while the seam fails the token
    unlink AND the evidence write; the retained artifact has NO
    artifact-carried evidence; the DURABLE MANIFEST RECEIPT carries the
    coverage proof; the stale advance cleans as cleaned_covered with no
    new barrier generation."""
    touch(tmp_path / "pid_parent", str(os.getpid()))
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_TOPO)
    lease_id = _plant_flagged_lease(env)

    refresh = launch_actor(_REFRESH_WHOLESALE, str(tmp_path), str(REPO))
    try:
        result = read_result(tmp_path / "refresh_result.json", timeout=120)
        assert result["status"] == "published"
        assert result["epoch_number"] == 1
        assert result["barrier_required_cleared"] == []
        assert result["barrier_required_clear_failed"] is True

        # The flagged artifact survives, flagged, with NO artifact-carried
        # evidence (the evidence write failed at the same named seam).
        artifact = mlg.mutation_lease_path_for(lease_id, env.jobs_root)
        retained = mlg.read_mutation_lease_set(artifact)
        assert retained.barrier_required is True
        assert retained.covered_by_epoch_id is None

        # The DURABLE MANIFEST RECEIPT names the covered token.
        manifest = read_manifest(env.paths)
        assert manifest.covered_barrier_required_lease_ids == (lease_id,)

        # The stale advance cleans as covered via the receipt — no new
        # barrier generation, exact-token cleanup.
        summary = _advance(env, _latest_plan(env, lease_id))
        assert summary["plans"][0]["outcome"] == "cleaned_covered"
        assert not artifact.exists()
        manifest = read_manifest(env.paths)
        assert manifest.dirty_status.active is False
        assert manifest.dirty_status.generation == 0

        pids = collect_distinct_pids(tmp_path, ["parent", "refresh"])
        assert len(set(pids.values())) == 2
    finally:
        finish_actor(refresh, label="refresh (wholesale seam failure)")


# ---------------------------------------------------------------------------
# TEST 2 — unlink failure with surviving evidence write (named lease_unlink)
# ---------------------------------------------------------------------------


def test_named_seam_unlink_fault_artifact_evidence_carries(tmp_path):
    """The named ``lease_unlink`` fault trips the unlink while the evidence
    write succeeds; the retained artifact carries covered_by_epoch_id; the
    stale advance cleans via the ARTIFACT-carried evidence with no new
    barrier generation."""
    touch(tmp_path / "pid_parent", str(os.getpid()))
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_TOPO)
    lease_id = _plant_flagged_lease(env)

    refresh = launch_actor(_REFRESH_UNLINK_FAULT, str(tmp_path), str(REPO))
    try:
        result = read_result(tmp_path / "refresh_result.json", timeout=120)
        assert result["status"] == "published"
        assert result["barrier_required_cleared"] == []
        assert result["barrier_required_clear_failed"] is True

        artifact = mlg.mutation_lease_path_for(lease_id, env.jobs_root)
        retained = mlg.read_mutation_lease_set(artifact)
        assert retained.barrier_required is True
        # F1 evidence: the covering epoch id is recorded on the artifact.
        assert retained.covered_by_epoch_id == result["epoch_id"]
        assert retained.covered_at is not None

        summary = _advance(env, _latest_plan(env, lease_id))
        assert summary["plans"][0]["outcome"] == "cleaned_covered"
        assert not artifact.exists()
        assert read_manifest(env.paths).dirty_status.generation == 0

        pids = collect_distinct_pids(tmp_path, ["parent", "refresh"])
        assert len(set(pids.values())) == 2
    finally:
        finish_actor(refresh, label="refresh (lease_unlink fault)")


# ---------------------------------------------------------------------------
# TEST 3 — process death AT the named seam; real successor recovery
# ---------------------------------------------------------------------------


# @beacon[
#   id=auto-beacon@test_named_seam_process_death_between_publish_and_clear_successor_recovers-jkzk,
#   role=test_named_seam_process_death_between_publish_and_clear_successor_recovers,
#   slice_labels=mci-harness-tests,
#   kind=ast,
# ]
def test_named_seam_process_death_between_publish_and_clear_successor_recovers(tmp_path):
    """The refresh owner dies for real at the named ``lease_unlink`` exit
    point — AFTER the durable publish_epoch, BEFORE the token clearing.
    The epoch is wholly published; the claim stays active with a dead
    owner; a real successor refresh recovers it (manifest names the target
    epoch), publishes E2, and clears the still-flagged token."""
    touch(tmp_path / "pid_parent", str(os.getpid()))
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_TOPO)
    lease_id = _plant_flagged_lease(env)

    refresh1 = launch_actor(_REFRESH_EXIT_AT_SEAM, str(tmp_path), str(REPO))
    out, err = refresh1.communicate(timeout=120)
    assert refresh1.returncode == 42, (
        f"refresh1 did not die at the named seam:\n{out}\n{err}"
    )

    # The epoch is wholly published (never a half epoch) even though the
    # owner died before the token clearing ran.
    manifest = read_manifest(env.paths)
    assert manifest.epoch_number == 1
    assert manifest.covered_barrier_required_lease_ids == (lease_id,)
    # The claim is still ACTIVE with the dead owner (non-terminal).
    claim = read_refresh_claim(env.paths)
    assert claim is not None and not claim.is_terminal
    # The flagged token was never cleared.
    artifact = mlg.mutation_lease_path_for(lease_id, env.jobs_root)
    assert artifact.exists()

    refresh2 = launch_actor(_REFRESH_SUCCESSOR, str(tmp_path), str(REPO))
    try:
        result2 = read_result(tmp_path / "refresh2_result.json", timeout=180)
        assert result2["status"] == "published"
        assert result2["epoch_number"] == 2
        assert result2["barrier_required_cleared"] == [lease_id]
        assert result2["barrier_required_clear_failed"] is False
        assert result2["successor_refresh_performed"] is True
        assert not artifact.exists()
        assert read_manifest(env.paths).dirty_status.generation == 0

        pids = collect_distinct_pids(tmp_path, ["parent", "refresh1", "refresh2"])
        assert len(set(pids.values())) == 3
    finally:
        finish_actor(refresh2, label="successor refresh")
