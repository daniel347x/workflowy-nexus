"""Stage2-05 (Locked Work Order §6.5) — REAL retirement / adopter /
proof-holder composition (PAIR-005 / T3-14).

REAL OS processes on one jobs/coherence root:
  - PROOF-HOLDER — a real subprocess owning a sent/verified mutation lease
                   whose EXACT transaction is sealed into the journal;
  - RETIREE      — a real checkpoint-publisher subprocess whose rotation
                   incorporates the record and runs journal retirement;
  - ADOPTER      — a real subprocess adopting the post-rotation lineage
                   from a fresh unpopulated view.

Deterministic forcing (never probability sleeps):

  TEST 1 (preserved → clean proof reap → retires after references
  disappear): the proof-holder parks at phase ``verified``; the retiree's
  checkpoint incorporates the record — and the A2 exact-proof preservation
  DEFERS its physical retirement (the sent/verified lease still references
  the transaction); the adopter converges over the preserved lineage; the
  proof-holder then dies for real (verified, before journaled) and the
  sweep finds the EXACT proof in the preserved residue — a CLEAN reap, no
  barrier; with the reference gone, ordinary maintenance finally retires
  the residue.

  TEST 2 (the journaled branch): same preservation; the proof-holder then
  reaches ``journaled`` (artifact still present on disk) — journaled
  leases never block retirement, so the residue retires on the next pass.

Every actor logs its real PID; the parent asserts pairwise distinctness.
"""

from __future__ import annotations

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
from workflowy_mcp.coherence.journal_store import retire_incorporated_journal_records
from workflowy_mcp.coherence.paths import journal_record_filename
from workflowy_mcp.coherence.schema import read_manifest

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
    "from coherence_harness import touch, wait_for_file\n"
    "from workflowy_mcp import mutation_lease_governance as mlg\n"
    "root = Path(sys.argv[1])\n"
    "JOBS = str(root / 'cartographer_jobs')\n"
    "ACCOUNT = 'a' * 32\n"
    f"CACHE = {_CACHE_LITERAL}\n"
)

# ---------------------------------------------------------------------------
# The proof-holder (argv[3] = "die" | "journal")
# ---------------------------------------------------------------------------

_PROOF_HOLDER = (
    _COMMON
    + """
from workflowy_mcp.coherence.effects import SemanticEffect
from workflowy_mcp.coherence.journal_store import append_journal_transaction
from workflowy_mcp.coherence.paths import coherence_paths
from workflowy_mcp.coherence.schema import JournalProducer

touch(root / "pid_proof", str(os.getpid()))
paths = coherence_paths(ACCOUNT, jobs_root=JOBS)
handle = asyncio.run(mlg.acquire_mutation_lease_set_async(
    account_scope_id=ACCOUNT, operation_kind="capture",
    regions=[mlg.build_region_child_set("file", cache_by_id=CACHE)],
    jobs_root=JOBS, cache_by_id=CACHE,
))
asyncio.run(mlg.mark_mutation_sent(handle, jobs_root=JOBS))
record, _m = append_journal_transaction(
    paths, operation_kind="capture",
    effects=[SemanticEffect.node_create({
        "id": "committed", "name": "committed", "note": "",
        "parent_id": "file", "priority": 0, "createdAt": 1,
        "modifiedAt": 1, "completed": None, "data": None,
    })],
    producer=JournalProducer(pid=os.getpid(), pid_create_time=1.0,
                             owner_kind="process", ownership_kind="none"),
    transaction_id=handle.transaction_id,
)
asyncio.run(mlg.mark_mutation_verified(handle, "canonical_get", jobs_root=JOBS))
touch(root / "proof_ready", f"{handle.lease_id} {record.sequence}")
mode = sys.argv[3]
if mode == "die":
    assert wait_for_file(root / "proof_release", timeout=180)
    # Dies for real at verified, BEFORE the journaled phase: the dead-owner
    # sweep must find the EXACT proof in the preserved residue.
    os._exit(42)
else:
    assert wait_for_file(root / "proof_journal", timeout=180)
    asyncio.run(mlg.mark_mutation_journaled(
        handle, record.sequence, record.transaction_id, jobs_root=JOBS))
    # The JOURNALED artifact is deliberately LEFT on disk: journaled leases
    # never block retirement, so the residue retires on the next pass even
    # with the artifact still present.
    touch(root / "proof_journaled")
"""
)

# ---------------------------------------------------------------------------
# The retiree (checkpoint publisher; rotation runs retirement internally)
# ---------------------------------------------------------------------------

_RETIREE = (
    _COMMON
    + """
from coherence_harness import s04_checkpoint_config
from workflowy_mcp.coherence import run_checkpoint_rotation
from workflowy_mcp.coherence.paths import coherence_paths

touch(root / "pid_retiree", str(os.getpid()))
if os.environ.get("STAGE2_NEUTRALIZE_PRESERVATION"):
    # SENSITIVITY-ONLY (never set in the shipped test): simulate the pre-A2
    # retirement that does not preserve referenced records — the record is
    # DELETED at incorporation, the preserved assertion fails, and the
    # killed proof-holder's sweep then finds no proof (a barrier plan).
    mlg.sent_verified_transaction_references = (
        lambda jobs_root, account_scope_id: (frozenset(), None)
    )
paths = coherence_paths(ACCOUNT, jobs_root=JOBS)
assert wait_for_file(root / "proof_ready", timeout=120)
result = asyncio.run(run_checkpoint_rotation(
    paths,
    snapshot_dir=root / "snapshots",
    config=s04_checkpoint_config(record_threshold=1),
))
from stage2_harness import write_result
write_result(root / "retiree_result.json", {"status": result.status})
touch(root / "retiree_done")
"""
)

# ---------------------------------------------------------------------------
# The adopter (fresh unpopulated view over the preserved lineage)
# ---------------------------------------------------------------------------

_ADOPTER = (
    _COMMON
    + """
from stage2_harness import write_result
from workflowy_mcp.coherence.adoption import adopt_manifest_head, unpopulated_cache_view
from workflowy_mcp.coherence.cache_view import CacheViewPublisher
from workflowy_mcp.coherence.paths import coherence_paths

touch(root / "pid_adopter", str(os.getpid()))
paths = coherence_paths(ACCOUNT, jobs_root=JOBS)
assert wait_for_file(root / "retiree_done", timeout=120)
publisher = CacheViewPublisher(unpopulated_cache_view())
adoption = asyncio.run(adopt_manifest_head(
    paths=paths, publisher=publisher, snapshot_dir=str(root / "snapshots"),
))
write_result(root / "adopter_result.json", {
    "disposition": adoption.disposition,
    "to_sequence": adoption.to_sequence,
    "node_ids": sorted(adoption.view.nodes_by_id),
})
"""
)


# @beacon[
#   id=auto-beacon@test_retirement_preserves_referenced_record_then_clean_reap_then_retires-0wo0,
#   role=test_retirement_preserves_referenced_record_then_clean_reap_then_retires,
#   slice_labels=mci-harness-tests,
#   kind=ast,
# ]
def test_retirement_preserves_referenced_record_then_clean_reap_then_retires(tmp_path):
    """TEST 1: the retiree's checkpoint incorporates the record but the A2
    preservation DEFERS its physical retirement while a sent/verified lease
    references it; the adopter converges over the preserved lineage; the
    proof-holder's real death then reaps CLEANLY (the preserved residue
    served the exact proof — no barrier); with the reference gone, ordinary
    maintenance finally retires the residue."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_TOPO)

    proof = launch_actor(_PROOF_HOLDER, str(tmp_path), str(REPO), "die")
    assert wait_for_file(tmp_path / "proof_ready", timeout=60)
    ready = (tmp_path / "proof_ready").read_text().split()
    lease_id, sequence = ready[0], int(ready[1])
    record_path = env.paths.journal_dir / journal_record_filename(sequence)

    retiree = launch_actor(_RETIREE, str(tmp_path), str(REPO))
    adopter = launch_actor(_ADOPTER, str(tmp_path), str(REPO))
    try:
        r_retiree = read_result(tmp_path / "retiree_result.json", timeout=120)
        assert r_retiree == {"status": "published"}, r_retiree
        manifest = read_manifest(env.paths, required=True)
        assert manifest.epoch_number == 1
        assert sequence < manifest.journal_floor_seq  # incorporated
        # PRESERVED: the referenced record was NOT physically retired.
        assert record_path.exists()

        # The adopter converges over the preserved lineage (third process).
        r_adopter = read_result(tmp_path / "adopter_result.json", timeout=120)
        assert r_adopter["disposition"] == "epoch_reloaded"
        assert r_adopter["to_sequence"] == sequence
        assert "committed" in r_adopter["node_ids"]

        # The proof-holder dies for real at verified (before journaled).
        touch(tmp_path / "proof_release")
        out, err = proof.communicate(timeout=60)
        assert proof.returncode == 42, f"proof-holder did not die at its kill point:\n{err}"
        time.sleep(0.05)  # let the OS reap the handle (classification beat)

        # The sweep finds the EXACT proof in the preserved residue: CLEAN
        # reap, no recovery plan, no barrier.
        sweep = gov.sweep_region_governance(env.jobs_root)
        assert lease_id in sweep.reaped_mutation_lease_ids
        assert sweep.mutation_recovery_plans == []
        assert sweep.mutation_barrier_required == []
        assert read_manifest(env.paths).dirty_status.active is False

        # With the reference gone, ordinary maintenance finally retires.
        retired, warnings = retire_incorporated_journal_records(env.paths)
        assert warnings == []
        assert retired == 1
        assert not record_path.exists()

        pids = collect_distinct_pids(tmp_path, ["proof", "retiree", "adopter"])
        assert len(set(pids.values())) == 3
    finally:
        if proof.poll() is None:
            touch(tmp_path / "proof_release")
            proof.communicate(timeout=30)
        finish_actor(retiree, label="retiree")
        finish_actor(adopter, label="adopter")


def test_referenced_record_retires_after_lease_reaches_journaled(tmp_path):
    """TEST 2 (the journaled branch): the referenced record is preserved
    through incorporation; once the lease reaches ``journaled`` (artifact
    still present on disk), ordinary maintenance retires the residue —
    journaled leases never block retirement."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_TOPO)

    proof = launch_actor(_PROOF_HOLDER, str(tmp_path), str(REPO), "journal")
    assert wait_for_file(tmp_path / "proof_ready", timeout=60)
    ready = (tmp_path / "proof_ready").read_text().split()
    _lease_id, sequence = ready[0], int(ready[1])
    record_path = env.paths.journal_dir / journal_record_filename(sequence)

    retiree = launch_actor(_RETIREE, str(tmp_path), str(REPO))
    try:
        r_retiree = read_result(tmp_path / "retiree_result.json", timeout=120)
        assert r_retiree == {"status": "published"}, r_retiree
        assert record_path.exists()  # preserved while sent/verified

        # The lease reaches journaled (artifact remains on disk).
        touch(tmp_path / "proof_journal")
        assert wait_for_file(tmp_path / "proof_journaled", timeout=60)
        artifact = mlg.mutation_lease_path_for(_lease_id, env.jobs_root)
        assert artifact.exists()
        assert mlg.read_mutation_lease_set(artifact).phase == "journaled"

        # Ordinary maintenance now retires the residue.
        retired, warnings = retire_incorporated_journal_records(env.paths)
        assert warnings == []
        assert retired == 1
        assert not record_path.exists()

        pids = collect_distinct_pids(tmp_path, ["proof", "retiree"])
        assert len(set(pids.values())) == 2
    finally:
        finish_actor(proof, label="proof-holder (journaled)")
        finish_actor(retiree, label="retiree")
