"""O1 / CF-189: three read-side builders go red, then green when restored.

I5_PLANTED_BUILDER=a|b|c exposes the ordinary invariant to that planted defect
without an expected-error wrapper, so the same cells produce red receipts.
No switch or plant is in production. In a normal run each cell also proves its
plant is detected and its restored control is clean. The scanner catches the
inline facts/map builders; the existing source-container meter catches a helper
receiving the pinned map (the scanner's documented per-function limitation).
"""
from __future__ import annotations

import asyncio
import json
import os

import pytest

from carried_index_harness import I2_ROOT, account_rows, i2_read_verb_rows, leaf_id, make_view, successor
from coherence_s03_fence_scanner import load_registry, scan_source
from test_carried_index_work import (
    _assert_i2_read_phase,
    _assert_pointer_only_diffs,
    _i2_read_environment,
    isolated_registry,  # noqa: F401 - shared fixture, never another harness
    meter,  # noqa: F401
)


INLINE_BUILDERS = {
    "a": (
        """
def ordinary_read(view):
    facts = index_facts(view, 'counts')
    return facts['target']
""",
        """
def ordinary_read(view):
    facts = index_facts(view, 'counts')
    rebuilt = {uid: facts[uid] for uid in facts}
    return rebuilt['target']
""",
    ),
    "b": (
        """
def ordinary_read():
    return _anchor_cache_by_id().get('target')
""",
        """
def ordinary_read():
    rebuilt = {uid: row for uid, row in _anchor_cache_by_id().items()}
    return rebuilt.get('target')
""",
    ),
}


def _construction_hits(source):
    return [v for v in scan_source("src/workflowy_mcp/cf189_reader.py", source, load_registry())
            if v.kind == "account_construction"]


@pytest.mark.parametrize("plant", ("a", "b"))
def test_cf189_inline_builder_fence(plant):
    clean, planted = INLINE_BUILDERS[plant]
    specimen = planted if os.environ.get("I5_PLANTED_BUILDER") == plant else clean
    assert _construction_hits(specimen) == [], "ordinary read constructed a whole-account answer"
    # Permanent sensitivity and restoration, even without a mutation run.
    assert _construction_hits(planted), f"CF-189({plant}) escaped the construction fence"
    assert _construction_hits(clean) == []


def _planted_helper(pinned_map):
    """An uninstrumented helper handed data only; no cache_index import."""
    return {uid: row for uid, row in pinned_map.items()}


def test_cf189_helper_builder_is_caught_at_the_source(monkeypatch, meter, isolated_registry):
    from workflowy_mcp import server
    from workflowy_mcp.coherence.operation_cache import cache_operation_boundary

    helper_source = """
def hidden_builder(pinned_map):
    return {uid: row for uid, row in pinned_map.items()}
def ordinary_read():
    account = _anchor_cache_by_id()
    return hidden_builder(account)
"""
    assert _construction_hits(helper_source) == [], "the scanner must state its actual per-function limit"

    current = [make_view(i2_read_verb_rows(80))]
    client = _i2_read_environment(monkeypatch, meter, current)

    async def read():
        async with cache_operation_boundary(client, "i5:cf189:point-header"):
            return await server._anchor_point_read_impl(I2_ROOT)

    expected = asyncio.run(read())  # seed, not measured read work
    meter.reset()
    with meter.phase("same"):
        assert asyncio.run(read()) == expected
    _assert_i2_read_phase(meter.phase_counts("same"))

    actual = server._anchor_point_read_impl

    async def with_hidden_builder(*args, **kwargs):
        copied = _planted_helper(server._anchor_cache_by_id())
        assert len(copied) == len(current[0].nodes_by_id)
        return await actual(*args, **kwargs)

    with monkeypatch.context() as plant:
        plant.setattr(server, "_anchor_point_read_impl", with_hidden_builder)
        meter.reset()
        with meter.phase("helper-plant"):
            assert asyncio.run(read()) == expected
        counts = meter.phase_counts("helper-plant")
        assert counts["map_iter"] == len(current[0].nodes_by_id)
        if os.environ.get("I5_PLANTED_BUILDER") == "c":
            # Unwrapped, exactly the read invariant the planted helper violates.
            _assert_i2_read_phase(counts)
        else:
            with pytest.raises(AssertionError):
                _assert_i2_read_phase(counts)

    meter.reset()
    with meter.phase("restored"):
        assert asyncio.run(read()) == expected
    _assert_i2_read_phase(meter.phase_counts("restored"))


def test_i5_titles_read_with_a_shallow_export_envelope_is_answer_sized(
    monkeypatch, meter, isolated_registry,
):
    """I5-N routing witness: a private outer envelope can retain pinned rows.

    No mocked exporter: the actual whole-export projection adds its metadata
    field to a shallow envelope when a warm/bootstrap payload lacks that field.
    This is still the operation's exact row list, and a one-title answer must
    not scan it. A red here is routed to the Conductor, never fixed by I5.
    """
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from workflowy_mcp import server

    current = [make_view(i2_read_verb_rows(80))]
    assert "_total_fetched_from_api" not in current[0].nodes_export
    _i2_read_environment(monkeypatch, meter, current)
    websocket = SimpleNamespace(send=AsyncMock())
    meter.reset()
    with meter.phase("one-title"):
        asyncio.run(server._handle_resolve_node_titles(
            {"request_id": "i5-title", "uuids": [I2_ROOT]}, websocket,
        ))
    reply = json.loads(websocket.send.await_args.args[0])
    assert reply["success"] and reply["titles"][I2_ROOT]["exists"], reply
    _assert_i2_read_phase(meter.phase_counts("one-title"))


def test_i5_paid_diff_witness_rejects_a_second_endpoint_walk(meter, isolated_registry):
    from workflowy_mcp import cache_index as ci

    before = make_view(account_rows(80))
    ci.index_facts(before, ci.TOPOLOGY)
    after = successor(before, {leaf_id(0): {"note": "one changed record"}})
    meter.reset()
    ci.index_facts(after, ci.TOPOLOGY)
    assert len(_assert_pointer_only_diffs(meter)) == 1
    # A cached request is free, not a second paid diff.
    ci.identity_order_diff(before, after)
    assert len(_assert_pointer_only_diffs(meter)) == 1
    entry = ci._entry(after)
    cached = dict(entry.diffs)
    try:
        entry.diffs.clear()  # test-only neutralization of endpoint sharing
        ci.identity_order_diff(before, after)
        with pytest.raises(AssertionError, match="diffed twice"):
            _assert_pointer_only_diffs(meter)
    finally:
        entry.diffs.update(cached)
