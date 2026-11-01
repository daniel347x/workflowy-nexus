"""I2 Leg 10: real title exports and the legacy sync findings handoff.

The source-container meter observes the reader, including an empty-Context
findings worker. External writes/leases are doubled; projection stays real.
"""
from __future__ import annotations

import asyncio
import contextvars
from functools import partial
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from carried_index_harness import I2_ROOT, Meter, account_rows, i2_read_verb_rows, make_view
from test_cache_metrics import pinned
from test_carried_index import isolated_registry
from test_carried_index_work import _i2_read_environment
from test_i2_scoped_reads import assert_scoped
from test_i2_symbol_reads import beacon_disk_rows
from test_i2_title_reads import Frames, title_body
from workflowy_mcp import beacon_batch, cache_index as ci, server
from workflowy_mcp.client import api_client_nexus as nexus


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


def test_i2_legacy_sync_wrapper_hands_loop_view_to_empty_context_worker(
    tmp_path, monkeypatch, isolated_registry,
):
    """A no-source-path writer reply must not rebuild the pinned account map."""
    meter = Meter()
    with meter.active(monkeypatch):
        current = make_view(beacon_disk_rows(tmp_path, 80))
        ci.index_facts(current, nexus.BEACON_TWIN_TOPOLOGY)
        result = {"success": True, "operation": "noop", "reason": "no_beacon_at_target"}
        events, handed, getter_calls = [], [], []

        async def writer(**kwargs):
            assert kwargs == {"node_id": "twin-second", "name": "same", "note": ""}
            events.append("writer")
            return dict(result)

        def rows():
            getter_calls.append(True)
            return current.nodes_export["nodes"]

        client = SimpleNamespace(update_beacon_from_node=writer, _get_nodes_export_cache_nodes=rows)
        # The old direct/private computation remains an independent byte oracle.
        expected = beacon_batch.project_sync_result(result, client=client, node_id="twin-second")
        getter_calls.clear()
        monkeypatch.setattr(server, "get_client", lambda: client)
        monkeypatch.setattr(server, "_rate_limiter", None)

        async def acquire(node_id):
            assert node_id == "twin-second"
            events.append("lease")
            return [{"lease": "fixture"}]

        async def release(leases, *, primary_error):
            assert leases == [{"lease": "fixture"}] and primary_error is None
            events.append("release")

        monkeypatch.setattr(server, "_acquire_single_beacon_q3_lease", acquire)
        monkeypatch.setattr(server, "_release_q3_leases_preserving_primary", release)
        loop_thread, proof = threading.get_ident(), ci.pinned_view

        def loop_only(*args):
            assert threading.get_ident() == loop_thread, "worker proved a copied Context"
            return proof(*args)

        monkeypatch.setattr(server, "pinned_view", loop_only)
        monkeypatch.setattr(ci, "pinned_view", loop_only)
        project, to_thread = beacon_batch.project_sync_result, asyncio.to_thread

        def observed_project(*args, **kwargs):
            assert threading.get_ident() != loop_thread
            handed.append(kwargs.get("view"))
            events.append("projection")
            return project(*args, **kwargs)

        async def empty_worker(function, *args, **kwargs):
            phase = meter._label()

            def run():
                with meter.phase(phase):
                    return contextvars.Context().run(partial(function, *args, **kwargs))

            return await to_thread(run)

        monkeypatch.setattr(beacon_batch, "project_sync_result", observed_project)
        monkeypatch.setattr(asyncio, "to_thread", empty_worker)
        with pinned(current), meter.phase("legacy-projection"):
            actual = asyncio.run(server.update_beacon_from_node("twin-second", "same", ""))
        assert json.dumps(actual) == json.dumps(expected)
        assert events == ["lease", "writer", "projection", "release"]
        assert_scoped(meter.phase_counts("legacy-projection"))
        assert handed == [current] and getter_calls == []
