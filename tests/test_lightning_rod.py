"""Regression lock for LIGHTNING ROD's Stage-1 SELECTION primitives.

Background
----------
Lightning Rod is the temporary/in-memory counterpart to a slice group: it
projects a subtree from the /nodes-export cache through the SAME universal
render pipeline, but runs Phase-1 (SELECTION) ONLY -- no presentation policy
(Phase 2/3/4) -- and supplies a custom admit predicate. Its three modes are:

  * gather        -> the tags found anywhere (name OR note) under a root.
  * render_tags   -> a prefix-FAMILY tag predicate (Option B; NO postfix
                     deprecation/suppress/expand semantics).
  * render_search -> a shlex 'smart' boolean/glob OR a 'regex' free-text
                     predicate.

The refactor that enabled Lightning Rod extracted the generic Phase-1
primitive ``build_selected_subtree_from_cache`` (predicate-driven) and turned
``build_slice_subtree_from_cache`` into a thin compatibility wrapper. These
tests lock:

  * the generic primitive: admit-by-predicate, minimal connective subtree,
    the ``exclude_completed`` traversal policy (root exempt),
  * the compatibility wrapper still reproduces slice-group + raw-dump behavior
    byte-for-byte (predicate seam did not change semantics),
  * ``build_tag_predicate`` Option-B family matching WITH NO postfix semantics
    (``monitor`` admits ``monitor-dell`` AND ``monitor--deprecated``, but NOT
    ``monitorx``); name+note reading,
  * ``gather_tags_in_subtree`` union + sort + de-dup + name/note; and the
    DOCUMENTED generous substring semantics it inherits from the shared
    ``extract_node_tags`` (a ``#`` inside prose is harvested -- intended),
  * ``build_search_predicate`` smart grammar (AND / OR / negation / phrase /
    glob, case-insensitive, name+note) + regex mode + loud errors on a
    malformed/empty query.

Pure-logic only: no MCP server, no WebSocket, no cache I/O -- the orchestrator
(_lightning_rod_from_cache) is a thin wrapper over these and is exercised
live, not unit-tested here.
"""

import os
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SRC = os.path.join(_REPO_ROOT, "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

import pytest  # noqa: E402

from workflowy_mcp.f8_slice_policy import (  # noqa: E402
    build_selected_subtree_from_cache,
    build_slice_subtree_from_cache,
    build_tag_predicate,
    gather_tags_in_subtree,
)
from workflowy_mcp.lightning_rod_search import (  # noqa: E402
    build_search_predicate,
    LightningRodQueryError,
)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

def _mk(nid, name, parent, prio, note=None):
    return {
        "id": nid,
        "name": name,
        "note": note,
        "parent_id": parent,
        "priority": prio,
    }


def _ids(subtree):
    """Set of node ids present in a materialized {id,name,note,children} tree."""
    if subtree is None:
        return None
    out = {subtree["id"]}
    for ch in subtree.get("children", []):
        out |= _ids(ch)
    return out


# A small mixed cache exercising: a plain family member, an unrelated-family
# near-miss (monitorx), a note-only tag, a middle-segment deprecated variant,
# and an untagged prose leaf.
def _monitor_cache():
    return {
        "root": _mk("root", "Root", None, 0),
        "a": _mk("a", "Dell screen #monitor-dell", "root", 1),
        "b": _mk("b", "Other #monitorx", "root", 2),
        "c": _mk("c", "Old", "root", 3, note="see #monitor--deprecated here"),
        "d": _mk("d", "Nothing here", "root", 4, note="just prose about a dell monitor"),
    }


# ---------------------------------------------------------------------------
# build_selected_subtree_from_cache -- the generic Stage-1 SELECTION primitive
# ---------------------------------------------------------------------------

def test_selected_subtree_admits_all_with_true_predicate():
    cache = _monitor_cache()
    sub = build_selected_subtree_from_cache(cache, "root", lambda n: True)
    assert _ids(sub) == {"root", "a", "b", "c", "d"}


def test_selected_subtree_minimal_connective_spine():
    # Only a deep leaf matches -> keep it + all ancestors up to root, drop the
    # rest. (Predicate: id == "leaf".)
    cache = {
        "root": _mk("root", "Root", None, 0),
        "mid": _mk("mid", "Mid", "root", 1),
        "leaf": _mk("leaf", "Leaf", "mid", 1),
        "sib": _mk("sib", "Sibling", "root", 2),
        "midkid": _mk("midkid", "MidKid", "mid", 2),
    }
    sub = build_selected_subtree_from_cache(cache, "root", lambda n: n["id"] == "leaf")
    # root + mid (connective ancestor) + leaf; sib and midkid pruned.
    assert _ids(sub) == {"root", "mid", "leaf"}


def test_selected_subtree_none_when_root_absent():
    cache = _monitor_cache()
    assert build_selected_subtree_from_cache(cache, "nope", lambda n: True) is None


def test_selected_subtree_children_priority_ordered():
    cache = {
        "root": _mk("root", "Root", None, 0),
        "x": _mk("x", "X", "root", 5),
        "y": _mk("y", "Y", "root", 1),
        "z": _mk("z", "Z", "root", 3),
    }
    sub = build_selected_subtree_from_cache(cache, "root", lambda n: True)
    order = [ch["id"] for ch in sub["children"]]
    assert order == ["y", "z", "x"], order


def test_selected_subtree_exclude_completed_prunes_child_subtree_root_exempt():
    # A completed CHILD (and its whole subtree) is pruned at admit time; the
    # ROOT is exempt even if completed.
    cache = {
        "root": _mk("root", "Root", None, 0),
        "done": _mk("done", "Done branch", "root", 1),
        "under": _mk("under", "Under done", "done", 1),
        "live": _mk("live", "Live branch", "root", 2),
    }
    cache["done"]["completedAt"] = 123456  # mark completed
    sub = build_selected_subtree_from_cache(
        cache, "root", lambda n: True, exclude_completed=True
    )
    # 'done' and its child 'under' are gone; root + live remain.
    assert _ids(sub) == {"root", "live"}


def test_selected_subtree_completed_root_itself_included():
    cache = {
        "root": _mk("root", "Root", None, 0),
        "live": _mk("live", "Live child", "root", 1),
    }
    cache["root"]["completedAt"] = 999  # completed ROOT
    sub = build_selected_subtree_from_cache(
        cache, "root", lambda n: True, exclude_completed=True
    )
    # Root is entered unconditionally; its non-completed child renders.
    assert _ids(sub) == {"root", "live"}


# ---------------------------------------------------------------------------
# build_slice_subtree_from_cache -- the compatibility WRAPPER is unchanged
# ---------------------------------------------------------------------------

def test_wrapper_member_all_raw_dump_matches_true_predicate():
    cache = _monitor_cache()
    raw = build_slice_subtree_from_cache(cache, "root", [], member_all=True)
    generic = build_selected_subtree_from_cache(cache, "root", lambda n: True)
    assert _ids(raw) == _ids(generic) == {"root", "a", "b", "c", "d"}


def test_wrapper_slice_membership_still_works():
    # Slice-group semantics via the wrapper: only nodes carrying #monitor-dell
    # (name) survive as members (+ connective ancestors).
    cache = _monitor_cache()
    sub = build_slice_subtree_from_cache(cache, "root", ["monitor-dell"])
    assert _ids(sub) == {"root", "a"}


def test_wrapper_none_when_root_absent():
    assert build_slice_subtree_from_cache(_monitor_cache(), "nope", ["x"]) is None


# ---------------------------------------------------------------------------
# build_tag_predicate -- Option-B prefix FAMILY match, NO postfix semantics
# ---------------------------------------------------------------------------

def test_tag_predicate_family_and_note_and_no_postfix_semantics():
    cache = _monitor_cache()
    pred = build_tag_predicate(["monitor"])
    sub = build_selected_subtree_from_cache(cache, "root", pred)
    # a: #monitor-dell (family) -> in.  c: note #monitor--deprecated -> STILL
    # in (no deprecation semantics).  b: #monitorx (different family) -> OUT.
    # d: no tag -> OUT.
    assert _ids(sub) == {"root", "a", "c"}


def test_tag_predicate_exact_family_stem():
    cache = _monitor_cache()
    pred = build_tag_predicate(["monitor-dell"])
    sub = build_selected_subtree_from_cache(cache, "root", pred)
    assert _ids(sub) == {"root", "a"}


def test_tag_predicate_strips_leading_hash_and_whitespace():
    cache = _monitor_cache()
    # Passing with '#' and surrounding whitespace must behave identically.
    pred = build_tag_predicate(["  #monitor "])
    sub = build_selected_subtree_from_cache(cache, "root", pred)
    assert _ids(sub) == {"root", "a", "c"}


def test_tag_predicate_empty_list_matches_nothing():
    cache = _monitor_cache()
    pred = build_tag_predicate([])
    # No requested prefixes -> predicate is False for every node -> only the
    # root survives as the connective anchor.
    sub = build_selected_subtree_from_cache(cache, "root", pred)
    assert _ids(sub) == {"root"}


def test_tag_predicate_monitorx_excluded_directly():
    pred = build_tag_predicate(["monitor"])
    assert pred({"name": "x #monitorx", "note": None}) is False
    assert pred({"name": "x #monitor-dell", "note": None}) is True
    assert pred({"name": "x", "note": "tagged only in note #monitor-lg-4k"}) is True


# ---------------------------------------------------------------------------
# gather_tags_in_subtree
# ---------------------------------------------------------------------------

def test_gather_union_sorted_deduped_name_and_note():
    cache = {
        "root": _mk("root", "Root #alpha", None, 0),
        "a": _mk("a", "A #beta #alpha", "root", 1),
        "b": _mk("b", "B", "root", 2, note="note tag #gamma and repeat #alpha"),
    }
    tags = gather_tags_in_subtree(cache, "root")
    # sorted, de-duped, '#'-stripped, union of name + note across the subtree.
    assert tags == ["alpha", "beta", "gamma"], tags


def test_gather_none_when_root_absent():
    assert gather_tags_in_subtree(_monitor_cache(), "nope") is None


def test_gather_empty_when_no_tags():
    cache = {
        "root": _mk("root", "Root", None, 0),
        "a": _mk("a", "Plain child", "root", 1),
    }
    assert gather_tags_in_subtree(cache, "root") == []


def test_gather_inherits_generous_substring_semantics():
    # DOCUMENTED behavior (not a bug): the shared extract_node_tags uses
    # Workflowy's raw-substring tag search, so a '#'-token embedded in prose is
    # harvested. gather reflects "what a Workflowy # search would find here."
    cache = {
        "root": _mk("root", "Root", None, 0),
        "a": _mk("a", "real #topic", "root", 1, note="code: value.lstrip('#tail')"),
    }
    tags = gather_tags_in_subtree(cache, "root")
    assert "topic" in tags
    # The embedded '#tail' substring is also harvested -- intended generous
    # semantics, faithfully surfaced by gather.
    assert any(t.startswith("tail") for t in tags), tags


# ---------------------------------------------------------------------------
# build_search_predicate -- 'smart' grammar
# ---------------------------------------------------------------------------

def test_search_smart_and_is_default():
    pred = build_search_predicate("dell monitor")
    assert pred({"name": "Dell screen #monitor-dell", "note": None}) is True   # both
    assert pred({"name": "Nothing", "note": "just prose about a dell monitor"}) is True
    assert pred({"name": "dell only", "note": None}) is False                  # missing 'monitor'


def test_search_smart_or_alternation():
    pred = build_search_predicate("invoice OR receipt")
    assert pred({"name": "an invoice", "note": None}) is True
    assert pred({"name": "a receipt", "note": None}) is True
    assert pred({"name": "neither here", "note": None}) is False


def test_search_smart_negation_binds_within_group():
    # (invoice) OR (receipt AND NOT draft)
    pred = build_search_predicate("invoice OR receipt -draft")
    assert pred({"name": "invoice draft", "note": None}) is True    # matches group 1 (invoice)
    assert pred({"name": "receipt final", "note": None}) is True    # group 2, no draft
    assert pred({"name": "receipt draft", "note": None}) is False   # group 2 negated
    assert pred({"name": "quote only", "note": None}) is False


def test_search_smart_quoted_phrase():
    pred = build_search_predicate('"dell monitor"')
    assert pred({"name": "a dell monitor here", "note": None}) is True
    # words present but not contiguous -> no phrase match.
    assert pred({"name": "dell then later monitor", "note": None}) is False


def test_search_smart_glob():
    pred = build_search_predicate("inv*2026")
    assert pred({"name": "invoice-2026", "note": None}) is True
    assert pred({"name": "inv2026", "note": None}) is True
    assert pred({"name": "invoice-2025", "note": None}) is False


def test_search_smart_case_insensitive_and_note_field():
    pred = build_search_predicate("MONITOR")
    assert pred({"name": "no name tag", "note": "a Monitor in the note"}) is True


# ---------------------------------------------------------------------------
# build_search_predicate -- 'regex' mode
# ---------------------------------------------------------------------------

def test_search_regex_matches_name_or_note():
    pred = build_search_predicate(r"inv\d{4}", query_mode="regex")
    assert pred({"name": "inv2026 here", "note": None}) is True
    assert pred({"name": "no digits", "note": "note has inv1999"}) is True
    assert pred({"name": "invoice", "note": None}) is False   # no 4 digits


def test_search_regex_word_boundary_semantics():
    # \\w excludes '-', so 'monitor-\\w+' matches 'monitor-dell' but NOT
    # 'monitor--deprecated' (the second hyphen breaks \\w+). Locks the exact
    # regex semantics verified live.
    pred = build_search_predicate(r"monitor-\w+", query_mode="regex")
    assert pred({"name": "#monitor-dell", "note": None}) is True
    assert pred({"name": "#monitor--deprecated", "note": None}) is False


# ---------------------------------------------------------------------------
# build_search_predicate -- loud errors (never a silent empty slice)
# ---------------------------------------------------------------------------

def test_search_empty_query_raises():
    with pytest.raises(LightningRodQueryError):
        build_search_predicate("   ")


def test_search_bad_regex_raises():
    with pytest.raises(LightningRodQueryError):
        build_search_predicate("(unclosed", query_mode="regex")


def test_search_unbalanced_quotes_raises():
    with pytest.raises(LightningRodQueryError):
        build_search_predicate('"oops', query_mode="smart")


def test_search_unknown_mode_raises():
    with pytest.raises(LightningRodQueryError):
        build_search_predicate("term", query_mode="fuzzy")


def test_search_bare_negation_token_is_degenerate():
    # A query that parses to no usable positive/negative term is degenerate.
    with pytest.raises(LightningRodQueryError):
        build_search_predicate("-")
