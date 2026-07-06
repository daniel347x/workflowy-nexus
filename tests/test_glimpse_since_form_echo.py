"""Regression lock for the GLIMPSE `since_applied` observability echo (Form B).

Background (GPT-5.5 audit point #2)
-----------------------------------
Every cache-sourced GLIMPSE response carries a small ``since_applied`` block --
the agent-facing record of WHICH `since` form fired and WHAT pivot it chose.
The shared render tail (``server._render_cache_subtree_glimpse``) used to infer
"this is Form B (curated)" purely from ``since_pivot_ts is not None``. But the
Form-B curation cursor legitimately produces a ``None`` pivot when NOTHING under
the root is curated yet (the whole subtree is then the uncurated tail). In that
case the old code mis-echoed ``form: window`` / ``form: null`` even though the
caller asked for ``since="curated"``.

The fix threads an EXPLICIT ``since_form`` into the tail so the echo always
reports the requested form honestly, even when the pivot is None. These tests
lock all three scenarios.

The tail's only external dependency is ``server.get_client()`` (used for the
pure/stateless composer + timestamp helpers), so we install a real
``WorkFlowyClientNexus`` as the client -- no network is touched.
"""

import os
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SRC = os.path.join(_REPO_ROOT, "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

import workflowy_mcp.server as srv  # noqa: E402
from workflowy_mcp.client.api_client_nexus import WorkFlowyClientNexus  # noqa: E402
from workflowy_mcp.cache_render_spec import RenderProjectionSpec  # noqa: E402

DAY = 86400


def _install_stub_client():
    """Install a real (stateless-composer) client so the tail can render."""
    # WorkFlowyClientNexus needs no live connection for the pure composer /
    # timestamp helpers the tail calls (_reorder_tree_by_timestamp,
    # _root_in_non_md_file_from_cache, _build_markdown_preview_from_tree). We
    # instantiate bypassing __init__ to avoid any network/config setup.
    client = object.__new__(WorkFlowyClientNexus)
    srv._client = client
    return client


def _cache(entries):
    out = {}
    for uid, (c, m) in entries.items():
        out[uid] = {"id": uid, "createdAt": c, "modifiedAt": m}
    return out


def _node(nid, name="", children=None):
    return {"id": nid, "name": name, "note": "", "children": children or []}


def _run(final_subtree, cache_by_id, *, since=None, **kw):
    """Drive the spec-driven shared tail.

    The tail is now SPEC-DRIVEN: every render-request KNOB (as_markdown / sort /
    since / headings_only / root_uuid) is read off the ONE opaque
    RenderProjectionSpec, never from scalar params. So this helper builds a
    raw_root spec carrying those knobs (root overridden to the subtree root, as
    a real originating surface would after resolution) and passes it in.
    ``since`` is a spec VIEW knob (threaded into the spec); ``since_pivot_ts`` /
    ``since_form`` remain tail kwargs (derived facts, not primary-key fields).
    """
    _install_stub_client()
    spec = RenderProjectionSpec.normalize_from_glimpse_args(
        root_uuid=str(final_subtree.get("id")),
        as_markdown=True,
        sort_by="created",
        sort_direction="asc",
        since=(since or ""),
    ).with_overrides(root_uuid=str(final_subtree.get("id")))
    return srv._render_cache_subtree_glimpse(
        spec=spec,
        final_subtree=final_subtree,
        cache_by_id=cache_by_id,
        output_file=None,
        source_meta={"_source": "test"},
        **kw,
    )


def test_form_b_echo_when_curated_pivot_present():
    # root -> [old, new]; a curated pivot at old's date (10d) is supplied.
    cache = _cache({"root": (0, 0), "old": (10 * DAY, 0), "new": (20 * DAY, 0)})
    subtree = _node("root", children=[_node("old"), _node("new")])
    res = _run(
        subtree, cache,
        since="curated", since_pivot_ts=10 * DAY, since_form="curated",
    )
    assert res["success"] is True
    assert res["since_applied"]["form"] == "curated"
    assert res["since_applied"]["pivot_ts"] == 10 * DAY


def test_form_b_echo_honest_when_nothing_curated_yet():
    # since="curated" but the caller found NO curated node -> pivot None. The
    # echo must STILL say form="curated" (the bug fix), not window/None, and the
    # whole subtree is returned unpruned (all of it is the uncurated tail).
    cache = _cache({"root": (0, 0), "a": (10 * DAY, 0), "b": (20 * DAY, 0)})
    subtree = _node("root", children=[_node("a"), _node("b")])
    res = _run(
        subtree, cache,
        since="curated", since_pivot_ts=None, since_form="curated",
    )
    assert res["success"] is True
    assert res["since_applied"]["form"] == "curated"          # HONEST form
    assert res["since_applied"]["pivot_ts"] is None
    assert "note" in res["since_applied"]                     # explains no-prune
    # Not empty: the whole subtree is the uncurated tail.
    assert not res.get("empty_window")


def test_form_a_echo_window_unchanged():
    # A plain time window still echoes form="window" (no since_form supplied),
    # confirming the fix did not disturb Form A.
    cache = _cache({"root": (0, 0), "old": (1 * DAY, 0), "new": (20 * DAY, 0)})
    subtree = _node("root", children=[_node("old"), _node("new")])
    res = _run(subtree, cache, since="5d")  # window; no since_form / pivot
    assert res["success"] is True
    assert res["since_applied"]["form"] == "window"
    # window pivot = newest (20d) - 5d = 15d
    assert res["since_applied"]["pivot_ts"] == 20 * DAY - 5 * DAY


def test_backcompat_bare_pivot_without_since_form_still_curated():
    # A caller that still passes a bare Form-B pivot with no since_form is
    # treated as curated (the prior inference is preserved).
    cache = _cache({"root": (0, 0), "old": (10 * DAY, 0), "new": (20 * DAY, 0)})
    subtree = _node("root", children=[_node("old"), _node("new")])
    res = _run(subtree, cache, since="curated", since_pivot_ts=10 * DAY)
    assert res["since_applied"]["form"] == "curated"
    assert res["since_applied"]["pivot_ts"] == 10 * DAY
