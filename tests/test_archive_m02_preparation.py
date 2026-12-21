"""I4 F1: M02 prepares archive facts before its synchronous resolver.

The I2 heading-read witness is unchanged. These cells additionally cover the
invoker's already-prepared view and the caller-private path, without replacing
the resolver or any measured family with a double.
"""
from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest

from carried_index_harness import Meter, TARGET_ROOT, account_rows, make_view, successor
from test_cache_metrics import pinned
from test_carried_index import isolated_registry
from workflowy_mcp import archive_store, cache_index as ci, server
from workflowy_mcp.client import api_client_nexus as nexus


async def fake_stage2(**kwargs):
    return {"success": True}


async def read_origin(origin):
    """Call the actual async origin; only the final render is external here."""
    if origin == "raw":
        return await server._glimpse_root_uuid_from_cache(
            root_uuid=TARGET_ROOT, headings_only=True, as_markdown=True,
            output_file=None, sort_by=None, sort_direction="asc",
        )
    return await server._lightning_rod_from_cache(
        mode="render_tags", root_uuid=TARGET_ROOT, tags=["fixture"], headings_only=True,
    )


@pytest.mark.parametrize("origin", ["raw", "tags"])
@pytest.mark.parametrize("invoker_prepared", [False, True])
def test_m02_archive_prepared_before_resolution_off_loop_or_hit(
    monkeypatch, isolated_registry, origin, invoker_prepared,
):
    """Heavy work precedes resolution; the invoker's preparation adds no carry."""
    store = archive_store.ArchiveStore(folder_provider=lambda: None)
    monkeypatch.setattr(archive_store, "get_archive_store", lambda: store)
    meter = Meter()
    with meter.active(monkeypatch):
        source = account_rows(80)
        source[2] = {**source[2], "name": "[ap:TGA] Target A #fixture"}
        base = make_view(source)
        for family in ("sizes", "identity", "archive"):
            ci.index_facts(base, family)
        after = successor(base, {
            f"leaf-{i:07d}": {"name": f"[ap:NEW{i}] Changed"} for i in range(80)
        })
        client = SimpleNamespace(_get_nodes_export_cache_nodes=lambda: after.nodes_export["nodes"])
        monkeypatch.setattr(server, "get_client", lambda: client)
        monkeypatch.setattr(server, "_render_stage2_read", fake_stage2)
        real_resolve = nexus.resolve_uuid_or_anchor_point_handle
        resolved, yielded = [], []
        loop_thread = threading.get_ident()

        def resolve(*args, **kwargs):
            assert ci.installed_facts(after, "archive") is not None
            if invoker_prepared:
                assert not yielded, "an installed archive family introduced a suspension"
            resolved.append(args[0])
            return real_resolve(*args, **kwargs)

        monkeypatch.setattr(nexus, "resolve_uuid_or_anchor_point_handle", resolve)

        async def scenario():
            with pinned(after):
                if invoker_prepared:
                    # Same accessor/view as I4-P2, before the handler starts.
                    await ci.index_facts_async(after, "archive")
                before = ci.counters_snapshot()
                asyncio.get_running_loop().call_soon(yielded.append, True)
                answer = await read_origin(origin)
                if invoker_prepared:
                    for family in ("archive", archive_store.ARCHIVE_TOPOLOGY, ci.TOPOLOGY, "identity"):
                        assert ci.counters_snapshot()[family] == before[family], family
                return answer

        assert asyncio.run(scenario())["success"]
        assert resolved == [TARGET_ROOT]
        for family in ("archive", archive_store.ARCHIVE_TOPOLOGY, ci.TOPOLOGY, "counts", "identity"):
            assert loop_thread not in meter.patch_threads[family], family
            assert ci.counters_snapshot()[family]["fresh_builds"] == 1, family


@pytest.mark.parametrize("origin", ["raw", "tags"])
def test_m02_private_map_does_not_prepare_archive(monkeypatch, isolated_registry, origin):
    """A caller-private map keeps its private kernel, never a borrowed index."""
    source = account_rows(80)
    source[2] = {**source[2], "name": "[ap:TGA] Target A #fixture"}
    client = SimpleNamespace(_get_nodes_export_cache_nodes=lambda: source)
    monkeypatch.setattr(server, "get_client", lambda: client)
    monkeypatch.setattr(server, "_render_stage2_read", fake_stage2)
    before = ci.counters_snapshot()
    assert asyncio.run(read_origin(origin))["success"]
    assert ci.counters_snapshot() == before
