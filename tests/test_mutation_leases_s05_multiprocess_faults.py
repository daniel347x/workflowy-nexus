"""S05 §18.9 + Family 5 — real-subprocess kill-point matrix at every
lease-phase boundary, plus genuine two-OS-process exclusion proofs on real
filesystem governance artifacts (never in-process lock mocking).

At every kill point exactly ONE of these holds after the sweep (+advance):
  - no mutation sent + lease gone (clean reap, no barrier)
  - verified transaction journaled + lease gone (proof reap)
  - hard barrier active
  - barrier_required artifact retained and globally hard-stopping
"""

from __future__ import annotations

from pathlib import Path

import pytest
from coherence_harness import launch_subprocess, run_subprocess, wait_for_file
from mutation_lease_harness import ACCOUNT_A, make_lease_env

from workflowy_mcp import carto_job_governance as gov
from workflowy_mcp import mutation_lease_governance as mlg
from workflowy_mcp.coherence.schema import read_manifest

REPO = Path(__file__).parent.parent
SRC = REPO / "src"

_PREAMBLE = f"""
import asyncio, os, sys
sys.path.insert(0, r"{SRC}")
from workflowy_mcp.coherence.paths import coherence_paths
from workflowy_mcp import mutation_lease_governance as mlg
ACCOUNT = "a" * 32
CACHE = {{
    "vault": {{"id": "vault"}},
    "repo": {{"id": "repo", "parent_id": "vault"}},
    "file": {{"id": "file", "parent_id": "repo"}},
}}
def regions():
    return [mlg.build_region_child_set("file", cache_by_id=CACHE)]
JOBS = sys.argv[1]
paths = coherence_paths(ACCOUNT, jobs_root=JOBS)
async def acquire():
    return await mlg.acquire_mutation_lease_set_async(
        account_scope_id=ACCOUNT, operation_kind="fault_op",
        regions=regions(), jobs_root=JOBS, cache_by_id=CACHE,
    )
"""

_JOURNAL_HELPERS = """
from workflowy_mcp.coherence.journal_store import append_journal_transaction
from workflowy_mcp.coherence.effects import SemanticEffect
from workflowy_mcp.coherence.schema import JournalProducer
def append_tx(tx_id):
    producer = JournalProducer(pid=os.getpid(), pid_create_time=1.0, owner_kind="process", ownership_kind="none")
    return append_journal_transaction(
        paths, operation_kind="fault_op",
        effects=[SemanticEffect.node_create({"id": "fx", "name": "fx", "parent_id": None, "priority": 0, "createdAt": 1, "modifiedAt": 1, "completed": None, "note": "", "data": None})],
        producer=producer, transaction_id=tx_id,
    )
"""


def _driver(body: str) -> str:
    return _PREAMBLE + body + "\n"


def _leases(env):
    directory = gov.governance_paths(env.jobs_root).mutation_leases_dir
    return list(directory.glob("*.lease.json")) if directory.exists() else []


def _sweep_and_advance(env):
    sweep = gov.sweep_region_governance(env.jobs_root)
    return sweep


async def _advance(env, sweep):
    if sweep.mutation_recovery_plans:
        return await mlg.advance_mutation_recovery_plans_async(
            env.jobs_root, sweep.mutation_recovery_plans
        )
    return {"plans": []}


def test_kill_before_lease_artifact(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A)
    code = _driver('os._exit(42)')
    proc = run_subprocess(code, str(env.jobs_root))
    assert proc.returncode == 42, proc.stderr
    sweep = _sweep_and_advance(env)
    assert _leases(env) == []
    assert sweep.mutation_recovery_plans == []
    assert read_manifest(env.paths).dirty_status.active is False


def test_kill_after_artifact_acquired(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A)
    code = _driver(
        "handle = asyncio.run(acquire())\n"
        "assert (handle.artifact_path)\n"
        "os._exit(42)"
    )
    proc = run_subprocess(code, str(env.jobs_root))
    assert proc.returncode == 42, proc.stderr
    sweep = _sweep_and_advance(env)
    # Dead at acquired → clean reap, no barrier, no plan.
    assert _leases(env) == []
    assert len(sweep.reaped_mutation_lease_ids) == 1
    assert sweep.mutation_recovery_plans == []
    assert read_manifest(env.paths).dirty_status.active is False


def test_kill_before_sent_phase_write(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A)
    code = _driver(
        "handle = asyncio.run(acquire())\n"
        "# dies BEFORE the sent phase write: indistinguishable from acquired\n"
        "os._exit(42)"
    )
    proc = run_subprocess(code, str(env.jobs_root))
    assert proc.returncode == 42, proc.stderr
    sweep = _sweep_and_advance(env)
    assert _leases(env) == []
    assert len(sweep.reaped_mutation_lease_ids) == 1
    assert read_manifest(env.paths).dirty_status.active is False


def test_kill_after_sent_fsync_before_send(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A)
    code = _driver(
        "handle = asyncio.run(acquire())\n"
        "asyncio.run(mlg.mark_mutation_sent(handle, jobs_root=JOBS))\n"
        "# durable sent, but the network mutation never left the machine:\n"
        "# one conservative recovery refresh is the designed cost\n"
        "os._exit(42)"
    )
    proc = run_subprocess(code, str(env.jobs_root))
    assert proc.returncode == 42, proc.stderr
    sweep = _sweep_and_advance(env)
    assert [plan["lease_id"] for plan in sweep.mutation_recovery_plans]
    asyncio_run(_advance(env, sweep))
    assert read_manifest(env.paths).dirty_status.active is True
    assert read_manifest(env.paths).dirty_status.reason_code == "lease_owner_died_after_send"
    assert _leases(env) == []


def test_kill_after_send_before_verified(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A)
    code = _driver(
        "handle = asyncio.run(acquire())\n"
        "asyncio.run(mlg.mark_mutation_sent(handle, jobs_root=JOBS))\n"
        "open(os.path.join(JOBS, 'send-marker'), 'w').write('sent')\n"
        "os._exit(42)"
    )
    proc = run_subprocess(code, str(env.jobs_root))
    assert proc.returncode == 42, proc.stderr
    assert (env.jobs_root / "send-marker").exists()  # the mutation really left
    sweep = _sweep_and_advance(env)
    assert sweep.mutation_recovery_plans
    asyncio_run(_advance(env, sweep))
    assert read_manifest(env.paths).dirty_status.active is True


def test_kill_after_verified_before_journal(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A)
    code = _driver(
        "handle = asyncio.run(acquire())\n"
        "asyncio.run(mlg.mark_mutation_sent(handle, jobs_root=JOBS))\n"
        "asyncio.run(mlg.mark_mutation_verified(handle, 'canonical_get', jobs_root=JOBS))\n"
        "os._exit(42)"
    )
    proc = run_subprocess(code, str(env.jobs_root))
    assert proc.returncode == 42, proc.stderr
    sweep = _sweep_and_advance(env)
    assert sweep.mutation_recovery_plans
    asyncio_run(_advance(env, sweep))
    assert read_manifest(env.paths).dirty_status.active is True
    assert _leases(env) == []


def test_kill_after_journal_record_before_journaled_phase(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A)
    code = _driver(
        _JOURNAL_HELPERS
        + "handle = asyncio.run(acquire())\n"
        + "asyncio.run(mlg.mark_mutation_sent(handle, jobs_root=JOBS))\n"
        + "asyncio.run(mlg.mark_mutation_verified(handle, 'canonical_get', jobs_root=JOBS))\n"
        + "record, _m = append_tx(handle.transaction_id)\n"
        + "# crash AFTER the journal record + head are durable but BEFORE the\n"
        + "# journaled phase write: exact-transaction proof must recover clean\n"
        + "os._exit(42)"
    )
    proc = run_subprocess(code, str(env.jobs_root))
    assert proc.returncode == 42, proc.stderr
    sweep = _sweep_and_advance(env)
    assert len(sweep.reaped_mutation_lease_ids) == 1
    assert sweep.mutation_recovery_plans == []
    assert read_manifest(env.paths).dirty_status.active is False
    assert _leases(env) == []


def test_kill_after_journaled_before_cache_apply(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A)
    code = _driver(
        _JOURNAL_HELPERS
        + "handle = asyncio.run(acquire())\n"
        + "asyncio.run(mlg.mark_mutation_sent(handle, jobs_root=JOBS))\n"
        + "asyncio.run(mlg.mark_mutation_verified(handle, 'canonical_get', jobs_root=JOBS))\n"
        + "record, _m = append_tx(handle.transaction_id)\n"
        + "asyncio.run(mlg.mark_mutation_journaled(handle, record.sequence, record.transaction_id, jobs_root=JOBS))\n"
        + "os._exit(42)"
    )
    proc = run_subprocess(code, str(env.jobs_root))
    assert proc.returncode == 42, proc.stderr
    sweep = _sweep_and_advance(env)
    assert len(sweep.reaped_mutation_lease_ids) == 1
    assert read_manifest(env.paths).dirty_status.active is False


def test_kill_after_cache_apply_before_release(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A)
    code = _driver(
        _JOURNAL_HELPERS
        + "handle = asyncio.run(acquire())\n"
        + "asyncio.run(mlg.mark_mutation_sent(handle, jobs_root=JOBS))\n"
        + "asyncio.run(mlg.mark_mutation_verified(handle, 'canonical_get', jobs_root=JOBS))\n"
        + "record, _m = append_tx(handle.transaction_id)\n"
        + "asyncio.run(mlg.mark_mutation_journaled(handle, record.sequence, record.transaction_id, jobs_root=JOBS))\n"
        + "# (process-local cache application is replay-recoverable)\n"
        + "os._exit(42)"
    )
    proc = run_subprocess(code, str(env.jobs_root))
    assert proc.returncode == 42, proc.stderr
    sweep = _sweep_and_advance(env)
    assert len(sweep.reaped_mutation_lease_ids) == 1
    assert read_manifest(env.paths).dirty_status.active is False


# ---------------------------------------------------------------------------
# Family 5 — two REAL OS processes contending on real artifacts
# ---------------------------------------------------------------------------


def test_two_process_same_parent_serialization(tmp_path):
    """Lease-vs-lease exclusion proven across two REAL processes: the holder
    owns the region; the contender's bounded wait sees the live conflict,
    polls outside the mutex, and acquires only after the holder's release —
    two distinct lease ids, zero overlap in time."""
    env = make_lease_env(tmp_path, ACCOUNT_A)
    holder_code = _driver(
        "handle = asyncio.run(acquire())\n"
        "open(os.path.join(JOBS, 'a-acquired'), 'w').write(handle.lease_id)\n"
        "import time\n"
        "time.sleep(1.5)\n"
        "asyncio.run(mlg.release_mutation_lease_set_async(handle, disposition='nothing_sent', jobs_root=JOBS))\n"
        "open(os.path.join(JOBS, 'a-released'), 'w').write(handle.lease_id)\n"
        "os._exit(0)"
    )
    waiter_code = _driver(
        "import time\n"
        "deadline = time.monotonic() + 10\n"
        "while not os.path.exists(os.path.join(JOBS, 'a-acquired')):\n"
        "    assert time.monotonic() < deadline\n"
        "    time.sleep(0.02)\n"
        "handle = asyncio.run(mlg._acquire_lease_with_bounded_wait_async(\n"
        "    account_scope_id=ACCOUNT, operation_kind='fault_op', regions=regions(),\n"
        "    jobs_root=JOBS, cache_by_id=CACHE, wait_seconds=10.0, poll_seconds=0.05))\n"
        "assert os.path.exists(os.path.join(JOBS, 'a-released'))\n"
        "open(os.path.join(JOBS, 'b-acquired'), 'w').write(handle.lease_id)\n"
        "asyncio.run(mlg.release_mutation_lease_set_async(handle, disposition='nothing_sent', jobs_root=JOBS))\n"
        "os._exit(0)"
    )
    holder = launch_subprocess(holder_code, str(env.jobs_root))
    waiter = launch_subprocess(waiter_code, str(env.jobs_root))
    holder_out, holder_err = holder.communicate(timeout=30)
    waiter_out, waiter_err = waiter.communicate(timeout=30)
    assert holder.returncode == 0, holder_err
    assert waiter.returncode == 0, waiter_err
    a_id = (env.jobs_root / "a-acquired").read_text()
    b_id = (env.jobs_root / "b-acquired").read_text()
    assert a_id and b_id and a_id != b_id
    assert _leases(env) == []


def test_two_process_lease_vs_carto_exclusion(tmp_path):
    """Lease-vs-CARTO exclusion proven with a REAL holder process: while the
    child owns the region, the parent's CARTO admission refuses with
    retry_after; after the child exits, admission succeeds."""
    env = make_lease_env(tmp_path, ACCOUNT_A)
    holder_code = _driver(
        "handle = asyncio.run(acquire())\n"
        "open(os.path.join(JOBS, 'holder-acquired'), 'w').write(handle.lease_id)\n"
        "import time\n"
        "time.sleep(2.0)\n"
        "asyncio.run(mlg.release_mutation_lease_set_async(handle, disposition='nothing_sent', jobs_root=JOBS))\n"
        "os._exit(0)"
    )
    holder = launch_subprocess(holder_code, str(env.jobs_root))
    assert wait_for_file(env.jobs_root / "holder-acquired", timeout=10)
    cache = {
        "vault": {"id": "vault"},
        "repo": {"id": "repo", "parent_id": "vault"},
        "file": {"id": "file", "parent_id": "repo"},
    }
    footprint = gov.compute_footprint(None, "file", cache, kind="file")
    with pytest.raises(gov.AdmissionRefusal) as exc_info:
        gov.admit_carto_job_locked(
            job_file=env.jobs_root / "carto-job.json",
            job_payload={"id": "carto-job", "type": "CARTO_REFRESH"},
            job_type="CARTO_REFRESH",
            dedupe_key="9" * 64,
            account_scope_id=env.account,
            footprint=footprint,
            launcher="agent",
            parent_job_id=None,
            prepared=False,
            jobs_root=env.jobs_root,
            live_mutation_lease_view=cache,
        )
    assert exc_info.value.kind == "overlap_conflict"
    assert exc_info.value.details["conflict"]["owner_kind"] == "mutation_lease"
    assert exc_info.value.details["retry_after"] <= 2.0
    holder.wait(timeout=30)
    assert holder.returncode == 0, holder.stderr.read() if holder.stderr else ""
    admission = gov.admit_carto_job_locked(
        job_file=env.jobs_root / "carto-job.json",
        job_payload={"id": "carto-job", "type": "CARTO_REFRESH"},
        job_type="CARTO_REFRESH",
        dedupe_key="8" * 64,
        account_scope_id=env.account,
        footprint=footprint,
        launcher="agent",
        parent_job_id=None,
        prepared=False,
        jobs_root=env.jobs_root,
        live_mutation_lease_view=cache,
    )
    assert admission["success"] is True


def asyncio_run(coro):
    import asyncio

    return asyncio.run(coro)
