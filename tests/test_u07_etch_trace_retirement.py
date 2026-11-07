"""U07's ETCH policy boundary, driven without a server or live API writes."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from workflowy_mcp import diagnostic_policy as policy
from workflowy_mcp.client import api_client_etch as etch


@pytest.fixture
def diagnostics(monkeypatch, tmp_path):
    emitted = []
    monkeypatch.setattr(policy, "_sink", emitted.append)
    monkeypatch.setattr(policy, "_counts", {})
    monkeypatch.setattr(policy, "_debug_enabled", False)
    monkeypatch.setattr(etch, "get_runtime_subdir", lambda name: tmp_path / name)
    return emitted


def client(*, fail=False):
    instance = etch.WorkFlowyClientEtch.__new__(etch.WorkFlowyClientEtch)
    writes, dirt = [], []

    async def create(request, **kwargs):
        if fail:
            raise RuntimeError("fixture create failed")
        writes.append(request.model_dump())
        return SimpleNamespace(id=f"node-{len(writes)}")

    instance.create_node = create
    instance._mark_nodes_export_dirty = dirt.append
    return instance, writes, dirt


@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.parametrize("form", ["list", "json", "file"])
def test_normal_etch_is_silent_counted_and_output_unchanged(diagnostics, tmp_path, debug, form):
    policy._set_debug_from_log_level("DEBUG" if debug else "INFO")
    instance, writes, dirt = client()
    forest = [{"name": "Root", "note": "kept", "children": [{"name": "Child"}]}]
    nodes, nodes_file = forest, None
    if form == "json":
        nodes = json.dumps(forest)
    elif form == "file":
        source = tmp_path / "nodes.json"
        source.write_text(json.dumps({"nodes": forest}))
        nodes_file = str(source)
    result = asyncio.run(instance.workflowy_etch("parent", nodes, nodes_file))
    expected = {"success": True, "nodes_created": 2, "root_node_ids": ["node-1"],
                "api_calls": 0, "retries": 0, "errors": []}
    if form == "json":
        expected["_stringify_autofix"] = etch.parse_etch_nodes_payload(nodes)[1]
    assert result == expected
    assert [(row["name"], row["parent_id"], row["note"], row["position"]) for row in writes] == [
        ("Root", "parent", "kept", "bottom"), ("Child", "node-1", None, "bottom")]
    assert dirt == [["parent"]]
    assert diagnostics == []
    counts = policy.output_snapshot()["sources"]["client.etch"]
    assert counts["start"]["cut"] == counts["complete"]["cut"] == 1
    assert counts["created_node"]["cut"] == 2
    assert all(row["seen"] == row["cut"] for row in counts.values())
    assert not list(tmp_path.rglob("*.log*"))


@pytest.mark.parametrize("debug", [False, True])
def test_etch_repair_is_one_canonical_warning_with_the_same_receipt(diagnostics, tmp_path, debug):
    policy._set_debug_from_log_level("DEBUG" if debug else "INFO")
    instance, writes, _ = client()
    payload = '[{"name":"repaired"}] trailing characters'
    result = asyncio.run(instance.workflowy_etch("parent", payload))
    assert result == {"success": True, "nodes_created": 1, "root_node_ids": ["node-1"],
                      "api_calls": 0, "retries": 0, "errors": [],
                      "_stringify_autofix": etch.parse_etch_nodes_payload(payload)[1]}
    assert len(writes) == 1
    assert [(record.template_id, record.severity) for record in diagnostics] == [("json_repaired", "WARNING")]
    assert result["_stringify_autofix"] in diagnostics[0].message
    assert not list(tmp_path.rglob("*.log*"))


@pytest.mark.parametrize("case,template", [("parse", "parse_failed"),
                                         ("type", "invalid_nodes_type"),
                                         ("validation", "validation_failed"),
                                         ("create", "create_failed"),
                                         ("file", "file_read_failed")])
def test_unique_etch_failures_emit_once_without_side_files(diagnostics, tmp_path, case, template):
    instance, writes, _ = client(fail=case == "create")
    nodes = {"parse": "not JSON", "type": None, "validation": [{"name": None}],
             "create": [{"name": "x"}], "file": []}[case]
    result = asyncio.run(instance.workflowy_etch(
        "parent", nodes, str(tmp_path / "missing.json") if case == "file" else None))
    assert result["success"] is False and result["nodes_created"] == 0
    assert result["root_node_ids"] == [] and len(result["errors"]) == 1
    assert writes == []
    assert [(record.template_id, record.severity, record.message) for record in diagnostics] == [
        (template, "ERROR", result["errors"][0])]
    assert not list(tmp_path.rglob("*.log*"))


@pytest.mark.parametrize("scoped", [False, True])
def test_unknown_legacy_etch_diagnostic_keeps_once_on_the_real_unbound_route(
        diagnostics, monkeypatch, tmp_path, capsys, scoped):
    monkeypatch.setattr(policy, "_sink", None)
    source = tmp_path / "source.json"
    source.write_text("{}")
    with etch.weave_log_scope(str(source) if scoped else None):
        etch._log_to_file_helper("unique ETCH diagnostic", "etch")
    assert capsys.readouterr().err.count("unique ETCH diagnostic") == 1
    assert not list(tmp_path.rglob("*.log*"))
    row = policy.output_snapshot()["sources"]["client.etch.compatibility"]["unattributed"]
    assert row == {"seen": 1, "emitted": 1, "debug_muted": 0, "cut": 0}
