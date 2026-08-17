from __future__ import annotations

import asyncio

from workflowy_mcp import server
from workflowy_mcp.mcp_api_registry import dispatch_operation


def test_slice_group_registry_routes_crud_and_wraps_mutations(monkeypatch):
    calls = []

    async def list_impl(tab=None):
        calls.append(("list", tab))
        return {"success": True, "slice_groups": []}

    async def get_impl(handle, tab=None):
        calls.append(("get", handle, tab))
        return {"success": True, "slice_group": {"id": handle}}

    async def create_impl(name, tags, root, description, sort_by, sort_dir, active, tab):
        calls.append(("create", name, tags, root, description, sort_by, sort_dir, active, tab))
        return {"success": True, "slice_group": {"id": "new"}}

    async def update_impl(handle, name, description, tags, root, sort_by, sort_dir, active, tab):
        calls.append(("update", handle, name, description, tags, root, sort_by, sort_dir, active, tab))
        return {"success": True, "slice_group": {"id": handle, "name": name}}

    monkeypatch.setattr(server, "_slice_group_list_impl", list_impl)
    monkeypatch.setattr(server, "_slice_group_get_impl", get_impl)
    monkeypatch.setattr(server, "_slice_group_create_impl", create_impl)
    monkeypatch.setattr(server, "_slice_group_update_impl", update_impl)
    registry = server.build_slice_group_registry()

    assert asyncio.run(dispatch_operation(registry, "list", {"target_tab": "t"}))["success"]
    assert asyncio.run(dispatch_operation(registry, "get", {"name": "Architecture"}))["slice_group"]["id"] == "Architecture"
    created = asyncio.run(
        dispatch_operation(
            registry,
            "create",
            {"name": "N", "tags": ["x"], "root_uuid": "R", "make_active": True},
        )
    )
    assert created["operation"] == "slice_group.create" and created["changed"]
    updated = asyncio.run(
        dispatch_operation(
            registry,
            "update",
            {"group_id": "G", "new_name": "Renamed", "root_uuid": "R2"},
        )
    )
    assert updated["operation"] == "slice_group.update" and updated["changed"]
    assert calls == [
        ("list", "t"),
        ("get", "Architecture", None),
        ("create", "N", ["x"], "R", "", None, None, True, None),
        ("update", "G", "Renamed", None, None, "R2", None, None, False, None),
    ]


def test_alias_conflicts_and_update_name_semantic_split():
    registry = server.build_slice_group_registry()
    conflict = asyncio.run(
        dispatch_operation(
            registry,
            "get",
            {"group_handle": "G", "name": "Other"},
        )
    )
    assert conflict["error"]["code"] == "forbidden_parameter"

    update = registry.resolve("update")
    assert update.param_aliases == {
        "group_id": "group_handle",
        "new_name": "name",
        "root_uuid": "root_handle",
    }
    assert "name" in update.params_schema["properties"]
    assert "name" not in update.param_aliases


def test_partial_family_index_is_honest_and_effects_are_config_mutation():
    registry = server.SLICE_GROUP_REGISTRY
    assert [spec.verb for spec in registry.operations()] == [
        "list",
        "get",
        "create",
        "update",
        "render",
        "sift",
    ]
    assert registry.resolve("list").side_effects == ("pure_read",)
    assert registry.resolve("get").side_effects == ("pure_read",)
    assert registry.resolve("create").side_effects == ("config_mutation",)
    assert registry.resolve("update").side_effects == ("config_mutation",)
    assert registry.resolve("render").side_effects == ("render", "modal_push", "artifact_write")
    assert registry.resolve("sift").side_effects == ("render", "modal_push", "artifact_write")
    index = asyncio.run(dispatch_operation(registry, "describe", {"detail": "index"}))
    names = {f"slice_group.{row['verb']}" for row in index["operations"]}
    assert names == {
        "slice_group.list",
        "slice_group.get",
        "slice_group.create",
        "slice_group.update",
        "slice_group.render",
        "slice_group.sift",
        "slice_group.describe",
    }
    assert not any(
        name in names
        for name in {
            "slice_group.delete",
            "slice_group.merge.render",
            "slice_group.purge.apply",
        }
    )


def test_legacy_delegates_preserve_shifted_lookup_and_rename(monkeypatch):
    calls = []

    async def get_impl(handle, tab=None):
        calls.append(("get", handle, tab))
        return {"success": True}

    async def update_impl(*args):
        calls.append(("update",) + args)
        return {"success": True}

    monkeypatch.setattr(server, "_slice_group_get_impl", get_impl)
    monkeypatch.setattr(server, "_slice_group_update_impl", update_impl)
    assert asyncio.run(server.get_slice_group(group_id="G", name="ignored"))["success"]
    assert asyncio.run(
        server.update_slice_group(name="Old", new_name="New", root_uuid="R")
    )["success"]
    assert calls[0] == ("get", "G", None)
    assert calls[1][1:6] == ("Old", "New", None, None, "R")


def test_slice_group_fastmcp_tool_is_registered_with_legacy_tools():
    tools = asyncio.run(server.mcp.list_tools())
    by_name = {tool.name: tool for tool in tools}
    assert "slice_group" in by_name
    assert {
        "list_slice_groups",
        "get_slice_group",
        "create_slice_group",
        "update_slice_group",
    }.issubset(by_name)
    assert [spec.verb for spec in server.SLICE_GROUP_REGISTRY.operations()] == [
        "list", "get", "create", "update", "render", "sift"
    ]
