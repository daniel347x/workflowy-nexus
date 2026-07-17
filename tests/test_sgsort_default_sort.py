import asyncio

import pytest

import workflowy_mcp.server as server
from workflowy_mcp.cache_render_spec import RenderProjectionSpec
from workflowy_mcp.server import (
    _compose_render_scope_from_spec,
    _resolve_slice_group_effective_sort,
)


def test_sgsort_normalizer_preserves_none_only_for_slice_specs():
    assert (
        RenderProjectionSpec.normalize_from_glimpse_args(
            slice_group="grp-1", sort_by=None
        ).sort_by
        is None
    )
    assert (
        RenderProjectionSpec.normalize_from_glimpse_args(
            slice_group="grp-1", root_uuid="root", sort_by=None
        ).sort_by
        is None
    )
    assert (
        RenderProjectionSpec.normalize_from_glimpse_args(
            root_uuid="root", sort_by=None
        ).sort_by
        == "none"
    )
    assert (
        RenderProjectionSpec.normalize_from_glimpse_args(
            lightning={"mode": "render_search"}, root_uuid="root", sort_by=None
        ).sort_by
        == "none"
    )
    assert (
        RenderProjectionSpec.normalize_from_glimpse_args(
            slice_group="grp-1", sort_by="none"
        ).sort_by
        == "none"
    )


def test_sgsort_wire_round_trip_preserves_null_vs_none_string():
    inherit = RenderProjectionSpec.normalize_from_glimpse_args(
        slice_group="grp-1", sort_by=None
    )
    explicit_none = RenderProjectionSpec.normalize_from_glimpse_args(
        slice_group="grp-1", sort_by="none"
    )

    assert inherit.to_render_spec_blob()["sort_by"] is None
    assert explicit_none.to_render_spec_blob()["sort_by"] == "none"
    assert (
        RenderProjectionSpec.from_render_spec_blob(
            {"kind": "slice", "group_id": "grp-1", "sort_by": None}
        ).sort_by
        is None
    )
    assert (
        RenderProjectionSpec.from_render_spec_blob(
            {"kind": "slice", "group_id": "grp-1", "sort_by": "none"}
        ).sort_by
        == "none"
    )


def test_sgsort_resolve_helper_inherits_pair_and_preserves_explicit_none():
    chosen = {"default_sort_by": "created", "default_sort_direction": "desc"}

    assert _resolve_slice_group_effective_sort(None, "asc", chosen) == (
        "created",
        "desc",
    )
    assert _resolve_slice_group_effective_sort("none", "desc", chosen) == (
        "none",
        "asc",
    )
    assert _resolve_slice_group_effective_sort("modified", "desc", chosen) == (
        "modified",
        "desc",
    )


def test_sgsort_render_scope_guard_rejects_unresolved_slice_sort():
    unresolved = RenderProjectionSpec.normalize_from_glimpse_args(
        slice_group="grp-1", sort_by=None
    ).with_overrides(root_uuid="root")

    with pytest.raises(RuntimeError, match="Unresolved slice sort"):
        _compose_render_scope_from_spec(unresolved)

    raw = RenderProjectionSpec.normalize_from_glimpse_args(
        root_uuid="root", sort_by=None
    )
    scope = _compose_render_scope_from_spec(raw)
    assert scope["sort_by"] == "none"


def test_sgsort_push_path_preserves_explicit_none_vs_inherit(monkeypatch):
    class FakeClient:
        def __init__(self):
            self.payloads = []

        async def _ws_request_response(self, action, **kwargs):
            self.payloads.append(kwargs["payload"])
            return {"success": True}

    async def fake_resolve_slice_group_config(target_tab):
        return (
            [
                {
                    "id": "grp-1",
                    "name": "G",
                    "prefixes": ["x"],
                    "root_uuid": "root",
                    "default_sort_by": "created",
                    "default_sort_direction": "desc",
                }
            ],
            None,
            {},
            [],
            {},
        )

    async def fake_get_ws_connection_with_grace_wait(*args, **kwargs):
        return object(), object()

    fake_client = FakeClient()
    monkeypatch.setattr(server, "get_client", lambda: fake_client)
    monkeypatch.setattr(server, "_resolve_slice_group_config", fake_resolve_slice_group_config)
    monkeypatch.setattr(
        server,
        "get_ws_connection_with_grace_wait",
        fake_get_ws_connection_with_grace_wait,
    )

    async def run_push(sort_by):
        return await server._glimpse_push_slice_to_modal(
            slice_group="grp-1",
            root_uuid=None,
            sort_by=sort_by,
            sort_direction="asc",
            target_tab=None,
        )

    explicit = asyncio.run(run_push("none"))
    inherit = asyncio.run(run_push(None))

    assert explicit["success"] is True
    assert inherit["success"] is True
    assert fake_client.payloads[0]["render_spec"]["sort_by"] == "none"
    assert fake_client.payloads[1]["render_spec"]["sort_by"] is None

