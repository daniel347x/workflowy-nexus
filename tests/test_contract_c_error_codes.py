"""Contract C ([ap:ITB0XR]): typed NEXUS error codes emitted from their true sources."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from workflowy_mcp import server as srv
from workflowy_mcp.client.api_client_etch import WorkFlowyClientEtch
from workflowy_mcp.client.api_client_nexus import WorkFlowyClientNexus
from workflowy_mcp.mcp_api_registry import (
    CORE_ERROR_CODES,
    OperationRegistry,
    OperationSpec,
    dispatch_operation,
)
from workflowy_mcp.models.errors import (
    APIResponseError,
    AccountWriteBlockedError,
    BrokerRoutingError,
    HandleNotFoundError,
    NetworkError,
    NoLiveWorkflowyTabError,
    NodeNotFoundError,
    RateLimitError,
)
from workflowy_mcp.models.node import WorkFlowyNode


CONTRACT_C_NEW_CODES = (
    "not_found",
    "account_write_blocked",
    "rate_limited",
    "write_forbidden",
    "no_live_workflowy_tab",
    "no_browser_connected",
    "unknown_target_tab",
)

PARENT_UUID = "11111111-2222-3333-4444-555555555555"
NODE_UUID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
MISSING_UUID = "deadbeef-0000-4000-8000-000000000000"
AMBIG_A = "abcdef01-0000-4000-8000-000000000001"
AMBIG_B = "abcdef01-0000-4000-8000-000000000002"


def _dispatch(registry: OperationRegistry, verb: str, params: dict[str, Any]) -> Any:
    return asyncio.run(
        dispatch_operation(
            registry,
            verb,
            params,
            exception_mapper=srv._mcp_exception_mapper,
        )
    )


def _install_cache_nodes(monkeypatch, nodes: list[dict[str, Any]]) -> Any:
    by_id = {n["id"]: n for n in nodes}

    class _FakeClient:
        def _get_nodes_export_cache_nodes(self):
            return list(nodes)

        async def export_nodes(self, node_id=None, **_kwargs):
            return {"nodes": list(nodes)}

    client = _FakeClient()
    monkeypatch.setattr(srv, "get_client", lambda: client)
    monkeypatch.setattr(srv, "_rate_limiter", None)
    monkeypatch.setattr(srv, "_anchor_cache_by_id", lambda: dict(by_id))
    monkeypatch.setattr(
        "workflowy_mcp.client.api_client_nexus.load_nodes_by_id_from_cache",
        lambda _c: dict(by_id),
    )

    async def _noop_prepare(_nodes_map, **_kw):
        return None

    monkeypatch.setattr(
        "workflowy_mcp.client.api_client_nexus.prepare_identity_for_read",
        _noop_prepare,
    )
    monkeypatch.setattr(srv, "prepare_identity_for_read", _noop_prepare, raising=False)
    monkeypatch.setattr(
        "workflowy_mcp.archive_context.archive_miss",
        lambda _cand, **_kw: (None, None),
    )
    monkeypatch.setattr(
        "workflowy_mcp.archive_context.ap_miss_hint",
        lambda _cand: None,
    )
    return client


# ---------------------------------------------------------------------------
# 0. Shared foundation
# ---------------------------------------------------------------------------


def test_core_error_codes_and_exception_hierarchy():
    for code in CONTRACT_C_NEW_CODES:
        assert code in CORE_ERROR_CODES

    h_err = HandleNotFoundError("deadbeef", "handle 'deadbeef' did not resolve")
    assert isinstance(h_err, NodeNotFoundError)
    assert isinstance(h_err, RuntimeError)
    assert str(h_err) == "handle 'deadbeef' did not resolve"

    t_err = NoLiveWorkflowyTabError("No live Workflowy tab")
    assert isinstance(t_err, NetworkError)
    assert isinstance(t_err, RuntimeError)

    b_err = BrokerRoutingError(
        "unknown_target_tab",
        "No connected tab",
        available_endpoints=[{"alias": "main", "endpoint_id": "ep-1"}],
    )
    assert isinstance(b_err, NetworkError)
    assert b_err.broker_code == "unknown_target_tab"
    assert b_err.available_endpoints == [{"alias": "main", "endpoint_id": "ep-1"}]


def test_render_family_passthrough_whitelists_contract_c_only():
    glimpse_reg = srv.build_glimpse_registry()
    for code in CONTRACT_C_NEW_CODES:
        out = srv._render_family_result_or_error(
            glimpse_reg, "run", {"success": False, "code": code, "error": f"boom {code}"}
        )
        assert out["success"] is False
        assert out["error"]["code"] == code

    # Undeclared non-Contract-C codes still collapse to the family failure code.
    out_other = srv._render_family_result_or_error(
        glimpse_reg,
        "run",
        {"success": False, "code": "anchor_dock_root_detected", "error": "dock root"},
    )
    assert out_other["error"]["code"] == "glimpse_request_failed"

    lightning_reg = srv.build_lightning_rod_registry()
    out_param = srv._render_family_result_or_error(
        lightning_reg,
        "render_search",
        {"success": False, "code": "invalid_parameter_value", "error": "bad value"},
    )
    assert out_param["error"]["code"] == "lightning_request_failed"


# ---------------------------------------------------------------------------
# 1. forbidden_parameter + error.extra.parameters (4 sites)
# ---------------------------------------------------------------------------


def test_forbidden_parameter_unknown_params_carry_extra_parameters():
    node_reg = srv.build_node_registry()
    res = _dispatch(node_reg, "read", {"node_handle": NODE_UUID, "_nexus": {"id": "k"}})
    assert res["success"] is False
    assert res["error"]["code"] == "forbidden_parameter"
    assert res["error"]["extra"] == {"parameters": ["_nexus"]}

    sys_reg = srv.build_system_registry()
    res2 = _dispatch(sys_reg, "job.status", {"view": "summary", "bogus": 1})
    assert res2["success"] is False
    assert res2["error"]["code"] == "forbidden_parameter"
    assert res2["error"]["extra"] == {"parameters": ["bogus"]}


def test_forbidden_parameter_legacy_alias_and_key_slip_conflicts_carry_extra_parameters():
    glimpse_reg = srv.build_glimpse_registry()
    # Legacy alias `root_uuid` conflicts with canonical `root_handle`.
    res_alias = _dispatch(
        glimpse_reg, "run", {"root_uuid": NODE_UUID, "root_handle": NODE_UUID}
    )
    assert res_alias["success"] is False
    assert res_alias["error"]["code"] == "forbidden_parameter"
    assert res_alias["error"]["extra"] == {"parameters": ["root_uuid"]}

    # Tolerated key slip `handle` conflicts with canonical `node_handle` (different values).
    node_reg = srv.build_node_registry()
    res_slip = _dispatch(
        node_reg, "read", {"node_handle": NODE_UUID, "handle": MISSING_UUID}
    )
    assert res_slip["success"] is False
    assert res_slip["error"]["code"] == "forbidden_parameter"
    assert res_slip["error"]["extra"] == {"parameters": ["handle"]}


def test_forbidden_parameter_point_extract_unknown_range_fields():
    anchor_reg = srv.build_anchor_registry()
    res = _dispatch(
        anchor_reg,
        "point.extract",
        {
            "node_handle": NODE_UUID,
            "parent_handle": PARENT_UUID,
            "ranges": [
                {"start_line": 1, "end_line": 2, "name": "Cut", "bogus_b": 1, "bogus_a": 2}
            ],
        },
    )
    assert res["success"] is False
    assert res["error"]["code"] == "forbidden_parameter"
    assert res["error"]["extra"] == {"parameters": ["bogus_a", "bogus_b"]}


# ---------------------------------------------------------------------------
# 2. not_found (handle miss, HTTP 404, distinct from ambiguity & N05)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "family_builder, verb, params",
    [
        (srv.build_node_registry, "read", {"node_handle": MISSING_UUID}),
        (srv.build_node_registry, "export", {"node_handle": MISSING_UUID}),
        (srv.build_node_registry, "search", {"query": "needle", "root_handle": MISSING_UUID}),
        (srv.build_node_registry, "ancestors", {"node_handle": MISSING_UUID}),
        (srv.build_anchor_registry, "point.read", {"node_handle": MISSING_UUID}),
        (srv.build_anchor_registry, "dock.peek", {"dock_handle": MISSING_UUID}),
        (srv.build_anchor_registry, "dock.render", {"dock_handle": MISSING_UUID}),
        (srv.build_anchor_registry, "dock.get_description", {"dock_handle": MISSING_UUID}),
        (srv.build_anchor_registry, "search", {"dock_handle": MISSING_UUID, "query": "x"}),
        (
            srv.build_slice_group_registry,
            "create",
            {"name": "G", "tags": ["foo"], "root_handle": MISSING_UUID},
        ),
    ],
)
def test_handle_miss_emits_not_found(monkeypatch, family_builder, verb, params):
    _install_cache_nodes(
        monkeypatch,
        [{"id": NODE_UUID, "name": "Present", "note": "", "parent_id": None}],
    )

    async def _fake_ns_config(_target_tab):
        return (["wfy-ns"], [], None, {"note_session_tags": ["wfy-ns"]})

    monkeypatch.setattr(srv, "_resolve_note_session_config", _fake_ns_config)
    res = _dispatch(family_builder(), verb, params)
    assert res["success"] is False
    assert res["error"]["code"] == "not_found"


def test_ambiguous_handle_stays_distinct_from_not_found(monkeypatch):
    _install_cache_nodes(
        monkeypatch,
        [
            {"id": AMBIG_A, "name": "First", "note": "", "parent_id": None},
            {"id": AMBIG_B, "name": "Second", "note": "", "parent_id": None},
        ],
    )
    res = _dispatch(srv.build_node_registry(), "read", {"node_handle": "abcdef01"})
    assert res["success"] is False
    assert res["error"]["code"] == "operation_failed"
    assert "ambiguous" in res["error"]["message"].lower()


def test_http_404_on_read_and_mutation_emits_not_found(monkeypatch):
    async def _raise_404(*_a, **_kw):
        raise NodeNotFoundError(NODE_UUID, "HTTP 404 node missing")

    monkeypatch.setattr(srv, "_node_read_impl", _raise_404)
    res_read = _dispatch(srv.build_node_registry(), "read", {"node_handle": NODE_UUID})
    assert res_read["success"] is False
    assert res_read["error"]["code"] == "not_found"

    monkeypatch.setattr(srv, "_node_edit_impl", _raise_404)
    res_edit = _dispatch(
        srv.build_node_registry(), "edit", {"node_handle": NODE_UUID, "name": "New"}
    )
    assert res_edit["success"] is False
    assert res_edit["error"]["code"] == "not_found"


def test_n05_cache_absent_mutator_parent_stays_mutation_region_error(monkeypatch):
    _install_cache_nodes(
        monkeypatch,
        [{"id": NODE_UUID, "name": "Other", "note": "", "parent_id": None}],
    )
    res = _dispatch(
        srv.build_node_registry(),
        "etch",
        {"parent_handle": MISSING_UUID, "nodes": [{"name": "Child"}]},
    )
    assert res["success"] is False
    assert res["error"]["code"] == "mutation_region_error"
    assert res["error"]["extra"]["reason"] == "unresolvable_region"


# ---------------------------------------------------------------------------
# 3, 4, 5. account_write_blocked, rate_limited, write_forbidden (incl. ETCH & capture)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "exc, expected_code, expected_extra_key",
    [
        (
            AccountWriteBlockedError(retry_after=60.0, blocked_until=9999.0, reason="WFB(3)"),
            "account_write_blocked",
            "retry_after",
        ),
        (RateLimitError(retry_after=15.0), "rate_limited", "retry_after"),
        (APIResponseError(403, "Forbidden by server"), "write_forbidden", "status_code"),
    ],
)
def test_api_error_mapping_on_edit_and_zero_created_etch(
    monkeypatch, exc, expected_code, expected_extra_key
):
    async def _raise_exc(*_a, **_kw):
        raise exc

    monkeypatch.setattr(srv, "_node_edit_impl", _raise_exc)
    res_edit = _dispatch(
        srv.build_node_registry(), "edit", {"node_handle": NODE_UUID, "name": "New"}
    )
    assert res_edit["success"] is False
    assert res_edit["error"]["code"] == expected_code
    assert expected_extra_key in (res_edit["error"].get("extra") or {})

    # Zero-created workflowy_etch re-raises typed API failure directly.
    client = WorkFlowyClientEtch.__new__(WorkFlowyClientEtch)
    client._mark_nodes_export_dirty = lambda _ids: None  # type: ignore[method-assign]
    client.create_node = _raise_exc  # type: ignore[method-assign]
    with pytest.raises(type(exc)):
        asyncio.run(client.workflowy_etch(PARENT_UUID, [{"name": "First"}]))


def test_non_403_api_response_error_stays_operation_failed(monkeypatch):
    async def _raise_400(*_a, **_kw):
        raise APIResponseError(400, "Bad request")

    monkeypatch.setattr(srv, "_node_edit_impl", _raise_400)
    res = _dispatch(
        srv.build_node_registry(), "edit", {"node_handle": NODE_UUID, "name": "New"}
    )
    assert res["success"] is False
    assert res["error"]["code"] == "operation_failed"


def test_partial_etch_and_capture_tag_failure_emit_typed_code_with_detail(monkeypatch):
    # Partial create in workflowy_etch: node 1 succeeds, node 2 hits WFB.
    client = WorkFlowyClientEtch.__new__(WorkFlowyClientEtch)
    client._mark_nodes_export_dirty = lambda _ids: None  # type: ignore[method-assign]
    calls = {"n": 0}

    async def _create_then_block(request, _internal_call=False, **_kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return WorkFlowyNode(id="created-1", name=request.name)
        raise AccountWriteBlockedError(retry_after=30.0, blocked_until=1234.0, reason="WFB")

    client.create_node = _create_then_block  # type: ignore[method-assign]
    partial = asyncio.run(
        client.workflowy_etch(PARENT_UUID, [{"name": "One"}, {"name": "Two"}])
    )
    assert partial["success"] is False
    assert partial["nodes_created"] == 1
    assert partial["root_node_ids"] == ["created-1"]
    assert partial["error_code"] == "account_write_blocked"

    # Public node.etch converts the partial receipt into make_error with detail preserved.
    async def _fake_etch_sync(*_a, **_kw):
        return partial

    monkeypatch.setattr(srv, "_node_etch_sync_impl", _fake_etch_sync)
    res_etch = _dispatch(
        srv.build_node_registry(),
        "etch",
        {"parent_handle": PARENT_UUID, "nodes": [{"name": "One"}, {"name": "Two"}]},
    )
    assert res_etch["success"] is False
    assert res_etch["error"]["code"] == "account_write_blocked"
    assert res_etch["error"]["extra"]["detail"]["root_node_ids"] == ["created-1"]

    # Public anchor.point.capture on add_to_anchor 403 tag failure preserves landed roots.
    async def _fake_capture_impl(*_a, **_kw):
        return {
            "success": False,
            "nodes_created": 1,
            "root_node_ids": ["created-1"],
            "error": "Created 1 node(s), but adding tags failed: 403",
            "errors": ["Created 1 node(s), but adding tags failed: 403"],
            "error_code": "write_forbidden",
        }

    monkeypatch.setattr(srv, "_anchor_point_capture_impl", _fake_capture_impl)
    res_cap = _dispatch(
        srv.build_anchor_registry(),
        "point.capture",
        {"parent_handle": PARENT_UUID, "name": "Note", "content": "Body"},
    )
    assert res_cap["success"] is False
    assert res_cap["error"]["code"] == "write_forbidden"
    assert res_cap["error"]["extra"]["detail"]["root_node_ids"] == ["created-1"]


def test_add_to_anchor_tag_403_sets_write_forbidden_error_code(monkeypatch):
    from workflowy_mcp.client import api_client_nexus as nx

    client = WorkFlowyClientNexus.__new__(WorkFlowyClientNexus)

    async def _export(_nid=None, **_kw):
        return {"nodes": [{"id": PARENT_UUID, "name": "Dock", "note": "", "parent_id": None}]}

    async def _etch(_pid, _nodes, **_kw):
        return {"success": True, "nodes_created": 1, "root_node_ids": ["root-1"], "errors": []}

    async def _add_tag(_nid, _tags, **_kw):
        raise APIResponseError(403, "Forbidden")

    client.export_nodes = _export  # type: ignore[assignment]
    client.workflowy_etch = _etch  # type: ignore[assignment]
    client.workflowy_add_tag = _add_tag  # type: ignore[assignment]
    monkeypatch.setattr(
        nx,
        "resolve_uuid_or_anchor_point_handle",
        lambda h, _m: {"resolved_uuid": h, "resolved_via": "uuid"},
    )
    monkeypatch.setattr(
        nx, "_classify_node_map_state", lambda _u, _m: {"state": "unmapped", "file_path": None}
    )
    monkeypatch.setattr(nx, "_anchor_target_guard_error", lambda _v: None)

    out = asyncio.run(
        client.add_to_anchor(PARENT_UUID, content="body", name="Cap", tags=["slice"])
    )
    assert out["success"] is False
    assert out["error_code"] == "write_forbidden"
    assert out["root_node_ids"] == ["root-1"]


# ---------------------------------------------------------------------------
# 6. no_live_workflowy_tab, no_browser_connected, unknown_target_tab
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "family_builder, verb, params",
    [
        (srv.build_system_registry, "config.get", {}),
        (srv.build_anchor_registry, "dock.list", {}),
        (srv.build_slice_group_registry, "list", {}),
        (srv.build_slice_group_registry, "get", {"group_handle": "grp-1"}),
        (srv.build_glimpse_registry, "run", {}),
        (srv.build_glimpse_registry, "run", {"render_spec": "modal"}),
        (srv.build_glimpse_registry, "run", {"group_handle": "grp-1"}),
        (srv.build_glimpse_registry, "run", {"root_handle": NODE_UUID, "push_to_modal": True}),
    ],
)
def test_no_ws_connection_emits_no_live_workflowy_tab(
    monkeypatch, family_builder, verb, params
):
    _install_cache_nodes(
        monkeypatch,
        [{"id": NODE_UUID, "name": "Root", "note": "", "parent_id": None}],
    )
    real_client = WorkFlowyClientNexus.__new__(WorkFlowyClientNexus)
    real_client._get_nodes_export_cache_nodes = lambda: [  # type: ignore[method-assign]
        {"id": NODE_UUID, "name": "Root", "note": "", "parent_id": None}
    ]
    monkeypatch.setattr(srv, "get_client", lambda: real_client)

    async def _no_ws(*_a, **_kw):
        return (None, None)

    monkeypatch.setattr(srv, "get_ws_connection_with_grace_wait", _no_ws)
    res = _dispatch(family_builder(), verb, params)
    assert res["success"] is False
    assert res["error"]["code"] == "no_live_workflowy_tab"


@pytest.mark.parametrize("broker_code", ["no_browser_connected", "unknown_target_tab"])
def test_broker_routing_codes_forward_distinctly(monkeypatch, broker_code):
    client = WorkFlowyClientNexus.__new__(WorkFlowyClientNexus)

    async def _fake_ws_rr(action, **_kw):
        return {
            "success": False,
            "code": broker_code,
            "error": f"broker says {broker_code}",
            "available_endpoints": [{"alias": "tab-a", "endpoint_id": "ep-1"}],
        }

    client._ws_request_response = _fake_ws_rr  # type: ignore[method-assign]
    monkeypatch.setattr(srv, "get_client", lambda: client)

    async def _have_ws(*_a, **_kw):
        return (object(), object())

    monkeypatch.setattr(srv, "get_ws_connection_with_grace_wait", _have_ws)

    # 1) system.config.get (via get_extension_settings)
    res_cfg = _dispatch(srv.build_system_registry(), "config.get", {"target_tab": "missing"})
    assert res_cfg["success"] is False
    assert res_cfg["error"]["code"] == broker_code
    assert res_cfg["error"]["extra"]["available_endpoints"] == [
        {"alias": "tab-a", "endpoint_id": "ep-1"}
    ]

    # 2) slice_group.list (via get_slice_group_config -> dict catch -> make_error)
    res_sg = _dispatch(srv.build_slice_group_registry(), "list", {"target_tab": "missing"})
    assert res_sg["success"] is False
    assert res_sg["error"]["code"] == broker_code

    # 3) glimpse.run modal readback (via _ws_request_response directly)
    res_modal = _dispatch(
        srv.build_glimpse_registry(),
        "run",
        {"render_spec": "modal", "target_tab": "missing"},
    )
    assert res_modal["success"] is False
    assert res_modal["error"]["code"] == broker_code

    # 4) anchor.dock.list (via _list_anchors_internal -> dict catch -> make_error)
    res_docks = _dispatch(
        srv.build_anchor_registry(), "dock.list", {"target_tab": "missing"}
    )
    assert res_docks["success"] is False
    assert res_docks["error"]["code"] == broker_code

    # 5) set_slice_groups preserves broker_code via BrokerRoutingError
    with pytest.raises(BrokerRoutingError) as exc_info:
        asyncio.run(
            client.set_slice_groups(
                ws_connection=object(),
                ws_queue=object(),
                expand_groups=[],
                target_tab="missing",
            )
        )
    assert exc_info.value.broker_code == broker_code


def test_ambiguous_browser_target_is_not_conflated_with_tab_absence(monkeypatch):
    client = WorkFlowyClientNexus.__new__(WorkFlowyClientNexus)

    async def _fake_ws_rr(action, **_kw):
        return {
            "success": False,
            "code": "ambiguous_browser_target",
            "error": "Multiple tabs connected; pass target_tab",
        }

    client._ws_request_response = _fake_ws_rr  # type: ignore[method-assign]
    monkeypatch.setattr(srv, "get_client", lambda: client)

    async def _have_ws(*_a, **_kw):
        return (object(), object())

    monkeypatch.setattr(srv, "get_ws_connection_with_grace_wait", _have_ws)

    res = _dispatch(srv.build_system_registry(), "config.get", {})
    assert res["success"] is False
    assert res["error"]["code"] == "operation_failed"
