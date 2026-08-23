"""Regression test: the CARTO launch refusal/ack client handler exists and is wired.

This test does NOT execute JS; it asserts the four single-shot launch result
actions are dispatched to the shared handler in the extension source.
"""

from pathlib import Path


CLIENT_JS = Path(__file__).resolve().parents[1] / "workflowy-glimpse-cache" / "glimpse-cache-client.js"


def test_carto_launch_result_branches_wired():
    src = CLIENT_JS.read_text(encoding="utf-8")
    for action in (
        "refresh_file_node_result",
        "refresh_folder_node_result",
        "generate_markdown_file_result",
        "materialize_markdown_file_result",
    ):
        assert action in src, f"missing dispatch for {action}"
    assert "handleCartoLaunchResult(request)" in src
    assert "function handleCartoLaunchResult(message)" in src


def test_carto_launch_feedback_parses_refusal_kinds():
    src = CLIENT_JS.read_text(encoding="utf-8")
    # The shared handler must recognize the governance refusal vocabulary.
    for needle in ("cooldown_active", "overlap_conflict", "governance_state_unclassifiable", "deduplicated"):
        assert needle in src, f"handler missing {needle}"
