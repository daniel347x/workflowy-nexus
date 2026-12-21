"""Pure source-child metadata for safe structural inventories.

Counts come from a caller-owned operation snapshot, NEVER a projected render
forest: a filtered/collapsed parent can still have children. No I/O or cache
mutation. Completed, suppressed and out-of-slice children all count.
"""
from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from .cache_index import counts_kernel, index_facts, pinned_view


# @beacon[
#   id=node-children@count-index,
#   slice_labels=nexus--mcp-api,nexus--md-preview,glimpse-render,
#   kind=ast,
#   comment=One direct-child count authority returns owned counts only for requested node_ids; omitted scope explicitly requests the legacy full map. Pinned views query carried facts and explicit worker views need no Context proof; private maps share the pure kernel. Completed suppressed and out-of-slice children count; absent is unknown and a known leaf zero.,
# ]
def build_direct_child_counts(
    nodes_by_id: Mapping[str, Mapping[str, Any]], *, node_ids=None, view=...,
) -> dict[str, int]:
    """Owned source counts for selected ids, or the explicitly unscoped map.

    Workers pass their loop-captured view (None for caller-private data);
    the omitted operand retains the ordinary loop-side identity proof.
    """
    view = pinned_view(nodes_by_id) if view is ... else view
    counts = index_facts(view, "counts") if view is not None else counts_kernel(nodes_by_id)
    if node_ids is None:
        return counts.copy() if view is not None else counts
    return {uid: counts[uid] for uid in dict.fromkeys(node_ids) if uid in counts}


# @beacon[
#   id=node-children@target-count,
#   role=direct_child_count,
#   slice_labels=mci-cache-index,node-ops,
#   kind=ast,
#   comment=Queries the carried direct-child count of one target with an explicit worker view or the ordinary loop proof. Absent stays unknown and a known leaf zero; private maps share the pure count kernel and no account-sized owned answer is built.,
# ]
def direct_child_count(
    nodes_by_id: Mapping[str, Mapping[str, Any]], node_id: str, *, view=...,
) -> int | None:
    """Return one target's source count using the explicitly handed worker view."""
    view = pinned_view(nodes_by_id) if view is ... else view
    counts = index_facts(view, "counts") if view is not None else counts_kernel(nodes_by_id)
    return counts.get(node_id)


# @beacon[
#   id=auto-beacon@format_child_count_suffix-1m3v,
#   role=format_child_count_suffix,
#   slice_labels=glimpse-render,
#   kind=ast,
# ]
def format_child_count_suffix(node_id: str, counts: Mapping[str, int] | None) -> str:
    """▸N is total direct children; ▸? is unknown, never silently zero.

    UUID-less synthetic display headings are not actual nodes and get no
    count. Absence of a cache operand remains explicit on ad-hoc DOM renders.
    """
    if not node_id:
        return ""
    count = counts.get(node_id) if counts is not None else None
    return f" ▸{count}" if count is not None else " ▸?"
