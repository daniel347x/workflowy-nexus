"""Create calls are plain Workflowy operations; the journal keeps AP identities."""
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
CREATE_CALLS = [
    ("point.capture", {"parent_handle": P, "content": "", "name": "Point"}),
    ("point.extract", {"node_handle": C, "parent_handle": P}),
    ("point.assign_id", {"node_handle": C}),
    ("point.promote", {"handles": [C], "destination": P}),
    ("dock.create", {"topic": "Dock", "parent_handle": P}),
    ("etch", {"parent_handle": P, "nodes": [{"name": "Point"}]}),
]


@pytest.mark.parametrize("verb, params", CREATE_CALLS)
@pytest.mark.parametrize("field, value", [
    ("record_kind", "note"), ("record_kind", None),
    ("refs", {"on": "[ap:SPEC]"}), ("refs", None),
])
def test_removed_create_parameters_refuse_loudly_without_dispatch(monkeypatch, verb, params, field, value):
    from workflowy_mcp.mcp_api_registry import dispatch_operation
    registry = server.build_node_registry() if verb == "etch" else server.build_anchor_registry()
    with pytest.raises(OperationValidationError) as caught:
        validate_params(registry.resolve(verb), {**params, field: value})
    assert caught.value.code == "forbidden_parameter"
    assert f"The {field} parameter was removed; omit it." in str(caught.value)
    assert caught.value.extra["parameters"] == [field]
    result = asyncio.run(dispatch_operation(registry, verb, {**params, field: value}))
    assert not result["success"] and result["error"]["code"] == "forbidden_parameter"


def test_create_schemas_descriptions_and_configuration_have_no_kind_contract():
    from workflowy_mcp.models.config import ServerConfig
    assert "record_kind_policy" not in ServerConfig.model_fields
    assert not hasattr(config, "get_record_kind_policy")
    assert not hasattr(fz, "validate_birth_metadata")
    assert not hasattr(fz, "birth_policy_warnings")
    assert not hasattr(fz, "RECORD_KIND_FIX")
    for verb, _params in CREATE_CALLS:
        registry = server.build_node_registry() if verb == "etch" else server.build_anchor_registry()
        spec = registry.resolve(verb)
        schema = json.dumps(dict(spec.params_schema), default=dict)
        assert "record_kind" not in schema and '"refs"' not in schema
        assert "record_kind" not in spec.describe_suffix
        assert "opencode-companion" not in spec.describe_suffix
        assert "#prog-root" not in spec.describe_suffix
        assert "record_kind_required" not in spec.domain_error_codes


@pytest.mark.parametrize("field", ["record_kind", "refs"])
def test_nested_removed_fields_are_refused_before_any_create(field):
    value = "note" if field == "record_kind" else {}
    with pytest.raises(OperationValidationError, match=f"{field} parameter was removed; omit it"):
        normalize_extract_ranges(ranges=[
            {"start_line": 1, "end_line": 1, "name": "Point", field: value}])
    with pytest.raises(OperationValidationError, match=f"{field} parameter was removed; omit it"):
        server.normalize_promote_items(items=[
            {"handle": C, "destination": P, "mode": "derivative", field: value}])
    client, calls = _make_client()
    result = asyncio.run(client.workflowy_etch(P, [{"name": "Good"}, {
        "name": "Parent", "children": [{"name": "Bad", field: value}]}]))
    assert not result["success"] and calls == []
    assert f"{field} parameter was removed; omit it" in "\n".join(result["errors"])


@pytest.mark.parametrize("field", ["record_kind", "refs"])
def test_removed_fields_in_file_payloads_are_refused_before_writes(tmp_path, field):
    client, calls = _make_client()
    path = tmp_path / "nodes.json"
    path.write_text(json.dumps({"nodes": [
        {"name": "First"}, {"name": "Second", field: None}]}), encoding="utf-8")
    result = asyncio.run(client.workflowy_etch(P, [], nodes_file=str(path)))
    assert not result["success"] and calls == []
    assert f"{field} parameter was removed; omit it" in "\n".join(result["errors"])


def test_duplicate_live_id_uses_shared_case_insensitive_leading_reader(monkeypatch):
    monkeypatch.setattr(server, "_anchor_cache_by_id", lambda: NODES)
    with pytest.raises(OperationValidationError) as caught:
        asyncio.run(server._refuse_duplicate_ap_cores(("EXISTING",)))
    assert caught.value.code == "duplicate_ap_id"
    assert "ap_id: 'auto'" in str(caught.value)
    asyncio.run(server._refuse_duplicate_ap_cores(("UNUSED",)))
    assert server._explicit_ap_cores_from_payload([{"name": "Citation [ap:EXISTING]"}]) == ()


def test_real_etch_journals_ap_identities_and_single_root_target(monkeypatch):
    client, calls = _make_client()
    lines = []
    monkeypatch.setattr(fz, "journal_append", lines.append)
    frame = fz.JournalFrame("node.etch", "node.etch", "create", parent=P, ancestors=[P])
    frame.token = fz._JOURNAL_FRAME.set(frame)
    payload = [{"name": "[AP:abc] Root", "children": [
        {"name": "No AP"}, {"name": "[ap:copy] Derivative"}, {"name": "Plain"}]}]
    before = copy.deepcopy(payload)
    result = asyncio.run(client.workflowy_etch(P, payload))
    assert result["success"] and len(calls) == 4 and payload == before
    frame.writes_ok = 4
    fz.seam_exit(frame, None)
    line = lines[0]
    assert line["kind"] == "create" and line["target"] == "created-1" and line["ancestors"] == [P]
    assert line["births"] == [
        {"node": "created-1", "ap": "[ap:ABC]"},
        {"node": "created-3", "ap": "[ap:COPY]"}]


def test_extract_target_and_assign_write_kind_keep_their_existing_meanings(monkeypatch):
    for label, kind in (("anchor.point.extract", "extract"), ("anchor.point.assign_id", "edit")):
        frame = fz.JournalFrame(label, label, kind, target=C, parent=P)
        frame.token = fz._JOURNAL_FRAME.set(frame)
        fz.record_birth("created", "[ap:NEW] Point", root=kind == "extract")
        frame.writes_ok = 1
        lines = []
        monkeypatch.setattr(fz, "journal_append", lines.append)
        fz.seam_exit(frame, None)
        assert lines[0]["target"] == C and lines[0]["kind"] == kind
        assert lines[0]["births"][0]["ap"] == "[ap:NEW]"
        assert "record_kind" not in lines[0]["births"][0]
        assert "refs" not in lines[0]["births"][0]


def test_extract_journal_keeps_source_and_destination_ancestry_separate(monkeypatch):
    from types import SimpleNamespace
    from workflowy_mcp.mutation_lease_governance import build_region_child_set, build_region_exact_node
    destination = "55555555-5555-4555-8555-555555555555"
    nodes = {**NODES, destination: {"id": destination, "name": "[ap:OTHER] Other", "parent_id": None}}
    frame = fz.seam_admit(label="anchor.point.extract", verb="anchor.point.extract",
        regions=[build_region_exact_node(C, cache_by_id=nodes),
                 build_region_child_set(destination, cache_by_id=nodes)],
        snapshot=SimpleNamespace(nodes_by_id=nodes, view=None), outermost=True)
    lines = []
    monkeypatch.setattr(fz, "journal_append", lines.append)
    fz.record_birth("new", "[ap:EXTRACTED] Point")
    frame.writes_ok = 1
    fz.seam_exit(frame, None)
    assert lines[0]["target"] == C and lines[0]["ancestors"] == [P, C]
    assert lines[0]["parent_ancestors"] == [destination]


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
def test_real_create_paths_need_no_program_kind_or_engine_store(monkeypatch, tmp_path, verb):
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
    monkeypatch.setattr(fz, "journal_append", journal.append)
    params = {
        "point.capture": {"parent_handle": P, "name": "Captured", "content": "", "ap_id": "auto"},
        "etch": {"parent_handle": P, "nodes": [
            {"name": "First", "ap_id": "auto"}, {"name": "Second", "ap_id": "auto"}]},
        "point.extract": {"node_handle": C, "parent_handle": P, "start_line": 2, "end_line": 2, "name": "Extracted"},
        "point.assign_id": {"node_handle": plain},
        "dock.create": {"parent_handle": P, "topic": "Scope", "ap_id": "auto"},
        "point.promote": {"handles": [C], "destination": P, "mode": "derivative"},
    }[verb]
    registry = server.build_node_registry() if verb == "etch" else server.build_anchor_registry()
    async def run():
        try:
            return await dispatch_operation(registry, verb, params,
                operation_boundary=server._mcp_operation_boundary, mutation_admission=server._mcp_mutation_admission,
                exception_mapper=server._mcp_exception_mapper, result_finalizer=server._mcp_operation_result_finalizer)
        finally:
            await client.close()
    result = asyncio.run(run())
    assert result["success"], result
    assert not any("record_kind" in warning for warning in result["warnings"])
    accepted = [line for line in journal if line["outcome"] == "accepted"]
    assert len(accepted) == 1, journal
    births = accepted[0]["births"]
    assert len(births) == (2 if verb == "etch" else 1)
    assert all(birth["ap"].startswith("[ap:") and "record_kind" not in birth and "refs" not in birth
               for birth in births)
    assert all("derived_from" not in birth for birth in births)
    if verb == "point.extract":
        assert accepted[0]["kind"] == "extract" and accepted[0]["target"] == C
    elif verb == "point.assign_id":
        assert accepted[0]["kind"] == "edit" and accepted[0]["target"] == plain
    else:
        assert accepted[0]["target"] == (None if verb == "etch" else births[0]["node"])


def test_async_etch_keeps_plain_job_input_and_detached_call(monkeypatch):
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
    async def run():
        await server._node_etch_async_impl(P, [{"name": "Point"}])
        await submitted["runner"]("job-one")
    asyncio.run(run())
    assert set(submitted["payload"]) == {"parent_id", "nodes_file"}
    assert "record_kind" not in client.workflowy_etch.await_args.kwargs
    assert "refs" not in client.workflowy_etch.await_args.kwargs
