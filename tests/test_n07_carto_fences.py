"""N07 context/spawn registration witnesses; full X01–X04 follow conversion.

The existing S03 scanner, identity grammar and assertions are not modified.
6LXJMA grants one exact scheduler data registration, not a broader escape.
"""

from __future__ import annotations

import pytest

import coherence_s03_fence_scanner as scanner


@pytest.mark.parametrize("origin,prefix", [
    ("_schedule_carto_job", "new_operation_fresh_context + cache_operation_boundary inside _run_carto_job after B0"),
    ("_ensure_carto_final_delivery", "new_operation_fresh_context (cache_free: exact N07 final-delivery responsibility"),
])
def test_scheduler_spawn_has_exact_registered_fresh_context_disposition(origin, prefix):
    registry = scanner.load_registry()
    key = "src/workflowy_mcp/server.py::" + origin
    assert key in registry["task_spawns"], "required scheduler spawn is unregistered"
    assert registry["task_spawns"][key].startswith(prefix)
    source = """
from workflowy_mcp.coherence.operation_cache import create_isolated_context_task
async def _schedule_carto_job(coro):
    return create_isolated_context_task(coro)
"""
    assert not scanner.scan_source("src/workflowy_mcp/server.py", source.replace("_schedule_carto_job", origin), registry)


@pytest.mark.parametrize("source", [
    "async def unregistered(coro):\n    return create_isolated_context_task(coro)\n",
    "async def _schedule_carto_job_extra(coro):\n    return create_isolated_context_task(coro)\n",
    # An import alias spelling the permitted function name is still an asyncio
    # spawn in a different origin, not permission borrowed from that spelling.
    "from asyncio import create_task as _schedule_carto_job\n"
    "async def alias_user(coro):\n    return _schedule_carto_job(coro)\n",
    "class Alias:\n    async def _schedule_carto_job(coro):\n"
    "        return create_isolated_context_task(coro)\n",
])
@pytest.mark.parametrize("origin", ["_schedule_carto_job", "_ensure_carto_final_delivery"])
def test_scheduler_registration_cannot_clear_unregistered_near_name_or_alias(source, origin):
    source = source.replace("_schedule_carto_job", origin)
    violations = scanner.scan_source("src/workflowy_mcp/server.py", source, scanner.load_registry())
    assert any(v.kind == "unclassified_spawn" for v in violations), (
        "scheduler registration admitted an unregistered, near-name or aliased spawn"
    )


@pytest.mark.parametrize("expression,marker", [
    (None, None),
    ("'carto_refresh'", "a production worker_mode launcher reappeared"),
    ("'markdown_generate'", "a production worker_mode launcher reappeared"),
    ("'enchanted'", "dead launch modes present"),
    ("selected_mode", "worker_mode is not a literal"),
])
def test_zero_worker_mode_fence_keeps_all_literal_and_vocabulary_checks(tmp_path, monkeypatch, expression, marker):
    """U3KYFS: exact existing oracle, not a second more-permissive scanner."""
    import test_s06_worker_mode_cleanup as fence
    source = tmp_path / "governance.py"
    source.write_text("" if expression is None else f"spawn(worker_mode={expression})\n")
    empty = tmp_path / "empty.py"
    empty.write_text("")
    monkeypatch.setattr(fence, "GOVERNANCE", source)
    monkeypatch.setattr(fence, "SERVER", empty)
    monkeypatch.setattr(fence, "PIPELINE", empty)
    if marker is None:
        fence.test_launch_command_inventory_contains_only_governed_modes()
    else:
        with pytest.raises(AssertionError, match=marker):
            fence.test_launch_command_inventory_contains_only_governed_modes()


_BEACON_CLIENT_SOURCE = "src/workflowy_mcp/client/api_client_nexus.py"
_BEACON_OWNER_CHECK = "return snapshot.owner is (getattr(self, '_cache_view_publisher', None) or self)"


@pytest.mark.parametrize("method", ["update_beacon_from_node", "refresh_file_node_beacons", "refresh_folder_cartographer_sync"])
def test_beacon_snapshot_owner_has_exact_read_only_registration(method):
    """CUAC55 declares identity observation, never publisher or worker writes."""
    registry = scanner.load_registry()
    entries = [entry for entry in registry["allowlist"]
               if entry["file"] == _BEACON_CLIENT_SOURCE
               and entry["function"] == "WorkFlowyClientNexus." + method]
    assert len(entries) == 1 and entries[0]["access_kind"] == "publisher_read"
    source = ("class WorkFlowyClientNexus:\n"
              f"    async def {method}(self, snapshot):\n"
              f"        {_BEACON_OWNER_CHECK}\n")
    assert scanner.scan_source(_BEACON_CLIENT_SOURCE, source, registry) == []


@pytest.mark.parametrize("source", [
    "class Other:\n    async def update_beacon_from_node(self, snapshot):\n"
    f"        {_BEACON_OWNER_CHECK}\n",
    "class WorkFlowyClientNexus:\n    async def update_beacon_from_node_extra(self, snapshot):\n"
    f"        {_BEACON_OWNER_CHECK}\n",
    "class WorkFlowyClientNexus:\n    async def update_beacon_from_node(self, snapshot):\n"
    f"        def worker():\n            {_BEACON_OWNER_CHECK}\n",
    "class WorkFlowyClientNexus:\n    async def update_beacon_from_node(self, snapshot):\n"
    "        self._cache_view_publisher = snapshot.owner\n",
])
@pytest.mark.parametrize("method", ["update_beacon_from_node", "refresh_file_node_beacons", "refresh_folder_cartographer_sync"])
def test_beacon_snapshot_permission_rejects_wrong_origin_and_store(source, method):
    source = source.replace("update_beacon_from_node", method)
    violations = scanner.scan_source(_BEACON_CLIENT_SOURCE, source, scanner.load_registry())
    assert any(violation.kind == "attr_access" for violation in violations), (
        "identity-only beacon permission admitted a wrong-class near-name nested or store access"
    )


def _check_bulk_tree_data_definition(definition):
    """Narrow E0VOGK X02 arm, not the complete unit-wide forbidden-edge census."""
    import ast
    arguments, calls = {
        "_build_carto_cache_subtree": (("all_nodes", "root_uuid"), {"str", "_build"}),
        "_collect_carto_bulk_nodes": (("root", "kind"), {"_collect_bulk_f12p3_markdown_file_nodes", "_collect_bulk_materialize_leaves"}),
        "_build_carto_materialize_index": (("all_nodes", "walk_root"), {"str", "dict", "isinstance", "overlay"}),
    }[definition.name]
    assert isinstance(definition, ast.FunctionDef), "bulk data phase became an async client wrapper"
    assert tuple(argument.arg for argument in definition.args.args) == arguments, "bulk data phase accepts an authority or callback"
    bound = {node.id for node in ast.walk(definition) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)}
    bound.update(node.arg for node in ast.walk(definition) if isinstance(node, ast.arg))
    bound.update(node.name for node in ast.walk(definition) if isinstance(node, ast.FunctionDef))
    allowed_loads = bound | calls | {"str", "dict", "list", "int", "Any", "Mapping"}
    for node in ast.walk(definition):
        assert not isinstance(node, (ast.Import, ast.ImportFrom, ast.Await, ast.Global, ast.Nonlocal)), "bulk data phase gained an implicit authority"
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            assert node.id in allowed_loads, "bulk data phase captures implicit client cache or task-table state"
        if isinstance(node, ast.Attribute):
            assert node.attr in {"get", "setdefault", "append"}, "bulk data phase reaches client publisher registry or executor state"
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                assert node.func.id in calls, "bulk data phase calls an undeclared authority or aliased callback"
            else:
                assert isinstance(node.func, ast.Attribute), "bulk data phase calls a dynamic factory"


@pytest.mark.parametrize("name", ["_build_carto_cache_subtree", "_collect_carto_bulk_nodes", "_build_carto_materialize_index"])
def test_bulk_tree_offload_definitions_have_only_explicit_data_capabilities(name):
    import ast
    from pathlib import Path
    source = Path(__file__).resolve().parents[1] / "src/workflowy_mcp/server.py"
    tree = ast.parse(source.read_text())
    definition = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name)
    _check_bulk_tree_data_definition(definition)


@pytest.mark.parametrize("source", [
    "def _build_carto_cache_subtree(client, root_uuid):\n    return []\n",
    "async def _build_carto_cache_subtree(all_nodes, root_uuid):\n    return []\n",
    "def _build_carto_cache_subtree(all_nodes, root_uuid):\n    return get_client().export_nodes()\n",
    "def _build_carto_cache_subtree(all_nodes, root_uuid):\n    callback = get_client\n    return callback()\n",
    "def _build_carto_cache_subtree(all_nodes, root_uuid):\n    return registry_held_regions()\n",
    "def _build_carto_cache_subtree(all_nodes, root_uuid):\n    return publisher.capture()\n",
    "def _build_carto_cache_subtree(all_nodes, root_uuid):\n    return executor.submit(all_nodes)\n",
    "def _collect_carto_bulk_nodes(root, kind):\n    from workflowy_mcp.coherence.operation_cache import current_operation_cache\n    return current_operation_cache()\n",
    "def _collect_carto_bulk_nodes(root, kind):\n    _carto_job_controls['job'] = root\n    return []\n",
])
def test_bulk_tree_data_fence_rejects_authority_alias_async_and_thread_escapes(source):
    import ast
    with pytest.raises(AssertionError):
        _check_bulk_tree_data_definition(ast.parse(source).body[0])
