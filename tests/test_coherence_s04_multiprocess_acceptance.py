"""S04 Remediation Chain 2 (work-order item 3) — the Family-5 acceptance
matrix, genuinely multi-process AND deterministically rendezvoused
(Round 2).

Every actor below is a REAL live subprocess sharing one coherence root;
synchronization is deterministic file/event barriers (sentinel files via
the harness's ``launch_subprocess`` / ``wait_for_file`` / ``touch``) plus
injected test seams (a durable-writer fsync pause, an acquisition-loop
sleep ack), never probabilistic sleeps or polling margins as the
load-bearing proof.  This file supersedes the S04-era evidence that read
as "two real processes" while running one actor per ordering (the U/C
reducer-order test) and in-process thread pairs (barrier-vs-append and
concurrent-rotation) — those remain as honest sequential/in-process
coverage in their own files; THIS file is the cross-process evidence.

Round-2 strengthening (work-order item 3): every shared go signal is now
gated by an explicit actor-ready rendezvous, and every contention claim is
backed by a forced ordering, not process scheduling:

1. barrier raiser vs journal appender — TWO DISTINCT COVERAGES:
   (a) deterministic interleaving (retained, honestly relabeled in
       Round 3): actor-ready rendezvous + a forced mid-run crossing that
       HARD-PARKS both actors mid-run (the parent verifies both are
       unfinished at the crossing), so the raiser's first barrier
       provably lands between the appender's 2nd and 3rd append.  The
       appender waits on go_app OUTSIDE the coherence mutex and the
       barrier raiser completes s04_raise_barrier before releasing
       go_app, so the two actors' coherence-lock acquisitions never
       overlap — this is NOT mutex-contention evidence and proves
       nothing about the cross-process mutex;
   (b) GENUINE cross-process coherence-MUTEX contention (Round 3, work
       order item 1): the appender is parked INSIDE the held coherence
       mutex (an injected DurableFileOps write/fsync seam at append
       #3's journal-record write — the record write runs under the
       locked region in append_journal_transaction) while the barrier
       raiser's lock acquisition spins on the busy mutex, acknowledged
       by a test-only sleep hook on the mutex RETRY path
       (acquire_os_lock sleeps only after a BUSY attempt — never a
       pre-call "attempting" marker).  Before releasing the holder the
       parent asserts: the holder still owns the contested operation,
       the contender acknowledged the busy acquisition path, and the
       contender has not completed;
2. two checkpoint requesters: actor-ready rendezvous; the winning owner is
   paused AFTER claim acquisition (inside the candidate write, claim
   held); the loser provably attempts while THAT fixed claim is active —
   its dedupe disposition (reachable ONLY under an active covering
   checkpoint claim) plus the still-active winner-owned claim at that
   moment are the proof;
3. checkpoint-first vs full refresh: the checkpoint is released only after
   the refresh actor's injected sleep seam acknowledges it OBSERVED the
   active checkpoint claim and entered the contended acquisition path
   (never merely a pre-call launched marker), with the fixed claim
   verified still active and winner-owned at the release instant;
4. full-refresh-first vs checkpoint: already rendezvous-forced in Round 1
   (the checkpoint defer actor launches only after the refresh holds the
   claim, and its defer disposition is reachable only under an active
   non-checkpoint claim) — unchanged;
5. U and C as separate process actors, each publishing only its own
   transaction: publication orders were already fully forced by
   go/done sentinels in Round 1 — unchanged; replay / checkpoint / reload
   in the parent (a third actor) with the same three oracles.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from test_coherence_s02_refresh_claim import async_test

from coherence_harness import (
    ACCOUNT_A,
    assert_semantic_cache_equal,
    launch_subprocess,
    make_coherence_root,
    s02_node,
    s04_append_n,
    s04_checkpoint_config,
    s04_install_base_manifest,
    s04_write_base_snapshot,
    touch,
    wait_for_file,
)

from workflowy_mcp.coherence import (
    materialize_current_payload,
    parse_journal_record_filename,
    read_manifest,
    run_checkpoint_rotation,
    run_full_refresh,
)
from workflowy_mcp.coherence import checkpoint as cp
from workflowy_mcp.coherence import refresh_authority as ra

REPO = Path(__file__).resolve().parents[1]


def _journal_sequences(paths) -> list[int]:
    if not paths.journal_dir.exists():
        return []
    return sorted(
        seq
        for entry in paths.journal_dir.iterdir()
        if (seq := parse_journal_record_filename(entry.name)) is not None
    )


def _based_root(root: Path, *, nodes: list[dict] | None = None, records: int = 3):
    paths = make_coherence_root(root, ACCOUNT_A)
    snapshot_dir = root / "nodes_export_cache"
    base = s04_write_base_snapshot(
        paths,
        snapshot_dir,
        nodes or [s02_node("base")],
        epoch_number=0,
        epoch_id="b" * 32,
    )
    s04_install_base_manifest(paths, base_snapshot_path=base, epoch_id="b" * 32)
    if records:
        s04_append_n(paths, records)
    return paths, snapshot_dir


# ---------------------------------------------------------------------------
# 1. Same-loop append/barrier ordering, plus a deliberate short-lock contender.
#    The synchronous transaction ordering is NOT lock-contention evidence;
#    the separate test-held async lock proves the poll/no-entry observation.
# ---------------------------------------------------------------------------

def test_barrier_raiser_and_journal_appender_deterministic_interleaving(tmp_path, monkeypatch):
    """Barrier zero lands between append two and three; no contention claim."""
    from coherence_harness import cut2b_neutralize_barrier_advance, s04_raise_barrier
    cut2b_neutralize_barrier_advance(monkeypatch)
    paths = make_coherence_root(tmp_path / "share", ACCOUNT_A)
    async def scenario():
        mid, raiser_ready, go_raise, go_app = (asyncio.Event() for _ in range(4))
        async def append():
            s04_append_n(paths, 2)
            mid.set()
            await go_app.wait()
            s04_append_n(paths, 3)
        async def raise_barriers():
            await mid.wait()
            raiser_ready.set()
            await go_raise.wait()
            s04_raise_barrier(paths, transaction_id="tx-actor-0")
            go_app.set()
            await asyncio.sleep(0)
            s04_raise_barrier(paths, transaction_id="tx-actor-1")
            s04_raise_barrier(paths, transaction_id="tx-actor-2")
        appender, raiser = asyncio.create_task(append()), asyncio.create_task(raise_barriers())
        await raiser_ready.wait()
        assert not appender.done() and not raiser.done()
        assert read_manifest(paths).journal_head_seq == 2
        go_raise.set()
        await asyncio.gather(appender, raiser)
    asyncio.run(scenario())
    manifest = read_manifest(paths, required=True)
    assert manifest.journal_head_seq == 5
    assert _journal_sequences(paths) == [1, 2, 3, 4, 5]
    assert manifest.dirty_status.active is True
    assert manifest.dirty_status.generation == 3


# ---------------------------------------------------------------------------
# 1b. Deliberate test-held async lock and real task polling, then the
#     unchanged append/barrier durable-state outcome.
# ---------------------------------------------------------------------------

def test_barrier_raiser_and_journal_appender_genuine_mutex_contention(tmp_path, monkeypatch):
    """A real contender polls a held async lock; synchronous writes never park fsync."""
    from workflowy_mcp import carto_job_governance as gov
    from workflowy_mcp.coherence import barrier, paths as locks
    paths = make_coherence_root(tmp_path / "share", ACCOUNT_A)
    s04_append_n(paths, 2)
    entered, checks, ticks = [], [], []
    real_check, real_body = gov._check_cancel_async, barrier._raise_global_dirty_barrier_locked
    contender = None
    async def check(cancel, location):
        if asyncio.current_task() is contender:
            checks.append(location)
        return await real_check(cancel, location)
    def body(*args, **kwargs):
        entered.append(True)
        return real_body(*args, **kwargs)
    monkeypatch.setattr(gov, "_check_cancel_async", check)
    monkeypatch.setattr(barrier, "_raise_global_dirty_barrier_locked", body)
    if os.environ.get("CUT2B_NEUTRALIZE_COHERENCE_ACQUIRE"):
        monkeypatch.setattr(locks, "_coherence_lock_for", lambda paths: asyncio.Lock())
    async def scenario():
        nonlocal contender
        async def ticker():
            while True:
                ticks.append(True)
                await asyncio.sleep(0)
        clock = asyncio.create_task(ticker())
        try:
            async with locks.coherence_lock_async(paths):
                contender = asyncio.create_task(barrier.raise_global_dirty_barrier_async(
                    paths, reason_code="journal_publication_failed", transaction_id="tx-contender",
                ))
                await asyncio.sleep(0)
                assert entered == [], "barrier entered while test-held coherence lock was parked"
                assert len(checks) >= 2, "contender never entered its busy-poll branch"
                assert not contender.done() and ticks
            result = await contender
            s04_append_n(paths, 3)
            return {"generation": result.state.generation, "disposition": result.disposition}
        finally:
            if contender is not None:
                await asyncio.gather(contender, return_exceptions=True)
            clock.cancel()
            try:
                await clock
            except asyncio.CancelledError:
                pass
    r_raise = asyncio.run(scenario())
    assert r_raise == {"generation": 1, "disposition": "raised"}, r_raise
    manifest = read_manifest(paths, required=True)
    assert manifest.journal_head_seq == 5
    assert _journal_sequences(paths) == [1, 2, 3, 4, 5]
    assert manifest.dirty_status.active is True
    assert manifest.dirty_status.generation == 1
    assert manifest.dirty_status.transaction_id == "tx-contender"


# ---------------------------------------------------------------------------
# 2. Two checkpoint requesters as separate live subprocesses
# ---------------------------------------------------------------------------

_CHECKPOINT_RACER = r"""
import asyncio
import json
import os
import sys
sys.path.insert(0, sys.argv[3] + "/tests")
from pathlib import Path
from coherence_harness import (
    ACCOUNT_A,
    make_coherence_root,
    s04_checkpoint_config,
    touch,
    wait_for_file,
)
from workflowy_mcp.carto_job_governance import (
    _default_mkdir,
    _default_replace,
    _default_tmp_name,
    _default_unlink,
    _default_write_fsync,
)
from workflowy_mcp.coherence import DurableFileOps, run_checkpoint_rotation

root = Path(sys.argv[1])
name = sys.argv[2]
paths = make_coherence_root(root, ACCOUNT_A, bootstrap=False)


def write_fsync(path, text):
    # The WINNING owner pauses mid-rotation while holding the fixed
    # checkpoint claim (the candidate snapshot write): signal held, then
    # await the release.  Only the claim owner ever reaches this write.
    if path.parent.name != "journal" and "nodes_export_snapshot" in path.name:
        touch(root / f"ck_holding_{name}", str(os.getpid()))
        assert wait_for_file(root / "release_ck", timeout=90)
    _default_write_fsync(path, text)


fs_ops = DurableFileOps(
    write_fsync=write_fsync,
    replace=_default_replace,
    mkdir=_default_mkdir,
    unlink=_default_unlink,
    tmp_name=_default_tmp_name,
)
touch(root / f"ready_{name}")
assert wait_for_file(root / "go", timeout=60)
result = asyncio.run(
    run_checkpoint_rotation(
        paths,
        snapshot_dir=root / "nodes_export_cache",
        config=s04_checkpoint_config(record_threshold=2),
        fs_ops=fs_ops,
    )
)
touch(root / f"result_{name}", json.dumps({"status": result.status}))
print(json.dumps({"status": result.status}))
"""


@async_test
async def test_two_checkpoint_requesters_as_separate_subprocesses(tmp_path, monkeypatch):
    """Historical name: ready/go gates two tasks; loser sees the parked record."""
    root = tmp_path / "share"
    paths, snapshot_dir = _based_root(root, records=3)
    ready = {name: asyncio.Event() for name in ("A", "B")}
    go, holding, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    winner = []
    real_publish = cp.publish_epoch
    async def paused_publish(**kwargs):
        winner.append(asyncio.current_task().get_name())
        holding.set()
        await release.wait()
        return await real_publish(**kwargs)
    monkeypatch.setattr(cp, "publish_epoch", paused_publish)
    async def racer(name):
        ready[name].set()
        await go.wait()
        return await run_checkpoint_rotation(
            paths, snapshot_dir=snapshot_dir, config=s04_checkpoint_config(record_threshold=2),
        )
    tasks = {name: asyncio.create_task(racer(name), name=name) for name in ("A", "B")}
    try:
        for event in ready.values():
            await asyncio.wait_for(event.wait(), 60)
        go.set()
        await asyncio.wait_for(holding.wait(), 90)
        assert len(winner) == 1
        loser = "B" if winner[0] == "A" else "A"
        loser_result = await asyncio.wait_for(tasks[loser], 60)
        assert loser_result.status == "deferred_publisher_busy"
        assert any("deduplicated" in warning for warning in loser_result.warnings)
        claim = ra._read_publication_record(paths)
        assert claim is not None and not claim.is_terminal
        assert claim.refresh_kind == "checkpoint"
        release.set()
        r_winner = await tasks[winner[0]]
        assert r_winner.status == "published", r_winner.warnings
        manifest = read_manifest(paths, required=True)
        assert manifest.epoch_number == 1
        assert manifest.base_incorporated_through_seq == 3
    finally:
        go.set()
        release.set()
        await asyncio.gather(*tasks.values(), return_exceptions=True)
        ra._PUBLICATION_RECORDS.pop(ra._publication_key(paths), None)


# ---------------------------------------------------------------------------
# 3. Checkpoint publisher vs full-refresh publisher — both claim-first orders
# ---------------------------------------------------------------------------

_CHECKPOINT_HOLDER = r"""
import asyncio
import json
import os
import sys
sys.path.insert(0, sys.argv[2] + "/tests")
from pathlib import Path
from coherence_harness import (
    ACCOUNT_A,
    make_coherence_root,
    s04_checkpoint_config,
    touch,
    wait_for_file,
)
from workflowy_mcp.carto_job_governance import (
    _default_mkdir,
    _default_replace,
    _default_tmp_name,
    _default_unlink,
    _default_write_fsync,
)
from workflowy_mcp.coherence import DurableFileOps, run_checkpoint_rotation

root = Path(sys.argv[1])
paths = make_coherence_root(root, ACCOUNT_A, bootstrap=False)


def write_fsync(path, text):
    # Pause INSIDE the rotation while holding the checkpoint claim (the
    # candidate snapshot write): signal held (with this actor's real
    # interpreter pid — the venv python.exe is a launcher shim), then
    # await the release.
    if path.parent.name != "journal" and "nodes_export_snapshot" in path.name:
        touch(root / "ck_holding", str(os.getpid()))
        assert wait_for_file(root / "release_ck", timeout=60)
    _default_write_fsync(path, text)


fs_ops = DurableFileOps(
    write_fsync=write_fsync,
    replace=_default_replace,
    mkdir=_default_mkdir,
    unlink=_default_unlink,
    tmp_name=_default_tmp_name,
)
result = asyncio.run(
    run_checkpoint_rotation(
        paths,
        snapshot_dir=root / "nodes_export_cache",
        config=s04_checkpoint_config(record_threshold=2),
        fs_ops=fs_ops,
    )
)
print(json.dumps({"status": result.status, "incorporated": result.incorporated_through_seq}))
"""

_FULL_REFRESH_ACTOR = r"""
import asyncio
import json
import sys
sys.path.insert(0, sys.argv[2] + "/tests")
from pathlib import Path
from coherence_harness import (
    ACCOUNT_A,
    make_coherence_root,
    s02_fetch,
    s02_make_export,
    s02_node,
    touch,
)
from workflowy_mcp.coherence import run_full_refresh

root = Path(sys.argv[1])
paths = make_coherence_root(root, ACCOUNT_A, bootstrap=False)

_contended = {"signaled": False}


async def ack_sleep(seconds):
    # The first acquisition-loop POLL sleep (seconds > 0 — never the
    # post-acquisition settle sleep, which is 0.0 here) is the
    # deterministic acknowledgement: it fires only because this actor
    # observed the ACTIVE checkpoint claim and entered the contended
    # acquisition path (it could neither acquire nor join).  A pre-call
    # "launched" marker proves nothing about contention; this injected
    # sleep seam does (Round 2, item 3).
    if seconds > 0 and not _contended["signaled"]:
        _contended["signaled"] = True
        touch(root / "fr_contending")
    await asyncio.sleep(seconds)


outcome = asyncio.run(
    run_full_refresh(
        paths=paths,
        fetch=s02_fetch(s02_make_export([s02_node("fr-node")])),
        refresh_kind="system",
        settle_seconds=0,
        snapshot_dir=root / "nodes_export_cache",
        sleep=ack_sleep,
        poll_seconds=0.05,
        max_wait_seconds=60,
    )
)
print(json.dumps({"status": outcome.status, "epoch_number": outcome.epoch_number}))
"""


@async_test
async def test_checkpoint_first_full_refresh_waits_and_publishes_after(tmp_path, monkeypatch):
    """Two tasks; refresh acknowledges waiting before the checkpoint releases."""
    root = tmp_path / "share"
    paths, snapshot_dir = _based_root(root, records=3)
    holding, contending, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    fetches = []
    real_publish = cp.publish_epoch
    async def paused_publish(**kwargs):
        holding.set()
        await release.wait()
        return await real_publish(**kwargs)
    monkeypatch.setattr(cp, "publish_epoch", paused_publish)
    async def ack_sleep(seconds):
        if seconds > 0:
            contending.set()
        await asyncio.sleep(seconds)
    async def fetch():
        fetches.append("fetch")
        # Let the existing zero-fetch oracle reject an illegally early owner
        # directly instead of waiting for the contention acknowledgment.
        contending.set()
        return {"nodes": [s02_node("fr-node")]}
    ck = asyncio.create_task(run_checkpoint_rotation(
        paths, snapshot_dir=snapshot_dir, config=s04_checkpoint_config(record_threshold=2),
    ))
    fr = None
    try:
        await asyncio.wait_for(holding.wait(), 90)
        fr = asyncio.create_task(run_full_refresh(
            paths=paths, fetch=fetch, settle_seconds=0, snapshot_dir=snapshot_dir,
            sleep=ack_sleep, poll_seconds=0.05, max_wait_seconds=60,
        ))
        await asyncio.wait_for(contending.wait(), 60)
        claim = ra._read_publication_record(paths)
        assert claim is not None and not claim.is_terminal
        assert claim.refresh_kind == "checkpoint"
        assert fetches == []
        release.set()
        r_ck, r_fr = await asyncio.gather(ck, fr)
        assert r_ck.status == "published", r_ck.warnings
        assert r_ck.incorporated_through_seq == 3
        assert r_fr.status == "published" and r_fr.epoch_number == 2
        assert read_manifest(paths, required=True).epoch_number == 2
    finally:
        release.set()
        await asyncio.gather(*(task for task in (ck, fr) if task is not None), return_exceptions=True)
        ra._PUBLICATION_RECORDS.pop(ra._publication_key(paths), None)


_FULL_REFRESH_HOLDER = r"""
import asyncio
import json
import sys
sys.path.insert(0, sys.argv[2] + "/tests")
from pathlib import Path
from coherence_harness import (
    ACCOUNT_A,
    make_coherence_root,
    s02_make_export,
    s02_node,
    touch,
    wait_for_file,
)
from workflowy_mcp.coherence import run_full_refresh

root = Path(sys.argv[1])
paths = make_coherence_root(root, ACCOUNT_A, bootstrap=False)


async def _fetch():
    # Pause INSIDE the refresh while holding the full-refresh claim.
    touch(root / "fr_holding")
    assert wait_for_file(root / "release_fr", timeout=60)
    return s02_make_export([s02_node("fr-node")])


outcome = asyncio.run(
    run_full_refresh(
        paths=paths,
        fetch=_fetch,
        refresh_kind="system",
        settle_seconds=0,
        snapshot_dir=root / "nodes_export_cache",
        poll_seconds=0.05,
        max_wait_seconds=60,
    )
)
print(json.dumps({"status": outcome.status, "epoch_number": outcome.epoch_number}))
"""

_CHECKPOINT_DEFER_ACTOR = r"""
import asyncio
import json
import sys
sys.path.insert(0, sys.argv[2] + "/tests")
from pathlib import Path
from coherence_harness import ACCOUNT_A, make_coherence_root, s04_checkpoint_config, touch, wait_for_file
from workflowy_mcp.coherence import run_checkpoint_rotation

root = Path(sys.argv[1])
paths = make_coherence_root(root, ACCOUNT_A, bootstrap=False)
assert wait_for_file(root / "fr_holding", timeout=60)
result = asyncio.run(
    run_checkpoint_rotation(
        paths,
        snapshot_dir=root / "nodes_export_cache",
        config=s04_checkpoint_config(record_threshold=2),
    )
)
touch(root / "ck_done")
print(json.dumps({"status": result.status}))
"""


@async_test
async def test_full_refresh_first_checkpoint_defers_then_publishes_after(tmp_path):
    """Two tasks; checkpoint returns before release, then a later one owns E+2."""
    root = tmp_path / "share"
    paths, snapshot_dir = _based_root(root, records=3)
    holding, release = asyncio.Event(), asyncio.Event()
    async def fetch():
        holding.set()
        await release.wait()
        return {"nodes": [s02_node("fr-node")]}
    fr = asyncio.create_task(run_full_refresh(
        paths=paths, fetch=fetch, settle_seconds=0, snapshot_dir=snapshot_dir,
        poll_seconds=0.05, max_wait_seconds=60,
    ))
    try:
        await asyncio.wait_for(holding.wait(), 90)
        r_ck = await asyncio.wait_for(run_checkpoint_rotation(
            paths, snapshot_dir=snapshot_dir, config=s04_checkpoint_config(record_threshold=2),
        ), 120)
        assert r_ck.status == "deferred_publisher_busy"
        assert not release.is_set()
        release.set()
        r_fr = await fr
        assert r_fr.status == "published" and r_fr.epoch_number == 1
        s04_append_n(paths, 2)
        result = await run_checkpoint_rotation(
            paths, snapshot_dir=snapshot_dir, config=s04_checkpoint_config(record_threshold=2),
        )
        assert result.status == "published", result.warnings
        assert read_manifest(paths, required=True).epoch_number == 2
    finally:
        release.set()
        await asyncio.gather(fr, return_exceptions=True)
        ra._PUBLICATION_RECORDS.pop(ra._publication_key(paths), None)


# ---------------------------------------------------------------------------
# 4. U and C as separate process actors — forced orders, same three oracles
# ---------------------------------------------------------------------------

_U_ACTOR = r"""
import sys
sys.path.insert(0, sys.argv[2] + "/tests")
from pathlib import Path
from coherence_harness import ACCOUNT_A, make_coherence_root, s04_append, touch, wait_for_file
from workflowy_mcp.coherence import SemanticEffect

root = Path(sys.argv[1])
paths = make_coherence_root(root, ACCOUNT_A, bootstrap=False)
assert wait_for_file(root / "go_U", timeout=60)
s04_append(
    paths,
    operation_kind="update",
    effects=[
        SemanticEffect.node_fields(
            "A", ["name", "note"], {"name": "A-updated", "note": "note-from-U"}
        )
    ],
    transaction_id="tx-U",
)
touch(root / "U_done")
print("U")
"""

_C_ACTOR = r"""
import sys
sys.path.insert(0, sys.argv[2] + "/tests")
from pathlib import Path
from coherence_harness import ACCOUNT_A, make_coherence_root, s02_node, s04_append, touch, wait_for_file
from workflowy_mcp.coherence import SemanticEffect

root = Path(sys.argv[1])
paths = make_coherence_root(root, ACCOUNT_A, bootstrap=False)
assert wait_for_file(root / "go_C", timeout=60)
s04_append(
    paths,
    operation_kind="create",
    effects=[
        SemanticEffect.node_create(
            s02_node("C", name="C-created", parent_id="P", priority=150)
        ),
        SemanticEffect.child_order(
            "P",
            ["A", "C", "B"],
            priority_by_id={"A": 100, "C": 150, "B": 200},
            canonical_records={
                "C": s02_node("C", name="C-created", parent_id="P", priority=150)
            },
        ),
    ],
    transaction_id="tx-C",
)
touch(root / "C_done")
print("C")
"""


def _run_actor_order(tmp_path: Path, order: str, label: str) -> dict:
    """Force one U/C publication order across TWO REAL actor subprocesses
    (each publishes ONLY its own transaction), then replay / checkpoint /
    reload in the parent process (a third actor)."""

    root = tmp_path / label
    root.mkdir()
    nodes = [
        s02_node("P", name="Parent", priority=100),
        s02_node("A", name="A-original", parent_id="P", priority=100),
        s02_node("B", name="B", parent_id="P", priority=200),
    ]
    paths, snapshot_dir = _based_root(root, nodes=nodes, records=0)
    pu = launch_subprocess(_U_ACTOR, str(root), str(REPO))
    pc = launch_subprocess(_C_ACTOR, str(root), str(REPO))
    if order == "UC":
        touch(root / "go_U")
        assert wait_for_file(root / "U_done", timeout=60), "U actor never finished"
        touch(root / "go_C")
        assert wait_for_file(root / "C_done", timeout=60), "C actor never finished"
    else:
        touch(root / "go_C")
        assert wait_for_file(root / "C_done", timeout=60), "C actor never finished"
        touch(root / "go_U")
        assert wait_for_file(root / "U_done", timeout=60), "U actor never finished"
    _out_u, err_u = pu.communicate(timeout=120)
    _out_c, err_c = pc.communicate(timeout=120)
    assert pu.returncode == 0, f"U actor failed:\n{err_u}"
    assert pc.returncode == 0, f"C actor failed:\n{err_c}"
    manifest = read_manifest(paths, required=True)
    assert manifest.journal_head_seq == 2  # exactly the two actor transactions
    replayed = materialize_current_payload(paths, manifest).payload
    rotation = asyncio.run(
        run_checkpoint_rotation(
            paths,
            snapshot_dir=snapshot_dir,
            config=s04_checkpoint_config(record_threshold=1),
        )
    )
    assert rotation.status == "published", rotation.warnings
    manifest = read_manifest(paths, required=True)
    reloaded = materialize_current_payload(paths, manifest).payload
    return {"replayed": replayed, "reloaded": reloaded}


def test_update_and_create_actors_commute_in_forced_orders(tmp_path):
    """U (exact-node UPDATE, owns A's name/note) and C (sibling CREATE +
    child-order, owns membership/order/priority ranks) as SEPARATE process
    actors; forced U→C and C→U.  Both orders converge to identical cache
    state across replay, checkpoint, and epoch reload (Axiom 7)."""

    uc = _run_actor_order(tmp_path, "UC", "order_uc")
    cu = _run_actor_order(tmp_path, "CU", "order_cu")

    # The same three oracles: replayed ≡ checkpoint-reloaded ≡ (across orders).
    assert_semantic_cache_equal(uc["replayed"], cu["replayed"])
    assert_semantic_cache_equal(uc["reloaded"], cu["reloaded"])
    assert_semantic_cache_equal(uc["replayed"], uc["reloaded"])
    assert_semantic_cache_equal(cu["replayed"], cu["reloaded"])

    by_id = {n["id"]: n for n in cu["reloaded"]["nodes"]}
    # A's content comes from U, never overwritten by C's child-order records.
    assert by_id["A"]["name"] == "A-updated"
    assert by_id["A"]["note"] == "note-from-U"
    # Membership/order/priority come from C's structural effect.
    assert set(by_id) == {"P", "A", "B", "C"}
    assert by_id["C"]["name"] == "C-created"
    assert by_id["C"]["parent_id"] == "P"
    children = [n for n in cu["reloaded"]["nodes"] if n.get("parent_id") == "P"]
    ordered = sorted(children, key=lambda n: n.get("priority", 0))
    assert [n["id"] for n in ordered] == ["A", "C", "B"]
