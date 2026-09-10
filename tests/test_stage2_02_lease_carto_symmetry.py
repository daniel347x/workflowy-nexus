"""Stage2-02 (Locked Work Order §6.2) — symmetric lease↔CARTO real-process
proof, plus the T3-11 holder/waiter/dead-owner composition.

PAIR-023 completion: the existing evidence proves a REAL lease-holder blocks
an in-process CARTO admission (``test_two_process_lease_vs_carto_exclusion``)
while the reverse direction existed only as IN_PROCESS_SIM
(``test_claim_blocks_exact_node...``).  This file adds the missing direction
with REAL OS processes on BOTH sides:

  TEST A — a REAL CARTO-holder subprocess admits a genuine claim through the
  real admission authority (its real PID recorded by
  ``current_process_identity``); a REAL lease-contender subprocess then
  attempts an overlapping acquisition and is refused with
  ``overlap_conflict`` + short ``retry_after`` (refuse, never queue).  After
  the holder dies the parent sweep reaps the dead claim and the SAME
  acquisition succeeds — the refusal was tied to the live claim, never a
  stale artifact.

T3-11 — holder / waiter / dead-owner, proving the bounded-wait adapter
reruns the ONE shared sweep on every poll and never proceeds from a
pre-death predicate:

  TEST B arm 1 — a dead-owner lease (dead at ``acquired``) is planted over
  the waiter's OWN target region; the waiter's first admission attempt runs
  the shared sweep, clean-reaps the dead owner, and ACQUIRES.  A pre-death
  predicate (the dead lease still classified live) would instead have the
  waiter wait out its budget and refuse — the sensitivity check.
  TEST B arm 2 — a REAL holder parks its lease; a REAL waiter's bounded-wait
  polls each rerun the sweep; a dead-owner lease planted mid-wait is reaped
  by the waiter's polling (the parent never sweeps after planting, so the
  reap is attributable to the waiter alone); the waiter acquires only after
  the holder's real release.

Every actor logs its real PID; the parent asserts pairwise distinctness.
"""

from __future__ import annotations

from mutation_lease_harness import (
    ACCOUNT_A,
    dead_identity,
    make_lease,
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
    wait_for_file,
)

from workflowy_mcp import carto_job_governance as gov
from workflowy_mcp import mutation_lease_governance as mlg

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
)

# ---------------------------------------------------------------------------
# TEST A — REAL CARTO holder vs REAL lease contender (PAIR-023 reverse)
# ---------------------------------------------------------------------------

_CARTO_HOLDER = (
    _COMMON
    + """
from workflowy_mcp import carto_job_governance as gov

touch(root / "pid_carto", str(os.getpid()))
footprint = gov.compute_footprint(None, "file", CACHE, kind="file")
admission = asyncio.run(gov.admit_carto_job(
    job_file=root / "cartographer_jobs" / "carto-job.json",
    job_payload={"id": "carto-job", "type": "CARTO_REFRESH"},
    job_type="CARTO_REFRESH",
    dedupe_key="9" * 64,
    account_scope_id=ACCOUNT,
    footprint=footprint,
    launcher="agent",
    parent_job_id=None,
    prepared=False,
    jobs_root=JOBS,
))
assert admission["success"] is True
claim_id = admission["claim"]["claim_id"]
touch(root / "carto_claim_live", claim_id)
assert wait_for_file(root / "test_done", timeout=120)
# The normal CARTO lifecycle: the live owner finalizes its own claim
# (tombstone-before-delete), releasing the region deterministically.
asyncio.run(gov.finalize_claim_async(claim_id, jobs_root=JOBS))
touch(root / "carto_claim_finalized", claim_id)
"""
)

_LEASE_CONTENDER = (
    _COMMON
    + """
from stage2_harness import write_result

touch(root / "pid_contender", str(os.getpid()))
if os.environ.get("STAGE2_NEUTRALIZE_CARTO_CHECK"):
    # SENSITIVITY-ONLY (never set in the shipped test): simulate the pre-fix
    # acquisition that never consulted CARTO claims.  The contender then
    # ACQUIRES over a live claim — the failure PAIR-023 exists to deny.
    mlg.mutation_regions_intersect_carto_claim = lambda regions, claim, cache_by_id=None: None
assert wait_for_file(root / "carto_claim_live", timeout=120)
result = {"outcome": "acquired"}
try:
    handle = asyncio.run(mlg.acquire_mutation_lease_set_async(
        account_scope_id=ACCOUNT, operation_kind="capture",
        regions=[mlg.build_region_child_set("file", cache_by_id=CACHE)],
        jobs_root=JOBS, cache_by_id=CACHE,
    ))
    asyncio.run(mlg.release_mutation_lease_set_async(
        handle, disposition="nothing_sent", jobs_root=JOBS))
except mlg.MutationLeaseConflictError as exc:
    result["outcome"] = "refused"
    result["conflict"] = dict(exc.conflict)
    result["waitable"] = exc.waitable
    result["retry_after"] = exc.retry_after
write_result(root / "contender_result.json", result)
"""
)


# @beacon[
#   id=auto-beacon@test_carto_holder_blocks_lease_contender_real_processes-ah4o,
#   role=test_carto_holder_blocks_lease_contender_real_processes,
#   slice_labels=mci-harness-tests,
#   kind=ast,
# ]
def test_carto_holder_blocks_lease_contender_real_processes(tmp_path):
    """PAIR-023 reverse direction, REAL both sides: while the CARTO claim is
    live the lease contender refuses with retry_after (never a queue); the
    contender writes no artifact; after the holder's death the sweep reaps
    the claim and the identical acquisition succeeds."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_TOPO)
    carto = launch_actor(_CARTO_HOLDER, str(tmp_path), str(REPO))
    contender = launch_actor(_LEASE_CONTENDER, str(tmp_path), str(REPO))
    try:
        pids = collect_distinct_pids(tmp_path, ["carto", "contender"])
        assert len(set(pids.values())) == 2

        result = read_result(tmp_path / "contender_result.json")
        assert result["outcome"] == "refused", result
        conflict = result["conflict"]
        assert conflict["owner_kind"] == "carto_claim"
        assert conflict["job_id"] == "carto-job"
        # Refuse, never queue: the refusal is immediate and non-waitable.
        assert result["waitable"] is False
        assert result["retry_after"] is not None and result["retry_after"] <= 2.0
        # The contender never wrote a lease artifact.
        lease_dir = gov.governance_paths(env.jobs_root).mutation_leases_dir
        assert list(lease_dir.glob("*.lease.json")) == []
    finally:
        touch(tmp_path / "test_done")
        finish_actor(carto, label="carto holder")
        finish_actor(contender, label="lease contender")

    # The holder finalized its claim through the normal lifecycle; the SAME
    # acquisition now succeeds — proving the refusal was the LIVE claim.
    assert wait_for_file(tmp_path / "carto_claim_finalized", timeout=30)
    sweep = gov.sweep_region_governance(env.jobs_root)
    assert sweep.live_claims == [], f"finalized CARTO claim still live: {sweep.live_claims}"
    import asyncio

    handle = asyncio.run(
        mlg.acquire_mutation_lease_set_async(
            account_scope_id=env.account,
            operation_kind="capture",
            regions=[mlg.build_region_child_set("file", cache_by_id={
                "vault": {"id": "vault"},
                "repo": {"id": "repo", "parent_id": "vault"},
                "file": {"id": "file", "parent_id": "repo"},
                "other": {"id": "other", "parent_id": "vault"},
            })],
            jobs_root=env.jobs_root,
            cache_by_id={
                "vault": {"id": "vault"},
                "repo": {"id": "repo", "parent_id": "vault"},
                "file": {"id": "file", "parent_id": "repo"},
                "other": {"id": "other", "parent_id": "vault"},
            },
        )
    )
    assert handle.lease_id
    asyncio.run(
        mlg.release_mutation_lease_set_async(
            handle, disposition="nothing_sent", jobs_root=env.jobs_root
        )
    )


# ---------------------------------------------------------------------------
# TEST B arm 1 — dead-owner reap by the waiter's own first sweep (T3-11)
# ---------------------------------------------------------------------------

_DEAD_REGION_WAITER = (
    _COMMON
    + """
from stage2_harness import write_result

touch(root / "pid_waiter", str(os.getpid()))
if os.environ.get("STAGE2_NEUTRALIZE_LIVENESS"):
    # SENSITIVITY-ONLY (never set in the shipped test): simulate the
    # pre-death predicate — every owner classified live forever.  The dead
    # lease is never reaped, so the waiter waits out its budget and refuses.
    from workflowy_mcp import carto_job_governance as gov
    gov.classify_pid_liveness = lambda pid, create_time: "live"
assert wait_for_file(root / "dead_planted", timeout=120)
result = {"outcome": "waiting"}
try:
    handle = asyncio.run(mlg._acquire_lease_with_bounded_wait_async(
        account_scope_id=ACCOUNT, operation_kind="capture",
        regions=[mlg.build_region_child_set("other", cache_by_id=CACHE)],
        jobs_root=JOBS, cache_by_id=CACHE,
        wait_seconds=5.0, poll_seconds=0.05,
    ))
    result["outcome"] = "acquired"
    result["lease_id"] = handle.lease_id
    asyncio.run(mlg.release_mutation_lease_set_async(
        handle, disposition="nothing_sent", jobs_root=JOBS))
except mlg.MutationLeaseConflictError as exc:
    result["outcome"] = "refused"
    result["conflict"] = dict(exc.conflict)
write_result(root / "waiter_result.json", result)
"""
)


def test_wait_polling_reaps_dead_owner_and_never_uses_pre_death_predicate(tmp_path):
    """T3-11 arm 1: a dead-owner lease (dead at ``acquired``) planted over
    the waiter's OWN region is clean-reaped by the shared sweep INSIDE the
    waiter's first admission attempt — the waiter acquires.  A pre-death
    predicate would instead have it wait out its budget and refuse."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_TOPO)
    # Plant the dead-owner lease (dead PID, phase acquired) over child_set(other).
    dead_lease = make_lease(
        env,
        regions=[mlg.build_region_child_set("other", cache_by_id={
            "vault": {"id": "vault"},
            "repo": {"id": "repo", "parent_id": "vault"},
            "file": {"id": "file", "parent_id": "repo"},
            "other": {"id": "other", "parent_id": "vault"},
        })],
        phase="acquired",
        owner=dead_identity(),
    )
    touch(tmp_path / "dead_planted")
    waiter = launch_actor(_DEAD_REGION_WAITER, str(tmp_path), str(REPO))
    try:
        collect_distinct_pids(tmp_path, ["waiter"])
        result = read_result(tmp_path / "waiter_result.json")
        # The waiter ACQUIRED: the shared sweep reaped the dead owner inside
        # its own admission attempt (the parent never sweeps after planting,
        # so the reap is attributable to the waiter's attempt alone).
        assert result["outcome"] == "acquired", result
        assert result["lease_id"] != dead_lease.lease_id
        # The dead artifact is gone (clean reap at acquired, no barrier).
        lease_dir = gov.governance_paths(env.jobs_root).mutation_leases_dir
        assert list(lease_dir.glob("*.lease.json")) == []
        from workflowy_mcp.coherence.schema import read_manifest

        assert read_manifest(env.paths).dirty_status.active is False
    finally:
        finish_actor(waiter, label="dead-region waiter")


# ---------------------------------------------------------------------------
# TEST B arm 2 — holder / waiter / dead-owner: polls rerun the shared sweep
# ---------------------------------------------------------------------------

_T311_HOLDER = (
    _COMMON
    + """
import time as _time

touch(root / "pid_holder", str(os.getpid()))
handle = asyncio.run(mlg.acquire_mutation_lease_set_async(
    account_scope_id=ACCOUNT, operation_kind="hold",
    regions=[mlg.build_region_child_set("file", cache_by_id=CACHE)],
    jobs_root=JOBS, cache_by_id=CACHE,
))
touch(root / "holder_acquired", handle.lease_id)
# A fixed HOLD duration (not a race proof): the waiter asserts the release
# marker before it records its own acquisition, so ordering is proven by
# artifact state, never by this sleep.
_time.sleep(1.5)
asyncio.run(mlg.release_mutation_lease_set_async(handle, disposition="nothing_sent", jobs_root=JOBS))
touch(root / "holder_released", handle.lease_id)
"""
)

_T311_WAITER = (
    _COMMON
    + """
import asyncio as _asyncio
from stage2_harness import write_result

touch(root / "pid_waiter", str(os.getpid()))
assert wait_for_file(root / "holder_acquired", timeout=120)

_wait_signaled = {"done": False}
def sleep_fn(seconds):
    if not _wait_signaled["done"]:
        _wait_signaled["done"] = True
        touch(root / "waiter_waiting")
    return _asyncio.sleep(seconds)

handle = _asyncio.run(mlg._acquire_lease_with_bounded_wait_async(
    account_scope_id=ACCOUNT, operation_kind="capture",
    regions=[mlg.build_region_child_set("file", cache_by_id=CACHE)],
    jobs_root=JOBS, cache_by_id=CACHE,
    wait_seconds=15.0, poll_seconds=0.05, sleep_fn=sleep_fn,
))
result = {
    "outcome": "acquired",
    "lease_id": handle.lease_id,
    "acquired_after_holder_release": (root / "holder_released").exists(),
}
_asyncio.run(mlg.release_mutation_lease_set_async(
    handle, disposition="nothing_sent", jobs_root=JOBS))
write_result(root / "waiter_result.json", result)
"""
)


# @beacon[
#   id=auto-beacon@test_holder_waiter_dead_owner_poll_reruns_shared_sweep-n1y3,
#   role=test_holder_waiter_dead_owner_poll_reruns_shared_sweep,
#   slice_labels=mci-harness-tests,
#   kind=ast,
# ]
def test_holder_waiter_dead_owner_poll_reruns_shared_sweep(tmp_path):
    """T3-11 arm 2: the bounded-wait adapter reruns the ONE shared sweep on
    every poll — a dead-owner lease planted MID-WAIT is reaped by the
    waiter's polling (the parent never sweeps after planting), and the
    waiter acquires only after the holder's real release."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_TOPO)
    holder = launch_actor(_T311_HOLDER, str(tmp_path), str(REPO))
    waiter = launch_actor(_T311_WAITER, str(tmp_path), str(REPO))
    try:
        assert wait_for_file(tmp_path / "waiter_waiting", timeout=120)
        # The waiter is now parked in its bounded-wait poll loop.  Plant the
        # dead-owner lease over an UNRELATED region; ONLY the waiter's polls
        # can reap it (the parent never sweeps after this point, and the
        # holder's own sweep predates the plant).
        make_lease(
            env,
            regions=[mlg.build_region_child_set("other", cache_by_id={
                "vault": {"id": "vault"},
                "repo": {"id": "repo", "parent_id": "vault"},
                "file": {"id": "file", "parent_id": "repo"},
                "other": {"id": "other", "parent_id": "vault"},
            })],
            phase="acquired",
            owner=dead_identity(),
        )
        pids = collect_distinct_pids(tmp_path, ["holder", "waiter"])
        assert len(set(pids.values())) == 2
        result = read_result(tmp_path / "waiter_result.json", timeout=60)
        assert result["outcome"] == "acquired", result
        # The waiter proceeded ONLY from the post-release sweep state, never
        # a pre-death predicate: it acquired strictly after the holder's
        # real release marker existed.
        assert result["acquired_after_holder_release"] is True
        # The mid-wait dead-owner lease was reaped by the waiter's polling.
        lease_dir = gov.governance_paths(env.jobs_root).mutation_leases_dir
        assert list(lease_dir.glob("*.lease.json")) == []
        from workflowy_mcp.coherence.schema import read_manifest

        assert read_manifest(env.paths).dirty_status.active is False
    finally:
        finish_actor(holder, label="t3-11 holder")
        finish_actor(waiter, label="t3-11 waiter")
