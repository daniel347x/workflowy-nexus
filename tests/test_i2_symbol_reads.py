"""I2 identity/symbol operands and scoped beacon witness/writer routes.

M20 executes for real inside a named I4 phase. Source-symbol internals and the
fix directory construction remain explicitly named I3 work, never silent stubs.
"""
from __future__ import annotations

import asyncio
import contextvars
import threading
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from carried_index_harness import Meter, TARGET_ROOT, UUID_A, UUID_B, account_rows, make_view, successor
from test_cache_metrics import pinned, reset_carried_facts
from test_carried_index import isolated_registry
from test_i2_scoped_reads import assert_scoped
from test_i2_projection_reads import assert_known_set_scoped
from workflowy_mcp import beacon_batch as batch, cache_index as ci, f8_slice_policy as f8, server
from workflowy_mcp.client import api_client_nexus as nexus


def attribute_m20(monkeypatch, meter):
    actual = nexus._archive_keys_of

    def partition(*args, **kwargs):
        nodes, view = args[0], kwargs.get("view", ...)
        proven = ci.pinned_view(nodes) if view is ... else view
        before = meter.phase_counts("I4:M20")["map_iter"]
        with meter.phase("I4:M20"):
            answer = actual(*args, **kwargs)  # carried marker facts, never a stub
        if proven is not None and nodes is proven.nodes_by_id:
            assert meter.phase_counts("I4:M20")["map_iter"] - before == 0
        return answer

    monkeypatch.setattr(nexus, "_archive_keys_of", partition)


def identity_read(v, kind, *, view=...):
    function, handle = {
        "prefix": (nexus._resolve_uuid_with_prefix_fallback, "abcdef01"),
        "uuid": (nexus.resolve_uuid_like_node_handle, "abcdef01"),
        "ap": (nexus.resolve_uuid_from_anchor_point, "[ap:ABC]"),
        "composite": (nexus.resolve_uuid_or_anchor_point_handle, "[ap:ABC]"),
    }[kind]
    result = function(handle, v.nodes_by_id, view=view)
    if "nodes_by_id" in result:
        assert result["nodes_by_id"] is v.nodes_by_id
    return {key: value for key, value in result.items() if key != "nodes_by_id"}


@pytest.mark.parametrize("kind", ["prefix", "uuid", "ap", "composite"])
def test_i2_identity_worker_operands_flat_and_sensitive(monkeypatch, isolated_registry, kind):
    shapes = []
    for size in (30_000, 60_000):
        reset_carried_facts()
        meter = Meter()
        with monkeypatch.context() as mp, meter.active(mp):
            attribute_m20(mp, meter)
            current = make_view(account_rows(size))
            ci.index_facts(current, "identity")
            expected = identity_read(current, kind, view=None)
            after = successor(current, {"leaf-0000000": {"note": "unrelated change"}})
            ci.index_facts(after, "identity")
            mp.setattr(ci, "pinned_view", lambda *a: pytest.fail("worker Context proof"))

            def query(v, phase):
                with meter.phase(phase):
                    return contextvars.Context().run(identity_read, v, kind, view=v)

            assert asyncio.run(asyncio.to_thread(query, current, "same")) == expected
            assert asyncio.run(asyncio.to_thread(query, after, "after")) == expected
            for phase in ("same", "after", "patch"):
                assert_scoped(meter.phase_counts(phase))
            shapes.append(tuple(meter.phase_counts(p) for p in ("same", "after", "patch")))
            name = {"prefix": "_resolve_uuid_with_prefix_fallback", "uuid": "resolve_uuid_like_node_handle",
                    "ap": "resolve_uuid_from_anchor_point", "composite": "resolve_uuid_or_anchor_point_handle"}[kind]
            original = getattr(nexus, name)

            def mutant(handle, nodes, **kwargs):
                dict(nodes.items())
                return original(handle, nodes, **kwargs)

            mp.setattr(nexus, name, mutant)
            assert asyncio.run(asyncio.to_thread(query, after, "mutant")) == expected
            with pytest.raises(AssertionError):
                assert_scoped(meter.phase_counts("mutant"))
    assert shapes[0] == shapes[1]


def test_i2_symbol_resolution_real_worker_gets_view_without_context(monkeypatch, isolated_registry):
    meter = Meter()
    with meter.active(monkeypatch):
        attribute_m20(monkeypatch, meter)
        base = make_view(account_rows(80))
        ci.index_facts(base, "identity")
        after = successor(base, {f"leaf-{i:07d}": {"name": f"[ap:NEW{i}] Updated"} for i in range(80)})
        client = SimpleNamespace(read_uuid_from_symbol=AsyncMock(return_value={"candidates": []}))
        monkeypatch.setattr(server, "get_client", lambda: client)
        loop_thread, proof = threading.get_ident(), ci.pinned_view

        def loop_proof(*args):
            assert threading.get_ident() == loop_thread, "worker used copied Context proof"
            return proof(*args)

        monkeypatch.setattr(ci, "pinned_view", loop_proof)
        monkeypatch.setattr(server, "pinned_view", loop_proof)
        to_thread = asyncio.to_thread

        async def empty_worker(function, *args, **kwargs):
            return await to_thread(contextvars.Context().run, partial(function, *args, **kwargs))

        monkeypatch.setattr(asyncio, "to_thread", empty_worker)

        async def scenario():
            with pinned(after):
                return await server._project_render_symbols_from_cache(
                    cache_by_id=after.nodes_by_id,
                    symbols=[UUID_A, "abcdef01", "[abcdef01]", "[ap:ABC]", "ap:TGA"],
                    resolved_roots=["account-root"], suppress_tags=[],
                )

        answer = asyncio.run(scenario())
        assert answer["ok"] and answer["resolved_ids"] == {UUID_A, "target-a"}
        assert len(answer["resolution_report"]["ambiguous"]) == 3
        client.read_uuid_from_symbol.assert_not_awaited()  # no I3 fallthrough in this cell
        assert meter.patch_threads["identity"] and loop_thread not in meter.patch_threads["identity"]
    assert ci.counters_snapshot()["identity"]["fresh_builds"] == 1


def beacon_witness_rows(size):
    source = account_rows(size)
    source.extend([
        {"id": "beacon-file", "name": "twins.py", "note": "Path: /fixture/twins.py", "parent_id": "account-root"},
        {"id": "twin-first", "name": "ƒ same(first) #one", "note": "AST_QUALNAME: same", "parent_id": "beacon-file", "priority": 4},
        {"id": "twin-second", "name": "ƒ same(second) #two", "note": "AST_QUALNAME: same", "parentId": "beacon-file", "priority": 9},
        {"id": "md-file", "name": "same.md", "note": "Path: /fixture/same.md", "parent_id": "account-root"},
        {"id": "md-first", "name": "📘 Same #one", "note": "MD_PATH:\n# Same\n---", "parent_id": "md-file", "priority": 4},
        {"id": "md-second", "name": "📘 Same #two", "note": "MD_PATH:\n# Same\n---", "parentId": "md-file", "priority": 9},
    ])
    return source


def beacon_disk_rows(tmp_path, size):
    path = tmp_path / "twins.py"
    path.write_text("\n".join([
        "# @beacon[", "# id=fixture@first,", "# slice_labels=old,", "# kind=ast,", "# ]",
        "def same(first):", "    return 1", "",
        "# @beacon[", "# id=fixture@second,", "# slice_labels=old,", "# kind=ast,", "# ]",
        "def same(second):", "    return 2", "",
    ]), encoding="utf-8")
    source = beacon_witness_rows(size)
    for row in source:
        if row["id"] == "beacon-file":
            row["note"] = f"Path: {path}"
        elif row["id"] in {"twin-first", "twin-second"}:
            suffix = "first" if row["id"] == "twin-first" else "second"
            row.update(name=f"ƒ same({suffix}) #old",
                       note=f"AST_QUALNAME: same\nBEACON (AST)\nid: fixture@{suffix}\nkind: ast")
    return source


@pytest.mark.parametrize("reader", ["plan", "commit", "apply", "sync-projection"])
def test_i2_beacon_write_workers_flat_explicit_private_and_copy_mutant(tmp_path, monkeypatch, isolated_registry, reader):
    from beacon_mutation_contract import BeaconCommentIntent

    shapes = []
    operation = SimpleNamespace(tags=("old",), comment=BeaconCommentIntent.preserve())
    for size in (30_000, 60_000):
        reset_carried_facts()
        gauge = Meter()
        with monkeypatch.context() as mp, gauge.active(mp):
            base = make_view(beacon_disk_rows(tmp_path, size))
            ci.index_facts(base, nexus.BEACON_TWIN_TOPOLOGY)
            plan = nexus._compute_beacon_write_plan_over_nodes(list(base.nodes_export["nodes"]), "twin-second", operation,
                "ensure_beacons", include_fingerprint=True, view=None)
            assert plan.success, plan
            after = successor(base, {"leaf-0000000": {"note": "unrelated write"}})
            ci.index_facts(after, nexus.BEACON_TWIN_TOPOLOGY)
            mp.setattr(ci, "pinned_view", lambda *a: pytest.fail("worker Context proof"))

            def query(current, private=False):
                nodes = list(current.nodes_export["nodes"]) if private else current.nodes_export["nodes"]
                view = None if private else current
                if reader == "plan":
                    return nexus._compute_beacon_write_plan_over_nodes(nodes, "twin-second", operation,
                        "ensure_beacons", include_fingerprint=True, view=view)
                if reader == "commit":
                    return nexus._commit_beacon_write_plan_over_nodes(nodes, plan, "", view)
                if reader == "apply":
                    cache = dict(current.nodes_by_id) if private else current.nodes_by_id
                    node = cache["twin-second"]
                    return nexus._apply_beacon_from_node_data(cache, "twin-second", node["name"], node["note"], None, view)
                client = SimpleNamespace(_get_nodes_export_cache_nodes=(lambda: nodes) if private else
                    (lambda: pytest.fail("handed worker reacquired implicit cache")))
                return batch.project_sync_result({"success": True, "operation": "noop"},
                    client=client, node_id="twin-second", view=view)

            expected = query(base, private=True)
            for phase, current in (("same", base), ("after", after)):
                with gauge.phase(phase):
                    assert contextvars.Context().run(query, current) == expected
                assert_scoped(gauge.phase_counts(phase))
            assert_scoped(gauge.phase_counts("patch"))
            shapes.append(tuple(gauge.phase_counts(p) for p in ("same", "after", "patch")))
            owner, name = (batch, "project_sync_result") if reader == "sync-projection" else (nexus, {
                "plan": "_compute_beacon_write_plan_over_nodes", "commit": "_commit_beacon_write_plan_over_nodes",
                "apply": "_apply_beacon_from_node_data"}[reader])
            actual = getattr(owner, name)

            def old_copy(*args, **kwargs):
                list(after.nodes_export["nodes"])
                return actual(*args, **kwargs)

            mp.setattr(owner, name, old_copy)
            with gauge.phase("mutant"):
                assert query(after) == expected
            with pytest.raises(AssertionError):
                assert_scoped(gauge.phase_counts("mutant"))
    assert shapes[0] == shapes[1]


def test_i2_beacon_real_dispatchers_capture_view_on_loop(tmp_path, monkeypatch, isolated_registry):
    from beacon_mutation_contract import BeaconCommentIntent

    gauge = Meter()
    with gauge.active(monkeypatch):
        current = make_view(beacon_disk_rows(tmp_path, 80))
        operation = SimpleNamespace(tags=("old",), comment=BeaconCommentIntent.preserve())
        client = object.__new__(nexus.WorkFlowyClientNexus)
        monkeypatch.setattr(nexus, "export_nodes_impl", AsyncMock(return_value=current.nodes_export))
        loop_thread, proof = threading.get_ident(), ci.pinned_view

        def loop_only(*args):
            assert threading.get_ident() == loop_thread, "worker Context proof"
            return proof(*args)

        monkeypatch.setattr(ci, "pinned_view", loop_only)
        actual_plan, actual_commit = nexus._compute_beacon_write_plan_over_nodes, nexus._commit_beacon_write_plan_over_nodes
        seen = []

        def plan_worker(nodes, *args, **kwargs):
            assert nodes is current.nodes_export["nodes"] and kwargs["view"] is current
            assert threading.get_ident() != loop_thread
            seen.append("plan")
            return contextvars.Context().run(partial(actual_plan, nodes, *args, **kwargs))

        def commit_worker(nodes, plan, note, view=None):
            assert nodes is current.nodes_export["nodes"] and view is current
            assert threading.get_ident() != loop_thread
            seen.append("commit")
            return contextvars.Context().run(actual_commit, nodes, plan, note, view)

        monkeypatch.setattr(nexus, "_compute_beacon_write_plan_over_nodes", plan_worker)
        monkeypatch.setattr(nexus, "_commit_beacon_write_plan_over_nodes", commit_worker)

        async def scenario():
            with pinned(current):
                pf = await client.preflight_beacon_write_from_node("twin-second", operation, "ensure_beacons")
                plan = await client.plan_beacon_write_from_node("twin-second", operation, "ensure_beacons")
                result = await client.commit_beacon_write_plan(plan=plan, note="")
                return pf, plan, result

        pf, plan, result = asyncio.run(scenario())
        assert pf["outcome"] == "noop" and plan.success and result["success"]
        assert seen == ["plan", "plan", "commit"]
        assert ci.counters_snapshot()[nexus.BEACON_TWIN_TOPOLOGY]["fresh_builds"] == 1


def test_i2_beacon_loop_preparation_demands_only_consumed_families_off_loop(monkeypatch, isolated_registry):
    from workflowy_mcp.glimpse_since_policy import POLICY_SCOPE_TOPOLOGY

    gauge = Meter()
    with gauge.active(monkeypatch):
        base = make_view(beacon_witness_rows(80))
        for family in (nexus.BEACON_TWIN_TOPOLOGY, POLICY_SCOPE_TOPOLOGY):
            ci.index_facts(base, family)
        after = successor(base, {f"leaf-{i:07d}": {"parent_id": "moved"} for i in range(80)})
        loop_thread, proof = threading.get_ident(), ci.pinned_view

        def loop_only(*args):
            assert threading.get_ident() == loop_thread, "worker Context proof"
            return proof(*args)

        monkeypatch.setattr(ci, "pinned_view", loop_only)

        async def scenario():
            with pinned(after):
                assert await nexus.prepare_beacon_witnesses(after.nodes_by_id, ["twin-second"]) is after
                assert ci.installed_facts(after, nexus.BEACON_TWIN_TOPOLOGY) is not None
                assert ci.installed_facts(after, POLICY_SCOPE_TOPOLOGY) is None
                assert await nexus.prepare_beacon_witnesses(after.nodes_by_id, ["md-second"]) is after
                assert ci.installed_facts(after, POLICY_SCOPE_TOPOLOGY) is not None
                assert await nexus.prepare_beacon_witnesses(dict(after.nodes_by_id), ["md-second"]) is None

        asyncio.run(scenario())
        for family in (nexus.BEACON_TWIN_TOPOLOGY, POLICY_SCOPE_TOPOLOGY):
            assert gauge.patch_threads[family] and loop_thread not in gauge.patch_threads[family]
            assert ci.counters_snapshot()[family]["fresh_builds"] == 1


def test_i2_beacon_orphan_preparation_keeps_early_failure_without_family(monkeypatch, isolated_registry):
    current = make_view(account_rows(80) + [{"id": "orphan-ast", "parent_id": "account-root",
                                          "name": "mapped", "note": "AST_QUALNAME: mapped"}])
    demand = AsyncMock(side_effect=AssertionError("unused witness family demanded"))
    monkeypatch.setattr(ci, "index_facts_async", demand)
    monkeypatch.setattr(nexus, "_import_cartographer_module", lambda: pytest.fail("early failure imported source selector"))

    async def scenario():
        with pinned(current):
            assert await nexus.prepare_beacon_witnesses(current.nodes_by_id, ["orphan-ast"]) is current
            return nexus._resolve_beacon_target_from_cache(current.nodes_by_id, "orphan-ast", view=current)

    result = asyncio.run(scenario())
    assert not result["success"] and result["error_kind"] == "no_enclosing_file_node"
    demand.assert_not_awaited()


@pytest.mark.parametrize("kind", ["path", "handle"])
def test_i2_beacon_fix_requested_answers_q18_and_named_directory(tmp_path, monkeypatch, isolated_registry, kind):
    from workflowy_mcp import beacon_fix as fix
    from beacon_findings import canonical_beacon_file

    shapes = []
    for size in (30_000, 60_000):
        reset_carried_facts()
        gauge = Meter()
        with monkeypatch.context() as mp, gauge.active(mp):
            current = make_view(beacon_disk_rows(tmp_path, size))
            path = str(tmp_path / "twins.py")
            observed = {"canonical_file": canonical_beacon_file(path), "file_sha256": None,
                        "member_fingerprints": [], "block_ranges": [], "field_ranges": [], "identity_ambiguous": False}
            item = {"finding_id": "not-a-current-finding", "resolution": "remove_block", "observed": observed,
                    **({"file_path": path} if kind == "path" else {"node_handle": "beacon-file"})}
            admission = SimpleNamespace(cache_by_id=current.nodes_by_id)
            original_directory, original_covering = fix._requested_path_entries, fix._covering_entry
            directory_calls, answers = [], []

            def directory(cache, requested_paths, *, facts=None):
                directory_calls.append(cache)
                with gauge.phase("I3:M35-directory"):
                    assert facts is ci.installed_facts(current, "symbols")
                    return original_directory(cache, requested_paths, facts=facts)

            class GetOnly(dict):
                def __iter__(self):
                    pytest.fail("requested-path consumer scanned directory")
                def values(self):
                    pytest.fail("requested-path consumer scanned directory")
                def items(self):
                    pytest.fail("requested-path consumer scanned directory")

            def covering(path, requested):
                assert len(requested) == 1
                answers.append(len(requested))
                return original_covering(path, GetOnly(requested))

            mp.setattr(fix, "_requested_path_entries", directory)
            mp.setattr(fix, "_covering_entry", covering)

            def query():
                with pinned(current):
                    return asyncio.run(fix.run_beacon_fix({"items": [item], "dry_run": True}, admission=admission,
                        resolve_handle=lambda handle: ("beacon-file", {})))

            with gauge.phase("same"):
                expected = query()
            assert len(expected["rows"]) == 1
            assert expected["rows"][0]["target"]["resolved_uuid"] == ("beacon-file" if kind == "handle" else None)
            assert len(directory_calls) == (1 if kind == "path" else 0)
            assert answers == ([1] if kind == "path" else [])
            if kind == "path":
                assert gauge.phase_counts("I3:M35-directory")["map_iter"] == 0
                assert gauge.phase_counts("I3:M35-directory")["row_iter"] == 0
            assert_scoped(gauge.phase_counts("same"))
            shapes.append(gauge.phase_counts("same"))
            actual = fix._resolve_item

            def old_copy(*args, **kwargs):
                dict(current.nodes_by_id)
                return actual(*args, **kwargs)

            mp.setattr(fix, "_resolve_item", old_copy)
            with gauge.phase("mutant"):
                assert query() == expected
            with pytest.raises(AssertionError):
                assert_scoped(gauge.phase_counts("mutant"))
    assert shapes[0] == shapes[1]
@pytest.mark.parametrize("reader", ["ordinal", "twin"])
def test_i2_beacon_witness_flat_private_and_actual_scan_mutant(monkeypatch, isolated_registry, reader):
    import nexus_map_codebase as mapper
    from workflowy_mcp.glimpse_since_policy import POLICY_SCOPE_TOPOLOGY

    owner, name, uid, family = ((nexus, "_compute_same_name_sibling_ordinal", "md-second", POLICY_SCOPE_TOPOLOGY)
        if reader == "ordinal" else (mapper, "_beacon_cache_twin_witness", "twin-second", nexus.BEACON_TWIN_TOPOLOGY))
    shapes = []
    for size in (30_000, 60_000):
        reset_carried_facts()
        meter = Meter()
        with monkeypatch.context() as mp, meter.active(mp):
            base = make_view(beacon_witness_rows(size))
            ci.index_facts(base, family)
            function = getattr(owner, name)
            private = dict(base.nodes_by_id)
            with pinned(base):
                assert ci.pinned_view(private) is None
                expected = function(private, private[uid], view=None)
            assert expected is not None
            after = successor(base, {"leaf-0000000": {"note": "unrelated write"}})
            ci.index_facts(after, family)
            mp.setattr(ci, "pinned_view", lambda *a: pytest.fail("worker Context proof"))
            for phase, current in (("same", base), ("after", after)):
                with meter.phase(phase):
                    assert contextvars.Context().run(function, current.nodes_by_id, current.nodes_by_id[uid], view=current) == expected
                assert_scoped(meter.phase_counts(phase))
            assert_scoped(meter.phase_counts("patch"))
            shapes.append(tuple(meter.phase_counts(p) for p in ("same", "after", "patch")))

            def old_scan(nodes, node, **kwargs):
                list(nodes.values())  # actual source container exposes the retired scan
                return function(nodes, node, **kwargs)

            mp.setattr(owner, name, old_scan)
            with meter.phase("mutant"):
                assert getattr(owner, name)(after.nodes_by_id, after.nodes_by_id[uid], view=after) == expected
            with pytest.raises(AssertionError):
                assert_scoped(meter.phase_counts("mutant"))
    assert shapes[0] == shapes[1]


@pytest.mark.parametrize("mutation", range(1, 9))
def test_i2_beacon_twin_ci_equiv_rm1_rm8_and_multi_view(isolated_registry, mutation):
    from test_carried_index import fresh, view

    base = view(beacon_witness_rows(80) + [
        {"id": "masked", "parent_id": False, "parentId": "beacon-file"},
        {"id": "camel", "parentId": "beacon-file", "priority": -10},
        {"id": "missing", "parent_id": "beacon-file"},
        {"id": "nonnumeric", "parent_id": "elsewhere", "priority": "bad"},
        {"id": "orphan", "parent_id": "absent"},
        {"id": "None", "parent_id": "beacon-file"},
        {"id": "number", "parent_id": 1}, {"id": "equal-number", "parentId": 1.0},
        {"id": "text-number", "parent_id": "1"}, {"id": "no-parent", "parent_id": ""},
    ])
    family = nexus.BEACON_TWIN_TOPOLOGY
    ci.index_facts(base, family)
    changed = list(base.nodes_export["nodes"])
    if mutation in (1, 6):
        changed[2] = {**changed[2], "note": "AST_QUALNAME: changed\n" + "growth" * 600}
    elif mutation == 2:
        changed[2] = {**changed[2], "priority": -1}
    elif mutation == 3:
        changed[2] = {**changed[2], "parent_id": "beacon-file"}
    elif mutation == 4:
        changed.extend({"id": f"new-{i}", "parentId": "beacon-file"} for i in range(20))
    elif mutation == 5:
        changed = [row for row in changed if row["id"] not in {"twin-first", "camel", "leaf-0000000"}]
    elif mutation == 7:
        changed = [dict(row) for row in reversed(changed)]
    else:
        changed.append({"id": "absent", "name": "planted parent"})
    for epoch, current in enumerate((changed, [*changed, {"id": "last", "parentId": "beacon-file"}]), 2):
        after = view(current, epoch)
        facts = ci.index_facts(after, family)
        assert dict(facts) == dict(fresh(after, family))
        assert set(facts.child_ids(1)) == {"number", "equal-number"}
        assert facts.child_ids("1") == ("text-number",)
        assert "masked" in facts.child_ids("beacon-file") and facts.child_ids("absent") == ("orphan",)
        assert ci.index_facts(base, family) is ci.installed_facts(base, family)


@pytest.mark.parametrize("parent", [False, 0, "", 1, 1.0, "1", [1], {"k": 1}])
def test_i2_beacon_witness_keeps_both_parent_rules_and_scoped_errors(isolated_registry, parent):
    import nexus_map_codebase as mapper
    from workflowy_mcp.glimpse_since_policy import POLICY_SCOPE_TOPOLOGY

    source = [{"id": "a", "name": "same", "note": "AST_QUALNAME: same", "parent_id": parent, "parentId": "fallback"},
              {"id": "b", "name": "same", "note": "AST_QUALNAME: same", "parent_id": parent, "parentId": "fallback"},
              {"id": "c", "name": "same", "note": "AST_QUALNAME: same", "parent_id": str(parent)},
              {"id": "bad", "name": "bad", "parent_id": "bad-parent", "priority": "bad"},
              {"id": "bad2", "name": "bad", "parent_id": "bad-parent", "priority": 1}]
    current = make_view(source)
    for family in (POLICY_SCOPE_TOPOLOGY, nexus.BEACON_TWIN_TOPOLOGY):
        ci.index_facts(current, family)
    private = dict(current.nodes_by_id)
    for uid in ("a", "b", "c"):
        for function in (nexus._compute_same_name_sibling_ordinal, mapper._beacon_cache_twin_witness):
            assert function(current.nodes_by_id, current.nodes_by_id[uid], view=current) == function(private, private[uid], view=None)
    # Unknown priorities no longer preserve the old mixed-type sort failure.
    assert nexus._compute_same_name_sibling_ordinal(
        current.nodes_by_id, current.nodes_by_id["bad"], view=current,
    ) == 2
    assert nexus._compute_same_name_sibling_ordinal(private, private["bad"], view=None) == 2


def test_i2_beacon_twin_o2_reordering_refresh_export_and_scry_prefix(monkeypatch, isolated_registry):
    from coherence_harness import make_boundary_capable
    from workflowy_mcp.client import api_client_etch as etch
    from workflowy_mcp.coherence.operation_cache import cache_operation_boundary
    from test_carried_index import fresh, view

    root = "11111111-1111-4111-8111-111111111111"
    base = view([{"id": root, "name": "root"}, {"id": "other"},
                 {"id": "a", "parent_id": root, "priority": 50},
                 {"id": "b", "parentId": root, "priority": -1}, {"id": "x", "parent_id": "other"}])
    for family in (nexus.BEACON_TWIN_TOPOLOGY, etch.EXPORT_TOPOLOGY):
        ci.index_facts(base, family)
    after = view([base.nodes_by_id[k] for k in ("x", root, "a", "b", "other")], 2)
    reordered = view([base.nodes_by_id[k] for k in (root, "b", "a", "other", "x")], 3)
    for current, order in ((after, ("a", "b")), (reordered, ("b", "a"))):
        facts = ci.index_facts(current, nexus.BEACON_TWIN_TOPOLOGY)
        assert dict(facts) == dict(fresh(current, nexus.BEACON_TWIN_TOPOLOGY))
        assert facts.child_ids(root) == order
        assert etch._project_cached_export(current.nodes_export, root, current) == etch._project_cached_export(current.nodes_export, root)
    client = make_boundary_capable(object.__new__(server.WorkFlowyClient), nodes=list(after.nodes_export["nodes"]))
    client.get_node = AsyncMock(side_effect=AssertionError("no live root fetch"))
    monkeypatch.setattr(nexus, "_log_glimpse_to_file", lambda *a, **kw: None)

    async def scry():
        async with cache_operation_boundary(client, "i2:beacon-twin:o2"):
            return await client.workflowy_scry(root, size_limit=2)

    indexed = asyncio.run(scry())
    original = etch._project_cached_export
    monkeypatch.setattr(etch, "_project_cached_export", lambda data, uid, view=None: original(data, uid))
    assert indexed == asyncio.run(scry())
    assert [row["id"] for row in indexed["children"]] == ["a"]


@pytest.mark.parametrize("surface", ["mcp", "modal"])
def test_i2_known_symbol_set_wider_lca_flat_and_sensitive(monkeypatch, isolated_registry, surface):
    from coherence_harness import make_boundary_capable
    from workflowy_mcp.cache_render_spec import RenderProjectionSpec
    from workflowy_mcp.coherence.cache_view import CacheViewPublisher
    from test_render_slice_modal_spec_e3 import _FakeCaptureWebsocket

    other = "12345678-1111-4111-8111-111111111111"
    shapes = []
    for size in (30_000, 60_000):
        reset_carried_facts()
        meter = Meter()
        with monkeypatch.context() as mp, meter.active(mp):
            attribute_m20(mp, meter)
            source = account_rows(size)
            source = [{**row, "id": other} if row["id"] == "leaf-0000000" else row for row in source]
            base = make_view(source)
            actual_worker = server._data_worker
            async def measured_worker(function, *args, **kwargs):
                label = meter._label()
                def measured():
                    with meter.phase(label):
                        return function(*args, **kwargs)
                return await actual_worker(measured)
            mp.setattr(server, "_data_worker", measured_worker)
            config = {"expand_groups": [], "active_group": None, "note_session_tags": ["wfy-ns"],
                      "f8_global_never_expand_tags": [], "f8_postfix_auto_expand": "expand",
                      "f8_postfix_suppress": "suppress", "f8_postfix_deprecated": "deprecated"}
            mp.setattr(server, "_resolve_slice_group_config", AsyncMock(return_value=([], None, {}, [], config)))
            mp.setattr(server, "_read_slice_group_config_nested", AsyncMock(return_value=(config, None)))
            mp.setattr(nexus, "_log_glimpse_to_file", lambda *a, **k: None)

            def query(current):
                client = make_boundary_capable(object.__new__(server.WorkFlowyClient), nodes=[])
                client._cache_view_publisher = CacheViewPublisher(current)
                client._capture_view_and_dirty = lambda: (current, frozenset())
                client._get_nodes_export_cache_nodes = lambda: current.nodes_export["nodes"]
                client.read_uuid_from_symbol = AsyncMock(side_effect=AssertionError("no I3 fallthrough"))
                mp.setattr(server, "get_client", lambda: client)
                if surface == "mcp":
                    return asyncio.run(server._lightning_rod_render_symbols(
                        symbols=[UUID_A, other], root_uuids=["account-root"], headings_only=True,
                    ))
                spec = RenderProjectionSpec.normalize_from_glimpse_args(headings_only=True, lightning={
                    "mode": "render_symbols", "symbols": [UUID_A, other],
                    "root_uuids": ["account-root"], "favor": "uuid", "match_scope": "name_and_note",
                })
                ws = _FakeCaptureWebsocket()
                asyncio.run(server._handle_render_slice_modal({"request_id": "known-symbols",
                    "endpoint_id": "test-tab", "action": "render_slice_modal",
                    "render_spec": spec.to_render_spec_blob()}, ws))
                return ws.sent[-1]

            for family in (f8.SELECTION_TOPOLOGY, "identity", "sizes"):
                ci.index_facts(base, family)
            with pinned(base), meter.phase("same"):
                expected = query(base)
            assert expected["success"], expected
            # An unrelated timestamp-only touch leaves the LCA's semantic
            # byte totals and every displayed row's OWN timestamps unchanged.
            after = successor(base, {"leaf-0000001": {"modifiedAt": 12345}})
            for family in (f8.SELECTION_TOPOLOGY, "identity", "sizes"):
                ci.index_facts(after, family)
            with pinned(after), meter.phase("after"):
                assert query(after) == expected
            for phase in ("same", "after", "patch"):
                assert_known_set_scoped(meter.phase_counts(phase))
            shapes.append(tuple(meter.phase_counts(p) for p in ("same", "after", "patch")))
            original = server.build_selected_subtree_from_cache

            def rediscover(*args, **kwargs):
                kwargs.pop("known_member_ids", None)
                return original(*args, **kwargs)

            mp.setattr(server, "build_selected_subtree_from_cache", rediscover)
            with pinned(after), meter.phase("mutant"):
                assert query(after) == expected
            with pytest.raises(AssertionError):
                assert_known_set_scoped(meter.phase_counts("mutant"))
    assert shapes[0] == shapes[1]


def test_i2_beacon_batch_read_prelude_borrows_prepares_and_hands_view(monkeypatch, isolated_registry):
    meter = Meter()
    with meter.active(monkeypatch):
        attribute_m20(monkeypatch, meter)
        base = make_view(account_rows(80))
        ci.index_facts(base, "identity")
        after = successor(base, {f"leaf-{i:07d}": {"name": f"[ap:NEW{i}] Updated"} for i in range(80)})
        client = SimpleNamespace(_get_nodes_export_cache_nodes=lambda: after.nodes_export["nodes"],
            read_uuid_from_symbol=AsyncMock(side_effect=AssertionError("no I3 fallthrough")))
        monkeypatch.setattr(server, "get_client", lambda: client)
        admission, observed = SimpleNamespace(cache_by_id=None), []
        spec = SimpleNamespace(mode="ensure_beacons", favor="uuid", root_handles=["[ap:TGA]"], atomic=False,
            operations=[SimpleNamespace(input_index=0, handle=UUID_B, item_error=None)])
        real_core = server._resolve_lightning_rod_symbol_items_from_cache

        async def core(**kwargs):
            assert kwargs["view"] is after and kwargs["cache_by_id"] is after.nodes_by_id
            assert ci.installed_facts(after, "identity") is not None
            observed.append(True)
            return await real_core(**kwargs)

        loop_thread, proof = threading.get_ident(), ci.pinned_view

        def loop_only(*args):
            assert threading.get_ident() == loop_thread, "worker Context proof"
            return proof(*args)

        monkeypatch.setattr(ci, "pinned_view", loop_only)
        monkeypatch.setattr(server, "pinned_view", loop_only)
        to_thread = asyncio.to_thread

        async def empty_worker(function, *args, **kwargs):
            return await to_thread(contextvars.Context().run, partial(function, *args, **kwargs))

        monkeypatch.setattr(asyncio, "to_thread", empty_worker)

        def no_claims(claims):
            assert claims == []  # the real batch also validates an empty set
            return []

        async def scenario():
            with pinned(after):
                return await batch.run_beacon_batch(spec=spec, client=client, admission=admission,
                    resolve_root=nexus.resolve_uuid_or_anchor_point_handle,
                    root_error=lambda *_a, **_k: {"error": "bad root"},
                    suppress_tags=AsyncMock(return_value=[]), resolve_items=core,
                    resolve_target=lambda *_: pytest.fail("M14 target phase is not reached by an out-of-scope row"),
                    check_uniqueness=no_claims)

        result = asyncio.run(scenario())
        assert observed == [True] and admission.cache_by_id is after.nodes_by_id
        assert result["results"][0]["status"] == "out_of_scope"
        assert meter.patch_threads["identity"] and loop_thread not in meter.patch_threads["identity"]
        assert ci.counters_snapshot()["identity"]["fresh_builds"] == 1
