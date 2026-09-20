"""Semantic tag search under ``match_scope='name'`` reads the trailing region.

Contract [ap:LQ8RDA] + [ap:DR0C0W] (rulings [ap:8HPSTZ], [ap:ZG5UJQ]): a
name-only tag search must read tags ONLY from the trailing tag region of the
node NAME, via the ONE canonical splitter (``nexus_map_codebase.
split_name_and_tags`` -- reached by import, never copied). ``name_and_note``
keeps today's Workflowy-search parity. This file pins the four behaviour
groups the brief requires, at the predicate / surface levels:

  * a mid-title ``#tag`` (prose) is NOT a member under name-only, IS under
    name_and_note;
  * a note-only ``#tag`` is NOT a member under name-only, IS under
    name_and_note;
  * a trailing ``#tag`` IS a member under both;
  * the curation cursor ignores a mid-title curated-family tag under name-only;
  * the Anchor descent boundary ignores a mid-title Dock tag;
  * Lightning-Rod ``gather`` under name-only reads only the trailing region;
  * ``slice_group.render``/``merge.render`` (via the shared lens projector)
    default to name-only, with an explicit per-atom ``match_scope`` winning;
  * ``sift``'s tag atoms default name-only while its query half keeps
    ``name_and_note`` (F5).
"""

from __future__ import annotations

import asyncio
import os
import sys
from types import MappingProxyType

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SRC = os.path.join(_REPO_ROOT, "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from workflowy_mcp import server  # noqa: E402
from workflowy_mcp.f8_slice_policy import (  # noqa: E402
    build_anchor_boundary_predicate,
    gather_tags_in_subtree,
    is_slice_member,
    node_is_curated_for_prefixes,
)
from workflowy_mcp.lens_engine import LensEvalContext  # noqa: E402


def _n(nid, name, parent_id, priority, *, note=""):
    return {
        "id": nid,
        "name": name,
        "note": note,
        "parent_id": parent_id,
        "priority": priority,
        "completed": False,
        "completedAt": None,
    }


def _cache() -> dict[str, dict]:
    """R has three would-be members: one trailing, one mid-title, one note-only."""
    return {
        "R": _n("R", "Root", None, 0),
        "TRAIL": _n("TRAIL", "Trailing member #topic", "R", 0),
        "MID": _n("MID", "Discusses #topic in prose", "R", 1),
        "NOTE": _n("NOTE", "Plain title", "R", 2, note="the note mentions #topic here"),
        "CUR": _n("CUR", "Checkpoint #curated", "R", 3),
        "DOC": _n("DOC", "Prose about the #curated cursor", "R", 4),
        "DOCKMID": _n("DOCKMID", "Talks about #wfy-ns docks", "R", 5),
        "DOCKTRAIL": _n("DOCKTRAIL", "Real dock #wfy-ns", "R", 6),
        # Stem-only-mid-title and stem-only-note nodes: their stems exist in NO
        # trailing region, so they are the mutation-sensitive evidence for the
        # gather test (pre-fix name-only gather read the whole title).
        "MIDONLY": _n("MIDONLY", "mentions #midonly in prose", "R", 7),
        "NOTEONLY": _n("NOTEONLY", "Plain title here", "R", 8, note="#noteonly in the body"),
    }


# ---------------------------------------------------------------------------
# is_slice_member: the four core behaviours
# ---------------------------------------------------------------------------
def test_mid_title_tag_not_member_under_name_but_member_under_parity():
    cache = _cache()
    name = cache["MID"]["name"]
    note = cache["MID"]["note"]
    assert is_slice_member(name, ["topic"], note=note, match_scope="name") is False
    assert (
        is_slice_member(name, ["topic"], note=note, match_scope="name_and_note")
        is True
    )


def test_note_only_tag_not_member_under_name_but_member_under_parity():
    cache = _cache()
    name = cache["NOTE"]["name"]
    note = cache["NOTE"]["note"]
    assert is_slice_member(name, ["topic"], note=note, match_scope="name") is False
    assert (
        is_slice_member(name, ["topic"], note=note, match_scope="name_and_note")
        is True
    )


def test_trailing_tag_is_member_under_both_scopes():
    cache = _cache()
    name = cache["TRAIL"]["name"]
    assert is_slice_member(name, ["topic"], note="", match_scope="name") is True
    assert (
        is_slice_member(name, ["topic"], note="", match_scope="name_and_note")
        is True
    )


def test_mid_title_curated_tag_does_not_curate_under_name_scope():
    cache = _cache()
    assert (
        node_is_curated_for_prefixes(
            cache["DOC"]["name"], ["curated"], note=cache["DOC"]["note"], match_scope="name"
        )
        is False
    )
    assert (
        node_is_curated_for_prefixes(
            cache["DOC"]["name"],
            ["curated"],
            note=cache["DOC"]["note"],
            match_scope="name_and_note",
        )
        is True
    )
    # The genuine trailing checkpoint curates under both.
    assert (
        node_is_curated_for_prefixes(
            cache["CUR"]["name"], ["curated"], note="", match_scope="name"
        )
        is True
    )


# ---------------------------------------------------------------------------
# Anchor descent boundary: uniformly trailing-only
# ---------------------------------------------------------------------------
def test_anchor_boundary_ignores_mid_title_dock_tag():
    cache = _cache()
    pred = build_anchor_boundary_predicate(["wfy-ns"])
    assert pred(cache["DOCKMID"]) is False
    assert pred(cache["DOCKTRAIL"]) is True


# ---------------------------------------------------------------------------
# Lightning Rod gather: name-only reads only the trailing region
# ---------------------------------------------------------------------------
def test_gather_name_only_is_trailing_region_only():
    cache = _cache()
    name_only = gather_tags_in_subtree(cache, "R", match_scope="name")
    parity = gather_tags_in_subtree(cache, "R", match_scope="name_and_note")
    # Trailing tags are gathered under name-only.
    assert "topic" in name_only
    assert "curated" in name_only  # trailing #curated on CUR
    assert "wfy-ns" in name_only  # trailing #wfy-ns on DOCKTRAIL
    # Stems that exist in NO trailing region are ABSENT under name-only ...
    assert "midonly" not in name_only
    assert "noteonly" not in name_only
    # ... and PRESENT under parity (the mutation-sensitive contrast).
    assert "midonly" in parity
    assert "noteonly" in parity
    assert set(name_only) <= set(parity)


# ---------------------------------------------------------------------------
# slice_group.render / merge.render default and per-atom override
# ---------------------------------------------------------------------------
def _lens_context(cache):
    groups = {"G": {"id": "grp-g", "name": "G", "root_uuid": "R", "prefixes": ["topic"]}}

    def resolve_group(handle):
        return groups[handle]

    def resolve_root(handle):
        return handle

    return LensEvalContext(
        cache_by_id=cache,
        resolve_group=resolve_group,
        resolve_root=resolve_root,
        anchor_boundary_predicate=build_anchor_boundary_predicate(["wfy-ns"]),
    )


def _snapshot(cache):
    return server._LensStage0Snapshot(
        context=_lens_context(cache),
        cache_by_id=cache,
        groups_cfg=tuple(),
        active_group_id=None,
        postfixes=MappingProxyType({}),
        global_never=tuple(),
        raw_config=MappingProxyType({}),
    )


def _leaf_ids(tree):
    if not isinstance(tree, dict):
        return set()
    children = [c for c in (tree.get("children") or []) if isinstance(c, dict)]
    if not children:
        return {tree.get("id")}
    out = set()
    for c in children:
        out |= _leaf_ids(c)
    return out


def _project(selection):
    cache = _cache()
    return asyncio.run(
        server._project_render_lens_from_cache(selection, snapshot=_snapshot(cache))
    )


def test_render_lens_defaults_name_only_and_explicit_atom_wins():
    # No match_scope on surface OR atom -> name-only (trailing region).
    default = _project({"mode": "render_lens", "lens": {"kind": "group", "group_handle": "G"}})
    assert _leaf_ids(default["final_tree"]) == {"TRAIL"}

    # Surface match_scope='name_and_note' restores parity for atoms that omit
    # their own.
    parity = _project(
        {
            "mode": "render_lens",
            "lens": {"kind": "group", "group_handle": "G"},
            "match_scope": "name_and_note",
        }
    )
    assert _leaf_ids(parity["final_tree"]) == {"TRAIL", "MID", "NOTE"}

    # An explicit per-atom match_scope always wins over the surface default.
    atom_wins = _project(
        {
            "mode": "render_lens",
            "lens": {
                "kind": "group",
                "group_handle": "G",
                "match_scope": "name_and_note",
            },
        }
    )
    assert _leaf_ids(atom_wins["final_tree"]) == {"TRAIL", "MID", "NOTE"}


def test_tags_atom_defaults_name_only_but_sift_query_stays_parity():
    # TagsAtom with no match_scope + a sift query: the TAG ATOM defaults
    # name-only, while the QUERY half keeps name_and_note (F5). The query
    # ("topic") matches under name_and_note; if the atom default were parity the
    # atom tree would also admit MID and NOTE, so a result of {TRAIL} proves the
    # atom default is name-only while the query still searches name+note.
    projected = _project(
        {
            "mode": "render_lens",
            "lens": {"kind": "tags", "root_handle": "R", "tags": ["topic"]},
            "query": "topic",
            "query_mode": "smart",
        }
    )
    assert _leaf_ids(projected["final_tree"]) == {"TRAIL"}
    # The adopted echo records the QUERY scope (name_and_note), not the atom
    # scope -- the two axes are independent.
    assert projected["adopted_selection"]["match_scope"] == "name_and_note"


# ---------------------------------------------------------------------------
# Acceptance check 5: a mid-title curated-family tag no longer moves the
# curation high-water mark under name-only (the surface the acceptance test
# names). Pre-fix this read the whole title via extract_name_tags, so the
# mid-title mention DID advance the cursor.
# ---------------------------------------------------------------------------
def test_mid_title_curated_tag_does_not_move_cursor_under_name_scope():
    cache = {
        "root": {"id": "root", "name": "Dock", "note": "", "createdAt": 900},
        "chk": {
            "id": "chk",
            "parent_id": "root",
            "name": "checkpoint #curated",
            "note": "",
            "createdAt": 1000,
        },
        "ap1": {
            "id": "ap1",
            "parent_id": "root",
            "name": "uncurated AP",
            "note": "",
            "createdAt": 2000,
        },
        "doc": {
            "id": "doc",
            "parent_id": "root",
            "name": "docs mention #curated mid-title here",
            "note": "",
            "createdAt": 3000,
        },
    }

    def _mark(**kwargs):
        return server._compute_curated_high_water_mark(
            cache_by_id=cache,
            root_uuid="root",
            active_prefixes=["curated"],
            axis="created",
            axis_direction="asc",
            **kwargs,
        )

    # name-only: the mid-title prose mention is invisible -> mark stays on the
    # genuine trailing checkpoint (1000).
    assert _mark(match_scope="name") == 1000
    # parity keeps Workflowy-search behaviour: the mid-title mention counts.
    assert _mark(match_scope="name_and_note") == 3000
