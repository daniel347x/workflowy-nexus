"""I2 scoped metric readers and explicit-view export workers.

These cells witness the routed bodies, not the unfinished identity/archive
preludes of every public origin. End-to-end I2-T2 remains a unit obligation.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import threading

import pytest

from workflowy_mcp import ancestor_path, cache_index as ci, dock_peek_metrics as dock
from workflowy_mcp.client import api_client_etch as etch
from workflowy_mcp.client.api_client_nexus import build_uuid_prefix_collisions
from workflowy_mcp.node_child_counts import direct_child_count
from carried_index_harness import Meter, TARGET_ROOT, UUID_A, UUID_B, account_rows, make_view, successor
from test_cache_metrics import pinned, reset_carried_facts
from test_carried_index import isolated_registry, fresh, rows, view


def assert_scoped(counts):
    assert counts["row_iter"] == counts["map_iter"] == counts["account_copies"] == 0, counts
    assert counts["encodes"] == counts["sorts"] == counts["sorted_ids"] == 0, counts


def query_bodies(v):
    with pinned(v) as nodes:
        children, metrics = dock.build_dock_peek_index(nodes, TARGET_ROOT)
        cells = dock.build_source_metrics_for_ids(nodes, (TARGET_ROOT, "target-a", "absent"))
        path = ancestor_path.walk_ancestor_chain("target-a", nodes)
        document = ancestor_path.build_ancestor_path_document(path, nodes, markers=False)
        return {
            "children": children, "metrics": metrics, "cells": cells,
            "path": [row["metrics"] for row in document["path"]],
            "count": direct_child_count(nodes, TARGET_ROOT),
            "leaf": direct_child_count(nodes, "target-a"),
            "absent": direct_child_count(nodes, "absent"),
            "collisions": build_uuid_prefix_collisions(nodes, for_ids=(UUID_A,)),
            "description_children": dock.description_child_ids(nodes, TARGET_ROOT),
            "export": etch._project_cached_export(v.nodes_export, TARGET_ROOT, v),
        }


def test_i2_scoped_metric_and_export_bodies_flat_across_account_doubling(monkeypatch, isolated_registry):
    """Source-container counters, including warm-copy paths: B4, no time gate."""
    shapes = []
    for size in (30_000, 60_000):
        reset_carried_facts()
        meter = Meter()
        with monkeypatch.context() as mp, meter.active(mp):
            base = make_view(account_rows(size))
            for name in ("sizes", "identity", etch.EXPORT_TOPOLOGY, dock.DOCK_CHILD_TOPOLOGY):
                ci.index_facts(base, name)
            with meter.phase("same"):
                before = query_bodies(base)
            assert before["count"] == 3 and before["leaf"] == 0 and before["absent"] is None
            assert set(before["cells"]) == {TARGET_ROOT, "target-a"}
            assert set(before["metrics"]) == {TARGET_ROOT, "target-a", "target-b", "target-c", UUID_A, UUID_B}
            assert set(before["children"]) == {TARGET_ROOT, "target-b"}
            assert before["collisions"] == {"abcdef01": [UUID_A, UUID_B]}
            after = successor(base, {"leaf-0000000": {"note": "unrelated growth 📊"}})
            for name in ("sizes", "identity", etch.EXPORT_TOPOLOGY, dock.DOCK_CHILD_TOPOLOGY):
                ci.index_facts(after, name)
            with meter.phase("after"):
                current = query_bodies(after)
            assert {k: v for k, v in current.items() if k != "path"} == {k: v for k, v in before.items() if k != "path"}
            assert current["path"][1:] == before["path"][1:]
            # The displayed account ancestor's total correctly includes the
            # changed unrelated leaf, without walking that ancestor's subtree.
            assert current["path"][0]["subtree_bytes"] > before["path"][0]["subtree_bytes"]
            same, carried = meter.phase_counts("same"), meter.phase_counts("after")
            assert_scoped(same)
            assert_scoped(carried)
            patch_counts = meter.phase_counts("patch")
            assert patch_counts["map_iter"] == patch_counts["row_iter"] == patch_counts["account_copies"] == 0
            assert patch_counts["encodes"] == 2  # only the changed leaf's two strings
            shapes.append((same, carried, meter.phase_counts("patch")))
    assert shapes[0] == shapes[1]


@pytest.mark.parametrize("target", ["peek", "metrics", "path", "count", "collisions", "export", "description"])
def test_i2_counting_cells_reject_planted_account_walk(monkeypatch, isolated_registry, target):
    """A caller-side walk, not an instrumented kernel, makes each cell RED."""
    from workflowy_mcp import node_child_counts
    from workflowy_mcp.client import api_client_nexus as nexus
    meter = Meter()
    with meter.active(monkeypatch):
        v = make_view(account_rows(80))
        for name in ("sizes", "identity", etch.EXPORT_TOPOLOGY, dock.DOCK_CHILD_TOPOLOGY):
            ci.index_facts(v, name)
        calls = {
            "peek": lambda: dock.build_dock_peek_index(v.nodes_by_id, TARGET_ROOT),
            "metrics": lambda: dock.build_source_metrics_for_ids(v.nodes_by_id, (TARGET_ROOT,)),
            "path": lambda: ancestor_path.build_ancestor_path_document(
                ancestor_path.walk_ancestor_chain("target-a", v.nodes_by_id), v.nodes_by_id, markers=False),
            "count": lambda: node_child_counts.direct_child_count(v.nodes_by_id, TARGET_ROOT),
            "collisions": lambda: nexus.build_uuid_prefix_collisions(v.nodes_by_id, for_ids=(UUID_A,)),
            "export": lambda: etch._project_cached_export(v.nodes_export, TARGET_ROOT, v),
            "description": lambda: dock.description_child_ids(v.nodes_by_id, TARGET_ROOT),
        }
        with pinned(v), meter.phase("control"):
            calls[target]()
        assert_scoped(meter.phase_counts("control"))
        owners = {
            "peek": (dock, "build_dock_peek_index"),
            "metrics": (dock, "build_source_metrics_for_ids"),
            "path": (ancestor_path, "build_ancestor_path_document"),
            "count": (node_child_counts, "direct_child_count"),
            "collisions": (nexus, "build_uuid_prefix_collisions"),
            "export": (etch, "_project_cached_export"),
            "description": (dock, "description_child_ids"),
        }
        owner, name = owners[target]
        original = getattr(owner, name)
        def mutant(*args, **kwargs):
            # The defect this unit deletes: a consumer builds an owned map
            # from the pinned account, regardless of its small question.
            dict(v.nodes_by_id.items())
            return original(*args, **kwargs)
        monkeypatch.setattr(owner, name, mutant)
        with pinned(v), meter.phase("mutant"):
            calls[target]()
        with pytest.raises(AssertionError):
            assert_scoped(meter.phase_counts("mutant"))


def test_i2_scalar_ownership_unknown_membership_and_deferred_error_scope(isolated_registry):
    v = view([
        {"id": "root", "name": "Root"},
        {"id": "masked", "parent_id": "", "parentId": "root", "name": "Masked"},
        {"id": "leaf", "parent_id": "root", "note": "é"},
        {"id": "bad", "parent_id": "bad", "note": "\ud800"},
    ])
    with pinned(v) as nodes:
        cells = dock.build_source_metrics_for_ids(nodes, ("root", "leaf", "absent"))
        assert set(cells) == {"root", "leaf"}
        cells["root"]["self_bytes"] = -1
        assert dock.build_source_metrics_for_ids(nodes, ("root",))["root"]["self_bytes"] == 4
        selected = dock.build_render_source_metrics(nodes, ("root",), node_ids=("root", "masked", "leaf"))
        assert set(selected) == {"root", "leaf"}  # OR path is not KEY membership
        with pytest.raises(ValueError, match="Cycle in Dock peek source topology at 'bad'"):
            dock.build_render_source_metrics(nodes, ("bad",), node_ids=("unrelated",))
        private = dict(nodes)
        assert ci.pinned_view(private) is None
        assert dock.build_render_source_metrics(private, ("root",), node_ids=("leaf",)) == {"leaf": selected["leaf"]}


@pytest.mark.parametrize("family", [etch.EXPORT_TOPOLOGY, dock.DOCK_CHILD_TOPOLOGY])
@pytest.mark.parametrize("mutation", range(1, 9))
def test_i2_or_raw_ci_equiv_rm1_rm8_and_multi_view(isolated_registry, mutation, family):
    source = rows() + [
        {"id": "masked", "parent_id": "", "parentId": "root"},
        {"id": "tie", "parent_id": "root", "priority": 0},
        {"id": "orphan", "parentId": "missing"},
    ]
    base = view(source)
    ci.index_facts(base, family)
    changed = list(base.nodes_export["nodes"])
    if mutation in (1, 6):
        changed[2] = {**changed[2], "note": "AST_QUALNAME: mapped\n" + "growth 📊" * 600}
    elif mutation == 2:
        changed[2] = {**changed[2], "priority": 99}
    elif mutation == 3:
        changed[2] = {**changed[2], "parent_id": "other"}
    elif mutation == 4:
        changed.extend({"id": f"new-{i}", "parentId": "root"} for i in range(20))
    elif mutation == 5:
        changed = [row for row in changed if row["id"] not in {"n001", "n009", "n017"}]
    elif mutation == 7:
        changed = [dict(row) for row in reversed(changed)]
    else:
        changed.append({"id": "archive-parent", "parent_id": "root", "_nexus_archive": {"file": "a"}})
    for epoch, current in enumerate((changed, [*changed, {"id": "last", "parent_id": "masked"}]), 2):
        after = view(current, epoch)
        carried = ci.index_facts(after, family)
        assert dict(carried) == dict(fresh(after, family))
        assert etch._project_cached_export(after.nodes_export, "root", after) == etch._project_cached_export(after.nodes_export, "root")


def test_i2_description_child_bucket_keeps_literal_none_masking_and_raw_order(isolated_registry):
    v = view([
        {"id": "None", "name": "A literal parent id"},
        {"id": "root", "name": "Root"},
        {"id": "masked", "parent_id": None, "parentId": "root", "priority": -1},
        {"id": "camel", "parentId": "root"},
        {"id": "empty", "parent_id": "", "parentId": "root"},
        {"id": "literal", "parent_id": "None"},
    ])
    with pinned(v) as nodes:
        assert dock.description_child_ids(nodes, "None") == ("None", "root", "masked", "literal")
        assert dock.description_child_ids(nodes, "root") == ("camel",)
        assert dock.description_child_ids(nodes, "") == ("empty",)
        assert dock.description_child_ids(nodes, "absent") == ()
        private = dict(nodes)
        assert ci.pinned_view(private) is None
        for parent in ("None", "root", "", "absent"):
            assert dock.description_child_ids(private, parent) == dock.description_child_ids(nodes, parent)


def test_i2_export_worker_explicit_view_empty_context_and_no_fresh_build(monkeypatch, isolated_registry):
    meter = Meter()
    with meter.active(monkeypatch):
        base = make_view(account_rows(80))
        ci.index_facts(base, etch.EXPORT_TOPOLOGY)
        after = successor(base, {"target-a": {"parent_id": "target-b"}})
        loop_thread = threading.get_ident()
        async def scenario():
            with pinned(after):
                return await asyncio.to_thread(
                    contextvars.Context().run, etch._project_cached_export,
                    after.nodes_export, TARGET_ROOT, after,
                )
        result = asyncio.run(scenario())
        assert result["_filtered_count"] == 6
        assert ci.counters_snapshot()[etch.EXPORT_TOPOLOGY]["fresh_builds"] == 1
        assert loop_thread not in meter.patch_threads[etch.EXPORT_TOPOLOGY]
        with meter.phase("warm"):
            etch._project_cached_export(after.nodes_export, TARGET_ROOT, after)
        assert_scoped(meter.phase_counts("warm"))


# R11 attribution includes archive callbacks, registered before the meter/fixture.
from workflowy_mcp import archive_store as _i4_archive_family_registration  # noqa: F401

@pytest.mark.parametrize("origin", ["peek", "point", "ancestors", "complete", "description"])
def test_i2_loop_fronts_install_heavy_facts_before_scoped_queries(monkeypatch, isolated_registry, origin):
    """Real resolver + metric fronts; synchronous M20 dependencies are attributed.

    No resolver is a lookup double. A real UUID root also reaches the typed
    completion boundary without bypassing its handle grammar. M20 is counted
    separately by name, never silently stubbed out or claimed solved by I2.
    Projection workers receive the exact view explicitly in an empty Context;
    fact installation is still checked on the loop before their submission.
    """
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from coherence_harness import make_boundary_capable
    from workflowy_mcp import server, node_child_counts
    from workflowy_mcp.client import api_client_nexus as nexus
    from workflowy_mcp.coherence.operation_cache import cache_operation_boundary, current_operation_cache

    meter = Meter()
    with meter.active(monkeypatch):
        source = account_rows(80)
        source[1] = {**source[1], "name": "Requested subtree #dock"}
        root = "2222aaaa-1111-4111-8111-111111111111"
        source = [dict(row) for row in source]
        for row in source:
            if row["id"] == TARGET_ROOT:
                row["id"] = root
            if row.get("parent_id") == TARGET_ROOT:
                row["parent_id"] = root
        base = make_view(source)
        ci.index_facts(base, "sizes")
        ci.index_facts(base, "identity")
        ci.index_facts(base, dock.DOCK_CHILD_TOPOLOGY)
        after = successor(base, {f"leaf-{i:07d}": {"note": "large change 📊" * 200} for i in range(80)})
        client = make_boundary_capable(object.__new__(server.WorkFlowyClient))
        client._capture_view_and_dirty = lambda: (after, frozenset())
        monkeypatch.setattr(server, "get_client", lambda: client)
        monkeypatch.setattr(server, "_rate_limiter", None)
        monkeypatch.setattr(server, "get_ws_connection", lambda: (None, None))
        monkeypatch.setattr(server, "_resolve_note_session_config", AsyncMock(return_value=(["dock"], [], None, {})))
        archive_keys = nexus._archive_keys_of
        m20_positions, m20_patch = {}, []
        def attributed_archive_keys(nodes, *, view=...):
            starts = {name: len(threads) for name, threads in meter.patch_threads.items()}
            before_patch = meter.phase_counts("patch")
            with meter.phase("I4:M20"):
                answer = archive_keys(nodes, view=view)
            for name, threads in meter.patch_threads.items():
                positions = range(starts.get(name, 0), len(threads))
                m20_positions.setdefault(name, set()).update(positions)
                assert all(threads[index] == threading.get_ident() for index in positions), name
            after_patch = meter.phase_counts("patch")
            m20_patch.append({key: after_patch[key] - before_patch[key] for key in after_patch})
            return answer
        monkeypatch.setattr(nexus, "_archive_keys_of", attributed_archive_keys)
        monkeypatch.setattr(server, "_read_live_node_note", AsyncMock(return_value=(None, "body")))
        @asynccontextmanager
        async def held(**kw):
            yield
        monkeypatch.setattr(server, "mutation_region_locks", held)
        client.complete_node = AsyncMock(return_value=SimpleNamespace(
            id=root, name="Requested subtree #dock", cp=True, completedAt=1, modifiedAt=1))

        loop_thread = threading.get_ident()
        queried = []
        def observe(fn, family):
            def scoped(*args, **kw):
                snapshot = current_operation_cache(required=False)
                assert args[0] is after.nodes_by_id
                explicit_view = kw.get("view", ...)
                if threading.get_ident() == loop_thread:
                    assert snapshot is not None and snapshot.view is after
                    assert explicit_view is ... or explicit_view is after
                else:
                    # No worker may recover request authority or silently take
                    # the private-map branch after losing the Context.
                    assert snapshot is None
                    assert explicit_view is after
                needed = ((ci.TOPOLOGY, "counts", "sizes") if family == "sizes" else
                          (ci.TOPOLOGY, dock.DOCK_CHILD_TOPOLOGY) if family == "dockchildren" else ("counts",))
                for name in needed:
                    assert ci.installed_facts(after, name) is not None, name
                queried.append(family)
                with meter.phase("body"):
                    return fn(*args, **kw)
            return scoped
        monkeypatch.setattr(dock, "build_source_metrics_for_ids", observe(dock.build_source_metrics_for_ids, "sizes"))
        monkeypatch.setattr(ancestor_path, "build_render_source_metrics", observe(ancestor_path.build_render_source_metrics, "sizes"))
        monkeypatch.setattr(node_child_counts, "direct_child_count", observe(direct_child_count, "counts"))
        monkeypatch.setattr(dock, "description_child_ids", observe(dock.description_child_ids, "dockchildren"))
        data_worker = server._data_worker
        handed = []
        async def prepared_worker(fn, *args, **kw):
            assert threading.get_ident() == loop_thread
            assert current_operation_cache().view is after
            if fn in (
                server._project_dock_peek, server._project_anchor_point_header,
                ancestor_path.build_ancestor_path_document,
            ):
                # Do not let preparation inside the producer satisfy the
                # pre-existing loop-front contract after the fact.
                for name in (ci.TOPOLOGY, "counts", "sizes"):
                    assert ci.installed_facts(after, name) is not None, name
                assert kw.get("view", kw.get("cache_view")) is after
                handed.append(fn.__name__)
            return await data_worker(fn, *args, **kw)
        monkeypatch.setattr(server, "_data_worker", prepared_worker)
        async def scenario():
            async with cache_operation_boundary(client, "i2:front"):
                if origin == "peek":
                    answer = await server._anchor_dock_peek_impl(root, detail="full")
                    assert answer["root_metrics"]["child_count"] == 3
                elif origin == "point":
                    answer = await server._anchor_point_read_impl(root)
                    assert "▸3" in answer
                elif origin == "ancestors":
                    answer = await server._node_ancestors_impl("target-a", markers=False, detail="full")
                    assert len(answer["rows"]) == 3
                elif origin == "description":
                    answer = await server._anchor_dock_get_description_impl(root)
                    assert "child docks: 0" in answer and "▸3" in answer
                else:
                    answer = await server._node_set_completion_impl(root, completed=True)
                    assert answer["child_count"] == 3
        with meter.phase("front"):
            asyncio.run(scenario())
        assert queried, "the real scoped query was not witnessed"
        if origin != "complete":
            assert handed, "the prepared exact view was not handed to a producer"
        assert_scoped(meter.phase_counts("body"))
        assert_scoped(meter.phase_counts("front"))
        attributed = meter.phase_counts("I4:M20")
        assert attributed["map_iter"] == 0
        assert attributed["map_lookup"] == 0
        assert attributed["row_iter"] == attributed["account_copies"] == 0
        outside_m20_threads = {name: [thread for index, thread in enumerate(threads)
                                     if index not in m20_positions.get(name, ())]
                               for name, threads in meter.patch_threads.items()}
        assert m20_positions[ci.TOPOLOGY], "the real synchronous dependency carry was not witnessed"
        assert all(meter.patch_threads[name][index] == loop_thread
                   for name, positions in m20_positions.items() for index in positions)
        assert m20_patch and all(row["map_iter"] == row["row_iter"] == row["account_copies"] == 0
                                 for row in m20_patch)
        for name in (ci.TOPOLOGY, "counts"):
            assert meter.patch_threads[name]
            assert loop_thread not in outside_m20_threads[name], name
        if origin == "peek":
            assert loop_thread not in outside_m20_threads["identity"]
        if origin == "description":
            assert loop_thread not in outside_m20_threads[dock.DOCK_CHILD_TOPOLOGY]


def test_i2_export_dispatcher_hands_its_pinned_view_to_empty_context_worker(monkeypatch, isolated_registry):
    from workflowy_mcp import server
    from workflowy_mcp.coherence.operation_cache import cache_operation_boundary, current_operation_cache
    from coherence_harness import make_boundary_capable
    client = make_boundary_capable(object.__new__(server.WorkFlowyClient), nodes=account_rows(80))
    handed = []
    async def worker(label, fn, *args):
        assert label == "export:project"
        assert args[2] is current_operation_cache().view
        handed.append(args[2])
        return await asyncio.to_thread(contextvars.Context().run, fn, *args)
    monkeypatch.setattr(etch, "run_carto_cpu", worker)
    proof = ci.pinned_view
    loop_thread = threading.get_ident()
    def loop_proof(*args, **kwargs):
        assert threading.get_ident() == loop_thread, "worker attempted a ContextVar identity proof"
        return proof(*args, **kwargs)
    monkeypatch.setattr(ci, "pinned_view", loop_proof)
    async def scenario():
        async with cache_operation_boundary(client, "i2:export") as snapshot:
            await ci.index_facts_async(snapshot.view, etch.EXPORT_TOPOLOGY)
            before = ci.counters_snapshot()
            result = await etch.export_nodes_impl(client, TARGET_ROOT)
            assert ci.counters_snapshot() == before
            assert result["_filtered_count"] == 6
            assert all(row is snapshot.nodes_by_id[row["id"]] for row in result["nodes"])
    asyncio.run(scenario())
    assert len(handed) == 1


def test_i2_o2_reordering_refresh_export_and_scry_size_prefix(monkeypatch, isolated_registry):
    """Account row order changes while each parent's child order stays fixed."""
    from workflowy_mcp import server
    from workflowy_mcp.coherence.operation_cache import cache_operation_boundary
    from coherence_harness import make_boundary_capable
    from unittest.mock import AsyncMock
    root = "11111111-1111-4111-8111-111111111111"
    source = [
        {"id": root, "name": "Root", "note": "root note"},
        {"id": "other", "name": "Other"},
        {"id": "a", "parent_id": root, "name": "A", "priority": 0},
        {"id": "x", "parent_id": "other", "name": "X"},
        {"id": "b", "parent_id": root, "name": "B", "priority": 1},
    ]
    base = view(source)
    ci.index_facts(base, etch.EXPORT_TOPOLOGY)
    # b was appended at the bottom through the bridge. The full export lists
    # a first-seen top-level note before b, and moves the requested root past
    # its children, while retained sibling order remains exactly a,b / x.
    refreshed = view([
        source[1], source[2], {"id": "first-seen", "name": "New top-level note"},
        source[4], source[0], source[3],
    ], epoch=2)
    assert dict(ci.index_facts(base, ci.TOPOLOGY).raw_children) == dict(ci.index_facts(refreshed, ci.TOPOLOGY).raw_children)
    carried = etch._project_cached_export(refreshed.nodes_export, root, refreshed)
    rebuilt = etch._project_cached_export(refreshed.nodes_export, root)
    assert [row["id"] for row in carried["nodes"]] == ["a", "b", root]
    assert carried == rebuilt
    client = make_boundary_capable(object.__new__(server.WorkFlowyClient), nodes=list(refreshed.nodes_export["nodes"]))
    client.get_node = AsyncMock(side_effect=AssertionError("no live root fetch"))
    from workflowy_mcp.client import api_client_nexus as nexus
    monkeypatch.setattr(nexus, "_log_glimpse_to_file", lambda *a, **kw: None)
    async def run_scry():
        async with cache_operation_boundary(client, "i2:o2"):
            return await client.workflowy_scry(root, size_limit=2)
    indexed = asyncio.run(run_scry())
    original = etch._project_cached_export
    def private_projection(data, uid, view=None):
        return original(data, uid)
    monkeypatch.setattr(etch, "_project_cached_export", private_projection)
    rebuilt_scry = asyncio.run(run_scry())
    assert json.dumps(indexed, ensure_ascii=False).encode() == json.dumps(rebuilt_scry, ensure_ascii=False).encode()
    assert [row["id"] for row in indexed["children"]] == ["a"]
