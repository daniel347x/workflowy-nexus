"""RenderProjectionSpec — the one normalized cache-render request object.

Phase A of the "cache render request object" refactor (HANDOFF spec,
``__CURATION__/HANDOFF_cache_render_request_refactor_spec.md``). This module
introduces the object and its normalizers ONLY; it changes NO behavior on its
own. Callers are migrated onto it in later phases (B/C/D). Until then this
module is defined-but-not-yet-load-bearing, exactly as the migration plan's
"Phase A — introduce object without behavior change" step prescribes.

WHY THIS EXISTS
---------------
Cache-projected rendering (the (slice_group, root_uuid) truth table + Lightning
Rod) had accreted a growing list of SCALAR flags — ``match_scope``,
``descend_policy``, ``root_uuid``, ``lightning``, sort/since/headings — passed
independently through a long chain of caller sites (``glimpse`` →
``_glimpse_push_slice_to_modal`` → ``apply_slice_in_dock`` →
``applySliceGroupIntoDock`` → ``requestSliceModalRender`` → the modal handler,
and their per-row / refresh twins). Every new flag meant editing every caller.
The fix (Dan's decision during the audit session): normalize all cache-projected
renders to ONE explicit request object with clear defaults, pass only override
fields at the external/API boundaries, and let ``render_scope`` be effectively
the serialized form of that object.

THE TWO ORTHOGONAL AXES this object separates cleanly (never conflate them):
  * SELECTION predicate  — ``match_scope`` (WHERE to look for a tag/text match).
  * TRAVERSAL policy     — ``descend_policy`` + ``exclude_completed`` (how far /
                           whether to descend). These are Phase-1 traversal
                           concerns and must NEVER be folded into a Lightning
                           Rod ``selection`` (which is about what matches) nor
                           pushed into Phase 2/3/4 (presentation policy).

The dataclass is intentionally ``frozen`` so a spec is an immutable value that
can be passed around, echoed, and compared without any caller mutating it out
from under another.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Literal

# The server-side completed-node exclusion default lives in f8_slice_policy as a
# module constant (a fixed policy for now, not an agent-facing flag). We mirror
# it as the spec's ``exclude_completed`` default so the normalized object agrees
# with the current pipeline behavior by construction.
from .f8_slice_policy import SERVER_SIDE_GLIMPSE_EXCLUDE_COMPLETED

# ---------------------------------------------------------------------------
# Canonical vocabularies (kept as plain tuples so both the dataclass validation
# and the callers can share one source of truth).
# ---------------------------------------------------------------------------
SPEC_KINDS: tuple[str, ...] = ("raw_root", "slice", "slice_override", "lightning_rod")
MATCH_SCOPES: tuple[str, ...] = ("name_and_note", "name")
DESCEND_POLICIES: tuple[str, ...] = ("all", "stop_at_child_anchors")
SORT_BYS: tuple[str, ...] = ("none", "created", "modified")
SORT_DIRECTIONS: tuple[str, ...] = ("asc", "desc")
CONTENT_FORMATS: tuple[str, ...] = ("markdown", "raw_text")
TREE_MODES: tuple[str, ...] = ("render_tree", "root_only")

Kind = Literal["raw_root", "slice", "slice_override", "lightning_rod"]
MatchScope = Literal["name_and_note", "name"]
DescendPolicy = Literal["all", "stop_at_child_anchors"]


# @beacon[
#   id=cache-render-spec@render-projection-spec,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=THE normalized cache-render request object -- the keystone of the RenderProjectionSpec refactor (client half wired through Phase D; SERVER half NOT yet wired -- Phase E, PENDING, routes the server through this object). ONE immutable, frozen dataclass every cache-projected render (raw root dump / slice / slice+override / Lightning Rod) normalizes to before projection+render, so the same shared render pipeline can be driven identically from EITHER origin: the SERVER (glimpse / lightning_rod MCP tools, and the push twin _glimpse_push_slice_to_modal) OR the CLIENT (Apply button, Refresh, row click, Lightning Rod ribbon). The origin fills the object with what it already knows and passes it through -- the server NEVER queries the client for a value it can supply itself (the headings_only unification proved this: a server push forwards headings_only explicitly rather than inheriting the client dock toggle). Field groups: SOURCE/SCOPE identity (kind + root_uuid + group_id/group_name + opaque lightning selection); SELECTION/TRAVERSAL knobs (match_scope = WHERE to look for a tag/text match; descend_policy = HOW FAR to walk, a Phase-1 traversal boundary; exclude_completed); VIEW knobs (sort_by [wire spelling 'none'|'created'|'modified'] / sort_direction / since / headings_only); OUTPUT/RENDER contract (as_markdown / content_format / tree_mode). Two orthogonal axes kept strictly separate and NEVER conflated: match_scope (selection predicate) vs descend_policy+exclude_completed (traversal) -- and descend_policy lives at the TOP LEVEL, never inside a Lightning Rod selection (which is about WHAT matches, not how far to walk) and never in Phase 2/3/4 (presentation policy). Two classmethod normalizers -- normalize_from_glimpse_args (the glimpse/lightning_rod public-arg surface) and normalize_from_modal_frame (an incoming client Apply/push frame) -- both encode the (slice_group, root_uuid, lightning) -> kind truth table identically (lightning>override>slice>raw_root). sort_by_internal() is the ONE wire('none')<->internal(None) translation; to_render_scope_fields() serializes the flat knobs for the server render_scope echo. This object is the SOLE handle the client Refresh + per-row re-render reuse -- stored as the ONLY field of dockedSliceContext (dockedSliceContext.render_spec) by adoptRenderScope; the old scatter of scalar mirrors beside it was DELETED (Phase D) once every reader was migrated onto it, so scope can never be reconstructed inconsistently. WIRING STATUS (accurate as of Phase D; the two-agent Phase-E audit corrected the earlier overstatement here). CLIENT: fully wired -- descend_policy is echoed on render_scope, carried through the client spec, AND exposed as a public glimpse/lightning_rod arg; the two client request functions (requestSliceModalRender / requestSliceRowRender) take a spec-ONLY signature (no positional-scalar fallback; a non-spec arg is a loud fail-fast), and dockedSliceContext.render_spec is the SOLE client handle (the scalar mirrors were deleted in Phase D). SERVER: NOT yet routed through this object. THIS class is never imported or constructed in server.py; normalize_from_glimpse_args / normalize_from_modal_frame / to_render_scope_fields are used ONLY by the class + its tests. The server still parses args/frames into SCATTERED LOCALS, projects from those locals, and SEPARATELY hand-assembles render_scope via _compose_render_scope(...) from the same locals (descend_policy IS threaded end-to-end -- as a scalar param on that composer + the modal handler's Phase-1 boundary predicate -- but via locals, not this object). That is the latent two-parallel-assembly-points seam Phase E removes: Phase E normalizes each server cache-render origin to ONE RenderProjectionSpec, projects FROM it, and derives render_scope FROM the SAME (resolved) spec in one bottleneck. So this object is the one and only cache-render request contract on the CLIENT today, and will be on BOTH origins once Phase E lands.
# ]
@dataclass(frozen=True)
class RenderProjectionSpec:
    """One normalized, immutable cache-render request.

    Every cache-projected render (raw root dump, slice, slice+override,
    Lightning Rod) normalizes to an instance of this before projection/render.
    Only OVERRIDE fields are supplied at external boundaries; everything else
    takes the safe defaults below (the whole reason the object exists — so no
    caller omits a default and each downstream site guesses differently).

    Field groups mirror the HANDOFF spec:

    SOURCE / SCOPE IDENTITY
      * ``kind``       — which of the four scope cells this is.
      * ``root_uuid``  — the projection scope UUID (bare root, or the override
                         root when ``kind='slice_override'``). ``None`` for a
                         plain slice at its group's stored root.
      * ``group_id`` / ``group_name`` — the slice group (slice/slice_override).
      * ``lightning``  — the OPAQUE Lightning Rod selection dict (only for
                         ``kind='lightning_rod'``). Kept opaque on purpose:
                         it is about WHAT matches; traversal flags never go in
                         here.

    SELECTION / TRAVERSAL KNOBS
      * ``match_scope``       — SELECTION predicate scope (name vs name+note).
      * ``descend_policy``    — TRAVERSAL boundary policy (Phase-1).
      * ``exclude_completed`` — TRAVERSAL admission policy (Phase-1).

    VIEW KNOBS
      * ``sort_by`` / ``sort_direction`` / ``since`` / ``headings_only``.
        NOTE ``sort_by`` uses the WIRE spelling ``'none'`` (not Python
        ``None``) so the object round-trips through ``render_scope`` unchanged;
        :meth:`sort_by_internal` gives the ``None``-or-value form the internal
        pipeline expects.

    OUTPUT / RENDER CONTRACT
      * ``as_markdown``     — output FORMAT (Markdown pseudo-doc vs bracketed
                              preview_tree). Orthogonal to the source axis.
      * ``content_format``  — how the ONE rendered string is painted
                              ('markdown' | 'raw_text').
      * ``tree_mode``       — how the top-half list is populated
                              ('render_tree' | 'root_only').
    """

    # --- source / scope identity ---
    kind: Kind = "raw_root"
    root_uuid: str | None = None
    group_id: str | None = None
    group_name: str | None = None
    lightning: dict[str, Any] | None = None

    # --- projection / selection knobs ---
    match_scope: MatchScope = "name_and_note"
    descend_policy: DescendPolicy = "all"
    exclude_completed: bool = SERVER_SIDE_GLIMPSE_EXCLUDE_COMPLETED

    # --- view knobs ---
    sort_by: str = "none"  # wire spelling: 'none' | 'created' | 'modified'
    sort_direction: str = "asc"
    since: str = ""
    headings_only: bool = False

    # --- output / render contract ---
    as_markdown: bool = True
    content_format: str = "markdown"
    tree_mode: str = "render_tree"

    # ---------------------------------------------------------------- helpers

    def sort_by_internal(self) -> str | None:
        """Return the internal ``sort_by`` form: ``None`` for the wire 'none'.

        The internal projection pipeline uses ``sort_by=None`` for natural
        order; the wire / ``render_scope`` form uses the string ``'none'``.
        This is the ONE translation point so callers never re-decide it.
        """
        return self.sort_by if self.sort_by in ("created", "modified") else None

    @property
    def is_raw_dump(self) -> bool:
        """True for a bare root_uuid raw dump (no group, no membership)."""
        return self.kind == "raw_root"

    @property
    def root_overridden(self) -> bool:
        """True when a group's tags/policy are scoped to an override root."""
        return self.kind == "slice_override"

    @property
    def is_lightning(self) -> bool:
        return self.kind == "lightning_rod"

    def with_overrides(self, **changes: Any) -> "RenderProjectionSpec":
        """Return a copy with the given fields replaced (frozen-safe)."""
        return replace(self, **changes)

    def to_render_scope_fields(self) -> dict[str, Any]:
        """Serialize the NORMALIZED, non-selection fields for ``render_scope``.

        This is the additive bridge for Phase A: ``_compose_render_scope`` can
        adopt these keys (notably ``descend_policy``) without changing any of
        its existing logic. The opaque ``selection`` / derived display-only
        fields for Lightning Rod remain composed by ``_compose_render_scope``
        itself (it already owns that), so this helper deliberately does NOT
        emit ``selection`` — it carries only the flat normalized knobs.
        """
        return {
            "kind": self.kind,
            "group_id": self.group_id,
            "group_name": self.group_name,
            "root_uuid": self.root_uuid or None,
            "match_scope": self.match_scope,
            "descend_policy": self.descend_policy,
            "sort_by": self.sort_by if self.sort_by in ("created", "modified") else "none",
            "sort_direction": self.sort_direction if self.sort_direction in ("asc", "desc") else "asc",
            "since": self.since or "",
            "headings_only": bool(self.headings_only),
            "content_format": self.content_format if self.content_format in CONTENT_FORMATS else "markdown",
            "tree_mode": self.tree_mode if self.tree_mode in TREE_MODES else "render_tree",
        }

    def to_render_spec_blob(self) -> dict[str, Any]:
        """Serialize the FULL spec as the nested ``render_spec`` wire blob (E2).

        The OPAQUE-WIRE serializer -- the round-trip partner of
        :meth:`from_render_spec_blob`. Unlike :meth:`to_render_scope_fields`
        (which serializes only the flat NON-selection knobs for the
        ``render_scope`` ECHO and deliberately omits ``selection``/``lightning``
        because the composer owns that), THIS emits every field a frame needs
        to reconstruct the request spec: the scope identity (``kind`` /
        ``group_id`` / ``group_name`` / ``root_uuid`` / the OPAQUE ``lightning``
        selection), the selection/traversal knobs (``match_scope`` /
        ``descend_policy``), the view knobs (``sort_by`` [wire ``'none'``] /
        ``sort_direction`` / ``since`` / ``headings_only``), and the output
        contract (``as_markdown`` / ``content_format`` / ``tree_mode``).
        ``from_render_spec_blob`` re-derives ``kind`` from the truth table, so
        emitting it here is redundant-but-honest (a debugging aid); the
        round-trip is defined by the truth-table inputs, not the echoed kind.
        Pure; no I/O.
        """
        return {
            "kind": self.kind,
            "group_id": self.group_id,
            "group_name": self.group_name,
            "root_uuid": self.root_uuid or None,
            "lightning": self.lightning,
            "match_scope": self.match_scope,
            "descend_policy": self.descend_policy,
            "sort_by": self.sort_by if self.sort_by in ("created", "modified") else "none",
            "sort_direction": self.sort_direction if self.sort_direction in ("asc", "desc") else "asc",
            "since": self.since or "",
            "headings_only": bool(self.headings_only),
            "as_markdown": bool(self.as_markdown),
            "content_format": self.content_format if self.content_format in CONTENT_FORMATS else "markdown",
            "tree_mode": self.tree_mode if self.tree_mode in TREE_MODES else "render_tree",
        }

    # ------------------------------------------------------------ normalizers

    @classmethod
    def normalize_from_glimpse_args(
        cls,
        *,
        slice_group: str | None = None,
        group_id: str | None = None,
        group_name: str | None = None,
        root_uuid: str | None = None,
        lightning: dict[str, Any] | None = None,
        match_scope: str = "name_and_note",
        descend_policy: str = "all",
        exclude_completed: bool | None = None,
        sort_by: str | None = None,
        sort_direction: str = "asc",
        since: str | None = None,
        headings_only: bool = False,
        as_markdown: bool = True,
        content_format: str = "markdown",
        tree_mode: str = "render_tree",
    ) -> "RenderProjectionSpec":
        """Normalize the ``glimpse`` / ``lightning_rod`` public-arg surface.

        Encodes the (slice_group, root_uuid, lightning) truth table into
        ``kind`` exactly as the tool bodies already do, so a future migration
        can drop this in with no behavior change:

          * ``lightning`` present            -> ``lightning_rod``.
          * ``slice_group`` + ``root_uuid``  -> ``slice_override``.
          * ``slice_group`` only             -> ``slice``.
          * ``root_uuid`` only / neither     -> ``raw_root``.

        Validation is lenient-with-safe-fallback for the flat knobs (an unknown
        value falls back to its default) — the LOUD guards that reject bad
        combinations (e.g. ``match_scope='name'`` without a slice) live in the
        ``glimpse`` tool boundary and are NOT duplicated here; this normalizer
        assumes already-guarded inputs (Phase A keeps those guards where they
        are).
        """
        _group_id = group_id if group_id is not None else (slice_group or None)

        if lightning is not None:
            kind: Kind = "lightning_rod"
        elif _group_id and root_uuid:
            kind = "slice_override"
        elif _group_id:
            kind = "slice"
        else:
            kind = "raw_root"

        ms = str(match_scope or "name_and_note").strip().lower()
        if ms not in MATCH_SCOPES:
            ms = "name_and_note"

        dp = str(descend_policy or "all").strip().lower()
        if dp not in DESCEND_POLICIES:
            dp = "all"

        sb_raw = (sort_by or "").strip().lower() if isinstance(sort_by, str) else ""
        sb = sb_raw if sb_raw in ("created", "modified") else "none"

        sd = str(sort_direction or "asc").strip().lower()
        if sd not in SORT_DIRECTIONS:
            sd = "asc"

        cf = str(content_format or "markdown").strip().lower()
        if cf not in CONTENT_FORMATS:
            cf = "markdown"

        tm = str(tree_mode or "render_tree").strip().lower()
        if tm not in TREE_MODES:
            tm = "render_tree"

        return cls(
            kind=kind,
            root_uuid=(root_uuid or None),
            group_id=_group_id,
            group_name=group_name,
            lightning=lightning,
            match_scope=ms,  # type: ignore[arg-type]
            descend_policy=dp,  # type: ignore[arg-type]
            exclude_completed=(
                SERVER_SIDE_GLIMPSE_EXCLUDE_COMPLETED
                if exclude_completed is None
                else bool(exclude_completed)
            ),
            sort_by=sb,
            sort_direction=sd,
            since=(since or "" if isinstance(since, str) else ""),
            headings_only=bool(headings_only),
            as_markdown=bool(as_markdown),
            content_format=cf,
            tree_mode=tm,
        )

    @classmethod
    def from_render_spec_blob(cls, blob: dict[str, Any]) -> "RenderProjectionSpec":
        """Deserialize a nested ``render_spec`` wire blob into a spec (Phase E2).

        The OPAQUE-WIRE deserializer: an Apply/push frame may carry the whole
        request spec as ONE nested ``render_spec`` object (the E2 opaque wire)
        instead of scattered top-level fields. The blob's keys are the same
        flat spec fields ``normalize_from_glimpse_args`` accepts, so we route
        them straight through the ONE normalizer to re-derive ``kind`` from the
        (group_id, root_uuid, lightning) truth table and coerce/default every
        knob identically to every other entry point. The opaque ``lightning``
        selection is preserved verbatim (only shape-checked to a dict). This
        keeps the deserializer a thin adapter over the single normalizer.
        """
        b = blob or {}
        lightning = b.get("lightning")
        if not isinstance(lightning, dict):
            lightning = None
        return cls.normalize_from_glimpse_args(
            group_id=(b.get("group_id") or None),
            group_name=(b.get("group_name") or None),
            root_uuid=(b.get("root_uuid") or None),
            lightning=lightning,
            match_scope=str(b.get("match_scope") or "name_and_note"),
            descend_policy=str(b.get("descend_policy") or "all"),
            sort_by=b.get("sort_by"),
            sort_direction=str(b.get("sort_direction") or "asc"),
            since=b.get("since"),
            headings_only=bool(b.get("headings_only") or False),
            as_markdown=bool(b.get("as_markdown", True)),
            content_format=str(b.get("content_format") or "markdown"),
            tree_mode=str(b.get("tree_mode") or "render_tree"),
        )

    @classmethod
    def normalize_from_modal_frame(cls, data: dict[str, Any] | None) -> "RenderProjectionSpec":
        """Normalize an incoming ``render_slice_modal`` / push frame dict.

        OPAQUE-WIRE PREFERENCE (Phase E2): when the frame carries a nested
        ``render_spec`` object, it is the AUTHORITATIVE request and is
        deserialized via :meth:`from_render_spec_blob` (the whole spec arrived
        as one opaque handle). Otherwise we fall back to the LEGACY scattered
        top-level fields. This TRANSITIONAL DUAL-READ lets the server accept
        BOTH forms during the JS<->server rollout gap, so no commit is red
        while the client migrates to sending ``render_spec``; the flat-field
        fallback is removed only in Phase E6, AFTER the JS is deployed. Missing
        keys take the spec defaults, exactly as before.

        Mirrors ``normalize_from_glimpse_args`` on the flat path but reads the
        WIRE field names a client Apply/push frame carries (``group_id``,
        ``root_uuid``, ``lightning``, ``match_scope``, ``descend_policy``,
        ``sort_by``, ``sort_direction``, ``since``, ``headings_only``).
        """
        d = data or {}
        blob = d.get("render_spec")
        if isinstance(blob, dict) and blob:
            return cls.from_render_spec_blob(blob)
        lightning = d.get("lightning")
        if not isinstance(lightning, dict):
            lightning = None
        return cls.normalize_from_glimpse_args(
            group_id=(d.get("group_id") or None),
            group_name=(d.get("group_name") or None),
            root_uuid=(d.get("root_uuid") or None),
            lightning=lightning,
            match_scope=str(d.get("match_scope") or "name_and_note"),
            descend_policy=str(d.get("descend_policy") or "all"),
            sort_by=d.get("sort_by"),
            sort_direction=str(d.get("sort_direction") or "asc"),
            since=d.get("since"),
            headings_only=bool(d.get("headings_only") or False),
            as_markdown=bool(d.get("as_markdown", True)),
            content_format=str(d.get("content_format") or "markdown"),
            tree_mode=str(d.get("tree_mode") or "render_tree"),
        )
