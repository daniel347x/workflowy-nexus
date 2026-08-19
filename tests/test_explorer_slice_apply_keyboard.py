"""Regression locks for the UUID Explorer slice-group Apply dialog wiring.

These are source-architecture checks because the extension runs in Workflowy's
MAIN world and its keyboard priority relative to Workflowy is the behavior at
issue. The invariant is that numbered popup keys ride the one early dispatcher,
never a document listener installed only after the popup opens.
"""

from pathlib import Path


CLIENT = (
    Path(__file__).resolve().parents[1]
    / "workflowy-glimpse-cache"
    / "glimpse-cache-client.js"
)


def _source() -> str:
    return CLIENT.read_text(encoding="utf-8")


def test_slice_apply_digits_use_the_early_popup_dispatcher() -> None:
    source = _source()
    dispatcher = source.index("id=f12-popup@keydown-dispatch")
    branch = source.index("if (sliceApplyDialogState)", dispatcher)
    dialog = source.index("function openSliceApplyDialog(")

    assert dispatcher < branch < dialog
    assert "sliceApplyDialogState.executeKey(event.key, 'keydown')" in source[branch:dialog]
    assert "event.stopImmediatePropagation" in source[branch:dialog]
    assert "_sliceApplyEscHandler" not in source
    assert "document.addEventListener('keydown', _sliceApply" not in source


def test_slice_apply_has_the_load_bearing_keyup_leg() -> None:
    """Workflowy can consume printable-key KEYDOWN before document-level
    listeners fire (the file's own Ctrl+F1/Escape note); every reliable hotkey
    dispatches on KEYUP. The slice-Apply dialog must therefore carry a keyup
    twin, positioned BEFORE the F12 branch and BEFORE the F2/F3 hotkey checks.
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
