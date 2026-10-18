"""N07 context/spawn registration witnesses; full X01–X04 follow conversion.

The existing S03 scanner, identity grammar and assertions are not modified.
6LXJMA grants one exact scheduler data registration, not a broader escape.
"""

from __future__ import annotations

import pytest

import coherence_s03_fence_scanner as scanner


def test_scheduler_spawn_has_exact_registered_fresh_context_disposition():
    registry = scanner.load_registry()
    key = "src/workflowy_mcp/server.py::_schedule_carto_job"
    assert key in registry["task_spawns"], "required scheduler spawn is unregistered"
    assert registry["task_spawns"][key].startswith(
        "new_operation_fresh_context + cache_operation_boundary inside _run_carto_job after B0"
    )
    source = """
from workflowy_mcp.coherence.operation_cache import create_isolated_context_task
async def _schedule_carto_job(coro):
    return create_isolated_context_task(coro)
"""
    assert not scanner.scan_source("src/workflowy_mcp/server.py", source, registry)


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
def test_scheduler_registration_cannot_clear_unregistered_near_name_or_alias(source):
    violations = scanner.scan_source("src/workflowy_mcp/server.py", source, scanner.load_registry())
    assert any(v.kind == "unclassified_spawn" for v in violations), (
        "scheduler registration admitted an unregistered, near-name or aliased spawn"
    )
