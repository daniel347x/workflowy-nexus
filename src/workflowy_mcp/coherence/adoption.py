"""Journal adoption engine (S03 §5).

One process-local adoption authority: every cache-backed operation adopts
the current manifest epoch/head through THIS engine before reading cache
state.  Adoption is incremental whenever possible:

- **Fast path (§5.1):** the locally published view already matches the
  manifest ``(epoch_id, journal_head_seq)`` → return the SAME view object;
  no replay, no base reload, no coherence mutex beyond the strict
  lock-free manifest read (S01/S02 durable replacement makes a lock-free
  read complete-or-old).
- **Same-epoch tail replay (§5.3):** clone nothing globally — apply only
  the missing contiguous records ``adopted+1 .. captured_head`` onto a
  private payload and CAS-publish.
- **Epoch reload (§5.4):** discard the old basis, load ONLY the
  manifest-referenced base, replay the active range through the captured
  head, publish one new view.  Timestamp order is never consulted and
  old-epoch node objects are never reused.
- **Failure recovery (§5.5):** a failed incremental apply publishes
  nothing; one clean-base reload + complete active replay to the same
  captured head may recover (``recovered_from_base``); repeated failure is
  a loud typed ``CacheAdoptionError`` with the last good view untouched.

Markers (``adopted_sequence`` / epoch identity) live ONLY on the built
``CacheView``; they become visible with the completed local swap, never
before (§5.7).  An operation linearizes at the manifest epoch/head
captured for its adoption — a concurrently advancing shared head is
picked up by the NEXT operation, never by spinning (§5.6).

Lock doctrine (§5.2 / invariant 11): coherence mutex → publisher mutex,
never the reverse; journal record READS are bounded local reads performed
under the coherence mutex; full cache copying/replay and CAS publication
happen OUTSIDE it.  No network I/O under either.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .cache_view import CacheView, CacheViewPublisher
from .effects import ApplicationMode, apply_journal_transaction
from .errors import (
    CacheAdoptionError,
    CacheViewError,
    CoherenceError,
    CoherenceStateMissingError,
    EffectApplicationError,
    JournalIntegrityError,
)
from .journal_store import _recover_orphans_locked, _validate_record_against_manifest
from .paths import CoherencePaths, coherence_lock_async, journal_record_filename
from .schema import CoherenceManifest, JournalTransaction, read_manifest
from .snapshot_store import (
    MaterializedView,
    materialize_current_payload,
    read_journal_records,
)

# ---------------------------------------------------------------------------
# The unpopulated ("no cache") sentinel view
# ---------------------------------------------------------------------------

#: Sentinel epoch identity of the UNPOPULATED view.  A real epoch id is a
#: ``secrets.token_hex(16)`` product; the all-zero form is a reserved,
#: never-published sentinel meaning "this process holds no adopted cache".
UNPOPULATED_EPOCH_ID = "0" * 32


def unpopulated_cache_view(*, account_scope_id: str | None = None) -> CacheView:
    """The empty sentinel view: no adopted cache, no lineage, sequence 0."""

    return CacheView.build(
        epoch_number=0,
        epoch_id=UNPOPULATED_EPOCH_ID,
        adopted_sequence=0,
        nodes_export={"nodes": []},
        account_scope_id=account_scope_id,
    )


def is_unpopulated_view(view: CacheView) -> bool:
    """True iff ``view`` is the no-cache sentinel (never a real lineage)."""

    return view.epoch_id == UNPOPULATED_EPOCH_ID


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CacheAdoptionResult:
    """The outcome of one ``adopt_manifest_head`` call (S03 §4)."""

    view: CacheView
    disposition: Literal[
        "already_current", "tail_replayed", "epoch_reloaded", "recovered_from_base"
    ]
    from_epoch_id: str | None
    from_sequence: int | None
    to_epoch_id: str
    to_sequence: int
    records_applied: int
    diagnostics: tuple[dict[str, Any], ...]


class _LocalEpochAdvanced(Exception):
    """Internal control flow: the LOCAL publisher moved to another epoch
    while this adoption was building — restart from the new state."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _markers(view: CacheView) -> tuple[int, int]:
    return (view.epoch_number, view.adopted_sequence)


def _result(
    *,
    view: CacheView,
    disposition: str,
    basis: CacheView | None,
    to_epoch_id: str,
    to_sequence: int,
    records_applied: int,
    diagnostics: list[dict[str, Any]],
) -> CacheAdoptionResult:
    return CacheAdoptionResult(
        view=view,
        disposition=disposition,  # type: ignore[arg-type]
        from_epoch_id=None if basis is None else basis.epoch_id,
        from_sequence=None if basis is None else basis.adopted_sequence,
        to_epoch_id=to_epoch_id,
        to_sequence=to_sequence,
        records_applied=records_applied,
        diagnostics=tuple(diagnostics),
    )


def _cas_publish(
    publisher: CacheViewPublisher,
    build,
    *,
    context: str,
    max_attempts: int = 4,
) -> tuple[CacheView, bool]:
    """Bounded compare-and-swap publication loop.

    ``build(current)`` returns the candidate successor, or ``None`` when
    the current view already satisfies the goal (no publication needed).
    ``build`` runs OUTSIDE the publisher mutex; the swap is identity-CAS.
    """

    last_error: Exception | None = None
    for _attempt in range(max_attempts):
        current = publisher.capture()
        candidate = build(current)
        if candidate is None:
            return current, False
        try:
            publisher.publish(candidate, expected_current=current)
            return candidate, True
        except CacheViewError as exc:
            last_error = exc
    raise CacheAdoptionError(
        f"adoption publication raced beyond {max_attempts} attempts ({context})"
    ) from last_error


# ---------------------------------------------------------------------------
# Same-epoch incremental tail replay (§5.3)
# ---------------------------------------------------------------------------


def _replay_tail_onto(
    payload: Mapping[str, Any],
    records: list[JournalTransaction],
    *,
    account_scope_id: str,
    diagnostics: list[dict[str, Any]],
) -> dict[str, Any]:
    """Apply the captured tail records in order (replay_authoritative)."""

    working: dict[str, Any] = dict(payload)
    for record in records:
        working = apply_journal_transaction(
            working,
            record,
            expected_sequence=record.sequence,
            mode=ApplicationMode.REPLAY_AUTHORITATIVE,
            expected_account=account_scope_id,
            diagnostics=diagnostics,
        )
    return working


def _publish_tail_replay(
    publisher: CacheViewPublisher,
    *,
    basis: CacheView,
    records: list[JournalTransaction],
    manifest: CoherenceManifest,
) -> CacheAdoptionResult:
    """Publish ``basis + records`` with rebase-on-race semantics (§5.3).

    - current already at/beyond target (same epoch) → return it;
    - current same epoch, behind target (incl. a transition COW patch at
      the SAME markers or a mid-way adopter) → rebase the remaining tail
      onto that newer locally-patched view and retry the CAS;
    - current same epoch, BELOW the basis → impossible by construction;
      fail closed (never a blind last-writer-wins swap);
    - current epoch changed → the caller restarts from the new state.
    """

    target_head = manifest.journal_head_seq
    target_epoch_id = manifest.epoch_id
    records_by_seq = {record.sequence: record for record in records}
    diag_holder: dict[str, list[dict[str, Any]]] = {"diagnostics": []}
    applied_holder: dict[str, int] = {"applied": 0}

    def build(current: CacheView) -> CacheView | None:
        if current.epoch_id == target_epoch_id and current.adopted_sequence >= target_head:
            return None
        if current.epoch_id != basis.epoch_id:
            raise _LocalEpochAdvanced()
        if current.adopted_sequence < basis.adopted_sequence:
            raise CacheAdoptionError(
                "local view regressed below the adoption basis in the same epoch",
                epoch_id=current.epoch_id,
                sequence=current.adopted_sequence,
            )
        attempt_diagnostics: list[dict[str, Any]] = []
        working = _replay_tail_onto(
            current.nodes_export,
            [
                records_by_seq[seq]
                for seq in range(current.adopted_sequence + 1, target_head + 1)
            ],
            account_scope_id=manifest.account_scope_id,
            diagnostics=attempt_diagnostics,
        )
        diag_holder["diagnostics"] = attempt_diagnostics
        applied_holder["applied"] = target_head - current.adopted_sequence
        return CacheView.build(
            epoch_number=manifest.epoch_number,
            epoch_id=target_epoch_id,
            adopted_sequence=target_head,
            nodes_export=working,
            account_scope_id=manifest.account_scope_id,
        )

    published, did_publish = _cas_publish(
        publisher, build, context="same-epoch tail replay"
    )
    return _result(
        view=published,
        disposition="tail_replayed" if did_publish else "already_current",
        basis=basis,
        to_epoch_id=target_epoch_id,
        to_sequence=target_head,
        records_applied=applied_holder["applied"] if did_publish else 0,
        diagnostics=diag_holder["diagnostics"],
    )


# ---------------------------------------------------------------------------
# Epoch reload (§5.4) and clean-base recovery (§5.5)
# ---------------------------------------------------------------------------


def _materialize_reload(
    paths: CoherencePaths, manifest: CoherenceManifest
) -> MaterializedView:
    """Load ONLY the manifest-referenced base + active range (never newest)."""

    return materialize_current_payload(paths, manifest)


def _publish_epoch_view(
    publisher: CacheViewPublisher,
    *,
    new_view: CacheView,
    disposition: str,
    basis: CacheView | None,
    records_applied: int,
    diagnostics: list[dict[str, Any]],
) -> CacheAdoptionResult:
    """Regression-guarded publication of a reloaded/recovered view."""

    def build(current: CacheView) -> CacheView | None:
        if not is_unpopulated_view(current) and _markers(current) >= _markers(new_view):
            # A newer/equivalent local view already exists — never regress.
            return None
        return new_view

    published, did_publish = _cas_publish(publisher, build, context=disposition)
    final_disposition = disposition if did_publish else "already_current"
    return _result(
        view=published,
        disposition=final_disposition,
        basis=basis,
        to_epoch_id=new_view.epoch_id,
        to_sequence=new_view.adopted_sequence,
        records_applied=records_applied if did_publish else 0,
        diagnostics=diagnostics,
    )


def _reload_from_manifest(
    publisher: CacheViewPublisher,
    *,
    paths: CoherencePaths,
    manifest: CoherenceManifest,
    basis: CacheView | None,
    disposition: str,
) -> CacheAdoptionResult:
    """§5.4: full epoch-base reload + complete active replay to the head."""

    materialized = _materialize_reload(paths, manifest)
    new_view = CacheView.build(
        epoch_number=manifest.epoch_number,
        epoch_id=manifest.epoch_id,
        adopted_sequence=manifest.journal_head_seq,
        nodes_export=materialized.payload,
        account_scope_id=manifest.account_scope_id,
    )
    records_applied = max(
        0, manifest.journal_head_seq - manifest.journal_floor_seq + 1
    )
    return _publish_epoch_view(
        publisher,
        new_view=new_view,
        disposition=disposition,
        basis=basis,
        records_applied=records_applied,
        diagnostics=[],
    )


# ---------------------------------------------------------------------------
# The one adoption authority
# ---------------------------------------------------------------------------


# @beacon[
#   id=coherence@adopt-manifest-head,
#   slice_labels=ra-coherence,ra-coherence-journal,ra-workflowy-cache,nexus--architecture,core-v1-keep,
#   kind=ast,
#   comment=S03 journal adoption engine (§5): lock-free fast head check; slow-path snapshot capture under the coherence mutex (orphan recovery, contiguous record reads); same-epoch tail replay with rebase-on-race CAS (never discards a local patch, never regresses); epoch reload from the manifest base only; one clean-base recovery; markers publish only with a completed view; coherence mutex -> publisher mutex, replay always outside.,
# ]
async def adopt_manifest_head(
    *,
    paths: CoherencePaths,
    publisher: CacheViewPublisher,
    snapshot_dir: str | Path,
    cancel_check: Any = None,
) -> CacheAdoptionResult:
    """Adopt the manifest epoch/head into the process-local cache publisher.

    Exactly one contiguous prefix through one observed manifest head is
    adopted per call; the published view's markers advance only with a
    completed local apply (§5.7).  See the module docstring for the four
    adoption dispositions and the failure-recovery contract.
    """

    restarts = 0
    while True:
        try:
            return await _adopt_once(
                paths=paths,
                publisher=publisher,
                snapshot_dir=snapshot_dir,
                cancel_check=cancel_check,
            )
        except _LocalEpochAdvanced:
            restarts += 1
            if restarts > 2:
                raise CacheAdoptionError(
                    "local epoch advanced repeatedly during adoption",
                    path=paths.manifest_path,
                ) from None


async def _adopt_once(
    *,
    paths: CoherencePaths,
    publisher: CacheViewPublisher,
    snapshot_dir: str | Path,
    cancel_check: Any,
) -> CacheAdoptionResult:
    from .refresh_authority import bootstrap_coherence_from_legacy

    # ------------------------------------------------------------------
    # §5.1 fast head check (lock-free manifest read: complete-or-old).
    # ------------------------------------------------------------------
    local = publisher.capture()
    manifest = read_manifest(paths, required=False)
    if manifest is None:
        manifest = bootstrap_coherence_from_legacy(paths, snapshot_dir=snapshot_dir)

    if _is_current(local, manifest):
        return _result(
            view=local,
            disposition="already_current",
            basis=local,
            to_epoch_id=manifest.epoch_id,
            to_sequence=manifest.journal_head_seq,
            records_applied=0,
            diagnostics=[],
        )

    # ------------------------------------------------------------------
    # §5.2 slow adoption snapshot capture (bounded reads under the mutex).
    # ------------------------------------------------------------------
    async with coherence_lock_async(paths, cancel_check=cancel_check):
        manifest = read_manifest(paths, required=True)
        assert manifest is not None
        manifest = _recover_orphans_locked(paths, manifest, fs_ops=None)
        captured_head = manifest.journal_head_seq
        same_epoch = (
            not is_unpopulated_view(local) and local.epoch_id == manifest.epoch_id
        )

        if same_epoch and local.adopted_sequence == captured_head:
            return _result(
                view=local,
                disposition="already_current",
                basis=local,
                to_epoch_id=manifest.epoch_id,
                to_sequence=captured_head,
                records_applied=0,
                diagnostics=[],
            )

        tail_records: list[JournalTransaction] = []
        if same_epoch:
            if local.adopted_sequence > captured_head:
                # Local sequence AHEAD of the shared head: the manifest
                # regressed beneath us (operator tamper / restored state).
                raise JournalIntegrityError(
                    "local adopted sequence is ahead of the manifest journal head",
                    path=paths.manifest_path,
                    epoch_id=manifest.epoch_id,
                    sequence=local.adopted_sequence,
                )
            tail_records = read_journal_records(
                paths, local.adopted_sequence + 1, captured_head
            )
            for record in tail_records:
                _validate_record_against_manifest(
                    record,
                    manifest,
                    path=paths.journal_dir / journal_record_filename(record.sequence),
                )
    # -- coherence mutex released BEFORE full cache copying/replay -------

    # ------------------------------------------------------------------
    # §5.3 same-epoch incremental replay (private, outside the mutex).
    # ------------------------------------------------------------------
    if same_epoch:
        try:
            return _publish_tail_replay(
                publisher, basis=local, records=tail_records, manifest=manifest
            )
        except (EffectApplicationError, CacheViewError) as exc:
            # §5.5: local cache-state divergence/application failure → ONE
            # clean-base recovery to the same captured head.  Sequence,
            # account, and schema failures are NOT divergence and propagate
            # loudly without a futile retry.
            return _recover_from_base(
                publisher,
                paths=paths,
                manifest=manifest,
                basis=local,
                cause=exc,
            )

    # ------------------------------------------------------------------
    # §5.4 epoch reload (no view, unpopulated, or epoch differs).
    # ------------------------------------------------------------------
    if manifest.base_snapshot_path is None:
        if is_unpopulated_view(local) and captured_head == 0:
            # Genuinely empty lineage (bootstrap state): nothing to adopt;
            # the empty sentinel IS the current state.
            return _result(
                view=local,
                disposition="already_current",
                basis=local,
                to_epoch_id=manifest.epoch_id,
                to_sequence=0,
                records_applied=0,
                diagnostics=[],
            )
        raise CoherenceStateMissingError(
            "manifest lineage carries no base snapshot; a full refresh is "
            "required before cache adoption",
            path=paths.manifest_path,
            epoch_id=manifest.epoch_id,
        )

    return _reload_from_manifest(
        publisher,
        paths=paths,
        manifest=manifest,
        basis=local,
        disposition="epoch_reloaded",
    )


def _is_current(local: CacheView, manifest: CoherenceManifest) -> bool:
    """Fast-path currency (§5.1 step 4): local markers == manifest markers."""

    if is_unpopulated_view(local):
        # The sentinel is current only with a genuinely empty lineage.
        return manifest.base_snapshot_path is None and manifest.journal_head_seq == 0
    return (
        local.epoch_id == manifest.epoch_id
        and local.adopted_sequence == manifest.journal_head_seq
    )


def _recover_from_base(
    publisher: CacheViewPublisher,
    *,
    paths: CoherencePaths,
    manifest: CoherenceManifest,
    basis: CacheView,
    cause: CoherenceError,
) -> CacheAdoptionResult:
    """§5.5: one clean epoch-base reload + complete active replay.

    Publishes ``recovered_from_base`` on success; a repeated failure is a
    loud typed ``CacheAdoptionError`` and the last good view stays
    published, markers unchanged.
    """

    if manifest.base_snapshot_path is None:
        raise CacheAdoptionError(
            f"clean-base recovery impossible: manifest carries no base "
            f"(incremental failure: {cause})",
            path=paths.manifest_path,
            epoch_id=manifest.epoch_id,
        ) from cause
    try:
        return _reload_from_manifest(
            publisher,
            paths=paths,
            manifest=manifest,
            basis=basis,
            disposition="recovered_from_base",
        )
    except CoherenceError as exc:
        raise CacheAdoptionError(
            f"journal adoption failed and clean-base recovery also failed: {exc}",
            path=paths.manifest_path,
            epoch_id=manifest.epoch_id,
            sequence=manifest.journal_head_seq,
        ) from exc
