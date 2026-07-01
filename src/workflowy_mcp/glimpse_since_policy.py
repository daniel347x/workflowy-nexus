"""GLIMPSE timestamp-sort + `since` recent-tail / curation-cursor policy.

PURE, dependency-light tree transforms shared by BOTH the server-side
cache-sourced GLIMPSE paths (``server.py``: slice_group, root_uuid, Form-B
``since="curated"``) AND the client-side live-DOM GLIMPSE path
(``api_client_nexus.py``). Before this module existed the two sides carried
byte-for-byte-equivalent TWINS of the same transforms (server
``_prune_tree_since`` / ``_compute_since_window_pivot`` vs client
``_prune_forest_since`` / ``_compute_since_window_pivot_client``), duplicated
ONLY because ``api_client_nexus`` importing from ``server`` would create a
client<-server import cycle. GPT-5.5's audit flagged that duplication as a
yellow flag: bounded and intentional, but subtle enough to drift as more
GLIMPSE transforms are added.

The clean fix (Dan, this session): extract ONE pure module that imports
NOTHING from ``server.py``, ``api_client_nexus.py``, or ``f8_slice_policy.py``,
and have both sides import from HERE. No import cycle is possible because this
module has no upstream dependency on either caller.

Design notes
------------
* NO FastMCP, NO WebSocket, NO Workflowy API, NO server globals, NO client
  class. Just pure functions over ``list[dict]`` node forests + a
  ``cache_by_id`` timestamp map.
* ``branch_timestamp_key`` is THE single branch-date rule (created = leaf's
  own ``createdAt``; modified = ``max(modifiedAt)`` over the whole branch), so
  the SORT and the `since` PIVOT can never disagree on what a branch's date
  means. ``reorder_tree_by_timestamp`` and every `since` helper call it.
* ``compute_curated_high_water_mark`` (Form B) takes a ``curated_predicate``
  CALLABLE rather than importing ``f8_slice_policy.node_is_curated_for_prefixes``
  directly — this keeps the module free of any ``f8_slice_policy`` import (the
  server passes the predicate in) and makes the curation rule injectable/
  testable in isolation.

Back-compat: ``WorkFlowyClientNexus._branch_timestamp_key_static`` and
``._reorder_tree_by_timestamp`` remain as THIN DELEGATING wrappers (many other
call sites — the docked modal, ``_render_slice_row_view`` — call them by those
names), and ``server.py`` keeps its ``_parse_since_window`` /
``_compute_since_window_pivot`` / ``_prune_tree_since`` /
``_compute_curated_high_water_mark`` names as thin wrappers too. The IMPLEMENTATION
now lives here, once.
"""

from __future__ import annotations

from typing import Any, Callable, Iterable


# @beacon[
#   id=since-policy@unit-seconds,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=Duration-unit -> seconds table for the Form-A `since` window token grammar (s|m|h|d|w). Single source of truth now that the transform lives in the pure glimpse_since_policy module; server.py re-exports it for back-compat.
# ]
SINCE_UNIT_SECONDS: dict[str, int] = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
    "w": 604800,
}


# @beacon[
#   id=since-policy@parse-since-window,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=Parse a Form-A `since` window token (<number><unit? s|m|h|d|w>; a BARE number means DAYS) into SECONDS. Case-insensitive, whitespace-tolerant. Returns None for a blank / malformed / non-positive token (caller raises). THE single token grammar for every GLIMPSE `since` path; moved into the pure module so server + client agree.
# ]
def parse_since_window(token: Any) -> int | None:
    """Parse a Form-A `since` window token into seconds (epoch-second units).

    Grammar: ``<number><unit?>`` where unit is one of ``s|m|h|d|w`` (seconds,
    minutes, hours, days, weeks). A bare number (no unit) means DAYS -- the
    common ``since="7"`` == one week case. Case-insensitive, whitespace-
    tolerant. Returns the window length in SECONDS, or ``None`` for a
    blank / malformed / non-positive token (caller raises).
    """
    if token is None:
        return None
    s = str(token).strip().lower()
    if not s:
        return None
    unit = "d"  # bare number => days
    if s[-1] in SINCE_UNIT_SECONDS:
        unit = s[-1]
        s = s[:-1].strip()
    if not s:
        return None
    try:
        qty = float(s)
    except ValueError:
        return None
    if qty <= 0:
        return None
    return int(round(qty * SINCE_UNIT_SECONDS[unit]))


def _id_of(node: dict[str, Any]) -> str:
    return str(node.get("id") or node.get("uuid") or "")


# @beacon[
#   id=since-policy@branch-timestamp-key,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=THE single branch-date rule shared by the timestamp SORT (reorder_tree_by_timestamp) and every GLIMPSE `since` pivot (window + curation cursor). Given a root->leaf branch as a list of (uuid, node) and sort_by ('created' | 'modified'), returns the branch's comparison timestamp: created = the LEAF's own createdAt; modified = max(modifiedAt) over EVERY node on the branch. None when unavailable (uuid absent from cache / no int value), matching the sort's missing-key-sinks-last handling. Factored into the pure module so the sort and the `since` filter can NEVER drift on a branch's date; WorkFlowyClientNexus._branch_timestamp_key_static delegates here.
# ]
def branch_timestamp_key(
    branch: list[tuple[str, dict[str, Any]]],
    *,
    sort_by: str | None,
    cache_by_id: dict[str, dict[str, Any]] | None,
) -> int | None:
    """Comparison timestamp for one root->leaf branch (created / modified).

    THE single source of truth for "what date does this branch sort by",
    shared by both :func:`reorder_tree_by_timestamp` (the sort) and the GLIMPSE
    ``since`` pivot (the recent-tail window + the curation cursor), so the two
    can never disagree on a branch's date.

    * ``created``  -> the LEAF's own ``createdAt`` (``branch[-1]``).
    * ``modified`` -> ``max(modifiedAt)`` over EVERY node on the branch
      (a branch is "recently touched" iff anything on it was).

    Returns ``None`` when the relevant timestamp is unavailable (uuid not in
    cache, or no integer epoch value), matching the sort's
    missing-key-sinks-last handling.
    """
    if sort_by not in ("created", "modified") or not branch:
        return None
    cache = cache_by_id or {}
    field = "createdAt" if sort_by == "created" else "modifiedAt"

    def _ts(node_id: str) -> int | None:
        c = cache.get(node_id)
        if not isinstance(c, dict):
            return None
        v = c.get(field)
        return v if isinstance(v, int) else None

    if sort_by == "created":
        return _ts(branch[-1][0])
    vals = [_ts(nid) for (nid, _) in branch]
    vals = [v for v in vals if v is not None]
    return max(vals) if vals else None


# @beacon[
#   id=since-policy@reorder-tree-by-timestamp,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=SHARED timestamp-sort pre-pass for the Markdown modal AND as_markdown GLIMPSE (and the `since` prune's re-merge). Reorders a visible node forest by leaf createdAt (created) or branch-max modifiedAt (modified), then trie-merges the sorted root->leaf branches so a shared ancestor straddled by an out-of-cluster branch RE-EMITS its file leader/breadcrumb. sort_by=None is identity passthrough. Returns a NEW shadow tree (inputs never mutated); every leaf keeps its FULL ancestor path so the composer's regime-threading + per-file H1 rebase + md-in-md all stay correct by construction. Keys join the /nodes-export cache by UUID (DOM payload has no timestamps); a UUID absent from the cache sinks last. Branch-date rule delegated to branch_timestamp_key so the SORT and the `since` pivot share ONE definition. WorkFlowyClientNexus._reorder_tree_by_timestamp delegates here.
# ]
def reorder_tree_by_timestamp(
    nodes: list[dict[str, Any]] | None,
    *,
    sort_by: str | None,
    direction: str = "asc",
    cache_by_id: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]] | None:
    """Reorder a visible tree by leaf created / branch-max modified time.

    ``sort_by`` is ``None`` (identity passthrough -- returns ``nodes``
    unchanged, the current behavior), ``"created"`` (key = the leaf's own
    ``createdAt``), or ``"modified"`` (key = ``max(modifiedAt)`` over every
    node on the leaf's root->leaf branch). ``direction`` is ``"asc"`` or
    ``"desc"``.

    ALGORITHM (validated in isolation before wiring):
      1. DFS collect every LEAF with its full root->leaf branch.
      2. Per-branch key (created = leaf time; modified = branch max).
      3. Stable-sort branches by (key, original_dfs_index); a missing key
         (UUID absent from cache) sinks to the END regardless of direction.
         Equal keys keep ORIGINAL order (even under desc).
      4. Trie-merge in sorted order against the running RIGHTMOST SPINE by
         UUID: graft each branch's remainder at the first divergence. A shared
         ancestor straddled by an out-of-cluster branch re-emits a fresh node
         instance -> the composer renders the repeated file leader / breadcrumb
         (the desired "context on context-switch").

    Timestamps live on the /nodes-export CACHE node
    (``createdAt``/``modifiedAt``, integer epoch-seconds), joined by UUID; the
    browser DOM payload carries none. Returns a NEW tree of shadow dicts;
    inputs are never mutated.
    """
    if not nodes or sort_by not in ("created", "modified"):
        return nodes
    cache = cache_by_id or {}

    # 1. DFS: collect leaves as full root->leaf branches of (id, node).
    branches: list[list[tuple[str, dict[str, Any]]]] = []

    def walk(node: dict[str, Any], spine: list[tuple[str, dict[str, Any]]]) -> None:
        if not isinstance(node, dict):
            return
        here = spine + [(_id_of(node), node)]
        children = [c for c in (node.get("children") or []) if isinstance(c, dict)]
        if not children:
            branches.append(here)
            return
        for ch in children:
            walk(ch, here)

    for top in nodes:
        walk(top, [])
    if not branches:
        return nodes

    # 2. Per-branch sort key -- delegated to the SHARED branch-date rule so the
    # SORT and the GLIMPSE `since` pivot can never drift.
    def branch_key(branch: list[tuple[str, dict[str, Any]]]) -> int | None:
        return branch_timestamp_key(branch, sort_by=sort_by, cache_by_id=cache)

    # 3. Stable sort by (key, original_index). Missing key sinks LAST under
    # either direction; equal keys keep original DFS order even under desc (we
    # negate the index when descending so reverse=True does not flip the
    # tiebreak).
    descending = str(direction).lower() == "desc"
    NEG_INF = float("-inf")
    POS_INF = float("inf")
    indexed = list(enumerate(branches))

    def sort_key(item: tuple[int, list[tuple[str, dict[str, Any]]]]):
        idx, branch = item
        k = branch_key(branch)
        if k is None:
            primary = NEG_INF if descending else POS_INF
        else:
            primary = k
        return (primary, -idx if descending else idx)

    indexed.sort(key=sort_key, reverse=descending)
    sorted_branches = [b for (_, b) in indexed]

    # 4. Trie-merge against the rightmost spine, by UUID.
    forest: list[dict[str, Any]] = []
    rightmost: list[tuple[str, dict[str, Any]]] = []

    def _make_shadow(node: dict[str, Any]) -> dict[str, Any]:
        sh = dict(node)
        sh["children"] = []
        return sh

    for branch in sorted_branches:
        i = 0
        while (
            i < len(rightmost)
            and i < len(branch)
            and rightmost[i][0] == branch[i][0]
            and rightmost[i][0] != ""
        ):
            i += 1
        if i == 0:
            new_spine: list[tuple[str, dict[str, Any]]] = []
            parent_children = forest
            for (nid, node) in branch:
                sh = _make_shadow(node)
                parent_children.append(sh)
                new_spine.append((nid, sh))
                parent_children = sh["children"]
            rightmost = new_spine
        else:
            new_spine = rightmost[:i]
            parent_node = rightmost[i - 1][1]
            parent_children = parent_node["children"]
            for (nid, node) in branch[i:]:
                sh = _make_shadow(node)
                parent_children.append(sh)
                new_spine.append((nid, sh))
                parent_children = sh["children"]
            rightmost = new_spine

    return forest


# @beacon[
#   id=since-policy@compute-since-window-pivot,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=GLIMPSE `since` Form-A (time-window) PIVOT. Data-relative leading edge: pivot = the branch-date of the MOST RECENT leaf branch in the ALREADY-FINAL forest (ascending) MINUS the window -- so 'last 1 week' on data whose newest branch is 2 years old means the week ENDING at that 2-year-old edge, NOT wall-clock now. Descending flips to the OLDEST edge PLUS the window (the don't-care commensurate corner). Uses the SHARED branch_timestamp_key so it matches the sort. Returns None if no branch has a resolvable date (caller then returns the tree unfiltered). Shared by server._compute_since_window_pivot AND client _compute_since_window_pivot_client (both delegate here) -- ends the duplication GPT-5.5 flagged.
# ]
def compute_since_window_pivot(
    nodes: list[dict[str, Any]] | None,
    *,
    window_seconds: int,
    sort_by: str | None,
    direction: str,
    cache_by_id: dict[str, dict[str, Any]] | None,
) -> int | None:
    """Form-A pivot: data leading-edge branch-date offset by the window.

    The window is anchored to the DATA, not wall-clock: ascending -> the
    newest branch-date in the final forest minus ``window_seconds``;
    descending -> the oldest branch-date plus ``window_seconds``. Returns
    ``None`` when no branch has a resolvable date.
    """
    if not nodes or sort_by not in ("created", "modified"):
        return None
    cache = cache_by_id or {}
    descending = str(direction or "asc").lower() == "desc"

    branch_dates: list[int] = []

    def walk(node: dict[str, Any], spine: list[tuple[str, dict[str, Any]]]) -> None:
        if not isinstance(node, dict):
            return
        here = spine + [(_id_of(node), node)]
        children = [c for c in (node.get("children") or []) if isinstance(c, dict)]
        if not children:
            k = branch_timestamp_key(here, sort_by=sort_by, cache_by_id=cache)
            if k is not None:
                branch_dates.append(k)
            return
        for ch in children:
            walk(ch, here)

    for top in nodes:
        walk(top, [])
    if not branch_dates:
        return None
    if descending:
        return min(branch_dates) + window_seconds
    return max(branch_dates) - window_seconds


# @beacon[
#   id=since-policy@prune-tree-since,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=GLIMPSE `since` PRUNE -- the shared leaf-branch filter run LAST (after Phase1/2/3 AND after the timestamp reorder), on the already-final sorted forest. Decomposes the forest into root->leaf branches (same DFS the sort uses), keeps a branch iff its branch-date (via the SHARED branch_timestamp_key) is beyond the pivot: ascending -> STRICTLY GREATER than pivot (most-recent tail; pivot node excluded); descending -> STRICTLY LESS (the commensurate 'oldest tail'). A branch with no resolvable date is DROPPED. Then re-merges surviving branches via reorder_tree_by_timestamp so straddled ancestors re-emit exactly as in the unfiltered render. Returns a NEW forest (inputs untouched); [] when nothing survives; the input unchanged when no prune applies. Shared by server._prune_tree_since AND client _prune_forest_since (both delegate here).
# ]
def prune_tree_since(
    nodes: list[dict[str, Any]] | None,
    *,
    pivot_ts: int | None,
    sort_by: str | None,
    direction: str,
    cache_by_id: dict[str, dict[str, Any]] | None,
) -> list[dict[str, Any]] | None:
    """Prune an already-final, already-sorted forest to the `since` window.

    Runs LAST -- after Phase 1/2/3 built the final visible set and the
    timestamp reorder ordered it. Keeps only leaf branches whose branch-date
    (computed with the SAME rule the sort uses, :func:`branch_timestamp_key`)
    lies beyond the pivot: ascending keeps ``branch_date > pivot`` (the
    most-recent tail, pivot node excluded); descending keeps
    ``branch_date < pivot`` (the commensurate oldest tail). A branch whose date
    can't be resolved is dropped. Surviving branches are re-merged into a tree
    by delegating to :func:`reorder_tree_by_timestamp` (so straddled ancestors
    re-emit their leaders exactly as in the full render). Returns a NEW forest;
    ``[]`` when nothing survives; the input unchanged when no prune applies.
    """
    if not nodes or pivot_ts is None or sort_by not in ("created", "modified"):
        return nodes
    cache = cache_by_id or {}
    descending = str(direction or "asc").lower() == "desc"

    # 1) Decompose into root->leaf branches (same DFS shape the sort uses),
    #    tracking which LEAF node objects survive the pivot test.
    kept_leaf_objs: set[int] = set()

    def walk(node: dict[str, Any], spine: list[tuple[str, dict[str, Any]]]) -> None:
        if not isinstance(node, dict):
            return
        here = spine + [(_id_of(node), node)]
        children = [c for c in (node.get("children") or []) if isinstance(c, dict)]
        if not children:
            k = branch_timestamp_key(here, sort_by=sort_by, cache_by_id=cache)
            if k is not None:
                keep = (k < pivot_ts) if descending else (k > pivot_ts)
                if keep:
                    kept_leaf_objs.add(id(node))
            return
        for ch in children:
            walk(ch, here)

    for top in nodes:
        walk(top, [])
    if not kept_leaf_objs:
        return []

    # 2) Rebuild a pruned forest keeping only paths terminating in a surviving
    #    leaf.
    def prune(node: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(node, dict):
            return None
        children = [c for c in (node.get("children") or []) if isinstance(c, dict)]
        if not children:
            return dict(node) if id(node) in kept_leaf_objs else None
        kept_children: list[dict[str, Any]] = []
        for ch in children:
            pr = prune(ch)
            if pr is not None:
                kept_children.append(pr)
        if not kept_children:
            return None
        out = dict(node)
        out["children"] = kept_children
        return out

    pruned_forest: list[dict[str, Any]] = []
    for top in nodes:
        pr = prune(top)
        if pr is not None:
            pruned_forest.append(pr)

    # 3) Re-run the reorder so the surviving branches are ordered + trie-merged
    #    identically to how they appear in the unfiltered sorted render.
    reordered = reorder_tree_by_timestamp(
        pruned_forest,
        sort_by=sort_by,
        direction=direction,
        cache_by_id=cache,
    )
    return reordered if reordered else pruned_forest


# @beacon[
#   id=since-policy@compute-curated-high-water-mark,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=GLIMPSE `since="curated"` FORM-B PIVOT (the self-maintaining curation cursor). Walks the /nodes-export cache subtree under root_uuid, finds every CURATED node (curated_predicate(name, note) True -- the caller injects f8_slice_policy.node_is_curated_for_prefixes, deliberately looser than slice MEMBERSHIP: --deprecated/--suppress variants still count, because deprecating/suppressing a tag is itself a curation act), computes each curated node's branch-date via the SHARED branch_timestamp_key over its root->leaf cache path, and returns the MAX (ascending; MIN descending) = the high-water mark. Returns None when NOTHING under root is curated (whole subtree is the uncurated tail). curated_predicate is passed IN (not imported) so this module needs no f8_slice_policy dependency -> zero import-cycle risk. server._compute_curated_high_water_mark delegates here.
# ]
def compute_curated_high_water_mark(
    *,
    cache_by_id: dict[str, dict[str, Any]],
    root_uuid: str,
    curated_predicate: Callable[[str, str], bool],
    sort_by: str | None,
    direction: str,
) -> int | None:
    """Form-B pivot: branch-date of the most-recent CURATED node under root.

    A node is "curated" iff ``curated_predicate(name, note)`` is True. The
    caller injects that predicate (in production, a partial over
    ``f8_slice_policy.node_is_curated_for_prefixes`` bound to the active slice
    prefixes) so this pure module needs no ``f8_slice_policy`` import — which is
    what keeps it free of any import cycle. The curation predicate is
    deliberately LOOSER than slice membership: ``--deprecated`` / ``--suppress``
    variants still count as curated, because deprecating/suppressing a tag is
    itself a curation act the user must not re-encounter.

    For each curated node we compute its branch-date with the SAME rule the
    sort/prune use (:func:`branch_timestamp_key` over its root->leaf cache path)
    and return the extremum (max ascending / min descending). Returns ``None``
    when nothing under root is curated (no high-water mark -> the whole subtree
    is the uncurated tail).
    """
    if sort_by not in ("created", "modified"):
        return None
    root = str(root_uuid or "").strip()
    if not root or root not in cache_by_id:
        return None
    descending = str(direction or "asc").lower() == "desc"

    # Build child lists once so we can (a) DFS the subtree and (b) reconstruct
    # each curated node's root->leaf-style ancestor path for the branch-date.
    children_by_parent: dict[str, list[dict[str, Any]]] = {}
    for n in cache_by_id.values():
        if not isinstance(n, dict):
            continue
        pid = n.get("parent_id") or n.get("parentId")
        if pid:
            children_by_parent.setdefault(str(pid), []).append(n)

    def _note_of(node: dict[str, Any]) -> str:
        return str(node.get("note") or node.get("no") or "")

    def _name_of(node: dict[str, Any]) -> str:
        return str(node.get("name") or node.get("nm") or "")

    curated_dates: list[int] = []
    visited: set[str] = set()

    # DFS from root, carrying the (id, node) spine so a curated node's
    # branch-date is computed over its true root->node path (matches the sort's
    # branch semantics for the 'modified' branch-max case; for 'created' only
    # the endpoint's own createdAt is used anyway).
    def walk(node: dict[str, Any], spine: list[tuple[str, dict[str, Any]]]) -> None:
        nid = _id_of(node)
        if not nid or nid in visited:
            return
        visited.add(nid)
        here = spine + [(nid, node)]
        if curated_predicate(_name_of(node), _note_of(node)):
            k = branch_timestamp_key(here, sort_by=sort_by, cache_by_id=cache_by_id)
            if k is not None:
                curated_dates.append(k)
        for ch in children_by_parent.get(nid, []):
            if isinstance(ch, dict):
                walk(ch, here)

    walk(cache_by_id[root], [])
    if not curated_dates:
        return None
    return min(curated_dates) if descending else max(curated_dates)
