"""Acceptance tests for the zoom-inside-source-file root-regime seed.

Background
----------
The unified Markdown-preview composer
``WorkFlowyClientNexus._build_markdown_preview_from_tree`` (shared by both
``as_markdown`` GLIMPSE and the docked Markdown modal) decides a node's
file-context regime by threading an ``in_non_md_file`` flag DOWN the visible
tree it is handed. That threading is correct for every Cartographer file
boundary that occurs WITHIN the received tree (each such boundary is itself a
visible node and re-seeds its descendants) -- but it is blind to a non-Markdown
FILE ancestor ABOVE the received root. When the docked modal / a GLIMPSE is
zoomed STRICTLY INSIDE a source file (e.g. ``foo.py``), that file's FILE node is
absent from the sent tree, so the walk historically defaulted the root to
plain/unmapped and WRONGLY promoted source-code ``#``-comment notes to Markdown
headings (emitted UNFENCED).

The fix adds a ``root_in_non_md_file`` seed to the composer, computed by the
caller from the canonical, zoom-proof ``_classify_node_map_state`` over the
/nodes-export cache (which has the full ancestor chain regardless of zoom),
surfaced through the shared helper
``WorkFlowyClientNexus._root_in_non_md_file_from_cache``. Seeding only the ROOT
is provably sufficient because in-tree threading is only ever wrong at the root.

These tests assert: the bug reproduces unseeded; the seed fixes it on the root
AND on siblings; a visible ``.md`` boundary inside the seeded source subtree
still re-seeds correctly; the seed is a no-op when the file node is visible
(Case A); the genuine markdown-content promotion feature still works; and the
shared cache-classification helper returns the right verdict across regimes.
"""
import os
import sys

import pytest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SRC = os.path.join(_REPO_ROOT, "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from workflowy_mcp.client.api_client_nexus import (  # noqa: E402
    WorkFlowyClientNexus as W,
)


# A tree zoomed STRICTLY INSIDE foo.py: the .py FILE node is NOT present.
# The root and a sibling both carry source-code '#'-comment notes; a nested
# .md FILE node carries a genuine Markdown heading.
ZOOM_INSIDE_PY = [
    {
        "id": "r",
        "name": "def outer()",
        "note": "# srccomment\nx=1",
        "children": [
            {
                "id": "mdfile",
                "name": "doc.md",
                "note": "Path: doc.md",
                "children": [
                    {
                        "id": "h",
                        "name": "Real Heading",
                        "note": "MD_PATH:\n# Real Heading\n---\nbody text",
                    }
                ],
            },
            {
                "id": "sib",
                "name": "def sibling()",
                "note": "## another comment",
                "children": [],
            },
        ],
    }
]


def _fake_cache(nodes):
    return {str(n["id"]): n for n in nodes}


def test_unseeded_reproduces_the_bug():
    """Without the seed, source '#'-comment notes are mis-promoted (unfenced)."""
    out = W._build_markdown_preview_from_tree(ZOOM_INSIDE_PY, suppress_metadata=True)
    assert "# srccomment" in out
    assert "```text\n# srccomment" not in out
    assert "## another comment" in out
    assert "```text\n## another comment" not in out


def test_seeded_fences_source_comments_on_root_and_sibling():
    """root_in_non_md_file=True fences source '#'-comment notes everywhere."""
    out = W._build_markdown_preview_from_tree(
        ZOOM_INSIDE_PY, suppress_metadata=True, root_in_non_md_file=True
    )
    assert "```text\n# srccomment\n```" in out
    assert "```text\n## another comment\n```" in out


def test_seeded_in_tree_md_boundary_still_reseeds():
    """A visible .md FILE node inside the seeded source subtree re-seeds, so its
    real Markdown heading renders as a real heading (not fenced)."""
    out = W._build_markdown_preview_from_tree(
        ZOOM_INSIDE_PY, suppress_metadata=True, root_in_non_md_file=True
    )
    assert "# doc.md" in out
    assert "# Real Heading" in out
    assert "```text\n# Real Heading" not in out


def test_case_a_visible_file_node_makes_seed_a_noop():
    """When the .py FILE node IS in the tree (Case A), threading is already
    correct and the seed is a no-op: seeded output == default output."""
    case_a = [
        {
            "id": "f",
            "name": "py-file",
            "note": "Path: foo.py",
            "children": [
                {
                    "id": "r",
                    "name": "def outer()",
                    "note": "# srccomment\nx=1",
                    "children": [],
                }
            ],
        }
    ]
    default = W._build_markdown_preview_from_tree(case_a, suppress_metadata=True)
    seeded = W._build_markdown_preview_from_tree(
        case_a, suppress_metadata=True, root_in_non_md_file=True
    )
    assert "```text\n# srccomment\n```" in default
    assert default == seeded


def test_genuine_markdown_content_node_still_promoted():
    """No regression: a real markdown-content node OUTSIDE any source file is
    still promoted to a real heading when unseeded (the feature still works)."""
    md_content = [
        {
            "id": "note1",
            "name": "My Note",
            "note": "# Real MD Heading\n\nSome prose.",
            "children": [],
        }
    ]
    out = W._build_markdown_preview_from_tree(md_content, suppress_metadata=True)
    assert "# Real MD Heading" in out
    assert "```text\n# Real MD Heading" not in out


@pytest.mark.parametrize(
    "label, cache, root_id, expected",
    [
        (
            "inside .py -> True",
            _fake_cache(
                [
                    {"id": "filenode", "note": "Path: foo.py", "parent_id": None},
                    {"id": "r", "note": "# srccomment", "parent_id": "filenode"},
                ]
            ),
            "r",
            True,
        ),
        (
            "inside .md -> False",
            _fake_cache(
                [
                    {"id": "filenode", "note": "Path: doc.md", "parent_id": None},
                    {"id": "h", "note": "MD_PATH:\n# H\n---", "parent_id": "filenode"},
                ]
            ),
            "h",
            False,
        ),
        (
            "the .py FILE node itself (state=file) -> False",
            _fake_cache(
                [
                    {"id": "filenode", "note": "Path: foo.py", "parent_id": None},
                ]
            ),
            "filenode",
            False,
        ),
        (
            "inside a folder (no file) -> False",
            _fake_cache(
                [
                    {"id": "root", "note": "Root: E:/repo", "parent_id": None},
                    {"id": "sub", "note": "", "parent_id": "root"},
                ]
            ),
            "sub",
            False,
        ),
        (
            "unmapped -> False",
            _fake_cache(
                [
                    {"id": "x", "note": "", "parent_id": None},
                    {"id": "y", "note": "plain", "parent_id": "x"},
                ]
            ),
            "y",
            False,
        ),
    ],
)
def test_root_in_non_md_file_from_cache(label, cache, root_id, expected):
    assert W._root_in_non_md_file_from_cache(root_id, cache) is expected


def test_root_in_non_md_file_from_cache_failsoft():
    """Empty cache / None root -> False (fail-soft to prior behavior)."""
    assert W._root_in_non_md_file_from_cache("r", {}) is False
    assert W._root_in_non_md_file_from_cache(None, {"r": {"id": "r"}}) is False
