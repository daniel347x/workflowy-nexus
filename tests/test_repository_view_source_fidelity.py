"""Chain 1 r1 (WorkOrder [ap:0IRD7R]) · W3 — source-authored identity-shaped
body text survives the ONE shared parse.

The repository notes below come from the REAL mapper
(``nexus_map_codebase.parse_file_outline``) over a temporary source file —
no hand-authored AST note substitutes for it (WorkOrder mechanical
verification). The full repository view must reproduce every source line
the slurped docstring carries (minus AP tokens); actual generated identity
blocks stay absent; the legacy stripper keeps its baseline output for the
same notes; and a source-authored beacon example can neither replace the
generated labels/comment nor lose its own lines.

Every repaired-path assertion here FAILS against the 953f09e baseline
(verified — see the RESULT's mutation-sensitivity section); the legacy
stripper pins pass on BOTH sides by design (they pin baseline behavior).
"""
from __future__ import annotations

import os

import pytest

from workflowy_mcp.client.api_client_nexus import (
    WorkFlowyClientNexus,
    parse_cartographer_note_for_preview,
)

STRIP = WorkFlowyClientNexus._strip_cartographer_metadata_from_note_for_preview

# The WorkOrder's source fixture (verbatim docstrings), plus a beaconed
# function whose docstring carries a fake BEACON example.
SOURCE = '''"""Module docstring."""
# @beacon[
#   id=rvw3@doc-example,
#   role=rvw3,
#   slice_labels=rvw3,
#   kind=ast,
#   comment=The real beacon comment.,
# ]
def doc_example():
    """Before the example.

    AST_QUALNAME: application.example
    ---
    After the example.
    """

def markdown_example():
    """Before the example.

    MD_PATH:
    # Example heading
    This is a source docstring, not a mapping header.
    Every line after the identity example should remain visible.
    """

# @beacon[
#   id=rvw3@beacon-example,
#   role=rvw3,
#   slice_labels=rvw3,
#   kind=ast,
#   comment=The real comment for beacon_example.,
# ]
def beacon_example():
    """Docstring with a fake beacon example.

    BEACON (
      id: fake@example
      slice_labels: fake-labels
      comment: A fake comment that must not become the entry comment.
    )
    Trailing prose after the fake block.
    """
'''

ROOT_ID = "e0000000-0000-4000-8000-000000000000"
FILE_ID = "e0000001-0000-4000-8000-000000000001"
F1 = "e0000002-0000-4000-8000-000000000002"
F2 = "e0000003-0000-4000-8000-000000000003"
F3 = "e0000004-0000-4000-8000-000000000004"
FUNC_IDS = (F1, F2, F3)


def mapper_notes(tmp_path):
    """The REAL mapper's outline for SOURCE: [(name, note), ...] in source
    order. Imported lazily so the module imports without the repo root on
    sys.path when only the stripper pins run."""
    from nexus_map_codebase import parse_file_outline

    src = tmp_path / "rvw3_source.py"
    src.write_text(SOURCE, encoding="utf-8")
    outline = parse_file_outline(str(src))
    funcs = [n for n in outline if str(n.get("name", "")).startswith("ƒ")]
    assert [n["name"] for n in funcs] == [
        "ƒ doc_example() 🔱 #rvw3",
        "ƒ markdown_example()",
        "ƒ beacon_example() 🔱 #rvw3",
    ]
    return [(n["name"], n["note"]) for n in funcs]


def fidelity_rows(tmp_path):
    """Cache rows over the real mapper notes under a Root/Path chain."""
    notes = mapper_notes(tmp_path)
    rows = {
        ROOT_ID: {
            "id": ROOT_ID, "name": "Source Map: rvw3",
            "note": "Root: E:\\repos\\rvw3\nLINE COUNT: 40\n---",
            "parent_id": None, "priority": 0,
        },
        FILE_ID: {
            "id": FILE_ID, "name": "🐍 rvw3_source.py",
            "note": "Path: rvw3_source.py\nLINE COUNT: 40\n---",
            "parent_id": ROOT_ID, "priority": 0,
        },
    }
    for i, (name, note) in enumerate(notes):
        rows[FUNC_IDS[i]] = {
            "id": FUNC_IDS[i], "name": name, "note": note,
            "parent_id": FILE_ID, "priority": i,
        }
    return rows


def fidelity_forest(tmp_path):
    rows = fidelity_rows(tmp_path)
    forest = [{
        "id": FILE_ID, "name": rows[FILE_ID]["name"], "note": rows[FILE_ID]["note"],
        "children": [
            {"id": fid, "name": rows[fid]["name"], "note": rows[fid]["note"], "children": []}
            for fid in FUNC_IDS
        ],
    }]
    return forest, rows


def render_full_document(tmp_path):
    """The production route: projection -> materializer -> composer, and D
    = composed + one final newline (§4.9), exactly as the tail delivers."""
    forest, rows = fidelity_forest(tmp_path)
    projected, left_out, ap_removed, error = (
        WorkFlowyClientNexus._repository_view_forest(
            forest, cache_by_id=rows, headings_only=False,
        )
    )
    assert error is None
    mrd = WorkFlowyClientNexus.materialize_from_document_forest(
        projected, repository_view=True, chronological=False, focus=None,
    )
    composed = WorkFlowyClientNexus._build_markdown_preview_from_tree(
        mrd.render_forest,
        suppress_metadata=True,
        root_in_non_md_file=False,
        headings_only=False,
        render_policy=mrd.policy_by_occurrence,
    )
    return (composed + "\n") if composed else ""


# The exact full-mode document (embedded literal golden, house style). The
# mapper's notes put the generated AST_QUALNAME/BEACON prefix on every
# beaconed function; the body parts reproduce the developer's docstrings
# verbatim — the header-shaped examples included — while none of the
# generated prefix survives.
FULL_GOLDEN = (
    "# `rvw3_source.py`\n"
    "\n"
    "## function `doc_example()`\n"
    "\n"
    "Labels: rvw3\n"
    "\n"
    "The real beacon comment.\n"
    "\n"
    "```text\n"
    "Before the example.\n"
    "\n"
    "AST_QUALNAME: application.example\n"
    "---\n"
    "After the example.\n"
    "```\n"
    "\n"
    "## function `markdown_example()`\n"
    "\n"
    "```text\n"
    "Before the example.\n"
    "\n"
    "MD_PATH:\n"
    "# Example heading\n"
    "This is a source docstring, not a mapping header.\n"
    "Every line after the identity example should remain visible.\n"
    "```\n"
    "\n"
    "## function `beacon_example()`\n"
    "\n"
    "Labels: rvw3\n"
    "\n"
    "The real comment for beacon_example.\n"
    "\n"
    "```text\n"
    "Docstring with a fake beacon example.\n"
    "\n"
    "BEACON (\n"
    "  id: fake@example\n"
    "  slice_labels: fake-labels\n"
    "  comment: A fake comment that must not become the entry comment.\n"
    ")\n"
    "Trailing prose after the fake block.\n"
    "```\n"
)


def test_mapper_notes_retained_in_full_repository_view(tmp_path):
    document = render_full_document(tmp_path)
    assert document == FULL_GOLDEN
    # Explicitly: every shown source line is present; the generated prefix
    # is not.
    for line in (
        "AST_QUALNAME: application.example",
        "MD_PATH:",
        "# Example heading",
        "Every line after the identity example should remain visible.",
        "Trailing prose after the fake block.",
    ):
        assert line in document, line
    for generated in (
        "AST_QUALNAME: doc_example",
        "AST_QUALNAME: markdown_example",
        "AST_QUALNAME: beacon_example",
        "id: rvw3@doc-example",
        "slice_labels: rvw3",
    ):
        assert generated not in document, generated
    # The fake example can neither replace the generated labels/comment nor
    # lose its own lines: the real comment is the entry comment (exactly
    # once, outside the fence), the fake one appears only inside it.
    assert document.count("The real comment for beacon_example.") == 1
    assert "comment: A fake comment" in document  # inside the fence, as text


def test_headings_only_still_omits_docstring_content(tmp_path):
    forest, rows = fidelity_forest(tmp_path)
    projected, _l, _m, error = WorkFlowyClientNexus._repository_view_forest(
        forest, cache_by_id=rows, headings_only=True,
    )
    assert error is None
    mrd = WorkFlowyClientNexus.materialize_from_document_forest(
        projected, repository_view=True, chronological=False, focus=None,
    )
    composed = WorkFlowyClientNexus._build_markdown_preview_from_tree(
        mrd.render_forest,
        suppress_metadata=True,
        root_in_non_md_file=False,
        headings_only=True,
        render_policy=mrd.policy_by_occurrence,
    )
    assert "```text" not in composed
    assert "Before the example." not in composed
    assert "Labels: rvw3" in composed


def test_parse_items_tag_body_occurrences(tmp_path):
    """Unit pins: the ONE parse tags identity-shaped constructs after the
    first non-blank body line as body items, with raw lines; blanks never
    start the body; generated blocks keep today's item shapes."""
    notes = dict(mapper_notes(tmp_path))
    doc_items = parse_cartographer_note_for_preview(notes["ƒ doc_example() 🔱 #rvw3"])
    kinds = [k for k, _ in doc_items]
    assert kinds.count("beacon") == 1 and "beacon_body" not in kinds
    assert ("ast_qualname_body", ["AST_QUALNAME: application.example", "---"]) in doc_items

    md_items = parse_cartographer_note_for_preview(notes["ƒ markdown_example()"])
    body_blocks = [p for k, p in md_items if k == "md_path_body"]
    assert body_blocks == [[
        "MD_PATH:",
        "# Example heading",
        "This is a source docstring, not a mapping header.",
        "Every line after the identity example should remain visible.",
    ]]
    assert [p for k, p in md_items if k == "md_path"] == []

    bc_items = parse_cartographer_note_for_preview(notes["ƒ beacon_example() 🔱 #rvw3"])
    generated = [p for k, p in bc_items if k == "beacon"]
    bodies = [p for k, p in bc_items if k == "beacon_body"]
    assert len(generated) == 1 and len(bodies) == 1
    assert generated[0]["comment"] == "The real comment for beacon_example."
    assert bodies[0]["comment"] == (
        "A fake comment that must not become the entry comment."
    )
    assert bodies[0]["_raw_lines"] == [
        "BEACON (",
        "  id: fake@example",
        "  slice_labels: fake-labels",
        "  comment: A fake comment that must not become the entry comment.",
    ]
    # Blank lines never start the body (the generated header still parses
    # after leading blank padding; the blanks ride as line items for the
    # formatter's outer trim, exactly as the characterization golden pins).
    lead = "\n\nAST_QUALNAME: x.y\n---\nBody.\n"
    lead_items = parse_cartographer_note_for_preview(lead)
    assert [k for k, _ in lead_items] == ["line", "line", "line"]
    assert lead_items[-1][1] == "Body."
    assert WorkFlowyClientNexus._strip_cartographer_metadata_from_note_for_preview(
        lead
    ) == "Body."


@pytest.mark.parametrize("name,expected_keep,expected_drop", [
    (
        "ƒ doc_example() 🔱 #rvw3",
        # Baseline semantics: the generated comment line, then the body with
        # the mid-body AST_QUALNAME example (and its ---) consumed as before.
        "comment: The real beacon comment.\n"
        "Before the example.\n"
        "\n"
        "After the example.",
        "Before the example.\n\nAfter the example.",
    ),
    (
        "ƒ markdown_example()",
        # Baseline: the mid-body MD_PATH block swallows to end-of-note.
        "Before the example.",
        "Before the example.",
    ),
    (
        "ƒ beacon_example() 🔱 #rvw3",
        # Baseline: BOTH beacon records' comments are emitted (the fake
        # example's too); the ')' residue and trailing prose stay.
        "comment: The real comment for beacon_example.\n"
        "Docstring with a fake beacon example.\n"
        "\n"
        "comment: A fake comment that must not become the entry comment.\n"
        ")\n"
        "Trailing prose after the fake block.",
        "Docstring with a fake beacon example.\n"
        "\n"
        ")\n"
        "Trailing prose after the fake block.",
    ),
])
def test_legacy_stripper_output_unchanged_for_source_examples(
    tmp_path, name, expected_keep, expected_drop,
):
    """W3.4: the repository flag's stronger fidelity must not change the
    ordinary (off-mode) render — the legacy stripper's output for these
    source-example notes equals the baseline pure function's (goldens
    verified against the extracted 953f09e parser+formatter; see the
    RESULT's mutation-sensitivity section)."""
    notes = dict(mapper_notes(tmp_path))
    note = notes[name]
    assert STRIP(note) == expected_keep
    assert STRIP(note, preserve_beacon_comment=False) == expected_drop
