"""Read-only source metrics for Dock peek (not rendering policy).

Input is the caller's already-pinned canonical map. Output contains only
owned ID lists and scalar metrics, never mutable source-node references.
"""
from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from .cache_index import (TOPOLOGY, Unresolved, index_facts, pinned_view,
                          ordered_children_kernel, _sort_children, source_metrics_kernel, _postorder)
from .node_child_counts import build_direct_child_counts


DOCK_CHILD_TOPOLOGY = "topology:KEY_TEXT:RAW"


def _dock_child_parent(node):
    return str(node.get("parent_id") if "parent_id" in node else node.get("parentId"))


# @beacon[
#   id=dock-peek@child-dock-kernel,
#   role=_dock_child_kernel,
#   slice_labels=mci-cache-index,nexus--anchors,
#   kind=ast,
#   comment=The description reader's exact KEY-to-text RAW child buckets: present parent_id masks parentId even when falsy and str(None) remains a literal parent key. The one fresh/private kernel; no source records retained in facts.,
# ]
def _dock_child_kernel(nodes_by_id):
    """Keep the description count's original parent expression verbatim."""
    children = {}
    for uid, node in nodes_by_id.items():
        children.setdefault(_dock_child_parent(node), []).append(uid)
    return {parent: tuple(ids) for parent, ids in children.items()}


def _build_dock_child_topology(view, deps):
    from .cache_index import FactMap
    return FactMap.from_items(_dock_child_kernel(view.nodes_by_id).items())


# @beacon[
#   id=dock-peek@carry-child-docks,
#   role=_carry_dock_child_topology,
#   slice_labels=mci-cache-index,nexus--anchors,
#   kind=ast,
#   comment=Carries the description reader KEY-to-text RAW buckets with constant-time add/remove membership and unchanged parent expressions and source ranks. Only affected buckets are copied; text priority completion and suppression do not alter membership.,
# ]
def _carry_dock_child_topology(base, changes, deps, view, base_view):
    """Patch this reader's own membership, never canonicalize it onto KEY."""
    ranks = deps[TOPOLOGY].source_ranks
    removed, added, affected = {}, {}, set()
    for uid in (*changes.adds, *changes.removes, *changes.replaced):
        old = base_view.nodes_by_id.get(uid)
        new = view.nodes_by_id.get(uid)
        old_parent = _dock_child_parent(old) if old is not None else None
        new_parent = _dock_child_parent(new) if new is not None else None
        if uid not in changes.added_ids and uid not in changes.removed_ids and old_parent == new_parent:
            continue
        if old_parent is not None:
            removed.setdefault(old_parent, set()).add(uid)
            affected.add(old_parent)
        if new_parent is not None:
            added.setdefault(new_parent, []).append(uid)
            affected.add(new_parent)
    for uid in changes.reordered:
        affected.add(_dock_child_parent(view.nodes_by_id[uid]))
    result = base
    for parent in affected:
        ids = [uid for uid in base.get(parent, ()) if uid not in removed.get(parent, ())]
        ids.extend(added.get(parent, ()))
        ids.sort(key=ranks.__getitem__)
        result = result.set(parent, tuple(ids)) if ids else result.discard(parent)
    return result


from .cache_index import register_family as _register_index_family

_register_index_family(
    DOCK_CHILD_TOPOLOGY, build=_build_dock_child_topology, patch=_carry_dock_child_topology,
    depends=(TOPOLOGY,), heavy=True, fields=("parent_id", "parentId"),
)


# @beacon[
#   id=dock-peek@description-children,
#   role=description_child_ids,
#   slice_labels=mci-cache-index,nexus--anchors,
#   kind=ast,
#   comment=Queries only one Dock description's child ids with its exact parent-key expression and no priority sort. The immutable index supplies pinned views; private maps share the reader's pure kernel.,
# ]
def description_child_ids(nodes_by_id, parent_id):
    """One parent's candidates for the description's direct child-Dock count."""
    view = pinned_view(nodes_by_id)
    children = index_facts(view, DOCK_CHILD_TOPOLOGY) if view is not None else _dock_child_kernel(nodes_by_id)
    return children.get(parent_id, ())


# @beacon[
#   id=dock-peek@source-index,
#   slice_labels=nexus--mcp-api,nexus--anchors,
#   kind=ast,
#   comment=Scoped source index returns owned children and postorder metrics only under the requested root from carried topology counts and sizes. An explicit worker view avoids a Context proof; private maps share the pure kernels. Completed suppressed and behind-Dock totals and requested-root failure replay are unchanged.,
# ]
def build_dock_peek_index(
    nodes_by_id: Mapping[str, Mapping[str, Any]], root_id: str,
    *, view=...,
) -> tuple[dict[str, tuple[str, ...]], dict[str, dict[str, int]]]:
    """Return owned topology and metrics for the requested subtree only.

    Source sizes include complete semantic name and note fields, including
    tags and mapped metadata. No separator, JSON framing or generated markup
    is added. A malformed reachable cycle fails loudly, never hangs or emits
    plausible but false counts. Unrelated bad cells are not consumed. The
    topology owner also serves callers that consume no size metrics.
    """
    if root_id not in nodes_by_id:
        raise ValueError(f"Dock peek metrics root {root_id!r} is absent from the snapshot")
    view = pinned_view(nodes_by_id) if view is ... else view
    if view is not None:
        topology = index_facts(view, TOPOLOGY)
        ordered = topology.ordered
        direct = index_facts(view, "counts")
    else:
        ordered = _build_ordered_children(nodes_by_id)
        direct = build_direct_child_counts(nodes_by_id, view=None)
    metrics = _aggregate_source_metrics(nodes_by_id, root_id, direct, ordered, {}, view=view)
    # Only the parents in this answer are owned. Restore the old first-child
    # source order without iterating the account's parent directory.
    parents = [uid for uid in metrics if uid in ordered]
    if view is not None:
        parents.sort(key=lambda uid: topology.source_ranks[topology.raw_children[uid][0]])
    else:
        selected = set(parents)
        parents = [uid for uid in ordered if uid in selected]
    return {uid: tuple(ordered[uid]) for uid in parents}, metrics


# @beacon[
#   id=dock-peek@children-for-parent,
#   role=children_for_parent,
#   slice_labels=mci-cache-index,nexus--anchors,
#   kind=ast,
#   comment=Queries one parent's KEY PRIORITY child tuple; a deferred comparator is replayed only for that parent. Private maps retain the single pure topology kernel.,
# ]
def children_for_parent(nodes_by_id, parent_id):
    """Return one parent's immutable child ids, never an owned account map."""
    view = pinned_view(nodes_by_id)
    if view is None:
        return _build_ordered_children(nodes_by_id).get(parent_id, ())
    topology = index_facts(view, TOPOLOGY)
    children = topology.children_for(parent_id)
    if isinstance(children, Unresolved):
        return _sort_children(topology.raw_children[parent_id], nodes_by_id)
    return children


# @beacon[
#   id=dock-peek@metrics-for-ids,
#   role=build_source_metrics_for_ids,
#   slice_labels=mci-cache-index,glimpse-render,nexus--anchors,
#   kind=ast,
#   comment=Returns owned four-field source metrics for exactly the requested ids. Explicit worker views query facts without a Context proof; known cells cost scalar lookups and unresolved cells replay the existing kernel from the requested id. Private maps use the same pure scoped aggregator.,
# ]
def build_source_metrics_for_ids(nodes_by_id, node_ids, *, view=...):
    """Size exactly these ids; absent ids remain unknown, not zero."""
    metrics = {}
    view = pinned_view(nodes_by_id) if view is ... else view
    if view is None:
        for uid in node_ids:
            if uid in nodes_by_id and uid not in metrics:
                metrics[uid] = build_dock_peek_index(nodes_by_id, uid, view=None)[1][uid]
        return metrics
    facts = index_facts(view, "sizes")
    for uid in node_ids:
        if uid not in facts or uid in metrics:
            continue
        cell = facts[uid]
        if not cell.resolved():
            # CI-DEFER: preserve today's scoped traversal and exact error.
            return_metrics = _aggregate_source_metrics(
                nodes_by_id, uid, index_facts(view, "counts"),
                index_facts(view, TOPOLOGY).ordered, {}, view=view,
            )
            metrics[uid] = return_metrics[uid]
        else:
            metrics[uid] = cell.metrics()
    return metrics


def _build_ordered_children(nodes_by_id):
    """Private-map topology only; pinned readers query individual buckets.

    A deferred pinned comparator is replayed by children_for_parent for that
    requested parent, never by rebuilding the account's whole topology.
    """
    return ordered_children_kernel(nodes_by_id)[1]


def _aggregate_source_metrics(nodes_by_id, root_id, direct, ordered, known, *, view=...):
    """Read scoped cells, with an explicit worker view or a loop-side proof."""
    view = pinned_view(nodes_by_id) if view is ... else view
    if view is not None:
        facts = index_facts(view, "sizes")
        topology = index_facts(view, TOPOLOGY)
        metrics = {}
        def replay():
            # Sorting this requested subtree precedes its postorder, just as
            # in the original kernel (including a bad priority on a cycle).
            scoped = {}
            stack, seen = [root_id], set()
            while stack:
                key = stack.pop()
                if key in seen:
                    continue
                seen.add(key)
                scoped[key] = _sort_children(topology.raw_children.get(key, ()), nodes_by_id)
                stack.extend(reversed(scoped[key]))
            return source_metrics_kernel(nodes_by_id, root_id, direct, scoped, {})
        if not facts[root_id].resolved():
            return replay()
        for uid in _postorder((root_id,), lambda key: ordered.get(key, ())):
            cell = facts[uid]
            if not cell.resolved() or isinstance(topology.children_for(uid), Unresolved):
                return replay()
            metrics[uid] = cell.metrics()
        return metrics
    return source_metrics_kernel(nodes_by_id, root_id, direct, ordered, known)


# @beacon[
#   id=dock-peek@render-forest-node-ids,
#   role=render_forest_node_ids,
#   slice_labels=mci-cache-index,glimpse-render,
#   kind=ast,
#   comment=Returns owned unique ids in document order from the supplied render forest only. It never reads the source account; modal and DOM producers use this canonical row scope for their carried heading facts.,
# ]
def render_forest_node_ids(forest):
    """The requested heading-fact scope, never an enumeration of cache ids."""
    ids, seen = [], set()
    pending = [node for node in reversed(forest or ()) if isinstance(node, dict)]
    while pending:
        node = pending.pop()
        uid = str(node.get("id") or node.get("uuid") or "")
        if uid and uid not in seen:
            seen.add(uid)
            ids.append(uid)
        children = node.get("children")
        if isinstance(children, list):
            pending.extend(child for child in reversed(children) if isinstance(child, dict))
    return tuple(ids)


# @beacon[
#   id=dock-peek@render-source-metrics,
#   role=ƒ build_render_source_metrics(nodes_by_id, root_ids),
#   slice_labels=glimpse-render,nexus--mcp-api,nexus--anchors,
#   kind=ast,
#   comment=THE render-side source-metrics index ([ap:UH0UOU]): the SAME
#   build_dock_peek_index bottom-up aggregator, merged over every top-level
#   root of one render, so rendered headings carry dock.peek's four-field
#   vocabulary (▸children · desc · self · tree) from the ONE metrics engine
#   -- counts and byte totals cover the FULL pinned-cache subtree
#   (completed/suppressed descendants included), never the filtered render
#   forest, exactly dock.peek's semantics. Roots absent from the map are
#   skipped (DOM-capture fail-soft); ids missing from the result stay
#   unknown (the composer prints explicit '?' fields, never silent zeros).
#   Requested node_ids restrict the owned answer to displayed ids, with KEY
#   ancestry preserving each root's old membership and failure scope; omitted
#   node_ids explicitly requests the roots' complete subtrees. Private maps
#   keep their pure computation. An explicit worker view is threaded through
#   every metric query without proving identity from a copied Context.
#   Consumed via RenderPolicy.source_metrics at the composer's ONE
#   heading-metadata emitter. Pure; no I/O.,
# ]
def build_render_source_metrics(
    nodes_by_id: Mapping[str, Mapping[str, Any]] | None,
    root_ids: Any,
    *,
    node_ids: Any = None,
    view=...,
) -> dict[str, dict[str, int]]:
    """Query root-scoped source cells for a render or ancestor path.

    ``node_ids`` selects only facts consumed by a render or ancestor path.
    A selected id outside the roots' KEY topology stays absent (unknown).
    Each root still replays its old failure before consuming descendant cells.
    """
    metrics: dict[str, dict[str, int]] = {}
    if not nodes_by_id:
        return metrics
    selected = tuple(dict.fromkeys(node_ids)) if node_ids is not None else None
    view = pinned_view(nodes_by_id) if view is ... else view
    topology = index_facts(view, TOPOLOGY) if view is not None and selected is not None else None
    for root_id in root_ids or ():
        root_key = str(root_id or "")
        if not root_key or root_key in metrics or root_key not in nodes_by_id:
            continue
        if selected is not None and view is not None:
            # First demand the root even if it is not displayed: its unresolved
            # total has exactly the old subtree failure scope.
            build_source_metrics_for_ids(nodes_by_id, (root_key,), view=view)
            membership = {root_key: True}
            def under_root(uid):
                path, seen = [], set()
                current = uid
                while current is not None and current not in membership and current in topology.parents and current not in seen:
                    seen.add(current)
                    path.append(current)
                    current = topology.parents[current]
                included = membership.get(current, False)
                membership.update((key, included) for key in path)
                return included
            root_metrics = build_source_metrics_for_ids(
                nodes_by_id, (uid for uid in selected if under_root(uid)), view=view,
            )
        else:
            _ordered, root_metrics = build_dock_peek_index(nodes_by_id, root_key, view=view)
            if selected is not None:
                root_metrics = {uid: root_metrics[uid] for uid in selected if uid in root_metrics}
        metrics.update(root_metrics)
    return metrics


DOCK_PEEK_RECENCY_BASES = ("created", "modified")
DOCK_PEEK_SORT_KEYS = ("none",) + DOCK_PEEK_RECENCY_BASES
DOCK_PEEK_SORT_DIRECTIONS = ("asc", "desc")


# @beacon[
#   id=auto-beacon@node_timestamp-12vz,
#   role=node_timestamp,
#   slice_labels=nexus--anchors,
#   kind=ast,
# ]
def node_timestamp(node: Mapping[str, Any], basis: str) -> int | None:
    """Return the node's OWN ``createdAt`` / ``modifiedAt`` as int seconds, else None.

    The peek recency basis is the ITEM's own timestamp (a task was created /
    a task was touched), deliberately NOT GLIMPSE's branch-max ``modified``
    rule: peek is a flat inventory of items, and ``anchor.point.touch`` (a
    later unit) advances exactly this field. Cache aliases (``created`` /
    ``modified``) are honoured; a missing or non-integer value is None so the
    caller can sink it last exactly like ``branch_timestamp_key`` does.
    """
    if basis == "created":
        keys = ("createdAt", "created")
    elif basis == "modified":
        keys = ("modifiedAt", "modified")
    else:
        raise ValueError(f"unknown timestamp basis {basis!r}")
    for key in keys:
        value = node.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            return value
        if isinstance(value, float) and value.is_integer():
            return int(value)
    return None


# @beacon[
#   id=dock-peek@recency-selection,
#   slice_labels=nexus--mcp-api,nexus--anchors,
#   kind=ast,
#   comment=Pure Dock-peek recency policy shared by compact AND detail='full' so both select identical items: recent=N keeps the N newest walked rows on the ITEM's own created_at/modified_at (recent_by, default modified; ancestors are never injected or counted), then the whole result is ordered by sort_by/sort_direction (recent implies sort_by=recent_by unless overridden; ascending is the default direction EVERYWHERE -- desc is an explicit sort_direction opt-in, SSVIC9; 'none' keeps document order). THE completed filter for dock.peek lives HERE and nowhere else: rows already flagged completed are excluded from the candidate pool by default on EVERY path -- recency views (recent=N or a timestamp sort_by) AND the plain document-order inventory -- unless include_completed=true opts back in (U6/J11: the inventory no longer lists ✓ rows by default). Peek's walk marks completed via the shared _node_is_completed predicate; this policy only consumes the row flag. Missing timestamps sink last under either direction; ties keep document order. Returns owned row copies plus a selection/sort description (selection carries completed_excluded) for the header and JSON.,
# ]
def apply_dock_peek_recency(
    rows: list[dict[str, Any]],
    *,
    recent: int | None,
    recent_by: str | None,
    sort_by: str | None,
    sort_direction: str | None,
    include_completed: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    """Select the most-recent N rows and/or order the inventory by timestamp.

    ``rows`` are the walked peek rows in document order, each carrying
    ``created_at`` / ``modified_at`` (int seconds or None) and the walk's
    ``completed`` flag. Completed rows leave the candidate pool by default
    on EVERY path -- the plain document-order inventory as well as recency
    views (they never consume ``recent`` slots, never appear in a timestamp
    sort, and no longer appear in the inventory) -- unless
    ``include_completed`` lists them again with their ✓ marker. Rationale:
    completing a to-do modifies it, so a cleanup pass would otherwise
    dominate the current-attention view with ✓ rows, and an inventory that
    lists them hides what is actually left to do. Validation of the raw
    knobs is the caller's; this helper trusts already-normalized values.

    Returns ``(rows, selection, sort)`` where ``selection`` is
    ``{recent, recent_by, candidates, selected, completed_excluded}``
    (``candidates`` = the eligible pool the selection was taken from) and
    ``sort`` is ``{by, direction}`` (``by='none'`` = document order).
    """
    basis = recent_by or "modified"
    effective_sort = sort_by
    effective_direction = sort_direction
    if recent is not None and effective_sort is None:
        effective_sort = basis
    if effective_sort is None:
        effective_sort = "none"
    if effective_direction is None:
        # SSVIC9: ascending is the default EVERYWHERE. recent=N still
        # SELECTS the N newest but never flips the presentation; a bare
        # sort_by and document order ('none') report asc too. Descending
        # stays an explicit sort_direction='desc' opt-in.
        effective_direction = "asc"

    # CF-MST-016 + U6/J11: the ONE completed filter for dock.peek, every
    # view. Completed rows leave the candidate pool by default on the
    # recency selection, a timestamp sort, AND the plain document-order
    # inventory alike; include_completed=true is the escape hatch.
    if not include_completed:
        pool = [row for row in rows if not row.get("completed")]
        completed_excluded = len(rows) - len(pool)
    else:
        pool = rows
        completed_excluded = 0
    candidates = len(pool)

    def _key(field: str, direction: str):
        def key(item: tuple[int, dict[str, Any]]) -> tuple[int, int, int]:
            index, row = item
            value = row.get(field)
            if not isinstance(value, int):
                # Unknown timestamps are never 'newest' or 'oldest': sink last.
                return (1, 0, index)
            return (0, -value if direction == "desc" else value, index)
        return key

    indexed = list(enumerate(pool))
    if recent is not None:
        newest_first = sorted(indexed, key=_key(f"{basis}_at", "desc"))
        keep = {index for index, _row in newest_first[: int(recent)]}
        indexed = [item for item in indexed if item[0] in keep]
    if effective_sort in DOCK_PEEK_RECENCY_BASES:
        indexed = sorted(indexed, key=_key(f"{effective_sort}_at", effective_direction))
    selected = [dict(row) for _index, row in indexed]
    selection = {
        "recent": int(recent) if recent is not None else None,
        "recent_by": basis if recent is not None else None,
        "candidates": candidates,
        "selected": len(selected),
        "completed_excluded": completed_excluded,
    }
    sort = {"by": effective_sort, "direction": effective_direction}
    return selected, selection, sort


# @beacon[
#   id=auto-beacon@describe_dock_peek_selection-mxt4,
#   role=describe_dock_peek_selection,
#   slice_labels=nexus--anchors,
#   kind=ast,
# ]
def describe_dock_peek_selection(
    selection: Mapping[str, Any], sort: Mapping[str, Any], *, recursive: bool,
) -> str:
    """One header phrase naming the selection and order (compact text).

    The plain document-order path has no selection/order to name: the
    phrase is empty unless completed rows were excluded, in which case it
    is exactly `` · N completed hidden`` so the inventory is never
    silently shorter.
    """
    direction_word = "newest first" if sort.get("direction") == "desc" else "oldest first"
    hidden = int(selection.get("completed_excluded") or 0)
    hidden_note = f" · {hidden} completed hidden" if hidden > 0 else ""
    if selection.get("recent") is not None:
        pool = "descendants" if recursive else "children"
        phrase = (
            f"{selection.get('selected')} most recent by {selection.get('recent_by')} "
            f"of {selection.get('candidates')} {pool}"
        )
        if sort.get("by") == "none":
            phrase += ", in document order"
        elif sort.get("by") != selection.get("recent_by"):
            phrase += f", sorted by {sort.get('by')} ({direction_word})"
        else:
            phrase += f" ({direction_word})"
        return phrase + hidden_note
    if sort.get("by") in DOCK_PEEK_RECENCY_BASES:
        return f"sorted by {sort.get('by')} ({direction_word})" + hidden_note
    # Document order: no selection/order phrase, but the hidden-completed
    # count still surfaces ("" when nothing was excluded).
    return hidden_note


# @beacon[
#   id=auto-beacon@describe_dock_peek_recency_rule-4e,
#   role=describe_dock_peek_recency_rule,
#   slice_labels=nexus--anchors,
#   kind=ast,
#   comment=[ap:TVIIBN] 4e the ONE peek-side recency-rule line: under recent=N the
#   compact peek renders this explicit sentence on its own line right below the
#   header (beside describe_dock_peek_selection's selection phrase, same
#   vocabulary) naming what was selected and teaching the 4d(a) rule --
#   sort_direction only orders these rows, it never changes which rows were
#   chosen. The RENDER-verb twin (since_applied/render_scope wording) is
#   server.py's _recency_header_sentence inside _shape_glimpse_family_return;
#   two data shapes, one rule, each surface one composer. Pure.
# ]
def describe_dock_peek_recency_rule(
    selection: Mapping[str, Any], sort: Mapping[str, Any],
) -> str:
    """One explicit rule line under the peek header when ``recent=N`` is active.

    Dan's ask ([ap:TVIIBN] item 4): beside the existing selection phrase, say
    plainly that ``sort_direction`` only orders the selected rows (asc = oldest
    first) and never changes which rows were chosen. Reads the policy's
    ``selection`` dict (``selected`` / ``recent_by``) and ``sort`` dict only.
    """
    selected = selection.get("selected")
    basis = selection.get("recent_by")
    direction_word = (
        "desc = newest first" if sort.get("direction") == "desc" else "asc = oldest first"
    )
    return (
        f"Recency selection: the {selected} newest by {basis}; "
        f"sort_direction only orders these {selected} ({direction_word}); "
        "it never changes which rows were chosen."
    )


def _content_size(value: int | None) -> str:
    if value is None:
        return "?"
    if value < 1024:
        return f"{value}B"
    size = float(value)
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        size /= 1024
        if size < 1024 or unit == "TiB":
            return f"{size:.1f}{unit}"
    raise AssertionError("unreachable size unit")


# @beacon[
#   id=auto-beacon@format_dock_peek_metrics-ci81,
#   role=format_dock_peek_metrics,
#   slice_labels=nexus--anchors,
#   kind=ast,
# ]
def format_dock_peek_metrics(metrics: Mapping[str, int] | None) -> str:
    """The same four-field suffix for peek rows and the Dock header."""
    values = metrics or {}
    children = values.get("child_count")
    descendants = values.get("descendant_count")
    return (
        f" ▸{children if children is not None else '?'}"
        f" · desc:{descendants if descendants is not None else '?'}"
        f" · self:{_content_size(values.get('self_bytes'))}"
        f" · tree:{_content_size(values.get('subtree_bytes'))}"
    )
