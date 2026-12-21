"""M33 maps and M14's snippet witness handoffs; I3 resolution is named work."""
from __future__ import annotations

import asyncio
import contextvars
import threading
from functools import partial
from unittest.mock import AsyncMock

import pytest

from carried_index_harness import Meter, TARGET_ROOT, account_rows, make_view, successor
from test_cache_metrics import pinned, reset_carried_facts
from test_carried_index import isolated_registry
from test_i2_scoped_reads import assert_scoped
from workflowy_mcp import cache_index as ci
from workflowy_mcp.client import api_client_nexus as nexus

ROOT = "2222aaaa-1111-4111-8111-111111111111"


@pytest.mark.parametrize("handle", [ROOT, ROOT[:8]])
def test_i2_snippet_uuid_map_flat_private_and_actual_copy_mutant(monkeypatch, isolated_registry, handle):
    shapes = []
    for size in (30_000, 60_000):
        reset_carried_facts()
        meter = Meter()
        with monkeypatch.context() as mp, meter.active(mp):
            rows = account_rows(size)
            rows[1] = {**rows[1], "id": ROOT}
            for row in rows:
                if row.get("parent_id") == TARGET_ROOT:
                    row["parent_id"] = ROOT
            base = make_view(rows)
            ci.index_facts(base, "identity")
            active = [base.nodes_export["nodes"]]
            current = [base]
            mp.setattr(nexus, "_live_nodes_for_symbol_legs", AsyncMock(side_effect=lambda client: (
                active[0], current[0] if active[0] is current[0].nodes_export["nodes"] else None)))
            archive_keys = nexus._archive_keys_of

            def archive_phase(nodes, *, view=...):
                proven = ci.pinned_view(nodes) if view is ... else view
                before = meter.phase_counts("I4:M20")["map_iter"]
                with meter.phase("I4:M20"):
                    answer = archive_keys(nodes, view=view)
                if proven is not None and nodes is proven.nodes_by_id:
                    assert meter.phase_counts("I4:M20")["map_iter"] - before == 0
                return answer

            mp.setattr(nexus, "_archive_keys_of", archive_phase)
            client = object.__new__(nexus.WorkFlowyClientNexus)
            loop_thread = threading.get_ident()
            seen = []

            async def extract(node_id, node, nodes, context, *, view=None):
                assert threading.get_ident() != loop_thread
                if active[0] is current[0].nodes_export["nodes"]:
                    assert nodes is current[0].nodes_by_id
                    assert view is current[0]
                else:
                    assert nodes is not current[0].nodes_by_id
                    assert view is None
                seen.append(node["id"])
                return {"id": node["id"], "context": context}

            mp.setattr(client, "get_code_snippet_for_resolved_node", extract)

            async def call(v):
                with pinned(v):
                    return await client.beacon_get_code_snippet(handle, context=0)

            with meter.phase("same"):
                expected = asyncio.run(call(base))
            after = successor(base, {"leaf-0000000": {"modifiedAt": 42}})
            ci.index_facts(after, "identity")
            active[0], current[0] = after.nodes_export["nodes"], after
            with meter.phase("after"):
                assert asyncio.run(call(after)) == expected
            for phase in ("same", "after", "patch"):
                assert_scoped(meter.phase_counts(phase))
            shapes.append(tuple(meter.phase_counts(p) for p in ("same", "after", "patch")))
            assert seen == [ROOT, ROOT]
            active[0] = list(after.nodes_export["nodes"])
            assert asyncio.run(call(after)) == expected
            active[0] = after.nodes_export["nodes"]
            original = client.beacon_get_code_snippet

            async def mutant(*args, **kwargs):
                dict(after.nodes_by_id)
                return await original(*args, **kwargs)

            mp.setattr(client, "beacon_get_code_snippet", mutant)
            with meter.phase("mutant"):
                assert asyncio.run(call(after)) == expected
            with pytest.raises(AssertionError):
                assert_scoped(meter.phase_counts("mutant"))
    assert shapes[0] == shapes[1]


def test_i2_snippet_uuid_miss_prepares_heavy_identity_on_the_loop(monkeypatch, isolated_registry):
    meter = Meter()
    with meter.active(monkeypatch):
        rows = account_rows(80)
        rows[1] = {**rows[1], "id": ROOT}
        base = make_view(rows)
        ci.index_facts(base, "identity")
        after = successor(base, {"target-a": {"name": "[ap:NEW] Renamed"}})
        monkeypatch.setattr(nexus, "_live_nodes_for_symbol_legs", AsyncMock(return_value=(after.nodes_export["nodes"], after)))
        client = object.__new__(nexus.WorkFlowyClientNexus)
        seen = []

        async def extract(node_id, node, nodes, context, *, view=None):
            assert nodes is after.nodes_by_id
            assert view is after
            seen.append(node["id"])
            return node["id"]

        monkeypatch.setattr(client, "get_code_snippet_for_resolved_node", extract)
        resolver = nexus.resolve_uuid_like_node_handle

        def installed(*args, **kwargs):
            assert ci.installed_facts(after, "identity") is not None
            return resolver(*args, **kwargs)

        monkeypatch.setattr(nexus, "resolve_uuid_like_node_handle", installed)
        loop_thread = threading.get_ident()

        async def scenario():
            with pinned(after):
                return await client.beacon_get_code_snippet(ROOT[:8])

        assert asyncio.run(scenario()) == ROOT and seen == [ROOT]
        assert loop_thread not in meter.patch_threads["identity"]
        assert ci.counters_snapshot()["identity"]["fresh_builds"] == 1


def snippet_witness_fixture(tmp_path, size, kind):
    from test_i2_symbol_reads import beacon_disk_rows

    rows = beacon_disk_rows(tmp_path, size)
    path = tmp_path / "same.md"
    path.write_text("# Same\nfirst\n\n<!--\n@beacon[\nid=fixture@mdsecond,\n"
                    "slice_labels=two,\nkind=ast,\n]\n-->\n# Same\nsecond\n", encoding="utf-8")
    for row in rows:
        if row["id"] == "md-file":
            row["note"] = f"Path: {path}"
        elif row["id"] == "md-second" and kind == "markdown-beacon":
            row["note"] += "\nBEACON (AST)\nid: fixture@mdsecond\nkind: ast"
    target = "twin-second" if kind == "python" else "md-second"
    symbol = {"python": "fixture@second", "markdown-beacon": "fixture@mdsecond",
              "markdown-path": "Same"}[kind]
    return rows, target, symbol


@pytest.mark.parametrize("origin", ["uuid", "symbol", "tier"])
@pytest.mark.parametrize("kind", ["python", "markdown-beacon", "markdown-path"])
def test_i2_snippet_starts_flat_private_empty_context_and_actual_scan_mutant(
    tmp_path, monkeypatch, isolated_registry, origin, kind,
):
    """All three real starts and Layer 4; only IO/config is doubled, not readers."""
    import nexus_map_codebase as mapper
    from workflowy_mcp import server
    from test_i2_symbol_reads import attribute_m20

    shapes = []
    for size in (30_000, 60_000):
        reset_carried_facts()
        gauge = Meter()
        folder = tmp_path / str(size)
        folder.mkdir()
        with monkeypatch.context() as mp, gauge.active(mp):
            rows, target, symbol = snippet_witness_fixture(folder, size, kind)
            base = make_view(rows)
            current, private = [base], [False]
            active_rows, active_map = [base.nodes_export["nodes"]], [base.nodes_by_id]
            mp.setattr(nexus, "_live_nodes_for_symbol_legs", AsyncMock(side_effect=lambda client: (
                active_rows[0], current[0] if active_rows[0] is current[0].nodes_export["nodes"] else None)))
            attribute_m20(mp, gauge)
            resolver = nexus._resolve_symbol_candidates_sync

            def symbol_phase(*args, **kwargs):
                with gauge.phase("I3:symbol-resolution"):
                    return resolver(*args, **kwargs)  # actual index build/setup, not a stub

            mp.setattr(nexus, "_resolve_symbol_candidates_sync", symbol_phase)
            proof, loop_thread = ci.pinned_view, threading.get_ident()

            def loop_proof(*args):
                assert threading.get_ident() == loop_thread, "worker used a copied Context proof"
                return proof(*args)

            mp.setattr(ci, "pinned_view", loop_proof)
            to_thread = asyncio.to_thread

            async def empty_worker(function, *args, **kwargs):
                label = gauge._label()

                def run():
                    with gauge.phase(label):
                        return contextvars.Context().run(partial(function, *args, **kwargs))

                return await to_thread(run)

            mp.setattr(asyncio, "to_thread", empty_worker)
            actual_worker = ci._data_worker
            async def measured_worker(function, *args, **kwargs):
                label = gauge._label()
                def measured():
                    with gauge.phase(label):
                        return function(*args, **kwargs)
                return await actual_worker(measured)
            mp.setattr(ci, "_data_worker", measured_worker)
            mp.setattr(server, "_data_worker", measured_worker)
            client = object.__new__(nexus.WorkFlowyClientNexus)
            actual_extract = nexus.WorkFlowyClientNexus._extract_code_snippet_for_resolved_node
            seen = []

            def extract(node_id, node, nodes, context, *, view=None):
                assert threading.get_ident() != loop_thread
                assert view is (None if private[0] else current[0])
                assert (nodes is current[0].nodes_by_id) is (not private[0])
                if not private[0]:
                    family = nexus.BEACON_TWIN_TOPOLOGY if kind == "python" else "topology:OR_TRUTHY:RAW"
                    assert ci.installed_facts(view, family) is not None
                seen.append(view)
                return actual_extract(node_id, node, nodes, context, view=view)

            mp.setattr(nexus.WorkFlowyClientNexus, "_extract_code_snippet_for_resolved_node",
                       staticmethod(extract))

            async def call():
                with pinned(current[0]):
                    if origin == "uuid":
                        return await client.beacon_get_code_snippet(target, context=0)
                    if origin == "symbol":
                        return await client.read_text_snippet_by_symbol(
                            None, symbol, context=0, scope_root_ids=[target])
                    shadow = {"id": target, "name": "shadow", "note": "original", "children": []}
                    failures = await server._apply_render_symbols_tier(
                        shadow, active_map[0], client, {target}, tier="context", context_lines=2, tail_lines=0)
                    assert not failures, failures
                    return shadow

            expected = asyncio.run(call())
            seeded = ci.counters_snapshot()
            after = successor(base, {"leaf-0000000": {"note": "unrelated"}})
            current[0], active_rows[0], active_map[0] = after, after.nodes_export["nodes"], after.nodes_by_id
            with gauge.phase("after"):
                assert asyncio.run(call()) == expected
            settled = ci.counters_snapshot()
            with gauge.phase("same"):
                assert asyncio.run(call()) == expected
            assert ci.counters_snapshot() == settled
            assert any(counts["fresh_builds"] for counts in seeded.values())
            for name, counts in settled.items():
                if not seeded[name]["fresh_builds"]:
                    assert counts == seeded[name], (name, "unused family was demanded")
                    continue
                assert counts["fresh_builds"] == seeded[name]["fresh_builds"] == 1
                assert counts["unexpected_fresh_builds"] == 0
                assert counts["carries"] == 1
            for phase in ("after", "same", "patch"):
                assert_scoped(gauge.phase_counts(phase))
            assert all(loop_thread not in threads for threads in gauge.patch_threads.values())
            shapes.append(tuple(gauge.phase_counts(p) for p in ("after", "same", "patch")))
            private[0] = True
            active_rows[0], active_map[0] = list(after.nodes_export["nodes"]), dict(after.nodes_by_id)
            assert asyncio.run(call()) == expected
            assert ci.counters_snapshot() == settled  # equal private data acquired no facts
            private[0] = False
            active_rows[0], active_map[0] = after.nodes_export["nodes"], after.nodes_by_id
            owner, name = ((mapper, "_beacon_cache_twin_witness") if kind == "python"
                           else (nexus, "_compute_same_name_sibling_ordinal"))
            witness = getattr(owner, name)

            def old_scan(nodes, node, *, view=None):
                return witness(nodes, node, view=None)  # actual old whole-map witness kernel

            mp.setattr(owner, name, old_scan)
            with gauge.phase("mutant"):
                assert asyncio.run(call()) == expected
            with pytest.raises(AssertionError):
                assert_scoped(gauge.phase_counts("mutant"))
            assert gauge.phase_counts("mutant")["map_iter"] >= size
            assert seen[-1] is after and None in seen
    assert shapes[0] == shapes[1]


@pytest.mark.parametrize("outcome", ["extraction", "unexpected"])
def test_i2_snippet_decorator_handed_view_keeps_old_marked_errors(tmp_path, monkeypatch, isolated_registry, outcome):
    """Frozen pre-leg wrapper versus the handed-view wrapper, inside real Layer 4."""
    from functools import wraps
    import beacon_obtain_code_snippet as snippets
    from workflowy_mcp.beacon_snippet import mark_snippet_error, snippet_note_identity

    # Exact d987752 / 8ac24d3 exception/identity adapter, before the one operand.
    def old_wrapper(function):
        @wraps(function)
        async def extract(self, beacon_node_id, beacon_node, nodes_by_id, context=10):
            try:
                return await function(self, beacon_node_id, beacon_node, nodes_by_id, context)
            except Exception as error:
                bid, _kind, _present = snippet_note_identity(beacon_node.get("note") or beacon_node.get("no") or "")
                raise mark_snippet_error(error, beacon_id=getattr(error, "source_extraction", {}).get("beacon_id", bid),
                                         resolved_node_id=str(beacon_node.get("id") or beacon_node_id))
        return extract

    rows, target, _ = snippet_witness_fixture(tmp_path, 80, "python")
    view = make_view(rows)
    asyncio.run(nexus.prepare_beacon_witnesses(view.nodes_by_id, [target], view=view))

    def fail(*args, **kwargs):
        error = ValueError("cannot extract current source")
        if outcome == "extraction":
            error.candidates = [{"line": 6, "name": "same"}]
            error.source_extraction = {"beacon_id": "disk@identity", "outcome": "ambiguous"}
        raise error

    if outcome == "extraction":
        monkeypatch.setattr(snippets, "get_snippet_data", fail)
    else:
        # Outside Layer 4's source-helper except: the decorator must retain
        # the unexpected exception's own type, not manufacture NetworkError.
        monkeypatch.setattr(nexus, "snippet_note_identity", fail)
    client = object.__new__(nexus.WorkFlowyClientNexus)
    body = nexus.WorkFlowyClientNexus._extract_code_snippet_for_resolved_node.__wrapped__
    async def inner(self, beacon_node_id, beacon_node, nodes_by_id, context):
        return body(beacon_node_id, beacon_node, nodes_by_id, context)
    old = old_wrapper(inner)

    async def capture(function, **kwargs):
        with pytest.raises(Exception) as raised:
            await function(client, target, view.nodes_by_id[target], view.nodes_by_id, 0, **kwargs)
        error = raised.value
        return (type(error).__name__, str(error), getattr(error, "candidates", None),
                error.source_extraction_failed, error.source_extraction)

    expected = asyncio.run(capture(old))
    actual = asyncio.run(capture(nexus.WorkFlowyClientNexus.get_code_snippet_for_resolved_node, view=view))
    assert actual == expected
    assert actual[0] == ("NetworkError" if outcome == "extraction" else "ValueError")
    assert actual[3] is True
    assert actual[4]["resolved_node_id"] == target
    assert actual[4]["beacon_id"] == "fixture@second"  # the enclosing beacon identity wins, as before
    assert actual[2] == ([{"line": 6, "name": "same"}] if outcome == "extraction" else None)
