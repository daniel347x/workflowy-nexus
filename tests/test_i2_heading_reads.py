"""I2 M02 -- the Stage-2 render's heading facts are scoped to its own display.

What is witnessed here
----------------------
``render_stage2_filter_sort`` hands the materializer's policy and the composer
three once-per-render maps: direct-child counts (``▸N``), the four-field
``▸/desc/self/tree`` cells, and the 8-hex collision index. Before I2 those were
built over the WHOLE pinned cache map -- an account-shaped build and (for the
counts) an owned account-sized copy, inside a single call that only ever
displays a few hundred headings. I2 M02 replaces them with the same three
authorities asked about exactly the ids the finished forest displays.

So the claim is structural, and each cell below names its own half:

* **flat**: the render's own work does not grow when the unrelated account
  doubles (30k -> 60k) -- same-view and after-write. Source-container counters
  (``Meter``), so the number is measured on the published payload, not
  self-reported.
* **identical**: for every displayed heading the fields are byte-identical to
  the pre-I2 account-shaped build -- the oracle is the OLD calls themselves,
  injected through the same helper names the consumer imports, so the rendered
  payload (markdown, ``preview_tree``, rows, key order) must match exactly.
* **placed**: the requested ids are collected from the FINAL forest, i.e.
  after sort/since/cap, and always the canonical ROW scope of the whole
  forest -- not the focused body -- because the top-half rows and the
  materializer read the same maps.
* **sensitive**: a planted account copy inside this actual consumer turns the
  structural assertion RED, so a silent regression cannot pass as green.

What is NOT witnessed here
--------------------------
The async FRONT that makes a cold view cheap (``pinned_view(map)`` then
``await index_facts_async(view, "sizes" | "identity")``) lives on the async
callers of this tail -- ``_glimpse_root_uuid_from_cache``,
``_lightning_rod_render_symbols``, ``_lightning_rod_from_cache`` and
``_glimpse_slice_group_from_cache`` -- because this function is synchronous on
the event loop and is called synchronously by fourteen existing test modules.
These cells therefore warm the heavy families first (the front's effect) and
then witness that the synchronous consumer itself builds and copies nothing.
"""
from __future__ import annotations

import json
import asyncio
import threading
from types import SimpleNamespace

import pytest

from carried_index_harness import (
    Meter,
    TARGET_ROOT,
    UUID_A,
    UUID_B,
    account_rows,
    make_view,
    successor,
)
from coherence_harness import make_boundary_capable
from test_cache_metrics import pinned, reset_carried_facts
from test_carried_index import isolated_registry, view
from workflowy_mcp import cache_index as ci
from workflowy_mcp import dock_peek_metrics as dock
from workflowy_mcp import node_child_counts
from workflowy_mcp import server
from workflowy_mcp.cache_render_spec import RenderProjectionSpec
from workflowy_mcp.client import api_client_nexus as nexus
from workflowy_mcp.client.api_client_nexus import WorkFlowyClientNexus
from workflowy_mcp.glimpse_since_policy import cap_forest_to_first_node_count

SPEC = RenderProjectionSpec(
    kind="raw_root",
    root_uuid=TARGET_ROOT,
    as_markdown=True,
    headings_only=True,
)


def projected_root():
    """The render's own small forest root, inside a much larger account.

    ``TARGET_ROOT`` has THREE source children; the projection below shows two
    of them (``target-c`` is filtered out), which is exactly why ``▸3`` must
    come from the source facts and never from the visible child list.
    """
    return {
        "id": TARGET_ROOT,
        "name": "Requested subtree #wfy-ns",
        "note": "ROOT BODY",
        "children": [
            {
                "id": "target-a",
                "name": "[ap:TGA] Target A",
                "note": "ALPHA BODY",
                "children": [],
            },
            {
                "id": "target-b",
                "name": "Target B",
                "note": "BETA BODY",
                "children": [
                    {"id": UUID_A, "name": "[ap:ABC] A", "children": []},
                    {"id": UUID_B, "name": "[ap:ABC] B", "children": []},
                ],
            },
        ],
    }


def projected_forest():
    return [projected_root()]


def forest_ids(forest):
    """Document-order ids of a forest, the same rule the consumer applies."""
    ids, seen, pending = [], set(), [
        node for node in reversed(forest) if isinstance(node, dict)
    ]
    while pending:
        node = pending.pop()
        node_id = str(node.get("id") or node.get("uuid") or "")
        if node_id and node_id not in seen:
            seen.add(node_id)
            ids.append(node_id)
        children = node.get("children")
        if isinstance(children, list):
            pending.extend(
                child for child in reversed(children) if isinstance(child, dict)
            )
    return ids


DISPLAY_IDS = (
    TARGET_ROOT,
    "target-a",
    "target-b",
    UUID_A,
    UUID_B,
)


def setup_client(monkeypatch):
    """A boundary-capable client double: the tail only needs its pure methods."""
    client = make_boundary_capable(object.__new__(WorkFlowyClientNexus), nodes=[])
    monkeypatch.setattr(server, "get_client", lambda: client)
    monkeypatch.setattr(server, "_rate_limiter", None)
    return client


def warm(view):
    """The async FRONT's effect: the heavy families are installed off this call."""
    for family in ("sizes", "identity", "counts"):
        ci.index_facts(view, family)


def render(client, spec, forest, cache_by_id, **kwargs):
    data = server.render_stage2_filter_sort(
        spec=spec,
        final_subtree=forest,
        cache_by_id=cache_by_id,
        cache_view=ci.pinned_view(cache_by_id),
        source_meta={},
        **kwargs,
    )
    return data.payload


def assert_scoped(counts):
    assert counts["row_iter"] == counts["map_iter"] == counts["account_copies"] == 0, counts
    assert counts["encodes"] == counts["sorts"] == counts["sorted_ids"] == 0, counts


# ---------------------------------------------------------------------------
# flat: the render pays for its own scope, not for the account
# ---------------------------------------------------------------------------
def test_i2_m02_heading_facts_flat_across_account_doubling(monkeypatch, isolated_registry):
    shapes = []
    for size in (30_000, 60_000):
        reset_carried_facts()
        meter = Meter()
        with monkeypatch.context() as mp, meter.active(mp):
            client = setup_client(mp)
            base = make_view(account_rows(size))
            warm(base)
            with pinned(base), meter.phase("same"):
                result = render(client, SPEC, projected_root(), base.nodes_by_id)
            # ▸3 is the SOURCE child count (the projection shows two) -- the
            # scoped count query still reads the whole source map's answer.
            assert "▸3" in result["preview_markdown"]
            assert "▸3 · desc:" in result["preview_markdown"]
            assert len(result["rows"]) == len(DISPLAY_IDS)

            after = successor(base, {"leaf-0000000": {"note": "unrelated growth 📊"}})
            warm(after)
            with pinned(after), meter.phase("after"):
                current = render(client, SPEC, projected_root(), after.nodes_by_id)
            assert current["preview_markdown"] == result["preview_markdown"]
            assert current["rows"] == result["rows"]

            same, carried = meter.phase_counts("same"), meter.phase_counts("after")
            assert_scoped(same)
            assert_scoped(carried)
            # One direct record fetch per displayed id: the render's own work is
            # proportional to the forest, never to the account it sits inside.
            assert same["map_lookup"] <= 4 * len(DISPLAY_IDS), same
            assert same["map_lookup"] < size
            shapes.append((same, carried, meter.phase_counts("patch")))
    assert shapes[0] == shapes[1]


def test_i2_m02_installed_heavy_facts_leave_the_sync_consumer_no_build(monkeypatch, isolated_registry):
    """The consumer's synchronous query is free once the front has installed."""
    meter = Meter()
    with meter.active(monkeypatch):
        client = setup_client(monkeypatch)
        base = make_view(account_rows(2_000))
        warm(base)
        before = ci.counters_snapshot()
        with pinned(base), meter.phase("render"):
            render(client, SPEC, projected_root(), base.nodes_by_id)
        after = ci.counters_snapshot()
        assert_scoped(meter.phase_counts("render"))
        assert after == before, "a synchronous scoped query must not build a family"


@pytest.mark.parametrize("focus", [None, {"mode": "row", "uuid": "absent"}])
def test_i2_m02_root_failure_precedes_presentation_early_returns(monkeypatch, isolated_registry, focus):
    """Selecting no later headings must not hide the original root error."""
    client = setup_client(monkeypatch)
    base = view([{"id": TARGET_ROOT, "parent_id": TARGET_ROOT, "name": "Cycle"}])
    warm(base)  # unresolved cells install; only the scoped read raises
    spec = SPEC.with_overrides(focus=focus)
    with pinned(base), pytest.raises(ValueError, match="Cycle in Dock peek source topology"):
        render(client, spec, {"id": TARGET_ROOT, "name": "Cycle", "children": []}, base.nodes_by_id)


@pytest.mark.parametrize("origin", ["raw", "tags"])
def test_i2_m02_async_origins_install_heavy_facts_before_sync_tail(monkeypatch, isolated_registry, origin):
    """Actual render origins await carries; the synchronous tail only hits."""
    meter = Meter()
    with meter.active(monkeypatch):
        source = account_rows(80)
        source[2] = {**source[2], "name": "[ap:TGA] Target A #fixture"}
        base = make_view(source)
        warm(base)
        after = successor(base, {f"leaf-{i:07d}": {"name": f"[ap:NEW{i}] Changed"} for i in range(80)})
        loop_thread = threading.get_ident()
        client = SimpleNamespace(_get_nodes_export_cache_nodes=lambda: after.nodes_export["nodes"])
        monkeypatch.setattr(server, "get_client", lambda: client)
        seen = []

        async def async_tail(**kwargs):
            assert kwargs["cache_by_id"] is after.nodes_by_id
            for name in ("sizes", "counts", ci.TOPOLOGY, "identity"):
                assert ci.installed_facts(after, name) is not None
            seen.append(kwargs)
            return {"success": True, "preview_markdown": "fixture"}

        monkeypatch.setattr(server, "_render_stage2_read", async_tail)

        async def scenario():
            with pinned(after):
                if origin == "raw":
                    return await server._glimpse_root_uuid_from_cache(
                        root_uuid=TARGET_ROOT, headings_only=True, as_markdown=True,
                        output_file=None, sort_by=None, sort_direction="asc",
                    )
                return await server._lightning_rod_from_cache(
                    mode="render_tags", root_uuid=TARGET_ROOT, tags=["fixture"], headings_only=True
                )

        answer = asyncio.run(scenario())
        assert answer["success"] and len(seen) == 1
        for family in (ci.TOPOLOGY, "counts", "identity"):
            assert loop_thread not in meter.patch_threads[family]
            assert ci.counters_snapshot()[family]["fresh_builds"] == 1


# ---------------------------------------------------------------------------
# identical: the pre-I2 account-shaped build is the oracle
# ---------------------------------------------------------------------------
def _old_shape_facts(monkeypatch, base):
    """Serve the EXACT pre-I2 account-wide maps through the consumer's imports."""
    old_counts = node_child_counts.build_direct_child_counts(base.nodes_by_id)
    with pinned(base):
        real_metrics = dock.build_render_source_metrics
        real_collisions = nexus.build_uuid_prefix_collisions
        old_metrics = real_metrics(base.nodes_by_id, [TARGET_ROOT])
        old_collisions = real_collisions(base.nodes_by_id)
    monkeypatch.setattr(
        node_child_counts, "direct_child_count",
        lambda nodes, uid, **kwargs: old_counts.get(uid),
    )
    monkeypatch.setattr(
        dock, "build_render_source_metrics",
        lambda nodes, roots, node_ids=None, **kwargs: real_metrics(nodes, roots),
    )
    monkeypatch.setattr(
        nexus, "build_uuid_prefix_collisions",
        lambda ids, for_ids=None, **kwargs: real_collisions(ids),
    )
    return old_counts, old_metrics, old_collisions


@pytest.mark.parametrize("as_markdown,full_uuids", [(True, False), (False, False), (False, True)])
@pytest.mark.parametrize("focus", [
    None,
    {"mode": "row", "uuid": "target-a", "ancestor_path": [TARGET_ROOT], "occurrence": 0},
])
def test_i2_m02_scoped_facts_are_byte_identical_to_the_account_shaped_oracle(
    monkeypatch, isolated_registry, as_markdown, full_uuids, focus,
):
    client = setup_client(monkeypatch)
    base = make_view(account_rows(400))
    warm(base)
    spec = RenderProjectionSpec(
        kind="raw_root", root_uuid=TARGET_ROOT, as_markdown=as_markdown,
        headings_only=True, full_uuids=full_uuids, focus=focus,
    )
    with pinned(base):
        scoped = render(client, spec, projected_root(), base.nodes_by_id)
    _old_shape_facts(monkeypatch, base)
    with pinned(base):
        legacy = render(client, spec, projected_root(), base.nodes_by_id)
    assert list(scoped) == list(legacy), "payload fields and their order are unchanged"
    assert json.dumps(scoped, ensure_ascii=False) == json.dumps(legacy, ensure_ascii=False)
    assert [list(row) for row in scoped["rows"]] == [list(row) for row in legacy["rows"]]
    assert scoped["node_count"] == legacy["node_count"]
    assert scoped["depth"] == legacy["depth"]
    if as_markdown:
        assert "▸3 · desc:" in scoped["preview_markdown"]
    # A focused render still lists the WHOLE sorted scope's rows.
    assert len(scoped["rows"]) == len(DISPLAY_IDS)


def test_i2_m02_private_cache_map_keeps_pure_kernel_behaviour(monkeypatch, isolated_registry):
    """A caller-owned dict is not the pinned view; it keeps its kernel path."""
    client = setup_client(monkeypatch)
    base = make_view(account_rows(400))
    warm(base)
    private = dict(base.nodes_by_id)
    assert ci.pinned_view(private) is None
    with pinned(base):
        assert ci.pinned_view(base.nodes_by_id) is not None
        pinned_render = render(client, SPEC, projected_root(), base.nodes_by_id)
        private_render = render(client, SPEC, projected_root(), private)
    assert json.dumps(private_render, ensure_ascii=False) == json.dumps(
        pinned_render, ensure_ascii=False
    )


# ---------------------------------------------------------------------------
# placed: the ids follow the FINAL forest and the whole row scope
# ---------------------------------------------------------------------------
def test_i2_m02_requested_ids_are_the_final_forest_scope(monkeypatch, isolated_registry):
    client = setup_client(monkeypatch)
    base = make_view(account_rows(400))
    warm(base)
    seen = []
    real_materialize = client.materialize_from_document_forest

    def spy(*args, **kwargs):
        seen.append(kwargs)
        return real_materialize(*args, **kwargs)

    monkeypatch.setattr(server.WorkFlowyClient, "materialize_from_document_forest", spy)
    focus = {"mode": "row", "uuid": "target-a", "ancestor_path": [TARGET_ROOT], "occurrence": 0}
    spec = RenderProjectionSpec(
        kind="raw_root", root_uuid=TARGET_ROOT, as_markdown=True,
        headings_only=True, focus=focus,
    )
    with pinned(base):
        focused = render(client, spec, projected_root(), base.nodes_by_id)
    payload = seen[-1]
    # The body is one node; the maps still cover the canonical row scope.
    assert len(focused["rows"]) == len(DISPLAY_IDS)
    assert set(payload["direct_child_counts"]) == set(DISPLAY_IDS)
    assert set(payload["source_metrics"]) == set(DISPLAY_IDS)
    assert payload["uuid_prefix_collisions"] == {"abcdef01": [UUID_A, UUID_B]}

    # The cap runs BEFORE the facts, so the requested ids are the capped forest.
    capped, applied = cap_forest_to_first_node_count(projected_forest(), 2)
    assert applied is not None
    spec_capped = RenderProjectionSpec(
        kind="raw_root", root_uuid=TARGET_ROOT, as_markdown=True, headings_only=True,
    )
    with pinned(base):
        render(
            client, spec_capped, projected_root(), base.nodes_by_id,
            max_nodes=2, member_predicate=lambda node: True,
        )
    capped_payload = seen[-1]
    assert set(capped_payload["direct_child_counts"]) == set(forest_ids(capped))
    assert set(forest_ids(capped)) < set(DISPLAY_IDS)


# ---------------------------------------------------------------------------
# sensitive: a planted account copy inside this consumer must be RED
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("target", ["counts", "metrics", "collisions"])
def test_i2_m02_account_copy_mutant_makes_the_structural_cell_red(
    monkeypatch, isolated_registry, target,
):
    meter = Meter()
    with meter.active(monkeypatch):
        client = setup_client(monkeypatch)
        base = make_view(account_rows(80))
        warm(base)
        real_count = node_child_counts.direct_child_count
        real_metrics = dock.build_render_source_metrics
        real_collisions = nexus.build_uuid_prefix_collisions

        if target == "counts":
            def mutant(nodes, uid, **kwargs):
                dict(nodes.items())  # the defect M02 deletes: an owned account map
                return real_count(nodes, uid)
            monkeypatch.setattr(node_child_counts, "direct_child_count", mutant)
        elif target == "metrics":
            def mutant(nodes, roots, *, node_ids=None, **kwargs):
                dict(nodes.items())
                return real_metrics(nodes, roots, node_ids=node_ids, **kwargs)
            monkeypatch.setattr(dock, "build_render_source_metrics", mutant)
        else:
            def mutant(ids, *, for_ids=None, **kwargs):
                dict(ids.items())
                return real_collisions(ids, for_ids=for_ids, **kwargs)
            monkeypatch.setattr(nexus, "build_uuid_prefix_collisions", mutant)

        with pinned(base), meter.phase("mutant"):
            render(client, SPEC, projected_root(), base.nodes_by_id)
        with pytest.raises(AssertionError):
            assert_scoped(meter.phase_counts("mutant"))
