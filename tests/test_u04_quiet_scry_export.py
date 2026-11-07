"""U04 consumes the real P0 and the integrated U02 archive completion hook.

Real pinned export, shared UUID/AP resolution and archive rerun/finalization;
no live API, replacement reader, logger shim or production reset API.
"""
from __future__ import annotations

import asyncio
import copy
import json
import sys
from unittest.mock import AsyncMock

import pytest

from coherence_harness import make_boundary_capable
from test_archive_fallback_reads import archive_env  # noqa: F401
from test_diagnostic_policy import policy  # noqa: F401
from workflowy_mcp import server
from workflowy_mcp.client import api_client_etch as etch
from workflowy_mcp.coherence.operation_cache import cache_operation_boundary
from workflowy_mcp.handle_corrections import drain_handle_corrections, reset_handle_corrections
from workflowy_mcp.models import NetworkError


ROOT = "62a570d8-ef69-42fb-9ab4-3b6a152d94a7"
CHILD = "129683c7-eb13-49d1-99e2-0bc31de4c5bc"
OTHER = "ddef0000-0000-0000-0000-000000000001"
MISSING = "ffffffff-0000-0000-0000-000000000001"
ROWS = [
    {"id": ROOT, "name": "[ap:QUIET4] Root", "note": "# note 📊\n&lt;b&gt;\ntail  ", "parent_id": None},
    {"id": CHILD, "name": "Child", "note": "child", "parent_id": ROOT},
    {"id": OTHER, "name": "Other", "note": "outside", "parent_id": None},
]


@pytest.fixture
def consumer_policy(policy, monkeypatch):
    # Load the real, fresh P0 via its own fixture; replace only this test's
    # module binding so other test files' process counters stay independent.
    monkeypatch.setitem(sys.modules, "workflowy_mcp.diagnostic_policy", policy)
    return policy


def client_for(*, dirty=(), rows=ROWS):
    client = make_boundary_capable(object.__new__(server.WorkFlowyClient), nodes=rows, dirty_ids=dirty)
    client.get_node = AsyncMock(side_effect=AssertionError("no live GET"))
    client.list_nodes = AsyncMock(side_effect=AssertionError("no live traversal"))
    client.refresh_nodes_export_cache = AsyncMock(side_effect=AssertionError("no automatic refresh"))
    return client


def inside(client, function, *args, **kwargs):
    async def run():
        async with cache_operation_boundary(client, "u04:quiet-read"):
            return await function(*args, **kwargs)
    return asyncio.run(run())


def row(policy, source, template):
    return policy.output_snapshot()["sources"][source][template]


@pytest.mark.parametrize("handle", [ROOT, "[ap:QUIET4]", "quiet4", ROOT[:8], ROOT[:13],
                                    ROOT.replace("-", ""), f"[{ROOT[:8]}]", f"[{ROOT}]"])
@pytest.mark.parametrize("dirty", [(), (OTHER,), (ROOT,), ("*",)])
def test_normal_scry_is_silent_counted_and_keeps_payload(consumer_policy, capsys, handle, dirty):
    client = client_for(dirty=dirty)
    view = client._cache_view_publisher.capture()
    before = copy.deepcopy(view.nodes_export)
    reset_handle_corrections()
    result = inside(client, client.workflowy_scry, handle)
    assert result["success"] and result["root"] == {
        "id": ROOT, "name": ROWS[0]["name"], "note": ROWS[0]["note"], "parent_id": None}
    assert result["node_count"] == 2 and [n["id"] for n in result["children"]] == [CHILD]
    assert "note 📊" in "\n".join(result["preview_tree"])
    assert drain_handle_corrections() == []
    assert capsys.readouterr() == ("", "")
    assert row(consumer_policy, "client.scry", "client.scry.resolved") == {
        "seen": 1, "emitted": 0, "debug_muted": 0, "cut": 1}
    assert consumer_policy.output_snapshot()["totals"]["cut"] == 3  # prelude + scoped export + handle
    assert view.nodes_export == before and client._cache_view_publisher.capture() is view
    client.get_node.assert_not_awaited()
    client.list_nodes.assert_not_awaited()
    client.refresh_nodes_export_cache.assert_not_awaited()


@pytest.mark.parametrize("supplied", ["62a570d8-ef69-dead-beef-000000000000", "62a570d8-not-a-uuid",
                                     "[62a570d8-ef69-dead-beef-000000000000]"])
def test_actual_correction_emits_once_and_keeps_the_existing_echo(consumer_policy, capsys, supplied):
    client = client_for()
    async def run():
        reset_handle_corrections()
        async with cache_operation_boundary(client, "u04:corrected-scry"):
            result = await client.workflowy_scry(supplied)
            return result, drain_handle_corrections()
    result, corrections = asyncio.run(run())
    assert result["root"]["id"] == ROOT
    assert len(corrections) == 1 and corrections[0]["resolved_uuid"] == ROOT
    stderr = capsys.readouterr().err
    assert stderr.count("workflowy_scry: corrected UUID handle") == 1
    assert "🗡️ [CLIENT]" in stderr and ROOT in stderr and "%s" not in stderr
    assert "missed the cache" not in stderr
    assert row(consumer_policy, "client.scry", "client.scry.corrected") == {
        "seen": 1, "emitted": 1, "debug_muted": 0, "cut": 0}


@pytest.mark.parametrize("dirty", [(), (OTHER,), (ROOT,), (CHILD,), ("*",)])
@pytest.mark.parametrize("target", [None, ROOT])
def test_cached_export_is_silent_counted_and_preserves_aliases(consumer_policy, capsys, dirty, target):
    client = client_for(dirty=dirty)
    view = client._cache_view_publisher.capture()
    before = copy.deepcopy(view.nodes_export)
    result = inside(client, etch.export_nodes_impl, client, target)
    expected = ROWS if target is None else ROWS[:2]
    assert result["nodes"] == expected
    assert result["_total_fetched_from_api"] == 3
    if target is None:
        assert result["nodes"] is view.nodes_export["nodes"]
    else:
        assert result["_filtered_count"] == 2
        assert result["nodes"][0] is view.nodes_by_id[ROOT]
    assert capsys.readouterr() == ("", "")
    template = "client.export.dirty_cache" if target and (ROOT in dirty or "*" in dirty) else "client.export.cached"
    assert row(consumer_policy, "client.export", template) == {
        "seen": 1, "emitted": 0, "debug_muted": 0, "cut": 1}
    assert view.nodes_export == before and client._cache_view_publisher.capture() is view
    client.refresh_nodes_export_cache.assert_not_awaited()


def test_d1_is_formatted_once_immediate_and_still_raises_without_a_scope(consumer_policy, capsys):
    client = client_for(dirty=("*",))
    with pytest.raises(NetworkError, match="nodes-export cache does not include requested node"):
        inside(client, etch.export_nodes_impl, client, MISSING)
    stderr = capsys.readouterr().err
    assert stderr.count("WARNING: export_nodes_impl:") == 1
    assert MISSING in stderr and "🗡️ [CLIENT]" in stderr and "%s" not in stderr
    assert row(consumer_policy, "client.export", "client.export.live_cache_miss") == {
        "seen": 1, "emitted": 1, "debug_muted": 0, "cut": 0}
    client.refresh_nodes_export_cache.assert_not_awaited()


@pytest.mark.parametrize("outcome", ["success", "returned_error", "raised", "disappeared", "unresolved"])
@pytest.mark.parametrize("debug", [False, True])
def test_only_d1_obeys_theoretical_scope_completion(consumer_policy, capsys, outcome, debug):
    """Consumer/P0 theory only; the real invoker is exercised separately below."""
    policy = consumer_policy
    policy._set_debug_from_log_level("DEBUG" if debug else "INFO")
    records = []
    policy.bind_event_sink(records.append)
    client = client_for(dirty=("*",))
    async def run():
        with policy.archive_notice_scope() as scope:
            async with cache_operation_boundary(client, "u04:theoretical-d1"):
                with pytest.raises(NetworkError):
                    await etch.export_nodes_impl(client, MISSING)
            assert records == []
            policy.record_event("unrelated warning", source_id="fixture.other", severity="WARNING")
            assert [r.message for r in records] == ["unrelated warning"]
            scope.resolve(confirmed_successful_fallback=outcome == "success")
            if outcome == "raised":
                raise RuntimeError("rerun failed")
    try:
        asyncio.run(run())
    except RuntimeError:
        assert outcome == "raised"
    notice = [r for r in records if r.source_id == "client.export"]
    silent = outcome == "success" and not debug
    assert len(notice) == (0 if silent else 1)
    if notice:
        assert notice[0].severity == ("DEBUG" if outcome == "success" else "WARNING")
        assert MISSING in notice[0].message and "%s" not in notice[0].message
    assert row(policy, "client.export", "client.export.live_cache_miss") == {
        "seen": 1, "emitted": 0 if silent else 1, "debug_muted": 1 if silent else 0, "cut": 0}
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("handle", ["[ap:ARC1]", "eeeeeeee"])
def test_real_archive_scry_keeps_provenance_and_d1_at_this_base(
        consumer_policy, archive_env, capsys, handle):
    client = archive_env["client"]
    publisher = client._cache_view_publisher
    client._capture_view_and_dirty = lambda: (publisher.capture(), frozenset({"*"}))
    result = asyncio.run(server.node(verb="scry", params={"node_id": handle, "allow_anchor_dock": True}))
    assert result["success"] and result["root"]["note"] in ("archived root note", "unique-head child note")
    assert "📦" in result["root"]["name"]
    assert result["archive_warning"].startswith("⚠️⚠️⚠️ ARCHIVED NODE:")
    assert result["archived"] and all(r["handle"] == handle for r in result["archived"])
    assert all(r["archive_file"] == str(archive_env["tmp_path"] / "arch.json") for r in result["archived"])
    # The integrated U02 scope confirms archive service and the final success
    # before demoting D1 to DEBUG; fallback mode alone never quiets a warning.
    stderr = capsys.readouterr().err
    assert stderr.count("WARNING: export_nodes_impl:") == 0 and "%s" not in stderr
    assert "missed the cache" not in stderr and "Using cached export" not in stderr
    assert row(consumer_policy, "client.export", "client.export.live_cache_miss") == {
        "seen": 1, "emitted": 0, "debug_muted": 1, "cut": 0}


@pytest.mark.parametrize("handle,extra", [
    (ROOT[:8], [{**ROWS[0], "id": "62a570d8-ffff-0000-0000-000000000002", "name": "Sibling"}]),
    ("[ap:QUIET4]", [{**ROWS[0], "id": OTHER, "name": "[ap:QUIET4] Duplicate"}]),
])
def test_ambiguity_is_still_a_loud_error_not_a_success(consumer_policy, handle, extra):
    client = client_for(rows=ROWS[:2] + extra)
    with pytest.raises(NetworkError, match="(?i)(did you mean|multiple|ambiguous)"):
        inside(client, client.workflowy_scry, handle)
    assert "client.scry" not in consumer_policy.output_snapshot()["sources"]


def test_unresolved_clean_cache_keeps_the_existing_empty_answer(consumer_policy):
    client = client_for()
    result = inside(client, client.workflowy_scry, MISSING)
    assert json.dumps(result, ensure_ascii=False) == json.dumps({
        "success": True, "root": None, "children": [], "node_count": 0, "depth": 0, "_source": "api"},
        ensure_ascii=False)
    assert "client.scry" not in consumer_policy.output_snapshot()["sources"]
