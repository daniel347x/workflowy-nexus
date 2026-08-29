"""S03-CR-02 transition-COW sparse effects — per-field authority, ONE merge authority.

The 4fb06a1 transition overlay tracked only node IDs
(``_transition_cow_overlay_ids``) and replaced whole nodes on any content
difference; it also advanced a running operation's task snapshot forward to
the complete newer publisher generation.  The follow-up audit (CR-02A/B/C)
found three reachable defects in that design:

- ordinary cross-process epoch adoption
  (``adopt_manifest_head`` → ``_reload_from_manifest`` → ``_publish_epoch_view``)
  never consulted the overlay (only the client lineage adapter did);
- ID-only whole-node replacement violates per-field authority (Axiom 7) and
  can mask a later legitimate server/GUI value on every future epoch
  publication while dirt is cleared;
- forward task-snapshot advancement imports unrelated newer-generation
  state into a running operation, violating the locked one-generation
  invariant (S03 §1.2/§6.3).

This module is the repair — one cohesive, shared authority consumed by
EVERY epoch/lineage publication route:

1. same-process refresh/compat/warm-start/job-basis publication through
   ``WorkFlowyClientCore._publish_lineage_view``;
2. ordinary cross-process epoch reload through
   ``adopt_manifest_head`` → ``_reload_from_manifest`` → ``_publish_epoch_view``;
3. clean-base recovery through
   ``_recover_from_base`` → ``_reload_with_rotation_restart`` → ``_publish_epoch_view``.

Contracts implemented (work order A–F):

- A (one operation, one shared generation): a running operation's markers
  never move; its task snapshot gains ONLY its own sparse verified effect
  (``apply_transition_effects_to_nodes``), never the newer publisher
  generation (see ``coherence.operation_cache._advance_task_snapshot``).
- B (same-operation read-your-writes): the process publisher receives the
  newer generation + the operation's sparse effect; the operation's task
  snapshot receives its pinned generation + the same sparse effect.
- C (per-field authority): every transition effect is a sparse before/after
  field mask over the OWNED vocabulary (``TRANSITION_OWNED_FIELDS``), a
  canonical created record, or a tombstone — never an ID-only whole-node
  claim.  Server-managed fields (createdAt/modifiedAt/data) and
  unknown/cache-only metadata are NEVER owned and always ride the newer
  offer.  Effects compose deterministically in publication order (earliest
  prior, latest verified; last local effect wins only on overlapping
  authoritative fields).
- D (one authority): ``merge_offer_with_transition_effects`` is the single
  pure merge; the per-publisher ``TransitionEffectPolicy`` carries the
  effect store so the adoption engine (which never sees the client)
  applies the identical policy.
- E (no clean permanent staleness): the merge is a three-way discriminator
  per owned field — offered == verified ⇒ reflected (retire); offered ==
  prior ⇒ stale offer (carry verified, keep the effect, mark legacy dirty);
  anything else ⇒ genuine conflict: the OFFER wins, the field retires, and
  legacy-dirty evidence is marked so the state is never clean-but-wrong.
  A later legitimate server value therefore cannot be masked forever, and a
  carried write always leaves refresh-required evidence until a reflecting
  lineage retires it.  No S04 hard-barrier machinery is introduced; the
  legacy process-local dirty set remains the transition-mode healer
  surface (S16 retires it).
- F (publication atomicity): the merge is pure; the surviving-effect store
  and dirty bookkeeping commit under the SAME publisher critical section
  as the view swap; a failed publication leaves the last good view, the
  prior effect store, and dirty evidence untouched.

Text-value equivalence (documented, overlay-local): for the TEXT fields
``name``/``note``, ``None`` and ``""`` compare EQUAL.  The legacy patchers
write explicit ``None`` (model dumps) while exports omit or empty-string
text fields; without this equivalence a ``""``↔``None`` artifact pair would
carry forever and never retire.  The equivalence is confined to this
overlay — the S01 codec's explicit-null semantics are unchanged everywhere
else.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal

from .cache_view import CacheView
from .canonical_node import IngestionProfile, canonicalize_cache_node

# ---------------------------------------------------------------------------
# Owned-field vocabulary (Axiom 7 applied to the transition bridge)
# ---------------------------------------------------------------------------

# The canonical content fields a transition COW write may own.  Server-
# managed fields (createdAt / modifiedAt / data) and unknown/cache-only
# metadata are deliberately EXCLUDED: they always ride the newer lineage
# offer (Contract C — "unknown/cache-only metadata from a newer lineage
# offer must be preserved unless the local operation explicitly changed
# it", and no current patcher's semantic intent covers them).
TRANSITION_OWNED_FIELDS: frozenset[str] = frozenset(
    {"name", "note", "parent_id", "priority", "completed", "completedAt"}
)

_TEXT_FIELDS: frozenset[str] = frozenset({"name", "note"})


def _comparable(key: str, value: Any) -> Any:
    """Normalize one value for overlay comparison (None ≈ "" on text fields)."""

    if value is None and key in _TEXT_FIELDS:
        return ""
    return value


def _canonical(node: Mapping[str, Any]) -> dict[str, Any]:
    """Canonicalize one already-semantic cache node (zero additional decode)."""

    return canonicalize_cache_node(node, IngestionProfile.JOURNAL_SEMANTIC)


# ---------------------------------------------------------------------------
# The sparse effect representation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FieldWrite:
    """One owned field's before/after pair (transition field authority).

    ``prior`` is the field's value in the operation's basis view BEFORE the
    local write (``None`` when absent — text fields normalize to ``""``);
    ``verified`` is the value the verified local write installed.  The
    merge's three-way discriminator: offered == ``verified`` ⇒ reflected
    (retire); offered == ``prior`` ⇒ stale offer (carry ``verified``);
    anything else ⇒ genuine conflict (offer wins; retire dirty).
    """

    prior: Any
    verified: Any


@dataclass(frozen=True)
class TransitionEffect:
    """One sparse, field-authoritative transition-COW effect for one node.

    - ``fields``: an exact before/after mask over the owned vocabulary.
    - ``create``: the complete canonical created record (verbatim carry).
    - ``delete``: a tombstone — the local write owns the node's ABSENCE.
    """

    kind: Literal["fields", "create", "delete"]
    fields: Mapping[str, FieldWrite] = field(default_factory=dict)
    record: Mapping[str, Any] | None = None


# ---------------------------------------------------------------------------
# Derivation (the before/after field mask for one COW attempt)
# ---------------------------------------------------------------------------


def derive_transition_effects(
    before_nodes: Any, after_nodes: Any
) -> dict[str, TransitionEffect]:
    """Derive the sparse transition effects of ONE bridge COW attempt.

    ``before_nodes``/``after_nodes`` are the pre- and post-transform
    container lists (NOT views): transforms clone node dicts before
    mutating, so a node object that is not identity-equal to its
    predecessor was touched; an id absent from the final list is a local
    deletion; an id present only after is a local creation.  Both sides are
    canonicalized under JOURNAL_SEMANTIC (zero additional decoding — the
    eager patchers already normalize into semantic space), and the diff is
    restricted to the OWNED vocabulary with text-field None ≈ ""
    equivalence, so model-dump noise (explicit ``None`` text fields,
    timestamp/alias churn) never manufactures a phantom effect.
    """

    before_by_id: dict[str, Mapping[str, Any]] = {}
    for node in before_nodes:
        if isinstance(node, Mapping) and node.get("id") is not None:
            before_by_id[str(node["id"])] = node
    effects: dict[str, TransitionEffect] = {}
    seen: set[str] = set()
    for node in after_nodes:
        if not isinstance(node, Mapping) or node.get("id") is None:
            continue
        node_id = str(node["id"])
        seen.add(node_id)
        before = before_by_id.get(node_id)
        if before is node:
            continue  # identity — untouched by this attempt
        if before is None:
            effects[node_id] = TransitionEffect(kind="create", record=_canonical(node))
            continue
        before_c = _canonical(before)
        after_c = _canonical(node)
        fields: dict[str, FieldWrite] = {}
        for key in TRANSITION_OWNED_FIELDS:
            prior = _comparable(key, before_c.get(key))
            verified = _comparable(key, after_c.get(key))
            if prior != verified:
                fields[key] = FieldWrite(prior=prior, verified=verified)
        if fields:
            effects[node_id] = TransitionEffect(
                kind="fields", fields=MappingProxyType(fields)
            )
    for node_id in before_by_id:
        if node_id not in seen:
            effects[node_id] = TransitionEffect(kind="delete")
    return effects


# ---------------------------------------------------------------------------
# Composition (publication order; last local effect wins only on overlap)
# ---------------------------------------------------------------------------


def compose_transition_effect(
    existing: TransitionEffect | None, new: TransitionEffect
) -> TransitionEffect:
    """Compose two chronological effects on one node into one.

    ``new`` is chronologically LATER.  Rules: a tombstone supersedes every
    prior effect; a create supersedes defensively (same-ID recreation is
    impossible server-side); a fields write onto a create updates the
    created record in place (the whole record stays create-owned); fields
    onto fields keeps the EARLIEST prior and the LATEST verified per field
    (a stale lineage offer compares against the value before ALL local
    writes), with the later effect winning only overlapping fields.
    """

    if new.kind == "delete":
        return new
    if existing is None or existing.kind == "delete":
        return new
    if new.kind == "create":
        return new  # defensive — same-ID recreation is impossible server-side
    if existing.kind == "create":
        record = dict(existing.record or {})
        for key, write in new.fields.items():
            record[key] = write.verified
        return TransitionEffect(kind="create", record=record)
    merged: dict[str, FieldWrite] = dict(existing.fields)
    for key, write in new.fields.items():
        if key in merged:
            merged[key] = FieldWrite(prior=merged[key].prior, verified=write.verified)
        else:
            merged[key] = write
    return TransitionEffect(kind="fields", fields=MappingProxyType(merged))


# ---------------------------------------------------------------------------
# The ONE sparse merge authority (Contract D)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TransitionMerge:
    """The pure result of rebasing one lineage offer through the effect store."""

    rebased: CacheView
    surviving_effects: Mapping[str, TransitionEffect]
    dirty_ids: frozenset[str]


def merge_offer_with_transition_effects(
    offer: CacheView, effects: Mapping[str, TransitionEffect]
) -> TransitionMerge:
    """Rebase one strict-newer lineage offer through the transition effects.

    Pure: consumes the offer and a consistent store snapshot, returns the
    rebased view, the SURVIVING effect store (reflected/retired pieces
    dropped), and the legacy-dirty evidence to mark — the caller commits
    both under the same publisher critical section as the view swap.

    Per effect, the causal policy (Contract E):

    - ``delete`` + offered-absent ⇒ reflected (retire); offered-present ⇒
      the offer predates the verified deletion: carry the removal, keep the
      tombstone, mark dirty.
    - ``create`` + offered-absent ⇒ the offer predates the verified
      creation: carry the canonical record, keep the effect, mark dirty;
      offered-present ⇒ the offer PROVABLY postdates the creation (a stale
      offer cannot contain the node): the offer is the authority for every
      field — retire cleanly, no dirt (the published offer node already
      carries the server's latest values).
    - ``fields`` + offered-absent ⇒ uncertain disappearance: the offer
      wins, the effect retires, dirt preserves the evidence.
    - ``fields`` per owned field: offered == verified ⇒ reflected (retire
      the field); offered == prior ⇒ stale offer: carry the verified value,
      keep the field, mark dirty; anything else ⇒ genuine conflict: the
      offer wins the field, the field retires, dirt is marked.  A field
      that never reflects therefore always leaves refresh-required
      evidence — it can never linger as clean permanent staleness.
    """

    offered_raw_by_id: dict[str, dict[str, Any]] = {}
    offered_canonical_by_id: dict[str, dict[str, Any]] = {}
    for node in offer.nodes_export["nodes"]:
        if isinstance(node, dict) and node.get("id") is not None:
            node_id = str(node["id"])
            offered_raw_by_id[node_id] = node
            offered_canonical_by_id[node_id] = _canonical(node)

    surviving: dict[str, TransitionEffect] = {}
    dirty: set[str] = set()
    removals: set[str] = set()
    replacements: dict[str, dict[str, Any]] = {}
    appends: list[dict[str, Any]] = []

    for node_id, effect in effects.items():
        offered_raw = offered_raw_by_id.get(node_id)
        offered_c = offered_canonical_by_id.get(node_id)
        if effect.kind == "delete":
            if offered_c is None:
                continue  # reflected — the offer agrees the node is gone
            removals.add(node_id)
            surviving[node_id] = effect
            dirty.add(node_id)
            continue
        if effect.kind == "create":
            if offered_c is None:
                appends.append(dict(effect.record or {}))
                surviving[node_id] = effect
                dirty.add(node_id)
            # offered-present: the offer is newer and authoritative — retire.
            continue
        # fields
        if offered_c is None:
            dirty.add(node_id)  # uncertain disappearance — offer wins, retire dirty
            continue
        kept: dict[str, FieldWrite] = {}
        patch: dict[str, Any] | None = None
        for key, write in effect.fields.items():
            offered_value = _comparable(key, offered_c.get(key))
            if offered_value == write.verified:
                continue  # reflected — the offer already carries the write
            if offered_value == write.prior:
                # Stale offer — carry the verified local value.
                if patch is None:
                    patch = dict(offered_raw) if offered_raw is not None else {}
                patch[key] = write.verified
                kept[key] = write
                dirty.add(node_id)
            else:
                # Genuine conflict — the offer wins; the field retires dirty.
                dirty.add(node_id)
        if kept:
            surviving[node_id] = TransitionEffect(
                kind="fields", fields=MappingProxyType(kept)
            )
        if patch is not None:
            replacements[node_id] = patch

    if not (removals or replacements or appends):
        return TransitionMerge(offer, MappingProxyType(surviving), frozenset(dirty))

    new_nodes: list[dict[str, Any]] = []
    for node in offer.nodes_export["nodes"]:
        node_id = (
            str(node.get("id"))
            if isinstance(node, dict) and node.get("id") is not None
            else None
        )
        if node_id is not None and node_id in removals:
            continue
        if node_id is not None and node_id in replacements:
            new_nodes.append(replacements[node_id])
        else:
            new_nodes.append(node)
    new_nodes.extend(appends)
    payload = dict(offer.nodes_export)
    payload["nodes"] = new_nodes
    rebased = CacheView.build(
        epoch_number=offer.epoch_number,
        epoch_id=offer.epoch_id,
        adopted_sequence=offer.adopted_sequence,
        nodes_export=payload,
        account_scope_id=offer.account_scope_id,
    )
    return TransitionMerge(rebased, MappingProxyType(surviving), frozenset(dirty))


# ---------------------------------------------------------------------------
# Task-local overlay (Contract B — read-your-writes without marker movement)
# ---------------------------------------------------------------------------


def apply_transition_effects_to_nodes(
    nodes: Any, effects: Mapping[str, TransitionEffect]
) -> list[Any]:
    """Apply the operation's OWN sparse effects to one pinned node list.

    Used exclusively for the task-local read-your-writes overlay: the
    running operation keeps its pinned epoch/sequence and gains ONLY its
    own verified writes (never the newer publisher generation).  Only
    ``verified`` values and structural operations apply here — priors are
    merge discriminants, not inputs.  A fields effect on a node the pinned
    view does not carry is skipped (in the pinned generation that node does
    not exist); a create appends the canonical record; a delete removes the
    node and its descendants within this list.
    """

    if not effects:
        return list(nodes)

    node_list = list(nodes)
    by_id: dict[str, Any] = {}
    for node in node_list:
        if isinstance(node, dict) and node.get("id") is not None:
            by_id[str(node["id"])] = node

    deletes = {node_id for node_id, e in effects.items() if e.kind == "delete"}
    if deletes:
        # Expand tombstones over descendants within THIS node list (the same
        # descendant-collection algorithm as the production delete patcher).
        children_by_parent: dict[str, list[str]] = {}
        for node in node_list:
            if not isinstance(node, dict):
                continue
            child_id = node.get("id")
            parent_id = node.get("parent_id") or node.get("parentId")
            if child_id and parent_id:
                children_by_parent.setdefault(str(parent_id), []).append(str(child_id))
        stack = list(deletes)
        visited: set[str] = set()
        while stack:
            current = stack.pop()
            if current in visited:
                continue
            visited.add(current)
            for child_id in children_by_parent.get(current, []):
                if child_id not in deletes:
                    deletes.add(child_id)
                    stack.append(child_id)

    result: list[Any] = []
    for node in node_list:
        node_id = (
            str(node.get("id"))
            if isinstance(node, dict) and node.get("id") is not None
            else None
        )
        if node_id is not None and node_id in deletes:
            continue
        effect = effects.get(node_id) if node_id is not None else None
        if effect is None or effect.kind != "fields":
            result.append(node)
            continue
        patched = dict(node)
        for key, write in effect.fields.items():
            patched[key] = write.verified
        result.append(patched)
    for node_id, effect in effects.items():
        if effect.kind == "create" and node_id not in by_id:
            result.append(dict(effect.record or {}))
    return result


# ---------------------------------------------------------------------------
# The per-publisher policy (store + atomic merge commit)
# ---------------------------------------------------------------------------


# @beacon[
#   id=coherence@transition-effect-policy,
#   slice_labels=ra-coherence,ra-workflowy-cache,nexus--architecture,core-v1-keep,
#   kind=ast,
#   comment=S03-CR-02 sparse transition-effect authority: one pure merge (merge_offer_with_transition_effects) + one per-publisher policy consumed by EVERY epoch/lineage publication route (client _publish_lineage_view AND adoption _publish_epoch_view, incl. CF-S03CR-10 clean-base recovery); three-way per-field discriminator (reflect/stale-carry/conflict-offer-wins) with legacy-dirty evidence on every non-clean resolution; store mutations only inside the publisher critical section.,
# ]
class TransitionEffectPolicy:
    """Per-process transition-effect store and merge-commit authority.

    One instance rides each client's ``CacheViewPublisher``
    (``transition_policy`` attribute) so BOTH publication families — the
    client lineage adapter and the adoption engine's epoch publication —
    consume the identical sparse policy.  ``snapshot_effects`` returns one
    consistent store reference (the store is copy-on-write replaced, never
    mutated in place); ``compose_into`` and ``commit_merge`` run ONLY
    inside the publisher critical section (bridge commit / merge commit),
    so a store change always implies a view change and every CAS-retrying
    merge recomputes against the freshest store.
    """

    def __init__(
        self, *, on_dirty: Callable[[Iterable[str]], None] | None = None
    ) -> None:
        self._effects: dict[str, TransitionEffect] = {}
        self._on_dirty = on_dirty

    def snapshot_effects(self) -> Mapping[str, TransitionEffect]:
        """One consistent read of the current store (COW-replaced, never torn)."""

        return self._effects

    def compose_into(self, new_effects: Mapping[str, TransitionEffect]) -> None:
        """Accumulate one winning bridge attempt's effects (publisher-mutex only)."""

        if not new_effects:
            return
        merged = dict(self._effects)
        for node_id, effect in new_effects.items():
            merged[node_id] = compose_transition_effect(merged.get(node_id), effect)
        self._effects = merged

    def commit_merge(
        self,
        surviving_effects: Mapping[str, TransitionEffect],
        dirty_ids: Iterable[str],
    ) -> None:
        """Commit one merge outcome atomically with its view swap.

        Runs INSIDE the publisher critical section and must never raise:
        replaces the store with the merge's surviving effects and marks the
        merge's legacy-dirty evidence (AFTER any legacy clear/discard the
        caller's own commit already ran, so post-cut dirt survives — the
        S02 cut-token rule at the process-local layer).
        """

        self._effects = dict(surviving_effects)
        dirty = tuple(dirty_ids)
        if dirty and self._on_dirty is not None:
            self._on_dirty(dirty)
