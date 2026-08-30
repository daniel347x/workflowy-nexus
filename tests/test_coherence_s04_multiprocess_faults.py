"""S04 §12.1/§12.2 — crash/fault completion: subprocess kill points at every
atomic transition of the barrier and the checkpoint, plus cross-actor
concurrency (barrier vs append, one-flight checkpoint, atomic readers).
"""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import pytest
from coherence_harness import (
    ACCOUNT_A,
    make_coherence_root,
    run_reader_loop,
    run_subprocess,
    s02_node,
    s04_append_n,
    s04_checkpoint_config,
    s04_install_base_manifest,
    s04_raise_barrier,
    s04_write_base_snapshot,
)

from workflowy_mcp.coherence import (
    parse_journal_record_filename,
    read_manifest,
    read_refresh_claim,
    run_checkpoint_rotation,
)

_KILL_CHECKPOINT_DRIVER = r"""
import asyncio
import sys

sys.path.insert(0, sys.argv[3] + "/tests")
from pathlib import Path

from coherence_harness import (
    ACCOUNT_A,
    make_coherence_root,
    s02_exit_ops,
    s02_node,
    s04_append_n,
    s04_checkpoint_config,
    s04_install_base_manifest,
    s04_write_base_snapshot,
)
from workflowy_mcp.coherence import DurableFileOps, run_checkpoint_rotation


def main() -> None:
    seam = sys.argv[1]
    root = Path(sys.argv[2])
    paths = make_coherence_root(root, ACCOUNT_A)
    snapshot_dir = root / "nodes_export_cache"
    base = s04_write_base_snapshot(
        paths, snapshot_dir, [s02_node("a")], epoch_number=0, epoch_id="b" * 32
    )
    s04_install_base_manifest(paths, base_snapshot_path=base, epoch_id="b" * 32)
    s04_append_n(paths, 3)

    if seam == "unlink":
        from workflowy_mcp.carto_job_governance import (
            _default_mkdir,
            _default_replace,
            _default_tmp_name,
            _default_unlink,
            _default_write_fsync,
        )

        import os

        def _exit_unlink(path):
            # Exit ONLY on a journal-record unlink (retirement); the atomic
            # writer's own-temp cleanups pass through to the real unlink.
            if getattr(path, "parent", None) is not None and path.parent.name == "journal":
                os._exit(42)
            _default_unlink(path)

        fs_ops = DurableFileOps(
            write_fsync=_default_write_fsync,
            replace=_default_replace,
            mkdir=_default_mkdir,
            unlink=_exit_unlink,
            tmp_name=_default_tmp_name,
        )
    else:
        times = 1
        point = seam
        if seam.startswith("claim_replace:"):
            point, _, raw = seam.partition(":")
            times = int(raw)
        fs_ops = s02_exit_ops(point, times=times)
    asyncio.run(
        run_checkpoint_rotation(
            paths,
            snapshot_dir=snapshot_dir,
            config=s04_checkpoint_config(record_threshold=2),
            fs_ops=fs_ops,
        )
    )


main()
"""

_KILL_BARRIER_DRIVER = r"""
import sys

sys.path.insert(0, sys.argv[2] + "/tests")
from pathlib import Path

from coherence_harness import (
    ACCOUNT_A,
    make_coherence_root,
    s02_exit_ops,
    s04_raise_barrier,
)


def main() -> None:
    root = Path(sys.argv[1])
    paths = make_coherence_root(root, ACCOUNT_A)
    s04_raise_barrier(
        paths, transaction_id="tx-kill", fs_ops=s02_exit_ops("manifest_replace")
    )


main()
"""

_KILL_SEAL_DRIVER = r"""
import sys

sys.path.insert(0, sys.argv[2] + "/tests")
from pathlib import Path

from coherence_harness import (
    ACCOUNT_A,
    make_coherence_root,
    s02_exit_ops,
    s04_append,
)


def main() -> None:
    root = Path(sys.argv[1])
    paths = make_coherence_root(root, ACCOUNT_A)
    s04_append(paths, transaction_id="tx-kill", fs_ops=s02_exit_ops("record_replace"))


main()
"""


def _snapshot_dir(root: Path) -> Path:
    return root / "nodes_export_cache"


def _based_manifest(paths, root: Path) -> None:
    base = s04_write_base_snapshot(
        paths, _snapshot_dir(root), [s02_node("a")], epoch_number=0, epoch_id="b" * 32
    )
    s04_install_base_manifest(paths, base_snapshot_path=base, epoch_id="b" * 32)


def _journal_sequences(paths) -> list[int]:
    if not paths.journal_dir.exists():
        return []
    return sorted(
        seq
        for entry in paths.journal_dir.iterdir()
        if (seq := parse_journal_record_filename(entry.name)) is not None
    )


def _rotate(paths, root: Path, *, threshold: int = 2):
    return asyncio.run(
        run_checkpoint_rotation(
            paths,
            snapshot_dir=_snapshot_dir(root),
            config=s04_checkpoint_config(record_threshold=threshold),
        )
    )


# ---------------------------------------------------------------------------
# §12.2 checkpoint kill matrix
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "seam",
    ["candidate_temp_write", "candidate_replace", "manifest_replace"],
    ids=["before_candidate_write", "after_candidate_replace", "before_epoch_publish"],
)
def test_kill_before_epoch_publish_leaves_old_lineage(tmp_path, seam):
    root = tmp_path / "kill"
    root.mkdir()
    completed = run_subprocess(
        _KILL_CHECKPOINT_DRIVER, seam, str(root), str(Path.cwd()), timeout=120.0
    )
    assert completed.returncode != 0  # the os._exit kill landed
    paths = make_coherence_root(root, ACCOUNT_A, bootstrap=False)
    manifest = read_manifest(paths, required=True)
    # Old epoch wholly authoritative — never a half epoch.
    assert manifest.epoch_number == 0
    assert manifest.epoch_id == "b" * 32
    assert manifest.base_incorporated_through_seq == 0
    assert manifest.journal_head_seq == 3
    # Dead-owner recovery on the next rotation: the failed claim is recovered
    # and a successor publishes E+1 cleanly.
    result = _rotate(paths, root)
    assert result.status == "published", result.warnings
    manifest = read_manifest(paths, required=True)
    assert manifest.epoch_number == 1
    assert manifest.base_incorporated_through_seq == 3


def test_kill_after_publish_before_terminal_recovers_completed(tmp_path):
    root = tmp_path / "kill"
    root.mkdir()
    completed = run_subprocess(
        _KILL_CHECKPOINT_DRIVER,
        "claim_replace:3",  # the post-publish 'completed' terminal write
        str(root),
        str(Path.cwd()),
        timeout=120.0,
    )
    assert completed.returncode != 0
    paths = make_coherence_root(root, ACCOUNT_A, bootstrap=False)
    manifest = read_manifest(paths, required=True)
    # The NEW epoch is already wholly authoritative (publish completed).
    assert manifest.epoch_number == 1
    assert manifest.base_incorporated_through_seq == 3
    claim = read_refresh_claim(paths)
    assert claim is not None and not claim.is_terminal  # terminal write never ran
    # Dead-owner recovery classifies by manifest target identity: completed.
    from coherence_harness import s04_producer

    from workflowy_mcp.coherence import SemanticEffect, seal_verified_journal_transaction

    seal_verified_journal_transaction(
        paths,
        operation_kind="test",
        effects=[SemanticEffect.tombstone(["post-kill"])],
        producer=s04_producer(),
    )
    result = _rotate(paths, root, threshold=1)
    assert result.status == "published", result.warnings
    recovered = read_refresh_claim(paths)
    assert recovered is not None and recovered.is_terminal
    manifest = read_manifest(paths, required=True)
    assert manifest.epoch_number == 2


def test_kill_during_journal_retirement_leaves_retryable_residue(tmp_path):
    root = tmp_path / "kill"
    root.mkdir()
    completed = run_subprocess(
        _KILL_CHECKPOINT_DRIVER, "unlink", str(root), str(Path.cwd()), timeout=120.0
    )
    assert completed.returncode != 0
    paths = make_coherence_root(root, ACCOUNT_A, bootstrap=False)
    manifest = read_manifest(paths, required=True)
    # New epoch authoritative; retirement died mid-flight (residue remains).
    assert manifest.epoch_number == 1
    assert _journal_sequences(paths) == [1, 2, 3]
    # The next maintenance pass retires the residue (even a not-due rotation
    # retries below-floor cleanup at start).
    result = _rotate(paths, root, threshold=500)
    assert result.status == "not_due"
    assert _journal_sequences(paths) == []


# ---------------------------------------------------------------------------
# §12.1 barrier / seal kill points
# ---------------------------------------------------------------------------


def test_kill_during_barrier_manifest_write_raises_nothing(tmp_path):
    root = tmp_path / "kill"
    root.mkdir()
    completed = run_subprocess(
        _KILL_BARRIER_DRIVER, str(root), str(Path.cwd()), timeout=60.0
    )
    assert completed.returncode != 0
    paths = make_coherence_root(root, ACCOUNT_A, bootstrap=False)
    manifest = read_manifest(paths, required=True)
    # The barrier was never durably written; the manifest is intact.
    assert manifest.dirty_status.active is False
    assert manifest.dirty_status.generation == 0


def test_kill_at_record_write_commits_nothing_and_raises_no_barrier(tmp_path):
    root = tmp_path / "kill"
    root.mkdir()
    completed = run_subprocess(
        _KILL_SEAL_DRIVER, str(root), str(Path.cwd()), timeout=60.0
    )
    assert completed.returncode != 0
    paths = make_coherence_root(root, ACCOUNT_A, bootstrap=False)
    manifest = read_manifest(paths, required=True)
    assert manifest.journal_head_seq == 0
    assert manifest.dirty_status.active is False
    assert _journal_sequences(paths) == []


# ---------------------------------------------------------------------------
# Concurrency: barrier vs append; one-flight checkpoint; atomic readers
# ---------------------------------------------------------------------------


def test_barrier_and_append_serialize_without_lost_state(tmp_path):
    """IN-PROCESS THREAD serialization (honest label, S04 Remediation Chain 2):
    useful thread-level coverage of the mutex discipline; the GENUINE
    cross-process twin (barrier raiser + journal appender as separate live
    subprocesses) lives in tests/test_coherence_s04_multiprocess_acceptance.py."""
    paths = make_coherence_root(tmp_path, ACCOUNT_A)
    errors: list[BaseException] = []
    from coherence_harness import s04_append

    def _appends() -> None:
        try:
            for _ in range(5):
                s04_append(paths)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def _barriers() -> None:
        try:
            for index in range(3):
                s04_raise_barrier(paths, transaction_id=f"tx-concurrent-{index}")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_appends), threading.Thread(target=_barriers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    manifest = read_manifest(paths, required=True)
    assert manifest.journal_head_seq == 5
    assert manifest.dirty_status.active is True
    assert manifest.dirty_status.generation == 3
    # The journal tail remains contiguous (no torn interleaving).
    assert _journal_sequences(paths) == [1, 2, 3, 4, 5]


def test_concurrent_rotations_publish_exactly_once(tmp_path):
    """IN-PROCESS THREAD one-flight coverage (honest label, S04 Remediation
    Chain 2): the GENUINE cross-process twin (two checkpoint requesters as
    separate live subprocesses sharing the fixed claim) lives in
    tests/test_coherence_s04_multiprocess_acceptance.py."""
    paths = make_coherence_root(tmp_path, ACCOUNT_A)
    _based_manifest(paths, tmp_path)
    s04_append_n(paths, 3)
    outcomes: list = []
    errors: list[BaseException] = []

    def _rotate_sync() -> None:
        try:
            outcomes.append(_rotate(paths, tmp_path))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_rotate_sync) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    statuses = sorted(result.status for result in outcomes)
    # Exactly ONE publication (the other racer either defers on the live
    # claim or finds the tail already compacted — both are correct one-flight
    # outcomes; the epoch advances exactly once either way).
    assert statuses.count("published") == 1
    assert statuses[0] in ("deferred_publisher_busy", "not_due")
    assert statuses[1] == "published"
    manifest = read_manifest(paths, required=True)
    assert manifest.epoch_number == 1  # epoch advanced EXACTLY once


def test_lock_free_readers_observe_only_complete_manifests(tmp_path):
    paths = make_coherence_root(tmp_path, ACCOUNT_A)
    _based_manifest(paths, tmp_path)
    s04_append_n(paths, 3)
    stop = threading.Event()
    result_holder: dict = {}

    def _reader() -> None:
        result_holder["result"] = run_reader_loop(paths.manifest_path, stop, poll=0.0005)

    reader = threading.Thread(target=_reader)
    reader.start()
    rotate_result = _rotate(paths, tmp_path)
    stop.set()
    reader.join()
    assert rotate_result.status == "published", rotate_result.warnings
    reader_result = result_holder["result"]
    assert reader_result.torn == 0
    assert reader_result.unexpected == []
    assert reader_result.reads > 0
