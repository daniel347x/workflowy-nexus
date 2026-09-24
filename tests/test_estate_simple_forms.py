"""Offline SCRATCH-shaped fixtures; real render funnel, no live daemon calls."""
import asyncio
import json
import types

import pytest
from workflowy_mcp import server as srv
from workflowy_mcp.client.api_client_nexus import WorkFlowyClientNexus

DOCK = "c5e51af5-1111-2222-3333-444444444444"
INNER = "b5cb2d0b-1111-2222-3333-444444444444"
ESTATE = "97a26cce-1111-2222-3333-444444444444"
NODES = [
    {"id": DOCK, "name": "[ap:DOCK01] Estate Test Dock #wfy-ns", "note": '"description is a group"', "parent_id": None},
    {"id": "aaaaaaaa-1111-2222-3333-444444444444", "name": "Outer A #estate-test", "note": "outer body", "parent_id": DOCK},
    {"id": INNER, "name": "Inner Dock #wfy-ns--local", "note": "inner dock", "parent_id": DOCK},
    {"id": "cccccccc-1111-2222-3333-444444444444", "name": "Inner C #estate-test", "note": "inner body", "parent_id": INNER},
    {"id": "dddddddd-1111-2222-3333-444444444444", "name": "Inner D", "note": "inner D body", "parent_id": INNER},
    {"id": ESTATE, "name": "[ap:EST001] T2 estate", "note": "", "parent_id": None},
]
GROUP = {"id": "grp-fc6ec7c3111122223333444444444444", "name": "Scratch | Estate Test", "root_uuid": DOCK, "prefixes": ["estate-test"]}


@pytest.fixture
def env(monkeypatch):
    state = {"note": json.dumps({"dock": DOCK}), "groups": [GROUP], "reads": [], "nodes": [dict(n) for n in NODES]}
    client = WorkFlowyClientNexus.__new__(WorkFlowyClientNexus)
    client._get_nodes_export_cache_nodes = lambda: state["nodes"]
    monkeypatch.setattr(srv, "get_client", lambda: client)

    async def cfg(target_tab):
        return state["groups"], None, {"auto_expand": "expand", "suppress": "suppress", "deprecated": "deprecated"}, ["wfy-suppress"], {"note_session_tags": ["wfy-ns"], "local_anchor_postfixes": ["local"]}

    async def vocab(target_tab):
        return ["wfy-ns"], {"local_postfixes": ["local"]}

    async def note_cfg(target_tab):
        return ["wfy-ns"], ["wfy-suppress"], None, {"local_anchor_postfixes": ["local"]}

    async def note(handle, as_raw_node=True, **kw):
        state["reads"].append(handle)
        return types.SimpleNamespace(id=ESTATE, name="T2 estate", note=state["note"])

    monkeypatch.setattr(srv, "_resolve_slice_group_config", cfg)
    monkeypatch.setattr(srv, "_read_anchor_dock_vocabulary", vocab)
    monkeypatch.setattr(srv, "_resolve_note_session_config", note_cfg)
    monkeypatch.setattr(srv, "_node_read_impl", note)
    return state


def estate(handle="[ap:EST001]", **kw):
    return asyncio.run(srv._glimpse_estate_impl(handle=handle, **kw))


def test_plain_name_note(env):
    env["note"] = "Estate Test"
    result = estate()
    assert isinstance(result, str) and "Outer A" in result and "Inner C" in result


@pytest.mark.parametrize("descend", [False, True])
def test_dock_note(env, descend):
    env["note"] = json.dumps({"dock": "c5e51af5", "descend": descend})
    result = estate()
    assert isinstance(result, str) and "Outer A" in result
    assert ("inner body" in result) == descend and ("inner D body" in result) == descend


@pytest.mark.parametrize("handle", ["c5e51af5", "[ap:DOCK01]", DOCK])
def test_bare_dock_first(env, handle):
    result = estate(handle)
    assert isinstance(result, str) and "Outer A" in result and "Inner C" not in result
    assert not env["reads"]  # Dock description never parsed/read as an estate.


@pytest.mark.parametrize("handle", ["c5e51af5", "[ap:DOCK01]"])
def test_bare_dock_note(env, handle):
    env["note"] = handle
    result = estate()
    assert isinstance(result, str) and "Outer A" in result and "Inner C" not in result
    assert len(env["reads"]) == 1


def test_nesting_refused(env):
    env["note"] = '"97a26cce"'
    result = estate()
    assert result["success"] is False and "simple_form_nesting_refused" in str(result)
    assert len(env["reads"]) == 1


def test_double_match(env):
    env["groups"] = [{**GROUP, "name": "c5e51af5"}]
    result = estate("c5e51af5")
    assert result["code"] == "simple_form_double_match"
    assert DOCK in result["error"] and GROUP["id"] in result["error"]
    assert not env["reads"]


def test_bad_entry_isolated(env):
    env["note"] = json.dumps(["97a26cce", {"dock": "c5e51af5"}])
    result = estate()
    assert isinstance(result, str) and "simple_form_nesting_refused" in result and "Outer A" in result


def test_declared_code_and_legacy_boundary():
    registry = srv.build_glimpse_registry()
    for payload, code in [({"success": False, "error": "old"}, "glimpse_request_failed"),
                          ({"success": False, "code": "undeclared", "error": "old"}, "glimpse_request_failed"),
                          ({"success": False, "code": "simple_form_double_match", "error": "collision"}, "simple_form_double_match")]:
        out = srv._render_family_result_or_error(registry, "run", payload)
        assert out["error"]["code"] == code and out["error"]["extra"]["legacy_result"] == payload
