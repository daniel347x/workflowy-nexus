"""Typed create metadata is journal transport, never a database prerequisite."""
import asyncio
import copy
import json
from unittest.mock import AsyncMock

import pytest

from workflowy_mcp import config, freeze_state as fz, server
from workflowy_mcp.mcp_api_registry import OperationValidationError, validate_params
from workflowy_mcp.note_lines import normalize_extract_ranges
from test_etch_forest_preflight import _make_client

P = "11111111-1111-4111-8111-111111111111"
C = "22222222-2222-4222-8222-222222222222"
NODES = {P: {"id": P, "name": "[ap:PROGRAM] Program #prog-root", "parent_id": None},
         C: {"id": C, "name": "[AP:existing] A record", "parent_id": P}}


@pytest.mark.parametrize("word", ["", "Aword", "x", "a-b", "a" * 33, 2, [], {}])
def test_malformed_kind_is_a_bad_parameter_everywhere(word):
    with pytest.raises(OperationValidationError):
        fz.validate_birth_metadata(word, None)
    with pytest.raises(OperationValidationError):
        normalize_extract_ranges(start_line=1, end_line=1, name="Point", record_kind=word)
    with pytest.raises(OperationValidationError):
        server.normalize_promote_items(handles=[C], destination=P, record_kind=word)


@pytest.mark.parametrize("refs", [[], "not an object", {"on": 3}, {1: "value"}])
def test_refs_are_an_object_of_strings(refs):
    with pytest.raises(OperationValidationError):
        fz.validate_birth_metadata("note", refs)


def test_policy_is_hot_and_only_checks_missing_arguments_in_program_ancestry(monkeypatch, tmp_path):
    path = tmp_path / "daemon.json"
    monkeypatch.setattr(config, "resolve_server_config_path", lambda: path)
    monkeypatch.setattr(server, "_anchor_cache_by_id", lambda: NODES)
    path.write_text('{"record_kind_policy": "warn"}')
    assert len(server._birth_payload_warnings(C, [{"name": "Point"}])) == 1
    assert server._birth_payload_warnings(C, [{"name": "Point"}], "future_kind", {"custom": "kept"}) == []
    path.write_text('{"record_kind_policy": "require"}')
    with pytest.raises(OperationValidationError) as caught:
        server._birth_payload_warnings(C, [{"name": "Point"}])
    assert caught.value.code == "record_kind_required"
    assert "config/record_kinds.toml" in str(caught.value)
    assert fz.birth_policy_warnings("outside", [{"record_kind": None}], NODES) == []
    assert fz.birth_policy_warnings(C, [{"record_kind": None, "derived_from": "[ap:SOURCE]"}], NODES) == []
    # A node-local null wins over the top-level word, even late in a forest.
    with pytest.raises(OperationValidationError):
        server._birth_payload_warnings(C, [{"name": "Root", "children": [
            {"name": "Child", "record_kind": None}]}], "note")


def test_duplicate_live_id_uses_shared_case_insensitive_leading_reader(monkeypatch):
    monkeypatch.setattr(server, "_anchor_cache_by_id", lambda: NODES)
    with pytest.raises(OperationValidationError) as caught:
        asyncio.run(server._refuse_duplicate_ap_cores(("EXISTING",)))
    assert caught.value.code == "duplicate_ap_id"
    assert "ap_id: 'auto'" in str(caught.value)
    asyncio.run(server._refuse_duplicate_ap_cores(("UNUSED",)))
    assert server._explicit_ap_cores_from_payload([{"name": "Citation [ap:EXISTING]"}]) == ()


def test_real_etch_journals_all_births_in_order_and_single_root_target(monkeypatch):
    client, calls = _make_client()
    lines = []
    monkeypatch.setattr(fz, "journal_append", lines.append)
    frame = fz.JournalFrame("node.etch", "node.etch", "create", parent=P, ancestors=[P])
    frame.token = fz._JOURNAL_FRAME.set(frame)
    payload = [{"name": "[AP:abc] Root", "children": [
        {"name": "No AP", "record_kind": "human", "refs": {"on": "[ap:SPEC]"}},
        {"name": "[ap:copy] Derivative", "record_kind": None},
        {"name": "Plain", "record_kind": None}]}]
    before = copy.deepcopy(payload)
    result = asyncio.run(client.workflowy_etch(
        P, payload, record_kind="note", refs={"custom": "default"}, _derived_from={"COPY": "[ap:SOURCE]"}))
    assert result["success"] and len(calls) == 4 and payload == before
    frame.writes_ok = 4
    fz.seam_exit(frame, None)
    line = lines[0]
    assert line["kind"] == "create" and line["target"] == "created-1" and line["ancestors"] == [P]
    assert line["births"] == [
        {"node": "created-1", "ap": "[ap:ABC]", "record_kind": "note",
         "refs": {"custom": "default"}, "derived_from": None},
        {"node": "created-2", "ap": None, "record_kind": "human",
         "refs": {"on": "[ap:SPEC]"}, "derived_from": None},
        {"node": "created-3", "ap": "[ap:COPY]", "record_kind": None,
         "refs": {"custom": "default"}, "derived_from": "[ap:SOURCE]"}]


def test_extract_target_and_assign_write_kind_keep_their_old_meanings(monkeypatch):
    for label, kind in (("anchor.point.extract", "extract"), ("anchor.point.assign_id", "edit")):
        frame = fz.JournalFrame(label, label, kind, target=C, parent=P)
        frame.token = fz._JOURNAL_FRAME.set(frame)
        fz.record_birth("created", "[ap:NEW] Point", "note", {"target": "[ap:SPEC]"}, root=kind == "extract")
        frame.writes_ok = 1
        lines = []
        monkeypatch.setattr(fz, "journal_append", lines.append)
        fz.seam_exit(frame, None)
        assert lines[0]["target"] == C and lines[0]["kind"] == kind
        assert lines[0]["births"][0]["ap"] == "[ap:NEW]"


def test_extract_journal_keeps_source_and_destination_ancestry_separate(monkeypatch):
    from types import SimpleNamespace
    from workflowy_mcp.mutation_lease_governance import build_region_child_set, build_region_exact_node
    destination = "55555555-5555-4555-8555-555555555555"
    nodes = {**NODES, destination: {"id": destination, "name": "[ap:OTHER] Other #prog-root", "parent_id": None}}
    frame = fz.seam_admit(label="anchor.point.extract", verb="anchor.point.extract",
        regions=[build_region_exact_node(C, cache_by_id=nodes),
                 build_region_child_set(destination, cache_by_id=nodes)],
        snapshot=SimpleNamespace(nodes_by_id=nodes, view=None), outermost=True)
    lines = []
    monkeypatch.setattr(fz, "journal_append", lines.append)
    fz.record_birth("new", "[ap:EXTRACTED] Point", "note")
    frame.writes_ok = 1
    fz.seam_exit(frame, None)
    assert lines[0]["target"] == C and lines[0]["ancestors"] == [P, C]
    assert lines[0]["parent_ancestors"] == [destination]


def test_nested_metadata_overrides_top_defaults_and_validation_precedes_creates():
    _, ranges = normalize_extract_ranges(ranges=[
        {"start_line": 2, "end_line": 2, "name": "Later", "record_kind": "human", "refs": {}},
        {"start_line": 1, "end_line": 1, "name": "First"}], record_kind="note", refs={"on": "[ap:SPEC]"})
    assert [r["record_kind"] for r in ranges] == ["note", "human"] and ranges[1]["refs"] == {}
    items = server.normalize_promote_items(items=[
        {"handle": C, "destination": P, "mode": "derivative", "record_kind": "human"}], record_kind="note")
    assert items[0]["record_kind"] == "human"
    client, calls = _make_client()
    with pytest.raises(OperationValidationError):
        asyncio.run(client.workflowy_etch(P, [{"name": "Good"}, {"name": "Bad", "record_kind": "Not valid"}]))
    assert calls == []


def test_per_node_ap_requests_reuse_capture_allocator_without_mutating_payload(monkeypatch):
    reserved, finished = [], []
    async def reserve(policy, **kw):
        reserved.append(policy)
        return f"CORE{len(reserved)}"
    async def finish(core, *, committed):
        finished.append((core, committed))
    monkeypatch.setattr(server, "_anchor_cache_by_id", lambda: NODES)
    monkeypatch.setattr(server, "_anchor_reserve_ap_core", reserve)
    monkeypatch.setattr(server, "_anchor_finish_ap_reservation", finish)
    payload = [{"name": "Root", "ap_id": "auto", "children": [{"name": "Child", "ap_id": "requested"}]}]
    before = copy.deepcopy(payload)
    async def run():
        async with server._etch_ap_ids(payload) as forest:
            assert forest[0]["name"] == "[ap:CORE1] Root"
            assert forest[0]["children"][0]["name"] == "[ap:CORE2] Child"
            assert "ap_id" not in forest[0]
    asyncio.run(run())
    assert reserved == ["auto", "requested"] and payload == before
    assert finished == [("CORE1", False), ("CORE2", False)]


@pytest.mark.parametrize("verb", ["point.capture", "etch", "point.extract", "point.assign_id", "dock.create", "point.promote"])
@pytest.mark.parametrize("policy", ["warn", "require"])
@pytest.mark.parametrize("stamp", [True, False])
def test_real_create_paths_write_births_with_no_engine_store(monkeypatch, tmp_path, verb, policy, stamp):
    import html
    import httpx
    from uuid import uuid4
    from test_coherence_s03_closure_repairs import _make_lineage_nexus_client
    from workflowy_mcp.mcp_api_registry import dispatch_operation

    plain = "33333333-3333-4333-8333-333333333333"
    nodes = [
        {"id": P, "name": "[ap:PROGRAM] Program #prog-root", "note": "", "parent_id": None},
        {"id": C, "name": "[ap:SOURCE] Source", "note": "one\ntwo\nthree", "parent_id": P},
        {"id": plain, "name": "Plain", "note": "", "parent_id": P},
        {"id": "44444444-4444-4444-8444-444444444444", "name": "Detail without an AP",
         "note": "", "parent_id": C},
    ]
    client, paths = _make_lineage_nexus_client(tmp_path, monkeypatch, nodes=nodes)
    wire = {row["id"]: {**row, "note": html.escape(row["note"])} for row in nodes}
    journal = []
    def handler(request):
        node_id = request.url.path.rstrip("/").rsplit("/", 1)[-1]
        if request.method == "GET" and node_id in wire:
            return httpx.Response(200, json={"node": wire[node_id]})
        if request.method == "POST" and request.url.path.endswith("/nodes/"):
            payload = json.loads(request.content)
            new = str(uuid4())
            wire[new] = {"id": new, **payload, "parent_id": payload.get("parent_id", payload.get("parentId", P))}
            return httpx.Response(200, json={"item_id": new})
        if request.method == "POST" and node_id in wire:
            wire[node_id].update(json.loads(request.content))
            return httpx.Response(200, json={"status": "ok"})
        raise AssertionError(f"Unexpected HTTP request: {request.method} {request.url}")
    client._client = httpx.AsyncClient(base_url="https://workflowy.com/api/v1", transport=httpx.MockTransport(handler))
    monkeypatch.setattr(server, "get_client", lambda: client)
    monkeypatch.setattr(server, "_rate_limiter", None)
    monkeypatch.setattr(server, "_admission_coherence_paths", lambda: paths)
    monkeypatch.setattr(server, "_ANCHOR_AP_ID_RESERVED_CORES", set())
    monkeypatch.setattr(server, "_ANCHOR_AP_ID_ALLOCATED_CORES", set())
    monkeypatch.setattr(server, "_resolve_note_session_config", AsyncMock(return_value=(["wfy-ns"], [], P, {})))
    monkeypatch.setattr(server, "_read_anchor_dock_vocabulary", AsyncMock(return_value=(["wfy-ns"], {
        "local_postfixes": ["local"], "favorite_postfixes": ["fav"], "deprecated_postfixes": ["deprecated"]})))
    monkeypatch.setattr(config, "get_record_kind_policy", lambda: policy)
    monkeypatch.setattr(fz, "journal_append", journal.append)
    params = {
        "point.capture": {"parent_handle": P, "name": "Captured", "content": "", "ap_id": "auto"},
        "etch": {"parent_handle": P, "nodes": [
            {"name": "First", "ap_id": "auto"},
            {"name": "Second", "ap_id": "auto", "record_kind": "human"}]},
        "point.extract": {"node_handle": C, "parent_handle": P, "start_line": 2, "end_line": 2, "name": "Extracted"},
        "point.assign_id": {"node_handle": plain},
        "dock.create": {"parent_handle": P, "topic": "Scope", "ap_id": "auto"},
        "point.promote": {"handles": [C], "destination": P, "mode": "derivative"},
    }[verb]
    params.update(record_kind="note", refs={"on": "[ap:SPEC]"})
    if verb == "point.promote" or not stamp:
        params.pop("record_kind")  # The source kind is copied by Program Core, not by NEXUS.
    registry = server.build_node_registry() if verb == "etch" else server.build_anchor_registry()
    async def run():
        try:
            return await dispatch_operation(registry, verb, params,
                operation_boundary=server._mcp_operation_boundary, mutation_admission=server._mcp_mutation_admission,
                exception_mapper=server._mcp_exception_mapper, result_finalizer=server._mcp_operation_result_finalizer)
        finally:
            await client.close()
    result = asyncio.run(run())
    if not stamp and policy == "require" and verb != "point.promote":
        assert result["success"] is False and result["error"]["code"] == "record_kind_required", result
        assert not any(line["outcome"] == "accepted" for line in journal)
        assert any(line["outcome"] == "refused" and line["rule"] == "record_kind_required" for line in journal)
        assert len(wire) == len(nodes) and wire[C]["note"] == html.escape("one\ntwo\nthree")
        return
    assert result["success"], result
    if not stamp and verb != "point.promote":
        assert any("Missing record_kind" in warning for warning in result["warnings"]), result
    accepted = [line for line in journal if line["outcome"] == "accepted"]
    assert len(accepted) == 1, journal
    births = accepted[0]["births"]
    assert len(births) == (2 if verb == "etch" else 1)
    assert all(birth["ap"].startswith("[ap:") and birth["refs"] == {"on": "[ap:SPEC]"} for birth in births)
    if verb == "point.promote":
        assert births[0]["derived_from"] == "[ap:SOURCE]" and births[0]["record_kind"] is None
    else:
        assert births[0]["record_kind"] == ("note" if stamp else None)
    if verb == "point.extract":
        assert accepted[0]["kind"] == "extract" and accepted[0]["target"] == C
    elif verb == "point.assign_id":
        assert accepted[0]["kind"] == "edit" and accepted[0]["target"] == plain
    else:
        assert accepted[0]["target"] == (None if verb == "etch" else births[0]["node"])


def test_require_preflights_a_mixed_promote_batch_before_any_write(monkeypatch, tmp_path):
    from test_anchor_point_promote import setup, promote, A, B, T, ROOT
    from n05_region_harness import publish_fixture_nodes
    client, fake, *_ = setup(monkeypatch, tmp_path)
    fake.state[ROOT]["name"] = "[ap:PROGRAM] Program #prog-root"
    publish_fixture_nodes(client, ({"id": uid, **row} for uid, row in fake.state.items()))
    monkeypatch.setattr(config, "get_record_kind_policy", lambda: "require")
    result = promote(items=[{"handle": A, "destination": T},
                            {"handle": B, "destination": T, "mode": "derivative"}])
    assert result["success"] is False and result["error"]["code"] == "record_kind_required"
    assert not fake.moves and not fake.posts and not fake.creates


def test_async_etch_keeps_top_level_metadata_in_its_job_and_detached_call(monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    client = SimpleNamespace(workflowy_etch=AsyncMock(return_value={
        "success": True, "root_node_ids": ["new"], "nodes_created": 1}))
    submitted = {}
    @asynccontextmanager
    async def hold(**kw):
        yield
    async def start(kind, payload, runner):
        submitted.update(kind=kind, payload=payload, runner=runner)
        return {"success": True, "job_id": "job-one"}
    monkeypatch.setattr(server, "get_client", lambda: client)
    monkeypatch.setattr(server, "_resolve_mutation_region_handle", AsyncMock(return_value=P))
    monkeypatch.setattr(server, "_start_background_job", start)
    monkeypatch.setattr(server, "mutation_region_locks", hold)
    monkeypatch.setattr(server, "_refuse_duplicate_ap_cores", AsyncMock())
    monkeypatch.setattr(server, "_birth_payload_warnings", lambda *args: [])
    refs = {"on": "[ap:SPEC]"}
    async def run():
        await server._node_etch_async_impl(P, [{"name": "Point"}], record_kind="socket", refs=refs)
        refs["on"] = "[ap:CHANGED]"
        await submitted["runner"]("job-one")
    asyncio.run(run())
    assert submitted["payload"]["record_kind"] == "socket"
    assert submitted["payload"]["refs"] == {"on": "[ap:SPEC]"}
    assert client.workflowy_etch.await_args.kwargs["record_kind"] == "socket"
    assert client.workflowy_etch.await_args.kwargs["refs"] == {"on": "[ap:SPEC]"}


@pytest.mark.parametrize("verb, params, implementation", [
    ("point.capture", {"parent_handle": P, "content": "", "name": "Point"}, "_anchor_point_capture_impl"),
    ("point.extract", {"node_handle": C, "parent_handle": P}, "_anchor_point_extract_impl"),
    ("point.assign_id", {"node_handle": C}, "_anchor_point_assign_id_impl"),
    ("point.promote", {"handles": [C], "destination": P}, "_anchor_point_promote_impl"),
    ("dock.create", {"topic": "Dock", "parent_handle": P}, "_anchor_dock_create_impl"),
    ("etch", {"parent_handle": P, "nodes": [{"name": "Point"}]}, "_node_etch_impl"),
])
def test_all_six_public_surfaces_accept_and_forward_metadata(monkeypatch, verb, params, implementation):
    mock = AsyncMock(return_value={"success": True, "root_node_ids": ["new"], "results": [], "summary": {}})
    monkeypatch.setattr(server, implementation, mock)
    registry = server.build_node_registry() if verb == "etch" else server.build_anchor_registry()
    spec = registry.resolve(verb)
    params = {**params, "record_kind": "future_word", "refs": {"custom": "kept"}}
    validate_params(spec, params)
    asyncio.run(spec.handler(params))
    assert mock.await_args.kwargs["record_kind"] == "future_word"
    assert mock.await_args.kwargs["refs"] == {"custom": "kept"}
    assert "config/record_kinds.toml" in spec.describe_suffix
