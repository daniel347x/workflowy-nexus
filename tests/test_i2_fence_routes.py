"""I2 Leg 10: source-container witnesses for real and private title exports."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from carried_index_harness import I2_ROOT, Meter, account_rows, i2_read_verb_rows, make_view
from test_cache_metrics import pinned
from test_carried_index import isolated_registry
from test_carried_index_work import _i2_read_environment
from test_i2_scoped_reads import assert_scoped
from test_i2_title_reads import Frames, title_body
from workflowy_mcp import server


def test_i2_titles_real_shallow_export_is_answer_sized(monkeypatch, isolated_registry):
    """The actual exporter copies its envelope, not the operation's row list."""
    meter = Meter()
    with meter.active(monkeypatch):
        current = [make_view(i2_read_verb_rows(80))]
        assert "_total_fetched_from_api" not in current[0].nodes_export
        client = _i2_read_environment(monkeypatch, meter, current)
        exports = []
        export = client.export_nodes

        async def observed_export(*args, **kwargs):
            result = await export(*args, **kwargs)
            exports.append(result)
            return result

        monkeypatch.setattr(client, "export_nodes", observed_export)
        ws = Frames()
        with meter.phase("one-title"):
            asyncio.run(server._handle_resolve_node_titles(
                {"request_id": "i2-shallow", "uuids": [I2_ROOT]}, ws,
            ))
        assert len(exports) == 1
        assert exports[0] is not current[0].nodes_export
        assert exports[0]["nodes"] is current[0].nodes_export["nodes"]
        reply = json.loads(ws.raw[0])
        assert reply["success"] and reply["titles"][I2_ROOT]["exists"], reply
        counts = meter.phase_counts("one-title")
        assert_scoped(counts)
        assert counts["map_lookup"] == 1 and counts["field_reads"] == 1, counts


@pytest.mark.parametrize("payload", [{}, {"nodes": None}, {"nodes": []}])
def test_i2_titles_normalized_empty_operand_is_not_the_current_view(
    monkeypatch, isolated_registry, payload,
):
    """None asks for the current view; an absent export row list must not."""
    current = make_view(i2_read_verb_rows(80))
    monkeypatch.setattr(server, "get_client", lambda: SimpleNamespace(
        export_nodes=AsyncMock(return_value=payload),
    ))
    monkeypatch.setattr(server, "_resolve_note_session_config", AsyncMock(return_value=([], [], None, {})))
    ws = Frames()
    with pinned(current):
        asyncio.run(title_body()({"request_id": "empty", "uuids": [I2_ROOT]}, ws))
    assert json.loads(ws.raw[0])["titles"] == {
        I2_ROOT: {"title": None, "name": None, "exists": False, "is_dock": False},
    }


def test_i2_titles_private_rows_keep_last_record_and_exact_wire_bytes(monkeypatch, isolated_registry):
    """Private copies keep their own membership and duplicate-row order."""
    current = make_view(account_rows(80))
    payload = {"nodes": [
        {"id": I2_ROOT, "name": "First #old"},
        {"id": I2_ROOT, "nm": "Last &amp; title #dock"},
    ]}
    monkeypatch.setattr(server, "get_client", lambda: SimpleNamespace(
        export_nodes=AsyncMock(return_value=payload),
    ))
    monkeypatch.setattr(server, "_resolve_note_session_config", AsyncMock(return_value=(["dock"], [], None, {})))
    ws = Frames()
    with pinned(current):
        asyncio.run(title_body()({"request_id": "private", "uuids": [I2_ROOT, "absent", I2_ROOT]}, ws))
    assert ws.raw == [json.dumps({
        "success": True,
        "titles": {
            I2_ROOT: {"title": "Last & title", "name": "Last & title #dock", "exists": True, "is_dock": True},
            "absent": {"title": None, "name": None, "exists": False, "is_dock": False},
        },
        "action": "resolve_node_titles_result", "request_id": "private",
    })]
