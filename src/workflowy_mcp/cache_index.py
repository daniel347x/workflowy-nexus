"""Carried, immutable read facts for an exact CacheView (CI-VALUE…CI-CARRY).

Only registry bookkeeping is synchronized. Builds, endpoint diffs and patches
run outside the registry lock. Facts contain ids/scalars, not source records;
the persistent AVL maps share *data*, never a chain of preceding views.
"""
from __future__ import annotations

import asyncio
from collections.abc import Mapping
import contextvars
from dataclasses import dataclass, field
from fractions import Fraction
from functools import cached_property, partial
import logging
from threading import RLock
from types import MappingProxyType
from typing import Any
import weakref

log = logging.getLogger(__name__)
TOPOLOGY = "topology:KEY:PRIORITY"


@dataclass(frozen=True, slots=True)
class _Tree:
    key: Any
    value: Any
    left: Any = None
    right: Any = None
    height: int = 1
    size: int = 1


def _height(node):
    return node.height if node else 0


def _branch(key, value, left=None, right=None):
    return _Tree(key, value, left, right, 1 + max(_height(left), _height(right)),
                 1 + (left.size if left else 0) + (right.size if right else 0))


def _balance(key, value, left, right):
    if _height(left) > _height(right) + 1:
        if _height(left.right) > _height(left.left):
            pivot = left.right
            left = _branch(pivot.key, pivot.value,
                           _branch(left.key, left.value, left.left, pivot.left), pivot.right)
        return _branch(left.key, left.value, left.left, _branch(key, value, left.right, right))
    if _height(right) > _height(left) + 1:
        if _height(right.left) > _height(right.right):
            pivot = right.left
            right = _branch(pivot.key, pivot.value, pivot.left,
                            _branch(right.key, right.value, pivot.right, right.right))
        return _branch(right.key, right.value, _branch(key, value, left, right.left), right.right)
    return _branch(key, value, left, right)


def _put(node, key, value):
    if node is None:
        return _Tree(key, value)
    if key == node.key:
        return _branch(key, value, node.left, node.right)
    if key < node.key:
        return _balance(node.key, node.value, _put(node.left, key, value), node.right)
    return _balance(node.key, node.value, node.left, _put(node.right, key, value))


def _delete(node, key):
    if node is None:
        return None
    if key < node.key:
        return _balance(node.key, node.value, _delete(node.left, key), node.right)
    if key > node.key:
        return _balance(node.key, node.value, node.left, _delete(node.right, key))
    if node.left is None:
        return node.right
    if node.right is None:
        return node.left
    successor = node.right
    while successor.left:
        successor = successor.left
    return _balance(successor.key, successor.value, node.left, _delete(node.right, successor.key))


@dataclass(frozen=True, slots=True, eq=False)
class FactMap(Mapping):
    """Immutable ordered facts with path-copy single edits and cost-sized batches."""
    _root: Any = None

    @classmethod
    def from_items(cls, items):
        rows = sorted(dict(items).items())
        def build(lo, hi):
            if lo == hi:
                return None
            mid = (lo + hi) // 2
            key, value = rows[mid]
            return _branch(key, value, build(lo, mid), build(mid + 1, hi))
        return cls(build(0, len(rows)))

    def __len__(self):
        return self._root.size if self._root else 0

    def __getitem__(self, key):
        node = self._root
        while node is not None:
            if key == node.key:
                return node.value
            node = node.left if key < node.key else node.right
        raise KeyError(key)

    def __iter__(self):
        for key, _value in self.items():
            yield key

    def items(self):
        stack, node = [], self._root
        while stack or node is not None:
            while node is not None:
                stack.append(node)
                node = node.left
            node = stack.pop()
            yield node.key, node.value
            node = node.right

    def between(self, lower, upper):
        """Half-open ordered range, without scanning the rest of the directory."""
        stack, node = [], self._root
        while stack or node is not None:
            while node is not None:
                if node.key < lower:
                    node = node.right
                else:
                    stack.append(node)
                    node = node.left
            if not stack:
                break
            node = stack.pop()
            if node.key >= upper:
                break
            yield node.key, node.value
            node = node.right

    def set(self, key, value):
        return FactMap(_put(self._root, key, value))

    def discard(self, key):
        return FactMap(_delete(self._root, key))

    # @beacon[
    #   id=cache-index@FactMap.with_changes,
    #   role=FactMap.with_changes,
    #   slice_labels=mci-cache-index,
    #   kind=ast,
    #   comment=Applies one immutable fact-map batch: sparse edits share untouched AVL branches while wide edits build final cells once instead of allocating a path per key. Updates win over removals; no source records or views are retained.,
    # ]
    def with_changes(self, updates, *, removals=()):
        """Choose sparse path copies or a wide rebuild by a node-copy estimate."""
        updates = dict(updates)
        removals = set(removals).difference(updates)
        changed = len(updates) + len(removals)
        if not changed:
            return self
        size = len(self) + len(updates)
        if changed * size.bit_length() > size:
            rows = dict(self.items())
            for key in removals:
                rows.pop(key, None)
            rows.update(updates)
            return FactMap.from_items(rows.items())
        result = self
        for key in removals:
            result = result.discard(key)
        for key, value in updates.items():
            result = result.set(key, value)
        return result

    def copy(self):
        return dict(self.items())


@dataclass(frozen=True, slots=True)
class Unresolved:
    """A cell that must be recomputed by the requesting scoped legacy kernel."""
    reason: str


UNRESOLVED = Unresolved("deferred per-cell computation")


@dataclass(frozen=True)
class ChangeSet:
    """Transient patch input; replacement pairs borrow the two immutable views.

    The registry caches only _Delta (ids), never these record references.
    Neighbours in reordered are (previous_id | None, next_id | None).
    Parent sets include KEY, OR and SNAKE, including absent parents.
    Ordered add/remove tuples remain the traversal contract; their shared
    immutable membership sets keep wide carry passes linear in changed ids.
    """
    _delta: Any
    _before: Mapping
    _after: Mapping

    @property
    def adds(self) -> tuple[str, ...]:
        return self._delta.adds

    @property
    def removes(self) -> tuple[str, ...]:
        return self._delta.removes

    @cached_property
    def added_ids(self) -> frozenset[str]:
        return frozenset(self.adds)

    @cached_property
    def removed_ids(self) -> frozenset[str]:
        return frozenset(self.removes)

    @property
    def reordered(self) -> Mapping[str, tuple[str | None, str | None]]:
        return self._delta.reordered

    @cached_property
    def replaced(self) -> Mapping[str, tuple[Mapping, Mapping]]:
        return MappingProxyType({uid: (self._before[uid], self._after[uid]) for uid in self._delta.replaced})

    @cached_property
    def _neighbourhoods(self):
        return _changed_neighbourhoods(self._delta, self._before, self._after)

    @property
    def order_changed(self) -> frozenset[str]:
        return self._neighbourhoods[0]

    @property
    def parents_touched(self) -> frozenset[str]:
        return self._neighbourhoods[1]

    def __len__(self):
        return len(self.adds) + len(self.removes) + len(self.replaced) + len(self.reordered)


@dataclass(frozen=True)
class _Delta:
    adds: tuple
    removes: tuple
    replaced: tuple
    reordered: Mapping
    previous_order: tuple = ()


@dataclass
class _Entry:
    reference: Any
    facts: dict = field(default_factory=dict)
    diffs: dict = field(default_factory=dict)
    derived: bool = False
    augmented: bool = False
    base: Any = None
    source_ids: Any = None
    lineage_seeded: bool = False


@dataclass
class Family:
    name: str
    build: Any
    patch_facts: Any
    depends: tuple
    key_extra: Any
    heavy: bool
    fields: tuple
    base: Any = None
    augmented_base: Any = None
    counters: dict = field(default_factory=lambda: dict(
        views_indexed=0, carries=0, fresh_builds=0, seeds_installed=0, unexpected_fresh_builds=0,
        augmented_compositions=0))


_LOCK = RLock()
_ENTRIES: dict[int, _Entry] = {}
_FAMILIES: dict[str, Family] = {}
_VALUE_FIELDS = ("name", "nm", "note", "no", "parent_id", "parentId", "priority")


def _entry(view):
    key = id(view)
    with _LOCK:
        entry = _ENTRIES.get(key)
        if entry is not None and entry.reference() is view:
            return entry
        previous_entry = entry  # Release stale facts only after leaving the lock.
        def forget(reference):
            with _LOCK:
                old = _ENTRIES.get(key)
                if old is not None and old.reference is reference:
                    del _ENTRIES[key]
        entry = _Entry(weakref.ref(view, forget))
        _ENTRIES[key] = entry
        return entry


# @beacon[
#   id=cache-index@register-family,
#   role=family registration,
#   slice_labels=mci-cache-index,
#   kind=ast,
#   comment=Registers a pure build and change-sized patch_facts callback with same-view dependencies optional generation identity declared value fields and a measured heavy designation. The registration keyword stays patch; one strong live base per family and no predecessor chain.,
# ]
def register_family(name, *, build, patch, depends=(), key_extra=None, heavy=False, fields=()):
    """Register patch as patch_facts; fields extends the seed's compared-field union."""
    family = Family(name, build, patch, tuple(depends), key_extra, heavy, tuple(fields))
    with _LOCK:
        previous_family = _FAMILIES.get(name)
        _FAMILIES[name] = family
    return family


def pinned_view(obj=None):
    """Prove the operation view by `is`, never content or marker equality.

    Capture this on the loop and pass the view explicitly to a data worker.
    """
    from .coherence.operation_cache import current_operation_cache
    snapshot = current_operation_cache(required=False)
    if snapshot is None:
        return None
    view = snapshot.view
    return view if obj is None or obj is view.nodes_by_id or obj is view.nodes_export or obj is view.nodes_export.get("nodes") else None


# @beacon[
#   id=cache-index@note-derived-view,
#   role=derived lineage registration,
#   slice_labels=mci-cache-index,
#   kind=ast,
#   comment=Registers a weak explicit base without advancing a live family base. Archive augmented views opt into each family's independent strong augmented base; ordinary own-write overlays keep explicit-base then live-base carry order.,
# ]
def note_derived_view(view, *, base, augmented=False):
    """Register a derived view; only augmented views have a strong family lineage."""
    entry = _entry(view)
    with _LOCK:
        entry.derived = True
        entry.augmented = augmented
        entry.base = weakref.ref(base)


def _source_ids(view):
    # Recover row ids by identity, without reading/parsing any record field.
    if isinstance(view, _SeedInput):
        return view.ids
    entry = _entry(view)
    with _LOCK:
        cached = entry.source_ids
    if cached is not None:
        return cached
    rows = view.nodes_export["nodes"]
    if len(rows) == len(view.nodes_by_id) and all(record is row for (_uid, record), row in zip(view.nodes_by_id.items(), rows)):
        result = tuple(view.nodes_by_id)
    else:
        ids = {id(record): uid for uid, record in view.nodes_by_id.items()}
        result = tuple(ids[id(record)] for record in rows)
    with _LOCK:
        if entry.source_ids is None:
            entry.source_ids = result
        return entry.source_ids


def _order_delta(old_ids, new_ids):
    """Every retained id that crosses another retained id, plus every add."""
    if new_ids[:len(old_ids)] == old_ids:
        return MappingProxyType({uid: (new_ids[i - 1] if i else None,
                                       new_ids[i + 1] if i + 1 < len(new_ids) else None)
                                 for i, uid in enumerate(new_ids[len(old_ids):], len(old_ids))})
    if len(new_ids) < len(old_ids):
        remaining = set(new_ids)
        if tuple(uid for uid in old_ids if uid in remaining) == new_ids:
            return MappingProxyType({})
    positions = {uid: rank for rank, uid in enumerate(old_ids)}
    retained = [(uid, positions[uid]) for uid in new_ids if uid in positions]
    crossing, high = set(), -1
    for uid, rank in retained:
        if rank < high:
            crossing.add(uid)
        high = max(high, rank)
    low = len(old_ids)
    for uid, rank in reversed(retained):
        if rank > low:
            crossing.add(uid)
        low = min(low, rank)
    return MappingProxyType({uid: (new_ids[i - 1] if i else None,
                                   new_ids[i + 1] if i + 1 < len(new_ids) else None)
                             for i, uid in enumerate(new_ids) if uid in crossing or uid not in positions})


# @beacon[
#   id=cache-index@identity-order-diff,
#   role=endpoint identity diff,
#   slice_labels=mci-cache-index,
#   kind=ast,
#   comment=Compares record pointers and account row order for any two immutable views; caches only ids behind weak base identity so families on the same base share one endpoint diff. No record parsing encoding sorting or marker freshness test.,
# ]
def identity_order_diff(base_view, view):
    entry = _entry(view)
    with _LOCK:
        cached = entry.diffs.get(id(base_view))
    if cached is not None and cached[0]() is base_view:
        return _changes(cached[1], base_view, view)
    before, after = base_view.nodes_by_id, view.nodes_by_id
    adds, replaced = [], []
    for uid, record in after.items():
        if uid not in before:
            adds.append(uid)
        elif record is not before[uid]:
            replaced.append(uid)
    removes = tuple(uid for uid in before if uid not in after)
    delta = _make_delta(base_view, view, tuple(adds), removes, tuple(replaced))
    with _LOCK:
        previous = entry.diffs.get(id(base_view))
        if previous is None or previous[0]() is not base_view:
            entry.diffs[id(base_view)] = (weakref.ref(base_view), delta)
        else:
            delta = previous[1]
    return _changes(delta, base_view, view)


def _make_delta(before, after, adds, removes, replaced):
    old_ids, new_ids = _source_ids(before), _source_ids(after)
    reordered = _order_delta(old_ids, new_ids)
    retained = reordered.keys() - set(adds)
    previous = tuple(uid for uid in old_ids if uid in retained) if retained else ()
    return _Delta(adds, removes, replaced, reordered, previous)


def _parent(record, rule="KEY"):
    if rule == "KEY":
        value = record.get("parent_id") if "parent_id" in record else record.get("parentId")
    elif rule == "OR":
        value = record.get("parent_id") or record.get("parentId")
    else:
        value = record.get("parent_id")
    return str(value) if value is not None else None


def _changes(delta, before, after):
    # Lazy neighbourhood enrichment runs only when the patch requests it,
    # keeping the account-wide identity-and-order phase pointer-only.
    return ChangeSet(delta, before.nodes_by_id, after.nodes_by_id)


def _changed_neighbourhoods(delta, before, after):
    parents, order = set(), set()
    for uid in (*delta.adds, *delta.removes, *delta.replaced, *delta.reordered):
        for nodes in (before, after):
            record = nodes.get(uid)
            if record is not None:
                for rule in ("KEY", "OR", "SNAKE"):
                    parent = _parent(record, rule)
                    if parent is not None:
                        parents.add(parent)
    for uid in (*delta.adds, *delta.removes, *delta.replaced):
        for rule in ("KEY", "OR", "SNAKE"):
            old = _parent(before[uid], rule) if uid in before else None
            new = _parent(after[uid], rule) if uid in after else None
            if old != new or uid in delta.adds or uid in delta.removes:
                order.update(parent for parent in (old, new) if parent is not None)
    retained = set(delta.previous_order)
    for rule in ("KEY", "OR", "SNAKE"):
        old_groups, new_groups = {}, {}
        for uid in delta.previous_order:
            parent = _parent(before[uid], rule)
            if parent is not None:
                old_groups.setdefault(parent, []).append(uid)
        for uid in delta.reordered:
            if uid in retained:
                parent = _parent(after[uid], rule)
                if parent is not None:
                    new_groups.setdefault(parent, []).append(uid)
        order.update(parent for parent in old_groups.keys() | new_groups.keys()
                     if old_groups.get(parent, []) != new_groups.get(parent, []))
    return frozenset(order), frozenset(parents)


def value_diff(base_view, view, fields=_VALUE_FIELDS):
    """Seed-only value comparison; callers run it in their joined data worker."""
    before, after = base_view.nodes_by_id, view.nodes_by_id
    adds, replaced = [], []
    for uid, record in after.items():
        old = before.get(uid)
        if old is None:
            adds.append(uid)
        elif any((key in old) != (key in record) or old.get(key) != record.get(key) for key in fields):
            replaced.append(uid)
    delta = _make_delta(base_view, view, tuple(adds), tuple(uid for uid in before if uid not in after), tuple(replaced))
    return _changes(delta, base_view, view)


def installed_facts(view, family):
    """Non-building observation for witnesses and same-view dependency reuse."""
    spec = _FAMILIES[family]
    extra = spec.key_extra() if spec.key_extra else None
    entry = _entry(view)
    with _LOCK:
        return entry.facts.get((family, extra))


def _install(view, family, extra, facts, kind, *, seed=False, augmented_composition=False):
    from .coherence.cache_view import is_unpopulated_view
    entry = _entry(view)
    sentinel = is_unpopulated_view(view)
    with _LOCK:
        previous_base = family.base  # Its weak-entry cleanup stays outside the lock.
        previous_augmented_base = family.augmented_base
        key = (family.name, extra)
        if key in entry.facts:
            return entry.facts[key]
        entry.facts[key] = facts
        family.counters["views_indexed"] += 1
        if kind is not None:
            family.counters[kind] += 1
        if seed:
            family.counters["seeds_installed"] += 1
        if augmented_composition:
            family.counters["augmented_compositions"] += 1
        if entry.augmented and not sentinel:
            family.augmented_base = (view, extra, facts)
        elif not entry.derived and not sentinel:
            family.base = (view, extra, facts)
    return facts


# @beacon[
#   id=cache-index@carry,
#   role=family carry,
#   slice_labels=mci-cache-index,
#   kind=ast,
#   comment=Carries each augmented family from its own augmented lineage. A request-owned hydrated view first prepares its explicit slim augmented base through this same accessor so repeated reads patch note replacements instead of re-adding the archive corpus. Ordinary derived-view precedence and first-complete installation remain unchanged; all computation stays outside bookkeeping locks.,
# ]
def _carry(view, family, extra, deps):
    """Prepare an archive-derived base on demand without retaining full bodies."""
    entry = _entry(view)
    prepare_augmented = None
    with _LOCK:
        base = family.augmented_base if entry.augmented else None
        augmented_composition = entry.augmented and base is None
        if base is None:
            base = family.base
            derived_base = entry.base() if entry.derived and entry.base else None
            if derived_base is not None:
                explicit = _ENTRIES.get(id(derived_base))
                if explicit is not None and explicit.reference() is derived_base:
                    facts = explicit.facts.get((family.name, extra))
                    if facts is not None:
                        base = (derived_base, extra, facts)
                    elif explicit.augmented:
                        prepare_augmented = derived_base
    if prepare_augmented is not None:
        # Hydrated views are request-owned and never advance a strong base.
        # Their slim parent must own this family's augmented lineage even when
        # the handler is its first consumer. Otherwise every request repeats
        # the live-to-archive composition, or builds full-note facts afresh.
        base = (prepare_augmented, extra, index_facts(prepare_augmented, family.name))
    if base is not None:
        base_view, _old_extra, base_facts = base
        changes = identity_order_diff(base_view, view)
        facts = family.patch_facts(base_facts, changes, deps, view, base_view)
        return _install(view, family, extra, facts, "carries", augmented_composition=augmented_composition)
    facts = family.build(view, deps)
    from .coherence.cache_view import is_unpopulated_view
    sentinel = is_unpopulated_view(view)
    with _LOCK:
        unexpected = family.counters["fresh_builds"] > 0 and not sentinel
        if unexpected:
            family.counters["unexpected_fresh_builds"] += 1
    if unexpected:
        log.warning("Unexpected cache-index fresh build family=%s view=%s base=None changes=unknown path=unseeded-lineage",
                    family.name, (view.epoch_number, view.epoch_id, view.adopted_sequence))
    return _install(view, family, extra, facts, "fresh_builds", augmented_composition=augmented_composition)


# @beacon[
#   id=cache-index@index-facts,
#   role=read-facts accessor,
#   slice_labels=mci-cache-index,
#   kind=ast,
#   comment=Returns complete immutable facts for one exact explicit CacheView and family. A miss carries from its base or builds once with no base; reads no ContextVar and performs all CPU work outside bookkeeping locks.,
# ]
def index_facts(view, family):
    """Thread-safe accessor. Workers receive view explicitly from their owner."""
    spec = _FAMILIES[family]
    extra = spec.key_extra() if spec.key_extra else None
    entry = _entry(view)
    with _LOCK:
        present = entry.facts.get((family, extra))
    if present is not None:
        return present
    deps = {name: index_facts(view, name) for name in spec.depends}
    return _carry(view, spec, extra, deps)


# @beacon[
#   id=cache-index@data-worker,
#   role=joined read-data execution owner,
#   slice_labels=mci-cache-index,ra-carto-jobs,
#   kind=ast,
#   comment=The one empty-Context executor submission and exact-future join for read data and Cartographer phases. Keyword operands stay data; an optional loop-only binder registers the actual future before awaiting. Worker failure wins over waiter cancellation and repeated cancellation never abandons work.,
# ]
async def _data_worker(function, *data_args, _on_submit=None, **data_kwargs):
    """Join data work in an empty Context before releasing its owner's boundary.

    The optional binder runs on the submitting loop, never in the worker.
    Cartographer uses it to retain this exact future under its existing policy.
    """
    future = asyncio.get_running_loop().run_in_executor(
        None, contextvars.Context().run, partial(function, *data_args, **data_kwargs),
    )
    if _on_submit is not None:
        _on_submit(future)
    cancelled = None
    while not future.done():
        try:
            await asyncio.shield(future)
        except asyncio.CancelledError as exc:
            cancelled = exc
        except BaseException:
            break
    result = future.result()
    if cancelled is not None:
        raise cancelled
    return result


# @beacon[
#   id=cache-index@index-facts-async,
#   role=async fact preparation,
#   slice_labels=mci-cache-index,ra-carto-jobs,
#   kind=ast,
#   comment=Prepares heavy or archive-view fact misses through the single joined data worker. Hits stay suspension-free; consumers receive the exact view explicitly and moved projections use the same owner rather than borrowing Cartographer policy.,
# ]
async def index_facts_async(view, family):
    """Await heavy misses and every miss on an operation's archive read view.

    Hits never suspend. Live and own-write-overlay light misses stay inline;
    the slim augmented or request-owned hydrated view overrides heavy without
    changing its retention classification.
    Synchronous consumers still follow their owner's awaited preparation, and
    workers receive the explicit view through the Context-free sync accessor.
    """
    present = installed_facts(view, family)
    if present is not None:
        return present
    spec = _FAMILIES[family]
    for dependency in spec.depends:
        await index_facts_async(view, dependency)
    off_loop = spec.heavy
    if not off_loop:
        from .archive_context import current_archive_context

        context = current_archive_context()
        off_loop = (
            context is not None and context.overlay is not None
            and (view is getattr(context, "read_view", None)
                 or view is context.overlay.augmented_view)
        )
    if off_loop:
        return await _data_worker(index_facts, view, family)
    return index_facts(view, family)


def counters_snapshot():
    with _LOCK:
        return {name: dict(family.counters) for name, family in _FAMILIES.items()}


def counters_suffix():
    counts = counters_snapshot()
    return " index[" + "; ".join(name + ":" + ",".join(f"{key}={value}" for key, value in row.items())
                                  for name, row in counts.items()) + "]"


@dataclass(frozen=True)
class _SeedInput:
    """Owned data-worker input, not another published CacheView/builder.

    The owner lends its final payload until this exact worker has joined.
    Kernels only read it. No validation/ownership path or view is duplicated.
    """
    nodes_export: Mapping
    nodes_by_id: Mapping
    ids: tuple


@dataclass(frozen=True)
class _SeedFamily:
    name: str
    build: Any
    patch_facts: Any
    depends: tuple
    base: Any


@dataclass(frozen=True)
class _SeedStage:
    payload: Any  # strong reference; every match is `is`, never id alone
    facts: Mapping
    fresh: frozenset


_PENDING_STAGE: _SeedStage | None = None


def _seed_failure(message):
    try:
        log.exception(message)
    except BaseException:
        pass  # Even a broken log sink cannot fail a seed or publication.


def _capture_seed_families():
    # Families carrying a store generation (archives) are never live-seeded.
    with _LOCK:
        families = tuple(_SeedFamily(spec.name, spec.build, spec.patch_facts, spec.depends, spec.base)
                         for spec in _FAMILIES.values() if spec.key_extra is None)
        fields = tuple(dict.fromkeys((*_VALUE_FIELDS, *(key for spec in _FAMILIES.values() for key in spec.fields))))
    return families, fields


def _seed_data(payload, families, fields):
    """Value diff + the SAME patch_facts callbacks, or fresh where no base exists."""
    nodes = {str(record["id"]): record for record in payload["nodes"]}
    target = _SeedInput(payload, MappingProxyType(nodes), tuple(nodes))
    specs, values, fresh, diffs = {spec.name: spec for spec in families}, {}, set(), {}
    def build(name):
        if name not in values:
            spec = specs[name]
            deps = {dependency: build(dependency) for dependency in spec.depends}
            if spec.base is None:
                values[name] = spec.build(target, deps)
                fresh.add(name)
            else:
                base_view, _extra, base_facts = spec.base
                key = id(base_view)
                if key not in diffs:
                    diffs[key] = value_diff(base_view, target, fields)
                values[name] = spec.patch_facts(base_facts, diffs[key], deps, target, base_view)
        return values[name]
    for spec in families:
        build(spec.name)
    return MappingProxyType(values), frozenset(fresh)


def drop_lineage_seed(payload):
    """O2: release only the exact owner's payload, never another pending stage."""
    global _PENDING_STAGE
    with _LOCK:
        previous_stage = _PENDING_STAGE  # The account-sized payload dies outside the lock.
        if _PENDING_STAGE is not None and _PENDING_STAGE.payload is payload:
            _PENDING_STAGE = None


# @beacon[
#   id=cache-index@prepare-lineage-seed,
#   role=claim-owned seed preparer,
#   slice_labels=mci-cache-index,
#   kind=ast,
#   comment=Captures live-family bases on the loop and joins one empty-Context data worker for the final refresh payload while its epoch claim is still held. Stages one strong payload by identity; failure logs and publishes unseeded and cancellation joins then drops.,
# ]
async def prepare_lineage_seed(payload):
    """Never raises except cancellation; never borrows Cartographer ownership."""
    global _PENDING_STAGE
    try:
        families, fields = _capture_seed_families()
        facts, fresh = await _data_worker(_seed_data, payload, families, fields)
        stage = _SeedStage(payload, facts, fresh)
        with _LOCK:
            previous_stage = _PENDING_STAGE
            _PENDING_STAGE = stage
    except asyncio.CancelledError:
        drop_lineage_seed(payload)
        raise
    except BaseException:
        drop_lineage_seed(payload)
        _seed_failure("Cache-index preparer failed; publication proceeds unseeded")


# @beacon[
#   id=cache-index@install-lineage-seed,
#   role=pre-swap seed install,
#   slice_labels=mci-cache-index,
#   kind=ast,
#   comment=Binds the exact staged payload's complete facts to the pre-merge offer before the publisher mutex and drops the stage. Warm startup snapshots build and patch_facts callbacks then joins a fresh empty-Context worker before serving; retries are idempotent and failure logs without failing publication.,
# ]
def install_lineage_seed(payload, new_view, publication_kind):
    """Install staged facts or join warm build/patch_facts inputs before serving."""
    global _PENDING_STAGE
    try:
        entry = _entry(new_view)
        with _LOCK:
            if entry.lineage_seeded:
                return
            stage = _PENDING_STAGE
            if stage is not None and stage.payload is payload:
                _PENDING_STAGE = None
            else:
                stage = None
        if stage is None:
            if publication_kind is not None:
                return
            from concurrent.futures import ThreadPoolExecutor
            families, fields = _capture_seed_families()
            # Warm start is synchronous before uvicorn binds. It always builds
            # live facts fresh, even if a test has another client in process.
            families = tuple(_SeedFamily(spec.name, spec.build, spec.patch_facts, spec.depends, None) for spec in families)
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="cache-index-warm") as worker:
                facts, fresh = worker.submit(contextvars.Context().run, _seed_data, payload, families, fields).result()
            stage = _SeedStage(payload, facts, fresh)
        for name, facts in stage.facts.items():
            _install(new_view, _FAMILIES[name], None, facts,
                     "fresh_builds" if name in stage.fresh else None, seed=True)
        with _LOCK:
            entry.lineage_seeded = True
    except BaseException:
        drop_lineage_seed(payload)
        _seed_failure("Cache-index install failed; publication proceeds unseeded")


# @beacon[
#   id=cache-index@node-priority-key,
#   role=node_priority_key,
#   slice_labels=ra-workflowy-cache,mci-cache-index,
#   kind=ast,
#   comment=The shared sibling-order key: numeric Workflowy priorities first without lossy conversion; missing null and nonnumeric priorities last. Callers retain stable source order or explicit identity ties and may supply an observed legacy alias as fallback.,
# ]
def node_priority_key(record, *, fallback=None):
    """Order numbers exactly, then unknowns; legacy callers may supply an alias."""
    value = record.get("priority")
    if value is None:
        value = fallback
    return (0, value) if isinstance(value, (int, float)) else (1, 0)


def _sort_children(ids, nodes):
    return tuple(sorted(ids, key=lambda uid: node_priority_key(nodes[uid])))


def _group_source_children(nodes):
    """Raw KEY adjacency, including orphans needed when a parent is added."""
    children = {}
    for uid, record in nodes.items():
        parent = _parent(record)
        if parent is not None:
            children.setdefault(parent, []).append(str(uid))
    return children


def ordered_children_kernel(nodes, *, defer=False):
    """The one whole-map grouping/sort kernel for fresh and private inputs."""
    raw = _group_source_children(nodes)
    sort = _ordered_or_unresolved if defer else _sort_children
    ordered = {parent: sort(ids, nodes) for parent, ids in raw.items() if parent in nodes}
    return raw, ordered


def _ranks(view):
    return FactMap.from_items((uid, rank) for rank, uid in enumerate(_source_ids(view)))


def _patch_ranks(ranks, changes):
    result = ranks
    for uid in changes.removes:
        result = result.discard(uid)
    # A reordered run is placed between its unchanged neighbours. Rational
    # labels express order, not ordinal positions; removals never re-rank.
    pending = changes.reordered
    assigned = set()
    for uid in pending:
        if uid in assigned:
            continue
        previous, _next = pending[uid]
        if previous in pending and previous not in assigned:
            continue
        run, cursor = [], uid
        while cursor in pending and cursor not in assigned:
            run.append(cursor)
            assigned.add(cursor)
            cursor = pending[cursor][1]
        low = result[previous] if previous is not None else None
        high = result[cursor] if cursor is not None else None
        if low is None and high is None:
            labels = range(len(run))
        elif high is None:
            labels = (low + i + 1 for i in range(len(run)))
        elif low is None:
            labels = (high - len(run) + i for i in range(len(run)))
        else:
            step = Fraction(high - low, len(run) + 1)
            labels = (low + step * (i + 1) for i in range(len(run)))
        for changed, label in zip(run, labels):
            result = result.set(changed, label)
    return result


@dataclass(frozen=True)
class TopologyFacts:
    children: FactMap
    raw_children: FactMap
    parents: FactMap
    source_ranks: FactMap
    parent_order: FactMap
    unresolved_parents: FactMap
    ordered: Any = field(init=False, compare=False)

    def __post_init__(self):
        object.__setattr__(self, "ordered", _Children(self))

    def children_for(self, uid):
        return self.children.get(uid, ())

    def owned_children(self):
        return dict(self.ordered.items())


@dataclass(frozen=True, eq=False)
class _Children(Mapping):
    topology: TopologyFacts

    def __len__(self):
        return len(self.topology.children)

    def __iter__(self):
        yield from self.topology.parent_order.values()

    def __getitem__(self, parent):
        value = self.topology.children[parent]
        return self.topology.raw_children[parent] if isinstance(value, Unresolved) else value


def _ordered_or_unresolved(ids, nodes):
    try:
        return _sort_children(ids, nodes)
    except Exception:
        return UNRESOLVED


# @beacon[
#   id=cache-index@build-topology,
#   role=topology fresh build,
#   slice_labels=mci-cache-index,
#   kind=ast,
#   comment=Builds KEY-parent topology with stable PRIORITY tuples raw orphan adjacency parent links source order labels and first-child parent order. A bad comparator defers only that parent cell; no record references retained.,
# ]
def _build_topology(view, deps):
    nodes = view.nodes_by_id
    raw, children = ordered_children_kernel(nodes, defer=True)
    ranks = _ranks(view)
    return TopologyFacts(FactMap.from_items(children.items()),
                         FactMap.from_items((parent, tuple(ids)) for parent, ids in raw.items()),
                         FactMap.from_items((uid, _parent(node)) for uid, node in nodes.items()), ranks,
                         FactMap.from_items(((ranks[raw[parent][0]], parent), parent) for parent in children),
                         FactMap.from_items((parent, True) for parent, value in children.items() if isinstance(value, Unresolved)))


# @beacon[
#   id=cache-index@patch-topology,
#   role=topology patch,
#   slice_labels=mci-cache-index,
#   kind=ast,
#   comment=Patches changed KEY parent neighbourhoods with shared constant-time add/remove membership and persistent maps rather than rescanning ordered change tuples per id. Source order affected sibling sorts orphan adjacency and equal-content no-ops are unchanged.,
# ]
def _patch_topology(base, changes, deps, view, base_view):
    nodes = view.nodes_by_id
    ranks = _patch_ranks(base.source_ranks, changes)
    raw, parents, children, parent_order = base.raw_children, base.parents, base.children, base.parent_order
    unresolved = base.unresolved_parents
    affected, subtract, append = set(changes.adds) | set(changes.removes), {}, {}
    for uid in (*changes.adds, *changes.removes, *changes.replaced):
        old_parent = base.parents.get(uid)
        new_parent = _parent(nodes[uid]) if uid in nodes else None
        moved = uid in changes.added_ids or uid in changes.removed_ids or old_parent != new_parent
        if moved:
            if old_parent is not None:
                subtract.setdefault(old_parent, set()).add(uid)
            if new_parent is not None:
                append.setdefault(new_parent, []).append(uid)
            parents = parents.set(uid, new_parent) if uid in nodes else parents.discard(uid)
            affected.update(parent for parent in (old_parent, new_parent) if parent is not None)
        elif _priority_relevant(changes.replaced[uid][0], changes.replaced[uid][1]):
            if new_parent is not None:
                affected.add(new_parent)
    for uid in changes.reordered:
        parent = parents.get(uid)
        if parent is not None:
            affected.add(parent)
    for parent in affected:
        old_ids = raw.get(parent, ())
        if old_ids and parent in base.children:
            parent_order = parent_order.discard((base.source_ranks[old_ids[0]], parent))
        ids = [uid for uid in old_ids if uid not in subtract.get(parent, ())]
        ids.extend(append.get(parent, ()))
        ids.sort(key=ranks.__getitem__)
        raw = raw.set(parent, tuple(ids)) if ids else raw.discard(parent)
        if ids and parent in nodes:
            value = _ordered_or_unresolved(ids, nodes)
            children = children.set(parent, value)
            unresolved = unresolved.set(parent, True) if isinstance(value, Unresolved) else unresolved.discard(parent)
            parent_order = parent_order.set((ranks[ids[0]], parent), parent)
        else:
            children = children.discard(parent)
            unresolved = unresolved.discard(parent)
    return TopologyFacts(children, raw, parents, ranks, parent_order, unresolved)


def _priority_relevant(old, new):
    return old.get("priority") != new.get("priority") or type(old.get("priority")) is not type(new.get("priority"))


def counts_kernel(nodes):
    """The one direct-child count loop for fresh views and arbitrary maps."""
    counts = {str(uid): 0 for uid in nodes}
    for record in nodes.values():
        parent = _parent(record)
        if parent is not None and parent in counts:
            counts[parent] += 1
    return counts


@dataclass(frozen=True, eq=False)
class CountsFacts(Mapping):
    """Counts and their source-order directory share this family's own labels."""
    values_by_id: FactMap
    order: FactMap
    source_ranks: FactMap

    def __getitem__(self, key):
        return self.values_by_id[key]

    def __len__(self):
        return len(self.values_by_id)

    def __iter__(self):
        yield from self.order.values()

    def copy(self):
        return {uid: self[uid] for uid in self}


# @beacon[
#   id=cache-index@build-counts,
#   role=counts fresh build,
#   slice_labels=mci-cache-index,
#   kind=ast,
#   comment=Runs the single direct-child count kernel for every known id including zero leaves and retains the directory's own source-order labels as immutable data. Completed suppressed and out-of-slice records are included.,
# ]
def _build_counts(view, deps):
    """Start counts and its order directory on the same immutable rank map."""
    values = counts_kernel(view.nodes_by_id)
    ranks = deps[TOPOLOGY].source_ranks
    return CountsFacts(FactMap.from_items(values.items()),
                       FactMap.from_items((ranks[uid], uid) for uid in values), ranks)


# @beacon[
#   id=cache-index@patch-counts,
#   role=counts patch,
#   slice_labels=mci-cache-index,
#   kind=ast,
#   comment=Updates counts only for added removed and touched parent ids using target topology; carries directory keys on this family's own rank history independently of topology demand. No account-sized copy or count rebuild.,
# ]
def _patch_counts(base, changes, deps, view, base_view):
    """Delete with the directory's stored labels; patch only its own rank chain."""
    topology = deps[TOPOLOGY]
    values, order = base.values_by_id, base.order
    ranks = _patch_ranks(base.source_ranks, changes)
    for uid in changes.removes:
        values = values.discard(uid)
        order = order.discard(base.source_ranks[uid])
    for uid in changes.reordered:
        if uid in base.source_ranks:
            order = order.discard(base.source_ranks[uid])
    for uid in changes.reordered:
        order = order.set(ranks[uid], uid)
    for uid in set(changes.adds) | changes.parents_touched:
        if uid in view.nodes_by_id:
            values = values.set(uid, len(topology.raw_children.get(uid, ())))
    return CountsFacts(values, order, ranks)


def _self_bytes(record):
    """Count original archived note bytes, never a resident display stub."""
    name = str(record.get("name") or record.get("nm") or "")
    if "_nexus_archive_elision" in record:
        from .archive_context import archive_note_elision

        elision = archive_note_elision(record)
        if elision is not None:
            return len(name.encode("utf-8")) + elision["note_bytes"]
    note = str(record.get("note") or record.get("no") or "")
    return len(name.encode("utf-8")) + len(note.encode("utf-8"))


def _postorder(roots, children, *, strict=True, scope=None):
    """The single iterative postorder, also used to reproduce scoped failures."""
    complete, active = set(), set()
    for root in roots:
        stack = [(root, False)]
        while stack:
            uid, finishing = stack.pop()
            if finishing:
                complete.add(uid)
                active.remove(uid)
                yield uid
            elif uid in active:
                if strict:
                    raise ValueError(f"Cycle in Dock peek source topology at {uid!r}")
            elif uid not in complete and (scope is None or uid in scope):
                active.add(uid)
                stack.append((uid, True))
                stack.extend((child, False) for child in reversed(children(uid)))


def source_metrics_kernel(nodes, root, direct, ordered, known):
    """Original scoped computation and exception order, with owned results."""
    metrics = {}
    for uid in _postorder((root,), lambda uid: ordered.get(uid, ())):
        if uid in known:
            metrics[uid] = known[uid].copy()
        else:
            own = _self_bytes(nodes[uid])
            kids = ordered.get(uid, ())
            metrics[uid] = dict(child_count=direct[uid],
                                descendant_count=sum(1 + metrics[child]["descendant_count"] for child in kids),
                                self_bytes=own, subtree_bytes=own + sum(metrics[child]["subtree_bytes"] for child in kids))
    return metrics


@dataclass(frozen=True, slots=True)
class SizeCell:
    child_count: int
    self_bytes: Any
    child_descendants: int
    child_bytes: int
    bad_descendants: int
    bad_bytes: int

    @property
    def descendant_count(self):
        return UNRESOLVED if self.bad_descendants else self.child_descendants

    @property
    def subtree_bytes(self):
        return UNRESOLVED if self.bad_bytes or isinstance(self.self_bytes, Unresolved) else self.self_bytes + self.child_bytes

    def metrics(self):
        return dict(child_count=self.child_count, descendant_count=self.descendant_count,
                    self_bytes=self.self_bytes, subtree_bytes=self.subtree_bytes)

    def resolved(self):
        return not self.bad_descendants and not self.bad_bytes and not isinstance(self.self_bytes, Unresolved)


_CYCLIC_CELL = SizeCell(0, UNRESOLVED, 0, 0, 1, 1)


def _contribution(cell):
    descendant, size = cell.descendant_count, cell.subtree_bytes
    return (0 if isinstance(descendant, Unresolved) else 1 + descendant,
            0 if isinstance(size, Unresolved) else size,
            int(isinstance(descendant, Unresolved)), int(isinstance(size, Unresolved)))


def _safe_self(record):
    try:
        return _self_bytes(record)
    except Exception:
        return UNRESOLVED


# @beacon[
#   id=cache-index@build-sizes,
#   role=sizes fresh build,
#   slice_labels=mci-cache-index,
#   kind=ast,
#   comment=Builds whole-view bottom-up semantic UTF-8 totals through the single postorder; cycles and unencodable cells remain explicitly unresolved with independent count and self fields. Stores child aggregate sums for O(depth) delta propagation.,
# ]
def _build_sizes(view, deps):
    topology, counts = deps[TOPOLOGY], deps["counts"]
    cells = {}
    for uid in _postorder(view.nodes_by_id, lambda key: topology.raw_children.get(key, ()), strict=False):
        totals = [0, 0, 0, 0]
        for child in topology.raw_children.get(uid, ()):
            for i, value in enumerate(_contribution(cells.get(child, _CYCLIC_CELL))):
                totals[i] += value
        cells[uid] = SizeCell(counts[uid], _safe_self(view.nodes_by_id[uid]), *totals)
    return FactMap.from_items(cells.items())


def _text_relevant(old, new):
    return any(old.get(key) != new.get(key) for key in ("name", "nm", "note", "no"))


# @beacon[
#   id=cache-index@patch-sizes,
#   role=sizes patch,
#   slice_labels=mci-cache-index,
#   kind=ast,
#   comment=Patches changed self sizes and old/new ancestor paths bottom-up; subtracts old affected-child contributions and adds new ones without walking unaffected siblings. Unresolved contributions propagate independently and recover when bad text or a cycle is repaired.,
# ]
def _patch_sizes(base, changes, deps, view, base_view):
    topology, counts = deps[TOPOLOGY], deps["counts"]
    old_topology = index_facts(base_view, TOPOLOGY)
    dirty = set(changes.adds) | set(changes.removes)
    own_dirty = set(changes.adds)
    for uid, (old, new) in changes.replaced.items():
        if _text_relevant(old, new):
            dirty.add(uid)
            own_dirty.add(uid)
        if _parent(old) != _parent(new):
            dirty.add(uid)
    affected = set(dirty)
    old_edges, new_edges = {}, {}
    for source, edges in ((old_topology, old_edges), (topology, new_edges)):
        walked = set()
        for uid in dirty:
            while uid is not None and uid not in walked:
                walked.add(uid)
                affected.add(uid)
                parent = source.parents.get(uid)
                if parent is not None:
                    edges.setdefault(parent, set()).add(uid)
                uid = parent
    # Every affected child's contribution changes, including the second edge
    # into a shared ancestor path. Record edges after the union of both paths.
    for uid in affected:
        for source, edges in ((old_topology, old_edges), (topology, new_edges)):
            parent = source.parents.get(uid)
            if parent is not None:
                edges.setdefault(parent, set()).add(uid)
    result = base
    computed = {}
    for uid in _postorder((uid for uid in affected if uid in view.nodes_by_id),
                          lambda key: tuple(new_edges.get(key, ())), strict=False, scope=affected):
        old = base.get(uid)
        totals = [old.child_descendants, old.child_bytes, old.bad_descendants, old.bad_bytes] if old else [0, 0, 0, 0]
        for child in old_edges.get(uid, ()) if old else ():
            if child in base:
                for i, value in enumerate(_contribution(base[child])):
                    totals[i] -= value
        for child in new_edges.get(uid, ()) if old else topology.raw_children.get(uid, ()):
            if child in view.nodes_by_id:
                child_cell = computed.get(child, _CYCLIC_CELL if child in affected else base.get(child, _CYCLIC_CELL))
                for i, value in enumerate(_contribution(child_cell)):
                    totals[i] += value
        own = _safe_self(view.nodes_by_id[uid]) if uid in own_dirty or old is None else old.self_bytes
        cell = SizeCell(counts[uid], own, *totals)
        computed[uid] = cell
        result = result.set(uid, cell)
    for uid in changes.removes:
        result = result.discard(uid)
    return result


def _ap_core(record):
    from .client.api_client_nexus import _AP_ID_LEADING_RE, _lstrip_leading_ws_and_emoji
    text = _lstrip_leading_ws_and_emoji(str(record.get("name") or record.get("nm") or ""))
    match = _AP_ID_LEADING_RE.match(text)
    return match.group(1).upper() if match else None


def uuid_groups_kernel(ids):
    """The single UUID collision bucketing kernel, also serving private ids."""
    from .client.api_client_nexus import _is_uuid_shaped_id
    groups = {}
    for raw in ids or ():
        if _is_uuid_shaped_id(raw):
            text = str(raw).strip().replace("-", "")
            groups.setdefault(text[:8], []).append(str(raw))
    return {prefix: tuple(group) for prefix, group in groups.items()}


@dataclass(frozen=True)
class IdentityFacts:
    collisions: FactMap
    prefix_groups: FactMap
    ap_cores: FactMap
    normalized_ids: FactMap
    membership: FactMap
    source_ranks: FactMap
    collision_order: FactMap

    def prefix_ids(self, prefix):
        matches = (uid for _key, ids in self.normalized_ids.between(prefix, prefix + "\U0010ffff") for uid in ids)
        return tuple(sorted(matches, key=self.source_ranks.__getitem__))

    def owned_collisions(self):
        return {prefix: list(self.collisions[prefix]) for _rank, prefix in self.collision_order.items()}


# @beacon[
#   id=cache-index@build-identity,
#   role=identity fresh build,
#   slice_labels=mci-cache-index,
#   kind=ast,
#   comment=Builds the one UUID collision kernel plus AP-core postings normalized sorted prefix directory and live membership. Original case source order and I0 prefix-grace grammar are preserved; no source record references.,
# ]
def _build_identity(view, deps):
    nodes = view.nodes_by_id
    groups = uuid_groups_kernel(nodes)
    ranks = _ranks(view)
    ap, directory = {}, {}
    for uid, record in nodes.items():
        core = _ap_core(record)
        if core:
            ap.setdefault(core, []).append(uid)
        directory.setdefault(uid.replace("-", ""), []).append(uid)
    collisions = {prefix: ids for prefix, ids in groups.items() if len(ids) > 1}
    return IdentityFacts(FactMap.from_items(collisions.items()), FactMap.from_items(groups.items()),
                         FactMap.from_items((core, tuple(ids)) for core, ids in ap.items()),
                         FactMap.from_items((key, tuple(ids)) for key, ids in directory.items()),
                         FactMap.from_items((uid, True) for uid in nodes), ranks,
                         FactMap.from_items(((ranks[ids[0]], prefix), prefix) for prefix, ids in collisions.items()))


def _posting_patch(mapping, removed, added, ranks):
    for key in removed.keys() | added.keys():
        ids = [uid for uid in mapping.get(key, ()) if uid not in removed.get(key, ())]
        ids.extend(added.get(key, ()))
        ids.sort(key=ranks.__getitem__)
        mapping = mapping.set(key, tuple(ids)) if ids else mapping.discard(key)
    return mapping


# @beacon[
#   id=cache-index@patch-identity,
#   role=identity patch,
#   slice_labels=mci-cache-index,
#   kind=ast,
#   comment=Patches only changed membership prefix buckets AP cores and reordered postings with persistent directories. Collision output retains first-source-occurrence order; unrelated note and priority changes parse no identity text.,
# ]
def _patch_identity(base, changes, deps, view, base_view):
    from .client.api_client_nexus import _is_uuid_shaped_id
    ranks = _patch_ranks(base.source_ranks, changes)
    membership, collisions, collision_order = base.membership, base.collisions, base.collision_order
    removed_groups, added_groups, removed_ap, added_ap, removed_ids, added_ids = {}, {}, {}, {}, {}, {}
    changed = set(changes.adds) | set(changes.removes) | set(changes.reordered)
    changed.update(uid for uid, (old, new) in changes.replaced.items()
                   if any(old.get(key) != new.get(key) for key in ("name", "nm")))
    for uid in changed:
        for source, group_changes, ap_changes, id_changes in ((base_view, removed_groups, removed_ap, removed_ids),
                                                              (view, added_groups, added_ap, added_ids)):
            if uid in source.nodes_by_id:
                if _is_uuid_shaped_id(uid):
                    group_changes.setdefault(uid.strip().replace("-", "")[:8], set()).add(uid)
                core = _ap_core(source.nodes_by_id[uid])
                if core:
                    ap_changes.setdefault(core, set()).add(uid)
                id_changes.setdefault(uid.replace("-", ""), set()).add(uid)
    groups = _posting_patch(base.prefix_groups, removed_groups, added_groups, ranks)
    ap = _posting_patch(base.ap_cores, removed_ap, added_ap, ranks)
    directory = _posting_patch(base.normalized_ids, removed_ids, added_ids, ranks)
    for uid in changes.removes:
        membership = membership.discard(uid)
    for uid in changes.adds:
        membership = membership.set(uid, True)
    for prefix in removed_groups.keys() | added_groups.keys():
        previous = base.collisions.get(prefix)
        if previous:
            collision_order = collision_order.discard((base.source_ranks[previous[0]], prefix))
        ids = groups.get(prefix, ())
        if len(ids) > 1:
            collisions = collisions.set(prefix, ids)
            collision_order = collision_order.set((ranks[ids[0]], prefix), prefix)
        else:
            collisions = collisions.discard(prefix)
    return IdentityFacts(collisions, groups, ap, directory, membership, ranks, collision_order)


# The real-snapshot reordering replacement exceeds B1 for these directories;
# their async callers await the same carry in a data worker. Small ordinary
# patches remain change-sized; the flag is scheduling, never a product cap.
register_family(TOPOLOGY, build=_build_topology, patch=_patch_topology, heavy=True)
register_family("counts", build=_build_counts, patch=_patch_counts, depends=(TOPOLOGY,), heavy=True)
register_family("sizes", build=_build_sizes, patch=_patch_sizes, depends=(TOPOLOGY, "counts"))
register_family("identity", build=_build_identity, patch=_patch_identity, heavy=True)
