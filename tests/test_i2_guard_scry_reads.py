"""I2 M34/M37 own preludes; M20 executes and is attributed to I4 by name."""
from __future__ import annotations

import asyncio
import contextvars
import threading
from functools import partial
from unittest.mock import AsyncMock

import pytest

from carried_index_harness import Meter, TARGET_ROOT, account_rows, make_view, successor
from coherence_harness import make_boundary_capable
from test_cache_metrics import reset_carried_facts
from test_carried_index import isolated_registry
from test_i2_scoped_reads import assert_scoped
from workflowy_mcp import cache_index as ci, server
from workflowy_mcp.client import api_client_etch as etch, api_client_nexus as nexus
from workflowy_mcp.coherence.cache_view import CacheViewPublisher
from workflowy_mcp.coherence.operation_cache import cache_operation_boundary

_ARCHIVE_KEYS = nexus._archive_keys_of


def scope_rows(size):
    rows = account_rows(size)
    root = next(row for row in rows if row["id"] == TARGET_ROOT)
    root.update(name="[ap:GUARD] Requested subtree #wfy-ns", note="Root note retained by SCRY")
    return rows


def client_for(v):
    client = make_boundary_capable(object.__new__(server.WorkFlowyClient), nodes=[])
    client._cache_view_publisher = CacheViewPublisher(v)
    client._capture_view_and_dirty = lambda: (v, frozenset())

    async def etch_double(*args, **kwargs):
        return {"success": True, "nodes_created": 1, "root_node_ids": []}

    client.workflowy_etch = AsyncMock(side_effect=etch_double)
    client.update_node = AsyncMock(return_value=True)
    client.get_node = AsyncMock(side_effect=AssertionError("no live read in these cached preludes"))
    return client


async def query(client, origin, handle=TARGET_ROOT):
    if origin == "scry":
        return await client.workflowy_scry(handle, depth=0, size_limit=4)
    if origin == "create":
        return await client.create_note_session(handle, "Topic", "Body", ["wfy-ns"])
    if origin == "add":
        return await client.add_to_anchor(handle, nodes=[{"name": "Captured", "note": "Body"}])
    return await client.update_note_session(node_id=handle, note_session_tags=["wfy-ns"], detail="Updated")


def arrange(monkeypatch, meter, phase):
    monkeypatch.setattr(nexus, "_log_glimpse_to_file", lambda *a, **kw: None)

    def attributed_archive_keys(nodes):
        # The scan is neither removed nor mocked: this is precisely I4's
        # unchanged M20, separated from the work this leg owns.
        with meter.phase(phase + ":I4:M20"):
            return _ARCHIVE_KEYS(nodes)

    monkeypatch.setattr(nexus, "_archive_keys_of", attributed_archive_keys)

    async def worker(label, function, *args):
        assert label == "export:project"

        def run():
            with meter.phase(phase):
                return contextvars.Context().run(partial(function, *args))

        return await asyncio.to_thread(run)

    monkeypatch.setattr(etch, "run_carto_cpu", worker)


@pytest.mark.parametrize("origin", ["scry", "create", "add", "update"])
def test_i2_guard_and_scry_flat_across_account_doubling(monkeypatch, isolated_registry, origin):
    shapes = []
    for size in (30_000, 60_000):
        reset_carried_facts()
        meter = Meter()
        with monkeypatch.context() as mp, meter.active(mp):
            base = make_view(scope_rows(size))
            ci.index_facts(base, etch.EXPORT_TOPOLOGY)
            arrange(mp, meter, "same")

            async def read(v):
                client = client_for(v)
                async with cache_operation_boundary(client, "i2:guard-scry"):
                    return await query(client, origin)

            with meter.phase("same"):
                before = asyncio.run(read(base))
            assert before["success"]
            if origin == "scry":
                assert before["node_count"] == 4
                assert before["root"]["note"] == base.nodes_by_id[TARGET_ROOT]["note"]
                assert any("Target A" in line for line in before["preview_tree"])
            after = successor(base, {"leaf-0000000": {"note": "Unrelated growth 📊"}})
            ci.index_facts(after, etch.EXPORT_TOPOLOGY)
            arrange(mp, meter, "after")
            with meter.phase("after"):
                current = asyncio.run(read(after))
            assert current == before
            same, carried = meter.phase_counts("same"), meter.phase_counts("after")
            assert_scoped(same)
            assert_scoped(carried)
            for phase in ("same", "after"):
                attributed = meter.phase_counts(phase + ":I4:M20")
                assert attributed["map_iter"] == (len(base.nodes_by_id) if origin == "add" else 0)
                assert attributed["row_iter"] == attributed["account_copies"] == 0
            shapes.append((same, carried, meter.phase_counts("patch")))
    assert shapes[0] == shapes[1]


@pytest.mark.parametrize("origin", ["scry", "create", "add", "update"])
def test_i2_guard_scry_cells_reject_planted_body_copy(monkeypatch, isolated_registry, origin):
    meter = Meter()
    with meter.active(monkeypatch):
        v = make_view(scope_rows(80))
        ci.index_facts(v, etch.EXPORT_TOPOLOGY)
        client = client_for(v)
        arrange(monkeypatch, meter, "control")

        async def run():
            async with cache_operation_boundary(client, "i2:guard-scry"):
                return await query(client, origin)

        with meter.phase("control"):
            assert asyncio.run(run())["success"]
        assert_scoped(meter.phase_counts("control"))
        name = {"scry": "workflowy_scry", "create": "create_note_session",
                "add": "add_to_anchor", "update": "update_note_session"}[origin]
        original = getattr(client, name)

        async def mutant(*args, **kwargs):
            dict(v.nodes_by_id.items())  # the retired per-call body construction
            return await original(*args, **kwargs)

        monkeypatch.setattr(client, name, mutant)
        arrange(monkeypatch, meter, "mutant")
        with meter.phase("mutant"):
            assert asyncio.run(run())["success"]
        with pytest.raises(AssertionError):
            assert_scoped(meter.phase_counts("mutant"))


@pytest.mark.parametrize("origin", ["scry", "add", "update"])
def test_i2_nonexact_guard_scry_handles_prepare_identity_off_loop(monkeypatch, isolated_registry, origin):
    meter = Meter()
    with meter.active(monkeypatch):
        rows = scope_rows(80)
        root_index = next(i for i, row in enumerate(rows) if row["id"] == TARGET_ROOT)
        rows[root_index] = {**rows[root_index], "name": "[ap:GUARD] Requested subtree #wfy-ns"}
        base = make_view(rows)
        ci.index_facts(base, "identity")
        ci.index_facts(base, etch.EXPORT_TOPOLOGY)
        after = successor(base, {f"leaf-{i:07d}": {"name": f"[ap:NEW{i}] Changed"} for i in range(80)})
        client = client_for(after)
        arrange(monkeypatch, meter, "front")
        loop_thread = threading.get_ident()
        original = nexus.resolve_uuid_or_anchor_point_handle
        observed = []

        def prepared(*args, **kwargs):
            assert ci.installed_facts(after, "identity") is not None
            observed.append(True)
            return original(*args, **kwargs)

        monkeypatch.setattr(nexus, "resolve_uuid_or_anchor_point_handle", prepared)

        async def run():
            async with cache_operation_boundary(client, "i2:guard-scry"):
                return await query(client, origin, "[ap:GUARD]")

        assert asyncio.run(run())["success"] and observed
        assert meter.patch_threads["identity"] and loop_thread not in meter.patch_threads["identity"]
        assert ci.counters_snapshot()["identity"]["fresh_builds"] == 1


@pytest.mark.parametrize("origin", ["create", "update"])
def test_i2_exact_parent_guard_demands_no_unused_family(monkeypatch, isolated_registry, origin):
    v = make_view(scope_rows(80))
    client = client_for(v)

    async def run():
        async with cache_operation_boundary(client, "i2:guard-scry"):
            return await query(client, origin)

    assert asyncio.run(run())["success"]
    assert all(ci.installed_facts(v, family) is None for family in (ci.TOPOLOGY, "counts", "identity", "sizes"))


@pytest.mark.parametrize("origin", ["scry", "create", "add", "update"])
def test_i2_guard_scry_private_export_keeps_its_own_kernel(monkeypatch, isolated_registry, origin):
    rows = scope_rows(80)
    i = next(i for i, row in enumerate(rows) if row["id"] == TARGET_ROOT)
    rows[i] = {**rows[i], "name": "[ap:GUARD] Requested subtree #wfy-ns"}
    v = make_view(rows)
    monkeypatch.setattr(nexus, "_log_glimpse_to_file", lambda *a, **kw: None)
    private_client, pinned_client = client_for(v), client_for(v)
    original_export = private_client.export_nodes

    async def private_export(node_id=None, **kwargs):
        data = await original_export(node_id=node_id, **kwargs)
        return {**data, "nodes": list(data["nodes"])}

    monkeypatch.setattr(private_client, "export_nodes", private_export)
    handle = TARGET_ROOT if origin == "create" else "[ap:GUARD]"

    async def read(client):
        async with cache_operation_boundary(client, "i2:private-guard-scry"):
            return await query(client, origin, handle)

    private = asyncio.run(read(private_client))
    assert ci.installed_facts(v, "identity") is None, "an equal private map was matched to the view"
    assert private == asyncio.run(read(pinned_client))


@pytest.mark.parametrize("origin", ["create", "update"])
def test_i2_private_guard_raw_ids_are_not_string_normalized(monkeypatch, isolated_registry, origin):
    v = make_view(scope_rows(80))
    client = client_for(v)
    client.export_nodes = AsyncMock(return_value={"nodes": [{"id": 7, "name": "Numeric #wfy-ns", "note": ""}]})

    async def run():
        async with cache_operation_boundary(client, "i2:raw-private-guard"):
            return await query(client, origin, 7)

    result = asyncio.run(run())
    assert result["success"]
    if origin == "create":
        assert client.workflowy_etch.await_args.args[0] == 7
    else:
        assert result["node_id"] == 7
    assert ci.installed_facts(v, "identity") is None
