import pytest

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
