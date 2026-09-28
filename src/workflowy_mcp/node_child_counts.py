"""Pure source-child metadata for safe structural inventories.

Counts come from a caller-owned operation snapshot, NEVER a projected render
forest: a filtered/collapsed parent can still have children. No I/O or cache
mutation. Completed, suppressed and out-of-slice children all count.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any


# @beacon[
#   id=node-children@count-index,
#   slice_labels=nexus--mcp-api,nexus--md-preview,nexus--architecture,glimpse-render,
#   kind=ast,
#   comment=ONE pure direct-child count index over the caller's full pinned cache map. Includes completed/suppressed/out-of-slice children; known leaf is zero, absent node is unknown. Shared by headings-only presentation, Dock peek and complete/uncomplete acknowledgements. Never counts the filtered render forest or mutates cache data.,
# ]
def build_direct_child_counts(nodes_by_id: Mapping[str, Mapping[str, Any]]) -> dict[str, int]:
    """Own the derived index; no node dictionaries are retained or changed."""
    counts = {str(node_id): 0 for node_id in nodes_by_id}
    for node in nodes_by_id.values():
        parent = node.get("parent_id") if "parent_id" in node else node.get("parentId")
        if parent is not None and str(parent) in counts:
            counts[str(parent)] += 1
    return counts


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
