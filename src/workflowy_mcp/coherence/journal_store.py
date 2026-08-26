"""Physical journal and manifest publication protocol (S01 §9).

Crash-recoverable append protocol (not merely mutex-logical):

1. read and strictly validate manifest/account;
2. validate the committed journal range ``floor..head`` is contiguous and
   readable (a manifest whose active range contains a missing/malformed
   record fails closed and is NEVER auto-healed);
3. run deterministic above-head orphan recovery;
4. allocate ``next_sequence = manifest.journal_head_seq + 1``;
5. finalize/validate the immutable record (``previous_sequence == old
   head``, ``published_epoch_id == current epoch``);
6. durably write the complete immutable record file;
7. only after record durability, atomically replace the manifest with the
   advanced head;
8. return the committed record and new manifest.

The manifest may NEVER point past a missing or partial record.  If record
publication succeeds but manifest publication fails,
``JournalPublicationError`` is raised and the valid above-head record
remains as recoverable evidence (adopted by a later locked open).

Recovery authority ranking (audit amendment F2): account identity, global
sequence contiguity, ``previous_sequence`` chaining, the base incorporation
watermark, and record schema validity are the LOAD-BEARING validation;
``published_epoch_id`` is publication-time provenance consulted only
through the lineage rule.  S02's epoch-cut publication must be
implementable WITHOUT amending this protocol: callers pass the epoch
publisher's known predecessor epoch ids via ``prior_epoch_ids``.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .durable_io import DurableFileOps, atomic_write_json_durable
from .effects import (
    ApplicationMode,
    SemanticEffect,
    effect_from_dict,
    validate_transaction_effects,
)
from .errors import (
    CoherenceAccountMismatchError,
    CoherenceError,
    JournalIntegrityError,
    JournalPublicationError,
)
from .paths import (
    CoherencePaths,
    coherence_lock,
    journal_record_filename,
    parse_journal_record_filename,
)
from .schema import (
    CoherenceManifest,
    JournalProducer,
    JournalTransaction,
    VerificationEvidence,
    manifest_with_updates,
    new_transaction_id,
    read_manifest,
    utc_now,
    write_manifest,
)

# ---------------------------------------------------------------------------
# Record IO
# ---------------------------------------------------------------------------


def _read_record_file(path: Path, paths: CoherencePaths) -> JournalTransaction:
    """Read and strictly validate one journal record file."""

    try:
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except JournalIntegrityError:
        raise
    except Exception as exc:
        raise JournalIntegrityError(
            f"journal record unreadable/malformed: {exc}", path=path
        ) from exc
    if not isinstance(payload, Mapping):
        raise JournalIntegrityError(
            "journal record must contain a JSON object", path=path
        )
    try:
        record = JournalTransaction.from_dict(payload, effect_decoder=effect_from_dict, path=path)
    except CoherenceError as exc:
        # A7: EVERY typed invalid-record failure (malformed schema, unknown
        # version, invalid effect payload/version) normalizes into journal
        # integrity handling, with the root cause preserved in the message
        # and exception chain.
        raise JournalIntegrityError(
            f"journal record invalid ({type(exc).__name__}): {exc}", path=path
        ) from exc
    filename_seq = parse_journal_record_filename(path.name)
    if filename_seq is None or filename_seq != record.sequence:
        raise JournalIntegrityError(
            f"journal record filename/sequence mismatch: {path.name} vs {record.sequence}",
            path=path,
            sequence=record.sequence,
        )
    return record


def _epoch_lineage_valid(
    record: JournalTransaction,
    manifest: CoherenceManifest,
    prior_epoch_ids: frozenset[str],
) -> bool:
    """The lineage rule (F2): the record names the current epoch, or — after
    an S02 epoch cut — a known immediately-preceding epoch while the record's
    sequence lies above the new base incorporation watermark.

    The predecessor set is the manifest's DURABLE ``previous_epoch_id`` (set
    by the epoch publisher at a cut) plus any caller-supplied ids — a
    restarted process never depends on process-local caller knowledge to
    validate the active post-cut tail (S02 forward-blocking lineage fix).
    """

    if record.published_epoch_id == manifest.epoch_id:
        return True
    prior = set(prior_epoch_ids)
    if manifest.previous_epoch_id:
        prior.add(manifest.previous_epoch_id)
    return (
        record.sequence > manifest.base_incorporated_through_seq
        and record.published_epoch_id in prior
    )


def _validate_record_against_manifest(
    record: JournalTransaction,
    manifest: CoherenceManifest,
    *,
    prior_epoch_ids: frozenset[str],
    path: Path,
) -> None:
    if record.account_scope_id != manifest.account_scope_id:
        raise CoherenceAccountMismatchError(
            "journal record belongs to another account scope",
            path=path,
            account_scope_id=manifest.account_scope_id,
            epoch_id=record.published_epoch_id,
            sequence=record.sequence,
        )
    if record.previous_sequence != record.sequence - 1:  # schema already enforces; belt-and-suspenders
        raise JournalIntegrityError(
            "journal record predecessor chain broken", path=path, sequence=record.sequence
        )
    if not _epoch_lineage_valid(record, manifest, prior_epoch_ids):
        raise JournalIntegrityError(
            f"journal record names lineage-invalid epoch {record.published_epoch_id!r}",
            path=path,
            epoch_id=record.published_epoch_id,
            sequence=record.sequence,
        )


# ---------------------------------------------------------------------------
# Committed-range validation and orphan recovery
# ---------------------------------------------------------------------------


def _validate_committed_range(
    paths: CoherencePaths,
    manifest: CoherenceManifest,
    *,
    prior_epoch_ids: frozenset[str],
) -> None:
    """Every record in the ACTIVE range floor..head must exist, parse, chain,
    and match account/lineage.  Fail closed; never auto-heal."""

    for sequence in range(manifest.journal_floor_seq, manifest.journal_head_seq + 1):
        path = paths.journal_dir / journal_record_filename(sequence)
        if not path.exists():
            raise JournalIntegrityError(
                "manifest points at a missing committed journal record",
                path=path,
                epoch_id=manifest.epoch_id,
                sequence=sequence,
            )
        record = _read_record_file(path, paths)
        try:
            _validate_record_against_manifest(
                record, manifest, prior_epoch_ids=prior_epoch_ids, path=path
            )
        except CoherenceAccountMismatchError:
            raise
        except JournalIntegrityError:
            raise


def _quarantine(path: Path, paths: CoherencePaths, *, reason: str) -> Path:
    """Atomically move corrupt evidence to quarantine.  Quarantine is not
    deletion and never converts corrupt state into a claim of coherence."""

    paths.quarantine_dir.mkdir(parents=True, exist_ok=True)
    stamp = utc_now().replace(":", "").replace("-", "").replace("+", "p")
    target = paths.quarantine_dir / f"quarantined-{stamp}-{path.name}"
    counter = 0
    while target.exists():
        counter += 1
        target = paths.quarantine_dir / f"quarantined-{stamp}-{counter}-{path.name}"
    os.replace(path, target)
    return target


def _recover_orphans_locked(
    paths: CoherencePaths,
    manifest: CoherenceManifest,
    *,
    prior_epoch_ids: frozenset[str],
    fs_ops: DurableFileOps | None,
) -> CoherenceManifest:
    """Deterministic above-head recovery (§9.3).

    A single valid record at exactly ``head + 1`` (right account, chained,
    lineage-valid epoch) is ADOPTED by advancing the manifest head; recovery
    repeats for a strictly contiguous valid tail.  Any gap, wrong account,
    lineage-invalid epoch, malformed/unknown-version record, or predecessor
    mismatch is quarantined and raises ``JournalIntegrityError``.
    """

    current = manifest
    while True:
        head = current.journal_head_seq
        above: list[tuple[int, Path]] = []
        seen_sequences: dict[int, Path] = {}
        duplicate_sequences: list[tuple[int, Path]] = []
        if paths.journal_dir.exists():
            for entry in paths.journal_dir.iterdir():
                sequence = parse_journal_record_filename(entry.name)
                if sequence is None:
                    continue
                if sequence in seen_sequences:
                    duplicate_sequences.append((sequence, entry))
                    continue
                seen_sequences[sequence] = entry
                if sequence > head:
                    above.append((sequence, entry))
        if duplicate_sequences:
            sequence, path = sorted(duplicate_sequences)[0]
            _quarantine(path, paths, reason="duplicate_sequence_artifact")
            raise JournalIntegrityError(
                f"duplicate journal sequence artifact for seq {sequence}",
                path=path,
                epoch_id=current.epoch_id,
                sequence=sequence,
            )
        if not above:
            return current
        above.sort(key=lambda item: item[0])
        sequence, path = above[0]
        if sequence != head + 1:
            _quarantine(path, paths, reason="gap_above_head")
            raise JournalIntegrityError(
                f"journal gap above head: first orphan is seq {sequence}, expected {head + 1}",
                path=path,
                epoch_id=current.epoch_id,
                sequence=sequence,
            )
        try:
            record = _read_record_file(path, paths)
            _validate_record_against_manifest(
                record, current, prior_epoch_ids=prior_epoch_ids, path=path
            )
            if record.previous_sequence != head:
                raise JournalIntegrityError(
                    f"orphan record predecessor {record.previous_sequence} != head {head}",
                    path=path,
                    sequence=record.sequence,
                )
        except JournalIntegrityError:
            _quarantine(path, paths, reason="invalid_orphan")
            raise
        except CoherenceAccountMismatchError:
            _quarantine(path, paths, reason="wrong_account")
            raise
        # Adopt exactly once: advance the manifest head CAS-guarded.
        current = write_manifest(
            paths,
            manifest_with_updates(current, journal_head_seq=head + 1),
            expected_epoch_id=current.epoch_id,
            expected_head_seq=head,
            fs_ops=fs_ops,
        )


def inspect_journal(
    paths: CoherencePaths, manifest: CoherenceManifest
) -> dict[str, Any]:
    """Structured journal diagnostics WITHOUT mutating state."""

    present: list[int] = []
    unparsed: list[str] = []
    seen: dict[int, str] = {}
    duplicates: list[int] = []
    if paths.journal_dir.exists():
        for entry in sorted(paths.journal_dir.iterdir()):
            sequence = parse_journal_record_filename(entry.name)
            if sequence is None:
                unparsed.append(entry.name)
            else:
                if sequence in seen:
                    duplicates.append(sequence)
                else:
                    seen[sequence] = entry.name
                present.append(sequence)
    present.sort()
    floor = manifest.journal_floor_seq
    head = manifest.journal_head_seq
    active = [seq for seq in present if floor <= seq <= head]
    missing = [seq for seq in range(floor, head + 1) if seq not in set(present)]
    above_head = [seq for seq in present if seq > head]
    below_floor = [seq for seq in present if seq < floor]
    quarantine: list[str] = []
    if paths.quarantine_dir.exists():
        quarantine = sorted(entry.name for entry in paths.quarantine_dir.iterdir())
    return {
        "account_scope_id": manifest.account_scope_id,
        "epoch_id": manifest.epoch_id,
        "floor": floor,
        "head": head,
        "active_range_records": active,
        "missing_in_active_range": missing,
        "above_head": above_head,
        "below_floor_residue": below_floor,
        "unparsed_filenames": unparsed,
        "duplicate_sequence_artifacts": sorted(set(duplicates)),
        "quarantined": quarantine,
        "contiguous_active_range": not missing,
    }


# ---------------------------------------------------------------------------
# Append — §9.2
# ---------------------------------------------------------------------------


# @beacon[
#   id=coherence@journal-append,
#   slice_labels=nexus--architecture,carto-governance,core-v1-keep,
#   kind=ast,
#   comment=S01 physical journal commit protocol: locked validate/recover/allocate/write-record/advance-head; manifest never points past a missing record; deterministic orphan adoption/quarantine with F2 epoch-lineage rule.,
# ]
def append_journal_transaction(
    paths: CoherencePaths,
    *,
    operation_kind: str,
    effects: Sequence[SemanticEffect],
    producer: JournalProducer,
    verification: Sequence[VerificationEvidence] = (),
    transaction_id: str | None = None,
    committed_at: str | None = None,
    mode: ApplicationMode = ApplicationMode.PUBLICATION_STRICT,
    cache_by_id: Mapping[str, Mapping[str, Any]] | None = None,
    prior_epoch_ids: Iterable[str] = (),
    fs_ops: DurableFileOps | None = None,
) -> tuple[JournalTransaction, CoherenceManifest]:
    """Append one verified semantic transaction to the journal.

    S01 may create/append records only through tests or explicit internal
    calls — no current CRUD/cache path is wired to this journal (S03
    activates replay/adoption; S07+ activate mutation publication).
    """

    prior = frozenset(prior_epoch_ids)
    with coherence_lock(paths):
        manifest = read_manifest(paths, required=True)
        assert manifest is not None
        _validate_committed_range(paths, manifest, prior_epoch_ids=prior)
        manifest = _recover_orphans_locked(
            paths, manifest, prior_epoch_ids=prior, fs_ops=fs_ops
        )

        next_sequence = manifest.journal_head_seq + 1
        validated_effects = validate_transaction_effects(effects, cache_by_id, mode=mode)
        record = JournalTransaction(
            schema_version=1,
            account_scope_id=manifest.account_scope_id,
            sequence=next_sequence,
            previous_sequence=manifest.journal_head_seq,
            transaction_id=transaction_id or new_transaction_id(),
            published_epoch_id=manifest.epoch_id,
            operation_kind=operation_kind,
            committed_at=committed_at or utc_now(),
            producer=producer,
            verification=tuple(verification),
            effects=validated_effects,
        )

        # 6. Durably write the complete immutable record file FIRST.
        record_path = paths.journal_dir / journal_record_filename(next_sequence)
        atomic_write_json_durable(record_path, record.to_dict(), fs_ops=fs_ops)

        # 7. Only after record durability, advance the manifest head.
        try:
            new_manifest = write_manifest(
                paths,
                manifest_with_updates(manifest, journal_head_seq=next_sequence),
                expected_epoch_id=manifest.epoch_id,
                expected_head_seq=manifest.journal_head_seq,
                fs_ops=fs_ops,
            )
        except Exception as exc:
            # The record IS durable above head: leave it as recoverable
            # evidence (a later locked open adopts it exactly once).
            if isinstance(exc, (JournalPublicationError, JournalIntegrityError)):
                raise
            raise JournalPublicationError(
                f"manifest head publication failed after durable record write: {exc}",
                path=paths.manifest_path,
                epoch_id=manifest.epoch_id,
                sequence=next_sequence,
            ) from exc
        return record, new_manifest
