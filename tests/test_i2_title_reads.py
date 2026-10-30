"""I2 G1-F1: drawer title work is sized to requested ids, not the account."""
import asyncio
import json
from unittest.mock import AsyncMock
from types import SimpleNamespace

import pytest

from carried_index_harness import Meter, UUID_A, TARGET_ROOT, account_rows, make_view
from test_cache_metrics import pinned
from test_carried_index import isolated_registry
from test_i2_scoped_reads import assert_scoped
from workflowy_mcp import cache_index as ci, server


class Frames:
    def __init__(self):
        self.raw = []

    async def send(self, value):
        self.raw.append(value)


def title_body():
    # The unchanged websocket boundary is covered elsewhere. This cell pins
    # the exact view itself and measures the actual handler's read body.
    return getattr(server._handle_resolve_node_titles, "__wrapped__", server._handle_resolve_node_titles)


def test_i2_titles_flat_and_private_export_byte_parity(monkeypatch, isolated_registry):
    shapes = []
    for size in (30_000, 60_000):
        meter = Meter()
        with monkeypatch.context() as mp, meter.active(mp):
            v = make_view(account_rows(size))
            client = SimpleNamespace(export_nodes=AsyncMock(return_value=v.nodes_export))
            mp.setattr(server, "get_client", lambda: client)
            mp.setattr(server, "_resolve_note_session_config", AsyncMock(return_value=(["dock"], [], None, {})))
            request = {"request_id": "fixed", "uuids": [UUID_A, "absent", UUID_A, TARGET_ROOT]}
            before = ci.counters_snapshot()
            ws = Frames()
            with pinned(v), meter.phase("query"):
                asyncio.run(title_body()(request, ws))
            result = json.loads(ws.raw[0])
            assert result["success"] and list(result["titles"]) == [UUID_A, "absent", TARGET_ROOT]
            assert result["titles"][UUID_A]["exists"] is True
            assert result["titles"]["absent"] == {"title": None, "name": None, "exists": False, "is_dock": False}
            counts = meter.phase_counts("query")
            assert_scoped(counts)
            assert counts["map_lookup"] == 3
            assert ci.counters_snapshot() == before  # this lookup uses no derived family
            shapes.append(counts)
            # The original list rule remains an independent private-path oracle.
            client.export_nodes.return_value = {"nodes": [dict(row) for row in v.nodes_export["nodes"]]}
            private = Frames()
            with pinned(v):
                asyncio.run(title_body()(request, private))
            assert private.raw == ws.raw
            assert all(call.kwargs == {"node_id": None, "use_cache": True} for call in client.export_nodes.call_args_list)
    assert shapes[0] == shapes[1]


def test_i2_title_counting_rejects_the_old_account_name_scan(monkeypatch, isolated_registry):
    meter = Meter()
    with meter.active(monkeypatch):
        v = make_view(account_rows(80))
        client = SimpleNamespace(export_nodes=AsyncMock(return_value=v.nodes_export))
        monkeypatch.setattr(server, "get_client", lambda: client)
        monkeypatch.setattr(server, "_resolve_note_session_config", AsyncMock(return_value=([], [], None, {})))
        request = {"request_id": "fixed", "uuids": [UUID_A]}
        real = title_body()
        with pinned(v), meter.phase("control"):
            asyncio.run(real(request, Frames()))
        assert_scoped(meter.phase_counts("control"))

        async def mutant(*a, **kw):
            # Restore the actual old per-call loop over all exported rows.
            {n.get("id"): str(n.get("name") or n.get("nm") or "") for n in v.nodes_export["nodes"]}
            return await real(*a, **kw)

        monkeypatch.setattr(server, "_handle_resolve_node_titles", mutant)
        with pinned(v), meter.phase("mutant"):
            asyncio.run(title_body()(request, Frames()))
        with pytest.raises(AssertionError):
            assert_scoped(meter.phase_counts("mutant"))
