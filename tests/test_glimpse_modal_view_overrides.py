"""Regression locks for the render_spec modal-view AGENT OVERRIDES (Dan +

audit session). The motivating capability: view a clicked modal row, then
re-call the SAME modal view in full/UUID + headings_only mode to harvest the
occurrence-exact UUIDs of exactly those nodes (to tag/edit). Plus the two
LOUD guards (sort / since override rejected when a row focus is present), the
standard `since` preconditions on the merged spec, and the JS<->Python
`kind`-preservation contract.

These exercise the pure, no-I/O seams:
  * RenderProjectionSpec.with_view_overrides  (normalized merge, kind-safe)
  * RenderProjectionSpec.from_render_spec_blob (kind_hint preservation)
  * _apply_modal_view_overrides_and_guard      (the ONE override+guard seam)
  * WorkFlowyClientNexus._prune_forest_to_focus_index_path (full-mode focus)
"""

from __future__ import annotations

from workflowy_mcp.cache_render_spec import RenderProjectionSpec


# ---------------------------------------------------------------------------
# with_view_overrides — tri-state, normalized, kind-preserving
# ---------------------------------------------------------------------------

def test_view_overrides_none_inherits_everything():
    """None on every knob leaves the spec byte-for-byte unchanged."""
    spec = RenderProjectionSpec.normalize_from_glimpse_args(
        group_id="g1", group_name="G1", root_uuid="root-1",
        headings_only=False, as_markdown=True, sort_by="created",
    )
    out = spec.with_view_overrides()
    assert out == spec  # frozen dataclass equality


def test_view_overrides_full_uuid_plus_headings_the_motivating_case():
    """as_markdown=False + headings_only=True override a markdown modal spec."""
    spec = RenderProjectionSpec.normalize_from_glimpse_args(
        group_id="g1", group_name="G1", root_uuid="root-1",
        as_markdown=True, headings_only=False,
    )
    out = spec.with_view_overrides(as_markdown=False, headings_only=True)
    assert out.as_markdown is False
    assert out.headings_only is True
    # scope identity untouched
    assert out.kind == spec.kind == "slice_override"
    assert out.group_id == "g1"
    assert out.root_uuid == "root-1"


def test_view_overrides_headings_false_forces_bodies_back_on():
    """Explicit False overrides a modal that was in headings-only mode."""
    spec = RenderProjectionSpec.normalize_from_glimpse_args(
        root_uuid="root-1", headings_only=True,
    )
    out = spec.with_view_overrides(headings_only=False)
    assert out.headings_only is False


def test_view_overrides_coerce_bad_values():
    """A bad sort_direction clamps to asc; a bad sort_by collapses to 'none'."""
    spec = RenderProjectionSpec.normalize_from_glimpse_args(root_uuid="root-1")
    out = spec.with_view_overrides(sort_by="sideways", sort_direction="DOWN")
    assert out.sort_by == "none"
    assert out.sort_direction == "asc"


def test_view_overrides_preserve_resolved_slice_kind():
    """A RESOLVED plain slice (group_id + resolved root_uuid, kind='slice')

    must NOT be re-derived to slice_override by the re-normalization.
    """
    # A plain slice whose root_uuid got resolved/filled for echo, but kind
    # stayed 'slice' (the resolved-spec case the with_overrides path creates).
    spec = RenderProjectionSpec(
        kind="slice", group_id="g1", group_name="G1", root_uuid="resolved-root",
    )
    assert spec.kind == "slice"
    out = spec.with_view_overrides(headings_only=True)
    # Re-normalization preserved the resolved kind via kind_hint.
    assert out.kind == "slice"
    assert out.headings_only is True


# ---------------------------------------------------------------------------
# from_render_spec_blob — kind_hint preservation (JS<->Python contract)
# ---------------------------------------------------------------------------

def test_blob_preserves_valid_slice_kind_over_presence_derivation():
    """A blob carrying kind='slice' with BOTH group_id and root_uuid stays

    'slice' (the JS<->Python asymmetry fix), NOT re-derived to slice_override.
    """
    blob = {
        "kind": "slice",
        "group_id": "g1",
        "group_name": "G1",
        "root_uuid": "resolved-root",  # present for echo/reuse
    }
    spec = RenderProjectionSpec.from_render_spec_blob(blob)
    assert spec.kind == "slice"


def test_blob_missing_kind_falls_back_to_presence_table():
    """No kind in the blob -> derive from the (group+root) truth table."""
    blob = {"group_id": "g1", "root_uuid": "root-1"}
    spec = RenderProjectionSpec.from_render_spec_blob(blob)
    assert spec.kind == "slice_override"


def test_blob_invalid_kind_falls_back_to_presence_table():
    """A garbage kind is ignored; presence derivation wins."""
    blob = {"kind": "nonsense", "root_uuid": "root-1"}
    spec = RenderProjectionSpec.from_render_spec_blob(blob)
    assert spec.kind == "raw_root"


# ---------------------------------------------------------------------------
# _apply_modal_view_overrides_and_guard — the ONE override+guard seam
# ---------------------------------------------------------------------------

def _import_guard():
    from workflowy_mcp.server import _apply_modal_view_overrides_and_guard
    return _apply_modal_view_overrides_and_guard


def _focused(spec: RenderProjectionSpec) -> RenderProjectionSpec:
    return spec.with_overrides(
        focus={"mode": "row", "uuid": "n-2", "ancestor_path": ["root-1"], "occurrence": 0}
    )


def test_guard_allows_full_headings_override_on_focused_row():
    """The motivating call: focused row + as_markdown=False + headings_only=True

    is ALLOWED (harvest the focused subtree's UUIDs).
    """
    guard = _import_guard()
    spec = _focused(RenderProjectionSpec.normalize_from_glimpse_args(root_uuid="root-1"))
    out, err = guard(
        spec, as_markdown=False, headings_only=True,
        sort_by=None, sort_direction=None, since=None,
    )
    assert err is None
    assert out.as_markdown is False
    assert out.headings_only is True
    assert out.focus and out.focus["uuid"] == "n-2"


def test_guard_rejects_sort_override_with_focus():
    guard = _import_guard()
    spec = _focused(RenderProjectionSpec.normalize_from_glimpse_args(root_uuid="root-1"))
    out, err = guard(
        spec, as_markdown=None, headings_only=None,
        sort_by="created", sort_direction=None, since=None,
    )
    assert err is not None and err["success"] is False
    assert "FOCUSED" in err["error"]


def test_guard_rejects_since_override_with_focus():
    guard = _import_guard()
    spec = _focused(RenderProjectionSpec.normalize_from_glimpse_args(root_uuid="root-1"))
    out, err = guard(
        spec, as_markdown=None, headings_only=None,
        sort_by=None, sort_direction=None, since="last 10",
    )
    assert err is not None and err["success"] is False
    assert "`since`" in err["error"]


def test_guard_allows_sort_override_when_no_focus():
    guard = _import_guard()
    spec = RenderProjectionSpec.normalize_from_glimpse_args(root_uuid="root-1")
    out, err = guard(
        spec, as_markdown=None, headings_only=None,
        sort_by="created", sort_direction="desc", since=None,
    )
    assert err is None
    assert out.sort_by == "created"
    assert out.sort_direction == "desc"


def test_guard_window_since_requires_sort():
    """A window `since` override with no (inherited or overridden) sort fails."""
    guard = _import_guard()
    spec = RenderProjectionSpec.normalize_from_glimpse_args(root_uuid="root-1")
    out, err = guard(
        spec, as_markdown=None, headings_only=None,
        sort_by=None, sort_direction=None, since="1w",
    )
    assert err is not None and err["success"] is False


def test_guard_window_since_ok_with_overridden_sort():
    guard = _import_guard()
    spec = RenderProjectionSpec.normalize_from_glimpse_args(root_uuid="root-1")
    out, err = guard(
        spec, as_markdown=None, headings_only=None,
        sort_by="modified", sort_direction=None, since="1w",
    )
    assert err is None
    assert out.since == "1w"
    assert out.sort_by == "modified"


def test_guard_curated_requires_slice_scope():
    """since='curated' on a raw_root modal scope is rejected."""
    guard = _import_guard()
    spec = RenderProjectionSpec.normalize_from_glimpse_args(
        root_uuid="root-1", sort_by="created",
    )
    out, err = guard(
        spec, as_markdown=None, headings_only=None,
        sort_by=None, sort_direction=None, since="curated",
    )
    assert err is not None and err["success"] is False
    assert "curated" in err["error"]


def test_guard_item_count_since_needs_no_sort():
    """'last N' is orthogonal to sort and needs no sort_by."""
    guard = _import_guard()
    spec = RenderProjectionSpec.normalize_from_glimpse_args(root_uuid="root-1")
    out, err = guard(
        spec, as_markdown=None, headings_only=None,
        sort_by=None, sort_direction=None, since="last 5",
    )
    assert err is None
    assert out.since == "last 5"


# ---------------------------------------------------------------------------
# _prune_forest_to_focus_index_path — full-mode focus pruning
# ---------------------------------------------------------------------------

def _client_cls():
    from workflowy_mcp.client.api_client_nexus import WorkFlowyClientNexus
    return WorkFlowyClientNexus


def _sample_forest():
    # root
    #   A (note "a")
    #     A1 (note "a1")
    #     A2 (note "a2")
    #   B (note "b")
    return [
        {
            "id": "root", "name": "root", "note": "R",
            "children": [
                {
                    "id": "A", "name": "A", "note": "a",
                    "children": [
                        {"id": "A1", "name": "A1", "note": "a1", "children": []},
                        {"id": "A2", "name": "A2", "note": "a2", "children": []},
                    ],
                },
                {"id": "B", "name": "B", "note": "b", "children": []},
            ],
        }
    ]


def _uuids(forest):
    out = []

    def walk(n):
        out.append(n.get("id"))
        for c in n.get("children") or []:
            walk(c)

    for r in forest:
        walk(r)
    return out


def test_prune_focus_none_returns_forest_unchanged():
    cls = _client_cls()
    forest = _sample_forest()
    assert cls._prune_forest_to_focus_index_path(forest, None) is forest


def test_prune_focus_on_A_keeps_A_subtree_breadcrumb_only_above():
    """Focus index_path -> node A (root's child 0). Expect root breadcrumb

    (note dropped, only on-path child kept) + A with its full subtree.
    """
    cls = _client_cls()
    forest = _sample_forest()
    # index_path: top-level 0 (root) -> child 0 (A)
    pruned = cls._prune_forest_to_focus_index_path(forest, [0, 0])
    ids = _uuids(pruned)
    # root (breadcrumb) + A + A1 + A2 ; B is pruned (off-path sibling)
    assert ids == ["root", "A", "A1", "A2"]
    # root note dropped (heading-only breadcrumb)
    assert pruned[0]["note"] == ""
    # A kept whole (note + children intact)
    a = pruned[0]["children"][0]
    assert a["id"] == "A" and a["note"] == "a"
    assert [c["id"] for c in a["children"]] == ["A1", "A2"]


def test_prune_focus_on_A2_leaf():
    """Focus a leaf: root+A breadcrumb (notes dropped), A2 kept."""
    cls = _client_cls()
    forest = _sample_forest()
    # root(0) -> A(0) -> A2(1)
    pruned = cls._prune_forest_to_focus_index_path(forest, [0, 0, 1])
    ids = _uuids(pruned)
    assert ids == ["root", "A", "A2"]
    assert pruned[0]["note"] == ""            # root breadcrumb
    assert pruned[0]["children"][0]["note"] == ""  # A breadcrumb
    a2 = pruned[0]["children"][0]["children"][0]
    assert a2["id"] == "A2" and a2["note"] == "a2"


def test_prune_does_not_mutate_input():
    cls = _client_cls()
    forest = _sample_forest()
    before = _uuids(forest)
    cls._prune_forest_to_focus_index_path(forest, [0, 0])
    assert _uuids(forest) == before
    # original root note intact (we only dropped it on the shadow copy)
    assert forest[0]["note"] == "R"
