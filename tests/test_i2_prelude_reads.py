"""I2 O1 named map-copy preludes, isolated from unfinished policy/M20 walks."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from carried_index_harness import Meter, TARGET_ROOT, account_rows, make_view
from test_cache_metrics import pinned
from test_carried_index import isolated_registry
from test_i2_scoped_reads import assert_scoped
from workflowy_mcp import cache_index as ci, f8_slice_policy as f8, server
from workflowy_mcp.cache_render_spec import RenderProjectionSpec
from workflowy_mcp.client import api_client_nexus as nexus


@pytest.mark.parametrize("origin", ["blob", "modal", "push", "scoped-raw", "scoped-slice"])
@pytest.mark.parametrize("plant", [False, True])
def test_i2_o1_preludes_borrow_the_exact_map_and_reject_old_copy(
    monkeypatch, isolated_registry, origin, plant,
):
    """Actual prelude control flow; changed-body copies hit source counters.

    Scope consumers are doubles so M20 and the separately owned C2 policy
    walkers do not conceal the map-copy witness. Wire parity has its own rig.
    """
    meter = Meter()
    with meter.active(monkeypatch):
        v = make_view(account_rows(80))
        ci.index_facts(v, "identity")
        client = object.__new__(nexus.WorkFlowyClientNexus)
        client._get_nodes_export_cache_nodes = lambda: v.nodes_export["nodes"]
        monkeypatch.setattr(server, "get_client", lambda: client)
        monkeypatch.setattr(server, "_rate_limiter", None)
        monkeypatch.setattr(server, "get_ws_connection_with_grace_wait", AsyncMock(return_value=(object(), object())))
        monkeypatch.setattr(server, "_anchor_dock_root_guard", AsyncMock(return_value=None))
        spec = RenderProjectionSpec(kind="raw_root", root_uuid=TARGET_ROOT)
        blob = spec.to_render_spec_blob()
        observations = []

        def capture(nodes):
            observations.append((nodes is v.nodes_by_id, meter.phase_counts("prelude")))

        def grace(given, nodes):
            capture(nodes)
            return given

        def resolve(candidate, nodes, **kwargs):
            capture(nodes)
            return {"success": True, "resolved_uuid": TARGET_ROOT, "nodes_by_id": nodes,
                    "input_kind": "exact_uuid"}

        def raw_tree(nodes, *a, **kw):
            capture(nodes)
            return {"id": TARGET_ROOT, "name": "Target", "children": []}

        def slice_tree(nodes, *a, **kw):
            return raw_tree(nodes), {}, {}

        async def request(_self, action, **kwargs):
            if action == "get_current_modal_render_spec":
                return {"success": True, "render_spec": blob}
            return {"success": True, "rendering": True}

        monkeypatch.setattr(nexus.WorkFlowyClientNexus, "_ws_request_response", request)
        monkeypatch.setattr(server, "_grace_resolve_spec_uuids", grace)
        monkeypatch.setattr(nexus, "resolve_uuid_or_anchor_point_handle", resolve)
        monkeypatch.setattr(f8, "build_slice_subtree_from_cache", raw_tree)
        monkeypatch.setattr(server, "build_slice_subtree_from_cache", raw_tree)
        monkeypatch.setattr(f8, "build_stage1_base_tree", slice_tree)
        monkeypatch.setattr(server, "_glimpse_dispatch_spec", AsyncMock(return_value={
            "success": True, "preview_markdown": "fixture", "render_scope": {},
        }))
        monkeypatch.setattr(server, "_read_slice_group_config_nested", AsyncMock(return_value=({
            "expand_groups": [{"id": "grp-fixture", "name": "Fixture", "root_uuid": TARGET_ROOT,
                               "prefixes": ["fixture"]}],
            "active_group": "grp-fixture",
        }, None)))

        async def invoke():
            if plant:
                # The old per-call construction is planted in the caller,
                # not in a preferred kernel the meter knows about.
                dict(v.nodes_by_id.items())
            if origin == "blob":
                return await server._glimpse_run_impl(render_spec=blob)
            if origin == "modal":
                return await server._glimpse_read_modal(output_file=None, target_tab=None)
            if origin == "push":
                return await server._glimpse_push_slice_to_modal(
                    root_uuid=TARGET_ROOT, sort_by=None, sort_direction="asc", target_tab=None,
                )
            base = blob if origin == "scoped-raw" else RenderProjectionSpec(
                kind="slice", root_uuid=TARGET_ROOT, group_id="grp-fixture"
            ).to_render_spec_blob()
            return await server._project_slice_base_tree_for_scoped_lightning(
                base_render_spec=base, endpoint_id="fixture-tab",
            )

        with pinned(v), meter.phase("prelude"):
            answer = asyncio.run(invoke())
        assert answer and observations, (origin, answer)
        assert all(proven for proven, _counts in observations)
        for _proven, counts in observations:
            if plant:
                with pytest.raises(AssertionError):
                    assert_scoped(counts)
            else:
                assert_scoped(counts)
