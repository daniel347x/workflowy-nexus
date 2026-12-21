"""I2 C1 heading producers and explicit modal worker operands.

The modal/DOM facts are end to end here. Symbol-report cells deliberately
isolate its still-pending C3 resolver/LCA from the C1 collision producer.
These are structural counts, not timing gates or a whole-unit I2-T2 claim.
"""
from __future__ import annotations

import asyncio
import copy
import contextvars
import json
import threading
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from carried_index_harness import Meter, TARGET_ROOT, UUID_A, UUID_B, account_rows, make_view, successor
from coherence_harness import make_boundary_capable
from test_cache_metrics import pinned, reset_carried_facts
from test_carried_index import isolated_registry
from test_i2_heading_reads import DISPLAY_IDS, projected_root
from test_i2_scoped_reads import assert_scoped
from workflowy_mcp import cache_index as ci, dock_peek_metrics as dock, node_child_counts as counts, server
from workflowy_mcp.client import api_client_nexus as nexus


@pytest.fixture(autouse=True)
def measure_joined_presentation_workers(monkeypatch):
    """Carry only the test's scalar phase label, never the request Context."""
    real_worker = ci._data_worker

    async def measured(function, *args, **kwargs):
        from carried_index_harness import _METER
        meter = _METER
        label = meter._label() if meter is not None else None

        def run():
            if meter is None:
                return function(*args, **kwargs)
            with meter.phase(label):
                return function(*args, **kwargs)

        return await real_worker(run)

    monkeypatch.setattr(ci, "_data_worker", measured)
    monkeypatch.setattr(server, "_data_worker", measured)


def client_for(v):
    client = object.__new__(nexus.WorkFlowyClientNexus)
    client._get_nodes_export_cache_nodes = lambda: v.nodes_export["nodes"]
    return client


def warm(v):
    ci.index_facts(v, "sizes")
    ci.index_facts(v, "identity")


def query(v, origin, monkeypatch, output_file=None):
    client = client_for(v)
    monkeypatch.setattr(server, "get_client", lambda: client)
    if origin == "context":
        return client._build_modal_render_context(
            projected_root(), cache_by_id=v.nodes_by_id, cache_view=v,
        )
    if origin.startswith("glimpse"):
        monkeypatch.setattr(nexus, "_log_glimpse_to_file", lambda *a, **kw: None)
        if origin == "glimpse-fallback":
            from test_live_dom_glimpse_materializer_parity import _break_first_compose
            _break_first_compose(monkeypatch)

        async def glimpse():
            queue = asyncio.Queue()

            class Socket:
                async def send(self, raw):
                    request = json.loads(raw)
                    root = copy.deepcopy(projected_root())
                    await queue.put({"success": True, "request_id": request["request_id"],
                                     "root": root, "children": root["children"], "node_count": 5, "depth": 2})

            return await client.workflowy_glimpse(
                _ws_connection=Socket(), _ws_queue=queue, as_markdown=True, headings_only=True,
                **({"output_file": str(output_file)} if origin == "glimpse-fallback" else {}),
            )

        result = asyncio.run(glimpse())
        if origin == "glimpse-fallback":
            assert result["success"] and result["bytes_written"] == len(output_file.read_bytes())
            return {"ack": result, "preview_markdown": output_file.read_text()}
        return result
    return asyncio.run(server._glimpse_dispatch_dom_capture(
        captured_tree=projected_root(), root_uuid_hint=TARGET_ROOT, focus=None,
        as_markdown=True, headings_only=True, sort_by=None, sort_direction="asc",
        since=None, output_file=None,
    ))


@pytest.mark.parametrize("origin", ["context", "dom", "glimpse", "glimpse-fallback"])
def test_i2_modal_heading_facts_flat_across_account_doubling(monkeypatch, tmp_path, isolated_registry, origin):
    shapes = []
    for size in (30_000, 60_000):
        reset_carried_facts()
        meter = Meter()
        with monkeypatch.context() as mp, meter.active(mp):
            base = make_view(account_rows(size))
            warm(base)
            with pinned(base), meter.phase("same"):
                before = query(base, origin, mp, tmp_path / "fallback.md")
            if origin == "context":
                for key in ("direct_child_counts", "source_metrics"):
                    assert set(before[key]) == set(DISPLAY_IDS)
                assert before["direct_child_counts"][TARGET_ROOT] == 3
                assert before["source_metrics"][TARGET_ROOT]["descendant_count"] > len(DISPLAY_IDS) - 1
                assert set(before["uuid_prefix_collisions"]) == {"abcdef01"}
            else:
                assert "▸3 · desc:" in before["preview_markdown"]
            after = successor(base, {"leaf-0000000": {"note": "Unrelated growth 📊"}})
            warm(after)
            with pinned(after), meter.phase("after"):
                current = query(after, origin, mp, tmp_path / "fallback.md")
            if origin == "context":
                assert all(current[k] == before[k] for k in ("direct_child_counts", "source_metrics", "uuid_prefix_collisions"))
            else:
                assert current == before
            same, carried = meter.phase_counts("same"), meter.phase_counts("after")
            assert_scoped(same)
            assert_scoped(carried)
            shapes.append((same, carried, meter.phase_counts("patch")))
    assert shapes[0] == shapes[1]


@pytest.mark.parametrize("origin", ["context", "dom", "glimpse", "glimpse-fallback"])
@pytest.mark.parametrize("helper", ["counts", "metrics", "collisions"])
def test_i2_modal_cells_reject_planted_account_walk(monkeypatch, tmp_path, isolated_registry, origin, helper):
    meter = Meter()
    with meter.active(monkeypatch):
        v = make_view(account_rows(80))
        warm(v)
        module, name = {
            "counts": (counts, "build_direct_child_counts"),
            "metrics": (dock, "build_render_source_metrics"),
            "collisions": (nexus, "build_uuid_prefix_collisions"),
        }[helper]
        original = getattr(module, name)
        with pinned(v), meter.phase("control"):
            query(v, origin, monkeypatch, tmp_path / "fallback.md")
        assert_scoped(meter.phase_counts("control"))

        def mutant(*args, **kwargs):
            dict(v.nodes_by_id.items())
            return original(*args, **kwargs)

        monkeypatch.setattr(module, name, mutant)
        with pinned(v), meter.phase("mutant"):
            query(v, origin, monkeypatch, tmp_path / "fallback.md")
        with pytest.raises(AssertionError):
            assert_scoped(meter.phase_counts("mutant"))


def test_i2_selected_heading_helpers_return_owned_known_cells(monkeypatch, isolated_registry):
    v = make_view(account_rows(80))
    warm(v)
    ids = (TARGET_ROOT, UUID_A, "absent", TARGET_ROOT)
    private = dict(v.nodes_by_id)
    expected_metrics = dock.build_render_source_metrics(private, [TARGET_ROOT], node_ids=ids, view=None)
    with pinned(v):
        result = counts.build_direct_child_counts(v.nodes_by_id, node_ids=ids)
        assert result == {TARGET_ROOT: 3, UUID_A: 0}
        result[TARGET_ROOT] = 999
        assert ci.index_facts(v, "counts")[TARGET_ROOT] == 3
        metrics = dock.build_render_source_metrics(v.nodes_by_id, [TARGET_ROOT], node_ids=ids)
        assert metrics == expected_metrics
        metrics[TARGET_ROOT]["child_count"] = 999
        assert ci.index_facts(v, "sizes")[TARGET_ROOT].metrics()["child_count"] == 3
    assert ci.pinned_view(private) is None
    assert dock.render_forest_node_ids([projected_root()]) == DISPLAY_IDS


@pytest.mark.parametrize("mode", ["snapshot", "rows_only", "single"])
def test_i2_modal_front_hands_prepared_view_to_empty_context_worker(monkeypatch, isolated_registry, mode):
    from workflowy_mcp.coherence.cache_view import CacheViewPublisher

    meter = Meter()
    with meter.active(monkeypatch):
        base = make_view(account_rows(80))
        warm(base)
        after = successor(base, {f"leaf-{i:07d}": {"name": f"[ap:NEW{i}] Changed"} for i in range(80)})
        client = make_boundary_capable(object.__new__(server.WorkFlowyClient), nodes=[])
        client._cache_view_publisher = CacheViewPublisher(after)
        client._capture_view_and_dirty = lambda: (after, frozenset())
        monkeypatch.setattr(server, "get_client", lambda: client)
        websocket = SimpleNamespace(send=AsyncMock())
        loop_thread = threading.get_ident()
        proof = ci.pinned_view

        def loop_proof(*args, **kwargs):
            assert threading.get_ident() == loop_thread, "worker attempted a ContextVar view proof"
            return proof(*args, **kwargs)

        for module in (ci, dock, counts):
            monkeypatch.setattr(module, "pinned_view", loop_proof)
        real_worker = ci._data_worker
        handed = []

        async def empty_worker(function, *args, **kwargs):
            if function.__name__ == "_md_perf_tree_dims":
                return await real_worker(function, *args, **kwargs)
            assert kwargs["cache_view"] is after and kwargs["cache_by_id"] is after.nodes_by_id
            for family in (ci.TOPOLOGY, "counts", "sizes", "identity"):
                assert ci.installed_facts(after, family) is not None
            before = ci.counters_snapshot()

            def run():
                with meter.phase("worker"):
                    from workflowy_mcp.coherence.operation_cache import current_operation_cache
                    assert current_operation_cache(required=False) is None
                    return function(*args, **kwargs)

            answer = await real_worker(run)
            assert ci.counters_snapshot() == before
            handed.append(function.__name__)
            return answer

        monkeypatch.setattr(server, "_data_worker", empty_worker)
        asyncio.run(server._handle_render_markdown_modal({
            "request_id": "i2-modal", "mode": mode, "visible_tree": projected_root(), "headings_only": True,
        }, websocket))
        frames = [json.loads(call.args[0]) for call in websocket.send.await_args_list]
        assert len(frames) == 1 and frames[0]["success"], frames
        assert len(handed) == 1
        assert_scoped(meter.phase_counts("worker"))
        for family in (ci.TOPOLOGY, "counts", "identity"):
            assert meter.patch_threads[family] and loop_thread not in meter.patch_threads[family]


def test_i2_modal_explicit_view_does_not_depend_on_worker_context(monkeypatch, isolated_registry):
    v = make_view(account_rows(80))
    warm(v)
    client = client_for(v)
    client._get_nodes_export_cache_nodes = lambda: (_ for _ in ()).throw(AssertionError("worker reacquired cache"))
    assert client._modal_cache_nodes_by_id(view=v) is v.nodes_by_id
    result = contextvars.Context().run(client.compose_markdown_modal_snapshot, projected_root(),
                                       headings_only=True, cache_by_id=v.nodes_by_id, cache_view=v)
    assert result["success"] and len(result["rows"]) == len(DISPLAY_IDS)
    assert ci.counters_snapshot()["identity"]["fresh_builds"] == 1


def test_i2_modal_keeps_preexisting_since_name_error(isolated_registry):
    from workflowy_mcp.glimpse_since_policy import SinceSpec

    v = make_view(account_rows(80))
    client = client_for(v)
    with pinned(v), pytest.raises(NameError, match="recent_by"):
        client._build_modal_render_context(
            projected_root(), since=SinceSpec(form="item_count", count=1),
            cache_by_id=v.nodes_by_id, cache_view=v,
        )


@pytest.mark.parametrize("child_count", [0, 15])
@pytest.mark.parametrize("mode", ["snapshot", "row"])
def test_i2_modal_dock_curated_empty_window_keeps_signpost_count(
    monkeypatch, isolated_registry, child_count, mode,
):
    """C0: an empty document still has a navigable root and row snapshot."""
    from workflowy_mcp.cache_render_spec import RenderProjectionSpec
    from workflowy_mcp.coherence.cache_view import CacheViewPublisher
    from workflowy_mcp.glimpse_since_policy import SinceSpec
    from test_render_slice_modal_spec_e3 import _FakeCaptureWebsocket

    rows = [{"id": TARGET_ROOT, "name": "Dock #wfy-ns #cursor", "note": "",
             "parent_id": None, "createdAt": 100}]
    rows.extend({"id": f"child-{i}", "name": f"Uncurated {i}", "note": "",
                 "parent_id": TARGET_ROOT, "priority": i, "createdAt": i + 1}
                for i in range(child_count))
    v = make_view(rows)
    client = make_boundary_capable(object.__new__(server.WorkFlowyClient), nodes=[])
    client._cache_view_publisher = CacheViewPublisher(v)
    client._capture_view_and_dirty = lambda: (v, frozenset())
    monkeypatch.setattr(server, "get_client", lambda: client)
    group_id = "grp-i2-c0"
    config = {
        "expand_groups": [{"id": group_id, "name": "C0", "root_uuid": TARGET_ROOT,
                           "prefixes": ["cursor"]}],
        "active_group": None, "f8_postfix_auto_expand": "expand",
        "f8_postfix_suppress": "suppress", "f8_postfix_deprecated": "deprecated",
        "f8_global_never_expand_tags": ["wfy-suppress"],
        "note_session_tags": ["wfy-ns"], "note_session_local_postfixes": ["local"],
    }
    monkeypatch.setattr(server, "_read_slice_group_config_nested", AsyncMock(return_value=(config, None)))
    scopes = []
    real_counts = counts.build_direct_child_counts

    def scoped_counts(*args, **kwargs):
        scopes.append(kwargs.get("node_ids"))
        return real_counts(*args, **kwargs)

    monkeypatch.setattr(counts, "build_direct_child_counts", scoped_counts)
    spec = RenderProjectionSpec.normalize_from_glimpse_args(
        group_id=group_id, headings_only=True, since=SinceSpec(form="curated"),
        focus=({"mode": "row", "uuid": TARGET_ROOT, "ancestor_path": [], "occurrence": 0}
               if mode == "row" else None),
    )
    ws = _FakeCaptureWebsocket()
    asyncio.run(server._handle_render_slice_modal({
        "action": "render_slice_row" if mode == "row" else "render_slice_modal",
        "request_id": "i2-c0", "endpoint_id": "tab-c0",
        "render_spec": spec.to_render_spec_blob(),
    }, ws))
    reply = ws.sent[-1]
    assert reply["success"], reply
    if mode == "snapshot":
        assert reply["empty_window"] and reply["node_count"] == 0
        assert reply["markdown"] == ""
        assert [row["uuid"] for row in reply["rows"]] == [TARGET_ROOT]
        assert len(reply["renders"]) == 1
        markdown = next(iter(reply["renders"].values()))["markdown"]
    else:
        assert not reply.get("slice_row_stale")
        markdown = reply["markdown"]
    assert f"Dock #wfy-ns #cursor ▸{child_count}" in markdown
    assert "▸?" not in markdown
    assert scopes == [(TARGET_ROOT,)]  # owned fact scope, never the account


@pytest.mark.parametrize("plant", [False, True])
def test_i2_modal_heading_scope_covers_every_document_root(monkeypatch, isolated_registry, plant):
    """The document forest can be wider than its first navigable row tree."""
    from workflowy_mcp.coherence.cache_view import CacheViewPublisher
    from test_render_slice_modal_spec_e3 import _FakeCaptureWebsocket, _to_wire_frame

    current = make_view(account_rows(80))
    client = make_boundary_capable(object.__new__(server.WorkFlowyClient), nodes=[])
    client._cache_view_publisher = CacheViewPublisher(current)
    client._capture_view_and_dirty = lambda: (current, frozenset())
    monkeypatch.setattr(server, "get_client", lambda: client)
    forest = [{"id": uid, "name": current.nodes_by_id[uid]["name"],
               "note": current.nodes_by_id[uid].get("note"), "children": []}
              for uid in ("target-a", UUID_A)]
    # Exercise the producer against the Stage-2 forest contract directly;
    # neither the composer nor any heading-fact builder is doubled.
    monkeypatch.setattr(server, "prepare_stage2_render_forest",
                        lambda **kw: (forest, None, False, 2, 0, None))
    if plant:
        real = dock.render_forest_node_ids
        monkeypatch.setattr(dock, "render_forest_node_ids", lambda roots: real(roots[:1]))
    ws = _FakeCaptureWebsocket()
    asyncio.run(server._handle_render_slice_modal(_to_wire_frame({
        "action": "render_slice_modal", "request_id": "all-heading-roots",
        "root_uuid": TARGET_ROOT, "headings_only": True,
    }), ws))
    reply = ws.sent[-1]
    assert reply["success"], reply

    def complete_heading_facts():
        assert reply["markdown"].count("▸0") == 2
        assert "▸?" not in reply["markdown"]

    if plant:
        with pytest.raises(AssertionError):
            complete_heading_facts()
    else:
        complete_heading_facts()


@pytest.mark.parametrize("plant", [False, True])
def test_i2_slice_modal_heading_producer_scoped_interval(monkeypatch, isolated_registry, plant):
    """Actual handler; pending M03/M20 work is outside this named interval."""
    from workflowy_mcp.coherence.cache_view import CacheViewPublisher
    from test_render_slice_modal_spec_e3 import _FakeCaptureWebsocket, _to_wire_frame

    meter = Meter()
    with meter.active(monkeypatch):
        v = make_view(account_rows(80))
        warm(v)
        client = make_boundary_capable(object.__new__(server.WorkFlowyClient), nodes=[])
        client._cache_view_publisher = CacheViewPublisher(v)
        client._capture_view_and_dirty = lambda: (v, frozenset())
        monkeypatch.setattr(server, "get_client", lambda: client)
        calls = []
        for module, name, scope in ((counts, "build_direct_child_counts", "node_ids"),
                                    (dock, "build_render_source_metrics", "node_ids"),
                                    (nexus, "build_uuid_prefix_collisions", "for_ids")):
            real = getattr(module, name)

            def measured(*args, _real=real, _scope=scope, **kwargs):
                calls.append((_real.__name__, kwargs.get(_scope)))
                if plant:
                    kwargs.pop(_scope, None)  # the actual producer's old full-map request
                with meter.phase("heading-producer"):
                    return _real(*args, **kwargs)

            monkeypatch.setattr(module, name, measured)
        websocket = _FakeCaptureWebsocket()
        asyncio.run(server._handle_render_slice_modal(_to_wire_frame({
            "action": "render_slice_modal", "request_id": "i2-slice", "root_uuid": TARGET_ROOT,
            "headings_only": True, "max_prerender_chars": 100_000,
        }), websocket))
        assert websocket.sent[-1]["success"], websocket.sent
        assert len(calls) >= 3 and all(scope is not None for _, scope in calls)
        if plant:
            with pytest.raises(AssertionError):
                assert_scoped(meter.phase_counts("heading-producer"))
        else:
            assert_scoped(meter.phase_counts("heading-producer"))


@pytest.mark.parametrize("plant", [False, True])
def test_i2_symbol_report_collision_tail_is_scoped(monkeypatch, isolated_registry, plant):
    """C3 resolution/LCA are named doubles, not silently claimed routed."""
    meter = Meter()
    with meter.active(monkeypatch):
        v = make_view(account_rows(80))
        warm(v)
        core = {
            "ok": True, "resolved_ids": set(), "records": [],
            "resolution_report": {"ambiguous": [{"item": "amb", "candidates": [
                {"uuid": UUID_A, "name": "A"}, {"uuid": UUID_B, "name": "B"},
            ]}]},
        }
        monkeypatch.setattr(server, "_resolve_lightning_rod_symbol_items_from_cache", AsyncMock(return_value=core))
        monkeypatch.setattr(server, "compute_lca_from_cache", lambda *_: TARGET_ROOT)
        real = nexus.build_uuid_prefix_collisions
        if plant:
            monkeypatch.setattr(nexus, "build_uuid_prefix_collisions", lambda ids, **kw: real(ids))
        with pinned(v), meter.phase("report"):
            result = asyncio.run(server._project_render_symbols_from_cache(
                cache_by_id=v.nodes_by_id, symbols=["amb"], resolved_roots=[TARGET_ROOT], suppress_tags=[],
            ))
        assert result["ok"] and "abcdef011" in result["report_markdown"] and "abcdef012" in result["report_markdown"]
        if plant:
            with pytest.raises(AssertionError):
                assert_scoped(meter.phase_counts("report"))
        else:
            assert_scoped(meter.phase_counts("report"))
            legacy = real(dict(v.nodes_by_id), view=None)
            monkeypatch.setattr(nexus, "build_uuid_prefix_collisions", lambda *a, **kw: legacy)
            with pinned(v):
                old_shape = asyncio.run(server._project_render_symbols_from_cache(
                    cache_by_id=v.nodes_by_id, symbols=["amb"], resolved_roots=[TARGET_ROOT], suppress_tags=[],
                ))
            assert old_shape == result
