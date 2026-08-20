"""Regression locks for rendering Anchor Docks from the Anchors popup.

The popup is UI chrome only: anchor discovery stays server-authoritative, and
Render must enter the existing raw-root RenderProjectionSpec/apply pipeline.
"""

from pathlib import Path


CLIENT = (
    Path(__file__).resolve().parents[1]
    / "workflowy-glimpse-cache"
    / "glimpse-cache-client.js"
)


def _source() -> str:
    return CLIENT.read_text(encoding="utf-8")


def _function_block(source: str, name: str, next_name: str) -> str:
    start = source.index(f"function {name}(")
    end = source.index(f"function {next_name}(", start)
    return source[start:end]


def test_anchor_render_delegates_to_shared_raw_root_apply_pipeline() -> None:
    source = _source()
    block = _function_block(
        source, "_renderAnchorFromPopup", "_makeAnchorRenderButton"
    )

    assert "closeAnchorListPopup();" in block
    assert "applySliceGroupIntoDock(null, {" in block
    assert "rootUuid: uid" in block
    assert "sortBy: 'none'" in block
    assert "renderTimeoutMs: CACHE_RENDER_LONG_TIMEOUT_MS" in block
    assert "const generation = ++dockedRenderGeneration;" in block
    assert "renderGeneration: generation" in block
    assert "requestSliceModalRender" not in block


def test_anchor_and_slice_descend_preferences_are_strictly_decoupled() -> None:
    source = _source()
    render_block = _function_block(
        source, "_renderAnchorFromPopup", "_makeAnchorRenderButton"
    )
    popup_block = _function_block(
        source, "showAnchorListPopup", "openAnchorListPopupFromServer"
    )

    assert "const ANCHOR_POPUP_OPTS_KEY = 'glimpse_anchor_popup_options';" in source
    assert "const SLICE_APPLY_OPTS_KEY = 'glimpse_slice_apply_options';" in source
    assert "const applyOpts = _readAnchorPopupOptions();" in render_block
    assert (
        "applyOpts.descendThroughDocks ? 'all' : 'stop_at_child_anchors'"
        in render_block
    )
    assert "_readSliceApplyOptions" not in render_block
    assert "_readAnchorPopupOptions().descendThroughDocks" in popup_block
    assert "_saveAnchorPopupOptions({ descendThroughDocks });" in popup_block
    assert "_saveSliceApplyOptions" not in popup_block
    assert "Descend child Docks: ON" in popup_block


def test_one_time_migration_repairs_the_contaminated_slice_preference() -> None:
    source = _source()
    start = source.index("// ONE-TIME repair for the just-shipped coupling bug")
    end = source.index("// Published handle consumed", start)
    migration = source[start:end]

    assert "localStorage.getItem(ANCHOR_POPUP_OPTS_KEY) == null" in migration
    assert "const contaminatedSliceOpts = _readSliceApplyOptions();" in migration
    assert "descendThroughDocks: !!contaminatedSliceOpts.descendThroughDocks" in migration
    assert "_saveSliceApplyOptions({ descendThroughDocks: true });" in migration


def test_anchors_button_is_peer_of_refresh_not_inside_slice_groups() -> None:
    source = _source()

    assert "refreshControlsRow.appendChild(refreshBtn);" in source
    assert "refreshControlsRow.appendChild(anchorsHeaderBtn);" in source
    assert "container.appendChild(refreshControlsRow);" in source
    assert "groupsHeaderBtns.appendChild(anchorsHeaderBtn);" not in source


def test_tree_and_flat_anchor_rows_both_have_render_button() -> None:
    source = _source()
    tree_block = _function_block(
        source, "_renderAnchorTreeInto", "_renderAnchorFlatInto"
    )
    flat_block = _function_block(
        source, "_renderAnchorFlatInto", "copyTextForAnchorPopup"
    )

    assert "_makeAnchorRenderButton(node.id)" in tree_block
    assert "_makeAnchorRenderButton(_uid)" in flat_block


def test_raw_root_success_toast_is_not_labeled_as_slice() -> None:
    source = _source()
    block = _function_block(source, "displaySliceInDock", "requestCompileSliceSearch")

    assert "_rs && _rs.kind === 'raw_root'" in block
    assert "? 'Rendered subtree'" in block
    assert "statusLead" in block
