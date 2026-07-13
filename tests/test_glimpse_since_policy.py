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
    parse_since_item_count,
    is_item_count_token,
    collect_leaf_branches,
    branch_timestamp_key,
    reorder_tree_by_timestamp,
    compute_since_window_pivot,
    prune_tree_since,
    prune_tree_to_last_leaf_count,
    apply_since_to_forest,
    classify_since_token,
    compute_curated_high_water_mark,
    SinceSpec,
    _canonicalize_since,
    since_to_wire,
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
    # DECOUPLE: the pivot AXIS is the SINCE object's own axis, passed as
    # axis=/axis_direction= (no longer the presentation sort_by/direction).
    cache = _cache({"a": (10 * DAY, 0), "b": (5 * DAY, 0), "c": (1 * DAY, 0)})
    forest = [_node("a"), _node("b"), _node("c")]
    piv = compute_since_window_pivot(
        forest, window_seconds=DAY, axis="created", axis_direction="asc",
        cache_by_id=cache,
    )
    assert piv == 10 * DAY - DAY  # newest (10d) - window (1d) == 9d


def test_form_a_pivot_descending_is_oldest_plus_window():
    cache = _cache({"a": (10 * DAY, 0), "b": (5 * DAY, 0), "c": (1 * DAY, 0)})
    forest = [_node("a"), _node("b"), _node("c")]
    piv = compute_since_window_pivot(
        forest, window_seconds=DAY, axis="created", axis_direction="desc",
        cache_by_id=cache,
    )
    assert piv == 1 * DAY + DAY  # oldest (1d) + window (1d) == 2d


def test_form_a_pivot_none_when_no_dateable_branch():
    forest = [_node("a"), _node("b")]
    assert compute_since_window_pivot(
        forest, window_seconds=DAY, axis="created", axis_direction="asc",
        cache_by_id={},
    ) is None


# --------------------------------------------------------------------------
# prune_tree_since: strict >, undateable-drop, empty-window
# --------------------------------------------------------------------------
def test_prune_ascending_keeps_strictly_greater_pivot_excluded():
    # created: a=9d (== pivot), b=10d (> pivot), c=1d (< pivot).
    # DECOUPLE: the FILTER axis is axis=/axis_direction= (the SINCE object's);
    # sort_by/direction is the PRESENTATION order for the re-merge only.
    cache = _cache({"a": (9 * DAY, 0), "b": (10 * DAY, 0), "c": (1 * DAY, 0)})
    forest = [_node("a"), _node("b"), _node("c")]
    pruned = prune_tree_since(
        forest, pivot_ts=9 * DAY, axis="created", axis_direction="asc",
        sort_by="created", direction="asc", cache_by_id=cache,
    )
    # STRICT >: a (== pivot) is EXCLUDED; only b survives.
    assert _leaf_ids(pruned) == {"b"}


def test_prune_descending_keeps_strictly_less_pivot():
    cache = _cache({"a": (9 * DAY, 0), "b": (10 * DAY, 0), "c": (1 * DAY, 0)})
    forest = [_node("a"), _node("b"), _node("c")]
    pruned = prune_tree_since(
        forest, pivot_ts=9 * DAY, axis="created", axis_direction="desc",
        sort_by="created", direction="desc", cache_by_id=cache,
    )
    # STRICT <: only c (1d) is strictly below 9d; a (== pivot) excluded.
    assert _leaf_ids(pruned) == {"c"}


def test_prune_drops_undateable_branch():
    # b has no cache entry -> its branch date is unresolvable -> DROPPED even
    # though the pivot would otherwise be permissive.
    cache = _cache({"a": (10 * DAY, 0)})
    forest = [_node("a"), _node("b")]
    pruned = prune_tree_since(
        forest, pivot_ts=1 * DAY, axis="created", axis_direction="asc",
        sort_by="created", direction="asc", cache_by_id=cache,
    )
    assert _leaf_ids(pruned) == {"a"}


def test_prune_empty_window_returns_empty_forest():
    # pivot beyond the newest branch -> nothing strictly greater -> [].
    cache = _cache({"a": (5 * DAY, 0), "b": (2 * DAY, 0)})
    forest = [_node("a"), _node("b")]
    pruned = prune_tree_since(
        forest, pivot_ts=100 * DAY, axis="created", axis_direction="asc",
        sort_by="created", direction="asc", cache_by_id=cache,
    )
    assert pruned == []


def test_prune_noop_when_no_pivot_or_no_axis():
    # DECOUPLE: the FILTER's guard is now on the AXIS, not the presentation
    # sort. pivot None -> no-op; axis absent -> no-op.
    forest = [_node("a")]
    cache = _cache({"a": (1, 0)})
    # pivot None -> input returned unchanged.
    assert prune_tree_since(
        forest, pivot_ts=None, axis="created", axis_direction="asc",
        sort_by="created", direction="asc", cache_by_id=cache,
    ) is forest
    # axis absent (None) -> input returned unchanged.
    assert prune_tree_since(
        forest, pivot_ts=5, axis=None, axis_direction="asc",
        sort_by="created", direction="asc", cache_by_id=cache,
    ) is forest


def test_prune_filters_on_axis_even_with_no_presentation_sort():
    # THE DECOUPLE PAYOFF at the prune level: a window filter runs on the SINCE
    # axis EVEN WHEN sort_by=None (document order). Previously the old
    # 'sort_by not in (created,modified)' guard would have no-op'd this.
    cache = _cache({"a": (9 * DAY, 0), "b": (10 * DAY, 0), "c": (1 * DAY, 0)})
    forest = [_node("a"), _node("b"), _node("c")]
    pruned = prune_tree_since(
        forest, pivot_ts=9 * DAY, axis="created", axis_direction="asc",
        sort_by=None, direction="asc", cache_by_id=cache,
    )
    # Membership still computed on the axis (only b > 9d), and the surviving
    # branch keeps DOCUMENT order (no presentation reorder applied).
    assert _leaf_ids(pruned) == {"b"}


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
        forest, pivot_ts=5 * DAY, axis="created", axis_direction="asc",
        sort_by="created", direction="asc", cache_by_id=cache,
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
        axis="created",
        axis_direction="asc",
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
        axis="created",
        axis_direction="desc",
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
        axis="created",
        axis_direction="asc",
    )
    assert hwm is None


def test_form_b_none_when_root_missing_or_no_axis():
    cache = _cache({"root": (0, 0)})
    assert compute_curated_high_water_mark(
        cache_by_id=cache, root_uuid="nope",
        curated_predicate=_prefix_curated_predicate(["topic"]),
        axis="created", axis_direction="asc",
    ) is None
    # DECOUPLE: the guard is now on the AXIS (not the presentation sort). An
    # absent axis (None) -> None.
    assert compute_curated_high_water_mark(
        cache_by_id=cache, root_uuid="root",
        curated_predicate=_prefix_curated_predicate(["topic"]),
        axis=None, axis_direction="asc",
    ) is None


# --------------------------------------------------------------------------
# Form C: item-count token grammar (`last N`)
# --------------------------------------------------------------------------
def test_parse_item_count_well_formed():
    assert parse_since_item_count("last 10") == 10
    assert parse_since_item_count("last 1") == 1
    assert parse_since_item_count("LAST 25") == 25          # case-insensitive
    assert parse_since_item_count("  last   7  ") == 7      # whitespace-tolerant
    assert parse_since_item_count("last 3 items") == 3      # optional 'items'
    assert parse_since_item_count("last 1 item") == 1       # optional 'item'


def test_parse_item_count_rejects_malformed():
    for bad in (
        None, "", "   ", "last", "last ", "last 0", "last -1",
        "last banana", "last 3 bananas", "last 3 items now", "lastly 3",
        "10", "1w", "curated",
    ):
        assert parse_since_item_count(bad) is None, bad


def test_is_item_count_token_routing():
    # These START the item-count family (route to item-count grammar).
    assert is_item_count_token("last 10") is True
    assert is_item_count_token("LAST 10") is True
    assert is_item_count_token("last banana") is True     # bad-but-mine
    assert is_item_count_token("  last 3 items ") is True
    # Bare 'last' is item-count-family too: the user meant 'last N' and forgot
    # N, so it must route to the item-count grammar and fail as a MALFORMED
    # item count (a clear 'use last N' message), NOT silently fall through to
    # the window parser (which would emit a confusing 'bad window' error).
    assert is_item_count_token("last") is True            # keyword alone => malformed count
    assert parse_since_item_count("last") is None         # ...and parses to a loud error
    # These are NOT item-count tokens (fall through to the window grammar).
    assert is_item_count_token("lastly") is False
    assert is_item_count_token("7") is False
    assert is_item_count_token("1w") is False
    assert is_item_count_token("curated") is False
    assert is_item_count_token(None) is False


# --------------------------------------------------------------------------
# collect_leaf_branches: the shared leaf definition
# --------------------------------------------------------------------------
def test_collect_leaf_branches_counts_only_visible_leaves():
    # root -> [p (has 2 kids), q (leaf)]; p -> [x, y]. Leaves: x, y, q (3).
    forest = [_node("root", children=[
        _node("p", children=[_node("x"), _node("y")]),
        _node("q"),
    ])]
    branches = collect_leaf_branches(forest)
    leaves = [b[-1][0] for b in branches]
    assert leaves == ["x", "y", "q"]     # DFS/document order preserved


# --------------------------------------------------------------------------
# prune_tree_to_last_leaf_count (Form C): tail selection, no sort needed
# --------------------------------------------------------------------------
def test_item_count_keeps_last_n_leaves_document_order():
    forest = [_node("a"), _node("b"), _node("c"), _node("d")]
    pruned = prune_tree_to_last_leaf_count(forest, count=2)
    # last 2 in document order = c, d.
    assert _leaf_ids(pruned) == {"c", "d"}


def test_item_count_counts_grandchildren_leaves_not_children():
    # The user's worked example: one child subtree with many grand-leaves
    # 'uses up' the count via its LEAVES. root -> [big, m, n]; big has 3 leaves.
    # Leaves in order: g1, g2, g3, m, n (5). 'last 3' => g3, m, n.
    forest = [_node("root", children=[
        _node("big", children=[_node("g1"), _node("g2"), _node("g3")]),
        _node("m"),
        _node("n"),
    ])]
    pruned = prune_tree_to_last_leaf_count(forest, count=3)
    assert _leaf_ids(pruned) == {"g3", "m", "n"}
    # 'big' survives as the connective ancestor of g3.
    top = pruned[0]
    assert str(top["id"]) == "root"
    big = next(c for c in top["children"] if str(c["id"]) == "big")
    assert _leaf_ids([big]) == {"g3"}


def test_item_count_n_ge_leafcount_returns_whole_forest_unchanged():
    forest = [_node("a"), _node("b")]
    # N == leaf count and N > leaf count both return the input unchanged
    # (by identity -- no rebuild).
    assert prune_tree_to_last_leaf_count(forest, count=2) is forest
    assert prune_tree_to_last_leaf_count(forest, count=99) is forest


def test_item_count_respects_input_order_after_a_sort():
    # Item-count does NOT re-sort; it trusts the CURRENT order. Simulate an
    # already-descending order (b, a) and 'last 1' -> keeps a (the tail).
    forest = [_node("b"), _node("a")]
    pruned = prune_tree_to_last_leaf_count(forest, count=1)
    assert _leaf_ids(pruned) == {"a"}


def test_item_count_zero_or_empty_edge_cases():
    assert prune_tree_to_last_leaf_count([], count=5) == []
    assert prune_tree_to_last_leaf_count(None, count=5) is None
    assert prune_tree_to_last_leaf_count([_node("a")], count=0) == []


# --------------------------------------------------------------------------
# apply_since_to_forest: the single orchestrator (form routing + echo)
# --------------------------------------------------------------------------
def test_apply_since_blank_token_is_clean_passthrough():
    forest = [_node("a")]
    out, applied, err = apply_since_to_forest(
        forest, since_token="", sort_by=None, direction="asc", cache_by_id={},
    )
    assert out is forest and applied is None and err is None
    out, applied, err = apply_since_to_forest(
        forest, since_token=None, sort_by="created", direction="asc",
        cache_by_id={},
    )
    assert out is forest and applied is None and err is None


def test_apply_since_item_count_needs_no_sort():
    forest = [_node("a"), _node("b"), _node("c")]
    out, applied, err = apply_since_to_forest(
        forest, since_token="last 2", sort_by=None, direction="asc",
        cache_by_id={},
    )
    assert err is None
    assert applied == {"form": "item_count", "count": 2}
    assert _leaf_ids(out) == {"b", "c"}


def test_apply_since_item_count_malformed_is_loud_error():
    forest = [_node("a")]
    out, applied, err = apply_since_to_forest(
        forest, since_token="last banana", sort_by=None, direction="asc",
        cache_by_id={},
    )
    assert out is forest and applied is None
    assert err is not None and "item count" in err


def test_apply_since_window_works_without_presentation_sort_document_order():
    # THE PAYOFF TEST (orchestrator level): a WINDOW `since` with sort_by=None
    # (document order) is NO LONGER rejected -- the SINCE object carries its own
    # created/asc axis, so membership is computed and the surviving branches are
    # returned in DOCUMENT ORDER. (Previously this raised 'requires an active
    # sort'.)
    cache = _cache({"a": (10 * DAY, 0), "b": (1 * DAY, 0)})
    forest = [_node("a"), _node("b")]
    out, applied, err = apply_since_to_forest(
        forest, since_token="1d", sort_by=None, direction="asc",
        cache_by_id=cache,
    )
    assert err is None
    assert applied["form"] == "window"
    assert applied["pivot_ts"] == 10 * DAY - DAY
    assert _leaf_ids(out) == {"a"}      # only a (10d) > pivot 9d, on the axis


def test_apply_since_window_fires_with_sort():
    cache = _cache({"a": (10 * DAY, 0), "b": (1 * DAY, 0)})
    forest = [_node("a"), _node("b")]
    out, applied, err = apply_since_to_forest(
        forest, since_token="1d", sort_by="created", direction="asc",
        cache_by_id=cache,
    )
    assert err is None
    assert applied["form"] == "window"
    assert applied["pivot_ts"] == 10 * DAY - DAY
    assert _leaf_ids(out) == {"a"}      # only a (10d) is > pivot 9d


def test_apply_since_curated_uses_injected_pivot():
    cache = _cache({"a": (10 * DAY, 0), "b": (1 * DAY, 0)})
    forest = [_node("a"), _node("b")]
    out, applied, err = apply_since_to_forest(
        forest, since_token="curated", sort_by="created", direction="asc",
        cache_by_id=cache, curated_pivot_ts=5 * DAY,
    )
    assert err is None
    assert applied == {"form": "curated", "pivot_ts": 5 * DAY}
    assert _leaf_ids(out) == {"a"}      # only a (10d) > 5d cursor


def test_apply_since_curated_none_pivot_is_honest_noop():
    forest = [_node("a"), _node("b")]
    out, applied, err = apply_since_to_forest(
        forest, since_token="curated", sort_by="created", direction="asc",
        cache_by_id={}, curated_pivot_ts=None,
    )
    assert err is None
    assert applied["form"] == "curated" and applied["pivot_ts"] is None
    assert "note" in applied
    assert out is forest              # no prune (whole subtree is the tail)


# --------------------------------------------------------------------------
# classify_since_token: the SHARED rule set (upstream guard + apply both use)
# --------------------------------------------------------------------------
def test_classify_blank_is_no_since():
    for blank in (None, "", "   "):
        c = classify_since_token(blank)
        assert c == {
            "form": None, "requires_axis": False,
            "requires_slice_group": False, "error": None,
        }, blank


def test_classify_item_count_no_preconditions():
    c = classify_since_token("last 10")
    assert c["form"] == "item_count"
    assert c["requires_axis"] is False
    assert c["requires_slice_group"] is False
    assert c["error"] is None


def test_classify_item_count_malformed_reports_error():
    c = classify_since_token("last banana")
    assert c["form"] == "item_count"      # routed to the item-count family
    assert c["error"] is not None and "item count" in c["error"]


def test_classify_window_requires_axis_only():
    # DECOUPLE: requires_sort -> requires_axis (same truth VALUE, new meaning:
    # 'needs a timestamp axis', which the SinceSpec always supplies).
    c = classify_since_token("1w")
    assert c["form"] == "window"
    assert c["requires_axis"] is True
    assert c["requires_slice_group"] is False
    assert c["error"] is None


def test_classify_window_malformed_reports_error():
    c = classify_since_token("1x")
    assert c["form"] == "window"
    assert c["error"] is not None


def test_classify_curated_requires_axis_and_slice_group():
    c = classify_since_token("curated")
    assert c["form"] == "curated"
    assert c["requires_axis"] is True
    assert c["requires_slice_group"] is True
    assert c["error"] is None


# --------------------------------------------------------------------------
# SinceSpec + the four-function READ/WRITE (the opaque `since` object)
# --------------------------------------------------------------------------
def test_canonicalize_since_string_forms():
    # window
    s = _canonicalize_since("1w")
    assert s == SinceSpec(form="window", window_seconds=7 * DAY,
                          axis="created", direction="asc")
    # bare number => days
    assert _canonicalize_since("7").window_seconds == 7 * DAY
    # item_count
    assert _canonicalize_since("last 10") == SinceSpec(form="item_count", count=10)
    # curated
    assert _canonicalize_since("curated") == SinceSpec(form="curated")


def test_canonicalize_since_blank_and_malformed_return_none():
    for v in (None, "", "   ", "1x", "last banana", "last"):
        assert _canonicalize_since(v) is None, v


def test_canonicalize_since_idempotent_on_spec():
    s = SinceSpec(form="window", window_seconds=DAY, axis="modified",
                  direction="desc")
    assert _canonicalize_since(s) is s


def test_canonicalize_since_accepts_wire_object_form():
    obj = {"form": "window", "window_seconds": DAY, "axis": "modified",
           "direction": "desc"}
    s = _canonicalize_since(obj)
    assert s == SinceSpec(form="window", window_seconds=DAY, axis="modified",
                          direction="desc")
    # bad axis/direction fall back to created/asc; bad magnitude -> None.
    s2 = _canonicalize_since({"form": "window", "window_seconds": DAY,
                              "axis": "bogus", "direction": "bogus"})
    assert s2.axis == "created" and s2.direction == "asc"
    assert _canonicalize_since({"form": "window", "window_seconds": 0}) is None


def test_since_to_wire_default_chronology_collapses_to_string():
    # DEFAULT axis/dir -> plain string token (99% wire path, byte-compatible).
    assert since_to_wire(SinceSpec(form="item_count", count=10)) == "last 10"
    assert since_to_wire(SinceSpec(form="curated")) == "curated"
    # window collapses to a canonical seconds token, re-parseable.
    w = since_to_wire(SinceSpec(form="window", window_seconds=DAY))
    assert w == f"{DAY}s"
    assert parse_since_window(w) == DAY
    assert since_to_wire(None) is None


def test_since_to_wire_non_default_axis_emits_object():
    # A non-default axis/direction surfaces the object form (NOT a string,
    # NEVER [object Object]).
    s = SinceSpec(form="window", window_seconds=DAY, axis="modified",
                  direction="desc")
    wire = since_to_wire(s)
    assert wire == {"form": "window", "axis": "modified", "direction": "desc",
                    "window_seconds": DAY}
    # item_count is ALWAYS a string (its axis is inert) even if non-default.
    s2 = SinceSpec(form="item_count", count=5, axis="modified", direction="desc")
    assert since_to_wire(s2) == "last 5"


def test_since_object_round_trips_through_wire():
    # ROUND-TRIP (the plan's mandated test): a non-default-axis since survives
    # since_to_wire -> _canonicalize_since unchanged (object never lost); and a
    # default-axis window collapses to a plain re-parseable token.
    orig = SinceSpec(form="window", window_seconds=3 * DAY, axis="modified",
                     direction="desc")
    back = _canonicalize_since(since_to_wire(orig))
    assert back == orig
    # default-axis window: wire is a string, and re-reading yields an
    # equivalent default-chronology window.
    default_w = SinceSpec(form="window", window_seconds=3 * DAY)
    back2 = _canonicalize_since(since_to_wire(default_w))
    assert back2 == default_w


# --------------------------------------------------------------------------
# THE DECOUPLE PAYOFF at the orchestrator: window + document order, and the
# non-default axis actually driving membership independent of the sort.
# --------------------------------------------------------------------------
def test_apply_since_window_created_sort_byte_unchanged_regression():
    # REGRESSION: window + created-sort produces the SAME membership as before
    # the decouple (the 99% path must not move).
    cache = _cache({"a": (10 * DAY, 0), "b": (1 * DAY, 0)})
    forest = [_node("a"), _node("b")]
    out, applied, err = apply_since_to_forest(
        forest, since_token="1d", sort_by="created", direction="asc",
        cache_by_id=cache,
    )
    assert err is None
    assert applied["form"] == "window" and applied["pivot_ts"] == 10 * DAY - DAY
    assert _leaf_ids(out) == {"a"}


def test_apply_since_object_axis_independent_of_presentation_sort():
    # ORTHOGONALITY: pass a since OBJECT whose axis is 'modified' while the
    # PRESENTATION sort is 'created' -- membership is computed on the MODIFIED
    # axis (the since object's), proving the two axes are independent.
    # a: created ancient but modified recent; b: created recent but modified
    # ancient. On the MODIFIED axis, only a survives a recent window.
    cache = _cache({"a": (1 * DAY, 100 * DAY), "b": (100 * DAY, 1 * DAY)})
    forest = [_node("a"), _node("b")]
    since_obj = SinceSpec(form="window", window_seconds=DAY, axis="modified",
                          direction="asc")
    out, applied, err = apply_since_to_forest(
        forest, since_token=since_obj, sort_by="created", direction="asc",
        cache_by_id=cache,
    )
    assert err is None
    # modified newest = 100d (a); window 1d -> pivot 99d; only a (100d) > 99d.
    assert _leaf_ids(out) == {"a"}
