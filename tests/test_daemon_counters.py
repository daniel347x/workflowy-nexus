"""The counter read is full, cumulative, identity-scoped and cache-free."""
from datetime import datetime
import asyncio
import os
from types import SimpleNamespace

import pytest

from workflowy_mcp import server
from workflowy_mcp import cache_index
from workflowy_mcp.mcp_api_registry import dispatch_operation, validate_params, OperationValidationError


def test_counters_registration_schema_describe_and_cache_free_dispatch(monkeypatch):
    registry = server.build_system_registry()
    spec = registry.resolve("cache.counters")
    assert spec is not None and spec.cache_backed is False
    assert spec.handler.__qualname__ == "build_system_registry.<locals>._cache_counters"
    assert spec.side_effects == ("pure_read",) and spec.async_mode == "never"
    full = registry.describe_full("cache.counters")
    assert full["params_schema"] == {"type": "object", "properties": {}, "additionalProperties": False}
    assert full["examples"][0]["call"] == {"verb": "cache.counters", "params": {}}
    assert "system.ping" in full["related"] and "different PIDs" in full["summary"]
    validate_params(spec, {})
    with pytest.raises(OperationValidationError):
        validate_params(spec, {"refresh": True})
    def forbidden(*args, **kwargs):
        raise AssertionError("counter read attempted cache/data I/O")
    monkeypatch.setattr(server, "get_client", forbidden)
    monkeypatch.setattr(server, "_system_cache_refresh_impl", forbidden)
    monkeypatch.setattr(cache_index, "index_facts", forbidden)
    monkeypatch.setattr(cache_index, "index_facts_async", forbidden)
    result = asyncio.run(dispatch_operation(registry, "cache.counters", {}, operation_boundary=forbidden))
    assert result["pid"] == os.getpid() and isinstance(result["counters"], dict)


def test_snapshot_called_once_and_all_families_fields_and_identity_preserved(monkeypatch):
    expected = {"cold": {"unexpected_fresh_builds": 7, "augmented_compositions": 11, "custom": 0},
                "empty": {}, "warm": {"hot_hits": 131001}}
    calls = []
    def snapshot():
        calls.append("snapshot")
        return {name: dict(row) for name, row in expected.items()}
    monkeypatch.setattr(cache_index, "counters_snapshot", snapshot)
    monkeypatch.setattr(server.daemon_lifecycle, "active_lifecycle",
                        lambda: SimpleNamespace(identity=SimpleNamespace(instance_id="counter-instance")))
    result = asyncio.run(server.build_system_registry().resolve("cache.counters").handler({}))
    assert calls == ["snapshot"] and result["counters"] == expected
    assert result["pid"] == os.getpid() and result["instance_id"] == "counter-instance"
    assert datetime.fromisoformat(result["sampled_at"]).utcoffset().total_seconds() == 0
    assert all(type(value) is int for row in result["counters"].values() for value in row.values())


def test_real_snapshot_is_copied_not_reset_and_successive_samples_are_cumulative(monkeypatch):
    monkeypatch.setattr(server.daemon_lifecycle, "active_lifecycle", lambda: None)
    handler = server.build_system_registry().resolve("cache.counters").handler
    before = cache_index.counters_snapshot()
    first = asyncio.run(handler({}))
    assert first["instance_id"] is None and first["counters"] == before
    assert before, "the imported production registry has registered counter families"
    name = next(iter(before))
    family = cache_index._FAMILIES[name]
    original = dict(family.counters)
    try:
        with cache_index._LOCK:
            family.counters["unexpected_fresh_builds"] += 2
            family.counters["augmented_compositions"] += 3
        second = asyncio.run(handler({}))
        assert second["counters"][name]["unexpected_fresh_builds"] == original["unexpected_fresh_builds"] + 2
        assert second["counters"][name]["augmented_compositions"] == original["augmented_compositions"] + 3
        first["counters"][name]["unexpected_fresh_builds"] = -123
        second["counters"][name]["augmented_compositions"] = -456
        live = cache_index.counters_snapshot()
        assert live[name]["unexpected_fresh_builds"] == original["unexpected_fresh_builds"] + 2
        assert live[name]["augmented_compositions"] == original["augmented_compositions"] + 3
        assert first["pid"] == second["pid"]
    finally:
        # Restore only test counter increments; never reset families, indexes,
        # augmented bases or ONE slots.
        with cache_index._LOCK:
            family.counters.clear()
            family.counters.update(original)
