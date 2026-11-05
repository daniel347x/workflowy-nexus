"""Named resolver/scheduler decisions preserve resolution, awaits and results."""
import asyncio
from types import SimpleNamespace

import pytest

from workflowy_mcp import server, diagnostic_policy as policy
from workflowy_mcp.client import api_client_nexus as nexus


@pytest.fixture
def decisions(monkeypatch):
    events = []
    monkeypatch.setattr(policy, "_sink", events.append)
    monkeypatch.setattr(policy, "_counts", {})
    monkeypatch.setattr(policy, "_debug_enabled", False)
    return events


@pytest.mark.parametrize("owner", ["tag", "mutator", "generic"])
@pytest.mark.parametrize("kind", ["exact", "prefix", "ap", "symbol", "shave", "unknown", "semantic_failure"])
def test_named_handle_success_cuts_only_normal_outcomes_and_retains_corrections(owner, kind, decisions, monkeypatch):
    uuid = "12345678-1111-2222-3333-444444444444"
    supplied = {"exact": uuid, "prefix": "12345678", "ap": "[ap:TEST]", "symbol": "fixture_symbol",
                "shave": "12345678-ffff-bogus", "unknown": "opaque", "semantic_failure": uuid}[kind]
    via = {"ap": "anchor_point", "symbol": "symbol", "unknown": "new-resolver"}.get(kind, "uuid")
    outcome = {"resolved_uuid": uuid, "resolved_via": via,
               "input_kind": "uuid_prefix" if kind in {"prefix", "shave"} else "exact_uuid" if kind == "exact" else kind,
               "nodes_by_id": {uuid: {"id": uuid}}}
    if kind == "semantic_failure":
        outcome["success"] = False
    effects = []
    async def resolve(value, **kwargs):
        effects.append(("resolve", value, kwargs["prefer"]))
        return outcome
    async def acquire():
        effects.append("acquire")
    limiter = SimpleNamespace(acquire=acquire, on_success=lambda: effects.append("success"))
    monkeypatch.setattr(server, "_rate_limiter", limiter)
    monkeypatch.setattr(server, "get_client", lambda: SimpleNamespace(resolve_node_handle=resolve))
    async def prepare(rows, **kwargs):
        effects.append(("prepare", kwargs["uuid_candidate"]))
    monkeypatch.setattr(nexus, "load_nodes_by_id_from_cache", lambda client: outcome["nodes_by_id"])
    monkeypatch.setattr(nexus, "prepare_identity_for_read", prepare)
    monkeypatch.setattr(nexus, "resolve_uuid_or_anchor_point_handle", lambda value, rows: outcome)
    if owner == "tag":
        result = asyncio.run(server._resolve_tag_node_id(supplied))
        assert result == (uuid, None)
    elif owner == "mutator":
        result = asyncio.run(server._resolve_mutator_node_id(supplied, label="test"))
        assert result == uuid
    else:
        result = asyncio.run(server._resolve_generic_node_handle_with_cache(supplied, label="test"))
        assert result == (uuid, outcome["nodes_by_id"])
    assert effects == ["acquire", ("prepare", supplied) if owner == "generic" else ("resolve", supplied, "uuid"), "success"]
    normal = kind not in {"shave", "unknown", "semantic_failure"} and not (owner == "generic" and kind == "symbol")
    assert len(decisions) == (0 if normal else 1)
    row = policy.output_snapshot()["sources"][f"server.handle.{owner}"]
    assert next(iter(row.values())) == {"seen": 1, "emitted": 0 if normal else 1,
                                       "cut": 1 if normal else 0, "debug_muted": 0}


@pytest.mark.parametrize("owner", ["tag", "mutator", "generic"])
def test_optional_ap_miss_and_ambiguity_stay_visible_and_semantics_unchanged(owner, decisions, monkeypatch):
    from workflowy_mcp import archive_context
    monkeypatch.setattr(server, "_rate_limiter", None)
    monkeypatch.setattr(archive_context, "archive_miss", lambda *a, **kw: (None, None))
    monkeypatch.setattr(archive_context, "ap_miss_hint", lambda value: "AP miss hint")
    outcome = {"success": False, "candidates": [], "match_count": 0, "nodes_by_id": {}}
    async def resolve(*a, **kw):
        return outcome
    async def prepare(*a, **kw):
        return None
    monkeypatch.setattr(server, "get_client", lambda: SimpleNamespace(resolve_node_handle=resolve))
    monkeypatch.setattr(nexus, "load_nodes_by_id_from_cache", lambda c: {})
    monkeypatch.setattr(nexus, "prepare_identity_for_read", prepare)
    monkeypatch.setattr(nexus, "resolve_uuid_or_anchor_point_handle", lambda *a: outcome)
    if owner == "tag":
        resolved, result = asyncio.run(server._resolve_tag_node_id("[ap:MISSING]"))
        assert resolved is None and result["no_op"] and "AP miss hint" in result["note"]
    else:
        fn = server._resolve_mutator_node_id if owner == "mutator" else server._resolve_generic_node_handle_with_cache
        result = asyncio.run(fn("[ap:MISSING]", label="test", required=False))
        assert result == ("[ap:MISSING]", {}) if owner == "generic" else result == "[ap:MISSING]"
        assert len(decisions) == 1 and "AP miss hint" in decisions[0].message
        outcome["candidates"] = [{"uuid": "one", "name": "one"}, {"uuid": "two", "name": "two"}]
        with pytest.raises(RuntimeError, match="ambiguous"):
            asyncio.run(fn("ambiguous", label="test", required=False))


@pytest.mark.parametrize("debug", [False, True])
def test_scheduler_bookkeeping_counted_debug_without_refresh_or_result_change(debug, decisions, monkeypatch):
    policy._set_debug_from_log_level("DEBUG" if debug else "INFO")
    monkeypatch.setattr(server, "_cache_refresh_should_skip", lambda: True)
    monkeypatch.setattr(server, "_cache_refresh_remaining_seconds", lambda: 123.0)
    monkeypatch.setattr(server, "_nodes_export_refresh_state", "idle")
    sent = []
    async def send(value):
        sent.append(value)
    monkeypatch.setattr(server, "_send_ws_json_best_effort", send)
    result = asyncio.run(server._request_nodes_export_cache_refresh_async("test", source="fixture", toggle_eligible=True))
    assert result == {"success": True, "scheduled": False, "skipped": True,
        "skip_reason": "cache_refresh_skip_toggle_active", "skip_remaining_seconds": 123.0,
        "state": "idle", "reason": "test", "source": "fixture"}
    assert sent == [{"action": "refresh_nodes_export_cache_result", **result, "async_triggered": True}]
    assert len(decisions) == int(debug)
    assert policy.output_snapshot()["sources"]["server.cache_refresh.schedule"]["cache_refresh.skipped"] == {
        "seen": 1, "emitted": int(debug), "debug_muted": int(not debug), "cut": 0}


@pytest.mark.parametrize("active", [False, True])
def test_scheduled_and_coalesced_bookkeeping_use_counted_debug_only(active, decisions, monkeypatch):
    for name, value in (("_nodes_export_refresh_pending_final_batches", {}),
                        ("_nodes_export_refresh_pending_reasons", []),
                        ("_nodes_export_refresh_pending_kinds", []),
                        ("_nodes_export_refresh_pending_new_fetch", False),
                        ("_nodes_export_refresh_rerun_requested", False),
                        ("_nodes_export_refresh_state", "running" if active else "idle")):
        monkeypatch.setattr(server, name, value)
    monkeypatch.setattr(server.daemon_lifecycle, "active_lifecycle", lambda: None)
    effects = []
    async def worker():
        effects.append("worker")
    async def status(*args, **kw):
        effects.append(("status", args[0]))
    monkeypatch.setattr(server, "_nodes_export_cache_refresh_worker", worker)
    monkeypatch.setattr(server, "_nodes_export_refresh_task_done", lambda task: effects.append("done"))
    monkeypatch.setattr(server, "_emit_nodes_export_cache_status", status)
    async def run():
        monkeypatch.setattr(server, "_nodes_export_refresh_lock", asyncio.Lock())
        monkeypatch.setattr(server, "_nodes_export_refresh_idle_event", asyncio.Event())
        monkeypatch.setattr(server, "_nodes_export_refresh_task", SimpleNamespace(done=lambda: False) if active else None)
        result = await server._request_nodes_export_cache_refresh_async("test", source="fixture")
        if not active:
            await server._nodes_export_refresh_task
        return result
    result = asyncio.run(run())
    assert result == {"success": True, "scheduled": not active, "coalesced": active,
                      "state": "running" if active else "queued", "reason": "test", "source": "fixture"}
    assert server._nodes_export_refresh_pending_reasons == ["test"]
    assert server._nodes_export_refresh_pending_kinds == ["system"]
    assert server._nodes_export_refresh_rerun_requested is active
    assert effects == ([] if active else [("status", "queued"), "worker", "done"])
    assert decisions == []
    template = "cache_refresh.coalesced" if active else "cache_refresh.scheduled"
    assert policy.output_snapshot()["sources"]["server.cache_refresh.schedule"][template] == {
        "seen": 1, "emitted": 0, "debug_muted": 1, "cut": 0}
