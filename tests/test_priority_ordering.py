"""One missing-last ordering contract across private and carried cache readers."""

from __future__ import annotations

import copy

import pytest

from workflowy_mcp import cache_index as ci, f8_slice_policy as f8
from workflowy_mcp.client.api_client_nexus import _compute_same_name_sibling_ordinal
from workflowy_mcp.client.carto_reconcile_cpu import ReconcileCreateResult, _adopt_create_order
from workflowy_mcp.coherence.cache_view import CacheView
from workflowy_mcp.merge_slice_groups_policy import _merge_children_for_read
from workflowy_mcp.tag_purge_policy import _walk_scope_ids


def _rows():
    return [
        {"id": "root", "name": "Root"},
        {"id": "null", "parent_id": "root", "name": "Duplicate", "priority": None},
        {"id": "bad", "parent_id": "root", "name": "Duplicate", "priority": "unknown"},
        {"id": "missing", "parent_id": "root", "name": "Duplicate"},
        {"id": "large", "parent_id": "root", "name": "Duplicate", "priority": 10**15},
        {"id": "fraction", "parent_id": "root", "name": "Duplicate", "priority": 0.25},
        {"id": "negative", "parent_id": "root", "name": "Duplicate", "priority": -3},
    ]


def _view(rows):
    return CacheView.build(
        nodes_export={"nodes": rows}, epoch_number=1, epoch_id="priority-regression",
        adopted_sequence=0,
    )


@pytest.mark.parametrize("pinned", [False, True])
def test_all_cache_ordering_fronts_put_unknowns_after_every_numeric_priority(pinned):
    rows = _rows()
    before = copy.deepcopy(rows)
    view = _view(rows) if pinned else None
    nodes = view.nodes_by_id if view is not None else {row["id"]: row for row in rows}
    stable = ["negative", "fraction", "large", "null", "bad", "missing"]
    identity_ties = ["negative", "fraction", "large", "bad", "missing", "null"]
    assert list(_merge_children_for_read(nodes, ordered=True, view=view)("root")) == stable
    assert _walk_scope_ids(nodes, ["root"], view=view) == ["root", *identity_ties]
    if view is not None:
        assert list(ci.index_facts(view, ci.TOPOLOGY).children["root"]) == stable
        assert list(ci.index_facts(view, f8.SELECTION_TOPOLOGY)["root"]) == stable
    else:
        assert list(f8._selection_children_kernel(nodes)["root"]) == stable
    assert _compute_same_name_sibling_ordinal(nodes, nodes["null"], view=view) == 4
    assert rows == before


def test_carried_selection_reorders_a_previously_unknown_priority():
    before = _view(_rows())
    assert list(ci.index_facts(before, f8.SELECTION_TOPOLOGY)["root"]) == [
        "negative", "fraction", "large", "null", "bad", "missing",
    ]
    rows = [dict(row) for row in before.nodes_export["nodes"]]
    next(row for row in rows if row["id"] == "null")["priority"] = -4
    after = _view(rows)
    assert list(ci.index_facts(after, f8.SELECTION_TOPOLOGY)["root"]) == [
        "null", "negative", "fraction", "large", "bad", "missing",
    ]
    assert list(ci.index_facts(before, f8.SELECTION_TOPOLOGY)["root"])[-3:] == [
        "null", "bad", "missing",
    ]


def test_reconcile_uses_the_shared_key_without_truncating_fractional_aliases():
    target = {
        "unknown": {"priority": None},
        "later": {"priority": None, "data": {"priority": 0.9}},
        "earlier": {"priority": None, "data": {"priority": 0.1}},
        "large": {"priority": 10**15},
    }
    children = {"root": list(target)}
    _adopt_create_order(target, children, "root", ReconcileCreateResult((), ()))
    assert children["root"] == ["earlier", "later", "large", "unknown"]
    assert ci.node_priority_key({"priority": None}, fallback=4) == (0, 4.0)


def test_shared_key_preserves_large_integer_precision_without_overflow():
    rows = [
        {"id": "unknown", "priority": None},
        {"id": "huge", "priority": 10**1000},
        {"id": "later", "priority": 2**60 + 1},
        {"id": "earlier", "priority": 2**60},
    ]
    assert [row["id"] for row in sorted(rows, key=ci.node_priority_key)] == [
        "earlier", "later", "huge", "unknown",
    ]


def test_reconcile_snapshot_and_reorder_agree_for_an_incomplete_cached_node():
    from test_s06_reconcile_jewel_cleanup import _run

    source = {
        "export_root_id": "ROOT", "export_root_children_status": "complete",
        "nodes": [
            {"id": "known", "name": "Known", "children_status": "complete", "children": []},
            {"id": "unknown", "name": "Unknown", "children_status": "complete", "children": []},
        ],
        "original_ids_seen": ["known", "unknown"],
    }
    target = [
        {"id": "unknown", "name": "Unknown", "parent_id": "ROOT", "priority": None,
         "createdAt": None, "modifiedAt": None},
        {"id": "known", "name": "Known", "parent_id": "ROOT", "priority": 10**15},
    ]
    plan, calls, _store, _journal = _run(source, target)
    assert plan["reorders"] == []
    assert calls["move"] == []
