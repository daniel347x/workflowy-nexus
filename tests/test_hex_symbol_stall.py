"""Incident regression: node-handle misses never become abandoned symbol scans."""
import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from workflowy_mcp import cache_index as ci
from workflowy_mcp import server
from workflowy_mcp.client import api_client_nexus as nexus
from test_carried_index import isolated_registry, view
from test_symbol_resolution_index import build_corpus


ROOT = "11111111-0000-4000-8000-000000000001"
NODE = "22222222-0000-4000-8000-000000000001"


@pytest.mark.parametrize("item", ["deadbeef", "[DEADBEEF]", "deadbeef-0000-4000-8000-000000000000"])
@pytest.mark.parametrize("archive_hit", [False, True])
def test_uuid_miss_goes_to_archive_then_unresolved_without_symbol_work(monkeypatch, item, archive_hit):
    client = SimpleNamespace(read_uuid_from_symbol=AsyncMock(return_value={"candidates": []}))
    monkeypatch.setattr(server, "get_client", lambda: client)
    nodes = {ROOT: {"id": ROOT}, NODE: {"id": NODE, "parent_id": ROOT}}
    universes = []

    def uuid_leg(_item, _nodes, *, universe, **_kwargs):
        universes.append(universe)
        return {"resolved_uuid": NODE} if archive_hit and universe == "archive" else {}

    monkeypatch.setattr(nexus, "resolve_uuid_like_node_handle", uuid_leg)
    result = asyncio.run(server._resolve_lightning_rod_symbol_items_from_cache(
        cache_by_id=nodes, symbols=[item], resolved_roots=[ROOT], view=None,
    ))
    assert universes == ["live", "archive"]
    client.read_uuid_from_symbol.assert_not_awaited()
    assert result["records"][0]["status"] == ("resolved" if archive_hit else "unresolved")


def test_explicit_symbol_favor_still_resolves_a_hex_named_function(monkeypatch):
    client = SimpleNamespace(read_uuid_from_symbol=AsyncMock(
        return_value={"candidates": [{"uuid": NODE}]}))
    monkeypatch.setattr(server, "get_client", lambda: client)
    result = asyncio.run(server._resolve_lightning_rod_symbol_items_from_cache(
        cache_by_id={ROOT: {"id": ROOT}, NODE: {"id": NODE, "parent_id": ROOT}},
        symbols=["deadbeef"], resolved_roots=[ROOT], view=None, favor="symbol",
    ))
    assert result["resolved_ids"] == {NODE}
    assert client.read_uuid_from_symbol.await_count == 1


def test_hex_named_code_uses_the_real_symbol_engine_when_explicitly_requested(monkeypatch, isolated_registry):
    rows = build_corpus()
    root, file = rows[0]["id"], rows[1]["id"]
    target = "abcdef01-0000-4000-8000-000000000001"
    rows.append({"id": target, "name": "def deadbeef()", "note": "AST_QUALNAME: deadbeef\n", "parent_id": file})
    data = view(rows)
    client = object.__new__(nexus.WorkFlowyClientNexus)
    monkeypatch.setattr(server, "get_client", lambda: client)
    result = asyncio.run(server._resolve_lightning_rod_symbol_items_from_cache(
        cache_by_id=data.nodes_by_id, symbols=["deadbeef"], resolved_roots=[root],
        view=data, symbol_view=data, favor="symbol",
    ))
    assert result["resolved_ids"] == {target}


def test_render_nodes_forces_handle_routing_even_with_symbol_favor(monkeypatch):
    seen = []

    async def render(**kwargs):
        seen.append(kwargs)
        return "Node render"

    monkeypatch.setattr(server, "_lightning_rod_legacy_impl", render)
    result = asyncio.run(server.build_lightning_rod_registry().resolve("render_nodes").handler({
        "symbols": ["deadbeef"], "root_handles": [ROOT], "favor": "symbol",
    }))
    assert result == "Node render"
    assert seen[0]["favor"] == "uuid"


@pytest.mark.parametrize("entry", ["snippet", "resolve", "legacy_auto", "legacy_uuid"])
@pytest.mark.parametrize("item", ["deadbeef", "[deadbeef]"])
def test_beacon_hex_miss_never_calls_a_symbol_resolver_or_suppress_reader(monkeypatch, entry, item):
    client = object.__new__(nexus.WorkFlowyClientNexus)
    client._get_nodes_export_cache_nodes = lambda: [{"id": ROOT, "name": "Root"}]
    client.beacon_get_code_snippet = AsyncMock(side_effect=nexus.NetworkError("UUID not found"))
    client.read_uuid_from_symbol = AsyncMock()
    client.read_text_snippet_by_symbol = AsyncMock()
    monkeypatch.setattr(server, "get_client", lambda: client)
    suppress = AsyncMock(side_effect=RuntimeError("No connected tab"))
    monkeypatch.setattr(server, "_beacon_symbol_suppress_tags", suppress)

    async def query():
        if entry == "resolve":
            return await server._beacon_resolve_impl(item)
        if entry == "snippet":
            return await server._beacon_snippet_impl(item)
        return await server._read_text_snippet_result_impl(item, 0, explicit_uuid=entry == "legacy_uuid")

    if entry == "resolve":
        assert asyncio.run(query())["match_count"] == 0
    else:
        with pytest.raises(Exception, match="UUID not found"):
            asyncio.run(query())
    client.read_uuid_from_symbol.assert_not_awaited()
    client.read_text_snippet_by_symbol.assert_not_awaited()
    suppress.assert_not_awaited()


@pytest.mark.parametrize("owner", ["snippet", "render"])
def test_cancelled_read_joins_the_actual_scan_and_retains_its_boundary(
    monkeypatch, isolated_registry, owner,
):
    data = view(build_corpus())
    from coherence_harness import make_boundary_capable
    from workflowy_mcp.coherence.operation_cache import cache_operation_boundary, current_operation_cache
    client = make_boundary_capable(
        object.__new__(nexus.WorkFlowyClientNexus), nodes=data.nodes_export["nodes"],
    )
    data = client._cache_view_publisher.capture()
    ci.index_facts(data, nexus.SYMBOLS)

    async def live(_client):
        return data.nodes_export["nodes"], data

    monkeypatch.setattr(nexus, "_live_nodes_for_symbol_legs", live)
    monkeypatch.setattr(nexus, "_live_view_for_symbol_legs", lambda: data)
    monkeypatch.setattr(server, "pinned_view", lambda *_args: data)
    monkeypatch.setattr(server, "get_client", lambda: client)
    entered, release, stopped = threading.Event(), threading.Event(), threading.Event()
    original_visits = nexus._SymbolResolutionIndex.all_visits
    original_resolve = nexus._resolve_symbol_candidates_sync
    visited = []
    event_chains = []
    boundary_exited = threading.Event()

    def visits(self):
        for row in original_visits(self):
            visited.append(row)
            entered.set()
            assert release.wait(3), "The test did not release the worker"
            yield row

    def resolve(*args, **kwargs):
        event_chains.append(kwargs["cancel_events"])
        assert event_chains[-1]
        try:
            return original_resolve(*args, **kwargs)
        finally:
            stopped.set()

    monkeypatch.setattr(nexus._SymbolResolutionIndex, "all_visits", visits)
    monkeypatch.setattr(nexus, "_resolve_symbol_candidates_sync", resolve)

    async def query():
        if owner == "snippet":
            call = client.read_uuid_from_symbol(None, "missing_symbol")
        else:
            call = server._project_render_symbols_from_cache(
                cache_by_id=data.nodes_by_id, symbols=["missing_symbol"],
                resolved_roots=[data.nodes_export["nodes"][0]["id"]], suppress_tags=[],
            )
        async def owned():
            try:
                async with cache_operation_boundary(client, "cancelled symbol read"):
                    try:
                        return await call
                    finally:
                        assert stopped.is_set(), "The boundary left before its exact worker joined"
                        assert current_operation_cache().view is data
                        assert nexus._SYMBOL_SCAN_CANCEL.get() == ()
            finally:
                boundary_exited.set()
        task = asyncio.create_task(owned())
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            assert not boundary_exited.is_set()
            assert not stopped.is_set()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()
        assert await asyncio.to_thread(stopped.wait, 3), "An abandoned symbol scan kept running"
        assert boundary_exited.is_set()

    asyncio.run(query())
    assert len(visited) > 1, "The exact joined scan was abandoned or killed"
    assert all(event.is_set() for chain in event_chains for event in chain)
    assert nexus._SYMBOL_SCAN_CANCEL.get() == ()


def test_total_symbol_miss_observes_no_filesystem_paths(monkeypatch, isolated_registry):
    data = view(build_corpus())
    ci.index_facts(data, nexus.SYMBOLS)
    observed = []
    original = nexus._symres_observe_path

    def observe(plan):
        observed.append(plan)
        return original(plan)

    monkeypatch.setattr(nexus, "_symres_observe_path", observe)
    result = nexus._resolve_symbol_candidates_sync(
        data.nodes_export["nodes"], None, "zz_missing_symbol", "auto",
        return_candidates_only=True, suppress_tags=None, view=data,
    )
    assert result["match_count"] == 0
    assert observed == []


@pytest.mark.parametrize("item", ["deadbeef", "[deadbeef]"])
def test_node_oriented_layer3_hex_miss_skips_symbols_and_still_checks_archives(monkeypatch, item):
    client = object.__new__(nexus.WorkFlowyClientNexus)
    client.read_text_snippet_by_symbol = AsyncMock()
    suppress = AsyncMock(side_effect=RuntimeError("No connected tab"))
    phases = []

    def uuid_leg(_item, _nodes, *, universe, **_kwargs):
        phases.append(universe)
        return {}

    monkeypatch.setattr(nexus, "resolve_uuid_like_node_handle", uuid_leg)
    result = asyncio.run(client.resolve_node_handle(
        item, {ROOT: {"id": ROOT, "name": "Root"}},
        allow_uuid=True, allow_symbol=True, prefer="uuid", suppress_tags_provider=suppress,
    ))
    assert not result["success"]
    assert phases == ["live", "archive"]
    client.read_text_snippet_by_symbol.assert_not_awaited()
    suppress.assert_not_awaited()
