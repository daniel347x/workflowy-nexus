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
#   comment=ONE direct-child count authority: pinned views read carried immutable counts and return today's owned full copy; private maps use the same pure kernel. Includes completed suppressed and out-of-slice children; known leaf is zero and absent node unknown. Never counts a filtered forest or mutates cache data.,
# ]
def build_direct_child_counts(nodes_by_id: Mapping[str, Mapping[str, Any]]) -> dict[str, int]:
    """Return today's owned count map from carried facts or the pure kernel."""
    view = pinned_view(nodes_by_id)
    return index_facts(view, "counts").copy() if view is not None else counts_kernel(nodes_by_id)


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
