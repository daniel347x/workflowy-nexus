"""Stage2-01 (Locked Work Order §6.1) — REAL A1b three-process topology race.

T3-01 converted to REAL OS processes on ONE jobs/coherence root:
  - HOLDER   — a real subprocess holding ``child_set(P)`` live;
  - WAITER   — a real DELETE subprocess adopting the PRE-MOVE head and
               driving the universal ADOPT->LEASE->REVALIDATE orchestrator;
  - MOVER    — a real subprocess whose MOVE journals ``P -> beneath G``
               and releases BETWEEN the waiter's adoption and acquisition.

Deterministic forcing (no probability sleeps):
  1. waiter adoption before the MOVE: the waiter's region factory touches
     ``waiter_t1_derived`` AFTER its T1 adoption; the mover journals only
     after that — and only after the waiter has entered the bounded-wait
     loop (``waiter_waiting``, touched by the waiter's injected sleep_fn,
     which fires only from the wait adapter's retry path — proof the
     waiter's first acquisition conflicted with the mover's live lease);
  2. acquisition after MOVE journal+release: the mover then journals and
     releases, so the waiter acquires ``subtree(G)`` from its stale basis
     (P still under A in its T1 view — the initial conflict check is
     rehydrated against the STALE view and finds nothing);
  3. rebase/full-rescan refuses before execution: the waiter's mandatory
     post-acquisition head revalidation adopts the MOVE, rehydrates P
     beneath G, reruns the COMPLETE overlap rescan (excluding only its own
     lease), discovers the still-live ``child_set(P)`` holder, releases its
     candidate with nothing_sent, and REFUSES — it never executes.

Topology is load-bearing for mutation sensitivity: P starts under A (NOT
under G), so ONLY the A1b full rescan can discover the moved relationship;
a region-equality-only revalidation would let the waiter proceed and
execute (the pre-fix behavior — exercised as the sensitivity check).

Also converted: the two remaining orderings from the S05 A1/A1b lock —
  2. DELETE acquires ``subtree(G)`` FIRST (held live by a real process);
     the MOVE's destination ``child_set(G)`` then conflicts immediately;
  3. the MOVE remains IN FLIGHT (its lease held live by a real process);
     the DELETE's ``subtree(G)`` conflicts with the mover's ``child_set(G)``.

Every actor logs its real PID; the parent asserts pairwise distinctness
(verdict-laundering guard).
"""

from __future__ import annotations

import json

from mutation_lease_harness import ACCOUNT_A, make_lease_env, node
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
from workflowy_mcp.coherence.paths import journal_record_filename
from workflowy_mcp.coherence.schema import read_manifest

_TOPO = [
    node("vault"),
    node("a", "vault"),
    node("p", "a"),
    node("g", "vault"),
]

_CACHE_LITERAL = """{
    "vault": {"id": "vault"},
    "a": {"id": "a", "parent_id": "vault"},
    "p": {"id": "p", "parent_id": "a"},
    "g": {"id": "g", "parent_id": "vault"},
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
# Ordering 1 actors — holder / waiter / mover (the full T3-01)
# ---------------------------------------------------------------------------

_HOLDER = (
    _COMMON
    + """
touch(root / "pid_holder", str(os.getpid()))
handle = asyncio.run(mlg.acquire_mutation_lease_set_async(
    account_scope_id=ACCOUNT, operation_kind="hold",
    regions=[mlg.build_region_child_set("p", cache_by_id=CACHE)],
    jobs_root=JOBS, cache_by_id=CACHE,
))
touch(root / "holder_acquired", handle.lease_id)
assert wait_for_file(root / "test_done", timeout=180)
asyncio.run(mlg.release_mutation_lease_set_async(handle, disposition="nothing_sent", jobs_root=JOBS))
"""
)

_MOVER = (
    _COMMON
    + """
from workflowy_mcp.coherence.effects import SemanticEffect
from workflowy_mcp.coherence.journal_store import append_journal_transaction
from workflowy_mcp.coherence.paths import coherence_paths
from workflowy_mcp.coherence.schema import JournalProducer

touch(root / "pid_mover", str(os.getpid()))
paths = coherence_paths(ACCOUNT, jobs_root=JOBS)
handle = asyncio.run(mlg.acquire_mutation_lease_set_async(
    account_scope_id=ACCOUNT, operation_kind="move",
    regions=[
        mlg.build_region_exact_node("p", cache_by_id=CACHE),
        mlg.build_region_child_set("a", cache_by_id=CACHE),
        mlg.build_region_child_set("g", cache_by_id=CACHE),
    ],
    jobs_root=JOBS, cache_by_id=CACHE,
))
touch(root / "mover_leased")
# The waiter must have adopted pre-move AND entered the bounded-wait loop
# (its first acquisition conflicted with THIS lease) before the journal.
assert wait_for_file(root / "waiter_waiting", timeout=120)
asyncio.run(mlg.mark_mutation_sent(handle, jobs_root=JOBS))
asyncio.run(mlg.mark_mutation_verified(handle, "canonical_get", jobs_root=JOBS))
record, _m = append_journal_transaction(
    paths, operation_kind="move",
    effects=[SemanticEffect.node_parentage("p", "g")],
    producer=JournalProducer(pid=os.getpid(), pid_create_time=1.0,
                             owner_kind="process", ownership_kind="none"),
    transaction_id=handle.transaction_id,
)
asyncio.run(mlg.mark_mutation_journaled(
    handle, record.sequence, record.transaction_id, jobs_root=JOBS))
asyncio.run(mlg.release_mutation_lease_set_async(handle, disposition="journaled", jobs_root=JOBS))
touch(root / "mover_done")
"""
)

_WAITER = (
    _COMMON
    + """
from stage2_harness import write_result
from mutation_lease_harness import S05Client
from workflowy_mcp.coherence.adoption import unpopulated_cache_view
from workflowy_mcp.coherence.cache_view import CacheViewPublisher
from workflowy_mcp.coherence.paths import coherence_paths

touch(root / "pid_waiter", str(os.getpid()))
# The waiter starts only once the holder AND the mover both own their
# leases — its T1 adoption then necessarily predates the MOVE.
assert wait_for_file(root / "holder_acquired", timeout=120)
assert wait_for_file(root / "mover_leased", timeout=120)
paths = coherence_paths(ACCOUNT, jobs_root=JOBS)
client = S05Client(paths, CacheViewPublisher(unpopulated_cache_view()),
                   Path(str(root / "snapshots")))

if os.environ.get("STAGE2_NEUTRALIZE_RESCAN"):
    # SENSITIVITY-ONLY (never set in the shipped test): simulate the
    # pre-A1b orchestrator whose revalidation compared only region
    # equality.  The waiter then PROCEEDS and executes — the failure the
    # A1b full rescan exists to prevent.
    async def _no_rescan(**kwargs):
        return None
    mlg._rescan_conflicts_after_rebase = _no_rescan

_calls = {"count": 0}
def factory(snapshot):
    _calls["count"] += 1
    if _calls["count"] == 1:
        # T1 adoption complete; regions derived from the PRE-MOVE view.
        touch(root / "waiter_t1_derived")
    return [mlg.build_region_subtree("g", cache_by_id=snapshot.nodes_by_id)]

_wait_signaled = {"done": False}
def sleep_fn(seconds):
    # Fires ONLY from the bounded-wait adapter's retry path — proof the
    # waiter's first acquisition conflicted with the mover's live lease.
    if not _wait_signaled["done"]:
        _wait_signaled["done"] = True
        touch(root / "waiter_waiting")
    return asyncio.sleep(seconds)

result = {"outcome": "acquired", "executed": False}
try:
    acquisition = asyncio.run(mlg.acquire_revalidated_mutation_lease_async(
        client=client,
        operation_label="delete-g",
        operation_kind="delete",
        region_factory=factory,
        transaction_id="d" * 32,
        jobs_root=JOBS,
        wait_seconds=0.5,
        poll_seconds=0.05,
        sleep_fn=sleep_fn,
    ))
    # Reaching this line means admission PROCEEDED — the DELETE (mock)
    # executes: exactly the pre-fix failure the A1b rescan exists to deny.
    result["executed"] = True
    touch(root / "waiter_executed")
    asyncio.run(mlg.release_mutation_lease_set_async(
        acquisition.handle, disposition="nothing_sent", jobs_root=JOBS))
except mlg.MutationLeaseConflictError as exc:
    result["outcome"] = "refused"
    result["conflict"] = dict(exc.conflict)
    result["waitable"] = exc.waitable
write_result(root / "waiter_result.json", result)
"""
)


# @beacon[
#   id=auto-beacon@test_a1b_three_process_topology_race_holder_waiter_mover-ay3f,
#   role=test_a1b_three_process_topology_race_holder_waiter_mover,
#   slice_labels=mci-harness-tests,
#   kind=ast,
# ]
def test_a1b_three_process_topology_race_holder_waiter_mover(tmp_path):
    """THE T3-01 real-process conversion: waiter adoption before the MOVE,
    acquisition after MOVE journal+release, and the rebase/full-rescan
    refusing BEFORE execution — holder, waiter, and mover as three REAL OS
    processes on one jobs/coherence root."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_TOPO)
    holder = launch_actor(_HOLDER, str(tmp_path), str(REPO))
    waiter = launch_actor(_WAITER, str(tmp_path), str(REPO))
    mover = launch_actor(_MOVER, str(tmp_path), str(REPO))
    try:
        pids = collect_distinct_pids(tmp_path, ["holder", "waiter", "mover"], timeout=120)
        assert len(set(pids.values())) == 3

        result = read_result(tmp_path / "waiter_result.json", timeout=180)

        # The rebase/full-rescan REFUSED before execution.
        assert result["outcome"] == "refused", result
        assert result["executed"] is False
        assert not (tmp_path / "waiter_executed").exists()
        conflict = result["conflict"]
        assert conflict["owner_kind"] == "mutation_lease"
        holder_lease_id = (tmp_path / "holder_acquired").read_text().strip()
        # The discovered conflict is the HOLDER's still-live child_set(P).
        assert conflict["lease_id"] == holder_lease_id

        # The waiter's candidate was released (nothing_sent): only the
        # holder's artifact remains.
        lease_dir = gov.governance_paths(env.jobs_root).mutation_leases_dir
        files = list(lease_dir.glob("*.lease.json"))
        assert len(files) == 1
        assert mlg.read_mutation_lease_set(files[0]).lease_id == holder_lease_id

        # The MOVE journaled exactly once (record 1: node_parentage p -> g).
        manifest = read_manifest(env.paths, required=True)
        assert manifest.journal_head_seq == 1
        record_path = env.paths.journal_dir / journal_record_filename(1)
        record = json.loads(record_path.read_text(encoding="utf-8"))
        assert record["operation_kind"] == "move"
        (effect,) = record["effects"]
        assert effect["effect_type"] == "node_parentage"
        assert effect["payload"]["node_id"] == "p"
        assert effect["payload"]["parent_id"] == "g"
    finally:
        touch(tmp_path / "test_done")
        finish_actor(holder, label="holder")
        finish_actor(waiter, label="waiter")
        finish_actor(mover, label="mover")


# ---------------------------------------------------------------------------
# Ordering 2 — DELETE acquires subtree(G) FIRST; the MOVE then conflicts
# ---------------------------------------------------------------------------

_DELETE_HOLDER = (
    _COMMON
    + """
touch(root / "pid_delete", str(os.getpid()))
handle = asyncio.run(mlg.acquire_mutation_lease_set_async(
    account_scope_id=ACCOUNT, operation_kind="delete",
    regions=[mlg.build_region_subtree("g", cache_by_id=CACHE)],
    jobs_root=JOBS, cache_by_id=CACHE,
))
touch(root / "delete_acquired", handle.lease_id)
assert wait_for_file(root / "test_done", timeout=120)
asyncio.run(mlg.release_mutation_lease_set_async(handle, disposition="nothing_sent", jobs_root=JOBS))
"""
)

_MOVE_ATTEMPT = (
    _COMMON
    + """
from stage2_harness import write_result

touch(root / "pid_mover", str(os.getpid()))
assert wait_for_file(root / "delete_acquired", timeout=120)
result = {"outcome": "acquired"}
try:
    handle = asyncio.run(mlg.acquire_mutation_lease_set_async(
        account_scope_id=ACCOUNT, operation_kind="move",
        regions=[
            mlg.build_region_exact_node("p", cache_by_id=CACHE),
            mlg.build_region_child_set("g", cache_by_id=CACHE),
        ],
        jobs_root=JOBS, cache_by_id=CACHE,
    ))
    asyncio.run(mlg.release_mutation_lease_set_async(handle, disposition="nothing_sent", jobs_root=JOBS))
except mlg.MutationLeaseConflictError as exc:
    result["outcome"] = "refused"
    result["conflict"] = dict(exc.conflict)
write_result(root / "mover_result.json", result)
"""
)


def test_a1b_ordering_delete_first_then_move_conflicts(tmp_path):
    """Remaining ordering 1: the DELETE acquires ``subtree(G)`` FIRST (held
    live by a REAL process); the MOVE's destination ``child_set(G)`` then
    conflicts immediately (real-process exclusion, never a queue)."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_TOPO)
    delete = launch_actor(_DELETE_HOLDER, str(tmp_path), str(REPO))
    mover = launch_actor(_MOVE_ATTEMPT, str(tmp_path), str(REPO))
    try:
        pids = collect_distinct_pids(tmp_path, ["delete", "mover"])
        assert len(set(pids.values())) == 2
        result = read_result(tmp_path / "mover_result.json")
        assert result["outcome"] == "refused", result
        conflict = result["conflict"]
        assert conflict["owner_kind"] == "mutation_lease"
        delete_lease_id = (tmp_path / "delete_acquired").read_text().strip()
        assert conflict["lease_id"] == delete_lease_id
        # The refusal was immediate (raw acquisition: refuse, never queue).
        assert conflict.get("hold_mode") == "short"
        lease_dir = gov.governance_paths(env.jobs_root).mutation_leases_dir
        files = list(lease_dir.glob("*.lease.json"))
        assert len(files) == 1
        assert mlg.read_mutation_lease_set(files[0]).lease_id == delete_lease_id
    finally:
        touch(tmp_path / "test_done")
        finish_actor(delete, label="delete holder")
        finish_actor(mover, label="mover attempt")


# ---------------------------------------------------------------------------
# Ordering 3 — the MOVE remains IN FLIGHT; the DELETE then conflicts
# ---------------------------------------------------------------------------

_MOVE_HOLDER = (
    _COMMON
    + """
touch(root / "pid_mover", str(os.getpid()))
handle = asyncio.run(mlg.acquire_mutation_lease_set_async(
    account_scope_id=ACCOUNT, operation_kind="move",
    regions=[
        mlg.build_region_exact_node("p", cache_by_id=CACHE),
        mlg.build_region_child_set("g", cache_by_id=CACHE),
    ],
    jobs_root=JOBS, cache_by_id=CACHE,
))
touch(root / "mover_acquired", handle.lease_id)
assert wait_for_file(root / "test_done", timeout=120)
asyncio.run(mlg.release_mutation_lease_set_async(handle, disposition="nothing_sent", jobs_root=JOBS))
"""
)

_DELETE_ATTEMPT = (
    _COMMON
    + """
from stage2_harness import write_result

touch(root / "pid_delete", str(os.getpid()))
assert wait_for_file(root / "mover_acquired", timeout=120)
result = {"outcome": "acquired"}
try:
    handle = asyncio.run(mlg.acquire_mutation_lease_set_async(
        account_scope_id=ACCOUNT, operation_kind="delete",
        regions=[mlg.build_region_subtree("g", cache_by_id=CACHE)],
        jobs_root=JOBS, cache_by_id=CACHE,
    ))
    asyncio.run(mlg.release_mutation_lease_set_async(handle, disposition="nothing_sent", jobs_root=JOBS))
except mlg.MutationLeaseConflictError as exc:
    result["outcome"] = "refused"
    result["conflict"] = dict(exc.conflict)
write_result(root / "delete_result.json", result)
"""
)


def test_a1b_ordering_move_in_flight_then_delete_conflicts(tmp_path):
    """Remaining ordering 2: the MOVE remains IN FLIGHT (its lease held live
    by a REAL process); the DELETE's ``subtree(G)`` conflicts with the
    mover's ``child_set(G)`` (real-process exclusion)."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_TOPO)
    mover = launch_actor(_MOVE_HOLDER, str(tmp_path), str(REPO))
    delete = launch_actor(_DELETE_ATTEMPT, str(tmp_path), str(REPO))
    try:
        pids = collect_distinct_pids(tmp_path, ["mover", "delete"])
        assert len(set(pids.values())) == 2
        result = read_result(tmp_path / "delete_result.json")
        assert result["outcome"] == "refused", result
        conflict = result["conflict"]
        assert conflict["owner_kind"] == "mutation_lease"
        mover_lease_id = (tmp_path / "mover_acquired").read_text().strip()
        assert conflict["lease_id"] == mover_lease_id
        lease_dir = gov.governance_paths(env.jobs_root).mutation_leases_dir
        files = list(lease_dir.glob("*.lease.json"))
        assert len(files) == 1
        assert mlg.read_mutation_lease_set(files[0]).lease_id == mover_lease_id
    finally:
        touch(tmp_path / "test_done")
        finish_actor(mover, label="move holder")
        finish_actor(delete, label="delete attempt")
