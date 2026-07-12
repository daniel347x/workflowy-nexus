"""Phase 1 multi-select — cross-file file-boundary presentation (ap:MSFBP).

The ONE remaining Phase-1 multi-select defect: when a covering render
(``focus={mode:'rows'}``) selects leaves that live in TWO DIFFERENT
Cartographer files sharing a common ancestor, with plain STRUCTURAL nodes
between the shared ancestor and each file, the composer's SINGLE file-boundary
regime (``standalone_blocks``) either:

  (1) RE-EMITS the shared root->ancestor spine once per file branch (the
      literal duplicate-spine bug, when there is intervening structure), and/or
  (2) resets EACH file to H1 and separates them with ``---`` rules, reading as
      two standalone documents rather than one connected subtree.

The architected fix (ap:MSFBP3) adds an explicit file-boundary presentation
POLICY on ``RenderPolicy`` (``file_boundary_mode``):

  * ``standalone_blocks`` (DEFAULT) — today's behavior for ALL ordinary
    GLIMPSE / slice / single-row-focus / DOM paths. MUST stay byte-for-byte
    identical (golden-locked elsewhere).
  * ``connected_subtree`` (NEW) — only ``focus={mode:'rows'}`` covering
    renders. Shared ancestors render ONCE; each file node renders at its
    NATURAL STRUCTURAL level (not H1); file contents rebase UNDER the file
    node; abs-path leader still emitted; NO post-file breadcrumb delimiter;
    NO root-level ``---`` breaks.

The materializer sets ``connected_subtree`` when the canonical focus mode ==
``rows``; every other path keeps ``standalone_blocks``.

THIS FILE (Step A) is written FAILING-RED FIRST: it asserts the DESIRED
connected-subtree behavior before the composer/materializer changes land, to
prove the bug exists and the tests bite. Steps B–E make it green while keeping
the whole existing suite untouched.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from workflowy_mcp.client.api_client_nexus import (  # noqa: E402
    WorkFlowyClientNexus as W,
)


# ---------------------------------------------------------------------------
# Helpers (mirror test_phase1_multiselect_materializer.py idioms)
# ---------------------------------------------------------------------------
def _node(nid, name, note="", children=None):
    return {"id": nid, "name": name, "note": note, "children": children or []}


def _r(uuid, ancestor_path, occurrence=0):
    return {"uuid": uuid, "ancestor_path": list(ancestor_path), "occurrence": occurrence}


def _rows(*row_triples):
    return {"mode": "rows", "rows": [dict(r) for r in row_triples]}


def _row(uuid, ancestor_path, occurrence=0):
    return {
        "mode": "row",
        "uuid": uuid,
        "ancestor_path": list(ancestor_path),
        "occurrence": occurrence,
    }


def _mdfile(nid, name, abs_path, children=None):
    """A Markdown Cartographer FILE node (note carries a Path: header)."""
    return _node(nid, name, f"Path: {abs_path}", children or [])


def _mdheading(nid, name, hashes, section="", children=None):
    """A Markdown heading node in the REAL Cartographer format.

    The note's FIRST line is EXACTLY ``MD_PATH:`` (a bare marker); the hash-run
    that declares the heading's md-depth is on the NEXT line. The WHOLE note is
    Cartographer metadata (it strips to empty under ``suppress_metadata=True``),
    so a Markdown heading node has NO separately-rendered note body -- section
    prose lives in CHILD nodes. ``section`` (optional) adds one such child so a
    test can assert the selected heading's full subtree renders.
    """
    note = f"MD_PATH:\n{hashes} {name}"
    kids = list(children or [])
    if section:
        kids = [_node(nid + "_sec", section, "")] + kids
    return _node(nid, name, note, kids)


def _render(mrd):
    """Compose the materialized render_forest exactly as production does."""
    return W._build_markdown_preview_from_tree(
        mrd.render_forest,
        suppress_metadata=True,
        render_policy=mrd.policy_by_occurrence,
    )


def _count_lines_matching(md, needle):
    return sum(1 for ln in md.splitlines() if needle in ln)


# ---------------------------------------------------------------------------
# The ap:MSFBP2 topology — two files under a shared ancestor, WITH intervening
# plain structural nodes ('Proj X' / 'Proj Y') between the shared ancestor and
# each file. This is the exact shape that triggers BOTH the literal duplicate
# spine AND the H1-reset flattening in standalone mode.
#
#   Root
#    └─ RESEARCH NOTES R&D        (shared ancestor)
#        ├─ Proj X                (plain intervening structure)
#        │   └─ File A  (fileA.md)
#        │       └─ Heading A1  (## selected)
#        └─ Proj Y                (plain intervening structure)
#            └─ File B  (fileB.md)
#                └─ Heading B1  (## selected)
# ---------------------------------------------------------------------------
def _crossfile_forest():
    return [
        _node("root", "Workflowy Root", "", [
            _node("rn", "RESEARCH NOTES R&D", "", [
                _node("projx", "Proj X", "", [
                    _mdfile("fileA", "fileA.md", "/repo/fileA.md", [
                        _mdheading("a1", "Heading A1", "##", section="Section A1 content"),
                    ]),
                ]),
                _node("projy", "Proj Y", "", [
                    _mdfile("fileB", "fileB.md", "/repo/fileB.md", [
                        _mdheading("b1", "Heading B1", "##", section="Section B1 content"),
                    ]),
                ]),
            ]),
        ]),
    ]


def _crossfile_rows_focus():
    return _rows(
        _r("a1", ["root", "rn", "projx", "fileA"], 0),
        _r("b1", ["root", "rn", "projy", "fileB"], 0),
    )


# ===========================================================================
# A1) SHARED SPINE RENDERS EXACTLY ONCE (kills the literal duplicate)
# ===========================================================================
def test_crossfile_shared_spine_rendered_once():
    mrd = W.materialize_from_document_forest(
        _crossfile_forest(), focus=_crossfile_rows_focus()
    )
    md = _render(mrd)
    # Each shared-spine name appears EXACTLY ONCE.
    assert _count_lines_matching(md, "Workflowy Root") == 1, md
    assert _count_lines_matching(md, "RESEARCH NOTES R&D") == 1, md
    # Each fork appears exactly once.
    assert _count_lines_matching(md, "Proj X") == 1, md
    assert _count_lines_matching(md, "Proj Y") == 1, md


# ===========================================================================
# A2) FILES NEST AS DESCENDANTS (not standalone root-level H1 blocks)
# ===========================================================================
def test_crossfile_files_nest_below_shared_ancestor():
    mrd = W.materialize_from_document_forest(
        _crossfile_forest(), focus=_crossfile_rows_focus()
    )
    md = _render(mrd)
    lines = [ln for ln in md.splitlines() if ln.startswith("#")]
    # 'Workflowy Root' is the shallowest heading; it is H1. Everything below
    # (RESEARCH NOTES R&D, Proj X/Y, the files, the file headings) must be at
    # a DEEPER level than root -- i.e. root is the ONLY H1 line.
    h1_lines = [ln for ln in lines if ln.startswith("# ") and not ln.startswith("## ")]
    assert len(h1_lines) == 1, f"expected exactly one H1 (root); got {h1_lines}\n{md}"
    assert "Workflowy Root" in h1_lines[0], md
    # The file marker lines are present but NOT at H1.
    file_a_lines = [ln for ln in lines if "fileA.md" in ln]
    file_b_lines = [ln for ln in lines if "fileB.md" in ln]
    assert file_a_lines, md
    assert file_b_lines, md
    for ln in file_a_lines + file_b_lines:
        assert not (ln.startswith("# ") and not ln.startswith("## ")), (
            f"file node should NOT render at H1 in connected mode: {ln}\n{md}"
        )


# ===========================================================================
# A3) FILE MARKERS PRESENT (both files rendered). The bold ABS-PATH LEADER is
#     resolved by resolve_cartographer_path_from_node, which needs the real
#     Root:/Path: ancestry chain; that is exercised end-to-end via the cache
#     path (Step E / the real glimpse path), not this hand-built forest. Here
#     we simply confirm BOTH file nodes render (once each) in the covering
#     render -- the leader-emission code is regime-independent (identical in
#     both standalone + connected), so this build never changes it.
# ===========================================================================
def test_crossfile_both_file_markers_present():
    mrd = W.materialize_from_document_forest(
        _crossfile_forest(), focus=_crossfile_rows_focus()
    )
    md = _render(mrd)
    assert _count_lines_matching(md, "fileA.md") == 1, md
    assert _count_lines_matching(md, "fileB.md") == 1, md


# ===========================================================================
# A4) NO '---' SEPARATORS IN CONNECTED MODE (the hierarchy IS the separator)
# ===========================================================================
def test_crossfile_no_horizontal_rules_in_connected_mode():
    mrd = W.materialize_from_document_forest(
        _crossfile_forest(), focus=_crossfile_rows_focus()
    )
    md = _render(mrd)
    hr_lines = [ln for ln in md.splitlines() if ln.strip() == "---"]
    assert hr_lines == [], f"connected mode must emit no '---' rules; got {len(hr_lines)}\n{md}"


# ===========================================================================
# A5) SELECTED CONTENT PRESENT; OFF-PATH SIBLINGS PRUNED
# ===========================================================================
def test_crossfile_selected_headings_and_subtrees_present():
    mrd = W.materialize_from_document_forest(
        _crossfile_forest(), focus=_crossfile_rows_focus()
    )
    md = _render(mrd)
    # The selected heading nodes render...
    assert "Heading A1" in md, md
    assert "Heading B1" in md, md
    # ...WITH their full subtrees (the section-content children), proving the
    # selected node keeps its whole subtree in the covering render.
    assert "Section A1 content" in md, md
    assert "Section B1 content" in md, md


# ===========================================================================
# A6) REGRESSION ANCHOR — SAME-FILE multi-select stays SEMANTICALLY correct
#     under connected_subtree (shared spine once, both leaves covered, off-path
#     sibling pruned). NOT asserted byte-identical to today (multi-select is
#     hours old; connected_subtree is the intended regime for all mode='rows').
# ===========================================================================
def _samefile_forest():
    #   Root
    #    └─ RESEARCH NOTES R&D
    #        └─ File A (fileA.md)
    #            ├─ Heading A1  (## selected)
    #            ├─ Heading A2  (## off-path -> pruned)
    #            └─ Heading A3  (## selected)
    return [
        _node("root", "Workflowy Root", "", [
            _node("rn", "RESEARCH NOTES R&D", "", [
                _mdfile("fileA", "fileA.md", "/repo/fileA.md", [
                    _mdheading("a1", "Heading A1", "##", section="Section A1 content"),
                    _mdheading("a2", "Heading A2", "##", section="Section A2 content"),
                    _mdheading("a3", "Heading A3", "##", section="Section A3 content"),
                ]),
            ]),
        ]),
    ]


def test_samefile_multiselect_semantics_under_connected():
    mrd = W.materialize_from_document_forest(
        _samefile_forest(),
        focus=_rows(
            _r("a1", ["root", "rn", "fileA"], 0),
            _r("a3", ["root", "rn", "fileA"], 0),
        ),
    )
    md = _render(mrd)
    # Shared spine (root, RN, fileA) each rendered once.
    assert _count_lines_matching(md, "Workflowy Root") == 1, md
    assert _count_lines_matching(md, "RESEARCH NOTES R&D") == 1, md
    assert _count_lines_matching(md, "fileA.md") == 1, md
    # Both selected headings present; off-path sibling pruned.
    assert "Heading A1" in md, md
    assert "Heading A3" in md, md
    assert "Heading A2" not in md, md
    # No '---' in connected mode.
    assert [ln for ln in md.splitlines() if ln.strip() == "---"] == [], md


# ===========================================================================
# A7) SINGLE-ROW FOCUS STAYS STANDALONE (untouched). A mode='row' focus on a
#     file's heading keeps today's standalone regime: the file node resets to
#     H1 and the closing '---' terminator is emitted.
# ===========================================================================
def test_single_row_focus_stays_standalone():
    mrd = W.materialize_from_document_forest(
        _samefile_forest(), focus=_row("a1", ["root", "rn", "fileA"], 0)
    )
    md = _render(mrd)
    # Standalone regime: the file node renders at H1 (the '# fileA.md' marker),
    # and a trailing '---' terminator is present.
    file_marker = [ln for ln in md.splitlines() if "fileA.md" in ln and ln.startswith("#")]
    assert file_marker, md
    assert any(ln.startswith("# ") and not ln.startswith("## ") for ln in file_marker), (
        f"single-row (standalone) must render the file node at H1: {file_marker}\n{md}"
    )
    assert any(ln.strip() == "---" for ln in md.splitlines()), (
        f"single-row (standalone) must keep the '---' terminator\n{md}"
    )
