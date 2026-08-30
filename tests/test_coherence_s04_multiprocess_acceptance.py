"""S04 Remediation Chain 2 (work-order item 3) — the Family-5 acceptance
matrix, genuinely multi-process.

Every actor below is a REAL live subprocess sharing one coherence root;
synchronization is deterministic file/event barriers (sentinel files via
the harness's ``launch_subprocess`` / ``wait_for_file`` / ``touch``), never
probabilistic sleeps.  This file supersedes the S04-era evidence that read
as "two real processes" while running one actor per ordering (the U/C
reducer-order test) and in-process thread pairs (barrier-vs-append and
concurrent-rotation) — those remain as honest sequential/in-process
coverage in their own files; THIS file is the cross-process evidence.

Matrix:
1. barrier raiser and journal appender as separate live subprocesses;
2. two checkpoint requesters as separate live subprocesses sharing the
   fixed RefreshPublicationClaim;
3. checkpoint publisher versus full-refresh publisher in BOTH claim-first
   orderings;
4. U (exact-node UPDATE) and C (sibling CREATE + child-order) as separate
   process actors, each publishing only its own transaction, forced U→C
   and C→U, then replay / checkpoint / reload with the same three oracles.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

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
)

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
# 1. Barrier raiser + journal appender as separate live subprocesses
# ---------------------------------------------------------------------------

_APPEND_ACTOR = r"""
import sys
sys.path.insert(0, sys.argv[2] + "/tests")
from pathlib import Path
from coherence_harness import ACCOUNT_A, make_coherence_root, s04_append_n, touch, wait_for_file

root = Path(sys.argv[1])
paths = make_coherence_root(root, ACCOUNT_A, bootstrap=False)
assert wait_for_file(root / "go", timeout=30)
s04_append_n(paths, 5)
touch(root / "append_done")
print("appended")
"""

_BARRIER_ACTOR = r"""
import sys
sys.path.insert(0, sys.argv[2] + "/tests")
from pathlib import Path
from coherence_harness import ACCOUNT_A, make_coherence_root, s04_raise_barrier, touch, wait_for_file

root = Path(sys.argv[1])
paths = make_coherence_root(root, ACCOUNT_A, bootstrap=False)
assert wait_for_file(root / "go", timeout=30)
for index in range(3):
    s04_raise_barrier(paths, transaction_id=f"tx-actor-{index}")
touch(root / "barrier_done")
print("barriers raised")
"""


def test_barrier_raiser_and_journal_appender_as_separate_subprocesses(tmp_path):
    """Two REAL processes — one appending journal records, one raising
    barriers — contend on ONE coherence root.  The cross-process mutex
    serializes every artifact: the journal tail is complete and contiguous,
    distinct barrier events produce strictly increasing generations, and no
    valid append clears or masks the barrier (§11.2)."""

    root = tmp_path / "share"
    paths = make_coherence_root(root, ACCOUNT_A)
    appender = launch_subprocess(_APPEND_ACTOR, str(root), str(REPO))
    raiser = launch_subprocess(_BARRIER_ACTOR, str(root), str(REPO))
    touch(root / "go")
    out_a, err_a = appender.communicate(timeout=120)
    out_b, err_b = raiser.communicate(timeout=120)
    assert appender.returncode == 0, f"appender failed:\n{err_a}"
    assert raiser.returncode == 0, f"raiser failed:\n{err_b}"
    manifest = read_manifest(paths, required=True)
    assert manifest.journal_head_seq == 5
    assert _journal_sequences(paths) == [1, 2, 3, 4, 5]
    assert manifest.dirty_status.active is True
    assert manifest.dirty_status.generation == 3


# ---------------------------------------------------------------------------
# 2. Two checkpoint requesters as separate live subprocesses
# ---------------------------------------------------------------------------

_CHECKPOINT_ACTOR = r"""
import asyncio
import json
import sys
sys.path.insert(0, sys.argv[2] + "/tests")
from pathlib import Path
from coherence_harness import ACCOUNT_A, make_coherence_root, s04_checkpoint_config, wait_for_file
from workflowy_mcp.coherence import run_checkpoint_rotation

root = Path(sys.argv[1])
paths = make_coherence_root(root, ACCOUNT_A, bootstrap=False)
assert wait_for_file(root / "go", timeout=30)
result = asyncio.run(
    run_checkpoint_rotation(
        paths,
        snapshot_dir=root / "nodes_export_cache",
        config=s04_checkpoint_config(record_threshold=2),
    )
)
print(json.dumps({"status": result.status}))
"""


def test_two_checkpoint_requesters_as_separate_subprocesses(tmp_path):
    """Two REAL checkpoint requesters race on the ONE fixed
    RefreshPublicationClaim: exactly one epoch publication; the loser lands
    on an explicit non-publication disposition (deduped / deferred / the
    Chain-1 post-acquisition not_due revalidation)."""

    root = tmp_path / "share"
    paths, _sd = _based_root(root, records=3)
    first = launch_subprocess(_CHECKPOINT_ACTOR, str(root), str(REPO))
    second = launch_subprocess(_CHECKPOINT_ACTOR, str(root), str(REPO))
    touch(root / "go")
    out1, err1 = first.communicate(timeout=120)
    out2, err2 = second.communicate(timeout=120)
    assert first.returncode == 0, f"first requester failed:\n{err1}"
    assert second.returncode == 0, f"second requester failed:\n{err2}"
    statuses = sorted(
        json.loads(out.strip().splitlines()[-1])["status"] for out in (out1, out2)
    )
    assert statuses.count("published") == 1, statuses
    assert statuses[0] in ("deduped", "deferred_publisher_busy", "not_due"), statuses
    manifest = read_manifest(paths, required=True)
    assert manifest.epoch_number == 1  # the epoch advanced EXACTLY once
    assert manifest.base_incorporated_through_seq == 3


# ---------------------------------------------------------------------------
# 3. Checkpoint publisher vs full-refresh publisher — both claim-first orders
# ---------------------------------------------------------------------------

_CHECKPOINT_HOLDER = r"""
import asyncio
import json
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
    # candidate snapshot write): signal held, then await the release.
    if path.parent.name != "journal" and "nodes_export_snapshot" in path.name:
        touch(root / "ck_holding")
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
touch(root / "fr_launched")
outcome = asyncio.run(
    run_full_refresh(
        paths=paths,
        fetch=s02_fetch(s02_make_export([s02_node("fr-node")])),
        refresh_kind="system",
        settle_seconds=0,
        snapshot_dir=root / "nodes_export_cache",
        poll_seconds=0.05,
        max_wait_seconds=60,
    )
)
print(json.dumps({"status": outcome.status, "epoch_number": outcome.epoch_number}))
"""


def test_checkpoint_first_full_refresh_waits_and_publishes_after(tmp_path):
    """Claim-first ordering A: the CHECKPOINT publisher wins the fixed
    claim; the full-refresh publisher (a second REAL subprocess) cannot
    publish concurrently — it waits through the claim lifecycle and
    publishes only after the checkpoint's epoch is durable."""

    root = tmp_path / "share"
    paths, _sd = _based_root(root, records=3)
    ck = launch_subprocess(_CHECKPOINT_HOLDER, str(root), str(REPO))
    assert wait_for_file(root / "ck_holding", timeout=90), "checkpoint never held the claim"
    fr = launch_subprocess(_FULL_REFRESH_ACTOR, str(root), str(REPO))
    assert wait_for_file(root / "fr_launched", timeout=30), "full refresh never launched"
    touch(root / "release_ck")
    out_ck, err_ck = ck.communicate(timeout=180)
    out_fr, err_fr = fr.communicate(timeout=180)
    assert ck.returncode == 0, f"checkpoint holder failed:\n{err_ck}"
    assert fr.returncode == 0, f"full-refresh actor failed:\n{err_fr}"
    r_ck = json.loads(out_ck.strip().splitlines()[-1])
    r_fr = json.loads(out_fr.strip().splitlines()[-1])
    assert r_ck["status"] == "published", r_ck
    assert r_ck["incorporated"] == 3
    # Serialization proof: the full refresh published ONLY after the
    # checkpoint — the checkpoint's E+1, then the refresh's E+2.
    assert r_fr == {"status": "published", "epoch_number": 2}
    manifest = read_manifest(paths, required=True)
    assert manifest.epoch_number == 2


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


def test_full_refresh_first_checkpoint_defers_then_publishes_after(tmp_path):
    """Claim-first ordering B: the FULL-REFRESH publisher wins the fixed
    claim; the checkpoint requester (a second REAL subprocess) defers
    WITHOUT waiting (defer-not-queue, §10.1), and a later checkpoint
    publishes cleanly once the refresh's epoch is durable."""

    root = tmp_path / "share"
    paths, snapshot_dir = _based_root(root, records=3)
    fr = launch_subprocess(_FULL_REFRESH_HOLDER, str(root), str(REPO))
    assert wait_for_file(root / "fr_holding", timeout=90), "full refresh never held the claim"
    ck = launch_subprocess(_CHECKPOINT_DEFER_ACTOR, str(root), str(REPO))
    out_ck, err_ck = ck.communicate(timeout=120)
    assert ck.returncode == 0, f"checkpoint defer actor failed:\n{err_ck}"
    r_ck = json.loads(out_ck.strip().splitlines()[-1])
    # Defer-not-queue: the checkpoint refuses to contend with the active
    # full-refresh publisher and does NOT publish.
    assert r_ck == {"status": "deferred_publisher_busy"}, r_ck
    assert wait_for_file(root / "ck_done", timeout=30)
    touch(root / "release_fr")
    out_fr, err_fr = fr.communicate(timeout=180)
    assert fr.returncode == 0, f"full-refresh holder failed:\n{err_fr}"
    r_fr = json.loads(out_fr.strip().splitlines()[-1])
    assert r_fr == {"status": "published", "epoch_number": 1}
    # A later checkpoint over the post-refresh tail publishes E+2.
    s04_append_n(paths, 2)
    result = asyncio.run(
        run_checkpoint_rotation(
            paths,
            snapshot_dir=snapshot_dir,
            config=s04_checkpoint_config(record_threshold=2),
        )
    )
    assert result.status == "published", result.warnings
    manifest = read_manifest(paths, required=True)
    assert manifest.epoch_number == 2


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
