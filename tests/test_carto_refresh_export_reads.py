"""C11.2 clause 6 — one physical candidate read per owned publication.

Written against the candidate-handoff interface the C11.2 lead is landing in
``coherence.epoch_publisher`` / ``coherence.snapshot_store`` /
``coherence.refresh_authority``:

- ``publish_epoch(..., candidate_handoff=[...] | None)`` reads the candidate
  once and appends the validated ``SnapshotEnvelope`` to the owner's list only
  after the publication succeeds.
- ``materialize_current_payload(..., base_envelope=None)`` reuses a supplied
  envelope only for the manifest's exact normalized base path, still validates
  its lineage with the existing validator, and still replays the surviving
  journal tail. A different base is read normally and is never replaced by the
  wrong content.
- ``_own_full_refresh`` and ``run_compat_patch`` pass the handoff to their
  final materialization and clear it on every exit (success, failure,
  cancellation).
- The candidate read and the heavy materialization run in the existing
  empty-Context ``_data_worker`` off the event loop.

Witnesses are physical: read-mode file opens are counted per distinct snapshot
file, so a memory projection or one network fetch cannot satisfy them. The
real ``run_full_refresh`` / ``run_compat_patch`` and the shared coherence
harness are used; no publication implementation is faked.
"""

from __future__ import annotations

import asyncio
import builtins
import inspect
import io
import os
import threading
from dataclasses import fields, replace
from functools import wraps
from pathlib import Path
from typing import Any

import pytest
from coherence_harness import (
    ACCOUNT_A,
    ACCOUNT_B,
    InjectedFault,
    RecordedSleep,
    make_coherence_root,
    s02_fault_ops,
    s02_fetch,
    s02_make_export,
    s02_node,
    s04_install_base_manifest,
    s04_write_base_snapshot,
)
from test_cut_2a_publication import _publication_records_cleanup

from workflowy_mcp.coherence import (
    DurableFileOps,
    EpochPublicationResult,
    JournalProducer,
    SemanticEffect,
    append_journal_transaction,
    read_manifest,
    read_snapshot_envelope,
    run_full_refresh,
)
from workflowy_mcp.coherence import refresh_authority as refresh_authority_module
from workflowy_mcp.coherence.errors import (
    CoherenceAccountMismatchError,
    CoherenceSchemaError,
)
from workflowy_mcp.coherence.refresh_authority import run_compat_patch
from workflowy_mcp.coherence.schema import new_epoch_id
from workflowy_mcp.coherence.snapshot_store import (
    materialize_current_payload,
    normalize_snapshot_path,
)


def async_test(function):
    @wraps(function)
    def wrapper(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))

    return wrapper


def _snapshot_dir(tmp_path: Path) -> Path:
    target = tmp_path / "snapshots"
    target.mkdir(parents=True, exist_ok=True)
    return target


async def _refresh(paths, tmp_path, payload=None, **overrides):
    kwargs = {
        "paths": paths,
        "fetch": s02_fetch(payload or s02_make_export([s02_node("a")])),
        "settle_seconds": 0,
        "snapshot_dir": _snapshot_dir(tmp_path),
        "sleep": RecordedSleep(),
        "poll_seconds": 0.02,
    }
    kwargs.update(overrides)
    return await run_full_refresh(**kwargs)


async def _patch(paths, tmp_path, patches, **overrides):
    kwargs = {
        "paths": paths,
        "patches": patches,
        "snapshot_dir": _snapshot_dir(tmp_path),
        "sleep": RecordedSleep(),
        "poll_seconds": 0.02,
    }
    kwargs.update(overrides)
    return await run_compat_patch(**kwargs)


def _node_ids(payload) -> set[str]:
    return {str(node["id"]) for node in payload.get("nodes", []) if isinstance(node, dict)}


def _envelopes(value: Any) -> list[Any]:
    """The handoff may be the owner's list or the single envelope it holds."""

    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [item for item in value if item is not None]
    return [value]


def _envelope_paths(value: Any) -> list[str]:
    paths: list[str] = []
    for envelope in _envelopes(value):
        path = getattr(envelope, "path", None)
        paths.append(normalize_snapshot_path(path) if path is not None else repr(envelope))
    return paths


# ---------------------------------------------------------------------------
# Physical read witness: read-mode opens per distinct file, with their thread
# ---------------------------------------------------------------------------


class _PhysicalReadSpy:
    """Count read-mode ``open`` calls; one entry per physical file read.

    ``pathlib.Path.open`` funnels through ``io.open`` on CPython, and ordinary
    ``open()`` calls resolve to ``builtins.open``; both names are patched with
    the same counter whose real call is the original C function, so a path is
    counted exactly once per physical open (never twice through the funnel).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.opens: list[tuple[str, str, int]] = []

    def install(self, monkeypatch) -> "_PhysicalReadSpy":
        real_open = builtins.open

        def counting_open(file, mode="r", *args, **kwargs):
            if isinstance(file, (str, bytes, os.PathLike)):
                raw = os.fspath(file)
                if isinstance(raw, bytes):
                    raw = os.fsdecode(raw)
                normalized = normalize_snapshot_path(raw)
                if "r" in mode and "+" not in mode:
                    with self._lock:
                        self.opens.append((normalized, mode, threading.get_ident()))
            return real_open(file, mode, *args, **kwargs)

        monkeypatch.setattr(io, "open", counting_open)
        monkeypatch.setattr(builtins, "open", counting_open)
        return self

    def read_threads(self, path) -> list[int]:
        target = normalize_snapshot_path(path)
        with self._lock:
            return [
                thread
                for opened, _mode, thread in self.opens
                if opened == target
            ]

    def read_count(self, path) -> int:
        return len(self.read_threads(path))


def _assert_single_physical_read(spy: _PhysicalReadSpy, path, *, expect: int = 1) -> int:
    """The one-physical-read witness; returns the reading thread id."""

    target = normalize_snapshot_path(path)
    threads = spy.read_threads(target)
    assert len(threads) == expect, (
        f"expected exactly {expect} physical read of one distinct candidate file "
        f"{target}, saw {len(threads)}"
    )
    return threads[0]


class _FinalMaterializationSpy:
    """Record each final-materialization call's handoff and running thread."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def install(self, monkeypatch) -> "_FinalMaterializationSpy":
        real = refresh_authority_module.materialize_current_payload

        def wrapper(paths, manifest, *, base_envelope=None, diagnostics=None, **kwargs):
            base = manifest.base_snapshot_path
            self.calls.append(
                {
                    "thread": threading.get_ident(),
                    "manifest_base": None if base is None else normalize_snapshot_path(base),
                    "handoff_paths": _envelope_paths(base_envelope),
                }
            )
            return real(
                paths,
                manifest,
                base_envelope=base_envelope,
                diagnostics=diagnostics,
                **kwargs,
            )

        monkeypatch.setattr(
            refresh_authority_module, "materialize_current_payload", wrapper
        )
        return self


def _append_tail_during_candidate_write(paths, node_id: str) -> DurableFileOps:
    """Journal one record after the incorporation capture (a surviving tail)."""

    from workflowy_mcp.carto_job_governance import (
        _default_mkdir,
        _default_replace,
        _default_tmp_name,
        _default_unlink,
        _default_write_fsync,
    )

    appended: list[int] = []

    def write_fsync(path: Path, text: str) -> None:
        _default_write_fsync(path, text)
        if "_nodes_export_snapshot.json" in path.name and not appended:
            appended.append(1)
            append_journal_transaction(
                paths,
                operation_kind="create",
                effects=[SemanticEffect.node_create(s02_node(node_id, note="surviving-tail"))],
                producer=JournalProducer(
                    pid=os.getpid(),
                    pid_create_time=1.0,
                    owner_kind="process",
                    ownership_kind="none",
                ),
            )

    return DurableFileOps(
        write_fsync=write_fsync,
        replace=_default_replace,
        mkdir=_default_mkdir,
        unlink=_default_unlink,
        tmp_name=_default_tmp_name,
    )


def _install_base_with_decoys(tmp_path: Path):
    """A real manifest base plus a different, well-formed decoy snapshot file."""

    paths = make_coherence_root(tmp_path, ACCOUNT_A)
    snapshot_dir = _snapshot_dir(tmp_path)
    base_epoch = new_epoch_id()
    base_path = s04_write_base_snapshot(
        paths,
        snapshot_dir,
        [s02_node("real-base", note="actual-content")],
        epoch_number=0,
        epoch_id=base_epoch,
        incorporated=0,
    )
    s04_install_base_manifest(
        paths,
        base_snapshot_path=base_path,
        epoch_number=0,
        epoch_id=base_epoch,
        incorporated=0,
    )
    manifest = read_manifest(paths, required=True)
    real_envelope = read_snapshot_envelope(manifest.base_snapshot_path)
    decoy_path = s04_write_base_snapshot(
        paths,
        snapshot_dir,
        [s02_node("decoy", note="wrong-content")],
        epoch_number=0,
        epoch_id=new_epoch_id(),
        incorporated=0,
    )
    decoy_envelope = read_snapshot_envelope(decoy_path)
    assert normalize_snapshot_path(decoy_envelope.path) != normalize_snapshot_path(
        manifest.base_snapshot_path
    )
    return paths, manifest, real_envelope, decoy_envelope


# ---------------------------------------------------------------------------
# Owned full refresh: one physical candidate read, off the loop
# ---------------------------------------------------------------------------


@async_test
async def test_owned_full_refresh_reads_candidate_once_and_off_loop(
    tmp_path, monkeypatch, _publication_records_cleanup
):
    paths = make_coherence_root(tmp_path, ACCOUNT_A)
    loop_thread = threading.get_ident()
    reads = _PhysicalReadSpy().install(monkeypatch)
    final = _FinalMaterializationSpy().install(monkeypatch)
    fetch_calls: list[int] = []

    outcome = await _refresh(
        paths,
        tmp_path,
        fetch=s02_fetch(s02_make_export([s02_node("a")]), fetch_calls),
    )

    manifest = read_manifest(paths, required=True)
    candidate = manifest.base_snapshot_path
    assert fetch_calls == [1], "the witness is about the file, not a second network fetch"
    assert outcome.status == "published"
    assert _node_ids(outcome.nodes_export) == {"a"}
    read_thread = _assert_single_physical_read(reads, candidate)
    assert read_thread != loop_thread, "the candidate read must run off the event loop"
    assert final.calls, "the owner must materialize the adopted payload"
    last = final.calls[-1]
    assert last["manifest_base"] == normalize_snapshot_path(candidate)
    assert last["handoff_paths"] == [normalize_snapshot_path(candidate)], (
        "the final materialization must receive the envelope publish_epoch validated"
    )
    assert last["thread"] != loop_thread, "materialization must run off the event loop"


@async_test
async def test_protection_removal_mutant_drops_handoff_and_fails_read_witness(
    tmp_path, monkeypatch, _publication_records_cleanup
):
    """Sensitivity witness: without ``base_envelope`` the one-read check fails."""

    paths = make_coherence_root(tmp_path, ACCOUNT_A)
    reads = _PhysicalReadSpy().install(monkeypatch)
    real_materialize = refresh_authority_module.materialize_current_payload

    def drops_handoff(paths_arg, manifest, *, base_envelope=None, diagnostics=None, **kwargs):
        return real_materialize(paths_arg, manifest, diagnostics=diagnostics, **kwargs)

    monkeypatch.setattr(
        refresh_authority_module, "materialize_current_payload", drops_handoff
    )

    outcome = await _refresh(paths, tmp_path)
    manifest = read_manifest(paths, required=True)
    candidate = manifest.base_snapshot_path
    assert outcome.status == "published"
    assert reads.read_count(candidate) == 2, (
        "the protection-removal mutant must reintroduce the duplicate physical read"
    )
    with pytest.raises(AssertionError, match="one distinct candidate file"):
        _assert_single_physical_read(reads, candidate)


@async_test
async def test_owned_full_refresh_replays_surviving_tail_after_publication(
    tmp_path, monkeypatch, _publication_records_cleanup
):
    """Reuse must still replay the tail that arrived after the candidate write."""

    paths = make_coherence_root(tmp_path, ACCOUNT_A)
    reads = _PhysicalReadSpy().install(monkeypatch)
    fs_ops = _append_tail_during_candidate_write(paths, "tail-create")

    outcome = await _refresh(paths, tmp_path, fs_ops=fs_ops)

    manifest = read_manifest(paths, required=True)
    candidate = manifest.base_snapshot_path
    assert manifest.base_incorporated_through_seq == 0
    assert manifest.journal_head_seq == 1
    _assert_single_physical_read(reads, candidate)
    # The candidate file itself froze only the export; the tail lives in the
    # journal and can only appear in the outcome through the reused replay.
    base_ids = _node_ids(read_snapshot_envelope(candidate).nodes_export)
    assert base_ids == {"a"}
    assert _node_ids(outcome.nodes_export) == {"a", "tail-create"}


# ---------------------------------------------------------------------------
# Real compat patch: every distinct snapshot file read once, off the loop
# ---------------------------------------------------------------------------


@async_test
async def test_compat_patch_reads_each_distinct_candidate_once_and_off_loop(
    tmp_path, monkeypatch, _publication_records_cleanup
):
    paths = make_coherence_root(tmp_path, ACCOUNT_A)
    await _refresh(
        paths, tmp_path, payload=s02_make_export([s02_node("a", note="old")])
    )
    seed_manifest = read_manifest(paths, required=True)
    old_base = seed_manifest.base_snapshot_path

    loop_thread = threading.get_ident()
    reads = _PhysicalReadSpy().install(monkeypatch)
    final = _FinalMaterializationSpy().install(monkeypatch)

    outcome = await _patch(paths, tmp_path, [{"id": "a", "note": "new"}])

    manifest = read_manifest(paths, required=True)
    candidate = manifest.base_snapshot_path
    assert normalize_snapshot_path(old_base) != normalize_snapshot_path(candidate)
    _assert_single_physical_read(reads, old_base)
    candidate_thread = _assert_single_physical_read(reads, candidate)
    assert candidate_thread != loop_thread, "the candidate read must run off the loop"
    assert final.calls
    last = final.calls[-1]
    assert last["manifest_base"] == normalize_snapshot_path(candidate)
    assert last["handoff_paths"] == [normalize_snapshot_path(candidate)]
    assert last["thread"] != loop_thread, "materialization must run off the event loop"
    assert outcome.epoch_number == 2
    by_id = {str(node["id"]): node for node in outcome.nodes_export["nodes"]}
    assert by_id["a"]["note"] == "new"


# ---------------------------------------------------------------------------
# Handoff population and release on every exit
# ---------------------------------------------------------------------------


def _install_publish_spy(monkeypatch, recorded: list, observed: list[list[str]]):
    real_publish = refresh_authority_module.publish_epoch

    async def spy_publish(**kwargs):
        handoff = kwargs.get("candidate_handoff")
        recorded.append(handoff)
        try:
            result = await real_publish(**kwargs)
        except BaseException:
            observed.append(_envelope_paths(handoff))
            raise
        observed.append(_envelope_paths(handoff))
        return result

    monkeypatch.setattr(refresh_authority_module, "publish_epoch", spy_publish)
    return spy_publish


@async_test
async def test_handoff_populated_only_after_success_and_cleared_on_success(
    tmp_path, monkeypatch, _publication_records_cleanup
):
    paths = make_coherence_root(tmp_path, ACCOUNT_A)
    recorded: list[Any] = []
    observed: list[list[str]] = []
    _install_publish_spy(monkeypatch, recorded, observed)
    final = _FinalMaterializationSpy().install(monkeypatch)

    outcome = await _refresh(paths, tmp_path)

    manifest = read_manifest(paths, required=True)
    candidate = normalize_snapshot_path(manifest.base_snapshot_path)
    assert outcome.status == "published"
    assert recorded and recorded[0] is not None, (
        "the owner must supply its handoff list to publish_epoch"
    )
    assert observed == [[candidate]], (
        "the validated envelope is published into the handoff only after success"
    )
    assert final.calls, "the owner must materialize the adopted payload"
    assert final.calls[-1]["handoff_paths"] == [candidate]
    assert recorded[0] == [], (
        "the owner must clear the owner-supplied handoff on the success exit"
    )


@async_test
async def test_failed_publication_leaves_handoff_empty_and_cleared(
    tmp_path, monkeypatch, _publication_records_cleanup
):
    paths = make_coherence_root(tmp_path, ACCOUNT_A)
    before = read_manifest(paths, required=True)
    reads = _PhysicalReadSpy().install(monkeypatch)
    recorded: list[Any] = []
    observed: list[list[str]] = []
    _install_publish_spy(monkeypatch, recorded, observed)

    with pytest.raises(InjectedFault):
        await _refresh(paths, tmp_path, fs_ops=s02_fault_ops("manifest_replace"))

    assert len(recorded) == 1, "publish_epoch ran once before the durable failure"
    assert recorded[0] is not None
    assert observed == [[]], (
        "a failure after the candidate read must not publish an envelope into the handoff"
    )
    assert recorded[0] == [], "the owner must clear the handoff on the failure exit"
    after = read_manifest(paths, required=True)
    assert after.epoch_id == before.epoch_id
    assert after.epoch_number == before.epoch_number
    # The failure happened after the one candidate read; nothing re-read it.
    candidates = [
        str(path) for path in _snapshot_dir(tmp_path).iterdir()
    ]
    assert len(candidates) == 1
    assert reads.read_count(candidates[0]) == 1


@async_test
async def test_cancellation_at_materialization_releases_handoff(
    tmp_path, monkeypatch, _publication_records_cleanup
):
    paths = make_coherence_root(tmp_path, ACCOUNT_A)
    reads = _PhysicalReadSpy().install(monkeypatch)
    recorded: list[Any] = []
    real_publish = refresh_authority_module.publish_epoch

    async def spy_publish(**kwargs):
        recorded.append(kwargs.get("candidate_handoff"))
        return await real_publish(**kwargs)

    monkeypatch.setattr(refresh_authority_module, "publish_epoch", spy_publish)

    def cancel_at_final_materialization(
        paths_arg, manifest, *, base_envelope=None, diagnostics=None, **kwargs
    ):
        # A cancellation delivered at the finalization await, after the epoch
        # published: the handoff is populated here and must still be released.
        raise asyncio.CancelledError("cancelled at final materialization")

    monkeypatch.setattr(
        refresh_authority_module,
        "materialize_current_payload",
        cancel_at_final_materialization,
    )

    task = asyncio.ensure_future(_refresh(paths, tmp_path))
    with pytest.raises(asyncio.CancelledError):
        await task

    manifest = read_manifest(paths, required=True)
    assert manifest.epoch_number == 1, (
        "the cancellation exit under test happens after the epoch published"
    )
    assert recorded and recorded[0] is not None, (
        "the owner must supply its handoff list before the cancellation exit"
    )
    assert recorded[0] == [], (
        "the owner must clear the handoff on the cancellation exit"
    )
    _assert_single_physical_read(reads, manifest.base_snapshot_path)


# ---------------------------------------------------------------------------
# Materializer contract: exact base identity, lineage and content
# ---------------------------------------------------------------------------


def test_different_base_handoff_reads_actual_manifest_base(
    tmp_path, monkeypatch, _publication_records_cleanup
):
    paths, manifest, _real_envelope, decoy_envelope = _install_base_with_decoys(tmp_path)
    reads = _PhysicalReadSpy().install(monkeypatch)

    view = materialize_current_payload(paths, manifest, base_envelope=decoy_envelope)

    assert normalize_snapshot_path(view.base_snapshot_path) == normalize_snapshot_path(
        manifest.base_snapshot_path
    )
    assert _node_ids(view.payload) == {"real-base"}, (
        "a different-base handoff must never substitute the wrong content"
    )
    assert reads.read_count(manifest.base_snapshot_path) == 1
    assert reads.read_count(decoy_envelope.path) == 0

    # A different path decides the normal read even when that decoy's lineage
    # is itself invalid: the base path mismatch is not a lineage refusal.
    foreign_decoy = replace(
        decoy_envelope, account_scope_id=ACCOUNT_B, epoch_number=7
    )
    view = materialize_current_payload(paths, manifest, base_envelope=foreign_decoy)
    assert normalize_snapshot_path(view.base_snapshot_path) == normalize_snapshot_path(
        manifest.base_snapshot_path
    )
    assert _node_ids(view.payload) == {"real-base"}
    assert reads.read_count(manifest.base_snapshot_path) == 2


def test_matching_path_handoff_reuses_without_physical_reread(
    tmp_path, monkeypatch, _publication_records_cleanup
):
    paths, manifest, real_envelope, _decoy_envelope = _install_base_with_decoys(tmp_path)
    reads = _PhysicalReadSpy().install(monkeypatch)

    view = materialize_current_payload(paths, manifest, base_envelope=real_envelope)

    assert _node_ids(view.payload) == {"real-base"}
    assert view.snapshot_timestamp == real_envelope.snapshot_timestamp
    assert reads.read_count(manifest.base_snapshot_path) == 0, (
        "a matching, lineage-valid handoff must be reused, not re-read"
    )


def test_no_handoff_materializer_still_loads_manifest_base(
    tmp_path, monkeypatch, _publication_records_cleanup
):
    """Callers that retain no envelope (checkpoint and other readers)."""

    paths, manifest, _real_envelope, _decoy_envelope = _install_base_with_decoys(tmp_path)
    reads = _PhysicalReadSpy().install(monkeypatch)

    view = materialize_current_payload(paths, manifest)

    assert _node_ids(view.payload) == {"real-base"}
    assert reads.read_count(manifest.base_snapshot_path) == 1


def test_matching_path_invalid_lineage_still_raises_existing_error(
    tmp_path, monkeypatch, _publication_records_cleanup
):
    paths, manifest, real_envelope, _decoy_envelope = _install_base_with_decoys(tmp_path)
    assert real_envelope.epoch_number is not None
    cases = (
        (
            replace(real_envelope, epoch_number=real_envelope.epoch_number + 1),
            CoherenceSchemaError,
            "epoch_number",
        ),
        (
            replace(real_envelope, epoch_id=new_epoch_id()),
            CoherenceSchemaError,
            "epoch identity",
        ),
        (
            replace(
                real_envelope,
                incorporated_through_seq=real_envelope.incorporated_through_seq + 1,
            ),
            CoherenceSchemaError,
            "watermark",
        ),
    )
    for bad_envelope, error_type, match in cases:
        with pytest.raises(error_type, match=match):
            materialize_current_payload(paths, manifest, base_envelope=bad_envelope)
    with pytest.raises(CoherenceAccountMismatchError):
        materialize_current_payload(
            paths,
            manifest,
            base_envelope=replace(real_envelope, account_scope_id=ACCOUNT_B),
        )


# ---------------------------------------------------------------------------
# Interface shape the lead's implementation must keep
# ---------------------------------------------------------------------------


def test_handoff_parameters_are_optional_and_publication_result_stays_small():
    publish_signature = inspect.signature(refresh_authority_module.publish_epoch)
    handoff = publish_signature.parameters.get("candidate_handoff")
    assert handoff is not None, "publish_epoch must accept an owner candidate_handoff"
    assert handoff.default is None, "callers that retain no envelope pass nothing"
    assert handoff.kind is inspect.Parameter.KEYWORD_ONLY

    materialize_signature = inspect.signature(materialize_current_payload)
    base_envelope = materialize_signature.parameters.get("base_envelope")
    assert base_envelope is not None, "materialize_current_payload must accept base_envelope"
    assert base_envelope.default is None
    assert base_envelope.kind is inspect.Parameter.KEYWORD_ONLY

    assert {field.name for field in fields(EpochPublicationResult)} == {
        "epoch_number",
        "epoch_id",
        "previous_epoch_id",
        "base_snapshot_path",
        "incorporated_through_seq",
        "journal_head_seq",
        "publication_kind",
        "hard_barrier_cleared",
        "external_dirt_cleared",
        "external_dirt_clear_failed",
    }, "EpochPublicationResult stays small; the envelope travels by handoff list"
