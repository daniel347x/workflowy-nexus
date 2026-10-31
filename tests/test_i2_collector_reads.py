"""I2 C2a: scoped raw-order collectors, their loop owners and folder worker."""
from __future__ import annotations

import asyncio
import contextvars
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from workflowy_mcp import beacon_integrity as bi, cache_index as ci, f8_slice_policy as policy, server
from workflowy_mcp.client import api_client_etch as etch
from carried_index_harness import Meter, TARGET_ROOT, account_rows, make_view, successor
from test_cache_metrics import pinned, reset_carried_facts
from test_carried_index import isolated_registry, fresh, rows, view
from test_i2_scoped_reads import assert_scoped


def collect(current, kind, *, explicit=False):
    args = {"view": current} if explicit else {}
    if kind == "gather":
        return policy.gather_tags_in_subtree(current.nodes_by_id, TARGET_ROOT, **args)
    if kind == "deprecated":
        return policy.collect_deprecated_variant_tags(current.nodes_by_id, TARGET_ROOT, ["fixture"], **args)
    return policy.collect_subtree_ids(current.nodes_by_id, [TARGET_ROOT], **args)


@pytest.mark.parametrize("kind", ["gather", "deprecated", "descendants"])
def test_i2_collectors_flat_and_sensitive(monkeypatch, isolated_registry, kind):
    shapes = []
    for size in (30_000, 60_000):
        reset_carried_facts()
        meter = Meter()
        with monkeypatch.context() as mp, meter.active(mp):
            source = account_rows(size)
            source[2] = {**source[2], "name": "Target #fixture-mid--deprecated"}
            base = make_view(source)
            ci.index_facts(base, policy.COLLECTOR_TOPOLOGY)
            with pinned(base), meter.phase("same"):
                expected = collect(base, kind)
            after = successor(base, {"leaf-0000000": {"note": "unrelated write"}})
            ci.index_facts(after, policy.COLLECTOR_TOPOLOGY)
            with pinned(after), meter.phase("after"):
                assert collect(after, kind) == expected
            for phase in ("same", "after", "patch"):
                assert_scoped(meter.phase_counts(phase))
            shapes.append(tuple(meter.phase_counts(p) for p in ("same", "after", "patch")))
            name = {"gather": "gather_tags_in_subtree", "deprecated": "collect_deprecated_variant_tags",
                    "descendants": "collect_subtree_ids"}[kind]
            original = getattr(policy, name)

            def mutant(*args, **kwargs):
                policy._collector_children_kernel(args[0])
                return original(*args, **kwargs)

            mp.setattr(policy, name, mutant)
            with pinned(after), meter.phase("mutant"):
                assert collect(after, kind) == expected
            with pytest.raises(AssertionError):
                assert_scoped(meter.phase_counts("mutant"))
    assert shapes[0] == shapes[1]


@pytest.mark.parametrize("mutation", range(1, 9))
def test_i2_collector_ci_equiv_rm1_rm8_and_multi_view(isolated_registry, mutation):
    base = view(rows() + [
        {"id": "masked", "parent_id": "", "parentId": "root"},
        {"id": "camel", "parentId": "root", "priority": -10},
        {"id": "missing", "parent_id": "root"},
        {"id": "nonnumeric", "parent_id": "root", "priority": "bad"},
        {"id": "tie", "parent_id": "root", "priority": 0},
        {"id": "orphan", "parent_id": "absent"},
        {"id": "None", "parent_id": "root"},
    ])
    ci.index_facts(base, policy.COLLECTOR_TOPOLOGY)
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
        facts = ci.index_facts(after, policy.COLLECTOR_TOPOLOGY)
        assert dict(facts) == dict(fresh(after, policy.COLLECTOR_TOPOLOGY))
        assert "camel" not in facts.get("root", ())
        assert facts[""] == ("masked",)
        assert facts["absent"] == ("orphan",)
        with pinned(after):
            private = dict(after.nodes_by_id)
            assert ci.pinned_view(private) is None
            for fn, args in (
                (policy.gather_tags_in_subtree, ("root",)),
                (policy.collect_deprecated_variant_tags, ("root", ["fixture"])),
                (policy.collect_subtree_ids, (["root"],)),
            ):
                assert fn(after.nodes_by_id, *args) == fn(private, *args)


def test_i2_collector_o2_reordering_refresh_export_and_scry_prefix(monkeypatch, isolated_registry):
    from coherence_harness import make_boundary_capable
    from workflowy_mcp.coherence.operation_cache import cache_operation_boundary
    from workflowy_mcp.client import api_client_nexus as nexus

    root = "11111111-1111-4111-8111-111111111111"
    base = view([{"id": root, "name": "root"}, {"id": "other"},
                 {"id": "a", "parent_id": root, "priority": 50},
                 {"id": "b", "parent_id": root, "priority": -1},
                 {"id": "x", "parent_id": "other"}])
    for family in (policy.COLLECTOR_TOPOLOGY, etch.EXPORT_TOPOLOGY):
        ci.index_facts(base, family)
    after = view([base.nodes_by_id[k] for k in ("x", root, "a")] + [
        {"id": "first-seen", "parent_id": "other"},
        base.nodes_by_id["b"], base.nodes_by_id["other"],
    ], 2)
    facts = ci.index_facts(after, policy.COLLECTOR_TOPOLOGY)
    assert dict(facts) == dict(fresh(after, policy.COLLECTOR_TOPOLOGY))
    assert facts[root] == ("a", "b")  # RAW, not selection's priority order.
    assert etch._project_cached_export(after.nodes_export, root, after) == etch._project_cached_export(after.nodes_export, root)
    reordered = view([base.nodes_by_id[k] for k in (root, "b", "a", "other", "x")], 3)
    assert ci.index_facts(reordered, policy.COLLECTOR_TOPOLOGY)[root] == ("b", "a")
    assert dict(ci.index_facts(reordered, policy.COLLECTOR_TOPOLOGY)) == dict(fresh(reordered, policy.COLLECTOR_TOPOLOGY))
    client = make_boundary_capable(object.__new__(server.WorkFlowyClient), nodes=list(after.nodes_export["nodes"]))
    client.get_node = AsyncMock(side_effect=AssertionError("no live root fetch"))
    monkeypatch.setattr(nexus, "_log_glimpse_to_file", lambda *a, **kw: None)

    async def scry():
        async with cache_operation_boundary(client, "i2:collector:o2"):
            return await client.workflowy_scry(root, size_limit=2)

    indexed = asyncio.run(scry())
    original = etch._project_cached_export
    monkeypatch.setattr(etch, "_project_cached_export", lambda data, uid, view=None: original(data, uid))
    assert indexed == asyncio.run(scry())
    assert [r["id"] for r in indexed["children"]] == ["a"]


def test_i2_collectors_keep_raw_record_ids_boundaries_and_cycles(isolated_registry):
    private = {
        "root": {"id": "root", "name": "Root #base"},
        "alias": {"id": "real", "parent_id": "root", "name": "Alias #not-read"},
        "real": {"id": "real", "name": "Real #fixture-mid--deprecated", "note": "#note"},
        "none": {"id": None, "parent_id": "root", "name": "#not-read"},
        "dock": {"id": "dock", "parent_id": "root", "name": "Dock #anchor"},
        "hidden": {"id": "hidden", "parent_id": "dock", "name": "Hidden #hidden"},
        "suppressed": {"id": "suppressed", "parent_id": "root", "name": "Stop #wfy-suppress"},
        "completed": {"id": "completed", "parent_id": "root", "completed": True, "name": "#done"},
    }
    assert policy.gather_tags_in_subtree(private, "absent") is None
    assert policy.gather_tags_in_subtree({"root": {"id": "root"}}, "root") == []
    answer = policy.gather_tags_in_subtree(private, "root", boundary_predicate=lambda n: n["id"] == "dock")
    assert "hidden" not in answer and "anchor" in answer and "note" in answer
    assert "not-read" not in answer
    assert "note" not in policy.gather_tags_in_subtree(private, "root", match_scope="name")
    assert policy.collect_deprecated_variant_tags(private, "root", ["fixture"]) == {"fixture": ["fixture-mid--deprecated"]}
    descendants = policy.collect_subtree_ids(private, ["root"], suppress_tags=["wfy-suppress"])
    assert "real" in descendants and "hidden" in descendants and "completed" in descendants
    assert "suppressed" not in descendants and "root" not in descendants
    cycle = {"root": {"id": "root", "parent_id": "child"},
             "child": {"id": "child", "parent_id": "root"}}
    assert policy.collect_subtree_ids(cycle, ["root"]) == {"child", "root"}
    for fn, args in ((policy.gather_tags_in_subtree, ("root",)),
                     (policy.collect_deprecated_variant_tags, ("root", ["fixture"]))):
        with pytest.raises(RecursionError):
            fn(cycle, *args)


def test_i2_collector_worker_uses_explicit_view_and_folder_scope(monkeypatch, isolated_registry, tmp_path):
    meter = Meter()
    with meter.active(monkeypatch):
        source = account_rows(80)
        source[2] = {**source[2], "note": f"Root: {tmp_path}"}
        base = make_view(source)
        ci.index_facts(base, policy.COLLECTOR_TOPOLOGY)
        after = successor(base, {"target-a": {"parent_id": TARGET_ROOT}})
        loop_thread = threading.get_ident()
        original = policy.pinned_view

        def loop_only(*args):
            assert threading.get_ident() == loop_thread, "worker tried a copied Context proof"
            return original(*args)

        monkeypatch.setattr(policy, "pinned_view", loop_only)

        def worker():
            with meter.phase("worker-read"):
                return bi.collect_mapped_beacon_files(after.nodes_by_id, TARGET_ROOT, view=after)

        async def scenario():
            with pinned(after):
                return await asyncio.to_thread(contextvars.Context().run, worker)

        answer = asyncio.run(scenario())
        assert answer["files"] == answer["missing"] == []
        assert_scoped(meter.phase_counts("worker-read"))
        assert loop_thread not in meter.patch_threads[policy.COLLECTOR_TOPOLOGY]
        assert ci.counters_snapshot()[policy.COLLECTOR_TOPOLOGY]["fresh_builds"] == 1


def test_i2_gather_real_loop_owner_awaits_heavy_carry(monkeypatch, isolated_registry):
    meter = Meter()
    with meter.active(monkeypatch):
        base = make_view(account_rows(80))
        ci.index_facts(base, policy.COLLECTOR_TOPOLOGY)
        after = successor(base, {f"leaf-{i:07d}": {"parent_id": "other"} for i in range(80)})
        ci.index_facts(after, "identity")
        monkeypatch.setattr(server, "get_client", lambda: SimpleNamespace(
            _get_nodes_export_cache_nodes=lambda: after.nodes_export["nodes"]))
        original = policy.gather_tags_in_subtree
        seen = []

        def installed(*args, **kwargs):
            assert ci.installed_facts(after, policy.COLLECTOR_TOPOLOGY) is not None
            seen.append(True)
            return original(*args, **kwargs)

        monkeypatch.setattr(server, "gather_tags_in_subtree", installed)
        loop_thread = threading.get_ident()

        async def scenario():
            with pinned(after):
                return await server._lightning_rod_from_cache(mode="gather", root_uuid=TARGET_ROOT)

        assert asyncio.run(scenario())["success"] and seen
        assert loop_thread not in meter.patch_threads[policy.COLLECTOR_TOPOLOGY]
        assert ci.counters_snapshot()[policy.COLLECTOR_TOPOLOGY]["fresh_builds"] == 1
