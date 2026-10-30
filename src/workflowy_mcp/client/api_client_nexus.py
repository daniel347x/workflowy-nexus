"""WorkFlowy API client - NEXUS pipeline operations."""

import asyncio
import contextvars
import functools
import json
import sys
import os
import re
import hashlib
import threading
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Callable, Literal
from datetime import datetime
from pathlib import Path
from dataclasses import dataclass

if TYPE_CHECKING:
    # Host-aware tool-path resolution (the ONE authority); imported lazily at
    # the call sites to keep the client's import graph unchanged at runtime.
    from ..tool_path_resolution import PathResolution

from ..config import (
    get_cartographer_file_refresh_dir,
    get_nexus_runs_base_dir,
    get_runtime_subdir,
    get_server_config,
)
from ..handle_corrections import record_handle_correction
from ..beacon_snippet import (
    resolved_snippet_errors, mark_snippet_error, snippet_note_identity,
    snippet_target, snippet_metadata_projection,
)
from ..carto_job_runtime import current_carto_job_context, run_carto_cpu
from ..models import (
    APIResponseError,
    NetworkError,
    NodeCreateRequest,
    NodeUpdateRequest,
    OperationCancelledError,
)
from ..glimpse_since_policy import (
    SinceSpec as _SinceSpec,
    # NOTE: the client now applies `since` ONLY through the shared orchestrator
    # `apply_since_to_forest` (which owns form-detection + window/curated/count
    # pivot handling internally). The former direct imports of
    # `compute_since_window_pivot` / `prune_tree_since` / `parse_since_window`
    # were dropped when the client-side `since` twins were deleted -- they had
    # no remaining call sites here. `branch_timestamp_key` +
    # `reorder_tree_by_timestamp` stay, because the `_branch_timestamp_key_static`
    # / `_reorder_tree_by_timestamp` staticmethod wrappers (used by the sort
    # pre-pass) still delegate to them.
    branch_timestamp_key as _since_branch_timestamp_key,
    reorder_tree_by_timestamp as _since_reorder_tree_by_timestamp,
    apply_since_to_forest as _since_apply_to_forest,
    # Feature: LEAF COUNT (docked-modal ribbon). Reused as the ONE leaf
    # definition so 'leaves from the clicked row down' matches the `since`
    # 'last N' tail exactly -- see _leaf_count_from_row.
    collect_leaf_branches as _since_collect_leaf_branches,
    # U6 (ap:E03BN3): THE chronological-render predicate (resolved created/
    # modified sort in either direction, or ANY since -- a window/curated on
    # the SinceSpec's own axis, or an item-count tail since CF-13). The DOM-modal
    # producer computes its signal with it; the cache-tail producers live in
    # server.py and import it there.
    render_is_chronological as _since_render_is_chronological,
)

from .api_client_core import (
    WorkFlowyClientCore,
    _ClientLogger,
    log_event,
    _resolve_split_name_and_tags,
    _semantic_name_for_tag_merge,
)

from .api_client_etch import (
    WorkFlowyClientEtch,
    _log_to_file_helper,
    _current_weave_context,
    weave_log_scope,
    export_nodes_impl,
    bulk_export_to_file_impl,
)

from .nexus_helper import (
    mark_all_nodes_as_potentially_truncated,
    merge_glimpses_for_terrain,
    build_original_ids_seen_from_glimpses,
    build_terrain_export_from_glimpse,
)

# Lightning Rod beacon mutation seam (SPEC v5): the stdlib-only contracts
# module (safe hard dependency -- it imports nothing) + the frozen plan type.
from beacon_mutation_contract import (
    BeaconCommentIntent,
    BeaconWriteIntent,
    resolve_beacon_comment,
    strip_leading_decoration_symbols,
)
from ..lightning_rod_mutation_spec import BeaconWritePlan
from ..f8_slice_policy import is_descendant_of_any_root, node_has_suppress_ancestor


# @beacon[
#   id=auto-beacon@AmbiguousMarkdownNodeError-amb3,
#   role=AmbiguousMarkdownNodeError,
#   slice_labels=nexus-md-header-path,nexus-path-resolution-logic,handle-resolution,
#   kind=ast,
# ]
class AmbiguousMarkdownNodeError(NetworkError):
    """A Markdown node's MD_PATH matched multiple headings and could not be
    auto-disambiguated by sibling ordinal.

    Subclasses NetworkError so existing ``except NetworkError`` sites keep
    treating it as a (non-fatal) resolution failure, but it additionally
    carries ``file_path`` and a structured ``candidates`` list (each
    ``{"occurrence": int, "line": int, "hint": str}``) so the F9 handler can
    surface an honest picker/error to the widget instead of a silent wrong
    jump. See get_snippet_for_md_path Option C disambiguation.
    """

    def __init__(self, message: str, *, file_path: str | None = None, candidates=None):
        super().__init__(message)
        self.file_path = file_path
        self.candidates = candidates or []


# @beacon[
#   id=auto-beacon@_compute_same_name_sibling_ordinal-amb4,
#   role=_compute_same_name_sibling_ordinal(nodes_by_id, node),
#   slice_labels=nexus-md-header-path,ra-workflowy-cache,nexus-path-resolution-logic,
#   kind=ast,
# ]
def _compute_same_name_sibling_ordinal(
    nodes_by_id: dict[str, dict[str, Any]],
    node: dict[str, Any] | None,
) -> int | None:
    """Return the 1-based ordinal of ``node`` among same-name siblings.

    Option C duplicate-sibling disambiguation. Given the /nodes-export cache
    (``nodes_by_id``) and a target node, find all children of the SAME parent
    whose (decoration/tag-stripped) name matches the target's name, order them
    by the canonical Workflowy ``priority`` field (NOT raw JSON order, which is
    unreliable), and return the target's 1-based position in that list.

    Returns None when:
      - there is no parent (root-level), or
      - the node is the ONLY child with that name (no ambiguity, so no ordinal
        is needed; the resolver will find a unique match anyway).

    The returned ordinal corresponds to disk document order because F12
    reconcile keeps Workflowy sibling order == on-disk heading order.
    """
    if not isinstance(node, dict):
        return None
    parent_id = node.get("parent_id") or node.get("parentId")
    if not parent_id:
        return None
    target_id = str(node.get("id") or "")
    if not target_id:
        return None

    def _clean_name(n: dict[str, Any]) -> str:
        raw = str(n.get("name") or n.get("nm") or "")
        # Drop the trailing #tag / trident / marker decoration region via the
        # ONE canonical emoji-aware splitter (returns just its base), so this
        # name-matcher agrees with every tag tool / reconcile strip on where
        # the trailing region ends. (Local import mirrors the other
        # split_name_and_tags call sites in this module -- avoids the
        # documented module-load cycle.)
        try:
            from nexus_map_codebase import split_name_and_tags  # type: ignore[import-not-found]
            cleaned, _tags = split_name_and_tags(raw)
        except Exception:
            toks = raw.split()
            while toks and (toks[-1].startswith("#") or toks[-1].startswith("\U0001fa9a") or toks[-1] == "\U0001f531"):
                toks.pop()
            cleaned = " ".join(toks).strip()
        # Also strip a leading run of non-alnum decoration (emoji/bullets).
        # (Leading-decoration strip is THIS matcher's own concern; the
        # canonical splitter deliberately owns only the TRAILING region.)
        i = 0
        while i < len(cleaned) and not (cleaned[i].isalnum() or cleaned[i] in {"_", "$", "[", "("}):
            i += 1
        return cleaned[i:].strip() or cleaned

    target_name = _clean_name(node)

    siblings = [
        n for n in nodes_by_id.values()
        if str(n.get("parent_id") or n.get("parentId") or "") == str(parent_id)
    ]
    # Canonical Workflowy order is by 'priority' ascending (JSON order is not).
    siblings.sort(key=lambda c: c.get("priority", 999999))
    same_name = [s for s in siblings if _clean_name(s) == target_name]
    if len(same_name) <= 1:
        return None  # unique by name; resolver needs no ordinal
    ids = [str(s.get("id") or "") for s in same_name]
    try:
        return ids.index(target_id) + 1
    except ValueError:
        return None


# ===========================================================================
# Lightning Rod beacon mutation -- PLAN SEAM (SPEC v5 §5)
# ===========================================================================
#
# TWO DISTINCT ARTIFACTS share the ONE computation below:
#   * PREFLIGHT (Phase C) -- the side-effect-free batch gate
#     (preflight_beacon_write_from_node; include_fingerprint=False);
#   * EXECUTABLE PLAN (Phase D step 1) -- regenerated JUST-IN-TIME against
#     the current file state (plan_beacon_write_from_node;
#     include_fingerprint=True, carrying the raw-bytes sha256 CAS).
#
# DISK TRUTH + CACHED NOTE (invariant 4): beacon state is decided from the
# on-disk parse plus the /nodes-export cache; never from live API fetches.

_BEACON_LANGUAGE_BY_EXT = {
    ".py": "python",
    ".js": "js_ts",
    ".jsx": "js_ts",
    ".ts": "js_ts",
    ".tsx": "js_ts",
    ".vue": "vue",
    ".md": "markdown",
    ".markdown": "markdown",
    ".sql": "sql",
    ".yml": "yaml",
    ".yaml": "yaml",
    ".sh": "shell",
    ".bash": "shell",
}

_BEACON_LANGUAGE_HELPER_NAME = {
    "python": "update_beacon_from_node_python",
    "js_ts": "update_beacon_from_node_js_ts",
    "vue": "update_beacon_from_node_vue",
    "markdown": "update_beacon_from_node_markdown",
    "sql": "update_beacon_from_node_sql",
    "yaml": "update_beacon_from_node_yaml",
    "shell": "update_beacon_from_node_shell",
}

def _import_cartographer_module():
    """Import nexus_map_codebase via the repo-root walk-up (the documented
    module-load cycle: foundation code must import it lazily)."""
    import importlib

    client_dir = os.path.dirname(os.path.abspath(__file__))
    wf_mcp_dir = os.path.dirname(client_dir)
    mcp_servers_dir = os.path.dirname(wf_mcp_dir)
    project_root = os.path.dirname(mcp_servers_dir)
    if project_root not in sys.path:
        sys.path.insert(0, project_root)
    return importlib.import_module("nexus_map_codebase")


# @beacon[
#   id=auto-beacon@_resolve_beacon_target_from_cache-rbtc,
#   role=_resolve_beacon_target_from_cache(nodes_by_id, node_id),
#   slice_labels=beacon-writeback,
#   kind=ast,
#   comment=Shared cache path/FILE/language adapter for beacon writers and plan/commit seams; also projects ordered source-derived AST sibling signatures for the physical selector to validate as a current twin witness without granting authority to a cache ordinal alone.,
# ]
def _resolve_beacon_target_from_cache(nodes_by_id: dict, node_id: str) -> dict:
    """Resolve a node's beacon-write target from the /nodes-export cache.

    Shared path/identity extraction, not physical target selection. Ordered
    sibling signatures are evidence only; the pure selector checks them against
    the current source. Never raises for ordinary resolution failures.
    """
    node = nodes_by_id.get(str(node_id))
    if not node:
        return {
            "success": False,
            "error_kind": "node_not_found",
            "error": f"node {node_id!r} not found in /nodes-export cache",
        }

    current_id = str(node_id)
    visited: set[str] = set()
    file_node = None
    while current_id and current_id not in visited:
        visited.add(current_id)
        n = nodes_by_id.get(current_id)
        if not n:
            break
        n_note = n.get("note") or n.get("no") or ""
        if isinstance(n_note, str) and _extract_path_header_from_note(n_note) is not None:
            file_node = n
        if file_node is not None:
            break
        parent_id_val = n.get("parent_id") or n.get("parentId")
        current_id = str(parent_id_val) if parent_id_val else None

    if not file_node:
        return {
            "success": False,
            "error_kind": "no_enclosing_file_node",
            "error": (
                "could not find ancestor FILE node with Path:/Root: "
                f"for node {node_id!r} (visited_chain={list(visited)})"
            ),
        }

    file_note = file_node.get("note") or file_node.get("no") or ""
    source_path = parse_path_or_root_from_note(str(file_note))
    if not source_path:
        return {
            "success": False,
            "error_kind": "file_node_missing_path",
            "error": f"ancestor FILE node missing Path:/Root: for node {node_id!r}",
        }

    try:
        resolved_path = resolve_cartographer_path_from_node(
            node_id=str(file_node.get("id")),
            nodes_by_id=nodes_by_id,
        )
    except Exception as e:  # noqa: BLE001
        return {
            "success": False,
            "error_kind": "path_resolution_failed",
            "error": (
                "failed to resolve Cartographer Path:/Root: to absolute path "
                f"for node {node_id!r}: {e}"
            ),
        }

    source_path = str(resolved_path.get("abs_path") or "")
    ext = os.path.splitext(source_path)[1].lower()
    language = _BEACON_LANGUAGE_BY_EXT.get(ext)

    try:
        cartographer = _import_cartographer_module()
    except Exception as e:  # noqa: BLE001
        return {
            "success": False,
            "error_kind": "cartographer_import_failed",
            "error": f"failed to import nexus_map_codebase: {e}",
        }

    return {
        "success": True,
        "node": node,
        "file_node": file_node,
        "file_node_id": str(file_node.get("id")),
        "source_path": source_path,
        "ext": ext,
        "language": language,
        "cartographer": cartographer,
        "twin_witness": cartographer._beacon_cache_twin_witness(nodes_by_id, node),
    }


# @beacon[
#   id=auto-beacon@_extract_note_beacon_comment-dan2,
#   role=_extract_note_beacon_comment,
#   slice_labels=beacon-writeback,
#   kind=ast,
#   comment=Thin projection of decoded comment values from scoped header records; span/context/docstring text is never a fallback field.,
# ]
def _extract_note_beacon_comment(note: str) -> "str | None":
    """Project unambiguous decoded header comment text for the one resolver."""
    from beacon_mutation_contract import parse_beacon_note_metadata
    values = {v["value"] for r in parse_beacon_note_metadata(note)
              for v in r["occurrences"] if v["key"] == "comment"}
    return next(iter(values)) if len(values) == 1 else None


# @beacon[
#   id=auto-beacon@_canonical_label_tokens-88od,
#   role=_canonical_label_tokens,
#   slice_labels=beacon-writeback,
#   kind=ast,
# ]
def _canonical_label_tokens(carto: Any, raw: Any) -> list:
    """Canonicalize a raw label string/list to the writer's canonical tokens."""
    canon = carto._canonicalize_slice_labels(raw or "", None)
    return [t for t in str(canon or "").split(",") if t]


def _is_carto_virtual_group_note(note: Any) -> bool:
    """True only for a synthetic Cartographer virtual-group node's note.

    A group note STARTS with its ``CARTOGRAPHER_VIRTUAL_GROUP: <language>``
    header line (``group_outline_by_carto_markers`` emits it first). A plain
    substring test misfires on any beacon node whose note merely QUOTES that
    marker -- e.g. a span beacon whose SPAN TEXT contains the group-parsing
    code itself (``carto-virtual-groups@identity-and-grouping``), which made
    ``tags.remove`` / ``tags.ensure`` silently return noop (Manager-Session-088).
    """
    for line in str(note or "").splitlines():
        if line.strip():
            return line.lstrip().startswith("CARTOGRAPHER_VIRTUAL_GROUP:")
    return False


# @beacon[
#   id=auto-beacon@_compute_beacon_write_plan-cbwp,
#   role=_compute_beacon_write_plan(nodes_by_id, node_id, operation, mode, include_fingerprint),
#   slice_labels=beacon-writeback,
#   kind=ast,
#   comment=Thin cache/snapshot adapter delegates selection planning and comments unchanged and hands that same snapshot to the beacon evidence projector for findings field diagnostics and physical witnesses; never fingerprints a later read.,
# ]
def _compute_beacon_write_plan(
    nodes_by_id: dict,
    node_id: str,
    operation: Any,
    mode: str,
    *,
    include_fingerprint: bool,
) -> "BeaconWritePlan":
    """Cache/IO adapter to the shared physical selector and delta planner.

    Performs ZERO disk writes. The cache and one binary source observation
    supply the plan; parsing and executable fingerprint share those bytes.
    Target and label decisions belong exclusively to the pure nmc planner;
    this seam retains shared semantic comment resolution and hands the existing
    snapshot to the common findings projector, without another read or policy.
    """

    def _fail(error: str, error_kind: str, **fields: Any) -> "BeaconWritePlan":
        base: dict[str, Any] = dict(
            success=False,
            planned_operation=None,
            node_id=str(node_id),
            target_key=None,
            cached_name="",
            intended_name="",
            write_intent=None,
            occurrence=None,
            file_node_id=None,
            source_path=None,
            language=None,
            beacon_id=None,
            note_comment=None,
            disk_comment=None,
            comment_outcome=None,
            resolved_comment=None,
            intended_slice_labels=(),
            source_sha256=None,
            error=error,
            error_kind=error_kind,
        )
        base.update(fields)
        return BeaconWritePlan(**base)

    requested_tags = [
        str(t).strip()
        for t in (getattr(operation, "tags", None) or ())
        if str(t).strip()
    ]
    intent = getattr(operation, "comment", None)
    if not isinstance(intent, BeaconCommentIntent):
        intent = BeaconCommentIntent.preserve()

    # 1) Read the node from the /nodes-export cache (name + note). No live fetch.
    node = nodes_by_id.get(str(node_id))
    if not node:
        return _fail(
            f"node {node_id!r} not found in /nodes-export cache",
            "node_not_found",
        )
    cached_name = str(node.get("name") or "")
    cached_note = str(node.get("note") or node.get("no") or "")

    # 2) VIRTUAL-GROUP GUARD (mirrors update_beacon_from_node's early return).
    if _is_carto_virtual_group_note(cached_note):
        return BeaconWritePlan(
            success=True,
            planned_operation="noop",
            node_id=str(node_id),
            target_key=None,
            cached_name=cached_name,
            intended_name=cached_name,
            write_intent=BeaconWriteIntent(comment=intent, source="lightning_rod"),
            occurrence=None,
            file_node_id=None,
            source_path=None,
            language=None,
            beacon_id=None,
            note_comment=None,
            disk_comment=None,
            comment_outcome="preserve",
            resolved_comment=None,
            intended_slice_labels=(),
            source_sha256=None,
            noop_reason="virtual_group",
        )

    # 3) Shared target resolution (ONE path-resolution implementation).
    target = _resolve_beacon_target_from_cache(nodes_by_id, node_id)
    if not target.get("success"):
        return _fail(
            target.get("error") or "target resolution failed",
            target.get("error_kind") or "target_resolution_failed",
            cached_name=cached_name,
        )
    carto = target["cartographer"]
    source_path = target["source_path"]
    language = target["language"]
    file_node_id = target["file_node_id"]
    if language is None:
        return _fail(
            f"unsupported extension {target['ext']!r} for beacon mutation",
            "operation_not_supported_for_target",
            cached_name=cached_name,
            file_node_id=file_node_id,
            source_path=source_path,
        )

    # 4) PURE disk parse + note-side metadata.
    try:
        snapshot = carto.read_source_snapshot(source_path)
        structures = carto._beacon_selection_structures(snapshot, language)
    except Exception as e:  # noqa: BLE001
        return _fail(
            f"failed_to_read_file: {e}",
            "disk_read_failed",
            cached_name=cached_name,
            file_node_id=file_node_id,
            source_path=source_path,
            language=language,
        )

    note_beacon_id_value = (carto._extract_beacon_id_from_note(cached_note) or "").strip()
    ast_qualname = (carto._extract_ast_qualname_from_note(cached_note) or "").strip() or None
    md_path = carto._extract_md_path_from_note(cached_note) if language == "markdown" else None
    note_comment = _extract_note_beacon_comment(cached_note)
    occurrence = (
        _compute_same_name_sibling_ordinal(nodes_by_id, node)
        if language == "markdown"
        else None
    )

    selection_target = {"language": language, "ast_qualname": ast_qualname, "md_path": md_path,
                        "occurrence": occurrence, "note_beacon_id": note_beacon_id_value,
                        "twin_witness": target.get("twin_witness"),
                        "operation": "delta_ensure" if mode == "ensure_beacons" else "delta_remove"}
    selection = carto.select_beacon_block_for_node(snapshot, structures, selection_target)
    selected = selection.get("block")

    # 6) Disk-side metadata of the selected block.
    disk_beacon_id = None
    disk_comment = None
    if selected is not None:
        sel_b = selected.get("beacon") or selected["record"]["fields"]
        disk_beacon_id = (sel_b.get("id") or "").strip() or None
        disk_comment = sel_b.get("comment")

    requested_canon = _canonical_label_tokens(carto, ",".join(requested_tags))

    # 7) resolve_beacon_comment (ordered contract; parser-normalized form).
    # 2R4E1P: a fill-mode conflict is KEPT, never a plan failure -- the
    # resolver returns kept_existing_conflict (resolved = the kept comment)
    # with a warning; the labels are still ensured below and the warning
    # rides the plan to the batch row.
    resolution = resolve_beacon_comment(
        intent=intent,
        note_comment=note_comment,
        disk_comment=disk_comment,
        beacon_exists_on_disk=selected is not None,
    )

    mutation = carto.plan_beacon_node_mutation(snapshot, selection, {
        "kind": selection_target["operation"], "tags": requested_canon,
        "resolved_comment": resolution.resolved, "comment_resolution": resolution.to_dict(),
        "comment_intent": intent, "name": cached_name})
    from ..beacon_batch import project_snapshot_evidence
    evidence = project_snapshot_evidence(snapshot, language, selection, mutation,
                                         requested_tags=requested_canon)
    if not mutation["success"]:
        return _fail(mutation["error"], mutation["error_kind"], cached_name=cached_name,
                     file_node_id=file_node_id, source_path=source_path, language=language,
                     occurrence=occurrence, candidates=tuple(mutation["candidates"]),
                     diagnostics=tuple(mutation["diagnostics"]), selection_target=selection_target,
                      physical_witness=selection.get("physical_witness"), evidence=evidence)
    intended = mutation["intended_slice_labels"]
    planned_operation = mutation["planned_operation"]
    noop_reason = mutation["noop_reason"]
    target_key = mutation["target_key"]

    if planned_operation == "noop":
        return BeaconWritePlan(
            success=True,
            planned_operation="noop",
            node_id=str(node_id),
            target_key=target_key,
            cached_name=cached_name,
            intended_name=cached_name,
            write_intent=BeaconWriteIntent(comment=intent, source="lightning_rod"),
            occurrence=occurrence,
            file_node_id=file_node_id,
            source_path=source_path,
            language=language,
            beacon_id=disk_beacon_id,
            note_comment=note_comment,
            disk_comment=disk_comment,
            comment_outcome=resolution.outcome,
            resolved_comment=mutation["resolved_comment"],
            intended_slice_labels=tuple(intended),
            source_sha256=None,
            noop_reason=noop_reason,
            comment_warning=resolution.warning,
            selection_target=selection_target,
            physical_witness=mutation["physical_witness"],
            candidates=tuple(mutation["candidates"]),
            diagnostics=tuple(mutation["diagnostics"]),
            evidence=evidence,
        )

    # CREATE-PATH ID CHOICE: Markdown create REUSES the note-carried id when
    # present and non-colliding (id stability across the next F12+1);
    # Python/JS/Vue mint a FRESH auto id at commit time.
    if planned_operation == "create":
        plan_beacon_id = (
            note_beacon_id_value
            if (language == "markdown" and note_beacon_id_value
                and not any(b["fields"].get("id") == note_beacon_id_value for b in structures["records"]))
            else None
        )
    else:
        plan_beacon_id = disk_beacon_id

    # 10) intended_name -- the writer OPERAND (decoration-clean base name +
    # intended_labels rendered as trailing tags; drives slice_labels ONLY,
    # never role, on the plan branch).
    base_name, _existing_tags = carto.split_name_and_tags(cached_name)
    intended_name = base_name
    if intended:
        intended_name = f"{base_name} {' '.join('#' + t for t in intended)}".strip()

    # 9) Fingerprint the observation parsed in step 4, never a later version.
    source_sha256 = snapshot.sha256 if include_fingerprint else None

    return BeaconWritePlan(
        success=True,
        planned_operation=planned_operation,
        node_id=str(node_id),
        target_key=target_key,
        cached_name=cached_name,
        intended_name=intended_name,
        write_intent=BeaconWriteIntent(comment=intent, source="lightning_rod"),
        occurrence=occurrence,
        file_node_id=file_node_id,
        source_path=source_path,
        language=language,
        beacon_id=plan_beacon_id,
        note_comment=note_comment,
        disk_comment=disk_comment,
        comment_outcome=resolution.outcome,
        resolved_comment=mutation["resolved_comment"],
        intended_slice_labels=tuple(intended),
        source_sha256=source_sha256,
        comment_warning=resolution.warning,
        selection_target=selection_target,
        physical_witness=mutation["physical_witness"],
        candidates=tuple(mutation["candidates"]),
        diagnostics=tuple(mutation["diagnostics"]),
        evidence=evidence,
    )


def _compute_beacon_write_plan_over_nodes(
    nodes: list,
    node_id: str,
    operation: Any,
    mode: str,
    *,
    include_fingerprint: bool,
) -> "BeaconWritePlan":
    """Build the ``{uuid: node}`` map and run the pure plan computation.

    The synchronous body of the preflight/plan client seams, kept in one place
    so both run it in a worker thread (NBBW) instead of on the event loop.
    """
    nodes_by_id = {str(n.get("id")): n for n in (nodes or []) if n.get("id")}
    return _compute_beacon_write_plan(
        nodes_by_id, node_id, operation, mode, include_fingerprint=include_fingerprint
    )


# @beacon[
#   id=beacon-writeback@_commit_beacon_write_plan_over_nodes,
#   role=_commit_beacon_write_plan_over_nodes(nodes, plan, note),
#   slice_labels=beacon-writeback,
#   kind=ast,
#   comment=The synchronous body of commit_beacon_write_plan, run in a worker thread (NBBW): re-resolves the target from the cache, returns plan_mismatch with ZERO write on any path/FILE-node divergence, then calls the language helper with the plan (at most ONE atomic replacement behind the plan's sha256 CAS). No cache patching, no auto-refresh.,
# ]
def _commit_beacon_write_plan_over_nodes(nodes: list, plan: "BeaconWritePlan", note: str) -> dict:
    """The synchronous body of ``commit_beacon_write_plan`` (runs in a worker thread).

    Re-resolves the target, verifies it against the plan (divergence =
    ``plan_mismatch``, ZERO write) and calls the language helper with the plan,
    which performs at most ONE atomic replacement behind the plan's CAS.
    """
    nodes_by_id = {str(n.get("id")): n for n in (nodes or []) if n.get("id")}
    target = _resolve_beacon_target_from_cache(nodes_by_id, plan.node_id)
    if not target.get("success"):
        return {
            "success": False,
            "operation": None,
            "error": target.get("error"),
            "error_kind": target.get("error_kind") or "plan_mismatch",
            "node_id": plan.node_id,
            "disk_changed": False,
        }

    planned_path = str(plan.source_path or "")
    resolved_path = str(target.get("source_path") or "")
    if planned_path and os.path.normcase(os.path.realpath(planned_path)) != os.path.normcase(
        os.path.realpath(resolved_path)
    ):
        return {
            "success": False,
            "operation": None,
            "error": (
                f"plan_mismatch: planned source path {planned_path!r} "
                f"diverged from resolved {resolved_path!r}"
            ),
            "error_kind": "plan_mismatch",
            "node_id": plan.node_id,
            "disk_changed": False,
        }
    if plan.file_node_id and str(plan.file_node_id) != str(target.get("file_node_id")):
        return {
            "success": False,
            "operation": None,
            "error": "plan_mismatch: enclosing FILE node diverged since plan",
            "error_kind": "plan_mismatch",
            "node_id": plan.node_id,
            "disk_changed": False,
        }

    language = target.get("language")
    helper = (
        getattr(target["cartographer"], _BEACON_LANGUAGE_HELPER_NAME[language], None)
        if language
        else None
    )
    if helper is None:
        return {
            "success": False,
            "operation": None,
            "error": f"unsupported extension {target.get('ext')!r} for beacon mutation",
            "error_kind": "operation_not_supported_for_target",
            "source_path": resolved_path,
            "node_id": plan.node_id,
            "disk_changed": False,
        }

    log_event(
        f"commit_beacon_write_plan dispatch (node_id={plan.node_id}, "
        f"source_path={resolved_path!r}, lang={language}, "
        f"planned_op={plan.planned_operation}, beacon_id={plan.beacon_id!r})",
        "BEACON",
    )

    try:
        if language == "markdown":
            result = helper(
                resolved_path,
                plan.intended_name,
                note,
                occurrence=plan.occurrence,
                write_intent=plan.write_intent,
                write_plan=plan,
            )
        else:
            result = helper(
                resolved_path,
                plan.intended_name,
                note,
                write_intent=plan.write_intent,
                write_plan=plan,
            )
    except Exception as e:  # noqa: BLE001
        return {
            "success": False,
            "operation": None,
            "error": f"commit helper failed for {resolved_path!r}: {e}",
            "error_kind": "commit_helper_error",
            "source_path": resolved_path,
            "node_id": plan.node_id,
            "disk_changed": False,
        }

    if not isinstance(result, dict):
        result = {"raw_result": result}

    operation = result.get("operation")
    if result.get("error"):
        result["success"] = False
    else:
        result.setdefault("success", True)
    result.setdefault("node_id", plan.node_id)
    result.setdefault("source_path", resolved_path)
    result["file_node_id"] = target.get("file_node_id")
    result["language"] = language
    # invariant 9 / SINGLE-WRITE-TARGET: exactly one atomic replacement
    # happened, or NOTHING was mutated anywhere.
    result["disk_changed"] = bool(
        result.get("success")
        and operation in {"created_beacon", "updated_beacon", "deleted_beacon"}
    )
    # NO cache patching, NO auto-refresh (the user's standing F12+1 pass
    # owns Workflowy/cache synchronization).
    result["auto_refresh"] = {"success": False, "reason": "mutation_path_no_refresh"}
    return result


# @beacon[
#   id=beacon-writeback@_await_thread_to_completion,
#   role=async _await_thread_to_completion(func, *args),
#   slice_labels=beacon-writeback,carto-governance,
#   kind=ast,
#   comment=Run blocking disk work in a worker thread WITHOUT ever abandoning it: a cancellation is held (asyncio.wait never cancels the task) until the thread has finished, then re-raised. Used by commit_beacon_write_plan so a cancelled beacon batch releases its Q3 lease strictly after the in-flight write (NBBW).,
# ]
async def _await_thread_to_completion(func: Callable[..., Any], /, *args: Any) -> Any:
    """Run blocking work in a worker thread and never abandon it (NBBW).

    ``asyncio.to_thread`` alone would let a cancelled caller move on while the
    thread keeps writing. Here a cancellation is held until the thread has
    finished, then re-raised, so everything the caller does after us (e.g. a
    Q3 lease release in its ``finally``) happens strictly after the work.
    """
    # Exactly what asyncio.to_thread does (default executor + copied context),
    # but kept as a plain executor Future so it can be awaited without a Task.
    loop = asyncio.get_running_loop()
    ctx = contextvars.copy_context()
    fut = loop.run_in_executor(None, functools.partial(ctx.run, func, *args))
    cancelled = False
    while not fut.done():
        try:
            # asyncio.wait never cancels the future and never raises its error.
            await asyncio.wait({fut})
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError()
    return fut.result()


# @beacon[
#   id=auto-beacon@WorkFlowyClientNexus.read_text_snippet_by_symbol._is_hide_cartographer_node-9s4h,
#   role=_symres_is_hide_cartographer_node,
#   slice_labels=ra-snippet-range,ra-read-text-snippet,
#   kind=ast,
# ]
def _symres_is_hide_cartographer_node(node: dict[str, Any]) -> bool:
    raw_name = str(node.get("name") or "")
    name = raw_name.strip()
    if not name:
        return False
    tokens = name.split()
    # Drop trailing #tags.
    while tokens and str(tokens[-1]).startswith("#"):
        tokens.pop()
    if not tokens:
        return False
    core = " ".join(tokens).strip().lower()
    return core == "hide cartographer"


def _symres_canonical_path(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def _symres_normalize_note_path(p: str) -> str:
    # normalize to forward slashes for comparison
    p2 = (p or "").strip().replace("\\", "/")
    while p2.startswith("./"):
        p2 = p2[2:]
    return p2


# @beacon[
#   id=auto-beacon@WorkFlowyClientNexus.read_text_snippet_by_symbol._extract_beacon_fields-gb8d,
#   role=_symres_extract_beacon_fields,
#   slice_labels=ra-reconcile,ra-read-text-snippet,
#   kind=ast,
# ]
def _symres_extract_beacon_fields(note_str: str) -> tuple[str | None, str | None]:
    beacon_id_val: str | None = None
    role_val: str | None = None
    if "BEACON (" not in note_str and "@beacon[" not in note_str:
        return None, None
    for line in note_str.splitlines():
        stripped = line.strip()
        if stripped.startswith("id:"):
            beacon_id_val = stripped.split(":", 1)[1].strip()
        elif stripped.startswith("role:"):
            role_val = stripped.split(":", 1)[1].strip()
    return beacon_id_val or None, role_val or None


# @beacon[
#   id=auto-beacon@WorkFlowyClientNexus.read_text_snippet_by_symbol._extract_ast_qualname-0hpl,
#   role=_symres_extract_ast_qualname,
#   slice_labels=ra-reconcile,ra-read-text-snippet,
#   kind=ast,
# ]
def _symres_extract_ast_qualname(note_str: str) -> str | None:
    for line in note_str.splitlines():
        stripped = line.strip()
        if stripped.startswith("AST_QUALNAME:"):
            return stripped.split(":", 1)[1].strip() or None
    return None


# @beacon[
#   id=auto-beacon@WorkFlowyClientNexus.read_text_snippet_by_symbol._normalize_node_name-rkap,
#   role=_symres_normalize_node_name,
#   slice_labels=ra-reconcile,ra-read-text-snippet,
#   kind=ast,
# ]
def _symres_normalize_node_name(raw_name: str | None) -> str:
    if not raw_name:
        return ""
    name = str(raw_name)
    # Strip leading decoration/emoji until alnum/underscore/dollar.
    i = 0
    while i < len(name) and not (name[i].isalnum() or name[i] in {"_", "$"}):
        i += 1
    name = name[i:].strip()
    if not name:
        return ""
    tokens = name.split()
    # Drop trailing #tags.
    while tokens and str(tokens[-1]).startswith("#"):
        tokens.pop()
    if not tokens:
        return ""
    # Drop structural prefixes like "ƒ", "class", "function", "method".
    #
    # NOTE: Vue-mapped nodes commonly appear as: "ƒ function updateScrollState()"
    # so we need to drop *multiple* consecutive structural tokens.
    while tokens and tokens[0] in {
        "ƒ",
        "class",
        "function",
        "method",
        "def",
        "async",
        "export",
        "default",
    }:
        tokens = tokens[1:]
    if not tokens:
        return ""
    core = " ".join(tokens)
    # Strip parameters after '('.
    paren = core.find("(")
    if paren != -1:
        core = core[:paren].strip()
    return core


# @beacon[
#   id=snippet-symbol@read_text_snippet_by_symbol._normalize_markdown_heading_name,
#   slice_labels=ra-read-text-snippet,nexus-md-header-path,ra-snippet-range,nexus-path-resolution-logic,
#   kind=ast,
#   comment=Markdown-only symbol normalization: trim leading decoration and trailing tags without source-code fuzzy splitting,
# ]
def _symres_normalize_markdown_heading_name(raw_name: str | None) -> str:
    """Normalize a Markdown heading/symbol without source-code fuzziness.

    Markdown headings are prose, not identifiers.  Keep the cleanup to the
    two user-facing conveniences that are safe for prose headings:
    leading decoration/emoji removal and trailing #tag removal.  In
    particular, do NOT take the last whitespace-delimited word and do NOT
    strip parenthesized text; both are too broad for Markdown headings and
    can create enormous ambiguity reports across the whole vault.
    """
    if not raw_name:
        return ""
    name = str(raw_name)
    i = 0
    while i < len(name) and not (name[i].isalnum() or name[i] in {"_", "$"}):
        i += 1
    name = name[i:].strip()
    if not name:
        return ""
    tokens = name.split()
    while tokens and str(tokens[-1]).startswith("#"):
        tokens.pop()
    return " ".join(tokens).strip()


# @beacon[
#   id=snippet-symbol@read_text_snippet_by_symbol._is_markdownish_path,
#   slice_labels=ra-read-text-snippet,nexus-md-header-path,ra-snippet-range,nexus-path-resolution-logic,
#   kind=ast,
#   comment=Markdown-only symbol resolution guard: detect Markdown-like file paths,
# ]
def _symres_is_markdownish_path(path: str | None) -> bool:
    p = _symres_normalize_note_path(path or "").lower()
    return p.endswith((".md", ".markdown", ".mdx"))


# @beacon[
#   id=snippet-symbol@read_text_snippet_by_symbol._node_looks_markdown,
#   slice_labels=ra-read-text-snippet,nexus-md-header-path,ra-snippet-range,nexus-path-resolution-logic,
#   kind=ast,
#   comment=Markdown-only symbol resolution guard: detect Markdown nodes even when scanning from a Root folder,
# ]
def _symres_node_looks_markdown(note_str: str, owner_path: str | None) -> bool:
    if _symres_is_markdownish_path(owner_path):
        return True
    if "MD_PATH:" in note_str:
        return True
    hdr = _extract_path_header_from_note(note_str)
    return bool(hdr and hdr[0] == "Path" and _symres_is_markdownish_path(hdr[1]))


# @beacon[
#   id=handle-resolution@_SymbolResolutionIndex,
#   role=class _SymbolResolutionIndex,
#   slice_labels=handle-resolution,ra-read-text-snippet,ra-workflowy-cache,
#   kind=ast,
#   comment=ONE per cache generation (NBBW follow-up): everything the symbol resolver used to rebuild on every call -- the {uuid: node} map, HIDE CARTOGRAPHER filtering, the FILE nodes with their resolved absolute paths, the children index, every FILE root's subtree walk in the original order (visits), per-node pre-extracted fields (beacon id/role, AST_QUALNAME and its short name, code and Markdown normalized names, Path header, basename/stem, Markdown-ness) and one exact-key map (key -> node ids) that is a superset of every exact match. Built from the immutable nodes list of the pinned CacheView; keyed on that list's identity (every refresh, journal adoption and local COW publication makes a new list). Pure, read-only after build.,
# ]
class _SymbolResolutionIndex:
    """Precomputed symbol-resolution state for ONE immutable nodes list."""

    def __init__(self, all_nodes: list) -> None:
        self.nodes_ref = all_nodes
        self.nodes_by_id: dict[str, dict[str, Any]] = {
            str(n.get("id")): n for n in all_nodes if n.get("id")
        }
        nodes_by_id = self.nodes_by_id
        # (file_node, path_header, abs_path) in the original scan order.
        self.file_nodes: list[tuple[dict[str, Any], str, str | None]] = []
        # Per FILE root position: owner_path_for_record and its Markdown-ness.
        self.root_owner: list[str] = []
        self.root_owner_md: list[bool] = []
        # nid -> [(global_visit_position, root_position), ...] in scan order.
        self.node_visits: dict[str, list[tuple[int, int]]] = {}
        # Every visit in the original full-scan order: (nid, root_position).
        self.all_visits: list[tuple[str, int]] = []
        # nid -> pre-extracted fields tuple (see _fields_for).
        self.fields: dict[str, tuple] = {}
        # exact key -> node ids whose beacon id/role, AST_QUALNAME, short AST
        # name, code/Markdown normalized name, or Path basename/stem equals it.
        self.keys: dict[str, set[str]] = {}
        if not nodes_by_id:
            return

        # HIDE CARTOGRAPHER sentinels (unchanged semantics).
        parent_by_id: dict[str, str] = {}
        for n in all_nodes:
            nid = n.get("id")
            pid = n.get("parent_id") or n.get("parentId")
            if nid and pid:
                parent_by_id[str(nid)] = str(pid)
        hide_ids: set[str] = set()
        for n in nodes_by_id.values():
            if _symres_is_hide_cartographer_node(n):
                nid = n.get("id")
                if nid:
                    hide_ids.add(str(nid))

        def _is_under_hidden_subtree(node_id: str) -> bool:
            cur = node_id
            visited: set[str] = set()
            while cur and cur not in visited:
                if cur in hide_ids:
                    return True
                visited.add(cur)
                cur = parent_by_id.get(cur)
            return False

        # FILE nodes via Path:/Root: headers, resolved to absolute paths once
        # per generation (portability PR1.1 semantics unchanged).
        for n in nodes_by_id.values():
            n_note = n.get("note") or n.get("no") or ""
            path_header = parse_path_or_root_from_note(str(n_note))
            if not path_header:
                continue
            nid = n.get("id")
            sid = str(nid) if nid else None
            if sid and _is_under_hidden_subtree(sid):
                continue
            abs_path: str | None = None
            if sid:
                try:
                    resolved = resolve_cartographer_path_from_node(
                        node_id=sid,
                        nodes_by_id=nodes_by_id,
                    )
                    abs_path = str(resolved.get("abs_path") or "") or None
                except Exception:
                    abs_path = None
            self.file_nodes.append((n, path_header, abs_path))

        children_by_parent: dict[str, list[dict[str, Any]]] = {}
        for n in all_nodes:
            pid = n.get("parent_id") or n.get("parentId")
            if pid:
                children_by_parent.setdefault(str(pid), []).append(n)

        pos = 0
        for root_pos, (file_node, owner_path, owner_abs_path) in enumerate(self.file_nodes):
            owner_path_for_record = owner_abs_path or owner_path
            self.root_owner.append(owner_path_for_record)
            self.root_owner_md.append(_symres_is_markdownish_path(owner_path_for_record))
            root_id = str(file_node.get("id")) if file_node.get("id") else None
            if not root_id:
                continue
            # The original _iter_subtree walk, verbatim (stack DFS, per-root visited).
            stack = [root_id]
            visited: set[str] = set()
            while stack:
                nid = stack.pop()
                if nid in visited:
                    continue
                visited.add(nid)
                node = nodes_by_id.get(nid)
                if not node:
                    continue
                self.all_visits.append((nid, root_pos))
                self.node_visits.setdefault(nid, []).append((pos, root_pos))
                pos += 1
                if nid not in self.fields:
                    self.fields[nid] = self._fields_for(node)
                for child in children_by_parent.get(nid, []) or []:
                    cid = child.get("id")
                    if cid:
                        stack.append(str(cid))

        keys = self.keys
        for nid, f in self.fields.items():
            for k in f[_F_KEYS]:
                if k:
                    keys.setdefault(k, set()).add(nid)

    @staticmethod
    def _fields_for(node: dict[str, Any]) -> tuple:
        note_str = str(node.get("note") or node.get("no") or "")
        bid, role = _symres_extract_beacon_fields(note_str)
        ast_q = _symres_extract_ast_qualname(note_str)
        short = _symres_short_ast_name(ast_q) if ast_q else None
        norm_code = _symres_normalize_node_name(node.get("name"))
        norm_md = _symres_normalize_markdown_heading_name(node.get("name"))
        hdr = _extract_path_header_from_note(note_str)
        hdr_base = hdr_stem = None
        if hdr and hdr[0] == "Path":
            hdr_base = os.path.basename(_symres_normalize_note_path(hdr[1]))
            hdr_stem = Path(hdr_base).stem
        node_md = _symres_node_looks_markdown(note_str, None)
        exact_keys = (bid, role, ast_q, short, norm_code, norm_md, hdr_base, hdr_stem)
        return (note_str, bid, role, ast_q, short, norm_code, norm_md, hdr, hdr_base, hdr_stem, node_md, exact_keys)


# Field positions in _SymbolResolutionIndex.fields tuples.
(
    _F_NOTE, _F_BID, _F_ROLE, _F_AST, _F_SHORT, _F_NORM_CODE, _F_NORM_MD,
    _F_HDR, _F_HDR_BASE, _F_HDR_STEM, _F_NODE_MD, _F_KEYS,
) = range(12)


def _symres_short_ast_name(q: str) -> str:
    # Python: WorkFlowyClientNexus.read_text_snippet_by_symbol
    # Vue:    vue:script0:updateScrollState
    # JS/TS:  may include either '.' or ':' depending on the mapper
    s = (q or "").strip()
    if ":" in s:
        s = s.rsplit(":", 1)[-1]
    if "." in s:
        s = s.rsplit(".", 1)[-1]
    return s


_SYMBOL_INDEX_LOCK = threading.Lock()
_SYMBOL_INDEX_SLOT: "list[_SymbolResolutionIndex]" = []


# @beacon[
#   id=handle-resolution@_live_nodes_for_symbol_legs,
#   role=_live_nodes_for_symbol_legs(client),
#   slice_labels=handle-resolution,ra-read-text-snippet,ra-workflowy-cache,
#   kind=ast,
#   comment=THE ONE node list the symbol legs read (Archive Reads U1, §4.8): when the current snapshot's archive context carries an overlay, the LIVE view's nodes list -- the symbol legs never see an overlay record and the per-generation symbol index stays keyed on the live list (same identity as a non-augmented operation's, so no index thrash); otherwise today's export_nodes_impl list, byte-identically. read_text_snippet_by_symbol and beacon_get_code_snippet obtain all_nodes ONLY through it. A UUID or AP item of render_symbols/render_nodes that resolves to an archive record renders from the record and is never passed to a disk or snippet tier.,
# ]
async def _live_nodes_for_symbol_legs(client: Any) -> list:
    """The node list for every symbol leg — always the LIVE list (Axiom 12).

    Inside an archive-augmented operation the pinned map carries overlay
    records; feeding them to the symbol legs would index archived mapped
    nodes AND evict the live per-generation symbol index.  This ONE
    accessor hands back the live view's own nodes list in that case, and
    today's ``export_nodes_impl`` list otherwise (byte-identical; the same
    loud CacheViewError outside a boundary).
    """
    from ..coherence.operation_cache import current_operation_cache

    snapshot = current_operation_cache(required=False)
    context = getattr(snapshot, "archive", None) if snapshot is not None else None
    overlay = getattr(context, "overlay", None) if context is not None else None
    if overlay is not None:
        return overlay.live_view.nodes_export["nodes"]
    raw = await export_nodes_impl(
        client, node_id=None, use_cache=True, force_refresh=False
    )
    return raw.get("nodes") or []


# @beacon[
#   id=handle-resolution@_symbol_resolution_index_for,
#   role=_symbol_resolution_index_for(all_nodes),
#   slice_labels=handle-resolution,ra-read-text-snippet,ra-workflowy-cache,
#   kind=ast,
#   comment=The ONE accessor for the per-generation symbol index: a single slot keyed on the identity of the pinned CacheView's immutable nodes list (strong reference held, so identity is sound); a new generation rebuilds and replaces it under one lock. Called from worker threads only (the build walks the whole cache). No TTL, no knob. Always the live list (archives never reach it) -- every symbol leg obtains all_nodes through _live_nodes_for_symbol_legs, so the slot never holds an augmented list.,
# ]
def _symbol_resolution_index_for(all_nodes: list) -> _SymbolResolutionIndex:
    with _SYMBOL_INDEX_LOCK:
        if _SYMBOL_INDEX_SLOT and _SYMBOL_INDEX_SLOT[0].nodes_ref is all_nodes:
            return _SYMBOL_INDEX_SLOT[0]
        index = _SymbolResolutionIndex(all_nodes)
        _SYMBOL_INDEX_SLOT[:] = [index]
        return index


# @beacon[
#   id=handle-resolution@_resolve_symbol_candidates_sync,
#   role=_resolve_symbol_candidates_sync(all_nodes, file_path, symbol, symbol_kind, *, return_candidates_only, suppress_tags, scope_root_ids),
#   slice_labels=handle-resolution,ra-read-text-snippet,ra-snippet-range,nexus-path-resolution-logic,
#   kind=ast,
#   comment=THE symbol-resolution pipeline behind read_text_snippet_by_symbol / read_uuid_from_symbol (beacon.resolve, beacon.snippet by name, the Q3 batch Phase B, render_symbols), synchronous so callers run it in a worker thread. Same steps and results as before the index (file_path narrowing, beacon/ast/name exact scan, dotted-tail, contains and cross-kind fallbacks, #wfy-suppress filter before 0/1/N, descriptors, errors); the per-visit match block runs only over the visits of nodes whose exact keys can match a symbol variant (a superset of every exact hit), and over every visit, exactly as before, only when the requested kinds find no exact hit. scope_root_ids ([ap:WB323O] root_handles) drops candidates outside every root AFTER suppression and BEFORE the 0/1/N decision -- the same descendant-of-any-root gate render_symbols applies; a symbol matched only outside the scope raises a not-found naming the scope (candidates-only mode reports scope_filtered_count instead of raising). Returns the candidates-only dict, or ('resolved', target_id, nodes_by_id, requested_symbol_kind, node_to_file_path) for the snippet path; raises NetworkError on none / many.,
# ]
def _resolve_symbol_candidates_sync(
    all_nodes: list,
    file_path: str | None,
    symbol: str,
    symbol_kind: str,
    *,
    return_candidates_only: bool,
    suppress_tags: "list[str] | None",
    scope_root_ids: "list[str] | None" = None,
) -> Any:
    index = _symbol_resolution_index_for(all_nodes)
    nodes_by_id = index.nodes_by_id
    if not nodes_by_id:
        raise NetworkError(
            "read_text_snippet_by_symbol: /nodes-export snapshot is empty; cannot resolve symbol",
        )
    file_nodes = index.file_nodes
    if not file_nodes:
        raise NetworkError(
            "read_text_snippet_by_symbol: no Cartographer-mapped FILE nodes with Path:/Root: found",
        )
    # 3) Restrict FILE set by file_path when provided.
    #
    # - If file_path is absolute, match against resolved abs_path.
    # - If file_path is relative with separators, match against the note header.
    # - If file_path is a basename, match by basename of the note header.
    search_roots: list[tuple[dict[str, Any], str, str | None]]
    if file_path:
        fp = file_path.strip()
        if not fp:
            search_roots = file_nodes
        else:
            is_abs = _looks_absolute_path(fp)
            fp_norm = _symres_normalize_note_path(fp)

            matches: list[tuple[dict[str, Any], str, str | None]] = []
            if is_abs:
                target_norm = _symres_canonical_path(fp)
                matches = [
                    (n, p, ap) for (n, p, ap) in file_nodes
                    if ap and _symres_canonical_path(ap) == target_norm
                ]
            else:
                if "/" in fp_norm or "\\" in fp:
                    # Relative path filter.
                    #
                    # Cartographer FILE nodes often store only a basename in their
                    # note header ("Path: RecordComparisonDisplay.vue") even when
                    # the caller provides a repo-relative path
                    # ("frontend/src/components/RecordComparisonDisplay.vue").
                    #
                    # Therefore we match against either:
                    #   1) the literal Path:/Root: header, OR
                    #   2) the resolved on-disk absolute path (suffix match).
                    matches = [
                        (n, p, ap)
                        for (n, p, ap) in file_nodes
                        if _symres_normalize_note_path(p) == fp_norm
                        or (ap and _symres_normalize_note_path(ap).endswith(fp_norm))
                    ]
                else:
                    # Basename filter.
                    #
                    # Accept either an exact basename ("WidgetTile.vue") or an
                    # extensionless stem ("WidgetTile") when unambiguous.
                    matches = [
                        (n, p, ap)
                        for (n, p, ap) in file_nodes
                        if os.path.basename(p) == fp
                        or Path(os.path.basename(p)).stem == fp
                        or (ap and Path(os.path.basename(ap)).stem == fp)
                    ]

            if not matches:
                raise NetworkError(
                    "read_text_snippet_by_symbol: no FILE node with Path:/Root: matching "
                    f"{file_path!r} was found",
                )

            # Prefer matches that correspond to real files on disk.
            existing_matches = [
                (n, p, ap)
                for (n, p, ap) in matches
                if ap and os.path.isfile(ap)
            ]
            if existing_matches:
                matches = existing_matches

            paths = sorted({(ap or p) for _, p, ap in matches})
            if len(paths) > 1:
                raise NetworkError(
                    "read_text_snippet_by_symbol: ambiguous file_path; matches: "
                    + ", ".join(repr(p) for p in paths),
                )
            search_roots = matches

    else:
        search_roots = file_nodes

    # Build symbol variants for robust matching.
    #
    # Example:
    #   symbol="class WorkFlowyNode" should match AST_QUALNAME="WorkFlowyNode".
    symbol_norm = _symres_normalize_node_name(symbol)
    symbol_tail = symbol.split()[-1].strip() if symbol.split() else ""
    if symbol_tail:
        # Strip parameters and common trailing punctuation.
        if "(" in symbol_tail:
            symbol_tail = symbol_tail.split("(", 1)[0].strip()
        symbol_tail = symbol_tail.strip(":,;{}[]")

    symbol_variants: list[str] = []
    for v in (symbol, symbol_norm, symbol_tail):
        vv = (v or "").strip()
        if vv and vv not in symbol_variants:
            symbol_variants.append(vv)

    # Markdown-specific variants intentionally exclude symbol_tail.  A prose
    # heading like "Project Database Migration - Final Cleanup" must not turn
    # into a vault-wide substring/exact search for just "Cleanup".
    markdown_symbol_norm = _symres_normalize_markdown_heading_name(symbol)
    markdown_symbol_variants: list[str] = []
    for v in (symbol, markdown_symbol_norm):
        vv = (v or "").strip()
        if vv and vv not in markdown_symbol_variants:
            markdown_symbol_variants.append(vv)

    # Buckets for matches by strategy.
    node_to_file_path: dict[str, str] = {}
    beacon_hits: set[str] = set()
    ast_hits: set[str] = set()
    name_hits: set[str] = set()

    # Contains-based fallback buckets (only consulted if no exact matches).
    # These help when the caller passes a descriptive symbol like:
    #   "class WorkFlowyNode"
    # or includes emoji/tag noise.
    contains_beacon_hits: set[str] = set()
    contains_ast_hits: set[str] = set()
    contains_name_hits: set[str] = set()

    # Needles for substring search. We keep this conservative:
    # - Use symbol_variants (original + normalized + tail)
    # - Ignore very short tokens (<3 chars)
    contains_needles = [v for v in symbol_variants if len(v) >= 3]
    contains_needles_lc = [v.lower() for v in contains_needles]

    # @beacon[
    #   id=auto-beacon@WorkFlowyClientNexus.read_text_snippet_by_symbol._record_hit-oous,
    #   role=WorkFlowyClientNexus.read_text_snippet_by_symbol._record_hit,
    #   slice_labels=ra-reconcile,ra-read-text-snippet,
    #   kind=ast,
    # ]
    def _record_hit(node: dict[str, Any], owner_path: str, bucket: str) -> None:
        nid = node.get("id")
        if not nid:
            return
        s_nid = str(nid)
        node_to_file_path.setdefault(s_nid, owner_path)
        if bucket == "beacon":
            beacon_hits.add(s_nid)
        elif bucket == "ast":
            ast_hits.add(s_nid)
        elif bucket == "name":
            name_hits.add(s_nid)

    # @beacon[
    #   id=snippet-symbol@read_text_snippet_by_symbol._record_contains_hit,
    #   role=read_text_snippet_by_symbol._record_contains_hit,
    #   slice_labels=ra-reconcile,ra-read-text-snippet,ra-snippet-range,
    #   kind=ast,
    #   comment=Helper: record a candidate match based on contains-substring fallback,
    # ]
    def _record_contains_hit(node: dict[str, Any], owner_path: str, bucket: str) -> None:
        nid = node.get("id")
        if not nid:
            return
        s_nid = str(nid)
        node_to_file_path.setdefault(s_nid, owner_path)
        if bucket == "beacon":
            contains_beacon_hits.add(s_nid)
        elif bucket == "ast":
            contains_ast_hits.add(s_nid)
        elif bucket == "name":
            contains_name_hits.add(s_nid)

    # Determine which strategies are enabled.
    #
    # Accept a few human-friendly aliases so callers can use values like
    # "function" (common mental model) instead of our internal "name".
    requested_symbol_kind_raw = (symbol_kind or "auto").strip().lower()
    symbol_kind_aliases: dict[str, str] = {
        "auto": "auto",
        "beacon": "beacon",
        "ast": "ast",
        "name": "name",
        # Friendly aliases
        "function": "name",
        "method": "name",
        "class": "name",
        "identifier": "name",
        "qualname": "ast",
    }
    requested_symbol_kind = symbol_kind_aliases.get(
        requested_symbol_kind_raw,
        requested_symbol_kind_raw,
    )
    if requested_symbol_kind not in {"auto", "beacon", "ast", "name"}:
        # Soft fallback for unknown kinds: treat as 'auto' rather than
        # failing hard. This keeps callers resilient to arbitrary labels
        # while preserving explicit behavior for known kinds.
        requested_symbol_kind = "auto"

    use_beacon = requested_symbol_kind in {"auto", "beacon"}
    use_ast = requested_symbol_kind in {"auto", "ast"}
    use_name = requested_symbol_kind in {"auto", "name"}

    # Always collect all strategy buckets during the scan so we can
    # transparently fallback to cross-kind resolution if the requested
    # kind yields no match.
    collect_beacon = True
    collect_ast = True
    collect_name = True

    # 4-5) Scan (INDEXED). The per-visit block below is the original scan
    # body over pre-extracted fields; it runs, in the original visit order,
    # over (a) only the visits of nodes whose exact keys can equal a symbol
    # variant (every exact hit is such a node), or (b) every visit, when the
    # requested kinds find no exact hit and the contains / cross-kind
    # fallbacks need the complete buckets.
    root_pos_by_node = {id(n): i for i, (n, _p, _ap) in enumerate(file_nodes)}
    allowed_roots = {root_pos_by_node[id(n)] for (n, _p, _ap) in search_roots}
    fields_by_id = index.fields
    root_owner = index.root_owner
    root_owner_md = index.root_owner_md

    def _scan_visit(nid: str, root_pos: int) -> None:
        node = nodes_by_id[nid]
        f = fields_by_id[nid]
        note_str = f[_F_NOTE]
        owner_path_for_record = root_owner[root_pos]
        node_is_markdown = root_owner_md[root_pos] or f[_F_NODE_MD]
        exact_variants = markdown_symbol_variants if node_is_markdown else symbol_variants

        if collect_beacon:
            beacon_id_val, role_val = f[_F_BID], f[_F_ROLE]
            if (beacon_id_val and beacon_id_val in exact_variants) or (
                role_val and role_val in exact_variants
            ):
                _record_hit(node, owner_path_for_record, "beacon")

        if collect_ast:
            ast_q = f[_F_AST]
            if ast_q:
                # Qualified variant ('.' or ':') -> exact equality; otherwise
                # match the final segment of the qualname.
                short = f[_F_SHORT]
                matched = False
                for v in exact_variants:
                    if not v:
                        continue
                    if "." in v or ":" in v:
                        if ast_q == v:
                            matched = True
                            break
                    else:
                        if short == v:
                            matched = True
                            break
                if matched:
                    _record_hit(node, owner_path_for_record, "ast")

        if collect_name:
            norm_name = f[_F_NORM_MD] if node_is_markdown else f[_F_NORM_CODE]
            if norm_name:
                if norm_name in exact_variants:
                    _record_hit(node, owner_path_for_record, "name")
                else:
                    # Convenience: allow resolving FILE nodes by filename/stem.
                    hdr_base = f[_F_HDR_BASE]
                    if hdr_base is not None:
                        if hdr_base in exact_variants or f[_F_HDR_STEM] in exact_variants:
                            _record_hit(node, owner_path_for_record, "name")

        # Contains-based fallbacks (Markdown deliberately excluded).
        if contains_needles_lc and not node_is_markdown:
            raw_name_lc = str(node.get("name") or "").lower()
            note_lc = note_str.lower()

            if collect_beacon:
                beacon_id_val, role_val = f[_F_BID], f[_F_ROLE]
                if beacon_id_val or role_val:
                    bid_lc = (beacon_id_val or "").lower()
                    role_lc = (role_val or "").lower()
                    if any(n in bid_lc for n in contains_needles_lc) or any(
                        n in role_lc for n in contains_needles_lc
                    ):
                        _record_contains_hit(node, owner_path_for_record, "beacon")

            if collect_ast:
                ast_q = f[_F_AST]
                if ast_q:
                    ast_lc = ast_q.lower()
                    if any(n in ast_lc for n in contains_needles_lc):
                        _record_contains_hit(node, owner_path_for_record, "ast")

            if collect_name:
                if any(n in raw_name_lc for n in contains_needles_lc):
                    _record_contains_hit(node, owner_path_for_record, "name")

                hdr = f[_F_HDR]
                if hdr and hdr[0] in {"Path", "Root"}:
                    hdr_lc = str(hdr[1] or "").lower()
                    if any(n in hdr_lc for n in contains_needles_lc):
                        _record_contains_hit(node, owner_path_for_record, "name")

            if any(n in note_lc for n in contains_needles_lc):
                ast_q = f[_F_AST]
                if collect_ast and ast_q:
                    _record_contains_hit(node, owner_path_for_record, "ast")
                elif collect_name:
                    _record_contains_hit(node, owner_path_for_record, "name")

    def _keyed_visits(key_values) -> list[tuple[int, int, str]]:
        cand: set[str] = set()
        for v in key_values:
            if v:
                cand.update(index.keys.get(v, ()))
        visits = [
            (gpos, rpos, nid)
            for nid in cand
            for (gpos, rpos) in index.node_visits.get(nid, ())
            if rpos in allowed_roots
        ]
        visits.sort()
        return visits

    def _main_pass(full: bool) -> None:
        for bucket in (
            beacon_hits, ast_hits, name_hits,
            contains_beacon_hits, contains_ast_hits, contains_name_hits,
        ):
            bucket.clear()
        node_to_file_path.clear()
        if full:
            for nid, rpos in index.all_visits:
                if rpos in allowed_roots:
                    _scan_visit(nid, rpos)
        else:
            main_keys = list(symbol_variants) + list(markdown_symbol_variants)
            if "." in symbol:
                # Nodes the dotted-tail fallback can hit get their main-pass
                # records (contains buckets, first owner) exactly as before.
                main_keys.append(symbol.rsplit(".", 1)[-1].strip())
            for _gpos, rpos, nid in _keyed_visits(main_keys):
                _scan_visit(nid, rpos)

    _main_pass(full=False)

    # 6) Compute union of hits across enabled strategies and enforce uniqueness.
    active_sets: list[set[str]] = []
    if use_beacon:
        active_sets.append(beacon_hits)
    if use_ast:
        active_sets.append(ast_hits)
    if use_name:
        active_sets.append(name_hits)

    union_ids: set[str] = set()
    for s in active_sets:
        union_ids.update(s)

    # Robust fallback: if caller provided a dotted symbol like
    # "WorkFlowyClientNexus._is_cartographer_parse_error_sentinel" but the Cartographer node
    # is module-level ("_is_cartographer_parse_error_sentinel"), retry once using the final
    # segment. This is a common agent failure mode.
    #
    # Safety:
    # - We only do this when the symbol contains a dot.
    # - We do NOT guess further than the last segment.
    # - We still raise ambiguity if multiple matches exist.
    def _dotted_tail_pass() -> None:
        if "." not in symbol:
            return
        tail = symbol.rsplit(".", 1)[-1].strip()
        if not tail or tail == symbol:
            return
        for _gpos, rpos, nid in _keyed_visits([tail]):
            node = nodes_by_id[nid]
            f = fields_by_id[nid]
            owner_path_for_record = root_owner[rpos]
            if root_owner_md[rpos] or f[_F_NODE_MD]:
                # Dotted-tail fallback is identifier-oriented. For Markdown,
                # periods are normal prose punctuation and should not trigger
                # a second broad search on the final sentence fragment.
                continue

            if use_beacon:
                if f[_F_BID] == tail or f[_F_ROLE] == tail:
                    _record_hit(node, owner_path_for_record, "beacon")

            if use_ast:
                ast_q = f[_F_AST]
                if ast_q:
                    if "." in tail or ":" in tail:
                        if ast_q == tail:
                            _record_hit(node, owner_path_for_record, "ast")
                    else:
                        if f[_F_SHORT] == tail:
                            _record_hit(node, owner_path_for_record, "ast")

            if use_name:
                norm_name = f[_F_NORM_CODE]
                if norm_name and norm_name == tail:
                    _record_hit(node, owner_path_for_record, "name")

    if not union_ids:
        _dotted_tail_pass()
        # Recompute union with the updated hit sets.
        union_ids = set()
        for s in active_sets:
            union_ids.update(s)

    if not union_ids:
        # (b) No exact hit for the requested kinds: rebuild EVERY bucket over
        # EVERY visit, exactly as the pre-index full scan, then the dotted
        # tail again, so the contains / cross-kind fallbacks below see the
        # complete buckets.
        _main_pass(full=True)
        _dotted_tail_pass()
        union_ids = set()
        for s in active_sets:
            union_ids.update(s)

    if not union_ids:
        # Last resort: contains-based fallback.
        # This is only used when exact matching fails. It searches for the
        # symbol (or its normalized/tail variants) as a substring in:
        # - node name
        # - AST_QUALNAME line
        # - beacon id/role
        # - Path/Root header
        # - note text (bucketed as AST when AST_QUALNAME exists)
        active_contains: list[set[str]] = []
        if use_beacon:
            active_contains.append(contains_beacon_hits)
        if use_ast:
            active_contains.append(contains_ast_hits)
        if use_name:
            active_contains.append(contains_name_hits)

        for s in active_contains:
            union_ids.update(s)

    if not union_ids and requested_symbol_kind != "auto":
        # Fallback requested by UX: if the requested kind produced no
        # match, try cross-kind resolution before failing.
        fallback_exact = beacon_hits | ast_hits | name_hits
        if fallback_exact:
            union_ids.update(fallback_exact)
        else:
            union_ids.update(
                contains_beacon_hits
                | contains_ast_hits
                | contains_name_hits,
            )

    # GLOBAL SUPPRESSION (Dan's ruling, [ap:7ORCPL]): drop every candidate
    # under a #wfy-suppress'd ancestor AFTER all fallbacks and BEFORE the
    # 0/1/N decision below -- the same post-filter render_symbols applies.
    if suppress_tags and union_ids:
        union_ids = {
            nid
            for nid in union_ids
            if not node_has_suppress_ancestor(nodes_by_id, nid, suppress_tags)
        }

    # ROOT SCOPING (Dan's ask, [ap:WB323O]): when a root_handles scope is
    # given, drop candidates outside EVERY root -- AFTER suppression and
    # BEFORE the 0/1/N decision, the same descendant-of-any-root gate
    # render_symbols applies (scope FILTERS, it never picks an LCA). The
    # filter runs outside the per-generation index (like suppression), so
    # the index stays keyed on the node list only. A symbol matched only
    # outside the scope raises a not-found NAMING the scope (the agent can
    # widen or drop it) instead of a bare "no matching node".
    scope_dropped = 0
    if scope_root_ids and union_ids:
        pre_scope_count = len(union_ids)
        union_ids = {
            nid
            for nid in union_ids
            if is_descendant_of_any_root(nodes_by_id, nid, scope_root_ids)
        }
        scope_dropped = pre_scope_count - len(union_ids)

    # Shared per-candidate descriptor builder. Used by BOTH the ambiguity
    # report (string form) and the candidates-only structured return, so a
    # single match and one row of a multi-match report carry identical
    # fields. Returns a dict; the string form is rendered from it below.
    # @beacon[
    #   id=snippet-symbol@read_text_snippet_by_symbol._build_candidate_descriptor,
    #   slice_labels=ra-read-text-snippet,ra-snippet-range,nexus-path-resolution-logic,
    #   kind=ast,
    #   comment=Shared per-candidate descriptor builder (uuid/name/file_path/ast_qualname/line/via) used by BOTH the ambiguity report and read_uuid_from_symbol's candidates-only return, so a single match and one ambiguity row are byte-identical.
    # ]
    def _build_candidate_descriptor(nid: str) -> dict[str, Any]:
        node = nodes_by_id.get(nid) or {}
        nname = node.get("name") or "(no name)"
        fpath = node_to_file_path.get(nid)
        note_str = str(node.get("note") or node.get("no") or "")
        ast_q = _symres_extract_ast_qualname(note_str)
        line_no = node.get("orig_lineno_start_unused")
        if not isinstance(line_no, int):
            line_no = node.get("line") if isinstance(node.get("line"), int) else None
        if not isinstance(line_no, int) and ast_q:
            # Fallback for Vue/JS synthetic lambda scopes where line metadata
            # may be absent in cached nodes, e.g.:
            #   vue:script0:__lambda_320_3.tintOpts
            m_lambda = re.search(r"__lambda_(\d+)_(\d+)", ast_q)
            if m_lambda:
                try:
                    line_no = int(m_lambda.group(1))
                except Exception:  # noqa: BLE001
                    line_no = None

        buckets: list[str] = []
        if nid in beacon_hits:
            buckets.append("beacon")
        if nid in ast_hits:
            buckets.append("ast")
        if nid in name_hits:
            buckets.append("name")
        if nid in contains_beacon_hits:
            buckets.append("beacon~contains")
        if nid in contains_ast_hits:
            buckets.append("ast~contains")
        if nid in contains_name_hits:
            buckets.append("name~contains")

        return {
            "uuid": nid,
            "name": nname,
            "file_path": fpath,
            "ast_qualname": ast_q,
            "line": line_no if isinstance(line_no, int) else None,
            "via": buckets,
        }

    # @beacon[
    #   id=snippet-symbol@read_text_snippet_by_symbol._render_candidate_line,
    #   slice_labels=ra-read-text-snippet,ra-snippet-range,nexus-path-resolution-logic,
    #   kind=ast,
    #   comment=Render one candidate descriptor as the canonical ambiguity-report line (id=.. line=.. ast=.. name=.. file=.. via=..), preserving the exact pre-refactor string format.
    # ]
    def _render_candidate_line(desc: dict[str, Any]) -> str:
        ast_q = desc.get("ast_qualname") or "(none)"
        fpath = desc.get("file_path") or "(unknown Path)"
        line_no = desc.get("line")
        line_repr = str(line_no) if isinstance(line_no, int) else "?"
        return (
            f"id={desc['uuid']} line={line_repr} ast={ast_q!r} "
            f"name={desc['name']!r} file={fpath!r} via={'+'.join(desc.get('via') or [])}"
        )

    # CANDIDATES-ONLY SHORT-CIRCUIT (read_uuid_from_symbol engine).
    # When the caller only wants resolved UUID(s), return the structured
    # candidate list now -- BEFORE any file read -- covering all three
    # outcomes (0 / 1 / N) without raising. The snippet path below is
    # untouched and only runs when return_candidates_only is False.
    if return_candidates_only:
        max_candidates = 80
        sorted_union_ids = sorted(union_ids)
        descriptors = [
            _build_candidate_descriptor(nid)
            for nid in sorted_union_ids[:max_candidates]
        ]
        result: dict[str, Any] = {
            "success": True,
            "match_count": len(union_ids),
            "resolved_symbol": symbol,
            "resolved_symbol_kind": requested_symbol_kind,
            "resolved_symbol_kind_input": symbol_kind,
            "candidates": descriptors,
            "truncated": max(0, len(sorted_union_ids) - max_candidates),
        }
        if scope_root_ids and scope_dropped:
            # [ap:WB323O] additive signal for the structured (non-raising)
            # callers (beacon.resolve): "no such symbol" and "matched only
            # outside your scope" are different answers to an agent.
            result["scope_filtered_count"] = scope_dropped
        return result

    if not union_ids:
        if scope_root_ids and scope_dropped:
            # [ap:WB323O] the snippet path names the scope so the agent can
            # widen or drop it (candidates-only mode never raises; it reports
            # match_count 0 + scope_filtered_count instead).
            scope_display = ", ".join(
                _short_handle_prefix(r) for r in scope_root_ids
            )
            raise NetworkError(
                "read_text_snippet_by_symbol: symbol "
                f"{symbol!r} matched {scope_dropped} node(s) but every "
                "candidate lies outside the requested root_handles scope "
                f"({scope_display}); widen or drop the scope."
            )
        raise NetworkError(
            "read_text_snippet_by_symbol: no matching node found for symbol "
            f"{symbol!r} (symbol_kind={symbol_kind!r})",
        )

    if len(union_ids) > 1:
        # Build a concise ambiguity report. Cap the emitted detail lines so
        # even a genuinely broad exact match cannot flood/crash the caller.
        details: list[str] = []
        max_ambiguity_details = 80
        sorted_union_ids = sorted(union_ids)
        for nid in sorted_union_ids[:max_ambiguity_details]:
            details.append(_render_candidate_line(_build_candidate_descriptor(nid)))
        if len(sorted_union_ids) > max_ambiguity_details:
            details.append(
                f"... truncated {len(sorted_union_ids) - max_ambiguity_details} additional candidates; "
                "refine file_path or symbol to narrow the search."
            )
        raise NetworkError(
            "read_text_snippet_by_symbol: symbol is ambiguous; candidates:\n"
            + "\n".join(details),
        )

    target_id = next(iter(union_ids))
    return ("resolved", target_id, nodes_by_id, requested_symbol_kind, node_to_file_path)


# CORE/LAB BOUNDARY PLAN:
# This file is the principal mixed boundary in the repo.
# Keep compatibility during migration, but split core Cartographer/F12/snippet/
# path-portability logic away from the advanced gemstone pipeline.
# @beacon[
#   id=ncv1@file-boundary,
#   role=boundary split: api_client_nexus mixed core-v1 cartographer vs lab-only nexus pipeline,
#   slice_labels=nexus-portability,nexus-split-boundary,
#   kind=span,
#   show_span=false,
# ]
def _log_glimpse_to_file(operation_type: str, node_id: str, result: dict[str, Any]) -> None:
    """Deprecated no-op.

    Historically appended GLIMPSE/SCRY debug snapshots to runtime markdown files
    under uuid_and_glimpse_explorer/ (glimpse.md, glimpse_full.md, scry.md).
    Those files are no longer useful and should not be generated in the
    open-source/installable build. Keep the function as a no-op so existing
    call sites remain harmless and do not need to branch.
    """
    return


# CORE V1 KEEPER:
# Preserve the portability model built around a top-level absolute Root and
# descendant relative Path values. This cluster is central to transferable
# installation and must fail closed when a real on-disk path cannot be found.
# @beacon[
#   id=ncv1@path-root-portability,
#   role=core keeper: cartographer path-root portability and note-header resolution,
#   slice_labels=nexus-portability,nexus-core-v1,nexus--config,nexus-path-resolution-logic,
#   kind=span,
#   show_span=false,
# ]
# @beacon[
#   id=auto-beacon@parse_path_or_root_from_note-cw31,
#   role=parse_path_or_root_from_note(note_str),
#   slice_labels=nexus-md-header-path,nexus-path-resolution-logic,
#   kind=ast,
# ]
def parse_path_or_root_from_note(note_str: str | None) -> str | None:
    """Extract a filesystem path from a Cartographer note header.

    Recognizes both "Path:" (per-file metadata) and "Root:" (Cartographer root).
    Returns the value after the colon, stripped, or None if not found.
    """
    # Header must be the VERY FIRST LINE and its first whitespace-delimited
    # token must be exactly "Path:" or "Root:" (Cartographer always writes it
    # there). This prevents prose/context-comment lines deeper in the note
    # (e.g. "Root: value (or, as a fallback...)") from being misread as a path.
    lines = (note_str or "").splitlines()
    first_line = lines[0].strip() if lines else ""
    token = first_line.split(None, 1)[0] if first_line else ""
    if token in ("Path:", "Root:"):
        return first_line.split(":", 1)[1].strip() or None
    return None


# Sentinel header for the F12+4 "save the generated file" dummy block (below).
_F12P4_DUMMY_BLOCK_COMMENT = (
    "# (F12+4 dummy metadata block) This node lives INSIDE a mapped Markdown file. "
    "The Path: line above is NOT part of that primary file — it lets a DIRECT F12+1 "
    "on THIS node re-split the saved subset .md into children. A later F12+3 on the "
    "primary file silently DROPS this whole block (metadata blocks are stripped on "
    "regeneration) and rebuilds correct AST metadata, so the Path: line is never "
    "written to the primary file. Display-only; safe to ignore."
)


# @beacon[
#   id=carto-rev-mat@_extract_dummy_path_from_metadata_block,
#   role=ƒ _extract_dummy_path_from_metadata_block(note_str),
#   slice_labels=nexus-md-header-path,nexus-path-resolution-logic,carto-rev-markdown-materialize,
#   kind=ast,
#   comment=F12+4 "save generated file" isolated reader: extract an ABSOLUTE Path: from INSIDE a leading MD_PATH: dummy metadata block on a node that lives inside a mapped Markdown file. Deliberately NOT folded into the universal first-line-only parse_path_or_root_from_note / _extract_path_header_from_note (those stay strict line-0 so ordinary nodes are never misclassified as FILE nodes). Used ONLY as a fallback by the F12+1 file-node refresh when no line-0 Path:/Root: header is present.,
# ]
def _extract_dummy_path_from_metadata_block(note_str: str | None) -> str | None:
    """Extract an absolute ``Path:`` from inside a leading ``MD_PATH:`` dummy block.

    This is the ISOLATED reader for the F12+4 "save the generated file" regime
    (Dan, 2026). When F12+4 is run on a node that lives inside an already-mapped
    Markdown file and the user chooses to KEEP the generated subset ``.md``, the
    node's note is set to a dummy metadata block of the shape::

        MD_PATH:
        Path: <ABSOLUTE path to the saved .md>
        # (F12+4 dummy metadata block) ...explanatory comment...
        ---

    Two consumers must agree on this shape:
      * F12+3 (``markdown_roundtrip.nexus_to_tokens`` -> ``_strip_md_path_block``)
        strips any leading ``MD_PATH:`` … ``---`` block before emitting body, so
        the dummy block (and its ``Path:`` line) is NEVER written to the primary
        file on a later F12+3. That is the whole safety property.
      * F12+1 on THIS node must still find the saved ``.md`` to re-split it —
        which is what THIS function provides.

    Why this is separate from ``parse_path_or_root_from_note`` /
    ``_extract_path_header_from_note``: those are the UNIVERSAL FILE/FOLDER
    classifiers and are intentionally strict line-0-only, used in many places.
    Widening them to peer inside metadata blocks would risk misclassifying
    ordinary nodes as FILE nodes. This reader is scoped to exactly the F12+1
    file-refresh fallback.

    CONTRACT: the value is returned VERBATIM and is REQUIRED to be ABSOLUTE.
    Unlike a normal descendant FILE node (whose relative ``Path:`` segment is
    walked up the ancestor ``Root:`` chain), this node's ancestors are Markdown
    HEADINGS of the primary file, not folder roots — there is no root chain to
    walk. The save-side writer always emits an absolute path; a hand-corrupted
    relative value is unsupported (it will simply fail the downstream
    ``os.path.exists`` check, which is the safe failure).

    Returns the absolute path string, or ``None`` when the note is not a
    leading ``MD_PATH:`` dummy block containing a ``Path:`` line.
    """
    lines = (note_str or "").splitlines()
    if not lines or lines[0].strip() != "MD_PATH:":
        return None
    # Scan the block body (between the MD_PATH: opener and the closing '---')
    # for a line whose first token is exactly 'Path:'.
    for raw in lines[1:]:
        stripped = raw.strip()
        if stripped == "---":
            break
        tok = stripped.split(None, 1)[0] if stripped else ""
        if tok == "Path:":
            return stripped.split(":", 1)[1].strip() or None
    return None


# @beacon[
#   id=carto-rev-mat@_extract_filebase_from_note,
#   slice_labels=nexus-md-header-path,nexus-path-resolution-logic,carto-rev-markdown-materialize,
#   kind=ast,
#   comment=Parse a FILEBASE: value from a note's leading metadata block for F12+4 filename construction. Metadata block = lines from the top until the first blank line OR a '---' line (an optional leading '---' front-matter opener is skipped). FILEBASE: may appear on ANY line in that block (first occurrence wins); the value is everything after the colon, right-stripped of any trailing run of #tags / emoji. Additive + forward-looking (YAML-front-matter-ish); does NOT touch the first-line-only Path:/Root: path-walking contract.,
# ]
def _extract_filebase_from_note(note_str: str | None) -> str | None:
    """Extract a ``FILEBASE:`` value from a note's leading metadata block.

    The metadata block is the run of lines from the TOP of the note up to (but
    not including) the first BLANK line or the first ``---`` line, whichever
    comes first. An optional leading ``---`` on the very first line is treated
    as a front-matter opener and skipped (the scan then runs until the next
    blank line or closing ``---``).

    Within that block, the FIRST line whose first whitespace-delimited token is
    exactly ``FILEBASE:`` (all-caps, colon required) supplies the value: the
    text after the colon, with any trailing run of ``#tags`` / emoji / the
    trident stripped from the RIGHT, and surrounding whitespace trimmed.

    Returns the cleaned file-base string, or ``None`` when no FILEBASE token is
    present in the leading block.

    BACKWARD COMPATIBILITY: this is a brand-new, additive parser. It is used
    ONLY by F12+4 filename construction and is completely independent of the
    first-line-only ``Path:``/``Root:`` header contract used by
    ``parse_path_or_root_from_note`` / ``_extract_path_header_from_note`` /
    ``resolve_cartographer_path_from_node`` (those are unchanged and still read
    only line 0). A FILEBASE line elsewhere in the block is invisible to path
    walking.

    TWO READ POSITIONS (Dan, 2026 — F12+4 inside a mapped Markdown file):
    A Dump Bay node carries its ``FILEBASE:`` as the note's first line. But
    once the enclosing capsule has been written back to disk via F12+3, that
    same Dump Bay node gains a leading Cartographer metadata block
    (``MD_PATH:`` … ``---`` or ``BEACON (…)`` … ``---``), pushing the FILEBASE
    DOWN to the first line *below* that block. So we look in BOTH positions:
      (1) the note's own leading block (original case — FILEBASE at the top),
          and
      (2) the block that immediately follows a leading Cartographer metadata
          block (post-F12+3 case — FILEBASE just under the closing ``---``).
    First match wins, position (1) before (2).
    """
    if not note_str:
        return None
    lines = str(note_str).splitlines()
    if not lines:
        return None

    def _scan_block_for_filebase(start_idx: int) -> tuple[str | None, int]:
        """Scan a leading metadata-ish block from ``start_idx``.

        Returns ``(filebase_or_None, idx_after_block)``. The block runs until
        the first blank line or a ``---`` fence; ``idx_after_block`` points at
        the line *after* a closing ``---`` (or at the terminator otherwise) so
        the caller can continue scanning a following block.
        """
        i = start_idx
        # Optional leading '---' front-matter opener: skip it and scan below.
        if i < len(lines) and lines[i].strip() == "---":
            i += 1
        while i < len(lines):
            stripped = lines[i].strip()
            if stripped == "":
                return None, i  # blank terminator (no closing fence consumed)
            if stripped == "---":
                return None, i + 1  # closing fence consumed
            token = stripped.split(None, 1)[0] if stripped else ""
            if token == "FILEBASE:":
                value = stripped.split(":", 1)[1] if ":" in stripped else ""
                return _strip_trailing_tags_and_emoji(value), i + 1
            i += 1
        return None, i

    # Position (1): FILEBASE in the note's own leading block (original case).
    fb, after_first = _scan_block_for_filebase(0)
    if fb:
        return fb

    # Position (2): FILEBASE just below a leading Cartographer metadata block.
    # Only attempt this when line 0 actually opened such a block (MD_PATH: or
    # BEACON (…)) — i.e. the post-F12+3 Dump Bay case. We skip any blank lines
    # between the block's closing '---' and the FILEBASE line.
    first_line = lines[0].strip() if lines else ""
    opened_metadata_block = (
        first_line == "MD_PATH:" or first_line.startswith("BEACON (")
    )
    if opened_metadata_block and after_first < len(lines):
        j = after_first
        while j < len(lines) and lines[j].strip() == "":
            j += 1
        fb2, _ = _scan_block_for_filebase(j)
        if fb2:
            return fb2

    return None


# The targeted VS16 fallback set (Unicode 17 emoji-data.txt): emoji bases
# with default TEXT presentation whose general category the broad
# So/Sk/Mn/Cs heuristic in _emoji_component_end does NOT cover
# (Po / Ll / Sm / Pd). Each becomes an emoji only through an
# immediately-following U+FE0F (emoji presentation selector), so the scanner
# accepts them ONLY in that form; a bare base stays ordinary text. This is
# deliberately NOT a claim of full UTS #51 coverage -- it is the exact repair
# set for the category heuristic (the reported bug: U+203C DOUBLE EXCLAMATION
# MARK '‼' + VS16 '‼️' was rejected as a supplied emoji run).
_EMOJI_BASES_REQUIRING_VS16_FALLBACK = frozenset(
    {
        0x203C,  # ‼ DOUBLE EXCLAMATION MARK (Po)
        0x2049,  # ⁉ EXCLAMATION QUESTION MARK (Po)
        0x2139,  # ℹ INFORMATION SOURCE (Ll)
        *range(0x2194, 0x219A),  # ↔↕↖↗↘↙ arrows (Sm)
        0x2934,  # ⤴ ARROW POINTING RIGHTWARDS THEN CURVING UPWARDS (Sm)
        0x2935,  # ⤵ ARROW POINTING RIGHTWARDS THEN CURVING DOWNWARDS (Sm)
        0x3030,  # 〰 WAVY DASH (Pd)
        0x303D,  # 〽 PART ALTERNATION MARK (Po)
    }
)


# @beacon[
#   id=note-sessions@_emoji_component_end,
#   slice_labels=nexus-core-v1,
#   kind=ast,
#   comment=THE ONE shared emoji/symbol component scanner for node names. Returns the end index of one recognized emoji component/sequence at a position -- trident, ZWJ/variation selectors, supplementary-plane codepoints, So/Sk/Mn/Cs categories, digit/#/* keycap sequences, and the targeted VS16-fallback bases (accepted only with an immediately-following U+FE0F). Consumed by both left-edge name scanners (_split_leading_name_emoji_run, _lstrip_leading_ws_and_emoji) and the right-edge FILEBASE token predicate, so the definition of 'emoji decoration' can never drift between edges.,
# ]
def _emoji_component_end(text: str, index: int) -> int | None:
    """Return the index just past one emoji component/sequence at ``index``.

    Returns ``None`` when the character at ``index`` is ordinary text. A
    component is one of: the trident (U+1F531); ZWJ (U+200D) or a variation
    selector (U+FE0E/U+FE0F); any supplementary-plane codepoint (>= U+1F000);
    a So/Sk/Mn/Cs category character; a keycap sequence (0-9/#/* with
    optional U+FE0F plus U+20E3, consumed whole); or one of the targeted
    ``_EMOJI_BASES_REQUIRING_VS16_FALLBACK`` bases -- accepted ONLY when
    immediately followed by U+FE0F (base + selector consumed together), so a
    bare text-presentation punctuation mark is never mistaken for an emoji.
    """
    import unicodedata

    ch = text[index]
    if ch in "0123456789#*":
        j = index + 1
        if j < len(text) and text[j] == "\ufe0f":
            j += 1
        return j + 1 if j < len(text) and text[j] == "\u20e3" else None
    if ch == "\U0001F531":  # trident decoration
        return index + 1
    if ch in ("\u200d", "\ufe0f", "\ufe0e"):  # ZWJ / variation selectors
        return index + 1
    if ord(ch) >= 0x1F000:  # supplementary-plane emoji ranges
        return index + 1
    if ord(ch) in _EMOJI_BASES_REQUIRING_VS16_FALLBACK:
        if index + 1 < len(text) and text[index + 1] == "\ufe0f":
            return index + 2
        return None
    if unicodedata.category(ch) in ("So", "Sk", "Mn", "Cs"):
        return index + 1
    return None


# @beacon[
#   id=carto-rev-mat@_strip_trailing_tags_and_emoji,
#   slice_labels=nexus-md-header-path,nexus-path-resolution-logic,carto-rev-markdown-materialize,
#   kind=ast,
#   comment=Right-strip a trailing run of #tags, the trident decoration, and standalone emoji tokens from a FILEBASE value so they never leak into the constructed .md filename. Whitespace-token based: pops trailing whitespace-split tokens that are #tags / trident / pure-emoji until a real content token remains. Emoji classification is delegated to the ONE shared _emoji_component_end scanner (VS16-fallback bases and keycap sequences included), so the right edge can never drift from the left-edge name scanners.,
# ]
def _strip_trailing_tags_and_emoji(value: str | None) -> str:
    """Right-strip trailing #tags / trident / standalone-emoji from a value.

    Operates on whitespace-split tokens: pops trailing tokens that are #tags,
    the trident glyph, or pure emoji/symbol runs, then rejoins. The remaining
    left portion (the real content) is returned, surrounding whitespace
    trimmed. Used to clean a FILEBASE value before it becomes a filename
    stem. Emoji classification is delegated to the ONE shared scanner,
    :func:`_emoji_component_end`.
    """
    s = (value or "").strip()
    if not s:
        return ""

    def _is_emoji_or_symbol_token(tok: str) -> bool:
        # A token counts as droppable decoration when it is entirely one or
        # more emoji/symbol components recognized by the ONE shared scanner
        # (keycap sequences and VS16-fallback bases included). A token with
        # any ordinary content is kept.
        if not tok:
            return False
        i = 0
        while i < len(tok):
            end = _emoji_component_end(tok, i)
            if end is None:
                return False
            i = end
        return True

    tokens = s.split()
    while tokens:
        last = tokens[-1]
        if last.startswith("#") and len(last) > 1:
            tokens.pop()
            continue
        if _is_emoji_or_symbol_token(last):
            tokens.pop()
            continue
        break
    return " ".join(tokens).strip()


# @beacon[
#   id=carto-rev-mat@find_filebase_from_ancestors,
#   slice_labels=nexus-md-header-path,nexus-path-resolution-logic,carto-rev-markdown-materialize,
#   kind=ast,
#   comment=Walk the ANCESTOR chain (the node itself first, then up via parent_id) and return the nearest FILEBASE: value found in any ancestor's note metadata block. Used by F12+4 to prefix the new .md filename with a contextual base (e.g. a Curation-Capsule-root FILEBASE) independent of any capsule terminology/template. Returns None when no ancestor carries a FILEBASE.,
# ]
def find_filebase_from_ancestors(
    *,
    node_id: str,
    nodes_by_id: dict[str, dict[str, Any]],
) -> str | None:
    """Return the nearest ancestor FILEBASE value, or None.

    Walks from ``node_id`` upward via ``parent_id`` (the node itself is checked
    first, then each ancestor). The FIRST node whose note's leading metadata
    block contains a ``FILEBASE:`` line wins (nearest-ancestor-first). See
    ``_extract_filebase_from_note`` for the block/parse rules.
    """
    current_id: str | None = str(node_id)
    visited: set[str] = set()
    while current_id and current_id not in visited:
        visited.add(current_id)
        n = nodes_by_id.get(str(current_id))
        if not n:
            break
        note_str = n.get("note") or n.get("no") or ""
        fb = _extract_filebase_from_note(str(note_str))
        if fb:
            return fb
        parent_id_val = n.get("parent_id") or n.get("parentId")
        current_id = str(parent_id_val) if parent_id_val else None
    return None


# @beacon[
#   id=auto-beacon@_cleanse_cartographer_path_value-7m0d,
#   role=ƒ _cleanse_cartographer_path_value(file_path),
#   slice_labels=nexus-md-header-path,nexus-path-resolution-logic,
#   kind=ast,
# ]
def _cleanse_cartographer_path_value(file_path: str | None) -> str | None:
    """Cleanse a Cartographer path value without trying to re-root it.

    This is safe for both absolute and relative paths.
    """
    if not file_path or not isinstance(file_path, str):
        return file_path

    p = file_path
    # Common invisible whitespace that can appear from copy/paste / WF rendering
    p = p.replace("\u00a0", " ")  # NBSP
    p = p.replace("\u200b", "")  # zero-width space
    p = p.replace("\ufeff", "")  # BOM
    # Strip surrounding quotes
    p = p.strip().strip('"').strip("'")
    return p


# @beacon[
#   id=auto-beacon@_extract_path_header_from_note-vp2c,
#   role=_extract_path_header_from_note(note_str),
#   slice_labels=nexus-md-header-path,nexus-path-resolution-logic,
#   kind=ast,
# ]
def _extract_path_header_from_note(note_str: str | None) -> tuple[str, str] | None:
    """Return (kind, value) for a Cartographer Path:/Root: note header.

    A note is only a FILE/FOLDER/Root header when its VERY FIRST LINE's
    first whitespace-delimited token is exactly ``Path:`` or ``Root:``.
    This deliberately ignores any later line (and any mid-line occurrence),
    so prose/context-comment lines such as ``Root: value (or, as a
    fallback...)`` inside an AST node's note are never misread as a real
    path header. Cartographer always writes the Path:/Root: header as the
    first line of the note, so first-line-only is both correct and safe.
    """
    first_line = (note_str or "").splitlines()[0] if (note_str or "").splitlines() else ""
    token = first_line.strip().split(None, 1)[0] if first_line.strip() else ""
    if token == "Root:":
        return ("Root", first_line.strip().split(":", 1)[1].strip())
    if token == "Path:":
        return ("Path", first_line.strip().split(":", 1)[1].strip())
    return None


# @beacon[
#   id=note-sessions@_path_value_looks_like_any_file,
#   slice_labels=nexus-md-header-path,nexus-path-resolution-logic,carto-rev-markdown-materialize,
#   kind=ast,
#   comment=Stateless predicate: does a Cartographer Path: value name a FILE (has a filename extension) rather than a bare FOLDER segment? A folder node's Path: is a bare segment (e.g. 'client', 'src/workflowy_mcp') with no extension; a file node's value ends in an extension (.md/.py/.js...). Root: values are always directories (caller passes kind). MOVED here from server.py (June 2026) to be the single source of truth co-located with _extract_path_header_from_note and the new _classify_node_map_state; server.py keeps a thin local-import wrapper. Self-contained (os only) so the move inverts no dependency.,
# ]
def _path_value_looks_like_any_file(value: str) -> bool:
    """Return True iff ``value`` (a Path: header value) names a file (has an extension).

    A FOLDER node carries a bare path segment (e.g. ``client`` or
    ``src/workflowy_mcp``) with no filename extension; a FILE node's value ends
    in a recognized extension (``.md``, ``.py``, ``.js`` ...). We treat any
    trailing ``.<ext>`` on the basename as a file marker. ``Root:`` values are
    always directories (handled by the caller passing kind), so this is only
    consulted for ``Path:`` values.
    """
    import os as _os
    base = _os.path.basename(str(value or "").replace("\\", "/").rstrip("/"))
    stem, ext = _os.path.splitext(base)
    return bool(ext) and len(ext) <= 12 and bool(stem)


# @beacon[
#   id=note-sessions@_classify_node_map_state,
#   role=_classify_node_map_state(node_id: str, nodes_by_id),
#   slice_labels=nexus-path-resolution-logic,ra-workflowy-cache,nexus-md-header-path,nexus--md-preview,
#   kind=ast,
#   comment=Read-only classifier of a node's relationship to the Cartographer file/folder map, used as the mutation guard for the note-session tools (first consumer). Walks parent_id UP the /nodes-export cache (node itself first; cycle-guarded; ~512-hop cap), stopping at the FIRST node carrying a first-line Path:/Root: header (nearest-header-wins; header-less ancestors skipped). Classifies into UNMAPPED (no header anywhere) | FILE (header on the node ITSELF, Path: with a file extension) | INSIDE_FILE (header on an ANCESTOR, Path: with a file extension) | FOLDER (Root: anywhere, or a bare extension-less Path: anywhere). Composes ONLY on the two vetted, now-co-located helpers _extract_path_header_from_note + _path_value_looks_like_any_file. Mutates nothing, no disk, no API. Re-run live on every mutation so moving nodes in Workflowy can't leave a stale verdict.,
# ]
def _classify_node_map_state(
    node_id: str,
    nodes_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Classify a node's relationship to the Cartographer file/folder map.

    🛑 NOTE FOR THE MARKDOWN COMPOSER: you do NOT need to call this per-node. 🛑
    The Markdown preview composer (_build_markdown_preview_from_tree) decides
    regime by threading a flag down from a cache-derived ROOT SEED
    (_root_in_non_md_file_from_cache uses THIS function for the root only).
    That threading is PROVABLY equivalent to calling this per node for a
    connected visible tree — see the STOP block atop
    _build_markdown_preview_from_tree. Switching the composer to per-node calls
    here is NOT a bug fix; without added DOM-parent-vs-cache-parent hierarchy
    staleness it would be LESS live than the DOM-threaded flag. Do not 'fix'
    the composer this way. (This function's real first consumer is the
    note-session mutation guard, below.)

    Read-only. Walks ``parent_id`` upward from ``node_id`` (the node itself is
    checked FIRST), cycle-guarded, capped at ~512 hops. At each node it reads
    the strict first-line-only ``Path:``/``Root:`` header via
    ``_extract_path_header_from_note`` and STOPS at the first node that carries
    one -- intervening header-less ancestors are skipped ("nearest header
    wins"). Classification then depends on WHICH node carried the header and
    WHAT it says:

      * ``Root:`` (anywhere)                         -> FOLDER
      * ``Path:`` with a file extension, on the node -> FILE
      * ``Path:`` with a file extension, on ancestor -> INSIDE_FILE
      * ``Path:`` with a bare (extension-less) value -> FOLDER
      * no header found anywhere up the chain        -> UNMAPPED

    This is header-based (depends on the note's first-line ``Path:``/``Root:``),
    NOT live-AST/beacon-based -- the intended primitive for the note-session
    mutation guard.

    Returns a verdict dict::

        {
          "state": "unmapped" | "file" | "inside_file" | "folder",
          "header_node_id": str | None,   # the node that carried the header
          "path_value": str | None,       # raw value after the Path:/Root: colon
          "file_path": str | None,        # path_value when state is file/inside_file
        }
    """
    visited: set[str] = set()
    cur: str | None = str(node_id) if node_id else None
    hops = 0
    while cur and cur not in visited and hops < 512:
        visited.add(cur)
        node = nodes_by_id.get(cur)
        if not node:
            break
        header = _extract_path_header_from_note(node.get("note") or node.get("no"))
        if header is not None:
            kind, value = header
            if kind == "Root":
                return {
                    "state": "folder",
                    "header_node_id": cur,
                    "path_value": value,
                    "file_path": None,
                }
            # kind == "Path"
            if _path_value_looks_like_any_file(value):
                is_self = cur == str(node_id)
                return {
                    "state": "file" if is_self else "inside_file",
                    "header_node_id": cur,
                    "path_value": value,
                    "file_path": value,
                }
            # Bare, extension-less Path: -> a folder node.
            return {
                "state": "folder",
                "header_node_id": cur,
                "path_value": value,
                "file_path": None,
            }
        cur = node.get("parent_id") or node.get("parentId")
        cur = str(cur) if cur else None
        hops += 1

    return {
        "state": "unmapped",
        "header_node_id": None,
        "path_value": None,
        "file_path": None,
    }


# @beacon[
#   id=note-sessions@_anchor_target_guard_error,
#   role=_anchor_target_guard_error(verdict),
#   slice_labels=nexus-path-resolution-logic,nexus-md-header-path,nexus--anchors,
#   kind=ast,
#   comment=Shared anchor/capture placement guard used by create_note_session AND add_to_anchor. Given a _classify_node_map_state verdict it returns an actionable error string when the target is a BAD home for an anchor/capture else None. Rejects FOLDER nodes and NON-Markdown mapped files (and inside such files) because those cannot be persisted to disk via F12+3 (Markdown-only) so the node would be wiped on the next F12+1. A Markdown / inside-Markdown / unmapped target returns None (allowed); the caller still surfaces the mapped_subtree F12+3 advisory for the Markdown-file case.,
# ]
def _anchor_target_guard_error(verdict: dict[str, Any]) -> str | None:
    """Return an error string if ``verdict`` is a bad anchor/capture home, else None.

    Shared by ``create_note_session`` and ``add_to_anchor`` so both apply the
    SAME placement rules:

    * FOLDER: rejected (content cannot live directly under a folder node).
    * FILE / INSIDE_FILE whose file is NOT Markdown (.md/.markdown): rejected,
      because a non-Markdown mapped file cannot be regenerated from Workflowy
      via F12+3 (that path is Markdown-only); the added node would be
      unpersistable and wiped on the next disk-to-Workflowy F12+1 reconcile.
    * FILE / INSIDE_FILE that IS Markdown: allowed (None); the caller still
      surfaces the mapped_subtree F12+3 advisory.
    * UNMAPPED: allowed (None) -- the normal case for a plain anchors parent.
    """
    state = verdict.get("state")
    if state == "folder":
        return (
            "Refused: the target is at/under a Cartographer FOLDER node "
            f"(`{verdict.get('path_value')}`). Anchors / captures can't live "
            "directly under a folder node. If you want content here, map it to a "
            "FILE first (e.g. F12+4 to materialize it as a Markdown file, or place "
            "it under a file node) -- then it will be allowed."
        )
    if state in ("file", "inside_file"):
        fp = str(verdict.get("file_path") or "")
        low = fp.lower()
        if not (low.endswith(".md") or low.endswith(".markdown")):
            return (
                "Refused: the target is at/inside a NON-Markdown Cartographer file "
                f"(`{fp}`). Anchors / captures placed there cannot be persisted back "
                "to disk (F12+3 regeneration is Markdown-only), so the node would be "
                "wiped on the next F12+1. Put it under a plain (unmapped) node, or "
                "inside a Markdown file, instead."
            )
    return None


# @beacon[
#   id=note-sessions@_resolve_uuid_with_prefix_fallback,
#   role=_resolve_uuid_with_prefix_fallback(supplied_uuid: str, nodes_by_id),
#   slice_labels=ra-workflowy-cache,nexus-path-resolution-logic,handle-resolution,
#   kind=ast,
#   comment=Shared UUID-prefix grace queries the pinned identity directory for each shaved prefix and returns only its candidates in source order. Private maps keep their own key computation; UUID case literal grp prefixes archive filters the 8-hex floor and invented-tail grace are unchanged.,
# ]
def _resolve_uuid_with_prefix_fallback(
    supplied_uuid: str,
    nodes_by_id: dict[str, dict[str, Any]],
    *,
    max_candidates: int = 25,
    min_prefix_len: int = 8,
    key_prefix: str = "",
    key_filter: "Callable[[str], bool] | None" = None,
) -> dict[str, Any]:
    """Progressive UUID-prefix fallback for a /nodes-export cache miss.

    The SINGLE, tool-neutral implementation of UUID-hallucination tolerance,
    shared by the anchor tools, ``beacon_get_code_snippet`` (the snippet
    resolver), and ``workflowy_scry``: the supplied UUID is hyphen-normalized and
    we shave one character at a time off the END, from the full length down to
    ``min_prefix_len`` characters (8 = the full first segment), querying the
    pinned identity directory for nodes whose normalized UUID starts with
    that prefix. Private maps compute matches over their own keys.
    We stop at the FIRST prefix length that yields one or more matches
    (longest prefix -> closest candidates).

    ``key_filter`` (Archive Reads, §4.4.2): an optional predicate over map
    keys; when given, ONLY keys for which it returns True are candidates.
    The two-phase partition passes the live partition (overlay records
    excluded) or the archive partition (only overlay records) — the ONE
    kernel serves both phases; nothing here knows about archives.

    Returns one of:
      * ``{"resolved_uuid": <real uuid>, "matched_prefix_len": int}`` -- exactly
        ONE node matched the longest-yielding prefix. The caller adopts this
        UUID and proceeds; ``matched_prefix_len`` (23db916f) lets the Layer-1
        wrapper distinguish a SHAVED handle (a silent UUID correction, echoed
        by the result finalizer) from a clean prefix that matched at its own
        full length (silent, no echo).
      * ``{"candidates": [{"uuid": str, "name": str}, ...],
            "matched_prefix_len": int, "truncated": int}`` -- MORE THAN ONE
        node matched. The caller raises a 'did you mean?' disambiguation
        error and NEVER auto-picks (anchor ops mutate Workflowy, so a wrong
        guess would silently write to the wrong node).
      * ``{}`` -- no prefix of length >= ``min_prefix_len`` matched anything.

    ``key_prefix`` (optional, default ""): a non-UUID LITERAL PREFIX that every
    key in ``nodes_by_id`` (and the supplied id) carries and which must be
    STRIPPED before the hyphen-normalized hex backtracking runs. This lets the
    same resolver serve SLICE-GROUP ids, which are ``"grp-" + uuid4().hex``:
    pass ``key_prefix="grp-"`` so ``grp-2577...`` and the stored keys are both
    reduced to their bare hex (``2577...``) before matching, and the returned
    ``resolved_uuid`` is the FULL original key (prefix re-attached) so callers
    use it verbatim. The default "" preserves the exact prior behavior for the
    cache-UUID callers (anchor / snippet / SCRY), which pass plain dashed UUIDs.

    Pure / read-only: no API call, no disk, no mutation. Best-effort on a
    malformed cache (empty ``nodes_by_id`` simply yields ``{}``).
    Only the minimum prefix must be hex: a nonhex invented tail is still
    shaved exactly as before. AP-shaped inputs cannot enter that UUID scan.
    """
    if not supplied_uuid or not nodes_by_id:
        return {}

    def _norm(raw: Any) -> str:
        """Strip the literal key_prefix (if present) then hyphen-normalize."""
        s = str(raw)
        if key_prefix and s.startswith(key_prefix):
            s = s[len(key_prefix):]
        return s.replace("-", "")

    candidate_id = _norm(supplied_uuid)
    if len(candidate_id) < min_prefix_len:
        return {}
    if any(char not in "0123456789abcdefABCDEF" for char in candidate_id[:min_prefix_len]):
        return {}
    from ..cache_index import index_facts, pinned_view

    view = pinned_view(nodes_by_id)
    identity = index_facts(view, "identity") if view is not None else None
    for prefix_len in range(len(candidate_id), min_prefix_len - 1, -1):
        prefix = candidate_id[:prefix_len]
        if identity is not None:
            candidate_ids = identity.prefix_ids(prefix)
            if key_prefix:
                # A literal key prefix is stripped before matching. Query
                # both directory ranges, then restore only their source order.
                prefixed = identity.prefix_ids(key_prefix.replace("-", "") + prefix)
                candidate_ids = sorted(
                    set(candidate_ids).union(prefixed), key=identity.source_ranks.__getitem__
                )
        else:
            candidate_ids = nodes_by_id.keys()
        matches = [
            nid
            for nid in candidate_ids
            if (key_filter is None or key_filter(nid))
            and _norm(nid).startswith(prefix)
        ]
        if len(matches) == 1:
            return {"resolved_uuid": matches[0], "matched_prefix_len": prefix_len}
        if len(matches) > 1:
            kept = matches[:max_candidates]
            candidates = []
            for nid in kept:
                node = nodes_by_id.get(nid) or {}
                name = str(node.get("name") or node.get("nm") or "").strip()
                candidates.append({"uuid": nid, "name": name})
            return {
                "candidates": candidates,
                "matched_prefix_len": prefix_len,
                "truncated": max(0, len(matches) - len(kept)),
            }
    return {}


# @beacon[
#   id=note-sessions@load_nodes_by_id_from_cache,
#   slice_labels=ra-workflowy-cache,nexus-path-resolution-logic,mci-cache-seams,handle-resolution,
#   kind=ast,
#   comment=Shared cache-map adapter returns captured snapshots views and caller maps unchanged. A client's exact pinned export-list proof borrows that view's immutable nodes_by_id; private lists keep their own computation. Cache-only errors and caller miss framing are unchanged; no API refresh or account-sized pinned copy.,
# ]
def load_nodes_by_id_from_cache(source: Any) -> dict[str, dict[str, Any]]:
    """Build/return the ``{uuid: node}`` map for one pinned cache generation.

    The single canonical cache-map builder for handle resolution.  S03 §8.1:
    accepts the operation's ALREADY-CAPTURED structures and never
    independently reacquires when the caller owns a map:

    * :class:`coherence.operation_cache.OperationCacheSnapshot` — its exact
      ``nodes_by_id`` (zero reacquisition, one generation);
    * :class:`coherence.cache_view.CacheView` — its exact ``nodes_by_id``;
    * a plain ``{uuid: node}`` mapping — returned as-is (caller-owned);
    * otherwise a client — borrows the exact view map when the strict accessor
      returns that view's list; other lists rebuild as before through
      accessor ``client._get_nodes_export_cache_nodes()``, which reads the
      task-local operation snapshot or fails LOUDLY outside an operation
      boundary (S03-B loud-boundary tightening): no API call, no refresh,
      no publisher-live fallback.

    Raises whatever the accessor raises on a missing/malformed cache
    (``RuntimeError``); callers wrap this in their own try/except and apply
    their own miss-policy.  Never mutates; returned maps are the immutable
    view's own structures — read-only by contract (Axiom 5).
    """
    from ..coherence.cache_view import CacheView
    from ..coherence.operation_cache import OperationCacheSnapshot
    from ..cache_index import pinned_view

    if isinstance(source, OperationCacheSnapshot):
        return source.nodes_by_id  # type: ignore[return-value]
    if isinstance(source, CacheView):
        return source.nodes_by_id
    if isinstance(source, Mapping):
        return source  # type: ignore[return-value]
    all_nodes = source._get_nodes_export_cache_nodes() or []
    view = pinned_view(all_nodes)
    if view is not None:
        return view.nodes_by_id
    return {
        str(n.get("id")): n
        for n in all_nodes
        if isinstance(n, dict) and n.get("id")
    }


# @beacon[
#   id=handle-resolution@prepare-identity-read,
#   role=prepare_identity_for_read,
#   slice_labels=mci-cache-index,handle-resolution,
#   kind=ast,
#   comment=Loop-side exact-map proof awaits the carried heavy identity family before synchronous UUID AP or short-handle queries. Returns immutable facts for that view or None for a caller's private map; no copy or reacquisition.,
# ]
async def prepare_identity_for_read(nodes_by_id):
    """Install identity off the loop when needed by this exact pinned map."""
    from ..cache_index import index_facts_async, pinned_view

    view = pinned_view(nodes_by_id)
    return await index_facts_async(view, "identity") if view is not None else None


# Grammar for the bracketed-UUID handle leniency (Dan, 2026): the WHOLE
# candidate must be '[...]'-wrapped and the interior must be pure hex with
# optional hyphens, starting and ending on a hex char. Defined HERE, adjacent
# to the Layer-1 resolver that consumes it, so handle grammar lives in one
# physical location and cannot drift (the same rule the AP-ID syntax block
# above follows for its domain).
_BRACKETED_UUID_HANDLE_RE = re.compile(
    r"^\[([0-9a-fA-F](?:[0-9a-fA-F-]*[0-9a-fA-F])?)\]$"
)


# @beacon[
#   id=note-sessions@unwrap_bracketed_uuid_handle,
#   slice_labels=nexus-path-resolution-logic,handle-resolution,
#   kind=ast,
#   comment=BRACKETED-UUID HANDLE UNWRAPPER (Dan, 2026) -- the ONE pure edge normalizer for an AP-ID-style square-bracket wrapper around a UUID or its first-segment prefix ('[a2e552e3]' / '[a2e552e3-eb42-...]'), the form an agent produces when it conflates the two bracketed handle grammars. Unwraps ONLY when the whole (whitespace-stripped) candidate is [...] -wrapped AND the interior is pure hex (+ optional hyphens) with >= 8 normalized chars -- the full first segment, matching the prefix kernel's min_prefix_len floor -- so short bracketed hex cores (<8) and bracketed NON-hex AP cores ('[K7M2QF]') stay AP-ID-domain exclusive, and '[ap:CORE]' (colon => non-hex) is never touched. Returns any non-matching or non-string candidate VERBATIM (no str-coercion, no strip side effect): a pure pass-through for every other input shape. Consumed by exactly TWO originators -- the Layer-1 wrapper (resolve_uuid_like_node_handle, so EVERY funnel inherits: anchor dock verbs via _resolve_generic_node_handle / resolve_uuid_or_anchor_point_handle, Layer-3 resolve_node_handle, glimpse roots, scry, grace-resolve) and the render_symbols per-item ROUTER (_resolve_lightning_rod_symbol_items_from_cache, whose _uuid_shaped classification runs BEFORE Layer-1) -- so the bracket leniency is ONE grammar with no per-site drift.,
# ]
def unwrap_bracketed_uuid_handle(candidate: Any) -> Any:
    """Strip one AP-ID-style ``[...]`` wrapper from around a UUID-like handle.

    Agents occasionally wrap a UUID -- or its first-segment prefix -- in
    square brackets (``'[a2e552e3]'``), conflating the ``[ap:CORE]`` handle
    grammar with the UUID grammar. This is the ONE pure normalizer for that
    leniency; see the beacon above for the two originators that consume it.

    UNWRAP rule (deliberately narrow so NO handle is stolen from the AP-ID
    domain): the whitespace-stripped candidate must be wholly ``[...]``-wrapped
    AND the interior must be pure hex (optional hyphens, hex at both ends)
    with >= 8 chars after hyphen removal (the full first segment -- parity
    with :func:`_resolve_uuid_with_prefix_fallback`'s ``min_prefix_len``
    floor, so anything shorter is useless to the UUID kernel anyway and
    remains AP-domain exclusive). The interior is returned WITH its original
    hyphens (a dashed full UUID then hits the Layer-1 exact-key check).

    NEVER unwrapped (returned verbatim): ``[ap:CORE]`` / ``ap:CORE`` (the
    colon is non-hex; the AP leg owns them), bracketed non-hex cores
    (``[K7M2QF]`` -- already accepted by :func:`_normalize_ap_id_input`),
    bracketed hex shorter than 8 normalized chars, interior whitespace, and
    anything not wholly bracket-wrapped. Non-string candidates are returned
    verbatim (no ``str()`` coercion), keeping this a pure pass-through.

    Precedence note: on a pure-hex bracketed core that matches NO UUID (exact
    or prefix), the UUID leg simply stays unresolved and
    :func:`resolve_uuid_or_anchor_point_handle` falls through to the AP leg
    exactly as documented -- so a genuine mnemonic AP core like
    ``[A1B2C3D4]`` still resolves against a node named ``[ap:A1B2C3D4] ...``.
    Pure / deterministic; no I/O.
    """
    if not isinstance(candidate, str):
        return candidate
    text = candidate.strip()
    if not text.startswith("["):
        return candidate
    m = _BRACKETED_UUID_HANDLE_RE.match(text)
    if not m:
        return candidate
    inner = m.group(1)
    if len(inner.replace("-", "")) < 8:
        return candidate
    return inner


# @beacon[
#   id=nexus-archives@archive-keys-of,
#   role=_archive_keys_of(nodes_by_id),
#   slice_labels=nexus--archives,handle-resolution,
#   kind=ast,
#   comment=The ARCHIVE PARTITION of a cache map (Archive Reads U1, §4.4.1), computed ONCE per call: the ids whose records carry the _nexus_archive marker — the marker, never the operation context, is the authority, so the partition is correct in any thread and everywhere the map travels. Consumed by the Layer-1 primitive and the AP primitive to split their candidate universes live-first; empty when the map is live-only, which keeps every kernel call byte-identical to pre-archive behaviour. (U2: the beacon block this helper inherited at the U1 insertion point carried a duplicate id — the map refresh flagged it; this is now the helper's own block with a unique id.)
# ]
def _archive_keys_of(nodes_by_id: Any) -> "frozenset[str]":
    """The archive partition of a cache map, computed ONCE per call (E39).

    Archive Reads (§4.4.1): membership is read off the record MARKER (the
    ``_nexus_archive`` key), never the operation context, so the partition
    is correct in any thread and everywhere the map travels.
    """
    if not nodes_by_id:
        return frozenset()
    from ..archive_context import is_archive_record

    return frozenset(
        nid for nid, node in nodes_by_id.items() if is_archive_record(node)
    )


def _maybe_record_archive_served(supplied: str, map_key: str, node: Any) -> None:
    """Record an archive-answered resolution, side-band (§4.4.4).

    ``supplied`` is the handle exactly as the caller passed it (the §5.1
    banner's ``handle`` field); ``map_key`` is the resolved id.  No-op
    unless the node is an overlay record carrying its provenance;
    ``record_archive_served`` itself no-ops without a context.
    """
    if not isinstance(node, dict):
        return
    from ..archive_context import ARCHIVE_RECORD_KEY, record_archive_served

    provenance = node.get(ARCHIVE_RECORD_KEY)
    if isinstance(provenance, dict):
        record_archive_served(str(supplied), str(map_key), provenance)


def _record_shave_correction_if_shaved(
    supplied_uuid: str,
    resolved: str,
    matched_prefix_len: Any,
    key_prefix: str,
    nodes_by_id: Any,
) -> None:
    """The ONE handle-correction echo for a SHAVED kernel hit (23db916f).

    Shared by the live and the archive phase of the Layer-1 primitive so
    the two can never drift; an exact hit and a clean prefix stay silent.
    """
    normalized_supplied = supplied_uuid
    if key_prefix and normalized_supplied.startswith(key_prefix):
        normalized_supplied = normalized_supplied[len(key_prefix):]
    normalized_supplied = normalized_supplied.replace("-", "")
    if (
        isinstance(matched_prefix_len, int)
        and matched_prefix_len < len(normalized_supplied)
    ):
        _corrected_node = (nodes_by_id or {}).get(resolved) or {}
        record_handle_correction(
            supplied=supplied_uuid,
            resolved_uuid=resolved,
            name=str(
                _corrected_node.get("name") or _corrected_node.get("nm") or ""
            ).strip(),
            short=_short_handle_prefix(resolved),
        )


# @beacon[
#   id=note-sessions@resolve_uuid_like_node_handle,
#   role=resolve_uuid_like_node_handle(supplied_uuid: str, nodes_by_id),
#   slice_labels=ra-workflowy-cache,nexus-path-resolution-logic,handle-resolution,
#   kind=ast,
#   comment=LAYER-1 UUID PRIMITIVE -- the single confluence point for ALL UUID-like node-handle resolution. Folds the EXACT-hit check and the shared prefix kernel (_resolve_uuid_with_prefix_fallback) into ONE pure function used by beacon_get_code_snippet / workflowy_scry / add_to_anchor / update_note_session / root_uuid GLIMPSE / the tag path. HYBRID CACHE LOAD (Commit 1.5, per Opus+GPT-5.5+Dan): nodes_by_id is OPTIONAL. If a caller already holds the cache map (because it needs it AFTER resolution -- ancestor walk, node classification, subtree projection), it PASSES the map and there is NO double read. If a caller only needs resolution (the tag path), it passes client= and nodes_by_id=None, and the primitive self-loads via the shared load_nodes_by_id_from_cache helper. EITHER WAY the primitive RETURNS the nodes_by_id it used, so a self-loading caller can reuse the exact same map downstream. Exactly one of {nodes_by_id, client} must be provided. Still does NOT render error strings (callers keep their own miss-policy: beacon SURFACES ambiguity as a loud did-you-mean carrying the candidates [ap:G5C9BX]; anchors SURFACE _anchor_uuid_cache_miss_error; scry SURFACES on ambiguous, FALLS THROUGH on no-match). Tri-state return + nodes_by_id: {success:True, resolved_uuid, input_kind:'exact_uuid'|'uuid_prefix', nodes_by_id} on hit; {success:False, candidates, matched_prefix_len, truncated, input_kind:None, nodes_by_id} on ambiguous; {success:False, input_kind:None, nodes_by_id} on unresolved. key_prefix passes to the kernel (slice-group 'grp-' parity); the slice-group resolver stays OUT of this wrapper by design (matches the config map, not the nodes cache). BRACKETED-UUID LENIENCY (Dan, 2026): the candidate passes through unwrap_bracketed_uuid_handle FIRST -- an AP-ID-style bracket wrapper around a pure-hex >=8-char body ('[a2e552e3]' / '[full-uuid]') is stripped ONCE here so EVERY funnel surface inherits the leniency with no per-site branching; '[ap:CORE]' and bracketed non-hex cores are never unwrapped and stay AP-leg territory. HANDLE-CORRECTION ECHO (23db916f): on a kernel UNIQUE hit the wrapper compares the kernel's matched_prefix_len against the normalized (key-prefix-stripped, hyphen-stripped, bracket-unwrapped) supplied length and records ONE correction via handle_corrections.record_handle_correction IFF the handle was SHAVED (matched_prefix_len < supplied length) -- an exact hit, an AP-ID and a clean prefix that matched at its own full length stay silent; _mcp_operation_result_finalizer drains the record into the one 'resolved: <short> <name> (corrected from <supplied>)' echo line / resolved_corrections key. The return SHAPE is unchanged (still pure tri-state + nodes_by_id); the echo state is side-band. ARCHIVE READS TWO-PHASE (universe param, U1; rev 2 ruling [ap:WNV4ZW]): live first -- the EXACT hit runs over the LIVE partition only and the kernel over the LIVE partition -- and the archive phase (the kernel over the ARCHIVE partition, or the fallback gate when the map carries no partition) runs only after a TOTAL live miss; universe='live'/'archive' restrict to one phase, and an archive record's key is never a live exact hit. The EXACT archived full UUID beats a SHAVED live match in EVERY mode (E2/Axiom 2; the side-effect-free is_exact_archived_id is asked at the shave, the beacon family excepted — Axiom 12), so a read serves the archive and a write stays unresolved for its site's archive-aware refusal; the re-run request stays the gate's job, in the archive phase only. Callers tell an archive answer by is_archive_record(nodes_by_id[resolved]) -- the return shape is unchanged.,
# ]
def resolve_uuid_like_node_handle(
    supplied_uuid: str,
    nodes_by_id: "dict[str, dict[str, Any]] | None" = None,
    *,
    client: Any = None,
    max_candidates: int = 25,
    min_prefix_len: int = 8,
    key_prefix: str = "",
    universe: "str" = "auto",
) -> dict[str, Any]:
    """Resolve a UUID-like handle; the Layer-1 resolution confluence point.

    PURE resolution logic (exact-hit + shared prefix kernel); no API call, no
    disk, no mutation, no error rendering. The caller owns the miss-POLICY.

    Cache map -- HYBRID (exactly one of these two forms):
      * PASS ``nodes_by_id``  -- the caller already holds the map (it needs it
        after resolution too), so no cache is loaded here and there is no
        double read. This is the form the 5 reuse-callers use.
      * PASS ``client`` (with ``nodes_by_id=None``) -- the caller only needs
        resolution, so the primitive self-loads via
        :func:`load_nodes_by_id_from_cache`.
        This is the form the resolve-only tag path uses.
    Either way the returned dict includes ``nodes_by_id`` (the exact map used),
    so a self-loading caller can reuse it downstream with no second read.
    It is an error to pass NEITHER (or BOTH) -- ``ValueError``.

    Decision order:
      0. BRACKET UNWRAP -- an AP-ID-style ``[...]`` wrapper around a pure-hex
         body of >= 8 normalized chars is removed FIRST
         (:func:`unwrap_bracketed_uuid_handle`), so ``'[a2e552e3]'`` is
         treated as the UUID prefix ``a2e552e3`` and ``'[<full-uuid>]'`` as
         that exact UUID. ``[ap:CORE]`` and bracketed non-hex/short cores are
         never unwrapped (AP-ID domain -- untouched here by design).
      1. EXACT hit -- ``supplied_uuid`` is a key of ``nodes_by_id`` verbatim
         (``input_kind='exact_uuid'``). Checked BEFORE prefix backtracking, so
         a full id sharing a first segment with a sibling is never re-read as
         ambiguous.
      2. Otherwise delegate to :func:`_resolve_uuid_with_prefix_fallback`
         (the shared kernel): unique -> ``uuid_prefix``; multi -> candidates;
         none -> unresolved.

    Return shape (tri-state; every branch also carries ``nodes_by_id``):
      * hit:        ``{"success": True,  "resolved_uuid": str,
                       "input_kind": "exact_uuid"|"uuid_prefix", "nodes_by_id"}``
      * ambiguous:  ``{"success": False, "candidates": [...],
                       "matched_prefix_len": int, "truncated": int,
                       "input_kind": None, "nodes_by_id"}``
      * unresolved: ``{"success": False, "input_kind": None, "nodes_by_id"}``

    ``key_prefix`` threads to the kernel for the slice-group ``'grp-'`` case;
    the exact-hit check honors it too. (The slice-group id resolver does NOT
    use this wrapper -- it matches the config map, not the nodes cache.)
    """
    if nodes_by_id is None and client is None:
        raise ValueError(
            "resolve_uuid_like_node_handle: provide either nodes_by_id (the "
            "caller-owned map) or client (to self-load the cache)."
        )
    if nodes_by_id is not None and client is not None:
        raise ValueError(
            "resolve_uuid_like_node_handle: pass nodes_by_id OR client, not both "
            "(ambiguous which map to resolve against)."
        )
    if nodes_by_id is None:
        nodes_by_id = load_nodes_by_id_from_cache(client)

    # BRACKETED-UUID LENIENCY (Dan, 2026): strip an AP-ID-style bracket
    # wrapper around a pure-hex UUID / first-segment prefix ONCE, here at the
    # Layer-1 confluence point, BEFORE both the exact-hit check and the prefix
    # kernel -- so every surface (anchor dock verbs, scry, glimpse roots, the
    # tag path, render_symbols, grace-resolve) inherits the leniency with no
    # per-site branching. The grammar is hex-only with a >=8 normalized-char
    # floor, so '[ap:CORE]' and bracketed non-hex/short AP cores are NEVER
    # unwrapped and remain AP-leg territory; a pure-hex bracketed core that
    # matches no UUID simply stays unresolved on this leg and falls through to
    # the AP leg in resolve_uuid_or_anchor_point_handle, exactly per the
    # documented precedence (UUID first; ambiguous STOPS; only fully-unresolved
    # falls through). Pure pass-through for every other input shape.
    supplied_uuid = unwrap_bracketed_uuid_handle(supplied_uuid)

    # The live/archive partition, computed ONCE per call from the record
    # marker -- never from the operation context (E39).  Empty when the map
    # is live-only (the common case), which keeps the kernel call
    # byte-identical to before archives existed.
    archive_keys = _archive_keys_of(nodes_by_id)

    # 2. EXACT hit over the LIVE partition -- position unchanged (before any
    # prefix work).  Rev 2 §4.4.2 steps 2(a)/3: an archive record's key is
    # NEVER a live exact hit -- it answers only in the archive phase below
    # (universe 'auto'), after every live leg of the caller missed.  A live
    # exact hit is returned unchanged; _maybe_record_archive_served is a
    # no-op for it (live records carry no provenance).
    if (
        universe != "archive"
        and supplied_uuid
        and nodes_by_id
        and supplied_uuid in nodes_by_id
        and supplied_uuid not in archive_keys
    ):
        _maybe_record_archive_served(supplied_uuid, supplied_uuid, nodes_by_id.get(supplied_uuid))
        return {
            "success": True,
            "resolved_uuid": supplied_uuid,
            "input_kind": "exact_uuid",
            "nodes_by_id": nodes_by_id,
        }

    # 3. The LIVE phase (unless the caller asked for the archive universe):
    # the ONE kernel over the live partition only.
    fb: "dict[str, Any] | None" = None
    if universe != "archive":
        fb = _resolve_uuid_with_prefix_fallback(
            supplied_uuid,
            nodes_by_id,
            max_candidates=max_candidates,
            min_prefix_len=min_prefix_len,
            key_prefix=key_prefix,
            key_filter=(lambda nid, _a=archive_keys: nid not in _a)
            if archive_keys
            else None,
        )
        resolved = fb.get("resolved_uuid")
        if resolved:
            # HANDLE-CORRECTION ECHO (23db916f): a UNIQUE kernel hit on a
            # handle that was SHAVED (the matched prefix is shorter than the
            # normalized supplied string) is a silent UUID correction.
            matched_prefix_len = fb.get("matched_prefix_len")
            normalized_supplied = supplied_uuid
            if key_prefix and normalized_supplied.startswith(key_prefix):
                normalized_supplied = normalized_supplied[len(key_prefix):]
            normalized_supplied = normalized_supplied.replace("-", "")
            shaved = (
                isinstance(matched_prefix_len, int)
                and matched_prefix_len < len(normalized_supplied)
            )
            if shaved:
                # E2 / Axiom 2 (rev 2 §4.4.3): an exact visible archived full
                # UUID beats a SHAVED live match -- discard the shaved hit
                # (no target, no correction echo, no did-you-mean) in EVERY
                # mode: a read serves the archive after its total live miss,
                # and a write/parent/export/sink/purge context stays
                # unresolved so the site's archive-aware miss refuses it.
                # The side-effect-free test answers from the map's archive
                # partition when the map carries one, else from the store;
                # the re-run request stays the GATE's job, in the archive
                # phase only.  The discard leaves the live phase UNRESOLVED
                # -- the primitive continues (universe 'auto' falls through
                # to the archive phase below; universe 'live' returns
                # unresolved there).
                from ..archive_context import is_exact_archived_id

                if is_exact_archived_id(supplied_uuid, nodes_by_id):
                    resolved = None
            if resolved:
                _record_shave_correction_if_shaved(
                    supplied_uuid,
                    resolved,
                    matched_prefix_len,
                    key_prefix,
                    nodes_by_id,
                )
                return {
                    "success": True,
                    "resolved_uuid": resolved,
                    "input_kind": "uuid_prefix",
                    "nodes_by_id": nodes_by_id,
                }
        if fb.get("candidates"):
            return {
                "success": False,
                "input_kind": None,
                "candidates": fb["candidates"],
                "matched_prefix_len": fb.get("matched_prefix_len"),
                "truncated": fb.get("truncated", 0),
                "nodes_by_id": nodes_by_id,
            }

    # 4. A live-restricted resolution that missed is simply unresolved.
    if universe == "live":
        return {"success": False, "input_kind": None, "nodes_by_id": nodes_by_id}

    # 5. The ARCHIVE phase (§4.4.2) -- reached on a total live miss (or an
    # explicit archive universe): the ONE kernel over the archive partition.
    if archive_keys:
        fb_archive = _resolve_uuid_with_prefix_fallback(
            supplied_uuid,
            nodes_by_id,
            max_candidates=max_candidates,
            min_prefix_len=min_prefix_len,
            key_prefix=key_prefix,
            key_filter=archive_keys.__contains__,
        )
        resolved_archive = fb_archive.get("resolved_uuid")
        if resolved_archive:
            _maybe_record_archive_served(
                supplied_uuid, resolved_archive, nodes_by_id.get(resolved_archive)
            )
            _record_shave_correction_if_shaved(
                supplied_uuid,
                resolved_archive,
                fb_archive.get("matched_prefix_len"),
                key_prefix,
                nodes_by_id,
            )
            return {
                "success": True,
                "resolved_uuid": resolved_archive,
                "input_kind": "uuid_prefix",
                "nodes_by_id": nodes_by_id,
            }
        if fb_archive.get("candidates"):
            return {
                "success": False,
                "input_kind": None,
                "candidates": fb_archive["candidates"],
                "matched_prefix_len": fb_archive.get("matched_prefix_len"),
                "truncated": fb_archive.get("truncated", 0),
                "nodes_by_id": nodes_by_id,
            }
    else:
        # No archive partition in this map: the gate asks the store (§4.4.3)
        # -- inert unless the operation mode is fallback.
        from ..archive_context import archive_fallback_gate

        archive_fallback_gate(supplied_uuid, "uuid")

    return {"success": False, "input_kind": None, "nodes_by_id": nodes_by_id}


def uuid_resolution_was_shave(supplied: str, outcome: Any) -> bool:
    """True iff a resolution OUTCOME adopted a SHAVED (corrected) UUID match.

    The ONE shared classification fact (Archive Reads Chain-1, W3/F4): a
    shave is told from the resolution outcome, never from inequality between
    the supplied string and the resolved UUID (an AP-ID match and a UUID
    live in different domains, so the strings never compare equal).  A shave
    exists only when the outcome is a UUID-via-``uuid_prefix`` hit whose
    normalized supplied string is NOT a prefix of the resolved id — the
    kernel shortened the input before it matched.  An exact hit
    (``input_kind='exact_uuid'``), a CLEAN prefix (matched at its own full
    length: the normalized supplied IS a prefix of the resolved id) and an
    AP-ID match (``resolved_via='anchor_point'``) are never shaves.
    Pure; no I/O.
    """
    if not isinstance(outcome, Mapping) or not outcome.get("resolved_uuid"):
        return False
    if outcome.get("input_kind") != "uuid_prefix":
        return False
    via = outcome.get("resolved_via")
    if via is not None and via != "uuid":
        return False
    normalized = str(
        unwrap_bracketed_uuid_handle(supplied if isinstance(supplied, str) else str(supplied or ""))
    ).replace("-", "")
    if not normalized:
        return False
    resolved = str(outcome["resolved_uuid"]).replace("-", "")
    return not resolved.startswith(normalized)


# @beacon[
#   id=note-sessions@_lstrip_leading_ws_and_emoji,
#   slice_labels=nexus-path-resolution-logic,
#   kind=ast,
#   comment=Left-strip a leading run of whitespace and pure-emoji/symbol CHARACTERS from a node name, so a leading decoration (a lightning bolt, a bullet emoji, etc.) never blocks a leading-anchored match. Character-level (NOT whitespace-token based) on purpose: an AP-ID handle like '[ap:K7M2QF]' can sit flush against a leading emoji with no space (e.g. '\U0001f3f7\ufe0f[ap:...]'), so a token-splitter would miss it. Every component decision is delegated to the ONE shared _emoji_component_end scanner (the v1 'predicate lives in three places' ARCH NOTE is RETIRED: here, _split_leading_name_emoji_run, and the _strip_trailing_tags_and_emoji token predicate all consume that single authority).,
# ]
def _lstrip_leading_ws_and_emoji(text: str) -> str:
    """Return ``text`` with a leading run of whitespace + pure emoji/symbol
    characters removed.

    Used by :func:`resolve_uuid_from_anchor_point` so that a node name whose
    real content is preceded by decoration -- whitespace and/or a contiguous
    run of emoji (e.g. a leading \u26a1 or \U0001f3f7\ufe0f) -- still matches a
    LEADING ``[ap:XXXXXX]`` handle. Emoji/variation-selectors/ZWJ/the trident,
    Symbol-Other/Symbol-modifier/combining-mark categories, keycap sequences,
    and the targeted VS16-fallback bases are treated as strippable decoration
    (via the shared :func:`_emoji_component_end` scanner); the FIRST ordinary
    character (letter, digit, ``[``, etc.) ends the strip.

    Character-level by design (not whitespace-token based): the handle may sit
    flush against a leading emoji with no intervening space, which a token
    splitter would fail to expose.
    """
    s = text or ""
    i = 0
    n = len(s)
    while i < n:
        if s[i].isspace():
            i += 1
            continue
        end = _emoji_component_end(s, i)
        if end is None:
            break
        i = end
    return s[i:]


# Regex for the leading AP-ID handle: '[ap:CORE]' where CORE is a run of base36
# characters (letters + digits). Matched ONLY at the leading edge (after any
# whitespace/emoji left-strip). Case-insensitive; the core is uppercased for
# comparison so any input case matches a stored uppercase handle.
#
# LENGTH: VARIABLE, not fixed-6. Mechanical Convention 1's prose describes a
# canonical 6-char base36 hash, but the live vault also carries longer MNEMONIC
# cores (e.g. [ap:APRSLV3] (7), [ap:APCHILD] (7), [ap:APFAMILY2] (9)). Hard-
# coding {6} would fail to resolve exactly those nodes. So the core is
# {3,} (three-or-more base36 chars): still a strict, WHOLE-core exact match
# (no prefix/fuzzy fallback), just width-agnostic. The >=3 floor keeps a bare
# '[ap:x]' typo from matching while comfortably admitting every real handle.
_AP_ID_LEADING_RE = re.compile(r"^\[ap:([A-Za-z0-9]{3,})\]")
# Case-INSENSITIVE twin of _AP_ID_LEADING_RE, used by the protected-name guard
# and by server.py's _anchor_leading_ap_core (anchor.point.assign_id's
# existing-handle check). The guard must be maximally inclusive about what
# counts as an AP handle -- a false NEGATIVE would silently wipe a citation
# handle on rename, so '[AP:...]' / '[Ap:...]' spellings count too. SINGLE
# HOME (moved out of server.py): the guard, the assignment check, and the
# leading-AP splitter below all share this one grammar.
_ANCHOR_AP_ID_LEADING_RE = re.compile(r"^\[ap:([A-Za-z0-9]{3,})\]", re.IGNORECASE)
# Regex to normalize a SUPPLIED ap-id argument into its bare core, accepting
# lenient forms: '[ap:APRSLV3]', 'ap:APRSLV3', or bare 'APRSLV3' (optionally
# bracketed). Anchored whole-string; case-insensitive; variable-length core.
_AP_ID_INPUT_RE = re.compile(r"^\[?(?:ap:)?([A-Za-z0-9]{3,})\]?$", re.IGNORECASE)
# Regex for the FILENAME-side AP-ID convention used by add_to_anchor's note_file
# ingestion (_node_payload_from_note_file): '[ap_CORE]' at the LEADING edge of a
# file STEM, because ':' is illegal in Windows filenames (so the canonical
# '[ap:CORE]' cannot be typed into a filename). Case-insensitive ('AP' or 'ap'
# accepted filename-side); CORE is {3,} alphanumerics (6 recommended), mirroring
# _AP_ID_LEADING_RE's floor so anything transformable is resolvable. The trailing
# (?=\s|$) lookahead requires the handle to be followed by a space or end-of-stem
# WITHOUT consuming the space (so the emitted name keeps it). A matching stem is
# canonicalized to '[ap:CORE]' -- lowercase 'ap' is REQUIRED because
# _AP_ID_LEADING_RE above is case-SENSITIVE on the literal 'ap:' prefix -- with
# the core UPPERCASED (canonical form; resolution uppercases for comparison
# anyway). Defined HERE, adjacent to the other AP-ID syntax, so handle grammar
# lives in one physical location and cannot drift. A non-matching stem is NOT an
# error -- it is just a filename (silent pass-through).
_AP_ID_FILENAME_RE = re.compile(r"^\[ap_([A-Za-z0-9]{3,})\](?=\s|$)", re.IGNORECASE)

# The fixed, single-source-of-truth domain order for the Layer-3 boundary
# resolver (resolve_node_handle). After the caller's `prefer` domain runs
# first, the remaining ALLOWED domains are tried in THIS order. AP-ID sits
# SECOND (after uuid, before symbol) by design: its [ap: shape is an
# unambiguous discriminator, so it is a first-class handle domain, not an
# afterthought bolted on last. Changing this tuple changes the fall-through
# order everywhere at once (that is the point -- no per-caller ordering).
RESOLUTION_DOMAIN_ORDER = ("uuid", "anchor_point", "symbol")


# @beacon[
#   id=note-sessions@_normalize_ap_id_input,
#   slice_labels=nexus-path-resolution-logic,handle-resolution,
#   kind=ast,
#   comment=Normalize a caller-supplied AP-ID argument into its bare uppercase base36 core, accepting lenient forms ('[ap:APRSLV3]', 'ap:APRSLV3', bare 'APRSLV3', with/without brackets, any case). Core length is VARIABLE (>=3 base36 chars): the live vault carries mnemonic cores like APRSLV3/APCHILD/APFAMILY2 alongside the doc's canonical 6-char hash, so a fixed {6} would fail to resolve them. Returns None for anything that is not a valid base36 core after stripping the optional [ap:]/[ ]/ap: wrappers -- this is INPUT normalization only (no fuzzy matching), keeping the resolver a strict 100% WHOLE-core exact match.,
# ]
def _normalize_ap_id_input(supplied: str) -> str | None:
    """Normalize a supplied AP-ID handle to its bare UPPERCASE base36 core.

    Accepts (leniently) ``[ap:APRSLV3]``, ``ap:APRSLV3``, ``[APRSLV3]``, or bare
    ``APRSLV3`` in any case. Returns the uppercase core (e.g. ``"APRSLV3"``) or
    ``None`` when the input is not a valid base36 core after stripping the
    optional wrappers. The core length is VARIABLE (>=3 chars): the live vault
    mixes mnemonic cores (``APRSLV3``, ``APCHILD``, ``APFAMILY2``) with the
    doc's canonical 6-char hash, so a fixed width would reject real handles.

    This is pure INPUT normalization -- it does not match against the cache and
    performs no fuzzy/prefix logic, preserving the strict exact-WHOLE-core
    match contract of :func:`resolve_uuid_from_anchor_point`.
    """
    m = _AP_ID_INPUT_RE.match((supplied or "").strip())
    if not m:
        return None
    return m.group(1).upper()


# ---------------------------------------------------------------------------
# PROTECTED-NAME POLICY (Dan, 2026): a free-form rename may replace ONLY the
# ordinary title text of a node NAME. The two protected regions -- the leading
# [ap:CORE] anchor-point handle and the trailing #tag region -- are preserved
# automatically, and attempting to mutate them through a rename is a LOUD
# error. Dedicated verbs own those regions: tag.add / tag.remove / tag.rename
# / tag.batch for tags; anchor.point.assign_id for AP-ID assignment (there is
# deliberately no AP-ID remove/rename verb -- handle stability).
# ---------------------------------------------------------------------------


# @beacon[
#   id=auto-beacon@ProtectedNameViolation-4u99,
#   role=ProtectedNameViolation,
#   slice_labels=node-ops,
#   kind=ast,
# ]
class ProtectedNameViolation(RuntimeError):
    """Family-neutral protected-name policy violation.

    Carries ``code`` / ``message`` / ``extra`` so each consolidated family
    boundary (node, anchor) can translate it into its declared
    ``make_error`` envelope; legacy tools simply propagate the loud message.
    Raised ONLY by :func:`_compose_protected_name`.
    """

    def __init__(self, code: str, message: str, extra: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra


# @beacon[
#   id=auto-beacon@_split_leading_ap_handle-fnpn,
#   role=_split_leading_ap_handle,
#   slice_labels=node-ops,
#   kind=ast,
# ]
def _split_leading_ap_handle(name: str) -> dict[str, Any]:
    """Split a node NAME's leading edge into decoration / AP token / title.

    Returns ``{"decoration", "token", "core", "title"}`` where ``decoration``
    is the leading whitespace/emoji run peeled by
    :func:`_lstrip_leading_ws_and_emoji`, ``token`` is the exact stored
    ``[ap:...]`` substring ("" when absent), ``core`` is the UPPERCASE base36
    core (None when absent), and ``title`` is the ordinary name content after
    the handle (left-trimmed). Uses the ONE shared AP grammar
    (``_ANCHOR_AP_ID_LEADING_RE``) -- the same detector
    ``anchor.point.assign_id`` uses for its existing-handle check, so 'does
    this name carry an AP-ID' can never drift between guard and assignment.

    CRITICAL (post-audit fix): the leading decoration strip is PROVISIONAL --
    it only peeks whether an AP handle follows. When NO handle matches, the
    input is returned as the title UNTOUCHED (``decoration == ""``), so a
    leading emoji that is ordinary title content (e.g. '⚡ Topic' or a
    freshly renamed '🚀 New') is never silently eaten by a rename, a tag
    transform, or an AP-ID assignment.
    """
    raw = str(name or "")
    stripped = _lstrip_leading_ws_and_emoji(raw)
    match = _ANCHOR_AP_ID_LEADING_RE.match(stripped)
    if not match:
        return {"decoration": "", "token": "", "core": None, "title": raw}
    decoration = raw[: len(raw) - len(stripped)]
    return {
        "decoration": decoration,
        "token": match.group(0),
        "core": match.group(1).upper(),
        "title": stripped[match.end():].lstrip(),
    }


# @beacon[
#   id=auto-beacon@_split_leading_name_emoji_run-doav,
#   role=_split_leading_name_emoji_run,
#   slice_labels=node-ops,
#   kind=ast,
# ]
def _split_leading_name_emoji_run(title: str) -> tuple[str, str]:
    """Split ONLY the leading emoji run of an ordinary name section.

    Returns ``(emoji_run, remainder)``. The scan delegates every component
    decision to the ONE shared :func:`_emoji_component_end` scanner (broad
    Unicode symbol/emoji components, ZWJ/variation selectors, the trident,
    keycap sequences, and the targeted VS16-fallback bases accepted only with
    an immediately-following U+FE0F). Whitespace may separate multiple
    leading emoji glyphs and is absorbed into the run. The FIRST ordinary
    character ends the run; every emoji later in ``remainder`` is ordinary
    title content and is never touched by the node emoji verbs.

    If no emoji is found before the first ordinary character, returns
    ``("", title)`` byte-for-byte -- provisional leading whitespace is not
    silently eaten.
    """
    raw = str(title or "")
    i = 0
    n = len(raw)
    saw_emoji = False
    while i < n:
        if raw[i].isspace():
            i += 1
            continue
        end = _emoji_component_end(raw, i)
        if end is None:
            break
        saw_emoji = True
        i = end

    if not saw_emoji:
        return "", raw
    return raw[:i], raw[i:].lstrip()


@dataclass(frozen=True)
# @beacon[
#   id=auto-beacon@LeadingEmojiMutation-g0iv,
#   role=LeadingEmojiMutation,
#   slice_labels=node-ops,
#   kind=ast,
# ]
class LeadingEmojiMutation:
    """The ONE typed narrow emoji channel into :func:`_compose_protected_name`.

    ``mode`` is the closed three-mode vocabulary of the node emoji verbs:
    ``"replace"`` (node.update_emoji -- substitute or remove the leading
    emoji run; a blank emoji removes it), ``"prepend"`` (node.prepend_emoji
    -- add BEFORE the existing run), and ``"append"`` (node.append_emoji --
    add AFTER the existing run, still left of the title). ``emoji`` is the
    caller-supplied run, validated later by the pure policy helpers. A typed
    carrier (rather than three parallel string channels) makes the mutual
    exclusivity of the modes structural.
    """

    mode: Literal["replace", "prepend", "append"]
    emoji: str

    def __post_init__(self) -> None:
        if self.mode not in ("replace", "prepend", "append"):
            raise ValueError(
                "LeadingEmojiMutation: mode must be 'replace', 'prepend', "
                f"or 'append', got {self.mode!r}."
            )


# @beacon[
#   id=auto-beacon@_normalize_supplied_emoji_run-73xf,
#   role=_normalize_supplied_emoji_run,
#   slice_labels=node-ops,
#   kind=ast,
# ]
def _normalize_supplied_emoji_run(
    supplied: str, *, operation: str, allow_blank: bool
) -> str:
    """Validate + canonicalize the caller-supplied run of a node emoji verb.

    Returns the canonical run (whitespace between separately supplied glyphs
    collapsed to single spaces, every codepoint within a glyph/ZWJ sequence
    preserved) or ``""`` when the input is blank and ``allow_blank`` permits
    it. Raises :class:`ProtectedNameViolation` (``invalid_emoji_value``) for
    a forbidden blank or any ordinary-text content. This is the ONE shared
    validator behind update_emoji (blank allowed = remove) and the
    prepend/append insertion policy (blank loudly rejected).
    """
    requested_raw = str(supplied or "")
    requested_stripped = requested_raw.strip()
    if not requested_stripped:
        if allow_blank:
            return ""
        raise ProtectedNameViolation(
            "invalid_emoji_value",
            f"{operation} requires a non-blank emoji-only string (one or more "
            "emoji glyphs/sequences). Blank is not an add -- to remove the "
            "leading emoji run use node.update_emoji with a blank emoji.",
            extra={"supplied_emoji": requested_raw},
        )
    requested_run, requested_remainder = _split_leading_name_emoji_run(
        requested_stripped
    )
    if not requested_run or requested_remainder.strip():
        message = (
            f"{operation} accepts only an emoji-only string (one or more "
            "leading emoji glyphs/sequences)"
        )
        if allow_blank:
            message += " or a blank string to remove the leading emoji run"
        message += ". Ordinary text belongs in node.edit(name=...)."
        raise ProtectedNameViolation(
            "invalid_emoji_value",
            message,
            extra={"supplied_emoji": requested_raw},
        )
    # Canonicalize whitespace BETWEEN separately supplied emoji glyphs to one
    # space while preserving every codepoint within a glyph/ZWJ run.
    return " ".join(requested_stripped.split())


# @beacon[
#   id=note-sessions@_replace_leading_name_emojis,
#   slice_labels=nexus-core-v1,node-ops,
#   kind=ast,
#   comment=THE ONE pure leading-name-emoji update policy behind node.update_emoji. Validates via the ONE shared _normalize_supplied_emoji_run (blank = remove here, loudly rejected by the prepend/append sibling policy; multiple glyphs/ZWJ/keycaps/VS16-fallback bases allowed; ordinary text rejected with invalid_emoji_value), then replaces ONLY the leading emoji run of the ordinary name section. AP-ID splitting happens outside this helper, so legacy decoration before an AP token is untouched; middle/right emojis remain in the remainder; output uses one separating space. Pure; no I/O.,
# ]
def _replace_leading_name_emojis(title: str, supplied: str) -> tuple[str, str]:
    """Return ``(new_title, normalized_emoji_run)`` for node.update_emoji."""
    normalized = _normalize_supplied_emoji_run(
        supplied, operation="node.update_emoji", allow_blank=True
    )

    _old_run, remainder = _split_leading_name_emoji_run(title)
    if not normalized:
        return remainder, ""
    if not remainder:
        return normalized, normalized
    return f"{normalized} {remainder}", normalized


# @beacon[
#   id=note-sessions@_insert_leading_name_emojis,
#   slice_labels=nexus-core-v1,node-ops,
#   kind=ast,
#   comment=THE ONE pure leading-name-emoji insertion policy behind node.prepend_emoji and node.append_emoji. Validates via the shared _normalize_supplied_emoji_run (blank LOUDLY rejected -- removal belongs to node.update_emoji), then inserts the supplied run BEFORE (prepend) or AFTER (append) the existing leading emoji run of the ordinary name section, always left of the title; existing leading emojis are preserved, middle/right emojis are ordinary remainder content never touched, and with no existing run the two positions coincide. Output joins regions with one canonical space. Returns (new_title, resulting full run, added run). Pure; no I/O.,
# ]
def _insert_leading_name_emojis(
    title: str, supplied: str, *, position: Literal["prepend", "append"]
) -> tuple[str, str, str]:
    """Return ``(new_title, resulting_run, added_run)`` for the insert verbs.

    ``position="prepend"`` places the supplied run BEFORE any existing
    leading emoji run (the new emoji lands at the very left of the ordinary
    name section); ``"append"`` places it AFTER the existing run, still left
    of the title. With no existing run the two positions are equivalent.
    """
    if position not in ("prepend", "append"):
        raise ValueError(
            "_insert_leading_name_emojis: position must be 'prepend' or "
            f"'append', got {position!r}."
        )
    added = _normalize_supplied_emoji_run(
        supplied, operation=f"node.{position}_emoji", allow_blank=False
    )

    old_run, remainder = _split_leading_name_emoji_run(title)
    old_run = old_run.rstrip()
    if position == "prepend":
        combined = " ".join(p for p in (added, old_run) if p)
    else:
        combined = " ".join(p for p in (old_run, added) if p)
    new_title = " ".join(p for p in (combined, remainder) if p)
    return new_title, combined, added


# @beacon[
#   id=note-sessions@_compose_protected_name,
#   slice_labels=nexus--tags,nexus-core-v1,node-ops,
#   kind=ast,
#   comment=THE ONE protected-name policy for every free-form rename surface (node.edit / anchor.dock.update / legacy update_anchor) and every dedicated protected-region mutation. Composes final NAME = protected leading prefix + ordinary title + trailing #tags, parsing BOTH names only via the canonical emoji/trident-aware _resolve_split_name_and_tags and the ONE leading-AP grammar (_split_leading_ap_handle). Rules: supplied trailing #tags -> ProtectedNameViolation(tags_in_name_rejected), even when identical to current; a supplied leading [ap:] absent-from or different-than current -> ProtectedNameViolation(ap_id_mutation_rejected); an IDENTICAL existing AP-ID may be repeated and is emitted exactly once in stored spelling; omitted AP-ID/tags auto-preserve. LEADING EMOJI RUN (Z8Q0PF+LITF2F): a free-form rename also preserves the ordinary title's existing leading emoji run -- you need not pass an emoji -- unless the supplied title begins with its own run (explicit wins); replace_leading_emoji=True hands the run to the supplied title wholesale (its run replaces the existing one, its absence clears it; the byte-verbatim fast path does not bypass the preservation). Validation order is deterministic: tags first, then AP-ID. Narrow internal channels only (never a generic bypass): tag_transform rewrites Dock locality; assign_ap_core adds a reserved AP core; remove_ap_id removes only the leading AP token; leading_emoji_mutation carries the typed replace/prepend/append request of the node emoji verbs (update_emoji / prepend_emoji / append_emoji) against only the leading emoji run of the ordinary name section after any AP. A mid-title [ap:X] or middle/right emoji is ordinary title content. Pure; no I/O.,
# ]
def _compose_protected_name(
    *,
    current_semantic_name: str,
    requested_name: str | None = None,
    tag_transform: Callable[[list[str]], list[str]] | None = None,
    assign_ap_core: str | None = None,
    remove_ap_id: bool = False,
    leading_emoji_mutation: LeadingEmojiMutation | None = None,
    replace_leading_emoji: bool = False,
) -> dict[str, Any]:
    """Compose the final NAME for a protected-region-aware rename.

    ``current_semantic_name`` MUST already be in semantic (GUI-visible) form
    -- decode the raw wire name exactly one non-cascading entity layer via
    ``_semantic_name_for_tag_merge`` before calling, or the recomposed name
    double-encodes on write. ``requested_name`` is the caller's free-form
    title (public rename); ``tag_transform``, ``assign_ap_core``,
    ``remove_ap_id``, and ``leading_emoji_mutation`` are narrow dedicated-
    mutation channels and are never exposed as free-form name controls.

    ``replace_leading_emoji`` shapes ONLY free-form renames (it is inert
    without ``requested_name``): false (default) preserves the current
    ordinary title's leading emoji run -- the caller need not pass an emoji
    -- unless the supplied title begins with its own run (explicit wins);
    true hands the run to the supplied title wholesale (its run replaces
    the existing one; its absence clears the run).

    Returns ``{"name", "title", "tags", "ap_id", "emoji", "added_emoji"}``
    (the emoji keys are ``None`` unless a leading-emoji mutation ran).
    """
    if leading_emoji_mutation is not None and (
        requested_name is not None
        or tag_transform is not None
        or assign_ap_core is not None
        or remove_ap_id
    ):
        raise ValueError(
            "_compose_protected_name: leading_emoji_mutation is the dedicated "
            "node emoji-verb channel (update_emoji / prepend_emoji / "
            "append_emoji) and never combines with a free-form rename or "
            "another protected-region mutation channel."
        )
    if assign_ap_core is not None and remove_ap_id:
        raise ValueError(
            "_compose_protected_name: assign_ap_core and remove_ap_id are "
            "mutually exclusive dedicated AP-ID channels."
        )
    if (assign_ap_core is not None or remove_ap_id) and requested_name is not None:
        channel = "assign_ap_core" if assign_ap_core is not None else "remove_ap_id"
        verb = "anchor.point.assign_id" if assign_ap_core is not None else "anchor.point.remove_id"
        raise ValueError(
            f"_compose_protected_name: {channel} is the dedicated {verb} "
            "channel and never combines with a free-form requested_name."
        )

    current_base, current_tags = _resolve_split_name_and_tags(current_semantic_name)
    current_ap = _split_leading_ap_handle(current_base)

    # --- Dedicated AP mutation channels (Anchor Point verbs only) ---
    if remove_ap_id:
        if current_ap["core"] is None:
            # Idempotent no-op. Preserve the current semantic name EXACTLY;
            # do not normalize trident/tag presentation on an AP-less node.
            return {
                "name": current_semantic_name,
                "title": current_ap["title"],
                "tags": list(current_tags),
                "ap_id": None,
            }
        final_core = None
        # A decoration run that preceded the AP token belongs to the visible
        # title once the token is removed. Preserve it as a standalone prefix
        # (e.g. '🔱 [ap:X] Title' -> '🔱 Title').
        final_prefix = str(current_ap["decoration"] or "").strip()
        new_title = current_ap["title"]
    elif assign_ap_core is not None:
        if current_ap["core"] is not None:
            raise ProtectedNameViolation(
                "ap_id_mutation_rejected",
                f"Refusing to assign [ap:{assign_ap_core}]: the node already carries "
                f"[ap:{current_ap['core']}]. Existing AP-IDs are never replaced.",
                extra={
                    "current_ap_id": current_ap["core"],
                    "supplied_ap_id": str(assign_ap_core).strip().upper(),
                },
            )
        final_core: str | None = str(assign_ap_core).strip().upper()
        final_prefix = f"[ap:{final_core}]"
        new_title = current_ap["title"]
    else:
        final_core = current_ap["core"]
        final_prefix = (
            f"{current_ap['decoration']}{current_ap['token']}"
            if current_ap["core"] is not None
            else ""
        )
        new_title = current_ap["title"]

    final_emoji: str | None = None
    final_added_emoji: str | None = None
    if leading_emoji_mutation is not None:
        # Operates ONLY on the ordinary name section AFTER any AP token.
        # Legacy decoration before an AP token remains in final_prefix;
        # emojis in the middle/right remain ordinary remainder content.
        original_title = new_title
        if leading_emoji_mutation.mode == "replace":
            new_title, final_emoji = _replace_leading_name_emojis(
                new_title, leading_emoji_mutation.emoji
            )
        else:
            new_title, final_emoji, final_added_emoji = (
                _insert_leading_name_emojis(
                    new_title,
                    leading_emoji_mutation.emoji,
                    position=leading_emoji_mutation.mode,
                )
            )
        if new_title == original_title:
            # True idempotent no-op (reachable in practice only from
            # node.update_emoji): preserve the ENTIRE semantic NAME exactly,
            # including tag spacing/markup and any trailing trident decoration.
            # The node emoji verbs must never normalize unrelated regions when
            # the requested leading emoji run already matches (including blank
            # on a title with no leading emoji).
            return {
                "name": current_semantic_name,
                "title": original_title,
                "tags": list(current_tags),
                "ap_id": (
                    f"[ap:{current_ap['core']}]" if current_ap["core"] else None
                ),
                "emoji": final_emoji,
                "added_emoji": final_added_emoji,
            }

    # --- Free-form requested-name validation (public rename surfaces) ---
    # Deterministic order: TAGS first, then AP-ID.
    if requested_name is not None:
        requested_base, requested_tags = _resolve_split_name_and_tags(requested_name)
        if requested_tags:
            raise ProtectedNameViolation(
                "tags_in_name_rejected",
                "Refusing to edit the node name because the supplied name contains "
                f"trailing tag(s): {' '.join(requested_tags)}. Free-form name edits "
                "may replace only ordinary name text; existing trailing tags are "
                "preserved automatically -- omit all tags from the name and resubmit. "
                "To add, remove, or rename tags, use the dedicated tag verbs: "
                "tag.add / tag.remove / tag.rename / tag.batch (legacy: "
                "workflowy_add_tag / workflowy_remove_tag / workflowy_rename_tag).",
                extra={"supplied_tags": list(requested_tags)},
            )
        requested_ap = _split_leading_ap_handle(requested_base)
        if requested_ap["core"] is not None:
            if current_ap["core"] is None:
                raise ProtectedNameViolation(
                    "ap_id_mutation_rejected",
                    "Refusing to edit the node name because the supplied name carries "
                    f"a leading anchor-point handle ({requested_ap['token']}) that the "
                    "node does not have. Editing a node's name never adds, removes, or "
                    "renames an AP-ID. To assign an AP-ID to a node that lacks one, "
                    "use anchor.point.assign_id (collision-checked); to remove an "
                    "existing AP-ID, use anchor.point.remove_id. Replacement requires "
                    "an explicit remove followed by assign.",
                    extra={
                        "supplied_ap_id": requested_ap["core"],
                        "current_ap_id": None,
                    },
                )
            if requested_ap["core"] != current_ap["core"]:
                raise ProtectedNameViolation(
                    "ap_id_mutation_rejected",
                    "Refusing to edit the node name because the supplied name carries "
                    f"a leading anchor-point handle ({requested_ap['token']}) that "
                    f"differs from the node's existing [ap:{current_ap['core']}]. "
                    "Editing a node's name never adds, removes, or renames an AP-ID; "
                    "the existing AP-ID is preserved automatically -- omit it from "
                    "the name (or repeat it identically) and resubmit. To remove it, "
                    "use anchor.point.remove_id; replacement requires an explicit "
                    "remove followed by anchor.point.assign_id.",
                    extra={
                        "supplied_ap_id": requested_ap["core"],
                        "current_ap_id": current_ap["core"],
                    },
                )
            # Identical existing AP-ID repeated: allowed. The STORED canonical
            # prefix (decoration + exact stored token) is kept and emitted
            # exactly once; the supplied handle's own spelling/decoration is
            # discarded, and the ordinary title after it becomes the new title.
        new_title = requested_ap["title"]

        # Leading-emoji-run policy for free-form renames (Z8Q0PF + LITF2F,
        # ruling C609U1 A2): the current ordinary title's leading emoji run
        # is preserved exactly like the AP-ID and trailing tags -- the caller
        # need not pass an emoji -- UNLESS the supplied title brings its own
        # leading run (explicit wins), or replace_leading_emoji=True hands
        # the run to the supplied title wholesale (its run wins; its absence
        # clears the run). This is the SAME leading run the node emoji verbs
        # own; mid-title and trailing emojis stay ordinary title content.
        current_run, _current_rest = _split_leading_name_emoji_run(
            current_ap["title"]
        )
        current_run = current_run.rstrip()
        requested_run, _requested_rest = _split_leading_name_emoji_run(new_title)
        if not replace_leading_emoji and not requested_run and current_run:
            new_title = " ".join(
                p for p in (current_run, new_title.lstrip()) if p
            )
        # else: the supplied title bytes stand verbatim (explicit wins, the
        # replace flag, or both runs absent).

        # Byte-verbatim fast path: nothing protected anywhere -> the rename
        # writes the caller's exact bytes, precisely as before this policy
        # existed (no whitespace/markup normalization on plain renames). A
        # rename that PRESERVED a current leading emoji run composed a new
        # title, so it falls through to the composed join instead.
        if (
            tag_transform is None
            and not current_tags
            and current_ap["core"] is None
            and requested_ap["core"] is None
            and new_title == requested_ap["title"]
        ):
            return {
                "name": str(requested_name),
                "title": str(requested_name),
                "tags": [],
                "ap_id": None,
            }

    # --- Tags: preserved, or rewritten ONLY by a dedicated transform ---
    final_tags = (
        list(tag_transform(list(current_tags)))
        if tag_transform is not None
        else list(current_tags)
    )

    parts: list[str] = []
    if final_prefix:
        parts.append(final_prefix)
    if new_title:
        parts.append(new_title)
    parts.extend(final_tags)
    final_name = " ".join(parts)

    return {
        "name": final_name,
        "title": new_title,
        "tags": final_tags,
        "ap_id": f"[ap:{final_core}]" if final_core else None,
        "emoji": final_emoji,
        "added_emoji": final_added_emoji,
    }


# @beacon[
#   id=note-sessions@resolve_uuid_from_anchor_point,
#   role=resolve_uuid_from_anchor_point(supplied_ap_id: str, nodes_by_id),
#   slice_labels=ra-workflowy-cache,nexus-path-resolution-logic,handle-resolution,
#   kind=ast,
#   comment=Shared exact whole-core AP resolver queries only that core's ids in the pinned identity directory; private maps retain their own leading-name match. Variable-length case-insensitive input emoji stripping marker-based live-first arbitration UUID sorting caps archive hints and 0/1/N replies are unchanged; no fuzzy or suppression walk.,
# ]
def resolve_uuid_from_anchor_point(
    supplied_ap_id: str,
    nodes_by_id: "dict[str, dict[str, Any]] | None" = None,
    *,
    client: Any = None,
    max_candidates: int = 25,
    universe: str = "auto",
) -> dict[str, Any]:
    """Resolve an AP-ID handle (``[ap:XXXXXX]``) to its Workflowy UUID(s).

    The single shared primitive for anchor-point-handle resolution -- the
    pure-Workflowy analogue of :func:`resolve_uuid_like_node_handle` (UUIDs)
    and the symbol resolver (Cartographer-mapped code). It exists because
    AP-IDs (Mechanical Convention 1) are permanent, human-readable citation
    handles that sit in a plain Workflowy node NAME with no on-disk backing, so
    the symbol resolver correctly returns zero matches for them.

    v1 is DELIBERATELY dead-simple (per Dan): a strict, exact match on the
    WHOLE base36 core (VARIABLE length -- the live vault mixes the doc's
    canonical 6-char hash with mnemonic cores like ``APRSLV3`` / ``APCHILD`` /
    ``APFAMILY2``, so the resolver is width-agnostic, not fixed-6). There is NO
    prefix/fuzzy fallback and NO ancestor/global-suppression walk -- an AP-ID
    is short and unique by design, so a 100% whole-core match is the contract.

    MATCH RULE (leading-only): a node matches iff, after left-stripping leading
    whitespace and any contiguous run of emoji/symbol decoration
    (:func:`_lstrip_leading_ws_and_emoji`), its NAME begins with
    ``[ap:XXXXXX]`` whose variable-length core equals the normalized supplied core
    (case-insensitive). Leading-only is intentional: it avoids matching notes
    that merely *reference* an AP-ID mid-text.

    Pinned maps query only that core's identity posting. Private maps keep
    their own leading-name computation; candidate records still supply the
    marker-based live/archive arbitration and today's formatted names.

    INPUT leniency: ``supplied_ap_id`` may be ``[ap:K7M2QF]``, ``ap:K7M2QF``,
    ``[K7M2QF]``, or bare ``K7M2QF``, in any case
    (:func:`_normalize_ap_id_input`). This is input normalization only, not
    fuzzy matching.

    Cache map -- HYBRID (exactly one of these two forms, mirroring
    :func:`resolve_uuid_like_node_handle`):
      * PASS ``nodes_by_id`` -- the caller already holds the map.
      * PASS ``client`` (with ``nodes_by_id=None``) -- self-load via
        :func:`load_nodes_by_id_from_cache`.
    It is an error to pass NEITHER or BOTH (``ValueError``).

    Returns the SAME candidate shape as ``read_uuid_from_symbol`` so every
    caller branches identically::

        {
          "success": True,
          "match_count": 0 | 1 | N,
          "resolved_ap_id": "APRSLV3" | None,  # normalized core, or None if input malformed
          "candidates": [ {"uuid": str, "name": str}, ... ],   # len == match_count (capped)
          "truncated": int,                    # candidates omitted beyond the cap
        }

    match_count semantics:
      * 0 -> no node carries that leading AP-ID (empty ``candidates``).
      * 1 -> exactly one node (the normal case).
      * N>1 -> the AP-ID was DUPLICATED across nodes (a copy/paste accident);
        all colliding nodes are returned as ambiguities (UUID + name) and NEVER
        auto-picked -- the caller surfaces the disambiguation.

    A malformed/empty ``supplied_ap_id`` (not a valid base36 core after
    normalization) yields ``match_count == 0`` with ``resolved_ap_id: None``;
    it does NOT raise (the caller decides how loudly to report). Pure /
    read-only: no API call, no disk, no mutation.
    """
    if nodes_by_id is None and client is None:
        raise ValueError(
            "resolve_uuid_from_anchor_point: provide either nodes_by_id (the "
            "caller-owned map) or client (to self-load the cache)."
        )
    if nodes_by_id is not None and client is not None:
        raise ValueError(
            "resolve_uuid_from_anchor_point: pass nodes_by_id OR client, not both "
            "(ambiguous which map to resolve against)."
        )
    if nodes_by_id is None:
        nodes_by_id = load_nodes_by_id_from_cache(client)

    core = _normalize_ap_id_input(supplied_ap_id)
    if core is None:
        return {
            "success": True,
            "match_count": 0,
            "resolved_ap_id": None,
            "candidates": [],
            "truncated": 0,
        }

    matches: "list[dict[str, str]]" = []
    archive_matches: "list[dict[str, str]]" = []
    from ..archive_context import is_archive_record
    from ..cache_index import index_facts, pinned_view

    view = pinned_view(nodes_by_id)
    candidate_items = (
        ((nid, nodes_by_id[nid]) for nid in index_facts(view, "identity").ap_cores.get(core, ()))
        if view is not None
        else (nodes_by_id or {}).items()
    )
    for nid, node in candidate_items:
        if not isinstance(node, dict):
            continue
        raw_name = str(node.get("name") or node.get("nm") or "")
        stripped = _lstrip_leading_ws_and_emoji(raw_name)
        m = _AP_ID_LEADING_RE.match(stripped)
        if m and m.group(1).upper() == core:
            candidate = {"uuid": str(nid), "name": raw_name.strip()}
            # Two-phase partition (Archive Reads, §4.4.2): the scan splits
            # its matches live-first; membership is read off the record
            # marker, never the operation context (E39).
            if is_archive_record(node):
                archive_matches.append(candidate)
            else:
                matches.append(candidate)

    # universe='auto': live matches if any, else archive matches; a
    # restricted universe scans one partition only.  When the map carries
    # no archive partition at all and the archive phase ran, the fallback
    # gate asks the store (§4.4.3) -- inert unless the mode is fallback.
    if universe == "live":
        resolved_matches = matches
    else:
        resolved_matches = matches if matches else archive_matches
        if not matches and not archive_matches:
            from ..archive_context import archive_fallback_gate

            archive_fallback_gate(supplied_ap_id, "ap")

    # A unique ARCHIVE match is recorded side-band (§4.4.4).
    if len(resolved_matches) == 1:
        _maybe_record_archive_served(
            supplied_ap_id,
            resolved_matches[0]["uuid"],
            (nodes_by_id or {}).get(resolved_matches[0]["uuid"]),
        )

    resolved_matches.sort(key=lambda c: c["uuid"])
    kept = resolved_matches[:max_candidates]
    return {
        "success": True,
        "match_count": len(resolved_matches),
        "resolved_ap_id": core,
        "candidates": kept,
        "truncated": max(0, len(resolved_matches) - len(kept)),
    }


# @beacon[
#   id=note-sessions@resolve_uuid_or_anchor_point_handle,
#   role=resolve_uuid_or_anchor_point_handle(candidate: str, nodes_by_id),
#   slice_labels=ra-workflowy-cache,nexus-path-resolution-logic,handle-resolution,
#   kind=ast,
#   comment=NARROW PURE-WORKFLOWY handle resolver: UUID-or-AP-ID ONLY (NO source-code symbol domain), for the Layer-1-direct callers that scope/target a GENERIC Workflowy node -- GLIMPSE root_uuid (raw-dump + slice-override), SCRY, add_to_anchor/ETCH parent, update_anchor -- where a code symbol is semantically meaningless. It is the shared home for 'try UUID, else AP-ID' so that conversion is NOT copy-pasted inline at each call site (GPT-5.5's design: a named narrow sibling to the Layer-3 resolve_node_handle, which is the WIDER UUID|AP-ID|symbol boundary). Preserves resolve_uuid_like_node_handle's EXACT tri-state shape byte-for-byte (success/resolved_uuid/input_kind/candidates/matched_prefix_len/truncated/nodes_by_id) so existing callers that branch on it need ZERO changes; it ONLY adds an AP-ID fallback on the UUID leg's UNRESOLVED branch (UUID exact/prefix wins first; an ambiguous UUID prefix STILL STOPS with its candidates and never falls through -- same stop-on-success-or-ambiguity invariant as Layer 3). Adds one extra key resolved_via ('uuid'|'anchor_point') for callers that care; ignore it and the shape is identical to Layer 1. HYBRID cache load like its siblings (pass nodes_by_id OR client; exactly one; the map used is echoed back). NO symbol leg by design -- callers wanting symbols use resolve_node_handle instead. ARCHIVE READS TWO-PHASE (U1): runs live UUID -> live AP -> archive UUID -> archive AP (legs at universe='live' then universe='archive'), each stage keeping today's stop-on-success-or-ambiguity rule; the archive legs only ever answer on a total live miss (Axiom 1), and a caller tells an archive answer by is_archive_record(nodes_by_id[resolved]) -- the return shape is unchanged. U2: an optional universe='live' skips the archive phase entirely -- the BEACON family's marker (Axiom 12: beacon serves nothing from archives; _resolve_beacon_graph_handle pins it).,
# ]
def resolve_uuid_or_anchor_point_handle(
    candidate: str,
    nodes_by_id: "dict[str, dict[str, Any]] | None" = None,
    *,
    client: Any = None,
    max_candidates: int = 25,
    min_prefix_len: int = 8,
    universe: str = "auto",
) -> dict[str, Any]:
    """Resolve a pure-Workflowy node handle that is a UUID **or** an AP-ID.

    The NARROW sibling of :func:`resolve_node_handle`: it arbitrates only the
    two PURE-WORKFLOWY handle domains (UUID and AP-ID), with NO source-code
    symbol domain, because its callers scope/target a *generic* Workflowy node
    (GLIMPSE ``root_uuid``, SCRY, ``add_to_anchor`` / ETCH parent,
    ``update_anchor``) where a code symbol is semantically meaningless. It is
    the single shared home for "try UUID, else AP-ID" so that conversion is
    never copy-pasted inline at those call sites.

    Precedence (mirrors Layer 3's invariant): run the UUID leg
    (:func:`resolve_uuid_like_node_handle`) FIRST; a unique UUID (exact or
    prefix) resolves, and an AMBIGUOUS UUID prefix STOPS immediately with its
    candidates (never falls through -- a multi-match prefix is a real mistake,
    not a reason to try AP-ID). ONLY a fully-UNRESOLVED UUID leg falls through
    to the AP-ID leg (:func:`resolve_uuid_from_anchor_point`), which resolves
    an ``[ap:CORE]`` handle (unique -> resolved; duplicate -> ambiguous
    candidates; none -> unresolved).

    Cache map -- HYBRID (exactly one of ``nodes_by_id`` / ``client``), same as
    the two legs; the map actually used is echoed back as ``nodes_by_id`` so a
    self-loading caller can reuse it downstream with no second read.

    Return shape -- IDENTICAL to :func:`resolve_uuid_like_node_handle`'s
    tri-state (so existing callers branch unchanged), plus one extra
    ``resolved_via`` key:
      * hit:        ``{"success": True, "resolved_uuid": str,
                       "input_kind": "exact_uuid"|"uuid_prefix"|"anchor_point",
                       "resolved_via": "uuid"|"anchor_point", "nodes_by_id"}``
      * ambiguous:  ``{"success": False, "candidates": [...],
                       "input_kind": None, "resolved_via": None,
                       "candidates_via": "uuid"|"anchor_point",
                       "matched_prefix_len"?, "truncated", "nodes_by_id"}``
      * unresolved: ``{"success": False, "input_kind": None,
                       "resolved_via": None, "nodes_by_id"}``

    Pure / read-only: no API call, no disk, no mutation, no error rendering
    (each caller keeps its own miss-POLICY, exactly as with Layer 1).
    """
    if nodes_by_id is None and client is None:
        raise ValueError(
            "resolve_uuid_or_anchor_point_handle: provide either nodes_by_id "
            "(the caller-owned map) or client (to self-load the cache)."
        )
    if nodes_by_id is not None and client is not None:
        raise ValueError(
            "resolve_uuid_or_anchor_point_handle: pass nodes_by_id OR client, "
            "not both (ambiguous which map to resolve against)."
        )
    # Normalize to a caller-owned map ONCE so both legs share it (and it is
    # echoed back). Load failure is surfaced the same way Layer 1 would (it
    # raises); callers wrap in their own try/except exactly as before.
    if nodes_by_id is None:
        nodes_by_id = load_nodes_by_id_from_cache(client)

    # --- LIVE UUID leg FIRST (unique wins; ambiguous STOPS; only unresolved falls through) ---
    uh = resolve_uuid_like_node_handle(
        candidate,
        nodes_by_id,
        max_candidates=max_candidates,
        min_prefix_len=min_prefix_len,
        universe="live",
    )
    if uh.get("resolved_uuid"):
        return {
            "success": True,
            "resolved_uuid": uh["resolved_uuid"],
            "input_kind": uh.get("input_kind"),
            "resolved_via": "uuid",
            "nodes_by_id": nodes_by_id,
        }
    if uh.get("candidates"):
        # Ambiguous UUID prefix -> STOP with candidates (do NOT try AP-ID).
        return {
            "success": False,
            "input_kind": None,
            "resolved_via": None,
            "candidates": uh["candidates"],
            "candidates_via": "uuid",
            "matched_prefix_len": uh.get("matched_prefix_len"),
            "truncated": uh.get("truncated", 0),
            "nodes_by_id": nodes_by_id,
        }

    # --- LIVE UUID unresolved -> live AP-ID leg ---
    ah = resolve_uuid_from_anchor_point(
        candidate, nodes_by_id, max_candidates=max_candidates, universe="live"
    )
    cands = ah.get("candidates") or []
    mc = int(ah.get("match_count", len(cands)) or 0)
    if mc == 1 and cands and cands[0].get("uuid"):
        return {
            "success": True,
            "resolved_uuid": cands[0]["uuid"],
            "input_kind": "anchor_point",
            "resolved_via": "anchor_point",
            "nodes_by_id": nodes_by_id,
        }
    if mc > 1:
        return {
            "success": False,
            "input_kind": None,
            "resolved_via": None,
            "candidates": cands,
            "candidates_via": "anchor_point",
            "truncated": ah.get("truncated", 0),
            "resolved_ap_id": ah.get("resolved_ap_id"),
            "nodes_by_id": nodes_by_id,
        }

    # --- ARCHIVE phase (Archive Reads, §4.4.2): archive UUID, then archive
    # AP -- reached ONLY on a total live miss (Axiom 1).  Each archive leg
    # keeps the same stop-on-success-or-ambiguity rule.  U2 (Axiom 12):
    # universe='live' (the beacon fronts) skips the phase entirely -- the
    # beacon family serves nothing from archives.
    if universe != "live":
        uh_a = resolve_uuid_like_node_handle(
            candidate,
            nodes_by_id,
            max_candidates=max_candidates,
            min_prefix_len=min_prefix_len,
            universe="archive",
        )
        if uh_a.get("resolved_uuid"):
            return {
                "success": True,
                "resolved_uuid": uh_a["resolved_uuid"],
                "input_kind": uh_a.get("input_kind"),
                "resolved_via": "uuid",
                "nodes_by_id": nodes_by_id,
            }
        if uh_a.get("candidates"):
            return {
                "success": False,
                "input_kind": None,
                "resolved_via": None,
                "candidates": uh_a["candidates"],
                "candidates_via": "uuid",
                "matched_prefix_len": uh_a.get("matched_prefix_len"),
                "truncated": uh_a.get("truncated", 0),
                "nodes_by_id": nodes_by_id,
            }

        # --- archive AP-ID leg ---
        ah_a = resolve_uuid_from_anchor_point(
            candidate, nodes_by_id, max_candidates=max_candidates, universe="archive"
        )
        cands_a = ah_a.get("candidates") or []
        mc_a = int(ah_a.get("match_count", len(cands_a)) or 0)
        if mc_a == 1 and cands_a and cands_a[0].get("uuid"):
            return {
                "success": True,
                "resolved_uuid": cands_a[0]["uuid"],
                "input_kind": "anchor_point",
                "resolved_via": "anchor_point",
                "nodes_by_id": nodes_by_id,
            }
        if mc_a > 1:
            return {
                "success": False,
                "input_kind": None,
                "resolved_via": None,
                "candidates": cands_a,
                "candidates_via": "anchor_point",
                "truncated": ah_a.get("truncated", 0),
                "resolved_ap_id": ah_a.get("resolved_ap_id"),
                "nodes_by_id": nodes_by_id,
            }

    # Neither domain resolved.
    return {
        "success": False,
        "input_kind": None,
        "resolved_via": None,
        "nodes_by_id": nodes_by_id,
    }


# @beacon[
#   id=note-sessions@node_identity,
#   role=node_identity(resolved_uuid, nodes_by_id),
#   slice_labels=ra-workflowy-cache,nexus-path-resolution-logic,handle-resolution,
#   kind=ast,
#   comment=Shared identifier vocabulary queries collisions only for the resolved id's displayed prefix then delegates to the one short-handle authority. Returns the same short uuid and leading AP handle or no-anchor literal; unknown nodes and a None map keep their existing degradation and no I/O.,
# ]
def node_identity(
    resolved_uuid: str,
    nodes_by_id: "dict[str, dict[str, Any]] | None" = None,
) -> dict[str, Any]:
    """Return one node's full identifier vocabulary: ``{short, uuid, ap_id}``.

    The shared triple behind ``node.resolve`` / ``anchor.point.resolve`` /
    ``beacon.resolve`` ([ap:CZ95R6]): whatever form the caller passed, a
    resolve answers with the WHOLE vocabulary of the node it resolved to, so
    an agent resolves once and learns every handle form.

    * ``short`` -- the shortest unique handle prefix via the ONE shared
      :func:`unique_short_uuid_prefix` (CF-22/O3): 8 hex, lengthened just
      enough when the 8-hex prefix is ambiguous across ``nodes_by_id`` --
      the same "short" the rendered headings print, so a displayed or
      returned handle always pastes straight back and resolves;
    * ``uuid`` -- the full UUID, verbatim;
    * ``ap_id`` -- the canonical ``[ap:CORE]`` token when the node NAME
      carries a leading anchor-point handle (via the ONE shared
      :func:`_split_leading_ap_handle` grammar), else the literal string
      ``"no anchor point available"``.

    Collision facts are owned and scoped to this id's prefix, while their
    groups retain global uniqueness. Pure / read-only; no API call, no disk,
    no mutation. ``nodes_by_id``
    None degrades ``short`` to the plain 8-hex form (no id universe to be
    unique within).
    """
    uuid_text = str(resolved_uuid or "")
    node = (nodes_by_id or {}).get(uuid_text) or {}
    raw_name = str(node.get("name") or node.get("nm") or "")
    core = _split_leading_ap_handle(raw_name).get("core")
    return {
        "short": unique_short_uuid_prefix(
            uuid_text,
            build_uuid_prefix_collisions(nodes_by_id, for_ids=(uuid_text,)) if nodes_by_id else None,
        ),
        "uuid": uuid_text,
        "ap_id": f"[ap:{core}]" if core else "no anchor point available",
    }


def _identity_candidate_rows(
    candidates: "list[dict[str, Any]] | None",
    nodes_by_id: "dict[str, dict[str, Any]] | None",
) -> list[dict[str, Any]]:
    """Enrich 0/1/N candidate rows with each row's identifier vocabulary.

    The shared candidate augmentation behind the three resolve verbs
    ([ap:CZ95R6]): every candidate row carries ``short`` and ``ap_id``
    beside its existing ``uuid``/``name`` (and any richer descriptor fields
    the producing leg already attached), so an agent reading an ambiguity
    list can pick a row and already hold every handle form for it. Rows are
    shallow copies; the input list is never mutated. Pure.
    """
    rows: list[dict[str, Any]] = []
    for row in candidates or []:
        enriched = dict(row)
        identity = node_identity(str(row.get("uuid") or ""), nodes_by_id)
        enriched["short"] = identity["short"]
        enriched["ap_id"] = identity["ap_id"]
        rows.append(enriched)
    return rows


# Explicitly AP-shaped handle detector for the beacon family's per-family leg
# order ([ap:CZ95R6]): a handle is UNAMBIGUOUSLY in the AP domain when it is
# bracketed or 'ap:'-prefixed AND normalizes to a base36 core ('[ap:K7M2QF]',
# 'ap:K7M2QF', '[K7M2QF]'). A BARE core is deliberately NOT explicit: bare
# alphanumeric strings are symbol-shaped on the beacon surface (Dan's ruling:
# beacon.resolve assumes symbol first), so they keep the symbol leg first and
# only reach the AP leg as a last-resort fall-through. UUID-shaped candidates
# ('[1edcc8a4]', pure hex >= 8) are decided BEFORE this detector by
# _looks_like_uuid_source_handle, so a bracketed hex segment is never stolen
# from the UUID domain.
def _is_explicitly_shaped_ap_id(candidate: str) -> bool:
    """True when ``candidate`` is explicitly AP-marked (bracketed / ``ap:``)."""
    text = str(candidate or "").strip()
    if not text:
        return False
    if not (text.startswith("[") or text[:3].lower() == "ap:"):
        return False
    return _normalize_ap_id_input(text) is not None


# @beacon[
#   id=note-sessions@resolve_node_identity_record,
#   role=async resolve_node_identity_record(candidate, prefer),
#   slice_labels=ra-workflowy-cache,nexus-path-resolution-logic,handle-resolution,
#   kind=ast,
#   comment=Shared identity-record builder keeps the single Layer-3 arbitration order then awaits identity for only the reused enrichment map. Candidate vocabulary uses scoped collision groups; nonraising 0/1/N records AP prefix symbol diagnostics best-effort symbol enrichment and archive hints are unchanged.,
# ]
async def resolve_node_identity_record(
    candidate: str,
    *,
    prefer: str,
    nodes_by_id: "dict[str, dict[str, Any]] | None" = None,
    client: Any = None,
    max_candidates: int = 25,
    symbol_runner: Any = None,
    uuid_shaped_gate: Any = None,
) -> dict[str, Any]:
    """Resolve any node-handle form and return the unified identity record.

    The ONE shared implementation behind the three per-family resolve verbs
    ([ap:CZ95R6]). ``prefer`` names the family's fallback ORDER:

    * ``"uuid"`` (node.resolve): UUID leg first, AP-ID leg on unresolved;
    * ``"anchor_point"`` (anchor.point.resolve): AP-ID leg first, UUID leg
      on unresolved;
    * ``"symbol"`` (beacon.resolve): the symbol leg (``symbol_runner``, an
      async callable returning the established 0/1/N record) first, then
      UUID, then AP-ID -- with the two landed U1 gates: a UUID-shaped handle
      routes to the UUID leg BEFORE symbols, and an explicitly AP-shaped
      handle routes to the AP leg first, so neither shape needs a connected
      Workflowy tab.

    Precedence is enforced ONLY by Layer 3's resolve_node_handle; this
    function supplies family order data and builds a record from its outcome.

    Cache map -- HYBRID (exactly one of ``nodes_by_id`` / ``client``), the
    same contract as the two pure-Workflowy legs; the symbol leg owns its
    own acquisition inside the runner.

    Return shape (non-raising 0/1/N candidate record, the established MCP
    resolve convention -- ``success`` stays True; a miss is ``match_count:
    0``, never an exception):

    * unique: ``{"success": True, "match_count": 1, "resolved_uuid",
      "resolved_via": "uuid"|"anchor_point"|"symbol", "input_kind":
      "exact_uuid"|"uuid_prefix"|"anchor_point"|"symbol", "name",
      "candidates": [ {uuid, name, short, ap_id} ], "truncated": 0,
      "short", "uuid", "ap_id"}`` -- the full identifier vocabulary at the
      top level; plus ``resolved_ap_id`` (the normalized AP core) when the
      AP leg produced the match, and the runner's descriptor fields
      (``resolved_symbol`` / ``resolved_symbol_kind`` / and passthroughs
      like ``scope_filtered_count``) when the symbol leg did;
    * ambiguous: ``{"success": True, "match_count": N, "candidates": [
      every row carrying {uuid, name, short, ap_id, ...} ], "truncated",
      "candidates_via", "input_kind": None, ("matched_prefix_len")}`` --
      ``resolved_uuid`` is deliberately absent (never a silent pick);
    * unresolved: ``{"success": True, "match_count": 0, "candidates": [],
      "truncated": 0, "input_kind": None}`` plus ``resolved_ap_id`` (the
      normalized core or None) when the AP leg ran.
    """
    if nodes_by_id is None and client is None:
        raise ValueError(
            "resolve_node_identity_record: provide either nodes_by_id "
            "(the caller-owned map) or client (to self-load the cache)."
        )
    if nodes_by_id is not None and client is not None:
        raise ValueError(
            "resolve_node_identity_record: pass nodes_by_id OR client, not "
            "both (ambiguous which map to resolve against)."
        )
    if prefer not in ("uuid", "anchor_point", "symbol"):
        raise ValueError(
            "resolve_node_identity_record: prefer must be 'uuid', "
            f"'anchor_point', or 'symbol', got {prefer!r}."
        )
    if prefer == "symbol" and symbol_runner is None:
        raise ValueError(
            "resolve_node_identity_record: prefer='symbol' requires a "
            "symbol_runner (the async 0/1/N symbol record callable)."
        )
    if prefer == "symbol" and uuid_shaped_gate is None:
        raise ValueError(
            "resolve_node_identity_record: prefer='symbol' requires "
            "uuid_shaped_gate (the family's UUID-shaped-handle gate -- the "
            "ONE definition stays with its beacon surface)."
        )
    candidate = str(candidate or "").strip()

    # Family routing is DATA, not a second arbitration loop. Layer 3 owns
    # order execution, unique/ambiguous stops, misses and cache degradation.
    order = None
    if prefer == "symbol":
        order = (
            ("uuid", "symbol", "anchor_point") if uuid_shaped_gate(candidate)
            else ("anchor_point", "symbol", "uuid") if _is_explicitly_shaped_ap_id(candidate)
            else ("symbol", "uuid", "anchor_point")
        )
    outcome = await WorkFlowyClientNexus.resolve_node_handle(
        client, candidate, nodes_by_id,
        allow_uuid=True, allow_anchor_point=True,
        allow_symbol=prefer == "symbol", prefer=prefer,
        domain_order=order, symbol_runner=symbol_runner,
        max_candidates=max_candidates, _with_leg_details=True,
    )
    # Direct non-beacon record consumers historically require enrichment's
    # cache acquisition to succeed. The arbiter still treats the failed leg
    # as unresolved; expose its diagnostic here without resolving again.
    if prefer != "symbol" and "cache_load_error" in outcome:
        raise outcome["cache_load_error"]
    domain = outcome.get("resolved_via") or outcome.get("candidates_via")
    leg = outcome.get("leg") or {}
    nodes_map = outcome.get("nodes_by_id")
    # Only enrichment can need a map after a symbol-first hit. The arbiter
    # already supplies its UUID/AP map; never run either leg again here.
    if nodes_map is None and domain == "symbol":
        try:
            nodes_map = load_nodes_by_id_from_cache(client)
        except Exception:  # noqa: BLE001 -- established best-effort enrichment
            nodes_map = {}
    nodes_map = nodes_map or {}
    resolved = outcome.get("resolved_uuid")
    if domain:
        await prepare_identity_for_read(nodes_map)
        if domain == "uuid" and resolved:
            node = nodes_map.get(resolved) or {}
            candidates = [{"uuid": resolved, "name": str(node.get("name") or node.get("nm") or "").strip()}]
        else:
            candidates = leg.get("candidates") or []
        rows = _identity_candidate_rows(candidates, nodes_map)
        record: dict[str, Any] = {
            "success": True,
            "match_count": (1 if resolved else int(outcome.get("match_count") or 0)),
            "candidates": rows,
            "truncated": (0 if domain == "uuid" and resolved else int(leg.get("truncated") or 0)),
            "input_kind": outcome.get("input_kind"),
            "resolved_ap_id": leg.get("resolved_ap_id") if domain == "anchor_point" else None,
        }
        if resolved:
            record.update(
                resolved_uuid=resolved, resolved_via=domain,
                name=str(rows[0].get("name") or "") if rows else "",
            )
            record.update(node_identity(resolved, nodes_map))
        else:
            record["candidates_via"] = domain
            if domain == "uuid":
                record["matched_prefix_len"] = leg.get("matched_prefix_len")
        if domain == "symbol":
            for key in ("resolved_symbol", "resolved_symbol_kind", "scope_filtered_count"):
                if key in leg:
                    record[key] = leg[key]
        return record

    # The arbiter's miss carries the diagnostic extras of exhausted legs.
    unresolved: dict[str, Any] = {
        "success": True,
        "match_count": 0,
        "candidates": [],
        "truncated": 0,
        "input_kind": None,
    }
    for key in ("resolved_ap_id", "scope_filtered_count"):
        if key in outcome:
            unresolved[key] = outcome[key]
    # Archive Reads U2 (§5.4): a 0-match record for an AP-shaped candidate
    # gains the light hint — the beacon line for beacon.resolve (the beacon
    # family never consults the store, Axiom 12), states A/B/C for every
    # other resolver.  UUID-shaped misses carry no hint ([ap:O8R74F]).
    from ..archive_context import ap_miss_hint

    hint = ap_miss_hint(candidate, beacon=(prefer == "symbol"))
    if hint:
        unresolved["hint"] = hint
    return unresolved


# @beacon[
#   id=note-sessions@_anchor_uuid_cache_miss_error,
#   slice_labels=ra-workflowy-cache,nexus-path-resolution-logic,handle-resolution,
#   kind=ast,
#   comment=Build the actionable cache-miss error message for an anchor UUID that did not resolve exactly. Leads with the hallucination/mistype hypothesis (the dominant real cause -- agents fabricate the UUID tail from the first segment) rather than the old 'refresh the cache' staleness framing. When prefix-fallback candidates exist (the supplied UUID's prefix matched MULTIPLE nodes) it appends a 'did you mean?' list of full real UUIDs + node names so the agent self-corrects in one step instead of refreshing-and-retrying the same bad UUID. When there are no candidates it falls back to suggesting a cache refresh (genuine staleness / wrong vault).,
# ]
def _anchor_uuid_cache_miss_error(
    supplied_uuid: str,
    fallback: dict[str, Any],
    *,
    noun: str = "node",
) -> str:
    """Render the anchor cache-miss / prefix-disambiguation error string.

    ``fallback`` is the dict returned by
    ``_resolve_uuid_with_prefix_fallback`` in the NON-unique cases
    (i.e. it carries ``candidates`` for a multi-match, or is empty for no
    match). The unique-match case never reaches here -- the caller adopts the
    resolved UUID instead.
    """
    candidates = fallback.get("candidates") or []
    if candidates:
        lines = [
            f"The {noun} UUID {supplied_uuid!r} was not found in the /nodes-export "
            "cache. This usually means the UUID was mistyped or hallucinated (a "
            "common failure mode is keeping the real first segment and fabricating "
            "the rest), NOT that the cache is stale.",
            "",
            f"Closest matches by UUID prefix (matched on the first "
            f"{fallback.get('matched_prefix_len')} character(s)) -- did you mean one "
            "of these? Copy the FULL real UUID and retry:",
        ]
        for c in candidates:
            nm = c.get("name") or "(no name)"
            lines.append(f"  - {c.get('uuid')}  -->  {nm}")
        truncated = int(fallback.get("truncated") or 0)
        if truncated:
            lines.append(
                f"  ... ({truncated} more prefix match(es) omitted; refine the UUID.)"
            )
        lines.append("")
        lines.append(
            "Pick the intended UUID from the list above and call again. (No "
            "capture/edit was performed -- a multi-match prefix is never "
            "auto-selected, since anchor operations mutate Workflowy.)"
        )
        return "\n".join(lines)
    # No prefix match at all -> genuine staleness or wrong UUID/vault.
    return (
        f"The {noun} UUID {supplied_uuid!r} was not found in the /nodes-export "
        "cache, and no node shares even its first segment as a prefix. This is "
        "most likely a mistyped/hallucinated UUID; if you are sure it is correct, "
        "the cache may be stale -- refresh it (workflowy_refresh_nodes_export_cache) "
        "and retry. (The placement/identity guard cannot verify an uncached target, "
        "so the operation is refused rather than risk acting on the wrong node.)"
    )


# @beacon[
#   id=auto-beacon@_read_note_file_text-5m1p,
#   role=_read_note_file_text,
#   slice_labels=node-ops,
#   kind=ast,
# ]
def _read_note_file_text(note_file: str, *, context: str) -> tuple["PathResolution", str]:
    """Shared capture/edit file reader: host-aware path resolution, strict
    UTF-8, LF newlines.

    Returns the :class:`~workflowy_mcp.tool_path_resolution.PathResolution`
    (the caller's ``path_record`` source; ``resolution.requested`` echoes the
    supplied path) and the semantic note text, including empty text. The
    path half — blank/form refusal, host translation, and the isfile check —
    is delegated to the ONE host-aware authority
    (:func:`~workflowy_mcp.tool_path_resolution.read_tool_text_file`); a
    ``ToolPathError`` is re-raised as ``NetworkError`` with the verbatim
    teaching message (today's exact surface class). Does not derive a title,
    parse Markdown, decode entities, or touch Workflowy. ``context`` supplies
    the calling operation's teaching-error prefix only.
    """
    from ..tool_path_resolution import ToolPathError, read_tool_text_file

    raw = str(note_file or "").strip()
    try:
        return read_tool_text_file(note_file, param="note_file", context=context)
    except ToolPathError as e:
        raise NetworkError(str(e)) from e
    except UnicodeDecodeError as e:
        raise NetworkError(
            f"{context} note_file {raw!r} is not valid UTF-8 text ({e}). "
            "Convert the file to UTF-8 and retry -- the note is ingested "
            "verbatim, so a binary / replacement-char fallback is never "
            "silently substituted."
        ) from e
    except OSError as e:
        raise NetworkError(
            f"{context} note_file {raw!r} could not be read: {e}"
        ) from e


# @beacon[
#   id=note-sessions@_node_payload_from_note_file,
#   role=_node_payload_from_note_file(note_file, name_override=None),
#   slice_labels=nexus-path-resolution-logic,node-ops,
#   kind=ast,
#   comment=note_file ingestion for add_to_anchor: read a UTF-8 text file through the ONE host-aware path resolver (tool_path_resolution: translated where a mapping exists, refused loudly where none does) and normalize it into the standard single-node ETCH payload [{name: file STEM (extension deliberately dropped so the node is never mistaken for a Cartographer-mapped file), note: raw text}] -- the guarded capture funnel downstream (resolver -> guard -> parse-peek -> etch -> tags) then runs byte-for-byte unchanged. LOUD failures (NetworkError): empty/relative path, missing file, directory, non-UTF-8 (never errors='replace' -- the note is ingested verbatim). Newlines normalized CRLF/CR -> LF via universal-newlines read (the system's pure-LF note convention). A Workflowy trailing-#tag region in the STEM is REJECTED via the canonical split_name_and_tags (note_file tags MUST go through tags=, never the filename -- enforced, not advisory). AP-ID FILENAME CONVENTION (Dan, 2026): a leading '[ap_CORE]' handle in the stem -- the colon of '[ap:CORE]' is illegal in Windows filenames -- is canonicalized to '[ap:CORE]' (lowercase ap + uppercased core, matching _AP_ID_LEADING_RE so the handle resolves); echoed via meta['ap_id_transformed']. OPTIONAL name_override (Dan, 2026): when supplied, the override (stripped, non-empty) is used as the node name VERBATIM, and the stem-derived behaviors that exist ONLY to produce a name (tag-region rejection + AP-ID transform) are SKIPPED -- the name comes from the caller, not the filename. meta gains name_override=True (False when absent).,
# ]
def _node_payload_from_note_file(
    note_file: str,
    name_override: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Normalize a ``note_file`` path into the standard single-node ETCH payload.

    Uses the same ``_read_note_file_text`` reader as node.edit(note_file=...).
    Title derivation and capture metadata remain owned by this adapter.

    The file becomes exactly ONE node: the file's STEM (basename WITHOUT its
    extension -- deliberately extension-free so the captured node is never
    mistaken for a Cartographer-mapped file) does double duty as the node NAME
    (the capture's subject), and the file's raw text (universal-newlines read,
    so CRLF/CR land as LF) becomes the node NOTE verbatim.

    When ``name_override`` is supplied (non-None), it is used as the node name
    VERBATIM (after stripping whitespace; empty-after-strip raises), and the
    stem-derived behaviors that exist ONLY to produce a name -- the trailing
    #tag-region stem rejection and the ``[ap_CORE]`` → ``[ap:CORE]`` transform --
    are SKIPPED, since the name comes from the caller, not the filename. The
    note body still comes from the file in all cases.

    Returns ``(payload, meta)`` where ``payload`` is
    ``[{"name": stem, "note": text}]`` and ``meta`` carries the result-echo
    provenance fields (``path`` / ``node_name`` / ``note_chars`` /
    ``ap_id_transformed`` / ``name_override``) for the caller's
    ``_source.note_file`` block.

    Contract (ALL violations raise NetworkError -- loud, never guessed):
      * ``note_file`` must be a non-empty path the DAEMON'S host can resolve
        -- host-aware translation or loud teaching refusal via the ONE
        authority (``tool_path_resolution``); relative paths are refused
        everywhere (the daemon's working directory is host-dependent);
      * the path must name an existing regular file (not a directory);
      * the file must decode as UTF-8 (no silent ``errors='replace'``);
      * when ``name_override`` is None, the STEM must not embed a Workflowy
        trailing-#tag region (checked via the canonical ``split_name_and_tags``
        wrapper) -- with note_file, tags MUST go through ``tags=`` (this makes
        'you do not have the option' true by construction rather than by
        documentation). When ``name_override`` is supplied, this check is
        SKIPPED (the name is directly authored, not derived from a filename);
      * when ``name_override`` is supplied, it must be non-empty after
        stripping whitespace.

    AP-ID filename convention: a stem beginning ``[ap_CORE]`` (the
    underscore form, since ':' is illegal in Windows filenames; CORE = 3+
    alphanumerics, 6 recommended) is canonicalized to ``[ap:CORE]`` in the
    node name. A stem that does not match is just a filename (pass-through).
    This transform is SKIPPED when ``name_override`` is supplied.
    """
    resolution, text = _read_note_file_text(note_file, context="add_to_anchor")

    # ---- name_override branch (Dan, 2026) ----
    # When name_override is supplied, the name comes from the caller -- not
    # the filename. So the stem-derived behaviors that exist ONLY to produce
    # a name (tag-region rejection + AP-ID transform) are SKIPPED. The note
    # body still comes from the file. An empty stem is irrelevant here (the
    # name does not come from the stem), so the empty-stem rejection stays
    # in the no-override branch only.
    if name_override is not None:
        nm = str(name_override).strip()
        if not nm:
            raise NetworkError(
                "add_to_anchor note_file: `name` override is empty after "
                "stripping whitespace. When `name` is supplied with "
                "`note_file`, it must be non-empty."
            )
        meta: dict[str, Any] = {
            # P3 argument echo: `path` carries the REQUESTED string; the
            # RESOLVED string rides the path_record (surfaced by the capture
            # ack) and the derived stem below.
            "path": resolution.requested,
            "node_name": nm,
            "note_chars": len(text),
            "ap_id_transformed": False,
            "name_override": True,
            "path_record": resolution.as_dict(),
        }
        return [{"name": nm, "note": text}], meta

    # The stem derives from the RESOLVED path (a derived value): on a
    # translating host the requested form's basename may be meaningless on
    # the daemon's OS (e.g. 'E:\\x.md' under a POSIX basename).
    stem = os.path.splitext(os.path.basename(resolution.resolved))[0].strip()
    if not stem:
        raise NetworkError(
            f"add_to_anchor note_file {resolution.resolved!r} has no usable "
            "filename stem for the node name."
        )

    # Reject a filename-embedded trailing #tag region via the ONE canonical
    # splitter (hardened wrapper with inline fallback), so note_file can never
    # smuggle tags past the tags= contract. (Function-local import mirrors
    # this module's other call sites -- module-load-cycle safety.)
    from .api_client_core import _resolve_split_name_and_tags
    _stem_base, stem_tags = _resolve_split_name_and_tags(stem)
    if stem_tags:
        raise NetworkError(
            f"add_to_anchor note_file: the file STEM {stem!r} embeds Workflowy "
            f"tag(s) {stem_tags}. note_file tags must go through the tags= "
            "argument, never the filename -- rename the file (drop the "
            "trailing #tag region) and retry."
        )

    # AP-ID filename convention: '[ap_CORE]' at the leading edge of the stem
    # -> canonical '[ap:CORE]' (see _AP_ID_FILENAME_RE, adjacent to the other
    # AP-ID syntax). Non-match is a silent pass-through (just a filename).
    ap_id_transformed = False
    m = _AP_ID_FILENAME_RE.match(stem)
    if m:
        stem = f"[ap:{m.group(1).upper()}]{stem[m.end():]}"
        ap_id_transformed = True

    meta = {
        # P3 argument echo: `path` carries the REQUESTED string; the RESOLVED
        # string rides the path_record (surfaced by the capture ack).
        "path": resolution.requested,
        "node_name": stem,
        "note_chars": len(text),
        "ap_id_transformed": ap_id_transformed,
        "name_override": False,
        "path_record": resolution.as_dict(),
    }
    return [{"name": stem, "note": text}], meta


# @beacon[
#   id=note-sessions@_node_payload_from_content,
#   role=_node_payload_from_content(name, content),
#   slice_labels=node-ops,
#   kind=ast,
#   comment=content-string ingestion for add_to_anchor: normalize (name, content) into the standard single-node ETCH payload [{name: name, note: content}] -- the guarded capture funnel downstream (resolver -> guard -> parse-peek -> etch -> tags) then runs byte-for-byte unchanged. Sibling of _node_payload_from_note_file but with no file I/O -- name comes directly from the caller (stripped, non-empty; a trailing #tag region is ALLOWED since name is a directly-authored string, unlike a filename). Newlines normalized CRLF/CR -> LF (the system's pure-LF note convention). content="" is legal (a subject-only capture with an empty note); presence is `is not None`.,
# ]
def _node_payload_from_content(
    name: str | None,
    content: str | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Normalize a ``(name, content)`` pair into the standard single-node ETCH payload.

    The content becomes exactly ONE node: ``name`` (stripped, non-empty) is
    the node NAME, and ``content`` (newlines normalized CRLF/CR → LF) is the
    node NOTE verbatim. This is the sibling of
    :func:`_node_payload_from_note_file` for the ``content`` payload source --
    no file I/O, no path checks, no stem, no AP-ID filename transform.

    Returns ``(payload, meta)`` where ``payload`` is
    ``[{"name": nm, "note": text}]`` and ``meta`` carries the result-echo
    provenance fields (``name`` / ``note_chars``) for the caller's
    ``_source.content`` block.

    Contract (violations raise NetworkError -- loud, never guessed):
      * ``name`` must be non-empty after stripping whitespace;
      * ``content`` is used verbatim (``content=""`` is legal -- a
        subject-only capture with an empty note).
    """
    nm = str(name or "").strip()
    if not nm:
        raise NetworkError(
            "add_to_anchor content: `name` is required and must be non-empty "
            "after stripping whitespace. Unlike `note_file` (which derives the "
            "name from the file stem), `content` has no filename to draw a name "
            "from -- so `name` must be supplied explicitly."
        )
    text = str(content if content is not None else "")
    text = text.replace("\r\n", "\n").replace("\r", "\n")  # pure-LF note convention
    meta: dict[str, Any] = {"name": nm, "note_chars": len(text)}
    return [{"name": nm, "note": text}], meta


# @beacon[
#   id=auto-beacon@_looks_absolute_path-6aj1,
#   role=_looks_absolute_path(path_str: str),
#   slice_labels=nexus-md-header-path,nexus-path-resolution-logic,
#   kind=ast,
# ]
def _looks_absolute_path(path_str: str) -> bool:
    # Native check FIRST (POSIX hardening): on POSIX this catches /home/...
    # style absolute paths, which the Windows-separator normalization below
    # would otherwise corrupt ('/home/x' -> '\\home\\x' -> isabs False). On
    # Windows os.path.isabs already accepts drive-letter AND UNC forms, so this
    # short-circuit changes NOTHING there -- Windows verdicts are identical.
    if os.path.isabs(path_str):
        return True
    # os.path.isabs is fine for most cases but is a bit permissive/opaque on Windows.
    # We treat these as absolute:
    # - Drive letter paths: C:\..., E:/...
    # - UNC paths: \\server\share\...
    p = path_str.replace("/", "\\")
    if p.startswith("\\\\"):
        return True
    if len(p) >= 3 and p[1] == ":" and p[2] in ("\\", "/"):
        return True
    return os.path.isabs(p)


def _to_portable_relpath(rel_path: str) -> str:
    """Convert a relpath to a portable note form (forward slashes)."""
    return rel_path.replace("\\", "/")


# @beacon[
#   id=auto-beacon@_rewrite_note_path_or_root_header-7b4e,
#   role=ƒ _rewrite_note_path_or_root_header(note_text: str, new_value: str),
#   slice_labels=nexus-md-header-path,nexus-path-resolution-logic,
#   kind=ast,
# ]
def _rewrite_note_path_or_root_header(note_text: str, new_value: str, *, prefer: str = "Path") -> str:
    """Rewrite the first Path:/Root: header line in a note, preserving the rest."""
    if not isinstance(note_text, str):
        note_text = str(note_text or "")

    lines = note_text.splitlines()
    out: list[str] = []
    replaced = False

    for idx, raw in enumerate(lines):
        stripped = raw.strip()
        # Only the VERY FIRST LINE may be a Cartographer Path:/Root: header, and
        # only when its first whitespace-delimited token is exactly "Path:" or
        # "Root:". Cartographer always writes the header as line 1, so this
        # avoids rewriting a prose/context-comment line deeper in the note that
        # merely happens to start with "Path:"/"Root:".
        first_token = stripped.split(None, 1)[0] if stripped else ""
        if not replaced and idx == 0 and first_token in ("Path:", "Root:"):
            key = "Path" if prefer == "Path" else ("Root" if prefer == "Root" else None)
            if key is None:
                key = "Path" if first_token == "Path:" else "Root"
            out.append(f"{key}: {new_value}")
            replaced = True
        else:
            out.append(raw)

    if not replaced:
        # If the note didn't have a header line at all, insert at top.
        out.insert(0, f"{prefer}: {new_value}")

    return "\n".join(out)


# @beacon[
#   id=auto-beacon@_merge_file_note_header-fhm1,
#   role=ƒ _merge_file_note_header(old_note: str, fresh_line_count: int, pending_path_segment: str | None = None),
#   slice_labels=nexus-md-header-path,nexus-path-resolution-logic,ra-reconcile,
#   kind=ast,
#   comment=THE ONE preservation-safe FILE-header merge (FILE-NOTE HEADER FRESHNESS, Dan 2026): merges a fresh LINE COUNT into an existing FILE note's OWNED header region — the strict line-0 Path: line plus the immediately following contiguous LINE COUNT:/Source-SHA1: metadata lines — and preserves every other byte of the note (suffix, spacing, terminal newline) verbatim. Drops legacy Source-SHA1: lines (no operational reader; deliberately hash-free), applies an optional deferred portability Path-segment migration inside the same preserved note, refuses non-Path-first notes (Root:/MD_PATH dummy/ordinary) by returning None rather than inserting a header. Pure; no I/O; callers raise loudly on None.,
# ]
def _merge_file_note_header(
    old_note: str,
    fresh_line_count: int,
    pending_path_segment: str | None = None,
) -> str | None:
    """Merge a fresh LINE COUNT into an existing FILE note's owned header region.

    Owned region (FILE-NOTE HEADER FRESHNESS, Dan 2026): the strict line-0
    ``Path:`` line plus the immediately following contiguous ``LINE COUNT:``
    / ``Source-SHA1:`` metadata lines. Everything from the first other line
    (a blank line, ``---``, or any non-metadata content) is the un-owned
    suffix and is preserved VERBATIM — user prose, other metadata blocks and
    the original terminal-newline shape survive untouched.

    Contract:
    - ``Path:`` stays the FIRST line with its exact ``Path: `` prefix. When
      ``pending_path_segment`` is supplied (segments-mode portability
      migration, deferred here from the old lossy whole-note rewrite), the
      Path value is replaced by that segment; otherwise the existing value is
      retained byte-for-byte.
    - Exactly one ``LINE COUNT: <fresh_line_count>`` line replaces every owned
      count line; ``Source-SHA1:`` lines are dropped from the owned region
      (deliberately hash-free — no operational reader consumes the hash).
      Lines deeper in the body that merely look like metadata are never
      searched for or rewritten.
    - Returns ``None`` (refusal) when the note is not Path-first, when
      ``fresh_line_count`` is not a nonnegative int, or when the note is
      empty. The caller must treat a refusal as a loud failure, never as
      license to leave a stale header or to invent a header for an arbitrary
      note.
    """
    if not isinstance(old_note, str):
        old_note = str(old_note or "")
    if (
        isinstance(fresh_line_count, bool)
        or not isinstance(fresh_line_count, int)
        or fresh_line_count < 0
    ):
        return None

    lines = old_note.splitlines(keepends=True)
    if not lines:
        return None

    first_raw = lines[0]
    first_stripped = first_raw.strip()
    first_token = first_stripped.split(None, 1)[0] if first_stripped else ""
    if first_token != "Path:":
        # Refuse non-Path-first notes (Root:/dummy-block/ordinary notes are
        # not owned by this merger) instead of inserting a FILE header.
        return None

    # Path value: everything after the first colon, stripped — the same
    # grammar as _extract_path_header_from_note / parse_path_or_root_from_note.
    path_value = first_stripped.split(":", 1)[1].strip()
    segment = (pending_path_segment or "").strip()
    if segment:
        path_value = segment

    # Preserve the header block's own line-ending style; the un-owned suffix
    # keeps its original bytes via keepends slices.
    if first_raw.endswith("\r\n"):
        eol = "\r\n"
    elif first_raw.endswith("\n"):
        eol = "\n"
    else:
        eol = ""

    suffix_start = 1

    def _is_owned_meta_line(text: str) -> bool:
        t = text.strip()
        return t.startswith("LINE COUNT:") or t.startswith("Source-SHA1:")

    while suffix_start < len(lines) and _is_owned_meta_line(lines[suffix_start]):
        suffix_start += 1
    suffix = "".join(lines[suffix_start:])

    # Preserve the owned region's own terminal-newline shape: when the last
    # owned line carried no newline (note ended inside the header), the merged
    # note must not grow one; when it did, the merged note keeps it.
    owned_ends_with_newline = lines[suffix_start - 1].endswith("\n")

    # The interior separator between the Path: and LINE COUNT: lines always
    # needs a line ending (falling back to "\n" for a single-line note that
    # had none); the TRAILING newline follows the original's shape.
    interior_eol = eol or "\n"
    header = f"Path: {path_value}{interior_eol}LINE COUNT: {fresh_line_count}"
    if owned_ends_with_newline:
        header += eol
    return header + suffix


# @beacon[
#   id=auto-beacon@resolve_cartographer_path_from_node-0yq8,
#   role=resolve_cartographer_path_from_node(),
#   slice_labels=nexus-md-header-path,ra-reconcile,nexus--config,nexus-path-resolution-logic,nexus--md-preview,
#   kind=ast,
# ]
def resolve_cartographer_path_from_node(
    *,
    node_id: str,
    nodes_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Resolve a Cartographer Path:/Root: value into an on-disk absolute path.

    Supports the portability model:
    - A top-level ancestor has an absolute Root: (repo root).
    - Descendants may have relative Path: values.

    Strategy:
    - Walk ancestors starting at node_id.
    - Collect relative Path/Root values until we find an absolute base.
    - Join base + reversed(relative_chain).

    Enhancement (PR1.1):
    - Even if the immediate base is an absolute Path:, continue walking upward
      to find an absolute Root: (repo root) so callers can rewrite Path headers
      to portable relative paths.

    Returns dict:
      {abs_path, base_abs, base_node_id, base_kind, rel_chain, visited_ids, root_abs}
    """
    # @beacon[
    #   id=auto-beacon@resolve_cartographer_path_from_node._segment_from_node_name-r8w7,
    #   role=resolve_cartographer_path_from_node._segment_from_node_name,
    #   slice_labels=nexus-md-header-path,nexus-path-resolution-logic,
    #   kind=ast,
    # ]
    def _segment_from_node_name(raw_name: str) -> str:
        """Best-effort: derive a filesystem segment from a Cartographer node name.

        Expected inputs:
        - "🐍 api_client_nexus.py"
        - "📂 client"

        Supports cosmetic suffixes in names:
        - trailing #tags
        - trailing cosmetic marker emoji tokens (CARTOGRAPHER_COSMETIC_SUFFIX_FIRST_CODEPOINTS)

        We strip from the RIGHT: once we encounter a #tag or a cosmetic emoji token,
        we drop that token and everything to its right.
        """
        s = (raw_name or "").strip()

        # Strip leading non-filename decoration (emoji, bullets, etc.)
        while s and (not s[0].isalnum()) and s[0] not in "._/\\-_":
            s = s[1:].lstrip()

        # @beacon[
        #   id=auto-beacon@resolve_cartographer_path_from_node._segment_from_node_name-r8w7-inner,
        #   role=LIST OF _cosmetic_marker_cps EMOJIS,
        #   slice_labels=nexus--config,
        #   kind=span,
        # ]
        # STRICT suffix cutoff for cosmetic markers in names.
        # When deriving filesystem segments from node names, treat any suffix that
        # starts with a '#tag' or a cosmetic marker emoji (whitelist) as cosmetic.
        # We truncate at the FIRST occurrence (character-wise), not just at the end.
        _cosmetic_marker_cps = CARTOGRAPHER_COSMETIC_SUFFIX_FIRST_CODEPOINTS
        for _i, _ch in enumerate(s):
            if _ch == "#" or _ch in _cosmetic_marker_cps:
                s = s[:_i].rstrip()
                break
        return s
        # @beacon-close[
        #   id=auto-beacon@resolve_cartographer_path_from_node._segment_from_node_name-r8w7-inner,
        # ]

        tokens = s.split()
        if tokens:
            # @beacon[
            #   id=auto-beacon@resolve_cartographer_path_from_node._segment_from_node_name-r8w7-inner2,
            #   role=LIST OF cosmetic_prefixes,
            #   slice_labels=nexus--config,
            #   kind=span,
            # ]
            cosmetic_prefixes = CARTOGRAPHER_COSMETIC_SUFFIX_FIRST_CODEPOINTS
            cut = len(tokens)
            for i in range(len(tokens) - 1, -1, -1):
                t = str(tokens[i])
                if t.startswith("#"):
                    cut = i
                    continue
                if t and t[0] in cosmetic_prefixes:
                    cut = i
                    continue
                break
            # @beacon-close[
            #   id=auto-beacon@resolve_cartographer_path_from_node._segment_from_node_name-r8w7-inner2,
            # ]

            tokens = tokens[:cut]

        s2 = " ".join(tokens).strip() if tokens else s.strip()

        # Final safety: if any inline '#' remains, drop everything after the first '#'.
        if "#" in s2:
            s2 = s2.split("#", 1)[0].rstrip()

        return s2

    current_id: str | None = str(node_id)
    visited: set[str] = set()

    rel_chain: list[str] = []
    rel_chain_by_name: list[str] = []
    # If we see a relative Path value that already looks like a full repo-relative
    # path (contains a separator, e.g. "client/api_client.py"), treat it as
    # terminal and do NOT accumulate additional relative segments above it.
    saw_full_relpath: bool = False

    base_abs: str | None = None
    base_node_id: str | None = None
    base_kind: str | None = None

    root_abs: str | None = None

    while current_id and current_id not in visited:
        visited.add(current_id)
        n = nodes_by_id.get(str(current_id))
        if not n:
            break

        note_str = n.get("note") or n.get("no") or ""
        header = _extract_path_header_from_note(str(note_str))
        if header:
            kind, raw_val = header
            val = _cleanse_cartographer_path_value(raw_val) or ""

            if val:
                if _looks_absolute_path(val):
                    abs_val = normalize_cartographer_path(val) or val

                    # First absolute encountered becomes the base used for joining
                    # the collected relative segments.
                    if base_abs is None:
                        base_abs = abs_val
                        base_node_id = str(current_id)
                        base_kind = kind

                    # Any absolute Root encountered becomes the repo root.
                    if kind == "Root" and root_abs is None:
                        root_abs = abs_val

                else:
                    # Relative segment.
                    # Only collect relatives until we have an absolute base.
                    # If we already captured a "full" relative path (e.g. "client/api_client.py"),
                    # do not accumulate additional segments above it.
                    if base_abs is None and not saw_full_relpath:
                        rel_chain.append(val)

                        raw_name = n.get("name") or n.get("nm") or ""
                        seg_name = _segment_from_node_name(str(raw_name))
                        rel_chain_by_name.append(seg_name or val)

                        if "/" in val or "\\" in val:
                            saw_full_relpath = True

        # If we have found both a base_abs and a root_abs, we already have
        # enough information to resolve abs_path; no need to keep walking.
        if base_abs is not None and root_abs is not None:
            break

        parent_id_val = n.get("parent_id") or n.get("parentId")
        current_id = str(parent_id_val) if parent_id_val else None

    if not base_abs:
        raise NetworkError(
            "resolve_cartographer_path_from_node: no absolute Path:/Root: base was found "
            f"for node_id={node_id} (visited_chain={list(visited)})"
        )

    if root_abs is None and base_kind == "Root":
        root_abs = base_abs

    # Join base + collected relatives (from top-most relative to leaf-most relative).
    #
    # IMPORTANT PORTABILITY INVARIANT:
    # - When root_abs is available AND we have a relative chain, relative Path:
    #   values are interpreted as repo-root-relative (e.g. "client/api_client_core.py").
    # - In that case we MUST join against root_abs, not against an intermediate
    #   absolute Path: base (e.g. an absolute ".../client" folder Path), or we
    #   will generate duplicated segments like ".../client/client/...".
    #
    # CRITICAL EDGE CASE (fix):
    # - Some Cartographer trees may still contain absolute Path: values on FILE nodes
    #   (legacy non-portable mode). In that scenario rel_chain is empty and base_abs is
    #   already the correct on-disk file path; we must NOT override it with root_abs.
    join_base = base_abs
    if root_abs and rel_chain:
        join_base = root_abs

    abs_path = join_base
    for rel in reversed(rel_chain):
        rel2 = rel.replace("/", os.sep)
        abs_path = os.path.join(abs_path, rel2)

    abs_path = os.path.normpath(abs_path)

    # Emergency robustness: In segments-mode, it's possible for Workflowy notes to
    # temporarily contain a wrong segment (e.g. a folder node says Path: workflowy_mcp
    # instead of Path: client). When that happens, the note-based rel_chain produces
    # a non-existent path like "...\\workflowy_mcp\\workflowy_mcp\\api_client_nexus.py".
    #
    # To keep snippet tools + F12 refresh functional, we attempt safe, existence-checked
    # fallbacks when the computed path doesn't exist.
    fallback_used: str | None = None
    if not os.path.exists(abs_path) and root_abs:
        # (2) Reconstruct using the actual node names as single segments.
        # Prefer this over dropping segments, because it is the most semantically
        # meaningful under segments-mode (folder/file node names are the intended
        # segments).
        if rel_chain_by_name:
            abs_path3 = root_abs
            for rel in reversed(rel_chain_by_name):
                abs_path3 = os.path.join(abs_path3, rel.replace("/", os.sep))
            abs_path3 = os.path.normpath(abs_path3)
            if os.path.exists(abs_path3):
                abs_path = abs_path3
                fallback_used = "node_name_segments"

        # (1) Drop any accidental segment that duplicates the repo root basename.
        # Guardrail: do NOT allow a non-root node to collapse to root_abs.
        if not os.path.exists(abs_path):
            root_base = os.path.basename(os.path.normpath(root_abs))
            if root_base:
                rel_chain_filtered = [seg for seg in rel_chain if seg != root_base]
                if rel_chain_filtered != rel_chain:
                    abs_path2 = root_abs
                    for rel in reversed(rel_chain_filtered):
                        abs_path2 = os.path.join(abs_path2, rel.replace("/", os.sep))
                    abs_path2 = os.path.normpath(abs_path2)

                    # If dropping yields the repo root itself, only accept it when the
                    # base node was actually a Root: header (true repo root node).
                    if (
                        os.path.exists(abs_path2)
                        and (
                            os.path.normcase(abs_path2) != os.path.normcase(os.path.normpath(root_abs))
                            or base_kind == "Root"
                        )
                    ):
                        abs_path = abs_path2
                        rel_chain = rel_chain_filtered
                        fallback_used = "drop_root_basename_segment"

    return {
        "abs_path": abs_path,
        "base_abs": base_abs,
        "base_node_id": base_node_id,
        "base_kind": base_kind,
        "rel_chain": list(reversed(rel_chain)),
        "rel_chain_by_name": list(reversed(rel_chain_by_name)),
        "visited_ids": list(visited),
        "root_abs": root_abs,
        "fallback_used": fallback_used,
    }


# @beacon[
#   id=auto-beacon@resolve_cartographer_file_relpath-t3wk,
#   role=resolve_cartographer_file_relpath,
#   slice_labels=nexus-path-resolution-logic,
#   kind=ast,
#   comment=THE ONE repository-relative path composition (U1, MasterSpec §5.4): resolve_cartographer_path_from_node over a passed nodes_by_id plus _portable_relpath, with the basename fallback for legacy absolute-Path file nodes with no Root: ancestor. Returns (relative_path_or_basename_or_None, root_abs). Pure read over the cache dict; the only _portable_relpath call site in src/.,
# ]
def resolve_cartographer_file_relpath(
    *,
    file_node_id: str,
    nodes_by_id: dict[str, dict[str, Any]],
) -> tuple[str | None, str | None]:
    """Compose a FILE node's repository-relative path over a passed cache map.

    The ONE shared composition (U1, MasterSpec §5.4): Cartographer's
    portability resolver (absolute ``Root:`` + relative ``Path:`` chain) plus
    the portable forward-slash relpath, with the basename fallback for a
    legacy absolute-``Path:`` file node that has no ``Root:`` ancestor to be
    relative to. Returns ``(relative_path_or_basename_or_None, root_abs)`` --
    the second element is the resolved repository root (``None`` for a
    root-less legacy file), which the repository view needs for its
    one-repository check (§4.8). Best-effort: unresolvable inputs return
    ``(None, root_abs_or_None)`` and never raise for shape problems; a
    resolver exception propagates (callers frame their own policy).
    """
    resolved = resolve_cartographer_path_from_node(
        node_id=str(file_node_id),
        nodes_by_id=nodes_by_id,
    )
    abs_path = str(resolved.get("abs_path") or "")
    root_abs = resolved.get("root_abs")
    root_abs_str = str(root_abs) if root_abs else None
    if not abs_path:
        return None, root_abs_str
    rel = None
    if root_abs_str:
        rel = _import_cartographer_module()._portable_relpath(abs_path, root_abs_str)
    if rel:
        return rel, root_abs_str
    # No Root: ancestor (legacy absolute-Path: file node) OR the file is not
    # under the repo root: fall back to the bare basename.
    base = os.path.basename(abs_path.replace("\\", "/").rstrip("/"))
    return (base or None), root_abs_str


# @beacon[
#   id=carto-rev-mat@resolve_new_markdown_dir_from_ancestors,
#   slice_labels=nexus-md-header-path,nexus-path-resolution-logic,carto-rev-markdown-materialize,
#   kind=ast,
#   comment=F12+4 materialize-note-as-Markdown: resolve the on-disk DIRECTORY (and the note Path: value form) for a brand-new FILE node from its ANCESTORS, since the node itself has no Path:/Root: header yet. Reuses resolve_cartographer_path_from_node ancestor mechanics on the nearest header-bearing ancestor; falls back to the extension's default_markdown_folder when no Root:/Path: ancestor exists. SPECIAL CASE: when the nearest header-bearing ancestor is itself a mapped MARKDOWN FILE node (Path: resolves to .md), returns is_temporary=True + source=temp_default_folder so the caller writes a THROWAWAY .md to the default folder (errors if none configured), splits the node via an override-path F12+1, then deletes the temp file — avoiding unsupported mapped-Markdown-inside-mapped-Markdown nesting.,
# ]
def resolve_new_markdown_dir_from_ancestors(
    *,
    node_id: str,
    nodes_by_id: dict[str, dict[str, Any]],
    default_folder: str | None = None,
) -> dict[str, Any]:
    """Resolve where a NEW Markdown file (F12+4) should be written on disk.

    The target node is a brand-new FILE-to-be: its note holds raw Markdown and
    it has NO Cartographer ``Path:``/``Root:`` header of its own yet. We must
    decide (a) the on-disk DIRECTORY the ``.md`` will live in, and (b) the
    value to write into the new node's ``Path:`` note header.

    Resolution strategy (mirrors the portability model used by
    ``resolve_cartographer_path_from_node``, but applied to the ANCESTORS
    because the node itself carries no header):

    1. Walk the PARENT chain (starting at the node's parent). Find the nearest
       ancestor that carries a Cartographer ``Path:``/``Root:`` header. Resolve
       THAT ancestor to its absolute on-disk path via
       ``resolve_cartographer_path_from_node``. That resolved path is the
       ancestor FOLDER, which becomes the target directory.
       -> In this case the new node's note should carry a RELATIVE
          ``Path: <filename>.md`` (just the bare filename); the ancestor chain
          supplies the rest, exactly like every other descendant FILE node in
          a Cartographer-mapped repo/folder.

    2. If no ancestor carries a header (the standalone case), fall back to the
       caller-supplied ``default_folder`` (the extension's
       ``default_markdown_folder`` option).
       -> In this case the new node's note should carry an ABSOLUTE
          ``Path: <abs-dir>/<filename>.md``.

    3. SPECIAL CASE — the nearest header-bearing ancestor is itself a mapped
       MARKDOWN FILE node (its ``Path:`` resolves to a ``.md`` file). We do NOT
       want to create a second mapped Markdown file nested inside the first
       one's subtree ("mapped Markdown inside mapped Markdown" is intentionally
       unsupported). Instead we enter the TEMPORARY regime: the ``.md`` is a
       throwaway vehicle written to ``default_folder`` purely so the auto-F12+1
       reconcile can split the target node's note into a Workflowy subtree; the
       file is deleted afterward and the target node is left untouched. If no
       ``default_folder`` is configured in this case, raise ``NetworkError`` so
       the user is told to set a default Markdown folder in the extension
       options.
       -> ``source="temp_default_folder"``, ``is_temporary=True``.

    Returns a dict::

        {
          "target_dir": <absolute directory the .md should be written into>,
          "path_value_is_relative": <bool>,   # True for case 1, False otherwise
          "source": "ancestor" | "default_folder" | "temp_default_folder",
          "ancestor_node_id": <uuid or None>,  # the header-bearing ancestor (case 1/3)
          "is_temporary": <bool>,  # True only for case 3 (Markdown-file ancestor)
        }

    When ``is_temporary`` is True the CALLER must (a) NOT rewrite the target
    node's note to a ``Path:`` header, (b) pass the written absolute path to the
    F12+1 reconcile as an explicit ``source_path_override`` (since the node has
    no ``Path:`` note for the worker to read), and (c) arrange for the temp
    ``.md`` to be deleted after the reconcile completes.

    The DIRECTORY existence is NOT enforced here; the caller (server handler)
    enforces it on disk so the failure surfaces as an actionable error. This
    helper only computes the intended location.

    Raises ``NetworkError`` only when neither an ancestor header NOR a usable
    ``default_folder`` is available (nothing to resolve against).
    """
    node = nodes_by_id.get(str(node_id))
    parent_id = None
    if node:
        parent_id = node.get("parent_id") or node.get("parentId")

    # 1) Walk ancestors for the nearest header-bearing node and resolve it.
    current_id = str(parent_id) if parent_id else None
    visited: set[str] = set()
    while current_id and current_id not in visited:
        visited.add(current_id)
        anc = nodes_by_id.get(str(current_id))
        if not anc:
            break
        note_str = anc.get("note") or anc.get("no") or ""
        if _extract_path_header_from_note(str(note_str)) is not None:
            # Resolve THIS ancestor to its absolute on-disk path. For a FOLDER
            # node this is the directory directly; for a FILE node (a sibling
            # .md, say) it is a file path whose PARENT directory we use.
            resolved = resolve_cartographer_path_from_node(
                node_id=str(current_id),
                nodes_by_id=nodes_by_id,
            )
            anc_abs = resolved.get("abs_path")
            if anc_abs:
                anc_abs = os.path.normpath(anc_abs)
                # MARKDOWN-FILE ANCESTOR -> TEMPORARY regime (Dan, 2026).
                # If the nearest header-bearing ancestor is itself a mapped
                # Markdown FILE node (its resolved Path: points at a .md file),
                # we must NOT create a second mapped .md nested inside the first
                # one's subtree. That kind of "mapped Markdown inside a mapped
                # Markdown" is intentionally NOT supported. Instead, the .md we
                # write for F12+4 is purely a TRANSIENT vehicle: it exists only
                # so the auto-F12+1 reconcile can split the target node's note
                # blob into a Workflowy subtree, after which the file is deleted
                # and the target node is left untouched (the next F12+3 on the
                # enclosing Markdown file rebuilds proper AST/beacon metadata).
                #
                # Detect the Markdown FILE case by: the RESOLVED PATH ends in
                # .md. That is the precise, sufficient signal that the nearest
                # header-bearing ancestor is a Markdown FILE node — a FOLDER
                # (Root:) resolves to a directory, never a .md; only a mapped
                # Markdown file resolves to a .md. (Determining this at all
                # required the ancestor march that resolve_cartographer_path_
                # from_node performed above.)
                #
                # IMPORTANT — do NOT gate on resolved["base_kind"]=="Path".
                # In a portable Cartographer tree the Markdown FILE node's own
                # header is a RELATIVE "Path: foo.md", and the first ABSOLUTE
                # base the resolver finds walking upward is the enclosing
                # folder's "Root:" — so base_kind is "Root", not "Path".
                # base_kind describes where the absolute base came from, not the
                # ancestor's own header, so gating on it == "Path" wrongly
                # rejected the common relative-Path file node (the bug that made
                # the first real F12+4 markdown-inside-markdown test fall through
                # to the persistent regime). The .md extension on the resolved
                # path is unambiguous on its own.
                ancestor_is_markdown_file = bool(
                    anc_abs and anc_abs.lower().endswith(".md")
                )
                if ancestor_is_markdown_file:
                    # Force the TEMPORARY default-folder regime. The temp file
                    # location does not matter (it is deleted after reconcile),
                    # so it just goes in the extension's default Markdown folder.
                    cleaned_default = (
                        _cleanse_cartographer_path_value(default_folder)
                        if default_folder
                        else None
                    )
                    if not cleaned_default:
                        raise NetworkError(
                            "resolve_new_markdown_dir_from_ancestors: the target node lives "
                            "inside a mapped Markdown FILE node "
                            f"(ancestor resolves to {anc_abs!r}). Splitting it into a subtree "
                            "requires a TEMPORARY Markdown file, which is written to the "
                            "extension's default Markdown folder — but no default_markdown_folder "
                            "is configured. Set a default Markdown folder in the extension options "
                            "and try again."
                        )
                    abs_default = (
                        normalize_cartographer_path(cleaned_default) or cleaned_default
                    )
                    return {
                        "target_dir": os.path.normpath(abs_default),
                        "path_value_is_relative": False,
                        "source": "temp_default_folder",
                        "ancestor_node_id": str(current_id),
                        "is_temporary": True,
                    }
                # Otherwise: ordinary (persistent) regime. If the ancestor
                # resolves to an existing FILE (non-Markdown edge case), use its
                # parent dir; otherwise treat the resolved path as the directory.
                if os.path.isfile(anc_abs):
                    target_dir = os.path.dirname(anc_abs)
                else:
                    target_dir = anc_abs
                return {
                    "target_dir": os.path.normpath(target_dir),
                    "path_value_is_relative": True,
                    "source": "ancestor",
                    "ancestor_node_id": str(current_id),
                    "is_temporary": False,
                }
        parent_id_val = anc.get("parent_id") or anc.get("parentId")
        current_id = str(parent_id_val) if parent_id_val else None

    # 2) Fallback: the extension's default Markdown folder.
    cleaned_default = _cleanse_cartographer_path_value(default_folder) if default_folder else None
    if cleaned_default:
        abs_default = normalize_cartographer_path(cleaned_default) or cleaned_default
        return {
            "target_dir": os.path.normpath(abs_default),
            "path_value_is_relative": False,
            "source": "default_folder",
            "ancestor_node_id": None,
            "is_temporary": False,
        }

    raise NetworkError(
        "resolve_new_markdown_dir_from_ancestors: no header-bearing ancestor "
        f"(Path:/Root:) was found for node_id={node_id}, and no default_markdown_folder "
        "is configured in the extension options. Set a default folder or place this node "
        "under a Cartographer Root:/folder subtree."
    )


# @beacon[
#   id=auto-beacon@normalize_cartographer_path-vw5a,
#   role=ƒ normalize_cartographer_path(file_path),
#   slice_labels=nexus-md-header-path,ra-reconcile,nexus--config,nexus-path-resolution-logic,
#   kind=ast,
# ]
def normalize_cartographer_path(file_path: str | None) -> str | None:
    """Normalize a Cartographer Path:/Root: value without machine-specific rewrites.

    Current behavior:
    - Cleanse invisible whitespace (NBSP/ZWSP/BOM) and surrounding quotes.
    - Expand environment variables and `~`.
    - If the resulting path exists on disk, return its absolute normalized path.
    - Otherwise return the cleansed/expanded value and let callers fail closed.

    This helper intentionally does not apply drive swaps, username remaps,
    or other workstation-specific fallback logic.
    """
    if not file_path or not isinstance(file_path, str):
        return file_path

    try:
        cleaned = _cleanse_cartographer_path_value(file_path)
        if cleaned is None:
            return cleaned

        expanded = os.path.expandvars(os.path.expanduser(cleaned))
        if os.path.exists(expanded):
            normalized = os.path.abspath(expanded)
            if normalized != file_path:
                log_event(
                    f"Cartographer path normalized: {file_path} → {normalized}",
                    "CARTO_PATH",
                )
            return normalized

        return expanded

    except Exception as e:  # noqa: BLE001
        log_event(f"normalize_cartographer_path failed for {file_path}: {e}", "CARTO_PATH")
        return file_path


# @beacon-close[
#   id=ncv1@path-root-portability,
# ]
# -----------------------------------------------------------------------------
# Cartographer cosmetic suffix markers (path/name normalization ONLY)
# -----------------------------------------------------------------------------
# Leading-codepoint set used ONLY when deriving filesystem path segments from
# Cartographer node names: a suffix token starting with one of these
# codepoints (or '#') is treated as cosmetic decoration and stripped. This is
# NOT a persistence/salvage concept — the retired Notes-salvage feature was
# removed in S06; this constant exists purely for byte-equivalent path/name
# cosmetic normalization.
#
# @beacon[
#   id=auto-beacon@COSMETIC_SUFFIX_FIRST_CODEPOINTS-s06a,
#   slice_labels=nexus-path-resolution-logic,nexus--config,
#   kind=span,
#   comment=CARTOGRAPHER_COSMETIC_SUFFIX_FIRST_CODEPOINTS (cosmetic path/name normalization only),
# ]
CARTOGRAPHER_COSMETIC_SUFFIX_FIRST_CODEPOINTS: frozenset[str] = frozenset(
    p[0]
    for p in frozenset({
        "📝", "🅿️", "🧩", "💥", "🌟", "💡", "📌", "📓", "🧾", "🧠", "🕯️", "🧨",
        "⚠", "❌", "✅", "🚨", "🔴", "🛑", "⛔", "❗",
    })
)
# @beacon-close[
#   id=auto-beacon@COSMETIC_SUFFIX_FIRST_CODEPOINTS-s06a,
# ]

# Producer grammar for Cartographer parse-error sentinel names (S06): the
# exact base forms emitted via ``_warn_name(...)`` in nexus_map_codebase.
_CARTOGRAPHER_PARSE_ERROR_SENTINEL_NAMES: frozenset[str] = frozenset({
    "⚠️ MD Parse Error",
    "⚠️ Parse Error",
    "⚠️ Parse Error (JS/TS)",
    "⚠️ Parse Error (VUE script JS/TS)",
    "⚠️ Parse Error (VUE)",
})

# ``_warn_name`` appends " [YYYY-MM-DD HH:MM:SS]" to the base sentinel name.
_WARN_NAME_TIMESTAMP_SUFFIX_RE = re.compile(
    r"^(?P<base>.*?) \[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\]$"
)


# @beacon[
#   id=auto-beacon@_is_cartographer_parse_error_sentinel-s06b,
#   slice_labels=ra-reconcile,
#   kind=ast,
#   comment=ƒ _is_cartographer_parse_error_sentinel(name): narrow pure diagnostic predicate (S06) — producer-exact match against the Cartographer-generated parse-error sentinel name grammar (the five _warn_name forms in nexus_map_codebase, with optional '[YYYY-MM-DD HH:MM:SS]' timestamp suffix), replacing the retired broad Notes emoji whitelist in the folder-refresh parse-error promotion. Never classifies arbitrary user nodes, including same-emoji (⚠️) user headings.,
# ]
def _is_cartographer_parse_error_sentinel(name: str) -> bool:
    """Return True only for Cartographer-generated parse-error sentinel names.

    Producer-exact predicate: Cartographer emits parse-error sentinels via
    ``_warn_name(...)`` in exactly these base forms (with an optional
    ``[YYYY-MM-DD HH:MM:SS]`` timestamp suffix appended by ``_warn_name``):

    - "⚠️ MD Parse Error"
    - "⚠️ Parse Error"
    - "⚠️ Parse Error (JS/TS)"
    - "⚠️ Parse Error (VUE script JS/TS)"
    - "⚠️ Parse Error (VUE)"

    Anything else — including same-emoji user headings such as
    "⚠️ My parse error analysis" — is NOT a sentinel.
    """
    stripped = (name or "").strip()
    match = _WARN_NAME_TIMESTAMP_SUFFIX_RE.match(stripped)
    base = match.group("base") if match else stripped
    return base in _CARTOGRAPHER_PARSE_ERROR_SENTINEL_NAMES


# @beacon[
#   id=auto-beacon@_extract_beacon_id_from_note_local,
#   role=_extract_beacon_id_from_note_local(note_str),
#   slice_labels=ra-reconcile,ra-logging,
#   kind=ast,
#   comment=Self-contained reader of the BEACON (AST|SPAN) block 'id:' line from a Workflowy node note. Duplicate of nexus_map_codebase._extract_beacon_id_from_note kept local so the duplicate-beacon-id detector needs no cross-module import; semantics must stay identical (first 'id:' line inside a BEACON (.../@beacon[ note).,
# ]
def _extract_beacon_id_from_note_local(note_str: str | None) -> str | None:
    """Return the BEACON block ``id:`` value from a Workflowy node note, or None.

    Mirrors ``nexus_map_codebase._extract_beacon_id_from_note`` but is local to
    this module so the file-scoped duplicate-beacon-id detector below can run
    without importing Cartographer. A note is only considered when it contains
    a ``BEACON (`` or ``@beacon[`` marker; the first ``id:`` line's value is
    returned.
    """
    if not isinstance(note_str, str) or not note_str:
        return None
    if "BEACON (" not in note_str and "@beacon[" not in note_str:
        return None
    for line in note_str.splitlines():
        stripped = line.strip()
        if stripped.startswith("id:"):
            val = stripped.split(":", 1)[1].strip()
            return val or None
    return None


# @beacon[
#   id=auto-beacon@_detect_duplicate_ether_beacon_ids,
#   role=_detect_duplicate_ether_beacon_ids(flat_nodes),
#   slice_labels=ra-reconcile,ra-logging,ra-carto-jobs,
#   kind=ast,
#   comment=File-scoped detector for the intra-file duplicate-beacon-id hazard that causes non-idempotent F12+1 (endless CREATE+DELETE+reorder churn). Given the EXISTING Workflowy FILE subtree's flat node list, groups nodes by their note's BEACON id: and returns {beacon_id: [{id,name,parent_id}...]} for every id claimed by 2+ nodes. Beacon ids are only required unique WITHIN one file, so this is exactly the poison condition reconcile_trees_cartographer's id-keyed match cannot resolve. Read-only; consumed by refresh_file_node_beacons to emit a non-fatal WARNING that surfaces as completed_with_warnings in the widget.,
# ]
def _detect_duplicate_ether_beacon_ids(
    flat_nodes: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """Return {beacon_id: [row, ...]} for beacon ids claimed by >1 node.

    ``flat_nodes`` is the EXISTING Workflowy FILE subtree (as returned by
    ``export_nodes``). Each returned ``row`` is
    ``{"id", "name", "parent_id"}``. Only ids shared by two or more nodes are
    included, so an empty dict means the file is clean.

    WHY THIS EXISTS: beacon ids are only required to be unique WITHIN a single
    file. When two nodes in the SAME file subtree carry the same id (e.g. a
    copy-pasted @beacon block that kept its neighbor's id), the identity-keyed
    match in ``reconcile_trees_cartographer`` consumes the id for one node and
    leaves the real owner unmatched -> CREATE a fresh node + DELETE the old one
    + reorder the survivors, endlessly, on every F12+1. Detecting it here lets
    the refresh surface a loud, persistent WARNING instead of silently churning.
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    for n in flat_nodes or []:
        if not isinstance(n, dict):
            continue
        note = n.get("note") or n.get("no") or ""
        bid = _extract_beacon_id_from_note_local(str(note))
        if not bid:
            continue
        groups.setdefault(bid, []).append(
            {
                "id": str(n.get("id") or ""),
                "name": str(n.get("name") or n.get("nm") or ""),
                "parent_id": str(n.get("parent_id") or n.get("parentId") or ""),
            }
        )
    return {bid: rows for bid, rows in groups.items() if len(rows) > 1}


# @beacon[
#   id=auto-beacon@_detect_duplicate_source_beacon_ids,
#   role=_detect_duplicate_source_beacon_ids(nodes),
#   slice_labels=ra-reconcile,ra-logging,ra-carto-jobs,carto-fwd-source,
#   kind=ast,
#   comment=Delegates F12 duplicate warnings to the prepared final observation's physical occurrences including unmapped copies; no mapped-note walk or second source observation.,
# ]
def _detect_duplicate_source_beacon_ids(
    prepared: dict[str, Any],
) -> dict[str, list[dict[str, Any]]]:
    """Return the component's physical duplicate projection, or unavailable {}."""
    return prepared.get("duplicate_source_beacon_ids") or {}

# ARCHITECTURE NOTE - CLIENT INHERITANCE "NAMESPACE" CHAIN (see api_client_core.py
# for the canonical, fuller explanation).
# ---------------------------------------------------------------------------
# This is the TOP / most-derived link: Core <- Etch <- Nexus. server.py
# ---- Compact-inventory shared display primitives (module-level, pure) -------
# The pure formatting primitives shared by ALL THREE compact inventory views
# (anchor.dock.list / anchor.dock.peek / slice_group.list): the short
# resolver-compatible handle prefix and the 60/40 middle ellipsis. Stage-0
# doctrine: share PURE interpretation primitives; the three domain serializers
# and their per-family transports stay per-origin.
# @beacon[
#   id=inventory@short-handle-prefix,
#   role=ƒ _short_handle_prefix(raw_id, key_prefix='', length=8),
#   slice_labels=nexus--mcp-api,handle-resolution,
#   kind=ast,
#   comment=Pure short-handle display primitive for the compact inventory views: strip an optional literal key prefix ('grp-' for slice-group ids), hyphen-normalize, and return the first 8 characters -- exactly the prefix form the shared resolvers (_resolve_uuid_with_prefix_fallback / _resolve_slice_group_id) already accept, so a displayed short handle can be pasted back as a handle. Deliberately never labeled 'unique': a colliding prefix resolves to a loud candidate list, never a wrong pick. For UUID DISPLAY where uniqueness matters (rendered headings, the resolve verbs' short field -- CF-22/O3) route through unique_short_uuid_prefix instead; this primitive stays the inventory/base-8 form (and the base the unique helper lengthens from).,
# ]
def _short_handle_prefix(raw_id: Any, *, key_prefix: str = "", length: int = 8) -> str:
    """Return the first ``length`` normalized characters of a handle.

    The compact-inventory short-handle form: strip the optional literal
    ``key_prefix`` (``'grp-'`` for slice-group ids), hyphen-normalize, and
    take the leading characters (8 by default -- the full first UUID
    segment). This is exactly the prefix form the shared resolvers
    (:func:`_resolve_uuid_with_prefix_fallback` and, with
    ``key_prefix='grp-'``, the slice-group id kernel) already accept, so a
    displayed short handle can be pasted straight back as a handle. The value
    is a resolver-COMPATIBLE prefix, never a promised-unique identifier.
    Pure; no I/O.
    """
    text = str(raw_id or "").strip()
    if key_prefix and text.startswith(key_prefix):
        text = text[len(key_prefix):]
    return text.replace("-", "")[: max(0, int(length))]


def _is_uuid_shaped_id(raw_id: Any) -> bool:
    """True for a Workflowy node id: pure hex, 32 chars after hyphen-strip.

    The uuid-domain gate for the short-display helpers: rendered heading ids
    and resolve vocabulary belong to real node UUIDs ([ap:0M6VP8]); any other
    id shape (a test fixture, a synthetic row id) is displayed VERBATIM, never
    hyphen-stripped or truncated. Case is preserved (the resolver is
    case-sensitive by record -- Ledger CF-01).
    """
    text = str(raw_id or "").strip().replace("-", "")
    return len(text) == 32 and all(c in "0123456789abcdefABCDEF" for c in text)


# @beacon[
#   id=inventory@uuid-prefix-collisions,
#   role=ƒ build_uuid_prefix_collisions(ids),
#   slice_labels=handle-resolution,glimpse-render,ra-workflowy-cache,
#   kind=ast,
#   comment=ONE short-UUID collision authority: for_ids requests only those prefixes from carried identity facts while retaining global uniqueness and source-ordered owned lists. An omitted scope explicitly requests the full index; private ID iterables share the pure bucketing kernel. unique_short_uuid_prefix still owns lengthening.,
# ]
def build_uuid_prefix_collisions(ids: Any, *, for_ids: Any = None) -> dict[str, list[str]]:
    """Index the 8-hex prefixes that more than one UUID-shaped id shares.

    The display-side partner of the shared prefix kernel: rendered short
    handles must be lengthened just enough to be unique ([ap:0M6VP8]), and
    uniqueness is a property of the WHOLE id universe the handle will be
    pasted back into (the pinned cache), not of the rendered subtree. Only
    UUID-shaped ids are indexed (see :func:`_is_uuid_shaped_id`) and only
    ambiguous prefixes are kept, so the returned map is tiny even for a very
    large vault. Hyphen-normalized comparison, matching the shared prefix
    kernel. Carried only for the exact immutable operation-view map; returned
    dicts and lists are owned by the caller. ``for_ids`` requests only the
    prefixes those ids consume, not a copy of the account's collisions.
    """
    from ..cache_index import index_facts, pinned_view, uuid_groups_kernel

    view = pinned_view(ids)
    if view is not None:
        facts = index_facts(view, "identity")
        if for_ids is None:
            return facts.owned_collisions()
        prefixes = dict.fromkeys(str(uid).strip().replace("-", "")[:8] for uid in for_ids)
        return {prefix: list(facts.collisions[prefix]) for prefix in prefixes if prefix in facts.collisions}
    collisions = {prefix: list(group) for prefix, group in uuid_groups_kernel(ids).items() if len(group) > 1}
    if for_ids is None:
        return collisions
    prefixes = dict.fromkeys(str(uid).strip().replace("-", "")[:8] for uid in for_ids)
    return {prefix: collisions[prefix] for prefix in prefixes if prefix in collisions}


# @beacon[
#   id=inventory@unique-short-uuid-prefix,
#   role=ƒ unique_short_uuid_prefix(raw_id, collisions, length=8),
#   slice_labels=handle-resolution,glimpse-render,nexus--mcp-api,
#   kind=ast,
#   comment=THE one SHORT-UUID display authority (CF-22/O3: "short" has ONE meaning): shortest resolver-compatible prefix (>= 8 hyphen-stripped chars, lengthened just enough) that is unique among the ids in the caller's build_uuid_prefix_collisions index -- the same prefix form the shared kernel _resolve_uuid_with_prefix_fallback accepts at its own full length, so a displayed handle pastes straight back and resolves SILENTLY (no did-you-mean). With no/absent collision index (or an unambiguous 8-hex prefix) this is exactly _short_handle_prefix's 8-hex form. Route BOTH render headings (via RenderPolicy.uuid_prefix_collisions) and the resolve verbs' node_identity.short through THIS -- a second shortener is the known failure mode. Pure; no I/O.,
# ]
def unique_short_uuid_prefix(
    raw_id: Any,
    collisions: "dict[str, list[str]] | None" = None,
    *,
    length: int = 8,
) -> str:
    """Shortest unique resolver-compatible prefix for display (>= ``length``).

    CF-22/O3: the ONE meaning of "short" across the MCP surface. UUID-DOMAIN:
    a non-UUID-shaped id (see :func:`_is_uuid_shaped_id`) is returned
    VERBATIM -- the short form is defined for node UUIDs only, and nothing
    else is ever shortened. For a UUID, the base form is
    :func:`_short_handle_prefix`'s 8-hex prefix; when the caller's collision
    index (built by :func:`build_uuid_prefix_collisions` over the SAME id
    universe the handle resolves against) shows that 8-hex prefix is shared,
    the prefix is lengthened one character at a time -- hyphen-stripped,
    exactly the form the shared prefix kernel backtracks -- until it is
    unique among the colliding ids, so a displayed handle never needs a
    did-you-mean round trip. Without an index (or for an unambiguous prefix)
    the plain 8-hex form is returned. Deliberately the SINGLE implementation:
    rendered headings and the resolve verbs' ``short`` field both route here.
    Pure; no I/O.
    """
    if not _is_uuid_shaped_id(raw_id):
        return str(raw_id or "").strip()
    base = _short_handle_prefix(raw_id, length=length)
    if not collisions or not base:
        return base
    text = str(raw_id or "").strip().replace("-", "")
    group = collisions.get(base)
    if not group or len(group) < 2:
        return base
    others = [
        str(other).strip().replace("-", "")
        for other in group
        if str(other).strip().replace("-", "") != text
    ]
    if not others:
        return base
    for candidate_len in range(max(int(length), len(base)), max(1, len(text)) + 1):
        prefix = text[:candidate_len]
        if all(not other.startswith(prefix) for other in others):
            return prefix
    return text


# @beacon[
#   id=inventory@middle-ellipsis,
#   role=ƒ _middle_ellipsis(text, max_chars),
#   slice_labels=nexus--mcp-api,
#   kind=ast,
#   comment=THE shared middle-ellipsis truncation for the compact inventory views: when len(text) > max_chars, emit exactly max_chars characters as head...tail with a 60/40 head bias (floor(budget*0.60) head, remainder tail); max_chars 0/None disables truncation and 1 yields a bare ellipsis. Both cut boundaries are adjusted through the ONE _emoji_component_end authority so a recognized emoji/ZWJ/variation-selector component is never bisected (a straddling component is dropped from the head entirely; the tail never begins mid-component). Pure; no I/O.,
# ]
def _middle_ellipsis(text: Any, max_chars: int | None) -> str:
    """Middle-ellipsis ``text`` to exactly ``max_chars`` chars (0/None = off).

    The shared 60/40 truncation policy for the compact inventory views. When
    ``len(text) > max_chars`` the result is exactly ``max_chars`` characters:
    ``budget = max_chars - 1``; ``head = floor(budget * 0.60)``; ``tail =
    budget - head``; output ``text[:head] + '…' + text[-tail:]``. Tiny
    budgets are explicit: ``0``/None means unbounded and ``1`` becomes the
    bare ``'…'``.

    Both cut boundaries are emoji-safe via the ONE
    :func:`_emoji_component_end` authority: a recognized component (ZWJ
    sequence, variation selector, keycap, trident, ...) straddling the head
    cut is dropped from the head entirely, and the tail never begins with a
    detached combining/variation character. Pure; no I/O.
    """
    s = str(text or "")
    if max_chars is None:
        return s
    limit = int(max_chars)
    if limit <= 0:
        return s
    if len(s) <= limit:
        return s
    if limit == 1:
        return "…"
    budget = limit - 1
    head = (budget * 3) // 5  # floor(budget * 0.60)
    tail = budget - head
    tail_start = len(s) - tail
    # Walk recognized emoji components once, left to right, and move each cut
    # off any component it would bisect. Components starting at/after the
    # tail cut cannot straddle either boundary, so the scan may stop there.
    i = 0
    while i < tail_start:
        end = _emoji_component_end(s, i)
        if end is None:
            i += 1
            continue
        if i < head < end:
            head = i  # drop a straddling component out of the head entirely
        if i < tail_start < end:
            tail_start = end  # never begin the tail mid-component
        i = end
    return s[:head] + "…" + s[tail_start:]


# ---- Anchor-inventory raw-text serializer (module-level, pure) --------------
# The anchor-inventory sibling of Lightning Rod gather's raw-text serializer:
# a domain object (the anchor tree) becomes one human-readable string. It is
# not a Markdown/node-tree render and does not go through Stage-1/Stage-2.


def _compact_description_excerpt(
    node: dict[str, Any],
    max_description_chars: int | None,
    show_description: bool,
) -> str:
    """The dock.list compact row's `` — first description line`` tail.

    TODO [ap:YLHDIN] part 2: the FIRST non-empty line of the row's
    (already metadata-stripped) description, middle-ellipsised to
    ``max_description_chars`` (``None`` = the built-in default 120;
    ``0`` hides the tail entirely); ``show_description=False`` suppresses
    it outright. A row without a description gets NO tail at all, so
    pre-existing compact output stays byte-identical. Pure; no I/O.
    """
    if not show_description:
        return ""
    if max_description_chars is not None and int(max_description_chars) <= 0:
        return ""
    description = str(node.get("description") or "")
    first_line = ""
    for line in description.splitlines():
        stripped = line.strip()
        if stripped:
            first_line = stripped
            break
    if not first_line:
        return ""
    budget = 120 if max_description_chars is None else int(max_description_chars)
    return f" — {_middle_ellipsis(first_line, budget)}"

# @beacon[
#   id=anchor-widget@render-anchor-tree-raw-text,
#   role=_render_anchor_tree_raw_text(anchor_tree, global_count, local_count, show_local, compact, max_chars, max_description_chars, show_description, favorites_only, favorites_fallback, favorite_count, total_dock_count, favorite_tag_hint),
#   slice_labels=ra-workflowy-cache,nexus--anchors,
#   kind=ast,
#   comment=Pure anchor-inventory raw-text serializer: renders the anchor-only tree as a UUID-left / indented-name-right text outline. Domain serializer like Lightning Rod gather, deliberately NOT a Markdown/node-tree render or Stage-1/Stage-2 path. TWO modes: legacy (the defaults -- byte-for-byte the established widget clipboard format: full 36-char UUID column, blank line per row, '  [local]' suffix) and compact=True (the consolidated anchor.dock.list default: an 8-char resolver-compatible [prefix] column that NEVER indents -- only the Dock name receives two spaces per Dock-ancestry level -- plus ' ⭐' favorite (BEFORE ' Ⓛ') and ' Ⓛ' local markers, no blank spacer rows, and a one-line teaching header ending detail='full' for JSON). The favorites kwargs (favorites_only EFFECTIVE value, favorites_fallback, favorite_count, total_dock_count, favorite_tag_hint) drive the compact header grammar ONLY -- fallback header says 'no favorites configured: showing all' + the composed #base--word hint; an effective favorites header reports shown/favorites/hidden counts with the 'favorites_only=false to show' teaching. [ap:YLHDIN] part 2: compact rows carry the Dock's FIRST description line as a ' -- excerpt' tail after the markers (_compact_description_excerpt: the first non-empty line of the row's metadata-stripped description, middle-ellipsised; show_description=true default, max_description_chars default 120, 0 hides; a row without a description gets no tail at all). Legacy mode IGNORES the favorites AND description kwargs (byte-identical).,
# ]
def _render_anchor_tree_raw_text(
    anchor_tree: dict[str, Any] | None,
    *,
    global_count: int,
    local_count: int,
    show_local: bool,
    compact: bool = False,
    max_chars: int | None = None,
    max_description_chars: int | None = 120,
    show_description: bool = True,
    favorites_only: bool = False,
    favorites_fallback: bool = False,
    favorite_count: int = 0,
    total_dock_count: int | None = None,
    favorite_tag_hint: str | None = None,
) -> str:
    """Render an anchor tree as UUID-left, indented-name-right raw text.

    Legacy mode (the defaults) is byte-for-byte the established widget
    clipboard format -- it IGNORES every favorites kwarg. ``compact=True`` is
    the consolidated ``anchor.dock.list`` default view: an 8-char
    resolver-compatible ``[prefix]`` column that NEVER indents (only the Dock
    name receives two spaces per Dock-ancestry level), ``⭐`` marking favorite
    Docks (BEFORE the ``Ⓛ`` local marker), no blank spacer rows, and a
    one-line teaching header ending ``detail='full' for JSON``. Names are
    middle-ellipsised to ``max_chars`` (None/0 unbounded).

    Compact header grammar (favorites kwargs):
      * ``favorites_only=False`` (incl. no fallback): today's text, unchanged.
      * ``favorites_fallback=True``: ``Anchor Docks — no favorites configured:
        showing all ·`` + today's count clause + ``· tag a Dock ‹hint› to
        shortlist (tag.add, or dock.update favorite=true)`` + the tail.
      * effective ``favorites_only=True``: ``Anchor Docks — {shown} shown:
        {favorite_count} ⭐ favorites[ + K local via favorite chain] ·
        {hidden} other Docks hidden (favorites_only=false to show)`` + the
        tail, where ``K = shown − favorite_count`` and
        ``hidden = total_dock_count − shown``.
    """
    if compact:
        _tail = " · [xxxxxxxx] = 8-char handle prefix · detail='full' for JSON"
        shown = global_count + local_count
        if favorites_only:
            # Effective favorites mode: the counts passed in are the SHOWN
            # counts (shown_global_count / shown_local_count).
            chain_clause = ""
            via_chain = shown - favorite_count
            if via_chain > 0:
                chain_clause = f" + {via_chain} local via favorite chain"
            hidden = (
                (total_dock_count - shown)
                if total_dock_count is not None
                else 0
            )
            compact_hdr = (
                f"Anchor Docks — {shown} shown: {favorite_count} ⭐ favorites"
                f"{chain_clause} · {hidden} other Docks hidden "
                f"(favorites_only=false to show)"
            )
        elif favorites_fallback:
            if show_local:
                count_clause = (
                    f"{shown} shown ({global_count} global · {local_count} local)"
                )
            else:
                count_clause = f"{global_count} global"
                if local_count:
                    count_clause += (
                        f" · {local_count} local hidden (include_local=true to show)"
                    )
            compact_hdr = (
                "Anchor Docks — no favorites configured: showing all · "
                + count_clause
            )
            if favorite_tag_hint:
                compact_hdr += (
                    f" · tag a Dock {favorite_tag_hint} to shortlist "
                    "(tag.add, or dock.update favorite=true)"
                )
        elif show_local:
            compact_hdr = (
                f"Anchor Docks — {shown} shown "
                f"({global_count} global · {local_count} local)"
            )
        else:
            compact_hdr = f"Anchor Docks — {global_count} global"
            if local_count:
                compact_hdr += (
                    f" · {local_count} local hidden (include_local=true to show)"
                )
        compact_hdr += _tail
        compact_lines: list[str] = [compact_hdr, ""]

        def _emit_compact(node: dict[str, Any], depth: int) -> None:
            uid = _short_handle_prefix(node.get("id"))
            name = _middle_ellipsis(
                str(node.get("name", "")).strip() or "(unnamed)", max_chars
            )
            # ⭐ BEFORE Ⓛ (compact marker order).
            fav_mark = " ⭐" if node.get("is_favorite") else ""
            local_mark = " Ⓛ" if node.get("is_local") else ""
            # [ap:YLHDIN] part 2: the first description line after the
            # markers; absent for rows without a description (byte-identical).
            desc_mark = _compact_description_excerpt(
                node, max_description_chars, show_description
            )
            compact_lines.append(
                f"[{uid}] {'  ' * depth}{name}{fav_mark}{local_mark}{desc_mark}"
            )
            for child in node.get("children", []):
                _emit_compact(child, depth + 1)

        compact_children = (anchor_tree or {}).get("children", [])
        if not compact_children:
            compact_lines.append("(none)")
        for compact_child in compact_children:
            _emit_compact(compact_child, 0)
        return "\n".join(compact_lines)

    lines: list[str] = []
    hdr = f"Anchors ({global_count} global"
    if show_local:
        hdr += f"; {local_count} local shown"
    elif local_count:
        hdr += f"; {local_count} local hidden"
    hdr += ")"
    lines.append(hdr)
    lines.append("UUID                                  Anchor")
    lines.append("------------------------------------  ------")

    def _emit(node: dict[str, Any], depth: int) -> None:
        uid = str(node.get("id", "")).strip()
        name = str(node.get("name", "")).strip() or "(unnamed)"
        is_local = bool(node.get("is_local"))
        indent = "  " * depth
        local_tag = "  [local]" if is_local else ""
        lines.append(f"{uid.ljust(36)}  {indent}{name}{local_tag}")
        lines.append("")  # blank line for readability
        for ch in node.get("children", []):
            _emit(ch, depth + 1)

    children = (anchor_tree or {}).get("children", [])
    if not children:
        lines.append("(none)")
    for ch in children:
        _emit(ch, 0)

    return "\n".join(lines)


# instantiates THIS class, so an instance carries every method from all three
# files on one `self`. The inheritance is code-organization, not polymorphism
# (no overriding / alternative subclasses) - a mild anti-pattern that is NOT
# ideal but deliberately NOT worth refactoring now. Reminder: a shared
# STATELESS helper that GLIMPSE needs may physically live in api_client_etch.py
# (the lowest common ancestor of its callers) rather than here - that is by
# design, not a misplacement. A future cleanup would extract the stateless
# render/preview helpers into a free-function module to dissolve the smell.
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# THE ONE note parse (U1, MasterSpec §5.3): the identity-block loop of
# WorkFlowyClientNexus._strip_cartographer_metadata_from_note_for_preview,
# split (moved, not copied) into this pure parse function. It returns the
# note as an ordered stream of items -- ("line", text) for every body line,
# ("beacon", record) for every BEACON ( / @beacon[ block (the record its
# key->value map: id / role / slice_labels / kind / show_span / comment --
# the last-seen ``comment:``/``comments:`` value), and ("md_path", lines)
# for every MD_PATH block (its heading lines, ``#`` runs included). Chain 1
# r1 (W3): an identity-shaped construct AFTER the first non-blank body line
# is the developer's source text, tagged as ("ast_qualname_body", lines) /
# ("md_path_body", lines) / ("beacon_body", record with _raw_lines) so the
# repository projection retains it verbatim while the legacy stripper keeps
# today's baseline output for it. Chain 1 r2 (WO [ap:4Q3LQV] W2): the body
# context no longer depends on a preceding ordinary line -- the mapper's
# own generated-prefix TERMINATOR (the ``---`` separator it writes between
# its identity blocks and the slurped body) starts the body too, so an
# identity-shaped FIRST source line is retained as well. The one exception
# is encoded in the mapper's construction: a beaconed Markdown heading's
# real ``BEACON (MD AST)`` block is inserted directly AFTER the MD_PATH
# separator, so a beacon-shaped line there stays generated (that block's
# own ``---`` starts the body). The stripper is a formatter over this
# stream; the repository-view projection (§4) reads labels, comment, title
# and body parts from the SAME parse, so there is exactly one
# identity-block loop in the file.
# ---------------------------------------------------------------------------
# @beacon[
#   id=agent-kit@parse_cartographer_note_for_preview,
#   slice_labels=agent-kit-vendor,
#   kind=ast,
#   comment=THE ONE note parse: a mapped note as an ordered stream of body lines, generated beacon records and MD_PATH blocks (identity-shaped constructs after the body boundary tagged as source-authored body items); the one parse the legacy stripper, the repository-view projection and the agent-kit engine all read; an agent-kit build root,
# ]

def parse_cartographer_note_for_preview(note: str) -> list[tuple[str, Any]]:
    """Parse a cache note into its ordered body/beacon/md_path item stream.

    Pure; no I/O. ``note`` that is not a non-empty string yields ``[]``.
    Body lines keep their raw text (no strip, no trim); blank-line and
    trimming policy belong to the formatter, not the parse.

    Generated vs source-authored (Chain 1 r1 + r2, W3): Cartographer writes
    its identity blocks at the TOP of the note and terminates the generated
    prefix with a ``---`` separator before the slurped body. The body
    context therefore starts at the mapper's OWN generated-prefix
    termination -- the consumed ``---`` -- and, as in Chain 1 r1, at the
    first NON-BLANK body line for prefixes without one. An identity-shaped
    construct after either boundary is the developer's own text (a
    docstring example), not generated metadata: it is tagged as a body
    item -- ("ast_qualname_body", raw_lines), ("md_path_body", lines) and
    ("beacon_body", record-with-_raw_lines) -- so the repository projection
    can retain the source text verbatim while the legacy stripper keeps
    today's baseline output for it (it drops md_path/ast items and emits
    the beacon comment for a generated AND a body record alike). The ONE
    exception is the mapper's own construction for a beaconed Markdown
    heading: its real ``BEACON (MD AST)`` block is inserted directly after
    the MD_PATH separator, so a beacon-shaped line there stays generated
    and that block's own ``---`` starts the body. Blank lines never start
    the body (a note may open with blank padding before its generated
    header).
    """
    if not isinstance(note, str) or not note:
        return []
    lines = note.splitlines()
    items: list[tuple[str, Any]] = []
    body_started = False
    i = 0
    n = len(lines)
    _block_keys = ("id", "role", "slice_labels", "kind", "show_span",
                   "comment", "comments")

    def _is_block_key(text: str) -> bool:
        # Both block forms: 'key: value' (BEACON (...)) and 'key=value'
        # (@beacon[...]); a trailing comma is prose style, not structure.
        head = re.split(r"[:=]", text, 1)[0].strip()
        return head in _block_keys

    while i < n:
        s = lines[i].strip()

        # Markdown heading identity block at note top.
        if s == "MD_PATH:" or s.startswith("MD_PATH:"):
            open_line = i
            i += 1
            found_sep_md = False
            while i < n:
                if lines[i].strip() == "---":
                    i += 1
                    found_sep_md = True
                    break
                i += 1
            if body_started:
                # Source-authored example: retain EVERY consumed line (the
                # example body and its '---' terminator when present).
                items.append(("md_path_body", lines[open_line:i]))
            else:
                block_end = (i - 1) if found_sep_md else i
                items.append(("md_path", lines[open_line + 1:block_end]))
                if found_sep_md:
                    # Chain 1 r2 (W3): the mapper's separator terminates the
                    # generated prefix -- everything after it is the
                    # section's source body -- UNLESS a generated beacon
                    # block follows: the mapper inserts a beaconed heading's
                    # real BEACON (MD AST) block directly after this
                    # separator, so a beacon-shaped next line stays
                    # generated and that block's own '---' starts the body.
                    # Blanks are NOT consumed here (the formatter's output
                    # keeps today's bytes; the look-ahead is read-only).
                    _j = i
                    while _j < n and not lines[_j].strip():
                        _j += 1
                    if not (
                        _j < n
                        and (
                            lines[_j].strip().startswith("BEACON (")
                            or lines[_j].strip().startswith("@beacon[")
                        )
                    ):
                        body_started = True
            continue

        # Python/JS/TS AST identity line.
        if s.startswith("AST_QUALNAME:"):
            if body_started:
                raw = [lines[i]]
                i += 1
                if i < n and lines[i].strip() == "---":
                    raw.append(lines[i])
                    i += 1
                items.append(("ast_qualname_body", raw))
                continue
            i += 1
            if i < n and lines[i].strip() == "---":
                # The mapper's docstring separator: everything after it is
                # the slurped body (Chain 1 r2, W3 -- an identity-shaped
                # FIRST docstring line is source, not generated metadata).
                # ONE pinned exception: a beacon block opening the body
                # region stays generated when the mapper itself could have
                # written it -- the characterization corpus pins
                # ``AST_QUALNAME + --- + BEACON (…) + --- + body`` with a
                # GENERATED beacon record. The scan below keeps that shape
                # generated (a separator line follows the block, directly or
                # after its closing paren) while a bare example -- a block
                # followed by ordinary prose -- is the developer's source
                # text and flips the body on. The real mapper never emits
                # this prefix at all (its beacon sits BEFORE the separator),
                # so the scan can never misclassify a mapper note.
                _j = i + 1  # past the consumed '---' separator
                _beacon_flip = True
                while _j < n and not lines[_j].strip():
                    _j += 1
                if _j < n and (
                    lines[_j].strip().startswith("BEACON (")
                    or lines[_j].strip().startswith("@beacon[")
                ):
                    _k = _j + 1
                    _closer = -1
                    while _k < n:
                        _t = lines[_k].strip()
                        if _t == "---":
                            _closer = _k
                            break
                        if _t and not _is_block_key(_t):
                            _closer = _k
                            break
                        _k += 1
                    if _closer < 0:
                        # Keys/blanks run to EOF: r1 kept such a block
                        # generated (the no-terminator beacon shape).
                        _beacon_flip = False
                    else:
                        _closer_text = lines[_closer].strip()
                        if _closer_text == "---":
                            # The separator terminates the block: generated.
                            _beacon_flip = False
                        elif _closer_text in (")", "]"):
                            _after = _closer + 1
                            if _after < n and lines[_after].strip() == "---":
                                # Closing paren/bracket then the separator:
                                # the pinned generated block shape.
                                _beacon_flip = False
                            elif _after >= n:
                                # Closer at EOF: keep r1's generated reading.
                                _beacon_flip = False
                            # else: closer then ordinary prose -- a bare
                            # source example; leave the flip on.
                        else:
                            # Any other non-key line directly after the keys
                            # is the no-separator generated shape (r1 read it
                            # as generated): keep the block generated.
                            _beacon_flip = False
                # The separator line is consumed either way (today's bytes);
                # only the body flip is conditional on the scan.
                i += 1
                if _beacon_flip:
                    body_started = True
            continue

        # BEACON metadata block rendered into Workflowy notes.
        if s.startswith("BEACON (") or s.startswith("@beacon["):
            open_line = i
            i += 1
            # Common form ends with an explicit --- separator.
            found_sep = False
            record: dict[str, str] = {}
            while i < n:
                t = lines[i].strip()
                if t == "---":
                    i += 1
                    found_sep = True
                    break
                if t.startswith("comment:"):
                    record["comment"] = t.split(":", 1)[1].strip()
                elif t.startswith("comments:"):
                    record["comment"] = t.split(":", 1)[1].strip()
                # Fallback for code AST notes with no explicit separator:
                # consume canonical beacon key lines and blank padding, then stop.
                if t and not any(
                    t.startswith(prefix)
                    for prefix in (
                        "id:",
                        "role:",
                        "slice_labels:",
                        "kind:",
                        "show_span:",
                        "comment:",
                        "comments:",
                    )
                ):
                    break
                if t.startswith("id:"):
                    record["id"] = t.split(":", 1)[1].strip()
                elif t.startswith("role:"):
                    record["role"] = t.split(":", 1)[1].strip()
                elif t.startswith("slice_labels:"):
                    record["slice_labels"] = t.split(":", 1)[1].strip()
                elif t.startswith("kind:"):
                    record["kind"] = t.split(":", 1)[1].strip()
                elif t.startswith("show_span:"):
                    record["show_span"] = t.split(":", 1)[1].strip()
                i += 1
            if found_sep:
                # Drop at most one blank line after generated metadata.
                if i < n and not lines[i].strip():
                    i += 1
            if body_started:
                # Source-authored example (Chain 1 r1, W3): keep the block's
                # raw lines so the repository projection can reproduce the
                # developer's text verbatim; the record still carries the
                # parsed comment so the legacy formatter's output (a
                # 'comment: X' line under preserve_beacon_comment) is exactly
                # today's.
                record["_raw_lines"] = lines[open_line:i]
                items.append(("beacon_body", record))
            else:
                items.append(("beacon", record))
                if found_sep:
                    # Chain 1 r2 (W3): THIS block's '---' is the mapper's
                    # generated-prefix terminator -- the slurped body follows
                    # it (an AST node's docstring, a Markdown section's raw
                    # body). The flip lands AFTER the classification above,
                    # so the block that owns the terminator stays generated
                    # and everything AFTER it is source, however
                    # identity-shaped it opens (the leading_beacon case: a
                    # real beacon, the separator, then a source-authored
                    # beacon example).
                    body_started = True
            continue

        # SPAN TEXT is intentionally treated as content, not metadata.
        # See the module docstring above; the previous early-break here
        # was based on a theoretical claim, not empirical evidence, and
        # actively broke the source-code Markdown-preview use case Dan
        # was iterating on. Do not re-add an early break here without an
        # explicit opt-in flag and an empirical justification on a real
        # GLIMPSE slice.

        items.append(("line", lines[i]))
        if lines[i].strip():
            # The body ALSO begins at the first NON-BLANK line that is not a
            # generated identity block -- the r1 boundary, kept for prefixes
            # without a '---' terminator (span notes: the body opens at the
            # CONTEXT COMMENTS / SPAN TEXT headers). Everything
            # identity-shaped after it is source text (blank lines never
            # start the body).
            body_started = True
        i += 1
    return items


# @beacon[
#   id=agent-kit@_repository_view_span,
#   slice_labels=agent-kit-vendor,
#   kind=ast,
#   comment=span(t) for the repository view: t between backtick runs one longer than the longest backtick run inside t, with one space of padding when t starts or ends with a backtick; the one span composer for file headings and every entry title; an agent-kit build root,
# ]

def _repository_view_span(text: str) -> str:
    """span(t) (MasterSpec §4.3): t between backtick runs one longer than the
    longest backtick run inside t, with one space of padding on both sides
    when t starts or ends with a backtick. The ONE span composer of the
    repository view (file headings and every entry title)."""
    longest = 0
    run = 0
    for ch in text:
        if ch == "`":
            run += 1
            if run > longest:
                longest = run
        else:
            run = 0
    fence = "`" * (longest + 1)
    pad = " " if (text.startswith("`") or text.endswith("`")) else ""
    return f"{fence}{pad}{text}{pad}{fence}"


# ---------------------------------------------------------------------------
# THE repository-view per-entry display (R2): hoisted out of
# _repository_view_forest so the projection and the standalone agent-kit
# engine share one implementation byte for byte (the engine passes an
# identity strip_text). Kinds, titles, labels, comment and body parts all
# come from the ONE note parse (parse_cartographer_note_for_preview).
# ---------------------------------------------------------------------------

REPOSITORY_VIEW_ENTRY_MARKERS = ("AST_QUALNAME:", "BEACON (", "MD_PATH:")


# @beacon[
#   id=agent-kit@repository_view_note_is_entry,
#   slice_labels=agent-kit-vendor,
#   kind=ast,
#   comment=The §4.1 entry test: True when the note's first line starts with an entry marker (AST_QUALNAME: / BEACON ( / MD_PATH:); an agent-kit build root,
# ]
def repository_view_note_is_entry(note: str) -> bool:
    if not note:
        return False
    return note.split("\n", 1)[0].strip().startswith(REPOSITORY_VIEW_ENTRY_MARKERS)


def repository_view_section_title(
    items: list[tuple[str, Any]], strip_text: Callable[[str], str]
) -> str:
    """§4.3: a Markdown section's title -- the last ``#``-line of its
    MD_PATH block, ``#`` runs and one space stripped, AP tokens removed."""
    for _kind, payload in items:
        if _kind != "md_path":
            continue
        hash_lines = [
            str(line).strip()
            for line in payload
            if str(line).strip().startswith("#")
        ]
        if hash_lines:
            title = hash_lines[-1].lstrip("#")
            if title.startswith(" "):
                title = title[1:]
            return strip_text(title).strip()
    return ""


def repository_view_body_parts(
    items: list[tuple[str, Any]], strip_text: Callable[[str], str]
) -> list[list[str]]:
    """§4.5: body lines cut at SPAN TEXT: / CONTEXT COMMENTS (…) headers.

    Chain 1 r1 (W3): source-authored identity-shaped body items from
    the ONE parse (ast_qualname_body / md_path_body / beacon_body)
    are body content -- their lines join the current part verbatim,
    so a docstring example never erases itself or what follows it.
    The generated blocks (no _body suffix) are absent from the body
    by construction (§4.5: never printed).
    Chain 1 r2 (WO [ap:4Q3LQV] W2): the part cut applies INSIDE body
    items too -- a blind consumer (md_path_body scans to its '---'
    terminator or end-of-note) may absorb later header lines, and
    aggregation must not bypass the charter's existing cuts: the
    header closes the part it ends and is never printed (§4.5).
    """
    parts: list[list[str]] = []
    current: list[str] = []

    def _feed(raw_line: str) -> None:
        nonlocal current
        stripped = raw_line.strip()
        if stripped == "SPAN TEXT:" or re.fullmatch(
            r"CONTEXT COMMENTS \(.*\):", stripped
        ):
            if current:
                parts.append(current)
                current = []
            return
        current.append(raw_line)

    for kind, payload in items:
        if kind == "line":
            _feed(str(payload))
        elif kind == "ast_qualname_body":
            for _line in payload:
                _feed(str(_line))
        elif kind == "md_path_body":
            for _line in payload:
                _feed(str(_line))
        elif kind == "beacon_body":
            for _line in (payload.get("_raw_lines") or []):
                _feed(str(_line))
    if current:
        parts.append(current)
    trimmed: list[list[str]] = []
    for part in parts:
        while part and not part[0].strip():
            part.pop(0)
        while part and not part[-1].strip():
            part.pop()
        if part:
            trimmed.append([strip_text(line) for line in part])
    return trimmed


# @beacon[
#   id=agent-kit@repository_view_labels_and_comment,
#   slice_labels=agent-kit-vendor,
#   kind=ast,
#   comment=Labels and comment for one repository-view entry, taken from the first GENERATED beacon record of the ONE note parse only (a source-authored beacon example in the body never replaces them); the one labels authority shared by the projection and the agent-kit engine's counts; an agent-kit build root,
# ]
def repository_view_labels_and_comment(
    items: list[tuple[str, Any]], strip_text: Callable[[str], str]
) -> tuple[list[str], str]:
    """Labels/comment from the first GENERATED beacon record (W3, Chain 1 r1)."""
    carto = _import_cartographer_module()
    beacon_records = [payload for kind, payload in items if kind == "beacon"]
    first_record = beacon_records[0] if beacon_records else {}
    raw_labels = first_record.get("slice_labels") or ""
    labels = (
        [t[1:] for t in carto._slice_label_tags(raw_labels).split()]
        if raw_labels
        else []
    )
    comment_text = strip_text(first_record.get("comment") or "").strip()
    return labels, comment_text


# @beacon[
#   id=agent-kit@repository_view_entry_display,
#   slice_labels=agent-kit-vendor,glimpse-render,nexus--md-preview,
#   kind=ast,
#   comment=THE per-entry display of the repository view (§4.3/§4.4/§4.5): the kind + span(title) heading and the Labels/comment body with the full mode's fenced parts, read from the ONE note parse; hoisted out of _repository_view_forest (R2) so the agent-kit engine shares it byte for byte through strip_text,
# ]
def repository_view_entry_display(
    name: str,
    note: str,
    parent_entry_kind: str | None,
    *,
    headings_only: bool,
    strip_text: Callable[[str], str],
) -> tuple[str, str]:
    """The heading text and the §4.4/§4.5 note body for one entry."""
    carto = _import_cartographer_module()
    from ..snippet_view import _tier_fence_for

    items = parse_cartographer_note_for_preview(note)
    base, _tags = carto.split_name_and_tags(str(name or ""))
    base = strip_text(base).strip()
    tokens = base.split()
    first = tokens[0] if tokens else ""
    rest = tokens[1:]

    labels, comment_text = repository_view_labels_and_comment(items, strip_text)

    marker = note.split("\n", 1)[0].strip()
    if marker.startswith("MD_PATH:"):
        title = repository_view_section_title(items, strip_text) or base or "section"
        heading = f"section {title}"
    elif marker.startswith("BEACON ("):
        title = " ".join(rest).strip() or "span-beacon"
        heading = f"region {_repository_view_span(title)}"
    elif first == carto.EMOJI_CLASS:
        if rest and rest[0] in ("class", "interface", "type", "enum"):
            kind = rest[0]
            title = " ".join(rest[1:]).strip()
        else:
            kind = "class"
            title = " ".join(rest).strip()
        heading = f"{kind} {_repository_view_span(title)}"
    elif first == carto.EMOJI_FUNC:
        if rest and rest[0] in ("function", "method", "const", "let", "var"):
            kind = rest[0]
            title = " ".join(rest[1:]).strip()
        elif parent_entry_kind in ("class", "interface"):
            kind = "method"
            title = " ".join(rest).strip()
        else:
            kind = "function"
            title = " ".join(rest).strip()
        heading = f"{kind} {_repository_view_span(title)}"
    elif first == carto.EMOJI_ASYNC:
        if parent_entry_kind in ("class", "interface"):
            kind = "async method"
        else:
            kind = "async function"
        title = " ".join(rest).strip()
        heading = f"{kind} {_repository_view_span(title)}"
    elif first == carto.EMOJI_CONST:
        heading = f"constant {_repository_view_span(' '.join(rest).strip())}"
    else:
        heading = f"symbol {_repository_view_span(base)}"

    pieces: list[str] = []
    if labels:
        pieces.append("Labels: " + ", ".join(labels))
    if comment_text:
        pieces.append(comment_text)
    if not headings_only:
        for part_lines in repository_view_body_parts(items, strip_text):
            fence = _tier_fence_for(part_lines)
            pieces.append(
                fence + "text\n" + "\n".join(part_lines) + "\n" + fence
            )
    body = "\n\n".join(pieces)
    return heading, body


# @beacon[
#   id=agent-kit@repository_view_heading_kind,
#   slice_labels=agent-kit-vendor,
#   kind=ast,
#   comment=The kind word of a rendered repository-view heading (its first token); decides the enclosure kind its children inherit; an agent-kit build root,
# ]
def repository_view_heading_kind(heading: str) -> str | None:
    word = heading.split(" ", 1)[0] if heading else ""
    return word or None


# @beacon[
#   id=carto-runtime@resolve-refresh-root,
#   slice_labels=ra-carto-jobs,ra-reconcile,nexus-path-resolution-logic,
#   kind=ast,
#   comment=Pure bounded ancestor selector for FILE refresh execution and job-region proof; selects the first Path-bearing ancestor with legacy note/parent aliases and cycle or missing fallback; materialization and temporary overrides keep their original target and directory routing stays in the existing refresher.,
# ]
def _resolve_carto_refresh_root(
    nodes_by_id: Mapping[str, Mapping[str, Any]], requested_root: str, *,
    source_regime: str, source_path_override: str | None,
) -> str:
    """Return the effective full UUID without a cache walk, disk probe or I/O.

    Callers supply already-resolved UUIDs. Preserve the existing first
    ``Path:``-bearing ancestor rule, including compact export aliases and
    requested-root fallback on a missing parent or a cycle. A materialized
    target must be protected before preparation installs its own header;
    never redirect that target into an older enclosing mapped FILE.
    Directory classification/rerouting remains in the execution primitive.
    """
    requested_root = str(requested_root)
    if source_regime in {"temp_override", "persistent_new"} or (source_path_override or "").strip():
        return requested_root
    current_id: str | None = requested_root
    visited_ids: set[str] = set()
    while current_id and current_id not in visited_ids:
        visited_ids.add(current_id)
        node = nodes_by_id.get(current_id)
        if not node:
            break
        note = node.get("note") or node.get("no") or ""
        if isinstance(note, str) and "Path:" in note:
            return current_id
        parent_id = node.get("parent_id") or node.get("parentId")
        current_id = str(parent_id) if parent_id else None
    return requested_root


def _prepare_carto_file_tree(flat_nodes):
    """Data-only hierarchy construction; the unchanged builder uses no client."""
    return WorkFlowyClientEtch._build_hierarchy(None, flat_nodes, True)


def _carto_list_node_values(nodes):
    """Serialize exclusively returned list-node values, never a client or cache."""
    return [node.model_dump() for node in nodes]


# @beacon[
#   id=carto-runtime@prepare-source-file,
#   slice_labels=ra-carto-jobs,ra-reconcile,
#   kind=ast,
#   comment=Delegates the joined data-only source phase to Beacon preparation once; returns the final observation and compatibility children beside owned messages, and fills an owned evidence holder before the CPU return checkpoint so a cancel cannot erase committed hygiene.,
# ]
def _prepare_carto_source_file(path, repo_root, *, dry_run, claimed, result_holder=None):
    """Prepare one final map/check observation and complete findings as data.

    ``claimed`` is the existing opaque claim ID, not a new admission proof.
    The caller must hold the job's complete grant before this disk phase.
    No thread reads or stops the owning task: a user request is observed only
    after the exact data future finishes. The optional owned holder keeps the
    serializable preparation before that checkpoint (CF-92), never live state.
    """
    import copy
    from ..beacon_refresh_support import prepare_beacon_source
    messages = []
    prepared = prepare_beacon_source(
        path, dry_run=dry_run, claim_id=claimed, repo_root=repo_root,
        log_callback=messages.append,
    )
    if result_holder is not None:
        result_holder.update({key: value for key, value in prepared.items()
                              if key not in {"snapshot", "analysis_inputs", "map"}})
    return {**prepared, "prepared": prepared, "file_map": prepared["map"],
            "new_children": copy.deepcopy(prepared["map"].get("children") or []),
            "messages": messages}


def _prepare_carto_file_facts(flat_nodes, file_node_id, nodes_by_id_cache, source_path_override):
    """Classify the exported FILE and disk path on explicit immutable data."""
    # PRE-REFRESH ETHER DUPLICATE DIAGNOSTIC (not user-facing).
    try:
        duplicates = _detect_duplicate_ether_beacon_ids(flat_nodes)
        for beacon_id, rows in duplicates.items():
            message = (
                f"Pre-refresh Workflowy subtree contains duplicate beacon id {beacon_id!r} "
                f"claimed by {len(rows)} nodes. This is diagnostic only; "
                f"user-facing duplicate-id warnings are based on the current disk parse."
            )
            _log_to_file_helper(f"DIAGNOSTIC: {message} matches={rows}", "reconcile")
            log_event(f"DIAGNOSTIC: {message}", "BEACON")
    except Exception as exc:  # noqa: BLE001
        log_event(
            "refresh_file_node_beacons: pre-refresh duplicate-beacon-id diagnostic failed "
            f"for file_node_id={file_node_id}: {exc}", "BEACON",
        )
    file_node = next((node for node in flat_nodes if str(node.get("id")) == str(file_node_id)), None)
    if not file_node:
        raise NetworkError(f"File node {file_node_id} not present in exported subtree (incremental scaffold)")
    note_text = str(file_node.get("note") or "")
    eligible_file_header_refresh = False
    pending_path_segment = None
    if source_path_override:
        source_path, repo_root_abs = source_path_override, None
        log_event(
            "refresh_file_node_beacons (incremental): using source_path_override "
            f"={source_path!r} for node {file_node_id} (no Path: header expected)", "BEACON",
        )
    else:
        source_path = parse_path_or_root_from_note(note_text)
        dummy_saved_path = None
        if not source_path:
            dummy_saved_path = _extract_dummy_path_from_metadata_block(note_text)
            if dummy_saved_path:
                source_path, repo_root_abs = dummy_saved_path, None
                log_event(
                    "refresh_file_node_beacons (incremental): using F12+4 dummy-block "
                    f"absolute Path: {source_path!r} for node {file_node_id} "
                    "(saved-generated-file regime; no portability rewrite)", "BEACON",
                )
        if not source_path:
            raise NetworkError(f"File node {file_node_id} note is missing 'Path:'/'Root:' line; cannot build incremental map")
        if not dummy_saved_path:
            if not nodes_by_id_cache:
                raise NetworkError(
                    "refresh_file_node_beacons: /nodes-export cache unavailable; cannot resolve relative Path:/Root: "
                    f"for file_node_id={file_node_id}"
                )
            try:
                resolved_path = resolve_cartographer_path_from_node(
                    node_id=str(file_node_id), nodes_by_id=nodes_by_id_cache,
                )
            except Exception as exc:  # noqa: BLE001
                raise NetworkError(
                    "refresh_file_node_beacons: failed to resolve Cartographer Path:/Root: to absolute path "
                    f"for file_node_id={file_node_id}: {exc}"
                ) from exc
            source_path = str(resolved_path.get("abs_path") or "")
            repo_root_abs = resolved_path.get("root_abs")
            header = _extract_path_header_from_note(note_text)
            eligible_file_header_refresh = (header[0] if header else None) == "Path"
            if repo_root_abs and eligible_file_header_refresh:
                segment = os.path.basename(str(source_path).rstrip("\\/"))
                if segment:
                    pending_path_segment = segment
    if not os.path.exists(source_path):
        raise NetworkError(
            "Cartographer source path does not exist on disk after resolution: "
            f"{source_path!r} (file_node_id={file_node_id}). "
            "Refusing to run F12 refresh to avoid destructive deletes."
        )
    return {"file_node": file_node, "note_text": note_text,
            "source_path": source_path, "repo_root_abs": repo_root_abs,
            "eligible_file_header_refresh": eligible_file_header_refresh,
            "pending_path_segment": pending_path_segment,
            "is_directory": os.path.isdir(source_path)}


# @beacon[
#   id=carto-runtime@plan-file-refresh,
#   slice_labels=ra-carto-jobs,ra-reconcile,
#   kind=ast,
#   comment=Projects prepared retention before FILE headers or seeding; failed scopes never become empty replacement plans and healthy sections retain failed UUIDs. Uses physical duplicate evidence and returns the actual seeded root's ambiguity report on owned data.,
# ]
def _plan_carto_file_refresh(parsed, ether_tree, metadata):
    """Project retention first, then sequentially plan only usable scopes.

    The yield preserves earlier diagnostic writes if later seeding fails. No
    client or write callback enters the frame, including on no-op/dry runs.
    """
    cartographer = _import_cartographer_module()
    from ..beacon_refresh_support import beacon_refresh_projection
    file_map, new_children = parsed["file_map"], parsed["new_children"]
    file_node_id, file_node = metadata["file_node_id"], metadata["file_node"]
    note_text, source_path = metadata["note_text"], metadata["source_path"]
    repo_root_abs = metadata["repo_root_abs"]
    eligible_file_header_refresh = metadata["eligible_file_header_refresh"]
    pending_path_segment = metadata["pending_path_segment"]
    diagnostic_parent_id, dry_run = metadata["diagnostic_parent_id"], metadata["dry_run"]
    nodes_by_id_cache, flat_nodes = metadata["nodes_by_id_cache"], metadata["flat_nodes"]
    refresh_warnings = []
    ether_root = None
    if ether_tree and len(ether_tree) == 1:
        ether_root = ether_tree[0]
    else:
        for candidate in ether_tree or []:
            if str(candidate.get("id")) == str(file_node_id):
                ether_root = candidate
                break
    if ether_root is None:
        ether_root = {"id": str(file_node_id), "name": file_node.get("name"),
                      "note": note_text, "children": []}
    prepared = parsed["prepared"]
    policy = beacon_refresh_projection(prepared, existing_children=ether_root.get("children") or [])
    if policy["reconcile_children"] is not None:
        new_children = policy["reconcile_children"]
    pending_file_note = None
    merged_file_note = None
    if diagnostic_parent_id and new_children:
        parse_error_nodes, kept_children = [], []
        for child in new_children:
            if _is_cartographer_parse_error_sentinel(str(child.get("name") or "")):
                parse_error_nodes.append(child)
            else:
                kept_children.append(child)
        if parse_error_nodes:
            new_children = kept_children
            if not dry_run:
                for pe in parse_error_nodes:
                    raw_note = str(pe.get("note") or "")
                    diag_name = f"🚨 Parse error: {os.path.basename(source_path)}"
                    diag_note = f"File: {source_path}\n---\n{raw_note}".rstrip()
                    existing_id = None
                    if nodes_by_id_cache:
                        target_parent, needle = str(diagnostic_parent_id), f"File: {source_path}"
                        for node in nodes_by_id_cache.values():
                            if str(node.get("parent_id") or node.get("parentId")) != target_parent:
                                continue
                            if "parse error" not in str(node.get("name") or "").casefold():
                                continue
                            if needle in str(node.get("note") or node.get("no") or ""):
                                existing_id = str(node.get("id"))
                                break
                    yield {"existing_id": existing_id, "diag_name": diag_name, "diag_note": diag_note}
    if policy["reconcile_children"] is None:
        return {"source_json": None, "pending_file_note": None,
                "warnings": policy["warnings"], "projection": policy,
                "header_freshness": {"available": False, "reason": "source_outline_unavailable"}}
    if eligible_file_header_refresh:
        fresh_map_note = str(file_map.get("note") or "")
        match = re.search(r"^LINE COUNT:\s*(\d+)\s*$", fresh_map_note, re.MULTILINE)
        if match is None:
            raise NetworkError(
                "refresh_file_node_beacons: map_codebase produced no usable LINE COUNT header "
                f"for {source_path} (file_node_id={file_node_id}); refusing to finish with a stale FILE header"
            )
        merged_file_note = _merge_file_note_header(note_text, int(match.group(1)), pending_path_segment)
        if merged_file_note is None:
            raise NetworkError(
                "refresh_file_node_beacons: FILE header merge refused the existing note "
                f"for {source_path} (file_node_id={file_node_id}); refusing to finish with a stale FILE header"
            )
        if merged_file_note != note_text:
            pending_file_note = merged_file_note
    source_root = {"name": file_node.get("name") or "",
                   "note": merged_file_note if merged_file_note is not None else note_text,
                   "children": new_children}
    try:
        display_path = None
        try:
            if repo_root_abs and hasattr(cartographer, "_portable_relpath"):
                display_path = cartographer._portable_relpath(source_path, str(repo_root_abs))
        except Exception:
            display_path = None
        if not display_path:
            display_path = os.path.basename(str(source_path).replace("\\", "/").rstrip("/")) or str(source_path)
        for beacon_id, rows in _detect_duplicate_source_beacon_ids(prepared).items():
            message = (
                f"Duplicate beacon id {beacon_id!r} appears {len(rows)} times in "
                f"the current disk parse of {display_path}. F12 identity-matches "
                f"by beacon id, so a within-file duplicate makes the match ambiguous "
                f"and can cause CREATE+DELETE+reorder churn (non-idempotent F12+1). "
                f"Fix: give each @beacon block in that file a unique id, then F12 again."
            )
            refresh_warnings.append({"type": "duplicate_source_beacon_id", "severity": "warning",
                                     "file_node_id": str(file_node_id), "file": display_path,
                                     "source_path": str(source_path), "beacon_id": beacon_id,
                                     "matches": rows, "message": message})
            _log_to_file_helper(f"WARNING: {message} matches={rows}", "reconcile")
            log_event(f"WARNING: {message}", "BEACON")
    except Exception as exc:  # noqa: BLE001
        log_event(
            "refresh_file_node_beacons: source duplicate-beacon-id detection failed "
            f"for file_node_id={file_node_id} path={source_path!r}: {exc}", "BEACON",
        )
    try:
        if hasattr(cartographer, "reconcile_trees_cartographer"):
            cartographer.reconcile_trees_cartographer(source_root, ether_root)
        else:
            cartographer.reconcile_trees(source_root, ether_root)
    except Exception as exc:  # noqa: BLE001
        raise NetworkError(f"reconcile_trees(source_root, ether_root) failed in incremental scaffold: {exc}") from exc
    # The U03 report belongs to this seeded root, not the pre-seed file_map.
    seeded_policy = beacon_refresh_projection({**prepared, "map": source_root},
                                             existing_children=ether_root.get("children") or [])
    policy.update({key: seeded_policy[key] for key in
                   ("reconcile_report", "ambiguities", "ambiguous_count")})
    carto_identity_seed_report = {}
    try:
        seed_report = source_root.get("_carto_identity_seed_report")
        if isinstance(seed_report, dict):
            carto_identity_seed_report = seed_report
            if seed_report.get("ambiguous_count") or seed_report.get("preserve_count") or seed_report.get("error"):
                rows = seed_report.get("ambiguous") if isinstance(seed_report.get("ambiguous"), list) else []
                keys = [str(row.get("key")) for row in rows if isinstance(row, dict) and row.get("key")]
                display_keys = ", ".join(keys[:5])
                if len(keys) > 5:
                    display_keys += f", ...(+{len(keys) - 5} more)"
                if not display_keys:
                    display_keys = "-"
                message = (
                    "Cartographer identity seeding reported ambiguity/error while preparing F12 reconcile: "
                    f"seeded={seed_report.get('seeded_count', 0)} "
                    f"ambiguous={seed_report.get('ambiguous_count', 0)} "
                    f"preserve={seed_report.get('preserve_count', 0)} "
                    f"ambiguous_keys={display_keys} "
                    f"error={seed_report.get('error')!r}"
                )
                refresh_warnings.append({"type": "cartographer_identity_seed_report", "severity": "warning",
                                         "file_node_id": str(file_node_id), "source_path": str(source_path),
                                         "message": message, "report": seed_report})
                _log_to_file_helper(f"WARNING: {message}", "reconcile")
                log_event(f"WARNING: {message}", "BEACON")
    except Exception as exc:  # noqa: BLE001
        log_event(
            "refresh_file_node_beacons: failed to read Cartographer identity seed report "
            f"for file_node_id={file_node_id}: {exc}", "BEACON",
        )
    original_ids_seen = {str(node.get("id")) for node in flat_nodes if node.get("id")}
    explicitly_preserved_ids = set(policy["retained_uuids"])
    try:
        for node_id in carto_identity_seed_report.get("preserve_ids", []) or []:
            if node_id:
                explicitly_preserved_ids.add(str(node_id))
    except Exception:
        pass
    source_json = {"export_root_id": str(file_node_id), "export_root_name": file_node.get("name"),
                   "export_root_children_status": "complete", "nodes": source_root.get("children") or [],
                   "original_ids_seen": sorted(original_ids_seen),
                   "explicitly_preserved_ids": sorted(explicitly_preserved_ids),
                   "carto_identity_seed_report": carto_identity_seed_report}
    return {"source_json": source_json, "pending_file_note": pending_file_note,
            "warnings": policy["warnings"] + refresh_warnings, "projection": policy,
            "header_freshness": {"available": True}}


def _advance_carto_file_plan(plan):
    """One joined data advance; never expose StopIteration through a Future."""
    try:
        return False, next(plan)
    except StopIteration as done:
        return True, done.value


def _log_carto_source_messages(messages):
    for message in messages:
        log_event(message, "BEACON")


# @beacon[
#   id=carto-runtime@file-artifact,
#   slice_labels=ra-carto-jobs,ra-reconcile,ra-logging,
#   kind=ast,
#   comment=Serializes FILE artifacts off-loop through the registered writer: one FILE return or ordered FOLDER full/delta rows, small progress and complete run-list evidence. Owned receipts survive stop checkpoints; R-a keeps source journal and buffered trace only for changed failed or interrupted files. Bulk/Markdown retain their writer path.,
# ]
def _write_carto_file_artifact(kind, values):
    """Joined job-local disk phase, routed by the one registered job writer.

    FOLDER nexusignore_sources/missing_paths live completely in item evidence
    and stitched detail; only count-bounded previews live in the small record.
    No registered-writer progress or boundary reads earlier evidence or uses
    the old whole-record path. Bulk/Markdown and nonjob callers stay unchanged.
    The single-FILE exit appends its complete return once; R-a diagnostic
    retention uses only explicit paths and one file's owned trace buffer.
    """
    import datetime
    import json
    from pathlib import Path
    if kind == "source":
        source_json_path = None
        try:
            job_dir = values["job_dir"]
            directory = (os.path.join(job_dir, "file_refresh") if job_dir and os.path.isdir(job_dir)
                         else str(get_cartographer_file_refresh_dir()))
            os.makedirs(directory, exist_ok=True)
            short_id = str(values["file_node_id"]).replace("-", "")[:8]
            timestamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
            source_json_path = os.path.join(
                directory, f"{timestamp}_file_refresh_{short_id}_{os.path.basename(values['source_path'])}.json",
            )
            with open(source_json_path, "w", encoding="utf-8") as stream:
                json.dump(values["source_json"], stream, indent=2, ensure_ascii=False)
            message = f"refresh_file_node_beacons incremental source_json written: {source_json_path}"
            if values.get("trace_buffer") is None:
                _log_to_file_helper(message, "reconcile")
            else:
                values["trace_buffer"].append(f"[{datetime.datetime.now().isoformat()}] {message}\n")
        except Exception as exc:  # noqa: BLE001
            source_json_path = None
            _log_to_file_helper(f"refresh_file_node_beacons incremental: failed to write source_json file: {exc}", "reconcile")
        if source_json_path:
            directory = os.path.dirname(source_json_path)
            stem = os.path.splitext(os.path.basename(source_json_path))[0]
            debug_path = os.path.join(directory, f"{stem}.reconcile_debug.log" if "cartographer_file_refresh" in os.path.normcase(directory) else "reconcile_debug.log")
        else:
            from ..config import get_runtime_subdir
            debug_path = str(get_runtime_subdir("logs") / "reconcile_debug.log")
        result = {"source_json_path": source_json_path, "debug_path": debug_path}
        if values.get("result_holder") is not None:
            values["result_holder"].update(result)
        return result
    if kind == "progress":
        pending, retry_counts = values["pending"], values["retry_counts"]
        acknowledged = {}
        counts = {}
        try:
            from ..carto_job_record import record_for
            writer = record_for(values["path"], create=False)
            if writer is not None:
                job = {"progress": dict(writer._head.get("progress") or {})}
            else:
                with open(values["path"], encoding="utf-8") as stream:
                    job = json.load(stream)
            progress = job.get("progress") or {}
            job["progress"] = progress
            if values["phase"]:
                progress["current_phase"] = values["phase"]
            for key, amount in pending.items():
                if not amount:
                    continue
                try:
                    current = int(progress.get(key) or 0)
                    retry = retry_counts.get(key)
                    target = current + int(amount) if retry is None else retry[1] + int(amount) - retry[0]
                    progress[key] = max(current, target)
                    retry_counts[key] = (int(amount), target)
                except Exception:
                    continue
                acknowledged[key] = amount
            job["updated_at"] = datetime.datetime.utcnow().isoformat()
            if writer is not None:
                saved = writer.update_head(**job)
            else:
                from ..config import merge_write_carto_job_status
                saved = merge_write_carto_job_status(values["path"], job)
            if not saved:
                acknowledged = {}
            for key in pending:
                counts[key] = progress.get(key, 0)
        except Exception:
            acknowledged = {}
        result = {"acknowledged": acknowledged, "retry_counts": retry_counts, "counts": counts}
        if values.get("result_holder") is not None:
            values["result_holder"].update(result)
        return result
    if kind == "in-flight":
        from ..carto_job_record import record_for
        writer = record_for(values["path"], create=False)
        return writer.set_in_flight(values["row"], progress=dict(writer._head.get("progress") or {})) if writer is not None else None
    if kind == "file-row":
        from ..carto_job_record import record_for
        writer = record_for(values["path"], create=False)
        writer.append_file_row(values["row"])
        return writer.summary()
    if kind == "log":
        from .carto_reconcile_cpu import CartoDiagnosticSink
        timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        return CartoDiagnosticSink(debug_path=Path(values["path"]), trace_buffer=values.get("trace_buffer")).append_batch((("log", values["message"], timestamp),))
    if kind == "retention":
        from .carto_reconcile_cpu import CartoDiagnosticSink
        failure = CartoDiagnosticSink(debug_path=Path(values["debug_path"]), trace_buffer=values["trace_buffer"]).finish_trace(values["keep"])
        if failure is not None:
            _log_to_file_helper(f"Could not finish FILE trace: {failure}", "reconcile")
        if not values["keep"]:
            try:
                if values.get("source_json_path"):
                    Path(values["source_json_path"]).unlink(missing_ok=True)
            except OSError as exc:
                _log_to_file_helper(f"Could not remove unchanged FILE source artifact: {exc}", "reconcile")
            try:
                if values.get("journal_path"):
                    Path(values["journal_path"]).unlink(missing_ok=True)
            except OSError as exc:
                _log_to_file_helper(f"Could not remove unchanged FILE journal: {exc}", "reconcile")
        return None
    if kind == "folder-summary":
        try:
            from ..carto_job_record import record_for
            writer = record_for(values["path"], create=False)
            if writer is not None:
                # A FILE gesture may resolve to a directory. It still runs
                # the folder loop and keeps its aggregate result shape, even
                # for a one-child folder; no extra record/schema mode is added.
                writer._is_file = False
                if not writer._has_summary:
                    writer.update_head(result_summary={"errors": [], "refresh_errors": []})
                for row, delta in values.get("rows", ()):
                    writer.append_file_row(row, delta=delta)
                for message in values.get("errors", ()):
                    writer.append_item("errors", message)
                    writer.append_item("refresh_errors", message)
                    writer.append_item("run_events", {"type": "file_refresh_error", "error": message})
                for key, items in values.get("items", {}).items():
                    for item in items:
                        writer.append_item(key, item)
                changes = {"result_summary": values["summary"], "progress": values["progress"],
                           "updated_at": datetime.datetime.utcnow().isoformat()}
                if values.get("stopping"):
                    changes["status"] = "cancelling"
                writer.update_head(**changes)
                return writer.summary(cancelled=bool(values.get("stopping")))
            from ..config import read_carto_job_record_head
            job = read_carto_job_record_head(values["path"])
            job.setdefault("result_summary", {}).update(values["summary"])
            job.setdefault("progress", {}).update(values["progress"])
            if values.get("stopping"):
                job["status"] = "cancelling"
            job["updated_at"] = datetime.datetime.utcnow().isoformat()
            from ..config import merge_write_carto_job_status
            return merge_write_carto_job_status(values["path"], job)
        except Exception:
            return False
    if kind == "journal-open":
        try:
            path = values["source_json_path"].replace(".json", ".weave_journal.json")
            journal = {"json_file": values["source_json_path"],
                       "last_run_started_at": datetime.datetime.now().isoformat(),
                       "last_run_completed": False, "phase": "before_reconcile", "entries": []}
            with open(path, "w", encoding="utf-8") as stream:
                json.dump(journal, stream, indent=2, ensure_ascii=False)
            return path
        except Exception:
            return None
    if kind in {"journal-entry", "journal-prefix", "journal-finish"}:
        try:
            with open(values["path"], encoding="utf-8") as stream:
                journal = json.load(stream)
            if kind == "journal-prefix":
                journal.setdefault("entries", []).extend(values["entries"])
            elif kind == "journal-entry":
                entry = dict(values["entry"])
                entry.setdefault("timestamp", datetime.datetime.now().isoformat())
                journal.setdefault("entries", []).append(entry)
            else:
                journal["last_run_completed"] = values["completed"]
                journal["phase"] = "completed" if values["completed"] else "error"
                if not values["completed"]:
                    journal["last_run_error"] = values["error"]
            with open(values["path"], "w", encoding="utf-8") as stream:
                json.dump(journal, stream, indent=2, ensure_ascii=False)
        except Exception:
            pass
        return None
    raise ValueError(f"Unknown FILE artifact phase: {kind}")


def _carto_folder_path_header(note):
    lines = note.splitlines()
    first_line = lines[0].strip() if lines else ""
    token = first_line.split(None, 1)[0] if first_line else ""
    return (first_line.split(":", 1)[1].strip() or None) if token in ("Path:", "Root:") else None


def _carto_folder_node(node):
    return str(node.get("name") or "").strip().startswith("📂")


def _segment_from_node_name_for_path(raw_name: str) -> str:
    """Best-effort single segment; retain the complete H cosmetic-strip body."""
    s = (raw_name or "").strip()
    while s and (not s[0].isalnum()) and s[0] not in "._/\\-_":
        s = s[1:].lstrip()
    _cosmetic_marker_cps = CARTOGRAPHER_COSMETIC_SUFFIX_FIRST_CODEPOINTS
    for _i, _ch in enumerate(s):
        if _ch == "#" or _ch in _cosmetic_marker_cps:
            s = s[:_i].rstrip()
            break
    return s

    # H's unreachable suffix tail is retained, not replaced with a new dummy
    # constant reference: the cosmetic-site census and its vocabulary STAY.
    tokens = s.split()
    if tokens:
        cosmetic_prefixes = CARTOGRAPHER_COSMETIC_SUFFIX_FIRST_CODEPOINTS
        cut = len(tokens)
        for i in range(len(tokens) - 1, -1, -1):
            t = str(tokens[i])
            if t.startswith("#"):
                cut = i
                continue
            if t and t[0] in cosmetic_prefixes:
                cut = i
                continue
            break
        tokens = tokens[:cut]
    s2 = " ".join(tokens).strip() if tokens else s.strip()
    if "#" in s2:
        s2 = s2.split("#", 1)[0].rstrip()
    return s2


# @beacon[
#   id=carto-runtime@plan-folder-groups,
#   slice_labels=ra-carto-jobs,ra-reconcile,nexus-path-resolution-logic,
#   kind=ast,
#   comment=Classifies immutable folder exports validates the disk root and plans ordered segment migrations and existing or strictly deletable FILE groups off-loop; yielded migration writes and their original exception boundaries stay in the owning task before later collection and threshold decisions.,
# ]
def _plan_carto_folder_groups(flat_nodes, nodes_by_id_global, folder_node_id, dry_run):
    """Data generator; a migration's loop result/exception precedes later work."""
    node_by_id, parent_of, children_by_parent = {}, {}, {}
    for node in flat_nodes:
        node_id = node.get("id")
        if not node_id:
            continue
        node_id = str(node_id)
        node_by_id[node_id] = node
        parent = node.get("parent_id") or node.get("parentId")
        if parent:
            parent_of[node_id] = str(parent)
    for node in flat_nodes:
        if not node.get("id"):
            continue
        parent = node.get("parent_id") or node.get("parentId")
        if parent:
            children_by_parent.setdefault(str(parent), []).append(node)
    root_node = node_by_id.get(str(folder_node_id))
    root_note = str(root_node.get("note") or "") if root_node else ""
    root_path = _carto_folder_path_header(root_note) if root_note else None
    repo_root_abs = None
    if root_path:
        try:
            resolved = resolve_cartographer_path_from_node(
                node_id=str(folder_node_id), nodes_by_id=nodes_by_id_global or node_by_id,
            )
            root_path = str(resolved.get("abs_path") or root_path)
            repo_root_abs = str(resolved.get("root_abs") or "") or None
        except Exception:
            root_path = normalize_cartographer_path(root_path) or root_path
    if not root_path:
        raise NetworkError(
            "Cartographer folder refresh REFUSED (root-validity guard): no Root:/Path: "
            f"header resolved to a root directory for folder_node_id={folder_node_id}. "
            "Refusing to run the folder refresh: without a resolved root every mapped "
            "FILE node would count as missing and be deleted. Fix the folder's "
            "Root:/Path: header (typo, moved repo, unmounted drive) and retry."
        )
    if not os.path.isdir(root_path):
        raise NetworkError(
            "Cartographer folder refresh REFUSED (root-validity guard): resolved root "
            f'Path="{root_path}" does not exist, is not a directory, or is unmounted '
            f"(folder_node_id={folder_node_id}). Refusing to run the folder refresh: "
            "reconciling against a missing root would delete every mapped FILE node in "
            "this subtree. Fix the root path (typo, moved repo, unmounted drive) and retry."
        )
    if not dry_run and repo_root_abs:
        repo_root_base = os.path.basename(str(repo_root_abs).rstrip("\\/"))
        for node in flat_nodes:
            if not node.get("id"):
                continue
            node_id = str(node["id"])
            note = node.get("note") or node.get("no") or ""
            if not isinstance(note, str) or not note.strip():
                continue
            header = _extract_path_header_from_note(note)
            if not header or header[0] != "Path":
                continue
            raw_value = _cleanse_cartographer_path_value(header[1]) or ""
            legacy = (_looks_absolute_path(raw_value) or "/" in raw_value or "\\" in raw_value
                      or (repo_root_base and raw_value == repo_root_base and node_id != str(folder_node_id)))
            if not raw_value or not legacy:
                continue
            if repo_root_base and raw_value == repo_root_base and node_id != str(folder_node_id):
                segment = _segment_from_node_name_for_path(str(node.get("name") or ""))
                if segment and segment != repo_root_base:
                    new_note = _rewrite_note_path_or_root_header(note, segment, prefer="Path")
                    if new_note != note:
                        log_event("refresh_folder_cartographer_sync: segment migration (poison-repair) "
                                  f"node_id={node_id} raw_val={raw_value!r} seg_guess={segment!r}", "CARTO_PATH")
                        # In H this poison-repair update was outside the
                        # best-effort resolver try: its failure propagates.
                        yield {"node_id": node_id, "note": new_note}
                else:
                    log_event("refresh_folder_cartographer_sync: segment migration skip (poisoned Path but no good name-derived seg) "
                              f"node_id={node_id} raw_val={raw_value!r} seg_guess={segment!r}", "CARTO_PATH")
                continue
            try:
                resolved = resolve_cartographer_path_from_node(node_id=node_id, nodes_by_id=nodes_by_id_global or node_by_id)
                abs_path = str(resolved.get("abs_path") or "")
                if not abs_path:
                    continue
                root_norm = os.path.normcase(os.path.normpath(str(repo_root_abs)))
                if os.path.commonpath([os.path.normcase(os.path.normpath(abs_path)), root_norm]) != root_norm:
                    continue
                segment = os.path.basename(abs_path.rstrip("\\/"))
                if not segment:
                    continue
                if repo_root_base and segment == repo_root_base and node_id != str(folder_node_id):
                    log_event("refresh_folder_cartographer_sync: segment migration guardrail hit (refusing repo-basename rewrite) "
                              f"node_id={node_id} raw_val={raw_value!r} abs_path={abs_path!r} resolved={resolved!r}", "CARTO_PATH")
                    continue
                new_note = _rewrite_note_path_or_root_header(note, segment, prefer="Path")
                if new_note != note:
                    log_event("refresh_folder_cartographer_sync: segment migration rewrite "
                              f"node_id={node_id} raw_val={raw_value!r} abs_path={abs_path!r} seg={segment!r} fallback={resolved.get('fallback_used')!r}", "CARTO_PATH")
                    yield {"node_id": node_id, "note": new_note}
            except Exception as exc:  # noqa: BLE001
                log_event("refresh_folder_cartographer_sync: segment migration failed for node "
                          f"node_id={node_id}: {exc}", "CARTO_PATH")
    present_files, present_paths_raw, missing_paths, refresh_errors, file_nodes_info = set(), {}, [], [], []
    for node in flat_nodes:
        if not node.get("id"):
            continue
        node_id = str(node["id"])
        note = node.get("note") or node.get("no") or ""
        if not isinstance(note, str) or _carto_folder_node(node):
            continue
        source_header = _carto_folder_path_header(note)
        if not source_header:
            continue
        try:
            resolved = resolve_cartographer_path_from_node(node_id=node_id, nodes_by_id=nodes_by_id_global or node_by_id)
            source_path = str(resolved.get("abs_path") or "")
        except Exception as exc:  # noqa: BLE001
            source_path = None
            message = ("refresh_folder_cartographer_sync: failed to resolve Path:/Root: to absolute path "
                       f"for node_id={node_id} Path={source_header!r}: {exc}")
            log_event(message, "BEACON")
            refresh_errors.append(message)
        if source_path and os.path.isdir(source_path):
            log_event("refresh_folder_cartographer_sync: skipping directory node during FILE scan "
                      f'node_id={node_id} Path="{source_header}" abs="{source_path}"', "BEACON")
            continue
        canonical = os.path.normcase(os.path.normpath(source_path or source_header))
        exists = bool(source_path) and os.path.isfile(source_path)
        if not exists:
            missing_paths.append(source_header)
            header = _extract_path_header_from_note(note)
            kind = header[0] if header else ""
            value = (_cleanse_cartographer_path_value(header[1] if header else source_header) or source_header or "").strip()
            base = os.path.basename(value.rstrip("\\/"))
            safe_delete = (bool(source_path) and kind == "Path" and value not in {".", "..", "..."}
                           and bool(base) and base not in {".", "..", "..."} and base in str(node.get("name") or ""))
            if safe_delete:
                file_nodes_info.append((node_id, source_path, False))
                log_event("refresh_folder_cartographer_sync: queued missing FILE node for deletion "
                          f'node_id={node_id} Path="{source_header}" abs="{source_path}" canonical="{canonical}"', "BEACON")
            else:
                log_event("refresh_folder_cartographer_sync: skipping missing/non-file node during FILE scan "
                          f'node_id={node_id} Path="{source_header}" abs="{source_path}" canonical="{canonical}"', "BEACON")
            continue
        present_files.add(canonical)
        present_paths_raw.setdefault(canonical, source_header)
        log_event("refresh_folder_cartographer_sync: FILE present on disk "
                  f'node_id={node_id} Path="{source_header}" abs="{source_path}" canonical="{canonical}"', "BEACON")
        file_nodes_info.append((node_id, source_path, True))
    return {"node_by_id": node_by_id, "parent_of": parent_of, "children_by_parent": children_by_parent,
            "root_path": root_path, "repo_root_abs": repo_root_abs, "file_nodes_info": file_nodes_info,
            "present_files": present_files, "present_paths": sorted(present_paths_raw.values()),
            "missing_paths": missing_paths, "refresh_errors": refresh_errors,
            "missing_count": sum(1 for _, _, exists in file_nodes_info if not exists),
            "total_existing_files": sum(1 for _, _, exists in file_nodes_info if exists),
            "existing_file_nodes": [entry for entry in file_nodes_info if entry[2]],
            "missing_file_nodes": [entry for entry in file_nodes_info if not entry[2]]}


def _advance_carto_folder_groups(plan, error=None):
    try:
        return False, plan.throw(error) if error is not None else next(plan)
    except StopIteration as done:
        return True, done.value


class _CartoFolderDiskState:
    """Exclusively owned disk/ignore data; no client, task, cache or callbacks.

    Constructed and used only inside sequential run_carto_cpu calls. The loop
    retains this opaque working-state reference, never invokes its methods.
    """
    def __init__(self, root_path, repo_root_abs):
        self.root_path = root_path
        self.base_repo_root = str(repo_root_abs) if repo_root_abs and os.path.isdir(str(repo_root_abs)) else None
        self.base_folder_root = str(root_path) if root_path and os.path.isdir(str(root_path)) else None
        self.segment_patterns, self.path_patterns, self.ignore_sources = [], [], []
        self.ignore_mtimes = {}
        self.watch_enabled = False
        self.enabled = False
        self.reload_tick = 0
        self.disk_files = {}
        self.ignored_disk_files = 0
        self.walk = None
        self.walk_row = None
        self.disk_scan_performed = False
        self.import_available = False
        self.include_exts = None
        self.ignore_debug_miss_emitted = 0
        self.os_walk_debug_emitted = 0
        start = self.base_folder_root or self.base_repo_root
        try:
            if start and os.path.isdir(start):
                self.watch_enabled = True
                self._load_nexusignore_patterns(start, self.base_repo_root)
                self.enabled = bool(self.segment_patterns or self.path_patterns)
                if self.ignore_sources:
                    log_event("refresh_folder_cartographer_sync: loaded .nexusignore v2 (watch_enabled=True) "
                              f"segment={self.segment_patterns!r} path={self.path_patterns!r} sources={self.ignore_sources!r}", "BEACON")
                try:
                    log_event("refresh_folder_cartographer_sync: nexusignore debug (loaded patterns) "
                              f"base_folder_root={self.base_folder_root!r} base_repo_root={self.base_repo_root!r} "
                              f"sources={self.ignore_sources!r} seg_count={len(self.segment_patterns)} path_count={len(self.path_patterns)}", "BEACON")
                except Exception as exc:  # noqa: BLE001
                    log_event(f"refresh_folder_cartographer_sync: nexusignore debug emit failed: {type(exc).__name__}: {exc}", "BEACON")
        except Exception as exc:  # noqa: BLE001
            log_event("refresh_folder_cartographer_sync: failed to discover .nexusignore patterns (fail-open): "
                      f"{type(exc).__name__}: {exc}", "BEACON")
            self.enabled = self.watch_enabled = False
        try:
            base = self.base_folder_root or self.base_repo_root
            def test_one(path):
                if not path:
                    return "(none)"
                try:
                    ignored, reason = self.is_ignored_path(path)
                    return f"ignored={ignored} reason={reason}"
                except Exception as exc:
                    return f"error={type(exc).__name__}: {exc}"
            log_event("refresh_folder_cartographer_sync: nexusignore debug (tests) "
                      f"test_.venv={test_one(os.path.join(base, '.venv') if base else None)} "
                      f"test_node_modules={test_one(os.path.join(base, 'node_modules') if base else None)}", "BEACON")
        except Exception as exc:  # noqa: BLE001
            log_event(f"refresh_folder_cartographer_sync: nexusignore debug tests emit failed: {type(exc).__name__}: {exc}", "BEACON")

    # @beacon[
    #   id=auto-beacon@refresh_folder_cartographer_sync._discover_nexusignore_sources-g9d4,
    #   role=_CartoFolderDiskState._discover_nexusignore_sources,
    #   slice_labels=ra-logging,ra-carto-jobs,ra-reconcile,nexus--config,nexus-path-resolution-logic,
    #   kind=ast,
    #   comment=Discovers ordered ancestor ignore-file paths inside the exclusively owned off-loop folder disk phase; never reads a task client or cache.,
    # ]
    def _discover_nexusignore_sources(self, start_dir, stop_dir):
        """Ordered inclusive ancestor discovery on this worker's paths only."""
        sources, visited = [], set()
        current = os.path.normpath(start_dir)
        stop = os.path.normcase(os.path.normpath(stop_dir)) if stop_dir else None
        while current and current not in visited:
            visited.add(current)
            path = os.path.join(current, ".nexusignore")
            if os.path.isfile(path):
                sources.append(path)
            if stop and os.path.normcase(current) == stop:
                break
            parent = os.path.dirname(current)
            if not parent or parent == current:
                break
            current = parent
        return sources

    # @beacon[
    #   id=auto-beacon@refresh_folder_cartographer_sync._read_ignore_lines_best_effort-w6p1,
    #   role=_CartoFolderDiskState._read_ignore_lines_best_effort,
    #   slice_labels=ra-carto-jobs,ra-reconcile,nexus--config,
    #   kind=ast,
    #   comment=Retains ordered BOM UTF-8 and UTF-16 decoding attempts for ignore files off-loop; decoding failure remains diagnostic-only.,
    # ]
    def _read_ignore_lines_best_effort(self, path):
        """Retain the common BOM/UTF encodings and diagnostic-only failures."""
        last_error = None
        for encoding in ("utf-8-sig", "utf-8", "utf-16", "utf-16-le", "utf-16-be"):
            try:
                with open(path, encoding=encoding) as stream:
                    return stream.read().splitlines(), encoding
            except Exception as exc:  # noqa: BLE001
                last_error = exc
        if last_error is not None:
            log_event("refresh_folder_cartographer_sync: failed to decode .nexusignore with common encodings "
                      f"file={path!r}: {type(last_error).__name__}: {last_error}", "BEACON")
        return [], None

    # @beacon[
    #   id=auto-beacon@refresh_folder_cartographer_sync._load_nexusignore_patterns-7m1p,
    #   role=_CartoFolderDiskState._load_nexusignore_patterns,
    #   slice_labels=ra-logging,ra-carto-jobs,ra-reconcile,nexus--config,nexus-path-resolution-logic,
    #   kind=ast,
    #   comment=Reads and deduplicates segment versus slash patterns in owned folder disk state off-loop and records the existing source-mtime observations; no shared job state.,
    # ]
    def _load_nexusignore_patterns(self, start_dir, stop_dir):
        """Replace owned pattern/source/mtime data with the same ordered parse."""
        segments, paths = [], []
        sources = self._discover_nexusignore_sources(start_dir, stop_dir)
        for path in sources:
            try:
                lines, encoding = self._read_ignore_lines_best_effort(path)
                if encoding:
                    log_event(f"refresh_folder_cartographer_sync: read .nexusignore file={path!r} encoding={encoding}", "BEACON")
                for raw in lines:
                    pattern = str(raw).strip().lstrip("\ufeff")
                    if not pattern or pattern.startswith("#"):
                        continue
                    pattern = pattern.replace("\\", "/")
                    (paths if "/" in pattern else segments).append(pattern)
            except Exception as exc:  # noqa: BLE001
                log_event("refresh_folder_cartographer_sync: failed to read .nexusignore "
                          f"file={path!r}: {type(exc).__name__}: {exc}", "BEACON")
        self.segment_patterns, self.path_patterns = list(dict.fromkeys(segments)), list(dict.fromkeys(paths))
        self.ignore_sources, self.ignore_mtimes = sources, {}
        for path in sources:
            try:
                self.ignore_mtimes[path] = os.path.getmtime(path) if os.path.exists(path) else None
            except Exception:
                self.ignore_mtimes[path] = None

    def maybe_reload_nexusignore(self, *, force=False):
        """Retain per-call mtime and every-25-call source rediscovery off-loop."""
        if not self.watch_enabled:
            return
        self.reload_tick += 1
        changed = False
        for path in list(self.ignore_sources):
            try:
                mtime = os.path.getmtime(path) if os.path.exists(path) else None
            except Exception:
                mtime = None
            if self.ignore_mtimes.get(path) != mtime:
                changed = True
                break
        start = self.base_folder_root or self.base_repo_root
        sources_changed = False
        if force or self.reload_tick % 25 == 0:
            try:
                if start and os.path.isdir(start):
                    sources_changed = self._discover_nexusignore_sources(start, self.base_repo_root) != self.ignore_sources
            except Exception:
                pass
        if not changed and not sources_changed:
            return
        try:
            if start and os.path.isdir(start):
                self._load_nexusignore_patterns(start, self.base_repo_root)
                self.enabled = bool(self.segment_patterns or self.path_patterns)
                log_event("refresh_folder_cartographer_sync: reloaded .nexusignore v2 patterns "
                          f"segment={self.segment_patterns!r} path={self.path_patterns!r} sources={self.ignore_sources!r}", "BEACON")
        except Exception as exc:  # noqa: BLE001
            log_event("refresh_folder_cartographer_sync: .nexusignore reload failed (keeping prior patterns): "
                      f"{type(exc).__name__}: {exc}", "BEACON")

    # @beacon[
    #   id=auto-beacon@refresh_folder_cartographer_sync._safe_relpath-v3c2,
    #   role=_CartoFolderDiskState._safe_relpath,
    #   slice_labels=ra-logging,ra-carto-jobs,ra-reconcile,nexus--config,nexus-path-resolution-logic,
    #   kind=ast,
    #   comment=Computes the unchanged in-tree commonpath relpath check on owned disk-phase inputs off-loop.,
    # ]
    def _safe_relpath(self, path, base):
        """Keep the commonpath in-tree guard and forward-slash relative path."""
        try:
            if os.path.commonpath([os.path.normcase(os.path.normpath(path)), os.path.normcase(os.path.normpath(base))]) != os.path.normcase(os.path.normpath(base)):
                return None
            return os.path.relpath(path, base).replace("\\", "/")
        except Exception:
            return None

    # @beacon[
    #   id=auto-beacon@refresh_folder_cartographer_sync._match_segment-2f4q,
    #   role=_CartoFolderDiskState._match_segment,
    #   slice_labels=ra-logging,ra-carto-jobs,ra-reconcile,
    #   kind=ast,
    #   comment=Matches existing no-slash ignore patterns in the off-loop owned disk state; __pycache__ remains unconditional.,
    # ]
    def _match_segment(self, segment):
        """Keep unconditional __pycache__ and first matching segment pattern."""
        import fnmatch
        if segment == "__pycache__":
            return "__pycache__"
        return next((pattern for pattern in self.segment_patterns if fnmatch.fnmatch(segment, pattern)), None)

    # @beacon[
    #   id=auto-beacon@refresh_folder_cartographer_sync._match_path-5h8n,
    #   role=_CartoFolderDiskState._match_path,
    #   slice_labels=ra-logging,ra-carto-jobs,ra-reconcile,
    #   kind=ast,
    #   comment=Retains anchored and unanchored slash-pattern matching off-loop without changing pattern precedence or reason strings.,
    # ]
    def _match_path(self, relative, pattern):
        """Keep anchored/unanchored slash matching, without changing precedence."""
        import fnmatch
        relative = relative.lstrip("./")
        if pattern.startswith("/"):
            return fnmatch.fnmatch(relative, pattern.lstrip("/"))
        return fnmatch.fnmatch(relative, pattern) or fnmatch.fnmatch(relative, f"*/{pattern}")

    # @beacon[
    #   id=auto-beacon@refresh_folder_cartographer_sync.is_ignored_path-0r7k,
    #   role=_CartoFolderDiskState.is_ignored_path,
    #   slice_labels=ra-logging,ra-carto-jobs,ra-reconcile,nexus--config,nexus-path-resolution-logic,
    #   kind=ast,
    #   comment=Returns the original segment-before-path ignore decision and reason from owned off-loop disk state; explicit task probes never enter this matcher.,
    # ]
    def is_ignored_path(self, path):
        """Return H's ignored/reason pair from worker-owned patterns and paths."""
        base = os.path.basename(path)
        if base == ".nexusignore":
            return True, "path:.nexusignore"
        if base == "__pycache__":
            return True, "segment:__pycache__"
        if not self.enabled:
            return False, ""
        relatives = []
        for label, root in (("repo_root", self.base_repo_root), ("folder_root", self.base_folder_root)):
            if not root or (label == "folder_root" and root == self.base_repo_root):
                continue
            relative = self._safe_relpath(path, root)
            if relative is not None:
                relatives.append((label, relative))
                if os.path.isdir(path) and not relative.endswith("/"):
                    relatives.append((label, relative + "/"))
        for label, relative in relatives:
            for segment in [item for item in relative.split("/") if item and item != "."]:
                pattern = self._match_segment(segment)
                if pattern is not None:
                    return True, f"segment:{pattern} base={label} rel={relative}"
        for label, relative in relatives:
            for pattern in self.path_patterns:
                if self._match_path(relative, pattern):
                    return True, f"path:{pattern} base={label} rel={relative}"
        if (base in {".venv", "node_modules", "site-packages"} and self.ignore_debug_miss_emitted < 10
                and any(pattern in self.segment_patterns for pattern in {".venv", "node_modules", "site-packages"})):
            self.ignore_debug_miss_emitted += 1
            try:
                log_event("refresh_folder_cartographer_sync: nexusignore debug (MISS) "
                          f"abs={path!r} base_name={base!r} base_repo_root={self.base_repo_root!r} "
                          f"base_folder_root={self.base_folder_root!r} rels={relatives!r} "
                          f"seg_has_venv={'.venv' in self.segment_patterns} seg_has_node_modules={'node_modules' in self.segment_patterns} "
                          f"seg_has_site_packages={'site-packages' in self.segment_patterns}", "BEACON")
            except Exception as exc:  # noqa: BLE001
                log_event(f"refresh_folder_cartographer_sync: nexusignore debug (MISS) emit failed: {type(exc).__name__}: {exc}", "BEACON")
        return False, ""


# @beacon[
#   id=carto-runtime@scan-folder-disk,
#   slice_labels=ra-carto-jobs,ra-reconcile,nexus-path-resolution-logic,
#   kind=ast,
#   comment=Owns ignore reload whitelist and one ordered filesystem-walk decision off-loop on private disk state; separates next-row from processing so real cancel probes remain on-loop before that row is consumed and closes the exact iterator through a joined phase.,
# ]
def _scan_carto_folder_disk(operation, state=None, **values):
    if operation == "initialize":
        return _CartoFolderDiskState(values["root_path"], values["repo_root_abs"])
    if operation == "existing":
        try:
            state.maybe_reload_nexusignore()
        except Exception:
            pass
        try:
            return state.is_ignored_path(values["source_path"])
        except Exception:
            return False, ""
    if operation == "start":
        try:
            _import_cartographer_module()
            state.import_available = True
        except Exception as exc:  # noqa: BLE001
            log_event(f"refresh_folder_cartographer_sync: failed to import nexus_map_codebase: {exc}", "BEACON")
        try:
            project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
            path = os.path.join(project_root, "Components", "cartographer_whitelist.txt")
            if os.path.isfile(path):
                extensions = set()
                with open(path, encoding="utf-8") as stream:
                    for raw in stream:
                        text = raw.strip()
                        if text and not text.startswith("#"):
                            extensions.add((text if text.startswith(".") else "." + text).lower())
                if extensions:
                    state.include_exts = extensions
        except Exception as exc:  # noqa: BLE001
            log_event(f"refresh_folder_cartographer_sync: failed to load Cartographer whitelist: {exc}", "BEACON")
        try:
            state.maybe_reload_nexusignore(force=True)
        except Exception:
            pass
        state.walk = os.walk(state.root_path)
        return None
    if operation == "next":
        try:
            state.walk_row = next(state.walk)
            return True
        except StopIteration:
            state.disk_scan_performed = True
            return False
    if operation == "row":
        directory, directories, files = state.walk_row
        try:
            state.maybe_reload_nexusignore()
        except Exception:
            pass
        if state.os_walk_debug_emitted < 3 and ".venv" in directories:
            state.os_walk_debug_emitted += 1
            try:
                path = os.path.join(directory, ".venv")
                try:
                    ignored, reason = state.is_ignored_path(path)
                except Exception as exc:
                    ignored, reason = False, f"error={type(exc).__name__}: {exc}"
                log_event("refresh_folder_cartographer_sync: nexusignore debug (os.walk) "
                          f"dirpath={directory!r} has_.venv=True ignored={ignored} reason={reason}", "BEACON")
            except Exception:
                pass
        kept = []
        for name in list(directories):
            try:
                ignored, _ = state.is_ignored_path(os.path.join(directory, name))
            except Exception:
                ignored = False
            if not ignored:
                kept.append(name)
        directories[:] = kept
        for name in files:
            if name == ".nexusignore":
                continue
            path = os.path.join(directory, name)
            try:
                ignored, reason = state.is_ignored_path(path)
            except Exception:
                ignored, reason = False, ""
            if ignored:
                state.ignored_disk_files += 1
                log_event("refresh_folder_cartographer_sync: disk scan skip ignored file "
                          f'abs="{path}" reason="{reason}"', "BEACON")
                continue
            extension = os.path.splitext(name)[1].lower()
            if state.include_exts and extension not in state.include_exts:
                continue
            state.disk_files[os.path.normcase(os.path.normpath(path))] = path
        return None
    if operation == "close":
        if state.walk is not None:
            close = getattr(state.walk, "close", None)
            if close is not None:
                close()
            state.walk = None
        state.walk_row = None
        return None
    if operation == "summary":
        return {"disk_scan_performed": values.get("performed", state.disk_scan_performed), "disk_files": state.disk_files,
                "ignore_sources": list(state.ignore_sources), "ignored_disk_files": state.ignored_disk_files,
                "import_available": state.import_available}
    raise ValueError(f"Unknown folder disk operation: {operation}")


def _compute_folder_relpath(nid, node_by_id, parent_of, folder_node_id):
    segments, visited_ids = [], set()
    current = nid
    while current and current not in visited_ids:
        visited_ids.add(current)
        if current == str(folder_node_id):
            break
        node_local = node_by_id.get(current)
        if not node_local:
            return None
        if _carto_folder_node(node_local):
            folder_seg = None
            note_here = node_local.get("note") or node_local.get("no") or ""
            if isinstance(note_here, str) and note_here.strip():
                header_here = _extract_path_header_from_note(note_here)
                if header_here and header_here[0] == "Path":
                    raw_val_here = _cleanse_cartographer_path_value(header_here[1]) or ""
                    if (raw_val_here and not _looks_absolute_path(raw_val_here)
                            and "/" not in raw_val_here and "\\" not in raw_val_here and ":" not in raw_val_here):
                        folder_seg = raw_val_here
            if not folder_seg:
                raw_name = str(node_local.get("name") or "")
                txt = raw_name
                while txt and not txt[0].isalnum():
                    txt = txt[1:]
                base = txt.strip() or raw_name.strip()
                _cosmetic_marker_cps = CARTOGRAPHER_COSMETIC_SUFFIX_FIRST_CODEPOINTS
                _cut_base = base
                for _i, _ch in enumerate(_cut_base):
                    if _ch == "#" or _ch in _cosmetic_marker_cps:
                        _cut_base = _cut_base[:_i].rstrip()
                        break
                folder_seg = _cut_base
            if folder_seg:
                segments.append(folder_seg)
        parent_id_local = parent_of.get(current)
        if not parent_id_local:
            return None
        current = parent_id_local
    segments.reverse()
    return os.path.join(*segments) if segments else ""


def _plan_carto_folder_creation(disk_files, present_files, node_by_id, parent_of, folder_node_id, root_path):
    only_on_disk = set(disk_files) - present_files
    folders = {"": str(folder_node_id)}
    for node_id, node in node_by_id.items():
        if _carto_folder_node(node):
            relative = _compute_folder_relpath(node_id, node_by_id, parent_of, folder_node_id)
            if relative is not None and relative not in folders:
                folders[relative] = node_id
    candidates = []
    for key in sorted(only_on_disk):
        path = disk_files.get(key)
        if not path:
            continue
        try:
            relative = os.path.relpath(path, root_path)
        except ValueError:
            continue
        parts = [part for part in relative.split(os.sep) if part]
        if parts:
            candidates.append((path, parts[:-1]))
    return {"only_on_disk": only_on_disk, "folders": folders, "candidates": candidates}


def _format_carto_folder_note(folder_path, root_path):
    try:
        return _import_cartographer_module().format_file_note(folder_path, line_count=None, sha1=None, repo_root=root_path)
    except Exception:
        return f"Path: {folder_path}"


def _carto_folder_child_exists(children, file_path):
    target = os.path.basename(str(file_path).rstrip("\\/"))
    if target:
        for child in children:
            if _carto_folder_node(child):
                continue
            name, note = str(child.get("name") or ""), child.get("note") or child.get("no") or ""
            if isinstance(note, str):
                header = _extract_path_header_from_note(note)
                if header and header[0] == "Path" and (_cleanse_cartographer_path_value(header[1]) or "") == target:
                    return True
            if target in name:
                return True
    return False


def _carto_creation_values(node):
    return {"name": str(node.get("name") or "").strip() or "...", "note": node.get("note"),
            "layout_mode": (node.get("data") or {}).get("layoutMode"), "children": node.get("children") or []}


def _merge_carto_folder_warnings(warnings, more):
    return warnings + more


def _carto_folder_display_path(file_id, nodes_by_id):
    try:
        relative, _ = resolve_cartographer_file_relpath(file_node_id=str(file_id), nodes_by_id=nodes_by_id)
        return relative
    except Exception as exc:  # noqa: BLE001
        log_event(f"_resolve_carto_file_relpath_for_progress: could not resolve relpath for {file_id}: {exc}", "CARTO")
        return None


def _carto_folder_segment_values(current_rel, segment, root_path, folders):
    relative = segment if not current_rel else os.path.join(current_rel, segment)
    folder_id = folders.get(relative)
    return {"relative": relative, "folder_id": folder_id,
            "name": f"📂 {segment}",
            "note": None if folder_id else _format_carto_folder_note(os.path.join(root_path, relative), root_path)}


def _index_carto_export_nodes(all_nodes):
    return {str(node.get("id")): node for node in all_nodes if node.get("id")}


# @beacon[
#   id=carto-runtime@apply-beacon-from-node-data,
#   slice_labels=ra-carto-jobs,ra-reconcile,beacon-writeback,
#   kind=ast,
#   comment=Runs the disk-only resolver and language writer on owned data then classifies explicit satisfied noops; an optional owned receipt holder retains the real returned result before the CPU cancellation checkpoint without a client task callback or second write.,
# ]
def _apply_beacon_from_node_data(nodes_by_id, node_id, name, note, receipt_holder=None):
    """Disk-only writer with R7 classification; never holds a client.

    Only explicit already-satisfied/safely-absent noops succeed. Preserve the
    raw writer success and all diagnostics alongside that classification.
    A caller-owned plain holder carries that same result across a cancellation
    checkpoint after this joined worker has finished; it is not another writer.
    """
    wf_node = nodes_by_id.get(str(node_id))
    if not wf_node:
        raise NetworkError(f"update_beacon_from_node: node {node_id!r} not found in /nodes-export cache")

    cached_note = wf_node.get("note")
    if cached_note is None:
        cached_note = wf_node.get("no")
    virtual_note = str(note if note is not None else (cached_note if cached_note is not None else ""))
    if _is_carto_virtual_group_note(virtual_note):
        return {
            "success": True, "changed": False, "noop": True,
            "reason": "virtual_group_noop", "node_id": str(node_id),
            "message": "This is a Cartographer virtual group. Edit the @carto-group marker in source to rename or remove it.",
        }

    _target = _resolve_beacon_target_from_cache(nodes_by_id, node_id)
    if not _target.get("success"):
        raise NetworkError(f"update_beacon_from_node: {_target.get('error')}")
    file_node = _target["file_node"]
    source_path = _target["source_path"]
    ext = _target["ext"]
    cartographer = _target["cartographer"]
    helper = (
        getattr(cartographer, _BEACON_LANGUAGE_HELPER_NAME[_target["language"]], None)
        if _target["language"] else None
    )
    if helper is None:
        return {"success": False, "reason": "unsupported_extension", "source_path": source_path,
                "node_id": node_id, "ext": ext}
    log_event(
        f"update_beacon_from_node dispatch (node_id={node_id}, "
        f"source_path={source_path!r}, ext={ext}, name={name!r})", "BEACON",
    )

    # Option C is unchanged: only Markdown accepts the current snapshot's
    # priority-ordered same-name sibling ordinal; other helpers get no keyword.
    try:
        if ext in {".md", ".markdown"}:
            md_occurrence = _compute_same_name_sibling_ordinal(nodes_by_id, wf_node)
            result = helper(source_path, name, note, occurrence=md_occurrence)
        else:
            result = helper(source_path, name, note)
    except Exception as e:  # noqa: BLE001
        raise NetworkError(f"update_beacon_from_node: helper failed for {source_path!r}: {e}") from e
    if not isinstance(result, dict):
        result = {"raw_result": result}
    from ..beacon_refresh_support import beacon_legacy_outcome
    result = beacon_legacy_outcome(result)
    result.setdefault("node_id", node_id)
    result.setdefault("source_path", source_path)
    if receipt_holder is not None:
        receipt_holder["result"] = result
    log_event(
        "update_beacon_from_node helper_result "
        f"(op={result.get('operation')}, "
        f"lang={result.get('language')}, "
        f"beacon_id={result.get('beacon_id')!r}, "
        f"ast_qualname={result.get('ast_qualname')!r}, "
        f"tags={result.get('tags')})", "BEACON",
    )
    try:
        op = result.get("operation")
        lang = result.get("language") or "unknown"
        beacon_id_from_helper = result.get("beacon_id")
        base_name_logged = result.get("base_name") or name
        log_event(
            f"update_beacon_from_node done (op={op}, lang={lang}, node_id={node_id}, "
            f"name={base_name_logged!r}, beacon_id={beacon_id_from_helper!r})", "BEACON",
        )
    except Exception:
        pass  # Logging must never interfere with tool behavior, as in H.
    return result





class WorkFlowyClientNexus(WorkFlowyClientEtch):
    """NEXUS pipeline operations - extends Etch."""

    def _get_nexus_dir(self, nexus_tag: str) -> str:
        """Resolve base directory for a CORINTHIAN NEXUS run."""
        base_dir = get_nexus_runs_base_dir()
        if not base_dir.exists():
            raise NetworkError(
                "No NEXUS runs directory; run nexus_scry/nexus_glimpse first"
            )

        candidates: list[Path] = []
        suffix = f"__{nexus_tag}"
        for child in base_dir.iterdir():
            if not child.is_dir():
                continue
            name = child.name
            if name == nexus_tag or name.endswith(suffix):
                candidates.append(child)

        if not candidates:
            raise NetworkError(
                f"No NEXUS run for tag '{nexus_tag}'. Run nexus_scry/nexus_glimpse first."
            )

        chosen = sorted(candidates, key=lambda p: p.name)[-1]
        return str(chosen)

    # CORE V1 KEEPER:
    # This is part of the most showable public surface: GLIMPSE, SCRY, and
    # token-efficient Cartographer snippet targeting. Preserve both UUID-based
    # and symbol-based flows, including heuristic fallbacks.
    # @beacon[
    #   id=ncv1@glimpse-snippet-surface,
    #   role=core keeper: glimpse-scry plus cartographer snippet resolution surface,
    #   slice_labels=nexus-portability,nexus-core-v1,
    #   kind=span,
    #   show_span=false,
    # ]
    # @beacon[
    #   id=auto-beacon@WorkFlowyClientNexus.workflowy_glimpse-yqpd,
    #   role=_strip_cartographer_metadata_from_note_for_preview(note: str),
    #   slice_labels=nexus--md-preview,
    #   kind=ast,
    #   comment=Formatter over the ONE note parse (parse_cartographer_note_for_preview, U1 §5.3): strips MD_PATH/AST_QUALNAME/BEACON blocks and re-emits the block's comment as a 'comment: X' line, byte-identical to the pre-split loop (pinned by tests/test_repository_view_stripper_characterization.py); the repository view reads labels/comment/body parts from the same parse. Chain 1 r1 (W3): source-authored identity-shaped body items (ast_qualname_body/md_path_body/beacon_body) keep today's baseline output too -- dropped, or their comment re-emitted -- so the off-mode render of a docstring example is unchanged; only the repository projection retains them. Chain 1 r2 (WO [ap:4Q3LQV] W2): the parse's body boundary moved earlier (the generated prefix's '---' terminator), which flips no consumed line -- this formatter's output is byte-identical for every input, both settings.,
    # ]
    @staticmethod
    def _strip_cartographer_metadata_from_note_for_preview(
        note: str,
        *,
        preserve_beacon_comment: bool = True,
    ) -> str:
        """Remove Cartographer metadata blocks from a note for GLIMPSE preview only.

        This is a display/token-saving transform. It must never be used for
        terrain/source JSON, disk writes, or Workflowy mutations. The goal is
        to let large GLIMPSE context slices hide generated metadata like
        MD_PATH, AST_QUALNAME, and BEACON (...) blocks while preserving
        human-authored prose below those blocks.

        When *preserve_beacon_comment* is True (the default), the ``comment:``
        (or ``comments:``) field from any stripped BEACON block is emitted as
        a ``comment: <value>`` line in the returned note body, so the beacon
        comment survives as visible context in Markdown preview renders.
        Callers that need the old metadata-free output for structural
        inspection (e.g. the full/UUID preview tree) may pass ``False``.

        SPAN TEXT used to be stripped here too on the theory that span payloads
        could be the biggest token sink in compact previews. That was a
        theoretical claim, not an empirical one: it was generic source-code
        intuition, not based on a specific real GLIMPSE. May 2026 empirical
        check on a Markdown / 99-file Historic Arc slice showed zero size
        delta from removing SPAN TEXT. On a source-code span-heavy slice the
        delta was substantial, but Dan's actual desired use of the Markdown
        preview path (including source-code beacon slices) DOES want SPAN TEXT
        visible. Stripping it broke the very thing Dan was iterating on.
        Decision: SPAN TEXT is treated as content, not metadata. It is
        preserved by this helper.

        U1 (MasterSpec §5.3): the identity-block loop itself was SPLIT (moved,
        not copied) into the module-level :func:`parse_cartographer_note_for_preview`;
        this method is now a FORMATTER over that one parse. Output is
        byte-identical to the previous in-line loop for every input (pinned by
        tests/test_repository_view_stripper_characterization.py), and the
        repository view reads its labels / comment / body parts from the same
        parse instead of a second one.
        """
        items = parse_cartographer_note_for_preview(note)

        out: list[str] = []
        for kind, payload in items:
            if kind == "line":
                out.append(payload)
            elif kind in ("md_path", "md_path_body", "ast_qualname_body"):
                # Generated blocks and source-authored body examples alike:
                # the legacy preview never prints them (Chain 1 r1, W3 keeps
                # this output byte-identical; the repository projection, not
                # this formatter, retains the body-example text).
                continue
            else:  # beacon record (generated, or a source-authored example)
                if preserve_beacon_comment:
                    value = payload.get("comment")
                    if value:
                        out.append(f"comment: {value}")
        # Trim only outer blank lines created by stripping metadata.
        while out and not out[0].strip():
            out.pop(0)
        while out and not out[-1].strip():
            out.pop()
        return "\n".join(out)

    @staticmethod
    # @beacon[
    #   id=auto-beacon@WorkFlowyClientNexus._strip_workflowy_dom_markup_for_preview-9582,
    #   role=WorkFlowyClientNexus._strip_workflowy_dom_markup_for_preview,
    #   slice_labels=nexus--md-preview,
    #   kind=ast,
    # ]
    def _strip_workflowy_dom_markup_for_preview(
        text: str,
        *,
        unescape_entities: bool = True,
    ) -> str:
        """Convert Workflowy DOM-only preview markup to readable text.

        GLIMPSE WebSocket extraction can receive Workflowy's rendered HTML for
        tag pills (e.g. <span class="contentTag ...">#<span ...>tag</span>).
        In previews those spans are extremely noisy. Strip the Workflowy DOM
        wrappers while preserving meaningful text.

        Safety / formatting policy:
        - Workflowy tag-pill spans are replaced by their ``data-val`` (``#foo``,
          ``###``, ``@beacon``, etc.).
        - Bold/italic/code formatting tags are preserved as simple HTML tags
          (``<b>``, ``<strong>``, ``<i>``, ``<em>``, ``<code>``), because
          Workflowy can store Markdown-style bold/italic/inline-code as
          rendered HTML wrappers and Dan wants that formatting retained in
          previews.
        - Other literal HTML tags are stripped as DOM presentation wrappers.
        - ``unescape_entities`` defaults to True to match historical Markdown
          preview behavior. Bracketed/tree previews can pass False so legitimate
          source text encoded as ``&lt;...&gt;`` is not turned into live HTML.
        """
        if not isinstance(text, str) or not text:
            return ""
        import html as _html
        import re as _re

        s = text

        # Replace full Workflowy tag-pill spans with the canonical data-val.
        # This handles nested contentTagText/contentTagNub spans without trying
        # to parse arbitrary HTML. It is intentionally specific to Workflowy's
        # generated tag-pill DOM shape.
        content_tag_re = _re.compile(
            r"<span\b(?=[^>]*\bclass=[\"'][^\"']*\bcontentTag\b)[^>]*"
            r"\bdata-val=[\"']([^\"']*)[\"'][^>]*>.*?"
            r"<span\b(?=[^>]*\bclass=[\"'][^\"']*\bcontentTagNub\b)[^>]*>\s*</span>\s*</span>",
            _re.IGNORECASE | _re.DOTALL,
        )
        s = content_tag_re.sub(lambda m: _html.unescape(m.group(1)), s)

        allowed_format_tags = {"b", "strong", "i", "em", "code"}

        def _strip_or_preserve_tag(match: Any) -> str:
            raw = match.group(0)
            tag = (match.group(1) or "").lower()
            if tag in allowed_format_tags:
                closing = raw.startswith("</")
                return f"</{tag}>" if closing else f"<{tag}>"
            return ""

        # Strip remaining HTML tags, but preserve simple bold/italic tags.
        s = _re.sub(r"</?([A-Za-z][\w:-]*)\b[^>]*>", _strip_or_preserve_tag, s)
        return _html.unescape(s) if unescape_entities else s

    @staticmethod
    # @beacon[
    #   id=carto-rev-md-preview@fence-structural-hazards,
    #   slice_labels=nexus--md-preview,
    #   kind=ast,
    #   comment=Hazard-fence literal heading-like body lines (^ {0,3}#{1,64} + ws/eol) in the structural branch of the markdown-preview walk so a note's '#'/'##' line (e.g. a source-file '#'-comment) cannot masquerade as a real heading and corrupt the fused hierarchy. Fence-aware (respects existing fences), start-of-line #tags left alone, dynamic backtick fence length. This is the §5 source-comment-fencing keeper.,
    # ]
    def _fence_structural_markdown_note_hazards_for_preview(note: str) -> str:
        """Fence literal heading-like lines in structural Markdown previews.

        This is ONLY for the structural fallback path of as_markdown GLIMPSE
        (ordinary Workflowy trees with no Markdown Cartographer mapping). In
        that mode, node names become Markdown headings by Workflowy depth, while
        node notes are emitted as body text. If a note body contains a literal
        line like ``# example`` or ``## example``, a Markdown renderer would
        mistake that body line for a real heading and corrupt the displayed
        hierarchy. To avoid that, wrap contiguous heading-like body lines in a
        small text code fence.

        We intentionally require the Markdown-heading shape ``^ {0,3}#{1,64}``
        followed by whitespace or end-of-line, so start-of-line tags like
        ``#tag`` are left alone. Existing fenced code blocks are respected: a
        heading-like line already inside a user-authored fence is not touched.
        The wrapper fence is dynamic: it uses one more backtick than the longest
        backtick run inside the wrapped block, with a minimum of three.
        """
        if not isinstance(note, str) or not note:
            return ""

        import re as _re

        lines = note.splitlines()
        out: list[str] = []
        i = 0
        n = len(lines)
        in_fence = False
        fence_char: str | None = None
        fence_len = 0

        fence_re = _re.compile(r"^ {0,3}(`{3,}|~{3,})")
        heading_like_re = _re.compile(r"^ {0,3}#{1,64}(?:\s|$)")

        def choose_backtick_fence(block_lines: list[str]) -> str:
            max_run = 0
            for line in block_lines:
                for m in _re.finditer(r"`+", line):
                    max_run = max(max_run, len(m.group(0)))
            return "`" * max(3, max_run + 1)

        while i < n:
            line = lines[i]
            stripped_probe = line.rstrip()

            # Respect existing fenced code blocks. We use a best-effort CommonMark-ish
            # toggle: opening/closing fences may be indented up to three spaces; a
            # closing fence must use the same char and at least the opening length.
            m_fence = fence_re.match(stripped_probe)
            if m_fence:
                marker = m_fence.group(1)
                marker_char = marker[0]
                marker_len = len(marker)
                if not in_fence:
                    in_fence = True
                    fence_char = marker_char
                    fence_len = marker_len
                elif marker_char == fence_char and marker_len >= fence_len:
                    in_fence = False
                    fence_char = None
                    fence_len = 0
                out.append(line)
                i += 1
                continue

            if in_fence or not heading_like_re.match(line):
                out.append(line)
                i += 1
                continue

            # Found one or more contiguous dangerous body lines. Fence just that
            # run, not the whole note or paragraph, to keep narrative content readable.
            start = i
            while i < n:
                candidate = lines[i]
                if fence_re.match(candidate.rstrip()):
                    break
                if not heading_like_re.match(candidate):
                    break
                i += 1
            run = lines[start:i]
            fence = choose_backtick_fence(run)
            out.append(f"{fence}text")
            out.extend(run)
            out.append(fence)

        return "\n".join(out)

    @classmethod
    # @beacon[
    #   id=auto-beacon@WorkFlowyClientNexus._strip_cartographer_metadata_from_tree_for_preview-l13j,
    #   role=WorkFlowyClientNexus._strip_cartographer_metadata_from_tree_for_preview,
    #   slice_labels=nexus--md-preview,
    #   kind=ast,
    # ]
    def _strip_cartographer_metadata_from_tree_for_preview(cls, node: dict[str, Any]) -> None:
        if not isinstance(node, dict):
            return
        name = node.get("name")
        if isinstance(name, str) and name:
            node["name"] = cls._strip_workflowy_dom_markup_for_preview(name)
        note = node.get("note")
        if isinstance(note, str) and note:
            node["note"] = cls._strip_cartographer_metadata_from_note_for_preview(note)
        for child in node.get("children") or []:
            if isinstance(child, dict):
                cls._strip_cartographer_metadata_from_tree_for_preview(child)

    @classmethod
    # @beacon[
    #   id=auto-beacon@WorkFlowyClientNexus._md_depth_from_note_for_preview-l063,
    #   role=WorkFlowyClientNexus._md_depth_from_note_for_preview,
    #   slice_labels=nexus--md-preview,glimpse-render,
    #   kind=ast,
    # ]
    def _md_depth_from_note_for_preview(cls, note: str) -> int | None:
        r"""Return final MD_PATH heading depth from a Cartographer note, if any.

        Bug fix (Dan, May 2026): the WebSocket extractor delivers Markdown
        heading prefixes ``##``, ``###``, ``####`` (and deeper) wrapped in
        Workflowy's tag-pill HTML, e.g.::

            <span class="contentTag explosive" title="Filter ##"
                  data-val="##">#<span class="contentTagText">#</span>
                  <span class="contentTagNub"></span></span> Heading text

        because Workflowy's GUI treats any ``#word`` token as a tag pill,
        and that includes the leading ``##``/``###``/``####`` prefixes of
        Markdown headings inside cached MD_PATH blocks. The depth-counting
        regex ``^(#+)\s+`` only matched the *first* MD_PATH line (depth 1,
        which is delivered as a plain ``# `` because ``# `` followed by a
        space + non-tag text is not tag-pill-wrapped); every deeper line
        started with ``<`` instead of ``#`` and silently failed the regex.
        Result: every visible Markdown node returned depth=1, so the
        ``preview_markdown`` renderer's semantic-rebase formula
        ``(md_depth - min_depth) + 1`` collapsed everything to a single
        ``#`` heading level.

        Fix: strip Workflowy DOM markup from each MD_PATH line *before*
        applying the depth regex, so all heading levels are correctly
        recovered regardless of tag-pill wrapping.
        """
        if not isinstance(note, str):
            return None
        import re as _re

        lines = note.splitlines()
        first_line_index: int | None = None
        for idx, line in enumerate(lines):
            if line.strip():
                first_line_index = idx
                break

        if first_line_index is None:
            return None

        # Only generated Cartographer Markdown-heading nodes count for semantic
        # GLIMPSE rendering. Their note begins with a canonical MD_PATH block.
        # Do not scan arbitrary note prose: documentation/examples may quote an
        # MD_PATH block inside a fenced code block, and that must not flip the
        # whole preview into semantic Markdown mode.
        first_line = lines[first_line_index].strip()
        if first_line != "MD_PATH:":
            return None

        last_depth: int | None = None
        for line in lines[first_line_index + 1:]:
            stripped = line.strip()
            if stripped == "---":
                break
            # Recover literal '#' chars hidden inside Workflowy tag-pill
            # <span> markup before counting heading depth.
            cleaned = cls._strip_workflowy_dom_markup_for_preview(stripped).strip()
            m = _re.match(r"^(#+)\s+", cleaned)
            if m:
                last_depth = len(m.group(1))
        return last_depth

    @staticmethod
    # @beacon[
    #   id=auto-beacon@WorkFlowyClientNexus._is_markdown_heading_reset_sentinel,
    #   slice_labels=nexus--md-preview,
    #   kind=ast,
    #   comment=MARKDOWN heading-level reset sentinel detector for the unified markdown-preview walk; leading token == 'MARKDOWN' (all caps, ':'/'-'/ws delimited) after left/right decoration strip. Sole renderer (the JS twin was deleted July 2026),
    # ]
    def _is_markdown_heading_reset_sentinel(name: str) -> bool:
        """Return True when a non-Markdown node is a MARKDOWN reset sentinel.

        A structural (non-Markdown) node acts as a heading-level reset anchor
        when its leading token is exactly ``MARKDOWN`` (all caps,
        case-SENSITIVE). When such a node is encountered in a structural run,
        the node itself renders at H1 and its descendants re-anchor so they
        restart at H1 beneath it (nearest-enclosing sentinel wins). This is the
        manual escape hatch that lets a deeply-nested pure-Workflowy subtree
        avoid drifting to H7+; without a sentinel ancestor a structural run is
        rendered at its natural (possibly deep) relative depth, by design.

        Normalization before the test (this server-side detector is the SOLE
        implementation; the former in-browser JS twin
        ``isMarkdownHeadingResetSentinel`` was deleted in the July 2026
        sole-renderer cleanup):
          1. Left-strip leading emoji / non-alphanumeric decoration.
          2. Right-strip the trailing region of interleaved ``#tags`` and
             standalone emoji (including the trident).
          3. The leading token is the run of chars up to the first DELIMITER,
             where a delimiter is whitespace, ``:`` or ``-`` (or end-of-string).
          4. Match iff that leading token == ``MARKDOWN`` (exact, all caps).

        So ``MARKDOWN``, ``MARKDOWN: foo``, ``MARKDOWN - foo``,
        ``MARKDOWN-reset`` all match; ``Markdown``, ``MARKDOWNS``,
        ``markdown notes`` do not.

        Callers MUST pass a name that has already been through
        ``_strip_workflowy_dom_markup_for_preview`` so tag-pill HTML is gone
        and the trident is a literal glyph.
        """
        if not isinstance(name, str) or not name:
            return False
        import re as _re

        s = name.strip()
        if not s:
            return False
        # Left-strip leading decoration (emoji, bullets, etc.), mirroring
        # _segment_from_node_name's leading strip.
        while s and (not s[0].isalnum()) and s[0] not in "._/\\-_":
            s = s[1:].lstrip()
        if not s:
            return False
        # Right-strip trailing tag/emoji region: split on whitespace and drop
        # trailing tokens that are #tags or standalone non-alphanumeric tokens
        # (emoji / trident / bullets).
        tokens = s.split()
        region_start = len(tokens)
        for i in range(len(tokens) - 1, -1, -1):
            t = tokens[i]
            if t.startswith("#") or not any(ch.isalnum() for ch in t):
                region_start = i
            else:
                break
        base = " ".join(tokens[:region_start]).strip()
        if not base:
            return False
        # Leading token: chars up to the first delimiter (whitespace, ':' or
        # '-', or end-of-string).
        m = _re.match(r"^([^\s:\-]+)", base)
        lead = m.group(1) if m else base
        return lead == "MARKDOWN"

    @classmethod
    # @beacon[
    #   id=glimpse-path@_build_abs_path_map_for_preview,
    #   slice_labels=nexus--md-preview,nexus-path-resolution-logic,
    #   kind=ast,
    #   comment=Build a flat {uuid: abs_path} map for Cartographer FILE/FOLDER/ROOT nodes in a GLIMPSE preview tree, used by FULL (UUID/JSON) mode to surface on-disk paths inline. Resolves via resolve_cartographer_path_from_node over shadow copies (synthesized parent_id); never mutates the source tree,
    # ]
    def _build_abs_path_map_for_preview(
        cls,
        nodes: list[dict[str, Any]] | None,
    ) -> dict[str, str]:
        """Resolve absolute on-disk paths for every file/folder/root node.

        Walks the preview tree building a flat ``nodes_by_id`` of SHADOW
        copies (each carrying a synthesized ``parent_id``) exactly like
        ``_build_markdown_preview_from_tree`` does, then calls
        ``resolve_cartographer_path_from_node`` for each node whose note
        carries a Cartographer ``Path:``/``Root:`` header. Returns
        ``{uuid: abs_path}`` for the nodes that resolve. Best-effort: a node
        whose path cannot be resolved is simply omitted (no exception
        propagates). Pure read — the source ``nodes`` are never mutated
        (only shadow copies get a synthesized ``parent_id``).
        """
        if not nodes:
            return {}
        nodes_by_id: dict[str, dict[str, Any]] = {}
        path_node_ids: list[str] = []

        def collect(node_list: list[dict[str, Any]] | None, parent_id: str | None) -> None:
            for node in node_list or []:
                if not isinstance(node, dict):
                    continue
                nid = str(node.get("id") or node.get("uuid") or "")
                if nid:
                    shadow = dict(node)
                    shadow["parent_id"] = parent_id
                    nodes_by_id[nid] = shadow
                    if parse_path_or_root_from_note(str(node.get("note") or "")):
                        path_node_ids.append(nid)
                collect(node.get("children") or [], parent_id=nid or parent_id)

        collect(nodes, None)

        abs_map: dict[str, str] = {}
        for nid in path_node_ids:
            try:
                resolved = resolve_cartographer_path_from_node(
                    node_id=nid,
                    nodes_by_id=nodes_by_id,
                )
                ap = resolved.get("abs_path")
                if isinstance(ap, str) and ap:
                    abs_map[nid] = ap
            except Exception:
                # Best-effort: unresolved nodes are simply omitted.
                continue
        return abs_map

    @classmethod
    # @beacon[
    #   id=carto-rev-md-preview@compute-rebase-policy-for-forest,
    #   slice_labels=nexus--md-preview,
    #   kind=ast,
    #   comment=Phase 0.5 Step 4 (ap:EXECLDG) rebase-baseline PRODUCER: precompute the per-file / per-heading H1 rebase baseline for a forest ONCE, keyed by the RENDER-FOREST _index_path (same coordinate system _build_markdown_preview_from_tree / _iter_markdown_focus_rows use -- (top_index,) seed, index_path+(ci,) per child, ALL children incl. sentinels enumerated). Records _min_md_depth_in_subtree(node) at every node the composer's two rebase call-sites query -- a Cartographer file/folder/root node (parse_path_or_root_from_note) OR an md-heading node (_md_depth_from_note_for_preview>0) -- but ONLY when that shallowest depth is a REAL int, so a source/no-md-heading subtree stores NO entry and the composer's inline-None fallback matches byte-for-byte (no None-value vs absent-key ambiguity). Computed from the UNPRUNED document_forest so a later focus prune cannot shift the shallowest-visible depth (hazard-b immune by construction, v3.3 #2 covers BOTH root kinds). Returns a frozen RenderPolicy carrying ONLY the rebase map (body-suppression sets stay empty until Steps 6/7). Pure/read-only; the input forest is never mutated.,
    # ]
    def _compute_rebase_policy_for_forest(
        cls, nodes: list[dict[str, Any]] | None
    ) -> Any:
        """Precompute the render-forest-keyed rebase baseline for ``nodes``.

        Step-4 (ap:EXECLDG) rebase relocation PRODUCER. Walks ``nodes`` in the
        composer's exact render-forest ``index_path`` coordinate system and, at
        every node the composer would query for a rebase baseline -- a
        Cartographer file/folder/root node OR an md-heading node -- records the
        shallowest MD_PATH depth of that node's subtree
        (``_min_md_depth_in_subtree``) keyed by the node's ``index_path``
        tuple. Only REAL (non-``None``) baselines are stored, so the composer's
        inline ``None`` fallback for a no-md-heading (source-file) subtree is
        preserved with no ambiguity between an absent key and a ``None`` value.

        Returns a frozen ``RenderPolicy`` carrying ONLY
        ``rebase_by_render_key`` (the body-suppression sets remain empty in
        Step 4 -- they are populated by the focus/deprecated materializer in
        Steps 6/7). Computing from the UNPRUNED forest is the whole point: a
        focus prune that later removes off-path sibling headings cannot change
        a baseline already fixed here.

        Pure / read-only: the input forest and its node dicts are never
        mutated. Duck-typed return (``Any``) mirrors the composer's own
        lazy-import avoidance of a ``cache_render_spec`` import cycle.
        """
        # Lazy import (same cycle-avoidance discipline the module uses for
        # markdown_roundtrip / nexus_map_codebase helpers).
        from ..cache_render_spec import RenderPolicy

        rebase: dict[tuple[int, ...], int] = {}

        # SINGLE-PASS O(N) computation (scaling note, Dan). The composer's
        # inline ``_min_md_depth_in_subtree(node)`` re-walks a node's WHOLE
        # subtree, so naively calling it per file-node/heading would be
        # O(N^2) on a deep heading chain. Instead we do ONE post-order DFS:
        # each node's subtree-min = min(its own md-depth, the mins already
        # computed for its children). Every node is visited exactly once, so
        # the producer is strictly O(N) regardless of nesting depth -- which
        # matters for the large-document / multi-select case (a huge
        # document_forest with deep heading chains). The VALUE at every node
        # is provably identical to _min_md_depth_in_subtree(node) (both are
        # the min md-depth over the same complete descendant set), so render
        # output is byte-for-byte unchanged; only the compute cost drops.
        #
        # Iterative post-order (explicit stack) to avoid Python recursion
        # limits on a very deep tree. ``subtree_min[id(node)]`` accumulates
        # each node's running min as its children report up. We key the
        # scratch map by id() (object identity) purely as an in-pass
        # accumulator; it never escapes this function.
        subtree_min: dict[int, int | None] = {}

        def _own_md_depth(node: dict[str, Any]) -> int | None:
            d = cls._md_depth_from_note_for_preview(str(node.get("note") or ""))
            return d if (isinstance(d, int) and d > 0) else None

        def _combine(a: int | None, b: int | None) -> int | None:
            if a is None:
                return b
            if b is None:
                return a
            return a if a < b else b

        # Post-order walk: push (node, index_path, visited?) frames. On first
        # visit, seed the node's own md-depth and push its children; on the
        # second visit (children done), fold children mins in, then -- if this
        # node is a rebase call-site (file-node OR md-heading) and its
        # subtree-min is a REAL int -- record it keyed by index_path.
        stack: list[tuple[dict[str, Any], tuple[int, ...], bool]] = []
        for _ti, top in enumerate(nodes or []):
            if isinstance(top, dict):
                stack.append((top, (_ti,), False))
        while stack:
            node, index_path, visited = stack.pop()
            if not visited:
                subtree_min[id(node)] = _own_md_depth(node)
                # Re-push self as visited AFTER its children, so children fold
                # up first (LIFO: push self, then children on top).
                stack.append((node, index_path, True))
                for ci, child in enumerate(node.get("children") or []):
                    if isinstance(child, dict):
                        stack.append((child, index_path + (ci,), False))
                continue
            # Second visit: children have folded their mins into subtree_min.
            own = subtree_min.get(id(node))
            for ci, child in enumerate(node.get("children") or []):
                if isinstance(child, dict):
                    own = _combine(own, subtree_min.get(id(child)))
            subtree_min[id(node)] = own
            raw_note = str(node.get("note") or "")
            is_file_node = bool(parse_path_or_root_from_note(raw_note))
            md_depth = cls._md_depth_from_note_for_preview(raw_note)
            is_md_heading = isinstance(md_depth, int) and md_depth > 0
            # The composer calls _min_md_depth_in_subtree at file-nodes and at
            # (bare-root) md-headings. Record for BOTH kinds; the composer only
            # LOOKS UP the ones it queries (the heading site guards with
            # `base is None`), so an unconsulted nested-heading entry is inert.
            # Store ONLY REAL baselines (see docstring) so the composer's
            # inline None fallback for a no-md-heading subtree matches exactly.
            if (is_file_node or is_md_heading) and own is not None:
                rebase[index_path] = own

        return RenderPolicy(rebase_by_render_key=rebase)

    @staticmethod
    # @beacon[
    #   id=carto-rev-md-preview@clone-forest-preserving-notes,
    #   slice_labels=nexus--md-preview,
    #   kind=ast,
    #   comment=Phase 0.5 Step 5 hygiene helper: deep-ish clone a render/document forest into fresh node dicts + fresh child lists, preserving id/name/note/metadata byte-for-byte and never mutating/aliasing the caller's input. Used by materialize_from_document_forest so MaterializedRenderDocument owns its internal forests instead of merely holding a shallow list copy of the caller's mutable node dicts -- keeping the 'server-internal immutable result / input never mutated' invariant honest. Iterative (explicit stack) to avoid recursion limits on very deep Workflowy trees. Non-dict children are ignored, matching the renderer/enumerator's dict-child semantics.,
    # ]
    def _clone_forest_preserving_notes(
        nodes: list[dict[str, Any]] | None,
    ) -> list[dict[str, Any]]:
        """Clone a forest into fresh node dicts + child lists, notes intact.

        MaterializedRenderDocument is a frozen value object, but Python dicts /
        lists are mutable; a shallow ``list(document_forest)`` would still alias
        the caller's node dicts. This helper gives the materializer its OWN
        shadow forest so later render/serializer code cannot accidentally
        mutate the caller's input. It preserves every node field (including
        ``note``) byte-for-byte and rebuilds only the ``children`` lists.

        Iterative to avoid recursion limits on very deep trees. Non-dict
        children are ignored, matching the existing renderer's child semantics.
        """
        out_roots: list[dict[str, Any]] = []
        stack: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for node in nodes or []:
            if not isinstance(node, dict):
                continue
            cloned = dict(node)
            cloned["children"] = []
            out_roots.append(cloned)
            stack.append((node, cloned))
        while stack:
            src, dst = stack.pop()
            children_out: list[dict[str, Any]] = []
            for child in src.get("children") or []:
                if not isinstance(child, dict):
                    continue
                c = dict(child)
                c["children"] = []
                children_out.append(c)
                stack.append((child, c))
            dst["children"] = children_out
        return out_roots

    @classmethod
    # @beacon[
    #   id=carto-rev-md-preview@materialize-from-document-forest,
    #   slice_labels=nexus--md-preview,glimpse-render,
    #   kind=ast,
    #   comment=Phase 0.5 Step 5 (ap:EXECLDG) the SHARED MATERIALIZER CORE: build a MaterializedRenderDocument from a concrete document_forest + a (canonical or None) focus. repository_view=True (U1) sets the composer's G1-G3 policy flag on the policy this method builds (the other two RenderPolicy constructions are untouched). repository_view=True (U1) sets the composer's G1-G3 policy flag on the policy this method builds (the other two RenderPolicy constructions are untouched). This is the ONE place row construction, focus resolution (exact-or-error), render_forest construction, and render-forest-keyed policy live -- the producers (render_stage2_filter_sort, _render_slice_row_view, compose_markdown_modal_view, the DOM-capture dispatch, and -- Unit C, ap:W53A69 -- the bare live-DOM GLIMPSE compose in workflowy_glimpse, BOTH its in-memory and output_file-fallback sites) differ ONLY in how they obtain document_forest and converge here. OWNS: (1) document_rows via _iter_markdown_focus_rows over the UNPRUNED document_forest (focus never shrinks the top-half list); (2) focus resolution via _resolve_focus_index_path + _node_uuid_at_index_path round-trip -- a canonical focus that fails to resolve raises FocusResolutionError (exact-or-error §5-Correction#3/§9; NO whole-document / first-occurrence / uuid-set degrade), a root-row focus (top-level node, empty ancestor_path) is treated as the whole rooted document, and None renders the whole document; (3) render_forest via a NOTE-PRESERVING option-Y builder (_focused_render_forest_with_origin) that keeps every retained note INTACT (v3.1 hazard-a) and records each render node's ORIGIN document index_path so policy can be re-keyed exactly; (4) policy_by_occurrence: rebase VALUES computed from the UNPRUNED document_forest (hazard-b immune) then RE-KEYED to render-forest coords via the origin map (v3.3 #2) -- NOT recomputed over the pruned tree (which would lose an off-path sibling's shallower depth) -- PLUS the cause-labeled body-suppression sets: breadcrumb (focus spine, occurrence-keyed), deprecated (uuid-keyed), and, when the producer passes chronological=True, the U6 CHRONOLOGICAL-ANCESTOR cause (ap:E03BN3, Dan's ruling 'any chronological sort of any form never displays ancestor notes'): the occurrence/index-path-keyed STRICT PREFIXES of collect_leaf_branches(render_forest) -- every non-leaf of the FINAL forest (root included when non-leaf) renders heading-only, leaf notes print, computed ONLY here (never uuid-keyed, never producer-side; the ancestor_notes teaching opt-out is folded into the boolean by the producer) -- and, when the producer passes lens_scaffold_ids ([ap:I506WY], unit 5g), the LENS-SCAFFOLD-ANCESTOR cause: the NON-LEAF occurrences of those ids (the connective scaffolding above a lens's input roots, computed once by lens_engine.lens_scaffold_ancestor_ids) render heading-only EVEN IN DOCUMENT order, input roots and their subtrees unaffected; occurrence/index-path keyed exactly like the chronological cause, computed ONLY here; the ancestor_notes opt-out is folded producer-side so an overridden lens render passes nothing and stays byte-identical; (5) focused node_count/depth over render_forest. Pure: builds shadow dicts; the input document_forest is never mutated. WIRED since Phase 0.5 Steps 6-12b (ap:S12BREMAIN / ap:S12BSURG): every production render path materializes through it, and the composer (_build_markdown_preview_from_tree) is focus-agnostic, consuming render_forest + policy_by_occurrence. The policy also carries the producer-built source-graph facts (direct_child_counts / uuid_prefix_collisions / full_uuid_headings and -- [ap:UH0UOU] -- source_metrics, the four-field headings-vocabulary index each producer builds once from its pinned cache map and forwards through the source_metrics param).,
    # ]
    def materialize_from_document_forest(
        cls,
        document_forest: list[dict[str, Any]] | None,
        *,
        focus: dict[str, Any] | None = None,
        deprecated_ids: set[str] | list[str] | None = None,
        direct_child_counts: dict[str, int] | None = None,
        uuid_prefix_collisions: "dict[str, list[str]] | None" = None,
        full_uuid_headings: bool = False,
        chronological: bool = False,
        lens_scaffold_ids: "set[str] | frozenset[str] | None" = None,
        source_metrics: "dict[str, dict[str, dict[str, int]]] | None" = None,
        # REPOSITORY VIEW (U1, MasterSpec §5.7): the result-side policy flag.
        # Set ONLY here on the policy this method builds; the other two
        # RenderPolicy constructions are untouched and keep the default
        # False, so their renders stay byte-identical.
        repository_view: bool = False,
    ) -> Any:
        """Build a ``MaterializedRenderDocument`` from a document forest + focus.

        THE shared materializer core (Step 5). Given the complete
        ``document_forest`` (already projected + sorted + since-pruned by the
        caller) and a CANONICAL focus (or ``None``), produce the immutable
        render document every downstream renderer consumes.

        FOCUS CONTRACT (exact-or-error, §5-Correction#3 / §9):
          * ``focus`` None -> whole document (``render_forest`` ==
            ``document_forest``).
          * a ROOT-ROW focus (a top-level node with empty ``ancestor_path``)
            -> whole rooted document (no prune), matching the composer's
            "focus the render root renders the whole tree" behavior.
          * a real singleton row focus -> resolve occurrence-exactly against
            ``document_forest``; on success, ``render_forest`` is the
            note-preserving option-Y breadcrumb + focused subtree.
          * a CANONICAL focus that FAILS to resolve -> raise
            :class:`FocusResolutionError` (NO lenient degrade).

        REBASE POLICY KEYING (v3.3 #2, hazard-b): the per-file/heading rebase
        baseline VALUES are computed from the UNPRUNED ``document_forest`` (so
        an off-path sibling that owns a file's shallowest depth still counts),
        then RE-KEYED into ``render_forest`` coordinates using the origin
        index_path each render node records. This is why we do NOT simply
        recompute the policy over ``render_forest`` (that would lose the
        pruned sibling's depth) -- the empirical crack verified during Step 5.

        BODY-SUPPRESSION POLICY (Step 6 focus wiring, ap:EXECLDG / v3.3 #1).
        The three cause-labeled body-suppression sets on the returned
        :class:`RenderPolicy` are populated HERE, in RENDER-FOREST coordinates,
        so the composer/serializer consult ONE policy instead of the loose
        ``focus_index_path`` / ``body_suppressed_ids`` side channels:
          * ``breadcrumb_emit_body_false`` (OCCURRENCE / index-path keyed --
            NOT a uuid-set, v3.3 #1): exactly the render nodes STRICTLY ABOVE
            the focused leaf on the option-Y spine -- i.e. every render
            ``index_path`` that is a STRICT PREFIX of the focused leaf's render
            index_path. This is precisely the set the composer's legacy
            ``above_leaf`` positional test marks True, now precomputed in render
            coords so it is occurrence-exact by construction (two re-emissions
            of a straddled ancestor have different index_paths). Empty when
            there is no focus (or a root-row / whole-document focus).
          * ``deprecated_emit_body_false`` (uuid keyed -- ap:DEPBOD): the
            surviving ``--deprecated`` node UUIDs whose body is withheld at
            EVERY occurrence (deprecation is a per-node property). Passed in via
            ``deprecated_ids`` (the SLICE caller forwards Phase-2's
            ``plan['body_suppressed_ids']``; every non-slice caller passes
            None). The full/UUID serializer deliberately ignores THIS cause
            (v3.1 #2 / v3.2(a)) -- it consumes only the two occurrence-keyed
            causes; the Markdown composer consults all three.
          * ``chronological_ancestor_emit_body_false`` (OCCURRENCE / index-path
            keyed -- U6, ap:E03BN3; Dan's ruling: *any chronological sort of
            any form never displays ancestor notes*): when the producer passes
            ``chronological=True`` (THE signal, computed by each producer via
            ``glimpse_since_policy.render_is_chronological`` over its RESOLVED
            sort/since, with any ``RenderProjectionSpec.ancestor_notes``
            opt-out already folded into the boolean), EVERY non-leaf occurrence
            of the FINAL render_forest renders heading-only -- the strict
            prefixes of ``collect_leaf_branches(render_forest)``, the root's
            own note included when the root is non-leaf (the ~25 KB "ghastly"
            case; suppressing it is the point). Leaf notes print. Computed
            HERE, once, POST-focus, so focused and unfocused renders behave
            uniformly; a uuid-keyed set would be a real bug (a sorted render
            re-emits the same ancestor uuid at multiple index paths and only
            SOME occurrences are non-leaf). ``chronological=False`` (every
            non-chronological render) leaves the set empty and behavior
            byte-identical. Membership, ordering and leaf identity are never
            touched -- only what gets PRINTED.
          * ``lens_scaffold_ancestor_emit_body_false`` (OCCURRENCE /
            index-path keyed -- [ap:I506WY], unit 5g): when the producer
            passes ``lens_scaffold_ids`` -- the connective scaffolding ABOVE
            the lens's input roots (the LCA down to each input root), computed
            once by ``lens_engine.lens_scaffold_ancestor_ids`` over the final
            tree + the per-atom resolved roots -- every NON-LEAF occurrence of
            one of those ids renders heading-only EVEN IN DOCUMENT order, so a
            distant-tree union cannot drag in every ancestor's full note (the
            ~100 KB Manager Sessions description case). Input roots and their
            subtrees are unaffected (those ids are deliberately absent from
            the set). Keyed by render index path exactly like the
            chronological cause; computed HERE, POST-focus, so focused and
            unfocused lens renders behave uniformly. The ancestor_notes
            opt-out is folded PRODUCER-side -- an overridden lens render
            passes nothing, leaving the set (and the render) byte-identical
            to before; the common non-lens callers never pass it either.

        ``direct_child_counts`` is an optional, already-computed index from
        the caller's FULL pinned cache snapshot. The materializer carries it
        unchanged on RenderPolicy; focus/selection never recounts children.
        Originators share one index across all snapshot rows. Missing facts
        remain unknown (▸?), never inferred from this pruned document forest.

        ``deprecated_ids`` (optional): the DEPBOD surviving-``--deprecated``
        uuid set. None/empty => no deprecated-body suppression (the common
        non-slice case).

        Pure / read-only: shadow dicts only; ``document_forest`` is never
        mutated. Duck-typed return (``Any``) mirrors the module's
        cache_render_spec lazy-import cycle avoidance.
        """
        from ..cache_render_spec import (
            MaterializedRenderDocument,
            RenderPolicy,
            FocusResolutionError,
            _canonicalize_focus,
        )

        # Own a note-preserving SHADOW copy of the input forest. A shallow
        # list(document_forest) would still alias the caller's mutable node
        # dicts; the materialized result must not.
        doc: list[dict[str, Any]] = cls._clone_forest_preserving_notes(
            document_forest or []
        )

        # (1) DOCUMENT ROWS -- from the UNPRUNED forest (focus never shrinks
        # the top-half list). Strip the private _index_path, exactly as
        # _build_modal_rows does, leaving the public identity triple + display.
        document_rows: list[dict[str, Any]] = [
            {
                "uuid": rec["uuid"],
                "depth": rec["depth"],
                "name": rec["name"],
                "ancestor_path": list(rec["ancestor_path"]),
                "occurrence": rec["occurrence"],
            }
            for rec in cls._iter_markdown_focus_rows(doc)
        ]

        # (2) FOCUS RESOLUTION (exact-or-error).
        #
        # Two focus kinds converge here:
        #   * mode='row'  -> a single focus_index_path (or None for a root-row
        #     / whole-document focus). The pre-multi-select path, byte-for-byte
        #     unchanged (the regression anchor).
        #   * mode='rows' -> a LIST of focus_index_paths (ap:MULTISEL). Each row
        #     is resolved occurrence-exactly and it is ALL-OR-NOTHING LOUD: if
        #     ANY selected row fails to resolve, we raise (§9 exact-or-error --
        #     never silently drop a row or degrade to whole-document). A
        #     root-row element (top-level, empty ancestor_path) contributes the
        #     whole rooted document via its length-1 index_path (no special
        #     collapse-to-None; the multi builder renders its full subtree,
        #     which IS the whole rooted document for that top node).
        canon = _canonicalize_focus(focus)
        focus_index_path: list[int] | None = None
        focus_index_paths: list[list[int]] | None = None

        def _resolve_one(row: dict[str, Any]) -> list[int]:
            resolved = cls._resolve_focus_index_path(
                doc,
                uuid=row["uuid"],
                ancestor_path=row["ancestor_path"],
                occurrence=row["occurrence"],
            )
            if resolved is None or cls._node_uuid_at_index_path(
                doc, resolved
            ) != row["uuid"]:
                raise FocusResolutionError(
                    "focus does not resolve occurrence-exactly against the "
                    f"document_forest: {row!r}"
                )
            return resolved

        if canon is not None and canon.get("mode") == "rows":
            resolved_paths: list[list[int]] = []
            for row in canon["rows"]:
                resolved_paths.append(_resolve_one(row))
            # A rows-focus consisting solely of root-row selections that each
            # resolve to a length-1 path still renders their full top subtrees
            # via the multi builder (each is a full-subtree root). We do NOT
            # collapse the whole thing to None -- a multi-select of two
            # top-level roots is a legitimate 2-root covering subtree, distinct
            # from the whole document. Only an EMPTY canon (already None) is
            # the whole-document case.
            focus_index_paths = resolved_paths
        elif canon is not None:
            resolved = cls._resolve_focus_index_path(
                doc,
                uuid=canon["uuid"],
                ancestor_path=canon["ancestor_path"],
                occurrence=canon["occurrence"],
            )
            # A ROOT-ROW focus (top-level node, empty ancestor_path) is the
            # "whole rooted document" case: it resolves to a length-1 index
            # path and we deliberately do NOT prune (mirrors the composer's
            # root-focus == whole-tree behavior). Any DEEPER focus that fails
            # the round-trip is a stale/unresolvable canonical focus -> LOUD.
            is_root_row = (
                not canon["ancestor_path"]
                and resolved is not None
                and len(resolved) == 1
            )
            if resolved is None or cls._node_uuid_at_index_path(
                doc, resolved
            ) != canon["uuid"]:
                raise FocusResolutionError(
                    "focus does not resolve occurrence-exactly against the "
                    f"document_forest: {canon!r}"
                )
            if not is_root_row:
                focus_index_path = resolved

        # (3) RENDER FOREST + origin map.
        #   * mode='rows' -> the multi-focus MINIMAL-COVERING builder.
        #   * mode='row' with a real (non-root) focus -> the single-focus
        #     option-Y builder.
        #   * None / root-row -> whole document (render_forest IS
        #     document_forest, origin is identity).
        if focus_index_paths is not None:
            render_forest, render_to_doc_ip = (
                cls._multi_focus_render_forest_with_origin(
                    doc, focus_index_paths
                )
            )
        elif focus_index_path is None:
            render_forest = doc
            # Identity origin: every document row maps to itself.
            render_to_doc_ip: dict[tuple[int, ...], tuple[int, ...]] = {
                tuple(rec["_index_path"]): tuple(rec["_index_path"])
                for rec in cls._iter_markdown_focus_rows(doc)
            }
        else:
            render_forest, render_to_doc_ip = (
                cls._focused_render_forest_with_origin(doc, focus_index_path)
            )

        # (4) REBASE POLICY -- VALUES from the unpruned document_forest
        # (hazard-b immune), RE-KEYED to render-forest coords via the origin
        # map. We never recompute the baseline over the pruned render_forest
        # (that would lose an off-path sibling's shallower depth).
        doc_policy = cls._compute_rebase_policy_for_forest(doc)
        doc_rebase = doc_policy.rebase_by_render_key
        render_rebase: dict[tuple[int, ...], int] = {}
        for render_ip, doc_ip in render_to_doc_ip.items():
            base = doc_rebase.get(tuple(doc_ip))
            if base is not None:
                render_rebase[tuple(render_ip)] = base

        # (4b) BODY-SUPPRESSION POLICY (Step 6 focus wiring).
        #
        # BREADCRUMB cause (occurrence / index-path keyed, v3.3 #1). When a
        # real singleton focus pruned the tree, the render_forest is the
        # option-Y spine: a single chain of breadcrumb ancestors down to the
        # focused leaf, which then keeps its full subtree. The breadcrumb
        # ancestors are EXACTLY the render nodes STRICTLY ABOVE the focused
        # leaf -- i.e. every render index_path that is a STRICT PREFIX of the
        # focused leaf's render index_path. We locate the focused leaf in
        # RENDER coords via the origin map (the render_ip whose doc_ip ==
        # focus_index_path), then mark all its strict prefixes. This is
        # precisely the set the composer's legacy positional ``above_leaf``
        # test marks True, now precomputed occurrence-exactly. Empty for a
        # None / root-row / whole-document focus (focus_index_path is None ->
        # no breadcrumb).
        #
        # MULTI-SELECT (ap:MULTISEL): the breadcrumb set is the UNION of the
        # strict-prefix spines of EVERY selected full-subtree root. A node is a
        # breadcrumb (body suppressed) iff it is strictly above at least one
        # selected full node AND is not itself a full/selected node. Because a
        # node that is BOTH a breadcrumb-of-one-selection AND a
        # selected-full-node-itself (a selected ancestor of another selection)
        # is rendered FULL, we must NOT suppress its body -- so we subtract the
        # full-root render index_paths from the breadcrumb union. (In the
        # single-select path there is exactly one full root == the focused
        # leaf, whose own index_path is never a STRICT prefix of itself, so
        # this subtraction is a no-op there -- byte-identical.)
        breadcrumb_keys: set[tuple[int, ...]] = set()
        _all_focus_doc_ips: list[tuple[int, ...]] = []
        if focus_index_paths is not None:
            # Multi: full-subtree roots are the selections with no selected
            # strict ancestor -- recompute here from the doc index_paths so we
            # mark prefixes of exactly the FULL nodes (a subsumed descendant
            # selection has no breadcrumb spine of its own; it lives inside its
            # ancestor's full render).
            _sel = [tuple(p) for p in focus_index_paths]
            _sel_set = set(_sel)
            for ip in _sel:
                if not any(ip[:k] in _sel_set for k in range(1, len(ip))):
                    _all_focus_doc_ips.append(ip)
        elif focus_index_path is not None:
            _all_focus_doc_ips.append(tuple(focus_index_path))

        if _all_focus_doc_ips:
            # Map each full-root DOCUMENT index_path to its RENDER index_path
            # via the origin map (invert render->doc; a full node's doc_ip maps
            # to exactly one render node).
            _doc_to_render: dict[tuple[int, ...], tuple[int, ...]] = {}
            for render_ip, doc_ip in render_to_doc_ip.items():
                _doc_to_render.setdefault(tuple(doc_ip), tuple(render_ip))
            _full_render_ips: set[tuple[int, ...]] = set()
            for _focus_doc_ip in _all_focus_doc_ips:
                _leaf_render_ip = _doc_to_render.get(_focus_doc_ip)
                if _leaf_render_ip is None:
                    continue
                _full_render_ips.add(_leaf_render_ip)
                for _k in range(1, len(_leaf_render_ip)):
                    breadcrumb_keys.add(tuple(_leaf_render_ip[:_k]))
            # A selected-full node that is ALSO a strict prefix of another
            # selected-full node renders FULL, so its body must NOT be
            # suppressed -- remove any full-render index_path from the
            # breadcrumb union. (No-op in single-select.)
            breadcrumb_keys -= _full_render_ips

        # DEPRECATED cause (uuid keyed, ap:DEPBOD). A per-node property, so the
        # uuids are correct verbatim -- render_forest keeps every uuid it
        # retains, and a deprecated node absent from render_forest simply never
        # gets consulted. Passed straight through.
        deprecated_keys: frozenset[str] = frozenset(
            str(u) for u in (deprecated_ids or []) if u
        )

        # CHRONOLOGICAL-ANCESTOR cause (U6, ap:E03BN3 -- Dan's ruling: *any
        # chronological sort of any form => never display ancestor notes. Just
        # don't.*). OCCURRENCE / index-path keyed EXACTLY like the breadcrumb
        # cause, NEVER uuid keyed: a sorted render re-emits the same ancestor
        # uuid at multiple index paths and only SOME of those occurrences are
        # non-leaf, so a uuid-set would wrongly suppress bodies at occurrences
        # that are leaves there (the symptom-#5 bug class -- a real bug, not a
        # variant). The suppressed set is the STRICT PREFIXES of the FINAL
        # render_forest's leaf branches: the single-sourced leaf decomposition
        # (collect_leaf_branches -- 'leaf' = a node with no dict children, the
        # SAME predicate the sort / since prunes use; no divergent leaf
        # predicate is re-implemented here) supplies the branches, and every
        # branch element except the last is keyed by its render-forest
        # _index_path -- the (top_index,)-seeded, child-index-extended
        # coordinate the composer's visit(), the full/UUID serializer, and
        # _iter_markdown_focus_rows all share. Every non-leaf of the final
        # forest is an ancestor (matching-or-not -- the tether's rejected
        # Proposal-1 'scaffolding-only' discriminator would leave the ~25 KB
        # root note in place), the ROOT's own note included when the root is
        # non-leaf. Computed HERE -- the ONE computation site -- POST-focus, so
        # focused and unfocused chronological renders behave uniformly (the
        # breadcrumb and chronological causes simply compose as a union at the
        # one emit_body_false_for consult). The producer folds the
        # RenderProjectionSpec.ancestor_notes teaching opt-out into its boolean:
        # chronological=False (every non-chronological render, and every
        # ancestor_notes=true request) leaves the set EMPTY and behavior
        # byte-identical. Membership, ordering and leaf identity are untouched
        # by construction -- this only decides what gets PRINTED.
        chronological_keys: frozenset[tuple[int, ...]] = frozenset()
        # [ap:I506WY] (unit 5g): the FOURTH cause -- lens-scaffold ancestor.
        # The producer passes the lens's scaffold id set (computed once by
        # lens_engine.lens_scaffold_ancestor_ids over the final tree + the
        # per-atom resolved roots); the materializer owns the occurrence
        # keying, exactly like the chronological cause. None/empty => empty
        # set => byte-identical render (every non-lens caller, and a lens
        # render whose caller folded the ancestor_notes opt-out).
        _scaffold_set: frozenset[str] = frozenset(
            str(u) for u in (lens_scaffold_ids or ()) if u
        )
        lens_scaffold_keys: frozenset[tuple[int, ...]] = frozenset()
        _positions: dict[int, tuple[int, ...]] = {}
        _forest_pairs: list[tuple[Any, tuple[int, ...]]] = []
        if chronological or _scaffold_set:
            # Positional coordinate map over the render_forest. Iterative (no
            # recursion-limit exposure on deep trees); child slots are
            # enumerated EXACTLY as the composer's descent and
            # _iter_markdown_focus_rows enumerate them (every child occupies a
            # slot; descent goes into dict children, which after the
            # note-preserving clone is every child). ONE walk shared by both
            # occurrence-keyed causes: the chronological-ancestor strict
            # prefixes look nodes up by identity (id -> index path), the
            # lens-scaffold cause filters the same (node, path) pairs by id.
            _pos_stack: list[tuple[Any, tuple[int, ...]]] = [
                (top, (ti,)) for ti, top in enumerate(render_forest)
            ]
            while _pos_stack:
                _pn, _pip = _pos_stack.pop()
                if not isinstance(_pn, dict):
                    continue
                _forest_pairs.append((_pn, _pip))
                for _ci, _ch in enumerate(_pn.get("children") or []):
                    _pos_stack.append((_ch, _pip + (_ci,)))
            _positions = {id(_pn): _pip for _pn, _pip in _forest_pairs}
        if chronological:
            _chrono_keys: set[tuple[int, ...]] = set()
            for _branch in _since_collect_leaf_branches(render_forest):
                # STRICT prefixes only: every branch element EXCEPT the leaf
                # itself -- leaf notes always print.
                for _buuid, _bnode in _branch[:-1]:
                    _bip = _positions.get(id(_bnode))
                    if _bip is not None:
                        _chrono_keys.add(_bip)
            chronological_keys = frozenset(_chrono_keys)
        if _scaffold_set:
            # NON-LEAF occurrences only: a scaffold id at an occurrence with
            # no dict children is a leaf THERE (its note is the branch body)
            # and must print -- the cause is "the ancestor path renders
            # heading-only", not "these ids never render notes".
            _scaffold_keys: set[tuple[int, ...]] = set()
            for _sn, _sip in _forest_pairs:
                if (
                    str(_sn.get("id") or "").strip() in _scaffold_set
                    and any(
                        isinstance(_c, dict) for _c in (_sn.get("children") or [])
                    )
                ):
                    _scaffold_keys.add(_sip)
            lens_scaffold_keys = frozenset(_scaffold_keys)

        # FILE-BOUNDARY PRESENTATION MODE (ap:MSFBP, Phase 1 multi-select).
        # A multi-select COVERING render (focus mode == 'rows', i.e.
        # focus_index_paths was populated above) is presented as ONE connected
        # subtree: shared ancestors once, each file at its natural structural
        # level with contents nested beneath it, no '---' breaks, no post-file
        # breadcrumb delimiter. EVERY other path -- whole document (focus
        # None), a single-row option-Y focus (mode 'row'), a root-row focus --
        # keeps the default 'standalone_blocks' (today's anthology-style file
        # rendering), byte-for-byte unchanged. This is the SOLE place the mode
        # is decided; the composer merely consumes it.
        file_boundary_mode = (
            "connected_subtree"
            if focus_index_paths is not None
            else "standalone_blocks"
        )

        policy = RenderPolicy(
            rebase_by_render_key=render_rebase,
            breadcrumb_emit_body_false=frozenset(breadcrumb_keys),
            chronological_ancestor_emit_body_false=chronological_keys,
            # [ap:I506WY] (unit 5g): the lens-scaffold-ancestor cause -- the
            # connective scaffolding above a lens's input roots renders
            # heading-only, occurrence-keyed like the chronological cause.
            lens_scaffold_ancestor_emit_body_false=lens_scaffold_keys,
            deprecated_emit_body_false=deprecated_keys,
            file_boundary_mode=file_boundary_mode,
            direct_child_counts=direct_child_counts,
            # [ap:0M6VP8] part a: the short-heading-id facts ride the SAME
            # policy channel as the child counts (producer-computed once from
            # the pinned cache; the composer consumes them at the ONE heading
            # emission site).
            uuid_prefix_collisions=uuid_prefix_collisions,
            full_uuid_headings=bool(full_uuid_headings),
            # [ap:UH0UOU]: the four-field headings vocabulary rides the SAME
            # policy channel as the child counts (producer-computed once from
            # the pinned cache; the composer's ONE heading-metadata emitter
            # consumes it, exempting managed source lines).
            source_metrics=source_metrics,
            # REPOSITORY VIEW (U1, §5.7): the composer's G1–G3 gates read
            # this flag off the policy; False (every other construction)
            # is today's bytes exactly.
            repository_view=bool(repository_view),
        )

        # (5) FOCUSED STATS over render_forest.
        node_count = 0
        max_depth = 0
        for rec in cls._iter_markdown_focus_rows(render_forest):
            node_count += 1
            if rec["depth"] > max_depth:
                max_depth = rec["depth"]
        depth = (max_depth + 1) if node_count else 0

        return MaterializedRenderDocument(
            document_forest=doc,
            render_forest=render_forest,
            policy_by_occurrence=policy,
            document_rows=document_rows,
            focus=canon,
            node_count=node_count,
            depth=depth,
        )

    # @beacon[
    #   id=auto-beacon@_repository_view_forest-rv01,
    #   role=WorkFlowyClientNexus._repository_view_forest,
    #   slice_labels=glimpse-render,nexus--md-preview,agent-kit,
    #   kind=ast,
    #   comment=THE repository-view projection (U1, MasterSpec §5.5, [ap:YGYP2O] §4): turns the Stage-2 forest into the clean commit document's forest BEFORE the one composer -- one top-level node per file (name = the spanned repository-relative path), each mapped entry (AST_QUALNAME/BEACON/MD_PATH first line under a file Path: header) as kind + span(title) with its labels, comment and (full mode) fenced SPAN TEXT/CONTEXT COMMENTS parts, virtual groups and folders spliced out, files sorted by path, non-source nodes left out and counted. Chain 1 r1 (W3): source-authored identity-shaped body text (a docstring example) is retained verbatim in the parts via the ONE parse's body items; generated identity blocks stay absent. Chain 1 r2 (WO [ap:4Q3LQV] W2): the body context also starts at the mapper's generated-prefix '---' terminator (so a FIRST source line survives), and the part cut applies inside body items too. Reads labels/comment/body/title from the ONE note parse; paths from the ONE relpath helper over the pinned cache; refuses a multi-root render. Returns (projected_forest, left_out, ap_ids_removed, error_or_None) -- a forest, never a document; builds shadow dicts and never mutates the cache or the input forest. R2 (agent-kit): the per-entry display (the note-is-entry test, labels/comment, body parts, heading kind) lives in the module-level repository_view_* functions; this projection passes its counting AP stripper as strip_text.,
    # ]
    @classmethod
    def _repository_view_forest(
        cls,
        forest: list[dict[str, Any]] | None,
        *,
        cache_by_id: dict[str, dict[str, Any]],
        headings_only: bool,
    ) -> tuple[list[dict[str, Any]], int, int, str | None]:
        """Project a Stage-2 forest into the repository-view forest (§4).

        The ONE projection in front of the composer (A1): it changes the
        forest the composer is handed and nothing else. Returns
        ``(projected_forest, left_out, ap_ids_removed, error)`` where
        ``error`` is the §4.8 multi-root teaching refusal (forest ``[]``).

        Pure: shadow dicts only; the input forest and ``cache_by_id`` are
        never mutated. A forest, never a document (N1).
        """
        if not forest:
            return [], 0, 0, None

        from ..f8_slice_policy import build_selected_subtree_from_cache

        # ---- §4.6 Anchor Point removal (one counting implementation) ----
        _ap_token_re = re.compile(
            r"\[ap:[0-9A-Za-z]+\]|"
            r"(?<![0-9A-Za-z_])ap:(?=[0-9A-Z]*[A-Z])[0-9A-Z]{3,}(?![0-9A-Za-z_])"
        )
        ap_removed_total = 0

        def strip_ap_tokens(text: str) -> str:
            """Remove each AP token plus ONE immediately preceding space/tab."""
            nonlocal ap_removed_total
            if not isinstance(text, str) or not text or "ap:" not in text:
                return text
            out: list[str] = []
            pos = 0
            for m in _ap_token_re.finditer(text):
                s, e = m.span()
                piece = text[pos:s]
                if s > pos and text[s - 1] in (" ", "\t"):
                    piece = piece[:-1]
                out.append(piece)
                ap_removed_total += 1
                pos = e
            out.append(text[pos:])
            return "".join(out)

        def find_file_node(node_id: str) -> str | None:
            """The first Path:/Root: header up the cache walk; a file Path:."""
            nid: str | None = node_id
            seen: set[str] = set()
            while nid:
                if nid in seen:
                    return None
                seen.add(nid)
                node = cache_by_id.get(nid)
                if node is None:
                    return None
                header = _extract_path_header_from_note(str(node.get("note") or ""))
                if header is not None:
                    kind, value = header
                    if kind == "Path" and _path_value_looks_like_any_file(value):
                        return nid
                    return None
                nid = str(node.get("parent_id") or "") or None
            return None

        # E: the forest's entries (§4.7). Enclosing entries (§4.2) join R.
        entry_file_of: dict[str, str] = {}
        forest_ids: set[str] = set()

        def collect_forest(nodes: list[dict[str, Any]] | None) -> None:
            for node in nodes or []:
                if not isinstance(node, dict):
                    continue
                nid = str(node.get("id") or node.get("uuid") or "")
                if nid:
                    forest_ids.add(nid)
                note = str(node.get("note") or "")
                if nid and repository_view_note_is_entry(note) and nid not in entry_file_of:
                    file_id = find_file_node(nid)
                    if file_id is not None:
                        entry_file_of[nid] = file_id
                collect_forest(node.get("children") or [])

        collect_forest(forest)

        # ---- §4.7 left-out count (L) -----------------------------------
        left_out = 0

        def count_left_out(nodes: list[dict[str, Any]] | None) -> bool:
            nonlocal left_out
            has_entry_below = False
            for node in nodes or []:
                if not isinstance(node, dict):
                    continue
                child_has = count_left_out(node.get("children") or [])
                nid = str(node.get("id") or node.get("uuid") or "")
                is_entry = nid in entry_file_of
                if is_entry or child_has:
                    has_entry_below = True
                else:
                    left_out += 1
            return has_entry_below

        count_left_out(forest)

        # ---- §4.2 R: the forest's entries plus their enclosing entries --
        r_ids: set[str] = set(entry_file_of.keys())

        def collect_enclosing(entry_id: str, file_id: str) -> None:
            nid = str(cache_by_id.get(entry_id, {}).get("parent_id") or "") or None
            seen: set[str] = set()
            while nid and nid != file_id:
                if nid in seen:
                    break
                seen.add(nid)
                node = cache_by_id.get(nid)
                if node is None:
                    break
                if repository_view_note_is_entry(str(node.get("note") or "")):
                    r_ids.add(nid)
                nid = str(node.get("parent_id") or "") or None

        for entry_id, file_id in entry_file_of.items():
            collect_enclosing(entry_id, file_id)

        # ---- per-file paths, the §4.8 one-repository check, and sorting --
        file_ids = sorted({fid for fid in entry_file_of.values()})
        rel_by_file: dict[str, str] = {}
        root_by_file: dict[str, str | None] = {}
        for file_id in file_ids:
            rel, root_abs = resolve_cartographer_file_relpath(
                file_node_id=file_id,
                nodes_by_id=cache_by_id,
            )
            rel_by_file[file_id] = rel or ""
            root_by_file[file_id] = root_abs
        distinct_roots = sorted(
            {root_by_file[fid] for fid in file_ids},
            key=lambda r: (r is None, r or ""),
        )
        if len(distinct_roots) > 1:
            names = ", ".join(r if r else "(no Root: ancestor)" for r in distinct_roots)
            return [], left_out, ap_removed_total, (
                "repository_view renders one repository at a time: the "
                f"selected files resolve under {len(distinct_roots)} different "
                f"map roots ({names}). Two maps can collide on relative "
                "paths, so rerun with a narrower root_handle whose subtree "
                "belongs to a single repository."
            )

        ordered_file_ids = sorted(file_ids, key=lambda fid: rel_by_file[fid])

        def project_children(
            walk_node: dict[str, Any], parent_entry_kind: str | None
        ) -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            for child in walk_node.get("children") or []:
                if not isinstance(child, dict):
                    continue
                cid = str(child.get("id") or "")
                if cid in r_ids:
                    heading, body = repository_view_entry_display(
                        str(child.get("name") or ""),
                        str(child.get("note") or ""),
                        parent_entry_kind,
                        headings_only=headings_only,
                        strip_text=strip_ap_tokens,
                    )
                    out.append(
                        {
                            "id": cid,
                            "name": heading,
                            "note": body,
                            "children": project_children(child, repository_view_heading_kind(heading)),
                        }
                    )
                else:
                    # §4.2 splice: virtual groups / Vue sections / plain
                    # containers take their children's place.
                    out.extend(project_children(child, parent_entry_kind))
            return out

        # ---- assemble the projected forest ------------------------------
        projected: list[dict[str, Any]] = []
        for file_id in ordered_file_ids:
            subtree = build_selected_subtree_from_cache(
                cache_by_id,
                file_id,
                lambda node: str(node.get("id") or "") in r_ids,
                exclude_completed=False,
            )
            if subtree is None:
                continue
            projected.append(
                {
                    "id": file_id,
                    "name": _repository_view_span(rel_by_file[file_id]),
                    "note": "",
                    "children": project_children(subtree, None),
                }
            )
        return projected, left_out, ap_removed_total, None

    @staticmethod
    # @beacon[
    #   id=carto-rev-md-preview@focused-render-forest-with-origin,
    #   slice_labels=nexus--md-preview,glimpse-render,
    #   kind=ast,
    #   comment=Phase 0.5 Step 5 helper: build the NOTE-PRESERVING option-Y render_forest for a resolved focus_index_path AND record each render node's ORIGIN document index_path (the render->document coordinate bridge the materializer uses to re-key the rebase policy). Unlike the legacy _prune_forest_to_focus_index_path -- which BLANKS breadcrumb notes (note='') and so both violates the v3.1 hazard-a no-blank invariant AND destroys the Path:/MD_PATH: header the rebase baseline + abs-path leader need -- this keeps EVERY retained note byte-for-byte intact (body suppression is a render POLICY, applied later, not a tree mutation). Shape is identical option-Y: nodes strictly ABOVE the focused node N keep only their single on-path child; N keeps its FULL subtree. Returns (render_forest, render_ip->doc_ip map) where both index_paths are list-rooted in their OWN forest's coordinate system (render coords for the new tree, document coords for the original). Pure: shadow dicts, input never mutated.,
    # ]
    def _focused_render_forest_with_origin(
        document_forest: list[dict[str, Any]],
        focus_index_path: list[int],
    ) -> tuple[list[dict[str, Any]], dict[tuple[int, ...], tuple[int, ...]]]:
        """Note-preserving option-Y render forest + a render->document ip map.

        ``focus_index_path`` is the list-rooted route (``[0]`` selects the
        top-level node; the rest index into ``children``) the occurrence-exact
        resolver produced over ``document_forest``. Returns:

          * ``render_forest`` -- a NEW single-rooted forest: every node
            STRICTLY ABOVE the focused node N keeps ONLY its single on-path
            child (breadcrumb); N keeps its ENTIRE subtree. Every retained
            node's ``note`` is preserved BYTE-FOR-BYTE (never blanked -- v3.1
            hazard-a; body suppression is applied later as render policy).
          * ``render_to_doc_ip`` -- ``{render_index_path: document_index_path}``
            for every retained node, so the materializer can re-key the
            document-computed rebase baseline into render-forest coordinates.

        Pure: builds shadow dicts (fresh ``children`` lists); the input forest
        is never mutated.
        """
        render_to_doc: dict[tuple[int, ...], tuple[int, ...]] = {}

        top_i = focus_index_path[0]
        top = document_forest[top_i]
        rest = list(focus_index_path[1:])

        def clone_full(
            node: dict[str, Any],
            doc_ip: tuple[int, ...],
            render_ip: tuple[int, ...],
        ) -> dict[str, Any]:
            # N and its whole subtree: notes intact, all children kept.
            render_to_doc[render_ip] = doc_ip
            out = dict(node)  # preserves note byte-for-byte
            kids = [c for c in (node.get("children") or []) if isinstance(c, dict)]
            out["children"] = [
                clone_full(c, doc_ip + (ci,), render_ip + (ci,))
                for ci, c in enumerate(kids)
            ]
            return out

        def build(
            node: dict[str, Any],
            path: list[int],
            doc_ip: tuple[int, ...],
            render_ip: tuple[int, ...],
        ) -> dict[str, Any] | None:
            if not path:
                return clone_full(node, doc_ip, render_ip)
            # ABOVE N: breadcrumb -- keep ONLY the on-path child, NOTE INTACT
            # (the legacy pruner blanked it here; we do NOT).
            render_to_doc[render_ip] = doc_ip
            out = dict(node)  # note preserved
            ci = path[0]
            children = node.get("children") or []
            try:
                on_path_child = children[ci]
            except (IndexError, TypeError):
                out["children"] = []
                return out
            # The on-path child is always render-child 0 (breadcrumb keeps a
            # single child) but its DOCUMENT index is (doc_ip + (ci,)).
            built = (
                build(on_path_child, path[1:], doc_ip + (ci,), render_ip + (0,))
                if isinstance(on_path_child, dict)
                else None
            )
            out["children"] = [built] if built is not None else []
            return out

        built_top = build(top, rest, (top_i,), (0,))
        return ([built_top] if built_top is not None else []), render_to_doc

    @staticmethod
    # @beacon[
    #   id=carto-rev-md-preview@multi-focus-render-forest-with-origin,
    #   slice_labels=nexus--md-preview,
    #   kind=ast,
    #   comment=Phase 1 multi-select (ap:MULTISEL) MINIMAL-COVERING-SUBTREE builder -- the multi-row sibling of _focused_render_forest_with_origin. Given a SET of occurrence-exact focus_index_paths resolved over the SAME document_forest, build the note-preserving render_forest that is the UNION of every selected row's option-Y breadcrumb spine (shared prefixes coalesce naturally), where every SELECTED node keeps its FULL occurrence-specific subtree and every strictly-above breadcrumb ancestor keeps ONLY its on-path children. ANCESTOR-ABSORBS-DESCENDANT: a selected index_path that is a strict prefix of another selected index_path is a FULL node whose subtree already contains the deeper selection, so the deeper one is subsumed (rendered inside the ancestor's full subtree, never double-rendered, never treated as breadcrumb). Notes preserved byte-for-byte (v3.1 hazard-a; body suppression is render policy). Returns (render_forest, render_ip->doc_ip map) exactly like the single-focus sibling so the materializer re-keys the rebase policy + computes the breadcrumb-suppression union identically. Pure: shadow dicts, input never mutated. mode='row' single-select deliberately still uses the single-focus helper (byte-identical regression anchor); this runs ONLY for mode='rows'.,
    # ]
    def _multi_focus_render_forest_with_origin(
        document_forest: list[dict[str, Any]],
        focus_index_paths: list[list[int]],
    ) -> tuple[list[dict[str, Any]], dict[tuple[int, ...], tuple[int, ...]]]:
        """Note-preserving MINIMAL-COVERING render forest + render->doc ip map.

        ``focus_index_paths`` is the list of list-rooted routes (each ``[0]``
        selects a top-level node; the rest index into ``children``) the
        occurrence-exact resolver produced over ``document_forest`` -- one per
        selected row. Returns:

          * ``render_forest`` -- a NEW forest that is the UNION of every
            selected row's option-Y spine, shared prefixes merged. A node that
            is SELECTED (its index_path is in the set) OR is a descendant of a
            selected node keeps its ENTIRE subtree; a node that is only an
            ANCESTOR of some selection (a breadcrumb) keeps only the children
            that lead toward a selection. Every retained note is preserved
            BYTE-FOR-BYTE (never blanked -- v3.1 hazard-a).

        =================================================================
        ✅ ACCEPTED BEHAVIOR / GOTCHA (ap:MSFBPBUG) -- a shared ancestor
        can RENDER MORE THAN ONCE in the covering view. NOT a bug.
        =================================================================
        Coalescing here is by DOCUMENT ``index_path`` prefix, and the
        ``document_forest`` this builder consumes has ALREADY been through
        ``glimpse_since_policy.reorder_tree_by_timestamp`` (the timestamp
        SORT) when a sort is active. That sort trie-merges root->leaf
        branches by UUID and, when an OUT-OF-CLUSTER branch straddles a
        shared ancestor, RE-EMITS that ancestor as a physically distinct
        node -- SAME uuid, DIFFERENT index_path (the desired
        context-on-context-switch behavior for the full document). So a
        single Workflowy ancestor (e.g. 'RESEARCH NOTES R&D') can occupy
        two index_paths in the sorted document, and this builder -- keying
        on index_path -- faithfully renders BOTH occurrences.

        The subtle case: multi-select TWO leaves both under that ancestor,
        with the straddling leaf(s) (e.g. under a sibling 'LOGISTICS'
        subtree) NOT selected. The covering subtree drops the unselected
        straddler, so the two ancestor occurrences now sit adjacent with
        no intervening SELECTED leaf -- yet nothing re-coalesces them, and
        the ancestor prints twice.

        This is DELIBERATELY ACCEPTED, because it makes the covering render
        FAITHFULLY REPRODUCE THE TOP TREE-VIEW: the render is exactly the
        minimal covering subtree of the SORTED document_forest (the same
        forest ``_build_modal_rows`` derives the TreeView rows from), with
        every non-covering node removed. If the TreeView shows the ancestor
        N times (because N sibling straddlers cut it in the sorted order),
        the covering render shows it at each occurrence that survives into
        the covering subtree. Render order == TreeView order, exactly
        (Dan's hard requirement).

        The alternative -- re-coalescing a shared ancestor whenever no
        INTERVENING SELECTED leaf separates its occurrences -- would read a
        touch cleaner but would DIVERGE from the TreeView, and is a genuine
        architectural change (it would require merging the SELECTED branches
        by UUID via reorder_tree_by_timestamp's rightmost-spine routine
        while ALSO emitting this builder's render->doc index_path bridge,
        which the sort routine does not produce). It is a possible FUTURE
        enhancement, not a defect fix. Do NOT 'fix' the duplication as a
        bug. (Contrast: the earlier CROSS-FILE glitch, where the render
        showed an ancestor twice that the TreeView did NOT -- e.g. the root
        note duplicating -- WAS a real divergence and was correctly fixed;
        the file-boundary Steps A-E, ap:MSFBP, are orthogonal and correct.)
          * ``render_to_doc_ip`` -- ``{render_index_path: document_index_path}``
            for every retained node (render-forest coords vs document coords),
            so the materializer can re-key the rebase baseline + derive the
            breadcrumb-suppression union.

        Pure: builds shadow dicts (fresh ``children`` lists); the input forest
        is never mutated.
        """
        # Normalize to tuples for set/prefix work.
        selected: list[tuple[int, ...]] = [tuple(p) for p in focus_index_paths]
        selected_set: set[tuple[int, ...]] = set(selected)

        # A selection is SUBSUMED when a STRICT ancestor of it is also
        # selected (ancestor-absorbs-descendant): its full subtree is already
        # rendered inside the ancestor's full subtree. The effective
        # "full-subtree roots" are the selections with NO selected strict
        # ancestor. (We still keep the whole selected_set for membership; the
        # subsumption only affects which nodes trigger a FULL clone.)
        def _has_selected_strict_ancestor(ip: tuple[int, ...]) -> bool:
            for k in range(1, len(ip)):
                if ip[:k] in selected_set:
                    return True
            return False

        full_roots: set[tuple[int, ...]] = {
            ip for ip in selected_set if not _has_selected_strict_ancestor(ip)
        }

        # The set of index_paths that must be RETAINED as breadcrumb ancestors:
        # every strict prefix of every full-subtree root. (Prefixes of a
        # subsumed selection are already prefixes of its full-root ancestor.)
        breadcrumb_ancestors: set[tuple[int, ...]] = set()
        for ip in full_roots:
            for k in range(1, len(ip)):
                breadcrumb_ancestors.add(ip[:k])

        render_to_doc: dict[tuple[int, ...], tuple[int, ...]] = {}

        def clone_full(
            node: dict[str, Any],
            doc_ip: tuple[int, ...],
            render_ip: tuple[int, ...],
        ) -> dict[str, Any]:
            # A full node (selection root or any descendant): notes intact,
            # ALL children kept.
            render_to_doc[render_ip] = doc_ip
            out = dict(node)
            kids = [c for c in (node.get("children") or []) if isinstance(c, dict)]
            out["children"] = [
                clone_full(c, doc_ip + (ci,), render_ip + (ci,))
                for ci, c in enumerate(kids)
            ]
            return out

        def build(
            node: dict[str, Any],
            doc_ip: tuple[int, ...],
            render_ip: tuple[int, ...],
        ) -> dict[str, Any] | None:
            # A full-subtree root -> clone the whole subtree (this also covers
            # the case where a breadcrumb ancestor happens to itself be a
            # full root; full_roots membership is checked FIRST).
            if doc_ip in full_roots:
                return clone_full(node, doc_ip, render_ip)
            # Otherwise this node is retained only as a breadcrumb ancestor:
            # keep ONLY the children that lead toward a full root, note intact.
            render_to_doc[render_ip] = doc_ip
            out = dict(node)
            kids = [c for c in (node.get("children") or []) if isinstance(c, dict)]
            new_kids: list[dict[str, Any]] = []
            render_ci = 0
            for ci, child in enumerate(kids):
                child_doc_ip = doc_ip + (ci,)
                # Descend iff this child is on the path to (or is) a full root
                # -- i.e. it is a full root, or a strict ancestor of one.
                if (
                    child_doc_ip in full_roots
                    or child_doc_ip in breadcrumb_ancestors
                ):
                    built = build(child, child_doc_ip, render_ip + (render_ci,))
                    if built is not None:
                        new_kids.append(built)
                        render_ci += 1
            out["children"] = new_kids
            return out

        # Top-level entry: only descend into top-level nodes that are on some
        # selection's path. Preserve document order of the retained top nodes.
        top_indices = sorted(
            {ip[0] for ip in full_roots if ip}
            | {ip[0] for ip in breadcrumb_ancestors if len(ip) == 1}
        )
        render_forest: list[dict[str, Any]] = []
        for render_top, top_i in enumerate(top_indices):
            try:
                top_node = document_forest[top_i]
            except (IndexError, TypeError):
                continue
            if not isinstance(top_node, dict):
                continue
            built = build(top_node, (top_i,), (render_top,))
            if built is not None:
                render_forest.append(built)
        return render_forest, render_to_doc

    # @beacon[
    #   id=md-preview@headings-line-metadata,
    #   role=ƒ _headings_line_metadata_suffix(node_uuid, note, render_policy),
    #   slice_labels=nexus--md-preview,glimpse-render,
    #   kind=ast,
    #   comment=THE ONE headings-only end-of-line metadata emitter
    #   ([ap:UH0UOU]): every covered surface's heading suffix comes from HERE
    #   and nowhere else. One vocabulary with dock.peek: when the policy
    #   carries the render's source_metrics index, the suffix is exactly
    #   format_dock_peek_metrics over the same build_dock_peek_index engine
    #   (counts/bytes cover the FULL pinned-cache subtree -- completed and
    #   suppressed descendants included, never the filtered render forest).
    #   THE EXEMPTION: a managed source line (managed_metadata.
    #   is_managed_source_line -- a Cartographer/beacon source-map marker in
    #   the note's FIRST line) is source code and carries NONE of it, not
    #   even the legacy child count; an unmanaged parent of a managed subtree
    #   still shows its metrics (they legitimately include the managed
    #   descendants). No index in hand (an ad-hoc render with no cache
    #   operand) keeps the prior child-count-only suffix byte-for-byte; a
    #   uuid missing from a present index renders explicit '?' fields, never
    #   a silent zero. Pure; no I/O.,
    # ]
    @classmethod
    def _headings_line_metadata_suffix(
        cls, node_uuid: str, note: str, render_policy: Any
    ) -> str:
        """Compose the headings-only end-of-line suffix for ONE heading.

        See the beacon block above for the contract. Called only for
        uuid-bearing headings (uuid-less synthetic display headings get no
        metadata, as before).
        """
        from ..managed_metadata import is_managed_source_line

        if is_managed_source_line(note):
            return ""
        metrics_index = getattr(render_policy, "source_metrics", None)
        if not metrics_index:
            from ..node_child_counts import format_child_count_suffix

            return format_child_count_suffix(
                node_uuid, getattr(render_policy, "direct_child_counts", None)
            )
        from ..dock_peek_metrics import format_dock_peek_metrics

        return format_dock_peek_metrics(metrics_index.get(node_uuid))

    # @beacon[
    #   id=auto-beacon@WorkFlowyClientNexus._build_markdown_preview_from_tree-1m02,
    #   role=ƒ _build_markdown_preview_from_tree(cls, nodes),
    #   slice_labels=nexus--md-preview,glimpse-render,agent-kit,
    #   kind=ast,
    #   comment=Unified interleaved markdown-preview walk for GLIMPSE markdown mode + output_file write AND the docked Markdown modal (via compose_markdown_modal_view). REPOSITORY VIEW (U1): a policy carrying repository_view=True gates G1 (heading text = name verbatim -- no DOM strip, no [id], no metrics), G2 (every node classified structural -- no file branch/---, no MD-heading branch, no sentinel, no breadcrumb) and G3 (the body is the note verbatim -- no metadata strip, no hazard fence, no embedded-Markdown), honouring the above_leaf/body_suppressed gates; False (every other policy) is byte-identical. REPOSITORY VIEW (U1): a policy carrying repository_view=True gates G1 (heading text = name verbatim -- no DOM strip, no [id], no metrics), G2 (every node classified structural -- no file branch/---, no MD-heading branch, no sentinel, no breadcrumb) and G3 (the body is the note verbatim -- no metadata strip, no hazard fence, no embedded-Markdown), honouring the above_leaf/body_suppressed gates; False (every other policy) is byte-identical. Renders Markdown-mapped files (per-file H1 rebase) AND non-Markdown structural subtrees in one pass, with file-exit re-anchoring and MARKDOWN reset sentinel. The root_in_non_md_file seed (default False) lets a caller mark the render ROOT as living inside a non-Markdown source file when its FILE node is above the received tree (zoom-inside-.py fix) so source '#'-comment notes are not mis-promoted to headings; visible in-tree file boundaries still re-seed their own subtrees. SOLE renderer (the JS twin collectVisibleMarkdownTree was deleted July 2026). Headings-only [id] tokens print the node's SHORT resolver-compatible handle (8 hex, lengthened just enough when ambiguous across the policy's uuid_prefix_collisions index; the full_uuids opt-in rides RenderPolicy.full_uuid_headings) -- the ONE heading-id emission site ([ap:0M6VP8], CF-22/O3). The same headings-only emission point composes the END-OF-LINE METADATA ([ap:UH0UOU]) through the ONE emitter _headings_line_metadata_suffix: dock.peek's four-field vocabulary (▸children · desc:N · self: · tree:) from RenderPolicy.source_metrics, the legacy child-count-only suffix without an index, and NOTHING on a managed source line (Cartographer/beacon markers in the note's first line).,
    # ]
    @classmethod
    def _build_markdown_preview_from_tree(
        cls,
        nodes: list[dict[str, Any]] | None,
        *,
        suppress_metadata: bool = False,
        abs_path_overrides: dict[str, str] | None = None,
        root_in_non_md_file: bool = False,
        headings_only: bool = False,
        body_suppressed_ids: set[str] | None = None,
        render_policy: Any | None = None,
    ) -> str:
        """Render a Workflowy tree as minimal Markdown for GLIMPSE preview.

        In headings-only mode the result-side RenderPolicy supplies total
        source child counts (▸N, including completed/hidden children; ▸? if
        unknown). These decorate emission text only, never classification
        names, source nodes, membership, row identity or heading-level math.

        ``render_policy`` (Phase 0.5 Step 4, ap:EXECLDG): an optional
        :class:`~workflowy_mcp.cache_render_spec.RenderPolicy` (duck-typed here
        as ``Any`` to avoid any import cycle -- only its ``rebase_base_for``
        accessor is called) carrying the PER-FILE / PER-HEADING H1 REBASE
        BASELINE keyed by the RENDER-FOREST ``_index_path`` (the ONE coordinate
        system this walk seeds as ``(top_index,)`` and extends as
        ``index_path + (ci,)``). When supplied, the two rebase call-sites
        (the ``is_file_node`` branch and the bare-MD-heading-root branch) READ
        the shallowest-MD-depth baseline from the policy via
        ``render_policy.rebase_base_for(index_path)`` INSTEAD of recomputing
        ``_min_md_depth_in_subtree(node)`` inline. This is the Step-4
        relocation: the baseline is computed ONCE from the UNPRUNED
        document_forest (see :meth:`_compute_rebase_policy_for_forest`) and
        threaded in, so a later focus prune that removes off-path sibling
        headings can NOT shift the shallowest-visible depth (hazard-b becomes
        impossible by construction rather than a golden coin-flip -- v3.3 #2
        covers BOTH the file-node root and the bare-heading root).

        FALLBACK / PARITY: a render key ABSENT from the policy (or
        ``render_policy=None`` entirely -- every pre-Step-4 caller) falls back
        to computing ``_min_md_depth_in_subtree(node)`` inline, byte-for-byte
        as before. On the UNFOCUSED path (render_forest == document_forest) a
        present entry equals the inline result by construction, and a
        source-file / no-md-heading subtree (inline result ``None``) simply has
        NO policy entry, so the inline-``None`` fallback matches exactly --
        there is no ``None``-value vs absent-key ambiguity because only real
        (non-``None``) baselines are ever stored (see
        :meth:`_compute_rebase_policy_for_forest`).

        ``body_suppressed_ids`` (ap:DEPBOD, Aug 2026): a set of node UUIDs whose
        NOTE BODY must be WITHHELD while their HEADING still renders -- the
        surviving-``--deprecated`` header-only policy. It is a DERIVED
        PROJECTION FACT computed by ``build_expansion_plan`` (Phase 2) and
        threaded here as a side-channel render directive (exactly like
        ``focus_index_path`` / the collapse sets travel BESIDE the tree), never
        a per-node flag or a note mutation. Only the cache-projected SLICE
        paths ever produce it (Phase 2 runs there); the raw-root dump,
        Lightning Rod, and live-DOM paths pass None (no Phase 2 -> no set), so
        the behavior is byte-for-byte unchanged for them. It gates BOTH
        body-emit sites (``_emit_node_note`` AND the ``_md_content_body``
        embedded-Markdown branch that bypasses it) via the ONE per-node
        ``_body_suppressed`` boolean in ``visit()``. Default None => no body
        suppression anywhere.

        ===================================================================
        🛑🛑🛑 STOP — DO NOT REPORT THE "WE MIGHT NOT KNOW IF WE'RE IN A
        PYTHON/SOURCE FILE" PHANTOM BUG. READ THIS FIRST. 🛑🛑🛑
        ===================================================================
        This has been falsely re-reported as a bug in THREE separate agent
        sessions. IT IS NOT A BUG. Do not raise it again.

        The walk decides each node's regime (source-file vs Markdown-file vs
        folder vs plain) by THREADING the ``in_non_md_file`` flag DOWN the
        tree from a CACHE-DERIVED ROOT SEED (root_in_non_md_file, computed by
        the caller via _root_in_non_md_file_from_cache over the /nodes-export
        cache) and FLIPPING it as the DFS enters each visible Path:/Root:
        file/folder node. THIS IS DELIBERATELY AND PROVABLY BEHAVIORALLY
        EQUIVALENT to calling _classify_node_map_state (per-node cache regime)
        for every node, FOR THE CONNECTED VISIBLE TREE THIS COMPOSER RENDERS.

        WHY EQUIVALENT (the theorem, so no agent re-litigates it):
          • 'regime' == the nearest enclosing Path:/Root: header above a node.
          • The render input is ONE CONNECTED rooted subtree.
          • The root seed supplies the regime of any hidden ancestor that is
            ABOVE the visible root (e.g. the modal is zoomed strictly INSIDE
            foo.py and foo.py's FILE node is not in the sent tree) — read
            zoom-proof from the cache. So the root is correct.
          • Every file/folder boundary that lies WITHIN the visible tree is
            itself a visible node, and entering it re-seeds the flag for its
            subtree. So every interior boundary is correct.
          • Therefore the threaded flag at every node equals the nearest-
            header regime _classify_node_map_state would compute. QED.

        SO: a source node renders source-safe (its '#'-comment note body is
        fenced, see fence_hazards=True on the structural branch) WHETHER OR NOT
        its .py FILE node is visible in the DOM — because the ROOT SEED already
        accounted for the hidden ancestor. 'File node not in the DOM' is NOT a
        failure mode here. Do not 'fix' it.

        THE ONE TRUE RESIDUAL (already blessed by Dan, NOT a bug to report):
        a node whose UUID is NOT IN THE CACHE AT ALL. That is ONLY possible
        under a genuine DOM<->cache mismatch, which the docked modal ALREADY
        surfaces as the 'refresh the nodes cache' WARNING BAR (the UUID-set
        membership staleness in _build_modal_render_context). Dan's explicit position:
        that is FINE — an incorrect render alongside the refresh warning is
        acceptable; the user refreshes the cache and it renders correctly.
        There is NO other not-knowing case.

        (A future agent MAY switch to a precomputed per-node {uuid: regime}
        map ONLY if it ALSO adds DOM-parent-vs-cache-parent hierarchy
        staleness detection — otherwise per-node CACHE regime can be LESS live
        than the DOM-threaded flag after an un-refreshed Workflowy move. The
        threaded flag follows the LIVE DOM hierarchy; the cache may be stale.
        Net: the current threading is not just 'good enough', it is arguably
        MORE faithful to what the user currently sees. Leave it alone unless
        you have a concrete connected-tree counterexample.)
        ===================================================================

        SINGLE UNIFIED RENDERER (Dan, July 2026). There is now exactly ONE
        rendering path -- the unified interleaved walk -- used IDENTICALLY by
        both standard ``as_markdown`` GLIMPSE and the docked Markdown modal
        (via ``compose_markdown_modal_view``). The legacy ``markdown_heading_
        mode="structural"`` Workflowy-depth fallback was RETIRED: it had no
        users other than GLIMPSE's metadata-free-slice path, and its only
        distinguishing behavior (NOT rebasing a deeply-nested plain slice to
        H1) was a regression, not a feature. Every tree -- Markdown-mapped
        files, source files, MARKDOWN sentinels, markdown-content nodes, AND
        100%-plain non-file/non-Markdown subtrees -- now renders through the
        same walk, so GLIMPSE output equals modal output BY CONSTRUCTION.

        In the unified walk, Markdown Cartographer nodes are rebased by MD_PATH
        depth so the visible pseudo-document starts at '#', and pure structural
        (plain) subtrees rebase their shallowest visible node to H1 via the
        structural-run anchor (no more deep ###### headings for a slice rooted
        deep in Workflowy). (The legacy ``markdown_heading_mode`` and ``level``
        parameters were REMOVED, July 2026 -- they had become vestigial once the
        gate went unconditional, selecting no alternate renderer; all callers
        had defaulted them. The sole renderer is the unified walk below.)

        FOCUS IS UPSTREAM -- THE COMPOSER IS FOCUS-AGNOSTIC (Phase 0.5 Step 12b
        sub-commit 3b, ap:S12BSURG). This composer renders WHATEVER forest it is
        handed, in full. It no longer has any focus_path/focus_leaf/
        focus_index_path parameters and no in-walk option-Y pruning. A focused
        ("option Y") view -- root->N breadcrumb heading-only above N, then N's
        full subtree -- is produced UPSTREAM by the ONE shared materializer
        (``materialize_from_document_forest`` ->
        ``_focused_render_forest_with_origin``), which hands this walk the
        already-pruned, NOTE-PRESERVING ``render_forest`` plus a render-forest-
        keyed :class:`RenderPolicy`. Breadcrumb body-suppression then comes from
        that policy's OCCURRENCE / index-path-keyed set (consulted per node via
        ``render_policy.emit_body_false_for``), NOT from any tree mutation or
        in-walk sibling skipping. With ``render_policy=None`` every body
        renders -- a legacy/test-only shape: since Unit C (ap:W53A69) EVERY
        production caller, the bare live-DOM GLIMPSE included, materializes
        and passes the policy (unfocused producers get empty suppression sets,
        so the whole-document render is unchanged; a chronological one carries
        the occurrence-keyed chronological-ancestor cause).

        HISTORY: the legacy in-composer focus machinery (the focus_* params, the
        uuid-SET focus fallback, the index-path positional prune, and the
        sibling-skip during child descent) was the JS-twin "option Y" logic
        ported into Python in July 2026, then migrated onto the materializer in
        Steps 6-9 and DELETED here in Step 12b sub-commit 3b once every
        production caller fed the materializer's pruned forest instead. There is
        now exactly ONE focus authority in the system
        (``_iter_markdown_focus_rows`` + ``_resolve_focus_index_path`` +
        ``_node_uuid_at_index_path`` + the materializer's option-Y builder).

        ROOT REGIME SEED (Dan, 2026 — zoom-inside-source-file fix).
        ``root_in_non_md_file`` seeds the walk's ``in_non_md_file`` flag for
        the TOP-LEVEL node(s). The in-tree threading is only ever WRONG at the
        root: any Cartographer file/folder boundary that occurs WITHIN the
        received tree is itself a visible node and is detected + re-seeded
        correctly as the DFS descends. The ONLY boundary the walk cannot see is
        a non-Markdown FILE ancestor ABOVE the received root — e.g. the modal
        is zoomed strictly INSIDE ``foo.py`` so the ``foo.py`` FILE node is
        absent from the sent tree. Without a seed, the root (and its whole
        subtree) is treated as plain/unmapped, and a source-code note whose
        body has a ``#``-comment line the markdown-it detector reads as a
        heading is WRONGLY promoted to an H1 markdown-content node with its
        body emitted UNFENCED. Callers that know (via the cache-based,
        zoom-proof ``_classify_node_map_state``) that the render root sits
        INSIDE a non-Markdown source file pass ``root_in_non_md_file=True``;
        the source-file suppression then threads correctly to every descendant,
        while any visible ``.md`` file boundary inside the tree still clears it
        for its own subtree. Default False preserves prior behavior exactly
        (the common case where the file node IS present in the tree, or the
        tree is genuinely plain/Markdown). This is the Python side of the
        modal/GLIMPSE root-regime seed; see ``_build_modal_render_context`` and
        the GLIMPSE markdown caller.
        """
        if not nodes:
            return ""

        # DEPRECATED-BODY SUPPRESSION set (ap:DEPBOD): normalize to a set once so
        # the per-node membership test in visit() is O(1). None / empty => no
        # suppression (the common case for every non-slice path).
        _body_suppressed_ids: set[str] = (
            set(body_suppressed_ids) if body_suppressed_ids else set()
        )

        # REPOSITORY VIEW (U1, MasterSpec §5.7): the three gates G1–G3 below
        # read the policy flag ONCE. False (every policy the materializer
        # builds without the flag, and every render_policy=None caller) is
        # today's walk byte-for-byte; the projection has already cleaned the
        # names and notes the gates then render verbatim.
        _repository_mode = bool(getattr(render_policy, "repository_view", False))

        # ── MD_MODAL_PERF composer timing (temporary, behavior-neutral) ──────
        # Splits the composer into its two passes -- the collect_md PRE-PASS
        # (walks the whole tree, calls _md_depth_from_note_for_preview per
        # node) and the visit() RENDER pass -- and counts the expensive
        # per-node calls (md_depth parse + the markdown-it _note_body_has_
        # heading parse), so the giant-constant vs quadratic question is
        # answered directly. Logged under [MD_MODAL_PERF_COMPOSE]. Local import
        # keeps the module import surface untouched.
        import time as _perf_time
        _perf_compose_t0 = _perf_time.perf_counter()
        _perf_counts = {"md_depth": 0, "note_has_heading": 0, "visit": 0}

        # During DFS we build:
        #   - flat_md_nodes: list of (md_node, md_depth, owning_file_root_id)
        #     in DFS pre-order. owning_file_root_id is the UUID of the nearest
        #     ancestor whose note carries a Cartographer Path:/Root: header,
        #     i.e. the file-root node (e.g. '📘 root_file.md') for this MD AST
        #     node. When the owning_file_root_id changes from one MD node to
        #     the next in DFS order, we have crossed a file boundary and emit
        #     the bold path leader + separator.
        #   - nodes_by_id: flat dict (with synthesized parent_id pointers)
        #     so that resolve_cartographer_path_from_node(...) can walk
        #     parent_id back up to the first absolute Root:/Path: header.
        flat_md_nodes: list[tuple[dict[str, Any], int, str | None]] = []
        nodes_by_id: dict[str, dict[str, Any]] = {}
        # Whether the visible tree contains ANY Cartographer file/folder/root
        # node (a node whose note's first line is a Path:/Root: header). This
        # is what lets a PURE SOURCE-CODE slice (e.g. a .py/.js Cartographer
        # map with no Markdown headings anywhere) still take the unified
        # semantic walk below — so source files get the same per-file H1
        # promotion AND the resolved absolute-path leader that Markdown files
        # already get. Before this flag existed the branch gated on
        # flat_md_nodes alone, so an MD-free slice fell to the structural
        # fallback: no H1 reset (deep ###### headings) and, critically, no
        # abs-path leader — which made the on-disk file path of each mapped
        # file invisible/ambiguous in the GLIMPSE. Held in a one-element list
        # so the nested collect_md closure can set it without `nonlocal`,
        # matching the closure/dict style already used in this function.
        _has_path_node = [False]

        def collect_md(
            node_list: list[dict[str, Any]] | None,
            parent_id: str | None = None,
            current_file_root_id: str | None = None,
        ) -> None:
            for node in node_list or []:
                if not isinstance(node, dict):
                    continue
                nid = str(node.get("id") or node.get("uuid") or "")
                if nid:
                    # Shallow copy + synthesized parent_id so we don't mutate
                    # the GLIMPSE response payload.
                    shadow = dict(node)
                    shadow["parent_id"] = parent_id
                    nodes_by_id[nid] = shadow
                # Track file-root context as we descend: a node whose note
                # carries a Cartographer Path:/Root: header is the file-root
                # for itself and all its descendants (until/unless a deeper
                # descendant ALSO carries a fresh Path:/Root: header, which
                # is the normal Cartographer pattern for nested mapped files
                # under a folder hierarchy).
                node_file_root_id = current_file_root_id
                if parse_path_or_root_from_note(str(node.get("note") or "")):
                    node_file_root_id = nid or current_file_root_id
                    _has_path_node[0] = True
                _perf_counts["md_depth"] += 1
                depth = cls._md_depth_from_note_for_preview(str(node.get("note") or ""))
                if isinstance(depth, int) and depth > 0:
                    flat_md_nodes.append((node, depth, node_file_root_id))
                collect_md(
                    node.get("children") or [],
                    parent_id=nid or parent_id,
                    current_file_root_id=node_file_root_id,
                )

        collect_md(nodes)
        _perf_collect_ms = (_perf_time.perf_counter() - _perf_compose_t0) * 1000.0

        # Semantic Markdown mode: treat all visible Markdown-mapped nodes as one
        # pseudo-document and rebase the shallowest visible MD_PATH depth to H1.
        # When multiple Markdown files are visible in the same GLIMPSE, insert a
        # bold absolute-path leader line at each file boundary and a horizontal
        # rule separator BETWEEN files.
        #
        # File-boundary detection: every MD-mapped node carries an
        # owning_file_root_id (the UUID of the nearest ancestor whose note has
        # a Cartographer Path:/Root: header, i.e. the '📘 file.md' node).
        # When that owning id changes between consecutive MD nodes in DFS
        # order, we have crossed into a new file. We do NOT use md_depth==1
        # because a single Markdown file may legitimately contain multiple H1
        # headings throughout its body, and we must not split on those.
        #
        # The leader is resolved via resolve_cartographer_path_from_node(...)
        # so it transparently follows Cartographer's portability model
        # (absolute Root: + relative Path: chain → resolved absolute on-disk
        # path). The resolver is called with the file-root node's UUID so it
        # starts from the '📘 file.md' node and walks its ancestor chain.
        # A final horizontal rule is appended at the very end of the entire
        # preview as a clean closer when at least one file leader was emitted.
        # SINGLE UNIFIED RENDERER (Dan, July 2026): the walk below is now the
        # ONLY path. Previously this gated on (flat_md_nodes or _has_path_node)
        # so a metadata-free plain slice fell to a legacy Workflowy-depth
        # fallback; that fallback was retired (its sole behavior delta -- not
        # rebasing a deep plain slice to H1 -- was a regression). The walk
        # handles ALL tree shapes (files, md-headings, sentinels,
        # markdown-content nodes, and 100%-plain subtrees) identically for
        # GLIMPSE and the docked modal. ``flat_md_nodes`` / ``_has_path_node``
        # are still collected above because the walk's file-boundary + leader
        # logic consults them. (The old ``mode``/``markdown_heading_mode`` gate
        # was removed July 2026 -- there is no alternate renderer to select.)
        if True:
            # ===================================================================
            # UNIFIED interleaved walk (Dan, June 2026; sole renderer since
            # July 2026). This server-side composer is the ONE AND ONLY
            # Markdown renderer for both GLIMPSE markdown mode and the docked
            # modal. There was historically a behavior-equivalent in-browser JS
            # twin (collectVisibleMarkdownTree); it was demoted to a cold-socket
            # fallback and then DELETED in the July 2026 sole-renderer cleanup,
            # so there is no longer any twin to keep in sync.
            #
            # Previously this branch emitted ONLY Markdown-mapped nodes and
            # silently dropped every non-Markdown node, so a pure-Workflowy
            # subtree could not be rendered alongside a mapped file. Now we do
            # a single DFS over the WHOLE visible tree, emitting both node
            # classes and switching heading-level regime as we cross into and
            # out of Markdown files.
            #
            # HEADING-LEVEL MODEL (no global level; three contexts):
            #   FILE context (inside a mapped file): the file marker renders at
            #     H1 and the file's contents RESET to H1, for BOTH Markdown and
            #     SOURCE-CODE files. For a Markdown file, each heading's level
            #     is read from its OWN MD_PATH hash-count rebased so the file
            #     marker + the file's shallowest visible heading are H1
            #     (PER-FILE rebase via _min_md_depth_in_subtree); any
            #     promotion/demotion size renders correctly because each
            #     heading self-declares its depth. For a SOURCE file (any
            #     Path:/Root: node with no md-headings -- .py/.js/.ts/.vue/
            #     .sql/.sh/...), its descendants are AST/structural nodes, so
            #     we seed the structural run anchor at the file's child depth
            #     (depth + 1) and they render via the structural formula:
            #     direct children H1, their children H2, etc. This is what lets
            #     a deeply-nested source file reset to H1 just like Markdown.
            #   STRUCTURAL context (a contiguous run of non-md nodes): level is
            #     the node's absolute graph depth RELATIVE TO THE CURRENT RUN
            #     ANCHOR (top of structural_anchor_stack), + 1, floored at H1.
            #     Stateless in (depth - anchor), so a node that un-nests above
            #     the anchor clamps to H1 rather than going negative. The base
            #     anchor is the RENDER-ROOT depth (0), so OUTSIDE any effective
            #     block a structural node renders at its natural ROOT-RELATIVE
            #     level (root H1, child H2, ...). Entering a file/sentinel/
            #     markdown-content block PUSHES a child-depth anchor (so the
            #     block contents reset to H1); the post-order exit POPS it,
            #     restoring the enclosing (ultimately root-relative) anchor.
            #     handoff sec.3: exiting a block NO LONGER promotes the next
            #     sibling back to H1 -- it resumes at its root-relative level,
            #     PRECEDED by a heading-only BREADCRUMB DELIMITER (root -> that
            #     node's ancestors) so the reader is visibly relocated back
            #     into the global tree (see _emit_breadcrumb_delimiter).
            #   SENTINEL reset (a non-md node whose leading token is exactly
            #     'MARKDOWN', all caps; see _is_markdown_heading_reset_sentinel):
            #     renders the sentinel node itself at H1 and PUSHES an anchor so
            #     its descendants restart at H1 (anchor = sentinel depth + 1),
            #     popped on exit. Nearest-enclosing sentinel wins automatically.
            #     This is a manual H1 re-anchor for otherwise-unbounded nesting.
            #
            # MODEL levels span [1, 64]. RENDER is clamped to [1, 6] at emit
            # time via _render_hashes (render-only): the model math stays in
            # the full range, but the '#' run actually written never exceeds 6
            # so marked.parse / CommonMark always treat it as a heading rather
            # than spilling a literal '####### text' paragraph. This clamp
            # NEVER touches Workflowy, disk, or the Cartographer model.
            #
            # The Python-only multi-file PATH LEADER + horizontal-rule
            # separator behavior is preserved: at each Markdown file boundary
            # we emit a bold absolute-path leader (resolved via
            # resolve_cartographer_path_from_node) and a '---' rule between
            # files, with a closing '---' at the very end.
            # ===================================================================
            lines: list[str] = []

            # OPTION-Y FOCUS IS NOW UPSTREAM (Phase 0.5 Step 12b sub-commit 3b).
            # The composer is FOCUS-AGNOSTIC: it renders WHATEVER forest it is
            # handed. When a focused view is wanted, the caller passes the
            # already-pruned option-Y render_forest produced by the ONE shared
            # materializer (materialize_from_document_forest ->
            # _focused_render_forest_with_origin) plus a render-forest-keyed
            # RenderPolicy. Breadcrumb body-suppression comes from that policy's
            # OCCURRENCE / index-path-keyed set (consulted below), NOT from any
            # in-walk sibling pruning here. The legacy focus_path/focus_leaf/
            # focus_index_path params + the in-walk uuid-set / index-path
            # pruning that used to live here were DELETED in 3b once every
            # production caller had been migrated onto the materializer
            # (sub-commits 1-2); the composer now has exactly ONE focus
            # authority upstream and no focus state of its own.

            # @beacon[
            #   id=carto-rev-md-preview@min-md-depth-in-subtree,
            #   slice_labels=nexus--md-preview,
            #   kind=ast,
            #   comment=NESTED helper of the markdown-preview walk: shallowest MD_PATH heading depth among md-heading nodes in a subtree, used to PER-FILE rebase a whole Markdown file's heading hierarchy to one consistent base (file marker + shallowest visible heading -> H1). Mirrors JS minMdDepthInSubtree. (Tree-mapping test: a Python nested def.),
            # ]
            def _min_md_depth_in_subtree(node: dict[str, Any]) -> int | None:
                """Shallowest MD_PATH depth among md-heading nodes in subtree.

                Mirrors JS minMdDepthInSubtree: used to anchor a whole file's
                heading hierarchy to one consistent base so sibling headings of
                differing depth all offset correctly. Returns None if the
                subtree contains no md-heading nodes.
                """
                found: int | None = None
                stack = [node]
                while stack:
                    cur = stack.pop()
                    if not isinstance(cur, dict):
                        continue
                    d = cls._md_depth_from_note_for_preview(str(cur.get("note") or ""))
                    if isinstance(d, int) and d > 0:
                        if found is None or d < found:
                            found = d
                    for ch in cur.get("children") or []:
                        stack.append(ch)
                return found

            # STEP-4 REBASE RELOCATION (ap:EXECLDG): the ONE consult point for
            # the per-file / per-heading rebase baseline. Prefer the
            # precomputed RenderPolicy entry (keyed by this node's
            # render-forest ``index_path``, computed ONCE from the UNPRUNED
            # document_forest); fall back to the inline subtree walk when the
            # key is absent OR no policy was supplied. On the unfocused path a
            # present entry equals the inline result by construction; a
            # no-md-heading subtree stores NO entry so the inline ``None``
            # fallback matches exactly -- so this is byte-for-byte identical to
            # the pre-Step-4 inline calls, with the baseline now immune to a
            # focus prune shifting the shallowest-visible depth (hazard-b).
            def _rebase_baseline_for(
                index_path: tuple[int, ...], node: dict[str, Any]
            ) -> int | None:
                if render_policy is not None:
                    base = render_policy.rebase_base_for(index_path)
                    if base is not None:
                        return base
                return _min_md_depth_in_subtree(node)

            # Run-level state.
            #
            # STRUCTURAL-ANCHOR STACK (Dan, 2026-06-22 handoff -- file/sentinel
            # EXIT now resumes ROOT-RELATIVE structural levels instead of
            # promoting the next post-block node to H1). Historically a single
            # mutable ``structural_anchor_depth`` + a ``just_exited_file_node``
            # flag re-anchored the next structural node to ITS OWN depth on
            # file exit, so a sibling after a file block was promoted back to
            # H1 -- visually it looked like a brand-new H1 pseudo-document
            # rather than a return to the surrounding tree. The handoff retired
            # that: outside any effective block, structural level is computed
            # from a STABLE anchor (the render-root depth, normally 0), so the
            # post-block sibling renders at its natural root-relative level
            # (root H1, child H2, grandchild H3, ...).
            #
            # We model this with a STACK of anchor depths. ``visit`` reads the
            # TOP of the stack as the current structural-run anchor:
            #   * doc start: a single base anchor == the render-root depth (0).
            #   * entering a FILE node or a MARKDOWN sentinel or a
            #     markdown-content node: PUSH ``depth + 1`` so that block's
            #     contents reset to H1 (source-file AST descendants, sentinel
            #     descendants). POP on post-order exit, restoring the enclosing
            #     anchor -- so the next sibling resumes at the enclosing
            #     (ultimately root-relative) level.
            # ``structural_anchor_stack[-1]`` is always the live anchor; it is
            # never empty (the base anchor is never popped).
            #
            #   _state["just_exited_block"]    - True at doc start and set True
            #       again the moment any FILE / MARKDOWN-sentinel /
            #       markdown-content subtree closes (post-order). The next
            #       STRUCTURAL node consumes it to emit a heading-only
            #       BREADCRUMB DELIMITER chain (root -> that node's ancestors)
            #       before itself, visibly relocating the reader back into the
            #       global Workflowy structure after an H1 file block. Repeated
            #       ancestor headings are intentional -- the repetition IS the
            #       delimiter (handoff sec.3).
            #   _state["file_boundary_count"]  - number of file leaders emitted.
            #   _state["connected_file_seen"]  - (ap:MSFBP) True once ANY file
            #       node has been rendered in connected_subtree mode. Used to
            #       suppress the closing '---' terminator (connected mode emits
            #       NO root-level '---' breaks -- the hierarchy IS the
            #       separator). Standalone renders are unaffected.
            _state = {
                "just_exited_block": True,
                "file_boundary_count": 0,
                "connected_file_seen": False,
            }
            # The stable structural-run anchor stack. Base anchor == render-root
            # depth (0); never popped. See the big comment above.
            structural_anchor_stack: list[int] = [0]

            # Fence-aware "is this note body demonstrably Markdown?" detector,
            # imported lazily from markdown_roundtrip (same local-import pattern
            # this module uses for nexus_map_codebase helpers). This is the
            # canonical F12+1/F12+3 detector, so the GLIMPSE markdown-content
            # branch agrees byte-for-byte with the live recognizer. Resolved
            # once here; falls back to a no-op (always False) if the import is
            # somehow unavailable, so the markdown-content branch simply does
            # not fire and behavior reverts to the prior structural+fencing
            # path (fail-safe).
            try:
                from markdown_roundtrip import (  # type: ignore[import-not-found]
                    _note_body_has_heading as _note_body_has_heading_fn,
                )
            except Exception:
                def _note_body_has_heading_fn(_body: str) -> bool:  # type: ignore[misc]
                    return False

            # @beacon[
            #   id=carto-rev-md-preview@clamp-level,
            #   slice_labels=nexus--md-preview,
            #   kind=ast,
            #   comment=NESTED helper of the markdown-preview walk: clamp a MODEL heading level into the full [1,64] range (the model range, distinct from the render-only [1,6] clamp in _render_hashes). (Tree-mapping test: a Python nested def.),
            # ]
            def _clamp_level(n: int) -> int:
                return max(1, min(int(n), 64))

            # @beacon[
            #   id=carto-rev-md-preview@render-hashes,
            #   slice_labels=nexus--md-preview,
            #   kind=ast,
            #   comment=NESTED helper of the markdown-preview walk: RENDER-ONLY heading clamp -- emits a '#' run clamped to [1,6] so marked.parse/CommonMark always treats it as a heading (7+ would spill a literal '####### text' paragraph). Pure display transform; never touches Workflowy/disk/the Cartographer model. (Tree-mapping test: a Python nested def.),
            # ]
            def _render_hashes(level: int) -> str:
                # RENDER-ONLY heading clamp. The heading-level MODEL keeps the
                # full [1, 64] range (so file-rebasing / structural math is
                # correct), but the actual '#' run emitted into the rendered
                # pseudo-document is clamped to [1, 6] because the Markdown
                # renderer (marked.parse on the JS side; any CommonMark
                # consumer of this text) only treats up to 6 leading '#' as a
                # heading -- 7+ render as an ugly literal '####### text'
                # paragraph. Clamping to 6 means every level still shows AS A
                # HEADING. This is purely a display transform: it never touches
                # Workflowy, the on-disk file, or the Cartographer model.
                return "#" * max(1, min(int(level), 6))

            # @beacon[
            #   id=carto-rev-md-preview@emit-node-note,
            #   slice_labels=nexus--md-preview,
            #   kind=ast,
            #   comment=NESTED helper of the markdown-preview walk: emit a node's NOTE body into the rendered output -- option-Y above-leaf suppression (heading-only breadcrumb), optional Cartographer-metadata strip, Workflowy DOM-markup strip, and optional hazard-fencing (fence_hazards=True on the structural/source branch so '#'-comment lines never masquerade as headings). (Tree-mapping test: a Python nested def.),
            # ]
            def _emit_node_note(
                raw_note: str,
                *,
                fence_hazards: bool,
                above_leaf: bool = False,
                body_suppressed: bool = False,
            ) -> None:
                # OPTION-Y: a node STRICTLY ABOVE the focus leaf N is pure
                # breadcrumb context -- render its HEADING only, never its body
                # (above_leaf gates every emit site). When pruning is off,
                # above_leaf is always False and every body emits as before.
                if above_leaf:
                    return
                # DEPRECATED-BODY SUPPRESSION (ap:DEPBOD): a SURVIVING
                # --deprecated node renders HEADER-ONLY. Its heading is emitted
                # by the caller; here we withhold its body, exactly like the
                # above_leaf gate. False for every node not in
                # body_suppressed_ids, so ordinary bodies emit as before.
                if body_suppressed:
                    return
                # HEADINGS-ONLY: emit only the preserved beacon comment (if any),
                # no other note body. Runs AFTER above_leaf / body_suppressed so
                # focus-breadcrumb and deprecated-header policies take priority.
                # This is the token-slashing "titles only" GLIMPSE (structure
                # without content), now with the beacon comment preserved.
                if headings_only:
                    if suppress_metadata:
                        note = cls._strip_cartographer_metadata_from_note_for_preview(raw_note)
                        note = cls._strip_workflowy_dom_markup_for_preview(note)
                        if note.startswith("comment:"):
                            lines.append("")
                            lines.append(note.split("\n", 1)[0])
                            lines.append("")  # blank line after beacon comment
                    return
                note = (
                    cls._strip_cartographer_metadata_from_note_for_preview(raw_note)
                    if suppress_metadata
                    else raw_note
                )
                note = cls._strip_workflowy_dom_markup_for_preview(note)
                if fence_hazards:
                    note = cls._fence_structural_markdown_note_hazards_for_preview(note)
                if note.strip():
                    lines.append("")
                    lines.append(note.strip())

            # @beacon[
            #   id=carto-rev-md-preview@rewrite-embedded-md-heading-levels,
            #   slice_labels=nexus--md-preview,
            #   kind=ast,
            #   comment=NESTED helper of the markdown-preview walk: rewrite the heading lines of a MARKDOWN-IN-MARKDOWN note body so the shallowest embedded heading sits at container_level+1 (preserving the body's internal relative heading structure), fence-aware. Implements handoff sec.4 -- a plain node whose note body is Markdown is NO LONGER promoted to a fresh H1 block; its body is embedded one level beneath its containing node instead. (Tree-mapping test: a Python nested def.),
            # ]
            def _rewrite_embedded_markdown_heading_levels(
                note_body: str, container_level: int
            ) -> str:
                """Rewrite embedded Markdown heading levels relative to a base.

                handoff sec.4. A plain node whose NOTE body is itself Markdown
                is embedded ONE LEVEL beneath the containing node rather than
                promoted to a fresh H1 block. We find the heading lines in
                ``note_body`` (fence-aware, arbitrary 1..64 hash depth), compute
                the shallowest heading depth, and rewrite every heading so the
                shallowest maps to ``container_level + 1`` while preserving the
                body's internal relative offsets. Non-heading lines (prose,
                lists, fenced code, tables) are passed through verbatim;
                headings inside user-authored fences are NOT rewritten.

                The emitted '#' run is RENDER-clamped to [1, 6] via the same
                policy as ``_render_hashes`` so a deep embedded heading still
                shows AS a heading rather than spilling a literal '#######'
                paragraph; the relative MODEL math uses the full range first.
                """
                if not isinstance(note_body, str) or not note_body:
                    return note_body or ""

                import re as _re

                src = note_body.splitlines()
                fence_re = _re.compile(r"^ {0,3}(`{3,}|~{3,})")
                heading_re = _re.compile(r"^( {0,3})(#{1,64})(\s.*|$)")

                # PASS 1: find the shallowest heading depth OUTSIDE any fence.
                in_fence = False
                fence_char: str | None = None
                fence_len = 0
                min_depth: int | None = None
                for line in src:
                    m_fence = fence_re.match(line.rstrip())
                    if m_fence:
                        marker = m_fence.group(1)
                        if not in_fence:
                            in_fence = True
                            fence_char = marker[0]
                            fence_len = len(marker)
                        elif marker[0] == fence_char and len(marker) >= fence_len:
                            in_fence = False
                            fence_char = None
                            fence_len = 0
                        continue
                    if in_fence:
                        continue
                    m_h = heading_re.match(line)
                    if m_h:
                        d = len(m_h.group(2))
                        if min_depth is None or d < min_depth:
                            min_depth = d
                if min_depth is None:
                    # No embedded heading found outside a fence (should not
                    # happen -- the caller gates on _note_body_has_heading_fn --
                    # but be safe): nothing to rewrite.
                    return note_body

                target_base = container_level + 1

                # PASS 2: rewrite heading lines (fence-aware), pass everything
                # else through verbatim.
                out: list[str] = []
                in_fence = False
                fence_char = None
                fence_len = 0
                for line in src:
                    m_fence = fence_re.match(line.rstrip())
                    if m_fence:
                        marker = m_fence.group(1)
                        if not in_fence:
                            in_fence = True
                            fence_char = marker[0]
                            fence_len = len(marker)
                        elif marker[0] == fence_char and len(marker) >= fence_len:
                            in_fence = False
                            fence_char = None
                            fence_len = 0
                        out.append(line)
                        continue
                    if in_fence:
                        out.append(line)
                        continue
                    m_h = heading_re.match(line)
                    if not m_h:
                        out.append(line)
                        continue
                    indent, hashes, rest = m_h.group(1), m_h.group(2), m_h.group(3)
                    old_depth = len(hashes)
                    new_model = target_base + (old_depth - min_depth)
                    out.append(f"{indent}{_render_hashes(new_model)}{rest}")
                return "\n".join(out)

            # @beacon[
            #   id=carto-rev-md-preview@emit-breadcrumb-delimiter,
            #   slice_labels=nexus--md-preview,
            #   kind=ast,
            #   comment=NESTED helper of the markdown-preview walk: emit the heading-only structural BREADCRUMB DELIMITER (handoff sec.3) after a FILE/MARKDOWN-sentinel/markdown-content block closes. Re-renders the structural ancestor chain (render root -> the next structural node's parents) at root-relative heading levels, headings only (no bodies), so the reader is visibly relocated back into the global Workflowy tree rather than appearing nested inside the H1 block that just ended. Repeated ancestor headings are intentional -- the repetition IS the delimiter. RESET-AWARE (mirrored-branch sentinel fix): an ancestor flagged is_reset_boundary (a MARKDOWN sentinel, or a standalone-mode file node -- the kinds that pushed a child-depth structural anchor during their own visit) renders at H1 and re-anchors the remainder of the chain to its child depth, exactly as its anchor push did in the main walk, so a breadcrumb passing THROUGH a sentinel/file reproduces the block's original levels instead of drifting to raw root-relative depths. (Tree-mapping test: a Python nested def.),
            # ]
            def _emit_breadcrumb_delimiter(
                ancestors: list[tuple[int, str, bool]],
            ) -> None:
                """Emit a heading-only root->parent breadcrumb (handoff sec.3).

                ``ancestors`` is the chain of ``(graph_depth, display_name,
                is_reset_boundary)`` from the render root down to (but NOT
                including) the structural node about to be rendered. Each
                ancestor is emitted as a heading-only line at its ROOT-RELATIVE
                level (``graph_depth + 1`` with render_root_depth==0), clamped
                at H1 -- EXCEPT that an ancestor flagged ``is_reset_boundary``
                (a MARKDOWN sentinel, or a file node in standalone mode) renders
                at H1 and RE-ANCHORS the remainder of the chain to its own
                child depth, exactly as its structural-anchor push did in the
                main walk. Without this, a breadcrumb passing THROUGH a
                sentinel/file emitted the boundary and its descendants at raw
                root-relative depths (H4, H5, ...) while the content below
                resumed at the correct reset levels (H2) -- the mirrored-branch
                sentinel glitch. No note bodies. This repeats ancestor headings
                that may have appeared earlier in the document; the repetition
                is the deliberate delimiter that says "we have exited the file
                block and are back HERE in the global structure."
                """
                anchor = 0
                for anc_depth, anc_name, anc_is_reset in ancestors:
                    if anc_is_reset:
                        level = 1
                        anchor = anc_depth + 1
                    else:
                        level = _clamp_level((anc_depth - anchor) + 1)
                    lines.append(f"{_render_hashes(level)} {anc_name}")
                    lines.append("")

            def visit(
                node: dict[str, Any],
                depth: int,
                file_base: int | None,
                file_min_depth: int | None,
                in_non_md_file: bool = False,
                ancestors: list[tuple[int, str, bool]] | None = None,
                index_path: tuple[int, ...] = (),
            ) -> None:
                # index_path: this node's list-rooted child-index route (same
                # coordinate system as _iter_markdown_focus_rows._index_path).
                # Used as the render-forest key when consulting the RenderPolicy
                # for breadcrumb body-suppression and the H1 rebase baseline
                # (both keyed by render-forest index_path).
                # ancestors: the chain of (graph_depth, display_name,
                # is_reset_boundary) from the render root down to (but NOT
                # including) THIS node. Used to emit the heading-only
                # BREADCRUMB DELIMITER (handoff sec.3) when a structural node
                # is the first one after a file/sentinel/markdown-content
                # block closed -- so the reader is visibly relocated back into
                # the global Workflowy structure rather than appearing nested
                # inside the H1 block that just ended. The third element lets
                # the delimiter re-anchor the chain below a sentinel/file
                # ancestor exactly as the main walk did (see
                # _emit_breadcrumb_delimiter).
                #
                # in_non_md_file: are we currently INSIDE a non-Markdown
                # (source / folder) Cartographer file subtree? Threaded down so
                # the markdown-content-node branch can SKIP promotion inside a
                # .py/.js/etc. file (a '#'-comment line in source must never be
                # treated as a Markdown heading). Starts at the CACHE-DERIVED
                # root seed (root_in_non_md_file), not False, so a render root
                # zoomed strictly INSIDE a source file is handled even when the
                # FILE node is not in the sent tree.
                #
                # 🛑 NOT A BUG — DO NOT 'FIX' THIS BY CLASSIFYING EACH NODE. 🛑
                # Threading this flag down from the root seed is PROVABLY
                # behaviorally equivalent to calling _classify_node_map_state
                # per node for this connected visible tree (the root seed
                # covers hidden ancestors; visible file boundaries re-seed
                # their subtrees). See the STOP block atop
                # _build_markdown_preview_from_tree. The only not-knowing case
                # is an uncached node => DOM<->cache mismatch => the modal's
                # refresh-cache warning bar (Dan has accepted that). This has
                # been falsely reported as a bug 3x; do not make it 4.
                if not isinstance(node, dict):
                    return
                _perf_counts["visit"] += 1
                raw_name = str(node.get("name") or "Untitled").strip() or "Untitled"
                # G1 (REPOSITORY VIEW, §5.7): the heading text is the node's
                # name VERBATIM -- no DOM-markup strip (lossy on source text
                # like <T>), no [id] prefix, no metrics suffix; the
                # projection already composed the clean heading text.
                name = (
                    raw_name
                    if _repository_mode
                    else cls._strip_workflowy_dom_markup_for_preview(raw_name)
                )
                # CLASSIFICATION-NAME SNAPSHOT (headings-only sentinel fix):
                # name-based CLASSIFICATION predicates (the MARKDOWN reset
                # sentinel) must see the SEMANTIC name. The headings-only UUID
                # prefix below mutates `name` for EMISSION only; passing the
                # prefixed name to the sentinel detector makes its
                # leading-token test see the UUID's first segment instead of
                # 'MARKDOWN', so the H1 reset silently never fired in
                # headings-only renders.
                classification_name = name
                # HEADINGS-ONLY UUID PREFIX: when rendering in headings-only
                # mode, prefix every heading with [uuid] so the agent can act
                # on the node (tag, move, edit) without a separate full-mode
                # GLIMPSE to harvest UUIDs. Applied to `name` (the heading text)
                # so all 4 heading-emission sites AND the breadcrumb delimiter
                # ancestor chain pick it up automatically. `name` is
                # EMISSION-ONLY below this point -- classification predicates
                # must use classification_name. Non-headings-only renders are
                # unaffected. G1 (repository view): the view removes every
                # node handle and metric, so the whole prefix block is off.
                if headings_only and not _repository_mode:
                    _ho_uuid = str(node.get("id") or node.get("uuid") or "")
                    if _ho_uuid:

                        # SHORT HEADING IDS ([ap:0M6VP8] part a + CF-22/O3):
                        # the bracketed id prints the node's short
                        # resolver-compatible handle -- 8 hex, lengthened just
                        # enough to be unique across the pinned cache when the
                        # 8-hex prefix collides (the ONE authority
                        # unique_short_uuid_prefix, the same "short" the
                        # resolve verbs return; the policy carries the id
                        # universe's collision index exactly like it carries
                        # direct_child_counts). full_uuid_headings (the
                        # full_uuids opt-in) prints the full UUID instead. A
                        # caller that passes no policy (ad-hoc DOM renders)
                        # still gets the 8-hex short form; lengthening needs
                        # the cache-side index.
                        if getattr(render_policy, "full_uuid_headings", False):
                            _ho_id = _ho_uuid
                        else:
                            _ho_id = unique_short_uuid_prefix(
                                _ho_uuid,
                                getattr(render_policy, "uuid_prefix_collisions", None),
                            )
                        # END-OF-LINE METADATA ([ap:UH0UOU]): ONE emitter for
                        # the whole suffix -- dock.peek's four-field
                        # vocabulary when the policy carries the render's
                        # source_metrics index, the legacy child-count-only
                        # suffix when it does not, and NOTHING on a managed
                        # source line (Cartographer/beacon markers in the
                        # note's first line -- that line is source code).
                        name = (
                            f"[{_ho_id}] {name}"
                            + cls._headings_line_metadata_suffix(
                                _ho_uuid,
                                str(node.get("note") or ""),
                                render_policy,
                            )
                        )
                raw_note = str(node.get("note") or "")
                # OCCURRENCE-KEYED BODY SUPPRESSION -- POLICY-DRIVEN ONLY (3b).
                # `above_leaf` means 'this occurrence is an ancestor whose body
                # is withheld -> render its heading but suppress its body':
                # a focus BREADCRUMB ancestor, or -- since U6 (ap:E03BN3) -- a
                # CHRONOLOGICAL-ANCESTOR occurrence (every non-leaf of the
                # final render forest on a chronological render; both causes
                # are occurrence/index-path keyed and ride the SAME render_key
                # consult). The focused
                # render_forest is now produced UPSTREAM by the materializer, so
                # the composer no longer computes focus positions itself: it
                # starts False and is set purely from the RenderPolicy's
                # OCCURRENCE / index-path-keyed cause sets (keyed by this
                # node's render-forest index_path -- the SAME coordinate the
                # materializer computed strict-prefix keys in). render_policy=
                # None (an unfocused caller) leaves above_leaf False, so every
                # body-emit gate renders bodies -- byte-for-byte the prior
                # whole-document behavior. Deprecated-cause suppression is folded
                # into _body_suppressed below (uuid keyed), not here.
                _node_uuid = str(node.get("id") or node.get("uuid") or "")
                above_leaf = False
                if render_policy is not None and render_policy.emit_body_false_for(
                    render_key=index_path, uuid=None, include_deprecated=False
                ):
                    above_leaf = True
                # DEPRECATED-BODY SUPPRESSION (ap:DEPBOD): is THIS node a
                # surviving --deprecated node whose body must be withheld? The
                # ONE per-node boolean the spec calls for -- computed once here
                # and consulted at BOTH body-emit sites (the _emit_node_note
                # helper AND the _md_content_body embedded-Markdown branch that
                # bypasses it). It composes with the other body gates exactly
                # like above_leaf: heading still renders, body does not. Empty
                # set (the common non-slice case) => always False => unchanged.
                _body_suppressed = bool(
                    _body_suppressed_ids and _node_uuid in _body_suppressed_ids
                )
                # STEP-6 POLICY-DRIVEN DEPRECATED SUPPRESSION (ap:DEPBOD via
                # the materializer). On the materialized path the DEPBOD set is
                # carried on render_policy (uuid keyed), NOT via the legacy
                # body_suppressed_ids param (which the materialized caller
                # leaves None). Consult the policy's deprecated cause by uuid;
                # OR it into the same per-node boolean so BOTH body-emit sites
                # (the _emit_node_note helper AND the _md_content_body embed)
                # honor it exactly like the legacy set. include_deprecated=True
                # here because the MARKDOWN composer consumes the deprecated
                # cause (the full/UUID serializer will pass False -- v3.1 #2 /
                # v3.2(a)). render_policy=None leaves this unchanged.
                if render_policy is not None and render_policy.emit_body_false_for(
                    render_key=None, uuid=_node_uuid, include_deprecated=True
                ):
                    _body_suppressed = True
                # is_file_node is TRUE for ANY Cartographer file/folder/root
                # node (a node whose note's first line is a Path:/Root: header),
                # Markdown OR source code. (Historically named is_md_file from
                # when only Markdown files reached this branch; renamed because
                # the unified walk now resets headings to H1 inside source
                # files too. A single is_file_node predicate suffices because
                # md-headings self-declare depth and source-file descendants
                # fall through to the structural branch.)
                is_file_node = bool(parse_path_or_root_from_note(raw_note))
                md_depth = cls._md_depth_from_note_for_preview(raw_note)
                is_md_heading = isinstance(md_depth, int) and md_depth > 0
                # G2 (REPOSITORY VIEW, §5.7): every node is classified
                # STRUCTURAL -- no file branch (no bold abs-path leader, no
                # '---' rules), no MD-heading branch, no MARKDOWN sentinel,
                # no breadcrumb delimiter. Levels follow the structural
                # formula (file H1, entries by depth); the projected forest
                # carries nothing the branches would misfire on, but the
                # gate is deterministic regardless of note content.
                if _repository_mode:
                    is_file_node = False
                    md_depth = None
                    is_md_heading = False

                child_file_base = file_base
                child_file_min_depth = file_min_depth
                # Post-order control flags (ap:MSFBP): decided at ENTRY so the
                # post-order block agrees with what this branch actually did,
                # rather than re-testing is_file_node there. In connected_subtree
                # mode a file node pushes NO structural anchor and arms NO
                # post-file breadcrumb delimiter, so both must be False; in
                # standalone mode a file node sets both True (today's behavior).
                # A MARKDOWN sentinel always pushes+arms in BOTH modes.
                pushed_structural_anchor = False
                arm_exit_breadcrumb = False
                # Propagate the inside-a-non-markdown-file flag to children by
                # default; the file branch overrides it (a Markdown file clears
                # it, a source/folder file sets it). Lets the markdown-content
                # branch fire for a Markdown-content node OUTSIDE any file or
                # INSIDE a Markdown file, while staying disabled inside a
                # .py/.js/etc. source file.
                child_in_non_md_file = in_non_md_file

                if is_file_node:
                    # FILE-BOUNDARY PRESENTATION (ap:MSFBP). Two regimes share
                    # this branch; only the LEVEL + '---' separators + post-file
                    # breadcrumb-delimiter arming differ. The md/source/folder
                    # distinction (child_in_non_md_file, the rebase baseline)
                    # is IDENTICAL in both regimes.
                    #
                    #  * standalone_blocks (DEFAULT): the file marker resets to
                    #    H1, its contents reset to H1 (child_file_base=1 + a
                    #    pushed child-depth structural anchor), file blocks are
                    #    separated by '---' rules, and exit arms the breadcrumb
                    #    delimiter. Byte-for-byte today's behavior.
                    #  * connected_subtree (multi-select covering render): the
                    #    file marker renders at its NATURAL STRUCTURAL level
                    #    (not H1), contents rebase UNDER it (child_file_base =
                    #    file_level + 1, NO pushed anchor so source AST
                    #    descendants nest under the file via the enclosing
                    #    structural anchor), NO '---' separators, and exit arms
                    #    NO breadcrumb delimiter (the hierarchy IS the
                    #    separator; nothing to re-anchor back to).
                    connected_mode = (
                        render_policy is not None
                        and getattr(
                            render_policy, "file_boundary_mode", "standalone_blocks"
                        )
                        == "connected_subtree"
                    )
                    # File node level: H1 in standalone; the structural formula
                    # (depth relative to the current run anchor) in connected.
                    if connected_mode:
                        file_node_level = _clamp_level(
                            (depth - structural_anchor_stack[-1]) + 1
                        )
                    else:
                        file_node_level = 1
                    # File boundary: emit a '---' rule (between files only,
                    # STANDALONE only), then the file marker, then the bold
                    # abs-path leader BELOW the marker. The leader sits below
                    # (not above) the heading so it reads as the heading's lead
                    # content rather than floating above it -- easier on the eye.
                    _state["file_boundary_count"] += 1
                    if not connected_mode and _state["file_boundary_count"] > 1:
                        lines.append("")
                        lines.append("---")
                        lines.append("")
                    abs_path_leader: str | None = None
                    nid = str(node.get("id") or node.get("uuid") or "")
                    # ZOOM-PROOF LEADER (modal server-render): when the caller
                    # supplies an abs_path_overrides map (resolved server-side
                    # against the /nodes-export CACHE, which has the full
                    # ancestor chain regardless of how deep the user is zoomed),
                    # prefer it. The visible-tree-only resolution below cannot
                    # see Root:/folder ancestors ABOVE the zoomed modal root, so
                    # without this the leader would silently vanish under zoom.
                    # When no override is present (standard GLIMPSE, abs_path_
                    # overrides=None), behavior is unchanged.
                    if abs_path_overrides and nid in abs_path_overrides:
                        _ov = abs_path_overrides.get(nid)
                        if isinstance(_ov, str) and _ov:
                            abs_path_leader = _ov
                    if abs_path_leader is None:
                        try:
                            resolved = resolve_cartographer_path_from_node(
                                node_id=nid,
                                nodes_by_id=nodes_by_id,
                            )
                            ap = resolved.get("abs_path")
                            if isinstance(ap, str) and ap:
                                abs_path_leader = ap
                        except Exception:
                            abs_path_leader = None
                    lines.append(f"{_render_hashes(file_node_level)} {name}")
                    if abs_path_leader:
                        lines.append("")
                        lines.append(f"**{abs_path_leader}**")
                    _emit_node_note(
                        raw_note,
                        fence_hazards=False,
                        above_leaf=above_leaf,
                        body_suppressed=_body_suppressed,
                    )
                    # child_file_base is the H1-rebase base for this file's
                    # Markdown-heading descendants. Standalone: 1 (file resets
                    # to H1). Connected: file_node_level + 1, so the file's
                    # shallowest md heading sits one level BELOW the file node
                    # (a file at H4 -> its shallowest heading at H5), preserving
                    # the file's internal relative heading structure while
                    # nesting the whole file under the connected spine.
                    child_file_base = (file_node_level + 1) if connected_mode else 1
                    # STEP-4 REBASE RELOCATION (ap:EXECLDG): prefer the
                    # precomputed policy baseline (keyed by this node's
                    # render-forest index_path) over the inline subtree walk.
                    # A key ABSENT from the policy -- or no policy at all --
                    # falls back to the inline compute, byte-for-byte as before
                    # (source files have no md-headings => inline None => no
                    # policy entry => the fallback None matches exactly).
                    child_file_min_depth = _rebase_baseline_for(
                        index_path, node
                    )
                    # SOURCE-FILE (non-Markdown) support: a file whose subtree
                    # has NO md-headings (a .py/.js/.ts/.vue/.sql/.sh file, or
                    # any mapped file whose visible content is AST/structural
                    # nodes rather than Markdown headings) must still reset its
                    # descendants to H1 at the file boundary, exactly like a
                    # Markdown file does. Those descendants are NOT md-heading
                    # nodes, so they fall through to the structural branch
                    # below; we therefore seed the structural run anchor at the
                    # file's child depth (depth + 1) so the file's direct
                    # children render at H1, their children at H2, and so on --
                    # giving any deeply-nested source file the same clean H1
                    # reset Markdown files already enjoy. Harmless for Markdown
                    # files: their md-heading descendants use MD_PATH rebasing
                    # and ignore the structural anchor entirely.
                    #
                    # STANDALONE: PUSH a child-depth structural anchor for this
                    # file's subtree (popped on post-order exit), so siblings
                    # AFTER the file resume at the enclosing (root-relative)
                    # anchor rather than being promoted back to H1 (handoff
                    # sec.3), and arm the post-file breadcrumb delimiter. Source
                    # AST descendants (no md headings) reset to H1 via this
                    # child-depth anchor.
                    # CONNECTED: do NOT push and do NOT arm -- source AST
                    # descendants then nest UNDER the file node via the
                    # ENCLOSING structural anchor (the file's own level), which
                    # is exactly the 'contents nest under the file node' intent;
                    # and with no file block to 'exit' there is nothing to
                    # re-anchor back to, so no breadcrumb delimiter fires.
                    if not connected_mode:
                        structural_anchor_stack.append(depth + 1)
                        pushed_structural_anchor = True
                        arm_exit_breadcrumb = True
                    else:
                        _state["connected_file_seen"] = True
                    _state["just_exited_block"] = False
                    # Determine whether THIS file is a Markdown file or a
                    # source/folder node. A Markdown file's Path: value ends in
                    # .md/.markdown; a folder carries a bare/Root: value; a
                    # source file ends in another extension. Inside a Markdown
                    # file, md-content promotion is allowed (clear the flag);
                    # inside a source file it is suppressed (set the flag). A
                    # folder is not itself a non-markdown FILE, so it leaves the
                    # inherited flag as-is (its own md/source file children
                    # re-decide on entry): Markdown file -> clear the flag,
                    # source file -> set it, folder -> inherit.
                    _pv = parse_path_or_root_from_note(raw_note) or ""
                    _pv_low = _pv.strip().lower()
                    _pv_basename = _pv_low.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
                    if _pv_low.endswith(".md") or _pv_low.endswith(".markdown"):
                        child_in_non_md_file = False  # Markdown file
                    elif "." in _pv_basename:
                        child_in_non_md_file = True  # source file (has an extension, not .md)
                    # else: folder / Root: (bare segment, no extension) -> inherit
                elif is_md_heading:
                    # Markdown heading: level from its own MD_PATH depth,
                    # per-file-rebased. If we somehow have no file context
                    # (root is itself a mapped heading), anchor a fresh file
                    # ctx at H1.
                    base = file_base
                    min_d = file_min_depth
                    if base is None:
                        base = 1
                        # STEP-4 REBASE RELOCATION (ap:EXECLDG, v3.3 #2): the
                        # bare-MD-heading-ROOT baseline is ALSO taken from the
                        # policy (same render-forest index_path key), covering
                        # the zoomed-to-a-bare-heading case so hazard-b cannot
                        # survive there either. Inline fallback on an absent
                        # key / no policy, unchanged.
                        min_d = _rebase_baseline_for(index_path, node)
                        if min_d is None:
                            min_d = md_depth or 1
                    md = md_depth or min_d
                    level = _clamp_level(base + (md - min_d))
                    lines.append(f"{_render_hashes(level)} {name}")
                    _emit_node_note(
                        raw_note,
                        fence_hazards=False,
                        above_leaf=above_leaf,
                        body_suppressed=_body_suppressed,
                    )
                    child_file_base = base
                    child_file_min_depth = min_d
                elif (not _repository_mode) and cls._is_markdown_heading_reset_sentinel(
                    classification_name
                ):
                    # MARKDOWN RESET SENTINEL: render at H1 and PUSH a
                    # child-depth anchor so descendants restart at H1 (popped
                    # on post-order exit). handoff sec.3: on EXIT the next
                    # sibling resumes at the enclosing root-relative anchor with
                    # a breadcrumb delimiter -- NOT a fresh H1 run.
                    lines.append(f"{_render_hashes(1)} {name}")
                    _emit_node_note(
                        raw_note,
                        fence_hazards=True,
                        above_leaf=above_leaf,
                        body_suppressed=_body_suppressed,
                    )
                    # A MARKDOWN sentinel is a structural reset boundary in
                    # BOTH file-boundary modes (it is NOT a file node -- the
                    # connected/standalone distinction is about FILE boundaries
                    # only). It always PUSHES a child-depth anchor and arms the
                    # exit breadcrumb, exactly as before.
                    structural_anchor_stack.append(depth + 1)
                    pushed_structural_anchor = True
                    arm_exit_breadcrumb = True
                    _state["just_exited_block"] = False
                    child_file_base = None
                    child_file_min_depth = None
                else:
                    # STRUCTURAL node (a plain non-file, non-md-heading,
                    # non-sentinel Workflowy node). Two sub-cases share the SAME
                    # heading-level computation and the SAME post-block-exit
                    # breadcrumb delimiter; they differ only in how the NOTE
                    # BODY is emitted:
                    #   (a) MARKDOWN-CONTENT body (handoff sec.4): the note body
                    #       is itself demonstrably Markdown (>=1 heading,
                    #       fence-aware) AND we are NOT inside a non-Markdown
                    #       source file. The node renders at its NORMAL
                    #       structural level (NOT promoted to H1), and its body
                    #       headings are EMBEDDED one level deeper
                    #       (container_level + 1) via
                    #       _rewrite_embedded_markdown_heading_levels, preserving
                    #       the body's internal relative structure. It is NOT a
                    #       structural boundary and does NOT re-anchor -- a
                    #       following sibling resumes at the same surrounding
                    #       level. (Retraction of the old July-2026 design that
                    #       promoted such a node to a fresh H1 block.)
                    #   (b) ORDINARY body: emitted with hazard-fencing so a
                    #       literal '#'-comment line (e.g. source code) can
                    #       never masquerade as a heading (handoff sec.5).
                    #
                    # BREADCRUMB DELIMITER (handoff sec.3): if this is the FIRST
                    # structural node after a file/sentinel/markdown-content
                    # block closed (_state['just_exited_block']), emit the
                    # heading-only ancestor chain (root -> this node's parents)
                    # at root-relative levels BEFORE this node, so the reader is
                    # visibly relocated back into the global tree. The doc-start
                    # case (just_exited_block True before anything was emitted)
                    # has no ancestors above the first top-level node, so the
                    # breadcrumb is naturally empty there.
                    if _state["just_exited_block"]:
                        _state["just_exited_block"] = False
                        _emit_breadcrumb_delimiter(ancestors or [])
                    anchor = structural_anchor_stack[-1]
                    level = _clamp_level((depth - anchor) + 1)
                    lines.append(f"{_render_hashes(level)} {name}")
                    if _repository_mode:
                        # G3 (REPOSITORY VIEW, §5.7): the body is the note
                        # VERBATIM in both modes -- no metadata strip, no DOM
                        # strip, no hazard fence, no embedded-Markdown branch
                        # -- still honouring the above_leaf /
                        # body_suppressed gates (the projection assembled the
                        # body pieces, fenced where needed).
                        if not above_leaf and not _body_suppressed and raw_note.strip():
                            lines.append("")
                            lines.append(raw_note.strip())
                    else:
                        _perf_eval_note_heading = (
                            not headings_only
                            and not in_non_md_file
                            and not above_leaf
                            # DEPRECATED-BODY SUPPRESSION (ap:DEPBOD): a surviving
                            # --deprecated node emits NO body, so it also takes NO
                            # markdown-in-markdown embedding branch. Folding
                            # _body_suppressed into this precondition disables BOTH
                            # the (expensive) _note_body_has_heading probe AND the
                            # _md_content_body embed for such a node -- the CRITICAL
                            # second body-emit site the spec calls out (it bypasses
                            # _emit_node_note, so gating _emit_node_note alone would
                            # leak the embedded-Markdown body).
                            and not _body_suppressed
                        )
                        if _perf_eval_note_heading:
                            _perf_counts["note_has_heading"] += 1
                        _md_content_body = (
                            _perf_eval_note_heading
                            and _note_body_has_heading_fn(
                                cls._strip_cartographer_metadata_from_note_for_preview(
                                    raw_note
                                )
                            )
                        )
                        if _md_content_body:
                            # (a) Embed the Markdown-in-Markdown body one level
                            # beneath this node. Strip Cartographer metadata (when
                            # suppress_metadata) and Workflowy DOM markup exactly as
                            # _emit_node_note does, then rewrite heading levels to
                            # container_level + 1. No hazard-fencing (the headings
                            # are intentional content here).
                            _body = (
                                cls._strip_cartographer_metadata_from_note_for_preview(
                                    raw_note
                                )
                                if suppress_metadata
                                else raw_note
                            )
                            _body = cls._strip_workflowy_dom_markup_for_preview(_body)
                            _body = _rewrite_embedded_markdown_heading_levels(
                                _body, level
                            )
                            if _body.strip():
                                lines.append("")
                                lines.append(_body.strip())
                        else:
                            # (b) Ordinary structural body -- hazard-fenced. Also
                            # gated by _body_suppressed (belt-and-suspenders: when
                            # _body_suppressed is True the _md_content_body branch
                            # above is already False, so control reaches here, and
                            # the helper's own body_suppressed gate withholds the
                            # body -- so a surviving --deprecated node with a plain
                            # (non-embedded-Markdown) body is suppressed too).
                            _emit_node_note(
                                raw_note,
                                fence_hazards=True,
                                above_leaf=above_leaf,
                                body_suppressed=_body_suppressed,
                            )
                    child_file_base = None
                    child_file_min_depth = None

                lines.append("")
                # Child ancestor chain for the breadcrumb delimiter: this node
                # (graph_depth, display name, is-reset-boundary) appended to
                # the inherited chain. Children that are the first structural
                # node after a block exit use this to re-render the
                # root->parent breadcrumb. The third element is
                # pushed_structural_anchor -- True EXACTLY for the node kinds
                # that reset their subtree to H1 this visit (a MARKDOWN
                # sentinel always; a file node in standalone mode; False for
                # md-headings / markdown-content / plain structural /
                # connected-mode files) -- so the delimiter can re-anchor the
                # chain below this ancestor at H1 exactly as the main walk did,
                # instead of emitting the boundary and its descendants at raw
                # root-relative depths (the mirrored-branch sentinel glitch).
                # Being computed at visit time from classification_name /
                # raw_note, the flag is immune to the headings-only UUID prefix
                # in `name` (the trap behind the headings-only sentinel fix).
                _child_ancestors = (ancestors or []) + [
                    (depth, name, pushed_structural_anchor)
                ]
                # DESCEND INTO ALL CHILDREN (Phase 0.5 Step 12b sub-commit 3b).
                # The composer no longer prunes for focus -- option-Y sibling
                # pruning now happens UPSTREAM in the materializer, which hands
                # this walk the already-pruned render_forest. We still enumerate
                # ALL children (sentinels included) so `ci` matches the index
                # slot _iter_markdown_focus_rows assigns (both enumerate every
                # child) -- the child's index_path is index_path+(ci,), the
                # coordinate the RenderPolicy's breadcrumb/rebase keys are keyed
                # by. There is no longer any SKIP decision: whatever forest we
                # were handed is rendered in full.
                for ci, child in enumerate(node.get("children") or []):
                    _child_index_path = index_path + (ci,)
                    visit(
                        child,
                        depth + 1,
                        child_file_base,
                        child_file_min_depth,
                        child_in_non_md_file,
                        _child_ancestors,
                        _child_index_path,
                    )

                # POST-ORDER (ap:MSFBP -- flag-driven, NOT is_file_node-driven).
                # A block that PUSHED a child-depth anchor on entry must POP it
                # now -- restoring the enclosing (ultimately root-relative)
                # structural anchor. A block that armed the exit breadcrumb
                # arms just_exited_block so the next structural node anywhere
                # (incl. a shallower sibling reached as DFS unwinds) emits the
                # breadcrumb delimiter and resumes at its root-relative level
                # (handoff sec.3).
                #   * STANDALONE file / MARKDOWN sentinel: pushed + armed ->
                #     pop + arm (today's behavior, byte-for-byte).
                #   * CONNECTED file: pushed NOTHING and armed NOTHING -> the
                #     file's contents nested under the file node via the
                #     enclosing anchor, and there is no block to 'exit', so
                #     neither pop nor arm fires. (The markdown-content node is
                #     likewise NOT a boundary -- it never sets either flag --
                #     per handoff sec.4.)
                # These flags are decided at branch ENTRY so entry and exit can
                # never disagree (the one real risk in growing a second file
                # regime).
                if pushed_structural_anchor:
                    if len(structural_anchor_stack) > 1:
                        structural_anchor_stack.pop()
                if arm_exit_breadcrumb:
                    _state["just_exited_block"] = True

            _perf_visit_t0 = _perf_time.perf_counter()
            for _ti, top in enumerate(nodes):
                # ROOT REGIME SEED: in_non_md_file starts from the caller's
                # cache-derived verdict (see docstring). For standard GLIMPSE /
                # whole-tree renders this is False, unchanged. When the modal /
                # GLIMPSE root is known (via _classify_node_map_state) to live
                # INSIDE a non-Markdown source file whose FILE node is above
                # the received root, this is True so source-code '#'-comment
                # notes are not mis-promoted to Markdown headings. Visible .md
                # boundaries inside the tree still re-seed their own subtrees.
                #
                # index_path is seeded list-rooted as (top_index,) so it shares
                # the EXACT coordinate system _iter_markdown_focus_rows uses
                # (which also seeds each top with (ti,)). It is the render-forest
                # key the RenderPolicy (breadcrumb body-suppression + rebase
                # baseline) is keyed by.
                visit(top, 0, None, None, root_in_non_md_file, None, (_ti,))

            # Closing section break at the very end of the entire rendered
            # forest. Harmless if there was only a single file; gives a clean
            # terminator either way. SUPPRESSED (ap:MSFBP) when the render used
            # connected_subtree mode for its file(s): connected mode emits NO
            # root-level '---' breaks (the hierarchy is the separator), so the
            # closing terminator would be an out-of-place rule. Standalone
            # renders are unaffected (byte-for-byte today's behavior).
            if _state["file_boundary_count"] > 0 and not _state["connected_file_seen"]:
                lines.append("---")
            try:
                _perf_visit_ms = (_perf_time.perf_counter() - _perf_visit_t0) * 1000.0
                _perf_total_ms = (_perf_time.perf_counter() - _perf_compose_t0) * 1000.0
                log_event(
                    f"compose collect_md_calls={_perf_counts['md_depth']} "
                    f"note_has_heading_calls={_perf_counts['note_has_heading']} "
                    f"visit_nodes={_perf_counts['visit']} "
                    f"collect_ms={_perf_collect_ms:.1f} visit_ms={_perf_visit_ms:.1f} "
                    f"total_ms={_perf_total_ms:.1f} out_len={len(chr(10).join(lines))}",
                    "MD_MODAL_PERF_COMPOSE",
                )
            except Exception:
                pass
            return "\n".join(lines).strip()

    # ------------------------------------------------------------------
    # Docked Markdown modal: SERVER-SIDE composition (Dan, July 2026).
    #
    # These two methods make the Python composer the SOLE renderer for the
    # docked Markdown modal (the in-browser JS twin collectVisibleMarkdownTree
    # that previously composed locally was demoted to a cold-socket fallback
    # and then DELETED in the July 2026 sole-renderer cleanup). The browser
    # sends its VISIBLE tree; the server composes the per-row Markdown STRING
    # and returns it; the browser renders that string to HTML with its existing
    # marked + CSS pipeline (unchanged). On a cold socket / server error the
    # browser shows a clear "server unavailable" message in the dock rather
    # than composing anything locally. The win is CANONICAL, ZOOM-PROOF
    # classification: map-state / ancestry / abs-path leaders come from the
    # /nodes-export CACHE (full parent chain regardless of zoom depth), and
    # "is this note body Markdown?" uses the canonical markdown-it detector
    # _note_body_has_heading on the DOM-sent note (freshest content).
    # ------------------------------------------------------------------

    @staticmethod
    # @beacon[
    #   id=carto-rev-md-modal@normalize-visible-tree,
    #   slice_labels=nexus--md-preview,live-dom,
    #   kind=ast,
    #   comment=Coerce the browser's docked-modal payload ({root,children} or a nested root) into one nested root node dict for the markdown-preview composer; returns None when unusable.,
    # ]
    def _normalize_modal_visible_tree(
        visible_tree: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """Coerce the browser payload into a single nested root node dict.

        Accepts either ``{"root": {id,name,note}, "children": [...]}`` (the
        shape the JS modal sends, mirroring the bulk handlers) or an already
        nested ``{id,name,note,children:[...]}`` root. Returns a nested root
        node (children under ``children``), or None when unusable.
        """
        if not isinstance(visible_tree, dict):
            return None
        if isinstance(visible_tree.get("root"), dict):
            root = dict(visible_tree["root"])
            kids = visible_tree.get("children")
            if isinstance(kids, list):
                root["children"] = kids
            elif not isinstance(root.get("children"), list):
                root["children"] = []
            return root
        if visible_tree.get("id") or visible_tree.get("uuid"):
            root = dict(visible_tree)
            if not isinstance(root.get("children"), list):
                root["children"] = []
            return root
        return None

    @staticmethod
    # @beacon[
    #   id=carto-rev-md-modal@flatten-tree,
    #   slice_labels=nexus--md-preview,
    #   kind=ast,
    #   comment=DFS pre-order flatten of the docked-modal visible tree -> (ordered uuid/node pairs, by_id with synthesized parent_id, parent_of); drives option-Y focus paths, the root match, and the UUID-set membership staleness intersect.,
    # ]
    def _flatten_modal_tree(
        root: dict[str, Any],
    ) -> tuple[
        list[tuple[str, dict[str, Any]]],
        dict[str, dict[str, Any]],
        dict[str, str | None],
    ]:
        """DFS-flatten the visible tree.

        Returns ``(ordered, by_id, parent_of)`` where ``ordered`` is the
        pre-order list of ``(uuid, node)`` pairs, ``by_id`` maps uuid->node
        (each node carries a synthesized ``parent_id``), and ``parent_of`` maps
        uuid->parent_uuid (None for the root). Used for option-Y focus paths,
        the root match, and the staleness intersect.
        """
        ordered: list[tuple[str, dict[str, Any]]] = []
        by_id: dict[str, dict[str, Any]] = {}
        parent_of: dict[str, str | None] = {}

        def walk(node: dict[str, Any], parent_id: str | None) -> None:
            if not isinstance(node, dict):
                return
            uuid = str(node.get("id") or node.get("uuid") or "")
            if uuid:
                shadow = dict(node)
                shadow["parent_id"] = parent_id
                by_id[uuid] = shadow
                parent_of[uuid] = parent_id
                ordered.append((uuid, node))
            for ch in node.get("children") or []:
                walk(ch, uuid or parent_id)

        walk(root, None)
        return ordered, by_id, parent_of

    # @beacon[
    #   id=carto-rev-md-modal@iter-row-records,
    #   slice_labels=nexus--md-preview,glimpse-render,
    #   kind=ast,
    #   comment=THE SINGLE SOURCE OF TRUTH for modal row identity + occurrence. One preorder DFS over the render forest (list of top-level nodes) that, for every non-empty-uuid node (Workflowy 'Home'/sentinel nodes are transparent: skipped as rows, NOT added to ancestor_path, but DO consume an index slot so the structural index_path still routes through them), emits a record carrying BOTH the PUBLIC identity triple (uuid, ancestor_path[non-empty uuids only], occurrence[per-(uuid,ancestor_path) run-length ordinal]) AND a PRIVATE list-rooted _index_path (child-index route from the forest down to the node, INCLUDING sentinel hops). _build_modal_rows strips the private field; the focused composer resolves a clicked triple to its exact _index_path and prunes positionally -- so the row list, the server match, and the rendered focus can never disagree on which occurrence a click means (drift-proof by construction). LIST-ROOTED: index_path[0] selects the top-level node in `nodes`.,
    # ]
    @classmethod
    def _iter_markdown_focus_rows(
        cls,
        nodes: list[dict[str, Any]] | None,
    ) -> list[dict[str, Any]]:
        """Single authority for modal row identity, occurrence, and index_path.

        One preorder DFS over the forest ``nodes`` (the list the composer
        renders). For every node with a non-empty uuid it yields a record::

            {
              "uuid": str,
              "depth": int,                  # 0 at a top-level node
              "name": str,                   # DOM-markup-stripped display name
              "ancestor_path": list[str],    # root-first NON-EMPTY uuids, excl. self
              "occurrence": int,             # per-(uuid, ancestor_path) ordinal
              "_index_path": list[int],      # list-rooted child-index route, incl. sentinels
            }

        IDENTITY (public): the ``(uuid, ancestor_path, occurrence)`` triple,
        identical to what the client echoes on a row click. ``ancestor_path``
        contains only NON-EMPTY uuids (sentinel/Home nodes are not selectable
        rows and do not appear in any path), and ``occurrence`` is the
        run-length ordinal over ``(uuid, tuple(ancestor_path))`` in emission
        order -- so two physically-distinct re-emissions of the same straddled
        ancestor (the trie-merge in ``_reorder_tree_by_timestamp`` makes fresh
        node objects) get occurrence 0, 1, 2, ...

        ROUTING (private): ``_index_path`` is the list-rooted sequence of child
        indices from ``nodes`` down to the node. It INCLUDES hops through
        empty-id sentinel nodes (which an all-uuid ancestor path cannot
        represent), so following it descends to EXACTLY one node even when the
        ``(uuid, ancestor_path)`` pair repeats. This is the unambiguous handle
        the focused composer prunes by; it is never sent to the client.

        Pure + deterministic over the given forest.
        """
        records: list[dict[str, Any]] = []
        if not nodes:
            return records
        seen: dict[tuple[str, tuple[str, ...]], int] = {}

        def walk(
            node: dict[str, Any],
            depth: int,
            ancestor_path: tuple[str, ...],
            index_path: tuple[int, ...],
        ) -> None:
            if not isinstance(node, dict):
                return
            uuid = str(node.get("id") or node.get("uuid") or "")
            child_ancestor_path = ancestor_path
            child_depth = depth
            if uuid:
                key = (uuid, ancestor_path)
                occurrence = seen.get(key, 0)
                seen[key] = occurrence + 1
                records.append(
                    {
                        "uuid": uuid,
                        "depth": depth,
                        "name": cls._strip_workflowy_dom_markup_for_preview(
                            str(node.get("name") or "")
                        ),
                        "ancestor_path": list(ancestor_path),
                        "occurrence": occurrence,
                        "_index_path": list(index_path),
                    }
                )
                child_ancestor_path = ancestor_path + (uuid,)
                child_depth = depth + 1
            # else: empty-id sentinel -- transparent for identity (path/ depth
            # unchanged) but its children still occupy real child-index slots,
            # so index_path routes through it correctly.
            for ci, ch in enumerate(node.get("children") or []):
                walk(ch, child_depth, child_ancestor_path, index_path + (ci,))

        for ti, top in enumerate(nodes):
            walk(top, 0, (), (ti,))
        return records

    # @beacon[
    #   id=carto-rev-md-modal@resolve-focus-index-path,
    #   slice_labels=nexus--md-preview,glimpse-render,
    #   kind=ast,
    #   comment=Resolve a clicked PUBLIC row identity (uuid + root-first ancestor_path + occurrence) to its PRIVATE list-rooted _index_path by matching against _iter_markdown_focus_rows over the SAME forest the composer will render. The single bridge between 'what the user clicked' and 'which exact node the composer focuses', so occurrence can never be mis-resolved. Returns the index_path list, or None when no row matches (caller renders whole-tree / stale message).,
    # ]
    @classmethod
    def _resolve_focus_index_path(
        cls,
        nodes: list[dict[str, Any]] | None,
        *,
        uuid: str | None,
        ancestor_path: list[str] | None,
        occurrence: int | None,
    ) -> list[int] | None:
        """Resolve a clicked row triple to its exact list-rooted index_path.

        Runs the single authority ``_iter_markdown_focus_rows`` over the SAME
        ``nodes`` forest the composer renders, then selects the record whose
        ``(uuid, ancestor_path, occurrence)`` matches. ``occurrence`` defaults
        to 0 when not supplied (legacy unique-uuid callers). Returns the
        record's ``_index_path`` or None if no row matches.
        """
        if not uuid:
            return None
        want_uuid = str(uuid)
        want_anc = [str(p) for p in (ancestor_path or []) if p]
        want_occ = int(occurrence) if isinstance(occurrence, int) else 0
        for rec in cls._iter_markdown_focus_rows(nodes):
            if (
                rec["uuid"] == want_uuid
                and rec["ancestor_path"] == want_anc
                and rec["occurrence"] == want_occ
            ):
                return list(rec["_index_path"])
        return None

    @staticmethod
    # @beacon[
    #   id=carto-rev-md-modal@node-uuid-at-index-path,
    #   slice_labels=nexus--md-preview,
    #   kind=ast,
    #   comment=Round-trip verifier for occurrence-exact focus: follow a list-rooted index_path (index_path[0] selects the top-level node in `nodes`, the rest are child indices) back down the SAME forest and return the landed node's uuid (or None if the path runs off the tree). Callers assert this equals the clicked uuid before trusting focus_index_path, so a resolved path that does not land on the expected node fails loud (falls back to whole-tree) rather than silently focusing the wrong node.,
    # ]
    def _node_uuid_at_index_path(
        nodes: list[dict[str, Any]] | None,
        index_path: list[int] | None,
    ) -> str | None:
        """Follow a list-rooted ``index_path`` and return the landed uuid.

        ``index_path[0]`` indexes into ``nodes``; each subsequent element
        indexes into that node's ``children`` (ALL children, sentinels
        included -- the same coordinate system
        :meth:`_iter_markdown_focus_rows` assigns). Returns the landed node's
        uuid, or None if the path is empty/out of range. Used as a fail-loud
        round-trip check on a resolved focus index path.
        """
        if not nodes or not index_path:
            return None
        try:
            cur = nodes[index_path[0]]
            for ci in index_path[1:]:
                children = cur.get("children") or []
                cur = children[ci]
            return str(cur.get("id") or cur.get("uuid") or "") or None
        except (IndexError, KeyError, TypeError, AttributeError):
            return None

    # @beacon[
    #   id=carto-rev-md-modal@clone-subtree-at-index-path,
    #   slice_labels=nexus--md-preview,
    #   kind=ast,
    #   comment=JOB B (Phase 0.5 Step 10, ap:EXECLDG section 6): the DOMAIN RE-ROOT primitive for the Scoped Lightning Rod occurrence-exact re-root pre-step. Follows a resolved list-rooted index_path and returns a shadow-cloned copy of the LANDED node WITH its full subtree (all notes intact) and NO breadcrumb ancestors -- the exact-occurrence subtree, nothing above it. This is deliberately DISTINCT from JOB A (the render-focus option-Y projection -- the shared materializer's _focused_render_forest_with_origin -- which KEEPS the modal-root breadcrumb heading-only above N because a rendered focused view needs that context). Job B narrows a SEARCH DOMAIN and wants ONLY the occurrence's subtree, so a separate narrowly-named primitive keeps the two jobs from sharing one helper (separating them IS the point -- reusing one helper for both would preserve the seam under a new name). NOTE (Steps 12a/12b): the earlier full/UUID-mode Job-A helper _prune_forest_to_focus_index_path was deleted (Step 12a) once the materializer core took over full-mode focus, and the composer's own in-walk focus pruning was deleted (Step 12b sub-commit 3b) -- so Job A now lives SOLELY in the shared materializer (materialize_from_document_forest -> _focused_render_forest_with_origin) and Job A / Job B are fully separate surfaces. Pure: shadow dicts + fresh child lists; the input forest is never mutated. Returns None on a None/empty/out-of-range index_path (the caller guards on isinstance(dict)).,
    # ]
    @staticmethod
    def clone_subtree_at_index_path(
        nodes: list[dict[str, Any]] | None,
        index_path: list[int] | None,
    ) -> dict[str, Any] | None:
        """Clone the node at ``index_path`` WITH its full subtree, no breadcrumb.

        JOB B (domain re-root) primitive -- the Scoped Lightning Rod's
        occurrence-exact 'isolate the clicked occurrence's subtree' step.
        ``index_path`` is the list-rooted route the occurrence-exact resolver
        (:meth:`_resolve_focus_index_path` / :meth:`_node_uuid_at_index_path`)
        produced over THIS SAME ``nodes`` forest: ``index_path[0]`` selects the
        top-level node, each subsequent element indexes into ``children`` (ALL
        children, sentinels included).

        Returns a NEW shadow copy of the LANDED node N with its ENTIRE subtree
        (note + every descendant) preserved BYTE-FOR-BYTE -- and NOTHING above
        N. This is the deliberate contrast with JOB A (the render-focus
        option-Y projection -- the composer's ``focus_path`` / ``focus_leaf`` /
        ``focus_index_path`` pruning inside
        :meth:`_build_markdown_preview_from_tree`), which keeps the
        modal-root->N breadcrumb (heading-only ancestors) because a rendered
        focused view needs that context. Job B is narrowing a SEARCH DOMAIN,
        not composing a focused render, so it wants only the occurrence's
        subtree; keeping the two jobs on two primitives is what actually
        separates the seam (per ap:EXECLDG section 6 / the parent baton section 6).
        (Step 12a deleted the earlier standalone full/UUID Job-A helper
        ``_prune_forest_to_focus_index_path`` as dead code once the materializer
        core took over full-mode focus; Step 12b sub-commit 3b then deleted the
        composer's own in-walk focus pruning. Job A now lives SOLELY in the
        shared materializer -- ``materialize_from_document_forest`` ->
        ``_focused_render_forest_with_origin`` -- so Job A and Job B are two
        fully separate surfaces.)

        Pure: builds shadow dicts (fresh ``children`` lists); the input forest
        is never mutated. A None/empty/out-of-range ``index_path`` returns
        ``None`` (the caller guards with ``isinstance(..., dict)``); this differs
        from the composer focus pruning's whole-document fail-safe on purpose --
        'the node at this exact path' has no meaningful whole-document degrade,
        and the Scoped caller has already round-trip-verified the path (a bad
        path there means a stale click, handled loudly by the caller).
        """
        if not nodes or not index_path:
            return None
        try:
            cur = nodes[index_path[0]]
        except (IndexError, TypeError):
            return None
        if not isinstance(cur, dict):
            return None
        for ci in index_path[1:]:
            children = cur.get("children") or []
            try:
                cur = children[ci]
            except (IndexError, TypeError):
                return None
            if not isinstance(cur, dict):
                return None

        def _clone_full(node: dict[str, Any]) -> dict[str, Any]:
            """Shadow-copy a node WITH its full subtree (fresh child lists)."""
            out = dict(node)
            kids = [c for c in (node.get("children") or []) if isinstance(c, dict)]
            out["children"] = [_clone_full(c) for c in kids]
            return out

        return _clone_full(cur)

    # @beacon[
    #   id=carto-rev-md-modal@build-rows,
    #   slice_labels=nexus--md-preview,
    #   kind=ast,
    #   comment=Build the ORDERED flat row list the docked-modal TOP-HALF tree view renders. Thin wrapper over _iter_markdown_focus_rows (the SINGLE occurrence authority): runs it over [render_root] and strips the private _index_path, leaving each row's PUBLIC identity triple (uuid, ancestor_path, occurrence) + depth + display name. Sharing the enumerator with the focused composer's index-path resolver guarantees the row list and the rendered focus can never disagree on occurrence. name is DOM-markup-stripped for display; the browser supplies its own per-uuid kind/halo (child-visibility is a DOM concern), so this row carries order + structure + identity; and (Aug 2026) when cache_by_id is passed it ALSO stamps each row's own created/modified epoch-seconds (joined from the /nodes-export cache) -- additive presentation-only metadata for the client's per-row hover tooltip + leaf-driven day-change timeline, NEVER part of selection/occurrence identity.,
    # ]
    @classmethod
    def _build_modal_rows(
        cls,
        render_root: dict[str, Any] | None,
        *,
        cache_by_id: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Ordered ``{uuid, depth, name}`` rows for the sorted tree-view list.

        Depth-aware pre-order DFS over ``render_root`` (the ALREADY-sorted,
        re-flattened render tree from :meth:`_build_modal_render_context`). The
        emitted order + repeated-ancestor structure exactly mirror the Markdown
        document the bottom half renders, which is the whole point: when a
        timestamp sort is active, the top-half flat list must follow the SAME
        reordered tree (a DOM walk in document order cannot, because the
        trie-merge re-emits straddled ancestors).

        Each row carries ``uuid`` (NOT unique across rows -- a straddled
        ancestor recurs), ``depth`` (0 at ``render_root``), and a display
        ``name`` (Workflowy DOM tag-pill markup stripped, same transform the
        composer uses). The browser keeps deriving the per-row icon ``kind`` and
        the has-hidden-children halo from its OWN live DOM keyed by uuid, so
        those are deliberately NOT emitted here -- this list owns ORDER and
        STRUCTURE only.

        TIMELINE/HOVER (additive, Aug 2026): when ``cache_by_id`` is supplied,
        each row is ALSO stamped with its node's own ``created`` / ``modified``
        epoch-seconds (joined from the /nodes-export cache -- the SAME source
        the timestamp sort reads; the render node itself carries no
        timestamps). This is presentation-only metadata the client uses for the
        per-row hover tooltip and the leaf-driven day-change timeline
        separators; it is NEVER part of the row's selection/occurrence identity.
        Omitted when ``cache_by_id`` is None (the client then shows no
        hover/timeline -- graceful).
        """
        if not isinstance(render_root, dict):
            return []
        # Delegate to the SINGLE occurrence authority (_iter_markdown_focus_rows)
        # over the single-rooted forest [render_root], then strip the private
        # _index_path so the client sees only the public identity triple. This
        # is the whole point of the shared enumerator: the row list the client
        # sees and the index_path the focused composer prunes by are produced by
        # the SAME traversal, so they cannot drift on which occurrence a click
        # means. Public row shape (uuid, depth, name, ancestor_path, occurrence)
        # is byte-for-byte what it was before this refactor.
        rows: list[dict[str, Any]] = []
        for rec in cls._iter_markdown_focus_rows([render_root]):
            row = {
                "uuid": rec["uuid"],
                "depth": rec["depth"],
                "name": rec["name"],
                "ancestor_path": list(rec["ancestor_path"]),
                "occurrence": rec["occurrence"],
            }
            # TIMELINE/HOVER (Feature 1+2, Dan 2026): stamp each row with the
            # node's OWN created/modified epoch-seconds, joined from the
            # /nodes-export cache by UUID (the render node carries none -- the
            # SAME source the timestamp sort reads). Purely ADDITIVE row
            # metadata: the client uses it for the per-row hover tooltip and the
            # leaf-driven day-change timeline separators. cache_by_id=None ->
            # fields omitted, client shows no hover/timeline (graceful). NEVER
            # part of selection/occurrence identity; order + identity unchanged.
            if cache_by_id:
                cnode = cache_by_id.get(rec["uuid"])
                if isinstance(cnode, dict):
                    _cr = cnode.get("createdAt")
                    _mo = cnode.get("modifiedAt")
                    row["created"] = _cr if isinstance(_cr, int) else None
                    row["modified"] = _mo if isinstance(_mo, int) else None
            rows.append(row)
        return rows

    # @beacon[
    #   id=slice-groups@render-slice-row-view,
    #   slice_labels=nexus--md-preview,
    #   kind=ast,
    #   comment=Render ONE Apply-slice tree-view row's option-Y view from an already-projected (and optionally sorted) slice tree. STEP 12b (ap:S12BREMAIN): MATERIALIZER-DRIVEN -- mints a CANONICAL row focus from the clicked (uuid, ancestor_path, occurrence) triple (only when it resolves occurrence-exactly + round-trips), calls the ONE shared materializer core materialize_from_document_forest to get the NOTE-PRESERVING render_forest + render-forest-keyed policy, then renders via _build_markdown_preview_from_tree with render_policy and NO loose focus_*/body_suppressed_ids side channels. Occurrence-exactness + breadcrumb (occurrence-keyed) + surviving---deprecated (uuid-keyed, via deprecated_ids=body_suppressed_ids) body suppression are all owned by the policy. A root/falsy/unresolvable focus degrades to focus=None (whole tree) -- unchanged here (the exact-or-error flip is a later sub-commit; per-row is guarded exact-triple-or-stale upstream in _handle_render_slice_modal). Used by BOTH the snapshot pre-render (per row, keyed by _slice_row_key) and the single on-demand render_slice_row path.,
    # ]
    @classmethod
    def _render_slice_row_view(
        cls,
        render_tree: dict[str, Any] | None,
        uuid: str | None,
        ancestor_path: list[str] | None,
        *,
        occurrence: int | None = None,
        root_in_non_md_file: bool = False,
        headings_only: bool = False,
        body_suppressed_ids: set[str] | None = None,
        direct_child_counts: dict[str, int] | None = None,
        uuid_prefix_collisions: "dict[str, list[str]] | None" = None,
        full_uuid_headings: bool = False,
        chronological: bool = False,
        lens_scaffold_ids: "set[str] | frozenset[str] | None" = None,
        source_metrics: "dict[str, dict[str, dict[str, int]]] | None" = None,
    ) -> str:
        """Render one slice tree-view row's option-Y Markdown view.

        ``direct_child_counts`` is the caller's once-per-request source
        index, shared by full-document and all per-row renders. Never derive
        it from render_tree, whose child set has already been projected.

        ``chronological`` (U6, ap:E03BN3): the producer-computed
        CHRONOLOGICAL-RENDER signal (``glimpse_since_policy.
        render_is_chronological`` over the caller's RESOLVED sort/since, with
        any ``RenderProjectionSpec.ancestor_notes`` opt-out already folded
        into the boolean). This producer has NO sort context of its own -- its
        callers (the _handle_render_slice_modal snapshot + on-demand row
        paths) pass the boolean; True makes the materializer mark every
        non-leaf occurrence of the final render_forest (breadcrumb spine AND
        any non-leaf inside the focused subtree) heading-only through the
        occurrence-keyed chronological-ancestor policy cause. Default False =>
        byte-for-byte the prior behavior.

        ``lens_scaffold_ids`` ([ap:I506WY], unit 5g): the lens's connective
        scaffolding ABOVE the input roots (computed once by
        ``lens_engine.lens_scaffold_ancestor_ids``). Forwarded verbatim to the
        materializer's FOURTH body-suppression cause so a per-row render of a
        lens view withholds the SAME scaffold notes the full-document render
        does (the clicked scaffold row itself included -- its body is
        scaffold, not member content). Default None => no suppression
        (unchanged; every non-lens caller).

        ``body_suppressed_ids`` (ap:DEPBOD): the Phase-2 surviving-
        ``--deprecated`` header-only set for THIS slice projection, forwarded
        verbatim to the composer so a per-row (snapshot or on-demand) render
        withholds the SAME bodies the full-document render does. The value is
        recomputed for free on every re-projection (the caller passes
        ``plan['body_suppressed_ids']``); consistency between the full-document
        and per-row renders depends on BOTH call sites forwarding it. Default
        None => no suppression (unchanged).

        ``render_tree`` is the projected (Phase1->2->3, optionally sorted) slice
        subtree. ``uuid`` + ``ancestor_path`` + ``occurrence`` are the clicked
        row's identity TRIPLE.

        PHASE 0.5 STEP 12b (ap:S12BREMAIN) -- MATERIALIZER-DRIVEN. This producer
        now routes through the ONE shared materializer core
        (:meth:`materialize_from_document_forest`) instead of threading the
        loose ``focus_path`` / ``focus_leaf`` / ``focus_index_path`` /
        ``body_suppressed_ids`` side channels into the composer. We mint a
        CANONICAL row focus (``{mode:'row', uuid, ancestor_path, occurrence}``)
        when this is a real, non-root row, hand it to the materializer, and
        feed the resulting NOTE-PRESERVING ``render_forest`` + render-forest-
        keyed ``render_policy`` to the composer with NO ``focus_*`` params and
        NO ``body_suppressed_ids``. Occurrence-exactness is now owned by the
        materializer (it resolves the triple to its exact list-rooted index
        path over the SAME forest, so a timestamp-sorted re-emission of the
        same (uuid, ancestor_path) lands on the precise occurrence). Breadcrumb
        (occurrence-keyed) AND surviving-``--deprecated`` (uuid-keyed) body
        suppression both come from the policy. ``deprecated_ids`` receives the
        Phase-2 ``body_suppressed_ids`` so a per-row render withholds the SAME
        bodies the full-document render does.

        DEGRADE-TO-WHOLE-DOCUMENT (unchanged here in 12b): a root/falsy row, or
        a triple whose resolution round-trip fails, yields ``focus=None`` so the
        materializer renders the whole tree -- byte-for-byte the prior
        behavior on this producer. (The exact-or-error flip for the cache-tail
        agent path is a separate, later sub-commit; the per-row slice path is
        already guarded exact-triple-or-stale UPSTREAM in
        ``_handle_render_slice_modal``, so a genuine mismatch never reaches here
        with a real requested row.)
        """
        if not isinstance(render_tree, dict):
            return ""
        leaf = str(uuid) if uuid else ""
        root_id = str(render_tree.get("id") or render_tree.get("uuid") or "")
        # Build the CANONICAL focus for a real, non-root row; mint it ONLY when
        # the triple resolves occurrence-exactly + round-trips to the clicked
        # uuid against the SAME forest the materializer renders. Otherwise
        # focus=None -> whole tree (degrade-to-whole-document, unchanged here).
        _mat_focus: dict[str, Any] | None = None
        if leaf and not (leaf == root_id and not (ancestor_path or [])):
            _anc = [str(p) for p in (ancestor_path or []) if p]
            chain = _anc + [leaf]
            # The focus chain must be root-first starting AT the render root; a
            # row whose ancestor_path does not start at the root (should not
            # happen for a connected projection) degrades to the whole-tree
            # render rather than mis-pruning.
            if chain and chain[0] == root_id:
                resolved = cls._resolve_focus_index_path(
                    [render_tree],
                    uuid=leaf,
                    ancestor_path=_anc,
                    occurrence=occurrence,
                )
                if resolved is not None and cls._node_uuid_at_index_path(
                    [render_tree], resolved
                ) == leaf:
                    try:
                        _occ = int(occurrence) if occurrence is not None else 0
                    except (TypeError, ValueError):
                        _occ = 0
                    _mat_focus = {
                        "mode": "row",
                        "uuid": leaf,
                        "ancestor_path": _anc,
                        "occurrence": _occ,
                    }
        # MATERIALIZE: note-preserving render_forest + render-forest-keyed
        # policy (rebase baseline from the UNPRUNED document, breadcrumb body
        # suppression occurrence-keyed, deprecated body suppression uuid-keyed,
        # and -- U6 -- the chronological-ancestor cause when the caller's
        # resolved sort/since make this a chronological render).
        _mrd = cls.materialize_from_document_forest(
            [render_tree],
            focus=_mat_focus,
            deprecated_ids=(set(body_suppressed_ids) if body_suppressed_ids else None),
            direct_child_counts=direct_child_counts,
            # [ap:0M6VP8] part a: per-row views honor the SAME short-heading
            # facts as the full-document render (the callers forward both).
            uuid_prefix_collisions=uuid_prefix_collisions,
            full_uuid_headings=full_uuid_headings,
            chronological=chronological,
            # [ap:I506WY] (unit 5g): per-row views honor the SAME lens-scaffold
            # suppression as the full-document render (the modal callers
            # forward the lens's scaffold ids; other callers pass None).
            lens_scaffold_ids=lens_scaffold_ids,
            # [ap:UH0UOU]: per-row views honor the SAME four-field headings
            # facts as the full-document render (the callers forward both).
            source_metrics=source_metrics,
        )
        markdown = cls._build_markdown_preview_from_tree(
            _mrd.render_forest,
            suppress_metadata=True,
            root_in_non_md_file=bool(root_in_non_md_file),
            headings_only=headings_only,
            # STEP 12b: NO focus_* params and NO body_suppressed_ids -- both
            # breadcrumb + deprecated suppression are policy-driven now.
            render_policy=_mrd.policy_by_occurrence,
        )
        return markdown if isinstance(markdown, str) else ""

    # @beacon[
    #   id=slice-groups@leaf-count-from-row,
    #   slice_labels=nexus--md-preview,
    #   kind=ast,
    #   comment=Feature LEAF COUNT: over the FINAL rendered slice forest, count the LEAF nodes from a clicked tree-view row DOWN to the end of the render order -- exactly the `since='last N'` value a user would pass to keep 'this row and everything below it'. Single-sourced on the SAME primitives everything else uses: collect_leaf_branches (the ONE leaf definition, shared with the sort / since window / since item-count) supplies the ordered leaf branches, and the occurrence authority _iter_markdown_focus_rows (via _resolve_focus_index_path) resolves the clicked (uuid, ancestor_path, occurrence) triple to the exact focused node object. 'From the row down' = leaves whose branch passes THROUGH the focused node (its subtree, a contiguous DFS run) plus every leaf after it = total_leaves - (index of the first leaf-branch containing the focused node, by object identity). focus None / root -> the whole document's leaf count. Returns None on a stale/unresolvable focus so the caller omits the label rather than showing a wrong number.,
    # ]
    @classmethod
    def _leaf_count_from_row(
        cls,
        render_tree: dict[str, Any] | None,
        uuid: str | None,
        ancestor_path: list[str] | None,
        *,
        occurrence: int | None = None,
    ) -> int | None:
        """Leaves from a clicked row down to end-of-render (the `last N` value).

        ``render_tree`` is the FINAL projected + sorted + since-pruned slice
        subtree root (the same tree the document + rows render from). The
        result is the number of LEAF nodes from the clicked row's position
        through the END of the rendered document in render order -- i.e. the
        clicked node's own subtree leaves plus every leaf after it. That is
        exactly the count a user needs to set ``since="last N"`` to keep 'this
        row and everything below it', which is the whole point of the label.

        Single-sourced by construction:
          * ``collect_leaf_branches`` (the ONE leaf definition, shared with the
            timestamp sort, the `since` window pivot, and the `since` item-count
            prune) supplies the ordered root->leaf branches -- so 'leaf' here
            means EXACTLY what 'last N' counts.
          * ``_resolve_focus_index_path`` (over the occurrence authority
            ``_iter_markdown_focus_rows``) resolves the clicked
            (uuid, ancestor_path, occurrence) triple to the exact focused node
            OBJECT, so a repeated/straddled ancestor is disambiguated to the
            precise occurrence the user clicked.

        The clicked node's subtree leaves are a CONTIGUOUS run in DFS leaf
        order, so 'from the row down' is ``total_leaves - k`` where ``k`` is the
        index of the FIRST leaf-branch that passes through the focused node
        (detected by object identity, so no occurrence math is re-derived).

        Returns:
          * the leaf count (>= 0), or
          * ``None`` when the focus cannot be resolved against this tree (a
            stale row) so the caller omits the label rather than show a wrong
            number. A falsy/root focus returns the WHOLE document's leaf count.
        """
        if not isinstance(render_tree, dict):
            return None
        branches = _since_collect_leaf_branches([render_tree])
        total = len(branches)
        leaf = str(uuid) if uuid else ""
        root_id = str(render_tree.get("id") or render_tree.get("uuid") or "")
        # Whole-document focus (no row, or the render root itself) -> every leaf.
        if not leaf or (leaf == root_id and not (ancestor_path or [])):
            return total
        # Resolve the clicked triple to its exact list-rooted index_path, then
        # walk that index_path to the focused NODE OBJECT (the SAME coordinate
        # system _iter_markdown_focus_rows assigns; index_path[0] selects the
        # top-level node in the forest, the rest index into `children`).
        idx_path = cls._resolve_focus_index_path(
            [render_tree],
            uuid=leaf,
            ancestor_path=[str(p) for p in (ancestor_path or []) if p],
            occurrence=occurrence,
        )
        if not idx_path:
            return None
        forest = [render_tree]
        node: Any = None
        try:
            cur_list = forest
            for depth, ci in enumerate(idx_path):
                if not (0 <= ci < len(cur_list)):
                    return None
                node = cur_list[ci]
                if not isinstance(node, dict):
                    return None
                cur_list = node.get("children") or []
        except Exception:
            return None
        if not isinstance(node, dict):
            return None
        # Round-trip guard (fail-safe, never a wrong number): the landed node
        # must be the clicked uuid, or we bail to None.
        if str(node.get("id") or node.get("uuid") or "") != leaf:
            return None
        target_obj_id = id(node)
        # First leaf-branch that passes THROUGH the focused node object. Its
        # subtree leaves are contiguous in DFS order, so this index is the
        # cutoff and everything from it to the end is 'from the row down'.
        for k, branch in enumerate(branches):
            if any(id(n) == target_obj_id for (_uid, n) in branch):
                return total - k
        # Focused node has NO leaf under it in the final tree (should not happen
        # for a connected projection, but be safe): treat as no tail.
        return 0

    # @beacon[
    #   id=carto-rev-md-modal@cache-nodes-by-id,
    #   slice_labels=nexus--md-preview,
    #   kind=ast,
    #   comment=Build the zoom-proof uuid->node map from the /nodes-export cache for the docked-modal render context; fail-soft to {} only for genuinely unavailable cache reads. S03-CR-03: a missing operation boundary (CacheViewError) is a migration bug and now fails CLOSED — never silently render the modal without cache context.,
    #   Reuses the exact pinned map with no rebuild; other lists retain their original normalization.,
    # ]
    def _modal_cache_nodes_by_id(self) -> dict[str, dict[str, Any]]:
        """Borrow the exact pinned ID map, otherwise rebuild (best-effort).

        Mirrors the pattern in _classify_bulk_f12p3_eligibility. Returns an
        empty dict when the cache read itself is unavailable so callers can
        fail soft (no map-state correctness, but the modal still renders
        from the DOM). The returned view map and its nodes are read-only.
        S03-CR-03: a missing operation boundary
        (``CacheViewError``) is a migration bug, not an unavailable cache —
        it propagates loudly instead of rendering without cache context.
        """
        from ..coherence.errors import CacheViewError

        try:
            all_nodes = self._get_nodes_export_cache_nodes()
        except CacheViewError:
            raise
        except Exception:
            return {}
        from ..cache_metrics import map_for_pinned_nodes

        pinned_map = map_for_pinned_nodes(all_nodes)
        if pinned_map is not None:
            return pinned_map
        return {str(n.get("id")): n for n in all_nodes if n.get("id")}

    @staticmethod
    # @beacon[
    #   id=carto-rev-md-modal@root-regime-seed,
    #   slice_labels=nexus--md-preview,nexus-path-resolution-logic,
    #   kind=ast,
    #   comment=Shared root-regime seed for the markdown-preview composer (zoom-inside-source-file fix). Returns True iff root_uuid classifies (via the zoom-proof cache walk _classify_node_map_state) as INSIDE a non-Markdown source file (state='inside_file', non-.md/.markdown file_path). Single source of truth used by BOTH the docked modal (_build_modal_render_context) and the as_markdown GLIMPSE path so GLIMPSE==modal output is preserved; fail-soft False on FILE/FOLDER/UNMAPPED/inside-.md roots and on any cache miss.,
    # ]
    def _root_in_non_md_file_from_cache(
        root_uuid: str | None,
        cache_by_id: dict[str, dict[str, Any]],
    ) -> bool:
        """Seed for ``_build_markdown_preview_from_tree(root_in_non_md_file=...)``.

        🛑 DO NOT REPORT A 'WE DON'T KNOW IF WE'RE IN A PYTHON FILE' BUG. 🛑
        This ROOT SEED is the whole reason the composer's down-threaded
        ``in_non_md_file`` flag is BEHAVIORALLY EQUIVALENT to per-node regime
        classification: it reads the regime of any hidden ancestor ABOVE the
        visible render root straight from the /nodes-export cache (zoom-proof),
        so 'the .py FILE node isn't in the DOM' is fully handled. See the big
        STOP block atop _build_markdown_preview_from_tree for the equivalence
        theorem. The only not-knowing case is an UNCACHED node (DOM<->cache
        mismatch), which the modal already flags with the refresh-cache warning
        bar — Dan has explicitly accepted that. This is NOT a bug; do not 'fix'
        it by adding per-node classification (that would be LESS live than the
        DOM-threaded flag after an un-refreshed Workflowy move).

        Returns True iff ``root_uuid`` is classified (via the canonical,
        zoom-proof ``_classify_node_map_state`` over the /nodes-export cache,
        which carries the FULL ancestor chain regardless of how deep the user
        is zoomed) as living strictly INSIDE a non-Markdown source file -- i.e.
        ``state == 'inside_file'`` with a ``file_path`` whose extension is NOT
        ``.md`` / ``.markdown``.

        This is the single source of truth for the root-regime seed shared by
        BOTH the docked modal (``_build_modal_render_context``) and the
        ``as_markdown`` GLIMPSE path, so the GLIMPSE==modal output identity is
        preserved by construction for the same input tree. Returns False for
        FILE / FOLDER / UNMAPPED roots, for Markdown-file-inside roots (the
        walk's own visible-node detection drives those correctly), and on any
        cache miss / classification failure (fail-soft to prior behavior).
        """
        if not (root_uuid and cache_by_id):
            return False
        try:
            verdict = _classify_node_map_state(root_uuid, cache_by_id)
            if verdict.get("state") != "inside_file":
                return False
            fp = str(verdict.get("file_path") or "").strip().lower()
            base = fp.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
            return (
                "." in base
                and not base.endswith(".md")
                and not base.endswith(".markdown")
            )
        except Exception:
            return False

    # @beacon[
    #   id=carto-rev-md-modal@abs-path-overrides,
    #   slice_labels=nexus--md-preview,nexus-path-resolution-logic,
    #   kind=ast,
    #   comment=Resolve zoom-proof absolute on-disk path leaders {uuid: abs_path} for visible Path:/Root: file/folder nodes against the cache (full ancestry) via resolve_cartographer_path_from_node; best-effort, unresolved nodes omitted. This is why a file leader survives even when the modal is zoomed BELOW the Root:/folder ancestors.,
    # ]
    def _modal_resolve_abs_path_overrides(
        self,
        ordered: list[tuple[str, dict[str, Any]]],
        cache_by_id: dict[str, dict[str, Any]],
    ) -> dict[str, str]:
        """Resolve zoom-proof abs-path leaders for visible FILE/FOLDER nodes.

        For every visible node whose note's first line is a Cartographer
        ``Path:``/``Root:`` header, resolve its absolute on-disk path against
        the CACHE (full ancestry, zoom-proof) via
        resolve_cartographer_path_from_node. Returns ``{uuid: abs_path}`` for
        the nodes that resolve. Best-effort: unresolved nodes are omitted (the
        composer then falls back to visible-tree resolution / no leader).
        """
        overrides: dict[str, str] = {}
        if not cache_by_id:
            return overrides
        for uuid, node in ordered:
            note = str(node.get("note") or "")
            if not parse_path_or_root_from_note(note):
                continue
            try:
                resolved = resolve_cartographer_path_from_node(
                    node_id=uuid,
                    nodes_by_id=cache_by_id,
                )
                ap = resolved.get("abs_path")
                if isinstance(ap, str) and ap:
                    overrides[uuid] = ap
            except Exception:
                continue
        return overrides

    @staticmethod
    # @beacon[
    #   id=carto-rev-md-modal@staleness-phase1,
    #   slice_labels=nexus--md-preview,
    #   kind=ast,
    #   comment=Membership staleness gate for the docked modal (the ONLY staleness check; there is no node-content comparison): returns the DOM-only UUIDs absent from the /nodes-export cache (a structural add the cache hasn't ingested). Any such UUID => stale. Inverse direction (hidden cache nodes) is deliberately NOT staleness. No refresh forced (detect+warn); fail-soft [] when cache unavailable.,
    # ]
    def _modal_staleness(
        ordered: list[tuple[str, dict[str, Any]]],
        cache_by_id: dict[str, dict[str, Any]],
    ) -> list[str]:
        """Membership staleness: visible UUIDs absent from the cache.

        This UUID-set membership check is the ONLY modal staleness check that
        exists -- there is NO node-content (NAME/NOTE) comparison; that was
        removed as unwinnable (see the NEXUS Core v1 TODO anchor). Every UUID
        the browser currently shows must exist in the /nodes-export cache. Any
        visible UUID NOT in the cache (a structural add the cache hasn't seen
        yet) means the cache is stale for the modal's region -- we flag stale
        and render the best-effort intersection tree.

        The INVERSE direction (cache nodes the DOM does not show) is
        deliberately NOT treated as staleness here: the DOM is visible-only, so
        the cache legitimately contains many hidden/collapsed descendants under
        the same root.

        Returns the list of diverging (DOM-only) UUIDs. No /nodes-export
        refresh is forced here (rate-limited) -- detect + warn is the whole
        point. When the cache is unavailable we return [] (cannot prove
        staleness; fail soft, no false alarm).
        """
        if not cache_by_id:
            return []
        return [uuid for uuid, _ in ordered if uuid not in cache_by_id]

    @staticmethod
    # @beacon[
    #   id=carto-rev-md-modal@intersection-root,
    #   slice_labels=nexus--md-preview,
    #   kind=ast,
    #   comment=Best-effort intersection render tree for the docked modal's phase-1 UUID-MISMATCH case: prunes the DOM tree so the rendered LEAF set is a SUBSET of the DOM leaf set (keep cache-matched leaves + their DOM ancestors, prune dead branches, prefer DOM-sent name/note). Returns None when nothing survives so the caller can message the refresh-cache case.,
    # ]
    def _modal_build_intersection_root(
        root: dict[str, Any],
        ordered: list[tuple[str, dict[str, Any]]],
        cache_by_id: dict[str, dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Best-effort intersection tree for the UUID-MISMATCH (phase-1) case.

        Dan's intersection-render spec. When the DOM contains node(s) the cache
        cannot match (phase-1 found DOM-only UUIDs), we do NOT render the raw
        DOM tree as-is; we render a pruned tree whose INVARIANT is:

            the rendered LEAF set is a SUBSET of the DOM leaf set.

        Concretely:
          1. Take every LEAF the DOM sent (a node with no DOM children).
          2. Keep only leaves the cache can match (uuid in cache_by_id). Drop
             every unmatched DOM leaf (best-effort: it simply isn't rendered).
          3. Keep every ANCESTOR of a surviving leaf (along the DOM parent
             chain) so the survivors stay connected up to the root; prune any
             subtree that contains no surviving leaf (an ancestor that would
             become a NEW leaf -- i.e. has no surviving rendered descendant --
             is wiped). Result emits NO node the DOM did not send.
          4. For surviving nodes, PREFER the DOM-sent name/note (it reflects
             the user's un-synced edits -- current truth). Connective ancestors
             likewise use their DOM-sent text (the DOM sent them; we never need
             cache-only connective nodes here because we keep DOM ancestors of
             survivors, and those were all DOM-sent by construction).

        Note the spec's "server fills in whatever ancestor path is needed" is
        satisfied trivially in this DOM-driven model: every ancestor of a
        surviving DOM leaf is itself a DOM node, so the connective spine is
        already present in the DOM tree -- we just keep the DOM ancestors and
        prune the dead branches. Differing ancestor PATHS between DOM and cache
        are fine (we never consult the cache spine); the only invariant we
        enforce is the leaf-set-subset one.

        Returns a new pruned nested root dict (DOM text preserved), or None
        when nothing survives (no DOM leaf matched the cache) so the caller can
        decide how to message that.
        """
        if not cache_by_id:
            return root

        def is_leaf(node: dict[str, Any]) -> bool:
            kids = node.get("children")
            return not (isinstance(kids, list) and len(kids) > 0)

        def prune(node: dict[str, Any]) -> dict[str, Any] | None:
            if not isinstance(node, dict):
                return None
            uuid = str(node.get("id") or node.get("uuid") or "")
            kids = node.get("children") or []
            if is_leaf(node):
                # Surviving leaf iff the cache can match it.
                if uuid and uuid in cache_by_id:
                    out = dict(node)
                    out["children"] = []
                    return out
                return None
            kept_children: list[dict[str, Any]] = []
            for ch in kids:
                pruned = prune(ch) if isinstance(ch, dict) else None
                if pruned is not None:
                    kept_children.append(pruned)
            if not kept_children:
                # No surviving descendant leaf -> this ancestor would become a
                # new leaf; wipe it (we never emit a node that is not on the
                # path to a surviving DOM leaf).
                return None
            out = dict(node)
            out["children"] = kept_children
            return out

        return prune(root)

    @staticmethod
    # @beacon[
    #   id=carto-rev-md-modal@branch-timestamp-key,
    #   slice_labels=nexus--md-preview,
    #   kind=ast,
    #   comment=THE single branch-date rule shared by the timestamp SORT (_reorder_tree_by_timestamp) and the GLIMPSE `since` window/curation-cursor pivot. Given a root->leaf branch as a list of (uuid, node) and the sort_by ('created' | 'modified'), returns the branch's comparison timestamp: created = the LEAF's own createdAt; modified = max(modifiedAt) over EVERY node on the branch. Returns None when the timestamp is unavailable (uuid absent from cache / no int value). Factored out so the sort and the `since` filter can NEVER drift on what a branch's date means -- both call this.,
    # ]
    def _branch_timestamp_key_static(
        branch: list[tuple[str, dict[str, Any]]],
        *,
        sort_by: str | None,
        cache_by_id: dict[str, dict[str, Any]] | None,
    ) -> int | None:
        """Comparison timestamp for one root->leaf branch (created / modified).

        THE single source of truth for "what date does this branch sort by",
        shared by both :meth:`_reorder_tree_by_timestamp` (the sort) and the
        GLIMPSE ``since`` pivot (the recent-tail window + the curation cursor),
        so the two can never disagree on a branch's date.

        * ``created``  -> the LEAF's own ``createdAt`` (``branch[-1]``).
        * ``modified`` -> ``max(modifiedAt)`` over EVERY node on the branch
          (a branch is "recently touched" iff anything on it was).

        Returns ``None`` when the relevant timestamp is unavailable (uuid not
        in cache, or no integer epoch value), matching the sort's
        missing-key-sinks-last handling.

        DELEGATES to the pure ``glimpse_since_policy.branch_timestamp_key``
        (the extraction that ended the server/client duplication). Kept as a
        thin staticmethod wrapper because many call sites reference it by this
        name (the sort, the modal, the `since` twins); the IMPLEMENTATION now
        lives once in the pure module so the SORT and the `since` pivot can
        never drift.
        """
        return _since_branch_timestamp_key(
            branch, sort_by=sort_by, cache_by_id=cache_by_id
        )

    @staticmethod
    # @beacon[
    #   id=carto-rev-md-modal@reorder-by-timestamp,
    #   slice_labels=nexus--md-preview,
    #   kind=ast,
    #   comment=SHARED timestamp-sort pre-pass for the Markdown modal AND as_markdown GLIMPSE. Reorders a visible node tree by leaf createdAt (created sort) or branch-max modifiedAt (modified sort), then trie-merges the sorted root->leaf branches so a shared ancestor straddled by an out-of-cluster branch correctly RE-EMITS its file leader/breadcrumb. sort_by=None is identity passthrough (current behavior). Returns a NEW shadow tree (inputs never mutated); the composer's regime-threading + file-rebase + md-in-md all stay correct by construction because every leaf keeps its FULL ancestor path. Keys are joined from the /nodes-export cache by UUID (the DOM payload has no timestamps); a UUID absent from the cache sinks last (defensive; the modal already flags true desync via membership staleness). Branch-date rule delegated to _branch_timestamp_key_static so the SORT and the GLIMPSE `since` pivot share ONE definition.,
    # ]
    def _reorder_tree_by_timestamp(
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
             (UUID absent from cache) sinks to the END regardless of
             direction. Equal keys keep ORIGINAL order (even under desc).
          4. Trie-merge in sorted order against the running RIGHTMOST SPINE by
             UUID: graft each branch's remainder at the first divergence. A
             shared ancestor straddled by an out-of-cluster branch re-emits a
             fresh node instance -> the composer renders the repeated file
             leader / breadcrumb (the desired "context on context-switch").

        Timestamps live on the /nodes-export CACHE node
        (``createdAt``/``modifiedAt``, integer epoch-seconds), joined by UUID;
        the browser DOM payload carries none. Returns a NEW tree of shadow
        dicts; inputs are never mutated. The composer downstream is untouched:
        because each leaf retains its FULL ancestor path (incl. its FILE node),
        the existing in_non_md_file regime threading + per-file H1 rebase +
        markdown-in-markdown embedding all remain correct by construction.

        DELEGATES to the pure ``glimpse_since_policy.reorder_tree_by_timestamp``
        (the extraction that ended the server/client duplication). Kept as a
        thin staticmethod wrapper because many call sites reference it by this
        name (the modal render context, the snapshot, GLIMPSE, and the `since`
        prune's re-merge); the IMPLEMENTATION now lives once in the pure module.
        """
        return _since_reorder_tree_by_timestamp(
            nodes, sort_by=sort_by, direction=direction, cache_by_id=cache_by_id
        )

    # @beacon[
    #   id=carto-rev-md-modal@render-context,
    #   slice_labels=nexus--md-preview,nexus-path-resolution-logic,
    #   kind=ast,
    #   comment=The heart of the DOM<->cache sync layer for the docked Markdown modal: computes ALL tree-global render invariants ONCE (normalized root, flatten, cache map, zoom-proof abs-path overrides, root-regime seed, membership-staleness UUID-set verdict, intersection-pruned render_root) so both the single-view and snapshot composer paths reuse it. Reconciles the visible-only DOM tree against the zoom-proof /nodes-export cache without forcing a rate-limited refresh. NOTE: staleness is a UUID-SET MEMBERSHIP check only -- there is NO node content (NAME/NOTE) comparison (removed as unwinnable; see TODO anchor). Accepts an optional sort_by/sort_direction that reorders render_root (and re-flattens render_ordered/by_id/parent_of) via _reorder_tree_by_timestamp so option-Y focus paths + snapshot rows + the composer all see the SAME sorted tree.,
    # ]
    def _build_modal_render_context(
        self,
        visible_tree: dict[str, Any] | None,
        *,
        sort_by: str | None = None,
        sort_direction: str = "asc",
        since: _SinceSpec | None = None,
    ) -> dict[str, Any] | None:
        """Build the TREE-GLOBAL modal render invariants ONCE.

        This is the shared-context refactor that lets ``compose_markdown_modal_
        snapshot`` avoid recomputing per row what is identical for the whole
        tree (the previous implementation rebuilt the cache map, the flatten,
        the abs-path overrides -- the expensive ``resolve_cartographer_path_
        from_node`` walks -- AND the staleness for EVERY row, which was
        gratuitously quadratic-plus on top of the spec-accepted O(N) per-row
        render walk). Now we build all of it once and both the single-view and
        snapshot paths reuse it; the only per-row work left is the option-Y
        focus walk + the render itself (the irreducible O(N) the spec allows).

        Computes (and runs the UUID-set membership staleness + intersection prune):
          * ``root``        - normalized nested DOM root.
          * ``ordered/by_id/parent_of`` - DFS flatten of the DOM tree.
          * ``root_uuid`` / ``root_matched`` - root vs cache membership.
          * ``cache_by_id`` - /nodes-export cache map (zoom-proof ancestry).
          * ``abs_overrides`` - zoom-proof abs-path leaders.
          * ``cache_stale`` / ``stale_nodes`` - MEMBERSHIP staleness only: the
            visible DOM UUIDs that are absent from the cache. There is NO node
            content (NAME/NOTE) comparison -- when the UUID sets match we are
            never stale (the content check was removed as unwinnable; see the
            NEXUS Core v1 TODO anchor).
          * ``root_matched`` - on a UUID mismatch, whether the root itself is
            the missing node (drives the 'cannot match root UUID' bar).
          * ``render_root`` - the tree the composer actually renders. Normally
            this IS ``root``; on a PHASE-1 UUID MISMATCH it is the best-effort
            intersection-pruned tree (leaf set subset of the DOM leaf set).
          * ``render_by_id`` - by_id of ``render_root`` (so focus paths /
            focus-leaf membership are computed against what actually renders).
          * ``intersection_pruned`` - True iff render_root != the raw DOM root.

        Returns the context dict, or None when ``visible_tree`` is malformed.
        """
        # ── MD_MODAL_PERF stage timing (temporary, behavior-neutral) ──────────
        # Per-stage wall time inside the render-context build, so the dominant
        # cost is visible: flatten vs abs-overrides vs staleness vs the
        # timestamp REORDER vs since. Logged via log_event under the tag
        # [MD_MODAL_PERF_CTX] to the per-PID server log alongside the coarse
        # [MD_MODAL_PERF] total from the handler. Remove once the dominant term
        # is identified. import is local so the module import surface is
        # untouched.
        import time as _perf_time
        _perf_marks: list[tuple[str, float]] = [("start", _perf_time.perf_counter())]

        def _perf_mark(label: str) -> None:
            _perf_marks.append((label, _perf_time.perf_counter()))

        root = self._normalize_modal_visible_tree(visible_tree)
        if root is None:
            return None
        _perf_mark("normalize")

        ordered, by_id, parent_of = self._flatten_modal_tree(root)
        _perf_mark("flatten")
        root_uuid = str(root.get("id") or root.get("uuid") or "")
        cache_by_id = self._modal_cache_nodes_by_id()
        _perf_mark("cache_map")
        abs_overrides = self._modal_resolve_abs_path_overrides(ordered, cache_by_id)
        _perf_mark("abs_overrides")
        # root_matched drives the browser's '\u26d4 cannot match root UUID'
        # warning bar. Its ONLY purpose is to warn that the cache doesn't know
        # the region being viewed. That signal is FULLY subsumed by phase-1
        # membership (below): if any visible UUID is missing from the cache,
        # cache_stale fires the (clearer) 'refresh the cache' bar. A strict
        # `root_uuid in cache_by_id` check, by contrast, raised a SPURIOUS
        # 'cannot match root UUID' alarm in two benign cases where rendering is
        # actually perfect (Dan observed both, 2026-06-22):
        #   1. COLD START / no real selection yet -> root_uuid empty or a
        #      transient dock root (e.g. 'Home') the cache may not hold as a
        #      distinct entry. Nothing is wrong; there is just nothing to warn
        #      about.
        #   2. ZOOMED / SYNTHETIC modal root -> the dock is rooted at a node
        #      ABOVE the cached region (or a container the cache doesn't store
        #      as its own node) while every VISIBLE descendant IS cached. The
        #      content renders correctly; flagging the root alone is noise.
        # So: treat an EMPTY root_uuid as matched (cold start -> no alarm), and
        # otherwise defer entirely to the membership check for the 'cache
        # doesn't know this region' signal. We compute the literal membership
        # here for reporting/diagnostics but DO NOT let it independently raise
        # the bar unless the membership check also flags staleness (set below).
        root_uuid_in_cache = bool(root_uuid) and root_uuid in cache_by_id
        root_matched = True  # benign default; phase-1 owns the real signal

        # ROOT REGIME SEED (zoom-inside-source-file fix). The render walk's
        # file-context threading is only ever 'unknown' at the ROOT: if the
        # modal is zoomed strictly INSIDE a non-Markdown source file, that
        # file's FILE node lives ABOVE the visible root and is absent from the
        # sent tree. We resolve THAT here from the cache (zoom-proof) and seed
        # the walk, so the root is correct and the down-threaded flag is then
        # correct for the WHOLE connected subtree.
        #
        # 🛑 DO NOT REPORT 'THE COMPOSER MIGHT NOT KNOW IF A NODE IS IN A
        # PYTHON FILE' AS A BUG. 🛑 With this seed, threading the flag down is
        # behaviorally EQUIVALENT to per-node _classify_node_map_state (the
        # seed covers hidden ancestors above the root; every file boundary
        # inside the tree is a visible node that re-seeds its subtree). The
        # ONLY not-knowing case is an uncached node, which is exactly a
        # DOM<->cache mismatch and is ALREADY surfaced below as the membership
        # staleness 'refresh the cache' warning — an accepted, non-bug residual.
        # See the STOP block atop _build_markdown_preview_from_tree. (Falsely
        # reported as a bug in 3 consecutive sessions; it is not one.)
        # The seed is shared with the as_markdown GLIMPSE path via
        # _root_in_non_md_file_from_cache so both produce identical output.
        root_in_non_md_file = self._root_in_non_md_file_from_cache(
            root_uuid, cache_by_id
        )
        _perf_mark("root_regime_seed")

        # --- Membership staleness (UUID-set check) ------------------------
        # The ONLY staleness check that exists: does every visible DOM UUID
        # exist in the /nodes-export cache? A DOM-only UUID means the cache is
        # genuinely missing a node the user is looking at (a real desync) ->
        # flag stale + render the best-effort intersection tree.
        #
        # There is deliberately NO content (NAME/NOTE byte) comparison. That
        # was removed because comparing the browser's DOM `.textContent` note
        # against the raw cache note is unwinnable without false positives
        # (HTML-entity/tag boundary ambiguity); see the NEXUS Core v1 TODO
        # anchor. When the UUID sets match (the normal case) we are NOT stale,
        # and the modal renders straight from the DOM-sent visible_tree.
        membership_diverged = self._modal_staleness(ordered, cache_by_id)
        intersection_pruned = False
        render_root = root
        render_ordered = ordered
        render_by_id = by_id
        render_parent_of = parent_of
        if membership_diverged:
            # UUID-MISMATCH case: render the best-effort intersection tree
            # (leaf set subset of the DOM leaf set) instead of the raw DOM tree,
            # and flag stale.
            #
            # This warning is intentionally preserved: a visible DOM UUID that
            # the /nodes-export cache cannot match means the cache is genuinely
            # missing at least one visible node. If this proves noisy, debug the
            # membership list rather than suppressing the signal globally.
            stale_nodes = membership_diverged
            cache_stale = True
            # Only on a GENUINE membership mismatch do we let root_matched
            # reflect the literal root-in-cache check, so the browser's
            # 'cannot match root UUID' bar (a more specific variant of the
            # stale warning) is honest when the root itself is the missing
            # node. On the clean path root_matched stays True (benign default).
            root_matched = root_uuid_in_cache
            pruned = self._modal_build_intersection_root(root, ordered, cache_by_id)
            if pruned is not None and isinstance(pruned, dict):
                render_root = pruned
                (
                    render_ordered,
                    render_by_id,
                    render_parent_of,
                ) = self._flatten_modal_tree(pruned)
                intersection_pruned = render_root is not root
            # When pruned is None (NO DOM leaf matched the cache) we leave
            # render_root = root; the caller decides messaging. In practice the
            # focus_leaf will also be unmatched, handled in the view method.
        else:
            # EXACT UUID-SET match -> NOT stale. (No content comparison exists.)
            stale_nodes = []
            cache_stale = False
        _perf_mark("staleness")

        # --- TIMESTAMP SORT (optional) ------------------------------------
        # Reorder the RENDER tree by leaf createdAt / branch-max modifiedAt
        # AFTER intersection pruning, then RE-FLATTEN so option-Y focus paths
        # (compose_markdown_modal_view), the snapshot row set
        # (compose_markdown_modal_snapshot iterates render_ordered), and the
        # composer ALL operate on the SAME sorted tree. The reorder keeps every
        # leaf's full root->leaf ancestor path, so the composer's regime
        # threading / per-file H1 rebase / md-in-md embedding stay correct; a
        # shared ancestor straddled by an out-of-cluster branch re-emits its
        # file leader (the desired repeated-context-on-switch behavior). Keys
        # come from the same cache_by_id used everywhere else. sort_by=None is
        # an exact identity passthrough (no reorder, no re-flatten) so the
        # default/unsorted path is byte-for-byte unchanged.
        if sort_by in ("created", "modified"):
            reordered = self._reorder_tree_by_timestamp(
                [render_root],
                sort_by=sort_by,
                direction=sort_direction,
                cache_by_id=cache_by_id,
            )
            if reordered:
                # _reorder_tree_by_timestamp returns a FOREST (list of tops).
                # render_root is single-rooted, so the forest is normally one
                # element; wrap defensively in a synthetic container only if
                # the reorder somehow produced multiple tops (it cannot for a
                # single-rooted input, but be safe rather than silently drop).
                if len(reordered) == 1:
                    render_root = reordered[0]
                else:
                    render_root = {
                        "id": render_root.get("id") or render_root.get("uuid") or "",
                        "name": render_root.get("name") or "",
                        "note": render_root.get("note") or "",
                        "children": reordered,
                    }
                (
                    render_ordered,
                    render_by_id,
                    render_parent_of,
                ) = self._flatten_modal_tree(render_root)
        _perf_mark("reorder+reflatten")

        # --- `since` RECENT-TAIL / ITEM-COUNT filter (DOM source) ---------
        # Runs LAST -- after the timestamp sort -- exactly like the GLIMPSE
        # cache path and the live-DOM GLIMPSE path, and DELEGATED WHOLLY to the
        # ONE shared orchestrator apply_since_to_forest (the SAME entry point
        # those paths use), so the modal, GLIMPSE, and the docked view can never
        # drift on `since` semantics. It classifies the token's form and
        # enforces the per-form rule internally:
        #   * a time WINDOW ('1w'/...) needs an active created|modified sort
        #     (the pivot is a branch-date, anchored to the data leading edge);
        #   * an ITEM COUNT ('last N') needs NO sort -- it selects the tail of
        #     the current order (works even on the natural/unsorted DOM tree).
        # Form B ("curated") is slice-only and is rejected UPSTREAM (the DOM
        # source has no slice group), so no curated pivot is injected here.
        # A malformed token / invalid `since` combination was already rejected by the
        # _handle_render_markdown_modal fail-fast guard; we forward the SinceSpec
        # object and take the (possibly pruned) forest, ignoring the orchestrator
        # error (the handler guard is authoritative).
        since_applied = None
        empty_window = False
        if since is not None:
            pruned_forest, _since_applied2, _since_err2 = _since_apply_to_forest(
                [render_root],
                since_spec=since,
                sort_by=sort_by,
                direction=sort_direction,
                cache_by_id=cache_by_id,
                # [ap:TVIIBN] 4d(a): the 'newest' item_count selection's basis.
                recent_by=recent_by,
            )
            if not _since_err2 and _since_applied2 is not None:
                since_applied = _since_applied2
                if not pruned_forest:
                    # A valid empty answer (nothing in the window / count 0).
                    empty_window = True
                    render_root = {
                        "id": render_root.get("id") or render_root.get("uuid") or "",
                        "name": render_root.get("name") or "",
                        "note": render_root.get("note") or "",
                        "children": [],
                    }
                elif len(pruned_forest) == 1:
                    render_root = pruned_forest[0]
                else:
                    render_root = {
                        "id": render_root.get("id") or render_root.get("uuid") or "",
                        "name": render_root.get("name") or "",
                        "note": render_root.get("note") or "",
                        "children": pruned_forest,
                    }
                (
                    render_ordered,
                    render_by_id,
                    render_parent_of,
                ) = self._flatten_modal_tree(render_root)
        _perf_mark("since")

        # Emit the per-stage breakdown (deltas in ms) once per context build.
        try:
            _deltas = [
                f"{_perf_marks[i][0]}={(_perf_marks[i][1] - _perf_marks[i - 1][1]) * 1000.0:.1f}"
                for i in range(1, len(_perf_marks))
            ]
            _ctx_total_ms = (_perf_marks[-1][1] - _perf_marks[0][1]) * 1000.0
            log_event(
                f"ctx N={len(ordered)} sort={sort_by or 'none'} "
                f"total_ms={_ctx_total_ms:.1f} | " + " ".join(_deltas),
                "MD_MODAL_PERF_CTX",
            )
        except Exception:
            pass

        from ..node_child_counts import build_direct_child_counts

        # [ap:0M6VP8] part a: the SHORT-heading-id collision index rides the
        # SAME once-per-context channel as the child counts (the DOM modal has
        # no full_uuids wire knob; headings always print the short form here).
        from .api_client_nexus import build_uuid_prefix_collisions
        from ..dock_peek_metrics import build_render_source_metrics

        return {
            "root": root,
            "ordered": ordered,
            "by_id": by_id,
            "parent_of": parent_of,
            "root_uuid": root_uuid,
            "root_matched": root_matched,
            "cache_by_id": cache_by_id,
            # Derived once per context, reused by every modal snapshot row;
            # never computed from the filtered/pruned render tree.
            "direct_child_counts": build_direct_child_counts(cache_by_id),
            "uuid_prefix_collisions": build_uuid_prefix_collisions(cache_by_id),
            # [ap:UH0UOU]: the four-field headings vocabulary over the same
            # cache map, rooted at the render root (GLIMPSE==modal parity).
            "source_metrics": build_render_source_metrics(
                cache_by_id,
                [str(render_root.get("id") or render_root.get("uuid") or "")],
            ),
            "abs_overrides": abs_overrides,
            "cache_stale": cache_stale,
            "stale_nodes": stale_nodes,
            "render_root": render_root,
            "render_ordered": render_ordered,
            "render_by_id": render_by_id,
            "render_parent_of": render_parent_of,
            "intersection_pruned": intersection_pruned,
            "root_in_non_md_file": root_in_non_md_file,
            "since_applied": since_applied,
            "empty_window": empty_window,
        }

    # @beacon[
    #   id=carto-rev-md-modal@compose-view,
    #   slice_labels=nexus--md-preview,
    #   kind=ast,
    #   comment=Compose ONE docked-modal row's option-Y Markdown view server-side (the canonical single source of truth shared with as_markdown GLIMPSE). Builds the shared render context (or reuses a prebuilt one), resolves the clicked focus occurrence-exactly (sorted branch from the supplied ancestor_path+occurrence; unsorted branch via the Step-9 scalar-focus bridge over render_parent_of, canonicalized occurrence=0), FAILS LOUD (focus_unresolved) on a requested-but-unresolvable leaf. STEP 12b (ap:S12BREMAIN): MATERIALIZER-DRIVEN -- mints a CANONICAL row focus from the resolved focus_index_path and routes through the ONE shared materializer core materialize_from_document_forest, feeding the composer render_forest + render_policy (breadcrumb body suppression occurrence/index-path keyed) with NO loose focus_* side channels; abs_path_overrides still forwarded (zoom-proof leaders survive over the note-preserving render_forest). Returns markdown + truncated + root_matched + membership-staleness cache_stale/stale_nodes (UUID-set check only; no content comparison). Unmatched focus_leaf on a stale/pruned tree -> empty + actionable refresh message.,
    # ]
    def compose_markdown_modal_view(
        self,
        visible_tree: dict[str, Any] | None,
        focus_leaf: str | None,
        *,
        note_source: str = "dom",
        max_chars: int | None = None,
        ctx: dict[str, Any] | None = None,
        sort_by: str | None = None,
        sort_direction: str = "asc",
        focus_ancestor_path: list[str] | None = None,
        focus_occurrence: int | None = None,
        headings_only: bool = False,
        since: _SinceSpec | None = None,
        recent_by: str | None = None,
    ) -> dict[str, Any]:
        """Compose ONE docked-modal row's option-Y Markdown view (server-side).

        OCCURRENCE-EXACT FOCUS (Dan, July 2026): ``focus_ancestor_path`` (root-
        first, up to but NOT including ``focus_leaf``) makes the option-Y focus
        path EXACT for a specific row occurrence, instead of walking the render
        tree's parent chain (which is ambiguous once a timestamp sort's trie-
        merge re-emits the same uuid in multiple branches -- parent_of is
        last-write-wins). When supplied, focus_path = focus_ancestor_path +
        [focus_leaf] is used directly (validated to start at the render root).
        When None (the default -- unsorted DOM path, where uuid is unique), the
        SCALAR-FOCUS BRIDGE (Phase 0.5 Step 9, ap:FOCUSBRIDGE) canonicalizes the
        bare focus_leaf: it derives ancestor_path (root-first) via the parent_of
        map + occurrence=0 and resolves it occurrence-exactly through the SAME
        authority the sorted branch uses (_resolve_focus_index_path +
        _node_uuid_at_index_path), so the render is occurrence-exact by
        construction while staying byte-for-byte identical to the old parent_of
        walk on the healthy unique-uuid case. A REQUESTED (non-empty, present,
        non-root) focus_leaf that cannot be canonicalized/resolved FAILS LOUD
        (exact-or-error) rather than silently degrading to a whole-document
        render -- the highest-traffic seam the exact-or-error contract closes.
        This is the DOM-mode twin of _render_slice_row_view's identical
        approach.

        ``visible_tree`` is the browser's current visible subtree (``{root,
        children}`` or a nested root). ``focus_leaf`` is the selected row's
        UUID; the option-Y view is the modal-root->focus_leaf breadcrumb
        (heading-only above N, pruned siblings) followed by N's full subtree.
        When ``focus_leaf`` is falsy/absent the whole (render) tree renders.

        ``ctx`` (optional): a prebuilt context from
        :meth:`_build_modal_render_context`. The snapshot path passes it so the
        tree-global invariants (cache map, abs-path overrides, staleness,
        intersection prune) are computed ONCE for the whole tree rather than
        rebuilt per row. When omitted (the single-view path) we build it here.

        STALENESS / INTERSECTION: the context may have replaced the raw DOM
        tree with a best-effort intersection-pruned tree (leaf set subset of
        the DOM leaf set) when the cache could not match every visible UUID.
        We render that ``render_root`` and compute the option-Y focus path
        against it. If ``focus_leaf`` was a row the cache could NOT match (so it
        was pruned away / is absent from the render tree) we do NOT silently
        render something else -- we return empty markdown + an actionable
        message telling the user to refresh the nodes cache (and to freeze
        after refreshing to avoid the error in future), per Dan's spec.

        Returns a dict with success / markdown / truncated / root_matched /
        cache_stale / stale_nodes / error. A requested-but-unresolvable
        focus_leaf returns success=True with markdown="" + focus_unresolved=<leaf>
        + an actionable error message (the exact-or-error loud path), NEVER a
        silently-degraded whole-document render.
        """
        if ctx is None:
            # Single-view path builds its own context, so it must forward the
            # sort + since params. The snapshot path passes a prebuilt ctx
            # (already sorted + since-pruned), so these are ignored there --
            # the ctx's render tree is authoritative.
            ctx = self._build_modal_render_context(
                visible_tree,
                sort_by=sort_by,
                sort_direction=sort_direction,
                since=since,
            )
        if ctx is None:
            return {
                "success": False,
                "error": "empty or malformed visible_tree",
                "markdown": "",
                "truncated": False,
                "root_matched": False,
                "cache_stale": False,
                "stale_nodes": [],
            }

        render_root = ctx["render_root"]
        render_by_id = ctx["render_by_id"]
        render_parent_of = ctx["render_parent_of"]
        root_uuid = ctx["root_uuid"]
        root_matched = ctx["root_matched"]
        cache_stale = ctx["cache_stale"]
        stale_nodes = ctx["stale_nodes"]
        abs_overrides = ctx["abs_overrides"]
        intersection_pruned = ctx["intersection_pruned"]

        leaf = str(focus_leaf) if focus_leaf else ""

        # UNMATCHED FOCUS LEAF (Dan's explicit policy): the user clicked a row
        # the cache could not match, so it was pruned out of the intersection
        # render tree. Do NOT silently render a different node -- tell them
        # plainly and how to fix it. We only trip this when the leaf was
        # genuinely requested (non-empty), is present in the ORIGINAL DOM tree
        # (so it really was a real row), and is ABSENT from the render tree
        # because of intersection pruning. (When not pruned, every DOM row is in
        # the render tree, so this never fires for the normal/healthy case.)
        if (
            leaf
            and leaf in ctx["by_id"]
            and leaf not in render_by_id
        ):
            return {
                "success": True,
                "markdown": "",
                "truncated": False,
                "root_matched": root_matched,
                "cache_stale": True,
                "stale_nodes": stale_nodes[:200],
                "unmatched_focus_leaf": leaf,
                "error": (
                    "The server could not match the node you just clicked in "
                    "the nodes cache, so it cannot be rendered. Please refresh "
                    "the nodes cache. Hint: freeze the modal after refreshing "
                    "to avoid this error in the future."
                ),
            }

        # Option-Y focus path (modal-root -> focus_leaf, root-first).
        focus_path: list[str] | None = None
        focus_index_path: list[int] | None = None
        if (
            focus_ancestor_path is not None
            and leaf
            and leaf != root_uuid
        ):
            # OCCURRENCE-EXACT: build the path DIRECTLY from the supplied
            # ancestor chain (root-first) + the leaf, rather than walking the
            # ambiguous parent_of chain. Validate it starts at the render root;
            # otherwise fall back to None (whole-tree render) rather than
            # mis-prune. This is what makes a SORTED DOM row click land on the
            # exact occurrence the user clicked (same guarantee as the slice
            # path's _render_slice_row_view).
            chain = [str(p) for p in focus_ancestor_path if p]
            chain.append(leaf)
            # PHASE 0.5 STEP 12b sub-commit 3 (ap:S12BREMAIN) -- EXACT-OR-ERROR
            # FLIP on the SORTED branch. A REQUESTED (non-empty, non-root)
            # focus with a supplied ancestor_path that CANNOT be resolved
            # occurrence-exactly against THIS render tree now FAILS LOUD (the
            # focus_unresolved return below), matching the unsorted-bridge
            # branch. Pre-12b it silently left focus_index_path None and the
            # composer's uuid-set focus_path fallback produced a
            # wrong-breadcrumb view; that lenient degrade is the exact
            # silent-wrong-render this contract kills.
            resolved = None
            if chain and chain[0] == root_uuid:
                focus_path = chain
                # Resolve the clicked triple to its exact list-rooted index
                # path against the SAME [render_root] forest the composer
                # renders, then round-trip-assert it lands on the clicked uuid.
                # This is the occurrence-exact disambiguator for a SORTED DOM
                # row click where (uuid, ancestor_path) can repeat (the slice
                # path's twin).
                resolved = self._resolve_focus_index_path(
                    [render_root],
                    uuid=leaf,
                    ancestor_path=[str(p) for p in focus_ancestor_path if p],
                    occurrence=focus_occurrence,
                )
                if resolved is not None and self._node_uuid_at_index_path(
                    [render_root], resolved
                ) == leaf:
                    focus_index_path = resolved
                else:
                    resolved = None
            if resolved is None:
                # EXACT-OR-ERROR: a real, requested, in-render-tree SORTED
                # focus we could NOT resolve. Do NOT widen to whole-document /
                # a uuid-set wrong render -- surface the loud stale reply
                # (identical shape to the unsorted-bridge branch below).
                return {
                    "success": True,
                    "markdown": "",
                    "truncated": False,
                    "root_matched": root_matched,
                    "cache_stale": bool(cache_stale),
                    "stale_nodes": stale_nodes[:200],
                    "focus_unresolved": leaf,
                    "error": (
                        "The server could not resolve the exact node you "
                        "clicked against the current render tree, so it will "
                        "not guess. Please refresh the nodes cache and retry "
                        "(freeze the modal after refreshing to avoid this in "
                        "the future)."
                    ),
                }
        elif leaf and leaf in render_by_id and leaf != root_uuid:
            # SCALAR-FOCUS BRIDGE (Phase 0.5 Step 9, ap:EXECLDG / v3.2
            # Correction #4, ap:FOCUSBRIDGE) -- the HIGHEST-TRAFFIC path.
            # The unsorted live-DOM row click arrives as a BARE focus_leaf (no
            # ancestor_path / occurrence). The legacy behavior reconstructed
            # the root-first chain by walking the ambiguous parent_of map and
            # handed the composer a uuid-SET focus_path. That is fine while
            # uuid is unique (the unsorted case), but it is a SEAM: a naive
            # migration that widened a bare focus_leaf through canonical-focus
            # logic could get an empty ancestor_path, fail the render-root
            # check, and SILENTLY fall through to a whole-document render --
            # the worst failure mode precisely because this is the single most
            # common interaction (a wrong render, invisibly, on the
            # highest-traffic path -- the silent-degrade the exact-or-error
            # contract exists to kill).
            #
            # THE BRIDGE (per v3.2): CANONICALIZE the scalar focus HERE, at the
            # DOM-producer boundary, USING the authoritative render parent map:
            #   * derive ancestor_path (root-first, self excluded) from
            #     render_parent_of and occurrence=0 (uuid is unique on the
            #     unsorted path), then RESOLVE it occurrence-exactly against
            #     the SAME [render_root] forest the composer renders (the
            #     identical authority the sorted branch above uses:
            #     _resolve_focus_index_path + _node_uuid_at_index_path);
            #   * a REQUESTED (non-empty, present, non-root) leaf that CANNOT
            #     be canonicalized/resolved against the render forest FAILS
            #     LOUD (return below) -- NEVER a silent whole-document degrade;
            #   * a genuinely ABSENT focus (falsy leaf) never reaches this
            #     branch and renders the whole document (the section-9
            #     focus-None path), unchanged.
            # OUTPUT PARITY: on the healthy unique-uuid case the derived
            # ancestor_path == the parent_of walk's chain, so the resolved
            # focus_index_path prunes to the SAME occurrence and the render is
            # byte-for-byte identical to the legacy walk. focus_path is still
            # populated (belt-and-suspenders / the composer's legacy fallback),
            # but focus_index_path drives the render, making the unsorted path
            # occurrence-exact by construction. (Step 12 deletes the parent_of
            # walk after the Step-11 live browser smoke; the canonicalization
            # already runs the show here.)
            chain = []
            cur: str | None = leaf
            guard = 0
            while cur and guard < 4096:
                chain.append(cur)
                if cur == root_uuid:
                    break
                cur = render_parent_of.get(cur)
                guard += 1
            chain.reverse()  # root-first (== canonical ancestor_path + [leaf])
            resolved: list[int] | None = None
            if chain and chain[0] == root_uuid:
                focus_path = chain
                # ancestor_path = the chain WITHOUT the trailing leaf (root-
                # first, self excluded) -- the canonical focus shape.
                ancestor_path = chain[:-1]
                resolved = self._resolve_focus_index_path(
                    [render_root],
                    uuid=leaf,
                    ancestor_path=ancestor_path,
                    occurrence=0,
                )
                if resolved is not None and self._node_uuid_at_index_path(
                    [render_root], resolved
                ) == leaf:
                    focus_index_path = resolved
                else:
                    resolved = None
            if resolved is None:
                # EXACT-OR-ERROR (v3.2 / section-5-Correction-3 / section-9): a
                # real, requested, in-render-tree focus we could NOT
                # canonicalize + resolve. Do NOT widen to whole-document --
                # surface a loud, actionable stale/error reply (mirroring the
                # unmatched-focus branch's shape above, but marked
                # focus_unresolved so it is unmistakably the exact-or-error
                # case, not intersection pruning). The user refreshes /
                # re-freezes and retries.
                return {
                    "success": True,
                    "markdown": "",
                    "truncated": False,
                    "root_matched": root_matched,
                    "cache_stale": bool(cache_stale),
                    "stale_nodes": stale_nodes[:200],
                    "focus_unresolved": leaf,
                    "error": (
                        "The server could not resolve the exact node you "
                        "clicked against the current render tree, so it will "
                        "not guess. Please refresh the nodes cache and retry "
                        "(freeze the modal after refreshing to avoid this in "
                        "the future)."
                    ),
                }

        # PHASE 0.5 STEP 12b (ap:S12BREMAIN) -- MATERIALIZER-DRIVEN. Both focus
        # branches above produced (when a real, non-root focus resolved) an
        # occurrence-exact, round-trip-checked ``focus_index_path`` -- the
        # sorted branch from the supplied (ancestor_path, occurrence), the
        # unsorted branch via the Step-9 scalar-focus bridge (canonicalized
        # occurrence=0). We now mint the CANONICAL focus from that resolved
        # state and route through the ONE shared materializer core instead of
        # threading the loose focus_* side channels into the composer. The
        # composer consumes the NOTE-PRESERVING render_forest + the render-
        # forest-keyed render_policy (breadcrumb body suppression is
        # occurrence/index-path keyed -- occurrence-exact by construction).
        # ``abs_path_overrides`` is still forwarded (the DOM path resolves
        # zoom-proof abs-path leaders from the cache; the materializer preserves
        # every note, so the leader survives). A None / root / unresolved focus
        # leaves ``_mat_focus`` None -> the materializer renders the whole
        # (render) tree -- byte-for-byte the prior whole-document behavior.
        #
        # NOTE (12b scope, FINALIZED in sub-commit 3b): the earlier
        # focus-resolution block above runs verbatim and is LOAD-BEARING -- it
        # owns (i) the EXACT-OR-ERROR loud return for an unresolvable requested
        # leaf, and (ii) the Step-9 SCALAR-FOCUS BRIDGE: the parent_of walk that
        # DERIVES the unsorted bare-focus_leaf's root-first ancestor_path so it
        # can be canonicalized + resolved occurrence-exactly. Per ap:S12BSURG
        # item (2), that DERIVATION is kept; only the composer PLUMBING it used
        # to feed was removed. As of sub-commit 3b the composer no longer
        # accepts focus_* at all, so ``focus_path`` here is purely a local
        # intermediate: it supplies the canonical ``ancestor_path`` (_mv_anc
        # below) for the materializer focus. focus_index_path drives which
        # occurrence resolves; the materializer produces the option-Y
        # render_forest.  There is NO composer focus path left to delete.
        _mat_focus: dict[str, Any] | None = None
        if focus_index_path is not None and leaf:
            _mv_anc = (focus_path or [])[:-1] if focus_path else []
            try:
                _mv_occ = (
                    int(focus_occurrence)
                    if focus_occurrence is not None
                    else 0
                )
            except (TypeError, ValueError):
                _mv_occ = 0
            _mat_focus = {
                "mode": "row",
                "uuid": leaf,
                "ancestor_path": _mv_anc,
                "occurrence": _mv_occ,
            }
        # U6 (ap:E03BN3): THE chronological signal, computed from this view's
        # OWN sort_by/since parameters -- the single-view path receives the
        # ribbon's values from the WS handler, and the snapshot path forwards
        # them per row, so both paths' ctx (sorted + since-pruned) and this
        # boolean always describe the SAME render. The DOM modal carries no
        # RenderProjectionSpec, so there is no ancestor_notes flag to fold in
        # here: the opt-out is spec-surface-only and the modal inherits the
        # rule from the server (no client change -- §10).
        _chronological_mv = _since_render_is_chronological(sort_by, since)
        _mrd = self.materialize_from_document_forest(
            [render_root],
            focus=_mat_focus,
            deprecated_ids=None,  # DOM modal has no Phase-2 DEPBOD set
            direct_child_counts=ctx.get("direct_child_counts"),
            uuid_prefix_collisions=ctx.get("uuid_prefix_collisions"),
            source_metrics=ctx.get("source_metrics"),
            chronological=_chronological_mv,
        )
        markdown = self._build_markdown_preview_from_tree(
            _mrd.render_forest,
            suppress_metadata=True,
            abs_path_overrides=abs_overrides or None,
            root_in_non_md_file=bool(ctx.get("root_in_non_md_file")),
            headings_only=headings_only,
            # STEP 12b: NO focus_* params -- breadcrumb suppression + rebase are
            # policy-driven now.
            render_policy=_mrd.policy_by_occurrence,
        )

        truncated = False
        if isinstance(max_chars, int) and max_chars > 0 and len(markdown) > max_chars:
            markdown = markdown[:max_chars]
            truncated = True

        return {
            "success": True,
            "markdown": markdown,
            "truncated": truncated,
            "root_matched": root_matched,
            "cache_stale": bool(cache_stale),
            "stale_nodes": stale_nodes[:200],
            "intersection_pruned": intersection_pruned,
            # `since` echo (DOM Form-A): the resolved pivot (or None) + whether
            # the window came back empty (a valid answer). None on the snapshot
            # path (ctx passed in), which reports since at the top level.
            "since_applied": ctx.get("since_applied"),
            "empty_window": bool(ctx.get("empty_window")),
            "error": None,
        }

    # @beacon[
    #   id=carto-rev-md-modal@compose-snapshot,
    #   slice_labels=nexus--md-preview,
    #   kind=ast,
    #   comment=Pre-render EVERY visible row's option-Y view (below-threshold path) returning {uuid:{markdown,truncated}} the browser caches for instant row clicks. Builds the tree-global render context ONCE (cache map / abs-path overrides / UUID-set membership staleness / intersection prune) and reuses it per row, so only the irreducible O(N) per-row render walk remains (the prior per-row context rebuild was gratuitously quadratic-plus).,
    # ]
    def compose_markdown_modal_snapshot(
        self,
        visible_tree: dict[str, Any] | None,
        *,
        note_source: str = "dom",
        max_chars: int | None = None,
        sort_by: str | None = None,
        sort_direction: str = "asc",
        headings_only: bool = False,
        since: _SinceSpec | None = None,
    ) -> dict[str, Any]:
        """Pre-render EVERY visible row's option-Y view (below-threshold path).

        Loops every visible node as a selectable row and composes its per-row
        view via :meth:`compose_markdown_modal_view`, returning a
        ``{uuid: {markdown, truncated}}`` map the browser caches so subsequent
        row clicks are instant lookups (no round trip). Used only when the
        visible-tree total text size is at or below the configured threshold.

        SHARED-CONTEXT: the tree-global invariants (normalized root, flatten,
        cache map, abs-path overrides, UUID-set membership staleness, intersection prune)
        are built ONCE via :meth:`_build_modal_render_context` and passed to
        every per-row :meth:`compose_markdown_modal_view` call as ``ctx``. The
        per-row render walk is the spec-accepted O(N); the previously-quadratic
        per-row rebuild of cache/flatten/abs-path resolution is eliminated.
        Rows iterate over the RENDER tree (the intersection-pruned tree when
        the cache couldn't match every DOM UUID), so the snapshot's row set
        matches what each row actually renders.
        """
        ctx = self._build_modal_render_context(
            visible_tree,
            sort_by=sort_by,
            sort_direction=sort_direction,
            since=since,
        )
        if ctx is None:
            return {
                "success": False,
                "error": "empty or malformed visible_tree",
                "renders": {},
                "root_matched": False,
                "cache_stale": False,
                "stale_nodes": [],
            }

        root_matched = ctx["root_matched"]
        cache_stale = ctx["cache_stale"]
        stale_nodes = ctx["stale_nodes"]

        # UNIVERSAL SERVER-AUTHORED ROWS (Phase 0, Dan 2026 -- pre-multi-select
        # row-identity consolidation). The top-half flat tree list is ALWAYS
        # built by the ONE shared row-identity authority (_build_modal_rows over
        # the render_root) and emitted -- SORTED **and** UNSORTED alike -- so
        # every provenance (DOM snapshot / DOM single / frozen / slice) speaks
        # the SAME occurrence-exact (uuid, ancestor_path, occurrence) contract.
        # HISTORY: this path formerly emitted `rows` ONLY when a timestamp sort
        # was active and let the browser DOM-walk build the unsorted list (with
        # a uuid-keyed snapshot). That two-regime seam is retired: keeping the
        # server as the single source of row ORDER + IDENTITY is the
        # prerequisite for multi-select focus (which must resolve a SET of row
        # triples against the exact physical render forest). The render_root is
        # the intersection-pruned tree under staleness, so the list now honestly
        # reflects what the bottom pane can render (a DOM-only unrenderable node
        # is absent from the list rather than clickable-then-warning) -- an
        # accepted, Dan-blessed behavior change surfaced by the staleness-shrink
        # lock.
        rows: list[dict[str, Any]] = self._build_modal_rows(ctx["render_root"], cache_by_id=ctx.get("cache_by_id"))

        # Row-identity key (uuid, ancestor_path, occurrence) -> stable string.
        # MUST stay byte-for-byte identical to server._slice_row_key and the
        # client-side sliceRowKey (same \x1f separators + layout) so a snapshot
        # lookup and a re-projected render agree. Inlined here (rather than
        # imported from server.py) to avoid a client<-server circular import;
        # the format is a frozen 3-field contract.
        def _row_key(r: dict[str, Any]) -> str:
            ru = str(r.get("uuid") or "")
            rp = "\x1f".join(str(p) for p in (r.get("ancestor_path") or []))
            try:
                ro = int(r.get("occurrence") or 0)
            except (TypeError, ValueError):
                ro = 0
            return f"{ru}\x1f|{rp}\x1f#{ro}"

        # UNIVERSAL TRIPLE-KEYED SNAPSHOT. Drive the render map off the ROWS and
        # key it by the (uuid, ancestor_path, occurrence) triple in BOTH orders.
        # A uuid-keyed map was only ever safe when uuid happened to be unique
        # (the old unsorted case); the triple key is correct there too (occ 0,
        # empty-or-short path) AND collision-free once a sort re-emits a
        # straddled ancestor. focus_ancestor_path + focus_occurrence make each
        # pre-render OCCURRENCE-EXACT; the client looks each row up by the same
        # sliceRowKey. This is byte-for-byte the sorted path, now applied to
        # every render.
        renders: dict[str, dict[str, Any]] = {}
        for r in rows:
            rk = _row_key(r)
            view = self.compose_markdown_modal_view(
                visible_tree,
                r.get("uuid"),
                note_source=note_source,
                max_chars=max_chars,
                ctx=ctx,
                focus_ancestor_path=[str(p) for p in (r.get("ancestor_path") or [])],
                # OCCURRENCE-EXACT: pre-render this row by its exact index
                # path among repeated (uuid, ancestor_path) re-emissions.
                focus_occurrence=r.get("occurrence"),
                headings_only=headings_only,
                # U6 (ap:E03BN3): forward the sort/since CONTEXT so the view's
                # chronological-ancestor signal matches the single-view path
                # (ctx stays authoritative for the tree itself -- the view
                # ignores these for context-building when ctx is present and
                # reads them ONLY to compute render_is_chronological). Without
                # this, snapshot-pre-rendered rows of a chronological modal
                # would print ancestor notes while on-demand rows of the SAME
                # render suppress them.
                sort_by=sort_by,
                sort_direction=sort_direction,
                since=since,
            )
            renders[rk] = {
                "markdown": view.get("markdown", ""),
                "truncated": bool(view.get("truncated", False)),
            }

        return {
            "success": True,
            "renders": renders,
            # render_keyed_by is now ALWAYS 'row' (the universal triple key).
            # Retained (rather than dropped) so the client's dockedServerRowKey
            # indirection stays a single switch point and any older client
            # build degrades predictably.
            "render_keyed_by": "row",
            "rows": rows,
            "root_matched": root_matched,
            "cache_stale": bool(cache_stale),
            "stale_nodes": stale_nodes[:200],
            "intersection_pruned": ctx["intersection_pruned"],
            # `since` echo (DOM Form-A): resolved once for the whole snapshot
            # from the shared ctx (the prune already shaped render_root, so the
            # rows + every per-row render reflect it).
            "since_applied": ctx.get("since_applied"),
            "empty_window": bool(ctx.get("empty_window")),
            "error": None,
        }

    # @beacon[
    #   id=carto-rev-md-modal@compose-rows-only,
    #   slice_labels=nexus--md-preview,
    #   kind=ast,
    #   comment=ROWS-ONLY docked-modal response (FIX 2 corollary ⑥b): build the SAME render context the snapshot/single paths build (sort + since prune -> render_root) and emit ONLY the ordered tree-view rows via the shared _build_modal_rows authority -- NO per-row markdown compose, so it is O(N) and never triggers the FROZEN-DOM-SINGLE freeze hang. Feeds the frozen top-half list + the occurrence triples that make each subsequent single render occurrence-exact. Reuses _build_modal_render_context + _build_modal_rows verbatim, so row identity cannot drift from the snapshot/single paths.,
    # ]
    def compose_markdown_modal_rows(
        self,
        visible_tree: dict[str, Any] | None,
        *,
        note_source: str = "dom",
        sort_by: str | None = None,
        sort_direction: str = "asc",
        since: _SinceSpec | None = None,
    ) -> dict[str, Any]:
        """Ordered tree-view rows ONLY (no per-row Markdown compose).

        The FROZEN-DOM-SINGLE ordered-rows response (FIX 2 corollary). When a
        chronological sort (created / modified) is active in FROZEN-DOM-SINGLE
        mode, the browser needs the SAME reordered tree-view row list the
        per-row single renders will use -- a document-order DOM walk cannot
        reproduce it because the trie-merge re-emits straddled ancestors, and
        each row must carry its ``(uuid, ancestor_path, occurrence)`` triple so
        the follow-up single render is occurrence-exact.

        This builds the tree-global render context ONCE via
        :meth:`_build_modal_render_context` (which applies the timestamp sort +
        the ``since`` prune to produce ``render_root``) and emits the ordered
        rows via the shared :meth:`_build_modal_rows` authority -- and NOTHING
        else. There is NO per-row Markdown composition, so the cost is the O(N)
        context build + one O(N) row walk; it deliberately avoids the all-rows
        compose that made the above-threshold freeze hang.

        Unlike the snapshot path (which omits ``rows`` when unsorted so the
        browser keeps its own DOM walk), this endpoint ALWAYS emits ``rows`` —
        sorted OR document-order — because the FROZEN-DOM-SINGLE caller has NO
        live DOM to walk (it renders from a captured tree) and therefore needs
        the server-authoritative ordering in BOTH cases: a sort produces the
        reordered tree, and clearing the sort produces the captured tree's
        natural document order. Emitting rows unconditionally is exactly why a
        sort<->none toggle in frozen-single mode just re-fetches here and always
        gets a correct top-half list. Returns the staleness / root-match signals
        + the ``since`` echo so the ribbon bars stay honest, mirroring the
        snapshot reply shape (minus ``renders``). The rows are always keyed
        'row' (they carry the full (uuid, ancestor_path, occurrence) triple; a
        row click sends that triple for occurrence-exact per-row rendering).
        """
        ctx = self._build_modal_render_context(
            visible_tree,
            sort_by=sort_by,
            sort_direction=sort_direction,
            since=since,
        )
        if ctx is None:
            return {
                "success": False,
                "error": "empty or malformed visible_tree",
                "rows": None,
                "render_keyed_by": "row",
                "root_matched": False,
                "cache_stale": False,
                "stale_nodes": [],
            }
        # ALWAYS emit rows (sorted or document order) — see the docstring.
        rows = self._build_modal_rows(ctx["render_root"], cache_by_id=ctx.get("cache_by_id"))
        return {
            "success": True,
            "rows": rows,
            "render_keyed_by": "row",
            "root_matched": ctx["root_matched"],
            "cache_stale": bool(ctx["cache_stale"]),
            "stale_nodes": ctx["stale_nodes"][:200],
            "intersection_pruned": ctx["intersection_pruned"],
            "since_applied": ctx.get("since_applied"),
            "empty_window": bool(ctx.get("empty_window")),
            "error": None,
        }

    # NOTE (July 2026): the former client-side `since` twins
    # `_prune_forest_since` and `_compute_since_window_pivot_client` were
    # REMOVED here. They existed only to dodge a client<-server import cycle by
    # re-exposing the pure-module prune/pivot under a client method name; once
    # every `since` call site on both server and client was routed through the
    # ONE shared orchestrator `glimpse_since_policy.apply_since_to_forest`
    # (imported directly as `_since_apply_to_forest`), these delegating
    # wrappers had zero callers. Deleting them removes dead delegation surface
    # rather than leaving a second, easy-to-drift name for the same behavior.
    # If a future caller genuinely needs the raw prune/pivot, import them from
    # `glimpse_since_policy` (the single source of truth), not from here.

    # @beacon[
    #   id=auto-beacon@WorkFlowyClientNexus.workflowy_glimpse-33h8,
    #   role=workflowy_glimpse(self, node_id, use_efficient_traversal: bool, output_file, suppress_metadata: bool, as_markdown: bool, target_tab, sort_by, sort_direction, headings_only, since, _ws_connection, _ws_queue),
    #   slice_labels=nexus--md-preview,live-dom,
    #   kind=ast,
    #   comment=Live-DOM GLIMPSE retains the existing extraction and composer paths; its headings facts share one pinned map and exact-view indexes while output-file fallback maps remain independently scoped.,
    # ]
    async def workflowy_glimpse(
        self, node_id: str | None = None, use_efficient_traversal: bool = False,
        output_file: str | None = None, suppress_metadata: bool = False,
        as_markdown: bool = True, target_tab: str | None = None,
        sort_by: str | None = None, sort_direction: str = "asc",
        headings_only: bool = False, since: _SinceSpec | None = None,
        # [ap:TVIIBN] 4d(a): recency basis of a 'newest' item_count selection.
        recent_by: str | None = None,
        # [ap:0M6VP8] part a: the heading-id form (short by default).
        full_uuids: bool = False,
        _ws_connection=None, _ws_queue=None
    ) -> dict[str, Any]:
        """Load node tree via WebSocket (GLIMPSE command).

        Internal client method backing the public ``glimpse`` MCP tool.
        ``node_id`` is optional; when omitted, the Chrome/Electron extension
        auto-resolves to whatever bullet the user is currently zoomed into
        (the DOM element carrying CSS class ``project root``). Explicit
        UUID-targeted reads use the separate ``workflowy_scry`` path.

        ``target_tab`` is an optional string naming WHICH Workflowy tab
        to GLIMPSE when more than one is connected to the broker. It accepts
        either a human-set tab ALIAS or an opaque ``endpoint_id``; the broker
        resolves it ALIAS-FIRST (by exact, whole-string match), then falls
        back to endpoint_id. The alias may be a multi-word PHRASE with spaces
        (e.g. ``"spine"`` or ``"my big project"``) — pass it exactly as the
        user named the tab, including internal spaces; it is matched
        verbatim, not split into tokens. Leave it None for the common
        single-tab case (the broker auto-selects the only connected tab).
        With multiple tabs and no ``target_tab``, the broker returns an
        actionable error listing the available tab aliases/ids.
        """
        import asyncio
        import json as json_module
        import os

        # Translate "no UUID" into the explicit sentinel the extension expects.
        # Kept as an explicit string (rather than null) so the WebSocket payload
        # and extension contract remain stable and inspectable in logs.
        if not node_id:
            node_id = "__current_zoom__"

        # Host-aware resolution ONCE, before ANY side effect (the WebSocket
        # query included — a refused output_file fails here with zero browser
        # work and zero bytes written; spec [ap:1T7JZ0] P1, §13 row 12).
        # Raised OUTSIDE the WS try/except ladder below, so the teaching
        # ToolPathError propagates as today's client-layer errors do (§6.7),
        # never laundered into a "WebSocket error". The RESOLVED string flows
        # into both disk branches (Markdown write and terrain fan-out).
        _gl_path_res = None
        if output_file is not None:
            from ..tool_path_resolution import resolve_tool_path

            _gl_path_res = resolve_tool_path(
                output_file, param="output_file",
                context="glimpse.run", direction="write",
            )

        # Public API surface exposes a single user-facing flag (as_markdown).
        # The two flags are always coupled in practice: markdown rendering is
        # only readable when generated Cartographer metadata blocks are
        # stripped. The bracketed preview_tree form preserves metadata for
        # structural inspection. Enforcing the coupling here means downstream
        # branching logic stays unchanged; suppress_metadata remains a vestigial
        # internal kwarg so a future caller could opt back into the orthogonal
        # combination if a real use case ever arises.
        if as_markdown:
            suppress_metadata = True

        # TIMESTAMP SORT (optional) -- shared with the docked modal via the
        # same _reorder_tree_by_timestamp pre-pass + the same cache_by_id, so
        # GLIMPSE markdown output matches the modal for the same tree+sort.
        # Normalize defensively: unknown sort_by -> None (unsorted = current
        # behavior, byte-for-byte); unknown direction -> asc. Sorting applies
        # only to as_markdown output (the bracketed full/UUID tree is never
        # reordered -- it is a structural inspection view).
        _sort_by = str(sort_by).strip().lower() if sort_by else None
        if _sort_by not in ("created", "modified"):
            _sort_by = None
        _sort_dir = str(sort_direction or "asc").strip().lower()
        if _sort_dir not in ("asc", "desc"):
            _sort_dir = "asc"

        # UNIT C (ap:E03BN3 / ap:W53A69, ledger CF-7): THE chronological-render
        # signal for the bare live-DOM compose, computed ONCE from the SAME
        # normalized sort + SinceSpec the reorder/since steps below consume --
        # exactly like every other producer (mirrors producer 3,
        # _glimpse_dispatch_dom_capture). A window-form since is chronological
        # on its OWN axis even without a presentation sort (apply_since_to_forest
        # Forms A/B: no 'requires a sort' rejection exists there); an item-count
        # tail is ALSO chronological since CF-13 -- both selections ('newest
        # N'/'last N' by the recency basis and the positional 'bottom N')
        # withhold ancestor notes -- while its excerpt order stays document
        # order unless a presentation sort is present. The
        # live-DOM surface carries no RenderProjectionSpec, so there is no
        # ancestor_notes opt-out to fold in here.
        _chronological_gl = _since_render_is_chronological(_sort_by, since)

        logger = _ClientLogger()

        # Max time we wait for the Chrome/Electron extension to extract + return DOM.
        # Large context slices can legitimately take >5s.
        ws_timeout_s = float(os.getenv("WORKFLOWY_GLIMPSE_WS_TIMEOUT_S", "30"))

        # Record the moment we send the request so that, on receive-timeout,
        # we can distinguish a stale PayloadTooBig close from a previous
        # request vs. a fresh one caused by THIS request's response.
        import time as _time_module
        request_sent_monotonic = _time_module.monotonic()

        # Try WebSocket first
        if _ws_connection and _ws_queue:
            try:
                logger.info(f"🔌 WebSocket extraction for {node_id[:8]}... (timeout={ws_timeout_s:.1f}s)")

                # Pass as_markdown through to the extension so its transport
                # size-guard can phrase the "payload too large" error correctly.
                # The extension always measures the FULL node tree (the bytes
                # that actually cross the WebSocket); Markdown stripping happens
                # here on the server AFTER the hop. Without this flag the
                # extension cannot tell the user that, in Markdown mode, the
                # eventual output is likely far smaller than the transport size
                # it is reporting. The extension ignores the field if unset.
                # Stage-0 correlation: stamp a unique request_id on every
                # outbound GLIMPSE request. The extension echoes it back on the
                # response (success AND error paths). We then consume from the
                # shared queue ONLY the frame whose request_id matches, dropping
                # (and logging) any stale / foreign / orphaned frame instead of
                # blindly trusting FIFO order. This makes the historical
                # "off-by-one" mis-delivery structurally impossible, even when
                # multiple MCP server instances briefly share one browser peer.
                #
                # Fully internal: the request_id never appears in the public
                # `glimpse` tool signature and is never seen by the agent. It
                # exists only for the duration of this WebSocket round-trip.
                import uuid as _uuid_module
                request_id = _uuid_module.uuid4().hex
                request = {
                    "action": "extract_dom",
                    "node_id": node_id,
                    "as_markdown": bool(as_markdown),
                    "request_id": request_id,
                }
                # Optional single-token tab target (alias-or-endpoint_id).
                # Only included when set, so single-tab use sends no target and
                # the broker auto-selects the only connected tab.
                if target_tab:
                    request["target_tab"] = str(target_tab)
                # Preferred path: local request_id demux. Register BEFORE
                # sending so a very fast extract_dom reply cannot race the
                # waiter registration, and so concurrent/nested Direction-A
                # calls cannot cannibalize one another's replies. This is the
                # live-DOM GLIMPSE sibling of the generic _ws_request_response
                # demux path below.
                if (
                    hasattr(_ws_queue, "register_correlated_waiter")
                    and hasattr(_ws_queue, "wait_for_correlated")
                ):
                    _registered = False
                    try:
                        _ws_queue.register_correlated_waiter(request_id)
                        _registered = True
                        await _ws_connection.send(json_module.dumps(request))
                        response = await _ws_queue.wait_for_correlated(
                            request_id, ws_timeout_s
                        )
                    finally:
                        if _registered and hasattr(_ws_queue, "unregister_correlated_waiter"):
                            try:
                                _ws_queue.unregister_correlated_waiter(request_id)
                            except Exception:
                                pass
                else:
                    await _ws_connection.send(json_module.dumps(request))

                    # Fallback for a legacy raw asyncio.Queue. In normal
                    # production websocket_handler installs the request-id demux
                    # above; this destructive FIFO loop is kept only for
                    # backwards compatibility with any raw-queue caller.
                    _deadline = _time_module.monotonic() + ws_timeout_s
                    response = None
                    while True:
                        _remaining = _deadline - _time_module.monotonic()
                        if _remaining <= 0:
                            raise asyncio.TimeoutError()
                        candidate = await asyncio.wait_for(_ws_queue.get(), timeout=_remaining)
                        candidate_rid = (
                            candidate.get("request_id")
                            if isinstance(candidate, dict)
                            else None
                        )
                        if candidate_rid == request_id:
                            response = candidate
                            break
                        # Foreign / stale / request_id-less frame: log and keep
                        # waiting for OUR correlated response (fail-hard on absence).
                        logger.info(
                            f"\u26a0\ufe0f Dropping uncorrelated GLIMPSE frame "
                            f"(request_id={candidate_rid!r}, expected={request_id!r})"
                        )

                if response.get('success') and 'children' in response:
                    response['_source'] = 'websocket'
                    logger.info("✅ WebSocket GLIMPSE successful")

                    # Attach preview output. Optional suppress_metadata strips generated
                    # Cartographer metadata from notes for display only. Optional
                    # as_markdown renders the same in-memory tree as compact Markdown
                    # instead of the bracketed preview_tree format.
                    preview_tree = None
                    preview_markdown = None
                    try:
                        root_obj = response.get("root") or {}
                        children = response.get("children") or []
                        preview_nodes: list[dict[str, Any]]
                        if isinstance(root_obj, dict):
                            root_obj.setdefault("children", children)
                            if suppress_metadata and not as_markdown:
                                self._strip_cartographer_metadata_from_tree_for_preview(root_obj)
                            preview_nodes = [root_obj]
                        else:
                            if suppress_metadata and not as_markdown:
                                for child in children:
                                    if isinstance(child, dict):
                                        self._strip_cartographer_metadata_from_tree_for_preview(child)
                            preview_nodes = children

                        _ho_policy = None
                        _ho_counts = None
                        _ho_source_metrics = None
                        if headings_only:
                            from ..cache_render_spec import RenderPolicy
                            from ..dock_peek_metrics import build_render_source_metrics
                            from ..node_child_counts import build_direct_child_counts
                            from .api_client_nexus import build_uuid_prefix_collisions

                            # Computed ONCE (Unit C): the full/UUID branch below
                            # keeps consuming _ho_policy unchanged; the markdown
                            # branch feeds the SAME index to the materializer.
                            _ho_cache = self._modal_cache_nodes_by_id()
                            _ho_counts = build_direct_child_counts(_ho_cache)
                            # [ap:UH0UOU]: the four-field headings vocabulary,
                            # over the same cache map rooted at this render's
                            # top-level preview nodes.
                            _ho_source_metrics = build_render_source_metrics(
                                _ho_cache,
                                [
                                    str(n.get("id") or n.get("uuid") or "")
                                    for n in preview_nodes
                                    if isinstance(n, dict)
                                ],
                            )
                            # [ap:0M6VP8] part a: heading ids print SHORT (the
                            # same authority every other surface uses), lengthened
                            # just enough when the 8-hex prefix collides across
                            # the cache; full_uuids prints the full UUID instead.
                            _ho_policy = RenderPolicy(
                                direct_child_counts=_ho_counts,
                                uuid_prefix_collisions=(
                                    None
                                    if full_uuids
                                    else build_uuid_prefix_collisions(_ho_cache)
                                ),
                                full_uuid_headings=bool(full_uuids),
                                source_metrics=_ho_source_metrics,
                            )
                        if as_markdown:
                            # ROOT REGIME SEED (zoom-inside-source-file fix),
                            # shared with the docked modal so GLIMPSE==modal
                            # output is preserved for the same input tree. When
                            # the user GLIMPSEs while zoomed strictly INSIDE a
                            # non-Markdown source file, that file's FILE node is
                            # ABOVE the sent root and absent from the tree, so
                            # the walk would otherwise mis-promote source-code
                            # '#'-comment notes to Markdown headings. We classify
                            # the SINGLE render root against the /nodes-export
                            # cache (full ancestor chain, zoom-proof) via the
                            # shared helper. Best-effort + fail-soft: only the
                            # single-root case (preview_nodes == [root_obj])
                            # carries an unambiguous root UUID; a multi-top list
                            # or any cache miss leaves the seed False (prior
                            # behavior). This NEVER forces a /nodes-export
                            # refresh — it only reads whatever cache exists.
                            _glimpse_root_seed = False
                            try:
                                if (
                                    len(preview_nodes) == 1
                                    and isinstance(preview_nodes[0], dict)
                                ):
                                    _gr_uuid = str(
                                        preview_nodes[0].get("id")
                                        or preview_nodes[0].get("uuid")
                                        or ""
                                    )
                                    if _gr_uuid:
                                        _glimpse_root_seed = (
                                            self._root_in_non_md_file_from_cache(
                                                _gr_uuid,
                                                self._modal_cache_nodes_by_id(),
                                            )
                                        )
                            except Exception:
                                _glimpse_root_seed = False
                            # Optional timestamp reorder (created / modified)
                            # before composing. Keys join the same /nodes-export
                            # cache the root seed used; sort_by=None is identity.
                            _sorted_preview_nodes = preview_nodes
                            _since_cache = self._modal_cache_nodes_by_id()
                            if _sort_by in ("created", "modified"):
                                _reordered = self._reorder_tree_by_timestamp(
                                    preview_nodes,
                                    sort_by=_sort_by,
                                    direction=_sort_dir,
                                    cache_by_id=_since_cache,
                                )
                                if _reordered:
                                    _sorted_preview_nodes = _reordered
                            # `since` filter -- LIVE-DOM path, run AFTER the
                            # reorder on the sorted forest via the ONE shared
                            # orchestrator apply_since_to_forest (the SAME entry
                            # point the cache tail + modal use). It classifies
                            # the token's form and applies each form's pivot
                            # internally: a time WINDOW ('1w'/...) needs NO
                            # presentation sort (the since<->sort decouple --
                            # the pivot measures the SinceSpec's OWN
                            # created/modified axis) and computes its data-edge
                            # pivot here; an ITEM COUNT needs no sort either
                            # and selects the N newest leaves by the recency
                            # basis ('newest N'/'last N'; the sort axis when it
                            # is a timestamp, else 'modified') or the
                            # positional tail ('bottom N'). Form B
                            # (curated) never reaches the live-DOM path
                            # (slice-only; rejected upstream), so no curated
                            # pivot is injected. A malformed token was already
                            # rejected by the glimpse() fail-fast guard; the
                            # returned error (if any) is ignored here because
                            # the guard is authoritative -- we just take the
                            # (possibly pruned) forest.
                            if since is not None:
                                _pruned2, _sa2, _err2 = _since_apply_to_forest(
                                    _sorted_preview_nodes,
                                    since_spec=since,
                                    sort_by=_sort_by,
                                    direction=_sort_dir,
                                    cache_by_id=_since_cache,
                                    # [ap:TVIIBN] 4d(a): the 'newest'
                                    # item_count selection's basis.
                                    recent_by=recent_by,
                                )
                                if not _err2:
                                    _sorted_preview_nodes = (
                                        _pruned2 if _pruned2 is not None else []
                                    )
                            # UNIT C (ap:E03BN3 / ap:W53A69, ledger CF-7): the
                            # bare live-DOM compose routes through the ONE shared
                            # materializer like every other producer (mirrors
                            # _glimpse_dispatch_dom_capture / compose_markdown_
                            # modal_view): the chronological-ancestor cause set
                            # is computed ONLY inside the materializer -- no
                            # producer-side ancestor set, no second suppression
                            # path. focus is always None on this surface (no
                            # RenderProjectionSpec), so render_forest is the
                            # whole note-preserving clone of the sorted+since-
                            # pruned forest and the policy's rebase entries
                            # equal the composer's inline fallback by
                            # construction (Step-4 unfocused parity): document
                            # order stays byte-identical, while a chronological
                            # render withholds every non-leaf note body
                            # (headings, rows, counts, order unchanged).
                            _mrd_gl = self.materialize_from_document_forest(
                                _sorted_preview_nodes,
                                direct_child_counts=_ho_counts,
                                # [ap:0M6VP8] part a: the same short-heading
                                # facts the _ho_policy carries above.
                                uuid_prefix_collisions=(
                                    None if _ho_policy is None
                                    else _ho_policy.uuid_prefix_collisions
                                ),
                                full_uuid_headings=(
                                    False if _ho_policy is None
                                    else _ho_policy.full_uuid_headings
                                ),
                                # [ap:UH0UOU]: the same four-field headings facts.
                                source_metrics=_ho_source_metrics,
                                deprecated_ids=None,  # live DOM has no Phase-2 DEPBOD set
                                chronological=_chronological_gl,
                            )
                            preview_markdown = self._build_markdown_preview_from_tree(
                                _mrd_gl.render_forest,
                                suppress_metadata=suppress_metadata,
                                root_in_non_md_file=_glimpse_root_seed,
                                headings_only=headings_only,
                                render_policy=_mrd_gl.policy_by_occurrence,
                            )
                        else:
                            # FULL (UUID/JSON) mode — Task C: surface the
                            # absolute on-disk path of every Cartographer
                            # FILE/FOLDER/ROOT node inline in the preview tree,
                            # so an agent never has to reconstruct it from the
                            # heading/UUID chain (the same mistake that
                            # motivated this work). We resolve paths here, in
                            # the markdown-mode-agnostic full-mode branch,
                            # because heading promotion does not apply to JSON
                            # — only the absolute path does. Build a flat
                            # {uuid: abs_path} map over SHADOW COPIES (synthesized
                            # parent_id) and pass it to the renderer, which only
                            # READS it. ZERO mutation of the returned node tree.
                            abs_path_by_uuid = self._build_abs_path_map_for_preview(preview_nodes)
                            preview_tree = self._annotate_preview_ids_and_build_tree(
                                preview_nodes, "WG", abs_path_by_uuid=abs_path_by_uuid,
                                headings_only=headings_only,
                                render_policy=_ho_policy,
                            )
                    except Exception:
                        pass

                    if preview_tree is not None or preview_markdown is not None:
                        old = response
                        response = {
                            "success": old.get("success"),
                            "_source": old.get("_source"),
                            "node_count": old.get("node_count"),
                            "depth": old.get("depth"),
                            "preview_tree": preview_tree,
                            "preview_markdown": preview_markdown,
                            "root": old.get("root"),
                            "children": old.get("children"),
                        }

                    _log_glimpse_to_file("glimpse", node_id, response)

                    # Write output file if requested. Disk-write format follows
                    # as_markdown directly:
                    # - as_markdown=False: structured JSON export (WebSocket+API
                    #   merge with full NEXUS semantics) + companion Markdown
                    #   view written alongside, via _write_glimpse_as_terrain.
                    # - as_markdown=True: single compact Markdown file written
                    #   directly to output_file (the same preview-markdown form
                    #   returned in memory).
                    if output_file is not None:
                        if as_markdown:
                            preview_md = response.get("preview_markdown")
                            if not isinstance(preview_md, str):
                                root_obj = response.get("root") or {}
                                children = response.get("children") or []
                                if isinstance(root_obj, dict):
                                    root_obj.setdefault("children", children)
                                    preview_nodes = [root_obj]
                                else:
                                    preview_nodes = children
                                # Same root-regime seed as the in-memory path
                                # above (shared helper), so the on-disk .md is
                                # byte-identical to the returned preview when
                                # this fallback re-render fires.
                                _of_root_seed = False
                                try:
                                    if (
                                        len(preview_nodes) == 1
                                        and isinstance(preview_nodes[0], dict)
                                    ):
                                        _of_uuid = str(
                                            preview_nodes[0].get("id")
                                            or preview_nodes[0].get("uuid")
                                            or ""
                                        )
                                        if _of_uuid:
                                            _of_root_seed = (
                                                self._root_in_non_md_file_from_cache(
                                                    _of_uuid,
                                                    self._modal_cache_nodes_by_id(),
                                                )
                                            )
                                except Exception:
                                    _of_root_seed = False
                                # Same optional reorder as the in-memory path,
                                # so the on-disk .md matches the returned
                                # preview byte-for-byte when this fallback fires.
                                _of_sorted_nodes = preview_nodes
                                _of_since_cache = self._modal_cache_nodes_by_id()
                                if _sort_by in ("created", "modified"):
                                    _of_reordered = self._reorder_tree_by_timestamp(
                                        preview_nodes,
                                        sort_by=_sort_by,
                                        direction=_sort_dir,
                                        cache_by_id=_of_since_cache,
                                    )
                                    if _of_reordered:
                                        _of_sorted_nodes = _of_reordered
                                # `since` filter on the output_file fallback
                                # re-render (SAME shared orchestrator as the
                                # in-memory path above), so the on-disk .md
                                # matches the returned preview byte-for-byte --
                                # window OR item-count alike.
                                if since is not None:
                                    _of_pruned2, _of_sa2, _of_err2 = _since_apply_to_forest(
                                        _of_sorted_nodes,
                                        since_spec=since,
                                        sort_by=_sort_by,
                                        direction=_sort_dir,
                                        cache_by_id=_of_since_cache,
                                        # [ap:TVIIBN] 4d(a): the same basis the
                                        # in-memory path used (byte parity).
                                        recent_by=recent_by,
                                    )
                                    if not _of_err2:
                                        _of_sorted_nodes = (
                                            _of_pruned2 if _of_pruned2 is not None else []
                                        )
                                from ..node_child_counts import build_direct_child_counts

                                # UNIT C: the fallback re-render routes through
                                # the materializer EXACTLY like the in-memory
                                # compose above, so the on-disk .md keeps
                                # matching the returned preview byte-for-byte --
                                # chronological ancestor-note suppression
                                # included (the same _chronological_gl flag).
                                _mrd_of = self.materialize_from_document_forest(
                                    _of_sorted_nodes,
                                    direct_child_counts=(
                                        build_direct_child_counts(_of_since_cache)
                                        if headings_only else None
                                    ),
                                    # [ap:UH0UOU]: the on-disk .md keeps matching
                                    # the returned preview byte-for-byte (the same
                                    # four-field headings facts the in-memory path
                                    # carries).
                                    source_metrics=(
                                        build_render_source_metrics(
                                            _of_since_cache,
                                            [
                                                str(n.get("id") or n.get("uuid") or "")
                                                for n in _of_sorted_nodes
                                                if isinstance(n, dict)
                                            ],
                                        )
                                        if headings_only and _of_since_cache
                                        else None
                                    ),
                                    deprecated_ids=None,
                                    chronological=_chronological_gl,
                                )
                                preview_md = self._build_markdown_preview_from_tree(
                                    _mrd_of.render_forest,
                                    suppress_metadata=suppress_metadata,
                                    root_in_non_md_file=_of_root_seed,
                                    headings_only=headings_only,
                                    render_policy=_mrd_of.policy_by_occurrence,
                                )

                            # S04 Remediation Chain 5 (work-order item 4):
                            # build the final string ONCE (including the
                            # conditional trailing-newline append), write those
                            # EXACT bytes (newline="" suppresses Windows CRLF
                            # translation), and report the actual artifact size
                            # — bytes_written == len(Path(output_file).read_bytes()).
                            _md_final = preview_md
                            if preview_md and not preview_md.endswith("\n"):
                                _md_final = preview_md + "\n"
                            from ..tool_path_resolution import (
                                _write_resolved_text_file,
                            )

                            _gl_bytes = _write_resolved_text_file(
                                _gl_path_res.resolved, _md_final
                            )
                            return {
                                "success": True,
                                "_source": response.get("_source"),
                                "node_count": response.get("node_count"),
                                "depth": response.get("depth"),
                                # P3 argument echo: the REQUESTED string,
                                # byte-identical; RESOLVED rides path_record.
                                "output_file": output_file,
                                "bytes_written": _gl_bytes,
                                "path_record": _gl_path_res.as_dict(),
                            }

                        return await self._write_glimpse_as_terrain(
                            node_id, response, output_file, _gl_path_res
                        )

                    return response
                else:
                    # Surface explicit extension-side GLIMPSE errors (for
                    # example: Workflowy view is not scrolled to bottom, so a
                    # DOM-based extraction would be silently truncated). Do not
                    # collapse these into the generic "invalid response" error;
                    # the user needs the actionable message.
                    if isinstance(response, dict) and response.get("success") is False:
                        err = response.get("error") or response.get("message") or "WebSocket GLIMPSE failed"
                        code = response.get("code")
                        # Broker multi-tab errors carry available_endpoints so
                        # the agent can see which aliases/ids it may target.
                        endpoints = response.get("available_endpoints")
                        if endpoints:
                            try:
                                listing = "; ".join(
                                    f"alias={e.get('alias')!r} id={e.get('endpoint_id')!r}"
                                    + (f" title={e.get('title')!r}" if e.get("title") else "")
                                    for e in endpoints
                                    if isinstance(e, dict)
                                )
                            except Exception:
                                listing = ""
                            if listing:
                                err = f"{err} Available tabs: {listing}"
                        if code:
                            raise NetworkError(f"{err} [{code}]")
                        raise NetworkError(str(err))
                    raise NetworkError("WebSocket invalid response")

            except asyncio.TimeoutError:
                # Before reporting a generic timeout, consult the server-side
                # close-reason sidechannel. The websocket_handler records
                # distinctive close causes (currently: PayloadTooBig) the
                # moment they happen, well before our 30s wait expires. If
                # the response never arrived because the server closed the
                # connection on an oversized inbound frame, surface that as
                # an actionable error instead of an opaque timeout.
                try:
                    from workflowy_mcp.server import get_and_clear_ws_close_reason
                    close_reason = get_and_clear_ws_close_reason(
                        since_monotonic=request_sent_monotonic
                    )
                except Exception:
                    close_reason = None

                if close_reason and close_reason.get("code") == "payload_too_big":
                    max_size = close_reason.get("max_size_bytes", "?")
                    raise NetworkError(
                        f"WebSocket closed by server: GLIMPSE response payload exceeded "
                        f"max_size ({max_size} bytes). Raise WORKFLOWY_WS_MAX_SIZE_BYTES "
                        f"env var on the server and restart the MCP host if you need to "
                        f"send larger GLIMPSEs. Server detail: {close_reason.get('detail', '')}"
                    )

                raise NetworkError(f"WebSocket timeout ({ws_timeout_s:.1f}s)")
            except NetworkError:
                # Preserve explicit/actionable GLIMPSE errors raised above
                # (e.g., workflowy_view_not_scrolled_to_bottom) rather than
                # wrapping them as a generic "WebSocket error".
                raise
            except Exception as e:
                raise NetworkError(f"WebSocket error: {e}") from e

        raise NetworkError("WebSocket unavailable - use workflowy_scry")

    # @beacon[
    #   id=wslive@raise-if-unknown-endpoint,
    #   slice_labels=nexus--broker,
    #   kind=ast,
    #   comment=STEP 3 (WSLIVE) helper: inspect a correlated Direction-A reply and, if it carries the unified endpoint-liveness ghost code 'unknown_endpoint' (emitted by the broker on a targeted resolve-miss / dead forward, or by the SW on a targeted-frame map-miss/purge -- AMENDMENT A), raise a distinct actionable NetworkError naming the ghost + the remedy (the tab was asked to re-register; retry). No auto-retry here (REV3): the broker's detection-site re-register broadcast is the heal and the next identical call is the retry. A non-ghost reply passes through untouched.,
    # ]
    def _raise_if_unknown_endpoint(
        self, reply: dict[str, Any] | None, action: str
    ) -> None:
        """Raise a loud, actionable NetworkError on an ``unknown_endpoint`` reply.

        The endpoint-liveness ghost path (STEP 1 / AMENDMENT A) replies with a
        correlated ``{success: False, code: 'unknown_endpoint', ...}`` frame
        instead of black-holing into a timeout. That frame resolves this
        request's Future normally (so we never time out), but it is NOT a
        successful result -- returning it would let callers misread a ghost as
        data. Detect it here and raise ``NetworkError`` with the ghost's own
        actionable message (falling back to a clear default), so EVERY
        Direction-A caller (GLIMPSE/extract_dom, get_extension_settings,
        get_current_modal_render_spec, the apply/push reads, ...) fails loud
        and identically. Any other reply -- including ordinary routing/config
        errors like ``ambiguous_browser_target`` / ``no_browser_connected``,
        which are NOT liveness ghosts -- passes through untouched for the
        caller to handle as before.
        """
        if not isinstance(reply, dict):
            return
        if str(reply.get("code") or "") != "unknown_endpoint":
            return
        remedy = reply.get("error") or (
            "The target Workflowy tab's endpoint is not registered with the "
            "GLIMPSE broker (it was likely dropped during a service-worker "
            "reconnect). It has been asked to re-register -- retry."
        )
        raise NetworkError(f"unknown_endpoint awaiting '{action}' reply: {remedy}")

    # @beacon[
    #   id=note-sessions@_ws_request_response,
    #   slice_labels=live-dom,nexus--broker,
    #   kind=ast,
    #   comment=Generic MCP-initiated WS request/response over the broker: stamps a unique request_id, sends the frame (optionally target_tab OR target_endpoint_id), and consumes ONLY the matching reply off the shared queue (dropping foreign frames). Extracted from workflowy_glimpse so every Direction-A call (GLIMPSE, get_extension_settings, ...) shares one correlation impl. STEP 3 (WSLIVE): a correlated reply carrying code:'unknown_endpoint' is raised as a distinct actionable NetworkError via _raise_if_unknown_endpoint (never returned as data). WSLIVE2 (caller-intent routing): a caller holding a REAL endpoint_id passes target_endpoint_id (NOT laundered through target_tab), so the broker routes via resolve_target_endpoint and a miss is the unknown_browser_endpoint liveness ghost (heal + re-register) rather than an unknown_target_tab routing error; target_endpoint_id wins over target_tab if both are passed.,
    # ]
    async def _ws_request_response(
        self,
        action: str,
        *,
        ws_connection,
        ws_queue,
        payload: dict[str, Any] | None = None,
        target_tab: str | None = None,
        target_endpoint_id: str | None = None,
        tab_optional: bool = False,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        """Send an MCP-initiated WebSocket request and await the correlated reply.

        This is the generic Direction-A primitive that backs GLIMPSE
        (``extract_dom``) and ``get_extension_settings``. It implements the
        same request_id correlation contract documented on ``workflowy_glimpse``:
        a unique ``request_id`` is stamped on the outbound frame, the extension
        echoes it on its reply, and we consume from the shared receive queue
        ONLY the frame whose ``request_id`` matches ours -- logging and dropping
        any foreign/stale frame. This makes mis-delivery structurally
        impossible even when multiple MCP servers briefly share one browser
        peer (see the broker docstring: correlation is transport-level and
        generic, so every present and future WebSocket action inherits it).

        The ``request_id`` is fully internal -- it never appears in any public
        tool signature and the agent never sees it; it exists only for the
        duration of this round-trip.

        ``target_tab`` (optional) names which Workflowy tab to target when more
        than one is connected to the broker (alias-first, then endpoint_id);
        omit it for the single-tab case (broker auto-selects).

        ``target_endpoint_id`` (optional, INTERNAL — never on a public tool
        surface) is the CALLER-INTENT routing path (WSLIVE2): a caller that
        already HOLDS a real endpoint_id — e.g. a server handler doing a nested
        Direction-A read back to the ORIGINATING tab — passes it here instead
        of laundering it through ``target_tab``. The broker then routes via
        ``resolve_target_endpoint``, so a miss is the
        ``unknown_browser_endpoint`` liveness ghost (normalized to the unified
        ``unknown_endpoint`` + an on-demand re-register broadcast), NOT the
        ``unknown_target_tab`` routing error a laundered ``target_tab`` would
        yield. Contract: pass EITHER ``target_tab`` (a human/agent token) OR
        ``target_endpoint_id`` (a real endpoint in hand), never both; if both
        arrive, ``target_endpoint_id`` wins and ``target_tab`` is omitted (a
        warning is logged).

        ``tab_optional`` (optional, INTERNAL — never on a public tool surface)
        marks this as a TAB-AGNOSTIC request: one that reads SHARED cross-tab
        config and therefore does not care WHICH tab answers (every connected
        tab returns identical data). When True it stamps ``tab_optional`` on
        the broker frame so that, under multi-tab with no target/star, the
        broker picks a tab DETERMINISTICALLY instead of returning the
        actionable 'ambiguous_browser_target' error. The zero-tab case still
        fails loudly. Leave it False for tab-SPECIFIC requests (GLIMPSE).

        Returns the matched reply dict. Raises NetworkError on timeout / no
        live peer, so callers fail loudly rather than guessing.
        """
        import asyncio
        import json as json_module
        import time as _time_module
        import uuid as _uuid_module

        if not (ws_connection and ws_queue):
            raise NetworkError("WebSocket unavailable - no live browser peer")

        request_id = _uuid_module.uuid4().hex
        request: dict[str, Any] = {"action": action, "request_id": request_id}
        if payload:
            for k, v in payload.items():
                if k not in ("action", "request_id"):
                    request[k] = v
        # WSLIVE2 caller-intent routing: prefer an explicit target_endpoint_id
        # (a real endpoint the caller holds) over target_tab, and NEVER stamp
        # both. A frame carrying target_endpoint_id (and no target_tab) is
        # routed by the broker via resolve_target_endpoint, so a stale endpoint
        # becomes the unknown_browser_endpoint ghost (heal + re-register)
        # rather than an unknown_target_tab routing miss.
        if target_endpoint_id:
            request["target_endpoint_id"] = str(target_endpoint_id)
            if target_tab:
                _ClientLogger().info(
                    "\u26a0\ufe0f _ws_request_response got BOTH target_endpoint_id "
                    f"and target_tab for '{action}'; preferring "
                    f"target_endpoint_id ({target_endpoint_id!r}) and omitting "
                    f"target_tab ({target_tab!r})."
                )
        elif target_tab:
            request["target_tab"] = str(target_tab)
        if tab_optional:
            request["tab_optional"] = True

        # Preferred path: local request_id demux. The broker has already routed
        # correlated replies to THIS MCP server process; the demux on
        # ``ws_queue`` routes the reply to the exact coroutine INSIDE the process
        # by resolving request_id->Future. This replaces the old destructive
        # shared-FIFO loop where concurrent waiters could consume and DROP each
        # other's frames (the push-to-modal -> render_slice_modal -> nested
        # get_slice_group_config timeout). Register BEFORE sending so a very
        # fast reply cannot race the waiter registration.
        if (
            hasattr(ws_queue, "register_correlated_waiter")
            and hasattr(ws_queue, "wait_for_correlated")
        ):
            registered = False
            try:
                ws_queue.register_correlated_waiter(request_id)
                registered = True
                await ws_connection.send(json_module.dumps(request))
                try:
                    _reply = await ws_queue.wait_for_correlated(request_id, timeout_s)
                    # STEP 3 (WSLIVE): recognize the unified endpoint-liveness
                    # ghost reply and fail LOUD + actionable rather than
                    # returning a success-shaped dict that callers would
                    # misread. The Future already resolved (no timeout) --
                    # this is the WHOLE MCP-side behavior (REV3: no retry;
                    # the broker's detection-site re-register broadcast is the
                    # heal, and the agent / next identical call is the retry).
                    self._raise_if_unknown_endpoint(_reply, action)
                    return _reply
                except asyncio.TimeoutError as e:
                    raise NetworkError(
                        f"WebSocket timeout ({timeout_s:.1f}s) awaiting "
                        f"'{action}' reply"
                    ) from e
            finally:
                if registered and hasattr(ws_queue, "unregister_correlated_waiter"):
                    try:
                        ws_queue.unregister_correlated_waiter(request_id)
                    except Exception:
                        pass

        await ws_connection.send(json_module.dumps(request))

        # Fallback path for any legacy raw asyncio.Queue. Kept to avoid a hard
        # dependency on the demux object, but note this loop is NOT safe for
        # concurrent/nested _ws_request_response calls because each waiter
        # destructively consumes foreign frames. In normal production,
        # websocket_handler installs _WsRequestIdDemux and this branch is not
        # used.
        deadline = _time_module.monotonic() + float(timeout_s)
        while True:
            remaining = deadline - _time_module.monotonic()
            if remaining <= 0:
                raise NetworkError(
                    f"WebSocket timeout ({timeout_s:.1f}s) awaiting '{action}' reply"
                )
            candidate = await asyncio.wait_for(ws_queue.get(), timeout=remaining)
            candidate_rid = (
                candidate.get("request_id") if isinstance(candidate, dict) else None
            )
            if candidate_rid == request_id:
                # STEP 3 (WSLIVE): same ghost check on the legacy fallback path.
                self._raise_if_unknown_endpoint(candidate, action)
                return candidate if isinstance(candidate, dict) else {"raw": candidate}
            _ClientLogger().info(
                f"\u26a0\ufe0f Dropping uncorrelated '{action}' frame "
                f"(request_id={candidate_rid!r}, expected={request_id!r})"
            )

    # @beacon[
    #   id=note-sessions@get_extension_settings,
    #   slice_labels=nexus--config,
    #   kind=ast,
    #   comment=MCP-initiated Direction-A WS call: ask the target Workflowy tab for its LIVE extension settings (note-session tags, global tags, default note-sessions parent UUID). Fails loudly if no tab. The second-ever MCP->browser request after GLIMPSE.,
    # ]
    async def get_extension_settings(
        self,
        *,
        ws_connection,
        ws_queue,
        target_tab: str | None = None,
        tab_optional: bool = False,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        """Fetch the LIVE extension settings from the target Workflowy tab.

        The note-session configuration (note-session tag list, global tags,
        and default note-sessions parent UUID) lives in the browser's
        ``chrome.storage.sync`` and is mirrored in each tab's in-memory
        ``extensionSettings`` (kept fresh by the service-worker broadcast on
        every change). The MCP server has no access to that store, so the only
        correct way to read the live config is to ask the tab -- which is what
        this Direction-A request does.

        Returns the reply dict as sent by the page client, expected to carry at
        least ``note_session_tags`` (list[str]), ``global_tags`` (list[str]),
        and ``default_note_sessions_parent`` (str | None). Raises NetworkError
        (via ``_ws_request_response``) when no tab is reachable, so callers fail
        loudly instead of guessing.
        """
        reply = await self._ws_request_response(
            "get_extension_settings",
            ws_connection=ws_connection,
            ws_queue=ws_queue,
            target_tab=target_tab,
            tab_optional=tab_optional,
            timeout_s=timeout_s,
        )
        if isinstance(reply, dict) and reply.get("success") is False:
            err = reply.get("error") or reply.get("message") or "get_extension_settings failed"
            raise NetworkError(str(err))
        return reply if isinstance(reply, dict) else {}

    # @beacon[
    #   id=note-sessions@_collect_descendant_tags,
    #   slice_labels=nexus--tags,ra-workflowy-cache,
    #   kind=ast,
    #   comment=Gather ALL trailing #tags found by walking a session node's descendants, using the canonical emoji-aware split_name_and_tags parser (NEVER reads the note field). Returns a de-duped, first-seen-ordered list including the note-session tag(s) themselves.,
    # ]
    def _collect_descendant_tags(
        self,
        session_id: str,
        children_by_parent: dict[str, list[dict[str, Any]]],
    ) -> list[str]:
        """Return all distinct trailing #tags under a session node's subtree.

        Uses the canonical ``split_name_and_tags`` trailing-tag parser (the
        same emoji-aware, right-anchored, underline-markup-stripping parser the
        beacon/tag tools use) on every descendant's NAME. The note field is
        never consulted. Tags are returned de-duplicated, in first-seen DFS
        order, and INCLUDE the configured note-session tag(s) themselves (the
        tool does no filtering -- the skill decides selection).
        """
        from nexus_map_codebase import split_name_and_tags  # type: ignore[import-not-found]

        seen: set[str] = set()
        ordered: list[str] = []
        # Iterative pre-order walk honoring each level's priority so first-seen
        # tag order tracks Workflowy visual order loosely (order within a level
        # is not critical for a de-duped set, but stable presentation is nice).
        work: list[dict[str, Any]] = sorted(
            children_by_parent.get(session_id, []),
            key=lambda n: n.get("priority") if isinstance(n.get("priority"), (int, float)) else 0,
        )
        while work:
            node = work.pop(0)
            nid = node.get("id")
            raw_name = node.get("name") or node.get("nm") or ""
            try:
                _base, tags = split_name_and_tags(str(raw_name))
            except Exception:  # noqa: BLE001
                tags = []
            for t in tags:
                if t not in seen:
                    seen.add(t)
                    ordered.append(t)
            kids = sorted(
                children_by_parent.get(nid, []),
                key=lambda n: n.get("priority") if isinstance(n.get("priority"), (int, float)) else 0,
            )
            # Pre-order: process this node's children next, before later siblings.
            for offset, child in enumerate(kids):
                work.insert(offset, child)
        return ordered

    # @beacon[
    #   id=note-sessions@_build_path_lines_from_cache,
    #   slice_labels=nexus-path-resolution-logic,ra-workflowy-cache,
    #   kind=ast,
    #   comment=Pure root->node Show-Path renderer reusing the same cache parent-chain walk as _resolve_uuid_path_and_respond (server), returning a list of name lines (HTML-unescaped) instead of sending a WS frame. Shared by list_note_sessions output.,
    # ]
    def _build_path_lines_from_cache(
        self,
        target_id: str,
        nodes_by_id: dict[str, dict[str, Any]],
    ) -> list[str]:
        """Build the root->node ancestor-name path for a node from the cache.

        Mirrors the parent-chain walk in the server's
        ``_resolve_uuid_path_and_respond`` (HTML-unescaping each name), but is a
        PURE helper that returns the ordered list of node names from root down
        to ``target_id`` (inclusive). Returns an empty list if the node is
        absent from the cache.
        """
        import html

        path: list[str] = []
        visited: set[str] = set()
        current: str | None = target_id
        hops = 0
        while current and current not in visited and hops < 512:
            visited.add(current)
            node = nodes_by_id.get(current)
            if not node:
                break
            raw_name = node.get("nm") or node.get("name") or "Untitled"
            path.append(html.unescape(str(raw_name)))
            current = node.get("parent_id") or node.get("parentId")
            hops += 1
        path.reverse()
        return path

    # @beacon[
    #   id=note-sessions@list_note_sessions,
    #   slice_labels=ra-workflowy-cache,nexus--tags,nexus-path-resolution-logic,nexus--anchors,
    #   kind=ast,
    #   comment=Return anchors in Workflowy VISUAL order via a nested-priority DFS of the cache. Default/public mode enumerates GLOBAL anchors only (local anchors are recognized but hidden); private widget flags can include local anchors and add an anchor-only tree + raw-text inventory. Anchor-hood + attributes (local/favorite) are decided by the ONE shared classify_anchor_tags matcher over the FULL family vocabulary (local/favorite/deprecated word lists; --deprecated never confers Dock identity), so listing and boundary can never drift. favorites_only=True switches membership to the ⭐ shortlist: every favorite (global OR local, regardless of show_local), PLUS -- with show_local -- locals reachable from a favorite through an UNBROKEN chain of local Docks (an intervening non-favorite GLOBAL Dock cuts the chain and is connective; non-local non-favorite descendants of a favorite are hidden). Zero favorites in the vault -> favorites_fallback: the full list, flagged, with a composed favorite_tag_hint + favorites_notice. Rows/tree nodes carry is_favorite; the result echoes favorite_count / total_dock_count / shown counts. This is anchor inventory, NOT a Stage-1/Stage-2 render.,
    # ]
    async def list_note_sessions(
        self,
        note_session_tags: list[str],
        global_tags: list[str] | None = None,
        local_postfixes: list[str] | None = None,
        *,
        favorite_postfixes: list[str] | None = None,
        deprecated_postfixes: list[str] | None = None,
        favorites_only: bool = False,
        include_local: bool = False,
        tree_view: bool = False,
        show_local_anchors: bool = False,
        include_raw_text: bool = False,
    ) -> dict[str, Any]:
        """Enumerate active anchors from the /nodes-export cache.

        A node is an ANCHOR iff its NAME's trailing tag region carries ANY
        configured base anchor tag (``note_session_tags``, Boolean OR) EITHER
        in the global form (``base``) OR the LOCAL form
        (``base<SEP><local-postfix>``). ``note_session_tags`` and
        ``local_postfixes`` are the LIVE lists supplied by the caller (resolved
        from the target tab); this method reads no extension config itself.

        ⭐ LOCAL ANCHORS ARE EXCLUDED FROM THIS LISTING. A local anchor is a
        fully-real anchor (it nests and still bounds a ``descendants`` GLIMPSE
        via :func:`build_anchor_boundary_predicate`), but it is intentionally
        HIDDEN from this top-level enumeration -- that is the whole purpose of
        the local postfix. Anchor-hood + locality are both decided by the ONE
        shared :func:`classify_anchor_tags` matcher (the SAME primitive the
        boundary predicate uses), so 'what is an anchor' and 'is it local'
        can never drift between the enumeration and the recursion boundary.
        ``local_postfixes`` defaults to ``[DEFAULT_LOCAL_ANCHOR_POSTFIX]``
        (``['local']``) when None so an older caller/tab still behaves sanely;
        ``favorite_postfixes`` / ``deprecated_postfixes`` default to their own
        shipped word lists the same way.

        ⭐ FAVORITES (``favorites_only=True``) switch membership to the
        shortlist: EVERY favorite Dock is included -- global OR local,
        regardless of ``show_local_anchors`` (a starred local Dock was starred
        deliberately). With ``show_local_anchors``, a NON-favorite local Dock
        is also included iff it is reachable from a favorite through an
        UNBROKEN chain of LOCAL Docks (nearest-Dock-ancestor walk): an
        intervening non-favorite GLOBAL Dock cuts the chain. Non-included
        Docks are CONNECTIVE (the existing ``_tree_visit`` attaches included
        descendants to the nearest included ancestor); non-local non-favorite
        descendants of a favorite are never included (rule (d)). There is NO
        auto-expansion of descendant Docks because an ancestor is starred.
        ZERO favorites in the vault triggers the FALLBACK: membership is
        computed exactly as with ``favorites_only=False`` and the result is
        flagged (``favorites_fallback=True`` + ``favorites_notice`` naming the
        composed ``favorite_tag_hint``).

        Anchors are returned in Workflowy VISUAL order, reconstructed by a
        DFS of the full tree that honors each child-list's ``priority`` field
        (the only source of truth for sibling order; the export's flat node
        order is arbitrary). Anchors whose ancestor priority is missing from
        the cache are appended last (flagged) rather than crashing.

        Each anchor block carries: ``path`` (root->node name list), ``name``
        (anchor node name WITH trailing tags stripped), ``description``
        (the note field, Cartographer-metadata-stripped), and ``tags`` (ALL
        distinct descendant trailing #tags, including the anchor tag(s)).
        The configured ``global_tags`` are returned alongside. NO other
        selection filtering is performed here -- that policy lives in the skill.
        """
        import html
        from nexus_map_codebase import split_name_and_tags  # type: ignore[import-not-found]
        from ..f8_slice_policy import (  # local import (module-load-cycle safety)
            DEFAULT_LOCAL_ANCHOR_POSTFIX,
            DEFAULT_FAVORITE_ANCHOR_POSTFIX,
            DEFAULT_DEPRECATED_ANCHOR_POSTFIX,
            classify_anchor_tags,
        )

        # Public Anchor-family vocabulary uses ``include_local``.  Keep the
        # older private/widget ``show_local_anchors`` switch as a compatibility
        # input; either one includes local Docks and adds the per-row flag.
        show_local_anchors = bool(show_local_anchors or include_local)

        # Base anchor tags ('#'-less is fine; classify_anchor_tags strips '#').
        base_anchor_tags = [t for t in (note_session_tags or []) if t]
        if not base_anchor_tags:
            raise NetworkError(
                "No anchor tags configured/supplied; cannot identify anchors."
            )
        _local_postfixes = (
            list(local_postfixes) if local_postfixes else [DEFAULT_LOCAL_ANCHOR_POSTFIX]
        )
        _favorite_postfixes = (
            list(favorite_postfixes)
            if favorite_postfixes
            else [DEFAULT_FAVORITE_ANCHOR_POSTFIX]
        )
        _deprecated_postfixes = (
            list(deprecated_postfixes)
            if deprecated_postfixes
            else [DEFAULT_DEPRECATED_ANCHOR_POSTFIX]
        )
        # Kept only for the response echo (the '#'-normalized configured set).
        session_tagset = {
            (t if t.startswith("#") else f"#{t}") for t in base_anchor_tags
        }

        export_data = await self.export_nodes(node_id=None, use_cache=True)
        all_nodes = export_data.get("nodes", []) or []
        nodes_by_id: dict[str, dict[str, Any]] = {
            n.get("id"): n for n in all_nodes if n.get("id")
        }

        # Build child-lists per parent for the nested-priority DFS.
        children_by_parent: dict[str, list[dict[str, Any]]] = {}
        for n in all_nodes:
            pid = n.get("parent_id") or n.get("parentId")
            children_by_parent.setdefault(pid, []).append(n)

        def _prio(node: dict[str, Any]) -> tuple[int, float]:
            p = node.get("priority")
            if isinstance(p, (int, float)):
                return (0, float(p))
            # Missing priority sorts last within its level, and flags the
            # session (handled by the fallback bucket below).
            return (1, 0.0)

        # Identify anchor nodes via the ONE shared classify_anchor_tags matcher
        # (the SAME primitive build_anchor_boundary_predicate uses, so the
        # enumeration and the descendants-GLIMPSE boundary can never disagree
        # on what an anchor is). A node is enumerated here iff it is an anchor
        # (global OR local form) AND is NOT local -- LOCAL anchors are
        # deliberately hidden from this top-level listing (they still nest and
        # still bound a descendants GLIMPSE; that is the whole point of the
        # local postfix). We track the two sets separately so the local set is
        # available for diagnostics/echo without leaking into the visible list.
        session_ids: set[str] = set()
        local_anchor_ids: set[str] = set()
        anchor_is_local: dict[str, bool] = {}
        anchor_is_favorite: dict[str, bool] = {}
        for n in all_nodes:
            raw_name = n.get("name") or n.get("nm") or ""
            try:
                _base, tags = split_name_and_tags(str(raw_name))
            except Exception:  # noqa: BLE001
                tags = []
            verdict = classify_anchor_tags(
                tags, base_anchor_tags,
                local_postfixes=_local_postfixes,
                favorite_postfixes=_favorite_postfixes,
                deprecated_postfixes=_deprecated_postfixes,
            )
            if not verdict["is_anchor"]:
                continue
            nid = n.get("id")
            if not nid:
                continue
            if verdict["is_local"]:
                local_anchor_ids.add(nid)
                anchor_is_local[nid] = True
            else:
                session_ids.add(nid)
                anchor_is_local[nid] = False
            # Per-Dock favorite fact, computed in the SAME classification loop
            # (zero extra reads). A --deprecated-only node never reaches here
            # (is_anchor False) and is counted nowhere.
            anchor_is_favorite[nid] = bool(verdict["is_favorite"])

        # ---- Favorites facts (§6.4.1) -------------------------------------
        dock_ids = session_ids | local_anchor_ids
        favorite_ids = {d for d in dock_ids if anchor_is_favorite.get(d)}
        favorite_count = len(favorite_ids)

        # ---- Fallback (§6.4.2): zero favorites -> the full list, flagged ---
        favorites_fallback = bool(favorites_only) and favorite_count == 0
        effective_favorites_only = bool(favorites_only) and not favorites_fallback

        # Determine which anchors are included in the listing.
        if not effective_favorites_only:
            # Byte-for-byte today's rule.
            included_ids = set(session_ids)
            if show_local_anchors:
                included_ids |= local_anchor_ids
        else:
            # (§6.4.3) 1: EVERY starred Dock -- global or local, regardless of
            # show_local_anchors (a starred local was starred deliberately).
            included_ids = set(favorite_ids)
            if show_local_anchors:
                # 2: locals show through an UNBROKEN CHAIN OF LOCAL DOCKS from
                # a favorite; an intervening non-favorite GLOBAL Dock cuts the
                # chain. Nearest-Dock-ancestor walk, memoised per node,
                # cycle-guarded and hop-capped (512, like
                # _classify_node_map_state).
                _nearest_memo: dict[str, str | None] = {}

                def _nearest_dock_ancestor(nid: str) -> str | None:
                    if nid in _nearest_memo:
                        return _nearest_memo[nid]
                    cur = nodes_by_id.get(nid, {}).get("parent_id") or (
                        nodes_by_id.get(nid, {}).get("parentId")
                    )
                    visited: set[str] = set()
                    hops = 0
                    found: str | None = None
                    while cur and cur not in visited and hops < 512:
                        visited.add(cur)
                        if cur in dock_ids:
                            found = cur
                            break
                        node = nodes_by_id.get(cur)
                        if not node:
                            break
                        cur = node.get("parent_id") or node.get("parentId")
                        hops += 1
                    _nearest_memo[nid] = found
                    return found

                for local_id in local_anchor_ids - favorite_ids:
                    cur = _nearest_dock_ancestor(local_id)
                    seen_chain: set[str] = set()
                    chain_hops = 0
                    while cur is not None and cur not in seen_chain and chain_hops < 512:
                        seen_chain.add(cur)
                        if cur in favorite_ids:
                            # Reached a favorite through local Docks only.
                            included_ids.add(local_id)
                            break
                        if cur in session_ids:
                            # A GLOBAL non-favorite Dock cuts the chain (it
                            # stays connective; starred things beneath it
                            # still surface via step 1).
                            break
                        # A LOCAL non-favorite Dock: keep walking up.
                        cur = _nearest_dock_ancestor(cur)
                        chain_hops += 1
            # 3 (rule (d)): non-local non-favorite descendants of a favorite
            # are NOT included -- they fall out of step 1 and are never
            # candidates in step 2. They are connective. NO auto-expansion of
            # descendant Docks because an ancestor is starred.

        # Roots of the export (parent not present in cache) -> DFS entry points.
        roots = [
            n for n in all_nodes
            if (n.get("parent_id") or n.get("parentId")) not in nodes_by_id
        ]
        roots.sort(key=_prio)

        ordered_included_ids: list[str] = []
        emitted: set[str] = set()
        # Iterative nested-priority pre-order DFS; emit included anchors in
        # encounter order == Workflowy top-to-bottom visual order.
        stack: list[dict[str, Any]] = list(reversed(roots))
        guard = 0
        max_guard = len(all_nodes) + 16
        while stack and guard <= max_guard + len(all_nodes):
            guard += 1
            node = stack.pop()
            nid = node.get("id")
            if nid in included_ids and nid not in emitted:
                emitted.add(nid)
                ordered_included_ids.append(nid)
            kids = sorted(children_by_parent.get(nid, []), key=_prio)
            # Push reversed so the lowest-priority child is processed first.
            for child in reversed(kids):
                stack.append(child)

        # Fallback: any included anchor not reached by the DFS (ancestor
        # missing from cache) is appended last, in a stable secondary order.
        unreachable = [sid for sid in included_ids if sid not in emitted]
        unreachable.sort()
        ordering_incomplete = bool(unreachable)
        ordered_included_ids.extend(unreachable)

        sessions: list[dict[str, Any]] = []
        for sid in ordered_included_ids:
            node = nodes_by_id.get(sid)
            if not node:
                continue
            raw_name = str(node.get("name") or node.get("nm") or "")
            try:
                base_name, _tags = split_name_and_tags(raw_name)
            except Exception:  # noqa: BLE001
                base_name = raw_name
            base_name = html.unescape(base_name)
            raw_note = str(node.get("note") or node.get("no") or "")
            try:
                description = self._strip_cartographer_metadata_from_note_for_preview(raw_note)
            except Exception:  # noqa: BLE001
                description = raw_note
            entry = {
                "id": sid,
                "name": base_name,
                "description": (description or "").strip(),
                "path": self._build_path_lines_from_cache(sid, nodes_by_id),
                "tags": self._collect_descendant_tags(sid, children_by_parent),
                "priority_missing": sid in set(unreachable),
            }
            # Preserve the public list_anchors shape by default. Locality is a
            # private/widget concern unless local anchors are explicitly shown.
            if show_local_anchors:
                entry["is_local"] = anchor_is_local.get(sid, False)
            # is_favorite is ALWAYS present (additive key, I11).
            entry["is_favorite"] = anchor_is_favorite.get(sid, False)
            sessions.append(entry)

        # ---- Echo facts (§6.4.4) -------------------------------------------
        _shown_local_count = len(included_ids & local_anchor_ids)
        _shown_global_count = len(included_ids) - _shown_local_count
        _base0 = str(base_anchor_tags[0] or "").strip()
        if _base0.startswith("#"):
            _base0 = _base0[1:].strip()
        favorite_tag_hint = f"#{_base0}--{_favorite_postfixes[0]}"
        favorites_notice = (
            f"no favorites configured — showing all Docks; tag a Dock "
            f"{favorite_tag_hint} to shortlist (tag.add, or dock.update favorite=true)"
            if favorites_fallback
            else None
        )

        result: dict[str, Any] = {
            "success": True,
            "session_count": len(sessions),
            "sessions": sessions,
            "global_tags": list(global_tags or []),
            "note_session_tags": sorted(session_tagset),
            "note_session_local_postfixes": list(_local_postfixes),
            # Count of LOCAL anchors recognized but HIDDEN from the list above
            # (diagnostic echo only -- never the visible sessions). Lets a
            # caller/agent see 'N local anchors were suppressed here' without
            # leaking them into the routed enumeration.
            "local_anchor_count": len(local_anchor_ids),
            "ordering_incomplete": ordering_incomplete,
            # ---- favorites echo (additive keys only, I11) ----
            # favorites_only echoes the EFFECTIVE value (False under the
            # zero-favorites fallback even when True was requested).
            "favorites_only": effective_favorites_only,
            "favorites_fallback": favorites_fallback,
            "favorite_count": favorite_count,
            "total_dock_count": len(dock_ids),
            "shown_count": len(included_ids),
            "shown_global_count": _shown_global_count,
            "shown_local_count": _shown_local_count,
            "favorite_tag_hint": favorite_tag_hint,
            "note_session_favorite_postfixes": list(_favorite_postfixes),
            "favorites_notice": favorites_notice,
        }

        # ── TREE VIEW ──────────────────────────────────────────────────────
        # Anchor inventory intentionally bypasses RenderProjectionSpec /
        # Stage-1/Stage-2. We are not rendering node content, note bodies,
        # sort/since windows, or slice membership; we are enumerating anchor
        # metadata from the cache. Forcing this through the render pipeline
        # would conflate inventory with document rendering and over-design the
        # feature. Ordering follows Workflowy priority / anchor hierarchy.
        if tree_view:
            from ..f8_slice_policy import compute_lca_from_cache

            # Compute LCA of all included anchors for the tree root.
            lca_root = None
            if included_ids:
                lca_root = compute_lca_from_cache(nodes_by_id, list(included_ids))

            # Base-name lookup for all included anchors.
            anchor_base_names: dict[str, str] = {}
            for sid in included_ids:
                node = nodes_by_id.get(sid)
                if node:
                    raw = str(node.get("name") or node.get("nm") or "")
                    try:
                        bn, _ = split_name_and_tags(raw)
                        anchor_base_names[sid] = html.unescape(bn)
                    except Exception:  # noqa: BLE001
                        anchor_base_names[sid] = html.unescape(raw)

            # [ap:YLHDIN] part 2: tree rows carry the SAME metadata-stripped
            # description text the structured rows carry (the compact
            # serializer shows its first line; legacy mode ignores it).
            anchor_descriptions: dict[str, str] = {
                str(entry.get("id")): str(entry.get("description") or "")
                for entry in sessions
                if isinstance(entry, dict) and entry.get("id")
            }

            root_name = ""
            if lca_root and lca_root in nodes_by_id:
                root_name = html.unescape(str(
                    nodes_by_id[lca_root].get("name")
                    or nodes_by_id[lca_root].get("nm")
                    or ""
                ))

            tree_children: list[dict[str, Any]] = []

            def _tree_visit(nid: str, parent_list: list[dict[str, Any]]) -> None:
                node = nodes_by_id.get(nid)
                if not node:
                    return
                if nid in included_ids:
                    tree_node: dict[str, Any] = {
                        "id": nid,
                        "name": anchor_base_names.get(nid, ""),
                        "is_local": anchor_is_local.get(nid, False),
                        "is_favorite": anchor_is_favorite.get(nid, False),
                        "description": anchor_descriptions.get(nid, ""),
                        "children": [],
                    }
                    parent_list.append(tree_node)
                    descend_parent = tree_node["children"]
                else:
                    # Non-anchor connective node: descend with same parent.
                    descend_parent = parent_list
                for ch in sorted(children_by_parent.get(nid, []), key=_prio):
                    cid = ch.get("id")
                    if cid:
                        _tree_visit(cid, descend_parent)

            if lca_root:
                if lca_root in included_ids:
                    _tree_visit(lca_root, tree_children)
                else:
                    for ch in sorted(children_by_parent.get(lca_root, []), key=_prio):
                        _tree_visit(ch.get("id"), tree_children)
            else:
                # No LCA (disjoint trees or uncached): attach all anchors flat.
                for sid in ordered_included_ids:
                    if sid in included_ids:
                        tree_children.append({
                            "id": sid,
                            "name": anchor_base_names.get(sid, ""),
                            "is_local": anchor_is_local.get(sid, False),
                            "is_favorite": anchor_is_favorite.get(sid, False),
                            "description": anchor_descriptions.get(sid, ""),
                            "children": [],
                        })

            result["anchor_tree"] = {
                "root_uuid": lca_root,
                "root_name": root_name,
                "children": tree_children,
            }

        # ── RAW TEXT ───────────────────────────────────────────────────────
        # The anchor-inventory sibling of Lightning Rod gather's raw-text
        # serializer: a domain object becomes one human-readable string. It is
        # not a Markdown/node-tree render.
        if include_raw_text:
            if tree_view and "anchor_tree" in result:
                result["anchor_tree_raw_text"] = _render_anchor_tree_raw_text(
                    result["anchor_tree"],
                    global_count=len(session_ids),
                    local_count=len(local_anchor_ids),
                    show_local=show_local_anchors,
                )
            else:
                # Flat raw text from sessions.
                lines: list[str] = []
                hdr = f"Anchors ({len(session_ids)} global"
                if show_local_anchors:
                    hdr += f"; {len(local_anchor_ids)} local shown"
                elif local_anchor_ids:
                    hdr += f"; {len(local_anchor_ids)} local hidden"
                hdr += ")"
                lines.append(hdr)
                lines.append("UUID                                  Anchor")
                lines.append("------------------------------------  ------")
                for s in sessions:
                    sid = str(s.get("id", ""))
                    sname = str(s.get("name", "")) or "(unnamed)"
                    local_tag = "  [local]" if s.get("is_local") else ""
                    lines.append(f"{sid.ljust(36)}  {sname}{local_tag}")
                    lines.append("")
                if not sessions:
                    lines.append("(none)")
                result["anchor_tree_raw_text"] = "\n".join(lines)

        return result

    # @beacon[
    #   id=note-sessions@create_note_session,
    #   slice_labels=ra-workflowy-cache,nexus--tags,nexus-path-resolution-logic,nexus--anchors,
    #   kind=ast,
    #   comment=Create one plain note-session node (name = description + trailing union of session tag(s) + extra_tags; note = detail) under parent_uuid via ETCH. No metadata block, no children. Attribute tags are ONE per attribute (family encoding): when local_postfix / favorite_postfix WORDS are given, _attribute_tags emits <SEP><word> variants as SEPARATE tags appended to EACH anchor/session tag only (NOT extra_tags) -- #wfy-ns--local and/or #wfy-ns--fav -- producing a LOCAL anchor (hidden from list_anchors, still a descendants boundary) and/or a FAVORITE anchor (the dock.list ⭐ shortlist); neither word -> the bare tag, byte-for-byte the prior behavior. Guards the PARENT via _classify_node_map_state: a FOLDER parent is REJECTED with an actionable message (map to a FILE first); FILE/INSIDE_FILE parents are allowed but carry a mapped_subtree_warning (F12+3 to persist); UNMAPPED (the normal case for a plain note-sessions parent) is allowed silently. Returns whatever ETCH returns.,
    # ]
    async def create_note_session(
        self,
        parent_uuid: str,
        description: str,
        detail: str,
        session_tags: list[str],
        extra_tags: list[str] | str | None = None,
        local_postfix: str | None = None,
        favorite_postfix: str | None = None,
    ) -> dict[str, Any]:
        """Create a single note-session node under ``parent_uuid``.

        The node NAME is ``description`` + a single space + the de-duplicated
        union of (session_tags + extra_tags), tags at the right end. The node
        NOTE is ``detail``. No Cartographer metadata block, no children -- a
        plain node. Etched under the parent; returns whatever ETCH returns.

        ``local_postfix`` / ``favorite_postfix`` (optional WORDS): each
        non-empty word produces its own attribute tag ``<SEP><word>`` (e.g.
        ``--local`` / ``--fav``) appended to EACH ANCHOR (``session_tags``)
        tag only -- NOT to ``extra_tags`` -- ONE tag per attribute, never
        stacked. A local anchor is a fully-real anchor (it nests and still
        bounds a ``descendants`` GLIMPSE) that is simply hidden from the
        top-level ``list_anchors`` enumeration; a favorite anchor joins the
        ``dock.list`` ⭐ shortlist. The caller (``dock.create``) resolves the
        FIRST configured word of each kind from live config and passes it
        here; None/empty -> no tag for that attribute (byte-for-byte the
        prior behavior when both are absent).

        Caller is responsible for resolving ``parent_uuid`` and ``session_tags``
        (from the live extension config) BEFORE calling, and for ensuring
        ``description`` does not contain the literal words "note session".
        """
        from ..f8_slice_policy import POSTFIX_SEP  # local import (load-cycle safety)

        def _norm(t: str) -> str:
            t = (t or "").strip()
            if not t:
                return ""
            return t if t.startswith("#") else f"#{t}"

        # Resolve the attribute postfix words once (trim, strip a leading '#',
        # drop empties). Applied to the ANCHOR tags only, below.
        _lp = (local_postfix or "").strip()
        if _lp.startswith("#"):
            _lp = _lp[1:].strip()
        _fp = (favorite_postfix or "").strip()
        if _fp.startswith("#"):
            _fp = _fp[1:].strip()

        def _attribute_tags(nt: str) -> list[str]:
            # nt is already '#'-normalized. ONE tag per attribute (§6.7):
            # the local variant and/or the favorite variant as SEPARATE tags,
            # or the bare tag when neither attribute is requested. The
            # idempotence guard (never double-postfix) is kept per word.
            out: list[str] = []
            if _lp:
                suffix = f"{POSTFIX_SEP}{_lp}"
                out.append(nt if nt.endswith(suffix) else f"{nt}{suffix}")
            if _fp:
                suffix = f"{POSTFIX_SEP}{_fp}"
                out.append(nt if nt.endswith(suffix) else f"{nt}{suffix}")
            if not out:
                out.append(nt)
            return out

        # Single-string coercion (Dan, 2026): mirror the create_anchor tool's
        # ingestion guard so a bare `extra_tags="foo"` is treated as one tag
        # even when this client method is called directly. Without this,
        # `list("foo")` char-iterates to ["f","o","o"] -- three garbage tags.
        # (session_tags is caller-resolved and always a list, so only
        # extra_tags needs the guard.)
        if isinstance(extra_tags, str):
            extra_tags = [extra_tags]

        tag_union: list[str] = []
        seen: set[str] = set()
        # ANCHOR tags first (with the optional attribute tags applied -- ONE
        # tag per attribute, local BEFORE favorite), then the plain extra_tags
        # (never postfixed -- they are not anchor-identity).
        for t in list(session_tags or []):
            for nt in _attribute_tags(_norm(t)):
                if nt and nt not in seen:
                    seen.add(nt)
                    tag_union.append(nt)
        for t in list(extra_tags or []):
            nt = _norm(t)
            if nt and nt not in seen:
                seen.add(nt)
                tag_union.append(nt)

        base = (description or "").strip()
        name = f"{base} {' '.join(tag_union)}".strip() if tag_union else base

        # MUTATION GUARD (re-checked live every call): classify the PARENT's
        # relationship to the Cartographer file/folder map before etching. A
        # FOLDER parent is REJECTED (a note session can't live directly under a
        # folder node); FILE / INSIDE_FILE parents are allowed but flagged with
        # a mapped_subtree_warning (run F12+3 to persist); UNMAPPED -- the
        # normal case for a plain note-sessions parent -- is allowed silently.
        export_data = await self.export_nodes(node_id=None, use_cache=True)
        all_nodes = export_data.get("nodes", []) or []
        nodes_by_id: dict[str, dict[str, Any]] = {
            n.get("id"): n for n in all_nodes if n.get("id")
        }
        # Fail CLOSED if the parent isn't in the cache: the map-state guard
        # cannot prove the parent is NOT under a folder node from an absent
        # node (the classifier would return 'unmapped' on a missing target and
        # silently allow). A guard that can't see its target must refuse, not
        # wave the creation through. (Mirrors update_note_session's not-found
        # guard on its own target node.)
        if parent_uuid not in nodes_by_id:
            raise NetworkError(
                f"Parent node {parent_uuid} not found in the /nodes-export cache; "
                f"refresh the cache and retry. (The map-state guard cannot verify "
                f"an uncached parent, so creation is refused rather than risk "
                f"placing a note session under a folder node.)"
            )
        parent_verdict = _classify_node_map_state(parent_uuid, nodes_by_id)
        # Shared placement guard: rejects FOLDER nodes AND non-Markdown mapped
        # files / inside-non-Markdown-file targets (unpersistable via F12+3).
        _guard_err = _anchor_target_guard_error(parent_verdict)
        if _guard_err:
            raise NetworkError(_guard_err)

        node_payload = [{"name": name, "note": detail or ""}]
        result = await self.workflowy_etch(parent_uuid, node_payload)
        if isinstance(result, dict):
            result.setdefault("_note_session", {})
            result["_note_session"].update({
                "name": name,
                "tags_applied": tag_union,
                "parent_uuid": parent_uuid,
            })
            if parent_verdict["state"] in ("file", "inside_file"):
                result["mapped_subtree_warning"] = (
                    "This note session was created inside a Cartographer-mapped "
                    f"subtree ({parent_verdict.get('file_path')}). The creation changed "
                    "Workflowy only \u2014 run F12+3 on that file at your leisure to "
                    "persist it to disk. (No metadata was touched.)"
                )
        return result

    # @beacon[
    #   id=note-sessions@add_to_anchor,
    #   role=⚡ add_to_anchor(self, parent_uuid: str, nodes, tags, note_file, content, name),
    #   slice_labels=ra-workflowy-cache,nexus-path-resolution-logic,
    #   kind=ast,
    #   comment=Guarded nodes/note_file/content capture keeps placement XOR naming provenance and fresh-root tag policy; the optional default-None fresh_root_hold is forwarded unchanged to ETCH's recursion hook and this intermediate method acquires nothing itself.,
    # ]
    async def add_to_anchor(
        self,
        parent_uuid: str,
        nodes: list[dict[str, Any]] | str | None = None,
        tags: list[str] | str | None = None,
        *,
        note_file: str | None = None,
        content: str | None = None,
        name: str | None = None,
        auto_expand_postfix: str | None = None,
        postfix_words: list[str] | None = None,
        fresh_root_hold=None,
    ) -> dict[str, Any]:
        """Etch node(s) under an anchor, guarded against bad placement.

        ``fresh_root_hold`` is a default-None pure pass-through to ETCH's
        fresh top-level recursion hook; this wrapper acquires nothing itself.

        Thin guarded wrapper over ``workflowy_etch``. It classifies
        ``parent_uuid`` against the Cartographer file/folder map (live, via the
        /nodes-export cache) and applies the SAME placement guard as
        ``create_note_session`` (``_anchor_target_guard_error``): a FOLDER
        parent or a NON-Markdown mapped-file parent (or inside one) is REJECTED;
        an UNMAPPED parent (the normal case) is allowed; a Markdown-file /
        inside-Markdown parent is allowed but flagged with a
        ``mapped_subtree_warning`` (run F12+3 to persist).

        THREE payload forms, EXACTLY ONE required (a both/neither/all call
        raises loudly -- deliberately unlike ``workflowy_etch``'s
        ``nodes_file``, which silently WINS over inline ``nodes``; a capture
        tool must never silently discard one of three payloads):

        * ``nodes`` -- forwarded verbatim to ``workflowy_etch`` (the standard
          ETCH payload: a list of ``{name, note?, children?, layout_mode?,
          position?}`` dicts, or a stringified JSON of same; any other key in
          any node is rejected by ETCH's recursive preflight with zero
          writes). Capture stays dialect-neutral on purpose
          -- the anchor's dialect (todo / note / brainstorm / draft / ...) is
          unknown here, so we impose no shape beyond what ETCH already accepts.
          ``name`` MUST NOT be supplied with ``nodes`` (a forest carries its
          own per-node names; a top-level ``name`` would be ambiguous).
        * ``note_file`` -- an ABSOLUTE path to a UTF-8 text file on the MCP
          server host, normalized at the edge by
          :func:`_node_payload_from_note_file` into the standard single-node
          ETCH payload (file STEM = node NAME, raw text = node NOTE), after
          which the funnel below runs byte-for-byte unchanged. Tags for a
          note_file capture MUST go through ``tags=`` (a filename-embedded
          trailing #tag region is rejected); a leading ``[ap_CORE]`` filename
          handle is canonicalized to ``[ap:CORE]``. Distinct from
          ``workflowy_etch``'s ``nodes_file`` (a JSON PAYLOAD file; note_file
          is a RAW-TEXT NOTE file).
        * ``content`` -- a raw string (write_file-parity: same field name and
          plain-string ergonomics as the ``write_file`` MCP tool's
          ``content`` argument). Normalized at the edge by
          :func:`_node_payload_from_content` into the standard single-node
          ETCH payload (``name`` = node NAME verbatim, ``content`` = node NOTE
          verbatim, newlines → LF). ``name`` is REQUIRED with ``content``
          (there is no filename to derive a name from). A trailing #tag region
          in ``name`` is ALLOWED (it is a directly-authored string, unlike a
          filename); ``tags=`` remains the canonical path for slice-group
          tags.

        ``name`` is also an OPTIONAL override with ``note_file``: when
        supplied, it is used as the node name VERBATIM (the file stem is NOT
        used as the name), and the stem-derived behaviors (tag-region rejection
        + AP-ID transform) are SKIPPED.

        Fails CLOSED if ``parent_uuid`` is absent from the cache (the guard
        cannot verify an uncached target, so we refuse rather than risk an
        unpersistable placement). Returns whatever ``workflowy_etch`` returns,
        with an optional ``mapped_subtree_warning`` added.
        """
        # ---- EXACTLY-ONE payload contract + edge normalization ----
        # `nodes` (an ETCH forest) XOR `note_file` (a raw-text file -> ONE
        # node) XOR `content` (a raw string with name= -> ONE node). Presence
        # is by `is not None`, so nodes=[] COUNTS as supplied and content=""
        # COUNTS as supplied. Each is normalized HERE, at the edge, into the
        # standard single-node ETCH payload (note_file / content) or forwarded
        # verbatim (nodes), so every stage below (resolver -> guard ->
        # parse-peek -> etch -> tags) runs byte-for-byte unchanged -- no
        # parallel path.
        _note_file_meta: dict[str, Any] | None = None
        _content_meta: dict[str, Any] | None = None
        supplied = sum(x is not None for x in (nodes, note_file, content))
        if supplied != 1:
            raise NetworkError(
                "add_to_anchor: provide EXACTLY ONE payload source -- "
                "`nodes` (an ETCH forest) XOR `note_file` (absolute path) "
                "XOR `content` (a raw string with name=). Got "
                + (
                    f"{supplied} (they are mutually exclusive -- pick one)."
                    if supplied > 1
                    else "NEITHER."
                )
            )
        # `name` rules: required with `content`, forbidden with `nodes`,
        # optional with `note_file` (override).
        if nodes is not None and name is not None:
            raise NetworkError(
                "add_to_anchor: `name` is only valid with `note_file` or "
                "`content` (a `nodes` forest carries its own per-node names -- "
                "a top-level `name` would be ambiguous)."
            )
        if content is not None and name is None:
            raise NetworkError(
                "add_to_anchor: `content` requires `name` (there is no "
                "filename to derive a node name from -- unlike `note_file`)."
            )
        if note_file is not None:
            nodes, _note_file_meta = _node_payload_from_note_file(
                note_file, name_override=name
            )
        elif content is not None:
            nodes, _content_meta = _node_payload_from_content(name, content)

        export_data = await self.export_nodes(node_id=None, use_cache=True)
        all_nodes = export_data.get("nodes", []) or []
        nodes_by_id: dict[str, dict[str, Any]] = {
            n.get("id"): n for n in all_nodes if n.get("id")
        }
        # Resolve the parent handle via the shared UUID-OR-AP-ID helper: the
        # capture parent is a GENERIC Workflowy node, so it accepts EITHER a
        # UUID (exact or prefix) OR an [ap:CORE] anchor-point handle -- never a
        # source-code symbol. This is the semantic clarification of the tool's
        # name: 'add_to_anchor' takes an anchor UUID OR an AP-ID, and (as it
        # always has) any node UUID, so it can capture under a specific anchor
        # POINT / descendant, not just a top-level anchor container. Agents
        # hallucinate anchor parent UUIDs (correct first segment, fabricated
        # tail) far more than code-symbol UUIDs, so a bare 'refresh the cache'
        # rejection sends them down the wrong (staleness) path. A UNIQUE UUID
        # prefix is adopted silently; a MULTI match (UUID prefix OR duplicated
        # AP-ID) raises a 'did you mean?' list and is NEVER auto-picked
        # (capture mutates Workflowy); only a fully-unresolved UUID falls
        # through to the AP-ID leg. Miss-POLICY stays here (the helper preserves
        # the Layer-1 tri-state shape, so _anchor_uuid_cache_miss_error is
        # unchanged). NOTE: no containment guard yet -- an AP-ID that lives in a
        # DIFFERENT anchor is still accepted as a valid parent (any cache node
        # is a valid capture parent, exactly like passing its raw UUID); a
        # confirm-it-lives-in-the-named-anchor guard is a deferred [ap:APCHILD]
        # enhancement, deliberately NOT gating capture here.
        _handle = resolve_uuid_or_anchor_point_handle(parent_uuid, nodes_by_id)
        if _handle.get("resolved_uuid") and _handle["resolved_uuid"] != parent_uuid:
            log_event(
                f"add_to_anchor: parent handle {parent_uuid!r} resolved to "
                f"{_handle['resolved_uuid']} (via={_handle.get('resolved_via')})",
                "NOTE_SESSIONS",
            )
        if _handle.get("resolved_uuid"):
            parent_uuid = _handle["resolved_uuid"]
        else:
            # Archive Reads U2 (§4.7.2): the archived-PARENT refusal precedes
            # today's miss text (§5.2.3 — nothing can be created under an
            # archived node); a handle neither live nor archived keeps
            # today's miss text, gaining the §5.4 hint when AP-shaped.
            from ..archive_context import (
                ArchivedNodeReadOnlyError,
                archive_miss,
                ap_miss_hint,
            )

            miss_text, provenance = archive_miss(parent_uuid, role="parent")
            if miss_text is not None:
                raise ArchivedNodeReadOnlyError(miss_text, extra=provenance)
            _miss_error = _anchor_uuid_cache_miss_error(
                parent_uuid, _handle, noun="parent"
            )
            _hint = ap_miss_hint(parent_uuid)
            raise NetworkError(_miss_error + (f"\n{_hint}" if _hint else ""))
        parent_verdict = _classify_node_map_state(parent_uuid, nodes_by_id)
        _guard_err = _anchor_target_guard_error(parent_verdict)
        if _guard_err:
            raise NetworkError(_guard_err)

        # Parse the ETCH payload to a forest BEFORE etching so we can tell,
        # per top-level ROOT, whether it has descendants (the gating signal for
        # the auto-expand postfix). We use the ONE SHARED ETCH parser
        # (parse_etch_nodes_payload) -- the SAME function workflowy_etch itself
        # uses -- so this structural peek can NEVER parse the payload
        # differently than ETCH does. A bare json.loads here WOULD have
        # diverged: a Strategy-2-only payload (valid array + trailing junk)
        # parses for ETCH but would fail a naive json.loads, silently
        # mis-gating a real multi-child tree as a leaf (no --expand). Sharing
        # the parser closes that crack. On an unparseable payload the peek is
        # None (=> conservative: every root treated as a leaf); ETCH's own
        # error handling still governs the actual create.
        from .api_client_etch import parse_etch_nodes_payload
        _parsed_forest, _strategy, _perr = parse_etch_nodes_payload(nodes)
        forest: list[dict[str, Any]] | None = (
            _parsed_forest if isinstance(_parsed_forest, list) else None
        )

        result = await self.workflowy_etch(
            parent_uuid, nodes,
            **({"fresh_root_hold": fresh_root_hold} if fresh_root_hold is not None else {}),
        )
        if isinstance(result, dict) and _note_file_meta is not None:
            # I5/§5: the ONE path_record is a uniform TOP-LEVEL key on every
            # ack that consumed a path; `_source.note_file` keeps exactly its
            # established provenance fields (P3: its `path` echoes the
            # REQUESTED string byte-identically).
            _note_file_record = _note_file_meta.pop("path_record", None)
            # Provenance echo under the established _source namespace (mirrors
            # the workflowy_etch wrapper's _source.nodes_file annotation).
            result.setdefault("_source", {})["note_file"] = _note_file_meta
            if isinstance(_note_file_record, dict):
                result["path_record"] = _note_file_record
        if isinstance(result, dict) and _content_meta is not None:
            result.setdefault("_source", {})["content"] = _content_meta
        if isinstance(result, dict) and parent_verdict["state"] in ("file", "inside_file"):
            result["mapped_subtree_warning"] = (
                "This capture was added inside a Cartographer-mapped Markdown subtree "
                f"({parent_verdict.get('file_path')}). The change touched Workflowy "
                "only -- run F12+3 on that file at your leisure to persist it to disk. "
                "(No metadata was touched.)"
            )

        # ---- Optional tag application (Dan, 2026 -- the tags= convenience) ----
        # Apply the caller's `tags` to the created top-level ROOT nodes via the
        # ONE tag-merge primitive (self.workflowy_add_tag), so name-embedded
        # tags dedup exactly as add_tag already handles. Gating + the per-family
        # auto-expand postfix rule:
        #   * A root with NO descendants (a bare leaf) gets the tags PLAIN.
        #   * A root WITH descendants gets the tags after the per-family
        #     auto-expand postfix pass (apply_auto_expand_postfix_per_family),
        #     so a multi-node/subtree capture surfaces its whole subtree in the
        #     slice group instead of a lone tagged root with an invisible body.
        #   * A single bare leaf (the common one-node capture) therefore skips
        #     the postfix entirely -- exactly the 'only one node => no postfix'
        #     rule.
        # Only the ROOTS are tagged -- never descendants, never leaves below a
        # root. Later manual curation (e.g. a child added to an already-expanded
        # tree that should NOT be in the slice) is out of scope by design.
        #
        # Single-string coercion (Dan, 2026): mirror the MCP tool's ingestion
        # guard so a bare `tags="foo"` is treated as one tag even when this
        # client method is called directly. Without this, `for t in "foo"`
        # would iterate CHARACTERS (["f","o","o"]) -- three garbage tags.
        if isinstance(tags, str):
            tags = [tags]
        want_tags = [str(t) for t in (tags or []) if str(t or "").strip()]
        if want_tags and isinstance(result, dict) and result.get("success"):
            from ..f8_slice_policy import (  # local import (module-load-cycle safety)
                apply_auto_expand_postfix_per_family,
            )
            root_ids = list(result.get("root_node_ids") or [])
            # Per-root child presence, aligned to root_ids by position. ETCH
            # creates top-level nodes in payload order, so root_ids[i] is the
            # forest[i] root. If the forest is unknown (unparseable string), we
            # conservatively treat every root as a LEAF (no postfix) -- never
            # guess descendants we cannot see.
            def _has_descendants(i: int) -> bool:
                if forest is None or i >= len(forest):
                    return False
                node = forest[i]
                if not isinstance(node, dict):
                    return False
                kids = node.get("children")
                return bool(kids)

            tags_applied: list[dict[str, Any]] = []
            expand_kwargs: dict[str, Any] = {}
            if auto_expand_postfix:
                expand_kwargs["auto_expand_postfix"] = auto_expand_postfix
            if postfix_words is not None:
                expand_kwargs["postfix_words"] = postfix_words

            for i, rid in enumerate(root_ids):
                if not rid:
                    continue
                if _has_descendants(i):
                    root_tags = apply_auto_expand_postfix_per_family(
                        want_tags, **expand_kwargs
                    )
                    # Report expand_postfix_applied ONLY when the per-family
                    # pass ACTUALLY changed the tag set -- NOT merely because
                    # the pass ran. The don't-clobber rule (a family that
                    # already carries a recognized postfix is left untouched)
                    # means a root WITH descendants can still come back
                    # unchanged; in that case no postfix was added, so the
                    # flag must be False. (root_tags != want_tags is the exact
                    # 'did we append anything' signal since the pass only ever
                    # appends --expand per family.)
                    expanded = root_tags != list(want_tags)
                else:
                    root_tags = list(want_tags)
                    expanded = False
                add_res = await self.workflowy_add_tag(rid, root_tags)
                tags_applied.append({
                    "node_id": rid,
                    "requested": root_tags,
                    "tags_added": (add_res or {}).get("tags_added", []),
                    "already_present": (add_res or {}).get("tags_already_present", []),
                    "expand_postfix_applied": expanded,
                })
            result["tags_applied"] = tags_applied

        return result

    # @beacon[
    #   id=note-sessions@update_note_session,
    #   slice_labels=ra-workflowy-cache,nexus--tags,nexus-path-resolution-logic,nexus--anchors,
    #   kind=ast,
    #   comment=Edit an existing anchor: rename its TOPIC and/or replace its DESCRIPTION (note). The rename runs the ONE protected-name composer on ONE live snapshot (never a stale cache name): supplied trailing #tags or an added/changed leading [ap:] handle are loud errors; existing tags + AP-ID are preserved automatically. Refuses non-anchor nodes via the ONE shared classify_anchor_tags matcher on is_anchor -- so a LOCAL anchor (#wfy-ns--local) is editable exactly like a global one (locality only hides it from list_anchors, never from editing). Leaves any Cartographer metadata untouched and flags when the node lives in a mapped subtree (advise F12+3) -- never reconciles disk.,
    # ]
    async def update_note_session(
        self,
        node_id: str,
        note_session_tags: list[str],
        description: str | None = None,
        detail: str | None = None,
        local_postfixes: list[str] | None = None,
        *,
        favorite_postfixes: list[str] | None = None,
        deprecated_postfixes: list[str] | None = None,
    ) -> dict[str, Any]:
        """Rename and/or re-describe an existing anchor.

        ``description`` (when given) replaces ONLY the base name; the node's
        trailing tag region (including the anchor tag) is preserved
        byte-for-byte via ``split_name_and_tags`` -- tag edits stay in
        add/remove/rename_tag. ``detail`` (when given) replaces the note field
        wholesale; when omitted the note is left EXACTLY as-is (so any
        Cartographer beacon/metadata block in the note is untouched).

        Refuses to act unless the target node is actually an ANCHOR, decided by
        the ONE shared :func:`classify_anchor_tags` matcher (``is_anchor`` --
        GLOBAL *or* LOCAL form). A LOCAL anchor (``#wfy-ns--local``) is fully
        editable here: locality is a list-visibility concern only, never an
        edit gate, so ``update_anchor`` on a local anchor must succeed exactly
        as on a global one. ``local_postfixes`` defaults to
        ``[DEFAULT_LOCAL_ANCHOR_POSTFIX]`` when None. This guard can never
        silently rewrite an arbitrary (non-anchor) node.

        Cartographer-mapped subtree advisory: if the node lives inside (or is)
        a mapped subtree, the result carries ``mapped_subtree_warning`` naming
        the enclosing file so the agent can advise the user to run F12+3 at
        their leisure. This tool NEVER reconciles disk; it edits Workflowy
        only (exactly like any other Workflowy-side edit).

        The ``description`` rename runs through the ONE protected-name
        composer (see ``_compose_protected_name``): supplied trailing #tags
        or an added/changed leading [ap:] handle are loud errors; existing
        tags and AP-ID are preserved automatically, parsed from ONE live
        snapshot (never a stale cache name).
        """
        from ..f8_slice_policy import (  # local import (module-load-cycle safety)
            DEFAULT_LOCAL_ANCHOR_POSTFIX,
            DEFAULT_FAVORITE_ANCHOR_POSTFIX,
            DEFAULT_DEPRECATED_ANCHOR_POSTFIX,
            classify_anchor_tags,
        )

        if description is None and detail is None:
            raise NetworkError(
                "update_note_session: provide at least one of description / detail."
            )

        base_anchor_tags = [t for t in (note_session_tags or []) if t]
        if not base_anchor_tags:
            raise NetworkError(
                "No anchor tags configured/supplied; cannot verify the target is an anchor."
            )
        _local_postfixes = (
            list(local_postfixes) if local_postfixes else [DEFAULT_LOCAL_ANCHOR_POSTFIX]
        )
        _favorite_postfixes = (
            list(favorite_postfixes)
            if favorite_postfixes
            else [DEFAULT_FAVORITE_ANCHOR_POSTFIX]
        )
        _deprecated_postfixes = (
            list(deprecated_postfixes)
            if deprecated_postfixes
            else [DEFAULT_DEPRECATED_ANCHOR_POSTFIX]
        )

        export_data = await self.export_nodes(node_id=None, use_cache=True)
        all_nodes = export_data.get("nodes", []) or []
        nodes_by_id: dict[str, dict[str, Any]] = {
            n.get("id"): n for n in all_nodes if n.get("id")
        }
        node = nodes_by_id.get(node_id)
        if not node:
            # Cache MISS (not an exact UUID). Resolve via the shared UUID-OR-
            # AP-ID helper before failing: an anchor is a GENERIC Workflowy
            # node, so its handle may be a UUID (exact/prefix) OR an [ap:CORE]
            # anchor-point handle (never a source-code symbol). Agents
            # hallucinate anchor UUIDs (correct first segment, fabricated tail)
            # far more than code-symbol UUIDs, and an anchor's whole purpose is
            # discoverability -- so accepting its AP-ID here is exactly right.
            # UUID wins first; a UNIQUE prefix is adopted silently; an
            # AMBIGUOUS UUID prefix STOPS with candidates (never auto-picked --
            # this tool mutates Workflowy); only a fully-unresolved UUID falls
            # through to the AP-ID leg. Tri-state shape is Layer-1-identical, so
            # _anchor_uuid_cache_miss_error is unchanged.
            _handle = resolve_uuid_or_anchor_point_handle(node_id, nodes_by_id)
            _resolved = _handle.get("resolved_uuid")
            if _resolved:
                log_event(
                    f"update_note_session: handle {node_id!r} missed the cache; "
                    f"resolved to {_resolved} (via={_handle.get('resolved_via')})",
                    "NOTE_SESSIONS",
                )
                node_id = _resolved
                node = nodes_by_id.get(node_id)
            else:
                # Archive Reads U2 (§4.7.2): an archived node refuses with
                # the §5.2.1 story; otherwise today's miss text gains the
                # §5.4 hint when the handle is AP-shaped.
                from ..archive_context import (
                    ArchivedNodeReadOnlyError,
                    archive_miss,
                    ap_miss_hint,
                )

                miss_text, provenance = archive_miss(node_id)
                if miss_text is not None:
                    raise ArchivedNodeReadOnlyError(miss_text, extra=provenance)
                _miss_error = _anchor_uuid_cache_miss_error(
                    node_id, _handle, noun="node"
                )
                _hint = ap_miss_hint(node_id)
                raise NetworkError(_miss_error + (f"\n{_hint}" if _hint else ""))

        current_name = str(node.get("name") or node.get("nm") or "")
        if description is not None:
            # ONE-SNAPSHOT RULE (protected-name policy): a rename derives the
            # base title, the leading [ap:] handle, AND the preserved trailing
            # tags from the SAME authoritative live read -- never from a
            # possibly-stale cache name. The raw GET name is decoded ONE
            # non-cascading entity layer so the re-composed name re-encodes
            # exactly once on write (the tag tools' double-encode fix).
            live_node = await self.get_node(node_id)
            current_name = _semantic_name_for_tag_merge(live_node.name or "")
        base_name, tags = _resolve_split_name_and_tags(current_name)
        # Anchor-hood via the ONE shared matcher (is_anchor = GLOBAL or LOCAL),
        # so a local anchor (#wfy-ns--local) is editable exactly like a global
        # one -- locality only hides an anchor from list_anchors, it is NEVER
        # an edit gate. Same primitive list_anchors + the boundary predicate
        # use, so 'what is an anchor' can't drift across these consumers.
        _verdict = classify_anchor_tags(
            tags, base_anchor_tags,
            local_postfixes=_local_postfixes,
            favorite_postfixes=_favorite_postfixes,
            deprecated_postfixes=_deprecated_postfixes,
        )
        if not _verdict["is_anchor"]:
            raise NetworkError(
                f"Node {node_id} is not an anchor (its trailing tags do not include any "
                f"configured anchor tag {sorted(base_anchor_tags)} in its global or "
                f"local form). Refusing to edit."
            )

        # MUTATION GUARD (re-checked live every call): classify the session
        # node's relationship to the Cartographer file/folder map. A FOLDER
        # node (Root:, or a bare extension-less Path:, on the node or any
        # ancestor) is REJECTED with an actionable message -- a note session
        # cannot live directly at/under a folder node. FILE / INSIDE_FILE are
        # ALLOWED but carry a mapped_subtree_warning (edit changed Workflowy
        # only; run F12+3 to persist). UNMAPPED is allowed silently. This runs
        # BEFORE any mutation so a rejected edit changes nothing.
        verdict = _classify_node_map_state(node_id, nodes_by_id)
        if verdict["state"] == "folder":
            raise NetworkError(
                "Refused: the target is at/under a Cartographer FOLDER node "
                f"(`{verdict.get('path_value')}`). Note sessions / captures can't "
                "live directly under a folder node. If you want content here, map it "
                "to a FILE first (e.g. F12+4 to materialize it as a Markdown file, or "
                "place it under a file node) -- then the mutation will be allowed."
            )

        # Build the update request. The rename runs through the ONE
        # protected-name composer: a description carrying trailing #tags or an
        # added/changed leading [ap:] handle is rejected loudly (use the
        # dedicated tag verbs / anchor.point.assign_id); the existing trailing
        # tag region and any existing AP-ID are preserved automatically.
        update_kwargs: dict[str, Any] = {}
        new_name = None
        if description is not None:
            new_name = _compose_protected_name(
                current_semantic_name=current_name,
                requested_name=description,
            )["name"]
            update_kwargs["name"] = new_name
        if detail is not None:
            update_kwargs["note"] = detail

        await self.update_node(node_id, NodeUpdateRequest(**update_kwargs))

        # Mapped-subtree advisory (from the pre-mutation classification above):
        # FILE / INSIDE_FILE mean this edit changed Workflowy only and the
        # on-disk file is now stale until F12+3. (FOLDER was already rejected
        # before the mutation; UNMAPPED needs no warning.)
        mapped_warning = None
        if verdict["state"] in ("file", "inside_file"):
            mapped_file = verdict.get("file_path")
            mapped_warning = (
                f"This note session lives inside a Cartographer-mapped subtree ({mapped_file}). "
                f"The edit changed Workflowy only — run F12+3 on that file at your leisure to "
                f"persist it to disk. (No metadata was touched.)"
            )

        result: dict[str, Any] = {
            "success": True,
            "node_id": node_id,
            "old_name": current_name,
            "new_name": new_name if new_name is not None else current_name,
            "renamed": new_name is not None,
            "description_updated": detail is not None,
            "tags_preserved": tags,
        }
        if mapped_warning:
            result["mapped_subtree_warning"] = mapped_warning
        return result

    # @beacon[
    #   id=slice-groups@get_slice_group_config,
    #   slice_labels=nexus--config,
    #   kind=ast,
    #   comment=MCP-initiated Direction-A WS read: ask the target tab for its LIVE slice-group config (expand_groups [each {id,name,prefixes,root_uuid,description}], active_group, the three F8 postfix words, the global-never-expand list, and the tiny Anchor Dock tag/local-postfix vocabulary needed by one-read LensSpec Stage 0). Same page-side handler the F8 copy button's nested read uses; the server is the single settings reader for the slice-group MCP tools.,
    # ]
    async def get_slice_group_config(
        self,
        *,
        ws_connection,
        ws_queue,
        target_tab: str | None = None,
        target_endpoint_id: str | None = None,
        tab_optional: bool = True,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        """Fetch the LIVE slice-group + postfix config from the target tab.

        Reads the same ``get_slice_group_config`` Direction-A reply the F8
        slice-group copy button's nested read uses. The slice-group config
        lives in the browser's ``chrome.storage`` (mirrored into each tab's
        in-memory ``extensionSettings``); the MCP server has no access to that
        store, so the only correct way to read it is to ask the tab.

        Slice-group config is TAB-AGNOSTIC (it lives in shared extension
        settings mirrored identically into every tab), so ``tab_optional``
        defaults True: under multi-tab with no target, the broker picks a tab
        deterministically rather than erroring. The zero-tab case still fails
        loudly.

        Returns the reply dict, expected to carry ``expand_groups`` (list of
        ``{id, name, prefixes, root_uuid, description}``), ``active_group``
        (str|None), ``f8_postfix_auto_expand`` / ``f8_postfix_suppress`` /
        ``f8_postfix_deprecated`` (str), ``f8_global_never_expand_tags``
        (list[str]), plus ``note_session_tags`` and
        ``note_session_local_postfixes`` for one-read LensSpec Dock-boundary
        construction. Raises NetworkError when no tab is reachable.
        """
        reply = await self._ws_request_response(
            "get_slice_group_config",
            ws_connection=ws_connection,
            ws_queue=ws_queue,
            target_tab=target_tab,
            target_endpoint_id=target_endpoint_id,
            tab_optional=tab_optional,
            timeout_s=timeout_s,
        )
        if isinstance(reply, dict) and reply.get("success") is False:
            err = reply.get("error") or reply.get("message") or "get_slice_group_config failed"
            raise NetworkError(str(err))
        return reply if isinstance(reply, dict) else {}

    # @beacon[
    #   id=broker@get_broker_status_client,
    #   slice_labels=nexus--broker,nexus--config,
    #   kind=ast,
    #   comment=MCP-initiated Direction-A WS read answered by the BROKER ITSELF (not a tab): stamps a request_id and sends action=broker_status; the broker replies broker_status_result with its live registry snapshot (browser connections, endpoints incl. seconds_since_seen + is_default, default endpoint, MCP clients incl. is_primary, primary id). Rides the same request_id correlation rail as GLIMPSE. NOT tab-specific -- there is no target_tab and no tab_optional; the broker answers directly (like ping->pong), so it works even with zero browser tabs connected. Backs the workflowy_broker_status observability tool.,
    # ]
    async def get_broker_status(
        self,
        *,
        ws_connection,
        ws_queue,
        timeout_s: float = 10.0,
    ) -> dict[str, Any]:
        """Fetch the live broker registry snapshot (answered by the broker).

        Unlike the tab-reading Direction-A calls, ``broker_status`` is answered
        by the BROKER process itself (it owns the registries), exactly like the
        ``ping``/``pong`` liveness exchange -- so it needs only the MCP<->broker
        connection and works even when NO browser tab is connected. There is no
        ``target_tab`` and no ``tab_optional``; the frame carries only its
        correlation ``request_id``, which the broker echoes on
        ``broker_status_result`` so the MCP-side demux resolves the waiter.

        Returns the reply dict (browser_connections, endpoints,
        default_endpoint_id, mcp_clients, primary_mcp_id, pending_request_count).
        Raises NetworkError (via ``_ws_request_response``) when the broker is
        unreachable, so the caller fails loudly rather than guessing.
        """
        reply = await self._ws_request_response(
            "broker_status",
            ws_connection=ws_connection,
            ws_queue=ws_queue,
            timeout_s=timeout_s,
        )
        if isinstance(reply, dict) and reply.get("success") is False:
            err = reply.get("error") or reply.get("message") or "broker_status failed"
            raise NetworkError(str(err))
        return reply if isinstance(reply, dict) else {}

    # @beacon[
    #   id=slice-groups@set_slice_groups,
    #   slice_labels=nexus--config,
    #   kind=ast,
    #   comment=MCP-initiated Direction-A WS write: hand the target tab the FULL canonical expand_groups array + active_group id to persist (the server did all policy/normalization). The tab persists via its own persistExpandGroups path (atomic storage write + broadcast) and ACKs with the re-normalized groups. The ONLY server->tab write path for slice groups.,
    # ]
    async def set_slice_groups(
        self,
        *,
        ws_connection,
        ws_queue,
        expand_groups: list[dict[str, Any]],
        active_group: str | None = None,
        target_tab: str | None = None,
        tab_optional: bool = True,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        """Persist the slice-group array to the target tab's chrome.storage.

        The server is the single policy owner: it computes the FULL canonical
        ``expand_groups`` array (ids minted, tags base-normalized, fields
        merged) and the resolved ``active_group`` id, and hands them here to be
        written. The tab persists them through the SAME path the widget uses
        (its ``persistExpandGroups`` -> normalize -> atomic
        ``set_extension_settings`` SW write -> broadcast to all tabs), then
        ACKs with the persisted (re-normalized) groups + active id so the
        caller can return ground truth to the agent.

        Like the read, slice-group writes are tab-agnostic (shared settings),
        so ``tab_optional`` defaults True. Raises NetworkError on no tab / a
        failed ACK.
        """
        reply = await self._ws_request_response(
            "set_slice_groups",
            ws_connection=ws_connection,
            ws_queue=ws_queue,
            target_tab=target_tab,
            tab_optional=tab_optional,
            timeout_s=timeout_s,
            payload={
                "expand_groups": expand_groups,
                "active_group": active_group,
            },
        )
        if isinstance(reply, dict) and reply.get("success") is False:
            err = reply.get("error") or reply.get("message") or "set_slice_groups failed"
            raise NetworkError(str(err))
        return reply if isinstance(reply, dict) else {}

    # @beacon[
    #   id=auto-beacon@WorkFlowyClientNexus.workflowy_scry-77wt,
    #   role=⚡ workflowy_scry(self, node_id: str, use_efficient_traversal: bool, depth, size_limit: int, output_file),
    #   slice_labels=node-ops,
    #   kind=ast,
    #   comment=SCRY includes the requested root and its note. Size truncation explicitly reserves the root before retaining descendants (flat export order is not traversal order); file output delegates to the existing bulk exporter, which retains the root note alongside root identity. No second root fetch or cache path. Chain-1 W4 (F5): in a SINK operation (output_file) whose root names a visible archived node, the total-miss fall-through RAISES the §5.3.2 archived_node_read_only refusal before the exporter — never the historical zero-node file-mode success with no file; non-sink reads keep today's flow (the fallback re-run serves archived roots).,
    # ]
    async def workflowy_scry(
        self,
        node_id: str,
        use_efficient_traversal: bool = False,
        depth: int | None = None,
        size_limit: int = 1000,
        output_file: str | None = None,
    ) -> dict[str, Any]:
        """Load the requested root (including its note) and its subtree.

        In-memory results expose the full root note at ``root.note``;
        size/depth limits restrict descendants, never omit the root note.
        File exports keep the existing children-only terrain layout while
        retaining the root note separately via the shared bulk exporter.
        """
        logger = _ClientLogger()

        # UUID hallucination tolerance (shared with the snippet resolver and the
        # anchor tools): agents routinely hand SCRY a mistyped/hallucinated UUID
        # (real first segment, fabricated tail). Without this, an inexact node_id
        # silently yields an empty {root: null, children: []} (cache filter finds
        # nothing) or a 404 on the API paths -- the exact failure this guard fixes.
        # On an exact /nodes-export cache MISS we run the SAME progressive
        # prefix-fallback used everywhere else: a UNIQUE prefix match is adopted
        # silently; a MULTI match raises the shared 'did you mean?' disambiguation
        # error (never auto-picked); no match falls through to the existing
        # behavior (the API/cache paths emit their own not-found/empty result, so
        # we do not pre-empt genuine staleness here).
        try:
            _scry_export = await self.export_nodes(node_id=None, use_cache=True)
            _scry_nodes_by_id = {
                n.get("id"): n
                for n in (_scry_export.get("nodes", []) or [])
                if n.get("id")
            }
        except Exception:  # noqa: BLE001
            _scry_nodes_by_id = {}
        if _scry_nodes_by_id and node_id not in _scry_nodes_by_id:
            # Exact miss on a non-empty cache: resolve via the shared UUID-OR-
            # AP-ID helper -- a SCRY target is a GENERIC Workflowy node, so it
            # accepts a UUID (exact/prefix) OR an [ap:CORE] anchor-point handle
            # (never a source-code symbol). The outer guard already excludes
            # the exact-hit and empty-cache cases, so we see only uuid_prefix /
            # anchor_point / ambiguous / unresolved here. Shape is Layer-1-
            # identical, so the miss-error + candidates handling is unchanged.
            _scry_handle = resolve_uuid_or_anchor_point_handle(node_id, _scry_nodes_by_id)
            _scry_resolved = _scry_handle.get("resolved_uuid")
            if _scry_resolved:
                logger.info(
                    f"workflowy_scry: UUID {node_id!r} missed the cache; "
                    f"uniquely resolved via prefix fallback to {_scry_resolved}"
                )
                node_id = _scry_resolved
            elif _scry_handle.get("candidates"):
                raise NetworkError(
                    _anchor_uuid_cache_miss_error(
                        node_id, _scry_handle, noun="node"
                    )
                )
            else:
                # Chain-1 W4 (F5, §5.3.2): a SINK operation (output_file) whose
                # root names a visible archived node refuses with the exact
                # §5.3.2 text BEFORE the exporter runs — never the historical
                # fall-through that reported a zero-node file-mode success
                # with no file.  A non-sink scry keeps today's flow: a
                # fallback read's gate has already requested the re-run (the
                # re-run resolves the root from the overlay), and with no
                # archive the miss text is None and the fall-through stands.
                from ..archive_context import (
                    ARCHIVE_REFUSAL_REASONS,
                    ArchivedNodeReadOnlyError,
                    archive_miss,
                    current_archive_context,
                )

                _ctx = current_archive_context()
                if _ctx is not None and _ctx.reason in ARCHIVE_REFUSAL_REASONS:
                    _miss_text, _prov = archive_miss(node_id)
                    if _miss_text is not None:
                        raise ArchivedNodeReadOnlyError(_miss_text, extra=_prov)
                # no prefix match at all -> fall through (the regular path
                # surfaces its own empty/not-found result; could be genuine
                # staleness).

        # Delegate to bulk_export if output_file requested
        if output_file is not None:
            result = await bulk_export_to_file_impl(
                self,
                node_id=node_id,
                output_file=output_file,
                include_metadata=True,
                use_efficient_traversal=use_efficient_traversal,
                max_depth=depth,
                child_count_limit=None,
                max_nodes=size_limit,
            )
            summary = {
                "success": True,
                "mode": "file",
                # P3: terrain_file is the ARGUMENT ECHO (the REQUESTED string,
                # byte-identical); markdown_file is DERIVED from the resolution
                # (RESOLVED form, copied from bulk_export).
                "terrain_file": output_file,
                "markdown_file": result.get("markdown_file"),
                "node_count": result.get("node_count"),
                "depth": result.get("depth"),
                "_source": "api",
            }
            # §6.6: forward bulk_export's path_record into the file-mode
            # summary — this summary, not bulk_export's dict, is the node.scry
            # ack — attached BEFORE the coherence advisory (spec [ap:1T7JZ0]).
            if isinstance(result.get("path_record"), dict):
                summary["path_record"] = result["path_record"]
            # S04 §7.5 (Remediation Chain 1, item 4): the returned file
            # summary carries the structured advisory through the ONE
            # authority — idempotent with the dispatch finalizer, and
            # byte-identical when clean.
            from ..coherence.read_advisory import apply_coherence_read_advisory

            return apply_coherence_read_advisory(summary)

        # In-memory return
        if use_efficient_traversal:
            from collections import deque
            from ..models import NodeListRequest

            flat_nodes = []
            queue = deque([node_id])
            visited = set()

            while queue:
                parent = queue.popleft()
                if parent in visited:
                    continue
                visited.add(parent)

                request = NodeListRequest(parentId=parent)
                children, count = await self.list_nodes(request)

                for child in children:
                    child_dict = child.model_dump()
                    parent_id_val = child_dict.get("parent_id") or child_dict.get("parentId")
                    if not parent_id_val:
                        child_dict["parent_id"] = parent
                    flat_nodes.append(child_dict)
                    queue.append(child.id)

            root_node_data = await self.get_node(node_id)
            flat_nodes.insert(0, root_node_data.model_dump())
        else:
            raw_data = await export_nodes_impl(self, node_id)
            flat_nodes = raw_data.get("nodes", [])

        if not flat_nodes:
            return {
                "success": True,
                "root": None,
                "children": [],
                "node_count": 0,
                "depth": 0,
                "_source": "api"
            }

        # Size limit handling
        # Old behavior: hard error when subtree exceeds size_limit.
        # New behavior (ground-truth semantics): optionally TRUNCATE instead of erroring,
        # and mark nodes with children_status='truncated_by_max_nodes'.
        #
        # Rationale: Exploration sessions must be able to ingest partial trees while
        # preserving epistemic completeness metadata.
        #
        # Default remains SAFE: if size_limit is exceeded and no truncation is requested,
        # raise NetworkError.
        allow_truncate_by_max_nodes = True
        did_truncate_by_max_nodes = False
        if size_limit and len(flat_nodes) > size_limit:
            if not allow_truncate_by_max_nodes:
                raise NetworkError(
                    f"Tree size ({len(flat_nodes)}) exceeds limit ({size_limit}).\n\n"
                    f"Options:\n"
                    f"1. Increase size_limit\n"
                    f"2. Use depth parameter\n"
                    f"3. Use GLIMPSE (WebSocket)"
                )

            did_truncate_by_max_nodes = True

            # Reserve the REQUESTED root, then retain the existing coarse
            # descendant prefix. /nodes-export order is NOT traversal order:
            # slicing it directly can drop the root and silently promote a
            # child to result.root (losing the requested root's note).
            # These are local selections from the SAME pinned export, never
            # a second live GET and never an in-place cache mutation.
            target_root = next((n for n in flat_nodes if n.get("id") == node_id), None)
            if target_root is None:
                raise NetworkError("SCRY export is missing the requested root")
            descendants = [n for n in flat_nodes if n.get("id") != node_id]
            flat_nodes = [target_root] + descendants[: max(1, size_limit) - 1]

        # Build hierarchy
        hierarchical_tree = self._build_hierarchy(flat_nodes, True)

        # Ground truth completeness semantics:
        # workflowy_scry() (API) returns a full subtree (subject only to explicit size_limit/depth).
        # Therefore, we can safely mark children_status='complete' for all nodes we actually have.
        # NOTE: If a depth limit is applied below, those nodes will be truncated structurally
        # and must NOT remain marked complete (handled after depth limiting).
        def _stamp_children_status_complete(nodes: list[dict[str, Any]]) -> None:
            for n in nodes or []:
                if not isinstance(n, dict):
                    continue
                n["children_status"] = "complete"
                _stamp_children_status_complete(n.get("children") or [])

        _stamp_children_status_complete(hierarchical_tree)

        # If we truncated the flat export due to size_limit, the returned tree is incomplete.
        # Mark all nodes as truncated_by_max_nodes (fail-closed).
        if did_truncate_by_max_nodes:
            def _stamp_children_status_truncated(nodes: list[dict[str, Any]]) -> None:
                for n in nodes or []:
                    if not isinstance(n, dict):
                        continue
                    n["children_status"] = "truncated_by_max_nodes"
                    _stamp_children_status_truncated(n.get("children") or [])
            _stamp_children_status_truncated(hierarchical_tree)

        # Attach preview
        try:
            preview_tree = self._annotate_preview_ids_and_build_tree(hierarchical_tree, "WS")
        except Exception:
            preview_tree = []

        # Extract root
        root_metadata = None
        children = []
        root_children_status = "complete"

        if hierarchical_tree and len(hierarchical_tree) == 1:
            root_node = hierarchical_tree[0]
            root_metadata = {
                "id": root_node.get('id'),
                "name": root_node.get('name'),
                "note": root_node.get('note'),
                "parent_id": root_node.get('parent_id') or root_node.get('parentId')
            }
            children = root_node.get('children', [])
            root_children_status = root_node.get("children_status", "complete")
        else:
            target_root = next((r for r in hierarchical_tree if r.get("id") == node_id), None)
            if target_root:
                root_metadata = {
                    "id": target_root.get('id'),
                    "name": target_root.get('name'),
                    "note": target_root.get('note'),
                    "parent_id": target_root.get('parent_id') or target_root.get('parentId')
                }
                children = target_root.get('children', [])
                root_children_status = target_root.get("children_status", "complete")
            else:
                children = hierarchical_tree
                root_children_status = "unknown"

        # Apply depth limit
        if depth is not None:
            children = self._limit_depth(children, depth)

            # After limiting depth, mark any nodes that were truncated by depth.
            # Rule: if a node has children in the ORIGINAL tree but now has children=[], it was truncated.
            def _mark_truncated_by_depth(nodes: list[dict[str, Any]], current_depth: int = 1) -> None:
                if not nodes:
                    return
                for n in nodes:
                    if not isinstance(n, dict):
                        continue
                    # At the cutoff depth, we forced children=[].
                    if current_depth >= depth:
                        # If this node originally had children, it is truncated.
                        # We cannot reliably know "original had children" after _limit_depth,
                        # so we conservatively mark branches at cutoff depth as truncated when
                        # they are not leaves in the flat export.
                        # Easiest reliable signal: use child_count computed from flat_nodes.
                        pass
                    for ch in (n.get("children") or []):
                        _mark_truncated_by_depth([ch], current_depth + 1)

            # Conservative but safe: any node at depth==depth that is NOT a leaf in the flat export
            # should be marked truncated_by_depth. We can detect that via a set of ids that had
            # children in the original hierarchy.
            ids_with_children: set[str] = set()
            try:
                # Build from hierarchical_tree (pre-limit) which still exists in local scope above.
                def _collect_ids_with_children(nodes0: list[dict[str, Any]]) -> None:
                    for nn in nodes0 or []:
                        if not isinstance(nn, dict):
                            continue
                        cid = nn.get("id")
                        ch0 = nn.get("children") or []
                        if cid and isinstance(ch0, list) and len(ch0) > 0:
                            ids_with_children.add(str(cid))
                        _collect_ids_with_children(ch0)

                _collect_ids_with_children(hierarchical_tree)
            except Exception:
                ids_with_children = set()

            def _stamp_depth_status(nodes1: list[dict[str, Any]], current_depth: int = 1) -> None:
                for nn in nodes1 or []:
                    if not isinstance(nn, dict):
                        continue
                    nid = nn.get("id")
                    if current_depth >= depth:
                        if nid and str(nid) in ids_with_children:
                            nn["children_status"] = "truncated_by_depth"
                    _stamp_depth_status(nn.get("children") or [], current_depth + 1)

            _stamp_depth_status(children, current_depth=1)

        max_depth = self._calculate_max_depth(children)

        result = {
            "success": True,
            "_source": "api",
            "node_count": len(flat_nodes),
            "depth": max_depth,
            "preview_tree": preview_tree,
            "root": root_metadata,
            "children": children,
            "export_root_children_status": root_children_status,
        }

        _log_glimpse_to_file("scry", node_id, result)

        return result

    # @beacon[
    #   id=auto-beacon@WorkFlowyClientNexus._write_glimpse_as_terrain-wp97,
    #   role=WorkFlowyClientNexus._write_glimpse_as_terrain,
    #   slice_labels=live-dom,
    #   kind=ast,
    # ]
    async def _write_glimpse_as_terrain(
        self,
        node_id: str,
        ws_glimpse: dict[str, Any],
        output_file: str,
        path_resolution: "PathResolution",
    ) -> dict[str, Any]:
        """Write WebSocket GLIMPSE as TERRAIN export file.

        ``output_file`` is the REQUESTED argument string (the ack's
        ``terrain_file`` echo); ``path_resolution`` is the host-aware
        resolution performed once by the caller (``workflowy_glimpse``) —
        every disk write and the derived companion path use its RESOLVED
        string, and its record rides the ack's ``path_record``.
        """
        logger = _ClientLogger()

        # Fetch API for complete structure
        logger.info("📡 API fetch for complete structure...")
        try:
            api_glimpse = await self.workflowy_scry(
                node_id=node_id,
                use_efficient_traversal=False,
                depth=None,
                size_limit=50000
            )
        except Exception as e:
            logger.warning(f"⚠️ API fetch failed: {e}")
            api_glimpse = None

        # Merge via helpers
        logger.info("🔀 Merging WebSocket + API...")

        children, root_children_status, api_merge_performed = merge_glimpses_for_terrain(
            workflowy_root_id=node_id,
            ws_glimpse=ws_glimpse,
            api_glimpse=api_glimpse,
        )

        original_ids_seen = build_original_ids_seen_from_glimpses(
            workflowy_root_id=node_id,
            ws_glimpse=ws_glimpse,
            api_glimpse=api_glimpse,
        )

        terrain_data = build_terrain_export_from_glimpse(
            workflowy_root_id=node_id,
            ws_glimpse=ws_glimpse,
            children=children,
            root_children_status=root_children_status,
            original_ids_seen=original_ids_seen,
        )

        # Write files — on the RESOLVED path; the companion Markdown is
        # derived from the resolved string (spec [ap:1T7JZ0] §13 row 12).
        _resolved_out = path_resolution.resolved
        with open(_resolved_out, 'w', encoding='utf-8') as f:
            json.dump(terrain_data, f, ensure_ascii=False, indent=2)

        markdown_file = _resolved_out.replace('.json', '.md')
        ws_root = ws_glimpse.get("root") or {}
        root_node_info = {
            'id': node_id,
            'name': ws_root.get('name', 'Root'),
            'parent_id': ws_root.get('parent_id') or ws_root.get('parentId'),
            'full_path_uuids': [node_id],
            'full_path_names': [ws_root.get('name', 'Root')]
        }

        markdown_content = self._generate_markdown(children, level=1, root_node_info=root_node_info)
        with open(markdown_file, 'w', encoding='utf-8') as f:
            f.write(markdown_content)

        return {
            "success": True,
            "mode": "file",
            # P3: terrain_file is the argument echo (REQUESTED, byte-identical);
            # markdown_file is derived (RESOLVED); the record carries both.
            "terrain_file": output_file,
            "markdown_file": markdown_file,
            "node_count": ws_glimpse.get("node_count", 0),
            "depth": ws_glimpse.get("depth", 0),
            "_source": "glimpse_merged",
            "_api_merge_performed": api_merge_performed,
            "path_record": path_resolution.as_dict(),
        }

    # @beacon[
    #   id=auto-beacon@WorkFlowyClientNexus.beacon_get_code_snippet-c2ov,
    #   role=⚡ beacon_get_code_snippet(self, beacon_node_id: str, context: int),
    #   slice_labels=nexus-md-header-path,ra-snippet-range,ra-reconcile,ra-read-text-snippet,nexus-path-resolution-logic,
    #   kind=ast,
    # ]
    async def beacon_get_code_snippet(
        self,
        beacon_node_id: str,
        context: int = 10,
    ) -> dict[str, Any]:
        """Resolve a Workflowy UUID to (file_path, beacon_id/kind or heuristic) and snippet.

        Primary (beacon) mode:
        - beacon_node_id points to a Cartographer beacon node whose note contains
          "BEACON (AST|SPAN)" with an `id:` (and optional `kind:`) line.
        - We locate the enclosing FILE node (note starts with "Path: ...").
        - Delegate to beacon_obtain_code_snippet.get_snippet_data(...) which
          understands language-specific beacon semantics (AST vs span, etc.).

        Extended (non-beacon Cartographer node) mode:
        - If the node's note does *not* contain beacon metadata, we still
          resolve the enclosing FILE node via the same Path: heuristic.
        - We then derive a simple search token from the node's *name* by:
            * stripping trailing tags (e.g. "#model-forward")
            * stripping leading non-alphanumeric decoration/emoji
        - We search for that token in the source file and return a context
          window around the first matching line.

        This allows the MCP tool to return source for *any* Cartographer node
        (AST or span), not just beacon nodes.
        """
        logger = _ClientLogger()

        # Step 1: Load /nodes-export snapshot (cached if available)
        # Gracefully handle cache-not-initialized so we can still do prefix matching.
        # The symbol legs read the LIVE list only (Archive Reads §4.8) --
        # _live_nodes_for_symbol_legs hands back the live view's list even
        # inside an archive-augmented operation.
        nodes_by_id: dict[str, dict[str, Any]] = {}
        try:
            all_nodes = await _live_nodes_for_symbol_legs(self)
            nodes_by_id = {
                str(n.get("id")): n for n in all_nodes if n.get("id")
            }
            logger.info(
                f"beacon_get_code_snippet: /nodes-export snapshot loaded with {len(nodes_by_id)} nodes"
            )
        except NetworkError as e:
            # Cache not initialized – we'll try force_refresh below or fail cleanly
            if "not initialized" in str(e):
                logger.info(
                    f"beacon_get_code_snippet: cache not initialized; will attempt force_refresh"
                )
            else:
                raise

        # If node not found in the current snapshot, rely on prefix matching only.
        # We deliberately avoid triggering a fresh /nodes-export here because
        # automatic refresh is disabled by design; Dan prefers explicit cache
        # refresh via the workflowy_refresh_nodes_export_cache tool.
        if beacon_node_id not in nodes_by_id:
            if not nodes_by_id:
                # No snapshot available at all; surface the same guidance as
                # export_nodes_impl rather than attempting an implicit refresh.
                raise NetworkError(
                    "nodes-export cache is not initialized; run "
                    "workflowy_refresh_nodes_export_cache from the UUID widget."
                )
            logger.info(
                f"beacon_get_code_snippet: {beacon_node_id!r} not in cached /nodes-export; "
                "will rely on prefix matching only (no automatic refresh)"
            )
            # nodes_by_id remains as-is; prefix matching below may still succeed
            # if the caller supplied a truncated or slightly corrupted UUID.

        beacon_node = nodes_by_id.get(beacon_node_id)

        # UUID hallucination tolerance: if exact match fails, resolve via the
        # SHARED Layer-1 UUID primitive (resolve_uuid_like_node_handle, which
        # wraps the same prefix kernel the anchor tools and SCRY use). A UNIQUE
        # prefix match is adopted silently. An AMBIGUOUS prefix ([ap:G5C9BX])
        # is a LOUD 'did you mean?' -- the kernel's {uuid, name} candidate list
        # is rendered into the error message and attached to the exception, so
        # the caller self-corrects in one step; it is NEVER silently picked and
        # NEVER masked as a generic not-found (upstream, the shared snippet
        # body detects the ambiguity by the attached candidates and does not
        # run its symbol fallback for it -- the same stop-on-ambiguity
        # invariant Layer 3 enforces).
        if not beacon_node:
            # Archive Reads U2 (Axiom 12): this is a BEACON front -- the
            # UUID leg is pinned to the LIVE universe so an archived id can
            # never answer here (and never fires the fallback gate's
            # pointless re-run); a miss keeps today's not-found.
            _handle = resolve_uuid_like_node_handle(
                beacon_node_id, nodes_by_id, universe="live"
            )
            _resolved = _handle.get("resolved_uuid")
            if _resolved:
                beacon_node = nodes_by_id.get(_resolved)
                logger.info(
                    f"beacon_get_code_snippet: UUID prefix match {beacon_node_id!r} → {_resolved}"
                )
            elif _handle.get("candidates"):
                _candidates = _handle.get("candidates") or []
                _lines = [
                    f"Node handle {beacon_node_id!r} is AMBIGUOUS: {len(_candidates)} nodes share its "
                    f"longest UUID prefix (first {_handle.get('matched_prefix_len')} character(s)). "
                    "Pick one and pass its FULL UUID -- did you mean:",
                ]
                for _c in _candidates:
                    _nm = _c.get("name") or "(no name)"
                    _lines.append(f"  - {_c.get('uuid')}  -->  {_nm}")
                _truncated = int(_handle.get("truncated") or 0)
                if _truncated:
                    _lines.append(
                        f"  ... ({_truncated} more prefix match(es) omitted; refine the UUID.)"
                    )
                _ambiguous = NetworkError("\n".join(_lines))
                _ambiguous.candidates = _candidates  # type: ignore[attr-defined]
                raise _ambiguous

        if not beacon_node:
            raise NetworkError(
                f"Node {beacon_node_id!r} not found in /nodes-export snapshot (tried prefix matching)"
            )

        # Resolution done (Layer 1): beacon_node is the resolved node. Hand off
        # to the Layer-4 extraction method, which owns the canonical-UUID start,
        # the ancestor walk -> enclosing FILE (Path:) resolve, and the
        # language-specific snippet. beacon_get_code_snippet is now L1 + L4.
        # Layer-4 extraction reads and parses the source file synchronously:
        # run it OFF THE EVENT LOOP (NBBW follow-up) on a private loop in a
        # worker thread. Pure read; nothing to finish on cancellation.
        return await asyncio.to_thread(
            asyncio.run,
            self.get_code_snippet_for_resolved_node(
                beacon_node_id, beacon_node, nodes_by_id, context
            ),
        )

    # @beacon[
    #   id=note-sessions@get_code_snippet_for_resolved_node,
    #   slice_labels=nexus-md-header-path,ra-snippet-range,ra-reconcile,ra-read-text-snippet,nexus-path-resolution-logic,
    #   kind=ast,
    #   comment=LAYER-4 resolved-node extraction only: scoped BEACON headers and current U03 anchor/witness feed the single source reader; the same-name ordinal is computed only for Markdown while AST twin evidence stays intact. Own windows strategy findings and typed failures retain resolved identity; no cache reload or handle retry.,
    # ]
    @resolved_snippet_errors
    async def get_code_snippet_for_resolved_node(
        self,
        beacon_node_id: str,
        beacon_node: dict[str, Any],
        nodes_by_id: dict[str, dict[str, Any]],
        context: int = 10,
    ) -> dict[str, Any]:
        """Extract a code snippet for an ALREADY-RESOLVED Cartographer node.

        Layer-4 of the handle-resolution architecture: the back half of the
        old beacon_get_code_snippet, operating on a node the caller has
        already resolved (via Layer 1). Owns the ancestor walk to the FILE
        node, path resolution, and language-specific snippet extraction; it
        performs NO UUID/handle resolution itself.

        Header/result/error adapters delegate to beacon_snippet; a failure here
        is after identity resolution, never permission to retry the UUID text.
        Only Markdown consumes a same-name ordinal; AST twin evidence is unchanged.

        Args:
            beacon_node_id: the ORIGINAL caller-supplied handle, used only for
                provenance and error framing (so messages read as before).
            beacon_node: the resolved node dict (from Layer 1).
            nodes_by_id: the SAME /nodes-export map used to resolve (no reload).
            context: lines of context around the snippet.
        """
        logger = _ClientLogger()

        # Helper: derive a quick-and-dirty search token from a Cartographer node name.
        def _derive_search_text_from_node_name(raw_name: str) -> str:
            if not raw_name:
                return ""
            name = str(raw_name).strip()
            if not name:
                return ""

            # Drop trailing tags like "#model-forward" or "#docs-intro".
            tokens = name.split()
            while tokens and (str(tokens[-1]).startswith("#") or str(tokens[-1]).startswith("🔱")):
                tokens.pop()
            core = " ".join(tokens).strip()
            if not core:
                core = name  # fall back to full name if everything looked like a tag

            # Strip leading non-alphanumeric / decoration (emoji, bullets, etc.).
            i = 0
            while i < len(core) and not (core[i].isalnum() or core[i] in {"_", "$"}):
                i += 1
            core = core[i:].lstrip()
            return core

        # Helper: heuristic snippet around first occurrence of search_text.
        def _heuristic_snippet_for_node(lines_local: list[str], search_text: str, ctx: int) -> tuple[int, int, list[str]]:
            if not search_text:
                raise RuntimeError("Empty search text for heuristic snippet lookup")

            anchor: int | None = None
            for idx, line in enumerate(lines_local, start=1):
                if search_text in line:
                    anchor = idx
                    break

            if anchor is None:
                raise RuntimeError(
                    f"Search token {search_text!r} not found in file {file_path!r}"
                )

            lo = max(1, anchor - ctx)
            hi = min(len(lines_local), anchor + ctx)
            return lo, hi, lines_local

        start_uuid = (
            str(beacon_node.get("id")) if beacon_node and beacon_node.get("id") else beacon_node_id
        )

        node_name = str(beacon_node.get("name") or "").strip()

        # Step 2: Parse beacon note for id and kind (if present)
        note = beacon_node.get("note") or beacon_node.get("no") or ""
        beacon_id, kind, has_beacon_metadata = snippet_note_identity(note)

        # Step 3: Walk ancestors to find FILE node with Path: ... in its note
        logger.info(
            f"beacon_get_code_snippet: starting FILE ancestor search from {start_uuid!r}"
        )
        current_id = start_uuid
        visited: set[str] = set()
        file_node: dict[str, Any] | None = None

        while current_id and current_id not in visited:
            visited.add(current_id)
            node = nodes_by_id.get(current_id)
            if not node:
                logger.warning(
                    f"beacon_get_code_snippet: node {current_id!r} missing from nodes_by_id during ancestor walk"
                )
                break

            n_note = node.get("note") or node.get("no") or ""
            node_name_dbg = str(node.get("name") or "").strip()
            note_preview = ""
            first_line = ""
            if isinstance(n_note, str):
                lines_local = n_note.splitlines()
                if lines_local:
                    first_line = lines_local[0].strip()
                    note_preview = "\n".join(lines_local[:2])
            has_path_header = first_line.startswith("Path:") or first_line.startswith("Root:")
            logger.debug(
                f"beacon_get_code_snippet: visit node={current_id!r} name={node_name_dbg!r} "
                f"has_Path={has_path_header} note_preview={note_preview!r}"
            )

            if has_path_header:
                # Heuristic: FILE nodes created by Cartographer store the
                # local path on the first line as "Path: E:\\...".
                file_node = node
                break

            parent_id = node.get("parent_id") or node.get("parentId")
            current_id = str(parent_id) if parent_id else None

        if not file_node:
            logger.error(
                "beacon_get_code_snippet: no ancestor FILE node with 'Path:' "
                f"for {beacon_node_id!r}; visited_chain={list(visited)}"
            )
            raise NetworkError(
                "Could not find ancestor FILE node with 'Path:' note for "
                f"node {beacon_node_id!r}"
            )

        file_note = file_node.get("note") or file_node.get("no") or ""

        file_id = str(file_node.get("id") or "")
        if not file_id:
            raise NetworkError(
                f"beacon_get_code_snippet: enclosing FILE node missing id for {beacon_node_id!r}"
            )

        # Resolve possibly-relative Path:/Root: to an on-disk absolute path.
        # This is required for portability once Path: becomes relative.
        try:
            resolved = resolve_cartographer_path_from_node(
                node_id=file_id,
                nodes_by_id=nodes_by_id,
            )
            file_path = str(resolved.get("abs_path") or "")
        except Exception as e:  # noqa: BLE001
            raise NetworkError(
                "beacon_get_code_snippet: failed to resolve FILE Path:/Root: to absolute path "
                f"for file_node_id={file_id}: {e}"
            ) from e

        if not file_path:
            raise NetworkError(
                f"beacon_get_code_snippet: resolved empty file_path for file_node_id={file_id}"
            )

        if not os.path.exists(file_path):
            raise mark_snippet_error(NetworkError(
                "beacon_get_code_snippet: resolved file_path does not exist on disk: "
                f"{file_path!r} (file_node_id={file_id})"
            ), file_path=file_path, beacon_id=beacon_id)

        # Step 4A: Beacon-aware snippet (AST/span) using helper module
        # A beacon heading now has the same heading authority inside the source
        # reader, while retaining its own metadata. Plain MD_PATH stays below.
        if has_beacon_metadata:
            try:
                import importlib

                # Resolve project_root similarly to refresh_file_node_beacons so that
                # beacon_obtain_code_snippet.py can live at the project root alongside
                # nexus_map_codebase.py.
                client_dir = os.path.dirname(os.path.abspath(__file__))
                wf_mcp_dir = os.path.dirname(client_dir)
                mcp_servers_dir = os.path.dirname(wf_mcp_dir)
                project_root = os.path.dirname(mcp_servers_dir)
                if project_root not in sys.path:
                    sys.path.insert(0, project_root)

                bos = importlib.import_module("beacon_obtain_code_snippet")
            except Exception as e:  # noqa: BLE001
                raise NetworkError(
                    "Could not import beacon_obtain_code_snippet module; "
                    "ensure it resides at the project root alongside nexus_map_codebase.py. "
                    f"Underlying error: {e}"
                ) from e

            try:
                snippet_result = bos.get_snippet_data(  # type: ignore[attr-defined]
                    file_path, beacon_id or "", context,
                    target=snippet_target(note, nodes_by_id, beacon_node,
                                          _compute_same_name_sibling_ordinal(nodes_by_id, beacon_node)
                                          if _BEACON_LANGUAGE_BY_EXT.get(Path(file_path).suffix.lower()) == "markdown"
                                          else None))
            except Exception as e:  # noqa: BLE001
                raise mark_snippet_error(NetworkError(
                    f"Failed to obtain snippet for beacon id {beacon_id!r} in file {file_path!r}: {e}"
                ), file_path=file_path, beacon_id=beacon_id, cause=e) from e

            # Unpack the tuple from helper: prefer enriched 7-tuple but support legacy 6-tuple.
            if isinstance(snippet_result, tuple) and len(snippet_result) == 7:
                start, end, lines, core_start, core_end, beacon_line, metadata = snippet_result
            elif isinstance(snippet_result, tuple) and len(snippet_result) == 6:
                start, end, lines, core_start, core_end, beacon_line = snippet_result
                metadata = {
                    "resolution_strategy": "beacon",
                    "confidence": 1.0,
                    "ambiguity": "none",
                    "candidates": None,
                }
            else:
                # Legacy fallback (shouldn't happen with updated helper)
                start, end, lines = snippet_result[:3]  # type: ignore[misc]
                core_start, core_end = start, end
                beacon_line = start
                metadata = {
                    "resolution_strategy": "beacon",
                    "confidence": 1.0,
                    "ambiguity": "none",
                    "candidates": None,
                }

            snippet_text = "\n".join(lines[start - 1 : end]) if lines else ""
            return {
                "success": True,
                "file_path": file_path,
                "beacon_node_id": beacon_node_id,
                "beacon_id": beacon_id,
                "kind": kind,
                "start_line": start,
                "end_line": end,
                "core_start_line": core_start,
                "core_end_line": core_end,
                "beacon_line": beacon_line,
                "snippet": snippet_text,
                "file_lines": lines,
                "resolution_strategy": metadata.get("resolution_strategy"),
                "confidence": metadata.get("confidence"),
                "ambiguity": metadata.get("ambiguity"),
                "candidates": metadata.get("candidates"),
                **snippet_metadata_projection(metadata),
            }

        # Step 4B: Non-beacon Cartographer node – resolve via AST_QUALNAME when available
        ext = Path(file_path).suffix.lower()

        # For Python AST nodes, prefer AST_QUALNAME when present; otherwise fall through
        # to text-like file handling below.
        if ext == ".py":
            ast_qualname: str | None = None
            if isinstance(note, str):
                for line in note.splitlines():
                    stripped = line.strip()
                    if stripped.startswith("AST_QUALNAME:"):
                        ast_qualname = stripped.split(":", 1)[1].strip()
                        break

            if ast_qualname:
                try:
                    import importlib

                    client_dir = os.path.dirname(os.path.abspath(__file__))
                    wf_mcp_dir = os.path.dirname(client_dir)
                    mcp_servers_dir = os.path.dirname(wf_mcp_dir)
                    project_root = os.path.dirname(mcp_servers_dir)
                    if project_root not in sys.path:
                        sys.path.insert(0, project_root)

                    bos = importlib.import_module("beacon_obtain_code_snippet")
                except Exception as e:  # noqa: BLE001
                    raise NetworkError(
                        "Could not import beacon_obtain_code_snippet module for AST_QUALNAME-based "
                        f"resolution; underlying error: {e}"
                    ) from e

                try:
                    snippet_result = bos.get_snippet_for_ast_qualname(  # type: ignore[attr-defined]
                        file_path,
                        ast_qualname,
                        context,
                    )
                except Exception as e:  # noqa: BLE001
                    raise mark_snippet_error(NetworkError(
                        f"Failed to obtain AST_QUALNAME-based snippet for node {beacon_node_id!r} "
                        f"in file {file_path!r}: {e}"
                    ), file_path=file_path, beacon_id=ast_qualname, cause=e) from e

                if isinstance(snippet_result, tuple) and len(snippet_result) == 7:
                    start, end, lines, core_start, core_end, beacon_line, metadata = snippet_result
                else:
                    # Extremely unlikely; enforce explicit error rather than guessing.
                    raise NetworkError(
                        "get_snippet_for_ast_qualname returned unexpected shape; "
                        "expected 7-tuple."
                    )

                snippet_text = "\n".join(lines[start - 1 : end]) if lines else ""

                return {
                    "success": True,
                    "file_path": file_path,
                    "beacon_node_id": beacon_node_id,
                    "beacon_id": ast_qualname,
                    "kind": "node",
                    "start_line": start,
                    "end_line": end,
                    "core_start_line": core_start,
                    "core_end_line": core_end,
                    "beacon_line": beacon_line,
                    "snippet": snippet_text,
                    "file_lines": lines,
                    "resolution_strategy": metadata.get("resolution_strategy"),
                    "confidence": metadata.get("confidence"),
                    "ambiguity": metadata.get("ambiguity"),
                    "candidates": metadata.get("candidates"),
                    **snippet_metadata_projection(metadata),
                }

        # @beacon[
        #   id=carto-js-ts@js_ts_ast_qualname_resolution,
        #   slice_labels=carto-js-ts,ra-snippet-range,ra-read-text-snippet,
        #   kind=span,
        #   comment=JS/TS AST_QUALNAME resolution - mirrors Python AST_QUALNAME handling for JS/TS files,
        # ]
        # For JS/TS AST nodes, prefer AST_QUALNAME when present; otherwise fall through
        # to text-like file handling below.
        if ext in {".js", ".jsx", ".ts", ".tsx"}:
            ast_qualname: str | None = None
            if isinstance(note, str):
                for line in note.splitlines():
                    stripped = line.strip()
                    if stripped.startswith("AST_QUALNAME:"):
                        ast_qualname = stripped.split(":", 1)[1].strip()
                        break

            if ast_qualname:
                try:
                    import importlib

                    client_dir = os.path.dirname(os.path.abspath(__file__))
                    wf_mcp_dir = os.path.dirname(client_dir)
                    mcp_servers_dir = os.path.dirname(wf_mcp_dir)
                    project_root = os.path.dirname(mcp_servers_dir)
                    if project_root not in sys.path:
                        sys.path.insert(0, project_root)

                    bos = importlib.import_module("beacon_obtain_code_snippet")
                except Exception as e:  # noqa: BLE001
                    raise NetworkError(
                        "Could not import beacon_obtain_code_snippet module for JS/TS AST_QUALNAME-based "
                        f"resolution; underlying error: {e}"
                    ) from e

                try:
                    snippet_result = bos.get_snippet_for_ast_qualname_js_ts(  # type: ignore[attr-defined]
                        file_path,
                        ast_qualname,
                        context,
                    )
                except Exception as e:  # noqa: BLE001
                    raise mark_snippet_error(NetworkError(
                        f"Failed to obtain JS/TS AST_QUALNAME-based snippet for node {beacon_node_id!r} "
                        f"in file {file_path!r}: {e}"
                    ), file_path=file_path, beacon_id=ast_qualname, cause=e) from e

                if isinstance(snippet_result, tuple) and len(snippet_result) == 7:
                    start, end, lines, core_start, core_end, beacon_line, metadata = snippet_result
                else:
                    # Extremely unlikely; enforce explicit error rather than guessing.
                    raise NetworkError(
                        "get_snippet_for_ast_qualname_js_ts returned unexpected shape; "
                        "expected 7-tuple."
                    )

                snippet_text = "\n".join(lines[start - 1 : end]) if lines else ""

                return {
                    "success": True,
                    "file_path": file_path,
                    "beacon_node_id": beacon_node_id,
                    "beacon_id": ast_qualname,
                    "kind": "node",
                    "start_line": start,
                    "end_line": end,
                    "core_start_line": core_start,
                    "core_end_line": core_end,
                    "beacon_line": beacon_line,
                    "snippet": snippet_text,
                    "file_lines": lines,
                    "resolution_strategy": metadata.get("resolution_strategy"),
                    "confidence": metadata.get("confidence"),
                    "ambiguity": metadata.get("ambiguity"),
                    "candidates": metadata.get("candidates"),
                    **snippet_metadata_projection(metadata),
                }

        # For Vue script AST nodes, prefer AST_QUALNAME when present.
        if ext == ".vue":
            ast_qualname: str | None = None
            if isinstance(note, str):
                for line in note.splitlines():
                    stripped = line.strip()
                    if stripped.startswith("AST_QUALNAME:"):
                        ast_qualname = stripped.split(":", 1)[1].strip()
                        break

            if ast_qualname:
                try:
                    import importlib

                    client_dir = os.path.dirname(os.path.abspath(__file__))
                    wf_mcp_dir = os.path.dirname(client_dir)
                    mcp_servers_dir = os.path.dirname(wf_mcp_dir)
                    project_root = os.path.dirname(mcp_servers_dir)
                    if project_root not in sys.path:
                        sys.path.insert(0, project_root)

                    bos = importlib.import_module("beacon_obtain_code_snippet")
                except Exception as e:  # noqa: BLE001
                    raise NetworkError(
                        "Could not import beacon_obtain_code_snippet module for Vue AST_QUALNAME-based "
                        f"resolution; underlying error: {e}"
                    ) from e

                try:
                    snippet_result = bos.get_snippet_for_ast_qualname_vue(  # type: ignore[attr-defined]
                        file_path,
                        ast_qualname,
                        context,
                    )
                except Exception as e:  # noqa: BLE001
                    raise mark_snippet_error(NetworkError(
                        f"Failed to obtain Vue AST_QUALNAME-based snippet for node {beacon_node_id!r} "
                        f"in file {file_path!r}: {e}"
                    ), file_path=file_path, beacon_id=ast_qualname, cause=e) from e

                if isinstance(snippet_result, tuple) and len(snippet_result) == 7:
                    start, end, lines, core_start, core_end, beacon_line, metadata = snippet_result
                else:
                    raise NetworkError(
                        "get_snippet_for_ast_qualname_vue returned unexpected shape; expected 7-tuple."
                    )

                snippet_text = "\n".join(lines[start - 1 : end]) if lines else ""

                return {
                    "success": True,
                    "file_path": file_path,
                    "beacon_node_id": beacon_node_id,
                    "beacon_id": ast_qualname,
                    "kind": "node",
                    "start_line": start,
                    "end_line": end,
                    "core_start_line": core_start,
                    "core_end_line": core_end,
                    "beacon_line": beacon_line,
                    "snippet": snippet_text,
                    "file_lines": lines,
                    "resolution_strategy": metadata.get("resolution_strategy"),
                    "confidence": metadata.get("confidence"),
                    "ambiguity": metadata.get("ambiguity"),
                    "candidates": metadata.get("candidates"),
                    **snippet_metadata_projection(metadata),
                }

        # For Markdown heading nodes, prefer MD_PATH when present; otherwise fall through
        # to text-like file handling below.
        if ext in {".md", ".markdown"}:
            md_path_lines: list[str] = []
            if isinstance(note, str):
                in_block = False
                for line in note.splitlines():
                    stripped = line.strip()
                    if not in_block:
                        if stripped.startswith("MD_PATH:"):
                            in_block = True
                            continue
                    else:
                        if stripped == "---":
                            break
                        if stripped:
                            md_path_lines.append(stripped)

            if md_path_lines:
                try:
                    import importlib

                    client_dir = os.path.dirname(os.path.abspath(__file__))
                    wf_mcp_dir = os.path.dirname(client_dir)
                    mcp_servers_dir = os.path.dirname(wf_mcp_dir)
                    project_root = os.path.dirname(mcp_servers_dir)
                    if project_root not in sys.path:
                        sys.path.insert(0, project_root)

                    bos = importlib.import_module("beacon_obtain_code_snippet")
                except Exception as e:  # noqa: BLE001
                    raise NetworkError(
                        "Could not import beacon_obtain_code_snippet module for MD_PATH-based "
                        f"resolution; underlying error: {e}"
                    ) from e

                # Option C duplicate-sibling disambiguation: MD_PATH is a
                # semantic path, NOT unique (two sibling headings under one
                # parent may share the same text, e.g. two '## Dump Bay'). We
                # started from a concrete Workflowy UUID, so compute THIS node's
                # 1-based ordinal among same-name siblings under the same
                # parent, ordered by the cache 'priority' field (the canonical
                # Workflowy order; raw JSON order is NOT reliable). That ordinal
                # equals the disk document-order occurrence, so we pass it to
                # the resolver to pick the exact duplicate instead of failing.
                md_occurrence = _compute_same_name_sibling_ordinal(
                    nodes_by_id, beacon_node
                )
                try:
                    snippet_result = bos.get_snippet_for_md_path(  # type: ignore[attr-defined]
                        file_path,
                        md_path_lines,
                        context,
                        occurrence=md_occurrence,
                    )
                except Exception as e:  # noqa: BLE001
                    # If the resolver raised an AmbiguousMdPathError, propagate
                    # its structured candidate list so the F9 handler / UI can
                    # present a picker rather than silently guessing.
                    amb_candidates = getattr(e, "candidates", None)
                    if amb_candidates is not None:
                        raise mark_snippet_error(AmbiguousMarkdownNodeError(
                            str(e),
                            file_path=file_path,
                            candidates=amb_candidates,
                        ), file_path=file_path, beacon_id=" | ".join(md_path_lines), cause=e) from e
                    raise mark_snippet_error(NetworkError(
                        f"Failed to obtain MD_PATH-based snippet for node {beacon_node_id!r} "
                        f"in file {file_path!r}: {e}"
                    ), file_path=file_path, beacon_id=" | ".join(md_path_lines), cause=e) from e

                if isinstance(snippet_result, tuple) and len(snippet_result) == 7:
                    start, end, lines, core_start, core_end, beacon_line, metadata = snippet_result
                else:
                    raise NetworkError(
                        "get_snippet_for_md_path returned unexpected shape; expected 7-tuple."
                    )

                snippet_text = "\n".join(lines[start - 1 : end]) if lines else ""

                return {
                    "success": True,
                    "file_path": file_path,
                    "beacon_node_id": beacon_node_id,
                    # Represent the MD_PATH in a compact single-line form for debugging.
                    "beacon_id": " | ".join(md_path_lines),
                    "kind": "node",
                    "start_line": start,
                    "end_line": end,
                    "core_start_line": core_start,
                    "core_end_line": core_end,
                    "beacon_line": beacon_line,
                    "snippet": snippet_text,
                    "file_lines": lines,
                    "resolution_strategy": metadata.get("resolution_strategy"),
                    "confidence": metadata.get("confidence"),
                    "ambiguity": metadata.get("ambiguity"),
                    "candidates": metadata.get("candidates"),
                    **snippet_metadata_projection(metadata),
                }

        # For nodes without AST/MD_PATH metadata, fall back to a file-level snippet
        # for text-like files. This behaves like a targeted read_file() using the
        # node's name as an anchor when possible.
        TEXT_EXTS = {
            ".py",
            ".md",
            ".markdown",
            ".txt",
            ".json",
            ".yaml",
            ".yml",
            ".toml",
            ".ini",
            ".cfg",
            ".sql",
            ".sh",
            ".ps1",
            ".bat",
            ".js",
            ".ts",
            ".tsx",
            ".vue",
            ".css",
            ".html",
            ".c",
            ".h",
            ".hpp",
            ".hh",
            ".hxx",
            ".cpp",
            ".cc",
            ".cxx",
        }
        base_name = Path(file_path).name
        is_text_like = ext in TEXT_EXTS or (
            ext == "" and base_name in {"Dockerfile", "dockerfile", "Makefile", "makefile"}
        )
        if is_text_like:
            try:
                from beacon_obtain_code_snippet import _read_snippet_snapshot, _snippet_lines
                source_snapshot = _read_snippet_snapshot(file_path, base_name)
                file_lines = _snippet_lines(source_snapshot, "markdown" if ext in {".md", ".markdown"} else "text")
            except Exception as exc:
                raise mark_snippet_error(NetworkError(f"Failed to read source file {file_path!r}: {exc}"),
                                         file_path=file_path, beacon_id=base_name, cause=exc) from exc
            lines: list[str] = []
            start = end = 0
            strategy = "file_top"
            search_text = _derive_search_text_from_node_name(node_name)
            # [ap:803VZI] a FILE node read as a file spans the WHOLE file even
            # when the file names itself (a module docstring on line 1 is
            # typical): for a FILE node the derived search token IS the
            # basename, so the anchored search below finds it and collapses
            # the span (beacon.snippet passes context=0, so a self-naming
            # 3545-line file read as one line). Skip the anchor heuristic --
            # take the whole-file file_top path -- when the resolved node IS
            # the enclosing FILE node, or when the token equals the file's
            # basename.
            resolved_is_file_node = bool(start_uuid) and start_uuid == file_id
            token_is_file_basename = bool(search_text) and search_text == base_name
            if search_text and not (resolved_is_file_node or token_is_file_basename):
                try:
                    start, end, lines = _heuristic_snippet_for_node(
                        file_lines,
                        search_text,
                        context,
                    )
                    strategy = "file_anchor_search"
                except Exception:  # noqa: BLE001
                    # Fall through to top-of-file snippet
                    lines = []
            if not lines:
                lines = file_lines
                start = 1
                end = min(len(lines), max(1, context * 2))
                strategy = "file_top"
            snippet_text = "\n".join(lines[start - 1 : end]) if lines else ""
            return {
                "success": True,
                "file_path": file_path,
                "beacon_node_id": beacon_node_id,
                "beacon_id": Path(file_path).name,
                "kind": "file",
                "start_line": start,
                "end_line": end,
                "core_start_line": start,
                # U01: a whole-file read (file_top) spans the WHOLE file, so
                # the render layer can number and guard it correctly; the
                # anchored-search span keeps its discovered end.
                "core_end_line": len(lines) if strategy == "file_top" else end,
                "beacon_line": start,
                "snippet": snippet_text,
                "file_lines": lines,
                "resolution_strategy": strategy,
                "confidence": 0.7,
                "ambiguity": "none",
                "candidates": None,
                "observed": {"canonical_file": source_snapshot.canonical_path,
                             "file_sha256": source_snapshot.sha256, "had_bom": source_snapshot.had_bom},
            }

        # Non-text: still require explicit metadata
        raise NetworkError(
            "Non-beacon snippet resolution is only implemented for Python AST "
            "nodes with AST_QUALNAME, Markdown nodes with MD_PATH, or text-like files; "
            f"node {beacon_node_id!r} is in file {file_path!r} "
            f"with extension {ext!r}."
        )

    # @beacon[
    #   id=auto-beacon@WorkFlowyClientNexus.read_text_snippet_by_symbol-ozt9,
    #   role=⚡ read_text_snippet_by_symbol(self, file_path, symbol: str, symbol_kind: str, context: int, *, return_candidates_only, suppress_tags, scope_root_ids),
    #   slice_labels=nexus-md-header-path,ra-snippet-range,ra-reconcile,ra-read-text-snippet,nexus-path-resolution-logic,handle-resolution,
    #   kind=ast,
    # ]
    async def read_text_snippet_by_symbol(
        self,
        file_path: str | None,
        symbol: str,
        symbol_kind: str = "auto",
        context: int = 10,
        *,
        return_candidates_only: bool = False,
        suppress_tags: "list[str] | None" = None,
        scope_root_ids: "list[str] | None" = None,
    ) -> dict[str, Any]:
        """Resolve a snippet by optional file path/name and symbol.

        ``suppress_tags`` (keyword-only): the live global-suppression list
        (``f8_global_never_expand_tags``, e.g. ``['wfy-suppress']``). Every
        candidate with that tag on itself or an ancestor is DROPPED from the
        final candidate set BEFORE the 0/1/N decision (Dan's ruling: symbol
        resolution ignores suppressed subtrees), so a suppressed duplicate
        never makes a symbol ambiguous. ``None``/empty filters nothing.

        ``scope_root_ids`` (keyword-only, [ap:WB323O]): resolved root UUIDs
        limiting symbol resolution to candidates at-or-beneath any of them
        (equality counts), applied AFTER suppression and BEFORE the 0/1/N
        decision -- the same descendant-of-any-root gate render_symbols
        applies. A symbol matched only outside the scope raises a not-found
        naming the scope; the candidates-only record carries
        ``scope_filtered_count`` for what the scope dropped. ``None``/empty
        scopes nothing. Callers resolve handles to UUIDs first (the beacon
        fronts use ``_resolve_beacon_scope_roots``); the engine takes UUIDs
        only.

        ``return_candidates_only`` (internal, keyword-only): when True, the
        method runs the IDENTICAL resolution pipeline (steps 1-6) but STOPS at
        the moment ``union_ids`` is known and returns a structured candidate
        list instead of reading any source bytes. This is the shared engine
        behind ``read_uuid_from_symbol`` (which returns the resolved UUID(s)
        rather than a snippet). The snippet path (the default,
        ``return_candidates_only=False``) is byte-for-byte unchanged -- the new
        branch only fires when the flag is explicitly set, so there is zero
        duplication of the ~250-line resolver and zero risk to the snippet
        behavior. The returned shape is::

            {
              "success": True,
              "match_count": int,            # 0, 1, or N
              "resolved_symbol": str,
              "resolved_symbol_kind": str,   # normalized kind actually used
              "resolved_symbol_kind_input": str,
              "candidates": [                # length == match_count
                {
                  "uuid": str,
                  "name": str,
                  "file_path": str | None,
                  "ast_qualname": str | None,
                  "line": int | None,
                  "via": [str, ...],         # which strategy bucket(s) matched
                },
                ...
              ],
              "truncated": int,              # candidates omitted beyond the cap (N case)
            }

        match_count==0 returns an empty candidate list (no exception is raised
        in candidates-only mode -- the caller decides how to message "no
        match"). match_count>=1 returns one descriptor per resolved node, using
        the SAME per-candidate descriptor builder the ambiguity report uses, so
        a single match and one row of a multi-match report are byte-identical.

        Standard (snippet) docstring follows.

        This is a handle-based companion to beacon_get_code_snippet/read_text_snippet
        that avoids requiring the caller to supply a Workflowy UUID. It works by:

        This is a handle-based companion to beacon_get_code_snippet/read_text_snippet
        that avoids requiring the caller to supply a Workflowy UUID. It works by:

        1. Loading the cached /nodes-export snapshot (refreshing once on demand).
        2. Locating Cartographer FILE nodes via their Path:/Root: note header.
        3. Optionally restricting the search to a single FILE based on `file_path`
           (full path or basename); otherwise searching all FILE nodes.
        4. Within the chosen FILE subtree(s), attempting to match `symbol` as:

           - Beacon id or role (BEACON blocks in the note),
           - AST_QUALNAME (Python/JS/TS AST nodes),
           - Normalized node name (function/method/heading name).

        5. If exactly one node matches across the requested symbol kinds, delegating
           to beacon_get_code_snippet(...) using that node's UUID and returning its
           full result dict, including `snippet`.

        If zero or multiple matches are found, a NetworkError is raised describing
        the mismatch/ambiguity so the caller can refine `file_path` or `symbol`.
        """
        logger = _ClientLogger()

        symbol = (symbol or "").strip()
        if not symbol:
            raise NetworkError("read_text_snippet_by_symbol: symbol must be a non-empty string")

        # 1) Load /nodes-export snapshot (cached if available).  The symbol
        # legs read the LIVE list only (Archive Reads §4.8).
        all_nodes = await _live_nodes_for_symbol_legs(self)

        # 2-6) Resolve OFF THE EVENT LOOP (NBBW follow-up) through the ONE
        # pipeline, over the per-cache-generation symbol index.
        outcome = await asyncio.to_thread(
            _resolve_symbol_candidates_sync,
            all_nodes,
            file_path,
            symbol,
            symbol_kind,
            return_candidates_only=return_candidates_only,
            suppress_tags=suppress_tags,
            scope_root_ids=scope_root_ids,
        )
        if return_candidates_only:
            return outcome
        _resolved, target_id, nodes_by_id, requested_symbol_kind, node_to_file_path = outcome
        logger.info(
            "read_text_snippet_by_symbol: resolved symbol %r (kind=%r) to node %s",
            symbol,
            requested_symbol_kind,
            target_id,
        )

        # 7) The symbol is already resolved to a concrete node UUID (target_id),
        # and we ALREADY hold the /nodes-export map (nodes_by_id, loaded above at
        # step 1) plus the node dict. So we skip Layer-1 re-resolution and the
        # redundant cache reload that calling beacon_get_code_snippet(target_id)
        # would incur -- we go STRAIGHT to Layer-4 extraction. This is precisely
        # the shape Commit 2 formalized: extraction from an already-resolved
        # node. (Falls back to a bare {} node dict defensively; the ancestor
        # walk in L4 keys off nodes_by_id by id anyway.)
        # Layer-4 extraction (synchronous file read + parse) OFF THE EVENT LOOP.
        result = await asyncio.to_thread(
            asyncio.run,
            self.get_code_snippet_for_resolved_node(
                target_id,
                nodes_by_id.get(target_id) or {"id": target_id},
                nodes_by_id,
                context,
            ),
        )

        if not isinstance(result, dict) or not result.get("success"):
            raise NetworkError(
                "read_text_snippet_by_symbol: snippet extraction failed for node "
                f"{target_id!r} (symbol={symbol!r})",
            )

        # Attach resolution metadata for debugging/inspection.
        result.setdefault("resolved_symbol", symbol)
        result.setdefault("resolved_symbol_kind", requested_symbol_kind)
        result.setdefault("resolved_symbol_kind_input", symbol_kind)
        result.setdefault("resolved_node_id", target_id)
        result.setdefault("resolved_file_path", node_to_file_path.get(target_id))

        return result

    # @beacon[
    #   id=auto-beacon@WorkFlowyClientNexus.read_uuid_from_symbol-uuidsym,
    #   role=⚡ read_uuid_from_symbol(self, file_path, symbol: str, symbol_kind: str, *, suppress_tags, scope_root_ids),
    #   slice_labels=nexus-md-header-path,ra-snippet-range,ra-reconcile,ra-read-text-snippet,nexus-path-resolution-logic,handle-resolution,
    #   kind=ast,
    # ]
    async def read_uuid_from_symbol(
        self,
        file_path: str | None,
        symbol: str,
        symbol_kind: str = "auto",
        *,
        suppress_tags: "list[str] | None" = None,
        scope_root_ids: "list[str] | None" = None,
    ) -> dict[str, Any]:
        """Resolve a symbol to its Workflowy UUID(s) WITHOUT reading source.

        ``suppress_tags`` passes straight to the shared engine: candidates under
        a globally suppressed ancestor are dropped before the 0/1/N count.
        ``scope_root_ids`` ([ap:WB323O]) passes straight through as well:
        candidates outside every root are dropped the same way, and a
        scope-only miss carries ``scope_filtered_count`` in the record.

        The UUID-returning twin of ``read_text_snippet_by_symbol``. It runs the
        IDENTICAL resolution pipeline (same FILE-node discovery, HIDE
        CARTOGRAPHER filtering, symbol-variant building, beacon/ast/name scan,
        dotted-tail + contains fallbacks, and the same per-candidate descriptor
        builder used by the ambiguity report), but instead of pinpointing into
        the file and returning source bytes at the final step, it returns the
        resolved node UUID(s) plus per-candidate detail.

        WHY THIS EXISTS: Markdown-mode GLIMPSE (the default) strips UUIDs. The
        documented "re-GLIMPSE in full/UUID mode to harvest UUIDs" workaround
        forces the agent to re-ingest the ENTIRE slice in the bracketed form --
        roughly doubling-to-quintupling the token cost -- just to recover a
        handful of UUIDs out of hundreds of nodes. That is absurdly wasteful
        when the real goal is "I looked at 300 functions in Markdown, I want to
        tag 5 of them, give me just those 5 UUIDs." This tool resolves a single
        symbol straight to its UUID at near-zero token cost.

        Three outcomes (parallel to the snippet tool, but never raising on the
        zero/many cases -- the structured result reports them):
          * NO match  -> ``match_count == 0``, empty ``candidates`` list.
          * ONE match -> ``match_count == 1``, a single-element ``candidates``
            list whose one descriptor carries the UUID (and name / file_path /
            ast_qualname / line / via). Returned in the SAME shape as one row
            of the multi-match disambiguation list.
          * MANY matches -> ``match_count == N`` (>1), one descriptor per
            resolved node -- the same disambiguation detail the snippet tool's
            ambiguity error would have listed, but structured and including
            each UUID.

        Delegates to ``read_text_snippet_by_symbol(..., return_candidates_only=
        True)`` so the resolver is shared verbatim -- there is exactly one
        resolution pipeline in the codebase, and this tool can never drift from
        the snippet tool's matching semantics.
        """
        symbol = (symbol or "").strip()
        if not symbol:
            raise NetworkError("read_uuid_from_symbol: symbol must be a non-empty string")
        return await self.read_text_snippet_by_symbol(
            file_path=file_path,
            symbol=symbol,
            symbol_kind=symbol_kind,
            return_candidates_only=True,
            suppress_tags=suppress_tags,
            scope_root_ids=scope_root_ids,
        )

    # @beacon[
    #   id=note-sessions@WorkFlowyClientNexus.read_uuid_from_anchor_point,
    #   role=⚡ read_uuid_from_anchor_point(self, ap_id: str),
    #   slice_labels=nexus-path-resolution-logic,ra-workflowy-cache,handle-resolution,
    #   kind=ast,
    #   comment=Thin AP-ID client front captures one cache map and awaits its heavy identity facts before the shared exact-core query. Cache-only read-only 0/1/N replies and the empty-input guard are unchanged; no symbol or archive policy fork.,
    # ]
    async def read_uuid_from_anchor_point(self, ap_id: str) -> dict[str, Any]:
        """Resolve an AP-ID handle (``[ap:XXXXXX]``) to its Workflowy UUID(s).

        The pure-Workflowy twin of :meth:`read_uuid_from_symbol`. AP-IDs
        (Mechanical Convention 1) are permanent, human-readable citation
        handles living in a plain Workflowy node NAME with no on-disk backing,
        so the symbol resolver correctly returns zero matches for them; this
        method resolves them instead.

        Delegates VERBATIM to the shared module-level
        :func:`resolve_uuid_from_anchor_point` after loading one cache map and
        awaiting its pinned identity facts, so there is exactly ONE AP-ID resolution
        pipeline in the codebase -- reused by this method, its MCP tool, and
        the forthcoming anchor-point family generalization.

        Returns the resolver's structured shape unchanged::

            {"success": True, "match_count": 0|1|N, "resolved_ap_id": str|None,
             "candidates": [{"uuid": str, "name": str}, ...], "truncated": int}

        Never raises on 0/N (they are reported structurally). A genuinely
        empty ``ap_id`` argument raises, mirroring ``read_uuid_from_symbol``'s
        empty-symbol guard.
        """
        if not (ap_id or "").strip():
            raise NetworkError(
                "read_uuid_from_anchor_point: ap_id must be a non-empty string"
            )
        nodes_by_id = load_nodes_by_id_from_cache(self)
        await prepare_identity_for_read(nodes_by_id)
        return resolve_uuid_from_anchor_point((ap_id or "").strip(), nodes_by_id)

    # @beacon[
    #   id=note-sessions@resolve_node_handle,
    #   slice_labels=ra-workflowy-cache,nexus-path-resolution-logic,ra-read-text-snippet,handle-resolution,
    #   kind=ast,
#   comment=Single Layer-3 UUID AP symbol arbitration loop awaits heavy identity only in a reached UUID/AP leg using its captured map. Family domain order live-first archive phase unique/ambiguous stops self-load degradation lazy symbol suppression and detailed enrichment extras are unchanged; symbols remain live-only.,
# ]
    async def resolve_node_handle(
        self,
        candidate: str,
        nodes_by_id: "dict[str, dict[str, Any]] | None" = None,
        *,
        allow_uuid: bool,
        allow_symbol: bool,
        prefer: str,
        allow_anchor_point: bool = False,
        file_path: "str | None" = None,
        symbol_kind: str = "auto",
        domain_order: "tuple[str, ...] | None" = None,
        symbol_runner: Any = None,
        suppress_tags_provider: Any = None,
        max_candidates: int = 25,
        _with_leg_details: bool = False,
    ) -> dict[str, Any]:
        """Universal boundary resolver: arbitrate a UUID / anchor-point / symbol handle.

        Layer-3 is THE single arbitration implementation, including the
        resolve verbs' identity-record builder. Delegates resolution mechanics.
        ``domain_order`` supplies the family's explicit order as data; absent
        means [prefer] + RESOLUTION_DOMAIN_ORDER. ``symbol_runner`` optionally
        injects the beacon family's async scoped/suppressed symbol leg.
        ``suppress_tags_provider`` (keyword-only, [ap:7ORCPL]): an async
        callable returning the live global-suppression list for the DEFAULT
        symbol leg (used when ``symbol_runner`` is None, e.g. the tag and
        mutator fronts). It is awaited ONLY when the symbol leg actually
        runs -- after the UUID and AP-ID legs came back unresolved -- so a
        UUID- or AP-shaped handle never needs a connected Workflowy tab; the
        returned list drops suppressed candidates before the 0/1/N decision.
        ``_with_leg_details`` exposes raw leg extras and the used map to the
        record builder; ordinary prefer/allow_* callers keep their exact shape.

        Args:
            candidate: the raw handle string (a UUID, a UUID prefix, an AP-ID
                anchor-point handle -- ``[ap:CORE]`` / ``ap:CORE`` / bare
                ``CORE`` -- or a source-code symbol -- function / class /
                AST_QUALNAME / beacon id).
            nodes_by_id: an OPTIONAL already-loaded /nodes-export map for the
                UUID leg. Pass it when the caller already holds the map (no
                double read); OMIT it (None) to have the UUID leg self-load via
                the shared load_nodes_by_id_from_cache(self). Ignored by the
                symbol leg
                (which loads its own cache internally).
            allow_uuid / allow_anchor_point / allow_symbol: which of the THREE
                domains this boundary permits.
            prefer: REQUIRED -- 'uuid', 'anchor_point', or 'symbol'. Names which
                allowed domain runs FIRST. No default on purpose.
            file_path / symbol_kind: forwarded to the symbol engine.

        Precedence (the whole point of this layer):
            * Run the PREFERRED allowed domain first, then the remaining allowed
              domains in the fixed ``RESOLUTION_DOMAIN_ORDER``
              (uuid, anchor_point, symbol).
            * If a domain RESOLVES (unique) or is AMBIGUOUS (>1 candidate), STOP
              and return that -- an ambiguity is a decision the caller must
              surface, not a reason to try another domain and risk a wrong pick.
            * Only if a domain is UNRESOLVED (0 matches) do we fall through to
              the next allowed domain.

        AP-ID is a FIRST-CLASS domain, not a bolted-on afterthought: its
        ``[ap:`` shape is an unambiguous discriminator, so cross-domain
        collisions cannot occur; it sits SECOND in the default order (right
        after uuid) rather than being forced last.

        Returns a unified tri-state dict:
            resolved:   {"success": True, "resolved_uuid": str,
                         "resolved_via": "uuid"|"anchor_point"|"symbol",
                         "input_kind": "exact_uuid"|"uuid_prefix"|
                                       "anchor_point"|"symbol"}
            ambiguous:  {"success": False, "resolved_uuid": None,
                         "candidates": [...],
                         "candidates_via": "uuid"|"anchor_point"|"symbol",
                         "match_count": int, ...kernel/symbol extra fields}
            unresolved: {"success": False, "resolved_uuid": None,
                         "candidates": None}

        Raises:
            ValueError on a contradictory flag combination (nothing allowed, or
            ``prefer`` names a disallowed domain).
        """
        # THREE domains, gated + preference-ordered by the fixed order below.
        # (RESOLUTION_DOMAIN_ORDER: the single source of truth for the
        # non-preferred fall-through order; AP-ID sits SECOND, not last.)
        allowed = {
            "uuid": allow_uuid,
            "anchor_point": allow_anchor_point,
            "symbol": allow_symbol,
        }
        if not any(allowed.values()):
            raise ValueError(
                "resolve_node_handle: at least one of allow_uuid / "
                "allow_anchor_point / allow_symbol must be True."
            )
        if prefer not in RESOLUTION_DOMAIN_ORDER:
            raise ValueError(
                "resolve_node_handle: prefer must be one of "
                f"{RESOLUTION_DOMAIN_ORDER}, got {prefer!r}."
            )
        if not allowed.get(prefer):
            raise ValueError(
                f"resolve_node_handle: prefer={prefer!r} but allow_{prefer}=False "
                "(contradiction)."
            )
        if domain_order is None:
            order = [prefer] + [
                d for d in RESOLUTION_DOMAIN_ORDER if d != prefer and allowed.get(d)
            ]
        else:
            order = list(domain_order)
            if len(order) != len(set(order)) or set(order) != {d for d, yes in allowed.items() if yes}:
                raise ValueError("resolve_node_handle: domain_order must name each allowed domain exactly once.")

        # Detailed results are opt-in so the established Layer-3 tri-state
        # stays byte-identical. Leg mechanics and arbitration are NEVER rerun
        # by the record builder. Retain miss diagnostics across fall-through.
        details: dict[str, Any] = {}
        detail_map = nodes_by_id

        def _observe(leg: dict[str, Any], domain: str) -> None:
            nonlocal detail_map
            if not _with_leg_details:
                return
            if domain == "uuid" and isinstance(leg.get("nodes_by_id"), dict):
                detail_map = leg["nodes_by_id"]
            if domain == "anchor_point":
                details["resolved_ap_id"] = leg.get("resolved_ap_id")
            if domain == "symbol" and "scope_filtered_count" in leg:
                details["scope_filtered_count"] = int(leg.get("scope_filtered_count") or 0)
            details["leg"] = leg

        def _finish(outcome: dict[str, Any]) -> dict[str, Any]:
            if not _with_leg_details:
                return outcome
            return {**outcome, **details, "nodes_by_id": detail_map}
        # nodes_by_id is OPTIONAL (Commit 1.5): if the caller already holds the
        # cache map it passes it (no double read); if it only needs resolution
        # (e.g. the tag path) it omits it and the UUID leg self-loads via the
        # shared load_nodes_by_id_from_cache(self). Nothing to validate here.

        # --- domain runners (each returns a normalized tri-state or None-unresolved) ---

        async def _run_uuid(universe: str = "live") -> "dict[str, Any] | None":
            """UUID leg via the Layer-1 primitive. None => unresolved (fall through).

            Passes the caller-owned map when present; otherwise captures the
            map here. Its heavy identity carry is awaited before the primitive.
            ``universe`` (Archive Reads, §4.4.2) restricts the leg to the
            live or the archive partition; the live phase runs first and the
            archive phase only after every allowed domain missed live.
            """
            uuid_map = detail_map if _with_leg_details else nodes_by_id
            if uuid_map is not None:
                await prepare_identity_for_read(uuid_map)
                h = resolve_uuid_like_node_handle(
                    candidate, uuid_map, max_candidates=max_candidates, universe=universe
                )
            else:
                # Self-load form. Tolerate an uninitialized/malformed cache the
                # same way a hand-rolled load-then-{} caller used to: treat a
                # load failure as "UUID leg unresolved" so we fall through to the
                # symbol leg (which loads its own cache) rather than raising out
                # of the whole resolver. This preserves the tag path's prior
                # graceful degradation on a missing cache.
                try:
                    uuid_map = load_nodes_by_id_from_cache(self)
                    await prepare_identity_for_read(uuid_map)
                    h = resolve_uuid_like_node_handle(
                        candidate, uuid_map, max_candidates=max_candidates, universe=universe
                    )
                except Exception:  # noqa: BLE001
                    return None  # unresolved -> fall through to symbol leg
            _observe(h, "uuid")
            if h.get("resolved_uuid"):
                return {
                    "success": True,
                    "resolved_uuid": h["resolved_uuid"],
                    "resolved_via": "uuid",
                    "input_kind": h.get("input_kind"),
                    "candidates": None,
                }
            if h.get("candidates"):
                return {
                    "success": False,
                    "resolved_uuid": None,
                    "resolved_via": None,
                    "input_kind": None,
                    "candidates": h["candidates"],
                    "candidates_via": "uuid",
                    "match_count": len(h["candidates"]),
                    "matched_prefix_len": h.get("matched_prefix_len"),
                    "truncated": h.get("truncated", 0),
                }
            return None  # unresolved

        async def _run_anchor_point(universe: str = "live") -> "dict[str, Any] | None":
            """AP-ID leg via the shared resolver. None => unresolved (fall through).

            Uses the caller-owned map when present (no double read); otherwise
            self-loads once here before awaiting identity. A malformed handle simply yields
            match_count 0 (unresolved -> fall through); a load failure is
            tolerated as unresolved, mirroring the UUID leg's graceful
            degradation on a missing cache.  ``universe`` (Archive Reads,
            §4.4.2) restricts the leg to the live or the archive partition.
            """
            nonlocal detail_map
            try:
                if _with_leg_details:
                    # AP's primitive does not echo its self-loaded map. Acquire
                    # it here once for both arbitration and record enrichment.
                    if detail_map is None:
                        detail_map = load_nodes_by_id_from_cache(self)
                    await prepare_identity_for_read(detail_map)
                    r = resolve_uuid_from_anchor_point(
                        candidate, detail_map, max_candidates=max_candidates, universe=universe
                    )
                elif nodes_by_id is not None:
                    await prepare_identity_for_read(nodes_by_id)
                    r = resolve_uuid_from_anchor_point(
                        candidate, nodes_by_id, max_candidates=max_candidates, universe=universe
                    )
                else:
                    ap_map = load_nodes_by_id_from_cache(self)
                    await prepare_identity_for_read(ap_map)
                    r = resolve_uuid_from_anchor_point(
                        candidate, ap_map, max_candidates=max_candidates, universe=universe
                    )
            except Exception as exc:  # noqa: BLE001
                if _with_leg_details:
                    details["resolved_ap_id"] = _normalize_ap_id_input(candidate)
                    if detail_map is None:
                        details["cache_load_error"] = exc
                return None  # unresolved -> fall through
            _observe(r, "anchor_point")
            mc = int(r.get("match_count", 0) or 0)
            cands = r.get("candidates", []) or []
            if mc == 1 and cands and cands[0].get("uuid"):
                return {
                    "success": True,
                    "resolved_uuid": cands[0]["uuid"],
                    "resolved_via": "anchor_point",
                    "input_kind": "anchor_point",
                    "candidates": None,
                }
            if mc > 1:
                return {
                    "success": False,
                    "resolved_uuid": None,
                    "resolved_via": None,
                    "input_kind": None,
                    "candidates": cands,
                    "candidates_via": "anchor_point",
                    "match_count": mc,
                    "truncated": r.get("truncated", 0),
                    "resolved_ap_id": r.get("resolved_ap_id"),
                }
            return None  # 0 matches -> unresolved

        async def _run_symbol() -> "dict[str, Any] | None":
            """Symbol leg via the Layer-2 engine. None => unresolved (fall through)."""
            suppress_tags: "list[str] | None" = None
            if symbol_runner is None and suppress_tags_provider is not None:
                # [ap:7ORCPL] the symbol leg ignores suppressed subtrees. The
                # provider is awaited ONLY here -- after the UUID and AP-ID
                # legs came back unresolved -- so an exact UUID / AP-ID handle
                # never needs a connected Workflowy tab. A provider failure
                # propagates loud: without the list, suppression semantics
                # cannot be honoured, and suppression is resolution semantics.
                suppress_tags = await suppress_tags_provider()
            if symbol_runner is None:
                res = await self.read_text_snippet_by_symbol(
                    file_path=file_path,
                    symbol=candidate,
                    symbol_kind=symbol_kind,
                    return_candidates_only=True,
                    suppress_tags=suppress_tags,
                )
            else:
                res = await symbol_runner(candidate)
            if not isinstance(res, dict):
                if symbol_runner is not None:
                    raise RuntimeError("Unexpected result from the source-symbol resolve leg")
                return None
            if symbol_runner is not None and not res.get("success", False):
                raise RuntimeError(str(res.get("error") or "Unknown source-symbol resolve failure"))
            _observe(res, "symbol")
            mc = int(res.get("match_count", 0) or 0)
            cands = res.get("candidates", []) or []
            if mc == 1 and cands and cands[0].get("uuid"):
                return {
                    "success": True,
                    "resolved_uuid": cands[0]["uuid"],
                    "resolved_via": "symbol",
                    "input_kind": "symbol",
                    "candidates": None,
                }
            if mc > 1:
                return {
                    "success": False,
                    "resolved_uuid": None,
                    "resolved_via": None,
                    "input_kind": None,
                    "candidates": cands,
                    "candidates_via": "symbol",
                    "match_count": mc,
                    "truncated": res.get("truncated", 0),
                    "resolved_symbol": res.get("resolved_symbol"),
                    "resolved_symbol_kind": res.get("resolved_symbol_kind"),
                }
            return None  # 0 matches -> unresolved

        # THE one domain loop: success/ambiguity stop; unresolved alone falls
        # through. Family orders above are operands, not parallel loops.
        # The UUID and AP legs run their LIVE partition here (Archive Reads,
        # §4.4.2); the archive phase below runs only after a TOTAL live miss.
        for domain in order:
            if not allowed.get(domain):
                continue
            if domain == "uuid":
                outcome = await _run_uuid(universe="live")
            elif domain == "anchor_point":
                outcome = await _run_anchor_point(universe="live")
            else:  # "symbol"
                outcome = await _run_symbol()
            if outcome is not None:
                # success OR ambiguity -> STOP (do not try another domain).
                return _finish(outcome)
            # unresolved -> fall through to the next allowed domain.

        # ARCHIVE PHASE (Archive Reads, §4.4.2): every live leg missed, so
        # the UUID and AP legs run once more over the archive partition, in
        # the same relative order.  The symbol leg NEVER runs here (Axiom
        # 12: symbols are live-only; disk is truth).  U2 (Axiom 12, §U2.4):
        # the BEACON family serves NOTHING from archives either --
        # ``prefer == "symbol"`` is beacon.resolve's marker (the only caller
        # that passes it), so the whole archive phase is skipped there and a
        # beacon miss keeps today's 0-match record (plus the beacon hint).
        if prefer != "symbol":
            for domain in order:
                if domain == "symbol" or not allowed.get(domain):
                    continue
                if domain == "uuid":
                    outcome = await _run_uuid(universe="archive")
                else:
                    outcome = await _run_anchor_point(universe="archive")
                if outcome is not None:
                    return _finish(outcome)

        return _finish({
            "success": False,
            "resolved_uuid": None,
            "resolved_via": None,
            "input_kind": None,
            "candidates": None,
        })

    # @beacon-close[
    #   id=ncv1@glimpse-snippet-surface,
    # ]
    # CORE V1 KEEPER:
    # Preserve incremental per-file and per-folder Cartographer refresh. This is
    # part of the product story, not incidental implementation detail.
    # @beacon[
    #   id=ncv1@f12-refresh-and-notes,
    #   role=core keeper: f12 cartographer refresh,
    #   slice_labels=nexus-portability,nexus-core-v1,
    #   kind=span,
    #   show_span=false,
    # ]
    # @beacon[
    #   id=auto-beacon@WorkFlowyClientNexus.refresh_file_node_beacons-wgth,
    #   role=⚡ refresh_file_node_beacons(self, file_node_id: str),
    #   slice_labels=ra-reconcile,ra-logging,ra-carto-jobs,nexus--config,nexus-path-resolution-logic,
    #   kind=ast,
    #   comment=Retains failed scopes and prepared evidence under the caller's grant, counts diagnostic writes, and flushes each operation through the registered small writer. Verified prefixes keep witnessed placements progress and cancel journals; one file's trace is buffered and unchanged debug artifacts are removed without thinning job evidence.,
    # ]
    async def refresh_file_node_beacons(
        self,
        file_node_id: str,
        *,
        dry_run: bool = False,
        cancel_callback: Callable[[], bool] | None = None,
        progress_callback: Callable[[str, int, int], None] | None = None,
        diagnostic_parent_id: str | None = None,
        source_path_override: str | None = None,
        carto_claim_id: str | None = None,
        force: bool = False,
        held_grant=None,
        prepared_outcome=None,
    ) -> dict[str, Any]:
        """Incremental, beacon-aware per-file refresh (F12).

        CURRENT BEHAVIOR:
        - Returns failed-source retention as structured data without updating
          the FILE note or seeding/reconciling the failed scope; partial Vue
          refreshes protect the identified failed section's existing UUIDs.
        - Builds a per-file NEXUS-style JSON (terrain/gem-like) shaped for
          ``workflowy_move_reconcile.reconcile_tree``.
        - Invokes ``reconcile_tree(...)`` with create/update/delete/move wrappers
          to apply an incremental plan for this FILE node (no full rebuild).
          Eligible sibling runs use one verified insert vector per identifiable
          subrun, selected separately so degradation between repeats stays bare
          v1; fresh-parent descendants remain sequential v1.
        - Persists per-file source/journal artifacts for debugging; registered
          refreshes keep them and the buffered trace only for changed, failed
          or interrupted files. An unchanged file leaves its evidence row only;
          its probe's source_json_file remains the path that was written (R-a).
        - Joins data-only facts, hierarchy, source hygiene/parse and sequential
          planning phases. Diagnostic sends remain in this task before any
          later identity-seeding failure; no client or cancel callback enters
          those workers. Ordered artifact/progress writes and the paths-only
          diagnostic sink are joined before return; task scopes reset on errors.

        If the incremental pipeline fails for any reason, the failure is raised
        with probe metadata and traceback so the owning CARTO job becomes visibly
        failed. There is no destructive full-rebuild fallback.

        ``source_path_override`` (F12+4 temporary-file regime, Dan 2026): when
        provided, ``file_node_id`` is treated as the reconcile PARENT verbatim
        and the given absolute path is used as the Cartographer source instead
        of reading a ``Path:``/``Root:`` header off the node's note. This is
        used to split an ordinary node's raw-Markdown note (already written to a
        THROWAWAY ``.md``) into a Workflowy subtree WITHOUT turning that node
        into a mapped FILE node — the case where the node lives inside an
        already-mapped Markdown file and must NOT become a nested mapped
        Markdown file. The descendant→FILE walk and the portable Path-header
        rewrite are both skipped in this mode; the caller deletes the temp file
        after the reconcile completes.
        """
        logger = _ClientLogger()
        log_event(
            f"refresh_file_node_beacons (incremental scaffold) start (file_node_id={file_node_id}, dry_run={dry_run})",
            "BEACON",
        )

        incremental_probe: dict[str, Any] | None = None
        prepared_outcome = prepared_outcome if prepared_outcome is not None else {}
        file_context = current_carto_job_context()
        from ..carto_job_record import record_for
        file_writer = record_for(file_context.job_file, create=False) if file_context is not None else None
        trace_buffer = [] if file_writer is not None else None
        source_json_path = f12_journal_path = artifact_paths = None
        artifact_holder = {}
        diagnostic_stats = {"nodes_created": 0, "nodes_updated": 0,
                            "nodes_deleted": 0, "nodes_moved": 0, "api_calls": 0}

        async def diagnostic_effect(kind):
            diagnostic_stats["api_calls"] += 1
            diagnostic_stats[kind] += 1
            if file_context is not None:
                receipt = {}
                try:
                    await run_carto_cpu("file:diagnostic-progress", _write_carto_file_artifact, "progress", {
                        "path": str(file_context.job_file), "pending": {kind: 1}, "retry_counts": {},
                        "phase": "source_diagnostic", "result_holder": receipt,
                    })
                finally:
                    file_context.progress.update(receipt.get("counts") or {})
        resolved_from_descendant = False
        # Structured, non-fatal WARNINGS accumulated during this per-file
        # refresh (surfaced up through the folder result + CARTO job JSON so
        # the UUID-widget status bar shows a persistent completed_with_warnings
        # state). The dominant case: two existing Workflowy nodes in THIS file
        # subtree carry the SAME beacon id (an intra-file duplicate), which
        # makes reconcile identity-matching ambiguous and drives the endless
        # CREATE+DELETE+reorder churn. See _detect_duplicate_ether_beacon_ids.
        refresh_warnings: list[dict[str, Any]] = []

        # F12+4 TEMPORARY-FILE OVERRIDE (Dan, 2026).
        # When source_path_override is provided, the target node is NOT a
        # Cartographer FILE node and carries NO Path:/Root: note header — it is
        # an ordinary node (e.g. one living inside a mapped Markdown file) whose
        # raw-Markdown note was just written to a THROWAWAY .md on disk. We are
        # asked to split that .md into a Workflowy subtree under file_node_id.
        # In this mode we MUST NOT (a) walk up to an enclosing Path: ancestor
        # (that would refresh the WRONG file — the enclosing mapped Markdown),
        # nor (b) require/parse a Path: header on the node, nor (c) rewrite the
        # node's note to a portable Path: segment. We use the override path
        # directly and let the rest of the pipeline (map_codebase → reconcile)
        # build children under file_node_id exactly as usual.
        source_path_override = (source_path_override or "").strip() or None

        # 0) Optional descendant→FILE resolution so callers may pass a beacon or AST
        # child UUID and still get a file-scoped incremental refresh.
        # SKIPPED entirely under source_path_override (see note above): the
        # override node deliberately has no Path: header and must be treated as
        # the reconcile parent verbatim, not resolved to an enclosing FILE node.
        try:
            raw_cache = await export_nodes_impl(
                self,
                node_id=None,
                use_cache=True,
                force_refresh=False,
            )
            from ..coherence.operation_cache import current_operation_cache
            snapshot = current_operation_cache(required=False)
            if snapshot is not None and snapshot.owner is (getattr(self, "_cache_view_publisher", None) or self):
                nodes_by_id_cache = snapshot.view.nodes_by_id
            else:
                nodes_by_id_cache = await run_carto_cpu(
                    "file:index", _index_carto_export_nodes, raw_cache.get("nodes", []) or [],
                )
        except Exception:
            nodes_by_id_cache = {}

        resolved_file_node_id = _resolve_carto_refresh_root(
            nodes_by_id_cache, file_node_id,
            source_regime="temp_override" if source_path_override else "standard",
            source_path_override=source_path_override,
        )
        if resolved_file_node_id != str(file_node_id):
            log_event(
                "refresh_file_node_beacons (incremental): resolved descendant UUID "
                f"{file_node_id} → FILE node {resolved_file_node_id}",
                "BEACON",
            )
            file_node_id = resolved_file_node_id
            resolved_from_descendant = True

        try:
            # 1) Export the FILE subtree to discover current structure and Path
            try:
                raw = await export_nodes_impl(self, file_node_id)
            except Exception as e:  # noqa: BLE001
                raise NetworkError(
                    f"export_nodes failed for {file_node_id} (incremental scaffold): {e}"
                ) from e

            flat_nodes = raw.get("nodes") or []
            if not flat_nodes:
                raise NetworkError(
                    f"File node {file_node_id} not found or has empty subtree (incremental scaffold)",
                )

            facts = await run_carto_cpu(
                "file:facts", _prepare_carto_file_facts, flat_nodes, str(file_node_id),
                nodes_by_id_cache, source_path_override,
            )
            source_path, repo_root_abs = facts["source_path"], facts["repo_root_abs"]

            # NEW: directory-aware routing – if Path/Root points to a directory,
            # delegate to the FOLDER-level Cartographer sync instead of the
            # per-file incremental pipeline.
            if facts["is_directory"]:
                log_event(
                    "refresh_file_node_beacons: Path/Root points to directory; "
                    f"routing to refresh_folder_cartographer_sync for node {file_node_id}",
                    "BEACON",
                )
                folder_result = await self.refresh_folder_cartographer_sync(
                    folder_node_id=str(file_node_id),
                    dry_run=dry_run,
                    cancel_callback=cancel_callback,
                    progress_callback=progress_callback,
                    carto_claim_id=carto_claim_id,
                    force=force,
                    held_grant=held_grant,
                )
                if isinstance(folder_result, dict):
                    folder_result.setdefault("routed_from", "refresh_file_node_beacons")
                return folder_result

            # Only data enters these joined phases. A diagnostic write is
            # fulfilled here before advancing into any later seeding work.
            hierarchical_tree = await run_carto_cpu("file:hierarchy", _prepare_carto_file_tree, flat_nodes)
            parsed = await run_carto_cpu(
                "file:source", _prepare_carto_source_file, source_path, repo_root_abs,
                dry_run=dry_run, claimed=carto_claim_id, result_holder=prepared_outcome,
            )
            await run_carto_cpu("file:source-diagnostics", _log_carto_source_messages, parsed["messages"])
            metadata = {**facts, "file_node_id": str(file_node_id),
                        "diagnostic_parent_id": diagnostic_parent_id, "dry_run": dry_run,
                        "nodes_by_id_cache": nodes_by_id_cache, "flat_nodes": flat_nodes}
            file_plan = _plan_carto_file_refresh(parsed, hierarchical_tree, metadata)
            try:
                while True:
                    done, item = await run_carto_cpu("file:plan", _advance_carto_file_plan, file_plan)
                    if done:
                        break
                    try:
                        if item["existing_id"]:
                            await self.update_node(item["existing_id"], NodeUpdateRequest(
                                name=item["diag_name"], note=item["diag_note"], layoutMode=None,
                            ))
                            await diagnostic_effect("nodes_updated")
                        else:
                            await self.create_node(NodeCreateRequest(
                                name=item["diag_name"], parent_id=str(diagnostic_parent_id),
                                note=item["diag_note"], layoutMode=None, position="top",
                            ), _internal_call=True)
                            await diagnostic_effect("nodes_created")
                    except Exception as e:  # noqa: BLE001
                        log_event(
                            "refresh_file_node_beacons: failed to write folder-level parse-error diagnostic "
                            f"for {source_path}: {e}", "BEACON",
                        )
            finally:
                await run_carto_cpu("file:plan-close", file_plan.close)
            source_json = item["source_json"]
            pending_file_note = item["pending_file_note"]
            refresh_warnings = item["warnings"]
            prepared_data = {key: value for key, value in parsed["prepared"].items()
                             if key not in {"snapshot", "analysis_inputs", "map"}}
            projection = item["projection"]
            if source_json is None:
                return {**prepared_data, **projection, "projection": projection,
                        "success": False, "status": "failed", "dry_run": dry_run,
                        "file_node_id": str(file_node_id), "source_path": source_path,
                        "error": prepared_data.get("error") or "Source outline unavailable; existing symbols retained",
                        "header_freshness": item["header_freshness"],
                        **diagnostic_stats,
                        "warning_count": len(refresh_warnings)}

            # Task paths are explicit; a nonjob caller uses the ordinary default,
            # never another task's process environment. The owned source is not
            # consumed by reconcile until this exact serialization has joined.
            artifact_paths = await run_carto_cpu("file:source-artifact", _write_carto_file_artifact, "source", {
                "job_dir": str(file_context.job_dir) if file_context is not None else None,
                "file_node_id": str(file_node_id), "source_path": source_path, "source_json": source_json,
                "trace_buffer": trace_buffer, "result_holder": artifact_holder,
            })
            source_json_path = artifact_paths["source_json_path"]

            # 7) Call reconcile_tree to compute and optionally apply an incremental
            # plan for this FILE node. This uses the same reconciliation engine as
            # WEAVE but scoped to a single file.
            from ..models import NodeListRequest
            from .workflowy_move_reconcile import reconcile_tree as _reconcile_tree_for_f12
            from .carto_reconcile_cpu import ReconcileCreateResult
            from .create_transport import PlacementIntent
            from ..coherence.transition_create import TransitionCreateTransaction
            from ..mutation_lease_governance import build_region_child_set, MutationRegionError
            from ..mutation_locks import _regions_cover_request
            from ..models import RateLimitError
            from uuid import UUID

            stats: dict[str, Any] = {"api_calls": diagnostic_stats["api_calls"],
                **{key: value for key, value in diagnostic_stats.items() if key != "api_calls"}}

            # Progress belongs to this task. No process-global job-file reader.
            carto_job_file = str(file_context.job_file) if file_context is not None else None
            _carto_pending = {
                "nodes_created": 0,
                "nodes_updated": 0,
                "nodes_moved": 0,
                "nodes_deleted": 0,
            }
            _carto_ops = 0
            _carto_retry_counts: dict[str, tuple[int, int]] = {}

            # @beacon[
            #   id=carto-progress@refresh_file_node_beacons._carto_flush_progress,
            #   role=refresh_file_node_beacons _carto_flush_progress,
            #   slice_labels=ra-carto-jobs,ra-reconcile,
            #   kind=ast,
            #   comment=Joins each operation's small writer or unswitched merge with an owned receipt holder; acknowledgement and in-memory progress survive the CPU return checkpoint on error/cancel, while unacknowledged increments retain exact retry targets.,
            # ]
            async def _carto_flush_progress(*, force: bool = False, phase: str | None = None) -> None:
                nonlocal _carto_ops
                if not carto_job_file:
                    return

                _carto_ops += 1
                # Flush on EVERY operation (Dan, 2026): the previous
                # ``_carto_ops % 10`` throttle only wrote the CARTO job JSON
                # once per 10 ops, so the widget's node counters visibly
                # ticked in jumps of 10. Because the underlying Workflowy
                # mutations are already rate-limited to ~1/sec, a local JSON
                # write per op is negligible cost and gives a smooth
                # once-per-second live counter in the widget. The
                # ``_carto_ops`` counter is retained (cheap) in case a future
                # throttle is ever reintroduced.

                # Only write if there is something to report.
                if (not force) and (not phase) and all(int(v or 0) == 0 for v in _carto_pending.values()):
                    return

                receipt = {}
                try:
                    await run_carto_cpu("file:progress", _write_carto_file_artifact, "progress", {
                        "path": carto_job_file, "pending": dict(_carto_pending),
                        "retry_counts": dict(_carto_retry_counts), "phase": phase, "result_holder": receipt,
                    })
                finally:
                    if receipt:
                        _carto_retry_counts.update(receipt["retry_counts"])
                        for k, v in receipt["acknowledged"].items():
                            _carto_pending[k] -= v
                            _carto_retry_counts.pop(k, None)
                        context = current_carto_job_context()
                        if context is not None:
                            context.progress.update(receipt["counts"])
                            if phase:
                                context.progress["current_phase"] = phase

            async def file_log(message):
                await run_carto_cpu("file:log", _write_carto_file_artifact, "log", {
                    "path": artifact_paths["debug_path"], "message": message, "trace_buffer": trace_buffer,
                })

            async def list_wrapper(parent_uuid: str) -> list[dict[str, Any]]:
                request = NodeListRequest(parentId=parent_uuid)
                nodes, _ = await self.list_nodes(request)
                stats["api_calls"] += 1
                return await run_carto_cpu("file:list-values", _carto_list_node_values, nodes)

            active_create = None
            active_create_parent = None

            async def conclude_create_parent(parent_uuid):
                nonlocal active_create, active_create_parent
                if active_create is None or (parent_uuid is not None and parent_uuid != active_create_parent):
                    return None
                transaction = active_create
                active_create = active_create_parent = None
                witness = await transaction.conclude(relist=False)
                if witness is not None:
                    return ReconcileCreateResult((), (), tuple(witness.ordered_child_ids), dict(witness.priority_by_id))

            async def create_wrapper(run):
                nonlocal active_create, active_create_parent
                parent_uuid = run.parent_uuid
                region = None
                if (held_grant is not None and not run.parent_created
                        and parent_uuid in held_grant.snapshot.nodes_by_id):
                    try:
                        candidate = build_region_child_set(parent_uuid, cache_by_id=held_grant.snapshot.nodes_by_id)
                        if _regions_cover_request(held_grant.regions, (candidate,),
                                                  cache_by_id=held_grant.snapshot.nodes_by_id):
                            region = candidate
                    except MutationRegionError:
                        # Unrepresentable coverage is unavailable acceleration,
                        # not a new refusal of the existing refresh.
                        pass
                try:
                    usable_predecessor = str(UUID(run.predecessor_uuid)) == run.predecessor_uuid
                except (ValueError, TypeError, AttributeError):
                    usable_predecessor = False
                identifiers, physical = [], []
                witness = None
                outcome, debt = "v1_boundary", False
                journaled_prefix = set()

                def result_data():
                    return ReconcileCreateResult(tuple(identifiers), tuple(physical),
                        tuple(witness.ordered_child_ids) if witness is not None else (),
                        dict(witness.priority_by_id) if witness is not None else {}, debt, outcome)

                async def account(nodes):
                    for node in nodes:
                        identifiers.append(node.id)
                        stats["api_calls"] += 1
                        stats["nodes_created"] += 1
                        if not dry_run:
                            _carto_pending["nodes_created"] += 1
                    if not dry_run:
                        try:
                            await _carto_flush_progress(phase="apply_reconcile")
                        except BaseException as error:
                            error.reconcile_create_result = result_data()
                            await retain_cancel_journal(error)
                            raise

                async def retain_cancel_journal(error):
                    if not isinstance(error, asyncio.CancelledError) or not f12_journal_path:
                        return
                    entries = []
                    for data, identifier in zip(run.items, identifiers):
                        if identifier not in journaled_prefix:
                            journaled_prefix.add(identifier)
                            entries.append({"op": "create", "status": "completed", "source_path": list(data["source_path"]),
                                "node_name": data.get("name", "unnamed"), "node_id": identifier,
                                "resumability_safe": True,
                                "message": f"node operation CREATE completed for node {identifier} at path {list(data['source_path'])} - RESUMABILITY SAFE"})
                    if entries:
                        try:
                            await run_carto_cpu("file:verified-prefix-journal", _write_carto_file_artifact,
                                                "journal-prefix", {"path": f12_journal_path, "entries": entries})
                        except BaseException:
                            # The original stop remains the one that leaves.
                            pass

                async def retain_prefix(error):
                    nonlocal witness, debt
                    prefix = [node for node in active_create.verified_prefix if node.id not in identifiers]
                    witness = active_create._latest
                    order = list(witness.ordered_child_ids) if witness is not None else []
                    prefix_ids = {node.id for node in prefix}
                    old_positions = [i for i, identifier in enumerate(order) if identifier not in prefix_ids]
                    for node in prefix:
                        position = order.index(node.id) if node.id in order else None
                        placement = ("bottom" if position is None or not old_positions or position > max(old_positions)
                                     else "top" if position < min(old_positions) else "after")
                        physical.append(placement)
                        debt = debt or (run.placement == "after" and placement != "after")
                        identifiers.append(node.id)
                        stats["nodes_created"] += 1
                        stats["api_calls"] += 1
                        if not dry_run:
                            _carto_pending["nodes_created"] += 1
                    if identifiers:
                        error.reconcile_create_result = result_data()
                    if prefix and not dry_run:
                        try:
                            await _carto_flush_progress(phase="apply_reconcile")
                        except BaseException:
                            pass
                    await retain_cancel_journal(error)

                requests = []
                for data in run.items:
                    explicit_top = data.get("_position_hint") == "top"
                    position = "top" if explicit_top or (region is not None and run.placement == "top") else "bottom"
                    req = NodeCreateRequest(name=data.get("name"), parent_id=parent_uuid,
                        note=data.get("note"), layoutMode=(data.get("data") or {}).get("layoutMode"), position=position)
                    requests.append(req)
                    await file_log(f"F12 CREATE: {data.get('name')}")
                    if not dry_run:
                        try:
                            await _carto_flush_progress(force=True, phase=f"create:{data.get('name')}")
                        except Exception:
                            pass
                # Identity boundaries are shared with Layer C; select anew before
                # every subrun so unavailability never buys a verification GET.
                for group in TransitionCreateTransaction.identifiable_runs(self, requests):
                    requests = list(group)
                    previous_count = len(identifiers)
                    selection = (self._insert_capability.select_for_insert()
                        if region is not None and run.placement == "after" and usable_predecessor
                        and all(req.layoutMode in (None, "bullets") for req in requests) else None)
                    if selection is not None and selection.transport == "llm":
                        try:
                            if active_create_parent != parent_uuid:
                                await conclude_create_parent(None)
                                active_create = TransitionCreateTransaction(self, parent_uuid, held_grant, parent_region=region)
                                active_create_parent = parent_uuid
                        except BaseException:
                            self._insert_capability.record_neutral(selection)
                            raise
                        placement = PlacementIntent.after(identifiers[-1] if identifiers else run.predecessor_uuid)
                        resent_prefix = None
                        while True:
                            try:
                                verified = await active_create.create_many(requests, placement, selection=selection)
                            except RateLimitError as error:
                                if not (getattr(error, "llm_endpoint_429", False)
                                        and getattr(error, "llm_dispatch_started", False)):
                                    await retain_prefix(error)
                                    raise
                                # A repeated-fingerprint subrun may already be
                                # verified. Never resend that current-call prefix.
                                prefix = active_create.verified_prefix
                                if prefix:
                                    witness = active_create._latest
                                    physical.extend("after" for _ in prefix)
                                    await account(prefix)
                                    requests = requests[len(prefix):]
                                    placement = PlacementIntent.after(prefix[-1].id)
                                if resent_prefix != len(identifiers):
                                    resent_prefix = len(identifiers)
                                    selection = self._insert_capability.select_for_insert()
                                    if selection.transport == "llm":
                                        continue
                                await conclude_create_parent(parent_uuid)
                                break
                            except BaseException as error:
                                await retain_prefix(error)
                                raise
                            else:
                                witness = verified.order_witness
                                physical.extend(verified.transport == "llm" and "after" or "bottom"
                                                for _ in verified.created_nodes)
                                debt = debt or verified.reorder_required
                                outcome = "llm_committed" if verified.transport == "llm" else "llm_absent_then_v1"
                                await account(verified.created_nodes)
                                break
                        if len(identifiers) > previous_count:
                            continue
                    # Unavailable/no-grant/boundary work is today's bare v1,
                    # without a transaction baseline or mandatory-list surcharge.
                    await conclude_create_parent(parent_uuid)
                    if not identifiers:
                        witness = None
                    for req in requests:
                        try:
                            node = await self.create_node(req, _internal_call=True, fetch_created_node=False)
                        except BaseException as error:
                            if identifiers:
                                error.reconcile_create_result = result_data()
                            raise
                        physical.append(req.position)
                        debt = debt or run.placement == "after"
                        outcome = "v1_order_debt" if debt else "v1_boundary"
                        await account((node,))
                return result_data()

            async def update_wrapper(node_uuid: str, data: dict) -> None:
                # Pass-through to update_node which is the single point of
                # NAME/NOTE encoding via encode_for_workflowy_api.
                req = NodeUpdateRequest(
                    name=data.get("name"),
                    note=data.get("note"),
                    layoutMode=(data.get("data") or {}).get("layoutMode"),
                )
                await file_log(f"F12 UPDATE: {node_uuid}")
                await self.update_node(node_uuid, req)
                stats["api_calls"] += 1
                stats["nodes_updated"] += 1
                if not dry_run:
                    _carto_pending["nodes_updated"] += 1
                    await _carto_flush_progress(phase="apply_reconcile")

            async def delete_wrapper(node_uuid: str) -> None:
                await file_log(f"F12 DELETE: {node_uuid}")
                await self.delete_node(node_uuid)
                stats["api_calls"] += 1
                stats["nodes_deleted"] += 1
                if not dry_run:
                    _carto_pending["nodes_deleted"] += 1
                    await _carto_flush_progress(phase="apply_reconcile")

            async def move_wrapper(node_uuid: str, new_parent: str, position: str = "top") -> None:
                await file_log(f"F12 MOVE: {node_uuid}")
                await self.move_node(node_uuid, new_parent, position)
                stats["api_calls"] += 1
                stats["nodes_moved"] += 1
                if not dry_run:
                    _carto_pending["nodes_moved"] += 1
                    await _carto_flush_progress(phase="apply_reconcile")

            async def export_wrapper(node_uuid: str) -> dict:
                # Use the same bulk export helper as the rest of the client.
                await file_log(f"F12 EXPORT: {node_uuid}")
                data = await export_nodes_impl(self, node_uuid)
                stats["api_calls"] += 1
                return data

            # FILE-NOTE HEADER FRESHNESS (Dan 2026): the ONE note-only header
            # update for an ordinary eligible FILE — performed before the child
            # reconcile, through the governed update path (encoding + governor
            # + cache mutation via self.update_node), so api_calls,
            # nodes_updated and CARTO progress reflect it. Guards:
            # - dry_run never writes;
            # - a requested cancellation skips the write (no write after a
            #   cancellation request; the reconcile's own cancel checks take
            #   over from here);
            # - a failed write raises through the normal per-file failure path
            #   (a failed header update is a failed, retryable refresh — never
            #   a swallowed error with stale metadata);
            # - an unchanged merged header (second refresh, no growth) writes
            #   NOTHING (pending_file_note stays None).
            if pending_file_note is not None and not dry_run:
                _cancel_requested = False
                if cancel_callback is not None:
                    try:
                        _cancel_requested = bool(cancel_callback())
                    except Exception:  # noqa: BLE001
                        _cancel_requested = False
                if _cancel_requested:
                    log_event(
                        "refresh_file_node_beacons: cancellation requested; FILE header update skipped "
                        f"(file_node_id={file_node_id})",
                        "BEACON",
                    )
                else:
                    log_event(
                        "refresh_file_node_beacons: FILE header freshness update "
                        f"(file_node_id={file_node_id})",
                        "BEACON",
                    )
                    await update_wrapper(str(file_node_id), {"note": pending_file_note})

            # 7) Execute incremental reconcile_tree with per-file journal + debug log
            # Set tag-specific debug log context so reconcile_debug.log is written
            # next to the per-file source_json when available.
            weave_scope = weave_log_scope(source_json_path or _current_weave_context.get())
            f12_journal_path: str | None = None
            log_weave_entry_fn: Callable[[dict[str, Any]], None] | None = None

            if not dry_run and source_json_path:
                f12_journal_path = await run_carto_cpu("file:journal-open", _write_carto_file_artifact,
                                                      "journal-open", {"source_json_path": source_json_path})

                # @beacon[
                #   id=weave-journal@refresh_file_node_beacons.log_weave_entry_fn,
                #   role=refresh_file_node_beacons.log_weave_entry_fn,
                #   slice_labels=ra-logging,ra-reconcile,ra-carto-jobs,ra-bulk-visible-apply,
                #   kind=ast,
                #   comment=Retains the synchronous best-effort journal callback only for nonjob callers; real daemon FILE work installs a paths-only CartoDiagnosticSink and joins each ordered diagnostic batch off-loop under its own task and grant.,
                # ]
                def log_weave_entry_fn(entry: dict[str, Any]) -> None:
                    if f12_journal_path is None:
                        return
                    _write_carto_file_artifact("journal-entry", {"path": f12_journal_path, "entry": entry})

            from pathlib import Path
            from .carto_reconcile_cpu import CartoDiagnosticSink
            previous_sink = file_context.diagnostic_sink if file_context is not None else None
            if file_context is not None:
                file_context.diagnostic_sink = CartoDiagnosticSink(
                    debug_path=Path(artifact_paths["debug_path"]),
                    journal_path=Path(f12_journal_path) if f12_journal_path else None,
                    trace_buffer=trace_buffer,
                )
            weave_scope.__enter__()
            try:

                # @beacon[
                #   id=carto-cancel@refresh_file_node_beacons.reconcile_tree_cancel_callback,
                #   role=refresh_file_node_beacons passes cancel_callback into reconcile_tree,
                #   slice_labels=ra-carto-jobs,ra-reconcile,
                #   kind=span,
                # ]
                # U5 guard 2b (spec [ap:HFYAG2] §6): arm reconcile_tree's
                # dormant delete threshold on this one live call site.  A
                # truncated/accidentally-blanked source file would otherwise
                # delete the FILE node's whole symbol subtree; the threshold
                # aborts the reconcile before its DELETE phase unless this run
                # carries an explicit per-run force.  Config read follows the
                # established try/except-default idiom — a config failure
                # falls back to the GovernanceConfiguration model defaults so
                # the guard never fails open.
                try:
                    _reconcile_governance = get_server_config().governance
                except Exception:  # noqa: BLE001
                    from ..models.config import (
                        GovernanceConfiguration as _GovernanceConfiguration,
                    )

                    _reconcile_governance = _GovernanceConfiguration()
                _reconcile_delete_threshold = int(
                    _reconcile_governance.carto_reconcile_delete_threshold
                )
                reconcile_result = await _reconcile_tree_for_f12(
                    source_json=source_json,
                    parent_uuid=str(file_node_id),
                    list_nodes=list_wrapper,
                    create_node=create_wrapper,
                    conclude_create_parent=conclude_create_parent,
                    update_node=update_wrapper,
                    delete_node=delete_wrapper,
                    move_node=move_wrapper,
                    export_nodes=export_wrapper,
                    import_policy="strict",
                    dry_run=dry_run,
                    max_delete_threshold=_reconcile_delete_threshold,
                    force=force,
                    skip_delete_bulk_export_wait=True,
                    log_weave_entry=log_weave_entry_fn,
                    log_to_file_msg=lambda m: _log_to_file_helper(m, "reconcile"),
                    allow_pure_reorder=True,
                    cancel_callback=cancel_callback,
                    cancel_check_interval=10,
                )
                # @beacon-close[
                #   id=carto-cancel@refresh_file_node_beacons.reconcile_tree_cancel_callback,
                # ]
                if f12_journal_path:
                    await run_carto_cpu("file:journal-finish", _write_carto_file_artifact, "journal-finish", {
                        "path": f12_journal_path, "completed": True,
                    })
            except Exception as e:  # noqa: BLE001
                if f12_journal_path:
                    await run_carto_cpu("file:journal-finish", _write_carto_file_artifact, "journal-finish", {
                        "path": f12_journal_path, "completed": False, "error": str(e),
                    })
                await file_log(f"refresh_file_node_beacons incremental: reconcile_tree failed: {e}")
                raise
            finally:
                weave_scope.__exit__(None, None, None)
                if file_context is not None:
                    file_context.diagnostic_sink = previous_sink

            incremental_probe = {
                "success": True,
                "source_json_file": source_json_path,
                "reconcile_result": reconcile_result,
                "file_node_id_effective": str(file_node_id),
                "source_path": source_path,
                "resolved_from_descendant": resolved_from_descendant,
                "stats": stats,
            }
            log_event(
                "refresh_file_node_beacons incremental scaffold complete "
                f"(file_node_id_effective={file_node_id}, source_json_file={source_json_path}, dry_run={dry_run})",
                "BEACON",
            )

        except (APIResponseError, OperationCancelledError) as e:
            # A permanent API 4xx or explicit CARTO cancellation is not an
            # incremental-algorithm failure. No alternate rebuild path can heal
            # it; propagate immediately so the owning daemon task finalizes.
            log_event(
                "refresh_file_node_beacons incremental path stopped without fallback "
                f"(file_node_id_effective={file_node_id}): {e}",
                "BEACON",
            )
            raise

        except Exception as e:  # noqa: BLE001
            import traceback

            tb = traceback.format_exc()
            # Fail loud. Preserve the complete probe and traceback on the raised
            # error so the owning daemon task records actionable diagnostics.
            incremental_probe = {
                "success": False,
                "error": str(e),
                "file_node_id_effective": str(file_node_id),
                "resolved_from_descendant": resolved_from_descendant,
                "traceback": tb,
                "prepared_data": prepared_outcome,
            }
            _log_to_file_helper(
                "refresh_file_node_beacons incremental scaffold failed; no fallback exists: "
                f"{e}\n{tb}",
                "reconcile",
            )
            log_event(
                "refresh_file_node_beacons incremental scaffold failed; raising job failure "
                f"(file_node_id_effective={file_node_id}): {e}",
                "BEACON",
            )
            raise NetworkError(
                "Incremental Cartographer reconciliation failed; no legacy fallback exists",
                details=incremental_probe,
            ) from e
        finally:
            retained_paths = artifact_paths or artifact_holder
            if trace_buffer is not None and retained_paths:
                keep = not (incremental_probe is not None and incremental_probe.get("success")
                    and not prepared_outcome.get("changed")
                    and not any(stats.get(key) for key in ("nodes_created", "nodes_updated", "nodes_deleted", "nodes_moved")))
                # Join the cleanup without introducing a new work checkpoint:
                # an already finished unchanged file is not interrupted by its
                # debug retention. The next existing caller checkpoint owns it.
                import contextvars
                await _await_thread_to_completion(contextvars.Context().run, _write_carto_file_artifact, "retention", {
                    "source_json_path": source_json_path or retained_paths["source_json_path"], "journal_path": f12_journal_path,
                    "debug_path": retained_paths["debug_path"], "trace_buffer": trace_buffer, "keep": keep,
                })

        # 8) The only successful terminal path returns the incremental result.
        if incremental_probe is not None and incremental_probe.get("success"):
            result: dict[str, Any] = {
                **prepared_data,
                **projection,
                "projection": projection,
                "status": "partial_section" if projection["state"] == "partial_section" else "refreshed",
                "success": True,
                "file_node_id": incremental_probe.get("file_node_id_effective"),
                "source_path": incremental_probe.get("source_path"),
                "dry_run": dry_run,
                "reconcile_result": incremental_probe.get("reconcile_result"),
            }
            stats = incremental_probe.get("stats")
            if isinstance(stats, dict):
                result["changed"] = bool(prepared_data.get("changed") or
                                         any(stats.get(key) for key in
                                             ("nodes_created", "nodes_updated", "nodes_deleted", "nodes_moved")))
                result.update(
                    {
                        "nodes_created": stats.get("nodes_created"),
                        "nodes_updated": stats.get("nodes_updated"),
                        "nodes_deleted": stats.get("nodes_deleted"),
                        "nodes_moved": stats.get("nodes_moved"),
                        "api_calls": stats.get("api_calls"),
                    }
                )

            # Surface any non-fatal warnings (e.g. intra-file duplicate beacon
            # ids) so the folder aggregator + terminal adapter can escalate the
            # CARTO job to completed_with_warnings for the widget status bar.
            if refresh_warnings:
                result["warnings"] = refresh_warnings
                result["warning_count"] = len(refresh_warnings)

            result["_incremental_probe"] = incremental_probe
            if not dry_run:
                try:
                    self._mark_nodes_export_dirty(
                        [str(incremental_probe.get("file_node_id_effective") or file_node_id)]
                    )
                except Exception:
                    pass
            return result

        raise NetworkError(
            "Incremental Cartographer reconciliation ended without a success result",
            details=incremental_probe,
        )

    # @beacon[
    #   id=auto-beacon@WorkFlowyClientNexus.update_beacon_from_node-enct,
    #   role=⚡ update_beacon_from_node(self, node_id: str, name: str, note: str),
    #   slice_labels=ra-reconcile,nexus-path-resolution-logic,nexus--tags,beacon-writeback,
    #   kind=ast,
    #   comment=Captures the validated loop snapshot and returns the joined disk writer classification intact; optionally forwards an owned receipt holder so bulk cancellation retains a committed result before the existing CPU checkpoint. No shared callback or cache publication.,
    # ]
    async def update_beacon_from_node(
        self,
        node_id: str,
        name: str,
        note: str,
        *,
        receipt_holder: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Update/create/delete a Cartographer beacon from a single Workflowy node.

        This is the F12-per-node counterpart to refresh_file_node_beacons. It:
        - Resolves the enclosing FILE node and its Path: header.
        - Classifies the node as Python/JS/TS/Markdown via file extension.
        - Delegates to nexus_map_codebase.update_beacon_from_node_* helpers
          to decide whether to update an existing beacon, create a new one
          from tags, or delete a stale beacon.
        - Returns original writer evidence plus classified success, satisfied,
          noop_reason, writer_success and findings. Explicit satisfied/safe
          absence noops succeed; unknown identity and rejected writes do not.

        This low-level primitive is literally disk-only. It performs no
        /nodes-export cache patch and no automatic Workflowy reconciliation;
        the optional plain receipt_holder preserves this call's returned disk
        evidence when the existing joined CPU checkpoint observes cancellation;
        the owning boundary decides whether a claimed refresh follows. After
        the loop snapshot checks the resolver/language/ordinal work is joined
        off-loop with only explicit immutable/owned data, never this client.
        """
        log_event(
            f"update_beacon_from_node start (node_id={node_id})",
            "BEACON",
        )

        # 1) Load /nodes-export snapshot and locate the target node.
        raw = await export_nodes_impl(self, node_id=None, use_cache=True, force_refresh=False)
        from ..coherence.operation_cache import current_operation_cache
        snapshot = current_operation_cache(required=False)
        if snapshot is not None and snapshot.owner is (getattr(self, "_cache_view_publisher", None) or self):
            nodes_by_id = snapshot.nodes_by_id
        else:
            # Retained boundary-less/fake-export primitive callers: build their
            # already-returned rows off-loop too, never scan them in this task.
            nodes_by_id = await run_carto_cpu("beacon:index", _index_carto_export_nodes, raw.get("nodes", []) or [])
        return await run_carto_cpu("beacon:apply", _apply_beacon_from_node_data, nodes_by_id, node_id, name, note, receipt_holder)

    # @beacon[
    #   id=auto-beacon@WorkFlowyClientNexus.preflight_beacon_write_from_node-pfbw,
    #   role=⚡ preflight_beacon_write_from_node(self, node_id, operation, mode),
    #   slice_labels=beacon-writeback,
    #   kind=ast,
    #   comment=Read-only classification retains target-local planning identity physical candidates noop reasons and fields without full-file analysis; the batch observes final findings once per file.,
    # ]
    async def preflight_beacon_write_from_node(self, node_id: str, operation: Any, mode: str) -> dict:
        """Classify a target-local read-only plan without full-file analysis.

        The batch owns local admission and explicit atomic veto; this adapter
        only returns actionable/noop/failure and the common evidence projection.
        """
        raw = await export_nodes_impl(self, node_id=None, use_cache=True, force_refresh=False)
        # Off the event loop (NBBW): the dict build + whole-file parse run in a
        # worker thread; a pure read, so cancellation may abandon it safely.
        plan = await asyncio.to_thread(
            _compute_beacon_write_plan_over_nodes,
            raw.get("nodes") or [],
            node_id,
            operation,
            mode,
            include_fingerprint=False,
        )
        from ..beacon_batch import project_plan_result
        return project_plan_result(plan, {
            "outcome": "failure" if not plan.success else "noop" if plan.planned_operation == "noop" else "actionable",
            "planned_operation": plan.planned_operation, "node_id": str(node_id),
            "target_key": plan.target_key, "error": plan.error, "error_kind": plan.error_kind,
        })

    # @beacon[
    #   id=auto-beacon@WorkFlowyClientNexus.plan_beacon_write_from_node-plbw,
    #   role=⚡ plan_beacon_write_from_node(self, node_id, operation, mode),
    #   slice_labels=beacon-writeback,
    #   kind=ast,
    #   comment=JIT current-byte plan retains target-local snapshot identity candidates and fields for success failure and noop without full-file analysis; final findings belong to the batch's once-per-file observation.,
    # ]
    async def plan_beacon_write_from_node(self, node_id: str, operation: Any, mode: str) -> "BeaconWritePlan":
        """JIT executable plan with current-byte fingerprint and local evidence.

        Regenerated against the CURRENT file state (which includes every
        prior successful same-batch write) and passed INTO the commit seam as
        an operand -- this is what makes two valid operations in the same
        file safe. Carries the CURRENT raw-bytes sha256 CAS fingerprint (§7).
        """
        raw = await export_nodes_impl(self, node_id=None, use_cache=True, force_refresh=False)
        # Off the event loop (NBBW): pure read + parse in a worker thread.
        plan = await asyncio.to_thread(
            _compute_beacon_write_plan_over_nodes,
            raw.get("nodes") or [],
            node_id,
            operation,
            mode,
            include_fingerprint=True,
        )
        from dataclasses import replace
        from ..beacon_batch import project_plan_result
        return replace(plan, evidence=project_plan_result(plan))

    # @beacon[
    #   id=auto-beacon@WorkFlowyClientNexus.commit_beacon_write_plan-cbwp,
    #   role=⚡ commit_beacon_write_plan(self, *, plan, note),
    #   slice_labels=beacon-writeback,
    #   kind=ast,
    #   comment=Awaits the existing commit worker to completion then retains plan findings candidates and fields on its actual result without changing commit semantics or fail-closed legacy noop mapping.,
    # ]
    async def commit_beacon_write_plan(self, *, plan: "BeaconWritePlan", note: str) -> dict:
        """Await the existing writer and project its actual outcome with evidence.

        Re-runs the factored ``_resolve_beacon_target_from_cache``; a
        divergence from ``plan.source_path`` / ``plan.file_node_id`` is a
        ``plan_mismatch`` (ZERO write). Populates the language helper's
        ``write_intent`` keyword FROM ``plan.write_intent`` -- the plan is
        the AUTHORITATIVE intent carrier; commit NEVER reverse-engineers
        intent from derived fields. Performs NO /nodes-export cache patching
        and NO auto-refresh of any kind (invariant 9: the user's standing
        F12+1 pass owns Workflowy/cache synchronization). Returns the helper
        result plus ``file_node_id`` and ``language`` explicitly.
        """
        raw = await export_nodes_impl(self, node_id=None, use_cache=True, force_refresh=False)
        # Off the event loop (NBBW): target resolution + the language writer
        # (parse, atomic write, fsync) run in a worker thread that is NEVER
        # abandoned on cancellation, so the caller's Q3 lease is released only
        # after this write has finished.
        result = await _await_thread_to_completion(
            _commit_beacon_write_plan_over_nodes, raw.get("nodes") or [], plan, note
        )
        from ..beacon_batch import project_plan_result
        return project_plan_result(plan, result)

    # @beacon[
    #   id=auto-beacon@WorkFlowyClientNexus.refresh_folder_cartographer_sync-62ih,
    #   role=⚡ refresh_folder_cartographer_sync(self, folder_node_id: str),
    #   slice_labels=ra-logging,ra-carto-jobs,ra-reconcile,nexus--config,nexus-path-resolution-logic,
    #   kind=ast,
    #   comment=Folder sync forwards the caller-held grant and streams final full or repeated-key delta rows through its one registered writer before each checkpoint, releasing completed rows. Incremental summaries retain all evidence, prepared stop/error facts and ordered run lists; run-wide errors remain fatal.,
    # ]
    async def refresh_folder_cartographer_sync(
        self,
        folder_node_id: str,
        *,
        dry_run: bool = False,
        cancel_callback: Callable[[], bool] | None = None,
        progress_callback: Callable[[str, int, int], None] | None = None,
        carto_claim_id: str | None = None,
        force: bool = False,
        held_grant=None,
    ) -> dict[str, Any]:
        """Multi-file Cartographer sync for a FOLDER subtree.

        Behavior:
        - Recursively finds all descendant FILE nodes (Cartographer-mapped,
          i.e. nodes whose note contains a "Path:" line and whose name does
          not start with the folder emoji) and refreshes each via
          refresh_file_node_beacons.
        - Tracks which Paths are present on disk vs missing.
        - If the folder node itself has a Path: line that points to an
          existing directory, performs a second pass over the filesystem
          using the Cartographer whitelist and creates FILE nodes in
          Workflowy for any on-disk files not represented in the subtree,
          creating intermediate FOLDER nodes as needed.
        - Newly discovered files use claimed preparation and return their
          complete findings; unavailable outlines never create sentinel FILEs.
        - Every attempted file has a final evidence row; ordinary coded mapper
          errors are local too. Registered jobs append then release each row
          and use incremental contribution summaries, never a run aggregate.
          Repeated physical keys still run: a returned result replaces the row,
          otherwise only this attempt's changes overlay it (KPWAIX).

        This is effectively a "direct Cartographer sync" for the subtree
        rooted at folder_node_id.

        Topology, ignore reloads, walk decisions, source parsing and creation
        comparisons are sequential joined data phases. All sends retain this
        task's original pin/whole-job grant; task-local progress and relpath
        memoization replace process environment/shared-client state. Restart
        observations occur at complete group heads, never inside a FILE send.
        """
        logger = _ClientLogger()
        log_event(
            f"refresh_folder_cartographer_sync start (folder_node_id={folder_node_id}, dry_run={dry_run})",
            "BEACON",
        )

        # 0) Load global /nodes-export cache so we can resolve relative Path:/Root:
        # values via ancestor chain.
        try:
            raw_global = await export_nodes_impl(
                self, node_id=None, use_cache=True, force_refresh=False
            )
            from ..coherence.operation_cache import current_operation_cache
            snapshot = current_operation_cache(required=False)
            if snapshot is not None and snapshot.owner is (getattr(self, "_cache_view_publisher", None) or self):
                nodes_by_id_global = snapshot.view.nodes_by_id
            else:
                nodes_by_id_global = await run_carto_cpu("folder:index", _index_carto_export_nodes, raw_global.get("nodes", []) or [])
        except Exception:
            nodes_by_id_global = {}

        # 1) Export subtree under the folder root
        try:
            raw = await export_nodes_impl(self, folder_node_id)
        except Exception as e:  # noqa: BLE001
            raise NetworkError(f"export_nodes failed for {folder_node_id}: {e}") from e

        flat_nodes = raw.get("nodes") or []
        if not flat_nodes:
            return {
                "success": False,
                "error": f"Folder node {folder_node_id} not found or has empty subtree",
            }

        # Pure topology/migration work advances off-loop; each original update
        # is still awaited here, with its exception thrown into the same H try.
        folder_plan = _plan_carto_folder_groups(flat_nodes, nodes_by_id_global, str(folder_node_id), dry_run)
        plan_error = None
        try:
            while True:
                done, item = await run_carto_cpu("folder:plan", _advance_carto_folder_groups, folder_plan, plan_error)
                plan_error = None
                if done:
                    break
                try:
                    await self.update_node(item["node_id"], NodeUpdateRequest(name=None, note=item["note"], layoutMode=None))
                except Exception as exc:  # noqa: BLE001
                    plan_error = exc
        finally:
            await run_carto_cpu("folder:plan-close", folder_plan.close)
        plan = item
        node_by_id, parent_of = plan["node_by_id"], plan["parent_of"]
        children_by_parent = plan["children_by_parent"]
        root_path, repo_root_abs = plan["root_path"], plan["repo_root_abs"]
        present_files, missing_paths = plan["present_files"], plan["missing_paths"]
        file_nodes_info = plan["file_nodes_info"]
        refreshed_count = 0
        refresh_errors = plan["refresh_errors"]
        # Aggregated non-fatal per-file WARNINGS (e.g. intra-file duplicate
        # beacon ids from refresh_file_node_beacons). Propagated into the folder
        # result so the terminal adapter can escalate the CARTO job to
        # completed_with_warnings for the widget status bar.
        refresh_warnings: list[dict[str, Any]] = []
        files_deleted = 0

        # U5 GUARD 2a — FAIL-CLOSED FILE-node delete threshold (spec
        # [ap:HFYAG2] §6).  The collection loop is complete: file_nodes_info
        # and missing_paths are final.  Compute the sweep's would-be deletion
        # count (the same count the 2b pass logs) and refuse BEFORE the 2a
        # per-file refresh loop and the 2b deletion pass when it exceeds the
        # configured threshold. Folder-plan note migrations may already have
        # been written; no deletion has occurred. The per-node safe_delete_missing_file_node
        # conservatism above is untouched; this guards the count of nodes
        # that passed it.  force is explicit per-run, never defaulted;
        # dry_run plans without refusing (the real run refuses).
        missing_count = plan["missing_count"]
        if not dry_run and not force:
            try:
                _folder_governance = get_server_config().governance
            except Exception:  # noqa: BLE001
                from ..models.config import (
                    GovernanceConfiguration as _GovernanceConfiguration,
                )

                _folder_governance = _GovernanceConfiguration()
            _folder_delete_threshold = int(
                _folder_governance.carto_folder_file_delete_threshold
            )
            if missing_count > _folder_delete_threshold:
                raise NetworkError(
                    "Cartographer folder refresh REFUSED (mass-deletion guard): the missing-FILE "
                    f"sweep would delete {missing_count} FILE nodes, above the configured threshold "
                    f"of {_folder_delete_threshold} (folder_node_id={folder_node_id}, "
                    f'root_path="{root_path}"). Nothing was deleted; folder-plan note updates may have been written. '
                    "This usually means the root's content moved or unmounted while the map stayed "
                    "behind. If this mass deletion is genuinely deliberate, re-run with the explicit "
                    "override: beacon.map.refresh(..., force=True) or the F12+1 popup's "
                    "'⚠ Refresh allowing mass deletion' row."
                )

        # Compute total number of existing FILE nodes for optional job progress reporting.
        total_existing_files = plan["total_existing_files"]
        completed_files = 0

        if progress_callback is not None and total_existing_files > 0:
            try:
                progress_callback("", 0, total_existing_files)
            except Exception as e:  # noqa: BLE001
                log_event(
                    "refresh_folder_cartographer_sync: progress_callback raised during "
                    f"initialization for folder_node_id={folder_node_id}: {e}",
                    "BEACON",
                )

        # The disk phase owns all ignore sources/patterns/mtime state. No live
        # callbacks or client enter it; every per-file recheck is joined.
        disk_state = await run_carto_cpu("folder:ignore-initialize", _scan_carto_folder_disk, "initialize",
                                        root_path=root_path, repo_root_abs=repo_root_abs)
        ignored_existing_files = 0
        ignored_disk_files = 0
        new_files_created = 0
        new_folders_created = 0
        file_outcomes = {}
        folder_context = current_carto_job_context()
        from ..carto_job_record import record_for
        folder_writer = record_for(folder_context.job_file, create=False) if folder_context is not None else None
        finalized_keys, row_deltas = set(), {}
        refresh_error_count = 0

        async def file_attempt(path, **fields):
            canonical = os.path.realpath(str(path))
            repeated = folder_writer is not None and canonical in finalized_keys
            row = file_outcomes.setdefault(canonical, {"file": canonical} if repeated else {
                "file": canonical, "status": "failed", "changed": False,
                "findings": [], "warnings": [], "events": [],
                "error": "File attempt interrupted before completion"})
            row_deltas[canonical] = {"unset": [], "extend": {}} if repeated else None
            row.update(fields)
            if folder_writer is not None and not repeated:
                try:
                    await run_carto_cpu("folder:in-flight", _write_carto_file_artifact, "in-flight", {
                        "path": str(folder_context.job_file), "row": row,
                    })
                except BaseException:
                    row = None
                    await folder_boundary("folder:file-stopped")
                    raise
            return row

        async def file_error(row, error, prepared=None):
            # Attribute the EXACT latched exception at its catch site, including
            # a FILE method's compatibility NetworkError wrapper/cause chain.
            from ..carto_job_governance import GovernanceError
            details = getattr(error, "details", None)
            if isinstance(details, dict):
                row.update(details.get("prepared_data") or {})
            row.update(prepared or {})
            cause = error.__cause__ or error
            row.update(status="failed", success=False,
                       error=str(details.get("error") or cause) if isinstance(details, dict) else str(cause),
                       exception_type=type(cause).__name__)
            chain = []
            current = error
            while current is not None and all(current is not item for item in chain):
                chain.append(current)
                if (isinstance(current, GovernanceError) or hasattr(current, "refusal_extra")
                        or getattr(current, "code", None) in {
                            "mutation_region_error", "mutation_serialization_conflict", "mutation_serialization_timeout",
                            "ACCOUNT_WRITE_BLOCKED", "WRITE_GOVERNOR_UNAVAILABLE", "WRITE_GOVERNOR_DEFERRED",
                            "WRITE_SLOT_BUSY_TIMEOUT", "AUTH_ERROR", "RATE_LIMIT_ERROR"}):
                    row = None
                    await folder_boundary("folder:run-wide-failure")
                    raise current
                current = current.__cause__
            latch = folder_context.job_control.cpu_failure if folder_context is not None else None
            if latch is not None:
                phase, failure = latch
                if (isinstance(failure, Exception) and any(failure is item for item in chain)
                        and phase in {"file:source", "file:plan", "folder:new-source", "folder:new-retention"}):
                    row["local_cpu_failure"] = {"file": row["file"], "phase": phase,
                        "exception_type": type(failure).__name__, "message": str(failure)}
            warning = {"type": "file_refresh_failed", "file": row["file"], "error": str(error)}
            delta = row_deltas.get(os.path.realpath(str(row["file"])))
            if delta is not None and "warnings" not in row:
                delta["extend"].setdefault("warnings", []).append(warning)
            else:
                row.setdefault("warnings", []).append(warning)

        def save_summary(path, rows, counters, progress, stopping=False, deltas=None, errors=(), error_count=0):
            # One joined save owns only this attempt's rows/errors for a
            # registered job. Unswitched callers retain their batch composition;
            # no live task state enters either data phase.
            writer = record_for(path, create=False) if path else None
            if writer is not None:
                # Only owned rows/deltas enter this worker. Appending updates
                # the accumulator; no earlier row or evidence line is read.
                summary = {"cancelled": bool(stopping)}
                result = _write_carto_file_artifact("folder-summary", {"path": path,
                    "rows": [(row, (deltas or {}).get(row["file"])) for row in rows],
                    "errors": errors, "summary": {**counters, **summary},
                    "progress": progress, "stopping": stopping})
                if not writer._structured:
                    aggregate = writer.accumulator.outcome(cancelled=stopping)
                    if not stopping and not error_count:
                        aggregate.update(success=True, status="completed")
                    from ..carto_job_record import _SUMMARY_ONLY_KEYS
                    writer.update_head(result_summary={key: value for key, value in aggregate.items()
                        if key not in _SUMMARY_ONLY_KEYS | {"files_changed"}})
                    result = writer.summary(cancelled=stopping)
                return result
            from ..beacon_refresh_support import aggregate_beacon_outcomes, beacon_job_outcome
            summary = beacon_job_outcome(aggregate_beacon_outcomes(rows, events=[{"type": "file_refresh_error", "error": message} for message in counters["errors"]]), cancelled=stopping, owns_aggregate=True)
            if not rows and not stopping and not counters["errors"]:
                summary.update(success=True, status="completed")
            summary.update(counters)
            if path:
                _write_carto_file_artifact("folder-summary", {"path": path, "summary": summary,
                                                             "progress": progress, "stopping": stopping})
            return summary

        async def folder_boundary(phase, *, restart_boundary=False, current_file=None):
            nonlocal file_outcomes, row_deltas, refresh_errors, refresh_error_count
            counters = {"files_refreshed": refreshed_count, "files_deleted": files_deleted,
                       "new_files_created": new_files_created, "new_folders_created": new_folders_created,
                       "errors": refresh_errors, "refresh_errors": refresh_errors}
            progress = {"completed_files": completed_files, "total_files": total_existing_files,
                        "current_phase": phase}
            if current_file and folder_context is not None:
                progress["current_file"] = current_file
                if current_file not in folder_context.relpath_memo:
                    folder_context.relpath_memo[current_file] = await run_carto_cpu(
                        "folder:display-path", _carto_folder_display_path, current_file, nodes_by_id_global or node_by_id,
                    )
                if folder_context.relpath_memo[current_file]:
                    progress["current_file_relpath"] = folder_context.relpath_memo[current_file]
            path = str(folder_context.job_file) if folder_context is not None else None
            if folder_context is not None:
                folder_context.progress.update(progress)
            if folder_writer is not None:
                # Hand off only the current attempt, then release it before
                # observing a checkpoint. A CPU-return stop must not append it
                # or its run errors twice in the stopping save.
                rows, deltas, errors = list(file_outcomes.values()), row_deltas, refresh_errors
                finalized_keys.update(file_outcomes)
                file_outcomes, row_deltas, refresh_errors = {}, {}, []
                refresh_error_count += len(errors)
                counters.pop("errors")
                counters.pop("refresh_errors")
            else:
                rows, deltas, errors = list(file_outcomes.values()), None, ()
            try:
                try:
                    summary = await run_carto_cpu("folder:group-progress", save_summary, path,
                        rows, counters, progress, False, deltas, errors, refresh_error_count)
                finally:
                    rows = deltas = errors = None
                if folder_context is not None:
                    folder_context.job_control.checkpoint(phase, restart_boundary=restart_boundary)
                return summary
            except asyncio.CancelledError:
                # Observation belongs to this loop task. An abandoned request
                # before that checkpoint never becomes a sticky stop; once
                # observed, write real counters before the common exit.
                await run_carto_cpu("folder:stopping-progress", save_summary, path,
                                    list(file_outcomes.values()), counters, progress, True,
                                    row_deltas, (), refresh_error_count)
                raise

        # Now perform per-file refresh only when the file exists on disk
        for s_nid, source_path, exists in plan["existing_file_nodes"]:
            await folder_boundary("folder:file-head", restart_boundary=True, current_file=s_nid)

            # Best-effort cancellation hook for long-running folder jobs (e.g. CARTO_REFRESH)
            # @beacon[
            #   id=carto-cancel@refresh_folder_cartographer_sync.per_file_cancel_check,
            #   role=refresh_folder_cartographer_sync per-file cancel check,
            #   slice_labels=ra-carto-jobs,
            #   kind=span,
            # ]
            if cancel_callback is not None:
                try:
                    if cancel_callback():
                        log_event(
                            "refresh_folder_cartographer_sync: cancellation requested; "
                            f'stopping before FILE node_id={s_nid} Path="{source_path}"',
                            "BEACON",
                        )
                        break
                except Exception as e:  # noqa: BLE001
                    log_event(
                        "refresh_folder_cartographer_sync: cancel_callback raised "
                        f'for FILE node_id={s_nid} Path="{source_path}": {e}',
                        "BEACON",
                    )
            # @beacon-close[
            #   id=carto-cancel@refresh_folder_cartographer_sync.per_file_cancel_check,
            # ]

            ignored, ignore_reason = await run_carto_cpu("folder:ignore-existing", _scan_carto_folder_disk,
                                                         "existing", disk_state, source_path=str(source_path))

            if ignored:
                ignored_existing_files += 1
                await file_attempt(source_path, status="completed", error=None, skipped_by_ignore=True,
                                   skip_reason=ignore_reason)
                log_event(
                    "refresh_folder_cartographer_sync: SKIP ignored existing FILE (stale ok; leaving WF subtree as-is) "
                    f'node_id={s_nid} abs="{source_path}" reason="{ignore_reason}"',
                    "BEACON",
                )

                # Treat as processed for progress.
                completed_files += 1
                if progress_callback is not None and total_existing_files > 0:
                    try:
                        progress_callback(s_nid, completed_files, total_existing_files)
                    except Exception as e:  # noqa: BLE001
                        log_event(
                            "refresh_folder_cartographer_sync: progress_callback raised for "
                            f'FILE node_id={s_nid} Path="{source_path}": {e}',
                            "BEACON",
                        )
                if folder_writer is not None:
                    await folder_boundary("folder:file-ignored")
                continue

            row = await file_attempt(source_path, file_node_id=s_nid)
            prepared_holder = {}
            result = None
            try:
                log_event(
                    "refresh_folder_cartographer_sync: per-file refresh start "
                    f'node_id={s_nid} Path="{source_path}" dry_run={dry_run}',
                    "BEACON",
                )
                # Publish the CURRENT file BEFORE entering the potentially long
                # per-file reconcile. Previously progress_callback was invoked
                # only after refresh_file_node_beacons returned, so the CARTO
                # widget displayed the preceding file throughout long CREATE /
                # MOVE / REORDER / UPDATE loops and only flashed the real file
                # once the work was already done.
                if progress_callback is not None and total_existing_files > 0:
                    try:
                        progress_callback(s_nid, completed_files, total_existing_files)
                    except Exception as e:  # noqa: BLE001
                        log_event(
                            "refresh_folder_cartographer_sync: progress_callback raised at start for "
                            f'FILE node_id={s_nid} Path="{source_path}": {e}',
                            "BEACON",
                        )
                result = await self.refresh_file_node_beacons(
                    file_node_id=s_nid,
                    dry_run=dry_run,
                    diagnostic_parent_id=str(folder_node_id),
                    carto_claim_id=carto_claim_id,
                    force=force,
                    held_grant=held_grant,
                    prepared_outcome=prepared_holder,
                    **({"cancel_callback": folder_context.job_control.user_cancel_requested} if folder_context is not None else {}),
                )
                row.clear()
                row_deltas[os.path.realpath(str(source_path))] = None
                row.update({**result, "file": os.path.realpath(str(source_path))} if isinstance(result, dict) else
                           {"file": os.path.realpath(str(source_path)), "status": "failed", "error": str(result)})
                if isinstance(result, dict) and result.get("success"):
                    refreshed_count += 1
                    # Collect any non-fatal per-file warnings (duplicate beacon
                    # ids, etc.) so the folder result can escalate the job.
                    _file_warnings = result.get("warnings")
                    if folder_writer is None and isinstance(_file_warnings, list) and _file_warnings:
                        refresh_warnings = await run_carto_cpu("folder:file-warnings", _merge_carto_folder_warnings, refresh_warnings, _file_warnings)
                    log_event(
                        "refresh_folder_cartographer_sync: per-file refresh success "
                        f'node_id={s_nid} Path="{source_path}" stats='
                        f"nodes_created={result.get('nodes_created')} "
                        f"nodes_updated={result.get('nodes_updated')} "
                        f"nodes_deleted={result.get('nodes_deleted')} "
                        f"nodes_moved={result.get('nodes_moved')}",
                        "BEACON",
                    )
                else:
                    err_msg = None
                    if isinstance(result, dict):
                        err_msg = result.get("error") or result.get("message")
                    msg = (
                        "refresh_folder_cartographer_sync: per-file refresh error "
                        f'node_id={s_nid} Path="{source_path}": '
                        f"{err_msg or 'unknown error from refresh_file_node_beacons'}"
                    )
                    log_event(msg, "BEACON")
                    refresh_errors.append(msg)
            except Exception as e:  # noqa: BLE001
                row = None
                await file_error(file_outcomes[os.path.realpath(str(source_path))], e, prepared_holder)
                msg = (
                    "refresh_folder_cartographer_sync: exception during per-file refresh "
                    f"node_id={s_nid} Path=\"{source_path}\": {e}"
                )
                log_event(msg, "BEACON")
                refresh_errors.append(msg)
            except asyncio.CancelledError:
                row.update({key: value for key, value in prepared_holder.items()
                            if key not in {"status", "success", "error"}})
                row = result = prepared_holder = None
                await folder_boundary("folder:file-stopped")
                raise
            except BaseException as e:
                row.update(prepared_holder)
                row.update(status="failed", success=False, error=str(e), exception_type=type(e).__name__)
                row = result = prepared_holder = None
                await folder_boundary("folder:file-escaped")
                raise

            # Update progress after each existing FILE processed.
            if exists:
                completed_files += 1
                if progress_callback is not None and total_existing_files > 0:
                    try:
                        progress_callback(s_nid, completed_files, total_existing_files)
                    except Exception as e:  # noqa: BLE001
                        log_event(
                            "refresh_folder_cartographer_sync: progress_callback raised for "
                            f"FILE node_id={s_nid} Path=\"{source_path}\": {e}",
                            "BEACON",
                        )
            row = result = prepared_holder = _file_warnings = None
            await folder_boundary("folder:file-complete")

        # 2b) Delete FILE nodes whose source file no longer exists on disk
        if not dry_run:
            missing_count = plan["missing_count"]
            log_event(
                "refresh_folder_cartographer_sync: starting deletion pass for "
                f"{missing_count} missing FILE nodes (folder_node_id={folder_node_id})",
                "BEACON",
            )
            for s_nid, source_path, exists in plan["missing_file_nodes"]:
                await folder_boundary("folder:delete-head", restart_boundary=True)

                row = await file_attempt(source_path, file_node_id=s_nid, missing_file=True)
                try:
                    deleted_ok = await self.delete_node(s_nid)
                    if deleted_ok:
                        files_deleted += 1
                        row.update(status="completed", changed=True, error=None, success=True, deleted=True)
                        log_event(
                            "refresh_folder_cartographer_sync: deleted FILE node "
                            f"node_id={s_nid} Path=\"{source_path}\"", "BEACON",
                        )
                    else:
                        msg = (
                            "refresh_folder_cartographer_sync: delete_node returned False for FILE "
                            f"node_id={s_nid} Path=\"{source_path}\""
                        )
                        log_event(msg, "BEACON")
                        refresh_errors.append(msg)
                        row.update(error=msg)
                except Exception as e:  # noqa: BLE001
                    row = None
                    await file_error(file_outcomes[os.path.realpath(str(source_path))], e)
                    msg = (
                        "refresh_folder_cartographer_sync: failed to delete FILE node "
                        f"{s_nid} for missing Path=\"{source_path}\": {e}"
                    )
                    log_event(msg, "BEACON")
                    refresh_errors.append(msg)
                except asyncio.CancelledError:
                    row = None
                    await folder_boundary("folder:delete-stopped")
                    raise
                except BaseException as e:
                    row.update(status="failed", success=False, error=str(e), exception_type=type(e).__name__)
                    row = None
                    await folder_boundary("folder:delete-escaped")
                    raise
                row = None
                await folder_boundary("folder:delete-complete")

        # 3) Optional second phase: filesystem scan + creation of missing FILE nodes
        disk_scan_performed = False
        disk_files_norm: dict[str, str] = {}
        only_on_disk_keys: set[str] = set()
        new_files_created = 0
        new_folders_created = 0

        if not dry_run and root_path:
            await folder_boundary("folder:disk-scan", restart_boundary=True)
            walk_succeeded = False
            try:
                await run_carto_cpu("folder:walk-start", _scan_carto_folder_disk, "start", disk_state)
                while await run_carto_cpu("folder:walk-next", _scan_carto_folder_disk, "next", disk_state):
                    # The row is not pruned or consumed until this loop probe.
                    # @beacon[
                    #   id=carto-cancel@refresh_folder_cartographer_sync.os_walk_cancel_check,
                    #   role=refresh_folder_cartographer_sync loop-side cancellation before consuming a disk row,
                    #   slice_labels=ra-carto-jobs,
                    #   kind=span,
                    # ]
                    if cancel_callback is not None:
                        try:
                            if cancel_callback():
                                log_event(
                                    "refresh_folder_cartographer_sync: cancellation requested during os.walk; stopping disk scan early",
                                    "BEACON",
                                )
                                break
                        except Exception as e:  # noqa: BLE001
                            log_event(
                                "refresh_folder_cartographer_sync: cancel_callback raised during os.walk: "
                                f"{type(e).__name__}: {e}",
                                "BEACON",
                            )
                    # @beacon-close[
                    #   id=carto-cancel@refresh_folder_cartographer_sync.os_walk_cancel_check,
                    # ]
                    await run_carto_cpu("folder:walk-row", _scan_carto_folder_disk, "row", disk_state)
                walk_succeeded = True
            except Exception as e:  # noqa: BLE001
                log_event(
                    f"refresh_folder_cartographer_sync: os.walk failed under {root_path}: {e}",
                    "BEACON",
                )
            finally:
                await run_carto_cpu("folder:walk-close", _scan_carto_folder_disk, "close", disk_state)
            disk_summary = await run_carto_cpu("folder:walk-summary", _scan_carto_folder_disk, "summary", disk_state, performed=walk_succeeded)
            disk_scan_performed, disk_files_norm = disk_summary["disk_scan_performed"], disk_summary["disk_files"]
            ignored_disk_files = disk_summary["ignored_disk_files"]
            if disk_scan_performed and disk_summary["import_available"]:
                creation = await run_carto_cpu("folder:creation-index", _plan_carto_folder_creation,
                    disk_files_norm, present_files, node_by_id, parent_of, str(folder_node_id), root_path)
                only_on_disk_keys, folder_node_by_relpath = creation["only_on_disk"], creation["folders"]

                folder_context = current_carto_job_context()
                carto_job_file = str(folder_context.job_file) if folder_context is not None else None
                _carto_pending_nodes_created = 0
                _carto_bump_counter = 0
                _carto_retry_created: tuple[int, int] | None = None

                # @beacon[
                #   id=carto-progress@refresh_folder_cartographer_sync._carto_bump,
                #   role=refresh_folder_cartographer_sync _carto_bump,
                #   slice_labels=ra-carto-jobs,
                #   kind=ast,
                #   comment=Retains the existing throttled per-task disk-create cadence and retry targets while joining the registered small writer or unswitched atomic merge off-loop; no environment reader shared client setter or detached writer.,
                # ]
                async def _carto_bump(*, nodes_created: int = 0, phase: str | None = None, force: bool = False) -> None:
                    """Best-effort update of CARTO job JSON progress.

                    Kept intentionally lightweight + throttled, since disk-create can
                    generate thousands of nodes. Counters stay loop-owned; the
                    existing atomic write and retry target are joined off-loop.
                    """
                    nonlocal _carto_pending_nodes_created, _carto_bump_counter, _carto_retry_created
                    if not carto_job_file:
                        return

                    try:
                        if nodes_created:
                            _carto_pending_nodes_created += int(nodes_created)
                    except Exception:
                        pass

                    _carto_bump_counter += 1
                    if (not force) and (not phase) and (_carto_bump_counter % 25 != 0):
                        return

                    if (not force) and (not phase) and (not _carto_pending_nodes_created):
                        return

                    result = await run_carto_cpu("folder:create-progress", _write_carto_file_artifact, "progress", {
                        "path": carto_job_file, "pending": {"nodes_created": _carto_pending_nodes_created},
                        "retry_counts": {"nodes_created": _carto_retry_created} if _carto_retry_created is not None else {},
                        "phase": phase,
                    })
                    _carto_retry_created = result["retry_counts"].get("nodes_created")
                    if "nodes_created" in result["acknowledged"]:
                        _carto_pending_nodes_created -= result["acknowledged"]["nodes_created"]
                        _carto_retry_created = None
                    if folder_context is not None:
                        folder_context.progress.update(result["counts"])

                async def _create_subtree(parent_uuid: str, node: dict[str, Any]) -> None:
                    nonlocal new_files_created
                    if folder_context is not None:
                        folder_context.job_control.checkpoint("folder:create-node")

                    # Cancellation: node creation can be the longest phase of a folder refresh.
                    # Check cancellation on *every* node create so the user can stop a huge
                    # creation storm (thousands of nodes) promptly.
                    # @beacon[
                    #   id=carto-cancel@refresh_folder_cartographer_sync.create_subtree_cancel_check,
                    #   role=refresh_folder_cartographer_sync cancel check inside _create_subtree,
                    #   slice_labels=ra-carto-jobs,
                    #   kind=span,
                    # ]
                    if cancel_callback is not None:
                        try:
                            if cancel_callback():
                                log_event(
                                    "refresh_folder_cartographer_sync: cancellation requested during create_subtree; stopping node creation",
                                    "BEACON",
                                )
                                raise asyncio.CancelledError("File subtree creation cancelled")
                        except Exception as e:  # noqa: BLE001
                            log_event(
                                "refresh_folder_cartographer_sync: cancel_callback raised during create_subtree: "
                                f"{type(e).__name__}: {e}",
                                "BEACON",
                            )
                    # @beacon-close[
                    #   id=carto-cancel@refresh_folder_cartographer_sync.create_subtree_cancel_check,
                    # ]

                    values = await run_carto_cpu("folder:create-values", _carto_creation_values, node)

                    req = NodeCreateRequest(
                        name=values["name"],
                        parent_id=parent_uuid,
                        note=values["note"],
                        layoutMode=values["layout_mode"],
                        position="bottom",
                    )
                    wf_node = await self.create_node(req, _internal_call=True)
                    row["changed"] = True
                    row["nodes_created"] = row.get("nodes_created", 0) + 1
                    # Disk-create can take a long time; bump job progress so the UUID widget can
                    # show that we're actively creating nodes.
                    if not dry_run:
                        await _carto_bump(nodes_created=1, phase="disk_create")

                    for child in values["children"]:
                        await _create_subtree(wf_node.id, child)

                # Create missing FILE nodes and any required intermediate FOLDER nodes
                if not dry_run:
                    await _carto_bump(phase="disk_create", force=True)
                for file_path, dir_parts in creation["candidates"]:
                    await folder_boundary("folder:create-file-head", restart_boundary=True)
                    # @beacon[
                    #   id=carto-cancel@refresh_folder_cartographer_sync.disk_create_cancel_check,
                    #   role=refresh_folder_cartographer_sync cancel check inside disk-create loop,
                    #   slice_labels=ra-carto-jobs,
                    #   kind=span,
                    # ]
                    if cancel_callback is not None:
                        try:
                            if cancel_callback():
                                log_event(
                                    "refresh_folder_cartographer_sync: cancellation requested during disk-create phase; stopping before remaining creates",
                                    "BEACON",
                                )
                                break
                        except Exception as e:  # noqa: BLE001
                            log_event(
                                "refresh_folder_cartographer_sync: cancel_callback raised during disk-create phase: "
                                f"{type(e).__name__}: {e}",
                                "BEACON",
                            )
                    # @beacon-close[
                    #   id=carto-cancel@refresh_folder_cartographer_sync.disk_create_cancel_check,
                    # ]

                    parent_uuid = str(folder_node_id)
                    current_rel = ""
                    for seg in dir_parts:
                        if cancel_callback is not None:
                            try:
                                if cancel_callback():
                                    log_event(
                                        "refresh_folder_cartographer_sync: cancellation requested during intermediate folder creation; aborting remaining creates",
                                        "BEACON",
                                    )
                                    break
                            except Exception as e:  # noqa: BLE001
                                log_event(
                                    "refresh_folder_cartographer_sync: cancel_callback raised during intermediate folder creation: "
                                    f"{type(e).__name__}: {e}",
                                    "BEACON",
                                )

                        values = await run_carto_cpu("folder:segment-plan", _carto_folder_segment_values,
                                                     current_rel, seg, root_path, folder_node_by_relpath)
                        next_rel, folder_uuid = values["relative"], values["folder_id"]
                        if not folder_uuid:
                            req = NodeCreateRequest(
                                name=values["name"],
                                parent_id=parent_uuid,
                                note=values["note"],
                                layoutMode=None,
                                position="bottom",
                            )
                            created_folder = await self.create_node(req, _internal_call=True)
                            folder_uuid = created_folder.id
                            folder_node_by_relpath[next_rel] = folder_uuid
                            new_folders_created += 1
                        parent_uuid = folder_uuid
                        current_rel = next_rel

                    # If cancellation was requested during intermediate folder creation,
                    # stop immediately before mapping/creating more nodes.
                    if cancel_callback is not None:
                        try:
                            if cancel_callback():
                                log_event(
                                    "refresh_folder_cartographer_sync: cancellation requested before file subtree create; aborting disk-create phase",
                                    "BEACON",
                                )
                                break
                        except Exception as e:  # noqa: BLE001
                            log_event(
                                "refresh_folder_cartographer_sync: cancel_callback raised before file subtree create: "
                                f"{type(e).__name__}: {e}",
                                "BEACON",
                            )

                    # Guardrail: never create a duplicate FILE node subtree if a matching
                    # child already exists under the intended parent folder.
                    #
                    # This is intentionally name/header based (not resolver based) so we can
                    # fail-closed even if path resolution has edge cases.
                    if await run_carto_cpu("folder:duplicate-child", _carto_folder_child_exists,
                                           children_by_parent.get(str(parent_uuid), []), file_path):
                        continue

                    # Now create the FILE subtree under parent_uuid using Cartographer
                    if cancel_callback is not None:
                        try:
                            if cancel_callback():
                                log_event(
                                    "refresh_folder_cartographer_sync: cancellation requested before map_codebase; skipping remaining file subtree creates",
                                    "BEACON",
                                )
                                break
                        except Exception as e:  # noqa: BLE001
                            log_event(
                                "refresh_folder_cartographer_sync: cancel_callback raised before map_codebase: "
                                f"{type(e).__name__}: {e}",
                                "BEACON",
                            )

                    prepared_holder = {}
                    row = parsed = policy = None
                    try:
                        from ..beacon_refresh_support import beacon_refresh_projection
                        row = await file_attempt(file_path, new_file=True)
                        parsed = await run_carto_cpu("folder:new-source", _prepare_carto_source_file,
                            file_path, root_path, dry_run=False, claimed=carto_claim_id, result_holder=prepared_holder)
                        policy = await run_carto_cpu("folder:new-retention", beacon_refresh_projection,
                                                     parsed["prepared"], existing_children=())
                        row.clear()
                        row_deltas[os.path.realpath(str(file_path))] = None
                        row.update({key: value for key, value in parsed["prepared"].items()
                                    if key not in {"snapshot", "analysis_inputs", "map"}})
                        row.update(policy, new_file=True)
                        if policy["reconcile_children"] is None:
                            row.update(status="failed", success=False)
                            refresh_errors.append(f"Source outline unavailable for new file {file_path}; no FILE created")
                            row = parsed = policy = prepared_holder = None
                            await folder_boundary("folder:create-file-failed")
                            continue
                        file_map = parsed["file_map"]
                        file_map["children"] = policy["reconcile_children"]
                    except Exception as e:  # noqa: BLE001
                        log_event(
                            f"refresh_folder_cartographer_sync: map_codebase failed for {file_path}: {e}",
                            "BEACON",
                        )
                        row = None
                        await file_error(file_outcomes[os.path.realpath(str(file_path))], e, prepared_holder)
                        refresh_errors.append(f"Source preparation failed for new file {file_path}: {e}")
                        row = parsed = policy = prepared_holder = None
                        await folder_boundary("folder:create-file-failed")
                        continue
                    except asyncio.CancelledError:
                        if file_outcomes:
                            next(iter(file_outcomes.values())).update({key: value for key, value in prepared_holder.items()
                                if key not in {"status", "success", "error"}})
                        row = parsed = policy = prepared_holder = None
                        await folder_boundary("folder:create-file-stopped")
                        raise
                    except BaseException as e:
                        row.update(status="failed", success=False, error=str(e), exception_type=type(e).__name__)
                        row = parsed = policy = prepared_holder = None
                        await folder_boundary("folder:create-file-escaped")
                        raise

                    try:
                        await _create_subtree(parent_uuid, file_map)
                    except Exception as e:
                        row = None
                        await file_error(file_outcomes[os.path.realpath(str(file_path))], e)
                        refresh_errors.append(f"FILE creation failed for {file_path}: {e}")
                        row = parsed = policy = file_map = prepared_holder = None
                        await folder_boundary("folder:create-file-failed")
                        continue
                    except asyncio.CancelledError:
                        row.update(status="failed", success=False, error="File creation cancelled")
                        row = parsed = policy = file_map = prepared_holder = None
                        await folder_boundary("folder:create-file-stopped")
                        raise
                    except BaseException as e:
                        row.update(status="failed", success=False, error=str(e), exception_type=type(e).__name__)
                        row = parsed = policy = file_map = prepared_holder = None
                        await folder_boundary("folder:create-file-escaped")
                        raise
                    new_files_created += 1
                    row.update(status="partial_section" if policy["state"] == "partial_section" else "refreshed",
                               success=True, changed=True)
                    row = parsed = policy = file_map = prepared_holder = None
                    await folder_boundary("folder:create-file-complete")

                # Mark nodes-export cache dirty for the folder subtree
                try:
                    self._mark_nodes_export_dirty([str(folder_node_id)])
                except Exception:
                    pass

        summary = await folder_boundary("folder:complete")
        ignore_summary = await run_carto_cpu("folder:ignore-summary", _scan_carto_folder_disk, "summary", disk_state)
        log_event(
            "refresh_folder_cartographer_sync complete for "
            f"{folder_node_id} (refreshed_files={refreshed_count}, "
            f"ignored_existing_files={ignored_existing_files}, ignored_disk_files={ignored_disk_files}, "
            f"new_files={new_files_created}, new_folders={new_folders_created}, files_deleted={files_deleted})",
            "BEACON",
        )

        # S02 (§11.1, H5): the post-structural eager save call is REMOVED.
        # Structural changes made above are Workflowy-side mutations whose
        # cache visibility arrives through the still-active transition-mode
        # terminal refresh; an uncontextualized in-memory cache dump must
        # never become authoritative lineage.

        details = {
            "folder_node_id": folder_node_id,
            "root_path": root_path,
            "dry_run": dry_run,
            "refreshed_file_nodes": refreshed_count,
            "total_existing_files": total_existing_files,
            "ignored_existing_files": ignored_existing_files,
            "ignored_disk_files": ignored_disk_files,
            "nexusignore_sources": ignore_summary["ignore_sources"],
            "warning_count": summary["warnings_total"],
            "present_paths": plan["present_paths"],
            "missing_paths": missing_paths,
            "disk_scan_performed": disk_scan_performed,
            "disk_root": root_path if disk_scan_performed else None,
            "disk_files_considered": len(disk_files_norm) if disk_scan_performed else 0,
            "disk_files_only_on_disk": len(only_on_disk_keys) if disk_scan_performed else 0,
            "new_files_created": new_files_created,
            "new_folders_created": new_folders_created,
            "files_deleted": files_deleted,
        }
        if folder_writer is not None:
            # CF-159: these lists live fully in evidence and stitched detail,
            # with at most count-bounded record previews. Errors were streamed
            # at their own boundaries and must not be appended a second time.
            return await run_carto_cpu("folder:ignore-summary", _write_carto_file_artifact, "folder-summary", {
                "path": str(folder_context.job_file), "summary": details, "progress": {},
                "items": {key: details[key] for key in ("nexusignore_sources", "present_paths", "missing_paths")},
            })
        return {**summary, **details, "refresh_errors": refresh_errors}

# @beacon-close[
#   id=ncv1@f12-refresh-and-notes,
# ]
# @beacon-close[
#   id=ncv1@file-boundary,
# ]
