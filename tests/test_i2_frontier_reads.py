"""I2 C4: tab frontiers and materialization workers use only their answer scope."""
from __future__ import annotations

import asyncio
import contextvars
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from workflowy_mcp import cache_index as ci, glimpse_since_policy as policy, server
from carried_index_harness import Meter, TARGET_ROOT, account_rows, make_view, successor
from test_cache_metrics import pinned, reset_carried_facts
from test_carried_index import isolated_registry, view
from test_i2_scoped_reads import assert_scoped


def visible_tree():
    return {"id": TARGET_ROOT, "name": "Requested subtree", "children": [
        {"id": "target-a", "name": "Visible A", "note": "# body", "children": []},
    ]}


def query(current, kind):
    if kind == "bulk-verdict":
        return server._classify_bulk_materialize_eligibility(
            node_id="target-a", has_visible_children=False, has_hidden_children=True)
    if kind == "f12p3-verdict":
        return server._classify_bulk_f12p3_eligibility(node_id="target-a")
    if kind == "enclosing":
        return server._resolve_enclosing_markdown_file_via_cache("target-a")
    if kind == "tree":
        return server._build_carto_cache_subtree(current.nodes_export["nodes"], TARGET_ROOT, current)
    if kind == "index":
        return server._build_carto_materialize_index(current.nodes_export["nodes"], visible_tree(), current)
    return server._plan_carto_single_materialize(
        current.nodes_export["nodes"], {"node_note": "# body"}, "target-a", False, False, current)


@pytest.mark.parametrize("kind", ["bulk-verdict", "f12p3-verdict", "enclosing", "tree", "index", "single"])
def test_i2_frontiers_flat_and_actual_reader_mutants(monkeypatch, isolated_registry, tmp_path, kind):
    shapes = []
    monkeypatch.setattr(server, "log_event", lambda *a, **kw: None)
    from workflowy_mcp.client import api_client_nexus as nexus
    monkeypatch.setattr(nexus, "resolve_new_markdown_dir_from_ancestors", lambda **kw: {
        "target_dir": str(tmp_path), "is_temporary": True})
    names = {"bulk-verdict": "_classify_bulk_materialize_eligibility",
             "f12p3-verdict": "_classify_bulk_f12p3_eligibility",
             "enclosing": "_resolve_enclosing_markdown_file_via_cache",
             "tree": "_build_carto_cache_subtree", "index": "_build_carto_materialize_index",
             "single": "_plan_carto_single_materialize"}
    for size in (30_000, 60_000):
        reset_carried_facts()
        meter = Meter()
        with monkeypatch.context() as mp, meter.active(mp):
            source = account_rows(size)
            source[1] = {**source[1], "note": "Path: /fixture/doc.md"}
            base = make_view(source)
            ci.index_facts(base, policy.POLICY_SCOPE_TOPOLOGY)
            active = [base]
            mp.setattr(server, "get_client", lambda: SimpleNamespace(
                _get_nodes_export_cache_nodes=lambda: active[0].nodes_export["nodes"]))
            with pinned(base), meter.phase("same"):
                expected = query(base, kind)
            after = successor(base, {"leaf-0000000": {"modifiedAt": 42}})
            ci.index_facts(after, policy.POLICY_SCOPE_TOPOLOGY)
            active[0] = after
            with pinned(after), meter.phase("after"):
                assert query(after, kind) == expected
            for phase in ("same", "after", "patch"):
                assert_scoped(meter.phase_counts(phase))
            shapes.append(tuple(meter.phase_counts(p) for p in ("same", "after", "patch")))
            original = getattr(server, names[kind])

            def mutant(*args, **kwargs):
                dict(after.nodes_by_id)
                return original(*args, **kwargs)

            mp.setattr(server, names[kind], mutant)
            with pinned(after), meter.phase("mutant"):
                assert query(after, kind) == expected
            with pytest.raises(AssertionError):
                assert_scoped(meter.phase_counts("mutant"))
    assert shapes[0] == shapes[1]


def test_i2_frontier_private_overlay_ownership_and_parent_rules(isolated_registry):
    current = view([
        {"id": "above", "note": "Root: /fixture", "name": "Above"},
        {"id": "root", "parentId": "above", "name": "Root"},
        {"id": "first", "parent_id": "", "parentId": "root", "name": "First", "priority": 10},
        {"id": "last", "parent_id": "root", "name": "Last", "priority": -10},
        {"id": "None", "parent_id": "absent"}, {"id": "unrelated"},
    ])
    ci.index_facts(current, policy.POLICY_SCOPE_TOPOLOGY)
    source = current.nodes_export["nodes"]
    tree = server._build_carto_cache_subtree(source, "root", current)
    assert tree == server._build_carto_cache_subtree(source, "root")
    assert [n["id"] for n in tree["children"]] == ["first", "last"]  # RAW not priority.
    assert server._build_carto_cache_subtree(source, "missing", current) is None
    overlay = {"id": "root", "name": None, "children": [
        {"id": "first", "note": None}, {"id": "new", "name": "New"}]}
    full = server._build_carto_materialize_index(source, overlay)
    scoped = server._build_carto_materialize_index(source, overlay, current)
    assert set(scoped) == {"above", "root", "first", "new"}
    assert scoped == {uid: full[uid] for uid in scoped}
    assert scoped["root"]["parentId"] == "above" and "parent_id" not in scoped["root"]
    assert scoped["first"]["parent_id"] == "" and scoped["first"]["parentId"] == "root"
    assert scoped["first"]["note"] is None and scoped["new"]["parent_id"] == "root"
    scoped["above"]["note"] = "changed owned record"
    assert current.nodes_by_id["above"]["note"] == "Root: /fixture"
    with pinned(current):
        private = list(source)
        assert ci.pinned_view(private) is None
        assert "unrelated" in server._build_carto_materialize_index(private, overlay)
    # No view/context proof by a worker: only the explicitly supplied value counts.
    assert "unrelated" not in scoped


def test_i2_frontier_real_loop_owner_hands_view_to_empty_context_worker(monkeypatch, isolated_registry):
    meter = Meter()
    with meter.active(monkeypatch):
        base = make_view(account_rows(80))
        ci.index_facts(base, policy.POLICY_SCOPE_TOPOLOGY)
        after = successor(base, {"target-a": {"parent_id": "account-root"}})
        loop_thread = threading.get_ident()
        original_proof = server.pinned_view
        original_tree = server._build_carto_cache_subtree
        seen = []

        def loop_only(*args):
            assert threading.get_ident() == loop_thread, "worker tried to prove a copied Context"
            return original_proof(*args)

        def worker(rows, uid, handed=None):
            assert handed is after and rows is after.nodes_export["nodes"]
            assert threading.get_ident() != loop_thread
            seen.append(handed)
            with meter.phase("worker-read"):
                return original_tree(rows, uid, handed)

        async def cpu(label, function, *args, **kwargs):
            return await asyncio.to_thread(contextvars.Context().run, lambda: function(*args, **kwargs))

        monkeypatch.setattr(server, "get_client", lambda: SimpleNamespace(
            _get_nodes_export_cache_nodes=lambda: after.nodes_export["nodes"]))
        monkeypatch.setattr(server, "pinned_view", loop_only)
        monkeypatch.setattr(ci, "pinned_view", loop_only)
        monkeypatch.setattr(server, "_build_carto_cache_subtree", worker)
        monkeypatch.setattr(server, "run_carto_cpu", cpu)

        async def scenario():
            with pinned(after):
                return await server._build_cache_subtree_for_bulk_materialize(TARGET_ROOT)

        answer = asyncio.run(scenario())
        assert seen == [after] and answer["id"] == TARGET_ROOT
        assert_scoped(meter.phase_counts("worker-read"))
        assert loop_thread not in meter.patch_threads[policy.POLICY_SCOPE_TOPOLOGY]
        assert ci.counters_snapshot()[policy.POLICY_SCOPE_TOPOLOGY]["fresh_builds"] == 1


def test_i2_f8_actual_front_flat_private_parity_and_copy_mutant(monkeypatch, isolated_registry):
    monkeypatch.setattr(server, "_read_slice_group_config_nested", AsyncMock(return_value=({}, None)))
    monkeypatch.setattr(server, "log_event", lambda *a, **kw: None)
    shapes = []
    for size in (30_000, 60_000):
        reset_carried_facts()
        meter = Meter()
        with monkeypatch.context() as mp, meter.active(mp):
            base = make_view(account_rows(size))
            active = [base.nodes_export["nodes"]]
            mp.setattr(server, "get_client", lambda: SimpleNamespace(
                _get_nodes_export_cache_nodes=lambda: active[0]))
            data = {"request_id": "fixture", "visible_tree": {
                "success": True, "root": {"id": TARGET_ROOT},
                "children": [{"id": "target-a", "name": "[ap:TGA] Target A"}]}}

            async def call(current):
                socket = SimpleNamespace(send=AsyncMock())
                with pinned(current):
                    await server._handle_f8_expansion_plan.__wrapped__(data, socket)
                return json.loads(socket.send.call_args.args[0])

            with meter.phase("same"):
                expected = asyncio.run(call(base))
            assert expected["success"] is True
            after = successor(base, {"leaf-0000000": {"modifiedAt": 42}})
            active[0] = after.nodes_export["nodes"]
            with meter.phase("after"):
                assert asyncio.run(call(after)) == expected
            shapes.append(tuple(meter.phase_counts(p) for p in ("same", "after")))
            for phase in ("same", "after"):
                assert_scoped(meter.phase_counts(phase))
            active[0] = list(after.nodes_export["nodes"])
            assert asyncio.run(call(after)) == expected
            active[0] = after.nodes_export["nodes"]
            original = server.validate_subtree_against_cache

            def mutant(tree, cache):
                dict(cache)
                return original(tree, cache)

            mp.setattr(server, "validate_subtree_against_cache", mutant)
            with meter.phase("mutant"):
                assert asyncio.run(call(after)) == expected
            with pytest.raises(AssertionError):
                assert_scoped(meter.phase_counts("mutant"))
    assert shapes[0] == shapes[1]


@pytest.mark.parametrize("kind", ["single", "bulk-index"])
def test_i2_materialize_real_owners_hand_views_to_workers(monkeypatch, isolated_registry, kind):
    meter = Meter()
    with meter.active(monkeypatch):
        current = make_view(account_rows(80))
        ci.index_facts(current, policy.POLICY_SCOPE_TOPOLOGY)
        loop_thread = threading.get_ident()
        original_proof = server.pinned_view
        seen = []

        def loop_only(*args):
            assert threading.get_ident() == loop_thread, "worker tried an implicit view proof"
            return original_proof(*args)

        async def cpu(label, function, *args, **kwargs):
            def worker():
                if label in {"materialize:plan", "bulk-materialize:index"}:
                    assert args[-1] is current
                    seen.append(label)
                    with meter.phase("worker-read"):
                        return function(*args, **kwargs)
                return function(*args, **kwargs)
            return await asyncio.to_thread(contextvars.Context().run, worker)

        monkeypatch.setattr(server, "get_client", lambda: SimpleNamespace(
            _get_nodes_export_cache_nodes=lambda: current.nodes_export["nodes"]))
        monkeypatch.setattr(server, "pinned_view", loop_only)
        monkeypatch.setattr(ci, "pinned_view", loop_only)
        monkeypatch.setattr(server, "run_carto_cpu", cpu)
        monkeypatch.setattr(server, "_carto_materialize_target", lambda *a: {"error": "probe-stop"})
        socket = SimpleNamespace(send=AsyncMock())

        async def scenario():
            with pinned(current):
                if kind == "single":
                    await server._handle_materialize_markdown_file.__wrapped__(
                        {"node_id": TARGET_ROOT}, socket)
                else:
                    tree = visible_tree()
                    await server._handle_bulk_materialize_markdown.__wrapped__({
                        "node_id": TARGET_ROOT, "walk_mode": "visible", "visible_tree": {
                            "root": tree, "children": tree["children"]}}, socket)

        asyncio.run(scenario())
        reply = json.loads(socket.send.call_args.args[0])
        assert reply["success"] is False
        assert reply["error"] == ("Refusing to materialize a node that has children."
                                  if kind == "single" else "probe-stop")
        assert seen == ["materialize:plan" if kind == "single" else "bulk-materialize:index"]
        assert_scoped(meter.phase_counts("worker-read"))


@pytest.mark.parametrize("parent", [False, 0, ""])
def test_i2_materialize_scope_keeps_both_resolver_and_footprint_parent_rules(monkeypatch, isolated_registry, parent):
    from workflowy_mcp.carto_job_governance import compute_footprint, FootprintUnresolvableError

    key = str(parent)
    current = view([
        {"id": "root", "note": "Root: /fixture"}, {"id": "foot-root"},
        *([{"id": key, "parent_id": "foot-root"}] if parent != "" else []),
        {"id": "bridge", "parent_id": parent, "parentId": "root"},
        {"id": "leaf", "parent_id": "bridge"}, {"id": "unrelated"},
    ])
    tree = {"id": "leaf", "name": "Visible leaf"}
    full = server._build_carto_materialize_index(current.nodes_export["nodes"], tree)
    scoped = server._build_carto_materialize_index(current.nodes_export["nodes"], tree, current)
    expected = {"leaf", "bridge", "root"} | ({key, "foot-root"} if parent != "" else set())
    assert set(scoped) == expected
    assert scoped == {uid: full[uid] for uid in scoped}
    assert compute_footprint(None, "leaf", scoped, kind="file") == compute_footprint(None, "leaf", full, kind="file")
    assert scoped["bridge"]["parentId"] == "root"
    assert scoped["bridge"]["parent_id"] is parent

    def old_or_only(nodes, starts):
        result = {}
        for start in starts:
            current_id = str(start)
            while current_id not in result:
                node = nodes.get(current_id)
                if node is None:
                    break
                result[current_id] = dict(node)
                above = node.get("parent_id") or node.get("parentId")
                if not above:
                    break
                current_id = str(above)
        return result

    monkeypatch.setattr(server, "_copy_carto_ancestor_scope", old_or_only)
    mutant = server._build_carto_materialize_index(current.nodes_export["nodes"], tree, current)
    if parent != "":
        with pytest.raises(FootprintUnresolvableError, match="Missing ancestor"):
            compute_footprint(None, "leaf", mutant, kind="file")
    else:
        assert compute_footprint(None, "leaf", mutant, kind="file") == compute_footprint(None, "leaf", full, kind="file")
