"""Exact-view reuse, ownership and invalidation (no time or marker cache)."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import FrozenInstanceError
import gc
import json
import weakref
from unittest.mock import Mock

import pytest

from workflowy_mcp import cache_index
from workflowy_mcp import cache_metrics as cache
from workflowy_mcp import dock_peek_metrics as dock
from workflowy_mcp.client.api_client_nexus import build_uuid_prefix_collisions
from workflowy_mcp.coherence.cache_view import CacheView, CacheViewPublisher
from workflowy_mcp.coherence.operation_cache import (
    OperationCacheSnapshot, _OPERATION_CACHE_SNAPSHOT,
    archive_operation_scope, cache_operation_boundary,
    current_operation_cache, publish_local_cache_view,
)
from workflowy_mcp.node_child_counts import build_direct_child_counts

R = "11111111-1111-4111-8111-111111111111"
A = "abcdef01-1111-4111-8111-111111111111"
B = "abcdef01-2111-4111-8111-111111111111"
TOPOLOGY = cache_index.TOPOLOGY
FAMILIES = (TOPOLOGY, "counts", "sizes", "identity")


def make_view(nodes=None, *, epoch=1, sequence=0):
    return CacheView.build(epoch_number=epoch, epoch_id=f"epoch-{epoch}", adopted_sequence=sequence,
        nodes_export={"nodes": nodes if nodes is not None else [
            {"id": R, "name": "Root #dock", "note": "é\n"},
            {"id": A, "name": "Alpha #wfy-suppress", "note": "📊", "parent_id": R, "priority": 1},
            {"id": B, "name": "Done #dock", "note": "BEACON (x)", "parent_id": R, "priority": 0, "completed": True},
        ]})


def reset_carried_facts():
    """Drop entries, bases and counters so no test inherits another's builds."""
    cache_index._ENTRIES.clear()
    for family in cache_index._FAMILIES.values():
        family.base = None
        family.augmented_base = None
        family.counters = dict.fromkeys(family.counters, 0)


@pytest.fixture(autouse=True)
def _fresh_carried_facts():
    reset_carried_facts()
    yield
    reset_carried_facts()


@contextmanager
def pinned(view):
    snapshot = OperationCacheSnapshot("test", "metrics", view, view.nodes_export, view.nodes_by_id)
    token = _OPERATION_CACHE_SNAPSHOT.set(snapshot)
    try:
        yield view.nodes_by_id
    finally:
        _OPERATION_CACHE_SNAPSHOT.reset(token)


def legacy_index(nodes, root):
    """Independent pre-change e1e9d06 algorithm, including insertion order.

    The metric algorithm is the whole old one; only the owned children answer
    is scoped at return to the parents the root's metrics cover (I2's scoped
    contract), keeping the old global children map and its order as the source.
    """
    direct = {str(key): 0 for key in nodes}
    children = {}
    for key, node in nodes.items():
        parent = node.get("parent_id") if "parent_id" in node else node.get("parentId")
        if parent is not None and str(parent) in direct:
            direct[str(parent)] += 1
            children.setdefault(str(parent), []).append(str(key))
    def priority(key):
        value = nodes[key].get("priority")
        return (0, float(value)) if isinstance(value, (int, float)) else (1, 0.0)
    ordered = {parent: tuple(sorted(ids, key=priority)) for parent, ids in children.items()}
    metrics, active = {}, set()
    stack = [(root, False)]
    while stack:
        key, finishing = stack.pop()
        if finishing:
            node = nodes[key]
            size = len(str(node.get("name") or node.get("nm") or "").encode("utf-8")) + len(str(node.get("note") or node.get("no") or "").encode("utf-8"))
            kids = ordered.get(key, ())
            metrics[key] = {"child_count": direct[key],
                "descendant_count": sum(1 + metrics[c]["descendant_count"] for c in kids),
                "self_bytes": size, "subtree_bytes": size + sum(metrics[c]["subtree_bytes"] for c in kids)}
            active.remove(key)
        else:
            if key in active:
                raise ValueError("Cycle")
            if key in metrics:
                continue
            active.add(key)
            stack.append((key, True))
            stack.extend((c, False) for c in reversed(ordered.get(key, ())))
    # Scoped ownership: same order, filtered from the old global children map.
    return ({parent: ids for parent, ids in ordered.items() if parent in metrics}, metrics)


def test_reuse_within_and_between_operations_owns_all_results(monkeypatch):
    view = make_view()
    family = cache_index._FAMILIES[TOPOLOGY]
    builder = Mock(wraps=family.build)
    monkeypatch.setattr(family, "build", builder)
    with pinned(view) as nodes:
        topology = cache_index.index_facts(view, TOPOLOGY)
        ordered, metrics = dock.build_dock_peek_index(nodes, R)
        counts = build_direct_child_counts(nodes)
        collisions = build_uuid_prefix_collisions(nodes)
        sizes = cache_index.index_facts(view, "sizes")
        ordered[R] = ()
        metrics[A]["self_bytes"] = -1
        counts[R] = -1
        collisions["abcdef01"].clear()
        assert sizes[A].self_bytes == len("Alpha #wfy-suppress".encode()) + len("📊".encode())
        with pytest.raises(FrozenInstanceError):
            sizes[A].self_bytes = 0
        with pytest.raises(TypeError):
            topology.children[R] = ()
    with pinned(view) as nodes:
        assert cache_index.index_facts(view, TOPOLOGY) is topology
        assert cache_index.index_facts(view, "sizes") is sizes
        assert dock.build_dock_peek_index(nodes, R) == legacy_index(nodes, R)
        assert build_direct_child_counts(nodes)[R] == 2
        assert build_uuid_prefix_collisions(nodes) == {"abcdef01": [A, B]}
        assert set(sizes) == {R, A, B}
    builder.assert_called_once()


@pytest.mark.parametrize("epoch,sequence", [(2, 0), (1, 1), (1, 0)])
def test_new_view_carries_even_equal_markers(epoch, sequence):
    before = make_view()
    with pinned(before) as nodes:
        old = cache_index.index_facts(before, "sizes")
        dock.build_dock_peek_index(nodes, R)
        build_uuid_prefix_collisions(nodes)
    carried = {name: row["carries"] for name, row in cache_index.counters_snapshot().items()}
    built = {name: row["fresh_builds"] for name, row in cache_index.counters_snapshot().items()}
    after = make_view([{"id": R, "name": "changed 📊", "note": "longer", "parent_id": None},
                       {"id": A, "name": "only child", "parent_id": R}], epoch=epoch, sequence=sequence)
    with pinned(after) as nodes:
        assert cache_index.index_facts(after, "sizes") is not old
        assert dock.build_dock_peek_index(nodes, R) == legacy_index(nodes, R)
        assert build_direct_child_counts(nodes)[R] == 1
        assert build_uuid_prefix_collisions(nodes) == {}
    now = cache_index.counters_snapshot()
    for name in FAMILIES:
        assert now[name]["carries"] == carried[name] + 1
        assert now[name]["fresh_builds"] == built[name]


@pytest.mark.parametrize("change", ["name", "note", "added", "moved", "completed"])
def test_cow_read_your_writes_equal_marker_successor(change):
    publisher = CacheViewPublisher(make_view())
    class Client:
        _cache_view_publisher = publisher
        def _capture_view_and_dirty(self):
            return publisher.capture(), frozenset()
    async def scenario():
        async with cache_operation_boundary(Client(), "metrics"):
            original = current_operation_cache().view
            old = cache_index.index_facts(original, "sizes")
            dock.build_dock_peek_index(original.nodes_by_id, R)
            build_uuid_prefix_collisions(original.nodes_by_id)
            def transform(payload):
                rows = [dict(row) for row in payload["nodes"]]
                if change in ("name", "note"):
                    rows[0][change] = "a much longer 📊 value"
                elif change == "added":
                    rows.append({"id": "new", "name": "new child", "parent_id": R})
                elif change == "moved":
                    rows[1]["parent_id"] = B
                else:
                    rows[1]["completed"] = True
                payload["nodes"] = rows
            publish_local_cache_view(publisher, transform, reason="test")
            successor = current_operation_cache().view
            assert successor is not original
            assert (successor.epoch_id, successor.adopted_sequence) == (original.epoch_id, original.adopted_sequence)
            successor_facts = cache_index.index_facts(successor, "sizes")
            # A new view has a distinct registry entry; unchanged immutable
            # facts may legitimately be shared after its endpoint carry.
            assert cache_index._ENTRIES[id(successor)] is not cache_index._ENTRIES[id(original)]
            assert successor_facts is cache_index.installed_facts(successor, "sizes")
            assert dock.build_dock_peek_index(successor.nodes_by_id, R) == legacy_index(successor.nodes_by_id, R)
            assert dock.build_dock_peek_index(original.nodes_by_id, R) == legacy_index(original.nodes_by_id, R)
    asyncio.run(scenario())


def test_archive_augmented_equal_marker_view_and_restore():
    live = make_view()
    augmented = make_view([*live.nodes_export["nodes"],
        {"id": "archive", "name": "📦 archived", "note": "é", "parent_id": R, "_nexus_archive": {"file": "test"}}])
    with pinned(live) as nodes:
        old = cache_index.index_facts(live, "sizes")
        expected = dock.build_dock_peek_index(nodes, R)
        with archive_operation_scope(object(), view=augmented):
            assert cache_index.index_facts(augmented, "sizes") is not old
            actual = dock.build_dock_peek_index(augmented.nodes_by_id, R)
            assert actual == legacy_index(augmented.nodes_by_id, R)
            assert actual[1][R]["child_count"] == 3
        assert dock.build_dock_peek_index(nodes, R) == expected


def test_map_identity_only_and_plain_map_fallback():
    view = make_view()
    with pinned(view) as nodes:
        assert cache.map_for_pinned_nodes(view.nodes_export["nodes"]) is nodes
        assert cache.map_for_pinned_nodes(list(view.nodes_export["nodes"])) is None
        private = {key: dict(value) for key, value in nodes.items()}
        assert cache_index.pinned_view(private) is None
        old = dock.build_dock_peek_index(private, R)
        private[A]["note"] = "changed"
        assert dock.build_dock_peek_index(private, R) != old
        assert cache_index.installed_facts(view, "sizes") is None
    assert cache_index.pinned_view(view.nodes_by_id) is None
    assert cache.map_for_pinned_nodes(view.nodes_export["nodes"]) is None


def test_dead_view_cleanup_and_recycled_identity_cannot_alias():
    view = make_view()
    key = id(view)
    reference = weakref.ref(view)
    with pinned(view) as nodes:
        sizes = cache_index.index_facts(view, "sizes")
        dock.build_dock_peek_index(nodes, R)
    # Every family base must advance to another view before the old one may die.
    later = make_view([{"id": R, "name": "later"}])
    with pinned(later) as nodes:
        for name in cache_index._FAMILIES:
            cache_index.index_facts(later, name)
    del nodes, view
    gc.collect()
    assert reference() is None  # no facts, entry or base still holds the view
    assert key not in cache_index._ENTRIES
    newer = make_view([{"id": R, "name": "different"}])
    # Deterministic recycled-id witness: a corrupt row at the new key.
    cache_index._ENTRIES[id(newer)] = cache_index._Entry(reference, facts={("sizes", None): sizes})
    with pinned(newer) as nodes:
        assert cache_index.index_facts(newer, "sizes") is not sizes
        assert dock.build_dock_peek_index(nodes, R) == legacy_index(nodes, R)
    assert cache_index._ENTRIES[id(newer)].reference() is newer


def test_overlapping_roots_read_complete_sizes_never_extended():
    view = make_view()
    with pinned(view) as nodes:
        dock.build_dock_peek_index(nodes, A)
        sizes = cache_index.index_facts(view, "sizes")
        assert set(sizes) == {R, A, B}
        with pytest.raises(FrozenInstanceError):
            sizes[A].child_count = -1
        merged = dock.build_render_source_metrics(nodes, [A, "absent", R, B])
        assert cache_index.index_facts(view, "sizes") is sizes
        assert merged == legacy_index(nodes, R)[1]


def test_scoped_queries_answer_and_own_only_the_requested_cells():
    view = make_view()
    with pinned(view) as nodes:
        # One parent's children on demand; an unknown parent is never a failure.
        assert dock.children_for_parent(nodes, R) == (B, A)
        assert dock.children_for_parent(nodes, "absent") == ()
        # Size exactly the requested ids; absent ids stay unknown, not zero.
        scoped = dock.build_source_metrics_for_ids(nodes, [A, "absent"])
        assert set(scoped) == {A}
        assert scoped[A] == legacy_index(nodes, R)[1][A]
        scoped[A]["self_bytes"] = -1
        assert dock.build_source_metrics_for_ids(nodes, [A])[A] == legacy_index(nodes, R)[1][A]
        # A render's node_ids selection is a scoped view of the same facts: a
        # selected id outside the root's KEY subtree stays absent (unknown).
        selected = dock.build_render_source_metrics(nodes, [R], node_ids=[A, B, "absent"])
        assert selected == {A: legacy_index(nodes, R)[1][A], B: legacy_index(nodes, R)[1][B]}
        selected[A]["child_count"] = -1
        assert dock.build_render_source_metrics(nodes, [R], node_ids=[A])[A]["child_count"] == 0
        assert dock.build_render_source_metrics(nodes, [A], node_ids=[R]) == {}
        # Prefix-scoped collisions keep the shared groups owned, per call.
        assert build_uuid_prefix_collisions(nodes, for_ids=[A]) == {"abcdef01": [A, B]}
        assert build_uuid_prefix_collisions(nodes, for_ids=[R]) == {}
        build_uuid_prefix_collisions(nodes, for_ids=[A])["abcdef01"].clear()
        assert build_uuid_prefix_collisions(nodes) == {"abcdef01": [A, B]}


@pytest.mark.parametrize("root", [R, A, B])
def test_byte_identical_postorder_dicts_against_base_algorithm(root):
    view = make_view()
    with pinned(view) as nodes:
        old = legacy_index(nodes, root)
        for _ in range(2):
            new = dock.build_dock_peek_index(nodes, root)
            assert json.dumps(new, ensure_ascii=False).encode() == json.dumps(old, ensure_ascii=False).encode()


def test_cycle_and_unrelated_unencodable_content_keep_old_failure_scope():
    view = make_view([{"id": R, "name": "good"}, {"id": A, "parent_id": A, "note": "\ud800"}])
    with pinned(view) as nodes:
        assert dock.build_dock_peek_index(nodes, R) == legacy_index(nodes, R)
        with pytest.raises(ValueError, match="Cycle"):
            dock.build_dock_peek_index(nodes, A)
        # A scoped render selection still replays the requested root's exact
        # failure, even when only the root itself is displayed.
        with pytest.raises(ValueError, match="Cycle"):
            dock.build_render_source_metrics(nodes, [A], node_ids=[A])
