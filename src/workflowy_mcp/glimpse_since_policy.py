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

UPDATE (July 2026): the client-side twins named above were ultimately DELETED
outright. Once every `since` call site (server + client) was routed through the
single orchestrator ``apply_since_to_forest`` below, the client had no reason
to keep even a delegating wrapper -- it imports and calls this module directly.
So the only remaining references to those old client method names are the
historical mentions in this docstring and in the two beacon comments below.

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


# @beacon[
#   id=since-policy@parse-since-item-count,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=Parse a Form-C `since` ITEM-COUNT token: 'last N' (optionally 'last N item[s]'), N a positive integer. Case-insensitive, whitespace-tolerant. Returns the integer N, or None when the token is not an item-count token at all (so the caller can fall through to the Form-A window grammar) OR is a malformed 'last ...' (N missing / non-integer / <= 0) -- the caller distinguishes 'not mine' from 'mine but bad' by first checking the 'last' prefix. THE single item-count grammar for every GLIMPSE `since` path; the readable 'last 10' spelling was chosen over a '10i' pseudo-unit so it never collides with the bare-number=days Form-A rule.
# ]
def parse_since_item_count(token: Any) -> int | None:
    """Parse a Form-C `since` item-count token (``last N``) into an int.

    Grammar: ``last <N>`` with an optional trailing ``item`` / ``items``
    (e.g. ``"last 10"``, ``"last 10 items"``). ``N`` must be a positive
    integer. Case-insensitive, whitespace-tolerant.

    Returns the integer ``N`` on a well-formed token, else ``None``. NOTE the
    ``None`` return is INTENTIONALLY ambiguous between 'this is not a `last N`
    token at all' (so a caller may fall through to :func:`parse_since_window`)
    and 'this IS a `last ...` token but malformed'. Callers that need to tell
    those apart test :func:`is_item_count_token` first (a cheap prefix check),
    then treat a ``None`` from *this* function as a malformed count -> loud
    error, exactly as :func:`parse_since_window` returning ``None`` on a
    non-blank token is treated as a malformed window.

    The readable ``last N`` spelling is deliberate: a bare number already means
    DAYS in :func:`parse_since_window` (``since="7"`` == one week), so an
    item-count token MUST carry an unambiguous marker. ``last`` reads clearly
    and cannot collide with the ``<number><unit>`` window grammar.
    """
    if token is None:
        return None
    s = str(token).strip().lower()
    if not s:
        return None
    parts = s.split()
    # Shape: 'last' <N> ['item'|'items'].
    if len(parts) < 2 or parts[0] != "last":
        return None
    if len(parts) == 3 and parts[2] not in ("item", "items"):
        return None
    if len(parts) > 3:
        return None
    num = parts[1]
    if not num.isdigit():
        return None
    n = int(num)
    if n <= 0:
        return None
    return n


# @beacon[
#   id=since-policy@is-item-count-token,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=Cheap prefix classifier: does this `since` token START the item-count family ('last ...')? Lets callers ROUTE a token to the item-count grammar (parse_since_item_count) vs the window grammar (parse_since_window) BEFORE parsing, so a malformed 'last banana' is reported as a bad item-count rather than silently falling through to the window parser. Pure; no I/O.
# ]
def is_item_count_token(token: Any) -> bool:
    """True iff ``token`` is (syntactically) an item-count token (``last ...``).

    A cheap prefix check used to ROUTE a `since` token to the item-count
    grammar rather than the window grammar. It matches the ``last`` keyword
    followed by whitespace (so ``"last"`` alone, ``"lastly"``, ``"7"`` do NOT
    match). It does NOT validate ``N`` -- that is :func:`parse_since_item_count`
    -- so ``"last banana"`` returns True here and then parses to ``None``,
    which the caller treats as a MALFORMED item-count (loud error) instead of
    silently trying the window grammar.
    """
    if token is None:
        return False
    s = str(token).strip().lower()
    return s == "last" or s.startswith("last ")


def _id_of(node: dict[str, Any]) -> str:
    return str(node.get("id") or node.get("uuid") or "")


# @beacon[
#   id=since-policy@collect-leaf-branches,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=Shared DFS that decomposes a node forest into its root->leaf BRANCHES, each a list of (uuid, node) from a top-level node down to a leaf (a node with no dict children). This is the ONE branch-collection walk reused by reorder_tree_by_timestamp, prune_tree_since, compute_since_window_pivot, AND prune_tree_to_last_leaf_count -- the definition of 'leaf' (no VISIBLE/dict children; hidden descendants are absent from the final forest) is therefore single-sourced, which is exactly what makes item-count's 'count only leaves' rule fall out for free. Preserves DFS/document order of leaves. Pure; inputs never mutated.
# ]
def collect_leaf_branches(
    nodes: list[dict[str, Any]] | None,
) -> list[list[tuple[str, dict[str, Any]]]]:
    """Decompose a forest into root->leaf branches in DFS (document) order.

    Each branch is a list of ``(uuid, node)`` pairs from a top-level node down
    to a LEAF -- a node with no ``dict`` children in ``children``. Because the
    final render forest never contains hidden descendants, 'leaf' here is
    exactly 'no visible descendants', which is the definition item-count needs.

    The ONE branch-collection walk shared by the reorder, the window pivot, the
    since prune, and the item-count prune, so the leaf definition + branch
    order can never drift between them. Pure; ``nodes`` are never mutated.
    """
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

    for top in (nodes or []):
        walk(top, [])
    return branches


# @beacon[
#   id=since-policy@rebuild-forest-from-kept-leaves,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=Shared prune-rebuild: given a forest and a set of KEPT leaf node object ids (id(node)), rebuild a NEW forest keeping only root->leaf paths that terminate in a kept leaf (connective ancestors preserved; dead branches dropped). Returns shadow dicts (inputs never mutated). Reused by prune_tree_since AND prune_tree_to_last_leaf_count so the 'keep the paths to these surviving leaves' mechanic is single-sourced; the two differ ONLY in HOW they choose the kept-leaf set (date-vs-pivot vs the last-N-in-order).
# ]
def _rebuild_forest_from_kept_leaves(
    nodes: list[dict[str, Any]],
    kept_leaf_objs: set[int],
) -> list[dict[str, Any]]:
    """Rebuild a forest keeping only paths terminating in a kept leaf.

    ``kept_leaf_objs`` is a set of ``id(node)`` identities for the LEAF node
    objects to keep (identity, not uuid, so repeated-uuid straddled ancestors
    are irrelevant -- we key on the physical leaf object the branch walk saw).
    Connective ancestors of a surviving leaf are kept; a subtree with no
    surviving leaf is dropped. Returns NEW shadow dicts; inputs untouched.
    """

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

    out_forest: list[dict[str, Any]] = []
    for top in nodes:
        pr = prune(top)
        if pr is not None:
            out_forest.append(pr)
    return out_forest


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
#   comment=GLIMPSE `since` Form-A (time-window) PIVOT. Data-relative leading edge: pivot = the branch-date of the MOST RECENT leaf branch in the ALREADY-FINAL forest (ascending) MINUS the window -- so 'last 1 week' on data whose newest branch is 2 years old means the week ENDING at that 2-year-old edge, NOT wall-clock now. Descending flips to the OLDEST edge PLUS the window (the don't-care commensurate corner). Uses the SHARED branch_timestamp_key so it matches the sort. Returns None if no branch has a resolvable date (caller then returns the tree unfiltered). Shared by the server (_compute_since_window_pivot delegates here) and, historically, a client twin (_compute_since_window_pivot_client) that has since been DELETED -- the client now reaches `since` only through apply_since_to_forest. Ends the duplication GPT-5.5 flagged.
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
#   comment=GLIMPSE `since` PRUNE -- the shared leaf-branch filter run LAST (after Phase1/2/3 AND after the timestamp reorder), on the already-final sorted forest. Decomposes the forest into root->leaf branches (same DFS the sort uses), keeps a branch iff its branch-date (via the SHARED branch_timestamp_key) is beyond the pivot: ascending -> STRICTLY GREATER than pivot (most-recent tail; pivot node excluded); descending -> STRICTLY LESS (the commensurate 'oldest tail'). A branch with no resolvable date is DROPPED. Then re-merges surviving branches via reorder_tree_by_timestamp so straddled ancestors re-emit exactly as in the unfiltered render. Returns a NEW forest (inputs untouched); [] when nothing survives; the input unchanged when no prune applies. Shared by the server (_prune_tree_since delegates here) and, historically, a client twin (_prune_forest_since) that has since been DELETED -- the client now reaches `since` only through apply_since_to_forest.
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

    # 1) Decompose into root->leaf branches (the SHARED walk), keeping the LEAF
    #    node objects whose branch-date survives the pivot test.
    kept_leaf_objs: set[int] = set()
    for branch in collect_leaf_branches(nodes):
        k = branch_timestamp_key(branch, sort_by=sort_by, cache_by_id=cache)
        if k is None:
            continue
        keep = (k < pivot_ts) if descending else (k > pivot_ts)
        if keep:
            kept_leaf_objs.add(id(branch[-1][1]))
    if not kept_leaf_objs:
        return []

    # 2) Rebuild the pruned forest keeping only paths to a surviving leaf (the
    #    SHARED rebuild).
    pruned_forest = _rebuild_forest_from_kept_leaves(nodes, kept_leaf_objs)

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


# @beacon[
#   id=since-policy@prune-tree-to-last-leaf-count,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=GLIMPSE `since="last N"` FORM-C prune -- the ITEM-COUNT tail filter. Runs LAST, exactly like the date prune, on the already-final (optionally sorted) forest, but is orthogonal to the sort: it does NOT require sort_by (unlike Form A/B whose pivot is a branch-DATE) because 'the last N' is defined purely by the forest's CURRENT leaf order. Counts LEAVES only (a node with no dict children in the final forest; hidden descendants are already absent) via the SHARED collect_leaf_branches, keeps the LAST N leaf branches in that order (the tail: most-recent under an ascending chronological sort, earliest under descending, last-in-document-order when unsorted), and rebuilds via the SHARED _rebuild_forest_from_kept_leaves. When N >= leaf count the whole forest is returned unchanged (by identity of the kept set). Does NOT re-sort/re-merge -- the input order IS the truth (first pass: no nestedness weighting; a subtree with K leaves consumes K of the count). Returns a NEW forest; [] only if the forest has no leaves at all. Pure; inputs never mutated.
# ]
def prune_tree_to_last_leaf_count(
    nodes: list[dict[str, Any]] | None,
    *,
    count: int,
) -> list[dict[str, Any]] | None:
    """Keep only the LAST ``count`` leaf branches of the final forest.

    The Form-C item-count tail. Unlike the date forms this is ORTHOGONAL to
    the sort -- 'the last N' is defined by the forest's CURRENT leaf order,
    which is:
      * the most-recent tail under an ascending created/modified sort,
      * the earliest tail under a descending sort,
      * the last N leaves in document order when unsorted.
    So it does NOT require an active ``sort_by`` (the guard is relaxed for it).

    Counting is by LEAF only (first pass: no nestedness weighting), using the
    SHARED :func:`collect_leaf_branches` so 'leaf' means exactly 'no visible
    descendants in the final forest' -- consistent with every other transform.
    A subtree with K leaves therefore consumes K of the count. When ``count``
    is >= the number of leaves the whole forest is returned unchanged.

    We deliberately do NOT re-sort or re-merge: the caller has already produced
    the final order (natural or timestamp-sorted), and item-count is a pure
    tail SELECTION over that order. We keep the surviving-leaf paths via the
    SHARED :func:`_rebuild_forest_from_kept_leaves`, which preserves the
    forest's existing structure/order for the kept branches. Returns a NEW
    forest; the input is never mutated; ``[]`` only when there are no leaves.
    """
    if not nodes:
        return nodes
    try:
        n = int(count)
    except (TypeError, ValueError):
        return nodes
    if n <= 0:
        return []
    branches = collect_leaf_branches(nodes)
    if not branches:
        return []
    if n >= len(branches):
        # Nothing to trim: the whole forest is the tail. Return it unchanged
        # (no rebuild needed -- identical structure + order).
        return nodes
    kept_leaf_objs = {id(branch[-1][1]) for branch in branches[-n:]}
    return _rebuild_forest_from_kept_leaves(nodes, kept_leaf_objs)


# @beacon[
#   id=since-policy@classify-since-token,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=THE single classifier for a `since` token's FORM + PRECONDITIONS, consulted by BOTH the cheap upstream fail-fast guard (glimpse() dispatcher + the modal handlers' early reject) AND the final apply_since_to_forest application, so the rule set (which form, does it require a sort, does it require a slice group, is the token malformed) lives in ONE place and the two layers only differ in WHEN they consult it and WHICH dispatch facts they supply (only the dispatcher knows 'is a slice_group present?'). Returns {form, requires_sort, requires_slice_group, error}. form is 'item_count'|'window'|'curated'|None (None => no `since`). error is a human string for a MALFORMED token (bad 'last N' / bad window); the sort/slice-group PRECONDITIONS are reported as booleans (the caller combines them with the facts it owns to decide whether to reject). Pure; no I/O; adding a new `since` value = one edit here + its prune in apply_since_to_forest, and the upstream guards inherit the new preconditions for free.
# ]
def classify_since_token(token: Any) -> dict[str, Any]:
    """Classify a `since` token's form + preconditions (the shared rule set).

    The ONE place the `since` grammar/preconditions live, consulted by both
    the cheap upstream fail-fast guard and the final :func:`apply_since_to_forest`
    application, so neither re-decides. Returns a dict::

        {
          "form": "item_count" | "window" | "curated" | None,
          "requires_sort": bool,       # this form's pivot is a branch-DATE
          "requires_slice_group": bool,  # this form needs slice membership
          "error": str | None,         # set iff the token is MALFORMED
        }

    * ``form=None`` (and all flags False, no error) means no `since` was
      requested (blank/None token) -- a clean passthrough.
    * ``error`` is set ONLY for a malformed token (a bad ``last N`` count or an
      unparseable window). Preconditions (needs a sort / needs a slice group)
      are NOT errors here -- they are reported as booleans so the caller can
      combine them with the facts IT owns (e.g. 'is a slice_group present?',
      which this pure module cannot know) and decide whether to reject.

    Precondition truth table:
      * item_count (``last N``): requires_sort=False, requires_slice_group=False
        (the tail is defined by the forest's current order, no date needed).
      * window (``1w`` / ``3d`` / bare number = days): requires_sort=True
        (pivot is a branch-date), requires_slice_group=False.
      * curated: requires_sort=True AND requires_slice_group=True (the slice
        group's tag set is what DEFINES 'curated').
    """
    tok = str(token).strip() if token is not None else ""
    if not tok:
        return {
            "form": None,
            "requires_sort": False,
            "requires_slice_group": False,
            "error": None,
        }

    # Form C: item-count ("last N") -- orthogonal to the sort.
    if is_item_count_token(tok):
        n = parse_since_item_count(tok)
        return {
            "form": "item_count",
            "requires_sort": False,
            "requires_slice_group": False,
            "error": (
                None if n is not None else (
                    f"Could not parse since={tok!r} as an item count. Use "
                    "'last N' (a positive integer), e.g. 'last 10' or "
                    "'last 10 items'."
                )
            ),
        }

    # Form B: curated cursor -- needs both a sort and a slice group.
    if tok.lower() == "curated":
        return {
            "form": "curated",
            "requires_sort": True,
            "requires_slice_group": True,
            "error": None,
        }

    # Form A: time window -- needs a sort; malformed token is a loud error.
    window = parse_since_window(tok)
    return {
        "form": "window",
        "requires_sort": True,
        "requires_slice_group": False,
        "error": (
            None if window is not None else (
                f"Could not parse since={tok!r}. Use a duration like '1w', "
                "'3d', '12h', '90m', '45s' (a bare number means days), an item "
                "count 'last N', or 'curated'."
            )
        ),
    }


# @beacon[
#   id=since-policy@apply-since-to-forest,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=THE single `since` orchestrator: given an already-final, already-sorted forest + the raw `since` token, it OWNS the whole decision -- classify the form (item-count 'last N' | curated cursor | time window), enforce/relax the sort requirement per form (Form C needs NO sort; Forms A/B require created|modified), compute the pivot (window: data-leading-edge here; curated: use the injected curated_pivot_ts precomputed upstream over the slice group's tag set), run the matching prune (prune_tree_to_last_leaf_count | prune_tree_since), and build the since_applied echo ({form, ...}). Returns (pruned_nodes, since_applied, error) -- error is a human string when the token is malformed / needs-a-sort so the surface fails loudly; since_applied is None when no `since` was requested. This collapses the ~5 hand-rolled since-application blocks (cache GLIMPSE tail, live-DOM GLIMPSE x2, slice modal, DOM modal) into ONE call each, dissolving the pre-existing Form-A/B duplication AND making Form C a single-site addition. Pure; no I/O (curated pivot is injected, not computed here).
# ]
def apply_since_to_forest(
    nodes: list[dict[str, Any]] | None,
    *,
    since_token: Any,
    sort_by: str | None,
    direction: str,
    cache_by_id: dict[str, dict[str, Any]] | None,
    curated_pivot_ts: int | None = None,
) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None, str | None]:
    """Classify + apply a `since` token to an already-final, already-sorted forest.

    THE single entry point every GLIMPSE render surface calls for `since`, so
    form-detection, the require-sort-or-not rule, pivot computation, the prune,
    and the ``since_applied`` echo live in ONE place (ending the ~5-way
    duplication of the hand-rolled since blocks).

    Parameters
    ----------
    nodes : the FINAL, already-sorted forest (Phase 1-4 + timestamp sort done).
    since_token : the raw `since` string (``"last 10"`` | ``"1w"`` | ``"curated"``
        | ...). Blank/None means 'no since' -> a clean passthrough.
    sort_by / direction / cache_by_id : the ACTIVE sort context (needed by the
        date forms; item-count ignores them).
    curated_pivot_ts : for Form B only -- the curation high-water mark the
        SURFACE precomputed over its slice group's tag set (this pure module
        does not know slice membership). Ignored by Forms A / C. ``None`` here
        with a ``curated`` token means 'nothing curated yet' (whole forest is
        the uncurated tail -> no prune, honest echo).

    Returns
    -------
    ``(out_nodes, since_applied, error)``:
      * ``error`` (str) set -> the token was malformed or needs a sort it lacks;
        ``out_nodes`` is the input unchanged and ``since_applied`` is None. The
        surface should surface the error and refuse (as the existing paths do).
      * ``error`` None, ``since_applied`` None -> no `since` was requested
        (blank token); ``out_nodes`` is the input unchanged.
      * ``error`` None, ``since_applied`` a dict -> the form fired (or was a
        valid no-op, e.g. an unresolvable pivot / N>=leafcount); ``out_nodes``
        is the pruned forest (possibly ``[]`` for an empty window, a VALID
        answer). ``since_applied`` always honestly reports the requested form.
    """
    tok = str(since_token).strip() if since_token is not None else ""
    if not tok:
        return nodes, None, None

    # Consult the SHARED classifier (the same one the upstream fail-fast guard
    # uses) so the form + preconditions are decided in ONE place. We re-check
    # the malformed-token error + the sort precondition HERE too (belt and
    # suspenders): apply_since_to_forest is also called on paths whose upstream
    # guard already validated, so a redundant-but-cheap re-check keeps this pure
    # function correct in isolation and independently testable.
    _cls = classify_since_token(tok)
    if _cls["error"]:
        return nodes, None, _cls["error"]

    _sort_active = sort_by in ("created", "modified")

    # ---- Form C: item-count ("last N") -- ORTHOGONAL to the sort ------------
    if _cls["form"] == "item_count":
        n = parse_since_item_count(tok)
        pruned = prune_tree_to_last_leaf_count(nodes, count=n)
        out = pruned if pruned else []
        since_applied = {"form": "item_count", "count": n}
        return out, since_applied, None

    # ---- Forms A / B: date pivot -- REQUIRE an active created|modified sort -
    if _cls["requires_sort"] and not _sort_active:
        return (
            nodes,
            None,
            (
                "`since` requires an active created or modified sort (the pivot "
                "is a branch date). Pick a sort, use an item count "
                "('last N'), or clear `since`."
            ),
        )

    # ---- Form B: curated cursor -- pivot precomputed upstream & injected ----
    if _cls["form"] == "curated":
        pivot = curated_pivot_ts
        if pivot is None:
            # Nothing curated yet -> the whole forest IS the uncurated tail.
            # Not an error: honest echo, no prune.
            return (
                nodes,
                {
                    "form": "curated",
                    "pivot_ts": None,
                    "note": (
                        "nothing under root is curated yet; whole subtree IS "
                        "the uncurated tail (no high-water mark to prune "
                        "against)"
                    ),
                },
                None,
            )
        pruned = prune_tree_since(
            nodes,
            pivot_ts=pivot,
            sort_by=sort_by,
            direction=direction,
            cache_by_id=cache_by_id,
        )
        out = pruned if pruned else []
        return out, {"form": "curated", "pivot_ts": pivot}, None

    # ---- Form A: time window ------------------------------------------------
    # (classify_since_token already validated the token above, so window parses.)
    window = parse_since_window(tok)
    pivot = compute_since_window_pivot(
        nodes,
        window_seconds=window,
        sort_by=sort_by,
        direction=direction,
        cache_by_id=cache_by_id,
    )
    if pivot is None:
        # No dateable branch -> no prune (honest echo, not an error).
        return (
            nodes,
            {"form": "window", "pivot_ts": None, "note": "no resolvable pivot; not pruned"},
            None,
        )
    pruned = prune_tree_since(
        nodes,
        pivot_ts=pivot,
        sort_by=sort_by,
        direction=direction,
        cache_by_id=cache_by_id,
    )
    out = pruned if pruned else []
    return out, {"form": "window", "pivot_ts": pivot}, None
