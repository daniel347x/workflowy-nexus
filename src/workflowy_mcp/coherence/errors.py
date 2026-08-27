"""Coherence error taxonomy (S01 §4.1).

One typed hierarchy rooted at :class:`CoherenceError`.  Every error carries
structured recovery context (artifact path, account scope, epoch/sequence
where available, and a recovery class) so operators and later sessions can
classify failures without parsing message text.  Messages never include the
API key or any credential material.
"""

from __future__ import annotations

from typing import Any


class CoherenceError(Exception):
    """Root of the coherence error hierarchy.

    Attributes:
        path: artifact path involved in the failure, when known.
        account_scope_id: 32-hex account scope involved, when known.
        epoch_id / sequence: lineage context, when known.
        recovery_class: one of ``bootstrap`` | ``refresh`` | ``quarantine`` |
            ``retry`` | ``bug`` — the broad recovery route for the failure.
    """

    recovery_class = "bug"

    def __init__(
        self,
        message: str,
        *,
        path: Any = None,
        account_scope_id: str | None = None,
        epoch_id: str | None = None,
        sequence: int | None = None,
    ) -> None:
        self.path = None if path is None else str(path)
        self.account_scope_id = account_scope_id
        self.epoch_id = epoch_id
        self.sequence = sequence
        context: list[str] = []
        if self.path is not None:
            context.append(f"path={self.path}")
        if account_scope_id is not None:
            context.append(f"account={account_scope_id}")
        if epoch_id is not None:
            context.append(f"epoch={epoch_id}")
        if sequence is not None:
            context.append(f"seq={sequence}")
        context.append(f"recovery={self.recovery_class}")
        super().__init__(f"{message} [{', '.join(context)}]")


class CoherenceStateMissingError(CoherenceError):
    """Required bootstrap/base state absent (e.g. manifest not initialized)."""

    recovery_class = "bootstrap"


class CoherenceSchemaError(CoherenceError):
    """Malformed current-version artifact (bad types, invariants, keys)."""

    recovery_class = "refresh"


class UnsupportedCoherenceSchemaError(CoherenceError):
    """Unknown future schema version — fail closed, never best-effort parse."""

    recovery_class = "refresh"


class CoherenceAccountMismatchError(CoherenceError):
    """Artifact belongs to another account scope."""

    recovery_class = "refresh"


class CoherenceLockError(CoherenceError):
    """Dedicated coherence mutex unavailable/broken.

    ``busy`` distinguishes ordinary contention (retry) from a broken lock
    surface (refresh/operator inspection).  The underlying governance lock
    detail is preserved in ``detail``.
    """

    def __init__(
        self,
        message: str,
        *,
        busy: bool = False,
        detail: str | None = None,
        **kwargs: Any,
    ) -> None:
        self.busy = busy
        self.detail = detail
        # recovery_class must be set BEFORE the base formats the context.
        self.recovery_class = "retry" if busy else "refresh"
        super().__init__(message, **kwargs)


class ManifestConflictError(CoherenceError):
    """Compare-and-swap precondition failed (stale writer)."""

    recovery_class = "retry"


class JournalIntegrityError(CoherenceError):
    """Gap, reversal, duplicate sequence, malformed committed record, or a
    manifest pointing beyond durable records."""

    recovery_class = "quarantine"


class JournalPublicationError(CoherenceError):
    """Physical record/head publication failure."""

    recovery_class = "retry"


class EffectValidationError(CoherenceError):
    """Invalid field mask/payload/inter-effect contract."""

    recovery_class = "bug"


class EffectApplicationError(CoherenceError):
    """Valid effect cannot be safely applied to the supplied cache state."""

    recovery_class = "bug"


class CacheViewError(CoherenceError):
    """Malformed/duplicate cache identity or invalid publication."""

    recovery_class = "bug"


class CacheAdoptionError(CoherenceError):
    """Journal adoption into the process-local cache view failed (S03).

    Raised when neither incremental replay nor the one permitted clean-base
    recovery can produce a complete, verified view — the last good view (if
    any) remains published and adopted markers never advance.
    """

    recovery_class = "refresh"


class RefreshClaimError(CoherenceError):
    """Refresh-publication claim acquisition/join/wait failure (S02)."""

    recovery_class = "retry"
