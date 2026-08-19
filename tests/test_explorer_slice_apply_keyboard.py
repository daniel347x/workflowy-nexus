"""Regression locks for the UUID Explorer slice-group Apply dialog wiring.

A real-browser all-phase probe proved Workflowy's own earlier WINDOW listener
consumes printable 1/2 before any ``document_idle`` MAIN-world or console
listener can observe them. Therefore the authoritative invariant is cross-world:
``content-bridge.js`` captures at ``document_start`` and relays only {key, phase}
to the MAIN client's ``sliceApplyDialogState``. Late raw keydown/keyup branches
remain defense-in-depth fallbacks.
"""

import json
from pathlib import Path


EXTENSION = Path(__file__).resolve().parents[1] / "workflowy-glimpse-cache"
CLIENT = EXTENSION / "glimpse-cache-client.js"
BRIDGE = EXTENSION / "content-bridge.js"
MANIFEST = EXTENSION / "manifest.json"


def _source() -> str:
    return CLIENT.read_text(encoding="utf-8")


def _bridge_source() -> str:
    return BRIDGE.read_text(encoding="utf-8")


def test_authoritative_ingress_is_document_start_isolated_bridge() -> None:
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    bridge_entry = next(
        item
        for item in manifest["content_scripts"]
        if "content-bridge.js" in item.get("js", [])
    )
    bridge = _bridge_source()

    assert bridge_entry["run_at"] == "document_start"
    assert bridge_entry.get("world", "ISOLATED") != "MAIN"
    assert "function handleEarlySliceApplyKey(event)" in bridge
    assert "getElementById('glimpse-sliceapply-popup')" in bridge
    assert "window.addEventListener('keydown', handleEarlySliceApplyKey, true)" in bridge
    assert "window.addEventListener('keyup', handleEarlySliceApplyKey, true)" in bridge
    assert "direction: 'isolated-to-page'" in bridge
    assert "kind: 'slice_apply_key'" in bridge
    assert "event.stopImmediatePropagation()" in bridge


def test_main_sink_delegates_early_message_to_dialog_state() -> None:
    source = _source()
    sink = source.index("function handleEarlySliceApplyKeyMessage(message)")
    listener = source.index("window.addEventListener('message', (ev) => {", sink)
    dialog = source.index("function openSliceApplyDialog(")
    segment = source[sink:dialog]

    assert sink < listener < dialog
    assert "message.direction !== 'isolated-to-page'" in segment
    assert "message.kind !== 'slice_apply_key'" in segment
    assert "sliceApplyDialogState.executeKey(" in segment
    assert "handleEarlySliceApplyKeyMessage(m)" in segment


def test_slice_apply_digits_keep_late_keydown_fallback() -> None:
    source = _source()
    dispatcher = source.index("id=f12-popup@keydown-dispatch")
    branch = source.index("if (sliceApplyDialogState)", dispatcher)
    dialog = source.index("function openSliceApplyDialog(")

    assert dispatcher < branch < dialog
    assert "sliceApplyDialogState.executeKey(event.key, 'keydown')" in source[branch:dialog]
    assert "event.stopImmediatePropagation" in source[branch:dialog]
    assert "_sliceApplyEscHandler" not in source
    assert "document.addEventListener('keydown', _sliceApply" not in source


def test_slice_apply_keeps_late_keyup_fallback() -> None:
    """The raw keyup branch is defense-in-depth only; the authoritative path
    is the document_start bridge. Keep the fallback before F12/F2 routing for
    legacy Electron and environments where Workflowy lets the raw event live.
    """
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
    contenteditable, a starved keydown would TYPE the digit into the user's
    node while the keyup leg fired the action."""
    source = _source()
    dialog = source[source.index("function openSliceApplyDialog(") :]
    dialog = dialog[: dialog.index("function appendSliceGroupExpanderHeader(")]

    assert "pop.tabIndex = -1;" in dialog
    assert "pop.focus()" in dialog


def test_slice_apply_publishes_1_2_escape_and_closes_state() -> None:
    source = _source()
    dialog = source[source.index("function openSliceApplyDialog(") :]

    assert "{ key: '1', label: 'Apply'" in dialog
    assert "{ key: '2', label: 'Apply + make this tab default'" in dialog
    assert "sliceApplyDialogState = {" in dialog
    assert "if (key === 'Escape')" in dialog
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
