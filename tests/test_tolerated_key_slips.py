"""Tolerated ``node_*`` -> ``note_*`` key slips at the params-normalization seam.

Five mistaken spellings (``node_edits``, ``node_file``, ``node_search``,
``node_replace``, ``node``) are absorbed silently in the one dispatch funnel
(``_apply_tolerated_key_slips`` in ``mcp_api_registry``), beside the JSON-string
grace, and advertised nowhere.  Locked here, per slip:

(a) the mistaken spelling behaves byte-identically to the correct one --
    the handler receives identical kwargs and returns the identical result;
(b) the mistaken spelling appears nowhere in ``tools/list`` or ``describe``
    output (schema keys and serialized text);
(c) a correctly-spelled key is never overridden by the mistaken one;
(d) a genuine ``nodes`` payload (point.capture / node.etch) is untouched, and a
    slip that is itself a legitimate key of a verb is never shadowed;
(e) both spellings present with different values is the loud error.

(b) and (d) are preservation assertions: they pass on the pre-fix tree by
construction and exist to keep the grace invisible and the real key safe.
(a), (c) and (e) are change-detecting: pre-fix every one of them is a
``forbidden_parameter`` on the slip.
"""

from __future__ import annotations

import asyncio
import json
import re

import pytest

from workflowy_mcp import server
from workflowy_mcp.mcp_api_registry import (
    OperationRegistry,
    OperationSpec,
    dispatch_operation,
)


SLIPS = {
    "node_edits": "note_edits",
    "node_file": "note_file",
    "node_search": "note_search",
    "node_replace": "note_replace",
    "node": "note",
}
# ``node`` alone is a legitimate word everywhere (the family, ``node_handle``),
# so the text check covers the four compound slips; the bare ``node`` slip is
# covered by the schema-key check.
_COMPOUND_SLIP_RE = re.compile(r"\bnode_(edits|file|search|replace)\b")


def _run(coro):
    return asyncio.run(coro)


def _node_registry(monkeypatch):
    received: list[dict] = []

    async def edit(handle, **kwargs):
        received.append({"handle": handle, **kwargs})
        return {"id": handle, "note": kwargs.get("note")}

    monkeypatch.setattr(server, "_node_edit_impl", edit)
    return server.build_node_registry(), received


def _anchor_registry(monkeypatch):
    received: list[dict] = []

    async def capture(parent, **kwargs):
        received.append({"parent": parent, **kwargs})
        return {"success": True, "root_node_ids": ["P"]}

    monkeypatch.setattr(server, "_anchor_point_capture_impl", capture)
    return server.build_anchor_registry(), received


def _edit_value(intended: str, tmp_path):
    if intended == "note_edits":
        return [{"search": "old", "replace": "new"}]
    if intended == "note_file":
        path = tmp_path / "replacement.md"
        path.write_text("# Replaced\n\nbody\n", encoding="utf-8")
        return str(path)
    return f"value-for-{intended}"


# ---------------------------------------------------------------------------
# (a) byte-identical behaviour, per slip, through the real family handlers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("slip,intended", sorted(SLIPS.items()))
def test_a_node_edit_slip_is_byte_identical_to_the_correct_key(
    monkeypatch, tmp_path, slip, intended
):
    registry, received = _node_registry(monkeypatch)
    value = _edit_value(intended, tmp_path)
    extra = {"note_replace": "r"} if intended == "note_search" else {}

    correct = _run(
        dispatch_operation(
            registry, "edit", {"node_handle": "N", intended: value, **extra}
        )
    )
    slipped = _run(
        dispatch_operation(
            registry, "edit", {"node_handle": "N", slip: value, **extra}
        )
    )

    assert len(received) == 2
    assert received[0] == received[1]
    assert slip not in received[1]
    assert correct == slipped
    assert correct["success"] is True and correct["operation"] == "node.edit"


def test_a_point_capture_node_file_slip_is_byte_identical(monkeypatch, tmp_path):
    registry, received = _anchor_registry(monkeypatch)
    path = tmp_path / "capture.md"
    path.write_text("# Captured\n", encoding="utf-8")

    correct = _run(
        dispatch_operation(
            registry, "point.capture", {"parent_handle": "P", "note_file": str(path)}
        )
    )
    slipped = _run(
        dispatch_operation(
            registry, "point.capture", {"parent_handle": "P", "node_file": str(path)}
        )
    )
    assert len(received) == 2
    assert received[0] == received[1]
    assert received[1]["note_file"] == str(path)
    assert "node_file" not in received[1]
    assert correct == slipped
    assert correct["changed"] is True


def test_a_slip_survives_the_json_string_grace(monkeypatch):
    registry, received = _node_registry(monkeypatch)
    payload = json.dumps({"node_handle": "N", "node_search": "s", "node_replace": "r"})
    result = _run(dispatch_operation(registry, "edit", payload))
    assert result["success"] is True
    assert received[0]["note_search"] == "s"
    assert received[0]["note_replace"] == "r"


# ---------------------------------------------------------------------------
# (b) advertised nowhere: describe output and tools/list
# ---------------------------------------------------------------------------


def _all_registries() -> dict[str, OperationRegistry]:
    return {
        name: value
        for name, value in vars(server).items()
        if name.endswith("_REGISTRY") and isinstance(value, OperationRegistry)
    }


def test_b_slips_absent_from_every_describe_surface():
    registries = _all_registries()
    assert len(registries) == 8
    for name, registry in registries.items():
        index = registry.describe_index()
        assert not _COMPOUND_SLIP_RE.search(json.dumps(index, default=str)), name
        for spec in registry.operations():
            full = registry.describe_full(spec.verb)
            properties = full["params_schema"].get("properties") or {}
            assert not set(properties).intersection(SLIPS), (name, spec.verb)
            assert not set(spec.param_aliases).intersection(SLIPS), (name, spec.verb)
            assert not _COMPOUND_SLIP_RE.search(json.dumps(full, default=str)), (
                name,
                spec.verb,
            )


def test_b_slips_absent_from_tools_list():
    tools = _run(server.mcp.list_tools())
    assert tools
    for tool in tools:
        blob = json.dumps(
            {"name": tool.name, "description": tool.description, "parameters": tool.parameters},
            default=str,
        )
        assert not _COMPOUND_SLIP_RE.search(blob), tool.name
        properties = (tool.parameters or {}).get("properties") or {}
        assert not set(properties).intersection(SLIPS), tool.name


# ---------------------------------------------------------------------------
# (c) the correct spelling always wins
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("slip,intended", sorted(SLIPS.items()))
def test_c_correct_key_is_never_overridden_when_both_carry_the_same_value(
    monkeypatch, tmp_path, slip, intended
):
    registry, received = _node_registry(monkeypatch)
    value = _edit_value(intended, tmp_path)
    extra = {"note_replace": "r"} if intended == "note_search" else {}

    correct_only = _run(
        dispatch_operation(
            registry, "edit", {"node_handle": "N", intended: value, **extra}
        )
    )
    both_same = _run(
        dispatch_operation(
            registry,
            "edit",
            {"node_handle": "N", intended: value, slip: value, **extra},
        )
    )
    assert len(received) == 2
    assert received[0] == received[1]
    assert slip not in received[1]
    assert correct_only == both_same


# ---------------------------------------------------------------------------
# (d) real keys pass through untouched; a legitimate slip-spelled key is never shadowed
# ---------------------------------------------------------------------------


def test_d_point_capture_nodes_payload_is_untouched(monkeypatch):
    registry, received = _anchor_registry(monkeypatch)
    nodes = [{"name": "Recap", "note": "# Body", "children": [{"name": "Item"}]}]
    result = _run(
        dispatch_operation(registry, "point.capture", {"parent_handle": "P", "nodes": nodes})
    )
    assert result["changed"] is True
    assert received[0]["nodes"] == nodes
    assert received[0]["note_file"] is None
    assert "note" not in received[0] and "node" not in received[0]


def test_d_node_etch_nodes_payload_is_untouched(monkeypatch):
    seen = []

    async def etch(parent, nodes=None, nodes_file=None, **kwargs):
        seen.append((parent, nodes, nodes_file, kwargs))
        return {"success": True, "root_node_ids": ["E"]}

    monkeypatch.setattr(server, "_node_etch_impl", etch)
    registry = server.build_node_registry()
    nodes = [{"name": "x", "note": "n"}]
    result = _run(
        dispatch_operation(registry, "etch", {"parent_handle": "P", "nodes": nodes})
    )
    assert result["success"] is True
    assert seen[0][0] == "P" and seen[0][1] == nodes


def test_d_slip_without_an_intended_key_on_that_verb_falls_through_unchanged(monkeypatch):
    # point.capture has no ``note`` key (its body is ``content``), so ``node``
    # is not mapped there: the ordinary forbidden_parameter names the slip.
    registry, received = _anchor_registry(monkeypatch)
    result = _run(
        dispatch_operation(
            registry, "point.capture", {"parent_handle": "P", "node": "body"}
        )
    )
    assert result["error"]["code"] == "forbidden_parameter"
    assert "'node'" in result["error"]["message"]
    assert "'note'" not in result["error"]["message"].split(";")[0]
    assert received == []


async def _echo(params):
    return params


def _demo_spec(properties, **overrides):
    values = {
        "family": "demo",
        "verb": "run",
        "summary": "Run the demo operation.",
        "side_effects": ("pure_read",),
        "async_mode": "never",
        "params_schema": {
            "type": "object",
            "properties": properties,
            "additionalProperties": False,
        },
        "returns": {"type": "object"},
        "examples": (),
        "related": (),
        "handler": _echo,
        "cache_backed": False,
    }
    values.update(overrides)
    return OperationSpec(**values)


def test_d_slip_that_is_a_legitimate_property_is_never_shadowed():
    registry = OperationRegistry("demo", "Demo operations.")
    registry.register(
        _demo_spec({"node": {"type": "string"}, "note": {"type": "string"}})
    )
    assert _run(dispatch_operation(registry, "run", {"node": "N"})) == {"node": "N"}
    assert _run(dispatch_operation(registry, "run", {"node": "N", "note": "T"})) == {
        "node": "N",
        "note": "T",
    }


def test_d_slip_that_is_a_legacy_alias_is_never_shadowed():
    registry = OperationRegistry("demo", "Demo operations.")
    registry.register(
        _demo_spec(
            {"node_handle": {"type": "string"}, "note": {"type": "string"}},
            param_aliases={"node": "node_handle"},
        )
    )
    assert _run(dispatch_operation(registry, "run", {"node": "N"})) == {"node_handle": "N"}


# ---------------------------------------------------------------------------
# (e) both spellings, different values -> loud error, handler never runs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("slip,intended", sorted(SLIPS.items()))
def test_e_both_spellings_with_different_values_is_a_loud_error(
    monkeypatch, tmp_path, slip, intended
):
    registry, received = _node_registry(monkeypatch)
    value = _edit_value(intended, tmp_path)
    other = [{"search": "x"}] if intended == "note_edits" else f"other-{intended}"
    result = _run(
        dispatch_operation(
            registry, "edit", {"node_handle": "N", intended: value, slip: other}
        )
    )
    assert result["error"]["code"] == "forbidden_parameter"
    assert "different values" in result["error"]["message"]
    assert repr(slip) in result["error"]["message"]
    assert repr(intended) in result["error"]["message"]
    assert received == []
