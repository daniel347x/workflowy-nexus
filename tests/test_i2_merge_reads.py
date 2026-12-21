"""I2 C2d: merge compiler scope, private simulations and fresh verification."""
from __future__ import annotations

import asyncio
import contextvars
import threading
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from carried_index_harness import Meter, TARGET_ROOT, UUID_A, account_rows, make_view, successor
from test_cache_metrics import pinned, reset_carried_facts
from test_carried_index import isolated_registry
from test_i2_scoped_reads import assert_scoped
from workflowy_mcp import cache_index as ci, f8_slice_policy as f8, merge_slice_groups_policy as merge, server


LEAVES = {"target-a", UUID_A}
SCOPE = {TARGET_ROOT, "target-a", "target-b", "target-c", UUID_A,
         "abcdef01-2222-4222-8222-222222222222"}


def warm(v):
    for family in (f8.COLLECTOR_TOPOLOGY, f8.SELECTION_TOPOLOGY):
        ci.index_facts(v, family)


def read(nodes, kind, *, view=...):
    if kind == "cover":
        return merge.compute_merge_full_cover(nodes, [TARGET_ROOT], LEAVES, set(), view=view)
    if kind == "plan":
        return merge.compute_merge_tag_plan(nodes, LEAVES, TARGET_ROOT,
            target_tag="joined", expand_postfix_word="expand", view=view)
    if kind == "collisions":
        return merge.find_tag_family_collisions(nodes, [TARGET_ROOT], "joined",
            postfix_words=["expand", "suppress", "deprecated"], view=view)
    if kind == "overlay":
        return merge.build_merge_overlay_cache(nodes, [], list(LEAVES), "joined", "expand",
            start_ids=[TARGET_ROOT], view=view)
    if kind == "simulate":
        return merge.simulate_merge_projection(nodes, [TARGET_ROOT], "joined", view=view)
    return merge.verify_merge_projection(nodes, [TARGET_ROOT], "joined", {TARGET_ROOT}, view=view)


@pytest.mark.parametrize("kind", ["cover", "plan", "collisions", "overlay", "simulate", "verify"])
def test_i2_merge_reads_flat_and_actual_reader_mutants(monkeypatch, isolated_registry, kind):
    shapes = []
    for size in (30_000, 60_000):
        reset_carried_facts()
        meter = Meter()
        with monkeypatch.context() as mp, meter.active(mp):
            base = make_view(account_rows(size))
            warm(base)
            private = dict(base.nodes_by_id)
            expected = read(private, kind, view=None)
            if kind == "overlay":
                expected = {key: value for key, value in expected.items() if key in SCOPE}
            with pinned(base), meter.phase("same"):
                actual = read(base.nodes_by_id, kind)
            assert actual == expected
            if kind == "overlay":
                assert set(actual) == SCOPE and ci.pinned_view(actual) is None
                assert "#joined" not in (base.nodes_by_id["target-a"]["name"] or "")
                actual.clear()  # the owned container cannot alter source facts
            after = successor(base, {"leaf-0000000": {"note": "unrelated growth"}})
            warm(after)
            with pinned(after), meter.phase("after"):
                assert read(after.nodes_by_id, kind) == expected
            for phase in ("same", "after", "patch"):
                assert_scoped(meter.phase_counts(phase))
            shapes.append(tuple(meter.phase_counts(phase) for phase in ("same", "after", "patch")))
            name = {"cover": "compute_merge_full_cover", "plan": "compute_merge_tag_plan",
                    "collisions": "find_tag_family_collisions", "overlay": "build_merge_overlay_cache",
                    "simulate": "simulate_merge_projection", "verify": "verify_merge_projection"}[kind]
            original = getattr(merge, name)

            def mutant(nodes, *args, **kwargs):
                dict(nodes.items())  # the routed body's old account construction
                return original(nodes, *args, **kwargs)

            mp.setattr(merge, name, mutant)
            with pinned(after), meter.phase("mutant"):
                assert read(after.nodes_by_id, kind) == expected
            with pytest.raises(AssertionError):
                assert_scoped(meter.phase_counts("mutant"))
    assert shapes[0] == shapes[1]


def test_i2_merge_keeps_record_ids_root_ties_descendant_order_and_seals(isolated_registry):
    nodes = {
        "z": {"id": "z", "priority": 0},
        "a": {"id": "a", "priority": 0},
        "zb": {"id": "zb", "parent_id": "z", "priority": "bad", "name": "B #joined"},
        "za": {"id": "za", "parent_id": "z", "name": "A #joined"},
        "not-merged": {"id": "not-merged", "parent_id": "z", "priority": 9},
        "aa": {"id": "aa", "parent_id": "a"},
        "camel": {"id": "camel", "parentId": "z", "name": "#joined"},
        "empty": {"id": "empty", "parent_id": "", "parentId": "z"},
        "None": {"id": "None", "parent_id": "z", "name": "#joined"},
        "completed": {"id": "completed", "parent_id": "z", "completed": True},
        "blocked": {"id": "blocked", "parent_id": "completed"},
    }
    current = make_view(list(nodes.values()))
    warm(current)
    for data, proof in ((nodes, None), (current.nodes_by_id, current)):
        with pinned(current):
            plan = merge.compute_merge_tag_plan(data, {"zb", "za", "aa"}, None,
                target_tag="joined", expand_postfix_word="expand", view=proof)
            assert plan["start_ids"] == ["a", "z"]  # UUID tie, not source order
            assert plan["expand_nodes"] == ["a"]
            assert plan["plain_nodes"] == ["zb", "za"]  # stable tie, not UUID tie
            collision = merge.find_tag_family_collisions(data, ["z"], "joined",
                postfix_words=["expand"], max_rows=2, view=proof)
            assert [row["uuid"] for row in collision["collisions"]] == ["zb", "za"]
            assert collision["count"] == 3 and collision["truncated"] == 1
            assert merge.compute_merge_full_cover(data, ["None"], {"None"}, set(), view=proof) == set()
            blocked = merge.compute_merge_tag_plan(data, {"blocked"}, "z",
                target_tag="joined", expand_postfix_word="expand", view=proof)
            assert not blocked["ok"] and blocked["spine_blockers"] == ["completed"]
    alias = {"root": {"id": "root"}, "alias": {"id": "real", "parent_id": "root"},
             "real": {"id": "real", "name": "Real #joined"}}
    assert merge.compute_merge_full_cover(alias, ["root"], {"real"}, set()) == {"root"}
    assert merge.find_tag_family_collisions(alias, ["root"], "joined", postfix_words=[])["count"] == 1


def test_i2_merge_scoped_overlay_restores_source_order_and_keeps_private_data(isolated_registry):
    rows = [{"id": "root"}, {"id": "unrelated"},
            {"id": "b", "parent_id": "root", "priority": 0},
            {"id": "a", "parent_id": "root", "priority": 0},
            {"id": "c", "parent_id": "a"}]
    current = make_view(rows)
    warm(current)
    private = dict(current.nodes_by_id)
    with pinned(current):
        overlay = merge.build_merge_overlay_cache(current.nodes_by_id, ["root"], [], "joined", "expand",
            start_ids=["root"])
        old = merge.build_merge_overlay_cache(private, ["root"], [], "joined", "expand")
        assert list(overlay) == ["root", "b", "a", "c"]
        assert overlay == {key: old[key] for key in overlay}
        assert overlay["b"] is current.nodes_by_id["b"]
        assert overlay["root"] is not current.nodes_by_id["root"]
        assert merge.simulate_merge_projection(overlay, ["root"], "joined") == merge.simulate_merge_projection(old, ["root"], "joined")
        assert ci.pinned_view(overlay) is ci.pinned_view(private) is None
        assert "unrelated" in old and "unrelated" not in overlay


def test_i2_merge_workers_use_explicit_views_not_context(monkeypatch, isolated_registry):
    current = make_view(account_rows(80))
    warm(current)
    monkeypatch.setattr(merge, "pinned_view", lambda *a: pytest.fail("worker Context proof"))
    monkeypatch.setattr(f8, "pinned_view", lambda *a: pytest.fail("worker Context proof"))
    before = ci.counters_snapshot()

    async def run():
        return await asyncio.to_thread(contextvars.Context().run,
            lambda: [read(current.nodes_by_id, kind, view=current)
                     for kind in ("cover", "plan", "collisions", "overlay", "simulate", "verify")])

    assert len(asyncio.run(run())) == 6
    assert ci.counters_snapshot() == before


@pytest.mark.parametrize("origin", ["groups", "lens"])
def test_i2_merge_real_owners_prepare_and_verify_fresh_view(monkeypatch, isolated_registry, origin):
    from test_merge_lens_persist import _snapshot
    from test_merge_slice_groups import _config, _groups_two, _spec
    from workflowy_mcp.coherence.operation_cache import current_operation_cache, _OPERATION_CACHE_SNAPSHOT

    root = "22222222-2222-4222-8222-222222222222"
    meter = Meter()
    with meter.active(monkeypatch):
        source = []
        for record in account_rows(80):
            row = dict(record)
            if row["id"] == TARGET_ROOT:
                row["id"] = root
            if row.get("parent_id") == TARGET_ROOT:
                row["parent_id"] = root
            if row["id"] in ("target-a", "target-c"):
                row["name"] += " #" + ("g1" if row["id"] == "target-a" else "g2")
            source.append(row)
        base = make_view(source)
        warm(base)
        ci.index_facts(base, "identity")
        current = successor(base, {f"leaf-{i:07d}": {"parent_id": "moved"} for i in range(80)})
        snapshot = _snapshot(current.nodes_by_id)
        monkeypatch.setattr(server, "_build_lens_stage0_snapshot", AsyncMock(return_value=snapshot))
        client = SimpleNamespace(_get_nodes_export_cache_nodes=lambda: current_operation_cache().nodes_export["nodes"])
        monkeypatch.setattr(server, "get_client", lambda: client)
        captured = []
        post_views = []
        started, finished = threading.Event(), threading.Event()
        real_plan, real_verify = server.compute_merge_tag_plan, server.verify_merge_projection

        def plan(nodes, *args, **kwargs):
            assert nodes is current.nodes_by_id
            assert kwargs["view"] is current
            assert current_operation_cache(required=False) is None
            assert threading.get_ident() != loop_thread
            assert ci.installed_facts(current, f8.COLLECTOR_TOPOLOGY) is not None
            captured.append("plan")
            started.set()
            deadline = time.monotonic() + 0.2
            while time.monotonic() < deadline:
                pass
            try:
                return real_plan(nodes, *args, **kwargs)
            finally:
                finished.set()

        def verify(nodes, *args, **kwargs):
            fresh = post_views[0]
            assert current_operation_cache(required=False) is None
            assert kwargs["view"] is fresh
            assert threading.get_ident() != loop_thread
            assert fresh is not current and nodes is fresh.nodes_by_id
            assert ci.installed_facts(fresh, f8.SELECTION_TOPOLOGY) is not None
            captured.append("fresh")
            return real_verify(nodes, *args, **kwargs)

        monkeypatch.setattr(server, "compute_merge_tag_plan", plan)
        monkeypatch.setattr(server, "verify_merge_projection", verify)

        async def mutate(ops):
            assert threading.get_ident() == loop_thread
            assert current_operation_cache().view is current
            updates = {op["handle"]: {"name": current.nodes_by_id[op["handle"]]["name"] +
                       " " + " ".join("#" + tag for tag in op["tags"])} for op in ops}
            fresh = successor(current, updates)
            post_views.append(fresh)
            old = current_operation_cache()
            _OPERATION_CACHE_SNAPSHOT.set(replace(old, view=fresh,
                nodes_export=fresh.nodes_export, nodes_by_id=fresh.nodes_by_id))
            return {"success": True, "nodes_changed": list(updates), "results": [], "summary": {}}

        async def q4(*, spec):
            return await mutate([{"handle": op.handle, "tags": list(op.tags)} for op in spec.operations])

        monkeypatch.setattr(server, "_tag_batch_impl", mutate)
        monkeypatch.setattr(server, "_lightning_rod_mutate_tags", q4)
        monkeypatch.setattr(server, "create_slice_group", AsyncMock(return_value={"success": True}))
        postfixes = {"auto_expand": "expand", "suppress": "suppress", "deprecated": "deprecated"}
        monkeypatch.setattr(server, "_resolve_slice_group_config", AsyncMock(return_value=([], None, postfixes, [], {})))
        monkeypatch.setattr(server, "_write_slice_group_config", AsyncMock(return_value={"expand_groups": [], "active_group": None}))
        loop_thread = threading.get_ident()

        async def reading():
            with pinned(current):
                if origin == "groups":
                    return await server._merge_slice_groups(
                        spec=_spec(["g1", "g2"], "union", "joined"), config=_config(_groups_two(root)))
                return await server._merge_persist_lens_impl({"lens": {"kind": "merge", "operation": "union",
                    "inputs": [{"kind": "subtree", "root_handle": key, "descend": "all"}
                               for key in ("target-a", "target-c")]}, "tag": "joined"})

        async def scenario():
            task = asyncio.create_task(reading())
            while not started.is_set():
                await asyncio.sleep(0)
            from workflowy_mcp.mcp_api_registry import dispatch_operation
            fast = await dispatch_operation(server.build_system_registry(), "ping", {})
            assert fast["ok"] is True and not finished.is_set()
            return await task

        answer = asyncio.run(asyncio.wait_for(scenario(), 8))
        assert answer["success"], answer
        assert answer["verification"]["post_mutation"]["matched"]
        assert captured == ["plan", "fresh"]
        for family in (f8.COLLECTOR_TOPOLOGY, f8.SELECTION_TOPOLOGY):
            assert meter.patch_threads[family] and loop_thread not in meter.patch_threads[family]
            assert ci.counters_snapshot()[family]["fresh_builds"] == 1
