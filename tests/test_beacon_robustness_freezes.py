"""U01-G1: immutable witnesses, not acceptance of the base's known defects.

These checks need only this repository, not git, Workflowy or recon scratch.
The real-input compatibility alarm accepts only individually named repairs.
Structural after-state tests belong in test_beacon_structure_recovery.py.
"""
from __future__ import annotations

import hashlib
import base64
import json
from collections import Counter
from pathlib import Path

import nexus_map_codebase as nmc


DATA = Path(__file__).with_name("beacon_robustness_corpus")
BASE = "a345dc780f0a6fed4b47a63b3fd13c914b15309f"
PARSERS = {
    "python": "parse_python_beacon_blocks",
    "js_ts": "parse_js_beacon_blocks",
    "markdown": "parse_markdown_beacon_blocks",
}


def _load(relative):
    return json.loads((DATA / relative).read_text(encoding="utf-8"))


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def test_all_quoted_artifacts_are_present_and_byte_exact():
    manifest = _load("MANIFEST.json")
    assert manifest["base_rev"] == BASE
    expected = {row["path"] for row in manifest["files"]}
    actual = {p.relative_to(DATA).as_posix() for p in DATA.rglob("*")
              if p.is_file() and p.name != "MANIFEST.json"}
    assert actual == expected
    assert all(Path(path).suffix in {".txt", ".json"} for path in actual)
    total = 0
    for row in manifest["files"]:
        raw = (DATA / row["path"]).read_bytes()
        assert (len(raw), _sha(raw)) == (row["bytes"], row["sha256"]), row["path"]
        total += len(raw)
    assert total == manifest["total_bytes"]


def test_real_input_inventory_covers_every_base_file_and_record():
    index = _load("nexus_base/sources_manifest.json")
    records = _load("nexus_base/records.json")
    assert index["base_commit"] == records["meta"]["base_commit"] == BASE
    assert len(index["entries"]) == len(records["files"]) == 450
    assert Counter(row["language"] for row in index["entries"]) == {
        "python": 408, "js_ts": 22, "markdown": 20,
    }
    sources = {row["path"]: row for row in index["entries"]}
    blocks = []
    beacons = []
    for record in records["files"]:
        row = sources[record["path"]]
        raw = (DATA / "nexus_base" / row["frozen"]).read_bytes()
        assert _sha(raw) == row["sha256"] == record["sha256"]
        assert len(raw) == row["size_bytes"] == record["size_bytes"]
        blocks.extend(d for d in record["disk_parse"]["diagnostics"] if d["record"] == "block")
        beacons.extend(record["disk_parse"]["beacons"])
    assert len(blocks) == 1607
    assert len(beacons) == 1604
    spans = [b for b in beacons if b["kind"] == "span"]
    assert len(spans) == 104
    assert len([b for b in spans if b.get("id")]) == 103
    assert [(b["line"], b["id"]) for b in blocks if b["end_line"] is None] == [(1548, None)]


def test_real_source_parser_changes_are_individually_attributed():
    """Future repairs must name old/new records, never bless a fresh digest.

    This is deliberately green at G1: it characterizes, not repairs, behavior.
    Each later entry uses test=this function's name, case=the original path,
    old_result/new_result=full parser lists, and the governing clause.
    """
    registry = json.loads(Path(__file__).with_name("beacon_robustness_expected_changes.json").read_text())
    test = "test_real_source_parser_changes_are_individually_attributed"
    entries = [e for e in registry["changes"] if e["test"] == test]
    changes = {e["case"]: e for e in entries}
    assert len(changes) == len(entries), "duplicate expected-change case"
    seen = set()
    for record in _load("nexus_base/records.json")["files"]:
        raw = (DATA / "nexus_base" / record["frozen"]).read_bytes()
        lines = raw.decode("utf-8").splitlines()
        parser = PARSERS[record["language"]]
        old = record["matrix"][parser]["beacons"]
        got = getattr(nmc, parser)(lines)
        case = record["path"]
        if case in changes:
            entry = changes[case]
            assert entry["clause"] and entry["old_result"] == old
            assert entry["new_result"] != old, "a no-change row is not a repair"
            assert got == entry["new_result"], case
            seen.add(case)
        else:
            assert got == old, case
    assert seen == set(changes), "orphaned expected-change entry"


def test_stop_rule_witnesses_are_twenty_keys_not_twenty_beacons():
    delta = _load("area1/area1_c1c2_delta.json")
    assert delta["base_rev"] == BASE
    rows = delta["keys"]
    assert len({(r["source"], r["parser"]) for r in rows}) == len(rows) == 20
    assert Counter(r["parser"] for r in rows) == {"js": 17, "python": 1, "sh": 1, "yaml": 1}
    own = [r for r in rows if r["tag"] == "own_language"]
    assert [(r["source"], r["parser"]) for r in own] == [("fixture:unterminated_block", "python")]
    assert sum(len(row["deltas"]) for row in rows) == 575
    assert delta["counts"]["deltas_new_block_surfaced"] == 549
    assert delta["counts"]["deltas_anomalous_block_changed"] == 26
    for row in rows:
        assert row["clause"].startswith("U01 §6.3")
        assert row["before_beacons"] != row["after_beacons"]
    # The complete before lists tie the reconstructed stop rule to the pinned
    # existing corpus. No patched recon parser is imported by a final test.
    golden = json.loads(Path(__file__).with_name("beacon_seams_baseline.json").read_text())
    for row in rows:
        assert row["before_beacons"] == golden["parsers"][row["source"]][row["parser"]]


def test_historical_corruption_inputs_are_quoted_and_exact():
    matrix = _load("area1_q1/area1_q1_corruptions.json")
    # This historical set is NOT the final required 90-case after-state matrix.
    assert len(matrix["cases"]) == 85
    assert len(matrix["bases"]) == 6
    for row in [*matrix["bases"].values(), *matrix["cases"]]:
        assert _sha(row["text"].encode("utf-8")) == row["sha256"]
        if row.get("frozen_source"):
            assert (DATA / row["frozen_source"]).read_bytes() == row["text"].encode("utf-8")


def test_hygiene_matrix_is_characterization_not_the_future_merge_policy():
    inputs = _load("area6/area6_inputs.json")
    outcomes = _load("area6/area6_outcomes.json")
    cases = inputs["fixture_module"]["cases"]
    assert len(cases) == len(outcomes["matrix_full"]) == 44
    assert len(outcomes["other_full"]) == 26
    assert {c["name"] for c in cases} == {c["case"] for c in outcomes["matrix_full"]}
    for case in cases:
        assert _sha(case["text"].encode("utf-8")) == case["sha256"]
    assert inputs["verification"]["sha_after_verified"] == 132
    assert inputs["verification"]["sha_after_mismatch"] == []
    assert inputs["other_inputs"]["counts"] == {"alias": 12, "c0": 6, "eof": 8}
    assert inputs["other_inputs"]["c0_cases"]["C06_noclaim.md"] == "x\x07\n"
    assert base64.b64decode(inputs["other_inputs"]["c0_case_bytes_base64"]["C03_latin1.md"]) == b"# Doc\n\ncaf\xe9\n"


def test_all_snippet_windows_have_frozen_source_not_live_file_dependencies():
    windows = _load("area10/area10_window_rows.json")
    manifest = _load("area10/area10_manifest.json")
    assert len(windows["rows"]) == 1603
    assert len(windows["spans"]) == 103
    assert len(manifest["row_map"]) == 261
    assert sum(not row["tests"] for row in manifest["row_map"]) == 258
    assert len(manifest["file_index"]) == 98
    for path, source in manifest["file_index"].items():
        assert source["matches_a345dc7"] is True
        assert _sha((DATA / source["frozen_source"]).read_bytes()) == source["sha256"], path
    for row in manifest["row_map"]:
        assert row["frozen_source"] == manifest["file_index"][row["file"]]["frozen_source"]
        assert row["source_sha256"] == manifest["file_index"][row["file"]]["sha256"]
        assert isinstance(row["old_top"], int) and isinstance(row["new_top"], int)


def test_mechanical_base_symbol_hashes_are_quoted_exact_bodies():
    inventory = _load("nexus_base/symbol_inventory.json")
    assert inventory["base_commit"] == BASE
    assert len(inventory["named_rows"]) == 42
    for row in inventory["named_rows"]:
        assert _sha((DATA / "nexus_base" / row["body_file"]).read_bytes()) == row["sha256_body"]
        assert row["lineno"] <= row["end_lineno"]
