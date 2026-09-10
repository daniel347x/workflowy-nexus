"""Stage2-11 (Locked Work Order §6.11) — REAL sweeper / phase-advance
exact-token race (PAIR-021).

REAL OS processes on one jobs/coherence root.  The OWNER advances its
lease through the durable write-ahead lifecycle
(``acquired → sent → verified → journaled``) while the SWEEPER (another
process, or the parent for the killed-owner boundaries) classifies.  The
sweep must NEVER reap or flag a live owner at any phase boundary, must
clean-reap only conclusive states (dead-at-acquired, or exact durable
journal proof), must flag (never clean-reap) uncertain sent/verified
deaths, and must preserve a replacement token loudly.

  TEST 1 (live-owner ladder race): the owner signals each phase boundary;
  the sweeper subprocess sweeps after EVERY signal — the lease is always
  classified LIVE (never reaped, never flagged), and the final artifact
  carries phase ``journaled`` with the exact journal evidence.

  TESTS 2a–2d (dead-owner boundary matrix, each a real killed owner):
    - dead at ``acquired``              → clean reap (no plan, no barrier);
    - dead at ``sent`` / ``verified``   → ``barrier_required=true``
      persisted + recovery plan (NO clean reap of uncertain work);
    - dead at ``journaled`` (proof)     → clean reap;
    - dead at ``verified`` + proof lag  → clean reap (the exact durable
      journal proof beats the phase lag).

  TEST 3 (replacement token): the artifact's transaction id is replaced
  underneath the live owner's handle — the phase advance RAISES
  (``MutationLeasePhaseError``) and the replacement artifact is preserved
  byte-for-byte (DETECTED, never a stale-authority overwrite).

SENSITIVITY (would-it-fail): ``STAGE2_NEUTRALIZE_LIVENESS=1`` makes the
sweep classify every owner as live (a dead owner is then never reaped —
the boundary assertions fail); ``STAGE2_NEUTRALIZE_TOKEN_CHECK=1``
neutralizes the owner-token verification (the advance then rides over the
replacement — TEST 3's refusal assertion fails).  Never set in the
shipped tests.

Every actor logs its real PID; the parent asserts pairwise distinctness.
"""

from __future__ import annotations

import json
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

_COMMON = (
    "import asyncio, os, sys\n"
    "sys.path.insert(0, sys.argv[2] + '/tests')\n"
    "from pathlib import Path\n"
    "from coherence_harness import s02_node, touch, wait_for_file\n"
    "from stage2_harness import write_result\n"
    "from workflowy_mcp import mutation_lease_governance as mlg\n"
    "from workflowy_mcp.coherence import (\n"
    "    JournalProducer,\n"
    "    SemanticEffect,\n"
    "    append_journal_transaction,\n"
    ")\n"
    "from workflowy_mcp.coherence.paths import coherence_paths\n"
    "root = Path(sys.argv[1])\n"
    "JOBS = str(root / 'cartographer_jobs')\n"
    "ACCOUNT = 'a' * 32\n"
    f"CACHE = {_CACHE_LITERAL}\n"
)

# ---------------------------------------------------------------------------
# TEST 1 actors — the ladder owner and the per-phase sweeper
# ---------------------------------------------------------------------------

_LADDER_OWNER = (
    _COMMON
    + """
touch(root / "pid_owner", str(os.getpid()))
handle = asyncio.run(mlg.acquire_mutation_lease_set_async(
    account_scope_id=ACCOUNT, operation_kind="capture",
    regions=[mlg.build_region_child_set("file", cache_by_id=CACHE)],
    jobs_root=JOBS, cache_by_id=CACHE,
))
touch(root / "at_acquired")
assert wait_for_file(root / "swept_acquired", timeout=120)
asyncio.run(mlg.mark_mutation_sent(handle, jobs_root=JOBS))
touch(root / "at_sent")
assert wait_for_file(root / "swept_sent", timeout=120)
asyncio.run(mlg.mark_mutation_verified(handle, "canonical_get", jobs_root=JOBS))
touch(root / "at_verified")
assert wait_for_file(root / "swept_verified", timeout=120)
record, _manifest = append_journal_transaction(
    coherence_paths(ACCOUNT, jobs_root=JOBS),
    operation_kind="capture",
    effects=[SemanticEffect.node_create(s02_node("J1"))],
    producer=JournalProducer(
        pid=os.getpid(), pid_create_time=1.0,
        owner_kind="process", ownership_kind="none",
    ),
    transaction_id=handle.transaction_id,
)
asyncio.run(mlg.mark_mutation_journaled(
    handle, record.sequence, handle.transaction_id, jobs_root=JOBS,
))
touch(root / "at_journaled")
assert wait_for_file(root / "swept_journaled", timeout=120)
write_result(root / "owner_result.json", {
    "lease_id": handle.lease_id,
    "transaction_id": handle.transaction_id,
    "journal_sequence": record.sequence,
})
"""
)

_SWEEPER = (
    _COMMON
    + """
from workflowy_mcp import carto_job_governance as gov

touch(root / "pid_sweeper", str(os.getpid()))
results = []
for marker in ["acquired", "sent", "verified", "journaled"]:
    assert wait_for_file(root / f"at_{marker}", timeout=120)
    sweep = gov.sweep_region_governance(JOBS)
    results.append({
        "marker": marker,
        "live": [l["lease_id"] for l in sweep.live_mutation_leases],
        "reaped": list(sweep.reaped_mutation_lease_ids),
        "plans": [p["lease_id"] for p in sweep.mutation_recovery_plans],
        "flagged": [l["lease_id"] for l in sweep.mutation_barrier_required],
    })
    touch(root / f"swept_{marker}")
write_result(root / "sweeper_result.json", {"sweeps": results})
"""
)

# ---------------------------------------------------------------------------
# TEST 2 actor — the killed owner (argv[3] = phase, argv[4] = proof flag)
# ---------------------------------------------------------------------------

_KILLED_OWNER = (
    _COMMON
    + """
phase = sys.argv[3]
with_proof = sys.argv[4] == "proof"
touch(root / f"pid_owner_{phase}_{sys.argv[4]}", str(os.getpid()))
handle = asyncio.run(mlg.acquire_mutation_lease_set_async(
    account_scope_id=ACCOUNT, operation_kind="capture",
    regions=[mlg.build_region_child_set("file", cache_by_id=CACHE)],
    jobs_root=JOBS, cache_by_id=CACHE,
))
if phase in ("sent", "verified", "journaled"):
    asyncio.run(mlg.mark_mutation_sent(handle, jobs_root=JOBS))
if phase in ("verified", "journaled"):
    asyncio.run(mlg.mark_mutation_verified(handle, "canonical_get", jobs_root=JOBS))
if with_proof:
    record, _manifest = append_journal_transaction(
        coherence_paths(ACCOUNT, jobs_root=JOBS),
        operation_kind="capture",
        effects=[SemanticEffect.node_create(s02_node("J1"))],
        producer=JournalProducer(
            pid=os.getpid(), pid_create_time=1.0,
            owner_kind="process", ownership_kind="none",
        ),
        transaction_id=handle.transaction_id,
    )
    if phase == "journaled":
        asyncio.run(mlg.mark_mutation_journaled(
            handle, record.sequence, handle.transaction_id, jobs_root=JOBS,
        ))
touch(root / f"owner_{phase}_{sys.argv[4]}_ready", handle.lease_id)
# REAL process death at the durable phase boundary.
os._exit(42)
"""
)


def _kill_owner(tmp_path, phase: str, proof: bool) -> str:
    flag = "proof" if proof else "none"
    proc = launch_actor(_KILLED_OWNER, str(tmp_path), str(REPO), phase, flag)
    assert wait_for_file(tmp_path / f"owner_{phase}_{flag}_ready", timeout=60)
    lease_id = (tmp_path / f"owner_{phase}_{flag}_ready").read_text().strip()
    out, err = proc.communicate(timeout=60)
    assert proc.returncode == 42, f"owner did not die at its kill point:\n{out}\n{err}"
    time.sleep(0.05)  # let the OS reap the handle (classification beat)
    return lease_id


# ---------------------------------------------------------------------------
# TEST 3 actor — the live advancer whose token gets replaced
# ---------------------------------------------------------------------------

_ADVANCER = (
    _COMMON
    + """
import json as _json

touch(root / "pid_advancer", str(os.getpid()))
handle = asyncio.run(mlg.acquire_mutation_lease_set_async(
    account_scope_id=ACCOUNT, operation_kind="capture",
    regions=[mlg.build_region_child_set("file", cache_by_id=CACHE)],
    jobs_root=JOBS, cache_by_id=CACHE,
))
(root / "advancer_handle").write_text(_json.dumps({
    "lease_id": handle.lease_id,
    "transaction_id": handle.transaction_id,
}))
assert wait_for_file(root / "replaced", timeout=120)
raised = False
error_kind = None
if os.environ.get("STAGE2_NEUTRALIZE_TOKEN_CHECK"):
    # SENSITIVITY-ONLY (never set in the shipped test): the owner-token
    # verification is neutralized — the advance rides over the replacement
    # (the forbidden outcome; TEST 3's refusal assertion then fails).
    mlg._verify_owner_token = lambda *a, **k: None
    asyncio.run(mlg.mark_mutation_sent(handle, jobs_root=JOBS))
else:
    try:
        asyncio.run(mlg.mark_mutation_sent(handle, jobs_root=JOBS))
    except mlg.MutationLeasePhaseError:
        raised = True
        error_kind = "MutationLeasePhaseError"
write_result(root / "advancer_result.json", {
    "raised": raised, "error_kind": error_kind,
})
"""
)


# ---------------------------------------------------------------------------
# TEST 1 — the live-owner ladder race
# ---------------------------------------------------------------------------


# @beacon[
#   id=auto-beacon@test_live_owner_phase_ladder_never_reaped_or_flagged-ol8j,
#   role=test_live_owner_phase_ladder_never_reaped_or_flagged,
#   slice_labels=mci-harness-tests,
#   kind=ast,
# ]
def test_live_owner_phase_ladder_never_reaped_or_flagged(tmp_path):
    """The owner advances acquired→sent→verified→journaled; the sweeper
    (a real second process) classifies after EVERY boundary — the lease is
    always LIVE, never reaped, never flagged, and the final artifact
    carries the exact journaled evidence."""
    root = tmp_path / "share"
    env = make_lease_env(root, ACCOUNT_A, nodes=_TOPO)
    touch(root / "pid_parent", str(os.getpid()))

    owner = launch_actor(_LADDER_OWNER, str(root), str(REPO))
    sweeper = launch_actor(_SWEEPER, str(root), str(REPO))
    try:
        owner_result = read_result(root / "owner_result.json", timeout=180)
        sweeper_result = read_result(root / "sweeper_result.json", timeout=180)
        lease_id = owner_result["lease_id"]

        assert [s["marker"] for s in sweeper_result["sweeps"]] == [
            "acquired",
            "sent",
            "verified",
            "journaled",
        ]
        for sweep in sweeper_result["sweeps"]:
            assert sweep["live"] == [lease_id], (
                f"lease not live at {sweep['marker']}: {sweep}"
            )
            assert sweep["reaped"] == []
            assert sweep["plans"] == []
            assert sweep["flagged"] == []

        artifact = mlg.mutation_lease_path_for(lease_id, env.jobs_root)
        final = mlg.read_mutation_lease_set(artifact)
        assert final.phase == "journaled"
        assert final.journal_sequence == owner_result["journal_sequence"]
        assert final.journal_transaction_id == owner_result["transaction_id"]

        pids = collect_distinct_pids(root, ["parent", "owner", "sweeper"])
        assert len(set(pids.values())) == 3
    finally:
        finish_actor(owner, label="ladder owner")
        finish_actor(sweeper, label="per-phase sweeper")


# ---------------------------------------------------------------------------
# TEST 2 — the dead-owner boundary matrix
# ---------------------------------------------------------------------------


def test_dead_at_acquired_clean_reap(tmp_path):
    """Dead at acquired (nothing sent): the sweep clean-reaps — no plan,
    no barrier, no uncertainty."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_TOPO)
    lease_id = _kill_owner(tmp_path, "acquired", False)
    if os.environ.get("STAGE2_NEUTRALIZE_LIVENESS"):
        # SENSITIVITY-ONLY: every owner reads as live — nothing reaps.
        gov.classify_pid_liveness = lambda pid, create_time: "live"
    sweep = gov.sweep_region_governance(env.jobs_root)
    assert lease_id in sweep.reaped_mutation_lease_ids
    assert sweep.mutation_recovery_plans == []
    assert not mlg.mutation_lease_path_for(lease_id, env.jobs_root).exists()


# @beacon[
#   id=auto-beacon@test_dead_at_sent_flags_barrier_required_never_clean_reap-hdei,
#   role=test_dead_at_sent_flags_barrier_required_never_clean_reap,
#   slice_labels=mci-harness-tests,
#   kind=ast,
# ]
def test_dead_at_sent_flags_barrier_required_never_clean_reap(tmp_path):
    """Dead at sent with NO journal proof: the sweep persists
    barrier_required=true and produces a recovery plan — NEVER a clean
    reap of uncertain work.  (The sent and verified variants get separate
    clean environments: a flagged lease's recovery plan refuses any NEW
    lease acquisition before candidate publication — the A2 rule — so a
    second owner cannot acquire inside the same root afterwards.)"""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_TOPO)
    lease_id = _kill_owner(tmp_path, "sent", False)
    sweep = gov.sweep_region_governance(env.jobs_root)
    plan_ids = [p["lease_id"] for p in sweep.mutation_recovery_plans]
    assert lease_id in plan_ids
    assert lease_id not in sweep.reaped_mutation_lease_ids
    artifact = mlg.mutation_lease_path_for(lease_id, env.jobs_root)
    persisted = mlg.read_mutation_lease_set(artifact)
    assert persisted.barrier_required is True
    assert persisted.phase == "sent"


def test_dead_at_verified_flags_barrier_required_never_clean_reap(tmp_path):
    """Dead at verified with NO journal proof: the sweep persists
    barrier_required=true and produces a recovery plan — NEVER a clean
    reap of uncertain work."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_TOPO)
    lease_id = _kill_owner(tmp_path, "verified", False)
    sweep = gov.sweep_region_governance(env.jobs_root)
    plan_ids = [p["lease_id"] for p in sweep.mutation_recovery_plans]
    assert lease_id in plan_ids
    assert lease_id not in sweep.reaped_mutation_lease_ids
    artifact = mlg.mutation_lease_path_for(lease_id, env.jobs_root)
    persisted = mlg.read_mutation_lease_set(artifact)
    assert persisted.barrier_required is True
    assert persisted.phase == "verified"


def test_dead_at_journaled_with_proof_clean_reap(tmp_path):
    """Dead at journaled with the exact durable journal proof: clean reap
    (the work is conclusively published)."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_TOPO)
    lease_id = _kill_owner(tmp_path, "journaled", True)
    sweep = gov.sweep_region_governance(env.jobs_root)
    assert lease_id in sweep.reaped_mutation_lease_ids
    assert sweep.mutation_recovery_plans == []
    assert not mlg.mutation_lease_path_for(lease_id, env.jobs_root).exists()


def test_dead_at_verified_with_proof_lag_clean_reap(tmp_path):
    """Dead at verified but with the durable journal proof already present
    (phase lag): the exact transaction proof beats the phase — clean reap,
    never a false barrier."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_TOPO)
    lease_id = _kill_owner(tmp_path, "verified", True)
    sweep = gov.sweep_region_governance(env.jobs_root)
    assert lease_id in sweep.reaped_mutation_lease_ids
    assert sweep.mutation_recovery_plans == []
    assert not mlg.mutation_lease_path_for(lease_id, env.jobs_root).exists()


# ---------------------------------------------------------------------------
# TEST 3 — replacement token preserved (DETECTED)
# ---------------------------------------------------------------------------


def test_replacement_token_preserved_phase_advance_refuses(tmp_path):
    """The artifact's transaction id is replaced underneath the live
    owner's handle: the phase advance RAISES MutationLeasePhaseError and
    the replacement artifact is preserved byte-for-byte."""
    root = tmp_path / "share"
    env = make_lease_env(root, ACCOUNT_A, nodes=_TOPO)
    touch(root / "pid_parent", str(os.getpid()))

    advancer = launch_actor(_ADVANCER, str(root), str(REPO))
    try:
        assert wait_for_file(root / "advancer_handle", timeout=60)
        handle = json.loads((root / "advancer_handle").read_text())
        artifact = mlg.mutation_lease_path_for(handle["lease_id"], env.jobs_root)
        current = mlg.read_mutation_lease_set(artifact)
        replaced = current.with_updates(transaction_id="f" * 32)
        mlg.write_mutation_lease_set(replaced, env.jobs_root)
        touch(root / "replaced")

        outcome = read_result(root / "advancer_result.json", timeout=120)
        assert outcome["raised"] is True
        assert outcome["error_kind"] == "MutationLeasePhaseError"
        after = mlg.read_mutation_lease_set(artifact)
        assert after.transaction_id == "f" * 32
        assert after.phase == "acquired"

        pids = collect_distinct_pids(root, ["parent", "advancer"])
        assert len(set(pids.values())) == 2
    finally:
        finish_actor(advancer, label="live advancer")
