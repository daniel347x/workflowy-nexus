"""Same-snapshot Python syntax transport, not a second attachment authority.

Compare complete attachments/findings against the existing absent-facts path.
Mechanism witnesses count real syntax-authority entries, including the AST
operand, rather than weakening semantics or depending on a wall-clock limit.
"""
import ast
import copy
import json

import pytest

import beacon_source as source
import nexus_map_codebase as nmc
from workflowy_mcp import beacon_integrity as integrity
from test_beacon_python_decorator_anchors import BLOCK, SOURCES, _cache, _plan


TWINS = (
    "if choice:\n"
    + "\n".join("    " + row for row in (BLOCK + "@outer\ndef target():\n    pass\n").splitlines())
    + "\nelse:\n"
    + "\n".join("    " + row for row in (BLOCK + "@(\n    inner\n)\ndef target():\n    pass\n").splitlines())
    + "\n"
)
SHAPES = SOURCES + [
    pytest.param(TWINS, "target", id="physical-twins"),
    pytest.param(BLOCK.replace("kind=ast,", "kind=span,")
                 + "@outer\ndef target():\n    pass\n", "target", id="explicit-span"),
    pytest.param("@outer(\n" + BLOCK + "    value=True,\n)\ndef target():\n    pass\n",
                 "target", id="embedded-block"),
    pytest.param('# @carto-group id=one label="One"\n' + BLOCK
                 + "@(\n    wrapper\n)\ndef target():\n    pass\n", "target", id="virtual-group"),
    pytest.param(BLOCK + "@broken(\ndef target():\n    pass\n", "target", id="parse-error"),
]


@pytest.mark.parametrize("text,qualname", SHAPES)
def test_complete_attachment_equivalence_to_absent_facts(tmp_path, text, qualname):
    """Transport changes no anchor, block, gap, twin, span or alias relation."""
    snapshot = source.source_snapshot_from_bytes(text.encode(), str(tmp_path / "equivalence.py"))
    structures = nmc._beacon_selection_structures(snapshot, "python")
    actual = nmc.beacon_attachment_index(snapshot, structures["outline"], structures)
    old = {key: value for key, value in structures.items() if key != "decorator_ranges_by_definition"}
    expected = nmc.beacon_attachment_index(snapshot, list(structures["outline"]), old)
    assert actual == expected
    for block in actual["blocks"]:
        assert actual["by_opener"][block["owner"]] is block
        if block["anchor"] is not None:
            assert any(block["anchor"] is anchor for anchor in actual["anchors"])
    # Private facts never become JSON fields in the mapped outline.
    assert json.dumps(structures["outline"]) == json.dumps(list(structures["outline"]))
    if text == TWINS:
        anchors = [a for a in actual["anchors"] if a["ast_qualname"] == qualname]
        assert len(anchors) == 2 and anchors[0]["line"] != anchors[1]["line"]
        assert len({b["owner"] for b in actual["blocks"]}) == 2
        assert all(b["anchor"] in anchors for b in actual["blocks"])


@pytest.mark.parametrize("text,qualname", SHAPES)
def test_complete_analysis_equivalence_to_absent_facts(tmp_path, monkeypatch, text, qualname):
    """The daemon retains complete physical findings, not just a selected tag."""
    snapshot = source.source_snapshot_from_bytes(text.encode(), str(tmp_path / "analysis.py"))
    actual = integrity._snapshot_analysis_inputs(snapshot, "python", nmc)
    actual_rows = integrity.analyze_beacon_snapshot(snapshot, **actual)
    index = nmc.beacon_attachment_index

    def without_carrier(snapshot, outline, structures):
        return index(snapshot, list(outline), structures)

    monkeypatch.setattr(nmc, "beacon_attachment_index", without_carrier)
    expected = integrity._snapshot_analysis_inputs(snapshot, "python", nmc)
    assert actual == expected
    assert actual_rows == integrity.analyze_beacon_snapshot(snapshot, **expected)


@pytest.mark.parametrize("text", [BLOCK + "@(\n    wrapper\n)\ndef target():\n    pass\n",
                                  BLOCK + "def target():\n    pass\n"])
def test_selection_reuses_only_the_existing_ast_decorator_analysis(tmp_path, monkeypatch, text):
    """The actual pre-fix core fails: it loses ranges and reparses per selector."""
    snapshot = source.source_snapshot_from_bytes(text.encode(), str(tmp_path / "mechanism.py"))
    authority = nmc._python_decorator_ranges_by_definition
    calls = []

    def record(lines, *, tree=None):
        calls.append(tree)
        return authority(lines, tree=tree)

    monkeypatch.setattr(nmc, "_python_decorator_ranges_by_definition", record)
    first = nmc._beacon_selection_structures(snapshot, "python")
    for _ in range(3):
        structures = nmc._beacon_selection_structures(snapshot, "python")
        nmc.beacon_attachment_index(snapshot, structures["outline"], structures)
    assert len(calls) == 1 and isinstance(calls[0], ast.Module), calls
    assert "decorator_ranges_by_definition" in first
    assert first["outline"]._decorator_ranges_for(snapshot) is first["decorator_ranges_by_definition"]
    assert bool(first["decorator_ranges_by_definition"]) == ("@(" in text)


@pytest.mark.parametrize("text", [BLOCK + "@(\n    wrapper\n)\ndef target():\n    pass\n",
                                  BLOCK + "def target():\n    pass\n", BLOCK])
def test_analysis_reuses_outline_facts_including_empty_results(tmp_path, monkeypatch, text):
    """The final findings projection does not reparse after mapping, even empty."""
    snapshot = source.source_snapshot_from_bytes(text.encode(), str(tmp_path / "analysis-count.py"))
    authority = nmc._python_decorator_ranges_by_definition
    calls = []

    def record(lines, *, tree=None):
        calls.append(tree)
        return authority(lines, tree=tree)

    monkeypatch.setattr(nmc, "_python_decorator_ranges_by_definition", record)
    inputs = integrity._snapshot_analysis_inputs(snapshot, "python", nmc)
    integrity.analyze_beacon_snapshot(snapshot, **inputs)
    assert len(calls) == 1 and isinstance(calls[0], ast.Module), calls


@pytest.mark.parametrize("facts", ["missing", None, {}], ids=["missing", "none", "empty"])
def test_explicit_plain_outline_keeps_missing_and_empty_fact_meanings(tmp_path, monkeypatch, facts):
    """Only absence invokes fallback; an explicit empty dict grants no gap."""
    snapshot = source.source_snapshot_from_bytes(
        (BLOCK + "@wrapper\ndef target():\n    pass\n").encode(), str(tmp_path / "explicit.py"))
    outline = list(nmc.parse_file_outline(snapshot.canonical_path, snapshot=snapshot))
    structures = nmc._beacon_selection_structures(snapshot, "python", outline=outline)
    assert structures["outline"] is outline and "decorator_ranges_by_definition" not in structures
    if facts != "missing":
        structures["decorator_ranges_by_definition"] = facts
    authority = nmc._python_decorator_ranges_by_definition
    calls = []

    def record(lines, *, tree=None):
        calls.append(tree)
        return authority(lines, tree=tree)

    monkeypatch.setattr(nmc, "_python_decorator_ranges_by_definition", record)
    index = nmc.beacon_attachment_index(snapshot, outline, structures)
    if facts == {}:
        assert calls == [] and index["blocks"][0]["anchor"] is None
    else:
        assert calls == [None] and index["blocks"][0]["anchor"]["ast_qualname"] == "target"


def test_decorator_fact_copy_isolation_aliases_and_changed_snapshot_identity(tmp_path, monkeypatch):
    """The existing whole-dict copy/key owns facts just as it owns all inputs."""
    snapshot = source.source_snapshot_from_bytes(
        (BLOCK + "@wrapper\ndef target():\n    pass\n").encode(), str(tmp_path / "identity.py"))
    first = nmc._beacon_selection_structures(snapshot, "python")
    expected = copy.deepcopy(first)
    ranges = first["decorator_ranges_by_definition"]
    assert first["outline"]._decorator_ranges_for(snapshot) is ranges
    next(iter(ranges.values())).append((-99, -1))
    first["outline"][0]["note"] = "caller mutation"
    again = nmc._beacon_selection_structures(snapshot, "python")
    assert again == expected
    assert again["outline"]._decorator_ranges_for(snapshot) is again["decorator_ranges_by_definition"]
    assert again["decorator_ranges_by_definition"] is not ranges
    changed = source.source_snapshot_from_bytes(b"\n" + snapshot.raw_bytes, snapshot.canonical_path)
    elsewhere = source.source_snapshot_from_bytes(snapshot.raw_bytes, str(tmp_path / "elsewhere.py"))
    for current in (changed, elsewhere):
        assert again["outline"]._decorator_ranges_for(current) is None
        fresh = nmc._beacon_selection_structures(current, "python")
        assert fresh["outline"]._decorator_ranges_for(current) is fresh["decorator_ranges_by_definition"]
    assert nmc._beacon_selection_structures(changed, "python")["decorator_ranges_by_definition"] != expected["decorator_ranges_by_definition"]
    assert "decorator_ranges_by_definition" not in nmc._beacon_selection_structures(snapshot, "shell")
    # Even an explicitly supplied carrier must fall back on changed bytes/path.
    authority = nmc._python_decorator_ranges_by_definition
    calls = []

    def record(lines, *, tree=None):
        calls.append(tree)
        return authority(lines, tree=tree)

    monkeypatch.setattr(nmc, "_python_decorator_ranges_by_definition", record)
    for current in (changed, elsewhere):
        structures = nmc._beacon_selection_structures(current, "python", outline=again["outline"])
        assert "decorator_ranges_by_definition" not in structures
        nmc.beacon_attachment_index(current, structures["outline"], structures)
    assert calls == [None, None]


def test_changed_source_gets_a_fresh_real_plan(tmp_path):
    """Reusing one observation never reuses a plan/fingerprint after an edit."""
    path = tmp_path / "plans.py"
    path.write_text(BLOCK + "@wrapper\ndef target():\n    pass\n", encoding="utf-8")
    cache = _cache(path, "target")
    first = _plan(cache)
    assert first.success and first.planned_operation == "update"
    path.write_text("\n" + path.read_text(encoding="utf-8"), encoding="utf-8")
    second = _plan(cache)
    assert second.success and second.planned_operation == "update"
    assert first.source_sha256 != second.source_sha256
    assert first.physical_witness != second.physical_witness
