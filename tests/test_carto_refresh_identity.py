"""C11.2 identity, metadata visibility, completion and green-outcome contracts."""
import asyncio
import copy
import importlib.util
from pathlib import Path
import sys

import pytest

import nexus_map_codebase as mapper
from workflowy_mcp import carto_refresh as identity
from workflowy_mcp.beacon_refresh_support import (
    CartoOutcomeAccumulator, aggregate_beacon_outcomes, beacon_job_outcome,
)
from workflowy_mcp.carto_job_record import carto_job_outcome
from workflowy_mcp.client.api_client_core import WorkFlowyClientCore
from workflowy_mcp.client import api_client_nexus as nexus
from workflowy_mcp.client.workflowy_move_reconcile import reconcile_tree
from markdown_roundtrip import nexus_to_tokens


def _receipt():
    return {"schema": 1, "source_sha256": "a" * 64, "mapping_version": "b" * 64,
            "source_path_sha256": "c" * 64, "tree_sha256": "d" * 64, "line_count": 2}


def test_receipt_merge_preserves_suffix_and_hides_only_owned_line():
    suffix = "\r\nUser prose.\r\nMAP-RECEIPT: this is body text\r\n"
    note = "Path: source.py\r\nLINE COUNT: 9\r\nSource-SHA1: old\r\n" + suffix
    merged = nexus._merge_file_note_header(note, 2, mapping_receipt=_receipt())
    assert merged.endswith(suffix)
    assert "Source-SHA1:" not in merged
    assert nexus._file_note_header(merged)["receipt"] == _receipt()
    lines = nexus.parse_cartographer_note_for_preview(merged)
    visible = "\n".join(value for kind, value in lines if kind == "line")
    assert "source_sha256" not in visible
    assert "MAP-RECEIPT: this is body text" in visible
    assert nexus._merge_file_note_header(merged, 2, mapping_receipt=_receipt()) == merged


def test_receipt_ascii_transport_and_kit_parser_and_reverse_markdown(tmp_path):
    path = tmp_path / "< odd > &entity; back\\slash.py"
    path.write_text("one\ntwo\n")
    receipt = {**_receipt(), "source_path_sha256": identity.source_path_digest(path)}
    note = nexus._merge_file_note_header(f"Path: {path}\nLINE COUNT: 2\n", 2, mapping_receipt=receipt)
    encoded = WorkFlowyClientCore.encode_for_workflowy_api(note, "note", operation="update")
    decoded = WorkFlowyClientCore._dewhiten_text(encoded)
    assert nexus._file_note_header(decoded)["receipt"] == receipt
    engine_path = Path(__file__).parents[1] / "agent-kit/.claude/skills/code-map/scripts/_engine.py"
    spec = importlib.util.spec_from_file_location("_c11_kit_engine", engine_path)
    engine = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = engine
    try:
        spec.loader.exec_module(engine)
        assert engine.parse_mapped_note(note) == nexus.parse_cartographer_note_for_preview(note)
    finally:
        sys.modules.pop(spec.name, None)
    text = "\n".join(nexus_to_tokens({"name": "file.md", "note": note, "children": []}))
    assert "MAP-RECEIPT:" not in text
    assert "source_sha256" not in text


def test_desired_and_observed_projection_share_semantics_not_priority_numbers():
    desired = [{"id": "a", "name": " first &lt; x ", "note": " body &amp; text ",
                "children": [{"id": "nested", "name": "nested", "note": None}]},
               {"id": "b", "name": "second", "note": ""}]
    current = [
        {"id": "file", "name": "User FILE name", "note": "Path: source.py\nUser suffix"},
        {"id": "b", "name": "second", "note": None, "parent_id": "file", "priority": 909,
         "completed": True, "data": {"layoutMode": "h1"}},
        {"id": "nested", "name": "nested", "note": "", "parent_id": "a", "priority": 42},
        {"id": "a", "name": "first < x", "note": "body & text", "parent_id": "file", "priority": 33},
    ]
    assert identity.desired_tree_digest(desired, "file") == identity.current_tree_digest(current, "file")
    for field, value in (("name", "edited"), ("note", "edited"), ("parent_id", "b"), ("priority", 999)):
        changed = copy.deepcopy(current)
        changed[-1][field] = value
        assert identity.current_tree_digest(changed, "file") != identity.desired_tree_digest(desired, "file")
    assert identity.current_tree_digest(current[:-1], "file") is None  # orphan, not an empty valid tree
    assert identity.desired_tree_digest([{"name": "no returned UUID"}], "file") is None


def test_version_ignores_locations_and_unrelated_client_changes_but_sees_parser(monkeypatch):
    function = mapper.map_source_snapshot
    relocated = function.__code__.replace(co_filename="/different/deployment.py", co_firstlineno=12345)
    assert identity._literal(function.__code__) == identity._literal(relocated)
    identity.cartographer_mapping_version.cache_clear()
    original = identity.cartographer_mapping_version()
    with monkeypatch.context() as patch:
        patch.setattr(nexus.WorkFlowyClientNexus, "workflowy_glimpse", lambda *args, **kwargs: "unrelated")
        identity.cartographer_mapping_version.cache_clear()
        assert identity.cartographer_mapping_version() == original
    with monkeypatch.context() as patch:
        def changed_parser(*args, **kwargs):
            return {"changed mapping schema": True}
        changed_parser.__module__ = mapper.__name__
        patch.setattr(mapper, "map_source_snapshot", changed_parser)
        identity.cartographer_mapping_version.cache_clear()
        assert identity.cartographer_mapping_version() != original
    identity.cartographer_mapping_version.cache_clear()
    assert identity.cartographer_mapping_version() == original


@pytest.mark.parametrize("mix", ["unchanged", "mapped", "ignored"])
def test_reuse_rows_turn_both_job_outcome_formulas_green(mix):
    rows = [{"file": f"/fixture/{index}.py", "status": "completed", "success": True,
             "changed": False, "skipped_unchanged": True, "warnings": [], "events": [], "findings": [],
             "nodes_created": 0, "nodes_updated": 0, "nodes_deleted": 0, "nodes_moved": 0}
            for index in range(4)]
    if mix != "unchanged":
        rows.append({"file": "/fixture/extra.py", "status": "refreshed" if mix == "mapped" else "completed",
                     "success": True, "changed": mix == "mapped", "skipped_by_ignore": mix == "ignored",
                     "findings": [], "events": [], "warnings": []})
    accumulator = CartoOutcomeAccumulator()
    for row in rows:
        accumulator.put(row)
    for outcome in (beacon_job_outcome(aggregate_beacon_outcomes(rows)), accumulator.outcome()):
        assert outcome["status"] == "completed"
        facets = carto_job_outcome({"status": outcome["status"], "result_summary": outcome})
        assert facets["outcome"] == "completed"
        assert facets["has_warnings"] is False


@pytest.mark.parametrize("case", ["success", "strict", "unknown", "clone", "dry_run", "cancel"])
def test_real_reconcile_completion_witness_excludes_every_early_exit(case):
    source = {"export_root_id": "other" if case in {"strict", "unknown"} else "file",
              "nodes": [], "_carto_refresh_complete": False}
    async def list_nodes(_parent):
        return []
    async def unexpected(*args, **kwargs):
        raise AssertionError("an empty tree must perform no graph mutation")
    asyncio.run(reconcile_tree(
        source, "file", list_nodes, unexpected, unexpected, unexpected, unexpected,
        import_policy="unknown" if case == "unknown" else "clone" if case == "clone" else "strict",
        dry_run=case == "dry_run", cancel_callback=(lambda: True) if case == "cancel" else None,
        allow_pure_reorder=True, skip_delete_bulk_export_wait=True,
    ))
    assert source["_carto_refresh_complete"] is (case == "success")


@pytest.mark.parametrize("state", ["parse_failed", "partial_section", "ambiguous", "preserved"])
def test_incomplete_mapping_cannot_make_a_reusable_receipt(state):
    projection = {"state": "valid", "retained_uuids": [], "retained_sections": [], "ambiguous_count": 0}
    seed = {}
    if state in {"parse_failed", "partial_section"}:
        projection["state"] = state
    elif state == "ambiguous":
        projection["ambiguous_count"] = 1
    else:
        seed["preserve_count"] = 1
    assert identity.mapping_receipt([], "file", "/fixture.py", "a" * 64, 0, "b" * 64,
                                    projection=projection, complete=True, seed_report=seed) is None
