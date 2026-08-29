"""CacheView and copy-on-write publication scaffold (S01 §10, Axiom 5).

A process's adopted cache is published as an IMMUTABLE view: base adoption
and journal replay build a NEW view privately and atomically swap the
published reference under the process-local publisher mutex.  Node dicts
belonging to a published view are never mutated in place, so a long-running
read captures one view reference and sees exactly one generation end-to-end.

The cache stays plain dicts/JSON — only this small published-view container
is new.  There is deliberately no pervasive runtime node wrapper: ownership
discipline plus later permanent static fences enforce immutability.

Lock doctrine (fixed order, §5.2)::

    cross-process coherence mutex
        → process-local CacheView publisher mutex

The reverse order is forbidden.  The publisher mutex is a short
process-local lock covering only reference swaps and view construction —
never network I/O.
"""

from __future__ import annotations

import copy
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .errors import CacheViewError


# @beacon[
#   id=coherence@cache-view,
#   slice_labels=nexus--architecture,ra-workflowy-cache,core-v1-keep,
#   kind=ast,
#   comment=S01 Axiom-5 immutable CacheView + COW publisher: deep-owned nodes_export/nodes_by_id sharing identity within one view, one-ID-index build with duplicate/missing-ID failure, atomic swap under the process-local publisher mutex, stale CAS rejection.,
# ]
@dataclass(frozen=True)
class CacheView:
    """One immutable published cache generation.

    ``nodes_export`` and ``nodes_by_id`` reference the SAME owned node
    objects within one view, but no object is aliased to caller-owned input
    or to another view.  ``account_scope_id`` is optional in S01 scaffold
    use; replay/adoption (S03) binds it so journal application can reject
    cross-account records (audit amendment A6).
    """

    epoch_number: int
    epoch_id: str
    adopted_sequence: int
    nodes_export: dict[str, Any]
    nodes_by_id: dict[str, dict[str, Any]]
    account_scope_id: str | None = None

    @classmethod
    def build(
        cls,
        *,
        epoch_number: int,
        epoch_id: str,
        adopted_sequence: int,
        nodes_export: Mapping[str, Any],
        account_scope_id: str | None = None,
    ) -> CacheView:
        """Deep-copy/normalize ownership and build exactly one ID index.

        Deep-owns the ENTIRE payload — nodes AND top-level nested metadata —
        while retaining one shared node identity between ``nodes_export``
        and ``nodes_by_id``.  Duplicate or missing node IDs fail before
        publication.
        """

        if isinstance(epoch_number, bool) or not isinstance(epoch_number, int) or epoch_number < 0:
            raise CacheViewError("CacheView: epoch_number must be a non-negative integer")
        if not isinstance(epoch_id, str) or not epoch_id:
            raise CacheViewError("CacheView: epoch_id must be a nonempty string")
        if (
            isinstance(adopted_sequence, bool)
            or not isinstance(adopted_sequence, int)
            or adopted_sequence < 0
        ):
            raise CacheViewError("CacheView: adopted_sequence must be a non-negative integer")
        if account_scope_id is not None:
            from .paths import validate_account_scope_id

            validate_account_scope_id(account_scope_id)
        if not isinstance(nodes_export, Mapping):
            raise CacheViewError("CacheView: nodes_export must be a mapping")
        nodes = nodes_export.get("nodes")
        if not isinstance(nodes, list):
            raise CacheViewError("CacheView: nodes_export is missing its 'nodes' list")

        owned_export = copy.deepcopy(dict(nodes_export))
        owned_nodes = owned_export["nodes"]
        index: dict[str, dict[str, Any]] = {}
        for node in owned_nodes:
            if not isinstance(node, dict):
                raise CacheViewError("CacheView: node entries must be objects")
            node_id = node.get("id")
            if node_id is None or not str(node_id).strip():
                raise CacheViewError("CacheView: node with missing/blank id")
            node_id = str(node_id)
            node["id"] = node_id
            if node_id in index:
                raise CacheViewError(f"CacheView: duplicate node id {node_id!r}")
            index[node_id] = node

        return cls(
            epoch_number=epoch_number,
            epoch_id=epoch_id,
            adopted_sequence=adopted_sequence,
            nodes_export=owned_export,
            nodes_by_id=index,
            account_scope_id=account_scope_id,
        )


class CacheViewPublisher:
    """Process-local atomic publication holder for the adopted CacheView.

    The swap occurs under ONE short process-local mutex.  There is no
    in-place mutator: transformations clone only the changed structure
    privately and publish a new view.
    """

    def __init__(self, initial: CacheView, *, transition_policy: Any = None) -> None:
        if not isinstance(initial, CacheView):
            raise CacheViewError("CacheViewPublisher requires an initial CacheView")
        self._mutex = threading.Lock()
        self._view = initial
        # S03-CR-02: optional sparse transition-effect policy (a
        # TransitionEffectPolicy from coherence.transition_effects, or None).
        # When present, epoch-reload/recovery publication rebases the offer
        # through the ONE sparse merge authority and commits the surviving
        # effects atomically with the swap (coherence.adoption._publish_epoch_view).
        # Plain attribute (never forbidden); coherence-internal/test publishers
        # leave it None and keep the sealed no-overlay behavior.
        self.transition_policy = transition_policy

    def capture(self) -> CacheView:
        """Return one stable view reference (safe to retain across swaps)."""

        with self._mutex:
            return self._view

    def publish(
        self, new_view: CacheView, *, expected_current: CacheView | None = None
    ) -> CacheView:
        """Atomically swap the published view.

        Stale compare-and-swap publication (``expected_current`` supplied
        but no longer current) is rejected.
        """

        if not isinstance(new_view, CacheView):
            raise CacheViewError("publish requires a CacheView")
        with self._mutex:
            if expected_current is not None and self._view is not expected_current:
                raise CacheViewError(
                    "stale publication: expected current view no longer current"
                )
            self._view = new_view
            return new_view

    def build_and_publish(
        self,
        transform: Callable[[CacheView], CacheView],
        *,
        expected_current: CacheView | None = None,
    ) -> CacheView:
        """Capture, transform privately, and atomically publish the result.

        The transform runs OUTSIDE the publisher mutex (audit amendment
        A5.2): the mutex only ever covers reference reads and the final
        identity compare-and-swap, so a slow transform never blocks
        concurrent captures.  The transform receives the captured immutable
        view and MUST return a NEW CacheView (never a mutated alias).
        """

        with self._mutex:
            current = self._view
            if expected_current is not None and current is not expected_current:
                raise CacheViewError(
                    "stale publication: expected current view no longer current"
                )
        new_view = transform(current)
        if not isinstance(new_view, CacheView):
            raise CacheViewError("transform must return a CacheView")
        if new_view is current:
            raise CacheViewError("transform must not return its input view")
        with self._mutex:
            if self._view is not current:
                raise CacheViewError(
                    "stale publication: view changed while the new view was building"
                )
            self._view = new_view
            return new_view

    def publish_with_commit(
        self,
        new_view: CacheView,
        *,
        expected_current: CacheView,
        commit: Callable[[], None] | None = None,
    ) -> CacheView:
        """Atomically swap AND run one commit callback under the same mutex (S03).

        The S03 transition COW bridge couples each view publication to legacy
        dirty-ID bookkeeping: a reader must never observe the new view with
        half-applied bookkeeping (or vice versa), so the swap and the commit
        are one critical section.  ``commit`` must be short, local, and free
        of I/O — it runs while the publisher mutex is held.
        """

        if not isinstance(new_view, CacheView):
            raise CacheViewError("publish requires a CacheView")
        with self._mutex:
            if self._view is not expected_current:
                raise CacheViewError(
                    "stale publication: expected current view no longer current"
                )
            self._view = new_view
            if commit is not None:
                commit()
            return new_view

    def synchronized(self, fn: Callable[[CacheView], Any]) -> Any:
        """Run one short process-local critical section under the publisher mutex.

        ``fn`` receives the CURRENT view (already under the mutex — never
        call ``capture()`` from inside ``fn``; the mutex is not
        re-entrant).  Exists for bookkeeping that must stay atomic with
        view publication (e.g. the legacy dirty-ID set, S03 §6.2).  Never
        perform I/O or long-running work inside ``fn``; the fixed lock
        order (coherence mutex → publisher mutex) still applies, so a
        coherence-mutex holder may call this, never the reverse.
        """

        with self._mutex:
            return fn(self._view)
