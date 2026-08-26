"""S01 §13.4 — journal physical protocol and durability tests."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest
from coherence_harness import (
    ACCOUNT_A,
    ACCOUNT_B,
    InjectedFault,
    fault_ops,
    make_coherence_root,
)

from workflowy_mcp.coherence import (
    JournalProducer,
    SemanticEffect,
    append_journal_transaction,
    inspect_journal,
    journal_record_filename,
    read_manifest,
)
from workflowy_mcp.coherence.errors import (
    CoherenceAccountMismatchError,
    JournalIntegrityError,
    JournalPublicationError,
)
from workflowy_mcp.coherence.journal_store import _read_record_file
from workflowy_mcp.coherence.paths import coherence_paths


def _producer() -> JournalProducer:
    return JournalProducer(
        pid=os.getpid(), pid_create_time=1.0, owner_kind="process", ownership_kind="none"
    )


def _effects() -> list[SemanticEffect]:
    return [SemanticEffect.tombstone(["ghost"])]


def _append(paths, **kwargs):
    return append_journal_transaction(
        paths, operation_kind="test", effects=_effects(), producer=_producer(), **kwargs
    )


# ---------------------------------------------------------------------------
# Happy path and head/record ordering
# ---------------------------------------------------------------------------


def test_record_durable_before_head_advances(tmp_path):
    paths = make_coherence_root(tmp_path, ACCOUNT_A)
    record, manifest = _append(paths)
    assert record.sequence == 1 and manifest.journal_head_seq == 1
    record_path = paths.journal_dir / journal_record_filename(1)
    assert record_path.exists()
    on_disk = _read_record_file(record_path, paths)
    assert on_disk == record
    assert read_manifest(paths).journal_head_seq == 1


def test_record_filename_20_digit_decimal(tmp_path):
    assert journal_record_filename(1) == "00000000000000000001.json"
    assert journal_record_filename(123) == "00000000000000000123.json"


def test_two_appends_chain_and_inspect(tmp_path):
    paths = make_coherence_root(tmp_path, ACCOUNT_A)
    _append(paths)
    record2, manifest2 = _append(paths)
    assert record2.previous_sequence == 1 and manifest2.journal_head_seq == 2
    report = inspect_journal(paths, read_manifest(paths))
    assert report["active_range_records"] == [1, 2]
    assert report["contiguous_active_range"] and not report["above_head"]


# ---------------------------------------------------------------------------
# Fault points around the record write
# ---------------------------------------------------------------------------


def test_failure_before_record_write_leaves_head_unchanged(tmp_path):
    paths = make_coherence_root(tmp_path, ACCOUNT_A)
    with pytest.raises(InjectedFault):
        _append(paths, fs_ops=fault_ops("before_record_temp_write"))
    assert read_manifest(paths).journal_head_seq == 0
    assert inspect_journal(paths, read_manifest(paths))["above_head"] == []


def test_failure_before_record_replace_leaves_head_unchanged(tmp_path):
    paths = make_coherence_root(tmp_path, ACCOUNT_A)
    with pytest.raises(InjectedFault):
        _append(paths, fs_ops=fault_ops("before_record_replace"))
    manifest = read_manifest(paths)
    assert manifest.journal_head_seq == 0
    # the un-replaced temp was cleaned; no committed/orphan record
    assert inspect_journal(paths, manifest)["above_head"] == []


def test_death_after_record_replace_before_manifest_leaves_recoverable_orphan(tmp_path):
    paths = make_coherence_root(tmp_path, ACCOUNT_A)
    with pytest.raises(InjectedFault):
        _append(paths, fs_ops=fault_ops("after_record_replace_before_manifest"))
    assert read_manifest(paths).journal_head_seq == 0
    report = inspect_journal(paths, read_manifest(paths))
    assert report["above_head"] == [1]
    # A later locked open adopts the valid orphan exactly once.
    record, manifest = _append(paths)
    assert manifest.journal_head_seq == 2
    assert record.sequence == 2 and record.previous_sequence == 1
    assert inspect_journal(paths, read_manifest(paths))["active_range_records"] == [1, 2]


def test_valid_orphan_adopted_exactly_once_on_reopen(tmp_path):
    paths = make_coherence_root(tmp_path, ACCOUNT_A)
    record1, _ = _append(paths)
    # Simulate a crash-after-record/pre-head for seq 2 by writing the record
    # file manually (durably) without advancing the head.
    from workflowy_mcp.coherence.durable_io import atomic_write_json_durable
    from workflowy_mcp.coherence.schema import JournalTransaction

    orphan = JournalTransaction(
        schema_version=1,
        account_scope_id=ACCOUNT_A,
        sequence=2,
        previous_sequence=1,
        transaction_id="orphan" + "0" * 26,
        published_epoch_id=record1.published_epoch_id,
        operation_kind="test",
        committed_at="2026-11-01T00:00:00+00:00",
        producer=_producer(),
        verification=(),
        effects=tuple(_effects()),
    )
    atomic_write_json_durable(paths.journal_dir / journal_record_filename(2), orphan.to_dict())
    record, manifest = _append(paths)  # triggers recovery, then appends seq 3
    assert manifest.journal_head_seq == 3
    assert record.sequence == 3
    report = inspect_journal(paths, read_manifest(paths))
    assert report["active_range_records"] == [1, 2, 3] and not report["above_head"]


def test_invalid_above_head_evidence_quarantined_fail_closed(tmp_path):
    paths = make_coherence_root(tmp_path, ACCOUNT_A)
    _append(paths)
    bad = paths.journal_dir / journal_record_filename(2)
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(JournalIntegrityError):
        _append(paths)
    report = inspect_journal(paths, read_manifest(paths))
    assert len(report["quarantined"]) == 1
    assert report["quarantined"][0].endswith(bad.name)
    assert read_manifest(paths).journal_head_seq == 1


def test_gap_above_head_quarantined(tmp_path):
    paths = make_coherence_root(tmp_path, ACCOUNT_A)
    _append(paths)
    gap = paths.journal_dir / journal_record_filename(5)
    gap.write_text("{}", encoding="utf-8")
    with pytest.raises(JournalIntegrityError):
        _append(paths)
    assert len(inspect_journal(paths, read_manifest(paths))["quarantined"]) == 1


def test_wrong_account_orphan_quarantined(tmp_path):
    paths = make_coherence_root(tmp_path, ACCOUNT_A)
    record1, _ = _append(paths)
    from workflowy_mcp.coherence.durable_io import atomic_write_json_durable
    from workflowy_mcp.coherence.schema import JournalTransaction

    foreign = JournalTransaction(
        schema_version=1,
        account_scope_id=ACCOUNT_B,
        sequence=2,
        previous_sequence=1,
        transaction_id="foreign" + "0" * 25,
        published_epoch_id=record1.published_epoch_id,
        operation_kind="test",
        committed_at="2026-11-01T00:00:00+00:00",
        producer=_producer(),
        verification=(),
        effects=tuple(_effects()),
    )
    atomic_write_json_durable(paths.journal_dir / journal_record_filename(2), foreign.to_dict())
    with pytest.raises(CoherenceAccountMismatchError):
        _append(paths)
    # account-mismatch evidence is quarantined as invalid lineage
    assert len(inspect_journal(paths, read_manifest(paths))["quarantined"]) == 1


def test_manifest_pointing_at_missing_committed_record_fails_closed(tmp_path):
    paths = make_coherence_root(tmp_path, ACCOUNT_A)
    _append(paths)
    _append(paths)
    os.remove(paths.journal_dir / journal_record_filename(1))
    with pytest.raises(JournalIntegrityError):
        _append(paths)
    # not auto-healed: head unchanged, nothing quarantined
    assert read_manifest(paths).journal_head_seq == 2


def test_malformed_committed_record_fails_closed(tmp_path):
    paths = make_coherence_root(tmp_path, ACCOUNT_A)
    _append(paths)
    (paths.journal_dir / journal_record_filename(1)).write_text("{broken", encoding="utf-8")
    with pytest.raises(JournalIntegrityError):
        _append(paths)


def test_manifest_fault_before_replace_keeps_orphan_evidence(tmp_path):
    paths = make_coherence_root(tmp_path, ACCOUNT_A)
    with pytest.raises((InjectedFault, JournalPublicationError)):
        _append(paths, fs_ops=fault_ops("before_manifest_replace"))
    # record durable above head; head unchanged; adoptable later
    assert read_manifest(paths).journal_head_seq == 0
    report = inspect_journal(paths, read_manifest(paths))
    assert report["above_head"] == [1]


# ---------------------------------------------------------------------------
# Concurrent real processes — one contiguous stream per account
# ---------------------------------------------------------------------------


def test_concurrent_processes_append_one_contiguous_stream(tmp_path):
    paths = make_coherence_root(tmp_path, ACCOUNT_A)
    jobs_root = str(paths.account_root.parent.parent)
    code = """
import os, sys
from workflowy_mcp.coherence import (
    JournalProducer, SemanticEffect, append_journal_transaction, coherence_paths,
)
paths = coherence_paths(sys.argv[1], jobs_root=sys.argv[2])
producer = JournalProducer(pid=os.getpid(), pid_create_time=1.0,
                           owner_kind='process', ownership_kind='none')
for _ in range(4):
    append_journal_transaction(
        paths,
        operation_kind='test',
        effects=[SemanticEffect.tombstone(['x'])],
        producer=producer,
        cache_by_id={'x': {'id': 'x'}},
    )
print('DONE')
"""
    workers = [
        subprocess.Popen(
            [sys.executable, "-c", code, ACCOUNT_A, jobs_root],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(3)
    ]
    for worker in workers:
        out, err = worker.communicate(timeout=60)
        assert worker.returncode == 0, err
        assert "DONE" in out
    report = inspect_journal(paths, read_manifest(paths))
    assert read_manifest(paths).journal_head_seq == 12
    assert report["active_range_records"] == list(range(1, 13))
    assert report["contiguous_active_range"]


def test_two_account_scopes_have_independent_streams(tmp_path):
    paths_a = make_coherence_root(tmp_path, ACCOUNT_A)
    jobs_root = paths_a.account_root.parent.parent
    paths_b = coherence_paths(ACCOUNT_B, jobs_root=jobs_root)
    from workflowy_mcp.coherence import initialize_manifest_if_absent, new_bootstrap_manifest

    initialize_manifest_if_absent(paths_b, new_bootstrap_manifest(ACCOUNT_B))
    _append(paths_a)
    _append(paths_a)
    _append(paths_b)
    assert read_manifest(paths_a).journal_head_seq == 2
    assert read_manifest(paths_b).journal_head_seq == 1
    assert paths_a.journal_dir != paths_b.journal_dir
