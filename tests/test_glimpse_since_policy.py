"""Regression lock for the extracted GLIMPSE `since` / timestamp-sort policy.

Background
----------
The GLIMPSE ``since`` recent-tail / curation-cursor transforms (Form A time
window + Form B "new since last curated") plus the shared timestamp-sort
branch-date rule were originally DUPLICATED as byte-for-byte twins across
``server.py`` (cache-sourced paths) and
``api_client_nexus.WorkFlowyClientNexus`` (live-DOM path), because the client
importing from the server would form a client<-server import cycle. GPT-5.5's
audit flagged that duplication as a yellow flag.

They were extracted into the PURE module ``workflowy_mcp.glimpse_since_policy``
(no FastMCP / WebSocket / server globals / client class; imports nothing from
either caller, so no cycle). Both sides now delegate to it. These tests lock
the SUBTLE semantics GPT-5.5 called out so the single implementation cannot
drift:

  * strict ``>`` / ``<`` pivot exclusion,
  * ascending vs descending window semantics (data leading edge, not wall
    clock),
  * undateable branches DROP after a pivot prune,
  * empty-window returns an empty forest (a valid answer),
  * Form-B curated high-water mark counts plain / ``--deprecated`` /
    ``--suppress`` tags (looser than slice membership), and returns None when
    nothing is curated,
  * created (leaf endpoint) vs modified (branch max) branch-date.
"""

import os
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SRC = os.path.join(_REPO_ROOT, "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from workflowy_mcp.glimpse_since_policy import (  # noqa: E402
    parse_since_window,
    branch_timestamp_key,
    reorder_tree_by_timestamp,
    compute_since_window_pivot,
    prune_tree_since,
    compute_curated_high_water_mark,
)

DAY = 86400


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _node(nid, name="", children=None, note=""):
    return {"id": nid, "name": name, "note": note, "children": children or []}


def _cache(entries):
    """entries: {uuid: (createdAt, modifiedAt)} -> cache_by_id dict."""
    out = {}
    for uid, (c, m) in entries.items():
        out[uid] = {"id": uid, "createdAt": c, "modifiedAt": m}
    return out


def _leaf_ids(forest):
    """Collect the uuids of every leaf in a rendered forest (order-agnostic)."""
    ids = set()

    def walk(n):
        kids = [c for c in (n.get("children") or []) if isinstance(c, dict)]
        if not kids:
            ids.add(str(n.get("id")))
            return
        for c in kids:
            walk(c)

    for top in forest or []:
        walk(top)
    return ids


# --------------------------------------------------------------------------
# parse_since_window
# --------------------------------------------------------------------------
def test_parse_since_window_units_and_bare_number():
    assert parse_since_window("1w") == 7 * DAY
    assert parse_since_window("3d") == 3 * DAY
    assert parse_since_window("12h") == 12 * 3600
    assert parse_since_window("90m") == 90 * 60
    assert parse_since_window("45s") == 45
    # bare number => DAYS
    assert parse_since_window("7") == 7 * DAY
    assert parse_since_window("1") == DAY


def test_parse_since_window_bad_tokens_return_none():
    for bad in (None, "", "   ", "abc", "0", "-3d", "d", "1x"):
        assert parse_since_window(bad) is None, bad


# --------------------------------------------------------------------------
# branch_timestamp_key: created (endpoint) vs modified (branch max)
# --------------------------------------------------------------------------
def test_branch_timestamp_key_created_uses_leaf_endpoint():
    cache = _cache({"root": (100, 999), "leaf": (200, 150)})
    branch = [("root", {"id": "root"}), ("leaf", {"id": "leaf"})]
    # created = the LEAF's own createdAt (200), NOT the root's.
    assert branch_timestamp_key(branch, sort_by="created", cache_by_id=cache) == 200


def test_branch_timestamp_key_modified_uses_branch_max():
    cache = _cache({"root": (1, 500), "mid": (1, 900), "leaf": (1, 300)})
    branch = [("root", {}), ("mid", {}), ("leaf", {})]
    # modified = max(modifiedAt) over EVERY node on the branch (900).
    assert branch_timestamp_key(branch, sort_by="modified", cache_by_id=cache) == 900


def test_branch_timestamp_key_none_when_uncached():
    assert branch_timestamp_key(
        [("x", {})], sort_by="created", cache_by_id={}
    ) is None
    assert branch_timestamp_key([], sort_by="created", cache_by_id={}) is None
    assert branch_timestamp_key(
        [("x", {})], sort_by=None, cache_by_id={"x": {"createdAt": 1}}
    ) is None


# --------------------------------------------------------------------------
# compute_since_window_pivot (Form A): data leading edge, asc vs desc
# --------------------------------------------------------------------------
def _flat_forest_created(ids_times):
    """Build a forest of single-node top-level leaves; ids_times: {id: created}."""
    return [_node(i) for i in ids_times]


def test_form_a_pivot_ascending_is_newest_minus_window():
    # three leaves at t=10d, 5d, 1d (created). newest = 10d. window = 1d.
    cache = _cache({"a": (10 * DAY, 0), "b": (5 * DAY, 0), "c": (1 * DAY, 0)})
    forest = [_node("a"), _node("b"), _node("c")]
    piv = compute_since_window_pivot(
        forest, window_seconds=DAY, sort_by="created", direction="asc",
        cache_by_id=cache,
    )
    assert piv == 10 * DAY - DAY  # newest (10d) - window (1d) == 9d


def test_form_a_pivot_descending_is_oldest_plus_window():
    cache = _cache({"a": (10 * DAY, 0), "b": (5 * DAY, 0), "c": (1 * DAY, 0)})
    forest = [_node("a"), _node("b"), _node("c")]
    piv = compute_since_window_pivot(
        forest, window_seconds=DAY, sort_by="created", direction="desc",
        cache_by_id=cache,
    )
    assert piv == 1 * DAY + DAY  # oldest (1d) + window (1d) == 2d


def test_form_a_pivot_none_when_no_dateable_branch():
    forest = [_node("a"), _node("b")]
    assert compute_since_window_pivot(
        forest, window_seconds=DAY, sort_by="created", direction="asc",
        cache_by_id={},
    ) is None


# --------------------------------------------------------------------------
# prune_tree_since: strict >, undateable-drop, empty-window
# --------------------------------------------------------------------------
def test_prune_ascending_keeps_strictly_greater_pivot_excluded():
    # created: a=9d (== pivot), b=10d (> pivot), c=1d (< pivot).
    cache = _cache({"a": (9 * DAY, 0), "b": (10 * DAY, 0), "c": (1 * DAY, 0)})
    forest = [_node("a"), _node("b"), _node("c")]
    pruned = prune_tree_since(
        forest, pivot_ts=9 * DAY, sort_by="created", direction="asc",
        cache_by_id=cache,
    )
    # STRICT >: a (== pivot) is EXCLUDED; only b survives.
    assert _leaf_ids(pruned) == {"b"}


def test_prune_descending_keeps_strictly_less_pivot():
    cache = _cache({"a": (9 * DAY, 0), "b": (10 * DAY, 0), "c": (1 * DAY, 0)})
    forest = [_node("a"), _node("b"), _node("c")]
    pruned = prune_tree_since(
        forest, pivot_ts=9 * DAY, sort_by="created", direction="desc",
        cache_by_id=cache,
    )
    # STRICT <: only c (1d) is strictly below 9d; a (== pivot) excluded.
    assert _leaf_ids(pruned) == {"c"}


def test_prune_drops_undateable_branch():
    # b has no cache entry -> its branch date is unresolvable -> DROPPED even
    # though the pivot would otherwise be permissive.
    cache = _cache({"a": (10 * DAY, 0)})
    forest = [_node("a"), _node("b")]
    pruned = prune_tree_since(
        forest, pivot_ts=1 * DAY, sort_by="created", direction="asc",
        cache_by_id=cache,
    )
    assert _leaf_ids(pruned) == {"a"}


def test_prune_empty_window_returns_empty_forest():
    # pivot beyond the newest branch -> nothing strictly greater -> [].
    cache = _cache({"a": (5 * DAY, 0), "b": (2 * DAY, 0)})
    forest = [_node("a"), _node("b")]
    pruned = prune_tree_since(
        forest, pivot_ts=100 * DAY, sort_by="created", direction="asc",
        cache_by_id=cache,
    )
    assert pruned == []


def test_prune_noop_when_no_pivot_or_no_sort():
    forest = [_node("a")]
    cache = _cache({"a": (1, 0)})
    # pivot None -> input returned unchanged.
    assert prune_tree_since(
        forest, pivot_ts=None, sort_by="created", direction="asc",
        cache_by_id=cache,
    ) is forest
    # sort_by None -> input returned unchanged.
    assert prune_tree_since(
        forest, pivot_ts=5, sort_by=None, direction="asc", cache_by_id=cache,
    ) is forest


def test_prune_keeps_ancestor_spine_of_surviving_leaf():
    # root -> [old_leaf, new_leaf]; only new_leaf is beyond the pivot. The
    # shared ancestor (root) must survive to connect it.
    cache = _cache({
        "root": (0, 0),
        "old": (1 * DAY, 0),
        "new": (10 * DAY, 0),
    })
    forest = [_node("root", children=[_node("old"), _node("new")])]
    pruned = prune_tree_since(
        forest, pivot_ts=5 * DAY, sort_by="created", direction="asc",
        cache_by_id=cache,
    )
    assert _leaf_ids(pruned) == {"new"}
    # root is retained as the connective ancestor (single top-level node).
    assert len(pruned) == 1 and str(pruned[0]["id"]) == "root"


# --------------------------------------------------------------------------
# reorder_tree_by_timestamp: sanity (identity passthrough + ordering)
# --------------------------------------------------------------------------
def test_reorder_identity_passthrough_when_no_sort():
    forest = [_node("a"), _node("b")]
    assert reorder_tree_by_timestamp(
        forest, sort_by=None, direction="asc", cache_by_id={}
    ) is forest


def test_reorder_created_ascending_orders_top_level_leaves():
    cache = _cache({"a": (30, 0), "b": (10, 0), "c": (20, 0)})
    forest = [_node("a"), _node("b"), _node("c")]
    out = reorder_tree_by_timestamp(
        forest, sort_by="created", direction="asc", cache_by_id=cache
    )
    assert [str(n["id"]) for n in out] == ["b", "c", "a"]  # 10, 20, 30


# --------------------------------------------------------------------------
# compute_curated_high_water_mark (Form B): predicate injection
# --------------------------------------------------------------------------
def _prefix_curated_predicate(prefixes):
    """Mimic node_is_curated_for_prefixes: True iff name/note carries a tag
    starting with any active prefix (INCLUDING --deprecated/--suppress
    variants, which still startswith the base)."""
    def pred(name, note):
        text = f"{name or ''} {note or ''}"
        toks = [t for t in text.split() if t.startswith("#")]
        for t in toks:
            base = t[1:]
            for p in prefixes:
                if base.startswith(p):
                    return True
        return False
    return pred


def _tree_with_parents(edges, cache):
    """Attach parent_id to cache nodes per `edges` {child: parent}."""
    for child, parent in edges.items():
        cache[child]["parent_id"] = parent
    return cache


def test_form_b_high_water_mark_counts_plain_deprecated_suppress():
    # root(no tag) -> n1(#topic), n2(#topic--deprecated), n3(#topic--suppress),
    # n4(untagged). created times ascending. The high-water mark (ascending)
    # must be the MAX created among the three CURATED nodes (n3=30), NOT n4=40
    # (untagged) and NOT the root.
    cache = _cache({
        "root": (0, 0),
        "n1": (10, 0),
        "n2": (20, 0),
        "n3": (30, 0),
        "n4": (40, 0),
    })
    cache["n1"]["name"] = "one #topic"
    cache["n2"]["name"] = "two #topic--deprecated"
    cache["n3"]["name"] = "three #topic--suppress"
    cache["n4"]["name"] = "four plain"
    _tree_with_parents(
        {"n1": "root", "n2": "root", "n3": "root", "n4": "root"}, cache
    )
    hwm = compute_curated_high_water_mark(
        cache_by_id=cache,
        root_uuid="root",
        curated_predicate=_prefix_curated_predicate(["topic"]),
        sort_by="created",
        direction="asc",
    )
    assert hwm == 30  # n3 (#topic--suppress) is the most-recent CURATED node


def test_form_b_high_water_mark_descending_is_min_curated():
    cache = _cache({"root": (0, 0), "n1": (10, 0), "n2": (30, 0)})
    cache["n1"]["name"] = "a #topic"
    cache["n2"]["name"] = "b #topic"
    _tree_with_parents({"n1": "root", "n2": "root"}, cache)
    hwm = compute_curated_high_water_mark(
        cache_by_id=cache,
        root_uuid="root",
        curated_predicate=_prefix_curated_predicate(["topic"]),
        sort_by="created",
        direction="desc",
    )
    assert hwm == 10  # descending -> MIN curated created


def test_form_b_none_when_nothing_curated():
    cache = _cache({"root": (0, 0), "n1": (10, 0)})
    cache["n1"]["name"] = "untagged leaf"
    _tree_with_parents({"n1": "root"}, cache)
    hwm = compute_curated_high_water_mark(
        cache_by_id=cache,
        root_uuid="root",
        curated_predicate=_prefix_curated_predicate(["topic"]),
        sort_by="created",
        direction="asc",
    )
    assert hwm is None


def test_form_b_none_when_root_missing_or_no_sort():
    cache = _cache({"root": (0, 0)})
    assert compute_curated_high_water_mark(
        cache_by_id=cache, root_uuid="nope",
        curated_predicate=_prefix_curated_predicate(["topic"]),
        sort_by="created", direction="asc",
    ) is None
    assert compute_curated_high_water_mark(
        cache_by_id=cache, root_uuid="root",
        curated_predicate=_prefix_curated_predicate(["topic"]),
        sort_by=None, direction="asc",
    ) is None
