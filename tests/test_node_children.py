"""D-92: one local direct-child metadata seam, never a subtree reader."""
from __future__ import annotations

import asyncio
import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from coherence_harness import make_boundary_capable
from workflowy_mcp import archive_store, server
from workflowy_mcp.cache_index import TOPOLOGY, index_facts_async
from workflowy_mcp.client import api_client_etch, api_client_nexus
from workflowy_mcp.mcp_api_registry import (
    OperationSpecError,
    dispatch_operation,
    validate_params,
)

ROOT = "11111111-1111-4111-8111-111111111111"
FIRST = "22222222-2222-4222-8222-222222222222"
DONE = "33333333-3333-4333-8333-333333333333"
LAST = "44444444-4444-4444-8444-444444444444"
MISSING = "99999999-9999-4999-8999-999999999999"


def rows():
    # Deliberately not priority order. Equal priorities keep source order.
    return [
        {"id": ROOT, "name": "[ap:ROOT01] Any root #dock--fav",
         "note": "Root note must stay out.", "parent_id": None},
        {"id": LAST, "name": "Last child", "parent_id": ROOT},
        {"id": FIRST, "name": "Amp &amp; name #tag", "parent_id": ROOT,
         "priority": 2, "createdAt": 1796986800, "modifiedAt": 1797073200,
         "note": "Direct child note must stay out."},
        {"id": DONE, "name": "Completed child", "parent_id": ROOT,
         "priority": 2, "completed": True, "completedAt": 1797073200,
         "createdAt": 1796900400},
    ]


def install(monkeypatch, records=None):
    client = make_boundary_capable(
        SimpleNamespace(), nodes=rows() if records is None else records,
    )
    client.export_nodes = AsyncMock(side_effect=AssertionError("No export is allowed."))
    client.get_node = AsyncMock(side_effect=AssertionError("No live GET is allowed."))
    client.workflowy_scry = AsyncMock(side_effect=AssertionError("No scry is allowed."))
    client._annotate_preview_ids_and_build_tree = Mock(
        side_effect=AssertionError("No preview is allowed."),
    )
    monkeypatch.setattr(server, "get_client", lambda: client)
    # No operation-specific pacing, browser config, Dock guard or archive path.
    monkeypatch.setattr(server, "_rate_limiter", SimpleNamespace(
        acquire=AsyncMock(side_effect=AssertionError("No network pacing is needed.")),
    ))
    for name in ("_resolve_note_session_config", "_resolve_slice_group_config",
                 "_anchor_dock_root_guard", "_beacon_symbol_suppress_tags"):
        monkeypatch.setattr(server, name, AsyncMock(
            side_effect=AssertionError("No Workflowy tab is connected."),
        ))
    for module in (api_client_etch, api_client_nexus):
        monkeypatch.setattr(module, "export_nodes_impl", AsyncMock(
            side_effect=AssertionError("No full subtree export is allowed."),
        ))
    # The shared resolver uses the carried archive-marker partition, whose
    # cache key includes the in-memory store generation. That accessor is
    # not an archive read. Forbid the actual disk, lookup and overlay paths.
    store = archive_store.ArchiveStore()
    for name in ("ensure_loaded", "lookup", "overlay_for", "original_note_records"):
        monkeypatch.setattr(store, name, Mock(
            side_effect=AssertionError("No archive read or fallback is allowed."),
        ))
    monkeypatch.setattr(archive_store, "_ARCHIVE_STORE", store)
    return client


def call(handle=ROOT):
    # Exercise the real public family front, including cache and archive hooks.
    return asyncio.run(server.node("children", {"root_handle": handle}))


@pytest.mark.parametrize("handle", [ROOT, ROOT[:8], "[ap:ROOT01]"])
def test_no_tab_dock_root_includes_completed_created_at_and_order(monkeypatch, handle):
    client = install(monkeypatch)
    before = copy.deepcopy(rows())
    result = call(handle)
    assert result == {
        "success": True,
        "cache_backed": True,
        "root": {"id": ROOT, "name": before[0]["name"]},
        "child_count": 3,
        "children": [
            {"id": FIRST, "name": "Amp &amp; name #tag", "completed": False,
             "completedAt": None, "createdAt": 1796986800,
             "modifiedAt": 1797073200, "priority": 2},
            {"id": DONE, "name": "Completed child", "completed": True,
             "completedAt": 1797073200, "createdAt": 1796900400, "priority": 2},
            {"id": LAST, "name": "Last child", "completed": False,
             "completedAt": None, "createdAt": None},
        ],
    }
    assert list(client._cache_view_publisher.capture().nodes_export["nodes"]) == before
    client.export_nodes.assert_not_called()
    client.get_node.assert_not_called()
    client.workflowy_scry.assert_not_called()
    client._annotate_preview_ids_and_build_tree.assert_not_called()


@pytest.mark.parametrize("completion,expected", [
    ({}, False),
    ({"completed": False, "completedAt": None}, False),
    ({"completed": True}, True),
    ({"completedAt": 0}, True),
    ({"completed": False, "completedAt": 1797073200}, True),
])
def test_completion_uses_the_shared_cache_convention(monkeypatch, completion, expected):
    install(monkeypatch, [
        {"id": ROOT, "name": "Ordinary root"},
        {"id": FIRST, "name": "Child", "parent_id": ROOT,
         "createdAt": "2026-12-11T12:00:00Z", **completion},
    ])
    child = call()["children"][0]
    assert child["completed"] is expected
    assert child["completedAt"] == completion.get("completedAt")
    assert child["createdAt"] == "2026-12-11T12:00:00Z"


def test_payload_and_record_reads_are_bounded_by_direct_children(monkeypatch):
    install(monkeypatch)
    small = call()
    records = rows()
    descendant_ids = set()
    parent = FIRST
    # A deep flat cache, with over 8 MiB of descendant note content.
    for number in range(512):
        uid = f"deep-{number}"
        descendant_ids.add(uid)
        records.append({
            "id": uid, "name": f"Descendant {number}", "parent_id": parent,
            "note": "Descendant body. " * 1024,
        })
        parent = uid
    client = install(monkeypatch, records)
    view = client._cache_view_publisher.capture()
    # Real publication carries these topology facts. After that, the verb
    # must not inspect even a single descendant record or any note field.
    asyncio.run(index_facts_async(view, TOPOLOGY))
    asyncio.run(index_facts_async(view, "archive"))
    record_type = type(view.nodes_by_id[ROOT])
    original_get = record_type.get
    original_item = record_type.__getitem__

    def checked_get(node, key, *default):
        assert dict.get(node, "id") not in descendant_ids
        assert key not in ("note", "children", "preview_tree")
        return original_get(node, key, *default)

    def checked_item(node, key):
        assert dict.get(node, "id") not in descendant_ids
        assert key not in ("note", "children", "preview_tree")
        return original_item(node, key)

    monkeypatch.setattr(record_type, "get", checked_get)
    monkeypatch.setattr(record_type, "__getitem__", checked_item)
    large = call()
    assert large == small
    encoded = json.dumps(large)
    assert len(encoded) < 1000
    assert "preview_tree" not in large
    assert "note" not in encoded and "Descendant" not in encoded
    assert {child["id"] for child in large["children"]}.isdisjoint(descendant_ids)
    api_client_nexus.export_nodes_impl.assert_not_called()
    api_client_etch.export_nodes_impl.assert_not_called()
    client._annotate_preview_ids_and_build_tree.assert_not_called()


def test_missing_root_fails_closed_without_api_or_archives(monkeypatch):
    install(monkeypatch)
    for handle in (MISSING, MISSING[:8], "[ap:MISSING]"):
        result = call(handle)
        assert result["success"] is False
        assert result["error"]["code"] == "root_not_in_cache"
        assert "children" not in result


def test_empty_cache_is_not_a_successful_empty_listing(monkeypatch):
    install(monkeypatch, [])
    assert call()["error"]["code"] == "root_not_in_cache"


def test_leaf_is_a_successful_empty_listing(monkeypatch):
    install(monkeypatch)
    result = call(LAST)
    assert result["success"] is True
    assert result["child_count"] == 0 and result["children"] == []


@pytest.mark.parametrize("handle", [ROOT[:8], "[ap:ROOT01]"])
def test_ambiguous_handle_never_picks_a_root(monkeypatch, handle):
    records = rows()
    records.append({
        "id": "11111111-2222-4222-8222-222222222222",
        "name": "[ap:ROOT01] Other root",
    })
    install(monkeypatch, records)
    result = call(handle)
    assert result["success"] is False
    assert result["error"]["code"] == "ambiguous_handle"
    assert len(result["error"]["extra"]["candidates"]) == 2


@pytest.mark.parametrize("params,code", [
    ({}, "missing_parameter"),
    ({"root_handle": 12}, "invalid_parameter_type"),
    ({"root_handle": "  "}, "invalid_parameter_combination"),
    ({"root_handle": ROOT, "include_completed": False}, "forbidden_parameter"),
    ({"root_handle": ROOT, "include_archives": True}, "forbidden_parameter"),
])
def test_schema_errors_are_standard_node_envelopes(monkeypatch, params, code):
    install(monkeypatch)
    result = asyncio.run(server.node("children", params))
    assert result["success"] is False
    assert result["operation"] == "node.children"
    assert result["error"]["code"] == code


def test_registry_describe_dispatch_and_read_only_declaration(monkeypatch):
    registry = server.build_node_registry()
    spec = registry.resolve("children")
    assert spec.cache_backed is True
    assert spec.side_effects == ("pure_read",)
    assert spec.async_mode == "never"
    assert spec.domain_error_codes == ("root_not_in_cache", "ambiguous_handle")
    assert set(spec.params_schema["properties"]) == {"root_handle"}
    assert spec.params_schema["required"] == ("root_handle",)
    assert spec.params_schema["additionalProperties"] is False
    full = asyncio.run(dispatch_operation(
        registry, "describe", {"of": "children", "detail": "full"},
    ))
    assert full["operation"] == "node.children"
    assert "createdAt" in full["returns"]["description"]
    assert "completed" in full["summary"] and "No tab" in full["summary"]
    assert "children" in server._NODE_TOOL_DESCRIPTION
    for example in full["examples"]:
        validate_params(spec, example["call"]["params"])
    assert server._archive_mode_for(spec, {"root_handle": ROOT}) == ("none", "cache_only")
    # Registry invariants recognize children as a read-safe verb.
    from dataclasses import replace
    with pytest.raises(OperationSpecError, match="read-safe"):
        replace(spec, side_effects=("workflowy_mutation",))
    target = AsyncMock(return_value={"success": True, "children": []})
    monkeypatch.setattr(server, "_node_children_impl", target)
    assert asyncio.run(dispatch_operation(
        registry, "children", {"root_handle": ROOT},
    )) == {"success": True, "children": []}
    target.assert_awaited_once_with(ROOT)
