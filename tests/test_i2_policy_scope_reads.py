"""I2 C2c: OR scope facts with each reader's own order and membership."""
from __future__ import annotations

import asyncio
import contextvars
import threading
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from carried_index_harness import Meter, TARGET_ROOT, account_rows, make_view, successor
from test_cache_metrics import pinned, reset_carried_facts
from test_carried_index import isolated_registry, fresh, rows, view
from test_i2_scoped_reads import assert_scoped
from workflowy_mcp import cache_index as ci, glimpse_since_policy as gsp, tag_purge_policy as tpp, server
from workflowy_mcp.client import api_client_etch as etch

POSTFIXES = ("expand", "suppress", "deprecated")


def query(current, reader):
    if reader == "walk":
        return tpp._walk_scope_ids(current.nodes_by_id, [TARGET_ROOT])
    if reader == "purge":
        return tpp.plan_tag_family_purge(current.nodes_by_id, [TARGET_ROOT], ["fixture"], POSTFIXES)
    return gsp.compute_curated_high_water_mark(
        cache_by_id=current.nodes_by_id, root_uuid=TARGET_ROOT,
        curated_predicate=lambda name, note: "fixture" in name + note,
        axis="modified", axis_direction="asc",
    )


@pytest.mark.parametrize("reader", ["walk", "purge", "curated"])
def test_i2_policy_scope_flat_and_actual_reader_mutants(monkeypatch, isolated_registry, reader):
    shapes = []
    for size in (30_000, 60_000):
        reset_carried_facts()
        meter = Meter()
        with monkeypatch.context() as mp, meter.active(mp):
            source = account_rows(size)
            source[2] = {**source[2], "name": "Target #fixture", "modifiedAt": 1000}
            base = make_view(source)
            ci.index_facts(base, gsp.POLICY_SCOPE_TOPOLOGY)
            with pinned(base), meter.phase("same"):
                expected = query(base, reader)
            after = successor(base, {"leaf-0000000": {"note": "unrelated growth"}})
            ci.index_facts(after, gsp.POLICY_SCOPE_TOPOLOGY)
            with pinned(after), meter.phase("after"):
                assert query(after, reader) == expected
            for phase in ("same", "after", "patch"):
                assert_scoped(meter.phase_counts(phase))
            shapes.append(tuple(meter.phase_counts(p) for p in ("same", "after", "patch")))
            if reader == "curated":
                original = gsp.compute_curated_high_water_mark

                def mutant(**kwargs):
                    gsp._policy_scope_children_kernel(kwargs["cache_by_id"])
                    return original(**kwargs)

                mp.setattr(gsp, "compute_curated_high_water_mark", mutant)
            else:
                original = tpp._walk_scope_ids

                def mutant(nodes, *args, **kwargs):
                    tpp._purge_children_kernel(nodes)
                    return original(nodes, *args, **kwargs)

                mp.setattr(tpp, "_walk_scope_ids", mutant)
            with pinned(after), meter.phase("mutant"):
                assert query(after, reader) == expected
            with pytest.raises(AssertionError):
                assert_scoped(meter.phase_counts("mutant"))
    assert shapes[0] == shapes[1]


@pytest.mark.parametrize("mutation", range(1, 9))
def test_i2_policy_scope_ci_equiv_rm1_rm8_and_multi_view(isolated_registry, mutation):
    base = view(rows() + [
        {"id": "masked", "parent_id": "", "parentId": "root"},
        {"id": "camel", "parentId": "root", "priority": -10},
        {"id": "missing", "parent_id": "root"},
        {"id": "nonnumeric", "parent_id": "root", "priority": "bad"},
        {"id": "orphan", "parent_id": "absent"},
        {"id": "None", "parent_id": "root"},
        {"id": "no-parent", "parent_id": ""},
    ])
    ci.index_facts(base, gsp.POLICY_SCOPE_TOPOLOGY)
    changed = list(base.nodes_export["nodes"])
    if mutation in (1, 6):
        changed[2] = {**changed[2], "note": "AST_QUALNAME: mapped\n" + "growth" * 600}
    elif mutation == 2:
        changed[2] = {**changed[2], "priority": -1}
    elif mutation == 3:
        changed[2] = {**changed[2], "parent_id": "other"}
    elif mutation == 4:
        changed.extend({"id": f"added-{i}", "parentId": "root"} for i in range(20))
    elif mutation == 5:
        changed = [r for r in changed if r["id"] not in {"n001", "n009", "n017"}]
    elif mutation == 7:
        changed = [dict(r) for r in reversed(changed)]
    else:
        changed.append({"id": "absent", "name": "planted parent"})
    for epoch, current in enumerate((changed, [*changed, {"id": "last", "parentId": "masked"}]), 2):
        after = view(current, epoch)
        facts = ci.index_facts(after, gsp.POLICY_SCOPE_TOPOLOGY)
        assert dict(facts) == dict(fresh(after, gsp.POLICY_SCOPE_TOPOLOGY))
        assert {"masked", "camel", "None"} <= set(facts["root"])
        assert "" not in facts and facts["absent"] == ("orphan",)
        with pinned(after):
            private = dict(after.nodes_by_id)
            assert ci.pinned_view(private) is None
            assert tpp._walk_scope_ids(after.nodes_by_id, ["root"]) == tpp._walk_scope_ids(private, ["root"])
            for direction in ("asc", "desc"):
                kwargs = dict(root_uuid="root", curated_predicate=lambda n, no: True,
                              axis="modified", axis_direction=direction)
                assert gsp.compute_curated_high_water_mark(cache_by_id=after.nodes_by_id, **kwargs) == gsp.compute_curated_high_water_mark(cache_by_id=private, **kwargs)


def test_i2_policy_scope_o2_reordering_refresh_export_and_scry_prefix(monkeypatch, isolated_registry):
    from coherence_harness import make_boundary_capable
    from workflowy_mcp.coherence.operation_cache import cache_operation_boundary
    from workflowy_mcp.client import api_client_nexus as nexus

    root = "11111111-1111-4111-8111-111111111111"
    base = view([{"id": root, "name": "root"}, {"id": "other"},
                 {"id": "a", "parent_id": root, "priority": 50},
                 {"id": "b", "parentId": root, "priority": -1},
                 {"id": "x", "parent_id": "other"}])
    for family in (gsp.POLICY_SCOPE_TOPOLOGY, etch.EXPORT_TOPOLOGY):
        ci.index_facts(base, family)
    after = view([base.nodes_by_id[k] for k in ("x", root, "a")] + [
        {"id": "first-seen", "parent_id": "other"}, base.nodes_by_id["b"], base.nodes_by_id["other"],
    ], 2)
    facts = ci.index_facts(after, gsp.POLICY_SCOPE_TOPOLOGY)
    assert dict(facts) == dict(fresh(after, gsp.POLICY_SCOPE_TOPOLOGY))
    assert facts[root] == ("a", "b")
    with pinned(after):
        assert tpp._walk_scope_ids(after.nodes_by_id, [root]) == [root, "b", "a"]
    assert etch._project_cached_export(after.nodes_export, root, after) == etch._project_cached_export(after.nodes_export, root)
    reordered = view([base.nodes_by_id[k] for k in (root, "b", "a", "other", "x")], 3)
    assert ci.index_facts(reordered, gsp.POLICY_SCOPE_TOPOLOGY)[root] == ("b", "a")
    assert dict(ci.index_facts(reordered, gsp.POLICY_SCOPE_TOPOLOGY)) == dict(fresh(reordered, gsp.POLICY_SCOPE_TOPOLOGY))
    client = make_boundary_capable(object.__new__(server.WorkFlowyClient), nodes=list(after.nodes_export["nodes"]))
    client.get_node = AsyncMock(side_effect=AssertionError("no live root fetch"))
    monkeypatch.setattr(nexus, "_log_glimpse_to_file", lambda *a, **kw: None)

    async def scry():
        async with cache_operation_boundary(client, "i2:policy-scope:o2"):
            return await client.workflowy_scry(root, size_limit=2)

    indexed = asyncio.run(scry())
    original = etch._project_cached_export
    monkeypatch.setattr(etch, "_project_cached_export", lambda data, uid, view=None: original(data, uid))
    assert indexed == asyncio.run(scry())
    assert [r["id"] for r in indexed["children"]] == ["a"]


def test_i2_policy_scope_keeps_private_raw_ids_preorder_and_error_scope(isolated_registry):
    private = {
        "root": {"id": "root", "parentId": "z", "name": "#fixture"},
        "z": {"id": "z", "parentId": "root", "priority": 0},
        "a": {"id": "a", "parent_id": "", "parentId": "root", "priority": 0},
        "leaf": {"id": "leaf", "parentId": "a"},
        "raw-none": {"id": "None", "parentId": "root", "name": "#fixture", "createdAt": 5000},
        "below-none": {"id": "below-none", "parentId": "None", "name": "#fixture", "createdAt": 6000},
    }
    # Purge uses map keys and priority + record-id ties, not source-order ties.
    assert tpp._walk_scope_ids(private, ["root", "a"]) == ["root", "a", "leaf", "z", "raw-none"]
    # Curated uses raw record ids: literal "None" is not f8's invalid-id sentinel.
    assert gsp.compute_curated_high_water_mark(cache_by_id=private, root_uuid="root",
        curated_predicate=lambda n, no: "fixture" in n, axis="created", axis_direction="asc") == 6000
    huge = 10 ** 5000
    current = view([{"id": "root"}, {"id": "a", "parent_id": "root"}, {"id": "elsewhere"},
                    {"id": "bad", "parent_id": "elsewhere", "priority": huge}])
    ci.index_facts(current, gsp.POLICY_SCOPE_TOPOLOGY)
    with pinned(current):
        assert tpp._walk_scope_ids(current.nodes_by_id, ["root"]) == ["root", "a"]
        assert tpp._walk_scope_ids(current.nodes_by_id, ["elsewhere", "bad"]) == ["elsewhere", "bad"]


def test_i2_policy_scope_worker_uses_explicit_view(monkeypatch, isolated_registry):
    base = make_view(account_rows(80))
    ci.index_facts(base, gsp.POLICY_SCOPE_TOPOLOGY)
    after = successor(base, {"leaf-0000000": {"parentId": TARGET_ROOT, "parent_id": None}})
    monkeypatch.setattr(gsp, "pinned_view", lambda *a: pytest.fail("worker Context proof"))
    monkeypatch.setattr(tpp, "pinned_view", lambda *a: pytest.fail("worker Context proof"))

    def worker():
        return tpp._walk_scope_ids(after.nodes_by_id, [TARGET_ROOT], view=after)

    async def scenario():
        return await asyncio.to_thread(contextvars.Context().run, worker)

    assert "leaf-0000000" in asyncio.run(scenario())
    assert ci.counters_snapshot()[gsp.POLICY_SCOPE_TOPOLOGY]["fresh_builds"] == 1


@pytest.mark.parametrize("origin", ["purge", "search", "curated-slice"])
def test_i2_policy_scope_real_loop_owners_prepare_before_sync_read(monkeypatch, isolated_registry, origin):
    from test_tag_purge import _server_snapshot

    meter = Meter()
    with meter.active(monkeypatch):
        root = "22222222-2222-4222-8222-222222222222"
        source = []
        for record in account_rows(80):
            record = dict(record)
            if record["id"] == TARGET_ROOT:
                record.update(id=root, name="Target #fixture", note="needle")
            if record.get("parent_id") == TARGET_ROOT:
                record["parent_id"] = root
            source.append(record)
        base = make_view(source)
        ci.index_facts(base, gsp.POLICY_SCOPE_TOPOLOGY)
        after = successor(base, {f"leaf-{i:07d}": {"parent_id": "moved"} for i in range(80)})
        snapshot = _server_snapshot()
        context = replace(snapshot.context, cache_by_id=after.nodes_by_id, resolve_root=lambda h: h)
        snapshot = replace(snapshot, cache_by_id=after.nodes_by_id, context=context)
        monkeypatch.setattr(server, "_build_lens_stage0_snapshot", AsyncMock(return_value=snapshot))
        monkeypatch.setattr(server, "get_client", lambda: SimpleNamespace(
            _get_nodes_export_cache_nodes=lambda: after.nodes_export["nodes"]))
        original = tpp._walk_scope_ids
        seen = []

        def installed(*args, **kwargs):
            assert ci.installed_facts(after, gsp.POLICY_SCOPE_TOPOLOGY) is not None
            seen.append(True)
            return original(*args, **kwargs)

        monkeypatch.setattr(tpp, "_walk_scope_ids", installed)
        original_curated = server._compute_curated_high_water_mark

        def curated_installed(**kwargs):
            assert ci.installed_facts(after, gsp.POLICY_SCOPE_TOPOLOGY) is not None
            seen.append(True)
            return original_curated(**kwargs)

        monkeypatch.setattr(server, "_compute_curated_high_water_mark", curated_installed)
        monkeypatch.setattr(server, "_resolve_slice_group_config", AsyncMock(return_value=(
            [{"id": "grp-fixture", "name": "Fixture", "root_uuid": root, "prefixes": ["fixture"]}],
            "grp-fixture", {"auto_expand": "expand", "suppress": "suppress", "deprecated": "deprecated"}, [], {},
        )))
        async def fake_stage2(**kwargs):
            return {"success": True}

        monkeypatch.setattr(server, "_render_stage2_read", fake_stage2)
        loop_thread = threading.get_ident()

        async def scenario():
            with pinned(after):
                if origin == "purge":
                    return await server._purge_preview_impl(family="fixture", root_handle=root)
                if origin == "curated-slice":
                    return await server._glimpse_slice_group_from_cache(
                        slice_group="Fixture", as_markdown=False, output_file=None,
                        sort_by=None, sort_direction="asc", target_tab=None, since=gsp.since_from_edge("curated"),
                    )
                return await server._node_search_impl(root_handle=root, query="needle")

        answer = asyncio.run(scenario())
        assert seen and ("needle" in answer if origin == "search" else answer["success"])
        assert loop_thread not in meter.patch_threads[gsp.POLICY_SCOPE_TOPOLOGY]
        assert ci.counters_snapshot()[gsp.POLICY_SCOPE_TOPOLOGY]["fresh_builds"] == 1


def test_i2_purge_apply_prepares_the_fresh_postmutation_view(monkeypatch, isolated_registry):
    from test_tag_purge import _server_snapshot
    from workflowy_mcp.coherence.operation_cache import current_operation_cache, _OPERATION_CACHE_SNAPSHOT

    base = make_view([{"id": "root", "name": "Root #fixture"},
                      {"id": "child", "parentId": "root", "name": "Child"}])
    ci.index_facts(base, gsp.POLICY_SCOPE_TOPOLOGY)
    after = successor(base, {"root": {"name": "Root"}})
    snapshot = _server_snapshot()
    snapshot = replace(snapshot, cache_by_id=base.nodes_by_id,
                       context=replace(snapshot.context, cache_by_id=base.nodes_by_id, resolve_root=lambda h: h))
    monkeypatch.setattr(server, "_build_lens_stage0_snapshot", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(server, "_current_cache_by_id", lambda: after.nodes_by_id)
    original = tpp.plan_tag_family_purge
    verified = []

    def plan(nodes, *args, **kwargs):
        if nodes is after.nodes_by_id:
            assert ci.installed_facts(after, gsp.POLICY_SCOPE_TOPOLOGY) is not None
            verified.append(True)
        return original(nodes, *args, **kwargs)

    monkeypatch.setattr(tpp, "plan_tag_family_purge", plan)

    async def mutate(ops):
        assert ops == [{"handle": "root", "operation": "remove", "tags": ["fixture"]}]
        old = current_operation_cache()
        _OPERATION_CACHE_SNAPSHOT.set(replace(old, view=after,
            nodes_export=after.nodes_export, nodes_by_id=after.nodes_by_id))
        return {"success": True, "nodes_changed": ["root"], "results": [{"status": "committed"}]}

    monkeypatch.setattr(server, "_tag_batch_impl", mutate)

    async def scenario():
        with pinned(base):
            preview = await server._purge_preview_impl(family="fixture", root_handle="root")
            return await server._purge_apply_impl(family="fixture", root_handle="root",
                fingerprint=preview["fingerprint"], force_shared=False)

    answer = asyncio.run(scenario())
    assert answer["success"] and answer["verification"]["matched"] and verified
    assert ci.counters_snapshot()[gsp.POLICY_SCOPE_TOPOLOGY]["fresh_builds"] == 1
