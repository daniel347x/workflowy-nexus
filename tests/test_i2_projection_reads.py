"""I2 M03: reader-specific projection buckets, scoped reads and loop owners."""
from __future__ import annotations

import asyncio
import contextvars
import threading
from types import SimpleNamespace

import pytest

from workflowy_mcp import cache_index as ci, f8_slice_policy as policy, server
from workflowy_mcp.client import api_client_etch as etch
from carried_index_harness import Meter, TARGET_ROOT, account_rows, make_view, successor
from test_cache_metrics import pinned, reset_carried_facts
from test_carried_index import isolated_registry, fresh, rows, view
from test_i2_scoped_reads import assert_scoped


def project(v, *, explicit=False):
    return policy.build_selected_subtree_from_cache(
        v.nodes_by_id, TARGET_ROOT, lambda node: True,
        **({"view": v} if explicit else {}),
    )


@pytest.mark.parametrize("reader", ["phase3", "stage1"])
def test_i2_phase3_and_stage1_are_scoped_and_sensitive(monkeypatch, isolated_registry, reader):
    shapes = []
    for size in (30_000, 60_000):
        reset_carried_facts()
        meter = Meter()
        with monkeypatch.context() as mp, meter.active(mp):
            source = account_rows(size)
            source[2] = {**source[2], "name": "Target #fixture--expand"}
            base = make_view(source)
            ci.index_facts(base, policy.SELECTION_TOPOLOGY)

            def query(current):
                if reader == "stage1":
                    return policy.build_stage1_base_tree(current.nodes_by_id, TARGET_ROOT, ["fixture"])
                return policy.apply_expansion_plan_to_subtree(
                    {"id": TARGET_ROOT, "name": "Target", "note": None, "children": []},
                    {"expand": [TARGET_ROOT]}, current.nodes_by_id,
                )

            with pinned(base), meter.phase("same"):
                expected = query(base)
            after = successor(base, {"leaf-0000000": {"note": "unrelated write"}})
            ci.index_facts(after, policy.SELECTION_TOPOLOGY)
            with pinned(after), meter.phase("after"):
                assert query(after) == expected
            for phase in ("same", "after", "patch"):
                assert_scoped(meter.phase_counts(phase))
            shapes.append(tuple(meter.phase_counts(p) for p in ("same", "after", "patch")))
            original = policy.apply_expansion_plan_to_subtree

            def mutant(*args, **kwargs):
                policy._selection_children_kernel(args[2])
                return original(*args, **kwargs)

            mp.setattr(policy, "apply_expansion_plan_to_subtree", mutant)
            with pinned(after), meter.phase("mutant"):
                assert query(after) == expected
            with pytest.raises(AssertionError):
                assert_scoped(meter.phase_counts("mutant"))
    assert shapes[0] == shapes[1]


def test_i2_phase3_keeps_completed_boundary_suppression_order_and_ownership(isolated_registry):
    current = view([
        {"id": "root", "name": "Root"},
        {"id": "late", "parent_id": "root", "priority": 2, "name": "Nonmember"},
        {"id": "done", "parent_id": "root", "priority": -3, "completed": True},
        {"id": "done-child", "parent_id": "done"},
        {"id": "dock", "parent_id": "root", "priority": 0, "name": "#anchor"},
        {"id": "behind-dock", "parent_id": "dock"},
        {"id": "suppressed", "parent_id": "root", "name": "Hidden #wfy-suppress"},
        {"id": "hidden-child", "parent_id": "suppressed"},
        {"id": "early", "parent_id": "root", "priority": "bad"},
        {"id": "camel", "parentId": "root"},
        {"id": "None", "parent_id": "root"},
    ])
    ci.index_facts(current, policy.SELECTION_TOPOLOGY)
    tree = {"id": "root", "name": "Root", "note": None, "children": []}
    kwargs = dict(exclude_completed=True, boundary_predicate=lambda n: n["id"] in {"root", "dock"},
                  boundary_root_uuid="root", global_never_expand_tags=["wfy-suppress"])
    with pinned(current):
        got = policy.apply_expansion_plan_to_subtree(tree, {"expand": ["root"]}, current.nodes_by_id, **kwargs)
        private = dict(current.nodes_by_id)
        assert ci.pinned_view(private) is None
        assert got == policy.apply_expansion_plan_to_subtree(tree, {"expand": ["root"]}, private, **kwargs)
    assert [n["id"] for n in got["children"]] == ["dock", "late", "early"]
    assert got["children"][0]["children"] == []
    assert tree["children"] == [] and got is not tree
    assert policy.apply_expansion_plan_to_subtree(None, {}, private) is None


def test_i2_phase3_worker_receives_explicit_view(monkeypatch, isolated_registry):
    current = view([{"id": "root"}, {"id": "a", "parent_id": "root"}])
    ci.index_facts(current, policy.SELECTION_TOPOLOGY)
    monkeypatch.setattr(policy, "pinned_view", lambda *a: pytest.fail("worker attempted Context proof"))

    def worker():
        return policy.apply_expansion_plan_to_subtree(
            {"id": "root", "children": []}, {"expand": ["root"]}, current.nodes_by_id, view=current,
        )

    async def scenario():
        return await asyncio.to_thread(contextvars.Context().run, worker)

    assert asyncio.run(scenario())["children"][0]["id"] == "a"


def test_i2_lens_borrows_exact_map_and_keeps_private_computation(monkeypatch, isolated_registry):
    from dataclasses import replace
    from workflowy_mcp import lens_engine as le
    from workflowy_mcp.lens_spec import TagsAtom

    shapes = []
    for size in (30_000, 60_000):
        reset_carried_facts()
        meter = Meter()
        with monkeypatch.context() as mp, meter.active(mp):
            source = account_rows(size)
            source[2] = {**source[2], "name": "Target #fixture--expand"}
            base = make_view(source)
            ci.index_facts(base, policy.SELECTION_TOPOLOGY)
            ctx = le.LensEvalContext(base.nodes_by_id, lambda h: {}, lambda h: h)
            atom = TagsAtom(TARGET_ROOT, ("fixture",))
            original_evaluate = le.evaluate_lens
            phase_label = {"value": "unphased"}

            def phased_evaluate(node, context, *, resolved_atoms, view):
                with meter.phase(phase_label["value"]):
                    return original_evaluate(
                        node, context, resolved_atoms=resolved_atoms, view=view,
                    )

            mp.setattr(le, "evaluate_lens", phased_evaluate)

            async def query(context, view):
                evaluated = await le.evaluate_lens_for_read(atom, context, view=view)
                return evaluated, le.build_lens_result_tree(
                    evaluated.effective_leaf_ids, context, view=view,
                )

            phase_label["value"] = "same"
            with pinned(base), meter.phase("same"):
                expected = asyncio.run(query(ctx, base))
            private = dict(base.nodes_by_id)
            with pinned(base):
                assert ci.pinned_view(private) is None
                phase_label["value"] = "private"
                assert asyncio.run(query(replace(ctx, cache_by_id=private), None)) == expected
            after = successor(base, {"leaf-0000000": {"note": "unrelated growth"}})
            ci.index_facts(after, policy.SELECTION_TOPOLOGY)
            phase_label["value"] = "after"
            with pinned(after), meter.phase("after"):
                assert asyncio.run(
                    query(replace(ctx, cache_by_id=after.nodes_by_id), after)
                ) == expected
            for phase in ("same", "after", "patch"):
                assert_scoped(meter.phase_counts(phase))
            shapes.append(tuple(meter.phase_counts(p) for p in ("same", "after", "patch")))

            def mutant(node, context, *, resolved_atoms, view):
                with meter.phase(phase_label["value"]):
                    dict(context.cache_by_id.items())
                    return original_evaluate(
                        node, context, resolved_atoms=resolved_atoms, view=view,
                    )

            mp.setattr(le, "evaluate_lens", mutant)
            phase_label["value"] = "mutant"
            with pinned(base), meter.phase("mutant"):
                assert asyncio.run(query(ctx, base)) == expected
            with pytest.raises(AssertionError):
                assert_scoped(meter.phase_counts("mutant"))
    assert shapes[0] == shapes[1]


def test_i2_lens_real_loop_owner_prepares_before_evaluation(monkeypatch, isolated_registry):
    from test_lightning_rod_render_lens import _fixture_state, _install_context_and_tail, _union_lens
    from workflowy_mcp.mcp_api_registry import dispatch_operation

    meter = Meter()
    with meter.active(monkeypatch):
        cache, groups = _fixture_state()
        base = make_view(account_rows(80) + list(cache.values()))
        ci.index_facts(base, policy.SELECTION_TOPOLOGY)
        after = successor(base, {f"leaf-{i:07d}": {"priority": -1} for i in range(80)})
        calls = _install_context_and_tail(monkeypatch, after.nodes_by_id, groups)
        original = server.evaluate_lens_for_read
        seen = []

        async def installed(*args, **kwargs):
            assert ci.installed_facts(after, policy.SELECTION_TOPOLOGY) is not None
            seen.append(True)
            return await original(*args, **kwargs)

        monkeypatch.setattr(server, "evaluate_lens_for_read", installed)
        loop_thread = threading.get_ident()

        async def scenario():
            with pinned(after):
                return await dispatch_operation(server.build_slice_group_registry(), "render", {
                    "lens": _union_lens(), "as_markdown": False,
                })

        assert asyncio.run(scenario())["success"] and seen and calls
        assert loop_thread not in meter.patch_threads[policy.SELECTION_TOPOLOGY]
        assert ci.counters_snapshot()[policy.SELECTION_TOPOLOGY]["fresh_builds"] == 1


def test_i2_projection_flat_across_account_doubling(monkeypatch, isolated_registry):
    shapes = []
    for size in (30_000, 60_000):
        reset_carried_facts()
        meter = Meter()
        with monkeypatch.context() as mp, meter.active(mp):
            base = make_view(account_rows(size))
            ci.index_facts(base, policy.SELECTION_TOPOLOGY)
            with pinned(base), meter.phase("same"):
                expected = project(base)
            after = successor(base, {"leaf-0000000": {"note": "unrelated write"}})
            ci.index_facts(after, policy.SELECTION_TOPOLOGY)
            with pinned(after), meter.phase("after"):
                assert project(after) == expected
            for phase in ("same", "after", "patch"):
                assert_scoped(meter.phase_counts(phase))
            assert meter.phase_counts("same")["map_lookup"] < 100
            shapes.append(tuple(meter.phase_counts(p) for p in ("same", "after", "patch")))
    assert shapes[0] == shapes[1]


def test_i2_projection_cell_rejects_planted_old_construction(monkeypatch, isolated_registry):
    meter = Meter()
    with meter.active(monkeypatch):
        v = make_view(account_rows(80))
        ci.index_facts(v, policy.SELECTION_TOPOLOGY)
        with pinned(v), meter.phase("control"):
            expected = project(v)
        assert_scoped(meter.phase_counts("control"))
        original = policy.build_selected_subtree_from_cache

        def mutant(*args, **kwargs):
            policy._selection_children_kernel(args[0])
            return original(*args, **kwargs)

        monkeypatch.setattr(policy, "build_selected_subtree_from_cache", mutant)
        with pinned(v), meter.phase("mutant"):
            assert project(v) == expected
        with pytest.raises(AssertionError):
            assert_scoped(meter.phase_counts("mutant"))


@pytest.mark.parametrize("mutation", range(1, 9))
def test_i2_selection_ci_equiv_rm1_rm8_and_multi_view(isolated_registry, mutation):
    source = rows() + [
        {"id": "masked", "parent_id": "", "parentId": "root"},
        {"id": "camel", "parentId": "root", "priority": -10},
        {"id": "missing", "parent_id": "root"},
        {"id": "tie", "parent_id": "root", "priority": 0},
        {"id": "orphan", "parent_id": "absent"},
        {"id": "nonnumeric", "parent_id": "root", "priority": "bad"},
        {"id": "None", "parent_id": "root"},
    ]
    base = view(source)
    ci.index_facts(base, policy.SELECTION_TOPOLOGY)
    changed = list(base.nodes_export["nodes"])
    if mutation in (1, 6):
        changed[2] = {**changed[2], "note": "AST_QUALNAME: mapped\n" + "growth" * 600}
    elif mutation == 2:
        changed[2] = {**changed[2], "priority": -1}
    elif mutation == 3:
        changed[2] = {**changed[2], "parent_id": "other"}
    elif mutation == 4:
        changed.extend({"id": f"added-{i}", "parent_id": "root"} for i in range(20))
    elif mutation == 5:
        changed = [r for r in changed if r["id"] not in {"n001", "n009", "n017"}]
    elif mutation == 7:
        changed = [dict(r) for r in reversed(changed)]
    else:
        changed.append({"id": "absent", "name": "planted parent"})
    for epoch, current in enumerate((changed, [*changed, {"id": "last", "parent_id": "masked"}]), 2):
        after = view(current, epoch)
        carried = ci.index_facts(after, policy.SELECTION_TOPOLOGY)
        assert dict(carried) == dict(fresh(after, policy.SELECTION_TOPOLOGY))
        assert dict(carried.sibling_ranks) == dict(fresh(after, policy.SELECTION_TOPOLOGY).sibling_ranks)
        assert dict(carried.sibling_ranks) == {
            uid: rank for ids in carried.values() for rank, uid in enumerate(ids)
        }
        with pinned(after):
            expected = policy.build_selected_subtree_from_cache(after.nodes_by_id, "root", lambda n: True)
            private = dict(after.nodes_by_id)
            assert ci.pinned_view(private) is None
            assert policy.build_selected_subtree_from_cache(private, "root", lambda n: True) == expected
        assert "camel" not in carried.get("root", ())
        assert carried[""] == ("masked",)
        assert carried["absent"] == ("orphan",)


def test_i2_selection_o2_reordering_refresh_keeps_stable_ties_and_export_prefix(monkeypatch, isolated_registry):
    from coherence_harness import make_boundary_capable
    from workflowy_mcp.coherence.operation_cache import cache_operation_boundary
    from workflowy_mcp.client import api_client_nexus as nexus
    from unittest.mock import AsyncMock

    root = "11111111-1111-4111-8111-111111111111"
    base = view([
        {"id": root, "name": "root"}, {"id": "other"},
        {"id": "a", "parent_id": root, "priority": 0},
        {"id": "b", "parent_id": root, "priority": 0},
        {"id": "x", "parent_id": "other"},
    ])
    for family in (policy.SELECTION_TOPOLOGY, etch.EXPORT_TOPOLOGY):
        ci.index_facts(base, family)
    # A refresh moves unrelated rows across parents, while root's raw sibling
    # order is unchanged; the first-seen child precedes a bridge-appended row.
    after = view([base.nodes_by_id[k] for k in ("x", root, "a")] + [
        {"id": "first-seen", "parent_id": "other"},
        base.nodes_by_id["b"], base.nodes_by_id["other"],
    ], 2)
    assert dict(ci.index_facts(after, policy.SELECTION_TOPOLOGY)) == dict(fresh(after, policy.SELECTION_TOPOLOGY))
    assert dict(ci.index_facts(after, policy.SELECTION_TOPOLOGY).sibling_ranks) == dict(
        fresh(after, policy.SELECTION_TOPOLOGY).sibling_ranks)
    assert ci.index_facts(after, policy.SELECTION_TOPOLOGY)[root] == ("a", "b")
    assert etch._project_cached_export(after.nodes_export, root, after) == etch._project_cached_export(after.nodes_export, root)
    reversed_ties = view([base.nodes_by_id[k] for k in (root, "b", "a", "other", "x")], 3)
    assert ci.index_facts(reversed_ties, policy.SELECTION_TOPOLOGY)[root] == ("b", "a")
    assert dict(ci.index_facts(reversed_ties, policy.SELECTION_TOPOLOGY)) == dict(fresh(reversed_ties, policy.SELECTION_TOPOLOGY))
    assert dict(ci.index_facts(reversed_ties, policy.SELECTION_TOPOLOGY).sibling_ranks) == dict(
        fresh(reversed_ties, policy.SELECTION_TOPOLOGY).sibling_ranks)
    assert ci.index_facts(reversed_ties, policy.SELECTION_TOPOLOGY).sibling_ranks["b"] == 0
    assert ci.index_facts(reversed_ties, policy.SELECTION_TOPOLOGY).sibling_ranks["a"] == 1
    client = make_boundary_capable(object.__new__(server.WorkFlowyClient), nodes=list(after.nodes_export["nodes"]))
    client.get_node = AsyncMock(side_effect=AssertionError("no live root fetch"))
    monkeypatch.setattr(nexus, "_log_glimpse_to_file", lambda *a, **kw: None)

    async def scry():
        async with cache_operation_boundary(client, "i2:selection:o2"):
            return await client.workflowy_scry(root, size_limit=2)

    indexed = asyncio.run(scry())
    original = etch._project_cached_export
    monkeypatch.setattr(etch, "_project_cached_export", lambda data, uid, view=None: original(data, uid))
    assert indexed == asyncio.run(scry())
    assert [r["id"] for r in indexed["children"]] == ["a"]


def test_i2_projection_worker_uses_explicit_view_without_context(monkeypatch, isolated_registry):
    meter = Meter()
    with meter.active(monkeypatch):
        base = make_view(account_rows(80))
        ci.index_facts(base, policy.SELECTION_TOPOLOGY)
        after = successor(base, {"target-a": {"priority": -10}})
        loop_thread = threading.get_ident()
        original = policy.pinned_view

        def loop_only(*args):
            assert threading.get_ident() == loop_thread, "worker tried a Context proof"
            return original(*args)

        monkeypatch.setattr(policy, "pinned_view", loop_only)

        async def scenario():
            with pinned(after):
                return await asyncio.to_thread(contextvars.Context().run, project, after, explicit=True)

        answer = asyncio.run(scenario())
        assert answer["id"] == TARGET_ROOT
        assert loop_thread not in meter.patch_threads[policy.SELECTION_TOPOLOGY]
        assert ci.counters_snapshot()[policy.SELECTION_TOPOLOGY]["fresh_builds"] == 1


@pytest.mark.parametrize("origin", ["raw", "tags"])
def test_i2_projection_real_loop_owners_prepare_heavy_facts(monkeypatch, isolated_registry, origin):
    meter = Meter()
    with meter.active(monkeypatch):
        source = account_rows(80)
        source[2] = {**source[2], "name": "Target #fixture"}
        base = make_view(source)
        ci.index_facts(base, policy.SELECTION_TOPOLOGY)
        after = successor(base, {f"leaf-{i:07d}": {"priority": -1} for i in range(80)})
        loop_thread = threading.get_ident()
        monkeypatch.setattr(server, "get_client", lambda: SimpleNamespace(
            _get_nodes_export_cache_nodes=lambda: after.nodes_export["nodes"]))
        original = policy.build_selected_subtree_from_cache
        seen = []

        def installed(*args, **kwargs):
            assert ci.installed_facts(after, policy.SELECTION_TOPOLOGY) is not None
            seen.append(True)
            return original(*args, **kwargs)

        monkeypatch.setattr(policy, "build_selected_subtree_from_cache", installed)
        monkeypatch.setattr(server, "build_selected_subtree_from_cache", installed)

        async def fake_stage2(**kwargs):
            return {"success": True}

        monkeypatch.setattr(server, "_render_stage2_read", fake_stage2)

        async def scenario():
            with pinned(after):
                if origin == "raw":
                    return await server._glimpse_root_uuid_from_cache(
                        root_uuid=TARGET_ROOT, as_markdown=True, output_file=None,
                        sort_by=None, sort_direction="asc")
                return await server._lightning_rod_from_cache(
                    mode="render_tags", root_uuid=TARGET_ROOT, tags=["fixture"])

        assert asyncio.run(scenario())["success"] and seen
        assert loop_thread not in meter.patch_threads[policy.SELECTION_TOPOLOGY]
        assert ci.counters_snapshot()[policy.SELECTION_TOPOLOGY]["fresh_builds"] == 1


def test_i2_nonrepository_lens_demands_no_unused_projection_family(monkeypatch, isolated_registry):
    from test_lightning_rod_render_lens import _fixture_state, _install_context_and_tail, _union_lens
    from workflowy_mcp.mcp_api_registry import dispatch_operation

    cache, groups = _fixture_state()
    calls = _install_context_and_tail(monkeypatch, cache, groups)

    preparations = []
    original = server.prepare_selection_topology

    async def prepared(*args, **kwargs):
        preparations.append(args[0])
        return await original(*args, **kwargs)

    monkeypatch.setattr(server, "prepare_selection_topology", prepared)
    answer = asyncio.run(dispatch_operation(
        server.build_slice_group_registry(), "render", {"lens": _union_lens(), "as_markdown": False},
    ))
    assert answer["success"] and calls
    # C2b now needs this family for Phase 1/3; the nonrepository Stage-2
    # tail must still make NO extra demand for an already-projected lens.
    assert len(preparations) == 1 and preparations[0] is cache


def test_i2_repository_projection_scoped_and_sensitive(monkeypatch, isolated_registry):
    from test_repository_view import rv_rows, rv_forest
    from workflowy_mcp.client.api_client_nexus import WorkFlowyClientNexus

    shapes = []
    for size in (30_000, 60_000):
        reset_carried_facts()
        meter = Meter()
        with monkeypatch.context() as mp, meter.active(mp):
            base = make_view(account_rows(size) + rv_rows())
            ci.index_facts(base, policy.SELECTION_TOPOLOGY)

            def query(current):
                return WorkFlowyClientNexus._repository_view_forest(
                    rv_forest(), cache_by_id=current.nodes_by_id,
                    cache_view=current, headings_only=False,
                )

            with pinned(base), meter.phase("same"):
                expected = query(base)
            assert expected[0] and expected[3] is None
            after = successor(base, {"leaf-0000000": {"note": "unrelated growth"}})
            ci.index_facts(after, policy.SELECTION_TOPOLOGY)
            with pinned(after), meter.phase("after"):
                assert query(after) == expected
            for phase in ("same", "after", "patch"):
                assert_scoped(meter.phase_counts(phase))
            shapes.append(tuple(meter.phase_counts(p) for p in ("same", "after", "patch")))
            original = policy.build_selected_subtree_from_cache

            def mutant(*args, **kwargs):
                policy._selection_children_kernel(args[0])
                return original(*args, **kwargs)

            mp.setattr(policy, "build_selected_subtree_from_cache", mutant)
            with pinned(after), meter.phase("mutant"):
                assert query(after) == expected
            with pytest.raises(AssertionError):
                assert_scoped(meter.phase_counts("mutant"))
    assert shapes[0] == shapes[1]


def assert_known_set_scoped(counts):
    assert_scoped(counts)
    # A bucket lookup alone is not enough: walking a wide LCA's unrelated
    # descendants still parses records without iterating the account map.
    assert counts["map_lookup"] < 512 and counts["field_reads"] < 1000, counts


def test_i2_lens_wider_lca_known_set_flat_and_sensitive(monkeypatch, isolated_registry):
    from test_merge_lens_persist import _snapshot
    from workflowy_mcp import lens_engine as le
    from workflowy_mcp.lens_spec import MergeNode, SubtreeAtom
    from carried_index_harness import UUID_A

    selected = {"leaf-0000000", UUID_A}
    recipe = MergeNode("union", tuple(SubtreeAtom(uid, "all") for uid in sorted(selected)))
    shapes = []
    for size in (30_000, 60_000):
        reset_carried_facts()
        meter = Meter()
        with monkeypatch.context() as mp, meter.active(mp):
            base = make_view(account_rows(size))
            ci.index_facts(base, policy.SELECTION_TOPOLOGY)
            original_evaluate = le.evaluate_lens
            phase_label = {"value": "unphased"}

            def phased_evaluate(node, context, *, resolved_atoms, view):
                with meter.phase(phase_label["value"]):
                    return original_evaluate(
                        node, context, resolved_atoms=resolved_atoms, view=view,
                    )

            mp.setattr(le, "evaluate_lens", phased_evaluate)

            async def query(nodes, view):
                ctx = _snapshot(nodes).context
                evaluation = await le.evaluate_lens_for_read(recipe, ctx, view=view)
                return evaluation, le.build_lens_result_tree(
                    evaluation.effective_leaf_ids, ctx, view=view,
                )

            expected = asyncio.run(query(dict(base.nodes_by_id), None))  # private, unchanged scoped computation
            assert expected[1].root_uuid == "account-root"  # LCA encloses ALL unrelated nodes
            phase_label["value"] = "same"
            with pinned(base), meter.phase("same"):
                assert asyncio.run(query(base.nodes_by_id, base)) == expected
            after = successor(base, {"leaf-0000001": {"note": "unrelated growth"}})
            ci.index_facts(after, policy.SELECTION_TOPOLOGY)
            phase_label["value"] = "after"
            with pinned(after), meter.phase("after"):
                answer = asyncio.run(query(after.nodes_by_id, after))
                assert answer == expected
            answer[1].tree["name"] = "owned shadow"
            assert after.nodes_by_id["account-root"]["name"] == "Account root"
            for phase in ("same", "after", "patch"):
                assert_known_set_scoped(meter.phase_counts(phase))
            shapes.append(tuple(meter.phase_counts(phase) for phase in ("same", "after", "patch")))
            original = le.build_selected_subtree_from_cache

            def rediscover(*args, **kwargs):
                kwargs.pop("known_member_ids")  # the actual old wider-LCA traversal
                return original(*args, **kwargs)

            mp.setattr(le, "build_selected_subtree_from_cache", rediscover)
            phase_label["value"] = "mutant"
            with pinned(after), meter.phase("mutant"):
                assert asyncio.run(query(after.nodes_by_id, after)) == expected
            with pytest.raises(AssertionError):
                assert_known_set_scoped(meter.phase_counts("mutant"))
    assert shapes[0] == shapes[1]


@pytest.mark.parametrize("exclude_completed", [False, True])
@pytest.mark.parametrize("boundary", [False, True])
@pytest.mark.parametrize("max_depth", [None, 1])
def test_i2_known_set_keeps_full_bucket_order_seals_and_private_maps(
    isolated_registry, exclude_completed, boundary, max_depth,
):
    # NaN sort order is not a total numeric order. Sorting a selected subset
    # again can differ from its order in the full bucket; carried ranks keep
    # the exact original stable-sort result instead.
    current = make_view([
        {"id": "root", "completed": True},
        {"id": "b", "parent_id": "root", "priority": 5},
        {"id": "nan", "parent_id": "root", "priority": float("nan")},
        {"id": "a", "parent_id": "root", "priority": 0, "completed": True},
        {"id": "x", "parent_id": "a"},
        {"id": "None", "parent_id": "root"},
        {"id": "camel", "parentId": "root"},
        {"id": "empty", "parent_id": "", "parentId": "root"},
    ])
    ci.index_facts(current, policy.SELECTION_TOPOLOGY)
    known = {"b", "x", "None", "camel", "empty"}
    predicate = lambda node: str(node.get("id") or "") in known
    kwargs = {"exclude_completed": exclude_completed, "max_depth": max_depth,
              "boundary_predicate": (lambda node: node["id"] == "a") if boundary else None}
    private = dict(current.nodes_by_id)
    expected = policy.build_selected_subtree_from_cache(private, "root", predicate, **kwargs)
    with pinned(current):
        assert policy.build_selected_subtree_from_cache(current.nodes_by_id, "root", predicate,
            known_member_ids=known, **kwargs) == expected
        assert policy.build_selected_subtree_from_cache(private, "root", predicate,
            known_member_ids=known, **kwargs) == expected
        assert ci.pinned_view(private) is None


def test_i2_known_set_ends_root_cycle_and_explicit_worker(monkeypatch, isolated_registry):
    cycle = make_view([{"id": "root", "parent_id": "child"},
                       {"id": "child", "parent_id": "root"}])
    ci.index_facts(cycle, policy.SELECTION_TOPOLOGY)
    with pinned(cycle):
        # CF-73: the collector's visited set ends a root cycle instead of
        # recursing until RecursionError.
        tree = policy.build_selected_subtree_from_cache(cycle.nodes_by_id, "root", lambda n: True,
            known_member_ids={"root"})
        assert tree is not None and tree["id"] == "root"
    current = make_view(account_rows(80))
    ci.index_facts(current, policy.SELECTION_TOPOLOGY)
    monkeypatch.setattr(policy, "pinned_view", lambda *a: pytest.fail("worker Context proof"))
    before = ci.counters_snapshot()

    async def worker():
        return await asyncio.to_thread(contextvars.Context().run, lambda:
            policy.build_selected_subtree_from_cache(current.nodes_by_id, TARGET_ROOT,
                lambda n: n["id"] == "target-a", view=current, known_member_ids={"target-a"}))

    result = asyncio.run(worker())
    assert result["id"] == TARGET_ROOT and [n["id"] for n in result["children"]] == ["target-a"]
    assert ci.counters_snapshot() == before
