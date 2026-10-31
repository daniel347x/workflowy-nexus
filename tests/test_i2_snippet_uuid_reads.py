"""M33's UUID-map route only; M14 witnesses and I3 symbol handoffs are separate."""
from __future__ import annotations

import asyncio
import threading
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
            mp.setattr(nexus, "_live_nodes_for_symbol_legs", AsyncMock(side_effect=lambda client: active[0]))
            archive_keys = nexus._archive_keys_of

            def archive_phase(nodes):
                with meter.phase("I4:M20"):
                    return archive_keys(nodes)

            mp.setattr(nexus, "_archive_keys_of", archive_phase)
            client = object.__new__(nexus.WorkFlowyClientNexus)
            loop_thread = threading.get_ident()
            seen = []

            async def extract(node_id, node, nodes, context):
                assert threading.get_ident() != loop_thread
                if active[0] is current[0].nodes_export["nodes"]:
                    assert nodes is current[0].nodes_by_id
                else:
                    assert nodes is not current[0].nodes_by_id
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
        monkeypatch.setattr(nexus, "_live_nodes_for_symbol_legs", AsyncMock(return_value=after.nodes_export["nodes"]))
        client = object.__new__(nexus.WorkFlowyClientNexus)
        seen = []

        async def extract(node_id, node, nodes, context):
            assert nodes is after.nodes_by_id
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
