"""N01 allocation/semantic evidence; baseline oracle is a frozen git blob."""
from __future__ import annotations

import copy
import hashlib

import pytest

import n01_reference as reference
from n01_copy_fixture import canonical_bytes, effect_tail
from workflowy_mcp.coherence.effects import (
    ApplicationMode, SemanticEffect, apply_semantic_effects,
)


@pytest.mark.parametrize("which", ["EFFECTS", "TRANSITION_EFFECTS"])
def test_reference_literal_is_the_recorded_git_blob(which):
    source = getattr(reference, f"{which}_SOURCE").encode("utf-8")
    actual = hashlib.sha1(f"blob {len(source)}\0".encode() + source).hexdigest()
    assert actual == getattr(reference, f"{which}_BLOB")


def _outcome(reducer, model, mode, payload, effects):
    diagnostics = []
    converted = [model(effect.effect_type, effect.payload) for effect in effects]
    try:
        result = reducer(payload, converted, mode=mode, diagnostics=diagnostics)
    except Exception as exc:
        return ("error", type(exc).__name__, str(exc), vars(exc), diagnostics)
    return ("success", result, diagnostics)


def _cases():
    a = {"id": "a", "parent_id": "p", "priority": 100, "name": "before",
         "data": {"nested": [None, {"deep": [1, 2]}]}, "future": {"x": [3]}}
    b = {"id": "b", "parent_id": "p", "priority": 200, "note": None}
    base = {"nodes": [a, b], "metadata": {"nested": [None, {"a": "📌"}]}}
    field = SemanticEffect.node_fields
    order = SemanticEffect.child_order
    create = SemanticEffect.node_create
    delete = SemanticEffect.tombstone
    parent = SemanticEffect.node_parentage
    return [
        (base, [field("a", ["name", "data"], {"name": "after <x>", "data": {"a": [1]}})]),
        (base, [parent("a", None)]),
        (base, [delete(["a", "absent"])]),
        (base, [create({"id": "c", "name": "new", "data": {"nested": [None]}})]),
        (base, [create({"id": "a", "name": "replace"})]),
        (base, [field("absent", ["note"], {"note": None})]),
        (base, [order("p", ["b", "a"])]),
        (base, [order("p", ["a", "b"], priority_by_id={"a": 10, "b": 20})]),
        (base, [order("p", ["a", "b"], priority_by_id={"a": 20, "b": 10})]),
        (base, [order("p", ["a", "missing"])]),
        (base, [field("a", ["name"], {"name": "owned"}), order(
            "p", ["a", "b"], canonical_records={"a": {"id": "a", "name": "owned"}})]),
        (base, [create({"id": "c", "name": "new"}), order(
            "p", ["b", "a", "c"], canonical_records={"c": {"id": "c", "name": "new"}})]),
        (base, [field("a", ["name"], {"name": "x"}),
                field("a", ["name"], {"name": "y"})]),
        (base, [field("a", ["note"], {"note": "earlier"}), delete(["a"])]),
        ({"nodes": [{"id": "a", "name": "first"}, {"id": "a", "name": "last"}]},
         [field("a", ["note"], {"note": "last only"})]),
        ({"nodes": [{"id": "a"}, {"id": "a"}, {"id": "b"}]}, [delete(["a"])]),
        ({"nodes": [{"name": "idless", "parent_id": "p"}, b]}, [order("p", ["b"])]),
        ({"nodes": [{"id": 1, "parent_id": "p"}, {"id": "1", "parent_id": "p"}]},
         [field("1", ["name"], {"name": "string lookup"})]),
        ({"nodes": [{"id": True}, {"id": 1}, {"id": 1.0}]}, [delete(["1"])]),
        ({"nodes": [{"id": "a", "parent_id": ["not", "hashable"]}, b]},
         [order("p", ["b"])]),
    ]


@pytest.mark.parametrize("case", range(20))
@pytest.mark.parametrize("mode", list(ApplicationMode))
def test_baseline_differential_matrix(case, mode):
    payload, effects = _cases()[case]
    before = canonical_bytes(payload)
    old = _outcome(reference.apply_semantic_effects, reference.SemanticEffect,
                   reference.ApplicationMode(mode.value), copy.deepcopy(payload), effects)
    new = _outcome(apply_semantic_effects, SemanticEffect, mode, payload, effects)
    assert canonical_bytes(new) == canonical_bytes(old)
    assert canonical_bytes(payload) == before


def test_tail_recipe_has_the_prescribed_five_record_pattern():
    tail = effect_tail()
    assert len(tail) == 500
    assert [effects[0].effect_type for effects in tail[:5]] == [
        "node_fields", "node_parentage", "child_order", "node_create", "tombstone"]
    for cycle in range(100):
        created = tail[cycle * 5 + 3][0].payload["node"]["id"]
        assert tail[cycle * 5 + 4][0].payload["node_ids"] == [created]
    assert len(tail[2][0].payload["ordered_child_ids"]) == 111
