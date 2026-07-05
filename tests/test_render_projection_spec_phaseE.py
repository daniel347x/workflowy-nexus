"""Phase E audit lock: route the SERVER through RenderProjectionSpec.

Background
----------
Phase E of the cache-render-request refactor finishes what Phases A-D began on
the CLIENT: it routes the SERVER (server.py's cache-projected render origins)
through the ONE normalized ``RenderProjectionSpec`` object, instead of the
current scattered-locals + parallel ``_compose_render_scope`` hand-assembly.

The two-agent audit (GPT-5.5 + Claude Opus 4.8) verified, by grep + snippet,
that at the START of Phase E:

  * ``RenderProjectionSpec`` is NEVER imported or constructed in ``server.py``
    (it appears there only inside comments/docstrings).
  * ``normalize_from_glimpse_args`` / ``normalize_from_modal_frame`` /
    ``to_render_scope_fields`` are used ONLY by the class + its own tests --
    never by any server call site.

This module encodes that audit as a TRIPWIRE so the migration is self-
announcing:

  * ``test_e0_server_does_not_yet_construct_spec`` locks the honest STARTING
    state (a plain passing test). As Phase E progresses it will be inverted /
    removed with intent.
  * ``test_server_routes_through_render_projection_spec`` is the TARGET,
    marked ``xfail(strict=True)``. It fails-as-expected today; the moment E2
    wires the first server call site onto the object it will XPASS, which
    ``strict=True`` reports as a hard FAILURE -- loudly forcing the marker to
    be removed and the target locked in. (This is the "add an audit test
    asserting the server actually uses RenderProjectionSpec once E begins"
    step from the Phase E baton.)

All pure: no network, no cache, no I/O -- these read the server module's
source text and object graph only.
"""

import ast
import inspect
import os
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SRC = os.path.join(_REPO_ROOT, "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

import workflowy_mcp.server as srv  # noqa: E402


def _server_source() -> str:
    """The full server.py source text (read once, from the imported module)."""
    return inspect.getsource(srv)


def _referenced_names(source: str) -> set[str]:
    """Every ast.Name / attribute-root identifier referenced as CODE.

    Parses the module and collects identifiers that appear in executable
    positions (Name nodes + the ``.attr`` chain roots), so a mention that
    lives ONLY inside a string literal or a ``#`` comment does NOT count as a
    real code reference. This is what lets the tripwire distinguish "the
    server actually constructs/uses the object" from "the server mentions the
    class name in a docstring".
    """
    tree = ast.parse(source)
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            # capture ``X`` in ``X.attr`` / ``X.a.b`` (root of the chain)
            root = node
            while isinstance(root, ast.Attribute):
                root = root.value
            if isinstance(root, ast.Name):
                names.add(root.id)
    return names


# ---------------------------------------------------------------------------
# E1 (Phase E begun) -- the server NOW references RenderProjectionSpec as code.
#
# The E0 starting-state lock (test_e0_server_does_not_yet_construct_spec) has
# been RETIRED with intent: as of E1 the server imports RenderProjectionSpec
# and adds the spec-aware render_scope bridge (_compose_render_scope_from_spec),
# so the honest starting state no longer holds. The TARGET tripwire below is
# now flipped OFF xfail and asserts the invariant positively.
# ---------------------------------------------------------------------------
def test_server_routes_through_render_projection_spec():
    source = _server_source()
    names = _referenced_names(source)
    # The object itself must be referenced as code (imported + used) ...
    assert "RenderProjectionSpec" in names
    # ... and the E1 spec-aware bridge to the ONE render_scope composer exists
    # (the seam every downstream server origin composes render_scope through).
    assert "_compose_render_scope_from_spec" in source


# ---------------------------------------------------------------------------
# E1 -- SPEC-AWARE COMPOSER BRIDGE equivalence.
#
# _compose_render_scope_from_spec(spec) must produce the BYTE-IDENTICAL
# render_scope dict the legacy scalar _compose_render_scope(...) produces for
# the SAME resolved scope, across every scope cell. This is the transition
# lock that lets E3/E4/E5 migrate call sites onto the bridge with zero
# behavior change, and (once E6 removes the scalar call sites) guarantees the
# bridge remains a faithful delegate of the ONE composer.
#
# Import RenderProjectionSpec locally so the module top stays a pure source
# audit (it AST-parses server.py; it does not otherwise need the spec class).
# ---------------------------------------------------------------------------
from workflowy_mcp.cache_render_spec import RenderProjectionSpec  # noqa: E402


def _assert_bridge_matches_scalar(spec, scalar_kwargs, *, too_many=False):
    """Assert the spec-bridge scope == the legacy scalar scope for one cell."""
    from_spec = srv._compose_render_scope_from_spec(
        spec, search_too_many_variants=too_many
    )
    from_scalar = srv._compose_render_scope(
        search_too_many_variants=too_many, **scalar_kwargs
    )
    assert from_spec == from_scalar, (
        f"bridge != scalar for spec.kind={spec.kind!r}\n"
        f"  spec  : {from_spec}\n"
        f"  scalar: {from_scalar}"
    )
    return from_spec


def test_bridge_equiv_raw_root():
    spec = RenderProjectionSpec.normalize_from_glimpse_args(root_uuid="root-uuid")
    scalar = dict(
        group_id=None, group_name=None, root_uuid="root-uuid",
        is_raw_dump=True, root_overridden=False, sort_by=None,
        sort_direction="asc", since="", headings_only=False,
        match_scope="name_and_note", descend_policy="all",
    )
    scope = _assert_bridge_matches_scalar(spec, scalar)
    assert scope["kind"] == "raw_root"


def test_bridge_equiv_slice():
    spec = RenderProjectionSpec.normalize_from_glimpse_args(
        slice_group="g", sort_by="created", sort_direction="desc",
    ).with_overrides(group_id="g", group_name="G", root_uuid="grp-root")
    scalar = dict(
        group_id="g", group_name="G", root_uuid="grp-root",
        is_raw_dump=False, root_overridden=False, sort_by="created",
        sort_direction="desc", since="", headings_only=False,
        match_scope="name_and_note", descend_policy="all",
    )
    scope = _assert_bridge_matches_scalar(spec, scalar)
    assert scope["kind"] == "slice"


def test_bridge_equiv_slice_override():
    spec = RenderProjectionSpec.normalize_from_glimpse_args(
        slice_group="g", root_uuid="override-root", match_scope="name",
        headings_only=True, since="1w", sort_by="modified",
    ).with_overrides(group_id="g", group_name="G", root_uuid="override-root")
    scalar = dict(
        group_id="g", group_name="G", root_uuid="override-root",
        is_raw_dump=False, root_overridden=True, sort_by="modified",
        sort_direction="asc", since="1w", headings_only=True,
        match_scope="name", descend_policy="all",
    )
    scope = _assert_bridge_matches_scalar(spec, scalar)
    assert scope["kind"] == "slice_override"


def test_bridge_equiv_descend_policy_stop_at_child_anchors():
    spec = RenderProjectionSpec.normalize_from_glimpse_args(
        root_uuid="root-uuid", descend_policy="stop_at_child_anchors",
    )
    scalar = dict(
        group_id=None, group_name=None, root_uuid="root-uuid",
        is_raw_dump=True, root_overridden=False, sort_by=None,
        sort_direction="asc", since="", headings_only=False,
        match_scope="name_and_note", descend_policy="stop_at_child_anchors",
    )
    scope = _assert_bridge_matches_scalar(spec, scalar)
    assert scope["descend_policy"] == "stop_at_child_anchors"
    assert scope["live_gui_sync_supported"] is False


def test_bridge_equiv_search_too_many_variants():
    spec = RenderProjectionSpec.normalize_from_glimpse_args(
        slice_group="g",
    ).with_overrides(group_id="g", group_name="G", root_uuid="grp-root")
    scalar = dict(
        group_id="g", group_name="G", root_uuid="grp-root",
        is_raw_dump=False, root_overridden=False, sort_by=None,
        sort_direction="asc", since="", headings_only=False,
        match_scope="name_and_note", descend_policy="all",
    )
    scope = _assert_bridge_matches_scalar(spec, scalar, too_many=True)
    assert scope["live_gui_sync_skipped_reason"] == "too_many_variants"


def _lightning_case(lightning):
    spec = RenderProjectionSpec.normalize_from_glimpse_args(
        root_uuid="lr-root", lightning=lightning,
    )
    scalar = dict(
        group_id=None, group_name=None, root_uuid="lr-root",
        is_raw_dump=False, root_overridden=False, sort_by=None,
        sort_direction="asc", since="", headings_only=False,
        match_scope="name_and_note", descend_policy="all",
        lightning=lightning,
    )
    return _assert_bridge_matches_scalar(spec, scalar)


def test_bridge_equiv_lightning_gather():
    scope = _lightning_case({"mode": "gather", "match_scope": "name_and_note"})
    assert scope["kind"] == "lightning_rod"
    assert scope["content_format"] == "raw_text"
    assert scope["tree_mode"] == "root_only"
    assert scope["selection"]["mode"] == "gather"


def test_bridge_equiv_lightning_render_tags():
    scope = _lightning_case(
        {"mode": "render_tags", "tags": ["monitor", "dell"], "match_scope": "name"}
    )
    assert scope["selection"]["tags"] == ["monitor", "dell"]
    assert scope["workflowy_search_equivalent"] is True


def test_bridge_equiv_lightning_render_search():
    scope = _lightning_case(
        {"mode": "render_search", "query": "invoice OR receipt",
         "query_mode": "smart", "match_scope": "name_and_note"}
    )
    assert scope["selection"]["query"] == "invoice OR receipt"
    assert scope["selection"]["query_mode"] == "smart"


def test_bridge_equiv_lightning_render_symbols():
    scope = _lightning_case(
        {"mode": "render_symbols", "symbols": ["foo", "bar"],
         "root_uuids": ["r1", "r2"], "favor": "symbol",
         "match_scope": "name_and_note"}
    )
    assert scope["selection"]["symbols"] == ["foo", "bar"]
    assert scope["selection"]["root_uuids"] == ["r1", "r2"]
    assert scope["selection"]["favor"] == "symbol"
    assert scope["selection_kind"] == "symbols"


# ---------------------------------------------------------------------------
# E5 -- PUSH FRAME derived from ONE spec. The push originator
# (_glimpse_push_slice_to_modal) builds ONE resolved RenderProjectionSpec and
# DERIVES the flat apply_slice_in_dock frame fields from it (rather than
# re-assembling from scattered locals). These lock the derivation contract:
# the frame's sort_by is the INTERNAL form (sort_by_internal), and
# match_scope / descend_policy / headings_only / since come from the spec.
# ---------------------------------------------------------------------------
def test_e5_push_frame_fields_derived_from_spec_slice():
    # A slice push: group_id + view knobs -> the frame fields the push derives.
    spec = RenderProjectionSpec.normalize_from_glimpse_args(
        group_id="grp-x",
        match_scope="name",
        descend_policy="stop_at_child_anchors",
        sort_by="created",
        sort_direction="desc",
        since="1w",
        headings_only=True,
    )
    # sort_by on the wire frame is the INTERNAL form (created/modified/None).
    assert spec.sort_by_internal() == "created"
    assert spec.sort_direction == "desc"
    assert spec.headings_only is True
    assert spec.descend_policy == "stop_at_child_anchors"
    assert spec.match_scope == "name"
    assert spec.since == "1w"
    assert spec.kind == "slice"
    assert spec.group_id == "grp-x"


def test_e5_push_frame_fields_derived_from_spec_raw_root():
    # A raw-dump root push: no sort -> internal None; defaults elsewhere.
    spec = RenderProjectionSpec.normalize_from_glimpse_args(
        root_uuid="root-x",
        sort_by=None,
        sort_direction="asc",
        since="",
        headings_only=False,
    )
    assert spec.sort_by_internal() is None
    assert spec.since == ""  # -> frame omits `since`
    assert spec.headings_only is False
    assert spec.descend_policy == "all"
    assert spec.kind == "raw_root"


def test_e5_push_frame_lightning_is_opaque_on_spec():
    # A lightning push: the opaque selection rides on spec.lightning verbatim.
    lightning = {"mode": "render_tags", "tags": ["a", "b"], "match_scope": "name"}
    spec = RenderProjectionSpec.normalize_from_glimpse_args(
        root_uuid="root-x", lightning=lightning,
    )
    assert spec.kind == "lightning_rod"
    assert spec.lightning == lightning


# ---------------------------------------------------------------------------
# OPAQUE WIRE: to_render_spec_blob <-> from_render_spec_blob round-trip, and
# normalize_from_modal_frame reading the render_spec blob as the SOLE
# scope/view wire contract (no flat-field fallback).
# ---------------------------------------------------------------------------
def _roundtrip(spec):
    return RenderProjectionSpec.from_render_spec_blob(spec.to_render_spec_blob())


def test_e2_blob_roundtrip_all_cells():
    cases = [
        RenderProjectionSpec.normalize_from_glimpse_args(root_uuid="u"),  # raw_root
        RenderProjectionSpec.normalize_from_glimpse_args(slice_group="g"),  # slice
        RenderProjectionSpec.normalize_from_glimpse_args(  # slice_override
            slice_group="g", root_uuid="u", match_scope="name",
            descend_policy="stop_at_child_anchors", sort_by="modified",
            sort_direction="desc", since="3d", headings_only=True,
        ),
        RenderProjectionSpec.normalize_from_glimpse_args(  # lightning gather
            root_uuid="u", lightning={"mode": "gather", "match_scope": "name"},
        ),
        RenderProjectionSpec.normalize_from_glimpse_args(  # lightning render_symbols
            lightning={"mode": "render_symbols", "symbols": ["f"],
                       "root_uuids": ["r1"], "favor": "symbol"},
        ),
    ]
    for spec in cases:
        rt = _roundtrip(spec)
        assert rt == spec, f"round-trip lost fidelity for {spec.kind}:\n{spec}\n{rt}"


def test_modal_frame_reads_render_spec_blob():
    # The nested render_spec blob is the SOLE scope/view contract on the wire.
    # Any stray top-level keys are transport envelope only and are NEVER read
    # as scope -- so a contradictory top-level field can never leak in.
    src = RenderProjectionSpec.normalize_from_glimpse_args(
        slice_group="grp-blob", root_uuid="root-blob", match_scope="name",
        sort_by="created",
    ).with_overrides(group_name="Blob Group")
    frame = {
        "render_spec": src.to_render_spec_blob(),
        # Stray top-level keys (NOT part of the wire contract) MUST be ignored:
        "group_id": "WRONG", "root_uuid": "WRONG", "sort_by": "modified",
        "match_scope": "name_and_note",
    }
    got = RenderProjectionSpec.normalize_from_modal_frame(frame)
    assert got.kind == "slice_override"
    assert got.group_id == "grp-blob"
    assert got.root_uuid == "root-blob"
    assert got.match_scope == "name"
    assert got.sort_by == "created"


def test_modal_frame_no_blob_is_default_spec():
    # No render_spec on the frame -> the all-default spec (raw_root, no root).
    # There is NO flat-field fallback: stray top-level scope keys are ignored,
    # so a scope-less frame is a raw_root with root_uuid=None (the caller's own
    # scope validation then rejects it).
    frame = {
        "group_id": "grp-flat", "root_uuid": "root-flat",
        "descend_policy": "stop_at_child_anchors", "sort_by": "modified",
        "match_scope": "name", "headings_only": True,
    }
    got = RenderProjectionSpec.normalize_from_modal_frame(frame)
    assert got.kind == "raw_root"
    assert got.group_id is None
    assert got.root_uuid is None
    assert got.descend_policy == "all"
    assert got.sort_by == "none"
    assert got.match_scope == "name_and_note"
    assert got.headings_only is False


def test_modal_frame_empty_blob_is_default_spec():
    # A present-but-empty render_spec ({}) yields the all-default spec too;
    # stray top-level keys are still not read as scope.
    frame = {"render_spec": {}, "group_id": "grp-flat"}
    got = RenderProjectionSpec.normalize_from_modal_frame(frame)
    assert got.kind == "raw_root"
    assert got.group_id is None


# ---------------------------------------------------------------------------
# E7 -- SINGLE render_scope BIRTHPLACE audit. Invariant 3/6: render_scope is
# constructed at EXACTLY ONE server-side site (the scalar _compose_render_scope
# assembler), reached ONLY through the spec-aware bridge
# _compose_render_scope_from_spec. After E1/E3/E4/E5 there must be NO remaining
# scalar _compose_render_scope(...) CALL anywhere except the single delegate
# inside the bridge -- every render origin composes its echo FROM a spec. This
# AST audit locks that so a future edit cannot silently reintroduce a second
# (parallel, drift-prone) scope-assembly call site.
# ---------------------------------------------------------------------------
def _count_calls(source: str, func_name: str) -> int:
    tree = ast.parse(source)
    n = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                and node.func.id == func_name:
            n += 1
    return n


def test_e7_single_render_scope_birthplace():
    source = _server_source()
    # The scalar assembler is CALLED exactly once (the delegate inside the
    # spec-aware bridge). Every other render origin goes through the bridge.
    assert _count_calls(source, "_compose_render_scope") == 1, (
        "expected exactly ONE _compose_render_scope(...) call (the delegate "
        "inside _compose_render_scope_from_spec); a second call means a "
        "parallel render_scope-assembly site was reintroduced -- route it "
        "through _compose_render_scope_from_spec instead."
    )
    # The bridge exists and is the seam every server origin uses.
    assert _count_calls(source, "_compose_render_scope_from_spec") >= 1


def test_e7_no_originator_side_render_scope_fabrication_in_client():
    # The client must ADOPT the server-emitted render_scope, never FABRICATE
    # one. It has no _compose_render_scope; its only scope handling is
    # normalizeRenderScopeToSpec (adopt) + dockedSliceContext.render_spec.
    import os as _os
    js_path = _os.path.join(
        _REPO_ROOT, "workflowy-glimpse-cache", "glimpse-cache-client.js"
    )
    with open(js_path, "r", encoding="utf-8") as f:
        js = f.read()
    # No client-side render_scope FACTORY (the client adopts, never builds a
    # scope from scratch): the server-side assembler name must not appear as a
    # client function.
    assert "function _compose_render_scope" not in js
    # The adopt path exists (fan-in from the server echo).
    assert "normalizeRenderScopeToSpec" in js
    # The client packs the request spec on the wire (E2 opaque wire).
    assert "frame.render_spec" in js
