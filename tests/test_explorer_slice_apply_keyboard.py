"""Regression locks for the UUID Explorer slice-group Apply dialog wiring.

After exhaustive live debugging, Dan's physical number-row ``2`` produced no
capturable KeyboardEvent in the Workflowy page even at the installed index-0
MAIN/document_start listener (while Escape/Alt did arrive). The dialog therefore
uses reliably delivered A/B shortcuts. Native title tooltips remain forbidden;
explicit click-only ``?`` controls own help.
"""

import json
from pathlib import Path


EXTENSION = Path(__file__).resolve().parents[1] / "workflowy-glimpse-cache"
CLIENT = EXTENSION / "glimpse-cache-client.js"
EARLY_MAIN = EXTENSION / "early-keyboard-main.js"
MANIFEST = EXTENSION / "manifest.json"


def _source() -> str:
    return CLIENT.read_text(encoding="utf-8")


def test_slice_apply_has_no_native_title_tooltips() -> None:
    source = _source()
    dialog_start = source.index("function openSliceApplyDialog(")
    dialog_end = source.index("function appendSliceGroupExpanderHeader(", dialog_start)
    dialog = source[dialog_start:dialog_end]
    row_start = source.index("const applyGroupBtn = document.createElement('button')")
    row_end = source.index("tdApply.appendChild(applyGroupBtn)", row_start)
    apply_button = source[row_start:row_end]

    assert ".title =" not in dialog
    assert ".title =" not in apply_button
    assert "addQuestionHelp" in dialog
    assert "helpBtn.textContent = '?'" in dialog
    assert "data-slice-apply-help-note" in dialog


def test_extension_versions_make_reload_provable() -> None:
    source = _source()
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))

    assert "const GLIMPSE_VERSION = '3.50.2';" in source
    assert manifest["version"] == "3.34.2"


def test_authoritative_ingress_runs_main_world_at_document_start() -> None:
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    early_entry = next(
        item
        for item in manifest["content_scripts"]
        if "early-keyboard-main.js" in item.get("js", [])
    )
    early = EARLY_MAIN.read_text(encoding="utf-8")
    source = _source()

    assert early_entry["run_at"] == "document_start"
    assert early_entry["world"] == "MAIN"
    assert "window.addEventListener('keydown', handleEarlySliceApplyKey, true)" in early
    assert "window.addEventListener('keyup', handleEarlySliceApplyKey, true)" in early
    assert "getElementById(POPUP_ID)" in early
    assert "event.stopImmediatePropagation()" in early
    assert "event.code === 'KeyA'" in early
    assert "event.code === 'KeyB'" in early
    assert "key !== 'A' && key !== 'B'" in early
    assert "window.dispatchEvent(new CustomEvent(EVENT_NAME" in early
    assert "window.addEventListener('__glimpse_slice_apply_key__'" in source
    assert "sliceApplyDialogState.executeKey(detail.key" in source


def test_slice_apply_letters_keep_central_keydown_fallback() -> None:
    source = _source()
    dispatcher = source.index("id=f12-popup@keydown-dispatch")
    branch = source.index("if (sliceApplyDialogState)", dispatcher)
    dialog = source.index("function openSliceApplyDialog(")

    assert dispatcher < branch < dialog
    assert "sliceApplyDialogState.executeKey(event.key, 'keydown')" in source[branch:dialog]
    assert "event.stopImmediatePropagation" in source[branch:dialog]
    assert "_sliceApplyEscHandler" not in source
    assert "document.addEventListener('keydown', _sliceApply" not in source


def test_slice_apply_keeps_central_keyup_fallback() -> None:
    """Keep the existing raw-event twin as defense-in-depth and for legacy
    Electron; authoritative Chrome ingress is MAIN/document_start."""
    source = _source()
    keyup_start = source.index("document.addEventListener('keyup', (event) => {")
    keyup_slice_branch = source.index(
        "sliceApplyDialogState.executeKey(event.key, 'keyup')", keyup_start
    )
    keyup_f12_branch = source.index("if (f12PopupState)", keyup_start)
    keyup_hotkeys = source.index(
        "matchesHotkey(event, hotkeyConfig.uuid_copy_verbose)", keyup_start
    )

    assert keyup_start < keyup_slice_branch < keyup_f12_branch < keyup_hotkeys


def test_slice_apply_dialog_takes_focus_on_open() -> None:
    """Modal focus is load-bearing: with focus left in a Workflowy
    contenteditable, a starved keydown could TYPE A/B into the user's node
    while another ingress fired the action."""
    source = _source()
    dialog = source[source.index("function openSliceApplyDialog(") :]
    dialog = dialog[: dialog.index("function appendSliceGroupExpanderHeader(")]

    assert "pop.tabIndex = -1;" in dialog
    assert "pop.focus()" in dialog


def test_slice_apply_publishes_a_b_escape_and_closes_state() -> None:
    source = _source()
    dialog = source[source.index("function openSliceApplyDialog(") :]

    assert "{ key: 'A', label: 'Apply'" in dialog
    assert "{ key: 'B', label: 'Apply + make this tab default'" in dialog
    assert "sliceApplyDialogState = {" in dialog
    assert "if (normalizedKey === 'Escape')" in dialog
    assert "key.toUpperCase()" in dialog
    assert "hit.run();" in dialog
    assert "sliceApplyDialogState = null;" in source


def test_copy_closes_and_minimizes_at_intent_time() -> None:
    source = _source()
    start = source.index("copyBtn.addEventListener('click'")
    end = source.index("copyRow.appendChild(copyBtn)", start)
    handler = source[start:end]

    assert handler.index("closeSliceApplyDialog();") < handler.index(
        "_copySliceGroupSearchString(gid, flashCopy);"
    )
    assert handler.index("_minimizeUuidNavigatorWidget();") < handler.index(
        "_copySliceGroupSearchString(gid, flashCopy);"
    )


def test_slice_group_table_declares_its_three_real_cells() -> None:
    source = _source()
    assert "['Name', '', ''].forEach((label, idx)" in source
    assert source.count("colSpan = 3;") >= 3
    assert "const tdPrefixes = document.createElement('td')" not in source
    assert "const tdRoot = document.createElement('td')" not in source
