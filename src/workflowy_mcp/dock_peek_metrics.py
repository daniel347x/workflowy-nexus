"""Read-only, operation-local metrics for Dock peek (not rendering policy).

Input is the caller's already-pinned canonical map. Output contains only
owned ID lists and scalar metrics, never mutable source-node references.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .node_child_counts import build_direct_child_counts


# @beacon[
#   id=dock-peek@source-index,
#   slice_labels=nexus--mcp-api,nexus--architecture,nexus--note-sessions,
#   kind=ast,
#   comment=Pure Dock-peek source index: existing direct-child authority plus priority-ordered ID lists and iterative bottom-up descendant/title+note UTF-8 byte totals beneath one root. Totals include completed/suppressed nodes and content behind nested Dock signposts; display traversal owns Dock boundaries separately. No source aliases in output, cache publication, live reads, or renderer changes.
# ]
def build_dock_peek_index(
    nodes_by_id: Mapping[str, Mapping[str, Any]], root_id: str,
) -> tuple[dict[str, tuple[str, ...]], dict[str, dict[str, int]]]:
    """Build topology once; aggregate each scoped node once, without recursion.

    Source sizes include complete semantic name and note fields, including
    tags and mapped metadata. No separator, JSON framing or generated markup
    is added. A malformed reachable cycle fails loudly, never hangs or emits
    plausible but false counts. Unrelated roots are not byte-counted.
    """
    if root_id not in nodes_by_id:
        raise ValueError(f"Dock peek metrics root {root_id!r} is absent from the snapshot")
    direct = build_direct_child_counts(nodes_by_id)
    children: dict[str, list[str]] = {}
    for node_id, node in nodes_by_id.items():
        parent = node.get("parent_id") if "parent_id" in node else node.get("parentId")
        if parent is not None and str(parent) in nodes_by_id:
            children.setdefault(str(parent), []).append(str(node_id))

    def priority(node_id: str) -> tuple[int, float]:
        value = nodes_by_id[node_id].get("priority")
        return (0, float(value)) if isinstance(value, (int, float)) else (1, 0.0)

    ordered = {parent: tuple(sorted(ids, key=priority)) for parent, ids in children.items()}
    metrics: dict[str, dict[str, int]] = {}
    active: set[str] = set()
    stack = [(root_id, False)]
    while stack:
        node_id, finishing = stack.pop()
        if finishing:
            node = nodes_by_id[node_id]
            name = str(node.get("name") or node.get("nm") or "")
            note = str(node.get("note") or node.get("no") or "")
            self_bytes = len(name.encode("utf-8")) + len(note.encode("utf-8"))
            child_ids = ordered.get(node_id, ())
            metrics[node_id] = {
                "child_count": direct[node_id],
                "descendant_count": sum(1 + metrics[child]["descendant_count"] for child in child_ids),
                "self_bytes": self_bytes,
                "subtree_bytes": self_bytes + sum(metrics[child]["subtree_bytes"] for child in child_ids),
            }
            active.remove(node_id)
            continue
        if node_id in active:
            raise ValueError(f"Cycle in Dock peek source topology at {node_id!r}")
        if node_id in metrics:
            continue
        active.add(node_id)
        stack.append((node_id, True))
        stack.extend((child, False) for child in reversed(ordered.get(node_id, ())))
    return ordered, metrics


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
