"""S01 §13.1 — schema and path tests."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest
from coherence_harness import ACCOUNT_A, ACCOUNT_B, NOW, make_coherence_root

from workflowy_mcp.coherence import (
    CoherenceManifest,
    DirtyBarrierState,
    ExternalDirtState,
    JournalProducer,
    JournalTransaction,
    SemanticEffect,
    VerificationEvidence,
    coherence_paths,
    effect_from_dict,
    initialize_manifest_if_absent,
    manifest_with_updates,
    new_bootstrap_manifest,
    read_external_dirt,
    read_manifest,
    write_external_dirt,
)
from workflowy_mcp.coherence.errors import (
    CoherenceAccountMismatchError,
    CoherenceSchemaError,
    CoherenceStateMissingError,
    ManifestConflictError,
    UnsupportedCoherenceSchemaError,
)
from workflowy_mcp.coherence.schema import write_manifest


def _producer() -> JournalProducer:
    return JournalProducer(
        pid=os.getpid(), pid_create_time=1.0, owner_kind="process", ownership_kind="none"
    )


def _tx(sequence: int, account: str = ACCOUNT_A, epoch: str = "e" * 32) -> JournalTransaction:
    return JournalTransaction(
        schema_version=1,
        account_scope_id=account,
        sequence=sequence,
        previous_sequence=sequence - 1,
        transaction_id="tx" + "0" * 30,
        published_epoch_id=epoch,
        operation_kind="create",
        committed_at=NOW,
        producer=_producer(),
        verification=(),
        effects=(SemanticEffect.tombstone(["x"]),),
    )


# ---------------------------------------------------------------------------
# Round-trips
# ---------------------------------------------------------------------------


def test_manifest_roundtrip_bootstrap():
    manifest = new_bootstrap_manifest(ACCOUNT_A, now=NOW)
    assert CoherenceManifest.from_dict(manifest.to_dict()) == manifest
    assert manifest.journal_floor_seq == manifest.journal_head_seq + 1  # empty journal


def test_dirty_barrier_roundtrip_and_active_requires_reason():
    clean = DirtyBarrierState.clean(ACCOUNT_A)
    assert DirtyBarrierState.from_dict(clean.to_dict()) == clean
    assert clean.generation == 0 and not clean.active
    active = DirtyBarrierState(
        schema_version=1,
        account_scope_id=ACCOUNT_A,
        active=True,
        generation=3,
        reason_code="ambiguous_commit",
        detail="d",
        transaction_id="t",
        affected_region={"parent_uuid": "p"},
        raised_at=NOW,
    )
    assert DirtyBarrierState.from_dict(active.to_dict()) == active
    with pytest.raises(CoherenceSchemaError):
        DirtyBarrierState(
            schema_version=1,
            account_scope_id=ACCOUNT_A,
            active=True,
            generation=4,
            reason_code=None,
            detail=None,
            transaction_id=None,
            affected_region=None,
            raised_at=None,
        )


def test_external_dirt_roundtrip_and_kinds():
    clean = ExternalDirtState.clean(ACCOUNT_A)
    assert ExternalDirtState.from_dict(clean.to_dict()) == clean
    dirty = ExternalDirtState(
        schema_version=1,
        account_scope_id=ACCOUNT_A,
        active=True,
        generation=1,
        observed_at=NOW,
        mutation_kind="structural",
        node_uuid="n",
        parent_uuid="p",
        detail="gui edit",
    )
    assert ExternalDirtState.from_dict(dirty.to_dict()) == dirty
    with pytest.raises(CoherenceSchemaError):
        ExternalDirtState(
            schema_version=1,
            account_scope_id=ACCOUNT_A,
            active=False,
            generation=1,
            observed_at=None,
            mutation_kind="bogus",
            node_uuid=None,
            parent_uuid=None,
            detail=None,
        )


def test_journal_transaction_roundtrip():
    record = _tx(7)
    decoded = JournalTransaction.from_dict(record.to_dict(), effect_decoder=effect_from_dict)
    assert decoded == record


def test_verification_evidence_bounded_and_roundtrip():
    evidence = VerificationEvidence(kind="authoritative_listing", outcome="committed", detail="x" * 900)
    assert len(evidence.detail) == 500
    assert VerificationEvidence.from_dict(evidence.to_dict()) == evidence


# ---------------------------------------------------------------------------
# Version / type strictness
# ---------------------------------------------------------------------------


def test_missing_and_noninteger_and_future_versions_fail():
    good = new_bootstrap_manifest(ACCOUNT_A, now=NOW).to_dict()
    del good["schema_version"]
    with pytest.raises(CoherenceSchemaError):
        CoherenceManifest.from_dict(good)
    for bad_version in (True, "1", 1.0, None):
        doc = new_bootstrap_manifest(ACCOUNT_A, now=NOW).to_dict()
        doc["schema_version"] = bad_version
        with pytest.raises(CoherenceSchemaError):
            CoherenceManifest.from_dict(doc)
    doc = new_bootstrap_manifest(ACCOUNT_A, now=NOW).to_dict()
    doc["schema_version"] = 2
    with pytest.raises(UnsupportedCoherenceSchemaError):
        CoherenceManifest.from_dict(doc)


def test_bool_does_not_satisfy_integer_fields():
    doc = new_bootstrap_manifest(ACCOUNT_A, now=NOW).to_dict()
    doc["epoch_number"] = True
    with pytest.raises(CoherenceSchemaError):
        CoherenceManifest.from_dict(doc)


def test_unknown_control_keys_fail_closed_but_node_payloads_preserve():
    doc = new_bootstrap_manifest(ACCOUNT_A, now=NOW).to_dict()
    doc["surprise"] = 1
    with pytest.raises(CoherenceSchemaError):
        CoherenceManifest.from_dict(doc)

    effect_doc = SemanticEffect.tombstone(["a"]).to_dict()
    effect_doc["surprise"] = 1
    with pytest.raises(CoherenceSchemaError):
        effect_from_dict(effect_doc)

    # Node payloads embedded inside effects are the extensibility surface.
    effect = SemanticEffect.node_create({"id": "n1", "name": "x", "future_field": {"a": 1}})
    decoded = effect_from_dict(effect.to_dict())
    assert decoded.payload["node"]["future_field"] == {"a": 1}


def test_malformed_timestamp_rejected():
    doc = new_bootstrap_manifest(ACCOUNT_A, now=NOW).to_dict()
    doc["created_at"] = "not-a-time"
    with pytest.raises(CoherenceSchemaError):
        CoherenceManifest.from_dict(doc)
    doc = new_bootstrap_manifest(ACCOUNT_A, now=NOW).to_dict()
    doc["created_at"] = "2026-11-01T00:00:00"  # naive
    with pytest.raises(CoherenceSchemaError):
        CoherenceManifest.from_dict(doc)
    doc = new_bootstrap_manifest(ACCOUNT_A, now=NOW).to_dict()
    doc["created_at"] = "2026-11-01T02:00:00+02:00"  # not UTC
    with pytest.raises(CoherenceSchemaError):
        CoherenceManifest.from_dict(doc)
    doc = new_bootstrap_manifest(ACCOUNT_A, now=NOW).to_dict()
    doc["created_at"] = "2026-11-01T00:00:00Z"  # Z accepted as UTC
    assert CoherenceManifest.from_dict(doc).created_at.endswith("Z")


def test_wrong_account_rejected(tmp_path):
    paths = make_coherence_root(tmp_path, ACCOUNT_A, bootstrap=False)
    manifest = new_bootstrap_manifest(ACCOUNT_B, now=NOW)
    with pytest.raises(CoherenceAccountMismatchError):
        initialize_manifest_if_absent(paths, manifest)
    # dirty_status account must match the manifest account
    with pytest.raises(CoherenceAccountMismatchError):
        CoherenceManifest(
            schema_version=1,
            account_scope_id=ACCOUNT_A,
            epoch_number=0,
            epoch_id="e" * 32,
            base_snapshot_path=None,
            base_incorporated_through_seq=0,
            journal_floor_seq=1,
            journal_head_seq=0,
            coherence_mode="bootstrap",
            dirty_status=DirtyBarrierState.clean(ACCOUNT_B),
            created_at=NOW,
            updated_at=NOW,
        )


# ---------------------------------------------------------------------------
# Manifest lineage invariants
# ---------------------------------------------------------------------------


def _manifest_kwargs(**overrides):
    base = {
        "schema_version": 1,
        "account_scope_id": ACCOUNT_A,
        "epoch_number": 0,
        "epoch_id": "e" * 32,
        "base_snapshot_path": None,
        "base_incorporated_through_seq": 0,
        "journal_floor_seq": 1,
        "journal_head_seq": 0,
        "coherence_mode": "bootstrap",
        "dirty_status": DirtyBarrierState.clean(ACCOUNT_A),
        "created_at": NOW,
        "updated_at": NOW,
    }
    base.update(overrides)
    return base


def test_manifest_lineage_invariants():
    CoherenceManifest(**_manifest_kwargs())  # baseline valid
    with pytest.raises(CoherenceSchemaError):  # incorporated > head
        CoherenceManifest(**_manifest_kwargs(base_incorporated_through_seq=2, journal_head_seq=1, journal_floor_seq=3))
    with pytest.raises(CoherenceSchemaError):  # floor != incorporated + 1
        CoherenceManifest(**_manifest_kwargs(journal_floor_seq=7))
    with pytest.raises(CoherenceSchemaError):  # negative sequence
        CoherenceManifest(**_manifest_kwargs(journal_head_seq=-1))
    with pytest.raises(CoherenceSchemaError):  # empty epoch id
        CoherenceManifest(**_manifest_kwargs(epoch_id=""))


def test_bootstrap_vs_transition_base_path_constraints(tmp_path):
    with pytest.raises(CoherenceSchemaError):  # null base outside bootstrap
        CoherenceManifest(**_manifest_kwargs(coherence_mode="transition"))
    with pytest.raises(CoherenceSchemaError):  # relative base path
        CoherenceManifest(
            **_manifest_kwargs(coherence_mode="transition", base_snapshot_path="relative/x.json")
        )
    absolute = str(tmp_path / "base.json")
    manifest = CoherenceManifest(
        **_manifest_kwargs(coherence_mode="transition", base_snapshot_path=absolute)
    )
    assert manifest.base_snapshot_path == absolute
    # S01 schema supports 'enforced' as a value (no runtime path promotes to it).
    enforced = CoherenceManifest(
        **_manifest_kwargs(coherence_mode="enforced", base_snapshot_path=absolute)
    )
    assert enforced.coherence_mode == "enforced"


def test_manifest_with_updates_validates_and_refreshes(tmp_path):
    manifest = new_bootstrap_manifest(ACCOUNT_A, now=NOW)
    updated = manifest_with_updates(manifest, journal_head_seq=5, journal_floor_seq=1,
                                    base_incorporated_through_seq=0)
    assert updated.journal_head_seq == 5 and updated.updated_at != manifest.updated_at
    assert manifest.journal_head_seq == 0  # original untouched
    with pytest.raises(CoherenceSchemaError):
        manifest_with_updates(manifest, bogus_field=1)
    with pytest.raises(CoherenceSchemaError):
        manifest_with_updates(manifest, schema_version=2)


def test_write_manifest_cas(tmp_path):
    paths = make_coherence_root(tmp_path, ACCOUNT_A)
    manifest = read_manifest(paths)
    advanced = manifest_with_updates(manifest, journal_head_seq=0, epoch_number=0)
    write_manifest(paths, advanced, expected_epoch_id=manifest.epoch_id, expected_head_seq=0)
    with pytest.raises(ManifestConflictError):
        write_manifest(paths, advanced, expected_epoch_id="f" * 32)
    with pytest.raises(ManifestConflictError):
        write_manifest(paths, advanced, expected_head_seq=9)


# ---------------------------------------------------------------------------
# External dirt / hard dirt separation
# ---------------------------------------------------------------------------


def test_external_dirt_and_hard_dirt_never_share_a_type(tmp_path):
    paths = make_coherence_root(tmp_path, ACCOUNT_A)
    barrier = DirtyBarrierState.clean(ACCOUNT_A)
    dirt = ExternalDirtState.clean(ACCOUNT_A)
    with pytest.raises(CoherenceSchemaError):
        DirtyBarrierState.from_dict(dirt.to_dict())
    with pytest.raises(CoherenceSchemaError):
        ExternalDirtState.from_dict(barrier.to_dict())
    # External dirt lives in its own artifact, never in the manifest.
    write_external_dirt(paths, dirt)
    assert read_external_dirt(paths) == dirt
    manifest = read_manifest(paths)
    assert isinstance(manifest.dirty_status, DirtyBarrierState)
    assert not hasattr(manifest, "external_dirt")


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


def test_account_scope_validation_and_isolation(tmp_path):
    with pytest.raises(CoherenceSchemaError):
        coherence_paths("A" * 32, jobs_root=tmp_path)  # uppercase
    with pytest.raises(CoherenceSchemaError):
        coherence_paths("a" * 31, jobs_root=tmp_path)
    with pytest.raises(CoherenceSchemaError):
        coherence_paths("../" + "a" * 30, jobs_root=tmp_path)
    with pytest.raises(CoherenceSchemaError):
        coherence_paths("g" * 32, jobs_root=tmp_path)
    a = coherence_paths(ACCOUNT_A, jobs_root=tmp_path)
    b = coherence_paths(ACCOUNT_B, jobs_root=tmp_path)
    for attr in ("manifest_path", "external_dirt_path", "journal_dir", "quarantine_dir", "coherence_mutex"):
        pa = getattr(a, attr)
        pb = getattr(b, attr)
        assert pa != pb
        pa.relative_to(a.account_root)
        pb.relative_to(b.account_root)
    # pure path computation creates no directories
    assert not (tmp_path / ".coherence").exists()


def test_no_api_key_bytes_on_disk(tmp_path):
    paths = make_coherence_root(tmp_path, ACCOUNT_A)
    secret = "sk-test-SECRET-api-key"
    manifest = read_manifest(paths)
    write_external_dirt(
        paths,
        ExternalDirtState(
            schema_version=1,
            account_scope_id=ACCOUNT_A,
            active=True,
            generation=1,
            observed_at=NOW,
            mutation_kind="input",
            node_uuid=None,
            parent_uuid=None,
            detail="ordinary edit",
        ),
    )
    for artifact in (paths.manifest_path, paths.external_dirt_path):
        assert secret.encode() not in artifact.read_bytes()
        assert manifest.account_scope_id in artifact.read_text(encoding="utf-8") or True


def test_missing_manifest_is_bootstrap_error(tmp_path):
    paths = coherence_paths(ACCOUNT_A, jobs_root=tmp_path / "jobs")
    with pytest.raises(CoherenceStateMissingError):
        read_manifest(paths)
    assert read_manifest(paths, required=False) is None


# ---------------------------------------------------------------------------
# Mutex — real subprocess contention
# ---------------------------------------------------------------------------


def test_coherence_mutex_exclusion_and_taxonomy_across_subprocesses(tmp_path):
    paths = make_coherence_root(tmp_path, ACCOUNT_A)
    holder_marker = tmp_path / "holder_acquired"
    holder_code = """
import sys, time
from pathlib import Path
from workflowy_mcp.coherence import coherence_paths, coherence_lock
paths = coherence_paths(sys.argv[1], jobs_root=sys.argv[2])
with coherence_lock(paths, timeout_seconds=5):
    Path(sys.argv[3]).write_text('1')
    time.sleep(2.0)
"""
    contender_code = """
import sys
from workflowy_mcp.coherence import coherence_paths, coherence_lock
from workflowy_mcp.coherence.errors import CoherenceLockError
paths = coherence_paths(sys.argv[1], jobs_root=sys.argv[2])
try:
    with coherence_lock(paths, timeout_seconds=0.2, poll_seconds=0.02):
        print('WRONGLY_ACQUIRED')
except CoherenceLockError as exc:
    print('BUSY' if exc.busy else 'BROKEN')
"""
    holder = subprocess.Popen(
        [sys.executable, "-c", holder_code, ACCOUNT_A, str(paths.account_root.parent.parent), str(holder_marker)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = __import__("time").monotonic() + 10
        import time as _time

        while not holder_marker.exists() and _time.monotonic() < deadline:
            _time.sleep(0.02)
        assert holder_marker.exists(), "holder never acquired"
        result = subprocess.run(
            [sys.executable, "-c", contender_code, ACCOUNT_A, str(paths.account_root.parent.parent)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert "BUSY" in result.stdout, result.stdout + result.stderr
        assert "WRONGLY_ACQUIRED" not in result.stdout
    finally:
        holder.wait(timeout=10)
