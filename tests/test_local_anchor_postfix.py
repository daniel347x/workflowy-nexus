"""Regression lock for the LOCAL-ANCHOR postfix feature (Dan, 2026).

Feature
-------
A "local anchor" is an ordinary anchor whose anchor tag carries a configured
LOCAL postfix (default ``local``), joined as ``base<SEP>word`` -> ``wfy-ns--local``.
A local anchor is a FULLY-REAL anchor: it nests, and it STILL bounds a
``descendants`` GLIMPSE exactly like a global anchor. The ONLY difference is
that it is HIDDEN from the top-level ``list_anchors`` enumeration.

The crack this feature could have introduced (and these tests forbid)
---------------------------------------------------------------------
Anchor-hood is matched EXACTLY by base tag. A naive implementation would make
``list_anchors`` match ``#wfy-ns`` exactly, so ``#wfy-ns--local`` would stop
being recognized as an anchor AT ALL -- vanishing not just from the listing
(intended) but ALSO from the recursion boundary (``build_anchor_boundary_
predicate``) and the edit guard (``update_note_session``). That would let a
local sub-anchor's descendants leak up into a parent's ``descendants`` GLIMPSE
-- the exact thing anchors exist to prevent.

The fix is ONE shared classifier -- ``classify_anchor_tags`` -- that both the
listing and the boundary consult. Listing uses ``is_anchor and not is_local``;
the boundary (and the edit guard) use ``is_anchor`` (global OR local). These
tests lock that single-source-of-truth so the two can never drift.

Locked here
-----------
  * match_anchor_tag: exact base only (no wildcard middle, no bleed); the
    global vs local forms; multiple / custom postfix words; longest-first.
  * classify_anchor_tags: is_anchor/is_local; global-form dominance; empty
    bases; '#'-optional + markup tolerance.
  * The KEY INVARIANT: a local anchor is EXCLUDED from listing but INCLUDED as
    a descendants boundary -- proved against the real
    build_anchor_boundary_predicate over a cache projection.
  * DEFAULT_LOCAL_ANCHOR_POSTFIX is 'local'.
"""

import os
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SRC = os.path.join(_REPO_ROOT, "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

import pytest  # noqa: E402

from workflowy_mcp.f8_slice_policy import (  # noqa: E402
    DEFAULT_LOCAL_ANCHOR_POSTFIX,
    match_anchor_tag,
    classify_anchor_tags,
    build_anchor_boundary_predicate,
    build_selected_subtree_from_cache,
)


LOCAL = ["local"]
BASES = ["wfy-ns", "wfy-anchor"]
ALL = lambda node: True  # noqa: E731


# ---------------------------------------------------------------------------
# match_anchor_tag -- EXACT base only
# ---------------------------------------------------------------------------

def test_match_global_form():
    assert match_anchor_tag("wfy-ns", "wfy-ns", local_postfixes=LOCAL) == {
        "matched_base": "wfy-ns", "is_local": False, "postfix": ""
    }


def test_match_local_form():
    assert match_anchor_tag("wfy-ns--local", "wfy-ns", local_postfixes=LOCAL) == {
        "matched_base": "wfy-ns", "is_local": True, "postfix": "local"
    }


def test_match_no_middle_segment_bleed():
    # EXACT base: an anchor tag is an identity, NOT a slice family. These must
    # all fail (contrast slice_tag_variant_match, which WOULD match a middle).
    assert match_anchor_tag("wfy-nsx", "wfy-ns", local_postfixes=LOCAL) is None
    assert match_anchor_tag("wfy-ns-project", "wfy-ns", local_postfixes=LOCAL) is None
    assert match_anchor_tag("wfy-ns-project--local", "wfy-ns", local_postfixes=LOCAL) is None


def test_match_unrecognized_postfix_is_not_a_match():
    # A slice postfix like --expand is NOT a local postfix -> not an anchor tag
    # by this matcher (the two postfix domains are separate).
    assert match_anchor_tag("wfy-ns--expand", "wfy-ns", local_postfixes=LOCAL) is None


def test_match_multiple_and_longest_first():
    words = ["priv", "local", "localvault"]
    assert match_anchor_tag("wfy-ns--priv", "wfy-ns", local_postfixes=words)["postfix"] == "priv"
    # 'localvault' must win over 'local' (longest-first), never leaving a
    # spurious '-vault' middle.
    m = match_anchor_tag("wfy-ns--localvault", "wfy-ns", local_postfixes=words)
    assert m is not None and m["postfix"] == "localvault" and m["is_local"] is True


def test_match_hash_optional():
    assert match_anchor_tag("#wfy-ns--local", "#wfy-ns", local_postfixes=LOCAL)["is_local"] is True


# ---------------------------------------------------------------------------
# classify_anchor_tags
# ---------------------------------------------------------------------------

def _cls(tags, bases=BASES, local=LOCAL):
    return classify_anchor_tags(tags, bases, local_postfixes=local)


def test_classify_global_anchor():
    assert _cls(["wfy-ns"]) == {
        "is_anchor": True, "is_local": False,
        "matched_base": "wfy-ns", "matched_tag": "wfy-ns",
    }


def test_classify_local_anchor():
    v = _cls(["wfy-ns--local"])
    assert v["is_anchor"] is True and v["is_local"] is True
    assert v["matched_base"] == "wfy-ns"


def test_classify_second_base_local():
    assert _cls(["wfy-anchor--local"])["is_local"] is True


def test_classify_non_anchor():
    assert _cls(["nope", "idea"]) == {
        "is_anchor": False, "is_local": False,
        "matched_base": None, "matched_tag": None,
    }


def test_classify_global_form_dominates_local():
    # A node carrying BOTH #wfy-ns and #wfy-ns--local is a GLOBAL anchor (it
    # still appears in list_anchors) -- the global form dominates.
    v = _cls(["wfy-ns--local", "wfy-ns"])
    assert v["is_anchor"] is True and v["is_local"] is False


def test_classify_no_bleed():
    assert _cls(["wfy-nsx"])["is_anchor"] is False
    assert _cls(["wfy-ns-project"])["is_anchor"] is False


def test_classify_empty_bases():
    assert classify_anchor_tags(["wfy-ns"], [], local_postfixes=LOCAL)["is_anchor"] is False


def test_classify_markup_tolerant():
    assert _cls(["#<u>wfy-ns--local</u>"])["is_local"] is True


def test_default_postfix_word():
    assert DEFAULT_LOCAL_ANCHOR_POSTFIX == "local"


# ---------------------------------------------------------------------------
# THE KEY INVARIANT: local anchor EXCLUDED from listing, INCLUDED as boundary
# ---------------------------------------------------------------------------

def _node(nid, name, parent_id, priority=0, note=None):
    return {"id": nid, "name": name, "note": note, "parent_id": parent_id, "priority": priority}


def _find(subtree, nid):
    if subtree is None:
        return None
    if subtree.get("id") == nid:
        return subtree
    for ch in subtree.get("children") or []:
        hit = _find(ch, nid)
        if hit is not None:
            return hit
    return None


def test_local_anchor_still_bounds_descendants():
    # The whole point of the feature: a LOCAL sub-anchor must still STOP a
    # descendants projection, exactly like a global one -- otherwise its
    # contents leak up into the parent view.
    #   root
    #     local-anchor (#wfy-ns--local)  -> emitted as a leaf, descendants pruned
    #       hidden
    #     global-anchor (#wfy-ns)        -> also a boundary
    #       hidden2
    cache = {
        n["id"]: n for n in [
            _node("root", "Root", None, 0),
            _node("la", "Local sub anchor #wfy-ns--local", "root", 0),
            _node("h", "Hidden under local", "la", 0),
            _node("ga", "Global sub anchor #wfy-ns", "root", 1),
            _node("h2", "Hidden under global", "ga", 0),
        ]
    }
    pred = build_anchor_boundary_predicate(BASES, local_postfixes=LOCAL)
    tree = build_selected_subtree_from_cache(cache, "root", ALL, boundary_predicate=pred)

    # BOTH sub-anchors are emitted as leaves; NEITHER's descendants leak in.
    la = _find(tree, "la")
    assert la is not None and la.get("children") == []
    assert _find(tree, "h") is None
    ga = _find(tree, "ga")
    assert ga is not None and ga.get("children") == []
    assert _find(tree, "h2") is None


def test_boundary_predicate_default_local_postfix():
    # When local_postfixes is omitted, the predicate falls back to the shipped
    # default 'local' -- so #wfy-ns--local still bounds without explicit config.
    cache = {
        n["id"]: n for n in [
            _node("root", "Root", None, 0),
            _node("la", "Local anchor #wfy-ns--local", "root", 0),
            _node("h", "Hidden", "la", 0),
        ]
    }
    pred = build_anchor_boundary_predicate(["wfy-ns"])  # no local_postfixes passed
    tree = build_selected_subtree_from_cache(cache, "root", ALL, boundary_predicate=pred)
    assert _find(tree, "la").get("children") == []
    assert _find(tree, "h") is None


def test_listing_vs_boundary_use_same_classifier_differently():
    # Document the intended asymmetry as an executable spec:
    #   listing filter  = is_anchor AND NOT is_local   (local hidden)
    #   boundary filter = is_anchor                    (local still bounds)
    local_v = _cls(["wfy-ns--local"])
    global_v = _cls(["wfy-ns"])
    # Listing: global shown, local hidden.
    assert (global_v["is_anchor"] and not global_v["is_local"]) is True
    assert (local_v["is_anchor"] and not local_v["is_local"]) is False
    # Boundary: BOTH bound.
    assert global_v["is_anchor"] is True
    assert local_v["is_anchor"] is True
